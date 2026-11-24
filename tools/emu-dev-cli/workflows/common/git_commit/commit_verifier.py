#!/usr/bin/env python3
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

"""Shared Commit Verification Library for emu-dev-cli Workflows.

Provides commit message parsing, Gerrit format validation, forbidden tag detection,
and Git repository inspection helpers for `create-commit` and `amend-commit`.
"""

from __future__ import annotations

import logging
import os
from typing import List, Optional

from core.git import GitService, ProdGitService
from lib.commit_dialect_inputs import resolve_dialect_input
from lib.commit_dialects import (
    ALLOWED_SEMANTIC_TYPES as ALLOWED_COMMIT_TYPES,
    CHANGE_ID_LINE_PATTERN as CHANGE_ID_LINE_PATTERN,
    CHANGE_ID_PATTERN as CHANGE_ID_PATTERN,
    CommitDialect,
    DialectSpec,
    SEMANTIC_SUBJECT_PATTERN as SEMANTIC_SUBJECT_PATTERN,
    extract_all_change_ids as extract_all_change_ids,
    extract_change_id as extract_change_id,
    validate_commit_message as _validate_dialect_commit_message,
    validate_commit_message_file as _validate_dialect_commit_message_file,
)

__all__ = [
    "ALLOWED_COMMIT_TYPES",
    "CHANGE_ID_LINE_PATTERN",
    "CHANGE_ID_PATTERN",
    "SEMANTIC_SUBJECT_PATTERN",
    "extract_all_change_ids",
    "extract_change_id",
    "find_commit_by_change_id",
    "get_commit_message",
    "get_commit_parents",
    "get_head_commit_hash",
    "is_ancestor_commit",
    "messages_match",
    "resolve_commit_hash",
    "validate_commit_message",
    "validate_commit_message_file",
]

_DEFAULT_GIT_TIMEOUT_SECS = 30


def validate_commit_message(
    msg: str,
    expected_change_id: Optional[str] = None,
    *,
    dialect: CommitDialect | DialectSpec | str | None = None,
    repo_root: os.PathLike[str] | str | None = None,
    project_name: Optional[str] = None,
    rel_path: Optional[str] = None,
    require_change_id: bool = False,
) -> List[str]:
    """Validates `msg` against the resolved Gerrit commit-message dialect.

    Resolves dialect precedence as: explicit `dialect` (blank/whitespace treated
    as unset), `project_name`, `rel_path`, `repo_root`, then the default fallback
    dialect. Returns a list of blocking error strings.

    Raises:
        TypeError: If `dialect` is a non-`None` unsupported type.
        ValueError: If `dialect` is unknown or a consulted `repo_root` cannot
            be expanded or resolved.
    """
    spec, _ = resolve_dialect_input(
        dialect,
        repo_root=repo_root,
        project_name=project_name,
        rel_path=rel_path,
    )
    return _validate_dialect_commit_message(
        msg,
        dialect=spec,
        expected_change_id=expected_change_id,
        require_change_id=require_change_id,
    )


def validate_commit_message_file(
    filepath: os.PathLike[str] | str,
    expected_change_id: Optional[str] = None,
    *,
    dialect: CommitDialect | DialectSpec | str | None = None,
    repo_root: os.PathLike[str] | str | None = None,
    project_name: Optional[str] = None,
    rel_path: Optional[str] = None,
    require_change_id: bool = False,
) -> List[str]:
    """Reads a commit message file and validates it against the resolved dialect.

    Uses the same dialect precedence and blank-string fallback rules as
    `validate_commit_message`. Returns error strings for missing, unreadable,
    empty, or invalid commit message files.

    Raises:
        TypeError: If `dialect` is a non-`None` unsupported type.
        ValueError: If `dialect` is unknown or a consulted `repo_root` cannot
            be expanded or resolved.
    """
    spec, _ = resolve_dialect_input(
        dialect,
        repo_root=repo_root,
        project_name=project_name,
        rel_path=rel_path,
    )
    return _validate_dialect_commit_message_file(
        filepath,
        dialect=spec,
        expected_change_id=expected_change_id,
        require_change_id=require_change_id,
    )


