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
"""Pure zero-I/O TLC companion `.tla`/`.cfg` builder and coverage gate logic."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence, Set as AbstractSet
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final

from core.errors import FormalGateError
from lib.formal.tlc_ast import TlaModule
from lib.formal.tlc_cfg import TlcCfgSpec
from lib.formal.tlc_cfg_policy import render_companion_cfg
from lib.formal.tlc_scope import ActionDisjunct, LetFrame, ScopeFrame
from lib.formal.tlc_output import (
    TlcActionCoverage,
    lookup_action_coverage,
    lookup_disjunct_coverage,
)
from lib.formal.tlc_spec_analysis import (
    DeletedDisjunctObligation,
    DifferentialImpact,
    QuantifierMode,
)
from lib.formal.tlc_types import TlcCoverageCheckResult

__PURE_ZERO_IO__: Final[bool] = True


@dataclass(frozen=True)
class CompanionSpecBundle:
    """Generated zero-added-variable Phase-2 companion `.tla`/`.cfg` bundle."""

    module_name: str
    tla_text: str
    cfg_text: str
    all_vars_op: str
    companion_next_op: str
    progress_ops: Mapping[str, str]
    disjunct_to_progress: Mapping[str, str]
    var_progress_ops: Mapping[tuple[str, str], str] = MappingProxyType({})

    def __post_init__(self) -> None:
        object.__setattr__(self, "progress_ops",
                           MappingProxyType(dict(self.progress_ops)))
        object.__setattr__(self, "disjunct_to_progress",
                           MappingProxyType(dict(self.disjunct_to_progress)))
        object.__setattr__(self, "var_progress_ops",
                           MappingProxyType(dict(self.var_progress_ops)))


@dataclass(frozen=True)
class Phase1CoveragePlan:
    """Deep-frozen triage of fast-passed vs Phase-2 companion disjuncts."""

    fast_passed_ids: tuple[str, ...]
    need_all: tuple[ActionDisjunct, ...]
    deleted_checks: tuple[str, ...]
    need_any_groups: tuple[DeletedDisjunctObligation, ...]
    companion_targets: tuple[ActionDisjunct, ...]
    companion_var_targets: tuple[tuple[ActionDisjunct, str], ...] = ()

    def __post_init__(self) -> None:
        for attr in ("fast_passed_ids", "need_all", "deleted_checks",
                     "need_any_groups", "companion_targets",
                     "companion_var_targets"):
            object.__setattr__(self, attr, tuple(getattr(self, attr)))


def _fresh_op_name(base: str, existing: AbstractSet[str]) -> str:
    if base not in existing:
        return base
    suffix = 1
    while f"{base}_{suffix}" in existing:
        suffix += 1
    return f"{base}_{suffix}"


def synthesize_all_vars_operator(
    variables: Sequence[str],
    *,
    op_name: str = "_TlcOracleAllVars",
) -> str:
    """Synthesizes `<op_name> == <<v_1, ..., v_n>>` from parsed variables."""
    ordered = tuple(dict.fromkeys(str(v).strip() for v in variables if v))
    if not ordered:
        raise FormalGateError(
            "Cannot synthesize _TlcOracleAllVars from empty variable list.",
            remediation="Declare at least one VARIABLE in the TLA+ module.",
            details={"op_name": op_name})
    return f"{op_name} == <<{', '.join(ordered)}>>"


def _embed_paren(expr: str, start_col: int) -> str:
    """Embeds `expr` inside `(...)`, preserving 2D alignment on multi-line text."""
    if "\n" not in expr:
        return f"({expr})"
    pad = " " * max(0, start_col - 1)
    return f"(\n{pad}{expr}\n)"


def _format_let_defs(frame: LetFrame) -> str:
    """Preserves SANY 2D column alignment for multi-line `LET` definitions."""
    if "\n" not in frame.defs:
        return frame.defs
    pad = " " * max(0, frame.start_col - 1)
    return f"\n{pad}{frame.defs}\n"


def _wrap_let_frames(frames: Sequence[ScopeFrame], inner: str) -> str:
    """Wraps only `LetFrame` entries around `_Progress_i`'s body."""
    expr = inner
    for frame in reversed(frames):
        if isinstance(frame, LetFrame):
            expr = f"LET {_format_let_defs(frame)} IN ({expr})"
    return expr


