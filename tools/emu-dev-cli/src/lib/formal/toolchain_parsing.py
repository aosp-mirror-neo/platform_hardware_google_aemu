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
"""Pure zero-I/O parsers, URL builders, and archive-safety classifiers."""

from __future__ import annotations

from collections.abc import Mapping, Set as AbstractSet
import json
from pathlib import PurePosixPath
import re
import stat
import struct
from types import MappingProxyType
from typing import Final

from lib.formal.toolchain_models import HostPlatform
from lib.formal.toolchain_types import (
    CLASS_FILE_MAGIC, DEFAULT_GCS_HOST, JAVA_CLASSFILE_BASE,
    MIN_CLASSFILE_MAJOR, PREVIEW_CLASSFILE_MINOR, ToolchainError,
    ToolchainIntegrityError, has_control_char, validate_bucket_name,
    validate_gcs_object_path, validate_host_name, validate_positive_int)

__PURE_ZERO_IO__: Final[bool] = True

_UNRESERVED_BYTES: Final[frozenset[int]] = frozenset(
    b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_.~")
_DRIVE_PREFIX_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z]:")
_JAVA_QUOTED_VER_RE: Final[re.Pattern[str]] = re.compile(
    r'version\s+"([^"\r\n]+)"', re.IGNORECASE)
_JAVA_BARE_VER_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:openjdk|java)\s+(\d+(?:\.\d+)*(?:-[A-Za-z0-9._-]+)?)\b",
    re.IGNORECASE | re.MULTILINE)
_LEGACY_JAVA_MAJOR_RE: Final[re.Pattern[str]] = re.compile(r"^1\.(\d+)")
_MODERN_JAVA_MAJOR_RE: Final[re.Pattern[str]] = re.compile(r"^(\d+)")
_LEAN_VER_RE: Final[re.Pattern[str]] = re.compile(
    r"Lean\s*\(\s*version\s+([0-9]+(?:\.[0-9]+)*(?:-[A-Za-z0-9._-]+)?)",
    re.IGNORECASE)
_Z3_VER_RE: Final[re.Pattern[str]] = re.compile(
    r"Z3\s+version\s+([0-9]+(?:\.[0-9]+)*(?:-[A-Za-z0-9._-]+)?)", re.IGNORECASE)
_MULTI_RELEASE_CLASS_RE: Final[re.Pattern[str]] = re.compile(
    r"META-INF/versions/([1-9][0-9]*)/.+\.class")
_XML_CODE_RE: Final[re.Pattern[str]] = re.compile(
    r"<Code>\s*([^<]+?)\s*</Code>", re.IGNORECASE)
_USER_PROJECT_PHRASES: Final[tuple[str, ...]] = (
    "userprojectmissing",
    "bucket is a requester pays bucket",
    "requester pays bucket but no user project",
    "missing user project",
    "must be billed to a user project",
)
_USER_PROJECT_DENIED_MARKERS: Final[tuple[str, ...]] = (
    "serviceusage.services.use",
    "user_project_denied",
    "userprojectdenied",
    "userprojectaccountproblem",
    "consumer_invalid",
)
_MIN_MULTI_RELEASE_MAJOR: Final[int] = 9
_MAX_JAVA_MAJOR: Final[int] = 999

_HOST_LINUX = HostPlatform(lean_tag="linux",
                           jdk_subdirs=("linux",),
                           z3_lib_names=("libz3.so.4", "libz3.so"))
_HOST_LINUX_ARM64 = HostPlatform(lean_tag="linux_aarch64",
                                 jdk_subdirs=("linux-arm64", "linux"),
                                 z3_lib_names=("libz3.so.4", "libz3.so"))
_HOST_DARWIN = HostPlatform(lean_tag="darwin",
                            jdk_subdirs=("mac",),
                            is_macos=True,
                            z3_lib_names=("libz3.dylib",))
