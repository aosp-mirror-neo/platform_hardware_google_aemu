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
"""1:1 unit tests for `skip_sleep_guardrails` and its lexical maskers."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
import sys
import time
import unittest

from core.architecture_validators import validate_pure_zero_io_module
from lib.formal import skip_sleep_guardrails as ssg
from lib.formal import skip_sleep_masking as ssm
from lib.formal import skip_sleep_patterns as ssp

REPO_ROOT: Path = Path(__file__).absolute().parents[2]


class SkipSleepGuardrailsTest(unittest.TestCase):
    """Tests test-path classification, unlinked skip blocking, and sleep advice."""

    @staticmethod
    def _added_entries(source_text: str, *, start: int = 1) -> list[tuple[int, str]]:
        return [(idx, f"+{ln}") for idx, ln in enumerate(source_text.splitlines(), start)]

    @staticmethod
    def _scan_line_codes(
        path: str,
        entries: Sequence[tuple[int, str]],
        *,
        full_text: str | None = None,
        bug_context_radius: int = ssg.DEFAULT_BUG_CONTEXT_RADIUS,
    ) -> list[tuple[int, str]]:
        hits = ssg.scan_test_skip_and_sleep_entries(
            path,
            entries,
            full_text=full_text,
            bug_context_radius=bug_context_radius,
        )
        return [(h["line"], h["code"]) for h in hits]

    def _scan_source_codes(
        self,
        path: str,
        source_text: str,
        *,
        include_full_text: bool = True,
        bug_context_radius: int = ssg.DEFAULT_BUG_CONTEXT_RADIUS,
    ) -> list[tuple[int, str]]:
        entries = self._added_entries(source_text)
        return self._scan_line_codes(
            path,
            entries,
            full_text=source_text if include_full_text else None,
            bug_context_radius=bug_context_radius,
        )

    def test_modules_are_pure_zero_io(self) -> None:
        for rel in (
            "src/lib/formal/skip_sleep_python_mask.py",
            "src/lib/formal/skip_sleep_js_tracker.py",
            "src/lib/formal/skip_sleep_jsx_scan.py",
            "src/lib/formal/skip_sleep_clike_mask.py",
            "src/lib/formal/skip_sleep_masking.py",
            "src/lib/formal/skip_sleep_patterns.py",
            "src/lib/formal/skip_sleep_guardrails.py",
        ):
            with self.subTest(rel=rel):
                src = (REPO_ROOT / rel).read_text(encoding="utf-8")
                self.assertEqual(validate_pure_zero_io_module(src, rel), [])

    def test_is_test_path_across_languages(self) -> None:
        yes = (
            "tests/foo.py",
            "a/test/helper.cc",
            "pkg/testing/driver.ts",
            "src/__tests__/app.tsx",
            "foo_test.cc",
            "bar_tests.cpp",
            "baz_unittest.cc",
            "qux_unittests.py",
            "ui.test.tsx",
            "client.spec.ts",
            "dir/test_smoke.py",
            "pkg/WidgetTest.java",
            "pkg/WidgetTests.kt",
            "pkg/helper_test.go",
            "pkg/unit_test.rs",
            r"tests\win\测试_🚀_é_test.py",
        )
        for p in yes:
            with self.subTest(path=p):
                self.assertTrue(ssg.is_test_path(p))
        no = (
            "",
            ".tests/foo.py",
            "./.tests/foo.py",
            "src/lib/formal/skip_sleep_guardrails.py",
            "src/lib/f1_test_actions.py",
            "src/commands/harness/concurrency_test_check.py",
            "tests/readme.md",
            "docs/testing/notes.md",
            "emulator/worker.cc",
        )
        for p in no:
            with self.subTest(path=p):
                self.assertFalse(ssg.is_test_path(p))

    def test_has_bug_reference(self) -> None:
        self.assertTrue(ssg.has_bug_reference("reason='b/123456'"))
        self.assertTrue(ssg.has_bug_reference("# tracked by b/999"))
        self.assertTrue(ssg.has_bug_reference("http://b/999"))
        self.assertTrue(ssg.has_bug_reference("https://b.corp.google.com/issues/42"))
        self.assertTrue(ssg.has_bug_reference("https://issuetracker.google.com/issues/7"))
        self.assertFalse(ssg.has_bug_reference("a/b/123"))
        self.assertFalse(ssg.has_bug_reference("foo/b/456/bar"))
        self.assertFalse(ssg.has_bug_reference("sub/123456"))
        self.assertFalse(ssg.has_bug_reference("b/abc"))
        self.assertFalse(ssg.has_bug_reference(""))

    def test_blocks_unlinked_skips_across_languages(self) -> None:
        samples = [
            ("foo_test.cc", [(10, "+TEST(Suite, DISABLED_Flaky) {")]),
            ("foo_test.cc", [(10, "+TEST_F(Fixture, DISABLED_Race) {")]),
            ("foo_test.cc", [(11, '+  GTEST_SKIP() << "later";')]),
            ("WidgetTest.java", [(5, '+@Ignore("slow")')]),
            ("WidgetTest.java", [(5, '+@org.junit.Ignore("slow")')]),
            ("WidgetTest.kt", [(6, '+@Disabled("todo")')]),
            ("WidgetTest.kt", [(6, '+@org.junit.jupiter.api.Disabled("todo")')]),
            ("pkg_test.go", [(4, '+  t.Skip("flaky")')]),
            ("pkg_test.go", [(4, '+  t.Skipf("flaky %s", x)')]),
            ("pkg_test.go", [(4, "+  t.SkipNow()")]),
            ("unit_test.rs", [(4, "+#[ignore]")]),
            ("unit_test.rs", [(4, '+#[ignore = "todo"]')]),
            ("tests/a_test.py", [(3, "+@unittest.skip('flaky')")]),
            ("tests/a_test.py", [(3, "+@skipIf(True, 'no reason')")]),
            ("tests/a_test.py", [(3, "+@skipUnless(False, 'skip')")]),
            ("tests/a_test.py", [(7, "+    self.skipTest('later')")]),
            ("tests/a_test.py", [(4, "+@pytest.mark.skip")]),
            ("tests/a_test.py", [(4, "+@pytest.mark.skipif(True)")]),
            ("tests/a_test.py", [(8, "+    pytest.skip('wip')")]),
            ("app.test.ts", [(2, "+test.skip('renders', () => {});")]),
            ("app.spec.js", [(2, "+it.skip('works', () => {});")]),
            ("app.spec.js", [(2, "+describe.skip('suite', () => {});")]),
            ("app.spec.js", [(2, "+xit('disabled', () => {});")]),
            ("app.spec.js", [(2, "+xdescribe('disabled', () => {});")]),
            ("app.spec.js", [(2, "+xtest('disabled', () => {});")]),
        ]
        for path, entries in samples:
            with self.subTest(path=path, line=entries[0][1]):
                hits = ssg.scan_test_skip_and_sleep_entries(path, entries)
                self.assertEqual(len(hits), 1, f"{path}: {hits}")
                self.assertEqual(hits[0]["severity"], "blocking")
                self.assertEqual(hits[0]["code"], ssg.TEST_SKIP_BLOCKING_CODE)

    def test_multiline_gtest_disabled_and_non_test_identifiers(self) -> None:
        # Multiline GTest macro with DISABLED_ on line 2 MUST trigger.
        multi = ssg.scan_test_skip_and_sleep_entries(
            "foo_test.cc",
            [(1, "+TEST_F(MyFixture,"), (2, "+       DISABLED_SlowCase) {")],
        )
        self.assertEqual([h["line"] for h in multi], [2])
        # Ordinary identifier/constant with DISABLED_ MUST NOT trigger.
        consts = ssg.scan_test_skip_and_sleep_entries(
            "foo_test.cc",
            [
                (1, "+constexpr int DISABLED_TIMEOUT_MS = 0;"),
                (2, "+enum Mode { DISABLED_MODE = 1 };"),
            ],
        )
        self.assertEqual(consts, [])

    def test_masking_preserves_code_after_url_and_quoted_comment_tokens(self) -> None:
        # `//` inside a string literal must NOT eat GTEST_SKIP() on the same line.
        cpp_url = 'const char* u = "https://example.com"; GTEST_SKIP();\n'
        self.assertEqual(
            self._scan_line_codes(
                "foo_test.cc", [(1, "+" + cpp_url.strip())], full_text=cpp_url,
            ),
            [(1, ssg.TEST_SKIP_BLOCKING_CODE)],
        )

        # `/*` inside a string literal must NOT hide following TEST(S, DISABLED_Flaky).
        cpp_str_cmt = (
            'const char* s = "foo/*";\n'
            "TEST(S, DISABLED_Flaky) {}\n"
            "/* real comment */\n"
        )
        hits2 = ssg.scan_test_skip_and_sleep_entries(
            "foo_test.cc",
            [(2, "+TEST(S, DISABLED_Flaky) {}")],
            full_text=cpp_str_cmt,
        )
        self.assertEqual(len(hits2), 1)

        # JS/TS string containing `https://` before `test.skip(...)`.
        ts_url = 'fetch("https://x"); test.skip("later", () => {});\n'
        hits3 = ssg.scan_test_skip_and_sleep_entries(
            "app.test.ts", [(1, "+" + ts_url.strip())], full_text=ts_url,
        )
        self.assertEqual(len(hits3), 1)

        # Python triple-quoted string containing a single quote before `# comment`.
        py_hits = ssg.scan_test_skip_and_sleep_entries(
            "tests/q_test.py",
            [(1, "+x = '''it's'''  # @unittest.skip('doc')")],
        )
        self.assertEqual(py_hits, [])

        # Single-line triple-quoted string wrapping time.sleep without full_text.
        self.assertEqual(
            ssg.scan_test_skip_and_sleep_entries(
                "tests/q_test.py", [(1, '+"""time.sleep(1)"""')],
            ),
            [],
        )

    def test_allows_bug_linked_skips_and_forbids_borrowing_sibling_comment(self) -> None:
        # Inline bug link
        self.assertEqual(
            ssg.scan_test_skip_and_sleep_entries(
                "foo_test.cc",
                [(1, "+TEST(S, DISABLED_Flaky) { // b/572839247")],
            ),
            [],
        )
        # Adjacent line in hunk
        self.assertEqual(
            ssg.scan_test_skip_and_sleep_entries(
                "tests/a_test.py",
                [
                    (4, "+# Re-enable after fixing race: b/123456"),
                    (5, "+@unittest.skip('flaky on win')"),
                ],
            ),
            [],
        )
        # Comment containing DISABLED_ above linked skip does NOT break upward scan.
        self.assertEqual(
            ssg.scan_test_skip_and_sleep_entries(
                "foo_test.cc",
                [
                    (1, "+// b/123456"),
                    (2, "+// Previously called DISABLED_Old"),
                    (3, "+TEST(S, DISABLED_Case) {}"),
                ],
            ),
            [],
        )
        # Unified-diff context line (`" "`) provides bug link even without full_text.
        diff = (
            "diff --git a/tests/c_test.py b/tests/c_test.py\n"
            "--- a/tests/c_test.py\n"
            "+++ b/tests/c_test.py\n"
            "@@ -1,2 +1,3 @@\n"
            " # Tracked in b/777888\n"
            "+@unittest.skip('temporarily disabled')\n"
            " def test_case():\n"
        )
        ctx = ssm.extract_unified_diff_context_lines(diff)
        self.assertEqual(
            ssg.scan_test_skip_and_sleep_entries(
                "tests/c_test.py",
                [(2, "+@unittest.skip('temporarily disabled')")],
                context_lines=ctx.get("tests/c_test.py"),
            ),
            [],
        )
        # Multi-line decorator tracked via hunk following line.
        self.assertEqual(
            ssg.scan_test_skip_and_sleep_entries(
                "tests/a_test.py",
                [
                    (10, "+@unittest.skip("),
                    (11, "+    'tracked in b/987654'"),
                    (12, "+)"),
                ],
            ),
            [],
        )
        # Beyond radius still blocks.
        far = "# b/111\n\n\n\n@unittest.skip('far')\ndef test_x():\n    pass\n"
        far_hits = ssg.scan_test_skip_and_sleep_entries(
            "tests/far_test.py",
            [(5, "+@unittest.skip('far')")],
            full_text=far,
            bug_context_radius=1,
        )
        self.assertEqual(len(far_hits), 1)

        # Sibling skip directive on next line cannot lend its bug link.
        sibling_hits = ssg.scan_test_skip_and_sleep_entries(
            "tests/sib_test.py",
            [
                (1, "+@unittest.skip('unlinked')"),
                (2, "+@unittest.skip('tracked in b/123456')"),
            ],
        )
        self.assertEqual([h["line"] for h in sibling_hits], [1])

        # Closed unlinked skip MUST NOT borrow trailing `# b/123` of next skip.
        borrow_hits = ssg.scan_test_skip_and_sleep_entries(
            "tests/sib_test.py",
            [
                (1, "+@unittest.skip('unlinked')"),
                (2, "+# b/123456"),
                (3, "+@unittest.skip('next test')"),
            ],
        )
        self.assertEqual([h["line"] for h in borrow_hits], [1])

    def test_self_dogfood_zero_false_positives_on_formal_tests(self) -> None:
        self_path = REPO_ROOT / "tests/formal/skip_sleep_guardrails_test.py"
        self.assertTrue(self_path.is_file(), f"Missing self file: {self_path}")
        # Under Bazel only `srcs` (`skip_sleep_guardrails_test.py`) is mounted
        # in runfiles; full source-tree runs also dogfood sibling test files.
        checked = 0
        for rel in (
            "tests/formal/skip_sleep_guardrails_test.py",
            "tests/formal/stage0_tree_checks_test.py",
            "tests/formal/stage0_ratchet_checks_test.py",
            "tests/review_gate_v2_test.py",
        ):
            p = REPO_ROOT / rel
            if not p.is_file():
                continue
            checked += 1
            text = p.read_text(encoding="utf-8")
            entries = self._added_entries(text)
            hits = ssg.scan_test_skip_and_sleep_entries(rel, entries, full_text=text)
            skip_hits = [h for h in hits if h["code"] == ssg.TEST_SKIP_BLOCKING_CODE]
            with self.subTest(rel=rel):
                self.assertEqual(
                    skip_hits, [], f"False-positive skips in {rel}: {skip_hits}",
                )
        self.assertGreaterEqual(checked, 1)

    def test_ignores_comments_docstrings_and_non_test_files(self) -> None:
        self.assertEqual(
            ssg.scan_test_skip_and_sleep_entries(
                "src/worker.py", [(1, "+time.sleep(1)"), (2, "+@unittest.skip('x')")],
            ),
            [],
        )
        self.assertEqual(
            ssg.scan_test_skip_and_sleep_entries(
                "tests/a_test.py", [(1, "-time.sleep(1)")],
            ),
            [],
        )
        self.assertEqual(
            ssg.scan_test_skip_and_sleep_entries(
                "tests/a_test.py",
                [
                    (1, "+# Do not use time.sleep(1) or DISABLED_Foo"),
                    (2, "+x = 'hash # inside'  # time.sleep(2)"),
                ],
            ),
            [],
        )
        py_src = (
            "def test_doc():\n"
            '    """Avoid time.sleep(5) and @unittest.skip(\'x\')."""\n'
            "    assert True\n"
        )
        self.assertEqual(
            ssg.scan_test_skip_and_sleep_entries(
                "tests/doc_test.py",
                [(2, '+    """Avoid time.sleep(5) and @unittest.skip(\'x\')."""')],
                full_text=py_src,
            ),
            [],
        )
        cpp_src = (
            "/*\n"
            "  sleep_for(10ms);\n"
            "  TEST(S, DISABLED_Example) {}\n"
            "*/\n"
            "int ok = 1;\n"
        )
        self.assertEqual(
            ssg.scan_test_skip_and_sleep_entries(
                "unit_test.cc",
                [(2, "+  sleep_for(10ms);"), (3, "+  TEST(S, DISABLED_Example) {}")],
                full_text=cpp_src,
            ),
            [],
        )

    def test_warns_on_test_sleeps_and_linear_settimeout_check(self) -> None:
        cases = [
            ("t_test.cc", "+  std::this_thread::sleep_for(10ms);"),
            ("t_test.cc", "+  std::this_thread::sleep_until(t);"),
            ("t_test.cc", "+  absl::SleepFor(absl::Seconds(1));"),
            ("t_test.cc", "+  usleep(500);"),
            ("FooTest.java", "+  Thread.sleep(100);"),
            ("FooTest.kt", "+  TimeUnit.SECONDS.sleep(1);"),
            ("pkg_test.go", "+  time.Sleep(time.Second)"),
            ("unit_test.rs", "+  std::thread::sleep(dur);"),
            ("tests/a_test.py", "+  time.sleep(0.5)"),
            ("tests/a_test.py", "+  await asyncio.sleep(0.1)"),
            ("ui.test.ts", "+  await new Promise(r => setTimeout(r, 50));"),
        ]
        for path, line in cases:
            with self.subTest(path=path, line=line):
                hits = ssg.scan_test_skip_and_sleep_entries(path, [(5, line)])
                self.assertEqual(len(hits), 1)
                self.assertEqual(hits[0]["severity"], "warning")
                self.assertEqual(hits[0]["code"], ssg.TEST_SLEEP_ADVISORY_CODE)

        # Ensure setTimeout detector is truly O(N) on adversarial repeated
        # `await ` and BOTH tokens together (`setTimeout(` + `await`).
        t0 = time.monotonic()
        adv = ("await " * 4000) + "x"
        self.assertFalse(ssg._has_settimeout_wait(adv))
        both_adv = ("setTimeout(a,1);" * 4000) + ("await x;" * 4000)
        self.assertFalse(ssg._has_settimeout_wait(both_adv))
        no_semi_adv = ("await " * 4000) + "y; setTimeout(a,1);"
        self.assertFalse(ssg._has_settimeout_wait(no_semi_adv))
        tracing = sys.gettrace() is not None or (
            hasattr(sys, "monitoring")
            and any(
                sys.monitoring.get_tool(tid) is not None
                for tid in (sys.monitoring.DEBUGGER_ID, sys.monitoring.COVERAGE_ID)
            )
        )
        self.assertLess(time.monotonic() - t0, 2.0 if tracing else 0.5)
        self.assertEqual(
            ssg.scan_test_skip_and_sleep_entries("ui.test.ts", [(1, "+" + adv)]),
            [],
        )
        self.assertEqual(
            ssg.scan_test_skip_and_sleep_entries(
                "ui.test.ts", [(1, "+setTimeout(a,1); await x;")],
            ),
            [],
        )

    def test_gtest_disabled_constant_inside_bug_linked_body_not_flagged(
        self,
    ) -> None:
        src = (
            "TEST(Suite, DISABLED_Case) {  // b/572839247\n"
            "  EXPECT_EQ(status, DISABLED_MODE);\n"
            "  EXPECT_NE(other, DISABLED_OTHER);\n"
            "}\n"
        )
        self.assertEqual(self._scan_source_codes("foo_test.cc", src), [])

        # Back-to-back multiline `TEST_F(F,\n DISABLED_B)` right after linked
        # `TEST(S, DISABLED_A)` still catches the unlinked `DISABLED_B`.
        back_to_back = (
            "TEST(Suite, DISABLED_A) {}  // b/123456\n"
            "TEST_F(MyFixture,\n"
            "       DISABLED_B) {}\n"
        )
        self.assertEqual(
            self._scan_source_codes("foo_test.cc", back_to_back),
            [(3, ssg.TEST_SKIP_BLOCKING_CODE)],
        )

    def test_skip_and_sleep_patterns_scoped_by_extension(self) -> None:
        cross_lang = [
            ("unit_test.rs", "+let xs = it.skip(1).collect();"),
            ("foo_test.cc", "+context.skip(4);"),
            ("foo_test.cc", "+xit(1);"),
            ("tests/a_test.py", "+context.skip(4)"),
            ("tests/a_test.py", "+xit(1)"),
            ("WidgetTest.java", "+it.skip(1);"),
            ("tests/a_test.py", "+await new Promise(setTimeout(f, 1))"),
            ("pkg_test.go", "+time.sleep(1)"),
            ("foo_test.cc", "+Thread.sleep(1);"),
        ]
        for path, line in cross_lang:
            with self.subTest(path=path, line=line):
                self.assertEqual(
                    ssg.scan_test_skip_and_sleep_entries(path, [(1, line)]),
                    [],
                )

    def test_multiline_sibling_skip_barrier_and_comment_block_lookahead(
        self,
    ) -> None:
        # 2-line comment block above a Python sibling skip cannot be borrowed.
        py_block = [
            (1, "+@unittest.skip('unlinked')"),
            (2, "+# Tracked in b/123456"),
            (3, "+# Wait until race fix lands"),
            (4, "+@unittest.skip('next test')"),
        ]
        self.assertEqual(
            self._scan_line_codes("tests/s_test.py", py_block),
            [(1, ssg.TEST_SKIP_BLOCKING_CODE)],
        )

        # Forward borrow blocked by multiline GTest `TEST_F(F,\n DISABLED_...)`.
        fwd_cpp = [
            (1, "+TEST(A, DISABLED_First) {}"),
            (2, "+TEST_F(MyFixture,"),
            (3, "+       DISABLED_Second) {}  // b/999"),
        ]
        self.assertEqual(
            self._scan_line_codes("foo_test.cc", fwd_cpp),
            [(1, ssg.TEST_SKIP_BLOCKING_CODE)],
        )

        # Multi-line comment block above multiline GTest cannot be borrowed.
        cmt_cpp = [
            (1, "+TEST(A, DISABLED_First) {}"),
            (2, "+// b/999"),
            (3, "+// flaky on win"),
            (4, "+TEST_F(MyFixture,"),
            (5, "+       DISABLED_Second) {}"),
        ]
        self.assertEqual(
            self._scan_line_codes("foo_test.cc", cmt_cpp, bug_context_radius=3),
            [(1, ssg.TEST_SKIP_BLOCKING_CODE)],
        )

        # Backward borrow blocked by multiline GTest sibling.
        bwd_cpp = [
            (1, "+// b/999"),
            (2, "+TEST_F(MyFixture,"),
            (3, "+       DISABLED_First) {}"),
            (4, "+TEST(B, DISABLED_Second) {}"),
        ]
        self.assertEqual(
            self._scan_line_codes("foo_test.cc", bwd_cpp, bug_context_radius=3),
            [(4, ssg.TEST_SKIP_BLOCKING_CODE)],
        )

        # Closed unlinked skip must NOT borrow bug link from a multiline
        # block comment (`/*\n * b/999\n */`) belonging to the next skip.
        blk_src = (
            "TEST(A, DISABLED_First) {}\n"
            "/*\n"
            " * b/999\n"
            " */\n"
            "TEST(B, DISABLED_Second) {}\n"
        )
        self.assertEqual(
            self._scan_source_codes("foo_test.cc", blk_src, bug_context_radius=3),
            [(1, ssg.TEST_SKIP_BLOCKING_CODE)],
        )
        self.assertEqual(
            self._scan_source_codes(
                "foo_test.cc", blk_src, include_full_text=False, bug_context_radius=3,
            ),
            [(1, ssg.TEST_SKIP_BLOCKING_CODE)],
        )

        # Unstarred interior line inside `/* ... */` before sibling skip.
        unstarred_src = (
            "TEST(A, DISABLED_First) {}\n"
            "/*\n"
            "  b/999\n"
            "*/\n"
            "TEST(B, DISABLED_Second) {}\n"
        )
        self.assertEqual(
            self._scan_source_codes("foo_test.cc", unstarred_src, bug_context_radius=3),
            [(1, ssg.TEST_SKIP_BLOCKING_CODE)],
        )
        self.assertEqual(
            self._scan_source_codes(
                "foo_test.cc",
                unstarred_src,
                include_full_text=False,
                bug_context_radius=3,
            ),
            [(1, ssg.TEST_SKIP_BLOCKING_CODE)],
        )

        # Block comment above a non-skipped test remains linkable for `First`.
        non_sib_src = (
            "TEST(A, DISABLED_First) {}\n"
            "/*\n"
            " * b/999\n"
            " */\n"
            "TEST(B, Enabled) {}\n"
        )
        self.assertEqual(
            self._scan_source_codes("foo_test.cc", non_sib_src, bug_context_radius=3),
            [],
        )

    def test_multiline_gtest_head_bug_ref_not_borrowed_by_prior_skip(self) -> None:
        # Prior unlinked skip must NOT borrow a bug reference placed on the opening
        # or intermediate line of a following multiline C++ GTest skip macro, while
        # the multiline `DISABLED_Second` itself stays linked via its upward scan.
        cases = (
            (
                "one_line_offset_bug_on_head",
                (
                    "TEST(A, DISABLED_First) {}\n"
                    "TEST_F(MyFixture, // b/999\n"
                    "       DISABLED_Second) {}\n"
                ),
            ),
            (
                "two_line_offset_bug_on_head",
                (
                    "TEST(A, DISABLED_First) {}\n"
                    "TEST_F( // b/999\n"
                    "    MyFixture,\n"
                    "    DISABLED_Second) {}\n"
                ),
            ),
            (
                "two_line_offset_bug_on_fixture_line",
                (
                    "TEST(A, DISABLED_First) {}\n"
                    "TEST_F(\n"
                    "    MyFixture, // b/999\n"
                    "    DISABLED_Second) {}\n"
                ),
            ),
            (
                "two_line_offset_comment_between_head_and_disabled",
                (
                    "TEST(A, DISABLED_First) {}\n"
                    "TEST_F(MyFixture, // b/999\n"
                    "       // flaky on arm64\n"
                    "       DISABLED_Second) {}\n"
                ),
            ),
        )
        for label, src in cases:
            for include_full_text in (True, False):
                with self.subTest(case=label, include_full_text=include_full_text):
                    self.assertEqual(
                        self._scan_source_codes(
                            "foo_test.cc", src, include_full_text=include_full_text,
                        ),
                        [(1, ssg.TEST_SKIP_BLOCKING_CODE)],
                    )

    def test_masking_java_text_block_cpp_digit_sep_rust_go_and_tsx(self) -> None:
        # Java `\u0041` triggers linear fallback + escaped `\"""` in text block.
        java_src = (
            'String u = "\\u0041";\n'
            'String tb = """\n'
            '  \\""" @Ignore\n'
            '  """;\n'
            "@Ignore\n"
            "void testX() {}\n"
        )
        self.assertEqual(
            self._scan_line_codes(
                "WidgetTest.java",
                [(3, '+  \\""" @Ignore'), (5, "+@Ignore")],
                full_text=java_src,
            ),
            [(5, ssg.TEST_SKIP_BLOCKING_CODE)],
        )

        # C++14 digit separator in `.mm` fallback MUST NOT swallow GTEST_SKIP().
        mm_src = "int x = 1'000; GTEST_SKIP();\n"
        self.assertEqual(
            self._scan_line_codes(
                "mac_test.mm", [(1, "+" + mm_src.strip())], full_text=mm_src,
            ),
            [(1, ssg.TEST_SKIP_BLOCKING_CODE)],
        )
        linear_cpp = ssm.mask_clike_linear(mm_src, is_cpp=True)
        self.assertIn("GTEST_SKIP()", linear_cpp)

        # Rust `br"C:\"` raw byte string + `cr#"..."#` + multiline `"` string.
        rs_raw = 'let p = br"C:\\"; std::thread::sleep(dur);\n'
        self.assertEqual(
            len(self._scan_line_codes(
                "unit_test.rs", [(1, "+" + rs_raw.strip())], full_text=rs_raw,
            )),
            1,
        )
        rs_craw = 'let c = cr#"\\""#; std::thread::sleep(dur);\n'
        self.assertEqual(
            len(self._scan_line_codes(
                "unit_test.rs", [(1, "+" + rs_craw.strip())], full_text=rs_craw,
            )),
            1,
        )
        rs_multi = (
            'let msg = "line1\n'
            "#[ignore]\n"
            'line3";\n'
            "#[ignore]\n"
            "fn t() {}\n"
        )
        self.assertEqual(
            self._scan_line_codes(
                "unit_test.rs",
                [(2, "+#[ignore]"), (4, "+#[ignore]")],
                full_text=rs_multi,
            ),
            [(4, ssg.TEST_SKIP_BLOCKING_CODE)],
        )

        # Go raw backtick string has NO backslash escapes (`C:\` must close).
        go_src = 'const p = `C:\\`; t.Skip("flaky")\n'
        self.assertEqual(
            len(self._scan_line_codes(
                "pkg_test.go", [(1, "+" + go_src.strip())], full_text=go_src,
            )),
            1,
        )
        go_lin = ssm.mask_clike_linear(go_src, raw_backtick=True)
        self.assertIn("t.Skip", go_lin)

        # `.tsx` template literal with backslash-newline preserves line 3.
        tsx_src = (
            "const s = `a\\\n"
            "b ${`inner`}`;\n"
            "test.skip('late', () => {});\n"
        )
        tsx_lin = ssm.mask_clike_linear(tsx_src, supports_backtick=True).split("\n")
        self.assertIn("test.skip", tsx_lin[2])
        self.assertEqual(
            self._scan_line_codes(
                "ui.test.tsx",
                [(3, "+test.skip('late', () => {});")],
                full_text=tsx_src,
            ),
            [(3, ssg.TEST_SKIP_BLOCKING_CODE)],
        )

    def test_extract_unified_diff_context_lines_edge_cases(self) -> None:
        # Truncated hunk recovers `diff --git` & resets `no_prefix` + `@@`.
        diff = (
            "diff --git a.py a.py\n"
            "--- a.py\n"
            "+++ a.py\n"
            "@@ -1,1 +1,4 @@\n"
            "+x = 1\n"
            "diff --git a/tests/b_test.py b/tests/b_test.py\n"
            "--- a/tests/b_test.py\n"
            "+++ b/tests/b_test.py\n"
            "@@ -1,1 +1,3 @@\n"
            "+pass\n"
            "@@ -10,1 +10,2 @@\n"
            " # b/424242\n"
            "+@unittest.skip('x')\n"
        )
        ctx = ssm.extract_unified_diff_context_lines(diff)
        self.assertEqual(ctx.get("tests/b_test.py"), {10: "# b/424242"})

        # Stray `+++ ` without prior `--- ` is ignored.
        stray = (
            "+++ b/tests/ghost_test.py\n"
            "@@ -1,1 +1,1 @@\n"
            " # b/1\n"
        )
        self.assertEqual(ssm.extract_unified_diff_context_lines(stray), {})

        # Fallback unquoting strips `b/` when `not no_prefix`.
        bad_quote = (
            "diff --git a/tests/q_test.py b/tests/q_test.py\n"
            "--- a/tests/q_test.py\n"
            '+++ b/tests/"bad\n'
            "@@ -1,1 +1,1 @@\n"
            " # b/9\n"
        )
        ctx_q = ssm.extract_unified_diff_context_lines(bad_quote)
        self.assertIn('tests/"bad', ctx_q)

    def test_invalid_radius_raises_value_error(self) -> None:
        for bad in (-1, True, False, "2"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    ssg.scan_test_skip_and_sleep_entries(
                        "tests/a_test.py",
                        [(1, "+pass")],
                        bug_context_radius=bad,  # type: ignore[arg-type]
                    )

    def test_test_sleep_advisories_post_tool_helper(self) -> None:
        self.assertEqual(
            ssg.test_sleep_advisories("src/worker.py", "time.sleep(1)\n"), [],
        )
        self.assertEqual(ssg.test_sleep_advisories("tests/a_test.py", ""), [])
        self.assertEqual(
            ssg.test_sleep_advisories("tests/a_test.py", "# time.sleep(1)\n"), [],
        )
        single = ssg.test_sleep_advisories(
            "tests/测试_🚀_é_test.py", "def test_w():\n    time.sleep(0.2)\n",
        )
        self.assertEqual(len(single), 1)
        self.assertIn("time.sleep", single[0])
        self.assertNotIn("more)", single[0])
        long_sleep = (
            "std::this_thread::sleep_for(std::chrono::milliseconds("
            "1000000000000000000000000000000000000000000000000000));\n"
            "usleep(10);\n"
        )
        multi = ssg.test_sleep_advisories("tests/a_test.cc", long_sleep)
        self.assertEqual(len(multi), 1)
        self.assertIn("(+1 more)", multi[0])
        self.assertIn("...", multi[0])
        broken_py = "def test_bad(:\n    time.sleep(1)\n"
        self.assertEqual(
            len(ssg.test_sleep_advisories("tests/b_test.py", broken_py)), 1,
        )

    def test_unclosed_single_line_quote_does_not_leak_onto_next_line(self) -> None:
        # Unclosed quote on line 1 must not emit a closing quote on line 2,
        # otherwise `// b/123456` stops being recognized as comment-only.
        src = (
            'test.skip(); const s = "unclosed\n'
            "// b/123456\n"
            'test.skip("sibling", () => {});\n'
        )
        masked = ssm.mask_clike_linear(src, supports_backtick=True).split("\n")
        self.assertEqual(masked[1].strip(), "")
        self.assertEqual(
            self._scan_source_codes("ui.test.tsx", src),
            [(1, ssg.TEST_SKIP_BLOCKING_CODE)],
        )

    def test_clike_linear_masks_js_ts_regex_literals_without_eating_code(self) -> None:
        mask_cases = (
            ("regex_after_eq", "const re1 = /'/g;\n", False, 'const re1 = "";'),
            ("regex_with_backtick", "const re2 = /`/;\n", False, 'const re2 = "";'),
            (
                "regex_after_if",
                "if (cond) /'/g.test(s);\n",
                False,
                'if (cond) "".test(s);',
            ),
            (
                "division_chain",
                "const ratio = a / b / c;\n",
                False,
                "const ratio = a / b / c;",
            ),
            (
                "asi_newline_not_regex",
                "const v = getVal()\n!/`/.test(s)\n",
                False,
                '!"".test(s)',
            ),
            (
                "regex_after_block_brace",
                "if (cond) { doA(); }\n/>`/.test(s)\n",
                False,
                '"".test(s)',
            ),
            (
                "unclosed_quote_then_not_regex",
                'const s = "unclosed\n!/\'/.test(s); test.skip(\'x\', () => {});\n',
                False,
                '!"".test(s); test.skip(\'\', () => {});',
            ),
            (
                "jsx_expr_regex",
                "const el = <span>{/'/g.test(s)}</span>;\n",
                True,
                'const el = <span>{"".test(s)}</span>;',
            ),
            (
                "ts_generic_arrow_non_jsx",
                "const f = <T>(x: T) => /'/g.test(s);\n",
                False,
                'const f = <T>(x: T) => "".test(s);',
            ),
            (
                "tsx_after_closing_tag",
                "<div>a/b</div>; const re = /'/g;\n",
                True,
                '<div>a/b</div>; const re = "";',
            ),
            (
                "tsx_generic_arrow_comma",
                "const f = <T,>(x: T) => /'/g.test(s);\n",
                True,
                'const f = <T,>(x: T) => "".test(s);',
            ),
            (
                "tsx_generic_arrow_extends",
                "const f = <T extends Map<string, () => void>>(x: T) => /'/g.test(s);\n",
                True,
                'const f = <T extends Map<string, () => void>>(x: T) => "".test(s);',
            ),
            (
                "tsx_generic_tag_arrow_type",
                "const el = <Comp<() => void> onClick={fn} />; const ok = /'/.test(s);\n",
                True,
                'const el = <Comp<() => void> onClick={fn} />; const ok = "".test(s);',
            ),
        )
        for label, src, jsx, expected_last in mask_cases:
            with self.subTest(case=label):
                lines = ssm.mask_clike_linear(
                    src, supports_backtick=True, supports_jsx=jsx,
                ).rstrip("\n").split("\n")
                self.assertEqual(lines[-1], expected_last)

        tsx_skip_cases = (
            (
                "braced_self_close",
                "const el = <div><Icon size={16} />{test.skip('a', () => {})}</div>;",
            ),
            (
                "keyword_prop_self_close",
                "const el = <div><Fade in />{test.skip('b', () => {})}</div>;",
            ),
            (
                "generic_jsx_tag",
                "const el = <div><List<string> items={xs} />"
                "{test.skip('c', () => {})}</div>;",
            ),
            (
                "nested_jsx_prop",
                "const el = <Modal header={<Icon size={16} />}>"
                "{test.skip('d', () => {})}</Modal>;",
            ),
            (
                "nested_kw_prop",
                'const el = <Outer prop={<Fade in />} label="a/b" />'
                "{test.skip('e', () => {})};",
            ),
            (
                "jsx_text_slash",
                "const el = <span>{count}/{total} {test.skip('f', () => {})}</span>;",
            ),
            (
                "jsx_text_apostrophe",
                "const el = <p>don't click</p>; test.skip('j1', () => {});",
            ),
            (
                "jsx_text_url_slashes",
                "const el = <a href={u}>https://example.com</a>; test.skip('j2', () => {});",
            ),
            (
                "jsx_text_block_comment_open",
                "const el = <p>glob /* star</p>; test.skip('j3', () => {});",
            ),
            (
                "jsx_text_backtick",
                "const el = <p>press ` key</p>; test.skip('j4', () => {});",
            ),
            (
                "jsx_fragment",
                "const el = <>a/b {test.skip('j5', () => {})}</>;",
            ),
            (
                "jsx_after_closing_tag_skip",
                "const el = <div>a/b</div>; const re = /'/g; test.skip('j6', () => {});",
            ),
            (
                "tsx_generic_tag_arrow_skip",
                "const el = <Comp<() => void> onClick={fn} />; "
                "const ok = /'/.test(s); test.skip('j7', () => {});",
            ),
            (
                "tsx_generic_arrow_comma_skip",
                "const el = <Icon size={16} />; const f = <T,>(x: T) => x; "
                "const ok = /'/.test(s); test.skip('j8', () => {});",
            ),
            (
                "ts_nonnull_div",
                "const r = getVal()! / 2; test.skip('g', () => {}); // note",
            ),
            (
                "regex_gt_and_not",
                "const re3 = />/g; const ok = !/'/.test(s); test.skip('h', () => {});",
            ),
        )
        for label, line in tsx_skip_cases:
            with self.subTest(tsx=label):
                self.assertEqual(
                    self._scan_source_codes("ui.test.tsx", f"{line}\n"),
                    [(1, ssg.TEST_SKIP_BLOCKING_CODE)],
                )

        sleep_src = "const re = /`/;\nawait new Promise(r => setTimeout(r, 50));\n"
        self.assertEqual(
            self._scan_line_codes(
                "ui.test.tsx",
                [(2, "+await new Promise(r => setTimeout(r, 50));")],
                full_text=sleep_src,
            ),
            [(2, ssg.TEST_SLEEP_ADVISORY_CODE)],
        )

        # Unclosed TS generics and partial-hunk opening tags must not stick in JSX text.
        tsx_no_fp_cases = (
            ("ts_type_generic", "type F = <T>(x: T) => void;\n// test.skip('commented')\n"),
            (
                "ts_default_type_arg",
                "const f = <T = string>(x: T) => x;\n// test.skip('commented')\n",
            ),
            (
                "ts_default_type_arg_with_later_close",
                "const f = <T = string>;\n// test.skip('commented')\n"
                "const ui = <T>ok</T>;\n",
            ),
            (
                "ts_generic_same_name_as_jsx",
                "type Mapper = <Item>(x: Item) => Item;\n// test.skip('disabled')\n"
                "const ui = <Item>hello</Item>;\n// test.skip('after jsx')\n",
            ),
            (
                "ts_generic_with_string_close_tag",
                'type F = <T>(x: T) => void;\n// test.skip("commented")\n'
                'const s = "</T>";\n',
            ),
            (
                "jsx_attr_element_balanced",
                '<div id="x">hello</div>\n// test.skip("commented")\n',
            ),
            ("partial_unclosed_div", "<div>\n  // test.skip('commented')\n"),
        )
        for label, src in tsx_no_fp_cases:
            with self.subTest(no_fp=label):
                self.assertEqual(self._scan_source_codes("ui.test.tsx", src), [])

        # Attributed JSX text keeps `//` literal inside element body.
        jsx_body_src = '<div id="x">// not a comment\n  test.skip("in text")\n</div>\n'
        self.assertEqual(
            self._scan_line_codes(
                "ui.test.tsx",
                [(2, '+  test.skip("in text")')],
                full_text=jsx_body_src,
            ),
            [(2, ssg.TEST_SKIP_BLOCKING_CODE)],
        )

    def test_diff_only_python_masks_multiline_string_interiors(self) -> None:
        # `full_text=None` must mask multiline docstrings/strings in `.py`,
        # including partial hunks that dedent below their opening context line
        # or open a multiline docstring whose closing delimiter lies outside the hunk.
        entries = [
            (10, "         self.assertTrue(True)"),
            (11, "+"),
            (12, "+    def test_doc(self):"),
            (13, '+        """Example usage:'),
            (14, "+        @unittest.skip('example')"),
            (15, "+        time.sleep(1)"),
            (16, '+        """'),
            (17, "+        s = '''"),
            (18, "+        time.sleep(2)"),
            (19, "+        '''"),
            (20, "+        time.sleep(3)"),
        ]
        self.assertEqual(
            self._scan_line_codes("tests/demo_test.py", entries, full_text=None),
            [(20, ssg.TEST_SLEEP_ADVISORY_CODE)],
        )

        unclosed_entries = [
            (10, "+    def test_partial_doc(self):"),
            (11, '+        """Partial hunk docstring:'),
            (12, "+        time.sleep(1)"),
            (13, "+        @unittest.skip('example')"),
        ]
        self.assertEqual(
            self._scan_line_codes("tests/demo_test.py", unclosed_entries, full_text=None),
            [],
        )

        # Hunk starting mid-docstring with only its closing `"""` must NOT
        # blank subsequent added skips/sleeps.
        closing_doc_entries = [
            (10, "        Returns True on success."),
            (11, '        """'),
            (12, '+    @unittest.skip("flaky")'),
            (13, "+    def test_new(self):"),
            (14, "+        time.sleep(5)"),
        ]
        self.assertEqual(
            self._scan_line_codes("tests/demo_test.py", closing_doc_entries, full_text=None),
            [
                (12, ssg.TEST_SKIP_BLOCKING_CODE),
                (14, ssg.TEST_SLEEP_ADVISORY_CODE),
            ],
        )

        # Opening `"""` inside `@unittest.skip("""...` preserves `(` so skip fires.
        skip_unclosed_arg = [
            (10, '+    @unittest.skip("""unclosed reason'),
            (11, "+        time.sleep(1)"),
        ]
        self.assertEqual(
            self._scan_line_codes("tests/demo_test.py", skip_unclosed_arg, full_text=None),
            [(10, ssg.TEST_SKIP_BLOCKING_CODE)],
        )

    def test_js_ts_template_interpolation_nonnull_and_member_division(self) -> None:
        # JS template literal fallback must not desync on `${a! / 2}` before skip.
        tpl_line = "const s = `${a! / 2}`; test.skip('after_tpl', () => {});"
        self.assertEqual(
            self._scan_source_codes("ui.test.tsx", f"{tpl_line}\n"),
            [(1, ssg.TEST_SKIP_BLOCKING_CODE)],
        )

        # TypeScript postfix `!` before `/` preserves skips and sleeps in `.ts` & `.tsx`.
        for ts_path in ("ui.test.ts", "ui.test.tsx"):
            with self.subTest(ts_path=ts_path):
                nonnull_skip = "const r = getVal()! / 2; test.skip('g', () => {}); // note"
                self.assertEqual(
                    self._scan_source_codes(ts_path, f"{nonnull_skip}\n"),
                    [(1, ssg.TEST_SKIP_BLOCKING_CODE)],
                )
                nonnull_sleep = (
                    "const r = getVal()! / 2; "
                    "await new Promise(f => setTimeout(f, 5)); // note"
                )
                self.assertEqual(
                    self._scan_source_codes(ts_path, f"{nonnull_sleep}\n"),
                    [(1, ssg.TEST_SLEEP_ADVISORY_CODE)],
                )
                prefix_not_regex = "const ok = !/'/.test(s); test.skip('h', () => {});"
                self.assertEqual(
                    self._scan_source_codes(ts_path, f"{prefix_not_regex}\n"),
                    [(1, ssg.TEST_SKIP_BLOCKING_CODE)],
                )

        # `.cjs`, `.mts`, and `.cts` test files are recognized and scanned end-to-end.
        for ext_path in ("ui.test.cjs", "ui.test.mts", "ui.test.cts"):
            with self.subTest(ext_path=ext_path):
                self.assertTrue(ssg.is_test_path(ext_path))
                line = "const r = getVal()! / 2; test.skip('k', () => {});"
                self.assertEqual(
                    self._scan_source_codes(ext_path, f"{line}\n"),
                    [(1, ssg.TEST_SKIP_BLOCKING_CODE)],
                )

        # Template `${...}` interpolations preserve skips/sleeps while masking statics.
        for js_path in ("ui.test.ts", "ui.test.tsx", "ui.test.js", "ui.test.mjs"):
            with self.subTest(tpl_path=js_path):
                tpl_skip = 'const x = `${test.skip("flaky", () => {})}`;'
                self.assertEqual(
                    self._scan_source_codes(js_path, f"{tpl_skip}\n"),
                    [(1, ssg.TEST_SKIP_BLOCKING_CODE)],
                )
                tpl_sleep = "const y = `${await new Promise(r => setTimeout(r, 500))}`;"
                self.assertEqual(
                    self._scan_source_codes(js_path, f"{tpl_sleep}\n"),
                    [(1, ssg.TEST_SLEEP_ADVISORY_CODE)],
                )
                tpl_static = (
                    'const s = `test.skip("doc", () => {}) '
                    '${"test.skip(\'str\', () => {})"}`;'
                )
                self.assertEqual(
                    self._scan_source_codes(js_path, f"{tpl_static}\n"), [],
                )

        # Regex containing backtick inside TS postfix `! / 2` template interpolation.
        tpl_rx = 'const t = `${(x as any)! / 2, /`/}`;\ntest.skip("after", () => {});\n'
        self.assertEqual(
            self._scan_source_codes("ui.test.tsx", tpl_rx),
            [(2, ssg.TEST_SKIP_BLOCKING_CODE)],
        )

        # `supports_jsx=True` works even without `supports_backtick=True`.
        jsx_only = ssm.mask_clike_linear(
            "const el = <span>don't</span>;\ntest.skip('x', () => {});\n",
            supports_jsx=True,
        )
        self.assertIn("test.skip", jsx_only)

        # Member-access keyword before `/` must not swallow subsequent skip calls.
        for js_path in ("ui.test.ts", "ui.test.tsx", "ui.test.js", "ui.test.mjs"):
            for expr in ("foo.return / 2", "foo?.return / 2", "obj.default / 2"):
                with self.subTest(js_member_div=(js_path, expr)):
                    src_ln = f"const r = {expr}; test.skip('m', () => {{}}); // note"
                    self.assertEqual(
                        self._scan_source_codes(js_path, f"{src_ln}\n"),
                        [(1, ssg.TEST_SKIP_BLOCKING_CODE)],
                    )

    def test_tsx_multiline_generics_nested_props_and_close_positions(self) -> None:
        # Multiline TS generic signatures in `.tsx` must not stick in JSX text mode.
        multi_ts = (
            "type F = <T>(\n"
            "  x: T,\n"
            "): T => x;\n"
            "// test.skip('commented')\n"
            "const el = <T>ok</T>;\n"
        )
        self.assertEqual(self._scan_source_codes("ui.test.tsx", multi_ts), [])

        # Bounded quoted-literal lookahead inside TS generic arrow checks stays linear.
        t_tsx = time.monotonic()
        adv_tsx = ("const f = <T>(x: '" + ("a" * 20000) + "');\n") + ("<T>(x);\n" * 600)
        masked_tsx = ssm.mask_clike_linear(
            adv_tsx, supports_backtick=True, supports_jsx=True,
        )
        self.assertTrue(masked_tsx)
        self.assertLess(time.monotonic() - t_tsx, 2.0)

        # Bounded JSX/TSX arrow lookahead stays linear on adversarial inputs.
        t_jsx = time.monotonic()
        adv_jsx = ("<a>(" * 5000) + " => </a>\n"
        self.assertTrue(
            ssm.mask_clike_linear(adv_jsx, supports_backtick=True, supports_jsx=True)
        )
        self.assertLess(time.monotonic() - t_jsx, 2.0)

        # TS generic arrow return type with nested `=>`, comments, and templates.
        tsx_nested_arrow = (
            "type F = <T>(x: T /* ) */, y: `${')'}`): "
            "{ cb: () => void; s: `=>;`; id: number } => x;\n"
            "// test.skip('commented_out', () => {});\n"
            "const el = <T>ok</T>;\n"
        )
        self.assertEqual(self._scan_source_codes("ui.test.tsx", tsx_nested_arrow), [])

        # Leading inline block comments before JSX apostrophes preserve skips.
        inline_blk_jsx = (
            "/* note */ const el = <p>don't</p>; test.skip('real', () => {});\n"
        )
        self.assertEqual(
            self._scan_source_codes("ui.test.tsx", inline_blk_jsx),
            [(1, ssg.TEST_SKIP_BLOCKING_CODE)],
        )

        # Bogus `</T>` inside strings and `//` comments does not trigger JSX text mode.
        for label, bogus_src in (
            (
                "string_wrapped_close_tag",
                'type F = <T>(x: T) => void;\n// test.skip("commented")\n'
                'const s = "prefix </T> suffix";\n',
            ),
            (
                "inline_comment_close_tag",
                'type F = <T>(x: T) => void;\n// test.skip("commented")\n'
                "code(); // </T>\n",
            ),
        ):
            with self.subTest(jsx_close=label):
                self.assertEqual(self._scan_source_codes("ui.test.tsx", bogus_src), [])

        # `scan_jsx_close_positions` runs linearly on unclosed `<a ` and `/[`.
        t0 = time.monotonic()
        self.assertIn("div", ssp.scan_jsx_close_positions("<div>" + "<a " * 2000 + "</div>"))
        self.assertIn("a", ssp.scan_jsx_close_positions(("/[" * 4000) + "</a>"))
        self.assertLess(time.monotonic() - t0, 0.5)

        # Member-access `.return`, `?.return`, and TS non-null `! / 2` before JSX.
        for label, bad_tsx in (
            (
                "dot_return_div",
                "const n = foo.return / 2;\n"
                "const el = <p>don't</p>; test.skip('x', () => {});\n",
            ),
            (
                "opt_return_div",
                "const n = foo?.return / 2;\n"
                "const el = <p>don't</p>; test.skip('x', () => {});\n",
            ),
            (
                "ts_non_null_div",
                "const n = (x as any)! / 2;\n"
                "const el = <p>don't</p>; test.skip('x', () => {});\n",
            ),
        ):
            with self.subTest(tsx_div=label):
                self.assertEqual(
                    self._scan_source_codes("ui.test.tsx", bad_tsx),
                    [(2, ssg.TEST_SKIP_BLOCKING_CODE)],
                )

        # Control-header regex and interface generic bare-brace do not unmask comments.
        for label, ok_tsx in (
            (
                "ctrl_paren_regex_string_close",
                "function f<T>(x: T): void {}\n"
                "if (ok) /'/.test(s); const x = '</T>';\n"
                "// test.skip('ok')\n",
            ),
            (
                "interface_generic_bare_brace",
                "interface Fn { <T>(x: T): void; }\n"
                "// test.skip('ok')\n"
                'const s = "prefix </T> suffix";\n',
            ),
        ):
            with self.subTest(tsx_ok=label):
                self.assertEqual(self._scan_source_codes("ui.test.tsx", ok_tsx), [])

        # Nested JSX elements inside `{...}` attribute expressions record close tags.
        for label, jsx_prop_src, skip_ln in (
            (
                "multiline_jsx_in_prop",
                "<Modal header={\n"
                '  <span>don\'t {test.skip("real", () => {})}</span>\n'
                "} />;\n",
                2,
            ),
            (
                "singleline_jsx_in_prop",
                '<Modal header={<span>don\'t</span>} />; test.skip("real", () => {});\n',
                1,
            ),
        ):
            with self.subTest(jsx_prop=label):
                self.assertIn("span", ssp.scan_jsx_close_positions(jsx_prop_src))
                self.assertEqual(
                    self._scan_source_codes("ui.test.tsx", jsx_prop_src),
                    [(skip_ln, ssg.TEST_SKIP_BLOCKING_CODE)],
                )

        t_brace = time.monotonic()
        ssp.scan_jsx_close_positions("<a x={" * 2000)
        self.assertLess(time.monotonic() - t_brace, 0.5)

    def test_python_diff_hunk_fstrings_docstrings_and_orphan_closes(self) -> None:
        # Python 3.12+ unclosed triple-quoted f-string in diff-only hunk masks interior.
        fstr_entries = [
            (10, '+    s = f"""unclosed fstring {x}'),
            (11, "+        time.sleep(1)"),
            (12, "+        @unittest.skip('example')"),
        ]
        self.assertEqual(
            self._scan_line_codes("tests/demo_test.py", fstr_entries, full_text=None),
            [],
        )

        # Orphan closing `"""` in a partial hunk preserves masking for later docstrings.
        orphan_then_doc = [
            (10, "        end of previous docstring"),
            (11, '        """'),
            (12, "+    def test_next(self):"),
            (13, '+        """Fresh docstring:'),
            (14, "+        @unittest.skip('doc example')"),
            (15, "+        time.sleep(1)"),
            (16, '+        """'),
            (17, "+        time.sleep(2)"),
        ]
        self.assertEqual(
            self._scan_line_codes("tests/demo_test.py", orphan_then_doc, full_text=None),
            [(17, ssg.TEST_SLEEP_ADVISORY_CODE)],
        )

        # Balanced docstrings after multiline signatures, at hunk start, and
        # after quoted triple delimiters tokenize cleanly without false positives.
        balanced_cases = (
            ("multiline_sig_docstring", [
                (10, "+def test_long("),
                (11, "+    a: int,"),
                (12, "+) -> None:"),
                (13, '+    """'),
                (14, "+    @unittest.skip('example')"),
                (15, "+    time.sleep(1)"),
                (16, '+    """'),
                (17, "+    assert a == 1"),
            ]),
            ("hunk_start_docstring", [
                (1, '+"""'),
                (2, "+@unittest.skip('example')"),
                (3, "+time.sleep(1)"),
                (4, '+"""'),
            ]),
            ("quoted_triple_before_multiline", [
                (10, "+s = '\"\"\"' + '''"),
                (11, "+time.sleep(1)"),
                (12, "+@unittest.skip('example')"),
                (13, "+'''"),
            ]),
        )
        for label, case_entries in balanced_cases:
            with self.subTest(py_balanced=label):
                self.assertEqual(
                    self._scan_line_codes("tests/demo_test.py", case_entries, full_text=None),
                    [],
                )

        # Over 1,050 malformed/unclosed lines run iteratively without RecursionError.
        many_bad = [(i + 1, '+x = "unclosed') for i in range(1050)]
        self.assertEqual(
            self._scan_line_codes("tests/demo_test.py", many_bad, full_text=None),
            [],
        )

        # Dedented partial Python edit fragments in `test_sleep_advisories` mask docs.
        dedented_frag = (
            "        self.assertTrue(True)\n"
            "    def test_doc(self):\n"
            '        """Example:\n'
            "        time.sleep(1)\n"
            '        """\n'
            "        return None\n"
        )
        self.assertEqual(ssg.test_sleep_advisories("tests/demo_test.py", dedented_frag), [])

        # Balanced docstrings followed by a later TokenError keep doc examples masked.
        doc_with_error_cases = (
            ("multiline_sig_then_unclosed_str", [
                (1, "+def test_long("),
                (2, "+    a: int,"),
                (3, "+) -> None:"),
                (4, '+    """'),
                (5, "+    @unittest.skip('example')"),
                (6, "+    time.sleep(1)"),
                (7, '+    """'),
                (8, '+    x = "unclosed'),
            ]),
            ("multiline_sig_unclosed_doc", [
                (1, "+def test_long("),
                (2, "+    a: int,"),
                (3, "+) -> None:"),
                (4, '+    """'),
                (5, "+    @unittest.skip('example')"),
                (6, "+    time.sleep(1)"),
            ]),
            ("hunk_start_doc_then_unclosed_str", [
                (1, '+"""'),
                (2, "+@unittest.skip('example')"),
                (3, "+time.sleep(1)"),
                (4, '+"""'),
                (5, '+x = "unclosed'),
            ]),
            ("hunk_start_doc_then_stray_triple", [
                (1, '+"""'),
                (2, "+@unittest.skip('example')"),
                (3, "+time.sleep(1)"),
                (4, '+"""'),
                (5, "+x = 1"),
                (6, '+"""'),
            ]),
            ("paren_doc_then_unclosed_str", [
                (1, "+msg = ("),
                (2, '+    """'),
                (3, "+    @unittest.skip('example')"),
                (4, "+    time.sleep(1)"),
                (5, '+    """'),
                (6, "+)"),
                (7, '+x = "unclosed'),
            ]),
        )
        for label, case_entries in doc_with_error_cases:
            with self.subTest(py_doc_err=label):
                self.assertEqual(
                    self._scan_line_codes("tests/demo_test.py", case_entries, full_text=None),
                    [],
                )

        # Whitespace-padded test paths still normalize extension and fire checks.
        self.assertEqual(
            self._scan_line_codes("tests/a_test.py ", [(1, "+@unittest.skip('x')")]),
            [(1, ssg.TEST_SKIP_BLOCKING_CODE)],
        )
        self.assertEqual(
            len(ssg.test_sleep_advisories("tests/a_test.py ", "time.sleep(1)\n")), 1,
        )

        # Balanced docstring -> orphan closing `"""` -> second docstring masks both.
        balanced_then_orphan = [
            (1, "+def test_first():"),
            (2, '+    """First balanced docstring'),
            (3, "+    time.sleep(9)"),
            (4, "+    @unittest.skip('first')"),
            (5, '+    """'),
            (6, "+    return 1"),
            (7, "+    orphan tail"),
            (8, '+    """'),
            (9, "+def test_second():"),
            (10, '+    """Second docstring'),
            (11, "+    time.sleep(2)"),
            (12, "+    @unittest.skip('second')"),
            (13, '+    """'),
            (14, "+    return 2"),
        ]
        self.assertEqual(
            self._scan_line_codes("tests/demo_test.py", balanced_then_orphan, full_text=None),
            [],
        )

        # Orphan closing triple quote preceded by interior lines ending in `=` or `):`
        # must NOT blank subsequent real skip/sleep lines.
        for label, orphan_entries in (
            ("interior_eq", [
                (1, "+    example ="),
                (2, '+    """'),
                (3, "+@unittest.skip('real')"),
                (4, "+time.sleep(1)"),
            ]),
            ("interior_def_then_paren_colon", [
                (1, "+    def fake_in_doc():"),
                (2, "+    see call(x):"),
                (3, '+    """'),
                (4, "+@unittest.skip('real')"),
            ]),
        ):
            with self.subTest(orphan_interior=label):
                hits = self._scan_line_codes(
                    "tests/demo_test.py", orphan_entries, full_text=None,
                )
                self.assertTrue(
                    any(code == ssg.TEST_SKIP_BLOCKING_CODE for _, code in hits),
                    hits,
                )

        # Balanced docstring whose interior ends with `=` and balanced multiline f-string
        # followed by orphan `"""` + second docstring still mask both docstrings.
        for label, entries_case in (
            ("balanced_doc_eq_interior_then_orphan", [
                (1, "+def test_first():"),
                (2, '+    """First doc'),
                (3, "+    time.sleep(9)"),
                (4, "+    x ="),
                (5, '+    """'),
                (6, "+    orphan tail"),
                (7, '+    """'),
                (8, "+def test_second():"),
                (9, '+    """Second doc'),
                (10, "+    time.sleep(2)"),
                (11, '+    """'),
            ]),
            ("multiline_fstring_then_orphan", [
                (1, '+msg = f"""'),
                (2, "+    {val} time.sleep(9)"),
                (3, '+"""'),
                (4, "+orphan tail"),
                (5, '+"""'),
                (6, "+def test_second():"),
                (7, '+    """Second doc'),
                (8, "+    time.sleep(2)"),
                (9, '+    """'),
            ]),
        ):
            with self.subTest(balanced_orphan=label):
                self.assertEqual(
                    self._scan_line_codes("tests/demo_test.py", entries_case, full_text=None),
                    [],
                )

    def test_python_partial_hunk_opening_headers_and_trailing_code(self) -> None:
        # Unclosed triple-quoted strings after trailing comments, containers, or `\`.
        for label, unclosed_entries in (
            ("def_trailing_comment_unclosed", [
                (1, "+def test_foo():  # noqa"),
                (2, '+    """'),
                (3, "+    @unittest.skip('doc example')"),
                (4, "+    time.sleep(1)"),
            ]),
            ("assign_paren_unclosed", [
                (1, "+FIXTURE = ("),
                (2, '+    """'),
                (3, "+    @unittest.skip('doc example')"),
                (4, "+    time.sleep(1)"),
            ]),
            ("assign_list_and_backslash_unclosed", [
                (1, "+FIXTURES: list[str] = ["),
                (2, '+    """'),
                (3, "+    @unittest.skip('doc example')"),
            ]),
            ("assign_backslash_unclosed", [
                (1, "+msg = \\"),
                (2, '+    """'),
                (3, "+    time.sleep(1)"),
            ]),
        ):
            with self.subTest(py_unclosed=label):
                self.assertEqual(
                    self._scan_line_codes(
                        "tests/demo_test.py", unclosed_entries, full_text=None,
                    ),
                    [],
                )

        # Orphan close followed by real skip and a new opening header masks the doc.
        for label, orphan_open_entries in (
            ("orphan_then_def_comment_doc", [
                (1, "+    orphan tail"),
                (2, '+    """'),
                (3, "+@unittest.skip('real_skip')"),
                (4, "+def test_foo():  # noqa"),
                (5, '+    """'),
                (6, "+    @unittest.skip('doc example')"),
                (7, '+    """'),
            ]),
            ("orphan_then_fixture_paren", [
                (1, "+    orphan tail"),
                (2, '+    """'),
                (3, "+@unittest.skip('real_skip')"),
                (4, "+FIXTURE = ("),
                (5, '+    """'),
                (6, "+    @unittest.skip('doc example')"),
                (7, '+    """'),
                (8, "+)"),
            ]),
            ("orphan_then_fixture_list", [
                (1, "+    orphan tail"),
                (2, '+    """'),
                (3, "+@unittest.skip('real_skip')"),
                (4, "+FIXTURES = ["),
                (5, '+    """'),
                (6, "+    @unittest.skip('doc example')"),
                (7, '+    """'),
                (8, "+]"),
            ]),
            ("orphan_then_msg_backslash", [
                (1, "+    orphan tail"),
                (2, '+    """'),
                (3, "+@unittest.skip('real_skip')"),
                (4, "+msg = \\"),
                (5, '+    """'),
                (6, "+    @unittest.skip('doc example')"),
                (7, '+    """'),
            ]),
        ):
            with self.subTest(py_orphan_open=label):
                self.assertEqual(
                    self._scan_line_codes(
                        "tests/demo_test.py", orphan_open_entries, full_text=None,
                    ),
                    [(3, ssg.TEST_SKIP_BLOCKING_CODE)],
                )

        # Chained multiline strings sharing a boundary row before a later orphan `"""`.
        chained_entries = [
            (1, '+"""'),
            (2, "+a"),
            (3, '+""" """'),
            (4, "+b"),
            (5, '+""", time.sleep(1)'),
            (6, "+x = 1"),
            (7, '+"""'),
        ]
        self.assertEqual(
            self._scan_line_codes("tests/demo_test.py", chained_entries, full_text=None),
            [(5, ssg.TEST_SLEEP_ADVISORY_CODE)],
        )

        # Bounded header lookback stays fast on large files with many docstrings.
        t_py = time.monotonic()
        big_py = "def test_big():\n" + (
            '    if cond:\n        """\n        note\n        """\n' * 400
        )
        self.assertEqual(ssg.test_sleep_advisories("tests/demo_test.py", big_py), [])
        self.assertLess(time.monotonic() - t_py, 2.0)

        # Orphan closing triple-quote recovery preserves trailing live code on its line.
        for label, orphan_trailing, exp_code in (
            (
                "orphan_trailing_sleep",
                [(1, "+    orphan tail"), (2, '+    """, time.sleep(2)')],
                ssg.TEST_SLEEP_ADVISORY_CODE,
            ),
            (
                "orphan_trailing_skip",
                [(1, "+    orphan tail"), (2, '+    """, pytest.skip("real")')],
                ssg.TEST_SKIP_BLOCKING_CODE,
            ),
        ):
            with self.subTest(orphan_trailing=label):
                self.assertEqual(
                    self._scan_line_codes(
                        "tests/demo_test.py", orphan_trailing, full_text=None,
                    ),
                    [(2, exp_code)],
                )

        # Trailing string literal or comment after an orphan closing `"""` stays masked.
        self.assertEqual(
            self._scan_line_codes(
                "tests/demo_test.py",
                [(1, "+    orphan tail"), (2, '+    """, "time.sleep(2)"  # pytest.skip("x")')],
                full_text=None,
            ),
            [],
        )

        # Inverted multiline span preserves live code between orphan close and unclosed doc.
        inv_entries = [
            (1, "+    orphan tail"),
            (2, '+    """'),
            (3, "+@unittest.skip('real_between')"),
            (4, "+def test_after():"),
            (5, '+    """'),
            (6, "+    @unittest.skip('inside_unclosed_doc')"),
            (7, "+    time.sleep(5)"),
        ]
        self.assertEqual(
            self._scan_line_codes("tests/demo_test.py", inv_entries, full_text=None),
            [(3, ssg.TEST_SKIP_BLOCKING_CODE)],
        )

        # Two-char raw prefixes (`rf`/`rb`/`fr`/`br`) close correctly on trailing `\\`.
        for prefix in ("rf", "RF", "rb", "Rb", "fr", "br"):
            with self.subTest(raw_prefix=prefix):
                masked_raw = ssm.mask_python_single_line(
                    f'p = {prefix}"C:\\\\"; time.sleep(1)'
                )
                self.assertIn("time.sleep(1)", masked_raw)

        # Opening docstring with trailing `# noqa` masks interior lines.
        doc_noqa_entries = [
            (1, "+def test_foo():"),
            (2, '+    """  # noqa'),
            (3, "+    @unittest.skip('inside_doc')"),
            (4, "+    time.sleep(5)"),
        ]
        self.assertEqual(
            self._scan_line_codes("tests/demo_test.py", doc_noqa_entries, full_text=None),
            [],
        )

        # Balanced multiline string with `.strip()` tail preserves following sleep.
        balanced_strip = (
            "def test_bar():\n"
            "    if True:\n"
            "        msg = (\n"
            '            """\n'
            "            hello\n"
            '            """.strip()\n'
            "        )\n"
            "        time.sleep(1)\n"
        )
        self.assertTrue(ssg.test_sleep_advisories("tests/demo_test.py", balanced_strip))
        strip_hunk = [
            (i, "+" + ln) for i, ln in enumerate(balanced_strip.splitlines()[1:], start=2)
        ]
        self.assertEqual(
            self._scan_line_codes("tests/demo_test.py", strip_hunk, full_text=None),
            [(8, ssg.TEST_SLEEP_ADVISORY_CODE)],
        )

        # Balanced docstring at row 1 or after `if True:` containing `helper(` is not
        # misclassified as an inverted orphan close.
        for label, doc_lines, skip_ln in (
            (
                "row1_balanced_docstring_with_call",
                ['"""', "helper(", '"""', '@unittest.skip("real")'],
                4,
            ),
            (
                "row2_balanced_docstring_with_call",
                ["if True:", '    """', "    helper(", '    """', '    @unittest.skip("real")'],
                5,
            ),
        ):
            with self.subTest(balanced_call_doc=label):
                ent = [(i + 1, "+" + ln) for i, ln in enumerate(doc_lines)]
                self.assertEqual(
                    self._scan_line_codes("tests/demo_test.py", ent, full_text=None),
                    [(skip_ln, ssg.TEST_SKIP_BLOCKING_CODE)],
                )

        # Unclosed triple-quoted strings after comma list items or block headers stay masked.
        for label, unclosed_lines in (
            (
                "comma_list_item_unclosed_doc",
                ['    "first",', '    """', '    @unittest.skip("inside")', "    time.sleep(5)"],
            ),
            (
                "with_block_unclosed_doc",
                ["with ctx():", '    """', '    @unittest.skip("inside")', "    time.sleep(5)"],
            ),
            (
                "for_block_unclosed_doc",
                ["for x in xs:", '    """', '    @unittest.skip("inside")', "    time.sleep(5)"],
            ),
            (
                "if_block_unclosed_doc",
                ["if cond:", '    """', '    @unittest.skip("inside")', "    time.sleep(5)"],
            ),
        ):
            with self.subTest(unclosed_block_doc=label):
                ent = [(i + 1, "+" + ln) for i, ln in enumerate(unclosed_lines)]
                self.assertEqual(
                    self._scan_line_codes("tests/demo_test.py", ent, full_text=None),
                    [],
                )

        # Orphan close followed by multiline `call("""...""")` splits at orphan close.
        orphan_then_call = [
            (1, "+    orphan tail"),
            (2, '+    """'),
            (3, '+    @unittest.skip("real")'),
            (4, "+    call("),
            (5, '+        """'),
            (6, "+        time.sleep(5)"),
            (7, '+        """'),
            (8, "+    )"),
        ]
        self.assertEqual(
            self._scan_line_codes("tests/demo_test.py", orphan_then_call, full_text=None),
            [(3, ssg.TEST_SKIP_BLOCKING_CODE)],
        )

    def test_multiline_skip_bug_comment_boundary_rules(self) -> None:
        # Closed multiline skip must not borrow sibling skip's `# b/<id>` comment,
        # while a comment still inside open parens of the multiline skip IS allowed.
        ml_sibling = (
            "@unittest.skip(\n"
            '    "flaky")\n'
            "# b/123456\n"
            '@unittest.skip("next")\n'
        )
        self.assertEqual(
            self._scan_source_codes("tests/demo_test.py", ml_sibling),
            [(1, ssg.TEST_SKIP_BLOCKING_CODE)],
        )
        ml_inside = (
            "@unittest.skip(\n"
            "    # b/123456\n"
            '    "flaky",\n'
            ")\n"
            '@unittest.skip("next")  # b/789012\n'
        )
        self.assertEqual(self._scan_source_codes("tests/demo_test.py", ml_inside), [])

    def test_cpp_rust_and_kotlin_linear_masking_edge_cases(self) -> None:
        # Direct `mask_clike_linear` coverage for C++ raw strings and Rust lifetimes.
        cpp_raw = (
            'const char* s = R"delim(GTEST_SKIP(); sleep_for(1s);)delim";\n'
            "GTEST_SKIP();\n"
        )
        masked_cpp = ssm.mask_clike_linear(cpp_raw, is_cpp=True)
        self.assertNotIn("sleep_for", masked_cpp)
        self.assertEqual(masked_cpp.splitlines()[1].strip(), "GTEST_SKIP();")
        unclosed_cpp = 'const char* s = R"delim(\nGTEST_SKIP();\n'
        self.assertNotIn("GTEST_SKIP", ssm.mask_clike_linear(unclosed_cpp, is_cpp=True))
        invalid_delim_cpp = 'const char* s = R"x";\nGTEST_SKIP();\n'
        self.assertIn("GTEST_SKIP", ssm.mask_clike_linear(invalid_delim_cpp, is_cpp=True))

        rust_lt = (
            "fn f<'a, 'static>(x: &'a str) -> char "
            '{ let c = \'a\'; let s = r#"thread::sleep(d);"#; c }\n'
            "#[ignore]\n"
        )
        masked_rs = ssm.mask_clike_linear(rust_lt, is_rust=True, nested_block=True)
        self.assertNotIn("thread::sleep", masked_rs)
        self.assertIn("#[ignore]", masked_rs)

        # Unescaped Kotlin triple-quoted raw strings and nested block comments.
        kt_raw = (
            'val a = """Thread.sleep(1)\\"""\n'
            'val b = """Thread.sleep(2)""""\n'
            "Thread.sleep(3)\n"
        )
        masked_kt = ssm.mask_clike_linear(
            kt_raw, supports_triple_dq=True, triple_dq_escape=False,
        )
        self.assertEqual(masked_kt.count("Thread.sleep"), 1)
        self.assertIn("Thread.sleep(3)", masked_kt.splitlines()[2])

        nested_blk = (
            "/* outer /* inner Thread.sleep(1) */ still_comment Thread.sleep(2) */\n"
            "Thread.sleep(3)\n"
        )
        masked_nested = ssm.mask_clike_linear(nested_blk, nested_block=True)
        self.assertEqual(masked_nested.count("Thread.sleep"), 1)
        self.assertIn("Thread.sleep(3)", masked_nested.splitlines()[1])

        # Kotlin interpolated string with backtick identifier containing `"`.
        kt_interp = 'val `a"b` = "hello ${x} @Ignore"\n@Ignore\nfun testFoo() {}\n'
        self.assertEqual(
            self._scan_source_codes("FooTest.kt", kt_interp),
            [(2, ssg.TEST_SKIP_BLOCKING_CODE)],
        )

        # C/C++ line-spliced `// ... \` comments stay masked, preserving line numbers.
        spliced_cpp = "// comment \\\nGTEST_SKIP();\nGTEST_SKIP();\n"
        masked_spliced = ssm.mask_clike_linear(spliced_cpp, is_cpp=True)
        self.assertEqual(masked_spliced.count("GTEST_SKIP"), 1)
        self.assertIn("GTEST_SKIP", masked_spliced.splitlines()[2])
        self.assertEqual(
            self._scan_source_codes("tests/view_test.mm", spliced_cpp),
            [(3, ssg.TEST_SKIP_BLOCKING_CODE)],
        )

        # C/C++ preprocessor macros unmask live skip/sleep tokens while masking comments/strings.
        cpp_macro = (
            "#define SKIP_IT() GTEST_SKIP()\n"
            "#define SLEEP_NOW() usleep(500)\n"
            '#define COMMENTED_SKIP() /* GTEST_SKIP() */ "GTEST_SKIP()"\n'
            "TEST(Suite, Case) {\n"
            "  GTEST_SKIP();\n"
            "}\n"
        )
        self.assertEqual(
            self._scan_source_codes("tests/foo_test.cc", cpp_macro),
            [
                (1, ssg.TEST_SKIP_BLOCKING_CODE),
                (2, ssg.TEST_SLEEP_ADVISORY_CODE),
                (5, ssg.TEST_SKIP_BLOCKING_CODE),
            ],
        )
        self.assertEqual(
            ssm.mask_clike_source_lines('#include "b/123"', "tests/foo_test.cc"),
            ['#include ""'],
        )
        self.assertFalse(ssg._is_comment_only_line('#include "b/123"', "", ".cc"))

        # Kotlin adjacent triple-quoted strings cap trailing quotes at 2.
        kt_adj = 'val a = """a""""""b"""\nThread.sleep(100)\n'
        self.assertIn(
            "Thread.sleep(100)",
            ssm.mask_clike_linear(
                kt_adj, supports_triple_dq=True, triple_dq_escape=False,
            ),
        )
        self.assertEqual(
            self._scan_source_codes("tests/FooTest.kt", kt_adj),
            [(2, ssg.TEST_SLEEP_ADVISORY_CODE)],
        )

    def test_jsx_regex_after_div_shift_cmp_and_python_hunk_regressions(self) -> None:
        # Regex literals after `/`, `<`, `>`, `<<`, `>>`, `>>>` are recognized in JSX
        # close scanning so embedded backticks or `</p>` do not corrupt tag positions.
        for op in ("/", "<", ">", "<<", ">>", ">>>"):
            with self.subTest(jsx_regex_op=op):
                src_bt = (
                    f"const n = a {op} /`/.source.length;\n"
                    "const el = <p>don't</p>; test.skip('missing', () => {});\n"
                )
                self.assertEqual(
                    self._scan_source_codes("ui.test.tsx", src_bt),
                    [(2, ssg.TEST_SKIP_BLOCKING_CODE)],
                )
                self.assertEqual(ssp.scan_jsx_close_positions(f"const x = a {op} /[</p>]/;"), {})

        # Bare `}` exits JSX text mode in `JsxStateTracker` for TS interface call sigs.
        iface_tsx = (
            "interface Fn { <T>(x: T): void; }\n"
            "// test.skip('commented_out', () => {});\n"
            "// await new Promise(r => setTimeout(r, 100));\n"
            "const el = <T>hello</T>;\n"
        )
        self.assertEqual(self._scan_source_codes("ui.test.tsx", iface_tsx), [])

        # Diff-only unclosed Python docstrings whose first line starts with punctuation.
        for label, first_line in (
            ("bullet_star", '+    """* Bullet item'),
            ("blockquote_gt", '+    """> Quoted text'),
            ("ellipsis_dots", '+    """... continued'),
        ):
            with self.subTest(punct_doc=label):
                entries = [
                    (1, "+def test_foo(self):"),
                    (2, first_line),
                    (3, "+    @unittest.skip('doc example')"),
                    (4, "+    time.sleep(2)"),
                ]
                self.assertEqual(
                    self._scan_line_codes("tests/demo_test.py", entries, full_text=None),
                    [],
                )

        # Diff-only hunk starting on an orphan closing `"""` before live code and a
        # second docstring must preserve the live skip/sleep and mask the second doc.
        for label, entries in (
            (
                "row1_col0_orphan_closed_second_doc",
                [
                    (1, '+"""'),
                    (2, '+@unittest.skip("real_skip")'),
                    (3, "+def test_next():"),
                    (4, '+    """'),
                    (5, "+    @unittest.skip('inside_doc')"),
                    (6, "+    time.sleep(5)"),
                    (7, '+    """'),
                ],
            ),
            (
                "row1_indented_orphan_unclosed_second_doc",
                [
                    (1, '+    """'),
                    (2, '+    @unittest.skip("real_skip")'),
                    (3, "+    def test_next(self):"),
                    (4, '+        """'),
                    (5, "+        @unittest.skip('inside_unclosed')"),
                    (6, "+        time.sleep(5)"),
                ],
            ),
        ):
            with self.subTest(row1_orphan=label):
                self.assertEqual(
                    self._scan_line_codes("tests/demo_test.py", entries, full_text=None),
                    [(2, ssg.TEST_SKIP_BLOCKING_CODE)],
                )

    def test_multiline_template_postfix_non_null_and_jsx_self_close_comment(self) -> None:
        # Multiline template literal closes on line 2, so `!` on line 2 is a TS
        # postfix non-null assertion (division follows, not a regex literal).
        tpl_src = 'const x = `a\nb`! / 2 + test.skip("real", () => {}) / 3;\n'
        self.assertEqual(
            self._scan_source_codes("ui.test.ts", tpl_src),
            [(2, ssg.TEST_SKIP_BLOCKING_CODE)],
        )
        # Comments between `/` and `>` in a self-closing JSX tag must not clear
        # `last == "/"` in `_JsxCloseScanner` or desync it from `JsxStateTracker`.
        for label, jsx_src in (
            (
                "block_comment_before_gt",
                'const a = <div / /* c */ >;\nconst s = "</T>";\n'
                "const el = <T>ok</T>;\ntest.skip('real', () => {});\n",
            ),
            (
                "line_comment_before_gt",
                'const a = <div / // c\n>;\nconst s = "</T>";\n'
                "const el = <T>ok</T>;\ntest.skip('real', () => {});\n",
            ),
        ):
            with self.subTest(jsx_comment=label):
                self.assertEqual(
                    ssp.scan_jsx_close_positions(jsx_src),
                    {"T": jsx_src.index("</T>", jsx_src.index("const el"))},
                )
                expected_line = jsx_src.splitlines().index("test.skip('real', () => {});") + 1
                self.assertEqual(
                    self._scan_source_codes("ui.test.tsx", jsx_src),
                    [(expected_line, ssg.TEST_SKIP_BLOCKING_CODE)],
                )

    def test_multiline_skip_reason_bug_past_radius_stays_linked(self) -> None:
        """Verifies a bug link inside an open multi-line skip reason links past radius."""
        cases = (
            (
                "tests/foo_test.py",
                "class FooTest(unittest.TestCase):\n"
                "  @unittest.skip(\n"
                '      "Disabled while the snapshot loader is rewritten; "\n'
                '      "re-enable after the migration lands, tracked in "\n'
                '      "b/123456")\n'
                "  def test_snapshot(self):\n"
                "    pass\n",
            ),
            (
                "javatests/FooTest.java",
                "public class FooTest {\n"
                "  @Ignore(\n"
                '      "Disabled while the snapshot loader is rewritten; "\n'
                '          + "re-enable after migration, tracked in "\n'
                '          + "b/123456")\n'
                "  @Test\n"
                "  public void testSnapshot() {}\n"
                "}\n",
            ),
        )
        for path, src in cases:
            for include_full_text in (True, False):
                with self.subTest(path=path, include_full_text=include_full_text):
                    self.assertEqual(
                        self._scan_source_codes(
                            path, src, include_full_text=include_full_text,
                        ),
                        [],
                    )


if __name__ == "__main__":
    unittest.main()
