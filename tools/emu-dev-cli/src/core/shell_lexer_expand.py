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
"""Pure zero-I/O `${...}` parameter and `$((...))` arithmetic scanners.

Internal helper module; callers should import via `core.shell_lexer`.
Respects POSIX.1 XCU 2.2.3 / 2.6.2 / 2.6.4 quoting rules inside `"${...}"`,
heredoc `${...}`, and `$((...))` so single quotes never suppress nested
substitutions where `bash`/`dash` execute them.
"""

from __future__ import annotations

from typing import Final

from core.shell_lexer_quotes import (
    scan_ansi_c_quote,
    scan_backtick,
    scan_single_quote,
)
from core.shell_lexer_types import (
    IssueSeverity,
    SubstitutionKind,
    SubstitutionSpan,
)
from core.shell_lexer_util import (
    ScanDispatcher,
    extract_param_var_name,
    line_continuation_len,
    make_depth_exceeded_span,
    skip_line_continuations,
)

__PURE_ZERO_IO__: Final[bool] = True


def scan_nested_quote_or_dollar(
    source: str,
    pos: int,
    *,
    ctx: ScanDispatcher,
    depth: int,
    allow_ansi_c: bool,
    in_double_quotes: bool,
    in_heredoc: bool,
    children: list[SubstitutionSpan],
) -> int | None:
    """Scans `$'...'`, `$"..."`, or `$` expansion starting at `pos` (`$`)."""
    length = len(source)
    nxt_pos = skip_line_continuations(source,
                                      pos + 1,
                                      ctx.posix,
                                      allow_crlf=ctx.allow_crlf)
    if nxt_pos >= length:
        return None
    nxt = source[nxt_pos]
    if allow_ansi_c and nxt == "'":
        next_pos, _, _, _ = scan_ansi_c_quote(source,
                                              pos,
                                              ctx.collector,
                                              body_start=nxt_pos + 1)
        return next_pos
    if nxt == '"':
        dq = ctx.scan_dquote(source,
                             pos,
                             depth,
                             is_locale=True,
                             quote_off=nxt_pos + 1)
        children.extend(dq.substitutions)
        return dq.next_pos
    res = ctx.scan_dollar(source,
                          pos,
                          depth,
                          in_double_quotes=in_double_quotes,
                          in_heredoc=in_heredoc)
    if res is not None:
        next_pos, child = res
        children.append(child)
        return next_pos
    return None


def scan_param_expansion_body(
    source: str,
    start: int,
    *,
    body_start: int,
    ctx: ScanDispatcher,
    in_double_quotes: bool,
    in_heredoc: bool,
    depth: int,
) -> tuple[int, SubstitutionSpan]:
    """Scans `${...}` respecting POSIX double-quote/heredoc quoting rules."""
    collector = ctx.collector
    if depth > ctx.max_depth:
        return make_depth_exceeded_span(SubstitutionKind.PARAMETER, source,
                                        start, body_start, in_double_quotes,
                                        in_heredoc, depth, collector,
                                        ctx.max_depth)
    pos = body_start
    length = len(source)
    children: list[SubstitutionSpan] = []
    # Inside `"${...}"` and unquoted heredocs, `'` is NOT a quote delimiter in
    # POSIX/`dash`/`bash --posix` (and bash STILL expands `$(...)` inside it).
    sq_quotes_active = (not in_double_quotes) and (not in_heredoc)
    literal_sq_odd = False
    while pos < length:
        ch = source[pos]
        if ch == "}":
            end = pos + 1
            if literal_sq_odd and (in_double_quotes or in_heredoc):
                # Default non-POSIX `bash` disagrees with `dash`/`bash --posix`
                # on whether `}` inside an unpaired `'` closes `"${...}"`.
                collector.add(
                    "ambiguous_param_quote",
                    "Unpaired single quote inside double-quoted/heredoc "
                    "${...} causes bash/dash divergence at '}'.",
                    start,
                    end,
                    severity=IssueSeverity.ERROR,
                )
            inner = source[body_start:pos]
            return (
                end,
                SubstitutionSpan(
                    kind=SubstitutionKind.PARAMETER,
                    raw_text=source[start:end],
                    inner_text=inner,
                    start=start,
                    end=end,
                    in_double_quotes=in_double_quotes,
                    in_heredoc=in_heredoc,
                    depth=depth,
                    var_name=extract_param_var_name(inner),
                    children=tuple(children),
                ),
            )
        if ctx.posix and ch == "\\":
            cont = line_continuation_len(source,
                                         pos,
                                         True,
                                         allow_crlf=ctx.allow_crlf)
            pos += cont if cont else (2 if pos + 1 < length else 1)
            continue
        if ch == "'":
            if sq_quotes_active:
                pos, _, _ = scan_single_quote(source, pos, collector)
            else:
                literal_sq_odd = not literal_sq_odd
                pos += 1
            continue
        if ch == '"':
            dq = ctx.scan_dquote(source, pos, depth + 1)
            children.extend(dq.substitutions)
            pos = dq.next_pos
            continue
        if ctx.posix and ch == "`":
            pos, bt = scan_backtick(
                source,
                pos,
                posix=True,
                allow_crlf=ctx.allow_crlf,
                in_double_quotes=in_double_quotes,
                in_heredoc=in_heredoc,
                depth=depth + 1,
                collector=collector,
            )
            children.append(bt)
            continue
        if ctx.posix and ch == "$":
            adv = scan_nested_quote_or_dollar(
                source,
                pos,
                ctx=ctx,
                depth=depth + 1,
                allow_ansi_c=sq_quotes_active,
                in_double_quotes=in_double_quotes,
                in_heredoc=in_heredoc,
                children=children,
            )
            if adv is not None:
                pos = adv
                continue
        pos += 1
    collector.has_unterminated_substitution = True
    collector.add("unterminated_param_sub",
                  "Unterminated ${...} parameter expansion.", start, length)
    inner = source[body_start:length]
    return (
        length,
        SubstitutionSpan(
            kind=SubstitutionKind.PARAMETER,
            raw_text=source[start:length],
            inner_text=inner,
            start=start,
            end=length,
            in_double_quotes=in_double_quotes,
            in_heredoc=in_heredoc,
            unterminated=True,
            depth=depth,
            var_name=extract_param_var_name(inner),
            children=tuple(children),
        ),
    )


