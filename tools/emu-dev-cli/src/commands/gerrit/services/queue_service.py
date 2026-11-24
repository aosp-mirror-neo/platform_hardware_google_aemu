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

"""Gerrit CL queue querying, review-enforcement tracking, and attention-set filtering."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import getpass
import json
import logging
import os
from pathlib import Path
import re
import shutil
import socket
import sys
import threading
import time
from typing import Any
import urllib.parse

from clients.buganizer_service import parse_issues_search_map
from commands.gerrit.presubmit_targets import (
    ACTIVE_TARGETS_CACHE_TTL_SEC,
    COMPLETED_TARGETS_CACHE_TTL_SEC,
    extract_presubmit_status_from_change,
    format_relative_age,
    query_presubmit_targets_via_stubby,
)
from commands.gerrit.services.diff_parser import (
    AEMU_MAP_BASE_URL,
    COMMIT_TYPE_SPECS,
    DIFF_FETCH_WORKERS,
    GERRIT_MAGIC_FILES,
    GerritDiffService,
    GerritServiceBase,
    RAW_QUEUE_CACHE_TTL_SEC,
    build_aemu_map_commit_url,
    build_code_search_file_url,
    classify_commit_type,
    classify_risk_and_load,
    format_repo_display_path,
    get_gerrit_ui_template_version,
    parse_unified_diff_files,
    resolve_code_search_base_url,
)
from commands.harness.review_swarm_status import read_cl_swarm_status
from core.actor_policy import ROLE_AGENT_PREFIXES
from core.process import SubprocessRunner
from lib.gerrit_api import (
    DEFAULT_GERRIT_HOST,
    GERRIT_CLI_TIMEOUT_SEC,
    decode_gerrit_patch,
    extract_label_score,
    parse_cl_identifier,
    strip_xssi_prefix,
)

FRESH_THRESHOLD_HOURS = 24.0
CLIFF_THRESHOLD_HOURS = 96.0
SILENT_ATTENTION_HOURS = 24.0
SESSION_PRESUBMIT_LAG_SEC = 25.0
FAST_QUEUE_LIMIT = 10
FULL_QUEUE_LIMIT = 100
RAW_QUEUE_STALE_MAX_SEC = 300.0
PREWARM_COOLDOWN_SEC = 45.0

DEFAULT_EMULATOR_GERRIT_QUERY = (
    "status:open ("
    "project:platform/hardware/generic/goldfish OR "
    "project:platform/hardware/google/aemu OR "
    "project:platform/external/qemu OR "
    "project:platform/hardware/google/gfxstream OR "
    "project:platform/build/bazel OR "
    "project:platform/tools/vendor/google"
    ")"
)

TEAM_ROSTER_EMAILS: tuple[str, ...] = (
    "jansene@google.com",
    "joshuaduong@google.com",
    "rkir@google.com",
    "whollins@google.com",
    "bohu@google.com",
    "jpcottin@google.com",
    "corakwue@google.com",
    "kocdemir@google.com",
    "drosen@google.com",
)


DEFAULT_ISSUES_CLI_BIN = "/google/bin/releases/issues-cli/issues"
BUG_LOOKUP_TIMEOUT_SEC = 8
MAX_BUG_DESCRIPTION_PREVIEW_CHARS = 800
BUG_SEARCH_FIELDS = (
    "issue_id,priority,severity,status,title,assignee,reporter,component_id,type,modified_time,created_time"
)
BUG_RENDER_FIELDS = (
    "issue_id,component_id,assignee,reporter,verifier,cc,status,priority,severity,"
    "type,title,modified_time,created_time,blocked_by,blocking,gerrit_changes,description"
)

_BUG_DESC_HEADER_RE = re.compile(
    r"^Description(?:\s+by\s+(.+?)\s+at\s+(\S+)|\s*\([^)]*\))?\s*:?\s*(.*)$",
    re.IGNORECASE,
)
_BUG_TRAILING_META_RE = re.compile(
    r"^(CCs?|Verifier|Collaborators|Blocked [Bb]y|Blocking|Found [Ii]n|"
    r"Targeted [Tt]o|Gerrit [Cc]hanges|Code [Cc]hanges|Severity|Upvotes|"
    r"Hotlist IDs|SLO [Ss]tatus|Custom [Ff]ields)\s*:\s*(.*)$",
    re.IGNORECASE,
)
_GERRIT_CHANGE_URL_RE = re.compile(r"(https?://[^\s,]+/\+/(\d+))")
_COMPONENT_PATH_LINE_RE = re.compile(r"^Component Path:\s*(\[.*\])\s*$", re.IGNORECASE)
_COMPONENT_NAME_LINE_RE = re.compile(r"^Component Name:\s*(.+)$", re.IGNORECASE)

_KNOWN_COMPONENT_PATHS: dict[str, str] = {
    "29601": "Android > Android OS & Apps > Android Studio > Emulator",
    "111786": "Android > Android OS & Apps > Android Studio > Emulator > Emulator System Images",
    "137632": "SwiftShader > Android Emulator",
    "192708": "Android Public Tracker > App Development > Android Studio",
    "192727": "Android Public Tracker > App Development > Android Studio > Emulator",
    "816693": "Android > Android OS & Apps > Android Studio > Emulator > Embedded Emulator",
    "1016880": "Android > Non-OS Projects > Enterprise > Bedstead",
    "2289192": "Android > Android OS & Apps > Android Studio > Emulator > Android Device Hub",
}


def parse_component_path_output(raw_text: str) -> str:
    """Parses `issues readonly get-component <id>` output into a `>`-separated component hierarchy."""
    cleaned = _ANSI_ESCAPE_RE.sub("", raw_text or "")
    fallback_name = ""
    for raw_line in cleaned.splitlines():
        line = raw_line.strip()
        m_path = _COMPONENT_PATH_LINE_RE.match(line)
        if m_path:
            try:
                parsed = json.loads(m_path.group(1))
                if isinstance(parsed, list):
                    parts = [str(item).strip() for item in parsed if str(item).strip()]
                    if parts:
                        return " > ".join(parts)
            except ValueError:
                pass
        m_name = _COMPONENT_NAME_LINE_RE.match(line)
        if m_name and not fallback_name:
            fallback_name = m_name.group(1).strip()
    return fallback_name


_BUG_FOOTER_LINE_RE = re.compile(
    r"^\s*(?:Bug|Fixes|Fixed|Issue|BUG)\s*[:=]\s*(.+)$",
    re.IGNORECASE | re.MULTILINE,
)
_BUG_ID_NUMBER_RE = re.compile(
    r"(?:b/|http://b/|https?://b\.corp\.google\.com/issues/|https?://issuetracker\.google\.com/issues/)?(\b\d{6,12}\b)",
    re.IGNORECASE,
)
_INLINE_B_LINK_RE = re.compile(r"\bb/(\d{6,12})\b", re.IGNORECASE)
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")
_SIMPLE_LDAP_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9._-]*$")
NON_HUMAN_OS_USERS: frozenset[str] = frozenset({"root", "nobody", "daemon", "bin", "sys"})

_LABEL_SHORT_NAMES: dict[str, str] = {
    "Code-Review": "CR",
    "Verified": "V",
    "Presubmit-Verified": "PV",
    "Presubmit-Ready": "PR",
    "Autosubmit": "AS",
    "Performance": "Perf",
    "Lint": "Lint",
    "Bypass-Presubmit": "BP",
    "Rubber-Stamp": "RS",
    "Commit-Queue": "CQ",
    "Open-Source-Licensing": "OSL",
    "Trust": "Trust",
    "Presubmit-Verified-Together": "PVT",
    "API-Review": "API",
    "Owners-Override": "OO",
}



def extract_bug_ids_from_change(change: dict[str, Any]) -> list[str]:
    """Extracts deduplicated numeric Buganizer IDs from a Gerrit change's commit message and subject."""
    cur_rev = change.get("current_revision", "")
    rev_obj = (change.get("revisions") or {}).get(cur_rev) or {}
    commit_msg = ((rev_obj.get("commit") or {}).get("message") or "").strip()
    subject = (change.get("subject") or "").strip()
    full_text = f"{subject}\n{commit_msg}" if commit_msg else subject

    found: list[str] = []
    seen: set[str] = set()

    for line_match in _BUG_FOOTER_LINE_RE.finditer(full_text):
        rhs = line_match.group(1)
        for num_match in _BUG_ID_NUMBER_RE.finditer(rhs):
            bug_id = num_match.group(1)
            if bug_id not in seen:
                seen.add(bug_id)
                found.append(bug_id)

    for inline_match in _INLINE_B_LINK_RE.finditer(full_text):
        bug_id = inline_match.group(1)
        if bug_id not in seen:
            seen.add(bug_id)
            found.append(bug_id)

    return found


def parse_issues_search_output(raw_text: str) -> dict[str, dict[str, str]]:
    """Parses `issues readonly search --fields ...` output into bug metadata dictionaries."""
    return {
        bid: {
            "id": info["id"],
            "url": info["url"],
            "priority": info["priority"],
            "severity": info["severity"],
            "status": info["status"],
            "title": info["title"],
            "assignee": info.get("assignee", ""),
            "reporter": info.get("reporter", ""),
            "component_id": info.get("component_id", ""),
            "component_full_name": _KNOWN_COMPONENT_PATHS.get(
                info.get("component_id", ""), ""
            ),
            "type": info.get("type", ""),
            "created_time": info.get("created_time", ""),
            "modified_time": info.get("modified_time", ""),
        }
        for bid, info in parse_issues_search_map(raw_text).items()
    }


def _apply_trailing_bug_meta_line(
    key_raw: str, val_raw: str, result: dict[str, Any]
) -> None:
    """Updates `result` with a trailing metadata line from `issues readonly render`."""
    key_lower = key_raw.strip().lower()
    val = val_raw.strip()
    if key_lower in ("cc", "ccs"):
        result["cc"] = [item.strip() for item in val.split(",") if item.strip()]
    elif key_lower == "verifier":
        result["verifier"] = val
    elif key_lower == "blocked by":
        result["blocked_by"] = [item.strip() for item in val.split(",") if item.strip()]
    elif key_lower == "blocking":
        result["blocking"] = [item.strip() for item in val.split(",") if item.strip()]
    elif key_lower == "severity":
        result["severity"] = val.upper()
    elif key_lower == "gerrit changes":
        changes: list[str] = []
        for match in _GERRIT_CHANGE_URL_RE.finditer(val):
            changes.append(match.group(1))
        if not changes and val:
            changes = [item.strip() for item in val.split(",") if item.strip()]
        result["gerrit_changes"] = changes


def parse_bug_render_output(raw_text: str, fallback_id: str = "") -> dict[str, Any]:
    """Parses `issues readonly render <id> --fields ...` output into rich bug hovercard details."""
    base_map = parse_issues_search_output(raw_text)
    clean_fallback = str(fallback_id or "").removeprefix("b/").strip()
    bid = next(iter(base_map.keys()), clean_fallback)
    result: dict[str, Any] = dict(
        base_map.get(
            bid,
            {
                "id": bid,
                "url": f"https://b.corp.google.com/issues/{bid}" if bid else "",
                "priority": "",
                "severity": "",
                "status": "",
                "title": "",
                "assignee": "",
                "reporter": "",
                "component_id": "",
                "type": "",
                "created_time": "",
                "modified_time": "",
            },
        )
    )
    result.setdefault("verifier", "")
    result.setdefault("cc", [])
    result.setdefault("blocked_by", [])
    result.setdefault("blocking", [])
    result.setdefault("gerrit_changes", [])

    desc_lines: list[str] = []
    in_desc = False
    cleaned = _ANSI_ESCAPE_RE.sub("", raw_text or "")
    for raw_line in cleaned.splitlines():
        stripped = raw_line.strip()
        trailing_match = _BUG_TRAILING_META_RE.match(stripped)
        if trailing_match:
            in_desc = False
            _apply_trailing_bug_meta_line(
                trailing_match.group(1), trailing_match.group(2), result
            )
            continue
        desc_hdr = _BUG_DESC_HEADER_RE.match(stripped)
        if desc_hdr:
            in_desc = True
            inline_first = (desc_hdr.group(3) or "").strip()
            if inline_first:
                desc_lines.append(inline_first)
            continue
        if in_desc:
            if stripped and all(ch == "=" for ch in stripped):
                continue
            desc_lines.append(raw_line)

    full_desc = "\n".join(desc_lines).strip()
    if len(full_desc) > MAX_BUG_DESCRIPTION_PREVIEW_CHARS:
        full_desc = full_desc[:MAX_BUG_DESCRIPTION_PREVIEW_CHARS].rstrip() + "…"
    result["description"] = full_desc
    result["details_loaded"] = bool(result.get("title") or full_desc)
    return result



