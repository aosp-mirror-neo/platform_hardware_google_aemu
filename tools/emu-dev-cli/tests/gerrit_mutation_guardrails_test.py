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
"""Comprehensive unit tests for `CL 1c-1` guardrails & REST classifiers."""

from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from commands.harness.command_rewrite import rewrite_command_if_needed
from commands.harness.constants import HookDecision, HookEvent
from commands.harness.curl_authority import (
    RestTargetCategory,
    authority_is_opaque_or_globbed,
    canonicalize_authority_host,
    canonicalize_authority_host_with_port,
    classify_protected_host,
    has_control_chars,
    mentions_protected_host_in_spec,
    parse_curl_url,
    parse_header_authority,
    try_extract_static_host_category,
)
from commands.harness.curl_option_specs import (
    CurlTransferUnit,
    tokenize_curl_units,
)
from commands.harness.curl_rest_classifier import (
    CurlRestRequestClassifier,
    classify_rest_invocation,
    is_curl_executable,
    is_gob_curl_executable,
)
from commands.harness.curl_rest_method import (
    resolve_effective_method,
    unit_authority_headers,
    unit_targets_protected_or_dynamic_host,
)
from commands.harness.curl_route_matcher import (
    GERRIT_AUTONOMOUS_MUTATION_ROUTES,
    match_gerrit_autonomous_route,
    split_raw_gerrit_path,
    validate_and_decode_segment,
    validate_gerrit_readonly_path,
    verify_review_notify_owner_payload,
)
from commands.harness.external_cli_guards import (
    evaluate_chat_cli_command,
    evaluate_critique_command,
    evaluate_gerrilla_command,
)
from commands.harness import git_global_scan
from commands.harness.gerrit_cli_guards import evaluate_gerrit_subcommand
from commands.harness.gerrit_mutation_guardrails import (
    evaluate_gerrit_mutation_command,)
from commands.harness.git_global_scan import scan_git_global_tokens
from commands.harness.guardrails import (
    dispatch_hook_event,
    evaluate_gerrit_command,
    evaluate_git_commit_command,
)
from commands.harness.ledger import SessionLedgerStore
from commands.harness.publish_rewrite_offset import (
    find_gerrit_publish_insert_offset,
)
from commands.harness.upload_guardrails import (
    evaluate_upload_command,
    first_regex_group,
    resolve_command_cwd,
    resolve_command_repo_dir,
)
from commands.harness.upload_command_paths import (
    extract_emu_repo_arg,
    try_resolve_relative_path,
)
from commands.harness.upload_segment_checks import (
    check_commit_segment_security,
    check_git_global_dynamic_tokens,
    check_git_role_email_override,
    check_global_segment_security,
    check_repo_global_dynamic_tokens,
    git_segment_abs_repo_flags,
    git_segment_has_explicit_abs_repo,
    track_windows_cd_shadow,
    validate_upload_segment,
)
from commands.harness.upload_sibling_policy import (
    DEFAULT_SIBLING_POLICY,
    UploadSegmentKind,
    classify_upload_segment,
    contains_actor_policy_flag,
    extract_windows_cd_slash_d_target,
    has_file_writing_redirect,
    is_absolute_path_literal,
    is_safe_printf_builtin,
    is_static_cd_builtin,
    is_static_git_help,
    is_static_repo_help,
    is_sudo_protected_executable,
    is_write_redirect,
    normalize_exe_base,
    strip_emu_cli_globals,
)
from core import architecture_policies as ap
from core.actor_policy import ActorKind, ActorPolicy, StateGateMode
from core.shell_lexer import lex_shell_command
from core.shell_segments import ScannedShellSegment, iter_normalized_shell_segments

_HUMAN = ActorPolicy.for_testing(
    actor_kind=ActorKind.HUMAN,
    can_mutate_remote=False,
    state_gate_mode=StateGateMode.ADVISORY,
)
_HUMAN_LOCKED = _HUMAN.with_overrides(disable_remote_mutation=True)
_AMBIGUOUS = ActorPolicy.for_testing(
    actor_kind=ActorKind.AMBIGUOUS,
    can_mutate_remote=False,
    state_gate_mode=StateGateMode.ENFORCE,
)
_AUTO_ENFORCE = ActorPolicy.for_testing(
    actor_kind=ActorKind.AUTONOMOUS_AGENT,
    can_mutate_remote=True,
    state_gate_mode=StateGateMode.ENFORCE,
)
_AUTO_ADVISORY = ActorPolicy.for_testing(
    actor_kind=ActorKind.AUTONOMOUS_AGENT,
    can_mutate_remote=True,
    state_gate_mode=StateGateMode.ADVISORY,
)
_GERRIT_HOST = "https://googleplex-android-review.git.corp.google.com"
_AOSP_HOST = "https://android-review.googlesource.com"
_GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "Test User",
    "GIT_AUTHOR_EMAIL": "test@google.com",
    "GIT_COMMITTER_NAME": "Test User",
    "GIT_COMMITTER_EMAIL": "test@google.com",
}


class CurlAuthorityTest(unittest.TestCase):
    """Tests strict authority canonicalization, headers, URL parsing, and globs."""

    def test_canonicalize_authority_valid_and_ports(self) -> None:
        self.assertEqual(
            canonicalize_authority_host_with_port(
                "ANDROID-REVIEW.GOOGLESOURCE.COM.:443"),
            ("android-review.googlesource.com", 443, None),
        )
        self.assertEqual(
            canonicalize_authority_host("android-review.googlesource.com."),
            ("android-review.googlesource.com", None),
        )
        self.assertEqual(
            canonicalize_authority_host_with_port("localhost:1"),
            ("localhost", 1, None),
        )
        self.assertEqual(
            canonicalize_authority_host_with_port("127.0.0.1:65535"),
            ("127.0.0.1", 65535, None),
        )
        self.assertEqual(
            canonicalize_authority_host_with_port("[2001:db8:0:0::1]:8443"),
            ("[2001:db8::1]", 8443, None),
        )
        self.assertEqual(
            canonicalize_authority_host("[::1]"),
            ("[::1]", None),
        )
        self.assertEqual(
            canonicalize_authority_host(
                "android-review\uff0egooglesource\u3002com\uff61"),
            ("android-review.googlesource.com", None),
        )
        host, err = canonicalize_authority_host("bücher.example")
        self.assertIsNone(err)
        self.assertEqual(host, "xn--bcher-kva.example")

    def test_canonicalize_authority_rejects_invalid_and_evasion(self) -> None:
        bad_cases = (
            "",
            "android-review.googlesource.com:443.",
            "android-review.googlesource.com:0",
            "android-review.googlesource.com:0443",
            "android-review.googlesource.com:65536",
            "android-review.googlesource.com:",
            "android-review.googlesource.com:abc",
            "user@android-review.googlesource.com",
            "user:pass@android-review.googlesource.com:443",
            "evil.com\\@android-review.googlesource.com",
            "evil.com\\foo",
            "a\x00b.com",
            "a\nb.com",
            "a\x7fb.com",
            "foo:bar:baz",
            "[::1",
            "[]",
            "[::1%eth0]",
            "[not-ipv6]",
            "[::1]extra",
            "[::1]:bad",
            "bad]host",
            "bad[host",
            ".leading-dot.com",
            "double..dot.com",
            "trailing-double..",
            "a\uff0e\uff0eb.com",
            "bad label.com",
            "bad$host.com",
            "-starts-dash.com",
            "ends-dash-.com",
            ".",
            "a" * 64 + ".com",
            ".".join(["a" * 50] * 6),
            "bad\ud800.com",
        )
        for raw in bad_cases:
            with self.subTest(raw=raw):
                host, err = canonicalize_authority_host(raw)
                self.assertIsNone(host)
                self.assertIsNotNone(err)
        self.assertIsNone(
            canonicalize_authority_host(None)[0])  # type: ignore[arg-type]
        self.assertTrue(has_control_chars("x\x00y"))
        self.assertFalse(has_control_chars("abc"))

    def test_classify_protected_host_taxonomy(self) -> None:
        self.assertIsNone(classify_protected_host(""))
        self.assertIsNone(classify_protected_host("example.com"))
        self.assertIsNone(classify_protected_host("notgooglesource.com"))
        self.assertEqual(
            classify_protected_host("googlesource.com"),
            RestTargetCategory.GERRIT,
        )
        self.assertEqual(
            classify_protected_host("android-review.googlesource.com"),
            RestTargetCategory.GERRIT,
        )
        self.assertEqual(
            classify_protected_host(
                "googleplex-android-review.git.corp.google.com"),
            RestTargetCategory.GERRIT,
        )
        self.assertEqual(
            classify_protected_host("git.corp.google.com"),
            RestTargetCategory.GERRIT,
        )
        self.assertEqual(
            classify_protected_host("r.android.com"),
            RestTargetCategory.GERRIT,
        )
        self.assertEqual(
            classify_protected_host("critique.corp.google.com"),
            RestTargetCategory.CRITIQUE,
        )
        self.assertEqual(
            classify_protected_host("critique-ng.corp.google.com"),
            RestTargetCategory.CRITIQUE,
        )
        self.assertEqual(
            classify_protected_host("b.corp.google.com"),
            RestTargetCategory.BUGANIZER,
        )
        self.assertEqual(
            classify_protected_host("issuetracker.google.com"),
            RestTargetCategory.BUGANIZER,
        )
        self.assertEqual(
            classify_protected_host("chat.googleapis.com"),
            RestTargetCategory.CHAT,
        )
        self.assertEqual(
            classify_protected_host("dynamite.corp.google.com"),
            RestTargetCategory.CHAT,
        )

    def test_parse_header_authority(self) -> None:
        self.assertEqual(
            parse_header_authority("Accept: application/json"),
            (None, None, None),
        )
        self.assertEqual(
            parse_header_authority(
                "Host: ANDROID-REVIEW.GOOGLESOURCE.COM.:443"),
            ("host", "android-review.googlesource.com", None),
        )
        self.assertEqual(
            parse_header_authority(":authority: critique.corp.google.com"),
            (":authority", "critique.corp.google.com", None),
        )
        for bad in (
                "Host:",
                "Host:   ",
                "Host;",
                ":authority:",
                ":authority;",
                ":authority",
                "Host: bad\r\nX: y",
                "Accept: ok\nInjected: bad",
                "Host: user@android-review.googlesource.com",
        ):
            with self.subTest(bad=bad):
                name, host, err = parse_header_authority(bad)
                self.assertIsNotNone(name)
                self.assertIsNone(host)
                self.assertIsNotNone(err)

    def test_parse_curl_url_and_globbing(self) -> None:
        p, err = parse_curl_url(
            "HTTPS://android-review.googlesource.com:443/a/changes/123?o=ALL#f")
        self.assertIsNone(err)
        assert p is not None
        self.assertEqual(p.scheme, "https")
        self.assertEqual(p.canonical_host, "android-review.googlesource.com")
        self.assertEqual(p.raw_path, "/a/changes/123")
        self.assertEqual(p.query, "o=ALL")
        self.assertEqual(p.fragment, "f")

        p2, err2 = parse_curl_url(
            "android-review.googlesource.com:443/a/changes/123")
        self.assertIsNone(err2)
        assert p2 is not None
        self.assertEqual(p2.canonical_host, "android-review.googlesource.com")

        p3, err3 = parse_curl_url("http://[::1]:8080/health")
        self.assertIsNone(err3)
        assert p3 is not None
        self.assertEqual(p3.canonical_host, "[::1]")

        _, err_esc = parse_curl_url(r"https://example.com/a/\{x\}")
        self.assertIsNone(err_esc)
        _, err_glob = parse_curl_url("https://example.com/{a,b}")
        self.assertIsNotNone(err_glob)
        _, err_glob2 = parse_curl_url("https://example.com/[1-5]")
        self.assertIsNotNone(err_glob2)
        p_globoff, err_go = parse_curl_url("https://example.com/{a,b}",
                                           globoff=True)
        self.assertIsNone(err_go)
        self.assertIsNotNone(p_globoff)

        for bad_url in (
                "",
                "https://example.com/has space",
                "file:///etc/passwd",
                "ftp://example.com/x",
                "bad://",
                "://example.com",
                "javascript:alert(1)",
                "https://evil.com\\@android-review.googlesource.com/x",
                "https://user@android-review.googlesource.com/x",
                "https://example.com:443./x",
        ):
            with self.subTest(bad_url=bad_url):
                parsed, perr = parse_curl_url(bad_url)
                self.assertIsNone(parsed)
                self.assertIsNotNone(perr)

        self.assertEqual(
            try_extract_static_host_category("https://$HOST/x"),
            (None, None, True),
        )
        self.assertEqual(
            try_extract_static_host_category(
                "https://user@android-review.googlesource.com/x")[1],
            RestTargetCategory.GERRIT,
        )
        self.assertEqual(
            mentions_protected_host_in_spec(
                "example.com:443:android-review.googlesource.com:443"),
            RestTargetCategory.GERRIT,
        )
        self.assertIsNone(
            mentions_protected_host_in_spec("example.com:443:127.0.0.1:443"))


class CurlRouteMatcherTest(unittest.TestCase):
    """Tests Gerrit `RestApiServlet` exact path splitting and route allowlist."""

    def test_all_9_allowlisted_routes_match_with_and_without_a_prefix(
            self) -> None:
        self.assertEqual(len(GERRIT_AUTONOMOUS_MUTATION_ROUTES), 9)
        cases = (
            ("POST", "/changes/123/revisions/current/review"),
            ("POST",
             "/a/changes/platform%2Fhardware%2Fgoogle%2Faemu~43823532/revisions/1/review"
            ),
            ("POST", "/changes/123/reviewers"),
            ("POST", "/a/changes/proj%2Fsub~main~Iabcd/reviewers"),
            ("DELETE", "/changes/123/reviewers/alice%40google.com"),
            ("POST", "/a/changes/123/reviewers/alice%40google.com/delete"),
            ("POST", "/changes/123/attention"),
            ("DELETE", "/a/changes/123/attention/456"),
            ("POST", "/changes/123/attention/alice%2B1%40google.com/delete"),
            ("PUT", "/a/changes/123/topic"),
            ("DELETE", "/changes/123/topic"),
            ("POST", "/a/changes/123/hashtags"),
        )
        for method, path in cases:
            with self.subTest(method=method, path=path):
                route, msg = match_gerrit_autonomous_route(method, path)
                self.assertIsNotNone(route, msg=msg)

    def test_denies_traversal_double_encoding_slashes_and_blocked_routes(
            self) -> None:
        denied = (
            ("POST", ""),
            ("POST", "/"),
            ("POST", "changes/123/reviewers"),
            ("POST", "/a"),
            ("POST", "/a/a/changes/123/reviewers"),
            ("POST", "/%61/changes/123/reviewers"),
            ("POST", "/changes//123/reviewers"),
            ("POST", "/changes/123/reviewers/"),
            ("POST", "/changes"),
            ("POST", "/changes/123/submit"),
            ("POST", "/changes/123/revisions/current/submit"),
            ("POST", "/changes/123/abandon"),
            ("PUT", "/changes/123/edit/foo.cc"),
            ("POST", "/changes/123/edit:publish"),
            ("PUT", "/changes/123/message"),
            ("POST", "/changes/123:message"),
            ("POST", "/changes/123:move"),
            ("POST", "/changes/123/move"),
            ("POST", "/changes/123/revisions/current/cherrypick"),
            ("POST", "/changes/123/revert"),
            ("POST", "/changes/123/merge"),
            ("POST", "/changes/123/rebase"),
            ("POST", "/changes/123:rebase"),
            ("PUT", "/projects/aemu/branches/main"),
            ("POST", "/projects/aemu/branches/main"),
            ("DELETE", "/projects/aemu/tags/v1"),
            ("POST", "/changes/123/topic"),
            ("PUT", "/changes/123/hashtags"),
            ("DELETE", "/a/changes/123/reviewers/.."),
            ("DELETE", "/a/changes/123/reviewers/%2e%2e"),
            ("DELETE", "/a/changes/123/reviewers/%2E"),
            ("DELETE", "/a/changes/123/reviewers/.%2E"),
            ("POST", "/changes/123/reviewers/../submit"),
            ("POST", "/changes/123/reviewers/alice%252f/delete"),
            ("POST", "/changes/123/reviewers/alice%00/delete"),
            ("POST", "/changes/123/reviewers/alice%5c/delete"),
            ("POST", "/changes/123/reviewers/alice%5C/delete"),
            ("POST", "/changes/123/reviewers/alice\\b/delete"),
            ("POST", "/changes/123/reviewers/alice%2Fbob/delete"),
            ("POST", "/changes/123/revisions/cur%2frent/review"),
            ("POST", "/changes%2F123/reviewers"),
            ("POST", "/changes/123/r%65viewers"),
            ("POST", "/changes/foo%2F..%2Fbar/reviewers"),
            ("POST", "/changes/foo%2F%2Fbar/reviewers"),
            ("POST", "/changes/%FF/reviewers"),
            ("POST", "/changes/%2/reviewers"),
            ("POST", "/changes/123\x00/reviewers"),
            ("POST", "/changes/123/reviewers/a%0Ab/delete"),
            ("POST", "/changes/123/reviewers/a%20b/delete"),
        )
        for method, path in denied:
            with self.subTest(method=method, path=path):
                route, _ = match_gerrit_autonomous_route(method, path)
                self.assertIsNone(route)

        self.assertIsNone(
            validate_and_decode_segment("", allow_encoded_slash=False)[0])
        self.assertIsNone(
            validate_and_decode_segment("a\nb", allow_encoded_slash=False)[0])
        self.assertIsNone(
            validate_and_decode_segment("a\\b", allow_encoded_slash=False)[0])
        self.assertIsNone(split_raw_gerrit_path("/a\x00b")[0])
        self.assertIsNone(split_raw_gerrit_path("/a\\b")[0])

        self.assertIsNone(validate_gerrit_readonly_path(""))
        self.assertIsNone(validate_gerrit_readonly_path("/"))
        self.assertIsNone(validate_gerrit_readonly_path("/a/changes/"))
        self.assertIsNotNone(validate_gerrit_readonly_path("bad"))
        self.assertIsNotNone(validate_gerrit_readonly_path("/a\nb"))
        self.assertIsNotNone(validate_gerrit_readonly_path("/a\\b"))
        self.assertIsNotNone(validate_gerrit_readonly_path("/a//b"))
        self.assertIsNotNone(validate_gerrit_readonly_path("/a/%2e%2e/b"))

    def test_verify_review_notify_owner_payload(self) -> None:
        self.assertTrue(
            verify_review_notify_owner_payload(['{"notify":"OWNER"}'])[0])
        for bad in (
            [],
            [""],
            ["not-json"],
            ["[]"],
            ['{"message":"LGTM"}'],
            ['{"notify":"ALL"}'],
            ['{"a":1}', '{"notify":"OWNER"}'],
        ):
            with self.subTest(bad=bad):
                self.assertFalse(verify_review_notify_owner_payload(bad)[0])


