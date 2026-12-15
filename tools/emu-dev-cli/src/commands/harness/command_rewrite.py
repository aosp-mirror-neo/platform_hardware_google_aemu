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
"""Pure segment-anchored PreToolUse command rewriting (`guardrails.py`).

Rewrites run strictly *after* all security evaluators (`gerrit_mutation_guardrails`,
`evaluate_git_commit_command`, `evaluate_upload_command`) return `ALLOW`.
Every rewrite anchors directly to a parsed top-level, non-query
`ScannedShellSegment` token span so quoted strings (e.g. `git commit -m "..."`,
`grep "bazel test"`), heredocs, comments, and `command -v`/`-V` lookups are
never modified, and Gerrit `--notify=OWNER` auto-injection is skipped whenever
`not actor_policy.can_review_gerrit`.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from commands.harness.publish_rewrite_offset import (
    find_gerrit_publish_insert_offset,
    is_top_level_rewritable,
)
from commands.harness.shell_token_policy import (
    normalize_exe_base,
    normalized_flag_arg,
    token_can_word_split,
)
from core.actor_policy import ActorPolicy, resolve_actor_policy
from core.shell_segments import (
    ScannedShellSegment,
    iter_normalized_shell_segments,
)

_BAZEL_EXES: Final[frozenset[str]] = frozenset({"bazel", "bazelisk"})
_BAZEL_BOOL_STARTUP_NAMES: Final[frozenset[str]] = frozenset({
    "autodetect_server_javabase",
    "batch",
    "batch_cpu_scheduling",
    "block_for_lock",
    "client_debug",
    "deep_execroot",
    "expand_configs_in_place",
    "fatal_event_bus_exceptions",
    "home_rc",
    "host_jvm_debug",
    "idle_server_tasks",
    "ignore_all_rc_files",
    "preemptible",
    "quiet",
    "shutdown_on_low_sys_mem",
    "system_rc",
    "watchfs",
    "windows_enable_symlinks",
    "workspace_rc",
    "write_command_log",
})
_BAZEL_BOOL_STARTUP_FLAGS: Final[frozenset[str]] = frozenset(
    {f"--{n}" for n in _BAZEL_BOOL_STARTUP_NAMES}
    | {f"--no{n}" for n in _BAZEL_BOOL_STARTUP_NAMES})
_BAZEL_VALUE_STARTUP_FLAGS: Final[frozenset[str]] = frozenset({
    "--bazelrc",
    "--blazerc",
    "--connect_timeout_secs",
    "--digest_function",
    "--failure_detail_out",
    "--host_jvm_args",
    "--host_jvm_profile",
    "--install_base",
    "--invocation_policy",
    "--io_nice_level",
    "--local_startup_timeout_secs",
    "--macos_qos_class",
    "--max_idle_secs",
    "--output_base",
    "--output_user_root",
    "--server_javabase",
    "--unix_digest_hash_attribute_name",
})


def _find_bazel_test_insert_offset(
    command: str,
    seg: ScannedShellSegment,
) -> int | None:
    """Returns exact character offset after `bazel ... test` token, or None."""
    if not is_top_level_rewritable(seg):
        return None
    exe = normalize_exe_base(seg.executable)
    if exe not in _BAZEL_EXES:
        return None
    idx = 0
    toks = seg.arg_tokens
    while idx < len(toks):
        tok = toks[idx]
        if token_can_word_split(tok):
            return None
        lit = tok.unquoted_literal_value
        if lit == "--":
            return None
        key = normalized_flag_arg(tok, tok.raw_text)
        if key.startswith("-") and "=" in key:
            name = key.split("=", 1)[0]
            if (name in _BAZEL_VALUE_STARTUP_FLAGS or
                    name in _BAZEL_BOOL_STARTUP_FLAGS):
                idx += 1
                continue
            return None
        if tok.has_dynamic_expansion or lit is None:
            return None
        if lit.startswith("-"):
            if lit in _BAZEL_BOOL_STARTUP_FLAGS:
                idx += 1
                continue
            if (lit in _BAZEL_VALUE_STARTUP_FLAGS and idx + 1 < len(toks) and
                    not token_can_word_split(toks[idx + 1])):
                idx += 2
                continue
            return None
        if lit != "test":
            return None
        for rest in toks[idx + 1:]:
            if (not rest.has_dynamic_expansion and
                    rest.unquoted_literal_value == "--"):
                break
            rlit = normalized_flag_arg(rest, rest.raw_text)
            if rlit == "--test_output" or rlit.startswith("--test_output="):
                return None
        ins = tok.end
        if (0 <= tok.start < ins <= len(command) and
                command[tok.start:ins].strip("\"'") == "test"):
            return ins
        return None
    return None


def rewrite_command_if_needed(
    command: str,
    *,
    actor_policy: ActorPolicy | None = None,
    segments: Sequence[ScannedShellSegment] | None = None,
) -> tuple[str, str] | None:
    """Transparently rewrites parsed top-level `ScannedShellSegment` commands.

    Skips `is_lookup_query == True` (`command -v`/`-V`), quoted strings,
    comments, heredoc bodies, and nested substitutions. Skips Gerrit
    `--notify=OWNER` auto-injection whenever `not actor_policy.can_review_gerrit`.
    """
    if not command:
        return None
    parsed_segs = (tuple(segments) if segments is not None else tuple(
        iter_normalized_shell_segments(command)))
    policy = (
        actor_policy if actor_policy is not None else resolve_actor_policy())

    edits: list[tuple[int, str]] = []
    reasons: list[str] = []
    if policy.can_review_gerrit:
        g_offsets = sorted({
            ins for seg in parsed_segs
            if (ins := find_gerrit_publish_insert_offset(command, seg)
               ) is not None
        })
        if g_offsets:
            edits.extend((ins, " --notify=OWNER") for ins in g_offsets)
            reasons.append(
                "Auto-injected '--notify=OWNER' on gerrit comments "
                "publish (b/567559614)")

    b_offsets = sorted({
        ins for seg in parsed_segs
        if (ins := _find_bazel_test_insert_offset(command, seg)) is not None
    })
    if b_offsets:
        edits.extend((ins, " --test_output=errors") for ins in b_offsets)
        reasons.append(
            "Auto-injected '--test_output=errors' on bazel test for "
            "immediate failure diagnostics")

    if not edits:
        return None
    rewritten = command
    for ins, insertion in sorted(edits, key=lambda e: e[0], reverse=True):
        rewritten = f"{rewritten[:ins]}{insertion}{rewritten[ins:]}"
    return (rewritten, "; ".join(reasons))


__all__ = ["rewrite_command_if_needed"]
