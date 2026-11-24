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
"""Pure zero-I/O declarative architecture ratchet policies for emu-dev-cli.

Formatted one sorted entry per line so downstream CLs can remove debt entries
without rebase conflicts, and written strictly as restricted literals so
`extract_literal_ratchet_spec` parses historical blobs without `eval`/`exec`.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

from core.architecture_ast import (
    CanonicalModuleResolver,
    DEFAULT_SEARCH_ROOTS,
    analyze_python_source,
)
from core.architecture_eval import (
    eval_pure_policy_ast,
    extract_literal_ratchet_spec,
    extract_module_policy_markers,
    extract_package_all_exports,
)
from core.architecture_types import (
    DEFAULT_MAX_FILE_LOC,
    DYNAMIC_IMPORTLIB_ATTRS,
    FORBIDDEN_PATHLIB_CLASSES,
    FORBIDDEN_STDLIB_IO_MODULES,
    FORBIDDEN_ZERO_IO_BUILTINS,
    FileAstReport,
    LIBRARY_DIR_PREFIXES,
    LayerImportPolicy,
    ModulePolicyMarkers,
    ResolvedImportEdge,
    SUBPROCESS_CALL_ATTRS,
    SYS_PATH_MUTATION_ATTRS,
    assert_exact_ratchet_tightness,
    find_ceiling_violations,
    find_exact_ratchet_mismatches,
    find_oversized_file_violations,
)
from core.architecture_validators import (
    find_non_docstring_token_hits,
    policy_matches_file,
    validate_layer_imports,
    validate_pure_zero_io_module,
)

__PURE_ZERO_IO__: Final[bool] = True

# Aggregate upper caps across the four discrete debt-ratchet maps.
AUTHORIZED_ADAPTER_CEILING_CAPS: Final[Mapping[str, int]] = MappingProxyType({
    "ALL_EXIT_CEILINGS": 24,
    "LIBRARY_EXIT_CEILINGS": 0,
    "RAW_SUBPROCESS_CEILINGS": 43,
    "SYS_PATH_MUTATION_CEILINGS": 10,
})

# Closed allowlist of modules permitted to perform dynamic bootstrap loading.
AUTHORIZED_DYNAMIC_BOOTSTRAP_PATHS: Final[frozenset[str]] = frozenset({
    "harness/plugin/sidecars/aemu_gerrit_ui/server.py",
    "harness/plugin/sidecars/aemu_harness_ui/server.py",
    "src/install/installer.py",
})

# Pre-existing Layer-4 command loaders using importlib/__import__.
LEGACY_COMMAND_DYNAMIC_IMPORT_PATHS: Final[frozenset[str]] = frozenset({
    "src/commands/crash/advisor.py",
    "src/commands/fetch_build.py",
    "src/commands/update_cmd.py",
    "src/commands/update_prebuilt.py",
})

# Retired legacy facades/modules that must never be reintroduced.
RETIRED_PATHS: Final[frozenset[str]] = frozenset({
    "src/commands/harness/goldfish_libs.py",
    "src/commands/harness/shell_segments.py",
    "src/lib/agent.py",
    "src/lib/android_build_client.py",
    "src/lib/batched_engine.py",
    "src/lib/buganizer.py",
    "src/lib/diagnostics.py",
    "src/lib/oauth.py",
    "src/lib/patch_verifier.py",
    "src/lib/perf_runner.py",
    "src/lib/planner.py",
    "workflows/amend_commit/extract_change_id.py",
    "workflows/amend_commit/get_base_commit.py",
})

# Exact closed set of non-test importers of `commands.source_directory`.
LEGACY_SOURCE_DIRECTORY_IMPORTERS: Final[frozenset[str]] = frozenset({
    "src/__main__.py",
    "src/commands/crash/autofix.py",
    "src/commands/crash/find_bug.py",
    "src/commands/cts.py",
    "src/commands/docs.py",
    "src/commands/gerrit/sidecar_updater.py",
    "src/commands/init_cmd.py",
    "src/commands/sbom.py",
    "src/commands/tidy/add_cmd.py",
    "src/commands/tidy/check_cmd.py",
    "src/commands/tidy/fix_cmd.py",
    "src/commands/update_cmd.py",
    "src/commands/workflow.py",
    "workflows/ui/server.py",
})

# Exact per-file raw `subprocess.*` call ceilings (`actual == ceiling`).
RAW_SUBPROCESS_CEILINGS: Final[Mapping[str, int]] = MappingProxyType({
    "harness/plugin/sidecars/aemu_harness_ui/server.py": 2,
    "install.py": 2,
    "perf_probe/build_apk.py": 3,
    "src/commands/crash/reproduce.py": 1,
    "src/commands/harness/concurrency_test_check.py": 1,
    "src/commands/harness/terminal_title.py": 2,
    "src/commands/launch.py": 1,
    "src/commands/sbom.py": 2,
    "src/commands/update_cmd.py": 2,
    "src/commands/workflow.py": 2,
    "src/core/process.py": 1,
    "src/core/process_group.py": 1,
    "src/install/installer.py": 2,
    "src/lib/bazel.py": 5,
    "src/lib/corp_sso.py": 3,
    "src/lib/emulator.py": 2,
    "src/lib/mesh.py": 3,
    "src/lib/perf_telemetry.py": 2,
    "src/lib/screencast.py": 1,
    "workflows/address_review/verify_fixes.py": 1,
    "workflows/core/steps.py": 1,
    "workflows/core/yaml_runner.py": 1,
    "workflows/ui/server.py": 2,
})

# Exact per-file `sys.path` mutation ceilings (`actual == ceiling`).
SYS_PATH_MUTATION_CEILINGS: Final[Mapping[str, int]] = MappingProxyType({
    "harness/plugin/sidecars/aemu_gerrit_ui/server.py": 2,
    "install.py": 1,
    "src/__main__.py": 2,
    "src/commands/crash/advisor.py": 2,
    "src/commands/harness/guardrails.py": 1,
    "src/commands/harness/terminal_title.py": 1,
    "src/commands/update_cmd.py": 1,
})

# Library modules under `LIBRARY_DIR_PREFIXES` must never call process exit.
LIBRARY_EXIT_CEILINGS: Final[Mapping[str, int]] = MappingProxyType({})

# Exact per-file exit call ceilings (`sys.exit`/`exit`/`quit`/`os._exit`).
ALL_EXIT_CEILINGS: Final[Mapping[str, int]] = MappingProxyType({
    "install.py": 2,
    "perf_probe/build_apk.py": 1,
    "src/__main__.py": 4,
    "workflows/address_review/prepare_review_batch.py": 1,
    "workflows/address_review/verify_fixes.py": 1,
    "workflows/address_review/verify_upload_and_resolve.py": 1,
    "workflows/analyze_build_times/verify_report.py": 1,
    "workflows/bug_to_markdown/verify_bug_markdown.py": 2,
    "workflows/compare_perf/prepare_perf_batch.py": 1,
    "workflows/compare_perf/verify_perf_report.py": 1,
    "workflows/compare_perf/verify_perf_run.py": 1,
    "workflows/core/yaml_runner.py": 2,
    "workflows/hello_world_joke_rating/verify_joke_rating.py": 2,
    "workflows/test_driven_bug_fixer/detect_env.py": 1,
    "workflows/test_driven_bug_fixer/verify_compile.py": 1,
    "workflows/triage_crashes/prepare_triage_batch.py": 1,
    "workflows/triage_crashes/verify_triage_batch.py": 1,
})

# Closed legacy debt-complement set excluded from `layer2_lib`.
# Every existing/new clean `src/lib/*.py` outside this set and `src/lib/formal/`
# is automatically governed by `layer2_lib` with zero policy-file edits.
LEGACY_UNRATCHETED_LIB_MODULES: Final[frozenset[str]] = frozenset({
    "src/lib/agent_dispatcher.py",
    "src/lib/ai_patch_generator.py",
    "src/lib/ath_api.py",
    "src/lib/avd.py",
    "src/lib/bazel.py",
    "src/lib/build_profile_analyzer.py",
    "src/lib/compiler_oracle.py",
    "src/lib/emulator.py",
    "src/lib/f1_test_actions.py",
    "src/lib/gerrit_api.py",
    "src/lib/git_transaction.py",
    "src/lib/level1_engine.py",
    "src/lib/markdown.py",
    "src/lib/mesh.py",
    "src/lib/output.py",
    "src/lib/perf/__init__.py",
    "src/lib/perf/adb.py",
    "src/lib/perf/catalog.py",
    "src/lib/perf/compare.py",
    "src/lib/perf/guest_settle.py",
    "src/lib/perf/render.py",
    "src/lib/perf/session.py",
    "src/lib/perf/stats.py",
    "src/lib/perf/target_resolver.py",
    "src/lib/perf/workloads/__init__.py",
    "src/lib/perf/workloads/adb_transfer.py",
    "src/lib/perf/workloads/base.py",
    "src/lib/perf/workloads/cold_boot.py",
    "src/lib/perf/workloads/display.py",
    "src/lib/perf/workloads/idle.py",
    "src/lib/perf/workloads/probe.py",
    "src/lib/perf/workloads/registry.py",
    "src/lib/perf/workloads/snapshot.py",
    "src/lib/perf_insights.py",
    "src/lib/perf_probe_client.py",
    "src/lib/perf_telemetry.py",
    "src/lib/prebuilt_updater.py",
    "src/lib/refactoring/__init__.py",
    "src/lib/refactoring/base_engine.py",
    "src/lib/resultstore_api.py",
    "src/lib/screencast.py",
    "src/lib/security.py",
    "src/lib/stability/__init__.py",
    "src/lib/stability/catalog.py",
    "src/lib/stability/forensics.py",
    "src/lib/stability/health.py",
    "src/lib/stability/render.py",
    "src/lib/stability/scenarios.py",
    "src/lib/stability/session.py",
    "src/lib/stacktrace.py",
    "src/lib/target_resolver.py",
    "src/lib/template_engine.py",
    "src/lib/tidy_engine.py",
    "src/lib/tidy_parser.py",
    "src/lib/tidy_prompts.py",
    "src/lib/tidy_runner.py",
    "src/lib/tidy_types.py",
    "src/lib/tidy_utils.py",
    "src/lib/version.py",
    "src/lib/web_security.py",
    "src/lib/workspace.py",
})

# Monotonic non-expanding upper bounds (`actual_loc <= max_loc`) seeded from
# pre-existing > 480-LOC non-test `.py` files (including parallel Lane A caps).
# Unlisted non-test `.py` files must stay <= `DEFAULT_MAX_FILE_LOC` (480).
OVERSIZED_LEGACY_FILE_MAX_LOC: Final[Mapping[str, int]] = MappingProxyType({
    "harness/plugin/sidecars/aemu_harness_ui/server.py": 919,
    "src/clients/agent_runtime_service.py": 712,
    "src/clients/artifact_service.py": 1475,
    "src/clients/buganizer_service.py": 1082,
    "src/clients/chat_service.py": 530,
    "src/clients/f1_sql_client.py": 558,
    "src/commands/build_times/__init__.py": 1069,
    "src/commands/crash/list_crashes.py": 674,
    "src/commands/cts.py": 940,
    "src/commands/docs.py": 1202,
    "src/commands/flakiness/triage.py": 648,
    "src/commands/gerrit/cmd.py": 954,
    "src/commands/gerrit/handlers/ui_handler.py": 1074,
    "src/commands/gerrit/presubmit_targets.py": 667,
    "src/commands/gerrit/services/diff_parser.py": 1419,
    "src/commands/gerrit/services/inline_qa_service.py": 1775,
    "src/commands/gerrit/services/queue_service.py": 2869,
    "src/commands/gerrit/services/vote_submit_service.py": 1846,
    "src/commands/gerrit/sidecar_updater.py": 714,
    "src/commands/gerrit/stack/status.py": 1009,
    "src/commands/gerrit/stack/sync.py": 1433,
    "src/commands/gerrit/stack/watch.py": 582,
    "src/commands/gerrit/stack/watch_service.py": 695,
    "src/commands/harness/__init__.py": 710,
    "src/commands/harness/code_guardrails.py": 587,
    "src/commands/harness/guardrails.py": 790,
    "src/commands/harness/review_gate_v2.py": 623,
    "src/commands/harness/review_swarm.py": 573,
    "src/commands/harness/terminal_title.py": 833,
    "src/commands/launch.py": 540,
    "src/commands/perf/__init__.py": 587,
    "src/commands/sbom.py": 970,
    "src/commands/stability/__init__.py": 672,
    "src/commands/update_prebuilt.py": 564,
    "src/commands/workflow.py": 619,
    "src/core/context.py": 836,
    "src/core/git.py": 912,
    "src/core/process.py": 489,
    "src/install/installer.py": 1151,
    "src/install/pstack_bundle_sync.py": 482,
    "src/lib/ath_api.py": 1227,
    "src/lib/build_profile_analyzer.py": 1280,
    "src/lib/corp_sso.py": 748,
    "src/lib/f1_test_actions.py": 657,
    "src/lib/gerrit_api.py": 1807,
    "src/lib/perf/render.py": 708,
    "src/lib/perf/session.py": 1153,
    "src/lib/perf/target_resolver.py": 628,
    "src/lib/perf_insights.py": 628,
    "src/lib/perf_probe_client.py": 692,
    "src/lib/perf_telemetry.py": 942,
    "src/lib/prebuilt_updater.py": 555,
    "src/lib/resultstore_api.py": 503,
    "src/lib/screencast.py": 564,
    "src/lib/stability/health.py": 1045,
    "src/lib/stability/render.py": 554,
    "src/lib/stability/scenarios.py": 659,
    "src/lib/stability/session.py": 509,
    "workflows/common/git_commit/verifier_cli.py": 855,
    "workflows/core/state_store.py": 718,
    "workflows/core/steps.py": 575,
    "workflows/core/yaml_runner.py": 1231,
    "workflows/ui/server.py": 2320,
})

LAYER_IMPORT_POLICIES: Final[tuple[LayerImportPolicy, ...]] = (
    LayerImportPolicy(
        policy_id="emu_core",
        path_prefixes=(
            "src/clients/",
            "src/core/",
        ),
        allowed_top_level=frozenset({
            "clients",
            "core",
        }),
        allow_stdlib=True,
        scoped_optional_top_level=MappingProxyType({
            "src/clients/oauth.py": frozenset({"google"}),
        }),
        min_matched_files=15,
    ),
    LayerImportPolicy(
        policy_id="lib_no_upward",
        path_prefixes=("src/lib/",),
        forbidden_top_level=frozenset({
            "benchmarks",
            "commands",
            "harness",
            "install",
            "prebuilts",
            "protos",
            "src",
            "targets",
            "workflows",
            "yaml",
        }),
        scoped_optional_top_level=MappingProxyType({
            "src/lib/perf/target_resolver.py": frozenset({"targets"}),
            "src/lib/tidy_parser.py": frozenset({"yaml"}),
            "src/lib/workflow_state_summary.py": frozenset({"yaml"}),
        }),
        min_matched_files=20,
    ),
    LayerImportPolicy(
        policy_id="layer2_lib",
        path_prefixes=("src/lib/",),
        excluded_prefixes=("src/lib/formal/",),
        excluded_exact_paths=LEGACY_UNRATCHETED_LIB_MODULES,
        allowed_top_level=frozenset({
            "clients",
            "core",
            "lib",
        }),
        allow_stdlib=True,
        scoped_optional_top_level=MappingProxyType({
            "src/lib/workflow_state_summary.py": frozenset({"yaml"}),
        }),
        derive_self_dotted_package="lib",
        forbidden_dotted_prefixes=frozenset({"lib.formal"}),
        min_matched_files=4,
    ),
    LayerImportPolicy(
        policy_id="layer3_formal",
        path_prefixes=("src/lib/formal/",),
        allowed_top_level=frozenset({
            "clients",
            "core",
            "lib",
        }),
        allow_stdlib=True,
        inherits_scoped_dotted_from=("layer2_lib",),
        scoped_dotted_allowlists=MappingProxyType({
            "lib": frozenset({"lib.formal"}),
        }),
        allow_empty_until_present=True,
    ),
    LayerImportPolicy(
        policy_id="layer_install",
        path_prefixes=("src/install/",),
        exact_paths=frozenset({"install.py"}),
        allowed_top_level=frozenset({
            "clients",
            "core",
            "install",
            "lib",
            "prebuilts",
            "targets",
        }),
        allow_stdlib=True,
        inherits_scoped_dotted_from=("layer2_lib",),
        scoped_dotted_allowlists=MappingProxyType({
            "lib":
                frozenset({
                    "lib.bazel",
                    "lib.output",
                    "lib.version",
                    "lib.workspace",
                }),
        }),
        scoped_optional_top_level=MappingProxyType({
            "src/install/pstack_bundle_transform.py": frozenset({"yaml"}),
        }),
        min_matched_files=2,
    ),
)
