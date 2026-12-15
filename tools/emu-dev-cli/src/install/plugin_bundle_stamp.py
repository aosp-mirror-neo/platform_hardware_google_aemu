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
"""Pure constants, stamp codec, and JSON/manifest validators for `aemu-harness`.

Standard-library imports only, zero filesystem-capable imports or names, zero
`__file__`, and zero import-time side effects.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import hashlib
import json
import re
from typing import Any, Literal, NamedTuple, TypeGuard

EffectiveMode = Literal["bundle", "omit"]
RefreshState = Literal["due", "not_due", "unknown"]
EntryKind = Literal["missing", "symlink", "reparse_point", "dir", "file",
                    "other", "error"]
StampKind = Literal["missing", "malformed", "invalidated", "legacy", "current"]
DecisionOrigin = Literal["probe", "argument"]
SiblingKind = Literal[
    "absent",
    "probe_error",
    "symlink",
    "reparse_point",
    "dir_without_plugin_json",
    "plugin_dir",
    "file",
    "other",
]
InstallOutcome = Literal["installed", "refused", "failed"]

ALLOWED_PLUGIN_JSON_KEYS: frozenset[str] = frozenset({
    "name",
    "version",
    "description",
    "logo",
    "author",
    "suggestedPrompts",
})
UPSTREAM_MANIFEST_RELPATH: str = "third_party/pstack/UPSTREAM.json"
FIRST_PARTY_SHARED_MANIFEST_FILENAME: str = "first_party_shared_manifest.json"
FIRST_PARTY_SHARED_MANIFEST_RELPATH: str = (
    f"skills/{FIRST_PARTY_SHARED_MANIFEST_FILENAME}")
SKILLS_DIR_NAME: str = "skills"
SIBLING_PSTACK_DIR_NAME: str = "pstack"
PLUGIN_JSON_NAME: str = "plugin.json"

WATCHED_CLI_SRC_RELPATHS: tuple[str, ...] = (
    "templates/gerrit_ui_polygerrit.html",
    "templates/gerrit_ui_react.bundle.js",
    "commands/gerrit/ui_server.py",
    "commands/gerrit/handlers/ui_handler.py",
    "commands/gerrit/handlers/ui_request_helpers.py",
    "commands/gerrit/services/ui_assets.py",
    "commands/gerrit/presubmit_targets.py",
    "commands/gerrit/ai_analysis.py",
    "commands/gerrit/ai_analysis_schema.py",
    "commands/gerrit/sidecar_updater.py",
    "commands/harness/formal_receipt_status.py",
    "commands/harness/review_swarm_status.py",
    "core/web/security.py",
    "core/web/router.py",
    "core/web/assets.py",
    "core/web/handler.py",
    "core/web/agent_proxy.py",
    "core/web/asset_inliner.py",
    "core/web/preview_sandbox.py",
    "core/web/preview_sandbox_client.js",
    "core/web/preview_sandbox_css.py",
    "core/web/preview_sandbox_markdown.py",
    "core/web/preview_sandbox_scanners.py",
    "core/web/preview_sandbox_spec.py",
    "core/web/preview_sandbox_tokenizer.py",
    "core/web/whatwg_sandbox_spec.json",
    "core/web/server.py",
    "lib/web_security.py",
)
WATCHED_CLI_UI_ASSET_GLOBS: tuple[tuple[str, str], ...] = (
    ("ui/gerrit/styles", "*.css"),
    ("ui/gerrit/scripts", "*.js"),
    ("ui/gerrit/partials", "*.html"),
)

SKILL_DIR_NAME_RE = re.compile(r"[a-z0-9_]+", re.ASCII)
_CORTEX_VERSION_RE = re.compile(r"[A-Za-z0-9._+-]+", re.ASCII)
_BASE_VERSION_RE = re.compile(r"[A-Za-z0-9._-]+", re.ASCII)
_DIGEST_HEX_RE = re.compile(r"[0-9a-f]{8,64}", re.ASCII)
_LEGACY_HEX_STAMP_RE = re.compile(r"[0-9a-f]{8}", re.ASCII)

EFFECTIVE_MODES: frozenset[EffectiveMode] = frozenset({"bundle", "omit"})
SIBLING_PRESENT_KINDS: frozenset[SiblingKind] = frozenset({
    "symlink",
    "reparse_point",
    "plugin_dir",
})
STAMP_INVALIDATION_SUFFIX: str = "invalidated"
STAMP_DIGEST_HEX_LEN: int = 16
REFRESH_DUE: RefreshState = "due"
REFRESH_NOT_DUE: RefreshState = "not_due"
REFRESH_UNKNOWN: RefreshState = "unknown"
# Fallback where group/other mode bits are rejected, e.g. the x20-backed
# `~/.gemini/config` of Otto capsules, which only accepts 0600 and 0700.
PLUGIN_OWNER_ONLY_EXECUTABLE_MODE: int = 0o700


@dataclass(frozen=True)
class PluginBundleSpec:
    """Static plugin layout, sidecar asset, and permission constants."""

    required_plugin_files: tuple[str, ...]
    sidecar_libs_catalog_relpath: str
    sidecar_web_security_relpath: str
    reusable_libs_catalog: Sequence[Any]
    executable_mode: int = 0o755
    owner_only_executable_mode: int = PLUGIN_OWNER_ONLY_EXECUTABLE_MODE


class BundleProblem(NamedTuple):
    """Structured warning or fatal error recorded during reconciliation."""

    code: str
    path: str
    detail: str


def is_effective_mode(value: object) -> TypeGuard[EffectiveMode]:
    """Returns True iff `value` is a supported effective mode."""
    return isinstance(value, str) and value in EFFECTIVE_MODES


@dataclass(frozen=True)
class PluginInstallStamp:
    """Immutable `<base_version>+<effective_mode>.<bundle_digest>` stamp."""

    base_version: str
    effective_mode: EffectiveMode
    bundle_digest: str

    def __post_init__(self) -> None:
        """Validates stamp fields on construction.

        Raises:
            ValueError: If `base_version`, `effective_mode`, or `bundle_digest`
                violates Cortex stamp formatting constraints.
        """
        if (not isinstance(self.base_version, str) or
                not _BASE_VERSION_RE.fullmatch(self.base_version)):
            raise ValueError(f"Invalid base_version: {self.base_version!r}")
        if not is_effective_mode(self.effective_mode):
            raise ValueError(f"Invalid effective_mode: {self.effective_mode!r}")
        if (not isinstance(self.bundle_digest, str) or
                not _DIGEST_HEX_RE.fullmatch(self.bundle_digest)):
            raise ValueError(f"Invalid bundle_digest: {self.bundle_digest!r}")

    def format(self) -> str:
        """Formats the stamp as a Cortex-compatible plugin version string."""
        return f"{self.base_version}+{self.effective_mode}.{self.bundle_digest}"


class ParsedPluginStamp(NamedTuple):
    """Classification of an installed `plugin.json` `version` field."""

    kind: StampKind
    stamp: PluginInstallStamp | None = None
    base_version: str | None = None
    effective_mode: EffectiveMode | None = None
    reason: str | None = None


class FilteredManifestResult(NamedTuple):
    """Outcome of filtering a parsed `plugin.json` mapping to allowed keys."""

    filtered: dict[str, Any] | None
    base_version: str | None
    problems: tuple[BundleProblem, ...] = ()


def is_valid_skill_dir_name(name: object) -> bool:
    """Returns True iff `name` is a single lowercase snake_case ASCII name."""
    return isinstance(name,
                      str) and SKILL_DIR_NAME_RE.fullmatch(name) is not None


def normalize_skill_dir_slug(name: object) -> str | None:
    """Normalizes kebab/snake skill slugs via `is_valid_skill_dir_name`."""
    if not isinstance(name, str):
        return None
    candidate = name.replace("-", "_")
    return candidate if is_valid_skill_dir_name(candidate) else None


def extract_base_version(raw_version: object) -> str | None:
    """Extracts and validates the base version ahead of `+`.

    Args:
        raw_version: Raw `version` field from `plugin.json`, or `None`.

    Returns:
        `"0.1.0"` when `raw_version` is `None`, the validated base version
        string when well-formed, or `None` when `raw_version` is non-string
        or contains invalid base-version characters.
    """
    if raw_version is None:
        return "0.1.0"
    if not isinstance(raw_version, str):
        return None
    base = raw_version.split("+", 1)[0]
    return base if _BASE_VERSION_RE.fullmatch(base) else None


def format_invalidated_version(base_version: object) -> str:
    """Formats the install-in-progress invalidation sentinel version string."""
    base = extract_base_version(base_version) or "0.1.0"
    return f"{base}+{STAMP_INVALIDATION_SUFFIX}"


def parse_plugin_install_stamp(raw_version: object) -> ParsedPluginStamp:
    """Parses and classifies a `plugin.json` version string without raising."""
    if raw_version is None:
        return ParsedPluginStamp(kind="missing", reason="missing_version")
    if not isinstance(raw_version, str):
        return ParsedPluginStamp(kind="malformed", reason="non_string_version")
    if not _CORTEX_VERSION_RE.fullmatch(raw_version):
        return ParsedPluginStamp(
            kind="malformed",
            reason="invalid_version_chars",
        )
    plus_count = raw_version.count("+")
    if plus_count == 0:
        return ParsedPluginStamp(
            kind="malformed",
            reason="missing_stamp_separator",
        )
    if plus_count > 1:
        return ParsedPluginStamp(
            kind="malformed",
            reason="multiple_stamp_separators",
        )
    base, suffix = raw_version.split("+", 1)
    if not base:
        return ParsedPluginStamp(
            kind="malformed",
            reason="invalid_base_version",
        )
    if not suffix:
        return ParsedPluginStamp(
            kind="malformed",
            base_version=base,
            reason="empty_stamp_suffix",
        )
    if suffix == STAMP_INVALIDATION_SUFFIX:
        return ParsedPluginStamp(
            kind="invalidated",
            base_version=base,
            reason="install_in_progress_sentinel",
        )
    if _LEGACY_HEX_STAMP_RE.fullmatch(suffix):
        return ParsedPluginStamp(
            kind="legacy",
            base_version=base,
            reason="legacy_8hex_stamp",
        )
    mode, sep, digest = suffix.partition(".")
    if (sep == "." and is_effective_mode(mode) and
            _DIGEST_HEX_RE.fullmatch(digest)):
        stamp = PluginInstallStamp(
            base_version=base,
            effective_mode=mode,
            bundle_digest=digest,
        )
        return ParsedPluginStamp(
            kind="current",
            stamp=stamp,
            base_version=base,
            effective_mode=mode,
        )
    return ParsedPluginStamp(
        kind="malformed",
        base_version=base,
        reason="malformed_stamp_suffix",
    )


def compute_plugin_install_stamp(
    base_version: str,
    effective_mode: EffectiveMode,
    digest_parts: Sequence[tuple[str, bytes]],
) -> PluginInstallStamp:
    """Computes a deterministic stamp over mode and sorted digest inputs."""
    hasher = hashlib.sha256()
    mode_bytes = effective_mode.encode("utf-8")
    hasher.update(f"mode:{len(mode_bytes)}:".encode("utf-8") + mode_bytes +
                  b"\n")
    for key, payload in sorted(digest_parts, key=lambda item: item[0]):
        key_bytes = key.encode("utf-8")
        prefix = (f"k:{len(key_bytes)}:".encode("utf-8") + key_bytes +
                  f":v:{len(payload)}:".encode("utf-8"))
        hasher.update(prefix + payload + b"\n")
    return PluginInstallStamp(
        base_version=base_version,
        effective_mode=effective_mode,
        bundle_digest=hasher.hexdigest()[:STAMP_DIGEST_HEX_LEN],
    )


def filter_plugin_manifest(
    raw_manifest: Mapping[str, Any],
    *,
    path: str = PLUGIN_JSON_NAME,
) -> FilteredManifestResult:
    """Filters `plugin.json` to allowed keys and validates base version."""
    raw_version = raw_manifest.get("version")
    base = extract_base_version(raw_version)
    if base is None:
        problem = BundleProblem(
            "invalid_plugin_version",
            path,
            (f"Invalid plugin.json version {raw_version!r}; expected "
             "non-empty string with base version matching [A-Za-z0-9._-]+ "
             "(e.g. '0.1.1')"),
        )
        return FilteredManifestResult(
            filtered=None,
            base_version=None,
            problems=(problem,),
        )
    filtered = {
        key: raw_manifest[key]
        for key in raw_manifest
        if key in ALLOWED_PLUGIN_JSON_KEYS
    }
    filtered["version"] = base
    return FilteredManifestResult(filtered=filtered, base_version=base)


def parse_json_object_text(
    raw_text: str,
    path: str,
) -> dict[str, Any] | BundleProblem:
    """Parses JSON text into a dict without raising.

    Args:
        raw_text: Raw UTF-8 JSON document text.
        path: Display path recorded on error diagnostics.

    Returns:
        The parsed JSON object mapping, or a `BundleProblem` when decoding
        fails or the top-level JSON value is not an object.
    """
    try:
        parsed = json.loads(raw_text)
    except RecursionError as exc:
        return BundleProblem("json_recursion_error", path, str(exc))
    except (ValueError, TypeError) as exc:
        return BundleProblem("invalid_json", path, str(exc))
    if not isinstance(parsed, dict):
        return BundleProblem(
            "json_root_not_object",
            path,
            f"Got {type(parsed).__name__}",
        )
    return parsed
