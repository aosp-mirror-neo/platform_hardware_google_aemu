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

from commands.harness.curl_rest_classifier import (
    CURL_GUARD_PREFIX,
    CurlRestRequestClassifier,
    is_curl_executable,
)
from commands.harness.gerrit_cli_guards import (
    CHAT_CLI_EXES,
    CRITIQUE_EXES,
    GERRILLA_EXES,
    GERRIT_CLI_EXES,
    evaluate_chat_cli_command,
    evaluate_critique_command,
    evaluate_gerrit_subcommand,
    evaluate_gerrilla_command,
)
from commands.harness.upload_segment_checks import check_common_segment_security
from commands.harness.upload_sibling_policy import (
    normalize_exe_base,
    strip_emu_cli_globals,
    token_is_dynamic,
)
from core.actor_policy import ActorPolicy, resolve_actor_policy
from core.shell_segments import (
    ScannedShellSegment,
    iter_normalized_shell_segments,
)

_REST_CLASSIFIER: Final[CurlRestRequestClassifier] = CurlRestRequestClassifier()


def _dynamic_arg_indices(seg: ScannedShellSegment) -> frozenset[int]:
    """Returns indices into `seg.argv[1:]` whose lexer tokens are dynamic."""
    return frozenset(
        idx for idx, tok in enumerate(seg.arg_tokens) if token_is_dynamic(tok))


def _resolve_python_script(
    tail: Sequence[str],
) -> tuple[int, str, tuple[str, ...]] | None:
    """Finds `(script_idx, normalized_name, script_tail)` in python `tail`."""
    py_idx = 0
    while py_idx < len(tail):
        ptok = tail[py_idx]
        if ptok == "--":
            script_idx = py_idx + 1 if py_idx + 1 < len(tail) else None
            break
        if ptok in ("-W", "-X", "--check-hash-based-pycs"):
            py_idx += 2
            continue
        if not ptok.startswith("-"):
            script_idx = py_idx
            break
        py_idx += 1
    else:
        return None
    if script_idx is None:
        return None
    s_norm = normalize_exe_base(tail[script_idx])
    return (script_idx, s_norm, tuple(tail[script_idx + 1:]))


def _dispatch_cli_target(
    command: str,
    seg: ScannedShellSegment,
    exe: str,
    tail: Sequence[str],
    actor_policy: ActorPolicy,
    *,
    allow_missing_notify_rewrite: bool,
    dyn_indices: frozenset[int],
) -> tuple[bool, str] | None:
    """Dispatches a resolved CLI executable and args to its guardrail."""
    if is_curl_executable(exe):
        return _REST_CLASSIFIER.classify_invocation(
            exe, tail, actor_policy, dynamic_indices=dyn_indices)
    if exe in GERRIT_CLI_EXES:
        return evaluate_gerrit_subcommand(
            command,
            seg,
            tail,
            actor_policy,
            allow_missing_notify_rewrite=allow_missing_notify_rewrite,
            dynamic_indices=dyn_indices,
        )
    if exe in GERRILLA_EXES:
        return evaluate_gerrilla_command(tail, actor_policy)
    if exe in CRITIQUE_EXES:
        return evaluate_critique_command(
            tail, actor_policy, dynamic_indices=dyn_indices)
    if exe in CHAT_CLI_EXES:
        return evaluate_chat_cli_command(exe, tail, actor_policy)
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
    tail = seg.argv[1:]
    dyn_indices = _dynamic_arg_indices(seg)

    if exe == "emu-dev-cli":
        rem, _ = strip_emu_cli_globals(tail)
        if rem and rem[0].lower() in ("gerrit", "cr"):
            offset = len(tail) - len(rem) + 1
            sub_dyn = frozenset(
                i - offset for i in dyn_indices if i >= offset)
            return evaluate_gerrit_subcommand(
                command,
                seg,
                rem[1:],
                actor_policy,
                allow_missing_notify_rewrite=allow_missing_notify_rewrite,
                dynamic_indices=sub_dyn,
            )
        return None

    direct = _dispatch_cli_target(
        command,
        seg,
        exe,
        tail,
        actor_policy,
        allow_missing_notify_rewrite=allow_missing_notify_rewrite,
        dyn_indices=dyn_indices,
    )
    if direct is not None:
        return direct

    if exe.startswith(("python", "py")) and tail:
        resolved = _resolve_python_script(tail)
        if resolved is None:
            return None
        script_idx, s_norm, s_tail = resolved
        sub_dyn = frozenset(
            i - (script_idx + 1) for i in dyn_indices if i > script_idx)
        return _dispatch_cli_target(
            command,
            seg,
            s_norm,
            s_tail,
            actor_policy,
            allow_missing_notify_rewrite=False,
            dyn_indices=sub_dyn,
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
    policy = actor_policy if actor_policy is not None else resolve_actor_policy(
    )
    segs = (tuple(segments) if segments is not None else tuple(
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
