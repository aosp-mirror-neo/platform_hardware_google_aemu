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
"""Unit tests for `policy_ratchet_compare`, `stage0_ratchet_paths`, and `stage0_ratchet_io`."""

from __future__ import annotations

from pathlib import Path
import subprocess
import tempfile
import unittest

from core.architecture_validators import validate_pure_zero_io_module
from lib.commit_file_provider import (
    CommitFileProviderError,
    GitBlobCommitFileProvider,
    TreeDiffEntry,
    WORKING_TREE_REF,
    WorkingTreeFileProvider,
)
from lib.formal import (
    policy_ratchet_compare as prc,
    stage0_ratchet_io as srio,
    stage0_ratchet_paths as srp,
)
from testlib.commit_provider_fakes import InMemoryCommitFileProvider
from testlib.git_repo import TempGitRepo

REPO_ROOT: Path = Path(__file__).absolute().parents[2]

_MIN_POLICY = """
from types import MappingProxyType
AUTHORIZED_ADAPTER_CEILING_CAPS = MappingProxyType({
    "ALL_EXIT_CEILINGS": 2,
    "LIBRARY_EXIT_CEILINGS": 0,
    "RAW_SUBPROCESS_CEILINGS": 3,
    "SYS_PATH_MUTATION_CEILINGS": 1,
})
AUTHORIZED_DYNAMIC_BOOTSTRAP_PATHS = frozenset({"src/install/boot.py"})
LEGACY_COMMAND_DYNAMIC_IMPORT_PATHS = frozenset({"src/commands/dyn.py"})
RETIRED_PATHS = frozenset({"src/lib/old.py"})
LEGACY_SOURCE_DIRECTORY_IMPORTERS = frozenset({"src/commands/a.py"})
LEGACY_UNRATCHETED_LIB_MODULES = frozenset({"src/lib/legacy.py"})
RAW_SUBPROCESS_CEILINGS = MappingProxyType({"src/lib/a.py": 2, "src/lib/b.py": 1})
SYS_PATH_MUTATION_CEILINGS = MappingProxyType({"src/a.py": 1})
LIBRARY_EXIT_CEILINGS = MappingProxyType({})
ALL_EXIT_CEILINGS = MappingProxyType({"install.py": 2})
OVERSIZED_LEGACY_FILE_MAX_LOC = MappingProxyType({"src/lib/big.py": 600})
LAYER_IMPORT_POLICIES = (
    LayerImportPolicy(policy_id="core_row", path_prefixes=("src/core/",)),
)
"""

_MIN_MANIFEST = """
RETIRED_PATHS = frozenset({"src/lib/old.py"})
VERIFIER_SELF_MODIFICATION_GLOBS = ProtectedPackageBoundary(
    included_subtree_globs=("src/core/**", "src/lib/formal/**"),
)
"""


class _StubDiffProvider(InMemoryCommitFileProvider):
    def __init__(self, entries: tuple[TreeDiffEntry, ...], **kwargs) -> None:
        super().__init__(**kwargs)
        self._entries = entries

    def diff_trees(self, tree_a, tree_b, *, detect_renames=True, detect_copies=False):
        del tree_a, tree_b, detect_renames, detect_copies
        return self._entries


