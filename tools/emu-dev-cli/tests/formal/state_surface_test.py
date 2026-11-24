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
"""Unit tests and calibration corpora for `lib.formal.state_surface`."""

from __future__ import annotations

from pathlib import Path
import unittest

from core.architecture_policies import DEFAULT_MAX_FILE_LOC
from core.architecture_validators import validate_pure_zero_io_module
from lib.commit_file_provider import GitBlobCommitFileProvider
from lib.dependency_graph import DEP_CAP_EXCEEDED
from lib.formal import (
    state_surface as ss,
    state_surface_comment_scan as ss_scan,
    state_surface_companions as ss_comp,
    state_surface_log_screen as ss_log,
    state_surface_paths as ss_paths,
    state_surface_py_tokens as ss_py_tok,
    state_surface_rings as ss_rings,
    state_surface_signals as ss_sig,
    state_surface_tokens as ss_tok,
    state_surface_types as ss_types,
)
from lib.formal.anchors import FormalGateError, StatefulHunkSpan
from lib.formal.diff_spans import HunkRawLines
from lib.formal.normalizer_types import NormalizationFallbackReason
from lib.formal.state_surface import analyze_state_surface
from lib.formal.state_surface_paths import (
    is_code_or_workflow_path,
    is_test_path,
    is_third_party_or_prebuilt,
    is_workflow_spec_path,
    strip_repo_prefixes,
)
from lib.formal.state_surface_types import (
    StateSurfaceFileDecision,
    StateSurfaceVerdict,
    build_state_surface_verdict,
)
from testlib.commit_provider_stub import StubCommitFileProvider
from testlib.git_repo import TempGitRepo

_FORMAL_DIR = Path(__file__).absolute().parents[2] / "src" / "lib" / "formal"

_STATE_SURFACE_MODULES = (
    (ss, "state_surface.py"),
    (ss_paths, "state_surface_paths.py"),
    (ss_types, "state_surface_types.py"),
    (ss_py_tok, "state_surface_py_tokens.py"),
    (ss_scan, "state_surface_comment_scan.py"),
    (ss_tok, "state_surface_tokens.py"),
    (ss_log, "state_surface_log_screen.py"),
    (ss_sig, "state_surface_signals.py"),
    (ss_comp, "state_surface_companions.py"),
    (ss_rings, "state_surface_rings.py"),
)


class ModuleHygieneAndTypesTest(unittest.TestCase):
    """Verifies `__PURE_ZERO_IO__`, LOC caps, exports, and type invariants."""

    def test_modules_pure_zero_io_loc_and_exports(self) -> None:
        for mod, filename in _STATE_SURFACE_MODULES:
            with self.subTest(module=filename):
                for sym in mod.__all__:
                    self.assertTrue(hasattr(mod, sym), f"{filename}:{sym}")
                path = _FORMAL_DIR / filename
                src = path.read_text(encoding="utf-8")
                self.assertTrue(mod.__PURE_ZERO_IO__)
                self.assertEqual(
                    validate_pure_zero_io_module(src,
                                                 f"src/lib/formal/{filename}"),
                    [],
                )
                loc = len(src.splitlines())
                self.assertLessEqual(loc, DEFAULT_MAX_FILE_LOC, filename)

    def test_path_predicates(self) -> None:
        self.assertEqual(
            strip_repo_prefixes(
                "hardware/google/aemu/tools/emu-dev-cli/src/core/git.py"),
            "src/core/git.py",
        )
        self.assertTrue(is_workflow_spec_path("workflows/demo/workflow.yaml"))
        self.assertTrue(
            is_workflow_spec_path(
                "tools/emu-dev-cli/workflows/sub/workflow.yml"))
        self.assertFalse(is_workflow_spec_path("workflows/demo/other.yaml"))
        self.assertFalse(is_workflow_spec_path(None))
        self.assertFalse(is_workflow_spec_path("/dev/null"))
        self.assertTrue(is_code_or_workflow_path("emulator/foo.cpp"))
        self.assertTrue(is_code_or_workflow_path("pkg/Base128Stream.ts"))
        self.assertTrue(is_code_or_workflow_path("workflows/a/workflow.yml"))
        self.assertFalse(is_code_or_workflow_path("README.md"))
        self.assertFalse(is_code_or_workflow_path("config/settings.yaml"))
        self.assertTrue(is_third_party_or_prebuilt("third_party/zlib/a.c"))
        self.assertTrue(
            is_third_party_or_prebuilt("android/third_party/zlib/a.c"))
        self.assertTrue(is_third_party_or_prebuilt("prebuilts/qt/foo.h"))
        self.assertTrue(
            is_third_party_or_prebuilt(
                "hardware/google/aemu/prebuilts/qt/foo.h"))
        self.assertFalse(is_third_party_or_prebuilt("emulator/foo.cc"))
        self.assertFalse(
            is_third_party_or_prebuilt("src/prebuilts/lavapipe.py"))
        self.assertFalse(
            is_third_party_or_prebuilt(
                "tools/emu-dev-cli/src/prebuilts/lavapipe.py"))
        for test_p in (
                "tests/foo_test.py",
                "src/ui/Base128Stream.test.ts",
                "pkg/SessionTest.kt",
                "pkg/SessionTests.java",
                "pkg/session_test.go",
                "pkg/test_helper.py",
        ):
            with self.subTest(test_path=test_p):
                self.assertTrue(is_test_path(test_p))
        for prod_p in (
                "src/core/git.py",
                "pkg/Runner.kt",
                "pkg/Session.kt",
                None,
                "/dev/null",
        ):
            with self.subTest(prod_path=prod_p):
                self.assertFalse(is_test_path(prod_p))

    def test_file_decision_validation_rejects_invalid_fields(self) -> None:
        bad_value_cases = (
            {
                "rel_path": "a.py",
                "disposition": "bad"
            },
            {
                "rel_path": "a.py",
                "disposition": "stateless_fast_skip",
                "fast_skip_reason": "",
            },
            {
                "rel_path": "a.py",
                "disposition": "stateless_fast_skip",
                "fast_skip_reason": "ok",
                "matched_ring": "ring1",
            },
            {
                "rel_path": "a.py",
                "disposition": "non_state_code",
                "verifier_self_modification": True,
            },
            {
                "rel_path": "a.py",
                "disposition": "stateful",
                "verifier_self_modification": True,
                "matched_ring": "none",
            },
            {
                "rel_path": "a.py",
                "disposition": "stateful",
                "matched_ring": "none",
            },
            {
                "rel_path": "a.py",
                "disposition": "verifier_self_modification",
                "verifier_self_modification": False,
                "matched_ring": "ring2",
            },
            {
                "rel_path": "a.py",
                "disposition": "non_state_code",
                "matched_ring": "ring1",
            },
            {
                "rel_path": "a.py",
                "disposition": "non_state_code",
                "fast_skip_reason": "unexpected",
            },
            {
                "rel_path": "a.py",
                "disposition": "stateless_fast_skip",
                "fast_skip_reason": "ok",
                "fail_closed_detail": "err",
            },
        )
        for kwargs in bad_value_cases:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    StateSurfaceFileDecision(**kwargs)  # type: ignore[arg-type]

        bad_type_cases = (
            {
                "rel_path": "a.py",
                "disposition": "stateful",
                "matched_ring": "ring1",
                "stateful_hunks": ("bad",),
            },
            {
                "rel_path": "a.py",
                "disposition": "stateful",
                "matched_ring": "ring1",
                "normalization_fallback_reason": "bad",
            },
        )
        for kwargs in bad_type_cases:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(TypeError):
                    StateSurfaceFileDecision(**kwargs)  # type: ignore[arg-type]

    def test_file_decision_properties_and_serialization(self) -> None:
        dec = StateSurfaceFileDecision(
            rel_path="a.py",
            disposition="stateful",
            matched_ring="ring1",
            matched_tokens=("mutex_lock",),
            stateful_hunks=(StatefulHunkSpan(file_path="a.py", hunk_index=0),),
            normalization_fallback_reason=(
                NormalizationFallbackReason.TOKEN_SEQUENCE_CHANGED),
            diff_tier="tier_d",
        )
        self.assertTrue(dec.requires_formal_receipt)
        self.assertTrue(dec.is_stateful)
        self.assertFalse(dec.is_fast_skipped)
        self.assertEqual(dec.to_dict()["hunk_count"], 1)

    def test_verdict_build_lookup_and_validation(self) -> None:
        dec = StateSurfaceFileDecision(
            rel_path="a.py",
            disposition="stateful",
            matched_ring="ring1",
            matched_tokens=("mutex_lock",),
            stateful_hunks=(StatefulHunkSpan(file_path="a.py", hunk_index=0),),
            diff_tier="tier_d",
        )
        verdict = build_state_surface_verdict("deadbeef", [dec])
        self.assertEqual(verdict.decision_for("a.py"), dec)
        self.assertIsNone(verdict.decision_for("missing.py"))
        self.assertEqual(verdict.to_dict()["diff_tier"], "tier_d")

        # Direct StateSurfaceVerdict construction derives aggregate fields.
        derived = StateSurfaceVerdict(file_decisions=(dec,))
        self.assertTrue(derived.requires_formal_receipt)
        self.assertFalse(derived.fast_skip_all)
        self.assertEqual(derived.diff_tier, "tier_d")
        self.assertEqual(derived.stateful_files, ("a.py",))
        self.assertEqual(derived.stateful_hunks_by_file["a.py"],
                         dec.stateful_hunks)

        # Explicit mismatched aggregate fields are rejected.
        bad_verdict_cases = (
            {
                "file_decisions": (dec,),
                "requires_formal_receipt": False,
            },
            {
                "file_decisions": (dec,),
                "fast_skip_all": True,
            },
            {
                "file_decisions": (dec,),
                "diff_tier": "tier_a",
            },
            {
                "file_decisions": (dec,),
                "stateful_files": (),
            },
            {
                "stateful_files": ("a.py",),
            },
            {
                "file_decisions": (dec, dec),
            },
        )
        for v_kwargs in bad_verdict_cases:
            with self.subTest(verdict_kwargs=v_kwargs):
                with self.assertRaises(ValueError):
                    StateSurfaceVerdict(**v_kwargs)  # type: ignore[arg-type]

        with self.assertRaises(TypeError):
            StateSurfaceVerdict(
                file_decisions=("bad",))  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            StateSurfaceVerdict(stateful_files="a.py")  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            StateSurfaceVerdict(
                fast_skipped_files=(123,))  # type: ignore[arg-type]

        raw = HunkRawLines(pre_lines={1: "a"}, post_lines={2: "b"})
        with self.assertRaises(TypeError):
            raw.post_lines[3] = "c"  # type: ignore[index]


