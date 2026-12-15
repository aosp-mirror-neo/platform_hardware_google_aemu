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
"""Pure zero-I/O shell-token, flag-prefix, and executable-name primitives."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from core.shell_lexer import (
    QuoteKind,
    ShellToken,
    SubstitutionKind,
    SubstitutionSpan,
)

__PURE_ZERO_IO__: Final[bool] = True

HELP_FLAGS: Final[frozenset[str]] = frozenset({"-h", "--help", "--version"})
_PARAM_MOD_CHARS: Final[frozenset[str]] = frozenset({"-", "=", "?", "+", ":"})
_RAW_WORD_EXPANSION_CHARS: Final[frozenset[str]] = frozenset(
    {"$", "`", '"', "'", "\\", "*", "?", "[", "{", "}"})


def raw_token_has_expansion(tok: str) -> bool:
    """Heuristic expansion scan for direct callers lacking shell-lexer tokens."""
    return any(ch in _RAW_WORD_EXPANSION_CHARS for ch in tok)


def _decode_dquote_chunk(
    raw_chunk: str,
    *,
    decode_escapes: bool = True,
) -> str:
    """Strips POSIX `\\<newline>` continuations and optional `"`/`\\`/`$`/`` ` `` escapes."""
    out: list[str] = []
    i = 0
    n = len(raw_chunk)
    while i < n:
        ch = raw_chunk[i]
        if ch == "\\" and i + 1 < n:
            nxt = raw_chunk[i + 1]
            if nxt == "\n":
                i += 2
                continue
            if nxt == "\r" and i + 2 < n and raw_chunk[i + 2] == "\n":
                i += 3
                continue
            if nxt == "\\":
                out.append("\\" if decode_escapes else "\\\\")
                i += 2
                continue
            if decode_escapes and nxt in ('"', "$", "`"):
                out.append(nxt)
                i += 2
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def normalize_exe_base(exe: str | None) -> str:
    """Normalizes a command executable basename without script extensions."""
    if not exe:
        return ""
    base = exe.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    low = base.lower()
    for suffix in (".exe", ".cmd", ".bat", ".par", ".py"):
        if low.endswith(suffix):
            low = low[:-len(suffix)]
            break
    return low


def is_short_bool_cluster(tok: str, short_chars: frozenset[str]) -> bool:
    """True for clustered single-dash bool flags (e.g. `-vv`, `-vq`, `-qv`)."""
    return (tok.startswith("-") and not tok.startswith("--") and
            len(tok) > 1 and tok[1:].isascii() and
            all(ch in short_chars for ch in tok[1:]))


def matches_long_flag_prefix(
    tok: str,
    full_flag: str,
    min_prefix: str,
) -> bool:
    """True when `tok`'s option name is an unambiguous prefix of `full_flag`."""
    name = tok.split("=", 1)[0]
    return name.startswith(min_prefix) and full_flag.startswith(name)


def has_unquoted_brace_expansion(tok: ShellToken) -> bool:
    """True when unquoted word parts can trigger Bash brace expansion."""
    # NUL separator prevents quoted fragments (`{1."".2}`) from creating `..`.
    unq = "\x00".join(p.literal_value or ""
                      for p in tok.parts
                      if p.kind == QuoteKind.UNQUOTED)
    opens: list[int] = []
    for idx, ch in enumerate(unq):
        if ch == "{":
            opens.append(idx)
        elif ch == "}" and opens and ("," in (inner := unq[opens.pop() + 1:idx])
                                      or ".." in inner):
            return True
    return False


def token_is_dynamic(tok: ShellToken) -> bool:
    """Returns True when `tok` is dynamic, unterminated, or contains NUL."""
    return (tok.unterminated or tok.has_nul_byte or tok.has_dynamic_expansion or
            tok.unquoted_literal_value is None)


def token_has_word_expansion(tok: ShellToken) -> bool:
    """True when `tok` triggers dynamic, unquoted glob, or brace expansion."""
    return (token_is_dynamic(tok) or tok.has_unquoted_glob or
            has_unquoted_brace_expansion(tok))


