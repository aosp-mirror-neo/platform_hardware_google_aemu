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
"""Pure zero-I/O `.cfg` safety & obligation-superset checks and renderer."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from core.errors import FormalGateError
from lib.formal.tlc_cfg import META_TARGETS, TlcCfgSpec, parse_tlc_cfg

__PURE_ZERO_IO__: Final[bool] = True


def assert_cfg_safe(
    cfg: TlcCfgSpec,
    *,
    allow_deadlock: bool = False,
    source_name: str = "<cfg>",
) -> None:
    """Enforces mandatory safety checks on a single TLC `.cfg`."""
    if cfg.views:
        raise FormalGateError(
            f"{source_name}: VIEW directive is unconditionally banned "
            f"({', '.join(cfg.views)}).",
            remediation="Remove VIEW so TLC cannot collapse distinct states.",
            details={
                "source": source_name,
                "views": list(cfg.views)
            },
        )
    if cfg.check_deadlock is False and not allow_deadlock:
        raise FormalGateError(
            f"{source_name}: CHECK_DEADLOCK FALSE is forbidden unless "
            "deadlock suppression is explicitly requested.",
            remediation="Remove CHECK_DEADLOCK FALSE or set allow_deadlock.",
            details={"source": source_name},
        )
    if cfg.specification is not None and (cfg.init_op is not None or
                                          cfg.next_op is not None):
        raise FormalGateError(
            f"{source_name}: cannot combine SPECIFICATION with INIT/NEXT.",
            remediation="Use either SPECIFICATION <Spec> or INIT/NEXT alone.",
            details={"source": source_name},
        )
    if cfg.specification is None and (cfg.init_op is None or
                                      cfg.next_op is None):
        raise FormalGateError(
            f"{source_name}: must specify SPECIFICATION <Spec> or both "
            "INIT <Init> and NEXT <Next>.",
            remediation="Add `SPECIFICATION Spec` or both `INIT`/`NEXT`.",
            details={"source": source_name},
        )


def _assert_equal_sets(
    label: str,
    buggy_vals: Sequence[str],
    fixed_vals: Sequence[str],
    b_name: str,
    f_name: str,
) -> None:
    if set(buggy_vals) != set(fixed_vals):
        raise FormalGateError(
            f"{label} mismatch between {b_name} and {f_name}: "
            f"{sorted(buggy_vals)} != {sorted(fixed_vals)}.",
            remediation=f"Keep identical {label} entries in both configs.",
            details={
                "directive": label,
                "buggy": sorted(buggy_vals),
                "fixed": sorted(fixed_vals),
            },
        )


def assert_cfg_obligation_superset(
    buggy_cfg: TlcCfgSpec | str,
    fixed_cfg: TlcCfgSpec | str,
    *,
    target: str | None = None,
    allow_deadlock: bool = False,
    buggy_name: str = "Buggy.cfg",
    fixed_name: str = "Fixed.cfg",
    require_target_in_cfg: bool = True,
) -> tuple[TlcCfgSpec, TlcCfgSpec]:
    """Asserts `Fixed.cfg` preserves a superset of `Buggy.cfg` obligations."""
    if target is not None and not target.strip():
        raise FormalGateError(
            "Target violation identifier must be a non-empty string.",
            remediation="Pass an explicit invariant/property/assert target.",
            details={"target": target},
        )
    buggy = (parse_tlc_cfg(buggy_cfg, source_name=buggy_name) if isinstance(
        buggy_cfg, str) else buggy_cfg)
    fixed = (parse_tlc_cfg(fixed_cfg, source_name=fixed_name) if isinstance(
        fixed_cfg, str) else fixed_cfg)
    assert_cfg_safe(buggy,
                    allow_deadlock=allow_deadlock,
                    source_name=buggy_name)
    assert_cfg_safe(fixed,
                    allow_deadlock=allow_deadlock,
                    source_name=fixed_name)
    drop_inv = sorted(set(buggy.invariants) - set(fixed.invariants))
    if drop_inv:
        raise FormalGateError(
            f"{fixed_name} drops INVARIANT(S) from {buggy_name}: {drop_inv}.",
            remediation="Keep a superset of INVARIANT[S] in Fixed.cfg.",
            details={"missing_invariants": drop_inv},
        )
    drop_prop = sorted(set(buggy.properties) - set(fixed.properties))
    if drop_prop:
        raise FormalGateError(
            f"{fixed_name} drops PROPERTY/PROPERTIES from {buggy_name}: "
            f"{drop_prop}.",
            remediation="Keep a superset of PROPERTY/PROPERTIES in Fixed.cfg.",
            details={"missing_properties": drop_prop},
        )
    if require_target_in_cfg and target and target not in META_TARGETS:
        if target not in (set(fixed.invariants) | set(fixed.properties)):
            raise FormalGateError(
                f"Target obligation {target!r} is missing from {fixed_name}.",
                remediation=f"Add INVARIANT {target} or PROPERTY {target}.",
                details={"target": target},
            )
    if dict(buggy.constants) != dict(fixed.constants):
        raise FormalGateError(
            f"CONSTANT[S] mismatch between {buggy_name} and {fixed_name}: "
            f"{dict(buggy.constants)} != {dict(fixed.constants)}.",
            remediation="Use identical CONSTANT[S] bindings and distinguish "
            "models via 'SPECIFICATION BuggySpec' vs. "
            "'SPECIFICATION FixedSpec' (or INIT/NEXT).",
            details={
                "buggy_constants": dict(buggy.constants),
                "fixed_constants": dict(fixed.constants),
            },
        )
    _assert_equal_sets("CONSTRAINT[S]", buggy.constraints, fixed.constraints,
                       buggy_name, fixed_name)
    _assert_equal_sets("ACTION_CONSTRAINT[S]", buggy.action_constraints,
                       fixed.action_constraints, buggy_name, fixed_name)
    if buggy.symmetry != fixed.symmetry:
        raise FormalGateError(
            f"SYMMETRY mismatch between {buggy_name} and {fixed_name}: "
            f"{buggy.symmetry!r} != {fixed.symmetry!r}.",
            remediation="Keep identical SYMMETRY in both configs.",
            details={
                "buggy": buggy.symmetry,
                "fixed": fixed.symmetry
            },
        )
    for dname in sorted(
            set(buggy.extra_directives) | set(fixed.extra_directives)):
        _assert_equal_sets(dname, buggy.extra_directives.get(dname, ()),
                           fixed.extra_directives.get(dname, ()), buggy_name,
                           fixed_name)
    return buggy, fixed


def render_companion_cfg(
    cfg: TlcCfgSpec,
    *,
    init_op: str,
    companion_next_op: str = "_CompanionNext",
) -> str:
    """Renders a Phase-2 companion `.cfg` (`PROPERTY`-stripped, no deadlock).

    Retains `CONSTANTS` (using `raw_constants` spacing such as `-1`,
    `[model value]`, `M!Op`), `CONSTRAINTS`, `ACTION_CONSTRAINTS`, `INVARIANTS`,
    `SYMMETRY`, and any auxiliary `extra_directives` (`POSTCONDITION`,
    `TERMINAL`, `TYPE`, `TYPE_CONSTRAINT`, `ALIAS`).
    """
    lines = [
        f"INIT {init_op}", f"NEXT {companion_next_op}", "CHECK_DEADLOCK FALSE"
    ]
    if cfg.constants:
        lines.append("CONSTANTS")
        lines.extend(f"  {k} {cfg.raw_constants.get(k, cfg.constants[k])}"
                     for k in sorted(cfg.constants))
    for hdr, seq in (("CONSTRAINTS", cfg.constraints), ("ACTION_CONSTRAINTS",
                                                        cfg.action_constraints),
                     ("INVARIANTS", cfg.invariants)):
        if seq:
            lines.append(hdr)
            lines.extend(f"  {item}" for item in seq)
    if cfg.symmetry is not None:
        lines.append(f"SYMMETRY {cfg.symmetry}")
    for dname in sorted(cfg.extra_directives):
        vals = cfg.extra_directives[dname]
        if vals:
            lines.append(f"{dname} {' '.join(vals)}")
    return "\n".join(lines) + "\n"
