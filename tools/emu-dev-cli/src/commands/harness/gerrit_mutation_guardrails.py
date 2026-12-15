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
"""Fail-closed `ActorPolicy`-keyed Gerrit, Critique, Chat, and REST guardrails.

Public facade evaluating EVERY normalized `ScannedShellSegment` across
`iter_normalized_shell_segments` with zero early-return short-circuiting on
allowed segments.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from commands.harness.cli_guard_policy import (
    find_unquoted_in_prefix,
    shift_indices,
)
from commands.harness.curl_rest_classifier import (
    CurlRestRequestClassifier,
    is_curl_executable,
)
from commands.harness.emu_cli_readonly_policy import unwrap_emu_cli_prefix
from commands.harness.external_cli_guards import (
    evaluate_chat_cli_command,
    evaluate_critique_command,
    evaluate_gerrilla_command,
)
from commands.harness.external_cli_tables import (
    CHAT_CLI_EXES,
    CRITIQUE_EXES,
    GERRILLA_EXES,
)
from commands.harness.gerrit_cli_guards import evaluate_gerrit_subcommand
from commands.harness.gerrit_cli_tables import (
    CURL_GUARD_PREFIX,
    EMU_CLI_EXES,
    GERRIT_CLI_EXES,
)
from commands.harness.shell_token_policy import (
    HELP_FLAGS,
    normalize_exe_base,
    normalize_flag_args,
    token_can_word_split,
    token_has_word_expansion,
    token_is_dynamic,
)
from commands.harness.upload_segment_checks import check_common_segment_security
from commands.harness.upload_sibling_policy import is_sudo_protected_executable
from core.actor_policy import ActorPolicy, resolve_actor_policy
from core.shell_lexer import ShellToken
from core.shell_segments import (
    ScannedShellSegment,
    iter_normalized_shell_segments,
)
from core.shell_wrappers import PYTHON_BIN_RE, PYTHON_LAUNCHER_SPEC

_REST_CLASSIFIER: Final[CurlRestRequestClassifier] = CurlRestRequestClassifier()


def _curl_dynamic_arg_indices(seg: ScannedShellSegment) -> frozenset[int]:
    """Returns `arg_tokens` indices dynamic for `curl` (keeps glob handling)."""
    return frozenset(
        idx for idx, tok in enumerate(seg.arg_tokens) if token_is_dynamic(tok))


def _cli_dynamic_arg_indices(seg: ScannedShellSegment) -> frozenset[int]:
    """Returns `arg_tokens` indices with expansion, glob, or brace expansion."""
    return frozenset(
        idx for idx, tok in enumerate(seg.arg_tokens)
        if token_has_word_expansion(tok))


def _unquoted_dynamic_arg_indices(seg: ScannedShellSegment) -> frozenset[int]:
    """Returns `arg_tokens` indices vulnerable to IFS/glob/brace expansion."""
    return frozenset(
        idx for idx, tok in enumerate(seg.arg_tokens)
        if token_can_word_split(tok))


def _find_validated_python_script_idx(raw_tail: Sequence[str]) -> int | None:
    """Returns index of the script token after `core.shell_wrappers` validation.

    `core.shell_wrappers.consume_python_launcher` already flags any `-c`/`-m`/
    `-`/unknown/dynamic option (`is_indirect_exec=True`, blocked fail-closed by
    `check_common_segment_security`) and unwraps `repo`/`emu-dev-cli`/`__main__`
    directly to `seg.executable`. Remaining non-indirect `PYTHON_BIN_RE`
    invocations carry only static benign single-token flags (`-B`/`-u`/`-E`/
    `-s`/`-I`/`-3`) or help/version query flags before the script path.
    """
    for idx, tok in enumerate(raw_tail):
        if tok in PYTHON_LAUNCHER_SPEC.query_flags:
            return None
        if not tok.startswith("-"):
            return idx
    return None


def _evaluate_emu_dev_cli_args(
    command: str,
    seg: ScannedShellSegment,
    tail: Sequence[str],
    arg_tokens: Sequence[ShellToken],
    actor_policy: ActorPolicy,
    *,
    allow_missing_notify_rewrite: bool,
    cli_dyn_indices: frozenset[int],
    unq_dyn_indices: frozenset[int],
) -> tuple[bool, str] | None:
    """Evaluates `emu-dev-cli` global flags and dispatches `gerrit`/`cr`."""
    prefix = unwrap_emu_cli_prefix(tail, arg_tokens)
    if prefix.saw_actor_policy:
        return (
            False,
            f"{CURL_GUARD_PREFIX}: '--actor-policy' override in 'emu-dev-cli' "
            "is prohibited.",
        )
    bad_tok = find_unquoted_in_prefix(
        tail, prefix.consumed_globals, unq_dyn_indices)
    if bad_tok is not None:
        return (
            False,
            f"{CURL_GUARD_PREFIX}: Unquoted dynamic emu-dev-cli "
            f"leading flag operand {bad_tok!r} is prohibited.",
        )
    if not prefix.rem:
        return None
    if not prefix.saw_separator and prefix.rem[0] in HELP_FLAGS:
        return None
    # Post-`--` args still dispatch `gerrit`/`cr` directly to
    # `evaluate_gerrit_subcommand`, where `submit --help` stays allowed via
    # `is_pure_help_args` (only `gerrit -- submit --help` stays blocked).
    sub_raw = prefix.rem[0]
    if sub_raw.startswith("-"):
        return (
            False,
            f"{CURL_GUARD_PREFIX}: Unrecognized leading emu-dev-cli "
            f"flag {sub_raw!r}.",
        )
    if prefix.subcmd_offset in cli_dyn_indices:
        return (
            False,
            f"{CURL_GUARD_PREFIX}: Dynamic emu-dev-cli subcommand "
            f"{sub_raw!r} is prohibited.",
        )
    if sub_raw.lower() in ("gerrit", "cr"):
        offset = prefix.subcmd_offset + 1
        return evaluate_gerrit_subcommand(
            command,
            seg,
            prefix.rem[1:],
            actor_policy,
            allow_missing_notify_rewrite=allow_missing_notify_rewrite,
            dynamic_indices=shift_indices(cli_dyn_indices, offset),
            unquoted_dynamic_indices=shift_indices(unq_dyn_indices, offset),
            is_emu_cli=True,
            arg_tokens=arg_tokens[offset:],
            saw_parent_separator=prefix.saw_separator,
        )
    return None


def _dispatch_cli_target(
    command: str,
    seg: ScannedShellSegment,
    exe: str,
    raw_tail: Sequence[str],
    cli_tail: Sequence[str],
    arg_tokens: Sequence[ShellToken],
    actor_policy: ActorPolicy,
    *,
    allow_missing_notify_rewrite: bool,
    curl_dyn_indices: frozenset[int],
    cli_dyn_indices: frozenset[int],
    unq_dyn_indices: frozenset[int],
) -> tuple[bool, str] | None:
    """Dispatches a resolved CLI executable and args to its guardrail."""
    if exe in EMU_CLI_EXES:
        return _evaluate_emu_dev_cli_args(
            command,
            seg,
            cli_tail,
            arg_tokens,
            actor_policy,
            allow_missing_notify_rewrite=allow_missing_notify_rewrite,
            cli_dyn_indices=cli_dyn_indices,
            unq_dyn_indices=unq_dyn_indices,
        )
    if is_curl_executable(exe):
        return _REST_CLASSIFIER.classify_invocation(
            exe, raw_tail, actor_policy, dynamic_indices=curl_dyn_indices)
    if exe in GERRIT_CLI_EXES:
        return evaluate_gerrit_subcommand(
            command,
            seg,
            cli_tail,
            actor_policy,
            allow_missing_notify_rewrite=allow_missing_notify_rewrite,
            dynamic_indices=cli_dyn_indices,
            unquoted_dynamic_indices=unq_dyn_indices,
            arg_tokens=arg_tokens,
        )
    if exe in GERRILLA_EXES:
        return evaluate_gerrilla_command(cli_tail, actor_policy)
    if exe in CRITIQUE_EXES:
        return evaluate_critique_command(
            cli_tail,
            actor_policy,
            dynamic_indices=cli_dyn_indices,
            unquoted_dynamic_indices=unq_dyn_indices,
        )
    if exe in CHAT_CLI_EXES:
        return evaluate_chat_cli_command(
            exe,
            cli_tail,
            actor_policy,
            dynamic_indices=cli_dyn_indices,
            unquoted_dynamic_indices=unq_dyn_indices,
        )
    return None


def _evaluate_segment_guards(
    command: str,
    seg: ScannedShellSegment,
    actor_policy: ActorPolicy,
    *,
    allow_missing_notify_rewrite: bool,
) -> tuple[bool, str] | None:
    """Runs all fail-closed checks on one normalized `ScannedShellSegment`."""
    should_eval, err = check_common_segment_security(seg, CURL_GUARD_PREFIX)
    if err is not None:
        return (False, err)
    if not should_eval:
        return None

    exe = normalize_exe_base(seg.executable)
    raw_tail = seg.argv[1:]
    cli_tail = normalize_flag_args(raw_tail, seg.arg_tokens)
    curl_dyn = _curl_dynamic_arg_indices(seg)
    cli_dyn = _cli_dynamic_arg_indices(seg)
    unq_dyn = _unquoted_dynamic_arg_indices(seg)

    direct = _dispatch_cli_target(
        command,
        seg,
        exe,
        raw_tail,
        cli_tail,
        seg.arg_tokens,
        actor_policy,
        allow_missing_notify_rewrite=allow_missing_notify_rewrite,
        curl_dyn_indices=curl_dyn,
        cli_dyn_indices=cli_dyn,
        unq_dyn_indices=unq_dyn,
    )
    if direct is not None or exe in EMU_CLI_EXES:
        return direct

    if PYTHON_BIN_RE.match(exe) and raw_tail:
        script_idx = _find_validated_python_script_idx(raw_tail)
        if script_idx is None:
            return None
        if script_idx in cli_dyn:
            return (
                False,
                f"{CURL_GUARD_PREFIX}: Dynamic/glob/brace Python script path "
                f"{raw_tail[script_idx]!r} is prohibited.",
            )
        s_norm = normalize_exe_base(raw_tail[script_idx])
        if seg.wrapped_by_sudo and is_sudo_protected_executable(s_norm):
            return (
                False,
                f"{CURL_GUARD_PREFIX}: Wrapping {raw_tail[script_idx]!r} with "
                "'sudo' via Python launcher is prohibited.",
            )
        offset = script_idx + 1
        return _dispatch_cli_target(
            command,
            seg,
            s_norm,
            raw_tail[offset:],
            cli_tail[offset:],
            seg.arg_tokens[offset:],
            actor_policy,
            allow_missing_notify_rewrite=False,
            curl_dyn_indices=shift_indices(curl_dyn, offset),
            cli_dyn_indices=shift_indices(cli_dyn, offset),
            unq_dyn_indices=shift_indices(unq_dyn, offset),
        )
    return None


def evaluate_gerrit_mutation_command(
    command: str,
    *,
    actor_policy: ActorPolicy | None = None,
    segments: Sequence[ScannedShellSegment] | None = None,
    initial_cwd: str = ".",
    allow_missing_notify_rewrite: bool = False,
) -> tuple[bool, str] | None:
    """Evaluates EVERY shell segment for Gerrit/REST/CLI mutation safety.

    Never short-circuits on the first `ALLOW` verdict: returns `(False, msg)`
    on the first failing segment across the entire command, else `(True, msg)`
    if any guarded segment ran cleanly, else `None`.
    """
    if not command:
        return None
    policy = (
        actor_policy if actor_policy is not None else resolve_actor_policy())
    segs = (
        tuple(segments) if segments is not None else tuple(
            iter_normalized_shell_segments(command, initial_cwd=initial_cwd)))
    last_allow: str | None = None
    for seg in segs:
        verdict = _evaluate_segment_guards(
            command,
            seg,
            policy,
            allow_missing_notify_rewrite=allow_missing_notify_rewrite,
        )
        if verdict is None:
            continue
        allowed, reason = verdict
        if not allowed:
            return (False, reason)
        last_allow = reason
    return (True, last_allow) if last_allow is not None else None


__all__ = ["evaluate_gerrit_mutation_command"]
