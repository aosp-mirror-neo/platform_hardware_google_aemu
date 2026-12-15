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
"""Pure zero-I/O POSIX/Bash shell lexical & compound-structure tokenizer.

Provides `lex_shell_command`, splitting arbitrary shell command strings into
deep-frozen tokens, simple command spans, redirections, heredocs, herestrings,
substitutions, stripped function headers, and `case` pattern arms without any
filesystem, environment, `os`, or subprocess I/O.
"""

from __future__ import annotations

import sys
from typing import Final

from core.shell_lexer_arith import find_paired_arith_close
from core.shell_lexer_arith_emit import emit_arith_cmd_tokens
from core.shell_lexer_ast import (
    CaseArm,
    FunctionHeader,
    HeredocRedirect,
    HerestringRedirect,
    ShellCommandSpan,
    ShellComment,
    ShellLexResult,
    ShellRedirect,
)
from core.shell_lexer_cmdstate import SubCmdState
from core.shell_lexer_compound import split_assignment_word
from core.shell_lexer_heredoc import (
    PendingHeredoc,
    finalize_unfed_heredoc,
    resolve_pending_heredoc,
)
from core.shell_lexer_phase1 import (
    emit_redirect_token,
    match_fd_prefix,
    scan_raw_nul_bytes,
)
from core.shell_lexer_struct import assemble_lex_result
from core.shell_lexer_sub import ScanContext
from core.shell_lexer_types import (
    CASE_TERMINATOR_OPERATORS,
    CMD_PREFIX_KEYWORDS,
    CommandHeaderKind,
    FrameEvent,
    FrameEventKind,
    FunctionBodyKind,
    FunctionStyle,
    GLOB_META_CHARS,
    IssueSeverity,
    LIST_SEPARATOR_OPERATORS,
    MAX_ALLOWED_NESTING_DEPTH,
    MAX_LEX_NESTING_DEPTH,
    MULTI_CHAR_OPERATORS,
    PIPE_OPERATORS,
    POSIX_BLANK_CHARS,
    POSIX_STRICT_REDIRECT_OPERATORS,
    ParenRole,
    QuoteKind,
    REDIRECT_OPERATORS,
    RESERVED_WORDS,
    SINGLE_CHAR_OPERATORS,
    SPECIAL_VAR_CHARS,
    ShellLexIssue,
    ShellToken,
    SubstitutionKind,
    SubstitutionSpan,
    TokenKind,
    WORD_STOP_CHARS,
    WordPart,
)
from core.shell_lexer_util import (
    IssueCollector,
    line_continuation_len,
    match_prefix_cont,
    newline_len,
    scan_comment_end,
    skip_line_continuations,
)
from core.shell_lexer_word import scan_word_token

__PURE_ZERO_IO__: Final[bool] = True

__all__: Final[tuple[str, ...]] = (
    "CASE_TERMINATOR_OPERATORS",
    "CMD_PREFIX_KEYWORDS",
    "CaseArm",
    "CommandHeaderKind",
    "FrameEvent",
    "FrameEventKind",
    "FunctionBodyKind",
    "FunctionHeader",
    "FunctionStyle",
    "GLOB_META_CHARS",
    "HeredocRedirect",
    "HerestringRedirect",
    "IssueSeverity",
    "LIST_SEPARATOR_OPERATORS",
    "MAX_ALLOWED_NESTING_DEPTH",
    "MAX_LEX_NESTING_DEPTH",
    "MULTI_CHAR_OPERATORS",
    "PIPE_OPERATORS",
    "POSIX_BLANK_CHARS",
    "POSIX_STRICT_REDIRECT_OPERATORS",
    "ParenRole",
    "QuoteKind",
    "REDIRECT_OPERATORS",
    "RESERVED_WORDS",
    "SINGLE_CHAR_OPERATORS",
    "SPECIAL_VAR_CHARS",
    "ShellCommandSpan",
    "ShellComment",
    "ShellLexIssue",
    "ShellLexResult",
    "ShellRedirect",
    "ShellToken",
    "SubstitutionKind",
    "SubstitutionSpan",
    "TokenKind",
    "WORD_STOP_CHARS",
    "WordPart",
    "default_posix",
    "lex_shell_command",
    "split_assignment_word",
)


