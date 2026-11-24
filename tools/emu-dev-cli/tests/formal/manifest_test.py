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
"""Tests for `lib.formal.manifest` and `lib.formal.spec_hygiene`."""

from __future__ import annotations

import ast
from collections import deque
from dataclasses import FrozenInstanceError
import os
from pathlib import Path
import posixpath
import re
import unittest

import yaml

from core import architecture_policies as ap
from core.architecture_ast import CanonicalModuleResolver, analyze_python_source
from core.architecture_eval import (
    extract_literal_ratchet_spec,
    extract_module_policy_markers,
)
from core.architecture_validators import validate_pure_zero_io_module
from lib.commit_file_provider import (
    BlobTooLargeError,
    CommitFileProvider,
    CommitFileProviderError,
    EncodingErrorMode,
    GitBlobCommitFileProvider,
    PathContainmentError,
    TreeDiffEntry,
)
from lib.dependency_graph import TreeSnapshotView
from lib.formal import manifest as mf
from lib.formal import manifest_monotonic as mm
from lib.formal import spec_diff_scanner as sds
from lib.formal import spec_hygiene as sh
from lib.formal.anchors import FormalGateError
from lib.formal.manifest import (
    BASE_GATE_CLOSURE_ENTRYPOINTS,
    GATE_BOUNDARY_STOP_NODES,
    LANE_DEFERRED_GUARD_SURFACES,
    OPT_IN_ABSENT_ALLOWED_GLOBS,
    PURE_BASE_UTILITY_LEAVES,
    ProtectedPackageBoundary,
    VERIFICATION_MANIFEST_PATH,
    check_formal_spec_hygiene,
    default_protected_boundary,
    find_unmatched_manifest_globs,
    is_verifier_self_modification_path,
    merge_monotonic_manifests,
    normalize_manifest_path,
)
from testlib.git_repo import TempGitRepo
from testlib.repo_tree import is_bazel_generated_path

REPO_ROOT: Path = Path(__file__).absolute().parents[2]
_WORKFLOW_PY_RE = re.compile(r"\{workflow_dir\}/([^\s\"']+?\.py)\b")
_EXCLUDED_LEAF_PATHS: tuple[str, ...] = (
    "src/commands/screencast.py",
    "src/commands/sbom.py",
    "src/commands/cts.py",
    "src/commands/perf/__init__.py",
    "src/commands/build_times/__init__.py",
    "src/commands/crash/analyze.py",
    "src/commands/mesh.py",
    "src/commands/stability/__init__.py",
    "src/commands/docs.py",
    "src/commands/flakiness/fetch_logs.py",
    "src/commands/flakiness/history.py",
    "src/commands/flakiness/list_cmd.py",
    "src/commands/flakiness/parser.py",
    "src/commands/flakiness/progress.py",
    "src/commands/flakiness/sponge.py",
    "src/commands/flakiness/triage.py",
    "src/commands/tidy/add_cmd.py",
    "src/commands/tidy/check_cmd.py",
    "src/commands/init_cmd.py",
    "src/commands/launch.py",
    "src/commands/create.py",
    "src/commands/fetch_build.py",
    "src/commands/update_cmd.py",
    "src/commands/update_prebuilt.py",
    "src/commands/snipit.py",
    "src/lib/corp_sso.py",
    "src/lib/corp_sso_helpers.py",
    "workflows/triage_crashes/workflow.yaml",
    "workflows/compare_perf/workflow.yaml",
    "workflows/analyze_build_times/workflow.yaml",
    "workflows/bug_to_markdown/workflow.yaml",
    "workflows/qualify_stability/workflow.yaml",
    "workflows/reproduce_bug/workflow.yaml",
    "workflows/fix_bug/workflow.yaml",
    "workflows/custom_workflow/workflow.yaml",
    "src/templates/code_health_dashboard.html",
    "src/templates/distribution_dashboard.html",
)


def _iter_repo_files(root: Path = REPO_ROOT) -> set[str]:
    out: set[str] = set()
    for p in root.rglob("*"):
        if not p.is_file():
            continue
        parts = p.relative_to(root).parts
        if "__pycache__" in parts or is_bazel_generated_path(parts):
            continue
        out.add(p.relative_to(root).as_posix())
    return out


def _ancestor_inits(rel_path: str, py_index: frozenset[str]) -> list[str]:
    parts = rel_path.split("/")
    # `src/` is a PEP 420 search root (Bazel creates stub __init__.py).
    start = 2 if parts and parts[0] == "src" else 1
    return [
        "/".join(parts[:i]) + "/__init__.py" for i in range(start, len(parts))
        if "/".join(parts[:i]) +
        "/__init__.py" in py_index and "/".join(parts[:i]) +
        "/__init__.py" != rel_path
    ]


def _compute_runtime_closure(
    sources_by_path: dict[str, str],
    entrypoints: set[str],
    stop_nodes: frozenset[str],
    pure_leaves: frozenset[str],
) -> set[str]:
    py_index = frozenset(sources_by_path)
    resolver = CanonicalModuleResolver(py_index)
    reports = {
        rel: analyze_python_source(src, rel_path=rel, resolver=resolver)
        for rel, src in sources_by_path.items()
    }
    discovered = {
        rel
        for rel, rep in reports.items() if rep.markers.gate_closure_entrypoint
    }
    queue = deque(sorted(entrypoints | discovered))
    visited: set[str] = set()
    while queue:
        cur = queue.popleft()
        if cur in visited:
            continue
        visited.add(cur)
        if cur in stop_nodes or cur in pure_leaves:
            continue
        for init_p in _ancestor_inits(cur, py_index):
            if init_p not in visited:
                queue.append(init_p)
        rep = reports.get(cur)
        if rep is None:
            continue
        for edge in rep.import_edges:
            if edge.in_type_checking:
                continue
            for tgt in edge.canonical_target_paths:
                if tgt not in visited:
                    queue.append(tgt)
                for init_p in _ancestor_inits(tgt, py_index):
                    if init_p not in visited:
                        queue.append(init_p)
    return visited


class _FastPathStubProvider(CommitFileProvider):
    """Stub provider asserting `read_blob_text` is skipped on clean diffs."""

    def __init__(self, diffs: tuple[TreeDiffEntry, ...]) -> None:
        self._diffs, self.read_calls = diffs, 0

    def file_exists(self, commit_sha: str, rel_path: str) -> bool:
        return False

    def glob_nonempty_files(self, commit_sha: str, p: str) -> tuple[str, ...]:
        return ()

    def read_pre_image(self, commit_sha: str, old_path: str,
                       **_k: object) -> None:
        return None

    def read_post_image(self, commit_sha: str, new_path: str,
                        **_k: object) -> None:
        return None

    def read_file_pair(self, commit_sha: str, **_k: object) -> object:
        raise NotImplementedError

    def diff_trees(self, a: str, b: str,
                   **_k: object) -> tuple[TreeDiffEntry, ...]:
        return self._diffs

    def build_tree_snapshot_view(self, commit_sha: str,
                                 **_k: object) -> TreeSnapshotView:
        return TreeSnapshotView(frozenset(), {}, lambda _: None)

    def read_blob_text(self, commit_sha: str, rel_path: str,
                       **_k: object) -> None:
        self.read_calls += 1
        return None


class _StemStubProvider:
    """Minimal `BlobTextReader` recording `(commit_sha, rel_path)` probes."""

    def __init__(
        self,
        blobs: dict[tuple[str, str], str | Exception] | None = None,
    ) -> None:
        self._blobs = dict(blobs or {})
        self.calls: list[tuple[str, str]] = []

    def read_blob_text(
        self,
        commit_sha: str,
        rel_path: str,
        *,
        encoding_errors: EncodingErrorMode = "replace",
    ) -> str | None:
        del encoding_errors
        self.calls.append((commit_sha, rel_path))
        val = self._blobs.get((commit_sha, rel_path))
        if isinstance(val, Exception):
            raise val
        return val


