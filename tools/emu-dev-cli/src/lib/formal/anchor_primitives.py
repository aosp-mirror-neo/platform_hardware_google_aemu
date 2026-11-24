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
"""Pure zero-I/O shared primitives, constants, and `FormalGateError`."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from enum import Enum
import re
from types import MappingProxyType
from typing import Final, Literal, TypeVar, get_args

from core.errors import EmuCliError, ExitCode
from lib.commit_provider_types import PathContainmentError
from lib.commit_tree_index import validate_relative_repo_path

__PURE_ZERO_IO__: Final[bool] = True

_T = TypeVar("_T")


class UnsetType(Enum):
    """Sentinel enum distinguishing omitted optional arguments from `None`."""

    TOKEN = 0


UNSET: Final[Literal[UnsetType.TOKEN]] = UnsetType.TOKEN

AnchorImageRole = Literal["pre", "post"]
DiffFileKind = Literal[
    "modified",
    "added",
    "deleted",
    "renamed",
    "copied",
    "binary",
]
DispositionKind = Literal[
    "anchored_proof",
    "approved_ring2_exemption",
    "degraded_boundary",
]
HunkRing = Literal["ring1", "ring2", "auxiliary"]
ProofMode = Literal[
    "state_transition_proof",
    "equivalence_proof",
    "not_state_mutating",
    "inconclusive_boundary",
    "stateless_fast_skip",
    "advisory_unverified",
]
RemapStatus = Literal[
    "mapped_exact_tokens",
    "mapped_identical",
    "mapped_shifted",
    "modified",
    "deleted",
    "unmapped_out_of_bounds",
]

VALID_IMAGE_ROLES: Final[frozenset[str]] = frozenset(get_args(AnchorImageRole))
VALID_DIFF_FILE_KINDS: Final[frozenset[str]] = frozenset(get_args(DiffFileKind))
VALID_DISPOSITION_KINDS: Final[frozenset[str]] = frozenset(
    get_args(DispositionKind))
VALID_HUNK_RINGS: Final[frozenset[str]] = frozenset(get_args(HunkRing))
VALID_REMAP_STATUSES: Final[frozenset[str]] = frozenset(get_args(RemapStatus))
SUCCESSFUL_REMAP_STATUSES: Final[frozenset[str]] = frozenset({
    "mapped_exact_tokens",
    "mapped_identical",
    "mapped_shifted",
})

# Lattice-meet precedence: DegradedBoundary > AnchoredProof(state_transition >
# equivalence) > ApprovedRing2Exemption(not_state_mutating) > fast_skip.
# `advisory_unverified` ranks highest so fail-closed checks never label a
# failing or unverified record as proven.
PROOF_MODE_PRECEDENCE: Final[Mapping[str, int]] = MappingProxyType({
    "stateless_fast_skip": 0,
    "not_state_mutating": 1,
    "equivalence_proof": 2,
    "state_transition_proof": 3,
    "inconclusive_boundary": 4,
    "advisory_unverified": 5,
})

_DRIVE_LETTER_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z]:")

# TODO(corakwue): Import `FormalGateError` unconditionally from `core.errors`
# once this stack rebases onto `goog/studio-main` `ag/43973652` (`CL 3a-1`).
try:
    from core.errors import FormalGateError  # type: ignore[attr-defined]
except ImportError:

    class FormalGateError(EmuCliError):  # type: ignore[no-redef]
        """Raised when a formal verification gate blocks an operation."""

        default_exit_code: int = int(ExitCode.FAILURE)
        default_error_code: str = "FORMAL_GATE_ERROR"


def require_int(value: object, *, label: str, minimum: int = 0) -> int:
    """Validates a non-bool integer bound `>= minimum`."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            f"Invalid {label}={value!r}: expected int >= {minimum}, "
            f"got {type(value).__name__}. Fix caller to pass an integer.")
    if value < minimum:
        raise ValueError(
            f"Invalid {label}={value!r}: expected int >= {minimum}. "
            f"Provide a value at least {minimum}.")
    return value


