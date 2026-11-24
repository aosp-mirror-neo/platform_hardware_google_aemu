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
"""Stamp sensitivity, completeness guard, and status parity tests for P1."""

from __future__ import annotations

from dataclasses import replace
import itertools
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest

from commands.harness.plugin_installer import (
    REQUIRED_PLUGIN_FILES,
    SIDECAR_LIBS_CATALOG_RELPATH,
    SIDECAR_WEB_SECURITY_RELPATH,
    get_harness_plugin_status,
    install_harness_plugin,
)
import install.plugin_bundle as pb
import install.plugin_bundle_stamp as pb_stamp
from lib.goldfish_libs_catalog import REUSABLE_LIBS_CATALOG
from testlib.plugin_bundle_fixtures import (
    FakeStatResult,
    build_minimal_cli_src,
    build_plugin_source_tree,
    build_release_layout,
    build_standard_reconciliation_fixture,
    capture_warnings_and_stdout,
    make_raising,
)

REPO_TOOL_ROOT: Path = Path(__file__).resolve().parents[1]
REAL_PLUGIN_DIR: Path = REPO_TOOL_ROOT / "harness" / "plugin"


def _default_spec(catalog=REUSABLE_LIBS_CATALOG) -> pb.PluginBundleSpec:
    return pb.PluginBundleSpec(
        required_plugin_files=REQUIRED_PLUGIN_FILES,
        sidecar_libs_catalog_relpath=SIDECAR_LIBS_CATALOG_RELPATH,
        sidecar_web_security_relpath=SIDECAR_WEB_SECURITY_RELPATH,
        reusable_libs_catalog=catalog,
    )


