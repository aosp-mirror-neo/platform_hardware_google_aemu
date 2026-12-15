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

"""Per-agent GCS managed-folder checks with spoke doctor-report fallback."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
import re
from typing import Any

from commands.otto.cli_tools import (
    GcsAuthContext,
    GcsAuthSession,
    OttoToolPaths,
    SHORT_CLI_TIMEOUT_SEC,
    first_non_empty_line,
    run_cli,
)
from commands.otto.roster import AgentEntry, GcsConfig, OttoRoster, normalize_gcs_prefix
from core.process import COMMAND_NOT_FOUND_EXIT_CODE, ProcessRunner


@dataclass(frozen=True)
class GcsFolderStatus:
    """Per-agent GCS managed folder visibility and status."""

    folder: str | None
    status: str  # "present" | "missing" | "unknown" | "error" | "unconfigured"
    source: str
    detail: str | None = None
    doctor_timestamp: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serializes this GCS folder status for JSON output."""
        out: dict[str, Any] = {
            "folder": self.folder,
            "status": self.status,
            "source": self.source,
        }
        if self.detail:
            out["detail"] = self.detail
        if self.doctor_timestamp:
            out["doctor_timestamp"] = self.doctor_timestamp
        return out


def _extract_folder_names(raw_json: str, bucket: str) -> set[str]:
    payload = json.loads(raw_json)
    if not isinstance(payload, list):
        raise ValueError(f"expected JSON list, got {type(payload).__name__}")
    prefix = f"gs://{bucket}/"
    folders: set[str] = set()
    for item in payload:
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("name") or "").strip()
        storage_url = str(item.get("storage_url") or "").strip()
        if not name and storage_url.startswith(prefix):
            name = storage_url[len(prefix) :]
        if "/managedFolders/" in name:
            name = name.split("/managedFolders/", 1)[1]
        norm = normalize_gcs_prefix(name)
        if norm:
            folders.add(norm)
    return folders


_HTTP_403_RE = re.compile(r"\b403\b")
_HTTP_404_RE = re.compile(r"\b404\b")


def is_permission_denied(stderr: str, stdout: str) -> bool:
    """Returns True when `gcloud storage` output reports an HTTP 403/permission denial."""
    combined = f"{stderr}\n{stdout}".lower()
    if "permission denied executing" in combined:
        return False
    if _HTTP_403_RE.search(combined):
        return True
    return any(
        needle in combined
        for needle in (
            "permission denied",
            "permission_denied",
            "does not have storage.",
            "access denied",
        )
    )


_is_permission_denied = is_permission_denied


def is_not_found(stderr: str, stdout: str) -> bool:
    """Returns True when `gcloud storage` output reports an HTTP 404/not-found error."""
    if is_permission_denied(stderr, stdout):
        return False
    combined = f"{stderr}\n{stdout}".lower()
    if "executable not found" in combined:
        return False
    if _HTTP_404_RE.search(combined):
        return True
    return any(
        needle in combined
        for needle in ("not found", "does not exist", "matched no")
    )


_is_not_found = is_not_found


def _read_single_doctor_verdict(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    auth: GcsAuthContext,
    agent: AgentEntry,
    uri: str,
) -> GcsFolderStatus:
    cat_res = run_cli(
        runner,
        [tools.gcloud, "storage", "cat", uri],
        timeout_sec=SHORT_CLI_TIMEOUT_SEC,
        env=auth.env,
    )
    if not cat_res.ok:
        detail = (
            first_non_empty_line(cat_res.stderr)
            or first_non_empty_line(cat_res.stdout)
            or f"gcloud storage cat exited {cat_res.returncode}"
        )
        return GcsFolderStatus(
            folder=agent.gcs_folder,
            status="error",
            source="doctor_report",
            detail=f"failed to read doctor report {uri}: {detail}",
        )
    try:
        doc = json.loads(cat_res.stdout)
    except ValueError as exc:
        return GcsFolderStatus(
            folder=agent.gcs_folder,
            status="error",
            source="doctor_report",
            detail=f"invalid JSON in doctor report {uri}: {exc}",
        )
    if not isinstance(doc, Mapping):
        return GcsFolderStatus(
            folder=agent.gcs_folder,
            status="error",
            source="doctor_report",
            detail=(
                f"unexpected JSON type in doctor report {uri}: "
                f"expected object, got {type(doc).__name__}"
            ),
        )
    ts = str(doc.get("timestamp") or doc.get("generated_at") or "").strip() or None
    probes = doc.get("probes") if isinstance(doc.get("probes"), Mapping) else {}
    gcs_probe = probes.get("gcs") if isinstance(probes.get("gcs"), Mapping) else {}
    own_ok = gcs_probe.get("own_folder_ok")
    if own_ok is None and isinstance(gcs_probe.get("own_folder"), Mapping):
        own_ok = gcs_probe["own_folder"].get("ok")
    if own_ok is True:
        return GcsFolderStatus(
            folder=agent.gcs_folder,
            status="present",
            source="doctor_report",
            doctor_timestamp=ts,
        )
    if own_ok is False:
        return GcsFolderStatus(
            folder=agent.gcs_folder,
            status="missing",
            source="doctor_report",
            detail="doctor report own_folder probe failed",
            doctor_timestamp=ts,
        )
    return GcsFolderStatus(
        folder=agent.gcs_folder,
        status="error",
        source="doctor_report",
        detail=f"doctor report {uri} missing probes.gcs.own_folder_ok verdict",
        doctor_timestamp=ts,
    )