_HOST_DARWIN_ARM64 = HostPlatform(lean_tag="darwin_aarch64",
                                  jdk_subdirs=("mac-arm64", "mac"),
                                  is_macos=True,
                                  z3_lib_names=("libz3.dylib",))
_HOST_WIN = HostPlatform(lean_tag="windows",
                         jdk_subdirs=("win",),
                         is_windows=True,
                         exe_suffix=".exe",
                         z3_lib_names=("libz3.dll", "z3.dll"))
_HOST_WIN_ARM64 = HostPlatform(lean_tag="windows",
                               jdk_subdirs=("win-arm64", "win"),
                               is_windows=True,
                               exe_suffix=".exe",
                               z3_lib_names=("libz3.dll", "z3.dll"))

PLATFORM_BY_TAG: Final[Mapping[str, HostPlatform]] = MappingProxyType({
    "linux": _HOST_LINUX,
    "linux_aarch64": _HOST_LINUX_ARM64,
    "darwin": _HOST_DARWIN,
    "darwin_aarch64": _HOST_DARWIN_ARM64,
    "windows": _HOST_WIN,
})
_HOST_TABLE: Final[Mapping[tuple[str, str], HostPlatform]] = MappingProxyType({
    ("linux", "x64"): _HOST_LINUX,
    ("linux", "arm64"): _HOST_LINUX_ARM64,
    ("darwin", "x64"): _HOST_DARWIN,
    ("darwin", "arm64"): _HOST_DARWIN_ARM64,
    ("windows", "x64"): _HOST_WIN,
    ("windows", "arm64"): _HOST_WIN_ARM64,
})


def platform_for_tag(tag: str, host: HostPlatform) -> HostPlatform:
    """Returns the `HostPlatform` for `tag`, reusing `host` when matched."""
    if tag == host.lean_tag:
        return host
    known = PLATFORM_BY_TAG.get(tag)
    if known is not None:
        return known
    return HostPlatform(lean_tag=tag, jdk_subdirs=(tag,))


def percent_encode_gcs_object(object_path: str) -> str:
    """RFC 3986 percent-encodes a validated GCS object path (encoding `/`)."""
    clean = validate_gcs_object_path(object_path)
    out: list[str] = []
    for byte_val in clean.encode("utf-8"):
        if byte_val in _UNRESERVED_BYTES:
            out.append(chr(byte_val))
        else:
            out.append(f"%{byte_val:02X}")
    return "".join(out)


def _split_authority(rest: str) -> tuple[str, str]:
    indices = [rest.find(sep) for sep in ("/", "?", "#")]
    hits = [i for i in indices if i >= 0]
    if not hits:
        return rest, "/"
    cut = min(hits)
    return rest[:cut], rest[cut:]


def sanitize_url_for_log(url: object) -> str:
    """Returns a credential-safe `scheme://host/path` summary for errors."""
    if not isinstance(url, str):
        return f"<{type(url).__name__}>"
    stripped = url.split("#", 1)[0].split("?", 1)[0]
    if "://" in stripped:
        scheme, rest = stripped.split("://", 1)
        slash = rest.find("/")
        if slash < 0:
            auth, path = rest, ""
        else:
            auth, path = rest[:slash], rest[slash:]
        if "@" in auth:
            _, host = auth.rsplit("@", 1)
            auth = f"<redacted>@{host}"
        return f"{scheme}://{auth}{path}"
    if "@" in stripped:
        _, tail = stripped.rsplit("@", 1)
        return f"<redacted>@{tail}"
    return stripped


