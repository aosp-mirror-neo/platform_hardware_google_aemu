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
"""Tests for layout, snapshot loader, reftable fallback, and merge-base."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
from types import MappingProxyType
import unittest
from unittest import mock

from core.git import ProdGitService
from core.process import FakeProcessRunner
from lib import git_ref_snapshot as grs
from lib.git_primitives import GitRefSnapshotError
from lib.git_ref_snapshot import (
    list_ahead_branches,
    lookup_gerrit_project_name,
    resolve_remote_target_merge_base,
)
from lib.git_snapshot_loader import GitRefSnapshot, load_git_ref_snapshot
from lib.git_worktree_layout import (
    REFTABLE_INVALID_HEAD_MARKER,
    discover_layout_with_config,
    discover_worktree_layout,
    parse_packed_refs_text,
    parse_packed_refs_with_peeled,
    read_head_raw,
    read_packed_refs_file,
    recover_worktree_root,
    resolve_gitdir_backref,
    resolve_symref_chain,
    scan_loose_refs,
)
from lib.repo_manifest import load_repo_manifest_snapshot
from lib.repo_manifest_xml import RepoDefault, RepoManifestSnapshot, RepoProject
from testlib.git_repo import TempGitRepo

SHA1_A = "a" * 40
SHA1_B = "b" * 40
SHA1_C = "c" * 40


def _make_repo_ws(ws: Path, *, manifest_xml: str | None = None) -> Path:
    repo = ws / ".repo"
    (repo / "manifests").mkdir(parents=True, exist_ok=True)
    if manifest_xml is not None:
        (repo / "manifest.xml").write_text(manifest_xml, encoding="utf-8")
    return ws


class GitWorktreeSnapshotTest(unittest.TestCase):
    """Tests `GitWorktreeLayout`, `packed-refs`, loose shadows, and errors."""

    def test_packed_refs_loose_precedence_detached_and_relative_worktree(
        self,) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp) / "主库_café_🚀"
            with TempGitRepo(repo_dir, ref_format="files") as repo:
                c1 = repo.head_sha()
                repo.create_branch("café/feature-🚀", checkout=True)
                c2 = repo.commit_file("f.txt", "v2\n",
                                      "c2\n\nBug: 1\nTest: N/A")
                repo.write_packed_refs(
                    {
                        "refs/heads/shadow": SHA1_A,
                        "refs/heads/packed-only": c1,
                        "refs/tags/v1": SHA1_B,
                        "refs/heads/café/feature-🚀": c1,
                    },
                    peeled={"refs/tags/v1": c1})
                repo.write_loose_ref("refs/heads/shadow", c2)
                repo.write_loose_ref("refs/remotes/m/emu-main-next",
                                     "ref: refs/heads/shadow")
                repo.write_loose_ref("refs/heads/cyc_a",
                                     "ref: refs/heads/cyc_b")
                repo.write_loose_ref("refs/heads/cyc_b",
                                     "ref: refs/heads/cyc_a")
                lock = (repo.resolve_common_dir() / "refs" / "heads" /
                        "skip.lock")
                lock.write_text(SHA1_C + "\n", encoding="utf-8")

                wt_path = repo.add_worktree(Path(tmp) / "wt_café",
                                            start_point=c1,
                                            detach=True,
                                            relative_gitdir=True)
                self.assertTrue((wt_path / ".git").read_text(
                    encoding="utf-8").startswith("gitdir: .."))

                snap = GitRefSnapshot.from_repo(wt_path / "initial.txt")
                self.assertEqual(snap.layout.ref_storage_format, "files")
                self.assertTrue(snap.layout.is_linked_worktree)
                self.assertEqual(snap.layout.commondir,
                                 repo.resolve_common_dir())
                self.assertTrue(snap.is_detached)
                self.assertFalse(snap.is_unborn)
                self.assertEqual(snap.head_oid, c1)
                self.assertIsNone(snap.head_branch)
                self.assertIsInstance(snap.heads, MappingProxyType)
                self.assertIs(snap.heads, snap.heads)
                self.assertIsInstance(snap.remotes, MappingProxyType)
                self.assertEqual(snap.heads["shadow"], c2)
                self.assertIn("refs/heads/shadow", snap.loose_refs)
                self.assertEqual(snap.packed_refs["refs/heads/shadow"], SHA1_A)
                self.assertEqual(snap.peeled_tags["refs/tags/v1"], c1)
                self.assertEqual(snap.heads["packed-only"], c1)
                self.assertEqual(snap.heads["café/feature-🚀"], c2)
                self.assertEqual(snap.remotes["m/emu-main-next"], c2)
                self.assertIsNone(snap.resolve_ref("refs/heads/cyc_a"))
                self.assertIsNone(snap.resolve_ref(""))
                self.assertEqual(snap.resolve_ref("HEAD"), c1)
                self.assertEqual(snap.resolve_ref(SHA1_C.upper()), SHA1_C)
                self.assertEqual(snap.resolve_ref("shadow"), c2)
                self.assertIsNone(snap.resolve_ref("nonexistent"))
                self.assertNotIn("skip.lock", snap.heads)
                self.assertTrue(
                    any(b == "shadow" for b, _ in snap.iter_local_branches()))

                repo.write_loose_ref("refs/tags/v1", c2)
                self.assertNotIn("refs/tags/v1",
                                 load_git_ref_snapshot(wt_path).peeled_tags)

                wt_pin = snap.layout.gitdir / "refs" / "worktree" / "pin"
                wt_pin.parent.mkdir(parents=True, exist_ok=True)
                wt_pin.write_text(c2 + "\n", encoding="utf-8")
                self.assertEqual(
                    load_git_ref_snapshot(wt_path).resolve_ref(
                        "refs/worktree/pin"), c2)

                main_snap = load_git_ref_snapshot(repo.path)
                self.assertFalse(main_snap.layout.is_linked_worktree)
                self.assertFalse(main_snap.is_detached)
                self.assertEqual(main_snap.head_branch, "café/feature-🚀")
                self.assertEqual(main_snap.head_oid, c2)

                self.assertTrue(repo.delete_loose_ref("refs/heads/shadow"))
                self.assertFalse(repo.delete_loose_ref("refs/heads/shadow"))
                with self.assertRaises(ValueError):
                    repo.write_loose_ref("bad/../ref", c1)
                repo.pack_refs()
                repo.detach_head(c1)
                self.assertEqual(load_git_ref_snapshot(repo.path).head_oid, c1)

    def test_main_worktree_reads_config_worktree_when_enabled(self) -> None:
        with TempGitRepo(ref_format="files") as repo:
            repo.set_config("core.repositoryformatversion", "1")
            repo.set_config("extensions.worktreeConfig", "true")
            wt_cfg = repo.resolve_git_dir() / "config.worktree"
            wt_cfg.write_text(
                '[remote "wt"]\n\turl = https://wt.example/proj\n',
                encoding="utf-8")
            _, cfg, _ = discover_layout_with_config(repo.path)
            self.assertIn("wt", cfg.remotes)
            self.assertEqual(
                lookup_gerrit_project_name(repo.path, remote_name="wt"), "proj")

    def test_unborn_bare_and_layout_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            unborn = TempGitRepo(root / "unborn", ref_format="files")
            self.addCleanup(unborn.cleanup)
            unborn.init(initial_commit_msg=None, initial_branch="main")
            u_snap = load_git_ref_snapshot(unborn.path)
            self.assertTrue(u_snap.is_unborn)
            self.assertEqual(u_snap.head_branch, "main")
            self.assertIsNone(u_snap.head_oid)

            bare = root / "bare.git"
            (bare / "objects").mkdir(parents=True)
            (bare / "refs" / "heads").mkdir(parents=True)
            (bare / "HEAD").write_text("ref: refs/heads/main\n",
                                       encoding="utf-8")
            (bare / "refs" / "heads" / "main").write_text(SHA1_A + "\n",
                                                          encoding="utf-8")
            self.assertTrue(discover_worktree_layout(bare).is_bare)
            self.assertIsNone(discover_worktree_layout(bare).worktree_root)

            not_repo = root / "not_repo"
            not_repo.mkdir()
            with self.assertRaises(GitRefSnapshotError) as nr:
                discover_worktree_layout(not_repo)
            self.assertEqual(nr.exception.error_code, "NOT_A_GIT_REPO")
            with self.assertRaises(GitRefSnapshotError) as nul:
                discover_worktree_layout("bad\x00path")
            self.assertEqual(nul.exception.error_code, "NOT_A_GIT_REPO")

            for idx, bad_dot_git in enumerate(
                ("garbage", "gitdir: ", "gitdir: ./missing", "gitdir: a\x00b")):
                with self.subTest(bad_dot_git=bad_dot_git):
                    d = root / f"bad_dot_{idx}"
                    d.mkdir()
                    (d / ".git").write_text(bad_dot_git, encoding="utf-8")
                    with self.assertRaises(GitRefSnapshotError) as err:
                        discover_worktree_layout(d)
                    self.assertEqual(err.exception.error_code,
                                     "INVALID_GIT_LAYOUT")

            bad_cd = root / "bad_cd"
            (bad_cd / ".git").mkdir(parents=True)
            for content in ("   ", "./no_such_dir", "a\x00b"):
                (bad_cd / ".git" / "commondir").write_text(content,
                                                           encoding="utf-8")
                with self.assertRaises(GitRefSnapshotError) as err:
                    discover_worktree_layout(bad_cd)
                self.assertEqual(err.exception.error_code, "INVALID_GIT_LAYOUT")

            bad_head = root / "bad_head"
            (bad_head / ".git" / "refs").mkdir(parents=True)
            with self.assertRaises(GitRefSnapshotError) as miss_h:
                read_head_raw(bad_head / ".git")
            self.assertEqual(miss_h.exception.error_code, "MALFORMED_HEAD")
            (bad_head / ".git" / "HEAD").write_bytes(b"\xff\xfe")
            with self.assertRaises(GitRefSnapshotError) as bad_u:
                read_head_raw(bad_head / ".git")
            self.assertEqual(bad_u.exception.error_code, "MALFORMED_HEAD")
            (bad_head / ".git" / "HEAD").write_text("ref:  \n",
                                                    encoding="utf-8")
            with self.assertRaises(GitRefSnapshotError) as empty_h:
                load_git_ref_snapshot(bad_head)
            self.assertEqual(empty_h.exception.error_code, "MALFORMED_HEAD")
            (bad_head / ".git" / "HEAD").write_text("not-a-sha\n",
                                                    encoding="utf-8")
            with self.assertRaises(GitRefSnapshotError) as bad_h:
                load_git_ref_snapshot(bad_head)
            self.assertEqual(bad_h.exception.error_code, "MALFORMED_HEAD")
            (bad_head / ".git" / "HEAD").write_text("   ", encoding="utf-8")
            with self.assertRaises(GitRefSnapshotError) as blank_h:
                load_git_ref_snapshot(bad_head)
            self.assertEqual(blank_h.exception.error_code, "MALFORMED_HEAD")

    def test_packed_refs_and_loose_ref_defensive_caps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            refs, peeled = parse_packed_refs_with_peeled(
                f"# c\n{SHA1_A} refs/tags/t1\n^{SHA1_B}\n"
                f"badline\nnotoid refs/heads/no\n^{SHA1_C}\n"
                f"{SHA1_C} refs/heads/ok\n")
            self.assertEqual(refs, {
                "refs/tags/t1": SHA1_A,
                "refs/heads/ok": SHA1_C
            })
            self.assertEqual(peeled, {"refs/tags/t1": SHA1_B})
            self.assertEqual(parse_packed_refs_text(f"{SHA1_A} refs/heads/a\n"),
                             {"refs/heads/a": SHA1_A})

            packed = root / "packed-refs"
            packed.write_text(f"{SHA1_A} refs/heads/a\n", encoding="utf-8")
            with self.assertRaises(GitRefSnapshotError) as too_big:
                read_packed_refs_file(packed, max_bytes=4)
            self.assertEqual(too_big.exception.error_code,
                             "PACKED_REFS_TOO_LARGE")

            orig_open = Path.open

            def _fail_packed(self_path: Path, *args, **kwargs):
                if self_path == packed:
                    raise OSError("boom")
                return orig_open(self_path, *args, **kwargs)

            with mock.patch.object(Path, "open", _fail_packed):
                with self.assertRaises(GitRefSnapshotError) as io_err:
                    read_packed_refs_file(packed)
                self.assertEqual(io_err.exception.error_code,
                                 "PACKED_REFS_READ_ERROR")

            rdir = root / "refs" / "heads"
            rdir.mkdir(parents=True)
            (rdir / "binary").write_bytes(b"\xff\xfe\x00")
            (rdir / "huge").write_text("x" * 64, encoding="utf-8")
            outside = root / "outside_ref"
            outside.write_text(SHA1_A + "\n", encoding="utf-8")
            os.symlink(outside, rdir / "escape_link")
            (rdir / "sym").write_text("ref: refs/heads/target\n",
                                      encoding="utf-8")
            direct: dict[str, str] = {}
            syms: dict[str, str] = {}
            peeled_m = {"refs/heads/sym": SHA1_A}
            scan_loose_refs(root / "refs",
                            direct_refs=direct,
                            symbolic_refs=syms,
                            loose_names=set(),
                            peeled_tags=peeled_m,
                            max_ref_bytes=48)
            self.assertEqual(direct, {})
            self.assertEqual(syms, {"refs/heads/sym": "refs/heads/target"})
            self.assertEqual(peeled_m, {})

            deep = {f"r{i}": f"r{i + 1}" for i in range(25)}
            self.assertIsNone(resolve_symref_chain("r0", {"r25": SHA1_A}, deep))
            scan_loose_refs(root / "missing_refs",
                            direct_refs={},
                            symbolic_refs={},
                            loose_names=set())

    def test_simulated_reftable_markers_trigger_for_each_ref(self) -> None:
        for mode in ("dir", "extension", "invalid_head"):
            with self.subTest(mode=mode):
                with TempGitRepo(ref_format="files") as repo:
                    if mode == "extension":
                        cfg = repo.resolve_common_dir() / "config"
                        cfg.write_text("[core]\n\tbare = false\n",
                                       encoding="utf-8")
                    repo.simulate_reftable_marker(mode=mode)
                    layout = discover_worktree_layout(repo.path)
                    self.assertEqual(layout.ref_storage_format, "reftable")
                    fake = FakeProcessRunner()
                    fake.queue_response(stdout=(
                        f"refs/heads/main\t{SHA1_A}\t\t\n"
                        f"refs/heads/café-🚀\t{SHA1_B}\t\t\n"
                        f"refs/tags/v1\t{SHA1_C}\t\t{SHA1_A}\n"
                        f"refs/remotes/m/emu\t{SHA1_A}\trefs/heads/main\t\n"
                        "\n\tbad\t\n"))
                    fake.queue_response(stdout="refs/heads/main\n")
                    snap = load_git_ref_snapshot(repo.path, runner=fake)
                    self.assertTrue(snap.used_for_each_ref_fallback)
                    self.assertEqual(snap.head_branch, "main")
                    self.assertEqual(snap.head_oid, SHA1_A)
                    self.assertEqual(snap.heads["café-🚀"], SHA1_B)
                    self.assertEqual(snap.peeled_tags["refs/tags/v1"], SHA1_A)
                    self.assertEqual(snap.symbolic_refs["refs/remotes/m/emu"],
                                     "refs/heads/main")
                    self.assertIn("for-each-ref", fake.calls[0].args)

                    fake_det = FakeProcessRunner()
                    fake_det.queue_response(
                        stdout=f"refs/heads/main\t{SHA1_A}\t\t\n")
                    fake_det.queue_response(returncode=1, stdout="")
                    fake_det.queue_response(returncode=0, stdout=SHA1_B + "\n")
                    det = load_git_ref_snapshot(repo.path, runner=fake_det)
                    self.assertTrue(det.is_detached)
                    self.assertEqual(det.head_oid, SHA1_B)

                    fake_err = FakeProcessRunner()
                    fake_err.queue_response(returncode=128, stderr="boom")
                    with self.assertRaises(GitRefSnapshotError) as e1:
                        load_git_ref_snapshot(repo.path, runner=fake_err)
                    self.assertEqual(e1.exception.error_code,
                                     "FOR_EACH_REF_FAILED")

                    fake_h = FakeProcessRunner()
                    fake_h.queue_response(stdout="")
                    fake_h.queue_response(returncode=1)
                    fake_h.queue_response(returncode=1, stdout="")
                    with self.assertRaises(GitRefSnapshotError) as e2:
                        load_git_ref_snapshot(repo.path, runner=fake_h)
                    self.assertEqual(e2.exception.error_code, "MALFORMED_HEAD")

        with TempGitRepo(ref_format="files") as repo:
            with self.assertRaises(ValueError):
                repo.simulate_reftable_marker(
                    mode="bad")  # type: ignore[arg-type]

    def test_real_native_reftable_repo_and_tier_a(self) -> None:
        if not TempGitRepo.supports_reftable():
            self.skipTest("Installed git lacks --ref-format=reftable")
        with tempfile.TemporaryDirectory() as tmp:
            probe = TempGitRepo(Path(tmp) / "rt")
            self.addCleanup(probe.cleanup)
            probe.init(initial_branch="main",
                       ref_format="reftable",
                       initial_commit_msg="init\n\nBug: 1\nTest: N/A")
            c1 = probe.head_sha()
            probe.set_config("remote.goog.url",
                             "sso://googleplex-android/platform/rt")
            probe.set_config("remote.goog.fetch",
                             "+refs/heads/*:refs/remotes/goog/*")
            probe.update_ref("refs/remotes/goog/studio-main", c1)
            probe.create_branch("café-🚀", checkout=True)
            c2 = probe.commit_file("u.txt", "1\n", "c2\n\nBug: 1\nTest: N/A")
            snap = load_git_ref_snapshot(probe.path)
            self.assertEqual(snap.layout.ref_storage_format, "reftable")
            self.assertTrue(snap.used_for_each_ref_fallback)
            self.assertEqual((probe.resolve_git_dir() /
                              "HEAD").read_text(encoding="utf-8").strip(),
                             REFTABLE_INVALID_HEAD_MARKER)
            self.assertEqual(snap.head_branch, "café-🚀")
            self.assertEqual(snap.head_oid, c2)
            res = resolve_remote_target_merge_base(snap, "goog",
                                                   "refs/for/studio-main",
                                                   "HEAD")
            self.assertEqual(res.resolution_tier, "remote_tracking")
            self.assertEqual(res.commit_range, f"{c1}..{c2}")
            wt = probe.add_worktree(branch="wt-br",
                                    start_point=c1,
                                    relative_gitdir=True)
            self.assertEqual(probe.resolve_common_dir(),
                             load_git_ref_snapshot(wt).layout.commondir)
            probe.detach_head(c1)
            self.assertTrue(load_git_ref_snapshot(probe.path).is_detached)

    def test_temp_git_repo_old_git_fallback_and_gitfile_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake = FakeProcessRunner()
            fake.queue_response(returncode=129,
                                stderr="error: unknown option `ref-format'")
            fake.queue_response(returncode=0)
            fake.queue_response(returncode=0)
            fake.queue_response(returncode=0)
            svc = ProdGitService(process_runner=fake)
            old = TempGitRepo(root / "old", git_service=svc, ref_format="files")
            old.init(initial_commit_msg=None, initial_branch="main")
            self.assertEqual(fake.calls[1].args, ("git", "init", "-b", "main"))

            fake_err = FakeProcessRunner()
            fake_err.queue_response(returncode=128, stderr="permission denied")
            with self.assertRaises(Exception):
                TempGitRepo(
                    root / "bad_init",
                    git_service=ProdGitService(process_runner=fake_err),
                    ref_format="files",
                ).init(initial_commit_msg=None)

            with TempGitRepo(ref_format="files") as r_helpers:
                r_helpers.set_config("remote.m.url", "https://a.example/x")
                r_helpers.set_config("remote.m.url",
                                     "https://b.example/y",
                                     add=True)
                wt1 = r_helpers.add_worktree(branch="auto_1",
                                             relative_gitdir=True)
                wt2 = r_helpers.add_worktree(branch="auto_2")
                self.assertEqual(
                    TempGitRepo(wt1).resolve_common_dir(),
                    r_helpers.resolve_git_dir())
                self.assertNotEqual(wt1, wt2)
                r_helpers.set_symbolic_ref("refs/remotes/m/sym",
                                           "refs/heads/auto_1")
                s_h = load_git_ref_snapshot(r_helpers.path)
                self.assertEqual(s_h.symbolic_refs.get("refs/remotes/m/sym"),
                                 "refs/heads/auto_1")

            bad_empty = root / "empty_gitfile"
            bad_empty.mkdir()
            (bad_empty / ".git").write_text("", encoding="utf-8")
            with self.assertRaises(ValueError):
                TempGitRepo(bad_empty).resolve_git_dir()
            (bad_empty / ".git").write_text("bad\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                TempGitRepo(bad_empty).resolve_git_dir()

            no_git = root / "no_git"
            no_git.mkdir()
            with self.assertRaises(FileNotFoundError):
                TempGitRepo(no_git).resolve_git_dir()


class ResolveRemoteTargetMergeBaseTest(unittest.TestCase):
    """Tests two-tier merge-base resolution, tag peeling, & `list_ahead`."""

    def test_tier_a_remote_tracking_tags_and_option_guard(self) -> None:
        with TempGitRepo(ref_format="files") as repo:
            repo.set_config("remote.goog.url",
                            "sso://googleplex-android/platform/aemu")
            repo.set_config("remote.goog.fetch",
                            "+refs/heads/*:refs/remotes/goog/*")
            repo.set_config("remote.goog.projectname", "platform/aemu")
            repo.set_config("url.rpc://googleplex-android/.insteadOf",
                            "sso://googleplex-android/")
            base_sha = repo.head_sha()
            repo.update_ref("refs/remotes/goog/studio-main", base_sha)
            repo.create_branch("feat", checkout=True)
            c2 = repo.commit_file("a.txt", "1\n", "c2\n\nBug: 1\nTest: N/A")
            c3 = repo.commit_file("b.txt", "2\n", "c3\n\nBug: 1\nTest: N/A")
            repo.git.run_git(
                ["tag", "-a", "v_annot", "-m", "annotated tag", c2],
                cwd=repo.path,
                check=True)
            repo.create_branch("fake-up", start_point=c2)
            repo.set_config("branch.feat.remote", "goog")
            repo.set_config("branch.feat.merge", "refs/heads/fake-up")

            snap = load_git_ref_snapshot(repo.path)
            r1 = resolve_remote_target_merge_base(
                snap, "goog", "refs/for/refs/heads/studio-main%topic=t",
                "+HEAD")
            self.assertEqual(r1.resolution_tier, "remote_tracking")
            self.assertEqual(r1.remote_name, "goog")
            self.assertEqual(r1.target_branch, "studio-main")
            self.assertEqual(r1.target_ref_name,
                             "refs/remotes/goog/studio-main")
            self.assertEqual(r1.merge_base_oid, base_sha)
            self.assertEqual(r1.src_oid, c3)
            self.assertEqual(r1.commit_range, f"{base_sha}..{c3}")
            self.assertEqual(r1.push_options, ("topic=t",))
            self.assertTrue(r1.is_forced_src)

            rt_loose = resolve_remote_target_merge_base(snap, "goog",
                                                        "refs/for/studio-main",
                                                        "v_annot")
            self.assertEqual(rt_loose.src_oid, c2)
            repo.pack_refs()
            snap_packed = load_git_ref_snapshot(repo.path)
            rt_packed = resolve_remote_target_merge_base(
                snap_packed, "goog", "refs/for/studio-main",
                "refs/tags/v_annot")
            self.assertEqual(rt_packed.src_oid, c2)

            r_oid = resolve_remote_target_merge_base(snap, "goog",
                                                     "refs/for/studio-main", c2)
            self.assertEqual(r_oid.src_oid, c2)
            with self.assertRaises(GitRefSnapshotError) as bogus_oid:
                resolve_remote_target_merge_base(snap, "goog",
                                                 "refs/for/studio-main", SHA1_C)
            self.assertEqual(bogus_oid.exception.error_code, "INVALID_SRC_REV")

            r2 = resolve_remote_target_merge_base(
                snap,
                "rpc://googleplex-android/platform/aemu.git",
                None,
                "HEAD~1",
                dest_branch="refs/heads/studio-main")
            self.assertEqual(r2.remote_name, "goog")
            self.assertEqual(r2.src_oid, c2)

            repo.write_loose_ref("refs/remotes/goog/evil-branch",
                                 "ref: refs/heads/feat")
            snap_evil = load_git_ref_snapshot(repo.path)
            with self.assertRaises(GitRefSnapshotError) as e_evil:
                resolve_remote_target_merge_base(snap_evil, "goog",
                                                 "refs/for/evil-branch", "HEAD")
            self.assertEqual(e_evil.exception.error_code,
                             "REMOTE_TARGET_NOT_FOUND")

            for bad_src in ("", "^HEAD", "+", "-all", "--verify", "+--all",
                            "refs/heads/does_not_exist"):
                with self.subTest(bad_src=bad_src):
                    with self.assertRaises(GitRefSnapshotError) as err:
                        resolve_remote_target_merge_base(
                            snap, "goog", "refs/for/studio-main", bad_src)
                    self.assertEqual(err.exception.error_code,
                                     "INVALID_SRC_REV")

            for bad_rem in (".", ".git", "sub/.."):
                with self.subTest(bad_rem=bad_rem):
                    repo.set_config("branch.feat.remote", bad_rem)
                    with self.assertRaises(GitRefSnapshotError) as e_dot:
                        resolve_remote_target_merge_base(
                            load_git_ref_snapshot(repo.path), None,
                            "refs/for/studio-main", "feat")
                    self.assertEqual(e_dot.exception.error_code,
                                     "SELF_REMOTE_REJECTED")

    def test_list_ahead_branches_per_branch_remote_and_rev_list_error(
        self,) -> None:
        with TempGitRepo(ref_format="files") as repo:
            repo.git.run_git(["branch", "-M", "main"],
                             cwd=repo.path,
                             check=True)
            repo.set_config("remote.goog.url",
                            "sso://googleplex-android/platform/aemu")
            repo.set_config("remote.alt.url",
                            "sso://googleplex-android/platform/alt")
            repo.set_config("branch.main.remote", "goog")
            base_sha = repo.head_sha()
            repo.update_ref("refs/remotes/goog/studio-main", base_sha)
            repo.update_ref("refs/remotes/alt/studio-main", base_sha)
            repo.create_branch("on_goog", checkout=True)
            c2 = repo.commit_file("a.txt", "1\n", "c2\n\nBug: 1\nTest: N/A")
            repo.set_config("branch.on_goog.remote", "goog")
            repo.create_branch("on_alt", start_point=c2)
            repo.set_config("branch.on_alt.remote", "alt")

            snap = load_git_ref_snapshot(repo.path)
            ahead = list_ahead_branches(snap, dest_branch="studio-main")
            by_branch = {a.branch_name: a for a in ahead}
            self.assertEqual(by_branch["on_goog"].resolution.remote_name,
                             "goog")
            self.assertEqual(by_branch["on_alt"].resolution.remote_name, "alt")
            self.assertEqual(by_branch["on_alt"].ahead_count, 1)

            fake = FakeProcessRunner()
            fake.queue_response(stdout=base_sha + "\n")
            fake.queue_response(stdout=base_sha + "\n")
            fake.queue_response(returncode=128, stderr="corrupt odb")
            with self.assertRaises(GitRefSnapshotError) as rl_err:
                list_ahead_branches(snap,
                                    remote_spec="goog",
                                    dest_branch="studio-main",
                                    runner=fake)
            self.assertEqual(rl_err.exception.error_code, "REV_LIST_FAILED")

    def test_lookup_gerrit_project_name_remote_rules(self) -> None:
        with TempGitRepo(ref_format="files") as repo:
            repo.set_config("remote.goog.url", "alias://platform/aemu")
            repo.set_config("remote.goog.projectname", "   ")
            repo.set_config("url.https://code.example/.insteadOf", "alias://")
            repo.set_config("remote.localf.url", "file:///tmp/local")
            self.assertEqual(lookup_gerrit_project_name(repo.path),
                             "platform/aemu")
            self.assertIsNone(
                lookup_gerrit_project_name(repo.path, remote_name="missing"))
            self.assertIsNone(
                lookup_gerrit_project_name(repo.path, remote_name="localf"))
            repo.set_config("remote.goog.projectname", "platform/override")
            self.assertEqual(
                lookup_gerrit_project_name(repo.path, remote_name="goog"),
                "platform/override")

    def test_tier_b_manifest_alias_stale_m_ref_and_multi_hop_symref(
        self,) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            proj_dir = ws / "hardware" / "google" / "aemu"
            proj_git = (ws / ".repo" / "projects" / "hardware" / "google" /
                        "aemu.git")
            proj_git.parent.mkdir(parents=True, exist_ok=True)
            with TempGitRepo(proj_dir, ref_format="files") as repo:
                c1 = repo.head_sha()
                repo.set_config("remote.goog-alias.url",
                                "sso://googleplex-android/platform/aemu")
                repo.set_config("remote.goog-alias.fetch",
                                "+refs/heads/*:refs/remotes/goog-alias/*")
                repo.create_branch("work", checkout=True)
                c2 = repo.commit_file("w.txt", "hi\n",
                                      "c2\n\nBug: 1\nTest: N/A")
                (proj_dir / ".git").rename(proj_git)
                os.symlink(proj_git, proj_dir / ".git")

                _make_repo_ws(
                    ws,
                    manifest_xml='<manifest><include name="default.xml"/>'
                    "</manifest>")
                (ws / ".repo" / "manifests" / "default.xml").write_text(
                    f'<manifest>'
                    f'<remote name="goog" fetch=".." alias="goog-alias"/>'
                    f'<default remote="goog" revision="main"/>'
                    f'<project name="platform/hardware/google/aemu" '
                    f'path="hardware/google/aemu" revision="{c1}" '
                    f'upstream="studio-main"/>'
                    f'</manifest>',
                    encoding="utf-8")
                (ws / ".repo" / "manifests.git").mkdir(parents=True)
                (ws / ".repo" / "manifests.git" / "config").write_text(
                    '[branch "default"]\n\tmerge = refs/heads/emu-main-next\n',
                    encoding="utf-8")

                ext_wt = repo.add_worktree(Path(tmp) / "outside_wt",
                                           branch="wt-work",
                                           start_point=c2)
                self.assertEqual(lookup_gerrit_project_name(ext_wt),
                                 "platform/hardware/google/aemu")

                m_path = proj_git / "refs" / "remotes" / "m" / "emu-main-next"
                m_path.parent.mkdir(parents=True, exist_ok=True)
                m_path.write_text(c1 + "\n", encoding="utf-8")
                snap = load_git_ref_snapshot(ext_wt)
                res_alias = resolve_remote_target_merge_base(
                    snap, None, "refs/for/studio-main", "HEAD")
                self.assertEqual(res_alias.remote_name, "goog-alias")
                self.assertEqual(res_alias.resolution_tier, "manifest_m_ref")
                self.assertEqual(res_alias.merge_base_oid, c1)

                m_path.write_text(c2 + "\n", encoding="utf-8")
                res_stale = resolve_remote_target_merge_base(
                    load_git_ref_snapshot(ext_wt), "goog-alias",
                    "refs/for/studio-main", "HEAD")
                self.assertEqual(res_stale.resolution_tier,
                                 "manifest_pinned_revision")
                self.assertEqual(res_stale.remote_target_oid, c1)

                hop = proj_git / "refs" / "remotes" / "goog-alias" / "tmp"
                hop.parent.mkdir(parents=True, exist_ok=True)
                hop.write_text("ref: refs/heads/work\n", encoding="utf-8")
                m_path.write_text("ref: refs/remotes/goog-alias/tmp\n",
                                  encoding="utf-8")
                res_hop_esc = resolve_remote_target_merge_base(
                    load_git_ref_snapshot(ext_wt), "goog-alias",
                    "refs/for/studio-main", "HEAD")
                self.assertEqual(res_hop_esc.resolution_tier,
                                 "manifest_pinned_revision")

                with self.assertRaises(GitRefSnapshotError) as wb:
                    resolve_remote_target_merge_base(snap, "goog-alias",
                                                     "refs/for/other-branch",
                                                     "HEAD")
                self.assertEqual(wb.exception.error_code,
                                 "REMOTE_TARGET_NOT_FOUND")
                with self.assertRaises(GitRefSnapshotError) as wr:
                    resolve_remote_target_merge_base(snap,
                                                     "https://other.example/x",
                                                     "refs/for/studio-main",
                                                     "HEAD")
                self.assertEqual(wr.exception.error_code,
                                 "REMOTE_TARGET_NOT_FOUND")

                no_rem_proj = RepoProject(name="p",
                                          path="hardware/google/aemu",
                                          revision=c1)
                with self.assertRaises(GitRefSnapshotError) as nr_err:
                    resolve_remote_target_merge_base(
                        snap,
                        "goog-alias",
                        None,
                        "HEAD",
                        manifest_project=no_rem_proj)
                self.assertEqual(nr_err.exception.error_code,
                                 "REMOTE_TARGET_NOT_FOUND")

                miss_pin = RepoProject(name="p",
                                       path="hardware/google/aemu",
                                       remote="goog-alias",
                                       revision=SHA1_C)
                with self.assertRaises(GitRefSnapshotError) as mp:
                    resolve_remote_target_merge_base(snap,
                                                     "goog-alias",
                                                     None,
                                                     "HEAD",
                                                     manifest_project=miss_pin)
                self.assertEqual(mp.exception.error_code,
                                 "PINNED_REVISION_NOT_FOUND")

                m_path.write_text("ref: refs/remotes/goog-alias/studio-main\n",
                                  encoding="utf-8")
                msnap = load_repo_manifest_snapshot(ws)
                unpinned_proj = RepoProject(
                    name="platform/hardware/google/aemu",
                    path="hardware/google/aemu",
                    remote="goog",
                    upstream="studio-main")
                snap_branch = load_git_ref_snapshot(ext_wt)
                with self.assertRaises(GitRefSnapshotError) as unp:
                    resolve_remote_target_merge_base(
                        snap_branch,
                        "goog-alias",
                        "refs/for/studio-main",
                        "HEAD",
                        manifest_snapshot=msnap,
                        manifest_project=unpinned_proj)
                self.assertEqual(unp.exception.error_code,
                                 "REMOTE_TARGET_NOT_FOUND")

                fake_mb = FakeProcessRunner()
                fake_mb.queue_response(returncode=1, stderr="unrelated")
                with self.assertRaises(GitRefSnapshotError) as mb:
                    resolve_remote_target_merge_base(snap,
                                                     "goog-alias",
                                                     "refs/for/studio-main",
                                                     "HEAD",
                                                     runner=fake_mb)
                self.assertEqual(mb.exception.error_code,
                                 "MERGE_BASE_NOT_FOUND")

    def test_external_worktree_whose_commondir_is_real_dot_git(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = _make_repo_ws(
                root / "ws",
                manifest_xml='<manifest><remote name="goog" fetch=".."/>'
                '<default remote="goog" revision="main"/>'
                '<project name="platform/direct" path="proj/direct" '
                'revision="studio-main"/></manifest>')
            with TempGitRepo(ws / "proj" / "direct", ref_format="files") as r:
                ext_wt = r.add_worktree(root / "ext_wt", branch="ext_b")
                self.assertEqual(lookup_gerrit_project_name(ext_wt),
                                 "platform/direct")
                msnap = load_repo_manifest_snapshot(ws)
                self.assertEqual(
                    lookup_gerrit_project_name(ext_wt, manifest_snapshot=msnap),
                    "platform/direct")
                self.assertEqual(
                    lookup_gerrit_project_name(r.path, manifest_snapshot=msnap),
                    "platform/direct")
                m_empty = RepoManifestSnapshot(workspace_root=ws,
                                               manifest_files=(),
                                               remotes={},
                                               default=RepoDefault(),
                                               projects={})
                self.assertIsNone(
                    lookup_gerrit_project_name(ext_wt,
                                               manifest_snapshot=m_empty))

            ws_repo = _make_repo_ws(
                root / "ws_repo",
                manifest_xml='<manifest><remote name="goog" fetch=".."/>'
                '<project name="platform/via-proj" path="p/sub" '
                'remote="goog" revision="refs/tags/v1.0"/></manifest>')
            proj_git = ws_repo / ".repo" / "projects" / "p" / "sub.git"
            proj_git.parent.mkdir(parents=True)
            with TempGitRepo(ws_repo / "p" / "sub",
                             ref_format="files") as r_tag:
                c_tag = r_tag.head_sha()
                (ws_repo / "p" / "sub" / ".git").rename(proj_git)
                (ws_repo / "p" / "sub" / ".git").write_text(
                    f"gitdir: {proj_git}\n", encoding="utf-8")
                ext_tag = r_tag.add_worktree(root / "ext_tag", branch="tbr")
                r_tag.set_config("remote.goog.url",
                                 "https://code.example/p/sub")
                r_tag.set_config("remote.goog.fetch", "^refs/heads/excluded")
                msnap_tag = load_repo_manifest_snapshot(ws_repo)
                self.assertEqual(
                    lookup_gerrit_project_name(ext_tag,
                                               manifest_snapshot=msnap_tag),
                    "platform/via-proj")
                bare_dir = root / "bare.git"
                bare_dir.mkdir()
                r_tag.git.run_git(
                    ["init", "--bare", "--ref-format=files",
                     str(bare_dir)],
                    check=True)
                r_tag.git.run_git([
                    "--git-dir",
                    str(bare_dir), "config", "remote.goog.url",
                    "https://code.example/b"
                ],
                                  check=True)
                r_tag.git.run_git([
                    "--git-dir",
                    str(bare_dir), "config", "remote.goog.fetch",
                    "+refs/heads/only:refs/remotes/goog/only"
                ],
                                  check=True)
                bare_snap = load_git_ref_snapshot(bare_dir)
                with self.assertRaises(GitRefSnapshotError) as bare_err:
                    resolve_remote_target_merge_base(bare_snap, "goog", None,
                                                     c_tag)
                self.assertIn(bare_err.exception.error_code,
                              ("INVALID_SRC_REV", "MISSING_TARGET_BRANCH"))
                t_snap = load_git_ref_snapshot(ext_tag)
                with self.assertRaises(GitRefSnapshotError) as unmap_err:
                    resolve_remote_target_merge_base(
                        t_snap,
                        "goog",
                        "refs/for/excluded",
                        "HEAD",
                        manifest_snapshot=msnap_tag)
                self.assertEqual(unmap_err.exception.error_code,
                                 "REMOTE_TARGET_NOT_FOUND")
                with self.assertRaises(GitRefSnapshotError) as tag_err:
                    resolve_remote_target_merge_base(
                        t_snap,
                        "goog",
                        None,
                        "HEAD",
                        manifest_snapshot=msnap_tag)
                self.assertEqual(tag_err.exception.error_code,
                                 "REMOTE_TARGET_NOT_FOUND")
                with TempGitRepo(root / "plain_no_m", ref_format="files") as rp:
                    rp.set_config("remote.goog.url",
                                  "https://code.example/plain")
                    with self.assertRaises(GitRefSnapshotError) as mb_err:
                        resolve_remote_target_merge_base(
                            load_git_ref_snapshot(rp.path), "goog", None,
                            "HEAD")
                    self.assertEqual(mb_err.exception.error_code,
                                     "REMOTE_TARGET_NOT_FOUND")

            ws2 = _make_repo_ws(
                root / "ws2",
                manifest_xml='<manifest>'
                '<project name="platform/via-sym" path="sub/repo"/></manifest>')
            real_cfg_dir = ws2 / ".repo" / "projects" / "sub" / "repo.git"
            real_cfg_dir.mkdir(parents=True)
            (real_cfg_dir / "config").write_text("[core]\n", encoding="utf-8")
            with TempGitRepo(root / "detached_proj", ref_format="files") as r2:
                gd = r2.resolve_git_dir()
                (gd / "config").unlink()
                os.symlink(real_cfg_dir / "config", gd / "config")
                self.assertEqual(lookup_gerrit_project_name(r2.path),
                                 "platform/via-sym")

    def test_orphaned_linked_worktree_gitdir_and_invalid_commondir(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with TempGitRepo(root / "main_repo", ref_format="files") as repo:
                main_sha = repo.head_sha()
                wt = repo.add_worktree(root / "wt_orphan", branch="wt-br")
                dot_git = wt / ".git"
                wt_gd = Path(
                    dot_git.read_text(encoding="utf-8").split(
                        "gitdir:", 1)[1].strip()
                ).resolve()
                wt_repo = TempGitRepo(wt)
                wt_sha = wt_repo.commit_file(
                    "wt.txt", "worktree edit\n", "feat: WT commit")
                # Remove checkout `.git` file to simulate orphaned worktree.
                dot_git.unlink()
                layout = discover_worktree_layout(wt_gd)
                self.assertEqual(layout.gitdir, wt_gd)
                self.assertEqual(layout.commondir, repo.resolve_git_dir())
                self.assertTrue(layout.is_linked_worktree)
                self.assertFalse(layout.is_bare)
                self.assertIsNone(layout.worktree_root)
                snap = load_git_ref_snapshot(wt_gd)
                self.assertEqual(snap.head_oid, wt_sha)
                self.assertNotEqual(snap.head_oid, main_sha)

            # Bogus dir with HEAD + commondir pointing at a non-git dir fails.
            fake_common = root / "not_a_commondir"
            fake_common.mkdir()
            fake_wt = root / "fake_wt"
            fake_wt.mkdir()
            (fake_wt / "HEAD").write_text("ref: refs/heads/main\n",
                                          encoding="utf-8")
            (fake_wt / "commondir").write_text(str(fake_common) + "\n",
                                               encoding="utf-8")
            with self.assertRaises(GitRefSnapshotError) as err:
                discover_worktree_layout(fake_wt)
            self.assertEqual(err.exception.error_code, "INVALID_GIT_LAYOUT")
            self.assertIn("expected a distinct directory containing 'objects/'",
                          str(err.exception))
            self.assertIsNotNone(err.exception.remediation)
            assert err.exception.remediation is not None
            self.assertIn("commondir", err.exception.remediation)

            # Linked worktree gitdir of a bare repo nested inside an enclosing
            # Git repo must resolve to the bare repo's worktree gitdir, not the
            # enclosing repo's `.git`.
            with TempGitRepo(root / "outer_repo", ref_format="files") as outer:
                outer_sha = outer.head_sha()
                bare_dir = outer.path / "bare.git"
                outer.git.run_git(
                    ["clone", "--bare", str(outer.path), str(bare_dir)],
                    cwd=root,
                    check=True,
                )
                nested_wt = root / "nested_bare_wt"
                outer.git.run_git(
                    [
                        "--git-dir",
                        str(bare_dir),
                        "worktree",
                        "add",
                        "-b",
                        "bare-wt",
                        str(nested_wt),
                        "HEAD",
                    ],
                    cwd=root,
                    check=True,
                )
                wt_sha = TempGitRepo(nested_wt).commit_file(
                    "bare_wt.txt", "nested\n", "feat: Bare WT commit")
                wt1_gd = Path(
                    (nested_wt / ".git").read_text(encoding="utf-8").split(
                        "gitdir:", 1)[1].strip()).resolve()
                lay_nested = discover_worktree_layout(wt1_gd)
                self.assertEqual(lay_nested.gitdir, wt1_gd)
                self.assertEqual(lay_nested.commondir, bare_dir.resolve())
                self.assertTrue(lay_nested.is_linked_worktree)
                self.assertFalse(lay_nested.is_bare)
                self.assertIsNone(lay_nested.worktree_root)
                snap_nested = load_git_ref_snapshot(wt1_gd)
                self.assertEqual(snap_nested.head_oid, wt_sha)
                self.assertNotEqual(snap_nested.head_oid, outer_sha)

            # Non-bare working tree (and subdirs) containing regular files
            # named `HEAD` and `commondir` alongside `.git/` must resolve to
            # `.git/` rather than failing as a linked worktree gitdir.
            with TempGitRepo(root / "tracked_files_repo",
                             ref_format="files") as tracked:
                (tracked.path / "HEAD").write_text("not a git HEAD\n",
                                                   encoding="utf-8")
                (tracked.path / "commondir").write_text("not a commondir\n",
                                                        encoding="utf-8")
                sub = tracked.path / "nested_sub"
                sub.mkdir()
                (sub / "HEAD").write_text("sub head\n", encoding="utf-8")
                (sub / "commondir").write_text("sub commondir\n",
                                               encoding="utf-8")
                for probe in (tracked.path, sub):
                    lay = discover_worktree_layout(probe)
                    self.assertEqual(lay.gitdir, tracked.resolve_git_dir())
                    self.assertEqual(lay.worktree_root,
                                     tracked.path.resolve(strict=False))
                    self.assertFalse(lay.is_bare)
                    self.assertFalse(lay.is_linked_worktree)

    def test_resolve_gitdir_backref_and_recover_worktree_root(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with TempGitRepo(root / "main_repo", ref_format="files") as repo:
                # Direct `.git` dir override recovers main checkout root.
                main_gd = repo.resolve_git_dir()
                main_lay = discover_worktree_layout(main_gd)
                self.assertEqual(
                    recover_worktree_root(main_lay, override_gitdir=main_gd),
                    repo.path.resolve(strict=False),
                )

                # Intact absolute linked worktree recovers checkout root.
                wt_abs = repo.add_worktree(root / "wt_abs", branch="br-abs")
                wt_abs_gd = Path(
                    (wt_abs / ".git").read_text(encoding="utf-8").split(
                        "gitdir:", 1)[1].strip()).resolve()
                self.assertEqual(resolve_gitdir_backref(wt_abs_gd),
                                 wt_abs.resolve(strict=False))
                lay_abs = discover_worktree_layout(wt_abs_gd)
                self.assertIsNone(lay_abs.worktree_root)
                self.assertTrue(lay_abs.is_linked_worktree)
                self.assertEqual(
                    recover_worktree_root(lay_abs, override_gitdir=wt_abs_gd),
                    wt_abs.resolve(strict=False),
                )

                # Intact `--relative-paths` linked worktree (UTF-8 path).
                wt_rel = root / "wt_rel_täst_中文_🚀"
                rel_proc = repo.git.run_git(
                    [
                        "worktree",
                        "add",
                        "--relative-paths",
                        "-b",
                        "br-rel",
                        str(wt_rel),
                        "HEAD",
                    ],
                    cwd=repo.path,
                    check=False,
                )
                if rel_proc.returncode == 0:
                    raw_rel = (wt_rel / ".git").read_text(
                        encoding="utf-8").split("gitdir:", 1)[1].strip()
                    wt_rel_gd = (wt_rel / raw_rel).resolve()
                else:
                    # Fallback for older Git versions lacking --relative-paths.
                    wt_rel = repo.add_worktree(wt_rel, branch="br-rel")
                    wt_rel_gd = Path(
                        (wt_rel / ".git").read_text(encoding="utf-8").split(
                            "gitdir:", 1)[1].strip()).resolve()
                    (wt_rel / ".git").write_text(
                        f"gitdir: {os.path.relpath(wt_rel_gd, wt_rel)}\n",
                        encoding="utf-8",
                    )
                    (wt_rel_gd / "gitdir").write_text(
                        f"{os.path.relpath(wt_rel / '.git', wt_rel_gd)}\n",
                        encoding="utf-8",
                    )
                self.assertEqual(resolve_gitdir_backref(wt_rel_gd),
                                 wt_rel.resolve(strict=False))
                lay_rel = discover_worktree_layout(wt_rel_gd)
                self.assertIsNone(lay_rel.worktree_root)
                self.assertTrue(lay_rel.is_linked_worktree)
                self.assertEqual(
                    recover_worktree_root(lay_rel, override_gitdir=wt_rel_gd),
                    wt_rel.resolve(strict=False),
                )

                # Forged backref (checkout `.git` points elsewhere) fails closed.
                (wt_abs / ".git").write_text(f"gitdir: {wt_rel_gd}\n",
                                             encoding="utf-8")
                self.assertIsNone(resolve_gitdir_backref(wt_abs_gd))
                self.assertEqual(
                    recover_worktree_root(lay_abs, override_gitdir=wt_abs_gd),
                    wt_abs_gd,
                )

                # Orphaned backref (checkout `.git` deleted) falls back to gitdir.
                (wt_abs / ".git").unlink()
                self.assertIsNone(resolve_gitdir_backref(wt_abs_gd))
                self.assertEqual(
                    recover_worktree_root(lay_abs, override_gitdir=wt_abs_gd),
                    wt_abs_gd,
                )

            # `.repo/projects/` shared `objects/` recovery maps back to checkout.
            ws = _make_repo_ws(root / "ws_shared_obj")
            proj_wt = ws / "tools" / "shared"
            proj_git = ws / ".repo" / "projects" / "tools" / "shared.git"
            proj_git.parent.mkdir(parents=True)
            with TempGitRepo(proj_wt, ref_format="files") as r_sh:
                (proj_wt / ".git").rename(proj_git)
                dot_git_dir = proj_wt / ".git"
                dot_git_dir.mkdir()
                os.symlink(proj_git / "objects", dot_git_dir / "objects")
                lay_sh = discover_worktree_layout(proj_git)
                self.assertEqual(
                    recover_worktree_root(lay_sh, override_gitdir=proj_git),
                    proj_wt.resolve(strict=False),
                )

            # Bare repo named `host/.git` (`core.bare = true`) stays bare.
            bare_dot_git = root / "bare_host" / ".git"
            bare_dot_git.parent.mkdir(parents=True)
            r_bare = TempGitRepo(bare_dot_git, ref_format="files")
            r_bare.git.run_git(["init", "--bare", str(bare_dot_git)],
                               cwd=bare_dot_git.parent,
                               check=True)
            lay_bare_dot = discover_worktree_layout(bare_dot_git)
            self.assertEqual(
                recover_worktree_root(lay_bare_dot,
                                      override_gitdir=bare_dot_git),
                bare_dot_git.resolve(strict=False),
            )

    def test_public_facade_exports_match_module_all(self) -> None:
        for sym in grs.__all__:
            self.assertTrue(hasattr(grs, sym), f"Missing export: {sym}")


if __name__ == "__main__":
    unittest.main()
