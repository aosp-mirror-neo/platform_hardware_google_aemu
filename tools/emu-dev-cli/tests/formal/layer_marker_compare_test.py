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
"""Unit tests for `layer_policy_compare` and `marker_ratchet_compare`."""

from __future__ import annotations

from pathlib import Path
from types import MappingProxyType
import unittest

from core.architecture_types import LayerImportPolicy
from core.architecture_validators import validate_pure_zero_io_module
from lib.commit_file_provider import glob_match_posix
from lib.formal import (
    layer_policy_compare as lpc,
    marker_ratchet_compare as mrc,
)
from lib.formal.policy_ast_types import RatchetDiffSnapshot

REPO_ROOT: Path = Path(__file__).absolute().parents[2]

_MANIFEST = """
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
    included_subtree_globs=(
        "src/core/**",
        "src/lib/formal/**",
        "src/lib/formal/pinned.py",
    ),
)
"""


def _base_policy(**overrides) -> LayerImportPolicy:
    defaults = dict(
        policy_id="row",
        path_prefixes=("src/install/",),
        exact_paths=frozenset({"install.py"}),
        excluded_prefixes=("src/install/legacy/",),
        excluded_exact_paths=frozenset({"src/install/debt.py"}),
        allowed_top_level=frozenset({"clients", "core"}),
        forbidden_top_level=frozenset({"commands"}),
        allow_stdlib=False,
        scoped_optional_top_level=MappingProxyType({
            "src/install/opt.py": frozenset({"yaml", "targets"}),
        }),
        scoped_dotted_allowlists=MappingProxyType({
            "core": frozenset({"core.a"}),
        }),
        inherits_scoped_dotted_from=("base",),
        derive_self_dotted_package="core",
        forbidden_dotted_prefixes=frozenset({"lib.formal"}),
        min_matched_files=3,
        allow_empty_until_present=False,
    )
    defaults.update(overrides)
    return LayerImportPolicy(**defaults)


