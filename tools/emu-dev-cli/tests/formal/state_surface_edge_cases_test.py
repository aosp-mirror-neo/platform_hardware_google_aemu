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
"""Edge-case unit tests for `state_surface` signals, companions, and spans."""

from __future__ import annotations

import unittest

from lib.commit_provider_types import (
    CommitFileProviderError,
    ShallowHistoryBoundaryError,
)
from lib.formal import (
    state_surface_companions as ss_comp,
    state_surface_signals as ss_sig,
)
from lib.formal.anchors import StatefulHunkSpan
from lib.formal.diff_spans import HunkRawLines, parse_unified_diff_with_lines
from lib.formal.normalizer_types import NormalizationFallbackReason
from lib.formal.state_surface import analyze_state_surface
from lib.formal.state_surface_types import (
    StateSurfaceFileDecision,
    build_state_surface_verdict,
)
from testlib.commit_provider_stub import StubCommitFileProvider


class CommentStrippingAndLogScreenEdgeCasesTest(unittest.TestCase):
    """Covers fallback comment stripping, log screening, and f-string exprs."""

    def test_fallback_comment_stripping_rust_tsx_shell(self) -> None:
        diff = ("diff --git a/src/net.rs b/src/net.rs\n"
                "--- a/src/net.rs\n"
                "+++ b/src/net.rs\n"
                "@@ -2,2 +2,2 @@\n"
                "-  // Arc<Mutex<i32>> in comment\n"
                '-  let s = "/* not comment */";\n'
                "+  /* multi-line\n"
                "+     tokio::sync comment */\n"
                "diff --git a/app.tsx b/app.tsx\n"
                "--- a/app.tsx\n"
                "+++ b/app.tsx\n"
                "@@ -1 +1 @@\n"
                "-const x = 1; // StateFlow\n"
                "+const x = 2; // StateFlow\n"
                "diff --git a/run.sh b/run.sh\n"
                "--- a/run.sh\n"
                "+++ b/run.sh\n"
                "@@ -1 +1 @@\n"
                '-echo "hello" # absl::Mutex\n'
                '+echo "world" # absl::Mutex\n')
        verdict = analyze_state_surface(
            diff,
            pre_texts={
                "src/net.rs": ('fn f() {\n  // Arc<Mutex<i32>> in comment\n'
                               '  let s = "/* not comment */";\n}\n'),
                "app.tsx": "const x = 1; // StateFlow\n",
                "run.sh": 'echo "hello" # absl::Mutex\n',
            },
            post_texts={
                "src/net.rs":
                    "fn f() {\n  /* multi-line\n     tokio::sync comment */\n"
                    "}\n",
                "app.tsx": "const x = 2; // StateFlow\n",
                "run.sh": 'echo "world" # absl::Mutex\n',
            },
        )
        self.assertFalse(verdict.requires_formal_receipt)

    def test_syntax_error_python_falls_back_to_comment_stripping(self) -> None:
        diff = ("diff --git a/bad.py b/bad.py\n"
                "--- a/bad.py\n"
                "+++ b/bad.py\n"
                "@@ -1 +1 @@\n"
                "-def broken(:\n"
                "+def broken(: # threading.Lock\n")
        verdict = analyze_state_surface(
            diff,
            pre_texts={"bad.py": "def broken(:\n"},
            post_texts={"bad.py": "def broken(: # threading.Lock\n"},
        )
        self.assertFalse(verdict.requires_formal_receipt)

    def test_log_level_change_is_not_pure_log_wording(self) -> None:
        non_log_diff = ("diff --git a/emulator/b.cc b/emulator/b.cc\n"
                        "--- a/emulator/b.cc\n"
                        "+++ b/emulator/b.cc\n"
                        "@@ -2 +2 @@\n"
                        '-  LOG(INFO) << "a";\n'
                        '+  LOG(WARNING) << "b";\n')
        verdict = analyze_state_surface(
            non_log_diff,
            pre_texts={"emulator/b.cc": 'void f() {\n  LOG(INFO) << "a";\n}\n'},
            post_texts={
                "emulator/b.cc": 'void f() {\n  LOG(WARNING) << "b";\n}\n'
            },
        )
        self.assertEqual(
            verdict.decision_for("emulator/b.cc").disposition,
            "non_state_code",
        )

    def test_cross_hunk_log_delete_and_add_not_fast_skipped(self) -> None:
        cross_hunk_diff = ("diff --git a/emu/log.cc b/emu/log.cc\n"
                           "--- a/emu/log.cc\n"
                           "+++ b/emu/log.cc\n"
                           "@@ -2 +1,0 @@\n"
                           '-  LOG(INFO) << "old";\n'
                           "@@ -3,0 +3 @@\n"
                           '+  LOG(INFO) << "new";\n')
        log_verdict = analyze_state_surface(
            cross_hunk_diff,
            pre_texts={
                "emu/log.cc": 'void f() {\n  LOG(INFO) << "old";\n  x();\n}\n'
            },
            post_texts={
                "emu/log.cc": 'void f() {\n  x();\n  LOG(INFO) << "new";\n}\n'
            },
        )
        log_dec = log_verdict.decision_for("emu/log.cc")
        self.assertFalse(log_dec.is_fast_skipped)
        self.assertNotEqual(log_dec.fast_skip_reason,
                            "pure_log_or_string_wording")

    def test_python_fstring_stateful_expr_triggers_ring1(self) -> None:
        fstr_diff = ("diff --git a/src/f.py b/src/f.py\n"
                     "--- a/src/f.py\n"
                     "+++ b/src/f.py\n"
                     "@@ -3,2 +3,2 @@\n"
                     '-    a = f"absl::Mutex {x}"\n'
                     '-    b = f"ok {x}"\n'
                     '+    a = f"std::mutex {x}"\n'
                     '+    b = f"ok {threading.Lock()}"\n')
        fstr_verdict = analyze_state_surface(
            fstr_diff,
            pre_texts={
                "src/f.py": ('import threading\n'
                             'def fn(x):\n'
                             '    a = f"absl::Mutex {x}"\n'
                             '    b = f"ok {x}"\n')
            },
            post_texts={
                "src/f.py": ('import threading\n'
                             'def fn(x):\n'
                             '    a = f"std::mutex {x}"\n'
                             '    b = f"ok {threading.Lock()}"\n')
            },
        )
        self.assertEqual(
            fstr_verdict.decision_for("src/f.py").matched_ring, "ring1")


