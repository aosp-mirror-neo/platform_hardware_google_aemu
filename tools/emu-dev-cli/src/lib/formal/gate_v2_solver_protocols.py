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
"""Pure zero-I/O context DTO, `B1` probe/lookup types, and solver protocols."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Final, Protocol, runtime_checkable

from lib.commit_provider_types import DEFAULT_MAX_BLOB_BYTES
from lib.dependency_graph import MAX_DEP_HOPS, MAX_PACKAGE_SIBLINGS
from lib.formal.anchor_primitives import (
    FormalGateError,
    normalize_relative_path,
    require_bool,
    require_int,
)
from lib.formal.gate_v2_artifact_types import (
    LeanProofArtifact,
    SmtProofArtifact,
    SolverDispatchResult,
    TlcProofArtifact,
)
from lib.formal.gate_v2_coordinator_primitives import (
    DEFAULT_ENGINES_ORDER,
    freeze_string_tuple,
    validate_text_no_nul,
)
from lib.formal.receipt_primitives import (
    DEFAULT_RECEIPT_MAX_BYTES,
    FormalEngine,
    normalize_engine,
)
from lib.formal.receipt_provenance_types import AuthoringFileProvenance
from lib.formal.receipt_result_types import ReceiptValidationResult
from lib.formal.receipt_types import AuthoringFileReceipt
from lib.formal.receipt_validator import ReceiptSoundnessValidator

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "commands",
    "workflows",
    "lib.formal.upload_gate",
)

SECURITY_SOLVER_CODES: Final[frozenset[str]] = frozenset({
    "SCRATCH_SYMLINK_REJECTED",
    "INVALID_SOLVER_ARTIFACT_NAME",
})


def is_timeout_error(exc: FormalGateError) -> bool:
    """Returns True when `exc` indicates a solver execution timeout."""
    msg = (exc.message or "").lower()
    code = (exc.error_code or "").lower()
    if ("timed_out=true" in msg or "timed out" in msg or "timeout" in msg
            or "timeout" in code):
        return True
    return bool((exc.details or {}).get("timed_out"))


@dataclass(frozen=True)
class EnclosingFileContext:
    """Deep-frozen enclosing file snapshot from `CommitFileProvider`."""

    __hash__ = None  # type: ignore[assignment]

    file_path: str
    old_path: str | None = None
    is_file_deletion: bool = False
    pre_blob_text: str | None = None
    post_blob_text: str | None = None
    line_windows: tuple[tuple[int, int], ...] = ()
    excerpt: str = ""
    companion_headers: Mapping[str, str] = field(
        default_factory=lambda: MappingProxyType({}))
    truncated: bool = False
    hydration_warnings: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        clean_fp = normalize_relative_path(self.file_path, label="file_path")
        clean_old = (normalize_relative_path(self.old_path, label="old_path")
                     if self.old_path is not None else None)
        for text_attr in ("pre_blob_text", "post_blob_text"):
            raw_blob = getattr(self, text_attr)
            if raw_blob is not None and not isinstance(raw_blob, str):
                raise ValueError(
                    f"Invalid {text_attr}: expected str or None, got "
                    f"{type(raw_blob).__name__}.")
        if (isinstance(self.line_windows, (str, bytes, bytearray, Mapping))
                or not isinstance(self.line_windows, Iterable)):
            raise ValueError(
                "Invalid line_windows: expected sequence of (start, end) "
                "2-tuples.")
        windows: list[tuple[int, int]] = []
        for pair in self.line_windows:
            if (isinstance(pair, (str, bytes, bytearray, Mapping))
                    or not isinstance(pair, Sequence) or len(pair) != 2):
                raise ValueError(
                    f"Invalid line_windows entry {pair!r}: expected 2-tuple "
                    "(start, end).")
            lo = require_int(pair[0], label="line_window_start", minimum=1)
            hi = require_int(pair[1], label="line_window_end", minimum=lo)
            windows.append((lo, hi))
        if not isinstance(self.companion_headers, Mapping):
            raise ValueError("companion_headers must be a mapping.")
        hdrs = MappingProxyType({
            normalize_relative_path(k, label="companion_header"):
            validate_text_no_nul(v, label="companion_header_text")
            for k, v in sorted(self.companion_headers.items())
        })
        object.__setattr__(self, "file_path", clean_fp)
        object.__setattr__(self, "old_path", clean_old)
        object.__setattr__(
            self, "is_file_deletion",
            require_bool(self.is_file_deletion, label="is_file_deletion"))
        object.__setattr__(self, "truncated",
                           require_bool(self.truncated, label="truncated"))
        object.__setattr__(self, "line_windows", tuple(windows))
        object.__setattr__(self, "excerpt",
                           validate_text_no_nul(self.excerpt, label="excerpt"))
        object.__setattr__(self, "companion_headers", hdrs)
        object.__setattr__(
            self, "hydration_warnings",
            freeze_string_tuple(self.hydration_warnings,
                                label="hydration_warnings"))


@dataclass(frozen=True)
class B1ProbeOptions:
    """Shared probe configuration for `resolve_b1_authoring_receipt`/batch."""

    validator: ReceiptSoundnessValidator | None = None
    engines: tuple[FormalEngine, ...] = DEFAULT_ENGINES_ORDER
    max_bytes: int = DEFAULT_RECEIPT_MAX_BYTES
    max_hops: int | None = None
    max_package_siblings: int | None = None
    max_blob_bytes: int | None = None
    trust_cached_scope_audit: bool = False
    propagate_symlink_errors: bool = True

    def __post_init__(self) -> None:
        if (self.validator is not None
                and not isinstance(self.validator, ReceiptSoundnessValidator)):
            raise ValueError(
                "validator must be ReceiptSoundnessValidator or None.")
        if (isinstance(self.engines, (str, bytes, bytearray, Mapping))
                or not isinstance(self.engines, Iterable)):
            raise ValueError("engines must be a sequence of engine names.")
        eng_tuple = tuple(
            normalize_engine(e, label="engines") for e in self.engines)
        object.__setattr__(self, "engines", eng_tuple)
        object.__setattr__(
            self, "max_bytes",
            require_int(self.max_bytes, label="max_bytes", minimum=1))
        if self.max_hops is not None:
            object.__setattr__(
                self, "max_hops",
                require_int(self.max_hops, label="max_hops", minimum=0))
        if self.max_package_siblings is not None:
            object.__setattr__(
                self, "max_package_siblings",
                require_int(self.max_package_siblings,
                            label="max_package_siblings",
                            minimum=1))
        if self.max_blob_bytes is not None:
            object.__setattr__(
                self, "max_blob_bytes",
                require_int(self.max_blob_bytes,
                            label="max_blob_bytes",
                            minimum=1))
        object.__setattr__(
            self, "trust_cached_scope_audit",
            require_bool(self.trust_cached_scope_audit,
                         label="trust_cached_scope_audit"))
        object.__setattr__(
            self, "propagate_symlink_errors",
            require_bool(self.propagate_symlink_errors,
                         label="propagate_symlink_errors"))

    @property
    def effective_max_hops(self) -> int:
        """Resolves `max_hops` from explicit override, validator, or default."""
        if self.max_hops is not None:
            return self.max_hops
        if self.validator is not None:
            return self.validator.max_hops
        return MAX_DEP_HOPS

    @property
    def effective_max_package_siblings(self) -> int:
        """Resolves `max_package_siblings` consistently with `validator`."""
        if self.max_package_siblings is not None:
            return self.max_package_siblings
        if self.validator is not None:
            return self.validator.max_package_siblings
        return MAX_PACKAGE_SIBLINGS

    @property
    def effective_max_blob_bytes(self) -> int:
        """Resolves `max_blob_bytes` consistently with `validator`."""
        if self.max_blob_bytes is not None:
            return self.max_blob_bytes
        if self.validator is not None:
            return self.validator.max_blob_bytes
        return DEFAULT_MAX_BLOB_BYTES

    def resolve_validator(self) -> ReceiptSoundnessValidator:
        """Returns injected `validator` or constructs one matching bounds."""
        if self.validator is not None:
            return self.validator
        return ReceiptSoundnessValidator(
            max_hops=self.effective_max_hops,
            max_package_siblings=self.effective_max_package_siblings,
            max_blob_bytes=self.effective_max_blob_bytes,
        )


@dataclass(frozen=True)
class B1LookupResult:
    """Outcome of probing `B1` authoring file receipt cache for one file."""

    __hash__ = None  # type: ignore[assignment]

    file_path: str
    hit: bool
    authoring_receipt: AuthoringFileReceipt | None = None
    provenance: AuthoringFileProvenance | None = None
    validation_result: ReceiptValidationResult | None = None
    requires_stage2_scope_audit: bool = False
    reject_reasons: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        fp = normalize_relative_path(self.file_path, label="file_path")
        is_hit = require_bool(self.hit, label="hit")
        req_s2 = require_bool(self.requires_stage2_scope_audit,
                              label="requires_stage2_scope_audit")
        if is_hit and (self.authoring_receipt is None
                       or self.provenance is None):
            raise ValueError(
                "B1LookupResult(hit=True) requires authoring_receipt and "
                "provenance.")
        reasons = freeze_string_tuple(self.reject_reasons,
                                      label="reject_reasons")
        object.__setattr__(self, "file_path", fp)
        object.__setattr__(self, "hit", is_hit)
        object.__setattr__(self, "requires_stage2_scope_audit", req_s2)
        object.__setattr__(self, "reject_reasons", reasons)


@runtime_checkable
class LeanSolverProtocol(Protocol):
    """Pluggable Lean 4 solver backend decoupled from unmerged `CL 3b-2`."""

    def verify_lean(
        self,
        artifact: LeanProofArtifact,
        *,
        timeout_sec: float,
        scratch_dir: str | None = None,
    ) -> SolverDispatchResult:
        """Verifies a `LeanProofArtifact` under bounded `timeout_sec`."""


@runtime_checkable
class TlcSolverProtocol(Protocol):
    """Pluggable TLA+ TLC differential solver interface."""

    def verify_tlc(
        self,
        artifact: TlcProofArtifact,
        *,
        timeout_sec: float,
        scratch_dir: str | None = None,
    ) -> SolverDispatchResult:
        """Verifies a `TlcProofArtifact` under bounded `timeout_sec`."""


@runtime_checkable
class SmtSolverProtocol(Protocol):
    """Pluggable SMT-LIB2 / Z3 solver interface."""

    def verify_smt(
        self,
        artifact: SmtProofArtifact,
        *,
        timeout_sec: float,
    ) -> SolverDispatchResult:
        """Verifies an `SmtProofArtifact` under bounded `timeout_sec`."""


__all__ = [
    "B1LookupResult",
    "B1ProbeOptions",
    "EnclosingFileContext",
    "LeanSolverProtocol",
    "SECURITY_SOLVER_CODES",
    "SmtSolverProtocol",
    "TlcSolverProtocol",
    "is_timeout_error",
]