def parse_gerrit_timestamp(raw_ts: str | None) -> datetime | None:
    """Parses a Gerrit UTC timestamp (`YYYY-MM-DD HH:MM:SS.fffffffff`) into a timezone-aware datetime."""
    if not raw_ts:
        return None
    cleaned = str(raw_ts).strip()
    if "." in cleaned:
        cleaned = cleaned.split(".", 1)[0]
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            return datetime.strptime(cleaned, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def is_agent_or_bot_email(email: str | None, name: str | None = None) -> bool:
    """Returns True if the account belongs to an AI agent or automated CI/lint bot."""
    lowered_email = (email or "").strip().lower()
    lowered_name = (name or "").strip().lower()
    if not lowered_email and not lowered_name:
        return True
    agent_prefixes = (
        *ROLE_AGENT_PREFIXES,
        "android-build-",
        "android-crystalball",
        "treehugger",
        "ayeaye",
        "gerrit",
        "autosubmit",
    )
    if any(lowered_email.startswith(p) for p in agent_prefixes):
        return True
    if any(tok in lowered_email for tok in ("-presubmit", "crystalball", "automerger", "robot")):
        return True
    if lowered_email.endswith("@system.gserviceaccount.com"):
        return True
    return "robot" in lowered_name or "bot" in lowered_name or "presubmit" in lowered_name


def is_team_review_agent(email: str | None) -> bool:
    """Returns True if the email belongs to our Android Emulator review agent."""
    lowered = (email or "").strip().lower()
    return lowered.startswith("groupagent-android-emulator")


def is_explicit_reviewer(change: dict[str, Any], viewer_email: str) -> bool:
    """Returns True if `viewer_email` is explicitly listed in `reviewers.REVIEWER` (excluding CC-only)."""
    viewer = (viewer_email or "").strip().lower()
    if not viewer:
        return True
    reviewers_block = change.get("reviewers") or {}
    if not reviewers_block:
        return True
    explicit_reviewers = reviewers_block.get("REVIEWER") or []
    return any((r.get("email") or "").strip().lower() == viewer for r in explicit_reviewers)


def is_cc_reviewer(change: dict[str, Any], viewer_email: str) -> bool:
    """Returns True if `viewer_email` is listed in `reviewers.CC`."""
    viewer = (viewer_email or "").strip().lower()
    if not viewer:
        return False
    cc_entries = (change.get("reviewers") or {}).get("CC") or []
    return any((r.get("email") or "").strip().lower() == viewer for r in cc_entries)


_ATTENTION_TRANSITION_RE = re.compile(
    r"(Added to|Removed from) attention set:\s*([^\n\r]+)"
)
_ANGLE_EMAIL_RE = re.compile(r"<([^>]+)>")
_REASON_HEADER_PREFIXES: tuple[str, ...] = (
    "Patch Set",
    "Added to",
    "Removed from",
)


def _format_attention_relative_date(date_str: str, now_dt: datetime) -> str:
    """Formats a Gerrit timestamp string into a relative age display label."""
    parsed_dt = parse_gerrit_timestamp(date_str)
    if not parsed_dt:
        return "recently"
    hours = max(0.0, (now_dt - parsed_dt).total_seconds() / 3600.0)
    relative = format_relative_age(hours).removesuffix(" ago") + " ago"
    return relative or "recently"


def _format_account_actor(account: Any, fallback_name: str) -> tuple[str, str]:
    """Returns `(actor_email, actor_name)` for a Gerrit account dictionary."""
    acct = account if isinstance(account, dict) else {}
    actor_email = (acct.get("email") or "").strip().lower()
    email_short = actor_email.split("@")[0] if actor_email else ""
    actor_name = (
        acct.get("name") or acct.get("username") or email_short or fallback_name
    ).strip()
    return actor_email, actor_name


def _parse_attention_target(target_raw: str) -> tuple[str, str]:
    """Parses a Gerrit message attention target string into `(email, display_name)`."""
    em_match = _ANGLE_EMAIL_RE.search(target_raw)
    if em_match:
        target_email = em_match.group(1).strip().lower()
        target_name = target_raw[: em_match.start()].strip() or target_email
        return target_email, target_name
    if "@" in target_raw:
        target_email = target_raw.lower()
        return target_email, target_email.split("@")[0]
    return "", target_raw


def _extract_transition_reason(
    raw_text: str, start_pos: int, end_pos: int, op: str
) -> str:
    """Extracts human-readable reason text following an attention set transition line."""
    snippet = raw_text[start_pos:end_pos].strip()
    if snippet and not snippet.startswith(_REASON_HEADER_PREFIXES):
        reason = snippet.split("\n\n")[0].strip()
        if reason:
            return reason
    return "Added to attention set" if op == "add" else "Removed from attention set"


def _extract_message_attention_transitions(
    msg: dict[str, Any],
    idx: int,
    now_dt: datetime,
    seen_keys: set[tuple[str, str, str]],
) -> list[dict[str, Any]]:
    """Extracts attention set transition entries from a single Gerrit change message."""
    raw_text = str(msg.get("message") or "")
    matches = list(_ATTENTION_TRANSITION_RE.finditer(raw_text))
    if not matches:
        return []

    author_email, author_name = _format_account_actor(
        msg.get("author"), "Gerrit Code Review"
    )
    date_str = str(msg.get("date") or "").strip()
    ps_num = int(msg.get("_revision_number", 0) or 0)
    msg_id = str(msg.get("id") or f"msg-{idx}")
    relative_date = _format_attention_relative_date(date_str, now_dt)

    entries: list[dict[str, Any]] = []
    for m_idx, match in enumerate(matches):
        op = "add" if match.group(1).startswith("Added") else "remove"
        target_email, target_name = _parse_attention_target(match.group(2).strip())
        dedup_key = (op, target_email or target_name.lower(), date_str)
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)

        end_pos = matches[m_idx + 1].start() if m_idx + 1 < len(matches) else len(raw_text)
        entries.append(
            {
                "id": f"{msg_id}-{m_idx}",
                "account_id": 0,
                "email": target_email,
                "name": target_name,
                "operation": op,
                "actor_name": author_name,
                "actor_email": author_email,
                "reason": _extract_transition_reason(raw_text, match.end(), end_pos, op),
                "date": date_str,
                "patch_set": ps_num,
                "relative_date": relative_date,
            }
        )
    return entries


def _build_active_attention_entry(
    acct_info: dict[str, Any],
    patch_set: int,
    now_dt: datetime,
    seen_keys: set[tuple[str, str, str]],
) -> dict[str, Any] | None:
    """Builds an attention history entry for a currently active attention-set member."""
    acct = acct_info.get("account") or {}
    em = (acct.get("email") or "").strip().lower()
    acct_id = acct.get("_account_id") or acct.get("account_id") or 0
    name = (acct.get("name") or acct.get("display_name") or "").strip()
    email_short = em.split("@")[0] if em else ""
    short = (acct.get("username") or email_short or name or str(acct_id)).strip()
    last_update = str(acct_info.get("last_update") or "").strip()

    dedup_key = ("add", em or short.lower(), last_update)
    if dedup_key in seen_keys:
        return None
    seen_keys.add(dedup_key)

    actor_email, actor_name = _format_account_actor(
        acct_info.get("reason_account"), "Gerrit"
    )
    reason = str(acct_info.get("reason") or "").strip() or "Attention requested"
    return {
        "id": f"current-{acct_id or em or short}",
        "account_id": acct_id,
        "email": em,
        "name": name or short,
        "operation": "add",
        "actor_name": actor_name,
        "actor_email": actor_email,
        "reason": reason,
        "date": last_update,
        "patch_set": patch_set,
        "relative_date": _format_attention_relative_date(last_update, now_dt),
    }


def _extract_attention_set_history(
    change: dict[str, Any], now_dt: datetime
) -> list[dict[str, Any]]:
    """Extracts chronological attention set transitions for the PolyGerrit Attention Set Log."""
    history: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str, str]] = set()

    for idx, msg in enumerate(change.get("messages") or []):
        if isinstance(msg, dict):
            history.extend(
                _extract_message_attention_transitions(msg, idx, now_dt, seen_keys)
            )

    current_ps = int(change.get("current_revision_number", 1) or 1)
    for acct_info in (change.get("attention_set") or {}).values():
        if not isinstance(acct_info, dict):
            continue
        entry = _build_active_attention_entry(acct_info, current_ps, now_dt, seen_keys)
        if entry is not None:
            history.append(entry)

    history.sort(key=lambda x: str(x.get("date") or ""), reverse=True)
    return history


def _extract_attention_metadata(
    change: dict[str, Any], viewer_email: str, now_dt: datetime
) -> dict[str, Any]:
    """Extracts PolyGerrit attention-set emails, structured details, and viewer's waiting age."""
    viewer = (viewer_email or "").strip().lower()
    attention_by_email: dict[str, dict[str, Any]] = {}
    attention_details: list[dict[str, Any]] = []

    for acct_info in (change.get("attention_set") or {}).values():
        if not isinstance(acct_info, dict):
            continue
        acct = acct_info.get("account") or {}
        em = (acct.get("email") or "").strip().lower()
        acct_id = acct.get("_account_id") or acct.get("account_id") or 0
        name = (acct.get("name") or acct.get("display_name") or "").strip()
        short = (
            acct.get("username")
            or (em.split("@")[0] if em else "")
            or name
            or str(acct_id)
        ).strip()
        reason = str(acct_info.get("reason") or "").strip()
        last_update = str(acct_info.get("last_update") or "").strip()
        reason_acct = acct_info.get("reason_account")
        actor_email, actor_name = _format_account_actor(reason_acct, "")
        if not actor_name and isinstance(reason_acct, dict):
            actor_name = (
                reason_acct.get("name")
                or reason_acct.get("display_name")
                or reason_acct.get("username")
                or ""
            ).strip()
            actor_email = (reason_acct.get("email") or "").strip().lower()

        wait_display = ""
        att_dt = parse_gerrit_timestamp(last_update)
        if att_dt:
            hours = max(0.0, (now_dt - att_dt).total_seconds() / 3600.0)
            wait_display = format_relative_age(hours).removesuffix(" ago")

        is_viewer = bool(
            viewer
            and (em == viewer or (short and short.lower() == viewer.split("@")[0]))
        )
        detail = {
            "account_id": acct_id,
            "email": em,
            "name": name or short,
            "short": short,
            "reason": reason,
            "actor_name": actor_name,
            "actor_email": actor_email,
            "last_update": last_update,
            "waiting_display": wait_display,
            "is_viewer": is_viewer,
        }
        attention_details.append(detail)
        if em:
            attention_by_email[em] = acct_info

    viewer_entry = attention_by_email.get(viewer) if viewer else None
    waiting_display = ""
    if viewer_entry:
        att_dt = parse_gerrit_timestamp(viewer_entry.get("last_update"))
        if att_dt:
            wait_hours = max(0.0, (now_dt - att_dt).total_seconds() / 3600.0)
            waiting_display = format_relative_age(wait_hours).removesuffix(" ago")
    elif any(d["is_viewer"] for d in attention_details):
        matching_viewer_detail = next(d for d in attention_details if d["is_viewer"])
        waiting_display = matching_viewer_detail.get("waiting_display", "")

    # Sort details: viewer first if present, then alphabetical by short/name
    attention_details.sort(key=lambda d: (0 if d["is_viewer"] else 1, d["short"].lower()))

    history_entries = _extract_attention_set_history(change, now_dt)

    # Cross-reference history entries to enrich missing actor_name or reason
    for detail in attention_details:
        if detail.get("actor_name") and detail.get("reason"):
            continue
        em = detail.get("email") or ""
        short_lower = (detail.get("short") or "").lower()
        for h in history_entries:
            if h.get("operation") != "add":
                continue
            matches_actor = (em and h.get("email") == em) or (
                short_lower and h.get("name", "").lower() == short_lower
            )
            if not matches_actor:
                continue
            if not detail.get("actor_name") and h.get("actor_name"):
                detail["actor_name"] = h.get("actor_name")
                detail["actor_email"] = h.get("actor_email") or ""
            if not detail.get("reason") and h.get("reason"):
                detail["reason"] = h.get("reason")
            break

    return {
        "attention_set_emails": sorted(attention_by_email.keys()),
        "viewer_in_attention_set": (viewer_entry is not None)
        or any(d["is_viewer"] for d in attention_details),
        "attention_waiting_display": waiting_display,
        "attention_set_details": attention_details,
        "attention_set_history": history_entries,
    }


_SEARCH_GERRIT_URL_RE = re.compile(
    r"https?://[^\s\"'()]+/\+/(\d+)(?:/\d+)?/?", re.IGNORECASE
)
_SEARCH_AG_PREFIX_RE = re.compile(
    r"(?:https?://)?(?:change:|change_id:|id:)?(?:ag|cl)[/:](\d+)(?:/\d+)?\b",
    re.IGNORECASE,
)
_SEARCH_BARE_CL_RE = re.compile(r"(?<![:/=\w+\-\"'])(\d{5,10})(?!/\d)(?![\w\"'])")
_SEARCH_BUG_TOKEN_RE = re.compile(r"(?<![:/\w])b/(\d{6,12})\b", re.IGNORECASE)
_SEARCH_PERSON_OP_RE = re.compile(
    r"\b(owner|author|reviewer|cc|attention):([a-zA-Z][a-zA-Z0-9._-]*)(?![@\w.])",
    re.IGNORECASE,
)


def normalize_gerrit_search_query(raw_query: str, viewer_email: str = "") -> str:
    """Normalizes shorthand search tokens (`ag/12345`, URLs, bare CL IDs, `b/12345`) into Gerrit syntax."""
    q = (raw_query or "").strip()
    if not q:
        return ""
    q = _SEARCH_GERRIT_URL_RE.sub(r"change:\1", q)
    q = _SEARCH_AG_PREFIX_RE.sub(r"change:\1", q)
    q = _SEARCH_BUG_TOKEN_RE.sub(r'message:"\1"', q)
    q = _SEARCH_BARE_CL_RE.sub(r"change:\1", q)
    viewer = (viewer_email or "").strip().lower()

    def _replace_person_op(match: re.Match[str]) -> str:
        op_raw = match.group(1).lower()
        op = "owner" if op_raw == "author" else op_raw
        val = match.group(2)
        if val.lower() in ("self", "me"):
            return f"{op}:{viewer}" if viewer else f"{op}:{val}"
        return f"{op}:{val}@google.com"

    q = _SEARCH_PERSON_OP_RE.sub(_replace_person_op, q)
    return q.strip()


def build_viewer_gerrit_query(
    viewer_email: str, scope: str = "reviewer", author: str = ""
) -> str:
    """Builds the Gerrit search query for the active `viewer_email`, `scope`, and optional `author`."""
    viewer = (viewer_email or "").strip().lower()
    norm_scope = (scope or "reviewer").strip().lower()
    norm_author = (author or "").strip()
    if norm_scope == "dashboard" and viewer:
        base_q = (
            f"status:open (owner:{viewer} OR reviewer:{viewer} "
            f"OR cc:{viewer} OR attention:{viewer})"
        )
    elif norm_scope == "owner" and viewer:
        base_q = f"status:open -is:wip owner:{viewer}"
    elif norm_scope == "wip" and viewer:
        base_q = f"status:open is:wip owner:{viewer}"
    elif norm_scope == "cc" and viewer:
        base_q = f"status:open -is:wip cc:{viewer} -owner:{viewer} -reviewer:{viewer}"
    elif norm_scope == "closed" and viewer:
        base_q = f"status:closed (owner:{viewer} OR reviewer:{viewer})"
    elif norm_scope == "starred":
        base_q = "is:starred"
    elif norm_scope == "team" or not viewer:
        base_q = DEFAULT_EMULATOR_GERRIT_QUERY
    else:
        base_q = f"status:open -is:wip reviewer:{viewer} -owner:{viewer}"
    if norm_author and norm_scope not in ("owner", "wip"):
        author_q = norm_author if "@" in norm_author else f"{norm_author}@google.com"
        return f"{base_q} owner:{author_q}"
    return base_q


