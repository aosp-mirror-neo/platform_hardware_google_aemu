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

from commands.harness.upload_sibling_policy import (
    HELP_FLAGS,
    normalize_exe_base,
    strip_emu_cli_globals,
)
from core.actor_policy import ActorPolicy, resolve_actor_policy
from core.shell_segments import (
    ScannedShellSegment,
    SegmentOrigin,
    iter_normalized_shell_segments,
)

_BAZEL_EXES: Final[frozenset[str]] = frozenset({"bazel", "bazelisk"})
GERRIT_CLI_EXES: Final[frozenset[str]] = frozenset({
    "gemini-agents-gerrit",
    "gerrit",
})
GERRIT_BOOL_GLOBAL_FLAGS: Final[frozenset[str]] = frozenset({
    "--debug",
    "--dry-run",
    "--json",
    "--no-color",
    "--quiet",
    "--staging",
    "--verbose",
    "--yes",
    "-q",
    "-v",
    "-y",
})
GERRIT_VALUE_GLOBAL_FLAGS: Final[frozenset[str]] = frozenset({
    "--config",
    "--format",
    "--gerrit-addr",
    "--gitiles-addr",
    "--host",
})
GERRIT_COMMENTS_PUBLISH_VALUE_FLAGS: Final[frozenset[str]] = frozenset({
    "--add-to-attention-set",
    "--batch-payload",
    "--change",
    "--config",
    "--drafts",
    "--file",
    "--format",
    "--gerrit-addr",
    "--gitiles-addr",
    "--host",
    "--line",
    "--message",
    "--patchset",
    "--reason",
    "--revision",
    "--tag",
    "-m",
})


def strip_gerrit_leading_flags(
    args: Sequence[str],
) -> tuple[tuple[str, ...], str | None]:
    """Strips allowlisted `gerrit` leading global flags; fails closed."""
    idx = 0
    n = len(args)
    while idx < n:
        tok = args[idx]
        if tok == "--" or not tok.startswith("-"):
            break
        if tok in HELP_FLAGS:
            return (tuple(args[idx:]), None)
        if "=" in tok:
            flag_name = tok.split("=", 1)[0]
            if flag_name in GERRIT_VALUE_GLOBAL_FLAGS:
                idx += 1
                continue
            return ((), f"Unrecognized leading gerrit flag {flag_name!r}.")
        if tok in GERRIT_BOOL_GLOBAL_FLAGS:
            idx += 1
            continue
        if tok in GERRIT_VALUE_GLOBAL_FLAGS:
            if idx + 1 >= n:
                return ((),
                        f"Missing operand for leading gerrit flag {tok!r}.")
            idx += 2
            continue
        return ((), f"Unrecognized leading gerrit flag {tok!r}.")
    return (tuple(args[idx:]), None)


def _is_top_level_rewritable(seg: ScannedShellSegment) -> bool:
    """Returns True if `seg` maps directly to a byte span in `command`."""
    return (seg.depth == 0 and seg.origin == SegmentOrigin.TOP_LEVEL and
            not seg.is_lookup_query and not seg.is_assignment_only and
            not seg.is_compound_header and seg.command_head is not None and
            not seg.wrapped_by_sudo and not seg.is_indirect_exec)


