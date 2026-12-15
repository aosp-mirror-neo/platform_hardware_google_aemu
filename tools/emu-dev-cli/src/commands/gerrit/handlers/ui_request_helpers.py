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
"""Pure HTTP request/query parsing helpers for Gerrit UI handlers."""

from __future__ import annotations

import re
from typing import Any

from core.web.router import WebRequest

MAX_SWARM_REVISION_QUERY_ENTRIES: int = 100
_CL_ID_QUERY_RE: re.Pattern[str] = re.compile(r"^\d{1,16}$", re.ASCII)
_REV_HEX_QUERY_RE: re.Pattern[str] = re.compile(
    r"^[0-9a-fA-F]{7,64}$", re.ASCII
)

OPTIONAL_VOTE_LABEL_KEYS: tuple[str, ...] = (
    "verified",
    "presubmit_verified",
    "performance",
    "lint",
    "bypass_presubmit",
    "api_review",
    "owners_override",
    "rubber_stamp",
    "commit_queue",
    "open_source_licensing",
    "trust",
)
NON_CR_VOTE_LABEL_KEYS: frozenset[str] = frozenset(
    (*OPTIONAL_VOTE_LABEL_KEYS, "autosubmit", "presubmit_ready")
)


def parse_swarm_revisions_query(raw_revs: str) -> dict[str, str]:
    """Parses bounded `?revs=cl:rev,...` entries with strict hex validation.

    Rejects empty pairs, non-numeric CL keys, underscores/traversal slugs,
    and non-hex revisions so untrusted query strings cannot redirect swarm
    directory lookups across CLs. Accepted revisions are normalized to
    lowercase so case-sensitive `<cl>_<rev>` directory lookups match canonical
    Gerrit SHA directories on Linux.
    """
    parsed: dict[str, str] = {}
    if not raw_revs:
        return parsed
    for raw_pair in raw_revs.split(","):
        if len(parsed) >= MAX_SWARM_REVISION_QUERY_ENTRIES:
            break
        pair = raw_pair.strip()
        if ":" not in pair:
            continue
        cl_part, rev_part = pair.split(":", 1)
        cl_key = cl_part.strip()
        rev_val = rev_part.strip()
        if (
            _CL_ID_QUERY_RE.fullmatch(cl_key)
            and _REV_HEX_QUERY_RE.fullmatch(rev_val)
        ):
            parsed[cl_key] = rev_val.lower()
    return parsed


def extract_optional_vote_labels(body: dict[str, Any]) -> dict[str, int | None]:
    """Coerces optional integer Gerrit label values from a `/api/gerrit/vote` payload."""
    return {
        k: (int(body[k]) if body.get(k) is not None else None)
        for k in OPTIONAL_VOTE_LABEL_KEYS
    }


def extract_extra_vote_labels(body: dict[str, Any]) -> dict[str, int]:
    """Coerces custom `labels` dictionary entries from a `/api/gerrit/vote` payload."""
    raw_labels = (
        dict(body.get("labels") or {})
        if isinstance(body.get("labels"), dict)
        else {}
    )
    extra_labels: dict[str, int] = {}
    for k, v in raw_labels.items():
        try:
            extra_labels[str(k)] = int(v)
        except (ValueError, TypeError):
            pass
    return extra_labels


def extract_code_question_kwargs(req: WebRequest) -> dict[str, Any]:
    """Extracts shared inline code question coordinates and metadata from `req`."""
    body = req.body
    default_line = int(body.get("line") or 1)
    kwargs: dict[str, Any] = {
        "cl_number": body.get("cl", ""),
        "file_path": str(body.get("file_path") or body.get("file") or ""),
        "start_line": int(body.get("start_line") or default_line),
        "end_line": int(body.get("end_line") or default_line),
        "code_snippet": str(body.get("code_snippet") or body.get("code") or ""),
        "question": str(body.get("question") or ""),
        "side": str(body.get("side") or "REVISION"),
        "conversation_id": req.body_opt_str("conversationId"),
        "project_id": req.body_opt_str("projectId"),
        "thread_id": req.body_opt_str("threadId"),
        "function_name": str(
            body.get("function_name") or body.get("functionName") or ""
        ).strip(),
    }
    viewer = str(body.get("viewer") or body.get("author") or "").strip()
    if viewer:
        kwargs["viewer_email"] = viewer
    return kwargs


def coerce_vote_flag(raw_val: Any) -> bool | int | None:
    """Coerces a vote flag (`autosubmit` / `presubmit_ready`) to `bool | int | None`."""
    if isinstance(raw_val, bool) or raw_val is None:
        return raw_val
    return int(raw_val)


__all__ = [
    "MAX_SWARM_REVISION_QUERY_ENTRIES",
    "NON_CR_VOTE_LABEL_KEYS",
    "OPTIONAL_VOTE_LABEL_KEYS",
    "coerce_vote_flag",
    "extract_code_question_kwargs",
    "extract_extra_vote_labels",
    "extract_optional_vote_labels",
    "parse_swarm_revisions_query",
]
