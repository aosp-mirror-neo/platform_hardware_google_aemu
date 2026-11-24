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
"""Pure zero-I/O `EXTENDS`/`INSTANCE` graph, scope lookup, and `SPECIFICATION` resolver."""

from __future__ import annotations

from collections.abc import Mapping, Sequence, Set as AbstractSet
from types import MappingProxyType
from typing import Final

from core.errors import FormalGateError
from lib.formal.tlc_ast import TlaModule, TlaOperatorDef, extract_ident_refs
from lib.formal.tlc_cfg import TlcCfgSpec
from lib.formal.tlc_lexer import TlaToken, tokenize_tla

__PURE_ZERO_IO__: Final[bool] = True

_TEMPORAL_OP_TOKENS: Final[frozenset[str]] = frozenset({"[]", "<>", "~>"})


def _walk_module_order(
    root_module: str,
    modules: Mapping[str, TlaModule],
) -> tuple[TlaModule, ...]:
    """Returns `EXTENDS`-reachable `TlaModule`s in dependency-first order."""
    if root_module not in modules:
        raise FormalGateError(
            f"Root TLA+ module {root_module!r} not found in loaded modules.",
            remediation="Ensure the root `.tla` file defines this MODULE name.",
            details={
                "module": root_module,
                "loaded": sorted(modules)
            })
    visited: set[str] = set()
    ordered: list[TlaModule] = []

    def _visit(mod_name: str) -> None:
        if mod_name in visited:
            return
        visited.add(mod_name)
        mod = modules[mod_name]
        for ext in mod.extends:
            if ext in modules:
                _visit(ext)
        ordered.append(mod)

    _visit(root_module)
    return tuple(ordered)


def collect_transitive_variables(
    root_module: str,
    modules: Mapping[str, TlaModule],
) -> tuple[str, ...]:
    """Collects `VARIABLE[S]` declared across `root_module` & `EXTENDS`."""
    found = tuple(
        dict.fromkeys(v for mod in _walk_module_order(root_module, modules)
                      for v in mod.variables))
    if not found:
        raise FormalGateError(
            f"No VARIABLE/VARIABLES declared in module {root_module!r} or "
            "its local EXTENDS modules.",
            remediation="Declare at least one state VARIABLE; empty state "
            "tuples cannot synthesize _TlcOracleAllVars.",
            details={"module": root_module})
    return found


def collect_transitive_constants(
    root_module: str,
    modules: Mapping[str, TlaModule],
) -> tuple[str, ...]:
    """Collects `CONSTANT[S]` declared across `root_module` & `EXTENDS`."""
    return tuple(
        dict.fromkeys(c for mod in _walk_module_order(root_module, modules)
                      for c in mod.constants))


def collect_transitive_assumes(
    root_module: str,
    modules: Mapping[str, TlaModule],
) -> tuple[str, ...]:
    """Collects normalized `ASSUME`/`AXIOM` clauses across loaded modules."""
    found: list[str] = []
    for mod in _walk_module_order(root_module, modules):
        found.extend(mod.assumes)
    return tuple(found)


def collect_all_operators(
    root_module: str,
    modules: Mapping[str, TlaModule],
) -> Mapping[str, TlaOperatorDef]:
    """Merges visible operators across `root_module` and local `EXTENDS`."""
    merged: dict[str, TlaOperatorDef] = {}
    for mod in _walk_module_order(root_module, modules):
        is_root = mod.name == root_module
        for name, op_def in mod.operators.items():
            if not is_root and op_def.is_local:
                continue
            merged[name] = op_def
    return MappingProxyType(merged)


def resolve_operator_in_scope(
    name: str,
    owner_module: str,
    modules: Mapping[str, TlaModule],
) -> TlaOperatorDef | None:
    """Resolves `name` visible inside `owner_module`, honoring `LOCAL` defs."""
    mod = modules.get(owner_module)
    if mod is None:
        return None
    if name in mod.operators:
        return mod.operators[name]
    seen: set[str] = {owner_module}
    # Check `EXTENDS` first, then standalone/imported `INSTANCE` dependencies.
    stack = [
        dep for dep in reversed((*mod.extends, *mod.instances))
        if dep in modules
    ]
    while stack:
        cur_name = stack.pop()
        if cur_name in seen:
            continue
        seen.add(cur_name)
        cur_mod = modules[cur_name]
        op_def = cur_mod.operators.get(name)
        if op_def is not None and not op_def.is_local:
            return op_def
        for dep in reversed((*cur_mod.extends, *cur_mod.instances)):
            if dep in modules and dep not in seen:
                stack.append(dep)
    return None


