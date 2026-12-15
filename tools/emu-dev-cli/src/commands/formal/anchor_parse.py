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
"""CLI flag registration and anchor/bundle parsing for `formal` receipts."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from dataclasses import dataclass
import re
from typing import Any

from commands.formal.common import read_bounded_text_file
from core.errors import UsageError
from lib.formal.anchors import (
    ApprovedHunkExemption,
    StatefulHunkSpan,
    SymbolAnchor,
)
from lib.formal.receipt_store import (
    approved_exemption_from_dict,
    stateful_hunk_from_dict,
    strict_json_loads,
    symbol_anchor_from_dict,
)

_AnchorBundle = tuple[
    tuple[SymbolAnchor, ...],
    tuple[StatefulHunkSpan, ...],
    tuple[ApprovedHunkExemption, ...],
]

# A symbol or formal symbol may use the C++ scope operator, e.g. `Foo::bar`.
_QUALIFIED_NAME = r"[^:]+(?:::[^:]+)*"
# Matches `[file:]symbol:start:end[:role[:formal_symbol]]`. `start` and `end`
# are the only all-digit fields, which keeps the fields around them apart
# even when a name holds `::`.
_INLINE_ANCHOR_RE = re.compile(
    rf"(?:(?P<file>[^:]+):)?(?P<symbol>{_QUALIFIED_NAME})"
    r":(?P<start>\d+):(?P<end>\d+)"
    rf"(?::(?P<role>[^:]*)(?::(?P<formal>{_QUALIFIED_NAME})?)?)?")


@dataclass(frozen=True)
class AuthoringReceiptOptions:
    """Normalized options controlling authoring-time `B1` receipt writing."""

    repo_dir: str = "."
    commit_ref: str = "HEAD"
    target_file: str = ""
    old_path: str | None = None
    worktree: bool = False
    base_ref: str = "HEAD"
    proof_mode: str = "state_transition_proof"
    is_constant_state_reset: bool = False
    has_domain_restriction: bool = False
    anchors_file: str | None = None
    inline_anchors: tuple[str, ...] = ()
    diff_file: str | None = None
    auto_diff: bool = False
    receipt_cache_dir: str | None = None
    artifact_refs: tuple[str, ...] = ()
    boundary_reason: str = ""
    fsync: bool = False
    verify_anchors: bool = True


def _parse_pos_line(raw: str, *, spec: str, field: str) -> int:
    try:
        val = int(raw)
    except ValueError as exc:
        raise UsageError(
            f"Invalid anchor {field} {raw!r} in {spec!r}: expected int >= 1.",
            remediation=("Format anchors as "
                         "[file:]symbol:start:end[:role[:formal_symbol]]."),
            cause=exc,
        ) from exc
    if val < 1:
        raise UsageError(
            f"Anchor {field} must be >= 1 in {spec!r}, got {val}.",
            remediation="Use 1-based line numbers for anchor bounds.",
        )
    return val


def parse_inline_anchor(
    raw: str,
    *,
    default_file: str | None = None,
) -> SymbolAnchor:
    """Parses an inline `[file:]symbol:start:end[:role[:formal]]` anchor."""
    spec = raw.strip()
    fields = _INLINE_ANCHOR_RE.fullmatch(spec)
    if fields is None:
        raise UsageError(
            f"Malformed --anchor value {raw!r}.",
            remediation=(
                "Use [file:]symbol:start:end[:post|pre[:formal_symbol]] with "
                "integer start and end lines."),
        )
    file_path = fields["file"] or default_file
    if not file_path:
        raise UsageError(
            f"Inline anchor {spec!r} omits file_path; supply --target-file "
            "or use file:symbol:start:end.",
            remediation="Prefix the anchor with the repo-relative path.",
        )
    start_line = _parse_pos_line(fields["start"], spec=spec, field="start_line")
    end_line = _parse_pos_line(fields["end"], spec=spec, field="end_line")
    try:
        return SymbolAnchor(
            file_path=file_path,
            symbol_name=fields["symbol"],
            start_line=start_line,
            end_line=end_line,
            image_role=fields["role"] or "post",  # type: ignore[arg-type]
            formal_symbol=fields["formal"] or "",
        )
    except ValueError as exc:
        raise UsageError(
            f"Invalid inline anchor {raw!r}: {exc}",
            remediation="Check anchor file_path, symbol, bounds, and role.",
            cause=exc,
        ) from exc


def _load_anchors_json_file(anchors_file: str) -> _AnchorBundle:
    """Loads a JSON anchor array or anchors/stateful_hunks/exemptions object."""
    path, text = read_bounded_text_file(anchors_file, label="anchors file")
    try:
        parsed = strict_json_loads(text, label=str(path))
        if isinstance(parsed, list):
            return tuple(symbol_anchor_from_dict(x) for x in parsed), (), ()
        if not isinstance(parsed, dict):
            raise ValueError(
                "anchors file must be a JSON object or JSON array.")
        raw_a = parsed.get("anchors", [])
        raw_h = parsed.get("stateful_hunks", [])
        raw_e = parsed.get("exemptions", [])
        if not all(isinstance(seq, list) for seq in (raw_a, raw_h, raw_e)):
            raise ValueError(
                "'anchors', 'stateful_hunks', and 'exemptions' must be JSON "
                "arrays.")
        return (
            tuple(symbol_anchor_from_dict(x) for x in raw_a),
            tuple(stateful_hunk_from_dict(x) for x in raw_h),
            tuple(approved_exemption_from_dict(x) for x in raw_e),
        )
    except ValueError as exc:
        raise UsageError(
            f"Invalid anchors file {path}: {exc}",
            remediation=(
                "Supply a JSON array of SymbolAnchor objects or "
                "an object with 'anchors'/'stateful_hunks'/'exemptions'."),
            cause=exc,
        ) from exc


def load_anchor_bundle(
    anchors_file: str | None,
    inline_anchors: Sequence[str] = (),
    *,
    default_file: str | None = None,
) -> _AnchorBundle:
    """Loads anchors, hunk spans, and exemptions from JSON and CLI strings."""
    anchors: tuple[SymbolAnchor, ...] = ()
    hunks: tuple[StatefulHunkSpan, ...] = ()
    exemptions: tuple[ApprovedHunkExemption, ...] = ()
    if anchors_file is not None and anchors_file.strip():
        anchors, hunks, exemptions = _load_anchors_json_file(anchors_file)
    inline = tuple(
        parse_inline_anchor(raw, default_file=default_file)
        for raw in inline_anchors)
    return anchors + inline, hunks, exemptions


def add_git_repo_flags(
    parser: argparse.ArgumentParser,
    *,
    repo_default: str | None = ".",
    commit_default: str | None = "HEAD",
    repo_help: str = (
        "Path to the target Git repository (default: current directory)"),
    commit_help: str = (
        "Git commit SHA or ref for provenance checks (default: HEAD)"),
    worktree_help: str = (
        "Inspect live working tree against --base-ref instead of --commit"),
    base_ref_help: str = (
        "Base Git ref for --worktree pre-image blobs (default: HEAD)"),
) -> None:
    """Registers shared `--repo`, `--commit`, `--worktree`, `--base-ref` flags."""
    parser.add_argument("--repo", default=repo_default, help=repo_help)
    parser.add_argument("--commit", default=commit_default, help=commit_help)
    parser.add_argument(
        "--worktree",
        action="store_true",
        default=False,
        help=worktree_help,
    )
    parser.add_argument("--base-ref", default="HEAD", help=base_ref_help)


def add_receipt_target_flags(
    parser: argparse.ArgumentParser,
    *,
    target_required: bool = False,
    include_inline_anchor: bool = True,
    include_proof_mode: bool = False,
    default_proof_mode: str | None = None,
) -> None:
    """Registers shared Git provenance, anchor, diff, and cache flags."""
    add_git_repo_flags(parser)
    parser.add_argument(
        "--target-file",
        required=target_required,
        default=None,
        help="Repo-relative source file path for receipt provenance",
    )
    parser.add_argument(
        "--old-path",
        default=None,
        help="Original repo-relative path if the target file was renamed",
    )
    if include_proof_mode:
        parser.add_argument(
            "--proof-mode",
            choices=("state_transition_proof", "equivalence_proof"),
            default=default_proof_mode,
            help="Proof mode stored in the authoring receipt",
        )
    parser.add_argument(
        "--anchors-file",
        default=None,
        help="JSON file holding anchors, stateful_hunks, and/or exemptions",
    )
    if include_inline_anchor:
        parser.add_argument(
            "--anchor",
            action="append",
            default=[],
            help=("Inline symbol anchor "
                  "([file:]symbol:start:end[:role[:formal]])"),
        )
    parser.add_argument(
        "--diff-file",
        default=None,
        help="Optional unified diff file supplying authoritative hunk spans",
    )
    parser.add_argument(
        "--auto-diff",
        action="store_true",
        default=False,
        help="Derive hunk spans by running `git diff -U0` in --repo",
    )
    parser.add_argument(
        "--receipt-cache-dir",
        default=None,
        help=("Override formal receipt cache root "
              "(default: ~/.cache/emu-dev-cli/formal)"),
    )
    parser.add_argument(
        "--artifact-ref",
        action="append",
        default=[],
        help=("Artifact path or URI to record in the authoring receipt "
              "(repeatable)"),
    )
    parser.add_argument(
        "--fsync",
        action="store_true",
        default=False,
        help="Call fsync when persisting the authoring receipt JSON file",
    )


def add_receipt_write_flags(
    parser: argparse.ArgumentParser,
    *,
    default_proof_mode: str | None = None,
    include_proof_mode: bool = False,
) -> None:
    """Registers optional `B1` authoring receipt output flags on a parser."""
    parser.add_argument(
        "--write-receipt",
        action="store_true",
        default=False,
        help="Write a cached authoring proof receipt after verification passes",
    )
    add_receipt_target_flags(
        parser,
        target_required=False,
        include_inline_anchor=True,
        include_proof_mode=include_proof_mode,
        default_proof_mode=default_proof_mode,
    )


def receipt_options_from_args(
    args: Any,
    *,
    proof_mode: str = "state_transition_proof",
    is_constant_state_reset: bool = False,
    has_domain_restriction: bool = False,
    default_artifacts: Sequence[str] = (),
    boundary_reason: str = "",
) -> AuthoringReceiptOptions:
    """Builds `AuthoringReceiptOptions` from parsed CLI `argparse.Namespace`."""
    explicit_mode = getattr(args, "proof_mode", None)
    if explicit_mode is not None and str(explicit_mode) != proof_mode:
        raise UsageError(
            f"--proof-mode {explicit_mode!r} conflicts with verified mode "
            f"{proof_mode!r}.",
            remediation=(
                f"Omit --proof-mode or pass --proof-mode {proof_mode}."),
        )
    raw_refs = list(getattr(args, "artifact_ref", ()) or ())
    merged_refs = tuple(dict.fromkeys([*default_artifacts, *raw_refs]))
    return AuthoringReceiptOptions(
        repo_dir=str(getattr(args, "repo", ".") or "."),
        commit_ref=str(getattr(args, "commit", "HEAD") or "HEAD"),
        target_file=str(getattr(args, "target_file", "") or ""),
        old_path=getattr(args, "old_path", None),
        worktree=bool(getattr(args, "worktree", False)),
        base_ref=str(getattr(args, "base_ref", "HEAD") or "HEAD"),
        proof_mode=proof_mode,
        is_constant_state_reset=bool(is_constant_state_reset),
        has_domain_restriction=bool(has_domain_restriction),
        anchors_file=getattr(args, "anchors_file", None),
        inline_anchors=tuple(getattr(args, "anchor", ()) or ()),
        diff_file=getattr(args, "diff_file", None),
        auto_diff=bool(getattr(args, "auto_diff", False)),
        receipt_cache_dir=getattr(args, "receipt_cache_dir", None),
        artifact_refs=merged_refs,
        boundary_reason=boundary_reason,
        fsync=bool(getattr(args, "fsync", False)),
    )