class CurlTokenizerAndClassifierTest(unittest.TestCase):
    """Tests `CurlOptionSpec` tokenizer and `CurlRestRequestClassifier`."""

    def test_clustered_flags_and_next_units(self) -> None:
        units = tokenize_curl_units([
            "-sSL",
            "https://android-review.googlesource.com/a/changes/123/detail",
            "--next",
            "-sSI",
            "--url=https://android-review.googlesource.com/a/changes/456/detail",
            "-:",
            "-sSGd",
            "q=status:open",
            "https://android-review.googlesource.com/a/changes/",
            "--",
            "https://example.com/literal",
        ])
        self.assertEqual(len(units), 3)
        self.assertTrue(units[0].has_location)
        self.assertTrue(units[1].has_head)
        self.assertTrue(units[2].has_get)
        self.assertEqual(len(units[2].urls), 2)

        c_units = tokenize_curl_units(["-s:x", "https://example.com"])
        self.assertEqual(len(c_units), 2)
        self.assertTrue(c_units[1].unknown_flags)

        u_miss = tokenize_curl_units(["-X"])
        self.assertTrue(u_miss[0].unknown_flags)
        u_miss_l = tokenize_curl_units(["--header"])
        self.assertTrue(u_miss_l[0].unknown_flags)
        u_unk_s = tokenize_curl_units(["-sSZ", "https://example.com"])
        self.assertTrue(u_unk_s[0].unknown_flags)
        u_unk_l = tokenize_curl_units(["--totally-unknown-flag"])
        self.assertTrue(u_unk_l[0].unknown_flags)
        u_dyn_l = tokenize_curl_units(["--$FLAG"], dynamic_indices={0})
        self.assertTrue(u_dyn_l[0].unknown_flags)

        u_at = tokenize_curl_units([
            "-H",
            "@hdrs.txt",
            "--data=@body.json",
            "--data-raw=@raw.txt",
            "--data-binary=@bin.dat",
            "--data-urlencode",
            "name@secret.txt",
            "--url-query",
            "k@secret.txt",
            "--json",
            "@j.json",
            "-F",
            "f=@upload.bin",
            "-w",
            "@fmt.txt",
            "-b",
            "@cookie.txt",
            "-p",
            "-u",
            "dyn",
        ],
                                   dynamic_indices={19})
        self.assertGreaterEqual(len(u_at[0].at_file_reasons), 9)
        self.assertTrue(u_at[0].denied_reasons)
        self.assertTrue(u_at[0].has_dynamic_flag_value)

        u_den = tokenize_curl_units([
            "--connect-to",
            "a:443:b:443",
            "--resolve=c:443:1.2.3.4",
            "--proxy-insecure",
            "https://example.com",
            "--proxy-header=X: 1",
            "--socks5",
            "127.0.0.1:1080",
            "--expand-url=https://example.com",
            "--variable",
            "X=1",
            "--location-trusted",
            "--proto-redir",
            "https",
            "-K",
            "cfg.txt",
            "-xproxy:8080",
            "--connect-to",
        ])
        self.assertTrue(u_den[0].denied_reasons)
        self.assertTrue(u_den[0].opaque_denied_reasons)

        self.assertTrue(CurlTransferUnit(index=0).is_empty())

    def test_effective_method_precedence_and_conflicts(self) -> None:
        clf = CurlRestRequestClassifier()
        self.assertTrue(is_curl_executable("curl"))
        self.assertTrue(is_curl_executable("gob-curl.py"))
        self.assertFalse(is_curl_executable(None))
        self.assertFalse(is_gob_curl_executable(None))
        self.assertFalse(is_gob_curl_executable("curl"))
        self.assertTrue(is_gob_curl_executable("gob_curl"))
        self.assertIsNone(clf.classify_invocation("echo", ["hi"], _HUMAN))

        self.assertEqual(
            resolve_effective_method(tokenize_curl_units(["-T", "f"])[0])[:2],
            ("PUT", True),
        )
        self.assertEqual(
            resolve_effective_method(tokenize_curl_units(["-F", "a=b"])[0])[:2],
            ("POST", True),
        )
        self.assertEqual(
            resolve_effective_method(tokenize_curl_units(["--json",
                                                          "{}"])[0])[:2],
            ("POST", True),
        )
        self.assertEqual(
            resolve_effective_method(
                tokenize_curl_units(["--data-binary", "x"])[0])[:2],
            ("POST", True),
        )
        self.assertEqual(
            resolve_effective_method(tokenize_curl_units(["-I"])[0])[:2],
            ("HEAD", False),
        )
        self.assertEqual(
            resolve_effective_method(
                tokenize_curl_units(["-G", "-d", "q=1"])[0])[:2],
            ("GET", False),
        )
        self.assertEqual(
            resolve_effective_method(tokenize_curl_units([])[0])[:2],
            ("GET", False),
        )

        for bad_args in (
            ["-G", "-T", "f"],
            ["-G", "-F", "a=b"],
            ["-G", "--json", "{}"],
            ["-G", "--data-binary", "x"],
            ["-G", "-X", "GET"],
            ["-G", "-I"],
            ["-I", "-T", "f"],
            ["-I", "-F", "a=b"],
            ["-I", "--json", "{}"],
            ["-I", "--data-binary", "x"],
            ["-I", "-d", "q=1"],
            ["-I", "-X", "HEAD"],
            ["-X", "GET", "-d", "q=1"],
            ["-X", ""],
            ["-X", "BAD METHOD"],
            ["-X", "$M"],
        ):
            with self.subTest(bad_args=bad_args):
                m, _, err = resolve_effective_method(
                    tokenize_curl_units(bad_args)[0])
                self.assertIsNone(m)
                self.assertIsNotNone(err)

        hdr_unit = tokenize_curl_units(
            ["-H", "Host: a.com", "-H", ":authority: b.com"])[0]
        self.assertIsNotNone(unit_authority_headers(hdr_unit)[1])
        dyn_hdr = tokenize_curl_units(["-H", "$H"], dynamic_indices={1})[0]
        self.assertIsNotNone(unit_authority_headers(dyn_hdr)[1])
        self.assertTrue(
            unit_targets_protected_or_dynamic_host(
                tokenize_curl_units(
                    ["-H", "Host: user@android-review.googlesource.com"])[0],
                is_gob_curl=False,
            )[0])

    def test_classifier_human_and_autonomous_policies(self) -> None:
        clf = CurlRestRequestClassifier()
        for exe, args in (
            ("gob-curl", ["-sSL", f"{_GERRIT_HOST}/a/changes/123/comments"]),
            ("gob-curl", ["-sSI", f"{_AOSP_HOST}/a/changes/123/detail"]),
            ("gob-curl", [
                "-sSG",
                "-d",
                "q=status:open",
                "--data-urlencode",
                "owner=alice@google.com",
                f"{_AOSP_HOST}/a/changes/",
            ]),
            ("curl", [
                "-sS",
                "-H",
                "Host: android-review.googlesource.com.:443",
                f"{_AOSP_HOST}/a/changes/123/detail",
            ]),
            ("gob-curl", ["--help"]),
        ):
            for pol in (_HUMAN, _AMBIGUOUS, _AUTO_ENFORCE):
                with self.subTest(exe=exe, args=args, pol=pol.actor_kind.value):
                    v = clf.classify_invocation(exe, args, pol)
                    if args == ["--help"]:
                        self.assertIsNone(v)
                    else:
                        self.assertIsNotNone(v)
                        self.assertTrue(v[0], msg=str(v))  # type: ignore[index]

        self.assertIsNone(
            clf.classify_invocation(
                "curl",
                ["-s", "-X", "POST", "http://localhost:8080/health"],
                _HUMAN,
            ))

        for pol in (_HUMAN_LOCKED, _AMBIGUOUS):
            for exe, args in (
                ("gob-curl",
                 ["-T", "f.txt", f"{_AOSP_HOST}/a/changes/123/topic"]),
                ("gob-curl",
                 ["-F", "a=b", f"{_AOSP_HOST}/a/changes/123/reviewers"]),
                ("gob-curl",
                 ["--json", "{}", f"{_AOSP_HOST}/a/changes/123/attention"]),
                ("gob-curl",
                 ["-d", "x=1", f"{_AOSP_HOST}/a/changes/123/hashtags"]),
                ("gob-curl",
                 ["-X", "DELETE", f"{_AOSP_HOST}/a/changes/123/topic"]),
                ("gob-curl", [
                    "-X", "POST", "-d", '{"notify":"OWNER","message":"ok"}',
                    f"{_AOSP_HOST}/a/changes/123/revisions/current/review"
                ]),
            ):
                v = clf.classify_invocation(exe, args, pol)
                with self.subTest(pol=pol.actor_kind.value,
                                  locked=pol.remote_mutation_disabled,
                                  exe=exe, args=args):
                    self.assertIsNotNone(v)
                    self.assertFalse(v[0])  # type: ignore[index]

        for pol in (_HUMAN, _HUMAN_LOCKED, _AMBIGUOUS):
            for exe, args in (
                ("gob-curl",
                 ["-X", "POST", f"{_AOSP_HOST}/a/changes/123/ready"]),
                ("gob-curl", [
                    "-X", "POST", "-d", '{"message":"ok"}',
                    f"{_AOSP_HOST}/a/changes/123/revisions/current/review"
                ]),
                ("gob-curl", [
                    "-X", "POST", "-d", '{"notify":"ALL","message":"ok"}',
                    f"{_AOSP_HOST}/a/changes/123/revisions/current/review"
                ]),
                ("curl",
                 ["-X", "POST",
                  "https://critique.corp.google.com/api/comment"]),
                ("curl",
                 ["-X", "PATCH", "https://b.corp.google.com/api/issues/1"]),
                ("curl", [
                    "-X", "POST",
                    "https://chat.googleapis.com/v1/spaces/x/messages"
                ]),
                ("curl", ["-K", "hidden.cfg"]),
                ("curl", ["--config=hidden.cfg"]),
                ("curl", ["--variable=U=x"]),
                ("curl", ["--expand-url=https://example.com"]),
                ("curl", [
                    "-X", "POST", "--connect-to",
                    "ex.com:443:android-review.googlesource.com:443",
                    "https://ex.com/a/changes/1/submit"
                ]),
                ("curl", [
                    "-H", "Host: android-review.googlesource.com",
                    "https://127.0.0.1/a/changes/1/detail"
                ]),
                ("curl", [
                    "-H", ":authority: chat.googleapis.com",
                    "https://127.0.0.1/v1/messages"
                ]),
                ("curl", [
                    "-s",
                    "https://user@android-review.googlesource.com/a/changes/1"
                ]),
                ("curl", [
                    "-s",
                    "https://android-review.googlesource.com:443./a/changes/1"
                ]),
                ("gob-curl",
                 ["--unix-socket", "/tmp/s.sock", f"{_AOSP_HOST}/a/changes/1"]),
                ("gob-curl",
                 ["--abstract-unix-socket", "s", f"{_AOSP_HOST}/a/changes/1"]),
                ("gob-curl", [
                    "--resolve", "android-review.googlesource.com:443:1.1.1.1",
                    f"{_AOSP_HOST}/a/changes/1"
                ]),
                ("gob-curl",
                 ["-x", "http://proxy:8080", f"{_AOSP_HOST}/a/changes/1"]),
                ("gob-curl", [
                    "--socks5-hostname", "127.0.0.1:1080",
                    f"{_AOSP_HOST}/a/changes/1"
                ]),
                ("gob-curl",
                 ["--location-trusted", f"{_AOSP_HOST}/a/changes/1"]),
                ("gob-curl",
                 ["--proto-redir", "http", f"{_AOSP_HOST}/a/changes/1"]),
                ("gob-curl", [f"{_AOSP_HOST}/a/changes/{{1,2}}/detail"]),
                ("gob-curl", ["-sS"]),
                ("curl", [
                    "-s", "https://ex.com", "--next", "-X", "POST",
                    f"{_AOSP_HOST}/a/changes/1/submit"
                ]),
            ):
                v = clf.classify_invocation(exe, args, pol)
                with self.subTest(pol=pol.actor_kind.value, exe=exe, args=args):
                    self.assertIsNotNone(v)
                    self.assertFalse(v[0])  # type: ignore[index]

        for pol in (_HUMAN, _AUTO_ENFORCE):
            ok_review = clf.classify_invocation(
                "gob-curl",
                [
                    "-X",
                    "POST",
                    "-d",
                    '{"notify":"OWNER","message":"ok"}',
                    f"{_AOSP_HOST}/a/changes/platform%2Fhardware%2Fgoogle%2Faemu~43823532/revisions/current/review",
                ],
                pol,
            )
            self.assertTrue(ok_review and ok_review[0], msg=ok_review)
            bad_redir = clf.classify_invocation(
                "gob-curl",
                [
                    "-L",
                    "-X",
                    "POST",
                    "-d",
                    '{"reviewer":"a@g.com"}',
                    f"{_AOSP_HOST}/a/changes/123/reviewers",
                ],
                pol,
            )
            self.assertFalse(bad_redir[0])  # type: ignore[index]
        bad_chat = clf.classify_invocation(
            "curl",
            ["-X", "POST", "https://chat.googleapis.com/v1/spaces/s/messages"],
            _AUTO_ENFORCE,
        )
        self.assertFalse(bad_chat[0])  # type: ignore[index]
        ok_adv = clf.classify_invocation(
            "curl",
            ["-X", "POST", "https://chat.googleapis.com/v1/spaces/s/messages"],
            _AUTO_ADVISORY,
        )
        self.assertTrue(ok_adv and ok_adv[0])
        bad_adv_rev = clf.classify_invocation(
            "gob-curl",
            [
                "-X", "POST", "-d", '{"message":"hi"}',
                f"{_AOSP_HOST}/a/changes/1/revisions/current/review"
            ],
            _AUTO_ADVISORY,
        )
        self.assertFalse(bad_adv_rev[0])  # type: ignore[index]

        self.assertFalse(
            classify_rest_invocation(f"{_AOSP_HOST}/a/changes/1", "", False,
                                     False, _HUMAN).allowed)
        self.assertFalse(
            classify_rest_invocation("https://example.com/$X", "GET", False,
                                     False, _HUMAN).allowed)
        self.assertFalse(
            classify_rest_invocation(
                "https://example.com/x",
                "GET",
                False,
                False,
                _HUMAN,
                header_hosts=[("host", "android-review.googlesource.com")],
            ).allowed)
        self.assertTrue(
            classify_rest_invocation("https://example.com/x", "POST", True,
                                     False, _HUMAN).allowed)
        self.assertFalse(
            classify_rest_invocation(f"{_AOSP_HOST}/a/changes/1", "POST", False,
                                     True, _HUMAN).allowed)
        self.assertFalse(
            classify_rest_invocation(f"{_AOSP_HOST}/a/changes/1", "GET", True,
                                     False, _HUMAN).allowed)
        self.assertFalse(
            classify_rest_invocation(f"{_AOSP_HOST}/a//changes", "GET", False,
                                     False, _HUMAN).allowed)
        self.assertFalse(
            clf.classify_invocation(
                "gob-curl",
                ["-u", "tok", f"{_AOSP_HOST}/a/changes/1"],
                _HUMAN,
                dynamic_indices={1},
            )[0])  # type: ignore[index]
        self.assertFalse(
            clf.classify_invocation(
                "gob-curl",
                ["-G", "-d", "q=$Q", f"{_AOSP_HOST}/a/changes/"],
                _HUMAN,
                dynamic_indices={2},
            )[0])  # type: ignore[index]
        self.assertFalse(
            clf.classify_invocation(
                "gob-curl",
                [f"{_AOSP_HOST}/a/changes/$ID"],
                _HUMAN,
                dynamic_indices={0},
            )[0])  # type: ignore[index]
        self.assertFalse(
            clf.classify_invocation(
                "gob-curl",
                [
                    f"{_AOSP_HOST}/a/changes/1/detail",
                    "--next",
                    "-X",
                    "POST",
                    f"{_AOSP_HOST}/a/changes/1/submit",
                ],
                _AUTO_ENFORCE,
            )[0])  # type: ignore[index]


