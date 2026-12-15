# Copyright 2026 The Android Open Source Project
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Pure zero-I/O upload classification, sibling-segment safety, and git taint.

Implements the closed `SiblingSegmentSafetyPolicy` allowlist used by
`upload_guardrails.py` whenever any segment in a command is an upload
(`git push`, `repo upload`, `emu-dev-cli gerrit|cr upload`,
`emu-dev-cli flakiness|tidy fix --upload`, `mise [run] presubmit|submit`).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
import re
from typing import Final

from commands.harness.emu_cli_readonly_policy import (
    classify_emu_cli_upload_rem,
    has_dynamic_fix_flag,
    is_readonly_emu_cli_rem,
    unwrap_emu_cli_prefix,
)
from commands.harness.emu_cli_readonly_policy import (  # noqa: F401
    contains_actor_policy_flag,
    strip_emu_cli_globals,
)
from commands.harness.external_cli_tables import (
    CHAT_CLI_EXES,
    CRITIQUE_EXES,
    GERRILLA_EXES,
)
from commands.harness.gerrit_cli_tables import (
    CURL_EXES,
    EMU_CLI_EXES,
    GERRIT_CLI_EXES,
)
from commands.harness.mise_upload_policy import is_mise_upload_tail
from commands.harness.shell_token_policy import (
    HELP_FLAGS,
    is_pure_help_args,
    matches_long_flag_prefix,
    normalize_exe_base,
    token_has_word_expansion,
    token_is_dynamic,
)
from commands.harness.shell_token_policy import (  # noqa: F401
    has_unquoted_brace_expansion,
)
from core.shell_lexer import ShellRedirect
from core.shell_segments import ScannedShellSegment, SegmentOrigin

__PURE_ZERO_IO__: Final[bool] = True

WRITE_REDIRECT_OPS: Final[frozenset[str]] = frozenset(
    {">", ">>", ">|", "&>", "&>>", "<>"})
_SAFE_SINK_TARGETS: Final[frozenset[str]] = frozenset({"/dev/null"})
_SAFE_PURE_BUILTINS: Final[frozenset[str]] = frozenset({":", "echo", "true"})
_SAFE_READONLY_UTILS: Final[frozenset[str]] = frozenset({"grep"})
_GLOB_CHARS: Final[frozenset[str]] = frozenset({"*", "?", "["})
_WIN_ABS_RE: Final[re.Pattern[str]] = re.compile(r"\A(?:[A-Za-z]:[/\\]|\\\\)")

SUDO_PROTECTED_EXECUTABLES: Final[frozenset[str]] = (
    GERRIT_CLI_EXES
    | GERRILLA_EXES
    | CRITIQUE_EXES
    | CHAT_CLI_EXES
    | CURL_EXES
    | EMU_CLI_EXES
    | frozenset("buganizer git issues issues-cli mise repo".split()))


class UploadSegmentKind(str, Enum):
    """Category of detected upload segment."""

    GIT_PUSH = "git_push"
    REPO_UPLOAD = "repo_upload"
    EMU_GERRIT_UPLOAD = "emu_gerrit_upload"
    EMU_FLAKINESS_UPLOAD = "emu_flakiness_upload"
    EMU_TIDY_UPLOAD = "emu_tidy_upload"
    MISE_UPLOAD = "mise_upload"


_EMU_UPLOAD_KINDS: Final[dict[str, UploadSegmentKind]] = {
    "gerrit": UploadSegmentKind.EMU_GERRIT_UPLOAD,
    "flakiness": UploadSegmentKind.EMU_FLAKINESS_UPLOAD,
    "tidy": UploadSegmentKind.EMU_TIDY_UPLOAD,
}


def is_sudo_protected_executable(exe: str | None) -> bool:
    """Returns True if `exe` is blocked from execution under `sudo`."""
    low = normalize_exe_base(exe)
    if not low:
        return False
    if low in SUDO_PROTECTED_EXECUTABLES:
        return True
    return low.startswith("git-") and len(low) > 4


def is_absolute_path_literal(raw: str) -> bool:
    """Returns True for explicit absolute POSIX or Windows path literals."""
    return raw.startswith("/") or bool(_WIN_ABS_RE.match(raw))