class PolicyRatchetCompareTest(unittest.TestCase):
    """Covers `policy_ratchet_compare` diagnostics and monotonicity checks."""

    def test_pure_zero_io_modules_pass_validator(self) -> None:
        for rel in (
            "src/lib/formal/policy_ratchet_compare.py",
            "src/lib/formal/stage0_ratchet_paths.py",
        ):
            with self.subTest(rel=rel):
                src = (REPO_ROOT / rel).read_text(encoding="utf-8")
                self.assertEqual(validate_pure_zero_io_module(src, rel), [])

    def test_as_str_set_reports_container_type_and_bad_element(self) -> None:
        bad_container = _MIN_POLICY.replace(
            'RETIRED_PATHS = frozenset({"src/lib/old.py"})',
            "RETIRED_PATHS = 123",
        )
        hits_c = prc.compare_architecture_policies(_MIN_POLICY, bad_container)
        self.assertEqual([h.code for h in hits_c], ["RATCHET_POLICY_TYPE_ERROR"])
        self.assertIn("got int", hits_c[0].message)

        for literal, expected_repr, expected_type in (
            ('("src/lib/old.py", 42)', "42", "int"),
            ('("src/lib/old.py", None)', "None", "NoneType"),
            ('("src/lib/old.py", False)', "False", "bool"),
        ):
            with self.subTest(literal=literal):
                bad_elem = _MIN_POLICY.replace(
                    'RETIRED_PATHS = frozenset({"src/lib/old.py"})',
                    f"RETIRED_PATHS = {literal}",
                )
                hits_e = prc.compare_architecture_policies(_MIN_POLICY, bad_elem)
                self.assertEqual(
                    [h.code for h in hits_e], ["RATCHET_POLICY_TYPE_ERROR"]
                )
                self.assertIn(expected_repr, hits_e[0].message)
                self.assertIn(expected_type, hits_e[0].message)

    def test_int_map_type_errors_drop_bindings_and_unicode_paths(self) -> None:
        bad_map = _MIN_POLICY.replace(
            'ALL_EXIT_CEILINGS = MappingProxyType({"install.py": 2})',
            "ALL_EXIT_CEILINGS = 99",
        )
        hits_m = prc.compare_architecture_policies(_MIN_POLICY, bad_map)
        self.assertEqual([h.code for h in hits_m], ["RATCHET_POLICY_TYPE_ERROR"])
        self.assertIn("got int", hits_m[0].message)

        bad_val = _MIN_POLICY.replace(
            'ALL_EXIT_CEILINGS = MappingProxyType({"install.py": 2})',
            'ALL_EXIT_CEILINGS = MappingProxyType({"install.py": True})',
        )
        hits_v = prc.compare_architecture_policies(_MIN_POLICY, bad_val)
        self.assertEqual([h.code for h in hits_v], ["RATCHET_POLICY_TYPE_ERROR"])
        self.assertIn("True", hits_v[0].message)

        dropped = _MIN_POLICY.replace(
            'RETIRED_PATHS = frozenset({"src/lib/old.py"})\n', ""
        )
        self.assertEqual(
            [h.code for h in prc.compare_architecture_policies(_MIN_POLICY, dropped)],
            ["RATCHET_POLICY_BINDING_DROPPED"],
        )

        # Adapter caps cannot be swapped via `git mv`.
        swapped = _MIN_POLICY.replace(
            '"LIBRARY_EXIT_CEILINGS": 0,', '"FAKE_CEILINGS": 0,'
        )
        hits_cap = prc.compare_architecture_policies(
            _MIN_POLICY,
            swapped,
            renamed_paths={"LIBRARY_EXIT_CEILINGS": "FAKE_CEILINGS"},
        )
        self.assertEqual(
            {h.code for h in hits_cap},
            {"RATCHET_CEILING_ENTRY_ADDED", "RATCHET_CAP_KEY_DROPPED"},
        )

        # Non-ASCII ceiling rename succeeds 1-to-1 when value is <= pre.
        uni_pre = _MIN_POLICY.replace('"src/lib/a.py": 2', '"src/lib/täst_中文_🚀.py": 2')
        uni_post = _MIN_POLICY.replace('"src/lib/a.py": 2', '"src/lib/täst_新_🚀.py": 2')
        self.assertEqual(
            prc.compare_architecture_policies(
                uni_pre,
                uni_post,
                renamed_paths={
                    "tools/emu-dev-cli/src/lib/täst_中文_🚀.py":
                        "tools/emu-dev-cli/src/lib/täst_新_🚀.py",
                },
                mount_prefix="tools/emu-dev-cli/",
            ),
            (),
        )

        # Live policy roundtrips with 0 violations.
        live = (REPO_ROOT / "src/core/architecture_policies.py").read_text(
            encoding="utf-8"
        )
        self.assertEqual(prc.compare_architecture_policies(live, live), ())

    def test_pre_image_diagnostics_set_parent_side(self) -> None:
        shifted_post = "\n\n\n\n\n" + _MIN_POLICY
        # Dropped binding emits side="PARENT" anchored to pre-image line.
        dropped = shifted_post.replace(
            'RETIRED_PATHS = frozenset({"src/lib/old.py"})\n', ""
        )
        pre_ret_ln = next(
            i for i, l in enumerate(_MIN_POLICY.splitlines(), 1)
            if l.startswith("RETIRED_PATHS =")
        )
        drop_hits = prc.compare_architecture_policies(_MIN_POLICY, dropped)
        self.assertEqual([h.code for h in drop_hits], ["RATCHET_POLICY_BINDING_DROPPED"])
        self.assertEqual(drop_hits[0].side, "PARENT")
        self.assertEqual(drop_hits[0].line, pre_ret_ln)

        # Pre-image parse error emits side="PARENT" at pre line; post emits side=None.
        bad_ast = _MIN_POLICY.replace(
            'RETIRED_PATHS = frozenset({"src/lib/old.py"})',
            "RETIRED_PATHS = compute()",
        )
        pre_parse = prc.compare_architecture_policies(bad_ast, shifted_post)
        self.assertEqual([h.code for h in pre_parse], ["RATCHET_POLICY_PARSE_ERROR"])
        self.assertEqual(pre_parse[0].side, "PARENT")
        self.assertEqual(pre_parse[0].line, pre_ret_ln)
        post_parse = prc.compare_architecture_policies(_MIN_POLICY, bad_ast)
        self.assertEqual([h.code for h in post_parse], ["RATCHET_POLICY_PARSE_ERROR"])
        self.assertIsNone(post_parse[0].side)

        # Pre-image map/set/layer type errors emit side="PARENT" at pre-image lines.
        pre_exit_ln = next(
            i for i, l in enumerate(_MIN_POLICY.splitlines(), 1)
            if l.startswith("ALL_EXIT_CEILINGS =")
        )
        bad_pre_map = _MIN_POLICY.replace(
            'ALL_EXIT_CEILINGS = MappingProxyType({"install.py": 2})',
            "ALL_EXIT_CEILINGS = 99",
        )
        pre_m = prc.compare_architecture_policies(bad_pre_map, shifted_post)
        self.assertEqual([h.code for h in pre_m], ["RATCHET_POLICY_TYPE_ERROR"])
        self.assertEqual(pre_m[0].side, "PARENT")
        self.assertEqual(pre_m[0].line, pre_exit_ln)

        bad_pre_set = _MIN_POLICY.replace(
            'RETIRED_PATHS = frozenset({"src/lib/old.py"})',
            "RETIRED_PATHS = 123",
        )
        pre_s = prc.compare_architecture_policies(bad_pre_set, shifted_post)
        self.assertEqual([h.code for h in pre_s], ["RATCHET_POLICY_TYPE_ERROR"])
        self.assertEqual(pre_s[0].side, "PARENT")
        self.assertEqual(pre_s[0].line, pre_ret_ln)

        bad_pre_layer = _MIN_POLICY.replace(
            'LAYER_IMPORT_POLICIES = (\n'
            '    LayerImportPolicy(policy_id="core_row", path_prefixes=("src/core/",)),\n'
            ')',
            "LAYER_IMPORT_POLICIES = 123",
        )
        pre_l = prc.compare_architecture_policies(bad_pre_layer, shifted_post)
        self.assertEqual([h.code for h in pre_l], ["RATCHET_POLICY_TYPE_ERROR"])
        self.assertEqual(pre_l[0].side, "PARENT")

    def test_core_ratchet_paths_ceilings_loc_sets_and_layer_policies(self) -> None:
        # Direct ceiling increase + aggregate sum increase + sum exceeds cap.
        raised = _MIN_POLICY.replace('"src/lib/a.py": 2', '"src/lib/a.py": 4')
        hits_raised = prc.compare_architecture_policies(_MIN_POLICY, raised)
        self.assertEqual(
            {h.code for h in hits_raised},
            {
                "RATCHET_CEILING_INCREASED",
                "RATCHET_CEILING_SUM_INCREASED",
                "RATCHET_CEILING_SUM_EXCEEDS_CAP",
            },
        )

        # Post-rename ceiling transfer that raises the value fails with RATCHET_CEILING_INCREASED.
        renamed_up = _MIN_POLICY.replace('"src/lib/a.py": 2', '"src/lib/a_new.py": 3')
        hits_ren = prc.compare_architecture_policies(
            _MIN_POLICY,
            renamed_up,
            renamed_paths={"src/lib/a.py": "src/lib/a_new.py"},
        )
        self.assertIn("RATCHET_CEILING_INCREASED", {h.code for h in hits_ren})
        self.assertTrue(any("src/lib/a.py" in h.message for h in hits_ren))

        # OVERSIZED_LEGACY_FILE_MAX_LOC uses check_sum=False (no SUM_INCREASED).
        loc_up = _MIN_POLICY.replace('"src/lib/big.py": 600', '"src/lib/big.py": 650')
        hits_loc = prc.compare_architecture_policies(_MIN_POLICY, loc_up)
        self.assertEqual([h.code for h in hits_loc], ["RATCHET_CEILING_INCREASED"])
        loc_down = _MIN_POLICY.replace('"src/lib/big.py": 600', '"src/lib/big.py": 550')
        self.assertEqual(prc.compare_architecture_policies(_MIN_POLICY, loc_down), ())

        # Debt set expansion and retired path removal.
        debt_up = _MIN_POLICY.replace(
            'LEGACY_UNRATCHETED_LIB_MODULES = frozenset({"src/lib/legacy.py"})',
            'LEGACY_UNRATCHETED_LIB_MODULES = frozenset({"src/lib/legacy.py", "src/lib/new.py"})',
        )
        hits_debt = prc.compare_architecture_policies(_MIN_POLICY, debt_up)
        self.assertEqual([h.code for h in hits_debt], ["RATCHET_DEBT_SET_EXPANDED"])

        ret_drop = _MIN_POLICY.replace(
            'RETIRED_PATHS = frozenset({"src/lib/old.py"})',
            "RETIRED_PATHS = frozenset()",
        )
        hits_ret = prc.compare_architecture_policies(_MIN_POLICY, ret_drop)
        self.assertEqual([h.code for h in hits_ret], ["RATCHET_RETIRED_PATH_REMOVED"])

        # LAYER_IMPORT_POLICIES regression forwarding (dropped policy row).
        layer_drop = _MIN_POLICY.replace(
            '    LayerImportPolicy(policy_id="core_row", path_prefixes=("src/core/",)),\n',
            "",
        )
        hits_layer = prc.compare_architecture_policies(_MIN_POLICY, layer_drop)
        self.assertTrue(hits_layer)
        self.assertTrue(
            any("core_row" in h.message for h in hits_layer), hits_layer
        )


