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

"""Unit tests for emu-dev-cli code-health subcommands and LCOV utilities."""

from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import urllib.error

from clients.artifact_service import FakeHttpTransport
from commands import code_health
from commands.code_health.ab_history import (
    _ab_completion_time,
    _list_green_emu_builds,
    _select_representative_builds,
    collect_emu_coverage_history,
)
from commands.code_health.fetcher import (
    read_json_dict_safe,
    resolve_emu_lcov_path,
    resolve_studio_adh_lcov_path,
    resolve_suite_lcov,
)
from commands.code_health.html_renderer import render_code_health_html
from commands.code_health.lcov_parser import (
    compress_line_ranges,
    is_generated_code_path,
    normalize_adh_path,
    normalize_emu_path,
    parse_lcov,
    parse_lcov_file_detail,
)
from commands.code_health.lcov_rollup import (
    aggregate_coverage,
    summarize_lcov_for_history,
)
from commands.code_health.payload import (
    build_dashboard_payload,
    upload_html_to_gcs,
)
from core.command import COMMAND_INSTANCE_ATTR, Command
from core.dispatcher import CliDispatcher
from core.errors import AuthError, ExecutionError
from lib.dashboard_ab import AbRestQueryClient

SAMPLE_LCOV = """TN:
SF:external/goldfish+/emulator/libs/file/file.cc
FN:10,ReadFile
FN:25,WriteFile
FNDA:5,ReadFile
FNDA:0,WriteFile
FNF:2
FNH:1
DA:10,5
DA:11,5
DA:12,0
DA:13,0
DA:14,0
DA:25,0
DA:26,0
LF:7
LH:2
BRDA:10,0,0,5
BRDA:10,0,1,0
BRF:2
BRH:1
end_of_record
TN:
SF:external/goldfish+/emulator/libs/ini_file/ini_file.cc
FN:5,ParseIni
FNDA:3,ParseIni
FNF:1
FNH:1
DA:5,3
DA:6,3
DA:7,3
LF:3
LH:3
BRF:0
BRH:0
end_of_record
TN:
SF:external/gfxstream+/host/vulkan/VkDecoder.cpp
DA:100,1
DA:101,0
end_of_record
"""