def _span_can_word_split(span: SubstitutionSpan) -> bool:
    """Returns True if `span` is unquoted or can expand to multiple argv words."""
    if not span.in_double_quotes:
        return True
    if span.kind == SubstitutionKind.VARIABLE:
        return span.var_name == "@"
    if span.kind != SubstitutionKind.PARAMETER:
        # Double-quoted `$(...)`, backticks, and `$((...))` yield one word
        # regardless of unquoted variables inside the nested subshell.
        return False
    norm = _decode_dquote_chunk(span.inner_text, decode_escapes=False)
    # Scalar length expansions (`"${#arr[@]}"`, `"${#@}"`) yield a single word.
    if norm.startswith("#") and len(norm) > 1 and norm[1] not in _PARAM_MOD_CHARS:
        return False
    # Bash indirect (`"${!ref}"`) and prefix (`"${!PRE_@}"`) expansions can
    # emit multiple argv words inside double quotes (`ref='arr[@]'`).
    if norm.startswith("!") and len(norm) > 1 and norm[1] not in _PARAM_MOD_CHARS:
        return True
    if span.var_name == "@" or norm.startswith("@") or "[@]" in norm:
        return True
    return any(_span_can_word_split(child) for child in span.children)


def token_can_word_split(tok: ShellToken) -> bool:
    """Returns True if `tok` can word-split, glob, brace-expand, or is bad."""
    if (tok.unterminated or tok.has_nul_byte or tok.has_unquoted_glob or
            has_unquoted_brace_expansion(tok)):
        return True
    if not token_is_dynamic(tok):
        return False
    if tok.substitutions:
        return any(_span_can_word_split(sub) for sub in tok.substitutions)
    return not tok.is_quoted


def _is_static_eq_option_name(name: str) -> bool:
    """True for bare static `--long` or `-x` flag names valid before `=`."""
    if name.startswith("--"):
        rest = name[2:]
        return (bool(rest) and rest.isascii() and
                all(ch.isalnum() or ch in "-_" for ch in rest))
    return (len(name) == 2 and name.startswith("-") and name[1].isascii() and
            name[1].isalnum())


def _try_split_eq_option(joined: str, tail_raw: str) -> str | None:
    """Normalizes `<joined><tail_raw>` into `<flag>=<value>` when static."""
    name, after = joined.split("=", 1)
    if _is_static_eq_option_name(name):
        return f"{name}={after}{tail_raw}"
    return None


def _extract_static_eq_option_token(tok: ShellToken) -> str | None:
    """Extracts `<static_flag>=<raw_tail>` for quoted dynamic `--flag=...` args.

    Normalizes tokens such as `"--change=$CL"`, `'--host'="$H"`, and
    `"--host"="$H"` whose flag name before `=` is statically known with no
    embedded substitution. Collapses POSIX `\\<newline>` line continuations
    inside double quotes while failing closed (`None`) on other escapes in the
    option name, dynamic names (`"--$FLAG=1"`), malformed tokens, or attached
    short flags (`"-mfoo=bar $USER"`). Escapes appearing *after* `=` (inside
    the value operand) are allowed. Does NOT mark the operand safe: callers
    must still honor `dyn_set` / `unq_set` / `token_can_word_split`.
    """
    if tok.unterminated or tok.has_nul_byte or tok.unquoted_literal_value is not None:
        return None
    if not tok.parts:
        return None
    buf: list[str] = []
    for p_idx, part in enumerate(tok.parts):
        if part.kind == QuoteKind.SUBSTITUTION:
            return None
        if part.literal_value is not None:
            buf.append(part.literal_value)
            joined = "".join(buf)
            if "=" in joined:
                rest_raw = "".join(p.raw_text for p in tok.parts[p_idx + 1:])
                return _try_split_eq_option(joined, rest_raw)
            continue
        if part.kind == QuoteKind.DOUBLE and part.raw_text.startswith('"'):
            inner_start = part.start + 1
            cut = part.end - (1 if part.raw_text.endswith('"') else 0)
            cut = min(
                (sub.start for sub in tok.substitutions
                 if part.start <= sub.start < part.end),
                default=cut,
            )
            if cut <= inner_start:
                return None
            rel_len = cut - inner_start
            raw_prefix = part.raw_text[1:1 + rel_len]
            # Single-pass POSIX double-quote decode collapses `\<newline>`
            # without mis-splitting `\\<newline>`; other decoded escapes
            # (`"`, `\`, `$`, `` ` ``) stay rejected by `_is_static_eq_option_name`.
            buf.append(_decode_dquote_chunk(raw_prefix))
            joined = "".join(buf)
            if "=" in joined:
                rest = part.raw_text[1 + rel_len:].removesuffix('"')
                rest += "".join(p.raw_text for p in tok.parts[p_idx + 1:])
                return _try_split_eq_option(joined, rest)
            return None
        return None
    return None


def _consume_suffix_chunk(chunk: str, remaining: int) -> tuple[str | None, int]:
    """Consumes `remaining` bytes from `chunk`; returns `(first_char, rem)`."""
    if remaining >= len(chunk):
        return (None, remaining - len(chunk))
    tail = chunk[remaining:]
    return (tail[0], 0) if tail else (None, 0)


