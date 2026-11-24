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
"""Pure zero-I/O immutability and scalar validation helpers for normalizers."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from types import MappingProxyType
from typing import Final

from core.errors import FormalGateError

__PURE_ZERO_IO__: Final[bool] = True

EMPTY_STR_MAP: Final[Mapping[str, str]] = MappingProxyType({})


def require_non_bool_int(value: object, *, label: str, minimum: int = 0) -> int:
    """Validates a non-bool integer `>= minimum` with actionable errors."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(
            f"Invalid {label}={value!r}: expected int >= {minimum}, got "
            f"{type(value).__name__}. Pass a plain integer for {label}.")
    if value < minimum:
        raise ValueError(
            f"Invalid {label}={value!r}: expected int >= {minimum}. "
            f"Supply a value of at least {minimum}.")
    return value


def _collect_strs(raw: Iterable[str], *, label: str) -> list[str]:
    if isinstance(raw, (str, bytes, bytearray)):
        raise TypeError(f"Invalid {label}: expected iterable of str, got "
                        f"{type(raw).__name__}.")
    items: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise TypeError(f"Invalid element in {label}: expected str, got "
                            f"{type(item).__name__}.")
        items.append(item)
    return items


def freeze_str_set(raw: Iterable[str], *, label: str) -> frozenset[str]:
    """Deep-freezes a string iterable into `frozenset`, rejecting bare str."""
    return frozenset(_collect_strs(raw, label=label))


def freeze_str_tuple(raw: Iterable[str], *, label: str) -> tuple[str, ...]:
    """Deep-freezes a string iterable into `tuple`, rejecting bare str."""
    return tuple(_collect_strs(raw, label=label))


def freeze_str_mapping(raw: Mapping[str, str]) -> Mapping[str, str]:
    """Deep-freezes a string-to-string mapping into `MappingProxyType`."""
    if not isinstance(raw, Mapping):
        raise TypeError(
            f"Expected Mapping[str, str], got {type(raw).__name__}. "
            "Pass a dict or MappingProxyType.")
    return MappingProxyType({str(k): str(v) for k, v in raw.items()})


def freeze_binding_triples(
    raw: Iterable[tuple[str, str, str]],
    *,
    label: str,
) -> tuple[tuple[str, str, str], ...]:
    """Validates and sorts `(module, symbol, alias)` binding triples."""
    if isinstance(raw, (str, bytes, bytearray)):
        raise TypeError(f"Invalid {label}: expected sequence of 3-tuples.")
    triples: list[tuple[str, str, str]] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, (tuple, list)):
            raise TypeError(
                f"Invalid element {label}[{idx}]={item!r}: expected 3-tuple of "
                f"str, got {type(item).__name__}.")
        if len(item) != 3:
            raise ValueError(
                f"Invalid element {label}[{idx}]={item!r}: expected 3-tuple of "
                f"str, got length {len(item)}.")
        a, b, c = item
        if not (isinstance(a, str) and isinstance(b, str) and
                isinstance(c, str)):
            raise TypeError(
                f"Invalid element {label}[{idx}]={item!r}: expected "
                "(str, str, str) triple.")
        triples.append((a, b, c))
    return tuple(sorted(triples))


def resolve_delta_set(
    raw: Iterable[str] | None,
    expected: frozenset[str],
    *,
    label: str,
) -> frozenset[str]:
    """Derives or validates an explicit module-set delta (`post - pre`)."""
    if raw is None:
        return expected
    frozen = freeze_str_set(raw, label=label)
    if frozen != expected:
        raise FormalGateError(
            f"Contradictory {label}={sorted(frozen)} vs expected "
            f"{sorted(expected)}.",
            error_code="INVALID_IMPORT_DELTA_SUMMARY",
            remediation=f"Omit {label} or pass the exact module set delta.",
        )
    return frozen


def freeze_aligned_pairs(
    raw_pairs: Sequence[object],) -> tuple[tuple[int, int], ...]:
    """Validates and freezes monotonic 1-based `(origin, candidate)` pairs."""
    if isinstance(raw_pairs, (str, bytes)):
        raise TypeError("aligned_token_line_pairs must be a sequence of pairs.")
    out: list[tuple[int, int]] = []
    prev_o, prev_c = 0, 0
    for idx, item in enumerate(raw_pairs):
        if hasattr(item, "origin_line") and hasattr(item, "candidate_line"):
            o_ln = require_non_bool_int(
                getattr(item, "origin_line"),
                label=f"aligned_token_line_pairs[{idx}][0]",
                minimum=1,
            )
            c_ln = require_non_bool_int(
                getattr(item, "candidate_line"),
                label=f"aligned_token_line_pairs[{idx}][1]",
                minimum=1,
            )
        elif isinstance(item, (tuple, list)) and len(item) == 2:
            o_ln = require_non_bool_int(
                item[0], label=f"aligned_token_line_pairs[{idx}][0]", minimum=1)
            c_ln = require_non_bool_int(
                item[1], label=f"aligned_token_line_pairs[{idx}][1]", minimum=1)
        else:
            raise FormalGateError(
                f"Invalid aligned_token_line_pairs[{idx}]={item!r}: expected "
                "2-tuple of 1-based line numbers.",
                error_code="INVALID_TOKEN_LINE_PAIR",
                remediation="Emit (origin_line, candidate_line) 1-based pairs.",
            )
        if o_ln < prev_o or c_ln < prev_c:
            raise FormalGateError(
                f"Non-monotonic pair [{idx}]={(o_ln, c_ln)} follows "
                f"{(prev_o, prev_c)}.",
                error_code="NON_MONOTONIC_TOKEN_PAIRS",
                remediation="Sort line pairs in monotonic program order.",
            )
        out.append((o_ln, c_ln))
        prev_o, prev_c = o_ln, c_ln
    return tuple(out)


__all__ = (
    "EMPTY_STR_MAP",
    "freeze_aligned_pairs",
    "freeze_binding_triples",
    "freeze_str_mapping",
    "freeze_str_set",
    "freeze_str_tuple",
    "require_non_bool_int",
    "resolve_delta_set",
)
