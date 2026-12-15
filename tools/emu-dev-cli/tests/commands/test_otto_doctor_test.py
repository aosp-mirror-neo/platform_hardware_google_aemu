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

"""Hermetic unit tests for `emu-dev-cli otto doctor`."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import tempfile
import unittest
from typing import Any
from unittest import mock

_SRC_DIR = str(Path(__file__).resolve().parents[2] / "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from clients.artifact_service import FakeHttpTransport  # noqa: E402
from clients.buganizer_service import BuganizerIssue  # noqa: E402
from clients.f1_sql_client import F1SqlClient  # noqa: E402
from commands.otto.cli_tools import (  # noqa: E402
    MAX_GOB_CURL_ERROR_BODY_CHARS,
    OttoToolPaths,
    summarize_gob_curl_error_body,
)
from commands.otto.doctor_cmd import OttoDoctorCommand  # noqa: E402
from commands.otto.doctor_probes import (  # noqa: E402
    _is_empty_gcs_ls,
    _normalize_gerrit_review_host,
)
from commands.otto.doctor_redaction import (  # noqa: E402
    REDACTED,
    classify_gerrit_error_body,
    find_secret_leaks,
    redact_marina_payload,
    redact_text_secrets,
    scrub_url_tokens,
)
from commands.otto.doctor_render import (  # noqa: E402
    publish_doctor_report,
    render_doctor_markdown,
)
from commands.otto.doctor_ugim import (  # noqa: E402
    evaluate_ugim_v2,
    parse_gcertstatus_loas2,
)
from commands.otto.parser import register_parser  # noqa: E402
from commands.otto.roster import load_roster  # noqa: E402
from core.context import (  # noqa: E402
    ExecutionContext,
    FakeServiceFactory,
    SERVICE_ARTIFACT,
    SERVICE_BUGANIZER,
    SERVICE_F1_SQL,
)
from core.errors import (  # noqa: E402
    ExecutionError,
    ExitCode,
    SubprocessError,
    UsageError,
)
from core.process import FakeProcessCall, ProcessResult  # noqa: E402

_FAKE_OAUTH_TOKEN = "fake_scoped_token_12345"


def _gob_curl_error_page(title: str, headline: str, pre_text: str = "") -> str:
    """Builds a synthetic HTML error page shaped like real `gob-curl` error bodies."""
    css = "*{margin:0;padding:0}html,code{font:15px/22px arial,sans-serif}" * 12
    pre_block = f"<p><pre>{pre_text}</pre>" if pre_text else ""
    return (
        "<!DOCTYPE html><html lang=en><meta charset=utf-8>"
        '<meta name=viewport content="initial-scale=1, width=device-width">'
        f"<title>{title}</title><style>{css}</style><style>{css}</style>"
        "<div><a href=//www.example.test><span id=logo aria-label=Logo></span></a>"
        f"<p><b>{headline}</b>{pre_block}</div>\n"
    )


_NO_ACCOUNT_PAGE = _gob_curl_error_page(
    "Error 400",
    "400: Bad Request",
    "User has no Gerrit Account. Remove user credentials or visit the UI.",
)
_NO_ACCOUNT_SUMMARY = (
    "Error 400: 400: Bad Request User has no Gerrit Account. "
    "Remove user credentials or visit the UI."
)
_HOST_NOT_FOUND_PAGE = _gob_curl_error_page(
    "Error NOT_FOUND",
    "NOT_FOUND: Requested entity was not found",
    "[type.example.test/GerritError]\nerror_type: HOST_NOT_FOUND\n\n"
    "[type.example.test/RequestInfo]\nrequest_id: &quot;0123abcd&quot;\n",
)
_HOST_NOT_FOUND_SUMMARY = (
    "Error NOT_FOUND: NOT_FOUND: Requested entity was not found "
    "[type.example.test/GerritError] error_type: HOST_NOT_FOUND "
    '[type.example.test/RequestInfo] request_id: "0123abcd"'
)


class _RaisingF1Client(F1SqlClient):
    """Test F1SqlClient double that raises a controlled SubprocessError."""

    def __init__(self, stderr: str) -> None:
        self._stderr = stderr

    def query_csv(self, sql: str, **kwargs: Any) -> list[dict[str, str]]:
        del sql, kwargs
        raise SubprocessError(
            "f1-sql failed", cmd=["f1-sql"], returncode=1, stderr=self._stderr
        )

    def query_jsonl(self, sql: str, **kwargs: Any) -> list[dict[str, Any]]:
        del sql, kwargs
        raise SubprocessError(
            "f1-sql failed", cmd=["f1-sql"], returncode=1, stderr=self._stderr
        )

    def query_scalar(self, sql: str, **kwargs: Any) -> str | None:
        del sql, kwargs
        raise SubprocessError(
            "f1-sql failed", cmd=["f1-sql"], returncode=1, stderr=self._stderr
        )


def _synthetic_roster_dict(*, worker_crash_required: bool = True) -> dict[str, Any]:
    # Access IDs mirror the fleet roster schema that `otto doctor` looks up by name.
    worker_req = ["team_group", "cloud_access", "source", "build_api"]
    if worker_crash_required:
        worker_req.extend(["crash_dremel", "crash_api"])
    return {
        "schema_version": 1,
        "updated": "2026-01-01",
        "fleet": {
            "name": "Synthetic Fleet",
            "email_domain": "example.test",
            "team_agents_group": "synth-team-agents",
            "controller_group": "synth-controllers",
            "extended_team_group": "synth-all",
            "max_source_workers_per_hub": 5,
            "gcs": {
                "bucket": "synth-bucket",
                "agents_prefix": "agents/",
                "shared_prefix": "agents/shared/",
                "doctor_prefix": "agents/shared/doctor/",
            },
            "source_access": {
                "access_id": "source",
                "legacy_group": "synth-legacy-source",
                "gerrit_host": "gerrit.example.test",
                "tracker_component_id": 12345,
                "troubleshoot_script": "/nonexistent/troubleshoot.sh",
                "controller_required_group": "synth-legacy-source",
            },
            "access": [
                {"id": "team_group", "label": "Team", "group": "synth-team-agents"},
                {"id": "cloud_access", "label": "Cloud", "group": "synth-cloud-access"},
                {"id": "source", "label": "Source", "group": "synth-source-access"},
                {"id": "build_api", "label": "Build API", "group": "synth-build-api"},
                {"id": "crash_dremel", "label": "Crash F1", "group": "synth-crash-f1"},
                {"id": "crash_api", "label": "Crash API", "group": "synth-crash-api"},
            ],
        },
        "agents": [
            {
                "id": "hub",
                "name": "Hub",
                "ldap": "groupagent-synth-hub",
                "role": "hub",
                "hub": "hub",
                "reports_to": None,
                "pod": "Core",
                "lane": "Hub",
                "stewards": ["lead"],
                "mention_only": False,
                "required_access": ["team_group", "cloud_access", "source", "build_api"],
                "gcs_folder": "agents/hub/",
            },
            {
                "id": "worker",
                "name": "Worker",
                "ldap": "groupagent-synth-worker",
                "role": "worker",
                "hub": "hub",
                "reports_to": "hub",
                "pod": "Core",
                "lane": "Impl",
                "stewards": ["lead"],
                "mention_only": True,
                "required_access": worker_req,
                "gcs_folder": "agents/worker/",
            },
        ],
    }


def _fake_tools() -> OttoToolPaths:
    return OttoToolPaths(
        aclcheck="/fake/aclcheck",
        ganpati2="/fake/ganpati2",
        agent_identity="/fake/agent_identity",
        issues="/fake/issues",
        gcloud="/fake/gcloud",
        stubby="/fake/stubby",
        loas_check="/fake/loas_check",
        gcertstatus="/fake/gcertstatus",
        marina="/fake/marina",
        gob_curl="/fake/gob-curl",
        bash="/fake/bash",
    )


def _gcertstatus_output(
    *,
    user_name: str = "groupagent-synth-worker",
    gaia_id: int | None = 424242,
    deployment_id: str = "dep-1111",
) -> str:
    gaia_line = f"          gaia_id: {gaia_id}\n" if gaia_id is not None else ""
    return (
        "Credentials: <\n"
        "  Cert: <\n"
        "    ThinMintDescription: <\n"
        "      not_before: 1795142940564\n"
        "      not_after: 1795748040564\n"
        '      context_url: "AGENT-MARINA:' + deployment_id + '"\n'
        "      restrictions: {\n"
        "        [security_loas_l2.RoleCertificate]: {\n"
        "          primary: {\n"
        "            scope: MDB_USER\n"
        "            mdb_user: {\n"
        f'              user_name: "{user_name}"\n'
        f"{gaia_line}"
        "            }\n"
        "          }\n"
        "          user_type: MDB_USER_NON_PERSON\n"
        "          agent_type: INDEPENDENT_AGENT\n"
        "        }\n"
        "      }\n"
        "    >\n"
        '    serialized_private_key: "SUPER_SECRET_KEY_MATERIAL"\n'
        "  >\n"
        ">\n"
    )


def _marina_deployment(
    *,
    dep_id: str = "dep-1111",
    identity: str = "groupagent-synth-worker",
    instance_id: str = "cpl-active.example.test",
    team_groups: list[str] | None = None,
    authorized_group: str = "mdb/synth-team-agents",
    only_reply_when_mentioned: bool = True,
    filter_notif: bool = True,
    experiment_arms: str = (
        "disable_only_reply_when_mentioned:disabled:forced,proactivity:control:forced"
    ),
    include_gerrit_sidecar: bool = False,
) -> dict[str, Any]:
    groups = team_groups if team_groups is not None else ["synth-team-agents"]
    team = [{"mdbGroup": g} for g in groups]
    active_sidecars = [
        {
            "sidecarId": "gchat-events",
            "status": "SIDECAR_STATUS_RUNNING",
            "isBundled": True,
            "baseUrl": "http://127.0.0.1:8081/?token=secret_sidecar_tok_1",
        },
        {
            "sidecarId": "memory/manager",
            "status": "SIDECAR_STATUS_RUNNING",
            "isBundled": True,
            "baseUrl": "http://127.0.0.1:8082/?token=secret_sidecar_tok_2",
        },
        {
            "sidecarId": "drive",
            "status": "SIDECAR_STATUS_STOPPED",
            "isBundled": True,
            "lastError": "Transient failure https://api.example.test/x?token=secret_err_tok",
        },
    ]
    if include_gerrit_sidecar:
        active_sidecars.append(
            {
                "sidecarId": "gerrit-watcher",
                "status": "SIDECAR_STATUS_RUNNING",
                "isBundled": False,
                "baseUrl": "http://127.0.0.1:8083/?token=secret_gerrit_tok",
            }
        )
    return {
        "deploymentId": dep_id,
        "identity": identity,
        "alias": "otto",
        "displayName": "Worker",
        "status": "DEPLOYMENT_STATUS_RUNNING",
        "instanceId": instance_id,
        "instanceExpiryTime": "2026-11-27T02:53:55Z",
        "jetskiCsrfToken": "SECRET_TOP_LEVEL_CSRF_999",
        "provisioningConfig": {"product": "PRODUCT_OTTO"},
        "blueprintBinding": {
            "userConfig": {
                "team": team,
                "authorizedGroup": authorized_group,
                "onlyReplyWhenMentioned": only_reply_when_mentioned,
                "gchatConfig": {
                    "filterByGchatNotificationSettings": filter_notif,
                },
            }
        },
        "config": {
            "envVars": {
                "OTTO_EXPERIMENT_ARMS": experiment_arms,
            }
        },
        "instances": [
            {
                "instanceId": "cpl-stale-old.example.test",
                "jetskiCsrfToken": "SECRET_STALE_CSRF",
                "sidecars": [
                    {
                        "sidecarId": "gerrit-stale",
                        "status": "SIDECAR_STATUS_RUNNING",
                    }
                ],
            },
            {
                "instanceId": instance_id,
                "jetskiCsrfToken": "SECRET_ACTIVE_CSRF_888",
                "sidecars": active_sidecars,
            },
        ],
    }


class RedactionAndLoasParserTest(unittest.TestCase):
    """Tests secret redaction, leak detection, and LOAS2 cert parsing."""

    def test_redact_marina_strips_csrf_and_url_tokens(self) -> None:
        raw = _marina_deployment()
        cleaned = redact_marina_payload(raw)
        serialized = json.dumps(cleaned)
        self.assertNotIn("jetskiCsrfToken", serialized)
        self.assertNotIn("SECRET_TOP_LEVEL_CSRF_999", serialized)
        self.assertNotIn("SECRET_ACTIVE_CSRF_888", serialized)
        self.assertNotIn("secret_sidecar_tok_1", serialized)
        self.assertNotIn("secret_sidecar_tok_2", serialized)
        self.assertNotIn("secret_err_tok", serialized)
        self.assertEqual(find_secret_leaks(serialized), [])
        self.assertEqual(
            scrub_url_tokens("http://127.0.0.1:9000/ws?foo=1&token=abc123"),
            f"http://127.0.0.1:9000/ws?foo=1&token={REDACTED}",
        )

    def test_find_secret_leaks_catches_residual_secrets(self) -> None:
        synthetic_google_oauth = "ya" + "29.synthetic_example_token_123456"
        leaked = json.dumps(
            {
                "jetskiCsrfToken": "raw-csrf",
                "url": "http://localhost:9000/?token=abc",
                "oauth": synthetic_google_oauth,
                "key": 'serialized_private_key: "abc"',
            }
        )
        hits = set(find_secret_leaks(leaked))
        self.assertIn("jetskiCsrfToken", hits)
        self.assertIn("url_query_token", hits)
        self.assertIn("google_oauth_token", hits)
        self.assertIn("private_key_material", hits)

    def test_parse_gcertstatus_zero_absent_and_nonzero_gaia_id(self) -> None:
        absent = parse_gcertstatus_loas2(_gcertstatus_output(gaia_id=None))
        self.assertEqual(absent.user_name, "groupagent-synth-worker")
        self.assertFalse(absent.gaia_id_present)
        self.assertTrue(absent.gaia_id_zero)
        self.assertEqual(absent.deployment_id_hint, "dep-1111")
        self.assertIsNotNone(absent.not_before_utc)

        zero = parse_gcertstatus_loas2(_gcertstatus_output(gaia_id=0))
        self.assertFalse(zero.gaia_id_present)
        self.assertTrue(zero.gaia_id_zero)

        nonzero = parse_gcertstatus_loas2(_gcertstatus_output(gaia_id=987654))
        self.assertTrue(nonzero.gaia_id_present)
        self.assertFalse(nonzero.gaia_id_zero)
        self.assertNotIn("SUPER_SECRET_KEY_MATERIAL", repr(nonzero))

    def test_normalize_gerrit_review_host(self) -> None:
        self.assertEqual(
            _normalize_gerrit_review_host("synth-android"),
            "synth-android-review.googlesource.com",
        )
        self.assertEqual(
            _normalize_gerrit_review_host("synth-review"),
            "synth-review.googlesource.com",
        )
        self.assertEqual(
            _normalize_gerrit_review_host("https://gerrit.example.test/"),
            "gerrit.example.test",
        )

    def test_redaction_malformed_url_and_non_bearer_auth(self) -> None:
        for raw, secret in (
            ("Visit https://[your-host]/api?token=SECRET_PH for docs", "SECRET_PH"),
            ("upstream http://[::1?token=SECRET_V6 refused", "SECRET_V6"),
            ("Authorization: Basic dXNlcjpzZWNyZXQ=", "dXNlcjpzZWNyZXQ="),
            ("Proxy-Authorization: Negotiate YIIGhgYJKoZI", "YIIGhgYJKoZI"),
        ):
            scrubbed = redact_text_secrets(raw)
            self.assertNotIn(secret, scrubbed)
            self.assertEqual(find_secret_leaks(json.dumps({"detail": scrubbed})), [])
        cleaned = redact_marina_payload(
            {"systemInstructions": "See https://[your-host]/docs?token=SECRET_SI"}
        )
        self.assertNotIn("SECRET_SI", json.dumps(cleaned))
        # The malformed-URL fallback scrubs on its own, not only via redact_text_secrets.
        self.assertEqual(
            scrub_url_tokens("https://[your-host]/api?token=SECRET_PH&keep=1"),
            f"https://[your-host]/api?token={REDACTED}&keep=1",
        )
        # Verify widened leak detectors fire on unredacted headers and quoted token fields.
        for raw_leak, expected_hit in (
            ("Authorization: Basic dXNlcjpzZWNyZXQ=", "sensitive_header"),
            ("Proxy-Authorization: Negotiate YIIGhgYJKoZI", "sensitive_header"),
            ("x-codeium-csrf-token: raw_hdr_val", "sensitive_header"),
            ("Cookie: SID=raw_cookie_val", "sensitive_header"),
            ("{'jetskiCsrfToken': 'raw_csrf'}", "jetskiCsrfToken"),
            ('{"oauth2_token": "raw_oauth"}', "oauth2_token_field"),
        ):
            self.assertIn(expected_hit, find_secret_leaks(raw_leak))


class OttoDoctorCommandTest(unittest.TestCase):
    """End-to-end hermetic tests for `OttoDoctorCommand`."""

    def _setup_context(
        self,
        tmp_path: Path,
        *,
        roster_subdir: str = "",
        worker_crash_required: bool = True,
        gaia_id: int | None = 424242,
        aclcheck_crash_ok: bool = True,
        crash_api_ok: bool = True,
        f1_error: str | None = None,
        marina_dep: dict[str, Any] | None = None,
        marina_get_timeout: bool = False,
        gcloud_cp_fail: bool = False,
        gcloud_ls_denied: bool = False,
        seed_buganizer_issue: bool = True,
        write_version: bool = True,
        captured_publish: list[tuple[str, str]] | None = None,
    ) -> tuple[
        ExecutionContext, FakeServiceFactory, FakeHttpTransport, Path, dict[str, str]
    ]:
        roster_dir = tmp_path / roster_subdir if roster_subdir else tmp_path
        roster_dir.mkdir(parents=True, exist_ok=True)
        roster_path = roster_dir / "agent_roster.json"
        roster_path.write_text(
            json.dumps(
                _synthetic_roster_dict(worker_crash_required=worker_crash_required),
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        home_dir = tmp_path / "home"
        home_dir.mkdir(parents=True, exist_ok=True)
        env = {"HOME": str(home_dir), "USER": "groupagent-synth-worker"}

        factory = FakeServiceFactory()
        if seed_buganizer_issue:
            factory.buganizer_service.seed_issue(
                BuganizerIssue(
                    issue_id="1001",
                    title="Synthetic tracker issue",
                    component_id=12345,
                )
            )
        ctx = ExecutionContext.for_testing(tmp_path / "app", factory=factory)
        if write_version:
            ctx.config.release_dir.mkdir(parents=True, exist_ok=True)
            (ctx.config.release_dir / "version.json").write_text(
                json.dumps(
                    {
                        "commit": "abcdef1234567890",
                        "commit_short": "abcdef12",
                        "commit_date": "2026-11-24T00:00:00Z",
                        "commit_subject": "feat(otto): test",
                        "dirty": False,
                        "source_dir": "/private/local/path",
                        "installed_at": "2026-11-24T01:00:00Z",
                    }
                ),
                encoding="utf-8",
            )

        if f1_error is not None:
            ctx.services.register_instance(SERVICE_F1_SQL, _RaisingF1Client(f1_error))
        else:
            factory.f1_sql_client.register_jsonl_query("crash.prod.latest", [{"ok": 1}])

        http_transport = FakeHttpTransport()
        http_transport.register_json(
            "https://androidbuild-pa.googleapis.com/v4/builds",
            {"builds": [{"buildId": "10000001"}]},
        )

        dep = marina_dep if marina_dep is not None else _marina_deployment()
        runner = factory.process_runner
        runner.register_prefix(
            ["/fake/loas_check"],
            ProcessResult(
                args=("/fake/loas_check",),
                returncode=0,
                stdout="Available LOAS2 default role: mdbuser/groupagent-synth-worker\n",
            ),
        )
        runner.register_prefix(
            ["/fake/gcertstatus"],
            ProcessResult(
                args=("/fake/gcertstatus",),
                returncode=0,
                stdout=_gcertstatus_output(gaia_id=gaia_id),
            ),
        )
        runner.register_prefix(
            ["/fake/gob-curl"],
            ProcessResult(
                args=("/fake/gob-curl",),
                returncode=0,
                stdout=')]}\'\n{"_account_id": 9001, "email": "groupagent-synth-worker@example.test"}\n',
            ),
        )
        runner.register_prefix(
            ["/fake/aclcheck"],
            ProcessResult(
                args=("/fake/aclcheck",),
                returncode=0 if aclcheck_crash_ok else 1,
                stdout="OK\n" if aclcheck_crash_ok else "Denied\n",
            ),
        )

        def _stubby_handler(call: FakeProcessCall) -> ProcessResult:
            joined = " ".join(call.args)
            if "CorpLogin.Exchange" in joined:
                return ProcessResult(
                    args=call.args,
                    returncode=0,
                    stdout=f'oauth2_token: "{_FAKE_OAUTH_TOKEN}"\n',
                )
            if "QueryAPIService.SearchAnnotations" in joined:
                if crash_api_ok:
                    return ProcessResult(args=call.args, returncode=0, stdout="")
                return ProcessResult(
                    args=call.args,
                    returncode=1,
                    stderr="PERMISSION_DENIED: queryapiservice.unprivileged",
                )
            return ProcessResult(args=call.args, returncode=1, stderr="unexpected")

        runner.register_prefix(["/fake/stubby"], _stubby_handler)

        def _gcloud_handler(call: FakeProcessCall) -> ProcessResult:
            env_passed = call.env or {}
            if "CLOUDSDK_AUTH_ACCESS_TOKEN_FILE" not in env_passed:
                return ProcessResult(
                    args=call.args,
                    returncode=1,
                    stderr="missing CLOUDSDK_AUTH_ACCESS_TOKEN_FILE",
                )
            if list(call.args[1:4]) == ["storage", "managed-folders", "describe"]:
                return ProcessResult(
                    args=call.args, returncode=0, stdout='{"name": "agents/worker/"}\n'
                )
            if list(call.args[1:3]) == ["storage", "ls"]:
                if gcloud_ls_denied:
                    return ProcessResult(
                        args=call.args,
                        returncode=1,
                        stderr=(
                            "ERROR: (gcloud.storage.ls) HTTPError 403: caller does "
                            "not have storage.objects.list access."
                        ),
                    )
                return ProcessResult(
                    args=call.args,
                    returncode=1,
                    stderr="ERROR: One or more URLs matched no objects.",
                )
            if list(call.args[1:3]) == ["storage", "cp"]:
                if gcloud_cp_fail:
                    return ProcessResult(
                        args=call.args,
                        returncode=1,
                        stderr="HTTPError 403: storage.objects.create denied",
                    )
                src_path = Path(call.args[-2])
                dest_uri = call.args[-1]
                if captured_publish is not None:
                    captured_publish.append((dest_uri, src_path.read_text(encoding="utf-8")))
                return ProcessResult(args=call.args, returncode=0)
            return ProcessResult(args=call.args, returncode=1, stderr="unexpected")

        runner.register_prefix(["/fake/gcloud"], _gcloud_handler)

        def _marina_handler(call: FakeProcessCall) -> ProcessResult:
            if list(call.args[1:3]) == ["list", "--json"]:
                return ProcessResult(
                    args=call.args, returncode=0, stdout=json.dumps([dep])
                )
            if list(call.args[1:3]) == ["get", "dep-1111"]:
                if marina_get_timeout:
                    return ProcessResult(
                        args=call.args,
                        returncode=-1,
                        stdout=json.dumps(dep),
                        stderr="",
                        timed_out=True,
                    )
                return ProcessResult(
                    args=call.args, returncode=0, stdout=json.dumps(dep)
                )
            return ProcessResult(args=call.args, returncode=1, stderr="unexpected")

        runner.register_prefix(["/fake/marina"], _marina_handler)
        return ctx, factory, http_transport, roster_path, env

    def test_parser_registers_otto_doctor_subcommand(self) -> None:
        parser = argparse.ArgumentParser()
        subparsers = parser.add_subparsers(dest="command")
        register_parser(subparsers)
        ns = parser.parse_args(
            ["otto", "doctor", "--roster", "/tmp/r.json", "--publish", "--json"]
        )
        self.assertEqual(ns.otto_cmd, "doctor")
        self.assertTrue(ns.publish)
        self.assertTrue(ns.json)

    def test_healthy_capsule_redacts_secrets_and_info_checks_stay_green(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            ctx, factory, http_transport, roster_path, env = self._setup_context(
                tmp_path, roster_subdir="täst_中文_🚀"
            )
            cmd = OttoDoctorCommand(
                tool_paths=_fake_tools(),
                environ=env,
                http_transport=http_transport,
                local_hostname="cpl-active.example.test",
            )
            args = argparse.Namespace(roster=str(roster_path), publish=False, json=True)
            res = cmd.execute(args, ctx)
            data = res.data

            self.assertEqual(data["health"], "healthy")
            self.assertEqual(data["probes"]["gerrit"]["status"], "ok")
            self.assertEqual(data["probes"]["android_build"]["status"], "ok")
            self.assertEqual(data["probes"]["android_build"]["sample_build_id"], "10000001")
            self.assertTrue(data["probes"]["gcs"]["shared_folder_ok"])
            self.assertTrue(data["probes"]["gcs"]["own_folder_ok"])
            # Every roster-backed probe resolves its access ID in fleet.access.
            for probe_key in ("gerrit", "android_build", "gcs", "crash_query_api", "crash_f1"):
                self.assertIs(data["probes"][probe_key]["required"], True, probe_key)
                self.assertNotIn(
                    "fleet.access has no", data["probes"][probe_key]["detail"], probe_key
                )
            self.assertEqual(data["probes"]["crash_query_api"]["status"], "ok")
            self.assertEqual(data["probes"]["crash_f1"]["status"], "ok")
            self.assertEqual(data["probes"]["buganizer"]["status"], "ok")
            self.assertEqual(data["probes"]["ugim_v2"]["status"], "ok")
            self.assertEqual(data["marina"]["status"], "ok")

            # Active instance matched top-level instanceId (ignored stale gerrit-stale sidecar).
            self.assertEqual(
                data["marina"]["sidecars"]["matched_instance_id"],
                "cpl-active.example.test",
            )
            self.assertEqual(data["marina"]["gerrit_watcher"]["status"], "info")
            self.assertFalse(data["marina"]["gerrit_watcher"]["running"])
            self.assertEqual(data["tooling"]["aemu_harness"]["status"], "info")
            self.assertFalse(data["tooling"]["aemu_harness"]["installed"])
            self.assertEqual(data["tooling"]["emu_dev_cli"]["commit_short"], "abcdef12")
            self.assertNotIn("source_dir", data["tooling"]["emu_dev_cli"])

            serialized = json.dumps(data)
            self.assertEqual(find_secret_leaks(serialized), [])
            self.assertNotIn("SECRET_TOP_LEVEL_CSRF_999", serialized)
            self.assertNotIn("SECRET_ACTIVE_CSRF_888", serialized)
            self.assertNotIn("secret_sidecar_tok_1", serialized)
            self.assertNotIn("SUPER_SECRET_KEY_MATERIAL", serialized)
            self.assertNotIn(_FAKE_OAUTH_TOKEN, serialized)
            self.assertNotIn(_FAKE_OAUTH_TOKEN, res.markdown_table or "")

            self.assertEqual(len(http_transport.calls), 1)
            self.assertEqual(
                http_transport.calls[0].headers["Authorization"],
                f"Bearer {_FAKE_OAUTH_TOKEN}",
            )
            for call in factory.process_runner.calls:
                self.assertEqual(call.input_text, "")
                self.assertNotIn(_FAKE_OAUTH_TOKEN, " ".join(call.args))

            gcp_dir = Path(env["HOME"]) / ".config" / "gcp"
            self.assertEqual(list(gcp_dir.glob(".otto_gcs_token.*")), [])

    def test_ugim_layer1_gaia_id_zero_recommends_capsule_restart(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ctx, _, http_transport, roster_path, env = self._setup_context(
                Path(td),
                gaia_id=0,
                f1_error=(
                    "generic::invalid_argument: Cannot resolve prod username "
                    "'groupagent-synth-worker' in request: User not found in diff map"
                ),
            )
            cmd = OttoDoctorCommand(
                tool_paths=_fake_tools(),
                environ=env,
                http_transport=http_transport,
                local_hostname="cpl-active.example.test",
            )
            res = cmd.execute(
                argparse.Namespace(roster=str(roster_path), publish=False, json=True),
                ctx,
            )
            ugim = res.data["probes"]["ugim_v2"]
            self.assertEqual(ugim["layer1_loas_cert"]["action_needed"], "capsule_restart")
            self.assertTrue(ugim["layer1_loas_cert"]["gaia_id_zero"])
            self.assertEqual(ugim["layer2_cloud_iam_zanpati"]["state"], "blocked_by_layer1")
            self.assertEqual(res.data["health"], "unhealthy")

    def test_ugim_layer2_nonzero_gaia_id_with_aclcheck_ok_detects_zanpati_push_wait(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ctx, _, http_transport, roster_path, env = self._setup_context(
                Path(td),
                gaia_id=555555,
                aclcheck_crash_ok=True,
                f1_error="ERROR: f1::NOT_AUTHORIZED: Permission datahub.entries.getData denied",
            )
            cmd = OttoDoctorCommand(
                tool_paths=_fake_tools(),
                environ=env,
                http_transport=http_transport,
                local_hostname="cpl-active.example.test",
            )
            res = cmd.execute(
                argparse.Namespace(roster=str(roster_path), publish=False, json=True),
                ctx,
            )
            ugim = res.data["probes"]["ugim_v2"]
            self.assertEqual(ugim["layer1_loas_cert"]["status"], "ok")
            self.assertTrue(ugim["layer1_loas_cert"]["gaia_id_present"])
            self.assertEqual(ugim["layer2_cloud_iam_zanpati"]["state"], "propagating")
            self.assertEqual(res.data["probes"]["crash_f1"]["status"], "warn")
            self.assertEqual(res.data["health"], "degraded")

    def test_marina_config_flags_missing_team_group_and_mention_policy_drift(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bad_dep = _marina_deployment(
                team_groups=["other-group"],
                authorized_group="mdb/other-group",
                only_reply_when_mentioned=False,
                filter_notif=False,
                experiment_arms="disable_only_reply_when_mentioned:enabled",
            )
            ctx, _, http_transport, roster_path, env = self._setup_context(
                Path(td), marina_dep=bad_dep
            )
            cmd = OttoDoctorCommand(
                tool_paths=_fake_tools(),
                environ=env,
                http_transport=http_transport,
                local_hostname="cpl-active.example.test",
            )
            res = cmd.execute(
                argparse.Namespace(roster=str(roster_path), publish=False, json=True),
                ctx,
            )
            marina = res.data["marina"]
            self.assertEqual(marina["status"], "fail")
            self.assertFalse(marina["user_config"]["includes_team_agents_group"])
            self.assertEqual(marina["user_config"]["mention_policy_status"], "fail")
            self.assertIn("onlyReplyWhenMentioned", marina["user_config"]["mention_policy_detail"])
            self.assertIn(
                "filterByGchatNotificationSettings",
                marina["user_config"]["mention_policy_detail"],
            )
            self.assertEqual(res.data["health"], "unhealthy")

    def test_marina_unset_only_reply_when_mentioned_defaults_to_true(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dep = _marina_deployment()
            del dep["blueprintBinding"]["userConfig"]["onlyReplyWhenMentioned"]
            ctx, _, http_transport, roster_path, env = self._setup_context(
                Path(td), marina_dep=dep
            )
            cmd = OttoDoctorCommand(
                tool_paths=_fake_tools(),
                environ=env,
                http_transport=http_transport,
                local_hostname="cpl-active.example.test",
            )
            res = cmd.execute(
                argparse.Namespace(roster=str(roster_path), publish=False, json=True),
                ctx,
            )
            self.assertEqual(
                res.data["marina"]["user_config"]["mention_policy_status"], "ok"
            )
            self.assertEqual(res.data["marina"]["status"], "ok")

    def test_optional_crash_denials_stay_info_not_fail(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ctx, _, http_transport, roster_path, env = self._setup_context(
                Path(td),
                worker_crash_required=False,
                aclcheck_crash_ok=False,
                crash_api_ok=False,
                f1_error="ERROR: f1::NOT_AUTHORIZED: Permission datahub.entries.getData denied",
            )
            cmd = OttoDoctorCommand(
                tool_paths=_fake_tools(),
                environ=env,
                http_transport=http_transport,
                local_hostname="cpl-active.example.test",
            )
            res = cmd.execute(
                argparse.Namespace(roster=str(roster_path), publish=False, json=True),
                ctx,
            )
            self.assertEqual(res.data["probes"]["crash_query_api"]["status"], "info")
            self.assertEqual(res.data["probes"]["crash_f1"]["status"], "info")
            self.assertEqual(res.data["health"], "healthy")

    def test_publish_uploads_sanitized_json_and_blocks_secret_leaks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            captured: list[tuple[str, str]] = []
            ctx, factory, http_transport, roster_path, env = self._setup_context(
                Path(td), captured_publish=captured
            )
            cmd = OttoDoctorCommand(
                tool_paths=_fake_tools(),
                environ=env,
                http_transport=http_transport,
                local_hostname="cpl-active.example.test",
            )
            res = cmd.execute(
                argparse.Namespace(roster=str(roster_path), publish=True, json=True),
                ctx,
            )
            self.assertEqual(len(captured), 1)
            dest_uri, body = captured[0]
            self.assertEqual(dest_uri, "gs://synth-bucket/agents/shared/doctor/worker.json")
            self.assertEqual(find_secret_leaks(body), [])
            uploaded = json.loads(body)
            self.assertTrue(uploaded["probes"]["gcs"]["own_folder_ok"])
            self.assertTrue(res.data["published"]["ok"])
            self.assertEqual(res.data["published"]["uri"], dest_uri)

            # Defense-in-depth: refuse to upload if find_secret_leaks triggers.
            roster = load_roster(roster_path)
            with mock.patch(
                "commands.otto.doctor_render.find_secret_leaks",
                return_value=["jetskiCsrfToken"],
            ):
                with self.assertRaises(ExecutionError) as err_ctx:
                    publish_doctor_report(
                        factory.process_runner,
                        _fake_tools(),
                        payload={"health": "healthy"},
                        roster=roster,
                        agent_slug="worker",
                        base_env=env,
                    )
            self.assertEqual(err_ctx.exception.error_code, "SECRET_LEAK_BLOCKED")

            # Defense-in-depth: reject unsafe agent_slug path traversal / slashes.
            for bad_slug in ("../escape", "a/b", "..", ".", ""):
                with self.assertRaises(UsageError):
                    publish_doctor_report(
                        factory.process_runner,
                        _fake_tools(),
                        payload={"health": "healthy"},
                        roster=roster,
                        agent_slug=bad_slug,
                        base_env=env,
                    )

    def test_hardening_text_redaction_marina_timeout_and_gcs_403_not_empty(self) -> None:
        raw_snippet = (
            'err: "jetskiCsrfToken": "SECRET_CSRF_42" '
            'oauth2_token: "raw_tok_99" '
            "https://host.example.test/?token=secret_q"
        )
        scrubbed = redact_text_secrets(raw_snippet)
        self.assertNotIn("SECRET_CSRF_42", scrubbed)
        self.assertNotIn("raw_tok_99", scrubbed)
        self.assertNotIn("secret_q", scrubbed)
        self.assertEqual(find_secret_leaks(json.dumps({"detail": scrubbed})), [])

        # GCS 403 error mentioning a path with 404 or "matched no" is NOT empty.
        self.assertFalse(
            _is_empty_gcs_ls(
                "HTTPError 403: caller does not have storage.objects.list "
                "(path /tmp/12340499; matched no objects)",
                "",
            )
        )
        self.assertTrue(_is_empty_gcs_ls("ERROR: One or more URLs matched no objects.", ""))

        # Timed-out `marina get` must never echo stdout (which holds jetskiCsrfToken).
        with tempfile.TemporaryDirectory() as td:
            ctx, _, http_transport, roster_path, env = self._setup_context(
                Path(td), marina_get_timeout=True
            )
            cmd = OttoDoctorCommand(
                tool_paths=_fake_tools(),
                environ=env,
                http_transport=http_transport,
                local_hostname="cpl-active.example.test",
            )
            res = cmd.execute(
                argparse.Namespace(roster=str(roster_path), publish=False, json=True),
                ctx,
            )
            marina = res.data["marina"]
            self.assertEqual(marina["status"], "fail")
            self.assertIn("timed out", marina["detail"])
            serialized = json.dumps(res.data)
            self.assertNotIn("SECRET_TOP_LEVEL_CSRF_999", serialized)
            self.assertEqual(find_secret_leaks(serialized), [])

    def test_ps1_review_regressions(self) -> None:
        # 1. Secret redaction edge cases: ws/wss, relative ?token=, truncated PEM &
        #    serialized_private_key, JSON/single-quoted tokens, CSRF & Cookie headers.
        for raw, secret in (
            ("ws://127.0.0.1:8081/ws?token=SECRET_WS_99", "SECRET_WS_99"),
            ("wss://host.example.test/ws?access_token=SECRET_WSS_88", "SECRET_WSS_88"),
            ("GET /ws?token=SECRET_REL_99 failed", "SECRET_REL_99"),
            ("-----BEGIN RSA PRIVATE KEY-----\nMIIE_SECRET_TRUNC", "MIIE_SECRET_TRUNC"),
            ('serialized_private_key: "TRUNCATED_KEY', "TRUNCATED_KEY"),
            ('{"oauth2_token": "SECRET_JSON_OAUTH"}', "SECRET_JSON_OAUTH"),
            ("{'jetskiCsrfToken': 'SECRET_SINGLE_CSRF'}", "SECRET_SINGLE_CSRF"),
            ("x-codeium-csrf-token: SECRET_HDR_CSRF", "SECRET_HDR_CSRF"),
            ("Cookie: SID=SECRET_COOKIE_1; OSID=SECRET_COOKIE_2", "SECRET_COOKIE_1"),
        ):
            scrubbed = redact_text_secrets(raw)
            self.assertNotIn(secret, scrubbed)
            self.assertEqual(find_secret_leaks(json.dumps({"detail": scrubbed})), [])

        # Multiline PEM block in F1 stderr must be redacted before line splitting.
        from commands.otto.doctor_crash_and_tooling import _best_f1_error_line

        f1_pem = (
            "-----BEGIN RSA PRIVATE KEY-----\n"
            "ERROR: MIIE_PRIVATE_KEY_LINE_SECRET\n"
            "-----END RSA PRIVATE KEY-----\n"
            "ERROR: f1::NOT_AUTHORIZED: denied\n"
        )
        best_line = _best_f1_error_line(f1_pem)
        self.assertNotIn("MIIE_PRIVATE_KEY_LINE_SECRET", best_line)
        self.assertIn("f1::NOT_AUTHORIZED", best_line)

        # 2. _select_otto_deployment principal isolation + email normalization + instanceFqdn.
        from commands.otto.doctor_marina import (
            _select_active_instance,
            _select_otto_deployment,
        )

        other = [
            {
                "deploymentId": "dep-other",
                "identity": "groupagent-other@example.test",
                "alias": "otto",
                "provisioningConfig": {"product": "PRODUCT_OTTO"},
            }
        ]
        self.assertIsNone(
            _select_otto_deployment(
                other, principal="groupagent-me", deployment_id_hint=None
            )
        )
        self.assertIsNone(
            _select_otto_deployment(
                other, principal="human-steward", deployment_id_hint=None
            )
        )
        self.assertIsNotNone(
            _select_otto_deployment(
                other, principal="groupagent-other", deployment_id_hint=None
            )
        )
        fqdn_dep = {
            "instanceId": "nonmatching-id",
            "instances": [
                {"instanceId": "old", "instanceFqdn": "old.example.test"},
                {"instanceId": "new", "instanceFqdn": "active.example.test"},
            ],
        }
        matched_inst = _select_active_instance(
            fqdn_dep, local_hostname="active.example.test"
        )
        self.assertIsNotNone(matched_inst)
        assert matched_inst is not None
        self.assertEqual(matched_inst["instanceId"], "new")

        # 3. Marina multi-issue detail preservation + disable_only_reply_when_mentioned fail
        #    + UGIM Layer 2 unverified != ok + multiline JSON Android Build HTTP error.
        with tempfile.TemporaryDirectory() as td:
            bad_dep = _marina_deployment(
                team_groups=["other-group"],
                authorized_group="mdb/other-group",
                only_reply_when_mentioned=True,
                filter_notif=False,
                experiment_arms="disable_only_reply_when_mentioned:enabled",
            )
            bad_dep["status"] = "DEPLOYMENT_STATUS_ERROR"
            ctx, _, ht, rp, env = self._setup_context(
                Path(td),
                marina_dep=bad_dep,
                gaia_id=555555,
                aclcheck_crash_ok=True,
                f1_error="ERROR: RPC_RESTRICTIONS_VIOLATION: credential does not permit access",
            )
            ht.queue_get_error(
                403,
                "Forbidden",
                body_text='{\n  "error": {\n    "code": 403,\n    "message": "Caller lacks permission"\n  }\n}',
            )
            res = OttoDoctorCommand(
                tool_paths=_fake_tools(),
                environ=env,
                http_transport=ht,
                local_hostname="cpl-active.example.test",
            ).execute(argparse.Namespace(roster=str(rp), publish=False, json=True), ctx)
            self.assertEqual(res.data["marina"]["user_config"]["mention_policy_status"], "fail")
            self.assertIn("DEPLOYMENT_STATUS_ERROR", res.data["marina"]["detail"])
            self.assertIn("filterByGchatNotificationSettings", res.data["marina"]["detail"])
            self.assertNotEqual(res.data["probes"]["ugim_v2"]["status"], "ok")
            self.assertFalse(res.data["probes"]["ugim_v2"]["probe_ok"])
            self.assertIn(
                "Caller lacks permission", res.data["probes"]["android_build"]["detail"]
            )

    def test_human_cert_email_principal_buganizer_fallback_and_publish_failure(self) -> None:
        # 1. Human personal LOAS2 cert (UserCertificate, no RoleCertificate) -> info/not_applicable.
        human_cert_raw = (
            "Credentials: <\n"
            "  Cert: <\n"
            "    ThinMintDescription: <\n"
            "      not_before: 1795142940564\n"
            "      not_after: 1795748040564\n"
            "      restrictions: {\n"
            "        [security_loas_l2.UserCertificate]: {\n"
            '          user: "human-dev"\n'
            "        }\n"
            "      }\n"
            "    >\n"
            "  >\n"
            ">\n"
        )
        human_info = parse_gcertstatus_loas2(human_cert_raw)
        self.assertFalse(human_info.has_role_certificate)
        self.assertFalse(human_info.gaia_id_zero)

        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            ctx, factory, ht, rp, env = self._setup_context(tmp_path)
            roster = load_roster(rp)
            # Strip optional services to verify ctx.services.has() guard does not raise.
            for svc_key in (SERVICE_ARTIFACT, SERVICE_F1_SQL, SERVICE_BUGANIZER):
                ctx.services._instances.pop(svc_key, None)
                ctx.services._factories.pop(svc_key, None)

            factory.process_runner.calls.clear()
            # Email-shaped principal must not double-append @example.test.
            from commands.otto.doctor_probes import probe_android_build, probe_buganizer
            from commands.otto.doctor_ugim import evaluate_ugim_v2

            ugim_human = evaluate_ugim_v2(
                factory.process_runner,
                _fake_tools(),
                cert_info=human_info,
                cert_error=None,
                principal="human-dev",
                roster_agent=None,
                fleet=roster.fleet,
                f1_probe={"probe_ok": False, "error_kind": "unavailable"},
            )
            self.assertEqual(ugim_human["status"], "info")
            self.assertEqual(ugim_human["state"], "not_applicable")
            self.assertIsNone(ugim_human["layer1_loas_cert"]["action_needed"])
            self.assertNotIn("restart", ugim_human["detail"].lower())

            ab_res = probe_android_build(
                factory.process_runner,
                _fake_tools(),
                principal="groupagent-synth-worker@example.test",
                email_domain="example.test",
                artifact_service=None,
                http_transport=ht,
                required=True,
            )
            self.assertEqual(ab_res["status"], "ok")
            stubby_calls = [
                " ".join(c.args)
                for c in factory.process_runner.calls
                if "CorpLogin.Exchange" in " ".join(c.args)
            ]
            self.assertTrue(stubby_calls)
            self.assertNotIn("@example.test@example.test", stubby_calls[-1])

            # Buganizer --enable_local_proxy=false fallback success and failure.
            factory.process_runner.register_prefix(
                ["/fake/issues"],
                ProcessResult(
                    args=("/fake/issues",),
                    returncode=0,
                    stdout="12345: Synthetic tracker issue\n",
                ),
            )
            bug_ok = probe_buganizer(
                factory.process_runner,
                _fake_tools(),
                buganizer_service=None,
                tracker_component_id=12345,
            )
            self.assertEqual(bug_ok["status"], "ok")
            self.assertEqual(bug_ok["source"], "issues_cli_no_proxy")
            self.assertEqual(bug_ok["results_count"], 1)

            # Use a fresh runner for failing Buganizer CLI and failing gcloud cp publish.
            fail_factory = FakeServiceFactory()
            fail_factory.process_runner.register_prefix(
                ["/fake/issues"],
                ProcessResult(
                    args=("/fake/issues",),
                    returncode=1,
                    stderr="PERMISSION_DENIED: no access",
                ),
            )
            bug_fail = probe_buganizer(
                fail_factory.process_runner,
                _fake_tools(),
                buganizer_service=None,
                tracker_component_id=12345,
            )
            self.assertEqual(bug_fail["status"], "fail")
            self.assertIn("PERMISSION_DENIED", bug_fail["detail"])

            fail_factory.process_runner.register_prefix(
                ["/fake/loas_check"],
                ProcessResult(
                    args=("/fake/loas_check",),
                    returncode=0,
                    stdout="Available LOAS2 default role: mdbuser/groupagent-synth-worker\n",
                ),
            )
            fail_factory.process_runner.register_prefix(
                ["/fake/stubby"],
                ProcessResult(
                    args=("/fake/stubby",),
                    returncode=0,
                    stdout=f'oauth2_token: "{_FAKE_OAUTH_TOKEN}"\n',
                ),
            )
            fail_factory.process_runner.register_prefix(
                ["/fake/gcloud"],
                ProcessResult(
                    args=("/fake/gcloud",),
                    returncode=1,
                    stderr="HTTPError 403: storage.objects.create denied",
                ),
            )
            with self.assertRaises(ExecutionError) as pub_err:
                publish_doctor_report(
                    fail_factory.process_runner,
                    _fake_tools(),
                    payload={"health": "healthy"},
                    roster=roster,
                    agent_slug="worker",
                    base_env=env,
                )
            self.assertIn("storage.objects.create denied", pub_err.exception.message)

            # Verify execute() tolerates missing optional services when unregistered.
            min_factory = FakeServiceFactory()
            min_ctx = ExecutionContext.for_testing(tmp_path / "min_app", factory=min_factory)
            for svc_key in (SERVICE_ARTIFACT, SERVICE_F1_SQL, SERVICE_BUGANIZER):
                min_ctx.services._instances.pop(svc_key, None)
                min_ctx.services._factories.pop(svc_key, None)
            min_factory.process_runner.register_prefix(
                ["/fake/gcertstatus"],
                ProcessResult(args=("/fake/gcertstatus",), returncode=0, stdout=human_cert_raw),
            )
            min_factory.process_runner.register_prefix(
                ["/fake/loas_check"],
                ProcessResult(
                    args=("/fake/loas_check",),
                    returncode=0,
                    stdout="Available LOAS2 default role: human-dev\n",
                ),
            )
            min_factory.process_runner.register_prefix(
                ["/fake/gob-curl"],
                ProcessResult(
                    args=("/fake/gob-curl",),
                    returncode=0,
                    stdout=')]}\'\n{"_account_id": 77}\n',
                ),
            )
            min_factory.process_runner.register_prefix(
                ["/fake/issues"],
                ProcessResult(
                    args=("/fake/issues",),
                    returncode=0,
                    stdout="1001: Synthetic tracker issue\n",
                ),
            )
            min_factory.process_runner.register_prefix(
                ["/fake/gcloud"],
                ProcessResult(args=("/fake/gcloud",), returncode=0, stdout="human-dev@example.test\n"),
            )
            min_factory.process_runner.register_prefix(
                ["/fake/marina"],
                ProcessResult(args=("/fake/marina",), returncode=0, stdout="[]"),
            )
            min_res = OttoDoctorCommand(
                tool_paths=_fake_tools(),
                environ={"HOME": env["HOME"], "USER": "human-dev"},
                http_transport=ht,
                local_hostname="workstation.example.test",
            ).execute(argparse.Namespace(roster=str(rp), publish=False, json=True), min_ctx)
            self.assertEqual(min_res.data["probes"]["crash_f1"]["status"], "info")
            self.assertEqual(min_res.data["probes"]["android_build"]["status"], "info")
            self.assertEqual(min_res.data["probes"]["ugim_v2"]["status"], "info")

    def test_ps2_review_regressions_and_failure_branches(self) -> None:
        from commands.otto.cli_tools import GcsAuthContext
        from commands.otto.doctor_probes import (
            probe_android_build,
            probe_buganizer,
            probe_gcs,
            probe_gerrit,
        )
        from commands.otto.doctor_ugim import inspect_loas2_cert

        # 1. Renamed access IDs in fleet.access must not silently degrade failures to info.
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            ctx, _, ht, rp, env = self._setup_context(
                tmp_path,
                crash_api_ok=False,
                aclcheck_crash_ok=False,
                f1_error="ERROR: f1::NOT_AUTHORIZED: denied",
            )
            raw_roster = json.loads(rp.read_text(encoding="utf-8"))
            renamed_ids = ("cloud_access", "crash_api", "crash_dremel", "build_api")
            for spec in raw_roster["fleet"]["access"]:
                if spec["id"] in renamed_ids:
                    spec["id"] = f"{spec['id']}_renamed"
            for agent in raw_roster["agents"]:
                agent["required_access"] = [
                    f"{aid}_renamed" if aid in renamed_ids else aid
                    for aid in agent["required_access"]
                ]
            rp.write_text(json.dumps(raw_roster), encoding="utf-8")
            res = OttoDoctorCommand(
                tool_paths=_fake_tools(),
                environ=env,
                http_transport=ht,
                local_hostname="cpl-active.example.test",
            ).execute(argparse.Namespace(roster=str(rp), publish=False, json=True), ctx)
            self.assertEqual(res.data["probes"]["crash_query_api"]["status"], "fail")
            self.assertIn("crash_api", res.data["probes"]["crash_query_api"]["detail"])
            self.assertEqual(res.data["probes"]["crash_f1"]["status"], "fail")
            self.assertIn("crash_dremel", res.data["probes"]["crash_f1"]["detail"])
            # Unknown IDs resolve to `required=None`; passing probes carry no note.
            for probe_key in ("gcs", "android_build"):
                self.assertIsNone(res.data["probes"][probe_key]["required"], probe_key)
                self.assertEqual(res.data["probes"][probe_key]["status"], "ok", probe_key)
                self.assertNotIn(
                    "fleet.access has no", res.data["probes"][probe_key]["detail"]
                )
            self.assertEqual(res.data["health"], "unhealthy")

        # 2. Failed --publish preserves full probe report via CommandResult.failure,
        #    while SECRET_LEAK_BLOCKED still raises.
        with tempfile.TemporaryDirectory() as td:
            ctx2, _, ht2, rp2, env2 = self._setup_context(
                Path(td), gcloud_cp_fail=True
            )
            cmd = OttoDoctorCommand(
                tool_paths=_fake_tools(),
                environ=env2,
                http_transport=ht2,
                local_hostname="cpl-active.example.test",
            )
            fail_res = cmd.execute(
                argparse.Namespace(roster=str(rp2), publish=True, json=True), ctx2
            )
            self.assertFalse(fail_res.ok)
            self.assertNotEqual(fail_res.exit_code, 0)
            self.assertEqual(fail_res.data["status"], "error")
            self.assertFalse(fail_res.data["published"]["ok"])
            self.assertEqual(
                fail_res.data["published"]["uri"],
                "gs://synth-bucket/agents/shared/doctor/worker.json",
            )
            self.assertIn("storage.objects.create denied", fail_res.data["published"]["error"])
            self.assertEqual(fail_res.data["probes"]["gerrit"]["status"], "ok")
            self.assertIn("Published report:", fail_res.markdown_table or "")

            with mock.patch(
                "commands.otto.doctor_render.find_secret_leaks",
                return_value=["jetskiCsrfToken"],
            ):
                with self.assertRaises(ExecutionError) as leak_ctx:
                    cmd.execute(
                        argparse.Namespace(roster=str(rp2), publish=True, json=True),
                        ctx2,
                    )
            self.assertEqual(leak_ctx.exception.error_code, "SECRET_LEAK_BLOCKED")

        # 3. Empty Buganizer search (0 issues) returns warn on both service and CLI paths.
        with tempfile.TemporaryDirectory() as td:
            ctx, _, ht, rp, env = self._setup_context(
                Path(td), seed_buganizer_issue=False
            )
            res = OttoDoctorCommand(
                tool_paths=_fake_tools(),
                environ=env,
                http_transport=ht,
                local_hostname="cpl-active.example.test",
            ).execute(argparse.Namespace(roster=str(rp), publish=False, json=True), ctx)
            self.assertEqual(res.data["probes"]["buganizer"]["status"], "warn")
            self.assertFalse(res.data["probes"]["buganizer"]["probe_ok"])
            self.assertEqual(res.data["probes"]["buganizer"]["results_count"], 0)
            self.assertEqual(res.data["health"], "degraded")

        empty_cli_factory = FakeServiceFactory()
        empty_cli_factory.process_runner.register_prefix(
            ["/fake/issues"],
            ProcessResult(args=("/fake/issues",), returncode=0, stdout="No bugs found\n"),
        )
        empty_bug = probe_buganizer(
            empty_cli_factory.process_runner,
            _fake_tools(),
            buganizer_service=None,
            tracker_component_id=4294967295,
        )
        self.assertEqual(empty_bug["status"], "warn")
        self.assertFalse(empty_bug["probe_ok"])
        self.assertEqual(empty_bug["results_count"], 0)

        # 4. Uncovered branches: GCS auth failure + missing own folder, unprovisioned Gerrit,
        #    ArtifactService human path, inspect_loas2_cert empty output, publish auth fallback.
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            _, _, _, rp, env = self._setup_context(tmp_path)
            roster = load_roster(rp)

            # (a) GCS auth failure
            gcs_auth_fail_factory = FakeServiceFactory()
            gcs_auth_fail_factory.process_runner.register_prefix(
                ["/fake/loas_check"],
                ProcessResult(
                    args=("/fake/loas_check",),
                    returncode=0,
                    stdout="Available LOAS2 default role: mdbuser/groupagent-synth-worker\n",
                ),
            )
            gcs_auth_fail_factory.process_runner.register_prefix(
                ["/fake/stubby"],
                ProcessResult(
                    args=("/fake/stubby",), returncode=1, stderr="PERMISSION_DENIED"
                ),
            )
            gcs_auth_res = probe_gcs(
                gcs_auth_fail_factory.process_runner,
                _fake_tools(),
                gcs_cfg=roster.fleet.gcs,
                email_domain=roster.fleet.email_domain,
                own_folder="agents/worker/",
                required=True,
                base_env=env,
            )
            self.assertEqual(gcs_auth_res["status"], "fail")
            self.assertFalse(gcs_auth_res["shared_folder_ok"])
            self.assertFalse(gcs_auth_res["own_folder_ok"])

            # (b) GCS missing own managed folder
            gcs_missing_factory = FakeServiceFactory()
            gcs_missing_factory.process_runner.register_prefix(
                ["/fake/loas_check"],
                ProcessResult(
                    args=("/fake/loas_check",),
                    returncode=0,
                    stdout="Available LOAS2 default role: mdbuser/groupagent-synth-worker\n",
                ),
            )
            gcs_missing_factory.process_runner.register_prefix(
                ["/fake/stubby"],
                ProcessResult(
                    args=("/fake/stubby",),
                    returncode=0,
                    stdout=f'oauth2_token: "{_FAKE_OAUTH_TOKEN}"\n',
                ),
            )

            def _gcloud_missing_own(call: FakeProcessCall) -> ProcessResult:
                if list(call.args[1:4]) == ["storage", "managed-folders", "describe"]:
                    return ProcessResult(
                        args=call.args,
                        returncode=1,
                        stderr="HTTPError 404: The specified managed folder does not exist.",
                    )
                return ProcessResult(args=call.args, returncode=0, stdout="gs://synth-bucket/agents/shared/a\n")

            gcs_missing_factory.process_runner.register_prefix(
                ["/fake/gcloud"], _gcloud_missing_own
            )
            gcs_missing_res = probe_gcs(
                gcs_missing_factory.process_runner,
                _fake_tools(),
                gcs_cfg=roster.fleet.gcs,
                email_domain=roster.fleet.email_domain,
                own_folder="agents/worker/",
                required=True,
                base_env=env,
            )
            self.assertEqual(gcs_missing_res["status"], "fail")
            self.assertTrue(gcs_missing_res["shared_folder_ok"])
            self.assertFalse(gcs_missing_res["own_folder_ok"])

            # (c) Unprovisioned / HTML error page Gerrit rejections
            gerrit_cases = (
                (
                    "<!DOCTYPE html><style>" + ("x" * 300) + "</style>"
                    "<title>Error 400 (Bad Request)</title>"
                    "<p>User has no Gerrit Account. Visit the UI to create a Gerrit Account.</p>",
                    "User has no Gerrit Account",
                ),
                (
                    "<!DOCTYPE html><title>Error NOT_FOUND</title>\nerror_type: HOST_NOT_FOUND\n",
                    "fleet.source_access.gerrit_host",
                ),
                (
                    "<!DOCTYPE html><title>Error 500</title>",
                    "Error 500",
                ),
                (
                    "plain text unauthorized",
                    "plain text unauthorized",
                ),
            )
            for body, expected_sub in gerrit_cases:
                gerrit_factory = FakeServiceFactory()
                gerrit_factory.process_runner.register_prefix(
                    ["/fake/gob-curl"],
                    ProcessResult(args=("/fake/gob-curl",), returncode=0, stdout=body),
                )
                gerrit_fail = probe_gerrit(
                    gerrit_factory.process_runner,
                    _fake_tools(),
                    gerrit_host="gerrit.example.test",
                    required=True,
                )
                self.assertEqual(gerrit_fail["status"], "fail")
                self.assertFalse(gerrit_fail["probe_ok"])
                self.assertIn(expected_sub, gerrit_fail["detail"])
                self.assertNotIn("<style>", gerrit_fail["detail"])

            # (d) ArtifactService non-role-agent path (valid, invalid, raising)
            class _FakeArtSvc:
                def __init__(self, result: dict[str, Any] | Exception) -> None:
                    self._result = result

                def check_auth(self) -> dict[str, Any]:
                    if isinstance(self._result, Exception):
                        raise self._result
                    return self._result

            ab_human_ok = probe_android_build(
                gerrit_factory.process_runner,
                _fake_tools(),
                principal="human-dev",
                email_domain="example.test",
                artifact_service=_FakeArtSvc({"valid": True, "auth_method": "LOAS"}),  # type: ignore[arg-type]
                http_transport=None,
                required=True,
            )
            self.assertEqual(ab_human_ok["status"], "ok")
            ab_human_bad = probe_android_build(
                gerrit_factory.process_runner,
                _fake_tools(),
                principal="human-dev",
                email_domain="example.test",
                artifact_service=_FakeArtSvc({"valid": False, "error_message": "expired"}),  # type: ignore[arg-type]
                http_transport=None,
                required=True,
            )
            self.assertEqual(ab_human_bad["status"], "fail")
            ab_human_err = probe_android_build(
                gerrit_factory.process_runner,
                _fake_tools(),
                principal="human-dev",
                email_domain="example.test",
                artifact_service=_FakeArtSvc(RuntimeError("ab crashed")),  # type: ignore[arg-type]
                http_transport=None,
                required=True,
            )
            self.assertEqual(ab_human_err["status"], "fail")

            # (e) inspect_loas2_cert empty stdout guard
            cert_factory = FakeServiceFactory()
            cert_factory.process_runner.register_prefix(
                ["/fake/gcertstatus"],
                ProcessResult(args=("/fake/gcertstatus",), returncode=0, stdout=""),
            )
            cert_info, cert_err = inspect_loas2_cert(
                cert_factory.process_runner, _fake_tools()
            )
            self.assertIsNone(cert_info)
            self.assertIn("no LOAS2 certificate metadata", cert_err or "")

            # (f) doctor_render auth.error=None fallback
            fake_auth = GcsAuthContext(
                ok=False,
                principal=None,
                account=None,
                is_agent=True,
                env=None,
                error=None,
            )
            with mock.patch("commands.otto.doctor_render.GcsAuthSession") as mock_sess:
                mock_sess.return_value.__enter__.return_value = fake_auth
                with self.assertRaises(ExecutionError) as auth_err:
                    publish_doctor_report(
                        cert_factory.process_runner,
                        _fake_tools(),
                        payload={"health": "healthy"},
                        roster=roster,
                        agent_slug="worker",
                        base_env=env,
                    )
            self.assertIn("GCS authentication unavailable", auth_err.exception.message)

    def _run_doctor(
        self,
        ctx: ExecutionContext,
        http_transport: FakeHttpTransport,
        roster_path: Path,
        env: dict[str, str],
        *,
        publish: bool = False,
    ) -> Any:
        cmd = OttoDoctorCommand(
            tool_paths=_fake_tools(),
            environ=env,
            http_transport=http_transport,
            local_hostname="cpl-active.example.test",
        )
        return cmd.execute(
            argparse.Namespace(roster=str(roster_path), publish=publish, json=True), ctx
        )

    def test_gcs_required_flag_follows_roster_cloud_access_entry(self) -> None:
        # Required `cloud_access`: a GCS denial is a hard failure without a missing-ID note.
        with tempfile.TemporaryDirectory() as td:
            ctx, _, ht, rp, env = self._setup_context(Path(td), gcloud_ls_denied=True)
            res = self._run_doctor(ctx, ht, rp, env)
            gcs = res.data["probes"]["gcs"]
            self.assertIs(gcs["required"], True)
            self.assertEqual(gcs["status"], "fail")
            self.assertIn("HTTPError 403", gcs["detail"])
            self.assertNotIn("fleet.access has no", gcs["detail"])
            self.assertEqual(res.data["health"], "unhealthy")

        # `cloud_access` listed in fleet.access but not required by the agent: info only.
        with tempfile.TemporaryDirectory() as td:
            ctx, _, ht, rp, env = self._setup_context(Path(td), gcloud_ls_denied=True)
            raw_roster = json.loads(rp.read_text(encoding="utf-8"))
            for agent in raw_roster["agents"]:
                agent["required_access"] = [
                    aid for aid in agent["required_access"] if aid != "cloud_access"
                ]
            rp.write_text(json.dumps(raw_roster), encoding="utf-8")
            res = self._run_doctor(ctx, ht, rp, env)
            gcs = res.data["probes"]["gcs"]
            self.assertIs(gcs["required"], False)
            self.assertEqual(gcs["status"], "info")
            self.assertEqual(res.data["health"], "healthy")

    def test_gob_curl_error_summary_strips_html_and_caps_input(self) -> None:
        self.assertEqual(
            summarize_gob_curl_error_body(_NO_ACCOUNT_PAGE), _NO_ACCOUNT_SUMMARY
        )
        self.assertEqual(
            summarize_gob_curl_error_body(_HOST_NOT_FOUND_PAGE), _HOST_NOT_FOUND_SUMMARY
        )
        self.assertEqual(
            summarize_gob_curl_error_body("\n  connection refused upstream\nsecond line\n"),
            "connection refused upstream",
        )
        self.assertEqual(summarize_gob_curl_error_body(""), "empty response")
        self.assertEqual(summarize_gob_curl_error_body("  \n"), "empty response")
        # Content beyond the cap is never parsed, which bounds regex work on bad bodies.
        late_title = "x" * MAX_GOB_CURL_ERROR_BODY_CHARS + "<title>LATE</title><p>tail</p>"
        self.assertEqual(
            summarize_gob_curl_error_body(late_title, max_chars=40), "x" * 37 + "..."
        )
        self.assertEqual(summarize_gob_curl_error_body("<script>" * 5000), "empty response")

    def test_gerrit_error_body_classification_and_redaction(self) -> None:
        host = "gerrit.example.test"
        prefix = "Gerrit /a/accounts/self"
        cases = (
            (
                _NO_ACCOUNT_PAGE,
                f"Gerrit account unprovisioned on {host} ({_NO_ACCOUNT_SUMMARY}).",
            ),
            (
                _HOST_NOT_FOUND_PAGE,
                f"Gerrit host error on {host} ({_HOST_NOT_FOUND_SUMMARY}); "
                "check fleet.source_access.gerrit_host.",
            ),
            (
                _gob_curl_error_page("Error 500 (Server Error)", "500. That&#39;s an error."),
                f"{prefix} returned HTML error on {host} "
                "(Error 500 (Server Error): 500. That's an error.); "
                "check fleet.source_access.gerrit_host and gob-curl auth.",
            ),
            (
                "plain text unauthorized\nsecond line\n",
                f"{prefix} rejected or unprovisioned (plain text unauthorized)",
            ),
            ("", f"{prefix} rejected or unprovisioned (empty/unauthenticated response)"),
        )
        for body, expected in cases:
            self.assertEqual(classify_gerrit_error_body(body, host=host), expected)

        # A token-bearing URL in the page never reaches the detail.
        url_detail = classify_gerrit_error_body(
            _gob_curl_error_page(
                "Error 401",
                f"Rejected https://{host}/a/accounts/self?access_token=SECRET_QTOK",
            ),
            host=host,
        )
        self.assertNotIn("SECRET_QTOK", url_detail)

        # Redaction runs before truncation: an OAuth token straddling the summary cut
        # must not leave a recognizable prefix behind.
        oauth_prefix = "ya" + "29."
        for filler_len in range(190, 216):
            body = _gob_curl_error_page(
                "E", "a" * filler_len + f" {oauth_prefix}SyntheticTokenBody0123456789"
            )
            self.assertNotIn(
                oauth_prefix, classify_gerrit_error_body(body, host=host), filler_len
            )

        # Redaction also runs after entity decoding, so `&#58;` cannot hide a header.
        encoded_detail = classify_gerrit_error_body(
            _gob_curl_error_page(
                "Error 401", "Authorization&#58; Basic dXNlcjpzZWNyZXQ="
            ),
            host=host,
        )
        self.assertNotIn("dXNlcjpzZWNyZXQ=", encoded_detail)
        self.assertEqual(find_secret_leaks(json.dumps({"detail": encoded_detail})), [])

    def test_ugim_missing_crash_spec_is_treated_as_required(self) -> None:
        zero_cert = parse_gcertstatus_loas2(_gcertstatus_output(gaia_id=0))
        live_cert = parse_gcertstatus_loas2(_gcertstatus_output(gaia_id=555555))
        forward_map = {"probe_ok": False, "error_kind": "ugim_forward_map"}
        generic_error = {"probe_ok": False, "error_kind": "error"}
        denied = {"probe_ok": False, "error_kind": "permission_denied"}
        worker_ldap = "groupagent-synth-worker"

        def _runner(acl_ok: bool | None) -> Any:
            runner = FakeServiceFactory().process_runner
            if acl_ok is not None:
                runner.register_prefix(
                    ["/fake/aclcheck"],
                    ProcessResult(
                        args=("/fake/aclcheck",),
                        returncode=0 if acl_ok else 1,
                        stdout="OK\n" if acl_ok else "Denied\n",
                    ),
                )
            return runner

        def _evaluate(runner: Any, roster: Any, agent: Any, cert: Any, f1: Any) -> Any:
            return evaluate_ugim_v2(
                runner,
                _fake_tools(),
                cert_info=cert,
                cert_error=None,
                principal=worker_ldap,
                roster_agent=agent,
                fleet=roster.fleet,
                f1_probe=f1,
            )

        with tempfile.TemporaryDirectory() as td:
            raw_no_spec = _synthetic_roster_dict(worker_crash_required=False)
            raw_no_spec["fleet"]["access"] = [
                spec
                for spec in raw_no_spec["fleet"]["access"]
                if spec["id"] != "crash_dremel"
            ]
            no_spec_path = Path(td) / "no_spec.json"
            no_spec_path.write_text(json.dumps(raw_no_spec), encoding="utf-8")
            no_spec = load_roster(no_spec_path)
            optional_path = Path(td) / "optional.json"
            optional_path.write_text(
                json.dumps(_synthetic_roster_dict(worker_crash_required=False)),
                encoding="utf-8",
            )
            optional = load_roster(optional_path)
        no_spec_worker = no_spec.find_agent_by_ldap(worker_ldap)
        optional_worker = optional.find_agent_by_ldap(worker_ldap)

        # No `crash_dremel` entry: required, never probes aclcheck, and says why.
        runner = _runner(None)
        res = _evaluate(runner, no_spec, no_spec_worker, zero_cert, forward_map)
        l2 = res["layer2_cloud_iam_zanpati"]
        self.assertEqual(runner.calls, [])
        self.assertEqual(res["layer1_loas_cert"]["status"], "fail")
        self.assertEqual((l2["state"], l2["status"]), ("blocked_by_layer1", "fail"))
        self.assertIn("no 'crash_dremel' entry", l2["detail"])
        self.assertEqual(res["status"], "fail")

        res = _evaluate(_runner(None), no_spec, no_spec_worker, live_cert, generic_error)
        l2 = res["layer2_cloud_iam_zanpati"]
        self.assertEqual(res["layer1_loas_cert"]["status"], "ok")
        self.assertEqual((l2["state"], l2["status"]), ("unverified", "warn"))
        self.assertIn("no 'crash_dremel' entry", l2["detail"])
        self.assertEqual((res["status"], res["probe_ok"]), ("warn", False))

        # Entry present but optional for the agent: Layer 1 and Layer 2 only warn.
        res = _evaluate(_runner(False), optional, optional_worker, zero_cert, forward_map)
        l2 = res["layer2_cloud_iam_zanpati"]
        self.assertEqual(res["layer1_loas_cert"]["status"], "warn")
        self.assertEqual((l2["state"], l2["status"]), ("blocked_by_layer1", "warn"))
        self.assertNotIn("crash_dremel' entry", l2["detail"])
        self.assertEqual(res["status"], "warn")

        # Optional, aclcheck OK, F1 failed for another reason: unverified stays info.
        res = _evaluate(_runner(True), optional, optional_worker, live_cert, generic_error)
        l2 = res["layer2_cloud_iam_zanpati"]
        self.assertEqual((l2["state"], l2["status"]), ("unverified", "info"))
        self.assertEqual((res["status"], res["probe_ok"]), ("info", False))

        # Caller absent from the roster: unknown requirement counts as required.
        res = _evaluate(_runner(False), optional, None, live_cert, denied)
        l2 = res["layer2_cloud_iam_zanpati"]
        self.assertEqual((l2["state"], l2["status"]), ("missing_acl", "fail"))
        self.assertEqual(res["status"], "fail")

    def test_publish_without_gcs_config_keeps_report_and_renders_unconfigured(self) -> None:
        rendered = render_doctor_markdown(
            {"published": {"ok": False, "uri": None, "error": "fleet.gcs is not configured"}}
        )
        self.assertIn(
            "Published report: <unconfigured> (ok=False) (fleet.gcs is not configured)",
            rendered.splitlines(),
        )
        rendered = render_doctor_markdown(
            {"published": {"ok": True, "uri": "gs://synth-bucket/x.json"}}
        )
        self.assertIn(
            "Published report: gs://synth-bucket/x.json (ok=True)", rendered.splitlines()
        )
        self.assertNotIn(
            "Published report", render_doctor_markdown({"published": {"ok": True}})
        )

        with tempfile.TemporaryDirectory() as td:
            ctx, _, ht, rp, env = self._setup_context(Path(td))
            raw_roster = json.loads(rp.read_text(encoding="utf-8"))
            del raw_roster["fleet"]["gcs"]
            rp.write_text(json.dumps(raw_roster), encoding="utf-8")
            res = self._run_doctor(ctx, ht, rp, env, publish=True)
            self.assertFalse(res.ok)
            self.assertEqual(res.exit_code, int(ExitCode.USAGE_ERROR))
            published = res.data["published"]
            self.assertEqual(
                (published["ok"], published["uri"], published["error_code"]),
                (False, None, "USAGE_ERROR"),
            )
            self.assertIn("fleet.gcs is not configured", published["error"])
            self.assertIn(
                "Published report: <unconfigured> (ok=False)", res.markdown_table or ""
            )
            self.assertEqual(res.data["probes"]["gerrit"]["status"], "ok")
            self.assertEqual(res.data["probes"]["gcs"]["status"], "info")


if __name__ == "__main__":
    unittest.main()
