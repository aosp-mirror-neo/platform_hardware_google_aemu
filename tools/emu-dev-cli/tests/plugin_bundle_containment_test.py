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
"""Containment, reparse-point, and source/dest aliasing tests for P1."""

from __future__ import annotations

from dataclasses import replace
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
import install.plugin_bundle_copy as pb_copy
import install.plugin_bundle_fs as pb_fs
import install.plugin_bundle_ops as pb_ops
from lib.goldfish_libs_catalog import REUSABLE_LIBS_CATALOG
from testlib.plugin_bundle_fixtures import (
    FakeStatResult,
    build_minimal_cli_src,
    build_plugin_source_tree,
    build_standard_reconciliation_fixture,
    can_create_symlinks,
    diff_snapshots,
    make_raising,
    snapshot_tree,
)


def _default_spec() -> pb.PluginBundleSpec:
    return pb.PluginBundleSpec(
        required_plugin_files=REQUIRED_PLUGIN_FILES,
        sidecar_libs_catalog_relpath=SIDECAR_LIBS_CATALOG_RELPATH,
        sidecar_web_security_relpath=SIDECAR_WEB_SECURITY_RELPATH,
        reusable_libs_catalog=REUSABLE_LIBS_CATALOG,
    )


class ContainmentAndAliasingTest(unittest.TestCase):
    """Suites 9, 10: Containment, reparse points, and source/dest aliasing."""

    def test_containment_skills_root_non_dir_files_and_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            outside = base / "outside_sentinel"
            for name in ("alpha", "beta", "native"):
                (outside / name).mkdir(parents=True)
                (outside / name / "secret.txt").write_bytes(
                    f"secret-{name}\n".encode("utf-8"))
            outside_snap = snapshot_tree(outside)
            src = build_standard_reconciliation_fixture(
                base / "src_plugin",
                include_unlisted=False,
            )
            cli_src = build_minimal_cli_src(base / "cli_src")

            for mode in ("omit", "bundle"):
                dest_file = (base / f"{mode}_sk_file" / "plugins" /
                             "aemu-harness")
                dest_file.mkdir(parents=True)
                (dest_file / "skills").write_bytes(b"not a dir")
                rep_f = install_harness_plugin(
                    target_dir=dest_file,
                    source_plugin_dir=src,
                    cli_command="emu-dev-cli",
                    cli_src_dir=cli_src,
                    pstack_skills=mode,
                )
                self.assertTrue(rep_f["installed"])
                self.assertEqual(
                    (dest_file / "skills").read_bytes(),
                    b"not a dir",
                )
                self.assertTrue(
                    any(p["code"] == "skills_root_not_dir"
                        for p in rep_f["pstack_skills"]["problems"]))
                st_f = get_harness_plugin_status(
                    target_dir=dest_file,
                    source_plugin_dir=src,
                    cli_src_dir=cli_src,
                )
                self.assertEqual(st_f["refresh_due"], pb.REFRESH_DUE)
                self.assertEqual(st_f["refresh_reason"], "skills_root_not_dir")

                if can_create_symlinks():
                    dest_sl = (base / f"{mode}_sk_link" / "plugins" /
                               "aemu-harness")
                    dest_sl.mkdir(parents=True)
                    os.symlink(outside, dest_sl / "skills")
                    rep_sl = install_harness_plugin(
                        target_dir=dest_sl,
                        source_plugin_dir=src,
                        cli_command="emu-dev-cli",
                        cli_src_dir=cli_src,
                        pstack_skills=mode,
                    )
                    self.assertTrue(rep_sl["installed"])
                    self.assertTrue(os.path.islink(dest_sl / "skills"))
                    self.assertEqual(
                        diff_snapshots(outside_snap, snapshot_tree(outside)),
                        [],
                    )
                    st_sl = get_harness_plugin_status(
                        target_dir=dest_sl,
                        source_plugin_dir=src,
                        cli_src_dir=cli_src,
                    )
                    self.assertEqual(st_sl["refresh_due"], pb.REFRESH_DUE)

    def test_containment_skills_root_blocked_invalidates_stamp_on_skip(
            self) -> None:
        if not can_create_symlinks():
            self.skipTest("Symlinks unavailable on this platform")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            outside = base / "outside_skills"
            outside.mkdir()
            (outside / "keep.txt").write_text("keep\n", encoding="utf-8")
            outside_snap = snapshot_tree(outside)
            cli_src = build_minimal_cli_src(base / "cli_src")

            # Subcase A: first_party_shared_manifest present with no native
            # skills in omit mode -> skipping manifest must invalidate stamp.
            src_fp = build_plugin_source_tree(
                base / "src_fp",
                first_party_manifest={
                    "skills": [{
                        "bundled_snake_dir": "beta"
                    }],
                },
                skill_files={"beta": {
                    "SKILL.md": "# beta\n"
                }},
            )
            dest_fp = base / "fp" / "plugins" / "aemu-harness"
            dest_fp.mkdir(parents=True)
            (dest_fp.parent / "pstack").mkdir()
            (dest_fp.parent / "pstack" / "plugin.json").write_text(
                "{}\n",
                encoding="utf-8",
            )
            os.symlink(outside, dest_fp / "skills")

            rep = install_harness_plugin(
                target_dir=dest_fp,
                source_plugin_dir=src_fp,
                cli_command="emu-dev-cli",
                cli_src_dir=cli_src,
                pstack_skills="omit",
            )
            self.assertTrue(rep["installed"], msg=str(rep))
            self.assertEqual(
                diff_snapshots(outside_snap, snapshot_tree(outside)),
                [],
            )
            st_sym = get_harness_plugin_status(
                target_dir=dest_fp,
                source_plugin_dir=src_fp,
                cli_src_dir=cli_src,
            )
            self.assertEqual(st_sym["stamp_kind"], "invalidated")
            self.assertEqual(st_sym["refresh_due"], pb.REFRESH_DUE)
            self.assertEqual(st_sym["refresh_reason"], "skills_root_not_dir")

            # After unlinking blocking symlink, status remains due until clean
            # reinstall installs skills/first_party_shared_manifest.json.
            os.unlink(dest_fp / "skills")
            st_unlinked = get_harness_plugin_status(
                target_dir=dest_fp,
                source_plugin_dir=src_fp,
                cli_src_dir=cli_src,
            )
            self.assertEqual(st_unlinked["refresh_due"], pb.REFRESH_DUE)
            self.assertEqual(st_unlinked["refresh_reason"], "stamp_invalidated")

            rep_clean = install_harness_plugin(
                target_dir=dest_fp,
                source_plugin_dir=src_fp,
                cli_command="emu-dev-cli",
                cli_src_dir=cli_src,
                pstack_skills="omit",
            )
            self.assertTrue(rep_clean["installed"], msg=str(rep_clean))
            self.assertTrue((dest_fp / "skills" /
                             "first_party_shared_manifest.json").is_file())
            st_clean = get_harness_plugin_status(
                target_dir=dest_fp,
                source_plugin_dir=src_fp,
                cli_src_dir=cli_src,
            )
            self.assertEqual(st_clean["refresh_due"], pb.REFRESH_NOT_DUE)

            # Subcase B: upstream-only manifest in omit mode with blocked
            # skills root has nothing under skills/ to copy, so stamp stays
            # current while skills_root_not_dir drives refresh_due="due".
            src_up_only = build_plugin_source_tree(
                base / "src_up_only",
                upstream_manifest={"skills": [{
                    "bundled_snake_dir": "alpha"
                }]},
                skill_files={"alpha": {
                    "SKILL.md": "# alpha\n"
                }},
            )
            dest_up = base / "up" / "plugins" / "aemu-harness"
            dest_up.mkdir(parents=True)
            (dest_up.parent / "pstack").mkdir()
            (dest_up.parent / "pstack" / "plugin.json").write_text(
                "{}\n",
                encoding="utf-8",
            )
            os.symlink(outside, dest_up / "skills")
            rep_up = install_harness_plugin(
                target_dir=dest_up,
                source_plugin_dir=src_up_only,
                cli_command="emu-dev-cli",
                cli_src_dir=cli_src,
                pstack_skills="omit",
            )
            self.assertTrue(rep_up["installed"], msg=str(rep_up))
            st_up = get_harness_plugin_status(
                target_dir=dest_up,
                source_plugin_dir=src_up_only,
                cli_src_dir=cli_src,
            )
            self.assertEqual(st_up["stamp_kind"], "current")
            self.assertEqual(st_up["refresh_due"], pb.REFRESH_DUE)
            self.assertEqual(st_up["refresh_reason"], "skills_root_not_dir")

            # Subcase C: upstream-only manifest in bundle mode with blocked
            # skills root skips allowed skill `alpha` -> invalidates stamp.
            dest_up_b = base / "up_bundle" / "plugins" / "aemu-harness"
            dest_up_b.mkdir(parents=True)
            os.symlink(outside, dest_up_b / "skills")
            rep_up_b = install_harness_plugin(
                target_dir=dest_up_b,
                source_plugin_dir=src_up_only,
                cli_command="emu-dev-cli",
                cli_src_dir=cli_src,
                pstack_skills="bundle",
            )
            self.assertTrue(rep_up_b["installed"], msg=str(rep_up_b))
            st_up_b = get_harness_plugin_status(
                target_dir=dest_up_b,
                source_plugin_dir=src_up_only,
                cli_src_dir=cli_src,
            )
            self.assertEqual(st_up_b["stamp_kind"], "invalidated")
            self.assertEqual(st_up_b["refresh_due"], pb.REFRESH_DUE)
            self.assertEqual(st_up_b["refresh_reason"], "skills_root_not_dir")

    def test_containment_direct_skill_entries_never_followed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            outside = base / "outside_sentinel"
            for name in ("alpha", "beta", "native"):
                (outside / name).mkdir(parents=True)
                (outside / name / "secret.txt").write_bytes(
                    f"secret-{name}\n".encode("utf-8"))
            outside_snap = snapshot_tree(outside)
            src = build_standard_reconciliation_fixture(
                base / "src_plugin",
                include_unlisted=False,
            )
            cli_src = build_minimal_cli_src(base / "cli_src")

            for mode in ("omit", "bundle"):
                dest_af = (base / f"{mode}_alpha_file" / "plugins" /
                           "aemu-harness")
                (dest_af / "skills").mkdir(parents=True)
                (dest_af / "skills" / "alpha").write_bytes(b"keep-file")
                if mode == "omit":
                    (dest_af.parent / "pstack").mkdir(parents=True)
                    (dest_af.parent / "pstack" / "plugin.json").write_text(
                        "{}\n",
                        encoding="utf-8",
                    )
                rep_af = install_harness_plugin(
                    target_dir=dest_af,
                    source_plugin_dir=src,
                    cli_command="emu-dev-cli",
                    cli_src_dir=cli_src,
                    pstack_skills=mode,
                )
                self.assertTrue(rep_af["installed"])
                self.assertEqual(
                    (dest_af / "skills" / "alpha").read_bytes(),
                    b"keep-file",
                )
                st_af = get_harness_plugin_status(
                    target_dir=dest_af,
                    source_plugin_dir=src,
                    cli_src_dir=cli_src,
                )
                self.assertEqual(st_af["refresh_due"], pb.REFRESH_DUE)

                if can_create_symlinks():
                    dest_al = (base / f"{mode}_alpha_link" / "plugins" /
                               "aemu-harness")
                    (dest_al / "skills").mkdir(parents=True)
                    os.symlink(outside / "alpha", dest_al / "skills" / "alpha")
                    os.symlink(
                        base / "dangling_target",
                        dest_al / "skills" / "beta",
                    )
                    if mode == "omit":
                        (dest_al.parent / "pstack").mkdir(parents=True)
                        (dest_al.parent / "pstack" / "plugin.json").write_text(
                            "{}\n",
                            encoding="utf-8",
                        )
                    rep_al = install_harness_plugin(
                        target_dir=dest_al,
                        source_plugin_dir=src,
                        cli_command="emu-dev-cli",
                        cli_src_dir=cli_src,
                        pstack_skills=mode,
                    )
                    self.assertTrue(rep_al["installed"])
                    self.assertEqual(
                        diff_snapshots(outside_snap, snapshot_tree(outside)),
                        [],
                    )
                    if mode == "omit":
                        self.assertFalse(
                            os.path.lexists(dest_al / "skills" / "alpha"))
                        self.assertFalse(
                            os.path.lexists(dest_al / "skills" / "beta"))
                    else:
                        self.assertTrue(
                            os.path.islink(dest_al / "skills" / "alpha"))
                        self.assertTrue(
                            any(p["code"] == "copy_target_not_dir"
                                for p in rep_al["pstack_skills"]["problems"]))
                        st_al = get_harness_plugin_status(
                            target_dir=dest_al,
                            source_plugin_dir=src,
                            cli_src_dir=cli_src,
                        )
                        self.assertEqual(st_al["refresh_due"], pb.REFRESH_DUE)
                        self.assertEqual(
                            st_al["refresh_reason"],
                            "stamp_invalidated",
                        )
                        os.unlink(dest_al / "skills" / "alpha")
                        os.unlink(dest_al / "skills" / "beta")
                        st_after = get_harness_plugin_status(
                            target_dir=dest_al,
                            source_plugin_dir=src,
                            cli_src_dir=cli_src,
                        )
                        self.assertEqual(st_after["refresh_due"],
                                         pb.REFRESH_DUE)
                        self.assertEqual(
                            st_after["refresh_reason"],
                            "stamp_invalidated",
                        )

    def test_containment_nested_write_targets_invalidate_stamp(self) -> None:
        if not can_create_symlinks():
            self.skipTest("Symlinks unavailable on this platform")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            outside = base / "outside_sentinel"
            (outside / "native").mkdir(parents=True)
            victim_file = outside / "victim.txt"
            victim_file.write_bytes(b"original-victim\n")
            outside_snap = snapshot_tree(outside)
            src = build_standard_reconciliation_fixture(
                base / "src_plugin",
                include_unlisted=False,
            )
            cli_src = build_minimal_cli_src(base / "cli_src")

            dest = base / "nested_sym" / "plugins" / "aemu-harness"
            (dest / "skills" / "native").mkdir(parents=True)
            (dest.parent / "pstack").mkdir(parents=True)
            (dest.parent / "pstack" / "plugin.json").write_text(
                "{}\n",
                encoding="utf-8",
            )
            os.symlink(
                victim_file,
                dest / "skills" / "first_party_shared_manifest.json",
            )
            os.symlink(victim_file, dest / "skills" / "native" / "SKILL.md")
            os.symlink(outside / "native", dest / "skills" / "native" / "alpha")

            rep = install_harness_plugin(
                target_dir=dest,
                source_plugin_dir=src,
                cli_command="emu-dev-cli",
                cli_src_dir=cli_src,
                pstack_skills="omit",
            )
            self.assertTrue(rep["installed"], msg=str(rep))
            self.assertEqual(
                diff_snapshots(outside_snap, snapshot_tree(outside)),
                [],
            )
            self.assertEqual(victim_file.read_bytes(), b"original-victim\n")
            codes = {p["code"] for p in rep["pstack_skills"]["problems"]}
            self.assertIn("copy_target_not_file", codes)
            self.assertIn("copy_target_not_dir", codes)

            st = get_harness_plugin_status(
                target_dir=dest,
                source_plugin_dir=src,
                cli_src_dir=cli_src,
            )
            self.assertEqual(st["stamp_kind"], "invalidated")
            self.assertEqual(st["refresh_due"], pb.REFRESH_DUE)
            self.assertEqual(st["refresh_reason"], "stamp_invalidated")

            os.unlink(dest / "skills" / "first_party_shared_manifest.json")
            os.unlink(dest / "skills" / "native" / "SKILL.md")
            os.unlink(dest / "skills" / "native" / "alpha")
            st_removed = get_harness_plugin_status(
                target_dir=dest,
                source_plugin_dir=src,
                cli_src_dir=cli_src,
            )
            self.assertEqual(st_removed["refresh_due"], pb.REFRESH_DUE)
            self.assertEqual(st_removed["refresh_reason"], "stamp_invalidated")

            rep_clean = install_harness_plugin(
                target_dir=dest,
                source_plugin_dir=src,
                cli_command="emu-dev-cli",
                cli_src_dir=cli_src,
                pstack_skills="omit",
            )
            self.assertTrue(rep_clean["installed"], msg=str(rep_clean))
            st_clean = get_harness_plugin_status(
                target_dir=dest,
                source_plugin_dir=src,
                cli_src_dir=cli_src,
            )
            self.assertEqual(st_clean["refresh_due"], pb.REFRESH_NOT_DUE)

    def test_validate_dest_skills_write_target_lstat_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dest_v = Path(tmp) / "plugins" / "aemu-harness"
            (dest_v / "skills" / "native").mkdir(parents=True)
            parent_err_fs = replace(
                pb.DEFAULT_FS,
                lstat=make_raising(
                    PermissionError("parent lstat denied"),
                    when=lambda p: Path(p) == dest_v / "skills" / "native",
                    fallback=os.lstat,
                ),
            )
            p_err = pb_fs.validate_dest_skills_write_target(
                dest_v,
                Path("skills/native"),
                dest_v / "skills" / "native" / "SKILL.md",
                fs=parent_err_fs,
            )
            assert p_err is not None
            self.assertEqual(p_err.code, "lstat_failed")

            leaf_err_fs = replace(
                pb.DEFAULT_FS,
                lstat=make_raising(
                    PermissionError("leaf lstat denied"),
                    when=lambda p:
                    (Path(p) == dest_v / "skills" / "native" / "SKILL.md"),
                    fallback=os.lstat,
                ),
            )
            l_err = pb_fs.validate_dest_skills_write_target(
                dest_v,
                Path("skills/native"),
                dest_v / "skills" / "native" / "SKILL.md",
                fs=leaf_err_fs,
            )
            assert l_err is not None
            self.assertEqual(l_err.code, "lstat_failed")

    def test_containment_hostile_manifest_traversal_names_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            outside = base / "outside_sentinel"
            outside.mkdir()
            (outside / "secret.txt").write_text(
                "untouched\n",
                encoding="utf-8",
            )
            outside_snap = snapshot_tree(outside)
            src_hostile = build_plugin_source_tree(
                base / "src_hostile",
                upstream_manifest={
                    "skills": [
                        {
                            "bundled_snake_dir": "../outside_sentinel"
                        },
                        {
                            "bundled_snake_dir": str(outside)
                        },
                        {
                            "bundled_snake_dir": "a/b"
                        },
                    ],
                    "retired_skill_dirs": ["..", "../outside_sentinel"],
                },
            )
            dest_h = base / "hostile" / "plugins" / "aemu-harness"
            rep_h = install_harness_plugin(
                target_dir=dest_h,
                source_plugin_dir=src_hostile,
                cli_command="emu-dev-cli",
            )
            self.assertTrue(rep_h["installed"])
            self.assertEqual(
                diff_snapshots(outside_snap, snapshot_tree(outside)),
                [],
            )

    def test_containment_reparse_point_skills_root_blocks_prune(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = build_standard_reconciliation_fixture(
                base / "src_plugin",
                include_unlisted=False,
            )
            cli_src = build_minimal_cli_src(base / "cli_src")

            dest_rp = base / "rp_root" / "plugins" / "aemu-harness"
            (dest_rp / "skills").mkdir(parents=True)
            rp_root_fs = replace(
                pb.DEFAULT_FS,
                lstat=lambda p: (FakeStatResult(
                    st_mode=stat.S_IFDIR | 0o755,
                    st_file_attributes=0x0400,
                ) if Path(p) == dest_rp / "skills" else os.lstat(p)),
                unlink=make_raising(
                    AssertionError("unlink must not run on reparse_point")),
                rmtree=make_raising(
                    AssertionError("rmtree must not run on reparse_point")),
            )
            plan_root = pb.plan_pstack_reconciliation(
                src,
                dest_rp,
                requested_mode="omit",
                fs=rp_root_fs,
            )
            self.assertTrue(plan_root.skills_root_blocked)
            self.assertEqual(plan_root.skills_root_kind, "reparse_point")
            self.assertEqual(plan_root.paths_to_prune, ())
            rep_root = install_harness_plugin(
                target_dir=dest_rp,
                source_plugin_dir=src,
                cli_command="emu-dev-cli",
                cli_src_dir=cli_src,
                pstack_skills="omit",
                fs=rp_root_fs,
            )
            self.assertTrue(rep_root["installed"], msg=str(rep_root))
            st_root = get_harness_plugin_status(
                target_dir=dest_rp,
                source_plugin_dir=src,
                cli_src_dir=cli_src,
                fs=rp_root_fs,
            )
            self.assertEqual(st_root["refresh_due"], pb.REFRESH_DUE)
            self.assertEqual(st_root["refresh_reason"], "skills_root_not_dir")

    def test_containment_reparse_point_skill_child_never_deleted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = build_standard_reconciliation_fixture(
                base / "src_plugin",
                include_unlisted=False,
            )
            cli_src = build_minimal_cli_src(base / "cli_src")

            dest_rp = base / "rp_child" / "plugins" / "aemu-harness"
            (dest_rp / "skills" / "alpha").mkdir(parents=True)
            (dest_rp.parent / "pstack").mkdir(parents=True, exist_ok=True)
            (dest_rp.parent / "pstack" / "plugin.json").write_text(
                "{}\n",
                encoding="utf-8",
            )
            rp_child_fs = replace(
                pb.DEFAULT_FS,
                lstat=lambda p: (FakeStatResult(
                    st_mode=stat.S_IFDIR | 0o755,
                    st_reparse_tag=0xA0000003,
                ) if Path(p) == dest_rp / "skills" / "alpha" else os.lstat(p)),
                unlink=make_raising(
                    AssertionError("unlink must not run on reparse_point")),
                rmtree=make_raising(
                    AssertionError("rmtree must not run on reparse_point")),
            )
            for mode in ("omit", "bundle"):
                with self.subTest(mode=mode):
                    plan_child = pb.plan_pstack_reconciliation(
                        src,
                        dest_rp,
                        requested_mode=mode,
                        fs=rp_child_fs,
                    )
                    self.assertNotIn("alpha", plan_child.skills_to_copy)
                    prune_res = pb_copy.prune_dest_skills(
                        dest_rp,
                        (str(dest_rp / "skills" / "alpha"),),
                        skills_root_kind="dir",
                        fs=rp_child_fs,
                    )
                    self.assertEqual(prune_res.pruned, ())
                    self.assertTrue(
                        any(p.code == "prune_non_dir_entry"
                            for p in prune_res.problems))

                    rep_child = install_harness_plugin(
                        target_dir=dest_rp,
                        source_plugin_dir=src,
                        cli_command="emu-dev-cli",
                        cli_src_dir=cli_src,
                        pstack_skills=mode,
                        fs=rp_child_fs,
                    )
                    self.assertTrue(rep_child["installed"], msg=str(rep_child))
                    st_child = get_harness_plugin_status(
                        target_dir=dest_rp,
                        source_plugin_dir=src,
                        cli_src_dir=cli_src,
                        fs=rp_child_fs,
                    )
                    self.assertEqual(st_child["refresh_due"], pb.REFRESH_DUE)

    def test_aliasing_and_nesting_refusals_leave_trees_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = build_standard_reconciliation_fixture(
                base / "src_plugin",
                include_unlisted=False,
            )
            src_snap = snapshot_tree(src)

            for label, alias_dest in (
                ("same_dir", src),
                ("dest_inside_src", src / "nested_dest"),
                ("src_inside_dest", src.parent),
            ):
                with self.subTest(alias=label):
                    rep_alias = install_harness_plugin(
                        target_dir=alias_dest,
                        source_plugin_dir=src,
                        cli_command="emu-dev-cli",
                        pstack_skills="omit",
                    )
                    self.assertFalse(rep_alias["installed"])
                    self.assertIn("aliases", rep_alias["error"])
                    self.assertEqual(
                        diff_snapshots(src_snap, snapshot_tree(src)),
                        [],
                    )

            # Verify prepare_source_bundle skips stamp hashing on fatal plan.
            ctx = pb_ops.build_reconciliation_context(
                src,
                src,
                requested_mode="omit",
            )
            prepared = pb_ops.prepare_source_bundle(
                src,
                base,
                "omit",
                _default_spec(),
                preloaded_ctx=ctx,
            )
            self.assertEqual(prepared.source_error, "plan_fatal")
            self.assertIsNone(prepared.expected_stamp)

            if can_create_symlinks():
                for sk_label, sk_target in (
                    ("skills_to_src_skills", src / "skills"),
                    ("skills_to_src_root", src),
                    ("skills_to_src_parent", src.parent),
                ):
                    with self.subTest(sk_alias=sk_label):
                        dest_sk_alias = (base / f"sk_alias_{sk_label}" /
                                         "plugins" / "aemu-harness")
                        dest_sk_alias.mkdir(parents=True)
                        os.symlink(sk_target, dest_sk_alias / "skills")
                        snap_before = snapshot_tree(dest_sk_alias)
                        rep_ska = install_harness_plugin(
                            target_dir=dest_sk_alias,
                            source_plugin_dir=src,
                            cli_command="emu-dev-cli",
                            pstack_skills="omit",
                        )
                        self.assertFalse(rep_ska["installed"])
                        self.assertIn("aliases", rep_ska["error"])
                        self.assertEqual(
                            diff_snapshots(
                                snap_before,
                                snapshot_tree(dest_sk_alias),
                            ),
                            [],
                        )
                        self.assertEqual(
                            diff_snapshots(src_snap, snapshot_tree(src)),
                            [],
                        )

            dest_ok = base / "clean" / "plugins" / "aemu-harness"
            (dest_ok / "skills").mkdir(parents=True)
            self.assertIsNone(pb_fs.check_source_dest_aliasing(src, dest_ok))


if __name__ == "__main__":
    unittest.main()