def default_posix(platform: str | None = None) -> bool:
    """Returns default POSIX mode (`platform` defaults to `sys.platform`)."""
    return (sys.platform if platform is None else platform) != "win32"


def lex_shell_command(
    command: str,
    *,
    posix: bool | None = None,
    max_depth: int = MAX_LEX_NESTING_DEPTH,
    allow_crlf: bool | None = None,
    strict_posix: bool = False,
) -> ShellLexResult:
    """Lexes `command` into a deep-frozen, zero-I/O `ShellLexResult`.

    Args:
      command: Raw shell command string (supports UTF-8, quotes, escapes,
        heredocs, herestrings, substitutions, and malformed/truncated inputs).
      posix: Honor POSIX `\\` escapes, ANSI-C `$'...'`, locale `$"..."`, and
        line continuations. When `False`, preserves Windows backslash paths and
        treats quotes like PowerShell / Git-Bash (not `cmd.exe` apostrophes).
        Defaults to `sys.platform != "win32"`.
      max_depth: Maximum substitution nesting depth (`1..128`) before the
        fail-closed cutoff emits `nesting_depth_exceeded`.
      allow_crlf: Treat `\\r\\n` as a line terminator and strip trailing `\\r`
        on heredoc delimiters. Defaults to `False` for `posix=True` (matching
        Linux/macOS `bash`/`dash` LF-only rules) and `True` for `posix=False`.
      strict_posix: When `True`, models strict POSIX `sh`/`dash` (`&>` / `&>>`
        split as background `&` + `>` redirection, and standalone `(( ... ))`
        is tokenized as nested subshells rather than a Bash arithmetic command).

    Raises:
      TypeError: If `command` is not a `str` or `max_depth` is not a non-bool
        `int`.
      ValueError: If `max_depth` is outside `1..MAX_ALLOWED_NESTING_DEPTH`.
    """
    if not isinstance(command, str):
        raise TypeError(
            f"command must be a str, got {type(command).__name__!r}")
    if isinstance(max_depth, bool) or not isinstance(max_depth, int):
        raise TypeError(
            f"max_depth must be an int, got {type(max_depth).__name__!r}")
    if max_depth < 1 or max_depth > MAX_ALLOWED_NESTING_DEPTH:
        raise ValueError(
            f"max_depth must be between 1 and {MAX_ALLOWED_NESTING_DEPTH}, "
            f"got {max_depth}")
    use_posix = default_posix() if posix is None else bool(posix)
    use_crlf = (not use_posix) if allow_crlf is None else bool(allow_crlf)
    use_strict = bool(strict_posix)
    redir_ops = (POSIX_STRICT_REDIRECT_OPERATORS
                 if use_strict else REDIRECT_OPERATORS)

    collector = IssueCollector(command)
    scan_raw_nul_bytes(command, collector)
    ctx = ScanContext(posix=use_posix,
                      max_depth=max_depth,
                      collector=collector,
                      allow_crlf=use_crlf,
                      strict_posix=use_strict,
                      buf_tag=0)
    tokens: list[ShellToken] = []
    comments: list[ShellComment] = []
    pending_heredocs: list[tuple[int, PendingHeredoc]] = []
    heredocs_by_tok: dict[int, HeredocRedirect] = {}
    heredoc_delim_toks: dict[int, ShellToken] = {}
    phase1_state = SubCmdState()

    length = len(command)
    pos = 0
    while pos < length:
        ch = command[pos]
        if ch in POSIX_BLANK_CHARS:
            pos += 1
            continue
        cont = line_continuation_len(command,
                                     pos,
                                     use_posix,
                                     allow_crlf=use_crlf)
        if cont:
            pos += cont
            continue
        nl = newline_len(command, pos, allow_crlf=use_crlf)
        if nl:
            line, col = collector.line_index.line_col(pos)
            tokens.append(
                ShellToken(TokenKind.OPERATOR,
                           command[pos:pos + nl],
                           pos,
                           pos + nl,
                           operator="\n",
                           line=line,
                           column=col))
            phase1_state.on_separator("\n")
            pos += nl
            for tok_idx, ph in pending_heredocs:
                pos, hd = resolve_pending_heredoc(command,
                                                  ph,
                                                  pos,
                                                  posix=use_posix,
                                                  allow_crlf=use_crlf,
                                                  strict_posix=use_strict,
                                                  max_depth=max_depth,
                                                  collector=collector)
                heredocs_by_tok[tok_idx] = hd
            pending_heredocs.clear()
            continue
        if ch == "#":
            c_end = scan_comment_end(command, pos, allow_crlf=use_crlf)
            line, _ = collector.line_index.line_col(pos)
            comments.append(
                ShellComment(command[pos:c_end], command[pos + 1:c_end], pos,
                             c_end, line))
            pos = c_end
            continue
        fd_match = match_fd_prefix(command,
                                   pos,
                                   posix=use_posix,
                                   allow_crlf=use_crlf)
        if fd_match is not None:
            op_pos, fd_text, fd_var = fd_match
            matched = match_prefix_cont(command,
                                        op_pos,
                                        redir_ops,
                                        use_posix,
                                        allow_crlf=use_crlf)
            if matched is not None:
                pos = emit_redirect_token(command, tokens, pos, matched[1],
                                          matched[0], fd_text, fd_var,
                                          use_posix, use_crlf, pending_heredocs,
                                          heredoc_delim_toks, collector)
                continue
        if use_posix and ch in ("<", ">"):
            p_open = skip_line_continuations(command,
                                             pos + 1,
                                             True,
                                             allow_crlf=use_crlf)
            if p_open < length and command[p_open] == "(":
                pos, w_tok = scan_word_token(command, pos, ctx=ctx)
                tokens.append(w_tok)
                phase1_state.on_word(w_tok.unquoted_literal_value or "", True)
                continue
        redir_hit = match_prefix_cont(command,
                                      pos,
                                      redir_ops,
                                      use_posix,
                                      allow_crlf=use_crlf)
        if redir_hit is not None:
            pos = emit_redirect_token(command, tokens, pos, redir_hit[1],
                                      redir_hit[0], None, None, use_posix,
                                      use_crlf, pending_heredocs,
                                      heredoc_delim_toks, collector)
            continue
        if (ch == "(" and not use_strict and phase1_state.can_open_arith_cmd()):
            arith_end = find_paired_arith_close(command, pos, ctx=ctx)
            if arith_end is not None:
                pos = emit_arith_cmd_tokens(command,
                                            pos,
                                            arith_end,
                                            ctx=ctx,
                                            tokens=tokens)
                phase1_state.last_word_is_for = False
                phase1_state.in_cmd_pos = False
                phase1_state.after_close = True
                continue
        multi_hit = match_prefix_cont(command,
                                      pos,
                                      MULTI_CHAR_OPERATORS,
                                      use_posix,
                                      allow_crlf=use_crlf)
        if multi_hit is not None:
            op, op_end = multi_hit
            line, col = collector.line_index.line_col(pos)
            tokens.append(
                ShellToken(TokenKind.OPERATOR,
                           command[pos:op_end],
                           pos,
                           op_end,
                           operator=op,
                           line=line,
                           column=col))
            phase1_state.on_separator(op)
            pos = op_end
            continue
        if ch in SINGLE_CHAR_OPERATORS:
            line, col = collector.line_index.line_col(pos)
            tokens.append(
                ShellToken(TokenKind.OPERATOR,
                           ch,
                           pos,
                           pos + 1,
                           operator=ch,
                           line=line,
                           column=col))
            if ch == "(":
                phase1_state.on_lparen()
            elif ch == ")":
                phase1_state.on_rparen()
            else:
                phase1_state.on_separator(ch)
            pos += 1
            continue
        pos, w_tok = scan_word_token(command, pos, ctx=ctx)
        tokens.append(w_tok)
        phase1_state.on_word(w_tok.unquoted_literal_value or "",
                             w_tok.is_quoted or w_tok.has_dynamic_expansion)

    for tok_idx, ph in pending_heredocs:
        heredocs_by_tok[tok_idx] = finalize_unfed_heredoc(ph, length, collector)
    return assemble_lex_result(source=command,
                               posix=use_posix,
                               allow_crlf=use_crlf,
                               tokens=tokens,
                               heredocs_by_tok=heredocs_by_tok,
                               heredoc_delim_toks=heredoc_delim_toks,
                               comments=comments,
                               collector=collector)