def is_agent_authored_or_uploaded(change: dict[str, Any]) -> bool:
    """Determines whether a CL was authored or uploaded by an agent (requiring 2x human +2)."""
    owner = change.get("owner") or {}
    if is_agent_or_bot_email(owner.get("email"), owner.get("name")):
        return True
    cur_rev = change.get("current_revision", "")
    rev_obj = (change.get("revisions") or {}).get(cur_rev) or {}
    uploader = rev_obj.get("uploader") or rev_obj.get("commit", {}).get("committer") or {}
    if uploader and is_agent_or_bot_email(uploader.get("email"), uploader.get("name")):
        return True
    for req in change.get("submit_requirements") or []:
        if req.get("name") == "Review-Enforcement" and req.get("status") == "UNSATISFIED":
            return True
    return False


def _extract_human_votes(change: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    """Extracts human CR+2 voters, human CR+1 voters, and whether our team agent voted CR+1."""
    cr_label = (change.get("labels") or {}).get("Code-Review") or {}
    all_votes = cr_label.get("all") or []
    human_cr2: list[dict[str, Any]] = []
    human_cr1: list[dict[str, Any]] = []
    agent_cr1 = False

    for vote in all_votes:
        val = int(vote.get("value", 0) or 0)
        email = (vote.get("email") or "").strip().lower()
        name = vote.get("name") or email.split("@", 1)[0]
        if is_team_review_agent(email) and val >= 1:
            agent_cr1 = True
        if is_agent_or_bot_email(email, name):
            continue
        entry = {"email": email, "name": name, "short": email.split("@", 1)[0], "value": val}
        if val >= 2:
            human_cr2.append(entry)
        elif val == 1:
            human_cr1.append(entry)

    return human_cr2, human_cr1, agent_cr1


def _account_lookup_key(acct: dict[str, Any]) -> str:
    """Returns a stable normalized key (`email` or `id:<account_id>`) for a Gerrit account dict."""
    email = (acct.get("email") or "").strip().lower()
    if email:
        return email
    acct_id = acct.get("_account_id")
    if acct_id is not None:
        return f"id:{acct_id}"
    return (acct.get("display_name") or acct.get("name") or "").strip().lower()


def _collect_votes_by_account(
    labels: dict[str, Any]
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, dict[str, Any]]]:
    """Collects non-zero label votes keyed by `_account_lookup_key` and raw voter account objects."""
    priority_labels = ("Code-Review", "Verified", "Presubmit-Verified", "Presubmit-Ready", "Autosubmit")
    ordered_names = [k for k in priority_labels if k in labels] + sorted(
        k for k in labels.keys() if k not in priority_labels
    )
    votes_by_key: dict[str, list[dict[str, Any]]] = {}
    voter_accounts: dict[str, dict[str, Any]] = {}
    for label_name in ordered_names:
        label_obj = labels.get(label_name) or {}
        short_lbl = _LABEL_SHORT_NAMES.get(label_name, label_name)
        for vote in label_obj.get("all") or []:
            val = int(vote.get("value", 0) or 0)
            if val == 0:
                continue
            key = _account_lookup_key(vote)
            if not key:
                continue
            voter_accounts.setdefault(key, vote)
            votes_by_key.setdefault(key, []).append(
                {
                    "label": label_name,
                    "short_label": short_lbl,
                    "value": val,
                    "formatted": f"+{val}" if val > 0 else str(val),
                }
            )
    return votes_by_key, voter_accounts