class ManifestPolicyAndBoundaryTest(unittest.TestCase):
    """Verifies pure zero-I/O, literal AST parsing, paths, and boundary."""

    def test_pure_zero_io_loc_and_literal_ratchet_parsing(self) -> None:
        for mod, rel, cap in (
            (mf, "src/lib/formal/manifest.py", ap.DEFAULT_MAX_FILE_LOC),
            (mm, "src/lib/formal/manifest_monotonic.py",
             ap.DEFAULT_MAX_FILE_LOC),
            (sh, "src/lib/formal/spec_hygiene.py", ap.DEFAULT_MAX_FILE_LOC),
            (sds, "src/lib/formal/spec_diff_scanner.py",
             ap.DEFAULT_MAX_FILE_LOC),
        ):
            src = Path(mod.__file__).read_text(encoding="utf-8")
            self.assertLessEqual(len(src.splitlines()), cap, rel)
            markers = extract_module_policy_markers(ast.parse(src, rel), rel)
            self.assertTrue(markers.pure_zero_io, rel)
            self.assertEqual(validate_pure_zero_io_module(src, rel), [], rel)
        for name in mf.__all__:
            self.assertTrue(hasattr(mf, name), name)
        for name in sds.__all__:
            self.assertTrue(hasattr(sds, name), name)
        for name in sh.__all__:
            self.assertTrue(hasattr(sh, name), name)
        self.assertIn("BlobTextReader", sds.__all__)
        self.assertNotIn("BlobTextReader", sh.__all__)
        self.assertNotIn("BlobTextReader", mf.__all__)
        for leaked in (
                "CFG_EXTENSION",
                "MANIFEST_DIR_PREFIX",
                "NON_CFG_FORMAL_EXTENSIONS",
        ):
            self.assertNotIn(leaked, mf.__all__)
        self.assertIn("stanza_mentions_formal_path", sds.__all__)
        self.assertIn("stanza_mentions_formal_path", mf.__all__)
        self.assertIs(mf.stanza_mentions_formal_path,
                      sds.stanza_mentions_formal_path)
        parsed = extract_literal_ratchet_spec(
            Path(mf.__file__).read_text(encoding="utf-8"),
            filename="src/lib/formal/manifest.py",
        )
        for key in (
                "BASE_GATE_CLOSURE_ENTRYPOINTS",
                "GATE_BOUNDARY_STOP_NODES",
                "LANE_DEFERRED_GUARD_SURFACES",
                "OPT_IN_ABSENT_ALLOWED_GLOBS",
                "PROTECTED_GUARD_TEST_GLOBS",
                "PURE_BASE_UTILITY_LEAVES",
                "VERIFIER_SELF_MODIFICATION_GLOBS",
        ):
            self.assertEqual(parsed[key], getattr(mf, key), key)

    def test_path_normalization_and_boundary_matching(self) -> None:
        self.assertEqual(
            normalize_manifest_path(
                "hardware/google/aemu/tools/emu-dev-cli/src/core/git.py"),
            "src/core/git.py",
        )
        self.assertEqual(
            normalize_manifest_path("tools\\emu-dev-cli\\.//BUILD.bazel"),
            "BUILD.bazel",
        )
        p = normalize_manifest_path("hardware/google/aemu/emulator/foo.cpp")
        self.assertEqual(p, "emulator/foo.cpp")
        self.assertEqual(normalize_manifest_path(p), p)
        for bad in ("", "   ", "../outside.py", "/abs/path.py", "C:/win.py"):
            with self.assertRaises(ValueError, msg=bad):
                normalize_manifest_path(bad)
        b = default_protected_boundary()
        with self.assertRaises(FrozenInstanceError):
            b.guard_test_globs = ()  # type: ignore[misc]
        self.assertFalse(b.matches(None))
        self.assertFalse(b.matches(""))
        self.assertFalse(b.matches("/dev/null"))
        self.assertTrue(
            b.matches("docs/verification/verification_manifest.json"))
        self.assertTrue(
            is_verifier_self_modification_path(
                "tools/emu-dev-cli/src/launcher.cpp", boundary=b))
        for leaf in _EXCLUDED_LEAF_PATHS:
            self.assertFalse(b.matches(leaf),
                             f"Leaf accidentally matched: {leaf}")


class DeferredSurfacesAndClosureTest(unittest.TestCase):
    """Verifies deferred matrix, anchors, AST closure, and coverage."""

    def test_deferred_surfaces_matrix_and_always_present_anchors(self) -> None:
        boundary = default_protected_boundary()
        registered = set(boundary.all_protected_globs())
        seen: set[str] = set()
        for surf, marker in LANE_DEFERRED_GUARD_SURFACES:
            self.assertNotIn(surf, seen)
            seen.add(surf)
            self.assertIn(surf, registered)
            self.assertTrue(
                marker.startswith("src/") and marker.endswith(".py"))
        tiny = ProtectedPackageBoundary(
            included_subtree_globs=("src/core/**", "harness/plugin/skills/**"),
            guard_test_globs=("tests/deferred_test.py", ),
            opt_in_absent_allowed_globs=OPT_IN_ABSENT_ALLOWED_GLOBS,
            deferred_guard_surfaces=(("tests/deferred_test.py",
                                      "src/install/creator.py"), ),
        )
        # 1) creator absent + surface absent -> skip
        self.assertEqual(
            find_unmatched_manifest_globs(
                ["src/core/git.py", "harness/plugin/skills/a.md"],
                boundary=tiny),
            (),
        )
        # 2) creator present + surface absent -> fail
        self.assertEqual(
            find_unmatched_manifest_globs(
                [
                    "src/core/git.py", "harness/plugin/skills/a.md",
                    "src/install/creator.py"
                ],
                boundary=tiny,
            ),
            ("tests/deferred_test.py", ),
        )
        # 3) surface matched -> pass
        self.assertEqual(
            find_unmatched_manifest_globs(
                [
                    "src/core/git.py", "harness/plugin/skills/a.md",
                    "tests/deferred_test.py"
                ],
                boundary=tiny,
            ),
            (),
        )
        # 4) non-deferred unmatched -> fail
        self.assertEqual(
            find_unmatched_manifest_globs(["src/core/git.py"], boundary=tiny),
            ("harness/plugin/skills/**", ),
        )
        live = _iter_repo_files()
        for anchor in (
                "tests/core/architecture_ratchet_test.py",
                "harness/plugin/plugin.json",
                "tests/a00_bootstrap_test.py",
        ):
            self.assertIn(anchor, live, f"Missing anchor {anchor}")
        self.assertEqual(
            find_unmatched_manifest_globs(live, boundary=boundary), ())

    def test_synthetic_ancestor_init_closure_and_live_gate_closure(
            self) -> None:
        synthetic = {
            "src/commands/gate.py": ("from typing import TYPE_CHECKING\n"
                                     "import pkg.submod\n"
                                     "import lib.output\n"
                                     "if TYPE_CHECKING:\n"
                                     "    import commands.leaf_only\n"),
            "src/pkg/__init__.py":
            "VALUE = 1\n",
            "src/pkg/submod.py":
            "from core.context import Ctx\n",
            "src/core/context.py":
            "import commands.leaf_only\n",
            "src/lib/output.py":
            "import commands.leaf_only\n",
            "src/commands/leaf_only.py":
            "X = 1\n",
        }
        syn_closure = _compute_runtime_closure(
            synthetic,
            {"src/commands/gate.py"},
            frozenset({"src/core/context.py"}),
            frozenset({"src/lib/output.py"}),
        )
        self.assertEqual(
            syn_closure,
            {
                "src/commands/gate.py", "src/pkg/__init__.py",
                "src/pkg/submod.py", "src/core/context.py", "src/lib/output.py"
            },
        )
        live = _iter_repo_files()
        self.assertTrue(
            GATE_BOUNDARY_STOP_NODES.isdisjoint(PURE_BASE_UTILITY_LEAVES))
        boundary = default_protected_boundary()
        for req in (*BASE_GATE_CLOSURE_ENTRYPOINTS, *GATE_BOUNDARY_STOP_NODES,
                    *PURE_BASE_UTILITY_LEAVES):
            self.assertIn(req, live, f"Missing seed/stop file: {req}")
        for stop in GATE_BOUNDARY_STOP_NODES:
            self.assertTrue(boundary.matches(stop), stop)
        non_test_py = {
            p: (REPO_ROOT / p).read_text(encoding="utf-8")
            for p in live if p.endswith(".py") and not p.startswith("tests/")
            and not p.endswith("_test.py")
        }
        closure = _compute_runtime_closure(
            non_test_py,
            set(BASE_GATE_CLOSURE_ENTRYPOINTS),
            GATE_BOUNDARY_STOP_NODES,
            PURE_BASE_UTILITY_LEAVES,
        )
        uncovered = sorted(p for p in (closure - PURE_BASE_UTILITY_LEAVES)
                           if not boundary.matches(p))
        self.assertEqual(uncovered, [],
                         f"Uncovered closure nodes: {uncovered}")

    def test_build_binaries_upload_callers_and_workflow_yamls_covered(
            self) -> None:
        boundary = default_protected_boundary()
        bt = ast.parse((REPO_ROOT / "BUILD.bazel").read_text("utf-8"),
                       "BUILD.bazel")
        for node in ast.walk(bt):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id in ("cc_binary", "py_binary")):
                srcs = next(
                    (ast.literal_eval(kw.value)
                     for kw in node.keywords if kw.arg == "srcs"),
                    [],
                )
                for src in srcs:
                    self.assertTrue(boundary.matches(src), src)
        live = _iter_repo_files()
        for rel in sorted(live):
            if not rel.endswith(".py") or rel.startswith("tests/"):
                continue
            tree = ast.parse((REPO_ROOT / rel).read_text("utf-8"), rel)
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                fn = node.func
                name = fn.id if isinstance(fn, ast.Name) else (
                    fn.attr if isinstance(fn, ast.Attribute) else "")
                if name == "run_repo_upload" or (name == "upload_cl" and any(
                        kw.arg == "no_verify" for kw in node.keywords)):
                    self.assertTrue(boundary.matches(rel), rel)
        gate_wf_prefixes = (
            "workflows/create_commit/",
            "workflows/amend_commit/",
            "workflows/repo_upload/",
            "workflows/address_review/",
            "workflows/review_",
            "workflows/test_driven_bug_fixer/",
            "workflows/human_verify/",
        )
        for rel in sorted(live):
            if rel.startswith(gate_wf_prefixes) and rel.endswith(
                ("workflow.yaml", "workflow.yml")):
                self.assertTrue(boundary.matches(rel), rel)
                data = yaml.safe_load((REPO_ROOT / rel).read_text("utf-8"))
                wf_dir = Path(rel).parent.as_posix()
                for step in (data or {}).get("steps", ()):
                    for key in ("cmd", "verifier_cmd"):
                        val = step.get(key)
                        if isinstance(val, str):
                            for ref in _WORKFLOW_PY_RE.findall(val):
                                target = posixpath.normpath(f"{wf_dir}/{ref}")
                                self.assertIn(target, live, target)
                                self.assertTrue(boundary.matches(target),
                                                target)


