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
"""Pure zero-I/O shell command segment normalizer and compatibility exports.

Replaces the retired `commands.harness.shell_segments` splitter with a single
`:emu_core` normalizer built strictly atop `core.shell_lexer`,
`core.shell_wrappers`, and `core.git_argv` (zero `import os`, zero `io`, zero
`subprocess`, zero `lib.*`/`commands.*` imports).
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import PurePath
import re
from typing import Final

from core.git_argv import resolve_pure_path
from core.shell_lexer import (
    ShellLexResult,
    ShellRedirect,
    default_posix,
    lex_shell_command,
)
from core.shell_segments_interp import STDIN_PATH_ALIASES, is_stdin_fd
from core.shell_segments_scope import LexScopeMap, build_lex_scope_map
from core.shell_segments_state import ShellFrameState
from core.shell_segments_subs import iter_sub_command_slices
from core.shell_segments_types import (
    MAX_SUBSTITUTION_DEPTH,
    POSIX_SHELL_NAMES,
    ScannedShellSegment,
    SegmentOrigin,
    TRACKED_SECURITY_ENV_EXACT,
    TRACKED_SECURITY_ENV_PREFIXES,
    is_git_env_var,
    is_tracked_env_var,
)
from core.shell_segments_walker import SegmentWalker
from core.shell_wrappers import NormalizedCommandHead, WrapperStep

__PURE_ZERO_IO__: Final[bool] = True

__all__: Final[tuple[str, ...]] = (
    "LexScopeMap",
    "MAX_SUBSTITUTION_DEPTH",
    "NormalizedCommandHead",
    "POSIX_SHELL_NAMES",
    "ScannedShellSegment",
    "SegmentOrigin",
    "ShellSegmentScan",
    "STDIN_PATH_ALIASES",
    "TRACKED_SECURITY_ENV_EXACT",
    "TRACKED_SECURITY_ENV_PREFIXES",
    "WrapperStep",
    "build_lex_scope_map",
    "find_command_segment",
    "is_git_env_var",
    "is_stdin_fd",
    "is_tracked_env_var",
    "iter_command_segments",
    "iter_normalized_shell_segments",
    "scan_normalized_shell_segments",
)


def iter_command_segments(
    command: str,
    posix: bool | None = None,
) -> Iterator[tuple[int, str]]:
    """Yields `(start_offset, text)` for command segments in `command`.

  Drop-in replacement for retired `commands.harness.shell_segments`, backed
  by `core.shell_lexer.lex_shell_command`. Also yields exact slices inside
  nested `$(...)`, `<(...)`, `>(...)`, and unescaped backtick substitutions so
  regex-based callers (`upload_guardrails.py`, `guardrails.py`) catch uploads
  and commits inside substitutions. Preserves the slice invariant
  `command[start : start + len(text)] == text` for every yielded segment.
  """
    if not command:
        return
    result = lex_shell_command(command, posix=posix)
    seen: set[tuple[int, int]] = set()
    for span in result.commands:
        if span.raw_text.strip():
            key = (span.start, len(span.raw_text))
            if (key not in seen and
                    command[span.start:span.start + len(span.raw_text)]
                    == span.raw_text):
                seen.add(key)
                yield span.start, span.raw_text
        if span.substitutions:
            yield from iter_sub_command_slices(command,
                                               0,
                                               span.substitutions,
                                               posix=posix,
                                               depth=1,
                                               seen=seen)
        for hdoc in span.heredocs:
            if not hdoc.delimiter_quoted and hdoc.substitutions:
                yield from iter_sub_command_slices(command,
                                                   0,
                                                   hdoc.substitutions,
                                                   posix=posix,
                                                   depth=1,
                                                   seen=seen)
    for cr in result.compound_redirects:
        if cr.heredoc is not None:
            subs = (cr.heredoc.substitutions
                    if not cr.heredoc.delimiter_quoted else ())
        elif cr.herestring is not None:
            subs = cr.herestring.substitutions
        elif cr.target_token is not None:
            subs = cr.target_token.substitutions
        else:
            subs = ()
        if subs:
            yield from iter_sub_command_slices(command,
                                               0,
                                               subs,
                                               posix=posix,
                                               depth=1,
                                               seen=seen)
    for hdoc in result.heredocs:
        if (hdoc.command_index == -1 and not hdoc.delimiter_quoted and
                hdoc.substitutions):
            yield from iter_sub_command_slices(command,
                                               0,
                                               hdoc.substitutions,
                                               posix=posix,
                                               depth=1,
                                               seen=seen)
    for arm in result.case_arms:
        for pat_tok in arm.patterns:
            if pat_tok.substitutions:
                yield from iter_sub_command_slices(command,
                                                   0,
                                                   pat_tok.substitutions,
                                                   posix=posix,
                                                   depth=1,
                                                   seen=seen)


def find_command_segment(
    command: str,
    pattern: re.Pattern[str],
    posix: bool | None = None,
) -> tuple[int, str, re.Match[str]] | None:
    """Returns `(start_offset, text, match)` for the first anchored match."""
    for start, text in iter_command_segments(command, posix=posix):
        match = pattern.match(text)
        if match is not None:
            return start, text, match
    return None


@dataclass(frozen=True, slots=True)
class ShellSegmentScan:
    """Immutable result of a single `scan_normalized_shell_segments` pass."""

    segments: tuple[ScannedShellSegment, ...]
    lex_result: ShellLexResult | None
    scope_map: LexScopeMap | None
    nested_compound_redirects: tuple[ShellRedirect, ...] = ()
    nested_has_lex_errors: bool = False


def scan_normalized_shell_segments(
    command: str,
    initial_cwd: str | PurePath = ".",
    *,
    initial_env: Mapping[str, str] | None = None,
    initial_home: str | None = None,
    posix: bool | None = None,
    max_depth: int = MAX_SUBSTITUTION_DEPTH,
    allow_crlf: bool | None = None,
    strict_posix: bool = False,
) -> ShellSegmentScan:
    """Walks `command` once, returning a frozen `ShellSegmentScan`.

    Bundles `segments`, the top-level `lex_result` and paired `scope_map`, plus
    any nested `depth > 0` compound redirects and lex-error flags so callers
    never double-lex or mismatch `scope_map` identity keys.
    """
    if not isinstance(command, str):
        raise TypeError(
            f"command must be a str, got {type(command).__name__!r}")
    if isinstance(max_depth, bool) or not isinstance(max_depth, int):
        raise TypeError(
            f"max_depth must be an int, got {type(max_depth).__name__!r}")
    if max_depth < 0:
        raise ValueError(f"max_depth must be >= 0, got {max_depth}")
    use_posix = default_posix() if posix is None else bool(posix)
    env_seed = {
        str(k): str(v)
        for k, v in (initial_env or {}).items()
        if is_tracked_env_var(str(k))
    }
    root_frame = ShellFrameState(
        cwd=resolve_pure_path(initial_cwd),
        home_dir=(resolve_pure_path(initial_home)
                  if initial_home is not None else None),
        env_overrides=env_seed,
        posix=use_posix,
    )
    walker = SegmentWalker(
        posix=use_posix,
        max_depth=max_depth,
        allow_crlf=allow_crlf,
    )
    segs, _ = walker.walk(
        command,
        root_frame,
        0,
        SegmentOrigin.TOP_LEVEL,
        bool(strict_posix),
    )
    return ShellSegmentScan(
        segments=tuple(segs),
        lex_result=walker.top_lex_result,
        scope_map=walker.top_scope_map,
        nested_compound_redirects=tuple(walker.nested_compound_redirects),
        nested_has_lex_errors=walker.nested_has_lex_errors,
    )


def iter_normalized_shell_segments(
    command: str,
    initial_cwd: str | PurePath = ".",
    *,
    initial_env: Mapping[str, str] | None = None,
    initial_home: str | None = None,
    posix: bool | None = None,
    max_depth: int = MAX_SUBSTITUTION_DEPTH,
    allow_crlf: bool | None = None,
    strict_posix: bool = False,
) -> Iterator[ScannedShellSegment]:
    """Yields deep-frozen, frame-scoped `ScannedShellSegment`s in post-order.

  Raises:
    TypeError: If `command` is not `str` or `max_depth` is not a non-bool `int`.
    ValueError: If `max_depth < 0`.
  """
    scan = scan_normalized_shell_segments(
        command,
        initial_cwd=initial_cwd,
        initial_env=initial_env,
        initial_home=initial_home,
        posix=posix,
        max_depth=max_depth,
        allow_crlf=allow_crlf,
        strict_posix=strict_posix,
    )
    yield from scan.segments
