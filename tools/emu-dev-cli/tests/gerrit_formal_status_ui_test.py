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
"""Unit tests for formal receipt hydration, CSP previews, and Intangibles UI."""

from __future__ import annotations

from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch
import urllib.request

from commands.gerrit.ai_analysis import (
    _extract_analysis_json_from_text,
    build_ai_analysis_prompt,
    is_ready_ai_analysis_entry,
    normalize_ai_analysis_payload,
    normalize_persisted_ai_analysis_entry,
)
from commands.gerrit.ai_analysis_schema import EXPECTED_ANALYSIS_KEYS
from commands.gerrit.handlers.ui_handler import (
    PUBLIC_GET_ROUTES,
    make_gerrit_ui_handler,
    render_static_gerrit_ui_html,
)
from commands.gerrit.handlers.ui_request_helpers import (
    MAX_SWARM_REVISION_QUERY_ENTRIES,
    parse_swarm_revisions_query,
)
from commands.gerrit.services.diff_parser import get_gerrit_ui_template_path
from commands.gerrit.services.queue_service import enrich_change_for_ui
from commands.gerrit.services.ui_assets import (
    ASSET_ROUTE_PREVIEW_SANDBOX_JS,
    list_gerrit_ui_js_paths,
    load_gerrit_ui_preview_sandbox_js,
)
from commands.gerrit.ui_server import GerritUIService
from commands.harness.formal_receipt_status import (
    FORMAL_PROOF_RECEIPT_FILENAME,
    MAX_FORMAL_RECEIPT_BYTES,
    attach_formal_receipt_fields,
    build_receipt_only_swarm_status,
    has_usable_revision_slug,
    is_contained_dir,
    is_hex_revision_slug,
    load_matching_formal_proof_receipt,
    normalize_formal_proof_receipt,
    receipt_matches_revision,
)
from commands.harness.review_history import METRICS_REPORT_FILENAME
from commands.harness.review_swarm_status import (
    GERRIT_REVIEW_PAYLOAD_FILENAME,
    SWARM_STATUS_FILENAME,
    read_cl_swarm_status,
    resolve_swarm_dir_for_cl,
    write_completed_swarm_status,
    write_initial_swarm_status,
)
from commands.harness.review_targets import sanitize_target_id
from core.actor_policy import ActorKind, ActorPolicy
from install.plugin_bundle_stamp import WATCHED_CLI_SRC_RELPATHS
from testlib.node_runner import resolve_node_bin

_UNICODE_TAG = "测试_🚀_é"
_FULL_SHA_1 = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
_FULL_SHA_2 = "f0e1d2c3b4a5968778695a4b3c2d1e0f98765432"
_PATCH_ID_1 = "11223344556677889900aabbccddeeff00112233"


def _make_fake_change(cl_number: int, revision: str) -> dict[str, object]:
    return {
        "_number": cl_number,
        "subject": "fix(state): Guard transition",
        "project": "platform/hardware/google/aemu",
        "branch": "studio-main",
        "status": "NEW",
        "owner": {
            "name": "Dev",
            "email": "dev@google.com",
        },
        "current_revision": revision,
        "current_revision_number": 2,
        "revisions": {
            revision: {
                "_number": 2,
                "commit": {
                    "subject": "fix(state): Guard transition",
                    "parents": [],
                },
                "files": {},
            }
        },
        "labels": {},
        "reviewers": {},
        "updated": "2026-11-22 10:00:00.000000000",
        "created": "2026-11-22 09:00:00.000000000",
    }


def _make_ui_service(
    root: Path | None = None,
    *,
    viewer: str = "dev@google.com",
) -> GerritUIService:
    with patch.object(
            GerritUIService, "_detect_auth_email", return_value=viewer):
        svc = GerritUIService(
            default_viewer=viewer,
            actor_policy=ActorPolicy.for_testing(
                actor_kind=ActorKind.AUTONOMOUS_AGENT),
        )
    if root is not None:
        cache_dir = root / "local_ai"
        shared_dir = root / "shared"
        cache_dir.mkdir(parents=True, exist_ok=True)
        (shared_dir / "ai_analysis").mkdir(parents=True, exist_ok=True)
        setattr(svc, "_ai_analysis_cache_dir", cache_dir)
        setattr(svc, "_shared_gerrit_dir", shared_dir)
    return svc


