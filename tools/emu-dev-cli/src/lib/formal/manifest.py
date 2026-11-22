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
"""Pure single-sourced verifier boundary, deferred guard, and hygiene facade."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from itertools import chain
from typing import Final

from lib.commit_file_provider import glob_match_posix
from lib.formal.manifest_monotonic import (
    FORMAL_SPEC_EXTENSIONS,
    FORMAL_SPEC_FILENAMES,
    VERIFICATION_MANIFEST_PATH,
    merge_monotonic_manifests,
    normalize_manifest_path,
)
from lib.formal.spec_diff_scanner import stanza_mentions_formal_path
from lib.formal.spec_hygiene import (
    FormalHygieneProvider,
    FormalHygieneViolation,
    FormalSpecHygieneResult,
    check_formal_spec_hygiene,
)

__PURE_ZERO_IO__: Final[bool] = True

OPT_IN_ABSENT_ALLOWED_GLOBS: Final[frozenset[str]] = frozenset(
    {"docs/verification/**"})

LANE_DEFERRED_GUARD_SURFACES: Final[tuple[tuple[str, str], ...]] = (
    ("tests/plugin_bundle_test.py", "src/install/plugin_bundle.py"),
    ("tests/plugin_bundle_loader_contract_test.py",
     "src/install/plugin_bundle.py"),
    ("harness/plugin/skills/**", "src/install/pstack_bundle_sync.py"),
    ("harness/plugin/third_party/**", "src/install/pstack_bundle_sync.py"),
    ("tests/pstack_bundle_sync_test.py", "src/install/pstack_bundle_sync.py"),
    ("tests/harness_plugin_bundle_hygiene_test.py",
     "src/install/pstack_bundle_sync.py"),
    ("tests/plugin_bundle_installer_test.py",
     "src/install/plugin_bundle_installer.py"),
    ("tests/user_home_fs_test.py", "src/install/user_home_fs.py"),
    ("tests/pstack_skills_preference_test.py",
     "src/install/pstack_skills_preference.py"),
)

PROTECTED_GUARD_TEST_GLOBS: Final[tuple[str, ...]] = (
    "tests/core/**",
    "tests/formal/**",
    "tests/commit_dialects_test.py",
    "tests/gerrit_mutation_guardrails_test.py",
    "tests/gerrit_policy_test.py",
    "tests/harness_developer_contract_test.py",
    "tests/plugin_bundle_test.py",
    "tests/plugin_bundle_loader_contract_test.py",
    "tests/pstack_bundle_sync_test.py",
    "tests/harness_plugin_bundle_hygiene_test.py",
    "tests/plugin_bundle_installer_test.py",
    "tests/user_home_fs_test.py",
    "tests/pstack_skills_preference_test.py",
    "tests/commands/test_formal_*_test.py",
)

VERIFIER_SELF_MODIFICATION_GLOBS: Final[tuple[str, ...]] = (
    "BUILD.bazel",
    "install.py",
    "AGENTS.md",
    "skills/**",
    "src/__main__.py",
    "src/launcher.cpp",
    "src/core/**",
    "src/clients/**",
    "src/install/**",
    "src/lib/__init__.py",
    "src/lib/formal/**",
    "src/lib/refactoring/**",
    "src/lib/agent_dispatcher.py",
    "src/lib/ath_api.py",
    "src/lib/bazel.py",
    "src/lib/commit_*.py",
    "src/lib/compiler_oracle.py",
    "src/lib/dependency_graph*.py",
    "src/lib/f1_test_actions.py",
    "src/lib/gerrit_api.py",
    "src/lib/gerrit_policy.py",
    "src/lib/gerrit_upload.py",
    "src/lib/git_*.py",
    "src/lib/goldfish_libs_catalog.py",
    "src/lib/level1_engine.py",
    "src/lib/repo_manifest*.py",
    "src/lib/resultstore_api.py",
    "src/lib/source_config.py",
    "src/lib/target_resolver.py",
    "src/lib/tidy_*.py",
    "src/lib/wiki_doc_*.py",
    "src/lib/workflow_*.py",
    "src/lib/working_tree_file_provider.py",
    "src/lib/worktree_fs_io.py",
    "src/commands/__init__.py",
    "src/commands/source_directory.py",
    "src/commands/workflow/**",
    "src/commands/formal/**",
    "src/commands/harness/**",
    "src/commands/mcp/**",
    "src/commands/gerrit/**",
    "src/commands/flakiness/__init__.py",
    "src/commands/flakiness/common.py",
    "src/commands/flakiness/fix.py",
    "src/commands/flakiness/options.py",
    "src/commands/flakiness/reproduce.py",
    "src/commands/flakiness/stress.py",
    "src/commands/tidy/__init__.py",
    "src/commands/tidy/fix_cmd.py",
    "src/commands/tidy/tx_helpers.py",
    "src/templates/gerrit_ui_polygerrit.html",
    "src/templates/gerrit_ui_react.bundle.js",
    "src/ui/gerrit/**",
    "harness/plugin/README.md",
    "harness/plugin/*.json",
    "harness/plugin/agents/**",
    "harness/plugin/assets/**",
    "harness/plugin/rules/**",
    "harness/plugin/sidecars/**",
    "harness/plugin/skills/**",
    "harness/plugin/third_party/**",
    "workflows/__init__.py",
    "workflows/core/**",
    "workflows/common/**",
    "workflows/ui/**",
    "workflows/create_commit/**",
    "workflows/amend_commit/**",
    "workflows/repo_upload/**",
    "workflows/address_review/**",
    "workflows/address_review_local/**",
    "workflows/review_swarm/**",
    "workflows/review_duplication/**",
    "workflows/review_modularity/**",
    "workflows/review_control_flow/**",
    "workflows/review_constants/**",
    "workflows/review_unicode/**",
    "workflows/test_driven_bug_fixer/**",
    "workflows/human_verify/**",
    "tests/testlib/**",
)

BASE_GATE_CLOSURE_ENTRYPOINTS: Final[frozenset[str]] = frozenset({
    "src/commands/flakiness/fix.py",
    "src/commands/gerrit/stack/pre_upload_checks.py",
    "src/commands/harness/code_guardrails.py",
    "src/commands/harness/concurrency_test_check.py",
    "src/commands/harness/gerrit_mutation_guardrails.py",
    "src/commands/harness/guardrails.py",
    "src/commands/harness/review_gate_v2.py",
    "src/commands/harness/review_swarm.py",
    "src/commands/harness/upload_guardrails.py",
    "src/commands/tidy/fix_cmd.py",
})

GATE_BOUNDARY_STOP_NODES: Final[frozenset[str]] = frozenset({
    "src/commands/__init__.py",
    "src/commands/flakiness/__init__.py",
    "src/commands/gerrit/__init__.py",
    "src/commands/mcp/__init__.py",
    "src/commands/tidy/__init__.py",
    "src/core/command.py",
    "src/core/context.py",
    "src/core/dispatcher.py",
    "src/core/process.py",
})

PURE_BASE_UTILITY_LEAVES: Final[frozenset[str]] = frozenset({
    "src/core/errors.py",
    "src/core/events.py",
    "src/core/poller.py",
    "src/lib/logging_config.py",
    "src/lib/output.py",
    "src/lib/path_utils.py",
    "src/lib/version.py",
    "src/lib/workspace.py",
})


@dataclass(frozen=True)
class ProtectedPackageBoundary:
    """Single-sourced subtree-scoped verifier self-modification boundary."""

    included_subtree_globs: tuple[str, ...] = VERIFIER_SELF_MODIFICATION_GLOBS
    guard_test_globs: tuple[str, ...] = PROTECTED_GUARD_TEST_GLOBS
    opt_in_absent_allowed_globs: frozenset[str] = OPT_IN_ABSENT_ALLOWED_GLOBS
    deferred_guard_surfaces: tuple[tuple[str, str],
                                   ...] = LANE_DEFERRED_GUARD_SURFACES

    def __post_init__(self) -> None:
        object.__setattr__(self, "included_subtree_globs",
                           tuple(self.included_subtree_globs))
        object.__setattr__(self, "guard_test_globs",
                           tuple(self.guard_test_globs))
        object.__setattr__(self, "opt_in_absent_allowed_globs",
                           frozenset(self.opt_in_absent_allowed_globs))
        object.__setattr__(
            self, "deferred_guard_surfaces",
            tuple((s, c) for s, c in self.deferred_guard_surfaces))

    def all_protected_globs(self) -> tuple[str, ...]:
        """Returns all protected subtree, guard-test, and opt-in globs."""
        return (*self.included_subtree_globs, *self.guard_test_globs,
                *sorted(self.opt_in_absent_allowed_globs))

    def matches(self, raw_path: str | None) -> bool:
        """Returns True when `raw_path` sits inside the verifier boundary."""
        if not raw_path or raw_path == "/dev/null":
            return False
        norm = normalize_manifest_path(raw_path)
        return any(
            glob_match_posix(norm, pat) for pat in chain(
                self.included_subtree_globs,
                self.guard_test_globs,
                self.opt_in_absent_allowed_globs,
            ))


_DEFAULT_PROTECTED_BOUNDARY: Final[ProtectedPackageBoundary] = (
    ProtectedPackageBoundary())


def default_protected_boundary() -> ProtectedPackageBoundary:
    """Returns the canonical `ProtectedPackageBoundary` instance."""
    return _DEFAULT_PROTECTED_BOUNDARY


def is_verifier_self_modification_path(
    raw_path: str | None,
    *,
    boundary: ProtectedPackageBoundary | None = None,
) -> bool:
    """Returns True when `raw_path` matches the verifier protection boundary."""
    return (boundary or default_protected_boundary()).matches(raw_path)


def find_unmatched_manifest_globs(
    repo_paths: Iterable[str],
    *,
    boundary: ProtectedPackageBoundary | None = None,
) -> tuple[str, ...]:
    """Returns registered globs lacking live files (skipping deferred)."""
    active = boundary or default_protected_boundary()
    normalized = frozenset(normalize_manifest_path(p) for p in repo_paths)
    deferred = {
        pat: normalize_manifest_path(creator)
        for pat, creator in active.deferred_guard_surfaces
    }
    unmatched: list[str] = []
    for pat in (*active.included_subtree_globs, *active.guard_test_globs):
        if pat in active.opt_in_absent_allowed_globs:
            continue
        if any(glob_match_posix(p, pat) for p in normalized):
            continue
        creator = deferred.get(pat)
        if creator is not None and creator not in normalized:
            continue
        unmatched.append(pat)
    return tuple(unmatched)


__all__ = [
    "BASE_GATE_CLOSURE_ENTRYPOINTS",
    "FORMAL_SPEC_EXTENSIONS",
    "FORMAL_SPEC_FILENAMES",
    "FormalHygieneProvider",
    "FormalHygieneViolation",
    "FormalSpecHygieneResult",
    "GATE_BOUNDARY_STOP_NODES",
    "LANE_DEFERRED_GUARD_SURFACES",
    "OPT_IN_ABSENT_ALLOWED_GLOBS",
    "PROTECTED_GUARD_TEST_GLOBS",
    "PURE_BASE_UTILITY_LEAVES",
    "ProtectedPackageBoundary",
    "VERIFICATION_MANIFEST_PATH",
    "VERIFIER_SELF_MODIFICATION_GLOBS",
    "check_formal_spec_hygiene",
    "default_protected_boundary",
    "find_unmatched_manifest_globs",
    "is_verifier_self_modification_path",
    "merge_monotonic_manifests",
    "normalize_manifest_path",
    "stanza_mentions_formal_path",
]
