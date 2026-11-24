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
"""Comprehensive unit tests for `lib.formal.anchors` and companion modules."""

from __future__ import annotations

import ast
from collections.abc import Hashable
from dataclasses import FrozenInstanceError
import importlib
from pathlib import Path
import subprocess
import sys
import unittest

from core.architecture_policies import (
    DEFAULT_MAX_FILE_LOC,
    extract_module_policy_markers,
)
from core.architecture_validators import validate_pure_zero_io_module
from core import errors as core_errors
from core.errors import EmuCliError, ExitCode
from lib.commit_file_provider import (
    CommitFileProvider,
    CommitFileProviderError,
    GitBlobCommitFileProvider,
    PrePostFilePair,
    TreeDiffEntry,
)
from lib.dependency_graph import TreeSnapshotView
from lib.formal import anchor_primitives
from lib.formal import anchors as anc
from lib.formal.anchors import (
    AnchorCheckResult,
    AnchorViolation,
    ApprovedHunkExemption,
    DEV_NULL_PATH,
    DiffHunkSpan,
    FileCoverageDisposition,
    FileDiffLineSpans,
    FormalGateError,
    PROOF_MODE_PRECEDENCE,
    ReceiptCoverageMap,
    RemappedAnchor,
    StateAnchorChecker,
    StatefulHunkSpan,
    SymbolAnchor,
    UNSET,
    UnsetType,
    all_anchors_remapped_valid,
    build_line_diff_opcodes,
    build_stateful_hunk_spans,
    contains_symbol_token,
    decode_quoted_git_token,
    normalize_line_tuple,
    normalize_path_map,
    normalize_relative_path,
    parse_binary_differ_line,
    parse_diff_git_header,
    parse_diff_git_header_info,
    parse_unified_diff,
    parse_unified_diff_list,
    remap_anchor_spans_between_blobs,
    remap_disposition_anchors,
    require_str,
    split_blob_lines,
    unquote_git_diff_path,
    verify_anchor_against_text,
)
from lib.formal.anchor_primitives import (
    require_bool,
    require_int,
    require_nonempty_str,
)
from lib.formal.anchor_text_verifier import _BlobTextResolver
from testlib.git_repo import TempGitRepo

UNICODE_TAG = "测试_🚀_é"
UNICODE_OCTAL = (r"\346\265\213\350\257\225_\360\237\232\200_\303\251")


class _FailingCommitFileProvider(CommitFileProvider):
    """Minimal provider stub raising `CommitFileProviderError` on read."""

    def __init__(self,
                 *,
                 pre_map: dict[str, str | None] | None = None,
                 post_map: dict[str, str | None] | None = None,
                 fail_on_read: bool = False) -> None:
        self._pre = dict(pre_map or {})
        self._post = dict(post_map or {})
        self._fail = fail_on_read
        self.calls: list[tuple[str, str, str]] = []

    def file_exists(self, commit_sha: str, rel_path: str) -> bool:
        return rel_path in self._post and self._post[rel_path] is not None

    def glob_nonempty_files(self, commit_sha: str,
                            pattern: str) -> tuple[str, ...]:
        return ()

    def read_blob_text(self,
                       commit_sha: str,
                       rel_path: str,
                       *,
                       max_bytes: int | None = None,
                       encoding_errors: str = "replace") -> str | None:
        return self._post.get(rel_path)

    def read_pre_image(self,
                       commit_sha: str,
                       old_path: str,
                       *,
                       max_bytes: int | None = None,
                       encoding_errors: str = "replace") -> str | None:
        self.calls.append(("pre", commit_sha, old_path))
        if self._fail:
            raise CommitFileProviderError(
                f"shallow graft missing parent of {commit_sha}",
                error_code="SHALLOW_HISTORY_BOUNDARY",
                remediation="Run git fetch --unshallow.",
            )
        return self._pre.get(old_path)

    def read_post_image(self,
                        commit_sha: str,
                        new_path: str,
                        *,
                        max_bytes: int | None = None,
                        encoding_errors: str = "replace") -> str | None:
        self.calls.append(("post", commit_sha, new_path))
        if self._fail:
            raise CommitFileProviderError(
                f"blob too large for {new_path}",
                error_code="BLOB_TOO_LARGE",
                remediation="Raise max_blob_bytes.",
            )
        return self._post.get(new_path)

    def read_file_pair(self,
                       commit_sha: str,
                       *,
                       old_path: str | None,
                       new_path: str | None,
                       max_bytes: int | None = None,
                       encoding_errors: str = "replace") -> PrePostFilePair:
        return PrePostFilePair(old_path, new_path, None, None, None, None)

    def diff_trees(self,
                   tree_a: str,
                   tree_b: str,
                   *,
                   detect_renames: bool = True,
                   detect_copies: bool = False) -> tuple[TreeDiffEntry, ...]:
        return ()

    def build_tree_snapshot_view(self,
                                 commit_sha: str,
                                 *,
                                 max_blob_bytes: int = 0) -> TreeSnapshotView:
        return TreeSnapshotView(paths=frozenset(),
                                blob_oids={},
                                read_text_fn=lambda _: None)