def _qualified_instance_refs(
    op_def: TlaOperatorDef,
    mod_name: str,
    modules: Mapping[str, TlaModule],
) -> list[tuple[str, str]]:
    """Extracts `(TargetModule, Op)` pairs for `Alias!Op` `INSTANCE` calls."""
    toks = tokenize_tla(op_def.body, already_stripped=True)
    hits: list[tuple[str, str]] = []
    for i in range(1, len(toks) - 1):
        if (toks[i].value != "!" or toks[i - 1].kind != "IDENT" or
                toks[i + 1].kind != "IDENT"):
            continue
        alias_def = resolve_operator_in_scope(toks[i - 1].value, mod_name,
                                              modules)
        if alias_def is None:
            continue
        a_toks = tokenize_tla(alias_def.body, already_stripped=True)
        if (len(a_toks) >= 2 and a_toks[0].value == "INSTANCE" and
                a_toks[1].kind == "IDENT" and a_toks[1].value in modules):
            target_mod = a_toks[1].value
            target_op = toks[i + 1].value
            peer = resolve_operator_in_scope(target_op, target_mod, modules)
            if peer is not None and not (peer.module_name == target_mod and
                                         peer.is_local):
                hits.append((peer.module_name, peer.name))
    return hits


def collect_scoped_operator_closure(
    roots: AbstractSet[str],
    root_module: str,
    modules: Mapping[str, TlaModule],
    *,
    extra_edges: Mapping[str, tuple[str, ...]] = MappingProxyType({}),
) -> Mapping[tuple[str, str], TlaOperatorDef]:
    """Walks transitive operator refs retaining module-local `LOCAL` defs."""
    found: dict[tuple[str, str], TlaOperatorDef] = {}
    stack: list[tuple[str, str]] = []
    for name in sorted(roots):
        op_def = resolve_operator_in_scope(name, root_module, modules)
        if op_def is not None:
            stack.append((op_def.module_name, op_def.name))
    while stack:
        key = stack.pop()
        if key in found:
            continue
        mod_name, op_name = key
        op_def = modules[mod_name].operators[op_name]
        found[key] = op_def
        for inst_key in _qualified_instance_refs(op_def, mod_name, modules):
            if inst_key not in found:
                stack.append(inst_key)
        refs = set(op_def.referenced_ops)
        for target in op_def.referenced_ops:
            if target in extra_edges:
                refs.update(extra_edges[target])
        for ref in sorted(refs):
            tgt = resolve_operator_in_scope(ref, mod_name, modules)
            if tgt is None and ref in extra_edges.get(op_name, ()):
                tgt = resolve_operator_in_scope(ref, root_module, modules)
            if tgt is not None:
                tgt_key = (tgt.module_name, tgt.name)
                if tgt_key not in found:
                    stack.append(tgt_key)
    return MappingProxyType(found)


def expand_primed_vars(
    raw_primed: AbstractSet[str],
    operators: Mapping[str, TlaOperatorDef],
    declared_vars: AbstractSet[str],
) -> frozenset[str]:
    """Maps raw primed symbols (expanding zero-arity aliases like `vars'`)."""
    out: set[str] = set()
    seen_ops: set[str] = set()
    stack = list(raw_primed)
    while stack:
        sym = stack.pop()
        if sym in declared_vars:
            out.add(sym)
            continue
        if sym in seen_ops:
            continue
        op_def = operators.get(sym)
        if op_def is not None and not op_def.params:
            seen_ops.add(sym)
            toks = tokenize_tla(op_def.body, already_stripped=True)
            stack.extend(extract_ident_refs(toks))
    return frozenset(out)


def _contains_temporal_syntax(body: str) -> bool:
    """Returns True if `body` uses temporal/fairness operators (`[]`, `<>`, `WF_`)."""
    for tok in tokenize_tla(body, already_stripped=True):
        if tok.value in _TEMPORAL_OP_TOKENS:
            return True
        if tok.kind == "IDENT" and tok.value.startswith(("WF_", "SF_")):
            return True
    return False


