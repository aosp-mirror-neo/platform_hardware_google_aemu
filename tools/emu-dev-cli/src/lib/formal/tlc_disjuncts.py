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
"""Pure zero-I/O TLA+ `Next` action disjunct & `ScopedActionContext` splitter."""

from __future__ import annotations

from collections.abc import Mapping, Set as AbstractSet
from typing import Final

from lib.formal.tlc_ast import (
    TlaOperatorDef,
    extract_ident_refs,
    extract_primed_vars_from_tokens,
)
from lib.formal.tlc_lexer import TlaToken, tokenize_tla, update_bracket_depth
from lib.formal.tlc_module_graph import expand_primed_vars
from lib.formal.tlc_scope import (
    ActionDisjunct,
    ExistentialBinder,
    LetFrame,
    ScopedActionContext,
)

__PURE_ZERO_IO__: Final[bool] = True

_MAX_INLINE_DEPTH: Final[int] = 16
_MAX_DISJUNCTS: Final[int] = 128
_PREFIX_SCOPE_KEYWORDS: Final[frozenset[str]] = frozenset(
    "CASE CHOOSE EXISTS FORALL IF LET \\A \\E".split())


def _pad_op_body(op_def: TlaOperatorDef) -> str:
    """Left-pads line 1 so tokenized columns match original `.tla` bullet cols."""
    return (" " * max(0, op_def.body_start_col - 1)) + op_def.body


def _slice_text(raw: str, toks: tuple[TlaToken, ...]) -> str:
    return raw[toks[0].start:toks[-1].end].strip() if toks else ""


def _strip_outer_parens(toks: tuple[TlaToken, ...]) -> tuple[TlaToken, ...]:
    while len(toks) >= 2 and toks[0].value == "(" and toks[-1].value == ")":
        depth, wraps = 0, True
        for i, tok in enumerate(toks):
            if tok.value == "(":
                depth += 1
            elif tok.value == ")":
                depth -= 1
                if depth == 0 and i < len(toks) - 1:
                    wraps = False
                    break
        if not wraps or depth != 0:
            break
        toks = toks[1:-1]
    return toks


def _split_bullet_list(toks: tuple[TlaToken, ...],
                       op: str) -> list[tuple[TlaToken, ...]] | None:
    if not toks or toks[0].value != op:
        return None
    b_col, depth, let_d = toks[0].col, 0, 0
    cuts = [0]
    for i in range(1, len(toks)):
        val = toks[i].value
        if depth == 0 and val == "LET":
            let_d += 1
        elif depth == 0 and val == "IN" and let_d > 0:
            let_d -= 1
        elif (depth == 0 and let_d == 0 and val == op and
              toks[i].col == b_col and toks[i].line != toks[i - 1].line):
            cuts.append(i)
        else:
            depth = update_bracket_depth(toks[i], depth)
    if len(cuts) == 1:
        return [toks[1:]] if len(toks) > 1 else None
    parts = [
        toks[pos + 1:(cuts[k + 1] if k + 1 < len(cuts) else len(toks))]
        for k, pos in enumerate(cuts)
    ]
    return [g for g in parts if g]


def _split_infix(toks: tuple[TlaToken, ...],
                 op: str) -> list[tuple[TlaToken, ...]] | None:
    """Splits on top-level `op`, stopping when an unparenthesized prefix opens.

    In TLA+, prefix constructs (`LET`, `IF`, `\\E`, `\\A`, `CHOOSE`, `CASE`)
    extend rightward to the end of their enclosing delimiter/bullet, so infix
    operators inside their body must never be split at the outer level.
    """
    cuts: list[int] = []
    depth = 0
    for i, tok in enumerate(toks):
        if depth == 0:
            if tok.value in _PREFIX_SCOPE_KEYWORDS:
                break
            if tok.value == op:
                cuts.append(i)
                continue
        depth = update_bracket_depth(tok, depth)
    if not cuts:
        return None
    parts: list[tuple[TlaToken, ...]] = []
    prev = 0
    for c in cuts:
        if prev < c:
            parts.append(toks[prev:c])
        prev = c + 1
    if prev < len(toks):
        parts.append(toks[prev:])
    return parts if len(parts) > 1 else None