class GerritCliAndMutationGuardrailsTest(unittest.TestCase):
    """Tests CLI mutations, `--actor-policy`, `sudo`, indirect exec, and taint."""

    def test_blocks_actor_policy_sudo_indirect_depth_and_dynamic(self) -> None:
        self.assertIsNone(
            evaluate_gerrit_mutation_command("", actor_policy=_HUMAN))
        self.assertIsNone(
            evaluate_gerrit_mutation_command("command -v gerrit && FOO=bar",
                                             actor_policy=_HUMAN))
        for bad in (
                "emu-dev-cli --actor-policy=autonomous gerrit list",
                "emu-dev-cli gerrit list --actor-policy human",
                "sudo git status",
                "sudo repo upload --cbr -y .",
                "sudo gerrit list",
                "sudo critique readonly view --cl=1",
                "sudo gerrilla --help",
                "sudo gob-curl https://android-review.googlesource.com/a/changes/",
                "sudo curl https://example.com",
                "sudo emu-dev-cli status",
                "eval 'echo ok'",
                "source /tmp/script.sh",
                ". /tmp/script.sh",
                "env -S 'git status'",
                "xargs git status",
                "find . -exec git status {} +",
                "python3 -c 'print(1)'",
                "python3 -m http.server",
                "node -e 'console.log(1)'",
                "perl -e 'print 1'",
                "ruby -e 'puts 1'",
                "echo hi | sh",
                "sh < /tmp/script.sh",
                "$CMD push goog HEAD:refs/for/main",
                "GIT_DIR=$UNSET",
                "GIT_DIR=$UNSET git status",
                "GIT_CONFIG_KEY_0=foo git status",
        ):
            with self.subTest(bad=bad):
                v = evaluate_gerrit_mutation_command(bad,
                                                     actor_policy=_AUTO_ENFORCE)
                self.assertIsNotNone(v)
                self.assertFalse(v[0])  # type: ignore[index]

        deep = "echo " + "$(echo " * 10 + "x" + ")" * 10
        v_deep = evaluate_gerrit_mutation_command(deep, actor_policy=_HUMAN)
        self.assertIsNotNone(v_deep)
        self.assertFalse(v_deep[0])  # type: ignore[index]

    def test_dynamic_double_dash_flags_allowed_on_non_cli_commands(self) -> None:
        for pol in (_HUMAN, _AUTO_ENFORCE, _AMBIGUOUS):
            for ok_cmd in (
                'echo --"$X"',
                "git log --{oneline,stat}",
                "ls --a*",
                'git diff --"$OPT" HEAD',
            ):
                with self.subTest(pol=pol.actor_kind.value, ok_cmd=ok_cmd):
                    v = evaluate_gerrit_mutation_command(ok_cmd, actor_policy=pol)
                    self.assertTrue(v is None or v[0], msg=str(v))
                    u = evaluate_upload_command(ok_cmd, actor_policy=pol)
                    self.assertTrue(u is None or u[0], msg=str(u))
            for bad_cmd in (
                'emu-dev-cli --"$X" gerrit list',
                'gerrit --"$X" list',
                "emu-dev-cli --{actor-policy,json}=autonomous gerrit list",
                "gerrit --a* list",
            ):
                with self.subTest(pol=pol.actor_kind.value, bad_cmd=bad_cmd):
                    v = evaluate_gerrit_mutation_command(bad_cmd, actor_policy=pol)
                    self.assertIsNotNone(v)
                    self.assertFalse(v[0], msg=str(v))  # type: ignore[index]

    def test_gerrit_critique_gerrilla_and_chat_cli_matrix(self) -> None:
        for ok_cmd in (
                "gerrit list",
                "gerrit --help",
                "gerrit stack watch 123",
                "gerrit comments list 123",
                "emu-dev-cli --json -v gerrit list",
                "emu-dev-cli gerrit --help",
                "critique readonly view --cl=123",
                "critique --help",
                "critique",
                "critique status",
                "gerrilla --help",
                "gchat list",
                "gemini-agents-gchat readonly list",
                "gchat --help",
                "for x in a; do echo ok; done",
        ):
            with self.subTest(ok_cmd=ok_cmd):
                v = evaluate_gerrit_mutation_command(ok_cmd,
                                                     actor_policy=_HUMAN)
                self.assertTrue(v is None or v[0], msg=str(v))

        for review_cmd in (
                "gerrit reply 123",
                "emu-dev-cli --json gerrit reply 123",
                "emu-dev-cli gerrit upload 123",
                "emu-dev-cli gerrit stack sync",
                "gerrit comments publish --notify=OWNER 123",
                "gerrit comments resolve 123",
                "gerrit review 123",
                "gerrit comment 123",
                "gerrit resolve 123",
        ):
            with self.subTest(review_cmd=review_cmd):
                v_ok = evaluate_gerrit_mutation_command(review_cmd,
                                                        actor_policy=_HUMAN)
                self.assertIsNotNone(v_ok)
                self.assertTrue(v_ok[0], msg=str(v_ok))  # type: ignore[index]
                for pol in (_HUMAN_LOCKED, _AMBIGUOUS):
                    v_no = evaluate_gerrit_mutation_command(review_cmd,
                                                            actor_policy=pol)
                    self.assertIsNotNone(v_no)
                    self.assertFalse(v_no[0], msg=str(v_no))  # type: ignore[index]

        for deny_cmd in (
                "emu-dev-cli cr ping-for-review 123",
                "gerrit ping-for-review 123",
                "gerrit stack watch 123 --ping alice",
                "gerrit stack watch 123 --ping=alice",
                "gerrit stack watch 123 --ping-reviewers",
                "gerrit comments publish 123",
                "gerrit comments publish --notify=ALL 123",
                "gerrit messages post 123 hi",
                "gerrit vote 123 Code-Review+1",
                "gerrit submit 123",
                "gerrit abandon 123",
                "gerrilla 123",
                "python3 /tmp/gerrilla.py 123",
                "python3 /tmp/gob-curl.py -X POST https://android-review.googlesource.com/a/changes/1/submit",
                "critique mutate post-comment --cl=123",
                "gchat send --space s --text hi",
                "gemini-agents-gchat post hi",
        ):
            with self.subTest(deny_cmd=deny_cmd):
                v = evaluate_gerrit_mutation_command(deny_cmd,
                                                     actor_policy=_HUMAN)
                self.assertIsNotNone(v)
                self.assertFalse(v[0])  # type: ignore[index]

        self.assertTrue(
            evaluate_gerrit_mutation_command(
                "gerrit reply 123",
                actor_policy=_AUTO_ENFORCE)[0])  # type: ignore[index]
        self.assertTrue(
            evaluate_gerrit_mutation_command(
                "gerrit stack watch 123 --ping alice",
                actor_policy=_AUTO_ENFORCE)[0])  # type: ignore[index]
        self.assertTrue(
            evaluate_gerrit_mutation_command(
                "gerrit comments publish --notify OWNER 123",
                actor_policy=_AUTO_ENFORCE)[0])  # type: ignore[index]
        self.assertFalse(
            evaluate_gerrit_mutation_command(
                "gerrit comments publish --notify=ALL 123",
                actor_policy=_AUTO_ENFORCE)[0])  # type: ignore[index]
        self.assertFalse(
            evaluate_gerrit_mutation_command(
                "gerrit comments publish --notify",
                actor_policy=_AUTO_ENFORCE)[0])  # type: ignore[index]
        self.assertFalse(
            evaluate_gerrit_mutation_command(
                "gerrit submit 123",
                actor_policy=_AUTO_ENFORCE)[0])  # type: ignore[index]
        self.assertTrue(
            evaluate_gerrit_mutation_command(
                "gerrit submit 123",
                actor_policy=_AUTO_ADVISORY)[0])  # type: ignore[index]
        self.assertTrue(
            evaluate_gerrit_mutation_command(
                "critique mutate post-comment",
                actor_policy=_AUTO_ENFORCE)[0])  # type: ignore[index]
        self.assertTrue(
            evaluate_gerrit_mutation_command(
                "gerrilla 123",
                actor_policy=_AUTO_ENFORCE)[0])  # type: ignore[index]
        self.assertTrue(
            evaluate_gerrit_mutation_command(
                "gchat send hi",
                actor_policy=_AUTO_ENFORCE)[0])  # type: ignore[index]
        bad_lead = evaluate_gerrit_subcommand(
            "gerrit",
            ScannedShellSegment(raw_text="gerrit", start=0, end=6),
            ["--foo"],
            _HUMAN,
            allow_missing_notify_rewrite=False,
        )
        self.assertIsNotNone(bad_lead)
        self.assertFalse(bad_lead[0])  # type: ignore[index]
        bad_flag_cmd = evaluate_gerrit_command(
            "gerrit --flag list", actor_policy=_HUMAN)
        self.assertIsNotNone(bad_flag_cmd)
        self.assertFalse(bad_flag_cmd[0])  # type: ignore[index]
        self.assertTrue(
            evaluate_gerrit_command(
                "gerrit comments publish 123 -- --not-a-flag",
                actor_policy=_AUTO_ENFORCE,
                allow_missing_notify_rewrite=True,
            )[0])  # type: ignore[index]
        chained = ("gerrit comments publish --notify=OWNER 123 && "
                   "gerrit vote 456 Code-Review=1")
        self.assertFalse(
            evaluate_gerrit_mutation_command(
                chained, actor_policy=_AUTO_ENFORCE)[0])  # type: ignore[index]
        self.assertIsNone(evaluate_critique_command(["--help"], _HUMAN))
        self.assertIsNone(evaluate_gerrilla_command(["--help"], _HUMAN))
        self.assertIsNone(evaluate_chat_cli_command("gchat", ["status"],
                                                    _HUMAN))
        self.assertIsNone(
            evaluate_gerrit_mutation_command("emu-dev-cli status",
                                             actor_policy=_HUMAN))