def _read_doctor_folder_verdicts(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    auth: GcsAuthContext,
    bucket: str,
    doctor_prefix: str,
    agents: Sequence[AgentEntry],
) -> tuple[dict[str, GcsFolderStatus], str | None]:
    ls_url = f"gs://{bucket}/{doctor_prefix}**"
    ls_res = run_cli(
        runner,
        [tools.gcloud, "storage", "ls", ls_url],
        timeout_sec=SHORT_CLI_TIMEOUT_SEC,
        env=auth.env,
    )
    if not ls_res.ok:
        if (
            not ls_res.timed_out
            and ls_res.returncode != COMMAND_NOT_FOUND_EXIT_CODE
            and _is_not_found(ls_res.stderr, ls_res.stdout)
        ):
            return {}, None
        detail = (
            first_non_empty_line(ls_res.stderr)
            or first_non_empty_line(ls_res.stdout)
            or f"gcloud storage ls exited {ls_res.returncode}"
        )
        return {}, f"failed to list doctor reports at {ls_url}: {detail}"

    uris = {
        line.strip()
        for line in ls_res.stdout.splitlines()
        if line.strip().endswith(".json")
    }
    if not uris:
        return {}, None

    found: dict[str, GcsFolderStatus] = {}
    for agent in agents:
        candidates = (
            f"gs://{bucket}/{doctor_prefix}{agent.id}.json",
            f"gs://{bucket}/{doctor_prefix}{agent.ldap}.json",
        )
        uri = next((c for c in candidates if c in uris), None)
        if uri:
            found[agent.id] = _read_single_doctor_verdict(
                runner, tools, auth, agent, uri
            )
    return found, None


def _describe_self_folder(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    auth: GcsAuthContext,
    bucket: str,
    agent: AgentEntry,
) -> GcsFolderStatus:
    desc_url = f"gs://{bucket}/{agent.gcs_folder}"
    desc_res = run_cli(
        runner,
        [
            tools.gcloud,
            "storage",
            "managed-folders",
            "describe",
            desc_url,
            "--format=json",
        ],
        timeout_sec=SHORT_CLI_TIMEOUT_SEC,
        env=auth.env,
    )
    if desc_res.ok:
        return GcsFolderStatus(
            folder=agent.gcs_folder,
            status="present",
            source="managed_folder_describe",
        )
    detail = (
        first_non_empty_line(desc_res.stderr)
        or first_non_empty_line(desc_res.stdout)
        or f"managed-folders describe exited {desc_res.returncode}"
    )
    is_missing = (
        not desc_res.timed_out
        and desc_res.returncode != COMMAND_NOT_FOUND_EXIT_CODE
        and _is_not_found(desc_res.stderr, desc_res.stdout)
    )
    status = "missing" if is_missing else "error"
    return GcsFolderStatus(
        folder=agent.gcs_folder,
        status=status,
        source="managed_folder_describe",
        detail=f"{desc_url}: {detail}",
    )


def _evaluate_root_folders(
    agents: Sequence[AgentEntry], existing: set[str]
) -> dict[str, GcsFolderStatus]:
    results: dict[str, GcsFolderStatus] = {}
    for agent in agents:
        if not agent.gcs_folder:
            results[agent.id] = GcsFolderStatus(
                folder=None, status="unconfigured", source="managed_folders_list"
            )
            continue
        status = "present" if agent.gcs_folder in existing else "missing"
        results[agent.id] = GcsFolderStatus(
            folder=agent.gcs_folder, status=status, source="managed_folders_list"
        )
    return results


