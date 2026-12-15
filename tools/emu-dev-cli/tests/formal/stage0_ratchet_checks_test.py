#!/usr/bin/env python3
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
"""1:1 unit tests for `stage0_ratchet_checks`, `stage0_ratchet_io`,
`policy_ratchet_compare`, `layer_policy_compare`, and `marker_ratchet_compare`.
"""

from __future__ import annotations

import ast
from pathlib import Path
import subprocess
import tempfile
import unittest

from core.architecture_ast import CanonicalModuleResolver, analyze_python_source
from core.architecture_validators import validate_pure_zero_io_module
from lib.commit_file_provider import (
    CommitFileProviderError,
    GitBlobCommitFileProvider,
    TreeDiffEntry,
    WORKING_TREE_REF,
)
from lib.formal import (
    marker_ratchet_compare as mrc,
    policy_ast_eval as pae,
    policy_ratchet_compare as prc,
    stage0_ratchet_checks as src_mod,
)
from testlib.commit_provider_fakes import InMemoryCommitFileProvider
from testlib.git_repo import TempGitRepo

REPO_ROOT: Path = Path(__file__).absolute().parents[2]

_BASE_POLICY = """
from types import MappingProxyType
__PURE_ZERO_IO__ = True
AUTHORIZED_ADAPTER_CEILING_CAPS = MappingProxyType({
    "ALL_EXIT_CEILINGS": 3,
    "LIBRARY_EXIT_CEILINGS": 0,
    "RAW_SUBPROCESS_CEILINGS": 4,
    "SYS_PATH_MUTATION_CEILINGS": 2,
})
AUTHORIZED_DYNAMIC_BOOTSTRAP_PATHS = frozenset({"src/install/boot.py"})
LEGACY_COMMAND_DYNAMIC_IMPORT_PATHS = frozenset({"src/commands/dyn.py"})
RETIRED_PATHS = frozenset({"src/lib/legacy_old.py"})
LEGACY_SOURCE_DIRECTORY_IMPORTERS = frozenset({"src/commands/a.py", "src/commands/b.py"})
LEGACY_UNRATCHETED_LIB_MODULES = frozenset({"src/lib/u1.py", "src/lib/u2.py"})
RAW_SUBPROCESS_CEILINGS = MappingProxyType({"src/lib/a.py": 3, "src/lib/b.py": 1})
SYS_PATH_MUTATION_CEILINGS = MappingProxyType({"src/a.py": 2})
LIBRARY_EXIT_CEILINGS = MappingProxyType({})
ALL_EXIT_CEILINGS = MappingProxyType({"install.py": 3})
OVERSIZED_LEGACY_FILE_MAX_LOC = MappingProxyType({
    "src/lib/big.py": 600,
    "src/lib/med.py": 520,
})
LAYER_IMPORT_POLICIES = (
    LayerImportPolicy(
        policy_id="core_row",
        path_prefixes=("src/core/",),
        exact_paths=frozenset({"install.py"}),
        excluded_prefixes=("src/core/legacy/",),
        excluded_exact_paths=LEGACY_UNRATCHETED_LIB_MODULES,
        allowed_top_level=frozenset({"clients", "core"}),
        forbidden_top_level=frozenset({"commands", "workflows"}),
        allow_stdlib=False,
        scoped_optional_top_level=MappingProxyType({
            "src/core/opt.py": frozenset({"yaml", "targets"}),
        }),
        scoped_dotted_allowlists=MappingProxyType({
            "core": frozenset({"core.a", "core.b"}),
        }),
        inherits_scoped_dotted_from=("base_row",),
        derive_self_dotted_package="core",
        forbidden_dotted_prefixes=frozenset({"lib.formal"}),
        min_matched_files=5,
        allow_empty_until_present=False,
    ),
)
"""

_BASE_MANIFEST = """
RETIRED_PATHS = frozenset({"src/lib/old.py"})
BASE_GATE_CLOSURE_ENTRYPOINTS = frozenset({
    "src/lib/formal/stage0_ratchet_checks.py",
    "src/lib/formal/other.py",
})
PROTECTED_GUARD_TEST_GLOBS = frozenset({
    "tests/core/architecture_ratchet_test.py",
    "tests/formal/*_test.py",
})
VERIFIER_SELF_MODIFICATION_GLOBS = ProtectedPackageBoundary(
    included_subtree_globs=("src/core/**", "src/lib/formal/**"),
)
"""


