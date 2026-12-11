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
"""Hermetic unit tests for `lib.formal.toolchains` and helper modules.

Uses real `tempfile.TemporaryDirectory()` trees, crafted `.jar`/`.zip` binary
archives, injected `FakeProcessRunner`, scoped `OAuthTokenManager`, and
callable HTTP stubs. Filesystem patches are strictly scoped by target path/fd.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping
import contextlib
import errno
import fcntl
import gc
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import shutil
import stat
import struct
import sys
import tempfile
import threading
import time
import types
from typing import NamedTuple
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
import warnings
import zipfile
import zlib

from clients.oauth import OAuthTokenManager
from core.actor_policy import CredentialProbeRoots
from core.architecture_policies import validate_pure_zero_io_module
from core.errors import EmuCliError, ExitCode, FormalGateError
from core.process import FakeProcessRunner, ProcessResult
from lib.formal import toolchain_archive as ta
from lib.formal import toolchain_cache as tcache
from lib.formal import toolchain_gcs as tgcs
from lib.formal import toolchain_gcs_http as tgcs_http
from lib.formal import toolchain_java as tjava
from lib.formal import toolchain_lock as tlock
from lib.formal import toolchain_parsing as tparse
from lib.formal import toolchain_tools as ttools
from lib.formal import toolchain_types as ttypes
from lib.formal import toolchains as tc

_ZERO_HEX = "0" * 64
_UPPER_HEX = "A1B2C3D4" * 8


class _LeanArchive(NamedTuple):
    """Measured footprint of one official leanprover/lean4 release zip."""

    sha256: str
    zip_bytes: int
    extracted_bytes: int
    largest_entry_bytes: int
    entry_count: int


_LEAN_4_35_0_ARCHIVES: Mapping[str, _LeanArchive] = types.MappingProxyType({
    "linux":
        _LeanArchive(
            sha256=("c8531faaa4a93d5a4dae0c742cbc1bd4"
                    "2a2993594d02f93a9d629ebf299fb2c8"),
            zip_bytes=925_899_528,
            extracted_bytes=3_365_301_905,
            largest_entry_bytes=312_347_648,
            entry_count=18_571),
    "linux_aarch64":
        _LeanArchive(
            sha256=("ffdfdbe00c975e3f31880fcb636135f6"
                    "bec806d569583dcb280f5a68b6873e05"),
            zip_bytes=928_084_075,
            extracted_bytes=3_412_860_140,
            largest_entry_bytes=335_844_744,
            entry_count=18_571),
    "darwin":
        _LeanArchive(
            sha256=("67002270b63c6cb12d6024fd00a38aa1"
                    "e5fc9dc9b6c91cd3bd6f5aa34ed333ef"),
            zip_bytes=897_507_697,
            extracted_bytes=3_169_207_117,
            largest_entry_bytes=211_258_656,
            entry_count=18_534),
    "darwin_aarch64":
        _LeanArchive(
            sha256=("55132a570e3dfc6203626944b262793c"
                    "0f0f6a8230c0d09344a06ac992fac4a9"),
            zip_bytes=884_857_559,
            extracted_bytes=3_130_983_707,
            largest_entry_bytes=208_788_264,
            entry_count=18_534),
    "windows":
        _LeanArchive(
            sha256=("5fc033e93e1a7bc59c5ebf311103d2c9"
                    "cd18d4b3eddda4ffa3414e8adb0ef79e"),
            zip_bytes=902_262_322,
            extracted_bytes=3_420_225_093,
            largest_entry_bytes=337_593_052,
            entry_count=18_566),
})


def _raise(exc: BaseException) -> Callable[..., object]:
    """Returns a callback that unconditionally raises `exc`."""

    def _fn(*_args: object, **_kwargs: object) -> object:
        raise exc

    return _fn


def _class_bytes(major: int, minor: int = 0) -> bytes:
    return b"\xca\xfe\xba\xbe" + struct.pack(">HH", minor, major) + b"\x00\x00"


def _make_jar_bytes(
    entries: dict[str, bytes] | None = None,
    *,
    tlc_major: int = 52,
    tlc_minor: int = 0,
    extra_entries: list[tuple[str, bytes, int]] | None = None,
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        if entries is None:
            zf.writestr("tlc2/TLC.class", _class_bytes(tlc_major, tlc_minor))
        else:
            for name, data in entries.items():
                zf.writestr(name, data)
        if extra_entries:
            for name, data, unix_mode in extra_entries:
                info = zipfile.ZipInfo(name)
                info.external_attr = unix_mode << 16
                zf.writestr(info, data)
    return buf.getvalue()


def _make_lean_zip_bytes(
    *,
    root_prefix: str = "lean-4.35.0-linux",
    exe_suffix: str = "",
    include_cadical: bool = True,
    include_lib: bool = True,
    lean_payload: bytes = b"#!/bin/sh\necho lean\n",
    extra_unicode: bool = False,
    unix_exec_mode: int = 0o100755,
) -> bytes:
    buf = io.BytesIO()
    prefix = f"{root_prefix}/" if root_prefix else ""
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        if prefix:
            dinfo = zipfile.ZipInfo(prefix)
            dinfo.external_attr = 0o040755 << 16
            zf.writestr(dinfo, b"")
        binfo = zipfile.ZipInfo(f"{prefix}bin/lean{exe_suffix}")
        binfo.external_attr = unix_exec_mode << 16
        zf.writestr(binfo, lean_payload)
        if include_cadical:
            cinfo = zipfile.ZipInfo(f"{prefix}bin/cadical{exe_suffix}")
            cinfo.external_attr = unix_exec_mode << 16
            zf.writestr(cinfo, b"cadical-bin")
        if include_lib:
            linfo = zipfile.ZipInfo(f"{prefix}lib/Init.olean")
            linfo.external_attr = 0o100644 << 16
            zf.writestr(linfo, b"olean-data")
        if extra_unicode:
            uinfo = zipfile.ZipInfo(f"{prefix}lib/测试_🚀_é.olean")
            uinfo.external_attr = 0o100644 << 16
            zf.writestr(uinfo, b"utf8-olean")
    return buf.getvalue()


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _touch(path: Path, data: bytes = b"stub") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _isolated_roots(tmp: Path) -> CredentialProbeRoots:
    return CredentialProbeRoots(
        oneplatform_sso_bin=tmp / "missing-sso",
        google_data_dir=tmp / "missing-gdata",
        adc_credentials_path=tmp / "missing-adc.json",
        is_tty_probe=lambda: False,
    )


class _FakeHttpResponse:
    """Minimal context-manager HTTP response tracking `.close()` calls."""

    def __init__(
        self,
        payload: bytes | str,
        *,
        status: object = 200,
        final_url: str | None = None,
        chunk_override: list[object] | None = None,
    ) -> None:
        self._data = payload if isinstance(payload, bytes) else payload.encode()
        self._pos = 0
        self.status = status
        self._final_url = final_url
        self._chunks = list(
            chunk_override) if chunk_override is not None else None
        self.closed = False

    def geturl(self) -> str | None:
        return self._final_url

    def read(self, amt: int = -1) -> object:
        if self._chunks is not None:
            return self._chunks.pop(0) if self._chunks else b""
        if amt is None or amt < 0:
            chunk = self._data[self._pos:]
            self._pos = len(self._data)
            return chunk
        chunk = self._data[self._pos:self._pos + amt]
        self._pos += len(chunk)
        return chunk

    def close(self) -> None:
        self.closed = True

    def __enter__(self) -> _FakeHttpResponse:
        return self

    def __exit__(self, *args: object) -> bool:
        self.close()
        return False


class _TrackingHttpError(urllib.error.HTTPError):
    """`HTTPError` stub recording `close()` invocation."""

    def __init__(self, code: int, body: bytes | str) -> None:
        raw = body.encode("utf-8") if isinstance(body, str) else body
        super().__init__("https://storage.googleapis.com/x", code, "Error", {},
                         io.BytesIO(raw))
        self.was_closed = False

    def close(self) -> None:
        self.was_closed = True
        super().close()


class _FakeTokenManager:
    """Deterministic `OAuthTokenManager` double counting yields & actions."""

    def __init__(self,
                 tokens: list[str],
                 *,
                 honor_rejected: bool = True) -> None:
        self._tokens = list(tokens)
        self._honor_rejected = honor_rejected
        self.evicted: list[str] = []
        self.saved: list[str] = []
        self.yield_count = 0

    def iter_candidate_tokens(self, rejected: set[str], *, user_token=None):
        del user_token
        for tok in self._tokens:
            if self._honor_rejected and tok in rejected:
                continue
            self.yield_count += 1
            yield tok

    def evict_rejected_token(self, token: str) -> bool:
        self.evicted.append(token)
        return True

    def save_cached_token(self, token: str) -> None:
        self.saved.append(token)


class ToolchainTypesAndModelsTest(unittest.TestCase):
    """Covers `toolchain_types.py` and `toolchain_models.py`."""

    def test_error_hierarchy_and_exit_codes(self) -> None:
        err = tc.ToolchainError("boom")
        auth = tc.ToolchainAuthError("denied")
        integ = tc.ToolchainIntegrityError("corrupt")
        for exc in (err, auth, integ):
            self.assertIsInstance(exc, FormalGateError)
            self.assertIsInstance(exc, EmuCliError)
        self.assertEqual(err.exit_code, int(ExitCode.FAILURE))
        self.assertEqual(auth.exit_code, int(ExitCode.AUTH_ERROR))
        self.assertEqual(integ.error_code, "TOOLCHAIN_INTEGRITY_ERROR")

    def test_primitive_validators_reject_invalid_values(self) -> None:
        self.assertTrue(ttypes.has_control_char("a\x00b"))
        self.assertTrue(ttypes.has_control_char("a\x7fb"))
        self.assertFalse(ttypes.has_control_char("测试_🚀_é"))
        self.assertTrue(ttypes.validate_bool(True, "f"))
        for bad in (1, 0, "true", None):
            with self.assertRaises(tc.ToolchainError):
                ttypes.validate_bool(bad, "f")

        self.assertEqual(ttypes.validate_str_iterable(["a", "b"], "s"),
                         ("a", "b"))
        for bad in ("abc", b"abc", 42, [1, "a"]):
            with self.assertRaises(tc.ToolchainError):
                ttypes.validate_str_iterable(bad, "s")

        self.assertEqual(ttypes.validate_positive_int(5, "x"), 5)
        for bad in (True, False, 0, -3, 1.5, "5"):
            with self.assertRaises(tc.ToolchainError):
                ttypes.validate_positive_int(bad, "x")
        self.assertEqual(ttypes.validate_positive_float(2, "t"), 2.0)
        for bad in (True, 0.0, -1.0, float("nan"), float("inf"), "1"):
            with self.assertRaises(tc.ToolchainError):
                ttypes.validate_positive_float(bad, "t")
        self.assertEqual(ttypes.validate_non_negative_float(0, "t"), 0.0)
        for bad in (False, -0.1, float("nan"), float("inf"), "0"):
            with self.assertRaises(tc.ToolchainError):
                ttypes.validate_non_negative_float(bad, "t")

        self.assertEqual(ttypes.validate_sha256_hex(_UPPER_HEX),
                         _UPPER_HEX.lower())
        for bad in ("abc", "g" * 64, _ZERO_HEX + " ", 123, None):
            with self.assertRaises(tc.ToolchainIntegrityError):
                ttypes.validate_sha256_hex(bad)
        self.assertEqual(ttypes.validate_platform_tag("darwin_aarch64"),
                         "darwin_aarch64")
        for bad in ("../linux", "linux/x", "LINUX", "", "a\x00b", 42):
            with self.assertRaises(tc.ToolchainError):
                ttypes.validate_platform_tag(bad)
        self.assertEqual(ttypes.validate_bucket_name("emu-next-bazel"),
                         "emu-next-bazel")
        for bad in ("BadBucket", "a..b", "x", "a/b", 123):
            with self.assertRaises(tc.ToolchainError):
                ttypes.validate_bucket_name(bad)
        self.assertEqual(
            ttypes.validate_gcs_object_path("toolchains/测试_🚀_é/a.jar"),
            "toolchains/测试_🚀_é/a.jar")
        for bad in ("", "/abs", "trail/", "a\\b", "a?b=1", "a#frag", "a//b",
                    "a/../b", "a/./b", "a\nb", 99):
            with self.assertRaises(tc.ToolchainError):
                ttypes.validate_gcs_object_path(bad)
        self.assertEqual(ttypes.validate_header_value(" proj ", "h"), "proj")
        for bad in ("", "   ", "a\rb", "a\nb", "a\x00b", "proj-测试", "caf\u00e9",
                    123):
            with self.assertRaises(tc.ToolchainError):
                ttypes.validate_header_value(bad, "h")
        self.assertEqual(ttypes.validate_token_name("lean-4.33.0.zip", "n"),
                         "lean-4.33.0.zip")
        for bad in ("", "../bad", "a/b", "a..b", "bad space", 5):
            with self.assertRaises(tc.ToolchainError):
                ttypes.validate_token_name(bad, "n")
        self.assertEqual(ttypes.validate_host_name(" Storage.GoogleAPIs.com "),
                         "storage.googleapis.com")
        for bad in (123, "", "https://a.com", "a.com:443", "a/b"):
            with self.assertRaises(tc.ToolchainError):
                ttypes.validate_host_name(bad)

    def test_models_reject_bare_str_and_non_bools(self) -> None:
        for kw in (
            {
                "jdk_subdirs": ()
            },
            {
                "jdk_subdirs": "linux"
            },
            {
                "jdk_subdirs": ("../bad",)
            },
            {
                "jdk_subdirs": ("linux",),
                "is_windows": "false"
            },
            {
                "jdk_subdirs": ("linux",),
                "is_macos": 1
            },
            {
                "jdk_subdirs": ("linux",),
                "exe_suffix": 1
            },
            {
                "jdk_subdirs": ("linux",),
                "z3_lib_names": "libz3.so"
            },
        ):
            with self.assertRaises(tc.ToolchainError):
                tc.HostPlatform(lean_tag="linux",
                                **kw)  # type: ignore[arg-type]
        with self.assertRaises(tc.ToolchainError):
            tc.GcsDownloadPolicy(
                allowed_hosts="localhost")  # type: ignore[arg-type]
        with self.assertRaises(tc.ToolchainError):
            tc.GcsDownloadPolicy(allowed_hosts=frozenset())
        with self.assertRaises(tc.ToolchainError):
            tc.Z3Resolution(
                "yes",
                None,
                None,
                None,  # type: ignore[arg-type]
                tc.ResolutionSource.UNAVAILABLE)
        z_empty = tc.Z3Resolution(False, None, None, None,
                                  tc.ResolutionSource.UNAVAILABLE, "hint")
        with self.assertRaises(tc.ToolchainError):
            tc.ToolchainReport("linux",
                               "/c",
                               None,
                               None,
                               None,
                               z_empty,
                               warnings="warn")  # type: ignore[arg-type]

    def test_manifest_spec_immutability_and_serialization(self) -> None:
        spec = tc.ArtifactSpec("tla2tools-1.7.4.jar",
                               "1.7.4",
                               "emu-next-bazel",
                               "toolchains/tlaplus/tla2tools-1.7.4.jar",
                               sha256=_UPPER_HEX,
                               expected_classfile_max=52)
        self.assertEqual(spec.sha256, _UPPER_HEX.lower())
        self.assertTrue(spec.is_pinned)
        self.assertIn("gs://emu-next-bazel/", spec.gcs_uri)
        with self.assertRaises(tc.ToolchainError):
            tc.ArtifactSpec("a", "1", "emu-next-bazel", "a/b",
                            is_archive=1)  # type: ignore[arg-type]
        with self.assertRaises(tc.ToolchainError):
            tc.ArtifactSpec("a",
                            "1",
                            "emu-next-bazel",
                            "a/b",
                            expected_classfile_max=44)
        with self.assertRaises(tc.ToolchainError):
            tc.ToolchainManifest(tla2tools="bad",
                                 lean_archives={})  # type: ignore[arg-type]
        with self.assertRaises(tc.ToolchainError):
            tc.ToolchainManifest(tla2tools=spec,
                                 lean_archives={"linux": "bad"
                                               })  # type: ignore[dict-item]
        manifest = tc.default_toolchain_manifest(lean_sha256_by_platform=None)
        self.assertTrue(manifest.tla2tools.is_pinned)
        self.assertFalse(manifest.lean_archives["linux"].is_pinned)
        with self.assertRaises(TypeError):
            manifest.lean_archives["linux"] = spec  # type: ignore[index]
        pinned = tc.default_toolchain_manifest(
            lean_sha256_by_platform={"linux": _UPPER_HEX})
        self.assertEqual(pinned.lean_archives["linux"].sha256,
                         _UPPER_HEX.lower())
        self.assertFalse(pinned.lean_archives["darwin"].is_pinned)
        with self.assertRaises(tc.ToolchainError):
            tc.default_toolchain_manifest(
                lean_sha256_by_platform={"solaris": _ZERO_HEX})
        with self.assertRaises(tc.ToolchainError):
            tc.ZipSafetyLimits(max_entry_bytes=500, max_total_bytes=100)
        rep = tc.ToolchainReport(
            "linux",
            "/tmp/c",
            tc.JavaResolution("/j", "25", 25, 69,
                              tc.ResolutionSource.WORKSPACE_PREBUILT, "jbr25"),
            tc.TlaToolsResolution("/t.jar", "1.7.4", _ZERO_HEX, 52, 0, 52,
                                  tc.ResolutionSource.CACHE_HIT),
            tc.LeanResolution("/l/bin/lean", "/l", "/l/lib", "/l/bin/cadical",
                              "4.33.0", "linux", _ZERO_HEX,
                              tc.ResolutionSource.CACHE_HIT),
            tc.Z3Resolution(True, "/z3", "/libz3.so.4", "4.16.0",
                            tc.ResolutionSource.SYSTEM_PATH),
            warnings=("w1",))
        payload = rep.to_dict()
        self.assertEqual(payload["java"]["major"], 25)
        self.assertEqual(payload["tla2tools"]["tlc_classfile_major"], 52)
        self.assertEqual(payload["lean"]["cadical_bin"], "/l/bin/cadical")
        self.assertEqual(payload["warnings"], ["w1"])
        none_rep = tc.ToolchainReport(
            "darwin", "/c", None, None, None,
            tc.Z3Resolution(False, None, None, None,
                            tc.ResolutionSource.UNAVAILABLE, "use bv_decide"))
        self.assertIsNone(none_rep.to_dict()["java"])

    def test_default_manifest_pins_official_lean_release_zips(self) -> None:
        self.assertEqual(tuple(tc.DEFAULT_LEAN_SHA256_BY_PLATFORM),
                         tc.LEAN_PLATFORMS)
        with self.assertRaises(TypeError):
            tc.DEFAULT_LEAN_SHA256_BY_PLATFORM[  # type: ignore[index]
                "linux"] = _ZERO_HEX
        manifest = tc.default_toolchain_manifest()
        self.assertEqual(tuple(manifest.lean_archives), tc.LEAN_PLATFORMS)
        self.assertEqual(tuple(_LEAN_4_35_0_ARCHIVES), tc.LEAN_PLATFORMS)
        for tag, facts in _LEAN_4_35_0_ARCHIVES.items():
            with self.subTest(platform=tag):
                spec = manifest.lean_archives[tag]
                self.assertEqual(spec.sha256, facts.sha256)
                self.assertEqual(
                    spec.gcs_uri, "gs://emu-next-bazel/toolchains/lean4/"
                    f"lean-4.35.0-{tag}.zip")
                self.assertTrue(spec.is_archive)

    def test_default_manifest_non_default_lean_version_stays_unpinned(
            self) -> None:
        # Overriding lean_version without explicit pins must not attach
        # 4.35.0 digests to another version's archive paths.
        other = tc.default_toolchain_manifest(lean_version="4.34.0")
        for tag in tc.LEAN_PLATFORMS:
            with self.subTest(platform=tag):
                spec = other.lean_archives[tag]
                self.assertEqual(spec.version, "4.34.0")
                self.assertFalse(spec.is_pinned)
                self.assertIsNone(spec.sha256)
        explicit = tc.default_toolchain_manifest(
            lean_version="4.34.0",
            lean_sha256_by_platform={"linux": _UPPER_HEX})
        self.assertEqual(explicit.lean_archives["linux"].sha256,
                         _UPPER_HEX.lower())
        self.assertFalse(explicit.lean_archives["darwin"].is_pinned)

    def test_default_limits_admit_official_lean_release_zips(self) -> None:
        manifest = tc.default_toolchain_manifest()
        policy = tc.GcsDownloadPolicy()
        limits = tc.ZipSafetyLimits()
        for tag, facts in _LEAN_4_35_0_ARCHIVES.items():
            with self.subTest(platform=tag):
                download_cap = min(manifest.lean_archives[tag].max_bytes,
                                   policy.max_download_bytes)
                self.assertLessEqual(facts.zip_bytes, download_cap)
                self.assertLessEqual(facts.extracted_bytes,
                                     limits.max_total_bytes)
                self.assertLessEqual(facts.largest_entry_bytes,
                                     limits.max_entry_bytes)
                self.assertLessEqual(facts.entry_count, limits.max_entries)


class ToolchainParsingTest(unittest.TestCase):
    """Covers `toolchain_parsing.py` URL, header, version, and ZIP parsers."""

    def test_gcs_url_encoding_authority_splitting_and_errors(self) -> None:
        self.assertEqual(
            tparse.percent_encode_gcs_object("toolchains/测试_🚀_é/a b.jar"),
            "toolchains%2F%E6%B5%8B%E8%AF%95_%F0%9F%9A%80_%C3%A9%2Fa%20b.jar")
        url = tparse.build_gcs_media_url(
            "emu-next-bazel", "toolchains/tlaplus/tla2tools-1.7.4.jar")
        self.assertIn("toolchains%2Ftlaplus%2Ftla2tools-1.7.4.jar?alt=media",
                      url)
        self.assertEqual(
            tparse.validate_https_host_url(
                "https://storage.googleapis.com:443/storage/v1/x"),
            ("storage.googleapis.com", "/storage/v1/x"))
        self.assertEqual(
            tparse.validate_https_host_url("https://storage.googleapis.com"),
            ("storage.googleapis.com", "/"))
        self.assertEqual(
            tparse.validate_https_host_url(
                "https://storage.googleapis.com?alt=media"),
            ("storage.googleapis.com", "?alt=media"))
        self.assertEqual(
            tparse.validate_https_host_url(
                "https://storage.googleapis.com#frag"),
            ("storage.googleapis.com", "#frag"))
        for bad in (
                "",
                "http://storage.googleapis.com/x",
                "https://storage.googleapis.com/a b",
                "https://storage.googleapis.com/a\nb",
                "https://user@storage.googleapis.com/x",
                "https://storage.googleapis.com:8443/x",
                "https://bad..host/x",
                "https://storage.googleapis.com.evil.com/x",
                "https://evil.example.com/x",
                "https://" + "/nohost",  # NOTYPO: missing host authority
                "https://a\\b/x"):
            with self.assertRaises(tc.ToolchainIntegrityError, msg=bad):
                tparse.validate_https_host_url(bad)
        with self.assertRaises(tc.ToolchainIntegrityError):
            tparse.validate_https_host_url("https://storage.googleapis.com/x",
                                           allowed_hosts=frozenset({"bad/h"}))

    def test_user_project_missing_structured_json_xml_and_text(self) -> None:
        self.assertTrue(
            tparse.is_user_project_missing_error(
                400, "<Error><Code>UserProjectMissing</Code></Error>"))
        self.assertFalse(
            tparse.is_user_project_missing_error(
                400, "<Error><Code>AccessDenied</Code></Error>"))
        self.assertTrue(
            tparse.is_user_project_missing_error(
                403,
                json.dumps({
                    "error": {
                        "errors": ["skip", {
                            "reason": "userProjectMissing"
                        }]
                    }
                })))
        self.assertTrue(
            tparse.is_user_project_missing_error(
                400,
                json.dumps({
                    "error": {
                        "errors": [{
                            "reason": "required",
                            "message": "Bucket is a requester pays bucket."
                        }]
                    }
                })))
        self.assertTrue(
            tparse.is_user_project_missing_error(
                400,
                json.dumps({
                    "error": {
                        "message": "Bucket is a requester pays bucket."
                    }
                })))
        self.assertFalse(
            tparse.is_user_project_missing_error(
                400,
                json.dumps({
                    "error": {
                        "message": "bad argument"
                    },
                    "note": "userprojectmissing"
                })))
        self.assertTrue(
            tparse.is_user_project_missing_error(400, "missing user project"))
        for code, body in ((401, "UserProjectMissing"), (404,
                                                         "UserProjectMissing"),
                           (True, "UserProjectMissing"), (400, ""), (400, 123),
                           (403, "serviceusage.services.use"),
                           (403, "USER_PROJECT_DENIED")):
            self.assertFalse(tparse.is_user_project_missing_error(
                code, body))  # type: ignore[arg-type]

    def test_host_platform_normalization_rejects_32bit_x86(self) -> None:
        self.assertEqual(
            tc.normalize_host_platform("Linux", "x86_64").lean_tag, "linux")
        self.assertEqual(
            tc.normalize_host_platform("Linux", "aarch64").jdk_subdirs,
            ("linux-arm64", "linux"))
        self.assertEqual(
            tc.normalize_host_platform("Darwin", "arm64").lean_tag,
            "darwin_aarch64")
        self.assertEqual(
            tc.normalize_host_platform("Darwin", "x86_64").jdk_subdirs,
            ("mac",))
        self.assertEqual(
            tc.normalize_host_platform("Windows", "arm64").jdk_subdirs,
            ("win-arm64", "win"))
        self.assertEqual(
            tc.normalize_host_platform("win32", "AMD64").exe_suffix, ".exe")
        for sys_n, arch in (("Linux", "i686"), ("Darwin", "x86"),
                            ("FreeBSD", "x86_64"), ("Linux", "riscv64")):
            with self.assertRaises(tc.ToolchainError):
                tc.normalize_host_platform(sys_n, arch)
        host = tc.normalize_host_platform("Linux", "x86_64")
        self.assertEqual(tparse.platform_for_tag("linux", host), host)
        self.assertEqual(
            tparse.platform_for_tag("windows", host).exe_suffix, ".exe")
        self.assertEqual(
            tparse.platform_for_tag("custom_os", host).lean_tag, "custom_os")

    def test_java_classfile_and_multi_release_parsers(self) -> None:
        self.assertEqual(
            tparse.parse_java_version_output(
                'Picked up _JAVA_OPTIONS: -XX:UseAVX=2\n'
                'openjdk version "25.0.4.1"'), (25, "25.0.4.1"))
        self.assertEqual(
            tparse.parse_java_version_output('java version "1.8.0_402"'),
            (8, "1.8.0_402"))
        self.assertEqual(tparse.parse_java_version_output("openjdk 21.0.10"),
                         (21, "21.0.10"))
        for bad in ("", "none", 'version "abc"', 'version "0"',
                    'version "1000"', 42):
            self.assertIsNone(
                tparse.parse_java_version_output(bad))  # type: ignore[arg-type]
        self.assertEqual(tparse.java_major_to_max_classfile(17), 61)
        with self.assertRaises(tc.ToolchainError):
            tparse.java_major_to_max_classfile(1000)
        self.assertEqual(tparse.classfile_major_to_java_label(52), "Java 8")
        self.assertEqual(tparse.classfile_major_to_java_label(44),
                         "classfile 44")
        self.assertEqual(tparse.parse_classfile_version(_class_bytes(69, 0)),
                         (69, 0))
        for raw in (b"\xca\xfe", b"BADMAGIC\x00", _class_bytes(44, 0),
                    _class_bytes(61, 0xFFFF)):
            with self.assertRaises(tc.ToolchainIntegrityError):
                tparse.parse_classfile_version(raw)
        self.assertEqual(
            tparse.parse_multi_release_entry_version(
                "META-INF/versions/17/tlc2/TLC.class"), 17)
        self.assertTrue(
            tparse.is_multi_release_versioned_entry(
                "META-INF/versions/21/A.class"))
        for non_mr in ("META-INF/versions/8/A.class",
                       "META-INF/versions/17/A.class\n", "tlc2/TLC.class", 1):
            self.assertFalse(tparse.is_multi_release_versioned_entry(
                non_mr))  # type: ignore[arg-type]
        self.assertEqual(
            tparse.parse_lean_version_output("Lean (version 4.33.0, linux)"),
            "4.33.0")
        self.assertIsNone(
            tparse.parse_lean_version_output(None))  # type: ignore[arg-type]
        self.assertEqual(tparse.parse_z3_version_output("Z3 version 4.16.0"),
                         "4.16.0")
        self.assertIsNone(
            tparse.parse_z3_version_output(None))  # type: ignore[arg-type]

    def test_zip_entry_name_and_mode_classifiers(self) -> None:
        self.assertEqual(str(tparse.validate_zip_entry_name("a/b/c")), "a/b/c")
        self.assertEqual(str(tparse.validate_zip_entry_name("dir/")), "dir")
        self.assertEqual(str(tparse.validate_zip_entry_name("测试_🚀_é/f")),
                         "测试_🚀_é/f")
        for bad in ("", "a\x00b", "a\\b", "/abs", "C:foo", "C:/foo", "/",
                    "a//b", "./a", "a/../b", "..", ".", 123):
            with self.assertRaises(tc.ToolchainIntegrityError):
                tparse.validate_zip_entry_name(bad)  # type: ignore[arg-type]
        self.assertEqual(tparse.classify_zip_entry_mode(0o120777 << 16),
                         (True, False, 0o777))
        self.assertEqual(tparse.classify_zip_entry_mode(0o010644 << 16),
                         (False, True, 0o644))
        self.assertEqual(tparse.classify_zip_entry_mode(0o104755 << 16),
                         (False, False, 0o755))
        with self.assertRaises(tc.ToolchainIntegrityError):
            tparse.classify_zip_entry_mode(True)


class ToolchainLockTest(unittest.TestCase):
    """Covers `toolchain_lock.py` locks, cache dirs, markers, and swaps."""

    def test_posix_flock_contention_inode_persistence_and_weakref(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lock_测试_🚀_é_") as td:
            lock_file = Path(td) / "sub" / ".t.lock"
            with tlock.advisory_file_lock(lock_file, timeout_sec=1.0):
                inode = lock_file.stat().st_ino
                fd2 = os.open(str(lock_file), os.O_RDWR)
                try:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(fd2, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(fd2)
            self.assertEqual(lock_file.stat().st_ino, inode)
            key = str(lock_file.parent.resolve() / lock_file.name)
            gc.collect()
            self.assertNotIn(key, tlock._PATH_LOCKS)

            holder = os.open(str(lock_file), os.O_RDWR)
            try:
                fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
                ticks = iter([0.0, 0.01, 0.05, 1.0])
                with self.assertRaises(tc.ToolchainError) as ctx:
                    with tlock.advisory_file_lock(
                            lock_file,
                            timeout_sec=0.05,
                            sleep_fn=lambda _: None,
                            monotonic_fn=lambda: next(ticks)):
                        pass
                self.assertEqual(ctx.exception.error_code,
                                 "TOOLCHAIN_LOCK_TIMEOUT")
            finally:
                fcntl.flock(holder, fcntl.LOCK_UN)
                os.close(holder)

    def test_thread_lock_honors_timeout_under_contention(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock_file = Path(td) / ".thread.lock"
            held = threading.Event()
            release = threading.Event()
            err_box: list[BaseException] = []

            def _holder() -> None:
                with tlock.advisory_file_lock(lock_file, timeout_sec=5.0):
                    held.set()
                    release.wait(timeout=5.0)

            t = threading.Thread(target=_holder)
            t.start()
            try:
                self.assertTrue(held.wait(timeout=2.0))
                t0 = time.monotonic()
                try:
                    with tlock.advisory_file_lock(lock_file, timeout_sec=0.05):
                        pass
                except tc.ToolchainError as exc:
                    err_box.append(exc)
                elapsed = time.monotonic() - t0
                self.assertEqual(len(err_box), 1)
                self.assertEqual(
                    err_box[0].error_code,  # type: ignore[attr-defined]
                    "TOOLCHAIN_LOCK_TIMEOUT")
                self.assertLess(elapsed, 2.0)
            finally:
                release.set()
                t.join(timeout=5.0)

    def test_posix_fake_fcntl_retry_and_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock_file = Path(td) / ".x.lock"
            calls = [0]

            def _flock(fd: int, op: int) -> None:
                del fd
                if op == 8:
                    return
                calls[0] += 1
                if calls[0] < 3:
                    raise OSError(errno.EAGAIN, "busy")

            now = [0.0]
            with tlock.advisory_file_lock(
                    lock_file,
                    timeout_sec=1.0,
                    platform_name="linux",
                    fcntl_mod=types.SimpleNamespace(LOCK_EX=2,
                                                    LOCK_NB=4,
                                                    LOCK_UN=8,
                                                    flock=_flock),
                    sleep_fn=lambda s: now.__setitem__(0, now[0] + s),
                    monotonic_fn=lambda: now[0]):
                pass
            self.assertEqual(calls[0], 3)

            bad = types.SimpleNamespace(LOCK_EX=2,
                                        LOCK_NB=4,
                                        LOCK_UN=8,
                                        flock=_raise(
                                            OSError(errno.EBADF, "bad fd")))
            with self.assertRaises(tc.ToolchainError):
                with tlock.advisory_file_lock(lock_file,
                                              platform_name="linux",
                                              fcntl_mod=bad):
                    pass
            unlock_bad = types.SimpleNamespace(
                LOCK_EX=2,
                LOCK_NB=4,
                LOCK_UN=8,
                flock=lambda fd, op: (_raise(OSError(errno.EBADF, "u"))()
                                      if op == 8 else None))
            with tlock.advisory_file_lock(lock_file,
                                          platform_name="linux",
                                          fcntl_mod=unlock_bad):
                pass

    def test_win32_msvcrt_locking_retry_lazy_import_and_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock_file = Path(td) / ".win.lock"
            events: list[int] = []

            def _locking(fd: int, mode: int, nbytes: int) -> None:
                del fd
                self.assertEqual(nbytes, 1)
                events.append(mode)
                if mode == 2 and len(events) == 1:
                    raise PermissionError(errno.EACCES, "locked")

            fake_ms = types.SimpleNamespace(LK_UNLCK=0,
                                            LK_NBLCK=2,
                                            locking=_locking)
            with tlock.advisory_file_lock(lock_file,
                                          timeout_sec=1.0,
                                          platform_name="win32",
                                          msvcrt_mod=fake_ms,
                                          sleep_fn=lambda _: None):
                pass
            self.assertEqual(events, [2, 2, 0])

            events.clear()
            with patch.dict(sys.modules, {"msvcrt": fake_ms}):
                with tlock.advisory_file_lock(lock_file,
                                              timeout_sec=1.0,
                                              platform_name="win32",
                                              sleep_fn=lambda _: None):
                    pass
            self.assertEqual(events, [2, 2, 0])

            bad_ms = types.SimpleNamespace(LK_UNLCK=0,
                                           LK_NBLCK=2,
                                           locking=_raise(
                                               OSError(errno.EBADF, "bad")))
            with self.assertRaises(tc.ToolchainError):
                with tlock.advisory_file_lock(lock_file,
                                              platform_name="win32",
                                              msvcrt_mod=bad_ms):
                    pass

            unlock_err = types.SimpleNamespace(
                LK_UNLCK=0,
                LK_NBLCK=2,
                locking=lambda fd, mode, n: (_raise(OSError(errno.EBADF, "u"))()
                                             if mode == 0 else None))
            with tlock.advisory_file_lock(lock_file,
                                          platform_name="win32",
                                          msvcrt_mod=unlock_err):
                pass

    def test_lock_rejects_symlinks_dirs_mkdir_write_and_non_reg(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            real = _touch(root / "real")
            sym = root / "link.lock"
            sym.symlink_to(real)
            with self.assertRaises(tc.ToolchainIntegrityError):
                with tlock.advisory_file_lock(sym):
                    pass
            with self.assertRaises(tc.ToolchainError):
                with tlock.advisory_file_lock(real / "child.lock"):
                    pass
            adir = root / "dir.lock"
            adir.mkdir()
            with self.assertRaises(tc.ToolchainError):
                with tlock.advisory_file_lock(adir):
                    pass
            reg = _touch(root / "fifo.lock")
            reg_ino = reg.stat().st_ino
            real_fstat = os.fstat
            fake_st = types.SimpleNamespace(st_mode=stat.S_IFIFO | 0o600,
                                            st_size=1)

            def _scoped_fstat(fd: int) -> object:
                st = real_fstat(fd)
                return fake_st if st.st_ino == reg_ino else st

            with patch.object(tlock.os, "fstat", side_effect=_scoped_fstat):
                with self.assertRaises(tc.ToolchainIntegrityError):
                    with tlock.advisory_file_lock(reg):
                        pass
            empty = root / "empty.lock"
            empty.write_bytes(b"")
            emp_ino = empty.stat().st_ino
            real_write = os.write

            def _scoped_write(fd: int, data: bytes) -> int:
                if real_fstat(fd).st_ino == emp_ino:
                    raise OSError(errno.ENOSPC, "no space")
                return real_write(fd, data)

            with patch.object(tlock.os, "write", side_effect=_scoped_write):
                with self.assertRaises(tc.ToolchainError):
                    with tlock.advisory_file_lock(empty):
                        pass

    def test_markers_atomic_swaps_and_stale_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            marker = tlock.complete_marker_path(root, _ZERO_HEX)
            self.assertIsNone(tlock.read_complete_marker(marker, _ZERO_HEX))
            tlock.write_complete_marker(marker, {"sha256": _ZERO_HEX, "v": 1})
            self.assertEqual(
                tlock.read_complete_marker(marker, _ZERO_HEX)["v"], 1)
            self.assertIsNone(tlock.read_complete_marker(marker, "f" * 64))
            marker.write_text("{bad json", encoding="utf-8")
            self.assertIsNone(tlock.read_complete_marker(marker, _ZERO_HEX))
            marker.unlink()
            other = _touch(root / "other")
            marker.symlink_to(other)
            with self.assertRaises(tc.ToolchainIntegrityError):
                tlock.read_complete_marker(marker, _ZERO_HEX)
            marker.unlink()
            with self.assertRaises(tc.ToolchainError):
                tlock.write_complete_marker(other / ".complete", {"sha256": ""})
            with self.assertRaises(tc.ToolchainError):
                tlock.atomic_replace_file(other, other / "sub.jar")
            with self.assertRaises(tc.ToolchainError):
                tlock.atomic_replace_dir(other, other / "subdir")

            real_replace = os.replace

            def _fail_marker(src: os.PathLike[str],
                             dst: os.PathLike[str]) -> None:
                if Path(dst) == marker:
                    raise OSError("disk full")
                real_replace(src, dst)

            with patch.object(tlock.os, "replace", side_effect=_fail_marker):
                with self.assertRaises(tc.ToolchainError):
                    tlock.write_complete_marker(marker, {"sha256": _ZERO_HEX})
            self.assertEqual(list(root.glob(".staging-marker-*")), [])

            src_file = _touch(root / "src.jar", b"v1")
            dst_file = root / "out" / "t.jar"
            tlock.atomic_replace_file(src_file, dst_file)
            self.assertEqual(dst_file.read_bytes(), b"v1")

            s1 = root / "s1"
            _touch(s1 / "a.txt", b"1")
            dest_dir = root / "lean"
            tlock.atomic_replace_dir(s1, dest_dir)
            self.assertEqual((dest_dir / "a.txt").read_bytes(), b"1")
            s2 = root / "s2"
            _touch(s2 / "a.txt", b"2")
            tlock.atomic_replace_dir(s2, dest_dir)
            self.assertEqual((dest_dir / "a.txt").read_bytes(), b"2")
            as_file = _touch(root / "asfile", b"junk")
            s3 = root / "s3"
            _touch(s3 / "ok", b"3")
            tlock.atomic_replace_dir(s3, as_file)
            self.assertTrue((as_file / "ok").is_file())
            s4 = root / "s4"
            _touch(s4 / "x", b"x")

            def _fail_backup(src: os.PathLike[str],
                             dst: os.PathLike[str]) -> None:
                if Path(src) == dest_dir:
                    raise PermissionError("locked")
                real_replace(src, dst)

            with patch.object(tlock.os, "replace", side_effect=_fail_backup):
                with self.assertRaises(tc.ToolchainError):
                    tlock.atomic_replace_dir(s4, dest_dir)
            def _fail_promote(src: os.PathLike[str],
                              dst: os.PathLike[str]) -> None:
                if Path(src) == s4 and Path(dst) == dest_dir:
                    raise OSError("boom")
                real_replace(src, dst)

            with patch.object(tlock.os, "replace", side_effect=_fail_promote):
                with self.assertRaises(tc.ToolchainError):
                    tlock.atomic_replace_dir(s4, dest_dir)
            self.assertEqual((dest_dir / "a.txt").read_bytes(), b"2")

            _touch(root / ".staging-f", b"x")
            _touch(root / ".stale-d/nested", b"x")
            keep = _touch(root / "keep", b"x")
            (root / ".staging-l").symlink_to(keep)
            self.assertEqual(tlock.cleanup_stale_staging(root), 3)
            self.assertTrue(keep.is_file())
            self.assertEqual(tlock.cleanup_stale_staging(root / "missing"), 0)

    def test_resolve_cache_dir_precedence_and_home_errors(self) -> None:
        lin = tc.normalize_host_platform("Linux", "x86_64")
        win = tc.normalize_host_platform("Windows", "AMD64")
        self.assertEqual(tc.resolve_cache_dir("/tmp/exp", {}, lin),
                         Path("/tmp/exp"))
        self.assertEqual(
            tc.resolve_cache_dir(None, {tc.ENV_CACHE_DIR_OVERRIDE: "/c/测试_🚀_é"},
                                 lin), Path("/c/测试_🚀_é"))
        self.assertEqual(
            tc.resolve_cache_dir(None, {"XDG_CACHE_HOME": "/xdg"}, lin),
            Path("/xdg/emu-dev-cli/toolchains"))
        self.assertEqual(tc.resolve_cache_dir(None, {"HOME": "/h"}, lin),
                         Path("/h/.cache/emu-dev-cli/toolchains"))
        self.assertEqual(
            tc.resolve_cache_dir(None, {"LOCALAPPDATA": "C:/L"}, win),
            Path("C:/L/emu-dev-cli/toolchains"))
        self.assertEqual(
            tc.resolve_cache_dir(None, {"USERPROFILE": "C:/U"}, win),
            Path("C:/U/AppData/Local/emu-dev-cli/toolchains"))
        self.assertEqual(tc.resolve_cache_dir(None, {"HOME": "C:/H"}, win),
                         Path("C:/H/AppData/Local/emu-dev-cli/toolchains"))
        self.assertTrue(
            str(tc.resolve_cache_dir(None, {},
                                     lin)).endswith("emu-dev-cli/toolchains"))
        self.assertTrue(
            str(tc.resolve_cache_dir(
                None, {},
                win)).endswith("AppData/Local/emu-dev-cli/toolchains"))
        with patch.object(tlock.Path,
                          "home",
                          side_effect=RuntimeError("no home")):
            with self.assertRaises(tc.ToolchainError):
                tc.resolve_cache_dir(None, {}, lin)
            with self.assertRaises(tc.ToolchainError):
                tc.resolve_cache_dir(None, {}, win)
        for bad in ("bad\x00p", "   "):
            with self.assertRaises(tc.ToolchainError):
                tlock.validate_path_arg(bad, "x")


class ToolchainArchiveTest(unittest.TestCase):
    """Covers `toolchain_archive.py` hashing, JAR/JEP 238, and ZIP safety."""

    def test_sha256_hashing_and_limits(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            blob = _touch(root / "blob.bin", b"hello-world")
            digest = _sha256(b"hello-world")
            self.assertEqual(ta.verify_file_sha256(blob, digest), digest)
            with self.assertRaises(tc.ToolchainIntegrityError):
                ta.verify_file_sha256(blob, _ZERO_HEX)
            with self.assertRaises(tc.ToolchainIntegrityError):
                ta.compute_file_sha256(blob, max_bytes=4)
            with self.assertRaises(tc.ToolchainError):
                ta.compute_file_sha256(root / "missing.bin")

    def test_jar_classfile_scanning_duplicates_and_jep238(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mr_jar = _touch(
                root / "mr.jar",
                _make_jar_bytes({
                    "tlc2/TLC.class": _class_bytes(52),
                    "util/H.class": _class_bytes(52),
                    "META-INF/versions/21/util/H.class": _class_bytes(65),
                    "README.txt": b"hi",
                }))
            self.assertEqual(ta.inspect_jar_classfile_versions(mr_jar),
                             (52, 0, 52))
            jdk21 = tc.JavaResolution(path="/fake/java21",
                                      version="21.0.5",
                                      major=21,
                                      max_classfile_major=65,
                                      source=tc.ResolutionSource.EXPLICIT,
                                      label="jdk21")
            no_java = tjava.validate_tla2tools_jar(
                mr_jar,
                version="1.7.4",
                source=tc.ResolutionSource.EXPLICIT,
                expected_max_classfile=52)
            with_java = tjava.validate_tla2tools_jar(
                mr_jar,
                version="1.7.4",
                source=tc.ResolutionSource.EXPLICIT,
                expected_max_classfile=52,
                java=jdk21)
            self.assertEqual(no_java.max_classfile_major, 52)
            self.assertEqual(with_java.max_classfile_major, 52)
            bad_mr = _touch(
                root / "bad_mr.jar",
                _make_jar_bytes({
                    "tlc2/TLC.class": _class_bytes(52),
                    "META-INF/versions/17/tlc2/TLC.class": _class_bytes(69),
                }))
            with self.assertRaises(tc.ToolchainIntegrityError):
                ta.inspect_jar_classfile_versions(bad_mr)
            low_mr = _touch(
                root / "low_mr.jar",
                _make_jar_bytes({
                    "tlc2/TLC.class": _class_bytes(52),
                    "META-INF/versions/8/A.class": _class_bytes(69),
                }))
            self.assertEqual(ta.inspect_jar_classfile_versions(low_mr),
                             (52, 0, 69))
            dup_jar = root / "dup.jar"
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", UserWarning)
                with zipfile.ZipFile(dup_jar, "w") as zf:
                    zf.writestr("tlc2/TLC.class", _class_bytes(52))
                    zf.writestr("tlc2/TLC.class", _class_bytes(69))
            self.assertEqual(
                ta.inspect_jar_classfile_versions(dup_jar,
                                                  scan_all_classes=False),
                (69, 0, 69))
            prev_jar = _touch(root / "preview.jar",
                              _make_jar_bytes(tlc_major=61, tlc_minor=0xFFFF))
            with self.assertRaises(tc.ToolchainIntegrityError):
                ta.inspect_jar_classfile_versions(prev_jar)
            with self.assertRaises(tc.ToolchainIntegrityError):
                ta.inspect_jar_classfile_versions(mr_jar, max_entries=1)
            with self.assertRaises(tc.ToolchainIntegrityError):
                ta.inspect_jar_classfile_versions(root / "nope.jar")
            no_tlc = _touch(
                root / "notlc.jar",
                _make_jar_bytes({"foo/Bar.class": _class_bytes(52)}))
            with self.assertRaises(tc.ToolchainIntegrityError):
                ta.inspect_jar_classfile_versions(no_tlc)
            sym_jar = _touch(
                root / "sym.jar",
                _make_jar_bytes({},
                                extra_entries=[("tlc2/TLC.class",
                                                _class_bytes(52), 0o120777)]))
            with self.assertRaises(tc.ToolchainIntegrityError):
                ta.inspect_jar_classfile_versions(sym_jar)
            corrupt = _touch(root / "corrupt.jar", b"not-a-zip")
            with self.assertRaises(tc.ToolchainIntegrityError):
                ta.inspect_jar_classfile_versions(corrupt)
            with patch.object(zipfile.ZipFile,
                              "open",
                              side_effect=zlib.error("bad deflate")):
                with self.assertRaises(tc.ToolchainIntegrityError):
                    ta.inspect_jar_classfile_versions(mr_jar)

    def test_safe_extract_zip_permissions_and_posix_fallbacks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            good = root / "good.zip"
            with zipfile.ZipFile(good, "w") as zf:
                d = zipfile.ZipInfo("pkg/bin/")
                d.external_attr = 0o040755 << 16
                zf.writestr(d, b"")
                f_suid = zipfile.ZipInfo("pkg/bin/suid_exec")
                f_suid.external_attr = 0o104777 << 16
                zf.writestr(f_suid, b"exe")
                f_dos_bin = zipfile.ZipInfo("pkg/bin/dos_tool")
                f_dos_bin.external_attr = 0x20
                zf.writestr(f_dos_bin, b"tool")
                f_dos_lib = zipfile.ZipInfo("pkg/lib/测试_🚀_é.txt")
                f_dos_lib.external_attr = 0x20
                zf.writestr(f_dos_lib, b"data")
                f_ro = zipfile.ZipInfo("pkg/lib/ro.txt")
                f_ro.external_attr = 0o100644 << 16
                zf.writestr(f_ro, b"ro")
            out = root / "out"
            self.assertEqual(
                len(ta.safe_extract_zip(good, out, os_name="posix")), 4)
            self.assertEqual(
                stat.S_IMODE((out / "pkg/bin/suid_exec").stat().st_mode), 0o755)
            self.assertEqual(
                stat.S_IMODE((out / "pkg/bin/dos_tool").stat().st_mode), 0o755)
            self.assertEqual(
                stat.S_IMODE((out / "pkg/lib/ro.txt").stat().st_mode), 0o644)
            self.assertEqual((out / "pkg/lib/测试_🚀_é.txt").read_bytes(), b"data")
            out_fb = root / "out_fb"
            with patch.object(ta.os, "fchmod", None, create=True):
                ta.safe_extract_zip(good, out_fb, os_name="posix")
            self.assertEqual(
                stat.S_IMODE((out_fb / "pkg/bin/suid_exec").stat().st_mode),
                0o755)
            ta.safe_extract_zip(good, root / "out_nt", os_name="nt")

    def test_safe_extract_zip_rejects_traversal_collisions_and_bombs(
            self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            def _zip(name: str, fn: Callable[[zipfile.ZipFile], None]) -> Path:
                p = root / name
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", UserWarning)
                    with zipfile.ZipFile(p, "w") as zf:
                        fn(zf)
                return p

            bad_cases = (
                ("sym", lambda z: z.writestr(_zinfo("l", 0o120777 << 16),
                                             b"/etc/passwd")),
                ("fifo",
                 lambda z: z.writestr(_zinfo("p", 0o010644 << 16), b"")),
                ("dup", lambda z:
                 (z.writestr("a", b"1"), z.writestr("a", b"2"))),
                ("case", lambda z:
                 (z.writestr("bin/lean", b"1"), z.writestr("bin/LEAN", b"2"))),
                ("nfc_nfd", lambda z: (z.writestr("lib/caf\u00e9", b"1"),
                                       z.writestr("lib/cafe\u0301", b"2"))),
                ("f_then_d", lambda z:
                 (z.writestr("c", b"1"), z.writestr(zipfile.ZipInfo("c/"), b""))
                ),
                ("d_then_f", lambda z:
                 (z.writestr(zipfile.ZipInfo("c/"), b""), z.writestr("c", b"1"))
                ),
                ("f_parent", lambda z:
                 (z.writestr("A/b", b"1"), z.writestr("a/b/c", b"2"))),
                ("slip", lambda z: z.writestr("../esc.txt", b"x")),
            )
            for tag, builder in bad_cases:
                zp = _zip(f"{tag}.zip", builder)
                with self.assertRaises(tc.ToolchainIntegrityError, msg=tag):
                    ta.safe_extract_zip(zp, root / f"ext_{tag}")

            outside = root / "outside"
            outside.mkdir()
            stg_sym = root / "stg_sym"
            stg_sym.mkdir()
            (stg_sym / "sub").symlink_to(outside)
            nest_zip = _zip("nest.zip",
                            lambda z: z.writestr("sub/nested/pwn.txt", b"1"))
            with self.assertRaises(tc.ToolchainIntegrityError):
                ta.safe_extract_zip(nest_zip, stg_sym)
            self.assertFalse((outside / "nested").exists())

            dirty = root / "dirty"
            _touch(dirty / "clash", b"x")
            with self.assertRaises(tc.ToolchainIntegrityError):
                ta.safe_extract_zip(
                    _zip("df2.zip", lambda z: z.writestr("clash/sub", b"1")),
                    dirty)
            dirty2 = root / "dirty2"
            (dirty2 / "asdir").mkdir(parents=True)
            with self.assertRaises(tc.ToolchainIntegrityError):
                ta.safe_extract_zip(
                    _zip("dd.zip", lambda z: z.writestr("asdir", b"1")), dirty2)
            dirty3 = root / "dirty3"
            dirty3.mkdir()
            (dirty3 / "symf").symlink_to(outside)
            with self.assertRaises(tc.ToolchainIntegrityError):
                ta.safe_extract_zip(
                    _zip("sl.zip", lambda z: z.writestr("symf", b"1")), dirty3)

            enc = _zip("enc.zip", lambda z: z.writestr("a.txt", b"s"))
            raw = bytearray(enc.read_bytes())
            raw[raw.index(b"PK\x01\x02") + 8] |= 0x01
            raw[6] |= 0x01
            enc.write_bytes(bytes(raw))
            with self.assertRaises(tc.ToolchainIntegrityError):
                ta.safe_extract_zip(enc, root / "o_enc")

            big = _zip(
                "big.zip", lambda z:
                (z.writestr("a", b"x" * 20), z.writestr("b", b"y" * 20)))
            with self.assertRaises(tc.ToolchainIntegrityError):
                ta.safe_extract_zip(big,
                                    root / "o_cap",
                                    limits=tc.ZipSafetyLimits(max_entries=1))
            with self.assertRaises(tc.ToolchainIntegrityError):
                ta.safe_extract_zip(
                    big,
                    root / "o_eb",
                    limits=tc.ZipSafetyLimits(max_entry_bytes=10,
                                              max_total_bytes=100))
            with self.assertRaises(tc.ToolchainIntegrityError):
                ta.safe_extract_zip(big,
                                    root / "o_tb",
                                    limits=tc.ZipSafetyLimits(
                                        max_entry_bytes=25, max_total_bytes=30))

            real_is_rel = Path.is_relative_to
            stg_d = root / "o_dir_esc"
            stg_f = root / "o_file_esc"

            def _scoped_rel_dir(self_p: Path, other: Path) -> bool:
                if self_p.name == "esc_dir" and other == stg_d.resolve():
                    return False
                if self_p.name == "esc_f" and other == stg_f.resolve():
                    return False
                return real_is_rel(self_p, other)

            with patch.object(Path, "is_relative_to", _scoped_rel_dir):
                with self.assertRaises(tc.ToolchainIntegrityError):
                    ta.safe_extract_zip(
                        _zip(
                            "ed.zip", lambda z: z.writestr(
                                zipfile.ZipInfo("esc_dir/"), b"")), stg_d)
                with self.assertRaises(tc.ToolchainIntegrityError):
                    ta.safe_extract_zip(
                        _zip("ef.zip", lambda z: z.writestr("esc_f", b"1")),
                        stg_f)

            ok_zip = _zip("ok.zip", lambda z: z.writestr("f.txt", b"hello"))
            with self.assertRaises(tc.ToolchainIntegrityError):
                ta.safe_extract_zip(_touch(root / "bad.zip", b"junk"),
                                    root / "obad")
            closed_fds: list[int] = []
            real_close = os.close

            def _track_close(fd: int) -> None:
                closed_fds.append(fd)
                real_close(fd)

            with patch.object(ta.os, "fdopen",
                              side_effect=OSError("fdopen failed")), \
                 patch.object(ta.os, "close", side_effect=_track_close):
                with self.assertRaises(tc.ToolchainIntegrityError):
                    ta.safe_extract_zip(ok_zip, root / "o_fd")
            self.assertEqual(len(closed_fds), 1)

            bdir = root / "bomb"
            bdir.mkdir()
            fake_zf = types.SimpleNamespace(
                open=lambda info, mode: io.BytesIO(b"A" * 50))
            with self.assertRaises(tc.ToolchainIntegrityError):
                ta._extract_single_file(
                    fake_zf,  # type: ignore[arg-type]
                    zipfile.ZipInfo("b1"),
                    bdir / "b1",
                    ta.PurePosixPath("b1"),
                    0,
                    tc.ZipSafetyLimits(max_entry_bytes=10, max_total_bytes=100),
                    0,
                    "posix")
            with self.assertRaises(tc.ToolchainIntegrityError):
                ta._extract_single_file(
                    fake_zf,  # type: ignore[arg-type]
                    zipfile.ZipInfo("b2"),
                    bdir / "b2",
                    ta.PurePosixPath("b2"),
                    0,
                    tc.ZipSafetyLimits(max_entry_bytes=55, max_total_bytes=60),
                    20,
                    "posix")


def _zinfo(name: str, ext_attr: int) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name)
    info.external_attr = ext_attr
    return info


class ToolchainGcsTest(unittest.TestCase):
    """Covers `toolchain_gcs.py` two-step fetch, eviction, redirects & leaks."""

    def test_eager_host_validation_and_step1_happy_path(self) -> None:
        with self.assertRaises(tc.ToolchainIntegrityError):
            tc.GcsFetcher(gcs_host="evil.example.com")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            payload = _make_jar_bytes()
            spec = tc.ArtifactSpec("tla.jar",
                                   "1.7.4",
                                   "emu-next-bazel",
                                   "toolchains/tla.jar",
                                   sha256=_sha256(payload))
            env = {
                "OAUTH2_TOKEN": "keep-shared",
                tc.GCS_OAUTH_ENV_VAR: "tok-good"
            }
            tm = tc.create_gcs_token_manager(runner=FakeProcessRunner(),
                                             probe_roots=_isolated_roots(root),
                                             env=env)
            hdrs_seen: list[dict[str, str]] = []

            def _open(req: urllib.request.Request, *, timeout: float):
                self.assertEqual(timeout, 15.0)
                hdrs_seen.append({k.lower(): v for k, v in req.header_items()})
                return _FakeHttpResponse(
                    payload,
                    final_url="https://storage.googleapis.com/storage/v1/ok")

            fetcher = tc.GcsFetcher(token_manager=tm,
                                    urlopen=_open,
                                    policy=tc.GcsDownloadPolicy(
                                        timeout_sec=15.0, chunk_bytes=32))
            staged = fetcher.download_pinned(spec, root / "cache")
            self.assertEqual(staged.read_bytes(), payload)
            self.assertEqual(len(hdrs_seen), 1)
            self.assertNotIn("x-goog-user-project", hdrs_seen[0])
            self.assertEqual(env["OAUTH2_TOKEN"], "keep-shared")
            self.assertEqual(fetcher.last_attempts[0].outcome, "ok")
            self.assertIs(fetcher.token_manager, tm)

    def test_two_step_requester_pays_retry_before_eviction(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            payload = b"lean-bytes"
            spec = tc.ArtifactSpec("lean.zip",
                                   "4.33.0",
                                   "emu-next-bazel",
                                   "toolchains/lean.zip",
                                   sha256=_sha256(payload))
            env: dict[str, str] = {"GOOGLE_CLOUD_QUOTA_PROJECT": "emu-quota"}
            tm = OAuthTokenManager(scopes=[tc.GCS_READONLY_SCOPE],
                                   env_vars=[tc.GCS_OAUTH_ENV_VAR],
                                   runner=FakeProcessRunner(),
                                   probe_roots=_isolated_roots(root),
                                   env=env,
                                   google_auth_loader=lambda _: "tok-rp")
            err_ref: list[_TrackingHttpError] = []
            hdrs: list[dict[str, str]] = []

            def _open(req: urllib.request.Request, *, timeout: float):
                del timeout
                h = {k.lower(): v for k, v in req.header_items()}
                hdrs.append(h)
                if "x-goog-user-project" not in h:
                    self.assertNotIn("tok-rp", tm.rejected_tokens)
                    err = _TrackingHttpError(
                        400, "<Error><Code>UserProjectMissing</Code></Error>")
                    err_ref.append(err)
                    raise err
                return _FakeHttpResponse(payload)

            fetcher = tc.GcsFetcher(token_manager=tm, env=env, urlopen=_open)
            self.assertEqual(
                fetcher.download_pinned(spec, root / "dl").read_bytes(),
                payload)
            self.assertTrue(err_ref[0].was_closed)
            self.assertEqual(hdrs[1]["x-goog-user-project"], "emu-quota")
            self.assertEqual(env[tc.GCS_OAUTH_ENV_VAR], "tok-rp")
            self.assertNotIn("tok-rp", tm.rejected_tokens)

    def test_step2_eviction_empty_quota_and_404(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            payload = b"ok"
            spec = tc.ArtifactSpec("a.bin",
                                   "1",
                                   "emu-next-bazel",
                                   "a.bin",
                                   sha256=_sha256(payload))
            env = {tc.GCS_OAUTH_ENV_VAR: "Basic YWRtaW4="}
            tm = OAuthTokenManager(scopes=[tc.GCS_READONLY_SCOPE],
                                   env_vars=[tc.GCS_OAUTH_ENV_VAR],
                                   runner=FakeProcessRunner(),
                                   probe_roots=_isolated_roots(root),
                                   env=env,
                                   google_auth_loader=lambda _: "tok-next")

            def _open(req: urllib.request.Request, *, timeout: float):
                del timeout
                h = {k.lower(): v for k, v in req.header_items()}
                if h["authorization"] == "Basic YWRtaW4=":
                    if "x-goog-user-project" not in h:
                        raise _TrackingHttpError(
                            403,
                            json.dumps({
                                "error": {
                                    "message":
                                        "Bucket is a requester pays bucket."
                                }
                            }))
                    raise _TrackingHttpError(403, "serviceusage.services.use")
                return _FakeHttpResponse(payload)

            f = tc.GcsFetcher(token_manager=tm,
                              quota_project="p",
                              urlopen=_open)
            self.assertEqual(
                f.download_pinned(spec, root / "d").read_bytes(), payload)
            self.assertIn("Basic YWRtaW4=", tm.rejected_tokens)
            self.assertEqual([a.outcome for a in f.last_attempts],
                             ["user_project_missing", "auth_rejected", "ok"])

            with self.assertRaises(tc.ToolchainAuthError):
                tc.GcsFetcher(
                    token_manager=_FakeTokenManager(
                        ["t"]),  # type: ignore[arg-type]
                    quota_project="  ",
                    urlopen=_raise(
                        _TrackingHttpError(400,
                                           "<Code>UserProjectMissing</Code>"))
                ).download_pinned(spec, root / "d2")

            tm_404 = _FakeTokenManager(["t1"])
            step = [0]

            def _rp_404(req: urllib.request.Request, *, timeout: float):
                del req, timeout
                step[0] += 1
                if step[0] == 1:
                    raise _TrackingHttpError(400,
                                             "<Code>UserProjectMissing</Code>")
                raise _TrackingHttpError(404, "missing Bearer secret_val")

            with self.assertRaises(tc.ToolchainError) as ctx:
                tc.GcsFetcher(
                    token_manager=tm_404,  # type: ignore[arg-type]
                    quota_project="q",
                    urlopen=_rp_404).download_pinned(spec, root / "d3")
            self.assertEqual(tm_404.evicted, [])
            self.assertNotIn("secret_val", ctx.exception.message)

    def test_auth_eviction_token_limit_and_duplicate_skip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            spec = tc.ArtifactSpec("a.bin",
                                   "1",
                                   "emu-next-bazel",
                                   "a.bin",
                                   sha256=_sha256(b"x"))
            raised_403s: list[_TrackingHttpError] = []

            def always_403(req, *, timeout):
                del req, timeout
                err = _TrackingHttpError(
                    403, "serviceusage.services.use " + "x" * 300)
                raised_403s.append(err)
                raise err

            tm_lim = _FakeTokenManager(["t1", "t2", "t3"])
            with self.assertRaises(tc.ToolchainAuthError) as ctx:
                tc.GcsFetcher(
                    token_manager=tm_lim,  # type: ignore[arg-type]
                    policy=tc.GcsDownloadPolicy(max_token_attempts=1),
                    urlopen=always_403).download_pinned(spec, root / "d1")
            self.assertEqual(tm_lim.yield_count, 1)
            self.assertEqual(ctx.exception.details["attempted_count"], 1)

            tm_dup = _FakeTokenManager(["d1", "d1", "d2"], honor_rejected=False)
            fetcher = tc.GcsFetcher(
                token_manager=tm_dup,  # type: ignore[arg-type]
                urlopen=always_403)
            with self.assertRaises(tc.ToolchainAuthError):
                fetcher.download_pinned(spec, root / "d2")
            self.assertEqual(tm_dup.evicted, ["d1", "d2"])
            self.assertTrue(
                fetcher.last_attempts[0].error_summary.endswith("..."))
            self.assertTrue(all(e.was_closed for e in raised_403s))

            with self.assertRaises(tc.ToolchainAuthError):
                tc.GcsFetcher(
                    token_manager=_FakeTokenManager(
                        []),  # type: ignore[arg-type]
                    urlopen=always_403).download_pinned(spec, root / "d3")
            tm_400 = _FakeTokenManager(["tok"])
            with self.assertRaises(tc.ToolchainError):
                tc.GcsFetcher(
                    token_manager=tm_400,  # type: ignore[arg-type]
                    urlopen=_raise(_TrackingHttpError(
                        400, "bad query"))).download_pinned(spec, root / "d4")
            self.assertEqual(tm_400.evicted, [])

    def test_redirects_response_close_fd_leaks_and_http_exceptions(
            self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            payload = b"exact-bytes"
            spec = tc.ArtifactSpec("a.bin",
                                   "1",
                                   "emu-next-bazel",
                                   "a.bin",
                                   sha256=_sha256(payload))
            tm = _FakeTokenManager(["tok"])
            dl = root / "dl"

            resp_esc = _FakeHttpResponse(payload,
                                         final_url="https://evil.com/x")
            with self.assertRaises(tc.ToolchainIntegrityError):
                tc.GcsFetcher(
                    token_manager=tm,  # type: ignore[arg-type]
                    urlopen=lambda r, timeout: resp_esc).download_pinned(
                        spec, dl)
            self.assertTrue(resp_esc.closed)

            handler = tgcs._AllowlistedRedirectHandler(
                frozenset({"storage.googleapis.com", "mirror.example.com"}))
            orig_req = urllib.request.Request(
                "https://storage.googleapis.com/storage/v1/b/x/o/y",
                headers={
                    "Authorization": "Bearer secret",
                    "X-Goog-User-Project": "proj",
                })
            same = handler.redirect_request(
                orig_req, io.BytesIO(), 302, "Found", {},
                "https://storage.googleapis.com/other")
            self.assertIsNotNone(same)
            same_keys = {k.lower() for k, _ in same.header_items()
                        }  # type: ignore[union-attr]
            self.assertIn("authorization", same_keys)
            cross = handler.redirect_request(
                orig_req, io.BytesIO(), 302, "Found", {},
                "https://mirror.example.com/other")
            self.assertIsNotNone(cross)
            cross_keys = {k.lower() for k, _ in cross.header_items()
                         }  # type: ignore[union-attr]
            self.assertNotIn("authorization", cross_keys)
            self.assertNotIn("x-goog-user-project", cross_keys)
            with self.assertRaises(tc.ToolchainIntegrityError):
                handler.redirect_request(orig_req, io.BytesIO(), 302, "Found",
                                         {}, "https://untrusted.com/steal")

            for net_exc in (http.client.IncompleteRead(b"part", 10),
                            urllib.error.URLError("offline")):
                with self.assertRaises(tc.ToolchainError) as ctx:
                    tc.GcsFetcher(
                        token_manager=tm,  # type: ignore[arg-type]
                        urlopen=_raise(net_exc)).download_pinned(spec, dl)
                self.assertEqual(ctx.exception.error_code,
                                 "TOOLCHAIN_NETWORK_ERROR")

            with self.assertRaises(tc.ToolchainError):
                tc.GcsFetcher(
                    token_manager=tm,  # type: ignore[arg-type]
                    urlopen=lambda r, timeout: _FakeHttpResponse(
                        b"miss", status=404)).download_pinned(spec, dl)
            with self.assertRaises(tc.ToolchainIntegrityError):
                tc.GcsFetcher(
                    token_manager=tm,  # type: ignore[arg-type]
                    urlopen=lambda r, timeout: _FakeHttpResponse(b"wrong")
                ).download_pinned(spec, dl)
            with self.assertRaises(tc.ToolchainIntegrityError):
                tc.GcsFetcher(
                    token_manager=tm,  # type: ignore[arg-type]
                    policy=tc.GcsDownloadPolicy(max_download_bytes=3),
                    urlopen=lambda r, timeout: _FakeHttpResponse(payload)
                ).download_pinned(spec, dl)
            with self.assertRaises(tc.ToolchainIntegrityError):
                tc.GcsFetcher(
                    token_manager=tm,  # type: ignore[arg-type]
                    urlopen=lambda r, timeout: _FakeHttpResponse(
                        b"", status="ok", chunk_override=["str"])
                ).download_pinned(spec, dl)
            self.assertEqual(list(dl.glob(".staging-*")), [])
            self.assertEqual(tm.saved, [])

            closed: list[int] = []
            opened_dl: set[int] = set()
            real_open = os.open
            real_fdopen = os.fdopen
            real_close = os.close
            dl_prefix = os.fspath(dl) + os.sep

            def _track_dl_open(path: str, flags: int, md: int = 0o777) -> int:
                fd = real_open(path, flags, md)
                if path.startswith(dl_prefix):
                    opened_dl.add(fd)
                return fd

            def _fail_dl_fdopen(fd: int, m: str, *a: object, **kw: object):
                if fd in opened_dl:
                    raise OSError("fdopen")
                return real_fdopen(fd, m, *a, **kw)

            def _track_dl_close(fd: int) -> None:
                if fd in opened_dl:
                    closed.append(fd)
                real_close(fd)

            with patch.object(tgcs_http.os, "open",
                              side_effect=_track_dl_open), \
                 patch.object(tgcs_http.os,
                              "fdopen",
                              side_effect=_fail_dl_fdopen), \
                 patch.object(tgcs_http.os,
                              "close",
                              side_effect=_track_dl_close):
                with self.assertRaises(tc.ToolchainError) as fd_ctx:
                    tc.GcsFetcher(
                        token_manager=tm,  # type: ignore[arg-type]
                        urlopen=lambda r, timeout: _FakeHttpResponse(payload)
                    ).download_pinned(spec, dl)
            self.assertEqual(fd_ctx.exception.error_code,
                             "TOOLCHAIN_STORAGE_ERROR")
            self.assertEqual(len(closed), 1)
            self.assertEqual(list(dl.glob(".staging-*")), [])

            bad_http = urllib.error.HTTPError("https://x", 500, "e", {}, None)
            bad_http.read = _raise(
                OSError("closed"))  # type: ignore[method-assign]
            self.assertEqual(tgcs._read_http_error_body(bad_http, 16), "")
            fake_opener = types.SimpleNamespace(
                open=lambda r, timeout: _FakeHttpResponse(payload))
            with patch.object(urllib.request,
                              "build_opener",
                              return_value=fake_opener):
                out = tc.GcsFetcher(
                    token_manager=_FakeTokenManager(
                        ["t"]),  # type: ignore[arg-type]
                    ssl_context_factory=lambda:
                    None  # type: ignore[arg-type,return-value]
                ).download_pinned(spec, root / "d_ssl")
                self.assertEqual(out.read_bytes(), payload)

            with self.assertRaises(tc.ToolchainIntegrityError):
                tc.GcsFetcher(
                    token_manager=tm).download_pinned(  # type: ignore[arg-type]
                        tc.ArtifactSpec("u.bin", "1", "emu-next-bazel",
                                        "u.bin"), dl)


class ToolchainResolverTest(unittest.TestCase):
    """Covers `ToolchainResolver` Java/TLC/Lean/Z3, races, and `doctor`."""

    def test_java_probe_order_and_failures(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            emu = root / "emu"
            studio = root / "studio"
            j17 = _touch(emu / "prebuilts/studio/jdk/jdk17/linux/bin/java")
            j21 = _touch(studio /
                         "prebuilts/studio/jdk/jbr-next/linux/bin/java")
            j25 = _touch(studio / "prebuilts/studio/jdk/jbr25/linux/bin/java")
            j27 = _touch(root / "buildtools/java")
            j8 = _touch(root / "path/java8")
            runner = FakeProcessRunner()
            for p, ver in ((j25, "25.0.4.1"), (j21, "21.0.10"), (j17, "17.0.6"),
                           (j27, "27.0.1")):
                runner.register_prefix([str(p), "-version"],
                                       ProcessResult(
                                           args=(),
                                           stderr=f'openjdk version "{ver}"\n'))
            runner.register_prefix([str(j8), "-version"],
                                   ProcessResult(
                                       args=(),
                                       stderr='java version "1.8.0_402"\n'))
            plat = tc.normalize_host_platform("Linux", "x86_64")
            r = tc.ToolchainResolver(cache_dir=root / "c",
                                     workspace_roots=[emu, studio],
                                     runner=runner,
                                     env={},
                                     platform_info=plat,
                                     glinux_java_bin=j27,
                                     which_fn=lambda n: str(j8)
                                     if n == "java" else None)
            self.assertEqual(r.resolve_java().major, 25)
            j25.unlink()
            self.assertEqual(r.resolve_java().major, 21)
            self.assertEqual(
                r.resolve_java(required_classfile_major=71).major, 27)
            j21.unlink()
            self.assertEqual(r.resolve_java().major, 17)
            j17.unlink()
            self.assertEqual(r.resolve_java().major, 27)

            mac = tc.normalize_host_platform("Darwin", "arm64")
            mac_paths = [
                p for p, _, _ in tc.iter_jdk_candidates(
                    [studio], mac, which_fn=lambda _: None)
            ]
            self.assertIn(
                studio /
                "prebuilts/studio/jdk/jbr25/mac-arm64/Contents/Home/bin/java",
                mac_paths)
            self.assertEqual(
                tc.iter_jdk_candidates([], plat, which_fn=lambda _: None)[0][0],
                Path(tc.GLINUX_JAVA_BIN))

            self.assertEqual(
                r.resolve_java(explicit_java_bin=j27).source,
                tc.ResolutionSource.EXPLICIT)
            with self.assertRaises(tc.ToolchainError):
                r.resolve_java(explicit_java_bin=j8)
            r_env = tc.ToolchainResolver(cache_dir=root / "c",
                                         runner=runner,
                                         env={tc.ENV_JAVA_OVERRIDE: str(j27)},
                                         platform_info=plat)
            self.assertEqual(r_env.resolve_java().source,
                             tc.ResolutionSource.ENV_OVERRIDE)
            with self.assertRaises(tc.ToolchainError):
                tc.ToolchainResolver(cache_dir=root / "c",
                                     runner=runner,
                                     env={
                                         tc.ENV_JAVA_OVERRIDE: str(j8)
                                     },
                                     platform_info=plat).resolve_java()

            fr = FakeProcessRunner()
            f_paths = [_touch(root / f"bad_{i}") for i in range(4)]
            fr.register_prefix([str(f_paths[0]), "-version"],
                               ProcessResult(args=(),
                                             timed_out=True,
                                             returncode=124))
            fr.register_prefix([str(f_paths[1]), "-version"],
                               ProcessResult(args=(), returncode=2))
            fr.register_prefix([str(f_paths[2]), "-version"],
                               ProcessResult(args=(), stdout="garbage"))
            fr.register_prefix([str(f_paths[3]), "-version"],
                               _raise(OSError("exec")))
            for fp in f_paths:
                with self.assertRaises(tc.ToolchainError):
                    tc.resolve_java(workspace_roots=[],
                                    platform_info=plat,
                                    runner=fr,
                                    env={},
                                    glinux_java_bin=fp,
                                    which_fn=lambda _: None)
            with self.assertRaises(tc.ToolchainError):
                tc.resolve_java(workspace_roots=[],
                                platform_info=plat,
                                runner=runner,
                                env={},
                                glinux_java_bin="",
                                which_fn=lambda _: None)

    def test_tlc_pair_selects_higher_jdk_for_classfile_69_jar(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            emu = root / "emu"
            j17 = _touch(emu / "prebuilts/studio/jdk/jdk17/linux/bin/java")
            j27 = _touch(root / "buildtools/java")
            runner = FakeProcessRunner()
            runner.register_prefix([str(j17), "-version"],
                                   ProcessResult(
                                       args=(),
                                       stderr='openjdk version "17.0.6"\n'))
            runner.register_prefix([str(j27), "-version"],
                                   ProcessResult(
                                       args=(),
                                       stderr='openjdk version "27.0.1"\n'))
            jar69 = _touch(root / "libtlatools.jar",
                           _make_jar_bytes(tlc_major=69))
            r = tc.ToolchainResolver(cache_dir=root / "c",
                                     workspace_roots=[emu],
                                     runner=runner,
                                     env={},
                                     platform_info=tc.normalize_host_platform(
                                         "Linux", "x86_64"),
                                     glinux_java_bin=j27,
                                     which_fn=lambda _: None)
            java_res, jar_res = r.resolve_tlc_pair(explicit_jar=jar69)
            self.assertEqual(java_res.major, 27)
            self.assertEqual(jar_res.max_classfile_major, 69)
            with self.assertRaises(tc.ToolchainIntegrityError):
                r.resolve_tlc_pair(explicit_java_bin=j17, explicit_jar=jar69)

    def test_tla2tools_cache_tamper_symlinks_and_injected_fetcher(self) -> None:
        with tempfile.TemporaryDirectory(prefix="tla_测试_🚀_é_") as td:
            root = Path(td)
            jar52 = _make_jar_bytes(tlc_major=52)
            sha52 = _sha256(jar52)
            jar69 = _make_jar_bytes(tlc_major=69)
            manifest = tc.default_toolchain_manifest(tla2tools_sha256=sha52)
            j17_bin = _touch(root / "jdk17/bin/java")
            runner = FakeProcessRunner()
            runner.register_prefix([str(j17_bin), "-version"],
                                   ProcessResult(
                                       args=(),
                                       stderr='openjdk version "17.0.6"\n'))
            fetches = [0]

            def _open(req, *, timeout):
                del req, timeout
                fetches[0] += 1
                return _FakeHttpResponse(jar52)

            env = {tc.GCS_OAUTH_ENV_VAR: "tok-1"}
            fetcher = tc.GcsFetcher(token_manager=tc.create_gcs_token_manager(
                runner=runner, probe_roots=_isolated_roots(root), env=env),
                                    urlopen=_open)
            cache = root / "cache_测试_🚀_é"
            r = tc.ToolchainResolver(cache_dir=cache,
                                     manifest=manifest,
                                     runner=runner,
                                     fetcher=fetcher,
                                     env=env,
                                     glinux_java_bin="",
                                     which_fn=lambda _: None)
            self.assertEqual(r.cache_dir, cache)
            self.assertIs(r.manifest, manifest)
            self.assertIsNotNone(r.platform_info)
            self.assertIsNotNone(r.token_manager)
            with self.assertRaises(tc.ToolchainError):
                r.resolve_tla2tools(allow_download=False)

            java17 = r.resolve_java(explicit_java_bin=j17_bin)
            p69 = _touch(root / "libtlatools.jar", jar69)
            p52 = _touch(root / "ok52.jar", jar52)
            with self.assertRaises(tc.ToolchainIntegrityError):
                r.resolve_tla2tools(explicit_jar=p69, java=java17)
            with self.assertRaises(tc.ToolchainIntegrityError):
                tjava.validate_tla2tools_jar(
                    p69,
                    version="1.7.4",
                    source=tc.ResolutionSource.EXPLICIT,
                    expected_max_classfile=52)
            with self.assertRaises(tc.ToolchainIntegrityError):
                tjava.validate_tla2tools_jar(
                    root / "missing.jar",
                    version="1.7.4",
                    source=tc.ResolutionSource.EXPLICIT)
            tc.assert_java_jar_compatible(java17, 61, jar_path="ok.jar")

            self.assertEqual(
                r.resolve_tla2tools(explicit_jar=p52, java=java17).source,
                tc.ResolutionSource.EXPLICIT)
            env[tc.ENV_TLA2TOOLS_OVERRIDE] = str(p52)
            self.assertEqual(
                r.resolve_tla2tools(java=java17).source,
                tc.ResolutionSource.ENV_OVERRIDE)
            env.pop(tc.ENV_TLA2TOOLS_OVERRIDE)

            _, t_res = r.resolve_tlc_pair(explicit_java_bin=j17_bin)
            self.assertEqual(t_res.source, tc.ResolutionSource.GCS_DOWNLOAD)
            self.assertEqual(len(r.last_gcs_attempts), 1)
            self.assertEqual(
                r.resolve_tla2tools(java=java17).source,
                tc.ResolutionSource.CACHE_HIT)
            self.assertEqual(fetches[0], 1)
            self.assertEqual(
                r.resolve_tla2tools(java=java17, force_refresh=True).source,
                tc.ResolutionSource.GCS_DOWNLOAD)
            self.assertEqual(fetches[0], 2)

            Path(t_res.path).write_bytes(b"tampered")
            with self.assertRaises(tc.ToolchainIntegrityError):
                r.resolve_tla2tools(java=java17)
            Path(t_res.path).unlink()
            self.assertEqual(
                r.resolve_tla2tools(java=java17).source,
                tc.ResolutionSource.GCS_DOWNLOAD)
            real_jar = Path(t_res.path)
            real_jar.unlink()
            real_jar.symlink_to(p52)
            with self.assertRaises(tc.ToolchainIntegrityError):
                r.resolve_tla2tools(java=java17)
            real_jar.unlink()
            tla_link = root / "sym_cache"
            (root / "real_target").mkdir()
            tla_link.symlink_to(root / "real_target")
            with self.assertRaises(tc.ToolchainIntegrityError):
                tc.ToolchainResolver(cache_dir=tla_link,
                                     manifest=manifest,
                                     env=env).resolve_tla2tools()

            bad_m = tc.default_toolchain_manifest(
                tla2tools_sha256=_sha256(jar69), tla2tools_max_classfile=52)
            with self.assertRaises(tc.ToolchainIntegrityError):
                tc.ToolchainResolver(
                    cache_dir=root / "c_bad",
                    manifest=bad_m,
                    env={
                        tc.GCS_OAUTH_ENV_VAR: "t"
                    },
                    probe_roots=_isolated_roots(root),
                    urlopen=lambda req, timeout: _FakeHttpResponse(
                        jar69)).resolve_tla2tools()
            self.assertEqual(list((root / "c_bad/tlaplus").glob(".staging-*")),
                             [])

            unpin = tc.default_toolchain_manifest(tla2tools_sha256=None)
            self.assertIsNone(
                tcache.try_cached_tla2tools(root / "x/y",
                                            unpin.tla2tools,
                                            None,
                                            max_entries=10))
            with self.assertRaises(tc.ToolchainIntegrityError):
                tc.ToolchainResolver(cache_dir=root / "cu",
                                     manifest=unpin,
                                     env={}).resolve_tla2tools()

    def test_concurrent_tla2tools_barrier_single_download(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            jar52 = _make_jar_bytes(tlc_major=52)
            manifest = tc.default_toolchain_manifest(
                tla2tools_sha256=_sha256(jar52))
            count_lock = threading.Lock()
            downloads = [0]
            barrier = threading.Barrier(4)

            def _urlopen(req, *, timeout):
                del req, timeout
                time.sleep(0.05)
                with count_lock:
                    downloads[0] += 1
                return _FakeHttpResponse(jar52)

            r = tc.ToolchainResolver(cache_dir=root / "conc",
                                     manifest=manifest,
                                     env={tc.GCS_OAUTH_ENV_VAR: "tok"},
                                     probe_roots=_isolated_roots(root),
                                     urlopen=_urlopen)
            results: list[tc.TlaToolsResolution] = []
            errs: list[BaseException] = []

            def _worker() -> None:
                try:
                    barrier.wait(timeout=5.0)
                    results.append(r.resolve_tla2tools())
                except BaseException as exc:  # pragma: no cover
                    errs.append(exc)

            threads = [threading.Thread(target=_worker) for _ in range(4)]
            for th in threads:
                th.start()
            for th in threads:
                th.join(timeout=10.0)
            self.assertEqual(errs, [])
            self.assertEqual(downloads[0], 1)
            counts = Counter(x.source for x in results)
            self.assertEqual(counts[tc.ResolutionSource.GCS_DOWNLOAD], 1)
            self.assertEqual(counts[tc.ResolutionSource.CACHE_HIT], 3)

    def test_concurrent_lean_cross_tag_staging_isolation(self) -> None:
        """Sibling tag fetches keep each other's staging dirs intact."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lin_zip = _make_lean_zip_bytes(root_prefix="lean-4.35.0-linux")
            win_zip = _make_lean_zip_bytes(root_prefix="lean-4.35.0-windows",
                                           exe_suffix=".exe")
            manifest = tc.default_toolchain_manifest(lean_sha256_by_platform={
                "linux": _sha256(lin_zip),
                "windows": _sha256(win_zip),
            })
            barrier = threading.Barrier(2)

            def _urlopen(req: urllib.request.Request, *, timeout: float):
                del timeout
                barrier.wait(timeout=5.0)
                if "windows" in req.full_url:
                    return _FakeHttpResponse(win_zip)
                return _FakeHttpResponse(lin_zip)

            r = tc.ToolchainResolver(cache_dir=root / "iso",
                                     manifest=manifest,
                                     env={tc.GCS_OAUTH_ENV_VAR: "tok"},
                                     probe_roots=_isolated_roots(root),
                                     urlopen=_urlopen)
            out: dict[str, tc.LeanResolution] = {}
            errs: list[BaseException] = []

            def _run(tag: str) -> None:
                try:
                    out[tag] = r.resolve_lean(platform_tag=tag)
                except BaseException as exc:  # pragma: no cover
                    errs.append(exc)

            t1 = threading.Thread(target=_run, args=("linux",))
            t2 = threading.Thread(target=_run, args=("windows",))
            t1.start()
            t2.start()
            t1.join(timeout=10.0)
            t2.join(timeout=10.0)
            self.assertEqual(errs, [])
            self.assertTrue(Path(out["linux"].lean_bin).is_file())
            self.assertTrue(out["windows"].lean_bin.endswith("lean.exe"))
            self.assertEqual(list((root / "iso/lean4").glob(".staging-*")), [])
            self.assertEqual(list((root / "iso/lean4").glob(".stale-*")), [])

            jar52 = _make_jar_bytes(tlc_major=52)
            jar_spec = tc.default_toolchain_manifest(
                tla2tools_sha256=_sha256(jar52)).tla2tools
            tla_dir = root / "dcl_tla"
            real_lock = tcache.advisory_file_lock

            @contextlib.contextmanager
            def _drop_jar_on_lock(lock_path: Path, **kw):
                with real_lock(lock_path, **kw):
                    _touch(tla_dir / jar_spec.name, jar52)
                    assert jar_spec.sha256 is not None
                    tlock.write_complete_marker(
                        tlock.complete_marker_path(tla_dir, jar_spec.sha256), {
                            "artifact": jar_spec.name,
                            "sha256": jar_spec.sha256,
                        })
                    yield

            r_dcl = tc.ToolchainResolver(cache_dir=root / "dcl_unused",
                                         manifest=manifest,
                                         env={tc.GCS_OAUTH_ENV_VAR: "tok"},
                                         probe_roots=_isolated_roots(root),
                                         urlopen=_raise(
                                             AssertionError("no fetch")))
            cfg_dcl = tcache.CacheFetchConfig(fetcher=tc.GcsFetcher(
                token_manager=OAuthTokenManager(
                    env={tc.GCS_OAUTH_ENV_VAR: "tok"},
                    probe_roots=_isolated_roots(root)),
                urlopen=_raise(AssertionError("no fetch"))),
                                              limits=tc.ZipSafetyLimits(),
                                              allow_download=True,
                                              force_refresh=False,
                                              user_token=None,
                                              lock_timeout_sec=5.0,
                                              probe_timeout_sec=5.0)
            with patch.object(tcache, "advisory_file_lock", _drop_jar_on_lock):
                tla_hit = tcache.fetch_and_cache_tla2tools(
                    tla_dir, jar_spec, None, cfg_dcl)
            self.assertEqual(tla_hit.source, tc.ResolutionSource.CACHE_HIT)

            lean_root = root / "dcl_lean"
            lin_spec = manifest.lean_archives["linux"]
            src_dest = Path(out["linux"].root_dir)
            dcl_dest = lean_root / f"lean-{lin_spec.version}-linux"

            @contextlib.contextmanager
            def _populate_lean_on_lock(lock_path: Path, **kw):
                with real_lock(lock_path, **kw):
                    if not dcl_dest.exists():
                        shutil.copytree(src_dest, dcl_dest)
                    yield

            with patch.object(tcache, "advisory_file_lock",
                              _populate_lean_on_lock):
                lean_hit = tcache.fetch_and_cache_lean(
                    lean_root,
                    lin_spec,
                    tparse.normalize_host_platform("linux", "x86_64"),
                    "linux",
                    cfg_dcl,
                    require_cadical=True,
                    runner=r_dcl._runner,
                    probe_version=False)
            self.assertEqual(lean_hit.source, tc.ResolutionSource.CACHE_HIT)

    def test_lean_install_integrity_markers_cadical_and_probes(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lean_测试_🚀_é_") as td:
            root = Path(td)
            z_bytes = _make_lean_zip_bytes(extra_unicode=True)
            z_sha = _sha256(z_bytes)
            manifest = tc.default_toolchain_manifest(
                lean_sha256_by_platform={"linux": z_sha})
            plat = tc.normalize_host_platform("Linux", "x86_64")
            runner = FakeProcessRunner()
            runner.set_default_response(
                stdout="Lean (version 4.33.0, x86_64-unknown-linux-gnu)")
            cache = root / "cache_测试_🚀_é"
            dl = [0]

            def _open(req, *, timeout):
                del req, timeout
                dl[0] += 1
                return _FakeHttpResponse(z_bytes)

            r = tc.ToolchainResolver(cache_dir=cache,
                                     manifest=manifest,
                                     runner=runner,
                                     env={tc.GCS_OAUTH_ENV_VAR: "tok"},
                                     platform_info=plat,
                                     probe_roots=_isolated_roots(root),
                                     urlopen=_open)
            with self.assertRaises(tc.ToolchainError):
                r.resolve_lean(allow_download=False)
            inst = r.resolve_lean(probe_version=True)
            self.assertEqual(inst.source, tc.ResolutionSource.GCS_DOWNLOAD)
            self.assertEqual(inst.version, "4.33.0")
            self.assertEqual(list((cache / "lean4").glob(".staging-*")), [])
            self.assertEqual(list((cache / "lean4").glob(".stale-*")), [])
            self.assertTrue((Path(inst.lib_dir) / "测试_🚀_é.olean").is_file())
            self.assertEqual(
                r.resolve_lean(probe_version=True).source,
                tc.ResolutionSource.CACHE_HIT)
            self.assertEqual(dl[0], 1)
            self.assertEqual(
                r.resolve_lean(force_refresh=True).source,
                tc.ResolutionSource.GCS_DOWNLOAD)
            self.assertEqual(list((cache / "lean4").glob(".stale-*")), [])

            marker = tc.complete_marker_path(Path(inst.root_dir), z_sha)
            saved_marker = marker.read_text(encoding="utf-8")
            marker.write_text(json.dumps({"sha256": z_sha}), encoding="utf-8")
            with self.assertRaises(tc.ToolchainIntegrityError):
                r.resolve_lean()
            marker.write_text(json.dumps({
                "sha256": z_sha,
                "lean_bin_sha256": _sha256(Path(inst.lean_bin).read_bytes())
            }),
                              encoding="utf-8")
            with self.assertRaises(tc.ToolchainIntegrityError):
                r.resolve_lean()
            marker.write_text(saved_marker, encoding="utf-8")

            cad = Path(inst.cadical_bin or "")
            cad_orig = cad.read_bytes()
            cad.write_bytes(b"pwned-cadical")
            with self.assertRaises(tc.ToolchainIntegrityError):
                r.resolve_lean()
            cad.write_bytes(cad_orig)
            real_bin = Path(inst.root_dir) / "bin"
            moved_bin = root / "moved_bin"
            real_bin.rename(moved_bin)
            real_bin.symlink_to(moved_bin)
            with self.assertRaises(tc.ToolchainIntegrityError):
                r.resolve_lean()
            real_bin.unlink()
            moved_bin.rename(real_bin)

            unpin = tc.ToolchainResolver(cache_dir=root / "cu",
                                         manifest=tc.default_toolchain_manifest(
                                             lean_sha256_by_platform=None),
                                         platform_info=plat,
                                         env={tc.GCS_OAUTH_ENV_VAR: "t"},
                                         urlopen=_open)
            self.assertIsNone(
                tcache.try_cached_lean(root / "a/b/c",
                                       unpin.manifest.lean_archives["linux"],
                                       plat,
                                       "linux",
                                       require_cadical=True,
                                       runner=runner,
                                       probe_version=False))
            with self.assertRaises(tc.ToolchainIntegrityError):
                unpin.resolve_lean()

            empty_zip = _make_jar_bytes({"misc/x.txt": b"nope"})
            r_bad = tc.ToolchainResolver(
                cache_dir=root / "c_bad",
                manifest=tc.default_toolchain_manifest(
                    lean_sha256_by_platform={"linux": _sha256(empty_zip)}),
                platform_info=plat,
                env={tc.GCS_OAUTH_ENV_VAR: "t"},
                probe_roots=_isolated_roots(root),
                urlopen=lambda req, timeout: _FakeHttpResponse(empty_zip))
            with self.assertRaises(tc.ToolchainIntegrityError):
                r_bad.resolve_lean()
            self.assertEqual(list((root / "c_bad/lean4").glob(".staging-*")),
                             [])

            sub_d = root / "sub_find"
            _touch(sub_d / "custom/bin/lean", b"x")
            (sub_d / "custom/lib").mkdir(parents=True)
            self.assertEqual(ttools.find_lean_root_in_dir(sub_d, plat),
                             sub_d / "custom")
            self.assertIsNone(ttools.find_lean_root_in_dir(root / "no", plat))
            for err_res in (
                    _raise(OSError("exec")),
                    ProcessResult(args=(), timed_out=True, returncode=124),
                    ProcessResult(args=(), returncode=127),
                    ProcessResult(args=(), stdout="not lean"),
            ):
                bad_r = FakeProcessRunner()
                bad_r.register_prefix(
                    [str(sub_d / "custom/bin/lean"), "--version"], err_res)
                with self.assertRaises(tc.ToolchainIntegrityError):
                    ttools.probe_lean_version(sub_d / "custom/bin/lean", bad_r)

            env_r = tc.ToolchainResolver(
                cache_dir=root / "ce",
                platform_info=plat,
                env={tc.ENV_LEAN_OVERRIDE: str(sub_d / "custom")})
            self.assertEqual(
                env_r.resolve_lean(require_cadical=False).source,
                tc.ResolutionSource.ENV_OVERRIDE)
            self.assertIsNone(
                env_r.resolve_lean(explicit_lean_bin=sub_d / "custom/bin/lean",
                                   require_cadical=False).cadical_bin)
            for bad_p in (_touch(root / "stray/lean"),
                          _touch(root / "nolib/bin/lean"), root / "missing"):
                with self.assertRaises(tc.ToolchainIntegrityError):
                    r.resolve_lean(explicit_lean_bin=bad_p)
            empty_d = root / "ed"
            empty_d.mkdir()
            with self.assertRaises(tc.ToolchainIntegrityError):
                r.resolve_lean(explicit_lean_bin=empty_d)
            with self.assertRaises(tc.ToolchainIntegrityError):
                r.resolve_lean(explicit_lean_bin=sub_d / "custom",
                               require_cadical=True)
            with self.assertRaises(tc.ToolchainError):
                r.resolve_lean(platform_tag="freebsd")

            nocad_z = _make_lean_zip_bytes(include_cadical=False)
            nocad_sha = _sha256(nocad_z)
            rc = tc.ToolchainResolver(
                cache_dir=root / "cnocad",
                manifest=tc.default_toolchain_manifest(
                    lean_sha256_by_platform={"linux": nocad_sha}),
                platform_info=plat,
                env={tc.GCS_OAUTH_ENV_VAR: "t"},
                probe_roots=_isolated_roots(root),
                urlopen=lambda req, timeout: _FakeHttpResponse(nocad_z))
            self.assertIsNone(
                rc.resolve_lean(require_cadical=False).cadical_bin)

            race_c = root / "lean_race"
            race_bar = threading.Barrier(2)
            race_dl = [0]

            def _slow_open(req, *, timeout):
                del req, timeout
                time.sleep(0.05)
                race_dl[0] += 1
                return _FakeHttpResponse(z_bytes)

            r_race = tc.ToolchainResolver(cache_dir=race_c,
                                          manifest=manifest,
                                          platform_info=plat,
                                          env={tc.GCS_OAUTH_ENV_VAR: "t"},
                                          probe_roots=_isolated_roots(root),
                                          urlopen=_slow_open)
            got_r: list[tc.LeanResolution] = []

            def _rw() -> None:
                race_bar.wait(timeout=5.0)
                got_r.append(r_race.resolve_lean())

            threads = [threading.Thread(target=_rw) for _ in range(2)]
            for th in threads:
                th.start()
            for th in threads:
                th.join(timeout=10.0)
            self.assertEqual(race_dl[0], 1)
            self.assertEqual(
                Counter(x.source for x in got_r), {
                    tc.ResolutionSource.GCS_DOWNLOAD: 1,
                    tc.ResolutionSource.CACHE_HIT: 1
                })

    def test_default_manifest_lean_download_enforces_pinned_digest(
            self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            requested: list[str] = []

            def _open(req: urllib.request.Request, *, timeout: float):
                del timeout
                requested.append(req.full_url)
                return _FakeHttpResponse(_make_lean_zip_bytes())

            resolver = tc.ToolchainResolver(
                cache_dir=root / "cache",
                platform_info=tc.normalize_host_platform("Linux", "x86_64"),
                env={tc.GCS_OAUTH_ENV_VAR: "tok"},
                probe_roots=_isolated_roots(root),
                urlopen=_open)
            with self.assertRaises(tc.ToolchainIntegrityError) as ctx:
                resolver.resolve_lean()
            self.assertIn(
                f"expected {tc.DEFAULT_LEAN_SHA256_BY_PLATFORM['linux']}",
                ctx.exception.message)
            self.assertEqual(len(requested), 1)
            self.assertIn("toolchains%2Flean4%2Flean-4.35.0-linux.zip",
                          requested[0])
            self.assertEqual(list((root / "cache/lean4").glob(".staging-*")),
                             [])

    def test_non_default_lean_version_fails_closed_before_network(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            requested: list[str] = []

            def _open(req: urllib.request.Request, *, timeout: float):
                del timeout
                requested.append(req.full_url)
                return _FakeHttpResponse(_make_lean_zip_bytes())

            resolver = tc.ToolchainResolver(
                cache_dir=root / "cache",
                manifest=tc.default_toolchain_manifest(lean_version="4.34.0"),
                platform_info=tc.normalize_host_platform("Linux", "x86_64"),
                env={tc.GCS_OAUTH_ENV_VAR: "tok"},
                probe_roots=_isolated_roots(root),
                urlopen=_open)
            with self.assertRaises(tc.ToolchainIntegrityError) as ctx:
                resolver.resolve_lean()
            self.assertIn("unpinned", ctx.exception.message)
            self.assertIn("lean-4.34.0-linux.zip", ctx.exception.message)
            self.assertEqual(requested, [])

    def test_z3_arch_dirs_probe_and_non_throwing_doctor(self) -> None:
        lin_x64 = tc.normalize_host_platform("Linux", "x86_64")
        lin_arm = tc.normalize_host_platform("Linux", "aarch64")
        mac_x64 = tc.normalize_host_platform("Darwin", "x86_64")
        mac_arm = tc.normalize_host_platform("Darwin", "arm64")
        win = tc.normalize_host_platform("Windows", "AMD64")
        self.assertIn(Path("/usr/lib/x86_64-linux-gnu"),
                      tc.default_z3_lib_dirs(lin_x64))
        self.assertNotIn(Path("/usr/lib/aarch64-linux-gnu"),
                         tc.default_z3_lib_dirs(lin_x64))
        self.assertIn(Path("/usr/lib/aarch64-linux-gnu"),
                      tc.default_z3_lib_dirs(lin_arm))
        self.assertNotIn(Path("/usr/lib/x86_64-linux-gnu"),
                         tc.default_z3_lib_dirs(lin_arm))
        self.assertEqual(
            tc.default_z3_lib_dirs(mac_arm)[0], Path("/opt/homebrew/lib"))
        self.assertEqual(
            tc.default_z3_lib_dirs(mac_x64)[0], Path("/usr/local/lib"))
        self.assertEqual(tc.default_z3_lib_dirs(win), ())
        for p in (lin_x64, mac_arm, win):
            self.assertIn("bv_decide", tc.default_z3_fallback_hint(p))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            z3_bin = _touch(root / "bin/z3")
            libdir = root / "libs"
            libz3 = _touch(libdir / "libz3.so.4")
            runner = FakeProcessRunner()
            runner.register_prefix([str(z3_bin), "--version"],
                                   ProcessResult(
                                       args=(),
                                       stdout="Z3 version 4.16.0 - 64 bit\n"))

            r_mac = tc.ToolchainResolver(cache_dir=root / "c",
                                         platform_info=mac_arm,
                                         runner=runner,
                                         env={},
                                         z3_lib_dirs=[root / "missing"],
                                         which_fn=lambda _: None)
            self.assertFalse(r_mac.resolve_z3().available)
            with self.assertRaises(tc.ToolchainError):
                r_mac.resolve_z3(required=True)
            z_exp = r_mac.resolve_z3(explicit_z3_bin=z3_bin,
                                     explicit_libz3=libz3)
            self.assertEqual(z_exp.version, "4.16.0")
            with self.assertRaises(tc.ToolchainError):
                r_mac.resolve_z3(explicit_z3_bin=root / "no")
            with self.assertRaises(tc.ToolchainError):
                r_mac.resolve_z3(explicit_libz3=root / "no.so")

            r_env = tc.ToolchainResolver(cache_dir=root / "c",
                                         platform_info=lin_x64,
                                         runner=runner,
                                         env={
                                             tc.ENV_Z3_OVERRIDE: str(z3_bin),
                                             tc.ENV_Z3_LIB_OVERRIDE: str(libz3)
                                         },
                                         which_fn=lambda _: None)
            self.assertEqual(r_env.resolve_z3().source,
                             tc.ResolutionSource.ENV_OVERRIDE)
            r_lib = tc.ToolchainResolver(cache_dir=root / "c",
                                         platform_info=lin_x64,
                                         runner=runner,
                                         env={},
                                         z3_lib_dirs=[libdir],
                                         which_fn=lambda _: None)
            self.assertEqual(r_lib.resolve_z3().source,
                             tc.ResolutionSource.SYSTEM_LIBRARY)
            bad_r = FakeProcessRunner()
            bad_r.set_default_response(returncode=1)
            self.assertIsNone(
                tc.ToolchainResolver(
                    cache_dir=root / "c",
                    platform_info=lin_x64,
                    runner=bad_r,
                    env={},
                    z3_lib_dirs=[],
                    which_fn=lambda n: str(z3_bin)
                    if n == "z3" else None).resolve_z3().version)
            err_r = FakeProcessRunner()
            err_r.register_prefix([str(z3_bin), "--version"],
                                  _raise(OSError("boom")))
            self.assertIsNone(
                tc.ToolchainResolver(
                    cache_dir=root / "c",
                    platform_info=lin_x64,
                    runner=err_r,
                    env={},
                    z3_lib_dirs=[],
                    which_fn=lambda n: str(z3_bin)
                    if n == "z3" else None).resolve_z3().version)
            self.assertIsNone(
                ttools._find_libz3(lin_x64, [root / "missing", root]))

            lean_d = root / "lean_bad"
            _touch(lean_d / "bin/lean")
            _touch(lean_d / "bin/cadical")
            (lean_d / "lib").mkdir(parents=True)
            crash_r = FakeProcessRunner()
            crash_r.register_prefix([str(lean_d / "bin/lean"), "--version"],
                                    _raise(OSError("ENOEXEC")))
            doc_bad = tc.ToolchainResolver(
                cache_dir=root / "ce",
                platform_info=mac_arm,
                runner=crash_r,
                env={
                    tc.ENV_LEAN_OVERRIDE: str(lean_d),
                    tc.ENV_Z3_OVERRIDE: str(root / "missing_z3"),
                },
                glinux_java_bin="",
                z3_lib_dirs=[],
                which_fn=lambda _: None).doctor()
            self.assertFalse(doc_bad.z3.available)
            self.assertIsNone(doc_bad.lean)
            self.assertEqual(len(doc_bad.warnings), 4)
            self.assertTrue(any("missing_z3" in w for w in doc_bad.warnings))

            doc_miss = tc.ToolchainResolver(cache_dir=root / "ce2",
                                            platform_info=mac_arm,
                                            runner=runner,
                                            env={},
                                            glinux_java_bin="",
                                            z3_lib_dirs=[],
                                            which_fn=lambda _: None).doctor()
            self.assertEqual(len(doc_miss.warnings), 4)

            j_ok = _touch(root / "ok/java")
            jar_ok = _touch(root / "ok/t.jar", _make_jar_bytes())
            runner.register_prefix([str(j_ok), "-version"],
                                   ProcessResult(
                                       args=(),
                                       stderr='openjdk version "21.0.10"\n'))
            runner.register_prefix([str(lean_d / "bin/lean"), "--version"],
                                   ProcessResult(
                                       args=(),
                                       stdout="Lean (version 4.33.0, linux)"))
            doc_ok = tc.ToolchainResolver(
                cache_dir=root / "ok_c",
                platform_info=lin_x64,
                runner=runner,
                env={
                    tc.ENV_JAVA_OVERRIDE: str(j_ok),
                    tc.ENV_TLA2TOOLS_OVERRIDE: str(jar_ok),
                    tc.ENV_LEAN_OVERRIDE: str(lean_d),
                    tc.ENV_Z3_OVERRIDE: str(z3_bin),
                },
                z3_lib_dirs=[libdir]).doctor()
            self.assertEqual(doc_ok.warnings, ())
            self.assertIsNotNone(doc_ok.lean)

    def test_public_exports_literal_and_pure_zero_io(self) -> None:
        self.assertEqual(list(tc.__all__), sorted(tc.__all__))
        for sym in tc.__all__:
            self.assertTrue(hasattr(tc, sym), sym)
        formal_dir = Path(tc.__file__).resolve().parent
        for mod_name in ("toolchain_types.py", "toolchain_models.py",
                         "toolchain_parsing.py"):
            src = (formal_dir / mod_name).read_text(encoding="utf-8")
            self.assertEqual(
                validate_pure_zero_io_module(src, f"src/lib/formal/{mod_name}"),
                [])


class ReviewRegressionsTest(unittest.TestCase):
    """Targeted regressions covering ag/43983761 review fixes (#1-#12)."""

    def test_archive_dir_case_collisions_and_staging_mkdir_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            z1 = root / "file_then_dir.zip"
            with zipfile.ZipFile(z1, "w") as zf:
                zf.writestr("A/b", b"payload")
                zi = zipfile.ZipInfo("a/b/c/")
                zi.external_attr = (stat.S_IFDIR | 0o755) << 16
                zf.writestr(zi, b"")
            with self.assertRaises(tc.ToolchainIntegrityError):
                ta.safe_extract_zip(z1, root / "s1")

            z2 = root / "dir_then_file.zip"
            with zipfile.ZipFile(z2, "w") as zf:
                zi = zipfile.ZipInfo("a/dir/")
                zi.external_attr = (stat.S_IFDIR | 0o755) << 16
                zf.writestr(zi, b"")
                zf.writestr("A", b"payload")
            with self.assertRaises(tc.ToolchainIntegrityError):
                ta.safe_extract_zip(z2, root / "s2")

            blocker = _touch(root / "file_parent", b"x")
            with self.assertRaises(tc.ToolchainError) as ctx:
                ta.safe_extract_zip(z1, blocker / "child")
            self.assertEqual(ctx.exception.error_code,
                             "TOOLCHAIN_STORAGE_ERROR")

    def test_lean_integrity_before_exec_and_symlink_force_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            z_bytes = _make_lean_zip_bytes()
            manifest = tc.default_toolchain_manifest(
                lean_sha256_by_platform={"linux": _sha256(z_bytes)})
            cache_dir = root / "cache"
            runner = FakeProcessRunner()
            res = tc.ToolchainResolver(
                cache_dir=cache_dir,
                manifest=manifest,
                runner=runner,
                env={
                    tc.GCS_OAUTH_ENV_VAR: "tok"
                },
                probe_roots=_isolated_roots(root),
                urlopen=lambda r, timeout: _FakeHttpResponse(
                    z_bytes)).resolve_lean(platform_tag="linux")

            lean_bin = Path(res.lean_bin)
            lean_bin.write_bytes(b"tampered-binary")
            r_no_dl = tc.ToolchainResolver(cache_dir=cache_dir,
                                           manifest=manifest,
                                           runner=runner,
                                           allow_download=False)
            with self.assertRaises(tc.ToolchainIntegrityError):
                r_no_dl.resolve_lean(platform_tag="linux", probe_version=True)
            self.assertEqual(runner.calls, [])

            lean_spec = manifest.lean_archives["linux"]
            z2_res = tc.ToolchainResolver(
                cache_dir=cache_dir,
                manifest=manifest,
                runner=runner,
                env={
                    tc.GCS_OAUTH_ENV_VAR: "tok"
                },
                probe_roots=_isolated_roots(root),
                urlopen=lambda r, timeout: _FakeHttpResponse(
                    z_bytes)).resolve_lean(platform_tag="linux",
                                           force_refresh=True)
            runner.register_prefix([z2_res.lean_bin, "--version"],
                                   ProcessResult(
                                       args=(),
                                       stdout="Lean (version 4.33.0, ok)"))
            hit = tc.ToolchainResolver(cache_dir=cache_dir,
                                       manifest=manifest,
                                       runner=runner,
                                       allow_download=False).resolve_lean(
                                           platform_tag="linux",
                                           probe_version=True)
            self.assertEqual(hit.source, tc.ResolutionSource.CACHE_HIT)
            self.assertEqual(hit.version, "4.33.0")

            real_lock = tcache.advisory_file_lock

            for cause_exc in (
                    PermissionError(errno.EACCES, "denied"),
                    OSError(errno.EROFS, "read-only fs"),
            ):

                @contextlib.contextmanager
                def _ro_lock(lp: Path, _exc=cause_exc, **kw):
                    del lp, kw
                    raise tc.ToolchainError("ro", cause=_exc)
                    yield  # pragma: no cover

                with patch.object(tcache, "advisory_file_lock", _ro_lock):
                    ro_hit = tc.ToolchainResolver(
                        cache_dir=cache_dir,
                        manifest=manifest,
                        runner=runner,
                        allow_download=False).resolve_lean(platform_tag="linux",
                                                           probe_version=False)
                self.assertEqual(ro_hit.source, tc.ResolutionSource.CACHE_HIT)

            @contextlib.contextmanager
            def _other_lock(lp: Path, **kw):
                del lp, kw
                raise tc.ToolchainError("timeout",
                                        error_code="TOOLCHAIN_LOCK_TIMEOUT")
                yield  # pragma: no cover

            with patch.object(tcache, "advisory_file_lock", _other_lock):
                with self.assertRaises(tc.ToolchainError) as l_ctx:
                    tc.ToolchainResolver(
                        cache_dir=cache_dir,
                        manifest=manifest,
                        allow_download=False).resolve_lean(platform_tag="linux")
            self.assertEqual(l_ctx.exception.error_code,
                             "TOOLCHAIN_LOCK_TIMEOUT")

            unpinned_cfg = tcache.CacheFetchConfig(
                fetcher=tc.GcsFetcher(token_manager=_FakeTokenManager(["t"])),
                limits=tc.ZipSafetyLimits(),
                lock_timeout_sec=1.0,
                allow_download=False,
                force_refresh=False)
            with self.assertRaises(tc.ToolchainError):
                tcache.fetch_and_cache_lean(
                    cache_dir / "lean4",
                    tc.default_toolchain_manifest(
                        lean_sha256_by_platform=None).lean_archives["linux"],
                    tparse.normalize_host_platform("linux", "x86_64"),
                    "linux",
                    unpinned_cfg,
                    require_cadical=True,
                    runner=runner,
                    probe_version=False)

            real_dir = root / "real_target"
            real_dir.mkdir()
            sym_cache = root / "sym_cache"
            sym_cache.symlink_to(real_dir)
            r_sym = tc.ToolchainResolver(
                cache_dir=sym_cache,
                manifest=tc.default_toolchain_manifest(
                    lean_sha256_by_platform={"linux": lean_spec.sha256 or ""}),
                env={tc.GCS_OAUTH_ENV_VAR: "tok"},
                probe_roots=_isolated_roots(root),
                urlopen=_raise(AssertionError("must not download")))
            with self.assertRaises(tc.ToolchainIntegrityError):
                r_sym.resolve_tla2tools(force_refresh=True)
            with self.assertRaises(tc.ToolchainIntegrityError):
                r_sym.resolve_lean(platform_tag="linux", force_refresh=True)

            staging_blocker = root / "lean_stage_parent"
            staging_blocker.mkdir()
            orig_mkdir = Path.mkdir

            def _fail_work_mkdir(self_p: Path, *args, **kwargs):
                if ".staging-work-linux-" in self_p.name:
                    raise OSError(errno.ENOSPC, "no space")
                return orig_mkdir(self_p, *args, **kwargs)

            with patch.object(Path, "mkdir", _fail_work_mkdir):
                with self.assertRaises(tc.ToolchainError) as mk_ctx:
                    tcache._install_lean_from_gcs(
                        staging_blocker,
                        staging_blocker / "lean-4.33.0-linux",
                        lean_spec,
                        lean_spec.sha256 or "",
                        tparse.normalize_host_platform("linux", "x86_64"),
                        "linux",
                        tcache.CacheFetchConfig(fetcher=tc.GcsFetcher(
                            token_manager=_FakeTokenManager(["t"])),
                                                limits=tc.ZipSafetyLimits(),
                                                lock_timeout_sec=1.0,
                                                allow_download=True,
                                                force_refresh=True),
                        require_cadical=True,
                        runner=runner,
                        probe_version=False)
            self.assertEqual(mk_ctx.exception.error_code,
                             "TOOLCHAIN_STORAGE_ERROR")
            del real_lock

    def test_gcs_redirect_closes_fp_storage_errors_and_auth_details(
            self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            payload = b"payload-data"
            spec = tc.ArtifactSpec("a.bin",
                                   "1",
                                   "emu-next-bazel",
                                   "a.bin",
                                   sha256=_sha256(payload))
            handler = tgcs_http.AllowlistedRedirectHandler(
                frozenset({"storage.googleapis.com"}))
            orig_req = urllib.request.Request(
                "https://storage.googleapis.com/x")
            fp_buf = _FakeHttpResponse(b"")
            with self.assertRaises(tc.ToolchainIntegrityError):
                handler.redirect_request(orig_req, fp_buf, 302, "Found", {},
                                         "https://evil.example/a?sig=SECRET")
            self.assertTrue(fp_buf.closed)

            blocker = _touch(root / "not_a_dir", b"x")
            tm = _FakeTokenManager(["tok"])
            with self.assertRaises(tc.ToolchainError) as mk_err:
                tc.GcsFetcher(
                    token_manager=tm,  # type: ignore[arg-type]
                    urlopen=_raise(AssertionError("no net"))).download_pinned(
                        spec, blocker / "sub")
            self.assertEqual(mk_err.exception.error_code,
                             "TOOLCHAIN_STORAGE_ERROR")

            dest = root / "dl_stg"
            dest.mkdir()
            stg = dest / "f1.part"
            real_open = os.open
            stg_str = os.fspath(stg)

            def _scoped_open(path: str, flags: int, mode: int = 0o777) -> int:
                if path == stg_str:
                    raise OSError(errno.EACCES, "denied")
                return real_open(path, flags, mode)

            with patch.object(tgcs_http.os, "open", side_effect=_scoped_open):
                with self.assertRaises(tc.ToolchainError) as op_err:
                    tgcs_http.stream_to_staging_with_sha256(
                        _FakeHttpResponse(payload),
                        stg,
                        expected_sha256=_sha256(payload),
                        chunk_bytes=16,
                        max_bytes=1024,
                        label="a.bin")
            self.assertEqual(op_err.exception.error_code,
                             "TOOLCHAIN_STORAGE_ERROR")

            target_f2 = dest / "f2.part"
            real_fdopen = os.fdopen
            real_close = os.close
            captured_fds: set[int] = set()

            def _track_open(path: str, flags: int, mode: int = 0o777) -> int:
                fd = real_open(path, flags, mode)
                if path == os.fspath(target_f2):
                    captured_fds.add(fd)
                return fd

            def _fail_fdopen_val(fd: int, m: str, *a: object, **kw: object):
                if fd in captured_fds:
                    raise ValueError("bad mode")
                return real_fdopen(fd, m, *a, **kw)

            with patch.object(tgcs_http.os, "open", side_effect=_track_open), \
                 patch.object(tgcs_http.os,
                              "fdopen",
                              side_effect=_fail_fdopen_val):
                with self.assertRaises(ValueError):
                    tgcs_http.stream_to_staging_with_sha256(
                        _FakeHttpResponse(payload),
                        target_f2,
                        expected_sha256=_sha256(payload),
                        chunk_bytes=16,
                        max_bytes=1024,
                        label="a.bin")

            class _FailWriteFile:

                def __init__(self, fail_on: str) -> None:
                    self._fail_on = fail_on

                def __enter__(self) -> _FailWriteFile:
                    return self

                def __exit__(self, *args: object) -> bool:
                    return False

                def write(self, data: bytes) -> int:
                    if self._fail_on == "write":
                        raise OSError(errno.ENOSPC, "disk full")
                    return len(data)

                def flush(self) -> None:
                    if self._fail_on == "flush":
                        raise OSError(errno.EIO, "io error")

                def fileno(self) -> int:
                    return 99

            for mode in ("write", "flush"):
                out_path = dest / f"f_{mode}.part"
                tracked: set[int] = set()

                def _track_mode_open(path: str,
                                     flags: int,
                                     md: int = 0o777,
                                     _op=os.fspath(out_path),
                                     _tr=tracked) -> int:
                    fd = real_open(path, flags, md)
                    if path == _op:
                        _tr.add(fd)
                    return fd

                def _fake_fdopen(fd: int,
                                 m: str,
                                 *a: object,
                                 _mode=mode,
                                 _tr=tracked,
                                 **kw: object):
                    if fd in _tr:
                        real_close(fd)
                        return _FailWriteFile(_mode)
                    return real_fdopen(fd, m, *a, **kw)

                with patch.object(tgcs_http.os,
                                  "open",
                                  side_effect=_track_mode_open), \
                     patch.object(tgcs_http.os,
                                  "fdopen",
                                  side_effect=_fake_fdopen):
                    with self.assertRaises(tc.ToolchainError) as io_err:
                        tgcs_http.stream_to_staging_with_sha256(
                            _FakeHttpResponse(payload),
                            out_path,
                            expected_sha256=_sha256(payload),
                            chunk_bytes=16,
                            max_bytes=1024,
                            label="a.bin")
                self.assertEqual(io_err.exception.error_code,
                                 "TOOLCHAIN_STORAGE_ERROR")

            self.assertIn("exists in GCS",
                          tgcs_http.non_auth_http_remediation(404))
            self.assertIn("Transient", tgcs_http.non_auth_http_remediation(429))
            self.assertIn("Transient", tgcs_http.non_auth_http_remediation(503))
            self.assertIn("bucket/object",
                          tgcs_http.non_auth_http_remediation(400))

            tm_ex = _FakeTokenManager(["t1"])
            with self.assertRaises(tc.ToolchainAuthError) as ex_ctx:
                tc.GcsFetcher(
                    token_manager=tm_ex,  # type: ignore[arg-type]
                    urlopen=lambda r, timeout: _FakeHttpResponse(
                        b"IAM denied", status=403)).download_pinned(spec, dest)
            self.assertIn("HTTP 403", ex_ctx.exception.message)
            self.assertIn("without X-Goog-User-Project",
                          ex_ctx.exception.message)
            self.assertIn("IAM denied", ex_ctx.exception.message)
            self.assertEqual(ex_ctx.exception.details["last_status_code"], 403)
            self.assertFalse(
                ex_ctx.exception.details["last_used_quota_project"])

            def _rp_then_403(req: urllib.request.Request, *, timeout: float):
                del timeout
                if req.get_header("X-goog-user-project"):
                    return _FakeHttpResponse(b"quota denied", status=403)
                return _FakeHttpResponse(b"UserProjectMissing", status=400)

            with self.assertRaises(tc.ToolchainAuthError) as rp_ctx:
                tc.GcsFetcher(
                    token_manager=_FakeTokenManager(
                        ["t1"]),  # type: ignore[arg-type]
                    quota_project="billing-proj",
                    urlopen=_rp_then_403).download_pinned(spec, dest)
            self.assertIn("billing-proj", rp_ctx.exception.message)
            self.assertTrue(rp_ctx.exception.details["last_used_quota_project"])

    def test_java_hint_win_lock_race_url_redaction_and_lean_errors(
            self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self.assertEqual(ttypes.DEFAULT_MAX_TLA2TOOLS_BYTES,
                             64 * 1024 * 1024)
            self.assertEqual(
                tc.default_toolchain_manifest().tla2tools.max_bytes,
                ttypes.DEFAULT_MAX_TLA2TOOLS_BYTES)

            lin = tparse.normalize_host_platform("linux", "x86_64")
            with self.assertRaises(tc.ToolchainError) as j25:
                tc.resolve_java(workspace_roots=(),
                                platform_info=lin,
                                runner=FakeProcessRunner(),
                                env={},
                                glinux_java_bin="",
                                which_fn=lambda _: None,
                                required_classfile_major=69)
            self.assertIn("Java >= 25", j25.exception.message)
            self.assertIn("jbr25", j25.exception.remediation or "")

            with self.assertRaises(tc.ToolchainError) as j21:
                tc.resolve_java(workspace_roots=(),
                                platform_info=lin,
                                runner=FakeProcessRunner(),
                                env={},
                                glinux_java_bin="",
                                which_fn=lambda _: None,
                                required_classfile_major=65)
            self.assertIn("Java >= 21", j21.exception.message)
            self.assertIn("jbr-next", j21.exception.remediation or "")

            lk_win = root / "win_race.lock"
            fake_ms = types.SimpleNamespace(LK_NBLCK=1,
                                            LK_UNLCK=0,
                                            locking=lambda fd, mode, nb: None)
            real_write = os.write
            write_calls = [0]

            def _win_perm_write(fd: int, data: bytes) -> int:
                write_calls[0] += 1
                if write_calls[0] == 1:
                    raise PermissionError(errno.EACCES, "ERROR_LOCK_VIOLATION")
                return real_write(fd, data)

            with patch.object(tlock.os, "write", side_effect=_win_perm_write):
                with tlock.advisory_file_lock(lk_win,
                                              platform_name="win32",
                                              msvcrt_mod=fake_ms):
                    self.assertEqual(write_calls[0], 1)

            self.assertEqual(tparse.sanitize_url_for_log(123), "<int>")
            self.assertEqual(
                tparse.sanitize_url_for_log(
                    "https://alice:S3CR3T@storage.googleapis.com/a/b"
                    "?X-Goog-Signature=TOK999#frag"),
                "https://<redacted>@storage.googleapis.com/a/b")
            self.assertEqual(
                tparse.sanitize_url_for_log(
                    "https://alice:S3CR3T@storage.googleapis.com"),
                "https://<redacted>@storage.googleapis.com")
            self.assertEqual(
                tparse.sanitize_url_for_log("user:PASS@evil.example/x?k=v"),
                "<redacted>@evil.example/x")
            bad_urls = (
                "http://u:MYPASS@host.example/p?X-Goog-Signature=SIGSECRET",
                "https://u:MYPASS@storage.googleapis.com/o?Signature=SIGSECRET",
                "https://storage.googleapis.com:8443/o?Signature=SIGSECRET",
                "https://u:MYPASS@storage.googleapis.com/o\n?k=SIGSECRET",
            )
            for u in bad_urls:
                with self.assertRaises(tc.ToolchainIntegrityError) as u_ctx:
                    tparse.validate_https_host_url(u)
                self.assertNotIn("MYPASS", u_ctx.exception.message)
                self.assertNotIn("SIGSECRET", u_ctx.exception.message)

            runner = FakeProcessRunner()
            fake_lean = _touch(root / "lean", b"x")
            runner.register_prefix([str(fake_lean), "--version"],
                                   ProcessResult(args=(),
                                                 returncode=127,
                                                 timed_out=True))
            with self.assertRaises(tc.ToolchainIntegrityError) as t_err:
                ttools.probe_lean_version(fake_lean, runner, timeout_sec=2.5)
            self.assertIn("2.5s", t_err.exception.message)
            self.assertTrue(t_err.exception.remediation)

            long_err = "lib/libleanshared.so missing " + "x" * 250
            runner_err = FakeProcessRunner()
            runner_err.register_prefix([str(fake_lean), "--version"],
                                       ProcessResult(args=(),
                                                     returncode=127,
                                                     stderr=long_err))
            with self.assertRaises(tc.ToolchainIntegrityError) as e_err:
                ttools.probe_lean_version(fake_lean, runner_err)
            self.assertIn("libleanshared.so", e_err.exception.message)
            self.assertIn("...", e_err.exception.message)
            self.assertTrue(e_err.exception.remediation)

            runner_bad = FakeProcessRunner()
            runner_bad.register_prefix([str(fake_lean), "--version"],
                                       ProcessResult(args=(), stdout="garbage"))
            with self.assertRaises(tc.ToolchainIntegrityError) as p_err:
                ttools.probe_lean_version(fake_lean, runner_bad)
            self.assertIn("garbage", p_err.exception.message)
            self.assertTrue(p_err.exception.remediation)

            win = tparse.normalize_host_platform("Windows", "AMD64")
            win_root = root / "lean_win"
            _touch(win_root / "bin/lean.exe", b"x")
            (win_root / "lib").mkdir(parents=True)
            with self.assertRaises(tc.ToolchainIntegrityError) as w_err:
                ttools.validate_lean_installation(
                    win_root,
                    platform_info=win,
                    platform_tag="windows",
                    source=tc.ResolutionSource.EXPLICIT,
                    version="4.99.1",
                    require_cadical=True)
            self.assertIn("4.99.1", w_err.exception.remediation or "")
            self.assertIn("cadical.exe", w_err.exception.remediation or "")


if __name__ == "__main__":
    unittest.main()