class CodeHealthTest(unittest.TestCase):

    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.lcov_path = Path(self.tmp_dir.name) / "coverage_report.dat"
        self.lcov_path.write_text(SAMPLE_LCOV, encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_normalize_paths_and_compress_ranges(self) -> None:
        self.assertEqual(
            normalize_emu_path("external/goldfish+/emulator/libs/file.cc"),
            "goldfish/emulator/libs/file.cc",
        )
        self.assertEqual(
            normalize_emu_path("external/gfxstream+/host/Vk.cpp"),
            "gfxstream/host/Vk.cpp",
        )
        self.assertEqual(
            normalize_emu_path("external/aemu+/base/Log.cpp"),
            "aemu/base/Log.cpp",
        )
        self.assertEqual(
            normalize_adh_path("src/main/App.ts"),
            "cli/android-device-hub/electron/src/main/App.ts",
        )
        self.assertEqual(compress_line_ranges([]), [])
        self.assertEqual(compress_line_ranges([5]), ["5"])
        self.assertEqual(
            compress_line_ranges([12, 13, 14, 25, 26, 40]),
            ["12-14", "25-26", "40"],
        )

    def test_parse_lcov_merges_duplicate_sf_records_consistently(self) -> None:
        dup_lcov = """TN:run1
SF:external/goldfish+/emulator/libs/foo.cc
FNDA:1,Alpha
FNDA:0,Beta
DA:1,1
DA:2,0
LF:2
LH:1
end_of_record
TN:run2
SF:external/goldfish+/emulator/libs/foo.cc
FNDA:0,Alpha
FNDA:2,Beta
DA:1,0
DA:2,3
LF:2
LH:1
end_of_record
"""
        dup_path = Path(self.tmp_dir.name) / "täst_中文_🚀.dat"
        dup_path.write_text(dup_lcov, encoding="utf-8")

        files = parse_lcov(dup_path)
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0]["lh"], 2)
        self.assertEqual(files[0]["lf"], 2)
        self.assertEqual(files[0]["fnh"], 2)
        self.assertEqual(files[0]["fnf"], 2)

        detail = parse_lcov_file_detail(dup_path, "foo.cc")
        self.assertTrue(detail["found"])
        self.assertEqual(detail["lh"], 2)
        self.assertEqual(detail["lf"], 2)
        self.assertEqual(detail["line_pct"], 100.0)
        self.assertEqual(detail["covered_lines_count"], 2)
        self.assertEqual(detail["uncovered_lines_count"], 0)
        self.assertEqual(detail["uncovered_line_ranges"], [])
        self.assertEqual(detail["uncovered_functions"], [])

    def test_parse_lcov_file_detail_and_aggregate(self) -> None:
        files = parse_lcov(self.lcov_path)
        self.assertEqual(len(files), 3)
        detail = parse_lcov_file_detail(self.lcov_path, "file.cc")
        self.assertTrue(detail["found"])
        self.assertEqual(detail["uncovered_lines_count"], 5)
        self.assertEqual(detail["uncovered_line_ranges"], ["12-14", "25-26"])
        self.assertEqual(detail["uncovered_functions"], ["WriteFile"])

        ambig = parse_lcov_file_detail(self.lcov_path, ".cc")
        self.assertTrue(ambig["ambiguous"])
        missing = parse_lcov_file_detail(self.lcov_path, "nonexistent.cc")
        self.assertFalse(missing["found"])

        top = aggregate_coverage(files, path_filter="", depth=1)
        self.assertEqual(top["summary_stats"]["line_pct"], 50.0)
        self.assertEqual(
            sorted(e["path"] for e in top["entries"]), ["gfxstream", "goldfish"]
        )

    def test_generated_code_detection_and_filtering(self) -> None:
        self.assertTrue(
            is_generated_code_path(
                "gfxstream/host/vulkan/cereal/common/goldfish_vk_marshaling.cpp"
            )
        )
        self.assertFalse(
            is_generated_code_path("goldfish/emulator/libs/file/file.cc")
        )
        lcov_with_gen = (
            SAMPLE_LCOV
            + "TN:\nSF:external/gfxstream+/host/vulkan/cereal/m.cpp\n"
            "LF:100\nLH:2\nend_of_record\n"
        )
        gen_path = Path(self.tmp_dir.name) / "coverage_with_gen.dat"
        gen_path.write_text(lcov_with_gen, encoding="utf-8")
        parsed = parse_lcov(gen_path)
        default_rollup = aggregate_coverage(parsed, path_filter="", depth=1)
        self.assertEqual(default_rollup["summary_stats"]["file_count"], 3)
        self.assertEqual(
            default_rollup["summary_stats"]["generated_files_excluded"], 1
        )
        with_gen = aggregate_coverage(
            parsed, path_filter="", depth=1, include_generated=True
        )
        self.assertEqual(with_gen["summary_stats"]["lf"], 112)

    def test_render_code_health_html_xss_and_pending_guards(self) -> None:
        raw_xss = "</script><img src=x onerror=alert(1)>&\\'\u2028"
        payload = {
            "generated_at": "2026-10-18T00:00:00Z",
            "current_page": "code-health",
            "nav_pages": [],
            "repos": {"xss": raw_xss},
        }
        html = render_code_health_html(payload)
        self.assertNotIn("__COVERAGE_DATA_JSON__", html)
        self.assertNotIn("__SIDEBAR_JS__", html)
        self.assertNotIn(raw_xss, html)
        self.assertIn("\\u003c/script\\u003e", html)
        self.assertNotRegex(html, r'on[a-z]+="[^"]*\$\{')
        self.assertIn("function safeExternalUrl(", html)
        self.assertIn("escHtml(history[0].build_id)", html)
        self.assertIn("linux: 'Linux'", html)
        self.assertIn("buildBadge.style.display = 'none'", html)

    def test_ab_completion_time_pagination_and_null_builds(self) -> None:
        http = FakeHttpTransport()
        client = AbRestQueryClient(
            token="t", http_transport=http, quota_project=""
        )
        http.queue_get_response(
            {
                "build": {
                    "buildId": "17029943",
                    "completionTimestamp": "1795464000000",
                }
            }
        )
        ts = _ab_completion_time(
            "17029943", "emulator_linux_x64", ab_client=client
        )
        self.assertEqual(ts, "2026-11-23T20:00:00Z")

        http.queue_get_response(
            {
                "builds": [
                    {
                        "buildId": "17029943",
                        "successful": True,
                        "completionTimestamp": "1795464000000",
                    }
                ],
                "nextPageToken": "tok2",
            }
        )
        http.queue_get_response(
            {
                "builds": [
                    {
                        "buildId": "17000000",
                        "successful": True,
                        "completionTimestamp": "1795377600000",
                    }
                ]
            }
        )
        builds = _list_green_emu_builds(
            min_build_id=17000000, max_pages=3, ab_client=client
        )
        self.assertEqual([b["build_id"] for b in builds], ["17000000", "17029943"])

        http.queue_get_response({"builds": None})
        self.assertEqual(
            _list_green_emu_builds(min_build_id=17000000, ab_client=client), []
        )

    def test_summarize_lcov_for_history_and_limit_one_selection(self) -> None:
        builds = [
            {"build_id": str(16638344 + i * 100), "completed_at": ""}
            for i in range(5)
        ]
        sel_one = _select_representative_builds(builds, limit=1)
        self.assertEqual(len(sel_one), 1)
        self.assertEqual(sel_one[0]["build_id"], builds[-1]["build_id"])

        builds_40 = [
            {"build_id": str(16638344 + i * 100), "completed_at": ""}
            for i in range(40)
        ]
        selected = _select_representative_builds(builds_40, limit=10)
        self.assertEqual(len(selected), 10)
        self.assertEqual(selected[0]["build_id"], builds_40[0]["build_id"])

    def test_history_cold_cache_and_upload_errors_propagate(self) -> None:
        cache_dir = Path(self.tmp_dir.name) / "cold-cache"
        with mock.patch(
            "commands.code_health.ab_history.download_gcs_object",
            side_effect=RuntimeError("GCS 401"),
        ), mock.patch(
            "commands.code_health.ab_history._list_green_emu_builds",
            side_effect=AuthError("AB 401", remediation="Run gcert"),
        ):
            with self.assertRaises(AuthError):
                collect_emu_coverage_history(limit=5, cache_dir=cache_dir)

        files = parse_lcov(self.lcov_path)
        entry = summarize_lcov_for_history(
            files, build_id="17029943", completed_at="2026-11-24T20:00:00Z"
        )
        with mock.patch(
            "commands.code_health.ab_history.download_gcs_object",
            return_value=b"",
        ), mock.patch(
            "commands.code_health.ab_history._list_green_emu_builds",
            return_value=[{"build_id": "17029943", "completed_at": "2026-11-24T20:00:00Z"}],
        ), mock.patch(
            "commands.code_health.ab_history.upload_gcs_object",
            side_effect=RuntimeError("GCS upload 403"),
        ):
            with self.assertRaises(RuntimeError):
                collect_emu_coverage_history(
                    limit=5,
                    current_entry=entry,
                    cache_dir=cache_dir,
                    upload_gcs=True,
                )

    def test_fetcher_malformed_json_cache_and_adh_resolution(self) -> None:
        tmp_path = Path(self.tmp_dir.name)
        non_obj = tmp_path / "non_obj.json"
        non_obj.write_text("[]", encoding="utf-8")
        self.assertEqual(read_json_dict_safe(non_obj), {})

        cache_dir = tmp_path / "lcov-cache"
        def fake_fetch(*, build_number, ab_target, artifact, out_dir, token=None):
            del build_number, ab_target, token
            (Path(out_dir) / artifact).write_text(SAMPLE_LCOV, encoding="utf-8")
            return None

        with mock.patch(
            "commands.code_health.fetcher.resolve_build_number",
            return_value="17029943",
        ), mock.patch(
            "commands.code_health.fetcher.fetch_ab_artifact",
            side_effect=fake_fetch,
        ), mock.patch(
            "commands.code_health.fetcher._ab_completion_time",
            return_value="2026-11-24T20:00:00Z",
        ):
            p, meta = resolve_emu_lcov_path(cache_dir=cache_dir)
            self.assertTrue(p.is_file())
            self.assertEqual(meta["build_id"], "17029943")

            meta_file = cache_dir / "lcov" / "17029943_emulator_linux_x64_meta.json"
            meta_file.write_text("[]", encoding="utf-8")
            _, meta2 = resolve_emu_lcov_path(cache_dir=cache_dir)
            self.assertEqual(meta2["completed_at"], "2026-11-24T20:00:00Z")

        with mock.patch(
            "commands.code_health.fetcher.resolve_build_number",
            return_value="17029944",
        ), mock.patch(
            "commands.code_health.fetcher.fetch_ab_artifact",
            return_value=None,
        ):
            with self.assertRaises(RuntimeError) as cm:
                resolve_emu_lcov_path(cache_dir=cache_dir)
            self.assertNotIn(": None", str(cm.exception))
            self.assertIn("gcert", str(cm.exception))

        adh_dir = tmp_path / "adh"
        adh_lcov = (
            adh_dir
            / "workspace/cli/android-device-hub/electron/coverage-vitest-ast/lcov.info"
        )
        adh_lcov.parent.mkdir(parents=True)
        adh_lcov.write_text(SAMPLE_LCOV, encoding="utf-8")
        (adh_dir / "adh_coverage_summary.json").write_text("null", encoding="utf-8")
        resolved, adh_meta = resolve_studio_adh_lcov_path(adh_dir=adh_dir)
        self.assertEqual(resolved, adh_lcov)
        self.assertEqual(adh_meta, {})

        with self.assertRaises(ValueError) as repo_cm:
            resolve_suite_lcov("unknown-repo", "linux", "unit")
        self.assertIn("emu-main-next", str(repo_cm.exception))

    def test_build_payload_local_lcov_does_not_leak_to_macos_and_handles_cli_error(
        self,
    ) -> None:
        with mock.patch(
            "commands.code_health.payload.resolve_emu_lcov_path",
            side_effect=[
                (
                    self.lcov_path,
                    {
                        "build_id": "local",
                        "branch": "git_emu-main-next",
                        "target": "emulator_linux_x64",
                        "completed_at": "2026-11-24T22:00:00Z",
                    },
                ),
                ExecutionError("macOS build lookup failed"),
            ],
        ) as mock_resolve:
            dash_payload = build_dashboard_payload(
                local_lcov=self.lcov_path,
                adh_dir=Path(self.tmp_dir.name),
                cache_dir=Path(self.tmp_dir.name) / "dash-cache",
                macos_build_id="17029000",
            )
        self.assertIsNone(mock_resolve.call_args_list[1].kwargs["local_lcov"])
        self.assertEqual(
            mock_resolve.call_args_list[1].kwargs["build_id"], "17029000"
        )
        emu_plats = dash_payload["repos"]["emu-main-next"]["platforms"]
        self.assertEqual(emu_plats["linux"]["status"], "ready")
        self.assertEqual(emu_plats["macos"]["status"], "pending")

    def test_cli_dispatch_publish_and_non_ascii_paths(self) -> None:
        parser = argparse.ArgumentParser(prog="emu-dev-cli")
        parser.add_argument("--json", action="store_true")
        subparsers = parser.add_subparsers(dest="subcommand")
        code_health.register_parser(subparsers)
        self.assertIsInstance(
            subparsers.choices["code-health"].get_default(
                COMMAND_INSTANCE_ATTR
            ),
            Command,
        )
        dispatcher = CliDispatcher()

        unicode_dir = Path(self.tmp_dir.name) / "täst_中文_🚀"
        unicode_dir.mkdir()
        u_lcov = unicode_dir / "cov_🚀.dat"
        u_lcov.write_text(SAMPLE_LCOV, encoding="utf-8")
        u_out = unicode_dir / "code_health_🚀.html"

        args_cov = parser.parse_args([
            "code-health",
            "coverage",
            "goldfish/emulator/libs",
            "--local-lcov",
            str(u_lcov),
            "--json",
        ])
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(dispatcher.dispatch(args_cov), 0)
        self.assertEqual(json.loads(buf.getvalue())["summary_stats"]["file_count"], 2)

        args_pub = parser.parse_args([
            "code-health",
            "publish",
            "--local-lcov",
            str(u_lcov),
            "--macos-local-lcov",
            str(u_lcov),
            "--adh-dir",
            str(unicode_dir),
            "--out",
            str(u_out),
            "--upload-gcs",
            "--json",
        ])
        buf_pub = io.StringIO()
        with mock.patch(
            "commands.code_health.payload.upload_gcs_object",
            return_value="gs://android-devtools-emulator-archive/code-health/index.html",
        ), redirect_stdout(buf_pub):
            self.assertEqual(dispatcher.dispatch(args_pub), 0)
        pub_out = json.loads(buf_pub.getvalue())
        self.assertEqual(pub_out["status"], "success")
        self.assertTrue(u_out.is_file())
        self.assertEqual(
            pub_out["gcs_uri"],
            "gs://android-devtools-emulator-archive/code-health/index.html",
        )

        with mock.patch(
            "commands.code_health.payload.upload_gcs_object",
            return_value="gs://b/k",
        ) as mock_up:
            self.assertEqual(upload_html_to_gcs(u_out, bucket="b", object_name="k"), "gs://b/k")
            self.assertEqual(mock_up.call_args.kwargs["bucket"], "b")

        args_hist = parser.parse_args(["code-health", "history", "--json"])
        err_buf = io.StringIO()
        with mock.patch(
            "commands.code_health.publish_handlers.collect_emu_coverage_history",
            side_effect=AuthError("AB 401", remediation="Run gcert"),
        ), redirect_stderr(err_buf):
            self.assertEqual(dispatcher.dispatch(args_hist), 3)
        err_json = json.loads(err_buf.getvalue())
        self.assertEqual(err_json["status"], "error")
        self.assertEqual(err_json["remediation"], "Run gcert")

    def test_cli_dispatch_uncovered_excluded_tests_and_history(self) -> None:
        parser = argparse.ArgumentParser(prog="emu-dev-cli")
        parser.add_argument("--json", action="store_true")
        subparsers = parser.add_subparsers(dest="subcommand")
        code_health.register_parser(subparsers)
        dispatcher = CliDispatcher()

        args_uncov = parser.parse_args([
            "code-health",
            "uncovered",
            "file.cc",
            "--local-lcov",
            str(self.lcov_path),
            "--json",
        ])
        out_buf = io.StringIO()
        with redirect_stdout(out_buf):
            self.assertEqual(dispatcher.dispatch(args_uncov), 0)
        uncov_data = json.loads(out_buf.getvalue())
        self.assertEqual(uncov_data["status"], "success")
        self.assertEqual(
            uncov_data["path"], "goldfish/emulator/libs/file/file.cc"
        )
        self.assertEqual(uncov_data["uncovered_lines_count"], 5)
        self.assertEqual(
            uncov_data["uncovered_line_ranges"], ["12-14", "25-26"]
        )
        self.assertEqual(uncov_data["uncovered_functions"], ["WriteFile"])

        args_uncov_txt = parser.parse_args([
            "code-health",
            "uncovered",
            "file.cc",
            "--local-lcov",
            str(self.lcov_path),
        ])
        txt_buf = io.StringIO()
        with redirect_stdout(txt_buf):
            self.assertEqual(dispatcher.dispatch(args_uncov_txt), 0)
        self.assertIn("12-14, 25-26", txt_buf.getvalue())
        self.assertIn("WriteFile", txt_buf.getvalue())

        args_ambig = parser.parse_args([
            "code-health",
            "uncovered",
            ".cc",
            "--local-lcov",
            str(self.lcov_path),
            "--json",
        ])
        err_ambig = io.StringIO()
        with redirect_stderr(err_ambig):
            self.assertEqual(dispatcher.dispatch(args_ambig), 1)
        self.assertEqual(len(json.loads(err_ambig.getvalue())["matches"]), 2)

        args_missing = parser.parse_args([
            "code-health",
            "uncovered",
            "does_not_exist.cc",
            "--local-lcov",
            str(self.lcov_path),
            "--json",
        ])
        err_missing = io.StringIO()
        with redirect_stderr(err_missing):
            self.assertEqual(dispatcher.dispatch(args_missing), 1)
        self.assertEqual(json.loads(err_missing.getvalue())["status"], "error")

        args_excl = parser.parse_args([
            "code-health",
            "excluded-tests",
            "--json",
        ])
        out_excl = io.StringIO()
        with redirect_stdout(out_excl):
            self.assertEqual(dispatcher.dispatch(args_excl), 0)
        excl_data = json.loads(out_excl.getvalue())
        self.assertEqual(excl_data["status"], "success")
        self.assertTrue(excl_data["excluded_groups"])

        args_excl_mac = parser.parse_args([
            "code-health",
            "excluded-tests",
            "--platform",
            "macos",
            "--json",
        ])
        out_mac = io.StringIO()
        with redirect_stdout(out_mac):
            self.assertEqual(dispatcher.dispatch(args_excl_mac), 0)
        self.assertIn("macOS", json.loads(out_mac.getvalue())["heading"])

        args_excl_studio = parser.parse_args([
            "code-health",
            "excluded-tests",
            "--repo",
            "studio-main",
            "--json",
        ])
        out_studio = io.StringIO()
        with redirect_stdout(out_studio):
            self.assertEqual(dispatcher.dispatch(args_excl_studio), 0)
        self.assertIn("Vitest", json.loads(out_studio.getvalue())["heading"])

        args_excl_win = parser.parse_args([
            "code-health",
            "excluded-tests",
            "--platform",
            "windows",
            "--json",
        ])
        err_win = io.StringIO()
        with redirect_stderr(err_win):
            self.assertEqual(dispatcher.dispatch(args_excl_win), 1)
        self.assertEqual(json.loads(err_win.getvalue())["status"], "error")

        fake_history = [
            {
                "build_id": "17029000",
                "completed_at": "2026-11-23T12:00:00Z",
                "hand": {
                    "files": 10,
                    "lh": 50,
                    "lf": 100,
                    "line_pct": 50.0,
                    "branch_pct": 40.0,
                    "func_pct": 60.0,
                },
                "dirs": {
                    "goldfish": {
                        "hand": {
                            "files": 8,
                            "lh": 40,
                            "lf": 80,
                            "line_pct": 50.0,
                            "branch_pct": 42.0,
                            "func_pct": 61.0,
                        }
                    }
                },
            },
            {
                "build_id": "17029943",
                "completed_at": "2026-11-24T12:00:00Z",
                "hand": {
                    "files": 10,
                    "lh": 55,
                    "lf": 100,
                    "line_pct": 55.0,
                    "branch_pct": 45.0,
                    "func_pct": 62.0,
                },
                "dirs": {
                    "goldfish": {
                        "hand": {
                            "files": 8,
                            "lh": 44,
                            "lf": 80,
                            "line_pct": 55.0,
                            "branch_pct": 46.0,
                            "func_pct": 63.0,
                        }
                    }
                },
            },
        ]
        args_hist_ok = parser.parse_args([
            "code-health",
            "history",
            "goldfish",
            "--limit",
            "10",
            "--json",
        ])
        out_hist = io.StringIO()
        with mock.patch(
            "commands.code_health.publish_handlers.collect_emu_coverage_history",
            return_value=fake_history,
        ), redirect_stdout(out_hist):
            self.assertEqual(dispatcher.dispatch(args_hist_ok), 0)
        hist_data = json.loads(out_hist.getvalue())
        self.assertEqual(hist_data["status"], "success")
        self.assertEqual(hist_data["count"], 2)
        self.assertEqual(hist_data["builds"][0]["delta_line_pct"], None)
        self.assertEqual(hist_data["builds"][1]["delta_line_pct"], 5.0)
        self.assertIn("+5.00%", hist_data["summary"])

        args_hist_md = parser.parse_args(["code-health", "history", "--limit", "10"])
        out_hist_md = io.StringIO()
        with mock.patch(
            "commands.code_health.publish_handlers.collect_emu_coverage_history",
            return_value=fake_history,
        ), redirect_stdout(out_hist_md):
            self.assertEqual(dispatcher.dispatch(args_hist_md), 0)
        self.assertIn("#17029943", out_hist_md.getvalue())

        html = render_code_health_html({"repos": {}})
        self.assertIn("String(s ?? '')", html)

    def test_history_upload_preserves_gcs_entries_missing_locally(self) -> None:
        cache = Path(self.tmp_dir.name) / "cache"
        cache.mkdir()

        def entry(bid):
            return {"build_id": bid, "completed_at": "", "hand": {}, "all": {}, "dirs": {}}

        local = {"builds": {"16700000": entry("16700000")}}
        (cache / "emu_coverage_history.json").write_text(
            json.dumps(local), encoding="utf-8"
        )
        gcs = {"builds": {b: entry(b) for b in ("16700000", "16800000")}}
        with mock.patch(
            "commands.code_health.ab_history._list_green_emu_builds",
            return_value=[],
        ), mock.patch(
            "commands.code_health.ab_history.download_gcs_object",
            return_value=json.dumps(gcs).encode(),
        ), mock.patch(
            "commands.code_health.ab_history.upload_gcs_object"
        ) as up:
            collect_emu_coverage_history(limit=50, cache_dir=cache, upload_gcs=True)
        uploaded = json.loads(up.call_args.kwargs["data"])
        self.assertEqual(sorted(uploaded["builds"]), ["16700000", "16800000"])

        (cache / "emu_coverage_history.json").write_text(
            json.dumps(local), encoding="utf-8"
        )
        with mock.patch(
            "commands.code_health.ab_history._list_green_emu_builds",
            return_value=[],
        ), mock.patch(
            "commands.code_health.ab_history.download_gcs_object",
            side_effect=RuntimeError("GCS download failed (HTTP 503)"),
        ), mock.patch(
            "commands.code_health.ab_history.upload_gcs_object"
        ) as up:
            collect_emu_coverage_history(limit=50, cache_dir=cache, upload_gcs=True)
        up.assert_not_called()

        not_found = RuntimeError("GCS download failed (HTTP 404)")
        not_found.__cause__ = urllib.error.HTTPError(
            "https://storage.googleapis.com/x", 404, "Not Found", {}, io.BytesIO()
        )
        with mock.patch(
            "commands.code_health.ab_history._list_green_emu_builds",
            return_value=[],
        ), mock.patch(
            "commands.code_health.ab_history.download_gcs_object",
            side_effect=not_found,
        ), mock.patch(
            "commands.code_health.ab_history.upload_gcs_object"
        ) as up:
            collect_emu_coverage_history(limit=50, cache_dir=cache, upload_gcs=True)
        self.assertEqual(
            sorted(json.loads(up.call_args.kwargs["data"])["builds"]), ["16700000"]
        )

    def test_history_upload_bootstraps_when_gcs_object_is_missing(self) -> None:
        cache = Path(self.tmp_dir.name) / "cache404"
        cache.mkdir()
        entry = {"build_id": "16700000", "completed_at": "", "hand": {}, "all": {}, "dirs": {}}
        (cache / "emu_coverage_history.json").write_text(
            json.dumps({"builds": {"16700000": entry}}), encoding="utf-8"
        )
        not_found = urllib.error.HTTPError(
            "https://storage.googleapis.com/x", 404, "Not Found", {}, io.BytesIO()
        )
        with mock.patch("urllib.request.urlopen", side_effect=not_found), mock.patch(
            "commands.code_health.ab_history._list_green_emu_builds", return_value=[]
        ), mock.patch("commands.code_health.ab_history.upload_gcs_object") as up:
            collect_emu_coverage_history(
                limit=50, cache_dir=cache, upload_gcs=True, token="t"
            )
        up.assert_called_once()

    def test_cli_handlers_preserve_auth_error_exit_code_and_remediation(
        self,
    ) -> None:
        parser = argparse.ArgumentParser(prog="emu-dev-cli")
        parser.add_argument("--json", action="store_true")
        code_health.register_parser(parser.add_subparsers(dest="subcommand"))
        auth = AuthError("AB 401", remediation="Run gcert")
        for argv, target in (
            (["code-health", "history", "--json"],
             "commands.code_health.publish_handlers.collect_emu_coverage_history"),
            (["code-health", "coverage", "--json"],
             "commands.code_health.handlers.resolve_suite_lcov"),
            (["code-health", "uncovered", "file.cc", "--json"],
             "commands.code_health.handlers.resolve_suite_lcov"),
            (["code-health", "publish", "--json"],
             "commands.code_health.publish_handlers.build_dashboard_payload"),
        ):
            err_buf = io.StringIO()
            with mock.patch(target, side_effect=auth), redirect_stderr(err_buf):
                self.assertEqual(
                    CliDispatcher().dispatch(parser.parse_args(argv)), 3, argv
                )
            self.assertEqual(json.loads(err_buf.getvalue())["remediation"], "Run gcert")

    def test_build_payload_propagates_macos_history_upload_failure(self) -> None:
        def fake_resolve(target=None, **_):
            bid = "17029943" if target == "emulator_linux_x64" else "17029950"
            return self.lcov_path, {
                "build_id": bid,
                "branch": "git_emu-main-next",
                "target": target,
                "completed_at": "",
            }

        def fake_upload(*, gcs_object_name, **_):
            if "macos" in gcs_object_name:
                raise RuntimeError("GCS upload failed (HTTP 503)")
            return f"gs://b/{gcs_object_name}"

        tmp = Path(self.tmp_dir.name)
        with mock.patch(
            "commands.code_health.payload.resolve_emu_lcov_path",
            side_effect=fake_resolve,
        ), mock.patch(
            "commands.code_health.ab_history._list_green_emu_builds",
            return_value=[],
        ), mock.patch(
            "commands.code_health.ab_history.download_gcs_object",
            return_value=b"",
        ), mock.patch(
            "commands.code_health.ab_history.upload_gcs_object",
            side_effect=fake_upload,
        ):
            with self.assertRaisesRegex(RuntimeError, "HTTP 503"):
                build_dashboard_payload(
                    adh_dir=tmp / "adh",
                    cache_dir=tmp / "cache",
                    upload_history_gcs=True,
                )

        def auth_on_macos(target=None, **kwargs):
            if target != "emulator_linux_x64":
                raise AuthError("AB 401", remediation="Run gcert")
            return fake_resolve(target=target, **kwargs)

        with mock.patch(
            "commands.code_health.payload.resolve_emu_lcov_path",
            side_effect=auth_on_macos,
        ), mock.patch(
            "commands.code_health.ab_history._list_green_emu_builds",
            return_value=[],
        ), mock.patch(
            "commands.code_health.ab_history.download_gcs_object",
            return_value=b"",
        ):
            with self.assertRaises(AuthError):
                build_dashboard_payload(adh_dir=tmp / "adh", cache_dir=tmp / "cache2")

    def test_build_payload_raises_on_linux_artifact_error(self) -> None:
        tmp = Path(self.tmp_dir.name)
        with mock.patch(
            "commands.code_health.payload.resolve_emu_lcov_path",
            side_effect=RuntimeError("Linux LCOV artifact missing"),
        ), mock.patch(
            "commands.code_health.ab_history._list_green_emu_builds",
            return_value=[],
        ), mock.patch(
            "commands.code_health.ab_history.download_gcs_object",
            return_value=b"",
        ):
            with self.assertRaisesRegex(RuntimeError, "Linux LCOV artifact missing"):
                build_dashboard_payload(adh_dir=tmp / "adh", cache_dir=tmp / "cache")

    def test_history_listing_errors_and_completion_time_auth(self) -> None:
        warm = Path(self.tmp_dir.name) / "warm"
        warm.mkdir()
        cached = {"builds": {"16700000": {"build_id": "16700000", "completed_at": "",
                                          "hand": {}, "all": {}, "dirs": {}}}}
        (warm / "emu_coverage_history.json").write_text(json.dumps(cached), encoding="utf-8")
        with mock.patch(
            "commands.code_health.ab_history._list_green_emu_builds",
            side_effect=AuthError("AB 401", remediation="Run gcert"),
        ):
            with self.assertRaises(AuthError):
                collect_emu_coverage_history(limit=5, cache_dir=warm)
        with mock.patch(
            "commands.code_health.ab_history._list_green_emu_builds",
            side_effect=RuntimeError("AB 503"),
        ):
            result = collect_emu_coverage_history(limit=5, cache_dir=warm)
        self.assertEqual([r["build_id"] for r in result], ["16700000"])

        cold = Path(self.tmp_dir.name) / "cold"
        with mock.patch(
            "commands.code_health.ab_history.download_gcs_object",
            return_value=b"",
        ), mock.patch(
            "commands.code_health.ab_history._list_green_emu_builds",
            side_effect=RuntimeError("AB 503"),
        ):
            with self.assertRaisesRegex(RuntimeError, "AB 503"):
                collect_emu_coverage_history(limit=5, cache_dir=cold)

        client = mock.Mock()
        client.get_build_completion_time.side_effect = AuthError("AB 401")
        with self.assertRaises(AuthError):
            _ab_completion_time("17029943", "emulator_linux_x64", ab_client=client)
        client.get_build_completion_time.side_effect = ExecutionError("AB 500")
        self.assertEqual(
            _ab_completion_time("17029943", "emulator_linux_x64", ab_client=client), ""
        )

    def test_parse_lcov_merges_duplicate_brda_with_max(self) -> None:
        brda_lcov = """TN:a
SF:external/goldfish+/emulator/libs/bar.cc
DA:1,1
BRDA:1,0,0,0
BRDA:1,0,1,2
LF:1
LH:1
BRF:2
BRH:1
end_of_record
TN:b
SF:external/goldfish+/emulator/libs/bar.cc
DA:1,1
BRDA:1,0,0,3
BRDA:1,0,1,-
LF:1
LH:1
BRF:2
BRH:1
end_of_record
"""
        path = Path(self.tmp_dir.name) / "brda.dat"
        path.write_text(brda_lcov, encoding="utf-8")
        files = parse_lcov(path)
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0]["brf"], 2)
        self.assertEqual(files[0]["brh"], 2)


if __name__ == "__main__":
    unittest.main()