class SignalMatchingEdgeCasesTest(unittest.TestCase):
    """Covers Ring-1/Ring-2 line-signal disambiguation and None line maps."""

    def test_detect_ring2_signals_handles_none_and_empty_line_map(self) -> None:
        self.assertEqual(
            ss_sig.detect_ring2_signals(
                None,
                fallback_reason=NormalizationFallbackReason.IMPORT_EXPANSION,
            ),
            (),
        )
        self.assertEqual(
            ss_sig.detect_ring2_signals(
                {},
                fallback_reason=NormalizationFallbackReason.IMPORT_EXPANSION,
            ),
            ("import_or_preprocessor",),
        )

    def test_ring1_unsigned_right_shift_triggers_wire_codec_cursor(
            self) -> None:
        diff = ("diff --git a/emulator/codec.ts b/emulator/codec.ts\n"
                "--- a/emulator/codec.ts\n"
                "+++ b/emulator/codec.ts\n"
                "@@ -1 +1 @@\n"
                "-const n = a >>> 1;\n"
                "+const n = a >>> 2;\n")
        verdict = analyze_state_surface(
            diff,
            pre_texts={"emulator/codec.ts": "const n = a >>> 1;\n"},
            post_texts={"emulator/codec.ts": "const n = a >>> 2;\n"},
        )
        dec = verdict.decision_for("emulator/codec.ts")
        self.assertEqual(dec.matched_ring, "ring1")
        self.assertIn("wire_codec_cursor", dec.matched_tokens)

    def test_ring2_member_mutation_and_define_with_carrier(self) -> None:
        diff = ("diff --git a/emulator/member.cc b/emulator/member.cc\n"
                "--- a/emulator/member.cc\n"
                "+++ b/emulator/member.cc\n"
                "@@ -2 +2 @@\n"
                "-  int v = 0;\n"
                "+  this->count_ += 1;\n"
                "@@ -4 +4 @@\n"
                "-#define LIM 1\n"
                "+#define LIM 2\n")
        verdict = analyze_state_surface(
            diff,
            pre_texts={
                "emulator/member.cc": ("class M { absl::Mutex mu_; void f() {\n"
                                       "  int v = 0;\n}\n#define LIM 1\n};\n"),
            },
            post_texts={
                "emulator/member.cc": ("class M { absl::Mutex mu_; void f() {\n"
                                       "  this->count_ += 1;\n}\n"
                                       "#define LIM 2\n};\n"),
            },
        )
        mem = verdict.decision_for("emulator/member.cc")
        self.assertEqual(mem.matched_ring, "ring2")
        self.assertIn("member_mutation", mem.matched_tokens)
        self.assertIn("import_or_preprocessor", mem.matched_tokens)

    def test_cpp_stderr_stream_left_shift_is_non_state_code(self) -> None:
        diff = ("diff --git a/emulator/stream.cc b/emulator/stream.cc\n"
                "--- a/emulator/stream.cc\n"
                "+++ b/emulator/stream.cc\n"
                "@@ -1 +1 @@\n"
                "-std::cerr << a;\n"
                "+std::cerr << b;\n")
        verdict = analyze_state_surface(
            diff,
            pre_texts={"emulator/stream.cc": "std::cerr << a;\n"},
            post_texts={"emulator/stream.cc": "std::cerr << b;\n"},
        )
        self.assertEqual(
            verdict.decision_for("emulator/stream.cc").disposition,
            "non_state_code",
        )

    def test_workflow_yml_flow_collection_triggers_ring2(self) -> None:
        diff = ("diff --git a/workflows/demo/workflow.yml "
                "b/workflows/demo/workflow.yml\n"
                "--- a/workflows/demo/workflow.yml\n"
                "+++ b/workflows/demo/workflow.yml\n"
                "@@ -1 +1 @@\n"
                "-tags: [a]\n"
                "+tags: [a, b]\n")
        verdict = analyze_state_surface(
            diff,
            pre_texts={"workflows/demo/workflow.yml": "tags: [a]\n"},
            post_texts={"workflows/demo/workflow.yml": "tags: [a, b]\n"},
        )
        self.assertEqual(
            verdict.decision_for("workflows/demo/workflow.yml").matched_ring,
            "ring2",
        )

    def test_relational_lt_with_right_shift_and_nested_templates(self) -> None:
        self.assertIn(
            "wire_codec_cursor",
            ss_sig.detect_ring1_signals_in_line(
                "if (a < b && c < d && (x >> 1))"),
        )
        self.assertEqual(
            ss_sig.detect_ring1_signals_in_line(
                "std::vector<std::pair<int, int>> v;"),
            (),
        )