def validate_https_host_url(
    url: str,
    allowed_hosts: AbstractSet[str] = frozenset({DEFAULT_GCS_HOST}),
) -> tuple[str, str]:
    """Enforces HTTPS scheme and allowlisted hostname without userinfo."""
    safe_url = sanitize_url_for_log(url)
    if not isinstance(url, str) or not url or has_control_char(url):
        raise ToolchainIntegrityError(
            f"Unsafe or empty download URL: {safe_url!r}.",
            remediation="Only single-line HTTPS allowlisted URLs are allowed.")
    if any(ch.isspace() for ch in url):
        raise ToolchainIntegrityError(
            f"URL contains whitespace: {safe_url!r}.",
            remediation="Remove whitespace from download URL.")
    if not url.lower().startswith("https://"):
        raise ToolchainIntegrityError(
            f"Refusing non-HTTPS URL: {safe_url!r}.",
            remediation="Use an 'https://' GCS endpoint.")
    try:
        normalized = frozenset(validate_host_name(h) for h in allowed_hosts)
    except ToolchainError as exc:
        raise ToolchainIntegrityError(exc.message, cause=exc) from exc
    authority, tail = _split_authority(url[len("https://"):])
    if not authority or "@" in authority or "\\" in authority:
        raise ToolchainIntegrityError(
            f"Refusing URL with invalid authority: {safe_url!r}.",
            remediation="Remove userinfo or malformed chars from URL.")
    if ":" in authority:
        host_part, port_part = authority.split(":", 1)
        if port_part != "443":
            raise ToolchainIntegrityError(
                f"Refusing URL with disallowed port {port_part!r}: "
                f"{safe_url!r}.",
                remediation="Only standard HTTPS port 443 is permitted.")
    else:
        host_part = authority
    try:
        host = validate_host_name(host_part)
    except ToolchainError as exc:
        raise ToolchainIntegrityError(
            f"Refusing malformed download host in URL {safe_url!r}: "
            f"{exc.message}",
            cause=exc) from exc
    if host not in normalized:
        raise ToolchainIntegrityError(
            f"Refusing host {host!r} outside allowlist {sorted(normalized)}.",
            remediation="Fetch toolchains only from allowlisted GCS hosts.")
    return host, tail


def build_gcs_media_url(
        bucket: str,
        object_path: str,
        *,
        host: str = DEFAULT_GCS_HOST,
        allowed_hosts: AbstractSet[str] = frozenset({DEFAULT_GCS_HOST}),
) -> str:
    """Builds a validated GCS JSON v1 `alt=media` HTTPS URL."""
    clean_host = validate_host_name(host)
    clean_bucket = validate_bucket_name(bucket)
    encoded_obj = percent_encode_gcs_object(object_path)
    url = (f"https://{clean_host}/storage/v1/b/{clean_bucket}/o/"
           f"{encoded_obj}?alt=media")
    validate_https_host_url(url, allowed_hosts=allowed_hosts)
    return url


def _matches_user_project_json(err_obj: Mapping[str, object]) -> bool:
    errors_list = err_obj.get("errors")
    if isinstance(errors_list, list):
        for item in errors_list:
            if not isinstance(item, dict):
                continue
            reason = str(item.get("reason") or "").strip().lower()
            if reason == "userprojectmissing":
                return True
            item_msg = str(item.get("message") or "").lower()
            if any(p in item_msg for p in _USER_PROJECT_PHRASES):
                return True
    msg = str(err_obj.get("message") or "").lower()
    return any(p in msg for p in _USER_PROJECT_PHRASES)


def is_user_project_missing_error(status_code: int, body_text: str) -> bool:
    """Returns True only for GCS HTTP 400/403 `UserProjectMissing` replies.

    Non-Requester-Pays auth/IAM errors (`serviceusage.services.use`,
    `AccessDenied`, HTTP 401) always return `False`.
    """
    if isinstance(status_code, bool) or status_code not in (400, 403):
        return False
    if not isinstance(body_text, str) or not body_text:
        return False
    low = body_text.lower()
    if any(marker in low for marker in _USER_PROJECT_DENIED_MARKERS):
        return False
    try:
        parsed = json.loads(body_text)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
        return _matches_user_project_json(parsed["error"])
    xml_match = _XML_CODE_RE.search(body_text)
    if xml_match:
        return xml_match.group(1).strip().lower() == "userprojectmissing"
    return any(phrase in low for phrase in _USER_PROJECT_PHRASES)


