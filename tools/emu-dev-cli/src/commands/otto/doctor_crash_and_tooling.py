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

"""Crashpad (Query API, F1) and local tooling probes for `otto doctor`."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from clients.f1_sql_client import F1SqlClient
from commands.crash.link_bug import CRASH_QUERYAPI_TARGET
from commands.otto.cli_tools import (
    OttoToolPaths,
    SHORT_CLI_TIMEOUT_SEC,
    run_cli,
)
from commands.otto.doctor_probes import probe_failure_status
from commands.otto.doctor_redaction import redact_text_secrets, sanitize_text_snippet
from core.errors import EmuCliError
from core.process import ProcessRunner
from install.plugin_bundle_installer import (
    get_default_plugin_dest_dir,
    get_harness_plugin_status,
)
from lib.version import UNKNOWN_COMMIT, format_commit_label, read_installed_version

CRASH_F1_PROBE_SQL = "SELECT 1 AS ok FROM crash.prod.latest LIMIT 1"


def probe_crash_query_api(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    *,
    required: bool | None,
) -> dict[str, Any]:
    """Probes `blade:crash-queryapi` `QueryAPIService.SearchAnnotations`."""
    request_proto = (
        'parameters: { product_name: "AndroidEmulator" '
        'signature_type: "Stable" stack_signatures: ["__otto_doctor_probe__"] }'
    )
    res = run_cli(
        runner,
        [
            tools.stubby,
            "call",
            CRASH_QUERYAPI_TARGET,
            "QueryAPIService.SearchAnnotations",
            request_proto,
        ],
        timeout_sec=SHORT_CLI_TIMEOUT_SEC,
    )
    if res.ok:
        return {
            "status": "ok",
            "probe_ok": True,
            "required": required,
            "detail": "Crash Query API RPC succeeded.",
        }
    detail = (
        sanitize_text_snippet(res.stderr)
        or sanitize_text_snippet(res.stdout)
        or ("timed out" if res.timed_out else f"exit {res.returncode}")
    )
    return {
        "status": probe_failure_status(required),
        "probe_ok": False,
        "required": required,
        "detail": detail,
    }


def _classify_f1_error(error_text: str) -> str:
    lowered = error_text.lower()
    if (
        "cannot resolve prod username" in lowered
        or "user not found in diff map" in lowered
        or "failed to find user" in lowered
        or "map is not initialized" in lowered
    ):
        return "ugim_forward_map"
    if (
        "rpc_restrictions_violation" in lowered
        or "credential does not permit access" in lowered
    ):
        return "loas_restriction"
    if (
        "not_authorized" in lowered
        or "permission_denied" in lowered
        or "datahub.entries.getdata denied" in lowered
    ):
        return "permission_denied"
    if "freebie_resource_exhausted" in lowered:
        return "freebie_exhausted"
    return "error"


def _collect_exception_text(exc: BaseException) -> str:
    parts: list[str] = []
    parts.extend(
        str(val)
        for attr in ("stderr", "stdout")
        if (val := getattr(exc, attr, None))
    )
    if isinstance(exc, EmuCliError):
        parts.extend(
            str(exc.details[k]) for k in ("stderr", "stdout") if exc.details.get(k)
        )
    parts.append(str(exc))
    return "\n".join(parts)


def _best_f1_error_line(combined: str) -> str:
    cleaned = redact_text_secrets(combined or "")
    for line in cleaned.splitlines():
        stripped = line.strip()
        if stripped.startswith(("ERROR:", "Error message:")):
            return sanitize_text_snippet(stripped)
    return sanitize_text_snippet(cleaned)


def probe_crash_f1(
    f1_client: F1SqlClient | None,
    *,
    required: bool | None,
) -> dict[str, Any]:
    """Probes live Crashpad F1 read access (`crash.prod.latest`)."""
    if f1_client is None:
        return {
            "status": "info",
            "probe_ok": False,
            "required": required,
            "error_kind": "unavailable",
            "detail": "F1SqlClient unavailable.",
        }
    try:
        rows = f1_client.query_jsonl(CRASH_F1_PROBE_SQL, timeout_sec=30.0)
        return {
            "status": "ok",
            "probe_ok": True,
            "required": required,
            "error_kind": None,
            "rows_returned": len(rows),
            "detail": f"Crash F1 query succeeded ({len(rows)} row(s)).",
        }
    except Exception as exc:  # noqa: BLE001
        combined = _collect_exception_text(exc)
        kind = _classify_f1_error(combined)
        return {
            "status": probe_failure_status(required),
            "probe_ok": False,
            "required": required,
            "error_kind": kind,
            "detail": _best_f1_error_line(combined),
        }


def probe_local_tooling(
    *,
    release_dir: Path,
    home_dir: Path,
) -> dict[str, Any]:
    """Inspects local `emu-dev-cli` version and `aemu-harness` install status."""
    installed_ver = read_installed_version(release_dir)
    if installed_ver:
        cli_version: dict[str, Any] = {
            "status": "info",
            "installed": True,
            "label": format_commit_label(installed_ver),
            "commit": str(installed_ver.get("commit") or UNKNOWN_COMMIT),
            "commit_short": str(installed_ver.get("commit_short") or UNKNOWN_COMMIT),
            "commit_date": str(installed_ver.get("commit_date") or ""),
            "dirty": bool(installed_ver.get("dirty", False)),
            "installed_at": str(installed_ver.get("installed_at") or ""),
        }
    else:
        cli_version = {
            "status": "info",
            "installed": False,
            "label": UNKNOWN_COMMIT,
            "commit": UNKNOWN_COMMIT,
            "commit_short": UNKNOWN_COMMIT,
            "dirty": False,
        }

    plugin_dir = get_default_plugin_dest_dir(home_dir=home_dir)
    try:
        raw_harness = get_harness_plugin_status(target_dir=plugin_dir)
        installed_flag = bool(raw_harness.get("installed"))
        aemu_harness: dict[str, Any] = {
            "status": "info",
            "installed": installed_flag,
            "installed_version": raw_harness.get("installed_version"),
            "expected_version": raw_harness.get("expected_version"),
            "refresh_due": raw_harness.get("refresh_due"),
            "refresh_reason": raw_harness.get("refresh_reason"),
            "detail": (
                f"aemu-harness installed ({raw_harness.get('installed_version') or 'present'})."
                if installed_flag
                else "aemu-harness plugin not installed (informational)."
            ),
        }
    except Exception as exc:  # noqa: BLE001
        aemu_harness = {
            "status": "info",
            "installed": False,
            "detail": (
                f"Unable to inspect aemu-harness ({sanitize_text_snippet(str(exc))})."
            ),
        }

    return {
        "emu_dev_cli": cli_version,
        "aemu_harness": aemu_harness,
    }
