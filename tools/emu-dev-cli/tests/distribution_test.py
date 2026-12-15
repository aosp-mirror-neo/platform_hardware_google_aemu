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

"""Unit tests for `emu-dev-cli distribution` and shared dashboard helpers."""

from __future__ import annotations

import argparse
import concurrent.futures
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import struct
import tempfile
import threading
import unittest
from unittest import mock
import urllib.error
import zipfile

from clients.artifact_service import FakeHttpTransport
from commands import distribution
from commands.distribution.collector import (
    AbRestQueryClient,
    _extract_inner_zip_size_from_cd,
    _find_cd_offset_and_size,
    collect_distribution_payload,
    inspect_zip_archive,
)
from commands.distribution.constants import STUDIO_PACK_BUILD_URL
from commands.distribution.html_renderer import render_distribution_html
from commands.distribution.storage import (
    load_or_fetch_distribution_payload,
    upload_distribution_to_gcs,
)
from core.command import COMMAND_INSTANCE_ATTR, Command
from core.dispatcher import CliDispatcher
from core.errors import AuthError, ExecutionError, UsageError
from lib.dashboard_gcs import download_gcs_object, upload_gcs_object
from lib.dashboard_sidebar import serialize_json_for_html


def _make_sample_dist_payload(
    *, g3_pending: bool = False
) -> dict[str, object]:
    g3_variant: dict[str, object] = (
        {
            "status": "pending",
            "label": "G3 Internal",
            "pill": "release_internal",
            "target": "emulator_linux_x64",
            "message": "No green G3 build found.",
        }
        if g3_pending
        else {
            "status": "ready",
            "label": "G3 Internal",
            "pill": "release_internal",
            "target": "emulator_linux_x64",
            "build_id": "17029231",
            "completed_at": "1795464000000",
            "zip_name": "emulator-linux_x64-17029231.zip",
            "zip_bytes": 236483344,
            "compressed_sum": 236400000,
            "uncompressed_sum": 612000000,
            "file_count": 2,
            "prev_zip_bytes": 236483344,
            "first_zip_bytes": 236483344,
            "history": [],
            "sibling_zips": [],
            "trust": {"heading": "G3 Internal", "notes": []},
            "files": [{"p": "emulator/qemu-system-x86_64", "c": 1000, "u": 2000}],
        }
    )
    return {
        "generated_at": "2026-11-24T22:00:00Z",
        "current_page": "distribution",
        "platforms_order": [
            {"id": "linux_x64", "label": "Linux x64", "short": "Linux x64"},
            {"id": "linux_aarch64", "label": "Linux ARM64", "short": "Linux ARM64"},
            {"id": "mac_aarch64", "label": "macOS ARM64", "short": "macOS ARM64"},
            {"id": "mac_x64", "label": "macOS x64", "short": "macOS x64"},
            {"id": "windows_x64", "label": "Windows x64", "short": "Win x64"},
        ],
        "branches": {
            "emu-main-next": {
                "label": "emu-main-next",
                "sublabel": "Bazel (qemu-next)",
                "ab_branch": "git_emu-main-next",
                "build_system": "Bazel",
                "platforms": {
                    "linux_x64": {
                        "status": "ready",
                        "build_id": "17029231",
                        "target": "emulator_linux_x64",
                        "completed_at": "1795464000000",
                        "zip_bytes": 236483344,
                        "variants": {
                            "sdk": {
                                "status": "ready",
                                "label": "SDK Release",
                                "pill": "sdk-repo",
                                "target": "emulator_linux_x64",
                                "build_id": "17029231",
                                "completed_at": "1795464000000",
                                "zip_name": "sdk-repo-linux-emulator-17029231.zip",
                                "zip_bytes": 236483344,
                                "compressed_sum": 236400000,
                                "uncompressed_sum": 612000000,
                                "file_count": 2,
                                "prev_zip_bytes": 236000000,
                                "first_zip_bytes": 240000000,
                                "history": [
                                    {
                                        "bid": "17029000",
                                        "size": 236000000,
                                        "zip_name": "sdk-repo-linux-emulator-17029000.zip",
                                        "completed_at": "1795460000000",
                                    },
                                    {
                                        "bid": "17029231",
                                        "size": 236483344,
                                        "zip_name": "sdk-repo-linux-emulator-17029231.zip",
                                        "completed_at": "1795464000000",
                                    },
                                ],
                                "sibling_zips": [],
                                "trust": {
                                    "heading": "SDK Release Distribution Zip",
                                    "stage_badge": "go/ab/17029231",
                                    "summary_badge": "emulator_linux_x64",
                                    "command": "bazel build @goldfish//emulator:release",
                                    "notes": [],
                                    "artifact_url": "https://android-build.corp.google.com/builds/submitted/17029231/emulator_linux_x64/latest",
                                },
                                "files": [
                                    {
                                        "p": "emulator/qemu/linux-x86_64/qemu-system-x86_64",
                                        "c": 180000000,
                                        "u": 450000000,
                                    },
                                    {
                                        "p": "emulator/lib64/libvulkan.so",
                                        "c": 56400000,
                                        "u": 162000000,
                                    },
                                ],
                            },
                            "g3": g3_variant,
                        },
                    },
                    "mac_x64": {"status": "pending", "title": "Not Built"},
                },
            },
            "emu-main-dev": {
                "label": "emu-main-dev",
                "sublabel": "CMake (qemu-now)",
                "ab_branch": "git_emu-main-dev",
                "build_system": "CMake",
                "platforms": {
                    "linux_x64": {
                        "status": "ready",
                        "build_id": "17028599",
                        "target": "emulator-linux_x64",
                        "completed_at": "1795450000000",
                        "zip_bytes": 353200000,
                        "variants": {
                            "sdk": {
                                "status": "ready",
                                "label": "SDK Release",
                                "pill": "sdk-repo",
                                "target": "emulator-linux_x64",
                                "build_id": "17028599",
                                "completed_at": "1795450000000",
                                "zip_name": "sdk-repo-linux-emulator-17028599.zip",
                                "zip_bytes": 353200000,
                                "compressed_sum": 353000000,
                                "uncompressed_sum": 910000000,
                                "file_count": 1,
                                "prev_zip_bytes": 353200000,
                                "first_zip_bytes": 353200000,
                                "history": [],
                                "sibling_zips": [],
                                "trust": {"heading": "SDK Release", "notes": []},
                                "files": [],
                            }
                        },
                    }
                },
            },
            "studio-main": {
                "label": "studio-main",
                "sublabel": "Android Device Hub Pack",
                "ab_branch": "git_studio-main",
                "build_system": "Bazel",
                "platforms": {
                    "linux_x64": {
                        "status": "ready",
                        "build_id": "17029403",
                        "target": "studio-linux",
                        "completed_at": "1795462000000",
                        "zip_bytes": 131800000,
                        "variants": {
                            "sdk": {
                                "status": "ready",
                                "label": "Device Hub Pack",
                                "pill": "device-hub_pack.zip",
                                "target": "studio-linux",
                                "build_id": "17029403",
                                "completed_at": "1795462000000",
                                "zip_name": "device-hub_pack.zip",
                                "zip_bytes": 131800000,
                                "compressed_sum": 131700000,
                                "uncompressed_sum": 340000000,
                                "file_count": 1,
                                "prev_zip_bytes": 131700000,
                                "first_zip_bytes": 131000000,
                                "history": [],
                                "sibling_zips": [],
                                "trust": {"heading": "Device Hub Pack", "notes": []},
                                "files": [],
                            }
                        },
                    }
                },
            },
        },
    }