def _find_gerrit_publish_insert_offset(
    command: str,
    seg: ScannedShellSegment,
) -> int | None:
    """Returns exact byte offset after `publish` if rewrite applies, else None."""
    if not _is_top_level_rewritable(seg):
        return None
    exe = normalize_exe_base(seg.executable)
    toks = seg.arg_tokens
    if exe == "emu-dev-cli":
        rem, saw_ap = strip_emu_cli_globals(seg.argv[1:])
        if saw_ap or len(rem) < 3 or rem[0] not in ("gerrit", "cr"):
            return None
        offset = len(seg.argv[1:]) - len(rem) + 1
        sub_toks = toks[offset:]
    elif exe in GERRIT_CLI_EXES:
        sub_toks = toks
    else:
        return None

    sub_args = [
        t.unquoted_literal_value
        if t.unquoted_literal_value is not None else t.raw_text
        for t in sub_toks
    ]
    stripped_args, flag_err = strip_gerrit_leading_flags(sub_args)
    if flag_err is not None:
        return None
    consumed = len(sub_args) - len(stripped_args)
    if any(t.has_dynamic_expansion or t.unquoted_literal_value is None
           for t in sub_toks[:consumed]):
        return None
    sub_toks = sub_toks[consumed:]

    # Find literal `comments` followed by literal `publish`.
    if len(sub_toks) < 2:
        return None
    t0, t1 = sub_toks[0], sub_toks[1]
    if (t0.has_dynamic_expansion or t1.has_dynamic_expansion or
            t0.unquoted_literal_value != "comments" or
            t1.unquoted_literal_value != "publish"):
        return None
    tail_idx = 2
    while tail_idx < len(sub_toks):
        tail_tok = sub_toks[tail_idx]
        lit = tail_tok.unquoted_literal_value
        raw = tail_tok.raw_text
        if lit == "--":
            break
        if lit in ("-h", "--help"):
            return None
        if (lit is not None and
            (lit == "--notify" or lit.startswith("--notify="))) or (
                "--notify" in raw and not (
                    not tail_tok.has_dynamic_expansion and lit is not None and
                    "=" in lit and lit.split("=", 1)[0]
                    in GERRIT_COMMENTS_PUBLISH_VALUE_FLAGS)):
            return None
        if (not tail_tok.has_dynamic_expansion and
                lit in GERRIT_COMMENTS_PUBLISH_VALUE_FLAGS):
            tail_idx += 2
            continue
        tail_idx += 1
    ins = t1.end
    if 0 <= t1.start < ins <= len(command) and command[t1.start:ins].strip(
            "\"'") == "publish":
        return ins
    return None


def _find_bazel_test_insert_offset(
    command: str,
    seg: ScannedShellSegment,
) -> int | None:
    """Returns exact byte offset after `bazel ... test` token, or None."""
    if not _is_top_level_rewritable(seg):
        return None
    exe = normalize_exe_base(seg.executable)
    if exe not in _BAZEL_EXES:
        return None
    for i, tok in enumerate(seg.arg_tokens):
        if tok.has_dynamic_expansion:
            return None
        lit = tok.unquoted_literal_value
        if lit is None:
            return None
        if lit.startswith("-"):
            continue
        if lit != "test":
            return None
        # Check remaining args in THIS segment for existing `--test_output`.
        for rest in seg.arg_tokens[i + 1:]:
            rlit = rest.unquoted_literal_value or rest.raw_text
            if rlit == "--test_output" or rlit.startswith("--test_output="):
                return None
        ins = tok.end
        if 0 <= tok.start < ins <= len(
                command) and command[tok.start:ins].strip("\"'") == "test":
            return ins
        return None
    return None


def can_rewrite_gerrit_comments_publish(
    command: str,
    seg: ScannedShellSegment,
    actor_policy: ActorPolicy,
) -> bool:
    """Returns True if missing `--notify=OWNER` on `seg` can be injected."""
    if not actor_policy.can_review_gerrit:
        return False
    return _find_gerrit_publish_insert_offset(command, seg) is not None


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
    policy = actor_policy if actor_policy is not None else resolve_actor_policy(
    )

    if policy.can_review_gerrit:
        offsets = [
            ins for seg in parsed_segs
            if (ins := _find_gerrit_publish_insert_offset(command, seg)
               ) is not None
        ]
        if offsets:
            rewritten = command
            for ins in sorted(set(offsets), reverse=True):
                rewritten = (
                    f"{rewritten[:ins]} --notify=OWNER{rewritten[ins:]}")
            return (
                rewritten,
                "Auto-injected '--notify=OWNER' on gerrit comments "
                "publish (b/567559614)",
            )

    for seg in parsed_segs:
        ins = _find_bazel_test_insert_offset(command, seg)
        if ins is not None:
            rewritten = (f"{command[:ins]} --test_output=errors{command[ins:]}")
            return (
                rewritten,
                "Auto-injected '--test_output=errors' on bazel test for "
                "immediate failure diagnostics",
            )
    return None
