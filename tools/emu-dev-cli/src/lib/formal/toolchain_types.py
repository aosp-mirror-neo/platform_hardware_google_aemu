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
"""Pure zero-I/O constants, errors, enums, and validators for toolchains."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from enum import Enum
import math
import re
from types import MappingProxyType
from typing import Any, Final

from core.errors import ExitCode, FormalGateError

__PURE_ZERO_IO__: Final[bool] = True

DEFAULT_GCS_BUCKET: Final[str] = "emu-next-bazel"
DEFAULT_GCS_HOST: Final[str] = "storage.googleapis.com"
GCS_READONLY_SCOPE: Final[str] = (
    "https://www.googleapis.com/auth/devstorage.read_only")
GCS_OAUTH_ENV_VAR: Final[str] = "AEMU_GCS_OAUTH_TOKEN"

DEFAULT_TLA2TOOLS_VERSION: Final[str] = "1.7.4"
DEFAULT_TLA2TOOLS_OBJECT: Final[str] = (
    "toolchains/tlaplus/tla2tools-1.7.4.jar")
DEFAULT_TLA2TOOLS_SHA256: Final[str] = (
    "936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88")
DEFAULT_TLA2TOOLS_MAX_CLASSFILE: Final[int] = 52

DEFAULT_LEAN_VERSION: Final[str] = "4.35.0"
LEAN_PLATFORMS: Final[tuple[str, ...]] = ("linux", "linux_aarch64", "darwin",
                                          "darwin_aarch64", "windows")
# Official leanprover/lean4 v4.35.0 release zip digests.
DEFAULT_LEAN_SHA256_BY_PLATFORM: Final[Mapping[str, str]] = MappingProxyType({
    "linux":
        "c8531faaa4a93d5a4dae0c742cbc1bd42a2993594d02f93a9d629ebf299fb2c8",
    "linux_aarch64":
        "ffdfdbe00c975e3f31880fcb636135f6bec806d569583dcb280f5a68b6873e05",
    "darwin":
        "67002270b63c6cb12d6024fd00a38aa1e5fc9dc9b6c91cd3bd6f5aa34ed333ef",
    "darwin_aarch64":
        "55132a570e3dfc6203626944b262793c0f0f6a8230c0d09344a06ac992fac4a9",
    "windows":
        "5fc033e93e1a7bc59c5ebf311103d2c9cd18d4b3eddda4ffa3414e8adb0ef79e",
})

PREBUILT_JDK_SERIES: Final[tuple[str, ...]] = ("jbr25", "jbr-next", "jdk17")
GLINUX_JAVA_BIN: Final[str] = "/usr/local/buildtools/java/jdk/bin/java"
DEFAULT_MIN_JAVA_MAJOR: Final[int] = 17

TLC_CLASS_ENTRY: Final[str] = "tlc2/TLC.class"
CLASS_FILE_MAGIC: Final[bytes] = b"\xca\xfe\xba\xbe"
JAVA_CLASSFILE_BASE: Final[int] = 44
MIN_CLASSFILE_MAJOR: Final[int] = 45
PREVIEW_CLASSFILE_MINOR: Final[int] = 0xFFFF

COMPLETE_MARKER_PREFIX: Final[str] = ".complete_"
STAGING_PREFIX: Final[str] = ".staging-"
STALE_PREFIX: Final[str] = ".stale-"
CACHE_SUBDIR_PARTS: Final[tuple[str, str]] = ("emu-dev-cli", "toolchains")

ENV_JAVA_OVERRIDE: Final[str] = "AEMU_FORMAL_JAVA_BIN"
ENV_TLA2TOOLS_OVERRIDE: Final[str] = "AEMU_TLA2TOOLS_JAR"
ENV_LEAN_OVERRIDE: Final[str] = "AEMU_LEAN_BIN"
ENV_Z3_OVERRIDE: Final[str] = "AEMU_Z3_BIN"
ENV_Z3_LIB_OVERRIDE: Final[str] = "AEMU_Z3_LIB"
ENV_CACHE_DIR_OVERRIDE: Final[str] = "AEMU_FORMAL_TOOLCHAIN_CACHE"

DEFAULT_JAVA_VERSION_TIMEOUT_SEC: Final[float] = 5.0
DEFAULT_TOOL_VERSION_TIMEOUT_SEC: Final[float] = 5.0
DEFAULT_DOWNLOAD_TIMEOUT_SEC: Final[float] = 120.0
DEFAULT_LOCK_TIMEOUT_SEC: Final[float] = 60.0
DEFAULT_DOWNLOAD_CHUNK_BYTES: Final[int] = 65536
DEFAULT_MAX_ERROR_BODY_BYTES: Final[int] = 65536
DEFAULT_MAX_TOKEN_ATTEMPTS: Final[int] = 16
DEFAULT_MAX_TLA2TOOLS_BYTES: Final[int] = 64 * 1024 * 1024
# Sized for Lean 4.35.0 zips (up to ~885 MiB zipped, ~3.19 GiB extracted).
DEFAULT_MAX_ARCHIVE_BYTES: Final[int] = 1024 * 1024 * 1024
DEFAULT_MAX_ENTRY_BYTES: Final[int] = 512 * 1024 * 1024
DEFAULT_MAX_EXTRACT_BYTES: Final[int] = 4 * 1024 * 1024 * 1024
DEFAULT_MAX_ARCHIVE_ENTRIES: Final[int] = 50_000

HEADER_AUTHORIZATION: Final[str] = "Authorization"
HEADER_QUOTA_PROJECT: Final[str] = "X-Goog-User-Project"

_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-fA-F]{64}$")
_BUCKET_RE: Final[re.Pattern[str]] = re.compile(
    r"^[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]$")
_PLATFORM_TAG_RE: Final[re.Pattern[str]] = re.compile(
    r"^[a-z0-9][a-z0-9_-]{0,63}$")
_HOST_RE: Final[re.Pattern[str]] = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*$")
_SAFE_TOKEN_NAME_RE: Final[re.Pattern[str]] = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class ToolchainError(FormalGateError):
    """Raised when resolving, validating, or caching a toolchain fails."""

    default_exit_code: int = int(ExitCode.FAILURE)
    default_error_code: str = "TOOLCHAIN_ERROR"


class ToolchainAuthError(ToolchainError):
    """Raised when authenticated GCS fetching cannot obtain a valid token."""

    default_exit_code: int = int(ExitCode.AUTH_ERROR)
    default_error_code: str = "TOOLCHAIN_AUTH_ERROR"


class ToolchainIntegrityError(ToolchainError):
    """Raised on checksum, archive safety, or classfile compatibility errors."""

    default_exit_code: int = int(ExitCode.FAILURE)
    default_error_code: str = "TOOLCHAIN_INTEGRITY_ERROR"


class ResolutionSource(str, Enum):
    """Origin that satisfied a toolchain probe."""

    EXPLICIT = "explicit"
    ENV_OVERRIDE = "env_override"
    WORKSPACE_PREBUILT = "workspace_prebuilt"
    GLINUX_SYSTEM = "glinux_system"
    SYSTEM_PATH = "system_path"
    SYSTEM_LIBRARY = "system_library"
    CACHE_HIT = "cache_hit"
    GCS_DOWNLOAD = "gcs_download"
    UNAVAILABLE = "unavailable"


def has_control_char(text: str) -> bool:
    """Returns True if `text` contains ASCII control bytes or DEL."""
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text)


def validate_bool(value: Any, name: str) -> bool:
    """Validates a strict `bool` parameter (never coerces strings/ints)."""
    if not isinstance(value, bool):
        raise ToolchainError(f"{name} must be a bool, got {value!r}.")
    return value


def validate_str_iterable(value: Any, name: str) -> tuple[str, ...]:
    """Converts a non-string iterable to a `str` tuple, rejecting bare str."""
    if isinstance(value,
                  (str, bytes, bytearray)) or not isinstance(value, Iterable):
        raise ToolchainError(f"{name} must be an iterable of strings, not "
                             f"{type(value).__name__}.")
    items = tuple(value)
    for item in items:
        if not isinstance(item, str):
            raise ToolchainError(
                f"{name} entries must be str, got {type(item).__name__}.")
    return items


def validate_positive_int(value: Any, name: str) -> int:
    """Validates a strict integer `> 0`, rejecting `bool`."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ToolchainError(
            f"{name} must be a positive integer, got {value!r}.",
            remediation=f"Provide a positive non-bool integer for '{name}'.")
    return value


