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
"""Pure zero-I/O shared constants, enums, and freezing helpers for state scan."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import hashlib
import re
from types import MappingProxyType
from typing import Final, Literal, TypeVar, get_args

from lib.formal.anchor_primitives import (
    normalize_relative_path,
    require_int,
    require_nonempty_str,
    require_str,
    split_blob_lines,
)

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "lib.formal.gate_v2_coordinator",
    "lib.formal.receipt_schema",
    "lib.formal.receipt_store",
    "lib.formal.state_surface",
    "lib.formal.upload_gate",
)

SCHEMA_VERSION: Final[str] = "1.0"
SUPPORTED_SCHEMA_VERSIONS: Final[frozenset[str]] = frozenset({SCHEMA_VERSION})
DEFAULT_MIN_SUBSYSTEMS: Final[int] = 1
CONTRACT_MIN_SUBSYSTEMS: Final[int] = 3
DEFAULT_MAX_SUBSYSTEMS: Final[int] = 8

SLOPCHART_URL_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<![^\s(<\"'\[])"
    r"https?://(?:slopdoc\.corp\.google\.com|slopdoc)/c/"
    r"(?:[A-Za-z0-9_-](?:(?!\.\.)[A-Za-z0-9_.-])*[A-Za-z0-9_-]|[A-Za-z0-9_-])"
    r"(?=$|[\s),;:!?>\"'\]*]|\.(?=$|[\s),;:!?>\"'\]*]))")
_LEADING_DOT_SLASH_RE: Final[re.Pattern[str]] = re.compile(r"^(?:\./+)+")
_URL_SCHEME_RE: Final[re.Pattern[str]] = re.compile(
    r"^[A-Za-z][A-Za-z0-9+.-]*://")
_DRIVE_LETTER_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z]:")

StateScanSeverity = Literal["P0", "P1", "P2"]
StateCarrierCategory = Literal[
    "explicit_state_machine",
    "implicit_composite_state",
    "cross_boundary_lifecycle",
]
ScanDisposition = Literal["confirmed", "excluded_guarded", "deferred"]
ViolationSeverity = Literal["error", "warning"]
ReportSourceFormat = Literal["report", "json", "markdown"]

VALID_SEVERITIES: Final[frozenset[str]] = frozenset(get_args(StateScanSeverity))
VALID_CARRIER_CATEGORIES: Final[frozenset[str]] = frozenset(
    get_args(StateCarrierCategory))
VALID_SCAN_DISPOSITIONS: Final[frozenset[str]] = frozenset(
    get_args(ScanDisposition))
VALID_VIOLATION_SEVERITIES: Final[frozenset[str]] = frozenset(
    get_args(ViolationSeverity))
VALID_SOURCE_FORMATS: Final[frozenset[str]] = frozenset(
    get_args(ReportSourceFormat))

SEVERITY_LABELS: Final[Mapping[str, str]] = MappingProxyType({
    "P0": "P0 Critical",
    "P1": "P1 High",
    "P2": "P2 Medium",
})

_SEVERITY_ALIASES: Final[Mapping[str, StateScanSeverity]] = MappingProxyType({
    "p0": "P0",
    "p0 critical": "P0",
    "p1": "P1",
    "p1 high": "P1",
    "p2": "P2",
    "p2 medium": "P2",
})
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_T = TypeVar("_T")


def has_unsafe_posix_path_chars(raw: str) -> bool:
    """Returns True for schemes, leading `/`, drive prefixes, `\\`, control."""
    stripped_rel = _LEADING_DOT_SLASH_RE.sub("", raw)
    return bool("\\" in raw or raw.startswith("/") or raw.endswith("/") or
                any(c in raw for c in "\r\n\x00") or "://" in raw or
                _URL_SCHEME_RE.match(raw) or
                _URL_SCHEME_RE.match(stripped_rel) or
                _DRIVE_LETTER_RE.match(raw) or
                _DRIVE_LETTER_RE.match(stripped_rel))


def normalize_strict_posix_path(raw: object, *, label: str) -> str:
    """Validates a strict repo-relative POSIX path without schemes or `\\`."""
    text = require_nonempty_str(raw, label=label)
    if text != text.strip():
        raise ValueError(
            f"Invalid {label}={raw!r}: unexpected leading/trailing whitespace.")
    if has_unsafe_posix_path_chars(text):
        raise ValueError(
            f"Invalid {label}={raw!r}: expected repo-relative POSIX file path "
            "without URL scheme, drive letter, backslash, or trailing '/'.")
    return normalize_relative_path(text, label=label)


def strip_mermaid_comment(line: str) -> str:
    """Removes a trailing `%%` Mermaid comment outside double quotes."""
    in_quotes = False
    i = 0
    while i < len(line):
        ch = line[i]
        if ch == '"':
            in_quotes = not in_quotes
        elif not in_quotes and line[i:i + 2] == "%%":
            return line[:i]
        i += 1
    return line


def iter_mermaid_body_lines(
    body_lines: tuple[str, ...],
    start_line: int,
) -> list[tuple[int, str]]:
    """Yields `(lineno, stripped)` skipping frontmatter and `%%` directives."""
    out: list[tuple[int, str]] = []
    in_frontmatter = False
    in_directive = False
    seen_nonblank = False
    for offset, raw in enumerate(body_lines):
        lineno = start_line + offset
        s = raw.strip()
        if not s:
            continue
        if not seen_nonblank:
            seen_nonblank = True
            if s == "---":
                in_frontmatter = True
                continue
        if in_frontmatter:
            if s == "---":
                in_frontmatter = False
            continue
        while True:
            if in_directive:
                end_idx = s.find("}%%")
                if end_idx == -1:
                    s = ""
                    break
                in_directive = False
                s = s[end_idx + 3:].lstrip()
            elif s.startswith("%%{"):
                end_idx = s.find("}%%", 3)
                if end_idx == -1:
                    in_directive = True
                    s = ""
                    break
                s = s[end_idx + 3:].lstrip()
            else:
                break
        if not s or s.startswith("%%"):
            continue
        out.append((lineno, s))
    return out


def normalize_severity(raw: object,
                       *,
                       label: str = "severity") -> StateScanSeverity:
    """Normalizes `'P0'`..`'P2'` or `'P0 Critical'`/`'P1 High'`/`'P2 Medium'`."""
    text = require_nonempty_str(raw, label=label)
    collapsed = " ".join(text.strip().lower().split())
    mapped = _SEVERITY_ALIASES.get(collapsed)
    if mapped is None:
        raise ValueError(
            f"Invalid {label}={raw!r}: expected one of 'P0', 'P1', 'P2' "
            "(or 'P0 Critical', 'P1 High', 'P2 Medium').")
    return mapped


def require_optional_sha256(raw: object, *, label: str) -> str:
    """Validates an optional lowercase 64-hex SHA-256 digest string."""
    text = require_str(raw, label=label).strip()
    if text and not _SHA256_RE.fullmatch(text):
        raise ValueError(
            f"Invalid {label}={raw!r}: expected empty string or 64 lowercase "
            "hex characters (compute with compute_text_sha256).")
    return text


def compute_text_sha256(text: str) -> str:
    """Returns lowercase SHA-256 hex of LF-normalized UTF-8 `text`."""
    checked = require_str(text, label="text")
    normalized = checked.replace("\r\n", "\n")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def compute_span_sha256(text: str, start_line: int, end_line: int) -> str:
    """Returns lowercase SHA-256 hex of a 1-based inclusive line slice."""
    checked = require_str(text, label="text")
    start = require_int(start_line, label="start_line", minimum=1)
    end = require_int(end_line, label="end_line", minimum=1)
    if end < start:
        raise ValueError(
            f"Invalid span [{start}, {end}]: end_line must be >= start_line.")
    lines = split_blob_lines(checked)
    if end > len(lines):
        raise ValueError(
            f"Span [{start}, {end}] exceeds line count {len(lines)}.")
    window = "\n".join(lines[start - 1:end])
    return hashlib.sha256(window.encode("utf-8")).hexdigest()


def freeze_str_tuple(items: object, *, label: str) -> tuple[str, ...]:
    """Freezes an iterable of non-empty strings (rejecting bare scalars)."""
    if isinstance(items, (str, bytes, bytearray, Mapping)):
        raise ValueError(f"Invalid {label}: expected sequence/iterable of str, "
                         f"got {type(items).__name__}.")
    if not isinstance(items, Iterable):
        raise ValueError(f"Invalid {label}: expected iterable of str, "
                         f"got {type(items).__name__}.")
    return tuple(
        require_nonempty_str(elem, label=f"{label}[{idx}]").strip()
        for idx, elem in enumerate(items))


def freeze_typed_tuple(
    items: object,
    expected_type: type[_T],
    *,
    label: str,
) -> tuple[_T, ...]:
    """Freezes an iterable while rejecting bare scalars and mappings."""
    if isinstance(items, (str, bytes, bytearray, Mapping)):
        raise ValueError(
            f"Invalid {label}: expected sequence of {expected_type.__name__}, "
            f"got {type(items).__name__}.")
    if not isinstance(items, Iterable):
        raise ValueError(
            f"Invalid {label}: expected iterable of {expected_type.__name__}, "
            f"got {type(items).__name__}.")
    frozen: list[_T] = []
    for idx, elem in enumerate(items):
        if not isinstance(elem, expected_type):
            raise ValueError(
                f"Invalid {label}[{idx}]={elem!r}: expected "
                f"{expected_type.__name__}, got {type(elem).__name__}.")
        frozen.append(elem)
    return tuple(frozen)


def normalize_package_paths(paths: object, *, label: str) -> tuple[str, ...]:
    """Normalizes unique repo-relative POSIX paths, failing on collisions."""
    raw_items = freeze_str_tuple(paths, label=label)
    seen: set[str] = set()
    out: list[str] = []
    for raw in raw_items:
        norm = normalize_strict_posix_path(raw, label=label)
        if norm in seen:
            raise ValueError(f"Duplicate normalized path {norm!r} in {label} "
                             f"(colliding value: {raw!r}).")
        seen.add(norm)
        out.append(norm)
    return tuple(out)


def freeze_radar_counts(raw: object) -> Mapping[str, Mapping[str, int]]:
    """Deep-freezes `package_id -> {'P0': int, 'P1': int, 'P2': int}`."""
    if not isinstance(raw, Mapping):
        raise ValueError(f"Invalid radar_counts: expected mapping, got "
                         f"{type(raw).__name__}.")
    outer: dict[str, Mapping[str, int]] = {}
    for raw_pkg, inner_map in raw.items():
        pkg_id = require_nonempty_str(raw_pkg, label="radar_counts key").strip()
        if pkg_id in outer:
            raise ValueError(
                f"Duplicate normalized radar_counts key {pkg_id!r}.")
        if not isinstance(inner_map, Mapping):
            raise ValueError(
                f"Invalid radar_counts[{pkg_id!r}]: expected mapping, "
                f"got {type(inner_map).__name__}.")
        frozen_inner: dict[str, int] = {}
        for raw_sev, count in inner_map.items():
            sev = normalize_severity(raw_sev,
                                     label=f"radar_counts[{pkg_id!r}] severity")
            if sev in frozen_inner:
                raise ValueError(f"Duplicate severity key {sev!r} in "
                                 f"radar_counts[{pkg_id!r}].")
            frozen_inner[sev] = require_int(
                count, label=f"radar_counts[{pkg_id!r}][{sev!r}]", minimum=0)
        outer[pkg_id] = MappingProxyType(frozen_inner)
    return MappingProxyType(outer)


def freeze_str_metadata(raw: object, *, label: str) -> Mapping[str, str]:
    """Deep-freezes a string-to-string mapping without coercions."""
    if not isinstance(raw, Mapping):
        raise ValueError(
            f"Invalid {label}: expected mapping, got {type(raw).__name__}.")
    out: dict[str, str] = {}
    for k, v in raw.items():
        key = require_nonempty_str(k, label=f"{label} key").strip()
        if key in out:
            raise ValueError(f"Duplicate normalized key {key!r} in {label}.")
        out[key] = require_str(v, label=f"{label}[{key!r}]")
    return MappingProxyType(out)


def slugify_subsystem_label(label: str) -> str:
    """Produces a compact normalized lookup key for matching labels."""
    return " ".join(label.strip().lower().split())


__all__ = [
    "CONTRACT_MIN_SUBSYSTEMS",
    "DEFAULT_MAX_SUBSYSTEMS",
    "DEFAULT_MIN_SUBSYSTEMS",
    "ReportSourceFormat",
    "SCHEMA_VERSION",
    "SEVERITY_LABELS",
    "SLOPCHART_URL_RE",
    "SUPPORTED_SCHEMA_VERSIONS",
    "ScanDisposition",
    "StateCarrierCategory",
    "StateScanSeverity",
    "VALID_CARRIER_CATEGORIES",
    "VALID_SCAN_DISPOSITIONS",
    "VALID_SEVERITIES",
    "VALID_SOURCE_FORMATS",
    "VALID_VIOLATION_SEVERITIES",
    "ViolationSeverity",
    "compute_span_sha256",
    "compute_text_sha256",
    "freeze_radar_counts",
    "freeze_str_metadata",
    "freeze_str_tuple",
    "freeze_typed_tuple",
    "has_unsafe_posix_path_chars",
    "iter_mermaid_body_lines",
    "normalize_package_paths",
    "normalize_severity",
    "normalize_strict_posix_path",
    "require_optional_sha256",
    "slugify_subsystem_label",
    "strip_mermaid_comment",
]
