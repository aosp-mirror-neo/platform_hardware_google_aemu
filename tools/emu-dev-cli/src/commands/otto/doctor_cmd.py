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

"""`emu-dev-cli otto doctor` subcommand implementation."""

from __future__ import annotations

import argparse
from collections.abc import Mapping
from datetime import datetime, timezone
import os
from pathlib import Path
from typing import Any

from clients.artifact_service import HttpTransport
from commands.otto.cli_tools import OttoToolPaths, detect_loas_principal
from commands.otto.doctor_crash_and_tooling import (
    probe_crash_f1,
    probe_crash_query_api,
    probe_local_tooling,
)
from commands.otto.doctor_marina import probe_marina_config
from commands.otto.doctor_probes import (
    probe_android_build,
    probe_buganizer,
    probe_gcs,
    probe_gerrit,
)
from commands.otto.doctor_redaction import redact_marina_payload
from commands.otto.doctor_render import (
    doctor_report_uri,
    publish_doctor_report,
    render_doctor_markdown,
)
from commands.otto.doctor_ugim import LoasCertInfo, evaluate_ugim_v2, inspect_loas2_cert
from commands.otto.roster import (
    AgentEntry,
    ENV_OTTO_ROSTER,
    FleetConfig,
    OttoRoster,
    load_roster,
    resolve_roster_path,
)
from core.command import Command, CommandResult
from core.context import (
    ExecutionContext,
    SERVICE_ARTIFACT,
    SERVICE_BUGANIZER,
    SERVICE_F1_SQL,
    SERVICE_PROCESS_RUNNER,
)
from core.errors import EmuCliError


def _required_flag(
    agent: AgentEntry | None, fleet: FleetConfig, access_id: str
) -> tuple[bool | None, str | None]:
    """Returns `(required, missing_access_id)`.

    If `access_id` is absent from `fleet.access`, returns `(None, access_id)` so
    probe failures count as required instead of silently degrading to `info`.
    """
    if access_id not in fleet.access_by_id():
        return None, access_id
    if agent is None:
        return None, None
    return (access_id in agent.required_access), None


def _annotate_missing_access_id(
    probe: dict[str, Any], missing_id: str | None
) -> dict[str, Any]:
    if not missing_id or probe.get("status") == "ok":
        return probe
    updated = dict(probe)
    detail = str(updated.get("detail") or "").strip()
    note = f"(roster fleet.access has no '{missing_id}' entry; treating as required)"
    updated["detail"] = f"{detail} {note}".strip()
    return updated


def _overall_health(statuses: list[str]) -> str:
    if any(s == "fail" for s in statuses):
        return "unhealthy"
    if any(s == "warn" for s in statuses):
        return "degraded"
    return "healthy"


def _resolve_optional_service(ctx: ExecutionContext, service_key: str) -> Any:
    return ctx.services.resolve(service_key) if ctx.services.has(service_key) else None