def _split_leading_let(
    raw: str,
    toks: tuple[TlaToken, ...],
) -> tuple[LetFrame, tuple[TlaToken, ...]] | None:
    if not toks or toks[0].value != "LET":
        return None
    depth = let_d = 0
    for i, tok in enumerate(toks):
        if depth == 0 and tok.value == "LET":
            let_d += 1
        elif depth == 0 and tok.value == "IN":
            let_d -= 1
            if let_d == 0:
                defs_toks, body_toks = toks[1:i], toks[i + 1:]
                if defs_toks and body_toks:
                    return (LetFrame(_slice_text(raw, defs_toks),
                                     defs_toks[0].col), body_toks)
                return None
        else:
            depth = update_bracket_depth(tok, depth)
    return None


def _build_binder(raw: str, v_toks: tuple[TlaToken, ...],
                  d_toks: tuple[TlaToken, ...]) -> ExistentialBinder:
    return ExistentialBinder(
        params=tuple(t.value for t in v_toks if t.kind == "IDENT"),
        pattern=_slice_text(raw, v_toks),
        domain_expr=_slice_text(raw, d_toks),
    )


def _split_leading_exists(
    raw: str,
    toks: tuple[TlaToken, ...],
) -> tuple[tuple[ExistentialBinder, ...], tuple[TlaToken, ...]] | None:
    if not toks or toks[0].value not in ("\\E", "EXISTS"):
        return None
    depth, colon = 0, -1
    for i in range(1, len(toks)):
        if depth == 0 and toks[i].value == ":":
            colon = i
            break
        depth = update_bracket_depth(toks[i], depth)
    if colon < 1 or colon + 1 >= len(toks):
        return None
    hdr, body = toks[1:colon], toks[colon + 1:]
    binders: list[ExistentialBinder] = []
    seg, in_pos, hd = 0, -1, 0
    for j, ht in enumerate(hdr):
        if hd == 0 and ht.value == "\\in":
            in_pos = j
        elif hd == 0 and ht.value == "," and in_pos >= 0:
            binders.append(
                _build_binder(raw, hdr[seg:in_pos], hdr[in_pos + 1:j]))
            seg, in_pos = j + 1, -1
        else:
            hd = update_bracket_depth(ht, hd)
    if in_pos >= 0:
        binders.append(_build_binder(raw, hdr[seg:in_pos], hdr[in_pos + 1:]))
    if not binders or any(not b.params for b in binders):
        return None
    return tuple(binders), body


def _match_direct_call(
    toks: tuple[TlaToken, ...],
    operators: Mapping[str, TlaOperatorDef],
) -> str | None:
    if not toks or toks[0].kind != "IDENT" or toks[0].value not in operators:
        return None
    if len(toks) == 1:
        return toks[0].value
    if toks[1].value != "(" or toks[-1].value != ")":
        return None
    depth = 0
    for i in range(1, len(toks)):
        if toks[i].value == "(":
            depth += 1
        elif toks[i].value == ")":
            depth -= 1
            if depth == 0 and i < len(toks) - 1:
                return None
    return toks[0].value if depth == 0 else None


def _has_splittable_disjunction(
    raw: str,
    toks: tuple[TlaToken, ...],
    operators: Mapping[str, TlaOperatorDef],
    seen: frozenset[str],
    depth: int = 0,
    root_module: str | None = None,
) -> bool:
    """Returns True when `toks` exposes `\\/` directly or inside `LET`/`\\E`/`/\\`."""
    cur = _strip_outer_parens(toks)
    if not cur or depth > _MAX_INLINE_DEPTH:
        return False
    if _split_bullet_list(cur, "\\/") is not None:
        return True
    if (let_s := _split_leading_let(raw, cur)) is not None:
        return _has_splittable_disjunction(raw, let_s[1], operators, seen,
                                           depth + 1, root_module)
    if (ex_s := _split_leading_exists(raw, cur)) is not None:
        return _has_splittable_disjunction(raw, ex_s[1], operators, seen,
                                           depth + 1, root_module)
    if _split_infix(cur, "\\/") is not None:
        return True
    conj = _split_bullet_list(cur, "/\\") or _split_infix(cur, "/\\")
    if conj is not None:
        return any(
            _has_splittable_disjunction(raw, p, operators, seen, depth + 1,
                                        root_module) for p in conj)
    if len(cur) == 1 and cur[0].kind == "IDENT" and cur[0].value in operators:
        name = cur[0].value
        op_def = operators[name]
        if (name not in seen and not op_def.params and
                (root_module is None or op_def.module_name == root_module)):
            padded = _pad_op_body(op_def)
            return _has_splittable_disjunction(
                padded, tokenize_tla(padded, already_stripped=True), operators,
                seen | {name}, depth + 1, root_module)
    return False


