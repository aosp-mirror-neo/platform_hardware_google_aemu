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
"""Sibling probe geometry, filesystem seam, and prune containment tests."""

from __future__ import annotations

from dataclasses import replace
import errno
import os
from pathlib import Path
import stat
import tempfile
import unittest

from commands.harness.plugin_installer import (
    get_harness_plugin_status,
    install_harness_plugin,
)
import install.plugin_bundle as pb
import install.plugin_bundle_copy as pb_copy
import install.plugin_bundle_core as pb_core
import install.plugin_bundle_fs as pb_fs
from testlib.plugin_bundle_fixtures import (
    FakeStatResult,
    build_minimal_cli_src,
    build_standard_reconciliation_fixture,
    can_create_symlinks,
    diff_snapshots,
    make_raising,
    snapshot_tree,
)


class ProbeGeometryAndFsSeamTest(unittest.TestCase):
    """Suite 6: Sibling layouts, destination geometry, decoy HOME, fs seam."""

    def test_sibling_filesystem_layouts_absent_file_dir_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            dest = base / "plugins" / "aemu-harness"
            dest.parent.mkdir(parents=True)
            sibling = dest.parent / "pstack"

            r = pb_fs.probe_sibling_pstack(dest)
            self.assertEqual((r.kind, r.target, r.problems),
                             ("absent", None, ()))

            sibling.write_text("not a dir", encoding="utf-8")
            self.assertEqual(pb_fs.probe_sibling_pstack(dest).kind, "file")
            sibling.unlink()

            sibling.mkdir()
            self.assertEqual(
                pb_fs.probe_sibling_pstack(dest).kind,
                "dir_without_plugin_json",
            )

            (sibling / "plugin.json").write_text(
                '{"name":"pstack"}\n',
                encoding="utf-8",
            )
            self.assertEqual(
                pb_fs.probe_sibling_pstack(dest).kind,
                "plugin_dir",
            )
            (sibling / "plugin.json").unlink()

            if can_create_symlinks():
                os.symlink(base / "nowhere.json", sibling / "plugin.json")
                self.assertEqual(
                    pb_fs.probe_sibling_pstack(dest).kind,
                    "plugin_dir",
                )
                (sibling / "plugin.json").unlink()
                sibling.rmdir()

                real_target_dir = base / "real_pstack_dir"
                real_target_dir.mkdir()
                real_target_file = base / "real_pstack_file"
                real_target_file.write_text("hi", encoding="utf-8")

                for label, target_path in (
                    ("link_to_dir", real_target_dir),
                    ("link_to_file", real_target_file),
                    ("dangling_link", base / "missing_target"),
                    ("looping_link", sibling),
                ):
                    with self.subTest(label=label):
                        os.symlink(target_path, sibling)
                        res = pb_fs.probe_sibling_pstack(dest)
                        self.assertEqual(res.kind, "symlink")
                        self.assertEqual(res.target, str(target_path))
                        self.assertEqual(res.problems, ())
                        os.unlink(sibling)
            else:
                sibling.rmdir()

    def test_sibling_probe_errors_reparse_points_and_exotic_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            dest = base / "plugins" / "aemu-harness"
            dest.parent.mkdir(parents=True)
            sibling = dest.parent / "pstack"

            err_fs = replace(
                pb.DEFAULT_FS,
                lstat=make_raising(PermissionError("denied")),
            )
            r_err = pb_fs.probe_sibling_pstack(dest, fs=err_fs)
            self.assertEqual(r_err.kind, "probe_error")
            self.assertEqual(r_err.problems[0].code, "lstat_failed")

            sibling.mkdir()
            pj_err_fs = replace(
                pb.DEFAULT_FS,
                lstat=make_raising(
                    PermissionError("pj denied"),
                    when=lambda p: Path(p).name == "plugin.json",
                    fallback=os.lstat,
                ),
            )
            r_pj_err = pb_fs.probe_sibling_pstack(dest, fs=pj_err_fs)
            self.assertEqual(r_pj_err.kind, "probe_error")
            self.assertEqual(r_pj_err.problems[0].code, "lstat_failed")
            sibling.rmdir()

            reparse_fs_attr = replace(
                pb.DEFAULT_FS,
                lstat=lambda _p: FakeStatResult(
                    st_mode=stat.S_IFDIR | 0o755,
                    st_file_attributes=0x0400,
                ),
                readlink=lambda _p: "C:\\pstack",
            )
            r_rp1 = pb_fs.probe_sibling_pstack(dest, fs=reparse_fs_attr)
            self.assertEqual(
                (r_rp1.kind, r_rp1.target),
                ("reparse_point", "C:\\pstack"),
            )

            reparse_fs_tag = replace(
                pb.DEFAULT_FS,
                lstat=lambda _p: FakeStatResult(
                    st_mode=stat.S_IFDIR | 0o755,
                    st_reparse_tag=0xA0000003,
                ),
                readlink=make_raising(OSError("unsupported readlink")),
            )
            r_rp2 = pb_fs.probe_sibling_pstack(dest, fs=reparse_fs_tag)
            self.assertEqual(r_rp2.kind, "reparse_point")
            self.assertIsNone(r_rp2.target)
            self.assertEqual(r_rp2.problems[0].code, "probe_readlink_failed")

            fifo_fs = replace(
                pb.DEFAULT_FS,
                lstat=lambda _p: FakeStatResult(st_mode=stat.S_IFIFO | 0o600),
            )
            self.assertEqual(
                pb_fs.probe_sibling_pstack(dest, fs=fifo_fs).kind,
                "other",
            )

    def test_destination_geometry_and_decoy_home_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            self.assertEqual(
                pb_fs.probe_sibling_pstack(base / "no_such_parent" /
                                           "aemu-harness").kind,
                "absent",
            )
            reg_parent = base / "regular_parent"
            reg_parent.write_text("file", encoding="utf-8")
            self.assertEqual(
                pb_fs.probe_sibling_pstack(reg_parent / "aemu-harness").kind,
                "absent",
            )
            self.assertEqual(
                pb_fs.probe_sibling_pstack(Path(base.anchor)).kind,
                "absent",
            )

            plugins = base / "plugins"
            plugins.mkdir()
            (plugins / "pstack").mkdir()
            (plugins / "pstack" / "plugin.json").write_text(
                "{}\n",
                encoding="utf-8",
            )
            trailing = Path(f"{plugins / 'aemu-harness'}{os.sep}")
            self.assertEqual(
                pb_fs.probe_sibling_pstack(trailing).kind,
                "plugin_dir",
            )

            old_cwd = os.getcwd()
            try:
                os.chdir(base)
                self.assertEqual(
                    pb_fs.probe_sibling_pstack(
                        Path("plugins/aemu-harness")).kind,
                    "plugin_dir",
                )
            finally:
                os.chdir(old_cwd)

            if can_create_symlinks():
                real_dest = base / "elsewhere" / "aemu-harness"
                real_dest.mkdir(parents=True)
                os.symlink(real_dest, plugins / "aemu-harness")
                self.assertEqual(
                    pb_fs.probe_sibling_pstack(plugins / "aemu-harness").kind,
                    "plugin_dir",
                )

            decoy_home = base / "decoy_home"
            decoy_pstack = (decoy_home / ".gemini" / "config" / "plugins" /
                            "pstack")
            decoy_pstack.mkdir(parents=True)
            (decoy_pstack / "plugin.json").write_text(
                '{"name":"pstack"}\n',
                encoding="utf-8",
            )
            src = build_standard_reconciliation_fixture(base / "src_plugin")
            other_dest = base / "isolated" / "plugins" / "aemu-harness"
            old_home = os.environ.get("HOME")
            try:
                os.environ["HOME"] = str(decoy_home)
                report = install_harness_plugin(
                    target_dir=other_dest,
                    source_plugin_dir=src,
                    cli_command="emu-dev-cli",
                )
            finally:
                if old_home is None:
                    os.environ.pop("HOME", None)
                else:
                    os.environ["HOME"] = old_home
            self.assertTrue(report["installed"], msg=str(report))
            self.assertEqual(
                report["pstack_skills"]["effective_mode"],
                "bundle",
            )
            self.assertEqual(report["pstack_skills"]["sibling_kind"], "absent")
            self.assertTrue(
                (other_dest / "skills" / "alpha" / "SKILL.md").is_file())

    def _build_in_memory_fs(
        self,
        entries: dict[Path, FakeStatResult],
        removed: list[tuple[str, Path]],
        err_path: Path,
    ) -> pb.PluginBundleFs:

        def _lstat(p: Path) -> FakeStatResult:
            if p == err_path:
                raise PermissionError("virtual denied")
            if p not in entries:
                raise FileNotFoundError(str(p))
            return entries[p]

        def _unlink(p: Path) -> None:
            removed.append(("unlink", p))
            entries.pop(p, None)

        def _rmtree(p: Path) -> None:
            removed.append(("rmtree", p))
            entries.pop(p, None)

        def _rmdir(p: Path) -> None:
            removed.append(("rmdir", p))
            entries.pop(p, None)

        return pb.PluginBundleFs(
            lstat=_lstat,
            readlink=lambda _p: "/depot/pstack",
            read_bytes=lambda _p: b"",
            listdir=lambda p: sorted(k.name for k in entries if k.parent == p),
            unlink=_unlink,
            rmtree=_rmtree,
            rmdir=_rmdir,
            write_text=lambda _p, _t: None,
            copy2=lambda _s, _d: None,
            resolve=lambda p: p,
            mkdir=lambda _p: None,
            chmod=lambda _p, _m: None,
        )

    def test_in_memory_fs_seam_probe_and_prune_outcomes(self) -> None:
        dest = Path("/virtual/plugins/aemu-harness")
        skills = dest / "skills"
        entries: dict[Path, FakeStatResult] = {
            dest.parent / "pstack":
                FakeStatResult(st_mode=stat.S_IFLNK | 0o777),
            skills:
                FakeStatResult(st_mode=stat.S_IFDIR | 0o755),
            skills / "link_skill":
                FakeStatResult(st_mode=stat.S_IFLNK | 0o777),
            skills / "dir_skill":
                FakeStatResult(st_mode=stat.S_IFDIR | 0o755),
            skills / "file_skill":
                FakeStatResult(st_mode=stat.S_IFREG | 0o644),
        }
        removed: list[tuple[str, Path]] = []
        mem_fs = self._build_in_memory_fs(entries, removed,
                                          skills / "err_skill")

        probe = pb_fs.probe_sibling_pstack(dest, fs=mem_fs)
        self.assertEqual((probe.kind, probe.target),
                         ("symlink", "/depot/pstack"))
        self.assertEqual(
            pb_copy.prune_dest_skills(
                dest,
                (str(skills / "dir_skill"),),
                skills_root_kind="symlink",
                fs=mem_fs,
            ),
            pb_core.PruneResult(),
        )
        self.assertEqual(
            pb_copy.prune_dest_skills(
                dest,
                (),
                skills_root_kind="dir",
                fs=mem_fs,
            ),
            pb_core.PruneResult(),
        )

        res = pb_copy.prune_dest_skills(
            dest,
            (
                str(skills / "link_skill"),
                str(skills / "dir_skill"),
                str(skills / "file_skill"),
                str(skills / "missing_skill"),
                str(skills / "err_skill"),
            ),
            skills_root_kind="dir",
            fs=mem_fs,
        )
        self.assertEqual(
            res.pruned,
            (str(skills / "link_skill"), str(skills / "dir_skill")),
        )
        self.assertEqual(
            {p.code for p in res.problems},
            {"prune_non_dir_entry", "lstat_failed"},
        )
        self.assertEqual(
            removed,
            [
                ("unlink", skills / "link_skill"),
                ("rmtree", skills / "dir_skill"),
            ],
        )

    def test_prune_dest_skills_rmdir_empty_and_rmdir_error(self) -> None:
        dest = Path("/virtual/plugins/aemu-harness")
        skills = dest / "skills"
        entries: dict[Path, FakeStatResult] = {
            skills: FakeStatResult(st_mode=stat.S_IFDIR | 0o755),
            skills / "last_dir": FakeStatResult(st_mode=stat.S_IFDIR | 0o755),
        }
        removed: list[tuple[str, Path]] = []
        mem_fs = self._build_in_memory_fs(entries, removed,
                                          skills / "never_err")

        res = pb_copy.prune_dest_skills(
            dest,
            (str(skills / "last_dir"),),
            fs=mem_fs,
        )
        self.assertEqual(res.pruned, (str(skills / "last_dir"),))
        self.assertIn(("rmdir", skills), removed)

        entries[skills] = FakeStatResult(st_mode=stat.S_IFDIR | 0o755)
        entries[skills / "d2"] = FakeStatResult(st_mode=stat.S_IFDIR | 0o755)
        fail_rmdir_fs = replace(mem_fs, rmdir=make_raising(OSError("busy")))
        res_err = pb_copy.prune_dest_skills(
            dest,
            (str(skills / "d2"),),
            skills_root_kind="dir",
            fs=fail_rmdir_fs,
        )
        self.assertEqual(res_err.problems[0].code, "prune_rmdir_failed")

    def test_prune_dest_skills_enforces_root_and_child_containment(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            outside = base / "outside_target"
            (outside / "alpha").mkdir(parents=True)
            (outside / "alpha" / "secret.txt").write_text(
                "keep\n",
                encoding="utf-8",
            )
            outside_snap = snapshot_tree(outside)

            if can_create_symlinks():
                dest_sym = base / "sym" / "plugins" / "aemu-harness"
                dest_sym.mkdir(parents=True)
                os.symlink(outside, dest_sym / "skills")
                root_args: tuple[pb.EntryKind | None, ...] = (None, "dir")
                for root_arg in root_args:
                    res_sym = pb_copy.prune_dest_skills(
                        dest_sym,
                        (str(dest_sym / "skills" / "alpha"),),
                        skills_root_kind=root_arg,
                    )
                    self.assertEqual(res_sym, pb_core.PruneResult())
                self.assertEqual(
                    diff_snapshots(outside_snap, snapshot_tree(outside)),
                    [],
                )

            dest_real = base / "real" / "plugins" / "aemu-harness"
            (dest_real / "skills" / "keep_me").mkdir(parents=True)
            (dest_real / "agents").mkdir(parents=True)
            (dest_real / "agents" / "agent.md").write_text(
                "keep\n",
                encoding="utf-8",
            )
            agents_snap = snapshot_tree(dest_real / "agents")

            res_bad = pb_copy.prune_dest_skills(
                dest_real,
                (
                    str(outside),
                    str(dest_real / "skills" / ".." / "agents"),
                    str(dest_real / "skills" / "Bad-Name"),
                    str(dest_real / "skills" / "keep_me" / "nested"),
                ),
            )
            self.assertEqual(res_bad.pruned, ())
            self.assertEqual(len(res_bad.problems), 4)
            self.assertTrue(
                all(p.code == "prune_outside_skills_dir"
                    for p in res_bad.problems))
            self.assertEqual(
                diff_snapshots(outside_snap, snapshot_tree(outside)),
                [],
            )
            self.assertEqual(
                diff_snapshots(agents_snap,
                               snapshot_tree(dest_real / "agents")),
                [],
            )

    def test_owner_only_chmod_seam_installs_bundle_and_marks_scripts_0700(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = build_standard_reconciliation_fixture(
                base / "src_José_中文_🚀",
                include_unlisted=False,
            )
            cli_src = build_minimal_cli_src(base / "cli_src")
            dest = base / "x20_José_中文_🚀" / "plugins" / "aemu-harness"
            chmod_attempts: list[tuple[str, int]] = []

            def _owner_only_chmod(path: Path, mode: int) -> None:
                chmod_attempts.append((Path(path).name, mode))
                if mode not in (0o600, 0o700):
                    raise OSError(errno.EINVAL, "Invalid argument", str(path))
                os.chmod(path, mode)

            owner_only_fs = replace(pb.DEFAULT_FS, chmod=_owner_only_chmod)
            rep = install_harness_plugin(
                target_dir=dest,
                source_plugin_dir=src,
                cli_command="emu-dev-cli",
                cli_src_dir=cli_src,
                pstack_skills="bundle",
                fs=owner_only_fs,
            )
            self.assertTrue(rep["installed"], msg=str(rep))
            self.assertEqual(rep["pstack_skills"]["problems"], [])
            self.assertTrue(
                (dest / "sidecars" / "aemu_harness_ui" /
                 "web_security.py").is_file())
            self.assertEqual(
                chmod_attempts,
                [
                    ("server.py", 0o755),
                    ("server.py", 0o700),
                    ("server.py", 0o755),
                    ("server.py", 0o700),
                ],
            )
            if os.name == "posix":
                for sidecar_id in ("aemu_harness_ui", "aemu_gerrit_ui"):
                    script = dest / "sidecars" / sidecar_id / "server.py"
                    self.assertEqual(
                        stat.S_IMODE(os.lstat(script).st_mode),
                        0o700,
                    )
            st = get_harness_plugin_status(
                target_dir=dest,
                source_plugin_dir=src,
                cli_src_dir=cli_src,
                fs=owner_only_fs,
            )
            self.assertEqual(st["refresh_due"], pb.REFRESH_NOT_DUE)


if __name__ == "__main__":
    unittest.main()