class CommandRewriteAndPreToolOrderTest(unittest.TestCase):
    """Tests post-guardrail, segment-anchored `rewrite_command_if_needed`."""

    def test_rewrite_skips_human_gerrit_lookup_and_quoted_strings(self) -> None:
        self.assertIsNone(rewrite_command_if_needed("", actor_policy=_HUMAN))
        for ro_pol in (_HUMAN_LOCKED, _AMBIGUOUS):
            self.assertIsNone(
                rewrite_command_if_needed("gerrit comments publish 43134925",
                                          actor_policy=ro_pol))
        self.assertEqual(
            rewrite_command_if_needed(
                "gerrit comments publish 43134925",
                actor_policy=_HUMAN,
            )[0],  # type: ignore[index]
            "gerrit comments publish --notify=OWNER 43134925",
        )
        self.assertEqual(
            rewrite_command_if_needed(
                "gerrit comments publish 1 && gerrit comments publish 2",
                actor_policy=_AUTO_ENFORCE,
            )[0],  # type: ignore[index]
            "gerrit comments publish --notify=OWNER 1 && "
            "gerrit comments publish --notify=OWNER 2",
        )
        self.assertEqual(
            rewrite_command_if_needed(
                "emu-dev-cli --json gerrit comments publish 99",
                actor_policy=_AUTO_ENFORCE,
            )[0],  # type: ignore[index]
            "emu-dev-cli --json gerrit comments publish --notify=OWNER 99",
        )
        for untouched in (
                "command -v bazel",
                "command -V gerrit",
                "bazel build //x:y",
                "bazel $SUB //x:y",
                "bazel test --test_output=all //x:y",
                "bazel test --test_output errors //x:y",
                "gerrit comments publish --help",
                "gerrit comments publish --notify=OWNER 1",
                "gerrit comments publish --notify ALL 1",
                'git commit -m "fix(h): mention gerrit comments publish"',
                'grep "gerrit comments publish" docs/',
                "bash -c 'gerrit comments publish 1'",
        ):
            with self.subTest(untouched=untouched):
                self.assertIsNone(
                    rewrite_command_if_needed(untouched,
                                              actor_policy=_AUTO_ENFORCE))
        seg = list(
            iter_normalized_shell_segments("gerrit comments publish 1"))[0]
        self.assertIsNotNone(
            find_gerrit_publish_insert_offset("gerrit comments publish 1", seg))
        self.assertIsNone(
            rewrite_command_if_needed("gerrit comments publish 1",
                                      actor_policy=_HUMAN_LOCKED))
        self.assertIsNone(
            rewrite_command_if_needed("gerrit comments publish 1",
                                      actor_policy=_AMBIGUOUS))
        self.assertIsNotNone(
            rewrite_command_if_needed("gerrit comments publish 1",
                                      actor_policy=_HUMAN))
        self.assertIsNotNone(
            rewrite_command_if_needed("gerrit comments publish 1",
                                      actor_policy=_AUTO_ENFORCE))

    def test_pre_tool_denies_before_rewrite(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = SessionLedgerStore(base_dir=Path(td))
            out = dispatch_hook_event(
                HookEvent.PRE_TOOL.value,
                {
                    "conversationId": "c-order",
                    "toolCall": {
                        "name": "run_command",
                        "args": {
                            "CommandLine":
                                'gerrit comments publish 1 && git commit -m "wip"',
                        },
                    },
                },
                store=store,
                actor_policy=_AUTO_ENFORCE,
            )
            self.assertEqual(out["decision"], HookDecision.DENY.value)
            self.assertNotIn("overwrite", out)

            nested_out = dispatch_hook_event(
                HookEvent.PRE_TOOL.value,
                {
                    "conversationId": "c-nested",
                    "toolCall": {
                        "name": "run_command",
                        "args": {
                            "CommandLine": "bash -c 'gerrit comments publish 1'"
                        },
                    },
                },
                store=store,
                actor_policy=_AUTO_ENFORCE,
            )
            self.assertEqual(nested_out["decision"], HookDecision.DENY.value)


class UploadGuardrailsAndSiblingPolicyTest(unittest.TestCase):
    """Tests closed `SiblingSegmentSafetyPolicy`, `PushOptionPolicy`, & taint."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.repo = self.base / "repo"
        self.repo.mkdir()
        subprocess.run(
            ["git", "init", "-b", "main"],
            cwd=str(self.repo),
            check=True,
            capture_output=True,
        )
        (self.repo / "a.txt").write_text("hi\n", encoding="utf-8")
        subprocess.run(
            ["git", "add", "a.txt"],
            cwd=str(self.repo),
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                "git",
                "commit",
                "-m",
                "docs(a): Init\n\nBody.\n\nBug: 1\nTest: unit\n"
                "Change-Id: I1234567890abcdef1234567890abcdef12345678",
            ],
            cwd=str(self.repo),
            env=_GIT_ENV,
            check=True,
            capture_output=True,
        )
        base_oid = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(self.repo),
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        ).stdout.strip()
        subprocess.run(
            ["git", "remote", "add", "goog",
             "https://googleplex-android.googlesource.com/platform/test"],
            cwd=str(self.repo),
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "update-ref", "refs/remotes/goog/main", base_oid],
            cwd=str(self.repo),
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "config", "branch.main.remote", "goog"],
            cwd=str(self.repo),
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "config", "branch.main.merge", "refs/heads/main"],
            cwd=str(self.repo),
            check=True,
            capture_output=True,
        )
        self.cache_root = self.base / "cache"
        (self.repo / "foo.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(
            ["git", "add", "foo.py"],
            cwd=str(self.repo),
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                "git",
                "commit",
                "-m",
                "feat(a): Add foo\n\nBody.\n\nBug: 1\nTest: unit\n"
                "Change-Id: Iaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            ],
            cwd=str(self.repo),
            env=_GIT_ENV,
            check=True,
            capture_output=True,
        )
        first = evaluate_upload_command(
            f'cd "{self.repo}" && repo upload --cbr -y .',
            review_swarm_cache_root=self.cache_root,
            actor_policy=_HUMAN,
        )
        self.assertIsNotNone(first)
        self.assertFalse(first[0])  # type: ignore[index]
        out_dir = next(p for p in self.cache_root.iterdir() if p.is_dir())
        (out_dir / "local_review_verdict.json").write_text(
            json.dumps({
                "notify": "OWNER",
                "comments": {}
            }),
            encoding="utf-8",
        )

    def test_prohibited_remote_plumbing_blocked_without_upload(self) -> None:
        for cmd in (
                "git send-pack origin HEAD:refs/heads/main",
                "git-send-pack origin HEAD:refs/heads/main",
                "git http-push origin",
                "git receive-pack /tmp/r",
                "git daemon --export-all",
                "git status && git send-pack origin HEAD:refs/heads/main",
        ):
            with self.subTest(cmd=cmd):
                v = evaluate_upload_command(cmd, actor_policy=_AUTO_ENFORCE)
                self.assertIsNotNone(v)
                self.assertFalse(v[0])  # type: ignore[index]

    def test_closed_sibling_policy_allows_safe_and_denies_unsafe(self) -> None:
        safe_cmds = (
            f'cd "{self.repo}" && true && : && echo ok && printf hi && '
            "command -v git && git status && git diff && "
            "git checkout -- foo.py && git restore --worktree foo.py && "
            "repo status && emu-dev-cli status && emu-dev-cli gerrit list && "
            "emu-dev-cli gerrit stack status && emu-dev-cli workflow list && "
            "emu-dev-cli harness status && emu-dev-cli docs lint && "
            "emu-dev-cli tidy check && emu-dev-cli source-directory list && "
            "grep x foo.py && X=1 && git push goog HEAD:refs/for/main",
            f'pushd "{self.repo}" && popd && git -C "{self.repo}" push goog HEAD:refs/for/main',
            f'cd "{self.repo}" && git log -1 >/dev/null 2>&1 && '
            "git push goog HEAD:refs/for/main",
        )
        for cmd in safe_cmds:
            with self.subTest(safe_cmd=cmd):
                v = evaluate_upload_command(
                    cmd,
                    review_swarm_cache_root=self.cache_root,
                    default_cwd=self.repo,
                    actor_policy=_HUMAN,
                )
                self.assertIsNotNone(v)
                self.assertTrue(v[0], msg=str(v))  # type: ignore[index]

        unsafe_cmds = (
            f'f() {{ git -C "{self.repo}" push goog HEAD:refs/for/main; }}; '
            f'git -C "{self.repo}" commit --amend --no-edit && f',
            f'cd "{self.repo}" && repo upload --cbr -y . && rm -f foo.py',
            f'cd "{self.repo}" && git restore --staged foo.py && repo upload --cbr -y .',
            f'cd "{self.repo}" && git checkout -b newbr && repo upload --cbr -y .',
            f'cd "{self.repo}" && echo x > a.txt && repo upload --cbr -y .',
            f'cd "{self.repo}" && emu-dev-cli tidy fix && repo upload --cbr -y .',
            f'cd "{self.repo}" && emu-dev-cli docs lint --fix && repo upload --cbr -y .',
            f'cd "{self.repo}" && emu-dev-cli gerrit comments publish 1 && repo upload --cbr -y .',
            f'cd "{self.repo}" && for i in 1; do true; done && repo upload --cbr -y .',
            f'cd "{self.repo}" && repo sync . && repo upload --cbr -y .',
            f'cd "{self.repo}" && git push goog HEAD:refs/for/main && touch x',
        )
        for cmd in unsafe_cmds:
            with self.subTest(unsafe_cmd=cmd):
                v = evaluate_upload_command(
                    cmd,
                    review_swarm_cache_root=self.cache_root,
                    default_cwd=self.repo,
                    actor_policy=_HUMAN,
                )
                self.assertIsNotNone(v)
                self.assertFalse(v[0])  # type: ignore[index]

    def test_push_option_policy_and_prohibited_modes_and_repo_flags(
            self) -> None:
        ok_push = (
            f'git -C "{self.repo}" push '
            "-o wip -o private -o remove-private -o nokeycheck "
            "-o topic=my-t -o hashtag=h1 -o ht=h2 -o r=alice@g.com "
            "-o cc=bob@g.com -o notify=OWNER -o l=Presubmit-Ready+1 "
            "goog HEAD:refs/for/main%notify=NONE,label=Presubmit-Ready+1")
        self.assertTrue(
            evaluate_upload_command(
                ok_push,
                review_swarm_cache_root=self.cache_root,
                actor_policy=_HUMAN,
            )[0])  # type: ignore[index]
        ok_repo = (f'cd "{self.repo}" && repo --no-pager upload --cbr -y '
                   "--wip --private --no-emails --topic=my-t --ht=h1 "
                   "--re=alice@g.com --cc=bob@g.com -l Presubmit-Ready+1 .")
        self.assertTrue(
            evaluate_upload_command(
                ok_repo,
                review_swarm_cache_root=self.cache_root,
                actor_policy=_HUMAN,
            )[0])  # type: ignore[index]

        for bad in (
                f'git -C "{self.repo}" push --all goog',
                f'git -C "{self.repo}" push --branches goog',
                f'git -C "{self.repo}" push --mirror goog',
                f'git -C "{self.repo}" push --tags goog',
                f'git -C "{self.repo}" push --delete goog main',
                f'git -C "{self.repo}" push goog :refs/heads/main',
                f'git -C "{self.repo}" push goog ^HEAD:refs/for/main',
                f'git -C "{self.repo}" push goog main',
                f'git -C "{self.repo}" push goog',
                f'git -C "{self.repo}" push goog HEAD:refs/for/main HEAD:refs/heads/main',
                f'git -C "{self.repo}" push --receive-pack=evil goog HEAD:refs/for/main',
                f'git -C "{self.repo}" push --exec=evil goog HEAD:refs/for/main',
                f'git -C "{self.repo}" -c http.extraheader="X: 1" push goog HEAD:refs/for/main',
                f'git -C "{self.repo}" --config-env=a.b=ENV push goog HEAD:refs/for/main',
                f'git -C "{self.repo}" -c user.email=groupagent-bot@google.com status',
                f'git -C "{self.repo}" -c "$K=$V" status',
                f'git -C "{self.repo}" --git-dir "$D" status',
                f'git -C "{self.repo}" push -o label=Code-Review+2 goog HEAD:refs/for/main',
                f'git -C "{self.repo}" push -o ready goog HEAD:refs/for/main',
                f'git -C "{self.repo}" push -o submit goog HEAD:refs/for/main',
                f'git -C "{self.repo}" push -o publish-comments goog HEAD:refs/for/main',
                f'git -C "{self.repo}" push -o notify=ALL goog HEAD:refs/for/main',
                f'git -C "{self.repo}" push goog HEAD:refs/for/main%m=hi',
                f'git -C "{self.repo}" push goog HEAD:refs/for/main%attention=alice',
                f'git -C "{self.repo}" push goog HEAD:refs/for/main%$OPT',
                f'git -C "{self.repo}" -c push.pushOption=submit push goog HEAD:refs/for/main',
                f'cd "{self.repo}" && repo upload --cbr -y --ready .',
                f'cd "{self.repo}" && repo upload --cbr -y -l Code-Review+2 .',
                f'cd "{self.repo}" && repo upload --cbr -y --pd="desc" .',
                f'cd "{self.repo}" && repo upload --cbr -y -o submit .',
                f'cd "{self.repo}" && repo upload --cbr -y --topic="$T" .',
                f'cd "{self.repo}" && repo --bogus-flag upload .',
                f'cd "{self.repo}" && repo bogus-alias .',
                f'emu-dev-cli gerrit upload --repo "{self.repo}" -o submit',
                f'emu-dev-cli gerrit upload --repo="{self.repo}" --label=Code-Review+2',
                f'emu-dev-cli flakiness fix --upload --push-option=ready',
                f'emu-dev-cli tidy fix --upload -l Code-Review+2',
                f'git -C "{self.repo}" push goog HEAD:refs/for/main && '
                f'git -C "{self.repo}" push goog HEAD:refs/for/main%submit',
        ):
            with self.subTest(bad=bad):
                v = evaluate_upload_command(
                    bad,
                    review_swarm_cache_root=self.cache_root,
                    actor_policy=_HUMAN,
                )
                self.assertIsNotNone(v)
                self.assertFalse(v[0])  # type: ignore[index]

    def test_tainted_cwd_and_enforce_bypass_rejection(self) -> None:
        with mock.patch.dict(os.environ, {"AEMU_SKIP_REVIEW_SWARM": "1"}):
            ok_adv = evaluate_upload_command(
                f'git -C "{self.repo}" push goog HEAD:refs/for/main',
                actor_policy=_HUMAN,
            )
            self.assertTrue(ok_adv and ok_adv[0])
            bad_enf = evaluate_upload_command(
                f'git -C "{self.repo}" push goog HEAD:refs/for/main',
                actor_policy=_AUTO_ENFORCE,
            )
            self.assertFalse(bad_enf[0])  # type: ignore[index]

        for bad in (
                'cd "$DIR" && git push goog HEAD:refs/for/main',
                'cd - && repo upload --cbr -y .',
                'cd "$DIR" && emu-dev-cli gerrit upload',
                'cd "$DIR" && mise presubmit',
        ):
            with self.subTest(bad=bad):
                v = evaluate_upload_command(
                    bad,
                    review_swarm_cache_root=self.cache_root,
                    actor_policy=_HUMAN)
                self.assertFalse(v[0])  # type: ignore[index]

        for bad_c in (
                'cd "$DIR" && git commit --amend --no-edit',
                'GIT_DIR=$X git commit --amend --no-edit',
                'git -c http.extraheader=X commit --amend --no-edit',
                'git -c "$K=$V" commit --amend --no-edit',
                'git -c user.email=groupagent-emu@google.com commit --amend --no-edit',
        ):
            with self.subTest(bad_c=bad_c):
                v = evaluate_git_commit_command(bad_c, actor_policy=_HUMAN)
                self.assertIsNotNone(v)
                self.assertFalse(v[0])  # type: ignore[index]

        ok_c = evaluate_git_commit_command(
            f'cd "$DIR" && git -C "{self.repo}" commit --amend --no-edit',
            actor_policy=_HUMAN,
        )
        self.assertTrue(ok_c and ok_c[0], msg=ok_c)

        self.assertIsNone(evaluate_upload_command("", actor_policy=_HUMAN))
        self.assertIsNone(evaluate_upload_command("   ", actor_policy=_HUMAN))
        self.assertEqual(resolve_command_repo_dir(f'cd "{self.repo}"'),
                         self.repo.resolve())
        self.assertEqual(normalize_exe_base(None), "")
        self.assertFalse(is_sudo_protected_executable(""))
        self.assertTrue(is_sudo_protected_executable("git-send-pack"))
        self.assertTrue(is_absolute_path_literal("C:\\work\\repo"))
        self.assertTrue(contains_actor_policy_flag(["--actor-policy=human"]))
        self.assertEqual(
            strip_emu_cli_globals(
                ["--log-file", "x.log", "--config=c", "status"]),
            (("status",), False),
        )
        self.assertEqual(
            extract_emu_repo_arg(["--repo=/tmp/r"]),
            "/tmp/r",
        )
        self.assertEqual(
            extract_emu_repo_arg(["--repo-dir", "/tmp/r2"]),
            "/tmp/r2",
        )
        win_segs = list(
            iter_normalized_shell_segments(
                f'cd /d "{self.repo}" & repo.cmd upload --cbr -y .',
                initial_cwd="/tmp",
            ))
        self.assertIsNotNone(extract_windows_cd_slash_d_target(win_segs[0]))
        shadow = track_windows_cd_shadow(win_segs, "/tmp")
        self.assertEqual(shadow[1][1], False)
        self.assertIsNotNone(classify_upload_segment(win_segs[1]))
        self.assertEqual(classify_upload_segment(win_segs[1]),
                         UploadSegmentKind.REPO_UPLOAD)
        self.assertFalse(is_static_cd_builtin(win_segs[1])[0])
        self.assertIsNone(
            validate_upload_segment(win_segs[1], UploadSegmentKind.REPO_UPLOAD,
                                    False, _HUMAN))
        self.assertIsNotNone(
            validate_upload_segment(win_segs[1], UploadSegmentKind.REPO_UPLOAD,
                                    True, _HUMAN))
        for gcmd, exp in (
            ("GIT_DIR=/abs/.git git status", True),
            ("git -C/abs status", True),
            ("git --git-dir=/abs/.git status", True),
            ("git status", False),
        ):
            with self.subTest(gcmd=gcmd):
                s = list(iter_normalized_shell_segments(gcmd))[0]
                self.assertEqual(git_segment_has_explicit_abs_repo(s), exp)
        self.assertIsNone(check_git_global_dynamic_tokens(win_segs[0]))
        self.assertIsNone(check_git_role_email_override(win_segs[0], _HUMAN))
        self.assertIsNone(
            check_commit_segment_security("echo hi",
                                          block_prefix="Blocked",
                                          initial_cwd="/tmp"))
        self.assertFalse(
            has_file_writing_redirect(
                list(iter_normalized_shell_segments("echo hi >&2"))
                [0].redirects))
        self.assertTrue(
            has_file_writing_redirect(
                list(iter_normalized_shell_segments("echo hi > out.txt"))
                [0].redirects))
        self.assertIsNotNone(
            DEFAULT_SIBLING_POLICY.check_sibling(
                list(iter_normalized_shell_segments("echo hi"))[0]))
        self.assertIsNone(
            check_global_segment_security(
                list(iter_normalized_shell_segments("command -v git"))[0],
                _HUMAN,
            ))


class ComprehensiveBranchCoverageTest(unittest.TestCase):
    """Closes remaining security, parser, and helper edge-case branches."""

    def test_curl_and_route_residual_branches(self) -> None:
        self.assertIsNotNone(
            mentions_protected_host_in_spec(
                "::android-review.googlesource.com::"))
        self.assertIsNotNone(validate_gerrit_readonly_path("//"))
        self.assertIsNotNone(validate_gerrit_readonly_path("/a//changes/1"))
        u_glob = tokenize_curl_units(
            ["-g", "--globoff", "https://example.com/{1,2}"])
        self.assertTrue(u_glob[0].has_globoff)
        u_bare_pfx = tokenize_curl_units(["--proxy-insecure"])
        self.assertTrue(u_bare_pfx[0].denied_reasons)
        u_bad_hdr = tokenize_curl_units(
            ["-H", "Host: user@android-review.googlesource.com"])
        _, h_err = unit_authority_headers(u_bad_hdr[0])
        self.assertIsNotNone(h_err)
        u_dyn_url = tokenize_curl_units(["$U"], dynamic_indices={0})
        in_scope, sc_err = unit_targets_protected_or_dynamic_host(
            u_dyn_url[0], is_gob_curl=False)
        self.assertTrue(in_scope)
        self.assertIsNotNone(sc_err)
        dec_no_notify = classify_rest_invocation(
            "https://android-review.googlesource.com/a/changes/1/revisions/1/review",
            "POST",
            True,
            False,
            _AUTO_ENFORCE,
            body_texts=('{"message":"hi"}',),
        )
        self.assertFalse(dec_no_notify.allowed)
        self.assertEqual(
            dec_no_notify.matched_route,
            "POST /changes/{id}/revisions/{rev}/review",
        )
        dec_gob = classify_rest_invocation(
            "https://mirror.example.internal/a/changes/1/submit",
            "POST",
            False,
            False,
            _AUTO_ENFORCE,
            is_gob_curl=True,
        )
        self.assertFalse(dec_gob.allowed)
        self.assertTrue(dec_gob.is_protected)
        dec_mismatch = classify_rest_invocation(
            "https://android-review.googlesource.com/a/changes/1",
            "GET",
            False,
            False,
            _HUMAN,
            header_hosts=(("Host", "other.example.com"),),
        )
        self.assertFalse(dec_mismatch.allowed)
        clf = CurlRestRequestClassifier()
        bad_hdr_res = clf.classify_invocation(
            "curl",
            [
                "-H",
                "Host: android-review.googlesource.com:badport",
                "https://android-review.googlesource.com/a/changes/1",
            ],
            _HUMAN,
        )
        self.assertIsNotNone(bad_hdr_res)
        self.assertFalse(bad_hdr_res[0])
        bad_method_res = clf.classify_invocation(
            "gob-curl",
            [
                "-G",
                "-T",
                "payload.bin",
                "https://android-review.googlesource.com/a/changes/1",
            ],
            _HUMAN,
        )
        self.assertIsNotNone(bad_method_res)
        self.assertFalse(bad_method_res[0])

    def test_gerrit_cli_help_bypasses_and_mutation_facade(self) -> None:
        for bypass in (
                "gerrit submit 12345 -- --help",
                "gerrit abandon 12345 -m --help",
                "gerrit --host https://android-review.googlesource.com vote 12345",
                "gerrit --host=https://android-review.googlesource.com vote 12345",
                "gerrit --host",
                "gerrit -v submit 12345",
                "critique --format json readonly mutate",
                "critique mutate --cl=123 -- --help",
                "gerrilla -- --help",
                "gchat send -m --help",
        ):
            with self.subTest(bypass=bypass):
                res = evaluate_gerrit_mutation_command(bypass,
                                                       actor_policy=_HUMAN)
                self.assertIsNotNone(res)
                self.assertFalse(res[0], msg=str(res))
        for reply_bypass in (
                "gerrit reply 12345 -- --help",
                "gerrit reply 12345 -m --help",
                "gerrit -v reply 12345",
        ):
            with self.subTest(reply_bypass=reply_bypass):
                locked_res = evaluate_gerrit_mutation_command(
                    reply_bypass, actor_policy=_HUMAN_LOCKED)
                self.assertIsNotNone(locked_res)
                self.assertFalse(locked_res[0], msg=str(locked_res))

        for ok_help in (
                "gerrit --help",
                "gerrit -v --help",
                "gerrit reply --help",
                "gerrit comments publish --help",
                "gerrit stack watch --no-rebase -- --ping",
                "critique --help",
                "critique readonly view --cl=123",
                "gerrilla --help",
                "gchat --help",
        ):
            with self.subTest(ok_help=ok_help):
                res = evaluate_gerrit_mutation_command(ok_help,
                                                       actor_policy=_HUMAN)
                self.assertIsNone(res, msg=str(res))

        ok_get = evaluate_gerrit_mutation_command(
            "gob-curl -g 'https://android-review.googlesource.com/a/changes/1'",
            actor_policy=_HUMAN,
        )
        self.assertIsNotNone(ok_get)
        self.assertTrue(ok_get[0])
        bad_post = evaluate_gerrit_mutation_command(
            "curl -sS https://example.com --url "
            "https://android-review.googlesource.com/a/changes/1/submit -X POST",
            actor_policy=_HUMAN,
        )
        self.assertIsNotNone(bad_post)
        self.assertFalse(bad_post[0])
        bad_py_dyn = evaluate_gerrit_mutation_command(
            "python3 /tmp/gob-curl.py $URL",
            actor_policy=_HUMAN,
        )
        self.assertIsNotNone(bad_py_dyn)
        self.assertFalse(bad_py_dyn[0])
        base_seg = list(iter_normalized_shell_segments("echo hi"))[0]
        fake_ind = replace(base_seg,
                           is_indirect_exec=True,
                           indirect_exec_reasons=())
        ind_res = evaluate_gerrit_mutation_command(
            "echo hi",
            actor_policy=_HUMAN,
            segments=(fake_ind,),
        )
        self.assertIsNotNone(ind_res)
        self.assertFalse(ind_res[0])
        res_long = evaluate_gerrit_mutation_command("gerrilla a b c d --help",
                                                    actor_policy=_HUMAN)
        self.assertIsNotNone(res_long)
        self.assertFalse(res_long[0])

    def test_command_rewrite_residual_branches(self) -> None:
        self.assertIsNone(
            rewrite_command_if_needed("emu-dev-cli status",
                                      actor_policy=_AUTO_ENFORCE))
        self.assertIsNone(
            rewrite_command_if_needed("gerrit comments",
                                      actor_policy=_AUTO_ENFORCE))
        self.assertIsNone(
            rewrite_command_if_needed("gerrit status 123",
                                      actor_policy=_AUTO_ENFORCE))
        gseg = list(
            iter_normalized_shell_segments("gerrit comments publish 12345"))[0]
        self.assertIsNone(
            find_gerrit_publish_insert_offset("gerrit comments xxxxxxx 12345",
                                              gseg))
        rw = rewrite_command_if_needed(
            "bazel --output_base=/tmp/b test //a:t",
            actor_policy=_HUMAN,
        )
        self.assertIsNotNone(rw)
        self.assertEqual(
            rw[0],
            "bazel --output_base=/tmp/b test --test_output=errors //a:t",
        )
        self.assertIsNone(
            rewrite_command_if_needed("bazel --version", actor_policy=_HUMAN))
        self.assertIsNone(
            rewrite_command_if_needed("bazel $SUB //a:t", actor_policy=_HUMAN))
        bseg = list(iter_normalized_shell_segments("bazel test //a:t"))[0]
        fake_bseg = replace(
            bseg,
            arg_tokens=(replace(bseg.arg_tokens[0],
                                unquoted_literal_value=None),),
        )
        self.assertIsNone(
            rewrite_command_if_needed(
                "bazel test //a:t",
                actor_policy=_HUMAN,
                segments=(fake_bseg,),
            ))
        self.assertIsNone(
            rewrite_command_if_needed(
                "bazel xxxx //a:t",
                actor_policy=_HUMAN,
                segments=(bseg,),
            ))

    def test_upload_sibling_policy_branches(self) -> None:
        self.assertTrue(
            has_file_writing_redirect(
                list(iter_normalized_shell_segments("echo hi >&out.log"))
                [0].redirects))
        for bad_cd in (
                "cd /x /tmp",
                "cd /d $DIR",
                "cd /d ~/repo",
                "cd /d *",
                "cd /d -",
        ):
            with self.subTest(bad_cd=bad_cd):
                s = list(iter_normalized_shell_segments(bad_cd))[0]
                self.assertIsNone(extract_windows_cd_slash_d_target(s))
        win_ok = list(iter_normalized_shell_segments('cd /d "/tmp/repo"'))[0]
        self.assertTrue(is_static_cd_builtin(win_ok)[0])
        for pcmd, ok in (
            ("popd", True),
            ("popd -n", True),
            ("popd +1", True),
            ("popd $IDX", False),
            ("popd badarg", False),
        ):
            with self.subTest(pcmd=pcmd):
                s = list(iter_normalized_shell_segments(pcmd))[0]
                self.assertEqual(is_static_cd_builtin(s)[0], ok)
        for ccmd, ok in (
            ("cd -L -- /tmp", True),
            ("pushd -n /tmp", True),
            ("cd -Z /tmp", False),
            ("cd", False),
            ("cd /tmp /var", False),
            ("cd ~/foo", False),
            ("cd /tmp/*", False),
            ("cd -", False),
        ):
            with self.subTest(ccmd=ccmd):
                s = list(iter_normalized_shell_segments(ccmd))[0]
                self.assertEqual(is_static_cd_builtin(s)[0], ok)
        s_glob = list(iter_normalized_shell_segments("cd /tmp/a"))[0]
        s_glob_bad = replace(
            s_glob,
            arg_tokens=(replace(
                s_glob.arg_tokens[0],
                has_quotes=False,
                has_unquoted_glob=False,
                unquoted_literal_value="/tmp/a*b",
            ),),
        )
        self.assertFalse(is_static_cd_builtin(s_glob_bad)[0])
        rem_ap, saw_ap = strip_emu_cli_globals(
            ["--actor-policy=autonomous", "status"])
        self.assertTrue(saw_ap)
        self.assertEqual(rem_ap, ("--actor-policy=autonomous", "status"))
        rem_dd, _ = strip_emu_cli_globals(["--", "status"])
        self.assertEqual(rem_dd, ("--", "status"))
        rem_unk, _ = strip_emu_cli_globals(["--unknown", "status"])
        self.assertEqual(rem_unk, ("--unknown", "status"))
        for hcmd in (
                "emu-dev-cli gerrit upload --help",
                "mise --help",
        ):
            with self.subTest(hcmd=hcmd):
                s = list(iter_normalized_shell_segments(hcmd))[0]
                self.assertIsNone(classify_upload_segment(s))
        s_emu_bypass = list(
            iter_normalized_shell_segments(
                "emu-dev-cli gerrit upload -- --help"))[0]
        self.assertEqual(
            classify_upload_segment(s_emu_bypass),
            UploadSegmentKind.EMU_GERRIT_UPLOAD,
        )
        for ecmd, ok in (
            ("emu-dev-cli --actor-policy=auto status", False),
            ("emu-dev-cli", True),
            ("emu-dev-cli --help", True),
            ("emu-dev-cli gerrit --help", True),
            ("emu-dev-cli gerrit stack bad", False),
            ("emu-dev-cli tidy fix a b c d --help", False),
        ):
            with self.subTest(ecmd=ecmd):
                s = list(iter_normalized_shell_segments(ecmd))[0]
                self.assertEqual(DEFAULT_SIBLING_POLICY.check_sibling(s)[0], ok)
        base = list(iter_normalized_shell_segments("echo hi"))[0]
        for bad_seg in (
                replace(base, exceeded_max_depth=True),
                replace(base, is_indirect_exec=True, indirect_exec_reasons=()),
                replace(base, wrapped_by_sudo=True),
                replace(base, env_is_tainted=True),
                replace(
                    base,
                    command_head=replace(base.command_head,
                                         has_dynamic_expansion=True),
                ),
        ):
            with self.subTest(bad_seg=bad_seg):
                self.assertFalse(
                    DEFAULT_SIBLING_POLICY.check_sibling(bad_seg)[0])
        g_plumb = list(iter_normalized_shell_segments("git send-pack o h"))[0]
        self.assertFalse(DEFAULT_SIBLING_POLICY.check_sibling(g_plumb)[0])
        g_cfg = list(
            iter_normalized_shell_segments(
                "git -c http.extraheader=x status"))[0]
        self.assertFalse(DEFAULT_SIBLING_POLICY.check_sibling(g_cfg)[0])
        r_unk = list(iter_normalized_shell_segments("repo --badflag status"))[0]
        self.assertFalse(DEFAULT_SIBLING_POLICY.check_sibling(r_unk)[0])

    def test_upload_segment_checks_and_guardrails_branches(self) -> None:
        s_dd = list(iter_normalized_shell_segments("git -- status"))[0]
        self.assertIsNone(check_git_global_dynamic_tokens(s_dd))
        for gdyn in (
                'git -c"$K"=1 status',
                'git -C"$D" status',
                'git --git-dir="$D" status',
        ):
            with self.subTest(gdyn=gdyn):
                s = list(iter_normalized_shell_segments(gdyn))[0]
                self.assertIsNotNone(check_git_global_dynamic_tokens(s))
        s_dyn_subcmd = list(
            iter_normalized_shell_segments('git "$FOO" status'))[0]
        self.assertIsNotNone(check_git_global_dynamic_tokens(s_dyn_subcmd))
        s_dyn_arg = list(iter_normalized_shell_segments('git status "$FOO"'))[0]
        self.assertIsNone(check_git_global_dynamic_tokens(s_dyn_arg))
        self.assertFalse(
            git_segment_has_explicit_abs_repo(
                list(iter_normalized_shell_segments("echo hi"))[0]))
        self.assertFalse(
            git_segment_has_explicit_abs_repo(
                list(
                    iter_normalized_shell_segments(
                        "git -C rel --no-pager status"))[0]))
        self.assertIsNone(extract_emu_repo_arg(["upload", "--json"]))
        base = list(iter_normalized_shell_segments("echo hi"))[0]
        assign = list(iter_normalized_shell_segments("FOO=bar"))[0]
        self.assertIsNotNone(
            check_global_segment_security(
                replace(base, exceeded_max_depth=True), _HUMAN))
        self.assertIsNotNone(
            check_global_segment_security(replace(assign, env_is_tainted=True),
                                          _HUMAN))
        self.assertIsNotNone(
            check_global_segment_security(
                replace(
                    base,
                    command_head=replace(base.command_head,
                                         has_dynamic_expansion=True),
                ),
                _HUMAN,
            ))
        s_git = list(iter_normalized_shell_segments("git status"))[0]
        self.assertIsNotNone(
            check_global_segment_security(replace(s_git, wrapped_by_sudo=True),
                                          _HUMAN))
        self.assertIsNotNone(
            check_global_segment_security(
                replace(base, is_indirect_exec=True, indirect_exec_reasons=()),
                _HUMAN,
            ))
        self.assertIsNotNone(
            check_global_segment_security(replace(base, env_is_tainted=True),
                                          _HUMAN))
        s_ap = list(
            iter_normalized_shell_segments(
                "emu-dev-cli --actor-policy=auto status"))[0]
        self.assertIsNotNone(check_global_segment_security(s_ap, _HUMAN))
        s_push = list(
            iter_normalized_shell_segments(
                "git push goog HEAD:refs/for/main"))[0]
        self.assertIsNotNone(
            validate_upload_segment(s_push, UploadSegmentKind.GIT_PUSH, True,
                                    _HUMAN))
        s_push_prohib = replace(
            s_push,
            parsed_git=replace(
                s_push.parsed_git,
                has_prohibited_push_mode=False,
                refspecs=(replace(s_push.parsed_git.refspecs[0],
                                  is_negative=True),),
            ),
        )
        self.assertIsNotNone(
            validate_upload_segment(s_push_prohib, UploadSegmentKind.GIT_PUSH,
                                    False, _HUMAN))
        s_emu_up = list(
            iter_normalized_shell_segments(
                "emu-dev-cli gerrit upload -owip"))[0]
        self.assertIsNone(
            validate_upload_segment(s_emu_up,
                                    UploadSegmentKind.EMU_GERRIT_UPLOAD, False,
                                    _HUMAN))
        self.assertIsNotNone(
            validate_upload_segment(s_emu_up,
                                    UploadSegmentKind.EMU_GERRIT_UPLOAD, True,
                                    _HUMAN))
        s_emu_bad_o = list(
            iter_normalized_shell_segments(
                "emu-dev-cli gerrit upload -osubmit"))[0]
        self.assertIsNotNone(
            validate_upload_segment(s_emu_bad_o,
                                    UploadSegmentKind.EMU_GERRIT_UPLOAD, False,
                                    _HUMAN))
        s_emu_bad_l = list(
            iter_normalized_shell_segments(
                "emu-dev-cli gerrit upload -lCode-Review+2"))[0]
        self.assertIsNotNone(
            validate_upload_segment(s_emu_bad_l,
                                    UploadSegmentKind.EMU_GERRIT_UPLOAD, False,
                                    _HUMAN))
        s_mise = list(iter_normalized_shell_segments("mise run presubmit"))[0]
        self.assertIsNone(
            validate_upload_segment(s_mise, UploadSegmentKind.MISE_UPLOAD,
                                    False, _HUMAN))
        self.assertIsNotNone(
            validate_upload_segment(s_mise, UploadSegmentKind.MISE_UPLOAD, True,
                                    _HUMAN))
        self.assertIsNone(
            check_commit_segment_security(
                "git commit --help",
                block_prefix="Blocked",
                initial_cwd="/tmp",
            ))
        import re as _re
        self.assertIsNone(first_regex_group(_re.match(r"(a)?", "")))
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            sub = tpath / "proj"
            sub.mkdir()
            subprocess.run(
                ["git", "init", "-b", "main"],
                cwd=str(sub),
                check=True,
                capture_output=True,
            )
            self.assertEqual(
                resolve_command_repo_dir(
                    "repo upload --topic t --cbr -j 2 proj", default_cwd=tpath),
                sub.resolve(),
            )
            self.assertEqual(
                resolve_command_repo_dir('repo upload "unclosed missing_dir',
                                         default_cwd=sub),
                sub.resolve(),
            )
            self.assertEqual(
                resolve_command_repo_dir("repo upload --cbr", default_cwd=sub),
                sub.resolve(),
            )
            self.assertIsInstance(
                resolve_command_repo_dir(f"echo hi --repo {sub}",
                                         default_cwd=tpath),
                Path,
            )
            nongit = tpath / "nongit"
            nongit.mkdir()
            for cmd_ng, cwd_ng in (
                ("repo upload --cbr -y .", nongit),
                (f"emu-dev-cli gerrit upload --repo {nongit}", tpath),
                ("AEMU_ALLOW_REVIEW_FINDINGS=1 repo upload --cbr -y .", nongit),
                ("git -C nongit push goog HEAD:refs/for/main", tpath),
            ):
                with self.subTest(cmd_ng=cmd_ng):
                    res_ng = evaluate_upload_command(cmd_ng,
                                                     default_cwd=cwd_ng,
                                                     actor_policy=_HUMAN)
                    self.assertIsNotNone(res_ng)
                    self.assertFalse(res_ng[0])
            self.assertIsNone(
                evaluate_upload_command("",
                                        default_cwd=tpath,
                                        actor_policy=_HUMAN))
            self.assertIsNone(
                evaluate_upload_command("   ",
                                        default_cwd=tpath,
                                        actor_policy=_HUMAN))
            cache_dir = tpath / "cache"
            cache_dir.mkdir()
            payload_file = cache_dir / "local_review_verdict.json"
            payload_cases = (
                ("invalid_json", "{not-json", False),
                ("non_dict", "[]", False),
                ("empty_dict", "{}", True),
                ("bad_comments_str", '{"comments": "bad"}', False),
                ("bad_comments_val", '{"comments": {"a.py": "not-list"}}',
                 False),
                ("mixed_blocking",
                 json.dumps({
                     "comments": {
                         "a.py": [
                             "str-entry",
                             {
                                 "severity": "blocking"
                             },
                             {
                                 "severity": "warning"
                             },
                             {
                                 "unresolved": False
                             },
                         ]
                     }
                 }), False),
                ("warning_only",
                 json.dumps({
                     "comments": {
                         "a.py": [
                             {
                                 "severity": "warning"
                             },
                             {
                                 "unresolved": False
                             },
                         ]
                     }
                 }), True),
            )
            with mock.patch(
                    "commands.harness.upload_guardrails.prepare_review_swarm_bundle",
                    return_value={
                        "output_dir": str(cache_dir),
                        "workflow_script_path": str(cache_dir / "wf.yaml"),
                        "workflow_args": {
                            "manifest_path": str(cache_dir / "diff_manifest.json"),
                            "output_dir": str(cache_dir),
                            "cache_root": str(cache_dir.parent),
                        },
                        "target_id": "abc1234",
                        "subject": "test",
                    },
            ):
                for label, body, expect_ok in payload_cases:
                    with self.subTest(label=label):
                        payload_file.write_text(body, encoding="utf-8")
                        verdict = evaluate_upload_command(
                            "emu-dev-cli gerrit upload",
                            default_cwd=sub,
                            actor_policy=_HUMAN,
                        )
                        self.assertIsNotNone(verdict)
                        self.assertEqual(verdict[0], expect_ok)

    def test_qa_1c1_regression_fixes(self) -> None:
        clf = CurlRestRequestClassifier()
        case_evasion_cmds = (
            ("curl", ["-X", "POST", f"--URL={_AOSP_HOST}/a/changes/1/submit"]),
            ("curl", ["--CONFIG=evil.cfg"]),
            ("curl", [f"--EXPAND-URL={_AOSP_HOST}/a/changes/1/submit"]),
            ("curl", [
                "--HEADER=Host: android-review.googlesource.com",
                "-X",
                "POST",
                "https://127.0.0.1/a/changes/1/submit",
            ]),
            ("curl", [
                "-X",
                "POST",
                "--CONNECT-TO=ex.com:443:android-review.googlesource.com:443",
                "https://ex.com/a/changes/1/submit",
            ]),
            ("curl", [
                "-s",
                "https://ex.com",
                "--NEXT",
                "-X",
                "POST",
                f"{_AOSP_HOST}/a/changes/1/submit",
            ]),
        )
        for exe, args in case_evasion_cmds:
            with self.subTest(exe=exe, args=args):
                verdict = clf.classify_invocation(exe, args, _HUMAN)
                self.assertIsNotNone(verdict)
                self.assertFalse(verdict[0])

        for dyn_spec in (
            [
                "-X", "POST", "--connect-to", "ex.com:443:${HOST}:443",
                "https://ex.com/a/changes/1/submit"
            ],
            [
                "-X", "POST", "--resolve=ex.com:443:$IP",
                "https://ex.com/a/changes/1/submit"
            ],
        ):
            with self.subTest(dyn_spec=dyn_spec):
                v = clf.classify_invocation("curl", dyn_spec, _HUMAN)
                self.assertIsNotNone(v)
                self.assertFalse(v[0])
        v_dyn_idx = clf.classify_invocation(
            "curl",
            ["-X", "POST", "--resolve", "SPEC", "https://ex.com/a/1"],
            _HUMAN,
            dynamic_indices={3},
        )
        self.assertIsNotNone(v_dyn_idx)
        self.assertFalse(v_dyn_idx[0])

        for blocked_cmd in (
                "emu-dev-cli --enforce-formal-state-gate gerrit vote 123",
                "gerrit --raw submit 12345",
                "gchat --space list send --text hi",
                f"python3 -W ignore /tmp/gob-curl.py -X POST {_AOSP_HOST}/a/changes/1/submit",
                "python3 -X dev -- /tmp/gerrilla.py 123",
                f"python3 --check-hash-based-pycs always /tmp/gob-curl.py -X POST {_AOSP_HOST}/a/changes/1/submit",
        ):
            with self.subTest(blocked_cmd=blocked_cmd):
                v = evaluate_gerrit_mutation_command(blocked_cmd,
                                                     actor_policy=_HUMAN)
                self.assertIsNotNone(v)
                self.assertFalse(v[0])

        for up_cmd in (
                "emu-dev-cli --enforce-formal-state-gate gerrit upload",
                f"emu-dev-cli gerrit --host {_AOSP_HOST} upload",
                "emu-dev-cli --version gerrit upload",
        ):
            with self.subTest(up_cmd=up_cmd):
                seg = list(iter_normalized_shell_segments(up_cmd))[0]
                self.assertEqual(
                    classify_upload_segment(seg),
                    UploadSegmentKind.EMU_GERRIT_UPLOAD,
                )

        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            repo = tpath / "win_repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-b", "main"],
                           cwd=str(repo),
                           check=True,
                           capture_output=True)
            (repo / "f.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "f.py"],
                           cwd=str(repo),
                           check=True,
                           capture_output=True)
            subprocess.run(
                [
                    "git",
                    "commit",
                    "-m",
                    "feat(a): Init\n\nBody.\n\nBug: 1\nTest: unit\n"
                    "Change-Id: Ibbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                ],
                cwd=str(repo),
                env=_GIT_ENV,
                check=True,
                capture_output=True,
            )
            win_base = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=str(repo),
                check=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
            ).stdout.strip()
            subprocess.run(
                ["git", "remote", "add", "goog",
                 "https://googleplex-android.googlesource.com/platform/win"],
                cwd=str(repo),
                check=True,
                capture_output=True,
            )
            subprocess.run(
                ["git", "update-ref", "refs/remotes/goog/main", win_base],
                cwd=str(repo),
                check=True,
                capture_output=True,
            )
            cache = tpath / "cache"
            first = evaluate_upload_command(
                f'cd /d "{repo}" & git push goog HEAD:refs/for/main',
                review_swarm_cache_root=cache,
                default_cwd=Path("/tmp"),
                actor_policy=_HUMAN,
            )
            self.assertIsNotNone(first)
            self.assertFalse(first[0])
            self.assertIn(str(repo.resolve()), first[1])
            out_dir = next(p for p in cache.iterdir() if p.is_dir())
            (out_dir / "local_review_verdict.json").write_text(
                json.dumps({
                    "notify": "OWNER",
                    "comments": {}
                }),
                encoding="utf-8",
            )
            second = evaluate_upload_command(
                f'cd /d "{repo}" & git push goog HEAD:refs/for/main',
                review_swarm_cache_root=cache,
                default_cwd=Path("/tmp"),
                actor_policy=_HUMAN,
            )
            self.assertIsNotNone(second)
            self.assertTrue(second[0], msg=str(second))
            rel_c = evaluate_upload_command(
                'cd /d "." & git -C win_repo push goog HEAD:refs/for/main',
                review_swarm_cache_root=cache,
                default_cwd=tpath,
                actor_policy=_HUMAN,
            )
            self.assertIsNotNone(rel_c)
            self.assertTrue(rel_c[0], msg=str(rel_c))

    def test_bot_review_43989840_fixes(self) -> None:
        from commands.harness import (
            gerrit_cli_tables,
            gerrit_mutation_guardrails,
            publish_rewrite_offset,
        )
        from commands.harness.upload_segment_checks import (
            check_common_segment_security,)
        from core import git_argv

        self.assertIs(
            publish_rewrite_offset.GERRIT_CLI_EXES,
            gerrit_cli_tables.GERRIT_CLI_EXES,
        )
        self.assertIs(
            gerrit_mutation_guardrails.GERRIT_CLI_EXES,
            gerrit_cli_tables.GERRIT_CLI_EXES,
        )
        self.assertIn("gerrit", gerrit_cli_tables.GERRIT_CLI_EXES)
        self.assertIn("gemini-agents-gerrit", gerrit_cli_tables.GERRIT_CLI_EXES)
        self.assertIs(has_control_chars, git_argv.has_control_chars)

        rw_host = rewrite_command_if_needed(
            f"gerrit --host={_AOSP_HOST} --staging comments publish --change=123",
            actor_policy=_AUTO_ENFORCE,
        )
        self.assertIsNotNone(rw_host)
        self.assertIn("comments publish --notify=OWNER --change=123",
                      rw_host[0])  # type: ignore[index]

        secret_tok = "SECRET_TOKEN_XYZ"
        _, auth_err = canonicalize_authority_host(
            f"user:{secret_tok}@android-review.googlesource.com")
        self.assertIsNotNone(auth_err)
        self.assertNotIn(secret_tok, auth_err or "")
        self.assertIn("<redacted>@", auth_err or "")

        for bad_url in (
            f"https://user:{secret_tok}@android-review.googlesource.com/a/1?k={secret_tok}#f",
            f"ftp://user:{secret_tok}@example.com/x?k={secret_tok}",
            f"https://user:{secret_tok}@example.com/{{a,b}}?k={secret_tok}",
            f"https://user:{secret_tok}@evil.com\\@example.com/x?k={secret_tok}",
        ):
            _, u_err = parse_curl_url(bad_url)
            self.assertIsNotNone(u_err, msg=bad_url)
            self.assertNotIn(secret_tok, u_err or "")

        dec_dyn = classify_rest_invocation(
            f"https://user:{secret_tok}@example.com/$ID?k={secret_tok}#s",
            "GET",
            False,
            False,
            _HUMAN,
        )
        self.assertFalse(dec_dyn.allowed)
        self.assertNotIn(secret_tok, dec_dyn.reason)

        clf = CurlRestRequestClassifier()
        v_dyn_u = clf.classify_invocation(
            "gob-curl",
            [f"https://user:{secret_tok}@example.com/$ID?k={secret_tok}"],
            _HUMAN,
            dynamic_indices={0},
        )
        self.assertIsNotNone(v_dyn_u)
        self.assertFalse(v_dyn_u[0])  # type: ignore[index]
        self.assertNotIn(secret_tok, v_dyn_u[1])  # type: ignore[index]

        u_sec = tokenize_curl_units([
            "-H", "@hdr_secret_token",
            "-b", "@cookie_secret_token",
            "-d", "@data_secret_token",
            "--data-urlencode", "k@urlenc_secret_token",
            "--url-query", "q@uquery_secret_token",
            "--data-binary", "@bin_secret_token",
            "--json", "@json_secret_token",
            "-F", "f=@form_secret_token",
            "-w", "@fmt_secret_token",
        ])
        for reason in u_sec[0].at_file_reasons:
            self.assertNotIn("secret_token", reason)
        v_dyn_p = clf.classify_invocation(
            "gob-curl",
            ["-d", "tok=$MY_SECRET_PAYLOAD", f"{_AOSP_HOST}/a/changes/1"],
            _HUMAN,
            dynamic_indices={1},
        )
        self.assertIsNotNone(v_dyn_p)
        self.assertFalse(v_dyn_p[0])  # type: ignore[index]
        self.assertNotIn("MY_SECRET_PAYLOAD", v_dyn_p[1])  # type: ignore[index]

        self.assertTrue(is_curl_executable("curl.exe"))
        self.assertTrue(is_curl_executable("gob-curl.par"))
        for py_cmd in (
            f"python3 /tmp/gob-curl.par -X POST {_AOSP_HOST}/a/changes/1/submit",
            "python3 /tmp/gerrit.py vote 123 Code-Review=1",
            "python3 /tmp/critique.par mail --cl=123",
            "python3 /tmp/gchat.py send hi",
        ):
            v = evaluate_gerrit_mutation_command(py_cmd, actor_policy=_HUMAN)
            self.assertIsNotNone(v, msg=py_cmd)
            self.assertFalse(v[0], msg=py_cmd)  # type: ignore[index]

        for hdr_bypass in (
            ("curl", ["-H", "Host: $TARGET", "-X", "POST",
                      "https://127.0.0.1/a/changes/1/submit"], {1}),
            ("curl", ["-H", ":authority: $TARGET", "-X", "POST",
                      "https://127.0.0.1/a/changes/1/submit"], {1}),
            ("curl", ["-H", "$HDR", "-X", "POST",
                      "https://127.0.0.1/a/changes/1/submit"], {1}),
            ("curl", ["-H", "@headers.txt", "-X", "POST",
                      "https://127.0.0.1/a/changes/1/submit"], set()),
        ):
            exe, args, dyn = hdr_bypass
            v = clf.classify_invocation(exe, args, _HUMAN, dynamic_indices=dyn)
            self.assertIsNotNone(v, msg=str(args))
            self.assertFalse(v[0], msg=str(args))  # type: ignore[index]
        self.assertIsNone(
            clf.classify_invocation(
                "curl",
                ["-H", "Authorization: Bearer $TOK", "-X", "POST",
                 "https://127.0.0.1:8080/api"],
                _HUMAN,
                dynamic_indices={1},
            ))

        for glob_url in (
            "https://android-review.googlesource.{com,net}/a/changes/1/submit",
            "https://android-review.googlesource.c%6fm/a/changes/1/submit",
            "https://ex[a-z].com/a/changes/1/submit",
        ):
            v = clf.classify_invocation(
                "curl", ["-X", "POST", glob_url], _HUMAN)
            self.assertIsNotNone(v, msg=glob_url)
            self.assertFalse(v[0], msg=glob_url)  # type: ignore[index]
        v_pct_globoff = clf.classify_invocation(
            "curl",
            ["-g", "-X", "POST",
             "https://android-review.googlesource.c%6fm/a/changes/1/submit"],
            _HUMAN,
        )
        self.assertIsNotNone(v_pct_globoff)
        self.assertFalse(v_pct_globoff[0])  # type: ignore[index]
        self.assertIsNone(
            clf.classify_invocation(
                "curl", ["-X", "POST", "http://[::1]:8080/health"], _HUMAN))

        v_spoof = evaluate_gerrit_command(
            'gerrit comments publish --change=123 --message "--notify=OWNER"',
            actor_policy=_AUTO_ENFORCE,
            allow_missing_notify_rewrite=False,
        )
        self.assertIsNotNone(v_spoof)
        self.assertFalse(v_spoof[0])  # type: ignore[index]

        for blocked in (
            "gerrit --gerrit-addr blade:gerrit vote Code-Review 1 --change=123",
            "gerrit --gitiles-addr=https://g submit 123",
            "gerrit --bogus list",
            "gerrit commit-message set --change=123 --message=hi",
            "gerrit findings post --change=123 --message=hi",
            "gerrit findings upload --change=123 --payload=/tmp/f.json",
            "gerrit upload-rationale --change=123 --payload=/tmp/r.json",
            "critique mail --cl=123",
            "critique submit --cl=123",
            "critique lgtm --cl=123",
            "critique post-and-publish --file=/tmp/c.json",
        ):
            v = evaluate_gerrit_mutation_command(blocked, actor_policy=_HUMAN)
            self.assertIsNotNone(v, msg=blocked)
            self.assertFalse(v[0], msg=blocked)  # type: ignore[index]

        for interactive_cmd in (
            "gerrit reviewers add --change=123 alice@google.com",
            "gerrit reviewers remove --change=123 alice@google.com",
            "gerrit reviewers --change=123 --ready",
            "gerrit attention add --change=123 --user=alice@google.com",
            "gerrit attention remove --change=123 --user=alice@google.com",
            "gerrit topic my-topic --change=123",
            "gerrit hashtags --change=123 --add=tag",
            "gerrit comments update --change=123 --comment-id=c1 --message=x",
        ):
            v_ok = evaluate_gerrit_mutation_command(
                interactive_cmd, actor_policy=_HUMAN)
            self.assertIsNotNone(v_ok, msg=interactive_cmd)
            self.assertTrue(v_ok[0], msg=interactive_cmd)  # type: ignore[index]
            for ro_pol in (_HUMAN_LOCKED, _AMBIGUOUS):
                v_no = evaluate_gerrit_mutation_command(
                    interactive_cmd, actor_policy=ro_pol)
                self.assertIsNotNone(v_no, msg=interactive_cmd)
                self.assertFalse(v_no[0], msg=interactive_cmd)  # type: ignore[index]

        for allowed_ro in (
            "gerrit --staging --gerrit-addr blade:gerrit --gitiles-addr https://g list",
            "gerrit commit-message get --change=123",
            "gerrit reviewers list --change=123",
            "gerrit attention list --change=123",
            "gerrit findings --change=123 --all",
            "gerrit get-rationale --change=123",
            "gerrit comments get --change=123 --comment-id=c1",
            "gerrit messages list --change=123",
            "gerrit labels list --change=123",
            "emu-dev-cli gerrit resume 123",
            "critique readonly info --cl=123",
            "critique info 123",
            "critique help",
            "critique completion bash",
        ):
            self.assertIsNone(
                evaluate_gerrit_mutation_command(allowed_ro, actor_policy=_HUMAN),
                msg=allowed_ro,
            )

        bad_sudo = list(iter_normalized_shell_segments("sudo git status"))[0]
        _, c_err = check_common_segment_security(bad_sudo, "CUSTOM_PREFIX")
        self.assertIsNotNone(c_err)
        self.assertTrue((c_err or "").startswith("CUSTOM_PREFIX:"))

        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            audited = tpath / "audited"
            unaudited = tpath / "unaudited"
            nongit = tpath / "nongit"
            for idx_r, (rdir, fname, cid) in enumerate((
                (audited, "a.py", "Icccccccccccccccccccccccccccccccccccccccc"),
                (unaudited, "b.py", "Idddddddddddddddddddddddddddddddddddddddd"),
            )):
                rdir.mkdir()
                subprocess.run(["git", "init", "-b", "main"],
                               cwd=str(rdir),
                               check=True,
                               capture_output=True)
                (rdir / "base.txt").write_text("base\n", encoding="utf-8")
                subprocess.run(["git", "add", "base.txt"],
                               cwd=str(rdir),
                               check=True,
                               capture_output=True)
                subprocess.run(
                    ["git", "commit", "-m",
                     "docs(a): Base\n\nBody.\n\nBug: 1\nTest: unit\n"
                     f"Change-Id: I{idx_r}000000000000000000000000000000000000000"],
                    cwd=str(rdir),
                    env=_GIT_ENV,
                    check=True,
                    capture_output=True,
                )
                rbase = subprocess.run(
                    ["git", "rev-parse", "HEAD"],
                    cwd=str(rdir),
                    check=True,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                ).stdout.strip()
                subprocess.run(
                    ["git", "remote", "add", "goog",
                     f"https://googleplex-android.googlesource.com/p/{idx_r}"],
                    cwd=str(rdir),
                    check=True,
                    capture_output=True,
                )
                subprocess.run(
                    ["git", "update-ref", "refs/remotes/goog/main", rbase],
                    cwd=str(rdir),
                    check=True,
                    capture_output=True,
                )
                subprocess.run(
                    ["git", "config", "branch.main.remote", "goog"],
                    cwd=str(rdir),
                    check=True,
                    capture_output=True,
                )
                subprocess.run(
                    ["git", "config", "branch.main.merge", "refs/heads/main"],
                    cwd=str(rdir),
                    check=True,
                    capture_output=True,
                )
                (rdir / fname).write_text(f"x = {idx_r + 1}\n", encoding="utf-8")
                subprocess.run(["git", "add", fname],
                               cwd=str(rdir),
                               check=True,
                               capture_output=True)
                subprocess.run(
                    ["git", "commit", "-m",
                     f"feat(a): Init {fname}\n\nBody.\n\nBug: 1\nTest: unit\n"
                     f"Change-Id: {cid}"],
                    cwd=str(rdir),
                    env=_GIT_ENV,
                    check=True,
                    capture_output=True,
                )
            nongit.mkdir()
            cache = tpath / "cache"
            seed = evaluate_upload_command(
                f'git -C "{audited}" push goog HEAD:refs/for/main',
                review_swarm_cache_root=cache,
                actor_policy=_HUMAN,
            )
            self.assertFalse(seed[0])  # type: ignore[index]
            out_dir = next(p for p in cache.iterdir() if p.is_dir())
            (out_dir / "local_review_verdict.json").write_text(
                json.dumps({
                    "notify": "OWNER",
                    "comments": {}
                }),
                encoding="utf-8",
            )

            for gd_cmd in (
                f'git --git-dir="{unaudited / ".git"}" push goog HEAD:refs/for/main',
                f'GIT_DIR="{unaudited / ".git"}" git push goog HEAD:refs/for/main',
                f'git --git-dir="{tpath / "custom_gd"}" push goog HEAD:refs/for/main',
            ):
                v = evaluate_upload_command(
                    gd_cmd,
                    review_swarm_cache_root=cache,
                    default_cwd=audited,
                    actor_policy=_HUMAN,
                )
                self.assertIsNotNone(v, msg=gd_cmd)
                self.assertFalse(v[0], msg=gd_cmd)  # type: ignore[index]

            for ru_cmd in (
                f'repo upload --cbr -y "{audited}" "{unaudited}"',
                "repo upload --cbr -y platform/hardware/generic/goldfish",
                f'repo upload --cbr -y "{nongit}"',
            ):
                v = evaluate_upload_command(
                    ru_cmd,
                    review_swarm_cache_root=cache,
                    default_cwd=audited,
                    actor_policy=_HUMAN,
                )
                self.assertIsNotNone(v, msg=ru_cmd)
                self.assertFalse(v[0], msg=ru_cmd)  # type: ignore[index]

            for sc_cmd in (
                f'true || cd /d "{audited}"; git push goog HEAD:refs/for/main',
                f'false && cd /d "{audited}"; git push goog HEAD:refs/for/main',
            ):
                v = evaluate_upload_command(
                    sc_cmd,
                    review_swarm_cache_root=cache,
                    default_cwd=unaudited,
                    actor_policy=_HUMAN,
                )
                self.assertIsNotNone(v, msg=sc_cmd)
                self.assertFalse(v[0], msg=sc_cmd)  # type: ignore[index]

            for dyn_up in (
                f'emu-dev-cli gerrit upload --repo "{audited}" -o "$OPT"',
                f'emu-dev-cli gerrit upload --repo "{audited}" "$SKIP"',
                'emu-dev-cli flakiness fix --upload -o "$OPT"',
                'emu-dev-cli tidy fix --upload "$OPT"',
                'mise presubmit "$ARG"',
            ):
                v = evaluate_upload_command(
                    dyn_up,
                    review_swarm_cache_root=cache,
                    default_cwd=audited,
                    actor_policy=_AUTO_ENFORCE,
                )
                self.assertIsNotNone(v, msg=dyn_up)
                self.assertFalse(v[0], msg=dyn_up)  # type: ignore[index]

            for bad_pf in (
                f'printf -v GIT_SSH_COMMAND %s evil && git -C "{audited}" push goog HEAD:refs/for/main',
                f'printf -vGIT_SSH_COMMAND %s evil && git -C "{audited}" push goog HEAD:refs/for/main',
                f'printf "$FLAG" GIT_SSH_COMMAND %s evil && git -C "{audited}" push goog HEAD:refs/for/main',
            ):
                v = evaluate_upload_command(
                    bad_pf,
                    review_swarm_cache_root=cache,
                    default_cwd=audited,
                    actor_policy=_HUMAN,
                )
                self.assertIsNotNone(v, msg=bad_pf)
                self.assertFalse(v[0], msg=bad_pf)  # type: ignore[index]
            ok_pf = evaluate_upload_command(
                f'printf -- "-v" && printf "%s" "$X" && git -C "{audited}" push goog HEAD:refs/for/main',
                review_swarm_cache_root=cache,
                default_cwd=audited,
                actor_policy=_HUMAN,
            )
            self.assertTrue(ok_pf and ok_pf[0], msg=str(ok_pf))

    def test_bot_review_43989840_ps5_quoted_dynamic_bypasses(self) -> None:
        self.assertEqual(
            try_extract_static_host_category('"https://$HOST/a/1"'),
            (None, None, True),
        )
        self.assertTrue(
            authority_is_opaque_or_globbed(
                '"https://android-review.googlesource.{com,net}/a/changes/$ID"'
            ))
        self.assertTrue(
            authority_is_opaque_or_globbed(
                '"https://android-review.googlesource.c%6fm/a/changes/$ID"'
            ))
        for url_cmd in (
            'curl -X POST "https://$HOST/a/changes/1/submit"',
            'curl -X POST \'https://\'"$HOST"\'/a/changes/1/submit\'',
            'curl -X POST "https://android-review.googlesource.{com,net}/a/changes/$ID"',
            'curl -X POST "https://android-review.googlesource.c%6fm/a/changes/$ID"',
        ):
            for pol in (_HUMAN, _AUTO_ENFORCE):
                v = evaluate_gerrit_mutation_command(url_cmd, actor_policy=pol)
                self.assertIsNotNone(v, msg=f"{url_cmd} ({pol})")
                self.assertFalse(v[0], msg=f"{url_cmd} ({pol})")  # type: ignore[index]
        self.assertIsNone(
            evaluate_gerrit_mutation_command(
                'curl -X POST "http://127.0.0.1:8080/api/$ID"',
                actor_policy=_HUMAN,
            ))

        for at_cmd in (
            f'curl -b "@$COOKIE" {_AOSP_HOST}/a/changes/1',
            f'curl -w "@$FMT" {_AOSP_HOST}/a/changes/1',
            f'curl -b "$COOKIE" {_AOSP_HOST}/a/changes/1',
            f'curl -w "$FMT" {_AOSP_HOST}/a/changes/1',
            'curl -H "@$HDR" http://127.0.0.1:8080/api',
        ):
            v = evaluate_gerrit_mutation_command(at_cmd, actor_policy=_HUMAN)
            self.assertIsNotNone(v, msg=at_cmd)
            self.assertFalse(v[0], msg=at_cmd)  # type: ignore[index]
        self.assertIsNone(
            evaluate_gerrit_mutation_command(
                'curl -b "session=$TOK" http://127.0.0.1:8080/api',
                actor_policy=_HUMAN,
            ))

        for dyn_flag_cmd in (
            f"curl -X POST --$OPT={_AOSP_HOST}/a/changes/1 http://127.0.0.1:8080",
            "curl --$FLAG /tmp/curl_cfg.txt http://127.0.0.1:8080",
            "curl -$FLAG /tmp/curl_cfg.txt http://127.0.0.1:8080",
            "curl -s$FLAG /tmp/curl_cfg.txt http://127.0.0.1:8080",
            'curl "--$FLAG" /tmp/curl_cfg.txt http://127.0.0.1:8080',
        ):
            v = evaluate_gerrit_mutation_command(
                dyn_flag_cmd, actor_policy=_HUMAN)
            self.assertIsNotNone(v, msg=dyn_flag_cmd)
            self.assertFalse(v[0], msg=dyn_flag_cmd)  # type: ignore[index]
        self.assertIsNone(
            evaluate_gerrit_mutation_command(
                'curl -H"Authorization: Bearer $TOK" -X POST http://127.0.0.1:8080/api',
                actor_policy=_HUMAN,
            ))

        for dyn_hdr_cmd in (
            'curl -X POST -H "Host: $TARGET" http://127.0.0.1:8080/a/changes/1',
            'curl -X POST -H ":authority: $TARGET" http://127.0.0.1:8080/a/changes/1',
            'curl -X POST --header="Host: $TARGET" http://127.0.0.1:8080/a/changes/1',
            'curl -X POST -H "@/tmp/a:b$X" http://127.0.0.1:8080/a/changes/1',
        ):
            v = evaluate_gerrit_mutation_command(
                dyn_hdr_cmd, actor_policy=_HUMAN)
            self.assertIsNotNone(v, msg=dyn_hdr_cmd)
            self.assertFalse(v[0], msg=dyn_hdr_cmd)  # type: ignore[index]
        self.assertIsNone(
            evaluate_gerrit_mutation_command(
                'curl -X POST -H "Authorization: Bearer $TOK" http://127.0.0.1:8080/api',
                actor_policy=_HUMAN,
            ))

        for dyn_cli_cmd in (
            "gerrit $SUB 123",
            'gerrit "$SUB" 123',
            "gerrit comments $ACT --change=123",
            'gerrit comments "$ACT" --change=123',
            "gerrit messages $ACT --change=123",
            'gerrit messages "$ACT" --change=123',
            "gerrit comments --$FLAG --change=123",
            'emu-dev-cli gerrit "$SUB" 123',
            "critique $SUB --cl=123",
            'critique "$SUB" --cl=123',
            'critique readonly "$SUB" --cl=123',
        ):
            v = evaluate_gerrit_mutation_command(
                dyn_cli_cmd, actor_policy=_AUTO_ENFORCE)
            self.assertIsNotNone(v, msg=dyn_cli_cmd)
            self.assertFalse(v[0], msg=dyn_cli_cmd)  # type: ignore[index]
        ok_pub = evaluate_gerrit_mutation_command(
            'gerrit comments publish --change=123 --notify=OWNER --message="$MSG"',
            actor_policy=_AUTO_ENFORCE,
        )
        self.assertIsNotNone(ok_pub)
        self.assertTrue(ok_pub[0], msg=str(ok_pub))  # type: ignore[index]
        for ok_ro in (
            'gerrit list --change="$CL"',
            'critique info "$CL"',
        ):
            self.assertIsNone(
                evaluate_gerrit_mutation_command(
                    ok_ro, actor_policy=_AUTO_ENFORCE),
                msg=ok_ro,
            )

        for dyn_git_cmd in (
            'git "--git-dir=$D" push goog HEAD:refs/for/main',
            'git "-cuser.email=$E" commit -m "wip"',
            'git "-C$D" push goog HEAD:refs/for/main',
            'git "--$FLAG" push goog HEAD:refs/for/main',
            'git "-$FLAG" commit -m "wip"',
        ):
            seg = list(iter_normalized_shell_segments(dyn_git_cmd))[0]
            self.assertIsNotNone(
                check_git_global_dynamic_tokens(seg), msg=dyn_git_cmd)
            vu = evaluate_upload_command(dyn_git_cmd, actor_policy=_HUMAN)
            self.assertIsNotNone(vu, msg=dyn_git_cmd)
            self.assertFalse(vu[0], msg=dyn_git_cmd)  # type: ignore[index]
            vc = evaluate_git_commit_command(dyn_git_cmd, actor_policy=_HUMAN)
            self.assertIsNotNone(vc, msg=dyn_git_cmd)
            self.assertFalse(vc[0], msg=dyn_git_cmd)  # type: ignore[index]

    def test_shared_upload_policy_and_global_scan_helpers(self) -> None:
        cmds = lex_shell_command(
            "cmd > a >> b >| c >& d >&2 >&- >&$FD >&² < r").commands[0]
        self.assertEqual(
            [is_write_redirect(r) for r in cmds.redirects],
            [True, True, True, True, False, False, True, True, False],
        )

        p_dyn = list(iter_normalized_shell_segments('printf "$F" X ok'))[0]
        self.assertFalse(is_safe_printf_builtin(p_dyn)[0])
        p_safe = list(iter_normalized_shell_segments('printf "%s" "-v"'))[0]
        self.assertTrue(is_safe_printf_builtin(p_safe)[0])

        for q_cmd in (
                'git --version "$X"',
                'git -v "$X"',
                'git --help "$X"',
                'git --list-cmds=main "$X"',
        ):
            with self.subTest(q_cmd=q_cmd):
                q_seg = list(iter_normalized_shell_segments(q_cmd))[0]
                self.assertIsNone(check_git_global_dynamic_tokens(q_seg))
        for dyn_cmd in (
                'git $X commit -m "wip"',
                'git "$SUB" commit -m "wip"',
                'git --namespace $DYN commit -m "wip"',
        ):
            with self.subTest(dyn_cmd=dyn_cmd):
                seg = list(iter_normalized_shell_segments(dyn_cmd))[0]
                self.assertIsNotNone(check_git_global_dynamic_tokens(seg))
        dv_seg = list(
            iter_normalized_shell_segments(
                "git -C ~/r --git-dir ~/g --work-tree ~/w status"))[0]
        dv_scan = scan_git_global_tokens(dv_seg.arg_tokens)
        self.assertEqual([f for f, _, _ in dv_scan.dir_value_tokens],
                         ["-C", "--git-dir", "--work-tree"])

        def flags_for(cmd: str) -> tuple[bool, bool]:
            segs = list(iter_normalized_shell_segments(cmd,
                                                       initial_cwd="/base"))
            return git_segment_abs_repo_flags(segs[0])

        self.assertEqual(flags_for("git -C /abs/repo commit -m hi"),
                         (True, True))
        self.assertEqual(flags_for("git -C /abs/repo -C rel commit -m hi"),
                         (True, True))
        self.assertEqual(
            flags_for("git --git-dir=rel -C /abs/repo commit -m hi"),
            (True, True))
        self.assertEqual(
            flags_for("git -C rel --git-dir=/abs/.git commit -m hi"),
            (True, False))
        self.assertEqual(
            flags_for("git --git-dir=/abs/.git --git-dir=rel commit -m hi"),
            (False, False))
        self.assertEqual(
            flags_for("GIT_DIR=/abs/.git git --git-dir=rel commit -m hi"),
            (False, False))
        self.assertEqual(flags_for("git --work-tree=/abs/wt commit -m hi"),
                         (False, False))
        self.assertEqual(
            flags_for(
                "git --shallow-file /tmp/s --namespace n -C /abs commit -m hi"),
            (True, True),
        )
        self.assertEqual(flags_for("GIT_DIR=/abs/.git git-commit -m hi"),
                         (True, False))

        for dyn_help in (
                'X=""; git commit -m "wip" -m $X -h',
                'X=""; git commit -m "wip" -m -- -m $X -h',
                'X=""; git --namespace -- commit -m "wip" -m $X -h',
        ):
            with self.subTest(dyn_help=dyn_help):
                h_segs = list(iter_normalized_shell_segments(dyn_help))
                self.assertFalse(is_static_git_help(h_segs[1]))
                ok, why = DEFAULT_SIBLING_POLICY.check_sibling(h_segs[1])
                self.assertFalse(ok)
                self.assertIn("help flag", why)

        for dyn_push in (
                'X=""; git push origin HEAD:refs/for/main%submit -o $X -h',
                'X=""; git push origin HEAD:refs/for/main%submit -o -- -o $X -h',
        ):
            with self.subTest(dyn_push=dyn_push):
                p_segs = list(iter_normalized_shell_segments(dyn_push))
                self.assertEqual(
                    classify_upload_segment(p_segs[1]),
                    UploadSegmentKind.GIT_PUSH,
                )
                verdict = evaluate_upload_command(dyn_push, actor_policy=_HUMAN)
                self.assertIsNotNone(verdict)
                assert verdict is not None
                self.assertFalse(verdict[0])

    def test_git_global_scan_is_pure_zero_io_and_tracks_work_tree(self) -> None:
        self.assertTrue(git_global_scan.__PURE_ZERO_IO__)
        src = Path(
            git_global_scan.__file__).resolve().read_text(encoding="utf-8")
        self.assertEqual(
            ap.validate_pure_zero_io_module(
                src, "src/commands/harness/git_global_scan.py"),
            [],
        )
        s_sep = list(
            iter_normalized_shell_segments(
                "git --work-tree ~/wt --work-tree=rel commit -m ok"))[0]
        sc_sep = scan_git_global_tokens(s_sep.arg_tokens)
        self.assertEqual(sc_sep.cli_work_tree, "rel")
        self.assertIsNone(sc_sep.cli_work_tree_token)
        s_tok = list(
            iter_normalized_shell_segments(
                "git --work-tree=rel --work-tree ~/wt commit -m ok"))[0]
        sc_tok = scan_git_global_tokens(s_tok.arg_tokens)
        self.assertEqual(sc_tok.cli_work_tree, "~/wt")
        self.assertIsNotNone(sc_tok.cli_work_tree_token)

    def test_repo_dynamic_help_and_global_option_bypass_blocked(self) -> None:
        for cmd in (
                'X=""; repo upload --cbr -y -o submit --topic $X -h .',
                'X=""; repo upload --cbr -y --push-option $X -h .',
                'X=""; repo upload --cbr -y -o $X -h .',
                'X=""; repo upload --cbr -y --cc $X -h .',
                'X=""; repo upload --cbr -y --re $X -h .',
                'X=""; repo upload --cbr -y --br $X -h .',
                'X=""; repo upload --cbr -y -l $X -h .',
                'X=""; repo upload --cbr -y --pd $X -h .',
        ):
            with self.subTest(cmd=cmd):
                segs = list(iter_normalized_shell_segments(cmd))
                self.assertFalse(is_static_repo_help(segs[1]))
                self.assertEqual(
                    classify_upload_segment(segs[1]),
                    UploadSegmentKind.REPO_UPLOAD,
                )
                ok, why = DEFAULT_SIBLING_POLICY.check_sibling(segs[1])
                self.assertFalse(ok)
                self.assertIn("help flag", why)
                verdict = evaluate_upload_command(cmd, actor_policy=_HUMAN)
                self.assertIsNotNone(verdict)
                assert verdict is not None
                self.assertFalse(verdict[0], msg=cmd)

        for cmd in (
                'X=""; repo --event-log $X -h upload --cbr -y .',
                'X=""; repo --event-log $X -ph upload --cbr -y .',
                'X=""; repo --event-log=$X -h upload --cbr -y .',
                'X=""; repo --submanifest-path $X -h upload --cbr -y .',
                'X=""; repo --git-trace2-event-log $X -h upload --cbr -y .',
                'X=""; repo --color $X -h upload --cbr -y .',
                'X=""; repo --event-log $X status upload --cbr -y .',
        ):
            with self.subTest(cmd=cmd):
                segs = list(iter_normalized_shell_segments(cmd))
                self.assertIsNotNone(check_repo_global_dynamic_tokens(segs[1]))
                verdict = evaluate_upload_command(cmd, actor_policy=_HUMAN)
                self.assertIsNotNone(verdict)
                assert verdict is not None
                self.assertFalse(verdict[0], msg=cmd)

        dyn_glob_seg = list(
            iter_normalized_shell_segments(
                'repo --event-log $X -h upload --cbr -y .'))[0]
        self.assertFalse(is_static_repo_help(dyn_glob_seg))
        ok, why = DEFAULT_SIBLING_POLICY.check_sibling(dyn_glob_seg)
        self.assertFalse(ok)
        self.assertIn("help flag", why)

        for ok_cmd in (
                'repo -h "$X"',
                'repo --help "$X"',
                'repo --version "$X"',
                'repo -ph "$X"',
                'repo upload --help',
                'repo status "$DIR"',
                'repo --event-log=/tmp/ev.log status "$DIR"',
        ):
            with self.subTest(ok_cmd=ok_cmd):
                seg = list(iter_normalized_shell_segments(ok_cmd))[0]
                self.assertIsNone(check_repo_global_dynamic_tokens(seg))
                self.assertIsNone(
                    evaluate_upload_command(ok_cmd, actor_policy=_HUMAN))

    def test_conditional_cd_slash_d_tilde_dash_c_and_amp_gt_sink(self) -> None:
        for cmd, expected in (
            ("git -C /tmp/neutral -C ~+ push origin HEAD:refs/for/main", False),
            ("git -C /tmp/neutral -C ~- push origin HEAD:refs/for/main", False),
            ("git -C /tmp/neutral -C ~/r push origin HEAD:refs/for/main", False),
            ("git -C /tmp/neutral -C '~+' push origin HEAD:refs/for/main", True),
            ("git -C /tmp/neutral -C ~+ -C /tmp/final push", True),
        ):
            seg = list(iter_normalized_shell_segments(cmd))[0]
            self.assertEqual(
                scan_git_global_tokens(seg.arg_tokens).has_abs_dash_c,
                expected,
                msg=cmd,
            )
            self.assertEqual(
                git_segment_has_explicit_abs_repo(seg),
                expected,
                msg=cmd,
            )

        tilde_v = evaluate_upload_command(
            "true || cd /tmp/target; git -C /tmp/neutral -C ~+ "
            "push origin HEAD:refs/for/main",
            actor_policy=_HUMAN,
        )
        self.assertIsNotNone(tilde_v)
        assert tilde_v is not None
        self.assertFalse(tilde_v[0])
        self.assertIn("tainted directory change", tilde_v[1])

        for cond_cmd in (
            "true || { :; cd /d /tmp/other; }; "
            "git push origin HEAD:refs/for/main",
            "if true; then :; cd /d /tmp/other; fi; "
            "git push origin HEAD:refs/for/main",
            "while true; do cd /d /tmp/other; done; "
            "git push origin HEAD:refs/for/main",
        ):
            segs = list(iter_normalized_shell_segments(cond_cmd, "/base"))
            shadow = track_windows_cd_shadow(segs, "/base")
            self.assertTrue(shadow[-1][1], msg=cond_cmd)
            v = evaluate_upload_command(
                cond_cmd, default_cwd=Path("/base"), actor_policy=_HUMAN)
            self.assertIsNotNone(v)
            assert v is not None
            self.assertFalse(v[0])
            self.assertIn("tainted directory change", v[1])

        move_r = lex_shell_command(
            "cmd 2>&1- >&/dev/null 2>&/dev/null >&-- >&out.txt").commands[0]
        self.assertEqual(
            [is_write_redirect(r) for r in move_r.redirects],
            [False, True, True, True, True],
        )
        self.assertFalse(has_file_writing_redirect([move_r.redirects[0]]))
        self.assertFalse(has_file_writing_redirect([move_r.redirects[1]]))
        self.assertTrue(has_file_writing_redirect([move_r.redirects[2]]))
        self.assertTrue(has_file_writing_redirect([move_r.redirects[3]]))
        self.assertTrue(has_file_writing_redirect([move_r.redirects[4]]))
        for safe_sib in (
            "grep foo bar >&/dev/null",
            "echo ok 2>&1-",
        ):
            seg = list(iter_normalized_shell_segments(safe_sib))[0]
            self.assertTrue(DEFAULT_SIBLING_POLICY.check_sibling(seg)[0],
                            msg=safe_sib)

    def test_a2_word_expansion_quoted_fd_move_tilde_git_dir_and_cwd_fallback(
            self) -> None:
        for gcmd in (
                "git {commit,--allow-empty,-m,wip}",
                "git {-c,core.hooksPath=/tmp/h} commit -m wip",
                "git {push,origin,HEAD:refs/for/studio-main}",
                "git c*mmit -m wip",
                "git -C /abs/{a,b} commit -m wip",
                "git -C /abs/* commit -m wip",
        ):
            with self.subTest(gcmd=gcmd):
                seg = list(iter_normalized_shell_segments(gcmd))[0]
                scan = scan_git_global_tokens(seg.arg_tokens)
                self.assertIsNotNone(scan.dynamic_error, msg=gcmd)
                self.assertIsNotNone(check_git_global_dynamic_tokens(seg),
                                     msg=gcmd)
                verdict = evaluate_upload_command(gcmd, actor_policy=_HUMAN)
                self.assertIsNotNone(verdict, msg=gcmd)
                assert verdict is not None
                self.assertFalse(verdict[0], msg=gcmd)

        for rcmd in (
                "repo --event-log {/tmp/a,upload,--cbr,-y,.} status",
                "repo --submanifest-path {/tmp/a,upload,-y,.} status",
                "repo --event-log /tmp/* status",
                "repo {upload,-y} .",
        ):
            with self.subTest(rcmd=rcmd):
                seg = list(iter_normalized_shell_segments(rcmd))[0]
                self.assertIsNotNone(check_repo_global_dynamic_tokens(seg),
                                     msg=rcmd)
                verdict = evaluate_upload_command(rcmd, actor_policy=_HUMAN)
                self.assertIsNotNone(verdict, msg=rcmd)
                assert verdict is not None
                self.assertFalse(verdict[0], msg=rcmd)

        for gd_cmd in (
                "git -C /audited --git-dir ~+/.git commit -m wip",
                "git -C /audited --git-dir ~/secret/.git commit -m wip",
                "GIT_DIR=~+/.git git -C /audited commit -m wip",
                "GIT_DIR=~/secret/.git git -C /audited commit -m wip",
        ):
            with self.subTest(gd_cmd=gd_cmd):
                seg = list(iter_normalized_shell_segments(gd_cmd))[0]
                self.assertEqual(git_segment_abs_repo_flags(seg),
                                 (False, False))
                v = check_commit_segment_security(
                    f"true || cd /secret; {gd_cmd}",
                    block_prefix="Blocked",
                    initial_cwd="/base",
                    actor_policy=_HUMAN,
                )
                self.assertIsNotNone(v, msg=gd_cmd)
                assert v is not None
                self.assertFalse(v[0], msg=gd_cmd)

        gd_seg = list(
            iter_normalized_shell_segments(
                "git -C /audited --git-dir /audited/.git status"))[0]
        self.assertEqual(git_segment_abs_repo_flags(gd_seg), (True, True))
        self.assertIsNotNone(
            scan_git_global_tokens(gd_seg.arg_tokens).cli_git_dir_token)

        for tainted_cmd in (
                "true || cd /tmp/secret; cd /d /tmp/audited && "
                "git push origin HEAD:refs/for/main",
                "if true; then cd /tmp/secret; fi; cd /d rel_sub && "
                "git push origin HEAD:refs/for/main",
                'cd /d /tmp/audited && env -C "$DYN" '
                "git push origin HEAD:refs/for/main",
                "cd /d /tmp/audited && env --chdir=sub "
                "git push origin HEAD:refs/for/main",
                'cd /d /tmp/audited && sudo -D "$DYN" '
                "git push origin HEAD:refs/for/main",
                "cd /d /tmp/audited || true; "
                "git push origin HEAD:refs/for/main",
        ):
            with self.subTest(tainted_cmd=tainted_cmd):
                segs = list(
                    iter_normalized_shell_segments(tainted_cmd, "/base"))
                shadow = track_windows_cd_shadow(segs, "/base")
                self.assertTrue(shadow[-1][1], msg=tainted_cmd)

        for wr_redir_cmd in (
                'echo hi >&"2-"',
                "echo hi >&'2-'",
                'echo hi >&2"-"',
                'echo hi 1>&"2-"',
        ):
            with self.subTest(wr_redir_cmd=wr_redir_cmd):
                seg = list(iter_normalized_shell_segments(wr_redir_cmd))[0]
                self.assertTrue(is_write_redirect(seg.redirects[0]),
                                msg=wr_redir_cmd)
                self.assertTrue(has_file_writing_redirect(seg.redirects),
                                msg=wr_redir_cmd)
                self.assertFalse(
                    DEFAULT_SIBLING_POLICY.check_sibling(seg)[0],
                    msg=wr_redir_cmd,
                )

        for pf_cmd in (
                "printf {-v,GIT_DIR} /tmp/evil",
                "printf -* x",
        ):
            with self.subTest(pf_cmd=pf_cmd):
                seg = list(iter_normalized_shell_segments(pf_cmd))[0]
                self.assertFalse(
                    DEFAULT_SIBLING_POLICY.check_sibling(seg)[0],
                    msg=pf_cmd,
                )

        for bad_help_upload in (
                "git push {-v,-o} --help origin HEAD:refs/heads/pwned",
                "git push -? --help origin HEAD:refs/heads/pwned",
                "repo upload {-q,--topic} --help .",
                "repo upload -? --help .",
        ):
            with self.subTest(bad_help_upload=bad_help_upload):
                seg = list(iter_normalized_shell_segments(bad_help_upload))[0]
                self.assertIsNotNone(classify_upload_segment(seg),
                                     msg=bad_help_upload)
                verdict = evaluate_upload_command(bad_help_upload,
                                                  actor_policy=_HUMAN)
                self.assertIsNotNone(verdict, msg=bad_help_upload)
                assert verdict is not None
                self.assertFalse(verdict[0], msg=bad_help_upload)
        for bad_help_commit in (
                "git commit --allow-empty {-v,-m} --help",
                "git commit --allow-empty -? --help",
        ):
            with self.subTest(bad_help_commit=bad_help_commit):
                seg = list(iter_normalized_shell_segments(bad_help_commit))[0]
                self.assertFalse(DEFAULT_SIBLING_POLICY.check_sibling(seg)[0],
                                 msg=bad_help_commit)
                cv = check_commit_segment_security(
                    f"true || cd /tmp/secret; {bad_help_commit}",
                    block_prefix="Blocked",
                    initial_cwd="/base",
                    actor_policy=_HUMAN,
                )
                self.assertIsNotNone(cv, msg=bad_help_commit)
                assert cv is not None
                self.assertFalse(cv[0], msg=bad_help_commit)
        self.assertIsNone(
            evaluate_upload_command("git push --help", actor_policy=_HUMAN))
        self.assertIsNone(
            evaluate_upload_command("repo upload --help", actor_policy=_HUMAN))

        for exc_cls in (FileNotFoundError, RuntimeError, ValueError):
            with self.subTest(exc_cls=exc_cls.__name__):
                with mock.patch.object(Path, "cwd", side_effect=exc_cls("bad")):
                    self.assertEqual(resolve_command_cwd("echo ok"), Path("."))
                    self.assertIsNone(
                        evaluate_upload_command("echo ok",
                                                actor_policy=_HUMAN))
                    up_v = evaluate_upload_command(
                        "git push origin HEAD:refs/for/main",
                        actor_policy=_HUMAN,
                    )
                    self.assertIsNotNone(up_v)
                    assert up_v is not None
                    self.assertFalse(up_v[0])
                with mock.patch.object(
                        Path, "expanduser", side_effect=exc_cls("bad")):
                    self.assertEqual(
                        resolve_command_cwd("echo ok",
                                            default_cwd=Path("/base")),
                        Path("/base"),
                    )
                    self.assertIsNone(
                        evaluate_upload_command(
                            "echo ok",
                            default_cwd=Path("/base"),
                            actor_policy=_HUMAN,
                        ))

    def test_upload_guardrail_format_human_taint_audit_and_malformed_paths(
        self,
    ) -> None:
        from testlib.git_repo import TempGitRepo

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo = TempGitRepo(base / "repo", ref_format="files").init(
                initial_commit_msg="docs: Base\n\nBug: 1\nTest: unit",
                initial_branch="main",
            )
            base_oid = repo.head_sha()
            repo.git.run_git(
                ["remote", "add", "goog", "sso://googleplex-android/p/r"],
                cwd=repo.path,
                check=True,
            )
            repo.update_ref("refs/remotes/goog/main", base_oid)
            repo.update_ref("refs/remotes/goog/studio-main", base_oid)
            tip = repo.commit_file("a.py", "a\n", "feat: Change")

            verdict = evaluate_upload_command(
                "git push . HEAD:refs/for/main",
                default_cwd=repo.path,
                actor_policy=_HUMAN,
            )
            self.assertIsNotNone(verdict)
            assert verdict is not None
            self.assertFalse(verdict[0])
            self.assertIn("[UPLOAD_SELF_REMOTE]", verdict[1])
            self.assertIn("Next step:", verdict[1])

            sub_v = evaluate_upload_command(
                f'cd "$X" && repo --submanifest-path sub upload {repo.path}',
                default_cwd=base,
                actor_policy=_HUMAN,
            )
            self.assertIsNotNone(sub_v)
            assert sub_v is not None
            self.assertFalse(sub_v[0])
            sub_seg = list(
                iter_normalized_shell_segments(
                    f"repo --submanifest-path sub upload {repo.path}",
                    initial_cwd=str(base),
                )
            )[0]
            seg_err = validate_upload_segment(
                sub_seg,
                UploadSegmentKind.REPO_UPLOAD,
                cwd_tainted=True,
                actor_policy=_HUMAN,
            )
            self.assertIsNotNone(seg_err)
            assert seg_err is not None
            self.assertIn("tainted directory", seg_err)

            for bad_cmd in (
                "git push --recurse-submodules=on-demand goog HEAD:refs/for/main",
                "git push --recurse-submodules only goog HEAD:refs/for/main",
                "git -C ~/evil push goog HEAD:refs/for/main",
                'cd "$X" && git -C /abs/repo --git-dir=~/evil"/.git" push goog HEAD:refs/for/main',
                'cd "$X" && git -C /abs/repo -C~/evil"" push goog HEAD:refs/for/main',
                'emu-dev-cli gerrit upload --repo=~/evil""',
                "emu-dev-cli gerrit upload --repo ~/evil",
                "git push goog ++main:refs/for/main",
            ):
                with self.subTest(bad_cmd=bad_cmd):
                    res = evaluate_upload_command(
                        bad_cmd, default_cwd=repo.path, actor_policy=_HUMAN
                    )
                    self.assertIsNotNone(res)
                    assert res is not None
                    self.assertFalse(res[0], msg=res[1])

            for tilde_git_cmd in (
                'git -C /abs/repo --git-dir=~/evil"/.git" push goog HEAD:refs/for/main',
                'git -C /abs/repo -C~/evil"" push goog HEAD:refs/for/main',
                "git_dir=~/evil/.git git -C /abs/repo push goog HEAD:refs/for/main",
            ):
                t_seg = list(
                    iter_normalized_shell_segments(tilde_git_cmd,
                                                   initial_cwd=str(base))
                )[0]
                self.assertEqual(
                    git_segment_abs_repo_flags(t_seg), (False, False),
                    msg=tilde_git_cmd,
                )

            self.assertEqual(
                extract_emu_repo_arg(["--repo=/abs/a", "--repo=/abs/b"]),
                "/abs/b",
            )
            self.assertEqual(
                extract_emu_repo_arg(
                    ["--repo", "/abs/a", "--repo-dir", "rel/b"]
                ),
                "rel/b",
            )
            self.assertEqual(
                extract_emu_repo_arg(
                    ["--repo=/abs/a", "--", "--repo=/abs/ignored"]
                ),
                "/abs/a",
            )
            self.assertEqual(
                extract_emu_repo_arg(["--repo=/abs/a", "--repo"]),
                "",
            )
            tainted_dup = evaluate_upload_command(
                f'cd "$X" && emu-dev-cli gerrit upload --repo={repo.path} --repo=rel/dirty',
                default_cwd=base,
                actor_policy=_HUMAN,
            )
            self.assertIsNotNone(tainted_dup)
            assert tainted_dup is not None
            self.assertFalse(tainted_dup[0])

            dirty_repo = TempGitRepo(base / "dirty_repo",
                                     ref_format="files").init(
                                         initial_commit_msg="feat: Dirty",
                                         initial_branch="main")
            dirty_sha = dirty_repo.head_sha()
            audited_calls: list[tuple[Path, str]] = []

            def _record_bundle(**kwargs: object) -> dict[str, object]:
                r_dir = Path(str(kwargs["repo_dir"])).resolve()
                c_rev = str(kwargs["commit"])
                audited_calls.append((r_dir, c_rev))
                return {
                    "output_dir": str(base / "empty_bundle_dir"),
                    "workflow_script_path": str(base / "wf.yaml"),
                    "workflow_args": {
                        "manifest_path": str(base / "empty_bundle_dir" / "diff_manifest.json"),
                        "output_dir": str(base / "empty_bundle_dir"),
                        "cache_root": str(base),
                    },
                    "target_id": dirty_sha,
                    "subject": "s",
                }

            missing_dir = base / "empty_bundle_dir"
            missing_dir.mkdir()
            with mock.patch(
                "commands.harness.upload_guardrails.prepare_review_swarm_bundle",
                side_effect=_record_bundle,
            ):
                dup_v = evaluate_upload_command(
                    f"emu-dev-cli gerrit upload --repo={repo.path} --repo={dirty_repo.path}",
                    default_cwd=base,
                    actor_policy=_HUMAN,
                )
                self.assertIsNotNone(dup_v)
                assert dup_v is not None
                self.assertFalse(dup_v[0])
                self.assertEqual(
                    audited_calls, [(dirty_repo.path.resolve(), "HEAD")]
                )

                tilde_emu = TempGitRepo(base / "~" / "clean",
                                        ref_format="files").init(
                                            initial_commit_msg="feat: Tilde",
                                            initial_branch="main")
                audited_calls.clear()
                tilde_v = evaluate_upload_command(
                    "emu-dev-cli gerrit upload --repo='~/clean'",
                    default_cwd=base,
                    actor_policy=_HUMAN,
                )
                self.assertIsNotNone(tilde_v)
                assert tilde_v is not None
                self.assertFalse(tilde_v[0])
                self.assertEqual(
                    audited_calls, [(tilde_emu.path.resolve(), "HEAD")]
                )

            self.assertIsNone(try_resolve_relative_path("a\x00b", base))
            self.assertEqual(
                resolve_command_repo_dir("repo upload a\x00b",
                                         default_cwd=base),
                base.resolve(),
            )
            self.assertEqual(
                resolve_command_repo_dir("repo upload " + "a" * 5000,
                                         default_cwd=base),
                base.resolve(),
            )

            call_commits: list[str] = []
            fail_first = False

            def _fake_bundle(**kwargs: object) -> dict[str, object]:
                commit = str(kwargs["commit"])
                call_commits.append(commit)
                if fail_first:
                    raise RuntimeError("corrupt commit")
                return {
                    "output_dir": str(missing_dir),
                    "workflow_script_path": str(missing_dir / "wf.yaml"),
                    "workflow_args": {
                        "manifest_path": str(missing_dir / "diff_manifest.json"),
                        "output_dir": str(missing_dir),
                        "cache_root": str(missing_dir.parent),
                    },
                    "target_id": commit,
                    "subject": "s",
                }

            with mock.patch(
                "commands.harness.upload_guardrails.prepare_review_swarm_bundle",
                side_effect=_fake_bundle,
            ):
                v_un = evaluate_upload_command(
                    "git push goog HEAD:refs/for/main HEAD~1:refs/for/studio-main",
                    default_cwd=repo.path,
                    actor_policy=_HUMAN,
                )
                self.assertIsNotNone(v_un)
                assert v_un is not None
                self.assertFalse(v_un[0])
                self.assertEqual(call_commits, [tip])

                call_commits.clear()
                fail_first = True
                v_err = evaluate_upload_command(
                    "git push goog HEAD:refs/for/main HEAD~1:refs/for/studio-main",
                    default_cwd=repo.path,
                    actor_policy=_HUMAN,
                )
                self.assertIsNotNone(v_err)
                assert v_err is not None
                self.assertFalse(v_err[0])
                self.assertEqual(call_commits, [tip])
                self.assertIn("RuntimeError", v_err[1])
                self.assertIn(tip, v_err[1])
                self.assertIn(str(repo.path.resolve()), v_err[1])
                self.assertIn(f'target="{tip}"', v_err[1])

            long_name = "a" * 5000
            store = SessionLedgerStore(base_dir=base / "enforced_ledger")
            for oversized_cmd in (
                f"git -C {long_name} push goog HEAD:refs/for/main; "
                "git push goog HEAD:refs/for/main%submit,l=Code-Review+2",
                f"repo upload {long_name}; "
                "git push goog HEAD:refs/for/main%submit,l=Code-Review+2",
            ):
                with self.subTest(oversized_prefix=oversized_cmd[:24]):
                    ov_v = evaluate_upload_command(
                        oversized_cmd,
                        default_cwd=repo.path,
                        actor_policy=_AUTO_ENFORCE,
                    )
                    self.assertIsNotNone(ov_v)
                    assert ov_v is not None
                    self.assertFalse(ov_v[0], msg=ov_v[1])
                    hook_out = dispatch_hook_event(
                        HookEvent.PRE_TOOL.value,
                        {
                            "conversationId": "c-oversized",
                            "toolCall": {
                                "name": "run_command",
                                "args": {
                                    "CommandLine": oversized_cmd,
                                    "Cwd": str(repo.path),
                                },
                            },
                        },
                        store=store,
                        actor_policy=_AUTO_ENFORCE,
                    )
                    self.assertEqual(
                        hook_out["decision"], HookDecision.DENY.value
                    )

            with mock.patch(
                "commands.harness.upload_guardrails.resolve_upload_commit_ranges",
                side_effect=RuntimeError("unexpected boom"),
            ):
                unexp_v = evaluate_upload_command(
                    "git push goog HEAD:refs/for/main",
                    default_cwd=repo.path,
                    actor_policy=_HUMAN,
                )
                self.assertIsNotNone(unexp_v)
                assert unexp_v is not None
                self.assertFalse(unexp_v[0])
                self.assertIn("Unexpected error resolving upload target",
                              unexp_v[1])
                self.assertIn("RuntimeError", unexp_v[1])

            bad_wrap = evaluate_upload_command(
                'emu-dev-cli gerrit upload --repo=""',
                default_cwd=base,
                actor_policy=_HUMAN,
            )
            self.assertIsNotNone(bad_wrap)
            assert bad_wrap is not None
            self.assertFalse(bad_wrap[0])
            self.assertIn("Could not resolve target Git repository",
                          bad_wrap[1])
            self.assertIn(
                "Pass a valid '--repo <git-repo-path>' or run from inside a "
                "Git checkout.",
                bad_wrap[1],
            )

            for bad_e2e in (
                f'emu-dev-cli gerrit upload --repo="{repo.path}" {{-o,submit}}',
                f'emu-dev-cli gerrit upload --repo="{repo.path}" {{--repo,"/tmp/evil"}}',
                "emu-dev-cli gerrit upload --repo=/tmp/evi*",
                f'git_dir="{repo.path / ".git"}" git push goog HEAD:refs/for/main',
            ):
                with self.subTest(bad_e2e=bad_e2e):
                    e2e_v = evaluate_upload_command(
                        bad_e2e,
                        default_cwd=repo.path,
                        actor_policy=_HUMAN,
                    )
                    self.assertIsNotNone(e2e_v)
                    assert e2e_v is not None
                    self.assertFalse(e2e_v[0], msg=e2e_v[1])


if __name__ == "__main__":
    unittest.main()