class _DiffStubProvider(InMemoryCommitFileProvider):
    """In-memory provider returning configured `TreeDiffEntry` lists."""

    def __init__(
        self,
        entries: tuple[TreeDiffEntry, ...],
        *,
        fail_read_paths: frozenset[str] = frozenset(),
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self._entries = entries
        self._fail_read_paths = fail_read_paths

    def diff_trees(self, tree_a, tree_b, *, detect_renames=True, detect_copies=False):
        del tree_a, tree_b, detect_renames, detect_copies
        return self._entries

    def read_pre_image(self, commit_sha: str, rel_path: str, *, encoding_errors: str = "replace") -> str | None:
        if rel_path in self._fail_read_paths:
            raise CommitFileProviderError(f"CAT_FILE_TIMEOUT reading {rel_path}")
        return super().read_pre_image(commit_sha, rel_path, encoding_errors=encoding_errors)

    def read_post_image(self, commit_sha: str, rel_path: str, *, encoding_errors: str = "replace") -> str | None:
        if rel_path in self._fail_read_paths:
            raise CommitFileProviderError(f"CAT_FILE_TIMEOUT reading {rel_path}")
        return super().read_post_image(commit_sha, rel_path, encoding_errors=encoding_errors)


class _SingleCommitDiffStub(_DiffStubProvider):
    """Non-`GitBlobCommitFileProvider` implementing `diff_commit`."""

    def __init__(self, entries: tuple[TreeDiffEntry, ...], **kwargs) -> None:
        super().__init__((), **kwargs)
        self._commit_entries = entries
        self.diff_commit_called = False

    def diff_commit(self, commit_sha: str, *, detect_renames=True, detect_copies=False):
        del commit_sha, detect_renames, detect_copies
        self.diff_commit_called = True
        return self._commit_entries


class ModuleHygieneAndNoManifestImportTest(unittest.TestCase):
    """Confirms purity markers and zero runtime imports of `lib.formal.manifest`."""

    def _assert_no_manifest_import_node(self, node: ast.AST, rel: str) -> None:
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            names = [alias.name for alias in node.names]
            is_abs = mod == "lib.formal.manifest" or mod.endswith(".manifest")
            is_rel = node.level > 0 and (
                mod == "manifest" or mod.endswith(".manifest")
                or "manifest" in names)
            is_pkg = mod in ("lib.formal", "src.lib.formal") and "manifest" in names
            self.assertFalse(
                is_abs or is_rel or is_pkg,
                f"{rel} must not import manifest: "
                f"level={node.level} module={node.module!r} names={names!r}",
            )
            return
        if isinstance(node, ast.Import):
            for alias in node.names:
                self.assertNotIn("manifest", alias.name, rel)

    def _assert_no_manifest_import_and_pure(self, rel: str) -> None:
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        tree = ast.parse(text, filename=rel)
        for node in ast.walk(tree):
            self._assert_no_manifest_import_node(node, rel)
        markers = pae.extract_module_ratchet_markers(text, filename=rel)
        self.assertTrue(markers.ok, f"{rel}: {markers.errors}")
        if markers.markers.pure_zero_io:
            self.assertEqual(validate_pure_zero_io_module(text, rel), [], rel)

    @staticmethod
    def _formal_runtime_closure(roots: set[str], formal_modules: list[str]) -> set[str]:
        """Returns `formal_modules` imported at runtime, transitively, from `roots`."""
        sources = {
            rel: (REPO_ROOT / rel).read_text(encoding="utf-8") for rel in formal_modules
        }
        resolver = CanonicalModuleResolver(frozenset(sources))
        closure: set[str] = set()
        pending = sorted(roots)
        while pending:
            rel = pending.pop()
            if rel in closure:
                continue
            closure.add(rel)
            report = analyze_python_source(sources[rel], rel_path=rel, resolver=resolver)
            runtime_edges = (
                edge for edge in report.import_edges if not edge.in_type_checking
            )
            for edge in runtime_edges:
                pending.extend(edge.canonical_target_paths)
        return closure

    def test_no_runtime_import_of_manifest_and_purity(self) -> None:
        pure_modules = (
            "src/lib/formal/policy_ast_types.py",
            "src/lib/formal/policy_ast_fold.py",
            "src/lib/formal/policy_ast_scan_state.py",
            "src/lib/formal/policy_ast_scan.py",
            "src/lib/formal/policy_ast_eval.py",
            "src/lib/formal/build_bazel_anchors_extract.py",
            "src/lib/formal/build_bazel_anchors_guards.py",
            "src/lib/formal/build_bazel_anchors.py",
            "src/lib/formal/layer_policy_compare.py",
            "src/lib/formal/marker_ratchet_compare.py",
            "src/lib/formal/policy_ratchet_compare.py",
            "src/lib/formal/stage0_ratchet_paths.py",
            "src/lib/formal/reliability_checks_types.py",
            "src/lib/formal/reliability_checks_catalog.py",
            "src/lib/formal/reliability_checks.py",
            "src/lib/formal/skip_sleep_clike_mask.py",
            "src/lib/formal/skip_sleep_patterns.py",
            "src/lib/formal/skip_sleep_masking.py",
            "src/lib/formal/skip_sleep_guardrails.py",
        )
        for rel in pure_modules:
            with self.subTest(pure_rel=rel):
                src = (REPO_ROOT / rel).read_text(encoding="utf-8")
                self.assertEqual(validate_pure_zero_io_module(src, rel), [], rel)

        formal_dir = REPO_ROOT / "src/lib/formal"
        all_formal = sorted(
            p.relative_to(REPO_ROOT).as_posix() for p in formal_dir.glob("*.py")
        )
        ratchet_modules = set(pure_modules) | {
            "src/lib/formal/stage0_ratchet_io.py",
            "src/lib/formal/stage0_ratchet_checks.py",
        }
        # Ensure dynamic coverage also enforces purity/no-manifest on any split module
        # imported at runtime; unrelated gate modules may consume the live manifest.
        checked_no_manifest = sorted(
            self._formal_runtime_closure(ratchet_modules, all_formal)
        )
        for rel in checked_no_manifest:
            with self.subTest(manifest_check=rel):
                self._assert_no_manifest_import_and_pure(rel)

        s0_src = (REPO_ROOT / "src/lib/formal/stage0_ratchet_checks.py").read_text(
            encoding="utf-8")
        mk = pae.extract_module_ratchet_markers(s0_src)
        self.assertTrue(mk.ok and mk.markers.gate_closure_entrypoint)


class ArchitecturePoliciesRatchetTest(unittest.TestCase):
    """Tests `compare_architecture_policies` monotonicity and lattice rules."""

    def test_valid_tightening_and_live_policy_roundtrip(self) -> None:
        live = (REPO_ROOT / "src/core/architecture_policies.py").read_text(
            encoding="utf-8")
        self.assertEqual(prc.compare_architecture_policies(live, live), ())

        post = _BASE_POLICY.replace(
            '"RAW_SUBPROCESS_CEILINGS": 4,', '"RAW_SUBPROCESS_CEILINGS": 3,',
        ).replace(
            '"src/lib/a.py": 3,', '"src/lib/a.py": 2,',
        ).replace(
            '"src/lib/big.py": 600,', '"src/lib/big.py": 580,',
        ).replace(
            '"src/lib/med.py": 520,\n', "",
        ).replace(
            '"src/lib/u2.py"', "",
        ).replace(
            '"src/lib/u1.py", ', '"src/lib/u1.py"',
        ).replace(
            '"src/commands/b.py"', "",
        ).replace(
            '"src/commands/a.py", ', '"src/commands/a.py"',
        ).replace(
            '"targets"', "",
        ).replace(
            '"yaml", ', '"yaml"',
        ).replace(
            'RETIRED_PATHS = frozenset({"src/lib/legacy_old.py"})',
            'RETIRED_PATHS = frozenset({"src/lib/legacy_old.py", "src/lib/med.py"})',
        )
        post = post.replace(
            "        allow_empty_until_present=False,\n    ),\n)",
            "        allow_empty_until_present=False,\n    ),\n"
            "    LayerImportPolicy(policy_id='new_tight_row'),\n)",
        )
        self.assertEqual(prc.compare_architecture_policies(_BASE_POLICY, post), ())

    def test_ceiling_maps_increase_add_drop_and_rename_transfers(self) -> None:
        raised = _BASE_POLICY.replace('"src/lib/b.py": 1', '"src/lib/b.py": 2')
        codes = {v.code for v in prc.compare_architecture_policies(_BASE_POLICY, raised)}
        self.assertIn("RATCHET_CEILING_SUM_INCREASED", codes)
        self.assertIn("RATCHET_CEILING_INCREASED", codes)
        self.assertIn("RATCHET_CEILING_SUM_EXCEEDS_CAP", codes)

        shifted = _BASE_POLICY.replace(
            '"src/lib/a.py": 3, "src/lib/b.py": 1',
            '"src/lib/a.py": 2, "src/lib/b.py": 1, "src/lib/new.py": 1',
        )
        self.assertEqual(
            [v.code for v in prc.compare_architecture_policies(_BASE_POLICY, shifted)],
            ["RATCHET_CEILING_ENTRY_ADDED"],
        )

        renamed = _BASE_POLICY.replace('"src/lib/a.py": 3', '"src/lib/a_moved.py": 2')
        self.assertEqual(
            prc.compare_architecture_policies(
                _BASE_POLICY,
                renamed,
                renamed_paths={
                    "tools/emu-dev-cli/src/lib/a.py":
                        "tools/emu-dev-cli/src/lib/a_moved.py"
                },
            ),
            (),
        )

        renamed_up = _BASE_POLICY.replace('"src/lib/a.py": 3', '"src/lib/a_moved.py": 4')
        codes = {
            v.code for v in prc.compare_architecture_policies(
                _BASE_POLICY,
                renamed_up,
                renamed_paths={"src/lib/a.py": "src/lib/a_moved.py"},
            )
        }
        self.assertIn("RATCHET_CEILING_INCREASED", codes)

        bigger = _BASE_POLICY.replace('"src/lib/big.py": 600', '"src/lib/big.py": 601')
        self.assertEqual(
            [v.code for v in prc.compare_architecture_policies(_BASE_POLICY, bigger)],
            ["RATCHET_CEILING_INCREASED"],
        )
        added_loc = _BASE_POLICY.replace(
            '"src/lib/med.py": 520,',
            '"src/lib/med.py": 520, "src/lib/brand_new.py": 500,',
        )
        self.assertEqual(
            [v.code for v in prc.compare_architecture_policies(_BASE_POLICY, added_loc)],
            ["RATCHET_CEILING_ENTRY_ADDED"],
        )

        drop_cap = _BASE_POLICY.replace('"LIBRARY_EXIT_CEILINGS": 0,\n', "")
        self.assertEqual(
            [v.code for v in prc.compare_architecture_policies(_BASE_POLICY, drop_cap)],
            ["RATCHET_CAP_KEY_DROPPED"],
        )

    def test_adapter_caps_are_symbolic_and_immune_to_file_renames(self) -> None:
        pre_p = (
            "from types import MappingProxyType\n"
            "AUTHORIZED_ADAPTER_CEILING_CAPS = MappingProxyType({\n"
            '    "RAW_SUBPROCESS_CEILINGS": 10,\n'
            '    "ALL_EXIT_CEILINGS": 5,\n'
            "})\n"
        )
        post_ok = pre_p.replace(
            '"RAW_SUBPROCESS_CEILINGS": 10', '"RAW_SUBPROCESS_CEILINGS": 9'
        )
        self.assertEqual(prc.compare_architecture_policies(pre_p, post_ok), ())

        post_bad = pre_p.replace(
            '"RAW_SUBPROCESS_CEILINGS": 10', '"RAW_SUBPROCESS_CEILINGS": 11'
        )
        bad_codes = {v.code for v in prc.compare_architecture_policies(pre_p, post_bad)}
        self.assertIn("RATCHET_CEILING_INCREASED", bad_codes)
        self.assertIn("RATCHET_CEILING_SUM_INCREASED", bad_codes)

        # A `git mv` rename touching a similarly named file cannot transfer a cap key!
        post_alias = pre_p.replace(
            '"RAW_SUBPROCESS_CEILINGS": 10', '"NEW_FAKE_CAP": 10'
        )
        errs = prc.compare_architecture_policies(
            pre_p,
            post_alias,
            renamed_paths={"RAW_SUBPROCESS_CEILINGS": "NEW_FAKE_CAP"},
        )
        err_codes = {v.code for v in errs}
        self.assertIn("RATCHET_CAP_KEY_DROPPED", err_codes)
        self.assertIn("RATCHET_CEILING_ENTRY_ADDED", err_codes)

    def test_debt_sets_and_retired_paths_and_types(self) -> None:
        exp_boot = _BASE_POLICY.replace(
            '"src/install/boot.py"', '"src/install/boot.py", "src/x.py"')
        self.assertEqual(
            [v.code for v in prc.compare_architecture_policies(_BASE_POLICY, exp_boot)],
            ["RATCHET_DEBT_SET_EXPANDED"],
        )
        mv_boot = _BASE_POLICY.replace(
            '"src/install/boot.py"', '"src/install/boot_v2.py"')
        self.assertEqual(
            prc.compare_architecture_policies(
                _BASE_POLICY, mv_boot,
                renamed_paths={"src/install/boot.py": "src/install/boot_v2.py"},
            ),
            (),
        )
        unretire = _BASE_POLICY.replace(
            'RETIRED_PATHS = frozenset({"src/lib/legacy_old.py"})',
            'RETIRED_PATHS = frozenset()',
        )
        self.assertEqual(
            [v.code for v in prc.compare_architecture_policies(_BASE_POLICY, unretire)],
            ["RATCHET_RETIRED_PATH_REMOVED"],
        )
        no_binding = _BASE_POLICY.replace(
            'LIBRARY_EXIT_CEILINGS = MappingProxyType({})\n', "")
        self.assertEqual(
            [v.code for v in prc.compare_architecture_policies(_BASE_POLICY, no_binding)],
            ["RATCHET_POLICY_BINDING_DROPPED"],
        )
        for bad_snippet in (
            _BASE_POLICY.replace("MappingProxyType({})", "123"),
            _BASE_POLICY.replace('"src/lib/b.py": 1', '"src/lib/b.py": -1'),
            _BASE_POLICY.replace('"src/lib/b.py": 1', '"src/lib/b.py": True'),
            _BASE_POLICY.replace('frozenset({"src/lib/legacy_old.py"})', 'frozenset({1})'),
            _BASE_POLICY.replace(
                "LIBRARY_EXIT_CEILINGS = MappingProxyType({})",
                "LIBRARY_EXIT_CEILINGS = unknown()",
            ),
            _BASE_POLICY + "\nRAW_SUBPROCESS_CEILINGS.clear()\n",
            _BASE_POLICY + "\nhelper_call()\n",
        ):
            with self.subTest(snippet=bad_snippet.splitlines()[-1]):
                errs = prc.compare_architecture_policies(_BASE_POLICY, bad_snippet)
                self.assertGreaterEqual(len(errs), 1)

    def test_layer_import_policy_partial_order_and_scoped_dotted_lattice(self) -> None:
        post_empty = (
            _BASE_POLICY[:_BASE_POLICY.index("LAYER_IMPORT_POLICIES")]
            + "LAYER_IMPORT_POLICIES = ()\n"
        )
        self.assertEqual(
            [v.code for v in prc.compare_architecture_policies(_BASE_POLICY, post_empty)],
            ["RATCHET_POLICY_ROW_DROPPED"],
        )
        post_bad_t = (
            _BASE_POLICY[:_BASE_POLICY.index("LAYER_IMPORT_POLICIES")]
            + "LAYER_IMPORT_POLICIES = ('bad',)\n"
        )
        self.assertEqual(
            [v.code for v in prc.compare_architecture_policies(_BASE_POLICY, post_bad_t)],
            ["RATCHET_POLICY_TYPE_ERROR"],
        )
        post_dup = _BASE_POLICY.replace(
            "        allow_empty_until_present=False,\n    ),\n)",
            "        allow_empty_until_present=False,\n    ),\n"
            "    LayerImportPolicy(policy_id='core_row'),\n)",
        )
        self.assertEqual(
            [v.code for v in prc.compare_architecture_policies(_BASE_POLICY, post_dup)],
            ["RATCHET_POLICY_DUPLICATE_ID"],
        )
        mutations = [
            ('path_prefixes=("src/core/",),', 'path_prefixes=(),'),
            ('exact_paths=frozenset({"install.py"}),', 'exact_paths=frozenset(),'),
            ('excluded_prefixes=("src/core/legacy/",),',
             'excluded_prefixes=("src/core/legacy/", "src/core/new/"),'),
            ('allowed_top_level=frozenset({"clients", "core"}),',
             'allowed_top_level=frozenset(),'),
            ('allowed_top_level=frozenset({"clients", "core"}),',
             'allowed_top_level=frozenset({"clients", "core", "commands"}),'),
            ('forbidden_top_level=frozenset({"commands", "workflows"}),',
             'forbidden_top_level=frozenset({"commands"}),'),
            ('allow_stdlib=False,', 'allow_stdlib=True,'),
            ('"src/core/opt.py": frozenset({"yaml", "targets"}),',
             '"src/core/opt.py": frozenset({"yaml", "targets", "extra"}),'),
            ('"src/core/opt.py": frozenset({"yaml", "targets"}),',
             '"src/core/opt.py": frozenset({"yaml", "targets"}),\n"src/core/new.py": frozenset({"yaml"}),'),
            ('"core": frozenset({"core.a", "core.b"}),',
             '"core": frozenset({"core.a", "core.b", "core.c"}),'),
            # Note: `"core"` alone stays guarded by `derive_self_dotted_package="core"`;
            # clearing `derive_self_dotted_package` or dropping a non-derived key unrestricts it!
            ('derive_self_dotted_package="core",',
             'derive_self_dotted_package="",'),
            ('derive_self_dotted_package="core",',
             'derive_self_dotted_package="lib",'),
            # Adding or dropping unresolved `inherits_scoped_dotted_from` fails closed!
            ('inherits_scoped_dotted_from=("base_row",),',
             'inherits_scoped_dotted_from=("base_row", "other_row"),'),
            ('inherits_scoped_dotted_from=("base_row",),',
             'inherits_scoped_dotted_from=(),'),
            ('forbidden_dotted_prefixes=frozenset({"lib.formal"}),',
             'forbidden_dotted_prefixes=frozenset(),'),
            ('allow_empty_until_present=False,',
             'allow_empty_until_present=True,'),
            ('min_matched_files=5,', 'min_matched_files=4,'),
            ('min_matched_files=5,', 'min_matched_files=-1,'),
        ]
        for old_s, new_s in mutations:
            with self.subTest(old=old_s, new=new_s):
                mod = _BASE_POLICY.replace(old_s, new_s)
                self.assertNotEqual(mod, _BASE_POLICY)
                errs = prc.compare_architecture_policies(_BASE_POLICY, mod)
                self.assertTrue(errs, f"Expected violation for {old_s!r} -> {new_s!r}")

        # Tightening: introducing a brand-new `scoped_dotted_allowlists` key is ALLOWED!
        added_key = _BASE_POLICY.replace(
            '"core": frozenset({"core.a", "core.b"}),',
            '"core": frozenset({"core.a", "core.b"}),\n'
            '            "clients": frozenset({"clients.ok"}),',
        )
        self.assertEqual(prc.compare_architecture_policies(_BASE_POLICY, added_key), ())
        # Reversing that (`clients` removed while `clients` is still in `allowed_top_level`) blocks!
        dropped_clients = prc.compare_architecture_policies(added_key, _BASE_POLICY)
        self.assertEqual([v.code for v in dropped_clients], ["RATCHET_POLICY_WEAKENED"])
        # Dropping explicit `core` allowlist while `derive_self_dotted_package="core"` remains
        # is strictly tighter (removes extra `core.a`/`core.b` exemptions while keeping guard).
        drop_core_only = _BASE_POLICY.replace(
            'scoped_dotted_allowlists=MappingProxyType({\n'
            '            "core": frozenset({"core.a", "core.b"}),\n'
            '        }),',
            'scoped_dotted_allowlists=MappingProxyType({}),',
        )
        self.assertEqual(prc.compare_architecture_policies(_BASE_POLICY, drop_core_only), ())

        # Live `architecture_policies.py` attack checks: clearing lib dotted restriction fails!
        live = (REPO_ROOT / "src/core/architecture_policies.py").read_text(encoding="utf-8")
        unrestrict_layer2 = live.replace('derive_self_dotted_package="lib",', 'derive_self_dotted_package="",')
        self.assertTrue(prc.compare_architecture_policies(live, unrestrict_layer2))
        unrestrict_layer3 = live.replace(
            '        inherits_scoped_dotted_from=("layer2_lib",),\n'
            '        scoped_dotted_allowlists=MappingProxyType({\n'
            '            "lib": frozenset({"lib.formal"}),\n'
            '        }),\n',
            "",
        )
        self.assertTrue(prc.compare_architecture_policies(live, unrestrict_layer3))

        # Tightening live `emu_core` by restricting `clients` to `clients.foo` is ALLOWED!
        tight_emu = live.replace(
            '        min_matched_files=15,\n',
            '        scoped_dotted_allowlists=MappingProxyType({"clients": frozenset({"clients.foo"})}),\n'
            '        min_matched_files=15,\n',
        )
        self.assertEqual(prc.compare_architecture_policies(live, tight_emu), ())

        # Negative `min_matched_files` blocked even when pre.min_matched_files == 0!
        neg_from_zero = live.replace(
            "allow_empty_until_present=True,\n",
            "allow_empty_until_present=True,\n        min_matched_files=-5,\n",
        )
        self.assertTrue(prc.compare_architecture_policies(live, neg_from_zero))

        # Deletion-adjusted `min_matched_files` credits ONLY production Python files!
        lower_min = _BASE_POLICY.replace("min_matched_files=5,", "min_matched_files=3,")
        self.assertEqual(
            prc.compare_architecture_policies(
                _BASE_POLICY, lower_min,
                deleted_paths={"src/core/d1.py", "src/core/d2.py"}),
            (),
        )
        non_py_del = prc.compare_architecture_policies(
            _BASE_POLICY, lower_min,
            deleted_paths={"src/core/README.md", "src/core/d1_test.py", "src/core/web/app.js"},
        )
        self.assertEqual([v.code for v in non_py_del], ["RATCHET_POLICY_WEAKENED"])

        # Exact path removal allowed when deleted or renamed into matching prefix
        no_ep = _BASE_POLICY.replace(
            'exact_paths=frozenset({"install.py"}),',
            'exact_paths=frozenset(),',
        )
        self.assertEqual(
            prc.compare_architecture_policies(
                _BASE_POLICY, no_ep, deleted_paths={"install.py"}),
            (),
        )
        self.assertEqual(
            prc.compare_architecture_policies(
                _BASE_POLICY, no_ep,
                renamed_paths={"install.py": "src/core/moved.py"}),
            (),
        )
        ren_opt = _BASE_POLICY.replace('"src/core/opt.py"', '"src/core/opt2.py"')
        self.assertEqual(
            prc.compare_architecture_policies(
                _BASE_POLICY, ren_opt,
                renamed_paths={"src/core/opt.py": "src/core/opt2.py"}),
            (),
        )


class ManifestAndMarkerRatchetTest(unittest.TestCase):
    """Tests pure AST `manifest.py` and module-marker comparators."""

    def test_manifest_ast_comparison_and_deletion_retirement_check(self) -> None:
        self.assertEqual(
            mrc.compare_manifest_ast(_BASE_MANIFEST, _BASE_MANIFEST), ())
        expanded = _BASE_MANIFEST.replace(
            '"src/lib/formal/**"', '"src/lib/formal/**", "src/install/**"')
        self.assertEqual(mrc.compare_manifest_ast(_BASE_MANIFEST, expanded), ())

        unret = _BASE_MANIFEST.replace(
            'frozenset({"src/lib/old.py"})', "frozenset()")
        self.assertEqual(
            [v.code for v in mrc.compare_manifest_ast(_BASE_MANIFEST, unret)],
            ["RATCHET_MANIFEST_SHRUNK"],
        )

        mv = _BASE_MANIFEST.replace(
            '"src/lib/formal/other.py"', '"src/lib/formal/renamed.py"')
        self.assertEqual(
            mrc.compare_manifest_ast(
                _BASE_MANIFEST, mv,
                renamed_paths={"src/lib/formal/other.py": "src/lib/formal/renamed.py"}),
            (),
        )

        # Retiring a BASE_GATE_CLOSURE_ENTRYPOINTS file requires deleting it when deleted_paths provided!
        ret = _BASE_MANIFEST.replace(
            '"src/lib/formal/other.py",', "",
        ).replace(
            '"src/lib/old.py"', '"src/lib/old.py", "src/lib/formal/other.py"',
        )
        self.assertEqual(
            mrc.compare_manifest_ast(
                _BASE_MANIFEST, ret,
                deleted_paths=frozenset({"src/lib/formal/other.py"}),
            ),
            (),
        )
        still_alive = mrc.compare_manifest_ast(
            _BASE_MANIFEST, ret, deleted_paths=frozenset(),
        )
        self.assertEqual([v.code for v in still_alive], ["RATCHET_MANIFEST_SHRUNK"])

        # Wildcard glob CANNOT be dropped even if copied into RETIRED_PATHS!
        cheat_glob = _BASE_MANIFEST.replace(
            '("src/core/**", "src/lib/formal/**")',
            '("src/lib/formal/**",)',
        ).replace(
            '"src/lib/old.py"', '"src/lib/old.py", "src/core/**"',
        )
        self.assertEqual(
            [v.code for v in mrc.compare_manifest_ast(_BASE_MANIFEST, cheat_glob)],
            ["RATCHET_MANIFEST_SHRUNK"],
        )

        dropped_k = _BASE_MANIFEST.replace("PROTECTED_GUARD_TEST_GLOBS", "OTHER_G")
        self.assertEqual(
            [v.code for v in mrc.compare_manifest_ast(_BASE_MANIFEST, dropped_k)],
            ["RATCHET_MANIFEST_KEY_DROPPED"],
        )
        self.assertEqual(
            [v.code for v in mrc.compare_manifest_ast(_BASE_MANIFEST, "def (\n")],
            ["RATCHET_MANIFEST_PARSE_ERROR"],
        )

    def test_module_marker_comparison(self) -> None:
        pre = (
            "__PURE_ZERO_IO__ = True\n"
            "__GATE_CLOSURE_ENTRYPOINT__ = True\n"
            "__FORBIDDEN_DOTTED_IMPORTS__ = ('lib.a', 'lib.b')\n"
        )
        self.assertEqual(
            mrc.compare_module_markers(pre, pre, pre_path="src/lib/x.py"), ())
        weak = "__PURE_ZERO_IO__ = False\n__FORBIDDEN_DOTTED_IMPORTS__ = ('lib.a',)\n"
        errs = mrc.compare_module_markers(pre, weak, pre_path="src/lib/x.py")
        self.assertEqual(len(errs), 3)
        self.assertTrue(all(e.code == "RATCHET_MARKER_WEAKENED" for e in errs))
        self.assertEqual(
            [e.code for e in mrc.compare_module_markers(pre, "def (", pre_path="x.py")],
            ["RATCHET_MARKER_PARSE_ERROR"],
        )
        self.assertEqual(
            [e.code for e in mrc.compare_module_markers("def (", pre, pre_path="x.py")],
            ["RATCHET_MARKER_PARSE_ERROR"],
        )
        del_errs = mrc.compare_module_markers(
            pre, None, pre_path="src/lib/x.py", is_deleted=True)
        self.assertEqual(
            [e.code for e in del_errs], ["RATCHET_PROTECTED_MODULE_DELETED"])
        self.assertEqual(del_errs[0].side, "PARENT")
        self.assertEqual(
            mrc.compare_module_markers(
                pre, None, pre_path="src/lib/x.py", is_deleted=True,
                retired_paths=frozenset({"src/lib/x.py"})),
            (),
        )


class SnapshotAndMountIsolationTest(unittest.TestCase):
    """Tests `compare_ratchet_snapshots` mount prefixes, collisions, and edge cases."""

    def test_skips_bazel_test_files_and_covers_testing_subpkg_modules(self) -> None:
        test_snap = src_mod.RatchetDiffSnapshot(
            pre_texts={"tests/some_test.py": "__PURE_ZERO_IO__ = True\n"},
            post_texts={"tests/some_test.py": "def broken_test(\n"},
        )
        self.assertEqual(src_mod.compare_ratchet_snapshots(test_snap), ())

        # `src/lib/testing/helper.py` and `foo_tests.py` ARE production modules.
        for path in (
            "src/lib/testing/helper.py",
            "src/lib/foo_tests.py",
            "src/lib/foo_unittest.py",
        ):
            with self.subTest(path=path):
                snap = src_mod.RatchetDiffSnapshot(
                    pre_texts={path: "__PURE_ZERO_IO__ = True\n"},
                    post_texts={path: "VALUE = 1\n"},
                )
                self.assertEqual(
                    [v.code for v in src_mod.compare_ratchet_snapshots(snap)],
                    ["RATCHET_MARKER_WEAKENED"],
                )

    def test_blocks_critical_deletions_and_build_snapshot(self) -> None:
        for path in (
            "src/core/architecture_policies.py",
            "src/lib/formal/manifest.py",
            "BUILD.bazel",
        ):
            with self.subTest(path=path):
                snap = src_mod.RatchetDiffSnapshot(
                    pre_texts={path: "X = 1\n"},
                    post_texts={},
                    deleted_paths=frozenset({path}),
                )
                errs = src_mod.compare_ratchet_snapshots(snap)
                self.assertEqual([e.code for e in errs], ["RATCHET_CRITICAL_FILE_DELETED"])

        snap = src_mod.RatchetDiffSnapshot(
            pre_texts={"tools/emu-dev-cli/BUILD.bazel": 'TEST_GLOB_PATTERNS = ["tests/**/*_test.py"]\n'},
            post_texts={"tools/emu-dev-cli/BUILD.bazel": "TEST_GLOB_PATTERNS = []\n"},
        )
        self.assertEqual(
            [v.code for v in src_mod.compare_ratchet_snapshots(snap)],
            ["RATCHET_BUILD_GLOB_SHRUNK"],
        )

    def test_root_build_bazel_does_not_collide_with_emu_dev_cli_build(self) -> None:
        snap = src_mod.RatchetDiffSnapshot(
            pre_texts={
                "BUILD.bazel": "# root repo build\n",
                "tools/emu-dev-cli/BUILD.bazel": 'TEST_GLOB_PATTERNS = ["tests/**/*_test.py"]\n',
            },
            post_texts={
                "tools/emu-dev-cli/BUILD.bazel": 'TEST_GLOB_PATTERNS = ["tests/**/*_test.py"]\n',
            },
            deleted_paths=frozenset({"BUILD.bazel"}),
            tool_mount_prefix="tools/emu-dev-cli/",
        )
        self.assertEqual(src_mod.compare_ratchet_snapshots(snap), ())

        # Same isolation for `hardware/google/aemu/BUILD.bazel` vs tool BUILD.bazel.
        super_snap = src_mod.RatchetDiffSnapshot(
            pre_texts={
                "hardware/google/aemu/BUILD.bazel": "# superproject root\n",
                "hardware/google/aemu/tools/emu-dev-cli/BUILD.bazel":
                    'TEST_GLOB_PATTERNS = ["tests/**/*_test.py"]\n',
            },
            post_texts={
                "hardware/google/aemu/tools/emu-dev-cli/BUILD.bazel":
                    'TEST_GLOB_PATTERNS = []\n',
            },
            deleted_paths=frozenset({"hardware/google/aemu/BUILD.bazel"}),
        )
        errs = src_mod.compare_ratchet_snapshots(super_snap)
        self.assertEqual([e.code for e in errs], ["RATCHET_BUILD_GLOB_SHRUNK"])
        self.assertEqual(
            errs[0].file_path, "hardware/google/aemu/tools/emu-dev-cli/BUILD.bazel"
        )

    def test_boundary_escape_preserves_raw_destination_and_cross_mount(self) -> None:
        b_snap = src_mod.RatchetDiffSnapshot(
            pre_texts={
                "tools/emu-dev-cli/src/lib/formal/manifest.py": _BASE_MANIFEST,
                "tools/emu-dev-cli/src/lib/formal/guard.py": "X = 1\n",
                "tools/emu-dev-cli/src/core/move_me.py": "Y = 1\n",
            },
            post_texts={
                "tools/emu-dev-cli/src/lib/formal/manifest.py": _BASE_MANIFEST,
                "tools/emu-dev-cli/src/commands/escaped.py": "Y = 1\n",
            },
            renamed_paths={
                "tools/emu-dev-cli/src/core/move_me.py":
                    "tools/emu-dev-cli/src/commands/escaped.py",
            },
            deleted_paths=frozenset({"tools/emu-dev-cli/src/lib/formal/guard.py"}),
        )
        errs = src_mod.compare_ratchet_snapshots(b_snap)
        by_code = {e.code: e for e in errs}
        self.assertIn("RATCHET_PROTECTED_FILE_DELETED", by_code)
        self.assertIn("RATCHET_BOUNDARY_ESCAPE", by_code)
        self.assertEqual(
            by_code["RATCHET_BOUNDARY_ESCAPE"].file_path,
            "tools/emu-dev-cli/src/commands/escaped.py",
        )

        # Cross-mount rename escaping `tools/emu-dev-cli/` emits exactly ONE escape.
        cross = src_mod.RatchetDiffSnapshot(
            pre_texts={
                "tools/emu-dev-cli/src/lib/formal/manifest.py": _BASE_MANIFEST,
                "tools/emu-dev-cli/src/lib/formal/mod.py": "__PURE_ZERO_IO__ = True\n",
            },
            post_texts={
                "tools/emu-dev-cli/src/lib/formal/manifest.py": _BASE_MANIFEST,
                "outside/mod.py": "__PURE_ZERO_IO__ = True\n",
            },
            renamed_paths={"tools/emu-dev-cli/src/lib/formal/mod.py": "outside/mod.py"},
        )
        escape_hits = [
            e for e in src_mod.compare_ratchet_snapshots(cross)
            if e.code == "RATCHET_BOUNDARY_ESCAPE"
        ]
        self.assertEqual(len(escape_hits), 1)
        self.assertEqual(escape_hits[0].file_path, "outside/mod.py")

        # Duplicate aliased normalized paths surface RATCHET_PATH_COLLISION.
        dup_snap = src_mod.RatchetDiffSnapshot(
            pre_texts={"src/a.py": "X = 1\n", "./src/a.py": "X = 2\n"},
            post_texts={"src/a.py": "X = 1\n"},
            tool_mount_prefix="",
        )
        self.assertIn(
            "RATCHET_PATH_COLLISION",
            {e.code for e in src_mod.compare_ratchet_snapshots(dup_snap)},
        )

    def test_valid_rename_inside_boundary_and_broken_manifest_error_propagation(self) -> None:
        ok_mv = src_mod.RatchetDiffSnapshot(
            pre_texts={
                "src/lib/formal/manifest.py": _BASE_MANIFEST,
                "src/lib/formal/a.py": "__PURE_ZERO_IO__ = True\n",
            },
            post_texts={
                "src/lib/formal/manifest.py": _BASE_MANIFEST,
                "src/lib/formal/b.py": "__PURE_ZERO_IO__ = True\n",
            },
            renamed_paths={"src/lib/formal/a.py": "src/lib/formal/b.py"},
        )
        self.assertEqual(src_mod.compare_ratchet_snapshots(ok_mv), ())

        bad_man = src_mod.RatchetDiffSnapshot(
            pre_texts={
                "src/lib/formal/manifest.py": "def broken(\n",
                "src/lib/other.py": "X = 1\n",
            },
            post_texts={"src/lib/formal/manifest.py": "def broken(\n"},
            deleted_paths=frozenset({"src/lib/other.py"}),
        )
        self.assertIn(
            "RATCHET_MANIFEST_PARSE_ERROR",
            {e.code for e in src_mod.compare_ratchet_snapshots(bad_man)},
        )


class CommitProviderRatchetTest(unittest.TestCase):
    """Tests `compare_commit_ratchets` with in-memory & custom providers."""

    def test_in_memory_provider_errors_and_copy_entries(self) -> None:
        empty_stub = _DiffStubProvider(())
        self.assertEqual(src_mod.compare_commit_ratchets(empty_stub, WORKING_TREE_REF), ())
        self.assertEqual(src_mod.compare_commit_ratchets(empty_stub, "abc123"), ())

        bad_entry = TreeDiffEntry("M", "src/lib/a.py", "src/lib/a.py", "1" * 40, "2" * 40)
        err_pre = _DiffStubProvider((bad_entry,), pre_error="CAT_FILE_FAILED")
        self.assertEqual(
            [e.code for e in src_mod.compare_commit_ratchets(err_pre, "abc")],
            ["RATCHET_PROVIDER_ERROR"],
        )
        err_post = _DiffStubProvider(
            (bad_entry,), pre_blobs={"src/lib/a.py": "x=1\n"},
            post_error="BLOB_TOO_LARGE",
        )
        self.assertEqual(
            [e.code for e in src_mod.compare_commit_ratchets(err_post, "abc")],
            ["RATCHET_PROVIDER_ERROR"],
        )

        # Copy entry (`status="C"`) leaves original file intact (0 violations).
        copy_entry = TreeDiffEntry("C", "src/lib/copy.py", "src/lib/orig.py", "1" * 40, "2" * 40)
        copy_stub = _DiffStubProvider(
            (copy_entry,),
            pre_blobs={"src/lib/orig.py": "__PURE_ZERO_IO__ = True\n"},
            blobs={"src/lib/copy.py": "PLAIN = 1\n"},
        )
        self.assertEqual(src_mod.compare_commit_ratchets(copy_stub, "abc"), ())

        # Untouched manifest read failure during deletion fails closed (no silent swallow!).
        del_entry = TreeDiffEntry("D", "src/lib/x.py", "src/lib/x.py", "1" * 40, "0" * 40)
        timeout_stub = _DiffStubProvider(
            (del_entry,),
            pre_blobs={"src/lib/x.py": "X = 1\n"},
            fail_read_paths=frozenset({"src/lib/formal/manifest.py"}),
        )
        hits = src_mod.compare_commit_ratchets(timeout_stub, "abc")
        self.assertEqual(
            [h.code for h in hits],
            ["RATCHET_PROVIDER_ERROR", "RATCHET_PROVIDER_ERROR"],
        )
        self.assertEqual({h.side for h in hits}, {None, "PARENT"})
        self.assertTrue(
            all(h.file_path == "src/lib/formal/manifest.py" for h in hits)
        )

    def test_polymorphic_diff_commit_protocol_used_without_isinstance(self) -> None:
        entry = TreeDiffEntry("M", "src/lib/a.py", "src/lib/a.py", "1" * 40, "2" * 40)
        stub = _SingleCommitDiffStub(
            (entry,),
            pre_blobs={"src/lib/a.py": "__PURE_ZERO_IO__ = True\n"},
            blobs={"src/lib/a.py": "x = 1\n"},
        )
        hits = src_mod.compare_commit_ratchets(stub, "abc")
        self.assertTrue(stub.diff_commit_called)
        self.assertEqual([h.code for h in hits], ["RATCHET_MARKER_WEAKENED"])


class RealGitRepoRatchetTest(unittest.TestCase):
    """Isolated real-git commit ratchet scenarios (split per behavior)."""

    def _seed_repo(self, td: str) -> tuple[TempGitRepo, GitBlobCommitFileProvider, str]:
        repo = TempGitRepo(Path(td) / "repo")
        repo.__enter__()
        self.addCleanup(repo.__exit__, None, None, None)
        repo.write_file(
            "tools/emu-dev-cli/src/core/architecture_policies.py", _BASE_POLICY,
        )
        repo.write_file(
            "tools/emu-dev-cli/src/lib/pure_mod.py",
            "__PURE_ZERO_IO__ = True\nVALUE = 1\n",
        )
        repo.write_file(
            "tools/emu-dev-cli/src/lib/formal/manifest.py", _BASE_MANIFEST,
        )
        repo.write_file("BUILD.bazel", "# unrelated repo root BUILD\n")
        repo.write_file(
            "tools/emu-dev-cli/BUILD.bazel",
            'TEST_GLOB_PATTERNS = ["tests/**/*_test.py"]\n',
        )
        repo.git.add(["."], cwd=repo.path, check=True)
        repo.git.commit("chore: seed\n\nBug: 1\nTest: unit\n", cwd=repo.path, check=True)
        return repo, GitBlobCommitFileProvider(repo.path), repo.head_sha()

    def test_root_commit_with_additions_only_passes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = TempGitRepo(Path(td) / "root_repo")
            repo.init(initial_commit_msg=None)
            self.addCleanup(repo.cleanup)
            repo.write_file(
                "tools/emu-dev-cli/src/core/architecture_policies.py", _BASE_POLICY,
            )
            repo.write_file(
                "tools/emu-dev-cli/src/lib/pure_mod.py",
                "__PURE_ZERO_IO__ = True\nVALUE = 1\n",
            )
            repo.write_file(
                "tools/emu-dev-cli/src/lib/formal/manifest.py", _BASE_MANIFEST,
            )
            repo.git.add(["."], cwd=repo.path, check=True)
            repo.git.commit("chore: root\n\nBug: 1\nTest: unit\n", cwd=repo.path, check=True)
            root_sha = repo.head_sha()
            # Verify root_sha is genuinely parentless so run_diff_root_commit is exercised.
            parents = subprocess.check_output(
                ["git", "rev-list", "--parents", "-n", "1", root_sha],
                cwd=str(repo.path), text=True,
            ).strip().split()
            self.assertEqual(parents, [root_sha])
            provider = GitBlobCommitFileProvider(repo.path)
            self.assertEqual(
                src_mod.compare_commit_ratchets(provider, root_sha), ()
            )

    def test_root_build_bazel_deletion_does_not_trigger_emu_dev_cli_anchor(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, provider, _ = self._seed_repo(td)
            subprocess.run(
                ["git", "rm", "BUILD.bazel"],
                cwd=str(repo.path), check=True, capture_output=True,
            )
            repo.git.commit("chore: rm root build\n\nBug: 1\nTest: unit\n", cwd=repo.path, check=True)
            self.assertEqual(
                src_mod.compare_commit_ratchets(provider, repo.head_sha()), ()
            )

    def test_valid_git_mv_preserving_marker_passes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, provider, _ = self._seed_repo(td)
            subprocess.run(
                [
                    "git", "mv",
                    "tools/emu-dev-cli/src/lib/pure_mod.py",
                    "tools/emu-dev-cli/src/lib/pure_moved.py",
                ],
                cwd=str(repo.path), check=True, capture_output=True,
            )
            repo.git.commit("refactor: move mod\n\nBug: 1\nTest: unit\n", cwd=repo.path, check=True)
            self.assertEqual(
                src_mod.compare_commit_ratchets(provider, repo.head_sha()), ()
            )

    def test_weakening_policy_and_marker_blocks_and_anchors_lines(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, provider, _ = self._seed_repo(td)
            repo.write_file(
                "tools/emu-dev-cli/src/core/architecture_policies.py",
                _BASE_POLICY.replace('"src/lib/b.py": 1', '"src/lib/b.py": 9'),
            )
            repo.write_file("tools/emu-dev-cli/src/lib/pure_mod.py", "VALUE = 2\n")
            repo.git.add(["."], cwd=repo.path, check=True)
            repo.git.commit("feat: weaken\n\nBug: 1\nTest: unit\n", cwd=repo.path, check=True)
            bad_sha = repo.head_sha()

            hunks = {
                "tools/emu-dev-cli/src/core/architecture_policies.py": [
                    (14, '+"src/lib/b.py": 9,'),
                ],
                "tools/emu-dev-cli/tests/foo_test.py": [
                    (2, "+@unittest.skip('no bug')"),
                    (3, "+time.sleep(0.1)"),
                ],
            }
            findings = src_mod.run_stage0_ratchet_checks(
                hunks, repo.path, commit_file_provider=provider, commit_sha=bad_sha,
            )
            codes = {f["code"] for f in findings}
            self.assertIn("UNLINKED_TEST_SKIP", codes)
            self.assertIn("TEST_SLEEP_ADVISORY", codes)
            self.assertIn("RATCHET_CEILING_INCREASED", codes)
            self.assertIn("RATCHET_MARKER_WEAKENED", codes)
            pol_hits = [
                f for f in findings if f["file"].endswith("architecture_policies.py")
            ]
            self.assertTrue(all(f["line"] == 14 for f in pol_hits))

            scoped = src_mod.run_stage0_ratchet_checks(
                hunks, repo.path, commit_file_provider=provider, commit_sha=bad_sha,
                allowed_lines_map={"tools/emu-dev-cli/tests/foo_test.py": {3}},
            )
            scoped_codes = {f["code"] for f in scoped}
            self.assertNotIn("UNLINKED_TEST_SKIP", scoped_codes)
            self.assertIn("TEST_SLEEP_ADVISORY", scoped_codes)
            self.assertIn("RATCHET_CEILING_INCREASED", scoped_codes)

    def test_deleting_marker_protected_file_without_retirement_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, provider, _ = self._seed_repo(td)
            repo.write_file(
                "tools/emu-dev-cli/src/lib/formal/guarded.py",
                "__GATE_CLOSURE_ENTRYPOINT__ = True\n",
            )
            repo.git.add(["."], cwd=repo.path, check=True)
            repo.git.commit("feat: add guarded\n\nBug: 1\nTest: unit\n", cwd=repo.path, check=True)
            subprocess.run(
                ["git", "rm", "tools/emu-dev-cli/src/lib/formal/guarded.py"],
                cwd=str(repo.path), check=True, capture_output=True,
            )
            repo.git.commit("chore: rm guarded\n\nBug: 1\nTest: unit\n", cwd=repo.path, check=True)
            del_hits = src_mod.compare_commit_ratchets(provider, repo.head_sha())
            del_codes = {h.code for h in del_hits}
            self.assertIn("RATCHET_PROTECTED_MODULE_DELETED", del_codes)
            self.assertIn("RATCHET_PROTECTED_FILE_DELETED", del_codes)

    def test_merge_commit_fails_closed_with_provider_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, provider, root_sha = self._seed_repo(td)
            repo.write_file("tools/emu-dev-cli/src/lib/main_side.py", "M = 1\n")
            repo.git.add(["."], cwd=repo.path, check=True)
            repo.git.commit("feat: main\n\nBug: 1\nTest: unit\n", cwd=repo.path, check=True)
            main_sha = repo.head_sha()
            subprocess.run(
                ["git", "checkout", "-b", "side", root_sha],
                cwd=str(repo.path), check=True, capture_output=True,
            )
            repo.write_file("tools/emu-dev-cli/src/lib/branch.py", "B = 1\n")
            repo.git.add(["."], cwd=repo.path, check=True)
            repo.git.commit("feat: branch\n\nBug: 1\nTest: unit\n", cwd=repo.path, check=True)
            subprocess.run(
                ["git", "merge", "--no-ff", "-m", "merge\n\nBug: 1\nTest: unit\n", main_sha],
                cwd=str(repo.path), check=True, capture_output=True,
            )
            merge_hits = src_mod.compare_commit_ratchets(provider, repo.head_sha())
            self.assertEqual([h.code for h in merge_hits], ["RATCHET_PROVIDER_ERROR"])
            self.assertEqual(merge_hits[0].file_path, "/COMMIT_MSG")

    def test_mounted_base_gate_closure_entrypoint_retirement(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, provider, _ = self._seed_repo(td)
            repo.write_file(
                "tools/emu-dev-cli/src/lib/formal/other.py", "X = 1\n"
            )
            repo.git.add(["."], cwd=repo.path, check=True)
            repo.git.commit(
                "feat: add other\n\nBug: 1\nTest: unit\n", cwd=repo.path, check=True
            )
            # Retiring while deleting the mounted file MUST pass cleanly.
            retired_manifest = _BASE_MANIFEST.replace(
                '    "src/lib/formal/other.py",\n', ""
            ).replace(
                '"src/lib/old.py"',
                '"src/lib/old.py", "src/lib/formal/other.py"',
            )
            subprocess.run(
                ["git", "rm", "tools/emu-dev-cli/src/lib/formal/other.py"],
                cwd=str(repo.path), check=True, capture_output=True,
            )
            repo.write_file(
                "tools/emu-dev-cli/src/lib/formal/manifest.py", retired_manifest
            )
            repo.git.add(["."], cwd=repo.path, check=True)
            repo.git.commit(
                "chore: retire other\n\nBug: 1\nTest: unit\n",
                cwd=repo.path, check=True,
            )
            self.assertEqual(
                src_mod.compare_commit_ratchets(provider, repo.head_sha()), ()
            )

    def test_non_ascii_utf8_paths_marker_and_skip_scans(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, provider, _ = self._seed_repo(td)
            prod_rel = "tools/emu-dev-cli/src/lib/pure_测试_🚀_é.py"
            test_rel = "tools/emu-dev-cli/tests/unit_测试_🚀_é_test.py"
            repo.write_file(prod_rel, "__PURE_ZERO_IO__ = True\nVAL = 1\n")
            repo.git.add(["."], cwd=repo.path, check=True)
            repo.git.commit(
                "feat: add unicode mod\n\nBug: 1\nTest: unit\n",
                cwd=repo.path, check=True,
            )
            repo.write_file(prod_rel, "VAL = 2\n")
            repo.write_file(
                test_rel,
                "@unittest.skip('flaky')\ndef test_u():\n    time.sleep(0.1)\n",
            )
            repo.git.add(["."], cwd=repo.path, check=True)
            repo.git.commit(
                "fix: weaken unicode\n\nBug: 1\nTest: unit\n",
                cwd=repo.path, check=True,
            )
            hunks = {
                prod_rel: [(1, "+VAL = 2")],
                test_rel: [
                    (1, "+@unittest.skip('flaky')"),
                    (3, "+    time.sleep(0.1)"),
                ],
            }
            hits = src_mod.run_stage0_ratchet_checks(
                hunks, repo.path,
                commit_file_provider=provider, commit_sha=repo.head_sha(),
            )
            codes = {h["code"] for h in hits}
            self.assertIn("RATCHET_MARKER_WEAKENED", codes)
            self.assertIn("UNLINKED_TEST_SKIP", codes)
            self.assertIn("TEST_SLEEP_ADVISORY", codes)
            marker_hit = next(h for h in hits if h["code"] == "RATCHET_MARKER_WEAKENED")
            self.assertEqual(marker_hit["file"], prod_rel)


class AnchorAndErrorPropagationTest(unittest.TestCase):
    """Tests `anchor_stage0_ratchet_finding`, delete parse side, and provider errors."""

    def test_anchor_stage0_ratchet_finding_branches(self) -> None:
        # Post-image finding prefers nearest `post` (tie breaks to lowest line).
        c1 = {"file": "a.py", "line": 15, "message": "raised"}
        src_mod.anchor_stage0_ratchet_finding(c1, "a.py", {10, 20}, {15})
        self.assertEqual(c1["line"], 10)
        self.assertNotIn("side", c1)

        # Post-image finding falls back to `pre` with `side='PARENT'` if `post` empty.
        c2 = {"file": "a.py", "line": 12, "message": "raised"}
        src_mod.anchor_stage0_ratchet_finding(c2, "a.py", set(), {5, 19})
        self.assertEqual(c2["line"], 5)
        self.assertEqual(c2["side"], "PARENT")

        # PARENT finding anchors to nearest `pre` when present.
        c3 = {"file": "a.py", "line": 12, "side": "PARENT", "message": "deleted"}
        src_mod.anchor_stage0_ratchet_finding(c3, "a.py", {1, 2}, {4, 15})
        self.assertEqual(c3["line"], 15)
        self.assertEqual(c3["side"], "PARENT")

        # PARENT finding falls back to `post` and clears `side` when `pre` empty.
        c4 = {"file": "a.py", "line": 12, "side": "PARENT", "message": "deleted"}
        src_mod.anchor_stage0_ratchet_finding(c4, "a.py", {3, 14}, set())
        self.assertEqual(c4["line"], 14)
        self.assertNotIn("side", c4)

        # Empty `post` and `pre` re-anchors to `/COMMIT_MSG` and prefixes path once.
        c5 = {"file": "x/y.py", "line": 7, "side": "PARENT", "message": "escaped"}
        src_mod.anchor_stage0_ratchet_finding(c5, "x/y.py", set(), set())
        self.assertEqual(c5["file"], "/COMMIT_MSG")
        self.assertEqual(c5["line"], 1)
        self.assertNotIn("side", c5)
        self.assertEqual(c5["message"], "[x/y.py] escaped")

        c6 = {"file": "x/y.py", "line": 7, "message": "already mentions x/y.py"}
        src_mod.anchor_stage0_ratchet_finding(c6, "x/y.py", set(), set())
        self.assertEqual(c6["file"], "/COMMIT_MSG")
        self.assertEqual(c6["message"], "already mentions x/y.py")

    def test_deleted_policy_parse_error_stamped_parent_side(self) -> None:
        snap = src_mod.RatchetDiffSnapshot(
            pre_texts={"src/core/architecture_policies.py": "def broken(\n"},
            post_texts={},
            deleted_paths=frozenset({"src/core/architecture_policies.py"}),
        )
        errs = src_mod.compare_ratchet_snapshots(snap)
        by_code = {e.code: e for e in errs}
        self.assertIn("RATCHET_POLICY_PARSE_ERROR", by_code)
        self.assertIn("RATCHET_CRITICAL_FILE_DELETED", by_code)
        self.assertEqual(by_code["RATCHET_POLICY_PARSE_ERROR"].side, "PARENT")
        self.assertEqual(by_code["RATCHET_CRITICAL_FILE_DELETED"].side, "PARENT")

    def test_run_stage0_ratchet_checks_catches_provider_error_reading_test(self) -> None:
        test_path = "tools/emu-dev-cli/tests/unit_测试_🚀_é_test.py"
        stub = _DiffStubProvider(
            (),
            error_codes={test_path: "CAT_FILE_TIMEOUT"},
        )
        findings = src_mod.run_stage0_ratchet_checks(
            {
                test_path: [
                    (4, "+@unittest.skip('no bug')"),
                    (5, "+time.sleep(0.1)"),
                ],
            },
            REPO_ROOT,
            commit_file_provider=stub,
            commit_sha="cafebabe",
        )
        codes = {f["code"] for f in findings}
        self.assertIn("RATCHET_PROVIDER_ERROR", codes)
        self.assertIn("UNLINKED_TEST_SKIP", codes)
        self.assertIn("TEST_SLEEP_ADVISORY", codes)
        prov_err = next(f for f in findings if f["code"] == "RATCHET_PROVIDER_ERROR")
        self.assertEqual(prov_err["severity"], "blocking")
        self.assertEqual(prov_err["file"], test_path)
        self.assertEqual(prov_err["line"], 4)
        self.assertIn(test_path, prov_err["message"])
        self.assertIn("cafebabe", prov_err["message"])

    def test_run_stage0_ratchet_checks_anchors_parent_side_removed_lines(self) -> None:
        pol_path = "tools/emu-dev-cli/src/core/architecture_policies.py"
        stub = _DiffStubProvider(
            (TreeDiffEntry("D", pol_path, pol_path, "1" * 40, "0" * 40),),
            pre_blobs={pol_path: _BASE_POLICY},
        )
        findings = src_mod.run_stage0_ratchet_checks(
            {},
            REPO_ROOT,
            commit_file_provider=stub,
            commit_sha="deadbeef",
            removed_lines_by_file={pol_path: {12, 25}},
        )
        deleted = next(
            f for f in findings if f["code"] == "RATCHET_CRITICAL_FILE_DELETED"
        )
        self.assertEqual(deleted["side"], "PARENT")
        self.assertEqual(deleted["line"], 12)

    def test_run_stage0_ratchet_checks_forwards_context_lines_by_file(self) -> None:
        test_path = "tests/context_demo_test.py"
        stub = _DiffStubProvider(())
        hunks = {test_path: [(4, "+@unittest.skip('flaky')")]}
        unlinked = src_mod.run_stage0_ratchet_checks(
            hunks, REPO_ROOT, commit_file_provider=stub, commit_sha="deadbeef",
        )
        self.assertEqual([f["code"] for f in unlinked], ["UNLINKED_TEST_SKIP"])
        linked = src_mod.run_stage0_ratchet_checks(
            hunks,
            REPO_ROOT,
            commit_file_provider=stub,
            commit_sha="deadbeef",
            context_lines_by_file={test_path: {3: "# b/999999"}},
        )
        self.assertEqual(linked, [])

    def test_run_stage0_ratchet_checks_live_disk_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            test_rel = "tests/disk_fallback_test.py"
            (root / "tests").mkdir(parents=True, exist_ok=True)
            (root / test_rel).write_text(
                '"""Docstring:\n'
                "@unittest.skip('example')\n"
                '"""\n'
                "def test_live():\n"
                "    time.sleep(0.1)\n",
                encoding="utf-8",
            )
            hits = src_mod.run_stage0_ratchet_checks(
                {
                    test_rel: [
                        (2, "+@unittest.skip('example')"),
                        (5, "+    time.sleep(0.1)"),
                    ],
                },
                root,
                commit_file_provider=None,
                commit_sha=None,
            )
            self.assertEqual(
                [(h["line"], h["code"]) for h in hits],
                [(5, "TEST_SLEEP_ADVISORY")],
            )

    def test_snapshot_mount_prefix_ignores_post_decoy_and_rejects_multi_root(self) -> None:
        # Post-image decoy under deeper mount prefix MUST NOT bypass pre-image checks.
        decoy_snap = src_mod.RatchetDiffSnapshot(
            pre_texts={
                "tools/emu-dev-cli/src/lib/pure.py": "__PURE_ZERO_IO__ = True\n",
            },
            post_texts={
                "tools/emu-dev-cli/src/lib/pure.py": "X = 2\n",
                "hardware/google/aemu/tools/emu-dev-cli/src/decoy.py": "D = 1\n",
            },
        )
        decoy_errs = src_mod.compare_ratchet_snapshots(decoy_snap)
        self.assertEqual([e.code for e in decoy_errs], ["RATCHET_MARKER_WEAKENED"])

        # Pre-image spanning multiple mount roots MUST fail closed.
        multi_snap = src_mod.RatchetDiffSnapshot(
            pre_texts={
                "hardware/google/aemu/tools/emu-dev-cli/src/lib/a.py": "A = 1\n",
                "tools/emu-dev-cli/src/lib/b.py": "B = 1\n",
            },
            post_texts={},
        )
        multi_errs = src_mod.compare_ratchet_snapshots(multi_snap)
        self.assertEqual([e.code for e in multi_errs], ["RATCHET_MOUNT_PREFIX_AMBIGUOUS"])

        # Standalone root + mounted root pre-image anchors MUST fail closed.
        mixed_root_snap = src_mod.RatchetDiffSnapshot(
            pre_texts={
                "src/core/architecture_policies.py": _BASE_POLICY,
                "tools/emu-dev-cli/src/core/architecture_policies.py": _BASE_POLICY,
            },
            post_texts={},
        )
        mixed_errs = src_mod.compare_ratchet_snapshots(mixed_root_snap)
        self.assertEqual([e.code for e in mixed_errs], ["RATCHET_MOUNT_PREFIX_AMBIGUOUS"])

        # Top-level repo `BUILD.bazel` alongside `tools/emu-dev-cli/` is NOT ambiguous.
        coexist_snap = src_mod.RatchetDiffSnapshot(
            pre_texts={
                "BUILD.bazel": "# repo root build\n",
                "tools/emu-dev-cli/src/lib/pure.py": "__PURE_ZERO_IO__ = True\n",
            },
            post_texts={
                "BUILD.bazel": "# repo root build updated\n",
                "tools/emu-dev-cli/src/lib/pure.py": "__PURE_ZERO_IO__ = True\nX = 1\n",
            },
        )
        self.assertEqual(src_mod.compare_ratchet_snapshots(coexist_snap), ())

    def test_run_stage0_ratchet_checks_normalizes_all_maps_and_reanchors_missing_files(self) -> None:
        # Unnormalized `./` and `\` keys across context/allowed/removed maps still match.
        test_path = "tests/norm_demo_test.py"
        pol_path = "tools/emu-dev-cli/src/core/architecture_policies.py"
        stub = _DiffStubProvider(
            (TreeDiffEntry("D", pol_path, pol_path, "1" * 40, "0" * 40),),
            pre_blobs={pol_path: _BASE_POLICY},
        )
        hits = src_mod.run_stage0_ratchet_checks(
            {"./tests\\norm_demo_test.py": [(4, "+@unittest.skip('flaky')")]},
            REPO_ROOT,
            commit_file_provider=stub,
            commit_sha="deadbeef",
            allowed_lines_map={"./tests/norm_demo_test.py": {4}},
            context_lines_by_file={"tests\\norm_demo_test.py": {3: "# b/12345"}},
            removed_lines_by_file={"./" + pol_path.replace("/", "\\"): {15}},
        )
        # Bug-linked skip is suppressed via normalized context map; deleted policy anchors to pre line 15.
        self.assertEqual([h["code"] for h in hits], ["RATCHET_CRITICAL_FILE_DELETED"])
        self.assertEqual(hits[0]["side"], "PARENT")
        self.assertEqual(hits[0]["line"], 15)

        # When neither post nor pre lines exist for a ratchet violation, it re-anchors to `/COMMIT_MSG:1`.
        fallback_hits = src_mod.run_stage0_ratchet_checks(
            {}, REPO_ROOT, commit_file_provider=stub, commit_sha="deadbeef",
        )
        self.assertEqual([h["code"] for h in fallback_hits], ["RATCHET_CRITICAL_FILE_DELETED"])
        self.assertEqual(fallback_hits[0]["file"], "/COMMIT_MSG")
        self.assertEqual(fallback_hits[0]["line"], 1)
        self.assertNotIn("side", fallback_hits[0])
        self.assertIn(pol_path, fallback_hits[0]["message"])

    def test_compare_ratchet_snapshots_wires_manifest_policy_and_retired_inputs(
        self,
    ) -> None:
        mount = "tools/emu-dev-cli/"
        man = mount + "src/lib/formal/manifest.py"
        pol = mount + "src/core/architecture_policies.py"
        shrunk = _BASE_MANIFEST.replace('    "src/lib/formal/other.py",\n', "")
        with self.subTest("manifest shrink blocks"):
            hits = src_mod.compare_ratchet_snapshots(src_mod.RatchetDiffSnapshot(
                pre_texts={man: _BASE_MANIFEST},
                post_texts={man: shrunk},
                tool_mount_prefix=mount,
            ))
            self.assertEqual([h.code for h in hits], ["RATCHET_MANIFEST_SHRUNK"])
        post_pol = _BASE_POLICY.replace(
            'exact_paths=frozenset({"install.py"}),',
            "exact_paths=frozenset(),",
        )
        with self.subTest("deleted layer exact path may be dropped"):
            hits = src_mod.compare_ratchet_snapshots(src_mod.RatchetDiffSnapshot(
                pre_texts={pol: _BASE_POLICY},
                post_texts={pol: post_pol},
                deleted_paths=frozenset({mount + "install.py"}),
                tool_mount_prefix=mount,
            ))
            self.assertEqual(hits, ())
        old = mount + "src/lib/old_pure.py"
        with self.subTest("previously retired module may be deleted"):
            hits = src_mod.compare_ratchet_snapshots(src_mod.RatchetDiffSnapshot(
                pre_texts={old: "__PURE_ZERO_IO__ = True\n"},
                post_texts={},
                deleted_paths=frozenset({old}),
                extra_retired_paths=frozenset({"src/lib/old_pure.py"}),
                tool_mount_prefix=mount,
            ))
            self.assertEqual(hits, ())


if __name__ == "__main__":
    unittest.main()
