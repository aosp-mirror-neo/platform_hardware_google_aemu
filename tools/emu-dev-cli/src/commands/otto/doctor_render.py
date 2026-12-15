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

"""Markdown rendering and sanitized GCS publishing for `otto doctor`."""

from __future__ import annotations

from collections.abc import Mapping
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any

from commands.otto.cli_tools import (
    GcsAuthSession,
    OttoToolPaths,
    SHORT_CLI_TIMEOUT_SEC,
    run_cli,
)
from commands.otto.doctor_redaction import (
    find_secret_leaks,
    redact_marina_payload,
    sanitize_text_snippet,
)
from commands.otto.roster import OttoRoster
from core.errors import ExecutionError, UsageError
from core.process import ProcessRunner

_SAFE_AGENT_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def render_doctor_markdown(payload: Mapping[str, Any]) -> str:
    """Formats a concise Markdown report for `emu-dev-cli otto doctor`."""
    identity = payload.get("identity") or {}
    probes = payload.get("probes") or {}
    marina = payload.get("marina") or {}
    tooling = payload.get("tooling") or {}

    rows: list[tuple[str, str, str]] = []
    for key, label in (
        ("gerrit", "Gerrit"),
        ("android_build", "go/ab (Android Build)"),
        ("gcs", "GCS (shared + own)"),
        ("crash_query_api", "Crash Query API"),
        ("crash_f1", "Crash F1"),
        ("buganizer", "Buganizer"),
        ("ugim_v2", "UGIM-v2 (LOAS2 + zanpati)"),
    ):
        entry = probes.get(key) or {}
        rows.append((
            label,
            str(entry.get("status") or "unknown"),
            str(entry.get("detail") or ""),
        ))

    rows.append((
        "Marina Otto config",
        str(marina.get("status") or "unknown"),
        str(marina.get("detail") or ""),
    ))
    gerrit_watcher = marina.get("gerrit_watcher") or {}
    if gerrit_watcher:
        rows.append((
            "Gerrit watcher sidecar",
            str(gerrit_watcher.get("status") or "info"),
            str(gerrit_watcher.get("detail") or ""),
        ))

    cli_info = tooling.get("emu_dev_cli") or {}
    rows.append((
        "emu-dev-cli version",
        str(cli_info.get("status") or "info"),
        str(cli_info.get("label") or "unknown"),
    ))
    harness_info = tooling.get("aemu_harness") or {}
    rows.append((
        "aemu-harness plugin",
        str(harness_info.get("status") or "info"),
        str(harness_info.get("detail") or ""),
    ))

    subject = identity.get("agent_id") or identity.get("principal") or "unknown"
    lines = [
        f"Otto doctor for {subject} ({payload.get('health', 'unknown')}):",
        "",
        "| Check | Status | Detail |",
        "| :--- | :--- | :--- |",
    ]
    for check_name, status, detail in rows:
        safe_detail = detail.replace("|", "\\|")
        lines.append(f"| {check_name} | {status} | {safe_detail} |")

    user_cfg = marina.get("user_config") or {}
    if user_cfg:
        lines.append("")
        lines.append(
            "Otto config: "
            f"team_agents_group_ok={user_cfg.get('includes_team_agents_group')}, "
            f"onlyReplyWhenMentioned={user_cfg.get('only_reply_when_mentioned')}, "
            "filterByGchatNotificationSettings="
            f"{user_cfg.get('filter_by_gchat_notification_settings')}"
        )
    arms = marina.get("experiment_arms") or []
    if arms:
        lines.append(f"OTTO_EXPERIMENT_ARMS: {', '.join(arms)}")
    sidecars = marina.get("sidecars") or {}
    running = sidecars.get("running") or []
    stopped = sidecars.get("stopped") or []
    if running or stopped:
        lines.append(
            f"Sidecars ({sidecars.get('matched_instance_id') or 'instance'}): "
            f"running={len(running)} [{', '.join(running)}], "
            f"stopped={len(stopped)} [{', '.join(stopped)}]"
        )
    published = payload.get("published")
    if isinstance(published, Mapping) and (published.get("uri") or published.get("error")):
        err_suffix = (
            f" ({published['error']})" if published.get("error") else ""
        )
        lines.append(
            f"Published report: {published.get('uri') or '<unconfigured>'} "
            f"(ok={published.get('ok')}){err_suffix}"
        )
    return "\n".join(lines)


