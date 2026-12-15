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
"""Unit tests for `commands.formal.{common,anchor_parse,receipt_writer}`."""

from __future__ import annotations

import argparse
import errno
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any
import unittest
from unittest import mock

TOOL_DIR = Path(__file__).resolve().parents[2]
for _extra in (TOOL_DIR / "tests", TOOL_DIR / "src"):
    if str(_extra) not in sys.path:
        sys.path.insert(0, str(_extra))

from commands.formal import receipt_writer
from commands.formal.anchor_parse import (
    AuthoringReceiptOptions,
    add_receipt_write_flags,
    load_anchor_bundle,
    parse_inline_anchor,
    receipt_options_from_args,
)
from commands.formal.common import (
    build_toolchain_resolver,
    clean_path_str,
    default_formal_cache_dir,
    open_commit_provider,
    parse_strict_json_file,
    read_bounded_text_file,
    resolve_commit_ref,
    resolve_provider,
    resolve_toolchain,
    run_git_diff_unified,
    utc_timestamp_iso,
    validate_optional_positive_float,
    validate_optional_positive_int,
    validate_positive_float,
    validate_positive_int,
)
from commands.formal.receipt_writer import (
    compute_provenance_for_target,
    write_authoring_proof_receipt,
    write_boundary_receipt,
    write_verdict_json_file,
)
from core.context import ExecutionContext
from core.errors import FormalGateError, UsageError
from core.process import ProcessResult
from lib.commit_file_provider import (
    CommitFileProviderError,
    GitBlobCommitFileProvider,
    PrePostFilePair,
    WORKING_TREE_REF,
    WorkingTreeFileProvider,
)
from lib.formal.receipt_anchor_codec import (
    stateful_hunk_to_dict,
    symbol_anchor_to_dict,
)
from lib.formal.receipt_store import (
    decode_authoring_receipt_json,
    load_authoring_receipt,
)
from testlib.formal_fakes import (
    InMemoryCommitFileProvider,
    make_oid,
    make_stateful_hunk,
    make_symbol_anchor,
)
from testlib.git_repo import TempGitRepo

UNICODE_TAG = "测试_🚀_é"


def _make_state_repo(rel_path: str) -> tuple[TempGitRepo, str, str]:
    repo = TempGitRepo()
    repo.init()
    c1 = repo.commit_file(rel_path, "def transition(x):\n    return x\n", "v1")
    c2 = repo.commit_file(rel_path, "def transition(x):\n    return x + 1\n",
                          "v2")
    return repo, c1, c2


def _make_renamed_repo(old_rel: str, new_rel: str) -> tuple[TempGitRepo, str]:
    repo = TempGitRepo()
    repo.init()
    lines = [f"def helper_{i}(x):\n    return x + {i}\n" for i in range(10)]
    base = "def transition(x):\n    return x\n\n" + "\n".join(lines)
    updated = "def transition(x):\n    return x + 1\n\n" + "\n".join(lines)
    repo.commit_file(old_rel, base, "initial")
    repo.git.run_git(["mv", old_rel, new_rel], cwd=repo.path, check=True)
    repo.write_file(new_rel, updated)
    repo.git.add([new_rel], cwd=repo.path, check=True)
    repo.git.commit("rename and update transition", cwd=repo.path, check=True)
    return repo, repo.head_sha()