def validate_positive_float(value: Any, name: str) -> float:
    """Validates a finite numeric value `> 0`, rejecting `bool`."""
    if (isinstance(value, bool) or not isinstance(value, (int, float)) or
            not math.isfinite(value) or value <= 0.0):
        raise ToolchainError(
            f"{name} must be a finite number > 0, got {value!r}.",
            remediation=f"Provide a positive finite duration for '{name}'.")
    return float(value)


def validate_non_negative_float(value: Any, name: str) -> float:
    """Validates a finite numeric value `>= 0`, rejecting `bool`."""
    if (isinstance(value, bool) or not isinstance(value, (int, float)) or
            not math.isfinite(value) or value < 0.0):
        raise ToolchainError(
            f"{name} must be a finite number >= 0, got {value!r}.",
            remediation=f"Provide a non-negative finite number for '{name}'.")
    return float(value)


def validate_sha256_hex(digest: Any, *, label: str = "sha256") -> str:
    """Normalizes a 64-character hex SHA-256 digest to lowercase."""
    if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
        raise ToolchainIntegrityError(
            f"Invalid {label}: expected 64 hex characters, got {digest!r}.",
            remediation="Supply a verified lowercase 64-char SHA-256 digest.")
    return digest.lower()


def validate_platform_tag(tag: Any, *, label: str = "platform_tag") -> str:
    """Validates a safe lowercase platform tag without traversal chars."""
    if not isinstance(tag, str) or not _PLATFORM_TAG_RE.fullmatch(tag):
        raise ToolchainError(
            f"Invalid {label}: {tag!r}.",
            remediation=("Use a canonical tag such as 'linux' or "
                         "'darwin_aarch64'."))
    return tag


