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
"""Unit tests for `ui_request_helpers` and `/api/gerrit/swarm-status` query parsing."""

from __future__ import annotations

from http.server import ThreadingHTTPServer
import json
import threading
import unittest
from unittest.mock import MagicMock, patch
import urllib.parse
import urllib.request

from commands.gerrit.handlers.ui_handler import make_gerrit_ui_handler
from commands.gerrit.handlers.ui_request_helpers import (
    MAX_SWARM_REVISION_QUERY_ENTRIES,
    NON_CR_VOTE_LABEL_KEYS,
    OPTIONAL_VOTE_LABEL_KEYS,
    coerce_vote_flag,
    extract_code_question_kwargs,
    extract_extra_vote_labels,
    extract_optional_vote_labels,
    parse_swarm_revisions_query,
)
from core.web.router import WebRequest

_FULL_SHA_LOWER = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
_FULL_SHA_UPPER = _FULL_SHA_LOWER.upper()


class ParseSwarmRevisionsQueryTest(unittest.TestCase):
    """Covers `parse_swarm_revisions_query` validation, normalization, and bounds."""

    def test_empty_and_whitespace_inputs_return_empty_dict(self) -> None:
        self.assertEqual(parse_swarm_revisions_query(""), {})
        self.assertEqual(parse_swarm_revisions_query("   , ,  "), {})

    def test_valid_pairs_and_uppercase_hex_normalization(self) -> None:
        parsed = parse_swarm_revisions_query(
            f" 123 : ABCDEF1 , 456:{_FULL_SHA_UPPER}, "
            "7890123456789012:0123456789abcdef0123456789ABCDEF "
        )
        self.assertEqual(
            parsed,
            {
                "123": "abcdef1",
                "456": _FULL_SHA_LOWER,
                "7890123456789012": "0123456789abcdef0123456789abcdef",
            },
        )

    def test_duplicate_cl_key_keeps_latest_valid_value_lowercased(self) -> None:
        parsed = parse_swarm_revisions_query("123:AAAABBB,123:CCCCDDD")
        self.assertEqual(parsed, {"123": "ccccddd"})

    def test_rejects_malformed_traversal_underscore_and_out_of_range_entries(
        self,
    ) -> None:
        bad_pairs = (
            "no-colon",
            ":abcdef1",
            "123:",
            "123:abc:def1234",
            "abc:a1b2c3d",
            "12345678901234567:a1b2c3d",  # 17 digits (> 16 max)
            "123:a1b2c3",  # 6 hex chars (< 7 min)
            f"123:{'a' * 65}",  # 65 hex chars (> 64 max)
            "123:not-hex!",
            "43888111:99999999_deadbeef",  # underscore slug cross-CL spoofing
            "43888111:../../etc/passwd",  # path traversal
            "43888111:foo/deadbeef",
            "43888111:foo\\deadbeef",
            "43888111:deadbeef_1",
            "43888111_1:deadbeef",
            "１２３:deadbeef",  # full-width Unicode digits (non-ASCII)
            "456:deadbeef测试",
            "789:deadbee",  # valid 7-char hex right next to bad pairs
            f"901:{'F' * 64}",  # valid 64-char uppercase hex boundary
        )
        self.assertEqual(
            parse_swarm_revisions_query(",".join(bad_pairs)),
            {
                "789": "deadbee",
                "901": "f" * 64,
            },
        )

    def test_enforces_max_entries_cap_after_skipping_invalid_pairs(self) -> None:
        invalid_prefix = ["bad", "11:99_deadbeef", "22:../../x"]
        valid_pairs = [
            f"{i}:A1B2C3D{i:03X}"
            for i in range(1, MAX_SWARM_REVISION_QUERY_ENTRIES + 25)
        ]
        parsed = parse_swarm_revisions_query(
            ",".join([*invalid_prefix, *valid_pairs])
        )
        self.assertEqual(len(parsed), MAX_SWARM_REVISION_QUERY_ENTRIES)
        self.assertEqual(parsed["1"], "a1b2c3d001")
        self.assertNotIn(str(MAX_SWARM_REVISION_QUERY_ENTRIES + 1), parsed)