class CommonHelpersTest(unittest.TestCase):
    """Covers `commands.formal.common` validation, I/O, and Git helpers."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.ctx = ExecutionContext.for_testing(str(self.tmp))

    def test_utc_timestamp_and_clean_path_str(self) -> None:
        self.assertRegex(utc_timestamp_iso(),
                         r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        self.assertEqual(clean_path_str("  /a/b  ", label="p"), "/a/b")
        for bad in ("", "   ", "a\x00b"):
            with self.subTest(bad=bad):
                with self.assertRaises(UsageError):
                    clean_path_str(bad, label="p")

    def test_default_formal_cache_dir_default_and_override(self) -> None:
        self.assertEqual(
            default_formal_cache_dir(self.ctx),
            self.ctx.config.cache_dir / "formal",
        )
        override = str(self.tmp / f"cache_{UNICODE_TAG}")
        self.assertEqual(default_formal_cache_dir(self.ctx, override),
                         Path(override))

    def test_positive_float_validators(self) -> None:
        self.assertIsNone(validate_optional_positive_float(None, label="f"))
        self.assertEqual(validate_optional_positive_float(2, label="f"), 2.0)
        self.assertEqual(validate_positive_float(2.5, label="f"), 2.5)
        with self.assertRaises(UsageError):
            validate_positive_float(None, label="f")
        for bad_f in (True, False, 0, -1.5, float("nan"), float("inf"), "2"):
            with self.subTest(bad_f=bad_f):
                with self.assertRaises(UsageError):
                    validate_positive_float(
                        bad_f,  # type: ignore[arg-type]
                        label="f",
                    )

    def test_positive_int_validators(self) -> None:
        self.assertIsNone(validate_optional_positive_int(None, label="n"))
        self.assertEqual(validate_optional_positive_int(5, label="n"), 5)
        self.assertEqual(validate_positive_int(3, label="n"), 3)
        with self.assertRaises(UsageError):
            validate_positive_int(None, label="n")
        for bad_i in (True, False, 0, -3, 1.5, "5"):
            with self.subTest(bad_i=bad_i):
                with self.assertRaises(UsageError):
                    validate_positive_int(
                        bad_i,  # type: ignore[arg-type]
                        label="n",
                    )

    def test_read_bounded_text_file_reads_unicode_and_optional_symlink(
        self,) -> None:
        uni_file = self.tmp / f"spec_{UNICODE_TAG}.txt"
        uni_file.write_text(f"hello {UNICODE_TAG}\n", encoding="utf-8")

        path, txt = read_bounded_text_file(uni_file, label="spec")
        self.assertEqual((path, txt), (uni_file, f"hello {UNICODE_TAG}\n"))

        link = self.tmp / "sym.txt"
        os.symlink(uni_file, link)
        with self.assertRaises(FormalGateError) as err_sym:
            read_bounded_text_file(link, label="spec")
        self.assertEqual(err_sym.exception.error_code, "INPUT_SYMLINK_REJECTED")
        _, sym_txt = read_bounded_text_file(link,
                                            label="spec",
                                            allow_symlink=True)
        self.assertEqual(sym_txt, txt)

    def test_read_bounded_text_file_rejects_missing_denied_dir_size_and_utf8(
        self,) -> None:
        with self.assertRaises(UsageError):
            read_bounded_text_file(self.tmp / "missing.txt", label="spec")

        unreadable = self.tmp / "denied.txt"
        unreadable.write_text("x", encoding="utf-8")
        real_open = os.open

        def _scoped_open(path_arg: Any, flags: int, *a: Any, **kw: Any) -> int:
            if str(path_arg) == str(unreadable):
                raise PermissionError(13, "Permission denied", str(path_arg))
            return real_open(path_arg, flags, *a, **kw)

        with mock.patch("os.open", side_effect=_scoped_open):
            with self.assertRaises(FormalGateError) as err_perm:
                read_bounded_text_file(unreadable, label="spec")
            self.assertEqual(err_perm.exception.error_code, "INPUT_READ_ERROR")

        subdir = self.tmp / "adir"
        subdir.mkdir()
        with self.assertRaises(FormalGateError) as err_dir:
            read_bounded_text_file(subdir, label="spec")
        self.assertIn(err_dir.exception.error_code,
                      ("INPUT_NON_REGULAR", "INPUT_READ_ERROR"))

        big_file = self.tmp / "big.txt"
        big_file.write_text("123456", encoding="utf-8")
        with self.assertRaises(FormalGateError) as err_big:
            read_bounded_text_file(big_file, label="spec", max_bytes=3)
        self.assertEqual(err_big.exception.error_code, "INPUT_TOO_LARGE")

        bad_utf8 = self.tmp / "bad.bin"
        bad_utf8.write_bytes(b"\xff\xfe\x00")
        with self.assertRaises(FormalGateError) as err_enc:
            read_bounded_text_file(bad_utf8, label="spec")
        self.assertEqual(err_enc.exception.error_code, "INPUT_ENCODING_ERROR")

    @unittest.skipUnless(hasattr(os, "mkfifo"), "POSIX mkfifo required")
    def test_read_bounded_text_file_rejects_fifo_without_blocking(self) -> None:
        fifo = self.tmp / "pipe.txt"
        os.mkfifo(fifo)
        real_open = os.open

        def _nonblocking_open(path_arg: Any, flags: int, *a: Any,
                              **kw: Any) -> int:
            # A blocking open of a writer-less FIFO would hang the test run.
            if str(path_arg) == str(fifo) and not flags & os.O_NONBLOCK:
                raise AssertionError("FIFO opened without O_NONBLOCK")
            return real_open(path_arg, flags, *a, **kw)

        with mock.patch("os.open", side_effect=_nonblocking_open):
            with self.assertRaises(FormalGateError) as err:
                read_bounded_text_file(fifo, label="spec")

        self.assertEqual(err.exception.error_code, "INPUT_NON_REGULAR")

    def test_read_bounded_text_file_maps_enxio_to_non_regular(self) -> None:
        special = self.tmp / "device.txt"
        special.write_text("x", encoding="utf-8")
        real_open = os.open

        def _enxio_open(path_arg: Any, flags: int, *a: Any, **kw: Any) -> int:
            if str(path_arg) == str(special):
                raise OSError(errno.ENXIO, "No such device or address",
                              str(path_arg))
            return real_open(path_arg, flags, *a, **kw)

        with mock.patch("os.open", side_effect=_enxio_open):
            with self.assertRaises(FormalGateError) as err:
                read_bounded_text_file(special, label="spec")

        self.assertEqual(err.exception.error_code, "INPUT_NON_REGULAR")

    def test_read_bounded_text_file_rejects_symlink_without_o_nofollow(
        self,) -> None:
        target = self.tmp / "real.txt"
        target.write_text("data\n", encoding="utf-8")
        link = self.tmp / "link.txt"
        os.symlink(target, link)

        # Windows has no `O_NOFOLLOW`, which leaves the flag constant at 0.
        with mock.patch("commands.formal.common._NOFOLLOW_FLAG", 0):
            with self.assertRaises(FormalGateError) as err:
                read_bounded_text_file(link, label="spec")
            _, followed = read_bounded_text_file(link,
                                                 label="spec",
                                                 allow_symlink=True)

        self.assertEqual(err.exception.error_code, "INPUT_SYMLINK_REJECTED")
        self.assertEqual(followed, "data\n")

    def test_parse_strict_json_file_valid_and_invalid(self) -> None:
        good_json = self.tmp / "ok.json"
        good_json.write_text(json.dumps({"k": UNICODE_TAG}), encoding="utf-8")
        self.assertEqual(parse_strict_json_file(good_json, label="cfg"),
                         {"k": UNICODE_TAG})

        for idx, raw in enumerate(('{"a": NaN}', '{"a":1,"a":2}', "[1,2]", "{")):
            with self.subTest(raw=raw):
                bad_j = self.tmp / f"bad_{idx}.json"
                bad_j.write_text(raw, encoding="utf-8")
                with self.assertRaises(UsageError):
                    parse_strict_json_file(bad_j, label="cfg")

    def test_open_commit_provider_and_resolve_commit_ref(self) -> None:
        real_ctx = ExecutionContext.create_default()
        rel = f"src/st_{UNICODE_TAG}.py"
        repo, _c1, c2 = _make_state_repo(rel)
        self.addCleanup(repo.cleanup)

        git_p = open_commit_provider(str(repo.path), real_ctx, worktree=False)
        self.assertIsInstance(git_p, GitBlobCommitFileProvider)
        self.assertEqual(resolve_commit_ref(git_p, "HEAD"), c2)
        self.assertEqual(resolve_commit_ref(git_p, WORKING_TREE_REF),
                         WORKING_TREE_REF)

        wt_p = open_commit_provider(str(repo.path), real_ctx, worktree=True)
        self.assertIsInstance(wt_p, WorkingTreeFileProvider)
        self.assertEqual(resolve_commit_ref(wt_p, "HEAD"), c2)

        with self.assertRaises(UsageError):
            resolve_commit_ref(git_p, "   ")
        with self.assertRaises(FormalGateError) as err_ref:
            resolve_commit_ref(git_p, "refs/heads/does-not-exist")
        self.assertEqual(err_ref.exception.error_code,
                         "COMMIT_RESOLUTION_ERROR")
        with self.assertRaises(FormalGateError):
            resolve_commit_ref(wt_p, "refs/heads/does-not-exist")

    def test_resolve_commit_ref_in_memory_and_non_repo_error(self) -> None:
        mem = InMemoryCommitFileProvider()
        oid = make_oid("c2")
        self.assertEqual(resolve_commit_ref(mem, oid.upper()), oid)
        with self.assertRaises(UsageError):
            resolve_commit_ref(mem, "not-a-hex-sha")

        not_a_repo = self.tmp / "plain_dir"
        not_a_repo.mkdir()
        with self.assertRaises(FormalGateError) as err_git:
            open_commit_provider(str(not_a_repo),
                                 ExecutionContext.create_default())
        self.assertEqual(err_git.exception.error_code, "GIT_PROVIDER_ERROR")

    def test_resolve_provider_and_resolve_toolchain_dispatch(self) -> None:
        sentinel_provider = InMemoryCommitFileProvider()
        got_p = resolve_provider(
            str(self.tmp),
            self.ctx,
            provider_factory=lambda _r, _c, _w, _b: sentinel_provider,
        )
        self.assertIs(got_p, sentinel_provider)

        resolver = resolve_toolchain(
            self.ctx,
            cache_dir=str(self.tmp / "tc"),
            workspace_roots=(str(self.tmp), str(self.tmp), ""),
            allow_download=False,
        )
        self.assertEqual(resolver.cache_dir, (self.tmp / "tc").resolve())

        sentinel_res = build_toolchain_resolver(self.ctx,
                                                cache_dir=str(self.tmp / "tc2"))
        got_r = resolve_toolchain(
            self.ctx,
            resolver_factory=lambda _c, _d, _r, _dl: sentinel_res,
        )
        self.assertIs(got_r, sentinel_res)

    def test_run_git_diff_unified_commit_worktree_and_literal_pathspecs(
        self,) -> None:
        real_ctx = ExecutionContext.create_default()
        rel = f"src/st_{UNICODE_TAG}.py"
        repo, _c1, c2 = _make_state_repo(rel)
        self.addCleanup(repo.cleanup)

        spans = run_git_diff_unified(str(repo.path),
                                     real_ctx,
                                     commit_ref=c2,
                                     rel_paths=(rel,))
        self.assertIn(rel, spans)

        (repo.path / rel).write_text("def transition(x):\n    return x + 2\n",
                                     encoding="utf-8")
        wt_spans = run_git_diff_unified(
            str(repo.path),
            real_ctx,
            worktree=True,
            base_ref="HEAD",
            rel_paths=(rel,),
        )
        self.assertIn(rel, wt_spans)

        fake_ctx = ExecutionContext.for_testing(str(self.tmp))
        fake_ctx.fake_process_runner.register_prefix(
            ["git"],
            ProcessResult(args=("git",), returncode=0, stdout=""),
        )
        run_git_diff_unified(str(repo.path), fake_ctx, commit_ref=c2)
        git_args = fake_ctx.fake_process_runner.calls[0].args
        self.assertIn("--literal-pathspecs", git_args)
        self.assertEqual(git_args[-1], "--")

    def test_run_git_diff_unified_rejects_bad_refs_pathspecs_and_failure(
        self,) -> None:
        real_ctx = ExecutionContext.create_default()
        with self.assertRaises(UsageError):
            run_git_diff_unified(str(self.tmp), real_ctx, commit_ref="--evil")
        with self.assertRaises(UsageError):
            run_git_diff_unified(str(self.tmp), real_ctx, base_ref="-p")
        for bad_path in ("", "   ", "a\x00b"):
            with self.subTest(bad_path=bad_path):
                with self.assertRaises(UsageError):
                    run_git_diff_unified(str(self.tmp),
                                         real_ctx,
                                         rel_paths=(bad_path,))

        fail_ctx = ExecutionContext.for_testing(str(self.tmp))
        fail_ctx.fake_process_runner.register_prefix(
            ["git"],
            ProcessResult(args=("git",), returncode=128, stderr="fatal: bad"),
        )
        with self.assertRaises(FormalGateError) as err_diff:
            run_git_diff_unified(str(self.tmp), fail_ctx, commit_ref="HEAD")
        self.assertEqual(err_diff.exception.error_code, "GIT_DIFF_FAILED")


class AnchorParseTest(unittest.TestCase):
    """Covers `anchor_parse.py` inline parsing, bundles, and CLI options."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def test_parse_inline_anchor_variants(self) -> None:
        a3 = parse_inline_anchor("transition:1:3", default_file="src/state.py")
        self.assertEqual(
            (a3.file_path, a3.symbol_name, a3.image_role),
            ("src/state.py", "transition", "post"),
        )
        a6 = parse_inline_anchor("src/s.py:fn:2:5:pre:Step")
        self.assertEqual((a6.image_role, a6.formal_symbol), ("pre", "Step"))
        a_blank = parse_inline_anchor("src/s.py:fn:2:5::Step")
        self.assertEqual(a_blank.image_role, "post")
        a_role = parse_inline_anchor("fn:2:5:pre", default_file="src/s.py")
        self.assertEqual((a_role.file_path, a_role.image_role),
                         ("src/s.py", "pre"))

    def test_parse_inline_anchor_accepts_scope_qualified_symbols(self) -> None:
        bare = parse_inline_anchor("Foo::bar:10:25", default_file="src/foo.cc")
        self.assertEqual(
            (bare.file_path, bare.symbol_name, bare.start_line, bare.end_line),
            ("src/foo.cc", "Foo::bar", 10, 25),
        )
        full = parse_inline_anchor(
            "src/foo.cc:ns::Foo::bar:10:25:pre:Spec::Step")
        self.assertEqual(
            (full.file_path, full.symbol_name, full.image_role,
             full.formal_symbol),
            ("src/foo.cc", "ns::Foo::bar", "pre", "Spec::Step"),
        )
        blank_role = parse_inline_anchor("src/foo.cc:Foo::bar:10:25::Step")
        self.assertEqual(
            (blank_role.symbol_name, blank_role.image_role,
             blank_role.formal_symbol),
            ("Foo::bar", "post", "Step"),
        )

    def test_parse_inline_anchor_rejects_malformed_specs(self) -> None:
        for bad in (
                "transition:1:3",
                "only:two",
                "a:b:c:d:e:f:g",
                "src/s.py:fn:notint:3",
                "src/s.py:fn:0:3",
                "src/s.py:fn:5:2",
                "src/s.py:fn:1:2:bogusrole",
                "src/foo.cc:Foo::bar",
                "src/foo.cc:Foo:::bar:1:2",
                "src/foo.cc:Foo::bar:1:2:pre:Step:extra",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(UsageError):
                    parse_inline_anchor(bad)

    def test_load_anchor_bundle_array_and_object_formats(self) -> None:
        arr_f = self.tmp / "anchors_arr.json"
        arr_f.write_text(
            json.dumps([symbol_anchor_to_dict(make_symbol_anchor())]),
            encoding="utf-8",
        )
        anchors, hunks, exs = load_anchor_bundle(
            str(arr_f),
            ("src/state.py:transition:1:2",),
            default_file="src/state.py",
        )
        self.assertEqual((len(anchors), hunks, exs), (2, (), ()))
        self.assertEqual([(a.start_line, a.end_line) for a in anchors],
                         [(1, 3), (1, 2)])

        obj_f = self.tmp / "anchors_obj.json"
        obj_f.write_text(
            json.dumps({
                "anchors": [symbol_anchor_to_dict(make_symbol_anchor())],
                "stateful_hunks": [stateful_hunk_to_dict(make_stateful_hunk())],
                "exemptions": [{
                    "exemption_id": "ex-1",
                    "file_path": "src/state.py",
                    "hunk_index": 0,
                    "reason": "ring2 logging helper exempted by verifier",
                    "ring": "ring2",
                    "stage2_verified": True,
                }],
            }),
            encoding="utf-8",
        )
        anchors2, hunks2, exs2 = load_anchor_bundle(str(obj_f))
        self.assertEqual((len(anchors2), len(hunks2), len(exs2)), (1, 1, 1))

    def test_load_anchor_bundle_rejects_invalid_json(self) -> None:
        for idx, raw in enumerate(
            ('{"anchors": "not-list"}', '"scalar"', '[{"symbol_name": ""}]')):
            with self.subTest(raw=raw):
                bf = self.tmp / f"bad_bundle_{idx}.json"
                bf.write_text(raw, encoding="utf-8")
                with self.assertRaises(UsageError):
                    load_anchor_bundle(str(bf))

    def test_receipt_options_from_args_merges_artifacts_and_validates_mode(
        self,) -> None:
        parser = argparse.ArgumentParser()
        add_receipt_write_flags(parser, include_proof_mode=True)
        ns = parser.parse_args([
            "--write-receipt",
            "--target-file",
            "src/state.py",
            "--proof-mode",
            "equivalence_proof",
            "--artifact-ref",
            "a.tla",
            "--artifact-ref",
            "b.tla",
            "--fsync",
        ])

        opts = receipt_options_from_args(
            ns,
            proof_mode="equivalence_proof",
            is_constant_state_reset=True,
            has_domain_restriction=True,
            default_artifacts=("a.tla",),
        )

        self.assertEqual(opts.artifact_refs, ("a.tla", "b.tla"))
        self.assertEqual(opts.proof_mode, "equivalence_proof")
        self.assertTrue(opts.is_constant_state_reset)
        self.assertTrue(opts.has_domain_restriction)

    def test_receipt_options_from_args_rejects_mismatched_proof_mode(
        self,) -> None:
        parser = argparse.ArgumentParser()
        add_receipt_write_flags(parser, include_proof_mode=True)
        ns = parser.parse_args([
            "--write-receipt",
            "--target-file",
            "src/state.py",
            "--proof-mode",
            "equivalence_proof",
        ])

        with self.assertRaises(UsageError):
            receipt_options_from_args(ns, proof_mode="state_transition_proof")


class ReceiptWriterTest(unittest.TestCase):
    """Covers `receipt_writer.py` proof, boundary, provenance, and verdict I/O."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.real_ctx = ExecutionContext.create_default()

    def test_write_authoring_proof_receipt_commit_auto_diff(self) -> None:
        rel = f"src/state_{UNICODE_TAG}.py"
        repo, _c1, c2 = _make_state_repo(rel)
        self.addCleanup(repo.cleanup)
        cache_dir = self.tmp / "formal_cache"

        opts = AuthoringReceiptOptions(
            repo_dir=str(repo.path),
            commit_ref="HEAD",
            target_file=rel,
            inline_anchors=("transition:1:2",),
            auto_diff=True,
            receipt_cache_dir=str(cache_dir),
            artifact_refs=("Spec.tla",),
            is_constant_state_reset=True,
            fsync=True,
        )
        summary = write_authoring_proof_receipt(
            self.real_ctx,
            engine="tlc",
            options=opts,
            metadata={"k": UNICODE_TAG},
        )

        self.assertEqual(summary["commit_ref"], c2)
        self.assertTrue(summary["requires_stage2_scope_audit"])
        self.assertFalse(summary["eligible_for_silent_b1_promotion"])
        saved = Path(summary["receipt_path"])
        decoded = decode_authoring_receipt_json(
            saved.read_text(encoding="utf-8"))
        self.assertIsNotNone(
            load_authoring_receipt(cache_dir, decoded.provenance))

    def test_write_authoring_proof_receipt_fails_closed_when_anchorless(
        self,) -> None:
        rel = "src/anchorless.py"
        repo, _c1, _c2 = _make_state_repo(rel)
        self.addCleanup(repo.cleanup)

        opts = AuthoringReceiptOptions(
            repo_dir=str(repo.path),
            commit_ref="HEAD",
            target_file=rel,
            receipt_cache_dir=str(self.tmp / "formal_cache"),
        )
        with self.assertRaises(FormalGateError) as err:
            write_authoring_proof_receipt(self.real_ctx,
                                          engine="tlc",
                                          options=opts)

        self.assertIn("NO_ANCHORS_IN_PROOF",
                      err.exception.details["violation_codes"])

    def test_write_authoring_proof_receipt_auto_diff_detects_git_rename(
        self,) -> None:
        old_rel, new_rel = "src/old_state.py", "src/new_state.py"
        repo, head_sha = _make_renamed_repo(old_rel, new_rel)
        self.addCleanup(repo.cleanup)
        cache_dir = self.tmp / "formal_cache"

        opts = AuthoringReceiptOptions(
            repo_dir=str(repo.path),
            commit_ref=head_sha,
            target_file=new_rel,
            old_path=old_rel,
            inline_anchors=("transition:1:2",),
            auto_diff=True,
            receipt_cache_dir=str(cache_dir),
        )
        summary = write_authoring_proof_receipt(self.real_ctx,
                                                engine="tlc",
                                                options=opts)

        self.assertEqual(summary["rel_path"], new_rel)
        self.assertEqual(summary["provenance"]["old_path"], old_rel)
        self.assertGreaterEqual(summary["hunk_count"], 1)

    def test_write_authoring_proof_receipt_worktree_diff_file(self) -> None:
        rel = f"src/state_{UNICODE_TAG}.py"
        repo, _c1, _c2 = _make_state_repo(rel)
        self.addCleanup(repo.cleanup)
        (repo.path / rel).write_text("def transition(x):\n    return x + 99\n",
                                     encoding="utf-8")
        diff_file = self.tmp / "wt.diff"
        diff_file.write_text(
            f"diff --git a/{rel} b/{rel}\n"
            f"--- a/{rel}\n+++ b/{rel}\n"
            "@@ -2,1 +2,1 @@\n-    return x + 1\n+    return x + 99\n",
            encoding="utf-8",
        )
        wt_opts = AuthoringReceiptOptions(
            repo_dir=str(repo.path),
            worktree=True,
            target_file=rel,
            inline_anchors=("transition:1:2",),
            diff_file=str(diff_file),
            receipt_cache_dir=str(self.tmp / "formal_cache"),
        )

        wt_sum = write_authoring_proof_receipt(
            self.real_ctx,
            engine="lean",
            options=wt_opts,
            provider_factory=lambda r, c, w, b: open_commit_provider(
                r, c, worktree=w, base_ref=b),
        )

        self.assertEqual(wt_sum["commit_ref"], WORKING_TREE_REF)

    def test_write_authoring_proof_receipt_error_branches(self) -> None:
        rel = "src/state.py"
        repo, _c1, _c2 = _make_state_repo(rel)
        self.addCleanup(repo.cleanup)
        cache_dir = str(self.tmp / "formal_cache")

        with self.assertRaises(FormalGateError):
            write_authoring_proof_receipt(
                self.real_ctx,
                engine="smt",
                options=AuthoringReceiptOptions(
                    repo_dir=str(repo.path),
                    target_file=rel,
                    inline_anchors=("nonexistent_symbol:1:2",),
                    auto_diff=True,
                    receipt_cache_dir=cache_dir,
                ),
            )
        with self.assertRaises(UsageError):
            write_authoring_proof_receipt(self.real_ctx,
                                          engine="tlc",
                                          options=AuthoringReceiptOptions())
        with self.assertRaises(UsageError):
            write_authoring_proof_receipt(
                self.real_ctx,
                engine="tlc",
                options=AuthoringReceiptOptions(
                    repo_dir=str(repo.path),
                    target_file=rel,
                    proof_mode="invalid_mode",
                ),
            )

    def test_compute_provenance_worktree_fallback_oid_and_errors(self) -> None:
        rel = "src/synth.py"

        class _TextOnlyProvider(InMemoryCommitFileProvider):

            def read_file_pair(self, commit_sha: str, **kwargs: Any) -> Any:
                return PrePostFilePair(
                    old_path=rel,
                    new_path=rel,
                    pre_text="def transition(x):\n    return x\n",
                    post_text="def transition(x):\n    return x + 2\n",
                    pre_blob_oid=None,
                    post_blob_oid=None,
                    is_root_commit=False,
                )

            def dependency_tree_digest(self, commit_sha: str,
                                       paths: Any) -> str:
                return "d" * 64

        _, synth_prov = compute_provenance_for_target(
            _TextOnlyProvider(), WORKING_TREE_REF, rel, engine="smt")
        self.assertIsNotNone(synth_prov.pre_blob_sha)
        self.assertEqual(len(synth_prov.post_blob_sha_or_deleted), 40)

        repo, _c1, _c2 = _make_state_repo(rel)
        self.addCleanup(repo.cleanup)
        wt_prov = open_commit_provider(str(repo.path),
                                       self.real_ctx,
                                       worktree=True)
        with self.assertRaises(FormalGateError) as err_abs:
            compute_provenance_for_target(wt_prov,
                                          WORKING_TREE_REF,
                                          "src/nope.py",
                                          engine="tlc")
        self.assertEqual(err_abs.exception.error_code, "FILE_ABSENT_IN_COMMIT")
        with self.assertRaises(UsageError):
            compute_provenance_for_target(wt_prov,
                                          WORKING_TREE_REF,
                                          "../escape.py",
                                          engine="tlc")

        class _ErrProvider(InMemoryCommitFileProvider):

            def read_file_pair(self, commit_sha: str, **kwargs: Any) -> Any:
                raise CommitFileProviderError("boom")

        with self.assertRaises(FormalGateError) as err_prov:
            compute_provenance_for_target(_ErrProvider(),
                                          WORKING_TREE_REF,
                                          "src/a.py",
                                          engine="tlc")
        self.assertEqual(err_prov.exception.error_code,
                         "PROVENANCE_RESOLUTION_FAILED")

    def test_write_boundary_receipt_valid_and_validation_errors(self) -> None:
        rel = f"src/bnd_{UNICODE_TAG}.py"
        repo, _c1, _c2 = _make_state_repo(rel)
        self.addCleanup(repo.cleanup)

        with self.assertRaises(UsageError):
            write_boundary_receipt(
                self.real_ctx,
                options=AuthoringReceiptOptions(boundary_reason="x" * 20),
            )
        with self.assertRaises(UsageError):
            write_boundary_receipt(
                self.real_ctx,
                options=AuthoringReceiptOptions(target_file=rel,
                                                boundary_reason="short"),
            )

        out = write_boundary_receipt(
            self.real_ctx,
            options=AuthoringReceiptOptions(
                repo_dir=str(repo.path),
                target_file=rel,
                auto_diff=True,
                receipt_cache_dir=str(self.tmp / "formal_cache"),
                boundary_reason=f"Vulkan native ABI verified {UNICODE_TAG}",
            ),
        )
        self.assertEqual(out["disposition_kind"], "degraded_boundary")

    def test_write_verdict_json_file_absolute_and_relative(self) -> None:
        verdict_dest = self.tmp / f"verdict_{UNICODE_TAG}.json"
        written = write_verdict_json_file(str(verdict_dest),
                                          '{"ok": true}',
                                          fsync=True)
        self.assertEqual(written.read_text(encoding="utf-8"), '{"ok": true}\n')

        old_cwd = os.getcwd()
        try:
            os.chdir(str(self.tmp))
            rel_written = write_verdict_json_file("rel_verdict.json",
                                                  '{"rel": 1}')
            self.assertEqual(rel_written.resolve(),
                             (self.tmp / "rel_verdict.json").resolve())
        finally:
            os.chdir(old_cwd)

        with self.assertRaises(UsageError):
            write_verdict_json_file("   ", '{"ok": true}')

    def test_write_verdict_json_file_resolves_darwin_system_symlink_parent(
        self,) -> None:
        real_dir = self.tmp / "private_tmp"
        real_dir.mkdir()
        system_link = self.tmp / "tmp"
        os.symlink(real_dir, system_link)

        # macOS `/tmp` is a symlink to `/private/tmp`; emulate that pair here.
        system_links = receipt_writer._DARWIN_SYSTEM_SYMLINKS | {system_link}
        with mock.patch.object(receipt_writer, "sys",
                               mock.Mock(platform="darwin")):
            with mock.patch.object(receipt_writer, "_DARWIN_SYSTEM_SYMLINKS",
                                   system_links):
                direct = write_verdict_json_file(str(system_link / "rg.json"),
                                                 '{"ok": true}')
                nested = write_verdict_json_file(
                    str(system_link / "sub" / "rg.json"), '{"ok": true}')

        self.assertEqual(direct, real_dir.resolve() / "rg.json")
        self.assertEqual(direct.read_text(encoding="utf-8"), '{"ok": true}\n')
        self.assertEqual(nested, system_link / "sub" / "rg.json")
        self.assertTrue((real_dir / "sub" / "rg.json").is_file())

    def test_write_verdict_json_file_rejects_absolute_and_relative_symlinks(
        self,) -> None:
        target = self.tmp / "real_target.json"
        target.write_text('{"keep": true}\n', encoding="utf-8")
        abs_sym = self.tmp / "abs_sym.json"
        os.symlink(target, abs_sym)

        with self.assertRaises(FormalGateError) as err_abs:
            write_verdict_json_file(str(abs_sym), '{"overwrite": true}')
        self.assertEqual(err_abs.exception.error_code,
                         "RECEIPT_SYMLINK_REJECTED")

        real_dir = self.tmp / "real_dir"
        real_dir.mkdir()
        sym_dir = self.tmp / "sym_dir"
        os.symlink(real_dir, sym_dir)

        old_cwd = os.getcwd()
        try:
            os.chdir(str(self.tmp))
            rel_sym = Path("rel_sym.json")
            os.symlink(target, rel_sym)
            with self.assertRaises(FormalGateError) as err_rel:
                write_verdict_json_file("rel_sym.json", '{"overwrite": true}')
            self.assertEqual(err_rel.exception.error_code,
                             "RECEIPT_SYMLINK_REJECTED")
            with self.assertRaises(FormalGateError) as err_dir:
                write_verdict_json_file("sym_dir/out.json",
                                        '{"overwrite": true}')
            self.assertEqual(err_dir.exception.error_code,
                             "RECEIPT_SYMLINK_REJECTED")
        finally:
            os.chdir(old_cwd)

        self.assertEqual(target.read_text(encoding="utf-8"),
                         '{"keep": true}\n')


if __name__ == "__main__":
    unittest.main()
