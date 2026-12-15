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
"""Argument parser construction for `workflows.common.git_commit.verifier_cli`."""

from __future__ import annotations

import argparse

from lib.commit_dialect_inputs import format_dialect_names

__all__ = ["build_arg_parser"]


def build_arg_parser() -> argparse.ArgumentParser:
    """Constructs the unified argument parser for `verifier_cli.py`."""
    parser = argparse.ArgumentParser(
        description=(
            "Unified commit workflow verifier CLI with composable strategies."
        )
    )
    parser.add_argument(
        "--mode",
        choices=(
            "check",
            "get-base-commit",
            "setup-msg-files",
            "verify-proposed-msg",
            "verify-commit",
            "verify-amend",
        ),
        default="check",
        help="Verification lifecycle mode to execute (default: check).",
    )
    parser.add_argument(
        "--check",
        dest="checks",
        action="append",
        default=[],
        help=(
            "Verification strategy to run (repeatable or comma-separated): "
            "clean_tree, change_id_present, footer_valid."
        ),
    )
    parser.add_argument(
        "positional",
        nargs="*",
        help=(
            "Mode-specific positional arguments (file paths, base_commit, "
            "or original_change_id)."
        ),
    )
    parser.add_argument(
        "--cwd",
        default=None,
        help="Working directory for git operations.",
    )
    parser.add_argument(
        "--commit",
        default="HEAD",
        help="Target commit reference (default: HEAD).",
    )
    parser.add_argument(
        "--current-file",
        default="",
        help="Path to current commit message file to extract Change-Id from.",
    )
    parser.add_argument(
        "--proposed-file",
        default="",
        help=(
            "Path to verified proposed commit message file to match against "
            "Git commit."
        ),
    )
    parser.add_argument(
        "--base-commit-file",
        default="",
        help=(
            "Path to file containing resolved base commit hash before "
            "amendment."
        ),
    )
    parser.add_argument(
        "--msg",
        default="",
        help="Direct commit message content to verify (for unit testing).",
    )
    parser.add_argument(
        "--msg-file",
        default="",
        help="Path to file containing commit message to verify (for testing).",
    )
    parser.add_argument(
        "--expected-change-id",
        default="NONE",
        help="Expected Gerrit Change-Id footer value.",
    )
    parser.add_argument(
        "--dialect",
        default=None,
        help=(
            f"Explicit commit-message dialect override "
            f"({format_dialect_names()})."
        ),
    )
    parser.add_argument(
        "--project-name",
        default=None,
        help=(
            "Explicit Gerrit project name or remote URL for dialect "
            "resolution."
        ),
    )
    parser.add_argument(
        "--rel-path",
        default=None,
        help=(
            "Optional superproject-relative repository path for dialect "
            "resolution."
        ),
    )
    parser.add_argument(
        "--include-untracked",
        action="store_true",
        help="Include untracked files when running --check=clean_tree.",
    )
    return parser