def is_write_redirect(redir: ShellRedirect) -> bool:
    """Returns True when `redir` opens a target path for writing."""
    if redir.operator in WRITE_REDIRECT_OPS:
        return True
    if redir.operator != ">&":
        return False
    tok = redir.target_token
    if tok is None or token_is_dynamic(tok):
        return True
    lit = tok.unquoted_literal_value or ""
    if lit == "-" or (lit.isascii() and lit.isdigit()):
        return False
    return not (not tok.is_quoted and lit.endswith("-") and len(lit) > 1 and
                lit[:-1].isascii() and lit[:-1].isdigit())


def has_file_writing_redirect(redirects: Sequence[ShellRedirect]) -> bool:
    """Returns True if any redirect writes to a non-`/dev/null` path."""
    for redir in redirects:
        if not is_write_redirect(redir):
            continue
        tok = redir.target_token
        can_sink = (redir.operator in WRITE_REDIRECT_OPS or
                    (redir.operator == ">&" and redir.fd is None and
                     not redir.fd_is_var))
        if (can_sink and tok is not None and not token_is_dynamic(tok) and
                tok.unquoted_literal_value in _SAFE_SINK_TARGETS):
            continue
        return True
    return False


def is_static_git_help(seg: ScannedShellSegment) -> bool:
    """Returns True iff `seg` is a purely static `git` help/query segment."""
    pg = seg.parsed_git
    return bool(pg and pg.is_help_or_query and
                not any(token_has_word_expansion(t) for t in seg.arg_tokens))


def is_static_repo_help(seg: ScannedShellSegment) -> bool:
    """Returns True iff `seg` is a purely static `repo` help/query segment."""
    pr = seg.parsed_repo
    return bool(pr and pr.is_help_or_query and
                not any(token_has_word_expansion(t) for t in seg.arg_tokens))


def extract_windows_cd_slash_d_target(seg: ScannedShellSegment) -> str | None:
    """Returns static target dir for `cmd.exe` `cd /d <dir>`, else `None`."""
    if (normalize_exe_base(seg.executable) != "cd" or seg.depth != 0 or
            seg.origin != SegmentOrigin.TOP_LEVEL or seg.subshell_depth != 0 or
            seg.in_case_arm or seg.wrapped_by_sudo):
        return None
    if len(seg.arg_tokens) != 2:
        return None
    flag_tok, dir_tok = seg.arg_tokens
    if (token_is_dynamic(flag_tok) or
        (flag_tok.unquoted_literal_value or "").lower() != "/d"):
        return None
    if (token_is_dynamic(dir_tok) or dir_tok.has_tilde_prefix or
            dir_tok.has_unquoted_glob):
        return None
    lit = dir_tok.unquoted_literal_value
    if not lit or lit == "-" or (not dir_tok.is_quoted and
                                 any(c in lit for c in _GLOB_CHARS)):
        return None
    return lit


def is_static_cd_builtin(seg: ScannedShellSegment) -> tuple[bool, str]:
    """Validates `cd`/`pushd`/`popd` is a static literal directory switch."""
    exe = normalize_exe_base(seg.executable)
    if exe not in ("cd", "pushd", "popd"):
        return (False, "Not a directory builtin.")
    if extract_windows_cd_slash_d_target(seg) is not None:
        return (True, "")
    args = seg.arg_tokens
    if exe == "popd":
        for tok in args:
            if token_is_dynamic(tok):
                return (False, f"Dynamic operand in {seg.raw_text!r}.")
            lit = tok.unquoted_literal_value or ""
            if lit not in ("-n", "--") and not lit.startswith(("+", "-")):
                return (False, f"Unsafe operand {lit!r} in 'popd'.")
        return (True, "")
    idx = 0
    while idx < len(args):
        tok = args[idx]
        if token_is_dynamic(tok):
            return (False, f"Dynamic operand in '{exe}' ({seg.raw_text!r}).")
        lit = tok.unquoted_literal_value or ""
        if lit == "--":
            idx += 1
            break
        if lit in ("-L", "-P", "-e", "-@") or (exe == "pushd" and lit == "-n"):
            idx += 1
            continue
        if lit.startswith("-") and lit != "-":
            return (False, f"Unsupported flag {lit!r} in '{exe}'.")
        break
    rest = args[idx:]
    if len(rest) != 1:
        return (False, f"Ambiguous '{exe}' without single static directory.")
    target = rest[0]
    if (token_is_dynamic(target) or target.has_tilde_prefix or
            target.has_unquoted_glob):
        return (False, f"Dynamic/tilde/glob path in '{exe}'.")
    lit = target.unquoted_literal_value or ""
    if not lit or lit == "-":
        return (False, f"'{exe} -' / empty directory is not statically safe.")
    if not target.is_quoted and any(c in lit for c in _GLOB_CHARS):
        return (False, f"Glob pattern {lit!r} in '{exe}'.")
    return (True, "")