class LayerPolicyCompareTest(unittest.TestCase):
    """Covers `layer_policy_compare` monotonicity helpers and type checks."""

    def test_pure_zero_io_modules_pass_validator(self) -> None:
        for rel in (
            "src/lib/formal/layer_policy_compare.py",
            "src/lib/formal/marker_ratchet_compare.py",
        ):
            with self.subTest(rel=rel):
                src = (REPO_ROOT / rel).read_text(encoding="utf-8")
                self.assertEqual(validate_pure_zero_io_module(src, rel), [])

    def test_non_expanding_set_tracks_one_to_one_rename(self) -> None:
        pre = frozenset({"src/a.py"})
        # One-to-one transfer succeeds.
        self.assertEqual(
            lpc.compare_non_expanding_set(
                "SET", pre, frozenset({"src/b.py"}),
                file_path="p.py", line=10, new_to_old={"src/b.py": "src/a.py"},
            ),
            [],
        )
        # Many-to-one rename only transfers once (`claimed`).
        hits = lpc.compare_non_expanding_set(
            "SET", pre, frozenset({"src/b.py", "src/c.py"}),
            file_path="p.py", line=10,
            new_to_old={"src/b.py": "src/a.py", "src/c.py": "src/a.py"},
        )
        self.assertEqual([h.code for h in hits], ["RATCHET_DEBT_SET_EXPANDED"])
        self.assertIn("src/c.py", hits[0].message)

    def test_non_shrinking_set_suggested_fix_omits_impossible_retire(self) -> None:
        # `allow_rename_or_retire=False` (e.g. RETIRED_PATHS) emits crisp Keep.
        no_retire = lpc.compare_non_shrinking_set(
            "RETIRED_PATHS",
            frozenset({"src/old.py"}),
            frozenset(),
            file_path="p.py",
            line=5,
            code="RATCHET_RETIRED_PATH_REMOVED",
            allow_rename_or_retire=False,
        )
        self.assertEqual(len(no_retire), 1)
        self.assertEqual(
            no_retire[0].suggested_fix,
            "Keep `src/old.py` in `RETIRED_PATHS`.",
        )

        # Glob entry when `allow_rename_or_retire=True` cannot be retired either.
        glob_hit = lpc.compare_non_shrinking_set(
            "PROTECTED_GUARD_TEST_GLOBS",
            frozenset({"tests/formal/*_test.py"}),
            frozenset(),
            file_path="m.py",
            line=9,
            code="RATCHET_MANIFEST_SHRUNK",
            allow_rename_or_retire=True,
        )
        self.assertEqual(
            glob_hit[0].suggested_fix,
            "Keep `tests/formal/*_test.py` in `PROTECTED_GUARD_TEST_GLOBS`.",
        )

        # Concrete non-glob path when `allow_rename_or_retire=True` retains hint.
        file_hit = lpc.compare_non_shrinking_set(
            "BASE_GATE_CLOSURE_ENTRYPOINTS",
            frozenset({"src/lib/formal/other.py"}),
            frozenset(),
            file_path="m.py",
            line=9,
            code="RATCHET_MANIFEST_SHRUNK",
            allow_rename_or_retire=True,
        )
        self.assertIn("RETIRED_PATHS", file_hit[0].suggested_fix)
        self.assertIn("git mv", file_hit[0].suggested_fix)

    def test_exact_paths_rename_to_test_or_non_py_blocked(self) -> None:
        pre = _base_policy()
        post = _base_policy(exact_paths=frozenset())

        # Valid rename into governed production `.py` under `path_prefixes`.
        self.assertEqual(
            lpc.compare_layer_import_policies(
                (pre,), (post,), file_path="p.py", line=1,
                old_to_new={"install.py": "src/install/entry.py"},
                new_to_old={"src/install/entry.py": "install.py"},
                deleted=frozenset(),
            ),
            [],
        )
        # Renaming production `install.py` to `*_test.py` or `.md` MUST fail.
        for bad_target in (
            "src/install/install_test.py",
            "src/install/test_install.py",
            "src/install/README.md",
        ):
            with self.subTest(bad_target=bad_target):
                hits = lpc.compare_layer_import_policies(
                    (pre,), (post,), file_path="p.py", line=1,
                    old_to_new={"install.py": bad_target},
                    new_to_old={bad_target: "install.py"},
                    deleted=frozenset(),
                )
                self.assertEqual([h.code for h in hits], ["RATCHET_POLICY_WEAKENED"])

        # Non-production entry can still move to another non-production path.
        pre_txt = _base_policy(exact_paths=frozenset({"notes.txt"}))
        self.assertEqual(
            lpc.compare_layer_import_policies(
                (pre_txt,), (post,), file_path="p.py", line=1,
                old_to_new={"notes.txt": "src/install/notes.txt"},
                new_to_old={"src/install/notes.txt": "notes.txt"},
                deleted=frozenset(),
            ),
            [],
        )

    def test_scoped_optional_top_level_many_to_one_claimed_once(self) -> None:
        pre = _base_policy(
            scoped_optional_top_level=MappingProxyType({
                "src/install/opt.py": frozenset({"yaml"}),
            }),
        )
        post = _base_policy(
            scoped_optional_top_level=MappingProxyType({
                "src/install/opt_a.py": frozenset({"yaml"}),
                "src/install/opt_b.py": frozenset({"yaml"}),
            }),
        )
        hits = lpc.compare_layer_import_policies(
            (pre,), (post,), file_path="p.py", line=1,
            old_to_new={},
            new_to_old={
                "src/install/opt_a.py": "src/install/opt.py",
                "src/install/opt_b.py": "src/install/opt.py",
            },
            deleted=frozenset(),
        )
        self.assertEqual([h.code for h in hits], ["RATCHET_POLICY_WEAKENED"])
        self.assertIn("opt_b.py", hits[0].message)

    def test_layer_policy_lattice_and_type_error_branches(self) -> None:
        pre = _base_policy()
        # Non-tuple / bad row / duplicate id.
        self.assertEqual(
            [h.code for h in lpc.compare_layer_import_policies(
                "bad", (pre,), file_path="p.py", line=2,
                old_to_new={}, new_to_old={}, deleted=frozenset(),
            )],
            ["RATCHET_POLICY_TYPE_ERROR"],
        )
        self.assertEqual(
            [h.code for h in lpc.compare_layer_import_policies(
                (pre, pre), (pre,), file_path="p.py", line=2,
                old_to_new={}, new_to_old={}, deleted=frozenset(),
            )],
            ["RATCHET_POLICY_DUPLICATE_ID"],
        )
        bad_row = object.__new__(LayerImportPolicy)
        object.__setattr__(bad_row, "policy_id", "x")
        object.__setattr__(bad_row, "min_matched_files", True)
        object.__setattr__(bad_row, "derive_self_dotted_package", "")
        self.assertEqual(
            [h.code for h in lpc.compare_layer_import_policies(
                (bad_row,), (pre,), file_path="p.py", line=2,
                old_to_new={}, new_to_old={}, deleted=frozenset(),
            )],
            ["RATCHET_POLICY_TYPE_ERROR"],
        )
        # Dropped policy row.
        self.assertEqual(
            [h.code for h in lpc.compare_layer_import_policies(
                (pre,), (), file_path="p.py", line=2,
                old_to_new={}, new_to_old={}, deleted=frozenset(),
            )],
            ["RATCHET_POLICY_ROW_DROPPED"],
        )
        # Weakening checks across prefixes, top-level, stdlib, dotted, min_files.
        weak = _base_policy(
            path_prefixes=(),
            excluded_prefixes=("src/install/legacy/", "src/install/new_ex/"),
            allowed_top_level=frozenset({"clients", "core", "yaml"}),
            forbidden_top_level=frozenset(),
            allow_stdlib=True,
            derive_self_dotted_package="",
            inherits_scoped_dotted_from=("base", "extra"),
            forbidden_dotted_prefixes=frozenset(),
            min_matched_files=1,
            allow_empty_until_present=True,
        )
        hits = lpc.compare_layer_import_policies(
            (pre,), (weak,), file_path="p.py", line=2,
            old_to_new={}, new_to_old={}, deleted=frozenset(),
        )
        self.assertGreaterEqual(len(hits), 7)
        # Clearing allowed_top_level & scoped_dotted top-level blocked.
        cleared = _base_policy(allowed_top_level=frozenset())
        self.assertTrue(
            lpc.compare_layer_import_policies(
                (pre,), (cleared,), file_path="p.py", line=2,
                old_to_new={}, new_to_old={}, deleted=frozenset(),
            )
        )
        # Dropping `base` from `inherits_scoped_dotted_from`:
        # - Allowed when every dropped restricted package (`basepkg`, `lib`) is
        #   blocked at top level.
        parent = LayerImportPolicy(
            policy_id="base",
            scoped_dotted_allowlists=MappingProxyType({"lib": frozenset({"lib.x"})}),
            derive_self_dotted_package="basepkg",
        )
        child_pre = LayerImportPolicy(
            policy_id="child",
            inherits_scoped_dotted_from=("base",),
            forbidden_top_level=frozenset({"basepkg", "lib"}),
        )
        child_blocked = LayerImportPolicy(
            policy_id="child",
            inherits_scoped_dotted_from=(),
            forbidden_top_level=frozenset({"basepkg", "lib"}),
        )
        self.assertEqual(
            lpc.compare_layer_import_policies(
                (parent, child_pre), (parent, child_blocked),
                file_path="p.py", line=1,
                old_to_new={}, new_to_old={}, deleted=frozenset(),
            ),
            [],
        )
        # - Rejected when a dropped restricted package (`lib`) is NOT blocked.
        child_unblocked_pre = LayerImportPolicy(
            policy_id="child",
            inherits_scoped_dotted_from=("base",),
            forbidden_top_level=frozenset({"basepkg"}),
        )
        child_unblocked_post = LayerImportPolicy(
            policy_id="child",
            inherits_scoped_dotted_from=(),
            forbidden_top_level=frozenset({"basepkg"}),
        )
        drop_hits = lpc.compare_layer_import_policies(
            (parent, child_unblocked_pre), (parent, child_unblocked_post),
            file_path="p.py", line=1,
            old_to_new={}, new_to_old={}, deleted=frozenset(),
        )
        self.assertEqual([h.code for h in drop_hits], ["RATCHET_POLICY_WEAKENED"])
        self.assertIn("dropped restricted package `lib`", drop_hits[0].message)
        # - Widening an inherited `scoped_dotted_allowlists` entry is rejected.
        child_widened = LayerImportPolicy(
            policy_id="child",
            inherits_scoped_dotted_from=("base",),
            forbidden_top_level=frozenset({"basepkg"}),
            scoped_dotted_allowlists=MappingProxyType({
                "lib": frozenset({"lib.x", "lib.y"}),
            }),
        )
        widen_hits = lpc.compare_layer_import_policies(
            (parent, child_unblocked_pre), (parent, child_widened),
            file_path="p.py", line=1,
            old_to_new={}, new_to_old={}, deleted=frozenset(),
        )
        self.assertEqual([h.code for h in widen_hits], ["RATCHET_POLICY_WEAKENED"])
        self.assertIn("widened `scoped_dotted_allowlists['lib']`", widen_hits[0].message)
        # - Dropping an unresolved parent from `inherits_scoped_dotted_from` fails closed.
        unres_pre = LayerImportPolicy(
            policy_id="orphan",
            inherits_scoped_dotted_from=("missing_parent",),
        )
        unres_post = LayerImportPolicy(
            policy_id="orphan",
            inherits_scoped_dotted_from=(),
        )
        unres_hits = lpc.compare_layer_import_policies(
            (unres_pre,), (unres_post,),
            file_path="p.py", line=1,
            old_to_new={}, new_to_old={}, deleted=frozenset(),
        )
        self.assertEqual([h.code for h in unres_hits], ["RATCHET_POLICY_WEAKENED"])
        self.assertIn("dropped unresolved `inherits_scoped_dotted_from`", unres_hits[0].message)

    def test_layer_policy_min_files_deleted_credit_paths_and_optional_widening(self) -> None:
        pre = _base_policy(min_matched_files=3)
        # Negative `min_matched_files` is rejected.
        neg_hits = lpc.compare_layer_import_policies(
            (pre,), (_base_policy(min_matched_files=-1),),
            file_path="p.py", line=3,
            old_to_new={}, new_to_old={}, deleted=frozenset(),
        )
        self.assertEqual([h.code for h in neg_hits], ["RATCHET_POLICY_WEAKENED"])
        self.assertIn("negative `min_matched_files`", neg_hits[0].message)

        # Deleted production `.py` files governed by `pre` credit `min_matched_files`,
        # while deleted `.md` or `*_test.py` files do NOT credit the floor.
        self.assertEqual(
            lpc.compare_layer_import_policies(
                (pre,), (_base_policy(min_matched_files=2),),
                file_path="p.py", line=3,
                old_to_new={}, new_to_old={},
                deleted=frozenset({"src/install/removed.py"}),
            ),
            [],
        )
        non_prod_del = lpc.compare_layer_import_policies(
            (pre,), (_base_policy(min_matched_files=2),),
            file_path="p.py", line=3,
            old_to_new={}, new_to_old={},
            deleted=frozenset({
                "src/install/README.md",
                "src/install/foo_test.py",
            }),
        )
        self.assertEqual([h.code for h in non_prod_del], ["RATCHET_POLICY_WEAKENED"])

        # Deleted `exact_paths` entry is exempted without needing a rename.
        self.assertEqual(
            lpc.compare_layer_import_policies(
                (pre,), (_base_policy(exact_paths=frozenset()),),
                file_path="p.py", line=3,
                old_to_new={}, new_to_old={},
                deleted=frozenset({"install.py"}),
            ),
            [],
        )

        # Widening an existing key's set in `scoped_optional_top_level` is rejected.
        widened_opt = _base_policy(
            scoped_optional_top_level=MappingProxyType({
                "src/install/opt.py": frozenset({"yaml", "targets", "requests"}),
            }),
        )
        opt_hits = lpc.compare_layer_import_policies(
            (pre,), (widened_opt,),
            file_path="p.py", line=3,
            old_to_new={}, new_to_old={}, deleted=frozenset(),
        )
        self.assertEqual([h.code for h in opt_hits], ["RATCHET_POLICY_WEAKENED"])
        self.assertIn("widened `scoped_optional_top_level['src/install/opt.py']`", opt_hits[0].message)

    def test_non_shrinking_set_allows_one_to_one_rename_transfer(self) -> None:
        self.assertEqual(
            lpc.compare_non_shrinking_set(
                "ENTRYPOINTS",
                frozenset({"src/a.py"}),
                frozenset({"src/b.py"}),
                file_path="m.py",
                line=4,
                code="RATCHET_MANIFEST_SHRUNK",
                old_to_new={"src/a.py": "src/b.py"},
                allow_rename_or_retire=True,
            ),
            [],
        )