def _dquote_pieces(part: object, subs: Sequence[tuple[int, int]]) -> list[str | None]:
    """Splits double-quoted `part` into decoded chunks and `None` sub markers."""
    raw, p_s = part.raw_text, part.start  # type: ignore[attr-defined]
    cur, end = p_s + 1, part.end - (1 if raw.endswith('"') else 0)  # type: ignore[attr-defined]
    pieces: list[str | None] = []
    for ss, se in subs:
        if se <= cur or ss >= end:
            continue
        if ss > cur:
            pieces.append(_decode_dquote_chunk(raw[cur - p_s:ss - p_s]))
        pieces.append(None)
        cur = max(cur, se)
    if cur < end:
        pieces.append(_decode_dquote_chunk(raw[cur - p_s:end - p_s]))
    return pieces


def _first_literal_suffix_char(tok: ShellToken, prefix_len: int) -> str | None:
    """Returns first guaranteed char past `prefix_len`, or `None` if empty-capable."""
    if tok.unterminated or tok.has_nul_byte:
        return None
    remaining = max(0, prefix_len)
    subs = sorted((s.start, s.end) for s in tok.substitutions)
    for part in tok.parts:
        if part.kind == QuoteKind.SUBSTITUTION:
            if remaining > 0:
                return None
            continue
        if part.literal_value is not None:
            chunks: Sequence[str | None] = (part.literal_value,)
        elif part.kind == QuoteKind.DOUBLE and part.raw_text.startswith('"'):
            chunks = _dquote_pieces(part, subs)
        else:
            return None
        for chunk in chunks:
            if chunk is None and remaining > 0:
                return None
            if chunk is None:
                continue
            ch, remaining = _consume_suffix_chunk(chunk, remaining)
            if ch is not None:
                return ch
    return None


def token_suffix_may_be_empty(tok: ShellToken, prefix_len: int) -> bool:
    """True when `tok` after `prefix_len` decoded bytes could expand empty.

    Used to fail closed on dynamic short-value flags such as `-m"$EMPTY"`,
    `"-m$EMPTY"`, `'-m'"$EMPTY"`, or `-C"$EMPTY"` whose attached operand has
    zero guaranteed literal characters and therefore collapses at runtime into
    a standalone option consuming the following argv token.
    """
    return _first_literal_suffix_char(tok, prefix_len) is None


def _matches_flag_or_eq(cand: str, flag: str) -> bool:
    return cand == flag or cand.startswith(f"{flag}=")


def _scan_static_prefix(
    tok: ShellToken, *, stop_on_glob_brace: bool,
) -> tuple[str | None, bool]:
    """Scans decoded prefix before dynamic/substitution (and glob/brace)."""
    if tok.unterminated or tok.has_nul_byte or not tok.parts:
        return (None, False)
    check_glob = stop_on_glob_brace and tok.has_unquoted_glob
    check_brace = stop_on_glob_brace and has_unquoted_brace_expansion(tok)
    if (tok.unquoted_literal_value is not None and not check_glob and
            not check_brace):
        return (tok.unquoted_literal_value, False)
    buf: list[str] = []
    subs = sorted((s.start, s.end) for s in tok.substitutions)
    for part in tok.parts:
        if part.kind == QuoteKind.SUBSTITUTION:
            return ("".join(buf), True)
        if part.literal_value is not None:
            text = part.literal_value
            stop = (
                next(
                    (i for i, ch in enumerate(text)
                     if (check_glob and ch in "*?[") or
                     (check_brace and ch == "{")), None)
                if part.kind == QuoteKind.UNQUOTED and
                (check_glob or check_brace) else None)
            if stop is not None:
                buf.append(text[:stop])
                return ("".join(buf), True)
            buf.append(text)
            continue
        if part.kind != QuoteKind.DOUBLE or not part.raw_text.startswith('"'):
            return ("".join(buf), True)
        for chunk in _dquote_pieces(part, subs):
            if chunk is None:
                return ("".join(buf), True)
            buf.append(chunk)
    return ("".join(buf), True)


def token_static_prefix(tok: ShellToken) -> str | None:
    """Returns decoded literal prefix before the first dynamic substitution."""
    return _scan_static_prefix(tok, stop_on_glob_brace=False)[0]


def _part_lit_no_subs(part: object, subs: Sequence[tuple[int, int]]) -> str:
    """Returns `part`'s decoded literal text with substitutions dropped."""
    lit = part.literal_value  # type: ignore[attr-defined]
    if lit is not None:
        return lit
    if part.kind == QuoteKind.DOUBLE and part.raw_text.startswith('"'):  # type: ignore[attr-defined]
        return "".join(c for c in _dquote_pieces(part, subs) if c is not None)
    return ""


