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

from core.shell_lexer import QuoteKind, ShellRedirect, ShellToken
from core.shell_segments import ScannedShellSegment, SegmentOrigin

__PURE_ZERO_IO__: Final[bool] = True

# Pre-subcommand global flags accepted by `emu-dev-cli`.
_EMU_GLOBAL_BOOL_FLAGS: Final[frozenset[str]] = frozenset(
    "--enforce-formal-state-gate --json --no-color --quiet --verbose "
    "--version -q -v".split())
_EMU_GLOBAL_VALUE_FLAGS: Final[frozenset[str]] = frozenset(
    {"--config", "--log-file"})
HELP_FLAGS: Final[frozenset[str]] = frozenset({"-h", "--help", "--version"})
WRITE_REDIRECT_OPS: Final[frozenset[str]] = frozenset(
    {">", ">>", ">|", "&>", "&>>", "<>"})
_SAFE_SINK_TARGETS: Final[frozenset[str]] = frozenset({"/dev/null"})
_SAFE_PURE_BUILTINS: Final[frozenset[str]] = frozenset({":", "echo", "true"})
# Pure read-only text search utility with zero write or command-exec flags;
# preserves `tests/review_swarm_test.py` (`grep -C 3 ... ; repo upload`).
_SAFE_READONLY_UTILS: Final[frozenset[str]] = frozenset({"grep"})
_SAFE_EMU_TOP_QUERY_CMDS: Final[frozenset[str]] = frozenset(
    {"status", "version"})
_SAFE_EMU_GERRIT_READONLY: Final[frozenset[str]] = frozenset(
    {"comments", "diff", "info", "list", "show", "status"})
_SAFE_EMU_WORKFLOW_READONLY: Final[frozenset[str]] = frozenset(
    {"list", "show", "status"})
_SAFE_EMU_HARNESS_READONLY: Final[frozenset[str]] = frozenset(
    {"presets", "status"})
_GLOB_CHARS: Final[frozenset[str]] = frozenset({"*", "?", "["})
_WIN_ABS_RE: Final[re.Pattern[str]] = re.compile(r"\A(?:[A-Za-z]:[/\\]|\\\\)")

# Executables guarded against `sudo` prefix execution.
SUDO_PROTECTED_EXECUTABLES: Final[frozenset[str]] = frozenset(
    "buganizer critique curl emu-dev-cli gchat gemini-agents-critique "
    "gemini-agents-gchat gemini-agents-gerrit gerrit gerrilla git gob-curl "
    "gob_curl issues issues-cli mise repo".split())


class UploadSegmentKind(str, Enum):
    """Category of detected upload segment."""

    GIT_PUSH = "git_push"
    REPO_UPLOAD = "repo_upload"
    EMU_GERRIT_UPLOAD = "emu_gerrit_upload"
    EMU_FLAKINESS_UPLOAD = "emu_flakiness_upload"
    EMU_TIDY_UPLOAD = "emu_tidy_upload"
    MISE_UPLOAD = "mise_upload"


def normalize_exe_base(exe: str | None) -> str:
    """Normalizes a command executable basename without script extensions."""
    if not exe:
        return ""
    base = exe.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    low = base.lower()
    for suffix in (".exe", ".cmd", ".bat", ".par", ".py"):
        if low.endswith(suffix):
            low = low[:-len(suffix)]
            break
    return low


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
    # Use ASCII digit check so Unicode digits (e.g. `²`) stay write targets.
    if lit == "-" or (lit.isascii() and lit.isdigit()):
        return False
    # GNU Bash only moves `N-` when unquoted; `>&"2-"` writes literal file `2-`.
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


def has_unquoted_brace_expansion(tok: ShellToken) -> bool:
    """True when unquoted word parts can trigger Bash brace expansion."""
    # NUL separator prevents quoted fragments (`{1."".2}`) from creating `..`.
    unq = "\x00".join(p.literal_value or ""
                      for p in tok.parts
                      if p.kind == QuoteKind.UNQUOTED)
    opens: list[int] = []
    for idx, ch in enumerate(unq):
        if ch == "{":
            opens.append(idx)
        elif ch == "}" and opens and ("," in (inner := unq[opens.pop() + 1:idx])
                                      or ".." in inner):
            return True
    return False


def token_is_dynamic(tok: ShellToken) -> bool:
    """Returns True when `tok` is dynamic, unterminated, or contains NUL."""
    return (tok.unterminated or tok.has_nul_byte or tok.has_dynamic_expansion or
            tok.unquoted_literal_value is None)


def token_has_word_expansion(tok: ShellToken) -> bool:
    """True when `tok` triggers dynamic, unquoted glob, or brace expansion."""
    return (token_is_dynamic(tok) or tok.has_unquoted_glob or
            has_unquoted_brace_expansion(tok))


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


