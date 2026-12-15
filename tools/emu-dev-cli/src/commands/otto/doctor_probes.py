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

"""Gerrit, Android Build, GCS, and Buganizer probes for `otto doctor`."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from clients.artifact_service import (
    ANDROID_BUILD_SCOPE,
    ArtifactService,
    BUILD_API_BASE_URL,
    HttpStatusError,
    HttpTransport,
    UrllibHttpTransport,
)
from clients.buganizer_service import BuganizerService, parse_issues_cli_output
from commands.otto.cli_tools import (
    GcsAuthSession,
    OttoToolPaths,
    SHORT_CLI_TIMEOUT_SEC,
    mint_agent_oauth_token,
    run_cli,
)
from commands.otto.doctor_redaction import (
    classify_gerrit_error_body,
    sanitize_text_snippet,
)
from commands.otto.gcs_probes import is_permission_denied
from commands.otto.roster import GcsConfig
from core.actor_principal import is_role_agent_principal, normalize_principal_name
from core.process import ProcessRunner
from lib.corp_sso_helpers import parse_corp_json_object

ANDROID_BUILD_PROBE_URL = (
    f"{BUILD_API_BASE_URL}/builds?branches=git_emu-main-next"
    "&targets=emulator_linux_x64&buildType=SUBMITTED&pageSize=1"
)


def probe_failure_status(required: bool | None) -> str:
    """Returns `'info'` when a probe is explicitly optional, otherwise `'fail'`."""
    return "info" if required is False else "fail"


def _extract_http_error_detail(body_text: str, reason: str) -> str:
    parsed = parse_corp_json_object(body_text or "")
    if isinstance(parsed, Mapping):
        err_obj = parsed.get("error")
        if isinstance(err_obj, Mapping) and err_obj.get("message"):
            return sanitize_text_snippet(str(err_obj["message"]))
        if parsed.get("message"):
            return sanitize_text_snippet(str(parsed["message"]))
    collapsed = " ".join((body_text or "").split())
    return sanitize_text_snippet(collapsed) or sanitize_text_snippet(reason)


def _normalize_gerrit_review_host(gerrit_host: str) -> str:
    cleaned = gerrit_host.strip().removeprefix("https://").removeprefix("http://").rstrip("/")
    if not cleaned:
        return ""
    if "." in cleaned:
        return cleaned
    if cleaned.endswith("-review"):
        return f"{cleaned}.googlesource.com"
    return f"{cleaned}-review.googlesource.com"


def probe_gerrit(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    *,
    gerrit_host: str,
    required: bool | None,
) -> dict[str, Any]:
    """Probes live Gerrit API auth via `gob-curl /a/accounts/self`."""
    review_host = _normalize_gerrit_review_host(gerrit_host)
    if not review_host:
        return {
            "status": "info",
            "probe_ok": False,
            "required": required,
            "detail": "No gerrit_host configured in roster.",
        }
    url = f"https://{review_host}/a/accounts/self"
    res = run_cli(
        runner, [tools.gob_curl, "-s", url], timeout_sec=SHORT_CLI_TIMEOUT_SEC
    )
    if not res.ok:
        detail = (
            sanitize_text_snippet(res.stderr)
            or sanitize_text_snippet(res.stdout)
            or ("timed out" if res.timed_out else f"exit {res.returncode}")
        )
        return {
            "status": probe_failure_status(required),
            "probe_ok": False,
            "required": required,
            "host": review_host,
            "detail": f"gob-curl to {review_host} failed ({detail})",
        }
    parsed = parse_corp_json_object(res.stdout)
    if isinstance(parsed, Mapping) and parsed.get("_account_id") is not None:
        return {
            "status": "ok",
            "probe_ok": True,
            "required": required,
            "host": review_host,
            "account_id": str(parsed["_account_id"]),
            "email": str(parsed.get("email") or "").strip() or None,
            "detail": f"Authenticated as Gerrit account {parsed['_account_id']}.",
        }
    return {
        "status": probe_failure_status(required),
        "probe_ok": False,
        "required": required,
        "host": review_host,
        "detail": classify_gerrit_error_body(res.stdout, host=review_host),
    }


def probe_android_build(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    *,
    principal: str | None,
    email_domain: str,
    artifact_service: ArtifactService | None,
    http_transport: HttpTransport | None,
    required: bool | None,
) -> dict[str, Any]:
    """Probes live Android Build (`go/ab`) API access."""
    if is_role_agent_principal(principal):
        norm_principal = normalize_principal_name(principal)
        domain = email_domain.strip() or "google.com"
        agent_email = f"{norm_principal}@{domain}"
        token, err = mint_agent_oauth_token(
            runner, tools, agent_email=agent_email, scope=ANDROID_BUILD_SCOPE
        )
        if err or not token:
            return {
                "status": probe_failure_status(required),
                "probe_ok": False,
                "required": required,
                "auth_method": "CORPLOGIN_EXCHANGE",
                "detail": sanitize_text_snippet(err or "OAuth token exchange failed"),
            }
        transport = http_transport or UrllibHttpTransport()
        try:
            resp = transport.get(
                ANDROID_BUILD_PROBE_URL,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/json",
                },
                timeout_sec=15.0,
            )
            payload = resp.json()
            builds = payload.get("builds") if isinstance(payload, Mapping) else None
            first_bid = (
                str(builds[0].get("buildId"))
                if isinstance(builds, list)
                and builds
                and isinstance(builds[0], Mapping)
                and builds[0].get("buildId")
                else None
            )
            return {
                "status": "ok",
                "probe_ok": True,
                "required": required,
                "auth_method": "CORPLOGIN_EXCHANGE",
                "sample_build_id": first_bid,
                "detail": (
                    f"Android Build v4 REST OK (sample build {first_bid})."
                    if first_bid
                    else "Android Build v4 REST OK."
                ),
            }
        except HttpStatusError as exc:
            detail = _extract_http_error_detail(exc.body_text, exc.reason)
            return {
                "status": probe_failure_status(required),
                "probe_ok": False,
                "required": required,
                "auth_method": "CORPLOGIN_EXCHANGE",
                "http_status": exc.status_code,
                "detail": (
                    f"Android Build v4 HTTP {exc.status_code} ({detail}); "
                    "verify build_api access group and LOAS2 credentials."
                ),
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "status": probe_failure_status(required),
                "probe_ok": False,
                "required": required,
                "auth_method": "CORPLOGIN_EXCHANGE",
                "detail": sanitize_text_snippet(str(exc)),
            }

    if artifact_service is None:
        return {
            "status": "info",
            "probe_ok": False,
            "required": required,
            "detail": "ArtifactService unavailable.",
        }
    try:
        auth_info = artifact_service.check_auth()
    except Exception as exc:  # noqa: BLE001
        return {
            "status": probe_failure_status(required),
            "probe_ok": False,
            "required": required,
            "detail": sanitize_text_snippet(str(exc)),
        }
    valid = bool(auth_info.get("valid"))
    return {
        "status": "ok" if valid else probe_failure_status(required),
        "probe_ok": valid,
        "required": required,
        "auth_method": str(auth_info.get("auth_method") or ""),
        "detail": (
            f"Android Build auth valid ({auth_info.get('auth_method')})."
            if valid
            else sanitize_text_snippet(
                str(auth_info.get("error_message") or "auth invalid")
            )
        ),
    }


def _is_empty_gcs_ls(stderr: str, stdout: str) -> bool:
    if is_permission_denied(stderr, stdout):
        return False
    combined = f"{stderr}\n{stdout}".lower()
    return "matched no objects" in combined or "matched no" in combined


def _probe_gcs_ls_prefix(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    uri_glob: str,
    env: Mapping[str, str] | None,
) -> tuple[bool, str]:
    res = run_cli(
        runner,
        [tools.gcloud, "storage", "ls", uri_glob],
        timeout_sec=SHORT_CLI_TIMEOUT_SEC,
        env=env,
    )
    if res.ok:
        count = sum(1 for line in res.stdout.splitlines() if line.strip())
        return True, f"readable ({count} object(s))"
    if _is_empty_gcs_ls(res.stderr, res.stdout):
        return True, "readable (empty)"
    detail = (
        sanitize_text_snippet(res.stderr)
        or sanitize_text_snippet(res.stdout)
        or ("timed out" if res.timed_out else f"exit {res.returncode}")
    )
    return False, detail


def _probe_own_gcs_folder(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    bucket: str,
    own_folder: str,
    env: Mapping[str, str] | None,
) -> tuple[str, bool, str]:
    own_uri = f"gs://{bucket}/{own_folder}"
    desc_res = run_cli(
        runner,
        [
            tools.gcloud,
            "storage",
            "managed-folders",
            "describe",
            own_uri,
            "--format=json",
        ],
        timeout_sec=SHORT_CLI_TIMEOUT_SEC,
        env=env,
    )
    if not desc_res.ok:
        detail = (
            sanitize_text_snippet(desc_res.stderr)
            or sanitize_text_snippet(desc_res.stdout)
            or (
                "managed-folders describe timed out"
                if desc_res.timed_out
                else f"managed-folders describe exited {desc_res.returncode}"
            )
        )
        return own_uri, False, detail
    ls_ok, ls_detail = _probe_gcs_ls_prefix(runner, tools, f"{own_uri}**", env)
    detail = (
        f"managed folder present, {ls_detail}"
        if ls_ok
        else f"managed folder present, list failed: {ls_detail}"
    )
    return own_uri, ls_ok, detail


def probe_gcs(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    *,
    gcs_cfg: GcsConfig | None,
    email_domain: str,
    own_folder: str | None,
    required: bool | None,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Probes GCS `agents/shared/` and own managed folder using agent OAuth2 auth."""
    if gcs_cfg is None:
        return {
            "status": "info",
            "probe_ok": False,
            "required": required,
            "shared_folder_ok": False,
            "own_folder_ok": None,
            "detail": "No fleet.gcs bucket configured in roster.",
        }
    with GcsAuthSession(
        runner,
        tools,
        scope_suffix="devstorage.read_only",
        email_domain=email_domain,
        base_env=base_env,
    ) as auth:
        if not auth.ok:
            return {
                "status": probe_failure_status(required),
                "probe_ok": False,
                "required": required,
                "bucket": gcs_cfg.bucket,
                "shared_folder_ok": False,
                "own_folder_ok": False if own_folder else None,
                "detail": sanitize_text_snippet(auth.error or "GCS auth unavailable"),
            }

        shared_uri = f"gs://{gcs_cfg.bucket}/{gcs_cfg.shared_prefix}"
        shared_ok, shared_detail = _probe_gcs_ls_prefix(
            runner, tools, f"{shared_uri}**", auth.env
        )

        own_ok: bool | None = None
        own_detail: str | None = None
        own_uri: str | None = None
        if own_folder:
            own_uri, own_ok, own_detail = _probe_own_gcs_folder(
                runner, tools, gcs_cfg.bucket, own_folder, auth.env
            )

        all_ok = shared_ok and (own_ok is not False)
        parts = [f"shared: {shared_detail}"]
        if own_detail is not None:
            parts.append(f"own: {own_detail}")
        return {
            "status": "ok" if all_ok else probe_failure_status(required),
            "probe_ok": all_ok,
            "required": required,
            "bucket": gcs_cfg.bucket,
            "account": auth.account,
            "shared_folder_ok": shared_ok,
            "shared_folder": {
                "uri": shared_uri,
                "ok": shared_ok,
                "detail": shared_detail,
            },
            "own_folder_ok": own_ok,
            "own_folder": (
                {"uri": own_uri, "ok": own_ok, "detail": own_detail}
                if own_uri is not None
                else None
            ),
            "detail": "; ".join(parts),
        }


