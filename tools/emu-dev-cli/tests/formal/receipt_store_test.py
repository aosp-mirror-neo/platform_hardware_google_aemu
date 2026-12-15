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
"""Comprehensive 1:1 unit tests for `lib.formal.receipt_store` and callers."""

from __future__ import annotations

import ast
import errno
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from commands.harness import (
    review_history,
    review_swarm,
    review_swarm_cli,
    review_swarm_status,
    review_targets,
)
from core.architecture_validators import validate_pure_zero_io_module
from core.architecture_policies import (
    DEFAULT_MAX_FILE_LOC,
    extract_module_policy_markers,
)
from lib.commit_file_provider import (
    BlobTooLargeError,
    CommitFileProvider,
    CommitFileProviderError,
    GitBlobCommitFileProvider,
    MergeCommitInChainError,
    PrePostFilePair,
    ShallowHistoryBoundaryError,
)
from lib.dependency_graph import TreeSnapshotView
from lib.dependency_graph_index import DEP_CAP_EXCEEDED
from lib.formal import receipt_b1_b2 as rb12
from lib.formal import receipt_b2_validator as rb2v
from lib.formal import receipt_cache_io as rcio
from lib.formal import receipt_history as rh
from lib.formal import receipt_schema as rschema
from lib.formal import receipt_store as store
from lib.formal import receipt_validator as rval
from lib.formal.anchors import (
    ApprovedHunkExemption,
    FileCoverageDisposition,
    FormalGateError,
    ReceiptCoverageMap,
    StateAnchorChecker,
)
from testlib.formal_fakes import (
    InMemoryCommitFileProvider,
    make_authoring_provenance,
    make_authoring_receipt,
    make_b2_decision,
    make_diff_span,
    make_file_disposition,
    make_formal_proof_receipt,
    make_oid,
    make_origin_baseline,
    make_sha256,
    make_stateful_hunk,
    make_symbol_anchor,
)
from testlib.git_repo import TempGitRepo

REPO_ROOT: Path = Path(__file__).absolute().parents[2]
UNICODE_LABEL: str = "测试_🚀_é"

STORE_MODULES: tuple[str, ...] = (
    "src/lib/formal/receipt_cache_io.py",
    "src/lib/formal/receipt_history.py",
    "src/lib/formal/receipt_b1_b2.py",
    "src/lib/formal/receipt_b2_validator.py",
    "src/lib/formal/receipt_validator.py",
    "src/lib/formal/receipt_store.py",
)

EXPECTED_FORBIDDEN_DOTTED: tuple[str, ...] = (
    "lib.formal.gate_v2_coordinator",
    "lib.formal.state_surface",
    "lib.formal.upload_gate",
)


class _BareTextProvider(CommitFileProvider):
    """Minimal provider without `object_exists` or blob OIDs on pairs."""

    def __init__(self, trees: dict[str, dict[str, str]],
                 parents: dict[str, str | None]) -> None:
        self._trees = trees
        self._parents = parents

    def file_exists(self, commit_sha: str, rel_path: str) -> bool:
        return rel_path in self._trees.get(commit_sha, {})

    def glob_nonempty_files(self, commit_sha: str,
                            pattern: str) -> tuple[str, ...]:
        del commit_sha, pattern
        return ()

    def read_blob_text(self,
                       commit_sha: str,
                       rel_path: str,
                       *,
                       max_bytes: int | None = None,
                       encoding_errors: str = "replace") -> str | None:
        del max_bytes, encoding_errors
        if commit_sha not in self._trees:
            raise CommitFileProviderError("missing commit")
        return self._trees[commit_sha].get(rel_path)

    def read_pre_image(self,
                       commit_sha: str,
                       old_path: str,
                       *,
                       max_bytes: int | None = None,
                       encoding_errors: str = "replace") -> str | None:
        par = self._parents.get(commit_sha)
        if par is None:
            return ""
        return self.read_blob_text(par, old_path)

    def read_post_image(self,
                        commit_sha: str,
                        new_path: str,
                        *,
                        max_bytes: int | None = None,
                        encoding_errors: str = "replace") -> str | None:
        return self.read_blob_text(commit_sha, new_path)

    def read_file_pair(self,
                       commit_sha: str,
                       *,
                       old_path: str | None,
                       new_path: str | None,
                       max_bytes: int | None = None,
                       encoding_errors: str = "replace") -> PrePostFilePair:
        del max_bytes, encoding_errors
        par = self._parents.get(commit_sha)
        pre_text = (self._trees[par].get(old_path)
                    if par is not None and old_path else None)
        post_text = (self._trees[commit_sha].get(new_path)
                     if new_path else None)
        return PrePostFilePair(
            old_path=old_path,
            new_path=new_path,
            pre_text=pre_text,
            post_text=post_text,
            pre_blob_oid=None,
            post_blob_oid=None,
            is_root_commit=(par is None),
        )

    def diff_trees(self,
                   tree_a: str,
                   tree_b: str,
                   *,
                   detect_renames: bool = True,
                   detect_copies: bool = False) -> tuple:
        del tree_a, tree_b, detect_renames, detect_copies
        return ()

    def build_tree_snapshot_view(
        self,
        commit_sha: str,
        *,
        max_blob_bytes: int = 1024,
    ) -> TreeSnapshotView:
        del max_blob_bytes
        if commit_sha not in self._trees:
            raise CommitFileProviderError(f"missing {commit_sha}")
        files = self._trees[commit_sha]
        return TreeSnapshotView(
            paths=frozenset(files.keys()),
            blob_oids={k: make_oid(f"{commit_sha}:{k}") for k in files},
            read_text_fn=lambda p: files.get(p),
        )


class StorePolicyAndMigrationTest(unittest.TestCase):
    """Checks `__FORBIDDEN_DOTTED_IMPORTS__`, LOC caps, and 5-caller sharing."""

    def test_store_modules_markers_and_loc_caps(self) -> None:
        for rel in STORE_MODULES:
            path = REPO_ROOT / rel
            source = path.read_text(encoding="utf-8")
            self.assertLessEqual(
                len(source.splitlines()),
                DEFAULT_MAX_FILE_LOC,
                f"{rel} exceeds {DEFAULT_MAX_FILE_LOC} LOC",
            )
            markers = extract_module_policy_markers(
                ast.parse(source, filename=rel),
                filename=rel,
            )
            self.assertEqual(markers.forbidden_dotted_imports,
                             EXPECTED_FORBIDDEN_DOTTED, rel)
            if rel in (
                    "src/lib/formal/receipt_b1_b2.py",
                    "src/lib/formal/receipt_b2_validator.py",
                    "src/lib/formal/receipt_validator.py",
            ):
                self.assertTrue(markers.pure_zero_io, rel)
                self.assertEqual(
                    validate_pure_zero_io_module(source, rel),
                    [],
                    rel,
                )
            else:
                self.assertFalse(markers.pure_zero_io, rel)
            self.assertNotIn("FakeProcessRunner", source, rel)

        for name in store.__all__:
            self.assertTrue(hasattr(store, name), f"Missing {name!r}")
        for mod in (rcio, rh, rb12, rb2v, rval):
            for name in mod.__all__:
                self.assertTrue(hasattr(mod, name))

    def test_five_harness_callers_share_canonical_sanitize_target_id(
        self,) -> None:
        canonical = rschema.sanitize_target_id
        self.assertIs(store.sanitize_target_id, canonical)
        self.assertIs(review_swarm_cli.sanitize_target_id, canonical)
        self.assertIs(review_swarm.sanitize_target_id, canonical)
        self.assertIs(review_targets.sanitize_target_id, canonical)
        self.assertIs(review_history.sanitize_target_id, canonical)
        self.assertIs(review_swarm_status.sanitize_target_id, canonical)
        self.assertEqual(review_targets.MAX_SAFE_TARGET_ID_LEN, 24)
        for mod in (
            review_swarm_cli,
            review_swarm,
            review_targets,
            review_history,
            review_swarm_status,
        ):
            src_path = Path(mod.__file__)
            tree = ast.parse(src_path.read_text(encoding="utf-8"),
                             filename=str(src_path))
            imported = {
                node.module
                for node in ast.walk(tree)
                if isinstance(node, ast.ImportFrom) and node.module
            }
            self.assertNotIn("lib.formal.receipt_store", imported,
                             str(src_path))
            self.assertIn("lib.formal.receipt_schema", imported, str(src_path))