class TierAndPipelineScreeningTest(unittest.TestCase):
    """Tests Steps 1-6 (Tier A/B/C, Step-1 ProtectedPackageBoundary)."""

    def test_empty_and_malformed_diff_handling(self) -> None:
        empty = analyze_state_surface("   \n")
        self.assertEqual(empty.diff_tier, "tier_a")
        self.assertFalse(empty.requires_formal_receipt)
        self.assertTrue(empty.fast_skip_all)
        with self.assertRaises(FormalGateError):
            analyze_state_surface(123)  # type: ignore[arg-type]
        with self.assertRaises(FormalGateError):
            analyze_state_surface("not a valid diff")
        with self.assertRaises(ValueError):
            analyze_state_surface("",
                                  commit_file_provider=None,
                                  commit_sha="abc")
        with self.assertRaises(ValueError):
            analyze_state_surface(
                "",
                commit_file_provider=StubCommitFileProvider(),
                commit_sha="",
            )

    def test_tier_a_fast_skips_and_mode_change(self) -> None:
        diff = ("diff --git a/README.md b/README.md\n"
                "--- a/README.md\n"
                "+++ b/README.md\n"
                "@@ -1 +1 @@\n"
                "-Helo\n"
                "+Hello\n"
                "diff --git a/config/settings.yaml b/config/settings.yaml\n"
                "--- a/config/settings.yaml\n"
                "+++ b/config/settings.yaml\n"
                "@@ -1 +1 @@\n"
                "-desc: old\n"
                "+desc: new\n"
                "diff --git a/scripts/run.sh b/scripts/run.sh\n"
                "old mode 100644\n"
                "new mode 100755\n")
        verdict = analyze_state_surface(diff)
        self.assertEqual(verdict.diff_tier, "tier_a")
        self.assertFalse(verdict.requires_formal_receipt)
        self.assertTrue(verdict.fast_skip_all)
        self.assertEqual(
            verdict.decision_for("README.md").fast_skip_reason,
            "non_code_non_workflow_path",
        )
        self.assertEqual(
            verdict.decision_for("scripts/run.sh").fast_skip_reason,
            "empty_line_delta",
        )

    def test_step1_protected_boundary_catches_non_code_and_tests(self) -> None:
        diff = (
            "diff --git a/tools/emu-dev-cli/harness/plugin/hooks.json "
            "b/tools/emu-dev-cli/harness/plugin/hooks.json\n"
            "--- a/tools/emu-dev-cli/harness/plugin/hooks.json\n"
            "+++ b/tools/emu-dev-cli/harness/plugin/hooks.json\n"
            "@@ -1 +1 @@\n"
            '-{"a": 1}\n'
            '+{"a": 2}\n'
            "diff --git a/tools/emu-dev-cli/AGENTS.md "
            "b/tools/emu-dev-cli/AGENTS.md\n"
            "--- a/tools/emu-dev-cli/AGENTS.md\n"
            "+++ b/tools/emu-dev-cli/AGENTS.md\n"
            "@@ -1 +1 @@\n"
            "-old\n"
            "+new\n"
            "diff --git a/tools/emu-dev-cli/BUILD.bazel "
            "b/tools/emu-dev-cli/BUILD.bazel\n"
            "--- a/tools/emu-dev-cli/BUILD.bazel\n"
            "+++ b/tools/emu-dev-cli/BUILD.bazel\n"
            "@@ -1 +1 @@\n"
            "-# a\n"
            "+# b\n"
            "diff --git a/tools/emu-dev-cli/tests/formal/manifest_test.py "
            "b/tools/emu-dev-cli/tests/formal/manifest_test.py\n"
            "--- a/tools/emu-dev-cli/tests/formal/manifest_test.py\n"
            "+++ b/tools/emu-dev-cli/tests/formal/manifest_test.py\n"
            "@@ -1 +1 @@\n"
            "-# c\n"
            "+# d\n"
            "diff --git a/tools/emu-dev-cli/harness/plugin/third_party/p/x.py "
            "b/tools/emu-dev-cli/harness/plugin/third_party/p/x.py\n"
            "--- a/tools/emu-dev-cli/harness/plugin/third_party/p/x.py\n"
            "+++ b/tools/emu-dev-cli/harness/plugin/third_party/p/x.py\n"
            "@@ -1 +1 @@\n"
            "-# e\n"
            "+# f\n")
        verdict = analyze_state_surface(diff)
        self.assertTrue(verdict.verifier_self_modification)
        self.assertTrue(verdict.requires_formal_receipt)
        self.assertEqual(verdict.diff_tier, "tier_d")
        self.assertEqual(len(verdict.verifier_self_modification_files), 5)
        for p in verdict.verifier_self_modification_files:
            with self.subTest(path=p):
                dec = verdict.decision_for(p)
                self.assertEqual(dec.disposition, "verifier_self_modification")
                self.assertEqual(dec.matched_ring, "ring2")
                self.assertEqual(dec.stateful_hunks[0].ring, "ring2")

    def test_step1_architecture_policies_and_protected_ring1_and_leaves(
            self) -> None:
        diff = ("diff --git a/src/core/architecture_policies.py "
                "b/src/core/architecture_policies.py\n"
                "--- a/src/core/architecture_policies.py\n"
                "+++ b/src/core/architecture_policies.py\n"
                "@@ -1 +1 @@\n"
                '-RAW = {"RAW_SUBPROCESS_CEILINGS": 43}\n'
                '+RAW = {"RAW_SUBPROCESS_CEILINGS": 42}\n'
                "diff --git a/src/core/context.py b/src/core/context.py\n"
                "--- a/src/core/context.py\n"
                "+++ b/src/core/context.py\n"
                "@@ -3 +3 @@\n"
                "-    pass\n"
                "+    mu = threading.Lock()\n"
                "diff --git a/src/commands/screencast.py "
                "b/src/commands/screencast.py\n"
                "--- a/src/commands/screencast.py\n"
                "+++ b/src/commands/screencast.py\n"
                "@@ -1 +1 @@\n"
                "-# old\n"
                "+# new\n")
        verdict = analyze_state_surface(
            diff,
            pre_texts={
                "src/core/architecture_policies.py":
                    'RAW = {"RAW_SUBPROCESS_CEILINGS": 43}\n',
                "src/core/context.py":
                    "import threading\ndef run():\n    pass\n",
                "src/commands/screencast.py":
                    "# old\nX = 1\n",
            },
            post_texts={
                "src/core/architecture_policies.py":
                    'RAW = {"RAW_SUBPROCESS_CEILINGS": 42}\n',
                "src/core/context.py":
                    "import threading\ndef run():\n"
                    "    mu = threading.Lock()\n",
                "src/commands/screencast.py":
                    "# new\nX = 1\n",
            },
        )
        pol = verdict.decision_for("src/core/architecture_policies.py")
        self.assertEqual(pol.disposition, "verifier_self_modification")
        self.assertEqual(pol.matched_ring, "ring2")
        ctx = verdict.decision_for("src/core/context.py")
        self.assertEqual(ctx.disposition, "stateful")
        self.assertEqual(ctx.matched_ring, "ring1")
        self.assertTrue(ctx.verifier_self_modification)
        leaf = verdict.decision_for("src/commands/screencast.py")
        self.assertEqual(leaf.disposition, "stateless_fast_skip")
        self.assertFalse(leaf.verifier_self_modification)

    def test_step4_third_party_test_and_rename_out_of_test(self) -> None:
        diff = ("diff --git a/third_party/lib/codec.cc "
                "b/third_party/lib/codec.cc\n"
                "--- a/third_party/lib/codec.cc\n"
                "+++ b/third_party/lib/codec.cc\n"
                "@@ -1 +1 @@\n"
                "-int a = 1;\n"
                "+std::mutex m;\n"
                "diff --git a/tests/unit_test.py b/tests/unit_test.py\n"
                "--- a/tests/unit_test.py\n"
                "+++ b/tests/unit_test.py\n"
                "@@ -1 +1 @@\n"
                "-x = 1\n"
                "+x = 2\n"
                "diff --git a/tests/moved.py b/src/commands/moved.py\n"
                "similarity index 80%\n"
                "rename from tests/moved.py\n"
                "rename to src/commands/moved.py\n"
                "--- a/tests/moved.py\n"
                "+++ b/src/commands/moved.py\n"
                "@@ -1 +1 @@\n"
                "-def helper(): return 1\n"
                "+def helper(): return 2\n")
        verdict = analyze_state_surface(
            diff,
            pre_texts={"tests/moved.py": "def helper(): return 1\n"},
            post_texts={"src/commands/moved.py": "def helper(): return 2\n"},
        )
        self.assertEqual(
            verdict.decision_for("third_party/lib/codec.cc").fast_skip_reason,
            "third_party_or_prebuilt",
        )
        self.assertEqual(
            verdict.decision_for("tests/unit_test.py").fast_skip_reason,
            "test_only_path",
        )
        self.assertEqual(
            verdict.decision_for("src/commands/moved.py").disposition,
            "non_state_code",
        )

    def test_src_prebuilts_not_fast_skipped_and_ring1_detected(self) -> None:
        path = "tools/emu-dev-cli/src/prebuilts/lavapipe.py"
        diff = (f"diff --git a/{path} b/{path}\n"
                f"--- a/{path}\n"
                f"+++ b/{path}\n"
                "@@ -2 +2 @@\n"
                "-_LOCK = None\n"
                "+_LOCK = threading.Lock()\n")
        verdict = analyze_state_surface(
            diff,
            pre_texts={path: "import threading\n_LOCK = None\n"},
            post_texts={path: "import threading\n_LOCK = threading.Lock()\n"},
        )
        dec = verdict.decision_for(path)
        self.assertEqual(dec.disposition, "stateful")
        self.assertEqual(dec.matched_ring, "ring1")
        self.assertIn("mutex_lock", dec.matched_tokens)
        self.assertEqual(dec.diff_tier, "tier_d")
        self.assertFalse(dec.is_fast_skipped)

    def test_step3_100pct_rename_and_copy_from_test_or_third_party(
            self) -> None:
        diff = ("diff --git a/tests/moved_100.py b/src/commands/moved_100.py\n"
                "similarity index 100%\n"
                "rename from tests/moved_100.py\n"
                "rename to src/commands/moved_100.py\n"
                "diff --git a/third_party/lib/codec.cc b/emulator/codec.cc\n"
                "similarity index 100%\n"
                "copy from third_party/lib/codec.cc\n"
                "copy to emulator/codec.cc\n")
        for use_blobs in (False, True):
            with self.subTest(use_blobs=use_blobs):
                verdict = analyze_state_surface(
                    diff,
                    pre_texts=({
                        "tests/moved_100.py": "def f(): return 1\n",
                        "third_party/lib/codec.cc": "int f() { return 1; }\n",
                    } if use_blobs else None),
                    post_texts=({
                        "src/commands/moved_100.py": "def f(): return 1\n",
                        "emulator/codec.cc": "int f() { return 1; }\n",
                    } if use_blobs else None),
                )
                for path in ("src/commands/moved_100.py", "emulator/codec.cc"):
                    dec = verdict.decision_for(path)
                    self.assertFalse(dec.is_fast_skipped)
                    self.assertEqual(dec.fast_skip_reason, "")
                    self.assertEqual(dec.disposition, "non_state_code")
                    self.assertEqual(dec.diff_tier, "tier_c")

    def test_100pct_rename_and_copy_to_test_or_third_party_stateless(
            self) -> None:
        diff = ("diff --git a/src/commands/moved_100.py b/tests/moved_100.py\n"
                "similarity index 100%\n"
                "rename from src/commands/moved_100.py\n"
                "rename to tests/moved_100.py\n"
                "diff --git a/emulator/codec.cc b/third_party/lib/codec.cc\n"
                "similarity index 100%\n"
                "copy from emulator/codec.cc\n"
                "copy to third_party/lib/codec.cc\n")
        verdict = analyze_state_surface(
            diff,
            pre_texts={
                "src/commands/moved_100.py": "def f(): return 1\n",
                "emulator/codec.cc": "int f() { return 1; }\n",
            },
            post_texts={
                "tests/moved_100.py": "def f(): return 1\n",
                "third_party/lib/codec.cc": "int f() { return 1; }\n",
            },
        )
        for path in ("tests/moved_100.py", "third_party/lib/codec.cc"):
            dec = verdict.decision_for(path)
            self.assertFalse(dec.is_fast_skipped)
            self.assertEqual(dec.disposition, "non_state_code")
            self.assertEqual(dec.diff_tier, "tier_c")

    def test_100pct_cross_boundary_rename_copy_ring1_both_directions(
            self) -> None:
        diff = ("diff --git a/tests/lock.py b/src/commands/lock.py\n"
                "similarity index 100%\n"
                "rename from tests/lock.py\n"
                "rename to src/commands/lock.py\n"
                "diff --git a/emulator/lock.cc b/third_party/lib/lock.cc\n"
                "similarity index 100%\n"
                "rename from emulator/lock.cc\n"
                "rename to third_party/lib/lock.cc\n"
                "diff --git a/third_party/lib/codec.cc b/emulator/codec.cc\n"
                "similarity index 100%\n"
                "copy from third_party/lib/codec.cc\n"
                "copy to emulator/codec.cc\n")
        py_src = "import threading\nmu = threading.Lock()\n"
        cc_src = "absl::Mutex mu_;\n"
        verdict = analyze_state_surface(
            diff,
            pre_texts={
                "tests/lock.py": py_src,
                "emulator/lock.cc": cc_src,
                "third_party/lib/codec.cc": cc_src,
            },
            post_texts={
                "src/commands/lock.py": py_src,
                "third_party/lib/lock.cc": cc_src,
                "emulator/codec.cc": cc_src,
            },
        )
        for path in ("src/commands/lock.py", "third_party/lib/lock.cc",
                     "emulator/codec.cc"):
            with self.subTest(path=path):
                dec = verdict.decision_for(path)
                self.assertEqual(dec.disposition, "stateful")
                self.assertEqual(dec.matched_ring, "ring1")
                self.assertIn("mutex_lock", dec.matched_tokens)
                self.assertEqual(dec.diff_tier, "tier_d")

    def test_100pct_cross_boundary_rename_copy_ring2_with_carrier(self) -> None:
        diff = ("diff --git a/tests/helper.cc b/emulator/helper.cc\n"
                "similarity index 100%\n"
                "rename from tests/helper.cc\n"
                "rename to emulator/helper.cc\n"
                "diff --git a/pkg/Step.kt b/tests/Step.kt\n"
                "similarity index 100%\n"
                "copy from pkg/Step.kt\n"
                "copy to tests/Step.kt\n")
        cc_src = "void Run(int x) {\n  if (x > 0) return;\n}\n"
        kt_src = "fun step(x: Int) {\n  if (x > 0) return\n}\n"
        provider = StubCommitFileProvider(
            pre_blobs={
                "tests/helper.cc": cc_src,
                "emulator/helper.h": "class H { absl::Mutex mu_; };\n",
                "pkg/Step.kt": kt_src,
                "pkg/StateHolder.kt": "val flow = MutableStateFlow(0)\n",
            },
            post_blobs={
                "emulator/helper.cc": cc_src,
                "emulator/helper.h": "class H { absl::Mutex mu_; };\n",
                "tests/Step.kt": kt_src,
                "pkg/StateHolder.kt": "val flow = MutableStateFlow(0)\n",
            },
            glob_map={"pkg/*": ("pkg/StateHolder.kt",)},
        )
        verdict = analyze_state_surface(
            diff,
            commit_file_provider=provider,
            commit_sha="12345678",
        )
        cc_dec = verdict.decision_for("emulator/helper.cc")
        self.assertEqual(cc_dec.disposition, "stateful")
        self.assertEqual(cc_dec.matched_ring, "ring2")
        self.assertIn("emulator/helper.h", cc_dec.companion_carrier_paths)
        kt_dec = verdict.decision_for("tests/Step.kt")
        self.assertEqual(kt_dec.disposition, "stateful")
        self.assertEqual(kt_dec.matched_ring, "ring2")
        self.assertIn("pkg/StateHolder.kt", kt_dec.companion_carrier_paths)

    def test_nonempty_hunk_cross_boundary_log_only_ring1(self) -> None:
        diff = ("diff --git a/tests/worker.cc b/emulator/worker.cc\n"
                "similarity index 85%\n"
                "rename from tests/worker.cc\n"
                "rename to emulator/worker.cc\n"
                "--- a/tests/worker.cc\n"
                "+++ b/emulator/worker.cc\n"
                "@@ -2 +2 @@\n"
                '-  LOG(INFO) << "old msg";\n'
                '+  LOG(INFO) << "new msg";\n'
                "diff --git a/third_party/lib/w.py b/src/commands/w.py\n"
                "similarity index 80%\n"
                "copy from third_party/lib/w.py\n"
                "copy to src/commands/w.py\n"
                "--- a/third_party/lib/w.py\n"
                "+++ b/src/commands/w.py\n"
                "@@ -1 +1 @@\n"
                "-VERSION = 1\n"
                "+VERSION = 2\n"
                "diff --git a/emulator/guard.cc b/tests/guard.cc\n"
                "similarity index 85%\n"
                "rename from emulator/guard.cc\n"
                "rename to tests/guard.cc\n"
                "--- a/emulator/guard.cc\n"
                "+++ b/tests/guard.cc\n"
                "@@ -2 +2 @@\n"
                '-  LOG(INFO) << "a";\n'
                '+  LOG(INFO) << "b";\n')
        verdict = analyze_state_surface(
            diff,
            pre_texts={
                "tests/worker.cc": ('class W { absl::Mutex mu_; void f() {\n'
                                    '  LOG(INFO) << "old msg";\n}};\n'),
                "third_party/lib/w.py":
                    "VERSION = 1\nimport threading\nlock = threading.Lock()\n",
                "emulator/guard.cc": ('class G { absl::Mutex mu_; void f() {\n'
                                      '  LOG(INFO) << "a";\n}};\n'),
            },
            post_texts={
                "emulator/worker.cc": ('class W { absl::Mutex mu_; void f() {\n'
                                       '  LOG(INFO) << "new msg";\n}};\n'),
                "src/commands/w.py":
                    "VERSION = 2\nimport threading\nlock = threading.Lock()\n",
                "tests/guard.cc": ('class G { absl::Mutex mu_; void f() {\n'
                                   '  LOG(INFO) << "b";\n}};\n'),
            },
        )
        for path in ("emulator/worker.cc", "src/commands/w.py",
                     "tests/guard.cc"):
            with self.subTest(path=path):
                dec = verdict.decision_for(path)
                self.assertEqual(dec.disposition, "stateful")
                self.assertFalse(dec.is_fast_skipped)
                self.assertEqual(dec.matched_ring, "ring1")
                self.assertIn("mutex_lock", dec.matched_tokens)
                self.assertEqual(dec.diff_tier, "tier_d")
                self.assertEqual(len(dec.stateful_hunks), 1)
                self.assertEqual(dec.stateful_hunks[0].hunk_index, 0)
                self.assertEqual(dec.stateful_hunks[0].ring, "ring1")

    def test_nonempty_hunk_cross_boundary_log_only_ring2_and_clean(
            self) -> None:
        diff = ("diff --git a/tests/helper.cc b/emulator/helper.cc\n"
                "similarity index 85%\n"
                "rename from tests/helper.cc\n"
                "rename to emulator/helper.cc\n"
                "--- a/tests/helper.cc\n"
                "+++ b/emulator/helper.cc\n"
                "@@ -3 +3 @@\n"
                '-  LOG(INFO) << "old";\n'
                '+  LOG(INFO) << "new";\n'
                "diff --git a/pkg/Step.kt b/tests/Step.kt\n"
                "similarity index 85%\n"
                "copy from pkg/Step.kt\n"
                "copy to tests/Step.kt\n"
                "--- a/pkg/Step.kt\n"
                "+++ b/tests/Step.kt\n"
                "@@ -1 +1 @@\n"
                '-const val TAG = "old"\n'
                '+const val TAG = "new"\n'
                "diff --git a/tests/clean.cc b/emulator/clean.cc\n"
                "similarity index 85%\n"
                "rename from tests/clean.cc\n"
                "rename to emulator/clean.cc\n"
                "--- a/tests/clean.cc\n"
                "+++ b/emulator/clean.cc\n"
                "@@ -2 +2 @@\n"
                '-  LOG(INFO) << "a";\n'
                '+  LOG(INFO) << "b";\n')
        provider = StubCommitFileProvider(
            pre_blobs={
                "tests/helper.cc": ('void Run(int x) {\n  if (x > 0) return;\n'
                                    '  LOG(INFO) << "old";\n}\n'),
                "emulator/helper.h": "class H { absl::Mutex mu_; };\n",
                "pkg/Step.kt": ('const val TAG = "old"\n'
                                "fun step(x: Int) { if (x > 0) return }\n"),
                "pkg/StateHolder.kt": "val flow = MutableStateFlow(0)\n",
                "tests/clean.cc": ('void Ping() {\n  LOG(INFO) << "a";\n}\n'),
            },
            post_blobs={
                "emulator/helper.cc": ('void Run(int x) {\n'
                                       '  if (x > 0) return;\n'
                                       '  LOG(INFO) << "new";\n}\n'),
                "emulator/helper.h":
                    "class H { absl::Mutex mu_; };\n",
                "tests/Step.kt": ('const val TAG = "new"\n'
                                  "fun step(x: Int) { if (x > 0) return }\n"),
                "pkg/StateHolder.kt":
                    "val flow = MutableStateFlow(0)\n",
                "emulator/clean.cc": ('void Ping() {\n'
                                      '  LOG(INFO) << "b";\n}\n'),
            },
            glob_map={"pkg/*": ("pkg/StateHolder.kt",)},
        )
        verdict = analyze_state_surface(
            diff,
            commit_file_provider=provider,
            commit_sha="12345678",
        )
        cc_dec = verdict.decision_for("emulator/helper.cc")
        self.assertEqual(cc_dec.disposition, "stateful")
        self.assertEqual(cc_dec.matched_ring, "ring2")
        self.assertIn("control_flow", cc_dec.matched_tokens)
        self.assertIn("emulator/helper.h", cc_dec.companion_carrier_paths)
        self.assertEqual(len(cc_dec.stateful_hunks), 1)
        self.assertEqual(cc_dec.stateful_hunks[0].ring, "ring2")

        kt_dec = verdict.decision_for("tests/Step.kt")
        self.assertEqual(kt_dec.disposition, "stateful")
        self.assertEqual(kt_dec.matched_ring, "ring2")
        self.assertIn("pkg/StateHolder.kt", kt_dec.companion_carrier_paths)
        self.assertEqual(len(kt_dec.stateful_hunks), 1)
        self.assertEqual(kt_dec.stateful_hunks[0].ring, "ring2")

        clean_dec = verdict.decision_for("emulator/clean.cc")
        self.assertFalse(clean_dec.is_fast_skipped)
        self.assertEqual(clean_dec.disposition, "non_state_code")
        self.assertEqual(clean_dec.diff_tier, "tier_c")

    def test_step6_pure_log_wording_vs_state_string_mutation(self) -> None:
        diff = ("diff --git a/emulator/log_only.cc b/emulator/log_only.cc\n"
                "--- a/emulator/log_only.cc\n"
                "+++ b/emulator/log_only.cc\n"
                "@@ -2 +2 @@\n"
                '-  LOG(INFO) << "Old msg";\n'
                '+  LOG(INFO) << "New msg";\n'
                "diff --git a/emulator/state_cmp.cc b/emulator/state_cmp.cc\n"
                "--- a/emulator/state_cmp.cc\n"
                "+++ b/emulator/state_cmp.cc\n"
                "@@ -2 +2 @@\n"
                '-  if (state_ == "IDLE") return;\n'
                '+  if (state_ == "RUNNING") return;\n')
        verdict = analyze_state_surface(
            diff,
            pre_texts={
                "emulator/log_only.cc":
                    'void f() {\n  LOG(INFO) << "Old msg";\n}\n',
                "emulator/state_cmp.cc":
                    'void f() {\n  if (state_ == "IDLE") return;\n}\n',
            },
            post_texts={
                "emulator/log_only.cc":
                    'void f() {\n  LOG(INFO) << "New msg";\n}\n',
                "emulator/state_cmp.cc":
                    'void f() {\n  if (state_ == "RUNNING") return;\n}\n',
            },
        )
        log_dec = verdict.decision_for("emulator/log_only.cc")
        self.assertEqual(log_dec.fast_skip_reason, "pure_log_or_string_wording")
        self.assertEqual(log_dec.diff_tier, "tier_b")
        state_dec = verdict.decision_for("emulator/state_cmp.cc")
        self.assertEqual(state_dec.disposition, "stateful")
        self.assertEqual(state_dec.matched_ring, "ring1")

    def test_step6_rejects_log_wording_bypass_vectors(self) -> None:
        cases = (
            (
                "py_fstring",
                "src/a.py",
                'logger.info(f"x={compute(\'a\')}")\n',
                'logger.info(f"x={compute(\'b\')}")\n',
            ),
            (
                "py_braces",
                "src/b.py",
                'logger.info("x={a}")\n',
                'logger.info("x={b}")\n',
            ),
            (
                "kt_dollar_interp",
                "pkg/Log.kt",
                'fun f(a: Int) {\n  Log.d("T", "v=$a")\n}\n',
                'fun f(a: Int) {\n  Log.d("T", "w=$a")\n}\n',
            ),
            (
                "cpp_chained_semicolon",
                "emu/a.cc",
                'void f() {\n  LOG(INFO) << "a"; run("1");\n}\n',
                'void f() {\n  LOG(INFO) << "b"; run("2");\n}\n',
            ),
            (
                "cpp_unclosed_block_comment",
                "emu/c.cc",
                'void f() {\n  LOG(INFO) << "a"; /* open\n}\n',
                'void f() {\n  LOG(INFO) << "b"; /* open\n}\n',
            ),
            (
                "js_ternary",
                "ui/a.ts",
                'console.log(ok ? "a" : "b");\n',
                'console.log(ok ? "c" : "d");\n',
            ),
            (
                "nested_call_in_log",
                "src/c.py",
                'logger.info(compute("a"))\n',
                'logger.info(compute("b"))\n',
            ),
        )
        for name, path, pre, post in cases:
            with self.subTest(case=name):
                pre_lines = pre.splitlines()
                post_lines = post.splitlines()
                ln = 2 if len(pre_lines) > 1 else 1
                diff = (f"diff --git a/{path} b/{path}\n"
                        f"--- a/{path}\n"
                        f"+++ b/{path}\n"
                        f"@@ -{ln} +{ln} @@\n"
                        f"-{pre_lines[ln - 1]}\n"
                        f"+{post_lines[ln - 1]}\n")
                verdict = analyze_state_surface(
                    diff,
                    pre_texts={path: pre},
                    post_texts={path: post},
                )
                dec = verdict.decision_for(path)
                self.assertFalse(dec.is_fast_skipped)
                self.assertNotEqual(dec.fast_skip_reason,
                                    "pure_log_or_string_wording")

    def test_step6_rejects_python_multiline_string_resembling_logger_call(
            self) -> None:
        pre_doc = ('DOC = """\n'
                   'logger.info("old message")\n'
                   '"""\n')
        post_doc = ('DOC = """\n'
                    'logger.info("new message")\n'
                    '"""\n')
        diff_doc = ("diff --git a/src/doc_const.py b/src/doc_const.py\n"
                    "--- a/src/doc_const.py\n"
                    "+++ b/src/doc_const.py\n"
                    "@@ -2 +2 @@\n"
                    '-logger.info("old message")\n'
                    '+logger.info("new message")\n')
        verdict = analyze_state_surface(
            diff_doc,
            pre_texts={"src/doc_const.py": pre_doc},
            post_texts={"src/doc_const.py": post_doc},
        )
        dec = verdict.decision_for("src/doc_const.py")
        self.assertFalse(dec.is_fast_skipped)
        self.assertNotEqual(dec.fast_skip_reason, "pure_log_or_string_wording")
        self.assertEqual(dec.disposition, "non_state_code")

        pre_real = ('def run(logger):\n'
                    '    logger.info("old message")\n')
        post_real = ('def run(logger):\n'
                     '    logger.info("new message")\n')
        diff_real = ("diff --git a/src/real_log.py b/src/real_log.py\n"
                     "--- a/src/real_log.py\n"
                     "+++ b/src/real_log.py\n"
                     "@@ -2 +2 @@\n"
                     '-    logger.info("old message")\n'
                     '+    logger.info("new message")\n')
        real_verdict = analyze_state_surface(
            diff_real,
            pre_texts={"src/real_log.py": pre_real},
            post_texts={"src/real_log.py": post_real},
        )
        self.assertEqual(
            real_verdict.decision_for("src/real_log.py").fast_skip_reason,
            "pure_log_or_string_wording",
        )

    def test_step6_rejects_clike_multiline_raw_and_template_strings(
            self) -> None:
        raw_cases = (
            (
                "go_raw_string",
                "pkg/doc.go",
                'package p\nconst doc = `\nlogger.info("old message")\n`\n',
                'package p\nconst doc = `\nlogger.info("new message")\n`\n',
                3,
            ),
            (
                "cpp_raw_string",
                "emu/doc.cc",
                'const char* kDoc = R"d(\nlogger.info("old message")\n)d";\n',
                'const char* kDoc = R"d(\nlogger.info("new message")\n)d";\n',
                2,
            ),
            (
                "kotlin_raw_string",
                "pkg/Doc.kt",
                'val doc = """\nlogger.info("old message")\n"""\n',
                'val doc = """\nlogger.info("new message")\n"""\n',
                2,
            ),
            (
                "kotlin_raw_interp",
                "pkg/DocInterp.kt",
                'val doc = """\nlogger.info("old message")\n${x}\n"""\n',
                'val doc = """\nlogger.info("new message")\n${x}\n"""\n',
                2,
            ),
            (
                "ts_template_literal",
                "ui/doc.ts",
                'const doc = `\nlogger.info("old message")\n`;\n',
                'const doc = `\nlogger.info("new message")\n`;\n',
                2,
            ),
            (
                "ts_template_same_line_interp",
                "ui/doc_interp.ts",
                'const doc = `\nlogger.info("old message") /* ${x} */\n`;\n',
                'const doc = `\nlogger.info("new message") /* ${x} */\n`;\n',
                2,
            ),
        )
        for name, path, pre, post, ln in raw_cases:
            with self.subTest(raw_case=name):
                pre_line = pre.splitlines()[ln - 1]
                post_line = post.splitlines()[ln - 1]
                diff = (f"diff --git a/{path} b/{path}\n"
                        f"--- a/{path}\n+++ b/{path}\n"
                        f"@@ -{ln} +{ln} @@\n-{pre_line}\n+{post_line}\n")
                verdict = analyze_state_surface(
                    diff,
                    pre_texts={path: pre},
                    post_texts={path: post},
                )
                dec = verdict.decision_for(path)
                self.assertFalse(dec.is_fast_skipped)
                self.assertNotEqual(dec.fast_skip_reason,
                                    "pure_log_or_string_wording")
                self.assertEqual(dec.disposition, "non_state_code")

        real_cases = (
            (
                "go_fmt_println",
                "pkg/real.go",
                'package p\nfunc f() {\n  fmt.Println("old message")\n}\n',
                'package p\nfunc f() {\n  fmt.Println("new message")\n}\n',
                3,
            ),
            (
                "cpp_log_info",
                "emu/real.cc",
                'void f() {\n  LOG(INFO) << "old message";\n}\n',
                'void f() {\n  LOG(INFO) << "new message";\n}\n',
                2,
            ),
            (
                "kotlin_log_d",
                "pkg/Real.kt",
                'fun f() {\n  Log.d("T", "old message")\n}\n',
                'fun f() {\n  Log.d("T", "new message")\n}\n',
                2,
            ),
            (
                "ts_console_log",
                "ui/real.ts",
                'function f() {\n  console.log("old message");\n}\n',
                'function f() {\n  console.log("new message");\n}\n',
                2,
            ),
        )
        for name, path, pre, post, ln in real_cases:
            with self.subTest(real_case=name):
                pre_line = pre.splitlines()[ln - 1]
                post_line = post.splitlines()[ln - 1]
                diff = (f"diff --git a/{path} b/{path}\n"
                        f"--- a/{path}\n+++ b/{path}\n"
                        f"@@ -{ln} +{ln} @@\n-{pre_line}\n+{post_line}\n")
                verdict = analyze_state_surface(
                    diff,
                    pre_texts={path: pre},
                    post_texts={path: post},
                )
                self.assertEqual(
                    verdict.decision_for(path).fast_skip_reason,
                    "pure_log_or_string_wording",
                )


