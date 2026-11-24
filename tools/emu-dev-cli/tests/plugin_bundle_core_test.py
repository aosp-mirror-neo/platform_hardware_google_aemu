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
"""Pure stamp, decision, manifest, planner, and refresh-due unit tests."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

import install.plugin_bundle as pb
import install.plugin_bundle_core as pb_core
import install.plugin_bundle_stamp as pb_stamp
from testlib.plugin_bundle_fixtures import build_plugin_source_tree


class StampCodecPureTest(unittest.TestCase):
    """Suite 1: PluginInstallStamp codec, sentinel, legacy, manifest filter."""

    def test_round_trip_both_modes_and_determinism(self) -> None:
        parts_a = [("b", b"two"), ("a", b"one")]
        parts_b = [("a", b"one"), ("b", b"two")]
        for mode in ("bundle", "omit"):
            stamp_a = pb.compute_plugin_install_stamp("0.1.1", mode, parts_a)
            stamp_b = pb.compute_plugin_install_stamp("0.1.1", mode, parts_b)
            self.assertEqual(stamp_a, stamp_b)
            formatted = stamp_a.format()
            self.assertRegex(formatted, r"^[A-Za-z0-9._+-]+$")
            parsed = pb.parse_plugin_install_stamp(formatted)
            self.assertEqual(parsed.kind, "current")
            self.assertEqual(parsed.stamp, stamp_a)
            self.assertEqual(parsed.base_version, "0.1.1")
            self.assertEqual(parsed.effective_mode, mode)
            self.assertIsNone(parsed.reason)

        s_bundle = pb.compute_plugin_install_stamp("0.1.1", "bundle", parts_a)
        s_omit = pb.compute_plugin_install_stamp("0.1.1", "omit", parts_a)
        s_ver = pb.compute_plugin_install_stamp("0.2.0", "bundle", parts_a)
        self.assertNotEqual(s_bundle, s_omit)
        self.assertNotEqual(s_bundle.bundle_digest, s_omit.bundle_digest)
        self.assertNotEqual(s_bundle, s_ver)

    def test_stamp_constructor_validation_rejects_bad_fields(self) -> None:
        bad_mode: object = "auto"
        bad_ver: object = 123
        bad_digest: object = 12345678
        with self.assertRaisesRegex(ValueError, "Invalid effective_mode"):
            pb.PluginInstallStamp(
                "0.1.1",
                bad_mode,  # type: ignore[arg-type]
                "0123456789abcdef",
            )
        with self.assertRaisesRegex(ValueError, "Invalid base_version"):
            pb.PluginInstallStamp("", "bundle", "0123456789abcdef")
        with self.assertRaisesRegex(ValueError, "Invalid base_version"):
            pb.PluginInstallStamp(
                bad_ver,  # type: ignore[arg-type]
                "bundle",
                "0123456789abcdef",
            )
        with self.assertRaisesRegex(ValueError, "Invalid base_version"):
            pb.PluginInstallStamp("0.1+1", "bundle", "0123456789abcdef")
        with self.assertRaisesRegex(ValueError, "Invalid bundle_digest"):
            pb.PluginInstallStamp("0.1.1", "bundle", "ABCDEF0123456789")
        with self.assertRaisesRegex(ValueError, "Invalid bundle_digest"):
            pb.PluginInstallStamp("0.1.1", "bundle", "short")
        with self.assertRaisesRegex(ValueError, "Invalid bundle_digest"):
            pb.PluginInstallStamp(
                "0.1.1",
                "bundle",
                bad_digest,  # type: ignore[arg-type]
            )

    def test_legacy_8hex_all_digits_and_invalidation_sentinel(self) -> None:
        for ch in "0123456789abcdef":
            raw = f"0.1.1+{ch}1234567"
            parsed = pb.parse_plugin_install_stamp(raw)
            self.assertEqual(parsed.kind, "legacy", msg=raw)
            self.assertEqual(parsed.base_version, "0.1.1")
            self.assertIsNone(parsed.effective_mode)
            self.assertIsNone(parsed.stamp)

        sentinel = pb.format_invalidated_version(
            "0.1.1+bundle.0123456789abcdef")
        self.assertEqual(sentinel, "0.1.1+invalidated")
        self.assertRegex(sentinel, r"^[A-Za-z0-9._+-]+$")
        p_inv = pb.parse_plugin_install_stamp(sentinel)
        self.assertEqual(p_inv.kind, "invalidated")
        self.assertEqual(p_inv.base_version, "0.1.1")
        self.assertIsNone(p_inv.effective_mode)

        self.assertEqual(pb.format_invalidated_version(None),
                         "0.1.0+invalidated")
        self.assertEqual(
            pb.format_invalidated_version("bad ver!"),
            "0.1.0+invalidated",
        )
        self.assertEqual(pb_stamp.extract_base_version(None), "0.1.0")
        self.assertIsNone(pb_stamp.extract_base_version(42))
        self.assertIsNone(pb_stamp.extract_base_version(""))
        self.assertIsNone(pb_stamp.extract_base_version("+suffix"))

    def test_malformed_and_missing_stamp_inputs(self) -> None:
        self.assertEqual(pb.parse_plugin_install_stamp(None).kind, "missing")
        cases = [
            (123, "non_string_version"),
            ("0.1.1+bundle.01234567!", "invalid_version_chars"),
            ("0.1.1+bundle.0123 4567", "invalid_version_chars"),
            ("0.1.1", "missing_stamp_separator"),
            ("0.1.1+a+b", "multiple_stamp_separators"),
            ("+bundle.0123456789abcdef", "invalid_base_version"),
            ("0.1.1+", "empty_stamp_suffix"),
            ("0.1.1+auto.0123456789abcdef", "malformed_stamp_suffix"),
            ("0.1.1+A1B2C3D4", "malformed_stamp_suffix"),
            ("0.1.1+bundle.A1B2C3D4E5F60718", "malformed_stamp_suffix"),
            ("0.1.1+bundle.short", "malformed_stamp_suffix"),
            ("0.1.1+unknown.0123456789abcdef", "malformed_stamp_suffix"),
            ("0.1.1+nodot", "malformed_stamp_suffix"),
        ]
        for raw, expected_reason in cases:
            with self.subTest(raw=raw):
                parsed = pb.parse_plugin_install_stamp(raw)
                self.assertEqual(parsed.kind, "malformed")
                self.assertEqual(parsed.reason, expected_reason)
                self.assertIsNone(parsed.effective_mode)
                self.assertIsNone(parsed.stamp)

    def test_filter_plugin_manifest_strips_keys_and_checks_version(
            self) -> None:
        filtered, base, probs = pb.filter_plugin_manifest({
            "name": "aemu-harness",
            "version": "0.1.1+deadbeef",
            "description": "Desc",
            "logo": "assets/logo.svg",
            "icon": "legacy.svg",
            "keywords": ["bad"],
            "extra_key": 1,
        })
        self.assertEqual(probs, ())
        self.assertEqual(base, "0.1.1")
        assert filtered is not None
        self.assertTrue(set(filtered.keys()) <= pb.ALLOWED_PLUGIN_JSON_KEYS)
        self.assertEqual(filtered["version"], "0.1.1")
        self.assertNotIn("icon", filtered)
        self.assertNotIn("keywords", filtered)

        bad, bad_base, bad_probs = pb.filter_plugin_manifest({
            "name": "x",
            "version": "bad ver!"
        })
        self.assertIsNone(bad)
        self.assertIsNone(bad_base)
        self.assertEqual(bad_probs[0].code, "invalid_plugin_version")


class DecisionTablePureTest(unittest.TestCase):
    """Suite 2: Full Cartesian product of requested_mode x sibling_kind."""

    def test_full_cartesian_product(self) -> None:
        probed_mode_by_sibling: dict[pb.SiblingKind, pb.EffectiveMode] = {
            "absent": "bundle",
            "symlink": "omit",
            "reparse_point": "omit",
            "plugin_dir": "omit",
            "dir_without_plugin_json": "bundle",
            "file": "bundle",
            "other": "bundle",
            "probe_error": "bundle",
        }
        request_expectations: list[tuple[object, pb.DecisionOrigin,
                                         pb.EffectiveMode | None,
                                         tuple[str, ...]]] = [
                                             ("auto", "probe", None, ()),
                                             (None, "probe", None, ()),
                                             ("bundle", "argument", "bundle",
                                              ()),
                                             ("omit", "argument", "omit", ()),
                                             ("unrecognized", "probe", None,
                                              ("invalid_requested_mode",)),
                                             (42, "probe", None,
                                              ("invalid_requested_mode",)),
                                             (["bad"], "probe", None,
                                              ("invalid_requested_mode",)),
                                         ]
        for req, exp_origin, override_mode, exp_codes in request_expectations:
            for sib, probed_mode in probed_mode_by_sibling.items():
                with self.subTest(requested=req, sibling=sib):
                    res = pb.decide_pstack_skills_mode(req, sib)
                    exp_mode = (override_mode
                                if override_mode is not None else probed_mode)
                    self.assertIn(res.effective_mode, pb_stamp.EFFECTIVE_MODES)
                    self.assertNotEqual(res.effective_mode, "auto")
                    self.assertEqual(res.effective_mode, exp_mode)
                    self.assertEqual(res.decision_origin, exp_origin)
                    self.assertEqual(
                        tuple(p.code for p in res.problems),
                        exp_codes,
                    )


class ManifestParsingPureTest(unittest.TestCase):
    """Suite 3: Manifest parsing, conflicts, deep nesting, planner checks."""

    def test_manifest_type_aliases_and_both_absent(self) -> None:
        self.assertIs(pb.UpstreamManifest, pb.SkillManifest)
        self.assertIs(pb.UpstreamEntry, pb.SkillManifestEntry)

        up = pb.parse_upstream_manifest(None)
        fp = pb.parse_first_party_shared_manifest(None)
        bundle = pb.build_skill_bundle_manifest(up, fp)
        self.assertFalse(up.present)
        self.assertFalse(fp.present)
        self.assertFalse(bundle.fatal)
        self.assertIsNone(bundle.fatal_problem)
        self.assertEqual(bundle.problems, ())
        self.assertEqual(bundle.active_skill_dirs, frozenset())
        self.assertEqual(bundle.retired_skill_dirs, frozenset())

    def test_unknown_keys_and_valid_upstream_entry_tolerated(self) -> None:
        up2 = pb.parse_upstream_manifest(
            json.dumps({
                "unknown_root_key":
                    123,
                "native_skill_dirs": ["ignored_in_upstream"],
                "skills": [{
                    "bundled_snake_dir": "alpha_1",
                    "upstream_kebab_dir": "alpha-1",
                    "frontmatter_kebab_name": "alpha-1",
                    "provenance_mode": "upstream_verbatim",
                    "bundle_sha256": "deadbeef",
                    "unknown_entry_key": True,
                }],
            }))
        self.assertFalse(up2.fatal)
        self.assertIsNone(up2.fatal_problem)
        self.assertEqual(up2.problems, ())
        self.assertEqual(len(up2.entries), 1)
        self.assertEqual(up2.entries[0].slug.bundled_snake_dir, "alpha_1")

    def test_fatal_json_errors_and_deep_nesting_recursion_error(self) -> None:
        deep_json = '{"a":' * 20000 + "1" + "}" * 20000
        fatal_cases = [
            ("", "invalid_json"),
            ("{not json", "invalid_json"),
            ("[]", "json_root_not_object"),
            ("42", "json_root_not_object"),
            ('"text"', "json_root_not_object"),
            ("null", "json_root_not_object"),
            (deep_json, "json_recursion_error"),
            (json.dumps({"skills": {}}), "invalid_manifest_field_type"),
            (json.dumps({"skills": "bad"}), "invalid_manifest_field_type"),
            (
                json.dumps({"retired_skill_dirs": "bad"}),
                "invalid_manifest_field_type",
            ),
        ]
        for raw, expected_code in fatal_cases:
            with self.subTest(expected=expected_code, snippet=raw[:20]):
                res = pb.parse_upstream_manifest(raw)
                self.assertTrue(res.fatal)
                self.assertTrue(res.present)
                assert res.fatal_problem is not None
                self.assertEqual(res.fatal_problem.code, expected_code)

        fp_bad_native = pb.parse_first_party_shared_manifest(
            json.dumps({"native_skill_dirs": {
                "not": "list"
            }}))
        self.assertTrue(fp_bad_native.fatal)
        assert fp_bad_native.fatal_problem is not None
        self.assertEqual(
            fp_bad_native.fatal_problem.code,
            "invalid_manifest_field_type",
        )

    def test_tolerated_warning_plus_later_fatal_reports_fatal_cause(
            self) -> None:
        raw_up = json.dumps({
            "skills": [{
                "bundled_snake_dir": "Bad-Name"
            }],
            "retired_skill_dirs": "not_a_list",
        })
        up = pb.parse_upstream_manifest(raw_up)
        self.assertTrue(up.fatal)
        self.assertEqual(up.problems[0].code, "invalid_skill_name")
        assert up.fatal_problem is not None
        self.assertEqual(up.fatal_problem.code, "invalid_manifest_field_type")
        self.assertIn("retired_skill_dirs must be a list",
                      up.fatal_problem.detail)

        raw_fp = json.dumps({
            "skills": [{
                "bundled_snake_dir": "Bad-FirstParty"
            }],
            "native_skill_dirs": 123,
        })
        fp = pb.parse_first_party_shared_manifest(raw_fp)
        self.assertTrue(fp.fatal)
        self.assertEqual(fp.problems[0].code, "invalid_skill_name")
        assert fp.fatal_problem is not None
        self.assertEqual(fp.fatal_problem.code, "invalid_manifest_field_type")
        self.assertIn("native_skill_dirs must be a list",
                      fp.fatal_problem.detail)

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = build_plugin_source_tree(
                base / "src",
                upstream_manifest=raw_up,
            )
            dest = base / "plugins" / "aemu-harness"
            plan = pb.plan_pstack_reconciliation(src, dest)
            self.assertTrue(plan.fatal)
            assert plan.fatal_error is not None
            self.assertIn("retired_skill_dirs must be a list", plan.fatal_error)
            self.assertNotIn("Bad-Name", plan.fatal_error)

    def test_planner_rejects_non_dir_source_skills(self) -> None:
        manifest = pb.build_skill_bundle_manifest(
            pb.parse_upstream_manifest(None),
            pb.parse_first_party_shared_manifest(None),
        )
        probe = pb_core.SiblingProbeResult(kind="absent")
        decision = pb.decide_pstack_skills_mode(None, probe.kind)
        empty_dest = pb_core.SkillsDirInspection(root_kind="missing",
                                                 entries={})
        bad_kinds: tuple[pb.EntryKind, ...] = (
            "file",
            "symlink",
            "reparse_point",
            "error",
        )
        for bad_kind in bad_kinds:
            with self.subTest(source_root_kind=bad_kind):
                plan = pb_core.build_pstack_reconciliation_plan(
                    source_skills_dir_str="/src/skills",
                    dest_skills_dir_str="/dest/skills",
                    path_sep="/",
                    probe=probe,
                    decision=decision,
                    alias_problem=None,
                    manifest=manifest,
                    dest_skills=empty_dest,
                    source_skills=pb_core.SkillsDirInspection(
                        root_kind=bad_kind,
                        entries={},
                    ),
                )
                self.assertTrue(plan.fatal)
                assert plan.fatal_error is not None
                self.assertTrue(
                    plan.fatal_error.startswith(
                        "Invalid source skills directory"))
                self.assertIn(f"found {bad_kind}", plan.fatal_error)
        ok_kinds: tuple[pb.EntryKind, ...] = ("missing", "dir")
        for ok_kind in ok_kinds:
            with self.subTest(source_root_kind=ok_kind):
                plan = pb_core.build_pstack_reconciliation_plan(
                    source_skills_dir_str="/src/skills",
                    dest_skills_dir_str="/dest/skills",
                    path_sep="/",
                    probe=probe,
                    decision=decision,
                    alias_problem=None,
                    manifest=manifest,
                    dest_skills=empty_dest,
                    source_skills=pb_core.SkillsDirInspection(
                        root_kind=ok_kind,
                        entries={},
                    ),
                )
                self.assertFalse(plan.fatal)

    def test_planner_rejects_missing_or_non_dir_active_source_skill(
            self) -> None:
        up = pb.parse_upstream_manifest(
            json.dumps({"skills": [{
                "bundled_snake_dir": "alpha"
            }]}))
        manifest = pb.build_skill_bundle_manifest(
            up,
            pb.parse_first_party_shared_manifest(None),
        )
        probe = pb_core.SiblingProbeResult(kind="absent")
        decision = pb.decide_pstack_skills_mode("bundle", probe.kind)
        empty_dest = pb_core.SkillsDirInspection(root_kind="missing",
                                                 entries={})

        cases: tuple[tuple[str, pb.EntryKind, dict[str, pb.EntryKind]], ...] = (
            ("missing_skills_root", "missing", {}),
            ("missing_child", "dir", {}),
            ("file_child", "dir", {
                "alpha": "file"
            }),
            ("symlink_child", "dir", {
                "alpha": "symlink"
            }),
        )
        for label, root_kind, entries in cases:
            with self.subTest(case=label):
                plan = pb_core.build_pstack_reconciliation_plan(
                    source_skills_dir_str="/src/skills",
                    dest_skills_dir_str="/dest/skills",
                    path_sep="/",
                    probe=probe,
                    decision=decision,
                    alias_problem=None,
                    manifest=manifest,
                    dest_skills=empty_dest,
                    source_skills=pb_core.SkillsDirInspection(
                        root_kind=root_kind,
                        entries=entries,
                    ),
                )
                self.assertTrue(plan.fatal)
                assert plan.fatal_error is not None
                self.assertIn("Missing active source skill directory",
                              plan.fatal_error)
                self.assertTrue(
                    any(p.code == "missing_source_skill_dir"
                        for p in plan.problems))

        # Bad source skills root must not emit noisy missing_source_skill_dir.
        bad_root_plan = pb_core.build_pstack_reconciliation_plan(
            source_skills_dir_str="/src/skills",
            dest_skills_dir_str="/dest/skills",
            path_sep="/",
            probe=probe,
            decision=decision,
            alias_problem=None,
            manifest=manifest,
            dest_skills=empty_dest,
            source_skills=pb_core.SkillsDirInspection(
                root_kind="file",
                entries={},
            ),
        )
        self.assertTrue(bad_root_plan.fatal)
        self.assertFalse(
            any(p.code == "missing_source_skill_dir"
                for p in bad_root_plan.problems))

    def test_skill_dir_name_validation_snake_case_ascii_only(self) -> None:
        bad_names: list[object] = [
            "..",
            ".",
            "",
            "/abs",
            "a/b",
            "a\\b",
            "Upper",
            "a-b",
            "a ",
            "a\n",
            "a\x00b",
            "a\tb",
            "é",
            123,
            None,
            ["x"],
        ]
        for bad in bad_names:
            self.assertFalse(pb.is_valid_skill_dir_name(bad), msg=repr(bad))
        for good in ("a", "alpha", "a_1", "skill_09"):
            self.assertTrue(pb.is_valid_skill_dir_name(good), msg=repr(good))

    def test_wrong_entry_types_and_duplicates_recorded_non_fatally(
            self) -> None:
        up_doc = {
            "skills": [
                "not_a_dict",
                {
                    "bundled_snake_dir": "../escape"
                },
                {
                    "bundled_snake_dir": "alpha",
                    "upstream_kebab_dir": 99
                },
                {
                    "bundled_snake_dir": "alpha",
                    "frontmatter_kebab_name": []
                },
                {
                    "bundled_snake_dir": "alpha",
                    "provenance_mode": None
                },
                {
                    "bundled_snake_dir": "alpha",
                    "bundle_sha256": {}
                },
                {
                    "bundled_snake_dir": "alpha"
                },
                {
                    "bundled_snake_dir": "alpha"
                },
            ],
            "retired_skill_dirs": ["old_one", "old_one", "bad-name"],
        }
        fp_doc = {
            "skills": [],
            "native_skill_dirs": ["native_ok", "native_ok", "BadName"],
            "retired_skill_dirs": [],
        }
        up = pb.parse_upstream_manifest(json.dumps(up_doc))
        fp = pb.parse_first_party_shared_manifest(json.dumps(fp_doc))
        self.assertFalse(up.fatal)
        self.assertFalse(fp.fatal)

        bundle = pb.build_skill_bundle_manifest(up, fp)
        self.assertFalse(bundle.fatal)
        codes = {p.code for p in bundle.problems}
        expected_codes = {
            "invalid_skill_entry",
            "invalid_skill_name",
            "invalid_entry_field",
            "duplicate_skill_name",
            "invalid_retired_skill_name",
            "duplicate_retired_skill_name",
            "invalid_native_skill_name",
            "duplicate_native_skill_name",
        }
        self.assertTrue(expected_codes <= codes, msg=str(codes))
        self.assertEqual(bundle.native_skill_dirs, frozenset({"native_ok"}))

    def test_cross_manifest_overlaps_and_precedence_rules(self) -> None:
        up_doc = {
            "skills": [
                {
                    "bundled_snake_dir": "alpha"
                },
                {
                    "bundled_snake_dir": "shared_both"
                },
                {
                    "bundled_snake_dir": "was_active"
                },
            ],
            "retired_skill_dirs": ["was_active", "old_one"],
        }
        fp_doc = {
            "skills": [
                {
                    "bundled_snake_dir": "beta"
                },
                {
                    "bundled_snake_dir": "shared_both"
                },
            ],
            "native_skill_dirs": ["native_ok", "beta", "old_one"],
            "retired_skill_dirs": [],
        }
        bundle = pb.build_skill_bundle_manifest(
            pb.parse_upstream_manifest(json.dumps(up_doc)),
            pb.parse_first_party_shared_manifest(json.dumps(fp_doc)),
        )
        self.assertFalse(bundle.fatal)
        codes = {p.code for p in bundle.problems}
        self.assertTrue(
            {
                "active_retired_conflict",
                "cross_manifest_skill_overlap",
                "active_native_conflict",
            } <= codes,
            msg=str(codes),
        )
        self.assertNotIn("was_active", bundle.active_skill_dirs)
        self.assertIn("was_active", bundle.retired_skill_dirs)
        self.assertNotIn("old_one", bundle.native_skill_dirs)
        self.assertIn("old_one", bundle.retired_skill_dirs)
        self.assertIn("beta", bundle.colliding_skill_dirs)
        self.assertNotIn("beta", bundle.native_skill_dirs)
        self.assertEqual(bundle.native_skill_dirs, frozenset({"native_ok"}))
        self.assertEqual(
            bundle.allowed_skill_dirs_for_mode("omit"),
            frozenset({"native_ok"}),
        )
        self.assertEqual(
            bundle.allowed_skill_dirs_for_mode("bundle"),
            frozenset({"alpha", "beta", "shared_both", "native_ok"}),
        )
        self.assertEqual(
            bundle.prune_target_dirs_for_mode("bundle"),
            frozenset({"was_active", "old_one"}),
        )
        self.assertEqual(
            bundle.prune_target_dirs_for_mode("omit"),
            frozenset({"alpha", "beta", "shared_both", "was_active",
                       "old_one"}),
        )


class RefreshDueTablePureTest(unittest.TestCase):
    """Suite 4: Refresh-due decision matrix and clean-install fixed point."""

    def _sample_manifest(self) -> pb.SkillBundleManifest:
        up = pb.parse_upstream_manifest(
            json.dumps({
                "skills": [{
                    "bundled_snake_dir": "alpha"
                }],
                "retired_skill_dirs": ["old_x"],
            }))
        fp = pb.parse_first_party_shared_manifest(
            json.dumps({
                "skills": [{
                    "bundled_snake_dir": "beta"
                }],
                "native_skill_dirs": ["native"],
            }))
        return pb.build_skill_bundle_manifest(up, fp)

    def test_unknown_distinct_from_due_and_not_due(self) -> None:
        manifest = self._sample_manifest()
        expected = pb.PluginInstallStamp("0.1.1", "bundle", "0123456789abcdef")
        parsed = pb.parse_plugin_install_stamp(expected.format())

        r1 = pb_core.evaluate_refresh_due(
            True,
            parsed,
            None,
            "source_missing",
            manifest,
            "bundle",
            "dir",
            {},
        )
        r2 = pb_core.evaluate_refresh_due(
            True,
            parsed,
            expected,
            None,
            None,
            "bundle",
            "dir",
            {},
        )
        self.assertEqual(r1.refresh_due, pb.REFRESH_UNKNOWN)
        self.assertEqual(r1.refresh_reason, "source_missing")
        self.assertEqual(r2.refresh_due, pb.REFRESH_UNKNOWN)
        self.assertEqual(r2.refresh_reason, "source_unavailable")
        self.assertNotIn(
            r1.refresh_due,
            (True, False, pb.REFRESH_DUE, pb.REFRESH_NOT_DUE),
        )

    def test_refresh_due_stamp_mode_and_root_rows(self) -> None:
        manifest = self._sample_manifest()
        s_bundle = pb.PluginInstallStamp("0.1.1", "bundle", "0123456789abcdef")
        s_other = pb.PluginInstallStamp("0.1.1", "bundle", "fedcba9876543210")
        s_omit = pb.PluginInstallStamp("0.1.1", "omit", "1122334455667788")
        p_bundle = pb.parse_plugin_install_stamp(s_bundle.format())

        self.assertEqual(
            pb_core.evaluate_refresh_due(
                False,
                p_bundle,
                s_bundle,
                None,
                manifest,
                "bundle",
                "dir",
                {},
            ),
            pb.RefreshDecision("due", "missing_required_files"),
        )
        bad_roots: tuple[pb.EntryKind, ...] = (
            "symlink",
            "reparse_point",
            "file",
            "other",
            "error",
        )
        for bad_root in bad_roots:
            self.assertEqual(
                pb_core.evaluate_refresh_due(
                    True,
                    p_bundle,
                    s_bundle,
                    None,
                    manifest,
                    "bundle",
                    bad_root,
                    {},
                ),
                pb.RefreshDecision("due", "skills_root_not_dir"),
            )
        for raw_ver, expected_reason in (
            (None, "stamp_missing"),
            ("0.1.1+a1b2c3d4", "stamp_legacy"),
            ("0.1.1+invalidated", "stamp_invalidated"),
            ("0.1.1+broken", "stamp_malformed"),
        ):
            self.assertEqual(
                pb_core.evaluate_refresh_due(
                    True,
                    pb.parse_plugin_install_stamp(raw_ver),
                    s_bundle,
                    None,
                    manifest,
                    "bundle",
                    "dir",
                    {},
                ),
                pb.RefreshDecision("due", expected_reason),
            )
        self.assertEqual(
            pb_core.evaluate_refresh_due(
                True,
                pb.ParsedPluginStamp(kind="current", stamp=None),
                s_bundle,
                None,
                manifest,
                "bundle",
                "dir",
                {},
            ),
            pb.RefreshDecision("due", "stamp_current"),
        )
        self.assertEqual(
            pb_core.evaluate_refresh_due(
                True,
                p_bundle,
                s_omit,
                None,
                manifest,
                "omit",
                "dir",
                {},
            ),
            pb.RefreshDecision("due", "mode_mismatch"),
        )
        self.assertEqual(
            pb_core.evaluate_refresh_due(
                True,
                p_bundle,
                s_other,
                None,
                manifest,
                "bundle",
                "dir",
                {},
            ),
            pb.RefreshDecision("due", "stamp_mismatch"),
        )

    def test_refresh_due_disk_entries_and_fixed_point(self) -> None:
        manifest = self._sample_manifest()
        empty_manifest = pb.build_skill_bundle_manifest(
            pb.parse_upstream_manifest(None),
            pb.parse_first_party_shared_manifest(None),
        )
        s_bundle = pb.PluginInstallStamp("0.1.1", "bundle", "0123456789abcdef")
        s_omit = pb.PluginInstallStamp("0.1.1", "omit", "1122334455667788")
        p_bundle = pb.parse_plugin_install_stamp(s_bundle.format())
        p_omit = pb.parse_plugin_install_stamp(s_omit.format())

        self.assertEqual(
            pb_core.evaluate_refresh_due(
                True,
                p_bundle,
                s_bundle,
                None,
                manifest,
                "bundle",
                "missing",
                {},
            ),
            pb.RefreshDecision("due", "missing_active_skills"),
        )
        self.assertEqual(
            pb_core.evaluate_refresh_due(
                True,
                p_omit,
                s_omit,
                None,
                empty_manifest,
                "omit",
                "missing",
                {},
            ),
            pb.RefreshDecision("not_due", "up_to_date"),
        )
        self.assertEqual(
            pb_core.evaluate_refresh_due(
                True,
                p_bundle,
                s_bundle,
                None,
                manifest,
                "bundle",
                "dir",
                {
                    "alpha": "dir",
                    "native": "dir"
                },
            ),
            pb.RefreshDecision("due", "missing_active_skill:beta"),
        )
        self.assertEqual(
            pb_core.evaluate_refresh_due(
                True,
                p_bundle,
                s_bundle,
                None,
                manifest,
                "bundle",
                "dir",
                {
                    "alpha": "symlink",
                    "beta": "dir",
                    "native": "dir"
                },
            ),
            pb.RefreshDecision("due", "non_dir_skill_entry:alpha"),
        )
        self.assertEqual(
            pb_core.evaluate_refresh_due(
                True,
                p_omit,
                s_omit,
                None,
                manifest,
                "omit",
                "dir",
                {
                    "native": "dir",
                    "alpha": "dir"
                },
            ),
            pb.RefreshDecision("due", "colliding_skill_present:alpha"),
        )
        mode_cases: tuple[tuple[pb.EffectiveMode, pb.ParsedPluginStamp,
                                pb.PluginInstallStamp, dict[str, pb.EntryKind]],
                          ...] = (
                              (
                                  "bundle",
                                  p_bundle,
                                  s_bundle,
                                  {
                                      "alpha": "dir",
                                      "beta": "dir",
                                      "native": "dir",
                                  },
                              ),
                              ("omit", p_omit, s_omit, {
                                  "native": "dir"
                              }),
                          )
        for mode, p_st, e_st, base_entries in mode_cases:
            with_retired: dict[str, pb.EntryKind] = {
                **base_entries,
                "old_x": "dir",
            }
            self.assertEqual(
                pb_core.evaluate_refresh_due(
                    True,
                    p_st,
                    e_st,
                    None,
                    manifest,
                    mode,
                    "dir",
                    with_retired,
                ),
                pb.RefreshDecision("due", "retired_skill_present:old_x"),
            )
            with_stray: dict[str, pb.EntryKind] = {
                **base_entries,
                "custom_user_dir": "dir",
                "stray_file": "file",
            }
            self.assertEqual(
                pb_core.evaluate_refresh_due(
                    True,
                    p_st,
                    e_st,
                    None,
                    manifest,
                    mode,
                    "dir",
                    with_stray,
                ),
                pb.RefreshDecision("not_due", "up_to_date"),
            )


if __name__ == "__main__":
    unittest.main()