def scan_arith_sub_body(
    source: str,
    start: int,
    *,
    body_start: int,
    cmdsub_body_start: int,
    ctx: ScanDispatcher,
    in_double_quotes: bool,
    in_heredoc: bool,
    depth: int,
) -> tuple[int, SubstitutionSpan]:
    """Scans `$((...))`; backtracks to `$( ( ... ) )` when `)` is unpaired.

    Per POSIX 2.6.4, `'` is NOT a quote-suppression delimiter inside arithmetic
    expansion, so `$((0 + '$(git push)'))` scans `$(git push)` directly. If an
    unbalanced single `)` is followed by a non-`)` token, speculative issues are
    rolled back and the span is re-parsed as `$( ( ... ) )`.
    """
    collector = ctx.collector
    if depth > ctx.max_depth:
        return make_depth_exceeded_span(SubstitutionKind.ARITHMETIC, source,
                                        start, body_start, in_double_quotes,
                                        in_heredoc, depth, collector,
                                        ctx.max_depth)
    snap_len = len(collector.issues)
    snap_flags = collector.snapshot_flags()
    pos = body_start
    length = len(source)
    paren_depth = 0
    saw_literal_sq = False
    children: list[SubstitutionSpan] = []
    while pos < length:
        ch = source[pos]
        if ctx.posix and ch == "\\":
            cont = line_continuation_len(source,
                                         pos,
                                         True,
                                         allow_crlf=ctx.allow_crlf)
            pos += cont if cont else (2 if pos + 1 < length else 1)
            continue
        if ch == "'":
            # Scan through `'` so `'$(cmd)'` inside arith still extracts `cmd`.
            saw_literal_sq = True
            pos += 1
            continue
        if ch == '"':
            dq = ctx.scan_dquote(source, pos, depth + 1)
            children.extend(dq.substitutions)
            pos = dq.next_pos
            continue
        if ctx.posix and ch == "`":
            pos, bt = scan_backtick(
                source,
                pos,
                posix=True,
                allow_crlf=ctx.allow_crlf,
                in_double_quotes=in_double_quotes,
                in_heredoc=in_heredoc,
                depth=depth + 1,
                collector=collector,
            )
            children.append(bt)
            continue
        if ctx.posix and ch == "$":
            adv = scan_nested_quote_or_dollar(
                source,
                pos,
                ctx=ctx,
                depth=depth + 1,
                allow_ansi_c=False,
                in_double_quotes=in_double_quotes,
                in_heredoc=in_heredoc,
                children=children,
            )
            if adv is not None:
                pos = adv
                continue
        if ch == "(":
            paren_depth += 1
            pos += 1
            continue
        if ch == ")":
            if paren_depth > 0:
                paren_depth -= 1
                pos += 1
                continue
            after = skip_line_continuations(source,
                                            pos + 1,
                                            ctx.posix,
                                            allow_crlf=ctx.allow_crlf)
            if after < length and source[after] == ")":
                end = after + 1
                if saw_literal_sq:
                    # Single quotes are invalid arithmetic tokens and may
                    # mask `$((echo 'a))'; cmd))` subshell divergence.
                    collector.add(
                        "ambiguous_arith_quote",
                        "Single quote inside $((...)) arithmetic expansion; "
                        "verify expression or add spaces between `( (`.",
                        start,
                        end,
                        severity=IssueSeverity.ERROR,
                    )
                return (
                    end,
                    SubstitutionSpan(
                        kind=SubstitutionKind.ARITHMETIC,
                        raw_text=source[start:end],
                        inner_text=source[body_start:pos],
                        start=start,
                        end=end,
                        in_double_quotes=in_double_quotes,
                        in_heredoc=in_heredoc,
                        depth=depth,
                        children=tuple(children),
                    ),
                )
            if after < length:
                collector.restore_to(snap_len, snap_flags)
                return ctx.scan_cmdsub(
                    source,
                    start,
                    depth,
                    kind=SubstitutionKind.COMMAND,
                    body_start=cmdsub_body_start,
                    in_double_quotes=in_double_quotes,
                    in_heredoc=in_heredoc,
                )
            break
        pos += 1
    collector.has_unterminated_substitution = True
    collector.add("unterminated_arith_sub",
                  "Unterminated $((...)) arithmetic expansion.", start, length)
    return (
        length,
        SubstitutionSpan(
            kind=SubstitutionKind.ARITHMETIC,
            raw_text=source[start:length],
            inner_text=source[body_start:length],
            start=start,
            end=length,
            in_double_quotes=in_double_quotes,
            in_heredoc=in_heredoc,
            unterminated=True,
            depth=depth,
            children=tuple(children),
        ),
    )
