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

"""Two-layer UGIM-v2 and LOAS2 certificate inspection for `otto doctor`."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
import re
from typing import Any

from commands.otto.access_parsers import parse_aclcheck_output
from commands.otto.cli_tools import (
    OttoToolPaths,
    SHORT_CLI_TIMEOUT_SEC,
    run_cli,
)
from commands.otto.doctor_redaction import sanitize_text_snippet
from commands.otto.roster import AccessCheckSpec, AgentEntry, FleetConfig
from core.process import ProcessRunner

_ROLE_CERT_MARKER = "RoleCertificate"
_MDB_USER_NAME_RE = re.compile(r'user_name\s*:\s*"([^"]+)"')
_GAIA_ID_RE = re.compile(r"\bgaia_id\s*:\s*(\d+)")
_NOT_BEFORE_RE = re.compile(r"\bnot_before\s*:\s*(\d+)")
_NOT_AFTER_RE = re.compile(r"\bnot_after\s*:\s*(\d+)")
_USER_TYPE_RE = re.compile(r"\buser_type\s*:\s*([A-Z0-9_]+)")
_AGENT_TYPE_RE = re.compile(r"\bagent_type\s*:\s*([A-Z0-9_]+)")
_MARINA_CTX_RE = re.compile(r'context_url\s*:\s*"AGENT-MARINA:([^"]+)"')


@dataclass(frozen=True)
class LoasCertInfo:
    """Non-secret metadata extracted from `gcertstatus -format=loas2`."""

    user_name: str | None
    gaia_id_present: bool
    gaia_id_zero: bool
    not_before_utc: str | None
    not_after_utc: str | None
    user_type: str | None
    agent_type: str | None
    deployment_id_hint: str | None
    has_role_certificate: bool = True


def _epoch_to_utc(raw_int: int) -> str | None:
    if raw_int <= 0:
        return None
    seconds = raw_int / 1000.0 if raw_int > 10**11 else float(raw_int)
    try:
        return datetime.fromtimestamp(seconds, tz=timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
    except (OverflowError, OSError, ValueError):
        return None


def _extract_brace_block(text: str, marker: str) -> str:
    idx = text.find(marker)
    if idx < 0:
        return ""
    open_idx = text.find("{", idx)
    if open_idx < 0:
        return text[idx:]
    depth = 0
    for pos in range(open_idx, len(text)):
        ch = text[pos]
        depth += 1 if ch == "{" else -1 if ch == "}" else 0
        if depth == 0:
            return text[open_idx : pos + 1]
    return text[open_idx:]


def parse_gcertstatus_loas2(raw_output: str) -> LoasCertInfo:
    """Parses non-secret LOAS2 certificate fields without retaining key bytes."""
    role_block = _extract_brace_block(raw_output, _ROLE_CERT_MARKER)
    has_role_cert = bool(role_block)
    primary_block = (
        _extract_brace_block(role_block, "primary") if role_block else ""
    )
    mdb_block = (
        _extract_brace_block(primary_block, "mdb_user")
        if primary_block
        else _extract_brace_block(role_block, "mdb_user")
    )
    scope_text = mdb_block or primary_block or role_block

    user_m = _MDB_USER_NAME_RE.search(scope_text)
    gaia_m = _GAIA_ID_RE.search(scope_text)
    gaia_val = int(gaia_m.group(1)) if gaia_m else 0

    nb_m = _NOT_BEFORE_RE.search(raw_output)
    na_m = _NOT_AFTER_RE.search(raw_output)
    ut_m = _USER_TYPE_RE.search(role_block or raw_output)
    at_m = _AGENT_TYPE_RE.search(role_block or raw_output)
    marina_m = _MARINA_CTX_RE.search(raw_output)

    return LoasCertInfo(
        user_name=user_m.group(1).strip() if user_m else None,
        gaia_id_present=has_role_cert and gaia_val > 0,
        gaia_id_zero=has_role_cert and gaia_val <= 0,
        not_before_utc=_epoch_to_utc(int(nb_m.group(1))) if nb_m else None,
        not_after_utc=_epoch_to_utc(int(na_m.group(1))) if na_m else None,
        user_type=ut_m.group(1) if ut_m else None,
        agent_type=at_m.group(1) if at_m else None,
        deployment_id_hint=marina_m.group(1).strip() if marina_m else None,
        has_role_certificate=has_role_cert,
    )


def inspect_loas2_cert(
    runner: ProcessRunner, tools: OttoToolPaths
) -> tuple[LoasCertInfo | None, str | None]:
    """Runs `gcertstatus -format=loas2 --check_ssh=false` and parses metadata."""
    res = run_cli(
        runner,
        [tools.gcertstatus, "-format=loas2", "--check_ssh=false"],
        timeout_sec=SHORT_CLI_TIMEOUT_SEC,
    )
    if not res.ok:
        detail = sanitize_text_snippet(res.stderr) or (
            "timed out" if res.timed_out else f"exit {res.returncode}"
        )
        return None, f"gcertstatus failed ({detail})"
    info = parse_gcertstatus_loas2(res.stdout)
    if not info.has_role_certificate and not info.user_name and not info.not_before_utc:
        return None, "gcertstatus produced no LOAS2 certificate metadata"
    return info, None


def _not_applicable_ugim_result(
    cert_info: LoasCertInfo, principal: str | None
) -> dict[str, Any]:
    detail = (
        "No RoleCertificate present (personal/non-role LOAS2 cert); "
        "agent UGIM-v2 check is not applicable."
    )
    return {
        "status": "info",
        "probe_ok": False,
        "state": "not_applicable",
        "user_name": cert_info.user_name or principal,
        "user_type": cert_info.user_type,
        "agent_type": cert_info.agent_type,
        "detail": detail,
        "layer1_loas_cert": {
            "status": "info",
            "state": "not_applicable",
            "gaia_id_present": None,
            "gaia_id_zero": False,
            "action_needed": None,
            "not_before_utc": cert_info.not_before_utc,
            "not_after_utc": cert_info.not_after_utc,
            "detail": detail,
        },
        "layer2_cloud_iam_zanpati": {
            "status": "info",
            "state": "not_applicable",
            "aclcheck_ok": None,
            "detail": detail,
        },
    }


def _probe_crash_acl_serving(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    crash_spec: AccessCheckSpec | None,
    principal: str | None,
) -> bool | None:
    if not crash_spec or not principal:
        return None
    acl_res = run_cli(
        runner,
        [tools.aclcheck, f"mdb/{crash_spec.group}", principal],
        timeout_sec=SHORT_CLI_TIMEOUT_SEC,
    )
    verdicts, _ = parse_aclcheck_output(
        acl_res.stdout, acl_res.stderr, acl_res.returncode, [principal]
    )
    if principal in verdicts and verdicts[principal] != "Error":
        return verdicts[principal] == "OK"
    return None


def _build_layer1_status(
    cert_info: LoasCertInfo, *, f1_kind: str, crash_required: bool | None
) -> dict[str, Any]:
    if not cert_info.gaia_id_zero:
        return {
            "status": "ok",
            "gaia_id_present": True,
            "gaia_id_zero": False,
            "action_needed": None,
            "not_before_utc": cert_info.not_before_utc,
            "not_after_utc": cert_info.not_after_utc,
            "detail": "LOAS2 cert carries a non-zero production gaia_id.",
        }
    l1_status = (
        "fail"
        if (f1_kind == "ugim_forward_map" and crash_required is not False)
        else "warn"
    )
    return {
        "status": l1_status,
        "gaia_id_present": False,
        "gaia_id_zero": True,
        "action_needed": "capsule_restart",
        "not_before_utc": cert_info.not_before_utc,
        "not_after_utc": cert_info.not_after_utc,
        "detail": (
            "LOAS2 cert has gaia_id == 0 (minted before UACA weekday "
            "07:00/19:00 PT push); restart/redeploy capsule to mint a "
            "non-zero gaia_id cert."
        ),
    }


def _build_layer2_status(
    cert_info: LoasCertInfo,
    *,
    f1_ok: bool,
    f1_kind: str,
    acl_serving: bool | None,
    crash_required: bool | None,
    missing_crash_spec: bool,
) -> dict[str, Any]:
    if f1_ok:
        return {
            "status": "ok",
            "state": "serving",
            "aclcheck_ok": acl_serving,
            "detail": "F1 Datahub probe succeeded; cloud-iam-zanpati reverse map is serving.",
        }
    missing_note = (
        " (roster fleet.access has no 'crash_dremel' entry; treating as required)"
        if missing_crash_spec
        else ""
    )
    if cert_info.gaia_id_zero and f1_kind == "ugim_forward_map":
        return {
            "status": "fail" if crash_required is not False else "warn",
            "state": "blocked_by_layer1",
            "aclcheck_ok": acl_serving,
            "detail": (
                "Blocked by Layer 1 (gaia_id == 0 forward-map failure); "
                f"restart capsule first.{missing_note}"
            ),
        }
    if (
        acl_serving is True
        and cert_info.gaia_id_present
        and f1_kind == "permission_denied"
    ):
        return {
            "status": "warn",
            "state": "propagating",
            "aclcheck_ok": True,
            "detail": (
                "aclcheck OK and gaia_id != 0, but F1 denied mdb: binding; "
                "waiting on weekly Monday 09:00 UTC cloud-iam-zanpati UGIM-v2 push "
                "(do not restart capsule)."
            ),
        }
    if crash_required is False and acl_serving is not True:
        return {
            "status": "info",
            "state": "not_required",
            "aclcheck_ok": acl_serving,
            "detail": "crash_dremel is optional for this agent; reverse-map probe not required.",
        }
    if acl_serving is False:
        # Only reached when crash_dremel is required (or unknown) and aclcheck ran.
        return {
            "status": "fail",
            "state": "missing_acl",
            "aclcheck_ok": False,
            "detail": "Not yet serving in crash_dremel mdb group.",
        }
    l2_status = (
        "warn" if (cert_info.gaia_id_zero or crash_required is not False) else "info"
    )
    return {
        "status": l2_status,
        "state": "unverified",
        "aclcheck_ok": acl_serving,
        "detail": (
            "Could not confirm cloud-iam-zanpati reverse map from F1 probe."
            f"{missing_note}"
        ),
    }


def evaluate_ugim_v2(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    *,
    cert_info: LoasCertInfo | None,
    cert_error: str | None,
    principal: str | None,
    roster_agent: AgentEntry | None,
    fleet: FleetConfig,
    f1_probe: Mapping[str, Any],
) -> dict[str, Any]:
    """Evaluates two-layer UGIM-v2 propagation state (UACA cert + zanpati)."""
    if cert_error or cert_info is None:
        return {
            "status": "fail",
            "probe_ok": False,
            "detail": cert_error or "Unable to inspect LOAS2 certificate",
            "layer1_loas_cert": {"status": "fail", "gaia_id_present": False},
            "layer2_cloud_iam_zanpati": {"status": "unknown"},
        }
    if not cert_info.has_role_certificate:
        return _not_applicable_ugim_result(cert_info, principal)

    f1_ok = bool(f1_probe.get("probe_ok"))
    f1_kind = str(f1_probe.get("error_kind") or "")
    crash_spec = fleet.access_by_id().get("crash_dremel")
    # Treat as required (None) whenever fleet.access omits `crash_dremel`.
    crash_required = (
        "crash_dremel" in roster_agent.required_access
        if (roster_agent is not None and crash_spec is not None)
        else None
    )
    acl_serving = _probe_crash_acl_serving(runner, tools, crash_spec, principal)

    l1 = _build_layer1_status(
        cert_info, f1_kind=f1_kind, crash_required=crash_required
    )
    l2 = _build_layer2_status(
        cert_info,
        f1_ok=f1_ok,
        f1_kind=f1_kind,
        acl_serving=acl_serving,
        crash_required=crash_required,
        missing_crash_spec=crash_spec is None,
    )

    statuses = (l1["status"], l2["status"])
    if "fail" in statuses:
        overall = "fail"
    elif "warn" in statuses:
        overall = "warn"
    elif l2.get("state") == "unverified":
        overall = "info"
    else:
        overall = "ok"
    return {
        "status": overall,
        "probe_ok": overall == "ok",
        "user_name": cert_info.user_name,
        "user_type": cert_info.user_type,
        "agent_type": cert_info.agent_type,
        "detail": l1["detail"] if cert_info.gaia_id_zero else l2["detail"],
        "layer1_loas_cert": l1,
        "layer2_cloud_iam_zanpati": l2,
    }