def _strip_parens(toks: Sequence[TlaToken]) -> tuple[TlaToken, ...]:
    cur = tuple(toks)
    while len(cur) >= 2 and cur[0].value == "(" and cur[-1].value == ")":
        depth, wraps = 0, True
        for i, tok in enumerate(cur):
            if tok.value == "(":
                depth += 1
            elif tok.value == ")":
                depth -= 1
                if depth == 0 and i < len(cur) - 1:
                    wraps = False
                    break
        if not wraps or depth != 0:
            break
        cur = cur[1:-1]
    return cur


def _split_spec_conjuncts(
    toks: Sequence[TlaToken],
) -> tuple[tuple[TlaToken, ...], ...]:
    """Splits a SPECIFICATION body into flattened top-level `/\\` conjuncts."""
    cur = _strip_parens(toks)
    if not cur:
        return ()
    parts: list[tuple[TlaToken, ...]] = []
    start, paren, brk, brace, tup = 0, 0, 0, 0, 0
    quant = False
    idx = 0
    if cur[0].value == "/\\":
        start = 1
        idx = 1
    while idx < len(cur):
        v = cur[idx].value
        if v == "(":
            paren += 1
        elif v == ")":
            paren = max(0, paren - 1)
        elif v == "[":
            brk += 1
        elif v == "]":
            brk = max(0, brk - 1)
        elif v == "{":
            brace += 1
        elif v == "}":
            brace = max(0, brace - 1)
        elif v == "<<":
            tup += 1
        elif v == ">>":
            tup = max(0, tup - 1)
        elif paren == brk == brace == tup == 0:
            if v in ("\\A", "FORALL", "\\E", "EXISTS"):
                quant = True
            elif v == "/\\" and not quant:
                seg = cur[start:idx]
                if seg:
                    parts.extend(_split_spec_conjuncts(seg))
                start = idx + 1
        idx += 1
    if cur[start:]:
        tail = cur[start:]
        stripped = _strip_parens(tail)
        if len(parts) == 0 and stripped == cur:
            return (cur,)
        parts.extend(_split_spec_conjuncts(tail) if stripped != tail else (tail,))
    return tuple(parts)


def _is_fairness_conjunct(conj: tuple[TlaToken, ...]) -> bool:
    """Returns True for `WF_vars(Act)`, `SF_vars(Act)`, or `\\A p \\in S : WF_...`."""
    c = _strip_parens(conj)
    if not c:
        return False
    if c[0].kind == "IDENT" and c[0].value.startswith(("WF_", "SF_")):
        return True
    if c[0].value in ("\\A", "FORALL"):
        depth = 0
        for idx, tok in enumerate(c):
            if tok.value in ("(", "[", "{", "<<"):
                depth += 1
            elif tok.value in (")", "]", "}", ">>"):
                depth = max(0, depth - 1)
            elif tok.value == ":" and depth == 0:
                return _is_fairness_conjunct(c[idx + 1:])
    return False


def _match_box_action(
    conj: tuple[TlaToken, ...],
    operators: Mapping[str, TlaOperatorDef],
) -> str | None:
    """Matches exact `[][Next]_vars` (rejects inline `[][Next /\\ guard]_vars`)."""
    c = _strip_parens(conj)
    if len(c) < 5 or c[0].value != "[]" or c[1].value != "[":
        return None
    depth, j = 1, 2
    while j < len(c) and depth > 0:
        if c[j].value == "[":
            depth += 1
        elif c[j].value == "]":
            depth -= 1
            if depth == 0:
                break
        j += 1
    if depth != 0 or j + 1 >= len(c):
        return None
    inner = _strip_parens(c[2:j])
    sub = c[j + 1:]
    if not (sub[0].value.startswith("_") or sub[0].value == "_"):
        return None
    if len(inner) == 1 and inner[0].kind == "IDENT" and inner[0].value in operators:
        return inner[0].value
    return None