def messages_match(
    git_msg: str,
    proposed_msg: str,
    allow_added_change_id: bool = True,
) -> bool:
    """Checks if a commit message in Git matches the proposed message content.

    If allow_added_change_id is True, matches if the only difference is an automatically
    generated Gerrit Change-Id added by a Git commit-msg hook.
    """
    clean_git = git_msg.strip()
    clean_proposed = proposed_msg.strip()
    if clean_git == clean_proposed:
        return True

    if allow_added_change_id:
        # Strip trailing Change-Id from git_msg if proposed_msg did not have one
        proposed_has_change_id = bool(extract_all_change_ids(clean_proposed))
        if not proposed_has_change_id:
            # Remove any trailing Change-Id: I... from clean_git
            git_without_change_id = CHANGE_ID_PATTERN.sub("", clean_git).strip()
            if git_without_change_id == clean_proposed:
                return True

    return False


def _git(git_service: Optional[GitService] = None) -> GitService:
    return git_service or ProdGitService()


def get_head_commit_hash(
    cwd: Optional[str] = None, *, git_service: Optional[GitService] = None
) -> str:
    """Returns the current HEAD commit hash, or 'EMPTY' if repository has no commits."""
    try:
        sha = _git(git_service).head_sha(cwd=cwd, check=True)
        return sha or "EMPTY"
    except Exception:
        return "EMPTY"


def get_commit_message(
    commit_ref: str = "HEAD",
    cwd: Optional[str] = None,
    *,
    git_service: Optional[GitService] = None,
) -> str:
    """Returns the full commit message for the specified commit reference."""
    res = _git(git_service).run_git(
        ["log", "-1", "--format=%B", commit_ref],
        cwd=cwd,
        check=True,
        timeout_sec=float(_DEFAULT_GIT_TIMEOUT_SECS),
    )
    return res.stdout.strip()


def get_commit_parents(
    commit_ref: str = "HEAD",
    cwd: Optional[str] = None,
    *,
    git_service: Optional[GitService] = None,
) -> List[str]:
    """Returns a list of parent commit hashes for the specified commit reference."""
    try:
        res = _git(git_service).run_git(
            ["log", "-1", "--format=%P", commit_ref],
            cwd=cwd,
            check=True,
            timeout_sec=float(_DEFAULT_GIT_TIMEOUT_SECS),
        )
        output = res.stdout.strip()
        return output.split() if output else []
    except Exception:
        return []


def resolve_commit_hash(
    commit_ref: str = "HEAD",
    cwd: Optional[str] = None,
    *,
    git_service: Optional[GitService] = None,
) -> str:
    """Resolves a commit reference (hash, branch, tag, rev) to its 40-character SHA hash.

    Returns 'EMPTY' if the repository or commit cannot be resolved.
    """
    try:
        res = _git(git_service).run_git(
            ["rev-parse", "--verify", f"{commit_ref}^{{commit}}"],
            cwd=cwd,
            check=True,
            timeout_sec=float(_DEFAULT_GIT_TIMEOUT_SECS),
        )
        return res.stdout.strip()
    except Exception:
        return "EMPTY"


def find_commit_by_change_id(
    change_id: str,
    cwd: Optional[str] = None,
    *,
    git_service: Optional[GitService] = None,
) -> Optional[str]:
    """Finds the commit hash containing the specified Change-Id in HEAD history or all refs."""
    if not change_id or change_id == "NONE":
        return None
    git = _git(git_service)
    for rev_scope in ("HEAD", "--all"):
        try:
            res = git.run_git(
                [
                    "log",
                    "-1",
                    f"--grep=^Change-Id: {change_id}",
                    "--format=%H",
                    rev_scope,
                ],
                cwd=cwd,
                check=True,
                timeout_sec=float(_DEFAULT_GIT_TIMEOUT_SECS),
            )
            commit_hash = res.stdout.strip()
            if commit_hash:
                return commit_hash
        except Exception as exc:
            logging.getLogger(__name__).debug(
                "Ignored error in find_commit_by_change_id (%s): %s",
                rev_scope,
                exc,
            )
    return None


def is_ancestor_commit(
    ancestor: str,
    descendant: str,
    cwd: Optional[str] = None,
    *,
    git_service: Optional[GitService] = None,
) -> bool:
    """Returns True if 'ancestor' is an ancestor of 'descendant' in the Git commit graph."""
    if not ancestor or not descendant or ancestor == descendant:
        return False
    try:
        return _git(git_service).is_ancestor(ancestor, descendant, cwd=cwd)
    except Exception:
        return False