def _wrap_ordered_frames(frames: Sequence[ScopeFrame], call_expr: str) -> str:
    """Wraps `LET` and `\\E` frames in exact lexical outer-to-inner order.

    Keeping each inner `LET` nested inside its enclosing `\\E` binder ensures
    `LET` definitions that reference a bound quantifier variable stay in scope
    for `_CompanionNext`.
    """
    expr = call_expr
    for frame in reversed(frames):
        if isinstance(frame, LetFrame):
            expr = f"LET {_format_let_defs(frame)} IN ({expr})"
        else:
            expr = f"\\E {frame.pattern} \\in {frame.domain_expr} : ({expr})"
    return expr


def _emit_progress_pair(
    prog_name: str,
    disj: ActionDisjunct,
    progress_guard: str,
) -> tuple[str, str]:
    """Builds `(operator_def, companion_branch)` for one `_Progress_i` probe."""
    params = disj.context.all_params()
    conj_parts = [
        _embed_paren(c, col)
        for c, col in zip(disj.context.enclosing_conjuncts,
                          disj.context.enclosing_conjunct_cols)
    ]
    conj_parts.append(_embed_paren(disj.body, disj.body_start_col))
    conj_parts.append(progress_guard)
    core = " /\\ ".join(conj_parts)
    # Double `LET` wrapping rationale: `_Progress_i` is emitted at module top
    # level, so local `LET` helpers referenced inside `body`/conjuncts must be
    # bound inside `_Progress_i`'s body while outer `LET` definitions governing
    # `\E` quantifier domains must also wrap the call inside `_CompanionNext`.
    rhs = _wrap_let_frames(disj.context.frames, core)
    if params:
        sig = ", ".join(params)
        decl = f"{prog_name}({sig}) == {rhs}"
        call_expr = f"{prog_name}({sig})"
    else:
        decl = f"{prog_name} == {rhs}"
        call_expr = prog_name
    branch = f"({_wrap_ordered_frames(disj.context.frames, call_expr)})"
    return decl, branch


def build_companion_spec(
        fixed_source: str,
        fixed_module: TlaModule,
        fixed_cfg: TlcCfgSpec,
        *,
        init_op: str,
        next_op: str,
        target_disjuncts: Sequence[ActionDisjunct] = (),
        var_progress_targets: Sequence[tuple[ActionDisjunct, str]] = (),
        variables: Sequence[str] = (),
        existing_op_names: AbstractSet[str] = frozenset(),
) -> CompanionSpecBundle:
    """Builds the zero-added-variable Phase-2 companion `.tla` and `.cfg`."""
    if not target_disjuncts and not var_progress_targets:
        raise FormalGateError(
            "build_companion_spec requires at least one target disjunct.",
            remediation="Provide impacted or deleted-var progress targets.",
            details={"module": fixed_module.name})
    used = (set(existing_op_names) | set(fixed_module.operators.keys()) |
            set(variables) | set(fixed_module.variables) |
            set(fixed_module.constants) | set(fixed_cfg.constants.keys()))
    for disj in target_disjuncts:
        used.update(disj.context.all_params())
    for disj, target_var in var_progress_targets:
        used.update(disj.context.all_params())
        used.add(target_var)

    all_vars_op = _fresh_op_name("_TlcOracleAllVars", used)
    used.add(all_vars_op)
    companion_next_op = _fresh_op_name("_CompanionNext", used)
    used.add(companion_next_op)

    decls = [synthesize_all_vars_operator(variables, op_name=all_vars_op)]
    progress_ops: dict[str, str] = {}
    disj_to_prog: dict[str, str] = {}
    var_prog_map: dict[tuple[str, str], str] = {}
    next_branches = [next_op]
    counter = 0

    for disj in target_disjuncts:
        prog_name = _fresh_op_name(f"_Progress_{counter}", used)
        counter += 1
        used.add(prog_name)
        progress_ops[prog_name] = disj.disjunct_id
        disj_to_prog[disj.disjunct_id] = prog_name
        decl, branch = _emit_progress_pair(
            prog_name, disj, f"({all_vars_op}' /= {all_vars_op})")
        decls.append(decl)
        next_branches.append(branch)

    for disj, target_var in var_progress_targets:
        prog_name = _fresh_op_name(f"_Progress_{counter}", used)
        counter += 1
        used.add(prog_name)
        progress_ops[prog_name] = f"{disj.disjunct_id}[{target_var}]"
        var_prog_map[(disj.disjunct_id, target_var)] = prog_name
        decl, branch = _emit_progress_pair(prog_name, disj,
                                           f"({target_var}' /= {target_var})")
        decls.append(decl)
        next_branches.append(branch)

    decls.append(f"{companion_next_op} == " + " \\/ ".join(next_branches))
    block = "\n" + "\n".join(decls) + "\n"
    insert_at = fixed_module.end_marker_offset
    tla_text = fixed_source[:insert_at] + block + fixed_source[insert_at:]
    cfg_text = render_companion_cfg(fixed_cfg,
                                    init_op=init_op,
                                    companion_next_op=companion_next_op)
    return CompanionSpecBundle(
        module_name=fixed_module.name,
        tla_text=tla_text,
        cfg_text=cfg_text,
        all_vars_op=all_vars_op,
        companion_next_op=companion_next_op,
        progress_ops=progress_ops,
        disjunct_to_progress=disj_to_prog,
        var_progress_ops=var_prog_map,
    )