def _run_all_probes(
    ctx: ExecutionContext,
    tools: OttoToolPaths,
    *,
    roster: OttoRoster,
    roster_agent: AgentEntry | None,
    principal: str | None,
    cert_info: LoasCertInfo | None,
    cert_error: str | None,
    env: Mapping[str, str],
    http_transport: HttpTransport | None,
) -> dict[str, dict[str, Any]]:
    runner = ctx.services.resolve(SERVICE_PROCESS_RUNNER)
    artifact_service = _resolve_optional_service(ctx, SERVICE_ARTIFACT)
    f1_client = _resolve_optional_service(ctx, SERVICE_F1_SQL)
    buganizer_service = _resolve_optional_service(ctx, SERVICE_BUGANIZER)

    fleet = roster.fleet
    src_cfg = fleet.source_access
    src_req, src_missing = _required_flag(roster_agent, fleet, src_cfg.access_id)
    ab_req, ab_missing = _required_flag(roster_agent, fleet, "build_api")
    gcs_req, gcs_missing = _required_flag(roster_agent, fleet, "cloud_access")
    capi_req, capi_missing = _required_flag(roster_agent, fleet, "crash_api")
    cf1_req, cf1_missing = _required_flag(roster_agent, fleet, "crash_dremel")

    gerrit_res = _annotate_missing_access_id(
        probe_gerrit(
            runner, tools, gerrit_host=src_cfg.gerrit_host, required=src_req
        ),
        src_missing,
    )
    ab_res = _annotate_missing_access_id(
        probe_android_build(
            runner,
            tools,
            principal=principal,
            email_domain=fleet.email_domain,
            artifact_service=artifact_service,
            http_transport=http_transport,
            required=ab_req,
        ),
        ab_missing,
    )
    gcs_res = _annotate_missing_access_id(
        probe_gcs(
            runner,
            tools,
            gcs_cfg=fleet.gcs,
            email_domain=fleet.email_domain,
            own_folder=roster_agent.gcs_folder if roster_agent else None,
            required=gcs_req,
            base_env=env,
        ),
        gcs_missing,
    )
    crash_api_res = _annotate_missing_access_id(
        probe_crash_query_api(runner, tools, required=capi_req), capi_missing
    )
    crash_f1_res = _annotate_missing_access_id(
        probe_crash_f1(f1_client, required=cf1_req), cf1_missing
    )
    buganizer_res = probe_buganizer(
        runner,
        tools,
        buganizer_service=buganizer_service,
        tracker_component_id=src_cfg.tracker_component_id,
    )
    ugim_res = evaluate_ugim_v2(
        runner,
        tools,
        cert_info=cert_info,
        cert_error=cert_error,
        principal=principal,
        roster_agent=roster_agent,
        fleet=fleet,
        f1_probe=crash_f1_res,
    )
    l2_state = (ugim_res.get("layer2_cloud_iam_zanpati") or {}).get("state")
    if l2_state == "propagating" and crash_f1_res.get("status") == "fail":
        crash_f1_res = dict(crash_f1_res)
        crash_f1_res["status"] = "warn"
        crash_f1_res["detail"] = (
            f"{crash_f1_res.get('detail')} "
            "(aclcheck OK & gaia_id != 0; waiting on weekly cloud-iam-zanpati push)"
        )
    return {
        "gerrit": gerrit_res,
        "android_build": ab_res,
        "gcs": gcs_res,
        "crash_query_api": crash_api_res,
        "crash_f1": crash_f1_res,
        "buganizer": buganizer_res,
        "ugim_v2": ugim_res,
    }


def _publish_preserving_report(
    runner: Any,
    tools: OttoToolPaths,
    *,
    payload: Mapping[str, Any],
    roster: OttoRoster,
    agent_slug: str,
    env: Mapping[str, str],
) -> tuple[dict[str, Any], EmuCliError | None]:
    """Publishes the report, catching non-leak `EmuCliError` so probe output is preserved."""
    try:
        published = publish_doctor_report(
            runner,
            tools,
            payload=payload,
            roster=roster,
            agent_slug=agent_slug,
            base_env=env,
        )
        return published, None
    except EmuCliError as exc:
        if exc.error_code == "SECRET_LEAK_BLOCKED":
            raise
        return (
            {
                "ok": False,
                "uri": doctor_report_uri(roster, agent_slug),
                "error": exc.message,
                "error_code": exc.error_code,
            },
            exc,
        )