def probe_buganizer(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    *,
    buganizer_service: BuganizerService | None,
    tracker_component_id: int | None,
) -> dict[str, Any]:
    """Probes live Buganizer read access via BuganizerService or `--enable_local_proxy=false`."""
    query = (
        f"componentid:{tracker_component_id}"
        if tracker_component_id is not None
        else "assignee:me"
    )
    if buganizer_service is not None:
        try:
            issues = buganizer_service.search_issues(query, limit=1)
            found = len(issues)
            return {
                "status": "ok" if found > 0 else "warn",
                "probe_ok": found > 0,
                "required": True,
                "query": query,
                "source": "buganizer_service",
                "results_count": found,
                "detail": (
                    f"Buganizer search OK ({found} issue(s))."
                    if found > 0
                    else (
                        f"Buganizer search returned 0 issue(s) for '{query}'; "
                        "component visibility unconfirmed."
                    )
                ),
            }
        except Exception as exc:  # noqa: BLE001
            svc_err = sanitize_text_snippet(str(exc))
    else:
        svc_err = ""

    res = run_cli(
        runner,
        [
            tools.issues,
            "--enable_local_proxy=false",
            "readonly",
            "search",
            query,
            "--limit=1",
        ],
        timeout_sec=SHORT_CLI_TIMEOUT_SEC,
    )
    if res.ok:
        found = len(parse_issues_cli_output(res.stdout, include_defaults=False))
        return {
            "status": "ok" if found > 0 else "warn",
            "probe_ok": found > 0,
            "required": True,
            "query": query,
            "source": "issues_cli_no_proxy",
            "results_count": found,
            "detail": (
                f"Buganizer CLI search (--enable_local_proxy=false) OK ({found} issue(s))."
                if found > 0
                else (
                    "Buganizer CLI search (--enable_local_proxy=false) returned "
                    f"0 issue(s) for '{query}'; component visibility unconfirmed."
                )
            ),
        }
    cli_err = (
        sanitize_text_snippet(res.stderr)
        or sanitize_text_snippet(res.stdout)
        or ("timed out" if res.timed_out else f"exit {res.returncode}")
    )
    detail = f"{cli_err} (service: {svc_err})" if svc_err else cli_err
    return {
        "status": "fail",
        "probe_ok": False,
        "required": True,
        "query": query,
        "source": "issues_cli_no_proxy",
        "detail": detail,
    }