def validate_bucket_name(bucket: Any) -> str:
    """Validates a GCS bucket name against traversal and bad characters."""
    if (not isinstance(bucket, str) or not _BUCKET_RE.fullmatch(bucket) or
            ".." in bucket):
        raise ToolchainError(f"Invalid GCS bucket name: {bucket!r}.",
                             remediation="Use a lowercase GCS bucket name.")
    return bucket


def validate_gcs_object_path(object_path: Any) -> str:
    """Validates a relative POSIX-style GCS object key."""
    if (not isinstance(object_path, str) or not object_path or
            has_control_char(object_path) or "\\" in object_path or
            object_path.startswith("/") or object_path.endswith("/") or
            "?" in object_path or "#" in object_path):
        raise ToolchainError(
            f"Invalid GCS object path: {object_path!r}.",
            remediation="Pass a relative POSIX object path without query chars."
        )
    parts = object_path.split("/")
    if any(not p or p in (".", "..") for p in parts):
        raise ToolchainError(
            f"Unsafe segment in GCS object path: {object_path!r}.",
            remediation="Remove empty, '.', or '..' path segments.")
    return object_path


def validate_header_value(value: Any, name: str) -> str:
    """Rejects CR/LF/NUL/control/non-ASCII bytes in HTTP header values."""
    if not isinstance(value, str):
        raise ToolchainError(
            f"Unsafe HTTP header value for '{name}'.",
            remediation=f"Provide printable ASCII text for '{name}'.")
    cleaned = value.strip()
    if not cleaned or any(ord(ch) < 0x20 or ord(ch) > 0x7E for ch in value):
        raise ToolchainError(
            f"Unsafe HTTP header value for '{name}'.",
            remediation=f"Provide single-line printable ASCII for '{name}'.")
    return cleaned


def validate_token_name(value: Any, label: str) -> str:
    """Validates an archive identifier/version without separators or `..`."""
    if (not isinstance(value, str) or
            not _SAFE_TOKEN_NAME_RE.fullmatch(value) or ".." in value):
        raise ToolchainError(
            f"Invalid {label}: {value!r}.",
            remediation=f"Use safe ASCII characters for '{label}'.")
    return value


def validate_host_name(host: Any) -> str:
    """Validates a lowercase DNS hostname without scheme, port, or userinfo."""
    if not isinstance(host, str):
        raise ToolchainError(f"Host must be a string, got {host!r}.")
    lowered = host.strip().lower()
    if not lowered or not _HOST_RE.fullmatch(lowered):
        raise ToolchainError(
            f"Invalid allowlisted host name: {host!r}.",
            remediation="Provide a bare hostname like 'storage.googleapis.com'."
        )
    return lowered