def compute_transitive_closure(
    root_ops: AbstractSet[str],
    operators: Mapping[str, TlaOperatorDef],
) -> frozenset[str]:
    """Returns all operator names transitively reachable from `root_ops`."""
    visited: set[str] = set()
    stack = [op for op in root_ops if op in operators]
    while stack:
        cur = stack.pop()
        if cur in visited:
            continue
        visited.add(cur)
        stack.extend(ref for ref in operators[cur].referenced_ops
                     if ref in operators and ref not in visited)
    return frozenset(visited)


def compute_transitive_mutated_vars(
    body_toks: tuple[TlaToken, ...],
    operators: Mapping[str, TlaOperatorDef],
    declared_vars: AbstractSet[str],
) -> frozenset[str]:
    """Collects mutated variables (`x'`, `vars'`) skipping identity `x' = x`."""
    raw_primed = set(extract_primed_vars_from_tokens(body_toks))
    for op_name in compute_transitive_closure(extract_ident_refs(body_toks),
                                              operators):
        raw_primed |= operators[op_name].direct_mutated_vars
    return expand_primed_vars(raw_primed, operators, declared_vars)


def decompose_next_disjuncts(
    next_op: str,
    operators: Mapping[str, TlaOperatorDef],
    declared_vars: AbstractSet[str],
    *,
    root_module: str | None = None,
    has_non_root_local_refs: bool = False,
) -> tuple[ActionDisjunct, ...]:
    """Decomposes `next_op` into leaf `ActionDisjunct`s with scope context."""
    root_def = operators.get(next_op)
    if root_def is None:
        return ()
    inline_mod = root_module if root_module is not None else root_def.module_name
    if (root_module is not None and root_def.module_name != root_module and
            has_non_root_local_refs):
        # Root NEXT is inherited from an EXTENDS module and references LOCAL
        # definitions that would be out of scope inside the companion root `.tla`.
        padded = _pad_op_body(root_def)
        toks = tokenize_tla(padded, already_stripped=True)
        refs = frozenset({next_op}) | extract_ident_refs(toks)
        muts = compute_transitive_mutated_vars(toks, operators, declared_vars)
        return (ActionDisjunct(
            disjunct_id=f"{next_op}#0",
            name=next_op,
            tlc_action_name=next_op,
            body=next_op,
            normalized_body=next_op,
            context=ScopedActionContext(),
            referenced_ops=refs,
            mutated_vars=muts,
            start_line=root_def.body_start_line,
            end_line=root_def.body_start_line,
            is_nested_in_conjunction=False,
            body_start_col=root_def.body_start_col,
        ),)
    results: list[ActionDisjunct] = []

    def _emit_leaf(raw: str, toks: tuple[TlaToken,
                                         ...], ctx: ScopedActionContext,
                   tlc_act: str, nested: bool, base_line: int) -> None:
        body_text = _slice_text(raw, toks)
        direct_name = _match_direct_call(toks, operators)
        bound = frozenset(ctx.all_params())
        refs: set[str] = {direct_name} if direct_name else set()
        muts: set[str] = set()
        for piece in (body_text, *ctx.enclosing_conjuncts, *ctx.lets,
                      *(ex.domain_expr for ex in ctx.existentials)):
            pt = tokenize_tla(piece, already_stripped=True)
            refs |= extract_ident_refs(pt, bound)
            muts |= compute_transitive_mutated_vars(pt, operators,
                                                    declared_vars)
        results.append(
            ActionDisjunct(
                disjunct_id=f"{direct_name or tlc_act}#{len(results)}",
                name=direct_name,
                tlc_action_name=(direct_name
                                 if direct_name and not nested else tlc_act),
                body=body_text,
                normalized_body=" ".join(t.value for t in toks),
                context=ctx,
                referenced_ops=frozenset(refs),
                mutated_vars=frozenset(muts),
                start_line=base_line + toks[0].line - 1,
                end_line=base_line + toks[-1].line - 1,
                is_nested_in_conjunction=nested,
                body_start_col=toks[0].col,
            ))

    def _walk(
        raw: str,
        toks: tuple[TlaToken, ...],
        ctx: ScopedActionContext,
        tlc_act: str,
        nested: bool,
        base_line: int,
        seen: frozenset[str],
        depth: int,
        pending: tuple[tuple[str, tuple[TlaToken, ...], int], ...] = (),
    ) -> None:
        if len(results) >= _MAX_DISJUNCTS:
            return
        toks = _strip_outer_parens(toks)
        if not toks:
            return
        if (b_parts := _split_bullet_list(toks, "\\/")) is not None:
            for part in b_parts:
                _walk(raw, part, ctx, tlc_act, nested, base_line, seen, depth,
                      pending)
            return
        if (let_s := _split_leading_let(raw, toks)) is not None:
            _walk(raw, let_s[1], ctx.with_frame(let_s[0]), tlc_act, nested,
                  base_line, seen, depth, pending)
            return
        if (ex_s := _split_leading_exists(raw, toks)) is not None:
            _walk(raw, ex_s[1], ctx.with_frame(*ex_s[0]), tlc_act, nested,
                  base_line, seen, depth, pending)
            return
        if (i_parts := _split_infix(toks, "\\/")) is not None:
            for part in i_parts:
                _walk(raw, part, ctx, tlc_act, nested, base_line, seen, depth,
                      pending)
            return
        conj_parts = _split_bullet_list(toks, "/\\") or _split_infix(
            toks, "/\\")
        if conj_parts is not None:
            disj_idx = [
                i for i, p in enumerate(conj_parts)
                if _has_splittable_disjunction(raw, p, operators, seen, 0,
                                               inline_mod)
            ]
            if disj_idx:
                first_i = disj_idx[0]
                static_idx = [
                    i for i in range(len(conj_parts)) if i not in disj_idx
                ]
                sib_texts = tuple(
                    _slice_text(raw, conj_parts[i]) for i in static_idx)
                sib_cols = tuple(conj_parts[i][0].col for i in static_idx)
                extra_pend = tuple((raw, conj_parts[i], base_line)
                                   for i in disj_idx[1:]) + pending
                _walk(raw, conj_parts[first_i],
                      ctx.with_conjuncts(sib_texts, sib_cols), tlc_act, True,
                      base_line, seen, depth, extra_pend)
                return
        if (depth < _MAX_INLINE_DEPTH and len(toks) == 1 and
                toks[0].kind == "IDENT" and toks[0].value in operators and
                toks[0].value not in seen):
            op_def = operators[toks[0].value]
            if not op_def.params and op_def.module_name == inline_mod:
                padded = _pad_op_body(op_def)
                inner = tokenize_tla(padded, already_stripped=True)
                if _has_splittable_disjunction(padded, inner, operators,
                                               seen | {op_def.name}, 0,
                                               inline_mod):
                    _walk(padded, inner, ctx, op_def.name, nested,
                          op_def.body_start_line, seen | {op_def.name},
                          depth + 1, pending)
                    return
        if pending:
            nxt_raw, nxt_toks, nxt_base = pending[0]
            _walk(nxt_raw, nxt_toks,
                  ctx.with_conjuncts((_slice_text(raw, toks),), (toks[0].col,)),
                  tlc_act, True, nxt_base, seen, depth, pending[1:])
            return
        _emit_leaf(raw, toks, ctx, tlc_act, nested, base_line)

    root_padded = _pad_op_body(root_def)
    root_toks = tokenize_tla(root_padded, already_stripped=True)
    _walk(root_padded, root_toks, ScopedActionContext(), next_op, False,
          root_def.body_start_line, frozenset({next_op}), 0)
    return tuple(results)