class CompanionAndFailClosedEdgeCasesTest(unittest.TestCase):
    """Covers companion/sibling carriers and fail-closed blob error paths."""

    def test_companion_include_and_inl_unreadable_fail_closed(self) -> None:
        diff = ("diff --git a/emulator/inline.inl b/emulator/inline.inl\n"
                "--- a/emulator/inline.inl\n"
                "+++ b/emulator/inline.inl\n"
                "@@ -2 +2 @@\n"
                "-  int x = 0;\n"
                "+  if (x > 0) return;\n"
                "diff --git a/emulator/unit.cc b/emulator/unit.cc\n"
                "--- a/emulator/unit.cc\n"
                "+++ b/emulator/unit.cc\n"
                "@@ -3 +3 @@\n"
                "-  int z = 0;\n"
                "+  if (z > 0) return;\n")
        provider = StubCommitFileProvider(
            pre_blobs={
                "emulator/inline.inl":
                    "void f() {\n  int x = 0;\n}\n",
                "emulator/inline.h":
                    "class I { absl::Mutex mu_; };\n",
                "emulator/unit.cc":
                    '#include "shared_state.h"\nvoid g() {\n  int z = 0;\n}\n',
                "emulator/shared_state.h":
                    "std::atomic<int> g_cnt;\n",
            },
            post_blobs={
                "emulator/inline.inl": "void f() {\n  if (x > 0) return;\n}\n",
                "emulator/inline.h": "class I { absl::Mutex mu_; };\n",
                "emulator/unit.cc": '#include "shared_state.h"\nvoid g() {\n'
                                    "  if (z > 0) return;\n}\n",
                "emulator/shared_state.h": "std::atomic<int> g_cnt;\n",
            },
            error_paths=frozenset({"emulator/inline.h"}),
        )
        verdict = analyze_state_surface(
            diff,
            commit_file_provider=provider,
            commit_sha="deadbeef1234",
        )
        inl = verdict.decision_for("emulator/inline.inl")
        self.assertEqual(inl.disposition, "stateful")
        self.assertIn("companion_unreadable_fail_closed", inl.matched_tokens)
        unit = verdict.decision_for("emulator/unit.cc")
        self.assertEqual(unit.disposition, "stateful")
        self.assertIn("emulator/shared_state.h", unit.companion_carrier_paths)

    def test_go_package_sibling_carrier_detected(self) -> None:
        diff = ("diff --git a/pkg/svc.go b/pkg/svc.go\n"
                "--- a/pkg/svc.go\n"
                "+++ b/pkg/svc.go\n"
                "@@ -3 +3 @@\n"
                "-  x := 1\n"
                "+  if x > 0 { return }\n")
        provider = StubCommitFileProvider(
            pre_blobs={
                "pkg/svc.go": "package pkg\nfunc f(x int) {\n  x := 1\n}\n",
                "pkg/state.go": "package pkg\nvar mu sync.Mutex\n",
            },
            post_blobs={
                "pkg/svc.go":
                    "package pkg\nfunc f(x int) {\n  if x > 0 { return }\n}\n",
                "pkg/state.go":
                    "package pkg\nvar mu sync.Mutex\n",
            },
            dep_paths=frozenset({"pkg/state.go"}),
        )
        verdict = analyze_state_surface(
            diff,
            commit_file_provider=provider,
            commit_sha="deadbeef1234",
        )
        go_dec = verdict.decision_for("pkg/svc.go")
        self.assertEqual(go_dec.disposition, "stateful")
        self.assertIn("pkg/state.go", go_dec.companion_carrier_paths)

    def test_binary_diff_fails_closed_with_invalid_input(self) -> None:
        bin_diff = ("diff --git a/emulator/bin.cc b/emulator/bin.cc\n"
                    "GIT binary patch\n"
                    "literal 4\n"
                    "Lc$_@N\n\n")
        verdict = analyze_state_surface(bin_diff)
        dec = verdict.decision_for("emulator/bin.cc")
        self.assertEqual(dec.disposition, "stateful")
        self.assertEqual(dec.normalization_fallback_reason,
                         NormalizationFallbackReason.INVALID_INPUT)

    def test_oversize_blob_with_ring2_hunk_fails_closed(self) -> None:
        verdict = analyze_state_surface(
            "diff --git a/emulator/over.cc b/emulator/over.cc\n"
            "--- a/emulator/over.cc\n"
            "+++ b/emulator/over.cc\n"
            "@@ -1 +1 @@\n"
            "-int a = 1;\n"
            "+if (a) return;\n",
            pre_texts={"emulator/over.cc": "x" * 200},
            post_texts={"emulator/over.cc": "y" * 200},
            max_tokenize_bytes=50,
        )
        dec = verdict.decision_for("emulator/over.cc")
        self.assertEqual(dec.disposition, "stateful")
        self.assertIn("input_too_large_fail_closed", dec.matched_tokens)

    def test_companion_header_with_nul_byte_fails_closed(self) -> None:
        diff = ("diff --git a/emulator/unit.cc b/emulator/unit.cc\n"
                "--- a/emulator/unit.cc\n"
                "+++ b/emulator/unit.cc\n"
                "@@ -2 +2 @@\n"
                "-  int z = 0;\n"
                "+  if (z > 0) return;\n")
        provider = StubCommitFileProvider(
            pre_blobs={
                "emulator/unit.cc": "void g() {\n  int z = 0;\n}\n",
                "emulator/unit.h": "bad\x00header",
            },
            post_blobs={
                "emulator/unit.cc": "void g() {\n  if (z > 0) return;\n}\n",
                "emulator/unit.h": "bad\x00header",
            },
        )
        verdict = analyze_state_surface(
            diff,
            commit_file_provider=provider,
            commit_sha="12345678",
        )
        dec = verdict.decision_for("emulator/unit.cc")
        self.assertEqual(dec.disposition, "stateful")
        self.assertIn("companion_unreadable_fail_closed", dec.matched_tokens)

    def test_snapshot_blob_reader_caching_and_path_normalization(self) -> None:
        provider = StubCommitFileProvider(
            post_blobs={"pkg/A.kt": "val x = 1\n"})
        reader = ss_comp.SnapshotBlobReader(
            commit_file_provider=provider,
            commit_sha="abcd",
            pre_texts=None,
            post_texts=None,
        )
        self.assertEqual(reader.read_one("pre", None), ("", False, False))
        first = reader.read_one("post", "./pkg//A.kt")
        second = reader.read_one("post", "pkg/A.kt")
        self.assertEqual(first, ("val x = 1\n", False, False))
        self.assertEqual(second, first)
        self.assertEqual(provider.read_calls, 1)
        with self.assertRaises(ValueError):
            reader.read_one("bad", "pkg/A.kt")  # type: ignore[arg-type]

    def test_glob_error_fails_closed_for_deleted_kotlin_file(self) -> None:
        diff = ("diff --git a/pkg/Gone.kt b/pkg/Gone.kt\n"
                "deleted file mode 100644\n"
                "--- a/pkg/Gone.kt\n"
                "+++ /dev/null\n"
                "@@ -2 +0,0 @@\n"
                "-  if (x > 0) return\n")
        provider = StubCommitFileProvider(
            pre_blobs={
                "pkg/Gone.kt": "fun f(x: Int) {\n  if (x > 0) return\n}\n"
            },
            glob_error=True,
        )
        verdict = analyze_state_surface(
            diff,
            commit_file_provider=provider,
            commit_sha="1234abcd",
        )
        dec = verdict.decision_for("pkg/Gone.kt")
        self.assertEqual(dec.disposition, "stateful")
        self.assertEqual(dec.matched_ring, "ring2")
        self.assertIn("companion_dependency_probe_fail_closed",
                      dec.matched_tokens)

    def test_primary_nul_blob_fails_closed_consistently(self) -> None:
        for has_ring2 in (False, True):
            with self.subTest(has_ring2=has_ring2):
                hunk = ("-  int x = 1;\n+  if (x > 0) return;\n"
                        if has_ring2 else "-  int x = 1;\n+  int x = 2;\n")
                diff = ("diff --git a/emu/nul.cc b/emu/nul.cc\n"
                        "--- a/emu/nul.cc\n"
                        "+++ b/emu/nul.cc\n"
                        f"@@ -1 +1 @@\n{hunk}"
                        "diff --git a/emu/msg.proto b/emu/msg.proto\n"
                        "--- a/emu/msg.proto\n"
                        "+++ b/emu/msg.proto\n"
                        "@@ -1 +1 @@\n"
                        "-int32 a = 1;\n"
                        "+int32 a = 2;\n")
                verdict = analyze_state_surface(
                    diff,
                    pre_texts={
                        "emu/nul.cc": "void f() {\x00}\n",
                        "emu/msg.proto": "int32 a = 1;\n",
                    },
                    post_texts={
                        "emu/nul.cc": "void f() {}\n",
                        "emu/msg.proto": "int32 a = 2;\x00\n",
                    },
                )
                for path in ("emu/nul.cc", "emu/msg.proto"):
                    dec = verdict.decision_for(path)
                    self.assertEqual(dec.disposition, "stateful")
                    self.assertEqual(dec.matched_ring, "ring2")
                    self.assertEqual(dec.diff_tier, "tier_d")
                    self.assertEqual(
                        dec.normalization_fallback_reason,
                        NormalizationFallbackReason.INVALID_INPUT,
                    )
                    self.assertIn("unreadable_input_fail_closed",
                                  dec.matched_tokens)
                    self.assertNotIn("oversize_or_unreadable_fail_closed",
                                     dec.matched_tokens)

    def test_stale_identical_mismatched_and_none_blobs_fail_closed(
            self) -> None:
        lock_diff = ("diff --git a/emu/lock.cc b/emu/lock.cc\n"
                     "--- a/emu/lock.cc\n"
                     "+++ b/emu/lock.cc\n"
                     "@@ -2 +1,0 @@\n"
                     "-  std::lock_guard<std::mutex> lock(mu_);\n")
        # Stale identical blobs disagreeing with diff must NOT fast-skip.
        stale_verdict = analyze_state_surface(
            lock_diff,
            pre_texts={"emu/lock.cc": "void f() {\n  int x = 1;\n}\n"},
            post_texts={"emu/lock.cc": "void f() {\n  int x = 1;\n}\n"},
        )
        stale_dec = stale_verdict.decision_for("emu/lock.cc")
        self.assertEqual(stale_dec.disposition, "stateful")
        self.assertEqual(stale_dec.matched_ring, "ring1")
        self.assertEqual(stale_dec.diff_tier, "tier_d")
        self.assertIn("DIFF_BLOB_MISMATCH", stale_dec.fail_closed_detail)
        self.assertFalse(stale_dec.is_fast_skipped)

        # Mismatched blobs on non-Ring-1 diff fail closed as ring2.
        plain_diff = ("diff --git a/emu/plain.cc b/emu/plain.cc\n"
                      "--- a/emu/plain.cc\n"
                      "+++ b/emu/plain.cc\n"
                      "@@ -2 +2 @@\n"
                      "-  int a = 1;\n"
                      "+  int a = 2;\n")
        mismatch_verdict = analyze_state_surface(
            plain_diff,
            pre_texts={"emu/plain.cc": "void f() {\n  int stale = 0;\n}\n"},
            post_texts={"emu/plain.cc": "void f() {\n  int stale = 0;\n}\n"},
        )
        mis_dec = mismatch_verdict.decision_for("emu/plain.cc")
        self.assertEqual(mis_dec.disposition, "stateful")
        self.assertEqual(mis_dec.matched_ring, "ring2")
        self.assertIn("unreadable_input_fail_closed", mis_dec.matched_tokens)
        self.assertIn("DIFF_BLOB_MISMATCH", mis_dec.fail_closed_detail)

        # Diff-only mode (no provider, no maps) still catches Ring 1.
        diff_only_lock = analyze_state_surface(lock_diff).decision_for(
            "emu/lock.cc")
        self.assertEqual(diff_only_lock.disposition, "stateful")
        self.assertEqual(diff_only_lock.matched_ring, "ring1")

        # Provider returning None for non-null old_path/new_path fails closed.
        cond_diff = ("diff --git a/emu/cond.cc b/emu/cond.cc\n"
                     "--- a/emu/cond.cc\n"
                     "+++ b/emu/cond.cc\n"
                     "@@ -2 +2 @@\n"
                     "-  if (a) return;\n"
                     "+  if (!a) return;\n")
        none_verdict = analyze_state_surface(
            cond_diff,
            commit_file_provider=StubCommitFileProvider(),
            commit_sha="deadbeef",
        )
        none_dec = none_verdict.decision_for("emu/cond.cc")
        self.assertEqual(none_dec.disposition, "stateful")
        self.assertEqual(none_dec.matched_ring, "ring2")
        self.assertEqual(none_dec.diff_tier, "tier_d")
        self.assertIn("unreadable_input_fail_closed", none_dec.matched_tokens)
        self.assertIn("MISSING_BLOB", none_dec.fail_closed_detail)

    def test_provider_error_details_propagate_to_blob_pair_and_verdict(
            self) -> None:

        class _ShallowPreProvider(StubCommitFileProvider):

            def read_pre_image(self, commit_sha, old_path, **kwargs):
                del kwargs
                if old_path == "emu/shallow.cc":
                    raise ShallowHistoryBoundaryError(
                        "missing parent commit",
                        commit_sha=commit_sha,
                        missing_parent_sha="00001111",
                    )
                return super().read_pre_image(commit_sha, old_path)

        diff = ("diff --git a/emu/shallow.cc b/emu/shallow.cc\n"
                "--- a/emu/shallow.cc\n"
                "+++ b/emu/shallow.cc\n"
                "@@ -1 +1 @@\n"
                "-int a = 1;\n"
                "+if (a) return;\n"
                "diff --git a/emu/big.cc b/emu/big.cc\n"
                "--- a/emu/big.cc\n"
                "+++ b/emu/big.cc\n"
                "@@ -1 +1 @@\n"
                "-int b = 1;\n"
                "+if (b) return;\n"
                "diff --git a/pkg/Dep.kt b/pkg/Dep.kt\n"
                "--- a/pkg/Dep.kt\n"
                "+++ b/pkg/Dep.kt\n"
                "@@ -2 +2 @@\n"
                "-  val x = 1\n"
                "+  if (x > 0) return\n")
        provider = _ShallowPreProvider(
            pre_blobs={"pkg/Dep.kt": "fun f(x: Int) {\n  val x = 1\n}\n"},
            post_blobs={
                "emu/shallow.cc": "if (a) return;\n",
                "pkg/Dep.kt": "fun f(x: Int) {\n  if (x > 0) return\n}\n",
            },
            too_large_paths=frozenset({"emu/big.cc"}),
            dep_error=True,
        )
        reader = ss_comp.SnapshotBlobReader(
            commit_file_provider=provider,
            commit_sha="abc12345",
            pre_texts=None,
            post_texts=None,
        )
        shallow_pair = reader.read_pair("emu/shallow.cc", "emu/shallow.cc")
        self.assertTrue(shallow_pair.read_error)
        self.assertIn("SHALLOW_HISTORY_BOUNDARY",
                      shallow_pair.fail_closed_detail)
        self.assertIn("git fetch --unshallow", shallow_pair.fail_closed_detail)

        verdict = analyze_state_surface(
            diff,
            commit_file_provider=provider,
            commit_sha="abc12345",
        )
        sh_dec = verdict.decision_for("emu/shallow.cc")
        self.assertIn("SHALLOW_HISTORY_BOUNDARY", sh_dec.fail_closed_detail)
        self.assertIn("git fetch --unshallow", sh_dec.fail_closed_detail)
        self.assertEqual(sh_dec.to_dict()["fail_closed_detail"],
                         sh_dec.fail_closed_detail)

        big_dec = verdict.decision_for("emu/big.cc")
        self.assertIn("BLOB_TOO_LARGE", big_dec.fail_closed_detail)
        self.assertIn("size_bytes=2000000", big_dec.fail_closed_detail)
        self.assertIn("max_bytes=1048576", big_dec.fail_closed_detail)

        dep_dec = verdict.decision_for("pkg/Dep.kt")
        self.assertIn("DEP_GRAPH_ERROR", dep_dec.fail_closed_detail)
        self.assertIn("dep graph probe failed", dep_dec.fail_closed_detail)


