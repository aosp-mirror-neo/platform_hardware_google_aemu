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

"""HTTP security tests for the standalone AEMU harness AuxPane sidecar (`aemu_harness_ui/server.py`)."""

from __future__ import annotations

import http.client
import importlib.util
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import threading
from types import ModuleType
import unittest
from unittest import mock
import urllib.error
import urllib.parse
import urllib.request

from testlib.commit_fixtures import (
    make_remote_git_dir,
    sample_restricted_codename,
)

SIDECAR_SERVER = (
    Path(__file__).resolve().parents[1] / "harness" / "plugin" / "sidecars" / "aemu_harness_ui" / "server.py"
)
TOKEN = "harness-sidecar-test-token"
VALID_COMMIT = (
    "fix(harness): Fail closed on tokens\n\nExplain why: 测试_🚀_é.\n\n"
    "Bug: 485291270\nTest: python3 -m unittest discover -s tests -p '*_test.py'\n"
)


def _load_sidecar() -> ModuleType:
    spec = importlib.util.spec_from_file_location("aemu_harness_sidecar_security_test", SIDECAR_SERVER)
    assert spec is not None and spec.loader is not None, f"cannot load {SIDECAR_SERVER}"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class HarnessSidecarSecurityTest(unittest.TestCase):

    def setUp(self) -> None:
        self.module = _load_sidecar()
        self.temp_dir = Path(tempfile.mkdtemp(prefix="harness_sidecar_security_"))
        self.addCleanup(shutil.rmtree, self.temp_dir, ignore_errors=True)
        env = mock.patch.dict(
            os.environ,
            {
                "EMU_DEV_CLI_HARNESS_DIR": str(self.temp_dir / "harness"),
                "EMU_DEV_CLI_FORMAL_DIR": str(self.temp_dir / "formal"),
                "EMU_DEV_CLI_WORKFLOW_STATE_DIR": str(self.temp_dir / "state"),
            },
        )
        env.start()
        self.addCleanup(env.stop)

    def serve(self, ui_token: str) -> str:
        patcher = mock.patch.object(self.module, "UI_TOKEN", ui_token)
        patcher.start()
        self.addCleanup(patcher.stop)
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), self.module.HarnessSidecarHandler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return f"http://127.0.0.1:{httpd.server_address[1]}"

    def request(
        self, url: str, token: str | None = None, body: bytes | None = None, content_type: str | None = "application/json"
    ) -> tuple[int, dict]:
        headers = {"X-Sidecar-Token": token} if token is not None else {}
        if body is not None and content_type:
            headers["Content-Type"] = content_type
        req = urllib.request.Request(url, data=body, headers=headers, method="POST" if body is not None else "GET")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def validate(self, base: str, token: str | None, content_type: str | None = "application/json") -> int:
        body = json.dumps({"message": VALID_COMMIT}, ensure_ascii=False).encode("utf-8")
        return self.request(f"{base}/api/commit/validate", token, body, content_type)[0]

    def test_unset_token_fails_closed(self) -> None:
        base = self.serve("")
        status, payload = self.request(f"{base}/api/state?token=", "")
        self.assertEqual(status, 401)
        self.assertIn("no UI token configured", payload["error"])
        self.assertIn("ANTIGRAVITY_SIDECAR_UI_TOKEN", payload["error"])
        self.assertEqual(self.request(f"{base}/api/state?token=anything", "anything")[0], 401)
        self.assertEqual(self.validate(base, ""), 401)

    def test_requires_matching_token(self) -> None:
        base = self.serve(TOKEN)
        for token in (None, "", "wrong", TOKEN + "x", "tökén"):
            with self.subTest(token=token):
                self.assertEqual(self.request(f"{base}/api/state", token)[0], 401)
                self.assertEqual(self.validate(base, token), 401)
        self.assertEqual(self.request(f"{base}/api/state", TOKEN)[0], 200)
        self.assertEqual(self.request(f"{base}/api/state?conversationId=c1&token={TOKEN}")[0], 200)
        status, payload = self.request(
            f"{base}/api/commit/validate", TOKEN, json.dumps({"message": VALID_COMMIT}, ensure_ascii=False).encode("utf-8")
        )
        self.assertEqual(status, 200)
        self.assertTrue(payload["valid"], payload)

    def test_uses_constant_time_comparison(self) -> None:
        base = self.serve(TOKEN)
        hmac_module = self.module.web_security.hmac
        with mock.patch.object(hmac_module, "compare_digest", wraps=hmac_module.compare_digest) as compare_digest:
            self.assertEqual(self.request(f"{base}/api/state", TOKEN)[0], 200)
        compare_digest.assert_called_with(TOKEN.encode("utf-8"), TOKEN.encode("utf-8"))

    def test_post_requires_json_content_type(self) -> None:
        base = self.serve(TOKEN)
        for content_type in ("text/plain", "application/x-www-form-urlencoded", None):
            with self.subTest(content_type=content_type):
                self.assertEqual(self.validate(base, TOKEN, content_type), 415)
        with mock.patch.object(self.module.subprocess, "run") as run:
            status, _ = self.request(
                f"{base}/api/workflow/approve", TOKEN, b'{"state_id": "s1"}', content_type="text/plain"
            )
        self.assertEqual(status, 415)
        run.assert_not_called()

    def test_post_rejects_malformed_and_oversized_bodies(self) -> None:
        base = self.serve(TOKEN)
        for body in (b"not json", b"[]", b"", b"\xff\xfe{}"):
            with self.subTest(body=body):
                self.assertEqual(self.request(f"{base}/api/commit/validate", TOKEN, body)[0], 400)
        conn = http.client.HTTPConnection("127.0.0.1", int(base.rsplit(":", 1)[1]), timeout=5)
        try:
            conn.putrequest("POST", "/api/commit/validate")
            conn.putheader("X-Sidecar-Token", TOKEN)
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(self.module.web_security.MAX_JSON_BODY_BYTES + 1))
            conn.endheaders(b"{}")
            self.assertEqual(conn.getresponse().status, 413)
        finally:
            conn.close()

    def test_workflow_approve_returns_500_when_cli_fails_and_200_on_success(self) -> None:
        base = self.serve(TOKEN)
        fail_proc = mock.MagicMock(
            returncode=1,
            stdout="",
            stderr="Error: workflow state 'state_测试_🚀_é' not found\n",
        )
        with mock.patch.object(self.module.subprocess, "run", return_value=fail_proc):
            status, payload = self.request(
                f"{base}/api/workflow/approve",
                TOKEN,
                json.dumps({"state_id": "state_测试_🚀_é"}, ensure_ascii=False).encode("utf-8"),
            )
        self.assertEqual(status, 500)
        self.assertIn("state_测试_🚀_é", payload["error"])
        self.assertEqual(payload["exit_code"], 1)

        ok_proc = mock.MagicMock(returncode=0, stdout="Approved\n", stderr="")
        with mock.patch.object(self.module.subprocess, "run", return_value=ok_proc):
            status_ok, payload_ok = self.request(
                f"{base}/api/workflow/approve",
                TOKEN,
                json.dumps({"state_id": "state_测试_🚀_é"}, ensure_ascii=False).encode("utf-8"),
            )
        self.assertEqual(status_ok, 200)
        self.assertEqual(payload_ok["status"], "approved")

    def test_root_json_flag_is_not_shadowed_by_harness_subparser(self) -> None:
        import argparse
        from commands import harness

        root_parser = argparse.ArgumentParser()
        root_parser.add_argument("--json", action="store_true")
        subparsers = root_parser.add_subparsers(dest="subcommand")
        harness.register_parser(subparsers)

        parsed = root_parser.parse_args(["--json", "harness", "status"])
        self.assertTrue(parsed.json)

    def _studio_repo(self) -> Path:
        return make_remote_git_dir(
            self.temp_dir / "studio-main" / "tools" / "base",
            "https://android.googlesource.com/platform/tools/base",
        )

    @staticmethod
    def _studio_msg() -> str:
        return (
            "[Pairing] Allow sixty character Android Studio bracket subject\n\n"
            "Explain the pairing fix briefly.\n\n"
            "Bug: 485291270\n"
            "Test: bazel test //tools/base/...\n"
        )

    def test_live_commit_validate_accepts_explicit_studio_dialect(self) -> None:
        base = self.serve(TOKEN)
        status, payload = self.request(
            f"{base}/api/commit/validate",
            TOKEN,
            json.dumps({
                "message": self._studio_msg(),
                "dialect": "studio_bracket",
            }).encode("utf-8"),
        )
        self.assertEqual(status, 200)
        self.assertTrue(payload["valid"], payload)
        self.assertEqual(payload["dialect"], "studio_bracket")
        self.assertEqual(payload["max_subject_length"], 72)

    def test_live_commit_validate_rejects_flag_trailer_by_project_name(self) -> None:
        base = self.serve(TOKEN)
        status, payload = self.request(
            f"{base}/api/commit/validate",
            TOKEN,
            json.dumps({
                "message": self._studio_msg() + "Flag: EXEMPT bugfix\n",
                "project_name": "platform/tools/base",
            }).encode("utf-8"),
        )
        self.assertEqual(status, 200)
        self.assertFalse(payload["valid"])
        self.assertTrue(any("Flag:" in e for e in payload["errors"]), payload)

    def test_live_commit_validate_resolves_repo_dir_and_workspace_env(self) -> None:
        base = self.serve(TOKEN)
        studio_repo = self._studio_repo()
        status, payload = self.request(
            f"{base}/api/commit/validate",
            TOKEN,
            json.dumps({
                "message": self._studio_msg(),
                "repo_dir": str(studio_repo),
            }).encode("utf-8"),
        )
        self.assertEqual(status, 200)
        self.assertTrue(payload["valid"], payload)
        self.assertEqual(payload["dialect"], "studio_bracket")

        with mock.patch.dict(os.environ, {"WORKSPACE_DIR": str(studio_repo)}, clear=False):
            env_res = self.module.validate_commit_message_live(self._studio_msg())
        self.assertTrue(env_res["valid"], env_res)
        self.assertEqual(env_res["dialect"], "studio_bracket")

    def test_live_commit_validate_rejects_restricted_codename_in_platform_dialect(
        self,
    ) -> None:
        codename = sample_restricted_codename()
        res = self.module.validate_commit_message_live(
            f"[XR] Route {codename} frame\n\nBody.\n\nBug: 1\nTest: unit\n",
            dialect="android_platform",
        )
        self.assertFalse(res["valid"])

    def test_live_commit_validate_handles_compact_trailers_without_crashing(
        self,
    ) -> None:
        ok = self.module.validate_commit_message_live(
            "feat: Add widget\n\nBody.\n\nBug:123\nTest:unit\n",
            dialect="aemu_semantic",
        )
        self.assertTrue(ok["valid"], ok)
        self.assertEqual(ok["errors"], [])

        spaced = self.module.validate_commit_message_live(
            "feat: Add widget\n\nBody.\n\nBug : 123\nTest:unit\n",
            dialect="aemu_semantic",
        )
        self.assertFalse(spaced["valid"])
        self.assertTrue(any("Bug:" in e for e in spaced["errors"]), spaced)

    def test_live_commit_validate_skips_blank_repo_dir_and_blank_dialect(
        self,
    ) -> None:
        base = self.serve(TOKEN)
        studio_repo = self._studio_repo()
        for label, body in (
            (
                "blank_repo_dir_falls_back_to_workspace_dir",
                {
                    "message": self._studio_msg(),
                    "repo_dir": "   ",
                    "workspace_dir": str(studio_repo),
                },
            ),
            (
                "blank_dialect_falls_back_to_repo_dir",
                {
                    "message": self._studio_msg(),
                    "dialect": "   ",
                    "repo_dir": str(studio_repo),
                },
            ),
        ):
            with self.subTest(case=label):
                status, payload = self.request(
                    f"{base}/api/commit/validate",
                    TOKEN,
                    json.dumps(body).encode("utf-8"),
                )
                self.assertEqual(status, 200, payload)
                self.assertTrue(payload["valid"], payload)
                self.assertEqual(payload["dialect"], "studio_bracket")

    def test_live_commit_validate_returns_400_on_invalid_input(self) -> None:
        base = self.serve(TOKEN)
        for label, body in (
            ("unknown_dialect", {"message": self._studio_msg(), "dialect": "unknown_dialect"}),
            ("nul_in_repo_dir", {"message": self._studio_msg(), "repo_dir": "/tmp/bad\x00path"}),
            ("bad_tilde_user", {"message": self._studio_msg(), "repo_dir": "~nosuchuser_999"}),
        ):
            with self.subTest(case=label):
                status, payload = self.request(
                    f"{base}/api/commit/validate",
                    TOKEN,
                    json.dumps(body).encode("utf-8"),
                )
                self.assertEqual(status, 400)
                self.assertIn("error", payload)
        with self.assertRaises(ValueError):
            self.module.validate_commit_message_live(
                self._studio_msg(), repo_dir="~nosuchuser_999"
            )

    def test_live_commit_validate_ignores_non_string_optional_args(self) -> None:
        studio_repo = self._studio_repo()
        res = self.module.validate_commit_message_live(
            self._studio_msg(),
            repo_dir=studio_repo,
            project_name=123,
            rel_path=["ignored"],
        )
        self.assertTrue(res["valid"], res)
        self.assertEqual(res["dialect"], "studio_bracket")
        non_str_repo = self.module.validate_commit_message_live(
            self._studio_msg(),
            dialect="studio_bracket",
            repo_dir=123,
        )
        self.assertTrue(non_str_repo["valid"], non_str_repo)

    def test_live_commit_validate_http_handles_non_string_json_fields(self) -> None:
        base = self.serve(TOKEN)
        studio_repo = self._studio_repo()
        for label, bad_repo in (("int", 123), ("bool", False), ("list", []), ("dict", {})):
            with self.subTest(fallback="workspace_dir", repo_dir=label):
                status, payload = self.request(
                    f"{base}/api/commit/validate",
                    TOKEN,
                    json.dumps({
                        "message": self._studio_msg(),
                        "repo_dir": bad_repo,
                        "workspace_dir": str(studio_repo),
                        "project_name": 42,
                        "rel_path": ["ignored"],
                    }).encode("utf-8"),
                )
                self.assertEqual(status, 200, payload)
                self.assertTrue(payload["valid"], payload)
                self.assertEqual(payload["dialect"], "studio_bracket")

        with mock.patch.dict(os.environ, {"WORKSPACE_DIR": str(studio_repo)}, clear=False):
            status, payload = self.request(
                f"{base}/api/commit/validate",
                TOKEN,
                json.dumps({
                    "message": self._studio_msg(),
                    "repo_dir": False,
                }).encode("utf-8"),
            )
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["valid"], payload)
        self.assertEqual(payload["dialect"], "studio_bracket")

        for field_name in ("dialect", "message"):
            for bad_val in (123, False, [], {}):
                body: dict[str, object] = {"message": self._studio_msg(), field_name: bad_val}
                with self.subTest(field=field_name, bad_val=bad_val):
                    status, payload = self.request(
                        f"{base}/api/commit/validate",
                        TOKEN,
                        json.dumps(body).encode("utf-8"),
                    )
                    self.assertEqual(status, 400, payload)
                    self.assertIn("error", payload)
                    self.assertIn("Expected", payload["error"])
                    if field_name == "message":
                        self.assertEqual(
                            payload["error"],
                            f"Expected str for 'message'; got {type(bad_val).__name__}.",
                        )

        none_res = self.module.validate_commit_message_live(None)
        self.assertFalse(none_res["valid"])
        for bad_msg in (123, False, [], {}):
            with self.subTest(direct_bad_msg=bad_msg):
                with self.assertRaisesRegex(
                    TypeError,
                    f"Expected str for 'message'; got {type(bad_msg).__name__}\\.",
                ):
                    self.module.validate_commit_message_live(bad_msg)

    def test_live_commit_validate_handler_does_not_mask_server_errors_as_400(
        self,
    ) -> None:
        base = self.serve(TOKEN)
        for exc in (OSError("unexpected io failure"), RuntimeError("bug")):
            with self.subTest(exc=type(exc).__name__):
                with mock.patch.object(
                    self.module, "validate_commit_message_live", side_effect=exc
                ):
                    status, _ = self.request(
                        f"{base}/api/commit/validate",
                        TOKEN,
                        json.dumps({"message": self._studio_msg()}).encode("utf-8"),
                    )
                    self.assertNotEqual(status, 400)
                    self.assertGreaterEqual(status, 500)

    def test_embedded_commit_sandbox_script_renders_dialect_and_warnings_safely(
        self,
    ) -> None:
        html = self.module._render_harness_index_html()
        self.assertIn("Live Commit Message Validator", html)
        self.assertNotIn("Live Semantic Commit Validator", html)
        self.assertNotIn("Semantic Commit", html)
        self.assertIn("Create Verified Commit", html)
        self.assertIn("create a verified commit", html)
        self.assertIn("amend HEAD with a verified commit message", html)
        self.assertNotIn("Subject: 0/50", html)
        self.assertNotIn("Valid Semantic Commit message!", html)
        match = re.search(
            r"async function checkCommitLive\(\)\s*\{(?P<body>.*?)^\s*\}",
            html,
            re.DOTALL | re.MULTILINE,
        )
        self.assertIsNotNone(match, "checkCommitLive() helper missing from index.html")
        fn_body = match.group("body")
        self.assertIn("display_name", fn_body)
        self.assertIn("warnings", fn_body)
        self.assertIn("createElement", fn_body)
        self.assertIn("textContent", fn_body)
        for unsafe_sink in ("innerHTML", "outerHTML", "insertAdjacentHTML"):
            self.assertNotIn(unsafe_sink, fn_body)

    def test_live_commit_validate_isolates_explicit_identity_from_workspace_env(
        self,
    ) -> None:
        base = self.serve(TOKEN)
        studio_repo = self._studio_repo()
        aemu_msg = "feat: Add helper\n\nExplain why.\n\nBug: 1\nTest: unit\n"

        for env_val in (str(studio_repo), "~nosuchuser_999"):
            with mock.patch.dict(os.environ, {"WORKSPACE_DIR": env_val}, clear=False):
                for label, extra in (
                    ("project_name", {"project_name": "vendor/custom/unlisted"}),
                    ("rel_path", {"rel_path": "vendor/custom/unlisted"}),
                ):
                    with self.subTest(via="direct", env=env_val, case=label):
                        res = self.module.validate_commit_message_live(aemu_msg, **extra)
                        self.assertTrue(res["valid"], res)
                        self.assertEqual(res["dialect"], "aemu_semantic")
                        self.assertEqual(res["source"], "default")
                    with self.subTest(via="http", env=env_val, case=label):
                        status, payload = self.request(
                            f"{base}/api/commit/validate",
                            TOKEN,
                            json.dumps({"message": aemu_msg, "repo_dir": "  ", **extra}).encode("utf-8"),
                        )
                        self.assertEqual(status, 200, payload)
                        self.assertTrue(payload["valid"], payload)
                        self.assertEqual(payload["dialect"], "aemu_semantic")
                        self.assertEqual(payload["source"], "default")

                res_dir = self.module.validate_commit_message_live(
                    self._studio_msg(),
                    project_name="vendor/custom/unlisted",
                    repo_dir=studio_repo,
                )
                self.assertTrue(res_dir["valid"], res_dir)
                self.assertEqual(res_dir["dialect"], "studio_bracket")
                status_ws, payload_ws = self.request(
                    f"{base}/api/commit/validate",
                    TOKEN,
                    json.dumps({
                        "message": self._studio_msg(),
                        "project_name": "vendor/custom/unlisted",
                        "workspace_dir": str(studio_repo),
                    }).encode("utf-8"),
                )
                self.assertEqual(status_ws, 200, payload_ws)
                self.assertEqual(payload_ws["dialect"], "studio_bracket")

        with mock.patch.dict(os.environ, {"WORKSPACE_DIR": str(studio_repo)}, clear=False):
            res_blank = self.module.validate_commit_message_live(
                self._studio_msg(), project_name="   ", rel_path=123
            )
            self.assertTrue(res_blank["valid"], res_blank)
            self.assertEqual(res_blank["dialect"], "studio_bracket")

    def test_live_commit_validate_resolves_relative_non_git_repo_dir(self) -> None:
        non_git_base = self.temp_dir / "non_git_studio" / "tools" / "base"
        non_git_base.mkdir(parents=True)
        prev_cwd = os.getcwd()
        os.chdir(non_git_base)
        try:
            res = self.module.validate_commit_message_live(
                self._studio_msg(), repo_dir="."
            )
        finally:
            os.chdir(prev_cwd)
        self.assertTrue(res["valid"], res)
        self.assertEqual(res["dialect"], "studio_bracket")
        self.assertEqual(res["source"], "path_suffix")

        spaced_repo = make_remote_git_dir(
            self.temp_dir / "sidecar_spaced ",
            "https://android.googlesource.com/platform/tools/base",
        )
        base = self.serve(TOKEN)
        status, payload = self.request(
            f"{base}/api/commit/validate",
            TOKEN,
            json.dumps({
                "message": self._studio_msg(),
                "repo_dir": str(spaced_repo),
            }).encode("utf-8"),
        )
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["valid"], payload)
        self.assertEqual(payload["dialect"], "studio_bracket")
        self.assertEqual(payload["source"], "remote_config")

    def test_understand_prove_tab_dom_order_and_actions(self) -> None:
        rendered_html = self.module._render_harness_index_html()
        self.assertIn("Understand &amp; Prove", rendered_html)
        self.assertIn('id="tab-understand-prove"', rendered_html)
        self.assertIn('<iframe id="up-preview-frame" sandbox=""', rendered_html)
        self.assertIn("copyUpPreviewRaw", rendered_html)
        self.assertIn("renderUnderstandProvePayload(data.understand_prove)", rendered_html)
        # Ensure tab pane and JS inject into <body> after </head> (never inside inlined preload script).
        idx_head_close = rendered_html.index("</head>")
        idx_body = rendered_html.index("<body>")
        idx_swarm = rendered_html.index('id="tab-swarm"')
        idx_up_tab = rendered_html.index('id="tab-understand-prove"')
        idx_up_js = rendered_html.index("function previewFormalArtifact")
        idx_body_close = rendered_html.index("</body>")
        self.assertLess(idx_head_close, idx_body)
        self.assertLess(idx_body, idx_swarm)
        self.assertLess(idx_swarm, idx_up_tab)
        self.assertLess(idx_up_tab, idx_up_js)
        self.assertLess(idx_up_js, idx_body_close)
        # Buttons match every declared UNDERSTAND_PROVE_ACTIONS entry.
        for action in self.module.understand_prove_presenter.UNDERSTAND_PROVE_ACTIONS:
            self.assertIn(f'data-action-id="{action["id"]}"', rendered_html)

    def test_understand_prove_endpoints_auth_and_confinement(self) -> None:
        base = self.serve(TOKEN)
        self.assertEqual(self.request(f"{base}/api/understand-prove")[0], 401)
        self.assertEqual(self.request(f"{base}/api/artifact?path=/etc/passwd")[0], 401)

        # Graceful empty state before any formal artifacts exist.
        st_state, state_payload = self.request(f"{base}/api/state", TOKEN)
        self.assertEqual(st_state, 200)
        self.assertEqual(state_payload["understand_prove"]["status"], "empty")
        st_up, up_payload = self.request(f"{base}/api/understand-prove", TOKEN)
        self.assertEqual(st_up, 200)
        self.assertEqual(up_payload["status"], "empty")

        # Write formal SVG and proof receipt, verify payload and confined /api/artifact.
        formal_dir = self.temp_dir / "formal" / "run_1"
        formal_dir.mkdir(parents=True)
        svg = formal_dir / "state.svg"
        svg.write_text('<svg xmlns="http://www.w3.org/2000/svg"></svg>', encoding="utf-8")
        (formal_dir / "formal_proof_receipt.json").write_text(
            json.dumps({"verified_mode": "state_transition_proof", "engine": "tlc"}),
            encoding="utf-8",
        )
        # Without WORKSPACE_DIR git context, valid receipts fail closed as stale.
        with mock.patch.dict(os.environ, {"WORKSPACE_DIR": ""}, clear=False):
            st_up2, up_payload2 = self.request(f"{base}/api/understand-prove?digests=1", TOKEN)
        self.assertEqual(st_up2, 200)
        self.assertEqual(up_payload2["status"], "stale")
        self.assertEqual(up_payload2["summary"]["matching_head_count"], 0)
        self.assertEqual(up_payload2["summary"]["statechart_count"], 1)

        # With WORKSPACE_DIR set, /api/state and /api/understand-prove check HEAD.
        ws_repo = self.temp_dir / "ws_repo"
        ws_repo.mkdir()
        (formal_dir / "formal_proof_receipt.json").write_text(
            json.dumps({
                "verified_mode": "state_transition_proof",
                "engine": "tlc",
                "commit_sha": "0123456789abcdef",
            }),
            encoding="utf-8",
        )
        presenter_mod = self.module.understand_prove_presenter
        with mock.patch.dict(os.environ, {"WORKSPACE_DIR": str(ws_repo)}, clear=False):
            with mock.patch.object(
                presenter_mod,
                "_probe_git_context",
                return_value={
                    "available": True,
                    "head_sha": "deadbeef0123456789abcdef",
                    "short_sha": "deadbeef0123",
                    "subject": "other",
                },
            ):
                st_miss, p_miss = self.request(f"{base}/api/understand-prove", TOKEN)
                self.assertEqual(st_miss, 200)
                self.assertEqual(p_miss["status"], "stale")
                self.assertFalse(p_miss["receipts"][0]["matches_head"])
            with mock.patch.object(
                presenter_mod,
                "_probe_git_context",
                return_value={
                    "available": True,
                    "head_sha": "0123456789abcdef0123456789abcdef01234567",
                    "short_sha": "0123456789ab",
                    "subject": "matching",
                },
            ):
                st_hit, s_hit = self.request(f"{base}/api/state", TOKEN)
                self.assertEqual(st_hit, 200)
                self.assertEqual(s_hit["understand_prove"]["status"], "verified")
                self.assertTrue(s_hit["understand_prove"]["receipts"][0]["matches_head"])
                st_out, _ = self.request(
                    f"{base}/api/understand-prove?repo={urllib.parse.quote(str(self.temp_dir.parent), safe='')}",
                    TOKEN,
                )
                self.assertEqual(st_out, 403)

        req_ok = urllib.request.Request(
            f"{base}/api/artifact?path={urllib.parse.quote(str(svg), safe='')}",
            headers={"X-Sidecar-Token": TOKEN},
        )
        with urllib.request.urlopen(req_ok, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
            art_data = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(art_data["preview_kind"], "svg")
        self.assertEqual(art_data["default_mode"], "rendered")
        self.assertIn("data:image/svg+xml;base64,", art_data["sandboxed_srcdoc"])

        # Missing, outside, and non-existent path handling.
        self.assertEqual(self.request(f"{base}/api/artifact", TOKEN)[0], 400)
        outside = self.temp_dir / "outside.txt"
        outside.write_text("secret", encoding="utf-8")
        self.assertEqual(
            self.request(
                f"{base}/api/artifact?path={urllib.parse.quote(str(outside), safe='')}",
                TOKEN,
            )[0],
            403,
        )
        self.assertEqual(
            self.request(
                f"{base}/api/artifact?path={urllib.parse.quote(str(formal_dir / 'missing.svg'), safe='')}",
                TOKEN,
            )[0],
            404,
        )

    def test_sidecar_artifact_rejects_symlink_escape_with_403(self) -> None:
        base = self.serve(TOKEN)
        formal_dir = self.temp_dir / "formal"
        formal_dir.mkdir(parents=True, exist_ok=True)
        secret = self.temp_dir / "secret_escape.txt"
        secret.write_text("do-not-read", encoding="utf-8")
        escape_link = formal_dir / "escape.svg"
        try:
            escape_link.symlink_to(secret)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlinks unsupported: {exc}")
        status, err = self.request(
            f"{base}/api/artifact?path={urllib.parse.quote(str(escape_link), safe='')}",
            TOKEN,
        )
        self.assertEqual(status, 403)
        self.assertIn("outside", err["error"].lower())

    def test_understand_prove_fallback_schema_and_harness_dir_norm(self) -> None:
        base = self.serve(TOKEN)
        with mock.patch.object(self.module, "understand_prove_presenter", None):
            st_state, st_payload = self.request(f"{base}/api/state", TOKEN)
            self.assertEqual(st_state, 200)
            st_up, up_payload = self.request(f"{base}/api/understand-prove", TOKEN)
            self.assertEqual(st_up, 200)
            for doc in (st_payload["understand_prove"], up_payload):
                self.assertEqual(doc["status"], "empty")
                for key in (
                    "summary",
                    "roots",
                    "receipts",
                    "artifacts",
                    "statecharts",
                    "git_context",
                    "actions",
                    "csp_policy",
                ):
                    self.assertIn(key, doc)
            st_art, err_art = self.request(f"{base}/api/artifact?path=x", TOKEN)
            self.assertEqual(st_art, 503)
            self.assertIn("lib.formal.understand_prove_presenter", err_art["error"])
            self.assertIn("emu-dev-cli harness install", err_art["error"])

        with mock.patch.dict(os.environ, {"EMU_DEV_CLI_HARNESS_DIR": "  ~/custom-harness  "}):
            self.assertEqual(
                self.module._get_harness_dir(),
                Path("~/custom-harness").expanduser(),
            )

        stderr_buf = mock.MagicMock()
        orig_import = self.module._import_src_module
        def _fail_presenter(name: str):
            if name == "lib.formal.understand_prove_presenter":
                raise ImportError("missing test presenter")
            return orig_import(name)

        with (
            mock.patch.object(self.module, "_import_src_module", side_effect=_fail_presenter),
            mock.patch.object(self.module.sys, "stderr", new=stderr_buf),
        ):
            self.assertIsNone(self.module._load_understand_prove_presenter())
        written = "".join(str(call.args[0]) for call in stderr_buf.write.call_args_list)
        self.assertIn("missing test presenter", written)
        self.assertIn("emu-dev-cli harness install", written)


class HarnessSidecarInstallTest(unittest.TestCase):

    def test_installed_sidecar_loads_its_copy_of_web_security(self) -> None:
        from commands.harness.plugin_installer import (
            SIDECAR_WEB_SECURITY_RELPATH,
            get_harness_plugin_status,
            install_harness_plugin,
        )

        shared = Path(__file__).resolve().parents[1] / "src" / "core" / "web" / "security.py"
        with tempfile.TemporaryDirectory() as tmp:
            plugin_dir = Path(tmp) / "aemu-harness_测试"
            report = install_harness_plugin(
                target_dir=plugin_dir, source_plugin_dir=SIDECAR_SERVER.parents[2], cli_command="emu-dev-cli"
            )
            self.assertTrue(report["installed"], msg=str(report))
            installed_copy = plugin_dir / SIDECAR_WEB_SECURITY_RELPATH
            self.assertEqual(installed_copy.read_bytes(), shared.read_bytes())
            self.assertEqual(get_harness_plugin_status(target_dir=plugin_dir)["missing_files"], [])

            spec = importlib.util.spec_from_file_location(
                "aemu_harness_sidecar_installed_test", installed_copy.with_name("server.py")
            )
            module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
            spec.loader.exec_module(module)  # type: ignore[union-attr]
            self.assertEqual(Path(module.web_security.__file__), installed_copy.resolve())


class HarnessSidecarWorkflowSessionTest(unittest.TestCase):
    """Covers sidecar `src/` bootstrap rollback and workflow view-model projection."""

    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp(prefix="harness_sidecar_wf_"))
        self.addCleanup(shutil.rmtree, self.temp_dir, ignore_errors=True)

    def _load_isolated_sidecar(self, name: str) -> ModuleType:
        import sys

        before = dict(sys.modules)

        def _restore_sys_modules() -> None:
            for mod_name in set(sys.modules) - set(before):
                sys.modules.pop(mod_name, None)
            sys.modules.update(before)

        self.addCleanup(_restore_sys_modules)
        spec = importlib.util.spec_from_file_location(name, SIDECAR_SERVER)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_sidecar_bootstrap_is_idempotent_zero_sys_path_and_skips_nonexistent_yaml(
        self,
    ) -> None:
        import subprocess
        import sys
        import textwrap

        repo_root = Path(__file__).resolve().parents[1]
        code = textwrap.dedent(
            f"""\
            import importlib.util, json, sys
            from pathlib import Path

            sys_path_before = list(sys.path)
            for idx in range(2):
                mod_name = f"sidecar_probe_{{idx}}"
                spec = importlib.util.spec_from_file_location(mod_name, {str(SIDECAR_SERVER)!r})
                mod = importlib.util.module_from_spec(spec)
                sys.modules[mod_name] = mod
                spec.loader.exec_module(mod)
            sys_path_after = list(sys.path)

            src_dir = Path({str(repo_root / "src")!r})
            print(json.dumps({{
                "sys_path_unchanged": sys_path_before == sys_path_after,
                "has_core": "core" in sys.modules,
                "has_clients": "clients" in sys.modules,
                "has_lib": "lib" in sys.modules,
                "has_exec_lease": "lib.workflow_execution_lease" in sys.modules,
                "has_src_yaml": (src_dir / "yaml").exists(),
            }}))
            """
        )
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        proc = subprocess.run(
            [sys.executable, "-I", "-c", code],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        payload = json.loads(proc.stdout.strip())
        self.assertTrue(payload["sys_path_unchanged"])
        self.assertTrue(payload["has_core"])
        self.assertTrue(payload["has_clients"])
        self.assertTrue(payload["has_lib"])
        self.assertFalse(payload["has_exec_lease"])
        self.assertFalse(payload["has_src_yaml"])

    def test_sidecar_bootstrap_rolls_back_packages_and_child_submodules_on_failure(
        self,
    ) -> None:
        import sys

        mod = self._load_isolated_sidecar("sidecar_rollback_test")

        fake_src = self.temp_dir / "fake_src"
        (fake_src / "pkg_a").mkdir(parents=True)
        (fake_src / "pkg_a" / "__init__.py").write_text("OK = 1\n", encoding="utf-8")
        (fake_src / "pkg_b").mkdir(parents=True)
        (fake_src / "pkg_b" / "child.py").write_text("VAL = 2\n", encoding="utf-8")
        (fake_src / "pkg_b" / "__init__.py").write_text(
            "from . import child\nraise RuntimeError('boom during pkg_b')\n",
            encoding="utf-8",
        )

        with mock.patch.object(mod, "_SRC_BOOTSTRAP_PACKAGES", ("pkg_a", "pkg_b")):
            with self.assertRaisesRegex(RuntimeError, "boom during pkg_b"):
                mod._bootstrap_src_packages(fake_src)
        self.assertNotIn("pkg_a", sys.modules)
        self.assertNotIn("pkg_b", sys.modules)
        self.assertNotIn("pkg_b.child", sys.modules)

    def test_sidecar_list_workflow_sessions_projects_view_model_and_skips_corrupt_utf8(
        self,
    ) -> None:
        from workflows.core.state_store import WorkflowState, WorkflowStateStore

        store = WorkflowStateStore(self.temp_dir)
        store.save_session_state(
            "ui1",
            WorkflowState(
                state="WAITING_HUMAN",
                step=0,
                retries=2,
                metadata={"conversation_id": "conv-ui"},
            ),
            workflow_name="demo-wf",
        )
        corrupt = self.temp_dir / "demo-wf" / "STATE-corrupt.yaml"
        corrupt.write_bytes(b"\xff\xfe\x00corrupt")

        mod = self._load_isolated_sidecar("sidecar_ui_fields")

        with mock.patch.dict(
            os.environ,
            {"EMU_DEV_CLI_WORKFLOW_STATE_DIR": str(self.temp_dir)},
            clear=False,
        ):
            sessions = mod.list_workflow_sessions(conversation_id="conv-ui")
        self.assertEqual(len(sessions), 1)
        expected_keys = {
            "workflow_name",
            "state_id",
            "state",
            "step",
            "retries",
            "stuck_reason",
            "conversation_id",
            "matches_conversation",
            "updated_at",
            "is_runner_active",
            "runner_lease_status",
            "is_display_active",
            "is_auto_resumable",
        }
        self.assertEqual(set(sessions[0].keys()), expected_keys)
        for internal_key in (
            "state_file",
            "created_at_ns",
            "yaml_mtime_ns",
            "yaml_size_bytes",
            "has_call_stack",
            "is_sub_workflow",
        ):
            self.assertNotIn(internal_key, sessions[0])
        self.assertEqual(sessions[0]["state"], "WAITING_HUMAN")
        self.assertEqual(sessions[0]["step"], 0)
        self.assertTrue(sessions[0]["matches_conversation"])
        self.assertTrue(sessions[0]["is_display_active"])
        self.assertFalse(sessions[0]["is_auto_resumable"])

    def test_sidecar_actor_policy_dynamic_routing(self) -> None:
        from core.actor_policy import ActorKind, ActorPolicy, StateGateMode

        mod = self._load_isolated_sidecar("sidecar_actor_policy_test")
        for label, policy, exp_verdict, exp_wf, exp_label, exp_remote, exp_rev in (
            ("human_unlocked_advisory",
             ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN,
                                     state_gate_mode=StateGateMode.ADVISORY),
             "local_review_verdict.json", "address-review",
             "💬 Address Gerrit Review", False, True),
            ("human_unlocked_enforce",
             ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN,
                                     state_gate_mode=StateGateMode.ENFORCE),
             "local_review_verdict.json", "address-review",
             "💬 Address Gerrit Review", False, True),
            ("human_locked",
             ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN,
                                     state_gate_mode=StateGateMode.ADVISORY,
                                     remote_mutation_disabled=True),
             "local_review_verdict.json", "address-review-local",
             "💬 Address Review (Local)", False, False),
            ("ambiguous",
             ActorPolicy.for_testing(actor_kind=ActorKind.AMBIGUOUS,
                                     state_gate_mode=StateGateMode.ADVISORY),
             "local_review_verdict.json", "address-review-local",
             "💬 Address Review (Local)", False, False),
            ("autonomous_enforce",
             ActorPolicy.for_testing(actor_kind=ActorKind.AUTONOMOUS_AGENT,
                                     state_gate_mode=StateGateMode.ENFORCE),
             "gerrit_review_payload.json", "address-review",
             "💬 Address Gerrit Review", True, True),
        ):
            with self.subTest(case=label):
                httpd = ThreadingHTTPServer(("127.0.0.1", 0),
                                            mod.HarnessSidecarHandler)
                httpd.actor_policy = policy  # type: ignore[attr-defined]
                threading.Thread(target=httpd.serve_forever,
                                 daemon=True).start()
                self.addCleanup(httpd.server_close)
                self.addCleanup(httpd.shutdown)
                base = f"http://127.0.0.1:{httpd.server_address[1]}"
                with mock.patch.object(mod, "UI_TOKEN", TOKEN):
                    req = urllib.request.Request(
                        f"{base}/api/state",
                        headers={"X-Sidecar-Token": TOKEN},
                    )
                    with urllib.request.urlopen(req, timeout=5) as api_resp:
                        self.assertEqual(api_resp.status, 200)
                        state = json.loads(api_resp.read().decode("utf-8"))
                    ap = state["actor_policy"]
                    self.assertEqual(ap["verdict_filename"], exp_verdict)
                    self.assertEqual(ap["address_review_workflow"], exp_wf)
                    self.assertEqual(ap["address_review_label"], exp_label)
                    self.assertEqual(ap["can_mutate_remote"], exp_remote)
                    self.assertEqual(ap["can_review_gerrit"], exp_rev)
                    self.assertEqual(ap["allow_remote_gerrit_staging"],
                                     exp_remote)

                    with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
                        html = resp.read().decode("utf-8")
                    self.assertIn(exp_verdict, html)
                    self.assertIn(exp_wf, html)
                    self.assertIn(exp_label, html)

    def test_sidecar_loads_index_html_lazily_and_errors_actionably_when_missing(
        self,) -> None:
        sidecar_dir = self.temp_dir / "isolated_sidecar"
        sidecar_dir.mkdir(parents=True)
        isolated_server = sidecar_dir / "server.py"
        shutil.copy2(SIDECAR_SERVER, isolated_server)
        shutil.copy2(
            Path(__file__).resolve().parents[1] / "src" / "core" / "web" /
            "security.py",
            sidecar_dir / "web_security.py",
        )
        (sidecar_dir / "libs_catalog.json").write_text("[]", encoding="utf-8")

        import sys

        before = dict(sys.modules)

        def _restore_sys_modules() -> None:
            for mod_name in set(sys.modules) - set(before):
                sys.modules.pop(mod_name, None)
            sys.modules.update(before)

        self.addCleanup(_restore_sys_modules)
        spec = importlib.util.spec_from_file_location(
            "sidecar_missing_index_test",
            isolated_server,
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        missing_html = sidecar_dir / "index.html"
        self.assertEqual(mod.INDEX_HTML_PATH, missing_html)
        with self.assertRaises(FileNotFoundError) as cm:
            mod._render_harness_index_html()
        self.assertIn("emu-dev-cli harness install", str(cm.exception))
        self.assertIn(str(missing_html), str(cm.exception))

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), mod.HarnessSidecarHandler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        base = f"http://127.0.0.1:{httpd.server_address[1]}"

        with self.assertRaises(urllib.error.HTTPError) as http_err:
            urllib.request.urlopen(f"{base}/index.html", timeout=5)
        self.assertEqual(http_err.exception.code, 500)
        err_payload = json.loads(http_err.exception.read().decode("utf-8"))
        self.assertIn("emu-dev-cli harness install", err_payload["error"])

        missing_html.write_text(
            "<html>__VERDICT_FILENAME__|__ADDRESS_REVIEW_LABEL__</html>",
            encoding="utf-8",
        )
        with urllib.request.urlopen(f"{base}/", timeout=5) as ok_resp:
            self.assertEqual(ok_resp.status, 200)
            rendered = ok_resp.read().decode("utf-8")
        self.assertIn("<html>", rendered)
        self.assertNotIn("__VERDICT_FILENAME__", rendered)


if __name__ == "__main__":
    unittest.main()
