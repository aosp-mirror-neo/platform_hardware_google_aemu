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
"""Pure zero-I/O token-span offset scanner for `gerrit comments publish`."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from commands.harness.cli_guard_policy import (
    resolve_cli_subcommand,
    scan_flag_slice,
)
from commands.harness.emu_cli_readonly_policy import unwrap_emu_cli_prefix
from commands.harness.gerrit_cli_tables import (
    EMU_CLI_EXES,
    GERRIT_BOOL_GLOBAL_FLAGS,
    GERRIT_CLI_EXES,
    GERRIT_VALUE_GLOBAL_FLAGS,
    get_group_value_flags,
)
from commands.harness.shell_token_policy import (
    HELP_FLAGS,
    normalize_exe_base,
    normalize_flag_args,
    token_can_word_split,
    token_has_word_expansion,
)
from core.shell_segments import ScannedShellSegment, SegmentOrigin

__PURE_ZERO_IO__: Final[bool] = True


def is_top_level_rewritable(seg: ScannedShellSegment) -> bool:
    """Returns True if `seg` maps directly to a character span in `command`."""
    return (seg.depth == 0 and seg.origin == SegmentOrigin.TOP_LEVEL and
            not seg.is_lookup_query and not seg.is_assignment_only and
            not seg.is_compound_header and seg.command_head is not None and
            not seg.wrapped_by_sudo and not seg.is_indirect_exec)


def _has_help_or_notify_flag(
    flag_operands: Sequence[tuple[str, str | None]],
) -> bool:
    """Returns True if any scanned option name is help/version or `--notify`."""
    return any(
        name in HELP_FLAGS or name == "--notify"
        for name, _ in flag_operands)


def find_gerrit_publish_insert_offset(
    command: str,
    seg: ScannedShellSegment,
) -> int | None:
    """Returns exact character offset after `publish` if rewrite applies.

    Delegates option stripping, short-flag clustering, and word-expansion checks
    directly to `cli_guard_policy` (`resolve_cli_subcommand` / `scan_flag_slice`)
    so the guard evaluator and rewriter share one authoritative flag scanner.
    """
    if not is_top_level_rewritable(seg):
        return None
    exe = normalize_exe_base(seg.executable)
    toks = seg.arg_tokens
    if exe in EMU_CLI_EXES:
        prefix = unwrap_emu_cli_prefix(seg.argv[1:], toks)
        if prefix.saw_actor_policy or prefix.saw_separator:
            return None
        if any(token_can_word_split(t) for t in toks[:prefix.consumed_globals]):
            return None
        if len(prefix.rem) < 3 or prefix.rem[0].lower() not in ("gerrit", "cr"):
            return None
        sub_toks = toks[prefix.subcmd_offset + 1:]
    elif exe in GERRIT_CLI_EXES:
        sub_toks = toks
    else:
        return None

    sub_args = normalize_flag_args([t.raw_text for t in sub_toks], sub_toks)
    dyn_set = frozenset(
        i for i, t in enumerate(sub_toks) if token_has_word_expansion(t))
    unq_set = frozenset(
        i for i, t in enumerate(sub_toks) if token_can_word_split(t))

    resolved, err = resolve_cli_subcommand(
        sub_args,
        GERRIT_BOOL_GLOBAL_FLAGS,
        GERRIT_VALUE_GLOBAL_FLAGS,
        dyn_set,
        unq_set,
        offset=0,
        trust_lexer=True,
        tool_label="gerrit",
    )
    if err is not None or resolved is None or resolved.saw_separator:
        return None
    comments_tok = sub_toks[resolved.sub_idx]
    if (comments_tok.has_dynamic_expansion or
            comments_tok.unquoted_literal_value != "comments"):
        return None

    # Phase 1: scan options between `comments` and `publish` (forbid `--`).
    phase1 = scan_flag_slice(
        sub_args,
        get_group_value_flags("comments"),
        start=resolved.sub_idx + 1,
        stop_at_first_pos=True,
        dyn_set=dyn_set,
        unq_set=unq_set,
        trust_lexer=True,
        cmd_label="gerrit comments",
        shell_tokens=sub_toks,
    )
    if (phase1.error is not None or not phase1.pos_before_sep or
            _has_help_or_notify_flag(phase1.flag_operands)):
        return None
    pub_idx, _ = phase1.pos_before_sep[0]
    pub_tok = sub_toks[pub_idx]
    if (pub_tok.has_dynamic_expansion or
            pub_tok.unquoted_literal_value != "publish"):
        return None

    # Phase 2: scan options after `publish` stopping at `--`. Reject if any
    # help/notify flag appears OR a pre-`--` positional token is dynamic (so a
    # double-quoted `"$EXTRA"` cannot inject or override `--notify` at runtime).
    phase2 = scan_flag_slice(
        sub_args,
        get_group_value_flags("comments", action="publish"),
        start=pub_idx + 1,
        dyn_set=dyn_set,
        unq_set=unq_set,
        trust_lexer=True,
        cmd_label="gerrit comments publish",
        shell_tokens=sub_toks,
    )
    if phase2.error is not None or _has_help_or_notify_flag(
            phase2.flag_operands):
        return None
    if any(p_idx in dyn_set for p_idx, _ in phase2.pos_before_sep):
        return None
    ins = pub_tok.end
    if (0 <= pub_tok.start < ins <= len(command) and
            command[pub_tok.start:ins].strip("\"'") == "publish"):
        return ins
    return None


__all__ = [
    "find_gerrit_publish_insert_offset",
    "is_top_level_rewritable",
]