def doctor_report_uri(roster: OttoRoster, agent_slug: str) -> str | None:
    """Returns the target GCS doctor JSON URI when `fleet.gcs` is configured."""
    gcs_cfg = roster.fleet.gcs
    if gcs_cfg is None or not _SAFE_AGENT_SLUG_RE.fullmatch(agent_slug) or agent_slug in (".", ".."):
        return None
    return f"gs://{gcs_cfg.bucket}/{gcs_cfg.doctor_prefix}{agent_slug}.json"


def _upload_json_to_gcs(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    *,
    serialized: str,
    agent_slug: str,
    dest_uri: str,
    env: Mapping[str, str] | None,
) -> tuple[bool, str]:
    with tempfile.TemporaryDirectory(prefix="otto_doctor_pub_") as tmp_dir:
        tmp_path = Path(tmp_dir) / f"{agent_slug}.json"
        tmp_path.write_text(serialized, encoding="utf-8", newline="\n")
        if os.name != "nt":
            os.chmod(tmp_path, 0o600)
        cp_res = run_cli(
            runner,
            [
                tools.gcloud,
                "storage",
                "cp",
                "--content-type=application/json",
                str(tmp_path),
                dest_uri,
            ],
            timeout_sec=SHORT_CLI_TIMEOUT_SEC,
            env=env,
        )
    if cp_res.ok:
        return True, ""
    detail = (
        sanitize_text_snippet(cp_res.stderr)
        or sanitize_text_snippet(cp_res.stdout)
        or ("timed out" if cp_res.timed_out else f"exit {cp_res.returncode}")
    )
    return False, detail


def publish_doctor_report(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    *,
    payload: Mapping[str, Any],
    roster: OttoRoster,
    agent_slug: str,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Sanitizes and uploads doctor JSON to `gs://<bucket>/<doctor_prefix><agent>.json`.

    Raises:
        UsageError: If `fleet.gcs` is unconfigured or `agent_slug` is unsafe.
        ExecutionError: With `error_code='SECRET_LEAK_BLOCKED'` if residual secrets
            trigger leak detectors, or when GCS auth or `gcloud storage cp` fails.
    """
    gcs_cfg = roster.fleet.gcs
    if gcs_cfg is None:
        raise UsageError(
            "Cannot --publish doctor report because fleet.gcs is not configured in roster.",
            remediation="Add a fleet.gcs.bucket section to agent_roster.json.",
        )
    if not _SAFE_AGENT_SLUG_RE.fullmatch(agent_slug) or agent_slug in (".", ".."):
        raise UsageError(
            f"Refusing to publish doctor report for unsafe agent slug {agent_slug!r}.",
            remediation="Ensure the resolved agent id/principal matches ^[A-Za-z0-9._-]+$.",
        )
    sanitized = redact_marina_payload(payload)
    serialized = json.dumps(sanitized, indent=2, sort_keys=True) + "\n"
    leaks = find_secret_leaks(serialized)
    if leaks:
        raise ExecutionError(
            "Refusing to publish doctor report; secret detector triggered: "
            f"{', '.join(leaks)}.",
            remediation="Inspect redaction logic before uploading reports to shared GCS.",
            error_code="SECRET_LEAK_BLOCKED",
        )

    dest_uri = f"gs://{gcs_cfg.bucket}/{gcs_cfg.doctor_prefix}{agent_slug}.json"
    with GcsAuthSession(
        runner,
        tools,
        scope_suffix="devstorage.read_write",
        email_domain=roster.fleet.email_domain,
        base_env=base_env,
    ) as auth:
        if not auth.ok:
            raise ExecutionError(
                f"Cannot publish doctor report to {dest_uri}: "
                f"{auth.error or 'GCS authentication unavailable'}",
                remediation=(
                    "Ensure valid LOAS2 agent credentials (for CorpLogin.Exchange) "
                    "or personal gcloud auth; never use a shared capsule SA."
                ),
            )
        uploaded_ok, upload_err = _upload_json_to_gcs(
            runner,
            tools,
            serialized=serialized,
            agent_slug=agent_slug,
            dest_uri=dest_uri,
            env=auth.env,
        )
    if not uploaded_ok:
        raise ExecutionError(
            f"Failed to upload doctor report to {dest_uri}: {upload_err}",
            remediation=(
                "Verify write permissions on the fleet shared doctor GCS prefix "
                "and retry `emu-dev-cli otto doctor --publish`."
            ),
        )
    return {
        "ok": True,
        "uri": dest_uri,
        "bytes": len(serialized.encode("utf-8")),
    }