class TwoRingAndCompanionDetectionTest(unittest.TestCase):
    """Tests Ring-1/Ring-2 detection, deletions, companions, and >1MiB."""

    def test_ring1_pure_minus_and_whole_file_deletions(self) -> None:
        diff = ("diff --git a/emulator/guard.cc b/emulator/guard.cc\n"
                "--- a/emulator/guard.cc\n"
                "+++ b/emulator/guard.cc\n"
                "@@ -2,2 +1,0 @@\n"
                "-  if (closed_) return;\n"
                "-  std::lock_guard<std::mutex> lock(mu_);\n"
                "diff --git a/emulator/deleted_state.py "
                "b/emulator/deleted_state.py\n"
                "deleted file mode 100644\n"
                "--- a/emulator/deleted_state.py\n"
                "+++ /dev/null\n"
                "@@ -1,2 +0,0 @@\n"
                "-class Session:\n"
                "-    lock = threading.Lock()\n")
        verdict = analyze_state_surface(
            diff,
            pre_texts={
                "emulator/guard.cc":
                    ("void f() {\n  if (closed_) return;\n"
                     "  std::lock_guard<std::mutex> lock(mu_);\n}\n"),
                "emulator/deleted_state.py":
                    "class Session:\n    lock = threading.Lock()\n",
            },
            post_texts={"emulator/guard.cc": "void f() {\n}\n"},
        )
        g = verdict.decision_for("emulator/guard.cc")
        self.assertEqual(g.disposition, "stateful")
        self.assertEqual(g.matched_ring, "ring1")
        d = verdict.decision_for("emulator/deleted_state.py")
        self.assertEqual(d.disposition, "stateful")
        self.assertTrue(d.is_file_deletion)
        self.assertTrue(d.stateful_hunks[0].is_file_deletion)

    def test_ring2_control_flow_and_import_and_preprocessor_in_carrier(
            self) -> None:
        diff = ("diff --git a/emulator/session.cc b/emulator/session.cc\n"
                "--- a/emulator/session.cc\n"
                "+++ b/emulator/session.cc\n"
                "@@ -1 +1 @@\n"
                '-#include "safe.h"\n'
                '+#include "unsafe.h"\n'
                "@@ -3 +3 @@\n"
                "-  int x = 1;\n"
                "+  if (count > 3) return;\n"
                "diff --git a/emulator/session.py b/emulator/session.py\n"
                "--- a/emulator/session.py\n"
                "+++ b/emulator/session.py\n"
                "@@ -1,0 +2 @@\n"
                "+import register_hooks\n"
                "diff --git a/emulator/stateless.cc b/emulator/stateless.cc\n"
                "--- a/emulator/stateless.cc\n"
                "+++ b/emulator/stateless.cc\n"
                "@@ -1 +1 @@\n"
                '-#include "a.h"\n'
                '+#include "b.h"\n'
                "@@ -3 +3 @@\n"
                "-  return x;\n"
                "+  if (x > 1) return x;\n")
        verdict = analyze_state_surface(
            diff,
            pre_texts={
                "emulator/session.cc":
                    ('#include "safe.h"\n'
                     "class S { absl::Mutex mu_; void f() {\n"
                     "  int x = 1;\n}};\n"),
                "emulator/session.py":
                    "import threading\nlock = threading.Lock()\n",
                "emulator/stateless.cc":
                    '#include "a.h"\nint f(int x) {\n  return x;\n}\n',
            },
            post_texts={
                "emulator/session.cc":
                    ('#include "unsafe.h"\n'
                     "class S { absl::Mutex mu_; void f() {\n"
                     "  if (count > 3) return;\n}};\n"),
                "emulator/session.py": ("import threading\n"
                                        "import register_hooks\n"
                                        "lock = threading.Lock()\n"),
                "emulator/stateless.cc": ('#include "b.h"\nint f(int x) {\n'
                                          "  if (x > 1) return x;\n}\n"),
            },
        )
        cc = verdict.decision_for("emulator/session.cc")
        self.assertEqual(cc.disposition, "stateful")
        self.assertEqual(cc.matched_ring, "ring2")
        self.assertIn("import_or_preprocessor", cc.matched_tokens)
        self.assertIn("control_flow", cc.matched_tokens)
        py = verdict.decision_for("emulator/session.py")
        self.assertEqual(py.disposition, "stateful")
        self.assertEqual(py.matched_ring, "ring2")
        st = verdict.decision_for("emulator/stateless.cc")
        self.assertEqual(st.disposition, "non_state_code")
        self.assertEqual(st.diff_tier, "tier_c")

    def test_ring2_companion_headers_and_hop1_siblings_via_provider(
            self) -> None:
        diff = ("diff --git a/emulator/foo.cc b/emulator/foo.cc\n"
                "--- a/emulator/foo.cc\n"
                "+++ b/emulator/foo.cc\n"
                "@@ -2 +2 @@\n"
                "-  int y = 0;\n"
                "+  if (limit > 3) return;\n"
                "diff --git a/pkg/Helper.kt b/pkg/Helper.kt\n"
                "--- a/pkg/Helper.kt\n"
                "+++ b/pkg/Helper.kt\n"
                "@@ -2 +2 @@\n"
                "-  val a = 1\n"
                "+  if (a > 0) return\n")
        provider = StubCommitFileProvider(
            pre_blobs={
                "emulator/foo.cc": "void Foo::Run() {\n  int y = 0;\n}\n",
                "emulator/foo.hpp": "class Foo { absl::Mutex mu_; };\n",
                "pkg/Helper.kt": "fun step() {\n  val a = 1\n}\n",
                "pkg/StateHolder.kt": "val flow = MutableStateFlow(0)\n",
            },
            post_blobs={
                "emulator/foo.cc":
                    "void Foo::Run() {\n  if (limit > 3) return;\n}\n",
                "emulator/foo.hpp":
                    "class Foo { absl::Mutex mu_; };\n",
                "pkg/Helper.kt":
                    "fun step() {\n  if (a > 0) return\n}\n",
                "pkg/StateHolder.kt":
                    "val flow = MutableStateFlow(0)\n",
            },
            dep_paths=frozenset({"pkg/StateHolder.kt"}),
        )
        verdict = analyze_state_surface(
            diff,
            commit_file_provider=provider,
            commit_sha="1234567890abcdef",
        )
        foo = verdict.decision_for("emulator/foo.cc")
        self.assertEqual(foo.disposition, "stateful")
        self.assertEqual(foo.matched_ring, "ring2")
        self.assertIn("emulator/foo.hpp", foo.companion_carrier_paths)
        kt = verdict.decision_for("pkg/Helper.kt")
        self.assertEqual(kt.disposition, "stateful")
        self.assertEqual(kt.matched_ring, "ring2")
        self.assertIn("pkg/StateHolder.kt", kt.companion_carrier_paths)

    def test_dep_cap_exceeded_and_oversize_blob_fail_closed(self) -> None:
        diff = ("diff --git a/pkg/Huge.kt b/pkg/Huge.kt\n"
                "--- a/pkg/Huge.kt\n"
                "+++ b/pkg/Huge.kt\n"
                "@@ -2 +2 @@\n"
                "-  val x = 1\n"
                "+  if (x > 1) return\n"
                "diff --git a/emulator/big.cc b/emulator/big.cc\n"
                "--- a/emulator/big.cc\n"
                "+++ b/emulator/big.cc\n"
                "@@ -2 +2 @@\n"
                "-  int x = 1;\n"
                "+  if (x > 2) return;\n")
        provider = StubCommitFileProvider(
            pre_blobs={"pkg/Huge.kt": "fun f() {\n  val x = 1\n}\n"},
            post_blobs={"pkg/Huge.kt": "fun f() {\n  if (x > 1) return\n}\n"},
            dep_paths=frozenset({DEP_CAP_EXCEEDED}),
            too_large_paths=frozenset({"emulator/big.cc"}),
        )
        verdict = analyze_state_surface(
            diff,
            commit_file_provider=provider,
            commit_sha="abcdef123456",
        )
        huge = verdict.decision_for("pkg/Huge.kt")
        self.assertEqual(huge.disposition, "stateful")
        self.assertIn(DEP_CAP_EXCEEDED, huge.companion_carrier_paths)
        big = verdict.decision_for("emulator/big.cc")
        self.assertEqual(big.disposition, "stateful")
        self.assertEqual(
            big.normalization_fallback_reason,
            NormalizationFallbackReason.INPUT_TOO_LARGE,
        )

    def test_oversize_and_unreadable_with_non_ring2_hunks_fail_closed(
            self) -> None:
        diff = ("diff --git a/emu/oversize.cc b/emu/oversize.cc\n"
                "--- a/emu/oversize.cc\n"
                "+++ b/emu/oversize.cc\n"
                "@@ -1 +1 @@\n"
                "-int x = 1;\n"
                "+int x = 2;\n"
                "diff --git a/emu/unreadable.cc b/emu/unreadable.cc\n"
                "--- a/emu/unreadable.cc\n"
                "+++ b/emu/unreadable.cc\n"
                "@@ -1 +1 @@\n"
                "-int y = 1;\n"
                "+int y = 2;\n")
        provider = StubCommitFileProvider(
            too_large_paths=frozenset({"emu/oversize.cc"}),
            error_paths=frozenset({"emu/unreadable.cc"}),
        )
        verdict = analyze_state_surface(
            diff,
            commit_file_provider=provider,
            commit_sha="deadbeef",
        )
        for path in ("emu/oversize.cc", "emu/unreadable.cc"):
            with self.subTest(path=path):
                dec = verdict.decision_for(path)
                self.assertEqual(dec.disposition, "stateful")
                self.assertEqual(dec.matched_ring, "ring2")
                self.assertEqual(len(dec.stateful_hunks), 1)
                self.assertEqual(dec.stateful_hunks[0].ring, "ring2")

    def test_stateful_dependency_paths_error_fails_closed(self) -> None:
        diff = ("diff --git a/pkg/Helper.kt b/pkg/Helper.kt\n"
                "--- a/pkg/Helper.kt\n"
                "+++ b/pkg/Helper.kt\n"
                "@@ -2 +2 @@\n"
                "-  val a = 1\n"
                "+  if (a > 0) return\n")
        provider = StubCommitFileProvider(
            pre_blobs={"pkg/Helper.kt": "fun step() {\n  val a = 1\n}\n"},
            post_blobs={
                "pkg/Helper.kt": "fun step() {\n  if (a > 0) return\n}\n"
            },
            dep_error=True,
        )
        verdict = analyze_state_surface(
            diff,
            commit_file_provider=provider,
            commit_sha="cafebabe",
        )
        dec = verdict.decision_for("pkg/Helper.kt")
        self.assertEqual(dec.disposition, "stateful")
        self.assertEqual(dec.matched_ring, "ring2")
        self.assertIn("companion_dependency_probe_fail_closed",
                      dec.matched_tokens)

    def test_deleted_and_cross_dir_renamed_jvm_go_probe_old_siblings(
            self) -> None:
        diff = ("diff --git a/pkg/Deleted.kt b/pkg/Deleted.kt\n"
                "deleted file mode 100644\n"
                "--- a/pkg/Deleted.kt\n"
                "+++ /dev/null\n"
                "@@ -2 +0,0 @@\n"
                "-  if (x > 0) return\n"
                "diff --git a/oldpkg/svc.go b/newpkg/svc.go\n"
                "similarity index 90%\n"
                "rename from oldpkg/svc.go\n"
                "rename to newpkg/svc.go\n"
                "--- a/oldpkg/svc.go\n"
                "+++ b/newpkg/svc.go\n"
                "@@ -3 +3 @@\n"
                "-  x := 1\n"
                "+  if x > 0 { return }\n")
        provider = StubCommitFileProvider(
            pre_blobs={
                "pkg/Deleted.kt":
                    "fun f(x: Int) {\n  if (x > 0) return\n}\n",
                "oldpkg/svc.go":
                    "package oldpkg\nfunc f(x int) {\n  x := 1\n}\n",
            },
            post_blobs={
                "pkg/StateHolder.kt": "val flow = MutableStateFlow(0)\n",
                "newpkg/svc.go": "package newpkg\nfunc f(x int) {\n"
                                 "  if x > 0 { return }\n}\n",
                "oldpkg/state.go": "package oldpkg\nvar mu sync.Mutex\n",
            },
            glob_map={
                "pkg/*": ("pkg/StateHolder.kt",),
                "oldpkg/*": ("oldpkg/state.go",),
            },
        )
        verdict = analyze_state_surface(
            diff,
            commit_file_provider=provider,
            commit_sha="12345678",
        )
        deleted_dec = verdict.decision_for("pkg/Deleted.kt")
        self.assertEqual(deleted_dec.disposition, "stateful")
        self.assertEqual(deleted_dec.matched_ring, "ring2")
        self.assertIn("pkg/StateHolder.kt", deleted_dec.companion_carrier_paths)

        renamed_dec = verdict.decision_for("newpkg/svc.go")
        self.assertEqual(renamed_dec.disposition, "stateful")
        self.assertEqual(renamed_dec.matched_ring, "ring2")
        self.assertIn("oldpkg/state.go", renamed_dec.companion_carrier_paths)

    def test_mixed_multi_hunk_rings_and_nested_templates_not_bitshift(
            self) -> None:
        diff = ("diff --git a/emulator/mixed.cc b/emulator/mixed.cc\n"
                "--- a/emulator/mixed.cc\n"
                "+++ b/emulator/mixed.cc\n"
                "@@ -1 +1 @@\n"
                "-// old\n"
                "+// new\n"
                "@@ -6 +6 @@\n"
                "-  int a = 1;\n"
                "+  if (a > 0) return;\n"
                "@@ -9 +9 @@\n"
                "-  int b = 1;\n"
                "+  absl::MutexLock lock(&mu_);\n"
                "diff --git a/emulator/tmpl.cc b/emulator/tmpl.cc\n"
                "--- a/emulator/tmpl.cc\n"
                "+++ b/emulator/tmpl.cc\n"
                "@@ -1 +1 @@\n"
                "-std::vector<int> v;\n"
                "+std::vector<std::pair<int, int>> v;\n")
        verdict = analyze_state_surface(
            diff,
            pre_texts={
                "emulator/mixed.cc": ("// old\nvoid f() {\nint a = 1;\n}\n"
                                      "void g() {\n  int a = 1;\n}\n"
                                      "void h() {\n  int b = 1;\n}\n"),
                "emulator/tmpl.cc": "std::vector<int> v;\n",
            },
            post_texts={
                "emulator/mixed.cc":
                    ("// new\nvoid f() {\nint a = 1;\n}\n"
                     "void g() {\n  if (a > 0) return;\n}\n"
                     "void h() {\n  absl::MutexLock lock(&mu_);\n}\n"),
                "emulator/tmpl.cc": "std::vector<std::pair<int, int>> v;\n",
            },
        )
        mixed = verdict.decision_for("emulator/mixed.cc")
        self.assertEqual([h.ring for h in mixed.stateful_hunks],
                         ["auxiliary", "ring2", "ring1"])
        self.assertEqual(
            verdict.decision_for("emulator/tmpl.cc").disposition,
            "non_state_code")

    def test_real_git_repo_commit_file_provider_integration(self) -> None:
        with TempGitRepo() as repo:
            repo.commit_file(
                "emulator/bus.h",
                "class Bus { absl::Mutex mu_; };\n",
                "feat: init bus header",
            )
            base = repo.commit_file(
                "emulator/bus.cc",
                '#include "bus.h"\nvoid Bus::Send() {\n  int n = 0;\n}\n',
                "feat: init bus",
            )
            tip = repo.commit_file(
                "emulator/bus.cc",
                '#include "bus.h"\nvoid Bus::Send() {\n'
                "  if (ready_) return;\n}\n",
                "fix: guard send",
            )
            diff_text = repo.git.run_git(
                ["diff", "--no-color", "-U0", f"{base}..{tip}"],
                cwd=repo.path,
                check=True,
            ).stdout
            provider = GitBlobCommitFileProvider(repo.path)
            verdict = analyze_state_surface(
                diff_text,
                commit_file_provider=provider,
                commit_sha=tip,
            )
            dec = verdict.decision_for("emulator/bus.cc")
            self.assertEqual(dec.disposition, "stateful")
            self.assertEqual(dec.matched_ring, "ring2")
            self.assertIn("emulator/bus.h", dec.companion_carrier_paths)