class VoteAndQuestionHelpersTest(unittest.TestCase):
    """Covers vote-label constants, coercion helpers, and question extraction."""

    def test_label_key_constants_are_consistent(self) -> None:
        self.assertIn("verified", OPTIONAL_VOTE_LABEL_KEYS)
        self.assertIn("presubmit_verified", OPTIONAL_VOTE_LABEL_KEYS)
        self.assertTrue(
            set(OPTIONAL_VOTE_LABEL_KEYS).issubset(NON_CR_VOTE_LABEL_KEYS)
        )
        self.assertIn("autosubmit", NON_CR_VOTE_LABEL_KEYS)
        self.assertIn("presubmit_ready", NON_CR_VOTE_LABEL_KEYS)
        self.assertNotIn("code_review", NON_CR_VOTE_LABEL_KEYS)

    def test_extract_optional_vote_labels(self) -> None:
        extracted = extract_optional_vote_labels(
            {
                "verified": 1,
                "presubmit_verified": "2",
                "lint": 0,
                "owners_override": None,
                "ignored_key": 99,
            }
        )
        self.assertEqual(set(extracted.keys()), set(OPTIONAL_VOTE_LABEL_KEYS))
        self.assertEqual(extracted["verified"], 1)
        self.assertEqual(extracted["presubmit_verified"], 2)
        self.assertEqual(extracted["lint"], 0)
        self.assertIsNone(extracted["owners_override"])
        self.assertIsNone(extracted["trust"])
        with self.assertRaises(ValueError):
            extract_optional_vote_labels({"verified": "bad"})

    def test_extract_extra_vote_labels(self) -> None:
        self.assertEqual(extract_extra_vote_labels({}), {})
        self.assertEqual(extract_extra_vote_labels({"labels": "not-a-dict"}), {})
        self.assertEqual(extract_extra_vote_labels({"labels": None}), {})
        extracted = extract_extra_vote_labels(
            {
                "labels": {
                    "Verified": "1",
                    "Custom-Label": -1,
                    "Bad-Value": "nope",
                    "Null-Value": None,
                    42: 2,
                }
            }
        )
        self.assertEqual(
            extracted,
            {"Verified": 1, "Custom-Label": -1, "42": 2},
        )

    def test_extract_code_question_kwargs_primary_and_fallback_keys(self) -> None:
        req_full = WebRequest.from_post(
            "/api/gerrit/code-question",
            body={
                "cl": 43994052,
                "file_path": "src/demo_测试.py",
                "line": 10,
                "start_line": 12,
                "end_line": 18,
                "code_snippet": "return 1  # 🚀",
                "question": "Why 测试_🚀_é?",
                "side": "PARENT",
                "conversationId": "conv-123",
                "projectId": "proj-1",
                "threadId": "thr-9",
                "function_name": "  parse_fn  ",
                "viewer": "  dev@google.com  ",
            },
        )
        self.assertEqual(
            extract_code_question_kwargs(req_full),
            {
                "cl_number": 43994052,
                "file_path": "src/demo_测试.py",
                "start_line": 12,
                "end_line": 18,
                "code_snippet": "return 1  # 🚀",
                "question": "Why 测试_🚀_é?",
                "side": "PARENT",
                "conversation_id": "conv-123",
                "project_id": "proj-1",
                "thread_id": "thr-9",
                "function_name": "parse_fn",
                "viewer_email": "dev@google.com",
            },
        )

        req_aliases = WebRequest.from_post(
            "/api/gerrit/code-question",
            body={
                "cl": "44000915",
                "file": "a/b.cc",
                "line": 7,
                "code": "int x = 0;",
                "question": "Is zero ok?",
                "functionName": "  init  ",
                "author": "reviewer@google.com",
            },
        )
        self.assertEqual(
            extract_code_question_kwargs(req_aliases),
            {
                "cl_number": "44000915",
                "file_path": "a/b.cc",
                "start_line": 7,
                "end_line": 7,
                "code_snippet": "int x = 0;",
                "question": "Is zero ok?",
                "side": "REVISION",
                "conversation_id": None,
                "project_id": None,
                "thread_id": None,
                "function_name": "init",
                "viewer_email": "reviewer@google.com",
            },
        )

        req_minimal = WebRequest.from_post("/api/gerrit/code-question", body={})
        minimal = extract_code_question_kwargs(req_minimal)
        self.assertNotIn("viewer_email", minimal)
        self.assertEqual(minimal["start_line"], 1)
        self.assertEqual(minimal["end_line"], 1)
        self.assertEqual(minimal["side"], "REVISION")

    def test_coerce_vote_flag(self) -> None:
        self.assertIs(coerce_vote_flag(True), True)
        self.assertIs(coerce_vote_flag(False), False)
        self.assertIsNone(coerce_vote_flag(None))
        self.assertEqual(coerce_vote_flag(1), 1)
        self.assertEqual(coerce_vote_flag("2"), 2)
        with self.assertRaises(ValueError):
            coerce_vote_flag("invalid")


