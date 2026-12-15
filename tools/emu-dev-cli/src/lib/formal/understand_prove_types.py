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
"""Pure zero-I/O types, classifiers, and receipt normalizers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from types import MappingProxyType
from typing import Any, Final, Literal

__PURE_ZERO_IO__: Final[bool] = True

PreviewKind = Literal["svg", "markdown", "html", "text"]
PreviewMode = Literal["rendered", "raw"]

FORMAL_CACHE_ENV: Final[str] = "EMU_DEV_CLI_FORMAL_DIR"
HARNESS_CACHE_ENV: Final[str] = "EMU_DEV_CLI_HARNESS_DIR"
RECEIPT_FILENAME: Final[str] = "formal_proof_receipt.json"
STATECHART_HTML_FILENAME: Final[str] = "chart.html"
DEFAULT_MAX_ARTIFACTS: Final[int] = 100
DEFAULT_MAX_RECEIPTS: Final[int] = 25
DEFAULT_MAX_SCAN_DEPTH: Final[int] = 4
DEFAULT_GIT_TIMEOUT_SEC: Final[float] = 5.0
MIN_SHORT_SHA_PREFIX_LEN: Final[int] = 7

_HEX_CHARS: Final[frozenset[str]] = frozenset("0123456789abcdef")
_TRUTHY_DEGRADED_TOKENS: Final[frozenset[str]] = frozenset({"1", "true", "yes"})
_FALSY_DEGRADED_TOKENS: Final[frozenset[str]] = frozenset(
    {"0", "false", "no", ""})

RENDERABLE_PREVIEW_KINDS: Final[frozenset[str]] = frozenset(
    {"svg", "markdown", "html"})
DEGRADED_VERIFIED_MODES: Final[frozenset[str]] = frozenset({
    "inconclusive_boundary",
    "failed_counterexample",
    "advisory_unverified",
    "degraded",
})
KNOWN_VERIFIED_MODES: Final[frozenset[str]] = frozenset({
    "state_transition_proof",
    "equivalence_proof",
    "not_state_mutating",
    "stateless_fast_skip",
    "symbolic_proof",
    "verified",
})
SPEC_CATEGORIES: Final[frozenset[str]] = frozenset(
    {"tla_spec", "lean_spec", "smt_spec"})

# Parity with `core.web.preview_sandbox` extension sets is asserted by unit
# tests so this module remains strictly zero-I/O at import time.
PREVIEW_KIND_BY_EXT: Final[Mapping[str, PreviewKind]] = MappingProxyType({
    ".svg": "svg",
    ".md": "markdown",
    ".markdown": "markdown",
    ".mdown": "markdown",
    ".html": "html",
    ".htm": "html",
    ".xhtml": "html",
})
MEDIA_TYPE_BY_KIND: Final[Mapping[str, str]] = MappingProxyType({
    "svg": "image/svg+xml",
    "markdown": "text/markdown",
    "html": "text/html",
})
CATEGORY_BY_EXT: Final[Mapping[str, str]] = MappingProxyType({
    ".svg": "statechart",
    ".dot": "diagram_source",
    ".mmd": "diagram_source",
    ".html": "html_report",
    ".htm": "html_report",
    ".xhtml": "html_report",
    ".md": "markdown_report",
    ".markdown": "markdown_report",
    ".mdown": "markdown_report",
    ".tla": "tla_spec",
    ".cfg": "tla_spec",
    ".lean": "lean_spec",
    ".smt2": "smt_spec",
    ".json": "json_metadata",
})
FORMAL_ARTIFACT_EXTENSIONS: Final[frozenset[str]] = frozenset(
    set(CATEGORY_BY_EXT) | {".txt", ".log"})
UNDERSTAND_PROVE_ACTIONS: Final[tuple[Mapping[str, str], ...]] = (
    MappingProxyType({
        "id":
            "how",
        "label":
            "Explain (/how)",
        "command":
            "/how",
        "prompt":
            ("Run `/how` on the current change and summarize architecture in "
             "plain English."),
    }),
    MappingProxyType({
        "id":
            "why",
        "label":
            "Provenance (/why)",
        "command":
            "/why",
        "prompt":
            ("Run `/why` to trace git and CL motivation for this symbol or "
             "file."),
    }),
    MappingProxyType({
        "id":
            "blast_radius",
        "label":
            "Blast Radius",
        "command":
            "/blast-radius",
        "prompt": ("Run `/blast-radius` on the current change to list affected "
                   "targets, contracts, and callers."),
    }),
    MappingProxyType({
        "id":
            "statechart",
        "label":
            "Show Statechart / Invariants",
        "command":
            "emu-dev-cli harness review-swarm",
        "prompt": ("Generate a statechart or formal invariant proof under "
                   "~/.cache/emu-dev-cli/formal."),
    }),
)


def lowercase_ext(filename: str) -> str:
    """Returns lowercased extension from `filename`, or `''`."""
    if not filename or filename.endswith(("/", "\\")):
        return ""
    base = filename.replace("\\", "/").rsplit("/", 1)[-1]
    dot = base.rfind(".")
    return base[dot:].lower() if dot > 0 else ""


def is_receipt_candidate(
        filename: str,
        *,
        root_label: str = "",
        rel_parts: tuple[str, ...] = (),
) -> bool:
    """Returns True for `formal_proof_receipt.json` or `formal/receipts/*.json`."""
    base = filename.replace("\\", "/").rsplit("/", 1)[-1].lower()
    if base == RECEIPT_FILENAME:
        return True
    return (root_label == "formal" and len(rel_parts) == 2 and
            rel_parts[0] == "receipts" and base.endswith(".json"))


def is_statechart_artifact(filename: str, category: str | None = None) -> bool:
    """Returns True when an artifact represents a visual statechart."""
    base = filename.replace("\\", "/").rsplit("/", 1)[-1].lower()
    if base == STATECHART_HTML_FILENAME:
        return True
    eff_category = (category if category is not None else
                    classify_artifact_category(filename))
    return eff_category == "statechart"


def classify_preview_kind(filename: str) -> PreviewKind:
    """Maps `filename` to `'svg'`, `'markdown'`, `'html'`, or `'text'`."""
    return PREVIEW_KIND_BY_EXT.get(lowercase_ext(filename), "text")


def classify_artifact_category(
        filename: str,
        *,
        root_label: str = "",
        rel_parts: tuple[str, ...] = (),
) -> str:
    """Classifies `filename` into a display category."""
    if is_receipt_candidate(filename,
                            root_label=root_label,
                            rel_parts=rel_parts):
        return "proof_receipt"
    return CATEGORY_BY_EXT.get(lowercase_ext(filename), "text")


def compute_default_preview_mode(
    preview_kind: PreviewKind,
    truncated: bool,
) -> PreviewMode:
    """Returns `'raw'` when truncated or plain text, else `'rendered'`."""
    if truncated or preview_kind not in RENDERABLE_PREVIEW_KINDS:
        return "raw"
    return "rendered"


def format_mtime_iso(mtime_ns: int) -> str:
    """Formats `st_mtime_ns` into UTC ISO-8601, returning `''` on overflow."""
    try:
        dt = datetime.fromtimestamp(mtime_ns / 1_000_000_000, tz=timezone.utc)
        return dt.isoformat().replace("+00:00", "Z")
    except (OverflowError, ValueError):
        return ""


def normalize_engines(raw: Mapping[str, Any]) -> list[str]:
    """Extracts engine labels from `engine` / `engines` receipt fields."""
    engines_raw = raw.get("engines")
    if isinstance(engines_raw, list):
        return [
            t for t in (str(e).strip() for e in engines_raw if e is not None)
            if t
        ]
    if isinstance(engines_raw, str):
        text = engines_raw.strip()
        return [text] if text else []
    raw_engine = raw.get("engine")
    if raw_engine is None:
        return []
    engine_val = str(raw_engine).strip()
    return [engine_val] if engine_val else []


def _is_hex_sha(value: str) -> bool:
    return bool(value) and all(ch in _HEX_CHARS for ch in value)


def matches_head_sha(commit_sha: str, head_sha: str) -> bool:
    """Returns True when valid hex `commit_sha` matches `head_sha`.

    Exact hex equality always matches. Prefix matching across different-length
    SHAs requires at least `MIN_SHORT_SHA_PREFIX_LEN` (7) hex characters so
    ambiguous 1-char prefixes (e.g. `"d"`) never collide with `HEAD`.
    """
    c_low, h_low = commit_sha.strip().lower(), head_sha.strip().lower()
    if not (_is_hex_sha(c_low) and _is_hex_sha(h_low)):
        return False
    if h_low == c_low:
        return True
    if min(len(c_low), len(h_low)) < MIN_SHORT_SHA_PREFIX_LEN:
        return False
    return h_low.startswith(c_low) or c_low.startswith(h_low)


def parse_degraded_flag(raw: Any) -> bool:
    """Parses receipt `degraded` values failing closed on unknown strings."""
    if raw is None:
        return False
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        token = raw.strip().lower()
        if token in _FALSY_DEGRADED_TOKENS:
            return False
        if token in _TRUTHY_DEGRADED_TOKENS:
            return True
        return True
    return bool(raw)


def make_invalid_receipt_summary(
    path_str: str,
    filename: str,
    reason: str,
    *,
    root_label: str,
    target_id: str,
    mtime_iso: str,
) -> dict[str, Any]:
    """Builds the canonical invalid-receipt summary shared by preview/scan."""
    return {
        "valid": False,
        "path": path_str,
        "filename": filename,
        "root_label": root_label,
        "target_id": target_id,
        "verified_mode": "invalid_receipt",
        "status_badge": "INVALID",
        "degraded": True,
        "degraded_reason": reason,
        "matches_head": False,
        "updated_at": mtime_iso,
    }


def summarize_receipt_dict(
    data: Mapping[str, Any],
    path_str: str,
    filename: str,
    *,
    root_label: str,
    target_id: str,
    head_sha: str,
    mtime_iso: str,
) -> dict[str, Any]:
    """Builds a fail-closed normalized summary for a parsed proof receipt."""
    raw_mode = data.get("verified_mode")
    mode_present = isinstance(raw_mode, str) and bool(raw_mode.strip())
    mode = raw_mode.strip() if mode_present else "unknown"
    mode_l = mode.lower()
    flag_degraded = parse_degraded_flag(data.get("degraded"))
    degraded = (flag_degraded or mode_l in DEGRADED_VERIFIED_MODES or
                mode_l not in KNOWN_VERIFIED_MODES)
    reason = str(data.get("degraded_reason") or "").strip()
    if degraded and not reason and not mode_present:
        reason = "Missing or blank verified_mode"
    elif (degraded and not reason and mode_l not in DEGRADED_VERIFIED_MODES and
          mode_l not in KNOWN_VERIFIED_MODES):
        reason = f"Unrecognized verified_mode {mode!r}"
    commit_sha = str(data.get("commit_sha") or "").strip()
    files_raw = data.get("stateful_files")
    files = ([str(f) for f in files_raw if f is not None] if isinstance(
        files_raw, list) else [])
    return {
        "valid": True,
        "path": path_str,
        "filename": filename,
        "root_label": root_label,
        "target_id": target_id,
        "verified_mode": mode,
        "status_badge": "DEGRADED" if degraded else "VERIFIED",
        "degraded": degraded,
        "degraded_reason": reason,
        "commit_sha": commit_sha,
        "patch_id": str(data.get("patch_id") or "").strip(),
        "engines": normalize_engines(data),
        "stateful_files": files,
        "matches_head": matches_head_sha(commit_sha, head_sha),
        "in_your_own_words": str(data.get("in_your_own_words") or "").strip(),
        "updated_at": str(data.get("updated_at") or mtime_iso),
    }


def parse_receipt_json_content(
    content: str,
    path_str: str,
    filename: str,
    *,
    root_label: str,
    target_id: str,
    head_sha: str,
    mtime_iso: str,
) -> dict[str, Any]:
    """Parses receipt JSON text into a normalized summary or invalid record."""
    try:
        parsed = json.loads(content)
    except ValueError as exc:
        return make_invalid_receipt_summary(
            path_str,
            filename,
            f"Malformed JSON: {exc}",
            root_label=root_label,
            target_id=target_id,
            mtime_iso=mtime_iso,
        )
    if not isinstance(parsed, dict):
        return make_invalid_receipt_summary(
            path_str,
            filename,
            f"Receipt JSON must be an object, got {type(parsed).__name__}",
            root_label=root_label,
            target_id=target_id,
            mtime_iso=mtime_iso,
        )
    return summarize_receipt_dict(
        parsed,
        path_str,
        filename,
        root_label=root_label,
        target_id=target_id,
        head_sha=head_sha,
        mtime_iso=mtime_iso,
    )


def parse_inline_receipt(
        filename: str,
        content: str,
        truncated: bool,
        path_str: str,
        target_id: str,
        mtime_iso: str,
        *,
        root_label: str = "receipt",
        rel_parts: tuple[str, ...] = (),
) -> dict[str, Any] | None:
    """Returns inline receipt metadata when previewing a proof receipt JSON."""
    if truncated or not is_receipt_candidate(
            filename, root_label=root_label, rel_parts=rel_parts):
        return None
    return parse_receipt_json_content(
        content,
        path_str,
        filename,
        root_label=root_label,
        target_id=target_id,
        head_sha="",
        mtime_iso=mtime_iso,
    )


def empty_understand_prove_payload(csp_policy: str = "") -> dict[str, Any]:
    """Returns an empty `Understand & Prove` payload matching the full schema."""
    return {
        "status": "empty",
        "summary": {
            "receipt_count": 0,
            "total_receipt_count": 0,
            "degraded_count": 0,
            "matching_head_count": 0,
            "artifact_count": 0,
            "total_artifact_count": 0,
            "statechart_count": 0,
            "renderable_count": 0,
            "spec_count": 0,
            "skipped_outside_roots": 0,
            "truncated_listing": False,
        },
        "roots": [],
        "receipts": [],
        "artifacts": [],
        "statecharts": [],
        "git_context": {
            "available": False,
            "head_sha": "",
            "short_sha": "",
            "subject": "",
        },
        "actions": [dict(act) for act in UNDERSTAND_PROVE_ACTIONS],
        "csp_policy": csp_policy,
    }


@dataclass(frozen=True)
class ArtifactPreviewResult:
    """Immutable sandboxed preview response for one confined artifact file."""

    path: str
    filename: str
    size: int
    truncated: bool
    content: str
    preview_kind: PreviewKind
    renderable: bool
    default_mode: PreviewMode
    sandboxed_srcdoc: str | None
    inlined_assets: Mapping[str, int]
    artifact_metadata: Mapping[str, Any]
    csp_policy: str

    def to_dict(self) -> dict[str, Any]:
        """Serializes this preview into a JSON-ready dictionary."""
        return {
            "path": self.path,
            "filename": self.filename,
            "size": self.size,
            "truncated": self.truncated,
            "content": self.content,
            "preview_kind": self.preview_kind,
            "renderable": self.renderable,
            "default_mode": self.default_mode,
            "sandboxed_srcdoc": self.sandboxed_srcdoc,
            "inlined_assets": dict(self.inlined_assets),
            "artifact_metadata": dict(self.artifact_metadata),
            "csp_policy": self.csp_policy,
        }