class Stage0RatchetPathsTest(unittest.TestCase):
    """Covers `stage0_ratchet_paths` helpers and `RETIRED_PATHS` type checks."""

    def test_path_helpers_and_find_by_norm(self) -> None:
        self.assertTrue(srp.is_non_test_python("src/lib/täst_中文_🚀.py"))
        self.assertFalse(srp.is_non_test_python("tests/foo_test.py"))
        self.assertFalse(
            srp.is_non_test_python("src/lib/a.py", mount_prefix="tools/emu-dev-cli/")
        )
        self.assertTrue(
            srp.is_non_test_python(
                "tools/emu-dev-cli/src/lib/täst_中文_🚀.py",
                mount_prefix="tools/emu-dev-cli/",
            )
        )
        texts = {
            "BUILD.bazel": "# root\n",
            "tools/emu-dev-cli/BUILD.bazel": "# tool\n",
            "./tools/emu-dev-cli/src/core/architecture_policies.py": "X = 1\n",
        }
        self.assertEqual(
            srp.find_by_norm(texts, "BUILD.bazel", mount_prefix="tools/emu-dev-cli/"),
            ("tools/emu-dev-cli/BUILD.bazel", "# tool\n"),
        )
        self.assertEqual(
            srp.find_by_norm(
                texts, "src/core/architecture_policies.py",
                mount_prefix="tools/emu-dev-cli/",
            ),
            ("./tools/emu-dev-cli/src/core/architecture_policies.py", "X = 1\n"),
        )
        self.assertIsNone(
            srp.find_by_norm(texts, "missing.py", mount_prefix="tools/emu-dev-cli/")
        )
        self.assertTrue(srp.needs_blob_read("BUILD.bazel", None, ""))
        self.assertFalse(srp.needs_blob_read("README.md", "docs/x.md", ""))

    def test_extract_retired_paths_fails_closed_on_bad_type_or_elements(self) -> None:
        for body, bad_tok in (
            ("RETIRED_PATHS = 123\n", "123"),
            ("RETIRED_PATHS = 'src/a.py'\n", "str"),
            ('RETIRED_PATHS = frozenset({"src/a.py", 42})\n', "42"),
            ('RETIRED_PATHS = frozenset({"src/a.py", None})\n', "None"),
            ('RETIRED_PATHS = ("src/a.py", False)\n', "False"),
        ):
            with self.subTest(body=body):
                found, errs = srio.extract_retired_paths_with_errors(body, None)
                self.assertEqual(found, frozenset())
                self.assertEqual([e.code for e in errs], ["RATCHET_POLICY_PARSE_ERROR"])
                self.assertIn(bad_tok, errs[0].message)

        good, errs = srio.extract_retired_paths_with_errors(
            'RETIRED_PATHS = frozenset({"src/lib/täst_中文_🚀.py"})\n',
            'RETIRED_PATHS = frozenset({"src/lib/old.py"})\n',
        )
        self.assertEqual(errs, ())
        self.assertEqual(
            good,
            frozenset({"src/lib/täst_中文_🚀.py", "src/lib/old.py"}),
        )


