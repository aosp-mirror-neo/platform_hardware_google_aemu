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
"""Mid-copy fault, invalidation, refusal, and catch-all tests for P1."""

from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile
import unittest

from commands.harness.plugin_installer import (
    get_harness_plugin_status,
    install_harness_plugin,
)
import install.plugin_bundle as pb
import install.plugin_bundle_copy as pb_copy
import install.plugin_bundle_fs as pb_fs
from testlib.plugin_bundle_fixtures import (
    build_minimal_cli_src,
    build_plugin_source_tree,
    build_standard_reconciliation_fixture,
    can_create_symlinks,
    capture_warnings_and_stdout,
    diff_snapshots,
    make_raising,
    snapshot_tree,
)


class FaultEnvelopeAndRefusalTest(unittest.TestCase):
    """Suites 12, 16: Mid-copy faults, invalidation, refusals, catch-all."""

    def test_inspect_skills_dir_lstat_and_resolve_failure_refusal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = build_standard_reconciliation_fixture(
                base / "src_plugin",
                include_unlisted=False,
            )

            root_err_fs = replace(
                pb.DEFAULT_FS,
                lstat=make_raising(
                    PermissionError("root denied"),
                    when=lambda p: Path(p) == src / "skills",
                    fallback=os.lstat,
                ),
            )
            rk0, _, r_probs0 = pb_fs.inspect_skills_dir(src, fs=root_err_fs)
            self.assertEqual(rk0, "error")
            self.assertEqual(r_probs0[0].code, "lstat_failed")

            child_err_fs = replace(
                pb.DEFAULT_FS,
                lstat=make_raising(
                    PermissionError("child denied"),
                    when=lambda p: Path(p) == src / "skills" / "alpha",
                    fallback=os.lstat,
                ),
            )
            rk, re_map, r_probs = pb_fs.inspect_skills_dir(src, fs=child_err_fs)
            self.assertEqual(rk, "dir")
            self.assertEqual(re_map["alpha"], "error")
            self.assertTrue(
                any(p.code == "lstat_failed" and "alpha" in p.path
                    for p in r_probs))

            resolve_err_fs = replace(
                pb.DEFAULT_FS,
                resolve=make_raising(OSError("resolve boom")),
            )
            rep_re = install_harness_plugin(
                target_dir=base / "re" / "plugins" / "aemu-harness",
                source_plugin_dir=src,
                cli_command="emu-dev-cli",
                fs=resolve_err_fs,
            )
            self.assertFalse(rep_re["installed"])
            self.assertIn("resolve boom", rep_re["error"])

    def test_mid_copy_failure_invalidates_stamp_and_retry_converges(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = build_standard_reconciliation_fixture(
                base / "src_plugin",
                include_unlisted=False,
            )
            cli_src = build_minimal_cli_src(base / "cli_src")
            dest = base / "plugins" / "aemu-harness"

            r0 = install_harness_plugin(
                target_dir=dest,
                source_plugin_dir=src,
                cli_command="emu-dev-cli",
                cli_src_dir=cli_src,
                pstack_skills="bundle",
            )
            self.assertTrue(r0["installed"])
            st0 = get_harness_plugin_status(
                target_dir=dest,
                source_plugin_dir=src,
                cli_src_dir=cli_src,
            )
            self.assertEqual(st0["refresh_due"], pb.REFRESH_NOT_DUE)

            copy_calls = {"n": 0}

            def _fail_second_copy(s: Path, d: Path) -> None:
                copy_calls["n"] += 1
                if copy_calls["n"] == 2:
                    raise PermissionError("mid-copy disk error")
                pb.DEFAULT_FS.copy2(s, d)

            rep_mid = install_harness_plugin(
                target_dir=dest,
                source_plugin_dir=src,
                cli_command="emu-dev-cli",
                cli_src_dir=cli_src,
                pstack_skills="bundle",
                fs=replace(pb.DEFAULT_FS, copy2=_fail_second_copy),
            )
            self.assertFalse(rep_mid["installed"])
            self.assertIn("mid-copy disk error", rep_mid["error"])
            st_mid = get_harness_plugin_status(
                target_dir=dest,
                source_plugin_dir=src,
                cli_src_dir=cli_src,
            )
            self.assertEqual(st_mid["stamp_kind"], "invalidated")
            self.assertEqual(st_mid["refresh_due"], pb.REFRESH_DUE)
            self.assertEqual(st_mid["refresh_reason"], "stamp_invalidated")

            r_retry = install_harness_plugin(
                target_dir=dest,
                source_plugin_dir=src,
                cli_command="emu-dev-cli",
                cli_src_dir=cli_src,
                pstack_skills="bundle",
            )
            self.assertTrue(r_retry["installed"])
            st_retry = get_harness_plugin_status(
                target_dir=dest,
                source_plugin_dir=src,
                cli_src_dir=cli_src,
            )
            self.assertEqual(st_retry["refresh_due"], pb.REFRESH_NOT_DUE)

    def test_source_symlink_entries_record_problem_and_invalidate_stamp(
            self) -> None:
        if not can_create_symlinks():
            self.skipTest("Symlinks unavailable on this platform")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cli_src = build_minimal_cli_src(base / "cli_src")

            # Subcase A: symlinked plugin-root file (hooks.json) invalidates
            # stamp even when dest already had a prior valid hooks.json.
            src_root_sym = build_standard_reconciliation_fixture(
                base / "src_root_sym",
                include_unlisted=False,
            )
            dest_root = base / "d_root" / "plugins" / "aemu-harness"
            self.assertTrue(
                install_harness_plugin(
                    target_dir=dest_root,
                    source_plugin_dir=src_root_sym,
                    cli_command="emu-dev-cli",
                    cli_src_dir=cli_src,
                    pstack_skills="bundle",
                )["installed"])
            real_hooks = base / "real_hooks.json"
            real_hooks.write_bytes((src_root_sym / "hooks.json").read_bytes())
            (src_root_sym / "hooks.json").unlink()
            os.symlink(real_hooks, src_root_sym / "hooks.json")

            rep_root = install_harness_plugin(
                target_dir=dest_root,
                source_plugin_dir=src_root_sym,
                cli_command="emu-dev-cli",
                cli_src_dir=cli_src,
                pstack_skills="bundle",
            )
            self.assertTrue(rep_root["installed"], msg=str(rep_root))
            self.assertTrue(
                any(p["code"] == "source_entry_not_regular" and
                    "hooks.json" in p["path"]
                    for p in rep_root["pstack_skills"]["problems"]))
            st_root = get_harness_plugin_status(
                target_dir=dest_root,
                source_plugin_dir=src_root_sym,
                cli_src_dir=cli_src,
            )
            self.assertEqual(st_root["stamp_kind"], "invalidated")
            self.assertEqual(st_root["refresh_due"], pb.REFRESH_DUE)
            self.assertEqual(st_root["refresh_reason"], "stamp_invalidated")

            # Subcase B: symlinked file inside active skill dir invalidates
            # stamp; replacing with regular file + reinstall converges cleanly.
            src_sk_sym = build_standard_reconciliation_fixture(
                base / "src_sk_sym",
                include_unlisted=False,
            )
            real_skill = base / "real_alpha_skill.md"
            real_skill.write_text("# alpha\n", encoding="utf-8")
            (src_sk_sym / "skills" / "alpha" / "SKILL.md").unlink()
            os.symlink(
                real_skill,
                src_sk_sym / "skills" / "alpha" / "SKILL.md",
            )
            dest_sk = base / "d_sk" / "plugins" / "aemu-harness"
            rep_sk = install_harness_plugin(
                target_dir=dest_sk,
                source_plugin_dir=src_sk_sym,
                cli_command="emu-dev-cli",
                cli_src_dir=cli_src,
                pstack_skills="bundle",
            )
            self.assertTrue(rep_sk["installed"], msg=str(rep_sk))
            self.assertFalse(
                (dest_sk / "skills" / "alpha" / "SKILL.md").exists())
            self.assertTrue(
                any(p["code"] == "source_entry_not_regular" and
                    "SKILL.md" in p["path"]
                    for p in rep_sk["pstack_skills"]["problems"]))
            st_sk = get_harness_plugin_status(
                target_dir=dest_sk,
                source_plugin_dir=src_sk_sym,
                cli_src_dir=cli_src,
            )
            self.assertEqual(st_sk["stamp_kind"], "invalidated")
            self.assertEqual(st_sk["refresh_due"], pb.REFRESH_DUE)

            os.unlink(src_sk_sym / "skills" / "alpha" / "SKILL.md")
            (src_sk_sym / "skills" / "alpha" / "SKILL.md").write_text(
                "# alpha\n",
                encoding="utf-8",
            )
            rep_fix = install_harness_plugin(
                target_dir=dest_sk,
                source_plugin_dir=src_sk_sym,
                cli_command="emu-dev-cli",
                cli_src_dir=cli_src,
                pstack_skills="bundle",
            )
            self.assertTrue(rep_fix["installed"], msg=str(rep_fix))
            st_fix = get_harness_plugin_status(
                target_dir=dest_sk,
                source_plugin_dir=src_sk_sym,
                cli_src_dir=cli_src,
            )
            self.assertEqual(st_fix["refresh_due"], pb.REFRESH_NOT_DUE)

    def test_copy_tree_unreadable_subdir_and_child_lstat_fault_abort(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = build_standard_reconciliation_fixture(
                base / "src_plugin",
                include_unlisted=False,
            )
            cli_src = build_minimal_cli_src(base / "cli_src")
            dest = base / "plugins" / "aemu-harness"
            # Unlisted stray symlink directly under src/skills/ is ignored.
            if can_create_symlinks():
                os.symlink(
                    base / "dangling_src_entry",
                    src / "skills" / "dangling_stray_link",
                )

            self.assertTrue(
                install_harness_plugin(
                    target_dir=dest,
                    source_plugin_dir=src,
                    cli_command="emu-dev-cli",
                    cli_src_dir=cli_src,
                    pstack_skills="bundle",
                )["installed"])
            self.assertFalse((dest / "skills" / "dangling_stray_link").exists())

            # listdir fault on src_dir/skills/alpha aborts cleanly.
            unreadable_subdir_fs = replace(
                pb.DEFAULT_FS,
                listdir=make_raising(
                    PermissionError("alpha unreadable"),
                    when=lambda p: Path(p) == src / "skills" / "alpha",
                    fallback=os.listdir,
                ),
            )
            rep_sub = install_harness_plugin(
                target_dir=dest,
                source_plugin_dir=src,
                cli_command="emu-dev-cli",
                cli_src_dir=cli_src,
                pstack_skills="bundle",
                fs=unreadable_subdir_fs,
            )
            self.assertFalse(rep_sub["installed"], msg=str(rep_sub))
            self.assertIn("alpha unreadable", rep_sub["error"])
            st_sub = get_harness_plugin_status(
                target_dir=dest,
                source_plugin_dir=src,
                cli_src_dir=cli_src,
            )
            self.assertEqual(st_sub["stamp_kind"], "invalidated")
            self.assertEqual(st_sub["refresh_due"], pb.REFRESH_DUE)

            # lstat fault on a file inside src_dir/skills/alpha aborts too.
            child_lstat_fs = replace(
                pb.DEFAULT_FS,
                lstat=make_raising(
                    PermissionError("alpha SKILL.md stat denied"),
                    when=lambda p:
                    (Path(p) == src / "skills" / "alpha" / "SKILL.md"),
                    fallback=os.lstat,
                ),
            )
            rep_stat = install_harness_plugin(
                target_dir=dest,
                source_plugin_dir=src,
                cli_command="emu-dev-cli",
                cli_src_dir=cli_src,
                pstack_skills="bundle",
                fs=child_lstat_fs,
            )
            self.assertFalse(rep_stat["installed"], msg=str(rep_stat))
            self.assertIn("alpha SKILL.md stat denied", rep_stat["error"])

    def test_prune_failure_warns_off_stdout_and_retry_converges(self) -> None:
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
                    pstack_skills="bundle",
                )["installed"])
            (dest.parent / "pstack").mkdir(parents=True)
            (dest.parent / "pstack" / "plugin.json").write_text(
                "{}\n",
                encoding="utf-8",
            )

            prune_fault_fs = replace(
                pb.DEFAULT_FS,
                rmtree=make_raising(
                    PermissionError("cannot delete alpha"),
                    when=lambda p: Path(p).name == "alpha",
                    fallback=pb.DEFAULT_FS.rmtree,
                ),
            )
            with capture_warnings_and_stdout() as (records, stdout_buf):
                rep_pf = install_harness_plugin(
                    target_dir=dest,
                    source_plugin_dir=src,
                    cli_command="emu-dev-cli",
                    cli_src_dir=cli_src,
                    fs=prune_fault_fs,
                )
            self.assertTrue(rep_pf["installed"])
            self.assertEqual(stdout_buf.getvalue(), "")
            self.assertTrue(records)
            self.assertTrue(
                any(p["code"] == "prune_failed" and "alpha" in p["path"]
                    for p in rep_pf["pstack_skills"]["problems"]))
            st_pf = get_harness_plugin_status(
                target_dir=dest,
                source_plugin_dir=src,
                cli_src_dir=cli_src,
            )
            self.assertEqual(st_pf["refresh_due"], pb.REFRESH_DUE)
            self.assertEqual(
                st_pf["refresh_reason"],
                "colliding_skill_present:alpha",
            )

            rep_clean = install_harness_plugin(
                target_dir=dest,
                source_plugin_dir=src,
                cli_command="emu-dev-cli",
                cli_src_dir=cli_src,
            )
            self.assertTrue(rep_clean["installed"])
            st_clean = get_harness_plugin_status(
                target_dir=dest,
                source_plugin_dir=src,
                cli_src_dir=cli_src,
            )
            self.assertEqual(st_clean["refresh_due"], pb.REFRESH_NOT_DUE)

    def test_invalidate_stamp_missing_file_is_noop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "plugins" / "aemu-harness"
            dest.mkdir(parents=True)
            self.assertIsNone(pb_copy.invalidate_installed_stamp(dest, "0.1.1"))
            self.assertFalse((dest / "plugin.json").exists())

    def test_invalidate_stamp_rewrites_corrupt_and_missing_versions(
            self) -> None:
        cases: list[tuple[str, bytes, str, str]] = [
            (
                "missing_version",
                b'{"name":"aemu-harness"}\n',
                "0.2.0",
                "0.2.0+invalidated",
            ),
            (
                "bad_version",
                b'{"version":"bad ver!"}\n',
                "0.2.0",
                "0.2.0+invalidated",
            ),
            ("corrupt_json", b"{corrupt", "0.1.1", "0.1.1+invalidated"),
            ("corrupt_utf8", b"\xff\xfeinvalid", "0.1.1", "0.1.1+invalidated"),
        ]
        for label, raw_bytes, fallback_ver, expected_ver in cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmp:
                    dest = Path(tmp) / "plugins" / "aemu-harness"
                    dest.mkdir(parents=True)
                    (dest / "plugin.json").write_bytes(raw_bytes)
                    self.assertIsNone(
                        pb_copy.invalidate_installed_stamp(dest, fallback_ver))
                    pj = json.loads(
                        (dest / "plugin.json").read_text(encoding="utf-8"))
                    self.assertEqual(pj["version"], expected_ver)

    def test_invalidate_stamp_refuses_write_error_symlink_lstat_error(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = build_standard_reconciliation_fixture(
                base / "src_plugin",
                include_unlisted=False,
            )
            dest = base / "plugins" / "aemu-harness"
            dest.mkdir(parents=True)
            (dest / "plugin.json").write_text(
                '{"version":"0.1.1"}\n',
                encoding="utf-8",
            )

            fail_write_fs = replace(
                pb.DEFAULT_FS,
                write_text=make_raising(PermissionError("ro")),
            )
            rep_inv_fail = install_harness_plugin(
                target_dir=dest,
                source_plugin_dir=src,
                cli_command="emu-dev-cli",
                fs=fail_write_fs,
            )
            self.assertFalse(rep_inv_fail["installed"])
            self.assertIn("plugin.json", rep_inv_fail["error"])

            if can_create_symlinks():
                ext_pj = base / "ext_pj.json"
                ext_pj.write_text('{"version":"9.9.9"}\n', encoding="utf-8")
                (dest / "plugin.json").unlink()
                os.symlink(ext_pj, dest / "plugin.json")
                rep_sym_pj = install_harness_plugin(
                    target_dir=dest,
                    source_plugin_dir=src,
                    cli_command="emu-dev-cli",
                )
                self.assertFalse(rep_sym_pj["installed"])
                self.assertEqual(
                    ext_pj.read_text(encoding="utf-8"),
                    '{"version":"9.9.9"}\n',
                )

            lstat_err_fs = replace(
                pb.DEFAULT_FS,
                lstat=make_raising(PermissionError("denied")),
            )
            txt, raw, err = pb_fs.read_text_no_follow(
                dest / "plugin.json",
                fs=lstat_err_fs,
            )
            self.assertIsNone(txt)
            self.assertIsNone(raw)
            assert err is not None
            self.assertEqual(err.code, "lstat_failed")

    def test_refusal_bad_plugin_json_and_warning_visibility(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            dest = base / "plugins" / "aemu-harness"
            dest.mkdir(parents=True)
            (dest / "existing.txt").write_text("untouched\n", encoding="utf-8")
            if can_create_symlinks():
                os.symlink(base / "pstack_target", dest.parent / "pstack")
            else:
                (dest.parent / "pstack").mkdir()
                (dest.parent / "pstack" / "plugin.json").write_text(
                    "{}\n",
                    encoding="utf-8",
                )
            dest_snap = snapshot_tree(dest)

            bad_pj_sources = [
                (
                    "unparsable_pj",
                    build_plugin_source_tree(base / "s1", plugin_json="{bad"),
                ),
                (
                    "array_pj",
                    build_plugin_source_tree(base / "s2", plugin_json="[]"),
                ),
                (
                    "bad_ver_pj",
                    build_plugin_source_tree(
                        base / "s3",
                        plugin_json={
                            "name": "x",
                            "version": "bad ver!"
                        },
                    ),
                ),
            ]
            s_utf8 = build_plugin_source_tree(base / "s4")
            (s_utf8 / "plugin.json").write_bytes(b"\xff\xfe")
            bad_pj_sources.append(("utf8_pj", s_utf8))

            s_dir_pj = build_plugin_source_tree(
                base / "s5",
                include_plugin_json=False,
            )
            (s_dir_pj / "plugin.json").mkdir()
            bad_pj_sources.append(("dir_pj", s_dir_pj))

            if can_create_symlinks():
                s_sym_pj = build_plugin_source_tree(
                    base / "s6",
                    include_plugin_json=False,
                )
                os.symlink(base / "dangling_pj.json", s_sym_pj / "plugin.json")
                bad_pj_sources.append(("sym_pj", s_sym_pj))

            for label, src_dir in bad_pj_sources:
                with self.subTest(case=label):
                    with capture_warnings_and_stdout() as (records, stdout_buf):
                        rep = install_harness_plugin(
                            target_dir=dest,
                            source_plugin_dir=src_dir,
                            cli_command="emu-dev-cli",
                        )
                    self.assertFalse(rep["installed"])
                    self.assertIn("plugin.json", rep["error"])
                    self.assertEqual(
                        diff_snapshots(dest_snap, snapshot_tree(dest)),
                        [],
                    )
                    self.assertEqual(stdout_buf.getvalue(), "")
                    self.assertTrue(records)
                    if can_create_symlinks():
                        self.assertEqual(
                            rep["pstack_skills"]["sibling_kind"],
                            "symlink",
                        )
                        self.assertEqual(
                            rep["pstack_skills"]["sibling_target"],
                            str(base / "pstack_target"),
                        )

    def _assert_refusal_and_status_parity(
        self,
        dest: Path,
        dest_snap: dict,
        cases: list[tuple[str, Path, str, str, pb.PluginBundleFs | None]],
        *,
        mode: str = "omit",
    ) -> None:
        for label, src_dir, exp_sub, exp_reason, use_fs in cases:
            with self.subTest(case=label):
                rep = install_harness_plugin(
                    target_dir=dest,
                    source_plugin_dir=src_dir,
                    cli_command="emu-dev-cli",
                    pstack_skills=mode,
                    fs=use_fs,
                )
                self.assertFalse(rep["installed"], msg=str(rep))
                self.assertIn(exp_sub, rep["error"])
                self.assertEqual(
                    diff_snapshots(dest_snap, snapshot_tree(dest)),
                    [],
                )

                st = get_harness_plugin_status(
                    target_dir=dest,
                    source_plugin_dir=src_dir,
                    fs=use_fs,
                )
                self.assertEqual(
                    st["refresh_due"],
                    pb.REFRESH_UNKNOWN,
                    msg=str(st),
                )
                self.assertEqual(st["refresh_reason"], exp_reason, msg=str(st))

                plan = pb.plan_pstack_reconciliation(
                    src_dir,
                    dest,
                    requested_mode=mode,
                    fs=use_fs or pb.DEFAULT_FS,
                )
                self.assertTrue(plan.fatal, msg=str(plan))
                self.assertIn(exp_sub, plan.fatal_error or "")

    def test_refusal_and_status_parity_for_bad_manifests(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            dest = base / "plugins" / "aemu-harness"
            dest.mkdir(parents=True)
            (dest / "existing.txt").write_text("untouched\n", encoding="utf-8")
            (dest / "plugin.json").write_text(
                '{"name":"aemu-harness",'
                '"version":"0.1.1+bundle.0123456789abcdef"}\n',
                encoding="utf-8",
            )
            dest_snap = snapshot_tree(dest)

            s_bad_up = build_plugin_source_tree(
                base / "m1",
                upstream_manifest="{bad",
                skill_files={"alpha": {
                    "SKILL.md": "x"
                }},
            )
            s_bad_fp = build_plugin_source_tree(
                base / "m2",
                upstream_manifest={
                    "skills": [{
                        "bundled_snake_dir": "Bad-Name"
                    }]
                },
                first_party_manifest="{bad",
            )
            s_dir_m = build_plugin_source_tree(base / "m3")
            (s_dir_m / "third_party" / "pstack" /
             "UPSTREAM.json").mkdir(parents=True)
            s_utf8_m = build_plugin_source_tree(base / "m4")
            (s_utf8_m / "skills").mkdir(parents=True, exist_ok=True)
            (s_utf8_m / "skills" /
             "first_party_shared_manifest.json").write_bytes(b"\xff\xfe")

            cases: list[tuple[str, Path, str, str,
                              pb.PluginBundleFs | None]] = [
                                  (
                                      "bad_up",
                                      s_bad_up,
                                      "UPSTREAM.json",
                                      "source_manifest_invalid",
                                      None,
                                  ),
                                  (
                                      "nonfatal_up_fatal_fp",
                                      s_bad_fp,
                                      "first_party_shared_manifest.json",
                                      "source_manifest_invalid",
                                      None,
                                  ),
                                  (
                                      "dir_up",
                                      s_dir_m,
                                      "UPSTREAM.json",
                                      "source_manifest_invalid",
                                      None,
                                  ),
                                  (
                                      "utf8_fp",
                                      s_utf8_m,
                                      "first_party_shared_manifest.json",
                                      "source_manifest_invalid",
                                      None,
                                  ),
                              ]
            if can_create_symlinks():
                s_link_m = build_plugin_source_tree(base / "m5")
                (s_link_m / "third_party" / "pstack").mkdir(parents=True)
                os.symlink(
                    base / "dangling_manifest.json",
                    s_link_m / "third_party" / "pstack" / "UPSTREAM.json",
                )
                cases.append((
                    "dangling_link_up",
                    s_link_m,
                    "UPSTREAM.json",
                    "source_manifest_invalid",
                    None,
                ))

                ext_tp = base / "ext_third_party"
                (ext_tp / "pstack").mkdir(parents=True)
                (ext_tp / "pstack" / "UPSTREAM.json").write_text(
                    '{"skills":[]}\n',
                    encoding="utf-8",
                )

                s_sym_tp = build_plugin_source_tree(base / "m_sym_tp")
                os.symlink(ext_tp, s_sym_tp / "third_party")
                cases.append((
                    "symlink_third_party",
                    s_sym_tp,
                    "third_party",
                    "source_manifest_invalid",
                    None,
                ))

                s_sym_pstack = build_plugin_source_tree(base / "m_sym_pstack")
                (s_sym_pstack / "third_party").mkdir()
                os.symlink(
                    ext_tp / "pstack",
                    s_sym_pstack / "third_party" / "pstack",
                )
                cases.append((
                    "symlink_third_party_pstack",
                    s_sym_pstack,
                    "pstack",
                    "source_manifest_invalid",
                    None,
                ))

            s_unreadable_m = build_standard_reconciliation_fixture(
                base / "m6",
                include_unlisted=False,
            )
            unreadable_fs = replace(
                pb.DEFAULT_FS,
                read_bytes=make_raising(
                    PermissionError("EACCES"),
                    when=lambda p: Path(p).name == "UPSTREAM.json",
                    fallback=pb.DEFAULT_FS.read_bytes,
                ),
            )
            cases.append((
                "unreadable_up",
                s_unreadable_m,
                "UPSTREAM.json",
                "source_manifest_invalid",
                unreadable_fs,
            ))
            self._assert_refusal_and_status_parity(dest, dest_snap, cases)

    def test_refusal_and_status_parity_for_invalid_source_skills(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            dest = base / "plugins" / "aemu-harness"
            dest.mkdir(parents=True)
            (dest / "existing.txt").write_text("untouched\n", encoding="utf-8")
            (dest / "plugin.json").write_text(
                '{"name":"aemu-harness",'
                '"version":"0.1.1+bundle.0123456789abcdef"}\n',
                encoding="utf-8",
            )
            dest_snap = snapshot_tree(dest)

            s_file_skills = build_plugin_source_tree(base / "m_src_skills_file")
            (s_file_skills / "skills").write_text(
                "not a dir",
                encoding="utf-8",
            )
            cases: list[tuple[str, Path, str, str,
                              pb.PluginBundleFs | None]] = [
                                  (
                                      "source_skills_file",
                                      s_file_skills,
                                      "skills",
                                      "source_skills_invalid",
                                      None,
                                  ),
                              ]
            if can_create_symlinks():
                s_sym_skills = build_plugin_source_tree(base /
                                                        "m_src_skills_sym")
                outside_skills = base / "outside_skills_dir"
                (outside_skills / "alpha").mkdir(parents=True)
                (outside_skills / "alpha" / "SKILL.md").write_text(
                    "x\n",
                    encoding="utf-8",
                )
                (outside_skills /
                 "first_party_shared_manifest.json").write_text(
                     '{"skills":[]}\n',
                     encoding="utf-8",
                 )
                os.symlink(outside_skills, s_sym_skills / "skills")
                cases.append((
                    "source_skills_symlink",
                    s_sym_skills,
                    "skills",
                    "source_skills_invalid",
                    None,
                ))

            s_src_err = build_standard_reconciliation_fixture(
                base / "m7",
                include_unlisted=False,
            )
            listdir_err_fs = replace(
                pb.DEFAULT_FS,
                listdir=make_raising(
                    PermissionError("no list"),
                    when=lambda p: Path(p) == s_src_err / "skills",
                    fallback=os.listdir,
                ),
            )
            cases.append((
                "source_skills_listdir_err",
                s_src_err,
                "skills",
                "source_skills_invalid",
                listdir_err_fs,
            ))
            self._assert_refusal_and_status_parity(dest, dest_snap, cases)

    def test_refusal_and_status_parity_for_missing_active_source_skill(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            dest = base / "plugins" / "aemu-harness"
            dest.mkdir(parents=True)
            (dest / "existing.txt").write_text("untouched\n", encoding="utf-8")
            (dest / "plugin.json").write_text(
                '{"name":"aemu-harness",'
                '"version":"0.1.1+bundle.0123456789abcdef"}\n',
                encoding="utf-8",
            )
            dest_snap = snapshot_tree(dest)

            up_manifest = {"skills": [{"bundled_snake_dir": "alpha"}]}
            s_missing = build_plugin_source_tree(
                base / "s_missing_alpha",
                upstream_manifest=up_manifest,
            )
            s_file = build_plugin_source_tree(
                base / "s_file_alpha",
                upstream_manifest=up_manifest,
            )
            (s_file / "skills").mkdir(parents=True)
            (s_file / "skills" / "alpha").write_text("file\n", encoding="utf-8")
            cases: list[tuple[str, Path, str, str,
                              pb.PluginBundleFs | None]] = [
                                  (
                                      "missing_active_skill_dir",
                                      s_missing,
                                      "alpha",
                                      "source_skills_invalid",
                                      None,
                                  ),
                                  (
                                      "file_active_skill_dir",
                                      s_file,
                                      "alpha",
                                      "source_skills_invalid",
                                      None,
                                  ),
                              ]
            if can_create_symlinks():
                s_sym = build_plugin_source_tree(
                    base / "s_sym_alpha",
                    upstream_manifest=up_manifest,
                )
                ext_alpha = base / "ext_alpha"
                ext_alpha.mkdir()
                (ext_alpha / "SKILL.md").write_text("# ext\n", encoding="utf-8")
                (s_sym / "skills").mkdir(parents=True)
                os.symlink(ext_alpha, s_sym / "skills" / "alpha")
                cases.append((
                    "symlink_active_skill_dir",
                    s_sym,
                    "alpha",
                    "source_skills_invalid",
                    None,
                ))

            self._assert_refusal_and_status_parity(
                dest,
                dest_snap,
                cases,
                mode="bundle",
            )
            st_check = get_harness_plugin_status(
                target_dir=dest,
                source_plugin_dir=s_missing,
            )
            self.assertTrue(
                any(p["code"] == "missing_source_skill_dir"
                    for p in st_check["problems"]))

    def test_catch_all_fault_envelope_all_8_exception_types(self) -> None:
        exceptions: list[Exception] = [
            PermissionError("perm"),
            FileExistsError("exists"),
            IsADirectoryError("isdir"),
            ValueError("val"),
            TypeError("type"),
            AttributeError("attr"),
            KeyError("key"),
            RecursionError("rec"),
        ]
        hooks = ("lstat", "read_bytes", "listdir", "write_text", "copy2",
                 "resolve")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = build_standard_reconciliation_fixture(
                base / "src_plugin",
                include_unlisted=False,
            )
            cli_src = build_minimal_cli_src(base / "cli_src")

            for idx, exc in enumerate(exceptions):
                for hook_field in hooks:
                    with self.subTest(exc=type(exc).__name__, hook=hook_field):
                        dest = (base / f"e_{idx}_{hook_field}" / "plugins" /
                                "aemu-harness")
                        fault_fs = replace(
                            pb.DEFAULT_FS,
                            **{hook_field: make_raising(exc)},
                        )
                        rep = install_harness_plugin(
                            target_dir=dest,
                            source_plugin_dir=src,
                            cli_command="emu-dev-cli",
                            cli_src_dir=cli_src,
                            fs=fault_fs,
                        )
                        self.assertIs(type(rep), dict)
                        self.assertFalse(rep["installed"], msg=str(rep))
                        self.assertTrue(rep.get("error"), msg=str(rep))
                        req_keys = (
                            "installed",
                            "plugin_dir",
                            "cli_command",
                            "installed_files",
                            "pstack_skills",
                        )
                        for k in req_keys:
                            self.assertIn(k, rep)
                        rep["restarted_sidecar_pids"] = []

                        st = get_harness_plugin_status(
                            target_dir=dest,
                            source_plugin_dir=src,
                            cli_src_dir=cli_src,
                            fs=fault_fs,
                        )
                        self.assertIs(type(st), dict)
                        self.assertIn(
                            st["refresh_due"],
                            (
                                pb.REFRESH_DUE,
                                pb.REFRESH_NOT_DUE,
                                pb.REFRESH_UNKNOWN,
                            ),
                        )
                        if hook_field in ("lstat", "read_bytes"):
                            self.assertEqual(
                                st["refresh_due"],
                                pb.REFRESH_UNKNOWN,
                                msg=str(st),
                            )

            bad_target: object = object()
            st_bad = get_harness_plugin_status(
                target_dir=bad_target,  # type: ignore[arg-type]
            )
            self.assertIs(type(st_bad), dict)
            self.assertEqual(st_bad["refresh_due"], pb.REFRESH_UNKNOWN)
            self.assertEqual(st_bad["refresh_reason"], "status_exception")


if __name__ == "__main__":
    unittest.main()