def _select_quantifier_mode(impact: DifferentialImpact) -> QuantifierMode:
    if not impact.impacted_disjuncts and impact.deleted_obligations:
        return QuantifierMode.ANY
    return QuantifierMode.ALL


def plan_phase1_coverage(
    impact: DifferentialImpact,
    fixed_coverage: Sequence[TlcActionCoverage],
) -> Phase1CoveragePlan:
    """Checks Phase-1 `-coverage 1` stats and returns companion targets."""
    name_counts = Counter(
        d.name for d in impact.fixed_disjuncts if d.name is not None)
    tlc_action_counts = Counter(
        d.tlc_action_name for d in impact.fixed_disjuncts)
    fast_passed: list[str] = []
    need_all: list[ActionDisjunct] = []
    for disj in impact.impacted_disjuncts:
        cov = lookup_disjunct_coverage(fixed_coverage,
                                       disj,
                                       name_counts=name_counts,
                                       tlc_action_counts=tlc_action_counts)
        if cov.total_firings <= 0:
            raise FormalGateError(
                f"Impacted action disjunct {disj.disjunct_id!r} never fired "
                "in Fixed (total_firings=0).",
                remediation="Ensure modified transitions are reachable and not "
                "vacuously disabled.",
                details={"disjunct": disj.disjunct_id})
        if cov.distinct_succs > 0 and cov.is_exact:
            fast_passed.append(disj.disjunct_id)
        else:
            need_all.append(disj)

    deleted_checks: list[str] = []
    need_any: list[DeletedDisjunctObligation] = []
    for obl in impact.deleted_obligations:
        if not obl.vars_mutated:
            continue
        t_var = obl.target_var or sorted(obl.vars_mutated)[0]
        if not obl.surviving_target_disjuncts:
            raise FormalGateError(
                f"Deleted Buggy disjunct {obl.disjunct.disjunct_id!r} mutated "
                f"{t_var!r}, but no surviving FixedNext disjunct mutates it.",
                remediation=f"Ensure Fixed retains an active transition "
                f"mutating {t_var!r}.",
                details={"target_var": t_var})
        fast_match: ActionDisjunct | None = None
        for cand in obl.surviving_target_disjuncts:
            cov = lookup_disjunct_coverage(fixed_coverage,
                                           cand,
                                           name_counts=name_counts,
                                           tlc_action_counts=tlc_action_counts)
            # Only fast-pass a per-var obligation when `cand` exclusively
            # mutates `t_var`; otherwise another var could cause distinct_succs.
            if (cov.distinct_succs > 0 and cov.is_exact and
                    cand.mutated_vars == frozenset({t_var})):
                fast_match = cand
                break
        if fast_match is not None:
            deleted_checks.append(
                f"{obl.disjunct.disjunct_id}[{t_var}]->{fast_match.disjunct_id}"
            )
        else:
            need_any.append(obl)

    all_targets = tuple({d.disjunct_id: d for d in need_all}.values())
    var_targets_map: dict[tuple[str, str], tuple[ActionDisjunct, str]] = {}
    for obl in need_any:
        t_var = obl.target_var or sorted(obl.vars_mutated)[0]
        for cand in obl.surviving_target_disjuncts:
            var_targets_map.setdefault((cand.disjunct_id, t_var), (cand, t_var))
    return Phase1CoveragePlan(
        fast_passed_ids=tuple(fast_passed),
        need_all=tuple(need_all),
        deleted_checks=tuple(deleted_checks),
        need_any_groups=tuple(need_any),
        companion_targets=all_targets,
        companion_var_targets=tuple(var_targets_map.values()),
    )


