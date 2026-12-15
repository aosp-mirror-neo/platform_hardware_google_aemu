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
"""Pure skill manifest types, parsers, and conflict resolution.

Standard-library imports plus `install.plugin_bundle_stamp` only, zero
filesystem-capable imports or names, zero `__file__`, and zero import-time side
effects.
"""

from __future__ import annotations

from typing import Any, NamedTuple

from install.plugin_bundle_stamp import (
    FIRST_PARTY_SHARED_MANIFEST_RELPATH,
    SKILLS_DIR_NAME,
    UPSTREAM_MANIFEST_RELPATH,
    BundleProblem,
    EffectiveMode,
    is_valid_skill_dir_name,
    parse_json_object_text,
)


class SkillSlugEntry(NamedTuple):
    """Bijective naming metadata for a single bundled skill directory."""

    upstream_kebab_dir: str | None
    bundled_snake_dir: str
    frontmatter_kebab_name: str


class SkillManifestEntry(NamedTuple):
    """Single parsed skill entry from an upstream or first-party manifest."""

    slug: SkillSlugEntry
    provenance_mode: str = "upstream_verbatim"
    bundle_sha256: str | None = None


class SkillManifest(NamedTuple):
    """Parsed representation of one skill manifest file."""

    entries: tuple[SkillManifestEntry, ...] = ()
    native_skill_dirs: frozenset[str] = frozenset()
    retired_skill_dirs: frozenset[str] = frozenset()
    problems: tuple[BundleProblem, ...] = ()
    present: bool = False
    fatal_problem: BundleProblem | None = None

    @property
    def fatal(self) -> bool:
        """Returns True iff this manifest recorded a fatal parse error."""
        return self.fatal_problem is not None


UpstreamEntry = SkillManifestEntry
UpstreamManifest = SkillManifest


class SkillBundleManifest(NamedTuple):
    """Combined skill reconciliation sets derived from both manifests."""

    upstream: SkillManifest
    first_party: SkillManifest
    upstream_skill_dirs: frozenset[str]
    first_party_shared_skill_dirs: frozenset[str]
    native_skill_dirs: frozenset[str]
    retired_skill_dirs: frozenset[str]
    problems: tuple[BundleProblem, ...]
    fatal_problem: BundleProblem | None = None
    live_pstack_skill_dirs: frozenset[str] = frozenset()

    @property
    def fatal(self) -> bool:
        """Returns True iff either input manifest failed fatally."""
        return self.fatal_problem is not None

    @property
    def colliding_skill_dirs(self) -> frozenset[str]:
        """Returns skill directory names that collide with `pstack`."""
        return (self.upstream_skill_dirs | self.first_party_shared_skill_dirs
                | self.live_pstack_skill_dirs)

    @property
    def active_skill_dirs(self) -> frozenset[str]:
        """Returns all declared active (bundled colliding + native) skill dirs."""
        return (self.upstream_skill_dirs | self.first_party_shared_skill_dirs
                | self.native_skill_dirs)

    def allowed_skill_dirs_for_mode(
        self,
        mode: EffectiveMode,
    ) -> frozenset[str]:
        """Returns skill directories permitted for installation in `mode`."""
        if mode == "omit":
            return self.native_skill_dirs - self.live_pstack_skill_dirs
        return self.active_skill_dirs

    def prune_target_dirs_for_mode(
        self,
        mode: EffectiveMode,
    ) -> frozenset[str]:
        """Returns skill directories that must be pruned in `mode`."""
        if mode == "omit":
            return self.colliding_skill_dirs | self.retired_skill_dirs
        return self.retired_skill_dirs