def _scan_spec_tokens(
    tokens: tuple[TlaToken, ...],
    operators: Mapping[str, TlaOperatorDef],
    source_name: str,
    seen: frozenset[str],
) -> tuple[list[str], list[str]]:
    inits: list[str] = []
    nexts: list[str] = []
    for raw_conj in _split_spec_conjuncts(tokens):
        conj = _strip_parens(raw_conj)
        if not conj:
            continue
        if conj[0].value == "[]" and len(conj) >= 2 and conj[1].value == "[":
            act = _match_box_action(conj, operators)
            if act is None:
                snippet = " ".join(t.value for t in conj)[:120]
                raise FormalGateError(
                    f"{source_name}: unsupported action expression inside "
                    f"SPECIFICATION ({snippet!r}).",
                    remediation="Define `Next` as a named operator and use "
                    "`[][Next]_vars` without inline constraints.",
                    details={"conjunct": snippet})
            nexts.append(act)
            continue
        if _is_fairness_conjunct(conj):
            continue
        if len(conj) == 1 and conj[0].kind == "IDENT" and conj[0].value in operators:
            name = conj[0].value
            op_def = operators[name]
            if (name not in seen and not op_def.params and
                    _contains_temporal_syntax(op_def.body)):
                sub_toks = tokenize_tla(op_def.body, source_name=source_name)
                s_i, s_n = _scan_spec_tokens(
                    sub_toks, operators, source_name, seen | {name})
                inits.extend(s_i)
                nexts.extend(s_n)
                continue
            if not _contains_temporal_syntax(op_def.body):
                inits.append(name)
                continue
        snippet = " ".join(t.value for t in conj)[:120]
        raise FormalGateError(
            f"{source_name}: unable to resolve Init/Next; unsupported inline "
            f"conjunct in SPECIFICATION ({snippet!r}).",
            remediation="Define SPECIFICATION as `Init /\\ [][Next]_vars` "
            "(plus optional WF_/SF_ fairness conjuncts) using named operators.",
            details={"conjunct": snippet})
    return inits, nexts


def resolve_spec_init_next(
    cfg: TlcCfgSpec,
    operators: Mapping[str, TlaOperatorDef],
    *,
    source_name: str = "<spec>",
) -> tuple[str, str]:
    """Resolves `(init_op, next_op)` from `INIT`/`NEXT` or `SPECIFICATION`."""
    if cfg.init_op is not None and cfg.next_op is not None:
        for role, name in (("INIT", cfg.init_op), ("NEXT", cfg.next_op)):
            if name not in operators:
                raise FormalGateError(
                    f"{source_name}: {role} operator {name!r} is not defined.",
                    remediation=f"Define operator {name!r} in {source_name}.",
                    details={
                        "role": role,
                        "operator": name
                    })
        return cfg.init_op, cfg.next_op
    if cfg.specification is None:
        raise FormalGateError(
            f"{source_name}: missing SPECIFICATION or INIT/NEXT binding.",
            remediation="Specify `SPECIFICATION Spec` or both `INIT`/`NEXT`.",
            details={"source": source_name})
    spec_def = operators.get(cfg.specification)
    if spec_def is None:
        raise FormalGateError(
            f"{source_name}: SPECIFICATION operator {cfg.specification!r} "
            "is not defined.",
            remediation=
            f"Define `{cfg.specification} == Init /\\ [][Next]_vars`.",
            details={"specification": cfg.specification})
    tokens = tokenize_tla(spec_def.body, source_name=source_name)
    inits, nexts = _scan_spec_tokens(tokens, operators, source_name,
                                     frozenset({cfg.specification}))
    uniq_inits = tuple(dict.fromkeys(inits))
    uniq_nexts = tuple(dict.fromkeys(nexts))
    if len(uniq_inits) > 1 or len(uniq_nexts) > 1:
        raise FormalGateError(
            f"{source_name}: ambiguous SPECIFICATION {cfg.specification!r} "
            f"(init_candidates={list(uniq_inits)}, "
            f"next_candidates={list(uniq_nexts)}).",
            remediation="Specify a single `Init` and `[][Next]_vars` action "
            "inside the SPECIFICATION formula.",
            details={
                "specification": cfg.specification,
                "init_candidates": list(uniq_inits),
                "next_candidates": list(uniq_nexts),
            })
    if not uniq_inits or not uniq_nexts:
        raise FormalGateError(
            f"{source_name}: unable to resolve Init/Next from "
            f"SPECIFICATION {cfg.specification!r} == {spec_def.body!r}.",
            remediation="Define SPECIFICATION as `Init /\\ [][Next]_vars` "
            "(optionally with fairness conjuncts) using named operators.",
            details={"specification": cfg.specification})
    return uniq_inits[0], uniq_nexts[0]