def strip_emu_cli_globals(args: Sequence[str],) -> tuple[tuple[str, ...], bool]:
    """Strips `emu-dev-cli` pre-subcommand globals; flags `--actor-policy`."""
    idx = 0
    n = len(args)
    saw_actor_policy = contains_actor_policy_flag(args)
    while idx < n:
        tok = args[idx]
        if tok == "--":
            break
        if tok in _EMU_GLOBAL_BOOL_FLAGS:
            idx += 1
            continue
        if "=" in tok and tok.split("=", 1)[0] in _EMU_GLOBAL_VALUE_FLAGS:
            idx += 1
            continue
        if tok in _EMU_GLOBAL_VALUE_FLAGS:
            idx += 2 if idx + 1 < n else 1
            continue
        if tok.startswith("-") and tok not in HELP_FLAGS:
            break
        break
    return (tuple(args[idx:]), saw_actor_policy)


def contains_actor_policy_flag(args: Sequence[str]) -> bool:
    """Returns True if any argv token passes `--actor-policy[=...]`."""
    for tok in args:
        if tok == "--actor-policy" or tok.startswith("--actor-policy="):
            return True
    return False


def is_pure_help_args(args: Sequence[str]) -> bool:
    """Returns True only for `[subcmd...] (--help|-h|--version)` calls."""
    if not args or args[-1] not in HELP_FLAGS:
        return False
    prefix = args[:-1]
    if len(prefix) > 3:
        return False
    return all(
        bool(tok) and not tok.startswith("-") and
        tok.replace("-", "").replace("_", "").isalpha() for tok in prefix)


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
    if exe == "emu-dev-cli":
        rem, _ = strip_emu_cli_globals(tail)
        if not rem or is_pure_help_args(rem):
            return None
        if rem[0] in ("gerrit", "cr"):
            g_idx = 1
            while g_idx < len(rem):
                gtok = rem[g_idx]
                if gtok == "--host" and g_idx + 1 < len(rem):
                    g_idx += 2
                    continue
                if gtok.startswith("--host="):
                    g_idx += 1
                    continue
                break
            if g_idx < len(rem) and rem[g_idx] == "upload":
                return UploadSegmentKind.EMU_GERRIT_UPLOAD
        if (len(rem) >= 2 and rem[0] == "flakiness" and rem[1] == "fix" and
                "--upload" in rem[2:]):
            return UploadSegmentKind.EMU_FLAKINESS_UPLOAD
        if (len(rem) >= 2 and rem[0] == "tidy" and rem[1] == "fix" and
                "--upload" in rem[2:]):
            return UploadSegmentKind.EMU_TIDY_UPLOAD
        return None
    if exe == "mise":
        if is_pure_help_args(tail):
            return None
        rest = tail[1:] if tail and tail[0] == "run" else tail
        if rest and rest[0] in ("presubmit", "submit"):
            return UploadSegmentKind.MISE_UPLOAD
    return None


def is_safe_printf_builtin(seg: ScannedShellSegment) -> tuple[bool, str]:
    """Rejects `printf -v` / `-v<name>` variable mutation before `--`."""
    for tok in seg.arg_tokens:
        if token_has_word_expansion(tok):
            return (False, f"Dynamic/glob/brace option {tok.raw_text!r} in "
                    "'printf' cannot be chained with an upload.")
        lit = tok.unquoted_literal_value or ""
        if lit == "--":
            break
        if lit == "-v" or (lit.startswith("-v") and len(lit) > 2):
            return (False, f"'printf -v' variable assignment in "
                    f"{seg.raw_text.strip()!r} is disallowed alongside an "
                    "upload.")
        if not lit.startswith("-") or lit == "-":
            break
    return (True, "")


def _is_readonly_emu_cli_segment(seg: ScannedShellSegment) -> bool:
    """Returns True strictly for allowlisted read-only `emu-dev-cli` queries."""
    rem, saw_ap = strip_emu_cli_globals(seg.argv[1:])
    if saw_ap:
        return False
    if not rem or rem[0] in HELP_FLAGS or is_pure_help_args(rem):
        return True
    cmd, n = rem[0], len(rem)
    if cmd in _SAFE_EMU_TOP_QUERY_CMDS:
        return True
    if cmd in ("gerrit", "cr") and n >= 2:
        if rem[1] in _SAFE_EMU_GERRIT_READONLY:
            return not (rem[1] == "comments" and n >= 3 and rem[2]
                        in ("publish", "post", "reply", "resolve", "delete"))
        return rem[1] == "stack" and n >= 3 and rem[2] in ("status", "list")
    if cmd == "workflow" and n >= 2:
        return rem[1] in _SAFE_EMU_WORKFLOW_READONLY
    if cmd == "harness" and n >= 2:
        return rem[1] in _SAFE_EMU_HARNESS_READONLY
    if cmd == "docs" and n >= 2 and rem[1] == "lint":
        return "--fix" not in rem[2:]
    if cmd == "tidy" and n >= 2 and rem[1] == "check":
        return True
    return cmd == "source-directory" and n >= 2 and rem[1] in ("list", "show",
                                                               "get")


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
        if exe == "emu-dev-cli":
            if _is_readonly_emu_cli_segment(seg):
                return (True, "")
            return _deny_sib(f"Non-read-only emu-dev-cli command {raw!r}.")
        return _deny_sib(
            f"Unallowlisted sibling command {raw!r} cannot be chained with an upload."
        )


DEFAULT_SIBLING_POLICY: Final[SiblingSegmentSafetyPolicy] = (
    SiblingSegmentSafetyPolicy())
