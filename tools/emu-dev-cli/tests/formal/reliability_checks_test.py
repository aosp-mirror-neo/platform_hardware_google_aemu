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
"""1:1 unit tests for `reliability_checks_catalog` and `reliability_checks`."""

from __future__ import annotations

from pathlib import Path
import re
import time
import unittest

from commands.harness.review_swarm import REVIEW_SWARM_SPECIALISTS
from core.architecture_validators import validate_pure_zero_io_module
from lib.formal import reliability_checks as rc

REPO_ROOT: Path = Path(__file__).absolute().parents[2]


class ReliabilityChecksTest(unittest.TestCase):
    """Tests `DIFF_TRIGGERED_RELIABILITY_CHECKS` invariants and matcher API."""

    def test_catalog_invariants_and_zero_io_purity(self) -> None:
        for rel in (
            "src/lib/formal/reliability_checks_types.py",
            "src/lib/formal/reliability_checks_catalog.py",
            "src/lib/formal/reliability_checks.py",
        ):
            with self.subTest(rel=rel):
                src = (REPO_ROOT / rel).read_text(encoding="utf-8")
                self.assertEqual(validate_pure_zero_io_module(src, rel), [])

        self.assertEqual(
            rc.VALID_TARGET_SPECIALISTS,
            frozenset(s["name"] for s in REVIEW_SWARM_SPECIALISTS),
        )
        catalog = rc.DIFF_TRIGGERED_RELIABILITY_CHECKS
        self.assertGreater(len(catalog), 10)
        self.assertLessEqual(len(catalog), rc.MAX_RELIABILITY_CHECK_CATALOG)
        ids = [s.check_id for s in catalog]
        self.assertEqual(len(ids), len(set(ids)), "Duplicate check_id found")
        for spec in catalog:
            with self.subTest(check_id=spec.check_id):
                self.assertIn(spec.target_specialist, rc.VALID_TARGET_SPECIALISTS)
                self.assertTrue(
                    spec.incident_ref.strip() or spec.topic_tag.strip()
                )
                self.assertFalse(spec.topic_tag.startswith(("go/", "b/")))
                self.assertTrue(spec.question.strip())
                self.assertTrue(spec.category.strip())
                for pat in spec.patterns:
                    self.assertIsNotNone(re.compile(pat))
                for group in spec.conjunctions:
                    for pat in group:
                        self.assertIsNotNone(re.compile(pat))

    def test_spec_validation_rejects_bad_fields(self) -> None:
        with self.assertRaises(ValueError):
            rc.ReliabilityCheckSpec(
                check_id="  ",
                target_specialist="control-flow-auditor",
                topic_tag="t",
                patterns=(r"x",),
                question="q",
            )
        with self.assertRaisesRegex(ValueError, r"expected one of:"):
            rc.ReliabilityCheckSpec(
                check_id="ok",
                target_specialist="nonexistent-role",
                topic_tag="t",
                patterns=(r"x",),
                question="q",
            )
        with self.assertRaises(ValueError):
            rc.ReliabilityCheckSpec(
                check_id="ok",
                target_specialist="control-flow-auditor",
                topic_tag="t",
                patterns=(),
                question="q",
            )
        with self.assertRaisesRegex(ValueError, r"non-empty"):
            rc.ReliabilityCheckSpec(
                check_id="ok",
                target_specialist="control-flow-auditor",
                topic_tag="t",
                patterns=(),
                conjunctions=((),),
                question="q",
            )
        with self.assertRaises(TypeError):
            rc.ReliabilityCheckSpec(
                check_id="ok",
                target_specialist="control-flow-auditor",
                topic_tag="t",
                patterns="abc",  # type: ignore[arg-type]
                question="q",
            )
        with self.assertRaises(TypeError):
            rc.ReliabilityCheckSpec(
                check_id="ok",
                target_specialist="control-flow-auditor",
                topic_tag="t",
                patterns=(r"x",),
                file_extensions=".py",  # type: ignore[arg-type]
                question="q",
            )
        with self.assertRaises(ValueError):
            rc.ReliabilityCheckSpec(
                check_id="ok",
                target_specialist="control-flow-auditor",
                topic_tag="t",
                patterns=(r"x",),
                question="   ",
            )
        with self.assertRaises(ValueError):
            rc.ReliabilityCheckSpec(
                check_id="ok",
                target_specialist="control-flow-auditor",
                topic_tag="t",
                patterns=(r"x",),
                question="q",
                category="   ",
            )
        for bad_tag in ("go/fake-unverified", " go/padded", "GO/UPPER", " b/123"):
            with self.subTest(bad_tag=bad_tag):
                with self.assertRaises(ValueError):
                    rc.ReliabilityCheckSpec(
                        check_id="ok",
                        target_specialist="control-flow-auditor",
                        topic_tag=bad_tag,
                        patterns=(r"x",),
                        question="q",
                    )
        with self.assertRaisesRegex(ValueError, r"diff.*commit_msg|commit_msg.*diff"):
            rc.ReliabilityCheckSpec(
                check_id="ok",
                target_specialist="control-flow-auditor",
                topic_tag="t",
                patterns=(r"x",),
                question="q",
                match_target="invalid",
            )

    def test_matches_unified_diff_and_ignores_comments_and_other_exts(self) -> None:
        diff = (
            "diff --git a/foo.cc b/foo.cc\n"
            "--- a/foo.cc\n"
            "+++ b/foo.cc\n"
            "@@ -1,2 +1,4 @@\n"
            " // absl::MutexLock unchanged_context(&mu);\n"
            "+// absl::MutexLock commented_out(&mu);\n"
            "+absl::MutexLock lock(mu_);\n"
            "+std::ifstream f(path);\n"
            "diff --git a/deleted.py b/deleted.py\n"
            "--- a/deleted.py\n"
            "+++ /dev/null\n"
            "@@ -1,1 +0,0 @@\n"
            "-subprocess.run(['ls'])\n"
            "diff --git a/notes.md b/notes.md\n"
            "--- a/notes.md\n"
            "+++ b/notes.md\n"
            "@@ -1,1 +1,1 @@\n"
            "+absl::MutexLock in markdown should not match C++ checks\n"
        )
        grouped = rc.match_reliability_checks_by_specialist(diff)
        conc_ids = [s.check_id for s in grouped["concurrency-and-safety-auditor"]]
        self.assertEqual(conc_ids, ["cpp-mutex-lock-order"])
        uni_ids = [s.check_id for s in grouped["unicode-and-platform-auditor"]]
        self.assertEqual(uni_ids, ["cpp-utf8-fstream-windows"])
        self.assertNotIn("control-flow-auditor", grouped)

        filtered = rc.match_reliability_checks(
            diff, specialist="unicode-and-platform-auditor")
        self.assertEqual([s.check_id for s in filtered],
                         ["cpp-utf8-fstream-windows"])
        ordered = rc.match_reliability_checks(diff)
        self.assertEqual(
            [s.check_id for s in ordered],
            ["cpp-mutex-lock-order", "cpp-utf8-fstream-windows"],
        )

    def test_diff_parser_handles_octal_escapes_no_prefix_and_in_hunk_lines(self) -> None:
        # C-quoted UTF-8 octal escape (`git diff` with core.quotePath=true): "测试.cc"
        octal_diff = (
            'diff --git "a/\\346\\265\\213\\350\\257\\225.cc" '
            '"b/\\346\\265\\213\\350\\257\\225.cc"\n'
            '--- "a/\\346\\265\\213\\350\\257\\225.cc"\n'
            '+++ "b/\\346\\265\\213\\350\\257\\225.cc"\n'
            "@@ -1,1 +1,1 @@\n"
            "+absl::MutexLock lock(mu_);\n"
        )
        self.assertEqual(
            [s.check_id for s in rc.match_reliability_checks(octal_diff)],
            ["cpp-mutex-lock-order"],
        )

        # `--no-prefix` diff with top-level directory named `b/`
        no_prefix_diff = (
            "diff --git b/sub.cc b/sub.cc\n"
            "--- b/sub.cc\n"
            "+++ b/sub.cc\n"
            "@@ -1,0 +1,1 @@\n"
            "+absl::MutexLock lock(mu_);\n"
        )
        self.assertEqual(
            [s.check_id for s in rc.match_reliability_checks(no_prefix_diff)],
            ["cpp-mutex-lock-order"],
        )

        # In-hunk added line starting with `+++ ` (`++count`) must NOT clear file!
        in_hunk_diff = (
            "diff --git a/mod.cc b/mod.cc\n"
            "--- a/mod.cc\n"
            "+++ b/mod.cc\n"
            "@@ -1,1 +1,4 @@\n"
            "+// header\n"
            "+++ /dev/null\n"
            "+++count;\n"
            "+std::ifstream f(path);\n"
        )
        self.assertIn(
            "cpp-utf8-fstream-windows",
            {s.check_id for s in rc.match_reliability_checks(in_hunk_diff)},
        )

    def test_pointer_deref_and_unpacking_not_skipped_as_comments(self) -> None:
        cpp_hits = rc.match_reliability_checks(
            {"file.cc": ["*fp = fopen(path, \"r\");"]}
        )
        self.assertIn("cpp-utf8-fstream-windows", {s.check_id for s in cpp_hits})
        py_hits = rc.match_reliability_checks(
            {"tool.py": ["*out, = subprocess.run(cmd, text=True)"]}
        )
        self.assertIn("py-subprocess-encoding", {s.check_id for s in py_hits})

    def test_matches_mapping_sequence_bazel_and_loose_diff_inputs(self) -> None:
        by_map = rc.match_reliability_checks({
            "emulator/pkg/BUILD.bazel": ["cc_binary(name = 'tool')"],
            "app/view.tsx": ["return <div dangerouslySetInnerHTML={{__html: s}} />"],
            "tools/测试_🚀_é.py": ["    subprocess.run(cmd, text=True)"],
        })
        ids = {s.check_id for s in by_map}
        self.assertIn("bazel-cc-binary-manifest", ids)
        self.assertIn("ts-innerhtml-or-exec", ids)
        self.assertIn("py-subprocess-encoding", ids)
        self.assertIn("py-shell-injection-argv", ids)

        loose_hits = rc.match_reliability_checks("+cc_binary(name = 'a')\n")
        self.assertEqual(
            [s.check_id for s in loose_hits], ["bazel-cc-binary-manifest"])

        seq_hits = rc.match_reliability_checks(
            ["if isinstance(x, int):", "LOGGER.info('Bearer token')"])
        self.assertIn("py-bool-as-int-validation", {s.check_id for s in seq_hits})
        self.assertIn("err-secret-token-log", {s.check_id for s in seq_hits})

        # Bare string/bytes/bytearray/memoryview/Mapping value rejected.
        for bad_val in ("subprocess.run(cmd)", b"abc", bytearray(b"abc"),
                        memoryview(b"abc"), {"nested": 1}):
            with self.subTest(bad_val=type(bad_val).__name__):
                with self.assertRaises(TypeError):
                    rc.match_reliability_checks(
                        {"a.py": bad_val}  # type: ignore[dict-item]
                    )
        for bad_top in (b"+cc_binary()", bytearray(b"x"), memoryview(b"x")):
            with self.subTest(bad_top=type(bad_top).__name__):
                with self.assertRaises(TypeError):
                    rc.match_reliability_checks(bad_top)  # type: ignore[arg-type]

        # Windows backslash BUILD path matches `bazel-cc-binary-manifest`.
        win_hits = rc.match_reliability_checks(
            {r"tools\emu-dev-cli\BUILD": ["cc_binary(name = 'tool')"]})
        self.assertEqual(
            [s.check_id for s in win_hits], ["bazel-cc-binary-manifest"])

    def test_truncated_hunk_recovery_and_format_patch_deletion_diff(
        self,
    ) -> None:
        # Truncated hunk followed by next `@@` hunk re-processes `@@`.
        trunc_hunk = (
            "diff --git a/a.cc b/a.cc\n"
            "--- a/a.cc\n"
            "+++ b/a.cc\n"
            "@@ -1,1 +1,4 @@\n"
            "+int ok = 1;\n"
            "@@ -10,0 +10,1 @@\n"
            "+absl::MutexLock lock(mu_);\n"
        )
        self.assertIn(
            "cpp-mutex-lock-order",
            {s.check_id for s in rc.match_reliability_checks(trunc_hunk)},
        )

        # Truncated hunk followed directly by `diff --git` resets file/prefix.
        trunc_git = (
            "diff --git a.py a.py\n"
            "--- a.py\n"
            "+++ a.py\n"
            "@@ -1,0 +1,5 @@\n"
            "+x = 1\n"
            "diff --git a/mod.cc b/mod.cc\n"
            "--- a/mod.cc\n"
            "+++ b/mod.cc\n"
            "@@ -1,0 +1,1 @@\n"
            "+std::ifstream f(p);\n"
        )
        self.assertEqual(
            [s.check_id for s in rc.match_reliability_checks(trunc_git)],
            ["cpp-utf8-fstream-windows"],
        )

        # Truncated add-only hunk followed by bare `--- ` recovers next file.
        trunc_minus = (
            "--- a/notes.md\n"
            "+++ b/notes.md\n"
            "@@ -1,0 +1,3 @@\n"
            "+doc\n"
            "--- a/lock.cc\n"
            "+++ b/lock.cc\n"
            "@@ -1,0 +1,1 @@\n"
            "+absl::MutexLock lock(mu_);\n"
        )
        self.assertEqual(
            [s.check_id for s in rc.match_reliability_checks(trunc_minus)],
            ["cpp-mutex-lock-order"],
        )

        # Deletion-only Gerrit format-patch diff with `+` preamble MUST NOT
        # trigger loose fallback scanning.
        del_patch = (
            "From deadbeef Mon Sep 17 00:00:00 2001\n"
            "Subject: [PATCH] remove old file\n"
            "+cc_binary(name = 'in_commit_message')\n"
            "+absl::MutexLock lock(mu_);\n"
            "---\n"
            "diff --git a/old.py b/old.py\n"
            "deleted file mode 100644\n"
            "--- a/old.py\n"
            "+++ /dev/null\n"
            "@@ -1,1 +0,0 @@\n"
            "-subprocess.run(['ls'])\n"
        )
        self.assertEqual(rc.match_reliability_checks(del_patch), ())

    def test_same_line_block_comment_trailing_code_is_scanned(self) -> None:
        hits = rc.match_reliability_checks({
            "a.cc": [
                "/* NOLINT */ delete this;",
                "/* a */ /* b */ absl::MutexLock lock(mu_);",
            ],
            "b.cc": [
                "*/ std::ifstream f(path);",
            ],
            "c.cc": [
                "/* pure block comment absl::MutexLock */",
                "/* pure unclosed absl::MutexLock",
                "*/",
                "/* absl::MutexLock */ int ok = 1;",
            ],
        })
        ids = {s.check_id for s in hits}
        self.assertIn("cpp-reactor-self-delete", ids)
        self.assertIn("cpp-mutex-lock-order", ids)
        self.assertIn("cpp-utf8-fstream-windows", ids)
        # Comment-only `c.cc` triggers zero checks on its own.
        only_c = rc.match_reliability_checks({
            "c.cc": [
                "/* pure block comment absl::MutexLock */",
                "/* pure unclosed absl::MutexLock",
                "*/",
                "/* absl::MutexLock */ // trailing delete this;",
                "/* absl::MutexLock */ int ok = 1;",
            ],
        })
        self.assertEqual(only_c, ())

    def test_commit_message_only_checks_match_commit_message(self) -> None:
        msg = "fix: demo\n\nBug: 123\nTAG=agy\nFlag: EXEMPT\n"
        hits = rc.match_reliability_checks("", commit_message=msg)
        self.assertIn("commit-forbidden-trailer-hint", {s.check_id for s in hits})
        for variant in (
            "CONVERSATION=abc-123\n",
            "Conversation=abc-123\n",
            "Tag=agy\n",
            "flag: EXEMPT\n",
        ):
            with self.subTest(variant=variant.strip()):
                v_hits = rc.match_reliability_checks(
                    "", commit_message=f"fix: x\n\n{variant}")
                self.assertIn(
                    "commit-forbidden-trailer-hint",
                    {s.check_id for s in v_hits},
                )
        # Ordinary diff line containing `TAG=` must NOT trigger commit-msg check.
        diff_only = rc.match_reliability_checks({"notes.py": ["TAG=1"]})
        self.assertNotIn(
            "commit-forbidden-trailer-hint", {s.check_id for s in diff_only}
        )
        trailer_spec = next(
            s for s in rc.DIFF_TRIGGERED_RELIABILITY_CHECKS
            if s.check_id == "commit-forbidden-trailer-hint"
        )
        self.assertIn("only when forbidden by the active dialect",
                      trailer_spec.question)

    def test_nesting_thresholds_separate_python_and_cpp(self) -> None:
        cpp_10 = rc.match_reliability_checks({"a.cc": ["          if (ok) {"]})
        self.assertIn("cpp-deep-nesting-branching", {s.check_id for s in cpp_10})
        py_12 = rc.match_reliability_checks({"a.py": ["            if ok:"]})
        self.assertNotIn("py-deep-nesting-branching", {s.check_id for s in py_12})
        py_16 = rc.match_reliability_checks({"a.py": ["                if ok:"]})
        self.assertIn("py-deep-nesting-branching", {s.check_id for s in py_16})

    def test_per_specialist_default_cap_fits_all_concurrency_checks(self) -> None:
        # Triggers all 9 concurrency-and-safety checks without dropping the 9th.
        mapping = {
            "a.cc": [
                "absl::MutexLock l(m);",
                "bql_lock();",
                "delete this;",
                "std::thread t;",
                "absl::CondVar cv;",
                "std::atomic<int> n;",
                "shared_from_this();",
                "memcpy(dst, src, sz);",
            ],
            "b.py": [
                "lock = asyncio.Lock()",
            ],
        }
        self.assertEqual(rc.DEFAULT_MAX_PER_SPECIALIST, 9)
        all_conc = rc.match_reliability_checks_by_specialist(
            mapping)["concurrency-and-safety-auditor"]
        self.assertEqual(len(all_conc), 9)
        self.assertIn(
            "cpp-buffer-narrowing-overflow", {s.check_id for s in all_conc}
        )
        capped = rc.match_reliability_checks(
            mapping,
            specialist="concurrency-and-safety-auditor",
            max_per_specialist=3,
        )
        self.assertEqual(len(capped), 3)
        self.assertEqual(
            rc.match_reliability_checks(mapping, max_per_specialist=0), ())
        self.assertEqual(rc.match_reliability_checks(""), ())
        self.assertEqual(rc.match_reliability_checks({}), ())

        for bad_cap in (-1, True, False, "8"):
            with self.subTest(bad_cap=bad_cap):
                with self.assertRaises(ValueError):
                    rc.match_reliability_checks(
                        mapping, max_per_specialist=bad_cap)  # type: ignore[arg-type]
        with self.assertRaisesRegex(
                ValueError, r"concurrency-and-safety-auditor"):
            rc.match_reliability_checks(mapping, specialist="not-a-role")

    def test_regex_patterns_run_in_linear_time_on_adversarial_lines(self) -> None:
        adversarial = {
            "big.py": [
                "isinstance(" * 4000,
                "except" + " " * 4000 + "x",
                "LOG " * 4000,
            ],
            "big.cc": [
                "switch(" * 4000,
                "LOG(INFO) " * 4000,
            ],
        }
        t0 = time.monotonic()
        rc.match_reliability_checks(adversarial)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 0.5, f"Potential ReDoS backtracking: {elapsed:.3f}s")

    def test_qemu_virtio_and_snapshot_parity_checks_trigger_on_cpp_diffs(
        self,
    ) -> None:
        kbd_diff = (
            "diff --git a/emulator/plugin/virtio-input-android/kbd.c "
            "b/emulator/plugin/virtio-input-android/kbd.c\n"
            "--- a/emulator/plugin/virtio-input-android/kbd.c\n"
            "+++ b/emulator/plugin/virtio-input-android/kbd.c\n"
            "@@ -1,0 +1,4 @@\n"
            "+.parent = TYPE_VIRTIO_INPUT,\n"
            "+virtio_input_add_config(vinput, &led_cfg);\n"
            "+virtio_input_send(vinput, &ev);\n"
            "+virtio_instance_init_common(obj, &dev->vdev, sizeof(dev->vdev), "
            "TYPE_VIRTIO_INPUT_ANDROID_KEYBOARD);\n"
        )
        grouped = rc.match_reliability_checks_by_specialist(kbd_diff)
        dup_ids = {s.check_id for s in grouped["duplication-and-reuse-auditor"]}
        self.assertIn("qemu-virtio-qom-base-reuse", dup_ids)
        cf_ids = {s.check_id for s in grouped["control-flow-auditor"]}
        self.assertTrue({
            "qemu-virtio-capability-parity",
            "qemu-host-inject-lifecycle",
            "qemu-vmstate-snapshot-compat",
        }.issubset(cf_ids))

        # Non-virtio-input QOM registration macros trigger base-reuse check.
        for path, line in (
            ("virtio_wifi.c", "type_register_static(&virtio_wifi_info);"),
            ("virtio_wifi.c", "virtio_pci_types_register(&virtio_wifi_pci_info);"),
            ("virtio_gpu.c", "type_register_static_array(info, ARRAY_SIZE(info));"),
        ):
            with self.subTest(path=path, line=line):
                self.assertEqual(
                    [s.check_id for s in rc.match_reliability_checks({path: [line]})],
                    ["qemu-virtio-qom-base-reuse"],
                )

        # Split-line launcher PCI-slot edits trigger snapshot check on their own.
        split_launcher_diff = (
            "diff --git a/emulator/launcher/launch_qemu/display_device.cc "
            "b/emulator/launcher/launch_qemu/display_device.cc\n"
            "--- a/emulator/launcher/launch_qemu/display_device.cc\n"
            "+++ b/emulator/launcher/launch_qemu/display_device.cc\n"
            "@@ -1,0 +1,2 @@\n"
            '+args.push_back("-device");\n'
            '+args.push_back("virtio-input-android-keyboard-pci,addr=10.0");\n'
        )
        self.assertEqual(
            [s.check_id for s in rc.match_reliability_checks(split_launcher_diff)],
            ["qemu-vmstate-snapshot-compat"],
        )
        for line in (
            'result.push_back(absl::StrCat("intel-hda,addr=", addr()));',
            'return absl::StrCat("goldfish_address_space,id=", id, ",addr=", a);',
            'cmd += "-device virtio-input-android-keyboard-pci,addr=10.0";',
        ):
            with self.subTest(line=line):
                self.assertEqual(
                    [s.check_id for s in rc.match_reliability_checks({"d.cc": [line]})],
                    ["qemu-vmstate-snapshot-compat"],
                )

        # Comment-only `.c`, markdown, and non-PCI socket `addr=` must not trigger.
        self.assertEqual(
            rc.match_reliability_checks({
                "comment_only.c": [
                    "// TYPE_VIRTIO_INPUT EV_LED virtio_input_send(vinput, &ev);",
                    "/* type_register_static(&info); virtio_input_add_config(v, &c); */",
                ],
                "socket_test.cc": ['arg = "tcp,addr=127.0.0.1";'],
                "README.md": ["TYPE_VIRTIO_INPUT EV_LED virtio_input_send(x)"],
            }),
            (),
        )

    def test_format_reliability_checks_section_renders_category_and_ref(self) -> None:
        self.assertEqual(rc.format_reliability_checks_section(()), "")
        checks = rc.match_reliability_checks(
            {"x.cc": ["absl::MutexLock lock(mu_);"]},
            specialist="concurrency-and-safety-auditor",
        )
        rendered = rc.format_reliability_checks_section(checks)
        self.assertIn("## Diff-Triggered Reliability Checks", rendered)
        self.assertIn("cpp-mutex-lock-order", rendered)
        self.assertIn("concurrency", rendered)
        self.assertIn("topic `aemu/lock-ordering`", rendered)
        self.assertNotIn("go/aemu-lock-ordering", rendered)


if __name__ == "__main__":
    unittest.main()
