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
"""Pure zero-I/O TLC exit-code verdict and violation identifier checker."""

from __future__ import annotations

import re
from typing import Final

from core.errors import FormalGateError
from lib.formal.tlc_cfg import TlcCfgSpec
from lib.formal.tlc_output import (
    TLC_ASSERT_EXIT_CODES,
    TLC_EXIT_DEADLOCK,
    TLC_EXIT_LIVENESS,
    TLC_EXIT_OK,
    TLC_EXIT_SAFETY,
    TLC_VIOLATION_EXIT_CODES,
    TlcParsedOutput,
    TlcViolationKind,
)

__PURE_ZERO_IO__: Final[bool] = True

_NON_DEADLOCK_CODES: Final[frozenset[int]] = (TLC_VIOLATION_EXIT_CODES -
                                              {TLC_EXIT_DEADLOCK})


def assert_passing_non_vacuous(parsed: TlcParsedOutput,
                               *,
                               label: str = "Fixed") -> None:
    """Asserts a passing TLC run (`rc == 0`) explores `> 1` states & depth."""
    if parsed.timed_out:
        raise FormalGateError(
            f"{label}: TLC execution timed out.",
            remediation="Reduce constant bounds or increase timeout_sec.",
            details={
                "label": label,
                "returncode": parsed.returncode
            },
        )
    if parsed.returncode != TLC_EXIT_OK:
        detail = f" ({parsed.error_lines[0]})" if parsed.error_lines else ""
        raise FormalGateError(
            f"{label}: expected TLC rc=0, got rc={parsed.returncode}{detail}.",
            remediation="Inspect TLC output and fix syntax or model issues.",
            details={
                "returncode": parsed.returncode,
                "violated_kind": (
                    parsed.violated_kind.value if parsed.violated_kind else None
                ),
                "violated_name": parsed.violated_name,
            },
        )
    if parsed.distinct_states is None or parsed.distinct_states <= 1:
        raise FormalGateError(
            f"{label}: vacuous pass (distinct_states="
            f"{parsed.distinct_states!r}, required > 1).",
            remediation="Reach at least 2 distinct states.",
            details={"distinct_states": parsed.distinct_states},
        )
    if parsed.depth is None or parsed.depth <= 1:
        raise FormalGateError(
            f"{label}: vacuous pass (depth={parsed.depth!r}, required > 1).",
            remediation="Ensure at least one non-stuttering step executes.",
            details={"depth": parsed.depth},
        )


def _unquote_assert_msg(msg: str) -> str:
    s = msg.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        return s[1:-1]
    return s


def _matches_assert_target(msg: str, target: str) -> bool:
    unquoted = _unquote_assert_msg(msg)
    if unquoted == target:
        return True
    pat = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(target)}(?![A-Za-z0-9_])")
    return pat.search(unquoted) is not None


def _verify_action_property(parsed: TlcParsedOutput, target: str | None,
                            label: str) -> str:
    if target is not None and parsed.violated_name != target:
        raise FormalGateError(
            f"{label}: expected {target!r}, violated unrelated action "
            f"property {parsed.violated_name!r}.",
            remediation="Ensure Buggy violates the intended target property.",
            details={
                "expected_target": target,
                "actual_violated": parsed.violated_name,
            },
        )
    return parsed.violated_name or "ACTION_PROPERTY"


def _verify_liveness(parsed: TlcParsedOutput, cfg: TlcCfgSpec,
                     target: str | None, label: str) -> str:
    if parsed.violated_kind == TlcViolationKind.ACTION_PROPERTY:
        return _verify_action_property(parsed, target, label)
    if parsed.violated_kind == TlcViolationKind.TEMPORAL_PROPERTY:
        if target in (None, "Temporal", "PROPERTY"):
            return target or "Temporal"
        if len(cfg.properties) == 1 and cfg.properties[0] == target:
            return target
        raise FormalGateError(
            f"{label}: generic temporal violation for {target!r}, but .cfg "
            f"declares {len(cfg.properties)} PROPERTY entry(ies): "
            f"{list(cfg.properties)}.",
            remediation=f"Isolate {target!r} as the sole PROPERTY in "
            "Buggy.cfg.",
            details={
                "expected_target": target,
                "cfg_properties": list(cfg.properties),
            },
        )
    raise FormalGateError(
        f"{label}: rc={parsed.returncode} did not report a property violation.",
        remediation="Verify the TLC stdout/stderr log for the failure reason.",
        details={"returncode": parsed.returncode},
    )


