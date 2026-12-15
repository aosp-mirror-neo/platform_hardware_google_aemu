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
"""`Understand & Prove` formal artifact presenter and sandboxed preview facade.

Layer-3 formal utility (`src/lib/formal/`) consumed by Layer-4 Web UIs
(`workflows/ui/server.py` and `aemu_harness_ui/server.py`) via thin adapter
hooks with `resolve_within_roots` symlink containment and zero raw
`subprocess.*` calls.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
import os
from pathlib import Path
from typing import Any, Final

from core.process import ProcessRunner
from core.web.assets import DEFAULT_PREVIEW_MAX_BYTES
from core.web.preview_sandbox import SANDBOX_CSP_POLICY
from core.web.security import resolve_within_roots
from lib.formal.understand_prove_preview import (
    compute_bounded_sha256_prefix,
    dedupe_roots,
    get_default_artifact_roots,
    get_formal_cache_root,
    get_harness_cache_root,
    merge_artifact_roots,
    parse_understand_prove_query,
    present_artifact_http_response,
    present_artifact_preview,
    probe_git_context as _probe_git_context,
    safe_resolve,
    try_parse_receipt,
)
from lib.formal.understand_prove_tab import inject_understand_prove_tab
from lib.formal.understand_prove_types import (
    ArtifactPreviewResult,
    DEFAULT_GIT_TIMEOUT_SEC,
    DEFAULT_MAX_ARTIFACTS,
    DEFAULT_MAX_RECEIPTS,
    DEFAULT_MAX_SCAN_DEPTH,
    FORMAL_ARTIFACT_EXTENSIONS,
    FORMAL_CACHE_ENV,
    HARNESS_CACHE_ENV,
    KNOWN_VERIFIED_MODES,
    RECEIPT_FILENAME,
    RENDERABLE_PREVIEW_KINDS,
    SPEC_CATEGORIES,
    UNDERSTAND_PROVE_ACTIONS,
    classify_artifact_category,
    classify_preview_kind,
    compute_default_preview_mode,
    empty_understand_prove_payload,
    format_mtime_iso,
    is_receipt_candidate,
    is_statechart_artifact,
    lowercase_ext,
)

_SKIPPED_HARNESS_SUBDIRS: Final[frozenset[str]] = frozenset({"sessions"})


def _derive_target_id(root_label: str, rel_parts: tuple[str, ...]) -> str:
    if len(rel_parts) >= 2 and rel_parts[0] in ("review-swarm", "receipts"):
        return rel_parts[1] if len(rel_parts) >= 3 else Path(rel_parts[1]).stem
    return rel_parts[0] if len(rel_parts) >= 2 else root_label


def _derive_overall_status(receipts: list[dict[str, Any]],
                           artifacts: list[dict[str, Any]]) -> str:
    """Returns fail-closed status (`verified` requires a `HEAD` match)."""
    if not receipts:
        return "artifacts_only" if artifacts else "empty"
    if any(bool(r.get("degraded")) or not r.get("valid") for r in receipts):
        return "degraded"
    if any(bool(r.get("matches_head")) for r in receipts):
        return "verified"
    return "stale"


def _matches_filter(needle: str,
                    target_id: str,
                    rel_path: str,
                    extra: str = "") -> bool:
    return needle in f"{target_id}\n{rel_path}\n{extra}".lower()


def _owning_root_rel(
    resolved: Path,
    root_entries: Sequence[tuple[str, Path]],
    fallback_label: str,
    fallback_parts: tuple[str, ...],
) -> tuple[str, tuple[str, ...]]:
    """Returns `(root_label, rel_parts)` for `resolved`'s canonical path."""
    for label, root_dir in root_entries:
        if resolved.is_relative_to(root_dir):
            return label, resolved.relative_to(root_dir).parts
    return fallback_label, fallback_parts


@dataclass
class _ScanContext:
    """Mutable accumulator shared across one cache-root scan pass."""

    root_entries: Sequence[tuple[str, Path]]
    needle: str
    head_sha: str
    include_digests: bool
    seen_paths: set[Path] = field(default_factory=set)
    ranked_artifacts: list[tuple[int, dict[str,
                                           Any]]] = field(default_factory=list)
    ranked_receipts: list[tuple[int, dict[str,
                                          Any]]] = field(default_factory=list)