class DiffSpanAndVerdictMergeTest(unittest.TestCase):
    """Covers bare diff raw-line parsing and duplicate-path verdict merging."""

    def test_bare_unified_diff_and_multi_file_bare_extraction(self) -> None:
        bare_diff = ("--- emulator/a.cc\n"
                     "+++ emulator/a.cc\n"
                     "@@ -1,3 +1,3 @@\n"
                     " void f() {\n"
                     '-  LOG(INFO) << "a";\n'
                     '+  LOG(INFO) << "b";\n'
                     " }\n"
                     "--- emulator/b.cc\n"
                     "+++ emulator/b.cc\n"
                     "@@ -1 +1 @@\n"
                     "-int x = 1;\n"
                     "+std::mutex mu;\n")
        parsed_spans, raw_lines = parse_unified_diff_with_lines(bare_diff,
                                                                strict=False)
        self.assertEqual([s.canonical_path for s in parsed_spans],
                         ["emulator/a.cc", "emulator/b.cc"])
        self.assertEqual(len(raw_lines), 2)
        verdict = analyze_state_surface(
            bare_diff,
            pre_texts={
                "emulator/a.cc": 'void f() {\n  LOG(INFO) << "a";\n}\n',
                "emulator/b.cc": "int x = 1;\n",
            },
            post_texts={
                "emulator/a.cc": 'void f() {\n  LOG(INFO) << "b";\n}\n',
                "emulator/b.cc": "std::mutex mu;\n",
            },
        )
        self.assertEqual(
            verdict.decision_for("emulator/a.cc").fast_skip_reason,
            "pure_log_or_string_wording",
        )
        b_dec = verdict.decision_for("emulator/b.cc")
        self.assertEqual(b_dec.disposition, "stateful")
        self.assertEqual(b_dec.matched_ring, "ring1")

        mixed_diff = ("diff --git a/emulator/first.cc b/emulator/first.cc\n"
                      "--- a/emulator/first.cc\n"
                      "+++ b/emulator/first.cc\n"
                      "@@ -1 +1 @@\n"
                      "-int a = 1;\n"
                      "+int a = 2;\n"
                      "--- emulator/second.cc\n"
                      "+++ emulator/second.cc\n"
                      "@@ -1 +1 @@\n"
                      "-int b = 1;\n"
                      "+std::mutex mu;\n")
        mixed_spans, mixed_raw = parse_unified_diff_with_lines(mixed_diff,
                                                               strict=False)
        self.assertEqual([s.canonical_path for s in mixed_spans],
                         ["emulator/first.cc", "emulator/second.cc"])
        self.assertEqual(len(mixed_raw), 2)

    def test_git_binary_before_bare_and_duplicate_canonical_path(self) -> None:
        bin_and_bare = ("diff --git a/blob.bin b/blob.bin\n"
                        "GIT binary patch\n"
                        "literal 0\n"
                        "HcmV?d00001\n"
                        "\n"
                        "--- a/ring1.py\n"
                        "+++ b/ring1.py\n"
                        "@@ -1 +1 @@\n"
                        "-x = 1\n"
                        "+lock = threading.Lock()\n")
        parsed_spans, raw_per_file = parse_unified_diff_with_lines(bin_and_bare,
                                                                   strict=False)
        self.assertEqual([s.canonical_path for s in parsed_spans],
                         ["blob.bin", "ring1.py"])
        self.assertEqual(raw_per_file[0], {})
        self.assertEqual(
            raw_per_file[1][0].post_lines[1],
            "lock = threading.Lock()",
        )
        with self.assertRaises(TypeError):
            raw_per_file[1][0] = HunkRawLines()  # type: ignore[index]
        with self.assertRaises(TypeError):
            raw_per_file[1][0].post_lines[9] = "x"  # type: ignore[index]
        verdict = analyze_state_surface(
            bin_and_bare,
            pre_texts={"ring1.py": "x = 1\n"},
            post_texts={"ring1.py": "lock = threading.Lock()\n"},
        )
        self.assertEqual(verdict.decision_for("ring1.py").matched_ring, "ring1")

    def test_duplicate_canonical_path_sections(self) -> None:
        dup_diff = ("diff --git a/emu/dup.cc b/emu/dup.cc\n"
                    "--- a/emu/dup.cc\n"
                    "+++ b/emu/dup.cc\n"
                    "@@ -1 +1 @@\n"
                    "-int a = 1;\n"
                    "+int a = 2;\n"
                    "diff --git a/emu/dup.cc b/emu/dup.cc\n"
                    "--- a/emu/dup.cc\n"
                    "+++ b/emu/dup.cc\n"
                    "@@ -2 +2 @@\n"
                    "-int b = 1;\n"
                    "+absl::MutexLock lock(&mu_);\n")
        dup_spans, dup_raw = parse_unified_diff_with_lines(dup_diff,
                                                           strict=False)
        self.assertEqual(len(dup_spans), 2)
        self.assertEqual(
            dup_raw[1][0].post_lines[2],
            "absl::MutexLock lock(&mu_);",
        )
        dup_verdict = analyze_state_surface(dup_diff)
        self.assertEqual(len(dup_verdict.file_decisions), 1)
        dec = dup_verdict.decision_for("emu/dup.cc")
        self.assertEqual(dec.disposition, "stateful")
        self.assertEqual(dec.matched_ring, "ring1")
        self.assertEqual(
            dup_verdict.stateful_hunks_by_file["emu/dup.cc"],
            dec.stateful_hunks,
        )

        both_stateful_diff = ("diff --git a/emu/multi.cc b/emu/multi.cc\n"
                              "--- a/emu/multi.cc\n"
                              "+++ b/emu/multi.cc\n"
                              "@@ -1 +1 @@\n"
                              '-#include "old.h"\n'
                              '+#include "new.h"\n'
                              "diff --git a/emu/multi.cc b/emu/multi.cc\n"
                              "--- a/emu/multi.cc\n"
                              "+++ b/emu/multi.cc\n"
                              "@@ -3 +3 @@\n"
                              "-  int a = 1;\n"
                              "+  if (a > 0) return;\n")
        provider = StubCommitFileProvider(
            pre_blobs={
                "emu/multi.cc":
                    '#include "old.h"\nvoid f() {\n  int a = 1;\n}\n',
                "emu/multi.h":
                    "class M { absl::Mutex mu_; };\n",
            },
            post_blobs={
                "emu/multi.cc": ('#include "new.h"\nvoid f() {\n'
                                 "  if (a > 0) return;\n}\n"),
                "emu/multi.h": "class M { absl::Mutex mu_; };\n",
            },
        )
        merged_verdict = analyze_state_surface(
            both_stateful_diff,
            commit_file_provider=provider,
            commit_sha="deadbeef",
        )
        self.assertEqual(len(merged_verdict.file_decisions), 1)
        m_dec = merged_verdict.decision_for("emu/multi.cc")
        self.assertEqual(m_dec.disposition, "stateful")
        self.assertEqual(m_dec.matched_ring, "ring2")
        self.assertEqual(m_dec.diff_tier, "tier_d")
        self.assertIn("import_or_preprocessor", m_dec.matched_tokens)
        self.assertIn("control_flow", m_dec.matched_tokens)
        self.assertIn("emu/multi.h", m_dec.companion_carrier_paths)
        self.assertEqual([h.hunk_index for h in m_dec.stateful_hunks], [0, 1])
        self.assertEqual(
            merged_verdict.stateful_hunks_by_file["emu/multi.cc"],
            m_dec.stateful_hunks,
        )

        # Direct verdict merge across ring2 + ring1 + distinct companions.
        v_merged = build_state_surface_verdict(
            "deadbeef",
            [
                StateSurfaceFileDecision(
                    rel_path="emu/x.cc",
                    disposition="stateful",
                    matched_ring="ring2",
                    matched_tokens=("control_flow",),
                    companion_carrier_paths=("emu/a.h",),
                    stateful_hunks=(StatefulHunkSpan(
                        file_path="emu/x.cc", hunk_index=0, ring="ring2"),),
                    diff_tier="tier_d",
                ),
                StateSurfaceFileDecision(
                    rel_path="emu/x.cc",
                    disposition="stateful",
                    matched_ring="ring1",
                    matched_tokens=("mutex_lock",),
                    companion_carrier_paths=("emu/b.h",),
                    stateful_hunks=(StatefulHunkSpan(
                        file_path="emu/x.cc", hunk_index=0, ring="ring1"),),
                    diff_tier="tier_d",
                ),
            ],
        )
        x_dec = v_merged.decision_for("emu/x.cc")
        self.assertEqual(x_dec.matched_ring, "ring1")
        self.assertEqual(x_dec.matched_tokens, ("control_flow", "mutex_lock"))
        self.assertEqual(x_dec.companion_carrier_paths, ("emu/a.h", "emu/b.h"))
        self.assertEqual([h.hunk_index for h in x_dec.stateful_hunks], [0, 1])
        self.assertEqual(v_merged.stateful_hunks_by_file["emu/x.cc"],
                         x_dec.stateful_hunks)


if __name__ == "__main__":
    unittest.main()
