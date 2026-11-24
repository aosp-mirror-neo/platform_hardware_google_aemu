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
"""Pure zero-I/O TLA+ module parser, AST types, and identifier extractors."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Final

from core.errors import FormalGateError
from lib.formal.tlc_lexer import (
    TLA_KEYWORDS,
    TlaToken,
    extract_ident_refs,
    extract_primed_vars,  # noqa: F401
    extract_primed_vars_from_tokens,
    strip_tla_comments,
    tokenize_tla,
    update_bracket_depth,
)

__PURE_ZERO_IO__: Final[bool] = True

STDLIB_TLA_MODULES: Final[frozenset[str]] = frozenset(
    "Bags FiniteSets Integers Json Naturals Randomization Reals Sequences "
    "TLC TLCExt".split())

_STMT_KEYWORDS: Final[frozenset[str]] = frozenset(
    "ASSUME ASSUMPTION AXIOM CONSTANT CONSTANTS COROLLARY EXTENDS INSTANCE "
    "LEMMA PROPOSITION RECURSIVE THEOREM VARIABLE VARIABLES".split())

_NAMED_PROP_STMTS: Final[frozenset[str]] = frozenset(
    "ASSUME ASSUMPTION AXIOM COROLLARY LEMMA PROPOSITION THEOREM".split())


@dataclass(frozen=True)
class _DeclStart:
    """One top-level declaration boundary scanned inside a TLA+ module body."""

    kind: str
    tok_start: int
    content_start: int
    is_local: bool = False
    params: tuple[str, ...] = ()
    header_signature: str = ""
    header_refs: frozenset[str] = frozenset()


@dataclass(frozen=True)
class TlaOperatorDef:
    """Deep-frozen AST record for a single top-level TLA+ operator."""

    name: str
    params: tuple[str, ...]
    body: str
    normalized_body: str
    module_name: str
    is_local: bool = False
    start_line: int = 1
    end_line: int = 1
    body_start_line: int = 1
    body_start_col: int = 1
    header_signature: str = ""
    referenced_ops: frozenset[str] = frozenset()
    direct_mutated_vars: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        object.__setattr__(self, "params", tuple(self.params))
        object.__setattr__(self, "referenced_ops",
                           frozenset(self.referenced_ops))
        object.__setattr__(self, "direct_mutated_vars",
                           frozenset(self.direct_mutated_vars))


@dataclass(frozen=True)
class TlaModule:
    """Deep-frozen parsed representation of one `.tla` module."""

    name: str
    extends: tuple[str, ...] = ()
    instances: tuple[str, ...] = ()
    variables: tuple[str, ...] = ()
    constants: tuple[str, ...] = ()
    assumes: tuple[str, ...] = ()
    operators: Mapping[str, TlaOperatorDef] = field(
        default_factory=lambda: MappingProxyType({}))
    end_marker_offset: int = 0

    def __post_init__(self) -> None:
        for attr in ("extends", "instances", "variables", "constants",
                     "assumes"):
            object.__setattr__(self, attr, tuple(getattr(self, attr)))
        object.__setattr__(self, "operators",
                           MappingProxyType(dict(self.operators)))


def _is_module_header(tokens: tuple[TlaToken, ...], idx: int,
                      limit: int) -> bool:
    """Matches 4-token `---- MODULE <Name> ----` delimiter lines."""
    return (idx + 3 < limit and tokens[idx].kind == "DASHES" and
            tokens[idx + 1].value == "MODULE" and
            tokens[idx + 2].kind == "IDENT" and
            tokens[idx + 3].kind == "DASHES")


def _extract_fn_def_header(
    inner: tuple[TlaToken, ...],) -> tuple[tuple[str, ...], frozenset[str]]:
    """Extracts bound tuple/scalar vars and domain refs from `[x \\in S]`."""
    params: list[str] = []
    domain_toks: list[TlaToken] = []
    in_dom = False
    depth = 0
    for tok in inner:
        if depth == 0 and tok.value == "\\in":
            in_dom = True
            continue
        if depth == 0 and tok.value == "," and in_dom:
            in_dom = False
            continue
        if in_dom:
            domain_toks.append(tok)
        elif tok.kind == "IDENT" and tok.value not in TLA_KEYWORDS:
            params.append(tok.value)
        depth = update_bracket_depth(tok, depth)
    refs = extract_ident_refs(tuple(domain_toks), frozenset(params))
    return tuple(params), refs


def _match_op_header(
    tokens: tuple[TlaToken, ...],
    idx: int,
    limit: int,
) -> tuple[str, tuple[str, ...], int, str, frozenset[str]] | None:
    """Matches `Name ==`, `Name(p1, p2) ==`, or `Name[x \\in S] ==`."""
    tok = tokens[idx]
    if tok.kind != "IDENT" or tok.value in TLA_KEYWORDS or idx + 1 >= limit:
        return None
    nxt = tokens[idx + 1]
    if nxt.value == "==":
        return tok.value, (), idx + 2, "", frozenset()
    if nxt.value not in ("(", "["):
        return None
    close = ")" if nxt.value == "(" else "]"
    depth, j = 1, idx + 2
    while j < limit and depth > 0:
        cur = tokens[j]
        if cur.value == nxt.value:
            depth += 1
        elif cur.value == close:
            depth -= 1
            if depth == 0:
                break
        j += 1
    if depth != 0 or j + 1 >= limit or tokens[j + 1].value != "==":
        return None
    inner = tokens[idx + 2:j]
    sig = " ".join(t.value for t in tokens[idx + 1:j + 1])
    if nxt.value == "[":
        params, hdr_refs = _extract_fn_def_header(inner)
    else:
        params = tuple(t.value
                       for t in inner
                       if t.kind == "IDENT" and t.value not in TLA_KEYWORDS)
        hdr_refs = frozenset()
    return tok.value, params, j + 2, sig, hdr_refs


def _find_module_bounds(
    tokens: tuple[TlaToken, ...],
    source_name: str,
) -> tuple[str, int, int, int]:
    """Finds `(module_name, body_start_idx, body_end_idx, end_char_offset)`."""
    n = len(tokens)
    header_idx = next(
        (i + 4 for i in range(n - 3) if _is_module_header(tokens, i, n)), None)
    if header_idx is None:
        raise FormalGateError(
            f"{source_name}: missing TLA+ '---- MODULE <Name> ----' header.",
            remediation="Add a valid `---- MODULE <Name> ----` line.",
            details={"source": source_name})
    module_name = tokens[header_idx - 2].value
    sub_depth, k = 1, header_idx
    while k < n:
        if _is_module_header(tokens, k, n):
            sub_depth += 1
            k += 4
            continue
        if tokens[k].kind == "EQS":
            sub_depth -= 1
            if sub_depth == 0:
                return module_name, header_idx, k, tokens[k].start
        k += 1
    raise FormalGateError(
        f"{source_name}: missing '====' for module {module_name!r}.",
        remediation=f"Close module {module_name!r} with `====`.",
        details={
            "source": source_name,
            "module": module_name
        })


def _skip_submodule(tokens: tuple[TlaToken, ...], idx: int, limit: int,
                    source_name: str) -> int:
    """Advances past a nested `---- MODULE <Sub> ---- ... ====` block."""
    sub_depth = 1
    k = idx + 4
    while k < limit and sub_depth > 0:
        if _is_module_header(tokens, k, limit):
            sub_depth += 1
            k += 4
        elif tokens[k].kind == "EQS":
            sub_depth -= 1
            k += 1
        else:
            k += 1
    if sub_depth != 0:
        raise FormalGateError(
            f"{source_name}: unterminated nested submodule block.",
            remediation="Close the nested submodule with `====`.",
            details={"source": source_name})
    return k


def _extract_decl_idents(tokens: tuple[TlaToken, ...], start: int,
                         end: int) -> list[str]:
    out: list[str] = []
    depth = 0
    for tok in tokens[start:end]:
        if depth == 0 and tok.kind == "IDENT" and tok.value not in TLA_KEYWORDS:
            out.append(tok.value)
        depth = update_bracket_depth(tok, depth)
    return out


def _scan_top_level_decls(
    tokens: tuple[TlaToken, ...],
    body_start: int,
    body_end: int,
    mod_name: str,
    source_name: str,
) -> list[_DeclStart]:
    starts: list[_DeclStart] = []
    depth = let_depth = 0
    idx = body_start
    while idx < body_end:
        tok = tokens[idx]
        if depth == 0 and tok.value == "LET":
            let_depth += 1
            idx += 1
            continue
        if depth == 0 and tok.value == "IN" and let_depth > 0:
            let_depth -= 1
            idx += 1
            continue
        if depth == 0 and let_depth == 0:
            if tok.kind == "DASHES":
                if _is_module_header(tokens, idx, body_end):
                    # Submodule separator terminates prior top-level decl.
                    starts.append(_DeclStart("SUBMOD", idx, idx))
                    idx = _skip_submodule(tokens, idx, body_end, source_name)
                    continue
                starts.append(_DeclStart("SEP", idx, idx + 1))
                idx += 1
                continue
            if tok.value == "LOCAL":
                nxt = idx + 1
                if nxt < body_end and tokens[nxt].value == "INSTANCE":
                    starts.append(
                        _DeclStart("INSTANCE", idx, nxt + 1, is_local=True))
                    idx = nxt + 1
                    continue
                hdr = (_match_op_header(tokens, nxt, body_end)
                       if nxt < body_end else None)
                if hdr is not None:
                    starts.append(
                        _DeclStart(f"OP:{hdr[0]}",
                                   idx,
                                   hdr[2],
                                   is_local=True,
                                   params=hdr[1],
                                   header_signature=hdr[3],
                                   header_refs=hdr[4]))
                    idx = hdr[2]
                    # Skip immediate `INSTANCE` in `LOCAL S == INSTANCE Mod`
                    # so `S` stays a single operator keeping its `WITH` clause.
                    if idx < body_end and tokens[idx].value == "INSTANCE":
                        idx += 1
                    continue
            if tok.value in _STMT_KEYWORDS:
                c_start = idx + 1
                # Advance past `Name ==` on named ASSUME/AXIOM/THEOREM forms.
                if (tok.value in _NAMED_PROP_STMTS and idx + 2 < body_end and
                        tokens[idx + 1].kind == "IDENT" and
                        tokens[idx + 2].value == "=="):
                    idx += 3
                else:
                    idx += 1
                starts.append(
                    _DeclStart(tok.value,
                               tok_start=c_start - 1,
                               content_start=c_start))
                continue
            hdr = _match_op_header(tokens, idx, body_end)
            if hdr is not None:
                starts.append(
                    _DeclStart(f"OP:{hdr[0]}",
                               idx,
                               hdr[2],
                               params=hdr[1],
                               header_signature=hdr[3],
                               header_refs=hdr[4]))
                idx = hdr[2]
                # Skip immediate `INSTANCE` in `S == INSTANCE Mod [WITH ...]`
                # so `S` stays intact instead of breaking at `_STMT_KEYWORDS`.
                if idx < body_end and tokens[idx].value == "INSTANCE":
                    idx += 1
                continue
        depth = update_bracket_depth(tok, depth)
        idx += 1
    if let_depth != 0:
        raise FormalGateError(
            f"{source_name}: unbalanced LET/IN block inside {mod_name!r}.",
            remediation="Ensure every LET has a matching IN.",
            details={
                "source": source_name,
                "module": mod_name
            })
    return starts


def parse_tla_module(source: str, *, source_name: str = "<tla>") -> TlaModule:
    """Parses a `.tla` module's header, declarations, and top-level ops."""
    stripped = strip_tla_comments(source,
                                  source_name=source_name,
                                  stop_at_module_end=True)
    tokens = tokenize_tla(stripped,
                          source_name=source_name,
                          already_stripped=True)
    mod_name, b_start, b_end, end_offset = _find_module_bounds(
        tokens, source_name)
    starts = _scan_top_level_decls(tokens, b_start, b_end, mod_name,
                                   source_name)
    extends: list[str] = []
    instances: list[str] = []
    variables: list[str] = []
    constants: list[str] = []
    assumes: list[str] = []
    operators: dict[str, TlaOperatorDef] = {}
    for s_idx, decl in enumerate(starts):
        c_end = (starts[s_idx + 1].tok_start if s_idx +
                 1 < len(starts) else b_end)
        kind = decl.kind
        if kind == "EXTENDS":
            extends.extend(
                _extract_decl_idents(tokens, decl.content_start, c_end))
        elif kind == "INSTANCE":
            if (decl.content_start < c_end and
                    tokens[decl.content_start].kind == "IDENT"):
                instances.append(tokens[decl.content_start].value)
        elif kind in ("VARIABLE", "VARIABLES"):
            variables.extend(
                _extract_decl_idents(tokens, decl.content_start, c_end))
        elif kind in ("CONSTANT", "CONSTANTS"):
            constants.extend(
                _extract_decl_idents(tokens, decl.content_start, c_end))
        elif kind in ("ASSUME", "ASSUMPTION", "AXIOM"):
            slice_toks = tokens[decl.content_start:c_end]
            # Strip optional leading `Name ==` label so clause parity checks expr.
            if (len(slice_toks) >= 2 and slice_toks[0].kind == "IDENT" and
                    slice_toks[1].value == "=="):
                slice_toks = slice_toks[2:]
            assumes.append(" ".join(t.value for t in slice_toks))
        elif kind.startswith("OP:"):
            op_name = kind[3:]
            slice_toks = tokens[decl.content_start:c_end]
            if not slice_toks:
                continue
            if (len(slice_toks) >= 2 and slice_toks[0].value == "INSTANCE" and
                    slice_toks[1].kind == "IDENT"):
                instances.append(slice_toks[1].value)
            raw_body = stripped[slice_toks[0].start:slice_toks[-1].end].strip()
            refs = extract_ident_refs(slice_toks, frozenset(
                decl.params)) | decl.header_refs
            operators[op_name] = TlaOperatorDef(
                name=op_name,
                params=decl.params,
                body=raw_body,
                normalized_body=" ".join(t.value for t in slice_toks),
                module_name=mod_name,
                is_local=decl.is_local,
                start_line=tokens[decl.tok_start].line,
                end_line=slice_toks[-1].line,
                body_start_line=slice_toks[0].line,
                body_start_col=slice_toks[0].col,
                header_signature=decl.header_signature,
                referenced_ops=refs,
                direct_mutated_vars=extract_primed_vars_from_tokens(slice_toks),
            )
    return TlaModule(
        name=mod_name,
        extends=tuple(dict.fromkeys(extends)),
        instances=tuple(dict.fromkeys(instances)),
        variables=tuple(dict.fromkeys(variables)),
        constants=tuple(dict.fromkeys(constants)),
        assumes=tuple(assumes),
        operators=operators,
        end_marker_offset=end_offset,
    )
