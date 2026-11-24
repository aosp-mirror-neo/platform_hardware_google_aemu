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
"""Comprehensive 1:1 unit tests for `lib.wiki_doc_lint` and `lib.wiki_doc_discovery`."""

from __future__ import annotations

import ast
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from commands import docs as docs_cmd
from commands.harness.code_guardrails import evaluate_goldfish_doc_drift
from lib import wiki_doc_discovery as wdd
from lib import wiki_doc_lint as wdl

_SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "lib"


class LayeringAndExportsTest(unittest.TestCase):
    """Verifies downward layering boundaries, public exports, and delegation."""

    def test_no_upward_commands_or_legacy_lib_imports(self) -> None:
        allowed_lib_targets = {
            "wiki_doc_discovery.py": {"lib.source_config"},
            "wiki_doc_lint.py": {"lib.wiki_doc_discovery"},
        }
        for fname, expected_lib in allowed_lib_targets.items():
            path = _SRC_ROOT / fname
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=fname)
            found_lib: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".", 1)[0]
                        self.assertIn(
                            top,
                            sys.stdlib_module_names | {"lib"},
                            msg=f"{fname}: {alias.name}",
                        )
                        if top == "lib":
                            found_lib.add(alias.name)
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    top = mod.split(".", 1)[0]
                    self.assertIn(
                        top,
                        sys.stdlib_module_names | {"lib"},
                        msg=f"{fname}: {mod}",
                    )
                    if top == "lib":
                        found_lib.add(mod)
            self.assertEqual(found_lib, expected_lib, msg=fname)

    def test_public_all_exports_and_regex_aliases(self) -> None:
        for mod in (wdd, wdl):
            self.assertTrue(mod.__all__)
            for name in mod.__all__:
                self.assertFalse(
                    name.startswith("_"),
                    msg=f"private name in __all__: {name}",
                )
                self.assertTrue(hasattr(mod, name), msg=f"missing {name}")
        self.assertIs(wdl._TITLE_RE, wdl.TITLE_RE)
        self.assertIs(wdl._ROLE_RE, wdl.ROLE_RE)
        self.assertIs(wdl._LOCATION_RE, wdl.LOCATION_RE)
        self.assertIs(wdl._SCOPE_RE, wdl.SCOPE_RE)
        self.assertIs(wdl._BAZEL_LABEL_RE, wdl.BAZEL_LABEL_RE)
        self.assertIs(wdl._MARKDOWN_LINK_RE, wdl.MARKDOWN_LINK_RE)

    def test_commands_docs_default_delegation_uses_local_source_dirs(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = (Path(tmp) / "ws_测试_🚀_é").resolve()
            root.mkdir()
            (root / "ARCHITECTURE.md").write_text(
                "# Demo\n\n**Location:** `./`\n",
                encoding="utf-8",
            )
            with patch(
                    "commands.docs.get_all_source_directories",
                    return_value=[str(root)],
            ) as mock_dirs:
                found = docs_cmd.discover_wiki_documents()
                report = docs_cmd.lint_wiki_documents()
            self.assertEqual(mock_dirs.call_count, 2)
            self.assertEqual([d["relative_path"] for d in found],
                             ["ARCHITECTURE.md"])
            self.assertEqual(report["files_checked"], 1)
            self.assertEqual(report["issues"], [])
            # Sequence of PathLike is accepted cleanly.
            self.assertEqual(
                len(docs_cmd.discover_wiki_documents((root,))),
                1,
            )


class WikiDocDiscoveryHelpersTest(unittest.TestCase):
    """Covers normalization, repo detection, metadata, and link parsing."""

    def test_read_text_or_empty_handles_utf8_missing_and_invalid_bytes(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "测试_🚀_é"
            root.mkdir()
            present = root / "sample.md"
            present.write_text("# 标题 🚀 café\n", encoding="utf-8")
            self.assertEqual(wdd.read_text_or_empty(present), "# 标题 🚀 café\n")
            self.assertEqual(wdd.read_text_or_empty(root / "missing.md"), "")
            bad_utf8 = root / "bad.md"
            bad_utf8.write_bytes(b"# Title \xff\xfe\n")
            self.assertEqual(wdd.read_text_or_empty(bad_utf8), "")

    def test_normalize_source_dirs_default_and_validation(self) -> None:
        with patch(
                "lib.wiki_doc_discovery.get_all_source_directories",
                return_value=["/ws/a", "/ws/b"],
        ):
            self.assertEqual(wdd.normalize_source_dirs(None),
                             ["/ws/a", "/ws/b"])

        self.assertEqual(
            wdd.normalize_source_dirs(["/a", Path("/b/测试_🚀_é")]),
            ["/a", "/b/测试_🚀_é"],
        )

        for bad in ("/single/str", b"/bytes", Path("/single/path")):
            with self.assertRaises(TypeError) as ctx:
                wdd.normalize_source_dirs(bad)  # type: ignore[arg-type]
            self.assertIn("source_dirs", str(ctx.exception))
            self.assertIn("Wrap a single path in a list", str(ctx.exception))

        for bad_elem in ([b"/bytes"], [123], [None]):
            with self.assertRaises(TypeError) as ctx:
                wdd.normalize_source_dirs(bad_elem)  # type: ignore[arg-type]
            self.assertIn("source_dirs[0]", str(ctx.exception))

    def test_normalize_scope_header_and_parent_traversal_checks(self) -> None:
        self.assertEqual(wdd.normalize_scope_header("**"), "")
        self.assertEqual(wdd.normalize_scope_header("*"), "")
        self.assertEqual(wdd.normalize_scope_header("/*"), "")
        self.assertEqual(
            wdd.normalize_scope_header("hardware/generic/goldfish/**"),
            "hardware/generic/goldfish",
        )
        self.assertEqual(
            wdd.normalize_scope_header("emulator/hal/*"),
            "emulator/hal",
        )
        self.assertFalse(wdd.label_has_parent_traversal("plain:label"))
        self.assertFalse(wdd.label_has_parent_traversal("//emulator/hal:lib"))
        self.assertTrue(wdd.label_has_parent_traversal("//../../etc:hosts"))
        self.assertTrue(
            wdd.label_has_parent_traversal("@goldfish//a/../b:target"))

    def test_get_repo_root_for_file_and_is_goldfish_repo(self) -> None:
        ws = Path("/ws/测试_🚀_é")
        gf_root = ws / "hardware" / "generic" / "goldfish"
        self.assertEqual(wdd.get_repo_root_for_file(gf_root, ws), gf_root)
        self.assertEqual(
            wdd.get_repo_root_for_file(gf_root / "emulator" / "AGENTS.md", ws),
            gf_root,
        )
        aemu_root = ws / "hardware" / "google" / "aemu"
        self.assertEqual(
            wdd.get_repo_root_for_file(aemu_root / "DESIGN.md", ws),
            aemu_root,
        )
        other = ws / "unrelated" / "AGENTS.md"
        self.assertEqual(wdd.get_repo_root_for_file(other, ws), ws)

        self.assertTrue(
            wdd.is_goldfish_repo(gf_root, gf_root / "ARCHITECTURE.md"))
        self.assertTrue(
            wdd.is_goldfish_repo(Path("/standalone/goldfish"),
                                 Path("/standalone/goldfish/AGENTS.md")))
        self.assertTrue(
            wdd.is_goldfish_repo(Path("/alt"), Path("/alt/goldfish/AGENTS.md")))
        self.assertFalse(
            wdd.is_goldfish_repo(aemu_root, aemu_root / "AGENTS.md"))

    def test_find_build_file_preference_and_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "pkg_测试_🚀_é"
            pkg.mkdir()
            self.assertIsNone(wdd.find_build_file(pkg))

            build_only = pkg / "BUILD"
            build_only.write_text("# legacy\n", encoding="utf-8")
            self.assertEqual(wdd.find_build_file(pkg), build_only)

            build_bazel = pkg / "BUILD.bazel"
            build_bazel.write_text("# bazel\n", encoding="utf-8")
            self.assertEqual(wdd.find_build_file(pkg), build_bazel)

    def test_strip_and_iter_relative_markdown_links(self) -> None:
        md = ("```cpp\n"
              "[fenced](ignored_fenced.md)\n"
              "```\n"
              "Lambda `[this](State* s)` inside inline code.\n"
              "Whitespace link [blank](   ).\n"
              "External links: [h](http://ex) [hs](https://ex) [m](mailto:a@b) "
              "[f](file:///x) [c](conversation://1) [frag](#section) "
              "[bug](b/123) [go](go/foo) [g3](g3doc/x.md) [cr](crbug/1) "
              "[cs](cs/bar) [cs2](//cs/baz).\n"
              "Templates: [lt](<missing>.md) [gt](dir>file.md).\n"
              "Valid: [a](real_a.md) [b](sub/测试_🚀_é.md#anchor).\n")
        stripped = wdd.strip_markdown_code_spans(md)
        self.assertNotIn("ignored_fenced.md", stripped)
        self.assertNotIn("State* s", stripped)
        self.assertEqual(
            wdd.iter_relative_markdown_links(md),
            [
                ("real_a.md", "real_a.md"),
                ("sub/测试_🚀_é.md#anchor", "sub/测试_🚀_é.md"),
            ],
        )

    def test_extract_doc_metadata_all_categories(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "测试_🚀_é"
            cases = (
                ("docs/playbooks/run.md", "playbook",
                 "# Run Playbook\n**Role:** Guide\n**Location:** `docs/`\n"),
                ("docs/playbooks/sub/deep.md", "playbook", "# Deep\n"),
                ("a/ARCHITECTURE.md", "architecture",
                 "# Arch Title\n**Scope:** `a/**`\n"),
                ("a/DESIGN.md", "design", "no heading body\n"),
                ("a/AGENTS.md", "agents", "# Agents\n**Scope:** `a/**`\n"),
                ("docs/playbooks_extra/note.md", "doc", "# Extra\n"),
            )
            for rel, expected_cat, content in cases:
                fp = ws / rel
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text(content, encoding="utf-8")
                meta = wdd.extract_doc_metadata(fp, ws)
                self.assertEqual(meta["category"], expected_cat)
                self.assertEqual(meta["relative_path"], rel)
                self.assertEqual(meta["path"], str(fp))

            design_meta = wdd.extract_doc_metadata(ws / "a" / "DESIGN.md", ws)
            self.assertEqual(design_meta["title"], "DESIGN.md")
            self.assertEqual(design_meta["role"], "")
            self.assertEqual(design_meta["declared_location"], "")
            self.assertEqual(design_meta["declared_scope"], "")

            pb_meta = wdd.extract_doc_metadata(
                ws / "docs" / "playbooks" / "run.md", ws)
            self.assertEqual(pb_meta["title"], "Run Playbook")
            self.assertEqual(pb_meta["role"], "Guide")
            self.assertEqual(pb_meta["declared_location"], "docs/")

    def test_discover_wiki_documents_prunes_excluded_and_anchors_playbooks(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws_测试_🚀_é"
            missing_ws = Path(tmp) / "does_not_exist"

            aemu = ws / "hardware" / "google" / "aemu"
            pb_dir = aemu / "tools" / "emu-dev-cli" / "docs" / "playbooks"
            (pb_dir / "nested").mkdir(parents=True)
            (pb_dir / "guide.md").write_text("# Guide\n", encoding="utf-8")
            (pb_dir / "nested" / "deep.md").write_text("# Deep\n",
                                                       encoding="utf-8")
            (pb_dir / "readme.txt").write_text("skip\n", encoding="utf-8")
            # Sibling dir sharing `docs/playbooks` prefix must NOT be captured.
            extra_pb = aemu / "docs" / "playbooks_extra"
            extra_pb.mkdir(parents=True)
            (extra_pb / "note.md").write_text("# Not a playbook\n",
                                              encoding="utf-8")
            (aemu / "DESIGN.md").write_text("# AEMU\n", encoding="utf-8")

            # Excluded directories & nested children must both be pruned.
            for skipped in (
                    aemu / ".git",
                    aemu / "bazel-out",
                    aemu / "tools" / "emu-dev-cli" / "src" / "templates",
                    aemu / "tools" / "emu-dev-cli" / "harness" / "plugin",
                    aemu / "agents",
                    aemu / "agents" / "sub",
            ):
                skipped.mkdir(parents=True, exist_ok=True)
                (skipped / "AGENTS.md").write_text("# Skip\n", encoding="utf-8")

            docs_found = wdl.discover_wiki_documents(
                [str(missing_ws), str(ws), str(ws)])
            rels = [d["relative_path"] for d in docs_found]
            self.assertEqual(
                rels,
                [
                    "hardware/google/aemu/DESIGN.md",
                    "hardware/google/aemu/tools/emu-dev-cli/docs/playbooks/guide.md",
                    "hardware/google/aemu/tools/emu-dev-cli/docs/playbooks/nested/deep.md",
                ],
            )

            # Standalone root skips `agents/` and `agents/nested/`.
            standalone = Path(tmp) / "standalone_测试_🚀_é"
            (standalone / "agents" / "nested").mkdir(parents=True)
            (standalone / "agents" / "AGENTS.md").write_text("# Skip\n",
                                                             encoding="utf-8")
            (standalone / "agents" / "nested" / "AGENTS.md").write_text(
                "# Skip nested\n", encoding="utf-8")
            (standalone / "ARCHITECTURE.md").write_text("# Root Arch\n",
                                                        encoding="utf-8")
            solo_docs = wdl.discover_wiki_documents([standalone])
            self.assertEqual(
                [d["relative_path"] for d in solo_docs],
                ["ARCHITECTURE.md"],
            )


class BazelLabelResolutionTest(unittest.TestCase):
    """Covers `resolve_bazel_pkg_dir` and target-existence security checks."""

    def test_resolve_bazel_pkg_dir_all_forms(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws_测试_🚀_é"
            gf = ws / "hardware" / "generic" / "goldfish"
            aemu = ws / "hardware" / "google" / "aemu"
            tp_qemu = ws / "third_party" / "qemu"
            (gf / "emulator" / "net").mkdir(parents=True)
            (aemu / "tools" / "cli").mkdir(parents=True)
            (tp_qemu / "google" / "gfx").mkdir(parents=True)

            with self.assertRaises(TypeError):
                wdl.resolve_bazel_pkg_dir(123, gf, ws)  # type: ignore[arg-type]

            for ignored in (
                    "//emulator/...",
                    "//emulator/*",
                    "//emulator/<pkg>",
                    "//emulator/pkg>",
                    "//../../etc:hosts",
                    "@goldfish//a/../b:lib",
                    "relative:label",
                    "@unknown//pkg:t",
            ):
                self.assertIsNone(wdl.resolve_bazel_pkg_dir(ignored, gf, ws))

            # Explicit alias matches on disk.
            self.assertEqual(
                wdl.resolve_bazel_pkg_dir("@goldfish//emulator/net:lib", gf,
                                          ws),
                gf / "emulator" / "net",
            )
            self.assertEqual(
                wdl.resolve_bazel_pkg_dir("@goldfish//:root_t", gf, ws),
                gf,
            )
            self.assertEqual(
                wdl.resolve_bazel_pkg_dir("@qemu//google/gfx:lib", gf, ws),
                tp_qemu / "google" / "gfx",
            )
            # Standalone alias fallback matches own repo, not unrelated repo.
            empty_ws = Path(tmp) / "empty_ws"
            empty_ws.mkdir()
            self.assertEqual(
                wdl.resolve_bazel_pkg_dir("@aemu//tools/cli:x", aemu, empty_ws),
                aemu / "tools" / "cli",
            )
            self.assertEqual(
                wdl.resolve_bazel_pkg_dir("@qemu//google/missing:x", gf,
                                          empty_ws),
                empty_ws / "third_party" / "qemu" / "google" / "missing",
            )

            # `//` label existing under workspace_root.
            self.assertEqual(
                wdl.resolve_bazel_pkg_dir(
                    "//hardware/google/aemu/tools/cli:app", aemu, ws),
                aemu / "tools" / "cli",
            )
            # Un-checked-out cross-repo `//external/qemu` must NOT map to `gf`.
            self.assertEqual(
                wdl.resolve_bazel_pkg_dir("//external/qemu", gf, ws),
                ws / "external" / "qemu",
            )
            # Root-package `//:target` prefers doc_repo_root, then workspace.
            self.assertEqual(wdl.resolve_bazel_pkg_dir("//:root", gf, ws), gf)
            (ws / "BUILD.bazel").write_text("# ws\n", encoding="utf-8")
            self.assertEqual(wdl.resolve_bazel_pkg_dir("//:root", gf, ws), ws)
            (gf / "BUILD").write_text("# gf\n", encoding="utf-8")
            self.assertEqual(wdl.resolve_bazel_pkg_dir("//:root", gf, ws), gf)

            # Standalone checkout (`//hardware/generic/goldfish` stripped).
            self.assertEqual(
                wdl.resolve_bazel_pkg_dir("//hardware/generic/goldfish:all", gf,
                                          gf),
                gf,
            )
            self.assertEqual(
                wdl.resolve_bazel_pkg_dir(
                    "//hardware/generic/goldfish/emulator/net:lib", gf, gf),
                gf / "emulator" / "net",
            )
            self.assertEqual(
                wdl.resolve_bazel_pkg_dir(
                    "//hardware/generic/goldfish/emulator/gone:lib", gf, gf),
                gf / "hardware" / "generic" / "goldfish" / "emulator" / "gone",
            )
            self.assertEqual(
                wdl.resolve_bazel_pkg_dir("//emulator/net:lib", gf, ws),
                gf / "emulator" / "net",
            )

    def test_bazel_target_exists_macros_and_traversal_guards(self) -> None:
        self.assertTrue(wdl.bazel_target_exists_in_build_file("", "name='x'"))
        self.assertTrue(
            wdl.bazel_target_exists_in_build_file("all", 'name = "x"'))
        self.assertTrue(wdl.bazel_target_exists_in_build_file(
            "*", 'name = "x"'))
        self.assertTrue(
            wdl.bazel_target_exists_in_build_file("anything", "# stub file\n"))
        self.assertTrue(
            wdl.bazel_target_exists_in_build_file("foo", 'name = "foo"'))
        self.assertTrue(
            wdl.bazel_target_exists_in_build_file("foo", "name = 'foo'"))
        self.assertTrue(
            wdl.bazel_target_exists_in_build_file("svc_cc_grpc",
                                                  'name = "svc"'))
        self.assertTrue(
            wdl.bazel_target_exists_in_build_file("proto_cc_proto",
                                                  "name = 'proto_'"))
        self.assertTrue(
            wdl.bazel_target_exists_in_build_file("img_x86_64",
                                                  'name = "img_"'))
        self.assertFalse(
            wdl.bazel_target_exists_in_build_file("_proto", 'name = "other"'))
        self.assertFalse(
            wdl.bazel_target_exists_in_build_file("missing", 'name = "other"'))

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            outside = base / "secret.h"
            outside.write_text("// outside\n", encoding="utf-8")
            pkg = base / "pkg_测试_🚀_é"
            pkg.mkdir()
            (pkg / "defs.bzl").write_text("# bzl\n", encoding="utf-8")
            self.assertTrue(
                wdl.bazel_label_target_exists("defs.bzl", 'name = "rule"', pkg))
            self.assertFalse(
                wdl.bazel_label_target_exists("gone.bzl", 'name = "rule"', pkg))
            # Reject absolute and `..` target paths even with stub BUILD files.
            self.assertFalse(
                wdl.bazel_label_target_exists("/etc/hosts", "# stub\n", pkg))
            self.assertFalse(
                wdl.bazel_label_target_exists("../secret.h", 'name = "r"', pkg))
            self.assertFalse(
                wdl.bazel_label_target_exists("..", 'name = "r"', pkg))
            # Reject external symlink target and gracefully handle symlink loops.
            esc_link = pkg / "escape.bzl"
            os.symlink(outside, esc_link)
            self.assertFalse(
                wdl.bazel_label_target_exists("escape.bzl", 'name = "r"', pkg))
            loop_link = pkg / "loop.bzl"
            os.symlink(loop_link, loop_link)
            real_resolve = Path.resolve

            def _guarded_resolve(self_p: Path, strict: bool = False) -> Path:
                if self_p.name == "loop.bzl":
                    raise OSError("simulated symlink loop")
                return real_resolve(self_p, strict=strict)

            with patch.object(Path, "resolve", _guarded_resolve):
                self.assertFalse(
                    wdl.bazel_label_target_exists("loop.bzl", 'name = "r"',
                                                  pkg))


class LintWikiDocumentsTest(unittest.TestCase):
    """Covers lint rules, `--fix` idempotency, containment, and guardrails."""

    def test_relative_display_workspace_root_and_valid_locations(self) -> None:
        outside = Path("/other/path/file.md")
        ws = Path("/workspace/root")
        self.assertEqual(wdl._relative_display(outside, ws), outside)
        self.assertEqual(
            wdl._relative_display(ws / "a" / "b.md", ws),
            Path("a/b.md"),
        )
        self.assertEqual(
            wdl._resolve_workspace_root(outside, [ws]),
            outside.parent,
        )
        # No double-slash interpolation at repo root (`norm_expected == ""`).
        locs = wdl._valid_location_strings("", "hardware/generic/goldfish",
                                           "ARCHITECTURE.md")
        self.assertTrue(all("//" not in v for v in locs), msg=str(locs))
        self.assertIn(".", locs)
        self.assertIn("hardware/generic/goldfish/ARCHITECTURE.md", locs)

    def test_lint_checks_all_issues_and_fix_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = (Path(tmp) / "ws_测试_🚀_é").resolve()
            gf = root / "hardware" / "generic" / "goldfish"
            (gf / "emulator").mkdir(parents=True)
            (gf / "BUILD").write_text('cc_library(name = "gf_root")\n',
                                      encoding="utf-8")
            (gf / "ARCHITECTURE.md").write_text(
                "# Goldfish Root\n\n**Location:** `old/loc/`\n"
                "See [AGENTS.md](AGENTS.md).\n",
                encoding="utf-8",
            )
            (gf / "AGENTS.md").write_text(
                "# Root Agents\n\n**Scope:** `wrong/root/**`\n"
                "Root valid: `//:gf_root` `@goldfish//:gf_root`\n"
                "Root missing: `@goldfish//:no_such_root_target`\n"
                "Unchecked-out cross-repo: `//external/qemu`\n"
                "Traversal label: `//../../etc:hosts`\n",
                encoding="utf-8",
            )

            # Non-goldfish root doc tests `**Scope:** **`.
            aemu_root = root / "hardware" / "google" / "aemu"
            aemu_root.mkdir(parents=True)
            (aemu_root / "AGENTS.md").write_text(
                "# AEMU Root\n\n**Scope:** `wrong/aemu/**`\n",
                encoding="utf-8",
            )

            # Playbook inside aemu must NOT count toward files_checked.
            pb_dir = (aemu_root / "tools" / "emu-dev-cli" / "docs" /
                      "playbooks")
            pb_dir.mkdir(parents=True)
            (pb_dir / "ops.md").write_text(
                "# Ops\n\n**Location:** `totally/wrong/`\n",
                encoding="utf-8",
            )

            # AEMU subpackage doc with stale Location & Scope and non-goldfish label.
            aemu_sub = aemu_root / "sub"
            aemu_sub.mkdir(parents=True)
            (aemu_sub / "BUILD.bazel").write_text('py_library(name = "real")\n',
                                                  encoding="utf-8")
            (aemu_sub / "DESIGN.md").write_text(
                "# Sub Design\n\n"
                "**Location:** `wrong/dir/`\n"
                "**Scope:** `wrong/scope/**`\n"
                "Target: `@aemu//sub:unchecked_target`\n",
                encoding="utf-8",
            )

            # Goldfish subsystem with every issue type + duplicate/wildcard label.
            sub = gf / "emulator" / "plugin" / "hal"
            sub.mkdir(parents=True)
            (sub / "BUILD.bazel").write_text('cc_library(name = "hal_lib")\n',
                                             encoding="utf-8")
            (sub / "ARCHITECTURE.md").write_text(
                "# HAL Arch\n\n**Location:** `emulator/plugin/hal/`\n",
                encoding="utf-8",
            )
            (sub / "AGENTS.md").write_text(
                "# HAL Agents\n\n"
                "**Scope:** `hardware/generic/goldfish/old/hal/**`\n"
                "Dup ok: `//emulator/plugin/hal:hal_lib` "
                "`//emulator/plugin/hal:hal_lib`\n"
                "Wildcard skipped: `//emulator/...`\n"
                "Missing pkg: `//emulator/no_such_pkg:lib`\n"
                "Missing tgt: `//emulator/plugin/hal:missing_tgt`\n"
                "Host tgt: `//emulator/plugin/hal:/etc/hosts`\n"
                "Broken link: [gone](missing_file.md#top)\n"
                "Valid link: [ok](ARCHITECTURE.md)\n",
                encoding="utf-8",
            )

            report = wdl.lint_wiki_documents([str(root)])
            self.assertEqual(report["files_checked"], 6)
            self.assertEqual(report["fixed_files"], [])
            kinds = {iss["kind"] for iss in report["issues"]}
            self.assertEqual(
                kinds,
                {
                    "stale_location",
                    "missing_bazel_package",
                    "missing_bazel_target",
                    "broken_link",
                    "unlinked_agents_md",
                    "unrouted_agents_md",
                },
            )
            labels_flagged = {iss.get("label") for iss in report["issues"]}
            self.assertIn("@goldfish//:no_such_root_target", labels_flagged)
            self.assertIn("//external/qemu", labels_flagged)
            self.assertIn("//../../etc:hosts", labels_flagged)
            self.assertIn("//emulator/plugin/hal:/etc/hosts", labels_flagged)
            self.assertNotIn("//:gf_root", labels_flagged)
            self.assertNotIn("@goldfish//:gf_root", labels_flagged)

            # Verify --fix rewrites Location/Scope and is strictly idempotent.
            fix_report = wdl.lint_wiki_documents([str(root)], fix=True)
            self.assertEqual(
                sorted(fix_report["fixed_files"]),
                [
                    "hardware/generic/goldfish/AGENTS.md",
                    "hardware/generic/goldfish/ARCHITECTURE.md",
                    "hardware/generic/goldfish/emulator/plugin/hal/AGENTS.md",
                    "hardware/google/aemu/AGENTS.md",
                    "hardware/google/aemu/sub/DESIGN.md",
                ],
            )
            gf_agents_text = (gf / "AGENTS.md").read_text(encoding="utf-8")
            self.assertIn("**Scope:** `hardware/generic/goldfish/**`",
                          gf_agents_text)
            self.assertNotIn(b"\r\n", (gf / "AGENTS.md").read_bytes())
            gf_arch_text = (gf / "ARCHITECTURE.md").read_text(encoding="utf-8")
            self.assertIn("**Location:** `./`", gf_arch_text)
            self.assertIn(
                "**Scope:** `**`",
                (aemu_root / "AGENTS.md").read_text(encoding="utf-8"),
            )
            self.assertIn(
                "**Scope:** `hardware/generic/goldfish/emulator/plugin/hal/**`",
                (sub / "AGENTS.md").read_text(encoding="utf-8"),
            )
            aemu_design = (aemu_sub / "DESIGN.md").read_text(encoding="utf-8")
            self.assertIn("**Location:** `sub/`", aemu_design)
            self.assertIn("**Scope:** `sub/**`", aemu_design)

            # Re-lint after --fix MUST have zero `stale_location` issues!
            relint = wdl.lint_wiki_documents([str(root)], fix=False)
            stale_after = [
                iss for iss in relint["issues"]
                if iss["kind"] == "stale_location"
            ]
            self.assertEqual(stale_after, [], msg=str(stale_after))
            # code_guardrails must accept the rewritten root headers too.
            self.assertIsNone(
                evaluate_goldfish_doc_drift(str(gf / "ARCHITECTURE.md"),
                                            gf_arch_text))
            self.assertIsNone(
                evaluate_goldfish_doc_drift(
                    str(gf / "AGENTS.md"),
                    "# Root\n\n**Scope:** `hardware/generic/goldfish/**`\n",
                ))
            self.assertIsNone(
                evaluate_goldfish_doc_drift(
                    str(gf / "AGENTS.md"),
                    "# Root\n\n**Scope:** `**`\n",
                ))

    def test_markdown_link_rejects_leading_slash_traversal_and_escapes(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = (Path(tmp) / "ws_测试_🚀_é").resolve()
            gf = ws / "hardware" / "generic" / "goldfish"
            sub = gf / "emulator" / "hal"
            sub.mkdir(parents=True)
            (gf / "shared.h").write_text("// ok\n", encoding="utf-8")
            (sub / "BUILD.bazel").write_text('cc_library(name = "hal_core")\n',
                                             encoding="utf-8")
            outside = Path(tmp).resolve() / "outside_file.md"
            outside.write_text("# outside\n", encoding="utf-8")
            sym_out = sub / "escape_link.md"
            os.symlink(outside, sym_out)

            doc_path = sub / "AGENTS.md"
            doc_path.write_text(
                "# HAL\n\n"
                "**Scope:** `hardware/generic/goldfish/emulator/hal/**`\n"
                "- [abs_hosts](/etc/hosts)\n"
                "- [abs_lib](/lib)\n"
                "- [traversal](../../../../../../etc/hosts)\n"
                "- [parent_outside](../../../../../outside_file.md)\n"
                "- [sym_escape](escape_link.md)\n"
                "- [valid_repo_rel](/shared.h)\n"
                "- [valid_ws_rel](hardware/generic/goldfish/shared.h)\n",
                encoding="utf-8",
            )
            report = wdl.lint_wiki_documents([str(ws)])
            broken = {
                iss["target"]
                for iss in report["issues"]
                if iss["kind"] == "broken_link"
            }
            self.assertEqual(
                broken,
                {
                    "/etc/hosts",
                    "/lib",
                    "../../../../../../etc/hosts",
                    "../../../../../outside_file.md",
                    "escape_link.md",
                },
            )
            # Same containment is enforced inside `code_guardrails.py`.
            for bad_link in ("/etc/hosts", "../../../../../../etc/hosts"):
                verdict = evaluate_goldfish_doc_drift(
                    str(doc_path),
                    f"# HAL\n\nSee [bad]({bad_link}).\n",
                )
                self.assertIsNotNone(verdict, msg=bad_link)
                self.assertFalse(verdict[0])  # type: ignore[index]
            # Parent traversal in Bazel label blocked by `code_guardrails.py`.
            trav_verdict = evaluate_goldfish_doc_drift(
                str(doc_path),
                "# HAL\n\nDup `//emulator/hal:hal_core` "
                "`//emulator/hal:hal_core` bad `//../../etc:hosts`\n",
            )
            self.assertIsNotNone(trav_verdict)
            self.assertFalse(trav_verdict[0])  # type: ignore[index]
            self.assertIn("..", trav_verdict[1])  # type: ignore[index]
            # `resolve()` failure on a broken/loop symlink returns False.
            real_resolve = Path.resolve

            def _guarded_resolve(self_p: Path, strict: bool = False) -> Path:
                if self_p.name == "loop.md":
                    raise OSError("simulated symlink loop")
                return real_resolve(self_p, strict=strict)

            with patch.object(Path, "resolve", _guarded_resolve):
                self.assertFalse(
                    wdl.markdown_link_target_exists("loop.md", doc_path, gf,
                                                    ws))

    def test_lint_handles_invalid_utf8_symlinks_and_io_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            outside = Path(tmp).resolve() / "outside_target.md"
            outside_orig = "# Outside\n\n**Location:** `old/dir/`\n"
            outside.write_text(outside_orig, encoding="utf-8")

            root = (Path(tmp) / "solo_测试_🚀_é").resolve()
            root.mkdir()
            root_arch = root / "ARCHITECTURE.md"
            root_arch.write_text(
                "# Root\n\n**Location:** `stale/dir/`\n",
                encoding="utf-8",
            )
            unreadable_doc = root / "DESIGN.md"
            unreadable_doc.write_text(
                "# Design\n\n**Location:** `stale/should_be_skipped/`\n",
                encoding="utf-8",
            )
            bad_utf8_doc = root / "sub" / "AGENTS.md"
            bad_utf8_doc.parent.mkdir()
            bad_utf8_raw = b"# Bad \xff\xfe\n**Location:** `stale/`\n"
            bad_utf8_doc.write_bytes(bad_utf8_raw)
            escaping_symlink = root / "sym" / "DESIGN.md"
            escaping_symlink.parent.mkdir()
            os.symlink(outside, escaping_symlink)

            # Targeted path-scoped fault injection using resolved Path objects.
            real_read_text = Path.read_text
            real_write_text = Path.write_text
            counts = {"read_err": 0, "write_err": 0}

            def _guarded_read(self_path: Path, *args, **kwargs) -> str:
                if self_path.resolve() == unreadable_doc:
                    counts["read_err"] += 1
                    raise OSError("simulated read error")
                return real_read_text(self_path, *args, **kwargs)

            def _guarded_write(self_path: Path, *args, **kwargs) -> int:
                if self_path.resolve() == root_arch:
                    counts["write_err"] += 1
                    raise OSError("simulated write error")
                return real_write_text(self_path, *args, **kwargs)

            with patch.object(Path, "read_text", _guarded_read), patch.object(
                    Path, "write_text", _guarded_write):
                report = wdl.lint_wiki_documents([str(root)], fix=True)

            self.assertGreaterEqual(counts["read_err"], 2)
            self.assertEqual(counts["write_err"], 1)
            self.assertEqual(report["files_checked"], 4)
            self.assertEqual(report["fixed_files"], [])
            by_file = {iss["file"]: iss["kind"] for iss in report["issues"]}
            self.assertEqual(by_file["ARCHITECTURE.md"], "write_error")
            self.assertEqual(by_file["sub/AGENTS.md"], "invalid_utf8")
            self.assertEqual(by_file["sym/DESIGN.md"], "write_error")
            self.assertNotIn("DESIGN.md", by_file)
            # Neither external symlink target nor invalid UTF-8 bytes mutated.
            self.assertEqual(outside.read_text(encoding="utf-8"), outside_orig)
            self.assertEqual(bad_utf8_doc.read_bytes(), bad_utf8_raw)

            # Now permit writing `root_arch` and verify idempotent re-lint.
            escaping_symlink.unlink()
            bad_utf8_doc.unlink()
            unreadable_doc.unlink()
            fixed = wdl.lint_wiki_documents([str(root)], fix=True)
            self.assertEqual(fixed["fixed_files"], ["ARCHITECTURE.md"])
            self.assertEqual(fixed["issues"], [])
            self.assertIn(
                "**Location:** `./`",
                root_arch.read_text(encoding="utf-8"),
            )
            self.assertEqual(
                wdl.lint_wiki_documents([str(root)], fix=False)["issues"],
                [],
            )

    def test_lint_clean_goldfish_agents_sync_and_root_links(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = (Path(tmp) / "ws_测试_🚀_é").resolve()
            gf = root / "hardware" / "generic" / "goldfish"
            hal = gf / "emulator" / "hal"
            hal.mkdir(parents=True)
            (gf / "shared.h").write_text("// shared\n", encoding="utf-8")
            (gf / "AGENTS.md").write_text(
                "# Root\n\n"
                "**Scope:** `hardware/generic/goldfish/**`\n"
                "- [HAL](emulator/hal/AGENTS.md)\n",
                encoding="utf-8",
            )
            (hal / "BUILD").write_text(
                'cc_library(name = "hal_core")\n',
                encoding="utf-8",
            )
            (hal / "ARCHITECTURE.md").write_text(
                "# HAL\n\n"
                "**Location:** "
                "`hardware/generic/goldfish/emulator/hal/ARCHITECTURE.md`\n"
                "See [AGENTS.md](AGENTS.md).\n",
                encoding="utf-8",
            )
            (hal / "AGENTS.md").write_text(
                "# HAL Agents\n\n"
                "**Scope:** `hardware/generic/goldfish/emulator/hal/**`\n"
                "Repo link: [hdr](/shared.h) "
                "WS link: [ws](hardware/generic/goldfish/shared.h)\n"
                "Pkg only label: `//emulator/hal`\n",
                encoding="utf-8",
            )
            self.assertEqual(wdl.lint_wiki_documents([str(root)])["issues"], [])
            self.assertEqual(
                docs_cmd.lint_wiki_documents([str(root)])["issues"],
                [],
            )
            self.assertEqual(
                len(docs_cmd.discover_wiki_documents([str(root)])),
                3,
            )

            # Empty list and missing metadata coverage.
            self.assertEqual(wdl.discover_wiki_documents([]), [])
            missing_meta = wdd.extract_doc_metadata(gf / "DESIGN.md", root)
            self.assertEqual(missing_meta["title"], "DESIGN.md")
            self.assertEqual(missing_meta["category"], "design")

    def test_code_guardrails_survives_invalid_utf8_doc_and_build(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = (Path(tmp) / "ws_utf8").resolve()
            pkg = root / "hardware" / "generic" / "goldfish" / "emulator" / "x"
            pkg.mkdir(parents=True)
            (pkg / "BUILD.bazel").write_bytes(b"cc_library(\xff)\n")
            doc = pkg / "AGENTS.md"
            doc.write_bytes(b"# Bad \xff\n")
            payload = {"toolCall": {"args": {"Target": "missing",}}}
            verdict = evaluate_goldfish_doc_drift(
                str(doc),
                "# Ok\n\n**Scope:** `hardware/generic/goldfish/emulator/x/**`\n"
                "Uses `//emulator/x:lib`.\n",
                payload=payload,
            )
            self.assertIsNone(verdict)


if __name__ == "__main__":
    unittest.main()