def require_bool(value: object, *, label: str) -> bool:
    """Validates that `value` is strictly a `bool`."""
    if not isinstance(value, bool):
        raise ValueError(
            f"Invalid {label}={value!r}: expected bool, "
            f"got {type(value).__name__}. Pass True or False explicitly.")
    return value


def require_str(value: object, *, label: str) -> str:
    """Validates that `value` is strictly a `str` (may be empty)."""
    if not isinstance(value, str):
        raise ValueError(
            f"Invalid {label}={value!r}: expected str, "
            f"got {type(value).__name__}. Pass an explicit string value.")
    return value


def require_nonempty_str(value: object, *, label: str) -> str:
    """Validates a non-empty string with at least one non-whitespace char."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(
            f"Invalid {label}={value!r}: expected a non-empty string. "
            f"Supply a concrete value for {label}.")
    return value


def normalize_relative_path(raw: str, *, label: str = "file_path") -> str:
    """Normalizes a repo-relative POSIX path without `..` or drive prefixes.

    Delegates core traversal normalization to the pure Layer-2
    `validate_relative_repo_path` helper and re-validates that stripping leading
    `./` segments does not expose a Windows drive letter (`./C:/foo.py`),
    guaranteeing idempotence (`f(f(p)) == f(p)`).
    """
    if not isinstance(raw, str):
        raise ValueError(
            f"Invalid {label}={raw!r}: expected non-empty relative path str, "
            f"got {type(raw).__name__}.")
    try:
        normalized = validate_relative_repo_path(raw)
    except PathContainmentError as exc:
        raise ValueError(f"Invalid {label}={raw!r}: {exc.message}") from exc
    # Guard after stripping `./` segments so `./C:/win.py` cannot slip past.
    if _DRIVE_LETTER_RE.match(normalized):
        raise ValueError(
            f"Invalid {label}={raw!r}: path must be repository-relative, "
            f"not Windows drive-prefixed ({normalized!r}).")
    return normalized


def normalize_path_map(
    raw: Mapping[str, _T],
    *,
    label: str,
) -> dict[str, _T]:
    """Normalizes mapping keys via `normalize_relative_path`, failing on dupes.

    Raises `ValueError` when distinct input keys collapse to the same
    normalized POSIX path (for example `'src/a.py'` and `'./src//a.py'`).
    """
    out: dict[str, _T] = {}
    for raw_key, value in raw.items():
        norm_key = normalize_relative_path(raw_key, label=label)
        if norm_key in out:
            raise ValueError(
                f"Duplicate normalized key {norm_key!r} in {label} "
                f"(colliding key: {raw_key!r}).")
        out[norm_key] = value
    return out


def normalize_line_tuple(lines: Iterable[int], *,
                         label: str) -> tuple[int, ...]:
    """Returns sorted unique 1-based line numbers from `lines`."""
    out: set[int] = set()
    for item in lines:
        out.add(require_int(item, label=label, minimum=1))
    return tuple(sorted(out))


def split_blob_lines(text: str) -> tuple[str, ...]:
    """Splits text strictly on `\\n` (after `\\r\\n` -> `\\n`).

    Unlike `str.splitlines()`, this never splits on Unicode separators such as
    `\\u2028`, `\\u2029`, `\\x0c`, or `\\x85`, keeping exact Git line numbering.
    """
    if not text:
        return ()
    normalized = text.replace("\r\n", "\n")
    parts = normalized.split("\n")
    if normalized.endswith("\n"):
        parts.pop()
    return tuple(parts)


__all__ = [
    "AnchorImageRole",
    "DiffFileKind",
    "DispositionKind",
    "FormalGateError",
    "HunkRing",
    "PROOF_MODE_PRECEDENCE",
    "ProofMode",
    "RemapStatus",
    "SUCCESSFUL_REMAP_STATUSES",
    "UNSET",
    "UnsetType",
    "VALID_DIFF_FILE_KINDS",
    "VALID_DISPOSITION_KINDS",
    "VALID_HUNK_RINGS",
    "VALID_IMAGE_ROLES",
    "VALID_REMAP_STATUSES",
    "normalize_line_tuple",
    "normalize_path_map",
    "normalize_relative_path",
    "require_bool",
    "require_int",
    "require_nonempty_str",
    "require_str",
    "split_blob_lines",
]