class StampSensitivityCompletenessAndStatusParityTest(unittest.TestCase):
    """Suites 14, 15: Stamp sensitivity, completeness guard, status parity."""

    def _install_and_read_stamp(
        self,
        base: Path,
        counter: itertools.count[int],
        src: Path,
        cli_src: Path,
        mode: str = "bundle",
    ) -> str:
        dest = base / f"d_{next(counter)}" / "plugins" / "aemu-harness"
        rep = install_harness_plugin(
            target_dir=dest,
            source_plugin_dir=src,
            cli_command="emu-dev-cli",
            cli_src_dir=cli_src,
            pstack_skills=mode,
        )
        self.assertTrue(rep["installed"], msg=str(rep))
        pj = json.loads((dest / "plugin.json").read_text(encoding="utf-8"))
        return pj["version"]

    def test_checked_in_plugin_json_keys_and_completeness_guard(self) -> None:
        pj = json.loads(
            (REAL_PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))
        self.assertTrue(
            set(pj.keys()) <= pb.ALLOWED_PLUGIN_JSON_KEYS,
            msg=str(pj.keys()),
        )
        self.assertIn("logo", pj)
        self.assertNotIn("icon", pj)
        self.assertNotIn("keywords", pj)

        exemptions = {
            "README.md":
                "Maintainer documentation, never loaded by Jetski.",
            "assets/logo.svg":
                "Static brand SVG asset; covered by plugin.json 'logo'.",
        }
        covered = set(REQUIRED_PLUGIN_FILES) | {
            SIDECAR_LIBS_CATALOG_RELPATH,
            pb_stamp.UPSTREAM_MANIFEST_RELPATH,
            pb_stamp.FIRST_PARTY_SHARED_MANIFEST_RELPATH,
        }
        # Files digested inside UPSTREAM.json / first_party_shared_manifest.json
        # are transitively covered because both manifests' raw bytes are hashed.
        for manifest_rel in (
                pb_stamp.UPSTREAM_MANIFEST_RELPATH,
                pb_stamp.FIRST_PARTY_SHARED_MANIFEST_RELPATH,
        ):
            manifest_path = REAL_PLUGIN_DIR / manifest_rel
            if manifest_path.is_file():
                doc = json.loads(manifest_path.read_text(encoding="utf-8"))
                covered.update((doc.get("files") or {}).keys())
                for entry in doc.get("skills") or ():
                    covered.update((entry.get("files") or {}).keys())
        for path in sorted(REAL_PLUGIN_DIR.rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            rel = path.relative_to(REAL_PLUGIN_DIR).as_posix()
            self.assertTrue(
                rel in covered or rel in exemptions,
                msg=f"Uncovered file in harness/plugin/: {rel}",
            )

    def test_stamp_sensitivity_plugin_and_manifest_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = build_standard_reconciliation_fixture(
                base / "src_plugin",
                include_unlisted=False,
            )
            cli_src = build_minimal_cli_src(base / "cli_src")
            counter = itertools.count(1)

            base_stamp = self._install_and_read_stamp(
                base,
                counter,
                src,
                cli_src,
                "bundle",
            )
            self.assertNotEqual(
                base_stamp,
                self._install_and_read_stamp(
                    base,
                    counter,
                    src,
                    cli_src,
                    "omit",
                ),
            )

            (src / "README.md").write_text("v1\n", encoding="utf-8")
            self.assertEqual(
                base_stamp,
                self._install_and_read_stamp(base, counter, src, cli_src),
            )
            (src / "README.md").write_text("v2\n", encoding="utf-8")
            self.assertEqual(
                base_stamp,
                self._install_and_read_stamp(base, counter, src, cli_src),
            )

            for rel in REQUIRED_PLUGIN_FILES:
                if rel in ("plugin.json", SIDECAR_WEB_SECURITY_RELPATH):
                    continue
                target = src / rel
                orig = target.read_bytes()
                try:
                    target.write_bytes(orig + b"\n# mutated\n")
                    mutated = self._install_and_read_stamp(
                        base,
                        counter,
                        src,
                        cli_src,
                    )
                    self.assertNotEqual(base_stamp, mutated, msg=rel)
                finally:
                    target.write_bytes(orig)

            pj_path = src / "plugin.json"
            pj_orig = pj_path.read_text(encoding="utf-8")
            try:
                doc = json.loads(pj_orig)
                doc["description"] = "Changed description"
                pj_path.write_text(json.dumps(doc), encoding="utf-8")
                self.assertNotEqual(
                    base_stamp,
                    self._install_and_read_stamp(base, counter, src, cli_src),
                )
            finally:
                pj_path.write_text(pj_orig, encoding="utf-8")

            manifest_rels = (
                pb_stamp.UPSTREAM_MANIFEST_RELPATH,
                pb_stamp.FIRST_PARTY_SHARED_MANIFEST_RELPATH,
            )
            for m_rel in manifest_rels:
                mp = src / m_rel
                orig = mp.read_bytes()
                try:
                    mp.write_bytes(orig + b" ")
                    mutated = self._install_and_read_stamp(
                        base,
                        counter,
                        src,
                        cli_src,
                    )
                    self.assertNotEqual(base_stamp, mutated, msg=m_rel)
                finally:
                    mp.write_bytes(orig)

    def test_stamp_sensitivity_watched_cli_src_files(self) -> None:
        self.assertEqual(
            len(pb.WATCHED_CLI_UI_ASSET_GLOBS),
            3,
        )
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = build_standard_reconciliation_fixture(
                base / "src_plugin",
                include_unlisted=False,
            )
            cli_src = build_minimal_cli_src(base / "cli_src")
            counter = itertools.count(1)
            base_stamp = self._install_and_read_stamp(
                base,
                counter,
                src,
                cli_src,
            )

            watched = (
                "core/web/security.py",
                "templates/gerrit_ui_polygerrit.html",
                "ui/gerrit/styles/main.css",
                "ui/gerrit/scripts/app.js",
                "ui/gerrit/partials/header.html",
            )
            for w_rel in watched:
                wp = cli_src / w_rel
                orig = wp.read_bytes()
                try:
                    wp.write_bytes(orig + b"\n/* changed */\n")
                    mutated = self._install_and_read_stamp(
                        base,
                        counter,
                        src,
                        cli_src,
                    )
                    self.assertNotEqual(base_stamp, mutated, msg=w_rel)
                finally:
                    wp.write_bytes(orig)

    def test_stamp_sensitivity_catalog_and_virtual_fs_injection(self) -> None:
        v_src = Path("/virtual/plugin")
        v_cli = Path("/virtual/cli_src")
        v_files: dict[Path, bytes] = {
            v_cli / "core" / "web" / "security.py": b"sec-v1",
            v_cli / "ui" / "gerrit" / "styles" / "a.css": b"css-v1",
            v_cli / "ui" / "gerrit" / "styles" / "ignore.txt": b"skip",
            v_src / "hooks.json": b"hooks-v1",
        }
        v_dirs: dict[Path, list[str]] = {
            v_cli / "ui" / "gerrit" / "styles": ["a.css", "ignore.txt"],
        }

        def _v_read_bytes(p: Path) -> bytes:
            if p not in v_files:
                raise FileNotFoundError(str(p))
            return v_files[p]

        def _v_listdir(p: Path) -> list[str]:
            if p not in v_dirs:
                raise FileNotFoundError(str(p))
            return list(v_dirs[p])

        v_fs = replace(
            pb.DEFAULT_FS,
            read_bytes=_v_read_bytes,
            listdir=_v_listdir,
        )
        filtered_pj = {"name": "aemu-harness", "version": "0.1.1"}
        base_spec = _default_spec()
        changed_spec = _default_spec([
            *REUSABLE_LIBS_CATALOG,
            {
                "name": "__stamp_sensitivity_probe__"
            },
        ])

        s1 = pb.compute_expected_plugin_stamp(
            v_src,
            v_cli,
            "bundle",
            filtered_pj,
            (None, None),
            pb.WATCHED_CLI_SRC_RELPATHS,
            base_spec,
            fs=v_fs,
        )
        s_catalog = pb.compute_expected_plugin_stamp(
            v_src,
            v_cli,
            "bundle",
            filtered_pj,
            (None, None),
            pb.WATCHED_CLI_SRC_RELPATHS,
            changed_spec,
            fs=v_fs,
        )
        self.assertNotEqual(s1, s_catalog)

        v_files[v_cli / "ui" / "gerrit" / "styles" / "a.css"] = b"css-v2"
        s2 = pb.compute_expected_plugin_stamp(
            v_src,
            v_cli,
            "bundle",
            filtered_pj,
            (None, None),
            pb.WATCHED_CLI_SRC_RELPATHS,
            base_spec,
            fs=v_fs,
        )
        self.assertNotEqual(s1, s2)

        # Non-matching extension under ui/gerrit/styles does NOT affect stamp.
        v_files[v_cli / "ui" / "gerrit" / "styles" / "ignore.txt"] = b"skip-2"
        s3 = pb.compute_expected_plugin_stamp(
            v_src,
            v_cli,
            "bundle",
            filtered_pj,
            (None, None),
            pb.WATCHED_CLI_SRC_RELPATHS,
            base_spec,
            fs=v_fs,
        )
        self.assertEqual(s2, s3)

    def test_stamp_layout_invariance_and_nested_verbatim_copy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            release_dir = build_release_layout(REPO_TOOL_ROOT, base / "release")
            release_plugin = release_dir / "lib" / "harness" / "plugin"
            release_src = release_dir / "lib"

            d1 = base / "d1" / "plugins" / "aemu-harness"
            d2 = base / "d2" / "plugins" / "aemu-harness"
            self.assertTrue(
                install_harness_plugin(
                    target_dir=d1,
                    source_plugin_dir=REAL_PLUGIN_DIR,
                    cli_command="emu-dev-cli",
                    cli_src_dir=REPO_TOOL_ROOT / "src",
                    pstack_skills="bundle",
                )["installed"])
            self.assertTrue(
                install_harness_plugin(
                    target_dir=d2,
                    source_plugin_dir=release_plugin,
                    cli_command="emu-dev-cli",
                    cli_src_dir=release_src,
                    pstack_skills="bundle",
                )["installed"])
            v1 = json.loads(
                (d1 / "plugin.json").read_text(encoding="utf-8"))["version"]
            v2 = json.loads(
                (d2 / "plugin.json").read_text(encoding="utf-8"))["version"]
            self.assertEqual(v1, v2)

            nested_files = {
                "nested/plugin.json":
                    '{"name":"nested","version":"9.9.9","icon":"keep"}\n',
                "nested/hooks.json":
                    '{"raw":"__EMU_DEV_CLI_BIN__"}\n',
                "nested/mcp_config.json":
                    '{"raw":"mcp"}\n',
                "nested/libs_catalog.json":
                    '{"raw":"catalog"}\n',
            }
            src_nested = build_plugin_source_tree(
                base / "src_nested",
                extra_files=nested_files,
            )
            dest_nested = base / "nested_out" / "plugins" / "aemu-harness"
            rep_n = install_harness_plugin(
                target_dir=dest_nested,
                source_plugin_dir=src_nested,
                cli_command="emu-dev-cli",
            )
            self.assertTrue(rep_n["installed"])
            for rel, body in nested_files.items():
                self.assertEqual(
                    (dest_nested / rel).read_text(encoding="utf-8"),
                    body,
                    msg=rel,
                )

    def test_status_parity_and_exact_source_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = build_standard_reconciliation_fixture(
                base / "src_plugin",
                include_unlisted=False,
            )
            cli_src = build_minimal_cli_src(base / "release_lib")
            dest = base / "plugins" / "aemu-harness"

            rep = install_harness_plugin(
                target_dir=dest,
                source_plugin_dir=src,
                cli_command="emu-dev-cli",
                cli_src_dir=cli_src,
            )
            self.assertTrue(rep["installed"])

            st = get_harness_plugin_status(
                target_dir=dest,
                source_plugin_dir=src,
                cli_src_dir=cli_src,
            )
            self.assertTrue(st["installed"])
            self.assertEqual(st["refresh_due"], pb.REFRESH_NOT_DUE)
            self.assertEqual(st["installed_version"], st["expected_version"])
            self.assertEqual(st["stamped_mode"], "bundle")
            self.assertEqual(st["probed_mode"], "bundle")

            empty_src = base / "empty_src"
            empty_src.mkdir()
            for bad_src in (empty_src, base / "nonexistent_src", ""):
                st_u = get_harness_plugin_status(
                    target_dir=dest,
                    source_plugin_dir=bad_src,
                    cli_src_dir=cli_src,
                )
                self.assertEqual(st_u["refresh_due"], pb.REFRESH_UNKNOWN)
                self.assertEqual(
                    st_u["refresh_reason"],
                    "source_plugin_dir_not_found",
                )

            bad_src_pj = build_plugin_source_tree(
                base / "bad_src_pj",
                plugin_json="{bad",
            )
            st_pj = get_harness_plugin_status(
                target_dir=dest,
                source_plugin_dir=bad_src_pj,
            )
            self.assertEqual(
                st_pj["refresh_reason"],
                "source_plugin_json_invalid",
            )
            bad_src_ver = build_plugin_source_tree(
                base / "bad_src_ver",
                plugin_json={"version": "bad ver!"},
            )
            st_ver = get_harness_plugin_status(
                target_dir=dest,
                source_plugin_dir=bad_src_ver,
            )
            self.assertEqual(
                st_ver["refresh_reason"],
                "source_plugin_json_invalid",
            )
            bad_src_m = build_plugin_source_tree(
                base / "bad_src_m",
                upstream_manifest="{bad",
            )
            st_m = get_harness_plugin_status(
                target_dir=dest,
                source_plugin_dir=bad_src_m,
            )
            self.assertEqual(
                st_m["refresh_reason"],
                "source_manifest_invalid",
            )

    def test_status_disk_stamp_mismatch_and_required_lstat_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = build_standard_reconciliation_fixture(
                base / "src_plugin",
                include_unlisted=False,
            )
            cli_src = build_minimal_cli_src(base / "release_lib")
            dest = base / "plugins" / "aemu-harness"
            self.assertTrue(
                install_harness_plugin(
                    target_dir=dest,
                    source_plugin_dir=src,
                    cli_command="emu-dev-cli",
                    cli_src_dir=cli_src,
                )["installed"])

            hooks_err_fs = replace(
                pb.DEFAULT_FS,
                lstat=make_raising(
                    PermissionError("hooks denied"),
                    when=lambda p: Path(p) == dest / "hooks.json",
                    fallback=os.lstat,
                ),
            )
            st_lstat = get_harness_plugin_status(
                target_dir=dest,
                source_plugin_dir=src,
                cli_src_dir=cli_src,
                fs=hooks_err_fs,
            )
            self.assertFalse(st_lstat["installed"])
            self.assertEqual(st_lstat["refresh_due"], pb.REFRESH_DUE)
            self.assertTrue(
                any(p["code"] == "lstat_failed" and "hooks.json" in p["path"]
                    for p in st_lstat["problems"]),
                msg=str(st_lstat["problems"]),
            )

            (dest.parent / "pstack").mkdir()
            (dest.parent / "pstack" / "plugin.json").write_text(
                "{}\n",
                encoding="utf-8",
            )
            st_mode = get_harness_plugin_status(
                target_dir=dest,
                source_plugin_dir=src,
                cli_src_dir=cli_src,
            )
            self.assertEqual(st_mode["refresh_due"], pb.REFRESH_DUE)
            self.assertEqual(st_mode["refresh_reason"], "mode_mismatch")
            (dest.parent / "pstack" / "plugin.json").unlink()
            (dest.parent / "pstack").rmdir()

            pb.DEFAULT_FS.rmtree(dest / "skills" / "alpha")
            st_miss = get_harness_plugin_status(
                target_dir=dest,
                source_plugin_dir=src,
                cli_src_dir=cli_src,
            )
            self.assertEqual(st_miss["refresh_due"], pb.REFRESH_DUE)
            self.assertEqual(
                st_miss["refresh_reason"],
                "missing_active_skill:alpha",
            )

            pj = json.loads((dest / "plugin.json").read_text(encoding="utf-8"))
            pj["version"] = 999
            (dest / "plugin.json").write_text(json.dumps(pj), encoding="utf-8")
            st_non_str = get_harness_plugin_status(
                target_dir=dest,
                source_plugin_dir=src,
                cli_src_dir=cli_src,
            )
            self.assertIsNone(st_non_str["installed_version"])
            self.assertEqual(st_non_str["stamp_kind"], "malformed")
            self.assertEqual(st_non_str["refresh_due"], pb.REFRESH_DUE)

            (dest / "plugin.json").write_text("{corrupt", encoding="utf-8")
            st_corrupt = get_harness_plugin_status(
                target_dir=dest,
                source_plugin_dir=src,
                cli_src_dir=cli_src,
            )
            self.assertEqual(st_corrupt["refresh_due"], pb.REFRESH_DUE)
            self.assertTrue(
                any(p["code"] == "invalid_json"
                    for p in st_corrupt["problems"]))

    def test_status_exception_after_bundle_load_preserves_problems(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = build_standard_reconciliation_fixture(
                base / "src_plugin",
                include_unlisted=False,
            )
            cli_src = build_minimal_cli_src(base / "cli_src")
            dest = base / "plugins" / "aemu-harness"
            self.assertTrue(
                install_harness_plugin(
                    target_dir=dest,
                    source_plugin_dir=src,
                    cli_command="emu-dev-cli",
                    cli_src_dir=cli_src,
                )["installed"])

            sibling = dest.parent / "pstack"
            late_fault_fs = replace(
                pb.DEFAULT_FS,
                lstat=lambda p: (FakeStatResult(
                    st_mode=stat.S_IFDIR | 0o755,
                    st_file_attributes=0x0400,
                ) if Path(p) == sibling else os.lstat(p)),
                readlink=make_raising(OSError("readlink denied")),
                read_bytes=make_raising(
                    PermissionError("late stamp read failure"),
                    when=lambda p: Path(p) == src / "hooks.json",
                    fallback=pb.DEFAULT_FS.read_bytes,
                ),
            )
            with capture_warnings_and_stdout() as (records, stdout_buf):
                st = get_harness_plugin_status(
                    target_dir=dest,
                    source_plugin_dir=src,
                    cli_src_dir=cli_src,
                    fs=late_fault_fs,
                )
            self.assertEqual(stdout_buf.getvalue(), "")
            self.assertEqual(st["refresh_due"], pb.REFRESH_UNKNOWN)
            self.assertEqual(st["refresh_reason"], "status_exception")
            codes = [p["code"] for p in st["problems"]]
            self.assertIn("probe_readlink_failed", codes)
            self.assertIn("status_exception", codes)
            self.assertTrue(
                any(p["code"] == "status_exception" and
                    "late stamp read failure" in p["detail"]
                    for p in st["problems"]))
            logged_messages = [r.getMessage() for r in records]
            self.assertTrue(
                any("probe_readlink_failed" in m for m in logged_messages),
                msg=f"Pre-exception problem not logged: {logged_messages}",
            )
            self.assertTrue(
                any("late stamp read failure" in m for m in logged_messages),
                msg=f"Status exception not logged: {logged_messages}",
            )


if __name__ == "__main__":
    unittest.main()