class SwarmStatusHandlerQueryForwardingTest(unittest.TestCase):
    """Covers `ui_handler.get_swarm_status` forwarding parsed `revisions=revs`."""

    def _get_json(self, port: int, query: str) -> dict[str, object]:
        url = f"http://127.0.0.1:{port}/api/gerrit/swarm-status?{query}"
        with urllib.request.urlopen(url, timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def test_get_swarm_status_forwards_lowercased_revisions_and_drops_invalid(
        self,
    ) -> None:
        mock_service = MagicMock()
        mock_service.default_viewer = "dev@google.com"
        mock_service.get_swarm_statuses.return_value = {
            "43994052": {"state": "running"}
        }

        with patch(
            "commands.gerrit.handlers.ui_handler.get_gerrit_ui_template_version",
            return_value="ver123456789",
        ):
            handler_cls = make_gerrit_ui_handler(mock_service, ui_token="tok-s")
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                # Uppercase hex is normalized to lowercase before forwarding;
                # malformed / underscore / traversal pairs are stripped.
                raw_revs = urllib.parse.quote(
                    f"43994052:{_FULL_SHA_UPPER},"
                    "43994053:99999999_deadbeef,"
                    "43994054:../../etc",
                    safe=":,",
                )
                payload = self._get_json(
                    port,
                    f"cls=43994052,43994053&revs={raw_revs}&token=tok-s",
                )
                self.assertEqual(payload["ui_version"], "ver123456789")
                self.assertEqual(
                    payload["statuses"], {"43994052": {"state": "running"}}
                )
                mock_service.get_swarm_statuses.assert_called_once_with(
                    ["43994052", "43994053"],
                    revisions={"43994052": _FULL_SHA_LOWER},
                )

                # Missing `?revs=` calls `get_swarm_statuses(cl_list)` without kwarg.
                mock_service.get_swarm_statuses.reset_mock()
                self._get_json(port, "cls=43994052&token=tok-s")
                mock_service.get_swarm_statuses.assert_called_once_with(
                    ["43994052"]
                )

                # Invalid-only `?revs=` resolves to `{}` and omits `revisions` kwarg.
                mock_service.get_swarm_statuses.reset_mock()
                only_bad = urllib.parse.quote(
                    "43994052:99999999_deadbeef,abc:1234567,43994052:../bad",
                    safe=":,",
                )
                self._get_json(
                    port, f"cls=43994052&revs={only_bad}&token=tok-s"
                )
                mock_service.get_swarm_statuses.assert_called_once_with(
                    ["43994052"]
                )
            finally:
                httpd.shutdown()
                httpd.server_close()


if __name__ == "__main__":
    unittest.main()
