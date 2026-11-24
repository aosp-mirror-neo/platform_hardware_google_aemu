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
"""Pure zero-I/O TLA+/CFG string- and comment-aware lexer."""

from __future__ import annotations

from collections.abc import Set as AbstractSet
from dataclasses import dataclass
import re
from typing import Final

from core.errors import FormalGateError

__PURE_ZERO_IO__: Final[bool] = True

# Must stay ordered longest-prefix-first so e.g. `<=>` matches ahead of `<=`,
# `|->` ahead of `->`, and `<->` ahead of `<-`.
_MULTI_CHAR_OPS: Final[tuple[str, ...]] = (
    "|->",
    "<=>",
    "<->",
    "==",
    "/\\",
    "\\/",
    "<<",
    ">>",
    "/=",
    "<=",
    ">=",
    "=>",
    "->",
    "<-",
    "[]",
    "<>",
    "~>",
    "..",
    ":=",
    "::",
    "@@",
    "!!",
)

_BSLASH_CHARS: Final[str] = (
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz_")

_MODULE_HEADER_LINE_RE: Final[re.Pattern[str]] = re.compile(
    r"^[ \t]*-{4,}[ \t]*MODULE[ \t]+([A-Za-z_][A-Za-z0-9_]*)[ \t]*-{4,}",
    re.MULTILINE,
)
_MODULE_HEADER_AT_RE: Final[re.Pattern[str]] = re.compile(
    r"-{4,}[ \t]*MODULE[ \t]+([A-Za-z_][A-Za-z0-9_]*)[ \t]*-{4,}",
)


@dataclass(frozen=True)
class TlaToken:
    """Immutable lexical token with 1-based line and column offsets."""

    kind: str
    value: str
    line: int
    col: int
    start: int
    end: int


def _fail_lex(message: str, source_name: str, line: int,
              col: int) -> FormalGateError:
    return FormalGateError(
        f"{source_name}:{line}:{col}: {message}",
        remediation="Fix the malformed comment or string literal in the "
        "TLA+/CFG file.",
        details={
            "source": source_name,
            "line": line,
            "col": col
        },
    )


def _scan_string_end(text: str, i: int, line: int, col: int,
                     source_name: str) -> tuple[int, int]:
    """Advances past a `\"...\"` string literal with `\\\\` and `\\\"` escapes."""
    n = len(text)
    start_line, start_col = line, col
    i += 1
    col += 1
    while i < n:
        ch = text[i]
        if ch == "\n":
            raise _fail_lex("Unterminated string literal before newline.",
                            source_name, start_line, start_col)
        if ch == "\\":
            if i + 1 >= n or text[i + 1] == "\n":
                raise _fail_lex("Unterminated escape inside string literal.",
                                source_name, start_line, start_col)
            i += 2
            col += 2
            continue
        i += 1
        col += 1
        if ch == '"':
            return i, col
    raise _fail_lex("Unterminated string literal at EOF.", source_name,
                    start_line, start_col)


def _blank_preserving_newlines(segment: str) -> str:
    """Replaces non-newline characters with spaces to keep offset/line parity."""
    return "".join("\n" if ch == "\n" else " " for ch in segment)


def find_outer_module_start(text: str, *, source_name: str = "<tla>") -> int:
    """Returns character offset of `---- MODULE <Name> ----` ignoring prose."""
    match = _MODULE_HEADER_LINE_RE.search(text)
    if match is None:
        raise FormalGateError(
            f"{source_name}: missing TLA+ '---- MODULE <Name> ----' header.",
            remediation="Add a valid `---- MODULE <Name> ----` header line.",
            details={"source": source_name},
        )
    return match.start()


def strip_tla_comments(
    text: str,
    *,
    source_name: str = "<input>",
    stop_at_module_end: bool = False,
) -> str:
    """Replaces `\\*` and nested `(* ... *)` comments with spaces.

    Preserves newline offsets (`\\n`) for 1:1 line mapping and scans `\"...\"`
    string literals ahead of depth-0 comments. When `stop_at_module_end=True`,
    blanks prose before the outermost `---- MODULE <Name> ----` header and
    stops scanning after the matching closing `====` so trailing prose with
    quotes or block-comment tokens does not fail lexing.
    """
    n = len(text)
    i = 0
    out: list[str] = []
    line = 1
    col = 1
    mod_depth = 0
    if stop_at_module_end:
        start_off = find_outer_module_start(text, source_name=source_name)
        if start_off > 0:
            prefix = text[:start_off]
            out.append(_blank_preserving_newlines(prefix))
            nl_count = prefix.count("\n")
            line += nl_count
            if nl_count:
                col = len(prefix) - prefix.rfind("\n")
            else:
                col += len(prefix)
            i = start_off

    depth = 0
    block_stack: list[tuple[int, int]] = []
    line_ws_only = True
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if depth > 0:
            if ch == "(" and nxt == "*":
                depth += 1
                block_stack.append((line, col))
                out.append("  ")
                i += 2
                col += 2
            elif ch == "*" and nxt == ")":
                depth -= 1
                block_stack.pop()
                out.append("  ")
                i += 2
                col += 2
            elif ch == "\n":
                out.append("\n")
                i += 1
                line += 1
                col = 1
                line_ws_only = True
            else:
                out.append(" ")
                i += 1
                col += 1
            continue

        if ch == '"':
            line_ws_only = False
            end_i, end_col = _scan_string_end(text, i, line, col, source_name)
            out.append(text[i:end_i])
            i, col = end_i, end_col
            continue

        if ch == "\\" and nxt == "*":
            while i < n and text[i] != "\n":
                out.append(" ")
                i += 1
                col += 1
            line_ws_only = False
            continue

        if ch == "(" and nxt == "*":
            line_ws_only = False
            depth = 1
            block_stack.append((line, col))
            out.append("  ")
            i += 2
            col += 2
            continue

        if ch == "*" and nxt == ")":
            raise _fail_lex("Unmatched block comment terminator '*)'.",
                            source_name, line, col)

        if stop_at_module_end and line_ws_only and ch == "-" and text[i:i + 4] == "----":
            m_hdr = _MODULE_HEADER_AT_RE.match(text, i)
            if m_hdr is not None:
                mod_depth += 1
                seg = m_hdr.group(0)
                out.append(seg)
                i += len(seg)
                col += len(seg)
                line_ws_only = False
                continue
        if (stop_at_module_end and mod_depth > 0 and line_ws_only and
                ch == "=" and text[i:i + 4] == "===="):
            end_eq = i
            while end_eq < n and text[end_eq] == "=":
                end_eq += 1
            out.append(text[i:end_eq])
            col += end_eq - i
            i = end_eq
            mod_depth -= 1
            line_ws_only = False
            if mod_depth == 0:
                out.append(_blank_preserving_newlines(text[i:]))
                break
            continue

        out.append(ch)
        if ch == "\n":
            line += 1
            col = 1
            line_ws_only = True
        else:
            if ch not in (" ", "\t", "\r"):
                line_ws_only = False
            col += 1
        i += 1

    if depth > 0:
        open_line, open_col = block_stack[-1]
        raise _fail_lex(
            f"Unterminated block comment '(*' (depth {depth}) at EOF.",
            source_name, open_line, open_col)
    return "".join(out)


def tokenize_tla(
    text: str,
    *,
    source_name: str = "<input>",
    already_stripped: bool = False,
) -> tuple[TlaToken, ...]:
    """Tokenizes TLA+ or `.cfg` source after stripping comments."""
    cleaned = (text if already_stripped else strip_tla_comments(
        text, source_name=source_name))
    tokens: list[TlaToken] = []
    n = len(cleaned)
    i = 0
    line = 1
    col = 1
    while i < n:
        ch = cleaned[i]
        if ch in " \t\r\f\v":
            i += 1
            col += 1
            continue
        if ch == "\n":
            i += 1
            line += 1
            col = 1
            continue
        start, tok_line, tok_col = i, line, col
        if ch == '"':
            end_i, end_col = _scan_string_end(cleaned, i, line, col,
                                              source_name)
            tokens.append(
                TlaToken("STRING", cleaned[start:end_i], tok_line, tok_col,
                         start, end_i))
            i, col = end_i, end_col
            continue
        if ch == "-" and cleaned[i:i + 4] == "----":
            while i < n and cleaned[i] == "-":
                i += 1
                col += 1
            tokens.append(
                TlaToken("DASHES", cleaned[start:i], tok_line, tok_col, start,
                         i))
            continue
        if ch == "=" and cleaned[i:i + 4] == "====":
            while i < n and cleaned[i] == "=":
                i += 1
                col += 1
            tokens.append(
                TlaToken("EQS", cleaned[start:i], tok_line, tok_col, start, i))
            continue
        if ch == "\\" and i + 1 < n and cleaned[i + 1] in _BSLASH_CHARS:
            i += 2
            col += 2
            while i < n and cleaned[i] in _BSLASH_CHARS:
                i += 1
                col += 1
            tokens.append(
                TlaToken("OP", cleaned[start:i], tok_line, tok_col, start, i))
            continue
        matched_op = next(
            (op for op in _MULTI_CHAR_OPS if cleaned.startswith(op, i)), None)
        if matched_op is not None:
            size = len(matched_op)
            i += size
            col += size
            tokens.append(
                TlaToken("OP", matched_op, tok_line, tok_col, start, i))
            continue
        if ch.isdigit():
            while i < n and cleaned[i].isdigit():
                i += 1
                col += 1
            tokens.append(
                TlaToken("NUMBER", cleaned[start:i], tok_line, tok_col, start,
                         i))
            continue
        if ch.isalpha() or ch == "_":
            while i < n and (cleaned[i].isalnum() or cleaned[i] == "_"):
                i += 1
                col += 1
            tokens.append(
                TlaToken("IDENT", cleaned[start:i], tok_line, tok_col, start,
                         i))
            continue
        i += 1
        col += 1
        tokens.append(TlaToken("OP", ch, tok_line, tok_col, start, i))
    return tuple(tokens)


def normalize_tla_expr(expr: str, *, source_name: str = "<expr>") -> str:
    """Returns a comment-free, single-space token-normalized string."""
    tokens = tokenize_tla(expr, source_name=source_name)
    return " ".join(tok.value for tok in tokens)


def update_bracket_depth(tok: TlaToken, depth: int) -> int:
    """Adjusts nesting depth across `()`, `[]`, `{}`, and `<<>>` pairs."""
    if tok.value in ("(", "[", "{", "<<"):
        return depth + 1
    if tok.value in (")", "]", "}", ">>"):
        return max(0, depth - 1)
    return depth


TLA_KEYWORDS: Final[frozenset[str]] = frozenset(
    "ACTION ASSUME ASSUMPTION AXIOM BOOLEAN BY CASE CHOOSE CONSTANT CONSTANTS "
    "COROLLARY DEF DEFINE DEFS DOMAIN ELSE ENABLED EXCEPT EXISTS EXTENDS FALSE "
    "FORALL HAVE HIDE IF IN INSTANCE LAMBDA LEMMA LET LOCAL MODULE NEW OBVIOUS "
    "OMITTED OTHER PICK PROOF PROPOSITION QED RECURSIVE STATE STRING SUBSET "
    "SUFFICES TAKE TEMPORAL THEN THEOREM TRUE UNCHANGED UNION USE VARIABLE "
    "VARIABLES WITH WITNESS".split())

_FRAME_TERMINATORS: Final[frozenset[str]] = frozenset(
    {"/\\", "\\/", ")", "]", "}", ">>", "ELSE", "IN", "THEN", ";", ","})


def _is_identity_self_frame(tokens: tuple[TlaToken, ...], idx: int,
                            var_name: str) -> bool:
    """Returns True when `var'` is strictly `var' = var` (identity frame)."""
    if (idx + 2 < len(tokens) and tokens[idx + 1].value == "=" and
            tokens[idx + 2].kind == "IDENT" and
            tokens[idx + 2].value == var_name):
        after = tokens[idx + 3].value if idx + 3 < len(tokens) else None
        if after is None or after in _FRAME_TERMINATORS:
            return True
    return False


def extract_primed_vars_from_tokens(
    tokens: tuple[TlaToken, ...],
    declared_vars: AbstractSet[str] | None = None,
    *,
    ignore_identity_frames: bool = True,
) -> frozenset[str]:
    """Collects primed identifiers (`x'` and nested `<<a, <<b, c>>>>'`)."""
    found: set[str] = set()
    for idx, tok in enumerate(tokens):
        if tok.value != "'" or idx == 0:
            continue
        prev = tokens[idx - 1]
        if prev.kind == "IDENT":
            if idx >= 2 and tokens[idx - 2].value == ".":
                continue
            if ignore_identity_frames and _is_identity_self_frame(
                    tokens, idx, prev.value):
                continue
            if declared_vars is None or prev.value in declared_vars:
                found.add(prev.value)
        elif prev.value == ">>":
            k, depth = idx - 2, 1
            while k >= 0 and depth > 0:
                if tokens[k].value == ">>":
                    depth += 1
                elif tokens[k].value == "<<":
                    depth -= 1
                elif (tokens[k].kind == "IDENT" and
                      (k == 0 or tokens[k - 1].value != ".") and
                      (declared_vars is None or
                       tokens[k].value in declared_vars)):
                    found.add(tokens[k].value)
                k -= 1
    return frozenset(found)


def extract_primed_vars(
    expr: str,
    declared_vars: AbstractSet[str] | None = None,
    *,
    source_name: str = "<expr>",
    ignore_identity_frames: bool = True,
) -> frozenset[str]:
    """Collects primed variable identifiers (`x'` / `<<a, <<b, c>>>>'`)."""
    return extract_primed_vars_from_tokens(
        tokenize_tla(expr, source_name=source_name),
        declared_vars=declared_vars,
        ignore_identity_frames=ignore_identity_frames,
    )


def extract_ident_refs(
        tokens: tuple[TlaToken, ...],
        bound: AbstractSet[str] = frozenset(),
) -> frozenset[str]:
    """Extracts identifier references ignoring keywords and `.field` names."""
    refs: set[str] = set()
    for idx, tok in enumerate(tokens):
        if (tok.kind != "IDENT" or tok.value in TLA_KEYWORDS or
                tok.value in bound):
            continue
        if idx > 0 and tokens[idx - 1].value == ".":
            continue
        if tok.value.startswith(("WF_", "SF_")):
            if len(tok.value) > 3:
                refs.add(tok.value[3:])
        else:
            refs.add(tok.value)
    return frozenset(refs)