def _parse_name_list(
    raw_value: Any,
    field: str,
    path: str,
    tag: str,
) -> tuple[frozenset[str], list[BundleProblem], BundleProblem | None]:
    if raw_value is None:
        return frozenset(), [], None
    if not isinstance(raw_value, list):
        fatal_problem = BundleProblem(
            "invalid_manifest_field_type",
            path,
            f"{field} must be a list, got {type(raw_value).__name__}",
        )
        return frozenset(), [fatal_problem], fatal_problem
    names: set[str] = set()
    problems: list[BundleProblem] = []
    for item in raw_value:
        if not is_valid_skill_dir_name(item):
            problems.append(
                BundleProblem(
                    f"invalid_{tag}_skill_name",
                    path,
                    f"Invalid {field}: {item!r}",
                ))
        elif item in names:
            problems.append(
                BundleProblem(
                    f"duplicate_{tag}_skill_name",
                    path,
                    f"Duplicate {field}: {item}",
                ))
        else:
            names.add(item)
    return frozenset(names), problems, None


def _parse_skill_entries(
    raw_value: Any,
    path: str,
    default_provenance: str,
) -> tuple[tuple[SkillManifestEntry, ...], list[BundleProblem], BundleProblem |
           None]:
    if raw_value is None:
        return (), [], None
    if not isinstance(raw_value, list):
        fatal_problem = BundleProblem(
            "invalid_manifest_field_type",
            path,
            f"skills must be a list, got {type(raw_value).__name__}",
        )
        return (), [fatal_problem], fatal_problem
    entries: list[SkillManifestEntry] = []
    seen: set[str] = set()
    problems: list[BundleProblem] = []
    for index, item in enumerate(raw_value):
        if not isinstance(item, dict):
            problems.append(
                BundleProblem(
                    "invalid_skill_entry",
                    path,
                    (f"skills[{index}] must be an object, "
                     f"got {type(item).__name__}"),
                ))
            continue
        bundled_snake = item.get("bundled_snake_dir")
        if not is_valid_skill_dir_name(bundled_snake):
            problems.append(
                BundleProblem(
                    "invalid_skill_name",
                    path,
                    f"Invalid bundled_snake_dir: {bundled_snake!r}",
                ))
            continue
        upstream_kebab = item.get("upstream_kebab_dir")
        frontmatter_kebab = item.get("frontmatter_kebab_name")
        provenance_mode = item.get("provenance_mode", default_provenance)
        bundle_sha256 = item.get("bundle_sha256")
        typed_fields = (
            ("upstream_kebab_dir", upstream_kebab, True),
            ("frontmatter_kebab_name", frontmatter_kebab, True),
            ("bundle_sha256", bundle_sha256, True),
            ("provenance_mode", provenance_mode, False),
        )
        bad_field_info = next(
            ((fname, fval)
             for fname, fval, allow_none in typed_fields
             if (fval is not None or not allow_none) and
             not isinstance(fval, str)),
            None,
        )
        if bad_field_info is not None:
            bad_field, bad_val = bad_field_info
            problems.append(
                BundleProblem(
                    "invalid_entry_field",
                    path,
                    (f"Invalid field '{bad_field}' for skill "
                     f"'{bundled_snake}': expected str, "
                     f"got {type(bad_val).__name__}"),
                ))
        elif bundled_snake in seen:
            problems.append(
                BundleProblem(
                    "duplicate_skill_name",
                    path,
                    f"Duplicate skill: {bundled_snake}",
                ))
        else:
            seen.add(bundled_snake)
            slug = SkillSlugEntry(
                upstream_kebab_dir=upstream_kebab,
                bundled_snake_dir=bundled_snake,
                frontmatter_kebab_name=(frontmatter_kebab or
                                        bundled_snake.replace("_", "-")),
            )
            entries.append(
                SkillManifestEntry(
                    slug=slug,
                    provenance_mode=provenance_mode,
                    bundle_sha256=bundle_sha256,
                ))
    return tuple(entries), problems, None


