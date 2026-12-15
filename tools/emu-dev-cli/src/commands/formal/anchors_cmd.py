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
"""`emu-dev-cli formal verify-anchors`: `StateAnchorChecker` CLI command."""

from __future__ import annotations

import argparse
from typing import Any

from commands.formal.anchor_parse import add_git_repo_flags, load_anchor_bundle
from commands.formal.common import (
    ProviderFactory,
    parse_strict_json_file,
    read_bounded_text_file,
    resolve_commit_ref,
    resolve_provider,
    run_git_diff_unified,
)
from core.command import Command, CommandResult
from core.context import ExecutionContext
from core.errors import UsageError
from lib.commit_file_provider import WORKING_TREE_REF
from lib.formal.anchors import (
    AnchorCheckResult,
    FileCoverageDisposition,
    FileDiffLineSpans,
    ReceiptCoverageMap,
    StateAnchorChecker,
    normalize_relative_path,
    parse_unified_diff,
)
from lib.formal.receipt_store import (
    coverage_map_from_dict,
    disposition_from_dict,
)


def _serialize_anchor_result(res: AnchorCheckResult, *,
                             commit_ref: str) -> dict[str, Any]:
    return {
        "passed":
            res.passed,
        "commit_ref":
            commit_ref,
        "aggregate_mode":
            res.aggregate_mode,
        "checked_files":
            list(res.checked_files),
        "covered_hunks": {
            f"{fp}#{idx}": status
            for (fp, idx), status in sorted(res.covered_hunks.items())
        },
        "violation_count":
            len(res.violations),
        "violations": [{
            "code": v.code,
            "file_path": v.file_path,
            "hunk_index": v.hunk_index,
            "image_role": v.image_role,
            "symbol_name": v.symbol_name,
            "message": v.message,
            "remediation": v.remediation,
        } for v in res.violations],
    }


def _render_anchor_table(payload: dict[str, Any]) -> str:
    if not payload["violations"]:
        return "\n".join([
            "| Status | Checked Files | Covered Hunks | Aggregate Mode |",
            "| :--- | :--- | :--- | :--- |",
            f"| PASS | {len(payload['checked_files'])} | "
            f"{len(payload['covered_hunks'])} | {payload['aggregate_mode']} |",
        ])
    rows = [
        "| Code | File | Hunk | Message |",
        "| :--- | :--- | :--- | :--- |",
    ]
    for v in payload["violations"][:20]:
        hk = "-" if v["hunk_index"] is None else str(v["hunk_index"])
        rows.append(
            f"| {v['code']} | `{v['file_path']}` | {hk} | {v['message']} |")
    return "\n".join(rows)