def _run_polygerrit_vm(
    test_case: unittest.TestCase,
    html: str,
    assertions_js: str,
) -> str:
    node_bin = resolve_node_bin(test_case, fail_under_bazel=True)
    if not node_bin:
        test_case.skipTest("Node binary unavailable outside Bazel sandbox")
    scripts = re.findall(
        r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>",
        html,
        flags=re.S,
    )
    test_case.assertTrue(scripts, "Expected inline <script> block in HTML")
    js_body = scripts[-1].replace("__GERRIT_UI_BOOTSTRAP_JSON__", "{}")
    for boot_call in (
            "loadSidebarLayoutPrefs();",
            "initWorkspaceSplitter();",
            "initDiffCodeSelectionListeners();",
            "initPgFileListRangeDragListeners();",
            "initPgDashboardRangeDragListeners();",
            "initImagePanListeners();",
            "initApp();",
    ):
        js_body = js_body.replace(boot_call, f"// {boot_call}")
    preamble = (
        'const assert = require("node:assert/strict");\n'
        "function makeMockEl(id) {\n"
        "  const attrs = {}, classes = new Set();\n"
        "  return {\n"
        '    id, tagName: "DIV", className: "", innerHTML: "", textContent: "", value: "",\n'
        '    style: { display: "", height: "" }, insertedAfter: null, removed: false,\n'
        "    insertedHtml: [], outerHTML: \"\", nextElementSibling: null,\n"
        "    classList: {\n"
        "      add(...cs) { cs.forEach(c => classes.add(c)); },\n"
        "      remove(...cs) { cs.forEach(c => classes.delete(c)); },\n"
        "      toggle(c, f) { const n = f === undefined ? !classes.has(c) : !!f;"
        " if (n) classes.add(c); else classes.delete(c); return n; },\n"
        "      contains(c) { return classes.has(c); },\n"
        "    },\n"
        "    setAttribute(k, v) { attrs[k] = String(v); },\n"
        '    getAttribute(k) { return attrs[k] || ""; },\n'
        "    insertAdjacentElement(_pos, el) { this.insertedAfter = el; return el; },\n"
        "    insertAdjacentHTML(pos, htmlStr) {\n"
        "      this.insertedHtml.push({ pos, html: htmlStr });\n"
        '      if (pos === "beforeend") this.innerHTML += htmlStr;\n'
        "    },\n"
        "    remove() { this.removed = true; delete rawDomMap[this.id]; },\n"
        "    scrollIntoView() {}, focus() {}, setSelectionRange() {},\n"
        "    querySelector() { return null; },\n"
        "    querySelectorAll() { return []; },\n"
        "  };\n"
        "}\n"
        "const rawDomMap = {};\n"
        "const domMap = new Proxy(rawDomMap, {\n"
        "  get(t, p) {\n"
        '    if (typeof p !== "string") return undefined;\n'
        "    if (!t[p]) t[p] = makeMockEl(p);\n"
        "    return t[p];\n"
        "  },\n"
        "});\n"
        "let strictDomLookup = false;\n"
        'window.location = { search: "", href: "http://127.0.0.1:8080/", pathname: "/" };\n'
        "window.localStorage = { getItem() { return null; }, setItem() {} };\n"
        "document.documentElement = { setAttribute() {}, clientWidth: 1440, clientHeight: 900 };\n"
        "document.createElement = (tag) => Object.assign(makeMockEl(''), { tagName: tag.toUpperCase() });\n"
        "document.getElementById = (id) => strictDomLookup ? (rawDomMap[id] || null) : (domMap[id] || null);\n"
        "document.querySelector = () => null;\n"
        "document.querySelectorAll = () => [];\n"
    )
    vm_runner = (
        'const fs = require("node:fs"), vm = require("node:vm");\n'
        'vm.runInNewContext(fs.readFileSync(process.argv[2], "utf8"), {\n'
        "  require, console, setTimeout, clearTimeout, setInterval: () => 1,\n"
        "  clearInterval: () => {}, URL, URLSearchParams, TextEncoder,\n"
        "  window: { addEventListener() {}, innerWidth: 1440, innerHeight: 900 },\n"
        "  document: { getElementById() { return null; }, addEventListener() {} },\n"
        "  navigator: { clipboard: { writeText: async () => {} } },\n"
        "});\n"
    )
    with tempfile.TemporaryDirectory() as tmp_dir:
        js_path = Path(tmp_dir) / "harness.js"
        runner_path = Path(tmp_dir) / "run.js"
        js_path.write_text(preamble + js_body + "\n" + assertions_js,
                           encoding="utf-8")
        runner_path.write_text(vm_runner, encoding="utf-8")
        proc = subprocess.run(
            [node_bin, str(runner_path),
             str(js_path)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=20,
        )
        test_case.assertEqual(
            proc.returncode,
            0,
            msg=f"Node VM failed:\n{proc.stderr}\n{proc.stdout}",
        )
        return proc.stdout


class AiAnalysisIntangiblesFieldsTest(unittest.TestCase):
    """Covers `in_your_own_words`, `blast_radius`, and `state_machine_delta`."""

    def test_prompt_contains_new_intangibles_schema_keys(self) -> None:
        prompt = build_ai_analysis_prompt(
            cl_id="44100001",
            patch_set=3,
            subject=f"feat: Hydrate gate {_UNICODE_TAG}",
            project="platform/hardware/google/aemu",
            commit_message=f"Add receipt loading {_UNICODE_TAG}",
            diff_files=[{
                "file": "src/foo.py",
                "additions": 2,
                "deletions": 1,
                "lines": [{
                    "text": "+state = 'ready'"
                }],
            }],
            bug_context="",
        )
        for key in (
                "in_your_own_words",
                "blast_radius",
                "state_machine_delta",
        ):
            self.assertIn(f'"{key}"', prompt)

    def test_normalize_full_payload_preserves_unicode_and_aliases(self) -> None:
        full = normalize_ai_analysis_payload({
            "scope_assessment":
                "root_cause",
            "bottom_line":
                f"Fixes race {_UNICODE_TAG}",
            "in_your_own_words":
                f"  Plain-English summary {_UNICODE_TAG}.  ",
            "underlying_problem":
                "Stale cache hit.",
            "chosen_solution":
                "Key by exact SHA.",
            "blast_radius":
                "  Touches review_swarm_status and queue_service. ",
            "state_machine_delta":
                "  Adds formal_receipt -> degraded banner. ",
            "key_tradeoffs": ["Tradeoff A", 123, None, "  "],
            "alternatives": [
                {
                    "verdict": "worth_asking",
                    "title": "Store receipt inside queue JSON",
                    "description": "Fallback alias check",
                    "pros_cons": "Bloats queue cache",
                },
                "malformed-entry",
                {
                    "title": "",
                    "how_it_works": ""
                },
            ],
        })
        self.assertEqual(
            full["in_your_own_words"],
            f"Plain-English summary {_UNICODE_TAG}.",
        )
        self.assertEqual(
            full["blast_radius"],
            "Touches review_swarm_status and queue_service.",
        )
        self.assertEqual(
            full["state_machine_delta"],
            "Adds formal_receipt -> degraded banner.",
        )
        self.assertEqual(full["key_tradeoffs"], ["Tradeoff A"])
        self.assertEqual(len(full["alternatives"]), 1)
        self.assertEqual(full["alternatives"][0]["how_it_works"],
                         "Fallback alias check")
        self.assertEqual(full["alternatives"][0]["tradeoff"],
                         "Bloats queue cache")

    def test_normalize_legacy_and_malformed_payloads(self) -> None:
        legacy = normalize_ai_analysis_payload({
            "scope_assessment": "incremental_step",
            "summary": "Legacy summary fallback",
            "underlying_problem": "Old problem",
            "chosen_solution": "Old solution",
            "key_tradeoffs": "Single string tradeoff",
        })
        self.assertEqual(legacy["bottom_line"], "Legacy summary fallback")
        self.assertEqual(legacy["in_your_own_words"], "")
        self.assertEqual(legacy["blast_radius"], "")
        self.assertEqual(legacy["state_machine_delta"], "")
        self.assertEqual(legacy["key_tradeoffs"], ["Single string tradeoff"])

        malformed = normalize_ai_analysis_payload({
            "scope_assessment": 42,
            "bottom_line": ["not", "a", "str"],
            "in_your_own_words": {
                "bad": "dict"
            },
            "underlying_problem": True,
            "chosen_solution": None,
            "blast_radius": 999,
            "state_machine_delta": ["delta"],
            "key_tradeoffs": {
                "not": "list"
            },
            "alternatives": "not-a-list",
        })
        self.assertEqual(malformed["scope_assessment"], "feature_or_refactor")
        self.assertEqual(malformed["in_your_own_words"], "")
        self.assertEqual(malformed["blast_radius"], "")
        self.assertEqual(malformed["state_machine_delta"], "")
        self.assertEqual(malformed["key_tradeoffs"], [])
        self.assertEqual(malformed["alternatives"], [])

        non_dict = normalize_ai_analysis_payload(
            "bad")  # type: ignore[arg-type]
        self.assertEqual(non_dict["in_your_own_words"], "")

    def test_extract_analysis_json_accepts_new_expected_keys(self) -> None:
        self.assertTrue(
            {"in_your_own_words", "blast_radius", "state_machine_delta"} <=
            EXPECTED_ANALYSIS_KEYS)
        for key in ("in_your_own_words", "blast_radius", "state_machine_delta"):
            fenced = f'```json\n{{"{key}": "val {_UNICODE_TAG}"}}\n```'
            parsed = _extract_analysis_json_from_text(fenced)
            self.assertEqual(parsed, {key: f"val {_UNICODE_TAG}"})
            bare = f'prefix text {{"{key}": "bare"}} suffix'
            self.assertEqual(_extract_analysis_json_from_text(bare),
                             {key: "bare"})
        self.assertIsNone(_extract_analysis_json_from_text('{"unrelated": 1}'))
        self.assertIsNone(_extract_analysis_json_from_text(""))

    def test_normalize_persisted_entry_downgrades_corrupt_ready_entry(
        self,) -> None:
        bad_non_dict = normalize_persisted_ai_analysis_entry({
            "analysis_status": "ready",
            "conversation_id": "conv-bad-1",
            "analysis": "not-a-dict",
        })
        self.assertIsNone(bad_non_dict["analysis"])
        self.assertEqual(bad_non_dict["analysis_status"], "not_analyzed")
        self.assertFalse(is_ready_ai_analysis_entry(bad_non_dict))

        bad_none = normalize_persisted_ai_analysis_entry({
            "analysis_status": "ready",
            "analysis": None,
        })
        self.assertEqual(bad_none["analysis_status"], "not_analyzed")
        self.assertFalse(is_ready_ai_analysis_entry(bad_none))

        thinking = normalize_persisted_ai_analysis_entry({
            "analysis_status": "thinking",
            "analysis": None,
        })
        self.assertEqual(thinking["analysis_status"], "thinking")

    def test_get_ai_analysis_renormalizes_pre_upgrade_cache_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            svc = _make_ui_service(root)
            legacy_cache = {
                "analysis_status": "ready",
                "conversation_id": "conv-legacy-1",
                "analyzed_by": "dev@google.com",
                "analysis": {
                    "scope_assessment": "symptom_patch",
                    "bottom_line": f"Pre-upgrade cached {_UNICODE_TAG}",
                    "underlying_problem": "Race on startup.",
                    "chosen_solution": "Wait for socket.",
                    "key_tradeoffs": ["Minimal change"],
                    "alternatives": [],
                },
            }
            (root / "local_ai" / "cl_44100001_ps_2.json").write_text(
                json.dumps(legacy_cache), encoding="utf-8")

            res = svc.get_ai_analysis(44100001, patchset=2)
            self.assertEqual(res["analysis_status"], "ready")
            self.assertEqual(res["analysis"]["in_your_own_words"], "")
            self.assertEqual(res["analysis"]["blast_radius"], "")
            self.assertEqual(res["analysis"]["state_machine_delta"], "")
            self.assertEqual(res["analysis"]["scope_label"],
                             "Patches Symptom / Workaround")

    def test_corrupt_local_cache_does_not_shadow_valid_shared_cache(
        self,) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            svc = _make_ui_service(root)
            (root / "local_ai" / "cl_44100002_ps_1.json").write_text(
                json.dumps({
                    "analysis_status": "ready",
                    "conversation_id": "conv-bad-1",
                    "analysis": "not-a-dict",
                }),
                encoding="utf-8",
            )
            (root / "shared" / "ai_analysis" /
             "cl_44100002_ps_1.json").write_text(
                 json.dumps({
                     "analysis_status": "ready",
                     "conversation_id": "conv-shared-1",
                     "analysis": {
                         "in_your_own_words": f"Shared words {_UNICODE_TAG}",
                         "blast_radius": "Only queue_service.",
                         "state_machine_delta": "None.",
                     },
                 }),
                 encoding="utf-8",
             )

            res = svc.get_ai_analysis(44100002, patchset=1)
            self.assertEqual(res["analysis_status"], "ready")
            self.assertTrue(res["shared"])
            self.assertEqual(res["conversation_id"], "conv-shared-1")
            self.assertEqual(
                res["analysis"]["in_your_own_words"],
                f"Shared words {_UNICODE_TAG}",
            )

    def test_corrupt_local_cache_alone_does_not_block_reanalysis(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            svc = _make_ui_service(root)
            (root / "local_ai" / "cl_44100009_ps_1.json").write_text(
                json.dumps({
                    "analysis_status": "ready",
                    "conversation_id": "conv-corrupt",
                    "analysis": "not-a-dict",
                }),
                encoding="utf-8",
            )

            res = svc.get_ai_analysis(44100009, patchset=1)
            self.assertEqual(res["analysis_status"], "not_analyzed")
            self.assertIsNone(res["analysis"])

            with patch.object(
                    svc.inline_qa_service,
                    "_build_ai_analysis_prompt_for_cl",
                    return_value="prompt",
            ), patch.object(
                    svc.inline_qa_service,
                    "_dispatch_code_qa_prompt",
                    return_value=(True, "conv-fresh", ""),
            ) as mock_dispatch:
                started = svc.trigger_or_cancel_ai_analysis(
                    44100009,
                    action="analyze",
                    patchset=1,
                    project="platform/hardware/google/aemu",
                    force=False,
                )
            self.assertEqual(mock_dispatch.call_count, 1)
            self.assertEqual(started["analysis_status"], "thinking")
            self.assertEqual(started["conversation_id"], "conv-fresh")

    def test_plugin_bundle_stamp_watches_extracted_modules(self) -> None:
        for expected in (
                "commands/gerrit/ai_analysis_schema.py",
                "commands/gerrit/handlers/ui_request_helpers.py",
                "commands/harness/formal_receipt_status.py",
                "commands/harness/review_swarm_status.py",
                "core/web/asset_inliner.py",
                "core/web/preview_sandbox.py",
                "core/web/preview_sandbox_client.js",
                "core/web/whatwg_sandbox_spec.json",
        ):
            self.assertIn(expected, WATCHED_CLI_SRC_RELPATHS)


class FormalReceiptStatusHydrationTest(unittest.TestCase):
    """Covers `formal_receipt_status`, `review_swarm_status`, and HTTP query."""

    def test_revision_slug_validators_reject_traversal_and_underscores(
        self,) -> None:
        self.assertTrue(has_usable_revision_slug(_FULL_SHA_1))
        self.assertTrue(is_hex_revision_slug(_FULL_SHA_1))
        self.assertTrue(has_usable_revision_slug("head"))
        self.assertFalse(is_hex_revision_slug("head"))
        self.assertFalse(is_hex_revision_slug("abc"))
        for bad in ("", "...", "../../etc", "foo/bar", "foo\\bar",
                    "99999999_deadbeef"):
            self.assertFalse(has_usable_revision_slug(bad), bad)
            self.assertFalse(is_hex_revision_slug(bad), bad)

    def test_resolve_swarm_dir_is_cl_scoped_and_required_file_aware(
        self,) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "review-swarm"
            root.mkdir()
            outside = Path(tmp) / "outside_dir"
            outside.mkdir()
            safe_rev = sanitize_target_id(_FULL_SHA_1)
            legacy_dir = root / "43129850"
            legacy_dir.mkdir()
            (legacy_dir / GERRIT_REVIEW_PAYLOAD_FILENAME).write_text(
                '{"comments": {}}', encoding="utf-8")
            (legacy_dir / SWARM_STATUS_FILENAME).write_text(
                json.dumps({
                    "target_id": "43129850",
                    "current_revision": _FULL_SHA_1,
                    "state": "completed",
                }),
                encoding="utf-8",
            )
            rev_only_dir = root / safe_rev
            rev_only_dir.mkdir()
            cl_rev_dir = root / f"43129850_{safe_rev}"
            cl_rev_dir.mkdir()

            # Exact `{cl}_{rev}` wins over legacy `{cl}`.
            self.assertEqual(
                resolve_swarm_dir_for_cl(43129850, _FULL_SHA_1,
                                         cache_root=root),
                cl_rev_dir,
            )
            # When requiring `gerrit_review_payload.json`, receipt-only `{cl}_{rev}`
            # does not shadow legacy `{cl}` containing the payload.
            self.assertEqual(
                resolve_swarm_dir_for_cl(
                    43129850,
                    _FULL_SHA_1,
                    cache_root=root,
                    required_file=GERRIT_REVIEW_PAYLOAD_FILENAME,
                ),
                legacy_dir,
            )
            # Removing `{cl}_{rev}` still resolves CL-scoped `legacy_dir`, never bare `rev_only_dir`.
            cl_rev_dir.rmdir()
            self.assertEqual(
                resolve_swarm_dir_for_cl(43129850, _FULL_SHA_1,
                                         cache_root=root),
                legacy_dir,
            )
            # An unowned CL never receives a bare `{rev}` dir from `resolve_swarm_dir_for_cl`.
            self.assertIsNone(
                resolve_swarm_dir_for_cl(99999999, _FULL_SHA_1,
                                         cache_root=root))
            # Escaping symlink directory inside root is rejected.
            sym_dir = root / f"99999999_{sanitize_target_id(_FULL_SHA_2)}"
            sym_dir.symlink_to(outside, target_is_directory=True)
            self.assertFalse(is_contained_dir(sym_dir, root.resolve()))
            self.assertIsNone(
                resolve_swarm_dir_for_cl(99999999, _FULL_SHA_2,
                                         cache_root=root))

    def test_cross_cl_revision_query_cannot_read_foreign_swarm_status(
        self,) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "review-swarm"
            foreign_dir = root / "99999999_deadbeef"
            foreign_dir.mkdir(parents=True)
            write_completed_swarm_status(
                foreign_dir,
                {
                    "target_id": "99999999",
                    "current_revision": "deadbeef"
                },
                {
                    "total_findings": 1,
                    "findings": [{
                        "file": "a.py",
                        "line": 1,
                        "message": "secret"
                    }]
                },
                {
                    "agents": [],
                    "wall_clock_sec": 1.0,
                    "parallel_speedup": 1.0
                },
            )
            self.assertIsNone(
                read_cl_swarm_status(
                    43888111,
                    current_revision="99999999_deadbeef",
                    cache_root=root,
                ))
            # Foreign target_id inside a CL's own dir is also rejected.
            poisoned_dir = root / f"43888111_{_FULL_SHA_1}"
            poisoned_dir.mkdir(parents=True)
            write_completed_swarm_status(
                poisoned_dir,
                {
                    "target_id": "99999999",
                    "current_revision": _FULL_SHA_1
                },
                {
                    "total_findings": 0,
                    "findings": []
                },
                {
                    "agents": [],
                    "wall_clock_sec": 0.5,
                    "parallel_speedup": 1.0
                },
            )
            self.assertIsNone(
                read_cl_swarm_status(
                    43888111,
                    current_revision=_FULL_SHA_1,
                    cache_root=root,
                ))

    def test_parse_swarm_revisions_query_validates_and_bounds_entries(
        self,) -> None:
        self.assertEqual(
            parse_swarm_revisions_query(
                "123:A1B2C3D, 456:0123456789ABCDEF, bad, :empty, 789:, "
                "43888111:99999999_deadbeef, abc:1234567, 111:not-hex, "
                "222:123"
            ),
            {
                "123": "a1b2c3d",
                "456": "0123456789abcdef",
            },
        )
        raw_many = ",".join(
            f"{i}:a1b2c3d{i:03x}"
            for i in range(1, MAX_SWARM_REVISION_QUERY_ENTRIES + 25))
        parsed_many = parse_swarm_revisions_query(raw_many)
        self.assertEqual(len(parsed_many), MAX_SWARM_REVISION_QUERY_ENTRIES)

    def test_receipt_matching_requires_exact_revision_or_patch_id(self) -> None:
        self.assertTrue(
            receipt_matches_revision({"commit_sha": _FULL_SHA_1.upper()},
                                     _FULL_SHA_1))
        self.assertTrue(
            receipt_matches_revision(
                {
                    "commit_sha": _FULL_SHA_2,
                    "patch_id": _PATCH_ID_1
                },
                _PATCH_ID_1,
            ))
        self.assertFalse(
            receipt_matches_revision({"commit_sha": _FULL_SHA_1},
                                     _FULL_SHA_1[:12]))
        self.assertFalse(
            receipt_matches_revision({"commit_sha": _FULL_SHA_1}, ""))
        self.assertFalse(
            receipt_matches_revision({"commit_sha": 12345}, "12345"))

    def test_normalize_receipt_fails_closed_for_unverified_and_rejected_modes(
        self,) -> None:
        for passing in (
                "state_transition_proof",
                "equivalence_proof",
                "verified",
                "not_state_mutating",
                "stateless_fast_skip",
        ):
            norm = normalize_formal_proof_receipt({
                "commit_sha": _FULL_SHA_1,
                "verified_mode": passing,
            })
            self.assertFalse(norm["degraded"], passing)
            self.assertFalse(norm["failed"], passing)

        for degraded_mode in (
                "inconclusive_boundary",
                "advisory_unverified",
                "",
                "unknown_mode",
        ):
            norm = normalize_formal_proof_receipt({
                "commit_sha": _FULL_SHA_1,
                "verified_mode": degraded_mode,
            })
            self.assertTrue(norm["degraded"], degraded_mode)
            self.assertFalse(norm["failed"], degraded_mode)
            self.assertIn("[Formal State Gate: DEGRADED", norm["banner"])

        for failed_mode in ("failed_counterexample", "rejected"):
            norm = normalize_formal_proof_receipt({
                "commit_sha": _FULL_SHA_1,
                "verified_mode": failed_mode,
                "degraded": True,
                "reason": "Counterexample found",
            })
            self.assertTrue(norm["failed"], failed_mode)
            self.assertFalse(norm["degraded"], failed_mode)
            self.assertIn("[Formal State Gate: FAILED", norm["banner"])

        blocked_passing = normalize_formal_proof_receipt({
            "commit_sha": _FULL_SHA_1,
            "verified_mode": "equivalence_proof",
            "would_block_under_enforce": True,
        })
        self.assertTrue(blocked_passing["degraded"])
        self.assertFalse(blocked_passing["failed"])

        # Strict boolean coercion ignores truthy strings.
        norm_str = normalize_formal_proof_receipt({
            "verified_mode": "INCONCLUSIVE_BOUNDARY",
            "commit_sha": _FULL_SHA_1,
            "would_block_under_enforce": "false",
            "degraded": "true",
            "boundary_reason": f"TLC timeout {_UNICODE_TAG}",
            "verifier_surface_modified": True,
            "verifier_surface_paths": ["src/core/git.py", 123, ""],
        })
        self.assertTrue(norm_str["degraded"])
        self.assertFalse(norm_str["would_block_under_enforce"])
        self.assertIn(_UNICODE_TAG, norm_str["degraded_reason"])
        self.assertEqual(norm_str["verifier_surface_paths"],
                         ["src/core/git.py"])
        self.assertEqual(
            attach_formal_receipt_fields({"state": "completed"}, None),
            {"state": "completed"},
        )
        only = build_receipt_only_swarm_status("431", _FULL_SHA_1, norm_str)
        self.assertEqual(only["state"], "formal_receipt")
        self.assertTrue(only["formal_gate_degraded"])
        self.assertFalse(only["formal_gate_failed"])

    def test_read_cl_swarm_status_hydrates_receipt_only_and_running_split_dirs(
        self,) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "review-swarm"
            sha_dir = root / sanitize_target_id(_FULL_SHA_1)
            sha_dir.mkdir(parents=True)
            receipt_path = sha_dir / FORMAL_PROOF_RECEIPT_FILENAME
            receipt_path.write_text(
                json.dumps({
                    "commit_sha": _FULL_SHA_1,
                    "verified_mode": "inconclusive_boundary",
                    "would_block_under_enforce": True,
                    "degraded_reason": f"Solver timed out {_UNICODE_TAG}",
                    "engine": "tlc",
                }),
                encoding="utf-8",
            )

            hydrated = read_cl_swarm_status(43990001,
                                            current_revision=_FULL_SHA_1,
                                            cache_root=root)
            self.assertIsNotNone(hydrated)
            assert hydrated is not None
            self.assertEqual(hydrated["state"], "formal_receipt")
            self.assertTrue(hydrated["formal_gate_degraded"])
            self.assertTrue(hydrated["would_block_under_enforce"])
            self.assertIn(_UNICODE_TAG, hydrated["formal_gate_reason"])

            cl_dir = root / f"43990001_{sanitize_target_id(_FULL_SHA_1)}"
            write_initial_swarm_status(
                cl_dir,
                {
                    "target_type": "gerrit_cl",
                    "target_id": "43990001",
                    "current_revision": _FULL_SHA_1,
                },
                [{
                    "name": "modularity",
                    "role": "Modularity",
                    "model": "inherit"
                }],
            )
            # Empty revision fails closed: receipt is omitted.
            no_rev = read_cl_swarm_status(43990001,
                                          current_revision="",
                                          cache_root=root)
            self.assertIsNotNone(no_rev)
            assert no_rev is not None
            self.assertNotIn("formal_proof_receipt", no_rev)

            # Split dir merges running `cl_dir` with matching receipt in `sha_dir`.
            with_rev = read_cl_swarm_status(43990001,
                                            current_revision=_FULL_SHA_1,
                                            cache_root=root)
            self.assertIsNotNone(with_rev)
            assert with_rev is not None
            self.assertEqual(with_rev["state"], "running")
            self.assertTrue(with_rev["formal_gate_degraded"])

            # Stale receipt in `cl_dir` is skipped in favor of matching `sha_dir`.
            (cl_dir / FORMAL_PROOF_RECEIPT_FILENAME).write_text(
                json.dumps({
                    "commit_sha": _FULL_SHA_2,
                    "verified_mode": "failed_counterexample",
                }),
                encoding="utf-8",
            )
            still_match = read_cl_swarm_status(43990001,
                                               current_revision=_FULL_SHA_1,
                                               cache_root=root)
            self.assertIsNotNone(still_match)
            assert still_match is not None
            self.assertEqual(still_match["verified_mode"],
                             "inconclusive_boundary")

            # After removing `sha_dir` receipt, stale `cl_dir` receipt fails closed.
            receipt_path.unlink()
            stale_only = read_cl_swarm_status(43990001,
                                              current_revision=_FULL_SHA_1,
                                              cache_root=root)
            self.assertIsNotNone(stale_only)
            assert stale_only is not None
            self.assertNotIn("formal_proof_receipt", stale_only)

    def test_read_cl_swarm_status_attaches_patch_id_receipt_to_completed_status(
        self,) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "review-swarm"
            matched_patch_dir = (
                root / f"43990001_{sanitize_target_id(_PATCH_ID_1)}")
            matched_patch_dir.mkdir(parents=True)
            write_completed_swarm_status(
                matched_patch_dir,
                {
                    "target_id": "43990001",
                    "current_revision": _PATCH_ID_1,
                },
                {
                    "total_findings": 0,
                    "findings": [],
                },
                {
                    "agents": [],
                    "wall_clock_sec": 1.2,
                    "parallel_speedup": 1.0,
                },
            )
            (matched_patch_dir / FORMAL_PROOF_RECEIPT_FILENAME).write_text(
                json.dumps({
                    "commit_sha": "different-sha",
                    "patch_id": _PATCH_ID_1,
                    "verified_mode": "equivalence_proof",
                    "degraded": False,
                }),
                encoding="utf-8",
            )

            by_patch = read_cl_swarm_status(43990001,
                                            current_revision=_PATCH_ID_1,
                                            cache_root=root)
            self.assertIsNotNone(by_patch)
            assert by_patch is not None
            self.assertEqual(by_patch["state"], "completed")
            self.assertEqual(by_patch["verified_mode"], "equivalence_proof")
            self.assertFalse(by_patch["formal_gate_degraded"])
            self.assertFalse(by_patch["formal_gate_failed"])

    def test_read_cl_swarm_status_attaches_receipt_to_metrics_fallback(
        self,) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "review-swarm"
            cl_dir = root / f"43990002_{sanitize_target_id(_FULL_SHA_1)}"
            cl_dir.mkdir(parents=True)
            (cl_dir / METRICS_REPORT_FILENAME).write_text(
                json.dumps({
                    "target_id": "43990002",
                    "round_number": 2,
                    "wall_clock_sec": 3.4,
                    "parallel_speedup": 2.0,
                    "agents": [{
                        "specialist": "security",
                        "role": "Security"
                    }],
                }),
                encoding="utf-8",
            )
            (cl_dir / FORMAL_PROOF_RECEIPT_FILENAME).write_text(
                json.dumps({
                    "commit_sha": _FULL_SHA_1,
                    "verified_mode": "inconclusive_boundary",
                    "degraded_reason": "Bound reached",
                }),
                encoding="utf-8",
            )

            res = read_cl_swarm_status(43990002,
                                       current_revision=_FULL_SHA_1,
                                       cache_root=root)
            self.assertIsNotNone(res)
            assert res is not None
            self.assertEqual(res["state"], "completed")
            self.assertEqual(res["round_number"], 2)
            self.assertEqual(res["verified_mode"], "inconclusive_boundary")
            self.assertTrue(res["formal_gate_degraded"])
            self.assertEqual(res["formal_gate_reason"], "Bound reached")

    def test_malformed_and_oversized_receipts_fail_closed_with_logs(
        self,) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "review-swarm"
            target_dir = root / sanitize_target_id(_FULL_SHA_1)
            target_dir.mkdir(parents=True)
            receipt_file = target_dir / FORMAL_PROOF_RECEIPT_FILENAME

            receipt_file.write_text("{not valid json", encoding="utf-8")
            with self.assertLogs("commands.harness.formal_receipt_status",
                                 level="WARNING"):
                self.assertIsNone(
                    load_matching_formal_proof_receipt(target_dir, root,
                                                       _FULL_SHA_1))

            receipt_file.write_text("[1, 2, 3]", encoding="utf-8")
            self.assertIsNone(
                load_matching_formal_proof_receipt(target_dir, root,
                                                   _FULL_SHA_1))

            receipt_file.write_bytes(b"\xff\xfe\xfd")
            self.assertIsNone(
                load_matching_formal_proof_receipt(target_dir, root,
                                                   _FULL_SHA_1))

            receipt_file.write_text(
                json.dumps({
                    "commit_sha": _FULL_SHA_1,
                    "pad": "x" * (MAX_FORMAL_RECEIPT_BYTES + 64),
                }),
                encoding="utf-8",
            )
            with self.assertLogs("commands.harness.formal_receipt_status",
                                 level="WARNING"):
                self.assertIsNone(
                    load_matching_formal_proof_receipt(target_dir, root,
                                                       _FULL_SHA_1))

    def test_symlink_and_directory_receipts_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "review-swarm"
            target_dir = root / sanitize_target_id(_FULL_SHA_1)
            target_dir.mkdir(parents=True)
            receipt_file = target_dir / FORMAL_PROOF_RECEIPT_FILENAME
            outside = Path(tmp) / "secret.json"
            outside.write_text(
                json.dumps({
                    "commit_sha": _FULL_SHA_1,
                    "verified_mode": "inconclusive_boundary",
                }),
                encoding="utf-8",
            )
            receipt_file.symlink_to(outside)
            with self.assertLogs("commands.harness.formal_receipt_status",
                                 level="WARNING"):
                self.assertIsNone(
                    load_matching_formal_proof_receipt(target_dir, root,
                                                       _FULL_SHA_1))

            receipt_file.unlink()
            receipt_file.mkdir()
            self.assertIsNone(
                load_matching_formal_proof_receipt(target_dir, root,
                                                   _FULL_SHA_1))

    @unittest.skipUnless(hasattr(os, "mkfifo"), "POSIX mkfifo required")
    def test_fifo_receipt_fails_closed_without_blocking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "review-swarm"
            target_dir = root / sanitize_target_id(_FULL_SHA_1)
            target_dir.mkdir(parents=True)
            fifo_path = target_dir / FORMAL_PROOF_RECEIPT_FILENAME
            os.mkfifo(fifo_path)

            result: list[dict[str, object] | None] = []
            with self.assertLogs("commands.harness.formal_receipt_status",
                                 level="WARNING"):
                worker = threading.Thread(
                    target=lambda: result.append(
                        load_matching_formal_proof_receipt(
                            target_dir, root, _FULL_SHA_1)),
                    daemon=True,
                )
                worker.start()
                worker.join(timeout=3.0)
                self.assertFalse(
                    worker.is_alive(),
                    "Reading a POSIX FIFO receipt must return without blocking",
                )
            self.assertEqual(result, [None])

    def test_queue_service_and_post_swarm_review_thread_current_revision(
        self,) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            harness_base = Path(tmp) / "harness"
            swarm_root = harness_base / "review-swarm"
            sha_dir = swarm_root / sanitize_target_id(_FULL_SHA_1)
            sha_dir.mkdir(parents=True)
            (sha_dir / FORMAL_PROOF_RECEIPT_FILENAME).write_text(
                json.dumps({
                    "commit_sha": _FULL_SHA_1,
                    "verified_mode": "inconclusive_boundary",
                    "would_block_under_enforce": True,
                    "degraded_reason": "Z3 timed out at 10s",
                }),
                encoding="utf-8",
            )
            fake_change = _make_fake_change(43888111, _FULL_SHA_1)
            with patch(
                    "commands.harness.review_swarm_status.get_harness_base_dir",
                    return_value=harness_base,
            ):
                enriched = enrich_change_for_ui(
                    fake_change,
                    viewer_email="dev@google.com",
                    now_dt=datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc),
                )
                self.assertEqual(
                    enriched["swarm_status"]["verified_mode"],
                    "inconclusive_boundary",
                )
                self.assertTrue(
                    enriched["swarm_status"]["formal_gate_degraded"])

                svc = _make_ui_service()
                svc.queue_service._record_known_revisions([fake_change])
                statuses = svc.get_swarm_statuses(["43888111"])
                self.assertTrue(statuses["43888111"]["formal_gate_degraded"])
                self.assertEqual(
                    statuses["43888111"]["formal_gate_reason"],
                    "Z3 timed out at 10s",
                )

                with patch(
                        "commands.gerrit.services.queue_service.SubprocessRunner"
                ) as mock_runner_cls:
                    mock_runner_cls.return_value.run.return_value = MagicMock(
                        returncode=0, stdout='{"ok": true}', stderr="")
                    action_res = svc.run_harness_action(43888111,
                                                        "review-swarm")
                self.assertTrue(
                    action_res["swarm_status"]["formal_gate_degraded"])

                # Bare-SHA receipt dir must NOT hide legacy `{cl}/gerrit_review_payload.json`
                # when legacy status matches current revision.
                legacy_dir = swarm_root / "43888111"
                legacy_dir.mkdir()
                (legacy_dir / GERRIT_REVIEW_PAYLOAD_FILENAME).write_text(
                    json.dumps({"comments": {}}), encoding="utf-8")
                (legacy_dir / SWARM_STATUS_FILENAME).write_text(
                    json.dumps({
                        "target_id": "43888111",
                        "current_revision": _FULL_SHA_1,
                        "state": "completed",
                    }),
                    encoding="utf-8",
                )
                with patch("shutil.which", return_value="/usr/bin/gob-curl"), \
                     patch.object(
                         svc.vote_submit_service,
                         "_post_single_vote",
                         return_value={"ok": True},
                     ) as mock_post:
                    post_res = svc.post_swarm_review(43888111)
                self.assertEqual(post_res["status"], "ok")
                self.assertEqual(mock_post.call_count, 1)

    def test_http_swarm_status_validates_and_threads_revs_query(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            harness_base = Path(tmp) / "harness"
            swarm_root = harness_base / "review-swarm"
            sha_dir = swarm_root / sanitize_target_id(_FULL_SHA_1)
            sha_dir.mkdir(parents=True)
            (sha_dir / FORMAL_PROOF_RECEIPT_FILENAME).write_text(
                json.dumps({
                    "commit_sha": _FULL_SHA_1,
                    "verified_mode": "inconclusive_boundary",
                    "would_block_under_enforce": True,
                    "degraded_reason": "Z3 timed out at 10s",
                }),
                encoding="utf-8",
            )
            foreign_dir = swarm_root / "99999999_deadbeef"
            foreign_dir.mkdir(parents=True)
            write_completed_swarm_status(
                foreign_dir,
                {
                    "target_id": "99999999",
                    "current_revision": "deadbeef"
                },
                {
                    "total_findings": 1,
                    "findings": []
                },
                {
                    "agents": [],
                    "wall_clock_sec": 1.0,
                    "parallel_speedup": 1.0
                },
            )
            with patch(
                    "commands.harness.review_swarm_status.get_harness_base_dir",
                    return_value=harness_base,
            ):
                svc = _make_ui_service()
                fresh_svc = MagicMock()
                fresh_svc.default_viewer = "dev@google.com"
                fresh_svc.get_swarm_statuses.side_effect = (
                    lambda cls, revisions=None: svc.queue_service.
                    get_swarm_statuses(cls, revisions=revisions))
                handler_cls = make_gerrit_ui_handler(fresh_svc,
                                                     ui_token="secret")
                httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
                port = httpd.server_address[1]
                thread = threading.Thread(target=httpd.serve_forever,
                                          daemon=True)
                thread.start()
                try:
                    with urllib.request.urlopen(
                            f"http://127.0.0.1:{port}/api/gerrit/swarm-status"
                            f"?cls=43888111&revs=43888111:{_FULL_SHA_1}&token=secret",
                            timeout=5,
                    ) as resp:
                        matched = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(matched["statuses"]["43888111"]
                                    ["formal_gate_degraded"])

                    with urllib.request.urlopen(
                            f"http://127.0.0.1:{port}/api/gerrit/swarm-status"
                            f"?cls=43888111&revs=43888111:{_FULL_SHA_2}&token=secret",
                            timeout=5,
                    ) as resp:
                        stale = json.loads(resp.read().decode("utf-8"))
                    self.assertNotIn("43888111", stale["statuses"])

                    with urllib.request.urlopen(
                            f"http://127.0.0.1:{port}/api/gerrit/swarm-status"
                            f"?cls=43888111&revs=43888111:99999999_deadbeef&token=secret",
                            timeout=5,
                    ) as resp:
                        spoofed = json.loads(resp.read().decode("utf-8"))
                    self.assertNotIn("43888111", spoofed["statuses"])
                finally:
                    httpd.shutdown()
                    httpd.server_close()


class PreviewSandboxAndUiHydrationTest(unittest.TestCase):
    """Covers `window.aemuPreview` bundling, `sandbox=""`, cards, and chips."""

    def test_preview_sandbox_route_is_public_and_safe_for_inline_script(
        self,) -> None:
        self.assertIn(ASSET_ROUTE_PREVIEW_SANDBOX_JS, PUBLIC_GET_ROUTES)
        js_bundle = load_gerrit_ui_preview_sandbox_js()
        self.assertIn("buildSandboxedHtmlSrcdoc", js_bundle)
        self.assertNotIn("</script", js_bundle.lower())
        self.assertNotIn("<!--", js_bundle)

        linked = render_static_gerrit_ui_html({"viewer": "dev@google.com"},
                                              inline_assets=False)
        self.assertIn(f'src="{ASSET_ROUTE_PREVIEW_SANDBOX_JS}?v=', linked)
        self.assertNotIn("openPgHtmlPreviewInNewTab", linked)

        inlined = render_static_gerrit_ui_html({"viewer": "dev@google.com"},
                                               inline_assets=True)
        self.assertIn("buildSandboxedHtmlSrcdoc", inlined)
        self.assertNotIn('sandbox="allow-same-origin"', inlined)
        self.assertNotIn("openPgHtmlPreviewInNewTab", inlined)
        self.assertNotIn("onPgHtmlPreviewIframeLoad", inlined)

    def test_node_vm_html_preview_sandbox_and_fail_closed_fallback(
        self,) -> None:
        html = render_static_gerrit_ui_html(
            {
                "items": [],
                "stacks": [],
                "total_open": 0
            }, inline_assets=True)
        out = _run_polygerrit_vm(
            self,
            html,
            r"""
assert.equal(typeof window.aemuPreview, "object");
assert.equal(typeof window.aemuPreview.buildSandboxedHtmlSrcdoc, "function");
assert.equal(typeof openPgHtmlPreviewInNewTab, "undefined");
assert.equal(typeof onPgHtmlPreviewIframeLoad, "undefined");

const xssHtmlFile = {
  file: "docs/report.html",
  status: "M",
  additions: 3,
  deletions: 1,
  lines: [
    { type: "hunk", old: "", new: "", text: "@@ -1,1 +1,3 @@" },
    { type: "del", old: "1", new: "", text: "-<html><body><script>oldEvil()</script><p>Old</p></body></html>" },
    { type: "add", old: "", new: "1", text: "+<html><head><meta http-equiv=\"refresh\" content=\"0;url=https://evil.example\"></head><body><script>alert(1)</script><p>Safe 测试_🚀_é</p></body></html>" },
  ],
};
state.selectedClNumber = 43990011;
state.diffsByCl[43990011] = { patch_set: 2, files: [xssHtmlFile] };
const singleHtml = renderPgHtmlViewerHtml(xssHtmlFile, 43990011, 2, "docs/report.html", "docs_report_html", "M", "preview");
assert.ok(singleHtml.includes('sandbox=""'));
assert.equal(singleHtml.includes("allow-same-origin"), false);
assert.equal(singleHtml.includes("onload="), false);
assert.equal(singleHtml.includes("openPgHtmlPreviewInNewTab"), false);
assert.equal(singleHtml.includes("New Tab"), false);
assert.ok(singleHtml.includes("default-src 'none'"));
assert.equal(singleHtml.includes("alert(1)"), false);
assert.equal(singleHtml.includes("http-equiv=&quot;refresh&quot;"), false);
assert.ok(singleHtml.includes("Safe 测试_🚀_é"));

const compareStage = renderPgHtmlStageHtml(
  43990011,
  2,
  "docs/report.html",
  "docs_report_html",
  "compare",
  "desktop",
  { text: "<script>oldEvil()</script><p>Old</p>", hasOldLines: true, lineCount: 1 },
  { text: "<script>newEvil()</script><p>New</p>", hasNewLines: true, lineCount: 1 },
  { text: "<p>New</p>", hasOldLines: false, hasNewLines: true, lineCount: 1 }
);
assert.equal(compareStage.includes("allow-same-origin"), false);
assert.equal(compareStage.includes("onload="), false);
assert.equal(compareStage.includes("oldEvil"), false);
assert.equal(compareStage.includes("newEvil"), false);
assert.equal((compareStage.match(/sandbox=""/g) || []).length, 2);

assert.equal(togglePgHtmlIframeExpand(null, 43990011, "docs_report_html"), true);
assert.equal(domMap["pgHtmlIframe-43990011-docs_report_html"].classList.contains("is-expanded"), true);
assert.equal(domMap["pgHtmlIframe-43990011-docs_report_html"].style.height, "1800px");
assert.equal(domMap["pgHtmlIframeOld-43990011-docs_report_html"].classList.contains("is-expanded"), true);
assert.equal(domMap["pgHtmlIframeOld-43990011-docs_report_html"].style.height, "1800px");
assert.equal(togglePgHtmlIframeExpand(null, 43990011, "docs_report_html"), false);
assert.equal(domMap["pgHtmlIframe-43990011-docs_report_html"].classList.contains("is-expanded"), false);
assert.equal(domMap["pgHtmlIframe-43990011-docs_report_html"].style.height, "");
assert.equal(domMap["pgHtmlIframeOld-43990011-docs_report_html"].classList.contains("is-expanded"), false);
assert.equal(domMap["pgHtmlIframeOld-43990011-docs_report_html"].style.height, "");

// Strict single-iframe mode works cleanly when `pgHtmlIframeOld-*` is absent.
strictDomLookup = true;
rawDomMap["pgHtmlIframe-43990012-single_html"] = makeMockEl("pgHtmlIframe-43990012-single_html");
assert.equal(togglePgHtmlIframeExpand(null, 43990012, "single_html"), true);
assert.equal(rawDomMap["pgHtmlIframe-43990012-single_html"].classList.contains("is-expanded"), true);
assert.equal(rawDomMap["pgHtmlIframe-43990012-single_html"].style.height, "1800px");
assert.equal(togglePgHtmlIframeExpand(null, 43990012, "single_html"), false);
assert.equal(rawDomMap["pgHtmlIframe-43990012-single_html"].style.height, "");
assert.equal(togglePgHtmlIframeExpand(null, 43990012, "missing_html"), false);
strictDomLookup = false;

const savedPreview = window.aemuPreview;
delete window.aemuPreview;
const fallbackDoc = buildSafePgHtmlPreviewSrcdoc("<script>pwn()</script>");
assert.ok(fallbackDoc.includes("HTML preview sandbox unavailable."));
assert.ok(fallbackDoc.includes("&lt;script&gt;pwn()&lt;/script&gt;"));
assert.equal(fallbackDoc.includes("<script>pwn()</script>"), false);

// Sanitizer exception logs a warning and falls back fail-closed.
const warnCalls = [];
const origWarn = console.warn;
console.warn = (...args) => warnCalls.push(args);
window.aemuPreview = {
  buildSandboxedHtmlSrcdoc() {
    throw new Error("boom-tokenizer");
  },
};
const errFallbackDoc = buildSafePgHtmlPreviewSrcdoc("<script>errXss()</script>");
console.warn = origWarn;
window.aemuPreview = savedPreview;
assert.equal(warnCalls.length, 1);
assert.equal(warnCalls[0][0], "HTML preview sandbox failed:");
assert.ok(warnCalls[0][1] instanceof Error);
assert.equal(warnCalls[0][1].message, "boom-tokenizer");
assert.ok(errFallbackDoc.includes("HTML preview sandbox unavailable."));
assert.ok(errFallbackDoc.includes("&lt;script&gt;errXss()&lt;/script&gt;"));
assert.equal(errFallbackDoc.includes("<script>errXss()</script>"), false);
console.log("SANDBOX_OK");
""",
        )
        self.assertIn("SANDBOX_OK", out)

    def test_node_vm_intangibles_cards_and_formal_gate_badges(self) -> None:
        html = render_static_gerrit_ui_html(
            {
                "items": [],
                "stacks": [],
                "total_open": 0
            }, inline_assets=True)
        out = _run_polygerrit_vm(
            self,
            html,
            r"""
state.changes = [{ number: 43990011, patch_set: 2, subject: "feat: gate", current_revision: "abc1234" }];
state.swarmByCl[43990011] = {
  state: "formal_receipt",
  verified_mode: "inconclusive_boundary",
  would_block_under_enforce: true,
  formal_gate_degraded: true,
  formal_gate_reason: "TLC <script>bad()</script> timeout",
};
state.aiAnalysisByCl[43990011] = {
  analysis_status: "ready",
  analyzed_by: "dev@google.com",
  shared: true,
  analysis: {
    scope_tone: "warn",
    scope_icon: "🩹",
    scope_label: "Patches Symptom / Workaround",
    bottom_line: "Bottom line text",
    in_your_own_words: "Plain explanation <img src=x onerror=alert(1)> 测试_🚀_é",
    underlying_problem: "Problem detail",
    chosen_solution: "Solution detail",
    blast_radius: "Touches `queue_service.py` only",
    state_machine_delta: "Adds `formal_receipt` state",
    key_tradeoffs: ["Low risk"],
    alternatives: [],
  },
};
const aiPanelHtml = renderCommitAiAnalysisPanelHtml({ number: 43990011, patch_set: 2 });
assert.ok(aiPanelHtml.includes("In Your Own Words"));
assert.ok(aiPanelHtml.includes("Blast Radius"));
assert.ok(aiPanelHtml.includes("State Machine Delta"));
assert.ok(aiPanelHtml.includes("⚠ [Formal State Gate: DEGRADED]"));
assert.ok(aiPanelHtml.includes('data-formal-gate="degraded"'));
assert.ok(aiPanelHtml.includes("formal-gate-reason"));
assert.equal(aiPanelHtml.includes("<img src=x onerror=alert(1)>"), false);
assert.equal(aiPanelHtml.includes("<script>bad()</script>"), false);

// AI panel reflects FAILED (`failed_counterexample`) via shared FormalGateBadge/Banner.
state.swarmByCl[43990011] = {
  state: "completed",
  verified_mode: "failed_counterexample",
  formal_gate_degraded: true,
  formal_gate_reason: "Invariant violated",
};
const failedAiPanel = renderCommitAiAnalysisPanelHtml({ number: 43990011, patch_set: 2 });
assert.ok(failedAiPanel.includes("✕ [Formal State Gate: FAILED]"));
assert.ok(failedAiPanel.includes('data-formal-gate="failed"'));
assert.ok(failedAiPanel.includes('data-formal-gate-cl="43990011"'));
assert.ok(failedAiPanel.includes('data-formal-gate-banner-cl="43990011"'));
assert.ok(failedAiPanel.includes("Invariant violated"));

// Standalone badges/panels hydrate without AI Analysis.
const queueBadge = renderClSwarmBadgeHtml(43990011);
assert.ok(queueBadge.includes("[Formal State Gate: FAILED]"));
const hdrBadge = renderClFormalGateBadgeHtml(43990011);
assert.ok(hdrBadge.includes("[Formal State Gate: FAILED]"));
const swarmPanel = renderCommitSwarmPanelHtml(43990011);
assert.ok(swarmPanel.includes("formal-gate-banner is-failed"));

// Live sync via `syncSwarmIndicatorsOnly()` updates both header/AI-panel badge slots
// (`[data-formal-gate-cl]`) and the AI-panel banner slot (`[data-formal-gate-banner-cl]`)
// across DEGRADED -> FAILED -> verified -> cleared transitions without replacing the panel DOM.
const aiPanelEl = makeMockEl("aiAnalysisPanel-43990011");
aiPanelEl.innerHTML = "<div id=\"openAltComposerSentinel\">active-draft</div>";
const hdrBadgeSlot = makeMockEl("hdrGateSlot");
hdrBadgeSlot.setAttribute("data-formal-gate-cl", "43990011");
const aiBadgeSlot = makeMockEl("aiGateBadgeSlot");
aiBadgeSlot.setAttribute("data-formal-gate-cl", "43990011");
const aiBannerSlot = makeMockEl("aiGateBannerSlot");
aiBannerSlot.setAttribute("data-formal-gate-banner-cl", "43990011");
const origQsa = document.querySelectorAll;
document.querySelectorAll = (selector) => {
  if (selector === "[data-formal-gate-cl]") return [hdrBadgeSlot, aiBadgeSlot];
  if (selector === "[data-formal-gate-banner-cl]") return [aiBannerSlot];
  return [];
};
rawDomMap["aiAnalysisPanel-43990011"] = aiPanelEl;

state.swarmByCl[43990011] = {
  state: "completed",
  verified_mode: "failed_counterexample",
  formal_gate_reason: "Invariant broken on PS2",
};
syncSwarmIndicatorsOnly({ commits: [], skipPanelRender: true, skipHarnessMenuSync: true });
assert.ok(hdrBadgeSlot.innerHTML.includes("[Formal State Gate: FAILED]"));
assert.ok(aiBadgeSlot.innerHTML.includes("[Formal State Gate: FAILED]"));
assert.ok(aiBannerSlot.innerHTML.includes("formal-gate-banner is-failed"));
assert.ok(aiBannerSlot.innerHTML.includes("Invariant broken on PS2"));
assert.ok(aiPanelEl.innerHTML.includes("active-draft"));

state.swarmByCl[43990011] = {
  state: "formal_receipt",
  verified_mode: "inconclusive_boundary",
  would_block_under_enforce: true,
  formal_gate_reason: "Solver bound reached",
};
syncSwarmIndicatorsOnly({ commits: [], skipPanelRender: true, skipHarnessMenuSync: true });
assert.ok(aiBadgeSlot.innerHTML.includes("[Formal State Gate: DEGRADED]"));
assert.ok(aiBannerSlot.innerHTML.includes("formal-gate-banner is-degraded"));
assert.ok(aiBannerSlot.innerHTML.includes("Solver bound reached"));

state.swarmByCl[43990011] = {
  state: "formal_receipt",
  verified_mode: "state_transition_proof",
};
syncSwarmIndicatorsOnly({ commits: [], skipPanelRender: true, skipHarnessMenuSync: true });
assert.equal(aiBadgeSlot.innerHTML, "");
assert.equal(aiBannerSlot.innerHTML, "");

// Deleting entry clears previously populated slots cleanly.
state.swarmByCl[43990011] = {
  state: "formal_receipt",
  verified_mode: "failed_counterexample",
};
syncSwarmIndicatorsOnly({ commits: [], skipPanelRender: true, skipHarnessMenuSync: true });
assert.ok(aiBannerSlot.innerHTML.includes("is-failed"));
delete state.swarmByCl[43990011];
syncSwarmIndicatorsOnly({ commits: [], skipPanelRender: true, skipHarnessMenuSync: true });
assert.equal(hdrBadgeSlot.innerHTML, "");
assert.equal(aiBadgeSlot.innerHTML, "");
assert.equal(aiBannerSlot.innerHTML, "");
assert.ok(aiPanelEl.innerHTML.includes("active-draft"));
document.querySelectorAll = origQsa;
console.log("GATE_PANEL_OK");
""",
        )
        self.assertIn("GATE_PANEL_OK", out)

    def test_node_vm_quick_prompt_chip_submit_rerender_collapse_and_reopen(
        self,) -> None:
        html = render_static_gerrit_ui_html(
            {
                "items": [],
                "stacks": [],
                "total_open": 0
            }, inline_assets=True)
        out = _run_polygerrit_vm(
            self,
            html,
            r"""
state.changes = [{ number: 43990011, patch_set: 2, subject: "feat: gate", current_revision: "a1b2c3d" }];
state.viewer = "dev@google.com";
strictDomLookup = true;
// Without `#aiAnalysisPanel-*` or `#swarmPanel-*` in the DOM, `openAiQuickPromptChip`
// must return `false`, leave `state.codeSelection` untouched, and keep collapsed drafts safe.
const missingAnchorDraft = {
  id: "inline-missing-anchor-draft",
  kind: "draft",
  file_path: "/COMMIT_MSG",
  alt_id: "chip-how",
  message: "Keep me when anchor missing",
};
state.inlineCommentsByCl[43990011] = [missingAnchorDraft];
state.codeSelection = null;
assert.equal(openAiQuickPromptChip(43990011, "how"), false);
assert.equal(state.codeSelection, null);
reopenInlineBlockInComposer(43990011, "inline-missing-anchor-draft", "ask", true);
assert.equal(state.inlineCommentsByCl[43990011].length, 1);
assert.equal(state.codeSelection, null);
state.inlineCommentsByCl[43990011] = [];

rawDomMap["aiAnalysisPanel-43990011"] = makeMockEl("aiAnalysisPanel-43990011");
rawDomMap["aiQuickChipThreads-43990011"] = makeMockEl("aiQuickChipThreads-43990011");

assert.equal(openAiQuickPromptChip(43990011, "evil-unknown"), false);
assert.equal(openAiQuickPromptChip(43990011, "how"), true);
assert.ok(state.codeSelection.draft.startsWith("/how "));
assert.equal(state.codeSelection.altId, "chip-how");

// Clicking the same chip twice must NOT save a duplicate collapsed draft.
state.codeSelection.draft = "/how Edited in place";
assert.equal(openAiQuickPromptChip(43990011, "how"), true);
assert.equal((state.inlineCommentsByCl[43990011] || []).length, 0);
assert.equal(state.codeSelection.draft, "/how Edited in place");

// Re-clicking the same chip after switching to comment mode preserves mode and draft.
state.codeSelection.mode = "comment";
state.codeSelection.draft = "Comment mode draft text";
assert.equal(openAiQuickPromptChip(43990011, "how"), true);
assert.equal((state.inlineCommentsByCl[43990011] || []).length, 0);
assert.equal(state.codeSelection.mode, "comment");
assert.equal(state.codeSelection.draft, "Comment mode draft text");

// Reopening another collapsed draft for the same chip saves the in-progress composer draft.
state.inlineCommentsByCl[43990011] = [{
  id: "inline-second-how-draft",
  kind: "draft",
  file_path: "/COMMIT_MSG",
  alt_id: "chip-how",
  message: "/how Second saved draft",
}];
reopenInlineBlockInComposer(43990011, "inline-second-how-draft", "ask", true);
assert.equal(state.codeSelection.mode, "ask");
assert.equal(state.codeSelection.draft, "/how Second saved draft");
assert.equal((state.inlineCommentsByCl[43990011] || []).length, 1);
assert.equal(state.inlineCommentsByCl[43990011][0].message, "Comment mode draft text");
state.inlineCommentsByCl[43990011] = [];

// Collapsing the draft saves and inserts it into #aiQuickChipThreads-43990011.
state.codeSelection.draft = "/how Custom collapsed question 测试_🚀_é";
saveSelectionDraftAsCollapsedItem(state.codeSelection);
const savedDrafts = state.inlineCommentsByCl[43990011] || [];
assert.equal(savedDrafts.length, 1);
const draftId = savedDrafts[0].id;
assert.equal(savedDrafts[0].alt_id, "chip-how");
assert.ok(rawDomMap["aiQuickChipThreads-43990011"].innerHTML.includes("Custom collapsed question"));

// Full re-render pulls the chip draft via `renderQuickPromptChipThreadsHtml`.
const renderedDrafts = renderQuickPromptChipThreadsHtml(43990011);
assert.ok(renderedDrafts.includes(`inlineItem-${draftId}`));
assert.ok(renderedDrafts.includes("Custom collapsed question"));

// Re-opening the collapsed draft restores text in `state.codeSelection` without losing it.
state.codeSelection = null;
reopenInlineBlockInComposer(43990011, draftId, "ask", true);
assert.ok(state.codeSelection);
assert.equal(state.codeSelection.altId, "chip-how");
assert.equal(state.codeSelection.draft, "/how Custom collapsed question 测试_🚀_é");
assert.equal((state.inlineCommentsByCl[43990011] || []).length, 0);

// Unknown chip draft is NOT dropped if re-open fails.
const orphanDraft = {
  id: "inline-orphan-chip",
  kind: "draft",
  file_path: "/COMMIT_MSG",
  alt_id: "chip-unknown-future",
  message: "Keep me safe",
};
state.inlineCommentsByCl[43990011] = [orphanDraft];
reopenInlineBlockInComposer(43990011, "inline-orphan-chip", "ask", true);
assert.equal(state.inlineCommentsByCl[43990011].length, 1);

// Submitted quick-prompt question renders visibly even without #aiQuickChipThreads host (panel fallback).
delete rawDomMap["aiQuickChipThreads-43990011"];
const qItem = {
  id: "inline-chip-q1",
  kind: "agent_question",
  file_path: "/COMMIT_MSG",
  line: 1,
  start_line: 1,
  end_line: 1,
  alt_id: "chip-statechart",
  alt_title: "Show Statechart / Invariants",
  message: "Explain the statechart",
  turns: [{ turn_index: 0, question: "Explain the statechart", reply: "Verified.", status: "answered" }],
};
state.inlineCommentsByCl[43990011].push(qItem);
insertOrReplaceInlineItemInDom(43990011, qItem);
const fallbackInserts = rawDomMap["aiAnalysisPanel-43990011"].insertedHtml;
assert.equal(fallbackInserts.length, 1);
assert.equal(fallbackInserts[0].pos, "afterend");
assert.ok(fallbackInserts[0].html.includes("Explain the statechart"));

// Remaining chips read single-source definitions cleanly.
for (const key of ["why", "blast-radius", "statechart"]) {
  state.codeSelection = null;
  assert.equal(openAiQuickPromptChip(43990011, key), true);
}

// `renderDiffPane()` round-trip: `csSub.quickChipThreadsHtml` must invalidate cache
// when a quick-prompt `agent_question` is submitted and rerender `#aiQuickChipThreads-43990011`.
strictDomLookup = false;
state.codeSelection = null;
state.selectedClNumber = 43990011;
state.changes = [{
  number: 43990011,
  patch_set: 2,
  subject: "feat: gate",
  branch: "studio-main",
  project: "platform/hardware/google/aemu",
  status: "NEW",
  current_revision: "a1b2c3d",
  owner_name: "Dev",
  owner_email: "dev@google.com",
  reviewers_detail: [],
  ccs_detail: [],
  messages: [],
}];
state.diffsByCl[43990011] = { patch_set: 2, files: [], unresolved_threads: [], messages: [] };
state.inlineCommentsByCl[43990011] = [];
const diffContainer = domMap["diffScroll"];
diffContainer.innerHTML = "";
diffContainer._lastPaneRenderToken = 0;
renderDiffPane();
assert.ok(diffContainer.innerHTML.includes('id="aiQuickChipThreads-43990011"'));
assert.equal(diffContainer.innerHTML.includes("Round-trip statechart question"), false);

state.inlineCommentsByCl[43990011] = [{
  id: "inline-chip-rt-1",
  kind: "agent_question",
  file_path: "/COMMIT_MSG",
  line: 1,
  start_line: 1,
  end_line: 1,
  alt_id: "chip-statechart",
  alt_title: "Show Statechart / Invariants",
  message: "Round-trip statechart question",
  turns: [{ turn_index: 0, question: "Round-trip statechart question", reply: "All invariants hold.", status: "answered" }],
}];
renderDiffPane();
assert.ok(diffContainer.innerHTML.includes("Round-trip statechart question"));
assert.ok(diffContainer.innerHTML.includes("All invariants hold."));
assert.ok(
  state.changes[0]._commitSectionSubCache &&
  typeof state.changes[0]._commitSectionSubCache.quickChipThreadsHtml === "string" &&
  state.changes[0]._commitSectionSubCache.quickChipThreadsHtml.includes("Round-trip statechart question")
);
console.log("CHIP_LIFECYCLE_OK");
""",
        )
        self.assertIn("CHIP_LIFECYCLE_OK", out)

    def test_node_vm_cache_keys_track_all_formal_gate_fields(self) -> None:
        html = render_static_gerrit_ui_html(
            {
                "items": [],
                "stacks": [],
                "total_open": 0
            }, inline_assets=True)
        out = _run_polygerrit_vm(
            self,
            html,
            r"""
const base = {
  state: "formal_receipt",
  verified_mode: "inconclusive_boundary",
  formal_gate_degraded: true,
  would_block_under_enforce: false,
  formal_gate_reason: "timeout A",
};
const k1 = getFormalGateCacheKey(base);
const k2 = getFormalGateCacheKey(Object.assign({}, base, { would_block_under_enforce: true }));
assert.notEqual(k1, k2);
const k3 = getFormalGateCacheKey(Object.assign({}, base, { formal_gate_reason: "timeout B" }));
assert.notEqual(k1, k3);
const k4 = getFormalGateCacheKey({
  state: "completed",
  formal_proof_receipt: { verified_mode: "equivalence_proof", would_block_under_enforce: false },
});
const k5 = getFormalGateCacheKey({
  state: "completed",
  formal_proof_receipt: { verified_mode: "equivalence_proof", would_block_under_enforce: true },
});
assert.notEqual(k4, k5);
const k6 = getFormalGateCacheKey({
  state: "completed",
  formal_proof_receipt: { verified_mode: "rejected", status: "rejected", failed: true },
});
assert.notEqual(k4, k6);

// Queue dashboard cache key tracks formal gate fields (would_block_under_enforce, reason, nested receipt).
const fakeChange = { number: 43990022, subject: "feat: gate", branch: "studio-main", project: "aemu", status: "NEW", updated: "2026-11-22" };
const rowKey1 = computePgDashboardRowCacheKey(fakeChange, "stack-1", {}, false, false, false, false, false, false, base);
const rowKey2 = computePgDashboardRowCacheKey(fakeChange, "stack-1", {}, false, false, false, false, false, false, Object.assign({}, base, { would_block_under_enforce: true }));
const rowKey3 = computePgDashboardRowCacheKey(fakeChange, "stack-1", {}, false, false, false, false, false, false, Object.assign({}, base, { formal_gate_reason: "timeout B" }));
assert.notEqual(rowKey1, rowKey2);
assert.notEqual(rowKey1, rowKey3);

// `applyQueuePayload` clears stale `formal_receipt` on disk removal with unchanged `patch_set`
// and clears stale entries when `current_revision` changes on the same `patch_set`.
const savedRenderAll = renderAll;
renderAll = () => {};
applyQueuePayload({
  changes: [{
    number: 43990022,
    patch_set: 2,
    current_revision: "aaaa1111bbbb2222",
    swarm_status: { state: "formal_receipt", verified_mode: "inconclusive_boundary", formal_gate_degraded: true },
  }],
  stacks: [],
});
assert.equal(state.swarmByCl[43990022].state, "formal_receipt");
applyQueuePayload({
  changes: [{ number: 43990022, patch_set: 2, current_revision: "aaaa1111bbbb2222", swarm_status: null }],
  stacks: [],
});
assert.equal(state.swarmByCl[43990022], undefined);

// Completed swarm entry clears when `current_revision` changes even if `patch_set` stays 2.
state.swarmByCl[43990022] = { state: "completed", total_findings: 0 };
state.aiAnalysisByCl[43990022] = { analysis_status: "ready" };
applyQueuePayload({
  changes: [{ number: 43990022, patch_set: 2, current_revision: "cccc3333dddd4444", swarm_status: null }],
  stacks: [],
});
assert.equal(state.swarmByCl[43990022], undefined);
assert.equal(state.aiAnalysisByCl[43990022], undefined);
renderAll = savedRenderAll;
console.log("CACHE_KEY_OK");
""",
        )
        self.assertIn("CACHE_KEY_OK", out)

    def test_modified_js_files_pass_node_syntax_check(self) -> None:
        node_bin = resolve_node_bin(self, fail_under_bazel=True)
        if not node_bin:
            self.skipTest("Node binary unavailable outside Bazel sandbox")
        tpl_path = get_gerrit_ui_template_path("polygerrit")
        for js_path in list_gerrit_ui_js_paths(tpl_path):
            proc = subprocess.run(
                [node_bin, "--check", str(js_path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
                timeout=30,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"node --check failed for {js_path.name}: {proc.stderr}",
            )


if __name__ == "__main__":
    unittest.main()
