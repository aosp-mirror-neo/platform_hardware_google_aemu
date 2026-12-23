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
"""Pure zero-I/O frozen DTO dataclasses and manifest factory for toolchains."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Any, Final, Literal

from lib.formal.toolchain_types import (
    DEFAULT_DOWNLOAD_CHUNK_BYTES, DEFAULT_DOWNLOAD_TIMEOUT_SEC,
    DEFAULT_GCS_BUCKET, DEFAULT_GCS_HOST, DEFAULT_LEAN_SHA256_BY_PLATFORM,
    DEFAULT_LEAN_VERSION, DEFAULT_MAX_ARCHIVE_BYTES,
    DEFAULT_MAX_ARCHIVE_ENTRIES, DEFAULT_MAX_ENTRY_BYTES,
    DEFAULT_MAX_ERROR_BODY_BYTES, DEFAULT_MAX_EXTRACT_BYTES,
    DEFAULT_MAX_TLA2TOOLS_BYTES, DEFAULT_MAX_TOKEN_ATTEMPTS,
    DEFAULT_TLA2TOOLS_MAX_CLASSFILE, DEFAULT_TLA2TOOLS_OBJECT,
    DEFAULT_TLA2TOOLS_SHA256, DEFAULT_TLA2TOOLS_VERSION, LEAN_PLATFORMS,
    MIN_CLASSFILE_MAJOR, ResolutionSource, ToolchainError,
    ToolchainIntegrityError, validate_bool, validate_bucket_name,
    validate_gcs_object_path, validate_host_name, validate_platform_tag,
    validate_positive_float, validate_positive_int, validate_sha256_hex,
    validate_str_iterable, validate_token_name)

__PURE_ZERO_IO__: Final[bool] = True


class _LeanPinsDefault(Enum):
    """Sentinel selecting default Lean pins for `DEFAULT_LEAN_VERSION`."""

    USE_DEFAULT = "use_default"


_USE_DEFAULT_LEAN_PINS: Final[Literal[
    _LeanPinsDefault.USE_DEFAULT]] = _LeanPinsDefault.USE_DEFAULT


@dataclass(frozen=True)
class HostPlatform:
    """Normalized host platform descriptor driving JDK, Lean, and Z3 probes."""

    lean_tag: str
    jdk_subdirs: tuple[str, ...]
    is_windows: bool = False
    is_macos: bool = False
    exe_suffix: str = ""
    z3_lib_names: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        tag = validate_platform_tag(self.lean_tag, label="lean_tag")
        object.__setattr__(self, "lean_tag", tag)
        raw_subdirs = validate_str_iterable(self.jdk_subdirs, "jdk_subdirs")
        if not raw_subdirs:
            raise ToolchainError("jdk_subdirs must be non-empty.")
        subdirs = tuple(
            validate_platform_tag(s, label="jdk_subdirs entry")
            for s in raw_subdirs)
        object.__setattr__(self, "jdk_subdirs", subdirs)
        object.__setattr__(self, "is_windows",
                           validate_bool(self.is_windows, "is_windows"))
        object.__setattr__(self, "is_macos",
                           validate_bool(self.is_macos, "is_macos"))
        if not isinstance(self.exe_suffix, str):
            raise ToolchainError("exe_suffix must be a str.")
        object.__setattr__(
            self, "z3_lib_names",
            validate_str_iterable(self.z3_lib_names, "z3_lib_names"))


@dataclass(frozen=True)
class ArtifactSpec:
    """Pinned or unpinned descriptor for a single GCS toolchain artifact."""

    name: str
    version: str
    bucket: str
    object_path: str
    sha256: str | None = None
    max_bytes: int = DEFAULT_MAX_ARCHIVE_BYTES
    is_archive: bool = False
    expected_classfile_max: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", validate_token_name(self.name, "name"))
        object.__setattr__(self, "version",
                           validate_token_name(self.version, "version"))
        object.__setattr__(self, "bucket", validate_bucket_name(self.bucket))
        object.__setattr__(self, "object_path",
                           validate_gcs_object_path(self.object_path))
        if self.sha256 is not None:
            digest = validate_sha256_hex(self.sha256,
                                         label=f"{self.name}.sha256")
            object.__setattr__(self, "sha256", digest)
        object.__setattr__(self, "max_bytes",
                           validate_positive_int(self.max_bytes, "max_bytes"))
        validate_bool(self.is_archive, "is_archive")
        if self.expected_classfile_max is not None:
            cf = validate_positive_int(self.expected_classfile_max,
                                       "expected_classfile_max")
            if cf < MIN_CLASSFILE_MAJOR:
                raise ToolchainError(
                    f"expected_classfile_max must be >= {MIN_CLASSFILE_MAJOR}, "
                    f"got {cf}.")
            object.__setattr__(self, "expected_classfile_max", cf)

    @property
    def gcs_uri(self) -> str:
        """Canonical `gs://<bucket>/<object_path>` URI for this artifact."""
        return f"gs://{self.bucket}/{self.object_path}"

    @property
    def is_pinned(self) -> bool:
        """True when a verified 64-hex SHA-256 digest is pinned."""
        return self.sha256 is not None


def require_pinned_sha256(spec: ArtifactSpec,
                          *,
                          remediation: str | None = None) -> str:
    """Returns the verified lowercase SHA-256 of `spec` or fails closed."""
    if not spec.is_pinned or spec.sha256 is None:
        fix = (remediation or
               "Supply a verified 64-char SHA-256 digest in ToolchainManifest.")
        raise ToolchainIntegrityError(
            f"Refusing unpinned download of '{spec.gcs_uri}': "
            "no SHA-256 digest is pinned in the toolchain manifest.",
            remediation=fix,
            details={"gcs_uri": spec.gcs_uri})
    return validate_sha256_hex(spec.sha256, label=spec.name)


@dataclass(frozen=True)
class ToolchainManifest:
    """Immutable catalog of formal solver archives hosted in GCS."""

    tla2tools: ArtifactSpec
    lean_archives: Mapping[str, ArtifactSpec]

    def __post_init__(self) -> None:
        if not isinstance(self.tla2tools, ArtifactSpec):
            raise ToolchainError("tla2tools must be an ArtifactSpec.")
        frozen: dict[str, ArtifactSpec] = {}
        for raw_tag, spec in self.lean_archives.items():
            tag = validate_platform_tag(raw_tag, label="lean_archive key")
            if not isinstance(spec, ArtifactSpec):
                raise ToolchainError(
                    f"lean_archives[{tag!r}] must be an ArtifactSpec.")
            frozen[tag] = spec
        object.__setattr__(self, "lean_archives", MappingProxyType(frozen))


def default_toolchain_manifest(
    *,
    bucket: str = DEFAULT_GCS_BUCKET,
    tla2tools_version: str = DEFAULT_TLA2TOOLS_VERSION,
    tla2tools_object: str = DEFAULT_TLA2TOOLS_OBJECT,
    tla2tools_sha256: str | None = DEFAULT_TLA2TOOLS_SHA256,
    tla2tools_max_classfile: int | None = DEFAULT_TLA2TOOLS_MAX_CLASSFILE,
    lean_version: str = DEFAULT_LEAN_VERSION,
    lean_sha256_by_platform: (
        Mapping[str, str] | None |
        Literal[_LeanPinsDefault.USE_DEFAULT]) = _USE_DEFAULT_LEAN_PINS,
) -> ToolchainManifest:
    """Builds the default pinned manifest for TLA+ and Lean 4 toolchains.

    When `lean_sha256_by_platform` is omitted, applies
    `DEFAULT_LEAN_SHA256_BY_PLATFORM` only if `lean_version` matches
    `DEFAULT_LEAN_VERSION` (non-default versions stay unpinned and fail
    closed). Pass `None` to leave all Lean platforms unpinned, or a mapping
    to replace (not merge with) the default platform pins.
    """
    clean_bucket = validate_bucket_name(bucket)
    clean_lean_ver = validate_token_name(lean_version, "lean_version")
    if lean_sha256_by_platform is _USE_DEFAULT_LEAN_PINS:
        effective_pins: Mapping[str, str] | None = (
            DEFAULT_LEAN_SHA256_BY_PLATFORM
            if clean_lean_ver == DEFAULT_LEAN_VERSION else None)
    else:
        effective_pins = lean_sha256_by_platform
    lean_pins: dict[str, str] = {}
    if effective_pins is not None:
        for plat, digest in effective_pins.items():
            tag = validate_platform_tag(plat, label="lean platform")
            if tag not in LEAN_PLATFORMS:
                raise ToolchainError(
                    f"Unknown Lean platform tag {tag!r}; expected one of "
                    f"{', '.join(LEAN_PLATFORMS)}.")
            lean_pins[tag] = validate_sha256_hex(digest, label=f"lean.{tag}")
    tla_spec = ArtifactSpec(name=f"tla2tools-{tla2tools_version}.jar",
                            version=tla2tools_version,
                            bucket=clean_bucket,
                            object_path=tla2tools_object,
                            sha256=tla2tools_sha256,
                            max_bytes=DEFAULT_MAX_TLA2TOOLS_BYTES,
                            is_archive=False,
                            expected_classfile_max=tla2tools_max_classfile)
    lean_map: dict[str, ArtifactSpec] = {}
    for plat in LEAN_PLATFORMS:
        zip_name = f"lean-{clean_lean_ver}-{plat}.zip"
        lean_map[plat] = ArtifactSpec(
            name=zip_name,
            version=clean_lean_ver,
            bucket=clean_bucket,
            object_path=f"toolchains/lean4/{zip_name}",
            sha256=lean_pins.get(plat),
            max_bytes=DEFAULT_MAX_ARCHIVE_BYTES,
            is_archive=True)
    return ToolchainManifest(tla2tools=tla_spec, lean_archives=lean_map)


@dataclass(frozen=True)
class ZipSafetyLimits:
    """Resource bounds enforced against ZIP bomb and truncation attacks."""

    max_entries: int = DEFAULT_MAX_ARCHIVE_ENTRIES
    max_entry_bytes: int = DEFAULT_MAX_ENTRY_BYTES
    max_total_bytes: int = DEFAULT_MAX_EXTRACT_BYTES

    def __post_init__(self) -> None:
        entries = validate_positive_int(self.max_entries, "max_entries")
        entry_b = validate_positive_int(self.max_entry_bytes, "max_entry_bytes")
        total_b = validate_positive_int(self.max_total_bytes, "max_total_bytes")
        if entry_b > total_b:
            raise ToolchainError(f"max_entry_bytes ({entry_b}) cannot exceed "
                                 f"max_total_bytes ({total_b}).")
        object.__setattr__(self, "max_entries", entries)
        object.__setattr__(self, "max_entry_bytes", entry_b)
        object.__setattr__(self, "max_total_bytes", total_b)


@dataclass(frozen=True)
class GcsDownloadPolicy:
    """Bounds and host allowlist enforced by the two-step GCS fetcher."""

    allowed_hosts: frozenset[str] = field(
        default_factory=lambda: frozenset({DEFAULT_GCS_HOST}))
    timeout_sec: float = DEFAULT_DOWNLOAD_TIMEOUT_SEC
    chunk_bytes: int = DEFAULT_DOWNLOAD_CHUNK_BYTES
    max_download_bytes: int = DEFAULT_MAX_ARCHIVE_BYTES
    max_error_body_bytes: int = DEFAULT_MAX_ERROR_BODY_BYTES
    max_token_attempts: int = DEFAULT_MAX_TOKEN_ATTEMPTS

    def __post_init__(self) -> None:
        raw_hosts = validate_str_iterable(self.allowed_hosts, "allowed_hosts")
        hosts = frozenset(validate_host_name(h) for h in raw_hosts)
        if not hosts:
            raise ToolchainError(
                "allowed_hosts must contain at least one host.")
        object.__setattr__(self, "allowed_hosts", hosts)
        object.__setattr__(
            self, "timeout_sec",
            validate_positive_float(self.timeout_sec, "timeout_sec"))
        object.__setattr__(
            self, "chunk_bytes",
            validate_positive_int(self.chunk_bytes, "chunk_bytes"))
        object.__setattr__(
            self, "max_download_bytes",
            validate_positive_int(self.max_download_bytes,
                                  "max_download_bytes"))
        object.__setattr__(
            self, "max_error_body_bytes",
            validate_positive_int(self.max_error_body_bytes,
                                  "max_error_body_bytes"))
        object.__setattr__(
            self, "max_token_attempts",
            validate_positive_int(self.max_token_attempts,
                                  "max_token_attempts"))


@dataclass(frozen=True)
class GcsAttemptRecord:
    """Token-free audit entry recording one GCS HTTP fetch attempt."""

    url: str
    used_quota_project: bool
    quota_project: str | None
    status_code: int | None
    outcome: str
    error_summary: str = ""


@dataclass(frozen=True)
class JavaResolution:
    """Resolved modern Java runtime descriptor for TLA+ TLC execution."""

    path: str
    version: str
    major: int
    max_classfile_major: int
    source: ResolutionSource
    label: str

    def to_dict(self) -> dict[str, Any]:
        """Serializes this resolution into a plain JSON-ready dictionary."""
        return {
            "path": self.path,
            "version": self.version,
            "major": self.major,
            "max_classfile_major": self.max_classfile_major,
            "source": self.source.value,
            "label": self.label
        }


@dataclass(frozen=True)
class TlaToolsResolution:
    """Resolved `tla2tools.jar` descriptor with classfile metadata."""

    path: str
    version: str
    sha256: str
    tlc_classfile_major: int
    tlc_classfile_minor: int
    max_classfile_major: int
    source: ResolutionSource

    def to_dict(self) -> dict[str, Any]:
        """Serializes this resolution into a plain JSON-ready dictionary."""
        return {
            "path": self.path,
            "version": self.version,
            "sha256": self.sha256,
            "tlc_classfile_major": self.tlc_classfile_major,
            "tlc_classfile_minor": self.tlc_classfile_minor,
            "max_classfile_major": self.max_classfile_major,
            "source": self.source.value
        }


@dataclass(frozen=True)
class LeanResolution:
    """Resolved Lean 4 installation preserving sibling `{bin,lib}` + cadical."""

    lean_bin: str
    root_dir: str
    lib_dir: str
    cadical_bin: str | None
    version: str
    platform_tag: str
    sha256: str | None
    source: ResolutionSource

    def to_dict(self) -> dict[str, Any]:
        """Serializes this resolution into a plain JSON-ready dictionary."""
        return {
            "lean_bin": self.lean_bin,
            "root_dir": self.root_dir,
            "lib_dir": self.lib_dir,
            "cadical_bin": self.cadical_bin,
            "version": self.version,
            "platform_tag": self.platform_tag,
            "sha256": self.sha256,
            "source": self.source.value
        }


@dataclass(frozen=True)
class Z3Resolution:
    """Resolved local Z3 binary and/or `libz3` shared library capability."""

    available: bool
    z3_bin: str | None
    libz3_path: str | None
    version: str | None
    source: ResolutionSource
    fallback_hint: str | None = None

    def __post_init__(self) -> None:
        validate_bool(self.available, "available")

    def to_dict(self) -> dict[str, Any]:
        """Serializes this resolution into a plain JSON-ready dictionary."""
        return {
            "available": self.available,
            "z3_bin": self.z3_bin,
            "libz3_path": self.libz3_path,
            "version": self.version,
            "source": self.source.value,
            "fallback_hint": self.fallback_hint
        }


@dataclass(frozen=True)
class ToolchainReport:
    """Non-throwing doctor snapshot summarizing all four toolchain checks."""

    platform_tag: str
    cache_dir: str
    java: JavaResolution | None
    tla2tools: TlaToolsResolution | None
    lean: LeanResolution | None
    z3: Z3Resolution
    warnings: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "warnings",
                           validate_str_iterable(self.warnings, "warnings"))

    def to_dict(self) -> dict[str, Any]:
        """Serializes the full report into a plain JSON-ready dictionary."""
        return {
            "platform_tag":
                self.platform_tag,
            "cache_dir":
                self.cache_dir,
            "java":
                None if self.java is None else self.java.to_dict(),
            "tla2tools":
                None if self.tla2tools is None else self.tla2tools.to_dict(),
            "lean":
                None if self.lean is None else self.lean.to_dict(),
            "z3":
                self.z3.to_dict(),
            "warnings":
                list(self.warnings)
        }