def normalize_host_platform(system_name: str,
                            machine_name: str) -> HostPlatform:
    """Maps `(platform.system(), platform.machine())` to a 64-bit platform."""
    sys_low = str(system_name or "").strip().lower()
    arch_low = str(machine_name or "").strip().lower()
    os_key = "windows" if sys_low == "win32" else sys_low
    if arch_low in ("arm64", "aarch64", "arm64e"):
        arch_key = "arm64"
    elif arch_low in ("x86_64", "amd64", "x64"):
        arch_key = "x64"
    else:
        arch_key = ""
    if os_key == "windows" and arch_key == "arm64":
        return _HOST_WIN_ARM64
    found = _HOST_TABLE.get((os_key, arch_key))
    if found is not None:
        return found
    raise ToolchainError(
        f"Unsupported host platform: system={system_name!r}, "
        f"machine={machine_name!r}.",
        remediation="Supported platforms: 64-bit linux/darwin/windows.")


def parse_java_version_output(text: str) -> tuple[int, str] | None:
    """Parses `(major, version_str)` from `java -version` or `--version`."""
    if not isinstance(text, str) or not text.strip():
        return None
    raw_version: str | None = None
    quoted = _JAVA_QUOTED_VER_RE.search(text)
    if quoted:
        raw_version = quoted.group(1).strip()
    else:
        bare = _JAVA_BARE_VER_RE.search(text)
        if bare:
            raw_version = bare.group(1).strip()
    if not raw_version:
        return None
    legacy = _LEGACY_JAVA_MAJOR_RE.match(raw_version)
    if legacy:
        major = int(legacy.group(1))
    else:
        modern = _MODERN_JAVA_MAJOR_RE.match(raw_version)
        if not modern:
            return None
        major = int(modern.group(1))
    if major < 1 or major > _MAX_JAVA_MAJOR:
        return None
    return major, raw_version


def java_major_to_max_classfile(major: int) -> int:
    """Converts a Java feature release (`17`, `21`, `25`) to max classfile."""
    val = validate_positive_int(major, "java_major")
    if val > _MAX_JAVA_MAJOR:
        raise ToolchainError(f"java_major out of range: {val}.")
    return val + JAVA_CLASSFILE_BASE


def classfile_major_to_java_label(major: int) -> str:
    """Formats a human-readable Java release name for a classfile version."""
    val = validate_positive_int(major, "classfile_major")
    if val < MIN_CLASSFILE_MAJOR:
        return f"classfile {val}"
    return f"Java {val - JAVA_CLASSFILE_BASE}"


def parse_classfile_version(
    header_bytes: bytes,
    *,
    entry_name: str = "<bytes>",
) -> tuple[int, int]:
    """Parses `(major, minor)` from a `.class` header, rejecting previews."""
    is_bytes = isinstance(header_bytes, (bytes, bytearray))
    if not is_bytes or len(header_bytes) < 8:
        actual_len = len(header_bytes) if is_bytes else 0
        raise ToolchainIntegrityError(
            f"Truncated Java class header in '{entry_name}' "
            f"({actual_len} bytes).",
            remediation="Replace with a valid upstream tla2tools.jar archive.")
    if bytes(header_bytes[:4]) != CLASS_FILE_MAGIC:
        raise ToolchainIntegrityError(
            f"Invalid Java class magic header in '{entry_name}'.",
            remediation="Verify the JAR contains valid compiled JVM bytecode.")
    minor, major = struct.unpack(">HH", bytes(header_bytes[4:8]))
    if major < MIN_CLASSFILE_MAJOR:
        raise ToolchainIntegrityError(
            f"Unsupported classfile major version {major}.{minor} in "
            f"'{entry_name}'.",
            remediation="Verify the JAR was not corrupted.")
    if minor == PREVIEW_CLASSFILE_MINOR:
        raise ToolchainIntegrityError(
            f"Unsupported preview bytecode version {major}.{minor} in "
            f"'{entry_name}'.",
            remediation="Use a non-preview upstream tla2tools.jar build.")
    return int(major), int(minor)


