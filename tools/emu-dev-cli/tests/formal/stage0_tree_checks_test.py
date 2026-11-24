#!/usr/bin/env python3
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
"""1:1 unit tests for `lib.formal.stage0_tree_checks` and helper submodules."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from pathlib import Path, PurePosixPath
import tempfile
from types import MappingProxyType
import unittest
from unittest import mock

from commands.harness import review_gate_v2 as rg
from core.architecture_validators import validate_pure_zero_io_module
from lib.commit_file_provider import (
    CommitFileProviderError,
    GitBlobCommitFileProvider,
    WORKING_TREE_REF,
    WorkingTreeFileProvider,
)
from lib.formal import (
    stage0_tree_checks as stc,
    stage0_tree_checks_candidates as stc_cand,
    stage0_tree_checks_io as stc_io,
)
from testlib.commit_provider_fakes import InMemoryCommitFileProvider as _StubCommitProvider
from testlib.git_repo import TempGitRepo


def _make_blocking(
    idx: int,
    specialist: str = "concurrency-and-safety-auditor",
    severity: str = "blocking",
    file_path: str = "a.cc",
) -> dict[str, object]:
    return {
        "specialist": specialist,
        "file": file_path,
        "line": idx + 1,
        "category": "concurrency",
        "severity": severity,
        "message": f"issue #{idx} 测试_🚀_é",
        "suggested_fix": f"fix #{idx}",
    }


class IndexedBlockingCandidateTest(unittest.TestCase):
    """Tests pure zero-I/O origin-keyed Stage 2 candidate indexing."""

    def test_candidates_module_is_pure_zero_io(self) -> None:
        path = Path(stc_cand.__file__).resolve()
        src = path.read_text(encoding="utf-8")
        self.assertEqual(
            validate_pure_zero_io_module(
                src, "src/lib/formal/stage0_tree_checks_candidates.py"),
            [],
        )

    def test_record_immutability_and_validation(self) -> None:
        raw = _make_blocking(0)
        rec = stc_cand.IndexedBlockingCandidate(
            origin_ordinal=2,
            candidate_index=0,
            finding=raw,
        )
        raw["message"] = "mutated after construction"
        self.assertEqual(rec.finding["message"], "issue #0 测试_🚀_é")
        self.assertIsInstance(rec.finding, MappingProxyType)
        with self.assertRaises(FrozenInstanceError):
            rec.candidate_index = 9  # type: ignore[misc]
        with self.assertRaises(TypeError):
            rec.finding["severity"] = "nit"  # type: ignore[index]

        prompt_entry = rec.to_prompt_dict()
        self.assertEqual(prompt_entry["candidate_index"], 0)
        self.assertEqual(prompt_entry["specialist"],
                         "concurrency-and-safety-auditor")
        self.assertEqual(prompt_entry["line"], 1)

        for bad in (-1, True, False, "0", 1.5):
            with self.assertRaises(ValueError):
                stc_cand.IndexedBlockingCandidate(
                    origin_ordinal=bad,  # type: ignore[arg-type]
                    candidate_index=0,
                    finding={})
            with self.assertRaises(ValueError):
                stc_cand.IndexedBlockingCandidate(
                    origin_ordinal=0,
                    candidate_index=bad,  # type: ignore[arg-type]
                    finding={})
        with self.assertRaises(TypeError):
            stc_cand.IndexedBlockingCandidate(
                origin_ordinal=0, candidate_index=0,
                finding=["not-a-mapping"])  # type: ignore[arg-type]

    def test_index_blocking_candidates_filters_cap_and_prioritizes(
            self) -> None:
        items: list[object] = [
            "skip-non-mapping",
            _make_blocking(0, specialist="stage0-deterministic"),
            _make_blocking(1, severity="warning"),
            _make_blocking(2, specialist="concurrency-and-safety-auditor"),
            _make_blocking(3, specialist="unicode-and-platform-auditor"),
            _make_blocking(4, specialist="state-and-invariant-auditor"),
        ]
        self.assertEqual(
            stc_cand.index_blocking_candidates(
                items,  # type: ignore[arg-type]
                max_candidates=0),
            (),
        )
        default_indexed = stc_cand.index_blocking_candidates(
            items,  # type: ignore[arg-type]
            max_candidates=2,
        )
        self.assertEqual(
            [(c.origin_ordinal, c.candidate_index) for c in default_indexed],
            [(0, 0), (1, 1)],
        )
        prioritized = stc_cand.index_blocking_candidates(
            items,  # type: ignore[arg-type]
            max_candidates=2,
            priority_key=lambda f: 0
            if f.get("specialist") == "state-and-invariant-auditor" else 1,
        )
        self.assertEqual(
            [(c.origin_ordinal, c.candidate_index, c.finding["line"])
             for c in prioritized],
            [(2, 0, 5), (0, 1, 3)],
        )
        with self.assertRaises(ValueError):
            stc_cand.index_blocking_candidates([], max_candidates=-1)
        with self.assertRaises(ValueError):
            stc_cand.index_blocking_candidates([], max_candidates=True)

    def test_legacy_collect_blocking_candidates_forbids_priority_key(
            self) -> None:
        stage1 = [_make_blocking(0), _make_blocking(1), _make_blocking(2)]
        self.assertEqual(
            len(rg.collect_blocking_candidates(stage1, max_candidates=2)), 2)
        with self.assertRaises(TypeError):
            rg.collect_blocking_candidates(  # type: ignore[call-arg]
                stage1,
                priority_key=lambda f: 0,
            )

    def test_map_verifier_decisions_rejects_duplicates_and_bools(self) -> None:
        c0 = stc_cand.IndexedBlockingCandidate(0, 0, _make_blocking(0))
        c1_dup_cand = stc_cand.IndexedBlockingCandidate(1, 0, _make_blocking(1))
        c1_dup_orig = stc_cand.IndexedBlockingCandidate(0, 1, _make_blocking(1))
        with self.assertRaises(ValueError):
            stc_cand.map_verifier_decisions_by_origin({}, (c0, c1_dup_cand))
        with self.assertRaises(ValueError):
            stc_cand.map_verifier_decisions_by_origin({}, (c0, c1_dup_orig))

        self.assertEqual(stc_cand.map_verifier_decisions_by_origin(None, (c0,)),
                         {})
        self.assertEqual(
            stc_cand.map_verifier_decisions_by_origin({"decisions": "not-list"},
                                                      (c0,)),
            {},
        )
        # False equals 0 in Python int semantics; must never match/drop c0.
        mapped_ignored = stc_cand.map_verifier_decisions_by_origin(
            {
                "decisions": [
                    "not-mapping",
                    {
                        "candidate_index": False,
                        "action": "drop"
                    },
                    {
                        "candidate_index": True,
                        "action": "drop"
                    },
                    {
                        "candidate_index": -1,
                        "action": "drop"
                    },
                    {
                        "candidate_index": "0",
                        "action": "drop"
                    },
                    {
                        "candidate_index": 99,
                        "action": "drop"
                    },
                ]
            },
            (c0,),
        )
        self.assertEqual(mapped_ignored, {})

        # Unknown and empty actions normalize conservatively to keep_blocking.
        unknown = stc_cand.map_verifier_decisions_by_origin(
            {
                "decisions": [{
                    "candidate_index": 0,
                    "action": "bogus",
                    "reason": "r"
                }]
            },
            (c0,),
        )
        self.assertEqual(unknown, {0: ("keep_blocking", "r")})

    def test_duplicate_verifier_decisions_resolve_to_strictest_action(
            self) -> None:
        c0 = stc_cand.IndexedBlockingCandidate(0, 0, _make_blocking(0))
        keep_then_drop = stc_cand.map_verifier_decisions_by_origin(
            {
                "decisions": [
                    {
                        "candidate_index": 0,
                        "action": "keep_blocking",
                        "reason": "confirmed"
                    },
                    {
                        "candidate_index": 0,
                        "action": "drop",
                        "reason": "dup"
                    },
                ]
            },
            (c0,),
        )
        self.assertEqual(keep_then_drop, {0: ("keep_blocking", "confirmed")})

        drop_then_warn = stc_cand.map_verifier_decisions_by_origin(
            {
                "decisions": [
                    {
                        "candidate_index": 0,
                        "action": "drop",
                        "reason": "fp"
                    },
                    {
                        "candidate_index": 0,
                        "action": "downgrade_warning",
                        "reason": "warn"
                    },
                ]
            },
            (c0,),
        )
        self.assertEqual(drop_then_warn, {0: ("downgrade_warning", "warn")})

        drop_then_keep = stc_cand.map_verifier_decisions_by_origin(
            {
                "decisions": [
                    {
                        "candidate_index": 0,
                        "action": "drop",
                        "reason": "fp"
                    },
                    {
                        "candidate_index": 0,
                        "action": "keep_blocking",
                        "reason": "race"
                    },
                ]
            },
            (c0,),
        )
        self.assertEqual(drop_then_keep, {0: ("keep_blocking", "race")})

    def test_explicit_empty_indexed_candidates_preserves_all_blocking(
            self) -> None:
        stage1 = [_make_blocking(0), _make_blocking(1)]
        v_drop = {"decisions": [{"candidate_index": 0, "action": "drop"}]}
        kept_flat = rg.apply_verifier_decisions([],
                                                stage1,
                                                v_drop,
                                                indexed_candidates=())
        self.assertEqual(len(kept_flat), 2)
        self.assertTrue(all(f["severity"] == "blocking" for f in kept_flat))

        outputs = [{
            "specialist": "concurrency-and-safety-auditor",
            "findings": stage1,
        }]
        kept_out = rg.apply_verifier_to_specialist_outputs(
            outputs, v_drop, indexed_candidates=())
        self.assertEqual(len(kept_out[0]["findings"]), 2)

    def test_overflow_candidates_retained_as_keep_blocking(self) -> None:
        total = rg.MAX_VERIFIER_CANDIDATES + 3
        stage1: list[object] = [_make_blocking(i) for i in range(total)]
        stage1.insert(2, "bad-entry")
        stage1.insert(0, _make_blocking(99, specialist="stage0-deterministic"))
        stage1.append(_make_blocking(100, severity="warning"))
        stage1.append(MappingProxyType(_make_blocking(101, severity="nit")))

        verifier_result = {
            "decisions": [
                {
                    "candidate_index": 0,
                    "action": "drop",
                    "reason": "fp"
                },
                {
                    "candidate_index": 1,
                    "action": "downgrade_warning",
                    "reason": "nit"
                },
                {
                    "candidate_index": 12,
                    "action": "drop",
                    "reason": "overflow"
                },
                {
                    "candidate_index": 13,
                    "action": "downgrade_warning",
                    "reason": "overflow"
                },
                {
                    "candidate_index": 14,
                    "action": "drop",
                    "reason": "overflow"
                },
            ]
        }
        stage0 = [
            MappingProxyType(
                _make_blocking(500, specialist="stage0-deterministic"))
        ]
        result = stc_cand.apply_decisions_to_findings(
            stage0,
            stage1,  # type: ignore[arg-type]
            verifier_result,
        )
        self.assertEqual(len(result), 1 + (total - 1) + 2)
        blocking_lines = [
            f["line"] for f in result if f["severity"] == "blocking" and
            f["specialist"] != "stage0-deterministic"
        ]
        self.assertEqual(blocking_lines, list(range(3, total + 1)))
        downgraded = [f for f in result if f["line"] == 2]
        self.assertEqual(downgraded[0]["severity"], "warning")

        proxy_blocking = MappingProxyType(_make_blocking(200))
        outputs = [
            MappingProxyType({
                "specialist": "stage0-deterministic",
                "findings": [_make_blocking(0)],
            }),
            {
                "specialist":
                    "concurrency-and-safety-auditor",
                "findings": [
                    "not-mapping",
                    _make_blocking(0, severity="warning"),
                    MappingProxyType(_make_blocking(1, severity="nit")),
                    *[_make_blocking(i) for i in range(total)],
                    proxy_blocking,
                ],
            },
        ]
        updated = stc_cand.apply_decisions_to_specialist_outputs(
            outputs, verifier_result)
        self.assertEqual(updated[0]["specialist"], "stage0-deterministic")
        spec_findings = updated[1]["findings"]
        self.assertEqual(
            len([f for f in spec_findings if f["severity"] == "blocking"]),
            total - 1,
        )
        self.assertEqual(updated[1]["finding_count"], len(spec_findings))

    def test_reordered_indexed_candidates_and_prompt_payload(self) -> None:
        stage1 = [
            _make_blocking(0, specialist="concurrency-and-safety-auditor"),
            _make_blocking(1, specialist="unicode-and-platform-auditor"),
            _make_blocking(2, specialist="state-and-invariant-auditor"),
        ]
        reordered = stc_cand.index_blocking_candidates(
            stage1,
            max_candidates=2,
            priority_key=lambda f: 0
            if f.get("specialist") == "state-and-invariant-auditor" else 1,
        )
        payload = stc_cand.build_verifier_candidate_payload(reordered)
        self.assertEqual(payload[0]["candidate_index"], 0)
        self.assertEqual(payload[0]["specialist"],
                         "state-and-invariant-auditor")
        self.assertEqual(payload[1]["candidate_index"], 1)
        self.assertEqual(payload[1]["specialist"],
                         "concurrency-and-safety-auditor")

        plain_payload = stc_cand.build_verifier_candidate_payload(stage1[:1])
        self.assertEqual(plain_payload[0]["candidate_index"], 0)

        prompt_from_indexed = rg.build_refutation_verifier_prompt(
            {"diff_text": ""}, reordered, "ctx")
        self.assertIn("state-and-invariant-auditor", prompt_from_indexed)
        prompt_from_dicts = rg.build_refutation_verifier_prompt(
            {"diff_text": "x" * 10}, stage1[:1], "ctx")
        self.assertIn("concurrency-and-safety-auditor", prompt_from_dicts)

        v_res = {
            "decisions": [
                {
                    "candidate_index": 0,
                    "action": "downgrade_warning",
                    "reason": "ok"
                },
                {
                    "candidate_index": 1,
                    "action": "drop",
                    "reason": "fp"
                },
            ]
        }
        res_flat = rg.apply_verifier_decisions([],
                                               stage1,
                                               v_res,
                                               indexed_candidates=reordered)
        self.assertEqual(
            [(f["line"], f["severity"]) for f in res_flat],
            [(2, "blocking"), (3, "warning")],
        )

        outputs = [
            {
                "specialist": "concurrency-and-safety-auditor",
                "findings": [stage1[0]]
            },
            {
                "specialist": "unicode-and-platform-auditor",
                "findings": [stage1[1]]
            },
            {
                "specialist": "state-and-invariant-auditor",
                "findings": [stage1[2]]
            },
        ]
        reordered_out = stc_cand.index_specialist_output_candidates(
            outputs,
            max_candidates=2,
            priority_key=lambda f: 0
            if f.get("specialist") == "state-and-invariant-auditor" else 1,
        )
        res_out = rg.apply_verifier_to_specialist_outputs(
            outputs, v_res, indexed_candidates=reordered_out)
        self.assertEqual(res_out[0]["findings"], [])
        self.assertEqual(res_out[1]["findings"][0]["severity"], "blocking")
        self.assertEqual(res_out[2]["findings"][0]["severity"], "warning")


class TreeHydrationAndSafetyTest(unittest.TestCase):
    """Tests disk & `CommitFileProvider` hydration, mounts, and symlinks."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "ws_测试_🚀_é"
        self.root.mkdir(parents=True, exist_ok=True)
        self.outside = Path(self._tmp.name) / "outside_secret"
        self.outside.mkdir(parents=True, exist_ok=True)
        (self.outside / "secret.h").write_text("SECRET_TOKEN\n",
                                               encoding="utf-8")

    def test_require_commit_sha_fail_closed_boundaries(self) -> None:
        self.assertIsNone(stc.require_commit_sha(None, None))
        stub = _StubCommitProvider({})
        self.assertEqual(stc.require_commit_sha(stub, "  HEAD  "), "HEAD")

        # Explicit commit_sha without a provider MUST fail closed with detail.
        with self.assertRaisesRegex(ValueError,
                                    r"commit_sha='abc123'.*live-disk fallback"):
            stc.require_commit_sha(None, "abc123")
        with self.assertRaisesRegex(ValueError, r"commit_sha='abc123'"):
            rg.run_deterministic_stage0({"diff_text": ""}, commit_sha="abc123")
        with self.assertRaisesRegex(ValueError, r"commit_sha='abc123'"):
            rg.build_enclosing_file_context({"diff_text": ""},
                                            commit_sha="abc123")
        with self.assertRaisesRegex(ValueError, r"must not be None"):
            stc.resolve_goldfish_prefix(None, None)  # type: ignore[arg-type]

        # Provider without valid string commit_sha MUST include `got <repr>`.
        for bad, expected in (
            (None, r"got None"),
            ("", r"got ''"),
            ("   ", r"got '   '"),
            (123, r"got 123"),
            (True, r"got True"),
        ):
            with self.assertRaisesRegex(
                    ValueError,
                    rf"non-empty string.*{expected}.*valid Git revision"):
                stc.require_commit_sha(stub, bad)  # type: ignore[arg-type]
        with self.assertRaisesRegex(ValueError, r"got 123"):
            rg.run_deterministic_stage0(
                {
                    "commit_sha": 123,
                    "diff_text": ""
                },
                commit_file_provider=stub,
            )
        with self.assertRaisesRegex(ValueError, r"got True"):
            rg.run_deterministic_stage0(
                {
                    "commit_sha": True,
                    "diff_text": ""
                },
                commit_file_provider=stub,
            )
        with self.assertRaisesRegex(ValueError, r"got None"):
            stc_io.bazel_input_exists(self.root, PurePosixPath("."), "a.cc",
                                      stub, None)
        with self.assertRaisesRegex(ValueError, r"got None"):
            stc_io.load_goldfish_headers(
                "goldfish/a.h",
                goldfish_root=self.root,
                goldfish_prefix="",
                commit_file_provider=stub,
                commit_sha=None,
                text_cache={},
            )
        with self.assertRaisesRegex(ValueError,
                                    r"goldfish_root must be provided"):
            stc_io.load_goldfish_headers(
                "goldfish/a.h",
                goldfish_root=None,
                goldfish_prefix=None,
                commit_file_provider=None,
                commit_sha=None,
                text_cache={},
            )

    def test_candidate_repo_rel_paths_validation(self) -> None:
        self.assertEqual(stc_io.candidate_repo_rel_paths("../escape.cc"), ())
        self.assertEqual(stc_io.candidate_repo_rel_paths("/etc/passwd"), ())
        cands = stc_io.candidate_repo_rel_paths(
            "hardware/generic/goldfish/emulator/net/a.cc")
        self.assertIn("emulator/net/a.cc", cands)
        self.assertIn("hardware/generic/goldfish/emulator/net/a.cc", cands)

    def test_resolve_repo_file_and_goldfish_root_symlink_containment(
            self) -> None:
        (self.root /
         "hardware/generic/goldfish/emulator/sub").mkdir(parents=True)
        nested_cc = (self.root /
                     "hardware/generic/goldfish/emulator/sub/a_测试_🚀_é.cc")
        nested_cc.write_text("int ok = 1;\n", encoding="utf-8")
        self.assertEqual(
            stc.resolve_repo_file(self.root, "emulator/sub/a_测试_🚀_é.cc"),
            nested_cc,
        )
        self.assertEqual(
            stc.resolve_goldfish_root(self.root),
            self.root / "hardware/generic/goldfish",
        )

        sub_repo = self.root / "standalone"
        (sub_repo / "emulator").mkdir(parents=True)
        direct_f = sub_repo / "emulator/main.cc"
        direct_f.write_text("int main() {}\n", encoding="utf-8")
        self.assertEqual(
            stc.resolve_repo_file(sub_repo,
                                  "hardware/generic/goldfish/emulator/main.cc"),
            direct_f,
        )
        self.assertEqual(stc.resolve_goldfish_root(sub_repo), sub_repo)

        esc_root = Path(self._tmp.name) / "esc_repo"
        esc_root.mkdir()
        (esc_root / "escape.h").symlink_to(self.outside / "secret.h")
        self.assertIsNone(stc.resolve_repo_file(esc_root, "escape.h"))
        self.assertIsNone(stc.read_repo_file_text(esc_root, "escape.h"))
        self.assertIsNone(stc.resolve_repo_file(esc_root, ".git/config"))

        outside_emu = self.outside / "emu_dir"
        outside_emu.mkdir()
        (esc_root / "emulator").symlink_to(outside_emu)
        self.assertIsNone(stc.resolve_goldfish_root(esc_root))

        # Targeted Path.resolve error isolated strictly to `loop_emu`.
        loop_repo = Path(self._tmp.name) / "loop_repo"
        loop_emu = loop_repo / "emulator"
        loop_emu.mkdir(parents=True)
        orig_resolve = Path.resolve

        def _fail_only_loop_emu(path_self: Path, *args, **kwargs):
            if path_self == loop_emu:
                raise OSError("symlink loop")
            return orig_resolve(path_self, *args, **kwargs)

        with mock.patch.object(Path, "resolve", _fail_only_loop_emu):
            self.assertIsNone(stc.resolve_goldfish_root(loop_repo))

        target_f = self.root / "unreadable.cc"
        target_f.write_text("hi\n", encoding="utf-8")
        orig_read_text = Path.read_text

        def _fail_only_unreadable(path_self: Path, *args, **kwargs):
            if path_self == target_f:
                raise OSError("EACCES")
            return orig_read_text(path_self, *args, **kwargs)

        with mock.patch.object(Path, "read_text", _fail_only_unreadable):
            self.assertIsNone(
                stc.read_repo_file_text(self.root, "unreadable.cc"))

    def test_stub_provider_containment_and_blob_too_large(self) -> None:
        stub = _StubCommitProvider(
            blobs={
                "big.cc": "x",
                "good.cc": "ok\n"
            },
            too_large_paths=frozenset({"big.cc"}),
            containment_paths=frozenset({"blocked.cc"}),
        )
        self.assertIsNone(
            stc.read_repo_file_text(self.root,
                                    ".git/config",
                                    commit_file_provider=stub,
                                    commit_sha="HEAD"))
        self.assertIsNone(
            stc.read_repo_file_text(self.root,
                                    "blocked.cc",
                                    commit_file_provider=stub,
                                    commit_sha="HEAD"))
        self.assertIsNone(
            stc.read_repo_file_text(self.root,
                                    "big.cc",
                                    commit_file_provider=stub,
                                    commit_sha="HEAD"))
        self.assertEqual(
            stc.read_repo_file_text(self.root,
                                    "good.cc",
                                    commit_file_provider=stub,
                                    commit_sha="HEAD"),
            ("good.cc", "ok\n"),
        )
        self.assertFalse(
            stc_io.bazel_input_exists(self.root, PurePosixPath("."),
                                      "blocked.cc", stub, "HEAD"))
        self.assertFalse(
            stc_io.bazel_input_exists(self.root, PurePosixPath("."), "..", None,
                                      None))
        self.assertFalse(
            stc_io.bazel_input_exists(self.root, PurePosixPath("."), "a\\b",
                                      None, None))

    def test_resolve_goldfish_prefix_empty_and_nested_trees(self) -> None:
        empty_direct = _StubCommitProvider(
            blobs={},
            empty_paths=frozenset({"emulator/include/goldfish/empty.h"}),
        )
        self.assertEqual(stc.resolve_goldfish_prefix(empty_direct, "HEAD"), "")

        empty_nested = _StubCommitProvider(
            blobs={},
            empty_paths=frozenset({
                "hardware/generic/goldfish/emulator/include/goldfish/empty.h"
            }),
        )
        self.assertEqual(
            stc.resolve_goldfish_prefix(empty_nested, "HEAD"),
            stc.GOLDFISH_SUBPROJECT_PREFIX,
        )
        self.assertIsNone(
            stc.resolve_goldfish_prefix(
                _StubCommitProvider(blobs={"README.md": "docs\n"}), "HEAD"))

        nonempty_nested = _StubCommitProvider(
            blobs={
                "hardware/generic/goldfish/emulator/libs/a/include/goldfish/a.h":
                    "void goldfish_ok();\n"
            })
        self.assertEqual(
            stc.resolve_goldfish_prefix(nonempty_nested, "HEAD"),
            stc.GOLDFISH_SUBPROJECT_PREFIX,
        )

    def test_load_goldfish_headers_provider_literal_brackets_and_wildcards(
            self) -> None:
        stub = _StubCommitProvider(
            blobs={
                "emulator/libs/a/include/goldfish/real.h":
                    "void goldfish_ok();\n",
                "emulator/libs/a/include/goldfish/a[1].h":
                    "void goldfish_lit();\n",
                "emulator/libs/a/include/goldfish/sub/file.h":
                    "int s;\n",
                "emulator/libs/a/include/goldfish/huge.h":
                    "x",
            },
            too_large_paths=frozenset(
                {"emulator/libs/a/include/goldfish/huge.h"}),
        )
        for bad_inc in (
                "goldfish/*.h",
                "goldfish/????.h",
                "goldfish/[a-z].h",
                "goldfish/sub\\file.h",
                "goldfish/../traversal.h",
        ):
            exists, loaded = stc_io.load_goldfish_headers(
                bad_inc,
                goldfish_root=None,
                goldfish_prefix="",
                commit_file_provider=stub,
                commit_sha="HEAD",
                text_cache={},
            )
            self.assertFalse(exists, msg=bad_inc)
            self.assertEqual(loaded, [], msg=bad_inc)

        exists_lit, loaded_lit = stc_io.load_goldfish_headers(
            "goldfish/a[1].h",
            goldfish_root=None,
            goldfish_prefix="",
            commit_file_provider=stub,
            commit_sha="HEAD",
            text_cache={},
        )
        self.assertTrue(exists_lit)
        self.assertEqual(loaded_lit[0][1], "void goldfish_lit();\n")

        cache: dict[str, str | None] = {}
        exists_big, loaded_big = stc_io.load_goldfish_headers(
            "goldfish/huge.h",
            goldfish_root=None,
            goldfish_prefix="",
            commit_file_provider=stub,
            commit_sha="HEAD",
            text_cache=cache,
        )
        self.assertTrue(exists_big)
        self.assertEqual(loaded_big, [])
        self.assertIsNone(cache["emulator/libs/a/include/goldfish/huge.h"])

    def test_append_companion_headers_disk_and_relative_modes(self) -> None:
        sections: list[str] = []
        stc.append_companion_headers("foo.py", None, [], sections)
        stc.append_companion_headers("foo.cc", None, [], sections)
        stc.append_companion_headers("foo.cc",
                                     None, [],
                                     sections,
                                     repo_root=self.root,
                                     resolved_rel_path="../escape.cc")
        self.assertEqual(sections, [])

        pkg = self.root / "pkg_测试_🚀_é"
        pkg.mkdir()
        cc_path = pkg / "widget.cc"
        cc_path.write_text("", encoding="utf-8")
        (pkg / "widget.hpp").write_text("\n".join(
            f"line_{i}" for i in range(250)),
                                        encoding="utf-8")
        (pkg / "alpha_type.h").write_text("struct AlphaType {};\n",
                                          encoding="utf-8")
        (pkg / "beta_type.h").symlink_to(self.outside / "secret.h")
        lines = [
            "std::unique_ptr<Widget> w;",
            "std::unique_ptr<AlphaType> a;",
            "std::unique_ptr<BetaType> b;",
        ]
        stc.append_companion_headers(
            "pkg_测试_🚀_é/widget.cc",
            None,
            lines,
            sections,
            repo_root=self.root,
            resolved_rel_path="pkg_测试_🚀_é/widget.cc",
        )
        joined = "\n".join(sections)
        self.assertIn("Paired Header `widget.hpp` (first 220 lines)", joined)
        self.assertIn("Referenced Type Header `alpha_type.h`", joined)
        self.assertNotIn("SECRET_TOKEN", joined)

        legacy_sections: list[str] = []
        stc.append_companion_headers("pkg_测试_🚀_é/widget.cc",
                                     cc_path,
                                     lines,
                                     legacy_sections,
                                     repo_root=self.root)
        self.assertEqual(legacy_sections, sections)

        bad_sections: list[str] = []
        outside_cc = self.outside / "out.cc"
        outside_cc.write_text("", encoding="utf-8")
        (self.outside / "out.h").write_text("SECRET_HDR\n", encoding="utf-8")
        stc.append_companion_headers("out.cc",
                                     outside_cc, [],
                                     bad_sections,
                                     repo_root=self.root)
        self.assertEqual(bad_sections, [])

        (pkg / "widget.h").write_text("struct Widget {};\n", encoding="utf-8")
        orig_read = Path.read_text

        def _deny_h(path_self: Path, *args, **kwargs):
            if path_self == pkg / "widget.h":
                raise OSError("EACCES")
            return orig_read(path_self, *args, **kwargs)

        err_sections: list[str] = []
        with mock.patch.object(Path, "read_text", _deny_h):
            stc.append_companion_headers("widget.cc", cc_path, [], err_sections)
        self.assertEqual(err_sections, [])

    def test_append_companion_headers_provider_oversize_stops_hpp_fallback(
            self) -> None:
        stub = _StubCommitProvider(
            blobs={
                "pkg/widget.h": "struct FromCommit {};\n",
                "pkg/widget.hpp": "struct ShouldNotFallback {};\n",
                "pkg/alpha_type.h": "struct Alpha {};\n",
                "pkg/blocked_type.h": "struct Blocked {};\n",
            },
            too_large_paths=frozenset({"pkg/widget.h"}),
            containment_paths=frozenset({"pkg/blocked_type.h"}),
        )
        invalid_sections: list[str] = []
        stc.append_companion_headers(
            "../bad.cc",
            None,
            [],
            invalid_sections,
            commit_file_provider=stub,
            commit_sha="HEAD",
        )
        stc.append_companion_headers(
            ".git/hooks/a.cc",
            None,
            [],
            invalid_sections,
            commit_file_provider=stub,
            commit_sha="HEAD",
        )
        self.assertEqual(invalid_sections, [])

        p_sections: list[str] = []
        stc.append_companion_headers(
            "pkg/widget.cc",
            None,
            ["std::unique_ptr<AlphaType> x; <BlockedType>"],
            p_sections,
            commit_file_provider=stub,
            commit_sha="HEAD",
        )
        joined = "\n".join(p_sections)
        self.assertIn("Referenced Type Header `alpha_type.h`", joined)
        self.assertNotIn("ShouldNotFallback", joined)
        self.assertNotIn("Paired Header", joined)

    def test_append_companion_headers_caps_referenced_types_and_lines(
            self) -> None:
        cap_dir = self.root / "cap_dir"
        cap_dir.mkdir()
        (cap_dir / "owner.cc").write_text("", encoding="utf-8")
        for nm in ("alpha_t", "beta_t", "gamma_t", "zeta_t"):
            (cap_dir / f"{nm}.h").write_text(
                "\n".join(f"int x{i};" for i in range(150)),
                encoding="utf-8",
            )
        sections: list[str] = []
        stc.append_companion_headers(
            "owner.cc",
            cap_dir / "owner.cc",
            ["<ZetaT> <BetaT> <AlphaT> <GammaT>"],
            sections,
            repo_root=cap_dir,
        )
        self.assertEqual(len(sections), 3)
        joined = "\n".join(sections)
        self.assertIn("alpha_t.h", joined)
        self.assertIn("beta_t.h", joined)
        self.assertIn("gamma_t.h", joined)
        self.assertNotIn("zeta_t.h", joined)
        self.assertIn("120: int x119;", joined)
        self.assertNotIn("121:", joined)