def _brace_matches_flag(tok: ShellToken, flag: str) -> bool:
    """True if first unquoted `{a,b}` group expands to `flag[=...]`."""
    subs = sorted((s.start, s.end) for s in tok.substitutions)
    items: list[tuple[bool, str]] = []
    for part in tok.parts:
        val = _part_lit_no_subs(part, subs)
        if part.kind == QuoteKind.UNQUOTED and part.literal_value is not None:
            items.extend((ch in "{,}", ch) for ch in val)
        elif val:
            items.append((False, val))
    pos = 0
    while (pos := next((i for i in range(pos, len(items))
                        if items[i] == (True, "{")), -1)) >= 0:
        depth, alts, cur, end = 1, [], [], -1
        for i in range(pos + 1, len(items)):
            ctrl, ch = items[i]
            if ctrl and ch == "{":
                depth += 1
            elif ctrl and ch == "," and depth == 1:
                alts.append("".join(cur))
                cur = []
                continue
            elif ctrl and ch == "}" and depth == 1:
                alts.append("".join(cur))
                end = i
                break
            elif ctrl and ch == "}":
                depth -= 1
            cur.append(ch)
        if end < 0:
            break
        if len(alts) >= 2:
            h = "".join(t for _, t in items[:pos])
            t = "".join(t for _, t in items[end + 1:])
            return any(_matches_flag_or_eq(f"{h}{a}{t}", flag) for a in alts)
        pos = end + 1
    return False


def token_may_match_flag(tok: ShellToken, flag: str) -> bool:
    """True if `tok` matches or could expand to `flag` or `flag=<val>`."""
    head, has_exp = _scan_static_prefix(tok, stop_on_glob_brace=True)
    if head is None:
        return False
    if _matches_flag_or_eq(head, flag):
        return True
    if not has_exp:
        return False
    min_prefix = "--" if flag.startswith("--") else "-"
    if len(head) >= len(min_prefix) and flag.startswith(head):
        return True
    if token_is_dynamic(tok):
        subs = sorted((s.start, s.end) for s in tok.substitutions)
        lit = "".join(_part_lit_no_subs(p, subs) for p in tok.parts)
        if _matches_flag_or_eq(lit, flag):
            return True
    return has_unquoted_brace_expansion(tok) and _brace_matches_flag(tok, flag)


def normalized_flag_arg(tok: ShellToken, fallback: str) -> str:
    """Returns `tok`'s literal text, unwrapped quoted `<flag>=<tail>`, or `fallback`.

    Prefers `tok.unquoted_literal_value` for static tokens; for quoted dynamic
    options (`"--change=$CL"`, `'--host'="$H"`), unwraps the statically known
    `<flag>=<raw_tail>` form (collapsing POSIX double-quote `\\<newline>`
    continuations), else returns `fallback`.
    """
    if tok.unquoted_literal_value is not None:
        return tok.unquoted_literal_value
    unwrapped = _extract_static_eq_option_token(tok)
    return unwrapped if unwrapped is not None else fallback


def normalize_flag_args(
    args: Sequence[str],
    arg_tokens: Sequence[ShellToken] | None,
) -> tuple[str, ...]:
    """Applies `normalized_flag_arg` positionally when `arg_tokens` exist."""
    if arg_tokens is None:
        return tuple(args)
    return tuple(
        normalized_flag_arg(arg_tokens[i], arg)
        if i < len(arg_tokens) else arg
        for i, arg in enumerate(args))


def is_pure_help_args(args: Sequence[str]) -> bool:
    """True only for standalone `--version` or `[subcmd...] (-h|--help)`."""
    if not args:
        return False
    if len(args) == 1 and args[0] == "--version":
        return True
    if args[-1] not in ("-h", "--help"):
        return False
    prefix = args[:-1]
    if len(prefix) > 3:
        return False
    return all(
        bool(tok) and not tok.startswith("-") and
        tok.replace("-", "").replace("_", "").isalpha() for tok in prefix)


__all__ = [
    "HELP_FLAGS",
    "has_unquoted_brace_expansion",
    "is_pure_help_args",
    "is_short_bool_cluster",
    "matches_long_flag_prefix",
    "normalize_exe_base",
    "normalize_flag_args",
    "normalized_flag_arg",
    "raw_token_has_expansion",
    "token_can_word_split",
    "token_has_word_expansion",
    "token_is_dynamic",
    "token_may_match_flag",
    "token_static_prefix",
    "token_suffix_may_be_empty",
]