class OttoDoctorCommand(Command[argparse.Namespace, dict[str, Any]]):
    """Live in-capsule self-check and optional GCS doctor report publisher.

    When `--publish` fails with a non-leak `EmuCliError` (such as GCS 403 or
    missing `fleet.gcs`), returns the complete doctor report through
    `CommandResult.failure(...)` with `published.ok == False` so callers retain
    all probe diagnostics while automation still observes a non-zero exit code.
    `SECRET_LEAK_BLOCKED` is always re-raised without emitting output.
    """

    name = "doctor"
    help_text = "Run live in-capsule Otto self-checks and optionally publish to GCS"
    description = (
        "Runs live in-capsule probes (Gerrit, go/ab, GCS shared+own folders, "
        "Crash Query API, Crash F1, Buganizer, two-layer UGIM-v2 check), "
        "inspects own Marina Otto config and running sidecars (with strict "
        "secret redaction), reports emu-dev-cli version and aemu-harness "
        "status, and optionally publishes sanitized JSON with --publish."
    )

    def __init__(
        self,
        *,
        tool_paths: OttoToolPaths | None = None,
        environ: Mapping[str, str] | None = None,
        default_snapshot: str | None = None,
        http_transport: HttpTransport | None = None,
        local_hostname: str | None = None,
    ) -> None:
        self._tool_paths = tool_paths
        self._environ = environ
        self._default_snapshot = default_snapshot
        self._http_transport = http_transport
        self._local_hostname = local_hostname

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.description = self.description
        parser.add_argument(
            "--roster",
            default=None,
            help=(
                "Path to agent_roster.json (overrides "
                f"{ENV_OTTO_ROSTER} and the default head snapshot)."
            ),
        )
        parser.add_argument(
            "--publish",
            action="store_true",
            default=False,
            help=(
                "Upload sanitized JSON report to "
                "gs://<bucket>/<doctor_prefix><agent>.json."
            ),
        )
        parser.add_argument(
            "--json",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Emit machine-readable JSON output.",
        )

    def validate(
        self, args: argparse.Namespace, ctx: ExecutionContext
    ) -> argparse.Namespace:
        del ctx
        return args

    def execute(
        self, args: argparse.Namespace, ctx: ExecutionContext
    ) -> CommandResult[dict[str, Any]]:
        env = os.environ if self._environ is None else self._environ
        resolve_kwargs: dict[str, Any] = {"environ": env}
        if self._default_snapshot is not None:
            resolve_kwargs["default_snapshot"] = self._default_snapshot
        roster = load_roster(
            resolve_roster_path(getattr(args, "roster", None), **resolve_kwargs)
        )
        tools = self._tool_paths or OttoToolPaths.discover(env)
        runner = ctx.services.resolve(SERVICE_PROCESS_RUNNER)

        cert_info, cert_error = inspect_loas2_cert(runner, tools)
        principal = (
            detect_loas_principal(runner, tools)
            or (cert_info.user_name if cert_info else None)
            or str(env.get("USER") or "").strip()
            or None
        )
        roster_agent = roster.find_agent_by_ldap(principal) if principal else None
        agent_slug = (
            roster_agent.id if roster_agent is not None else (principal or "unknown")
        )

        probes = _run_all_probes(
            ctx,
            tools,
            roster=roster,
            roster_agent=roster_agent,
            principal=principal,
            cert_info=cert_info,
            cert_error=cert_error,
            env=env,
            http_transport=self._http_transport,
        )
        marina_res = probe_marina_config(
            runner,
            tools,
            principal=principal,
            deployment_id_hint=cert_info.deployment_id_hint if cert_info else None,
            roster_agent=roster_agent,
            fleet=roster.fleet,
            local_hostname=self._local_hostname,
        )
        home_dir = Path(str(env.get("HOME") or Path.home()))
        tooling_res = probe_local_tooling(
            release_dir=ctx.config.release_dir, home_dir=home_dir
        )

        scored_statuses = [str(probes[k]["status"]) for k in probes] + [
            str(marina_res["status"])
        ]
        health = _overall_health(scored_statuses)
        payload: dict[str, Any] = {
            "status": "success",
            "action": "otto doctor",
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "health": health,
            "fleet": roster.fleet.name,
            "identity": {
                "principal": principal,
                "agent_id": roster_agent.id if roster_agent else None,
                "name": roster_agent.name if roster_agent else None,
                "hub": roster_agent.hub if roster_agent else None,
                "role": roster_agent.role if roster_agent else None,
                "in_roster": roster_agent is not None,
            },
            "probes": probes,
            "marina": marina_res,
            "tooling": tooling_res,
        }

        publish_err: EmuCliError | None = None
        if bool(getattr(args, "publish", False)):
            published, publish_err = _publish_preserving_report(
                runner,
                tools,
                payload=payload,
                roster=roster,
                agent_slug=agent_slug,
                env=env,
            )
            payload["published"] = published

        payload = redact_marina_payload(payload)
        markdown_table = render_doctor_markdown(payload)
        payload["markdown_table"] = markdown_table
        summary = (
            f"Otto doctor ({agent_slug}): {health} "
            f"(fail={scored_statuses.count('fail')}, "
            f"warn={scored_statuses.count('warn')}, "
            f"ok={scored_statuses.count('ok')}, "
            f"info={scored_statuses.count('info')})"
        )
        if publish_err is not None:
            payload["status"] = "error"
            return CommandResult.failure(
                f"{summary}; publish failed: {publish_err.message}",
                exit_code=publish_err.exit_code,
                data=payload,
                action="otto doctor",
                markdown_table=markdown_table,
            )
        return CommandResult.success(
            payload,
            action="otto doctor",
            summary=summary,
            markdown_table=markdown_table,
        )