def build_empty_understand_prove_payload() -> dict[str, Any]:
    """Returns an empty `Understand & Prove` payload with live CSP policy."""
    return empty_understand_prove_payload(SANDBOX_CSP_POLICY)


class UnderstandProvePresenter:
    """Collects formal verification artifacts and receipts across safe roots."""

    def __init__(
        self,
        *,
        formal_root: str | Path | None = None,
        harness_root: str | Path | None = None,
        extra_roots: Iterable[str | Path] = (),
        process_runner: ProcessRunner | None = None,
        home_dir: Path | None = None,
        max_artifacts: int = DEFAULT_MAX_ARTIFACTS,
        max_receipts: int = DEFAULT_MAX_RECEIPTS,
        max_scan_depth: int = DEFAULT_MAX_SCAN_DEPTH,
        max_preview_bytes: int = DEFAULT_PREVIEW_MAX_BYTES,
    ) -> None:
        for name, val in (
            ("max_artifacts", max_artifacts),
            ("max_receipts", max_receipts),
            ("max_scan_depth", max_scan_depth),
            ("max_preview_bytes", max_preview_bytes),
        ):
            if val < 0:
                raise ValueError(f"{name} must be >= 0, got {val}")
        raw_formal = (Path(formal_root) if formal_root is not None else
                      get_formal_cache_root(home_dir=home_dir))
        raw_harness = (Path(harness_root) if harness_root is not None else
                       get_harness_cache_root(home_dir=home_dir))
        self._formal_root = safe_resolve(raw_formal) or raw_formal
        self._harness_root = safe_resolve(raw_harness) or raw_harness
        self._extra_roots = dedupe_roots(extra_roots)
        self._allowed_roots = dedupe_roots(
            [self._formal_root, self._harness_root, *self._extra_roots])
        self._process_runner = process_runner
        self._max_artifacts = int(max_artifacts)
        self._max_receipts = int(max_receipts)
        self._max_scan_depth = int(max_scan_depth)
        self._max_preview_bytes = int(max_preview_bytes)

    @property
    def formal_root(self) -> Path:
        """Returns the resolved formal cache directory."""
        return self._formal_root

    @property
    def harness_root(self) -> Path:
        """Returns the resolved harness cache directory."""
        return self._harness_root

    @property
    def allowed_roots(self) -> tuple[Path, ...]:
        """Returns the tuple of allowed root directories for confinement."""
        return self._allowed_roots

    def probe_git_context(self, repo_dir: str | Path | None) -> dict[str, Any]:
        """Probes `HEAD` SHA and subject via injected `ProcessRunner`."""
        return _probe_git_context(repo_dir, process_runner=self._process_runner)

    def preview_artifact(
        self,
        file_path: str | Path,
        *,
        max_bytes: int | None = None,
    ) -> ArtifactPreviewResult | None:
        """Previews one artifact strictly confined to `self.allowed_roots`."""
        limit = self._max_preview_bytes if max_bytes is None else max_bytes
        return present_artifact_preview(file_path,
                                        self._allowed_roots,
                                        max_bytes=limit)

    def _root_entries(self) -> list[tuple[str, Path]]:
        entries = [("formal", self._formal_root),
                   ("harness", self._harness_root)]
        seen = {self._formal_root, self._harness_root}
        for extra in self._extra_roots:
            if extra not in seen:
                entries.append((extra.name or "extra", extra))
                seen.add(extra)
        return entries

    def _inspect_candidate(
        self,
        cand: Path,
        label: str,
        root_dir: Path,
        ctx: _ScanContext,
    ) -> bool:
        """Inspects one file candidate; returns True if it escaped roots."""
        if not os.path.islink(cand) and (lowercase_ext(cand.name)
                                         not in FORMAL_ARTIFACT_EXTENSIONS):
            return False
        resolved = resolve_within_roots(cand, self._allowed_roots)
        if resolved is None:
            return True
        eff_name = resolved.name
        eff_ext = lowercase_ext(eff_name)
        if eff_ext not in FORMAL_ARTIFACT_EXTENSIONS or (resolved
                                                         in ctx.seen_paths):
            return False
        try:
            if not resolved.is_file():
                return False
            st = resolved.stat()
        except OSError:
            return False
        ctx.seen_paths.add(resolved)
        mtime_iso = format_mtime_iso(st.st_mtime_ns)
        eff_label, rel_parts = _owning_root_rel(
            resolved, ctx.root_entries, label,
            cand.relative_to(root_dir).parts)
        rel_str = "/".join(rel_parts)
        target = _derive_target_id(eff_label, rel_parts)
        if is_receipt_candidate(eff_name,
                                root_label=eff_label,
                                rel_parts=rel_parts):
            rec = try_parse_receipt(
                resolved,
                self._allowed_roots,
                root_label=eff_label,
                target_id=target,
                head_sha=ctx.head_sha,
                max_bytes=self._max_preview_bytes,
                mtime_iso=mtime_iso,
            )
            # Also match commit_sha/patch_id so SHA queries find moved receipts.
            meta = f"{rec.get('commit_sha', '')} {rec.get('patch_id', '')}"
            if not ctx.needle or _matches_filter(ctx.needle, target, rel_str,
                                                 meta):
                ctx.ranked_receipts.append((st.st_mtime_ns, rec))
        if ctx.needle and not _matches_filter(ctx.needle, target, rel_str):
            return False
        kind = classify_preview_kind(eff_name)
        digest = (compute_bounded_sha256_prefix(
            resolved, self._max_preview_bytes) if ctx.include_digests else "")
        category = classify_artifact_category(eff_name,
                                              root_label=eff_label,
                                              rel_parts=rel_parts)
        record: dict[str, Any] = {
            "path": str(resolved),
            "relative_path": rel_str,
            "root_label": eff_label,
            "filename": eff_name,
            "extension": eff_ext,
            "category": category,
            "preview_kind": kind,
            "renderable": kind in RENDERABLE_PREVIEW_KINDS,
            "size_bytes": st.st_size,
            "mtime_iso": mtime_iso,
            "target_id": target,
            "sha256_prefix": digest,
        }
        ctx.ranked_artifacts.append((st.st_mtime_ns, record))
        return False

    def _scan_root(self, label: str, root_dir: Path, ctx: _ScanContext) -> int:
        skipped_outside = 0
        skip = _SKIPPED_HARNESS_SUBDIRS if label == "harness" else ()
        for dirpath, dirnames, filenames in os.walk(root_dir,
                                                    followlinks=False):
            cur = Path(dirpath)
            depth = len(cur.relative_to(root_dir).parts)
            dirnames[:] = [] if depth >= self._max_scan_depth else sorted(
                d for d in dirnames
                if d not in skip and not (cur / d).is_symlink())
            # Visit regular files before symlinks to prevent alias eclipsing.
            ordered = sorted(filenames,
                             key=lambda n: (os.path.islink(cur / n), n))
            for fname in ordered:
                skipped_outside += int(
                    self._inspect_candidate(cur / fname, label, root_dir, ctx))
        return skipped_outside

    def build_payload(
        self,
        *,
        repo_dir: str | Path | None = None,
        target_id: str | None = None,
        include_digests: bool = False,
    ) -> dict[str, Any]:
        """Scans allowed cache roots and returns a JSON-serializable summary.

        Listing slices (`receipts`, `artifacts`, `statecharts`) are capped to
        `max_receipts` / `max_artifacts` newest-first. Aggregate `status`,
        `summary.degraded_count`, `summary.total_receipt_count`, and
        `summary.total_artifact_count` reflect the full uncapped scan so a cap
        never masks degraded or failed proof receipts.
        """
        git_ctx = self.probe_git_context(repo_dir)
        root_entries = self._root_entries()
        ctx = _ScanContext(
            root_entries=root_entries,
            needle=(target_id or "").strip().lower(),
            head_sha=str(git_ctx.get("head_sha") or ""),
            include_digests=include_digests,
        )
        roots_meta: list[dict[str, Any]] = []
        skipped_outside = 0
        for label, root_dir in root_entries:
            exists = root_dir.is_dir()
            roots_meta.append({
                "label": label,
                "path": str(root_dir),
                "exists": exists,
            })
            if exists:
                skipped_outside += self._scan_root(label, root_dir, ctx)
        ctx.ranked_receipts.sort(key=lambda item: (-item[0], item[1]["path"]))
        ctx.ranked_artifacts.sort(key=lambda item: (-item[0], item[1]["path"]))
        all_r = [item[1] for item in ctx.ranked_receipts]
        all_a = [item[1] for item in ctx.ranked_artifacts]
        capped_r = all_r[:self._max_receipts]
        capped_a = all_a[:self._max_artifacts]
        charts = [
            a for a in capped_a
            if is_statechart_artifact(a["filename"], a["category"])
        ]
        degraded_n = sum(
            1 for r in all_r if bool(r.get("degraded")) or not r.get("valid"))
        matching_head_n = sum(
            1 for r in all_r
            if r.get("valid") and not r.get("degraded") and
            bool(r.get("matches_head")))
        renderable_n = sum(1 for a in capped_a if a["renderable"])
        spec_n = sum(1 for a in capped_a if a["category"] in SPEC_CATEGORIES)
        truncated = (len(all_a) > self._max_artifacts or
                     len(all_r) > self._max_receipts)
        return {
            "status": _derive_overall_status(all_r, all_a),
            "summary": {
                "receipt_count": len(capped_r),
                "total_receipt_count": len(all_r),
                "degraded_count": degraded_n,
                "matching_head_count": matching_head_n,
                "artifact_count": len(capped_a),
                "total_artifact_count": len(all_a),
                "statechart_count": len(charts),
                "renderable_count": renderable_n,
                "spec_count": spec_n,
                "skipped_outside_roots": skipped_outside,
                "truncated_listing": truncated,
            },
            "roots": roots_meta,
            "receipts": capped_r,
            "artifacts": capped_a,
            "statecharts": charts,
            "git_context": git_ctx,
            "actions": [dict(act) for act in UNDERSTAND_PROVE_ACTIONS],
            "csp_policy": SANDBOX_CSP_POLICY,
        }