def _parse_manifest(
    raw_text: str | None,
    path: str,
    default_provenance: str,
    allow_native: bool,
) -> SkillManifest:
    if raw_text is None:
        return SkillManifest(present=False)
    doc = parse_json_object_text(raw_text, path)
    if isinstance(doc, BundleProblem):
        return SkillManifest(
            problems=(doc,),
            present=True,
            fatal_problem=doc,
        )
    entries, entry_problems, entry_fatal = _parse_skill_entries(
        doc.get("skills"),
        path,
        default_provenance,
    )
    retired, retired_problems, retired_fatal = _parse_name_list(
        doc.get("retired_skill_dirs"),
        "retired_skill_dirs",
        path,
        "retired",
    )
    if allow_native:
        native, native_problems, native_fatal = _parse_name_list(
            doc.get("native_skill_dirs"),
            "native_skill_dirs",
            path,
            "native",
        )
    else:
        native, native_problems, native_fatal = frozenset(), [], None
    first_fatal = entry_fatal or native_fatal or retired_fatal
    return SkillManifest(
        entries=entries,
        native_skill_dirs=native,
        retired_skill_dirs=retired,
        problems=tuple(entry_problems + native_problems + retired_problems),
        present=True,
        fatal_problem=first_fatal,
    )


def parse_upstream_manifest(
    raw_text: str | None,
    *,
    path: str = UPSTREAM_MANIFEST_RELPATH,
) -> SkillManifest:
    """Parses `third_party/pstack/UPSTREAM.json` text without raising.

    Args:
        raw_text: Raw UTF-8 manifest text, or `None` when the file is absent.
        path: Display path recorded on `BundleProblem` diagnostics.

    Returns:
        Parsed `SkillManifest` (`present=False` when `raw_text` is `None`).
    """
    return _parse_manifest(
        raw_text,
        path,
        "upstream_verbatim",
        allow_native=False,
    )


def parse_first_party_shared_manifest(
    raw_text: str | None,
    *,
    path: str = FIRST_PARTY_SHARED_MANIFEST_RELPATH,
) -> SkillManifest:
    """Parses `skills/first_party_shared_manifest.json` text without raising.

    Args:
        raw_text: Raw UTF-8 manifest text, or `None` when the file is absent.
        path: Display path recorded on `BundleProblem` diagnostics.

    Returns:
        Parsed `SkillManifest` (`present=False` when `raw_text` is `None`).
    """
    return _parse_manifest(
        raw_text,
        path,
        "aemu_first_party_shared",
        allow_native=True,
    )


def build_skill_bundle_manifest(
    upstream: SkillManifest,
    first_party: SkillManifest,
    *,
    live_pstack_skill_dirs: frozenset[str] = frozenset(),
) -> SkillBundleManifest:
    """Combines upstream, first-party, and live personal `pstack` skill sets."""
    problems: list[BundleProblem] = list(upstream.problems) + list(
        first_party.problems)
    retired = upstream.retired_skill_dirs | first_party.retired_skill_dirs
    raw_upstream = frozenset(
        entry.slug.bundled_snake_dir for entry in upstream.entries)
    raw_first_party = frozenset(
        entry.slug.bundled_snake_dir for entry in first_party.entries)
    for name in sorted((raw_upstream | raw_first_party |
                        first_party.native_skill_dirs) & retired):
        problems.append(
            BundleProblem(
                "active_retired_conflict",
                SKILLS_DIR_NAME,
                f"{name!r} active and retired",
            ))
    upstream_active = raw_upstream - retired
    first_party_active = raw_first_party - retired
    live_active = frozenset(n for n in live_pstack_skill_dirs
                            if n not in retired)
    native_active = first_party.native_skill_dirs - retired
    for name in sorted(upstream_active & first_party_active):
        problems.append(
            BundleProblem(
                "cross_manifest_skill_overlap",
                SKILLS_DIR_NAME,
                f"{name!r} in both manifests",
            ))
    colliding = upstream_active | first_party_active
    for name in sorted(native_active & colliding):
        problems.append(
            BundleProblem(
                "active_native_conflict",
                SKILLS_DIR_NAME,
                f"{name!r} colliding and native",
            ))
    return SkillBundleManifest(
        upstream=upstream,
        first_party=first_party,
        upstream_skill_dirs=upstream_active,
        first_party_shared_skill_dirs=first_party_active,
        native_skill_dirs=native_active - colliding,
        retired_skill_dirs=retired,
        problems=tuple(problems),
        fatal_problem=upstream.fatal_problem or first_party.fatal_problem,
        live_pstack_skill_dirs=live_active,
    )