class DistributionTest(unittest.TestCase):

    def test_studio_pack_build_url_uses_internal_host(self) -> None:
        self.assertIn("googleplex-android.googlesource.com", STUDIO_PACK_BUILD_URL)

    def test_inspect_zip_archive_with_non_ascii_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            zip_path = Path(tmp) / "täst_中文_🚀.zip"
            with zipfile.ZipFile(
                zip_path, "w", compression=zipfile.ZIP_DEFLATED
            ) as zf:
                zf.writestr("emulator/täst_中文_🚀/bin", b"A" * 2048)
                zf.writestr("emulator/lib/libfoo.so", b"B" * 1024)
            files, comp_sum, uncomp_sum = inspect_zip_archive(zip_path)
            self.assertEqual(len(files), 2)
            self.assertEqual(uncomp_sum, 3072)
            self.assertGreater(comp_sum, 0)
            self.assertIn("emulator/täst_中文_🚀/bin", [f["p"] for f in files])

    def test_extract_inner_zip_size_standard_and_zip64(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            outer_path = Path(tmp) / "android-studio-linux.zip"
            inner_bytes = b"PK\x03\x04" + b"X" * 4096
            with zipfile.ZipFile(
                outer_path, "w", compression=zipfile.ZIP_STORED
            ) as zf:
                zf.writestr("device-hub_pack.zip", inner_bytes)
            raw = outer_path.read_bytes()
            cd_loc = _find_cd_offset_and_size(raw[-65536:])
            self.assertIsNotNone(cd_loc)
            assert cd_loc is not None
            cd_offset, cd_size = cd_loc
            cd_bytes = raw[cd_offset : cd_offset + cd_size]
            self.assertEqual(
                _extract_inner_zip_size_from_cd(cd_bytes, "device-hub_pack.zip"),
                len(inner_bytes),
            )

        z64_eocd = struct.pack(
            "<4sQHHIIQQQQ", b"PK\x06\x06", 44, 45, 45, 0, 0, 1, 1, 512, 1024
        )
        eocd32 = struct.pack(
            "<4sHHHHIIH", b"PK\x05\x06", 0, 0, 1, 1, 0xFFFFFFFF, 0xFFFFFFFF, 0
        )
        self.assertEqual(_find_cd_offset_and_size(z64_eocd + eocd32), (1024, 512))

        name = b"device-hub_pack.zip"
        z64_extra = struct.pack("<HHQ", 0x0001, 8, 5_000_000_000)
        cd_entry = (
            b"PK\x01\x02"
            + b"\x00" * 16
            + struct.pack("<IIHHH", 123, 0xFFFFFFFF, len(name), len(z64_extra), 0)
            + b"\x00" * 12
            + name
            + z64_extra
        )
        self.assertEqual(
            _extract_inner_zip_size_from_cd(cd_entry, "device-hub_pack.zip"),
            5_000_000_000,
        )

    def test_get_json_concurrent_403_quota_retry(self) -> None:
        client = AbRestQueryClient(token="good-tok")
        client.quota_project = "bad-proj"
        client._token_mgr.fetch_oauth2l_token = lambda: "good-tok"
        barrier = threading.Barrier(2)

        def fake_urlopen(req, context=None, timeout=None):
            del context, timeout
            if req.get_header("X-goog-user-project") is not None:
                barrier.wait(timeout=2)
                raise urllib.error.HTTPError(
                    req.full_url, 403, "Forbidden", {}, io.BytesIO()
                )
            resp = mock.MagicMock()
            resp.__enter__.return_value.read.return_value = b'{"ok": true}'
            return resp

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
                results = list(
                    ex.map(
                        lambda _: client.get_json("https://example.invalid/v4/t"),
                        range(2),
                    )
                )
        self.assertEqual(results, [{"ok": True}, {"ok": True}])

    def test_ab_client_retries_validation_null_builds_and_range(self) -> None:
        http = FakeHttpTransport()
        client = AbRestQueryClient(
            token="stale-tok", http_transport=http, quota_project=""
        )
        client._token_mgr.fetch_oauth2l_token = lambda: "fresh-tok"

        http.queue_get_error(401, "Unauthorized")
        http.queue_get_response({"builds": None})
        self.assertEqual(
            client.list_green_builds("git_emu-main-next", "emulator_linux_x64", 5),
            [],
        )
        self.assertEqual(client.token, "fresh-tok")

        with self.assertRaises(UsageError):
            client.list_green_builds("git_emu-main-next", "emulator_linux_x64", 0)

        http.queue_get_error(401, "Unauthorized")
        with self.assertRaises(AuthError) as auth_cm:
            client.get_json("https://example.invalid/v4/builds")
        self.assertIn("gcert", auth_cm.exception.remediation or "")

        http.queue_get_error(403, "Forbidden")
        with self.assertRaises(AuthError):
            client.get_inner_zip_size_via_range(
                "17029403", "studio-linux", "outer.zip", "device-hub_pack.zip"
            )

        http.queue_get_error(404, "Not Found")
        with self.assertLogs("commands.distribution.zip_inspector", level="WARNING"):
            self.assertIsNone(
                client.get_inner_zip_size_via_range(
                    "17029403", "studio-linux", "outer.zip", "device-hub_pack.zip"
                )
            )

    def test_pagination_non_numeric_page_and_signed_url_redaction(self) -> None:
        http = FakeHttpTransport()
        client = AbRestQueryClient(
            token="tok", http_transport=http, quota_project=""
        )
        http.queue_get_response(
            {
                "builds": [{"buildId": "P123", "successful": True}],
                "nextPageToken": "page2",
            }
        )
        http.queue_get_response(
            {
                "builds": [{"buildId": "17029943", "successful": True}],
            }
        )
        builds = client.list_green_builds(
            "git_emu-main-next",
            "emulator_linux_x64",
            min_build_id=17000000,
            max_pages=3,
        )
        self.assertEqual([b["buildId"] for b in builds], ["17029943"])

        signed = (
            "https://user:secretpass@storage.googleapis.com/bucket/outer.zip"
            "?GoogleAccessId=svc@proj&Expires=999999&Signature=TOPSECRET"
        )
        http.queue_get_response({"signedUrl": signed})
        http.queue_get_error(503, "Service Unavailable")
        with self.assertLogs(
            "commands.distribution.zip_inspector", level="WARNING"
        ) as logs:
            self.assertIsNone(
                client.get_inner_zip_size_via_range(
                    "17029403", "studio-linux", "outer.zip", "device-hub_pack.zip"
                )
            )
        joined = "\n".join(logs.output)
        self.assertIn("https://storage.googleapis.com/bucket/outer.zip", joined)
        self.assertNotIn("TOPSECRET", joined)
        self.assertNotIn("GoogleAccessId", joined)
        self.assertNotIn("secretpass", joined)

        live_client = AbRestQueryClient(token="tok", quota_project="")
        with mock.patch(
            "urllib.request.urlopen",
            side_effect=OSError(f"timed out fetching {signed}"),
        ):
            with self.assertRaises(ExecutionError) as cm:
                live_client.get_bytes_range(signed, "bytes=-65536")
        err_text = str(cm.exception)
        self.assertIn("https://storage.googleapis.com/bucket/outer.zip", err_text)
        self.assertNotIn("TOPSECRET", err_text)
        self.assertNotIn("GoogleAccessId", err_text)
        self.assertNotIn("secretpass", err_text)

    def test_gcs_helpers_retry_wrapped_errors_and_remediation(self) -> None:
        with mock.patch(
            "lib.dashboard_gcs._gcs_token_manager"
        ) as mock_mgr_fn:
            mgr = mock_mgr_fn.return_value
            mgr.get_token.return_value = None
            mgr.fetch_oauth2l_token.return_value = None
            with self.assertRaises(RuntimeError) as cm:
                download_gcs_object("obj.json", bucket="my-bucket")
            self.assertIn("gcert", str(cm.exception))
            self.assertIn("gs://my-bucket/obj.json", str(cm.exception))

        def always_401(req, context=None, timeout=None):
            del context, timeout
            raise urllib.error.HTTPError(
                req.full_url, 401, "Unauthorized", {}, io.BytesIO()
            )

        with mock.patch(
            "lib.dashboard_gcs._gcs_token_manager"
        ) as mock_mgr_fn, mock.patch(
            "urllib.request.urlopen", side_effect=always_401
        ) as mock_open:
            mgr = mock_mgr_fn.return_value
            mgr.fetch_oauth2l_token.return_value = "fallback-tok"
            with self.assertRaises(RuntimeError) as cm:
                upload_gcs_object(b"hi", "dist/index.html", bucket="my bucket", token="t1")
            self.assertIn("gs://my bucket/dist/index.html", str(cm.exception))
            self.assertIn("gcert", str(cm.exception))
            self.assertIn("my%20bucket", mock_open.call_args[0][0].full_url)

    def test_storage_only_branch_fails_loudly_and_forwards_bucket(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            missing = tmp_path / "does-not-exist.json"
            with self.assertRaises(FileNotFoundError):
                load_or_fetch_distribution_payload(
                    summary_json=missing,
                    collect_live=True,
                    only_branches=["studio-main"],
                    cache_dir=tmp_path,
                )

            with mock.patch(
                "commands.distribution.storage.download_gcs_object",
                side_effect=RuntimeError("GCS download failed"),
            ) as mock_dl:
                with self.assertRaises(RuntimeError):
                    load_or_fetch_distribution_payload(
                        from_gcs=True,
                        collect_live=True,
                        only_branches=["studio-main"],
                        cache_dir=tmp_path,
                        gcs_bucket="custom-bucket",
                    )
                self.assertEqual(mock_dl.call_args.kwargs["bucket"], "custom-bucket")

            with mock.patch(
                "commands.distribution.storage.upload_gcs_object",
                side_effect=lambda **kw: f"gs://{kw['bucket']}/{kw['gcs_object_name']}",
            ) as mock_up:
                uris = upload_distribution_to_gcs(
                    "<html/>",
                    {"generated_at": ""},
                    upload_summary_and_history=True,
                    bucket="bkt",
                )
                self.assertEqual(len(uris), 3)
                self.assertRegex(uris[2], r"gs://bkt/dist-size/history/\d{4}-\d{2}-\d{2}\.json$")
                self.assertEqual(mock_up.call_count, 3)

    def test_collect_distribution_payload_single_branch(self) -> None:
        http = FakeHttpTransport()
        client = AbRestQueryClient(
            token="tok", http_transport=http, quota_project=""
        )
        http.register_json(
            "https://androidbuild-pa.googleapis.com/v4/builds?",
            {
                "builds": [
                    {
                        "buildId": "17029999",
                        "successful": True,
                        "completionTimestamp": "1795464000000",
                    }
                ]
            },
        )
        http.register_json(
            "https://androidbuild-pa.googleapis.com/v4/builds/17029999/",
            {
                "artifacts": [
                    {
                        "name": "sdk-repo-linux-emulator-17029999.zip",
                        "size": 4096,
                    }
                ]
            },
        )

        def fake_fetch(*, build_number, ab_target, artifact, out_dir, **kwargs):
            del build_number, ab_target, kwargs
            zpath = Path(out_dir) / artifact
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr("emulator/bin", b"hello")
            return None

        with tempfile.TemporaryDirectory() as tmp, mock.patch(
            "commands.distribution.collector.fetch_ab_artifact",
            side_effect=fake_fetch,
        ):
            payload = collect_distribution_payload(
                history_limit=1,
                cache_dir=Path(tmp),
                only_branches=["emu-main-next"],
                base_payload={"branches": {"emu-main-dev": {"label": "kept"}}},
                ab_client=client,
            )
            self.assertIn("emu-main-dev", payload["branches"])
            lx = payload["branches"]["emu-main-next"]["platforms"]["linux_x64"]
            self.assertEqual(lx["status"], "ready")
            self.assertEqual(lx["variants"]["sdk"]["status"], "ready")
            self.assertEqual(lx["variants"]["g3"]["status"], "pending")

    def test_serialize_json_for_html_and_render_xss_safety(self) -> None:
        raw_xss = "</script><img src=x onerror=alert(1)>&\\'\u2028"
        encoded = serialize_json_for_html({"path": raw_xss})
        self.assertNotIn("</script>", encoded)
        self.assertNotIn("<", encoded)
        self.assertNotIn(">", encoded)
        self.assertNotIn("&", encoded)
        self.assertIn("\\u003c/script\\u003e", encoded)

        payload = _make_sample_dist_payload()
        payload["branches"]["emu-main-next"]["platforms"]["linux_x64"]["variants"][
            "sdk"
        ]["files"].append({"p": f"emulator/{raw_xss}", "c": 10, "u": 10})
        html = render_distribution_html(payload)

        self.assertNotIn("__SIDEBAR_CSS__", html)
        self.assertNotIn("__SIDEBAR_ASIDE_HTML__", html)
        self.assertNotIn("__SIDEBAR_TOGGLE_BTN_HTML__", html)
        self.assertNotIn("__SIDEBAR_JS__", html)
        self.assertNotIn("__DIST_DATA_JSON__", html)
        self.assertNotIn(raw_xss, html)
        self.assertNotIn('onclick="toggleDir(', html)
        self.assertIn('data-toggle-dir="${escHtml(node.path)}"', html)
        self.assertNotRegex(html, r'onclick="[^"]*\$\{')
        self.assertIn("vObj.status === 'ready'", html)
        self.assertIn("go/aemu-perf", html)

    def test_sizes_files_and_publish_cli_dispatch_and_pending_variant(self) -> None:
        parser = argparse.ArgumentParser(prog="emu-dev-cli")
        parser.add_argument("--json", action="store_true")
        subparsers = parser.add_subparsers(dest="subcommand")
        distribution.register_parser(subparsers)

        self.assertIsInstance(
            subparsers.choices["distribution"].get_default(COMMAND_INSTANCE_ATTR),
            Command,
        )
        self.assertIn("dist-size", subparsers.choices)

        dispatcher = CliDispatcher()
        payload = _make_sample_dist_payload(g3_pending=True)
        with tempfile.TemporaryDirectory() as tmp:
            unicode_dir = Path(tmp) / "täst_中文_🚀"
            unicode_dir.mkdir()
            summary_file = unicode_dir / "dist_size_summary.json"
            summary_file.write_text(json.dumps(payload), encoding="utf-8")

            args_sizes = parser.parse_args([
                "--json",
                "distribution",
                "sizes",
                "--summary-json",
                str(summary_file),
            ])
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = dispatcher.dispatch(args_sizes)
            self.assertEqual(code, 0)
            out_sizes = json.loads(buf.getvalue())
            self.assertEqual(out_sizes["status"], "success")
            g3_row = next(r for r in out_sizes["records"] if r["variant"] == "g3")
            self.assertIsNone(g3_row["emu_main_next_zip_bytes"])

            args_g3 = parser.parse_args([
                "distribution",
                "files",
                "--json",
                "--variant",
                "g3",
                "--summary-json",
                str(summary_file),
            ])
            buf = io.StringIO()
            with redirect_stderr(buf):
                code = dispatcher.dispatch(args_g3)
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(buf.getvalue())["status"], "error")

            out_html = unicode_dir / "dist_täst_🚀.html"
            args_pub = parser.parse_args([
                "distribution",
                "publish",
                "--json",
                "--summary-json",
                str(summary_file),
                "--output",
                str(out_html),
            ])
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = dispatcher.dispatch(args_pub)
            self.assertEqual(code, 0)
            self.assertTrue(out_html.is_file())

    def test_typed_cli_errors_keep_remediation_and_exit_codes(self) -> None:
        parser = argparse.ArgumentParser(prog="emu-dev-cli")
        parser.add_argument("--json", action="store_true")
        subparsers = parser.add_subparsers(dest="subcommand")
        distribution.register_parser(subparsers)
        dispatcher = CliDispatcher()

        for subcmd in ("sizes", "files", "publish"):
            for err in (
                AuthError("AB 401 for builds", remediation="Run gcert"),
                UsageError("Bad --only-branch value"),
            ):
                args = parser.parse_args(["--json", "distribution", subcmd])
                buf = io.StringIO()
                with mock.patch(
                    "commands.distribution.handlers.load_or_fetch_distribution_payload",
                    side_effect=err,
                ), redirect_stderr(buf):
                    code = dispatcher.dispatch(args)
                self.assertEqual(code, err.exit_code, f"{subcmd}: {err!r}")
                self.assertNotEqual(code, 1, f"{subcmd} flattened {type(err).__name__}")
                out = json.loads(buf.getvalue())
                self.assertEqual(out["error_code"], err.error_code)
                if err.remediation:
                    self.assertIn("gcert", out["remediation"])

    def test_only_branch_empty_cache_merges_published_gcs_summary(self) -> None:
        published = _make_sample_dist_payload()
        with tempfile.TemporaryDirectory() as tmp:
            empty_cache = Path(tmp)
            with mock.patch(
                "commands.distribution.storage.download_gcs_object",
                return_value=json.dumps(published).encode("utf-8"),
            ) as mock_dl, mock.patch(
                "commands.distribution.storage.collect_distribution_payload",
                return_value={"branches": {}},
            ) as mock_collect:
                load_or_fetch_distribution_payload(
                    collect_live=True,
                    only_branches=["emu-main-next"],
                    cache_dir=empty_cache,
                    gcs_bucket="bkt",
                )
            self.assertEqual(mock_dl.call_args.kwargs["bucket"], "bkt")
            base = mock_collect.call_args.kwargs["base_payload"]
            self.assertEqual(
                sorted(base["branches"]), sorted(published["branches"])
            )

            bad = empty_cache / "dist_size_summary.json"
            for raw in (b"{not json", b"\xff\xfe{}"):
                bad.write_bytes(raw)
                with self.assertRaises(ValueError) as cm:
                    load_or_fetch_distribution_payload(cache_dir=empty_cache)
                self.assertIn(str(bad), str(cm.exception))

            with mock.patch(
                "commands.distribution.storage.download_gcs_object",
                return_value=b"<html>not json</html>",
            ):
                with self.assertRaises(ValueError) as cm:
                    load_or_fetch_distribution_payload(
                        from_gcs=True, cache_dir=empty_cache, gcs_bucket="bkt"
                    )
            self.assertIn("gs://bkt/dist-size/dist_size_summary.json", str(cm.exception))

    def test_malformed_json_hint_matches_its_source(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "summary.json"
            bad.write_bytes(b"{not json")
            with mock.patch(
                "commands.distribution.storage.download_gcs_object"
            ) as mock_dl, self.assertRaises(ValueError) as cm:
                load_or_fetch_distribution_payload(summary_json=bad, from_gcs=True)
            mock_dl.assert_not_called()
            self.assertNotIn("--from-gcs", str(cm.exception))

            cache = Path(tmp) / "cache"
            cache.mkdir()
            (cache / "dist_size_summary.json").write_bytes(b"{not json")
            with self.assertRaises(ValueError) as cm:
                load_or_fetch_distribution_payload(cache_dir=cache)
            self.assertIn("--from-gcs", str(cm.exception))

    def test_gcs_transport_errors_name_action_and_uri(self) -> None:
        for exc, action, call in (
            (
                urllib.error.URLError("proxy refused"),
                "download",
                lambda: download_gcs_object("o.json", bucket="b", token="t"),
            ),
            (
                TimeoutError("timed out"),
                "upload",
                lambda: upload_gcs_object(b"x", "dist/index.html", bucket="b", token="t"),
            ),
        ):
            with mock.patch("urllib.request.urlopen", side_effect=exc):
                with self.assertRaises(RuntimeError) as cm:
                    call()
            msg = str(cm.exception)
            self.assertIn(f"GCS {action} failed for gs://b/", msg)
            self.assertIn("network error", msg)
            self.assertNotIn("Bearer", msg)

        from lib.dashboard_ab import _redact_url_for_log  # pylint: disable=import-outside-toplevel

        self.assertEqual(_redact_url_for_log("http://[::1/x?Signature=s"), "<unparseable URL>")
        self.assertEqual(_redact_url_for_log("https://h:99999/p?q=1"), "<unparseable URL>")
        self.assertEqual(
            _redact_url_for_log("https://u:p@h.example:8443/p?Signature=s#f"),
            "https://h.example:8443/p",
        )

    def test_expand_all_uses_effective_variant_after_branch_fallback(self) -> None:
        html = render_distribution_html(_make_sample_dist_payload())
        self.assertIn("function getEffectiveVariant(platObj)", html)
        render_body = html.split("function renderBranchView()", 1)[1].split("\n    function ", 1)[0]
        expand_body = html.split("function expandAll()", 1)[1].split("\n    function ", 1)[0]
        self.assertIn("getEffectiveVariant(platObj)", render_body)
        self.assertIn("getEffectiveVariant(platObj)", expand_body)
        self.assertNotIn("getActiveVariant(state.platform)", expand_body)
        self.assertIn("vObj && vObj.status === 'ready' ? vObj : null", html)


if __name__ == "__main__":
    unittest.main()
