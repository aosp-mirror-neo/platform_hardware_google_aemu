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
"""Command-line path and option extraction helpers for harness guardrails."""

from __future__ import annotations

from collections.abc import Sequence
import os
from pathlib import Path
import re
import shlex
from typing import Optional

from commands.harness.constants import (
    GIT_C_FLAG_PATTERN,
    REPO_DIR_CD_PATTERN,
    REPO_FLAG_PATTERN,
    REPO_UPLOAD_BRANCH_FLAG_PATTERN,
    REPO_UPLOAD_TAIL_PATTERN,
    REPO_UPLOAD_VALUE_FLAGS,
)
from commands.harness.review_swarm import resolve_git_repo_dir
from core.shell_segments import iter_normalized_shell_segments


def first_regex_group(match: Optional[re.Match[str]]) -> Optional[str]:
    """Returns the first non-empty captured group from a regex match."""
    if not match:
        return None
    for group_val in match.groups():
        if group_val:
            return group_val
    return None


def try_resolve_relative_path(raw_path: str, base_dir: Path) -> Optional[Path]:
    """Resolves `raw_path` relative to `base_dir`, or `None` on invalid path.

    Never invokes `.expanduser()` so already-lexed literal operands starting
    with `~` remain anchored under `base_dir`, matching `git(1)` / `repo(1)`.
    """
    if not raw_path or "\x00" in raw_path:
        return None
    try:
        candidate = Path(raw_path)
        target = (candidate if candidate.is_absolute() else
                  (base_dir / candidate))
        return target.resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return None


def _try_existing_dir(raw_path: str, base_dir: Path) -> Optional[Path]:
    resolved = try_resolve_relative_path(raw_path, base_dir)
    if resolved is None:
        return None
    try:
        return resolved if resolved.is_dir() else None
    except (OSError, RuntimeError, ValueError):
        return None


def _extract_repo_upload_positional_dir(
    command: str,
    base_dir: Path,
) -> Optional[Path]:
    """Extracts positional `<project>` dir from `repo [...] upload [opts]`."""
    for seg in iter_normalized_shell_segments(command,
                                              initial_cwd=str(base_dir)):
        pr = seg.parsed_repo
        if pr is None or pr.subcommand != "upload" or not pr.projects:
            continue
        for proj in pr.projects:
            found = _try_existing_dir(proj, base_dir)
            if found is not None:
                return found
    tail_match = REPO_UPLOAD_TAIL_PATTERN.search(command)
    if not tail_match:
        return None
    try:
        tokens = [
            tok.strip("\"'")
            for tok in shlex.split(tail_match.group(1), posix=(os.name != "nt"))
        ]
    except ValueError:
        tokens = tail_match.group(1).split()
    skip_next = False
    for tok in tokens:
        if skip_next:
            skip_next = False
            continue
        if tok in REPO_UPLOAD_VALUE_FLAGS:
            skip_next = True
            continue
        if tok.startswith("-"):
            continue
        found = _try_existing_dir(tok, base_dir)
        if found is not None:
            return found
    return None


def resolve_command_cwd(
    command: str,
    git_c_text: str = "",
    default_cwd: Optional[Path] = None,
) -> Path:
    """Returns cwd after a leading `cd <dir>` and `git -C <dir>`."""
    try:
        base_dir = (default_cwd or Path.cwd()).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        base_dir = default_cwd or Path(".")
    for raw_dir in (
            first_regex_group(REPO_DIR_CD_PATTERN.search(command)),
            first_regex_group(GIT_C_FLAG_PATTERN.search(git_c_text)),
    ):
        if not raw_dir:
            continue
        candidate = try_resolve_relative_path(raw_dir, base_dir)
        if candidate is not None:
            base_dir = candidate
    return base_dir


def resolve_command_repo_dir(
    command: str,
    default_cwd: Optional[Path] = None,
) -> Path:
    """Resolves the Git repo targeted by a `git commit` or upload command."""
    branch_hint = first_regex_group(
        REPO_UPLOAD_BRANCH_FLAG_PATTERN.search(command))
    current_base = resolve_command_cwd(command, default_cwd=default_cwd)
    for pattern in (REPO_FLAG_PATTERN, GIT_C_FLAG_PATTERN):
        raw_dir = first_regex_group(pattern.search(command))
        if not raw_dir:
            continue
        candidate = try_resolve_relative_path(raw_dir, current_base)
        if candidate is not None:
            return resolve_git_repo_dir(repo_dir=candidate,
                                        branch_hint=branch_hint)
    positional_dir = _extract_repo_upload_positional_dir(command, current_base)
    return resolve_git_repo_dir(
        repo_dir=positional_dir or current_base,
        branch_hint=branch_hint,
    )


def extract_emu_repo_arg(args: Sequence[str]) -> Optional[str]:
    """Extracts the last `--repo` / `--repo-dir` value before `--`."""
    found: Optional[str] = None
    idx = 0
    while idx < len(args):
        tok = args[idx]
        if tok == "--":
            break
        if tok in ("--repo", "--repo-dir"):
            if idx + 1 < len(args):
                found = args[idx + 1]
                idx += 2
                continue
            return ""
        if tok.startswith(("--repo=", "--repo-dir=")):
            found = tok.split("=", 1)[1]
        idx += 1
    return found


def extract_emu_push_options(args: Sequence[str]) -> list[str]:
    """Collects `-o`/`--push-option`/`--label`/`-l` on `emu-dev-cli upload`."""
    opts: list[str] = []
    idx = 0
    while idx < len(args):
        tok = args[idx]
        if tok in ("-o", "--push-option") and idx + 1 < len(args):
            opts.append(args[idx + 1])
            idx += 2
        elif tok.startswith("--push-option="):
            opts.append(tok.split("=", 1)[1])
            idx += 1
        elif tok.startswith("-o") and len(tok) > 2:
            opts.append(tok[2:])
            idx += 1
        elif tok in ("-l", "--label") and idx + 1 < len(args):
            opts.append(f"label={args[idx + 1]}")
            idx += 2
        elif tok.startswith("--label="):
            opts.append(f"label={tok.split('=', 1)[1]}")
            idx += 1
        elif tok.startswith("-l") and len(tok) > 2:
            opts.append(f"label={tok[2:]}")
            idx += 1
        else:
            idx += 1
    return opts


__all__ = [
    "extract_emu_push_options",
    "extract_emu_repo_arg",
    "first_regex_group",
    "resolve_command_cwd",
    "resolve_command_repo_dir",
    "try_resolve_relative_path",
]