def build_understand_prove_payload(
    *,
    formal_root: str | Path | None = None,
    harness_root: str | Path | None = None,
    extra_roots: Iterable[str | Path] = (),
    repo_dir: str | Path | None = None,
    target_id: str | None = None,
    include_digests: bool = False,
    process_runner: ProcessRunner | None = None,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    """Single-call adapter returning the JSON payload for `Understand & Prove`."""
    return UnderstandProvePresenter(
        formal_root=formal_root,
        harness_root=harness_root,
        extra_roots=extra_roots,
        process_runner=process_runner,
        home_dir=home_dir,
    ).build_payload(
        repo_dir=repo_dir,
        target_id=target_id,
        include_digests=include_digests,
    )


def present_understand_prove_http_response(
    params: Mapping[str, Sequence[str]] | None,
    workspace_roots: Iterable[str | Path],
    *,
    formal_root: str | Path | None = None,
    harness_root: str | Path | None = None,
    process_runner: ProcessRunner | None = None,
    home_dir: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    """Returns `(http_status, payload)` for `GET /api/understand-prove`."""
    repo_dir, target, digests, err = parse_understand_prove_query(
        params, workspace_roots)
    if err is not None:
        return 403, {"error": err}
    return 200, build_understand_prove_payload(
        formal_root=formal_root,
        harness_root=harness_root,
        repo_dir=repo_dir,
        target_id=target,
        include_digests=digests,
        process_runner=process_runner,
        home_dir=home_dir,
    )


__all__ = (
    "ArtifactPreviewResult",
    "DEFAULT_GIT_TIMEOUT_SEC",
    "DEFAULT_MAX_ARTIFACTS",
    "DEFAULT_MAX_RECEIPTS",
    "DEFAULT_MAX_SCAN_DEPTH",
    "FORMAL_ARTIFACT_EXTENSIONS",
    "FORMAL_CACHE_ENV",
    "HARNESS_CACHE_ENV",
    "KNOWN_VERIFIED_MODES",
    "RECEIPT_FILENAME",
    "RENDERABLE_PREVIEW_KINDS",
    "SPEC_CATEGORIES",
    "UNDERSTAND_PROVE_ACTIONS",
    "UnderstandProvePresenter",
    "build_empty_understand_prove_payload",
    "build_understand_prove_payload",
    "classify_artifact_category",
    "classify_preview_kind",
    "compute_default_preview_mode",
    "get_default_artifact_roots",
    "get_formal_cache_root",
    "get_harness_cache_root",
    "inject_understand_prove_tab",
    "merge_artifact_roots",
    "present_artifact_http_response",
    "present_artifact_preview",
    "present_understand_prove_http_response",
)