def parse_multi_release_entry_version(entry_name: str) -> int | None:
    """Returns release `N >= 9` for `META-INF/versions/<N>/*.class` entries."""
    if not isinstance(entry_name, str):
        return None
    match = _MULTI_RELEASE_CLASS_RE.fullmatch(entry_name)
    if match is None:
        return None
    ver = int(match.group(1))
    return ver if ver >= _MIN_MULTI_RELEASE_MAJOR else None


def is_multi_release_versioned_entry(entry_name: str) -> bool:
    """Returns True for valid JEP 238 `META-INF/versions/<N>/*.class` paths."""
    return parse_multi_release_entry_version(entry_name) is not None


def parse_lean_version_output(text: str) -> str | None:
    """Extracts the Lean version string from `lean --version` output."""
    if not isinstance(text, str):
        return None
    match = _LEAN_VER_RE.search(text)
    return match.group(1) if match else None


def parse_z3_version_output(text: str) -> str | None:
    """Extracts the Z3 version string from `z3 --version` output."""
    if not isinstance(text, str):
        return None
    match = _Z3_VER_RE.search(text)
    return match.group(1) if match else None


def validate_zip_entry_name(entry_name: str) -> PurePosixPath:
    """Validates a ZIP archive member path against ZipSlip / traversal."""
    if not isinstance(entry_name, str) or not entry_name:
        raise ToolchainIntegrityError(
            f"Empty or non-string ZIP entry name: {entry_name!r}.",
            remediation="Archive contains a malformed directory entry.")
    if has_control_char(entry_name):
        raise ToolchainIntegrityError(
            f"ZIP entry contains control/NUL byte: {entry_name!r}.",
            remediation="Refusing unsafe archive entry.")
    if "\\" in entry_name:
        raise ToolchainIntegrityError(
            f"ZIP entry contains backslash path separator: {entry_name!r}.",
            remediation="Archive must use forward-slash POSIX paths.")
    if entry_name.startswith("/"):
        raise ToolchainIntegrityError(
            f"ZIP entry must not be absolute: {entry_name!r}.",
            remediation="Refusing absolute archive member path.")
    if _DRIVE_PREFIX_RE.match(entry_name):
        raise ToolchainIntegrityError(
            f"ZIP entry must not include drive prefix: {entry_name!r}.",
            remediation="Refusing Windows drive-qualified member path.")
    trimmed = entry_name[:-1] if entry_name.endswith("/") else entry_name
    segments = trimmed.split("/")
    for seg in segments:
        if not seg or seg in (".", ".."):
            raise ToolchainIntegrityError(
                f"Unsafe path segment {seg!r} in ZIP entry {entry_name!r}.",
                remediation="Refusing path-traversal archive member.")
    return PurePosixPath(*segments)


def classify_zip_entry_mode(external_attr: int) -> tuple[bool, bool, int]:
    """Inspects `ZipInfo.external_attr` (`(is_symlink, is_special, perm)`)."""
    if isinstance(external_attr, bool) or not isinstance(external_attr, int):
        raise ToolchainIntegrityError(
            f"Invalid external_attr value: {external_attr!r}.")
    unix_mode = (external_attr >> 16) & 0xFFFF
    ftype = stat.S_IFMT(unix_mode)
    is_symlink = ftype == stat.S_IFLNK
    is_special = ftype not in (0, stat.S_IFREG, stat.S_IFDIR, stat.S_IFLNK)
    safe_perm = unix_mode & 0o777
    return is_symlink, is_special, safe_perm