def verify_companion_coverage(
    impact: DifferentialImpact,
    plan: Phase1CoveragePlan,
    bundle: CompanionSpecBundle,
    companion_coverage: Sequence[TlcActionCoverage],
) -> TlcCoverageCheckResult:
    """Enforces `total_firings(_Progress_i) > 0` for `ALL` and `ANY` groups."""
    firings: dict[str, int] = {
        op: lookup_action_coverage(companion_coverage, op)[1]
        for op in bundle.progress_ops
    }
    checked_ids: list[str] = []
    for disj in plan.need_all:
        prog_op = bundle.disjunct_to_progress[disj.disjunct_id]
        if firings.get(prog_op, 0) <= 0:
            raise FormalGateError(
                f"Impacted disjunct {disj.disjunct_id!r} failed "
                f"non-stuttering check ({prog_op}: total_firings=0).",
                remediation="Ensure the transition updates at least one "
                "variable in _TlcOracleAllVars instead of only stuttering.",
                details={
                    "disjunct": disj.disjunct_id,
                    "op": prog_op
                })
        checked_ids.append(disj.disjunct_id)

    deleted_checks = list(plan.deleted_checks)
    for obl in plan.need_any_groups:
        t_var = obl.target_var or sorted(obl.vars_mutated)[0]
        hit: str | None = None
        for cand in obl.surviving_target_disjuncts:
            prog_op = bundle.var_progress_ops.get((cand.disjunct_id, t_var))
            if prog_op is not None and firings.get(prog_op, 0) > 0:
                hit = cand.disjunct_id
                break
        if hit is None:
            raise FormalGateError(
                f"Deleted disjunct {obl.disjunct.disjunct_id!r} has no "
                f"surviving FixedNext disjunct mutating {t_var!r} "
                f"({t_var}' /= {t_var}).",
                remediation=f"Ensure an active transition mutates {t_var!r}.",
                details={
                    "disjunct": obl.disjunct.disjunct_id,
                    "target_var": t_var,
                })
        deleted_checks.append(f"{obl.disjunct.disjunct_id}[{t_var}]->{hit}")

    return TlcCoverageCheckResult(
        impacted_count=len(impact.impacted_disjuncts),
        fast_passed_disjuncts=plan.fast_passed_ids,
        companion_checked_disjuncts=tuple(checked_ids),
        deleted_disjunct_checks=tuple(deleted_checks),
        companion_ran=True,
        quantifier_mode=_select_quantifier_mode(impact),
        progress_firings=firings,
    )


def fast_pass_coverage_result(
    impact: DifferentialImpact,
    plan: Phase1CoveragePlan,
) -> TlcCoverageCheckResult:
    """Builds the `TlcCoverageCheckResult` when Phase-1 already proved all."""
    return TlcCoverageCheckResult(
        impacted_count=len(impact.impacted_disjuncts),
        fast_passed_disjuncts=plan.fast_passed_ids,
        companion_checked_disjuncts=(),
        deleted_disjunct_checks=plan.deleted_checks,
        companion_ran=False,
        quantifier_mode=_select_quantifier_mode(impact),
        progress_firings={},
    )
