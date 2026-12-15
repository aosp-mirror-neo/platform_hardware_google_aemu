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
"""Characterization and install-matrix tests for plugin_bundle."""

from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import platform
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
import install.plugin_bundle_copy as pb_copy
import install.plugin_bundle_core as pb_core
import install.plugin_bundle_fs as pb_fs
import install.plugin_bundle_ops as pb_ops
from install.user_home_fs import (
    PosixDirFdUserFs,
    TargetUserIdentity,
    build_plugin_bundle_fs_adapter,
)
from lib.goldfish_libs_catalog import REUSABLE_LIBS_CATALOG
from testlib.plugin_bundle_fixtures import (
    FakeStatResult,
    build_legacy_stamped_destination,
    build_minimal_cli_src,
    build_plugin_source_tree,
    build_standard_reconciliation_fixture,
    build_write_guarded_fs,
    can_create_symlinks,
    diff_snapshots,
    make_raising,
    snapshot_tree,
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


class CharacterizationUnchangedBehaviorsTest(unittest.TestCase):
    """Characterization tests pinning pre-P1 rendering, chmod, config.json."""

    def test_install_renders_hooks_mcp_sidecars_catalog_security_config(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = build_plugin_source_tree(base / "src_plugin")
            cli_src = build_minimal_cli_src(base / "cli_src")
            dest = base / "cfg" / "plugins" / "aemu-harness"
            cli_cmd = "/opt/bin/emu-dev-cli"

            report = install_harness_plugin(
                target_dir=dest,
                source_plugin_dir=src,
                cli_command=cli_cmd,
                cli_src_dir=cli_src,
            )
            self.assertTrue(report["installed"], msg=str(report))
            self.assertEqual(report["plugin_dir"], str(dest))
            self.assertEqual(report["cli_command"], cli_cmd)

            hooks = json.loads(
                (dest / "hooks.json").read_text(encoding="utf-8"))
            pre_tool = hooks["aemu-harness"]["PreToolUse"][0]
            cmd_str = pre_tool["hooks"][0]["command"]
            self.assertEqual(
                cmd_str,
                "/opt/bin/emu-dev-cli harness hook --event pre-tool",
            )

            mcp = json.loads(
                (dest / "mcp_config.json").read_text(encoding="utf-8"))
            self.assertEqual(
                mcp["mcpServers"]["aemu-harness-mcp"],
                {
                    "command": "/opt/bin/emu-dev-cli",
                    "args": ["harness", "mcp-server"],
                },
            )

            server_py = dest / "sidecars" / "aemu_harness_ui" / "server.py"
            server_text = server_py.read_text(encoding="utf-8")
            self.assertIn(str(cli_src.resolve()), server_text)
            self.assertNotIn("__EMU_DEV_CLI_SRC_DIR__", server_text)
            if platform.system().lower() != "windows":
                mode_bits = stat.S_IMODE(os.stat(server_py).st_mode) & 0o111
                self.assertEqual(mode_bits, 0o111)

            cat_path = (dest / "sidecars" / "aemu_harness_ui" /
                        "libs_catalog.json")
            catalog = json.loads(cat_path.read_text(encoding="utf-8"))
            self.assertEqual(catalog, REUSABLE_LIBS_CATALOG)
            self.assertTrue((dest / SIDECAR_WEB_SECURITY_RELPATH).is_file())

            cfg = json.loads(
                (base / "cfg" / "config.json").read_text(encoding="utf-8"))
            self.assertTrue(cfg["plugins"]["aemu-harness"]["enabled"])
            self.assertTrue(
                cfg["sidecars"]["aemu-harness/aemu_harness_ui"]["enabled"])
            self.assertTrue(
                cfg["sidecars"]["aemu-harness/aemu_gerrit_ui"]["enabled"])

            status = get_harness_plugin_status(
                target_dir=dest,
                source_plugin_dir=src,
                cli_src_dir=cli_src,
            )
            self.assertTrue(status["installed"])
            self.assertEqual(status["missing_files"], [])
            self.assertEqual(status["refresh_due"], pb.REFRESH_NOT_DUE)

    def test_non_ascii_utf8_paths_and_content_roundtrip(self) -> None:
        token = "José_中文_🚀"
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = build_standard_reconciliation_fixture(
                base / f"src_{token}",
                include_unlisted=False,
            )
            manifest = json.loads(
                (src / "plugin.json").read_text(encoding="utf-8"))
            manifest["description"] = f"Harness {token}"
            (src / "plugin.json").write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            (src / "skills" / "alpha" / "SKILL.md").write_text(
                f"---\nname: alpha\ndescription: Skill {token}\n---\n{token}\n",
                encoding="utf-8",
            )
            cli_src = build_minimal_cli_src(base / f"cli_src_{token}")
            dest = base / f"cfg_{token}" / "plugins" / "aemu-harness"
            cli_cmd = f"/opt/{token}/emu-dev-cli"

            report = install_harness_plugin(
                target_dir=dest,
                source_plugin_dir=src,
                cli_command=cli_cmd,
                cli_src_dir=cli_src,
            )
            self.assertTrue(report["installed"], msg=str(report))
            installed_manifest = json.loads(
                (dest / "plugin.json").read_text(encoding="utf-8"))
            self.assertEqual(
                installed_manifest["description"],
                f"Harness {token}",
            )
            hooks_text = (dest / "hooks.json").read_text(encoding="utf-8")
            self.assertIn(cli_cmd, hooks_text)
            mcp = json.loads(
                (dest / "mcp_config.json").read_text(encoding="utf-8"))
            self.assertEqual(
                mcp["mcpServers"]["aemu-harness-mcp"]["command"],
                cli_cmd,
            )
            server_text = (dest / "sidecars" / "aemu_harness_ui" /
                           "server.py").read_text(encoding="utf-8")
            self.assertIn(str(cli_src.resolve()), server_text)
            skill_text = (dest / "skills" / "alpha" / "SKILL.md").read_text(
                encoding="utf-8")
            self.assertIn(token, skill_text)

            status = get_harness_plugin_status(
                target_dir=dest,
                source_plugin_dir=src,
                cli_src_dir=cli_src,
            )
            self.assertTrue(status["installed"])
            self.assertEqual(status["refresh_due"], pb.REFRESH_NOT_DUE)

    def test_crlf_source_files_render_lf_and_chmod_oserror_tolerated(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = build_plugin_source_tree(base / "src_plugin")
            cli_src = build_minimal_cli_src(base / "cli_src")
            (src / "hooks.json").write_bytes(
                b'{\r\n  "cmd": "__EMU_DEV_CLI_BIN__ harness hook"\r\n}\r\n')
            (src / "sidecars" / "aemu_harness_ui" / "server.py").write_bytes(
                b'#!/usr/bin/env python3\r\n'
                b'SRC = "__EMU_DEV_CLI_SRC_DIR__"\r\n')
            dest = base / "plugins" / "aemu-harness"
            chmod_err_fs = replace(
                pb.DEFAULT_FS,
                chmod=make_raising(OSError("chmod unsupported")),
            )
            rep = install_harness_plugin(
                target_dir=dest,
                source_plugin_dir=src,
                cli_command="/opt/bin/emu-dev-cli",
                cli_src_dir=cli_src,
                fs=chmod_err_fs,
            )
            self.assertTrue(rep["installed"], msg=str(rep))
            hooks_bytes = (dest / "hooks.json").read_bytes()
            server_bytes = (dest / "sidecars" / "aemu_harness_ui" /
                            "server.py").read_bytes()
            self.assertNotIn(b"\r", hooks_bytes)
            self.assertNotIn(b"\r", server_bytes)
            self.assertIn(b"/opt/bin/emu-dev-cli harness hook", hooks_bytes)
            self.assertIn(str(cli_src.resolve()).encode("utf-8"), server_bytes)

    def test_windows_backslash_cli_fallback_security_and_blank_mcp_cli(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = build_plugin_source_tree(base / "src_plugin")
            empty_cli = base / "empty_cli"
            empty_cli.mkdir()
            dest_win = base / "win" / "plugins" / "aemu-harness"

            rep_win = install_harness_plugin(
                target_dir=dest_win,
                source_plugin_dir=src,
                cli_command=r"C:\tools\emu-dev-cli.exe",
                cli_src_dir=empty_cli,
            )
            self.assertTrue(rep_win["installed"], msg=str(rep_win))
            mcp_win = json.loads(
                (dest_win / "mcp_config.json").read_text(encoding="utf-8"))
            self.assertEqual(
                mcp_win["mcpServers"]["aemu-harness-mcp"]["command"],
                r"C:\tools\emu-dev-cli.exe",
            )
            self.assertTrue((dest_win / SIDECAR_WEB_SECURITY_RELPATH).is_file())

            mcp_out = base / "blank_mcp.json"
            pb_copy.render_plugin_file(
                src / "mcp_config.json",
                mcp_out,
                "mcp_config.json",
                resolved_cli="   ",
                cli_root=empty_cli,
                spec=_default_spec(),
                fs=pb.DEFAULT_FS,
            )
            mcp_blank = json.loads(mcp_out.read_text(encoding="utf-8"))
            self.assertEqual(
                mcp_blank["mcpServers"]["aemu-harness-mcp"]["command"],
                "emu-dev-cli",
            )

    def test_non_object_and_deep_config_json_do_not_fail_install(self) -> None:
        deep_json = '{"a":' * 20000 + "1" + "}" * 20000
        payloads = (
            ("array", "[]\n"),
            ("null", "null\n"),
            ("string", '"hi"\n'),
            ("deep", deep_json),
        )
        for label, payload in payloads:
            with self.subTest(config_json=label):
                with tempfile.TemporaryDirectory() as tmp:
                    base = Path(tmp)
                    src = build_plugin_source_tree(base / "src_plugin")
                    cli_src = build_minimal_cli_src(base / "cli_src")
                    cfg_root = base / "cfg"
                    cfg_root.mkdir()
                    cfg_path = cfg_root / "config.json"
                    cfg_path.write_text(payload, encoding="utf-8")
                    dest = cfg_root / "plugins" / "aemu-harness"

                    rep = install_harness_plugin(
                        target_dir=dest,
                        source_plugin_dir=src,
                        cli_command="emu-dev-cli",
                        cli_src_dir=cli_src,
                    )
                    self.assertTrue(rep["installed"], msg=str(rep))
                    self.assertEqual(
                        cfg_path.read_text(encoding="utf-8"),
                        payload,
                    )


class InstallMatrixAndTransitionsTest(unittest.TestCase):
    """Suites 7, 8, 11, 13: Matrix, transitions, retired skills, real tree."""

    def test_write_guard_blocks_unapproved_config_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = build_standard_reconciliation_fixture(base / "src_plugin")
            cli_src = build_minimal_cli_src(base / "cli_src")
            dest = base / "b" / "plugins" / "aemu-harness"
            cfg = dest.parents[1] / "config.json"

            rep = install_harness_plugin(
                target_dir=dest,
                source_plugin_dir=src,
                cli_command="emu-dev-cli",
                cli_src_dir=cli_src,
                pstack_skills="bundle",
                fs=build_write_guarded_fs([dest], pb.DEFAULT_FS),
            )
            self.assertFalse(rep["installed"])
            self.assertIn("Write guard blocked write_text", rep["error"])
            self.assertFalse(cfg.exists())

    def test_install_bundle_mode_copies_allowed_and_filters_strays(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = build_standard_reconciliation_fixture(base / "src_plugin")
            (src / "skills" / "stray_direct_file.txt").write_text(
                "skip me\n",
                encoding="utf-8",
            )
            cli_src = build_minimal_cli_src(base / "cli_src")
            dest = base / "b" / "plugins" / "aemu-harness"
            cfg = dest.parents[1] / "config.json"

            rep = install_harness_plugin(
                target_dir=dest,
                source_plugin_dir=src,
                cli_command="emu-dev-cli",
                cli_src_dir=cli_src,
                pstack_skills="bundle",
                fs=build_write_guarded_fs(
                    [dest],
                    pb.DEFAULT_FS,
                    allowed_files=[cfg],
                ),
            )
            self.assertTrue(rep["installed"], msg=str(rep))
            self.assertEqual(rep["pstack_skills"]["effective_mode"], "bundle")
            self.assertTrue((dest / "skills" / "alpha" / "SKILL.md").is_file())
            self.assertTrue((dest / "skills" / "beta" / "SKILL.md").is_file())
            self.assertTrue((dest / "skills" / "native" / "SKILL.md").is_file())
            self.assertTrue(
                (dest / "skills" / "native" / "alpha" / "nested.md").is_file())
            self.assertFalse((dest / "skills" / "unlisted").exists())
            self.assertFalse(
                (dest / "skills" / "stray_direct_file.txt").exists())
            self.assertTrue((dest / "alpha" / "decoy.md").is_file())
            self.assertTrue((dest / "agents" / "alpha.md").is_file())
            self.assertTrue(
                (dest / "third_party" / "pstack" / "UPSTREAM.json").is_file())
            self.assertTrue(
                (dest / "third_party" / "pstack" / "LICENSE").is_file())
            self.assertTrue((dest / "skills" /
                             "first_party_shared_manifest.json").is_file())
            self.assertTrue(
                any(p["code"] == "unlisted_source_skill_dir"
                    for p in rep["pstack_skills"]["problems"]))

            st = get_harness_plugin_status(
                target_dir=dest,
                source_plugin_dir=src,
                cli_src_dir=cli_src,
            )
            self.assertEqual(st["refresh_due"], pb.REFRESH_NOT_DUE)
            self.assertEqual(st["stamped_mode"], "bundle")

    def test_install_omit_mode_excludes_colliding_and_empty_skills_dir(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = build_standard_reconciliation_fixture(base / "src_plugin")
            (src / "skills" / "stray_direct_file.txt").write_text(
                "skip me\n",
                encoding="utf-8",
            )
            cli_src = build_minimal_cli_src(base / "cli_src")
            dest = base / "o" / "plugins" / "aemu-harness"
            cfg = dest.parents[1] / "config.json"
            (dest.parent / "pstack").mkdir(parents=True)
            (dest.parent / "pstack" / "plugin.json").write_text(
                '{"name":"pstack"}\n',
                encoding="utf-8",
            )

            rep = install_harness_plugin(
                target_dir=dest,
                source_plugin_dir=src,
                cli_command="emu-dev-cli",
                cli_src_dir=cli_src,
                pstack_skills="omit",
                fs=build_write_guarded_fs(
                    [dest],
                    pb.DEFAULT_FS,
                    allowed_files=[cfg],
                ),
            )
            self.assertTrue(rep["installed"], msg=str(rep))
            self.assertEqual(rep["pstack_skills"]["effective_mode"], "omit")
            self.assertFalse((dest / "skills" / "alpha").exists())
            self.assertFalse((dest / "skills" / "beta").exists())
            self.assertFalse((dest / "skills" / "unlisted").exists())
            self.assertFalse(
                (dest / "skills" / "stray_direct_file.txt").exists())
            self.assertTrue((dest / "skills" / "native" / "SKILL.md").is_file())
            self.assertTrue(
                (dest / "skills" / "native" / "alpha" / "nested.md").is_file())
            st = get_harness_plugin_status(
                target_dir=dest,
                source_plugin_dir=src,
                cli_src_dir=cli_src,
            )
            self.assertTrue(st["installed"])
            self.assertEqual(st["refresh_due"], pb.REFRESH_NOT_DUE)
            self.assertEqual(st["stamped_mode"], "omit")

            src_no_fp = build_plugin_source_tree(
                base / "src_no_fp",
                upstream_manifest={"skills": [{
                    "bundled_snake_dir": "alpha"
                }]},
                skill_files={"alpha": {
                    "SKILL.md": "# alpha\n"
                }},
            )
            dest_no_skills = base / "n" / "plugins" / "aemu-harness"
            rep_ns = install_harness_plugin(
                target_dir=dest_no_skills,
                source_plugin_dir=src_no_fp,
                cli_command="emu-dev-cli",
                cli_src_dir=cli_src,
                pstack_skills="omit",
            )
            self.assertTrue(rep_ns["installed"])
            self.assertFalse((dest_no_skills / "skills").exists())

    def test_empty_declared_active_source_skill_dir_reaches_fixed_point(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = build_plugin_source_tree(
                base / "src_empty_skill",
                upstream_manifest={"skills": [{
                    "bundled_snake_dir": "alpha"
                }]},
            )
            (src / "skills" / "alpha").mkdir(parents=True)
            cli_src = build_minimal_cli_src(base / "cli_src")
            dest = base / "plugins" / "aemu-harness"

            rep = install_harness_plugin(
                target_dir=dest,
                source_plugin_dir=src,
                cli_command="emu-dev-cli",
                cli_src_dir=cli_src,
                pstack_skills="bundle",
            )
            self.assertTrue(rep["installed"], msg=str(rep))
            self.assertEqual(rep["pstack_skills"]["problems"], [])
            self.assertTrue((dest / "skills" / "alpha").is_dir())

            st = get_harness_plugin_status(
                target_dir=dest,
                source_plugin_dir=src,
                cli_src_dir=cli_src,
            )
            self.assertTrue(st["installed"])
            self.assertEqual(st["refresh_due"], pb.REFRESH_NOT_DUE)
            self.assertEqual(st["refresh_reason"], "up_to_date")

    def test_transitions_idempotence_and_unknown_preservation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = build_standard_reconciliation_fixture(
                base / "src_plugin",
                include_unlisted=False,
            )
            cli_src = build_minimal_cli_src(base / "cli_src")
            dest = base / "plugins" / "aemu-harness"
            guarded = build_write_guarded_fs(
                [dest],
                pb.DEFAULT_FS,
                allowed_files=[dest.parents[1] / "config.json"],
            )

            r1 = install_harness_plugin(
                target_dir=dest,
                source_plugin_dir=src,
                cli_command="emu-dev-cli",
                cli_src_dir=cli_src,
                pstack_skills="bundle",
                fs=guarded,
            )
            self.assertTrue(r1["installed"])
            r1b = install_harness_plugin(
                target_dir=dest,
                source_plugin_dir=src,
                cli_command="emu-dev-cli",
                cli_src_dir=cli_src,
                pstack_skills="bundle",
                fs=guarded,
            )
            self.assertTrue(r1b["installed"])
            self.assertEqual(r1b["pstack_skills"]["pruned"], [])

            custom_dir = dest / "skills" / "my_custom"
            custom_dir.mkdir(parents=True)
            (custom_dir / "SKILL.md").write_bytes(b"custom content\n")
            stray_file = dest / "skills" / "stray_notes.txt"
            stray_file.write_bytes(b"keep me\n")
            custom_snap = snapshot_tree(custom_dir)

            r2 = install_harness_plugin(
                target_dir=dest,
                source_plugin_dir=src,
                cli_command="emu-dev-cli",
                cli_src_dir=cli_src,
                pstack_skills="omit",
                fs=guarded,
            )
            self.assertTrue(r2["installed"])
            self.assertEqual(
                sorted(Path(p).name for p in r2["pstack_skills"]["pruned"]),
                ["alpha", "beta"],
            )
            self.assertFalse((dest / "skills" / "alpha").exists())
            self.assertFalse((dest / "skills" / "beta").exists())
            self.assertEqual(
                diff_snapshots(custom_snap, snapshot_tree(custom_dir)),
                [],
            )
            self.assertEqual(stray_file.read_bytes(), b"keep me\n")

            r2b = install_harness_plugin(
                target_dir=dest,
                source_plugin_dir=src,
                cli_command="emu-dev-cli",
                cli_src_dir=cli_src,
                pstack_skills="omit",
                fs=guarded,
            )
            self.assertTrue(r2b["installed"])
            self.assertEqual(r2b["pstack_skills"]["pruned"], [])

            r3 = install_harness_plugin(
                target_dir=dest,
                source_plugin_dir=src,
                cli_command="emu-dev-cli",
                cli_src_dir=cli_src,
                pstack_skills="bundle",
                fs=guarded,
            )
            self.assertTrue(r3["installed"])
            self.assertTrue((dest / "skills" / "alpha" / "SKILL.md").is_file())
            self.assertTrue((dest / "skills" / "beta" / "SKILL.md").is_file())
            self.assertEqual(
                diff_snapshots(custom_snap, snapshot_tree(custom_dir)),
                [],
            )
            self.assertEqual(stray_file.read_bytes(), b"keep me\n")

    def test_legacy_stamped_destination_upgrades_next_to_pstack(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = build_standard_reconciliation_fixture(
                base / "src_plugin",
                include_unlisted=False,
            )
            cli_src = build_minimal_cli_src(base / "cli_src")
            legacy_dest = base / "legacy" / "plugins" / "aemu-harness"
            build_legacy_stamped_destination(legacy_dest)
            if can_create_symlinks():
                os.symlink(
                    base / "cold_srcfs_pstack",
                    legacy_dest.parent / "pstack",
                )
            else:
                (legacy_dest.parent / "pstack").mkdir(parents=True)
                (legacy_dest.parent / "pstack" / "plugin.json").write_text(
                    "{}\n",
                    encoding="utf-8",
                )

            st_before = get_harness_plugin_status(
                target_dir=legacy_dest,
                source_plugin_dir=src,
                cli_src_dir=cli_src,
            )
            self.assertEqual(st_before["stamp_kind"], "legacy")
            self.assertEqual(st_before["refresh_due"], pb.REFRESH_DUE)

            rep_up = install_harness_plugin(
                target_dir=legacy_dest,
                source_plugin_dir=src,
                cli_command="emu-dev-cli",
                cli_src_dir=cli_src,
            )
            self.assertTrue(rep_up["installed"])
            self.assertEqual(rep_up["pstack_skills"]["effective_mode"], "omit")
            self.assertFalse((legacy_dest / "skills" / "alpha").exists())
            pj = json.loads(
                (legacy_dest / "plugin.json").read_text(encoding="utf-8"))
            self.assertNotIn("icon", pj)
            self.assertNotIn("keywords", pj)
            self.assertIn("+omit.", pj["version"])
            st_after = get_harness_plugin_status(
                target_dir=legacy_dest,
                source_plugin_dir=src,
                cli_src_dir=cli_src,
            )
            self.assertEqual(st_after["refresh_due"], pb.REFRESH_NOT_DUE)

    def test_retired_names_pruned_and_undeletable_retired_status_due(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = build_standard_reconciliation_fixture(
                base / "src_plugin",
                retired_upstream=("old_up",),
                retired_first_party=("old_fp",),
                include_unlisted=False,
            )
            cli_src = build_minimal_cli_src(base / "cli_src")

            for mode in ("bundle", "omit"):
                with self.subTest(mode=mode):
                    dest = base / mode / "plugins" / "aemu-harness"
                    if mode == "omit":
                        (dest.parent / "pstack").mkdir(parents=True)
                        (dest.parent / "pstack" / "plugin.json").write_text(
                            "{}\n",
                            encoding="utf-8",
                        )
                    for rname in ("old_up", "old_fp"):
                        (dest / "skills" / rname).mkdir(
                            parents=True,
                            exist_ok=True,
                        )
                        (dest / "skills" / rname / "SKILL.md").write_text(
                            "stale\n",
                            encoding="utf-8",
                        )

                    rep = install_harness_plugin(
                        target_dir=dest,
                        source_plugin_dir=src,
                        cli_command="emu-dev-cli",
                        cli_src_dir=cli_src,
                        pstack_skills=mode,
                    )
                    self.assertTrue(rep["installed"])
                    self.assertFalse((dest / "skills" / "old_up").exists())
                    self.assertFalse((dest / "skills" / "old_fp").exists())
                    st = get_harness_plugin_status(
                        target_dir=dest,
                        source_plugin_dir=src,
                        cli_src_dir=cli_src,
                    )
                    self.assertEqual(st["refresh_due"], pb.REFRESH_NOT_DUE)

                    (dest / "skills" / "old_up").mkdir(
                        parents=True,
                        exist_ok=True,
                    )
                    (dest / "skills" / "old_up" / "SKILL.md").write_text(
                        "stuck\n",
                        encoding="utf-8",
                    )
                    fault_fs = replace(
                        pb.DEFAULT_FS,
                        rmtree=make_raising(
                            PermissionError("locked"),
                            when=lambda p: Path(p).name == "old_up",
                            fallback=pb.DEFAULT_FS.rmtree,
                        ),
                    )
                    rep_f = install_harness_plugin(
                        target_dir=dest,
                        source_plugin_dir=src,
                        cli_command="emu-dev-cli",
                        cli_src_dir=cli_src,
                        pstack_skills=mode,
                        fs=fault_fs,
                    )
                    self.assertTrue(rep_f["installed"])
                    self.assertTrue(
                        any(p["code"] == "prune_failed" and
                            "old_up" in p["path"]
                            for p in rep_f["pstack_skills"]["problems"]))
                    st_f = get_harness_plugin_status(
                        target_dir=dest,
                        source_plugin_dir=src,
                        cli_src_dir=cli_src,
                    )
                    self.assertEqual(st_f["refresh_due"], pb.REFRESH_DUE)
                    self.assertEqual(
                        st_f["refresh_reason"],
                        "retired_skill_present:old_up",
                    )

    def test_current_real_tree_identical_across_modes_and_no_caching(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            no_man_src = build_plugin_source_tree(base / "no_manifest_src")
            dest_nb = base / "nb" / "plugins" / "aemu-harness"
            dest_no = base / "no" / "plugins" / "aemu-harness"
            self.assertTrue(
                install_harness_plugin(
                    target_dir=dest_nb,
                    source_plugin_dir=no_man_src,
                    cli_command="emu-dev-cli",
                    pstack_skills="bundle",
                )["installed"])
            self.assertTrue(
                install_harness_plugin(
                    target_dir=dest_no,
                    source_plugin_dir=no_man_src,
                    cli_command="emu-dev-cli",
                    pstack_skills="omit",
                )["installed"])
            snap_nb, snap_no = snapshot_tree(dest_nb), snapshot_tree(dest_no)
            snap_nb.pop("plugin.json")
            snap_no.pop("plugin.json")
            self.assertEqual(diff_snapshots(snap_nb, snap_no), [])

            dest_b = base / "b" / "plugins" / "aemu-harness"
            dest_o = base / "o" / "plugins" / "aemu-harness"
            rep_b = install_harness_plugin(
                target_dir=dest_b,
                source_plugin_dir=REAL_PLUGIN_DIR,
                cli_command="emu-dev-cli",
                pstack_skills="bundle",
            )
            rep_o = install_harness_plugin(
                target_dir=dest_o,
                source_plugin_dir=REAL_PLUGIN_DIR,
                cli_command="emu-dev-cli",
                pstack_skills="omit",
            )
            self.assertTrue(rep_b["installed"], msg=str(rep_b))
            self.assertTrue(rep_o["installed"], msg=str(rep_o))

            manifest = pb_fs.load_skill_bundle_manifests(
                REAL_PLUGIN_DIR).manifest
            self.assertEqual(len(manifest.colliding_skill_dirs), 32)
            snap_b = snapshot_tree(dest_b)
            snap_o = snapshot_tree(dest_o)
            snap_b.pop("plugin.json")
            snap_o.pop("plugin.json")
            only_b = sorted(set(snap_b) - set(snap_o))
            only_o = sorted(set(snap_o) - set(snap_b))
            self.assertEqual(only_o, [])
            self.assertTrue(only_b)
            for rel in only_b:
                parts = Path(rel).parts
                self.assertEqual(parts[0], "skills", msg=rel)
                self.assertIn(parts[1], manifest.colliding_skill_dirs, msg=rel)
            common_b = {k: v for k, v in snap_b.items() if k in snap_o}
            self.assertEqual(diff_snapshots(common_b, snap_o), [])

            src_fix = build_standard_reconciliation_fixture(
                base / "fix_src",
                include_unlisted=False,
            )
            dest_fix = base / "f" / "plugins" / "aemu-harness"
            rep_fix = install_harness_plugin(
                target_dir=dest_fix,
                source_plugin_dir=src_fix,
                cli_command="emu-dev-cli",
                pstack_skills="omit",
            )
            self.assertTrue(rep_fix["installed"])
            self.assertFalse((dest_fix / "skills" / "alpha").exists())
            self.assertTrue(
                (dest_fix / "skills" / "native" / "SKILL.md").is_file())

    def test_live_pstack_discovery_union_and_fault_fallbacks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = build_standard_reconciliation_fixture(base / "src")
            for extra in ("custom_live_skill", "extra_kebab_skill"):
                (src / "skills" / extra).mkdir(parents=True)
                (src / "skills" / extra / "SKILL.md").write_text(
                    f"---\nname: {extra}\n---\n", encoding="utf-8"
                )
            fp_path = src / "skills" / "first_party_shared_manifest.json"
            fp_doc = json.loads(fp_path.read_text(encoding="utf-8"))
            fp_doc["native_skill_dirs"].extend(["custom_live_skill", "extra_kebab_skill"])
            fp_path.write_text(json.dumps(fp_doc, indent=2) + "\n", encoding="utf-8")

            # 1. Symlinked pstack outside plugins root with live skills/ + skills.json.
            pstack_ext = base / "external_pstack"
            (pstack_ext / "skills" / "custom_live_skill").mkdir(parents=True)
            (pstack_ext / "skills" / "custom_live_skill" / "SKILL.md").write_text(
                "live\n", encoding="utf-8"
            )
            (pstack_ext / "skills" / "personal_only").mkdir(parents=True)
            (pstack_ext / "skills" / "personal_only" / "SKILL.md").write_text(
                "personal\n", encoding="utf-8"
            )
            (pstack_ext / "skills.json").write_text(
                json.dumps({"entries": [{"path": "x", "include_only": ["extra-kebab-skill", "../bad"]}]}),
                encoding="utf-8",
            )
            plugins_root = base / "live" / "plugins"
            plugins_root.mkdir(parents=True)
            dest = plugins_root / "aemu-harness"
            pstack_link = plugins_root / "pstack"
            if can_create_symlinks():
                os.symlink(pstack_ext, pstack_link)
            else:
                pstack_ext.rename(pstack_link)

            rep_auto = install_harness_plugin(
                target_dir=dest,
                source_plugin_dir=src,
                cli_command="emu-dev-cli",
                pstack_skills="auto",
            )
            self.assertTrue(rep_auto["installed"], msg=str(rep_auto))
            self.assertEqual(rep_auto["pstack_skills"]["effective_mode"], "omit")
            self.assertFalse((dest / "skills" / "alpha").exists())
            self.assertFalse((dest / "skills" / "custom_live_skill").exists())
            self.assertFalse((dest / "skills" / "extra_kebab_skill").exists())
            self.assertTrue((dest / "skills" / "native" / "SKILL.md").is_file())

            # Bundle mode installs colliding source skills and does not expect personal-only skills.
            rep_bundle = install_harness_plugin(
                target_dir=dest,
                source_plugin_dir=src,
                cli_command="emu-dev-cli",
                pstack_skills="bundle",
            )
            self.assertTrue(rep_bundle["installed"], msg=str(rep_bundle))
            self.assertTrue((dest / "skills" / "custom_live_skill" / "SKILL.md").is_file())
            self.assertTrue((dest / "skills" / "extra_kebab_skill" / "SKILL.md").is_file())
            self.assertFalse((dest / "skills" / "personal_only").exists())

            # 2. Cold/empty sibling pstack -> falls back cleanly with named problem.
            empty_plugins = base / "cold" / "plugins"
            (empty_plugins / "pstack").mkdir(parents=True)
            (empty_plugins / "pstack" / "plugin.json").write_text("{}\n", encoding="utf-8")
            dest_cold = empty_plugins / "aemu-harness"
            rep_cold = install_harness_plugin(
                target_dir=dest_cold,
                source_plugin_dir=src,
                cli_command="emu-dev-cli",
                pstack_skills="auto",
            )
            self.assertTrue(rep_cold["installed"], msg=str(rep_cold))
            self.assertFalse((dest_cold / "skills" / "alpha").exists())
            self.assertTrue(
                any(p["code"] == "pstack_live_discovery_unavailable"
                    for p in rep_cold["pstack_skills"]["problems"])
            )

            # 3. Corrupt skills.json + unreadable skills/ dir -> falls back with named problems.
            bad_plugins = base / "bad" / "plugins"
            bad_pstack = bad_plugins / "pstack"
            (bad_pstack / "skills").mkdir(parents=True)
            (bad_pstack / "plugin.json").write_text("{}\n", encoding="utf-8")
            (bad_pstack / "skills.json").write_text("{not-json", encoding="utf-8")
            dest_bad = bad_plugins / "aemu-harness"
            fault_fs = replace(
                pb.DEFAULT_FS,
                listdir=lambda p: (_ for _ in ()).throw(PermissionError("denied"))
                if Path(p) == bad_pstack / "skills" else os.listdir(p),
            )
            rep_bad = install_harness_plugin(
                target_dir=dest_bad,
                source_plugin_dir=src,
                cli_command="emu-dev-cli",
                pstack_skills="auto",
                fs=fault_fs,
            )
            self.assertTrue(rep_bad["installed"], msg=str(rep_bad))
            codes = {p["code"] for p in rep_bad["pstack_skills"]["problems"]}
            self.assertIn("pstack_live_skills_unreadable", codes)
            self.assertIn("pstack_skills_json_unreadable", codes)
            self.assertFalse((dest_bad / "skills" / "alpha").exists())

    def test_live_pstack_relative_symlink_reparse_lstat_error_and_nofollow_json(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            home = base / "home"
            pstack_target = home / "my_pstack"
            (pstack_target / "skills" / "custom_rel_skill").mkdir(parents=True)
            (pstack_target / "skills.json").write_text(
                json.dumps({"entries": [{"include_only": ["extra-kebab-skill"]}]}),
                encoding="utf-8",
            )
            dest = home / ".gemini" / "config" / "plugins" / "aemu-harness"
            dest.parent.mkdir(parents=True)
            rel_probe = pb_core.SiblingProbeResult("symlink", "../../../my_pstack")
            resolved_root = pb_ops._resolve_pstack_root(dest, rel_probe)
            self.assertEqual(resolved_root, pstack_target)
            self.assertNotIn("..", resolved_root.parts)

            if can_create_symlinks():
                os.symlink("../../../my_pstack", dest.parent / "pstack")
                ident = TargetUserIdentity(
                    os.geteuid(), os.getegid(), "t", home, False, "linux"
                )
                ufs = PosixDirFdUserFs(ident, allow_sticky_tmp_parent=True)
                no_fb = replace(
                    pb.DEFAULT_FS,
                    listdir=make_raising(AssertionError("fell back to raw listdir")),
                    read_bytes=make_raising(AssertionError("fell back to raw read_bytes")),
                )
                adapter = build_plugin_bundle_fs_adapter(
                    ufs,
                    bundle_fs_cls=pb.PluginBundleFs,
                    fallback_fs=no_fb,
                    allow_outside_home_writes=False,
                )
                probe = pb_fs.probe_sibling_pstack(dest, adapter)
                discovered, probs = pb_ops.discover_live_pstack_skill_dirs(
                    dest, probe, adapter
                )
                self.assertEqual(
                    discovered,
                    frozenset({"custom_rel_skill", "extra_kebab_skill"}),
                )
                self.assertEqual(probs, ())

            # Reparse-point skill dir discovered; lstat error recorded; invalid entries type.
            rp_plugins = base / "rp" / "plugins"
            rp_pstack = rp_plugins / "pstack"
            (rp_pstack / "skills" / "reparse_skill").mkdir(parents=True)
            (rp_pstack / "skills" / "broken_skill").mkdir(parents=True)
            (rp_pstack / "plugin.json").write_text("{}\n", encoding="utf-8")
            (rp_pstack / "skills.json").write_text(
                json.dumps({"entries": "not-a-list"}), encoding="utf-8"
            )
            rp_dest = rp_plugins / "aemu-harness"

            def _lstat_rp(path: Path):
                name = Path(path).name
                if name == "reparse_skill":
                    return FakeStatResult(
                        st_mode=stat.S_IFDIR | 0o755,
                        st_file_attributes=0x0400,
                        st_reparse_tag=0xA0000003,
                    )
                if name == "broken_skill":
                    raise PermissionError("lstat denied")
                return os.lstat(path)

            rp_fs = replace(pb.DEFAULT_FS, lstat=_lstat_rp)
            rp_probe = pb_fs.probe_sibling_pstack(rp_dest, rp_fs)
            rp_disc, rp_probs = pb_ops.discover_live_pstack_skill_dirs(
                rp_dest, rp_probe, rp_fs
            )
            self.assertEqual(rp_disc, frozenset({"reparse_skill"}))
            self.assertTrue(
                any(p.code == "lstat_failed" and "broken_skill" in p.path for p in rp_probs)
            )
            self.assertTrue(
                any(
                    p.code == "pstack_skills_json_invalid"
                    and "got str" in p.detail
                    for p in rp_probs
                )
            )

            # Symlinked skills.json is rejected by read_json_object_no_follow.
            if can_create_symlinks():
                sym_plugins = base / "sym_json" / "plugins"
                sym_pstack = sym_plugins / "pstack"
                sym_pstack.mkdir(parents=True)
                (sym_pstack / "plugin.json").write_text("{}\n", encoding="utf-8")
                outside_json = base / "outside_skills.json"
                outside_json.write_text(
                    json.dumps({"entries": [{"include_only": ["secret_skill"]}]}),
                    encoding="utf-8",
                )
                os.symlink(outside_json, sym_pstack / "skills.json")
                sym_dest = sym_plugins / "aemu-harness"
                sym_probe = pb_fs.probe_sibling_pstack(sym_dest, pb.DEFAULT_FS)
                sym_disc, sym_probs = pb_ops.discover_live_pstack_skill_dirs(
                    sym_dest, sym_probe, pb.DEFAULT_FS
                )
                self.assertEqual(sym_disc, frozenset())
                self.assertTrue(
                    any(p.code == "pstack_skills_json_unreadable" for p in sym_probs)
                )


if __name__ == "__main__":
    unittest.main()