def _build_participant_entry(
    acct: dict[str, Any],
    state: str,
    *,
    owner_email: str,
    viewer_email: str,
    removable_keys: set[str] | None,
    attention_keys: set[str],
    votes_by_key: dict[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    """Formats one `REVIEWER` or `CC` participant with votes, bot status, and removability."""
    key = _account_lookup_key(acct)
    email = (acct.get("email") or "").strip().lower()
    short = (
        email.split("@", 1)[0]
        if email
        else (acct.get("display_name") or acct.get("name") or "unknown").strip()
    )
    display_name = (acct.get("display_name") or acct.get("name") or short).strip()
    full_name = (acct.get("name") or display_name or short).strip()
    tags = list(acct.get("tags") or [])
    is_bot = is_agent_or_bot_email(email, full_name) or ("SERVICE_USER" in tags)
    is_owner = bool(email and email == owner_email)
    votes = [dict(v) for v in (votes_by_key.get(key) or [])]
    cr_vote = next((int(v["value"]) for v in votes if v["label"] == "Code-Review"), 0)
    verified_vote = next((int(v["value"]) for v in votes if v["label"] == "Verified"), 0)
    is_removable = (
        (key in removable_keys or (bool(email) and email in removable_keys))
        if removable_keys is not None
        else (not is_owner)
    )
    return {
        "account_id": acct.get("_account_id"),
        "email": email,
        "short": short,
        "name": display_name,
        "full_name": full_name,
        "state": state,
        "is_bot": is_bot,
        "is_team_agent": is_team_review_agent(email),
        "is_owner": is_owner,
        "is_viewer": bool(email and email == viewer_email),
        "in_attention_set": key in attention_keys or (bool(email) and email in attention_keys),
        "removable": is_removable,
        "cr_vote": cr_vote,
        "verified_vote": verified_vote,
        "votes": votes,
    }


def _append_unique_participants(
    raw_accounts: list[dict[str, Any]],
    state: str,
    seen_keys: set[str],
    out_list: list[dict[str, Any]],
    *,
    owner_email: str,
    viewer_email: str,
    removable_keys: set[str] | None,
    attention_keys: set[str],
    votes_by_key: dict[str, list[dict[str, Any]]],
) -> None:
    """Appends deduplicated formatted participant entries for `state` (`REVIEWER` or `CC`)."""
    for acct in raw_accounts:
        key = _account_lookup_key(acct)
        if not key or key in seen_keys:
            continue
        seen_keys.add(key)
        out_list.append(
            _build_participant_entry(
                acct,
                state,
                owner_email=owner_email,
                viewer_email=viewer_email,
                removable_keys=removable_keys,
                attention_keys=attention_keys,
                votes_by_key=votes_by_key,
            )
        )


def extract_reviewers_and_ccs(
    change: dict[str, Any], viewer_email: str = ""
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Extracts ordered `REVIEWER` and `CC` participant lists with all label votes."""
    viewer = (viewer_email or "").strip().lower()
    owner_email = ((change.get("owner") or {}).get("email") or "").strip().lower()
    votes_by_key, voter_accounts = _collect_votes_by_account(change.get("labels") or {})
    removable_keys = (
        {_account_lookup_key(r) for r in (change.get("removable_reviewers") or [])}
        if "removable_reviewers" in change
        else None
    )
    attention_keys = {
        _account_lookup_key((info or {}).get("account") or {})
        for info in (change.get("attention_set") or {}).values()
    } - {""}

    rev_block = change.get("reviewers") or {}
    seen_keys: set[str] = set()
    reviewers_out: list[dict[str, Any]] = []
    ccs_out: list[dict[str, Any]] = []
    shared_kwargs = {
        "owner_email": owner_email,
        "viewer_email": viewer,
        "removable_keys": removable_keys,
        "attention_keys": attention_keys,
        "votes_by_key": votes_by_key,
    }
    _append_unique_participants(
        rev_block.get("REVIEWER") or [], "REVIEWER", seen_keys, reviewers_out, **shared_kwargs
    )
    _append_unique_participants(
        rev_block.get("CC") or [], "CC", seen_keys, ccs_out, **shared_kwargs
    )
    _append_unique_participants(
        list(voter_accounts.values()), "REVIEWER", seen_keys, reviewers_out, **shared_kwargs
    )
    reviewers_out.sort(
        key=lambda p: (
            2 if (p["is_bot"] and not p["is_team_agent"]) else (1 if p["is_team_agent"] else 0),
            0 if p["votes"] else 1,
            -p["cr_vote"],
            0 if p["is_viewer"] else 1,
            p["short"].lower(),
        )
    )
    ccs_out.sort(key=lambda p: (1 if p["is_bot"] else 0, p["short"].lower()))
    return reviewers_out, ccs_out


def _extract_positive_label_voters(
    votes: list[dict[str, Any]], viewer: str
) -> tuple[list[str], bool]:
    """Returns `(voter_short_names, viewer_voted_positive)` for a `+1` Gerrit label."""
    voters: list[str] = []
    viewer_voted = False
    for vote in votes:
        if int(vote.get("value", 0) or 0) < 1:
            continue
        em = (vote.get("email") or "").strip().lower()
        short = em.split("@", 1)[0] if em else (vote.get("name") or "user")
        voters.append(short)
        if viewer and em == viewer:
            viewer_voted = True
    return voters, viewer_voted


def _get_viewer_label_vote(
    labels: dict[str, Any], label_name: str, viewer: str
) -> int:
    """Returns the viewer's integer vote on `label_name` (or 0 if none)."""
    if not viewer:
        return 0
    for vote in (labels.get(label_name) or {}).get("all") or []:
        if (vote.get("email") or "").strip().lower() == viewer:
            return int(vote.get("value", 0) or 0)
    return 0


def _extract_autosubmit_and_viewer_votes(
    change: dict[str, Any], viewer_email: str
) -> dict[str, Any]:
    """Extracts the viewer's current CR, Verified, Autosubmit, Presubmit-Ready, and extended votes."""
    viewer = (viewer_email or "").strip().lower()
    labels = change.get("labels") or {}
    as_all = (labels.get("Autosubmit") or {}).get("all") or []
    pr_all = (labels.get("Presubmit-Ready") or {}).get("all") or []
    autosubmit_voters, viewer_autosubmit = _extract_positive_label_voters(as_all, viewer)
    pr_voters, viewer_pr = _extract_positive_label_voters(pr_all, viewer)

    return {
        "viewer_cr_vote": _get_viewer_label_vote(labels, "Code-Review", viewer),
        "viewer_verified_vote": _get_viewer_label_vote(labels, "Verified", viewer),
        "viewer_presubmit_verified_vote": _get_viewer_label_vote(labels, "Presubmit-Verified", viewer),
        "viewer_autosubmit": viewer_autosubmit,
        "autosubmit_enabled": bool(autosubmit_voters),
        "autosubmit_voters": autosubmit_voters,
        "viewer_presubmit_ready": viewer_pr,
        "presubmit_ready_enabled": bool(pr_voters),
        "presubmit_ready_voters": pr_voters,
        "viewer_performance_vote": _get_viewer_label_vote(labels, "Performance", viewer),
        "viewer_lint_vote": _get_viewer_label_vote(labels, "Lint", viewer),
        "viewer_bypass_presubmit_vote": _get_viewer_label_vote(labels, "Bypass-Presubmit", viewer),
        "viewer_api_review_vote": _get_viewer_label_vote(labels, "API-Review", viewer),
        "viewer_owners_override_vote": _get_viewer_label_vote(labels, "Owners-Override", viewer),
        "viewer_rubber_stamp_vote": _get_viewer_label_vote(labels, "Rubber-Stamp", viewer),
        "viewer_commit_queue_vote": _get_viewer_label_vote(labels, "Commit-Queue", viewer),
        "viewer_open_source_licensing_vote": _get_viewer_label_vote(labels, "Open-Source-Licensing", viewer),
        "viewer_trust_vote": _get_viewer_label_vote(labels, "Trust", viewer),
    }


def _extract_verified_label_summary(
    change: dict[str, Any], viewer_v_vote: int = 0
) -> dict[str, Any]:
    """Extracts overall Verified label score, voters, and rejecters from change labels."""
    labels = change.get("labels") or {}
    v_label = labels.get("Verified") or {}
    v_all = v_label.get("all") or []

    voters_pos: list[str] = []
    voters_neg: list[str] = []
    for vote in v_all:
        val = int(vote.get("value", 0) or 0)
        name = vote.get("name") or (vote.get("email") or "").split("@")[0] or "reviewer"
        if val < 0:
            voters_neg.append(name)
        elif val > 0:
            voters_pos.append(name)

    if v_all:
        v_score = extract_label_score({"all": v_all})
    else:
        if v_label.get("rejected"):
            voters_neg.append(v_label["rejected"].get("name") or "reviewer")
        elif v_label.get("approved"):
            voters_pos.append(v_label["approved"].get("name") or "reviewer")
        raw_score = extract_label_score(v_label)
        v_score = (
            max(-1, min(1, raw_score))
            if (v_label.get("rejected") or v_label.get("approved"))
            else raw_score
        )

    if viewer_v_vote < 0:
        v_score = min(v_score, viewer_v_vote)
    elif viewer_v_vote > 0 and v_score >= 0:
        v_score = max(v_score, viewer_v_vote)

    return {
        "verified_score": v_score,
        "verified_voters": voters_pos,
        "verified_rejecters": voters_neg,
    }


def _extract_human_involvement(
    change: dict[str, Any],
    viewer_email: str,
    human_cr2: list[dict[str, Any]],
    now_dt: datetime,
) -> list[dict[str, Any]]:
    """Summarizes awareness and activity of each human reviewer attached to the CL."""
    cur_ps = int(change.get("current_revision_number", 1) or 1)
    cr2_emails = {v["email"] for v in human_cr2}
    attention_set = change.get("attention_set") or {}
    attention_by_email: dict[str, dict[str, Any]] = {}
    for acct_info in attention_set.values():
        acct = acct_info.get("account") or {}
        em = (acct.get("email") or "").strip().lower()
        if em:
            attention_by_email[em] = acct_info

    earlier_ps_active_emails: set[str] = set()
    commented_emails: set[str] = set()
    for msg in change.get("messages") or []:
        author = msg.get("author") or {}
        em = (author.get("email") or "").strip().lower()
        if not em or is_agent_or_bot_email(em, author.get("name")):
            continue
        ps_num = int(msg.get("_revision_number", 0) or 0)
        text = msg.get("message") or ""
        if "Code-Review+2" in text or "Code-Review+1" in text:
            if ps_num < cur_ps:
                earlier_ps_active_emails.add(em)
        if " comment" in text or len(text.splitlines()) > 1:
            commented_emails.add(em)

    owner_email = ((change.get("owner") or {}).get("email") or "").strip().lower()
    reviewers_raw = (change.get("reviewers") or {}).get("REVIEWER") or []
    involvement: list[dict[str, Any]] = []
    seen_emails: set[str] = set()

    for rev in reviewers_raw:
        em = (rev.get("email") or "").strip().lower()
        name = rev.get("name") or em.split("@", 1)[0]
        if not em or em == owner_email or is_agent_or_bot_email(em, name) or em in seen_emails:
            continue
        seen_emails.add(em)
        short = em.split("@", 1)[0]
        if em in cr2_emails:
            continue
        if em in earlier_ps_active_emails:
            involvement.append({
                "email": em,
                "short": short,
                "state": "active_prev_ps",
                "label": f"✓ {short} (Voted on earlier PS · needs re-stamp)",
            })
            continue
        if em in commented_emails:
            involvement.append({
                "email": em,
                "short": short,
                "state": "commented",
                "label": f"✓ {short} (Active in comments)",
            })
            continue
        att = attention_by_email.get(em)
        if att:
            att_dt = parse_gerrit_timestamp(att.get("last_update"))
            silent_h = max(0.0, (now_dt - att_dt).total_seconds() / 3600.0) if att_dt else 0.0
            silent_str = f"{silent_h / 24.0:.1f}d" if silent_h >= 24 else f"{max(1, int(silent_h))}h"
            involvement.append({
                "email": em,
                "short": short,
                "state": "silent_attention",
                "silent_hours": round(silent_h, 1),
                "label": f"! @{short} (Silent {silent_str} in Attention Set)",
            })
        else:
            involvement.append({
                "email": em,
                "short": short,
                "state": "not_in_attention",
                "label": f"@{short} (Reviewer · not in Attention Set)",
            })

    return involvement



def build_approval_slots(
    human_cr2: list[dict[str, Any]],
    required_cr2_count: int,
    viewer: str,
) -> list[dict[str, str]]:
    """Builds compact approval slot descriptors with a single needed-votes badge."""
    slots: list[dict[str, str]] = []
    for voter in human_cr2[:required_cr2_count]:
        tag = "You (+2 ✓)" if voter["email"] == viewer else f"✓ {voter['short']} +2"
        slots.append({"state": "done", "text": tag})

    remaining_slots = max(0, required_cr2_count - len(human_cr2))
    if remaining_slots >= 2:
        slots.append({"state": "needed", "text": "Needs two +2s"})
    elif remaining_slots == 1:
        slots.append({"state": "needed", "text": "Needs +2"})
    return slots


def _compute_is_submittable(
    *,
    human_cr2_count: int,
    required_cr2_count: int,
    presubmit_vetted: bool,
    presubmit_status: str | None,
    mergeable: bool,
    has_negative_cr: bool,
    gerrit_submittable: bool | None,
) -> bool:
    """Computes effective UI submittability combining Gerrit's `submittable` flag and human CR+2 gates."""
    heuristic = (
        human_cr2_count >= required_cr2_count
        and presubmit_vetted
        and presubmit_status not in ("running", "queued", "failed")
        and mergeable
        and not has_negative_cr
    )
    return (
        bool(gerrit_submittable and heuristic)
        if isinstance(gerrit_submittable, bool)
        else heuristic
    )


def _enrich_submit_requirements(
    *,
    change: dict[str, Any],
    human_cr2: list[dict[str, Any]],
    required_cr2_count: int,
    presubmit_info: dict[str, Any],
    pv_score: int,
    has_negative_cr: bool,
    is_submittable: bool,
    mergeable: bool = True,
) -> list[dict[str, Any]]:
    """Extracts, enriches, or synthesizes submit requirements for PolyGerrit change view."""
    raw_list = change.get("submit_requirements") or []
    result: list[dict[str, Any]] = []
    seen_names: set[str] = set()

    for item in raw_list:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name or name in seen_names:
            continue
        seen_names.add(name)
        status = str(item.get("status") or "UNSATISFIED").upper()
        expr_result = item.get("submittability_expression_result") or {}
        expr = str(expr_result.get("expression") or item.get("submittability_expression") or "").strip()
        passing_atoms = [str(a) for a in (expr_result.get("passing_atoms") or [])]
        failing_atoms = [str(a) for a in (expr_result.get("failing_atoms") or [])]
        desc = str(item.get("description") or "").strip()

        app_res = item.get("applicability_expression_result") or {}
        app_expr = str(app_res.get("expression") or item.get("applicability_expression") or "").strip()
        app_passing = [str(a) for a in (app_res.get("passing_atoms") or [])]
        app_failing = [str(a) for a in (app_res.get("failing_atoms") or [])]

        ovr_res = item.get("override_expression_result") or {}
        ovr_expr = str(ovr_res.get("expression") or item.get("override_expression") or "").strip()
        ovr_passing = [str(a) for a in (ovr_res.get("passing_atoms") or [])]
        ovr_failing = [str(a) for a in (ovr_res.get("failing_atoms") or [])]

        # Adjust Code-Review status if our 2-human approval rule requires more +2s or blocked by -2
        if name == "Code-Review":
            if has_negative_cr:
                status = "BLOCKED"
                if not any("-2" in a for a in failing_atoms):
                    failing_atoms.append("Blocked by Code-Review -2")
            elif len(human_cr2) < required_cr2_count:
                status = "UNSATISFIED"
                diff_needed = required_cr2_count - len(human_cr2)
                failing_atoms.append(f"Requires {required_cr2_count} human approvals ({diff_needed} more needed)")
            elif len(human_cr2) >= required_cr2_count and status != "BLOCKED":
                status = "SATISFIED"

        result.append({
            "name": name,
            "status": status,
            "description": desc,
            "expression": expr,
            "passing_atoms": passing_atoms,
            "failing_atoms": failing_atoms,
            "applicability_expression": app_expr,
            "applicability_passing_atoms": app_passing,
            "applicability_failing_atoms": app_failing,
            "override_expression": ovr_expr,
            "override_passing_atoms": ovr_passing,
            "override_failing_atoms": ovr_failing,
        })

    # If Code-Review was not in raw submit_requirements, synthesize it
    if "Code-Review" not in seen_names:
        cr_status = "BLOCKED" if has_negative_cr else ("SATISFIED" if len(human_cr2) >= required_cr2_count and required_cr2_count > 0 else "UNSATISFIED")
        cr_passing: list[str] = [f"Code-Review +2 ({v.get('name') or v.get('short')})" for v in human_cr2]
        cr_failing: list[str] = []
        if has_negative_cr:
            cr_failing.append("Blocked by Code-Review -2")
        elif len(human_cr2) < required_cr2_count:
            diff_needed = required_cr2_count - len(human_cr2)
            cr_failing.append(f"Requires {required_cr2_count} human +2 approval{'s' if required_cr2_count > 1 else ''} ({diff_needed} more needed)")
        cr_expr = "label:Code-Review=MAX AND -label:Code-Review=MIN"
        if required_cr2_count >= 2:
            cr_expr += f" ({required_cr2_count} human votes required)"
        result.insert(0, {
            "name": "Code-Review",
            "status": cr_status,
            "description": f"Requires {required_cr2_count} human Code-Review +2 approval{'s' if required_cr2_count > 1 else ''} and no -2 votes",
            "expression": cr_expr,
            "passing_atoms": cr_passing,
            "failing_atoms": cr_failing,
            "applicability_expression": "",
            "applicability_passing_atoms": [],
            "applicability_failing_atoms": [],
            "override_expression": "",
            "override_passing_atoms": [],
            "override_failing_atoms": [],
        })
        seen_names.add("Code-Review")

    # If Presubmit-Verified was not in raw submit_requirements, synthesize it
    if "Presubmit-Verified" not in seen_names:
        ps_status_val = presubmit_info.get("presubmit_status")
        if ps_status_val == "passed" or pv_score >= 1 or change.get("presubmit_vetted"):
            pv_req_status = "SATISFIED"
        elif ps_status_val in ("running", "queued"):
            pv_req_status = "RUNNING"
        elif pv_score < 0 or ps_status_val == "failed":
            pv_req_status = "BLOCKED"
        else:
            pv_req_status = "UNSATISFIED"
        pv_passing: list[str] = ["Presubmit-Verified +2 (TreeHugger)"] if pv_score >= 1 else []
        pv_failing: list[str] = []
        if pv_req_status == "BLOCKED":
            pv_failing.append("TreeHugger presubmit failed or scored negative")
        elif pv_req_status == "RUNNING":
            pv_failing.append("TreeHugger presubmit running")
        elif pv_req_status == "UNSATISFIED":
            pv_failing.append("Requires Presubmit-Verified +2 from TreeHugger")
        result.append({
            "name": "Presubmit-Verified",
            "status": pv_req_status,
            "description": "Presubmit verification by TreeHugger",
            "expression": "label:Presubmit-Verified=+2",
            "passing_atoms": pv_passing,
            "failing_atoms": pv_failing,
            "applicability_expression": "",
            "applicability_passing_atoms": [],
            "applicability_failing_atoms": [],
            "override_expression": "",
            "override_passing_atoms": [],
            "override_failing_atoms": [],
        })
        seen_names.add("Presubmit-Verified")

    # If change has a Verified label in change['labels'] and not already in requirements:
    labels = change.get("labels") or {}
    if "Verified" in labels and "Verified" not in seen_names:
        v_label = labels.get("Verified") or {}
        v_val = 0
        v_all = v_label.get("all") or []
        for vt in v_all:
            val = int(vt.get("value", 0) or 0)
            if val < 0:
                v_val = min(v_val, val)
            elif val > v_val and v_val >= 0:
                v_val = val
        if v_val >= 1:
            v_status = "SATISFIED"
            v_pass = ["Verified +1"]
            v_fail: list[str] = []
        elif v_val < 0:
            v_status = "BLOCKED"
            v_pass = []
            v_fail = ["Blocked by Verified -1"]
        else:
            v_status = "UNSATISFIED"
            v_pass = []
            v_fail = ["Needs Verified +1"]
        result.append({
            "name": "Verified",
            "status": v_status,
            "description": "Requires Verified +1 approval",
            "expression": "label:Verified=+1 AND -label:Verified=-1",
            "passing_atoms": v_pass,
            "failing_atoms": v_fail,
            "applicability_expression": "",
            "applicability_passing_atoms": [],
            "applicability_failing_atoms": [],
            "override_expression": "",
            "override_passing_atoms": [],
            "override_failing_atoms": [],
        })
        seen_names.add("Verified")

    if not mergeable or change.get("contains_git_conflicts") or str(change.get("status") or "").upper() in ("CONFLICT", "MERGE_CONFLICT"):
        if "Change-Is-Mergeable" not in seen_names:
            conflicts = list(change.get("conflicts") or [])
            fail_desc = (
                f"Merge conflict detected with target branch ({', '.join(conflicts)})"
                if conflicts
                else "Merge conflict detected with target branch"
            )
            result.append({
                "name": "Change-Is-Mergeable",
                "status": "UNSATISFIED",
                "description": "Change must be mergeable without conflicts onto target branch",
                "expression": "is:mergeable",
                "passing_atoms": [],
                "failing_atoms": [fail_desc],
                "applicability_expression": "",
                "applicability_passing_atoms": [],
                "applicability_failing_atoms": [],
                "override_expression": "",
                "override_passing_atoms": [],
                "override_failing_atoms": [],
            })
            seen_names.add("Change-Is-Mergeable")

    return result


def _enrich_change_messages(raw_messages: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Enriches and standardizes Gerrit revision change messages for the PolyGerrit Change Log."""
    if not raw_messages:
        return []
    result: list[dict[str, Any]] = []
    for msg in raw_messages:
        if not isinstance(msg, dict):
            continue
        author = msg.get("author") or {}
        author_email = (author.get("email") or "").strip().lower()
        author_name = (
            author.get("name")
            or author.get("username")
            or (author_email.split("@")[0] if author_email else "")
            or "Gerrit Code Review"
        ).strip()
        tag = str(msg.get("tag") or "").strip()
        raw_text = str(msg.get("message") or "")
        is_bot = (
            is_agent_or_bot_email(author_email, author_name)
            or tag.startswith("autogenerated:")
            or "autogenerated:gerrit:" in tag
            or raw_text.startswith("Uploaded patch set ")
            or "robot" in author_name.lower()
            or "presubmit" in author_name.lower()
        )
        date_str = str(msg.get("date") or "").strip()
        ps_num = int(msg.get("_revision_number", 0) or 0)
        first_line = ""
        for line in raw_text.splitlines():
            cl_line = line.strip()
            if cl_line:
                first_line = cl_line
                break

        result.append(
            {
                "id": str(msg.get("id") or ""),
                "author_name": author_name,
                "author_email": author_email,
                "is_bot": is_bot,
                "tag": tag,
                "date": date_str,
                "patch_set": ps_num,
                "message": raw_text,
                "summary": first_line[:140],
            }
        )
    return result


def _extract_patchset_details(
    change: dict[str, Any], all_patchsets: list[int]
) -> list[dict[str, Any]]:
    """Builds structured patchset metadata (description, uploader, timestamp, SHA) per patchset."""
    revs_by_num = {
        r["_number"]: r
        for r in (change.get("revisions") or {}).values()
        if isinstance(r, dict) and isinstance(r.get("_number"), int) and r["_number"] > 0
    }
    msg_desc_by_ps: dict[int, str] = {}
    for msg in change.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        num_val = msg.get("_revision_number")
        if not (isinstance(num_val, int) and num_val > 0 and num_val not in msg_desc_by_ps):
            continue
        raw_text = (msg.get("message") or "").strip()
        if raw_text:
            msg_desc_by_ps[num_val] = raw_text

    patchset_details: list[dict[str, Any]] = []
    for ps in all_patchsets:
        r = revs_by_num.get(ps) or {}
        r_commit = (r.get("commit") or {}) if isinstance(r, dict) else {}
        desc = str(r.get("description") or "").strip()
        if not desc and isinstance(r_commit, dict):
            desc = str(r_commit.get("subject") or "").strip()
        if not desc:
            raw_msg = msg_desc_by_ps.get(ps, "")
            if ("Uploaded patch set" in raw_msg or raw_msg.startswith("Patch Set ")) and ":" in raw_msg:
                desc = raw_msg.split(":", 1)[1].strip().partition("\n")[0]

        uploader_info = (r.get("uploader") or {}) if isinstance(r, dict) else {}
        u_name = str(uploader_info.get("name") or uploader_info.get("email") or "").strip()
        patchset_details.append({
            "number": ps,
            "description": desc,
            "uploader": u_name,
            "created": str(r.get("created") or "").strip(),
            "commit_sha": str(r.get("commit_id") or r.get("ref") or ""),
        })
    return patchset_details


def _resolve_change_mergeability(change: dict[str, Any]) -> tuple[bool, bool, list[str]]:
    """Resolves `mergeable`, `contains_git_conflicts`, and `conflicts_list` from Gerrit change fields."""
    contains_git_conflicts = bool(change.get("contains_git_conflicts", False))
    conflicts_list = list(change.get("conflicts") or [])
    has_sr_conflict = any(
        isinstance(r, dict)
        and str(r.get("status") or "").upper()
        not in ("SATISFIED", "PASSED", "OVERRIDDEN", "NOT_APPLICABLE")
        and (
            "is:mergeable"
            in str(
                (r.get("submittability_expression_result") or {}).get("expression")
                or r.get("expression")
                or ""
            )
            or str(r.get("name") or "") in ("Change-Is-Mergeable", "Mergeable")
            or any(
                "mergeable" in str(fa).lower() or "conflict" in str(fa).lower()
                for fa in (
                    (r.get("submittability_expression_result") or {}).get("failing_atoms") or []
                )
            )
            or any("conflict" in str(fa).lower() for fa in (r.get("failing_atoms") or []))
        )
        for r in (change.get("submit_requirements") or [])
    )
    if has_sr_conflict:
        contains_git_conflicts = True
    mergeable = (
        change.get("mergeable", True) is not False
        and not contains_git_conflicts
        and not bool(conflicts_list)
        and not has_sr_conflict
        and str(change.get("status") or "").upper() not in ("CONFLICT", "MERGE_CONFLICT")
    )
    return mergeable, contains_git_conflicts, conflicts_list


def enrich_change_for_ui(
    change: dict[str, Any],
    viewer_email: str,
    now_dt: datetime | None = None,
    bug_lookup: dict[str, dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Computes 2x-human approval slots, vetted gates, Cliff Radar telemetry, and risk tier."""
    now = now_dt or datetime.now(timezone.utc)
    viewer = (viewer_email or "").strip().lower()
    num = int(change.get("_number", 0) or 0)
    project = change.get("project", "")
    project_short = project.split("/")[-1] if project else ""
    subject = change.get("subject", "")
    owner = change.get("owner") or {}
    owner_email = (owner.get("email") or "").strip().lower()
    owner_short = owner_email.split("@", 1)[0] if owner_email else "unknown"
    owner_name = (owner.get("name") or owner_short or "").strip()
    owner_is_bot = is_agent_or_bot_email(owner_email, owner_name)

    requires_two_humans = is_agent_authored_or_uploaded(change)
    required_cr2_count = 2 if requires_two_humans else 1
    human_cr2, human_cr1, agent_cr1 = _extract_human_votes(change)
    approved_by_viewer = any(v["email"] == viewer for v in human_cr2)

    pv_label = (change.get("labels") or {}).get("Presubmit-Verified") or {}
    pv_score = 0
    for v in pv_label.get("all") or []:
        val = int(v.get("value", 0) or 0)
        if val < 0:
            pv_score = min(pv_score, val)
        elif val > pv_score and pv_score >= 0:
            pv_score = val

    unresolved_count = int(change.get("unresolved_comment_count", 0) or 0)
    presubmit_vetted = pv_score >= 1
    agent_vetted = (agent_cr1 or not requires_two_humans) and unresolved_count == 0

    involvement = _extract_human_involvement(change, viewer, human_cr2, now)
    reviewers_detail, ccs_detail = extract_reviewers_and_ccs(change, viewer)
    attention_meta = _extract_attention_metadata(change, viewer, now)
    explicit_rev_entries = (change.get("reviewers") or {}).get("REVIEWER") or []
    viewer_is_explicit_reviewer = bool(
        viewer
        and any((r.get("email") or "").strip().lower() == viewer for r in explicit_rev_entries)
    )
    viewer_is_cc = is_cc_reviewer(change, viewer)
    insertions = int(change.get("insertions", 0) or 0)
    deletions = int(change.get("deletions", 0) or 0)
    work_in_progress = bool(change.get("work_in_progress"))
    change_status = str(change.get("status") or "NEW")
    vote_meta = _extract_autosubmit_and_viewer_votes(change, viewer)
    v_meta = _extract_verified_label_summary(change, vote_meta.get("viewer_verified_vote", 0))
    cur_ps = int(change.get("current_revision_number", 1) or 1)
    known_ps_numbers: set[int] = set()
    if cur_ps > 0:
        known_ps_numbers.update(range(1, cur_ps + 1))
    for r in (change.get("revisions") or {}).values():
        num_val = r.get("_number")
        if isinstance(num_val, int) and num_val > 0:
            known_ps_numbers.add(num_val)
    for msg in change.get("messages") or []:
        num_val = msg.get("_revision_number")
        if isinstance(num_val, int) and num_val > 0:
            known_ps_numbers.add(num_val)
    all_patchsets = sorted(known_ps_numbers) if known_ps_numbers else [cur_ps]
    patchset_details = _extract_patchset_details(change, all_patchsets)
    presubmit_info = extract_presubmit_status_from_change(
        change, pv_score, vote_meta["presubmit_ready_enabled"], cur_ps
    )
    slots = build_approval_slots(human_cr2, required_cr2_count, viewer)

    created_dt = parse_gerrit_timestamp(change.get("created"))
    updated_dt = parse_gerrit_timestamp(change.get("updated"))
    hours_in_flight = max(0.0, (now - created_dt).total_seconds() / 3600.0) if created_dt else 0.0
    hours_idle = max(0.0, (now - updated_dt).total_seconds() / 3600.0) if updated_dt else 0.0
    updated_ts = round(updated_dt.timestamp(), 3) if updated_dt else 0.0
    updated_iso = updated_dt.isoformat() if updated_dt else str(change.get("updated") or "")
    updated_display = format_relative_age(hours_idle) if updated_dt else ""
    mergeable, contains_git_conflicts, conflicts_list = _resolve_change_mergeability(change)
    has_negative_cr = any(int(p.get("cr_vote", 0) or 0) < 0 for p in reviewers_detail)
    raw_gerrit_submittable = change.get("submittable")
    gerrit_submittable = raw_gerrit_submittable if isinstance(raw_gerrit_submittable, bool) else None
    is_submittable = _compute_is_submittable(
        human_cr2_count=len(human_cr2),
        required_cr2_count=required_cr2_count,
        presubmit_vetted=presubmit_vetted,
        presubmit_status=presubmit_info["presubmit_status"],
        mergeable=mergeable,
        has_negative_cr=has_negative_cr,
        gerrit_submittable=gerrit_submittable,
    )

    if not mergeable or hours_in_flight >= CLIFF_THRESHOLD_HOURS:
        cliff_zone = "cliff"
    elif hours_in_flight >= FRESH_THRESHOLD_HOURS:
        cliff_zone = "aging"
    else:
        cliff_zone = "fresh"

    flight_str = (
        f"{hours_in_flight / 24.0:.1f}d"
        if hours_in_flight >= 24.0
        else f"{max(1, int(round(hours_in_flight)))}h"
    )
    risk = classify_risk_and_load(change)
    bug_ids = extract_bug_ids_from_change(change)
    commit_type = classify_commit_type(change, has_bugs=bool(bug_ids))
    bugs_list: list[dict[str, str]] = []
    for bid in bug_ids:
        cached_meta = (bug_lookup or {}).get(bid)
        if cached_meta:
            bugs_list.append(dict(cached_meta))
        else:
            bugs_list.append({
                "id": bid,
                "url": f"https://b.corp.google.com/issues/{bid}",
                "priority": "",
                "severity": "",
                "status": "",
                "title": "",
            })

    other_humans = [h for h in involvement if h["email"] != viewer]
    is_orphaned = requires_two_humans and (len(human_cr2) + len(other_humans) < 2)
    silent_targets = [h["short"] for h in other_humans if h["state"] in ("silent_attention", "not_in_attention", "active_prev_ps")]
    ping_target = f"@{silent_targets[0]}" if silent_targets else "team"
    chat_ping = (
        f"Hey {ping_target}, could you take a quick look at ag/{num} "
        f"(\"{subject}\", {risk['tier']} load, presubmit+agent verified)? "
        f"https://googleplex-android-review.git.corp.google.com/c/{project}/+/{num}"
    )

    cur_rev = change.get("current_revision", "")
    if not cur_rev and isinstance(change.get("revisions"), dict) and change["revisions"]:
        cur_rev = list(change["revisions"].keys())[-1]
    rev_obj = (change.get("revisions") or {}).get(cur_rev) or {}
    commit_obj = rev_obj.get("commit") or {}
    raw_commit_msg = (commit_obj.get("message") or "").strip()
    commit_message = raw_commit_msg if raw_commit_msg else subject
    parents = commit_obj.get("parents") or []
    parent_sha = parents[0].get("commit", "") if parents else ""
    files_list = [p for p in (rev_obj.get("files") or {}).keys() if p != "/COMMIT_MSG"]

    change_id_val = str(change.get("change_id") or "").strip()
    if not change_id_val and commit_message:
        cid_match = re.search(r"(?m)^Change-Id:\s*(I[0-9a-fA-F]{40})\s*$", commit_message)
        if cid_match:
            change_id_val = cid_match.group(1)

    commit_author = (commit_obj.get("author") or {}) if isinstance(commit_obj, dict) else {}
    author_email = (commit_author.get("email") or owner_email or "").strip().lower()
    author_short = author_email.split("@", 1)[0] if author_email else owner_short
    author_name = (commit_author.get("name") or owner_name or author_short or "").strip()

    uploader_obj = (rev_obj.get("uploader") or {}) if isinstance(rev_obj, dict) else {}
    uploader_email = (uploader_obj.get("email") or "").strip().lower()
    uploader_short = uploader_email.split("@", 1)[0] if uploader_email else ""
    uploader_name = (uploader_obj.get("name") or uploader_short or "").strip()

    return {
        "number": num,
        "change_id": change_id_val,
        "project": project,
        "project_short": project_short,
        "branch": change.get("branch", ""),
        "topic": change.get("topic", ""),
        "hashtags": [
            str(t).strip()
            for t in (
                change.get("hashtags")
                if isinstance(change.get("hashtags"), (list, tuple, set))
                else ([change.get("hashtags")] if isinstance(change.get("hashtags"), str) else [])
            )
            if str(t).strip()
        ],
        "status": change_status,
        "submit_type": str(change.get("submit_type") or ""),
        "submitted_together": [
            x
            for x in (change.get("submitted_together") or [])
            if isinstance(x, (dict, int, str))
        ]
        if isinstance(change.get("submitted_together"), list)
        else [],
        "work_in_progress": work_in_progress,
        "starred": bool(change.get("starred") or ("star" in (change.get("stars") or []))),
        "stars": (
            [str(s) for s in change.get("stars")]
            if isinstance(change.get("stars"), (list, tuple))
            else (["star"] if change.get("starred") else [])
        ),
        "insertions": insertions,
        "deletions": deletions,
        "attention_set_emails": attention_meta["attention_set_emails"],
        "viewer_in_attention_set": attention_meta["viewer_in_attention_set"],
        "attention_waiting_display": attention_meta["attention_waiting_display"],
        "attention_set_details": attention_meta.get("attention_set_details", []),
        "attention_set_history": attention_meta.get("attention_set_history", []),
        "is_explicit_reviewer": viewer_is_explicit_reviewer,
        "is_cc": viewer_is_cc,
        "subject": subject,
        "commit_message": commit_message,
        "owner_email": owner_email,
        "owner_short": owner_short,
        "owner_name": owner_name,
        "owner_is_bot": owner_is_bot,
        "author_email": author_email,
        "author_short": author_short,
        "author_name": author_name,
        "uploader_email": uploader_email,
        "uploader_short": uploader_short,
        "uploader_name": uploader_name,
        "files": files_list,
        "is_agent_cl": requires_two_humans,
        "required_cr2_count": required_cr2_count,
        "human_cr2_count": len(human_cr2),
        "human_cr2": human_cr2,
        "human_cr1": human_cr1,
        "approved_by_viewer": approved_by_viewer,
        "is_submittable": is_submittable,
        "gerrit_submittable": gerrit_submittable,
        "verified_score": v_meta["verified_score"],
        "verified_voters": v_meta["verified_voters"],
        "verified_rejecters": v_meta["verified_rejecters"],
        "viewer_cr_vote": vote_meta["viewer_cr_vote"],
        "viewer_verified_vote": vote_meta.get("viewer_verified_vote", 0),
        "viewer_presubmit_verified_vote": vote_meta.get("viewer_presubmit_verified_vote", 0),
        "viewer_autosubmit": vote_meta["viewer_autosubmit"],
        "autosubmit_enabled": vote_meta["autosubmit_enabled"],
        "autosubmit_voters": vote_meta["autosubmit_voters"],
        "viewer_presubmit_ready": vote_meta["viewer_presubmit_ready"],
        "presubmit_ready_enabled": vote_meta["presubmit_ready_enabled"],
        "presubmit_ready_voters": vote_meta["presubmit_ready_voters"],
        "viewer_performance_vote": vote_meta.get("viewer_performance_vote", 0),
        "viewer_lint_vote": vote_meta.get("viewer_lint_vote", 0),
        "viewer_bypass_presubmit_vote": vote_meta.get("viewer_bypass_presubmit_vote", 0),
        "viewer_api_review_vote": vote_meta.get("viewer_api_review_vote", 0),
        "viewer_owners_override_vote": vote_meta.get("viewer_owners_override_vote", 0),
        "viewer_rubber_stamp_vote": vote_meta.get("viewer_rubber_stamp_vote", 0),
        "viewer_commit_queue_vote": vote_meta.get("viewer_commit_queue_vote", 0),
        "viewer_open_source_licensing_vote": vote_meta.get("viewer_open_source_licensing_vote", 0),
        "viewer_trust_vote": vote_meta.get("viewer_trust_vote", 0),
        "labels": dict(change.get("labels") or {}),
        "permitted_labels": dict(change.get("permitted_labels") or {}),
        "trigger_votes": [
            *(
                [{
                    "name": "Presubmit-Ready",
                    "value": 1,
                    "voters": vote_meta["presubmit_ready_voters"],
                    "description": "Signals TreeHugger presubmit runners that change is ready for automated testing",
                }]
                if (vote_meta["presubmit_ready_enabled"] or vote_meta["presubmit_ready_voters"])
                else []
            ),
            *(
                [{
                    "name": "Autosubmit",
                    "value": 1,
                    "voters": vote_meta["autosubmit_voters"],
                    "description": "Instructs Gerrit automerger to automatically submit change when all requirements pass",
                }]
                if (vote_meta["autosubmit_enabled"] or vote_meta["autosubmit_voters"])
                else []
            ),
        ],
        "presubmit_score": pv_score,
        "presubmit_vetted": presubmit_vetted,
        "presubmit_status": presubmit_info["presubmit_status"],
        "presubmit_label": presubmit_info["presubmit_label"],
        "presubmit_summary": presubmit_info["presubmit_summary"],
        "workplan_id": presubmit_info["workplan_id"],
        "workplan_url": presubmit_info["workplan_url"],
        "checks_tab_url": presubmit_info["checks_tab_url"],
        "explainer_url": presubmit_info["explainer_url"],
        "agent_vetted": agent_vetted,
        "unresolved_comment_count": unresolved_count,
        "patch_set": cur_ps,
        "patch_sets": all_patchsets,
        "patchset_details": patchset_details,
        "current_revision": cur_rev,
        "parent_revision": parent_sha,
        "parents": [
            p.get("commit", "")
            for p in parents
            if isinstance(p, dict) and p.get("commit")
        ],
        "hours_in_flight": round(hours_in_flight, 1),
        "hours_idle": round(hours_idle, 1),
        "updated_iso": updated_iso,
        "updated_ts": updated_ts,
        "updated_display": updated_display,
        "flight_display": flight_str,
        "mergeable": mergeable,
        "contains_git_conflicts": contains_git_conflicts,
        "conflicts": conflicts_list,
        "cliff_zone": cliff_zone,
        "risk": risk,
        "commit_type": commit_type,
        "bug_ids": bug_ids,
        "bugs": bugs_list,
        "approval_slots": slots,
        "human_involvement": other_humans,
        "reviewers_detail": reviewers_detail,
        "ccs_detail": ccs_detail,
        "is_orphaned": is_orphaned,
        "chat_ping": chat_ping,
        "swarm_status": read_cl_swarm_status(num, current_revision=cur_rev, now_dt=now),
        "url": f"https://googleplex-android-review.git.corp.google.com/c/{project}/+/{num}",
        "aemu_map_url": build_aemu_map_commit_url(num, files_list),
        "code_search_base_url": resolve_code_search_base_url(project, change.get("branch", "")),
        "repo_label": format_repo_display_path(project),
        "submit_requirements": _enrich_submit_requirements(
            change=change,
            human_cr2=human_cr2,
            required_cr2_count=required_cr2_count,
            presubmit_info=presubmit_info,
            pv_score=pv_score,
            has_negative_cr=has_negative_cr,
            is_submittable=is_submittable,
            mergeable=mergeable,
        ),
        "messages": _enrich_change_messages(change.get("messages") or []),
    }


def group_changes_into_stacks(enriched_changes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Groups enriched CLs into ordered multi-commit stacks by topic or parent-child revision links."""
    by_rev: dict[str, dict[str, Any]] = {
        c["current_revision"]: c for c in enriched_changes if c.get("current_revision")
    }
    children_of: dict[str, list[dict[str, Any]]] = {}
    for c in enriched_changes:
        p_sha = c.get("parent_revision", "")
        if p_sha and p_sha in by_rev:
            children_of.setdefault(p_sha, []).append(c)

    visited: set[int] = set()
    stacks: list[dict[str, Any]] = []

    # 1. Group explicit topics first
    by_topic: dict[str, list[dict[str, Any]]] = {}
    for c in enriched_changes:
        topic = (c.get("topic") or "").strip()
        if topic:
            by_topic.setdefault(topic, []).append(c)

    for topic, items in by_topic.items():
        if len(items) < 2:
            continue
        ordered = _order_chain(items)
        for idx, item in enumerate(ordered, start=1):
            item["stack_index"] = idx
            item["stack_total"] = len(ordered)
            item["stack_label"] = f"topic:{topic}"
            visited.add(item["number"])
        stacks.append({
            "stack_id": f"topic:{topic}",
            "title": f"STACK · topic:{topic}",
            "is_stack": True,
            "commits": ordered,
        })

    # 2. Group remaining parent-child git chains
    for c in enriched_changes:
        if c["number"] in visited:
            continue
        p_sha = c.get("parent_revision", "")
        if p_sha in by_rev and by_rev[p_sha]["number"] not in visited:
            continue
        chain = [c]
        cur = c
        while cur.get("current_revision") in children_of:
            nxt_list = [
                ch for ch in children_of[cur["current_revision"]] if ch["number"] not in visited
            ]
            if not nxt_list:
                break
            nxt = nxt_list[0]
            chain.append(nxt)
            cur = nxt
        for idx, item in enumerate(chain, start=1):
            item["stack_index"] = idx
            item["stack_total"] = len(chain)
            item["stack_label"] = f"chain:{chain[0]['number']}" if len(chain) > 1 else ""
            visited.add(item["number"])
        stacks.append({
            "stack_id": f"chain:{chain[0]['number']}",
            "title": (
                "STACK · Relation Chain"
                if len(chain) > 1
                else f"ag/{chain[0]['number']} · {chain[0]['project_short']}"
            ),
            "is_stack": len(chain) > 1,
            "commits": chain,
        })

    stacks.sort(key=lambda s: (0 if len(s["commits"]) > 1 else 1, -len(s["commits"])))
    return stacks


def _order_chain(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Orders commits in a stack from base commit (1/N) to tip commit (N/N)."""
    by_rev = {c["current_revision"]: c for c in items if c.get("current_revision")}
    roots = [c for c in items if c.get("parent_revision") not in by_rev]
    if not roots:
        return sorted(items, key=lambda x: x["number"])
    ordered: list[dict[str, Any]] = []
    seen: set[int] = set()
    for root in sorted(roots, key=lambda x: x["number"]):
        cur: dict[str, Any] | None = root
        while cur and cur["number"] not in seen:
            ordered.append(cur)
            seen.add(cur["number"])
            cur_rev = cur.get("current_revision", "")
            nxt = next(
                (x for x in items if x.get("parent_revision") == cur_rev and x["number"] not in seen),
                None,
            )
            cur = nxt
    for item in sorted(items, key=lambda x: x["number"]):
        if item["number"] not in seen:
            ordered.append(item)
    return ordered



def _normalize_viewer_email(raw_value: str | None) -> str:
    """Normalizes a viewer username or email (e.g. `jansene` -> `jansene@google.com`)."""
    cleaned = (raw_value or "").strip()
    if "\\" in cleaned:
        cleaned = cleaned.rsplit("\\", 1)[-1].strip()
    cleaned = cleaned.lower()
    if not cleaned:
        return ""
    if "@" not in cleaned:
        if not _SIMPLE_LDAP_RE.match(cleaned):
            return ""
        return f"{cleaned}@google.com"
    return cleaned


def _detect_git_user_email() -> str:
    """Returns `git config user.email` when it belongs to a human account."""
    try:
        res = SubprocessRunner().run(
            ["git", "config", "user.email"],
            check=False,
            timeout_sec=5,
        )
    except Exception:
        return ""
    email = (res.stdout or "").strip().lower()
    if email and not is_agent_or_bot_email(email):
        return email
    return ""


def _detect_os_user_email() -> str:
    """Resolves the logged-in OS user (`$USER`, `$USERNAME`, or `getpass.getuser()`) to `@google.com`."""
    raw_user = (os.environ.get("USER") or "").strip() or (os.environ.get("USERNAME") or "").strip()
    if not raw_user:
        try:
            raw_user = (getpass.getuser() or "").strip()
        except Exception:
            raw_user = ""
    if not raw_user:
        return ""
    if "\\" in raw_user:
        raw_user = raw_user.rsplit("\\", 1)[-1].strip()
    short_user = raw_user.split("@", 1)[0].strip().lower()
    if not short_user or short_user in NON_HUMAN_OS_USERS:
        return ""
    email = _normalize_viewer_email(raw_user)
    if not email or is_agent_or_bot_email(email):
        return ""
    return email


def _detect_capsule_owner_email() -> str:
    """Resolves read-only dashboard owner email on `cpl-` hosts (never for auth/ActorPolicy)."""
    try:
        hostname_short = socket.gethostname().split(".")[0].strip()
        if not hostname_short.startswith("cpl-"):
            return ""
        res = SubprocessRunner().run(
            ["cpl", "list"],
            check=False,
            timeout_sec=5,
        )
    except Exception:
        return ""
    for line in (res.stdout or "").splitlines():
        if hostname_short not in line:
            continue
        parts = line.split()
        if len(parts) < 4:
            continue
        owner_cand = _normalize_viewer_email(parts[3])
        if owner_cand and not is_agent_or_bot_email(owner_cand):
            return owner_cand
    return ""


class GerritQueueService(GerritServiceBase):
    """Domain service for Gerrit CL queue fetching, attention-set filtering, and session state."""

    def __init__(
        self,
        host: str = DEFAULT_GERRIT_HOST,
        default_viewer: str = "",
        default_query: str = "",
        sidecar_updater: Any | None = None,
        *,
        context: Any | None = None,
        diff_service: GerritDiffService | None = None,
    ) -> None:
        super().__init__(
            host=host,
            default_viewer=default_viewer,
            default_query=default_query,
            sidecar_updater=sidecar_updater,
            context=context,
        )
        self._diff_service = diff_service

    def _get_diff_service(self) -> GerritDiffService:
        if self._diff_service is None:
            self._diff_service = GerritDiffService(context=self.context)
        return self._diff_service

    def fetch_commit_diff_bundle(
        self,
        cl_number: str | int,
        patch_set: str | int | None = None,
        base: str | int | None = None,
    ) -> dict[str, Any]:
        """Delegates diff bundle lookup to `GerritDiffService`."""
        return self._get_diff_service().fetch_commit_diff_bundle(
            cl_number, patch_set=patch_set, base=base
        )

    def get_mergeable_info(
        self,
        cl_number: str | int,
        revision: str | int = "current",
    ) -> dict[str, Any]:
        """Delegates mergeable info lookup to `GerritDiffService`."""
        return self._get_diff_service().get_mergeable_info(cl_number, revision=revision)

    def _load_bug_cache(self) -> dict[str, dict[str, str]]:
        """Loads cached Buganizer priority/severity metadata from disk if available."""
        try:
            if self._bug_cache_path.is_file():
                raw = json.loads(self._bug_cache_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    return {
                        str(k): v
                        for k, v in raw.items()
                        if isinstance(v, dict) and v.get("id")
                    }
        except Exception:
            pass
        return {}

    def _save_bug_cache(self) -> None:
        """Persists cached Buganizer priority/severity metadata to disk."""
        try:
            self._bug_cache_path.parent.mkdir(parents=True, exist_ok=True)
            self._bug_cache_path.write_text(
                json.dumps(self._bug_cache, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
        except Exception:
            pass

    def fetch_bug_metadata_batch(
        self, bug_ids: list[str], issues_bin: str = DEFAULT_ISSUES_CLI_BIN
    ) -> dict[str, dict[str, Any]]:
        """Batch-fetches Buganizer `priority`, `severity`, `status`, and `title` for `bug_ids`."""
        unique_ids = [
            str(b).strip()
            for b in dict.fromkeys(bug_ids)
            if str(b).strip().isdigit()
        ]
        missing = [bid for bid in unique_ids if bid not in self._bug_cache]
        if missing and os.path.exists(issues_bin):
            query = f"id:({' | '.join(missing[:80])})"
            try:
                res = SubprocessRunner().run(
                    [
                        issues_bin,
                        "readonly",
                        "search",
                        query,
                        "--fields",
                        BUG_SEARCH_FIELDS,
                        "--limit",
                        "100",
                    ],
                    check=False,
                    timeout_sec=BUG_LOOKUP_TIMEOUT_SEC,
                )
                if res.returncode == 0 and res.stdout:
                    fetched = parse_issues_search_output(res.stdout)
                    if fetched:
                        for f_id, f_meta in fetched.items():
                            existing = self._bug_cache.get(f_id)
                            if isinstance(existing, dict) and existing.get("details_loaded"):
                                merged = dict(f_meta)
                                merged.update({k: v for k, v in existing.items() if v})
                                self._bug_cache[f_id] = merged
                            else:
                                self._bug_cache[f_id] = f_meta
                        self._save_bug_cache()
            except Exception as exc:
                logging.getLogger(__name__).debug(
                    "Ignored error in fetch_bug_metadata_batch: %s", exc
                )
        return {
            bid: self._bug_cache.get(
                bid,
                {
                    "id": bid,
                    "url": f"https://b.corp.google.com/issues/{bid}",
                    "priority": "",
                    "severity": "",
                    "status": "",
                    "title": "",
                },
            )
            for bid in unique_ids
        }

    def fetch_bug_details(
        self,
        bug_id: str | int,
        *,
        force_refresh: bool = False,
        issues_bin: str = DEFAULT_ISSUES_CLI_BIN,
    ) -> dict[str, Any]:
        """Fetches rich single-issue Buganizer metadata and description for the UI hovercard."""
        raw_str = str(bug_id or "").strip()
        num_match = _BUG_ID_NUMBER_RE.search(raw_str)
        clean_id = num_match.group(1) if num_match else (raw_str if raw_str.isdigit() else "")
        if not clean_id:
            return {
                "ok": False,
                "error": f"Invalid Buganizer issue ID '{bug_id}'. Provide a numeric ID such as '565902033' or 'b/565902033'.",
            }

        cached = self._bug_cache.get(clean_id)
        if not force_refresh and isinstance(cached, dict) and cached.get("details_loaded"):
            return {"ok": True, "bug": dict(cached), "cached": True}

        if os.path.exists(issues_bin):
            try:
                res = SubprocessRunner().run(
                    [
                        issues_bin,
                        "readonly",
                        "render",
                        clean_id,
                        "--fields",
                        BUG_RENDER_FIELDS,
                    ],
                    check=False,
                    timeout_sec=BUG_LOOKUP_TIMEOUT_SEC,
                )
                if res.returncode == 0 and res.stdout:
                    rendered = parse_bug_render_output(res.stdout, fallback_id=clean_id)
                    if isinstance(cached, dict):
                        for k, v in cached.items():
                            if v and not rendered.get(k):
                                rendered[k] = v
                    comp_id = str(rendered.get("component_id") or "").strip()
                    if comp_id.isdigit() and not rendered.get("component_full_name"):
                        known_comp = _KNOWN_COMPONENT_PATHS.get(comp_id, "")
                        if not known_comp:
                            comp_res = SubprocessRunner().run(
                                [issues_bin, "readonly", "get-component", comp_id],
                                check=False,
                                timeout_sec=BUG_LOOKUP_TIMEOUT_SEC,
                            )
                            if comp_res.returncode == 0 and comp_res.stdout:
                                known_comp = parse_component_path_output(comp_res.stdout)
                                if known_comp:
                                    _KNOWN_COMPONENT_PATHS[comp_id] = known_comp
                        if known_comp:
                            rendered["component_full_name"] = known_comp
                    self._bug_cache[clean_id] = rendered
                    self._save_bug_cache()
                    return {"ok": True, "bug": dict(rendered), "cached": False}
            except Exception as exc:
                logging.getLogger(__name__).debug(
                    "Failed to render Buganizer issue %s: %s", clean_id, exc
                )

        if isinstance(cached, dict) and cached.get("id"):
            return {"ok": True, "bug": dict(cached), "cached": True}

        fallback_bug = {
            "id": clean_id,
            "url": f"https://b.corp.google.com/issues/{clean_id}",
            "priority": "",
            "severity": "",
            "status": "",
            "title": "",
            "assignee": "",
            "reporter": "",
            "component_id": "",
            "type": "",
            "created_time": "",
            "modified_time": "",
            "description": "",
            "details_loaded": False,
        }
        return {"ok": True, "bug": fallback_bug, "cached": False}

    def _detect_viewer_email(self) -> str:
        """Detects the logged-in engineer's email from env, Gerrit, git config, OS `$USER`, or capsule owner."""
        env_viewer = _normalize_viewer_email(os.environ.get("AEMU_GERRIT_VIEWER"))
        if env_viewer and not is_agent_or_bot_email(env_viewer):
            return env_viewer
        if self.auth_email and not is_agent_or_bot_email(self.auth_email):
            return self.auth_email
        git_email = _detect_git_user_email()
        if git_email:
            return git_email
        os_user_email = _detect_os_user_email()
        if os_user_email:
            return os_user_email
        capsule_owner_email = _detect_capsule_owner_email()
        if capsule_owner_email:
            return capsule_owner_email
        return ""

    def _lookup_cached_raw_queue(
        self, q_str: str, *, fast: bool
    ) -> tuple[list[dict[str, Any]], bool] | None:
        """Returns `(raw_changes_copy, is_stale)` if `q_str` has a usable full cache entry."""
        with self._session_lock:
            entry = self._raw_queue_cache.get(q_str)
        if entry is None:
            return None
        cached_at, cached_list, cached_is_full = entry
        if not cached_is_full:
            return None
        age = time.monotonic() - cached_at
        max_age = RAW_QUEUE_STALE_MAX_SEC if fast else RAW_QUEUE_CACHE_TTL_SEC
        if age >= max_age:
            return None
        return list(cached_list), age >= RAW_QUEUE_CACHE_TTL_SEC

    def _fetch_or_load_raw_queue_changes(
        self,
        q_str: str,
        *,
        limit: int,
        fast: bool,
        use_cache: bool,
    ) -> tuple[list[dict[str, Any]], bool, bool, bool]:
        """Fetches or loads raw Gerrit changes, returning `(changes, is_partial, from_cache, is_stale)`."""
        if use_cache:
            cached = self._lookup_cached_raw_queue(q_str, fast=fast)
            if cached is not None:
                return cached[0], False, True, cached[1]

        req_limit = min(limit, FAST_QUEUE_LIMIT) if fast else limit
        encoded_q = urllib.parse.quote(q_str, safe=":+()")
        endpoint = (
            f"/a/changes/?q={encoded_q}&n={req_limit}"
            "&o=CURRENT_REVISION&o=CURRENT_COMMIT&o=CURRENT_FILES"
            "&o=DETAILED_LABELS&o=DETAILED_ACCOUNTS&o=MESSAGES&o=SUBMITTABLE"
        )
        fetched = self.client._request_json(endpoint)
        raw_list = fetched if isinstance(fetched, list) else []
        self._record_known_revisions(raw_list)
        is_partial_list = bool(
            fast
            and (
                (raw_list and raw_list[-1].get("_more_changes"))
                or len(raw_list) >= req_limit
            )
        )
        is_full_result = not is_partial_list
        with self._session_lock:
            if is_full_result or q_str not in self._raw_queue_cache:
                self._raw_queue_cache[q_str] = (time.monotonic(), list(raw_list), is_full_result)
        return raw_list, is_partial_list, False, False

    def _resolve_queue_bug_lookup(
        self, raw_changes: list[dict[str, Any]], *, fast: bool
    ) -> tuple[dict[str, dict[str, str]], bool]:
        """Returns `(bug_lookup, has_uncached_bugs)`, skipping blocking `issues` CLI when `fast=True`."""
        all_bug_ids: list[str] = []
        for ch in raw_changes:
            all_bug_ids.extend(extract_bug_ids_from_change(ch))
        if not all_bug_ids:
            return {}, False
        has_uncached = any(
            str(b).strip() not in self._bug_cache
            for b in all_bug_ids
            if str(b).strip().isdigit()
        )
        if fast:
            return dict(self._bug_cache), has_uncached
        return self.fetch_bug_metadata_batch(all_bug_ids), False

    def _collect_cached_primary_diffs(
        self, enriched: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Returns a cached diff bundle for the primary queue CL if already warm in memory."""
        if not enriched:
            return []
        cand = next(
            (c for c in enriched if c.get("presubmit_vetted") and not c.get("approved_by_viewer")),
            enriched[0],
        )
        cl_id = str(cand.get("number") or "")
        cur_rev = str(cand.get("current_revision") or "")
        if not cl_id or not cur_rev:
            return []
        with self._session_lock:
            entry = self._full_diff_bundle_cache.get((cl_id, cur_rev))
        if entry is None or (time.monotonic() - entry[0]) >= RAW_QUEUE_STALE_MAX_SEC:
            return []
        return [entry[1]]

    def fetch_queue(
        self,
        viewer_email: str | None = None,
        query: str | None = None,
        scope: str = "reviewer",
        author: str | None = None,
        limit: int = FULL_QUEUE_LIMIT,
        *,
        fast: bool = False,
        use_cache: bool = False,
    ) -> dict[str, Any]:
        """Fetches open CLs matching the viewer's review queue (or custom `query`) and enriches them."""
        viewer = _normalize_viewer_email(viewer_email) or self.default_viewer
        norm_scope = (scope or "reviewer").strip().lower()
        norm_author = (author or "").strip()
        explicit_query = normalize_gerrit_search_query(
            query or self.default_query, viewer_email=viewer
        )
        q_str = explicit_query or build_viewer_gerrit_query(
            viewer, scope=norm_scope, author=norm_author
        )
        raw_changes, is_partial_list, from_cache, is_stale = self._fetch_or_load_raw_queue_changes(
            q_str, limit=limit, fast=fast, use_cache=use_cache
        )

        if not explicit_query and norm_scope == "reviewer" and viewer:
            raw_changes = [ch for ch in raw_changes if is_explicit_reviewer(ch, viewer)]
        elif not explicit_query and norm_scope == "dashboard" and viewer:
            raw_changes = [
                ch
                for ch in raw_changes
                if not ch.get("work_in_progress")
                or ((ch.get("owner") or {}).get("email") or "").strip().lower() == viewer
            ]
        elif not explicit_query and norm_scope == "closed" and viewer:
            raw_changes = [
                ch
                for ch in raw_changes
                if str(ch.get("status") or "").upper() in ("MERGED", "ABANDONED")
            ]
        elif not explicit_query and norm_scope == "cc" and viewer:
            raw_changes = [
                ch
                for ch in raw_changes
                if is_cc_reviewer(ch, viewer)
                and not is_explicit_reviewer(ch, viewer)
                and ((ch.get("owner") or {}).get("email") or "").strip().lower() != viewer
            ]
        elif not explicit_query and norm_scope == "wip" and viewer:
            raw_changes = [
                ch
                for ch in raw_changes
                if ch.get("work_in_progress")
                and ((ch.get("owner") or {}).get("email") or "").strip().lower() == viewer
            ]

        bug_lookup, has_uncached_bugs = self._resolve_queue_bug_lookup(raw_changes, fast=fast)
        now_dt = datetime.now(timezone.utc)
        enriched = [
            enrich_change_for_ui(ch, viewer, now_dt=now_dt, bug_lookup=bug_lookup)
            for ch in raw_changes
        ]
        self._apply_session_approvals(enriched, viewer)
        stacks = group_changes_into_stacks(enriched)

        cliff_summary = {
            "fresh": [
                c
                for c in enriched
                if c["cliff_zone"] == "fresh"
                and c["presubmit_vetted"]
                and not c["approved_by_viewer"]
            ],
            "aging": [
                c
                for c in enriched
                if c["cliff_zone"] == "aging"
                and c["presubmit_vetted"]
                and not c["approved_by_viewer"]
            ],
            "cliff": [
                c
                for c in enriched
                if c["cliff_zone"] == "cliff" and not c["approved_by_viewer"]
            ],
        }
        payload: dict[str, Any] = {
            "ui_version": get_gerrit_ui_template_version(),
            "viewer": viewer,
            "auth_email": self.auth_email,
            "can_vote_cr2": not is_agent_or_bot_email(self.auth_email) if self.auth_email else True,
            "scope": norm_scope,
            "roster": list(TEAM_ROSTER_EMAILS),
            "query": q_str,
            "total_fetched": len(enriched),
            "is_partial": bool(is_partial_list or has_uncached_bugs),
            "from_cache": from_cache,
            "stale": is_stale,
            "changes": enriched,
            "stacks": stacks,
            "cliff_radar": cliff_summary,
        }
        prefetched_diffs = self._collect_cached_primary_diffs(enriched)
        if prefetched_diffs:
            payload["prefetched_diffs"] = prefetched_diffs
        return payload

    def _run_background_prewarm(self, viewer: str) -> None:
        """Warms `dashboard`, `reviewer`, `owner`, and `team` queues and primary diff bundles."""
        try:
            for sc in ("dashboard", "reviewer", "owner", "team"):
                q_payload = self.fetch_queue(
                    viewer_email=viewer, scope=sc, fast=False, use_cache=True
                )
                changes = q_payload.get("changes") or []
                if not changes:
                    continue
                cand = next(
                    (c for c in changes if c.get("presubmit_vetted") and not c.get("approved_by_viewer")),
                    changes[0],
                )
                if cand.get("number"):
                    self.fetch_commit_diff_bundle(cand["number"])
        except Exception:
            pass
        finally:
            with self._session_lock:
                self._prewarm_in_progress = False

    def schedule_background_prewarm(self, viewer_email: str | None = None) -> bool:
        """Schedules a cooldown-guarded background thread to warm sibling scopes and top diffs."""
        viewer = (viewer_email or self.default_viewer).strip().lower()
        if not viewer:
            return False
        now_mono = time.monotonic()
        with self._session_lock:
            if self._prewarm_in_progress:
                return False
            if (now_mono - self._last_prewarm_by_viewer.get(viewer, 0.0)) < PREWARM_COOLDOWN_SEC:
                return False
            self._prewarm_in_progress = True
            self._last_prewarm_by_viewer[viewer] = now_mono
        threading.Thread(
            target=self._run_background_prewarm, args=(viewer,), daemon=True
        ).start()
        return True

    @staticmethod
    def _sync_viewer_participant_vote(
        item: dict[str, Any],
        viewer: str,
        short: str,
        label_name: str,
        short_label: str,
        val: int,
    ) -> None:
        """Updates or inserts `viewer`'s vote badge in `item['reviewers_detail']`."""
        revs = item.setdefault("reviewers_detail", [])
        target = next((r for r in revs if (r.get("email") or "").lower() == viewer), None)
        if target is None and val != 0:
            target = {
                "account_id": None,
                "email": viewer,
                "short": short,
                "name": short,
                "full_name": short,
                "state": "REVIEWER",
                "is_bot": False,
                "is_team_agent": False,
                "is_owner": viewer == (item.get("owner_email") or "").lower(),
                "is_viewer": True,
                "in_attention_set": False,
                "removable": viewer != (item.get("owner_email") or "").lower(),
                "cr_vote": 0,
                "votes": [],
            }
            revs.insert(0, target)
        if target is None:
            return
        if label_name == "Code-Review":
            target["cr_vote"] = val
        elif label_name == "Verified":
            target["verified_vote"] = val
        votes = [v for v in (target.get("votes") or []) if v.get("label") != label_name]
        if val != 0:
            fmt = f"+{val}" if val > 0 else str(val)
            entry = {"label": label_name, "short_label": short_label, "value": val, "formatted": fmt}
            if label_name == "Code-Review":
                votes.insert(0, entry)
            else:
                votes.append(entry)
        target["votes"] = votes

    @staticmethod
    def _recompute_item_submittable(item: dict[str, Any]) -> None:
        """Recomputes `item['is_submittable']` after overlaying in-memory session votes."""
        req_count = int(item.get("required_cr2_count") or (2 if item.get("is_agent_cl") else 1))
        has_neg = any(int(p.get("cr_vote", 0) or 0) < 0 for p in (item.get("reviewers_detail") or []))
        g_sub = item.get("gerrit_submittable")
        item["is_submittable"] = _compute_is_submittable(
            human_cr2_count=len(item.get("human_cr2") or []),
            required_cr2_count=req_count,
            presubmit_vetted=bool(item.get("presubmit_vetted")),
            presubmit_status=item.get("presubmit_status"),
            mergeable=item.get("mergeable") is not False,
            has_negative_cr=has_neg,
            gerrit_submittable=g_sub if isinstance(g_sub, bool) else None,
        )
        pv_score = int(item.get("presubmit_score") or 0)
        item["submit_requirements"] = _enrich_submit_requirements(
            change=item,
            human_cr2=item.get("human_cr2") or [],
            required_cr2_count=req_count,
            presubmit_info={"presubmit_status": item.get("presubmit_status")},
            pv_score=pv_score,
            has_negative_cr=has_neg,
            is_submittable=item["is_submittable"],
        )

    @staticmethod
    def _sync_viewer_cr_approval(
        item: dict[str, Any], viewer: str, short: str, cr_val: int
    ) -> None:
        """Synchronizes `approved_by_viewer`, `human_cr2`, and `approval_slots` for `cr_val`."""
        item["gerrit_submittable"] = None
        if cr_val >= 2 and not item.get("approved_by_viewer"):
            item["approved_by_viewer"] = True
            cr2_list = item.setdefault("human_cr2", [])
            if not any((v.get("email") or "").lower() == viewer for v in cr2_list):
                cr2_list.append({"email": viewer, "name": short, "short": short, "value": 2})
                item["human_cr2_count"] = len(cr2_list)
            slot = next(
                (s for s in (item.get("approval_slots") or []) if s.get("state") != "done"),
                None,
            )
            if slot is not None:
                slot["state"] = "done"
                slot["text"] = "You (+2 ✓)"
            GerritQueueService._recompute_item_submittable(item)
            return
        if cr_val < 2 and item.get("approved_by_viewer"):
            item["approved_by_viewer"] = False
            cr2_list = [
                v for v in (item.get("human_cr2") or []) if (v.get("email") or "").lower() != viewer
            ]
            item["human_cr2"] = cr2_list
            item["human_cr2_count"] = len(cr2_list)
        GerritQueueService._recompute_item_submittable(item)

    def _apply_session_presubmit_ready_vote(
        self,
        item: dict[str, Any],
        viewer: str,
        short: str,
        pr_val: int,
        is_fresh: bool,
    ) -> None:
        """Applies recent session `Presubmit-Ready` vote while Gerrit's secondary index catches up."""
        if not is_fresh:
            return
        voters = [v for v in (item.get("presubmit_ready_voters") or []) if v != short]
        if pr_val >= 1:
            if item.get("presubmit_status") == "running":
                return
            voters.append(short)
            item["viewer_presubmit_ready"] = True
            item["presubmit_ready_voters"] = voters
            item["presubmit_ready_enabled"] = True
            item["presubmit_status"] = "queued"
            item["presubmit_label"] = "⏳ Presubmit Queued"
            self._sync_viewer_participant_vote(item, viewer, short, "Presubmit-Ready", "PR", 1)
            return
        item["viewer_presubmit_ready"] = False
        item["presubmit_ready_voters"] = voters
        item["presubmit_ready_enabled"] = bool(voters)
        if not voters and item.get("presubmit_status") == "queued":
            item["presubmit_status"] = "not_started"
            item["presubmit_label"] = "⏸ Presubmit 0"
        self._sync_viewer_participant_vote(item, viewer, short, "Presubmit-Ready", "PR", 0)

    def _apply_single_session_vote(
        self,
        item: dict[str, Any],
        viewer: str,
        short: str,
        vote_map: dict[str, int],
        pr_is_fresh: bool = False,
    ) -> None:
        """Applies cached session label votes (`Code-Review`, `Autosubmit`, `Presubmit-Ready`) to `item`."""
        if "Code-Review" in vote_map:
            cr_val = int(vote_map["Code-Review"])
            item["viewer_cr_vote"] = cr_val
            self._sync_viewer_participant_vote(item, viewer, short, "Code-Review", "CR", cr_val)
            self._sync_viewer_cr_approval(item, viewer, short, cr_val)
        if "Verified" in vote_map:
            v_val = int(vote_map["Verified"])
            item["viewer_verified_vote"] = v_val
            item["verified_score"] = v_val
            self._sync_viewer_participant_vote(item, viewer, short, "Verified", "V", v_val)
        if "Autosubmit" in vote_map:
            as_val = int(vote_map["Autosubmit"])
            item["viewer_autosubmit"] = as_val >= 1
            voters = [v for v in (item.get("autosubmit_voters") or []) if v != short]
            if as_val >= 1:
                voters.append(short)
            item["autosubmit_voters"] = voters
            item["autosubmit_enabled"] = bool(voters)
            self._sync_viewer_participant_vote(item, viewer, short, "Autosubmit", "AS", as_val)
        if "Presubmit-Ready" in vote_map:
            self._apply_session_presubmit_ready_vote(
                item, viewer, short, int(vote_map["Presubmit-Ready"]), pr_is_fresh
            )
        if "Performance" in vote_map:
            perf_val = int(vote_map["Performance"])
            item["viewer_performance_vote"] = perf_val
            self._sync_viewer_participant_vote(item, viewer, short, "Performance", "Perf", perf_val)
        if "Lint" in vote_map:
            lint_val = int(vote_map["Lint"])
            item["viewer_lint_vote"] = lint_val
            self._sync_viewer_participant_vote(item, viewer, short, "Lint", "Lint", lint_val)
        if "Bypass-Presubmit" in vote_map:
            bp_val = int(vote_map["Bypass-Presubmit"])
            item["viewer_bypass_presubmit_vote"] = bp_val
            self._sync_viewer_participant_vote(item, viewer, short, "Bypass-Presubmit", "BP", bp_val)
        if "API-Review" in vote_map:
            api_val = int(vote_map["API-Review"])
            item["viewer_api_review_vote"] = api_val
            self._sync_viewer_participant_vote(item, viewer, short, "API-Review", "API", api_val)
        if "Owners-Override" in vote_map:
            oo_val = int(vote_map["Owners-Override"])
            item["viewer_owners_override_vote"] = oo_val
            self._sync_viewer_participant_vote(item, viewer, short, "Owners-Override", "OO", oo_val)

    def _apply_session_approvals(
        self, enriched: list[dict[str, Any]], viewer_email: str
    ) -> None:
        """Applies in-memory session votes when Gerrit's secondary search index lags."""
        now_mono = time.monotonic()
        with self._session_lock:
            approved_snapshot = set(self._session_approved_cls)
            votes_snapshot = {k: dict(v) for k, v in self._session_votes.items()}
            pr_times = dict(self._session_presubmit_voted_at)
        if not approved_snapshot and not votes_snapshot:
            return
        active_voter = (self.auth_email or self.default_viewer or "").strip().lower()
        viewer = (viewer_email or "").strip().lower()
        if active_voter and viewer and active_voter != viewer:
            return
        short = (viewer or "you").split("@", 1)[0]
        for item in enriched:
            cl_num = int(item.get("number", 0) or 0)
            merged_votes = dict(votes_snapshot.get(cl_num) or {})
            if cl_num in approved_snapshot and "Code-Review" not in merged_votes:
                merged_votes["Code-Review"] = 2
            if merged_votes:
                pr_fresh = (now_mono - pr_times.get(cl_num, 0.0)) <= SESSION_PRESUBMIT_LAG_SEC
                self._apply_single_session_vote(item, viewer, short, merged_votes, pr_is_fresh=pr_fresh)


    def fetch_single_enriched_change(
        self, cl_id: str, viewer_email: str | None = None
    ) -> dict[str, Any] | None:
        """Fetches fresh primary-storage change detail for `cl_id` and returns its UI-enriched dict."""
        viewer = (viewer_email or self.default_viewer).strip().lower()
        encoded_id = urllib.parse.quote(str(cl_id), safe="")
        endpoint = (
            f"/a/changes/{encoded_id}/detail"
            "?o=CURRENT_REVISION&o=ALL_REVISIONS&o=CURRENT_COMMIT&o=CURRENT_FILES"
            "&o=MESSAGES&o=DETAILED_LABELS&o=DETAILED_ACCOUNTS&o=SUBMITTABLE"
            "&o=SUBMIT_REQUIREMENTS"
        )
        detail = self.client._request_json(endpoint)
        if not isinstance(detail, dict):
            return None
        bug_ids = extract_bug_ids_from_change(detail)
        bug_lookup = self.fetch_bug_metadata_batch(bug_ids) if bug_ids else self._bug_cache
        enriched = enrich_change_for_ui(detail, viewer, bug_lookup=bug_lookup)
        self._apply_session_approvals([enriched], viewer)
        return enriched


    def _resolve_change_patchset_and_project(
        self, cl_id: str, patchset: int | None, project: str
    ) -> tuple[int, str]:
        """Resolves `(patchset, project)` from explicit args or Gerrit change detail."""
        resolved_ps = int(patchset or 0)
        resolved_proj = (project or "").strip()
        if resolved_ps > 0 and resolved_proj:
            return resolved_ps, resolved_proj
        detail = self.client.get_change_detail(cl_id, include_files=False)
        if resolved_ps <= 0:
            resolved_ps = int(detail.get("current_revision_number", 1) or 1)
        if not resolved_proj:
            resolved_proj = str(detail.get("project") or "")
        return max(1, resolved_ps), resolved_proj

    def get_presubmit_targets(
        self,
        cl_number: str | int,
        patchset: int | None = None,
        project: str = "",
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """Fetches TreeHugger build/test targets for `(cl_number, patchset)` with TTL caching."""
        cl_id = parse_cl_identifier(str(cl_number), allow_head=False, strict=True)
        if not cl_id.isdigit():
            raise ValueError(
                f"Cannot query presubmit targets for '{cl_number}': expected a numeric Gerrit CL ID "
                "(e.g. '43234462' or 'ag/43234462')."
            )
        resolved_ps, resolved_proj = self._resolve_change_patchset_and_project(
            cl_id, patchset, project
        )
        cache_key = (cl_id, resolved_ps)
        now_mono = time.monotonic()
        if not force_refresh:
            with self._session_lock:
                cached_entry = self._presubmit_targets_cache.get(cache_key)
            if cached_entry is not None:
                cached_at, payload = cached_entry
                ttl = (
                    COMPLETED_TARGETS_CACHE_TTL_SEC
                    if payload.get("run_status") in ("passed", "failed", "warning")
                    else ACTIVE_TARGETS_CACHE_TTL_SEC
                )
                if now_mono - cached_at < ttl:
                    return payload

        payload = query_presubmit_targets_via_stubby(
            cl_id=cl_id,
            patchset=resolved_ps,
            gerrit_host=self.host,
            project=resolved_proj,
        )
        with self._session_lock:
            voted_at = self._session_presubmit_voted_at.get(int(cl_id), 0.0)
            existing = self._presubmit_targets_cache.get(cache_key)
            if now_mono >= voted_at and (existing is None or existing[0] <= now_mono):
                self._presubmit_targets_cache[cache_key] = (time.monotonic(), payload)
        return payload

    def get_swarm_statuses(self, cl_numbers: list[str | int]) -> dict[str, dict[str, Any]]:
        """Reads live or completed Review Swarm status objects from disk for `cl_numbers`."""
        now_dt = datetime.now(timezone.utc)
        statuses: dict[str, dict[str, Any]] = {}
        for raw_cl in cl_numbers:
            cleaned = str(raw_cl).strip()
            if not cleaned:
                continue
            status_obj = read_cl_swarm_status(cleaned, now_dt=now_dt)
            if status_obj is not None:
                statuses[cleaned] = status_obj
        return statuses


    def run_harness_action(self, cl_number: str | int, action: str) -> dict[str, Any]:
        """Executes a 1-click Harness capability (`review-swarm` or `address-review`) on a CL."""
        cl_id = parse_cl_identifier(str(cl_number), allow_head=False)
        cli_main = Path(__file__).resolve().parents[3] / "__main__.py"
        if action == "review-swarm":
            cmd = [sys.executable, str(cli_main), "--json", "harness", "review-swarm", "--cl", cl_id]
        elif action == "address-review":
            cmd = [sys.executable, str(cli_main), "--json", "gerrit", "resume", cl_id]
        else:
            raise ValueError(
                f"Unsupported harness action '{action}' (expected 'review-swarm' or 'address-review')."
            )
        res = SubprocessRunner().run(
            cmd,
            check=False,
            timeout_sec=60,
        )
        raw_out = (res.stdout or "").strip()
        parsed: Any = raw_out
        if raw_out:
            try:
                parsed = json.loads(raw_out)
            except json.JSONDecodeError:
                parsed = {"stdout": raw_out}
        return {
            "status": "ok" if res.returncode == 0 else "error",
            "action": action,
            "cl": cl_id,
            "exit_code": res.returncode,
            "result": parsed,
            "swarm_status": read_cl_swarm_status(cl_id),
            "stderr": (res.stderr or "").strip(),
        }


    def get_sidecar_update_status(self, *, force_fetch: bool = False) -> dict[str, Any]:
        """Returns whether newer Gerrit changes exist in `hardware/google/aemu` vs installed sidecar."""
        return self.sidecar_updater.get_update_status(
            force_fetch=force_fetch,
            ui_version=get_gerrit_ui_template_version(),
        )

    def perform_sidecar_update(self, *, force_discard_local: bool = False) -> dict[str, Any]:
        """Pulls latest `hardware/google/aemu` Gerrit changes and reinstalls CLI & sidecar."""
        return self.sidecar_updater.perform_update(
            force_discard_local=force_discard_local,
            ui_version_fn=get_gerrit_ui_template_version,
        )


ReviewQueueService = GerritQueueService