class FormalVerifyAnchorsCommand(Command[argparse.Namespace, dict[str, Any]]):
    """Verifies coverage maps, dispositions, or inline anchors against Git blobs."""

    name = "verify-anchors"
    help_text = "Verify symbol anchors and stateful hunk coverage against Git blobs"
    description = (
        "Run StateAnchorChecker on a coverage-map JSON file, single "
        "FileCoverageDisposition JSON file, or inline --target-file + --anchor "
        "specifications against committed Git blobs or the live worktree.")

    def __init__(
        self,
        *,
        provider_factory: ProviderFactory | None = None,
    ) -> None:
        self._provider_factory = provider_factory

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        add_git_repo_flags(
            parser,
            repo_help="Path to target Git repository",
            commit_help="Git commit SHA or ref to inspect (default: HEAD)",
            worktree_help="Verify post-image blobs against the live working tree",
        )
        parser.add_argument(
            "--coverage-map",
            default=None,
            help="JSON file holding a ReceiptCoverageMap (file -> disposition)",
        )
        parser.add_argument(
            "--disposition-file",
            default=None,
            help="JSON file holding a single FileCoverageDisposition",
        )
        parser.add_argument(
            "--target-file",
            default=None,
            help="Inline mode: repo-relative path being anchored",
        )
        parser.add_argument(
            "--old-path",
            default=None,
            help="Original repo-relative path if the target file was renamed",
        )
        parser.add_argument(
            "--proof-mode",
            choices=("state_transition_proof", "equivalence_proof"),
            default="state_transition_proof",
            help=("Proof mode for inline anchor verification "
                  "(default: state_transition_proof)"),
        )
        parser.add_argument(
            "--anchors-file",
            default=None,
            help="JSON file holding anchors, stateful_hunks, and/or exemptions",
        )
        parser.add_argument(
            "--anchor",
            action="append",
            default=[],
            help=("Inline symbol anchor "
                  "([file:]symbol:start:end[:role[:formal]])"),
        )
        parser.add_argument(
            "--required-file",
            action="append",
            default=[],
            help=
            "Stateful repo-relative path required in coverage map (repeatable)",
        )
        parser.add_argument(
            "--diff-file",
            default=None,
            help="Unified diff file supplying authoritative hunk spans",
        )
        parser.add_argument(
            "--auto-diff",
            action="store_true",
            default=False,
            help=
            "Run `git diff -U0` in --repo to derive authoritative hunk spans",
        )
        parser.add_argument(
            "--require-full-line-coverage",
            action="store_true",
            default=False,
            help="Require every changed line inside a hunk to be covered",
        )
        parser.add_argument(
            "--no-enclosing-span",
            action="store_true",
            default=False,
            help="Disallow enclosing routine/type span coverage fallback",
        )
        parser.add_argument(
            "--no-verify-symbol-tokens",
            action="store_true",
            default=False,
            help="Skip checking that symbol_name appears inside blob line range",
        )
        parser.add_argument(
            "--forbid-degraded-boundary",
            action="store_true",
            default=False,
            help="Reject degraded_boundary dispositions as violations",
        )

    def _build_coverage_map(self,
                            args: argparse.Namespace) -> ReceiptCoverageMap:
        inline_source = bool(args.target_file or args.old_path or
                             args.anchors_file or args.anchor)
        sources = (args.coverage_map, args.disposition_file, inline_source)
        if sum(bool(source) for source in sources) > 1:
            raise UsageError(
                "Pass only one anchor source: --coverage-map, "
                "--disposition-file, or inline --target-file with "
                "--old-path/--anchors-file/--anchor.",
                remediation="Choose a single anchor input source.",
            )
        if args.coverage_map:
            raw = parse_strict_json_file(args.coverage_map,
                                         label="coverage-map")
            inner = raw.get("dispositions", raw) if (
                "dispositions" in raw and
                isinstance(raw["dispositions"], dict)) else raw
            try:
                return coverage_map_from_dict(inner)
            except ValueError as exc:
                raise UsageError(
                    f"Invalid coverage-map JSON: {exc}",
                    remediation=
                    "Supply a map of `{rel_path: FileCoverageDisposition}`.",
                    cause=exc,
                ) from exc
        if args.disposition_file:
            raw = parse_strict_json_file(args.disposition_file,
                                         label="disposition-file")
            try:
                disp = disposition_from_dict(raw)
            except ValueError as exc:
                raise UsageError(
                    f"Invalid disposition JSON: {exc}",
                    remediation="Fix the FileCoverageDisposition fields.",
                    cause=exc,
                ) from exc
            return ReceiptCoverageMap(dispositions={disp.file_path: disp})
        if not args.target_file:
            raise UsageError(
                "Supply --coverage-map, --disposition-file, or --target-file.",
                remediation=(
                    "Pass one anchor source such as `--target-file path "
                    "--anchor sym:1:10`."),
            )
        try:
            norm_rel = normalize_relative_path(args.target_file,
                                               label="target_file")
            norm_old = (normalize_relative_path(args.old_path, label="old_path")
                        if args.old_path else None)
        except ValueError as exc:
            raise UsageError(
                str(exc),
                remediation=("Pass normalized repo-relative POSIX paths for "
                             "--target-file and --old-path."),
                cause=exc,
            ) from exc
        anchors, hunks, exemptions = load_anchor_bundle(
            args.anchors_file,
            tuple(args.anchor or ()),
            default_file=norm_rel,
        )
        disp = FileCoverageDisposition(
            file_path=norm_rel,
            disposition_kind="anchored_proof",
            proof_mode=args.proof_mode,
            old_path=norm_old,
            stateful_hunks=hunks,
            anchors=anchors,
            exemptions=exemptions,
        )
        return ReceiptCoverageMap(dispositions={disp.file_path: disp})

    def execute(
        self,
        args: argparse.Namespace,
        ctx: ExecutionContext,
    ) -> CommandResult[dict[str, Any]]:
        cov_map = self._build_coverage_map(args)
        req_files_list: list[str] = []
        for raw_req in (args.required_file or ()):
            try:
                req_files_list.append(
                    normalize_relative_path(raw_req, label="required_file"))
            except ValueError as exc:
                raise UsageError(
                    str(exc),
                    remediation=("Pass normalized repo-relative POSIX paths "
                                 "for --required-file."),
                    cause=exc,
                ) from exc
        req_files = tuple(req_files_list) or None
        provider = resolve_provider(
            args.repo,
            ctx,
            worktree=bool(args.worktree),
            base_ref=args.base_ref,
            provider_factory=self._provider_factory,
        )
        raw_ref = WORKING_TREE_REF if args.worktree else args.commit
        resolved_ref = resolve_commit_ref(provider, raw_ref)
        diffs_by_file: dict[str, FileDiffLineSpans] | None = None
        if args.diff_file:
            _, diff_text = read_bounded_text_file(args.diff_file,
                                                  label="diff file")
            diffs_by_file = dict(parse_unified_diff(diff_text))
        elif args.auto_diff:
            old_paths = {
                d.old_path
                for d in cov_map.dispositions.values()
                if d.old_path
            }
            target_paths = tuple(
                sorted(set(cov_map.files) | old_paths | set(req_files or ())))
            diffs_by_file = dict(
                run_git_diff_unified(
                    args.repo,
                    ctx,
                    commit_ref=resolved_ref,
                    base_ref=args.base_ref,
                    worktree=bool(args.worktree),
                    rel_paths=target_paths,
                ))
        checker = StateAnchorChecker(
            allow_enclosing_span=not bool(args.no_enclosing_span),
            require_full_line_coverage=bool(args.require_full_line_coverage),
            verify_symbol_tokens=not bool(args.no_verify_symbol_tokens),
            allow_degraded_boundary=not bool(args.forbid_degraded_boundary),
        )
        result = checker.check_coverage_map(
            cov_map,
            required_files=req_files,
            diffs_by_file=diffs_by_file,
            commit_provider=provider,
            commit_sha=resolved_ref,
        )
        payload = _serialize_anchor_result(result, commit_ref=resolved_ref)
        table = _render_anchor_table(payload)
        if not result.passed:
            return CommandResult.failure(
                f"Anchor check failed with {len(result.violations)} violation(s)",
                data=payload,
                action="formal verify-anchors",
                markdown_table=table,
            )
        return CommandResult.success(
            payload,
            action="formal verify-anchors",
            summary=
            (f"Verified anchors for {len(result.checked_files)} file(s) "
             f"({len(result.covered_hunks)} hunk(s), mode={result.aggregate_mode})"
            ),
            markdown_table=table,
        )