class Stage0RatchetIoFailClosedTest(unittest.TestCase):
    """Covers fail-closed edge cases in `load_commit_ratchet_snapshot`."""

    def test_missing_pre_or_post_blob_fails_closed_unless_gitlink(self) -> None:
        # Modified file whose pre-image returns None (missing) -> fail closed!
        for status in ("M", "D", "R", "T"):
            with self.subTest(missing_pre_status=status):
                old_p = "src/core/architecture_policies.py"
                new_p = "src/core/moved.py" if status == "R" else old_p
                entry = TreeDiffEntry(
                    status, old_p, None if status == "D" else new_p,
                    "1" * 40, "0" * 40 if status == "D" else "2" * 40,
                    old_mode="100644", new_mode="100644",
                )
                prov = _StubDiffProvider(
                    (entry,),
                    pre_blobs={},
                    blobs={new_p: "X = 1\n"} if status != "D" else {},
                )
                snap, errs = srio.load_commit_ratchet_snapshot(prov, "dead1234")
                self.assertIsNone(snap)
                self.assertEqual([e.code for e in errs], ["RATCHET_PROVIDER_ERROR"])
                self.assertEqual(errs[0].side, "PARENT")
                self.assertIn(old_p, errs[0].message)
                self.assertIn("dead1234", errs[0].message)

        # Missing post-image on non-gitlink M / R -> fail closed!
        for status in ("M", "R"):
            with self.subTest(missing_post_status=status):
                old_p = "src/lib/täst_中文_🚀.py"
                new_p = "src/lib/moved_🚀.py" if status == "R" else old_p
                entry = TreeDiffEntry(
                    status, old_p, new_p, "1" * 40, "2" * 40,
                    old_mode="100644", new_mode="100644",
                )
                prov = _StubDiffProvider(
                    (entry,), pre_blobs={old_p: "X = 1\n"}, blobs={},
                )
                snap, errs = srio.load_commit_ratchet_snapshot(prov, "cafe5678")
                self.assertIsNone(snap)
                self.assertEqual([e.code for e in errs], ["RATCHET_PROVIDER_ERROR"])
                self.assertIsNone(errs[0].side)
                self.assertIn(new_p, errs[0].message)
                self.assertIn("cafe5678", errs[0].message)

        # Gitlink (`160000`) returning None does NOT emit provider error.
        gitlink = TreeDiffEntry(
            "T", "src/lib/sub.py", "src/lib/sub.py", "1" * 40, "2" * 40,
            old_mode="160000", new_mode="100644",
        )
        gl_prov = _StubDiffProvider(
            (gitlink,), pre_blobs={}, blobs={"src/lib/sub.py": "X = 1\n"},
        )
        snap, errs = srio.load_commit_ratchet_snapshot(gl_prov, "abc123")
        self.assertEqual(errs, ())
        self.assertIsNotNone(snap)

    def test_untouched_bad_retired_paths_during_delete_fails_closed(self) -> None:
        del_entry = TreeDiffEntry(
            "D", "src/lib/x.py", None, "1" * 40, "0" * 40, old_mode="100644",
        )
        prov = _StubDiffProvider(
            (del_entry,),
            pre_blobs={"src/lib/x.py": "X = 1\n"},
            blobs={
                "src/core/architecture_policies.py":
                    'RETIRED_PATHS = frozenset({"src/lib/x.py", 42})\n',
            },
        )
        snap, errs = srio.load_commit_ratchet_snapshot(prov, "abc123")
        self.assertIsNone(snap)
        self.assertEqual([e.code for e in errs], ["RATCHET_POLICY_PARSE_ERROR"])
        self.assertIn("42", errs[0].message)

        # Valid untouched manifest boundary + RETIRED_PATHS extraction passes.
        ok_prov = _StubDiffProvider(
            (del_entry,),
            pre_blobs={
                "src/lib/x.py": "X = 1\n",
                "src/lib/formal/manifest.py": _MIN_MANIFEST,
            },
            blobs={
                "src/core/architecture_policies.py": _MIN_POLICY,
                "src/lib/formal/manifest.py": _MIN_MANIFEST,
            },
        )
        ok_snap, ok_errs = srio.load_commit_ratchet_snapshot(ok_prov, "abc123")
        self.assertEqual(ok_errs, ())
        assert ok_snap is not None
        self.assertEqual(
            ok_snap.protected_boundary_globs,
            frozenset({"src/core/**", "src/lib/formal/**"}),
        )
        self.assertIn("src/lib/old.py", ok_snap.extra_retired_paths)

    def test_decoy_mount_prefix_in_aemu_repo_cannot_bypass_ratchet(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with TempGitRepo(Path(td) / "aemu") as repo:
                repo.write_file(
                    "tools/emu-dev-cli/src/core/architecture_policies.py",
                    _MIN_POLICY,
                )
                repo.write_file(
                    "tools/emu-dev-cli/BUILD.bazel",
                    'TEST_GLOB_PATTERNS = ["tests/**/*_test.py"]\n',
                )
                repo.write_file(
                    "tools/emu-dev-cli/src/lib/täst_中文_🚀.py",
                    "__PURE_ZERO_IO__ = True\nVAL = 1\n",
                )
                repo.git.add(["."], cwd=repo.path, check=True)
                repo.git.commit("chore: seed\n", cwd=repo.path, check=True)

                # Add decoy file & decoy BUILD.bazel under superproject prefix
                # while modifying a real `tools/emu-dev-cli/` file.
                repo.write_file(
                    "hardware/google/aemu/tools/emu-dev-cli/decoy.txt", "hi\n"
                )
                repo.write_file(
                    "hardware/google/aemu/tools/emu-dev-cli/BUILD.bazel",
                    "# decoy\n",
                )
                repo.write_file(
                    "tools/emu-dev-cli/src/lib/täst_中文_🚀.py", "VAL = 2\n"
                )
                repo.git.add(["."], cwd=repo.path, check=True)
                repo.git.commit("feat: decoy\n", cwd=repo.path, check=True)

                prov = GitBlobCommitFileProvider(repo.path)
                snap, errs = srio.load_commit_ratchet_snapshot(
                    prov, repo.head_sha()
                )
                self.assertEqual(errs, ())
                assert snap is not None
                self.assertEqual(snap.tool_mount_prefix, "tools/emu-dev-cli/")
                self.assertIn(
                    "tools/emu-dev-cli/src/lib/täst_中文_🚀.py", snap.pre_texts
                )
                self.assertIn(
                    "tools/emu-dev-cli/src/lib/täst_中文_🚀.py", snap.post_texts
                )

    def test_decoy_mount_prefix_in_standalone_repo_cannot_bypass(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with TempGitRepo(Path(td) / "standalone") as repo:
                repo.write_file("src/core/architecture_policies.py", _MIN_POLICY)
                repo.write_file("BUILD.bazel", "# standalone\n")
                repo.git.add(["."], cwd=repo.path, check=True)
                repo.git.commit("chore: seed\n", cwd=repo.path, check=True)

                repo.write_file("tools/emu-dev-cli/decoy.txt", "decoy\n")
                repo.write_file("tools/emu-dev-cli/BUILD.bazel", "# decoy\n")
                repo.write_file(
                    "src/core/architecture_policies.py",
                    _MIN_POLICY.replace('"src/lib/b.py": 1', '"src/lib/b.py": 9'),
                )
                repo.git.add(["."], cwd=repo.path, check=True)
                repo.git.commit("feat: decoy\n", cwd=repo.path, check=True)

                prov = GitBlobCommitFileProvider(repo.path)
                snap, errs = srio.load_commit_ratchet_snapshot(
                    prov, repo.head_sha()
                )
                self.assertEqual(errs, ())
                assert snap is not None
                self.assertEqual(snap.tool_mount_prefix, "")
                self.assertIn("src/core/architecture_policies.py", snap.pre_texts)

    def test_decoy_anchor_from_earlier_commit_fails_closed(self) -> None:
        for real, decoy in (
            ("tools/emu-dev-cli/",
             "hardware/google/aemu/tools/emu-dev-cli/BUILD.bazel"),
            ("", "tools/emu-dev-cli/BUILD.bazel"),
        ):
            with self.subTest(decoy=decoy), tempfile.TemporaryDirectory() as td:
                with TempGitRepo(Path(td) / "repo") as repo:
                    repo.write_file(
                        f"{real}src/core/architecture_policies.py", _MIN_POLICY)
                    repo.write_file(f"{real}BUILD.bazel", "# tool\n")
                    repo.git.add(["."], cwd=repo.path, check=True)
                    repo.git.commit("chore: seed\n", cwd=repo.path, check=True)
                    # Commit 1 only adds the decoy anchor (passes Stage 0).
                    repo.write_file(decoy, "# decoy\n")
                    repo.git.add(["."], cwd=repo.path, check=True)
                    repo.git.commit("chore: decoy\n", cwd=repo.path, check=True)
                    # Commit 2 raises a real ceiling.
                    repo.write_file(
                        f"{real}src/core/architecture_policies.py",
                        _MIN_POLICY.replace('"src/lib/b.py": 1', '"src/lib/b.py": 9'),
                    )
                    repo.git.add(["."], cwd=repo.path, check=True)
                    repo.git.commit("feat: raise\n", cwd=repo.path, check=True)
                    snap, errs = srio.load_commit_ratchet_snapshot(
                        GitBlobCommitFileProvider(repo.path), repo.head_sha()
                    )
                    self.assertIsNone(snap)
                    self.assertEqual(
                        [e.code for e in errs], ["RATCHET_MOUNT_PREFIX_AMBIGUOUS"]
                    )
                    self.assertIn(repr(decoy.removesuffix("BUILD.bazel")),
                                  errs[0].message)

    def test_working_tree_provider_mount_probe_and_merge_commit_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with TempGitRepo(Path(td) / "wt") as repo:
                repo.write_file("BUILD.bazel", "# root build\n")
                repo.write_file(
                    "tools/emu-dev-cli/BUILD.bazel",
                    'TEST_GLOB_PATTERNS = ["tests/**/*_test.py"]\n',
                )
                repo.write_file(
                    "tools/emu-dev-cli/src/lib/manifest_x.py", "X = 1\n"
                )
                repo.git.add(["."], cwd=repo.path, check=True)
                repo.git.commit("chore: seed\n", cwd=repo.path, check=True)
                root_sha = repo.head_sha()

                # WORKING_TREE_REF deleting root BUILD.bazel resolves mount prefix
                # `tools/emu-dev-cli/` via HEAD pre-image probe and ignores root file.
                wt_prov = WorkingTreeFileProvider(repo.path)
                del_root = TreeDiffEntry(
                    "D", "BUILD.bazel", None, "1" * 40, "0" * 40, old_mode="100644"
                )
                snap, errs = srio.load_commit_ratchet_snapshot(
                    wt_prov, WORKING_TREE_REF, diff_entries=(del_root,)
                )
                self.assertEqual(errs, ())
                assert snap is not None
                self.assertEqual(snap.tool_mount_prefix, "tools/emu-dev-cli/")
                self.assertNotIn("BUILD.bazel", snap.pre_texts)

                # `--no-ff` merge commit fails closed through `git_provider.diff_commit`.
                repo.write_file("tools/emu-dev-cli/src/lib/a.py", "A = 1\n")
                repo.git.add(["."], cwd=repo.path, check=True)
                repo.git.commit("feat: main\n", cwd=repo.path, check=True)
                main_sha = repo.head_sha()
                subprocess.run(
                    ["git", "checkout", "-b", "side", root_sha],
                    cwd=str(repo.path), check=True, capture_output=True,
                )
                repo.write_file("tools/emu-dev-cli/src/lib/b.py", "B = 1\n")
                repo.git.add(["."], cwd=repo.path, check=True)
                repo.git.commit("feat: side\n", cwd=repo.path, check=True)
                subprocess.run(
                    ["git", "merge", "--no-ff", "-m", "merge", main_sha],
                    cwd=str(repo.path), check=True, capture_output=True,
                )
                merge_snap, merge_errs = srio.load_commit_ratchet_snapshot(
                    wt_prov, repo.head_sha()
                )
                self.assertIsNone(merge_snap)
                self.assertEqual(
                    [e.code for e in merge_errs], ["RATCHET_PROVIDER_ERROR"]
                )

    def test_root_commit_prefix_probe_and_provider_error(self) -> None:
        class _RootProbeProvider(_StubDiffProvider):
            def __init__(self, entries, *, existing=(), fail_exists=False, **kw):
                super().__init__(entries, **kw)
                self._existing = frozenset(existing)
                self._fail_exists = fail_exists

            def read_pre_image(self, commit_sha, rel_path, **kw):
                del commit_sha, rel_path, kw
                return ""

            def file_exists(self, commit_sha, rel_path):
                del commit_sha
                if self._fail_exists:
                    raise CommitFileProviderError("git object DB offline")
                return rel_path in self._existing

        entry = TreeDiffEntry(
            "M",
            "tools/emu-dev-cli/src/lib/a.py",
            "tools/emu-dev-cli/src/lib/a.py",
            "1" * 40,
            "2" * 40,
            old_mode="100644",
            new_mode="100644",
        )
        ok_prov = _RootProbeProvider(
            (entry,),
            existing=("tools/emu-dev-cli/BUILD.bazel",),
            blobs={"tools/emu-dev-cli/src/lib/a.py": "X = 1\n"},
        )
        snap, errs = srio.load_commit_ratchet_snapshot(ok_prov, "root123")
        self.assertEqual(errs, ())
        assert snap is not None
        self.assertEqual(snap.tool_mount_prefix, "tools/emu-dev-cli/")

        err_prov = _RootProbeProvider((entry,), fail_exists=True)
        bad_snap, bad_errs = srio.load_commit_ratchet_snapshot(err_prov, "root123")
        self.assertIsNone(bad_snap)
        self.assertEqual([e.code for e in bad_errs], ["RATCHET_PROVIDER_ERROR"])
        self.assertIn("git object DB offline", bad_errs[0].message)

    def test_working_tree_ref_without_diff_entries_returns_empty(self) -> None:
        prov = InMemoryCommitFileProvider()
        snap, errs = srio.load_commit_ratchet_snapshot(prov, WORKING_TREE_REF)
        self.assertIsNone(snap)
        self.assertEqual(errs, ())

    def test_pre_image_manifest_parse_error_and_modified_retired_merge(self) -> None:
        del_entry = TreeDiffEntry(
            "D", "src/lib/x.py", None, "1" * 40, "0" * 40, old_mode="100644",
        )
        bad_man_prov = _StubDiffProvider(
            (del_entry,),
            pre_blobs={
                "src/lib/x.py": "X = 1\n",
                "src/lib/formal/manifest.py": "RETIRED_PATHS = compute()\n",
            },
            blobs={
                "src/core/architecture_policies.py": _MIN_POLICY,
                "src/lib/formal/manifest.py": "RETIRED_PATHS = compute()\n",
            },
        )
        snap, errs = srio.load_commit_ratchet_snapshot(bad_man_prov, "abc123")
        self.assertIsNone(snap)
        # Untouched manifest.py with a parse error must emit a single PARENT error.
        self.assertEqual([e.code for e in errs], ["RATCHET_MANIFEST_PARSE_ERROR"])
        self.assertEqual(errs[0].side, "PARENT")

        # Untouched valid manifest.py still supplies normalized RETIRED_PATHS.
        valid_untouched_man = (
            'RETIRED_PATHS = frozenset({"tools/emu-dev-cli/src/lib/x.py"})\n'
            'VERIFIER_SELF_MODIFICATION_GLOBS = ProtectedPackageBoundary(\n'
            '    included_subtree_globs=("src/core/**",),\n)\n'
        )
        ok_untouched_prov = _StubDiffProvider(
            (del_entry,),
            pre_blobs={
                "src/lib/x.py": "X = 1\n",
                "src/lib/formal/manifest.py": valid_untouched_man,
            },
            blobs={
                "src/core/architecture_policies.py": _MIN_POLICY,
                "src/lib/formal/manifest.py": valid_untouched_man,
            },
        )
        u_snap, u_errs = srio.load_commit_ratchet_snapshot(ok_untouched_prov, "abc123")
        self.assertEqual(u_errs, ())
        assert u_snap is not None
        self.assertEqual(
            u_snap.extra_retired_paths,
            frozenset({"src/lib/old.py", "src/lib/x.py"}),
        )

        # Modified policy + manifest blobs during a delete merge RETIRED_PATHS.
        mod_pol = TreeDiffEntry(
            "M",
            "src/core/architecture_policies.py",
            "src/core/architecture_policies.py",
            "1" * 40,
            "2" * 40,
            old_mode="100644",
            new_mode="100644",
        )
        mod_man = TreeDiffEntry(
            "M",
            "src/lib/formal/manifest.py",
            "src/lib/formal/manifest.py",
            "1" * 40,
            "2" * 40,
            old_mode="100644",
            new_mode="100644",
        )
        merge_prov = _StubDiffProvider(
            (del_entry, mod_pol, mod_man),
            pre_blobs={
                "src/lib/x.py": "X = 1\n",
                "src/core/architecture_policies.py": _MIN_POLICY,
                "src/lib/formal/manifest.py": _MIN_MANIFEST,
            },
            blobs={
                "src/core/architecture_policies.py":
                    'RETIRED_PATHS = frozenset({"src/lib/from_policy.py"})\n',
                "src/lib/formal/manifest.py":
                    'RETIRED_PATHS = frozenset({"src/lib/from_manifest.py"})\n'
                    'VERIFIER_SELF_MODIFICATION_GLOBS = ProtectedPackageBoundary(\n'
                    '    included_subtree_globs=("src/core/**",),\n)\n',
            },
        )
        m_snap, m_errs = srio.load_commit_ratchet_snapshot(merge_prov, "abc123")
        self.assertEqual(m_errs, ())
        assert m_snap is not None
        self.assertEqual(
            m_snap.extra_retired_paths,
            frozenset({"src/lib/from_policy.py", "src/lib/from_manifest.py"}),
        )

    def test_rename_entry_hydrates_renamed_paths_and_blobs(self) -> None:
        ren_entry = TreeDiffEntry(
            "R",
            "src/lib/old_mod.py",
            "src/lib/new_mod.py",
            "1" * 40,
            "2" * 40,
            old_mode="100644",
            new_mode="100644",
        )
        prov = _StubDiffProvider(
            (ren_entry,),
            pre_blobs={
                "src/lib/old_mod.py": "__PURE_ZERO_IO__ = True\n",
                "src/lib/formal/manifest.py": _MIN_MANIFEST,
            },
            blobs={
                "src/lib/new_mod.py": "__PURE_ZERO_IO__ = True\n",
                "src/core/architecture_policies.py": _MIN_POLICY,
                "src/lib/formal/manifest.py": _MIN_MANIFEST,
            },
        )
        snap, errs = srio.load_commit_ratchet_snapshot(prov, "ren123")
        self.assertEqual(errs, ())
        assert snap is not None
        self.assertEqual(
            dict(snap.renamed_paths), {"src/lib/old_mod.py": "src/lib/new_mod.py"}
        )
        self.assertIn("src/lib/old_mod.py", snap.pre_texts)
        self.assertIn("src/lib/new_mod.py", snap.post_texts)

    def test_typechange_gitlink_tracks_deletion_and_missing_post_blob_fails_closed(self) -> None:
        # Regular file replaced by gitlink (`100644 -> 160000`) counts as deletion and loads context.
        to_gitlink = TreeDiffEntry(
            "T", "src/lib/mod.py", "src/lib/mod.py", "1" * 40, "2" * 40,
            old_mode="100644", new_mode="160000",
        )
        prov_del = _StubDiffProvider(
            (to_gitlink,),
            pre_blobs={
                "src/lib/mod.py": "__PURE_ZERO_IO__ = True\n",
                "src/lib/formal/manifest.py": _MIN_MANIFEST,
            },
            blobs={
                "src/core/architecture_policies.py": _MIN_POLICY,
                "src/lib/formal/manifest.py": _MIN_MANIFEST,
            },
        )
        snap, errs = srio.load_commit_ratchet_snapshot(prov_del, "tc1")
        self.assertEqual(errs, ())
        assert snap is not None
        self.assertIn("src/lib/mod.py", snap.deleted_paths)
        self.assertIn("src/lib/old.py", snap.extra_retired_paths)

        # Gitlink replaced by regular file (`160000 -> 100644`) with missing post blob fails closed.
        from_gitlink = TreeDiffEntry(
            "T", "src/lib/mod.py", "src/lib/mod.py", "1" * 40, "2" * 40,
            old_mode="160000", new_mode="100644",
        )
        prov_missing = _StubDiffProvider((from_gitlink,), pre_blobs={}, blobs={})
        snap2, errs2 = srio.load_commit_ratchet_snapshot(prov_missing, "tc2")
        self.assertIsNone(snap2)
        self.assertEqual([e.code for e in errs2], ["RATCHET_PROVIDER_ERROR"])

        # Regular file replaced by symlink (`100644 -> 120000`) counts as deletion, loads context,
        # and does not hydrate the symlink target into `post_texts`.
        to_symlink = TreeDiffEntry(
            "T", "src/lib/mod.py", "src/lib/mod.py", "1" * 40, "2" * 40,
            old_mode="100644", new_mode="120000",
        )
        prov_sym_del = _StubDiffProvider(
            (to_symlink,),
            pre_blobs={
                "src/lib/mod.py": "__PURE_ZERO_IO__ = True\n",
                "src/lib/formal/manifest.py": _MIN_MANIFEST,
            },
            blobs={
                "src/lib/mod.py": "a/b.py\n",
                "src/core/architecture_policies.py": _MIN_POLICY,
                "src/lib/formal/manifest.py": _MIN_MANIFEST,
            },
        )
        snap_sym, errs_sym = srio.load_commit_ratchet_snapshot(prov_sym_del, "tc3")
        self.assertEqual(errs_sym, ())
        assert snap_sym is not None
        self.assertIn("src/lib/mod.py", snap_sym.deleted_paths)
        self.assertIn("src/lib/old.py", snap_sym.extra_retired_paths)
        self.assertIn("src/lib/mod.py", snap_sym.pre_texts)
        self.assertNotIn("src/lib/mod.py", snap_sym.post_texts)

        # Symlink replaced by regular file (`120000 -> 100644`) skips pre-image symlink hydration
        # and still requires the post-image regular file blob.
        from_symlink = TreeDiffEntry(
            "T", "src/lib/mod.py", "src/lib/mod.py", "1" * 40, "2" * 40,
            old_mode="120000", new_mode="100644",
        )
        prov_sym_ok = _StubDiffProvider(
            (from_symlink,),
            pre_blobs={"src/lib/mod.py": "a/b.py\n"},
            blobs={"src/lib/mod.py": "X = 1\n"},
        )
        snap_from_sym, errs_from_sym = srio.load_commit_ratchet_snapshot(prov_sym_ok, "tc4")
        self.assertEqual(errs_from_sym, ())
        assert snap_from_sym is not None
        self.assertNotIn("src/lib/mod.py", snap_from_sym.deleted_paths)
        self.assertNotIn("src/lib/mod.py", snap_from_sym.pre_texts)
        self.assertEqual(snap_from_sym.post_texts.get("src/lib/mod.py"), "X = 1\n")
        prov_sym_miss = _StubDiffProvider((from_symlink,), pre_blobs={}, blobs={})
        snap_sym_miss, errs_sym_miss = srio.load_commit_ratchet_snapshot(prov_sym_miss, "tc5")
        self.assertIsNone(snap_sym_miss)
        self.assertEqual([e.code for e in errs_sym_miss], ["RATCHET_PROVIDER_ERROR"])

    def test_deleted_or_renamed_malformed_pre_manifest_emits_parse_error(self) -> None:
        del_man = TreeDiffEntry(
            "D", "src/lib/formal/manifest.py", None, "1" * 40, "0" * 40,
            old_mode="100644",
        )
        prov = _StubDiffProvider(
            (del_man,),
            pre_blobs={"src/lib/formal/manifest.py": "RETIRED_PATHS = compute()\n"},
            blobs={"src/core/architecture_policies.py": _MIN_POLICY},
        )
        snap, errs = srio.load_commit_ratchet_snapshot(prov, "delman1")
        self.assertIsNone(snap)
        self.assertEqual([e.code for e in errs], ["RATCHET_MANIFEST_PARSE_ERROR"])
        self.assertEqual(errs[0].side, "PARENT")

    def test_compare_architecture_policies_normalizes_and_forwards_deleted_paths(self) -> None:
        base_pol = _MIN_POLICY.replace(
            '    LayerImportPolicy(policy_id="core_row", path_prefixes=("src/core/",)),',
            '    LayerImportPolicy(policy_id="core_row", path_prefixes=("src/core/",), min_matched_files=2),',
        )
        post_pol = base_pol.replace("min_matched_files=2", "min_matched_files=1")
        # Lowering `min_matched_files` from 2 -> 1 succeeds only when a matching deleted file
        # is normalized and forwarded into `compare_layer_import_policies`.
        self.assertEqual(
            prc.compare_architecture_policies(
                base_pol, post_pol,
                deleted_paths=frozenset({"./src\\core\\legacy.py"}),
            ),
            (),
        )
        self.assertEqual(
            prc.compare_architecture_policies(
                base_pol, post_pol,
                deleted_paths=frozenset({"tools/emu-dev-cli/src/core/legacy.py", "other/unrelated.py"}),
                mount_prefix="tools/emu-dev-cli/",
            ),
            (),
        )
        # Unrelated mount prefix is filtered out, so lowering `min_matched_files` fails closed.
        miss_hits = prc.compare_architecture_policies(
            base_pol, post_pol,
            deleted_paths=frozenset({"other_root/src/core/legacy.py"}),
            mount_prefix="tools/emu-dev-cli/",
        )
        self.assertEqual([h.code for h in miss_hits], ["RATCHET_POLICY_WEAKENED"])

    def test_blob_read_provider_errors_fail_closed_with_side_attribution(self) -> None:
        mod_entry = TreeDiffEntry(
            "M", "src/lib/pure.py", "src/lib/pure.py", "1" * 40, "2" * 40,
            old_mode="100644", new_mode="100644",
        )

        class _ErrBlobProvider(InMemoryCommitFileProvider):
            def diff_commit(self, commit_sha: str, *, detect_renames: bool = True):
                return (mod_entry,)

        # Pre-image blob read error -> RATCHET_PROVIDER_ERROR with side="PARENT".
        pre_prov = _ErrBlobProvider(
            pre_blobs={"src/lib/pure.py": "__PURE_ZERO_IO__ = True\n"},
            blobs={"src/lib/pure.py": "X = 1\n"},
            pre_error_codes={"src/lib/pure.py": "BLOB_READ_FAILED"},
        )
        snap_pre, errs_pre = srio.load_commit_ratchet_snapshot(pre_prov, "pre_err_sha")
        self.assertIsNone(snap_pre)
        self.assertEqual([e.code for e in errs_pre], ["RATCHET_PROVIDER_ERROR"])
        self.assertEqual(errs_pre[0].side, "PARENT")

        # Post-image blob read error -> RATCHET_PROVIDER_ERROR with side=None.
        post_prov = _ErrBlobProvider(
            pre_blobs={"src/lib/pure.py": "__PURE_ZERO_IO__ = True\n"},
            blobs={"src/lib/pure.py": "X = 1\n"},
            error_codes={"src/lib/pure.py": "BLOB_READ_FAILED"},
        )
        snap_post, errs_post = srio.load_commit_ratchet_snapshot(post_prov, "post_err_sha")
        self.assertIsNone(snap_post)
        self.assertEqual([e.code for e in errs_post], ["RATCHET_PROVIDER_ERROR"])
        self.assertIsNone(errs_post[0].side)


if __name__ == "__main__":
    unittest.main()