def classify_upload_segment(
        seg: ScannedShellSegment) -> UploadSegmentKind | None:
    """Identifies whether `seg` is a Gerrit upload invocation."""
    if seg.is_lookup_query or seg.is_assignment_only or seg.is_compound_header:
        return None
    if seg.parsed_git is not None:
        pg = seg.parsed_git
        if pg.subcommand.lower() == "push" and not is_static_git_help(seg):
            return UploadSegmentKind.GIT_PUSH
        return None
    if seg.parsed_repo is not None:
        pr = seg.parsed_repo
        if pr.subcommand == "upload" and not is_static_repo_help(seg):
            return UploadSegmentKind.REPO_UPLOAD
        return None
    exe = normalize_exe_base(seg.executable)
    tail = seg.argv[1:]
    if exe in EMU_CLI_EXES:
        prefix = unwrap_emu_cli_prefix(tail, seg.arg_tokens)
        if not prefix.rem or (not prefix.saw_separator and
                              is_pure_help_args(prefix.rem)):
            return None
        dyn_fix = has_dynamic_fix_flag(
            prefix.rem, seg.arg_tokens, prefix.subcmd_offset)
        tag = classify_emu_cli_upload_rem(
            prefix.rem,
            has_dynamic_arg=dyn_fix,
            arg_tokens=seg.arg_tokens,
            offset=prefix.subcmd_offset,
        )
        return _EMU_UPLOAD_KINDS.get(tag) if tag else None
    if exe == "mise" and not is_pure_help_args(tail) and is_mise_upload_tail(
            tail, seg.arg_tokens):
        return UploadSegmentKind.MISE_UPLOAD
    return None


def is_safe_printf_builtin(seg: ScannedShellSegment) -> tuple[bool, str]:
    """Rejects `printf -v` / `-v<name>` variable mutation before `--`."""
    for tok in seg.arg_tokens:
        if token_has_word_expansion(tok):
            return _deny_sib(f"Dynamic/glob/brace option {tok.raw_text!r} in 'printf' cannot be chained with an upload.")
        lit = tok.unquoted_literal_value or ""
        if lit == "--":
            break
        if lit == "-v" or (lit.startswith("-v") and len(lit) > 2):
            return _deny_sib(f"'printf -v' variable assignment in {seg.raw_text.strip()!r} is disallowed alongside an upload.")
        if not lit.startswith("-") or lit == "-":
            break
    return (True, "")


def _is_readonly_emu_cli_segment(seg: ScannedShellSegment) -> bool:
    """Returns True strictly for static allowlisted `emu-dev-cli` queries."""
    args = seg.argv[1:]
    prefix = unwrap_emu_cli_prefix(args, seg.arg_tokens)
    if prefix.saw_actor_policy:
        return False
    if any(matches_long_flag_prefix(t, "--log-file", "--log")
           for t in args[:prefix.consumed_globals]):
        return False
    if any(token_has_word_expansion(t) for t in seg.arg_tokens):
        return False
    if not prefix.rem or (not prefix.saw_separator and
                          (prefix.rem[0] in HELP_FLAGS or
                           is_pure_help_args(prefix.rem))):
        return True
    return is_readonly_emu_cli_rem(prefix.rem)


def _deny_sib(reason: str) -> tuple[bool, str]:
    return (False, reason)