def verify_expected_violation(
    parsed: TlcParsedOutput,
    cfg: TlcCfgSpec,
    *,
    target: str | None = None,
    expect_deadlock: bool = False,
    label: str = "Buggy",
) -> str:
    """Verifies a failing TLC run matches the requested expected violation."""
    if target is not None and not target.strip():
        raise FormalGateError(
            f"{label}: expected violation target cannot be blank.",
            remediation="Pass a non-empty invariant/property/assert target.",
            details={
                "label": label,
                "target": target
            },
        )
    if parsed.timed_out:
        raise FormalGateError(
            f"{label}: TLC timed out before producing expected violation.",
            remediation="Reduce constant bounds or increase timeout_sec.",
            details={"returncode": parsed.returncode},
        )
    rc = parsed.returncode
    if expect_deadlock:
        if (rc == TLC_EXIT_DEADLOCK and
                parsed.violated_kind == TlcViolationKind.DEADLOCK):
            return "DEADLOCK"
        raise FormalGateError(
            f"{label}: expected deadlock (rc={TLC_EXIT_DEADLOCK}), got "
            f"rc={rc} (kind={parsed.violated_kind!r}).",
            remediation="Confirm Buggy actually reaches deadlock.",
            details={"returncode": rc},
        )
    if rc == TLC_EXIT_DEADLOCK:
        raise FormalGateError(
            f"{label}: unexpected DEADLOCK (rc={TLC_EXIT_DEADLOCK}); pass "
            "expect_deadlock=True when deadlock is the expected fault.",
            remediation="Avoid unintended deadlocks or pass expect_deadlock.",
            details={
                "returncode": rc,
                "target": target
            },
        )
    if rc == TLC_EXIT_SAFETY:
        # Live TLC2 can return rc=12 for Action property safety violations too.
        if parsed.violated_kind == TlcViolationKind.ACTION_PROPERTY:
            if not parsed.has_counterexample_trace:
                raise FormalGateError(
                    f"{label}: action property {parsed.violated_name!r} "
                    "violation lacks a counterexample trace.",
                    remediation="Ensure TLC emitted a State 1 trace.",
                    details={"violated_name": parsed.violated_name},
                )
            return _verify_action_property(parsed, target, label)
        if parsed.violated_kind not in (TlcViolationKind.INVARIANT,
                                        TlcViolationKind.INVARIANT_INIT):
            raise FormalGateError(
                f"{label}: rc={rc} did not report an invariant violation.",
                remediation="Inspect TLC output for safety violation type.",
                details={"returncode": rc},
            )
        if not parsed.has_counterexample_trace:
            raise FormalGateError(
                f"{label}: invariant {parsed.violated_name!r} violation lacks "
                "a counterexample trace.",
                remediation="Ensure TLC emitted State 1 or initial state.",
                details={"violated_name": parsed.violated_name},
            )
        if target is not None and parsed.violated_name != target:
            raise FormalGateError(
                f"{label}: expected violation of {target!r}, but TLC violated "
                f"unrelated invariant {parsed.violated_name!r}.",
                remediation=f"Fix {parsed.violated_name!r} or adjust target.",
                details={
                    "expected_target": target,
                    "actual_violated": parsed.violated_name,
                },
            )
        return parsed.violated_name or "INVARIANT"
    if rc == TLC_EXIT_LIVENESS:
        return _verify_liveness(parsed, cfg, target, label)
    if rc in TLC_ASSERT_EXIT_CODES:
        if parsed.violated_kind != TlcViolationKind.ASSERT:
            raise FormalGateError(
                f"{label}: rc={rc} lacks a TLC!Assert failure message.",
                remediation="Inspect TLC stderr for assertion diagnostics.",
                details={"returncode": rc},
            )
        if target is None or target == "Assert":
            return "Assert"
        msg = parsed.assert_message or ""
        if parsed.violated_name == target or _matches_assert_target(
                msg, target):
            return target
        raise FormalGateError(
            f"{label}: Assert message {msg!r} (inv={parsed.violated_name!r}) "
            f"does not match target {target!r}.",
            remediation="Match the exact Assert message or word token.",
            details={
                "expected_target": target,
                "assert_message": msg,
                "violated_name": parsed.violated_name,
            },
        )
    expected_str = ", ".join(str(c) for c in sorted(_NON_DEADLOCK_CODES))
    first_err = parsed.error_lines[0][:240] if parsed.error_lines else ""
    suffix = f" ({first_err})" if first_err else ""
    details: dict[str, object] = {
        "returncode": rc,
        "target": target,
    }
    if parsed.error_lines:
        details["error_lines"] = list(parsed.error_lines[:5])
    raise FormalGateError(
        f"{label}: expected exit code in {{{expected_str}}}, "
        f"got rc={rc}{suffix}.",
        remediation="Inspect TLC output for SANY/config/model errors.",
        details=details,
    )
