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
"""Pure zero-I/O differential and equivalence verdict orchestrators."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from types import MappingProxyType
from typing import Final

from core.errors import FormalGateError
from lib.formal.smt_runner_types import (
    STATUS_COUNTEREXAMPLE,
    STATUS_INCONCLUSIVE,
    STATUS_REJECTED,
    STATUS_VERIFIED,
    SmtDifferentialRunVerdict,
    SmtEquivalenceRunVerdict,
    SmtQueryOutcome,
)
from lib.formal.smt_syntax_oracle import (
    validate_differential_pair,
    validate_equivalence_script,
)
from lib.formal.smt_types import SmtDifferentialPair

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)

_EMPTY_MAP: Final[Mapping[str, SmtQueryOutcome]] = MappingProxyType({})

EvalQueryFn = Callable[[str, int, str], SmtQueryOutcome]


def _maybe_raise(strict: bool, status: str, reason: str, label: str,
                 remediation: str) -> None:
    if strict and status != STATUS_VERIFIED:
        raise FormalGateError(reason,
                              remediation=remediation,
                              details={
                                  "label": label,
                                  "status": status
                              })


def _classify_single_sat(
    outcome: SmtQueryOutcome,
    desc: str,
    rej_rem: str,
) -> tuple[str | None, str, str]:
    if outcome.timed_out or outcome.verdicts == ("unknown",):
        why = "timed out" if outcome.timed_out else "returned unknown"
        return (
            STATUS_INCONCLUSIVE,
            f"{desc} {why}.",
            "Increase timeout_sec or simplify the transition formula.",
        )
    if outcome.verdicts != ("sat",):
        return (
            STATUS_REJECTED,
            f"{desc} returned {outcome.verdicts[0]!r}; expected 'sat'.",
            rej_rem,
        )
    return None, "", ""


def _classify_two_query(
    outcome: SmtQueryOutcome,
    *,
    label: str,
    timeout_rem: str,
    second_fail_msg: str,
    second_fail_rem: str,
    pre_tag: str = "#1",
    expect_second: str = "unsat",
    second_fail_status: str = STATUS_COUNTEREXAMPLE,
) -> tuple[str | None, str, str]:
    if outcome.timed_out:
        return STATUS_INCONCLUSIVE, f"{label} inconclusive (timeout).", timeout_rem
    if outcome.verdicts[0] == "unsat":
        return (
            STATUS_REJECTED,
            f"{label} {pre_tag} returned 'unsat'; expected 'sat'.",
            "Weaken contradictory preconditions before check-sat #1.",
        )
    if "unknown" in outcome.verdicts:
        return (
            STATUS_INCONCLUSIVE,
            f"{label} inconclusive ({outcome.verdicts}).",
            "Use a decidable logic or increase timeout_sec.",
        )
    if outcome.verdicts[1] != expect_second:
        return second_fail_status, second_fail_msg, second_fail_rem
    return None, "", ""


def _run_aux_sat(
    eval_fn: EvalQueryFn,
    queries: Mapping[str, str],
    kind: str,
    rej_rem: str,
) -> tuple[dict[str, SmtQueryOutcome], str | None, str, str]:
    outcomes: dict[str, SmtQueryOutcome] = {}
    for pname, query in queries.items():
        out = eval_fn(query, 1, f"{kind}:{pname}")
        outcomes[pname] = out
        st, msg, rem = _classify_single_sat(
            out, f"Auxiliary {kind} query for {pname!r}", rej_rem)
        if st is not None:
            return outcomes, st, msg, rem
    return outcomes, None, "", ""


def execute_differential_pair(
    pair: SmtDifferentialPair,
    *,
    backend: str,
    eval_fn: EvalQueryFn,
    strict: bool,
) -> SmtDifferentialRunVerdict:
    """Validates and executes a differential `Buggy`/`Fixed` SMT pair."""
    syntax = validate_differential_pair(pair)
    fixed_syn = syntax.fixed

    def _done(
        status: str,
        reason: str,
        bug: SmtQueryOutcome,
        fix: SmtQueryOutcome | None = None,
        sens: Mapping[str, SmtQueryOutcome] = _EMPTY_MAP,
        card: Mapping[str, SmtQueryOutcome] = _EMPTY_MAP,
        prog: SmtQueryOutcome | None = None,
        bug_sens: SmtQueryOutcome | None = None,
        lbl: str = pair.fixed_label,
        rem: str = "Inspect counterexample or solver output.",
    ) -> SmtDifferentialRunVerdict:
        _maybe_raise(strict, status, reason, lbl, rem)
        return SmtDifferentialRunVerdict(
            status, status == STATUS_VERIFIED, backend, syntax,
            syntax.environment_digest, bug, fix, sens, card, prog,
            syntax.is_constant_state_reset, syntax.has_domain_restriction,
            reason, bug_sens)

    bug = eval_fn(pair.buggy_source, 2, pair.buggy_label)
    st, msg, rem = _classify_two_query(
        bug,
        label=pair.buggy_label,
        pre_tag="precondition #1",
        timeout_rem="Increase timeout_sec or simplify Buggy.",
        expect_second="sat",
        second_fail_status=STATUS_REJECTED,
        second_fail_msg=(f"{pair.buggy_label} must yield ('sat', 'sat'), got "
                         f"{bug.verdicts!r}."),
        second_fail_rem=
        "Ensure Buggy reproduces the invariant violation (#2 sat).",
    )
    if st is not None:
        return _done(st, msg, bug, lbl=pair.buggy_label, rem=rem)
    fix = eval_fn(pair.fixed_source, 2, pair.fixed_label)
    st, msg, rem = _classify_two_query(
        fix,
        label=pair.fixed_label,
        timeout_rem="Increase timeout_sec or simplify Fixed.",
        second_fail_msg=(
            f"{pair.fixed_label} #2 returned 'sat': invariant violation "
            "counterexample exists."),
        second_fail_rem="Fix the invariant violation in the step function.",
    )
    if st is not None:
        return _done(st, msg, bug, fix, rem=rem)
    bug_sens: SmtQueryOutcome | None = None
    if syntax.buggy_sensitivity_query is not None:
        bug_sens = eval_fn(syntax.buggy_sensitivity_query, 1,
                           "sensitivity:buggy_reset")
        st, msg, rem = _classify_single_sat(
            bug_sens, "Buggy constant-reset sensitivity query",
            "Ensure Buggy step_fn is not semantically constant.")
        if st is not None:
            return _done(st,
                         msg,
                         bug,
                         fix,
                         bug_sens=bug_sens,
                         lbl=pair.buggy_label,
                         rem=rem)
    sens, st, msg, rem = _run_aux_sat(
        eval_fn, fixed_syn.sensitivity_queries, "sensitivity",
        "Ensure every parameter affects the step_fn output under Pre.")
    if st is not None:
        return _done(st, msg, bug, fix, sens=sens, bug_sens=bug_sens, rem=rem)
    prog: SmtQueryOutcome | None = None
    if fixed_syn.progress_query is not None:
        p_lbl = ("progress:reset"
                 if syntax.is_constant_state_reset else "progress:outcome")
        prog = eval_fn(fixed_syn.progress_query, 1, p_lbl)
        st, msg, rem = _classify_single_sat(
            prog, f"Auxiliary {p_lbl} query",
            "Ensure step_fn can make non-stuttering progress or produce "
            "the success constructor under Pre.")
        if st is not None:
            return _done(st,
                         msg,
                         bug,
                         fix,
                         sens=sens,
                         prog=prog,
                         bug_sens=bug_sens,
                         rem=rem)
    card, st, msg, rem = _run_aux_sat(
        eval_fn, fixed_syn.cardinality_queries, "cardinality",
        "Ensure each constrained scalar input admits >= 4 distinct values.")
    if st is not None:
        return _done(st,
                     msg,
                     bug,
                     fix,
                     sens=sens,
                     card=card,
                     prog=prog,
                     bug_sens=bug_sens,
                     rem=rem)
    return _done(STATUS_VERIFIED,
                 "",
                 bug,
                 fix,
                 sens=sens,
                 card=card,
                 prog=prog,
                 bug_sens=bug_sens)


def execute_equivalence_proof(
    source: str,
    *,
    backend: str,
    eval_fn: EvalQueryFn,
    old_step_fn: str,
    new_step_fn: str,
    old_post_var: str | None,
    new_post_var: str | None,
    success_ctor: str | None,
    label: str,
    strict: bool,
) -> SmtEquivalenceRunVerdict:
    """Validates and executes an `equivalence_proof` SMT-LIB2 script."""
    syntax = validate_equivalence_script(source,
                                         old_step_fn=old_step_fn,
                                         new_step_fn=new_step_fn,
                                         old_post_var=old_post_var,
                                         new_post_var=new_post_var,
                                         success_ctor=success_ctor,
                                         label=label)

    def _done(
        status: str,
        reason: str,
        main: SmtQueryOutcome,
        sens: Mapping[str, SmtQueryOutcome] = _EMPTY_MAP,
        card: Mapping[str, SmtQueryOutcome] = _EMPTY_MAP,
        prog: SmtQueryOutcome | None = None,
        rem: str = "Check equivalence counterexample or domain.",
    ) -> SmtEquivalenceRunVerdict:
        _maybe_raise(strict, status, reason, label, rem)
        return SmtEquivalenceRunVerdict(status, status == STATUS_VERIFIED,
                                        backend, syntax, main, sens, card,
                                        syntax.has_domain_restriction, reason,
                                        prog)

    main = eval_fn(source, 2, label)
    st, msg, rem = _classify_two_query(
        main,
        label=label,
        timeout_rem="Increase timeout_sec or simplify the model.",
        second_fail_msg=(f"{label} #2 returned 'sat': {old_step_fn!r} and "
                         f"{new_step_fn!r} are NOT equivalent."),
        second_fail_rem=
        "Fix the semantic discrepancy between old_step/new_step.",
    )
    if st is not None:
        return _done(st, msg, main, rem=rem)
    sens, st, msg, rem = _run_aux_sat(
        eval_fn, syntax.sensitivity_queries, "sensitivity",
        "Ensure every parameter affects new_step output under Pre.")
    if st is not None:
        return _done(st, msg, main, sens=sens, rem=rem)
    prog: SmtQueryOutcome | None = None
    if syntax.progress_query is not None:
        prog = eval_fn(syntax.progress_query, 1, "progress:outcome")
        st, msg, rem = _classify_single_sat(
            prog, "Auxiliary progress:outcome query",
            "Ensure new_step is not identically stuck on param_0.")
        if st is not None:
            return _done(st, msg, main, sens=sens, prog=prog, rem=rem)
    card, st, msg, rem = _run_aux_sat(
        eval_fn, syntax.cardinality_queries, "cardinality",
        "Ensure each constrained scalar input admits >= 4 distinct values.")
    if st is not None:
        return _done(st, msg, main, sens=sens, card=card, prog=prog, rem=rem)
    return _done(STATUS_VERIFIED, "", main, sens=sens, card=card, prog=prog)