class MarkerRatchetCompareTest(unittest.TestCase):
    """Covers `marker_ratchet_compare` manifest and module marker checks."""

    def test_deleted_paths_enforced_for_all_non_retired_manifest_keys(self) -> None:
        # Dropping a concrete file from PROTECTED_GUARD_TEST_GLOBS via
        # RETIRED_PATHS without deleting it MUST fail closed.
        drop_guard = _MANIFEST.replace(
            '    "tests/core/architecture_ratchet_test.py",\n', "",
        ).replace(
            '"src/lib/old.py"',
            '"src/lib/old.py", "tests/core/architecture_ratchet_test.py"',
        )
        blocked = mrc.compare_manifest_ast(
            _MANIFEST, drop_guard, deleted_paths=frozenset(),
        )
        self.assertEqual([v.code for v in blocked], ["RATCHET_MANIFEST_SHRUNK"])
        self.assertEqual(
            mrc.compare_manifest_ast(
                _MANIFEST, drop_guard,
                deleted_paths=frozenset({"tests/core/architecture_ratchet_test.py"}),
            ),
            (),
        )

        # Same check for VERIFIER_SELF_MODIFICATION_GLOBS non-glob entry.
        drop_pinned = _MANIFEST.replace(
            '        "src/lib/formal/pinned.py",\n', "",
        ).replace(
            '"src/lib/old.py"',
            '"src/lib/old.py", "src/lib/formal/pinned.py"',
        )
        self.assertEqual(
            [
                v.code for v in mrc.compare_manifest_ast(
                    _MANIFEST, drop_pinned, deleted_paths=frozenset(),
                )
            ],
            ["RATCHET_MANIFEST_SHRUNK"],
        )
        self.assertEqual(
            mrc.compare_manifest_ast(
                _MANIFEST, drop_pinned,
                deleted_paths=frozenset({"src/lib/formal/pinned.py"}),
            ),
            (),
        )

    def test_manifest_glob_entries_never_transfer_via_rename(self) -> None:
        # A file literally named like a glob must not stand in for the glob.
        for pattern, dst in (
            ("src/core/**", "src/core/placeholder.py"),
            ("tests/formal/*_test.py", "tests/formal/a_test.py"),
        ):
            with self.subTest(pattern=pattern):
                post = _MANIFEST.replace(f'"{pattern}"', f'"{dst}"')
                hits = mrc.compare_manifest_ast(
                    _MANIFEST, post, renamed_paths={pattern: dst})
                self.assertEqual(
                    [v.code for v in hits], ["RATCHET_MANIFEST_SHRUNK"])

    def test_compare_module_markers_pre_errors_always_parent_side(self) -> None:
        ok_post = "__PURE_ZERO_IO__ = True\n"
        mod_errs = mrc.compare_module_markers(
            "def broken(\n", ok_post, pre_path="src/lib/old.py",
            post_path="src/lib/new.py", is_deleted=False,
        )
        self.assertEqual([e.code for e in mod_errs], ["RATCHET_MARKER_PARSE_ERROR"])
        self.assertEqual(mod_errs[0].file_path, "src/lib/old.py")
        self.assertEqual(mod_errs[0].side, "PARENT")

        del_errs = mrc.compare_module_markers(
            "def broken(\n", None, pre_path="src/lib/old.py", is_deleted=True,
        )
        self.assertEqual(del_errs[0].side, "PARENT")

    def test_boundary_rename_to_test_or_non_py_inside_same_glob(self) -> None:
        for dst in (
            "tools/emu-dev-cli/src/lib/formal/guard_test.py",
            "tools/emu-dev-cli/src/lib/formal/test_guard.py",
            "tools/emu-dev-cli/src/lib/formal/guard.md",
        ):
            with self.subTest(dst=dst):
                snap = RatchetDiffSnapshot(
                    pre_texts={"tools/emu-dev-cli/src/lib/formal/guard.py": "X = 1\n"},
                    post_texts={dst: "X = 1\n"},
                    renamed_paths={"tools/emu-dev-cli/src/lib/formal/guard.py": dst},
                    tool_mount_prefix="tools/emu-dev-cli/",
                )
                hits, emitted = mrc.check_boundary_deletions(
                    snap,
                    frozenset({"src/lib/formal/**"}),
                    "tools/emu-dev-cli/",
                    frozenset(),
                    glob_match_posix,
                )
                self.assertEqual([h.code for h in hits], ["RATCHET_BOUNDARY_ESCAPE"])
                self.assertEqual(hits[0].file_path, dst)
                self.assertIn("src/lib/formal/guard.py", emitted)

    def test_marker_protected_rename_to_non_prod_path_emits_escape(self) -> None:
        # Non-boundary marked production module renamed to `tests/` or `*_test.py`.
        for dst in (
            "tools/emu-dev-cli/tests/pure_mod.py",
            "tools/emu-dev-cli/src/lib/pure_mod_test.py",
            "tools/emu-dev-cli/src/lib/täst_中文_🚀_test.py",
        ):
            with self.subTest(dst=dst):
                pre_raw = "tools/emu-dev-cli/src/lib/pure_mod.py"
                snap = RatchetDiffSnapshot(
                    pre_texts={pre_raw: "__PURE_ZERO_IO__ = True\n"},
                    post_texts={dst: "__PURE_ZERO_IO__ = True\n"},
                    renamed_paths={pre_raw: dst},
                    tool_mount_prefix="tools/emu-dev-cli/",
                )
                dst_norm = dst.removeprefix("tools/emu-dev-cli/")
                out = []
                mrc.check_python_module_markers(
                    snap,
                    {dst_norm: dst},
                    {"src/lib/pure_mod.py": dst},
                    frozenset(),
                    frozenset(),
                    "tools/emu-dev-cli/",
                    frozenset(),
                    out,
                )
                self.assertEqual([v.code for v in out], ["RATCHET_BOUNDARY_ESCAPE"])
                self.assertEqual(out[0].file_path, dst)

        # Pre-image parse error renamed to non-prod path emits both error + escape.
        bad_pre = "tools/emu-dev-cli/src/lib/bad_täst_中文_🚀.py"
        bad_dst = "tools/emu-dev-cli/tests/bad_täst_中文_🚀.py"
        bad_snap = RatchetDiffSnapshot(
            pre_texts={bad_pre: "def broken(\n"},
            post_texts={bad_dst: "X = 1\n"},
            renamed_paths={bad_pre: bad_dst},
            tool_mount_prefix="tools/emu-dev-cli/",
        )
        out_bad = []
        mrc.check_python_module_markers(
            bad_snap,
            {"tests/bad_täst_中文_🚀.py": bad_dst},
            {"src/lib/bad_täst_中文_🚀.py": bad_dst},
            frozenset(),
            frozenset(),
            "tools/emu-dev-cli/",
            frozenset(),
            out_bad,
        )
        codes = {v.code for v in out_bad}
        self.assertIn("RATCHET_MARKER_PARSE_ERROR", codes)
        self.assertIn("RATCHET_BOUNDARY_ESCAPE", codes)
        parse_err = next(v for v in out_bad if v.code == "RATCHET_MARKER_PARSE_ERROR")
        self.assertEqual(parse_err.side, "PARENT")

        # Retired marked module moved to tests while dropping production marker
        # passes cleanly.
        ret_out = []
        mrc.check_python_module_markers(
            RatchetDiffSnapshot(
                pre_texts={"src/lib/pure.py": "__PURE_ZERO_IO__ = True\n"},
                post_texts={"tests/pure_test.py": "X = 1\n"},
                renamed_paths={"src/lib/pure.py": "tests/pure_test.py"},
            ),
            {"tests/pure_test.py": "tests/pure_test.py"},
            {"src/lib/pure.py": "tests/pure_test.py"},
            frozenset(),
            frozenset({"src/lib/pure.py"}),
            "",
            frozenset(),
            ret_out,
        )
        self.assertEqual(ret_out, [])

        # Unmarked module moved to tests passes cleanly.
        plain_out = []
        mrc.check_python_module_markers(
            RatchetDiffSnapshot(
                pre_texts={"src/lib/plain.py": "X = 1\n"},
                post_texts={"tests/plain_test.py": "X = 1\n"},
                renamed_paths={"src/lib/plain.py": "tests/plain_test.py"},
            ),
            {"tests/plain_test.py": "tests/plain_test.py"},
            {"src/lib/plain.py": "tests/plain_test.py"},
            frozenset(),
            frozenset(),
            "",
            frozenset(),
            plain_out,
        )
        self.assertEqual(plain_out, [])

        # No duplicate `RATCHET_BOUNDARY_ESCAPE` when already emitted by boundary check.
        dedup_out = []
        mrc.check_python_module_markers(
            RatchetDiffSnapshot(
                pre_texts={"src/lib/formal/p.py": "__PURE_ZERO_IO__ = True\n"},
                post_texts={"src/lib/formal/p_test.py": "__PURE_ZERO_IO__ = True\n"},
                renamed_paths={"src/lib/formal/p.py": "src/lib/formal/p_test.py"},
            ),
            {"src/lib/formal/p_test.py": "src/lib/formal/p_test.py"},
            {"src/lib/formal/p.py": "src/lib/formal/p_test.py"},
            frozenset(),
            frozenset(),
            "",
            frozenset({"src/lib/formal/p.py"}),
            dedup_out,
        )
        self.assertEqual(dedup_out, [])

    def test_compare_manifest_ast_side_defaults_and_rename_validation(self) -> None:
        # Pre-image parse error is tagged PARENT; post-image parse error is REVISION.
        pre_err = mrc.compare_manifest_ast("def broken(\n", _MANIFEST)
        self.assertEqual([v.code for v in pre_err], ["RATCHET_MANIFEST_PARSE_ERROR"])
        self.assertEqual(pre_err[0].side, "PARENT")

        post_err = mrc.compare_manifest_ast(_MANIFEST, "def broken(\n")
        self.assertEqual([v.code for v in post_err], ["RATCHET_MANIFEST_PARSE_ERROR"])
        self.assertIsNone(post_err[0].side)

        # Dropping a required manifest key falls back to pre line with side='PARENT'.
        dropped_key = _MANIFEST.replace("PROTECTED_GUARD_TEST_GLOBS", "OTHER_GLOBS")
        dk_hits = mrc.compare_manifest_ast(_MANIFEST, dropped_key)
        self.assertEqual([v.code for v in dk_hits], ["RATCHET_MANIFEST_KEY_DROPPED"])
        self.assertEqual(dk_hits[0].side, "PARENT")

        # Default `deleted_paths` fails closed when retiring without deletion.
        retire_without_del = _MANIFEST.replace(
            '    "src/lib/formal/other.py",\n', "",
        ).replace(
            '"src/lib/old.py"', '"src/lib/old.py", "src/lib/formal/other.py"',
        )
        self.assertEqual(
            [v.code for v in mrc.compare_manifest_ast(_MANIFEST, retire_without_del)],
            ["RATCHET_MANIFEST_SHRUNK"],
        )
        # `retired_paths_override` + `mount_prefix` + `deleted_paths` succeeds.
        drop_other = _MANIFEST.replace('    "src/lib/formal/other.py",\n', "")
        self.assertEqual(
            mrc.compare_manifest_ast(
                _MANIFEST,
                drop_other,
                retired_paths_override=frozenset({"src/lib/formal/other.py"}),
                deleted_paths=frozenset({"tools/emu-dev-cli/src/lib/formal/other.py"}),
                mount_prefix="tools/emu-dev-cli/",
            ),
            (),
        )

        # Valid vs invalid rename destinations for BASE_GATE_CLOSURE_ENTRYPOINTS.
        mv_prod = _MANIFEST.replace(
            '"src/lib/formal/other.py"', '"src/lib/formal/other_v2.py"',
        )
        self.assertEqual(
            mrc.compare_manifest_ast(
                _MANIFEST,
                mv_prod,
                renamed_paths={
                    "tools/emu-dev-cli/src/lib/formal/other.py":
                        "tools/emu-dev-cli/src/lib/formal/other_v2.py",
                },
                mount_prefix="tools/emu-dev-cli/",
            ),
            (),
        )
        mv_to_test = _MANIFEST.replace(
            '"src/lib/formal/other.py"', '"tests/formal/other_test.py"',
        )
        self.assertEqual(
            [
                v.code for v in mrc.compare_manifest_ast(
                    _MANIFEST,
                    mv_to_test,
                    renamed_paths={"src/lib/formal/other.py": "tests/formal/other_test.py"},
                )
            ],
            ["RATCHET_MANIFEST_SHRUNK"],
        )

        # Valid vs invalid rename destinations for PROTECTED_GUARD_TEST_GLOBS.
        mv_guard_ok = _MANIFEST.replace(
            '"tests/core/architecture_ratchet_test.py"',
            '"tests/formal/architecture_ratchet_test.py"',
        )
        self.assertEqual(
            mrc.compare_manifest_ast(
                _MANIFEST,
                mv_guard_ok,
                renamed_paths={
                    "tests/core/architecture_ratchet_test.py":
                        "tests/formal/architecture_ratchet_test.py",
                },
            ),
            (),
        )
        for bad_guard_dst in (
            "tests/testlib/architecture_ratchet_test.py",
            "tests/core/architecture_benchmark_test.py",
            "tests/core/helper.py",
            "src/core/architecture_ratchet_test.py",
            "tests/core/test_architecture_ratchet.txt",
            "tests/core/Test_architecture_ratchet.py",
            "tests/core/architecture_ratchet_TEST.py",
            "tools/emu-dev-cli/tests/core/architecture_ratchet_test.py",
            "tests/../src/architecture_ratchet_test.py",
        ):
            with self.subTest(bad_guard_dst=bad_guard_dst):
                mv_bad = _MANIFEST.replace(
                    '"tests/core/architecture_ratchet_test.py"',
                    f'"{bad_guard_dst}"',
                )
                self.assertEqual(
                    [
                        v.code for v in mrc.compare_manifest_ast(
                            _MANIFEST,
                            mv_bad,
                            renamed_paths={
                                "tests/core/architecture_ratchet_test.py": bad_guard_dst,
                            },
                        )
                    ],
                    ["RATCHET_MANIFEST_SHRUNK"],
                )

    def test_compare_module_markers_weakening_side_deletion_and_post_parse(self) -> None:
        pre = (
            "__PURE_ZERO_IO__ = True\n"
            "__GATE_CLOSURE_ENTRYPOINT__ = True\n"
            "__FORBIDDEN_DOTTED_IMPORTS__ = ('lib.a', 'lib.b')\n"
        )
        # Flipped/shrunk in place -> anchored on post_path with side=None.
        post_flip = (
            "__PURE_ZERO_IO__ = False\n"
            "__GATE_CLOSURE_ENTRYPOINT__ = False\n"
            "__FORBIDDEN_DOTTED_IMPORTS__ = ('lib.a',)\n"
        )
        flipped = mrc.compare_module_markers(
            pre, post_flip, pre_path="src/lib/old.py", post_path="src/lib/new.py",
        )
        self.assertEqual(
            [(v.code, v.file_path, v.side) for v in flipped],
            [("RATCHET_MARKER_WEAKENED", "src/lib/new.py", None)] * 3,
        )

        # Removed completely across rename -> anchored on pre_path with side='PARENT'.
        removed = mrc.compare_module_markers(
            pre, "X = 1\n", pre_path="src/lib/old.py", post_path="src/lib/new.py",
        )
        self.assertEqual(
            [(v.code, v.file_path, v.side) for v in removed],
            [("RATCHET_MARKER_WEAKENED", "src/lib/old.py", "PARENT")] * 3,
        )

        # Deletion without retirement emits RATCHET_PROTECTED_MODULE_DELETED.
        deleted = mrc.compare_module_markers(
            pre, None, pre_path="src/lib/old.py", is_deleted=True,
        )
        self.assertEqual([v.code for v in deleted], ["RATCHET_PROTECTED_MODULE_DELETED"])
        self.assertEqual(deleted[0].side, "PARENT")

        # Post-image parse error emits RATCHET_MARKER_PARSE_ERROR on post_path.
        post_bad = mrc.compare_module_markers(
            pre, "def broken(\n", pre_path="src/lib/old.py", post_path="src/lib/new.py",
        )
        self.assertEqual([v.code for v in post_bad], ["RATCHET_MARKER_PARSE_ERROR"])
        self.assertEqual(post_bad[0].file_path, "src/lib/new.py")
        self.assertIsNone(post_bad[0].side)

    def test_boundary_deletions_blocks_root_cross_mount_outside_glob_and_deletes(self) -> None:
        # Renaming a protected root in-mount MUST emit RATCHET_BOUNDARY_ESCAPE.
        for root_rel, dst_rel in (
            ("src/core/architecture_policies.py", "src/lib/moved_policies.py"),
            ("src/lib/formal/manifest.py", "src/lib/moved_manifest.py"),
            ("BUILD.bazel", "BUILD.moved"),
        ):
            with self.subTest(root_rel=root_rel):
                snap = RatchetDiffSnapshot(
                    pre_texts={f"tools/emu-dev-cli/{root_rel}": "X = 1\n"},
                    post_texts={f"tools/emu-dev-cli/{dst_rel}": "X = 1\n"},
                    renamed_paths={
                        f"tools/emu-dev-cli/{root_rel}": f"tools/emu-dev-cli/{dst_rel}",
                    },
                    tool_mount_prefix="tools/emu-dev-cli/",
                )
                hits, emitted = mrc.check_boundary_deletions(
                    snap,
                    frozenset({"src/core/**", "src/lib/formal/**"}),
                    "tools/emu-dev-cli/",
                    frozenset(),
                    glob_match_posix,
                )
                self.assertEqual([h.code for h in hits], ["RATCHET_BOUNDARY_ESCAPE"])
                self.assertIn(root_rel, emitted)

        # Cross-mount rename, outside-glob rename, and unprotected deletion.
        snap_mix = RatchetDiffSnapshot(
            pre_texts={},
            post_texts={},
            renamed_paths={
                "tools/emu-dev-cli/src/lib/formal/a.py": "other/a.py",
                "tools/emu-dev-cli/src/lib/formal/b.py": "tools/emu-dev-cli/src/commands/b.py",
            },
            deleted_paths=frozenset({"tools/emu-dev-cli/src/lib/formal/c.py"}),
            tool_mount_prefix="tools/emu-dev-cli/",
        )
        mix_hits, mix_emitted = mrc.check_boundary_deletions(
            snap_mix,
            frozenset({"src/lib/formal/**"}),
            "tools/emu-dev-cli/",
            frozenset(),
            glob_match_posix,
        )
        self.assertEqual(
            [(h.code, h.file_path, h.side) for h in mix_hits],
            [
                ("RATCHET_BOUNDARY_ESCAPE", "other/a.py", None),
                (
                    "RATCHET_BOUNDARY_ESCAPE",
                    "tools/emu-dev-cli/src/commands/b.py",
                    None,
                ),
                (
                    "RATCHET_PROTECTED_FILE_DELETED",
                    "tools/emu-dev-cli/src/lib/formal/c.py",
                    "PARENT",
                ),
            ],
        )
        self.assertEqual(mix_emitted, frozenset({"src/lib/formal/a.py", "src/lib/formal/b.py"}))

        # Mount-prefixed or `./`-prefixed `retired` entries must normalize cleanly.
        for retired_entry in (
            "tools/emu-dev-cli/src/lib/formal/c.py",
            "./src/lib/formal/c.py",
        ):
            with self.subTest(retired_entry=retired_entry):
                snap_ret = RatchetDiffSnapshot(
                    pre_texts={},
                    post_texts={},
                    deleted_paths=frozenset({"tools/emu-dev-cli/src/lib/formal/c.py"}),
                    tool_mount_prefix="tools/emu-dev-cli/",
                )
                ret_hits, ret_emitted = mrc.check_boundary_deletions(
                    snap_ret,
                    frozenset({"src/lib/formal/**"}),
                    "tools/emu-dev-cli/",
                    frozenset({retired_entry}),
                    glob_match_posix,
                )
                self.assertEqual(ret_hits, [])
                self.assertEqual(ret_emitted, frozenset())

    def test_check_python_module_markers_cross_mount_in_place_and_deletions(self) -> None:
        mod_snap = RatchetDiffSnapshot(
            pre_texts={
                "tools/emu-dev-cli/src/lib/x.py": "__PURE_ZERO_IO__ = True\n",
                "tools/emu-dev-cli/src/lib/y.py": "__PURE_ZERO_IO__ = True\n",
                "tools/emu-dev-cli/src/lib/z.py": "__PURE_ZERO_IO__ = True\n",
            },
            post_texts={
                "other/x.py": "__PURE_ZERO_IO__ = True\n",
                "tools/emu-dev-cli/src/lib/y.py": "Y = 2\n",
            },
            renamed_paths={"tools/emu-dev-cli/src/lib/x.py": "other/x.py"},
            deleted_paths=frozenset({"tools/emu-dev-cli/src/lib/z.py"}),
            tool_mount_prefix="tools/emu-dev-cli/",
        )
        mod_out = []
        mrc.check_python_module_markers(
            mod_snap,
            {"src/lib/y.py": "tools/emu-dev-cli/src/lib/y.py"},
            {"src/lib/x.py": "other/x.py"},
            frozenset({"src/lib/z.py"}),
            frozenset(),
            "tools/emu-dev-cli/",
            frozenset(),
            mod_out,
        )
        self.assertEqual(
            sorted((v.code, v.file_path, v.side) for v in mod_out),
            [
                ("RATCHET_BOUNDARY_ESCAPE", "other/x.py", None),
                ("RATCHET_MARKER_WEAKENED", "tools/emu-dev-cli/src/lib/y.py", "PARENT"),
                (
                    "RATCHET_PROTECTED_MODULE_DELETED",
                    "tools/emu-dev-cli/src/lib/z.py",
                    "PARENT",
                ),
            ],
        )


if __name__ == "__main__":
    unittest.main()