@dataclass(frozen=True, slots=True)
class SiblingSegmentSafetyPolicy:
    """Closed allowlist enforced on every non-upload sibling in a command."""

    def check_sibling(self, seg: ScannedShellSegment) -> tuple[bool, str]:
        """Returns `(True, '')` iff `seg` is in the side-effect-safe set."""
        if has_file_writing_redirect(seg.redirects):
            return _deny_sib(
                f"Output redirection in sibling segment {seg.raw_text!r} is disallowed when chained with an upload."
            )
        if seg.exceeded_max_depth:
            return _deny_sib("Shell nesting depth exceeded safety limit.")
        if seg.is_indirect_exec:
            r = seg.indirect_exec_reasons[
                0] if seg.indirect_exec_reasons else "Indirect execution"
            return _deny_sib(f"Indirect execution in sibling segment: {r}")
        if seg.wrapped_by_sudo:
            return _deny_sib(
                f"'sudo' wrapper is disallowed alongside an upload: {seg.raw_text!r}."
            )
        if seg.env_is_tainted:
            return _deny_sib(
                "Tainted security environment variable alongside an upload.")
        if seg.is_compound_header:
            return _deny_sib(
                f"Compound control-flow header {seg.raw_text!r} cannot be chained with an upload."
            )
        if seg.is_assignment_only or seg.is_lookup_query:
            return (True, "")
        if seg.command_head is not None and (
                seg.command_head.has_dynamic_expansion or
                seg.command_head.literal_value is None):
            return _deny_sib(
                f"Dynamic command head {seg.raw_text!r} cannot be chained with an upload."
            )
        exe = normalize_exe_base(seg.executable)
        if exe in _SAFE_PURE_BUILTINS or exe in _SAFE_READONLY_UTILS:
            return (True, "")
        if exe == "printf":
            return is_safe_printf_builtin(seg)
        if exe in ("cd", "pushd", "popd"):
            return is_static_cd_builtin(seg)
        raw = seg.raw_text.strip()
        if seg.parsed_git is not None:
            pg = seg.parsed_git
            if pg.is_prohibited_remote_plumbing:
                return _deny_sib(
                    f"Prohibited git plumbing subcommand {pg.subcommand!r}.")
            if pg.has_unsafe_config_override:
                return _deny_sib(
                    pg.unsafe_config_reasons[0] if pg.
                    unsafe_config_reasons else "Unsafe git config override.")
            if pg.mutates_head_or_refs:
                return _deny_sib(
                    f"Potentially HEAD/ref-mutating git command {raw!r}.")
            if pg.is_help_or_query and not is_static_git_help(seg):
                return _deny_sib(
                    f"Dynamic expansion before help flag in git command {raw!r}."
                )
            return (True, "")
        if seg.parsed_repo is not None:
            pr = seg.parsed_repo
            if pr.has_unknown_flag_or_alias:
                return _deny_sib(pr.unknown_reasons[0] if pr.unknown_reasons
                                 else "Unrecognized repo flag/alias.")
            if pr.mutates_head_or_refs:
                return _deny_sib(
                    f"Potentially state-mutating repo command {raw!r}.")
            if pr.is_help_or_query and not is_static_repo_help(seg):
                return _deny_sib(
                    f"Dynamic expansion before help flag in repo command {raw!r}."
                )
            return (True, "")
        if exe in EMU_CLI_EXES:
            if _is_readonly_emu_cli_segment(seg):
                return (True, "")
            return _deny_sib(f"Non-read-only emu-dev-cli command {raw!r}.")
        return _deny_sib(
            f"Unallowlisted sibling command {raw!r} cannot be chained with an upload."
        )


DEFAULT_SIBLING_POLICY: Final[SiblingSegmentSafetyPolicy] = (
    SiblingSegmentSafetyPolicy())

__all__ = [
    "DEFAULT_SIBLING_POLICY",
    "SUDO_PROTECTED_EXECUTABLES",
    "SiblingSegmentSafetyPolicy",
    "UploadSegmentKind",
    "WRITE_REDIRECT_OPS",
    "classify_upload_segment",
    "contains_actor_policy_flag",
    "extract_windows_cd_slash_d_target",
    "has_file_writing_redirect",
    "has_unquoted_brace_expansion",
    "is_absolute_path_literal",
    "is_safe_printf_builtin",
    "is_static_cd_builtin",
    "is_static_git_help",
    "is_static_repo_help",
    "is_sudo_protected_executable",
    "is_write_redirect",
    "normalize_exe_base",
    "strip_emu_cli_globals",
    "token_has_word_expansion",
    "token_is_dynamic",
]