def _evaluate_doctor_fallback(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    auth: GcsAuthContext,
    gcs_cfg: GcsConfig,
    agents: Sequence[AgentEntry],
) -> tuple[dict[str, GcsFolderStatus], str, str | None]:
    doctor_map, doctor_err = _read_doctor_folder_verdicts(
        runner, tools, auth, gcs_cfg.bucket, gcs_cfg.doctor_prefix, agents
    )
    results: dict[str, GcsFolderStatus] = {}
    for agent in agents:
        if not agent.gcs_folder:
            results[agent.id] = GcsFolderStatus(
                folder=None, status="unconfigured", source="doctor_fallback"
            )
            continue
        if auth.principal and agent.ldap.lower() == auth.principal.lower():
            results[agent.id] = _describe_self_folder(
                runner, tools, auth, gcs_cfg.bucket, agent
            )
            continue
        if agent.id in doctor_map:
            results[agent.id] = doctor_map[agent.id]
            continue
        if doctor_err:
            results[agent.id] = GcsFolderStatus(
                folder=agent.gcs_folder,
                status="error",
                source="doctor_fallback",
                detail=doctor_err,
            )
            continue
        results[agent.id] = GcsFolderStatus(
            folder=agent.gcs_folder,
            status="unknown",
            source="doctor_fallback",
            detail=(
                "caller lacks bucket-root managed-folders list access "
                "and no doctor report is published"
            ),
        )
    return results, "doctor_fallback", doctor_err


def _error_for_all(
    agents: Sequence[AgentEntry], source: str, detail: str
) -> dict[str, GcsFolderStatus]:
    return {
        agent.id: GcsFolderStatus(
            folder=agent.gcs_folder, status="error", source=source, detail=detail
        )
        for agent in agents
    }


def _probe_folders_with_auth(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    auth: GcsAuthContext,
    gcs_cfg: GcsConfig,
    agents: Sequence[AgentEntry],
) -> tuple[dict[str, GcsFolderStatus], str, str | None]:
    if not auth.ok:
        err = auth.error or "GCS authentication unavailable"
        return _error_for_all(agents, "gcs_auth", err), "unavailable", err

    list_url = f"gs://{gcs_cfg.bucket}/{gcs_cfg.agents_prefix}"
    list_res = run_cli(
        runner,
        [
            tools.gcloud,
            "storage",
            "managed-folders",
            "list",
            list_url,
            "--format=json",
        ],
        timeout_sec=SHORT_CLI_TIMEOUT_SEC,
        env=auth.env,
    )
    if list_res.ok:
        try:
            existing = _extract_folder_names(list_res.stdout, gcs_cfg.bucket)
        except ValueError as exc:
            err = f"Invalid JSON from managed-folders list ({list_url}): {exc}"
            return (
                _error_for_all(agents, "managed_folders_list", err),
                "unavailable",
                err,
            )
        return _evaluate_root_folders(agents, existing), "root", None

    if _is_permission_denied(list_res.stderr, list_res.stdout):
        return _evaluate_doctor_fallback(runner, tools, auth, gcs_cfg, agents)

    err = (
        first_non_empty_line(list_res.stderr)
        or first_non_empty_line(list_res.stdout)
        or f"gcloud managed-folders list failed for {list_url} (exit {list_res.returncode})"
    )
    return _error_for_all(agents, "managed_folders_list", err), "unavailable", err


def probe_gcs_folders(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    roster: OttoRoster,
    agents: Sequence[AgentEntry],
    *,
    base_env: Mapping[str, str] | None = None,
) -> tuple[dict[str, GcsFolderStatus], str, str | None]:
    """Checks per-agent GCS managed folders with doctor-report fallback on 403."""
    gcs_cfg = roster.fleet.gcs
    if gcs_cfg is None:
        return (
            {
                agent.id: GcsFolderStatus(
                    folder=agent.gcs_folder,
                    status="unconfigured",
                    source="unconfigured",
                )
                for agent in agents
            },
            "unconfigured",
            None,
        )

    with GcsAuthSession(
        runner,
        tools,
        scope_suffix="devstorage.read_only",
        email_domain=roster.fleet.email_domain,
        base_env=base_env,
    ) as auth:
        return _probe_folders_with_auth(runner, tools, auth, gcs_cfg, agents)
