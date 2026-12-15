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
"""Queue-file staging and publishing helpers for `gerrit reply`."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from lib.gerrit_api import GerritClient, GerritReplyInput
from lib.path_utils import atomic_write_text


def build_direct_reply(
    client: GerritClient,
    ident: str,
    comment_id: str,
    *,
    message: str,
    resolve: bool,
) -> GerritReplyInput | None:
    """Finds `comment_id` in CL threads and constructs a `GerritReplyInput`."""
    for thread in client.get_comment_threads(ident, include_resolved=True):
        if comment_id in (thread.root_id, thread.leaf_id):
            return GerritReplyInput(
                comment_id=thread.leaf_id,
                file_path=thread.file_path,
                line=thread.line,
                patch_set=thread.patch_set,
                message=message or "Done.",
                resolve=resolve,
            )
    return None


def _collect_pending_replies(
    cl_entry: dict[str, Any],
) -> tuple[list[GerritReplyInput], list[dict[str, Any]]]:
    """Collects unpublished replies and their source thread dicts for one CL entry."""
    replies: list[GerritReplyInput] = []
    published_threads: list[dict[str, Any]] = []
    for thread in cl_entry.get("unresolved_threads") or []:
        if thread.get("published"):
            continue
        msg = (thread.get("staged_reply") or "").strip() or "Done."
        comment_id = str(
            thread.get("leaf_id") or thread.get("root_id") or ""
        ).strip()
        if not comment_id:
            continue
        replies.append(
            GerritReplyInput(
                comment_id=comment_id,
                file_path=str(thread.get("file_path", "")),
                line=int(thread.get("line") or 0),
                patch_set=int(thread.get("patch_set") or 1),
                message=msg,
                resolve=bool(thread.get("resolve", True)),
            )
        )
        published_threads.append(thread)
    return replies, published_threads


def publish_replies_from_queue(
    q_path: Path,
    client: GerritClient,
    *,
    top_message: str | None = None,
) -> int:
    """Publishes unpublished staged replies from `q_path` and marks them sent."""
    q_data: dict[str, Any] = json.loads(q_path.read_text(encoding="utf-8"))
    published_total = 0
    try:
        for cl_entry in q_data.get("cls") or []:
            cl_num = (
                str(cl_entry.get("cl_number") or "").strip()
                or str(cl_entry.get("change_id") or "").strip()
            )
            if not cl_num:
                continue
            replies, published_threads = _collect_pending_replies(cl_entry)
            if not replies:
                continue
            client.post_review_replies(
                cl_num,
                replies,
                top_message=top_message,
            )
            for thread in published_threads:
                thread["published"] = True
            published_total += len(replies)
    finally:
        if published_total > 0:
            atomic_write_text(q_path, json.dumps(q_data, indent=2))
    return published_total


def stage_reply_in_queue(
    q_path: Path,
    ident: str,
    *,
    comment_id: str,
    message: str,
    resolve: bool,
) -> bool:
    """Stages a review reply in `q_path`; returns True if a thread matched."""
    q_data: dict[str, Any] = json.loads(q_path.read_text(encoding="utf-8"))
    matched = False
    for cl_entry in q_data.get("cls") or []:
        cl_val = cl_entry.get("cl_number")
        cid_val = cl_entry.get("change_id")
        if (
            (cl_val is None or str(cl_val).strip() != ident)
            and (cid_val is None or str(cid_val).strip() != ident)
        ):
            continue
        for thread in cl_entry.get("unresolved_threads") or []:
            if comment_id in (thread.get("root_id"), thread.get("leaf_id")):
                thread["staged_reply"] = message
                thread["resolve"] = resolve
                matched = True
    if matched:
        atomic_write_text(q_path, json.dumps(q_data, indent=2))
    return matched
