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
"""Comprehensive tests for `commit_file_provider` and related modules."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest

from core.architecture_validators import validate_pure_zero_io_module
from core.errors import EmuCliError, ExecutionError
from core.git import FakeGitService, ProdGitService
from core.process import (
    FakeProcessRunner,
    ProcessResult,
    SubprocessRunner,
)
from lib import commit_file_provider as cfp
from lib.commit_file_provider import (
    BlobTooLargeError,
    CommitFileProvider,
    CommitFileProviderError,
    CommitParentsInfo,
    EMPTY_TREE_SHA1,
    EMPTY_TREE_SHA256,
    GitBlobCommitFileProvider,
    MergeCommitInChainError,
    PathContainmentError,
    PrePostFilePair,
    ShallowHistoryBoundaryError,
    TreeDiffEntry,
    TreeEntry,
    TreeIndex,
    WORKING_TREE_REF,
    WorkingTreeFileProvider,
    empty_tree_oid,
    git_blob_oid_bounded_file,
    git_blob_oid_bytes,
    glob_match_posix,
    is_null_oid,
    parse_commit_parent_headers,
    parse_diff_tree_z,
    parse_ls_tree_z,
    parse_rev_list_parents,
    parse_shallow_file_text,
    read_shallow_oids,
    resolve_contained_worktree_path,
    resolve_empty_tree_oid,
    sha256_bounded_file,
    validate_git_ref,
    validate_relative_repo_path,
)
from lib.commit_tree_index import parse_object_format_from_config
from lib.dependency_graph import DEP_CAP_EXCEEDED
from lib.git_primitives import GitRefSnapshotError
from lib.git_worktree_layout import GitWorktreeLayout
from lib.working_tree_file_provider import (
    LazyWorktreeOidMap,
    iter_contained_worktree_files,
)
from lib.worktree_fs_io import (
    read_contained_regular_text,
    read_loose_blob_bytes,
)
from testlib.git_repo import TempGitRepo

OID_1 = "1" * 40
OID_2 = "2" * 40
OID_3 = "3" * 40
NULL_OID = "0" * 40
OID64_A = "a" * 64


class PureZeroIoAndParsersTest(unittest.TestCase):
    """Covers pure index/diff parsers, glob matcher, and validation guards."""

    def test_pure_modules_pass_zero_io_validator(self) -> None:
        lib_dir = Path(cfp.__file__).resolve().parent
        for fname in ("commit_provider_types.py", "commit_tree_index.py"):
            src = (lib_dir / fname).read_text(encoding="utf-8")
            errs = validate_pure_zero_io_module(src, f"src/lib/{fname}")
            self.assertEqual(errs, [], f"{fname}: {errs}")

    def test_error_hierarchy_and_metadata(self) -> None:
        sh = ShallowHistoryBoundaryError("shallow",
                                         commit_sha=OID_1,
                                         missing_parent_sha=OID_2)
        self.assertIsInstance(sh, CommitFileProviderError)
        self.assertIsInstance(sh, GitRefSnapshotError)
        self.assertIsInstance(sh, ExecutionError)
        self.assertIsInstance(sh, EmuCliError)
        self.assertIn("git fetch --unshallow", sh.remediation or "")
        self.assertEqual(sh.commit_sha, OID_1)
        self.assertEqual(sh.missing_parent_sha, OID_2)

        mg = MergeCommitInChainError("merge",
                                     commit_sha=OID_1,
                                     parents=(OID_2, OID_3))
        self.assertIn("git rebase", mg.remediation or "")
        self.assertEqual(mg.parents, (OID_2, OID_3))

        big = BlobTooLargeError("big",
                                rel_path="a.bin",
                                size_bytes=99,
                                max_bytes=10)
        self.assertEqual(big.size_bytes, 99)
        self.assertEqual(big.max_bytes, 10)
        self.assertEqual(big.rel_path, "a.bin")

    def test_ref_and_path_validation(self) -> None:
        self.assertEqual(validate_git_ref(" HEAD "), "HEAD")
        for bad_ref in ("", "   ", "-rf", "--upload-pack", "a b", "a\nb",
                        "a\x00b"):
            with self.assertRaises(CommitFileProviderError):
                validate_git_ref(bad_ref)

        self.assertEqual(validate_relative_repo_path("./a//b/c.py"), "a/b/c.py")
        self.assertEqual(validate_relative_repo_path("café/🚀.txt"),
                         "café/🚀.txt")
        for bad_path in ("", ".", "./", "a\x00b", "/etc/passwd", "C:/win",
                         "../secret", "a/../b"):
            with self.assertRaises(PathContainmentError):
                validate_relative_repo_path(bad_path)

        self.assertTrue(is_null_oid(NULL_OID))
        self.assertTrue(is_null_oid("0" * 64))
        self.assertFalse(is_null_oid(OID_1))
        self.assertEqual(empty_tree_oid(), EMPTY_TREE_SHA1)
        self.assertEqual(empty_tree_oid(""), EMPTY_TREE_SHA1)
        self.assertEqual(empty_tree_oid("sha1"), EMPTY_TREE_SHA1)
        self.assertEqual(empty_tree_oid("SHA256"), EMPTY_TREE_SHA256)
        with self.assertRaises(ValueError):
            empty_tree_oid("sha-256")
        with self.assertRaises(ValueError):
            empty_tree_oid("md5")

    def test_parse_ls_tree_rev_list_shallow_and_diff_tree(self) -> None:
        raw_tree = (f"100644 blob {OID_1.upper()}      12\ttools/a.py\x00"
                    f"100644 blob {OID_2}       0\ttools/empty.txt\x00"
                    f"160000 commit {OID64_A}       -\tsubmod\x00")
        idx = parse_ls_tree_z(raw_tree, "HEAD")
        self.assertTrue(idx.has_path("tools/a.py"))
        self.assertFalse(idx.has_path("submod"))
        self.assertEqual(idx.size_of("tools/a.py"), 12)
        self.assertEqual(idx.size_of("submod"), None)
        self.assertEqual(idx.size_of("missing"), None)
        self.assertEqual(idx.blob_oids["tools/a.py"], OID_1)
        self.assertEqual(idx.glob_nonempty_files("tools/*"), ("tools/a.py",))

        # Direct TreeIndex auto-derived fields & error cases.
        e = TreeEntry("x.py", "100644", "blob", OID_1, 5)
        idx2 = TreeIndex("HEAD", {"x.py": e})
        self.assertEqual(idx2.paths, frozenset({"x.py"}))
        self.assertEqual(idx2.blob_oids, {"x.py": OID_1})
        with self.assertRaises(CommitFileProviderError):
            parse_ls_tree_z("notab\x00", "HEAD")
        with self.assertRaises(CommitFileProviderError):
            parse_ls_tree_z("100644 blob\tx.py\x00", "HEAD")
        with self.assertRaises(CommitFileProviderError):
            parse_ls_tree_z("100644 blob nothex 1\tx.py\x00", "HEAD")
        with self.assertRaises(CommitFileProviderError):
            parse_ls_tree_z(f"100644 blob {OID_1} xyz\tx.py\x00", "HEAD")

        self.assertEqual(
            parse_rev_list_parents(f"\n{OID_1} {OID_2} {OID_3}\n"),
            ((OID_1, (OID_2, OID_3)),),
        )
        with self.assertRaises(CommitFileProviderError):
            parse_rev_list_parents("not-a-sha\n")

        raw_commit = (f"tree {OID_1}\nparent {OID_2.upper()}\nparent {OID_3}\n"
                      "author x\n\nmessage mentions\nparent not-header\n")
        self.assertEqual(parse_commit_parent_headers(raw_commit),
                         (OID_2, OID_3))
        self.assertEqual(
            parse_shallow_file_text(f"{OID_1.upper()}\n\nbad\n{OID64_A}\n"),
            frozenset({OID_1, OID64_A}),
        )

        self.assertEqual(parse_diff_tree_z(""), ())
        diff_raw = (
            f":000000 100644 {NULL_OID} {OID_1} A\x00added.py\x00"
            f":100644 100644 {OID_1} {OID_2} M\x00mod.py\x00"
            f":100644 000000 {OID_2} {NULL_OID} D\x00del.py\x00"
            f":100644 100644 {OID_1} {OID_2} R095\x00old.py\x00new.py\x00"
            f":100644 100644 {OID_1} {OID_1} C100\x00src.py\x00dup.py\x00")
        entries = parse_diff_tree_z(diff_raw)
        self.assertEqual(len(entries), 5)
        self.assertEqual(entries[0].path, "added.py")
        self.assertIsNone(entries[0].old_blob_oid)
        self.assertEqual(entries[2].path, "del.py")
        self.assertIsNone(entries[2].new_path)
        self.assertEqual(entries[3].similarity, 95)
        self.assertEqual(entries[3].old_path, "old.py")
        self.assertEqual(entries[3].new_path, "new.py")
        self.assertEqual(entries[4].status, "C")
        for bad in (
                "no_colon\x00a\x00",
                ":100644 100644 M\x00a\x00",
                f":100644 100644 {OID_1} {OID_2} Z\x00a\x00",
                f":100644 100644 {OID_1} {OID_2} M",
                f":100644 100644 {OID_1} {OID_2} R100\x00only_one",
        ):
            with self.assertRaises(CommitFileProviderError):
                parse_diff_tree_z(bad)

    def test_glob_match_posix_cases(self) -> None:
        self.assertTrue(glob_match_posix("a.py", "*.py"))
        self.assertFalse(glob_match_posix("d/a.py", "*.py"))
        self.assertTrue(glob_match_posix("a.py", "**/*.py"))
        self.assertTrue(glob_match_posix("x/y/a.py", "**/*.py"))
        self.assertTrue(
            glob_match_posix("emulator/include/goldfish/a.h",
                             "emulator/**/include/goldfish/*.h"))
        self.assertTrue(
            glob_match_posix("emulator/libs/base/include/goldfish/a.h",
                             "emulator/**/include/goldfish/*.h"))
        self.assertTrue(glob_match_posix("docs/sub/a.md", "docs/**"))
        self.assertFalse(glob_match_posix("docs", "docs/**"))
        self.assertTrue(glob_match_posix("a/x.h", "a/?.h"))
        self.assertFalse(glob_match_posix("a/xy.h", "a/?.h"))
        self.assertTrue(glob_match_posix("b.h", "[!a].h"))
        self.assertFalse(glob_match_posix("a.h", "[!a].h"))
        self.assertTrue(glob_match_posix("a[x.h", "a[x.h"))
        self.assertFalse(glob_match_posix("", "*.py"))
        self.assertFalse(glob_match_posix("a.py", "a/"))
        self.assertFalse(glob_match_posix("a.py", "."))
        self.assertFalse(glob_match_posix("a", "a/b"))
        # Multi-`**/.../**` triggers DP memo hit in O(M * N) time.
        self.assertFalse(glob_match_posix("a/a/a/a/b", "a/**/a/**/c"))
        self.assertTrue(glob_match_posix("a/x/a/y/c", "a/**/a/**/c"))


class GitBlobCommitFileProviderIntegrationTest(unittest.TestCase):
    """Real `TempGitRepo` tests for blobs, lazy `ls-tree`, shallow, merges."""

    def test_lazy_index_renames_deletions_unicode_and_deps(self) -> None:
        with TempGitRepo(ref_format="files") as repo:
            root_sha = repo.head_sha()
            # Root commit pre-image is empty "", post-image matches initial.txt.
            prov = GitBlobCommitFileProvider(repo.path)
            self.assertIsInstance(prov, CommitFileProvider)
            self.assertFalse(prov.is_tree_cached(root_sha))
            root_info = prov.get_commit_parents(root_sha)
            self.assertTrue(root_info.is_root_commit)
            self.assertFalse(root_info.is_shallow_graft)
            self.assertEqual(root_info.parents, ())
            self.assertEqual(prov.read_pre_image(root_sha, "initial.txt"), "")
            self.assertEqual(prov.read_post_image(root_sha, "initial.txt"),
                             "initial content")
            root_pair = prov.read_file_pair(root_sha,
                                            old_path="initial.txt",
                                            new_path="initial.txt")
            self.assertTrue(root_pair.is_root_commit)
            self.assertEqual(root_pair.pre_text, "")
            self.assertEqual(root_pair.post_text, "initial content")
            root_diff = prov.diff_commit(root_sha, detect_copies=True)
            self.assertEqual([d.status for d in root_diff], ["A"])
            self.assertEqual(root_diff[0].new_path, "initial.txt")
            # Reading a single blob did NOT eagerly hydrate `ls-tree`!
            self.assertFalse(prov.is_tree_cached(root_sha))

            # Commit 2: nested `tools/emu-dev-cli` tree + Unicode + 0-byte file.
            repo.write_file("tools/emu-dev-cli/BUILD.bazel", "# build\n")
            repo.write_file("tools/emu-dev-cli/src/core/errors.py",
                            "class Err(Exception):\n    pass\n")
            repo.write_file(
                "tools/emu-dev-cli/src/lib/mod.py",
                "from core.errors import Err\nLABEL = 'café_🚀'\n",
            )
            repo.write_file("emulator/libs/base/include/goldfish/io.h",
                            "void ok();\n")
            repo.write_file("emulator/libs/base/include/goldfish/empty.h", "")
            repo.write_file("café/unicøde_🚀.txt", "before rename π\n")
            repo.git.run_git(["add", "."], cwd=repo.path, check=True)
            repo.git.commit("Add nested tree\n\nBug: 1\nTest: N/A",
                            cwd=repo.path,
                            check=True)
            c2 = repo.head_sha()

            # Commit 3: rename Unicode file, modify `errors.py`, delete old.
            repo.git.run_git(
                ["mv", "café/unicøde_🚀.txt", "café/renamed_🚀.txt"],
                cwd=repo.path,
                check=True,
            )
            repo.write_file("tools/emu-dev-cli/src/core/errors.py",
                            "class Err(Exception):\n    code = 2\n")
            repo.git.run_git(["rm", "initial.txt"], cwd=repo.path, check=True)
            repo.git.run_git(["add", "."], cwd=repo.path, check=True)
            repo.git.commit("Rename and delete\n\nBug: 1\nTest: N/A",
                            cwd=repo.path,
                            check=True)
            c3 = repo.head_sha()

            # Mutate live disk to prove GitBlobCommitFileProvider ignores it!
            repo.write_file("tools/emu-dev-cli/src/core/errors.py", "DIRTY!\n")
            repo.write_file("untracked_live.py", "noise\n")

            self.assertEqual(prov.assert_linear_parent_chain(root_sha, c3),
                             (c2, c3))
            self.assertEqual(prov.assert_linear_parent_chain(None, c3), (c3,))
            self.assertEqual(prov.assert_linear_parent_chain(c3, c3), ())

            # Lazy `file_exists` / `glob_nonempty_files` ignore live disk.
            self.assertTrue(prov.file_exists(c2, "initial.txt"))
            self.assertFalse(prov.file_exists(c3, "initial.txt"))
            self.assertFalse(prov.file_exists(c3, "untracked_live.py"))
            self.assertEqual(
                prov.glob_nonempty_files(c2, "emulator/**/include/goldfish/*"),
                ("emulator/libs/base/include/goldfish/io.h",),
            )
            self.assertTrue(prov.is_tree_cached(c2))
            self.assertIsNotNone(prov.get_blob_oid(c2, "initial.txt"))
            self.assertEqual(prov.get_blob_size(c2, "initial.txt"),
                             len("initial content"))
            # Cached directory path returns None cleanly.
            self.assertIsNone(prov.read_blob_text(c2, "tools/emu-dev-cli"))
            self.assertIsNone(prov.read_blob_text(c3, "initial.txt"))

            # Cross-rename & deletion file pair checks.
            ren_pair = prov.read_file_pair(c3,
                                           old_path="café/unicøde_🚀.txt",
                                           new_path="café/renamed_🚀.txt")
            self.assertEqual(ren_pair.pre_text, "before rename π\n")
            self.assertEqual(ren_pair.post_text, "before rename π\n")
            self.assertEqual(ren_pair.pre_blob_oid, ren_pair.post_blob_oid)
            del_pair = prov.read_file_pair(c3,
                                           old_path="initial.txt",
                                           new_path=None)
            self.assertEqual(del_pair.pre_text, "initial content")
            self.assertIsNone(del_pair.post_text)
            self.assertEqual(
                prov.read_post_image(c3,
                                     "tools/emu-dev-cli/src/core/errors.py"),
                "class Err(Exception):\n    code = 2\n",
            )

            # Symmetric `diff_trees` comparison.
            fwd = prov.diff_trees(c2, c3)
            rev = prov.diff_trees(c3, c2)
            self.assertEqual({e.status for e in fwd}, {"D", "M", "R"})
            self.assertEqual({e.status for e in rev}, {"A", "M", "R"})
            c3_diff = prov.diff_commit(c3, detect_copies=True)
            self.assertEqual(len(c3_diff), 3)

            # Delegate dependency graph + digest over nested snapshot.
            deps_c2 = prov.stateful_dependency_paths(
                c2, ["tools/emu-dev-cli/src/lib/mod.py"])
            self.assertEqual(
                deps_c2, frozenset({"tools/emu-dev-cli/src/core/errors.py"}))
            g_c2 = prov.resolve_dependency_graph(
                c2, ["tools/emu-dev-cli/src/lib/mod.py"])
            self.assertEqual(g_c2.dependency_paths,
                             ("tools/emu-dev-cli/src/core/errors.py",))
            d_c2 = prov.dependency_tree_digest(
                c2, ["tools/emu-dev-cli/src/lib/mod.py"])
            d_c3 = prov.dependency_tree_digest(
                c3, ["tools/emu-dev-cli/src/lib/mod.py"])
            self.assertNotEqual(d_c2, d_c3)

            # Uncached blob cache LRU + clear + directory + size cap check.
            prov.clear_caches()
            self.assertFalse(prov.is_tree_cached(c2))
            self.assertIsNone(
                prov.read_blob_text(c2, "tools/emu-dev-cli", max_bytes=1))
            with self.assertRaises(BlobTooLargeError):
                prov.read_blob_text(c2, "initial.txt", max_bytes=3)
            # Indexed size cap & cache hit.
            prov.get_tree_index(c2)
            with self.assertRaises(BlobTooLargeError):
                prov.read_blob_text(c2, "initial.txt", max_bytes=3)
            self.assertEqual(prov.read_blob_text(c2, "initial.txt"),
                             "initial content")
            # Second call reads from in-memory blob cache.
            self.assertEqual(prov.read_blob_text(c2, "initial.txt"),
                             "initial content")

            # Strict invalid UTF-8 detection.
            bad_file = repo.path / "bad.bin"
            bad_file.write_bytes(b"\xff\xfehello")
            repo.git.run_git(["add", "bad.bin"], cwd=repo.path, check=True)
            repo.git.commit("Binary\n\nBug: 1\nTest: N/A",
                            cwd=repo.path,
                            check=True)
            c4 = repo.head_sha()
            self.assertIn("\ufffd", prov.read_blob_text(c4, "bad.bin") or "")
            with self.assertRaises(CommitFileProviderError):
                prov.read_blob_text(c4, "bad.bin", encoding_errors="strict")

            # Missing snapshot read_text_fn returns None on oversized blob.
            view_tiny = prov.build_tree_snapshot_view(c2, max_blob_bytes=2)
            self.assertIsNone(view_tiny.read_text("initial.txt"))

            # Dep cap via real Git tree commit (3 Go files, cap overridden to 1).
            small_cache = GitBlobCommitFileProvider(repo.path,
                                                    blob_cache_size=1)
            for idx in range(3):
                repo.write_file(f"gopkg/f{idx}.go", f"package g // {idx}\n")
            repo.git.run_git(["add", "gopkg"], cwd=repo.path, check=True)
            repo.git.commit("Go pkg\n\nBug: 1\nTest: N/A",
                            cwd=repo.path,
                            check=True)
            c5 = repo.head_sha()
            self.assertIn(
                DEP_CAP_EXCEEDED,
                small_cache.stateful_dependency_paths(c5, ["gopkg/f0.go"],
                                                      max_package_siblings=1),
            )
            self.assertEqual(small_cache.resolve_commit_oid(c5.upper()), c5)
            self.assertEqual(small_cache.resolve_commit_oid("HEAD"), c5)
            # Eviction check when blob_cache_size=1.
            self.assertEqual(small_cache.read_blob_text(c5, "gopkg/f0.go"),
                             "package g // 0\n")
            self.assertEqual(small_cache.read_blob_text(c5, "gopkg/f1.go"),
                             "package g // 1\n")
            self.assertEqual(small_cache.read_blob_text(c5, "gopkg/f2.go"),
                             "package g // 2\n")
            self.assertEqual(len(small_cache._blob_cache), 1)
            small_cache.clear_caches()
            self.assertIsNone(
                small_cache.read_blob_text(c5, "gopkg", max_bytes=None))
            self.assertIsNone(
                small_cache.read_blob_text(c5, "gopkg", max_bytes=10_000))
            no_cache = GitBlobCommitFileProvider(repo.path, blob_cache_size=0)
            no_cache.get_tree_index(c5)
            self.assertEqual(no_cache.read_blob_text(c5, "gopkg/f0.go"),
                             "package g // 0\n")

    def test_merge_commit_rejected_across_chain_and_pre_image(self) -> None:
        with TempGitRepo(ref_format="files") as repo:
            base = repo.head_sha()
            repo.create_branch("side", start_point=base, checkout=True)
            side = repo.commit_file("side.txt", "side\n",
                                    "side\n\nBug: 1\nTest: N/A")
            repo.git.run_git(["checkout", "-"], cwd=repo.path, check=True)
            main_c = repo.commit_file("main.txt", "main\n",
                                      "main\n\nBug: 1\nTest: N/A")
            repo.git.run_git(
                ["merge", "--no-ff", "-m", "merge side", "side"],
                cwd=repo.path,
                check=True,
            )
            merge_sha = repo.head_sha()
            prov = GitBlobCommitFileProvider(repo.path)
            info = prov.get_commit_parents(merge_sha)
            self.assertEqual(info.parents, (main_c, side))
            with self.assertRaises(MergeCommitInChainError) as ctx_single:
                prov.read_pre_image(merge_sha, "main.txt")
            self.assertEqual(ctx_single.exception.commit_sha, merge_sha)
            self.assertIn("rebase", ctx_single.exception.remediation or "")
            with self.assertRaises(MergeCommitInChainError) as ctx_chain:
                prov.assert_linear_parent_chain(base, merge_sha)
            self.assertEqual(ctx_chain.exception.parents, (main_c, side))

            # `resolve_first_parent_base` resolves root, linear, and merge commits.
            root_info, root_base = prov.resolve_first_parent_base(base)
            self.assertTrue(root_info.is_root_commit)
            self.assertEqual(root_base, EMPTY_TREE_SHA1)
            lin_info, lin_base = prov.resolve_first_parent_base(main_c)
            self.assertEqual(lin_info.commit_sha, main_c)
            self.assertEqual(lin_base, base)
            m_info, m_base = prov.resolve_first_parent_base(merge_sha)
            self.assertEqual(m_info.commit_sha, merge_sha)
            self.assertEqual(m_base, main_c)

    def test_shallow_clone_boundary_depth1_depth2_and_linked_worktree(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with TempGitRepo(tmp_path / "upstream", ref_format="files") as up:
                c1 = up.head_sha()
                c2 = up.commit_file("a.txt", "v2\n", "c2\n\nBug: 1\nTest: N/A")
                c3 = up.commit_file("a.txt", "v3\n", "c3\n\nBug: 1\nTest: N/A")
                git = ProdGitService()
                url = up.path.resolve().as_uri()

                # Depth 1 clone: c3 is at the shallow boundary.
                d1 = tmp_path / "shallow_d1"
                git.run_git(["clone", "--depth=1", url, str(d1)], check=True)
                p1 = GitBlobCommitFileProvider(d1)
                c3_info = p1.get_commit_parents(c3)
                self.assertTrue(c3_info.is_shallow_graft)
                self.assertFalse(c3_info.is_root_commit)
                self.assertEqual(c3_info.raw_parent_headers, (c2,))
                with self.assertRaises(ShallowHistoryBoundaryError) as exc1:
                    p1.read_pre_image(c3, "a.txt")
                self.assertIn("git fetch --unshallow",
                              exc1.exception.remediation or "")
                with self.assertRaises(ShallowHistoryBoundaryError):
                    p1.assert_linear_parent_chain(None, c3)
                with self.assertRaises(ShallowHistoryBoundaryError):
                    p1.assert_linear_parent_chain(c1, c3)

                # Depth 2 clone: c3->c2 is inspectable; c2 hits boundary.
                d2 = tmp_path / "shallow_d2"
                git.run_git(["clone", "--depth=2", url, str(d2)], check=True)
                p2 = GitBlobCommitFileProvider(d2)
                self.assertEqual(p2.assert_linear_parent_chain(c2, c3), (c3,))
                self.assertEqual(p2.read_pre_image(c3, "a.txt"), "v2\n")
                with self.assertRaises(ShallowHistoryBoundaryError):
                    p2.read_pre_image(c2, "a.txt")

                # Linked worktree shares `commondir/shallow`.
                wt = tmp_path / "linked_wt"
                git.run_git(["worktree", "add", "--detach",
                             str(wt), c2],
                            cwd=d2,
                            check=True)
                p_wt = GitBlobCommitFileProvider(wt)
                self.assertIn(c2, read_shallow_oids(p_wt.layout))
                with self.assertRaises(ShallowHistoryBoundaryError):
                    p_wt.read_pre_image(c2, "a.txt")

    def _make_bare_provider(
        self, tmp: str
    ) -> tuple[Path, GitWorktreeLayout, FakeProcessRunner,
               GitBlobCommitFileProvider]:
        gd = Path(tmp) / ".git"
        gd.mkdir(exist_ok=True)
        layout = GitWorktreeLayout(gitdir=gd,
                                   commondir=gd,
                                   ref_storage_format="files",
                                   worktree_root=None,
                                   is_bare=True)
        runner = FakeProcessRunner()
        prov = GitBlobCommitFileProvider(tmp, runner=runner, layout=layout)
        return gd, layout, runner, prov

    def test_bare_repo_rejected_by_working_tree_provider(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, layout, _, _ = self._make_bare_provider(tmp)
            with self.assertRaises(CommitFileProviderError) as ctx:
                WorkingTreeFileProvider(tmp, layout=layout)
            self.assertEqual(ctx.exception.error_code, "BARE_REPOSITORY")

    def test_fake_runner_parent_and_shallow_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, _, r1, p1 = self._make_bare_provider(tmp)
            r1.queue_response(returncode=128, stderr="bad rev")
            with self.assertRaises(CommitFileProviderError):
                p1.get_commit_parents(OID_1)
            self.assertIn("--end-of-options", r1.calls[0].args)
            self.assertEqual(r1.calls[0].args[-1], "--")

            _, _, r2, p2 = self._make_bare_provider(tmp)
            r2.queue_response(returncode=0, stdout="")
            with self.assertRaises(CommitFileProviderError):
                p2.get_commit_parents(OID_1)

            _, _, r3, p3 = self._make_bare_provider(tmp)
            r3.queue_response(returncode=0, stdout=f"{OID_1} {OID_2}\n")
            r3.queue_response(returncode=1, stderr="missing object")
            with self.assertRaises(ShallowHistoryBoundaryError):
                p3.read_pre_image(OID_1, "f.py")

            _, _, r4, p4 = self._make_bare_provider(tmp)
            r4.queue_response(returncode=0, stdout=f"{OID_3}\n")
            r4.queue_response(returncode=0, stdout=f"parent {OID_2}\n\n")
            with self.assertRaises(ShallowHistoryBoundaryError):
                p4.assert_linear_parent_chain(OID_1, OID_3)

            gd, _, r5, p5 = self._make_bare_provider(tmp)
            shallow = gd / "shallow"
            shallow.write_text(f"{OID_3}\n", encoding="utf-8")
            self.addCleanup(lambda p=shallow: p.unlink()
                            if p.exists() else None)
            r5.queue_response(returncode=0, stdout=f"{OID_3} {OID_2}\n")
            r5.queue_response(returncode=0, stdout=f"parent {OID_2}\n\n")
            with self.assertRaises(ShallowHistoryBoundaryError):
                p5.assert_linear_parent_chain(OID_1, OID_3)

    def test_fake_runner_plumbing_failures_isolated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, _, r, p = self._make_bare_provider(tmp)
            r.queue_response(returncode=128, stderr="bad range")
            with self.assertRaises(CommitFileProviderError):
                p.assert_linear_parent_chain(OID_1, OID_3)

            _, _, r, p = self._make_bare_provider(tmp)
            r.queue_response(returncode=128, stderr="bad tree")
            with self.assertRaises(CommitFileProviderError):
                p.get_tree_index(OID_1)

            _, _, r, p = self._make_bare_provider(tmp)
            r.queue_response(returncode=128, stderr="diff fail")
            with self.assertRaises(CommitFileProviderError):
                p.diff_trees(OID_1, OID_2)
            self.assertIn("--end-of-options", r.calls[0].args)

            _, _, r, p = self._make_bare_provider(tmp)
            r.queue_response(returncode=0, stdout=f"{OID_1}\n")
            r.queue_response(returncode=0, stdout="")  # cat-file commit
            r.queue_response(returncode=128, stderr="root diff fail")
            with self.assertRaises(CommitFileProviderError):
                p.diff_commit(OID_1)

            _, _, r, p = self._make_bare_provider(tmp)
            r.queue_response(returncode=1)
            r.queue_response(returncode=128, stderr="not found")
            with self.assertRaises(CommitFileProviderError):
                p.resolve_commit_oid(OID_1)

            _, _, r, p = self._make_bare_provider(tmp)
            r.queue_response(returncode=0,
                             stdout=f"100644 blob {OID_2} 4\ta.py\x00")
            p.get_tree_index(OID_1)
            r.queue_response(returncode=128, stderr="corrupt blob")
            with self.assertRaises(CommitFileProviderError) as ctx:
                p.read_blob_text(OID_1, "a.py")
            self.assertEqual(ctx.exception.error_code, "CAT_FILE_FAILED")

    def test_uncached_cat_file_timeout_and_corrupt_blob_fail_closed(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # cat-file -s timeout raises CAT_FILE_TIMEOUT (not None).
            _, _, r1, p1 = self._make_bare_provider(tmp)
            r1.queue_response(returncode=124, timed_out=True, stderr="timeout")
            with self.assertRaises(CommitFileProviderError) as ctx1:
                p1.read_blob_text(OID_1, "a.py")
            self.assertEqual(ctx1.exception.error_code, "CAT_FILE_TIMEOUT")

            # cat-file -s fails on existing blob (corrupt/promisor miss).
            _, _, r2, p2 = self._make_bare_provider(tmp)
            r2.queue_response(returncode=128, stderr="promisor fetch failed")
            r2.queue_response(returncode=0,
                              stdout=f"100644 blob {OID_2}\ta.py\x00")
            with self.assertRaises(CommitFileProviderError) as ctx2:
                p2.read_blob_text(OID_1, "a.py")
            self.assertEqual(ctx2.exception.error_code, "COMMIT_NOT_FOUND")

            # cat-file blob timeout (max_bytes=None) raises CAT_FILE_TIMEOUT.
            _, _, r3, p3 = self._make_bare_provider(tmp)
            r3.queue_response(returncode=124, timed_out=True, stderr="timeout")
            with self.assertRaises(CommitFileProviderError) as ctx3:
                p3.read_blob_text(OID_1, "a.py", max_bytes=None)
            self.assertEqual(ctx3.exception.error_code, "CAT_FILE_TIMEOUT")

            # cat-file blob corrupt on existing entry fails closed (not None).
            _, _, r4, p4 = self._make_bare_provider(tmp)
            r4.queue_response(returncode=128, stderr="bad object")
            r4.queue_response(returncode=0,
                              stdout=f"100644 blob {OID_2}\ta.py\x00")
            with self.assertRaises(CommitFileProviderError) as ctx4:
                p4.read_blob_text(OID_1, "a.py", max_bytes=None)
            self.assertEqual(ctx4.exception.error_code, "CAT_FILE_FAILED")

            # Indexed cat-file blob timeout also fails closed.
            _, _, r5, p5 = self._make_bare_provider(tmp)
            r5.queue_response(returncode=0,
                              stdout=f"100644 blob {OID_2} 4\ta.py\x00")
            p5.get_tree_index(OID_1)
            r5.queue_response(returncode=124, timed_out=True, stderr="timeout")
            with self.assertRaises(CommitFileProviderError) as ctx5:
                p5.read_blob_text(OID_1, "a.py")
            self.assertEqual(ctx5.exception.error_code, "CAT_FILE_TIMEOUT")

            # Uncached cat-file failure returns None when ls-tree says absent
            # or non-blob (e.g. directory tree).
            _, _, r6, p6 = self._make_bare_provider(tmp)
            r6.queue_response(returncode=128, stderr="missing")
            r6.queue_response(returncode=0, stdout="")
            self.assertIsNone(p6.read_blob_text(OID_1, "absent.py"))

            _, _, r7, p7 = self._make_bare_provider(tmp)
            r7.queue_response(returncode=128, stderr="is a tree")
            r7.queue_response(returncode=0,
                              stdout=f"040000 tree {OID_2}\tsubdir\x00")
            self.assertIsNone(p7.read_blob_text(OID_1, "subdir"))


class WorkingTreeFileProviderTest(unittest.TestCase):
    """Tests live-disk post-images paired with `HEAD` blobs & containment."""

    def test_working_tree_read_pairs_globs_deps_and_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as outer:
            outside = Path(outer) / "outside_secret.txt"
            outside.write_text("SECRET!", encoding="utf-8")
            outside_dir = Path(outer) / "outside_dir"
            outside_dir.mkdir()
            (outside_dir / "leak.txt").write_text("LEAK!", encoding="utf-8")

            repo_dir = Path(outer) / "repo"
            with TempGitRepo(repo_dir, ref_format="files") as repo:
                repo.commit_file("src/a.py", "import b\nOLD = 1\n",
                                 "c1\n\nBug: 1\nTest: N/A")
                repo.commit_file("src/b.py", "VAL = 1\n",
                                 "c2\n\nBug: 1\nTest: N/A")
                head = repo.head_sha()

                # Dirty working-tree edits & deletions + untracked empty file.
                repo.write_file("src/b.py", "VAL = 2  # uncommitted\n")
                repo.write_file("src/empty.py", "")
                repo.write_file("src/café_🚀.py", "MSG = 'π'\n")
                bad_bin = repo.path / "bad.bin"
                bad_bin.write_bytes(b"\xff\xfe")

                wt = WorkingTreeFileProvider(repo.path)
                self.assertEqual(wt.worktree_root, repo.path.resolve())
                self.assertIsInstance(wt.git_provider,
                                      GitBlobCommitFileProvider)

                # Pre-image reads HEAD blob; post-image reads live disk!
                self.assertEqual(
                    wt.read_pre_image(WORKING_TREE_REF, "src/b.py"),
                    "VAL = 1\n")
                self.assertEqual(
                    wt.read_post_image(WORKING_TREE_REF, "src/b.py"),
                    "VAL = 2  # uncommitted\n",
                )
                pair = wt.read_file_pair(WORKING_TREE_REF,
                                         old_path="src/b.py",
                                         new_path="src/b.py")
                self.assertEqual(pair.pre_text, "VAL = 1\n")
                self.assertEqual(pair.post_text, "VAL = 2  # uncommitted\n")
                self.assertIsNotNone(pair.pre_blob_oid)
                self.assertIsNotNone(pair.post_blob_oid)
                self.assertFalse(pair.is_root_commit)

                # Commit SHA calls delegate cleanly to Git blobs (not disk).
                self.assertEqual(wt.read_blob_text(head, "src/b.py"),
                                 "VAL = 1\n")
                self.assertTrue(wt.file_exists(head, "src/b.py"))
                self.assertFalse(wt.file_exists(head, "src/café_🚀.py"))
                self.assertTrue(
                    wt.file_exists(WORKING_TREE_REF, "src/café_🚀.py"))
                self.assertIsNone(
                    wt.read_blob_text(WORKING_TREE_REF, "src/missing.py"))
                self.assertEqual(
                    wt.read_blob_text(WORKING_TREE_REF,
                                      "src/b.py",
                                      max_bytes=None),
                    "VAL = 2  # uncommitted\n",
                )
                self.assertEqual(wt.diff_trees(head, head), ())
                self.assertEqual(
                    wt.glob_nonempty_files(head, "src/*.py"),
                    ("src/a.py", "src/b.py"),
                )
                self.assertEqual(
                    wt.glob_nonempty_files(WORKING_TREE_REF, "src/*.py"),
                    ("src/a.py", "src/b.py", "src/café_🚀.py"),
                )
                self.assertEqual(
                    wt.read_pre_image(head, "src/a.py"),
                    "import b\nOLD = 1\n",
                )
                self.assertEqual(
                    wt.read_file_pair(head,
                                      old_path="src/b.py",
                                      new_path="src/b.py").post_text,
                    "VAL = 1\n",
                )

                # Size cap and strict UTF-8 decoding errors.
                with self.assertRaises(BlobTooLargeError):
                    wt.read_blob_text(WORKING_TREE_REF, "src/b.py", max_bytes=3)
                with self.assertRaises(CommitFileProviderError):
                    wt.read_blob_text(WORKING_TREE_REF,
                                      "bad.bin",
                                      encoding_errors="strict")
                self.assertIsNone(
                    sha256_bounded_file(repo.path / "src/b.py", max_bytes=2))
                self.assertIsNone(
                    sha256_bounded_file(repo.path / "nope.py", max_bytes=100))

                # Symlink escape & `.git` metadata containment checks.
                escape_file = repo.path / "escape_link.txt"
                os.symlink(outside, escape_file)
                escape_dir = repo.path / "escape_dir"
                os.symlink(outside_dir, escape_dir)
                in_link = repo.path / "safe_link.py"
                os.symlink(repo.path / "src/b.py", in_link)
                broken_link = repo.path / "broken_link.py"
                os.symlink(repo.path / "src/does_not_exist.py", broken_link)
                self.assertTrue(wt.file_exists(WORKING_TREE_REF,
                                               "safe_link.py"))
                self.assertFalse(
                    wt.file_exists(WORKING_TREE_REF, "broken_link.py"))
                if hasattr(os, "geteuid") and os.geteuid() != 0:
                    unreadable = repo.path / "secret_mode0.txt"
                    unreadable.write_text("hi", encoding="utf-8")
                    unreadable.chmod(0o000)
                    self.addCleanup(lambda p=unreadable: p.chmod(0o644)
                                    if p.exists() else None)
                    with self.assertRaises(CommitFileProviderError):
                        wt.read_blob_text(WORKING_TREE_REF, "secret_mode0.txt")
                    unreadable.chmod(0o644)
                    unreadable.unlink()
                    shallow_bad = repo.resolve_common_dir() / "shallow"
                    shallow_bad.write_text(f"{OID_1}\n", encoding="utf-8")
                    shallow_bad.chmod(0o000)
                    self.addCleanup(lambda p=shallow_bad: (p.chmod(
                        0o644), p.unlink()) if p.exists() else None)
                    with self.assertRaises(CommitFileProviderError):
                        read_shallow_oids(wt.git_provider.layout)
                    shallow_bad.chmod(0o644)
                    shallow_bad.unlink()
                with self.assertRaises(PathContainmentError):
                    resolve_contained_worktree_path(repo.path,
                                                    "escape_link.txt")
                with self.assertRaises(PathContainmentError):
                    resolve_contained_worktree_path(repo.path,
                                                    "escape_dir/leak.txt")
                with self.assertRaises(PathContainmentError):
                    resolve_contained_worktree_path(repo.path, ".git/HEAD")
                with self.assertRaises(PathContainmentError):
                    wt.file_exists(WORKING_TREE_REF, "../outside_secret.txt")

                # Snapshot view excludes escaping symlinks & runs dep graph.
                wt_view = wt.build_tree_snapshot_view(WORKING_TREE_REF)
                self.assertNotIn("escape_link.txt", wt_view.paths)
                self.assertNotIn("escape_dir/leak.txt", wt_view.paths)
                self.assertIsNone(wt_view.read_text("escape_link.txt"))
                self.assertEqual(
                    wt.stateful_dependency_paths(WORKING_TREE_REF,
                                                 ["src/a.py"]),
                    frozenset({"src/b.py"}),
                )
                d_wt = wt.dependency_tree_digest(WORKING_TREE_REF, ["src/a.py"])
                d_head = wt.dependency_tree_digest(head, ["src/a.py"])
                self.assertNotEqual(d_wt, d_head)
                self.assertIsNotNone(wt.build_tree_snapshot_view(head))

    def test_unborn_head_repository_pre_image_is_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = TempGitRepo(Path(tmp) / "unborn", ref_format="files")
            repo.init(initial_commit_msg=None)
            repo.write_file("hello.py", "x = 1\n")
            wt = WorkingTreeFileProvider(repo.path)
            self.assertFalse(wt.has_base_commit())
            self.assertTrue(wt.is_symbolic_head_unborn())
            self.assertEqual(wt.read_pre_image(WORKING_TREE_REF, "hello.py"),
                             "")
            pair = wt.read_file_pair(WORKING_TREE_REF,
                                     old_path="hello.py",
                                     new_path="hello.py")
            self.assertTrue(pair.is_root_commit)
            self.assertEqual(pair.pre_text, "")
            self.assertEqual(pair.post_text, "x = 1\n")
            # Smoke-check frozen metadata classes.
            self.assertEqual(
                CommitParentsInfo(OID_1, (), False, True).commit_sha, OID_1)
            self.assertEqual(
                TreeDiffEntry("A", None, "a.py", None, OID_1).path, "a.py")
            self.assertIsInstance(pair, PrePostFilePair)


class _CountingSubprocessRunner(SubprocessRunner):
    """Wraps `SubprocessRunner` recording invoked argv sequences."""

    def __init__(self) -> None:
        super().__init__()
        self.commands: list[list[str]] = []

    def run(self, cmd, **kwargs) -> ProcessResult:  # type: ignore[override]
        self.commands.append(list(cmd))
        return super().run(cmd, **kwargs)


class QaReviewProviderRegressionTest(unittest.TestCase):
    """Targeted regression tests verifying QA review fixes [265]..[290]."""

    def test_in_tree_git_symlink_and_case_variant_blocked(self) -> None:
        with TempGitRepo(ref_format="files") as repo:
            repo.commit_file("src/a.py", "X = 1\n", "c1\n\nBug: 1\nTest: N/A")
            # Raw case-variant `.GIT/config` rejected even on Linux.
            with self.assertRaises(PathContainmentError):
                resolve_contained_worktree_path(repo.path, ".GIT/config")
            with self.assertRaises(PathContainmentError):
                resolve_contained_worktree_path(repo.path, "sub/.Git/HEAD")
            # Symlink pointing inside `.git/` rejected and skipped on scans.
            leak_file = repo.path / "leak_config.txt"
            os.symlink(repo.path / ".git/config", leak_file)
            git_dir_link = repo.path / "git_link"
            os.symlink(repo.path / ".git", git_dir_link)
            wt = WorkingTreeFileProvider(repo.path)
            with self.assertRaises(PathContainmentError):
                wt.read_blob_text(WORKING_TREE_REF, "leak_config.txt")
            with self.assertRaises(PathContainmentError):
                wt.read_blob_text(WORKING_TREE_REF, "git_link/HEAD")
            with self.assertRaises(PathContainmentError):
                wt.file_exists(WORKING_TREE_REF, "leak_config.txt")
            scanned = iter_contained_worktree_files(repo.path)
            self.assertNotIn("leak_config.txt", scanned)
            self.assertNotIn("git_link/HEAD", scanned)
            view = wt.build_tree_snapshot_view(WORKING_TREE_REF)
            self.assertNotIn("leak_config.txt", view.paths)
            self.assertNotIn("git_link/HEAD", view.paths)
            self.assertEqual(wt.glob_nonempty_files(WORKING_TREE_REF, "leak*"),
                             ())

    def test_clean_worktree_git_blob_oid_and_digest_parity(self) -> None:
        with TempGitRepo(ref_format="files") as repo:
            repo.commit_file("src/a.py", "import b\n",
                             "c1\n\nBug: 1\nTest: N/A")
            repo.commit_file("src/b.py", "VAL = 1\n", "c2\n\nBug: 1\nTest: N/A")
            head = repo.head_sha()
            wt = WorkingTreeFileProvider(repo.path)
            # Clean tree: `pre_blob_oid == post_blob_oid` AND `d_wt == d_head`!
            clean_pair = wt.read_file_pair(WORKING_TREE_REF,
                                           old_path="src/b.py",
                                           new_path="src/b.py")
            self.assertEqual(clean_pair.pre_blob_oid, clean_pair.post_blob_oid)
            self.assertEqual(len(clean_pair.post_blob_oid or ""), 40)
            d_head = wt.dependency_tree_digest(head, ["src/a.py"])
            d_wt_clean = wt.dependency_tree_digest(WORKING_TREE_REF,
                                                   ["src/a.py"])
            self.assertEqual(d_wt_clean, d_head)
            # Now mutate `src/b.py` on disk and confirm digest changes.
            repo.write_file("src/b.py", "VAL = 2\n")
            d_wt_dirty = wt.dependency_tree_digest(WORKING_TREE_REF,
                                                   ["src/a.py"])
            self.assertNotEqual(d_wt_dirty, d_head)
            dirty_pair = wt.read_file_pair(WORKING_TREE_REF,
                                           old_path="src/b.py",
                                           new_path="src/b.py")
            self.assertNotEqual(dirty_pair.pre_blob_oid,
                                dirty_pair.post_blob_oid)

            # SHA-256 object format detection & Git blob OID framing helpers.
            self.assertEqual(len(git_blob_oid_bytes(b"hi\n")), 40)
            sha256_oid = git_blob_oid_bytes(b"hi\n", object_format="sha256")
            self.assertEqual(len(sha256_oid), 64)
            self.assertEqual(
                parse_object_format_from_config(
                    "[core]\n\tbare = false\n[extensions]\n"
                    "\tobjectFormat = sha256 # comment\n"),
                "sha256",
            )
            self.assertEqual(parse_object_format_from_config("[core]\n"),
                             "sha1")
            tmp_f = repo.path / "probe.bin"
            tmp_f.write_bytes(b"hi\n")
            self.assertEqual(
                git_blob_oid_bounded_file(tmp_f,
                                          max_bytes=100,
                                          object_format="sha256"),
                sha256_oid,
            )
            self.assertIsNone(git_blob_oid_bounded_file(tmp_f, max_bytes=-1))

    def test_worktree_scan_cap_gitignore_and_lazy_oid_map(self) -> None:
        with TempGitRepo(ref_format="files") as repo:
            repo.commit_file(".gitignore", "build/\n*.tmp\n",
                             "ig\n\nBug: 1\nTest: N/A")
            repo.commit_file("src/a.py", "import b\n", "a\n\nBug: 1\nTest: N/A")
            repo.commit_file("src/b.py", "V = 1\n", "b\n\nBug: 1\nTest: N/A")
            repo.commit_file("src/untouched.py", "BIG = 1\n",
                             "u\n\nBug: 1\nTest: N/A")
            repo.write_file("build/out.py", "noise\n")
            repo.write_file("scratch.tmp", "noise\n")
            # `.gitignore` outputs excluded from `WorkingTreeFileProvider`.
            wt = WorkingTreeFileProvider(repo.path)
            view = wt.build_tree_snapshot_view(WORKING_TREE_REF)
            self.assertNotIn("build/out.py", view.paths)
            self.assertNotIn("scratch.tmp", view.paths)
            self.assertIsInstance(view.blob_oids, LazyWorktreeOidMap)
            assert isinstance(view.blob_oids, LazyWorktreeOidMap)
            self.assertEqual(view.blob_oids.computed_count, 0)
            # `stateful_dependency_paths` reads ZERO OIDs via `LazyWorktreeOidMap`.
            self.assertEqual(
                wt.stateful_dependency_paths(WORKING_TREE_REF, ["src/a.py"]),
                frozenset({"src/b.py"}),
            )
            self.assertEqual(view.blob_oids.computed_count, 0)
            # Accessing one path hashes only that path (never untouched.py).
            _ = view.blob_oids["src/b.py"]
            self.assertEqual(view.blob_oids.computed_count, 1)
            with self.assertRaises(KeyError):
                _ = view.blob_oids["missing.py"]
            self.assertIn("src/b.py", list(view.blob_oids))
            self.assertGreaterEqual(len(view.blob_oids), 3)

            # Failing closed when file count exceeds `max_files` cap.
            with self.assertRaises(CommitFileProviderError) as ctx_walk:
                iter_contained_worktree_files(repo.path, max_files=2)
            self.assertEqual(ctx_walk.exception.error_code,
                             "WORKTREE_SCAN_LIMIT_EXCEEDED")
            wt_capped = WorkingTreeFileProvider(repo.path, max_scan_files=1)
            with self.assertRaises(CommitFileProviderError) as ctx_ls:
                wt_capped.build_tree_snapshot_view(WORKING_TREE_REF)
            self.assertEqual(ctx_ls.exception.error_code,
                             "WORKTREE_SCAN_LIMIT_EXCEEDED")
            with self.assertRaises(ValueError):
                iter_contained_worktree_files(repo.path, max_files=-1)
            with self.assertRaises(ValueError):
                WorkingTreeFileProvider(repo.path, max_scan_files=-1)

    def test_literal_u_fffd_and_crlf_parity_loose_and_packed(self) -> None:
        with TempGitRepo(ref_format="files") as repo:
            # Valid UTF-8 containing literal U+FFFD (\xef\xbf\xbd).
            fffd_bytes = "err=\ufffd\nok\n".encode("utf-8")
            crlf_bytes = b"line1\r\nline2\r\n"
            trunc_bytes = b"\xf0\x9f\x9a"  # truncated 4-byte UTF-8 sequence
            (repo.path / "literal_fffd.txt").write_bytes(fffd_bytes)
            (repo.path / "crlf.txt").write_bytes(crlf_bytes)
            (repo.path / "trunc.bin").write_bytes(trunc_bytes)
            repo.git.run_git(["add", "."], cwd=repo.path, check=True)
            repo.git.commit("UTF8 edge cases\n\nBug: 1\nTest: N/A",
                            cwd=repo.path,
                            check=True)
            head = repo.head_sha()

            for stage in ("loose", "packed"):
                if stage == "packed":
                    repo.git.run_git(["gc", "--prune=now", "--quiet"],
                                     cwd=repo.path,
                                     check=True)
                wt = WorkingTreeFileProvider(repo.path)
                # Literal U+FFFD passes strict UTF-8 in BOTH uncached & cached.
                self.assertEqual(
                    wt.read_blob_text(head,
                                      "literal_fffd.txt",
                                      encoding_errors="strict"),
                    "err=\ufffd\nok\n",
                )
                # CRLF parity between HEAD pre-image and live-disk post-image!
                pair = wt.read_file_pair(WORKING_TREE_REF,
                                         old_path="crlf.txt",
                                         new_path="crlf.txt")
                self.assertEqual(pair.pre_text, "line1\r\nline2\r\n")
                self.assertEqual(pair.post_text, "line1\r\nline2\r\n")
                self.assertEqual(pair.pre_blob_oid, pair.post_blob_oid)
                # Invalid truncated sequence MUST fail closed in strict mode.
                with self.assertRaises(CommitFileProviderError):
                    wt.read_blob_text(head,
                                      "trunc.bin",
                                      encoding_errors="strict")
                # Also verify cached indexed path passes same checks.
                wt.git_provider.get_tree_index(head)
                self.assertEqual(
                    wt.read_blob_text(head,
                                      "literal_fffd.txt",
                                      encoding_errors="strict"),
                    "err=\ufffd\nok\n",
                )
                self.assertEqual(wt.read_blob_text(head, "crlf.txt"),
                                 "line1\r\nline2\r\n")
                with self.assertRaises(CommitFileProviderError):
                    wt.read_blob_text(head,
                                      "trunc.bin",
                                      encoding_errors="strict")
            # Non-existent/invalid loose OID returns None cleanly.
            self.assertIsNone(
                read_loose_blob_bytes(wt.git_provider.layout, "bad"))

    def test_strict_abc_signatures_negative_bounds_and_invalid_base_ref(
            self) -> None:
        with TempGitRepo(ref_format="files") as repo:
            head = repo.head_sha()
            wt = WorkingTreeFileProvider(repo.path)
            with self.assertRaises(TypeError):
                wt.read_post_image("initial.txt")  # type: ignore[call-arg]
            with self.assertRaises(TypeError):
                wt.read_pre_image("initial.txt")  # type: ignore[call-arg]
            with self.assertRaises(TypeError):
                wt.read_post_image()  # type: ignore[call-arg]
            with self.assertRaises(ValueError):
                wt.read_blob_text(WORKING_TREE_REF, "initial.txt", max_bytes=-2)
            with self.assertRaises(ValueError):
                wt.read_blob_text(head, "initial.txt", max_bytes=-2)
            with self.assertRaises(ValueError):
                wt.build_tree_snapshot_view(WORKING_TREE_REF, max_blob_bytes=-1)
            with self.assertRaises(ValueError):
                wt.git_provider.build_tree_snapshot_view(head,
                                                         max_blob_bytes=-1)
            # Invalid custom base_ref fails closed instead of pretending unborn.
            wt_bad = WorkingTreeFileProvider(repo.path,
                                             base_ref="nonexistent-branch")
            with self.assertRaises(CommitFileProviderError) as ctx:
                wt_bad.read_pre_image(WORKING_TREE_REF, "initial.txt")
            self.assertEqual(ctx.exception.error_code, "COMMIT_NOT_FOUND")
            with self.assertRaises(CommitFileProviderError) as ctx2:
                wt_bad.read_file_pair(WORKING_TREE_REF,
                                      old_path="initial.txt",
                                      new_path="initial.txt")
            self.assertEqual(ctx2.exception.error_code, "COMMIT_NOT_FOUND")

    def test_ambiguous_branch_ref_validation_and_lookup_tree_path(self) -> None:
        with self.assertRaises(CommitFileProviderError):
            validate_git_ref("a..b")
        with self.assertRaises(CommitFileProviderError):
            validate_git_ref("^HEAD")
        self.assertFalse(is_null_oid("0" * 45))
        self.assertTrue(is_null_oid("0" * 40))
        self.assertTrue(is_null_oid("0" * 64))
        with self.assertRaises(CommitFileProviderError):
            parse_diff_tree_z(f":100644 100644 nothex {OID_1} M\x00a.py\x00")
        # Type-change (`T`) entry between regular file and symlink.
        tc = parse_diff_tree_z(
            f":100644 120000 {OID_1} {OID_2} T\x00link.py\x00")
        self.assertEqual(tc[0].status, "T")
        self.assertEqual(tc[0].new_path, "link.py")

        # Malformed glob bracket expressions never crash with `re.error`.
        for pat in ("[]", "[!]", "[z-a]", "[\\]", "[]]", "[!a-z", "[!]]"):
            self.assertIsInstance(glob_match_posix("a.py", pat), bool)

        with TempGitRepo(ref_format="files") as repo:
            repo.commit_file("tools/a.py", "X = 1\n", "c1\n\nBug: 1\nTest: N/A")
            repo.create_branch("tools", start_point=repo.head_sha())
            head = repo.head_sha()
            prov = GitBlobCommitFileProvider(repo.path)
            # Directory path returns None BOTH uncached AND cached.
            self.assertIsNone(prov.lookup_single_blob_oid(head, "tools"))
            self.assertEqual(
                len(prov.lookup_single_blob_oid(head, "tools/a.py") or ""), 40)
            prov.get_tree_index(head)
            self.assertIsNone(prov.lookup_single_blob_oid(head, "tools"))

            # Run from inside `repo.path` where dir `tools/` collides with branch
            # `tools` — verifies `--end-of-options ... --` disambiguation.
            orig_cwd = os.getcwd()
            os.chdir(repo.path)
            self.addCleanup(os.chdir, orig_cwd)
            self.assertEqual(prov.get_commit_parents("tools").commit_sha, head)
            self.assertEqual(prov.diff_trees("tools", head), ())

    def test_snapshot_view_stays_pinned_after_head_moves_and_clear(
            self) -> None:
        with TempGitRepo(ref_format="files") as repo:
            repo.commit_file("src/x.py", "V = 1\n", "v1\n\nBug: 1\nTest: N/A")
            prov = GitBlobCommitFileProvider(repo.path)
            view_v1 = prov.build_tree_snapshot_view("HEAD")
            repo.commit_file("src/x.py", "V = 2\n", "v2\n\nBug: 1\nTest: N/A")
            prov.clear_caches()
            self.assertEqual(view_v1.read_text("src/x.py"), "V = 1\n")

    def test_blob_cache_hit_and_eviction_call_counts(self) -> None:
        with TempGitRepo(ref_format="files") as repo:
            repo.commit_file("a.py", "A = 1\n", "a\n\nBug: 1\nTest: N/A")
            repo.commit_file("b.py", "B = 2\n", "b\n\nBug: 1\nTest: N/A")
            head = repo.head_sha()
            runner = _CountingSubprocessRunner()
            prov = GitBlobCommitFileProvider(repo.path,
                                             runner=runner,
                                             blob_cache_size=1)
            prov.get_tree_index(head)
            runner.commands.clear()
            self.assertEqual(prov.read_blob_text(head, "a.py"), "A = 1\n")
            self.assertEqual(len(runner.commands), 1)
            # Cache hit makes ZERO new `git` calls.
            self.assertEqual(prov.read_blob_text(head, "a.py"), "A = 1\n")
            self.assertEqual(len(runner.commands), 1)
            # Reading `b.py` evicts `a.py` (`blob_cache_size=1`).
            self.assertEqual(prov.read_blob_text(head, "b.py"), "B = 2\n")
            self.assertEqual(len(runner.commands), 2)
            # Re-reading `a.py` invokes `git cat-file` again.
            self.assertEqual(prov.read_blob_text(head, "a.py"), "A = 1\n")
            self.assertEqual(len(runner.commands), 3)

    def test_reftable_backend_when_supported(self) -> None:
        if not TempGitRepo.supports_reftable():
            self.skipTest("git version does not support reftable backend")
        with TempGitRepo(ref_format="reftable") as repo:
            repo.commit_file("src/m.py", "X = 1\n", "m\n\nBug: 1\nTest: N/A")
            prov = GitBlobCommitFileProvider(repo.path)
            self.assertEqual(prov.read_blob_text("HEAD", "src/m.py"), "X = 1\n")
            wt = WorkingTreeFileProvider(repo.path)
            self.assertEqual(wt.read_pre_image(WORKING_TREE_REF, "src/m.py"),
                             "X = 1\n")

    def test_bot_review_regressions_ag43976700(self) -> None:
        from lib.commit_provider_types import (
            CommitFileProviderError,
            MergeCommitInChainError,
            PathContainmentError,
        )
        from lib.commit_tree_index import (
            parse_object_format_from_config,
            validate_git_ref,
        )
        from lib.git_blob_io import check_uncached_blob_size
        from lib.git_commit_history import (
            inspect_commit_parents,
            require_linear_parent,
            resolve_first_parent,
        )
        from lib.worktree_fs_io import detect_repo_object_format

        # 1. PathContainmentError default remediation & validate_git_ref echoes.
        err = PathContainmentError("bad path")
        self.assertTrue(err.remediation)
        with self.assertRaises(CommitFileProviderError) as ctx:
            validate_git_ref("bad\x00ref")
        self.assertIn("bad\\x00ref", str(ctx.exception))
        self.assertTrue(ctx.exception.remediation)

        # 2. INI parsing via git_primitives (quoted, inline, comments, last-wins).
        cfg_txt = (
            '[extensions] # comment\n'
            '  objectFormat = "sha256"\n'
            '[extensions] objectFormat = sha1 ; last wins\n'
        )
        self.assertEqual(parse_object_format_from_config(cfg_txt), "sha1")
        self.assertEqual(
            parse_object_format_from_config(
                '[extensions] objectFormat = "sha256"\n'),
            "sha256",
        )

        # 3. `git clone --depth=N` true root commit in `.git/shallow`.
        with TempGitRepo() as repo:
            repo.commit_file("a.txt", "hi\n", "c1\n\nBug: 1\nTest: N/A")
            prov = GitBlobCommitFileProvider(repo.path)
            root_sha = prov._run_git(
                ["rev-list", "--max-parents=0", "HEAD"]).stdout.strip().splitlines()[0]
            (prov.layout.commondir / "shallow").write_text(
                f"{root_sha}\n", encoding="utf-8")
            info = inspect_commit_parents(
                prov.layout, prov._run_git, root_sha, {})
            self.assertTrue(info.is_root_commit)
            self.assertFalse(info.is_shallow_graft)
            # Shallow-grafted merge commit raises MergeCommitInChainError.
            p1, p2 = "a" * 40, "b" * 40
            def _run(argv: list[str]) -> ProcessResult:
                if argv[0] == "rev-list":
                    return ProcessResult(tuple(argv), 0, f"{root_sha}\n", "", 0.0, False)
                return ProcessResult(
                    tuple(argv), 0,
                    f"tree {'c'*40}\nparent {p1}\nparent {p2}\n\nmsg\n",
                    "", 0.0, False)
            with self.assertRaises(MergeCommitInChainError):
                require_linear_parent(
                    prov.layout, _run, lambda _: False, root_sha, {})
            with self.assertRaises(ShallowHistoryBoundaryError):
                resolve_first_parent(
                    prov.layout, _run, lambda _: False, root_sha, {})

            # `detect_repo_object_format` via `load_git_config` (follows [include]).
            inc = prov.layout.commondir / "inc.cfg"
            inc.write_text('[extensions]\n\tobjectFormat = "sha256"\n',
                           encoding="utf-8")
            cfg = prov.layout.commondir / "config"
            cfg.write_text(
                cfg.read_text(encoding="utf-8") +
                f"\n[include]\n\tpath = {inc.name}\n",
                encoding="utf-8")
            self.assertEqual(detect_repo_object_format(prov.layout), "sha256")

            # `check_uncached_blob_size` distinguishes CAT_FILE_FAILED.
            def _run_bad_blob(argv: list[str]) -> ProcessResult:
                if argv[:2] == ["cat-file", "-s"]:
                    return ProcessResult(tuple(argv), 128, "", "corrupt", 0.0, False)
                if argv[0] == "ls-tree":
                    return ProcessResult(
                        tuple(argv), 0,
                        f"100644 blob {'d'*40}\ta.txt\x00", "", 0.0, False)
                if argv[:2] == ["cat-file", "-t"]:
                    return ProcessResult(tuple(argv), 0, "commit\n", "", 0.0, False)
                return ProcessResult(tuple(argv), 1, "", "unexpected", 0.0, False)
            with self.assertRaises(CommitFileProviderError) as cerr:
                check_uncached_blob_size(_run_bad_blob, "HEAD", "a.txt", 1024)
            self.assertEqual(cerr.exception.error_code, "CAT_FILE_FAILED")

    def test_working_tree_file_provider_is_symlink_checks_parent_containment(
            self) -> None:
        msg = "c\n\nBug: 1\nTest: N/A"
        with TempGitRepo() as repo:
            (repo.path / "stray").mkdir(parents=True, exist_ok=True)
            (repo.path / "stray" / "real.tla").write_text("ok\n",
                                                          encoding="utf-8")
            os.symlink("/etc/passwd", repo.path / "stray" / "evil.tla")
            os.symlink("missing.tla", repo.path / "stray" / "broken.tla")
            os.symlink("/etc", repo.path / "escape_dir")
            os.symlink(".git", repo.path / "git_link")
            repo.git.add(["stray/real.tla", "stray/broken.tla"],
                         cwd=repo.path,
                         check=True)
            repo.git.commit(msg, cwd=repo.path, check=True)

            wt = WorkingTreeFileProvider(repo.path)
            self.assertTrue(wt.has_base_commit())
            self.assertFalse(wt.is_symbolic_head_unborn())
            self.assertFalse(wt.is_symlink(WORKING_TREE_REF, "stray/real.tla"))
            self.assertFalse(
                wt.is_symlink(WORKING_TREE_REF, "stray/absent.tla"))
            self.assertTrue(wt.is_symlink(WORKING_TREE_REF, "stray/evil.tla"))
            self.assertTrue(
                wt.is_symlink(WORKING_TREE_REF, "stray/broken.tla"))
            self.assertFalse(wt.is_symlink("HEAD", "stray/real.tla"))
            self.assertTrue(wt.is_symlink("HEAD", "stray/broken.tla"))
            with self.assertRaises(PathContainmentError):
                wt.is_symlink(WORKING_TREE_REF, "escape_dir/passwd")
            with self.assertRaises(PathContainmentError):
                wt.is_symlink(WORKING_TREE_REF, ".git/HEAD")
            with self.assertRaises(PathContainmentError):
                wt.is_symlink(WORKING_TREE_REF, "git_link/HEAD")

    def test_read_contained_regular_text(self) -> None:
        with TempGitRepo() as repo:
            repo.write_file("src/ok.txt", "hello world\n")
            repo.write_file("src/big.txt", "x" * 32)
            (repo.path / "src" / "bad.bin").write_bytes(b"\xff\xfe\xfd")
            os.symlink("ok.txt", repo.path / "src" / "sym.txt")
            os.symlink("/etc/passwd", repo.path / "src" / "esc.txt")

            self.assertEqual(
                read_contained_regular_text(repo.path, "src/ok.txt"),
                "hello world\n",
            )
            self.assertIsNone(
                read_contained_regular_text(repo.path, "src/missing.txt"))
            self.assertIsNone(
                read_contained_regular_text(repo.path, "src/ok.txt/child.txt"))
            self.assertIsNone(
                read_contained_regular_text(repo.path, "src"))
            self.assertIsNone(
                read_contained_regular_text(repo.path, "src/sym.txt"))
            with self.assertRaises(PathContainmentError):
                read_contained_regular_text(repo.path, "src/esc.txt")
            with self.assertRaises(PathContainmentError):
                read_contained_regular_text(repo.path, "../outside.txt")
            with self.assertRaises(PathContainmentError):
                read_contained_regular_text(repo.path, ".git/HEAD")
            with self.assertRaises(BlobTooLargeError):
                read_contained_regular_text(repo.path,
                                            "src/big.txt",
                                            max_bytes=16)
            self.assertEqual(
                read_contained_regular_text(repo.path,
                                            "src/bad.bin",
                                            encoding_errors="replace"),
                "\ufffd\ufffd\ufffd",
            )
            with self.assertRaises(CommitFileProviderError) as err:
                read_contained_regular_text(repo.path,
                                            "src/bad.bin",
                                            encoding_errors="strict")
            self.assertEqual(err.exception.error_code, "BLOB_DECODE_ERROR")

    def test_resolve_empty_tree_oid_tiers(self) -> None:
        self.assertEqual(
            resolve_empty_tree_oid("/nonexistent", object_format="sha256"),
            EMPTY_TREE_SHA256,
        )
        fake_hash = FakeGitService(repo_root=Path("/nonexistent"))
        fake_hash.process_runner.register_prefix(
            ("git", "hash-object"),
            ProcessResult(args=(), returncode=0, stdout=f"{EMPTY_TREE_SHA256}\n"),
        )
        self.assertEqual(
            resolve_empty_tree_oid("/nonexistent", git_service=fake_hash),
            EMPTY_TREE_SHA256,
        )
        fake_cfg = FakeGitService(
            repo_root=Path("/nonexistent"),
            config_values={"extensions.objectformat": "sha256"},
        )
        self.assertEqual(
            resolve_empty_tree_oid("/nonexistent", git_service=fake_cfg),
            EMPTY_TREE_SHA256,
        )
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(resolve_empty_tree_oid(tmp), EMPTY_TREE_SHA1)
            with TempGitRepo() as repo:
                cfg = repo.resolve_common_dir() / "config"
                cfg.write_text(
                    cfg.read_text(encoding="utf-8") +
                    '\n[extensions]\n\tobjectFormat = "sha256"\n',
                    encoding="utf-8",
                )
                self.assertEqual(
                    resolve_empty_tree_oid(repo.path),
                    EMPTY_TREE_SHA256,
                )


if __name__ == "__main__":
    unittest.main()