class CacheIoSecurityTest(unittest.TestCase):
    """Tests symlink-safe atomic reads/writes, FIFO/dir/size rejection."""

    def test_authoring_and_commit_receipt_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            auth = make_authoring_receipt()
            saved = store.save_authoring_receipt(root, auth, fsync=True)
            self.assertEqual(saved.name, auth.cache_filename)
            self.assertEqual(saved.parent.name, store.AUTHORING_RECEIPT_SUBDIR)
            loaded = store.load_authoring_receipt(root, auth.provenance)
            self.assertEqual(loaded, auth)
            missing_prov = make_authoring_provenance("src/absent.py")
            self.assertIsNone(store.load_authoring_receipt(root, missing_prov))

            # Malformed authoring receipt JSON.
            saved.write_text("{not-json", encoding="utf-8")
            with self.assertRaises(FormalGateError) as err:
                store.load_authoring_receipt(root, auth.provenance, strict=True)
            self.assertEqual(err.exception.error_code, "INVALID_RECEIPT_JSON")
            self.assertIsNone(
                store.load_authoring_receipt(root,
                                             auth.provenance,
                                             strict=False))

            # Provenance key mismatch inside an authoring cache file.
            other_auth = make_authoring_receipt("src/other.py")
            saved.write_text(store.encode_authoring_receipt_json(other_auth),
                             encoding="utf-8")
            with self.assertRaises(FormalGateError) as err:
                store.load_authoring_receipt(root, auth.provenance, strict=True)
            self.assertEqual(err.exception.error_code,
                             "PROVENANCE_KEY_MISMATCH")
            self.assertIsNone(
                store.load_authoring_receipt(root,
                                             auth.provenance,
                                             strict=False))

            # Commit receipt save/load with and without revision_id.
            rec = make_formal_proof_receipt(make_oid("c_io"))
            c_path = store.save_commit_receipt(root, rec)
            self.assertEqual(c_path.parent.name,
                             store.sanitize_target_id(rec.commit_sha))
            self.assertEqual(store.load_commit_receipt(root, rec.commit_sha),
                             rec)
            r_path = store.save_commit_receipt(root,
                                               rec,
                                               target_id="43980559",
                                               revision_id="abcdef1234",
                                               fsync=True)
            self.assertIn("43980559_abcdef1234", str(r_path))
            self.assertEqual(
                store.load_commit_receipt(root,
                                          "43980559",
                                          revision_id="abcdef1234"),
                rec,
            )
            self.assertIsNone(store.load_commit_receipt(root, "missing"))

            # Duplicate JSON key & unhashable fields rejected in strict commit/authoring loaders.
            c_path.write_text('{"schema_version": 1, "schema_version": 1}',
                              encoding="utf-8")
            with self.assertRaises(FormalGateError) as err:
                store.load_commit_receipt(root, rec.commit_sha, strict=True)
            self.assertEqual(err.exception.error_code, "INVALID_RECEIPT_JSON")
            self.assertIsNone(
                store.load_commit_receipt(root, rec.commit_sha, strict=False))

            vsm_bad = store.receipt_to_dict(rec)
            vsm_bad["verifier_self_modified_files"] = [{}]
            c_path.write_text(json.dumps(vsm_bad), encoding="utf-8")
            self.assertIsNone(
                store.load_commit_receipt(root, rec.commit_sha, strict=False))
            with self.assertRaises(FormalGateError) as err:
                store.load_commit_receipt(root, rec.commit_sha, strict=True)
            self.assertEqual(err.exception.error_code, "INVALID_RECEIPT_JSON")

            auth_bad = store.authoring_receipt_to_dict(auth)
            auth_bad["disposition"]["anchors"] = [{
                "file_path": "src/state.py",
                "symbol_name": "f",
                "start_line": 1,
                "end_line": 2,
                "image_role": [],
            }]
            saved.write_text(json.dumps(auth_bad), encoding="utf-8")
            self.assertIsNone(
                store.load_authoring_receipt(root,
                                             auth.provenance,
                                             strict=False))
            with self.assertRaises(FormalGateError) as err:
                store.load_authoring_receipt(root, auth.provenance, strict=True)
            self.assertEqual(err.exception.error_code, "INVALID_RECEIPT_JSON")

            # Single-segment write directly inside cache root.
            direct = root / "direct.json"
            store.atomic_write_utf8_no_symlink(root, direct, "{}\n")
            self.assertEqual(
                store.read_bounded_utf8_no_symlink(root, direct),
                "{}\n",
            )

    def test_symlink_escape_size_nonregular_and_utf8_rejections(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cache = base / "cache"
            cache.mkdir()
            outside = base / "secret.json"
            outside.write_text('{"secret": true}\n', encoding="utf-8")

            # Empty segments / traversal segments.
            with self.assertRaises(FormalGateError):
                rcio._check_relative_segments(cache, (), label="t")
            with self.assertRaises(FormalGateError):
                rcio._check_relative_segments(cache, ("..", "x"), label="t")
            with self.assertRaises(FormalGateError):
                rcio._check_relative_segments(cache, ("a/b",), label="t")

            # Outside cache root path fails containment.
            with self.assertRaises(FormalGateError) as err:
                store.read_bounded_utf8_no_symlink(cache, outside)
            self.assertEqual(err.exception.error_code, "RECEIPT_PATH_ESCAPE")

            # Symlinked cache root & symlink file/dir rejected (skip if symlinks unsupported).
            sym_root = base / "sym_cache"
            try:
                sym_root.symlink_to(cache)
                symlinks_ok = True
            except (OSError, NotImplementedError):
                symlinks_ok = False
            if symlinks_ok:
                with self.assertRaises(FormalGateError) as err:
                    store.read_bounded_utf8_no_symlink(sym_root,
                                                       sym_root / "a.json")
                self.assertEqual(err.exception.error_code,
                                 "RECEIPT_SYMLINK_REJECTED")
                with self.assertRaises(FormalGateError) as err:
                    store.ensure_contained_dir(sym_root, ("sub",), label="d")
                self.assertEqual(err.exception.error_code,
                                 "RECEIPT_SYMLINK_REJECTED")

            sym_file = cache / "link.json"
            sym_file_ok = False
            if symlinks_ok:
                try:
                    sym_file.symlink_to(outside)
                    sym_file_ok = True
                except (OSError, NotImplementedError):
                    sym_file_ok = False
            if sym_file_ok:
                with self.assertRaises(FormalGateError) as err:
                    store.read_bounded_utf8_no_symlink(cache, sym_file)
                self.assertEqual(err.exception.error_code,
                                 "RECEIPT_SYMLINK_REJECTED")
                with self.assertRaises(FormalGateError) as err:
                    store.atomic_write_utf8_no_symlink(cache, sym_file, "{}")
                self.assertEqual(err.exception.error_code,
                                 "RECEIPT_SYMLINK_REJECTED")

            # Conflicting regular file where a directory is expected.
            blocker = cache / "receipts"
            blocker.write_text("file", encoding="utf-8")
            with self.assertRaises(FormalGateError) as err:
                store.ensure_contained_dir(cache, ("receipts",), label="d")
            self.assertEqual(err.exception.error_code, "INVALID_RECEIPT_PATH")
            blocker.unlink()

            # Existing directory at target file path rejected on read and write.
            sub_dir = cache / "subdir"
            sub_dir.mkdir()
            with self.assertRaises(FormalGateError) as err:
                store.read_bounded_utf8_no_symlink(cache, sub_dir)
            self.assertEqual(err.exception.error_code,
                             "RECEIPT_NON_REGULAR_FILE")
            with self.assertRaises(FormalGateError) as err:
                store.atomic_write_utf8_no_symlink(cache, sub_dir, "{}")
            self.assertEqual(err.exception.error_code,
                             "RECEIPT_NON_REGULAR_FILE")

            # FIFO rejected on read and write (POSIX).
            if hasattr(os, "mkfifo"):
                fifo = cache / "pipe.json"
                os.mkfifo(fifo)
                with self.assertRaises(FormalGateError) as err:
                    store.read_bounded_utf8_no_symlink(cache, fifo)
                self.assertEqual(err.exception.error_code,
                                 "RECEIPT_NON_REGULAR_FILE")
                with self.assertRaises(FormalGateError) as err:
                    store.atomic_write_utf8_no_symlink(cache, fifo, "{}")
                self.assertEqual(err.exception.error_code,
                                 "RECEIPT_NON_REGULAR_FILE")

            # Size cap violation & invalid UTF-8.
            big = cache / "big.json"
            big.write_bytes(b"x" * 20)
            with self.assertRaises(FormalGateError) as err:
                store.read_bounded_utf8_no_symlink(cache, big, max_bytes=10)
            self.assertEqual(err.exception.error_code, "RECEIPT_TOO_LARGE")
            with self.assertRaises(ValueError):
                store.read_bounded_utf8_no_symlink(cache, big, max_bytes=0)
            with self.assertRaises(ValueError):
                store.read_bounded_utf8_no_symlink(
                    cache, big, max_bytes=True)  # type: ignore[arg-type]

            bad_utf8 = cache / "bad_utf8.json"
            bad_utf8.write_bytes(b"\xff\xfe\xfd")
            with self.assertRaises(FormalGateError) as err:
                store.read_bounded_utf8_no_symlink(cache, bad_utf8)
            self.assertEqual(err.exception.error_code, "INVALID_RECEIPT_JSON")

            # Kernel OSError branches (ELOOP, ENXIO, generic EACCES) & write cleanup.
            target = cache / "plain.json"
            with mock.patch("lib.formal.receipt_cache_io.os.open",
                            side_effect=OSError(errno.ELOOP, "loop")):
                with self.assertRaises(FormalGateError) as err:
                    store.read_bounded_utf8_no_symlink(cache, target)
                self.assertEqual(err.exception.error_code,
                                 "RECEIPT_SYMLINK_REJECTED")
            with mock.patch("lib.formal.receipt_cache_io.os.open",
                            side_effect=OSError(errno.ENXIO, "enxio")):
                with self.assertRaises(FormalGateError) as err:
                    store.read_bounded_utf8_no_symlink(cache, target)
                self.assertEqual(err.exception.error_code,
                                 "RECEIPT_NON_REGULAR_FILE")
            with mock.patch("lib.formal.receipt_cache_io.os.open",
                            side_effect=OSError(errno.EACCES, "denied")):
                with self.assertRaises(FormalGateError) as err:
                    store.read_bounded_utf8_no_symlink(cache, target)
                self.assertEqual(err.exception.error_code, "RECEIPT_READ_ERROR")
                # Windows raises EACCES when opening an existing directory.
                with self.assertRaises(FormalGateError) as err:
                    store.read_bounded_utf8_no_symlink(cache, sub_dir)
                self.assertEqual(err.exception.error_code,
                                 "RECEIPT_NON_REGULAR_FILE")
                if sym_file_ok:
                    with self.assertRaises(FormalGateError) as err:
                        store.read_bounded_utf8_no_symlink(cache, sym_file)
                    self.assertEqual(err.exception.error_code,
                                     "RECEIPT_SYMLINK_REJECTED")

            # Temp file cleanup if os.replace raises.
            with mock.patch("lib.formal.receipt_cache_io.os.replace",
                            side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    store.atomic_write_utf8_no_symlink(cache, target, "{}\n")
            leftovers = [p for p in cache.iterdir() if p.name.endswith(".tmp")]
            self.assertEqual(leftovers, [])

            # Nested multi-level directory creation in single linear pass.
            nested = store.ensure_contained_dir(cache, ("a", "b", "c"),
                                                label="d")
            self.assertTrue(nested.is_dir())
            self.assertEqual(store.ensure_contained_dir(cache, (), label="d"),
                             cache)

            # Simulated TOCTOU symlink race between validation and lstat.
            if symlinks_ok:
                race_target = cache / "race_lstat.json"
                real_validate = rcio._validate_target_path

                def _validate_then_symlink(
                    root_arg: Path,
                    target_arg: Path,
                    *,
                    label: str,
                    create_parent_dirs: bool = False,
                ) -> tuple[str, ...]:
                    parts = real_validate(
                        root_arg,
                        target_arg,
                        label=label,
                        create_parent_dirs=create_parent_dirs,
                    )
                    if (target_arg == race_target and
                            not race_target.is_symlink()):
                        try:
                            race_target.symlink_to(outside)
                        except (OSError, NotImplementedError) as exc:
                            raise unittest.SkipTest(
                                f"symlinks unavailable: {exc}") from exc
                    return parts

                with mock.patch(
                        "lib.formal.receipt_cache_io._validate_target_path",
                        side_effect=_validate_then_symlink):
                    with self.assertRaises(FormalGateError) as err:
                        store.atomic_write_utf8_no_symlink(
                            cache, race_target, "{}\n")
                    self.assertEqual(err.exception.error_code,
                                     "RECEIPT_SYMLINK_REJECTED")
                race_target.unlink()

                # Simulated TOCTOU symlink swap right before os.replace.
                swap_target = cache / "race_swap.json"
                real_fdopen = os.fdopen

                def _fdopen_swap(fd: int, mode: str) -> object:
                    if not swap_target.is_symlink():
                        try:
                            swap_target.symlink_to(outside)
                        except (OSError, NotImplementedError) as exc:
                            raise unittest.SkipTest(
                                f"symlinks unavailable: {exc}") from exc
                    return real_fdopen(fd, mode)

                with mock.patch("lib.formal.receipt_cache_io.os.fdopen",
                                side_effect=_fdopen_swap):
                    with self.assertRaises(FormalGateError) as err:
                        store.atomic_write_utf8_no_symlink(
                            cache, swap_target, "{}\n")
                    self.assertEqual(err.exception.error_code,
                                     "RECEIPT_SYMLINK_REJECTED")
                swap_target.unlink()

            # Error inside os.fdopen closes raw fd and removes sibling temp.
            err_target = cache / "fdopen_err.json"
            with mock.patch("lib.formal.receipt_cache_io.os.fdopen",
                            side_effect=OSError("fdopen failed")):
                with self.assertRaises(OSError):
                    store.atomic_write_utf8_no_symlink(cache, err_target,
                                                       "{}\n")
            leftovers = [p for p in cache.iterdir() if p.name.endswith(".tmp")]
            self.assertEqual(leftovers, [])

            # Defensive resolve-escape branch inside _check_relative_segments.
            escape_child = cache / "escape.json"
            orig_resolve = Path.resolve

            def _resolve_outside(self_path: Path, strict: bool = False) -> Path:
                if self_path == escape_child:
                    return outside
                return orig_resolve(self_path, strict=strict)

            with mock.patch.object(Path, "resolve", _resolve_outside):
                with self.assertRaises(FormalGateError) as err:
                    rcio._check_relative_segments(cache, ("escape.json",),
                                                  label="t")
                self.assertEqual(err.exception.error_code,
                                 "RECEIPT_PATH_ESCAPE")


class ReceiptHistoryTest(unittest.TestCase):
    """Tests `last_verified_formal_receipt` history persistence helpers."""

    def test_preserves_existing_iterations_and_immutable_origin_hops(
        self,) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            key = f"I0123456789abcdef_{UNICODE_LABEL}"
            hist_dir = cache / "history"
            hist_dir.mkdir()
            hist_path = hist_dir / f"{key}.json"
            existing_doc = {
                "change_key": key,
                "iterations": [{
                    "round_number": 1,
                    "target_id": "ps1"
                }],
                "extra_tag": "keep-me",
            }
            hist_path.write_text(json.dumps(existing_doc), encoding="utf-8")

            self.assertIsNone(
                store.load_last_verified_formal_receipt(key, cache))
            self.assertFalse(
                store.clear_last_verified_formal_receipt(key, cache))

            ps1 = make_formal_proof_receipt(
                make_oid("ps1"),
                parent_sha=make_oid("base"),
                formal_scratch_dir="/scratch/ps1",
                recorded_at="2026-11-20T01:00:00Z",
            )
            rec = store.record_direct_verified_receipt(
                key,
                cache,
                ps1,
                stateful_deps=("src/hdr.h",),
            )
            self.assertEqual(rec.carry_hop_count, 0)
            self.assertEqual(rec.origin_baseline.origin_commit_sha,
                             ps1.commit_sha)
            self.assertEqual(rec.latest_carried_commit_sha, ps1.commit_sha)

            # Verify existing iteration list & extra key were preserved intact.
            raw_doc = json.loads(hist_path.read_text(encoding="utf-8"))
            self.assertEqual(raw_doc["iterations"], existing_doc["iterations"])
            self.assertEqual(raw_doc["extra_tag"], "keep-me")

            # Advance PS1 -> PS2 -> PS3 keeping origin_baseline immutable.
            ps2_sha = make_oid("ps2")
            ps3_sha = make_oid("ps3")
            hop1 = store.advance_carried_forward_receipt(
                key,
                cache,
                ps2_sha,
                expected_origin_commit_sha=ps1.commit_sha,
                recorded_at="2026-11-20T02:00:00Z",
            )
            self.assertEqual(hop1.carry_hop_count, 1)
            self.assertEqual(hop1.origin_baseline, rec.origin_baseline)
            self.assertEqual(hop1.origin_receipt_sha256,
                             rec.origin_receipt_sha256)
            self.assertEqual(hop1.latest_carried_commit_sha, ps2_sha)

            hop2 = store.advance_carried_forward_receipt(key, cache, ps3_sha)
            self.assertEqual(hop2.carry_hop_count, 2)
            self.assertEqual(hop2.origin_baseline, rec.origin_baseline)
            self.assertEqual(hop2.latest_carried_commit_sha, ps3_sha)

            loaded = store.load_last_verified_formal_receipt(key,
                                                             cache,
                                                             strict=True)
            self.assertEqual(loaded, hop2)

            # Clear removes only last_verified_formal_receipt.
            self.assertTrue(store.clear_last_verified_formal_receipt(
                key, cache))
            self.assertIsNone(
                store.load_last_verified_formal_receipt(key, cache))
            after_clear = json.loads(hist_path.read_text(encoding="utf-8"))
            self.assertEqual(after_clear["iterations"],
                             existing_doc["iterations"])

    def test_history_error_and_fallback_branches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            key = "Ideadbeef"
            # Missing baseline raises on advance.
            with self.assertRaises(FormalGateError) as err:
                store.advance_carried_forward_receipt(key, cache,
                                                      make_oid("ps2"))
            self.assertEqual(err.exception.error_code, "MISSING_ORIGIN_HISTORY")

            # Advisory receipt and carried-forward receipt rejected as origin.
            adv = make_formal_proof_receipt(make_oid("adv"),
                                            verified_mode="advisory_unverified",
                                            would_block_under_enforce=True)
            with self.assertRaises(FormalGateError) as err:
                store.record_direct_verified_receipt(key, cache, adv)
            self.assertEqual(err.exception.error_code,
                             "ADVISORY_UNVERIFIED_REJECTED")

            p1 = make_oid("p1")
            b2_rec = make_formal_proof_receipt(
                make_oid("ps2"),
                parent_sha=p1,
                verified_mode="stateless_fast_skip",
                b2_carry_forward=store.CarriedForwardReceiptProvenance(
                    make_origin_baseline(origin_commit_sha=make_oid("ps1"),
                                         origin_parent_sha=p1),
                    make_sha256("orig"),
                    make_b2_decision(origin_parent_sha=p1,
                                     candidate_parent_sha=p1),
                ),
            )
            with self.assertRaises(FormalGateError) as err:
                store.record_direct_verified_receipt(key, cache, b2_rec)
            self.assertEqual(err.exception.error_code,
                             "CARRIED_RECEIPT_NOT_ORIGIN")

            # Blocking or unaudited direct receipts rejected as origin baseline.
            blk_rec = make_formal_proof_receipt(
                make_oid("blk1"),
                parent_sha=p1,
                verified_mode="equivalence_proof",
                would_block_under_enforce=True,
                blocking_finding_count=1,
            )
            with self.assertRaises(FormalGateError) as err:
                store.record_direct_verified_receipt(key, cache, blk_rec)
            self.assertEqual(err.exception.error_code,
                             "BLOCKING_RECEIPT_REJECTED")
            cnt_rec = make_formal_proof_receipt(
                make_oid("cnt1"),
                parent_sha=p1,
                verified_mode="equivalence_proof",
                would_block_under_enforce=False,
                blocking_finding_count=2,
            )
            with self.assertRaises(FormalGateError) as err:
                store.record_direct_verified_receipt(key, cache, cnt_rec)
            self.assertEqual(err.exception.error_code,
                             "BLOCKING_RECEIPT_REJECTED")
            unaudited_rec = make_formal_proof_receipt(
                make_oid("unaud1"),
                parent_sha=p1,
                coverage_map=ReceiptCoverageMap(
                    dispositions={
                        "src/state.py":
                            make_file_disposition("src/state.py",
                                                  is_constant_state_reset=True),
                    }),
            )
            with self.assertRaises(FormalGateError) as err:
                store.record_direct_verified_receipt(key, cache, unaudited_rec)
            self.assertEqual(err.exception.error_code,
                             "UNAUDITED_STAGE2_SCOPE_REQUIRED")

            with self.assertRaises(ValueError):
                store.save_last_verified_formal_receipt(
                    key, cache, "not-rec")  # type: ignore[arg-type]

            # Brand-new dedicated receipt history file is isolated from `history/<slug>.json`.
            fresh_key = "Ifresh0123456789"
            fresh_rec = make_formal_proof_receipt(make_oid("fresh_c"))
            store.record_direct_verified_receipt(fresh_key, cache, fresh_rec)
            fresh_path = store.resolve_history_path(cache, fresh_key)
            self.assertTrue(fresh_path.name.endswith(".formal_receipt.json"))
            fresh_doc = json.loads(fresh_path.read_text(encoding="utf-8"))
            self.assertEqual(fresh_doc["change_key"], fresh_key)
            self.assertIn("last_verified_formal_receipt", fresh_doc)

            # A >2 MiB review_history diff file next door does NOT block receipt history.
            big_key = "Ibigdiff0123456789"
            big_review_path = cache / "history" / f"{big_key}.json"
            big_payload = '{"iterations": ["' + ("x" * (2_500_000)) + '"]}'
            big_review_path.write_text(big_payload, encoding="utf-8")
            big_rec = make_formal_proof_receipt(make_oid("big_c"))
            store.record_direct_verified_receipt(big_key, cache, big_rec)
            self.assertIsNotNone(
                store.load_last_verified_formal_receipt(big_key, cache))
            store.advance_carried_forward_receipt(big_key, cache,
                                                  make_oid("big_c2"))
            self.assertTrue(
                store.clear_last_verified_formal_receipt(big_key, cache))
            self.assertEqual(big_review_path.stat().st_size, len(big_payload))

            # Non-UTF-8 bytes return None under strict=False and raise under strict=True.
            bad_utf8_path = store.resolve_history_path(cache, key)
            bad_utf8_path.parent.mkdir(parents=True, exist_ok=True)
            bad_utf8_path.write_bytes(b"\xff\xfe{bad")
            self.assertIsNone(
                store.load_last_verified_formal_receipt(key,
                                                        cache,
                                                        strict=False))
            with self.assertRaises(FormalGateError) as err:
                store.load_last_verified_formal_receipt(key, cache, strict=True)
            self.assertEqual(err.exception.error_code, "INVALID_HISTORY_JSON")

            # Corrupt JSON history handling (strict vs non-strict).
            hist_path = store.resolve_history_path(cache, key)
            hist_path.parent.mkdir(parents=True, exist_ok=True)
            hist_path.write_text("{corrupt", encoding="utf-8")
            self.assertIsNone(
                store.load_last_verified_formal_receipt(key,
                                                        cache,
                                                        strict=False))
            with self.assertRaises(FormalGateError) as err:
                store.load_last_verified_formal_receipt(key, cache, strict=True)
            self.assertEqual(err.exception.error_code, "INVALID_HISTORY_JSON")
            # Saving over malformed JSON fails closed without clobbering bytes.
            corrupt_rec = store.LastVerifiedFormalReceiptRecord(
                receipt_mode="stateless_fast_skip",
                origin_baseline=make_origin_baseline(),
                origin_receipt_sha256=make_sha256("orig"),
                latest_carried_commit_sha=make_origin_baseline().
                origin_commit_sha,
            )
            with self.assertRaises(FormalGateError) as err:
                store.save_last_verified_formal_receipt(key, cache, corrupt_rec)
            self.assertEqual(err.exception.error_code, "INVALID_HISTORY_JSON")
            self.assertEqual(hist_path.read_text(encoding="utf-8"), "{corrupt")

            # Null/corrupt last_verified_formal_receipt key.
            hist_path.write_text(
                json.dumps({
                    "change_key": key,
                    "iterations": "bad",
                    "last_verified_formal_receipt": None,
                }),
                encoding="utf-8",
            )
            self.assertIsNone(
                store.load_last_verified_formal_receipt(key, cache,
                                                        strict=True))
            hist_path.write_text(
                json.dumps({
                    "change_key": key,
                    "iterations": "bad",
                    "last_verified_formal_receipt": {
                        "bad": 1
                    },
                }),
                encoding="utf-8",
            )
            self.assertIsNone(
                store.load_last_verified_formal_receipt(key,
                                                        cache,
                                                        strict=False))
            with self.assertRaises(FormalGateError) as err:
                store.load_last_verified_formal_receipt(key, cache, strict=True)
            self.assertEqual(err.exception.error_code,
                             "INVALID_HISTORY_RECEIPT")
            hist_path.write_text(
                json.dumps({
                    "change_key": key,
                    "iterations": [],
                    "last_verified_formal_receipt": {
                        "receipt_mode": "state_transition_proof",
                        "origin_baseline": {
                            "origin_commit_sha": make_oid("ps1"),
                            "origin_stateful_files": [{}],
                            "origin_stateful_deps": [],
                        },
                        "origin_receipt_sha256": make_sha256("orig"),
                        "latest_carried_commit_sha": make_oid("ps1"),
                    },
                }),
                encoding="utf-8",
            )
            self.assertIsNone(
                store.load_last_verified_formal_receipt(key,
                                                        cache,
                                                        strict=False))
            with self.assertRaises(FormalGateError) as err:
                store.load_last_verified_formal_receipt(key, cache, strict=True)
            self.assertEqual(err.exception.error_code,
                             "INVALID_HISTORY_RECEIPT")

            # Direct record write succeeds cleanly over the existing valid JSON file.
            direct = make_formal_proof_receipt(make_oid("ps1"))
            store.record_direct_verified_receipt(key, cache, direct)
            fixed = json.loads(hist_path.read_text(encoding="utf-8"))
            self.assertEqual(fixed["change_key"], key)
            self.assertIn("last_verified_formal_receipt", fixed)

            # Mismatched expected_origin_commit_sha rejected.
            with self.assertRaises(FormalGateError) as err:
                store.advance_carried_forward_receipt(
                    key,
                    cache,
                    make_oid("ps2"),
                    expected_origin_commit_sha=make_oid("wrong_origin"),
                )
            self.assertEqual(err.exception.error_code,
                             "ORIGIN_BASELINE_MISMATCH")


class B1ProvenanceAndB2RemapTest(unittest.TestCase):
    """Tests `compute_authoring_file_provenance`, `compose_b1`, `B2` remap."""

    def test_authoring_provenance_and_compose_b1_with_temp_git_repo(
        self,) -> None:
        with TempGitRepo() as repo:
            base = repo.commit_file(
                "src/state.py",
                "def transition(x):\n    return x\n",
                message="base",
            )
            repo.write_file("src/helper.py", "FLAG = 1\n")
            repo.git.add(["src/helper.py"], cwd=repo.path, check=True)
            c1 = repo.commit_file(
                "src/state.py",
                "from helper import FLAG\n"
                "def transition(x):\n    return x + FLAG\n",
                message="edit",
            )
            provider = GitBlobCommitFileProvider(repo.path)
            prov = store.compute_authoring_file_provenance(provider,
                                                           c1,
                                                           "src/state.py",
                                                           engine="tlc")
            self.assertEqual(prov.pre_blob_sha,
                             provider.get_blob_oid(base, "src/state.py"))
            self.assertEqual(prov.post_blob_sha_or_deleted,
                             provider.get_blob_oid(c1, "src/state.py"))
            self.assertEqual(len(prov.dependency_tree_digest), 64)
            self.assertIsNone(prov.old_path)

            # Deleted file emits `"DELETED"` sentinel.
            repo.git.run_git(["rm", "src/state.py"], cwd=repo.path, check=True)
            repo.git.commit("delete state", cwd=repo.path, check=True)
            c_del = repo.head_sha()
            del_prov = store.compute_authoring_file_provenance(provider,
                                                               c_del,
                                                               "src/state.py",
                                                               engine="lean")
            self.assertTrue(del_prov.is_deleted)
            self.assertEqual(del_prov.post_blob_sha_or_deleted, "DELETED")

            # Absent path fails closed with FILE_ABSENT_IN_COMMIT.
            with self.assertRaises(FormalGateError) as err:
                store.compute_authoring_file_provenance(provider,
                                                        c1,
                                                        "src/missing.py",
                                                        engine="smt")
            self.assertEqual(err.exception.error_code, "FILE_ABSENT_IN_COMMIT")

            # Unknown commit raises PROVENANCE_RESOLUTION_FAILED.
            with self.assertRaises(FormalGateError) as err:
                store.compute_authoring_file_provenance(provider,
                                                        make_oid("unknown"),
                                                        "src/state.py",
                                                        engine="tlc")
            self.assertEqual(err.exception.error_code,
                             "PROVENANCE_RESOLUTION_FAILED")

    def test_bare_text_provider_computes_blob_oids_and_compose_b1(self) -> None:
        base_sha = make_oid("b64", object_format="sha256")
        head_sha = make_oid("h64", object_format="sha256")
        bare = _BareTextProvider(
            trees={
                base_sha: {
                    "src/state.py": "def transition():\n    return 0\n"
                },
                head_sha: {
                    "src/state.py": "def transition():\n    return 1\n"
                },
            },
            parents={
                base_sha: None,
                head_sha: base_sha
            },
        )
        prov = store.compute_authoring_file_provenance(bare,
                                                       head_sha,
                                                       "src/state.py",
                                                       engine="smt")
        self.assertEqual(len(prov.pre_blob_sha or ""), 64)
        self.assertEqual(len(prov.post_blob_sha_or_deleted), 64)
        self.assertTrue(rb2v.is_commit_reachable(bare, head_sha))
        self.assertFalse(
            rb2v.is_commit_reachable(
                bare, make_oid("missing64", object_format="sha256")))

        r_clean = make_authoring_receipt("src/a.py")
        r_reset = make_authoring_receipt("src/b.py",
                                         is_constant_state_reset=True)
        r_audited = make_authoring_receipt(
            "src/c.py",
            has_domain_restriction=True,
            stage2_scope_audit_verified=True,
            stage2_scope_audit_reason="verified invariant",
        )
        cov, provs, need_audit = store.compose_b1_coverage_map(
            (r_clean, r_reset, r_audited))
        self.assertEqual(cov.files, ("src/a.py", "src/b.py", "src/c.py"))
        self.assertEqual(set(provs.keys()),
                         {"src/a.py", "src/b.py", "src/c.py"})
        self.assertEqual(need_audit, ("src/b.py",))
        with self.assertRaises(FormalGateError) as err:
            store.compose_b1_coverage_map((r_clean, r_clean))
        self.assertEqual(err.exception.error_code,
                         "DUPLICATE_AUTHORING_RECEIPT")
        with self.assertRaises(ValueError):
            store.compose_b1_coverage_map(("bad",))  # type: ignore[arg-type]

    def test_remap_for_b2_same_parent_and_rebase_and_multi_hop(self) -> None:
        prov = InMemoryCommitFileProvider()
        p1 = make_oid("p1")
        ps1 = make_oid("ps1")
        ps2 = make_oid("ps2")
        p2 = make_oid("p2")
        ps3 = make_oid("ps3")
        prov.add_commit(
            p1,
            {
                "src/state.py": "def transition(x):\n    return x\n",
                "src/exempt.py": "def noop():\n    pass\n",
            },
        )
        prov.add_commit(
            ps1,
            {
                "src/state.py": "def transition(x):\n    return x + 1\n",
                "src/exempt.py": "def noop():\n    return None\n",
            },
            parents=(p1,),
        )
        # Same-parent amend shifts post-image lines down by 2 comment lines.
        prov.add_commit(
            ps2,
            {
                "src/state.py": "# comment 1\n# comment 2\n"
                                "def transition(x):\n    return x + 1\n",
                "src/exempt.py": "def noop():\n    return None\n",
            },
            parents=(p1,),
        )
        # Upstream rebase shifts BOTH pre-image and post-image lines.
        prov.add_commit(
            p2,
            {
                "src/state.py":
                    "# upstream note\ndef transition(x):\n    return x\n",
                "src/exempt.py":
                    "def noop():\n    pass\n",
            },
        )
        prov.add_commit(
            ps3,
            {
                "src/state.py": "# upstream note\n# comment 1\n# comment 2\n"
                                "def transition(x):\n    return x + 1\n",
                "src/exempt.py": "def noop():\n    return None\n",
            },
            parents=(p2,),
        )
        origin_cov = ReceiptCoverageMap(
            dispositions={
                "src/state.py":
                    FileCoverageDisposition(
                        file_path="src/state.py",
                        disposition_kind="anchored_proof",
                        proof_mode="equivalence_proof",
                        stateful_hunks=(make_stateful_hunk(
                            "src/state.py",
                            pre_removed_lines=(2,),
                            post_added_lines=(2,),
                        ),),
                        anchors=(
                            make_symbol_anchor("src/state.py",
                                               "transition",
                                               1,
                                               2,
                                               image_role="pre"),
                            make_symbol_anchor("src/state.py",
                                               "transition",
                                               1,
                                               2,
                                               image_role="post"),
                        ),
                    ),
                "src/exempt.py":
                    FileCoverageDisposition(
                        file_path="src/exempt.py",
                        disposition_kind="approved_ring2_exemption",
                        proof_mode="not_state_mutating",
                        stateful_hunks=(
                            make_stateful_hunk("src/exempt.py", ring="ring2"),),
                        anchors=(),
                        exemptions=(ApprovedHunkExemption(
                            file_path="src/exempt.py",
                            hunk_index=0,
                            reason="verified no-op return formatting",
                            stage2_verified=True,
                            ring="ring2",
                        ),),
                    ),
            })
        ps1_receipt = make_formal_proof_receipt(
            ps1,
            parent_sha=p1,
            verified_mode="equivalence_proof",
            coverage_map=origin_cov,
        )

        # Same-parent amend: PS1 -> PS2.
        ps2_hunks = {
            "src/state.py": (make_stateful_hunk(
                "src/state.py",
                pre_removed_lines=(2,),
                post_added_lines=(4,),
                new_start=3,
                new_count=2,
            ),),
        }
        # Same-parent amend with explicit aligned token bijection line pairs.
        remapped2_tok, out2_tok = store.remap_receipt_coverage_map_for_b2(
            ps1_receipt,
            commit_provider=prov,
            origin_commit_sha=ps1,
            candidate_commit_sha=ps2,
            origin_parent_sha=p1,
            candidate_parent_sha=p1,
            candidate_hunks_by_file=ps2_hunks,
            aligned_post_pairs_by_file={"src/state.py": ((1, 3), (2, 4))},
            aligned_pre_pairs_by_file={"src/state.py": ((1, 1), (2, 2))},
        )
        self.assertIsNotNone(remapped2_tok)
        self.assertEqual(out2_tok["src/state.py"][0].status,
                         "mapped_exact_tokens")
        remapped2, _ = store.remap_receipt_coverage_map_for_b2(
            ps1_receipt,
            commit_provider=prov,
            origin_commit_sha=ps1,
            candidate_commit_sha=ps2,
            origin_parent_sha=p1,
            candidate_parent_sha=p1,
            candidate_hunks_by_file=ps2_hunks,
        )
        self.assertIsNotNone(remapped2)
        assert remapped2 is not None
        st2 = remapped2.get("src/state.py")
        assert st2 is not None
        self.assertEqual(st2.post_anchors[0].start_line, 3)
        self.assertEqual(st2.post_anchors[0].end_line, 4)
        self.assertEqual(st2.pre_anchors[0].start_line, 1)

        ps2_receipt = store.build_carried_forward_receipt(
            ps1_receipt,
            candidate_commit_sha=ps2,
            candidate_parent_sha=p1,
            remapped_coverage_map=remapped2,
            origin_stateful_deps=(),
        )
        assert ps2_receipt.b2_carry_forward is not None
        self.assertEqual(ps2_receipt.origin_commit_sha, ps1)
        self.assertEqual(ps2_receipt.b2_carry_forward.carry_decision.hop_count,
                         1)

        # Rebase hop: PS2 -> PS3 keeps PS1 immutable origin!
        ps3_hunks = {
            "src/state.py": (make_stateful_hunk(
                "src/state.py",
                pre_removed_lines=(3,),
                post_added_lines=(5,),
                old_start=2,
                old_count=2,
                new_start=4,
                new_count=2,
            ),),
        }
        # Multi-hop B2 remap must target origin_receipt.commit_sha (PS2), not PS1.
        with self.assertRaises(ValueError):
            store.remap_receipt_coverage_map_for_b2(
                ps2_receipt,
                commit_provider=prov,
                origin_commit_sha=ps2_receipt.origin_commit_sha,
                candidate_commit_sha=ps3,
                origin_parent_sha=p1,
                candidate_parent_sha=p2,
                candidate_hunks_by_file=ps3_hunks,
            )
        with self.assertRaises(ValueError):
            store.remap_receipt_coverage_map_for_b2(
                ps2_receipt,
                commit_provider=prov,
                origin_commit_sha=ps2,
                candidate_commit_sha=ps3,
                origin_parent_sha=p2,
                candidate_parent_sha=p2,
                candidate_hunks_by_file=ps3_hunks,
            )

        remapped3, _ = store.remap_receipt_coverage_map_for_b2(
            ps2_receipt,
            commit_provider=prov,
            origin_commit_sha=ps2,
            candidate_commit_sha=ps3,
            origin_parent_sha=p1,
            candidate_parent_sha=p2,
            candidate_hunks_by_file=ps3_hunks,
        )
        self.assertIsNotNone(remapped3)
        assert remapped3 is not None
        st3 = remapped3.get("src/state.py")
        assert st3 is not None
        self.assertEqual(st3.pre_anchors[0].start_line, 2)
        self.assertEqual(st3.post_anchors[0].start_line, 4)

        ps3_receipt = store.build_carried_forward_receipt(
            ps2_receipt,
            candidate_commit_sha=ps3,
            candidate_parent_sha=p2,
            remapped_coverage_map=remapped3,
        )
        assert ps3_receipt.b2_carry_forward is not None
        self.assertEqual(ps3_receipt.origin_commit_sha, ps1)
        self.assertEqual(
            ps3_receipt.b2_carry_forward.origin_baseline.origin_parent_sha, p1)
        self.assertEqual(ps3_receipt.b2_carry_forward.origin_receipt_sha256,
                         store.compute_receipt_sha256(ps1_receipt))
        self.assertEqual(ps3_receipt.b2_carry_forward.carry_decision.hop_count,
                         2)
        self.assertTrue(ps3_receipt.b2_carry_forward.carry_decision.is_rebase)

        # Validate PS3 directly against PS3 blobs & immutable origin PS1 receipt!
        val = store.ReceiptSoundnessValidator()
        ps3_res = val.validate_receipt(
            ps3_receipt,
            expected_commit_sha=ps3,
            expected_parent_sha=p2,
            required_stateful_files=("src/state.py", "src/exempt.py"),
            commit_provider=prov,
            origin_receipt=ps1_receipt,
            origin_diffs_by_file={
                "src/state.py":
                    make_diff_span("src/state.py",
                                   pre_removed_lines=(2,),
                                   post_added_lines=(2,)),
            },
        )
        self.assertTrue(ps3_res.valid, ps3_res.issues)
        self.assertTrue(ps3_res.enforce_allowed)

        # Failure path: deleted candidate file fails remap closed.
        ps_del = make_oid("ps_del")
        prov.add_commit(ps_del, {"src/exempt.py": "def noop(): pass\n"},
                        parents=(p1,))
        bad_map, bad_out = store.remap_receipt_coverage_map_for_b2(
            ps1_receipt,
            commit_provider=prov,
            origin_commit_sha=ps1,
            candidate_commit_sha=ps_del,
            origin_parent_sha=p1,
            candidate_parent_sha=p1,
        )
        self.assertIsNone(bad_map)
        self.assertEqual(bad_out["src/state.py"][0].status, "deleted")

        # Read failure raises B2_REMAP_READ_ERROR.
        prov.mark_read_error(ps2, "src/state.py")
        with self.assertRaises(FormalGateError) as err:
            store.remap_receipt_coverage_map_for_b2(
                ps1_receipt,
                commit_provider=prov,
                origin_commit_sha=ps1,
                candidate_commit_sha=ps2,
                origin_parent_sha=p1,
                candidate_parent_sha=p1,
            )
        self.assertEqual(err.exception.error_code, "B2_REMAP_READ_ERROR")

        # build_carried_forward_receipt rejects advisory origin & mismatched parents.
        adv = make_formal_proof_receipt(ps1,
                                        parent_sha=p1,
                                        verified_mode="advisory_unverified",
                                        would_block_under_enforce=True)
        with self.assertRaises(FormalGateError):
            store.build_carried_forward_receipt(
                adv,
                candidate_commit_sha=ps2,
                candidate_parent_sha=p1,
                remapped_coverage_map=ReceiptCoverageMap(),
            )
        with self.assertRaises(ValueError):
            store.build_carried_forward_receipt(
                ps1_receipt,
                candidate_commit_sha=ps2,
                candidate_parent_sha=p1,
                remapped_coverage_map=remapped2,
                carry_decision=make_b2_decision(origin_parent_sha=p2,
                                                candidate_parent_sha=p1),
            )
        with self.assertRaises(ValueError):
            store.build_carried_forward_receipt(
                ps1_receipt,
                candidate_commit_sha=ps2,
                candidate_parent_sha=p1,
                remapped_coverage_map=remapped2,
                carry_decision=make_b2_decision(origin_parent_sha=p1,
                                                candidate_parent_sha=p2),
            )
        denied_rec = store.build_carried_forward_receipt(
            ps1_receipt,
            candidate_commit_sha=ps2,
            candidate_parent_sha=p1,
            remapped_coverage_map=remapped2,
            carry_decision=make_b2_decision(
                allowed=False,
                invalidation_reason="executable edit",
                origin_parent_sha=p1,
                candidate_parent_sha=p1,
            ),
            would_block_under_enforce=True,
        )
        self.assertEqual(denied_rec.verified_mode, "advisory_unverified")
        self.assertTrue(denied_rec.would_block_under_enforce)

        # Carrying forward a blocking origin preserves would_block_under_enforce.
        blocking_origin = make_formal_proof_receipt(
            ps1,
            parent_sha=p1,
            verified_mode="equivalence_proof",
            coverage_map=origin_cov,
            would_block_under_enforce=True,
            blocking_finding_count=1,
        )
        carried_blocking = store.build_carried_forward_receipt(
            blocking_origin,
            candidate_commit_sha=ps2,
            candidate_parent_sha=p1,
            remapped_coverage_map=remapped2,
        )
        self.assertTrue(carried_blocking.would_block_under_enforce)
        res_carried_block = val.validate_receipt(
            carried_blocking,
            expected_commit_sha=ps2,
            expected_parent_sha=p1,
            commit_provider=prov,
        )
        self.assertFalse(res_carried_block.valid)
        self.assertIn("WOULD_BLOCK_UNDER_ENFORCE",
                      {i.code for i in res_carried_block.issues})

        # Empty-coverage inconclusive_boundary receipt rejects missing files.
        empty_deg = store.FormalProofReceipt(
            commit_sha=ps1,
            parent_sha=p1,
            verified_mode="inconclusive_boundary",
            would_block_under_enforce=False,
            boundary_reason="global toolchain outage requiring runtime check",
            has_commit_boundary_test_delta=True,
        )
        res_empty_deg = val.validate_receipt(
            empty_deg,
            expected_commit_sha=ps1,
            required_stateful_files=("src/state.py",),
        )
        self.assertFalse(res_empty_deg.valid)
        self.assertIn("ANCHOR_MISSING_FILE_DISPOSITION",
                      {i.code for i in res_empty_deg.issues})


class ReceiptSoundnessValidatorTest(unittest.TestCase):
    """Tests `ReceiptSoundnessValidator` direct, B1, B2, and boundary rules."""

    def test_validator_constructor_validation(self) -> None:
        with self.assertRaises(ValueError):
            store.ReceiptSoundnessValidator(
                anchor_checker="bad")  # type: ignore[arg-type]

    def test_authoring_receipt_validation_and_symmetric_scope_audit(
        self,) -> None:
        prov = InMemoryCommitFileProvider()
        p1 = make_oid("p1")
        c1 = make_oid("c1")
        prov.add_commit(
            p1, {
                "src/state.py": "def transition(x):\n    return x\n",
                "src/helper.py": "K = 1\n",
            })
        prov.add_commit(
            c1,
            {
                "src/state.py": "from helper import K\n"
                                "def transition(x):\n    return x + K\n",
                "src/helper.py": "K = 1\n",
            },
            parents=(p1,),
        )
        live_prov = store.compute_authoring_file_provenance(prov,
                                                            c1,
                                                            "src/state.py",
                                                            engine="tlc")
        disp = make_file_disposition(
            "src/state.py",
            stateful_hunks=(make_stateful_hunk("src/state.py",
                                               post_added_lines=(3,),
                                               new_start=1,
                                               new_count=3),),
            anchors=(make_symbol_anchor("src/state.py", "transition", 2, 3),),
        )
        auth = store.AuthoringFileReceipt(provenance=live_prov,
                                          disposition=disp)
        val = store.ReceiptSoundnessValidator()
        res_ok = val.validate_authoring_receipt(auth,
                                                commit_provider=prov,
                                                commit_sha=c1)
        self.assertTrue(res_ok.valid, res_ok.issues)
        self.assertTrue(res_ok.enforce_allowed)

        # Constant state reset blocked from silent B1 auto-promotion.
        reset_prov = store.compute_authoring_file_provenance(
            prov,
            c1,
            "src/state.py",
            engine="lean",
            is_constant_state_reset=True,
        )
        reset_disp = make_file_disposition(
            "src/state.py",
            stateful_hunks=disp.stateful_hunks,
            anchors=disp.anchors,
            is_constant_state_reset=True,
        )
        reset_auth = store.AuthoringFileReceipt(provenance=reset_prov,
                                                disposition=reset_disp)
        res_reset = val.validate_authoring_receipt(reset_auth,
                                                   commit_provider=prov,
                                                   commit_sha=c1)
        self.assertFalse(res_reset.valid)
        self.assertFalse(res_reset.enforce_allowed)
        self.assertTrue(res_reset.requires_stage2_scope_audit)
        self.assertIn("UNAUDITED_STAGE2_SCOPE_REQUIRED",
                      {i.code for i in res_reset.issues})

        # Deferred mode marks valid=True while enforce_allowed=False.
        res_def = val.validate_authoring_receipt(
            reset_auth,
            commit_provider=prov,
            commit_sha=c1,
            allow_unaudited_scope_deferral=True,
        )
        self.assertTrue(res_def.valid)
        self.assertFalse(res_def.enforce_allowed)

        # Domain restriction with Stage-2 verification passes ENFORCE.
        dom_prov = store.compute_authoring_file_provenance(
            prov,
            c1,
            "src/state.py",
            engine="smt",
            has_domain_restriction=True,
        )
        dom_disp = make_file_disposition(
            "src/state.py",
            stateful_hunks=disp.stateful_hunks,
            anchors=disp.anchors,
            has_domain_restriction=True,
        )
        dom_auth = store.AuthoringFileReceipt(
            provenance=dom_prov,
            disposition=dom_disp,
            stage2_scope_audit_verified=True,
            stage2_scope_audit_reason="caller invariant verified",
        )
        res_dom = val.validate_authoring_receipt(dom_auth,
                                                 commit_provider=prov,
                                                 commit_sha=c1)
        self.assertTrue(res_dom.valid, res_dom.issues)
        self.assertTrue(res_dom.enforce_allowed)

        # Pre/post/dependency drift all trigger concrete mismatch codes.
        stale_prov = store.AuthoringFileProvenance(
            "src/state.py",
            make_oid("stale_pre"),
            make_oid("stale_post"),
            make_sha256("stale_deps"),
            "tlc",
        )
        stale_auth = store.AuthoringFileReceipt(provenance=stale_prov,
                                                disposition=disp)
        res_stale = val.validate_authoring_receipt(stale_auth,
                                                   commit_provider=prov,
                                                   commit_sha=c1)
        codes = {i.code for i in res_stale.issues}
        self.assertEqual(
            codes,
            {
                "PRE_BLOB_SHA_MISMATCH",
                "POST_BLOB_SHA_MISMATCH",
                "DEPENDENCY_TREE_DIGEST_MISMATCH",
            },
        )

        # Missing commit fails closed with PROVENANCE_UNAVAILABLE & ANCHOR_PROVIDER_ERROR.
        res_missing = val.validate_authoring_receipt(
            auth, commit_provider=prov, commit_sha=make_oid("absent"))
        self.assertFalse(res_missing.valid)
        self.assertIn("PROVENANCE_UNAVAILABLE",
                      {i.code for i in res_missing.issues})

        # Bad anchor symbol raises anchor violation.
        bad_disp = make_file_disposition(
            "src/state.py",
            stateful_hunks=disp.stateful_hunks,
            anchors=(make_symbol_anchor("src/state.py", "missing_sym", 2, 3),),
        )
        bad_auth = store.AuthoringFileReceipt(provenance=live_prov,
                                              disposition=bad_disp)
        res_anc = val.validate_authoring_receipt(bad_auth,
                                                 commit_provider=prov,
                                                 commit_sha=c1)
        self.assertFalse(res_anc.valid)
        self.assertTrue(
            any(i.code.startswith("ANCHOR_") for i in res_anc.issues))

    def test_validate_receipt_enforce_vs_advisory_and_boundaries(self) -> None:
        val = store.ReceiptSoundnessValidator()
        c1 = make_oid("c1")
        p1 = make_oid("p1")

        # Cached advisory_unverified rejected under ENFORCE, allowed structurally under ADVISORY.
        adv = make_formal_proof_receipt(
            c1,
            parent_sha=p1,
            verified_mode="advisory_unverified",
            would_block_under_enforce=True,
            blocking_finding_count=1,
        )
        res_enf = val.validate_receipt(adv,
                                       expected_commit_sha=c1,
                                       expected_parent_sha=p1,
                                       state_gate_mode="ENFORCE")
        self.assertFalse(res_enf.valid)
        self.assertFalse(res_enf.enforce_allowed)
        self.assertEqual(
            {i.code for i in res_enf.issues},
            {
                "ADVISORY_UNVERIFIED_REJECTED",
                "WOULD_BLOCK_UNDER_ENFORCE",
                "BLOCKING_FINDINGS_PRESENT",
            },
        )
        res_adv = val.validate_receipt(adv,
                                       expected_commit_sha=c1,
                                       expected_parent_sha=p1,
                                       state_gate_mode="ADVISORY")
        self.assertTrue(res_adv.valid)
        self.assertFalse(res_adv.enforce_allowed)

        # Wrong 40-char commit SHA (even sharing first 24-char prefix!) rejected.
        other_same_prefix = c1[:24] + ("0" if c1[24] != "0" else "1") + c1[25:]
        res_sha = val.validate_receipt(adv,
                                       expected_commit_sha=other_same_prefix,
                                       expected_parent_sha=make_oid("bad_par"),
                                       state_gate_mode="ADVISORY")
        self.assertFalse(res_sha.valid)
        self.assertIn("COMMIT_SHA_MISMATCH", {i.code for i in res_sha.issues})
        self.assertIn("PARENT_SHA_MISMATCH", {i.code for i in res_sha.issues})

        # Unaudited stage-2 scope audit blocks ENFORCE.
        cov_reset = ReceiptCoverageMap(
            dispositions={
                "src/state.py":
                    make_file_disposition("src/state.py",
                                          is_constant_state_reset=True),
            })
        r_reset = make_formal_proof_receipt(c1,
                                            parent_sha=p1,
                                            coverage_map=cov_reset)
        res_un = val.validate_receipt(r_reset, expected_commit_sha=c1)
        self.assertFalse(res_un.valid)
        self.assertIn("UNAUDITED_STAGE2_SCOPE_REQUIRED",
                      {i.code for i in res_un.issues})

        # inconclusive_boundary requires >=25-char reason AND test/evidence delta.
        deg_bad = make_formal_proof_receipt(
            c1,
            parent_sha=p1,
            verified_mode="inconclusive_boundary",
            boundary_reason="too short",
        )
        res_deg_bad = val.validate_receipt(deg_bad, expected_commit_sha=c1)
        self.assertEqual(
            {i.code for i in res_deg_bad.issues},
            {"BOUNDARY_REASON_TOO_SHORT", "MISSING_BOUNDARY_EVIDENCE"},
        )
        deg_ok = make_formal_proof_receipt(
            c1,
            parent_sha=p1,
            verified_mode="inconclusive_boundary",
            boundary_reason="Vulkan native ioctl boundary requires replay sweep",
            boundary_evidence_commit_sha=c1,
        )
        res_deg_ok = val.validate_receipt(deg_ok, expected_commit_sha=c1)
        self.assertTrue(res_deg_ok.valid, res_deg_ok.issues)

        # stateless_fast_skip rejects non-empty required_stateful_files OR hunks_by_file.
        skip = make_formal_proof_receipt(c1,
                                         parent_sha=p1,
                                         verified_mode="stateless_fast_skip")
        self.assertTrue(
            val.validate_receipt(skip, expected_commit_sha=c1).valid)
        self.assertFalse(
            val.validate_receipt(
                skip,
                expected_commit_sha=c1,
                required_stateful_files=("src/state.py",),
            ).valid)
        self.assertFalse(
            val.validate_receipt(
                skip,
                expected_commit_sha=c1,
                hunks_by_file={
                    "src/state.py": (make_stateful_hunk(),)
                },
            ).valid)

    def test_validate_receipt_embedded_provenance_and_b2_failure_modes(
        self,) -> None:
        prov = InMemoryCommitFileProvider()
        p1 = make_oid("p1")
        ps1 = make_oid("ps1")
        ps2 = make_oid("ps2")
        prov.add_commit(p1, {"src/state.py": "def transition():\n    pass\n"})
        prov.add_commit(
            ps1,
            {"src/state.py": "def transition():\n    return 1\n"},
            parents=(p1,),
        )
        prov.add_commit(
            ps2,
            {
                "src/state.py":
                    "from extra import X\ndef transition():\n    return X\n",
                "src/extra.py":
                    "X = 1\n",
            },
            parents=(p1,),
        )
        val = store.ReceiptSoundnessValidator()

        # Embedded authoring_provenance drift check.
        stale_rec = make_formal_proof_receipt(
            ps1,
            parent_sha=p1,
            authoring_provenance={
                "src/state.py": make_authoring_provenance("src/state.py"),
            },
        )
        res_drift = val.validate_receipt(
            stale_rec,
            expected_commit_sha=ps1,
            commit_provider=prov,
            verify_authoring_provenance=True,
        )
        self.assertIn("AUTHORING_PROVENANCE_DRIFT",
                      {i.code for i in res_drift.issues})

        missing_prov_rec = make_formal_proof_receipt(
            ps1,
            parent_sha=p1,
            authoring_provenance={
                "src/absent.py": make_authoring_provenance("src/absent.py"),
            },
        )
        res_unavail = val.validate_receipt(
            missing_prov_rec,
            expected_commit_sha=ps1,
            commit_provider=prov,
            verify_authoring_provenance=True,
        )
        self.assertIn("PROVENANCE_UNAVAILABLE",
                      {i.code for i in res_unavail.issues})

        # B2 failure checks: disallowed, DEP_CAP_EXCEEDED, missing file,
        # unreachable commits, dependency drift, origin mismatch / hash tamper.
        orig_rec = make_formal_proof_receipt(ps1, parent_sha=p1)
        bad_base = store.ImmutableOriginBaseline(
            origin_commit_sha=ps1,
            origin_parent_sha=p1,
            origin_stateful_files=frozenset({"src/state.py", "src/missing.py"}),
            origin_stateful_deps=frozenset({DEP_CAP_EXCEEDED}),
        )
        bad_b2_rec = store.FormalProofReceipt(
            commit_sha=ps2,
            parent_sha=p1,
            verified_mode="advisory_unverified",
            would_block_under_enforce=True,
            coverage_map=orig_rec.coverage_map,
            b2_carry_forward=store.CarriedForwardReceiptProvenance(
                bad_base,
                make_sha256("tampered"),
                make_b2_decision(
                    allowed=False,
                    invalidation_reason="previous failure",
                    origin_parent_sha=p1,
                    candidate_parent_sha=p1,
                ),
            ),
        )
        res_b2 = val.validate_receipt(
            bad_b2_rec,
            expected_commit_sha=ps2,
            commit_provider=prov,
            origin_receipt=bad_b2_rec,
        )
        codes = {i.code for i in res_b2.issues}
        self.assertTrue({
            "B2_CARRY_FORWARD_DISALLOWED",
            "B2_DEP_CAP_EXCEEDED",
            "B2_MISSING_ORIGIN_STATEFUL_FILE",
            "B2_DEPENDENCY_DRIFT",
            "B2_ORIGIN_RECEIPT_NOT_DIRECT",
            "B2_ORIGIN_COMMIT_MISMATCH",
            "B2_ORIGIN_RECEIPT_HASH_MISMATCH",
        }.issubset(codes), codes)
        self.assertIsNotNone(res_b2.b2_decision)
        assert res_b2.b2_decision is not None
        self.assertFalse(res_b2.b2_decision.allowed)

        # Unreachable origin & parent commits + wrong origin parent.
        missing_base = store.ImmutableOriginBaseline(
            origin_commit_sha=make_oid("gone_orig"),
            origin_parent_sha=make_oid("gone_par"),
            origin_stateful_files=frozenset({"src/state.py"}),
        )
        ghost_rec = make_formal_proof_receipt(
            ps2,
            parent_sha=p1,
            b2_carry_forward=store.CarriedForwardReceiptProvenance(
                missing_base,
                store.compute_receipt_sha256(orig_rec),
                make_b2_decision(
                    origin_parent_sha=missing_base.origin_parent_sha,
                    candidate_parent_sha=p1),
            ),
        )
        res_ghost = val.validate_receipt(
            ghost_rec,
            expected_commit_sha=ps2,
            commit_provider=prov,
            origin_receipt=orig_rec,
            origin_diffs_by_file={"src/state.py": make_diff_span()},
        )
        ghost_codes = {i.code for i in res_ghost.issues}
        self.assertIn("B2_ORIGIN_COMMIT_UNREACHABLE", ghost_codes)
        self.assertIn("B2_ORIGIN_PARENT_UNREACHABLE", ghost_codes)
        self.assertIn("B2_ORIGIN_PARENT_MISMATCH", ghost_codes)
        self.assertIn("B2_ORIGIN_ANCHOR_ERROR", ghost_codes)

        # Provider failure during anchor & dependency checks.
        res_absent_cand = val.validate_receipt(
            ghost_rec,
            expected_commit_sha=make_oid("no_such_cand"),
            commit_provider=prov,
        )
        absent_codes = {i.code for i in res_absent_cand.issues}
        self.assertIn("ANCHOR_PROVIDER_ERROR", absent_codes)
        self.assertIn("B2_DEPENDENCY_CHECK_ERROR", absent_codes)

        # Origin anchor violation propagates with B2_ORIGIN_ANCHOR_ prefix.
        bad_orig_rec = make_formal_proof_receipt(
            ps1,
            parent_sha=p1,
            coverage_map=ReceiptCoverageMap(
                dispositions={
                    "src/state.py":
                        make_file_disposition(
                            "src/state.py",
                            anchors=(make_symbol_anchor("src/state.py",
                                                        "wrong_sym", 1, 2),),
                        ),
                }),
        )
        good_base = make_origin_baseline(origin_commit_sha=ps1,
                                         origin_parent_sha=p1)
        carry_bad_orig = make_formal_proof_receipt(
            ps2,
            parent_sha=p1,
            b2_carry_forward=store.CarriedForwardReceiptProvenance(
                good_base,
                store.compute_receipt_sha256(bad_orig_rec),
                make_b2_decision(origin_parent_sha=p1, candidate_parent_sha=p1),
            ),
        )
        res_oa = val.validate_receipt(
            carry_bad_orig,
            expected_commit_sha=ps2,
            commit_provider=prov,
            origin_receipt=bad_orig_rec,
            origin_diffs_by_file={"src/state.py": make_diff_span()},
        )
        self.assertTrue(
            any(i.code.startswith("B2_ORIGIN_ANCHOR_") for i in res_oa.issues))

    def test_b2_dependency_blob_parity_and_policy_returns(self) -> None:
        prov = InMemoryCommitFileProvider()
        p1 = make_oid("p1_dep")
        p2 = make_oid("p2_dep")
        ps1 = make_oid("ps1_dep")
        ps2_same = make_oid("ps2_same")
        ps2_drifted = make_oid("ps2_drifted")
        prov.add_commit(
            p1, {
                "src/state.py":
                    "from hdr import K\ndef transition(x):\n    return x\n",
                "src/hdr.py":
                    "K = 1\n",
            })
        prov.add_commit(
            ps1,
            {
                "src/state.py":
                    "from hdr import K\ndef transition(x):\n    return x + K\n",
                "src/hdr.py":
                    "K = 1\n",
            },
            parents=(p1,),
        )
        # Rebase onto p2 where src/hdr.py is unchanged -> valid.
        prov.add_commit(
            p2,
            {
                "src/state.py":
                    "from hdr import K\ndef transition(x):\n    return x\n",
                "src/hdr.py":
                    "K = 1\n",
            },
        )
        prov.add_commit(
            ps2_same,
            {
                "src/state.py": "# comment\nfrom hdr import K\n"
                                "def transition(x):\n    return x + K\n",
                "src/hdr.py": "K = 1\n",
            },
            parents=(p2,),
        )
        # Rebase onto p2 where src/hdr.py content changed without path-set delta -> reject.
        prov.add_commit(
            ps2_drifted,
            {
                "src/state.py": "# comment\nfrom hdr import K\n"
                                "def transition(x):\n    return x + K\n",
                "src/hdr.py": "K = 999\n",
            },
            parents=(p2,),
        )
        cov = ReceiptCoverageMap(
            dispositions={
                "src/state.py":
                    make_file_disposition(
                        "src/state.py",
                        stateful_hunks=(make_stateful_hunk("src/state.py",
                                                           post_added_lines=(
                                                               3,),
                                                           new_start=1,
                                                           new_count=3),),
                        anchors=(make_symbol_anchor("src/state.py",
                                                    "transition", 2, 3),),
                    ),
            })
        orig_rec = make_formal_proof_receipt(ps1,
                                             parent_sha=p1,
                                             coverage_map=cov)
        remapped_same, _ = store.remap_receipt_coverage_map_for_b2(
            orig_rec,
            commit_provider=prov,
            origin_commit_sha=ps1,
            candidate_commit_sha=ps2_same,
            origin_parent_sha=p1,
            candidate_parent_sha=p2,
            candidate_hunks_by_file={
                "src/state.py": (make_stateful_hunk("src/state.py",
                                                    post_added_lines=(4,),
                                                    new_start=1,
                                                    new_count=4),),
            },
        )
        assert remapped_same is not None
        carried_same = store.build_carried_forward_receipt(
            orig_rec,
            candidate_commit_sha=ps2_same,
            candidate_parent_sha=p2,
            remapped_coverage_map=remapped_same,
            origin_stateful_deps=("src/hdr.py",),
        )
        val = store.ReceiptSoundnessValidator()
        res_same = val.validate_receipt(
            carried_same,
            expected_commit_sha=ps2_same,
            expected_parent_sha=p2,
            commit_provider=prov,
            origin_receipt=orig_rec,
        )
        self.assertTrue(res_same.valid, res_same.issues)
        self.assertTrue(res_same.enforce_allowed)

        carried_drifted = store.build_carried_forward_receipt(
            orig_rec,
            candidate_commit_sha=ps2_drifted,
            candidate_parent_sha=p2,
            remapped_coverage_map=remapped_same,
            origin_stateful_deps=("src/hdr.py",),
        )
        res_drifted = val.validate_receipt(
            carried_drifted,
            expected_commit_sha=ps2_drifted,
            expected_parent_sha=p2,
            commit_provider=prov,
        )
        self.assertFalse(res_drifted.valid)
        self.assertFalse(res_drifted.enforce_allowed)
        self.assertIn("B2_DEPENDENCY_DRIFT",
                      {i.code for i in res_drifted.issues})
        assert res_drifted.b2_decision is not None
        self.assertFalse(res_drifted.b2_decision.allowed)
        self.assertEqual(res_drifted.b2_decision.conflicting_dependency_paths,
                         ("src/hdr.py",))

        # Direct B2ValidationPolicy tuple returns without caller list mutation.
        assert carried_drifted.b2_carry_forward is not None
        direct_dec, direct_issues = rb2v.validate_b2_provenance(
            carried_drifted,
            carried_drifted.b2_carry_forward,
            expected_sha=ps2_drifted,
            policy=rb2v.B2ValidationPolicy(),
            commit_provider=prov,
        )
        self.assertFalse(direct_dec.allowed)
        self.assertIn("B2_DEPENDENCY_DRIFT", {i.code for i in direct_issues})

        live_prov = store.compute_authoring_file_provenance(prov,
                                                            ps1,
                                                            "src/state.py",
                                                            engine="tlc")
        auth_rec = store.AuthoringFileReceipt(
            provenance=live_prov,
            disposition=cov.get("src/state.py"))  # type: ignore[arg-type]
        b1_issues, b1_anc = rb2v.check_authoring_provenance_live(
            auth_rec,
            commit_provider=prov,
            commit_sha=ps1,
            policy=rb2v.B2ValidationPolicy(),
        )
        self.assertEqual(b1_issues, ())
        assert b1_anc is not None
        self.assertTrue(b1_anc.passed)

    def test_b2_security_hardening_and_provenance_unavailable(self) -> None:
        prov = InMemoryCommitFileProvider()
        p1 = make_oid("p1_sec")
        ps1 = make_oid("ps1_sec")
        ps2 = make_oid("ps2_sec")
        prov.add_commit(
            p1, {
                "src/state.py":
                    "from hdr import K\ndef transition(x):\n    return x\n",
                "src/hdr.py":
                    "K = 1\n",
                "src/extra.py":
                    "def helper():\n    return 0\n",
            })
        prov.add_commit(
            ps1,
            {
                "src/state.py":
                    "from hdr import K\ndef transition(x):\n    return x + K\n",
                "src/hdr.py":
                    "K = 1\n",
                "src/extra.py":
                    "def helper():\n    return 0\n",
            },
            parents=(p1,),
        )
        prov.add_commit(
            ps2,
            {
                "src/state.py":
                    "from hdr import K\ndef transition(x):\n    return x + K\n",
                "src/hdr.py":
                    "K = 1\n",
                "src/extra.py":
                    "def helper():\n    return 1\n",
            },
            parents=(p1,),
        )
        cov_state = ReceiptCoverageMap(
            dispositions={
                "src/state.py":
                    make_file_disposition(
                        "src/state.py",
                        stateful_hunks=(make_stateful_hunk("src/state.py",
                                                           post_added_lines=(
                                                               3,),
                                                           new_start=1,
                                                           new_count=3),),
                        anchors=(make_symbol_anchor("src/state.py",
                                                    "transition", 2, 3),),
                    ),
            })
        val = store.ReceiptSoundnessValidator()

        # #11: verify_authoring_provenance=True + commit_provider=None fails closed.
        clean_ps1 = make_formal_proof_receipt(ps1,
                                              parent_sha=p1,
                                              coverage_map=cov_state)
        res_no_prov = val.validate_receipt(
            clean_ps1,
            expected_commit_sha=ps1,
            expected_parent_sha=p1,
            commit_provider=None,
            verify_authoring_provenance=True,
        )
        self.assertFalse(res_no_prov.valid)
        self.assertFalse(res_no_prov.enforce_allowed)
        self.assertIn("PROVENANCE_UNAVAILABLE",
                      {i.code for i in res_no_prov.issues})

        # #3: origin_receipt advisory/blocking/mode-upgrade/file-mismatch rejected.
        bad_origins = [
            (make_formal_proof_receipt(ps1,
                                       parent_sha=p1,
                                       verified_mode="advisory_unverified",
                                       coverage_map=cov_state),
             "B2_ORIGIN_ADVISORY_UNVERIFIED"),
            (make_formal_proof_receipt(ps1,
                                       parent_sha=p1,
                                       coverage_map=cov_state,
                                       would_block_under_enforce=True),
             "B2_ORIGIN_WOULD_BLOCK"),
            (make_formal_proof_receipt(ps1,
                                       parent_sha=p1,
                                       coverage_map=cov_state,
                                       blocking_finding_count=2),
             "B2_ORIGIN_BLOCKING_FINDINGS"),
            (make_formal_proof_receipt(
                ps1,
                parent_sha=p1,
                verified_mode="inconclusive_boundary",
                boundary_reason="external boundary blocked origin TLC proof",
                boundary_evidence_commit_sha=ps1), "B2_ORIGIN_MODE_MISMATCH"),
            (
                make_formal_proof_receipt(
                    ps1,
                    parent_sha=p1,
                    verified_mode="equivalence_proof",
                    coverage_map=ReceiptCoverageMap(
                        dispositions={
                            "src/state.py":
                                make_file_disposition(
                                    "src/state.py",
                                    proof_mode="equivalence_proof",
                                    stateful_hunks=cov_state.get("src/state.py")
                                    .stateful_hunks,  # type: ignore[union-attr]
                                    anchors=cov_state.get("src/state.py").
                                    anchors,  # type: ignore[union-attr]
                                ),
                        })),
                "B2_ORIGIN_MODE_MISMATCH"),
        ]
        for orig_bad, expected_code in bad_origins:
            base = store.ImmutableOriginBaseline(
                origin_commit_sha=ps1,
                origin_parent_sha=p1,
                origin_stateful_files=frozenset({"src/state.py"}),
            )
            b2_rec = make_formal_proof_receipt(
                ps2,
                parent_sha=p1,
                coverage_map=cov_state,
                b2_carry_forward=store.CarriedForwardReceiptProvenance(
                    base,
                    store.compute_receipt_sha256(orig_bad),
                    make_b2_decision(origin_parent_sha=p1,
                                     candidate_parent_sha=p1),
                ),
            )
            res = val.validate_receipt(b2_rec,
                                       expected_commit_sha=ps2,
                                       expected_parent_sha=p1,
                                       commit_provider=prov,
                                       origin_receipt=orig_bad)
            self.assertFalse(res.valid, expected_code)
            self.assertFalse(res.enforce_allowed, expected_code)
            self.assertIn(expected_code, {i.code for i in res.issues})

        # Origin coverage_map files != baseline.origin_stateful_files rejected.
        orig_two = make_formal_proof_receipt(
            ps1,
            parent_sha=p1,
            coverage_map=ReceiptCoverageMap(
                dispositions={
                    "src/state.py":
                        cov_state.get("src/state.py"
                                     ),  # type: ignore[dict-item]
                    "src/extra.py":
                        make_file_disposition(
                            "src/extra.py",
                            stateful_hunks=(
                                make_stateful_hunk("src/extra.py",
                                                   post_added_lines=(2,),
                                                   new_start=1,
                                                   new_count=2),),
                            anchors=(make_symbol_anchor("src/extra.py",
                                                        "helper", 1, 2),),
                        ),
                }),
        )
        mismatched_base = store.ImmutableOriginBaseline(
            origin_commit_sha=ps1,
            origin_parent_sha=p1,
            origin_stateful_files=frozenset({"src/state.py"}),
        )
        b2_mismatch_files = make_formal_proof_receipt(
            ps2,
            parent_sha=p1,
            coverage_map=cov_state,
            b2_carry_forward=store.CarriedForwardReceiptProvenance(
                mismatched_base,
                store.compute_receipt_sha256(orig_two),
                make_b2_decision(origin_parent_sha=p1, candidate_parent_sha=p1),
            ),
        )
        res_fm = val.validate_receipt(b2_mismatch_files,
                                      expected_commit_sha=ps2,
                                      expected_parent_sha=p1,
                                      commit_provider=prov,
                                      origin_receipt=orig_two)
        self.assertIn("B2_ORIGIN_FILES_MISMATCH",
                      {i.code for i in res_fm.issues})

        # #4a: check_origin_reachability=False + unreachable origin fails closed.
        base_dep = store.ImmutableOriginBaseline(
            origin_commit_sha=ps1,
            origin_parent_sha=p1,
            origin_stateful_files=frozenset({"src/state.py"}),
            origin_stateful_deps=frozenset({"src/hdr.py"}),
        )
        b2_dep = make_formal_proof_receipt(
            ps2,
            parent_sha=p1,
            coverage_map=cov_state,
            b2_carry_forward=store.CarriedForwardReceiptProvenance(
                base_dep,
                store.compute_receipt_sha256(clean_ps1),
                make_b2_decision(origin_parent_sha=p1, candidate_parent_sha=p1),
            ),
        )
        # #4b: None dependency OID in both snapshots fails closed.
        real_snap_fn = prov.build_tree_snapshot_view

        def _snap_missing_dep_oid(
            commit_sha: str,
            *,
            max_blob_bytes: int = 1024,
        ) -> TreeSnapshotView:
            real_view = real_snap_fn(commit_sha, max_blob_bytes=max_blob_bytes)
            stripped = {
                k: v
                for k, v in real_view.blob_oids.items()
                if k != "src/hdr.py"
            }
            return TreeSnapshotView(
                paths=real_view.paths,
                blob_oids=stripped,
                read_text_fn=real_view.read_text_fn,
            )

        with mock.patch.object(prov,
                               "build_tree_snapshot_view",
                               side_effect=_snap_missing_dep_oid):
            res_none_oid = val.validate_receipt(b2_dep,
                                                expected_commit_sha=ps2,
                                                expected_parent_sha=p1,
                                                commit_provider=prov)
        self.assertFalse(res_none_oid.valid)
        self.assertIn("B2_DEPENDENCY_CHECK_ERROR",
                      {i.code for i in res_none_oid.issues})
        assert res_none_oid.b2_decision is not None
        self.assertFalse(res_none_oid.b2_decision.allowed)

        prov_unreach = InMemoryCommitFileProvider()
        prov_unreach.add_commit(
            p1, {
                "src/state.py":
                    "from hdr import K\ndef transition(x):\n    return x\n",
                "src/hdr.py":
                    "K = 1\n",
            })
        prov_unreach.add_commit(
            ps2,
            {
                "src/state.py":
                    "from hdr import K\ndef transition(x):\n    return x + K\n",
                "src/hdr.py":
                    "K = 1\n",
            },
            parents=(p1,),
        )
        no_reach_val = store.ReceiptSoundnessValidator(
            check_origin_reachability=False)
        res_unreach_dep = no_reach_val.validate_receipt(
            b2_dep,
            expected_commit_sha=ps2,
            expected_parent_sha=p1,
            commit_provider=prov_unreach,
        )
        self.assertFalse(res_unreach_dep.valid)
        self.assertIn("B2_DEPENDENCY_CHECK_ERROR",
                      {i.code for i in res_unreach_dep.issues})

        # #5: Unattested extra file in B2 coverage_map rejected unless proven.
        cov_smuggled = ReceiptCoverageMap(
            dispositions={
                "src/state.py":
                    cov_state.get("src/state.py"),  # type: ignore[dict-item]
                "src/extra.py":
                    make_file_disposition(
                        "src/extra.py",
                        stateful_hunks=(make_stateful_hunk("src/extra.py",
                                                           post_added_lines=(
                                                               2,),
                                                           new_start=1,
                                                           new_count=2),),
                        anchors=(make_symbol_anchor("src/extra.py", "helper", 1,
                                                    2),),
                    ),
            })
        smuggled_b2 = make_formal_proof_receipt(
            ps2,
            parent_sha=p1,
            coverage_map=cov_smuggled,
            b2_carry_forward=store.CarriedForwardReceiptProvenance(
                store.ImmutableOriginBaseline(
                    origin_commit_sha=ps1,
                    origin_parent_sha=p1,
                    origin_stateful_files=frozenset({"src/state.py"}),
                    origin_stateful_deps=frozenset({"src/hdr.py"}),
                ),
                store.compute_receipt_sha256(clean_ps1),
                make_b2_decision(origin_parent_sha=p1, candidate_parent_sha=p1),
            ),
        )
        res_smug = val.validate_receipt(smuggled_b2,
                                        expected_commit_sha=ps2,
                                        expected_parent_sha=p1,
                                        commit_provider=prov)
        self.assertFalse(res_smug.valid)
        self.assertIn("B2_UNATTESTED_EXTRA_FILE",
                      {i.code for i in res_smug.issues})

        # Extra file attested by live-verified authoring_provenance is allowed.
        extra_auth_prov = store.compute_authoring_file_provenance(
            prov, ps2, "src/extra.py", engine="tlc")
        attested_b2 = make_formal_proof_receipt(
            ps2,
            parent_sha=p1,
            coverage_map=cov_smuggled,
            authoring_provenance={"src/extra.py": extra_auth_prov},
            b2_carry_forward=smuggled_b2.b2_carry_forward,
        )
        res_att = val.validate_receipt(
            attested_b2,
            expected_commit_sha=ps2,
            expected_parent_sha=p1,
            commit_provider=prov,
            origin_receipt=clean_ps1,
            verify_authoring_provenance=True,
        )
        self.assertTrue(res_att.valid, res_att.issues)
        self.assertTrue(res_att.enforce_allowed)

    def test_load_verified_upload_receipt_and_in_memory_provider_extras(
        self,) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            sha = make_oid("upload_c")
            upload_prov = InMemoryCommitFileProvider()
            upload_prov.add_commit(sha, {"notes.md": "hello\n"})
            # Under ENFORCE, omitting commit_provider fails closed immediately.
            with self.assertRaises(FormalGateError) as err:
                store.load_verified_upload_receipt(cache, sha)
            self.assertEqual(err.exception.error_code,
                             "COMMIT_PROVIDER_REQUIRED")
            self.assertEqual(
                store.load_verified_upload_receipt(
                    cache, sha, commit_provider=upload_prov),
                (None, None),
            )
            rec = make_formal_proof_receipt(sha,
                                            verified_mode="stateless_fast_skip")
            store.save_commit_receipt(cache, rec)
            loaded, result = store.load_verified_upload_receipt(
                cache, sha, commit_provider=upload_prov)
            self.assertEqual(loaded, rec)
            assert result is not None
            self.assertTrue(result.valid)
            self.assertTrue(result.enforce_allowed)
            # ADVISORY permits offline structural load with commit_provider=None.
            loaded_adv, res_adv = store.load_verified_upload_receipt(
                cache, sha, state_gate_mode="ADVISORY")
            self.assertEqual(loaded_adv, rec)
            assert res_adv is not None
            self.assertTrue(res_adv.valid)

            # Invalid UTF-8 receipt bytes return None when strict=False.
            bad_commit_path = store.resolve_commit_receipt_path(cache, sha)
            bad_commit_path.write_bytes(b"\xff\xfe{bad")
            self.assertIsNone(
                store.load_commit_receipt(cache, sha, strict=False))
            with self.assertRaises(FormalGateError) as utf_err:
                store.load_commit_receipt(cache, sha, strict=True)
            self.assertEqual(utf_err.exception.error_code,
                             "INVALID_RECEIPT_JSON")
            prov_obj = store.AuthoringFileProvenance(
                rel_path="src/state.py",
                pre_blob_sha=make_oid("pre"),
                post_blob_sha_or_deleted=make_oid("post"),
                dependency_tree_digest=make_sha256("dep"),
                engine="tlc",
            )
            bad_auth_path = store.resolve_authoring_receipt_path(
                cache, prov_obj)
            bad_auth_path.parent.mkdir(parents=True, exist_ok=True)
            bad_auth_path.write_bytes(b"\x80not-utf8")
            self.assertIsNone(
                store.load_authoring_receipt(cache, prov_obj, strict=False))
            with self.assertRaises(FormalGateError) as auth_err:
                store.load_authoring_receipt(cache, prov_obj, strict=True)
            self.assertEqual(auth_err.exception.error_code,
                             "INVALID_RECEIPT_JSON")

        # Exercise InMemoryCommitFileProvider helper error paths.
        prov = InMemoryCommitFileProvider()
        c_root = make_oid("r")
        c_child = make_oid("ch")
        c_merge = make_oid("mg")
        c_sh = make_oid("sh")
        c_orphan = make_oid("or")
        prov.add_commit(c_root, {"a.py": "x = 1\n", "empty.py": ""})
        prov.add_commit(c_child, {
            "a.py": "x = 2\n",
            "b.py": "y = 1\n"
        },
                        parents=(c_root,))
        prov.add_commit(c_merge, {"a.py": "x = 2\n"}, parents=(c_root, c_child))
        prov.add_commit(c_sh, {"a.py": "z\n"}, shallow_graft=True)
        prov.add_commit(c_orphan, {"a.py": "z\n"},
                        parents=(make_oid("missing_par"),))
        self.assertTrue(prov.file_exists(c_root, "a.py"))
        self.assertEqual(prov.glob_nonempty_files(c_root, "*.py"), ("a.py",))
        self.assertEqual(prov.read_pre_image(c_root, "a.py"), "")
        self.assertEqual(prov.read_pre_image(c_child, "a.py"), "x = 1\n")
        self.assertEqual(prov.read_post_image(c_child, "b.py"), "y = 1\n")
        self.assertEqual(len(prov.diff_trees(c_root, c_child)), 3)
        with self.assertRaises(BlobTooLargeError):
            prov.read_blob_text(c_root, "a.py", max_bytes=1)
        with self.assertRaises(MergeCommitInChainError):
            prov.read_pre_image(c_merge, "a.py")
        with self.assertRaises(ShallowHistoryBoundaryError):
            prov.read_pre_image(c_sh, "a.py")
        with self.assertRaises(ShallowHistoryBoundaryError):
            prov.read_pre_image(c_orphan, "a.py")
        prov.mark_missing(c_child)
        self.assertFalse(prov.object_exists(c_child))
        with self.assertRaises(CommitFileProviderError):
            prov.get_commit_parents(c_child)

    def test_b2_exemption_hunk_remap_and_origin_per_file_parity(self) -> None:
        prov = InMemoryCommitFileProvider()
        par = make_oid("ex_par")
        orig = make_oid("ex_orig")
        cand_same = make_oid("ex_same")
        cand_edit = make_oid("ex_edit")
        base_a = "def step(x):\n    return x + 1\n"
        ex_body_orig = "x = 1\nlog('safe comment')\n"
        ex_body_edit = "x = 1\nstate = mutate_dangerously()\n"
        prov.add_commit(par, {"src/a.py": "def step(x):\n    return x\n",
                              "src/b.py": "x = 0\n"})
        prov.add_commit(orig, {"src/a.py": base_a, "src/b.py": ex_body_orig},
                        parents=(par,))
        prov.add_commit(cand_same,
                        {"src/a.py": base_a, "src/b.py": ex_body_orig,
                         "README.md": "doc tweak\n"},
                        parents=(par,))
        prov.add_commit(cand_edit,
                        {"src/a.py": base_a, "src/b.py": ex_body_edit},
                        parents=(par,))

        hunk_b_orig = make_stateful_hunk("src/b.py",
                                         ring="ring2",
                                         post_added_lines=(2,),
                                         new_start=2,
                                         new_count=1)
        hunk_b_moved = make_stateful_hunk("src/b.py",
                                          ring="ring2",
                                          post_added_lines=(1, 2),
                                          new_start=1,
                                          new_count=2)
        ex_b = ApprovedHunkExemption(file_path="src/b.py",
                                     hunk_index=0,
                                     reason="logging only",
                                     stage2_verified=True)
        disp_a = make_file_disposition(
            "src/a.py",
            stateful_hunks=(make_stateful_hunk("src/a.py",
                                               post_added_lines=(2,),
                                               new_start=1,
                                               new_count=2),),
            anchors=(make_symbol_anchor("src/a.py", "step", 1, 2),),
        )
        disp_b = make_file_disposition(
            "src/b.py",
            disposition_kind="approved_ring2_exemption",
            proof_mode="not_state_mutating",
            anchors=(),
            stateful_hunks=(hunk_b_orig,),
            exemptions=(ex_b,),
        )
        orig_rec = make_formal_proof_receipt(
            orig,
            parent_sha=par,
            verified_mode="state_transition_proof",
            coverage_map=ReceiptCoverageMap(dispositions={
                "src/a.py": disp_a,
                "src/b.py": disp_b,
            }),
        )
        # Unchanged exemption hunks + blob content carry forward cleanly.
        remapped_ok, _ = store.remap_receipt_coverage_map_for_b2(
            orig_rec,
            commit_provider=prov,
            origin_commit_sha=orig,
            candidate_commit_sha=cand_same,
            origin_parent_sha=par,
            candidate_parent_sha=par,
        )
        self.assertIsNotNone(remapped_ok)
        # Changed hunk metadata on anchorless exemption fails closed.
        remapped_bad_span, _ = store.remap_receipt_coverage_map_for_b2(
            orig_rec,
            commit_provider=prov,
            origin_commit_sha=orig,
            candidate_commit_sha=cand_same,
            origin_parent_sha=par,
            candidate_parent_sha=par,
            candidate_hunks_by_file={"src/b.py": (hunk_b_moved,)},
        )
        self.assertIsNone(remapped_bad_span)
        # In-place blob edit at same hunk_index/line number fails closed.
        remapped_bad_text, _ = store.remap_receipt_coverage_map_for_b2(
            orig_rec,
            commit_provider=prov,
            origin_commit_sha=orig,
            candidate_commit_sha=cand_edit,
            origin_parent_sha=par,
            candidate_parent_sha=par,
        )
        self.assertIsNone(remapped_bad_text)

        # Direct tampering: relabeling src/b.py while aggregate stays identical.
        val = store.ReceiptSoundnessValidator()
        relabeled_b = make_file_disposition(
            "src/b.py",
            disposition_kind="anchored_proof",
            proof_mode="equivalence_proof",
            anchors=(make_symbol_anchor("src/b.py", "safe", 1, 2),),
            stateful_hunks=(hunk_b_orig,),
        )
        tampered = store.build_carried_forward_receipt(
            orig_rec,
            candidate_commit_sha=cand_same,
            candidate_parent_sha=par,
            remapped_coverage_map=ReceiptCoverageMap(dispositions={
                "src/a.py": disp_a,
                "src/b.py": relabeled_b,
            }),
        )
        res_relabel = val.validate_receipt(
            tampered,
            expected_commit_sha=cand_same,
            expected_parent_sha=par,
            commit_provider=prov,
            origin_receipt=orig_rec,
        )
        codes = {i.code for i in res_relabel.issues}
        self.assertIn("B2_ORIGIN_DISPOSITION_MISMATCH", codes)
        self.assertIn("B2_ORIGIN_PROOF_MODE_MISMATCH", codes)
        self.assertIn("B2_ORIGIN_EXEMPTIONS_MISMATCH", codes)

        # In-place edited blob on cand_edit with unchanged hunk span rejected.
        carried_edit = store.build_carried_forward_receipt(
            orig_rec,
            candidate_commit_sha=cand_edit,
            candidate_parent_sha=par,
            remapped_coverage_map=orig_rec.coverage_map,
        )
        res_edit = val.validate_receipt(
            carried_edit,
            expected_commit_sha=cand_edit,
            expected_parent_sha=par,
            commit_provider=prov,
            origin_receipt=orig_rec,
        )
        self.assertIn("B2_ORIGIN_EXEMPTION_CONTENT_CHANGED",
                      {i.code for i in res_edit.issues})

    def test_b2_exemption_binding_uses_git_line_numbering(self) -> None:
        # Form-feed (\x0c) on Git line 1 must not shift Git line 2 matching.
        prov = InMemoryCommitFileProvider()
        par = make_oid("ff_par")
        orig = make_oid("ff_orig")
        cand = make_oid("ff_cand")
        prov.add_commit(par, {"src/b.py": "hdr\x0clog('safe')\nx = 0\n"})
        prov.add_commit(
            orig, {"src/b.py": "hdr\x0clog('safe')\nlog('safe')\n"},
            parents=(par,))
        prov.add_commit(
            cand, {"src/b.py": "hdr\x0clog('safe')\nstate = mutate()\n"},
            parents=(par,))
        hunk_b = make_stateful_hunk(
            "src/b.py", ring="ring2", post_added_lines=(2,),
            new_start=2, new_count=1)
        ex_b = ApprovedHunkExemption(
            file_path="src/b.py", hunk_index=0, reason="logging only",
            stage2_verified=True)
        disp_b = make_file_disposition(
            "src/b.py",
            disposition_kind="approved_ring2_exemption",
            proof_mode="not_state_mutating",
            anchors=(),
            stateful_hunks=(hunk_b,),
            exemptions=(ex_b,),
        )
        orig_rec = make_formal_proof_receipt(
            orig, parent_sha=par, verified_mode="not_state_mutating",
            coverage_map=ReceiptCoverageMap(dispositions={"src/b.py": disp_b}))

        # Remap rejects because Git line 2 changed despite \x0c on line 1.
        remapped, _ = store.remap_receipt_coverage_map_for_b2(
            orig_rec,
            commit_provider=prov,
            origin_commit_sha=orig,
            candidate_commit_sha=cand,
            origin_parent_sha=par,
            candidate_parent_sha=par,
        )
        self.assertIsNone(remapped)

        # Direct validator also rejects carried receipt with content-changed.
        val = store.ReceiptSoundnessValidator()
        carried = store.build_carried_forward_receipt(
            orig_rec, candidate_commit_sha=cand, candidate_parent_sha=par,
            remapped_coverage_map=orig_rec.coverage_map)
        res = val.validate_receipt(
            carried, expected_commit_sha=cand, expected_parent_sha=par,
            commit_provider=prov, origin_receipt=orig_rec)
        self.assertFalse(res.valid)
        self.assertFalse(res.enforce_allowed)
        self.assertIn("B2_ORIGIN_EXEMPTION_CONTENT_CHANGED",
                      {i.code for i in res.issues})

        # Provider read errors report B2_ORIGIN_EXEMPTION_CHECK_ERROR with cause.
        small_val = store.ReceiptSoundnessValidator(max_blob_bytes=4)
        res_err = small_val.validate_receipt(
            carried, expected_commit_sha=cand, expected_parent_sha=par,
            commit_provider=prov, origin_receipt=orig_rec)
        err_issues = [
            i for i in res_err.issues
            if i.code == "B2_ORIGIN_EXEMPTION_CHECK_ERROR"
        ]
        self.assertEqual(len(err_issues), 1, res_err.issues)
        self.assertNotIn("B2_ORIGIN_EXEMPTION_CONTENT_CHANGED",
                         {i.code for i in res_err.issues})
        self.assertIn("4", err_issues[0].message)

    def test_enforce_requires_commit_provider_and_b2_origin_receipt(
        self,) -> None:
        val = store.ReceiptSoundnessValidator()
        par = make_oid("req_par")
        orig = make_oid("req_orig")
        cand = make_oid("req_cand")
        prov = InMemoryCommitFileProvider()
        body = "def f(x):\n    return x + 1\n"
        prov.add_commit(par, {"src/state.py": "def f(x):\n    return x\n"})
        prov.add_commit(orig, {"src/state.py": body}, parents=(par,))
        prov.add_commit(cand, {"src/state.py": body, "doc.md": "hi\n"},
                        parents=(par,))
        orig_rec = make_formal_proof_receipt(
            orig,
            parent_sha=par,
            coverage_map=ReceiptCoverageMap(dispositions={
                "src/state.py": make_file_disposition(
                    "src/state.py",
                    anchors=(make_symbol_anchor("src/state.py", "f", 1, 2),),
                ),
            }),
        )
        # Anchored direct receipt without commit_provider fails under ENFORCE.
        res_no_prov = val.validate_receipt(orig_rec,
                                           expected_commit_sha=orig,
                                           state_gate_mode="ENFORCE")
        self.assertFalse(res_no_prov.valid)
        self.assertFalse(res_no_prov.enforce_allowed)
        self.assertIn("COMMIT_PROVIDER_REQUIRED",
                      {i.code for i in res_no_prov.issues})
        # ADVISORY allows structural check while blocking enforce_allowed.
        res_adv = val.validate_receipt(orig_rec,
                                       expected_commit_sha=orig,
                                       state_gate_mode="ADVISORY")
        self.assertTrue(res_adv.valid, res_adv.issues)
        self.assertFalse(res_adv.enforce_allowed)

        # B2 receipt without origin_receipt fails under ENFORCE.
        b2_rec = store.build_carried_forward_receipt(
            orig_rec,
            candidate_commit_sha=cand,
            candidate_parent_sha=par,
            remapped_coverage_map=orig_rec.coverage_map,
        )
        res_no_orig = val.validate_receipt(b2_rec,
                                           expected_commit_sha=cand,
                                           expected_parent_sha=par,
                                           commit_provider=prov,
                                           state_gate_mode="ENFORCE")
        self.assertFalse(res_no_orig.valid)
        self.assertIn("B2_ORIGIN_RECEIPT_REQUIRED",
                      {i.code for i in res_no_orig.issues})

        # `load_verified_upload_receipt` auto-loads cached origin receipt.
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            store.save_commit_receipt(cache, b2_rec)
            _, miss_res = store.load_verified_upload_receipt(
                cache, cand, commit_provider=prov, expected_parent_sha=par)
            assert miss_res is not None
            self.assertFalse(miss_res.valid)
            self.assertIn("B2_ORIGIN_RECEIPT_REQUIRED",
                          {i.code for i in miss_res.issues})
            store.save_commit_receipt(cache, orig_rec)
            _, ok_res = store.load_verified_upload_receipt(
                cache, cand, commit_provider=prov, expected_parent_sha=par)
            assert ok_res is not None
            self.assertTrue(ok_res.valid, ok_res.issues)
            self.assertTrue(ok_res.enforce_allowed)


if __name__ == "__main__":
    unittest.main()
