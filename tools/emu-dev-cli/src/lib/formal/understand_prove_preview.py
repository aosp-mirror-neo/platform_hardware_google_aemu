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
"""Confined root resolution, bounded receipt reading, and artifact preview."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
import hashlib
import os
from pathlib import Path
from typing import Any

from core.process import ProcessRunner, SubprocessRunner
from core.web.asset_inliner import (
    DEFAULT_MAX_ASSET_BYTES,
    MAX_INLINED_ASSET_TOTAL_BYTES,
    MemoizedAssetInliner,
)
from core.web.assets import (
    DEFAULT_PREVIEW_MAX_BYTES,
    read_bounded_utf8_preview,
)
from core.web.preview_sandbox import (
    SANDBOX_CSP_POLICY,
    build_sandboxed_preview_srcdoc,
)
from core.web.router import is_truthy_query_flag
from core.web.security import resolve_within_roots
from lib.formal.understand_prove_types import (
    ArtifactPreviewResult,
    DEFAULT_GIT_TIMEOUT_SEC,
    FORMAL_CACHE_ENV,
    HARNESS_CACHE_ENV,
    MEDIA_TYPE_BY_KIND,
    RENDERABLE_PREVIEW_KINDS,
    classify_artifact_category,
    classify_preview_kind,
    compute_default_preview_mode,
    format_mtime_iso,
    lowercase_ext,
    make_invalid_receipt_summary,
    parse_inline_receipt,
    parse_receipt_json_content,
)


def safe_resolve(path: Path) -> Path | None:
    """Resolves `path` without raising on symlink loops or OS errors."""
    try:
        return path.expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def dedupe_roots(roots: Iterable[str | Path]) -> tuple[Path, ...]:
    """Resolves and deduplicates root paths while preserving order."""
    out: list[Path] = []
    seen: set[Path] = set()
    for raw in roots:
        resolved = safe_resolve(Path(raw))
        if resolved is not None and resolved not in seen:
            seen.add(resolved)
            out.append(resolved)
    return tuple(out)


def _cache_root(env_var: str, subdir: str, home_dir: Path | None) -> Path:
    env_val = os.environ.get(env_var, "").strip()
    if env_val:
        return Path(env_val).expanduser()
    base = Path(home_dir) if home_dir is not None else Path.home()
    return base / ".cache" / "emu-dev-cli" / subdir


def get_formal_cache_root(home_dir: Path | None = None) -> Path:
    """Returns `~/.cache/emu-dev-cli/formal` (or `EMU_DEV_CLI_FORMAL_DIR`)."""
    return _cache_root(FORMAL_CACHE_ENV, "formal", home_dir)


def get_harness_cache_root(home_dir: Path | None = None) -> Path:
    """Returns `~/.cache/emu-dev-cli/harness` (or `EMU_DEV_CLI_HARNESS_DIR`)."""
    return _cache_root(HARNESS_CACHE_ENV, "harness", home_dir)


def get_default_artifact_roots(
    extra_roots: Iterable[str | Path] = (),
    *,
    home_dir: Path | None = None,
) -> tuple[Path, ...]:
    """Returns deduplicated formal + harness cache roots plus `extra_roots`."""
    return dedupe_roots([
        get_formal_cache_root(home_dir=home_dir),
        get_harness_cache_root(home_dir=home_dir),
        *extra_roots,
    ])


def merge_artifact_roots(
    base_roots: Iterable[str | Path],
    *,
    home_dir: Path | None = None,
) -> tuple[Path, ...]:
    """Returns `base_roots` followed by formal & harness roots, deduplicated."""
    return dedupe_roots([
        *base_roots,
        get_formal_cache_root(home_dir=home_dir),
        get_harness_cache_root(home_dir=home_dir),
    ])


def safe_mtime_iso(path: Path) -> str:
    """Returns UTC ISO-8601 mtime for `path`, or `''` if `stat` fails."""
    try:
        return format_mtime_iso(path.stat().st_mtime_ns)
    except OSError:
        return ""


def compute_bounded_raw_digest(path: Path, max_bytes: int) -> tuple[str, int]:
    """Returns `(sha256_hex, byte_count)` of up to `max_bytes` raw bytes."""
    try:
        with path.open("rb") as fh:
            data = fh.read(max_bytes)
    except OSError:
        return "", 0
    return hashlib.sha256(data).hexdigest(), len(data)


def compute_bounded_sha256_prefix(path: Path, max_bytes: int) -> str:
    """Returns the 12-char hex SHA-256 of up to `max_bytes` raw bytes."""
    digest, _ = compute_bounded_raw_digest(path, max_bytes)
    return digest[:12]


def _receipt_root_context(
    resolved: Path,
    roots: tuple[Path, ...],
) -> tuple[str, tuple[str, ...]]:
    """Derives `(root_label, rel_parts)` for receipt classification."""
    formal_default = safe_resolve(get_formal_cache_root())
    for root in roots:
        if not resolved.is_relative_to(root):
            continue
        parts = resolved.relative_to(root).parts
        is_formal_root = (root == formal_default or root.name == "formal")
        if is_formal_root and len(parts) == 2 and parts[0] == "receipts":
            return "formal", parts
    return "receipt", ()


def try_parse_receipt(
    resolved: Path,
    roots: tuple[Path, ...],
    *,
    root_label: str,
    target_id: str,
    head_sha: str,
    max_bytes: int,
    mtime_iso: str,
) -> dict[str, Any]:
    """Reads and summarizes a proof receipt JSON file with bounded checks."""

    def _invalid(reason: str) -> dict[str, Any]:
        return make_invalid_receipt_summary(
            str(resolved),
            resolved.name,
            reason,
            root_label=root_label,
            target_id=target_id,
            mtime_iso=mtime_iso,
        )

    try:
        preview = read_bounded_utf8_preview(resolved,
                                            roots,
                                            max_bytes=max_bytes)
    except OSError as exc:
        return _invalid(f"Read error: {exc}")
    if preview is None:
        return _invalid("Path outside allowed roots")
    if preview["truncated"]:
        return _invalid(
            f"Receipt is {preview['size']} bytes, exceeding limit of "
            f"{max_bytes} bytes")
    return parse_receipt_json_content(
        preview["content"],
        str(resolved),
        resolved.name,
        root_label=root_label,
        target_id=target_id,
        head_sha=head_sha,
        mtime_iso=mtime_iso,
    )


def _build_preview_for_roots(
    file_path: str | Path,
    effective_roots: tuple[Path, ...],
    *,
    max_bytes: int,
    max_asset_bytes: int,
    max_total_asset_bytes: int,
) -> ArtifactPreviewResult | None:
    """Reads and sandboxes `file_path` against pre-deduplicated `roots`."""
    raw_preview = read_bounded_utf8_preview(file_path,
                                            effective_roots,
                                            max_bytes=max_bytes)
    if raw_preview is None:
        return None
    resolved = Path(raw_preview["path"])
    filename = str(raw_preview["filename"])
    content = str(raw_preview["content"])
    size_bytes = int(raw_preview["size"])
    truncated = bool(raw_preview["truncated"])
    kind = classify_preview_kind(filename)
    renderable = kind in RENDERABLE_PREVIEW_KINDS
    inliner: MemoizedAssetInliner | None = None
    srcdoc: str | None = None
    if renderable:
        if kind == "markdown":
            inliner = MemoizedAssetInliner(
                effective_roots,
                max_asset_bytes=max_asset_bytes,
                max_total_bytes=max_total_asset_bytes,
            )
        srcdoc = build_sandboxed_preview_srcdoc(
            content,
            filename=filename,
            media_type=MEDIA_TYPE_BY_KIND[kind],
            truncated=truncated,
            size_bytes=size_bytes,
            base_dir=resolved.parent if inliner is not None else None,
            allowed_roots=effective_roots if inliner is not None else None,
            inliner=inliner,
        )
    digest_hex, preview_bytes = compute_bounded_raw_digest(resolved, max_bytes)
    mtime_iso = safe_mtime_iso(resolved)
    root_label, rel_parts = _receipt_root_context(resolved, effective_roots)
    target_id = (Path(filename).stem
                 if root_label == "formal" else resolved.parent.name)
    inlined = {
        "count":
            inliner.cached_count if inliner is not None else 0,
        "total_bytes":
            inliner.total_bytes_inlined if inliner is not None else 0,
        "remaining_budget_bytes": (inliner.remaining_budget_bytes if inliner
                                   is not None else max_total_asset_bytes),
    }
    metadata: dict[str, Any] = {
        "category":
            classify_artifact_category(filename,
                                       root_label=root_label,
                                       rel_parts=rel_parts),
        "extension":
            lowercase_ext(filename),
        "preview_bytes":
            preview_bytes,
        "content_sha256":
            digest_hex,
        "digest_truncated":
            truncated,
        "mtime_iso":
            mtime_iso,
        "receipt_summary":
            parse_inline_receipt(
                filename,
                content,
                truncated,
                str(resolved),
                target_id,
                mtime_iso,
                root_label=root_label,
                rel_parts=rel_parts,
            ),
    }
    return ArtifactPreviewResult(
        path=str(resolved),
        filename=filename,
        size=size_bytes,
        truncated=truncated,
        content=content,
        preview_kind=kind,
        renderable=renderable,
        default_mode=compute_default_preview_mode(kind, truncated),
        sandboxed_srcdoc=srcdoc,
        inlined_assets=inlined,
        artifact_metadata=metadata,
        csp_policy=SANDBOX_CSP_POLICY,
    )


def present_artifact_preview(
    file_path: str | Path,
    roots: Iterable[str | Path] | None = None,
    *,
    max_bytes: int = DEFAULT_PREVIEW_MAX_BYTES,
    max_asset_bytes: int = DEFAULT_MAX_ASSET_BYTES,
    max_total_asset_bytes: int = MAX_INLINED_ASSET_TOTAL_BYTES,
    home_dir: Path | None = None,
) -> ArtifactPreviewResult | None:
    """Reads and sandboxes an artifact inside `roots` (None on root escape)."""
    effective_roots = (get_default_artifact_roots(
        home_dir=home_dir) if roots is None else dedupe_roots(roots))
    return _build_preview_for_roots(
        file_path,
        effective_roots,
        max_bytes=max_bytes,
        max_asset_bytes=max_asset_bytes,
        max_total_asset_bytes=max_total_asset_bytes,
    )


def present_artifact_http_response(
    file_path: str | None,
    roots: Iterable[str | Path],
    *,
    max_bytes: int = DEFAULT_PREVIEW_MAX_BYTES,
    outside_hint: str = "",
) -> tuple[int, dict[str, Any]]:
    """Returns `(http_status, payload)` for `GET /api/artifact`."""
    if not file_path:
        return 400, {"error": "Missing path parameter"}
    root_list = dedupe_roots(roots)
    try:
        preview = _build_preview_for_roots(
            file_path,
            root_list,
            max_bytes=max_bytes,
            max_asset_bytes=DEFAULT_MAX_ASSET_BYTES,
            max_total_asset_bytes=MAX_INLINED_ASSET_TOTAL_BYTES,
        )
    except FileNotFoundError:
        resolved = resolve_within_roots(file_path, root_list)
        display = resolved if resolved is not None else file_path
        return 404, {
            "error": (f"Artifact '{display}' does not exist or is not a "
                      "regular file."),
        }
    except OSError as exc:
        return 500, {
            "error": f"Failed to read artifact '{file_path}': {exc}",
        }
    if preview is None:
        desc = ", ".join(f"'{r}'" for r in root_list) or "none"
        tail = f" {outside_hint}" if outside_hint else ""
        msg = (f"Artifact path '{file_path}' is outside the directories "
               f"the viewer can read ({desc}).{tail}")
        return 403, {"error": msg}
    return 200, preview.to_dict()


def probe_git_context(
    repo_dir: str | Path | None,
    *,
    process_runner: ProcessRunner | None = None,
) -> dict[str, Any]:
    """Probes `HEAD` SHA and subject via injected `ProcessRunner`."""
    empty: dict[str, Any] = {
        "available": False,
        "head_sha": "",
        "short_sha": "",
        "subject": "",
    }
    if repo_dir is None:
        return empty
    repo_path = Path(repo_dir)
    if not repo_path.is_dir():
        return {**empty, "error": f"{repo_path} is not a directory"}
    runner = process_runner if process_runner is not None else SubprocessRunner(
    )
    try:
        rev = runner.run(
            ["git", "-C", str(repo_path), "rev-parse", "HEAD"],
            timeout_sec=DEFAULT_GIT_TIMEOUT_SEC,
            check=False,
        )
    except OSError as exc:
        return {
            **empty,
            "error":
                f"git rev-parse HEAD failed in '{repo_path}': {exc}",
        }
    if rev.timed_out:
        return {
            **empty,
            "error": (f"git rev-parse HEAD timed out after "
                      f"{DEFAULT_GIT_TIMEOUT_SEC}s in '{repo_path}'"),
        }
    head_sha = rev.stdout.strip()
    if rev.returncode != 0 or not head_sha:
        err = rev.stderr.strip() or (
            f"git rev-parse HEAD exited {rev.returncode} in '{repo_path}'")
        return {**empty, "error": err}
    try:
        subj = runner.run(
            ["git", "-C",
             str(repo_path), "log", "-1", "--pretty=%s"],
            timeout_sec=DEFAULT_GIT_TIMEOUT_SEC,
            check=False,
        )
        ok_subj = subj.returncode == 0 and not subj.timed_out
        subject_text = subj.stdout.strip() if ok_subj else ""
    except OSError:
        subject_text = ""
    return {
        "available": True,
        "head_sha": head_sha,
        "short_sha": head_sha[:12],
        "subject": subject_text,
    }


def parse_understand_prove_query(
    params: Mapping[str, Sequence[str]] | None,
    workspace_roots: Iterable[str | Path],
) -> tuple[Path | None, str | None, bool, str | None]:
    """Parses `(repo_dir, target_id, include_digests, error)` for HTTP API."""
    query = params or {}
    raw_repo = (query.get("repo") or ("",))[0].strip()
    repo_dir: Path | None = None
    if raw_repo:
        ws_roots = dedupe_roots(workspace_roots)
        repo_dir = resolve_within_roots(raw_repo, ws_roots)
        if repo_dir is None:
            desc = ", ".join(f"'{r}'" for r in ws_roots) or "none"
            err = (f"Repo path '{raw_repo}' is outside allowed "
                   f"workspaces ({desc}).")
            return None, None, False, err
    target = (query.get("target") or ("",))[0].strip() or None
    digests = is_truthy_query_flag(dict(query), "digests")
    return repo_dir, target, digests, None