class PureZeroIoAndPrimitivesTest(unittest.TestCase):
    """Audits `__PURE_ZERO_IO__`, facade exports, `FormalGateError`, helpers."""

    def test_all_formal_anchor_modules_are_pure_zero_io(self) -> None:
        formal_dir = Path(anc.__file__).resolve().parent
        anchor_filenames = (
            "anchor_checker.py",
            "anchor_hunk_rules.py",
            "anchor_parity.py",
            "anchor_primitives.py",
            "anchor_text_verifier.py",
            "anchor_types.py",
            "anchors.py",
            "coverage_map_types.py",
            "diff_header_validator.py",
            "diff_hunk_parser.py",
            "diff_path_codec.py",
            "diff_span_types.py",
            "diff_spans.py",
            "disposition_remapper.py",
            "span_remapper.py",
        )
        for fname in anchor_filenames:
            fpath = formal_dir / fname
            self.assertTrue(fpath.is_file(), f"Missing anchor module {fname}")
            with self.subTest(module=fname):
                rel = f"src/lib/formal/{fname}"
                src = fpath.read_text(encoding="utf-8")
                tree = ast.parse(src, filename=rel)
                markers = extract_module_policy_markers(tree, filename=rel)
                self.assertTrue(markers.pure_zero_io, fname)
                errs = validate_pure_zero_io_module(src, rel)
                self.assertEqual(errs, [], f"{fname}: {errs}")
                line_count = len(src.splitlines())
                self.assertLessEqual(line_count, DEFAULT_MAX_FILE_LOC,
                                     f"{fname} has {line_count} LOC")

    def test_import_does_not_pull_impure_file_providers(self) -> None:
        src_dir = str(Path(anc.__file__).resolve().parents[2])
        probe = ("import sys; "
                 f"sys.path.insert(0, {src_dir!r}); "
                 "import lib.formal.anchors; "
                 "bad = [m for m in ('lib.commit_file_provider', "
                 "'lib.git_blob_provider', 'lib.working_tree_file_provider') "
                 "if m in sys.modules]; "
                 "assert not bad, f'Impure modules loaded: {bad}'")
        proc = subprocess.run(
            [sys.executable, "-I", "-S", "-B", "-c", probe],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_facade_all_exports_resolve(self) -> None:
        self.assertTrue(anc.__PURE_ZERO_IO__)
        self.assertIs(UNSET, UnsetType.TOKEN)
        for name in anc.__all__:
            with self.subTest(export=name):
                self.assertTrue(hasattr(anc, name), f"Missing export: {name}")

    def test_formal_gate_error_hierarchy_and_canonical_reexport(self) -> None:
        root = RuntimeError("boom")
        err = FormalGateError("bad header", cause=root, details={"line": 7})
        self.assertIsInstance(err, EmuCliError)
        self.assertEqual(err.exit_code, int(ExitCode.FAILURE))
        self.assertEqual(err.error_code, "FORMAL_GATE_ERROR")
        self.assertIs(err.__cause__, root)
        self.assertEqual(err.details["line"], 7)
        custom = FormalGateError(
            "bad hunk",
            error_code="CUSTOM_CODE",
            remediation="Regenerate diff.",
        )
        self.assertEqual(custom.error_code, "CUSTOM_CODE")
        self.assertEqual(custom.remediation, "Regenerate diff.")
        self.assertIn("Next step: Regenerate diff.", custom.format_human())

        # When core.errors defines canonical FormalGateError (ag/43973652),
        # anchor_primitives must import and re-export that exact class.
        had_attr = hasattr(core_errors, "FormalGateError")
        orig_cls = getattr(core_errors, "FormalGateError", None)
        if had_attr:
            self.assertIs(FormalGateError, orig_cls)
            return

        class _CanonicalFormalGateError(EmuCliError):
            default_exit_code = int(ExitCode.FAILURE)
            default_error_code = "FORMAL_GATE_ERROR"

        orig_anchor_cls = anchor_primitives.FormalGateError
        setattr(core_errors, "FormalGateError", _CanonicalFormalGateError)
        try:
            reloaded = importlib.reload(anchor_primitives)
            self.assertIs(reloaded.FormalGateError, _CanonicalFormalGateError)
        finally:
            delattr(core_errors, "FormalGateError")
            reloaded = importlib.reload(anchor_primitives)
            # Keep pre-existing imported symbol identity intact across modules.
            reloaded.FormalGateError = orig_anchor_cls

    def test_primitive_validators_and_split_blob_lines(self) -> None:
        self.assertEqual(require_int(3, label="n", minimum=1), 3)
        with self.assertRaisesRegex(ValueError, "bool"):
            require_int(True, label="n", minimum=0)
        with self.assertRaisesRegex(ValueError, "str"):
            require_int("1", label="n", minimum=0)
        with self.assertRaisesRegex(ValueError, "expected int >= 1"):
            require_int(0, label="n", minimum=1)

        self.assertIs(require_bool(False, label="flag"), False)
        with self.assertRaisesRegex(ValueError, "expected bool"):
            require_bool(1, label="flag")

        self.assertEqual(require_str("", label="s"), "")
        self.assertEqual(require_str("ok", label="s"), "ok")
        for bad_s in (None, 123, ["a"]):
            with self.subTest(bad_str=bad_s):
                with self.assertRaises(ValueError):
                    require_str(bad_s, label="s")

        self.assertEqual(require_nonempty_str("ok", label="s"), "ok")
        for bad in ("", "   ", 42, None):
            with self.subTest(bad_nonempty=bad):
                with self.assertRaises(ValueError):
                    require_nonempty_str(bad, label="s")

        norm = normalize_relative_path("./src//foo..bar.py")
        self.assertEqual(norm, "src/foo..bar.py")
        self.assertEqual(normalize_relative_path(norm), norm)
        self.assertEqual(normalize_relative_path(f"src\\{UNICODE_TAG}.py"),
                         f"src/{UNICODE_TAG}.py")
        for bad_path in (
                "",
                "a\x00b",
                "/abs/path.py",
                "C:/win.py",
                "./C:/win.py",
                "././D:/x.py",
                "a/../b.py",
                ".",
                "./",
                None,
                42,
        ):
            with self.subTest(bad_path=bad_path):
                with self.assertRaises(ValueError):
                    normalize_relative_path(bad_path)  # type: ignore[arg-type]

        self.assertEqual(normalize_path_map({"./src//a.py": 1}, label="m"),
                         {"src/a.py": 1})
        with self.assertRaisesRegex(ValueError, "Duplicate normalized key"):
            normalize_path_map({"src/a.py": 1, "./src//a.py": 2}, label="m")

        self.assertEqual(normalize_line_tuple([5, 2, 5, 1], label="ln"),
                         (1, 2, 5))
        self.assertEqual(split_blob_lines(""), ())
        self.assertEqual(split_blob_lines("a\n"), ("a",))
        self.assertEqual(split_blob_lines("a\r\nb\r\n"), ("a", "b"))
        self.assertEqual(split_blob_lines("a\n\n"), ("a", ""))
        self.assertEqual(split_blob_lines("a"), ("a",))
        # Must NOT split on Unicode line/paragraph/form-feed separators.
        unicode_line = "x\u2028y\u2029z\x0cw\x85v\nline2\n"
        self.assertEqual(split_blob_lines(unicode_line),
                         ("x\u2028y\u2029z\x0cw\x85v", "line2"))


class AnchorTypesAndImmutabilityTest(unittest.TestCase):
    """Covers deep-frozen dataclasses, defensive copying, and validation."""

    def test_diff_hunk_span_and_file_diff_line_spans(self) -> None:
        h_add = DiffHunkSpan(0, 1, 0, 2, 2, post_added_lines=(3, 2, 3))
        self.assertEqual(h_add.post_added_lines, (2, 3))
        self.assertIsNone(h_add.pre_line_span)
        self.assertEqual(h_add.post_line_span, (2, 3))
        self.assertTrue(h_add.is_pure_addition)
        self.assertFalse(h_add.is_pure_deletion)

        h_del = DiffHunkSpan(1, 4, 2, 4, 0, pre_removed_lines=(5, 4))
        self.assertEqual(h_del.pre_line_span, (4, 5))
        self.assertIsNone(h_del.post_line_span)
        self.assertTrue(h_del.is_pure_deletion)
        self.assertFalse(h_del.is_pure_addition)

        with self.assertRaises(ValueError):
            DiffHunkSpan(0, 0, 1, 1, 1)
        with self.assertRaises(ValueError):
            DiffHunkSpan(0, 1, 1, 0, 1)

        fdiff = FileDiffLineSpans(
            old_path="a.py",
            new_path="b.py",
            hunks=[h_add, h_del],  # type: ignore[arg-type]
            status="renamed",
            is_rename=True,
            similarity=92,
        )
        self.assertEqual(fdiff.canonical_path, "b.py")
        self.assertEqual(fdiff.sorted_pre_removed_lines, (4, 5))
        self.assertEqual(fdiff.sorted_post_added_lines, (2, 3))
        self.assertFalse(fdiff.is_addition)
        self.assertFalse(fdiff.is_deletion)
        with self.assertRaises(FrozenInstanceError):
            fdiff.status = "added"  # type: ignore[misc]

        f_add = FileDiffLineSpans(old_path=None,
                                  new_path="new.py",
                                  post_added_lines=frozenset({1, 3}),
                                  status="added")
        self.assertTrue(f_add.is_addition)
        self.assertEqual(f_add.sorted_pre_removed_lines, ())
        self.assertEqual(f_add.sorted_post_added_lines, (1, 3))
        f_del = FileDiffLineSpans(old_path="gone.py",
                                  new_path=None,
                                  pre_removed_lines=frozenset({2}),
                                  status="deleted")
        self.assertTrue(f_del.is_deletion)
        self.assertEqual(f_del.sorted_pre_removed_lines, (2,))
        self.assertEqual(f_del.canonical_path, "gone.py")

        for bad_kwargs in (
                dict(old_path=None, new_path=None),
                dict(old_path="a.py", new_path="a.py", status="bogus"),
                dict(old_path="a.py", new_path="a.py", similarity=101),
                dict(old_path="a.py",
                     new_path="a.py",
                     is_binary=True,
                     status="modified"),
                dict(old_path="a.py", new_path="a.py", status="binary"),
                dict(old_path="a.py", new_path="b.py", status="renamed"),
                dict(old_path="a.py", new_path="b.py", status="copied"),
                dict(old_path="a.py",
                     new_path="b.py",
                     is_rename=True,
                     status="modified"),
                dict(old_path="a.py",
                     new_path="b.py",
                     is_copy=True,
                     status="modified"),
                dict(old_path="a.py",
                     new_path="b.py",
                     is_rename=True,
                     is_copy=True,
                     status="renamed"),
                dict(old_path="a.py", new_path="a.py", status="added"),
                dict(old_path=None, new_path="a.py", status="deleted"),
                dict(old_path="a.py", new_path="a.py", hunks=("bad",)),
                dict(old_path="a.py", new_path="a.py", old_mode=None),
                dict(old_path="a.py", new_path="a.py", new_mode=123),
        ):
            with self.subTest(bad_fdiff=bad_kwargs):
                with self.assertRaises(ValueError):
                    FileDiffLineSpans(**bad_kwargs)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            DiffHunkSpan(0, 1, 1, 1, 1,
                         section_header=None)  # type: ignore[arg-type]

    def test_symbol_anchor_validation_and_span_ops(self) -> None:
        a = SymbolAnchor(
            file_path="./src/foo.py",
            symbol_name=" step ",
            start_line=10,
            end_line=15,
            enclosing_start_line=5,
            enclosing_end_line=25,
            formal_symbol=" Next ",
            anchor_id=" a1 ",
        )
        self.assertEqual(a.file_path, "src/foo.py")
        self.assertEqual(a.symbol_name, "step")
        self.assertEqual(a.formal_symbol, "Next")
        self.assertEqual(a.effective_span(include_enclosing=True), (5, 25))
        self.assertEqual(a.effective_span(include_enclosing=False), (10, 15))
        self.assertTrue(a.intersects_span(20, 30, include_enclosing=True))
        self.assertFalse(a.intersects_span(20, 30, include_enclosing=False))
        self.assertTrue(a.intersects_lines((6,), include_enclosing=True))
        self.assertFalse(a.intersects_lines((6,), include_enclosing=False))
        moved = a.with_lines(12,
                             17,
                             enclosing_start_line=7,
                             enclosing_end_line=27)
        self.assertEqual((moved.start_line, moved.end_line), (12, 17))
        self.assertEqual(moved.enclosing_start_line, 7)

        for kwargs in (
                dict(file_path="f.py",
                     symbol_name="s",
                     start_line=5,
                     end_line=4),
                dict(file_path="f.py",
                     symbol_name="s",
                     start_line=1,
                     end_line=2,
                     image_role="mid"),
                dict(file_path="f.py",
                     symbol_name="s",
                     start_line=5,
                     end_line=6,
                     enclosing_start_line=1),
                dict(file_path="f.py",
                     symbol_name="s",
                     start_line=5,
                     end_line=10,
                     enclosing_start_line=6,
                     enclosing_end_line=12),
                dict(file_path="f.py",
                     symbol_name="s",
                     start_line=5,
                     end_line=10,
                     enclosing_start_line=1,
                     enclosing_end_line=9),
                dict(file_path="f.py",
                     symbol_name="s",
                     start_line=1,
                     end_line=2,
                     formal_symbol=None),
                dict(file_path="f.py",
                     symbol_name="s",
                     start_line=1,
                     end_line=2,
                     anchor_id=123),
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    SymbolAnchor(**kwargs)  # type: ignore[arg-type]

    def test_remapped_anchor_hunk_and_exemption_validation(self) -> None:
        base = SymbolAnchor("f.py", "fn", 1, 2)
        for bad_args in (
            (base, base, "bogus", {}),
            (base, None, "mapped_shifted", {}),
            ("not_anchor", base, "mapped_identical", {}),
            (base, "not_anchor", "mapped_identical", {}),
            (base, base, "deleted", {}),
            (base, base, "unmapped_out_of_bounds", {}),
            (base, base, "mapped_identical", {
                "reason": None
            }),
            (base, base, "mapped_identical", {
                "line_delta": True
            }),
            (base, base, "mapped_identical", {
                "line_delta": "0"
            }),
            (base, base, "mapped_exact_tokens", {
                "aligned_line_pairs": ((1, 2, 3),)
            }),
        ):
            with self.subTest(bad_remap=bad_args):
                with self.assertRaises(ValueError):
                    RemappedAnchor(bad_args[0], bad_args[1], bad_args[2],
                                   **bad_args[3])  # type: ignore[arg-type]
        r = RemappedAnchor(base,
                           base,
                           "mapped_exact_tokens",
                           aligned_line_pairs=((1, 1),),
                           used_token_bijection=True,
                           line_delta=0)
        self.assertTrue(r.is_valid)

        h = StatefulHunkSpan("f.py", 0, ring="ring1", pre_removed_lines=(3,))
        self.assertTrue(h.is_ring1)
        self.assertTrue(h.is_pure_deletion_hunk)
        with self.assertRaises(ValueError):
            StatefulHunkSpan("f.py", 0, ring="ring9")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            StatefulHunkSpan("f.py", 0, old_start=0, old_count=1)
        with self.assertRaises(ValueError):
            StatefulHunkSpan("f.py", 0, new_start=0, new_count=1)
        with self.assertRaises(ValueError):
            StatefulHunkSpan("f.py", 0,
                             enclosing_symbol=None)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            StatefulHunkSpan("f.py", 0,
                             description=None)  # type: ignore[arg-type]
        ex_default = ApprovedHunkExemption("f.py", 0, reason="docs")
        self.assertFalse(ex_default.stage2_verified)
        with self.assertRaises(ValueError):
            ApprovedHunkExemption("f.py", 0, reason="   ")
        with self.assertRaises(ValueError):
            ApprovedHunkExemption("f.py", 0,
                                  reason=None)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            ApprovedHunkExemption("f.py", 0, reason="ok",
                                  exemption_id=None)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            ApprovedHunkExemption("f.py", 0, reason="ok",
                                  ring="ring9")  # type: ignore[arg-type]

    def test_coverage_map_immutability_and_aggregate_mode_lattice(self) -> None:
        self.assertEqual(ReceiptCoverageMap().aggregate_mode(),
                         "stateless_fast_skip")
        d_exempt = FileCoverageDisposition("a.py", "approved_ring2_exemption",
                                           "not_state_mutating")
        d_equiv = FileCoverageDisposition("b.py",
                                          "anchored_proof",
                                          "equivalence_proof",
                                          has_domain_restriction=True)
        d_trans = FileCoverageDisposition("c.py",
                                          "anchored_proof",
                                          "state_transition_proof",
                                          is_constant_state_reset=True)
        d_deg = FileCoverageDisposition(
            "d.py",
            "degraded_boundary",
            "inconclusive_boundary",
            boundary_reason="TLC state-space budget exceeded.")
        d_adv = FileCoverageDisposition("e.py", "degraded_boundary",
                                        "advisory_unverified")

        self.assertFalse(d_exempt.requires_stage2_scope_audit)
        self.assertTrue(d_equiv.requires_stage2_scope_audit)
        self.assertTrue(d_trans.requires_stage2_scope_audit)

        raw = {"a.py": d_exempt}
        cov1 = ReceiptCoverageMap(dispositions=raw)
        raw["z.py"] = d_deg  # Caller mutation must not leak.
        self.assertEqual(len(cov1), 1)
        self.assertIn("a.py", cov1)
        self.assertEqual(list(cov1), ["a.py"])
        self.assertEqual(cov1.files, ("a.py",))
        self.assertEqual(cov1.aggregate_mode(), "not_state_mutating")
        with self.assertRaises(TypeError):
            cov1.dispositions["x.py"] = d_deg  # type: ignore[index]

        cov_eq = ReceiptCoverageMap({"a.py": d_exempt, "b.py": d_equiv})
        self.assertEqual(cov_eq.aggregate_mode(), "equivalence_proof")
        self.assertTrue(cov_eq.requires_stage2_scope_audit)

        cov_tr = ReceiptCoverageMap({
            "a.py": d_exempt,
            "b.py": d_equiv,
            "c.py": d_trans
        })
        self.assertEqual(cov_tr.aggregate_mode(), "state_transition_proof")

        cov_deg = ReceiptCoverageMap({
            "a.py": d_exempt,
            "c.py": d_trans,
            "d.py": d_deg
        })
        self.assertEqual(cov_deg.aggregate_mode(), "inconclusive_boundary")

        cov_adv = ReceiptCoverageMap({"d.py": d_deg, "e.py": d_adv})
        self.assertEqual(cov_adv.aggregate_mode(), "advisory_unverified")
        self.assertGreater(PROOF_MODE_PRECEDENCE["inconclusive_boundary"],
                           PROOF_MODE_PRECEDENCE["state_transition_proof"])

        with self.assertRaises(ValueError):
            FileCoverageDisposition(
                "a.py", "bad", "not_state_mutating")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            FileCoverageDisposition("a.py", "anchored_proof",
                                    "bad")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            ReceiptCoverageMap({"wrong.py": d_exempt})
        with self.assertRaises(ValueError):
            ReceiptCoverageMap({"a.py": "nope"})  # type: ignore[dict-item]
        # Reject colliding keys normalizing to the same POSIX path (#10).
        with self.assertRaisesRegex(ValueError, "Duplicate normalized key"):
            ReceiptCoverageMap({"a.py": d_exempt, "./a.py": d_exempt})
        # Normalized lookup on __contains__ and get (#10) and structural hash (#16).
        self.assertIn("./a.py", cov1)
        self.assertEqual(cov1.get("./a.py"), d_exempt)
        self.assertNotIn(123, cov1)  # type: ignore[operator]
        self.assertIsNone(cov1.get(123))  # type: ignore[arg-type]
        self.assertNotIn("bad/../path.py", cov1)
        self.assertIsNone(cov1.get("bad/../path.py"))
        self.assertIsInstance(hash(cov1), int)
        self.assertEqual(hash(cov1),
                         hash(ReceiptCoverageMap({"./a.py": d_exempt})))
        # Reject None coercion to literal "None" (#9) and bad tuple elements (#23).
        with self.assertRaises(ValueError):
            FileCoverageDisposition(
                "a.py",
                "degraded_boundary",
                "inconclusive_boundary",
                boundary_reason=None)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            FileCoverageDisposition("a.py",
                                    "anchored_proof",
                                    "state_transition_proof",
                                    anchors=("bad",))  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            FileCoverageDisposition(
                "a.py",
                "anchored_proof",
                "state_transition_proof",
                stateful_hunks=("bad",))  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            FileCoverageDisposition(
                "a.py",
                "anchored_proof",
                "state_transition_proof",
                exemptions=("bad",))  # type: ignore[arg-type]

    def test_anchor_violation_and_result_raise_for_violations(self) -> None:
        with self.assertRaises(ValueError):
            AnchorViolation("C", "f.py", "msg", "fix",
                            image_role="mid")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            AnchorViolation("C", "f.py", "msg", "fix",
                            symbol_name=None)  # type: ignore[arg-type]
        raw_details = {"k": "v"}
        v1 = AnchorViolation("C1",
                             "a.py",
                             "m1",
                             "Fix A.",
                             hunk_index=0,
                             details=raw_details)
        raw_details["k"] = "mutated"
        self.assertEqual(v1.details["k"], "v")
        with self.assertRaises(TypeError):
            v1.details["x"] = "y"  # type: ignore[index]
        self.assertFalse(isinstance(v1, Hashable))
        v2 = AnchorViolation("C2", "b.py", "m2", "Fix A.")
        with self.assertRaises(ValueError):
            AnchorCheckResult(passed=True, violations=(v1,))
        with self.assertRaises(ValueError):
            AnchorCheckResult(passed=False, violations=())
        with self.assertRaises(ValueError):
            AnchorCheckResult(passed=False,
                              violations=("bad",))  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            AnchorCheckResult(passed=False,
                              violations=(v1,),
                              aggregate_mode="bad")  # type: ignore[arg-type]
        raw_cov = {("a.py", 0): "anchored"}
        ok_res = AnchorCheckResult(passed=True,
                                   covered_hunks=raw_cov,
                                   checked_files=("./b.py", "a.py"))
        raw_cov[("z.py", 9)] = "tampered"
        self.assertNotIn(("z.py", 9), ok_res.covered_hunks)
        with self.assertRaises(TypeError):
            ok_res.covered_hunks[("x.py", 0)] = "bad"  # type: ignore[index]
        self.assertFalse(isinstance(ok_res, Hashable))
        self.assertEqual(ok_res.checked_files, ("a.py", "b.py"))
        ok_res.raise_for_violations()
        bad_res = AnchorCheckResult(passed=False,
                                    violations=(v1, v2),
                                    checked_files=("b.py", "a.py"))
        with self.assertRaises(FormalGateError) as ctx:
            bad_res.raise_for_violations()
        self.assertEqual(ctx.exception.error_code, "ANCHOR_VERIFICATION_FAILED")
        self.assertEqual(ctx.exception.remediation, "Fix A.")
        self.assertIn("hunk #0", ctx.exception.message)
        self.assertEqual(ctx.exception.details["violation_count"], 2)


class DiffPathCodecTest(unittest.TestCase):
    """Covers quoted/escaped paths, octal UTF-8, `diff --git`, binary lines."""

    def test_unquote_git_diff_path_valid_cases(self) -> None:
        self.assertEqual(
            unquote_git_diff_path("a/src/foo.py", strip_prefix="a/"),
            "src/foo.py")
        self.assertEqual(
            unquote_git_diff_path("b/src/foo.py", strip_prefix="b/"),
            "src/foo.py")
        self.assertEqual(unquote_git_diff_path("a/src/foo.py"), "src/foo.py")
        self.assertEqual(unquote_git_diff_path("b/src/foo.py"), "src/foo.py")
        self.assertEqual(unquote_git_diff_path("plain.py"), "plain.py")
        self.assertEqual(
            unquote_git_diff_path("a/keep.py", strip_prefix="none"),
            "a/keep.py")
        self.assertEqual(unquote_git_diff_path(DEV_NULL_PATH), DEV_NULL_PATH)
        self.assertEqual(
            unquote_git_diff_path("a/foo.py\t2026-11-20 10:00:00 +0000",
                                  strip_prefix="a/"), "foo.py")
        quoted_u = f'"a/dir/{UNICODE_OCTAL}.py"\t2026-11-20'
        self.assertEqual(unquote_git_diff_path(quoted_u, strip_prefix="a/"),
                         f"dir/{UNICODE_TAG}.py")
        self.assertEqual(
            unquote_git_diff_path(f"b/dir/{UNICODE_TAG}.py", strip_prefix="b/"),
            f"dir/{UNICODE_TAG}.py")
        escaped_q = r'"a/has \"quote\" and \t tab.py"'
        self.assertEqual(unquote_git_diff_path(escaped_q, strip_prefix="a/"),
                         'has "quote" and \t tab.py')
        self.assertEqual(
            unquote_git_diff_path(r'"a/bell\a\b\f\v.py"', strip_prefix="a/"),
            "bell\x07\x08\x0c\x0b.py")
        # Literal leading/trailing spaces inside unquoted/quoted paths are preserved (#12).
        self.assertEqual(
            unquote_git_diff_path("a/ lead space.py \t2026-11-20",
                                  strip_prefix="a/"), " lead space.py ")
        self.assertEqual(
            unquote_git_diff_path("a/keep.py\tliteral",
                                  strip_prefix="a/",
                                  strip_trailing_timestamp=False),
            "keep.py\tliteral")
        # Raw C-escape decoder yields the literal backslash token (`\\` -> `\`),
        # while unquote_git_diff_path rejects literal `\` fail-closed (#12).
        self.assertEqual(decode_quoted_git_token(r'"a/sub\\item.py"', 0),
                         ("a/sub\\item.py", 16))
        with self.assertRaises(FormalGateError) as bs_ctx:
            unquote_git_diff_path(r'"a/sub\\item.py"', strip_prefix="a/")
        self.assertEqual(bs_ctx.exception.error_code, "INVALID_DIFF_PATH")
        with self.assertRaises(FormalGateError) as oq_ctx:
            decode_quoted_git_token("unquoted.py", 0)
        self.assertEqual(oq_ctx.exception.error_code, "INVALID_QUOTED_PATH")

    def test_unquote_git_diff_path_error_cases(self) -> None:
        with self.assertRaises(FormalGateError):
            unquote_git_diff_path(123)  # type: ignore[arg-type]
        for raw, code in (
            ("", "INVALID_DIFF_PATH"),
            ("   ", "INVALID_DIFF_PATH"),
            ('"/dev/null"', "INVALID_DIFF_PATH"),
            ('"a/unclosed.py', "INVALID_QUOTED_PATH"),
            ('"a/trunc\\', "INVALID_QUOTED_PATH"),
            (r'"a/bad\x41.py"', "INVALID_QUOTED_PATH"),
            (r'"a/short\12.py"', "INVALID_QUOTED_PATH"),
            (r'"a/over\400.py"', "INVALID_QUOTED_PATH"),
            (r'"a/badutf\377\376.py"', "INVALID_UTF8_PATH"),
            ('"a/bad\ud800.py"', "INVALID_UTF8_PATH"),
            ("a/bad\ud800.py", "INVALID_UTF8_PATH"),
            ('"a/ok.py" extra', "INVALID_QUOTED_PATH"),
            (r'"a/nul\000.py"', "INVALID_DIFF_PATH"),
            (r'"a/nl\n.py"', "INVALID_DIFF_PATH"),
            ("a/../escape.py", "INVALID_DIFF_PATH"),
            ("/etc/passwd", "INVALID_DIFF_PATH"),
        ):
            with self.subTest(raw=raw, expected=code):
                with self.assertRaises(FormalGateError) as ctx:
                    unquote_git_diff_path(raw, allow_dev_null=False)
                self.assertEqual(ctx.exception.error_code, code)
                self.assertTrue(ctx.exception.remediation)
        with self.assertRaises(ValueError):
            unquote_git_diff_path("a/x.py",
                                  strip_prefix="c/")  # type: ignore[arg-type]

    def test_parse_diff_git_header_variants(self) -> None:
        self.assertEqual(parse_diff_git_header("diff --git a/x.py b/x.py"),
                         ("x.py", "x.py"))
        self.assertEqual(parse_diff_git_header_info("diff --git a/x.py b/x.py"),
                         ("x.py", "x.py", False))
        # --no-prefix preserves literal top-level `b/` directory (#8).
        self.assertEqual(
            parse_diff_git_header_info("diff --git b/auth.py b/auth.py"),
            ("b/auth.py", "b/auth.py", True))
        self.assertEqual(
            parse_diff_git_header("diff --git a/dir b/f.py b/dir b/f.py"),
            ("dir b/f.py", "dir b/f.py"))
        self.assertEqual(
            parse_diff_git_header("diff --git a/old dir/a.py b/new dir/b.py"),
            ("old dir/a.py", "new dir/b.py"))
        self.assertEqual(
            parse_diff_git_header(
                f'diff --git "a/{UNICODE_OCTAL}.py" "b/{UNICODE_OCTAL}.py"'),
            (f"{UNICODE_TAG}.py", f"{UNICODE_TAG}.py"))
        self.assertEqual(
            parse_diff_git_header(
                f'diff --git "a/{UNICODE_OCTAL}.py" b/ascii.py'),
            (f"{UNICODE_TAG}.py", "ascii.py"))
        self.assertEqual(
            parse_diff_git_header(
                f'diff --git a/ascii.py "b/{UNICODE_OCTAL}.py"'),
            ("ascii.py", f"{UNICODE_TAG}.py"))
        self.assertEqual(parse_diff_git_header("diff --git foo.py foo.py"),
                         ("foo.py", "foo.py"))
        self.assertEqual(parse_diff_git_header("diff --git old.py new.py"),
                         ("old.py", "new.py"))
        for bad, code in (
            ("not diff --git", "MALFORMED_DIFF_HEADER"),
            ("diff --git   ", "MALFORMED_DIFF_HEADER"),
            ('diff --git "a/only.py"', "MALFORMED_DIFF_HEADER"),
            ('diff --git "a/a.py" "b/b.py" trailing', "MALFORMED_DIFF_HEADER"),
            ('diff --git "a/a.py" b/b"ad.py', "MALFORMED_DIFF_HEADER"),
            ('diff --git a/x.py "b/y.py" "b/z.py"', "MALFORMED_DIFF_HEADER"),
            ('diff --git a/x"1.py "b/y.py"', "MALFORMED_DIFF_HEADER"),
            ('diff --git a/x.py "b/unclosed', "MALFORMED_DIFF_HEADER"),
            ("diff --git a/dir b/old.py b/new.py", "AMBIGUOUS_DIFF_HEADER"),
            ("diff --git a/single_token", "MALFORMED_DIFF_HEADER"),
            ("diff --git too many unprefixed tokens", "MALFORMED_DIFF_HEADER"),
        ):
            with self.subTest(bad_header=bad):
                with self.assertRaises(FormalGateError) as ctx:
                    parse_diff_git_header(bad)
                self.assertEqual(ctx.exception.error_code, code)

    def test_parse_binary_differ_line(self) -> None:
        self.assertIsNone(parse_binary_differ_line("index 1234..5678"))
        self.assertEqual(
            parse_binary_differ_line("Binary files a/x.bin and b/x.bin differ"),
            ("x.bin", "x.bin"))
        # Unquoted paths containing literal ' and ' (#8).
        self.assertEqual(
            parse_binary_differ_line(
                "Binary files a/foo and bar.bin and b/foo and bar.bin differ"),
            ("foo and bar.bin", "foo and bar.bin"))
        self.assertEqual(
            parse_binary_differ_line(
                "Binary files foo and bar.bin and foo and bar.bin differ"),
            ("foo and bar.bin", "foo and bar.bin"))
        self.assertEqual(
            parse_binary_differ_line(
                "Binary files a/foo and bar.bin and /dev/null differ"),
            ("foo and bar.bin", None))
        self.assertEqual(
            parse_binary_differ_line(
                "Binary files /dev/null and b/foo and bar.bin differ"),
            (None, "foo and bar.bin"))
        self.assertEqual(
            parse_binary_differ_line(
                "Binary files a/old and a.bin and b/new.bin differ"),
            ("old and a.bin", "new.bin"))
        self.assertEqual(
            parse_binary_differ_line(
                f'Binary files a/foo and bar.bin and "b/{UNICODE_OCTAL}.bin" '
                "differ"), ("foo and bar.bin", f"{UNICODE_TAG}.bin"))
        self.assertEqual(
            parse_binary_differ_line(
                "Binary files /dev/null and b/new.png differ"),
            (None, "new.png"))
        self.assertEqual(
            parse_binary_differ_line("Files a/gone.bin and /dev/null differ"),
            ("gone.bin", None))
        self.assertEqual(
            parse_binary_differ_line(
                f'Binary files "a/a and b.png" and "b/{UNICODE_OCTAL}.png" differ'
            ), ("a and b.png", f"{UNICODE_TAG}.png"))
        self.assertEqual(
            parse_binary_differ_line(
                'Binary files "b/raw.bin" and "b/raw.bin" differ'),
            ("b/raw.bin", "b/raw.bin"))
        self.assertEqual(
            parse_binary_differ_line('Binary files "a/caf\\303\\251.bin" and '
                                     '"a/caf\\303\\251.bin" differ'),
            ("a/café.bin", "a/café.bin"))
        self.assertEqual(
            parse_binary_differ_line(
                'Binary files "a/caf\\303\\251.bin" and /dev/null differ'),
            ("café.bin", None))
        self.assertEqual(
            parse_binary_differ_line(
                'Binary files "a/caf\\303\\251.bin" and /dev/null differ',
                no_prefix=True), ("a/café.bin", None))
        self.assertEqual(
            parse_binary_differ_line(
                "Binary files a/foo.bin and /dev/null differ", no_prefix=True),
            ("a/foo.bin", None))
        self.assertEqual(
            parse_binary_differ_line(
                "Binary files /dev/null and b/bar.bin differ", no_prefix=True),
            (None, "b/bar.bin"))
        self.assertEqual(
            parse_binary_differ_line("Binary files old.bin and new.bin differ"),
            ("old.bin", "new.bin"))
        for bad in (
                'Binary files "a/x.bin" badsep "b/y.bin" differ',
                'Binary files a/x.bin and "b/y.bin" "b/z.bin" differ',
                'Binary files a/x"1.bin and "b/y.bin" differ',
                "Binary files a/onlyone differ",
                "Binary files a/x and y and z differ",
                "Binary files /dev/null and /dev/null differ",
        ):
            with self.subTest(bad_binary=bad):
                with self.assertRaises(FormalGateError):
                    parse_binary_differ_line(bad)


class UnifiedDiffParserTest(unittest.TestCase):
    """Covers full unified-diff parsing and fail-closed error handling."""

    def test_empty_and_multifile_standard_diff(self) -> None:
        self.assertEqual(parse_unified_diff(""), {})
        self.assertEqual(parse_unified_diff_list("   \n\n"), ())
        patch = ("diff --git a/alpha.py b/alpha.py\n"
                 "index 1111111..2222222 100644\n"
                 "--- a/alpha.py\n"
                 "+++ b/alpha.py\n"
                 "@@ -2,3 +2,4 @@ def foo():\n"
                 " ctx1\n"
                 "-old_line\n"
                 "+new_line_1\n"
                 "+new_line_2\n"
                 " ctx2\n"
                 "@@ -20 +21 @@\n"
                 "-single_old\n"
                 "+single_new\n"
                 "diff --git a/added.py b/added.py\n"
                 "new file mode 100644\n"
                 "index 0000000..3333333\n"
                 "--- /dev/null\n"
                 "+++ b/added.py\n"
                 "@@ -0,0 +1,2 @@\n"
                 "+first\n"
                 "+second\n"
                 "diff --git a/deleted.py b/deleted.py\n"
                 "deleted file mode 100644\n"
                 "index 4444444..0000000\n"
                 "--- a/deleted.py\n"
                 "+++ /dev/null\n"
                 "@@ -1,2 +0,0 @@\n"
                 "-dead1\n"
                 "-dead2\n")
        parsed = parse_unified_diff(patch)
        self.assertEqual(sorted(parsed), ["added.py", "alpha.py", "deleted.py"])
        alpha = parsed["alpha.py"]
        self.assertEqual(alpha.status, "modified")
        self.assertEqual(len(alpha.hunks), 2)
        self.assertEqual(alpha.hunks[0].section_header, "def foo():")
        self.assertEqual(alpha.hunks[0].pre_removed_lines, (3,))
        self.assertEqual(alpha.hunks[0].post_added_lines, (3, 4))
        self.assertEqual(alpha.hunks[1].old_count, 1)
        self.assertEqual(alpha.hunks[1].new_count, 1)
        self.assertEqual(alpha.sorted_pre_removed_lines, (3, 20))
        self.assertEqual(alpha.sorted_post_added_lines, (3, 4, 21))

        added = parsed["added.py"]
        self.assertTrue(added.is_addition)
        self.assertIsNone(added.old_path)
        self.assertEqual(added.status, "added")
        self.assertEqual(added.sorted_post_added_lines, (1, 2))

        deleted = parsed["deleted.py"]
        self.assertTrue(deleted.is_deletion)
        self.assertIsNone(deleted.new_path)
        self.assertEqual(deleted.status, "deleted")
        self.assertEqual(deleted.sorted_pre_removed_lines, (1, 2))

    def test_zero_context_hunks_bare_diff_and_hunk_body_header_like_lines(
            self) -> None:
        patch = ("--- a/doc.md\t2026-11-20 00:00:00\n"
                 "+++ b/doc.md\t2026-11-20 00:01:00\n"
                 "@@ -1,0 +2,2 @@\n"
                 "+--- fake minus header\n"
                 "++++ fake plus header\n"
                 "@@ -5,1 +7,0 @@\n"
                 "--- fake removed line\n"
                 "--- /dev/null\n"
                 "+++ b/uni.py\n"
                 "@@ -0,0 +1,1 @@\n"
                 "+val = 'a\u2028b'\n")
        parsed = parse_unified_diff(patch)
        self.assertEqual(parsed["doc.md"].hunks[0].post_added_lines, (2, 3))
        self.assertEqual(parsed["doc.md"].hunks[1].pre_removed_lines, (5,))
        self.assertEqual(parsed["uni.py"].sorted_post_added_lines, (1,))

    def test_rename_copy_mode_empty_add_delete_and_binary_patches(self) -> None:
        patch = (
            f'diff --git "a/old_{UNICODE_OCTAL}.py" "b/new_{UNICODE_OCTAL}.py"\n'
            "similarity index 100%\n"
            f'rename from "old_{UNICODE_OCTAL}.py"\n'
            f'rename to "new_{UNICODE_OCTAL}.py"\n'
            "diff --git a/src.py b/dst.py\n"
            "similarity index 90%\n"
            "copy from src.py\n"
            "copy to dst.py\n"
            "index aaa..bbb 100644\n"
            "--- a/src.py\n"
            "+++ b/dst.py\n"
            "@@ -1,1 +1,1 @@\n"
            "-a = 1\n"
            "+a = 2\n"
            "diff --git a/chmod.sh b/chmod.sh\n"
            "old mode 100644\n"
            "new mode 100755\n"
            "diff --git a/empty_new.txt b/empty_new.txt\n"
            "new file mode 100644\n"
            "index 0000000..e69de29\n"
            "diff --git a/empty_del.txt b/empty_del.txt\n"
            "deleted file mode 100644\n"
            "index e69de29..0000000\n"
            "diff --git a/blob.bin b/blob.bin\n"
            "index 111..222 100644\n"
            "GIT binary patch\n"
            "literal 4\n"
            "LcmZQzU|<5P00031\n"
            "\n"
            "literal 0\n"
            "HcmV?d00001\n"
            "diff --git a/img.png b/img.png\n"
            "dissimilarity index 85%\n"
            "Binary files /dev/null and b/img.png differ\n")
        parsed = parse_unified_diff(patch)
        ren = parsed[f"new_{UNICODE_TAG}.py"]
        self.assertTrue(ren.is_rename)
        self.assertEqual(ren.status, "renamed")
        self.assertEqual(ren.old_path, f"old_{UNICODE_TAG}.py")
        self.assertEqual(ren.similarity, 100)
        self.assertEqual(ren.hunks, ())

        cp = parsed["dst.py"]
        self.assertTrue(cp.is_copy)
        self.assertEqual(cp.status, "copied")
        self.assertEqual(cp.old_path, "src.py")
        self.assertEqual(cp.sorted_post_added_lines, (1,))

        ch = parsed["chmod.sh"]
        self.assertEqual((ch.old_mode, ch.new_mode), ("100644", "100755"))
        self.assertTrue(parsed["empty_new.txt"].is_addition)
        self.assertTrue(parsed["empty_del.txt"].is_deletion)
        self.assertTrue(parsed["blob.bin"].is_binary)
        self.assertEqual(parsed["img.png"].status, "binary")
        self.assertIsNone(parsed["img.png"].old_path)

    def test_no_newline_at_eof_markers(self) -> None:
        patch_both = ("diff --git a/eof.py b/eof.py\n"
                      "--- a/eof.py\n"
                      "+++ b/eof.py\n"
                      "@@ -1,1 +1,1 @@\n"
                      "-old\n"
                      "\\ No newline at end of file\n"
                      "+new\n"
                      "\\ No newline at end of file\n")
        both = parse_unified_diff(patch_both)["eof.py"].hunks[0]
        self.assertTrue(both.old_no_newline_at_eof)
        self.assertTrue(both.new_no_newline_at_eof)

        patch_ctx = ("--- a/c.py\n"
                     "+++ b/c.py\n"
                     "@@ -1,2 +1,2 @@\n"
                     "-old\n"
                     "+new\n"
                     " tail\n"
                     "\\ No newline at end of file\n")
        ctx_h = parse_unified_diff(patch_ctx)["c.py"].hunks[0]
        self.assertTrue(ctx_h.old_no_newline_at_eof)
        self.assertTrue(ctx_h.new_no_newline_at_eof)

    def test_non_strict_allows_leading_commit_preamble(self) -> None:
        patch = ("commit 1234\n"
                 "Author: Dev <dev@example.com>\n\n"
                 "diff --git a/a.py b/a.py\n"
                 "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x\n+y\n")
        with self.assertRaises(FormalGateError):
            parse_unified_diff(patch, strict=True)
        res = parse_unified_diff(patch, strict=False)
        self.assertEqual(res["a.py"].sorted_post_added_lines, (1,))

    def test_malformed_and_tampered_diffs_fail_closed(self) -> None:
        with self.assertRaises(FormalGateError):
            parse_unified_diff(b"not str")  # type: ignore[arg-type]
        cases = (
            ("diff --cc a.py\n", "COMBINED_DIFF_UNSUPPORTED"),
            ("diff --combined a.py\n", "COMBINED_DIFF_UNSUPPORTED"),
            ("diff --git a/x b/x\n--- a/x\n+++ b/x\n@@@ -1 -1 +1 @@@\n",
             "COMBINED_DIFF_UNSUPPORTED"),
            ("diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ bad @@\n",
             "MALFORMED_HUNK_HEADER"),
            ("diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1,0 +1,0 @@\n",
             "MALFORMED_HUNK_HEADER"),
            ("diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -0,1 +1,1 @@\n",
             "MALFORMED_HUNK_HEADER"),
            ("diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1,2 +1,2 @@\n-a\n",
             "TRUNCATED_DIFF_HUNK"),
            ("diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1,2 +1,2 @@\n\n-a\n",
             "TRUNCATED_DIFF_HUNK"),
            ("diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1,1 +1,1 @@\n-a\n-b\n",
             "HUNK_LINE_COUNT_MISMATCH"),
            ("diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1,1 +1,1 @@\n+a\n+b\n",
             "HUNK_LINE_COUNT_MISMATCH"),
            ("diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1,0 +1,1 @@\n ctx\n",
             "HUNK_LINE_COUNT_MISMATCH"),
            ("diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1,1 +1,1 @@\n?bad\n",
             "MALFORMED_DIFF_HUNK"),
            ("diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1,1 +1,1 @@\n"
             "-a\n+b\n+extra\n", "HUNK_LINE_COUNT_MISMATCH"),
            ("diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -5,2 +5,2 @@\n"
             " a\n b\n@@ -6,1 +6,1 @@\n-c\n+d\n", "HUNK_ORDER_INVALID"),
            ("@@ -1 +1 @@\n-a\n+b\n", "MALFORMED_DIFF_HEADER"),
            ("diff --git a/x b/x\n@@ -1 +1 @@\n-a\n+b\n",
             "MALFORMED_DIFF_HEADER"),
            ("diff --git a/x b/x\nBinary files a/x and b/x differ\n"
             "@@ -1 +1 @@\n", "MALFORMED_DIFF_HEADER"),
            ("diff --git a/x b/x\n--- a/x\n", "MALFORMED_DIFF_HEADER"),
            ("+++ b/x\n", "MALFORMED_DIFF_HEADER"),
            ("--- a/x\n--- a/y\n", "MALFORMED_DIFF_HEADER"),
            ("--- /dev/null\n+++ /dev/null\n", "MALFORMED_DIFF_HEADER"),
            ("diff --git a/x b/x\nnew file mode 100644\n--- a/x\n+++ b/x\n",
             "MALFORMED_DIFF_HEADER"),
            ("diff --git a/x b/x\ndeleted file mode 100644\n--- a/x\n+++ b/x\n",
             "MALFORMED_DIFF_HEADER"),
            ("diff --git a/x b/y\nrename from x\nrename to y\n"
             "--- /dev/null\n+++ b/y\n", "MALFORMED_DIFF_HEADER"),
            ("diff --git a/x b/y\nrename from x\nrename to y\n"
             "--- a/other\n+++ b/y\n", "MALFORMED_DIFF_HEADER"),
            ("diff --git a/x b/y\nrename from x\nrename to y\n"
             "--- a/x\n+++ /dev/null\n", "MALFORMED_DIFF_HEADER"),
            ("diff --git a/x b/y\nrename from x\nrename to y\n"
             "--- a/x\n+++ b/other\n", "MALFORMED_DIFF_HEADER"),
            ("diff --git a/x b/x\nold mode badmode\n", "MALFORMED_DIFF_HEADER"),
            ("diff --git a/x b/x\nsimilarity index 101%\n",
             "MALFORMED_DIFF_HEADER"),
            ("diff --git a/x b/x\nindex bad\n", "MALFORMED_DIFF_HEADER"),
            ("diff --git a/x b/x\nunknown header line\n",
             "MALFORMED_DIFF_HEADER"),
            ("\\ No newline at end of file\n", "MALFORMED_DIFF_HUNK"),
            ("--- a/x\n+++ b/x\n@@ -1 +1 @@\n\\ No newline at end of file\n",
             "MALFORMED_DIFF_HUNK"),
            ("--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n\\ No newline at end of file\n"
             "\\ No newline at end of file\n+b\n", "MALFORMED_DIFF_HUNK"),
            ("--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n"
             "\\ No newline at end of file\n\\ No newline at end of file\n",
             "MALFORMED_DIFF_HUNK"),
            ("--- a/x\n+++ b/x\n@@ -1,1 +1,1 @@\n a\n"
             "\\ No newline at end of file\n\\ No newline at end of file\n",
             "MALFORMED_DIFF_HUNK"),
            ("diff --git a/sample.py b/sample.py\n--- a/sample.py\n"
             "+++ b/sample.py\n@@ -1,2 +1,2 @@\n-old\n\\\n+new\n tail\n",
             "MALFORMED_DIFF_HUNK"),
            ("diff --git a/sample.py b/sample.py\n--- a/sample.py\n"
             "+++ b/sample.py\n@@ -1,2 +1,2 @@\n-old\n\\bogus\n+new\n tail\n",
             "MALFORMED_DIFF_HUNK"),
            ("random garbage text\n", "MALFORMED_DIFF_HEADER"),
            # Cross-check diff --git paths/modes against ---/+++ and Binary (#5).
            ("diff --git a/ring1.py b/ring1.py\n--- a/docs.md\n"
             "+++ b/docs.md\n@@ -1 +1 @@\n-a\n+b\n", "MALFORMED_DIFF_HEADER"),
            ("diff --git a/ring1.py b/ring1.py\n--- a/ring1.py\n"
             "+++ b/docs.md\n@@ -1 +1 @@\n-a\n+b\n", "MALFORMED_DIFF_HEADER"),
            ("diff --git a/chmod.sh b/chmod.sh\nold mode 100644\n"
             "new mode 100755\n--- a/other.py\n+++ b/other.py\n"
             "@@ -1 +1 @@\n-a\n+b\n", "MALFORMED_DIFF_HEADER"),
            ("diff --git a/r.bin b/r.bin\ndeleted file mode 100644\n"
             "Binary files a/r.bin and b/r.bin differ\n",
             "MALFORMED_DIFF_HEADER"),
            ("diff --git a/r.bin b/r.bin\nnew file mode 100644\n"
             "Binary files a/r.bin and b/r.bin differ\n",
             "MALFORMED_DIFF_HEADER"),
            ("diff --git a/r.bin b/r.bin\n"
             "Binary files a/other.bin and b/r.bin differ\n",
             "MALFORMED_DIFF_HEADER"),
            ("diff --git a/r.bin b/r.bin\n"
             "Binary files a/r.bin and b/other.bin differ\n",
             "MALFORMED_DIFF_HEADER"),
            ("diff --git a/r.bin b/r.bin\n"
             "Binary files a/r.bin and b/r.bin differ\n"
             "--- a/r.bin\n+++ b/r.bin\n", "MALFORMED_DIFF_HEADER"),
            ("diff --git a/x.py b/y.py\nrename from x.py\n",
             "MALFORMED_DIFF_HEADER"),
            ("diff --git a/x.py b/y.py\ncopy from x.py\n",
             "MALFORMED_DIFF_HEADER"),
            ("diff --git a/x.py b/y.py\nrename from x.py\nrename to y.py\n"
             "copy from x.py\ncopy to y.py\n", "MALFORMED_DIFF_HEADER"),
            # Contradictory / duplicate rename or copy headers (#3).
            ("diff --git a/real.py b/real.py\n"
             "rename from fake_old.py\nrename to fake_new.py\n",
             "MALFORMED_DIFF_HEADER"),
            ("diff --git a/old.py b/real.py\n"
             "rename from old.py\nrename to fake.py\n",
             "MALFORMED_DIFF_HEADER"),
            ("diff --git a/real.py b/real.py\n"
             "copy from fake.py\ncopy to real.py\n", "MALFORMED_DIFF_HEADER"),
            ("diff --git a/x.py b/y.py\n"
             "rename from x.py\nrename from x.py\nrename to y.py\n",
             "MALFORMED_DIFF_HEADER"),
            ("diff --git a/x.py b/y.py\n"
             "rename from x.py\nrename to y.py\nrename to y.py\n",
             "MALFORMED_DIFF_HEADER"),
            ("diff --git a/x.py b/y.py\n"
             "copy from x.py\ncopy from x.py\ncopy to y.py\n",
             "MALFORMED_DIFF_HEADER"),
            ("diff --git a/dir b/old.py b/new.py\n"
             "rename from dir b/old.py\nrename from dir b/old.py\n"
             "rename to new.py\n", "MALFORMED_DIFF_HEADER"),
            # Contradictory new/deleted file mode with rename/copy (#4).
            ("diff --git a/x.py b/y.py\nnew file mode 100644\n"
             "rename from x.py\nrename to y.py\n", "MALFORMED_DIFF_HEADER"),
            ("diff --git a/x.py b/y.py\ndeleted file mode 100644\n"
             "rename from x.py\nrename to y.py\n", "MALFORMED_DIFF_HEADER"),
            ("diff --git a/x.py b/y.py\nnew file mode 100644\n"
             "copy from x.py\ncopy to y.py\n", "MALFORMED_DIFF_HEADER"),
            ("diff --git a/x.py b/y.py\ndeleted file mode 100644\n"
             "copy from x.py\ncopy to y.py\n", "MALFORMED_DIFF_HEADER"),
            # Unresolved / tampered ambiguous `diff --git` headers (#8).
            ("diff --git a/dir b/old.py b/new.py\n", "AMBIGUOUS_DIFF_HEADER"),
            ("diff --git a/dir b/old.py b/new.py\n"
             "rename from spoof.py\nrename to new.py\n",
             "MALFORMED_DIFF_HEADER"),
            # Empty / malformed GIT binary patch stanza (#6).
            ("diff --git a/b.bin b/b.bin\nGIT binary patch\n",
             "MALFORMED_DIFF_HEADER"),
            ("diff --git a/b.bin b/b.bin\nGIT binary patch\n"
             "not a valid base85 stanza\n", "MALFORMED_DIFF_HEADER"),
            # Non-ASCII digits inside hunk/similarity headers (#26).
            ("diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n"
             "@@ -\u0661 +\u0661 @@\n-a\n+b\n", "MALFORMED_HUNK_HEADER"),
            ("diff --git a/x.py b/y.py\nsimilarity index \u0669\u0669%\n",
             "MALFORMED_DIFF_HEADER"),
            ("diff --git   \n", "MALFORMED_DIFF_HEADER"),
        )
        for text, expected_code in cases:
            with self.subTest(expected=expected_code, text=text[:48]):
                with self.assertRaises(FormalGateError) as ctx:
                    parse_unified_diff(text)
                self.assertEqual(ctx.exception.error_code, expected_code)
                self.assertTrue(ctx.exception.remediation)

        dup = ("diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n"
               "@@ -1 +1 @@\n-a\n+b\n"
               "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n"
               "@@ -1 +1 @@\n-b\n+c\n")
        self.assertEqual(len(parse_unified_diff_list(dup)), 2)
        with self.assertRaises(FormalGateError) as ctx:
            parse_unified_diff(dup)
        self.assertEqual(ctx.exception.error_code, "DUPLICATE_DIFF_FILE")

        for valid_marker in ("\\ No newline at end of file", "\\ "):
            valid = ("diff --git a/sample.py b/sample.py\n"
                     "--- a/sample.py\n+++ b/sample.py\n"
                     f"@@ -1 +1 @@\n-old\n{valid_marker}\n+new\n")
            for strict_flag in (True, False):
                with self.subTest(valid_marker=valid_marker,
                                  strict=strict_flag):
                    spans = parse_unified_diff_list(valid, strict=strict_flag)
                    self.assertTrue(spans[0].hunks[0].old_no_newline_at_eof)
        for bad_marker in ("\\", "\\bogus"):
            malformed = ("diff --git a/sample.py b/sample.py\n"
                         "--- a/sample.py\n+++ b/sample.py\n"
                         f"@@ -1,2 +1,2 @@\n-old\n{bad_marker}\n+new\n tail\n")
            for strict_flag in (True, False):
                with self.subTest(bad_marker=bad_marker, strict=strict_flag):
                    with self.assertRaises(FormalGateError) as ctx:
                        parse_unified_diff_list(malformed, strict=strict_flag)
                    self.assertEqual(ctx.exception.error_code,
                                     "MALFORMED_DIFF_HUNK")

    def test_git_binary_patch_followed_by_bare_diff_and_ambiguity(self) -> None:
        # Concatenated bare diff after GIT binary patch must NOT be dropped (#6).
        patch = ("diff --git a/blob.bin b/blob.bin\n"
                 "GIT binary patch\n"
                 "literal 0\n"
                 "HcmV?d00001\n"
                 "\n"
                 "--- a/ring1.py\n"
                 "+++ b/ring1.py\n"
                 "@@ -1 +1 @@\n"
                 "-guard()\n"
                 "+pass\n")
        parsed = parse_unified_diff(patch)
        self.assertEqual(sorted(parsed.keys()), ["blob.bin", "ring1.py"])
        self.assertTrue(parsed["blob.bin"].is_binary)
        self.assertEqual(parsed["ring1.py"].sorted_post_added_lines, (1,))
        # Returned mapping must be immutable MappingProxyType (#28).
        with self.assertRaises(TypeError):
            parsed["injected.py"] = parsed["ring1.py"]  # type: ignore[index]

        # Real `git diff -M` rename containing ' b/' resolves cleanly (#8).
        ambig_rename = ("diff --git a/dir b/old.py b/new.py\n"
                        "similarity index 100%\n"
                        "rename from dir b/old.py\n"
                        "rename to new.py\n")
        ren = parse_unified_diff(ambig_rename)
        self.assertEqual(ren["new.py"].old_path, "dir b/old.py")
        self.assertEqual(ren["new.py"].new_path, "new.py")

        # --no-prefix diff keeps real top-level `b/` directory intact (#8).
        nopfx = ("diff --git b/auth.py b/auth.py\n"
                 "--- b/auth.py\n"
                 "+++ b/auth.py\n"
                 "@@ -1 +1 @@\n"
                 "-old()\n"
                 "+new()\n")
        np_map = parse_unified_diff(nopfx)
        self.assertIn("b/auth.py", np_map)
        self.assertEqual(np_map["b/auth.py"].old_path, "b/auth.py")

        # --no-prefix binary files under top-level `a/` and `b/` (#5).
        nopfx_bin = ('diff --git "a/caf\\303\\251.bin" "a/caf\\303\\251.bin"\n'
                     'Binary files "a/caf\\303\\251.bin" and '
                     '"a/caf\\303\\251.bin" differ\n'
                     "diff --git a/foo.bin a/foo.bin\n"
                     "deleted file mode 100644\n"
                     "Binary files a/foo.bin and /dev/null differ\n"
                     "diff --git b/bar.bin b/bar.bin\n"
                     "new file mode 100644\n"
                     "Binary files /dev/null and b/bar.bin differ\n")
        np_bin = parse_unified_diff(nopfx_bin)
        self.assertEqual(sorted(np_bin.keys()),
                         ["a/café.bin", "a/foo.bin", "b/bar.bin"])
        self.assertTrue(np_bin["a/café.bin"].is_binary)
        self.assertEqual(np_bin["a/café.bin"].old_path, "a/café.bin")
        self.assertTrue(np_bin["a/foo.bin"].is_deletion)
        self.assertEqual(np_bin["a/foo.bin"].old_path, "a/foo.bin")
        self.assertTrue(np_bin["b/bar.bin"].is_addition)
        self.assertEqual(np_bin["b/bar.bin"].new_path, "b/bar.bin")


class SpanRemapperTest(unittest.TestCase):
    """Covers exact token-bijection remapping and `SequenceMatcher` fallback."""

    def test_exact_token_projection_across_ktfmt_yapf_wrap_and_unwrap(
            self) -> None:
        origin = ("def header():\n"
                  "    return compute(alpha, beta, gamma)\n"
                  "def sibling():\n"
                  "    return 1\n")
        wrapped = ("def header():\n"
                   "    return compute(\n"
                   "        alpha,\n"
                   "        beta,\n"
                   "        gamma,\n"
                   "    )\n"
                   "def sibling():\n"
                   "    return 1\n")
        pairs = [
            (1, 1),
            (2, 2),
            (2, 3),
            (2, 4),
            (2, 5),
            (2, 6),
            (3, 7),
            (4, 8),
        ]
        a_compute = SymbolAnchor("m.py",
                                 "compute",
                                 2,
                                 2,
                                 enclosing_start_line=1,
                                 enclosing_end_line=2)
        a_sibling = SymbolAnchor("m.py", "sibling", 3, 4)
        res = remap_anchor_spans_between_blobs(origin,
                                               wrapped, [a_compute, a_sibling],
                                               aligned_token_line_pairs=pairs)
        self.assertTrue(all_anchors_remapped_valid(res))
        r0, r1 = res
        self.assertEqual(r0.status, "mapped_exact_tokens")
        self.assertTrue(r0.used_token_bijection)
        self.assertIsNotNone(r0.remapped_anchor)
        r0_anc = r0.remapped_anchor
        self.assertEqual((r0_anc.start_line, r0_anc.end_line),
                         (2, 6))  # type: ignore[union-attr]
        self.assertEqual(
            (r0_anc.enclosing_start_line, r0_anc.enclosing_end_line),
            (1, 6))  # type: ignore[union-attr]
        self.assertEqual(len(r0.aligned_line_pairs), 5)
        self.assertIsNotNone(r1.remapped_anchor)
        r1_anc = r1.remapped_anchor
        self.assertEqual((r1_anc.start_line, r1_anc.end_line),
                         (7, 8))  # type: ignore[union-attr]
        self.assertEqual(r1.line_delta, 4)

        # Reverse unwrap: 5 wrapped lines collapse back to single line 2.
        rev_pairs = [(c, o) for o, c in pairs]
        back = remap_anchor_spans_between_blobs(
            wrapped,
            origin,
            [r0_anc],  # type: ignore[list-item]
            aligned_token_line_pairs=rev_pairs)
        self.assertEqual(back[0].status, "mapped_exact_tokens")
        self.assertIsNotNone(back[0].remapped_anchor)
        b_anc = back[0].remapped_anchor
        self.assertEqual((b_anc.start_line, b_anc.end_line),
                         (2, 2))  # type: ignore[union-attr]

    def test_token_mode_falls_back_on_pure_comment_span(self) -> None:
        origin = "# header comment\n# note\ndef f():\n    pass\n"
        cand = "# extra banner\n# header comment\n# note\ndef f():\n    pass\n"
        pairs = [(3, 4), (4, 5)]
        comment_anchor = SymbolAnchor("m.py", "comment", 1, 2)
        res = remap_anchor_spans_between_blobs(origin,
                                               cand, [comment_anchor],
                                               aligned_token_line_pairs=pairs)
        self.assertEqual(res[0].status, "mapped_shifted")
        self.assertFalse(res[0].used_token_bijection)
        self.assertIsNotNone(res[0].remapped_anchor)
        c_anc = res[0].remapped_anchor
        self.assertEqual((c_anc.start_line, c_anc.end_line),
                         (2, 3))  # type: ignore[union-attr]
        self.assertIn("fallback", res[0].reason)

    def test_aligned_token_pair_validation_errors(self) -> None:
        self.assertEqual(
            remap_anchor_spans_between_blobs("a\n",
                                             "a\n", [],
                                             aligned_token_line_pairs=[(1, 1)]),
            ())
        for bad_pairs, code in (
            ([(1,)], "INVALID_TOKEN_LINE_PAIR"),
            ([(True, 1)], "INVALID_TOKEN_LINE_PAIR"),
            ([("1", 1)], "INVALID_TOKEN_LINE_PAIR"),
            ([(3, 1)], "INVALID_TOKEN_LINE_PAIR"),
            ([(1, 3)], "INVALID_TOKEN_LINE_PAIR"),
            ([(2, 1), (1, 2)], "NON_MONOTONIC_TOKEN_PAIRS"),
        ):
            with self.subTest(bad_pairs=bad_pairs, code=code):
                with self.assertRaises(FormalGateError) as ctx:
                    remap_anchor_spans_between_blobs(
                        "a\nb\n",
                        "a\nb\n", [],
                        aligned_token_line_pairs=bad_pairs
                    )  # type: ignore[arg-type]
                self.assertEqual(ctx.exception.error_code, code)

        # Non-monotonic allowed when explicitly disabled.
        ok = remap_anchor_spans_between_blobs("a\nb\n",
                                              "a\nb\n",
                                              [SymbolAnchor("m.py", "a", 1, 1)],
                                              aligned_token_line_pairs=[(2, 2),
                                                                        (1, 1)],
                                              validate_monotonic_pairs=False)
        self.assertEqual(ok[0].status, "mapped_exact_tokens")

    def test_sequence_matcher_identical_and_shift(self) -> None:
        base = "a\nb\nc\nd\ne\n"
        anc_mid = SymbolAnchor("f.py",
                               "c",
                               3,
                               4,
                               enclosing_start_line=2,
                               enclosing_end_line=5)
        self.assertEqual(
            remap_anchor_spans_between_blobs(base, base, [anc_mid])[0].status,
            "mapped_identical")

        shifted_down = "h1\nh2\na\nb\nc\nd\ne\n"
        r_down = remap_anchor_spans_between_blobs(base, shifted_down,
                                                  [anc_mid])[0]
        self.assertEqual(r_down.status, "mapped_shifted")
        self.assertEqual(r_down.line_delta, 2)
        self.assertIsNotNone(r_down.remapped_anchor)
        self.assertEqual((r_down.remapped_anchor.start_line,
                          r_down.remapped_anchor.end_line),
                         (5, 6))  # type: ignore[union-attr]
        self.assertEqual(r_down.remapped_anchor.enclosing_start_line,
                         4)  # type: ignore[union-attr]

        shifted_up = "c\nd\ne\n"
        r_up = remap_anchor_spans_between_blobs(
            base, shifted_up, [SymbolAnchor("f.py", "c", 3, 4)])[0]
        self.assertEqual(r_up.status, "mapped_shifted")
        self.assertEqual(r_up.line_delta, -2)

        # Edit strictly below `anc_mid`'s enclosing span leaves anchor identical.
        tail_edit = "a\nb\nc\nd\ne\n# trailer\n"
        r_same = remap_anchor_spans_between_blobs(base, tail_edit, [anc_mid])[0]
        self.assertEqual(r_same.status, "mapped_identical")
        self.assertEqual(r_same.line_delta, 0)

    def test_sequence_matcher_detects_enclosing_span_mutations(self) -> None:
        # QA #2: mutation inside enclosing span MUST yield status="modified".
        origin = ("def foo():\n"
                  "    check()\n"
                  "    state = 1\n"
                  "    return state\n")
        anc_inner = SymbolAnchor("sm.py",
                                 "state",
                                 3,
                                 3,
                                 enclosing_start_line=1,
                                 enclosing_end_line=4)
        expanded = ("def foo():\n"
                    "    bypass()\n"
                    "    backdoor()\n"
                    "    state = 1\n"
                    "    return state\n")
        r_exp = remap_anchor_spans_between_blobs(origin, expanded,
                                                 [anc_inner])[0]
        self.assertEqual(r_exp.status, "modified")
        self.assertFalse(r_exp.is_valid)
        self.assertIn("Enclosing span", r_exp.reason)

        same_len = ("def foo():\n"
                    "    bypass()\n"
                    "    state = 1\n"
                    "    return state\n")
        r_rep = remap_anchor_spans_between_blobs(origin, same_len,
                                                 [anc_inner])[0]
        self.assertEqual(r_rep.status, "modified")
        self.assertFalse(r_rep.is_valid)

        inserted = ("def foo():\n"
                    "    check()\n"
                    "    state = 1\n"
                    "    inject()\n"
                    "    return state\n")
        r_ins = remap_anchor_spans_between_blobs(origin, inserted,
                                                 [anc_inner])[0]
        self.assertEqual(r_ins.status, "modified")
        self.assertFalse(r_ins.is_valid)

    def test_sequence_matcher_inner_mutations_and_deletions(self) -> None:
        base = "a\nb\nc\nd\ne\n"
        anc_mid = SymbolAnchor("f.py",
                               "c",
                               3,
                               4,
                               enclosing_start_line=2,
                               enclosing_end_line=5)
        r_ins = remap_anchor_spans_between_blobs(base,
                                                 "a\nb\nc\nINSERTED\nd\ne\n",
                                                 [anc_mid])[0]
        self.assertEqual(r_ins.status, "modified")
        self.assertFalse(r_ins.is_valid)
        self.assertEqual(
            (r_ins.remapped_anchor.start_line, r_ins.remapped_anchor.end_line),
            (3, 5))  # type: ignore[union-attr]

        r_mut = remap_anchor_spans_between_blobs(base, "a\nb\nc_NEW\nd\ne\n",
                                                 [anc_mid])[0]
        self.assertEqual(r_mut.status, "modified")
        self.assertFalse(r_mut.is_valid)
        self.assertIsNotNone(r_mut.remapped_anchor)

        # Combine delete/replace AND interior insertion in a single anchor.
        mix_anc = SymbolAnchor("f.py",
                               "a",
                               2,
                               5,
                               enclosing_start_line=1,
                               enclosing_end_line=6)
        r_mix = remap_anchor_spans_between_blobs(
            "x\na\nb\nc\nd\ne\n", "x\na\nMOD\nc\nINS1\nINS2\nd\ne\n",
            [mix_anc])[0]
        self.assertEqual(r_mix.status, "modified")
        self.assertEqual(
            (r_mix.remapped_anchor.start_line, r_mix.remapped_anchor.end_line),
            (2, 7))  # type: ignore[union-attr]
        self.assertEqual((r_mix.remapped_anchor.enclosing_start_line,
                          r_mix.remapped_anchor.enclosing_end_line),
                         (1, 8))  # type: ignore[union-attr]

        r_part = remap_anchor_spans_between_blobs(base, "a\nb\nc\ne\n",
                                                  [anc_mid])[0]
        self.assertEqual(r_part.status, "modified")
        self.assertEqual((r_part.remapped_anchor.start_line,
                          r_part.remapped_anchor.end_line),
                         (3, 3))  # type: ignore[union-attr]

        r_del = remap_anchor_spans_between_blobs(base, "a\nb\ne\n",
                                                 [anc_mid])[0]
        self.assertEqual(r_del.status, "deleted")
        self.assertIsNone(r_del.remapped_anchor)
        self.assertFalse(r_del.is_valid)

        r_emptied = remap_anchor_spans_between_blobs(base, "", [anc_mid])[0]
        self.assertEqual(r_emptied.status, "deleted")

    def test_sequence_matcher_oob_and_autojunk_disabled(self) -> None:
        r_oob = remap_anchor_spans_between_blobs(
            "only1\n", "only1\n", [SymbolAnchor("f.py", "x", 1, 3)])[0]
        self.assertEqual(r_oob.status, "unmapped_out_of_bounds")
        r_enc_oob = remap_anchor_spans_between_blobs("a\nb\n", "a\nb\n", [
            SymbolAnchor(
                "f.py", "x", 1, 1, enclosing_start_line=1, enclosing_end_line=5)
        ])[0]
        self.assertEqual(r_enc_oob.status, "unmapped_out_of_bounds")

        # Large file determinism (>200 repeating brace lines: autojunk=False).
        big_o = "\n".join(["}"] * 260 + ["target_state_fn()"]) + "\n"
        big_c = "\n".join(["// pad", "// pad2"] + ["}"] * 260 +
                          ["target_state_fn()"]) + "\n"
        r_big = remap_anchor_spans_between_blobs(
            big_o, big_c,
            [SymbolAnchor("big.cc", "target_state_fn", 261, 261)])[0]
        self.assertEqual(r_big.status, "mapped_shifted")
        self.assertEqual(r_big.remapped_anchor.start_line,
                         263)  # type: ignore[union-attr]
        self.assertGreaterEqual(len(build_line_diff_opcodes("a\n", "b\n")), 1)

    def test_remap_disposition_anchors_dual_and_failure(self) -> None:
        a_pre = SymbolAnchor("old.py", "old_step", 2, 2, image_role="pre")
        a_post = SymbolAnchor("new.py", "new_step", 2, 2, image_role="post")
        stale_h = StatefulHunkSpan("new.py", 0, post_added_lines=(2,))
        cand_h = StatefulHunkSpan("new.py", 0, post_added_lines=(4,))
        disp = FileCoverageDisposition(
            file_path="new.py",
            old_path="old.py",
            disposition_kind="anchored_proof",
            proof_mode="equivalence_proof",
            stateful_hunks=(stale_h,),
            anchors=(a_pre, a_post),
        )
        # Keep anchors & hunks intact when texts omitted (`UNSET`).
        same_disp, empty_out = remap_disposition_anchors(disp)
        self.assertIsNotNone(same_disp)
        self.assertEqual(empty_out, ())
        self.assertEqual(same_disp.stateful_hunks,
                         (stale_h,))  # type: ignore[union-attr]

        moved_disp, outcomes = remap_disposition_anchors(
            disp,
            origin_pre_text="h\ndef old_step(): pass\n",
            candidate_pre_text="# c1\nh\ndef old_step(): pass\n",
            origin_post_text="h\ndef new_step(): pass\n",
            candidate_post_text="# c1\n# c2\nh\ndef new_step(): pass\n",
        )
        self.assertIsNotNone(moved_disp)
        self.assertEqual(len(outcomes), 2)
        self.assertEqual(moved_disp.pre_anchors[0].start_line,
                         3)  # type: ignore[union-attr]
        self.assertEqual(moved_disp.post_anchors[0].start_line,
                         4)  # type: ignore[union-attr]
        # Stale origin stateful_hunks dropped when candidate_stateful_hunks omitted (#3).
        self.assertEqual(moved_disp.stateful_hunks,
                         ())  # type: ignore[union-attr]

        # Caller can supply refreshed candidate_stateful_hunks.
        with_cand_h, _ = remap_disposition_anchors(
            disp,
            origin_post_text="h\ndef new_step(): pass\n",
            candidate_post_text="# c1\n# c2\nh\ndef new_step(): pass\n",
            candidate_stateful_hunks=(cand_h,),
        )
        self.assertEqual(with_cand_h.stateful_hunks,
                         (cand_h,))  # type: ignore[union-attr]

        failed_disp, fail_out = remap_disposition_anchors(
            disp,
            origin_post_text="h\ndef new_step(): pass\n",
            candidate_post_text="h\n",
        )
        self.assertIsNone(failed_disp)
        self.assertEqual(fail_out[0].status, "deleted")

        # Half-supplied pairs (`UNSET` on one side) must fail closed (#3).
        with self.assertRaises(FormalGateError) as inc_ctx:
            remap_disposition_anchors(disp, origin_post_text="a\n")
        self.assertEqual(inc_ctx.exception.error_code, "INCOMPLETE_REMAP_INPUT")
        with self.assertRaises(FormalGateError) as inc_pre:
            remap_disposition_anchors(disp, candidate_pre_text="a\n")
        self.assertEqual(inc_pre.exception.error_code, "INCOMPLETE_REMAP_INPUT")

        # Explicit None for deleted/missing candidate or origin fails closed (#3).
        del_disp, del_out = remap_disposition_anchors(
            disp,
            origin_post_text="h\ndef new_step(): pass\n",
            candidate_post_text=None,
        )
        self.assertIsNone(del_disp)
        self.assertEqual(del_out[0].status, "deleted")
        miss_disp, miss_out = remap_disposition_anchors(
            disp,
            origin_post_text=None,
            candidate_post_text="h\n",
        )
        self.assertIsNone(miss_disp)
        self.assertEqual(miss_out[0].status, "unmapped_out_of_bounds")

        # Non-string blob text rejected (#3).
        with self.assertRaises(FormalGateError) as blob_ctx:
            remap_disposition_anchors(
                disp,
                origin_post_text=b"bytes",  # type: ignore[arg-type]
                candidate_post_text="h\n",
            )
        self.assertEqual(blob_ctx.exception.error_code, "INVALID_BLOB_TEXT")

        # Disposition with post anchor only skips empty pre_anchors cleanly.
        post_only = FileCoverageDisposition(file_path="new.py",
                                            disposition_kind="anchored_proof",
                                            proof_mode="state_transition_proof",
                                            anchors=(a_post,))
        p_disp, p_out = remap_disposition_anchors(
            post_only,
            origin_post_text="h\ndef new_step(): pass\n",
            candidate_post_text="h\ndef new_step(): pass\n",
        )
        self.assertIsNotNone(p_disp)
        self.assertEqual(len(p_out), 1)
        # No pre anchors with supplied pre pair still clears stale hunks without error.
        skip_pre, skip_out = remap_disposition_anchors(
            post_only,
            origin_pre_text="x\n",
            candidate_pre_text="x\n",
        )
        self.assertIsNotNone(skip_pre)
        self.assertEqual(skip_out, ())


class StateAnchorCheckerTest(unittest.TestCase):
    """Covers `StateAnchorChecker`, dual anchors, exemptions, and provider."""

    def test_contains_symbol_token_and_verify_anchor_against_text(self) -> None:
        self.assertTrue(contains_symbol_token("def foo():", "foo"))
        self.assertFalse(contains_symbol_token("def foobar():", "foo"))
        self.assertFalse(contains_symbol_token("def my_step():", "_step"))
        self.assertTrue(contains_symbol_token("void Foo::bar()", "Foo::bar"))
        self.assertTrue(
            contains_symbol_token(f"def {UNICODE_TAG}():", UNICODE_TAG))
        self.assertFalse(
            contains_symbol_token(f"def {UNICODE_TAG}2():", UNICODE_TAG))
        self.assertTrue(contains_symbol_token("def 🚀_fn():", "🚀_fn"))
        self.assertFalse(contains_symbol_token("", "foo"))
        self.assertFalse(contains_symbol_token("foo", "  "))

        a = SymbolAnchor("a.py",
                         "step",
                         2,
                         2,
                         enclosing_start_line=1,
                         enclosing_end_line=5)
        self.assertEqual(
            verify_anchor_against_text(a,
                                       "l1\ndef step():\n",
                                       expected_path="a.py")[0].code,
            "ANCHOR_OUT_OF_BOUNDS")
        self.assertEqual(
            verify_anchor_against_text(SymbolAnchor("a.py", "step", 1, 2),
                                       None,
                                       expected_path="other.py")[0].code,
            "ANCHOR_PATH_MISMATCH")
        errs_missing = verify_anchor_against_text(
            SymbolAnchor("a.py", "step", 1, 2), None)
        self.assertEqual(errs_missing[0].code, "ANCHOR_FILE_MISSING")
        errs_oob = verify_anchor_against_text(
            SymbolAnchor("a.py", "step", 1, 5), "one\ntwo\n")
        self.assertEqual(errs_oob[0].code, "ANCHOR_OUT_OF_BOUNDS")
        errs_sym = verify_anchor_against_text(
            SymbolAnchor("a.py", "missing_fn", 1, 2), "one\ntwo\n")
        self.assertEqual(errs_sym[0].code, "ANCHOR_SYMBOL_NOT_FOUND")
        self.assertEqual(
            verify_anchor_against_text(SymbolAnchor("a.py", "missing_fn", 1, 2),
                                       "one\ntwo\n",
                                       verify_symbol_token=False), ())

    def test_build_stateful_hunk_spans_validation(self) -> None:
        fdiff = parse_unified_diff(
            "--- a/s.py\n+++ b/s.py\n@@ -1 +1 @@\n-a\n+b\n")["s.py"]
        spans = build_stateful_hunk_spans(fdiff, hunk_rings={0: "ring2"})
        self.assertEqual(spans[0].ring, "ring2")
        with self.assertRaises(ValueError):
            build_stateful_hunk_spans(fdiff, hunk_rings={9: "ring2"})

    def test_multi_hunk_ring1_gap_and_exemptions(self) -> None:
        h0 = StatefulHunkSpan("sm.py",
                              0,
                              ring="ring1",
                              pre_removed_lines=(2,),
                              post_added_lines=(2,))
        h1_r1 = StatefulHunkSpan("sm.py",
                                 1,
                                 ring="ring1",
                                 pre_removed_lines=(20,),
                                 post_added_lines=(20,))
        h1_r2 = StatefulHunkSpan("sm.py",
                                 1,
                                 ring="ring2",
                                 pre_removed_lines=(20,),
                                 post_added_lines=(20,))
        a0 = SymbolAnchor("sm.py", "handle_foo", 1, 4)
        checker = StateAnchorChecker()

        # Hunk 0 anchored MUST NOT mask unanchored Ring-1 Hunk 1.
        gap = FileCoverageDisposition("sm.py",
                                      "anchored_proof",
                                      "state_transition_proof",
                                      stateful_hunks=(h0, h1_r1),
                                      anchors=(a0,))
        res_gap = checker.check_file_disposition(gap)
        self.assertFalse(res_gap.passed)
        self.assertEqual([v.code for v in res_gap.violations],
                         ["UNCOVERED_HUNK"])
        self.assertEqual(res_gap.violations[0].hunk_index, 1)

        # Ring-1 exemption is forbidden even when stage2_verified=True.
        ex_r1 = ApprovedHunkExemption("sm.py",
                                      1,
                                      reason="logging only",
                                      stage2_verified=True,
                                      ring="ring2")
        bad_ex = FileCoverageDisposition("sm.py",
                                         "anchored_proof",
                                         "state_transition_proof",
                                         stateful_hunks=(h0, h1_r1),
                                         anchors=(a0,),
                                         exemptions=(ex_r1,))
        res_r1 = checker.check_file_disposition(bad_ex)
        self.assertFalse(res_r1.passed)
        self.assertEqual(res_r1.violations[0].code, "RING1_EXEMPTION_FORBIDDEN")

        # Exemption with ring="ring1" targeting a ring2 hunk is also rejected.
        ex_bad_tag = ApprovedHunkExemption("sm.py",
                                           1,
                                           reason="bad",
                                           stage2_verified=True,
                                           ring="ring1")
        res_tag = checker.check_file_disposition(
            FileCoverageDisposition("sm.py",
                                    "anchored_proof",
                                    "state_transition_proof",
                                    stateful_hunks=(h0, h1_r2),
                                    anchors=(a0,),
                                    exemptions=(ex_bad_tag,)))
        self.assertEqual(res_tag.violations[0].code,
                         "RING1_EXEMPTION_FORBIDDEN")

        # Unverified Stage-2 exemption is rejected.
        ex_unv = ApprovedHunkExemption("sm.py",
                                       1,
                                       reason="pending",
                                       stage2_verified=False,
                                       ring="ring2")
        res_unv = checker.check_file_disposition(
            FileCoverageDisposition("sm.py",
                                    "anchored_proof",
                                    "state_transition_proof",
                                    stateful_hunks=(h0, h1_r2),
                                    anchors=(a0,),
                                    exemptions=(ex_unv,)))
        self.assertEqual(res_unv.violations[0].code, "UNVERIFIED_EXEMPTION")

        # Valid Ring-2 Stage-2 exemption passes alongside anchored Ring-1 hunk.
        ex_ok = ApprovedHunkExemption("sm.py",
                                      1,
                                      reason="comment/log line",
                                      stage2_verified=True,
                                      ring="ring2")
        res_ok = checker.check_file_disposition(
            FileCoverageDisposition("sm.py",
                                    "anchored_proof",
                                    "state_transition_proof",
                                    stateful_hunks=(h0, h1_r2),
                                    anchors=(a0,),
                                    exemptions=(ex_ok,)))
        self.assertTrue(res_ok.passed, res_ok.violations)
        self.assertEqual(res_ok.covered_hunks[("sm.py", 0)], "anchored")
        self.assertEqual(res_ok.covered_hunks[("sm.py", 1)], "exempted")

    def test_enclosing_span_and_full_line_coverage_modes(self) -> None:
        h = StatefulHunkSpan("e.py", 0, post_added_lines=(12, 18))
        anc_enc = SymbolAnchor("e.py",
                               "fn",
                               10,
                               12,
                               enclosing_start_line=10,
                               enclosing_end_line=20)
        disp = FileCoverageDisposition("e.py",
                                       "anchored_proof",
                                       "state_transition_proof",
                                       stateful_hunks=(h,),
                                       anchors=(anc_enc,))
        self.assertTrue(
            StateAnchorChecker(
                allow_enclosing_span=True).check_file_disposition(disp).passed)
        # Strict direct line mode fails when 18 is outside direct [10, 12].
        strict_full = StateAnchorChecker(allow_enclosing_span=False,
                                         require_full_line_coverage=True)
        self.assertFalse(strict_full.check_file_disposition(disp).passed)
        # With enclosing span enabled + full line coverage, [10, 20] covers all.
        res_enc = StateAnchorChecker(
            allow_enclosing_span=True,
            require_full_line_coverage=True).check_file_disposition(disp)
        self.assertTrue(res_enc.passed)
        self.assertEqual(res_enc.covered_hunks[("e.py", 0)],
                         "anchored_enclosing")

    def test_state_anchor_checker_is_frozen_and_validates_config(self) -> None:
        checker = StateAnchorChecker()
        with self.assertRaises(FrozenInstanceError):
            checker.verify_symbol_tokens = False  # type: ignore[misc]
        for bad_cfg in (
                dict(allow_enclosing_span=1),
                dict(require_full_line_coverage="yes"),
                dict(verify_symbol_tokens=None),
                dict(allow_degraded_boundary=0),
                dict(max_blob_bytes=0),
                dict(max_blob_bytes=True),
        ):
            with self.subTest(bad_cfg=bad_cfg):
                with self.assertRaises(ValueError):
                    StateAnchorChecker(**bad_cfg)  # type: ignore[arg-type]

    def test_blob_text_resolver_keys_missing_and_source_error(self) -> None:
        # Unnormalized key `./sm.py` must be matched to catch invalid anchor (#7).
        cov = ReceiptCoverageMap({
            "sm.py":
                FileCoverageDisposition(
                    "sm.py",
                    "anchored_proof",
                    "state_transition_proof",
                    stateful_hunks=(StatefulHunkSpan("sm.py",
                                                     0,
                                                     post_added_lines=(1,)),),
                    anchors=(SymbolAnchor("sm.py", "BOGUS", 1, 999),),
                ),
        })
        res = StateAnchorChecker().check_coverage_map(
            cov, post_texts={"./sm.py": "def real(): pass\n"})
        self.assertFalse(res.passed)
        self.assertEqual(res.aggregate_mode, "advisory_unverified")
        self.assertIn("ANCHOR_OUT_OF_BOUNDS", {v.code for v in res.violations})

        # Absent key in non-None snapshot map fails closed (`ANCHOR_FILE_MISSING`).
        miss = StateAnchorChecker().check_coverage_map(
            cov, post_texts={"other.py": "x\n"})
        self.assertFalse(miss.passed)
        self.assertIn("ANCHOR_FILE_MISSING", {v.code for v in miss.violations})

        # Colliding normalized keys fail closed across all map inputs (#10).
        diff_a = parse_unified_diff(
            "--- a/sm.py\n+++ b/sm.py\n@@ -1 +1 @@\n-a\n+b\n")["sm.py"]
        with self.assertRaisesRegex(ValueError, "Duplicate normalized key"):
            StateAnchorChecker().check_coverage_map(ReceiptCoverageMap(),
                                                    post_texts={
                                                        "sm.py": "a\n",
                                                        "./sm.py": "b\n"
                                                    })
        with self.assertRaisesRegex(ValueError, "Duplicate normalized key"):
            StateAnchorChecker().check_coverage_map(ReceiptCoverageMap(),
                                                    pre_texts={
                                                        "sm.py": "a\n",
                                                        "./sm.py": "b\n"
                                                    })
        with self.assertRaisesRegex(ValueError, "Duplicate normalized key"):
            StateAnchorChecker().check_coverage_map(ReceiptCoverageMap(),
                                                    diffs_by_file={
                                                        "sm.py": diff_a,
                                                        "./sm.py": diff_a
                                                    })
        with self.assertRaisesRegex(ValueError, "canonical_path"):
            StateAnchorChecker().check_coverage_map(
                ReceiptCoverageMap(), diffs_by_file={"b.py": diff_a})
        with self.assertRaisesRegex(ValueError, "FileDiffLineSpans"):
            StateAnchorChecker().check_coverage_map(
                ReceiptCoverageMap(),
                diffs_by_file={"sm.py": "not_a_span"
                              },  # type: ignore[dict-item]
            )
        with self.assertRaisesRegex(ValueError, "Duplicate normalized key"):
            StateAnchorChecker().check_coverage_map(ReceiptCoverageMap(),
                                                    hunks_by_file={
                                                        "sm.py": (),
                                                        "./sm.py": ()
                                                    })

        # Empty resolver raises FormalGateError (not AssertionError) on direct load (#18).
        empty_resolver = _BlobTextResolver(
            pre_texts=None,
            post_texts=None,
            commit_provider=None,
            commit_sha=None,
            max_blob_bytes=1024,
        )
        with self.assertRaises(FormalGateError) as ctx:
            empty_resolver.load("post", "sm.py")
        self.assertEqual(ctx.exception.error_code, "MISSING_TEXT_SOURCE")

    def test_authoritative_diff_parity_blocks_receipt_spoofing(self) -> None:
        # Diff has two hunks (#0 at line 1, #1 at line 10).
        two_hunk = parse_unified_diff(
            "diff --git a/sm.py b/sm.py\n"
            "--- a/sm.py\n"
            "+++ b/sm.py\n"
            "@@ -1,1 +1,1 @@\n-old0\n+new0\n"
            "@@ -10,1 +10,1 @@\n-old1\n+new1\n")["sm.py"]
        h0 = StatefulHunkSpan("sm.py",
                              0,
                              old_start=1,
                              old_count=1,
                              new_start=1,
                              new_count=1,
                              pre_removed_lines=(1,),
                              post_added_lines=(1,))
        h1_r2 = StatefulHunkSpan("sm.py",
                                 1,
                                 ring="ring2",
                                 old_start=10,
                                 old_count=1,
                                 new_start=10,
                                 new_count=1,
                                 pre_removed_lines=(10,),
                                 post_added_lines=(10,))
        a0 = SymbolAnchor("sm.py", "fn0", 1, 1)
        checker = StateAnchorChecker()

        # Dropping hunk #1 from receipt cannot hide it behind diffs_by_file (#1).
        drop_disp = FileCoverageDisposition("sm.py",
                                            "anchored_proof",
                                            "state_transition_proof",
                                            stateful_hunks=(h0,),
                                            anchors=(a0,))
        drop_res = checker.check_file_disposition(drop_disp, diff_span=two_hunk)
        self.assertFalse(drop_res.passed)
        self.assertEqual(drop_res.aggregate_mode, "advisory_unverified")
        self.assertIn("DIFF_HUNK_MISMATCH",
                      {v.code for v in drop_res.violations})
        self.assertIn("UNCOVERED_HUNK", {v.code for v in drop_res.violations})

        # Altered line bounds / extra receipt hunk rejected as DIFF_HUNK_MISMATCH.
        bad_h1 = StatefulHunkSpan("sm.py",
                                  1,
                                  old_start=10,
                                  old_count=1,
                                  new_start=10,
                                  new_count=1,
                                  pre_removed_lines=(10,),
                                  post_added_lines=(99,))
        extra_h2 = StatefulHunkSpan("sm.py", 2, post_added_lines=(20,))
        tamper = FileCoverageDisposition("sm.py",
                                         "anchored_proof",
                                         "state_transition_proof",
                                         stateful_hunks=(h0, bad_h1, extra_h2),
                                         anchors=(a0,))
        t_res = checker.check_file_disposition(tamper, diff_span=two_hunk)
        self.assertIn("DIFF_HUNK_MISMATCH", {v.code for v in t_res.violations})

        # Matching spans allow ring="ring2" annotation merge for exemption.
        valid_merge = FileCoverageDisposition(
            "sm.py",
            "anchored_proof",
            "state_transition_proof",
            stateful_hunks=(h0, h1_r2),
            anchors=(a0,),
            exemptions=(ApprovedHunkExemption("sm.py",
                                              1,
                                              reason="log tweak",
                                              stage2_verified=True,
                                              ring="ring2"),),
        )
        m_res = checker.check_file_disposition(valid_merge, diff_span=two_hunk)
        self.assertTrue(m_res.passed, m_res.violations)
        self.assertEqual(m_res.covered_hunks[("sm.py", 1)], "exempted")

        # Spoofed `is_file_deletion=True` and wrong `old_path` rejected (#1).
        spoof_del = FileCoverageDisposition(
            "sm.py",
            "anchored_proof",
            "state_transition_proof",
            is_file_deletion=True,
            old_path="unrelated.py",
            anchors=(SymbolAnchor("unrelated.py", "fn", 1, 1,
                                  image_role="pre"),),
        )
        sd_res = checker.check_file_disposition(spoof_del, diff_span=two_hunk)
        codes = {v.code for v in sd_res.violations}
        self.assertIn("DELETION_FLAG_MISMATCH", codes)
        self.assertIn("OLD_PATH_MISMATCH", codes)

        # Duplicate / mismatched hunk path in hunks_by_file against diff_span.
        bad_override = checker.check_file_disposition(
            FileCoverageDisposition("sm.py",
                                    "anchored_proof",
                                    "state_transition_proof",
                                    anchors=(a0,)),
            hunks=(h0, h0, StatefulHunkSpan("other.py",
                                            1,
                                            post_added_lines=(1,))),
            diff_span=two_hunk,
        )
        ov_codes = {v.code for v in bad_override.violations}
        self.assertTrue({"DUPLICATE_HUNK_INDEX",
                         "HUNK_PATH_MISMATCH"}.issubset(ov_codes))

    def test_failed_coverage_map_forces_advisory_unverified_mode(self) -> None:
        # Even a missing file with an empty map must not report stateless_fast_skip (#13).
        res = StateAnchorChecker().check_coverage_map(
            ReceiptCoverageMap(), required_files=("stateful.py",))
        self.assertFalse(res.passed)
        self.assertEqual(res.aggregate_mode, "advisory_unverified")
        self.assertEqual([v.code for v in res.violations],
                         ["MISSING_FILE_DISPOSITION"])

    def test_equivalence_proof_dual_anchors_and_rename_parity(self) -> None:
        pre_blob = "def old_step(x):\n    return x + 1\n"
        post_blob = "def new_step(x):\n    return x + 1\n"
        h = StatefulHunkSpan("new.py",
                             0,
                             old_path="old.py",
                             pre_removed_lines=(2,),
                             post_added_lines=(2,),
                             old_start=1,
                             old_count=2,
                             new_start=1,
                             new_count=2)
        a_pre = SymbolAnchor("old.py",
                             "old_step",
                             1,
                             2,
                             image_role="pre",
                             formal_symbol="old_step")
        a_post = SymbolAnchor("new.py",
                              "new_step",
                              1,
                              2,
                              image_role="post",
                              formal_symbol="new_step")
        checker = StateAnchorChecker()

        ok = checker.check_file_disposition(FileCoverageDisposition(
            "new.py",
            "anchored_proof",
            "equivalence_proof",
            old_path="old.py",
            stateful_hunks=(h,),
            anchors=(a_pre, a_post)),
                                            pre_text=pre_blob,
                                            post_text=post_blob)
        self.assertTrue(ok.passed, ok.violations)
        self.assertEqual(ok.covered_hunks[("new.py", 0)],
                         "anchored_pre_and_post")

        # Missing pre anchor -> fails with MISSING_EQUIVALENCE_PRE_ANCHOR.
        no_pre = checker.check_file_disposition(
            FileCoverageDisposition("new.py",
                                    "anchored_proof",
                                    "equivalence_proof",
                                    old_path="old.py",
                                    stateful_hunks=(h,),
                                    anchors=(a_post,)))
        self.assertEqual([v.code for v in no_pre.violations],
                         ["MISSING_EQUIVALENCE_PRE_ANCHOR"])

        # Missing post anchor -> fails with MISSING_EQUIVALENCE_POST_ANCHOR.
        no_post = checker.check_file_disposition(
            FileCoverageDisposition("new.py",
                                    "anchored_proof",
                                    "equivalence_proof",
                                    old_path="old.py",
                                    stateful_hunks=(h,),
                                    anchors=(a_pre,)))
        self.assertEqual([v.code for v in no_post.violations],
                         ["MISSING_EQUIVALENCE_POST_ANCHOR"])

        # Wrong pre anchor path (`new.py` instead of `old.py`) rejected.
        wrong_pre = SymbolAnchor("new.py", "old_step", 1, 2, image_role="pre")
        bad_path = checker.check_file_disposition(
            FileCoverageDisposition("new.py",
                                    "anchored_proof",
                                    "equivalence_proof",
                                    old_path="old.py",
                                    stateful_hunks=(h,),
                                    anchors=(wrong_pre, a_post)))
        self.assertIn("ANCHOR_PATH_MISMATCH",
                      {v.code for v in bad_path.violations})
        self.assertIn("MISSING_EQUIVALENCE_PRE_ANCHOR",
                      {v.code for v in bad_path.violations})

        # Pure insertion inside an existing routine (`old_count=0, old_start=1`).
        h_ins = StatefulHunkSpan("new.py",
                                 0,
                                 old_path="old.py",
                                 post_added_lines=(2,),
                                 old_start=1,
                                 old_count=0,
                                 new_start=2,
                                 new_count=1)
        ins_ok = checker.check_file_disposition(
            FileCoverageDisposition("new.py",
                                    "anchored_proof",
                                    "equivalence_proof",
                                    old_path="old.py",
                                    stateful_hunks=(h_ins,),
                                    anchors=(a_pre, a_post)))
        self.assertTrue(ins_ok.passed, ins_ok.violations)

        # Brand new file (`old_start=0`) cannot have pre-image equivalence.
        h_brand_new = StatefulHunkSpan("new.py",
                                       0,
                                       post_added_lines=(1,),
                                       old_start=0,
                                       old_count=0,
                                       new_start=1,
                                       new_count=1)
        new_fail = checker.check_file_disposition(
            FileCoverageDisposition("new.py",
                                    "anchored_proof",
                                    "equivalence_proof",
                                    stateful_hunks=(h_brand_new,),
                                    anchors=(a_post,)))
        self.assertEqual([v.code for v in new_fail.violations],
                         ["MISSING_EQUIVALENCE_PRE_ANCHOR"])

        # Pure deletion cannot pass equivalence without post image.
        h_del = StatefulHunkSpan("gone.py",
                                 0,
                                 old_path="gone.py",
                                 pre_removed_lines=(1,),
                                 is_file_deletion=True)
        a_gone = SymbolAnchor("gone.py", "old_step", 1, 1, image_role="pre")
        del_fail = checker.check_file_disposition(
            FileCoverageDisposition("gone.py",
                                    "anchored_proof",
                                    "equivalence_proof",
                                    is_file_deletion=True,
                                    old_path="gone.py",
                                    stateful_hunks=(h_del,),
                                    anchors=(a_gone,)))
        self.assertEqual([v.code for v in del_fail.violations],
                         ["MISSING_EQUIVALENCE_POST_ANCHOR"])

        # Surviving file pure-deletion hunk `-U0` top-of-file insertion (#11).
        h_bof_ins = StatefulHunkSpan("new.py",
                                     0,
                                     old_path="old.py",
                                     post_added_lines=(1,),
                                     old_start=0,
                                     old_count=0,
                                     new_start=1,
                                     new_count=1)
        bof_ok = checker.check_file_disposition(FileCoverageDisposition(
            "new.py",
            "anchored_proof",
            "equivalence_proof",
            old_path="old.py",
            stateful_hunks=(h_bof_ins,),
            anchors=(a_pre, a_post)),
                                                pre_text=pre_blob,
                                                post_text=post_blob)
        self.assertTrue(bof_ok.passed, bof_ok.violations)
        # Pre-existing empty 0-line file yields empty pre target -> fail closed.
        bof_empty_pre = checker.check_file_disposition(FileCoverageDisposition(
            "new.py",
            "anchored_proof",
            "equivalence_proof",
            old_path="old.py",
            stateful_hunks=(h_bof_ins,),
            anchors=(a_post,)),
                                                       pre_text="",
                                                       post_text=post_blob)
        self.assertEqual([v.code for v in bof_empty_pre.violations],
                         ["MISSING_EQUIVALENCE_PRE_ANCHOR"])

    def test_equivalence_proof_zero_hunk_pure_rename_requires_both_anchors(
            self) -> None:
        # QA #27: zero-hunk equivalence_proof must have BOTH valid pre and post.
        a_pre = SymbolAnchor("old.py", "old_step", 1, 1, image_role="pre")
        a_post = SymbolAnchor("new.py", "old_step", 1, 1, image_role="post")
        checker = StateAnchorChecker()
        only_post = checker.check_file_disposition(
            FileCoverageDisposition("new.py",
                                    "anchored_proof",
                                    "equivalence_proof",
                                    old_path="old.py",
                                    anchors=(a_post,)))
        self.assertEqual([v.code for v in only_post.violations],
                         ["MISSING_EQUIVALENCE_PRE_ANCHOR"])
        only_pre = checker.check_file_disposition(
            FileCoverageDisposition("new.py",
                                    "anchored_proof",
                                    "equivalence_proof",
                                    old_path="old.py",
                                    anchors=(a_pre,)))
        self.assertEqual([v.code for v in only_pre.violations],
                         ["MISSING_EQUIVALENCE_POST_ANCHOR"])
        both = checker.check_file_disposition(
            FileCoverageDisposition("new.py",
                                    "anchored_proof",
                                    "equivalence_proof",
                                    old_path="old.py",
                                    anchors=(a_pre, a_post)))
        self.assertTrue(both.passed, both.violations)

        # Zero-hunk equivalence_proof for a deleted file fails closed (#1).
        del_zero = checker.check_file_disposition(
            FileCoverageDisposition("gone.py",
                                    "anchored_proof",
                                    "equivalence_proof",
                                    old_path="gone.py",
                                    is_file_deletion=True,
                                    anchors=(SymbolAnchor("gone.py",
                                                          "old_step",
                                                          1,
                                                          1,
                                                          image_role="pre"),)))
        self.assertEqual([v.code for v in del_zero.violations],
                         ["MISSING_EQUIVALENCE_POST_ANCHOR"])
        del_zero_diff = checker.check_file_disposition(
            FileCoverageDisposition("gone.py",
                                    "anchored_proof",
                                    "equivalence_proof",
                                    old_path="gone.py",
                                    is_file_deletion=True,
                                    anchors=(SymbolAnchor("gone.py",
                                                          "old_step",
                                                          1,
                                                          1,
                                                          image_role="pre"),)),
            diff_span=FileDiffLineSpans("gone.py", None, status="deleted"),
        )
        self.assertEqual([v.code for v in del_zero_diff.violations],
                         ["MISSING_EQUIVALENCE_POST_ANCHOR"])

    def test_equivalence_proof_edge_hunks_and_deletions(self) -> None:
        pre_blob = "def old_step(x):\n    return x + 1\n"
        post_blob = "def new_step(x):\n    return x + 1\n"
        a_pre = SymbolAnchor("old.py",
                             "old_step",
                             1,
                             2,
                             image_role="pre",
                             formal_symbol="old_step")
        a_post = SymbolAnchor("new.py",
                              "new_step",
                              1,
                              2,
                              image_role="post",
                              formal_symbol="new_step")
        checker = StateAnchorChecker()
        # Surviving file pure-deletion of line 1 (`-1,1 +0,0`) clamps to line 1.
        h_rm_l1 = StatefulHunkSpan("new.py",
                                   0,
                                   old_path="old.py",
                                   pre_removed_lines=(1,),
                                   old_start=1,
                                   old_count=1,
                                   new_start=0,
                                   new_count=0)
        ok_rm = checker.check_file_disposition(FileCoverageDisposition(
            "new.py",
            "anchored_proof",
            "equivalence_proof",
            old_path="old.py",
            anchors=(a_pre, a_post)),
                                               hunks=(h_rm_l1,),
                                               pre_text=pre_blob,
                                               post_text=post_blob)
        self.assertTrue(ok_rm.passed, ok_rm.violations)

        # Surviving file emptied to 0 lines fails equivalence post anchor.
        fail_empty = checker.check_file_disposition(FileCoverageDisposition(
            "new.py",
            "anchored_proof",
            "equivalence_proof",
            old_path="old.py",
            anchors=(a_pre,)),
                                                    hunks=(h_rm_l1,),
                                                    pre_text=pre_blob,
                                                    post_text="")
        self.assertEqual([v.code for v in fail_empty.violations],
                         ["MISSING_EQUIVALENCE_POST_ANCHOR"])

        # Context-only equivalence hunk (`old_count=1, new_count=1`, empty +/-).
        h_ctx = StatefulHunkSpan("new.py",
                                 0,
                                 old_path="old.py",
                                 old_start=1,
                                 old_count=2,
                                 new_start=1,
                                 new_count=2)
        self.assertTrue(
            checker.check_file_disposition(
                FileCoverageDisposition("new.py",
                                        "anchored_proof",
                                        "equivalence_proof",
                                        old_path="old.py",
                                        anchors=(a_pre, a_post)),
                hunks=(h_ctx,),
            ).passed)

        # Empty synthetic equivalence hunk (`0,0`).
        h_zero = StatefulHunkSpan("new.py", 0, old_path="old.py")
        fail_zero = checker.check_file_disposition(FileCoverageDisposition(
            "new.py",
            "anchored_proof",
            "equivalence_proof",
            old_path="old.py",
            anchors=(a_pre, a_post)),
                                                   hunks=(h_zero,))
        self.assertEqual({v.code for v in fail_zero.violations}, {
            "MISSING_EQUIVALENCE_PRE_ANCHOR", "MISSING_EQUIVALENCE_POST_ANCHOR"
        })

    def test_deletion_hunks_and_special_dispositions(self) -> None:
        checker = StateAnchorChecker()
        # Whole-file deletion with pre-image anchor passes.
        h_del = StatefulHunkSpan("dead.py",
                                 0,
                                 old_path="dead.py",
                                 pre_removed_lines=(1, 2),
                                 is_file_deletion=True)
        a_pre = SymbolAnchor("dead.py", "cleanup", 1, 2, image_role="pre")
        ok = checker.check_file_disposition(
            FileCoverageDisposition("dead.py",
                                    "anchored_proof",
                                    "state_transition_proof",
                                    is_file_deletion=True,
                                    old_path="dead.py",
                                    stateful_hunks=(h_del,),
                                    anchors=(a_pre,)),
            pre_text="def cleanup():\n    pass\n")
        self.assertTrue(ok.passed, ok.violations)
        self.assertEqual(ok.covered_hunks[("dead.py", 0)],
                         "anchored_pre_deletion")

        fail_del = checker.check_file_disposition(
            FileCoverageDisposition("dead.py",
                                    "anchored_proof",
                                    "state_transition_proof",
                                    is_file_deletion=True,
                                    stateful_hunks=(h_del,)))
        self.assertEqual([v.code for v in fail_del.violations],
                         ["MISSING_PRE_ANCHOR_ON_DELETION"])

        # Pure-deletion hunk in a surviving file accepts pre anchor OR strictly
        # bracketing post anchor covering BOTH sides of the deletion gap (#4).
        h_surv_u0 = StatefulHunkSpan("live.py",
                                     0,
                                     pre_removed_lines=(5,),
                                     old_start=5,
                                     old_count=1,
                                     new_start=4,
                                     new_count=0)
        res_pre = checker.check_file_disposition(
            FileCoverageDisposition("live.py",
                                    "anchored_proof",
                                    "state_transition_proof",
                                    stateful_hunks=(h_surv_u0,),
                                    anchors=(SymbolAnchor("live.py",
                                                          "rm",
                                                          5,
                                                          5,
                                                          image_role="pre"),)))
        self.assertTrue(res_pre.passed)
        # Adjacent `-U0` deletion right AFTER `keep` [1, 3] is NOT bracketed -> FAIL.
        res_adj = checker.check_file_disposition(
            FileCoverageDisposition("live.py",
                                    "anchored_proof",
                                    "state_transition_proof",
                                    stateful_hunks=(h_surv_u0,),
                                    anchors=(SymbolAnchor("live.py",
                                                          "keep",
                                                          1,
                                                          4,
                                                          image_role="post"),)),
            post_text="def keep():\n    a = 1\n    b = 2\n    return a\n")
        self.assertEqual([v.code for v in res_adj.violations],
                         ["UNCOVERED_HUNK"])
        # Whole-function deletion inside `wrap` [1, 6] (`4..5` strictly interior) PASSES.
        res_bracket_u0 = checker.check_file_disposition(
            FileCoverageDisposition("live.py",
                                    "anchored_proof",
                                    "state_transition_proof",
                                    stateful_hunks=(h_surv_u0,),
                                    anchors=(SymbolAnchor("live.py",
                                                          "wrap",
                                                          1,
                                                          6,
                                                          image_role="post"),)),
            post_text="def wrap():\n    a = 1\n    b = 2\n    c = 3\n"
            "    d = 4\n    return d\n")
        self.assertTrue(res_bracket_u0.passed, res_bracket_u0.violations)
        # BOF deletion (`@@ -1,10 +0,0 @@`) cannot be bracketed -> FAIL.
        h_bof = StatefulHunkSpan("live.py",
                                 0,
                                 pre_removed_lines=tuple(range(1, 11)),
                                 old_start=1,
                                 old_count=10,
                                 new_start=0,
                                 new_count=0)
        res_bof = checker.check_file_disposition(
            FileCoverageDisposition("live.py",
                                    "anchored_proof",
                                    "state_transition_proof",
                                    stateful_hunks=(h_bof,),
                                    anchors=(SymbolAnchor("live.py",
                                                          "next_fn",
                                                          1,
                                                          5,
                                                          image_role="post"),)),
            post_text="def next_fn():\n    a\n    b\n    c\n    d\n")
        self.assertEqual([v.code for v in res_bof.violations],
                         ["UNCOVERED_HUNK"])
        # `-U3` context diff deleting line 6 inside `bar` [4, 6] (#4).
        post_u3 = "def foo():\n    return 1\n# sep\ndef bar():\n    x = 1\n    return x\n"
        h_u3 = StatefulHunkSpan("f.py",
                                0,
                                pre_removed_lines=(6,),
                                old_start=3,
                                old_count=5,
                                new_start=3,
                                new_count=4)
        res_u3_ok = checker.check_file_disposition(FileCoverageDisposition(
            "f.py",
            "anchored_proof",
            "state_transition_proof",
            stateful_hunks=(h_u3,),
            anchors=(SymbolAnchor("f.py", "bar", 4, 6, image_role="post"),)),
                                                   post_text=post_u3)
        self.assertTrue(res_u3_ok.passed, res_u3_ok.violations)
        # Unrelated preceding `foo` [1, 3] must be REJECTED.
        res_u3_bad = checker.check_file_disposition(FileCoverageDisposition(
            "f.py",
            "anchored_proof",
            "state_transition_proof",
            stateful_hunks=(h_u3,),
            anchors=(SymbolAnchor("f.py", "foo", 1, 3, image_role="post"),)),
                                                    post_text=post_u3)
        self.assertEqual([v.code for v in res_u3_bad.violations],
                         ["UNCOVERED_HUNK"])
        res_none = checker.check_file_disposition(
            FileCoverageDisposition("live.py",
                                    "anchored_proof",
                                    "state_transition_proof",
                                    stateful_hunks=(h_surv_u0,)))
        self.assertEqual(res_none.violations[0].code, "UNCOVERED_HUNK")

        # Empty hunk and proof with 0 hunks / 0 anchors.
        res_empty_h = checker.check_file_disposition(
            FileCoverageDisposition("e.py",
                                    "anchored_proof",
                                    "state_transition_proof",
                                    stateful_hunks=(StatefulHunkSpan("e.py",
                                                                     0),)))
        self.assertEqual(res_empty_h.violations[0].code, "UNCOVERED_HUNK")
        res_empty_p = checker.check_file_disposition(
            FileCoverageDisposition("e.py", "anchored_proof",
                                    "state_transition_proof"))
        self.assertEqual(res_empty_p.violations[0].code, "NO_ANCHORS_IN_PROOF")

        # Binary diff cannot be anchored.
        bin_span = FileDiffLineSpans("b.bin",
                                     "b.bin",
                                     status="binary",
                                     is_binary=True)
        res_bin = checker.check_file_disposition(FileCoverageDisposition(
            "b.bin", "anchored_proof", "state_transition_proof"),
                                                 diff_span=bin_span)
        self.assertEqual(res_bin.violations[0].code, "BINARY_FILE_UNANCHORABLE")

    def test_approved_ring2_and_degraded_and_structural_errors(self) -> None:
        checker = StateAnchorChecker()
        r2_ok = FileCoverageDisposition(
            "cfg.py",
            "approved_ring2_exemption",
            "not_state_mutating",
            stateful_hunks=(StatefulHunkSpan("cfg.py",
                                             0,
                                             ring="ring2",
                                             post_added_lines=(1,)),),
            exemptions=(ApprovedHunkExemption("cfg.py",
                                              0,
                                              reason="docs",
                                              stage2_verified=True),),
        )
        self.assertTrue(checker.check_file_disposition(r2_ok).passed)
        # Fail-closed default stage2_verified=False must reject (#25).
        r2_default_unverified = FileCoverageDisposition(
            "cfg.py",
            "approved_ring2_exemption",
            "not_state_mutating",
            stateful_hunks=(StatefulHunkSpan("cfg.py",
                                             0,
                                             ring="ring2",
                                             post_added_lines=(1,)),),
            exemptions=(ApprovedHunkExemption("cfg.py", 0, reason="docs"),),
        )
        self.assertEqual(
            checker.check_file_disposition(
                r2_default_unverified).violations[0].code,
            "UNVERIFIED_EXEMPTION")

        r2_bad_mode = FileCoverageDisposition("cfg.py",
                                              "approved_ring2_exemption",
                                              "state_transition_proof")
        self.assertEqual(
            checker.check_file_disposition(r2_bad_mode).violations[0].code,
            "INVALID_DISPOSITION_MODE")

        r2_miss = FileCoverageDisposition("cfg.py",
                                          "approved_ring2_exemption",
                                          "not_state_mutating",
                                          stateful_hunks=(
                                              StatefulHunkSpan("cfg.py",
                                                               0,
                                                               ring="ring1"),
                                              StatefulHunkSpan("cfg.py",
                                                               1,
                                                               ring="ring2"),
                                          ))
        codes_miss = [
            v.code for v in checker.check_file_disposition(r2_miss).violations
        ]
        self.assertEqual(codes_miss,
                         ["RING1_EXEMPTION_FORBIDDEN", "UNCOVERED_HUNK"])

        bad_proof_mode = FileCoverageDisposition("x.py", "anchored_proof",
                                                 "not_state_mutating")
        self.assertEqual(
            checker.check_file_disposition(bad_proof_mode).violations[0].code,
            "INVALID_DISPOSITION_MODE")

        deg_ok = FileCoverageDisposition(
            "d.py",
            "degraded_boundary",
            "inconclusive_boundary",
            boundary_reason="Bounded unrolling inconclusive.")
        self.assertTrue(checker.check_file_disposition(deg_ok).passed)
        self.assertEqual(
            StateAnchorChecker(
                allow_degraded_boundary=False).check_file_disposition(
                    deg_ok).violations[0].code, "DEGRADED_BOUNDARY_DISALLOWED")
        deg_noreason = FileCoverageDisposition("d.py", "degraded_boundary",
                                               "inconclusive_boundary")
        self.assertEqual(
            checker.check_file_disposition(deg_noreason).violations[0].code,
            "MISSING_BOUNDARY_REASON")
        deg_badmode = FileCoverageDisposition("d.py", "degraded_boundary",
                                              "state_transition_proof")
        self.assertEqual(
            checker.check_file_disposition(deg_badmode).violations[0].code,
            "INVALID_DISPOSITION_MODE")

        # Duplicate hunk index, mismatched hunk path, exemption issues, missing file.
        h_dup = StatefulHunkSpan("z.py", 0, post_added_lines=(1,))
        h_wrong = StatefulHunkSpan("other.py", 0, post_added_lines=(1,))
        disp_bad = FileCoverageDisposition(
            "z.py",
            "anchored_proof",
            "state_transition_proof",
            stateful_hunks=(h_dup, h_wrong),
            exemptions=(
                ApprovedHunkExemption("other.py", 0, reason="wrong path"),
                ApprovedHunkExemption("z.py", 9, reason="absent hunk"),
                ApprovedHunkExemption("z.py", 0, reason="dup1", ring="ring2"),
                ApprovedHunkExemption("z.py", 0, reason="dup2", ring="ring2"),
            ),
        )
        cov = ReceiptCoverageMap({"z.py": disp_bad})
        res = checker.check_coverage_map(cov, required_files=["missing.py"])
        codes = {v.code for v in res.violations}
        self.assertTrue({
            "MISSING_FILE_DISPOSITION",
            "HUNK_PATH_MISMATCH",
            "DUPLICATE_HUNK_INDEX",
            "EXEMPTION_PATH_MISMATCH",
            "UNKNOWN_EXEMPTION_HUNK",
            "DUPLICATE_EXEMPTION",
        }.issubset(codes), codes)

    def test_provider_errors_caching_and_missing_commit_sha(self) -> None:
        checker = StateAnchorChecker()
        disp = FileCoverageDisposition(
            "a.py",
            "anchored_proof",
            "state_transition_proof",
            stateful_hunks=(StatefulHunkSpan("a.py", 0,
                                             post_added_lines=(1,)),),
            anchors=(
                SymbolAnchor("a.py", "fn", 1, 1),
                SymbolAnchor("a.py", "fn", 1, 1),
            ),
        )
        prov = _FailingCommitFileProvider(post_map={"a.py": "def fn(): pass\n"})
        with self.assertRaises(FormalGateError) as ctx:
            checker.check_file_disposition(disp, commit_provider=prov)
        self.assertEqual(ctx.exception.error_code, "MISSING_COMMIT_SHA")

        ok = checker.check_file_disposition(disp,
                                            commit_provider=prov,
                                            commit_sha="deadbeef")
        self.assertTrue(ok.passed, ok.violations)
        # Cached: two anchors + post_count query only read blob once.
        self.assertEqual(len(prov.calls), 1)

        fail_prov = _FailingCommitFileProvider(fail_on_read=True)
        with self.assertRaises(FormalGateError) as ctx_err:
            checker.check_file_disposition(disp,
                                           commit_provider=fail_prov,
                                           commit_sha="deadbeef")
        self.assertEqual(ctx_err.exception.error_code, "BLOB_TOO_LARGE")
        self.assertEqual(ctx_err.exception.remediation, "Raise max_blob_bytes.")

        # Pre-image `CommitFileProviderError` wraps SHALLOW_HISTORY_BOUNDARY (#24).
        pre_disp = FileCoverageDisposition(
            "dead.py",
            "anchored_proof",
            "state_transition_proof",
            is_file_deletion=True,
            old_path="dead.py",
            stateful_hunks=(StatefulHunkSpan("dead.py",
                                             0,
                                             old_path="dead.py",
                                             pre_removed_lines=(1,),
                                             is_file_deletion=True),),
            anchors=(SymbolAnchor("dead.py", "fn", 1, 1, image_role="pre"),),
        )
        with self.assertRaises(FormalGateError) as pre_err:
            checker.check_file_disposition(pre_disp,
                                           commit_provider=fail_prov,
                                           commit_sha="deadbeef")
        self.assertEqual(pre_err.exception.error_code,
                         "SHALLOW_HISTORY_BOUNDARY")
        self.assertEqual(pre_err.exception.remediation,
                         "Run git fetch --unshallow.")

        # Wrong-path anchor fails fast BEFORE calling commit_provider (#18).
        spy_prov = _FailingCommitFileProvider(post_map={"a.py": "def fn():\n"})
        wrong_disp = FileCoverageDisposition(
            "a.py",
            "anchored_proof",
            "state_transition_proof",
            stateful_hunks=(StatefulHunkSpan("a.py", 0,
                                             post_added_lines=(1,)),),
            anchors=(SymbolAnchor("wrong.py", "fn", 1, 1),),
        )
        wp_res = checker.check_file_disposition(wrong_disp,
                                                commit_provider=spy_prov,
                                                commit_sha="deadbeef")
        self.assertIn("ANCHOR_PATH_MISMATCH",
                      {v.code for v in wp_res.violations})
        self.assertEqual(spy_prov.calls, [])

    def test_end_to_end_real_git_repo_rename_deletion_unicode_and_remap(
            self) -> None:
        uni_path = f"src/{UNICODE_TAG}.py"
        with TempGitRepo() as repo:
            root = repo.path

            def _git(*args: str) -> str:
                proc = subprocess.run(
                    ["git", *args],
                    cwd=root,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    check=True,
                )
                return proc.stdout

            (root / "src").mkdir(parents=True, exist_ok=True)
            (root / "old_sm.py").write_text(
                "def old_step(state):\n    return state + 1\n",
                encoding="utf-8",
            )
            (root / uni_path).write_text(
                f"def {UNICODE_TAG}(x):\n    return x\n",
                encoding="utf-8",
            )
            (root / "remove_me.py").write_text(
                "def retire_state():\n    return 0\n",
                encoding="utf-8",
            )
            _git("add", ".")
            _git("commit", "-m", "initial")

            (root / "old_sm.py").unlink()
            (root / "new_sm.py").write_text(
                "def new_step(state):\n    return state + 1\n",
                encoding="utf-8",
            )
            (root / uni_path).write_text(
                f"def {UNICODE_TAG}(x):\n    return x + 1\n",
                encoding="utf-8",
            )
            (root / "remove_me.py").unlink()
            _git("add", "-A")
            _git("commit", "-m", "rename edit delete")
            sha_c2 = _git("rev-parse", "HEAD").strip()

            # Force Git octal C-quoting on non-ASCII filenames.
            diff_c2 = _git("-c", "core.quotePath=true", "diff", "-M10%", "-U0",
                           f"{sha_c2}~1", sha_c2)
            diffs = parse_unified_diff(diff_c2)
            self.assertIn("new_sm.py", diffs)
            self.assertIn(uni_path, diffs)
            self.assertIn("remove_me.py", diffs)
            self.assertTrue(diffs["remove_me.py"].is_deletion)

            cov = ReceiptCoverageMap({
                "new_sm.py":
                    FileCoverageDisposition(
                        file_path="new_sm.py",
                        old_path="old_sm.py",
                        disposition_kind="anchored_proof",
                        proof_mode="equivalence_proof",
                        anchors=(
                            SymbolAnchor("old_sm.py",
                                         "old_step",
                                         1,
                                         2,
                                         image_role="pre"),
                            SymbolAnchor("new_sm.py",
                                         "new_step",
                                         1,
                                         2,
                                         image_role="post"),
                        ),
                    ),
                uni_path:
                    FileCoverageDisposition(
                        file_path=uni_path,
                        disposition_kind="anchored_proof",
                        proof_mode="state_transition_proof",
                        anchors=(SymbolAnchor(uni_path, UNICODE_TAG, 1, 2),),
                    ),
                "remove_me.py":
                    FileCoverageDisposition(
                        file_path="remove_me.py",
                        old_path="remove_me.py",
                        disposition_kind="anchored_proof",
                        proof_mode="state_transition_proof",
                        is_file_deletion=True,
                        anchors=(SymbolAnchor("remove_me.py",
                                              "retire_state",
                                              1,
                                              2,
                                              image_role="pre"),),
                    ),
            })
            provider = GitBlobCommitFileProvider(root)
            result = StateAnchorChecker().check_coverage_map(
                cov,
                required_files=diffs.keys(),
                diffs_by_file=diffs,
                commit_provider=provider,
                commit_sha=sha_c2,
            )
            self.assertTrue(result.passed, result.violations)
            self.assertEqual(result.aggregate_mode, "state_transition_proof")

            # Commit 3 shifts the Unicode function down by adding 2 comment lines.
            orig_uni = provider.read_post_image(sha_c2, uni_path)
            self.assertIsNotNone(orig_uni)
            (root / uni_path).write_text("# banner 1\n# banner 2\n" +
                                         (orig_uni or ""),
                                         encoding="utf-8")
            _git("add", uni_path)
            _git("commit", "-m", "shift lines via comments")
            sha_c3 = _git("rev-parse", "HEAD").strip()
            cand_uni = provider.read_post_image(sha_c3, uni_path)
            self.assertIsNotNone(cand_uni)
            remapped = remap_anchor_spans_between_blobs(
                orig_uni or "", cand_uni or "",
                [SymbolAnchor(uni_path, UNICODE_TAG, 1, 2)])
            self.assertEqual(remapped[0].status, "mapped_shifted")
            rem_anc = remapped[0].remapped_anchor
            self.assertIsNotNone(rem_anc)
            self.assertEqual((rem_anc.start_line, rem_anc.end_line),
                             (3, 4))  # type: ignore[union-attr]
            # Verify remapped anchor matches symbol in commit 3 blob.
            self.assertEqual(verify_anchor_against_text(rem_anc, cand_uni),
                             ())  # type: ignore[arg-type]

    def test_real_git_binary_patch_and_trailing_text_diff(self) -> None:
        with TempGitRepo() as repo:
            root = repo.path

            def _git(*args: str) -> str:
                return subprocess.run(
                    ["git", *args],
                    cwd=root,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    check=True,
                ).stdout

            (root / "blob.bin").write_bytes(b"\x00\x01\x02\xff\xfe\x00hello")
            (root / "text.py").write_text("x = 1\n", encoding="utf-8")
            _git("add", ".")
            _git("commit", "-m", "init")
            (root / "blob.bin").write_bytes(b"\x00\x01\x02\xaa\xbb\xcc\xdd\xee")
            (root / "text.py").write_text("x = 2\n", encoding="utf-8")
            _git("add", ".")
            _git("commit", "-m", "update binary and text")
            patch = _git("diff", "--binary", "HEAD~1", "HEAD")
            parsed = parse_unified_diff(patch)
            self.assertEqual(sorted(parsed.keys()), ["blob.bin", "text.py"])
            self.assertTrue(parsed["blob.bin"].is_binary)
            self.assertEqual(parsed["text.py"].sorted_post_added_lines, (1,))


if __name__ == "__main__":
    unittest.main()