class SpecHygieneAndMonotonicMergeTest(unittest.TestCase):
    """Tests `merge_monotonic_manifests` and `check_formal_spec_hygiene`."""

    def test_merge_monotonic_manifests_validation_and_monotonicity(
            self) -> None:
        base = {
            "schema_version":
            1,
            "obligations": [{
                "obligation_id": "ob1",
                "engine": "tlc",
                "spec_path": "docs/verification/a.tla",
                "cfg_path": "docs/verification/a.cfg",
                "config_path": "docs/verification/extra.cfg",
                "severity": "warning",
                "mode": "state_transition_proof",
                "required": True,
                "invariants": ["InvA"],
                "spec_paths": ["docs/verification/sub.tla"],
                "checks": [{
                    "name": "c1"
                }],
            }],
        }
        strengthened = {
            "obligations": {
                "ob1": {
                    "engine":
                    "tlc",
                    "spec_path":
                    "docs/verification/a.tla",
                    "cfg_path":
                    "docs/verification/a.cfg",
                    "config_path":
                    "docs/verification/extra.cfg",
                    "severity":
                    "blocking",
                    "mode":
                    "state_transition_proof",
                    "required":
                    True,
                    "invariants": ["InvA", "InvB"],
                    "spec_paths": [
                        "docs/verification/sub.tla",
                        "docs/verification/sub2.tla",
                    ],
                    "checks": [{
                        "name": "c1"
                    }, {
                        "name": "c2"
                    }],
                },
                "ob2": {
                    "obligation_id": "ob2",
                    "engine": "lean"
                },
            }
        }
        merged = merge_monotonic_manifests(base, strengthened)
        self.assertEqual([o["obligation_id"] for o in merged["obligations"]],
                         ["ob1", "ob2"])
        self.assertEqual(
            merge_monotonic_manifests(None, None)["obligations"], [])
        ob1 = base["obligations"][0]
        bad_cases = [
            (base, None),
            (base, {
                "obligations": []
            }),
            (base, {
                "obligations": [{
                    **ob1, "required": False
                }]
            }),
            (base, {
                "obligations": [{
                    **ob1, "enabled": False
                }]
            }),
            (base, {
                "obligations": [{
                    **ob1, "severity": "advisory"
                }]
            }),
            (base, {
                "obligations": [{
                    **ob1, "mode": "advisory"
                }]
            }),
            (base, {
                "obligations": [{
                    **ob1, "mode": None
                }]
            }),
            (base, {
                "obligations": [{
                    **ob1, "engine": "z3"
                }]
            }),
            (base, {
                "obligations": [{
                    **ob1, "spec_path": "other.tla"
                }]
            }),
            (base, {
                "obligations": [{
                    **ob1, "cfg_path": "other.cfg"
                }]
            }),
            (base, {
                "obligations": [{
                    **ob1, "cfg_path": None
                }]
            }),
            (base, {
                "obligations": [{
                    **ob1, "config_path": "other.cfg"
                }]
            }),
            (base, {
                "obligations": [{
                    **ob1, "spec_paths": []
                }]
            }),
            (base, {
                "obligations": [{
                    **ob1, "checks": []
                }]
            }),
            (base, {
                "obligations": [{
                    **ob1, "invariants": []
                }]
            }),
            ({
                "obligations": [{
                    **ob1, "checks": "not-a-list"
                }]
            }, strengthened),
            (None, {
                "obligations": [{
                    "obligation_id": "x"
                }, {
                    "obligation_id": "x"
                }]
            }),
            (None, {
                "obligations": "bad"
            }),
        ]
        for b_obj, c_obj in bad_cases:
            with self.assertRaises(FormalGateError, msg=repr(c_obj)):
                merge_monotonic_manifests(b_obj,
                                          c_obj)  # type: ignore[arg-type]

    def _init_valid_manifest_repo(
        self,
        repo: TempGitRepo,
    ) -> tuple[str, str, str, str]:
        base_sha = repo.head_sha()
        manifest_rel = f"tools/emu-dev-cli/{VERIFICATION_MANIFEST_PATH}"
        spec_rel = "tools/emu-dev-cli/docs/verification/Spec.tla"
        cfg_rel = "tools/emu-dev-cli/docs/verification/Spec.cfg"
        repo.write_file(spec_rel, "---- MODULE Spec ----\n====")
        repo.write_file(cfg_rel, "INIT Init")
        valid_manifest = ('{"obligations":[{"obligation_id":"s1",'
                          '"spec_path":"docs/verification/Spec.tla",'
                          '"cfg_path":"docs/verification/Spec.cfg"}]}')
        repo.write_file(manifest_rel, valid_manifest)
        repo.git.add(["tools"], cwd=repo.path, check=True)
        repo.git.commit("valid manifest", cwd=repo.path, check=True)
        return base_sha, repo.head_sha(), manifest_rel, spec_rel

    def test_fast_path_skips_blob_reads_for_non_formal_diffs(self) -> None:
        stub = _FastPathStubProvider((TreeDiffEntry("M", "src/foo.py",
                                                    "src/foo.py", "a", "b"), ))
        res = check_formal_spec_hygiene(stub, "base", "tip")
        self.assertTrue(res.ok)
        self.assertEqual(stub.read_calls, 0)

    def test_stray_and_empty_specs_rejected(self) -> None:
        cases = (
            ("stray/Model.tla", "---- MODULE Model ----\n===="),
            ("docs/verification/Model.cfg", "INIT Init"),
            ("stray/Proof.lean", "theorem t : True := trivial"),
            ("stray/check.smt2", "(check-sat)"),
            ("stray/lakefile.toml", "name = 'x'"),
            ("stray/Empty.tla", ""),
        )
        with TempGitRepo() as repo:
            base_sha = repo.head_sha()
            provider = GitBlobCommitFileProvider(repo.path)
            for idx, (stray_rel, content) in enumerate(cases):
                with self.subTest(stray_rel=stray_rel):
                    repo.create_branch(f"stray_{idx}",
                                       start_point=base_sha,
                                       checkout=True)
                    tip_sha = repo.commit_file(stray_rel, content,
                                               f"add {stray_rel}")
                    out = check_formal_spec_hygiene(provider, base_sha,
                                                    tip_sha)
                    self.assertFalse(out.ok, stray_rel)
                    self.assertIn(stray_rel, out.stray_spec_paths)
                    self.assertEqual(
                        [(v.path, v.message) for v in out.violation_details],
                        [(stray_rel, v) for v in out.violations])
                    with self.assertRaises(FormalGateError):
                        check_formal_spec_hygiene(provider,
                                                  base_sha,
                                                  tip_sha,
                                                  raise_on_error=True)

    def test_valid_manifest_with_registered_specs_passes(self) -> None:
        with TempGitRepo() as repo:
            base_sha, valid_sha, _, _ = self._init_valid_manifest_repo(repo)
            provider = GitBlobCommitFileProvider(repo.path)
            ok_res = check_formal_spec_hygiene(provider, base_sha, valid_sha)
            self.assertTrue(ok_res.ok, ok_res.violations)
            self.assertIsNotNone(ok_res.merged_manifest)

    def test_rename_or_delete_manifest_or_registered_spec_rejected(
            self) -> None:
        with TempGitRepo() as repo:
            _, valid_sha, manifest_rel, spec_rel = (
                self._init_valid_manifest_repo(repo))
            provider = GitBlobCommitFileProvider(repo.path)
            cases = (
                ([
                    "mv", manifest_rel,
                    "tools/emu-dev-cli/docs/verification/archived.json"
                ], "mv manifest"),
                (["rm", manifest_rel], "rm manifest"),
                (["mv", spec_rel, f"{spec_rel}.bak"], "mv spec non-spec"),
                ([
                    "mv", spec_rel,
                    "tools/emu-dev-cli/docs/verification/Other.tla"
                ], "mv spec other"),
                (["rm", spec_rel], "rm spec"),
            )
            for idx, (git_cmd, label) in enumerate(cases):
                with self.subTest(label=label):
                    repo.create_branch(f"bad_{idx}",
                                       start_point=valid_sha,
                                       checkout=True)
                    repo.git.run_git(git_cmd, cwd=repo.path, check=True)
                    repo.git.commit(label, cwd=repo.path, check=True)
                    bad_git = check_formal_spec_hygiene(
                        provider, valid_sha, repo.head_sha())
                    self.assertFalse(bad_git.ok, label)

    def test_monotonic_failure_preserves_valid_registrations(self) -> None:
        with TempGitRepo() as repo:
            _, valid_sha, manifest_rel, _ = self._init_valid_manifest_repo(
                repo)
            provider = GitBlobCommitFileProvider(repo.path)
            new_spec = "tools/emu-dev-cli/docs/verification/NewSpec.tla"
            repo.write_file(new_spec, "---- MODULE NewSpec ----\n====")
            repo.write_file(
                manifest_rel,
                '{"obligations":[{"obligation_id":"s2",'
                '"spec_path":"docs/verification/NewSpec.tla"}]}',
            )
            repo.git.add(["tools"], cwd=repo.path, check=True)
            repo.git.commit("drop s1 add s2", cwd=repo.path, check=True)
            drop_res = check_formal_spec_hygiene(provider, valid_sha,
                                                 repo.head_sha())
            self.assertFalse(drop_res.ok)
            self.assertEqual(drop_res.stray_spec_paths, ())

    def test_malformed_spec_path_respects_raise_on_error(self) -> None:
        with TempGitRepo() as repo:
            _, valid_sha, manifest_rel, _ = self._init_valid_manifest_repo(
                repo)
            provider = GitBlobCommitFileProvider(repo.path)
            malformed_sha = repo.commit_file(
                manifest_rel,
                '{"obligations":[{"obligation_id":"s1",'
                '"spec_path":"../outside.tla"}]}',
                "malformed spec_path",
            )
            malformed_res = check_formal_spec_hygiene(provider,
                                                      valid_sha,
                                                      malformed_sha,
                                                      raise_on_error=False)
            self.assertFalse(malformed_res.ok)
            self.assertTrue(malformed_res.violations)
            with self.assertRaises(FormalGateError):
                check_formal_spec_hygiene(provider,
                                          valid_sha,
                                          malformed_sha,
                                          raise_on_error=True)

    def test_missing_registered_blob_in_tip_rejected(self) -> None:
        with TempGitRepo() as repo:
            _, valid_sha, manifest_rel, _ = self._init_valid_manifest_repo(
                repo)
            provider = GitBlobCommitFileProvider(repo.path)
            missing_sha = repo.commit_file(
                manifest_rel,
                '{"obligations":['
                '{"obligation_id":"s1","spec_path":'
                '"docs/verification/Spec.tla",'
                '"cfg_path":"docs/verification/Spec.cfg"},'
                '{"obligation_id":"s2","spec_path":'
                '"docs/verification/Missing.tla"}]}',
                "register missing spec",
            )
            missing_res = check_formal_spec_hygiene(provider, valid_sha,
                                                    missing_sha)
            self.assertFalse(missing_res.ok)
            self.assertTrue(
                any("missing or empty" in v for v in missing_res.violations))
            self.assertEqual(
                missing_res.violation_details[0].path,
                "tools/emu-dev-cli/docs/verification/Missing.tla",
            )

    def test_empty_manifest_rejected(self) -> None:
        with TempGitRepo() as repo:
            _, valid_sha, manifest_rel, _ = self._init_valid_manifest_repo(
                repo)
            provider = GitBlobCommitFileProvider(repo.path)
            empty_sha = repo.commit_file(manifest_rel, "", "empty")
            self.assertFalse(
                check_formal_spec_hygiene(provider, valid_sha, empty_sha).ok)

    def test_superproject_prefixed_manifest_fallback_passes(self) -> None:
        with TempGitRepo() as repo:
            base_sha = repo.head_sha()
            provider = GitBlobCommitFileProvider(repo.path)
            sp_pref = "hardware/google/aemu/tools/emu-dev-cli"
            repo.write_file(f"{sp_pref}/docs/verification/Sp.tla",
                            "---- MODULE Sp ----\n====")
            repo.write_file(
                f"{sp_pref}/{VERIFICATION_MANIFEST_PATH}",
                '{"obligations":[{"obligation_id":"sp1",'
                '"spec_path":"docs/verification/Sp.tla"}]}',
            )
            repo.git.add(["hardware"], cwd=repo.path, check=True)
            repo.git.commit("superproject prefix", cwd=repo.path, check=True)
            sp_res = check_formal_spec_hygiene(provider, base_sha,
                                               repo.head_sha())
            self.assertTrue(sp_res.ok, sp_res.violations)

    def test_map_obligation_id_mismatch_and_bytearray_rejected(self) -> None:
        with self.assertRaises(FormalGateError):
            merge_monotonic_manifests(
                None,
                {
                    "obligations": {
                        "ob1": {
                            "obligation_id": "ob2"
                        },
                        "ob2": {
                            "obligation_id": "ob2"
                        },
                    }
                },
            )
        with self.assertRaises(FormalGateError):
            merge_monotonic_manifests(
                None,
                {"obligations": bytearray(b"[]")},  # type: ignore[dict-item]
            )

    def test_strict_bool_and_omitted_severity_mode_monotonicity(self) -> None:
        # #2: truthy strings / ints for required & enabled rejected everywhere.
        for bad_flag in ("false", "true", 0, 1, None):
            with self.assertRaises(FormalGateError, msg=repr(bad_flag)):
                merge_monotonic_manifests(
                    None,
                    {
                        "obligations": [{
                            "obligation_id": "s1",
                            "required": bad_flag
                        }]
                    },
                )
            with self.assertRaises(FormalGateError, msg=repr(bad_flag)):
                merge_monotonic_manifests(
                    None,
                    {
                        "obligations": [{
                            "obligation_id": "s1",
                            "enabled": bad_flag
                        }]
                    },
                )
        # #3: omitted severity defaults to blocking, omitted mode to
        # state_transition_proof; mode monotonicity is separate from severity.
        omitted_base = {"obligations": [{"obligation_id": "s1"}]}
        ok_default = merge_monotonic_manifests(
            omitted_base,
            {
                "obligations": [{
                    "obligation_id": "s1",
                    "severity": "blocking",
                    "mode": "state_transition_proof",
                }]
            },
        )
        self.assertEqual(ok_default["obligations"][0]["obligation_id"], "s1")
        eq_base = {
            "obligations": [{
                "obligation_id": "s1",
                "mode": "equivalence_proof"
            }]
        }
        upgraded = merge_monotonic_manifests(
            eq_base,
            {
                "obligations": [{
                    "obligation_id": "s1",
                    "mode": "state_transition_proof",
                }]
            },
        )
        self.assertEqual(upgraded["obligations"][0]["mode"],
                         "state_transition_proof")
        downgrade_cases = [
            (omitted_base, {
                "obligations": [{
                    "obligation_id": "s1",
                    "severity": "advisory"
                }]
            }),
            (omitted_base, {
                "obligations": [{
                    "obligation_id": "s1",
                    "severity": "warning"
                }]
            }),
            (omitted_base, {
                "obligations": [{
                    "obligation_id": "s1",
                    "mode": "equivalence_proof"
                }]
            }),
            (omitted_base, {
                "obligations": [{
                    "obligation_id": "s1",
                    "mode": "advisory_unverified"
                }]
            }),
            (
                {
                    "obligations": [{
                        "obligation_id": "s1",
                        "mode": "state_transition_proof",
                    }]
                },
                {
                    "obligations": [{
                        "obligation_id": "s1",
                        "mode": "blocking"
                    }]
                },
            ),
            (
                {
                    "obligations": [{
                        "obligation_id": "s1",
                        "mode": "state_transition_proof",
                    }]
                },
                {
                    "obligations": [{
                        "obligation_id": "s1",
                        "mode": "equivalence_proof",
                    }]
                },
            ),
            (
                {
                    "obligations": [{
                        "obligation_id": "s1",
                        "mode": "state_transition_proof",
                    }]
                },
                {
                    "obligations": [{
                        "obligation_id": "s1",
                        "mode": "inconclusive_boundary",
                    }]
                },
            ),
            (omitted_base, {
                "obligations": [{
                    "obligation_id": "s1",
                    "severity": 2
                }]
            }),
        ]
        for b_obj, c_obj in downgrade_cases:
            with self.assertRaises(FormalGateError, msg=repr(c_obj)):
                merge_monotonic_manifests(b_obj, c_obj)

    def test_error_messages_distinguish_missing_wrong_type_and_dropped(
            self) -> None:
        base = {
            "obligations": [{
                "obligation_id": "s1",
                "invariants": ["InvA", "InvB"]
            }]
        }
        with self.assertRaises(FormalGateError) as ctx_missing:
            merge_monotonic_manifests(
                base, {"obligations": [{
                    "obligation_id": "s1"
                }]})
        self.assertIn("removed collection field", str(ctx_missing.exception))
        with self.assertRaises(FormalGateError) as ctx_type:
            merge_monotonic_manifests(
                base,
                {
                    "obligations": [{
                        "obligation_id": "s1",
                        "invariants": "InvA"
                    }]
                },
            )
        self.assertIn("got str", str(ctx_type.exception))
        with self.assertRaises(FormalGateError) as ctx_drop:
            merge_monotonic_manifests(
                base,
                {
                    "obligations": [{
                        "obligation_id": "s1",
                        "invariants": ["InvB"]
                    }]
                },
            )
        self.assertIn("InvA", str(ctx_drop.exception))
        with self.assertRaises(FormalGateError) as ctx_shape:
            merge_monotonic_manifests(
                None, {"obligations": 123})  # type: ignore[dict-item]
        self.assertIn("got int", str(ctx_shape.exception))

    def test_case_insensitive_spec_names_and_extensions_rejected(self) -> None:
        cases = (
            ("stray/Model.TLA", "---- MODULE Model ----\n===="),
            ("docs/verification/Model.CFG", "INIT Init"),
            ("stray/Proof.Lean", "theorem t : True := trivial"),
            ("stray/check.Smt2", "(check-sat)"),
            ("stray/LAKEFILE.TOML", "name = 'x'"),
        )
        with TempGitRepo() as repo:
            base_sha = repo.head_sha()
            provider = GitBlobCommitFileProvider(repo.path)
            for idx, (stray_rel, content) in enumerate(cases):
                with self.subTest(stray_rel=stray_rel):
                    repo.create_branch(f"upper_{idx}",
                                       start_point=base_sha,
                                       checkout=True)
                    tip_sha = repo.commit_file(stray_rel, content,
                                               f"add {stray_rel}")
                    out = check_formal_spec_hygiene(provider, base_sha,
                                                    tip_sha)
                    self.assertFalse(out.ok, stray_rel)
                    self.assertIn(stray_rel, out.stray_spec_paths)
                    self.assertEqual(
                        [(v.path, v.message) for v in out.violation_details],
                        [(stray_rel, v) for v in out.violations])

    def test_malformed_registered_path_fields_fail_closed(self) -> None:
        bad_payloads = (
            '{"obligations":[{"obligation_id":"s1",'
            '"spec_path":"docs/verification/Spec.tla","cfg_path":""}]}',
            '{"obligations":[{"obligation_id":"s1",'
            '"spec_path":"docs/verification/Spec.tla",'
            '"files":"docs/verification/Missing.tla"}]}',
            '{"obligations":[{"obligation_id":"s1",'
            '"spec_path":"docs/verification/Spec.tla",'
            '"spec_paths":[123,""]}]}',
        )
        with TempGitRepo() as repo:
            _, valid_sha, manifest_rel, _ = self._init_valid_manifest_repo(
                repo)
            provider = GitBlobCommitFileProvider(repo.path)
            for idx, payload in enumerate(bad_payloads):
                with self.subTest(idx=idx):
                    repo.create_branch(f"bad_reg_{idx}",
                                       start_point=valid_sha,
                                       checkout=True)
                    tip_sha = repo.commit_file(manifest_rel, payload,
                                               f"bad reg {idx}")
                    res = check_formal_spec_hygiene(provider, valid_sha,
                                                    tip_sha)
                    self.assertFalse(res.ok, payload)
                    with self.assertRaises(FormalGateError):
                        check_formal_spec_hygiene(provider,
                                                  valid_sha,
                                                  tip_sha,
                                                  raise_on_error=True)

    def test_dual_manifest_shadow_and_manifest_move_rejected(self) -> None:
        with TempGitRepo() as repo:
            _, valid_sha, manifest_rel, _ = self._init_valid_manifest_repo(
                repo)
            provider = GitBlobCommitFileProvider(repo.path)
            repo.create_branch("shadow", start_point=valid_sha, checkout=True)
            shadow_sha = repo.commit_file(
                VERIFICATION_MANIFEST_PATH,
                '{"obligations":[{"obligation_id":"s1",'
                '"spec_path":"docs/verification/Spec.tla",'
                '"cfg_path":"docs/verification/Spec.cfg"}]}',
                "add shadow manifest",
            )
            shadow_res = check_formal_spec_hygiene(provider, valid_sha,
                                                   shadow_sha)
            self.assertFalse(shadow_res.ok)
            self.assertTrue(
                any("Multiple verification manifests" in v.message
                    and "single verification_manifest.json" in v.remediation
                    and v.path == VERIFICATION_MANIFEST_PATH
                    for v in shadow_res.violation_details),
                shadow_res.violation_details,
            )
            with self.assertRaises(FormalGateError) as multi_err:
                check_formal_spec_hygiene(
                    provider,
                    valid_sha,
                    shadow_sha,
                    raise_on_error=True,
                )
            self.assertEqual(
                multi_err.exception.error_code,
                "FORMAL_SPEC_HYGIENE_ERROR",
            )
            self.assertIn("Multiple verification manifests",
                          str(multi_err.exception))

            repo.create_branch("move_manifest",
                               start_point=valid_sha,
                               checkout=True)
            (repo.path / "docs/verification").mkdir(parents=True,
                                                    exist_ok=True)
            repo.git.run_git(["mv", manifest_rel, VERIFICATION_MANIFEST_PATH],
                             cwd=repo.path,
                             check=True)
            repo.git.commit("move manifest", cwd=repo.path, check=True)
            move_res = check_formal_spec_hygiene(provider, valid_sha,
                                                 repo.head_sha())
            self.assertFalse(move_res.ok)
            self.assertTrue(
                any("cannot move" in v for v in move_res.violations))

    def test_duplicate_json_keys_and_non_finite_constants_rejected(
            self) -> None:
        bad_json_cases = (
            '{"obligations":[{"obligation_id":"s1",'
            '"spec_path":"docs/verification/Spec.tla",'
            '"cfg_path":"docs/verification/Spec.cfg",'
            '"required":true,"required":false}]}',
            '{"obligations":[],"obligations":[{"obligation_id":"s1",'
            '"spec_path":"docs/verification/Spec.tla",'
            '"cfg_path":"docs/verification/Spec.cfg"}]}',
            '{"schema_version":NaN,"obligations":[{"obligation_id":"s1",'
            '"spec_path":"docs/verification/Spec.tla",'
            '"cfg_path":"docs/verification/Spec.cfg"}]}',
        )
        with TempGitRepo() as repo:
            _, valid_sha, manifest_rel, _ = self._init_valid_manifest_repo(
                repo)
            provider = GitBlobCommitFileProvider(repo.path)
            for idx, payload in enumerate(bad_json_cases):
                with self.subTest(idx=idx):
                    repo.create_branch(f"bad_json_{idx}",
                                       start_point=valid_sha,
                                       checkout=True)
                    tip_sha = repo.commit_file(manifest_rel, payload,
                                               f"bad json {idx}")
                    res = check_formal_spec_hygiene(provider, valid_sha,
                                                    tip_sha)
                    self.assertFalse(res.ok, payload)
                    with self.assertRaises(FormalGateError):
                        check_formal_spec_hygiene(provider,
                                                  valid_sha,
                                                  tip_sha,
                                                  raise_on_error=True)

    def test_symlink_and_non_utf8_blobs_rejected_fail_closed(self) -> None:
        with TempGitRepo() as repo:
            _, valid_sha, manifest_rel, spec_rel = (
                self._init_valid_manifest_repo(repo))
            provider = GitBlobCommitFileProvider(repo.path)
            # Non-UTF-8 spec blob must fail closed without crashing on
            # raise_on_error=False.
            repo.create_branch("bad_utf8",
                               start_point=valid_sha,
                               checkout=True)
            (repo.path / spec_rel).write_bytes(b"\xff\xfe\x00\x01")
            repo.git.add([spec_rel], cwd=repo.path, check=True)
            repo.git.commit("non-utf8 spec", cwd=repo.path, check=True)
            utf8_res = check_formal_spec_hygiene(provider,
                                                 valid_sha,
                                                 repo.head_sha(),
                                                 raise_on_error=False)
            self.assertFalse(utf8_res.ok)
            self.assertTrue(utf8_res.violations)
            with self.assertRaises(FormalGateError):
                check_formal_spec_hygiene(provider,
                                          valid_sha,
                                          repo.head_sha(),
                                          raise_on_error=True)

            # Git symlink (120000) replacing spec or manifest must be rejected.
            repo.create_branch("sym_spec",
                               start_point=valid_sha,
                               checkout=True)
            spec_full = repo.path / spec_rel
            spec_full.unlink()
            try:
                os.symlink("/etc/passwd", spec_full)
            except OSError as exc:
                self.skipTest(f"symlinks not supported: {exc}")
            repo.git.add([spec_rel], cwd=repo.path, check=True)
            repo.git.commit("symlink spec", cwd=repo.path, check=True)
            sym_res = check_formal_spec_hygiene(provider, valid_sha,
                                                repo.head_sha())
            self.assertFalse(sym_res.ok)
            self.assertTrue(
                any("120000" in v for v in sym_res.violations),
                sym_res.violations,
            )
            self.assertIn(spec_rel, [v.path for v in sym_res.violation_details])

            repo.create_branch("sym_manifest",
                               start_point=valid_sha,
                               checkout=True)
            mf_full = repo.path / manifest_rel
            mf_full.unlink()
            os.symlink("/etc/passwd", mf_full)
            repo.git.add([manifest_rel], cwd=repo.path, check=True)
            repo.git.commit("symlink manifest", cwd=repo.path, check=True)
            sym_mf_res = check_formal_spec_hygiene(provider, valid_sha,
                                                   repo.head_sha())
            self.assertFalse(sym_mf_res.ok)
            self.assertTrue(
                any("120000" in v for v in sym_mf_res.violations),
                sym_mf_res.violations,
            )
            self.assertEqual(sym_mf_res.violation_details[0].path, manifest_rel)

    def test_prefix_collision_stray_spec_and_cross_prefix_rename_rejected(
            self) -> None:
        with TempGitRepo() as repo:
            _, valid_sha, _, spec_rel = self._init_valid_manifest_repo(repo)
            provider = GitBlobCommitFileProvider(repo.path)
            repo.create_branch("collision",
                               start_point=valid_sha,
                               checkout=True)
            stray_root = "docs/verification/Spec.tla"
            tip_sha = repo.commit_file(
                stray_root,
                "---- MODULE Spec ----\n====",
                "add stray root spec colliding with stripped reg path",
            )
            col_res = check_formal_spec_hygiene(provider, valid_sha, tip_sha)
            self.assertFalse(col_res.ok)
            self.assertIn(stray_root, col_res.stray_spec_paths)

            repo.create_branch("cross_rename",
                               start_point=valid_sha,
                               checkout=True)
            (repo.path / "docs/verification").mkdir(parents=True,
                                                    exist_ok=True)
            repo.git.run_git(["mv", spec_rel, stray_root],
                             cwd=repo.path,
                             check=True)
            repo.git.commit("rename across prefix", cwd=repo.path, check=True)
            ren_res = check_formal_spec_hygiene(provider, valid_sha,
                                                repo.head_sha())
            self.assertFalse(ren_res.ok)
            self.assertIn(stray_root, ren_res.stray_spec_paths)
            self.assertTrue(
                any("cannot be deleted" in v for v in ren_res.violations),
                ren_res.violations,
            )

    def test_non_ascii_unicode_paths_normalized_and_screened(self) -> None:
        uni_rel = "docs/verification/Spec_中文_🚀.tla"
        self.assertEqual(
            normalize_manifest_path(f"tools/emu-dev-cli/{uni_rel}"),
            uni_rel,
        )
        b = default_protected_boundary()
        self.assertTrue(b.matches(f"tools/emu-dev-cli/{uni_rel}"))
        with TempGitRepo() as repo:
            base_sha = repo.head_sha()
            provider = GitBlobCommitFileProvider(repo.path)
            stray_uni = "stray/Model_中文_🚀.tla"
            repo.create_branch("uni_stray",
                               start_point=base_sha,
                               checkout=True)
            stray_sha = repo.commit_file(stray_uni,
                                         "---- MODULE Model ----\n====",
                                         "add stray unicode spec")
            bad_res = check_formal_spec_hygiene(provider, base_sha, stray_sha)
            self.assertFalse(bad_res.ok)
            self.assertIn(stray_uni, bad_res.stray_spec_paths)

            repo.create_branch("uni_ok", start_point=base_sha, checkout=True)
            repo.write_file(f"tools/emu-dev-cli/{uni_rel}",
                            "---- MODULE Uni ----\n====")
            repo.write_file(
                f"tools/emu-dev-cli/{VERIFICATION_MANIFEST_PATH}",
                '{"obligations":[{"obligation_id":"u1",'
                f'"spec_path":"{uni_rel}"'
                "}]}",
            )
            repo.git.add(["tools"], cwd=repo.path, check=True)
            repo.git.commit("valid unicode spec", cwd=repo.path, check=True)
            ok_res = check_formal_spec_hygiene(provider, base_sha,
                                               repo.head_sha())
            self.assertTrue(ok_res.ok, ok_res.violations)

    def test_copy_registered_formal_spec_keeps_old_path_non_deleted(
            self) -> None:
        self.assertIn("FormalHygieneProvider", sh.__all__)
        base_mf = (
            '{"obligations":[{"obligation_id":"ob1",'
            '"spec_path":"docs/verification/Spec.tla"}]}')
        tip_mf = (
            '{"obligations":[{"obligation_id":"ob1",'
            '"spec_path":"docs/verification/Spec.tla"},'
            '{"obligation_id":"ob2",'
            '"spec_path":"docs/verification/SpecCopy.tla"}]}')
        spec_txt = "---- MODULE Spec ----\n====\n"

        class _CopyStubProvider:

            def diff_trees(self, a: str, b: str,
                           **_k: object) -> tuple[TreeDiffEntry, ...]:
                del a, b
                return (
                    TreeDiffEntry("C", "docs/verification/Spec.tla",
                                  "docs/verification/SpecCopy.tla", None, None),
                    TreeDiffEntry("M", VERIFICATION_MANIFEST_PATH,
                                  VERIFICATION_MANIFEST_PATH, None, None),
                )

            def read_blob_text(self, commit_sha: str, rel_path: str,
                               **_k: object) -> str | None:
                if commit_sha == "base":
                    return base_mf if rel_path == VERIFICATION_MANIFEST_PATH else None
                if rel_path == VERIFICATION_MANIFEST_PATH:
                    return tip_mf
                if rel_path in (
                        "docs/verification/Spec.tla",
                        "docs/verification/SpecCopy.tla",
                ):
                    return spec_txt
                return None

        res = check_formal_spec_hygiene(_CopyStubProvider(), "base", "tip")
        self.assertTrue(res.ok, res.violations)
        self.assertEqual(res.violations, ())
        self.assertEqual(res.violation_details, ())

    def test_formal_spec_hygiene_result_derives_violations_from_violation_details(
            self) -> None:
        empty = sh.FormalSpecHygieneResult(ok=True)
        self.assertEqual(empty.violation_details, ())
        self.assertEqual(empty.violations, ())
        self.assertEqual(empty.resolved_manifest_path, VERIFICATION_MANIFEST_PATH)

        from_details = sh.FormalSpecHygieneResult(
            ok=False,
            violation_details=(
                sh.FormalHygieneViolation("a.tla", "err a", "fix a"),
                sh.FormalHygieneViolation("b.lean", "err b", "fix b"),
                sh.FormalHygieneViolation("c.cfg", "err c"),
            ),
            resolved_manifest_path=f"tools/emu-dev-cli/{VERIFICATION_MANIFEST_PATH}",
        )
        self.assertEqual(from_details.violations, ("err a", "err b", "err c"))
        self.assertEqual(from_details.violation_details[2].remediation, "")
        self.assertEqual(
            from_details.resolved_manifest_path,
            f"tools/emu-dev-cli/{VERIFICATION_MANIFEST_PATH}",
        )

    def test_formal_spec_extensions_classification_via_public_apis(
            self) -> None:
        self.assertIn(".cfg", mm.FORMAL_SPEC_EXTENSIONS)
        with TempGitRepo() as repo:
            base_sha = repo.head_sha()
            provider = GitBlobCommitFileProvider(repo.path)
            for ext in mm.FORMAL_SPEC_EXTENSIONS:
                rel = f"stray/Spec{ext}"
                with self.subTest(ext=ext):
                    repo.create_branch(f"ext_{ext.lstrip('.')}",
                                       start_point=base_sha,
                                       checkout=True)
                    tip_sha = repo.commit_file(rel, "nonempty\n", f"add {rel}")
                    res = check_formal_spec_hygiene(provider, base_sha, tip_sha)
                    if ext == ".cfg":
                        self.assertTrue(res.ok, res.violations)
                        self.assertEqual(res.stray_spec_paths, ())
                    else:
                        self.assertFalse(res.ok)
                        self.assertEqual(res.stray_spec_paths, (rel,))

    def test_non_formal_cfg_without_manifest_ignored(self) -> None:
        with TempGitRepo() as repo:
            base_sha = repo.head_sha()
            provider = GitBlobCommitFileProvider(repo.path)
            for plain_cfg in ("setup.cfg", "PREUPLOAD.cfg",
                              "protos/aemu-grpc/setup.cfg"):
                with self.subTest(cfg=plain_cfg):
                    repo.create_branch(f"plain_{plain_cfg.replace('/', '_')}",
                                       start_point=base_sha,
                                       checkout=True)
                    tip = repo.commit_file(
                        plain_cfg, "[metadata]\nname = pkg\n", f"bump {plain_cfg}")
                    res = check_formal_spec_hygiene(provider, base_sha, tip)
                    self.assertTrue(res.ok, (plain_cfg, res.violations))

    def test_non_formal_cfg_with_manifest_present_ignored(self) -> None:
        with TempGitRepo() as repo:
            _, valid_sha, _, _ = self._init_valid_manifest_repo(repo)
            provider = GitBlobCommitFileProvider(repo.path)
            repo.write_file("PREUPLOAD.cfg", "[check]\nenabled = true\n")
            repo.write_file("protos/aemu-grpc/setup.cfg",
                            "[metadata]\nname = aemu-grpc\n")
            repo.git.add(["PREUPLOAD.cfg", "protos"], cwd=repo.path, check=True)
            repo.git.commit("edit non-formal cfg", cwd=repo.path, check=True)
            res = check_formal_spec_hygiene(provider, valid_sha,
                                            repo.head_sha())
            self.assertTrue(res.ok, res.violations)

    def test_cfg_with_sibling_tla_screened_with_resolved_manifest_remediation(
            self) -> None:
        with TempGitRepo() as repo:
            _, valid_sha, manifest_rel, _ = self._init_valid_manifest_repo(
                repo)
            provider = GitBlobCommitFileProvider(repo.path)
            repo.write_file("stray/Peer.tla", "---- MODULE Peer ----\n====\n")
            repo.write_file("stray/Peer.cfg", "INIT Init\n")
            repo.git.add(["stray"], cwd=repo.path, check=True)
            repo.git.commit("add paired stray tla and cfg",
                            cwd=repo.path,
                            check=True)
            res = check_formal_spec_hygiene(provider, valid_sha,
                                            repo.head_sha())
            self.assertFalse(res.ok)
            self.assertEqual(
                res.stray_spec_paths,
                ("stray/Peer.cfg", "stray/Peer.tla"),
            )
            self.assertEqual(res.resolved_manifest_path, manifest_rel)
            self.assertEqual(len(res.violation_details), 2)
            self.assertIn(manifest_rel, res.violation_details[0].remediation)
            self.assertIn(manifest_rel, res.violation_details[1].remediation)

    def test_cfg_inside_verification_dir_screened(self) -> None:
        with TempGitRepo() as repo:
            _, valid_sha, manifest_rel, _ = self._init_valid_manifest_repo(
                repo)
            provider = GitBlobCommitFileProvider(repo.path)
            dir_cfg = "tools/emu-dev-cli/docs/verification/Extra.cfg"
            tip_dir_cfg = repo.commit_file(dir_cfg, "INIT Init\n",
                                           "add unregistered dir cfg")
            res = check_formal_spec_hygiene(provider, valid_sha, tip_dir_cfg)
            self.assertFalse(res.ok)
            self.assertEqual(res.stray_spec_paths, (dir_cfg, ))
            self.assertIn(manifest_rel, res.violation_details[0].message)
            self.assertIn(manifest_rel, res.violation_details[0].remediation)

    def _init_external_cfg_manifest_repo(
            self, repo: TempGitRepo) -> tuple[str, str, str]:
        spec_rel = "formal/Model.tla"
        cfg_rel = "formal/tlc_small.cfg"
        repo.write_file(spec_rel, "---- MODULE Model ----\n====")
        repo.write_file(cfg_rel, "INIT Init\n")
        repo.write_file(
            VERIFICATION_MANIFEST_PATH,
            '{"obligations":[{"obligation_id":"ob1",'
            f'"spec_path":"{spec_rel}",'
            f'"cfg_path":"{cfg_rel}"'
            "}]}",
        )
        repo.git.add(["formal", VERIFICATION_MANIFEST_PATH],
                     cwd=repo.path,
                     check=True)
        repo.git.commit("seed external cfg manifest", cwd=repo.path, check=True)
        return repo.head_sha(), cfg_rel, VERIFICATION_MANIFEST_PATH

    def test_registered_cfg_outside_verification_dir_deleted_blocked(
            self) -> None:
        with TempGitRepo() as repo:
            base_sha, cfg_rel, mf_rel = self._init_external_cfg_manifest_repo(
                repo)
            provider = GitBlobCommitFileProvider(repo.path)
            repo.git.run_git(["rm", cfg_rel], cwd=repo.path, check=True)
            repo.git.commit("delete registered external cfg",
                            cwd=repo.path,
                            check=True)
            res = check_formal_spec_hygiene(provider, base_sha,
                                            repo.head_sha())
            self.assertFalse(res.ok)
            self.assertIn(cfg_rel, [v.path for v in res.violation_details])
            self.assertTrue(
                any("cannot be deleted" in v.message
                    for v in res.violation_details),
                res.violation_details,
            )
            self.assertEqual(res.resolved_manifest_path, mf_rel)

    def test_registered_cfg_outside_verification_dir_blanked_blocked(
            self) -> None:
        with TempGitRepo() as repo:
            base_sha, cfg_rel, _ = self._init_external_cfg_manifest_repo(repo)
            provider = GitBlobCommitFileProvider(repo.path)
            tip_sha = repo.commit_file(cfg_rel, "",
                                       "blank registered external cfg")
            res = check_formal_spec_hygiene(provider, base_sha, tip_sha)
            self.assertFalse(res.ok)
            self.assertIn(cfg_rel, res.stray_spec_paths)
            self.assertTrue(
                any("Empty or 0-byte" in v.message
                    for v in res.violation_details),
                res.violation_details,
            )

    def test_registered_cfg_outside_verification_dir_symlinked_blocked(
            self) -> None:
        with TempGitRepo() as repo:
            base_sha, cfg_rel, _ = self._init_external_cfg_manifest_repo(repo)
            provider = GitBlobCommitFileProvider(repo.path)
            cfg_full = repo.path / cfg_rel
            cfg_full.unlink()
            try:
                os.symlink("/etc/passwd", cfg_full)
            except OSError as exc:
                self.skipTest(f"symlinks not supported: {exc}")
            repo.git.add([cfg_rel], cwd=repo.path, check=True)
            repo.git.commit("symlink registered external cfg",
                            cwd=repo.path,
                            check=True)
            res = check_formal_spec_hygiene(provider, base_sha,
                                            repo.head_sha())
            self.assertFalse(res.ok)
            self.assertTrue(
                any(v.path == cfg_rel and "120000" in v.message
                    for v in res.violation_details),
                res.violation_details,
            )

    def test_registered_cfg_outside_verification_dir_moved_blocked(
            self) -> None:
        with TempGitRepo() as repo:
            base_sha, cfg_rel, _ = self._init_external_cfg_manifest_repo(repo)
            provider = GitBlobCommitFileProvider(repo.path)
            repo.git.run_git(["mv", cfg_rel, "formal/tlc_renamed.cfg"],
                             cwd=repo.path,
                             check=True)
            repo.git.commit("move registered external cfg",
                            cwd=repo.path,
                            check=True)
            res = check_formal_spec_hygiene(provider, base_sha,
                                            repo.head_sha())
            self.assertFalse(res.ok)
            self.assertTrue(
                any(v.path == cfg_rel and "cannot be deleted" in v.message
                    for v in res.violation_details),
                res.violation_details,
            )

    def test_scan_formal_diffs_tip_cfg_does_not_consult_base_tla(
            self) -> None:
        stub = _StemStubProvider({
            ("base", "stray/Peer.tla"): "---- MODULE Peer ----\n====",
        })
        res = sds.scan_formal_diffs(
            (
                TreeDiffEntry("D", "stray/Peer.tla", None, None, None),
                TreeDiffEntry("A", None, "stray/Peer.cfg", None, None,
                              new_mode="100644"),
            ),
            stub,
            "base",
            "tip",
        )
        self.assertEqual(
            [(e.raw_path, e.is_removed) for e in res.formal_entries],
            [("stray/Peer.tla", True)],
        )
        self.assertEqual(
            [(e.raw_path, e.is_removed) for e in res.cfg_candidates],
            [("stray/Peer.cfg", False)],
        )
        self.assertLessEqual({sha for sha, _ in stub.calls}, {"tip"})
        self.assertTrue(stub.calls)

    def test_scan_formal_diffs_base_cfg_does_not_consult_tip_tla(
            self) -> None:
        stub = _StemStubProvider({
            ("tip", "stray/Other.tla"): "---- MODULE Other ----\n====",
        })
        res = sds.scan_formal_diffs(
            (
                TreeDiffEntry("D", "stray/Other.cfg", None, None, None),
                TreeDiffEntry("A", None, "stray/Other.tla", None, None,
                              new_mode="100644"),
            ),
            stub,
            "base",
            "tip",
        )
        self.assertEqual(
            [(e.raw_path, e.is_removed) for e in res.formal_entries],
            [("stray/Other.tla", False)],
        )
        self.assertEqual(
            [(e.raw_path, e.is_removed) for e in res.cfg_candidates],
            [("stray/Other.cfg", True)],
        )
        self.assertLessEqual({sha for sha, _ in stub.calls}, {"base"})
        self.assertTrue(stub.calls)

    def test_scan_formal_diffs_deleted_cfg_promotes_with_base_sibling_tla(
            self) -> None:
        stub = _StemStubProvider({
            ("base", "stray/BaseOnly.tla"): "---- MODULE BaseOnly ----\n====",
        })
        res = sds.scan_formal_diffs(
            (TreeDiffEntry("D", "stray/BaseOnly.cfg", None, None, None),),
            stub,
            "base",
            "tip",
        )
        self.assertEqual(
            [(e.raw_path, e.is_removed) for e in res.formal_entries],
            [("stray/BaseOnly.cfg", True)],
        )
        self.assertEqual(res.cfg_candidates, ())
        self.assertLessEqual({sha for sha, _ in stub.calls}, {"base"})
        self.assertTrue(stub.calls)

    def test_scan_formal_diffs_promotes_cfg_on_sibling_tla_or_fail_closed_probe(
            self) -> None:
        cfg_entry = (TreeDiffEntry("A", None, "stray/Model.cfg", None, None,
                                   new_mode="100644"),)
        for label, sibling_val in (
                ("lower_tla", "---- MODULE Model ----\n===="),
                ("upper_TLA", "---- MODULE Model ----\n===="),
                ("too_large", BlobTooLargeError("too large",
                                                rel_path="stray/Model.tla",
                                                size_bytes=20,
                                                max_bytes=10)),
                ("uncontained", PathContainmentError("outside")),
        ):
            key = "stray/Model.TLA" if label == "upper_TLA" else "stray/Model.tla"
            with self.subTest(sibling=label):
                stub = _StemStubProvider({("tip", key): sibling_val})
                res = sds.scan_formal_diffs(cfg_entry, stub, "base", "tip")
                self.assertEqual(
                    [(e.raw_path, e.is_removed) for e in res.formal_entries],
                    [("stray/Model.cfg", False)],
                )
                self.assertEqual(res.cfg_candidates, ())
                self.assertLessEqual({sha for sha, _ in stub.calls}, {"tip"})

    def test_scan_formal_diffs_missing_commit_ref_falls_back_to_cfg_candidate(
            self) -> None:
        cfg_entry = (TreeDiffEntry("A", None, "stray/Model.cfg", None, None,
                                   new_mode="100644"),)
        err = CommitFileProviderError("missing commit",
                                      error_code="COMMIT_NOT_FOUND")
        stub = _StemStubProvider({
            ("tip", "stray/Model.tla"): err,
            ("tip", "stray/Model.TLA"): err,
        })
        res = sds.scan_formal_diffs(cfg_entry, stub, "base", "tip")
        self.assertEqual(res.formal_entries, ())
        self.assertEqual(
            [(e.raw_path, e.is_removed) for e in res.cfg_candidates],
            [("stray/Model.cfg", False)],
        )
        self.assertEqual({sha for sha, _ in stub.calls}, {"tip"})
        self.assertEqual(len(stub.calls), 1)

    def test_scan_formal_diffs_propagates_non_missing_tla_probe_errors(
            self) -> None:
        cfg_entry = (TreeDiffEntry("A", None, "stray/Model.cfg", None, None,
                                   new_mode="100644"),)
        for err in (
                CommitFileProviderError("cat-file failed",
                                        error_code="CAT_FILE_FAILED"),
                CommitFileProviderError("bad utf8",
                                        error_code="BLOB_DECODE_ERROR"),
                ValueError("bad max_bytes"),
        ):
            with self.subTest(propagated_err=err):
                stub = _StemStubProvider({
                    ("tip", "stray/Model.tla"): err,
                    ("tip", "stray/Model.TLA"): err,
                })
                with self.assertRaises(type(err)):
                    sds.scan_formal_diffs(cfg_entry, stub, "base", "tip")


if __name__ == "__main__":
    unittest.main()
