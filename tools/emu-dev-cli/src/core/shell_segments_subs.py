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
"""Pure zero-I/O recursive substitution/redirect/case extraction helpers.

Internal helper module; downstream callers should import via
`core.shell_segments`.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from types import MappingProxyType
from typing import Final

from core.shell_lexer import (
    CaseArm,
    HeredocRedirect,
    ShellCommandSpan,
    ShellRedirect,
    SubstitutionKind,
    SubstitutionSpan,
    lex_shell_command,
)
from core.shell_segments_indirect import NestedScriptBody
from core.shell_segments_state import ShellFrameState
from core.shell_segments_types import (
    MAX_SUBSTITUTION_DEPTH,
    ScannedShellSegment,
    SegmentOrigin,
)

__PURE_ZERO_IO__: Final[bool] = True

ScriptWalkFn = Callable[
    [str, ShellFrameState, int, SegmentOrigin, bool],
    tuple[list[ScannedShellSegment], bool],
]

_CONTAINER_SUB_KINDS: Final[frozenset[SubstitutionKind]] = frozenset({
    SubstitutionKind.ARITHMETIC,
    SubstitutionKind.LOCALE_QUOTE,
    SubstitutionKind.PARAMETER,
})

_EXEC_SUB_ORIGINS: Final[Mapping[SubstitutionKind,
                                 SegmentOrigin]] = (MappingProxyType({
                                     SubstitutionKind.BACKTICK:
                                         SegmentOrigin.BACKTICK,
                                     SubstitutionKind.COMMAND:
                                         SegmentOrigin.CMD_SUB,
                                     SubstitutionKind.PROCESS_IN:
                                         SegmentOrigin.PROC_IN,
                                     SubstitutionKind.PROCESS_OUT:
                                         SegmentOrigin.PROC_OUT,
                                 }))

_SLICE_SUB_PREFIXES: Final[Mapping[SubstitutionKind, str]] = MappingProxyType({
    SubstitutionKind.COMMAND: "$(",
    SubstitutionKind.PROCESS_IN: "<(",
    SubstitutionKind.PROCESS_OUT: ">(",
})


def emit_sub_span(
    sub: SubstitutionSpan,
    frame: ShellFrameState,
    depth: int,
    *,
    max_depth: int,
    walk_fn: ScriptWalkFn,
    origin_override: SegmentOrigin | None = None,
    strict_posix: bool = False,
) -> tuple[list[ScannedShellSegment], bool]:
    """Lowers one `SubstitutionSpan` to post-order child segments."""
    if sub.kind in _EXEC_SUB_ORIGINS:
        next_depth = depth + 1
        if next_depth > max_depth:
            return ([], True)
        origin = (origin_override if origin_override is not None else
                  _EXEC_SUB_ORIGINS[sub.kind])
        return walk_fn(sub.inner_text, frame.clone(), next_depth, origin,
                       strict_posix)
    if sub.kind not in _CONTAINER_SUB_KINDS:
        return ([], False)
    next_depth = depth + 1
    if sub.children and next_depth > max_depth:
        return ([], True)
    if sub.kind == SubstitutionKind.PARAMETER:
        child_ov = origin_override or SegmentOrigin.PARAM_SUB
    elif sub.kind == SubstitutionKind.ARITHMETIC:
        child_ov = origin_override or SegmentOrigin.ARITH_SUB
    else:
        child_ov = origin_override
    out: list[ScannedShellSegment] = []
    overflow = False
    for child in sub.children:
        if child.kind in _EXEC_SUB_ORIGINS:
            c_segs, c_over = walk_fn(
                child.inner_text,
                frame.clone(),
                next_depth,
                child_ov or _EXEC_SUB_ORIGINS[child.kind],
                strict_posix,
            )
            out.extend(c_segs)
            overflow = overflow or c_over
        elif child.kind in _CONTAINER_SUB_KINDS:
            c_segs, c_over = emit_sub_span(
                child,
                frame,
                next_depth,
                max_depth=max_depth,
                walk_fn=walk_fn,
                origin_override=child_ov,
                strict_posix=strict_posix,
            )
            out.extend(c_segs)
            overflow = overflow or c_over
    return (out, overflow)


def emit_span_substitutions(
    span: ShellCommandSpan,
    frame: ShellFrameState,
    depth: int,
    *,
    max_depth: int,
    walk_fn: ScriptWalkFn,
    strict_posix: bool,
) -> tuple[list[ScannedShellSegment], bool]:
    """Emits nested segments from word tokens, herestrings, and heredocs."""
    hs_keys = {(s.start, s.end, s.kind)
               for hs in span.herestrings
               for s in hs.substitutions}
    out: list[ScannedShellSegment] = []
    overflow = False
    seen: set[tuple[int, int, str]] = set()
    for sub in span.substitutions:
        key = (sub.start, sub.end, sub.kind.value)
        if key in seen:
            continue
        seen.add(key)
        ov = (SegmentOrigin.HERESTRING_EXPANSION if
              (sub.start, sub.end, sub.kind) in hs_keys else None)
        segs, over = emit_sub_span(
            sub,
            frame,
            depth,
            max_depth=max_depth,
            walk_fn=walk_fn,
            origin_override=ov,
            strict_posix=strict_posix,
        )
        out.extend(segs)
        overflow = overflow or over
    for hdoc in span.heredocs:
        if hdoc.delimiter_quoted:
            continue
        segs, over = emit_heredoc_subs(
            hdoc,
            frame,
            depth,
            max_depth=max_depth,
            walk_fn=walk_fn,
            strict_posix=strict_posix,
        )
        out.extend(segs)
        overflow = overflow or over
    return (out, overflow)


def emit_heredoc_subs(
    hdoc: HeredocRedirect,
    frame: ShellFrameState,
    depth: int,
    *,
    max_depth: int,
    walk_fn: ScriptWalkFn,
    strict_posix: bool,
) -> tuple[list[ScannedShellSegment], bool]:
    """Extracts nested substitutions from an unquoted `HeredocRedirect`."""
    if hdoc.delimiter_quoted:
        return ([], False)
    out: list[ScannedShellSegment] = []
    overflow = False
    for sub in hdoc.substitutions:
        segs, over = emit_sub_span(
            sub,
            frame,
            depth,
            max_depth=max_depth,
            walk_fn=walk_fn,
            origin_override=SegmentOrigin.HEREDOC_EXPANSION,
            strict_posix=strict_posix,
        )
        out.extend(segs)
        overflow = overflow or over
    return (out, overflow)


def emit_nested_scripts(
    scripts: Sequence[NestedScriptBody],
    cmd_frame: ShellFrameState,
    depth: int,
    *,
    max_depth: int,
    walk_fn: ScriptWalkFn,
) -> tuple[list[ScannedShellSegment], bool]:
    """Recursively lowers literal `sh -c` / heredoc / herestring scripts."""
    out: list[ScannedShellSegment] = []
    overflow = False
    for body in scripts:
        next_depth = depth + 1
        if next_depth > max_depth:
            overflow = True
            continue
        segs, over = walk_fn(body.text, cmd_frame.clone(), next_depth,
                             body.origin, body.strict_posix)
        out.extend(segs)
        overflow = overflow or over
    return (out, overflow)


def emit_compound_redirect_subs(
    cr: ShellRedirect,
    frame: ShellFrameState,
    depth: int,
    *,
    max_depth: int,
    walk_fn: ScriptWalkFn,
    strict_posix: bool,
) -> tuple[list[ScannedShellSegment], bool]:
    """Extracts substitutions from one compound redirect using live frame."""
    if cr.heredoc is not None:
        if cr.heredoc.delimiter_quoted:
            return ([], False)
        subs = cr.heredoc.substitutions
        ov: SegmentOrigin | None = SegmentOrigin.HEREDOC_EXPANSION
    elif cr.herestring is not None:
        subs = cr.herestring.substitutions
        ov = SegmentOrigin.HERESTRING_EXPANSION
    elif cr.target_token is not None:
        subs = cr.target_token.substitutions
        ov = None
    else:
        return ([], False)
    out: list[ScannedShellSegment] = []
    overflow = False
    for sub in subs:
        segs, over = emit_sub_span(
            sub,
            frame,
            depth,
            max_depth=max_depth,
            walk_fn=walk_fn,
            origin_override=ov,
            strict_posix=strict_posix,
        )
        out.extend(segs)
        overflow = overflow or over
    return (out, overflow)


def emit_case_arm_subs(
    arm: CaseArm,
    frame: ShellFrameState,
    depth: int,
    *,
    max_depth: int,
    walk_fn: ScriptWalkFn,
    strict_posix: bool,
) -> tuple[list[ScannedShellSegment], bool]:
    """Extracts substitutions embedded inside one `case` arm pattern list."""
    out: list[ScannedShellSegment] = []
    overflow = False
    for pat_tok in arm.patterns:
        for sub in pat_tok.substitutions:
            segs, over = emit_sub_span(
                sub,
                frame,
                depth,
                max_depth=max_depth,
                walk_fn=walk_fn,
                strict_posix=strict_posix,
            )
            out.extend(segs)
            overflow = overflow or over
    return (out, overflow)


def iter_sub_command_slices(
    command: str,
    base_offset: int,
    subs: Sequence[SubstitutionSpan],
    *,
    posix: bool | None,
    depth: int,
    seen: set[tuple[int, int]],
) -> Iterator[tuple[int, str]]:
    """Yields `(offset, text)` inside `$(...)`/`<(...)`/`>(...)`/`` `...` ``.

  Every yielded slice satisfies `command[offset : offset + len(text)] == text`.
  """
    if depth > MAX_SUBSTITUTION_DEPTH:
        return
    for sub in subs:
        if sub.kind in _CONTAINER_SUB_KINDS:
            if sub.children:
                yield from iter_sub_command_slices(
                    command,
                    base_offset,
                    sub.children,
                    posix=posix,
                    depth=depth + 1,
                    seen=seen,
                )
            continue
        prefix = _SLICE_SUB_PREFIXES.get(sub.kind)
        abs_start = base_offset + sub.start
        abs_end = base_offset + sub.end
        if prefix is not None:
            if (sub.end - sub.start >= 3 and
                    command[abs_start:abs_start + 2] == prefix and
                    command[abs_end - 1:abs_end] == ")"):
                inner_off = abs_start + 2
                inner_end = abs_end - 1
            else:
                continue
        elif sub.kind == SubstitutionKind.BACKTICK:
            if (sub.end - sub.start >= 2 and
                    command[abs_start:abs_start + 1] == "`" and
                    command[abs_end - 1:abs_end] == "`" and
                    command[abs_start + 1:abs_end - 1] == sub.inner_text):
                inner_off = abs_start + 1
                inner_end = abs_end - 1
            else:
                continue
        else:
            continue
        body = command[inner_off:inner_end]
        if not body.strip():
            continue
        res = lex_shell_command(body, posix=posix)
        for inner_span in res.commands:
            raw = inner_span.raw_text
            seg_start = inner_off + inner_span.start
            key = (seg_start, len(raw))
            if (raw.strip() and key not in seen and
                    command[seg_start:seg_start + len(raw)] == raw):
                seen.add(key)
                yield (seg_start, raw)
            if inner_span.substitutions:
                yield from iter_sub_command_slices(
                    command,
                    inner_off,
                    inner_span.substitutions,
                    posix=posix,
                    depth=depth + 1,
                    seen=seen,
                )