class CalibrationCorporaTest(unittest.TestCase):
    """Paired `HISTORICAL_BUG_CORPUS` (100% recall) & `CLEAN_CONTROL_CORPUS`."""

    def test_historical_bug_corpus_100_percent_recall(self) -> None:
        cases: tuple[tuple[str, str, str, str, str], ...] = (
            (
                "Base128Stream_bitshift",
                "ts/Base128Stream.ts",
                "function readVarint(b: number) { return b & 0x7f; }\n",
                "function readVarint(b: number) { return (b & 0x7f) << 7; }\n",
                "@@ -1 +1 @@\n"
                "-function readVarint(b: number) { return b & 0x7f; }\n"
                "+function readVarint(b: number) "
                "{ return (b & 0x7f) << 7; }\n",
            ),
            (
                "ChunkQueue_consume",
                "ts/ChunkQueue.ts",
                "class ChunkQueue { consume(n: number) "
                "{ this.bufferedBytes -= n; } }\n",
                "class ChunkQueue { consume(n: number) "
                "{ if (n <= 0) return; this.bufferedBytes -= n; } }\n",
                "@@ -1 +1 @@\n"
                "-class ChunkQueue { consume(n: number) "
                "{ this.bufferedBytes -= n; } }\n"
                "+class ChunkQueue { consume(n: number) "
                "{ if (n <= 0) return; this.bufferedBytes -= n; } }\n",
            ),
            (
                "ControlPacketParser_resetGeneration",
                "ts/ControlPacketParser.ts",
                "class ControlPacketParser { reset() "
                "{ this.resetGeneration += 1; } }\n",
                "class ControlPacketParser { reset() "
                "{ this.resetGeneration = 0; } }\n",
                "@@ -1 +1 @@\n"
                "-class ControlPacketParser { reset() "
                "{ this.resetGeneration += 1; } }\n"
                "+class ControlPacketParser { reset() "
                "{ this.resetGeneration = 0; } }\n",
            ),
            (
                "MiroClient_epoch",
                "ts/MiroClient.ts",
                "class MiroClient { start() { this.sessionEpoch++; } }\n",
                "class MiroClient { start() { this.sessionEpoch = 1; } }\n",
                "@@ -1 +1 @@\n"
                "-class MiroClient { start() { this.sessionEpoch++; } }\n"
                "+class MiroClient { start() { this.sessionEpoch = 1; } }\n",
            ),
            (
                "CachingAllowList_absl_mutex",
                "cpp/CachingAllowList.cc",
                "void CachingAllowList::Update() { items_.clear(); }\n",
                "void CachingAllowList::Update() "
                "{ absl::MutexLock l(&mu_); items_.clear(); }\n",
                "@@ -1 +1 @@\n"
                "-void CachingAllowList::Update() { items_.clear(); }\n"
                "+void CachingAllowList::Update() "
                "{ absl::MutexLock l(&mu_); items_.clear(); }\n",
            ),
            (
                "WorkflowYaml_transition_indent",
                "workflows/custom/workflow.yaml",
                "steps:\n  - step: 0\n    on_failure: stop\n",
                "steps:\n  - step: 0\n  on_failure: retry\n",
                "@@ -3 +3 @@\n-    on_failure: stop\n+  on_failure: retry\n",
            ),
            (
                "PythonAst_dedent_shift_in_lock",
                "src/lib/lease.py",
                "import fcntl\ndef run(fd):\n    if ok:\n"
                "        fcntl.flock(fd, 2)\n        work()\n",
                "import fcntl\ndef run(fd):\n    if ok:\n"
                "        fcntl.flock(fd, 2)\n    work()\n",
                "@@ -5 +5 @@\n-        work()\n+    work()\n",
            ),
            (
                "Kotlin_Disposer_UiThread",
                "src/Dialog.kt",
                "@UiThread fun close() { Disposer.dispose(d) }\n",
                "@UiThread fun close() { }\n",
                "@@ -1 +1 @@\n"
                "-@UiThread fun close() { Disposer.dispose(d) }\n"
                "+@UiThread fun close() { }\n",
            ),
            (
                "Go_SyncMutex_goroutine",
                "cmd/srv.go",
                "package main\nfunc f(mu *sync.Mutex) { mu.Lock() }\n",
                "package main\nfunc f(mu *sync.Mutex) { go work() }\n",
                "@@ -2 +2 @@\n"
                "-func f(mu *sync.Mutex) { mu.Lock() }\n"
                "+func f(mu *sync.Mutex) { go work() }\n",
            ),
            (
                "GrpcReactor_OnCancel",
                "cpp/GrpcStream.cc",
                "void Stream::OnCancel() { Finish(Status::CANCELLED); }\n",
                "void Stream::OnCancel() { }\n",
                "@@ -1 +1 @@\n"
                "-void Stream::OnCancel() { Finish(Status::CANCELLED); }\n"
                "+void Stream::OnCancel() { }\n",
            ),
        )
        for name, path, pre, post, hunk in cases:
            with self.subTest(bug=name):
                diff = (f"diff --git a/{path} b/{path}\n"
                        f"--- a/{path}\n+++ b/{path}\n{hunk}")
                verdict = analyze_state_surface(
                    diff,
                    pre_texts={path: pre},
                    post_texts={path: post},
                )
                self.assertTrue(verdict.requires_formal_receipt, name)
                self.assertEqual(verdict.diff_tier, "tier_d", name)

    def test_clean_control_corpus_zero_over_flagging(self) -> None:
        cases: tuple[tuple[str, str, str, str, str], ...] = (
            (
                "Docs_typo",
                "docs/guide.md",
                "Helo absl::Mutex\n",
                "Hello absl::Mutex\n",
                "@@ -1 +1 @@\n-Helo absl::Mutex\n+Hello absl::Mutex\n",
            ),
            (
                "Python_docstring_and_import_order",
                "src/commands/sbom.py",
                '"""Old absl::Mutex."""\nimport sys\nimport os\n'
                "def f():\n    return sys.platform\n",
                '"""New StateFlow."""\nimport sys\n'
                "def f():\n    return sys.platform\n",
                '@@ -1,3 +1,2 @@\n-"""Old absl::Mutex."""\n'
                '-import sys\n-import os\n+"""New StateFlow."""\n'
                "+import sys\n",
            ),
            (
                "Workflow_yaml_comment",
                "workflows/triage_crashes/workflow.yaml",
                "steps:\n  - step: 0\n    next: 1\n",
                "# comment on next: 2\nsteps:\n  - step: 0\n    next: 1\n",
                "@@ -0,0 +1 @@\n+# comment on next: 2\n",
            ),
            (
                "Cpp17_digit_sep_and_raw_string_comment",
                "emulator/const.cc",
                '#include "a.h"\nconst int K = 1\'000\'000;\n'
                'auto s = R"d(C:\\dir\\)d";\n',
                '#include "a.h"\n// doc: absl::Mutex\n'
                'const int K = 1\'000\'000;\nauto s = R"d(C:\\dir\\)d";\n',
                "@@ -1,0 +2 @@\n+// doc: absl::Mutex\n",
            ),
            (
                "Kotlin_nested_comment_and_fluent_wrap",
                "kt/Fmt.kt",
                "/* outer /* absl::Mutex */ */\n"
                "fun f() = builder.build().normalize()\n",
                "fun f() = builder.build()\n  .normalize()\n",
                "@@ -1,2 +1,2 @@\n"
                "-/* outer /* absl::Mutex */ */\n"
                "-fun f() = builder.build().normalize()\n"
                "+fun f() = builder.build()\n+  .normalize()\n",
            ),
            (
                "TS_import_reorder_and_template",
                "ts/Helper.ts",
                "import './init';\nimport { a, b } from './m';\n"
                "const s = `v=${a}`;\n",
                "import './init';\nimport { b, a } from './m';\n"
                "const s = `v=${a}`;\n",
                "@@ -2 +2 @@\n"
                "-import { a, b } from './m';\n"
                "+import { b, a } from './m';\n",
            ),
            (
                "Go_import_group_format",
                "cmd/fmt.go",
                'package main\nimport "fmt"\n'
                "func f() { fmt.Println(`C:\\dir\\`) }\n",
                'package main\nimport (\n  "fmt"\n)\n'
                "func f() { fmt.Println(`C:\\dir\\`) }\n",
                '@@ -2 +2,3 @@\n-import "fmt"\n'
                '+import (\n+  "fmt"\n+)\n',
            ),
            (
                "Log_wording_in_stateful_file",
                "emulator/worker.cc",
                'class W { absl::Mutex mu_; void f() {\n'
                '  LOG(INFO) << "old msg";\n}};\n',
                'class W { absl::Mutex mu_; void f() {\n'
                '  LOG(INFO) << "new msg";\n}};\n',
                '@@ -2 +2 @@\n'
                '-  LOG(INFO) << "old msg";\n'
                '+  LOG(INFO) << "new msg";\n',
            ),
            (
                "Stateless_CLI_flag",
                "src/commands/launch.py",
                "def add_args(p):\n    p.add_argument('--port')\n",
                "def add_args(p):\n    p.add_argument('--port')\n"
                "    p.add_argument('--host')\n",
                "@@ -2,0 +3 @@\n+    p.add_argument('--host')\n",
            ),
            (
                "Stateless_DTO_and_multiline_block_comment",
                "emulator/dto.cc",
                "/*\n * std::mutex note\n */\nstruct Dto { int a; };\n",
                "/*\n * std::atomic note\n */\nstruct Dto { int a; };\n",
                "@@ -2 +2 @@\n- * std::mutex note\n+ * std::atomic note\n",
            ),
        )
        for name, path, pre, post, hunk in cases:
            with self.subTest(clean=name):
                diff = (f"diff --git a/{path} b/{path}\n"
                        f"--- a/{path}\n+++ b/{path}\n{hunk}")
                verdict = analyze_state_surface(
                    diff,
                    pre_texts={path: pre},
                    post_texts={path: post},
                )
                self.assertFalse(verdict.requires_formal_receipt, name)
                self.assertNotEqual(verdict.diff_tier, "tier_d", name)


if __name__ == "__main__":
    unittest.main()