class Stage0ChecksDiskAndGitRepoTest(unittest.TestCase):
    """End-to-end checks on disk AND real multi-commit `TempGitRepo`."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)

    def _make_two_commit_goldfish_repo(self) -> tuple[TempGitRepo, str, str]:
        repo = TempGitRepo(self.base / "git_测试_🚀_é").init()
        self.addCleanup(repo.cleanup)
        repo.write_file(
            "emulator/pkg/BUILD.bazel",
            'cc_library(\n    name = "pkg",\n'
            '    srcs = ["widget.cc", "added_later.cc"],\n)\n',
        )
        repo.write_file(
            "emulator/libs/core/include/goldfish/core_测试_🚀_é.h",
            "void goldfish_v1();\n",
        )
        repo.write_file(
            "emulator/pkg/widget.h",
            "class Widget { int v1_only_测试_🚀_é = 1; };\n",
        )
        repo.write_file(
            "emulator/pkg/helper_type.h",
            "struct HelperType { int v1_ref = 1; };\n",
        )
        repo.write_file(
            "emulator/pkg/widget.cc",
            '#include "goldfish/core_测试_🚀_é.h"\n'
            "std::unique_ptr<HelperType> h;\n"
            "void go() { goldfish_v1(); }\n",
        )
        repo.git.add(["."], cwd=repo.path, check=True)
        repo.git.commit("feat: C1 snapshot\n\nBug: 1\nTest: unit",
                        cwd=repo.path,
                        check=True)
        sha_c1 = repo.head_sha()

        repo.write_file("emulator/pkg/added_later.cc", "int ok = 1;\n")
        repo.write_file(
            "emulator/libs/core/include/goldfish/core_测试_🚀_é.h",
            "void goldfish_v2();\n",
        )
        repo.write_file(
            "emulator/pkg/widget.h",
            "class Widget { int v2_only = 2; };\n",
        )
        repo.write_file(
            "emulator/pkg/helper_type.h",
            "struct HelperType { int v2_ref = 2; };\n",
        )
        repo.write_file(
            "emulator/pkg/widget.cc",
            '#include "goldfish/core_测试_🚀_é.h"\n'
            "std::unique_ptr<HelperType> h;\n"
            "void go() { goldfish_v2(); }\n",
        )
        repo.git.add(["."], cwd=repo.path, check=True)
        repo.git.commit("feat: C2 snapshot\n\nBug: 1\nTest: unit",
                        cwd=repo.path,
                        check=True)
        sha_c2 = repo.head_sha()

        # Plant dirty/broken files on live disk to prove SHA isolation.
        (repo.path / "emulator/pkg/BUILD.bazel").write_text(
            "BROKEN SYNTAX ((\n", encoding="utf-8")
        (repo.path / "emulator/pkg/widget.h").unlink()
        (repo.path /
         "emulator/libs/core/include/goldfish/core_测试_🚀_é.h").write_text(
             "", encoding="utf-8")
        return repo, sha_c1, sha_c2

    def test_bazel_stage0_disk_manifest_syntax_and_inputs(self) -> None:
        repo = self.base / "bazel_disk"
        (repo / "emulator/bin").mkdir(parents=True)
        outside = self.base / "outside.cc"
        outside.write_text("int x;\n", encoding="utf-8")

        raw_findings = stc.check_bazel_file_stage0(
            "emulator/bin/BUILD.bazel",
            [(1, "+cc_binary("), (2, '+    name = "app",')],
            repo,
        )
        self.assertEqual(len(raw_findings), 1)
        self.assertIn("cc_binary_with_manifest", raw_findings[0]["message"])

        self.assertEqual(
            stc.check_bazel_file_stage0(
                "emulator/bin/BUILD.bazel",
                [(1, "+cc_binary("), (2, "+    linkshared = True,")],
                repo,
            ),
            [],
        )

        b_path = repo / "emulator/bin/BUILD.bazel"
        b_path.write_text('cc_library(name = "broken",\n', encoding="utf-8")
        syn = stc.check_bazel_file_stage0(
            "emulator/bin/BUILD.bazel",
            [(1, '+cc_library(name = "broken",')],
            repo,
        )
        self.assertEqual(len(syn), 1)
        self.assertIn("Starlark syntax error", syn[0]["message"])

        (repo / "emulator/bin/real_测试_🚀_é.cc").write_text("", encoding="utf-8")
        (repo / "emulator/bin/escape.cc").symlink_to(outside)
        b_path.write_text(
            "cc_library(\n"
            '    name = "lib",\n'
            '    srcs = ["real_测试_🚀_é.cc", ":gen", "//a:b", "@ext//:c", '
            '"sub/x.cc", 123, "missing.cc", "escape.cc"],\n'
            '    hdrs = select({"//conditions:default": []}),\n'
            '    textual_hdrs = ["missing_inc.inc"],\n'
            ")\n",
            encoding="utf-8",
        )
        res = stc.check_bazel_file_stage0(
            "emulator/bin/BUILD.bazel",
            [(3, '+    srcs = ["real_测试_🚀_é.cc"],')],
            repo,
        )
        msgs = [f["message"] for f in res]
        self.assertEqual(len(msgs), 3, msgs)
        self.assertTrue(any("`missing.cc`" in m for m in msgs))
        self.assertTrue(any("`escape.cc`" in m for m in msgs))
        self.assertTrue(any("`missing_inc.inc`" in m for m in msgs))

    def test_bazel_stage0_root_dir_label_and_in_repo_symlink(self) -> None:
        root_repo = self.base / "root_pkg_测试_🚀_é"
        root_repo.mkdir()
        (root_repo / "BUILD.bazel").write_text(
            'cc_library(name="r", srcs=["missing.cc"])\n', encoding="utf-8")
        hits = stc.check_bazel_file_stage0("BUILD.bazel", [], root_repo)
        self.assertEqual(len(hits), 1)
        self.assertIn("root_pkg_测试_🚀_é/", hits[0]["message"])
        self.assertEqual(hits[0]["line"], 1)

        (root_repo / "real_target.cc").write_text("int ok = 1;\n",
                                                  encoding="utf-8")
        (root_repo / "safe_link.cc").symlink_to(root_repo / "real_target.cc")
        self.assertIsNotNone(stc.resolve_repo_file(root_repo, "safe_link.cc"))

    def test_cpp_stage0_disk_headers_brackets_and_symbols(self) -> None:
        repo = self.base / "cpp_disk"
        hdr_dir = repo / "emulator/libs/net/include/goldfish"
        hdr_dir.mkdir(parents=True)
        outside_hdr = self.base / "outside_hdr.h"
        outside_hdr.write_text("void goldfish_secret();\n", encoding="utf-8")

        (hdr_dir / "net_测试_🚀_é.h").write_text("void goldfish_declared();\n",
                                              encoding="utf-8")
        (hdr_dir / "a[1].h").write_text("void goldfish_bracket();\n",
                                        encoding="utf-8")
        (hdr_dir / "empty.h").write_text("", encoding="utf-8")
        (hdr_dir / "escape.h").symlink_to(outside_hdr)
        (hdr_dir / "adir.h").mkdir()

        cc_path = repo / "emulator/libs/net/client.cc"
        cc_path.write_text(
            '#include "goldfish/net_测试_🚀_é.h"\n'
            '#include "goldfish/a[1].h"\n'
            "void goldfish_local() {}\n"
            "int run() {\n"
            "  goldfish_declared();\n"
            "  goldfish_bracket();\n"
            "  goldfish_local();\n"
            "  return (int)goldfish_undeclared();\n"
            "}\n",
            encoding="utf-8",
        )
        entries = [
            (1, "+// std::ifstream comment ignored"),
            (2, '+  std::ifstream bad("测试_🚀_é");'),
            (3, '+#include "goldfish/net_测试_🚀_é.h"'),
            (4, '+#include "goldfish/a[1].h"'),
            (5, '+#include "goldfish/empty.h"'),
            (6, '+#include "goldfish/escape.h"'),
            (7, '+#include "goldfish/../traversal.h"'),
            (8, '+#include "goldfish/*.h"'),
            (9, '+#include "goldfish/sub\\file.h"'),
            (10, "+// goldfish_commented();"),
            (11, "+  goldfish_declared();"),
            (12, "+  goldfish_bracket();"),
            (13, "+  goldfish_local();"),
            (14, "+  goldfish_undeclared();"),
        ]
        res = stc.check_cpp_file_stage0("emulator/libs/net/client.cc", entries,
                                        repo)
        msgs = [f["message"] for f in res]
        self.assertTrue(any("std::ifstream" in m for m in msgs), msgs)
        self.assertTrue(any("goldfish/empty.h" in m for m in msgs), msgs)
        self.assertTrue(any("goldfish/escape.h" in m for m in msgs), msgs)
        self.assertTrue(any("goldfish/../traversal.h" in m for m in msgs), msgs)
        self.assertTrue(any("goldfish/*.h" in m for m in msgs), msgs)
        self.assertTrue(any("goldfish/sub\\file.h" in m for m in msgs), msgs)
        self.assertTrue(any("goldfish_undeclared" in m for m in msgs), msgs)
        self.assertFalse(any("a[1].h" in m for m in msgs), msgs)
        self.assertFalse(any("goldfish_declared" in m for m in msgs), msgs)
        self.assertFalse(any("goldfish_bracket" in m for m in msgs), msgs)
        self.assertFalse(any("goldfish_local" in m for m in msgs), msgs)
        self.assertFalse(any("goldfish_commented" in m for m in msgs), msgs)

        plain_repo = self.base / "plain_repo"
        plain_repo.mkdir()
        self.assertEqual(
            stc.check_cpp_file_stage0("foo_test.cc",
                                      [(1, '+std::ofstream f("x");')],
                                      plain_repo),
            [],
        )

        # Unreadable disk header handles OSError cleanly without crashing.
        target_hdr = hdr_dir / "net_测试_🚀_é.h"
        orig_read = Path.read_text

        def _deny_hdr(path_self: Path, *args, **kwargs):
            if path_self == target_hdr:
                raise OSError("EIO")
            return orig_read(path_self, *args, **kwargs)

        with mock.patch.object(Path, "read_text", _deny_hdr):
            found, loaded = stc_io.load_goldfish_headers(
                "goldfish/net_测试_🚀_é.h",
                goldfish_root=repo,
                goldfish_prefix=None,
                commit_file_provider=None,
                commit_sha=None,
                text_cache={},
            )
            self.assertTrue(found)
            self.assertEqual(loaded, [])

    def test_cpp_stage0_skips_symbol_check_on_unreadable_header_or_tu(
            self) -> None:
        stub_big_hdr = _StubCommitProvider(
            blobs={
                "emulator/libs/a/include/goldfish/small.h":
                    "void goldfish_small();\n",
                "emulator/libs/a/include/goldfish/huge.h":
                    "x",
                "emulator/pkg/c.cc": ('#include "goldfish/small.h"\n'
                                      '#include "goldfish/huge.h"\n'
                                      "void f() { return; }\n"),
            },
            too_large_paths=frozenset(
                {"emulator/libs/a/include/goldfish/huge.h"}),
        )
        self.assertEqual(
            stc.check_cpp_file_stage0(
                "emulator/pkg/c.cc",
                [
                    (1, '+#include "goldfish/small.h"'),
                    (2, '+#include "goldfish/huge.h"'),
                    (3, "+  goldfish_from_huge();"),
                ],
                self.base,
                commit_file_provider=stub_big_hdr,
                commit_sha="HEAD",
            ),
            [],
        )

        stub_big_tu = _StubCommitProvider(
            blobs={
                "emulator/libs/a/include/goldfish/small.h":
                    "void goldfish_small();\n",
                "emulator/pkg/big.cc":
                    "x",
            },
            too_large_paths=frozenset({"emulator/pkg/big.cc"}),
        )
        self.assertEqual(
            stc.check_cpp_file_stage0(
                "emulator/pkg/big.cc",
                [
                    (1, '+#include "goldfish/small.h"'),
                    (2, "+  goldfish_local_in_big_tu();"),
                ],
                self.base,
                commit_file_provider=stub_big_tu,
                commit_sha="HEAD",
            ),
            [],
        )

    def test_cpp_stage0_provider_skips_non_goldfish_and_flags_empty_only(
            self) -> None:
        plain_stub = _StubCommitProvider(blobs={"app.cc": "int ok = 1;\n"})
        plain_findings = stc.check_cpp_file_stage0(
            "app.cc",
            [
                (1, '+#include "goldfish/missing.h"'),
                (2, '+std::ifstream f("测试_🚀_é");'),
            ],
            self.base,
            commit_file_provider=plain_stub,
            commit_sha="HEAD",
        )
        self.assertEqual(len(plain_findings), 1)
        self.assertEqual(plain_findings[0]["category"], "unicode")

        empty_only_stub = _StubCommitProvider(
            blobs={},
            empty_paths=frozenset({"emulator/include/goldfish/empty.h"}),
        )
        empty_findings = stc.check_cpp_file_stage0(
            "main.cc",
            [(1, '+#include "goldfish/empty.h"')],
            self.base,
            commit_file_provider=empty_only_stub,
            commit_sha="HEAD",
        )
        self.assertEqual(len(empty_findings), 1)
        self.assertIn("goldfish/empty.h", empty_findings[0]["message"])

    def test_mid_stack_git_provider_bazel_and_cpp_isolation(self) -> None:
        repo, sha_c1, sha_c2 = self._make_two_commit_goldfish_repo()
        provider = GitBlobCommitFileProvider(repo.path)

        c1_bazel = stc.check_bazel_file_stage0(
            "emulator/pkg/BUILD.bazel",
            [(3, '+    srcs = ["widget.cc", "added_later.cc"],')],
            repo.path,
            commit_file_provider=provider,
            commit_sha=sha_c1,
        )
        self.assertEqual(len(c1_bazel), 1)
        self.assertIn("`added_later.cc`", c1_bazel[0]["message"])

        c2_bazel = stc.check_bazel_file_stage0(
            "emulator/pkg/BUILD.bazel",
            [(3, '+    srcs = ["widget.cc", "added_later.cc"],')],
            repo.path,
            commit_file_provider=provider,
            commit_sha=sha_c2,
        )
        self.assertEqual(c2_bazel, [])

        self.assertEqual(
            stc.check_cpp_file_stage0(
                "emulator/pkg/widget.cc",
                [
                    (1, '+#include "goldfish/core_测试_🚀_é.h"'),
                    (3, "+void go() { goldfish_v1(); }"),
                ],
                repo.path,
                commit_file_provider=provider,
                commit_sha=sha_c1,
            ),
            [],
        )
        c1_bad_sym = stc.check_cpp_file_stage0(
            "emulator/pkg/widget.cc",
            [(3, "+void go() { goldfish_v2(); }")],
            repo.path,
            commit_file_provider=provider,
            commit_sha=sha_c1,
        )
        self.assertEqual(len(c1_bad_sym), 1)
        self.assertIn("goldfish_v2", c1_bad_sym[0]["message"])

        c2_bad_sym = stc.check_cpp_file_stage0(
            "emulator/pkg/widget.cc",
            [
                (1, '+#include "goldfish/core_测试_🚀_é.h"'),
                (3, "+void go() { goldfish_v1(); }"),
            ],
            repo.path,
            commit_file_provider=provider,
            commit_sha=sha_c2,
        )
        self.assertEqual(len(c2_bad_sym), 1)
        self.assertIn("goldfish_v1", c2_bad_sym[0]["message"])

    def test_mid_stack_review_gate_v2_hydration_and_worktree_provider(
            self) -> None:
        repo, sha_c1, _ = self._make_two_commit_goldfish_repo()
        provider = GitBlobCommitFileProvider(repo.path)
        diff_c1 = ("--- a/emulator/pkg/BUILD.bazel\n"
                   "+++ b/emulator/pkg/BUILD.bazel\n"
                   "@@ -1,3 +1,3 @@\n"
                   ' cc_library(\n     name = "pkg",\n'
                   '+    srcs = ["widget.cc", "added_later.cc"],\n )\n'
                   "--- a/emulator/pkg/widget.cc\n"
                   "+++ b/emulator/pkg/widget.cc\n"
                   "@@ -1,3 +1,3 @@\n"
                   "+void go() { goldfish_v1(); }\n")
        manifest_c1 = {
            "repo_dir": str(repo.path),
            "current_revision": sha_c1,
            "commit_message": "feat: C1\n\nBug: 1\nTest: unit\n",
            "diff_text": diff_c1,
            "changed_lines_by_file": {
                "emulator/pkg/BUILD.bazel": [3]
            },
        }
        tier_c1 = rg.classify_review_risk_tier(manifest_c1,
                                               commit_file_provider=provider)
        self.assertEqual(tier_c1["risk_tier"], "stage0_blocked")
        self.assertEqual(tier_c1["stage0_blocking_count"], 1)

        enclosing_c1 = rg.build_enclosing_file_context(
            manifest_c1, commit_file_provider=provider, commit_sha=sha_c1)
        self.assertIn("v1_only_测试_🚀_é", enclosing_c1)
        self.assertIn("v1_ref", enclosing_c1)
        self.assertNotIn("v2_only", enclosing_c1)

        with self.assertRaises(ValueError):
            rg.run_deterministic_stage0(
                {
                    "repo_dir": str(repo.path),
                    "diff_text": ""
                },
                commit_file_provider=provider,
            )
        with self.assertRaises(ValueError):
            rg.build_enclosing_file_context(
                {
                    "repo_dir": str(repo.path),
                    "diff_text": ""
                },
                commit_file_provider=provider,
                commit_sha="  ",
            )

        wt_provider = WorkingTreeFileProvider(repo.path)
        wt_cpp = stc.check_cpp_file_stage0(
            "emulator/pkg/widget.cc",
            [(1, '+#include "goldfish/core_测试_🚀_é.h"')],
            repo.path,
            commit_file_provider=wt_provider,
            commit_sha=WORKING_TREE_REF,
        )
        self.assertEqual(len(wt_cpp), 1)
        self.assertIn("missing or empty header", wt_cpp[0]["message"])

        missing_ctx = rg.build_enclosing_file_context(
            {
                "repo_dir":
                    str(repo.path),
                "current_revision":
                    sha_c1,
                "diff_text":
                    ("--- a/no_such.cc\n+++ b/no_such.cc\n@@ -1 +1 @@\n+x\n"),
            },
            commit_file_provider=provider,
        )
        self.assertEqual(missing_ctx, "(enclosing file context unavailable)")

    def test_superproject_nested_goldfish_and_aemu_mounts(self) -> None:
        with TempGitRepo(self.base / "super_gf") as srepo:
            srepo.write_file(
                "hardware/generic/goldfish/emulator/libs/u/include/goldfish/u.h",
                "void goldfish_nested_ok();\n",
            )
            srepo.write_file(
                "hardware/generic/goldfish/emulator/libs/u/u.cc",
                '#include "goldfish/u.h"\nvoid f() { goldfish_nested_ok(); }\n',
            )
            srepo.write_file(
                "hardware/google/aemu/base/BUILD",
                'cc_library(name="b", srcs=["b.cc"])\n',
            )
            srepo.write_file("hardware/google/aemu/base/b.cc", "int b;\n")
            srepo.git.add(["."], cwd=srepo.path, check=True)
            srepo.git.commit("feat: super\n\nBug: 1\nTest: unit",
                             cwd=srepo.path,
                             check=True)
            sha = srepo.head_sha()
            prov = GitBlobCommitFileProvider(srepo.path)
            self.assertEqual(
                stc.check_cpp_file_stage0(
                    "emulator/libs/u/u.cc",
                    [
                        (1, '+#include "goldfish/u.h"'),
                        (2, "+  goldfish_nested_ok();"),
                    ],
                    srepo.path,
                    commit_file_provider=prov,
                    commit_sha=sha,
                ),
                [],
            )
            self.assertEqual(
                stc.check_bazel_file_stage0(
                    "base/BUILD",
                    [(1, '+cc_library(name="b", srcs=["b.cc"])')],
                    srepo.path,
                    commit_file_provider=prov,
                    commit_sha=sha,
                ),
                [],
            )

    def test_cpp_stage0_deduplicates_goldfish_include_lookups(self) -> None:
        stub = _StubCommitProvider(
            blobs={
                "emulator/libs/core/include/goldfish/dup.h":
                    "void goldfish_dup_ok();\n",
                "emulator/pkg/c.cc": ('#include "goldfish/dup.h"\n'
                                      '#include "goldfish/dup.h"\n'
                                      "void go() { goldfish_dup_ok(); }\n"),
            })
        findings = stc.check_cpp_file_stage0(
            "emulator/pkg/c.cc",
            [
                (1, '+#include "goldfish/dup.h"'),
                (2, '+#include "goldfish/dup.h"'),
                (3, "+void go() { goldfish_dup_ok(); }"),
            ],
            self.base,
            commit_file_provider=stub,
            commit_sha="HEAD",
        )
        self.assertEqual(findings, [])
        include_globs = [
            p for p in stub.glob_calls if p == "emulator/**/include/**"
        ]
        # Looked up once across both duplicate added lines and the full TU.
        self.assertEqual(len(include_globs), 1)

    def test_worktree_read_error_degrades_and_other_errors_propagate(
            self) -> None:
        with TempGitRepo(self.base / "wt_err_repo") as repo:
            repo.write_file(
                "emulator/libs/core/include/goldfish/core.h",
                "void goldfish_ok();\n",
            )
            repo.write_file("emulator/pkg/widget.h", "struct W {};\n")
            repo.write_file("emulator/pkg/widget.hpp", "struct Alt {};\n")
            repo.write_file(
                "emulator/pkg/widget.cc",
                '#include "goldfish/core.h"\nvoid f() { goldfish_ok(); }\n',
            )
            repo.write_file("emulator/pkg/blocked.cc", "int x = 1;\n")
            wt_provider = WorkingTreeFileProvider(repo.path)

            unreadable_paths = {
                (repo.path / "emulator/pkg/blocked.cc").resolve(),
                (repo.path /
                 "emulator/libs/core/include/goldfish/core.h").resolve(),
                (repo.path / "emulator/pkg/widget.h").resolve(),
            }
            orig_open = Path.open

            def _deny_target_open(path_self: Path, *args, **kwargs):
                if path_self.resolve(strict=False) in unreadable_paths:
                    raise PermissionError(f"denied: {path_self}")
                return orig_open(path_self, *args, **kwargs)

            with mock.patch.object(Path, "open", _deny_target_open):
                self.assertIsNone(
                    stc.read_repo_file_text(
                        repo.path,
                        "emulator/pkg/blocked.cc",
                        commit_file_provider=wt_provider,
                        commit_sha=WORKING_TREE_REF,
                    ))
                hdr_cache: dict[str, str | None] = {}
                found, loaded = stc_io.load_goldfish_headers(
                    "goldfish/core.h",
                    goldfish_root=None,
                    goldfish_prefix="",
                    commit_file_provider=wt_provider,
                    commit_sha=WORKING_TREE_REF,
                    text_cache=hdr_cache,
                )
                self.assertTrue(found)
                self.assertEqual(loaded, [])
                self.assertIsNone(
                    hdr_cache["emulator/libs/core/include/goldfish/core.h"])
                sections: list[str] = []
                stc.append_companion_headers(
                    "emulator/pkg/widget.cc",
                    None,
                    [],
                    sections,
                    commit_file_provider=wt_provider,
                    commit_sha=WORKING_TREE_REF,
                )
                self.assertEqual(sections, [])
                self.assertEqual(
                    stc.check_cpp_file_stage0(
                        "emulator/pkg/widget.cc",
                        [
                            (1, '+#include "goldfish/core.h"'),
                            (2, "+  goldfish_ok();"),
                        ],
                        repo.path,
                        commit_file_provider=wt_provider,
                        commit_sha=WORKING_TREE_REF,
                    ),
                    [],
                )

        # Fatal provider error codes MUST re-raise fail-closed at all 3 sites.
        fatal_stub = _StubCommitProvider(
            blobs={
                "pkg/a.cc": "x",
                "emulator/libs/core/include/goldfish/t.h": "x",
                "pkg/widget.h": "x",
            },
            error_codes={
                "pkg/a.cc": "CAT_FILE_TIMEOUT",
                "emulator/libs/core/include/goldfish/t.h": "LS_TREE_FAILED",
                "pkg/widget.h": "COMMIT_NOT_FOUND",
            },
        )
        with self.assertRaises(CommitFileProviderError) as ctx_file:
            stc.read_repo_file_text(self.base,
                                    "pkg/a.cc",
                                    commit_file_provider=fatal_stub,
                                    commit_sha="HEAD")
        self.assertEqual(ctx_file.exception.error_code, "CAT_FILE_TIMEOUT")

        with self.assertRaises(CommitFileProviderError) as ctx_hdr:
            stc_io.load_goldfish_headers(
                "goldfish/t.h",
                goldfish_root=None,
                goldfish_prefix="",
                commit_file_provider=fatal_stub,
                commit_sha="HEAD",
                text_cache={},
            )
        self.assertEqual(ctx_hdr.exception.error_code, "LS_TREE_FAILED")

        with self.assertRaises(CommitFileProviderError) as ctx_comp:
            stc.append_companion_headers(
                "pkg/widget.cc",
                None,
                [],
                [],
                commit_file_provider=fatal_stub,
                commit_sha="HEAD",
            )
        self.assertEqual(ctx_comp.exception.error_code, "COMMIT_NOT_FOUND")

    def test_map_verifier_decisions_defaults_fail_closed_for_pre_existing(
        self,
    ) -> None:
        c0 = stc_cand.IndexedBlockingCandidate(0, 0, _make_blocking(0))
        payload = {
            "decisions": [{
                "candidate_index": 0,
                "action": "downgrade_pre_existing",
                "reason": "unverified",
            }]
        }
        # Direct callers fail closed to `keep_blocking` by default.
        self.assertEqual(
            stc_cand.map_verifier_decisions_by_origin(payload, (c0,)),
            {0: ("keep_blocking", "unverified")},
        )
        # Explicit pre_existing_verifier approves when returning True.
        self.assertEqual(
            stc_cand.map_verifier_decisions_by_origin(
                payload,
                (c0,),
                pre_existing_verifier=lambda _f, _i: True,
            ),
            {0: ("downgrade_pre_existing", "unverified")},
        )
        # Explicit opt-out (`verify_pre_existing=False`) preserves raw action.
        self.assertEqual(
            stc_cand.map_verifier_decisions_by_origin(
                payload,
                (c0,),
                verify_pre_existing=False,
            ),
            {0: ("downgrade_pre_existing", "unverified")},
        )

    def test_downgrade_pre_existing_duplicate_strictness_order(self) -> None:
        c0 = stc_cand.IndexedBlockingCandidate(0, 0, _make_blocking(0))
        drop_vs_pre = stc_cand.map_verifier_decisions_by_origin(
            {
                "decisions": [
                    {"candidate_index": 0, "action": "drop", "reason": "fp"},
                    {
                        "candidate_index": 0,
                        "action": "downgrade_pre_existing",
                        "reason": "old",
                    },
                ]
            },
            (c0,),
            pre_existing_verifier=lambda _f, _i: True,
        )
        self.assertEqual(drop_vs_pre, {0: ("downgrade_pre_existing", "old")})

        pre_vs_warn = stc_cand.map_verifier_decisions_by_origin(
            {
                "decisions": [
                    {
                        "candidate_index": 0,
                        "action": "downgrade_pre_existing",
                        "reason": "old",
                    },
                    {
                        "candidate_index": 0,
                        "action": "downgrade_warning",
                        "reason": "warn",
                    },
                ]
            },
            (c0,),
            pre_existing_verifier=lambda _f, _i: True,
        )
        self.assertEqual(pre_vs_warn, {0: ("downgrade_warning", "warn")})

    def test_apply_decisions_with_counts_returns_fresh_stage2_counts(
        self,
    ) -> None:
        stage1 = [_make_blocking(0), _make_blocking(1), _make_blocking(2)]
        verdict = {
            "decisions": [
                {
                    "candidate_index": 0,
                    "action": "downgrade_pre_existing",
                    "reason": "unverified",
                },
                {
                    "candidate_index": 0,
                    "action": "downgrade_warning",
                    "reason": "warn",
                },
                {
                    "candidate_index": 1,
                    "action": "downgrade_pre_existing",
                    "reason": "verified",
                },
            ]
        }
        out, counts = stc_cand.apply_decisions_to_findings_with_counts(
            [],
            stage1,
            verdict,
            max_candidates=2,
            pre_existing_verifier=lambda finding, _i: finding.get("line") == 2,
        )
        self.assertEqual(out[0]["severity"], "blocking")
        self.assertEqual(out[1]["severity"], "warning")
        self.assertTrue(out[1]["pre_existing"])
        self.assertEqual(out[2]["severity"], "blocking")
        self.assertEqual(
            counts,
            {
                "stage2_kept_blocking": 2,
                "stage2_downgraded_warning": 0,
                "stage2_downgraded_pre_existing": 1,
                "stage2_dropped": 0,
            },
        )
        # Specialist output variant returns matching counts without mutating caller dicts.
        outs, spec_counts = stc_cand.apply_decisions_to_specialist_outputs_with_counts(
            [{"specialist": "concurrency-and-safety-auditor", "findings": stage1}],
            verdict,
            max_candidates=2,
            pre_existing_verifier=lambda finding, _i: finding.get("line") == 2,
        )
        self.assertEqual(spec_counts, counts)
        self.assertEqual(outs[0]["findings"][1]["severity"], "warning")
        self.assertTrue(outs[0]["findings"][1]["pre_existing"])

    def test_read_commit_pre_post_texts_handles_pre_and_post_errors(
        self,
    ) -> None:
        pre_err_stub = _StubCommitProvider(
            blobs={"a.cc": "post;\n"},
            pre_error_codes={"a.cc": "SHALLOW_HISTORY_BOUNDARY"},
        )
        self.assertEqual(
            stc_io.read_commit_pre_post_texts(pre_err_stub, "HEAD", "a.cc", "a.cc"),
            (False, None, None),
        )
        post_err_stub = _StubCommitProvider(
            blobs={},
            pre_blobs={"a.cc": "int old = 1;\n"},
            error_codes={"a.cc": "CAT_FILE_TIMEOUT"},
        )
        self.assertEqual(
            stc_io.read_commit_pre_post_texts(post_err_stub, "HEAD", "a.cc", "a.cc"),
            (False, None, None),
        )
        deleted_stub = _StubCommitProvider(
            blobs={},
            pre_blobs={"gone.cc": "void old() {}\n"},
        )
        self.assertEqual(
            stc_io.read_commit_pre_post_texts(deleted_stub, "HEAD", "gone.cc", "gone.cc"),
            (True, "void old() {}\n", None),
        )
        happy_stub = _StubCommitProvider(
            blobs={"new.cc": "int x = 2;\n"},
            pre_blobs={"old.cc": "int x = 1;\n"},
        )
        self.assertEqual(
            stc_io.read_commit_pre_post_texts(happy_stub, "HEAD", "old.cc", "new.cc"),
            (True, "int x = 1;\n", "int x = 2;\n"),
        )
        # Re-exported through the public `stage0_tree_checks` facade.
        self.assertIs(stc.read_commit_pre_post_texts, stc_io.read_commit_pre_post_texts)
        # Correlated mount-prefix lookup: deleting subproject file must NOT read
        # an unrelated root file with the same suffix.
        sub_del_stub = _StubCommitProvider(
            blobs={"foo.cc": "root_file();\n"},
            pre_blobs={
                "hardware/generic/goldfish/foo.cc": "sub_old();\n",
                "foo.cc": "root_file();\n",
            },
        )
        self.assertEqual(
            stc.read_commit_pre_post_texts(
                sub_del_stub,
                "HEAD",
                "hardware/generic/goldfish/foo.cc",
                "hardware/generic/goldfish/foo.cc",
            ),
            (True, "sub_old();\n", None),
        )
        # Conversely, unprefixed diff inside prefixed repo probes only prefixed post.
        add_prefix_stub = _StubCommitProvider(
            blobs={"foo.cc": "unrelated_root();\n"},
            pre_blobs={"hardware/generic/goldfish/foo.cc": "sub_old();\n"},
        )
        self.assertEqual(
            stc.read_commit_pre_post_texts(add_prefix_stub, "HEAD", "foo.cc", "foo.cc"),
            (True, "sub_old();\n", None),
        )
        # Cross-mount rename and path-escape post_rel_path MUST fail closed
        # (`(False, None, None)`), not look like a whole-file deletion.
        strip_stub = _StubCommitProvider(
            blobs={},
            pre_blobs={"old.cc": "int x = 1;\n"},
        )
        self.assertEqual(
            stc_io.read_commit_pre_post_texts(
                strip_stub,
                "HEAD",
                "hardware/generic/goldfish/old.cc",
                "other/new.cc",
            ),
            (False, None, None),
        )
        self.assertEqual(
            stc_io.read_commit_pre_post_texts(
                strip_stub, "HEAD", "old.cc", "../escape.cc"
            ),
            (False, None, None),
        )

    def test_apply_decisions_strips_spoofed_pre_existing_on_warning_and_blocking(
        self,
    ) -> None:
        spoofed_warn = {
            "specialist": "concurrency-and-safety-auditor",
            "file": "a.cc",
            "line": 3,
            "category": "concurrency",
            "severity": "warning",
            "pre_existing": True,
            "message": "stage1 spoofed warning",
            "suggested_fix": "fix",
        }
        spoofed_nit = {
            "specialist": "concurrency-and-safety-auditor",
            "file": "a.cc",
            "line": 4,
            "category": "concurrency",
            "severity": "nit",
            "pre_existing": True,
            "message": "stage1 spoofed nit",
            "suggested_fix": "fix",
        }
        spoofed = [
            {
                "specialist": "concurrency-and-safety-auditor",
                "file": "a.cc",
                "line": 1,
                "category": "concurrency",
                "severity": "blocking",
                "pre_existing": True,
                "message": "downgraded style",
                "suggested_fix": "fix",
            },
            {
                "specialist": "concurrency-and-safety-auditor",
                "file": "a.cc",
                "line": 2,
                "category": "concurrency",
                "severity": "blocking",
                "pre_existing": True,
                "message": "kept blocking",
                "suggested_fix": "fix",
            },
            spoofed_warn,
            spoofed_nit,
        ]
        verdict = {
            "decisions": [
                {"candidate_index": 0, "action": "downgrade_warning", "reason": "style"},
                {"candidate_index": 1, "action": "keep_blocking", "reason": "real"},
            ]
        }
        resolved = stc_cand.apply_decisions_to_findings([], spoofed, verdict)
        self.assertEqual(resolved[0]["severity"], "warning")
        self.assertNotIn("pre_existing", resolved[0])
        self.assertEqual(resolved[1]["severity"], "blocking")
        self.assertNotIn("pre_existing", resolved[1])
        self.assertEqual(resolved[2]["severity"], "warning")
        self.assertNotIn("pre_existing", resolved[2])
        self.assertIsNot(resolved[2], spoofed_warn)
        self.assertEqual(resolved[3]["severity"], "nit")
        self.assertNotIn("pre_existing", resolved[3])
        self.assertIsNot(resolved[3], spoofed_nit)
        # Original caller dicts must remain untouched (no in-place mutation).
        self.assertTrue(spoofed_warn["pre_existing"])
        self.assertTrue(spoofed_nit["pre_existing"])

        outputs = [{
            "specialist": "concurrency-and-safety-auditor",
            "findings": spoofed,
        }]
        resolved_out = stc_cand.apply_decisions_to_specialist_outputs(
            outputs, verdict)
        out_findings = resolved_out[0]["findings"]
        self.assertEqual(len(out_findings), 4)
        for item in out_findings:
            self.assertNotIn("pre_existing", item)
        self.assertIsNot(out_findings[2], spoofed_warn)
        self.assertIsNot(out_findings[3], spoofed_nit)
        self.assertTrue(spoofed_warn["pre_existing"])

    def test_bazel_syntax_error_emits_stable_code(self) -> None:
        repo = self.base / "bazel_code"
        repo.mkdir()
        (repo / "BUILD.bazel").write_text('cc_library(name = "bad",\n', encoding="utf-8")
        findings = stc.check_bazel_file_stage0(
            "BUILD.bazel", [(1, '+cc_library(name = "bad",')], repo
        )
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].get("code"), stc.BAZEL_SYNTAX_ERROR_CODE)

    def test_read_commit_pre_post_texts_rejects_escapes_and_cross_mount(self) -> None:
        prov = _StubCommitProvider(
            blobs={
                "hardware/generic/goldfish/old.cc": "int x = 1;\n",
                ".git/config": "secret\n",
            },
            pre_blobs={
                "hardware/generic/goldfish/old.cc": "int x = 0;\n",
                "blank.cc": "   \n",
                "real.cc": "int ok = 1;\n",
            },
        )
        self.assertEqual(
            stc_io.read_commit_pre_post_texts(prov, "HEAD", "../escape.cc", "old.cc"),
            (False, None, None),
        )
        self.assertEqual(
            stc_io.read_commit_pre_post_texts(prov, "HEAD", ".git/config", "old.cc"),
            (False, None, None),
        )
        self.assertEqual(
            stc_io.read_commit_pre_post_texts(
                prov, "HEAD", "old.cc", "hardware/google/aemu/new.cc"
            ),
            (False, None, None),
        )
        # `.git` and escaping post_rel_path must fail closed both when pre_text
        # is populated AND when pre_text is missing or whitespace-only.
        for pre_p in ("real.cc", "blank.cc", "missing.cc"):
            for bad_post in (
                ".git/config",
                ".GIT/HEAD",
                "sub/.git/config",
                "hardware/generic/goldfish/.git/config",
                "../escape.cc",
            ):
                self.assertEqual(
                    stc_io.read_commit_pre_post_texts(prov, "HEAD", pre_p, bad_post),
                    (False, None, None),
                    msg=f"pre={pre_p!r} post={bad_post!r}",
                )
        self.assertIsNone(
            stc_io._apply_mount_transform(".git/config", "direct", "")
        )
        self.assertIsNone(
            stc_io._apply_mount_transform(
                "hardware/generic/goldfish/.GIT/config",
                "strip",
                "hardware/generic/goldfish/",
            )
        )
        # Ambiguous unprefixed pre_rel_path across both mount prefixes fails closed.
        ambig = _StubCommitProvider(
            pre_blobs={
                "hardware/generic/goldfish/dup.cc": "int a = 1;\n",
                "hardware/google/aemu/dup.cc": "int b = 1;\n",
            },
        )
        self.assertEqual(
            stc_io.read_commit_pre_post_texts(ambig, "HEAD", "dup.cc", "dup.cc"),
            (False, None, None),
        )
        # Newly added mounted file must not strip and alias unrelated root blob.
        added_mount = _StubCommitProvider(
            blobs={
                "guard.cc": "legacy();\n",
                "hardware/google/aemu/guard.cc": "legacy();\n",
            },
            pre_blobs={"guard.cc": "legacy();\n"},
        )
        self.assertEqual(
            stc_io.read_commit_pre_post_texts(
                added_mount,
                "HEAD",
                "hardware/google/aemu/guard.cc",
                "hardware/google/aemu/guard.cc",
            ),
            (True, None, None),
        )

    def test_read_commit_pre_post_texts_with_real_git_provider_and_unicode(
        self,
    ) -> None:
        unicode_rel = "dir_中文/täst_🚀.cc"
        with TempGitRepo(self.base / "git_pre_post_中文") as repo:
            repo.write_file(unicode_rel, "int v = 1;\n")
            repo.write_file("blank.cc", "  \n")
            repo.git.add([unicode_rel, "blank.cc"], cwd=repo.path, check=True)
            repo.git.commit("chore: seed unicode\n", cwd=repo.path, check=True)
            repo.write_file(unicode_rel, "int v = 2;\n")
            repo.git.add([unicode_rel], cwd=repo.path, check=True)
            repo.git.commit("feat: edit unicode\n", cwd=repo.path, check=True)
            head = repo.head_sha()
            provider = GitBlobCommitFileProvider(repo.path)
            self.assertEqual(
                stc_io.read_commit_pre_post_texts(
                    provider, head, unicode_rel, unicode_rel
                ),
                (True, "int v = 1;\n", "int v = 2;\n"),
            )
            # `.git/config` post path MUST return (False, None, None), not look deleted.
            self.assertEqual(
                stc_io.read_commit_pre_post_texts(
                    provider, head, unicode_rel, ".git/config"
                ),
                (False, None, None),
            )
            self.assertEqual(
                stc_io.read_commit_pre_post_texts(
                    provider, head, "blank.cc", "../escape.cc"
                ),
                (False, None, None),
            )
            self.assertEqual(
                stc_io.read_commit_pre_post_texts(
                    provider, head, "missing.cc", ".git/config"
                ),
                (False, None, None),
            )


if __name__ == "__main__":
    unittest.main()
