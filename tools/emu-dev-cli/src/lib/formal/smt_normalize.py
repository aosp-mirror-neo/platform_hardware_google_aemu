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
"""Pure zero-I/O alpha-normalization facade (re-exports alias inliner)."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Final

from lib.formal.smt_binders import (
    QUANTIFIER_HEADS,
    TERM_ANNOTATION_KEYWORDS,
    extract_match_pattern_vars,
    iter_let_bindings,
    iter_match_cases,
    iter_quant_vars,
    require_binder_arity,
)
from lib.formal.smt_inline import inline_trivial_aliases
from lib.formal.smt_sexpr import (
    SmtAtom,
    SmtExpr,
    format_smt_symbol,
    render_sexpr,
    strip_named_annotations,
    symbol_name,
)

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)

__all__ = (
    "alpha_normalize_expr",
    "inline_trivial_aliases",
)


def _render_attr_norm(
    items: tuple[SmtExpr, ...],
    norm_fn: Callable[[SmtExpr], str],
) -> str:
    parts: list[str] = []
    i = 2
    while i < len(items):
        tok = items[i]
        if (isinstance(tok, SmtAtom) and tok.kind == "keyword" and
                tok.value in TERM_ANNOTATION_KEYWORDS and i + 1 < len(items)):
            parts.append(tok.value)
            parts.append(norm_fn(items[i + 1]))
            i += 2
            continue
        parts.append(render_sexpr(tok))
        i += 1
    return " ".join(parts)


def alpha_normalize_expr(
    expr: SmtExpr,
    *,
    param_order: Sequence[str] = (),
    nullary_ctors: frozenset[str] = frozenset(),
    ctor_arities: Mapping[str, int] | None = None,
    label: str = "<smt>",
) -> str:
    """Computes canonical positional alpha-normalized rendering of `expr`.

    Bound variables are encoded inside `[pN]`/`[lN]`/`[qN]`/`[mN]`, which are
    strictly disjoint from every symbol string produced by `format_smt_symbol`
    (since `[` and `]` force `|...|` quoting around free SMT-LIB2 symbols).
    """
    arities = ctor_arities or {}
    env_init: dict[str, str] = {
        name: f"[p{idx}]" for idx, name in enumerate(param_order)
    }
    counter = [0]

    def _fresh(prefix: str) -> str:
        val = f"[{prefix}{counter[0]}]"
        counter[0] += 1
        return val

    def _norm(node: SmtExpr, env: Mapping[str, str]) -> str:
        if isinstance(node, SmtAtom):
            if node.kind == "symbol":
                if node.value in env:
                    return env[node.value]
                return format_smt_symbol(node.value)
            if node.kind == "string":
                return render_sexpr(node)
            return node.value
        items = node.items
        if not items:
            return "()"
        head = symbol_name(items[0])
        if head == "_":
            return render_sexpr(node)
        if head == "!" and len(items) >= 2:
            tail = _render_attr_norm(items, lambda e: _norm(e, env))
            inner = _norm(items[1], env)
            return f"(! {inner} {tail})" if tail else f"(! {inner})"
        if head == "as" and len(items) == 3:
            return f"(as {_norm(items[1], env)} {render_sexpr(items[2])})"
        if head == "let":
            require_binder_arity(node, "let", label, None)
            pairs = iter_let_bindings(items[1], label, None)
            val_strs = [_norm(e, env) for _, e in pairs]
            sub_env = dict(env)
            binds: list[str] = []
            for (v, _), v_str in zip(pairs, val_strs):
                tag = _fresh("l")
                sub_env[v] = tag
                binds.append(f"({tag} {v_str})")
            return f"(let ({' '.join(binds)}) {_norm(items[2], sub_env)})"
        if head in QUANTIFIER_HEADS:
            require_binder_arity(node, head, label, None)
            qvars = iter_quant_vars(items[1], label, None, head)
            sub_env = dict(env)
            binds = []
            for v, sort_e in qvars:
                tag = _fresh("q")
                sub_env[v] = tag
                binds.append(f"({tag} {render_sexpr(sort_e)})")
            return f"({head} ({' '.join(binds)}) {_norm(items[2], sub_env)})"
        if head == "match":
            require_binder_arity(node, "match", label, None)
            scr = _norm(items[1], env)
            arms: list[str] = []
            for pat, arm_body in iter_match_cases(items[2], label, None):
                extract_match_pattern_vars(pat,
                                           nullary_ctors,
                                           arities,
                                           label=label)
                sub_env = dict(env)
                if isinstance(pat, SmtAtom):
                    psym = symbol_name(pat)
                    if (psym is not None and psym != "_" and
                            psym not in nullary_ctors):
                        tag = _fresh("m")
                        sub_env[psym] = tag
                        p_str = tag
                    else:
                        p_str = render_sexpr(pat)
                else:
                    ctor = symbol_name(pat.items[0]) or ""
                    pvars: list[str] = [format_smt_symbol(ctor)]
                    for arg in pat.items[1:]:
                        asym = symbol_name(arg) or ""
                        if asym == "_":
                            pvars.append("_")
                        else:
                            tag = _fresh("m")
                            sub_env[asym] = tag
                            pvars.append(tag)
                    p_str = f"({' '.join(pvars)})"
                arms.append(f"({p_str} {_norm(arm_body, sub_env)})")
            return f"(match {scr} ({' '.join(arms)}))"
        return "(" + " ".join(_norm(it, env) for it in items) + ")"

    return _norm(strip_named_annotations(expr), env_init)
