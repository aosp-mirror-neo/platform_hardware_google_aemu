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
"""`emu-dev-cli formal check-state-scan`: `/state-scan` census validator."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from commands.formal.anchor_parse import add_git_repo_flags
from commands.formal.common import (
    ProviderFactory,
    read_bounded_text_file,
    resolve_commit_ref,
    resolve_provider,
)
from core.command import Command, CommandResult
from core.context import ExecutionContext
from core.errors import FormalGateError, UsageError
from lib.commit_file_provider import CommitFileProvider, WORKING_TREE_REF
from lib.formal.state_scan import (
    DEFAULT_MAX_SUBSYSTEMS,
    DEFAULT_MIN_SUBSYSTEMS,
    StateScanValidationResult,
    StateScanValidator,
)


def _detect_report_format(path: Path, text: str, explicit: str) -> str:
    if explicit in ("json", "markdown"):
        return explicit
    suffix = path.suffix.lower()
    if suffix == ".json":
        return "json"
    if suffix in (".md", ".markdown"):
        return "markdown"
    stripped = text.lstrip()
    return "json" if stripped.startswith("{") else "markdown"


def _render_state_scan_table(res: StateScanValidationResult) -> str:
    totals = res.confirmed_totals
    if res.passed:
        return "\n".join([
            "| Status | Format | Packages | Entries | Anchors | P0 | P1 | P2 | Total |",
            "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
            f"| PASS | {res.source_format} | {len(res.checked_packages)} | "
            f"{len(res.checked_entries)} | {res.verified_anchors} | "
            f"{totals['P0']} | {totals['P1']} | {totals['P2']} | {totals['total']} |",
        ])
    rows = [
        "| Severity | Code | File | Message |",
        "| :--- | :--- | :--- | :--- |",
    ]
    for v in res.violations[:25]:
        fp = f"`{v.file_path}`" if v.file_path else "-"
        rows.append(f"| {v.severity.upper()} | {v.code} | {fp} | {v.message} |")
    return "\n".join(rows)


class FormalCheckStateScanCommand(Command[argparse.Namespace, dict[str, Any]]):
    """Validates a JSON or Markdown `/state-scan` census report."""

    name = "check-state-scan"
    help_text = "Validate a /state-scan state-reduction census report"
    description = (
        "Parse and validate a /state-scan JSON or Markdown report using "
        "StateScanValidator, checking package parity, totals, anchors, and "
        "optional live Git blob or worktree symbol tokens.")

    def __init__(
        self,
        *,
        provider_factory: ProviderFactory | None = None,
    ) -> None:
        self._provider_factory = provider_factory

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--report",
            required=True,
            help="Path to the /state-scan JSON or Markdown report file",
        )
        parser.add_argument(
            "--format",
            dest="report_format",
            choices=("auto", "json", "markdown"),
            default="auto",
            help=
            "Report format override: auto, json, or markdown (default: auto)",
        )
        add_git_repo_flags(
            parser,
            repo_default=None,
            commit_default=None,
            repo_help=
            "Optional Git repository for live anchor/checksum verification",
            commit_help="Git commit SHA or ref when --repo is specified",
            worktree_help="Verify anchors against the live working tree in --repo",
            base_ref_help="Base Git ref for --worktree pre-image checks (default: HEAD)",
        )
        parser.add_argument(
            "--min-subsystems",
            type=int,
            default=DEFAULT_MIN_SUBSYSTEMS,
            help=
            f"Minimum package/subsystem count (default: {DEFAULT_MIN_SUBSYSTEMS})",
        )
        parser.add_argument(
            "--max-subsystems",
            type=int,
            default=DEFAULT_MAX_SUBSYSTEMS,
            help=
            f"Maximum package/subsystem count (default: {DEFAULT_MAX_SUBSYSTEMS})",
        )
        parser.add_argument(
            "--no-verify-symbol-tokens",
            action="store_true",
            default=False,
            help="Skip checking that symbol tokens appear inside blob spans",
        )
        parser.add_argument(
            "--require-anchor-text-source",
            action="store_true",
            default=False,
            help="Fail if anchor source blobs are not supplied or resolvable",
        )
        parser.add_argument(
            "--allow-unverified-checksum",
            action="store_true",
            default=False,
            help="Warn rather than fail when span SHA-256 checksum is skipped",
        )
        parser.add_argument(
            "--no-require-entry-anchors",
            action="store_true",
            default=False,
            help="Allow scan entries without inline line-range anchors",
        )
        parser.add_argument(
            "--no-require-excluded-parity",
            action="store_true",
            default=False,
            help="Skip package count parity check for excluded findings",
        )
        parser.add_argument(
            "--require-monotonic-reduction",
            action="store_true",
            default=False,
            help="Require declared reduction counts to remain non-increasing",
        )
        parser.add_argument(
            "--allow-nested-package-paths",
            action="store_true",
            default=False,
            help="Permit nested package directories in the same scan report",
        )
        parser.add_argument(
            "--reject-duplicate-entry-anchors",
            action="store_true",
            default=False,
            help="Fail if two findings cite overlapping identical anchors",
        )
        parser.add_argument(
            "--no-backtick-hygiene",
            action="store_true",
            default=False,
            help="Disable Markdown backtick hygiene checks",
        )
        parser.add_argument(
            "--require-radar-chart",
            action="store_true",
            default=False,
            help="Require a valid radar-beta chart matching subsystem totals",
        )
        parser.add_argument(
            "--require-contract-sections",
            action="store_true",
            default=False,
            help="Require all Markdown /state-scan contract sections",
        )
        parser.add_argument(
            "--require-slopchart",
            action="store_true",
            default=False,
            help="Require a valid SlopChart artifact link",
        )

    def execute(
        self,
        args: argparse.Namespace,
        ctx: ExecutionContext,
    ) -> CommandResult[dict[str, Any]]:
        if args.worktree and not args.repo:
            raise UsageError(
                "--worktree requires --repo to be specified.",
                remediation="Pass `--repo <path>` alongside `--worktree`.",
            )
        if args.commit and not args.repo:
            raise UsageError(
                "--commit requires --repo to be specified.",
                remediation="Pass `--repo <path>` alongside `--commit`.",
            )
        path, text = read_bounded_text_file(args.report,
                                            label="state-scan report")
        fmt = _detect_report_format(path, text, str(args.report_format))
        try:
            validator = StateScanValidator(
                min_subsystems=int(args.min_subsystems),
                max_subsystems=int(args.max_subsystems),
                verify_symbol_tokens=not bool(args.no_verify_symbol_tokens),
                require_anchor_text_source=bool(
                    args.require_anchor_text_source),
                fail_on_unverified_checksum=not bool(
                    args.allow_unverified_checksum),
                require_entry_anchors=not bool(args.no_require_entry_anchors),
                require_excluded_entry_parity=not bool(
                    args.no_require_excluded_parity),
                require_monotonic_reduction=bool(
                    args.require_monotonic_reduction),
                allow_nested_package_paths=bool(
                    args.allow_nested_package_paths),
                reject_duplicate_entry_anchors=bool(
                    args.reject_duplicate_entry_anchors),
                check_backtick_hygiene=not bool(args.no_backtick_hygiene),
                require_radar_chart=bool(args.require_radar_chart),
                require_contract_sections=bool(args.require_contract_sections),
                require_slopchart=bool(args.require_slopchart),
            )
        except ValueError as exc:
            raise UsageError(
                f"Invalid state-scan validator option: {exc}",
                remediation=
                "Check --min-subsystems and --max-subsystems bounds.",
                cause=exc,
            ) from exc
        provider: CommitFileProvider | None = None
        commit_sha: str | None = args.commit
        if args.repo:
            provider = resolve_provider(
                args.repo,
                ctx,
                worktree=bool(args.worktree),
                base_ref=args.base_ref,
                provider_factory=self._provider_factory,
            )
            if args.worktree:
                commit_sha = WORKING_TREE_REF
            elif args.commit:
                commit_sha = resolve_commit_ref(provider, args.commit)
            elif fmt == "markdown":
                commit_sha = resolve_commit_ref(provider, "HEAD")
            else:
                commit_sha = None
        try:
            if fmt == "json":
                result = validator.validate_json(text,
                                                 commit_provider=provider,
                                                 commit_sha=commit_sha)
            else:
                result = validator.validate_markdown(text,
                                                     commit_provider=provider,
                                                     commit_sha=commit_sha)
        except FormalGateError as exc:
            if exc.error_code != "MISSING_COMMIT_SHA":
                raise
            raise UsageError(
                f"JSON report {path.name} records no commit_sha to verify "
                "--repo anchors against.",
                remediation=("Pass `--commit <ref>` or `--worktree`, or set "
                             "`commit_sha` in the JSON report."),
                cause=exc,
            ) from exc
        payload = {
            **result.to_dict(),
            "report_path": str(path),
            "detected_format": fmt,
        }
        table = _render_state_scan_table(result)
        if not result.passed:
            return CommandResult.failure(
                f"State-scan check failed with {len(result.errors)} error(s) "
                f"({path.name})",
                data=payload,
                action="formal check-state-scan",
                markdown_table=table,
            )
        return CommandResult.success(
            payload,
            action="formal check-state-scan",
            summary=(f"State-scan check passed ({len(result.checked_packages)} "
                     f"pkg(s), {len(result.checked_entries)} entry(s), "
                     f"{result.verified_anchors} verified anchor(s))"),
            markdown_table=table,
        )
