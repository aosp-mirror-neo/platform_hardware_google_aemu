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
"""Pure zero-I/O `curl` per-`--next`/`-:` option tokenizer.

Expands clustered short boolean flags (`-sSL`, `-sSI`, `-sSG`) up to the first
operand-consuming short option (`-X<m>`, `-d<v>`, `-H<h>`, `-T<f>`, `-F<f>`,
`-K<c>`, `-x<p>`, `-u<u>`), alongside `--<opt>=<val>`, failing closed on any
unrecognized short or long flag inside or outside a cluster.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from typing import Final

from commands.harness.curl_option_tables import (
    DENIED_LONG_BOOLS,
    DENIED_LONG_PREFIXES,
    DENIED_LONG_VALUES,
    LONG_BOOL_ROLES,
    LONG_VALUE_ROLES,
    SHORT_BOOL_SPECS,
    SHORT_VALUE_SPECS,
)

__PURE_ZERO_IO__: Final[bool] = True


@dataclass
class CurlTransferUnit:
    """Mutable accumulator for one `curl` `--next`/`-:` transfer unit."""

    index: int
    urls: list[tuple[str, bool]] = field(default_factory=list)
    explicit_methods: list[tuple[str, bool]] = field(default_factory=list)
    headers: list[tuple[str, bool]] = field(default_factory=list)
    data_plain: list[tuple[str, bool]] = field(default_factory=list)
    data_binary: list[tuple[str, bool]] = field(default_factory=list)
    json_bodies: list[tuple[str, bool]] = field(default_factory=list)
    form_values: list[tuple[str, bool]] = field(default_factory=list)
    upload_files: list[tuple[str, bool]] = field(default_factory=list)
    url_queries: list[tuple[str, bool]] = field(default_factory=list)
    has_get: bool = False
    has_head: bool = False
    has_location: bool = False
    has_globoff: bool = False
    has_help_or_version: bool = False
    has_non_query_flags: bool = False
    denied_reasons: list[str] = field(default_factory=list)
    opaque_denied_reasons: list[str] = field(default_factory=list)
    connect_or_resolve_specs: list[str] = field(default_factory=list)
    unknown_flags: list[str] = field(default_factory=list)
    at_file_reasons: list[str] = field(default_factory=list)
    has_dynamic_flag_value: bool = False

    def is_empty(self) -> bool:
        """Returns True if no URLs, flags, or errors were seen in this unit."""
        return not (self.urls or self.explicit_methods or self.headers or
                    self.data_plain or self.data_binary or self.json_bodies or
                    self.form_values or self.upload_files or self.url_queries or
                    self.has_get or self.has_head or self.has_location or
                    self.has_globoff or self.has_help_or_version or
                    self.has_non_query_flags or self.denied_reasons or
                    self.opaque_denied_reasons or self.unknown_flags or
                    self.at_file_reasons)


def _record_role_value(
    unit: CurlTransferUnit,
    flag_label: str,
    role: str,
    val: str,
    is_dyn: bool,
) -> None:
    """Applies one validated value-bearing option onto `unit`."""
    unit.has_non_query_flags = True
    check_val = val.lstrip("\"'") if is_dyn else val
    if role == "url":
        unit.urls.append((val, is_dyn))
    elif role == "request":
        unit.explicit_methods.append((val, is_dyn))
    elif role == "header":
        if check_val.startswith("@"):
            msg = f"Header file indirection ('@') in {flag_label!r} is prohibited."
            unit.at_file_reasons.append(msg)
            unit.opaque_denied_reasons.append(msg)
        unit.headers.append((val, is_dyn))
    elif role in ("data_plain", "data_raw"):
        if check_val.startswith("@"):
            unit.at_file_reasons.append(
                f"File/stdin indirection ('@') in {flag_label!r} is prohibited."
            )
        unit.data_plain.append((val, is_dyn))
    elif role == "data_urlencode":
        if check_val.startswith("@") or (
                "@" in check_val and
            ("=" not in check_val or
             check_val.index("@") < check_val.index("="))):
            unit.at_file_reasons.append(
                f"File indirection ('@') in {flag_label!r} is prohibited.")
        unit.data_plain.append((val, is_dyn))
    elif role == "url_query":
        if check_val.startswith(("@", "+")) or (
                "@" in check_val and
            ("=" not in check_val or
             check_val.index("@") < check_val.index("="))):
            unit.at_file_reasons.append(
                f"File indirection ('@'/'+' prefix) in {flag_label!r} is "
                "prohibited.")
        unit.url_queries.append((val, is_dyn))
    elif role == "data_binary":
        if check_val.startswith("@"):
            unit.at_file_reasons.append(
                f"File/stdin indirection ('@') in {flag_label!r} is prohibited."
            )
        unit.data_binary.append((val, is_dyn))
    elif role == "json":
        if check_val.startswith("@"):
            unit.at_file_reasons.append(
                f"File/stdin indirection ('@') in {flag_label!r} is prohibited."
            )
        unit.json_bodies.append((val, is_dyn))
    elif role == "form":
        if ("=@" in check_val or "=<" in check_val or
                check_val.startswith(("@", "<"))):
            unit.at_file_reasons.append(
                f"Multipart file indirection ('@'/'<') in {flag_label!r} is "
                "prohibited.")
        unit.form_values.append((val, is_dyn))
    elif role == "upload_file":
        unit.upload_files.append((val, is_dyn))
    elif role in ("write_out", "cookie"):
        if is_dyn or check_val.startswith("@"):
            unit.at_file_reasons.append(
                f"File indirection ('@') or dynamic expansion in "
                f"{flag_label!r} is prohibited.")
    elif role == "user" and is_dyn:
        unit.has_dynamic_flag_value = True


def _apply_bool_role(unit: CurlTransferUnit, role: str) -> None:
    if role == "get":
        unit.has_get = True
        unit.has_non_query_flags = True
    elif role == "head":
        unit.has_head = True
        unit.has_non_query_flags = True
    elif role == "location":
        unit.has_location = True
        unit.has_non_query_flags = True
    elif role == "globoff":
        unit.has_globoff = True
        unit.has_non_query_flags = True
    elif role == "help":
        unit.has_help_or_version = True
    else:
        unit.has_non_query_flags = True


def _match_denied_prefix(flag: str) -> tuple[str, bool] | None:
    for prefix, label, opaque in DENIED_LONG_PREFIXES:
        if flag.startswith(prefix):
            return (label, opaque)
    return None


def _consume_long_option(
    tok: str,
    args: Sequence[str],
    idx: int,
    unit: CurlTransferUnit,
    dynamic_set: set[int],
) -> int:
    """Consumes one `--<opt>[=<val>]` token on `unit`; returns idx advance."""
    has_eq = "=" in tok
    raw_flag, eq_val = tok.split("=", 1) if has_eq else (tok, "")
    flag = raw_flag.lower()
    tok_dyn = idx in dynamic_set

    if flag in DENIED_LONG_BOOLS:
        unit.denied_reasons.append(f"Disallowed curl option {flag!r}.")
        return 1
    if flag in DENIED_LONG_VALUES:
        label, opaque = DENIED_LONG_VALUES[flag]
        msg = f"Disallowed curl option {flag!r} ({label})."
        unit.denied_reasons.append(msg)
        if opaque:
            unit.opaque_denied_reasons.append(msg)
        if has_eq:
            if flag in ("--connect-to", "--resolve"):
                unit.connect_or_resolve_specs.append(eq_val)
                if tok_dyn and not opaque:
                    unit.opaque_denied_reasons.append(msg)
            return 1
        if idx + 1 < len(args):
            if flag in ("--connect-to", "--resolve"):
                unit.connect_or_resolve_specs.append(args[idx + 1])
                if (tok_dyn or (idx + 1) in dynamic_set) and not opaque:
                    unit.opaque_denied_reasons.append(msg)
            return 2
        return 1

    pref = _match_denied_prefix(flag)
    if pref is not None:
        label, opaque = pref
        msg = f"Disallowed curl option {flag!r} ({label})."
        unit.denied_reasons.append(msg)
        if opaque:
            unit.opaque_denied_reasons.append(msg)
        if has_eq:
            unit.connect_or_resolve_specs.append(eq_val)
            return 1
        if idx + 1 < len(args) and not args[idx + 1].startswith("-"):
            nxt = args[idx + 1]
            unit.connect_or_resolve_specs.append(nxt)
            return 1 if "://" in nxt else 2
        return 1

    if flag in LONG_BOOL_ROLES and not has_eq:
        _apply_bool_role(unit, LONG_BOOL_ROLES[flag])
        return 1

    if flag in LONG_VALUE_ROLES:
        role = LONG_VALUE_ROLES[flag]
        if has_eq:
            _record_role_value(unit, flag, role, eq_val, tok_dyn)
            return 1
        if idx + 1 >= len(args):
            unit.unknown_flags.append(
                f"Missing operand for curl option {flag!r}.")
            return 1
        val_dyn = (idx + 1) in dynamic_set
        _record_role_value(unit, flag, role, args[idx + 1], tok_dyn or val_dyn)
        return 2

    msg = f"Unrecognized curl option {tok!r}."
    unit.unknown_flags.append(msg)
    if tok_dyn:
        unit.opaque_denied_reasons.append(msg)
    return 1


def _record_short_value(
    ch: str,
    rest: str,
    args: Sequence[str],
    idx: int,
    is_dyn: bool,
    dyn_set: set[int],
    unit: CurlTransferUnit,
) -> int:
    """Consumes operand for a value-bearing short curl option; returns step."""
    v_spec = SHORT_VALUE_SPECS[ch]
    step = 1
    if rest:
        val, val_dyn = rest, is_dyn
    elif idx + 1 < len(args):
        val = str(args[idx + 1])
        val_dyn = is_dyn or (idx + 1) in dyn_set
        step = 2
    else:
        unit.unknown_flags.append(f"Missing operand for curl option '-{ch}'.")
        return 1
    if v_spec.always_denied:
        msg = f"Disallowed curl option '-{ch}' ({v_spec.role})."
        unit.denied_reasons.append(msg)
        if v_spec.globally_opaque:
            unit.opaque_denied_reasons.append(msg)
    else:
        _record_role_value(unit, f"-{ch}", v_spec.role, val, val_dyn)
    return step


def _consume_short_cluster(
    tok: str,
    args: Sequence[str],
    idx: int,
    unit: CurlTransferUnit,
    dyn_set: set[int],
    units: list[CurlTransferUnit],
) -> tuple[int, CurlTransferUnit]:
    """Consumes one `-...` short-option cluster; returns `(step, active_unit)`."""
    chars = tok[1:]
    for pos, ch in enumerate(chars):
        if ch == ":":
            units.append(unit)
            new_unit = CurlTransferUnit(index=len(units))
            if pos + 1 < len(chars):
                new_unit.unknown_flags.append(
                    f"Unsupported trailing chars after '-:' in {tok!r}.")
            return (1, new_unit)
        b_spec = SHORT_BOOL_SPECS.get(ch)
        if b_spec is not None:
            if b_spec.always_denied:
                unit.denied_reasons.append(
                    f"Disallowed curl short flag '-{ch}' ({b_spec.role}).")
            else:
                _apply_bool_role(unit, b_spec.role)
            continue
        if ch in SHORT_VALUE_SPECS:
            step = _record_short_value(
                ch, chars[pos + 1:], args, idx, idx in dyn_set, dyn_set, unit)
            return (step, unit)
        msg = f"Unrecognized curl short flag '-{ch}' in {tok!r}."
        unit.unknown_flags.append(msg)
        if idx in dyn_set:
            unit.opaque_denied_reasons.append(msg)
        return (1, unit)
    return (1, unit)


def tokenize_curl_units(
        args: Sequence[str],
        *,
        dynamic_indices: Collection[int] = (),
) -> tuple[CurlTransferUnit, ...]:
    """Splits `args` into per-`--next`/`-:` `CurlTransferUnit` records."""
    dyn_set = set(dynamic_indices)
    units: list[CurlTransferUnit] = []
    cur = CurlTransferUnit(index=0)
    idx = 0
    after_dd = False
    n = len(args)

    while idx < n:
        tok = str(args[idx])
        is_dyn = idx in dyn_set
        if after_dd or not tok.startswith("-") or tok == "-":
            cur.urls.append((tok, is_dyn))
            idx += 1
            continue
        if tok == "--":
            after_dd = True
            idx += 1
            continue
        if tok.lower() == "--next" or tok == "-:":
            units.append(cur)
            cur = CurlTransferUnit(index=len(units))
            idx += 1
            continue
        if tok.startswith("--"):
            if is_dyn and "=" not in tok:
                msg = f"Dynamic curl flag token {tok!r}; failing closed."
                cur.unknown_flags.append(msg)
                cur.opaque_denied_reasons.append(msg)
                idx += 1
                continue
            idx += _consume_long_option(tok, args, idx, cur, dyn_set)
            continue
        step, cur = _consume_short_cluster(tok, args, idx, cur, dyn_set, units)
        idx += step

    if not cur.is_empty() or not units:
        units.append(cur)
    return tuple(units)


__all__ = [
    "CurlTransferUnit",
    "tokenize_curl_units",
]
