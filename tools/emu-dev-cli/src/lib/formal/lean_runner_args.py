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
"""Pure zero-I/O scalar bounds and closed Lean CLI flag validators."""

from __future__ import annotations

from collections.abc import Sequence
import math
import re
from typing import Final

from core.errors import FormalGateError

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)

_ALLOWED_EXTRA_FLAGS: Final[frozenset[str]] = frozenset({"-q", "--quiet"})
_THREADS_RE: Final[re.Pattern[str]] = re.compile(r"^(?:-j|--threads=)[1-9]\d*$")
_SAFE_D_OPT_RE: Final[re.Pattern[str]] = re.compile(
    r"^-D([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)="
    r"([^\s\x00\r\n]+)$")
_ALLOWED_D_OPTS: Final[dict[str, frozenset[str]]] = {
    "pp.all": frozenset({"true"}),
    "pp.universes": frozenset({"true"}),
    "pp.funBinderTypes": frozenset({"true"}),
    "pp.piBinderTypes": frozenset({"true"}),
    "pp.letVarTypes": frozenset({"true"}),
}


def check_sequence_not_scalar(value: object, *, field_name: str) -> None:
    """Rejects bare `str`/`bytes`/`bytearray`/`PathLike` passed as sequences."""
    if isinstance(value, (str, bytes, bytearray)) or callable(
            getattr(value, "__fspath__", None)):
        raise FormalGateError(
            f"{field_name} must be a sequence of items, not a bare "
            f"{type(value).__name__}.",
            remediation=f"Wrap scalar values in a tuple or list for "
            f"`{field_name}`.",
            details={
                "field": field_name,
                "actual_type": type(value).__name__,
            })


def check_no_nul(raw: str, *, field_name: str) -> str:
    """Rejects embedded NUL bytes and lone UTF-16 surrogates."""
    if "\x00" in raw:
        raise FormalGateError(
            f"{field_name} must not contain NUL bytes.",
            remediation=f"Remove NUL characters from `{field_name}`.",
            details={"field": field_name})
    try:
        raw.encode("utf-8", errors="strict")
    except UnicodeEncodeError as exc:
        raise FormalGateError(
            f"{field_name} must not contain lone UTF-16 surrogates.",
            remediation=f"Use valid UTF-8 characters in `{field_name}`.",
            details={"field": field_name},
            cause=exc) from exc
    return raw


def validate_timeout_sec(value: float, *, name: str = "timeout_sec") -> float:
    """Rejects `bool`, `NaN`, `inf`, overflow, and non-positive durations."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise FormalGateError(
            f"{name} must be a finite positive number, got {value!r}.",
            remediation=f"Pass a positive float for `{name}`.",
            details={
                "field": name,
                "value": repr(value)
            })
    try:
        fval = float(value)
    except OverflowError as exc:
        raise FormalGateError(
            f"{name} overflows IEEE-754 float range.",
            remediation=f"Pass a bounded finite positive float for `{name}`.",
            details={"field": name},
            cause=exc) from exc
    if not math.isfinite(fval) or fval <= 0.0:
        raise FormalGateError(
            f"{name} must be finite and > 0, got {value!r}.",
            remediation=f"Pass a positive finite float for `{name}`.",
            details={
                "field": name,
                "value": repr(value)
            })
    return fval


def validate_positive_int(value: int, *, name: str) -> int:
    """Rejects `bool`, non-int, and non-positive integer limits."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise FormalGateError(
            f"{name} must be a positive integer, got {value!r}.",
            remediation=f"Pass an integer >= 1 for `{name}`.",
            details={
                "field": name,
                "value": repr(value)
            })
    return value


def validate_extra_lean_args(extra_args: Sequence[str]) -> tuple[str, ...]:
    """Validates `extra_lean_args` against a closed allowlist of safe flags.

    Permits only `-q`/`--quiet`, `-j<N>`/`--threads=<N>` (`N >= 1`), and
    explicit `-D<opt>=<val>` pairs present in the vetted `_ALLOWED_D_OPTS`
    allowlist.
    """
    check_sequence_not_scalar(extra_args, field_name="extra_lean_args")
    out: list[str] = []
    for raw in extra_args:
        raw_str = check_no_nul(str(raw), field_name="extra_lean_args")
        if "\n" in raw_str or "\r" in raw_str:
            raise FormalGateError(
                f"Lean CLI arg {raw_str!r} must not contain newline chars.",
                remediation="Pass single-line allowlisted flags only.",
                details={"flag": raw_str[:80]})
        arg = raw_str.strip()
        if not arg:
            continue
        if arg in _ALLOWED_EXTRA_FLAGS or _THREADS_RE.match(arg):
            out.append(arg)
            continue
        m = _SAFE_D_OPT_RE.match(arg)
        if m is not None:
            opt_name, opt_val = m.group(1), m.group(2)
            allowed_vals = _ALLOWED_D_OPTS.get(opt_name)
            if allowed_vals is None or opt_val not in allowed_vals:
                raise FormalGateError(
                    f"Lean option {arg!r} is not in the closed `-D` "
                    "allowlist for extra_lean_args.",
                    remediation="Use dedicated `LeanRunner` options or a "
                    "vetted pretty-printer `-D` flag with an allowed value.",
                    details={
                        "option": arg,
                        "option_name": opt_name,
                        "option_value": opt_val,
                    })
            out.append(arg)
            continue
        raise FormalGateError(
            f"Unsupported or managed Lean CLI flag {arg!r} in "
            "extra_lean_args.",
            remediation="Only `-q`, `--quiet`, `-j<N>`, `--threads=<N>`, and "
            "allowlisted `-D<option>=<value>` flags are permitted.",
            details={"flag": arg})
    return tuple(out)
