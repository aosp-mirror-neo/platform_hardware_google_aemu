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
"""Pure zero-I/O TLA+ environment parity and differential AST impact analysis."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Set as AbstractSet
from dataclasses import dataclass
from enum import Enum
from typing import Final

from core.errors import FormalGateError
from lib.formal.tlc_ast import TlaModule, TlaOperatorDef, extract_ident_refs
from lib.formal.tlc_cfg import TlcCfgSpec, extract_constant_overrides
from lib.formal.tlc_disjuncts import ActionDisjunct, decompose_next_disjuncts
from lib.formal.tlc_lexer import normalize_tla_expr, tokenize_tla
from lib.formal.tlc_module_graph import (
    collect_all_operators,
    collect_scoped_operator_closure,
    collect_transitive_assumes,
    collect_transitive_constants,
    collect_transitive_variables,
    resolve_spec_init_next,
)

__PURE_ZERO_IO__: Final[bool] = True


class QuantifierMode(str, Enum):
    """Coverage verification quantifier semantics."""

    ALL = "ALL"
    ANY = "ANY"


@dataclass(frozen=True)
class SharedEnvParityResult:
    """Deep-frozen summary of a verified shared TLA+ environment parity check."""

    variables: tuple[str, ...]
    constants: tuple[str, ...]
    checked_operators: tuple[str, ...]
    buggy_init_op: str
    fixed_init_op: str
    buggy_next_op: str
    fixed_next_op: str
    single_module_mode: bool

    def __post_init__(self) -> None:
        object.__setattr__(self, "variables", tuple(self.variables))
        object.__setattr__(self, "constants", tuple(self.constants))
        object.__setattr__(self, "checked_operators",
                           tuple(self.checked_operators))


@dataclass(frozen=True)
class DeletedDisjunctObligation:
    """Per-variable existential obligation for a deleted `BuggyNext` disjunct."""

    disjunct: ActionDisjunct
    vars_mutated: frozenset[str]
    surviving_target_disjuncts: tuple[ActionDisjunct, ...]
    target_var: str = ""
    mode: QuantifierMode = QuantifierMode.ANY

    def __post_init__(self) -> None:
        object.__setattr__(self, "vars_mutated", frozenset(self.vars_mutated))
        object.__setattr__(self, "surviving_target_disjuncts",
                           tuple(self.surviving_target_disjuncts))


@dataclass(frozen=True)
class DifferentialImpact:
    """Call-graph-projected differential AST analysis between Buggy & Fixed."""

    buggy_init_op: str
    buggy_next_op: str
    fixed_init_op: str
    fixed_next_op: str
    all_variables: tuple[str, ...]
    changed_ops: frozenset[str]
    deleted_ops: frozenset[str]
    fixed_disjuncts: tuple[ActionDisjunct, ...]
    impacted_disjuncts: tuple[ActionDisjunct, ...]
    deleted_disjuncts: tuple[ActionDisjunct, ...]
    deleted_obligations: tuple[DeletedDisjunctObligation, ...]

    def __post_init__(self) -> None:
        for attr in ("all_variables", "fixed_disjuncts", "impacted_disjuncts",
                     "deleted_disjuncts", "deleted_obligations"):
            object.__setattr__(self, attr, tuple(getattr(self, attr)))
        object.__setattr__(self, "changed_ops", frozenset(self.changed_ops))
        object.__setattr__(self, "deleted_ops", frozenset(self.deleted_ops))


def _is_same_operator_def(a: TlaOperatorDef, b: TlaOperatorDef) -> bool:
    """Compares params, function/HO header signature, and normalized body."""
    return (a.params == b.params and
            a.header_signature == b.header_signature and
            a.normalized_body == b.normalized_body)


def _is_single_module(
    buggy_root: str,
    buggy_modules: Mapping[str, TlaModule],
    fixed_root: str,
    fixed_modules: Mapping[str, TlaModule],
) -> bool:
    return (buggy_root == fixed_root and
            buggy_modules[buggy_root] == fixed_modules[fixed_root])


def _env_roots_for_cfg(cfg: TlcCfgSpec) -> tuple[str, ...]:
    roots = [
        *cfg.invariants,
        *cfg.properties,
        *cfg.constraints,
        *cfg.action_constraints,
    ]
    if cfg.symmetry is not None:
        roots.append(cfg.symmetry)
    for vals in cfg.extra_directives.values():
        roots.extend(vals)
    return tuple(dict.fromkeys(roots))


def _assume_ident_refs(assumes: tuple[str, ...]) -> frozenset[str]:
    refs: set[str] = set()
    for clause in assumes:
        refs |= extract_ident_refs(tokenize_tla(clause, already_stripped=True))
    return frozenset(refs)


def _override_refs(cfg: TlcCfgSpec) -> dict[str, tuple[str, ...]]:
    return extract_constant_overrides(cfg)


def _find_peer_op(
    mod_name: str,
    op_name: str,
    buggy_root: str,
    fixed_root: str,
    fixed_modules: Mapping[str, TlaModule],
) -> TlaOperatorDef | None:
    target_mod = fixed_root if mod_name == buggy_root else mod_name
    mod = fixed_modules.get(target_mod)
    if mod is None:
        return None
    return mod.operators.get(op_name)


def assert_shared_tla_environment_defs(
    buggy_modules: Mapping[str, TlaModule],
    buggy_cfg: TlcCfgSpec,
    fixed_modules: Mapping[str, TlaModule],
    fixed_cfg: TlcCfgSpec,
    *,
    buggy_root_module: str,
    fixed_root_module: str,
    allowed_differing_ops: AbstractSet[str] = frozenset(),
    allow_init_diff: bool = False,
) -> SharedEnvParityResult:
    """Asserts shared variables, constants, `ASSUME`s, overrides, & env defs."""
    b_vars = collect_transitive_variables(buggy_root_module, buggy_modules)
    f_vars = collect_transitive_variables(fixed_root_module, fixed_modules)
    if set(b_vars) != set(f_vars):
        raise FormalGateError(
            f"VARIABLE mismatch between {buggy_root_module} "
            f"({list(b_vars)}) and {fixed_root_module} ({list(f_vars)}).",
            remediation="Declare identical VARIABLE[S] in Buggy and Fixed.",
            details={
                "buggy_vars": list(b_vars),
                "fixed_vars": list(f_vars)
            })
    b_consts = collect_transitive_constants(buggy_root_module, buggy_modules)
    f_consts = collect_transitive_constants(fixed_root_module, fixed_modules)
    if set(b_consts) != set(f_consts):
        raise FormalGateError(
            f"CONSTANT declaration mismatch between {buggy_root_module} "
            f"({list(b_consts)}) and {fixed_root_module} ({list(f_consts)}).",
            remediation="Declare identical CONSTANT[S] in Buggy and Fixed.",
            details={
                "buggy_consts": list(b_consts),
                "fixed_consts": list(f_consts)
            })
    b_assumes = collect_transitive_assumes(buggy_root_module, buggy_modules)
    f_assumes = collect_transitive_assumes(fixed_root_module, fixed_modules)
    if set(b_assumes) != set(f_assumes):
        raise FormalGateError(
            f"ASSUME/AXIOM mismatch between {buggy_root_module} and "
            f"{fixed_root_module}.",
            remediation="Keep identical ASSUME/AXIOM clauses across both specs.",
            details={
                "buggy_assumes": list(b_assumes),
                "fixed_assumes": list(f_assumes)
            })

    b_ops = collect_all_operators(buggy_root_module, buggy_modules)
    f_ops = collect_all_operators(fixed_root_module, fixed_modules)
    b_init, b_next = resolve_spec_init_next(buggy_cfg,
                                            b_ops,
                                            source_name=buggy_root_module)
    f_init, f_next = resolve_spec_init_next(fixed_cfg,
                                            f_ops,
                                            source_name=fixed_root_module)

    if not allow_init_diff and not _is_same_operator_def(
            b_ops[b_init], f_ops[f_init]):
        raise FormalGateError(
            f"INIT operator mismatch: {buggy_root_module}!{b_init} "
            f"differs from {fixed_root_module}!{f_init}.",
            remediation="Keep identical Init definitions in differential "
            "models so Fixed cannot pass by narrowing initial states.",
            details={
                "buggy_init": b_init,
                "fixed_init": f_init
            })

    cfg_roots = set(_env_roots_for_cfg(buggy_cfg))
    missing_b = sorted(r for r in cfg_roots if r not in b_ops)
    if missing_b:
        raise FormalGateError(
            f"{buggy_root_module}: missing operator definition(s) referenced "
            f"by .cfg: {missing_b}.",
            remediation=f"Define {missing_b} in {buggy_root_module}.",
            details={"missing_operators": missing_b})
    missing_f = sorted(
        r for r in _env_roots_for_cfg(fixed_cfg) if r not in f_ops)
    if missing_f:
        raise FormalGateError(
            f"{fixed_root_module}: missing operator definition(s) referenced "
            f"by .cfg: {missing_f}.",
            remediation=f"Define {missing_f} in {fixed_root_module}.",
            details={"missing_operators": missing_f})

    overrides_b = _override_refs(buggy_cfg)
    root_set = set(cfg_roots)
    if not allow_init_diff:
        root_set.add(b_init)
    # Include ASSUME-referenced helpers and `CONSTANT Op <- Override` RHS defs
    # whose matching operators exist in scope.
    for ref in _assume_ident_refs(b_assumes):
        if ref in b_ops:
            root_set.add(ref)
    for rhs_idents in overrides_b.values():
        for ident in rhs_idents:
            if ident in b_ops:
                root_set.add(ident)

    scoped_b = collect_scoped_operator_closure(root_set,
                                               buggy_root_module,
                                               buggy_modules,
                                               extra_edges=overrides_b)
    skip_names = set(allowed_differing_ops) | {b_next, f_next}
    checked: list[str] = []
    for (mod_name, op_name), b_def in sorted(scoped_b.items()):
        # Renamed `b_init != f_init` was already checked directly above, while
        # its transitive helper callees remain in `scoped_b` for parity check.
        if (b_init != f_init and not allow_init_diff and
                mod_name == buggy_root_module and op_name == b_init):
            continue
        if op_name in skip_names:
            continue
        f_def = _find_peer_op(mod_name, op_name, buggy_root_module,
                              fixed_root_module, fixed_modules)
        if f_def is None:
            raise FormalGateError(
                f"Shared environment operator {mod_name}!{op_name} present in "
                f"{buggy_root_module} is missing from {fixed_root_module}.",
                remediation="Keep all shared invariants, properties, overrides, "
                "and LOCAL/extended helper definitions identical.",
                details={
                    "module": mod_name,
                    "operator": op_name
                })
        if not _is_same_operator_def(b_def, f_def):
            raise FormalGateError(
                f"Shared environment operator {mod_name}!{op_name} differs "
                f"between {buggy_root_module} and {fixed_root_module}.",
                remediation="Restrict modifications to the transition Next "
                "operator and its private helpers; do not alter shared "
                "invariants, properties, ASSUMEs, or LOCAL helpers.",
                details={
                    "module": mod_name,
                    "operator": op_name
                })
        checked.append(op_name if mod_name ==
                       buggy_root_module else f"{mod_name}!{op_name}")

    return SharedEnvParityResult(
        variables=f_vars,
        constants=f_consts,
        checked_operators=tuple(checked),
        buggy_init_op=b_init,
        fixed_init_op=f_init,
        buggy_next_op=b_next,
        fixed_next_op=f_next,
        single_module_mode=_is_single_module(buggy_root_module, buggy_modules,
                                             fixed_root_module, fixed_modules),
    )


def _disjunct_signature(disjunct: ActionDisjunct) -> str:
    """Canonical AST signature for comparing `Buggy` vs `Fixed` disjuncts."""
    lets = "|".join(normalize_tla_expr(lt) for lt in disjunct.context.lets)
    exs = "|".join(f"{normalize_tla_expr(e.pattern)}\\in"
                   f"{normalize_tla_expr(e.domain_expr)}"
                   for e in disjunct.context.existentials)
    conjs = "|".join(
        sorted(
            normalize_tla_expr(c)
            for c in disjunct.context.enclosing_conjuncts))
    return f"L[{lets}]E[{exs}]C[{conjs}]B[{disjunct.normalized_body}]"


def analyze_differential_impact(
    buggy_modules: Mapping[str, TlaModule],
    buggy_cfg: TlcCfgSpec,
    fixed_modules: Mapping[str, TlaModule],
    fixed_cfg: TlcCfgSpec,
    *,
    buggy_root_module: str,
    fixed_root_module: str,
) -> DifferentialImpact:
    """Computes differential operators, upward impacted disjuncts, & deletions."""
    b_ops = collect_all_operators(buggy_root_module, buggy_modules)
    f_ops = collect_all_operators(fixed_root_module, fixed_modules)
    all_vars = collect_transitive_variables(fixed_root_module, fixed_modules)
    b_vars = frozenset(
        collect_transitive_variables(buggy_root_module, buggy_modules))
    f_vars = frozenset(all_vars)
    b_init, b_next = resolve_spec_init_next(buggy_cfg,
                                            b_ops,
                                            source_name=buggy_root_module)
    f_init, f_next = resolve_spec_init_next(fixed_cfg,
                                            f_ops,
                                            source_name=fixed_root_module)

    b_over = _override_refs(buggy_cfg)
    f_over = _override_refs(fixed_cfg)
    b_scoped = collect_scoped_operator_closure({b_next},
                                               buggy_root_module,
                                               buggy_modules,
                                               extra_edges=b_over)
    f_scoped = collect_scoped_operator_closure({f_next},
                                               fixed_root_module,
                                               fixed_modules,
                                               extra_edges=f_over)
    same_mod = _is_single_module(buggy_root_module, buggy_modules,
                                 fixed_root_module, fixed_modules)

    changed_keys: set[tuple[str, str]] = set()
    for (f_mod, name), f_def in f_scoped.items():
        if f_mod == fixed_root_module and name == f_next:
            continue
        b_mod = buggy_root_module if f_mod == fixed_root_module else f_mod
        peer_mod = buggy_modules.get(b_mod)
        b_def = peer_mod.operators.get(name) if peer_mod is not None else None
        if (b_def is None or not _is_same_operator_def(b_def, f_def) or
            (same_mod and b_next != f_next and (b_mod, name) not in b_scoped)):
            changed_keys.add((f_mod, name))

    deleted_ops: set[str] = set()
    for (b_mod, name) in b_scoped:
        if b_mod == buggy_root_module and name == b_next:
            continue
        f_mod = fixed_root_module if b_mod == buggy_root_module else b_mod
        peer_mod = fixed_modules.get(f_mod)
        in_f = peer_mod is not None and name in peer_mod.operators
        if not in_f or (same_mod and b_next != f_next and
                        (f_mod, name) not in f_scoped):
            deleted_ops.add(name)

    def _has_ext_local(root_mod_name: str, next_name: str,
                       ops: Mapping[str, TlaOperatorDef],
                       mods: Mapping[str, TlaModule]) -> bool:
        nd = ops.get(next_name)
        if nd is None or nd.module_name == root_mod_name:
            return False
        def_mod = mods.get(nd.module_name)
        if def_mod is None:
            return False
        local_names = {k for k, v in def_mod.operators.items() if v.is_local}
        return bool(set(nd.referenced_ops) & local_names)

    buggy_disjuncts = decompose_next_disjuncts(
        b_next, b_ops, b_vars,
        root_module=buggy_root_module,
        has_non_root_local_refs=_has_ext_local(
            buggy_root_module, b_next, b_ops, buggy_modules))
    fixed_disjuncts = decompose_next_disjuncts(
        f_next, f_ops, f_vars,
        root_module=fixed_root_module,
        has_non_root_local_refs=_has_ext_local(
            fixed_root_module, f_next, f_ops, fixed_modules))
    buggy_sigs = Counter(_disjunct_signature(d) for d in buggy_disjuncts)
    fixed_sigs = Counter(_disjunct_signature(d) for d in fixed_disjuncts)

    # Track net-new unmatched fixed disjunct calls per name so deleting `Act(2)`
    # when `Act(1)` survives still emits a DeletedDisjunctObligation!
    rem_buggy_sigs = Counter(fixed_sigs)
    unmatched_fixed_by_name: Counter[str] = Counter()
    for fd in fixed_disjuncts:
        sig = _disjunct_signature(fd)
        if buggy_sigs[sig] > 0:
            buggy_sigs[sig] -= 1
        elif fd.name is not None:
            unmatched_fixed_by_name[fd.name] += 1

    buggy_sig_set = {_disjunct_signature(d) for d in buggy_disjuncts}
    impacted: list[ActionDisjunct] = []
    for fd in fixed_disjuncts:
        sig = _disjunct_signature(fd)
        fd_scoped = collect_scoped_operator_closure(fd.referenced_ops,
                                                    fixed_root_module,
                                                    fixed_modules,
                                                    extra_edges=f_over)
        if sig not in buggy_sig_set or bool(set(fd_scoped) & changed_keys):
            impacted.append(fd)

    deleted_disjuncts: list[ActionDisjunct] = []
    obligations: list[DeletedDisjunctObligation] = []
    for bd in buggy_disjuncts:
        sig = _disjunct_signature(bd)
        if rem_buggy_sigs[sig] > 0:
            rem_buggy_sigs[sig] -= 1
            continue
        if bd.name is not None and unmatched_fixed_by_name[bd.name] > 0:
            unmatched_fixed_by_name[bd.name] -= 1
            continue
        deleted_disjuncts.append(bd)
        mutated = bd.mutated_vars & f_vars
        for var in sorted(mutated):
            surviving = tuple(
                fd for fd in fixed_disjuncts if var in fd.mutated_vars)
            obligations.append(
                DeletedDisjunctObligation(
                    disjunct=bd,
                    vars_mutated=frozenset({var}),
                    surviving_target_disjuncts=surviving,
                    target_var=var,
                    mode=QuantifierMode.ANY,
                ))

    return DifferentialImpact(
        buggy_init_op=b_init,
        buggy_next_op=b_next,
        fixed_init_op=f_init,
        fixed_next_op=f_next,
        all_variables=all_vars,
        changed_ops=frozenset(name for _, name in changed_keys),
        deleted_ops=frozenset(deleted_ops),
        fixed_disjuncts=fixed_disjuncts,
        impacted_disjuncts=tuple(impacted),
        deleted_disjuncts=tuple(deleted_disjuncts),
        deleted_obligations=tuple(obligations),
    )
