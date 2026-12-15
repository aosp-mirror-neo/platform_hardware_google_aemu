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
"""Comprehensive unit tests for `lib.formal.understand_prove_presenter`."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock

from core import architecture_policies as ap
from core.architecture_validators import (
    validate_layer_imports,
    validate_pure_zero_io_module,
)
from core.process import FakeProcessRunner
from core.web import preview_sandbox
from core.web.preview_sandbox import SANDBOX_CSP_POLICY
from lib.formal import understand_prove_presenter as presenter
from lib.formal import understand_prove_preview as up_preview
from lib.formal import understand_prove_tab as up_tab
from lib.formal import understand_prove_types as up_types

_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82")

_FAKE_HARNESS_HTML = (
    "<!DOCTYPE html><html><head>\n"
    '  <script src="/preload.js"></script>\n'
    "  <style>\n"
    "body { color: #eee; }\n"
    "  </style>\n"
    "</head><body>\n"
    '  <div class="tabs">\n'
    '    <button class="tab-btn" onclick="switchTab(\'swarm\', this)">'
    "Review Swarm</button>\n"
    "  </div>\n"
    '  <div id="tab-swarm" class="tab-pane"></div>\n'
    "  <script>\n"
    "    function refreshState() {}\n"
    "    refreshState();\n"
    "  </script>\n"
    "</body></html>\n")


class _FakeRunnerRaises(FakeProcessRunner):
    """Fake runner stub raising OSError to verify fail-safe git probing."""

    def run(self, args, **kwargs):  # type: ignore[override]
        raise OSError("boom")


class _FakeRunnerRaisesOnSecondCall(FakeProcessRunner):
    """Succeeds on `rev-parse HEAD` and raises `OSError` on `git log`."""

    def __init__(self, sha: str) -> None:
        super().__init__()
        self._calls = 0
        self._sha = sha

    def run(self, args, **kwargs):  # type: ignore[override]
        self._calls += 1
        if self._calls == 1:
            self.queue_response(returncode=0, stdout=f"{self._sha}\n")
            return super().run(args, **kwargs)
        raise OSError("log-boom")


def _try_symlink(link: Path, target: Path) -> bool:
    try:
        link.symlink_to(target)
        return True
    except (OSError, NotImplementedError):
        return False


class UnderstandProveClassifierAndRootTest(unittest.TestCase):
    """Covers pure classification helpers, cache roots, and deduplication."""

    def test_classify_preview_kind_and_category(self) -> None:
        self.assertEqual(presenter.classify_preview_kind("graph.SVG"), "svg")
        self.assertEqual(presenter.classify_preview_kind("report.md"),
                         "markdown")
        self.assertEqual(presenter.classify_preview_kind("note.markdown"),
                         "markdown")
        self.assertEqual(presenter.classify_preview_kind("doc.MDOWN"),
                         "markdown")
        self.assertEqual(presenter.classify_preview_kind("chart.html"), "html")
        self.assertEqual(presenter.classify_preview_kind("view.HTM"), "html")
        self.assertEqual(presenter.classify_preview_kind("page.xhtml"), "html")
        self.assertEqual(presenter.classify_preview_kind("Spec.tla"), "text")
        self.assertEqual(presenter.classify_preview_kind("Proof.lean"), "text")
        self.assertEqual(presenter.classify_preview_kind("Check.smt2"), "text")
        self.assertEqual(presenter.classify_preview_kind("noext"), "text")
        self.assertEqual(presenter.classify_preview_kind("dir/"), "text")

        self.assertEqual(
            presenter.classify_artifact_category("formal_proof_receipt.json"),
            "proof_receipt",
        )
        self.assertEqual(
            presenter.classify_artifact_category("FORMAL_PROOF_RECEIPT.JSON"),
            "proof_receipt",
        )
        self.assertEqual(
            presenter.classify_artifact_category("state_graph.svg"),
            "statechart")
        self.assertEqual(presenter.classify_artifact_category("state.dot"),
                         "diagram_source")
        self.assertEqual(presenter.classify_artifact_category("flow.mmd"),
                         "diagram_source")
        self.assertEqual(presenter.classify_artifact_category("chart.html"),
                         "html_report")
        self.assertEqual(presenter.classify_artifact_category("summary.md"),
                         "markdown_report")
        self.assertEqual(presenter.classify_artifact_category("Model.tla"),
                         "tla_spec")
        self.assertEqual(presenter.classify_artifact_category("Model.cfg"),
                         "tla_spec")
        self.assertEqual(presenter.classify_artifact_category("Spec.lean"),
                         "lean_spec")
        self.assertEqual(presenter.classify_artifact_category("Prop.smt2"),
                         "smt_spec")
        self.assertEqual(presenter.classify_artifact_category("meta.json"),
                         "json_metadata")
        self.assertEqual(presenter.classify_artifact_category("notes.bin"),
                         "text")

    def test_compute_default_preview_mode(self) -> None:
        for kind in ("svg", "markdown", "html"):
            self.assertEqual(
                presenter.compute_default_preview_mode(kind, False), "rendered")
            self.assertEqual(presenter.compute_default_preview_mode(kind, True),
                             "raw")
        self.assertEqual(presenter.compute_default_preview_mode("text", False),
                         "raw")
        self.assertEqual(presenter.compute_default_preview_mode("text", True),
                         "raw")

    def test_cache_roots_env_and_home_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            custom_formal = Path(tmp) / "env_formal"
            custom_harness = Path(tmp) / "env_harness"
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop(presenter.FORMAL_CACHE_ENV, None)
                os.environ.pop(presenter.HARNESS_CACHE_ENV, None)
                self.assertEqual(
                    presenter.get_formal_cache_root(home_dir=fake_home),
                    fake_home / ".cache" / "emu-dev-cli" / "formal",
                )
                self.assertEqual(
                    presenter.get_harness_cache_root(home_dir=fake_home),
                    fake_home / ".cache" / "emu-dev-cli" / "harness",
                )
            with mock.patch.dict(
                    os.environ,
                {
                    presenter.FORMAL_CACHE_ENV: str(custom_formal),
                    presenter.HARNESS_CACHE_ENV: str(custom_harness),
                },
            ):
                self.assertEqual(
                    presenter.get_formal_cache_root(home_dir=fake_home),
                    custom_formal,
                )
                self.assertEqual(
                    presenter.get_harness_cache_root(home_dir=fake_home),
                    custom_harness,
                )
                defaults = presenter.get_default_artifact_roots(
                    extra_roots=[custom_formal, fake_home / "extra"],
                    home_dir=fake_home,
                )
                self.assertEqual(len(defaults), 3)
                merged = presenter.merge_artifact_roots(
                    [fake_home / "state", fake_home / "state"],
                    home_dir=fake_home,
                )
                self.assertEqual(merged[0], (fake_home / "state").resolve())
                self.assertIn(custom_formal.resolve(), merged)
                self.assertIn(custom_harness.resolve(), merged)

    def test_safe_resolve_handles_oserror_gracefully(self) -> None:
        real_resolve = Path.resolve
        broken = Path("/broken_resolve_target_only")

        def _scoped_resolve(path_obj: Path, *args, **kwargs):
            if path_obj == broken:
                raise OSError("loop")
            return real_resolve(path_obj, *args, **kwargs)

        with mock.patch.object(Path,
                               "resolve",
                               autospec=True,
                               side_effect=_scoped_resolve):
            self.assertIsNone(up_preview.safe_resolve(broken))
            self.assertEqual(up_preview.dedupe_roots([broken]), ())

    def test_format_mtime_iso_handles_negative_timestamp(self) -> None:
        iso = up_types.format_mtime_iso(0)
        self.assertTrue(iso.startswith("1970-01-01"))
        self.assertEqual(up_types.format_mtime_iso(-10**25), "")

    def test_preview_kind_extensions_match_preview_sandbox(self) -> None:
        svg_exts = {
            k for k, v in up_types.PREVIEW_KIND_BY_EXT.items() if v == "svg"
        }
        md_exts = {
            k for k, v in up_types.PREVIEW_KIND_BY_EXT.items()
            if v == "markdown"
        }
        html_exts = {
            k for k, v in up_types.PREVIEW_KIND_BY_EXT.items() if v == "html"
        }
        self.assertEqual(svg_exts, preview_sandbox._SVG_EXTS)
        self.assertEqual(md_exts, preview_sandbox._MD_EXTS)
        self.assertEqual(html_exts, preview_sandbox._HTML_EXTS)

    def test_actions_are_immutable_mappings(self) -> None:
        for action in up_types.UNDERSTAND_PROVE_ACTIONS:
            with self.assertRaises(TypeError):
                action["id"] = "mutated"  # type: ignore[index]

    def test_receipt_normalization_fails_closed_and_parses_degraded_flag(
            self) -> None:
        for mode in sorted(up_types.KNOWN_VERIFIED_MODES):
            rec = up_types.summarize_receipt_dict(
                {"verified_mode": mode},
                "/tmp/r.json",
                "formal_proof_receipt.json",
                root_label="formal",
                target_id="t",
                head_sha="",
                mtime_iso="",
            )
            self.assertFalse(rec["degraded"], mode)
            self.assertEqual(rec["status_badge"], "VERIFIED", mode)

        for raw in (
            {},
            {
                "verified_mode": ""
            },
            {
                "verified_mode": "   "
            },
            {
                "verified_mode": 123
            },
            {
                "verified_mode": "failed"
            },
            {
                "verified_mode": "unknown"
            },
            {
                "verified_mode": "advisory_unverified"
            },
            {
                "verified_mode": "inconclusive_boundary"
            },
            {
                "verified_mode": "failed_counterexample"
            },
            {
                "verified_mode": "state_transition_proof",
                "degraded": True
            },
            {
                "verified_mode": "state_transition_proof",
                "degraded": "true"
            },
            {
                "verified_mode": "state_transition_proof",
                "degraded": "1"
            },
            {
                "verified_mode": "state_transition_proof",
                "degraded": "maybe"
            },
            {
                "verified_mode": "state_transition_proof",
                "degraded": 1
            },
        ):
            rec = up_types.summarize_receipt_dict(
                raw,
                "/tmp/r.json",
                "formal_proof_receipt.json",
                root_label="formal",
                target_id="t",
                head_sha="",
                mtime_iso="",
            )
            self.assertTrue(rec["degraded"], raw)
            self.assertEqual(rec["status_badge"], "DEGRADED", raw)

        for falsy in (False, None, "false", "False", " 0 ", "no", "", 0):
            rec = up_types.summarize_receipt_dict(
                {
                    "verified_mode": "state_transition_proof",
                    "degraded": falsy
                },
                "/tmp/r.json",
                "formal_proof_receipt.json",
                root_label="formal",
                target_id="t",
                head_sha="",
                mtime_iso="",
            )
            self.assertFalse(rec["degraded"], f"falsy={falsy!r}")
            self.assertEqual(rec["status_badge"], "VERIFIED")

    def test_matches_head_sha_and_normalize_engines(self) -> None:
        head = "deadbeef0123456789abcdef0123456789abcdef"
        # Single-char and short prefixes rejected to avoid false matches.
        self.assertFalse(up_types.matches_head_sha("d", head))
        self.assertFalse(up_types.matches_head_sha("deadbe", head))
        self.assertFalse(up_types.matches_head_sha("zzzzzzzz", head))
        self.assertFalse(up_types.matches_head_sha("", head))
        self.assertTrue(up_types.matches_head_sha("deadbee", head))
        self.assertTrue(up_types.matches_head_sha(head, "deadbee"))
        self.assertTrue(up_types.matches_head_sha("abcd", "ABCD"))

        self.assertEqual(
            up_types.normalize_engines({"engines": [None, " tlc ", "", "z3"]}),
            ["tlc", "z3"],
        )
        self.assertEqual(up_types.normalize_engines({"engines": "  "}), [])
        self.assertEqual(up_types.normalize_engines({"engine": None}), [])
        self.assertEqual(up_types.normalize_engines({"engine": " lean "}),
                         ["lean"])
        self.assertTrue(up_types.is_statechart_artifact("chart.html"))
        self.assertTrue(up_types.is_statechart_artifact("graph.svg"))
        self.assertFalse(up_types.is_statechart_artifact("notes.md"))
        empty = presenter.build_empty_understand_prove_payload()
        self.assertEqual(empty["status"], "empty")
        self.assertEqual(empty["csp_policy"], SANDBOX_CSP_POLICY)


class ArtifactPreviewTest(unittest.TestCase):
    """Covers `present_artifact_preview` across types, truncation & symlinks."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="up_preview_")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.formal_dir = self.tmp / "formal"
        self.harness_dir = self.tmp / "harness"
        self.outside_dir = self.tmp / "outside"
        for d in (self.formal_dir, self.harness_dir, self.outside_dir):
            d.mkdir(parents=True)
        self.roots = (self.formal_dir, self.harness_dir)

    def test_svg_preview_and_truncated_fallback(self) -> None:
        svg_path = self.formal_dir / "state_测试_🚀.svg"
        svg_text = (
            '<svg xmlns="http://www.w3.org/2000/svg" width="120" height="40">'
            '<text x="4" y="20">∀x → y ∧ z</text></svg>')
        svg_path.write_text(svg_text, encoding="utf-8")

        preview = presenter.present_artifact_preview(svg_path, self.roots)
        self.assertIsNotNone(preview)
        assert preview is not None
        self.assertEqual(preview.preview_kind, "svg")
        self.assertTrue(preview.renderable)
        self.assertFalse(preview.truncated)
        self.assertEqual(preview.default_mode, "rendered")
        self.assertEqual(preview.content, svg_text)
        self.assertIsNotNone(preview.sandboxed_srcdoc)
        assert preview.sandboxed_srcdoc is not None
        self.assertTrue(preview.sandboxed_srcdoc.startswith("<!DOCTYPE html>"))
        self.assertIn("data:image/svg+xml;base64,", preview.sandboxed_srcdoc)
        self.assertIn(SANDBOX_CSP_POLICY, preview.sandboxed_srcdoc)

        as_dict = preview.to_dict()
        self.assertEqual(as_dict["preview_kind"], "svg")
        self.assertEqual(as_dict["default_mode"], "rendered")
        self.assertEqual(as_dict["artifact_metadata"]["category"], "statechart")
        self.assertEqual(as_dict["artifact_metadata"]["extension"], ".svg")
        self.assertFalse(as_dict["artifact_metadata"]["digest_truncated"])
        self.assertEqual(as_dict["csp_policy"], SANDBOX_CSP_POLICY)

        trunc = presenter.present_artifact_preview(svg_path,
                                                   self.roots,
                                                   max_bytes=20)
        assert trunc is not None
        self.assertTrue(trunc.truncated)
        self.assertEqual(trunc.default_mode, "raw")
        assert trunc.sandboxed_srcdoc is not None
        self.assertIn("SVG preview truncated", trunc.sandboxed_srcdoc)
        self.assertNotIn("data:image/svg+xml;base64,", trunc.sandboxed_srcdoc)
        self.assertTrue(trunc.artifact_metadata["digest_truncated"])

    def test_markdown_preview_inlines_confined_images_and_blocks_escapes(
        self,) -> None:
        sub = self.formal_dir / "abc123"
        sub.mkdir()
        (sub / "diag.svg").write_text(
            '<svg xmlns="http://www.w3.org/2000/svg"></svg>', encoding="utf-8")
        (sub / "snap.png").write_bytes(_TINY_PNG)
        secret_img = self.outside_dir / "secret.png"
        secret_img.write_bytes(_TINY_PNG)
        link_img = sub / "escape.png"
        link_ok = _try_symlink(link_img, secret_img)

        md_path = sub / "report.md"
        md_path.write_text(
            "# State Proof\n\n"
            "![diagram](./diag.svg)\n"
            "![dup](./diag.svg)\n"
            "![snap](snap.png)\n"
            "![escape](./escape.png)\n"
            "[bad](javascript:alert(1))\n"
            "[ext](https://example.com/x)\n",
            encoding="utf-8",
        )
        preview = presenter.present_artifact_preview(md_path, self.roots)
        assert preview is not None
        self.assertEqual(preview.preview_kind, "markdown")
        self.assertEqual(preview.default_mode, "rendered")
        self.assertFalse(preview.truncated)
        assert preview.sandboxed_srcdoc is not None
        self.assertIn("data:image/svg+xml;base64,", preview.sandboxed_srcdoc)
        self.assertIn("data:image/png;base64,", preview.sandboxed_srcdoc)
        self.assertNotIn('href="javascript:', preview.sandboxed_srcdoc)
        self.assertIn(
            '<span class="aemu-md-blocked-link">bad (javascript:alert(1))</span>',
            preview.sandboxed_srcdoc,
        )
        self.assertIn('target="_blank" rel="noopener noreferrer"',
                      preview.sandboxed_srcdoc)
        self.assertEqual(preview.inlined_assets["count"], 2)
        self.assertGreater(preview.inlined_assets["total_bytes"], 0)
        if link_ok:
            # Escaping symlink must NOT be read or counted as inlined.
            self.assertEqual(preview.inlined_assets["count"], 2)

        trunc_md = presenter.present_artifact_preview(md_path,
                                                      self.roots,
                                                      max_bytes=16)
        assert trunc_md is not None
        self.assertTrue(trunc_md.truncated)
        self.assertEqual(trunc_md.default_mode, "raw")

    def test_html_preview_sanitizes_scripts_and_meta_refresh(self) -> None:
        html_path = self.harness_dir / "chart.html"
        html_path.write_text(
            "<html><head>"
            '<meta http-equiv="refresh" content="0;url=https://evil.example">'
            "</head><body><script>alert(1)</script><p>Safe</p></body></html>",
            encoding="utf-8",
        )
        preview = presenter.present_artifact_preview(html_path, self.roots)
        assert preview is not None
        self.assertEqual(preview.preview_kind, "html")
        self.assertEqual(preview.default_mode, "rendered")
        assert preview.sandboxed_srcdoc is not None
        self.assertNotIn("<script>", preview.sandboxed_srcdoc.lower())
        self.assertNotIn("evil.example", preview.sandboxed_srcdoc)
        self.assertIn("Safe", preview.sandboxed_srcdoc)

    def test_receipt_and_text_specs_return_raw_default_mode(self) -> None:
        tla_path = self.formal_dir / "Model.tla"
        tla_path.write_text("---- MODULE Model ----\n", encoding="utf-8")
        tla = presenter.present_artifact_preview(tla_path, self.roots)
        assert tla is not None
        self.assertEqual(tla.preview_kind, "text")
        self.assertFalse(tla.renderable)
        self.assertEqual(tla.default_mode, "raw")
        self.assertIsNone(tla.sandboxed_srcdoc)
        self.assertEqual(tla.artifact_metadata["category"], "tla_spec")

        receipt_path = self.formal_dir / "formal_proof_receipt.json"
        receipt_path.write_text(
            json.dumps({
                "verified_mode": "state_transition_proof",
                "commit_sha": "deadbeef1234",
                "engine": "tlc",
                "stateful_files": ["a.py"],
            }),
            encoding="utf-8",
        )
        rec = presenter.present_artifact_preview(receipt_path, self.roots)
        assert rec is not None
        summary = rec.artifact_metadata["receipt_summary"]
        self.assertTrue(summary["valid"])
        self.assertEqual(summary["verified_mode"], "state_transition_proof")
        self.assertFalse(summary["degraded"])

        bad_json = self.formal_dir / "sub" / "formal_proof_receipt.json"
        bad_json.parent.mkdir()
        bad_json.write_text("{broken json", encoding="utf-8")
        bad = presenter.present_artifact_preview(bad_json, self.roots)
        assert bad is not None
        self.assertFalse(bad.artifact_metadata["receipt_summary"]["valid"])

        list_json = self.formal_dir / "list" / "formal_proof_receipt.json"
        list_json.parent.mkdir()
        list_json.write_text("[1, 2, 3]", encoding="utf-8")
        lst = presenter.present_artifact_preview(list_json, self.roots)
        assert lst is not None
        self.assertFalse(lst.artifact_metadata["receipt_summary"]["valid"])
        self.assertIn(
            "got list",
            lst.artifact_metadata["receipt_summary"]["degraded_reason"])

    def test_outside_roots_symlink_escape_missing_and_default_roots(
            self) -> None:
        secret = self.outside_dir / "secret.md"
        secret.write_text("hidden", encoding="utf-8")
        self.assertIsNone(presenter.present_artifact_preview(
            secret, self.roots))

        link = self.formal_dir / "escape.md"
        if _try_symlink(link, secret):
            self.assertIsNone(
                presenter.present_artifact_preview(link, self.roots))

        with self.assertRaises(FileNotFoundError):
            presenter.present_artifact_preview(self.formal_dir / "missing.svg",
                                               self.roots)

        with self.assertRaises(ValueError):
            presenter.present_artifact_preview(self.formal_dir / "missing.svg",
                                               self.roots,
                                               max_bytes=-1)

        with mock.patch.dict(
                os.environ,
            {
                presenter.FORMAL_CACHE_ENV: str(self.formal_dir),
                presenter.HARNESS_CACHE_ENV: str(self.harness_dir),
            },
        ):
            ok_file = self.formal_dir / "ok.md"
            ok_file.write_text("# Hi", encoding="utf-8")
            res = presenter.present_artifact_preview(ok_file)
            self.assertIsNotNone(res)

        real_stat = Path.stat

        def _scoped_stat(path_obj: Path, *args, **kwargs):
            if path_obj == secret:
                raise OSError("stat fail")
            return real_stat(path_obj, *args, **kwargs)

        with mock.patch.object(Path,
                               "stat",
                               autospec=True,
                               side_effect=_scoped_stat):
            self.assertEqual(up_preview.safe_mtime_iso(secret), "")

    def test_raw_digest_matches_listing_prefix_on_binary_and_split_utf8(
            self) -> None:
        # Multi-byte UTF-8 emoji truncated mid-sequence (`max_bytes=5`).
        emoji = self.formal_dir / "emoji.txt"
        emoji.write_bytes(b"abc\xf0\x9f\x9a\x80")
        prev_e = presenter.present_artifact_preview(emoji,
                                                    self.roots,
                                                    max_bytes=5)
        assert prev_e is not None
        prefix_e = up_preview.compute_bounded_sha256_prefix(emoji, 5)
        self.assertEqual(prev_e.artifact_metadata["content_sha256"][:12],
                         prefix_e)
        self.assertEqual(prev_e.artifact_metadata["preview_bytes"], 5)
        self.assertLessEqual(prev_e.artifact_metadata["preview_bytes"],
                             prev_e.size)

        # 1-byte invalid UTF-8 file must report preview_bytes == 1 (<= size).
        bad_b = self.formal_dir / "bad.txt"
        bad_b.write_bytes(b"\xff")
        prev_b = presenter.present_artifact_preview(bad_b,
                                                    self.roots,
                                                    max_bytes=16)
        assert prev_b is not None
        prefix_b = up_preview.compute_bounded_sha256_prefix(bad_b, 16)
        self.assertEqual(prev_b.artifact_metadata["content_sha256"][:12],
                         prefix_b)
        self.assertEqual(prev_b.artifact_metadata["preview_bytes"], 1)
        self.assertEqual(prev_b.size, 1)

    def test_inline_receipt_preview_for_formal_receipts_subdir(self) -> None:
        rec_dir = self.formal_dir / "receipts"
        rec_dir.mkdir()
        rec_file = rec_dir / "alpha.json"
        rec_file.write_text(
            json.dumps({"verified_mode": "not_state_mutating"}),
            encoding="utf-8",
        )
        prev = presenter.present_artifact_preview(rec_file, self.roots)
        assert prev is not None
        self.assertEqual(prev.artifact_metadata["category"], "proof_receipt")
        summary = prev.artifact_metadata["receipt_summary"]
        self.assertTrue(summary["valid"])
        self.assertFalse(summary["degraded"])
        self.assertEqual(summary["target_id"], "alpha")


class UnderstandProvePresenterTest(unittest.TestCase):
    """Covers `UnderstandProvePresenter`, scanning, digests, and git probe."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="up_presenter_")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.formal_dir = self.tmp / "formal"
        self.harness_dir = self.tmp / "harness"
        self.outside_dir = self.tmp / "outside"
        self.outside_dir.mkdir(parents=True)

    def test_validation_rejects_negative_bounds(self) -> None:
        with self.assertRaises(ValueError):
            presenter.UnderstandProvePresenter(max_artifacts=-1)
        with self.assertRaises(ValueError):
            presenter.UnderstandProvePresenter(max_receipts=-1)
        with self.assertRaises(ValueError):
            presenter.UnderstandProvePresenter(max_scan_depth=-1)
        with self.assertRaises(ValueError):
            presenter.UnderstandProvePresenter(max_preview_bytes=-1)

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(presenter.FORMAL_CACHE_ENV, None)
            os.environ.pop(presenter.HARNESS_CACHE_ENV, None)
            default_up = presenter.UnderstandProvePresenter(home_dir=self.tmp /
                                                            "fake_home")
            self.assertEqual(
                default_up.formal_root,
                (self.tmp / "fake_home" / ".cache" / "emu-dev-cli" /
                 "formal").resolve(),
            )
            self.assertEqual(
                default_up.harness_root,
                (self.tmp / "fake_home" / ".cache" / "emu-dev-cli" /
                 "harness").resolve(),
            )

    def test_present_artifact_http_response_all_status_codes(self) -> None:
        self.formal_dir.mkdir(parents=True)
        svg = self.formal_dir / "diag.svg"
        svg.write_text("<svg/>", encoding="utf-8")
        roots = (self.formal_dir,)

        code_400, body_400 = presenter.present_artifact_http_response(
            None, roots)
        self.assertEqual(code_400, 400)
        self.assertIn("Missing path", body_400["error"])

        code_403, body_403 = presenter.present_artifact_http_response(
            str(self.outside_dir / "x.svg"), roots, outside_hint="Hint here.")
        self.assertEqual(code_403, 403)
        self.assertIn(str(self.formal_dir), body_403["error"])
        self.assertIn("Hint here.", body_403["error"])

        code_404, body_404 = presenter.present_artifact_http_response(
            str(self.formal_dir / "missing.svg"), roots)
        self.assertEqual(code_404, 404)
        self.assertIn("does not exist", body_404["error"])

        real_open = Path.open

        def _fail_open(path_obj: Path, *args, **kwargs):
            if path_obj == svg:
                raise OSError("disk error")
            return real_open(path_obj, *args, **kwargs)

        with mock.patch.object(Path,
                               "open",
                               autospec=True,
                               side_effect=_fail_open):
            code_500, body_500 = presenter.present_artifact_http_response(
                str(svg), roots)
            self.assertEqual(code_500, 500)
            self.assertIn("disk error", body_500["error"])

        code_200, body_200 = presenter.present_artifact_http_response(
            str(svg), roots)
        self.assertEqual(code_200, 200)
        self.assertEqual(body_200["preview_kind"], "svg")
        self.assertEqual(body_200["default_mode"], "rendered")
        self.assertFalse(body_200["truncated"])

    def test_present_understand_prove_http_response_filters_and_repo(
            self) -> None:
        self.formal_dir.mkdir(parents=True)
        run_a = self.formal_dir / "alpha"
        run_b = self.formal_dir / "beta"
        run_a.mkdir()
        run_b.mkdir()
        (run_a / "a.svg").write_text("<svg/>", encoding="utf-8")
        (run_b / "b.svg").write_text("<svg/>", encoding="utf-8")
        ws = self.tmp / "ws"
        ws.mkdir()

        st_403, err = presenter.present_understand_prove_http_response(
            {"repo": [str(self.outside_dir)]},
            (ws,),
            formal_root=self.formal_dir,
            harness_root=self.harness_dir,
        )
        self.assertEqual(st_403, 403)
        self.assertIn("outside allowed workspaces", err["error"])

        fake_git = FakeProcessRunner()
        fake_git.queue_response(returncode=0, stdout="deadbeef12345678\n")
        fake_git.queue_response(returncode=0, stdout="feat: test\n")
        st_200, data = presenter.present_understand_prove_http_response(
            {
                "repo": [str(ws)],
                "target": ["alpha"],
                "digests": ["1"]
            },
            (ws,),
            formal_root=self.formal_dir,
            harness_root=self.harness_dir,
            process_runner=fake_git,
        )
        self.assertEqual(st_200, 200)
        self.assertTrue(data["git_context"]["available"])
        self.assertEqual(data["summary"]["artifact_count"], 1)
        self.assertEqual(data["artifacts"][0]["filename"], "a.svg")
        self.assertTrue(data["artifacts"][0]["sha256_prefix"])

    def test_empty_roots_returns_clean_empty_payload(self) -> None:
        up = presenter.UnderstandProvePresenter(
            formal_root=self.formal_dir,
            harness_root=self.harness_dir,
        )
        self.assertEqual(up.formal_root, self.formal_dir.resolve())
        self.assertEqual(up.harness_root, self.harness_dir.resolve())
        self.assertIn(self.formal_dir.resolve(), up.allowed_roots)
        payload = up.build_payload()
        self.assertEqual(payload["status"], "empty")
        self.assertEqual(payload["summary"]["receipt_count"], 0)
        self.assertEqual(payload["summary"]["artifact_count"], 0)
        self.assertEqual(payload["receipts"], [])
        self.assertEqual(payload["artifacts"], [])
        self.assertEqual(payload["statecharts"], [])
        self.assertFalse(payload["git_context"]["available"])
        self.assertGreaterEqual(len(payload["actions"]), 3)

    def test_scans_receipts_statecharts_specs_and_skips_sessions(self) -> None:
        self.formal_dir.mkdir(parents=True)
        self.harness_dir.mkdir(parents=True)
        # Harness session logs must be skipped as non-formal telemetry.
        sessions_dir = self.harness_dir / "sessions"
        sessions_dir.mkdir()
        (sessions_dir / "conv1.json").write_text("{}", encoding="utf-8")

        run_dir = self.formal_dir / "deadbeef"
        run_dir.mkdir()
        svg = run_dir / "state_graph.svg"
        svg.write_text("<svg></svg>", encoding="utf-8")
        html = run_dir / "chart.html"
        html.write_text("<p>Statechart</p>", encoding="utf-8")
        (run_dir / "Model.tla").write_text("---- MODULE M ----",
                                           encoding="utf-8")
        (run_dir / "Proof.lean").write_text("theorem t : True := trivial",
                                            encoding="utf-8")
        (run_dir / "Check.smt2").write_text("(check-sat)", encoding="utf-8")
        (run_dir / "skip.bin").write_bytes(b"\x00\x01")
        # Deep directory past max_scan_depth should be pruned.
        deep = run_dir / "a" / "b" / "c" / "d" / "e"
        deep.mkdir(parents=True)
        (deep / "too_deep.svg").write_text("<svg/>", encoding="utf-8")

        authoring_dir = self.formal_dir / "receipts"
        authoring_dir.mkdir()
        (authoring_dir / "abc_tlc.json").write_text(
            json.dumps({
                "verified_mode": "state_transition_proof",
                "commit_sha": "deadbeef0123456789abcdef0123456789abcdef",
                "engine": "tlc",
                "stateful_files": ["foo.py"],
                "in_your_own_words": "Verified lock ordering.",
            }),
            encoding="utf-8",
        )

        swarm_dir = self.harness_dir / "review-swarm" / "cl_123"
        swarm_dir.mkdir(parents=True)
        (swarm_dir / "formal_proof_receipt.json").write_text(
            json.dumps({
                "verified_mode": "inconclusive_boundary",
                "commit_sha": "cafebabe",
                "patch_id": "pid123",
                "engines": ["lean", "z3"],
                "degraded_reason": "timeout on kernel check",
                "stateful_files": ["bar.cc", "baz.cc"],
            }),
            encoding="utf-8",
        )
        (swarm_dir / "review_swarm_report.md").write_text("# Report",
                                                          encoding="utf-8")

        outside_secret = self.outside_dir / "leak.svg"
        outside_secret.write_text("<svg>secret</svg>", encoding="utf-8")
        escaped_link = _try_symlink(run_dir / "escaped.svg", outside_secret)

        fake_git = FakeProcessRunner()
        fake_git.queue_response(
            returncode=0,
            stdout="deadbeef0123456789abcdef0123456789abcdef\n",
        )
        fake_git.queue_response(
            returncode=0,
            stdout="fix(core): Test subject\n",
        )

        repo_dir = self.tmp / "repo"
        repo_dir.mkdir()
        extra_dir = self.tmp / "extra"
        extra_dir.mkdir()
        (extra_dir / "extra.md").write_text("# Extra", encoding="utf-8")

        up = presenter.UnderstandProvePresenter(
            formal_root=self.formal_dir,
            harness_root=self.harness_dir,
            extra_roots=[extra_dir],
            process_runner=fake_git,
        )
        payload = up.build_payload(repo_dir=repo_dir, include_digests=True)
        self.assertEqual(payload["status"], "degraded")
        self.assertEqual(payload["summary"]["receipt_count"], 2)
        self.assertEqual(payload["summary"]["degraded_count"], 1)
        self.assertEqual(payload["summary"]["spec_count"], 3)
        self.assertGreaterEqual(payload["summary"]["statechart_count"], 1)
        self.assertTrue(payload["git_context"]["available"])
        self.assertEqual(payload["git_context"]["short_sha"], "deadbeef0123")
        self.assertEqual(payload["git_context"]["subject"],
                         "fix(core): Test subject")
        self.assertTrue(
            all("conv1.json" not in a["filename"]
                for a in payload["artifacts"]))
        self.assertTrue(
            all("too_deep.svg" not in a["filename"]
                for a in payload["artifacts"]))
        self.assertTrue(
            all("skip.bin" not in a["filename"] for a in payload["artifacts"]))
        self.assertTrue(all(a["sha256_prefix"] for a in payload["artifacts"]))
        if escaped_link:
            self.assertGreaterEqual(payload["summary"]["skipped_outside_roots"],
                                    1)
            self.assertTrue(
                all("escaped.svg" not in a["filename"]
                    for a in payload["artifacts"]))
        head_matches = [r for r in payload["receipts"] if r["matches_head"]]
        self.assertEqual(len(head_matches), 1)

        # Target-ID filtering narrows to cl_123 only.
        filtered = up.build_payload(target_id="cl_123")
        self.assertEqual(filtered["summary"]["receipt_count"], 1)
        self.assertEqual(filtered["receipts"][0]["target_id"], "cl_123")

        # preview_artifact proxy uses presenter roots.
        prev = up.preview_artifact(svg)
        assert prev is not None
        self.assertEqual(prev.preview_kind, "svg")

    def test_status_variants_and_caps(self) -> None:
        self.formal_dir.mkdir(parents=True)
        (self.formal_dir / "a.svg").write_text("<svg/>", encoding="utf-8")
        (self.formal_dir / "b.svg").write_text("<svg/>", encoding="utf-8")
        up_art = presenter.UnderstandProvePresenter(
            formal_root=self.formal_dir,
            harness_root=self.harness_dir,
            max_artifacts=1,
            max_receipts=1,
        )
        p1 = up_art.build_payload()
        self.assertEqual(p1["status"], "artifacts_only")
        self.assertTrue(p1["summary"]["truncated_listing"])
        self.assertEqual(len(p1["artifacts"]), 1)

        # Without repo/HEAD context, valid cached receipts fail closed as stale.
        (self.formal_dir / "formal_proof_receipt.json").write_text(
            json.dumps({
                "verified_mode": "equivalence_proof",
                "commit_sha": "01234567abcdef",
                "engines": "z3",
            }),
            encoding="utf-8",
        )
        up_ver = presenter.UnderstandProvePresenter(
            formal_root=self.formal_dir, harness_root=self.harness_dir)
        p2 = up_ver.build_payload()
        self.assertEqual(p2["status"], "stale")
        self.assertEqual(p2["summary"]["matching_head_count"], 0)
        self.assertFalse(p2["receipts"][0]["matches_head"])

        # Mismatched HEAD stays stale; matching HEAD transitions to verified.
        repo_dir = self.tmp / "status_repo"
        repo_dir.mkdir()
        miss_git = FakeProcessRunner()
        miss_git.queue_response(returncode=0, stdout="deadbeef01234567\n")
        miss_git.queue_response(returncode=0, stdout="other commit\n")
        p_miss = presenter.UnderstandProvePresenter(
            formal_root=self.formal_dir,
            harness_root=self.harness_dir,
            process_runner=miss_git,
        ).build_payload(repo_dir=repo_dir)
        self.assertEqual(p_miss["status"], "stale")
        self.assertEqual(p_miss["summary"]["matching_head_count"], 0)
        self.assertFalse(p_miss["receipts"][0]["matches_head"])

        hit_git = FakeProcessRunner()
        hit_git.queue_response(returncode=0, stdout="01234567abcdef9999\n")
        hit_git.queue_response(returncode=0, stdout="matching commit\n")
        p_hit = presenter.UnderstandProvePresenter(
            formal_root=self.formal_dir,
            harness_root=self.harness_dir,
            process_runner=hit_git,
        ).build_payload(repo_dir=repo_dir)
        self.assertEqual(p_hit["status"], "verified")
        self.assertEqual(p_hit["summary"]["matching_head_count"], 1)
        self.assertTrue(p_hit["receipts"][0]["matches_head"])

        # Truncated / malformed receipts handled safely.
        (self.formal_dir / "receipts").mkdir()
        (self.formal_dir / "receipts" / "huge.json").write_text(
            '{"verified_mode": "' + ("x" * 200) + '"}', encoding="utf-8")
        up_tiny = presenter.UnderstandProvePresenter(
            formal_root=self.formal_dir,
            harness_root=self.harness_dir,
            max_preview_bytes=20,
            max_receipts=1,
        )
        p3 = up_tiny.build_payload()
        self.assertEqual(len(p3["receipts"]), 1)
        big_reason = p3["receipts"][0]["degraded_reason"]
        self.assertIn("exceeding limit of 20 bytes", big_reason)
        self.assertIn("bytes", big_reason)

        # Uncapped status & degraded_count must NOT be masked by max_receipts.
        cap_formal = self.tmp / "cap_formal"
        (cap_formal / "r_old").mkdir(parents=True)
        (cap_formal / "r_new").mkdir(parents=True)
        old_rec = cap_formal / "r_old" / "formal_proof_receipt.json"
        new_rec = cap_formal / "r_new" / "formal_proof_receipt.json"
        old_rec.write_text(
            json.dumps({"verified_mode": "failed_counterexample"}),
            encoding="utf-8",
        )
        new_rec.write_text(
            json.dumps({"verified_mode": "state_transition_proof"}),
            encoding="utf-8",
        )
        os.utime(old_rec, (1_700_000_000, 1_700_000_000))
        os.utime(new_rec, (1_700_000_500, 1_700_000_500))
        p_capped = presenter.UnderstandProvePresenter(
            formal_root=cap_formal,
            harness_root=self.harness_dir,
            max_receipts=1,
        ).build_payload()
        self.assertEqual(p_capped["status"], "degraded")
        self.assertEqual(p_capped["summary"]["receipt_count"], 1)
        self.assertEqual(p_capped["summary"]["total_receipt_count"], 2)
        self.assertEqual(p_capped["summary"]["degraded_count"], 1)
        self.assertTrue(p_capped["summary"]["truncated_listing"])

        # Zero cap on a non-empty root still reports actual status, not "empty".
        p_zero = presenter.UnderstandProvePresenter(
            formal_root=cap_formal,
            harness_root=self.harness_dir,
            max_receipts=0,
            max_artifacts=0,
        ).build_payload()
        self.assertEqual(p_zero["status"], "degraded")
        self.assertEqual(p_zero["receipts"], [])
        self.assertEqual(p_zero["artifacts"], [])
        self.assertEqual(p_zero["summary"]["total_receipt_count"], 2)
        self.assertEqual(p_zero["summary"]["total_artifact_count"], 2)
        self.assertTrue(p_zero["summary"]["truncated_listing"])

        # OSError during second git command and timed_out flags handled cleanly.
        self.assertEqual(
            presenter._owning_root_rel(self.outside_dir / "x",
                                       (("formal", self.formal_dir),), "fb",
                                       ("x",)),
            ("fb", ("x",)),
        )

    def test_git_probe_error_paths_and_convenience_wrapper(self) -> None:
        # Missing repo directory returns available=False.
        up_missing = presenter.UnderstandProvePresenter(
            formal_root=self.formal_dir,
            harness_root=self.harness_dir,
            process_runner=FakeProcessRunner(),
        )
        ctx = up_missing.probe_git_context(self.tmp / "nonexistent")
        self.assertFalse(ctx["available"])
        self.assertIn("not a directory", ctx["error"])

        # Non-zero git rev-parse returns available=False.
        repo = self.tmp / "r"
        repo.mkdir()
        fail_runner = FakeProcessRunner()
        fail_runner.queue_response(returncode=128, stderr="not a git repo")
        up_fail = presenter.UnderstandProvePresenter(
            formal_root=self.formal_dir,
            harness_root=self.harness_dir,
            process_runner=fail_runner,
        )
        ctx_fail = up_fail.probe_git_context(repo)
        self.assertFalse(ctx_fail["available"])
        self.assertIn("not a git repo", ctx_fail["error"])

        # OSError during ProcessRunner returns available=False.
        up_err = presenter.UnderstandProvePresenter(
            formal_root=self.formal_dir,
            harness_root=self.harness_dir,
            process_runner=_FakeRunnerRaises(),
        )
        ctx_err = up_err.probe_git_context(repo)
        self.assertFalse(ctx_err["available"])
        self.assertIn("boom", ctx_err["error"])
        self.assertIn("git rev-parse HEAD failed", ctx_err["error"])
        self.assertIn(str(repo), ctx_err["error"])

        # Non-zero subject log still returns head SHA gracefully.
        partial_runner = FakeProcessRunner()
        partial_runner.queue_response(returncode=0, stdout="1234567890abcdef\n")
        partial_runner.queue_response(returncode=1, stdout="", stderr="err")
        up_partial = presenter.UnderstandProvePresenter(
            formal_root=self.formal_dir,
            harness_root=self.harness_dir,
            process_runner=partial_runner,
        )
        ctx_partial = up_partial.probe_git_context(repo)
        self.assertTrue(ctx_partial["available"])
        self.assertEqual(ctx_partial["subject"], "")

        # Empty rev-parse stdout returns available=False.
        empty_runner = FakeProcessRunner()
        empty_runner.queue_response(returncode=0, stdout="  \n")
        ctx_empty = presenter.UnderstandProvePresenter(
            formal_root=self.formal_dir,
            harness_root=self.harness_dir,
            process_runner=empty_runner,
        ).probe_git_context(repo)
        self.assertFalse(ctx_empty["available"])

        # Timed-out rev-parse and OSError/timed-out git log degrade gracefully.
        to_runner = FakeProcessRunner()
        to_runner.queue_response(returncode=0, stdout="", timed_out=True)
        ctx_to = presenter.UnderstandProvePresenter(
            formal_root=self.formal_dir,
            harness_root=self.harness_dir,
            process_runner=to_runner,
        ).probe_git_context(repo)
        self.assertFalse(ctx_to["available"])
        self.assertIn("timed out after", ctx_to["error"])
        self.assertIn(str(repo), ctx_to["error"])

        subj_to = FakeProcessRunner()
        subj_to.queue_response(returncode=0, stdout="abcdef1234567890\n")
        subj_to.queue_response(returncode=0, stdout="ignored", timed_out=True)
        ctx_sto = presenter.UnderstandProvePresenter(
            formal_root=self.formal_dir,
            harness_root=self.harness_dir,
            process_runner=subj_to,
        ).probe_git_context(repo)
        self.assertTrue(ctx_sto["available"])
        self.assertEqual(ctx_sto["subject"], "")

        ctx_log_err = presenter.UnderstandProvePresenter(
            formal_root=self.formal_dir,
            harness_root=self.harness_dir,
            process_runner=_FakeRunnerRaisesOnSecondCall("abcdef1234567890"),
        ).probe_git_context(repo)
        self.assertTrue(ctx_log_err["available"])
        self.assertEqual(ctx_log_err["subject"], "")

        # Lazy default SubprocessRunner instantiation executes cleanly if patched.
        with mock.patch.object(up_preview,
                               "SubprocessRunner",
                               return_value=fail_runner):
            fail_runner.queue_response(returncode=1, stderr="bad")
            res = presenter.build_understand_prove_payload(
                formal_root=self.formal_dir,
                harness_root=self.harness_dir,
                repo_dir=repo,
            )
            self.assertFalse(res["git_context"]["available"])

    def test_try_parse_receipt_and_digest_oserror_paths(self) -> None:
        self.formal_dir.mkdir(parents=True)
        bad_rec = self.formal_dir / "formal_proof_receipt.json"
        bad_rec.write_text("{bad", encoding="utf-8")
        info = up_preview.try_parse_receipt(
            bad_rec,
            (self.formal_dir,),
            root_label="formal",
            target_id="formal",
            head_sha="",
            max_bytes=1024,
            mtime_iso="2026-01-01T00:00:00Z",
        )
        self.assertFalse(info["valid"])
        self.assertEqual(info["status_badge"], "INVALID")

        info_miss = up_preview.try_parse_receipt(
            self.formal_dir / "missing.json",
            (self.formal_dir,),
            root_label="formal",
            target_id="formal",
            head_sha="",
            max_bytes=1024,
            mtime_iso="",
        )
        self.assertFalse(info_miss["valid"])

        info_out = up_preview.try_parse_receipt(
            self.outside_dir / "x.json",
            (self.formal_dir,),
            root_label="formal",
            target_id="formal",
            head_sha="",
            max_bytes=1024,
            mtime_iso="",
        )
        self.assertFalse(info_out["valid"])

        # Non-dict JSON inside receipts/*.json
        list_rec = self.formal_dir / "arr.json"
        list_rec.write_text("[]", encoding="utf-8")
        info_arr = up_preview.try_parse_receipt(
            list_rec,
            (self.formal_dir,),
            root_label="formal",
            target_id="formal",
            head_sha="",
            max_bytes=1024,
            mtime_iso="",
        )
        self.assertFalse(info_arr["valid"])
        self.assertIn("got list", info_arr["degraded_reason"])

        self.assertEqual(
            up_preview.compute_bounded_sha256_prefix(
                self.formal_dir / "does_not_exist", 64),
            "",
        )

    def test_scan_skips_vanishing_stat_and_non_file_entries(self) -> None:
        self.formal_dir.mkdir(parents=True)
        keep = self.formal_dir / "keep.svg"
        keep.write_text("<svg/>", encoding="utf-8")
        vanish = self.formal_dir / "vanish.svg"
        vanish.write_text("<svg/>", encoding="utf-8")
        non_file = self.formal_dir / "ghost.svg"
        non_file.write_text("<svg/>", encoding="utf-8")

        real_stat = Path.stat
        real_is_file = Path.is_file

        def _scoped_stat(path_obj: Path, *args, **kwargs):
            if path_obj == vanish:
                raise OSError("vanished during scan")
            return real_stat(path_obj, *args, **kwargs)

        def _scoped_is_file(path_obj: Path):
            if path_obj == non_file:
                return False
            return real_is_file(path_obj)

        with (
                mock.patch.object(Path,
                                  "stat",
                                  autospec=True,
                                  side_effect=_scoped_stat),
                mock.patch.object(Path,
                                  "is_file",
                                  autospec=True,
                                  side_effect=_scoped_is_file),
        ):
            payload = presenter.UnderstandProvePresenter(
                formal_root=self.formal_dir,
                harness_root=self.harness_dir,
            ).build_payload()
        names = [a["filename"] for a in payload["artifacts"]]
        self.assertEqual(names, ["keep.svg"])

    def test_symlink_aliases_preserve_receipt_and_target_metadata(self) -> None:
        self.formal_dir.mkdir(parents=True)
        chart = self.formal_dir / "z_chart.svg"
        chart.write_text("<svg/>", encoding="utf-8")
        raw_bin = self.formal_dir / "raw.bin"
        raw_bin.write_bytes(b"\x00\x01")
        z_dir = self.formal_dir / "z_run"
        z_dir.mkdir()
        rec_target = z_dir / "formal_proof_receipt.json"
        rec_target.write_text(
            json.dumps({"verified_mode": "state_transition_proof"}),
            encoding="utf-8",
        )
        same_dir_rec = self.formal_dir / "formal_proof_receipt.json"
        same_dir_rec.write_text(
            json.dumps({"verified_mode": "equivalence_proof"}),
            encoding="utf-8",
        )
        a_dir = self.formal_dir / "a_links"
        a_dir.mkdir()
        same_alias = self.formal_dir / "a_alias.json"
        cross_alias = a_dir / "alias.json"
        svg_alias = a_dir / "alias.txt"
        bin_alias = a_dir / "alias.md"
        dir_link = self.formal_dir / "ext_dir"
        try:
            same_alias.symlink_to(same_dir_rec)
            cross_alias.symlink_to(rec_target)
            svg_alias.symlink_to(chart)
            bin_alias.symlink_to(raw_bin)
            dir_link.symlink_to(self.outside_dir)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlinks unsupported: {exc}")
        (self.outside_dir / "secret.svg").write_text("<svg/>", encoding="utf-8")

        payload = presenter.UnderstandProvePresenter(
            formal_root=self.formal_dir,
            harness_root=self.harness_dir,
        ).build_payload()
        self.assertEqual(payload["status"], "stale")
        self.assertEqual(payload["summary"]["receipt_count"], 2)
        svg_arts = [a for a in payload["artifacts"] if a["extension"] == ".svg"]
        self.assertEqual(len(svg_arts), 1)
        self.assertEqual(svg_arts[0]["filename"], "z_chart.svg")
        self.assertEqual(svg_arts[0]["preview_kind"], "svg")
        self.assertTrue(svg_arts[0]["renderable"])
        self.assertTrue(
            all(a["filename"] != "raw.bin" for a in payload["artifacts"]))


class UnderstandProveTabHtmlAndPolicyTest(unittest.TestCase):
    """Verifies pure zero-IO tab injector, idempotence, and layer policy."""

    def test_inject_understand_prove_tab_dom_order_and_idempotence(
            self) -> None:
        # Mirror server preload inlining (`<script>` inside `<head>`).
        preloaded = _FAKE_HARNESS_HTML.replace(
            '<script src="/preload.js"></script>',
            "<script>\n(function(){ /* preload */ })();\n</script>",
        )
        injected = up_tab.inject_understand_prove_tab(preloaded)
        self.assertIn("Understand &amp; Prove", injected)
        self.assertIn('id="tab-understand-prove"', injected)
        self.assertIn('<iframe id="up-preview-frame" sandbox=""', injected)
        self.assertIn('STALE', injected)
        self.assertIn('matches_head', injected)
        self.assertIn('NO HEAD', injected)
        self.assertIn("upCurrentRawContent", injected)
        self.assertIn("copyUpPreviewRaw", injected)
        self.assertIn("/api/understand-prove", injected)
        self.assertIn("/api/artifact", injected)
        self.assertNotIn("URL.createObjectURL", injected)
        # Tab pane and script must live inside <body>, NEVER inside <head>.
        idx_head_close = injected.index("</head>")
        idx_body = injected.index("<body>")
        idx_swarm = injected.index('id="tab-swarm"')
        idx_up = injected.index('id="tab-understand-prove"')
        idx_js = injected.index("function previewFormalArtifact")
        idx_body_close = injected.index("</body>")
        self.assertLess(idx_head_close, idx_body)
        self.assertLess(idx_body, idx_swarm)
        self.assertLess(idx_swarm, idx_up)
        self.assertLess(idx_up, idx_js)
        self.assertLess(idx_js, idx_body_close)
        # Every declared UNDERSTAND_PROVE_ACTIONS entry gets a matching button.
        for action in up_types.UNDERSTAND_PROVE_ACTIONS:
            self.assertIn(f'data-action-id="{action["id"]}"', injected)
        # Idempotent on repeated calls.
        self.assertEqual(up_tab.inject_understand_prove_tab(injected), injected)
        # Fragment without </head> still receives CSS inside <style> safely.
        frag = "<style>a{}</style><div>body</div>"
        self.assertIn(".up-pill", up_tab.inject_understand_prove_tab(frag))
        # Safe pass-through on arbitrary HTML lacking markers.
        plain = "<html><body>plain</body></html>"
        self.assertEqual(up_tab.inject_understand_prove_tab(plain), plain)

    def test_layer3_policy_and_zero_io_ratchet(self) -> None:
        repo_root = Path(__file__).absolute().parents[2]
        types_rel = "src/lib/formal/understand_prove_types.py"
        tab_rel = "src/lib/formal/understand_prove_tab.py"
        prev_rel = "src/lib/formal/understand_prove_preview.py"
        pres_rel = "src/lib/formal/understand_prove_presenter.py"
        types_src = (repo_root / types_rel).read_text(encoding="utf-8")
        tab_src = (repo_root / tab_rel).read_text(encoding="utf-8")
        prev_src = (repo_root / prev_rel).read_text(encoding="utf-8")
        pres_src = (repo_root / pres_rel).read_text(encoding="utf-8")
        self.assertEqual(validate_pure_zero_io_module(types_src, types_rel), [])
        self.assertEqual(validate_pure_zero_io_module(tab_src, tab_rel), [])
        resolver = ap.CanonicalModuleResolver(
            frozenset({types_rel, tab_rel, prev_rel, pres_rel}))
        reps = {
            rel: ap.analyze_python_source(src, rel_path=rel, resolver=resolver)
            for rel, src in (
                (types_rel, types_src),
                (tab_rel, tab_src),
                (prev_rel, prev_src),
                (pres_rel, pres_src),
            )
        }
        for rel, rep in reps.items():
            self.assertEqual(rep.subprocess_lines, (), rel)
            self.assertEqual(rep.sys_path_lines, (), rel)
            self.assertEqual(rep.exit_lines, (), rel)
            self.assertEqual(rep.dynamic_import_lines, (), rel)
            self.assertLessEqual(rep.line_count, 480, rel)
        from dataclasses import replace as dc_replace
        l2_pol = next(
            p for p in ap.LAYER_IMPORT_POLICIES if p.policy_id == "layer2_lib")
        formal_pol = next(p for p in ap.LAYER_IMPORT_POLICIES
                          if p.policy_id == "layer3_formal")
        errs = validate_layer_imports(
            reps,
            (dc_replace(l2_pol, min_matched_files=0), formal_pol),
            sys.stdlib_module_names,
        )
        self.assertEqual(errs, [], "\n".join(errs))


if __name__ == "__main__":
    unittest.main()
