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
"""Hermetic unit tests for `lib.commit_dialects` and its pure rule modules."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
import os
from pathlib import Path
import tempfile
from types import MappingProxyType
import unittest
from unittest import mock

from lib import commit_dialect_rules as rules
from lib import commit_dialect_specs as specs
from lib import commit_dialects as dialects_mod
from lib.commit_dialects import (
    ALLOWED_SEMANTIC_TYPES,
    DEFAULT_COMMIT_DIALECT,
    DIALECT_SPECS,
    UNIVERSAL_FORBIDDEN_EQ_TRAILERS,
    CommitDialect,
    CommitIssue,
    DialectResolution,
    DialectSpec,
    audit_commit_message,
    classify_project_name,
    classify_repo_path,
    coerce_commit_dialect,
    contains_banned_codename,
    extract_all_change_ids,
    extract_change_id,
    find_banned_codename_lines,
    get_dialect_spec,
    non_imperative_lead_word,
    normalize_project_name,
    normalize_rel_path,
    parse_commit_message,
    resolve_commit_dialect,
    strip_subject_prefix,
    validate_commit_message,
    validate_commit_message_file,
)
from lib.git_ref_snapshot import (
    GitRefSnapshotError,
    RepoDefault,
    RepoManifestSnapshot,
    RepoProject,
)
from testlib.git_repo import TempGitRepo

_HEX_CODENAMES: tuple[str, ...] = (
    "6a696e6a75",
    "686165616e",
    "68617272696574",
    "6d6172746861",
)
_SAMPLE_CID = "I0123456789abcdef0123456789abcdef01234567"
_ALT_CID = "Ifedcba9876543210fedcba9876543210fedcba98"


def _hex_word(idx: int = 0) -> str:
    return bytes.fromhex(_HEX_CODENAMES[idx]).decode("ascii")


def _write_manifest(ws: Path, body: str) -> None:
    repo_dir = ws / ".repo"
    (repo_dir / "manifests").mkdir(parents=True, exist_ok=True)
    (repo_dir / "manifest.xml").write_text(body, encoding="utf-8")


class DialectSpecAndCoercionTest(unittest.TestCase):
    """Tests deep-frozen normalization, hashing, invariants, and exports."""

    def test_dialect_specs_table_is_complete_frozen_and_hashable(self) -> None:
        self.assertIsInstance(DIALECT_SPECS, MappingProxyType)
        self.assertEqual(set(DIALECT_SPECS.keys()), set(CommitDialect))
        self.assertEqual(DEFAULT_COMMIT_DIALECT, CommitDialect.AEMU_SEMANTIC)
        self.assertTrue(specs.__PURE_ZERO_IO__)
        self.assertTrue(rules.__PURE_ZERO_IO__)

        spec_set = {get_dialect_spec(d) for d in CommitDialect}
        self.assertEqual(len(spec_set), len(CommitDialect))
        for dialect in CommitDialect:
            spec = get_dialect_spec(dialect)
            self.assertEqual(spec.dialect, dialect)
            self.assertIsInstance(spec.allowed_types, tuple)
            self.assertIsInstance(spec.forbidden_trailers, frozenset)
            self.assertIsInstance(spec.forbidden_colon_trailers, frozenset)
            self.assertIsInstance(spec.metadata, MappingProxyType)
            self.assertNotIn("flag_trailer_policy", spec.metadata)
            self.assertTrue(
                UNIVERSAL_FORBIDDEN_EQ_TRAILERS.issubset(
                    spec.forbidden_trailers))
            with self.assertRaises(TypeError):
                spec.metadata["mutate"] = "nope"  # type: ignore[index]
            with self.assertRaises(FrozenInstanceError):
                spec.max_subject_len = 999  # type: ignore[misc]

    def test_custom_dialect_spec_normalizes_and_hashes_collections(
        self,) -> None:
        raw_types = ["feat", "fix", "  "]
        raw_eq = {"tag", "custom"}
        raw_colon = {"Flag"}
        raw_meta = {"b": "2", "a": "1"}
        spec = DialectSpec(
            dialect=CommitDialect.GENERIC,
            display_name="Custom",
            subject_format="freeform",
            preferred_subject_len=50,
            max_subject_len=72,
            max_line_len=72,
            allowed_types=raw_types,  # type: ignore[arg-type]
            forbidden_trailers=raw_eq,  # type: ignore[arg-type]
            forbidden_colon_trailers=raw_colon,  # type: ignore[arg-type]
            project_patterns=[" /a/b/ "],  # type: ignore[arg-type]
            rel_path_prefixes=[" /c/d/ "],  # type: ignore[arg-type]
            metadata=raw_meta,
        )
        raw_types.append("chore")
        raw_eq.add("extra")
        raw_colon.add("other")
        raw_meta["a"] = "mutated"
        self.assertEqual(spec.allowed_types, ("feat", "fix"))
        self.assertEqual(spec.forbidden_trailers, frozenset({"TAG", "CUSTOM"}))
        self.assertEqual(spec.forbidden_colon_trailers, frozenset({"flag"}))
        self.assertEqual(spec.project_patterns, ("a/b",))
        self.assertEqual(spec.rel_path_prefixes, ("c/d",))
        other = DialectSpec(
            dialect=CommitDialect.GENERIC,
            display_name="Custom",
            subject_format="freeform",
            preferred_subject_len=50,
            max_subject_len=72,
            max_line_len=72,
            allowed_types=("feat", "fix"),
            forbidden_trailers=frozenset({"TAG", "CUSTOM"}),
            forbidden_colon_trailers=frozenset({"flag"}),
            project_patterns=("a/b",),
            rel_path_prefixes=("c/d",),
            metadata={
                "a": "1",
                "b": "2"
            },
        )
        self.assertEqual(spec, other)
        self.assertEqual(hash(spec), hash(other))

    def test_dialect_spec_validation_rejects_bad_bounds(self) -> None:
        bad_kwargs = [
            ("subject_format", {
                "subject_format": "invalid"
            }, ("invalid",)),
            ("preferred_len", {
                "preferred_subject_len": 0
            }, ("0",)),
            ("max_lt_preferred", {
                "preferred_subject_len": 60,
                "max_subject_len": 50
            }, ("50", "60")),
            ("line_len", {
                "max_line_len": -3
            }, ("-3",)),
        ]
        for label, overrides, expected_tokens in bad_kwargs:
            with self.subTest(label=label):
                kwargs: dict[str, object] = {
                    "dialect": CommitDialect.GENERIC,
                    "display_name": "Bad",
                    "subject_format": "freeform",
                    "preferred_subject_len": 50,
                    "max_subject_len": 72,
                    "max_line_len": 72,
                }
                kwargs.update(overrides)
                with self.assertRaises(ValueError) as ctx:
                    DialectSpec(**kwargs)  # type: ignore[arg-type]
                for token in expected_tokens:
                    self.assertIn(token, str(ctx.exception))

    def test_coerce_and_get_dialect_spec(self) -> None:
        self.assertIs(
            coerce_commit_dialect(None),
            DIALECT_SPECS[DEFAULT_COMMIT_DIALECT],
        )
        custom = DIALECT_SPECS[CommitDialect.STUDIO_BRACKET]
        self.assertIs(coerce_commit_dialect(custom), custom)
        for raw, expected in (
            ("studio_bracket", CommitDialect.STUDIO_BRACKET),
            ("ANDROID_PLATFORM", CommitDialect.ANDROID_PLATFORM),
            ("  aemu-semantic ", CommitDialect.AEMU_SEMANTIC),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(get_dialect_spec(raw).dialect, expected)
        with self.assertRaises(ValueError):
            get_dialect_spec("unknown_dialect")
        with self.assertRaises(TypeError):
            coerce_commit_dialect(123)  # type: ignore[arg-type]

    def test_public_exports_and_zero_bare_codename_literals(self) -> None:
        for mod in (specs, rules, dialects_mod):
            for name in mod.__all__:
                self.assertTrue(hasattr(mod, name), f"{mod.__name__}.{name}")
        src_root = Path(dialects_mod.__file__).absolute().parent
        for fname in (
                "commit_dialect_specs.py",
                "commit_dialect_rules.py",
                "commit_dialects.py",
        ):
            text = (src_root / fname).read_text(encoding="utf-8")
            self.assertFalse(contains_banned_codename(text), fname)
        self.assertFalse(
            contains_banned_codename(
                Path(__file__).absolute().read_text(encoding="utf-8")))


class PureMessageHelperTest(unittest.TestCase):
    """Tests parsing, Change-Id extraction, codename checks, and mood checks."""

    def test_extract_change_ids_enforces_single_line_and_uppercase_i(
        self,) -> None:
        self.assertEqual(extract_all_change_ids(""), [])
        self.assertIsNone(extract_change_id("no footer"))
        msg = f"Body\r\n\r\nChange-Id: {_SAMPLE_CID}\r\nchange-id: {_ALT_CID}\r\n"
        self.assertEqual(extract_all_change_ids(msg), [_SAMPLE_CID, _ALT_CID])
        self.assertEqual(extract_change_id(msg), _SAMPLE_CID)
        self.assertEqual(extract_all_change_ids(f"Change-Id:\n{_SAMPLE_CID}\n"),
                         [])
        lower_cid = "i" + _SAMPLE_CID[1:]
        self.assertEqual(extract_all_change_ids(f"Change-Id: {lower_cid}\n"),
                         [])

    def test_banned_codename_detection_is_boundary_aware(self) -> None:
        for idx in range(len(_HEX_CODENAMES)):
            word = _hex_word(idx)
            with self.subTest(idx=idx):
                self.assertTrue(contains_banned_codename(f"[{word}] Fix bug"))
                self.assertTrue(
                    contains_banned_codename(f"foo_{word.upper()}_bar"))
                self.assertTrue(contains_banned_codename(f"model2{word}3"))
                self.assertFalse(contains_banned_codename(f"pre{word}post"))
        self.assertFalse(contains_banned_codename(""))
        self.assertFalse(
            contains_banned_codename("Target physical glasses 测试_🚀_é"))
        self.assertTrue(
            contains_banned_codename("Uses beta_device here",
                                     extra_terms=("", "beta_device")))
        lines = find_banned_codename_lines(
            f"[Tag] Fix {_hex_word(0)}\n\nSafe line.\nRefs {_hex_word(2)}.\n")
        self.assertEqual(lines, (1, 4))
        self.assertEqual(find_banned_codename_lines("No secrets here 测试_🚀_é"),
                         ())

    def test_strip_subject_prefix_and_custom_allowed_types(self) -> None:
        custom = DialectSpec(
            dialect=CommitDialect.AEMU_SEMANTIC,
            display_name="Custom",
            subject_format="semantic",
            preferred_subject_len=50,
            max_subject_len=50,
            max_line_len=72,
            allowed_types=("feat", "ci"),
        )
        self.assertEqual(strip_subject_prefix("feat(cli): Add 测试_🚀_é"),
                         "Add 测试_🚀_é")
        self.assertEqual(strip_subject_prefix("[AI Glasses][UI] Add 测试_🚀_é"),
                         "Add 测试_🚀_é")
        self.assertEqual(strip_subject_prefix("[Goldfish] [XR] Add hook"),
                         "Add hook")
        self.assertEqual(strip_subject_prefix("Not tagged"), "")
        self.assertEqual(strip_subject_prefix("[AI Glasses] [Pairing]"), "")
        self.assertEqual(strip_subject_prefix("[AI Glasses] []"), "")
        self.assertEqual(
            strip_subject_prefix("Added raw", CommitDialect.GENERIC),
            "Added raw")
        self.assertEqual(
            strip_subject_prefix("[Tag] Add x", CommitDialect.AEMU_SEMANTIC),
            "")
        self.assertEqual(
            strip_subject_prefix("feat: Add x", CommitDialect.STUDIO_BRACKET),
            "")
        self.assertEqual(strip_subject_prefix("ci: Add hook", custom),
                         "Add hook")
        self.assertEqual(strip_subject_prefix("chore: Tidy", custom), "")

    def test_non_imperative_lead_word_cases(self) -> None:
        cases = {
            "feat(x): Added stack status": "Added",
            "fix: Adds retries": "Adds",
            "docs: Updating readme": "Updating",
            "fix: Updates the parser": "Updates",
            "feat: Add stack status": "",
            "fix: Address review comments": "",
            "perf: Process events in batches": "",
            "refactor: Focus the input": "",
            "feat: Embed the manifest": "",
            "feat: Ping reviewers": "",
            "Not semantic at all": "",
            "feat: 测试_🚀_é unicode": "",
            "feat: 123 items": "",
            "[Feature] Add panel support": "",
            "[Feature] Added panel support": "Added",
            "[AI Glasses][Pairing] Fixes glitch": "Fixes",
            "[Goldfish] [XR] Added hook": "Added",
            "[Goldfish] [XR] Add hook": "",
            "[AI Glasses] Updating manifest": "Updating",
            "[Feature] Embed resource": "",
            "[Feature] Address review feedback": "",
            "[Feature] 测试_🚀_é summary": "",
            "   ": "",
        }
        for subject, expected in cases.items():
            with self.subTest(subject=subject):
                self.assertEqual(non_imperative_lead_word(subject), expected)
        for subject, expected in (
            ("Added raw", "Added"),
            ("feat: Added raw", "Added"),
            ("[Feature] Added x", "Added"),
        ):
            with self.subTest(generic_subject=subject):
                self.assertEqual(
                    non_imperative_lead_word(subject, CommitDialect.GENERIC),
                    expected)

    def test_parse_commit_message_separates_body_and_footer(self) -> None:
        empty = parse_commit_message("   \n  \n")
        self.assertEqual((empty.subject, empty.body_lines, empty.footer_lines),
                         ("", (), ()))

        single = parse_commit_message("feat: Solo line")
        self.assertEqual((single.subject, single.subject_line,
                          single.body_lines, single.footer_lines),
                         ("feat: Solo line", 1, (), ()))

        crlf = ("\r\nfeat: Title\r\n\r\nNote: Prose stays in body.\r\n\r\n"
                f"Bug: 1\r\n\r\nChange-Id: {_SAMPLE_CID}\r\n")
        parts = parse_commit_message(crlf)
        self.assertEqual((parts.subject, parts.subject_line),
                         ("feat: Title", 2))
        self.assertEqual(parts.body_lines, ((4, "Note: Prose stays in body."),))
        self.assertEqual(parts.footer_lines,
                         ((6, "Bug: 1"), (8, f"Change-Id: {_SAMPLE_CID}")))

        no_footer = parse_commit_message("feat: Title\n\nJust prose body.\n")
        self.assertEqual(no_footer.body_lines, ((3, "Just prose body."),))
        self.assertEqual(no_footer.footer_lines, ())

    def test_parse_commit_message_preserves_code_and_splits_mixed_footer(
        self,) -> None:
        mixed = parse_commit_message(
            "feat: Fix\n\nExplains why.\nBug: 1\nTest: unit\n")
        self.assertEqual(mixed.body_lines, ((3, "Explains why."),))
        self.assertEqual(mixed.footer_lines, ((4, "Bug: 1"), (5, "Test: unit")))

        indented = parse_commit_message("Add helper\n\nExample:\n    " +
                                        "x" * 75 + "\n")
        self.assertEqual(indented.footer_lines, ())
        self.assertEqual(len(indented.body_lines), 2)

        fenced = parse_commit_message(
            "Add helper\n\n```\nx=1\nBug: 1\nTest: u\n```\n")
        self.assertEqual(fenced.footer_lines, ())
        self.assertEqual(len(fenced.body_lines), 5)

        split_custom = parse_commit_message(
            "feat: Title\n\nNote: Prose stays in body.\n\n"
            "Bug: 123\nLow-Coverage-Reason: TESTS_IN_FOLLOWUP\n"
            "GitOrigin-RevId: abcdef12\nNO_IFTTT=sync not needed\n"
            f"Test: unit\n\nChange-Id: {_SAMPLE_CID}\n")
        self.assertEqual(split_custom.body_lines,
                         ((3, "Note: Prose stays in body."),))
        self.assertEqual(
            split_custom.footer_lines,
            ((5, "Bug: 123"), (6, "Low-Coverage-Reason: TESTS_IN_FOLLOWUP"),
             (7, "GitOrigin-RevId: abcdef12"), (8, "NO_IFTTT=sync not needed"),
             (9, "Test: unit"), (11, f"Change-Id: {_SAMPLE_CID}")))


class CommitValidationTest(unittest.TestCase):
    """Tests `audit_commit_message` and `validate_commit_message` rules."""

    def test_empty_message_rejected(self) -> None:
        self.assertEqual(validate_commit_message("   "),
                         ["Commit message is empty."])

    def test_aemu_semantic_valid_types_unicode_and_flag_optional(self) -> None:
        for ctype in ALLOWED_SEMANTIC_TYPES:
            with self.subTest(ctype=ctype):
                msg = (f"{ctype}(ui): Add 测试_🚀_é\n\n"
                       "Explains what changed and why for reviewers.\n\n"
                       "Bug: b/123456, 789\n"
                       "TEST: bazel test //tools/...\n"
                       f"Change-Id: {_SAMPLE_CID}\n")
                self.assertEqual(validate_commit_message(msg), [])
        for msg in (
                "feat(ui): 测试_🚀_é 支持\n\nExplains why.\n\nBug: N/A\nTest: u\n",
                "feat: Élan update\n\nBody.\n\nBug: None\nTest: unit\n",
                "fix(scope): " + "A" * 38 + "\n\nBody.\n\nBug: 1\nTest: u\n",
                "feat: Add x\n\nBody.\n\nBug: 1\nFlag: EXEMPT\nTest: u\n",
        ):
            with self.subTest(subject=msg.splitlines()[0]):
                self.assertEqual(validate_commit_message(msg), [])

    def test_aemu_semantic_subject_format_errors(self) -> None:
        cases = (
            ("feat: élan update\n\nBody.\n\nBug: None\nTest: u\n",
             "capital letter"),
            ("feat: 123 things\n\nBody.\n\nBug: 1\nTest: u\n",
             "capital letter"),
            ("feat(): Add x\n\nBody.\n\nBug: 1\nTest: u\n", "scope"),
            ("wip: Add x\n\nBody.\n\nBug: 1\nTest: u\n", "Semantic Commit"),
            ("fix: Add x.\n\nBody.\n\nBug: 1\nTest: u\n", "period"),
            ("fix(scope): " + "A" * 61 + "\n\nBody.\n\nBug: 1\nTest: u\n",
             "72 characters"),
        )
        for msg, needle in cases:
            with self.subTest(needle=needle):
                errs = validate_commit_message(msg)
                self.assertTrue(
                    any(needle in e.lower() or needle in e for e in errs), errs)

        # 51..72 chars is valid with a soft SUBJECT_PREFERRED_LENGTH warning.
        soft = ("fix(scope): " + "A" * 45 + "\n\nBody.\n\nBug: 1\nTest: u\n")
        soft_res = audit_commit_message(soft, CommitDialect.AEMU_SEMANTIC)
        self.assertTrue(soft_res.valid, soft_res.error_messages)
        self.assertEqual([w.code for w in soft_res.warnings],
                         ["SUBJECT_PREFERRED_LENGTH"])

    def test_aemu_semantic_structure_and_whitespace_errors(self) -> None:
        messy = (" feat: Ok \n"
                 "Not blank line\n\n\n"
                 "# git comment\n"
                 "Trailing space \n" + "x" * 73 + "\n"
                 "https://example.com/" + "a" * 70 + "\n"
                 "    " + "c" * 75 + "\n"
                 "> " + "q" * 75 + "\n"
                 "```\n# inside fence ok\n" + "z" * 80 + "\n```\n\n"
                 " Bug: 1\n"
                 "Test: " + "t" * 70 + " \n")
        res = audit_commit_message(messy, CommitDialect.AEMU_SEMANTIC)
        codes = {issue.code for issue in res.errors}
        self.assertTrue({
            "LEADING_SPACES", "TRAILING_SPACES", "MISSING_BLANK_LINE",
            "EXTRA_BLANK_LINE", "COMMENT_LINE", "LINE_TOO_LONG"
        }.issubset(codes))
        self.assertFalse(res.valid)
        self.assertEqual(res.max_body_line_length, 73)
        payload = res.to_dict()
        self.assertEqual((payload["dialect"], payload["valid"]),
                         ("aemu_semantic", False))
        self.assertIsInstance(res.errors[0], CommitIssue)
        self.assertIn("remediation", res.errors[0].to_dict())

    def test_unscoped_test_subject_and_prose_do_not_satisfy_footers(
        self,) -> None:
        missing_test = ("test: Add dialect coverage\n\nExplains why.\n\n"
                        "Bug: 123456\n")
        res = audit_commit_message(missing_test, CommitDialect.AEMU_SEMANTIC)
        self.assertEqual([e.code for e in res.errors], ["MISSING_TEST_FOOTER"])

        inline_body = ("feat: Add check\n\n"
                       "Bug: 123456\nTest: unit\n\n"
                       "Following prose keeps the block inside the body.\n")
        res_body = audit_commit_message(inline_body,
                                        CommitDialect.AEMU_SEMANTIC)
        self.assertEqual(
            {e.code for e in res_body.errors},
            {"MISSING_BUG_FOOTER", "MISSING_TEST_FOOTER"},
        )

    def test_missing_body_and_fenced_footers_rejected(self) -> None:
        no_body = "feat: Add x\n\nBug: 1\nTest: unit\n"
        self.assertTrue(
            any("missing an explanatory body" in e
                for e in validate_commit_message(no_body)))
        fenced = ("feat: Add x\n\nExplains why.\n\n"
                  "```\nBug: 123\nTest: unit\n```\n")
        missing = validate_commit_message(fenced)
        self.assertTrue(any("missing required 'Bug:" in e for e in missing))
        self.assertTrue(any("missing required 'Test:" in e for e in missing))

    def test_newline_split_trailers_are_rejected(self) -> None:
        split_test = ("feat: Add x\n\nExplains why.\n\n"
                      f"Test:\nBug: 12345\nChange-Id: {_SAMPLE_CID}\n")
        res_t = audit_commit_message(split_test, require_change_id=True)
        self.assertIn("MISSING_TEST_FOOTER", [e.code for e in res_t.errors])

        split_bug = ("feat: Add x\n\nExplains why.\n\n"
                     f"Bug:\n12345\nTest: unit\nChange-Id: {_SAMPLE_CID}\n")
        res_b = audit_commit_message(split_bug, require_change_id=True)
        self.assertIn("MISSING_BUG_FOOTER", [e.code for e in res_b.errors])

        split_cid = ("feat: Add x\n\nExplains why.\n\n"
                     f"Test:\nBug: 12345\nChange-Id:\n{_SAMPLE_CID}\n")
        res_c = audit_commit_message(split_cid, require_change_id=True)
        self.assertIn("INVALID_CHANGE_ID", [e.code for e in res_c.errors])

        lower_cid = ("feat: Add x\n\nExplains why.\n\n"
                     f"Bug: 12345\nTest: u\nChange-Id: i{_SAMPLE_CID[1:]}\n")
        res_l = audit_commit_message(lower_cid, require_change_id=True)
        self.assertIn("INVALID_CHANGE_ID", [e.code for e in res_l.errors])

    def test_custom_semantic_allowed_types_enforced(self) -> None:
        custom = DialectSpec(
            dialect=CommitDialect.AEMU_SEMANTIC,
            display_name="Custom",
            subject_format="semantic",
            preferred_subject_len=50,
            max_subject_len=50,
            max_line_len=72,
            allowed_types=("feat", "ci"),
        )
        ok = "ci: Add hook\n\nBody.\n\nBug: 1\nTest: u\n"
        bad = "chore: Tidy\n\nBody.\n\nBug: 1\nTest: u\n"
        self.assertTrue(audit_commit_message(ok, custom).valid)
        res_bad = audit_commit_message(bad, custom)
        self.assertIn("SUBJECT_FORMAT", [e.code for e in res_bad.errors])

    def test_studio_bracket_subjects_tags_and_flag_trailer(self) -> None:
        valid = ("[AI Glasses][Pairing] Add 测试_🚀_é helper " + "x" * 29 +
                 "\n\n- Keeps Flag: mentions in prose unflagged.\n\n"
                 "Bug: 580991599\nTest: bazel test //...\n")
        self.assertLessEqual(len(valid.splitlines()[0]), 72)
        res = audit_commit_message(valid, CommitDialect.STUDIO_BRACKET)
        self.assertTrue(res.valid, res.error_messages)
        self.assertEqual(res.warnings, ())

        spaced = "[Goldfish] [XR] Add hook\n\nBody.\n\nBug: 1\nTest: u\n"
        self.assertTrue(
            audit_commit_message(spaced, CommitDialect.STUDIO_BRACKET).valid)
        spaced_empty = "[Goldfish] [] Add hook\n\nBody.\n\nBug: 1\nTest: u\n"
        self.assertIn("EMPTY_BRACKET_TAG", [
            e.code for e in audit_commit_message(
                spaced_empty, CommitDialect.STUDIO_BRACKET).errors
        ])
        for missing_desc in ("[AI Glasses] [Pairing]", "[AI Glasses] []"):
            res_md = audit_commit_message(
                f"{missing_desc}\n\nBody.\n\nBug: 1\nTest: u\n",
                CommitDialect.STUDIO_BRACKET)
            self.assertEqual([e.code for e in res_md.errors],
                             ["SUBJECT_FORMAT"])

        flag_res = audit_commit_message(valid + "Flag: EXEMPT bugfix\n",
                                        CommitDialect.STUDIO_BRACKET)
        self.assertEqual(len(flag_res.errors), 1)
        self.assertIn("Flag:", flag_res.errors[0].message)
        self.assertNotIn("gerrit commit-message set",
                         flag_res.errors[0].remediation)

        for msg, needle in (
            ("feat: Add thing\n\nBody.\n\nBug: 1\nTest: u\n", "[Feature]"),
            ("[  ] Add thing\n\nBody.\n\nBug: 1\nTest: u\n",
             "empty bracket tag"),
            ("[Feature] add thing.\n\nBody.\n\nBug: 1\nTest: u\n",
             "capital letter"),
            ("[Feature] add thing.\n\nBody.\n\nBug: 1\nTest: u\n", "period"),
            ("[Feature] " + "A" * 63 + "\n\nBody.\n\nBug: 1\nTest: u\n",
             "72 characters"),
        ):
            with self.subTest(needle=needle):
                errs = validate_commit_message(msg,
                                               CommitDialect.STUDIO_BRACKET)
                self.assertTrue(
                    any(needle in e.lower() or needle in e for e in errs), errs)

        past = "[Feature] Added gadget\n\nBody.\n\nBug: 1\nTest: u\n"
        past_res = audit_commit_message(past, CommitDialect.STUDIO_BRACKET)
        self.assertTrue(past_res.valid)
        self.assertIn("Added", past_res.warning_messages[0])

    def test_android_platform_length_flag_and_banned_codenames(self) -> None:
        concise = ("[Goldfish] Add host hook 测试_🚀_é\n\n"
                   "Uses target hardware instead of codenames.\n\n"
                   "Flag: EXEMPT bugfix\nBug: 12345\nTest: atest MyTest\n")
        ok_res = audit_commit_message(concise, CommitDialect.ANDROID_PLATFORM)
        self.assertTrue(ok_res.valid, ok_res.error_messages)
        self.assertEqual(ok_res.warnings, ())

        soft = "[Goldfish] " + "A" * 45 + "\n\nBody.\n\nBug: 1\nTest: atest\n"
        soft_res = audit_commit_message(soft, CommitDialect.ANDROID_PLATFORM)
        self.assertTrue(soft_res.valid)
        self.assertEqual([w.code for w in soft_res.warnings],
                         ["SUBJECT_PREFERRED_LENGTH"])

        hard = "[Goldfish] " + "A" * 65 + "\n\nBody.\n\nBug: 1\nTest: atest\n"
        hard_res = audit_commit_message(hard, CommitDialect.ANDROID_PLATFORM)
        self.assertIn("SUBJECT_TOO_LONG", [e.code for e in hard_res.errors])

        secret = _hex_word(1)
        bad_msg = (f"[Goldfish] Support {secret} display\n\n"
                   f"Tested on {secret.upper()} device.\n\n"
                   "Bug: 1\nTest: atest\n")
        bad_res = audit_commit_message(bad_msg, CommitDialect.ANDROID_PLATFORM)
        banned = [e for e in bad_res.errors if e.code == "BANNED_CODENAME"]
        self.assertEqual([e.line for e in banned], [1, 3])
        for err in banned:
            self.assertNotIn(secret.lower(), err.message.lower())
            self.assertNotIn(secret.lower(), err.remediation.lower())
            self.assertIn("go/xr-banned-word", err.message)

        extra_errs = validate_commit_message(
            "[Goldfish] Add canary_token hook\n\nBody.\n\nBug: 1\nTest: atest\n",
            CommitDialect.ANDROID_PLATFORM,
            extra_banned_terms=("canary_token",),
        )
        self.assertEqual(len(extra_errs), 1)
        self.assertIn("go/xr-banned-word", extra_errs[0])
        self.assertNotIn("canary_token", extra_errs[0])

    def test_universal_forbidden_trailers_across_all_dialects(self) -> None:
        base_by_dialect = {
            CommitDialect.AEMU_SEMANTIC:
                "feat: Add x\n\nMentions TAG= CONV= AGY= inline.\n\n"
                "Bug: 1\nTest: u\n",
            CommitDialect.STUDIO_BRACKET:
                "[Feat] Add x\n\nMentions TAG= CONV= AGY= inline.\n\n"
                "Bug: 1\nTest: u\n",
            CommitDialect.ANDROID_PLATFORM:
                "[Sub] Add x\n\nMentions TAG= CONV= AGY= inline.\n\n"
                "Bug: 1\nTest: u\n",
            CommitDialect.GENERIC:
                "Add x\n\nMentions TAG= CONV= AGY= inline.\n",
        }
        for dialect, base in base_by_dialect.items():
            with self.subTest(dialect=dialect):
                self.assertEqual(validate_commit_message(base, dialect), [])
                dirty = (base + "Tag=agy\nCONV=abc\n"
                         "CONVERSATION=https://example\n"
                         "AGY=1\n")
                errs = validate_commit_message(dirty, dialect)
                self.assertEqual(len(errs), 4, errs)
                joined = "\n".join(errs)
                for tok in ("TAG=", "Tag=", "CONV=", "CONVERSATION=", "AGY="):
                    self.assertIn(tok, joined)

    def test_original_author_placement_and_validation_across_dialects(
        self,) -> None:
        valid_by_dialect = {
            CommitDialect.AEMU_SEMANTIC:
                ("feat(docs): Add checklist 测试_🚀_é\n\n"
                 "Explains what changed and why.\n\n"
                 "ORIGINAL_AUTHOR=joe_username\n\n"
                 f"Bug: 123\nTest: unit\nChange-Id: {_SAMPLE_CID}\n"),
            CommitDialect.STUDIO_BRACKET:
                ("[Docs] Add checklist 测试_🚀_é\n\n"
                 "Explains what changed and why.\n\n"
                 "ORIGINAL_AUTHOR=joe_username\n\n"
                 f"Bug: 123\nTest: unit\nChange-Id: {_SAMPLE_CID}\n"),
            CommitDialect.ANDROID_PLATFORM:
                ("[Goldfish] Add checklist\n\n"
                 "Explains what changed and why.\n\n"
                 "ORIGINAL_AUTHOR=joe_username\n\n"
                 f"Bug: 123\nTest: unit\nChange-Id: {_SAMPLE_CID}\n"),
            CommitDialect.GENERIC:
                ("Add checklist\n\n"
                 "Explains what changed and why.\n\n"
                 "ORIGINAL_AUTHOR=joe_username\n\n"
                 f"Change-Id: {_SAMPLE_CID}\n"),
        }
        for dialect, msg in valid_by_dialect.items():
            with self.subTest(valid_dialect=dialect):
                res = audit_commit_message(msg, dialect, require_change_id=True)
                self.assertTrue(res.valid, res.error_messages)
                self.assertEqual(res.warnings, ())

        bad_cases = (
            ("inside_footer_before_bug",
             "feat: Add x\n\nBody.\n\nORIGINAL_AUTHOR=joe_username\n"
             f"Bug: 1\nTest: u\nChange-Id: {_SAMPLE_CID}\n",
             CommitDialect.AEMU_SEMANTIC, "MISPLACED_ORIGINAL_AUTHOR"),
            ("inside_footer_after_cid",
             "feat: Add x\n\nBody.\n\n"
             f"Bug: 1\nTest: u\nChange-Id: {_SAMPLE_CID}\n"
             "ORIGINAL_AUTHOR=joe_username\n",
             CommitDialect.AEMU_SEMANTIC, "MISPLACED_ORIGINAL_AUTHOR"),
            ("attached_to_bug_without_blank",
             "feat: Add x\n\nBody.\nORIGINAL_AUTHOR=joe_username\n"
             "Bug: 1\nTest: u\n",
             CommitDialect.AEMU_SEMANTIC, "MISPLACED_ORIGINAL_AUTHOR"),
            ("after_footer_paragraph_generic",
             "Add x\n\nBody.\n\n"
             f"Change-Id: {_SAMPLE_CID}\n\nORIGINAL_AUTHOR=joe_username\n",
             CommitDialect.GENERIC, "MISPLACED_ORIGINAL_AUTHOR"),
            ("shared_paragraph_after_body_prose",
             "feat: Add x\n\nBody.\nORIGINAL_AUTHOR=joe_username\n\n"
             "Bug: 1\nTest: u\n",
             CommitDialect.AEMU_SEMANTIC, "MISPLACED_ORIGINAL_AUTHOR"),
            ("shared_paragraph_before_body_prose",
             "feat: Add x\n\nORIGINAL_AUTHOR=joe_username\nBody.\n\n"
             "Bug: 1\nTest: u\n",
             CommitDialect.AEMU_SEMANTIC, "MISPLACED_ORIGINAL_AUTHOR"),
            ("after_signed_off_by_generic",
             "Add x\n\nBody.\n\nSigned-off-by: Alice <a@b.com>\n\n"
             "ORIGINAL_AUTHOR=joe_username\n",
             CommitDialect.GENERIC, "MISPLACED_ORIGINAL_AUTHOR"),
            ("empty_value",
             "feat: Add x\n\nBody.\n\nORIGINAL_AUTHOR=   \n\n"
             "Bug: 1\nTest: u\n",
             CommitDialect.AEMU_SEMANTIC, "INVALID_ORIGINAL_AUTHOR"),
            ("only_body_line_still_missing_body",
             "feat: Add x\n\nORIGINAL_AUTHOR=joe_username\n\nBug: 1\nTest: u\n",
             CommitDialect.AEMU_SEMANTIC, "MISSING_BODY"),
        )
        for label, msg, dialect, expected_code in bad_cases:
            with self.subTest(case=label):
                res = audit_commit_message(msg, dialect)
                self.assertIn(expected_code, [e.code for e in res.errors],
                              res.error_messages)

        # Fenced/indented ORIGINAL_AUTHOR= lines stay ignored.
        fenced_oa = (
            "feat: Document attribution\n\n"
            "Example:\n\n```\nORIGINAL_AUTHOR=\n```\n\n"
            "    ORIGINAL_AUTHOR=\n\nBug: 1\nTest: u\n"
        )
        self.assertEqual(validate_commit_message(fenced_oa), [])

    def test_code_examples_ignore_trailers_and_custom_footer_blocks(
        self,) -> None:
        studio_with_examples = (
            "[AI Glasses] Add parser 测试_🚀_é\n\n"
            "Example config:\n\n"
            "```\nFlag: EXEMPT\nTAG=v1.2 ./build.sh\n```\n\n"
            "    Flag: EXEMPT\n    TAG=v1.2 ./build.sh\n\n"
            "Bug: 123\nLow-Coverage-Reason: TESTS_IN_FOLLOWUP\n"
            f"Test: bazel test //...\n\nChange-Id: {_SAMPLE_CID}\n")
        res = audit_commit_message(studio_with_examples,
                                   CommitDialect.STUDIO_BRACKET,
                                   require_change_id=True)
        self.assertTrue(res.valid, res.error_messages)

        secret = _hex_word(0)
        plat_fenced = (f"[Goldfish] Add host hook\n\n```\n{secret}\n```\n\n"
                       f"    {secret}\n\nBug: 1\nTest: atest\n")
        plat_res = audit_commit_message(plat_fenced,
                                        CommitDialect.ANDROID_PLATFORM)
        banned_lines = [
            e.line for e in plat_res.errors if e.code == "BANNED_CODENAME"
        ]
        self.assertEqual(banned_lines, [4, 7])

    def test_change_id_validation_and_fenced_isolation(self) -> None:
        base = "feat: Add x\n\nBody.\n\nBug: 1\nTest: u\n"
        self.assertTrue(
            any("no 'Change-Id:' footer" in e
                for e in validate_commit_message(base, require_change_id=True)))
        self.assertEqual(
            validate_commit_message(base, expected_change_id="NONE"), [])
        self.assertTrue(
            any("Change-Id line is missing" in e for e in
                validate_commit_message(base, expected_change_id=_SAMPLE_CID)))
        bad_fmt = base + "Change-Id: not-a-sha\n"
        self.assertTrue(
            any("format is invalid" in e for e in validate_commit_message(
                bad_fmt, expected_change_id=_SAMPLE_CID)))
        self.assertTrue(
            any("format is invalid" in e
                for e in validate_commit_message(bad_fmt)))
        other = base + f"Change-Id: {_ALT_CID}\n"
        self.assertTrue(
            any("must not be modified" in e for e in validate_commit_message(
                other, expected_change_id=_SAMPLE_CID)))
        good = base + f"Change-Id: {_SAMPLE_CID}\n"
        self.assertEqual(
            validate_commit_message(good,
                                    expected_change_id=_SAMPLE_CID,
                                    require_change_id=True), [])
        dup_miss = base + f"Change-Id: {_ALT_CID}\nChange-Id: {_ALT_CID}\n"
        errs_miss = validate_commit_message(dup_miss,
                                            expected_change_id=_SAMPLE_CID)
        self.assertTrue(any("Multiple 'Change-Id'" in e for e in errs_miss))
        self.assertTrue(
            any("Original Change-Id is missing" in e for e in errs_miss))
        dup_ok = base + f"Change-Id: {_SAMPLE_CID}\nChange-Id: {_ALT_CID}\n"
        self.assertEqual(
            len(validate_commit_message(dup_ok,
                                        expected_change_id=_SAMPLE_CID)), 1)

        fenced_only = ("feat: Add x\n\n"
                       f"```\nChange-Id: {_SAMPLE_CID}\n```\n\n"
                       "Bug: 1\nTest: u\n")
        res_fo = audit_commit_message(fenced_only, require_change_id=True)
        self.assertEqual([e.code for e in res_fo.errors], ["MISSING_CHANGE_ID"])
        fenced_plus_real = fenced_only + f"Change-Id: {_SAMPLE_CID}\n"
        self.assertEqual(
            validate_commit_message(fenced_plus_real, require_change_id=True),
            [])

        two_bad = base + "Change-Id: bad1\nChange-Id: bad2\n"
        codes = [
            e.code for e in audit_commit_message(two_bad,
                                                 require_change_id=True).errors
        ]
        self.assertEqual(codes, ["MULTIPLE_CHANGE_IDS", "INVALID_CHANGE_ID"])

    def test_generic_dialect_period_code_example_and_warning(self) -> None:
        soft = "A" * 55 + "\n"
        res = audit_commit_message(soft,
                                   CommitDialect.GENERIC,
                                   check_imperative=False)
        self.assertTrue(res.valid)
        self.assertEqual([w.code for w in res.warnings],
                         ["SUBJECT_PREFERRED_LENGTH"])
        self.assertEqual(
            validate_commit_message("Ends with period.\n",
                                    CommitDialect.GENERIC),
            ["Line 1: Subject line must not end with a period '.'."])
        code_ex = "Add helper\n\nExample:\n    " + "x" * 75 + "\n"
        self.assertEqual(
            validate_commit_message(code_ex, CommitDialect.GENERIC), [])
        fenced_ex = "Add helper\n\n```\nx=1\n```\n"
        self.assertEqual(
            validate_commit_message(fenced_ex, CommitDialect.GENERIC), [])


class ProjectAndPathClassificationTest(unittest.TestCase):
    """Tests normalization, suffix guards, and live Git / `.repo` resolution."""

    def test_normalize_project_name_urls_namespaces_and_traversals(
        self,) -> None:
        cases = (
            ("   ", ""),
            ("file:///tmp/local", ""),
            ("https://googleplex-android.googlesource.com/a/platform/"
             "hardware/google/aemu.git", "hardware/google/aemu"),
            ("googleplex-android/platform/tools/base", "tools/base"),
            ("aosp/platform/external/qemu.git", "external/qemu"),
            ("aosp/android/platform/tools/base", "tools/base"),
            ("a/platform/hardware/google/aemu.git", "hardware/google/aemu"),
            ("android/platform/tools/base.git", "tools/base"),
            ("git@example.com:a/platform/tools/adt/idea.git", "tools/adt/idea"),
            ("platform/tools/base/../../frameworks/base", "frameworks/base"),
            ("https://googleplex-android.googlesource.com/platform/tools/base/"
             "%2e%2e/%2e%2e/frameworks/base", "frameworks/base"),
            ("platform/tools/base/../../../../escape", ""),
            ("platform/./tools//base", "tools/base"),
        )
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(normalize_project_name(raw), expected)

    def test_normalize_rel_path_collapses_dots_and_slashes(self) -> None:
        self.assertEqual(normalize_rel_path(None), "")
        self.assertEqual(normalize_rel_path("\\tools\\adt\\idea/"),
                         "tools/adt/idea")
        self.assertEqual(normalize_rel_path("./tools//base"), "tools/base")
        self.assertEqual(normalize_rel_path("tools/base/../adt/idea"),
                         "tools/adt/idea")
        self.assertEqual(normalize_rel_path("../../escape"), "")
        self.assertEqual(normalize_rel_path("/../../tools/base"), "tools/base")

    def test_classify_project_name_table_and_boundaries(self) -> None:
        expected = {
            "platform/hardware/google/aemu":
                CommitDialect.AEMU_SEMANTIC,
            "platform/hardware/generic/goldfish":
                CommitDialect.AEMU_SEMANTIC,
            "platform/hardware/google/gfxstream":
                CommitDialect.GENERIC,
            "platform/external/qemu":
                CommitDialect.AEMU_SEMANTIC,
            "platform/external/qemu-android":
                CommitDialect.AEMU_SEMANTIC,
            "platform/external/goldfish":
                CommitDialect.AEMU_SEMANTIC,
            "external/goldfish-opengl":
                CommitDialect.AEMU_SEMANTIC,
            "platform/tools/vendor/google/emu-cli":
                CommitDialect.AEMU_SEMANTIC,
            "platform/tools/emulator":
                CommitDialect.AEMU_SEMANTIC,
            "platform/tools/netsim":
                CommitDialect.AEMU_SEMANTIC,
            "platform/tools/rootcanal":
                CommitDialect.AEMU_SEMANTIC,
            "platform/tools/buildSrc":
                CommitDialect.AEMU_SEMANTIC,
            "platform/tools/base":
                CommitDialect.STUDIO_BRACKET,
            "platform/tools/adt/idea":
                CommitDialect.STUDIO_BRACKET,
            "platform/tools/vendor/google":
                CommitDialect.STUDIO_BRACKET,
            "platform/tools/vendor/google/android-cli":
                CommitDialect.STUDIO_BRACKET,
            "platform/tools/vendor/intellij":
                CommitDialect.STUDIO_BRACKET,
            "platform/tools/idea":
                CommitDialect.STUDIO_BRACKET,
            "platform/tools/studio/cloud":
                CommitDialect.STUDIO_BRACKET,
            "platform/tools/swt":
                CommitDialect.STUDIO_BRACKET,
            "platform/tools/analytics-library":
                CommitDialect.STUDIO_BRACKET,
            "platform/tools/data-binding":
                CommitDialect.STUDIO_BRACKET,
            "qball/hardware/glasses":
                CommitDialect.ANDROID_PLATFORM,
            "extended-reality/service":
                CommitDialect.ANDROID_PLATFORM,
            "platform/frameworks/base":
                CommitDialect.ANDROID_PLATFORM,
            "platform/packages/apps/Settings":
                CommitDialect.ANDROID_PLATFORM,
            "platform/system/core":
                CommitDialect.ANDROID_PLATFORM,
            "platform/hardware/interfaces":
                CommitDialect.ANDROID_PLATFORM,
            "platform/device/google/gs201":
                CommitDialect.ANDROID_PLATFORM,
            "platform/device/generic/goldfish":
                CommitDialect.ANDROID_PLATFORM,
            "vendor/google/xr-runtime":
                CommitDialect.ANDROID_PLATFORM,
            "vendor/xr/service":
                CommitDialect.ANDROID_PLATFORM,
            "android/xr/glasses":
                CommitDialect.ANDROID_PLATFORM,
            "platform/tools/base/../../frameworks/base":
                CommitDialect.ANDROID_PLATFORM,
            "aosp/android/platform/tools/base":
                CommitDialect.STUDIO_BRACKET,
        }
        for name, dialect in expected.items():
            with self.subTest(name=name):
                hit = classify_project_name(name)
                self.assertIsNotNone(hit)
                assert hit is not None
                self.assertEqual(hit[0], dialect)
        for bad in (None, "", "platform/tools/basement"):
            self.assertIsNone(classify_project_name(bad))
        self.assertIsNone(classify_repo_path(None))
        self.assertIsNone(classify_repo_path("tools/basement"))
        self.assertEqual(classify_repo_path("./tools//base"),
                         (CommitDialect.STUDIO_BRACKET, "tools/base"))

    def test_classify_repo_path_suffix_and_host_dir_guards(self) -> None:
        matched_cases = (
            ("/work/studio-main/hardware/google/aemu",
             CommitDialect.AEMU_SEMANTIC, "hardware/google/aemu"),
            ("/work/emu-main-dev/hardware/google/gfxstream",
             CommitDialect.GENERIC, "hardware/google/gfxstream"),
            ("/work/extended-reality/hardware/google/aemu",
             CommitDialect.AEMU_SEMANTIC, "hardware/google/aemu"),
            ("extended-reality/hardware/google/aemu",
             CommitDialect.AEMU_SEMANTIC, "hardware/google/aemu"),
            ("/System/Volumes/Data/work/hardware/google/aemu",
             CommitDialect.AEMU_SEMANTIC, "hardware/google/aemu"),
            ("/work/tools/adt/idea/external/qemu", CommitDialect.AEMU_SEMANTIC,
             "external/qemu"),
            ("/work/studio-main/tools/vendor/google/emu-tools/sub",
             CommitDialect.AEMU_SEMANTIC, "tools/vendor/google/emu*"),
            ("/work/studio-main/tools/vendor/google/android-cli",
             CommitDialect.STUDIO_BRACKET, "tools/vendor/google"),
            ("/work/frameworks/base", CommitDialect.ANDROID_PLATFORM,
             "frameworks"),
        )
        for path, dialect, rule in matched_cases:
            with self.subTest(path=path):
                self.assertEqual(classify_repo_path(path, allow_suffix=True),
                                 (dialect, rule))

        for host_path in (
                "/System/Volumes/Data/Users/alice/my-repo",
                "/System/Volumes/Data",
                "/System/Library/CoreServices",
                "/Library/Frameworks/Python.framework",
                "/home/alice/packages/foo/bar/baz",
        ):
            with self.subTest(host_path=host_path):
                self.assertIsNone(
                    classify_repo_path(host_path, allow_suffix=True))

    def test_branch_name_never_overrides_project_identity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            aemu_dir = Path(tmp) / "测试_🚀_é_ws" / "studio-main-checkout"
            with TempGitRepo(aemu_dir) as repo:
                repo.create_branch("studio-main", checkout=True)
                cfg = repo.resolve_common_dir() / "config"
                cfg.write_text(
                    cfg.read_text(encoding="utf-8") + '\n[remote "goog"]\n'
                    "\turl = https://googleplex-android.googlesource.com/"
                    "platform/hardware/google/aemu\n",
                    encoding="utf-8")
                res = resolve_commit_dialect(aemu_dir)
                self.assertEqual((res.dialect, res.source, res.project_name),
                                 (CommitDialect.AEMU_SEMANTIC, "remote_config",
                                  "platform/hardware/google/aemu"))
                self.assertFalse(res.is_fallback)
                self.assertEqual(res.to_dict()["dialect"], "aemu_semantic")

            idea_dir = Path(tmp) / "random-aemu-dir"
            with TempGitRepo(idea_dir) as repo:
                repo.create_branch("emu-main-next", checkout=True)
                cfg = repo.resolve_common_dir() / "config"
                cfg.write_text(
                    cfg.read_text(encoding="utf-8") +
                    '\n[url "https://googleplex-android.googlesource.com/"]\n'
                    "\tinsteadOf = rpc://googleplex-android/\n"
                    '\n[remote "origin"]\n'
                    "\turl = rpc://googleplex-android/platform/tools/adt/idea\n",
                    encoding="utf-8")
                sub = idea_dir / "nested" / "sub"
                sub.mkdir(parents=True)
                res = resolve_commit_dialect(sub)
                self.assertEqual((res.dialect, res.source, res.project_name),
                                 (CommitDialect.STUDIO_BRACKET, "remote_config",
                                  "platform/tools/adt/idea"))

            plat_dir = Path(tmp) / "plat_checkout"
            with TempGitRepo(plat_dir) as repo:
                cfg = repo.resolve_common_dir() / "config"
                cfg.write_text(cfg.read_text(encoding="utf-8") +
                               '\n[remote "aosp"]\n'
                               "\turl = file:///tmp/local-mirror\n"
                               "\tprojectname = platform/frameworks/base\n",
                               encoding="utf-8")
                res = resolve_commit_dialect(plat_dir, remote_name="aosp")
                self.assertEqual(
                    (res.dialect, res.source),
                    (CommitDialect.ANDROID_PLATFORM, "remote_config"))
                miss = resolve_commit_dialect(plat_dir,
                                              remote_name="missing",
                                              default=CommitDialect.GENERIC)
                self.assertEqual((miss.dialect, miss.source, miss.is_fallback),
                                 (CommitDialect.GENERIC, "default", True))

    def test_repo_manifest_linked_worktree_and_remote_name_override(
        self,) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws_测试_🚀_é"
            _write_manifest(
                ws,
                '<manifest>'
                '<remote name="goog" fetch="https://googleplex-android.googlesource.com/"/>'
                '<default remote="goog" revision="studio-main"/>'
                '<project name="platform/hardware/google/aemu" path="hardware/google/aemu" revision="studio-main"/>'
                '</manifest>',
            )
            proj_dir = ws / "hardware" / "google" / "aemu"
            with TempGitRepo(proj_dir) as repo:
                repo.create_branch("studio-main", checkout=True)
                cfg = repo.resolve_common_dir() / "config"
                cfg.write_text(
                    cfg.read_text(encoding="utf-8") + '\n[remote "staging"]\n'
                    "\turl = https://googleplex-android.googlesource.com/"
                    "platform/tools/adt/idea\n",
                    encoding="utf-8")
                res = resolve_commit_dialect(proj_dir)
                self.assertEqual((res.dialect, res.source, res.rel_path),
                                 (CommitDialect.AEMU_SEMANTIC,
                                  "manifest_project", "hardware/google/aemu"))
                stg = resolve_commit_dialect(proj_dir, remote_name="staging")
                self.assertEqual(
                    (stg.dialect, stg.source),
                    (CommitDialect.STUDIO_BRACKET, "remote_config"))
                miss = resolve_commit_dialect(proj_dir,
                                              remote_name="missing",
                                              default=CommitDialect.GENERIC)
                self.assertEqual((miss.dialect, miss.source),
                                 (CommitDialect.GENERIC, "default"))
                wt = repo.add_worktree(Path(tmp) / "linked_wt_studio-main")
                res_wt = resolve_commit_dialect(wt)
                self.assertEqual(
                    (res_wt.dialect, res_wt.source),
                    (CommitDialect.AEMU_SEMANTIC, "manifest_project"))

    def test_manifest_fallback_on_unmapped_corrupt_and_injected_snapshot(
        self,) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            _write_manifest(
                ws,
                '<manifest>'
                '<project name="custom/unmapped-studio" path="tools/base"/>'
                '<project name="custom/unknown" path="sandbox"/>'
                '</manifest>',
            )
            base_dir = ws / "tools" / "base"
            with TempGitRepo(base_dir):
                res_base = resolve_commit_dialect(base_dir)
                self.assertEqual(
                    (res_base.dialect, res_base.source),
                    (CommitDialect.STUDIO_BRACKET, "repo_rel_path"))

            sandbox = ws / "sandbox"
            with TempGitRepo(sandbox) as repo:
                cfg = repo.resolve_common_dir() / "config"
                cfg.write_text(
                    cfg.read_text(encoding="utf-8") + '\n[remote "goog"]\n'
                    "\turl = https://googleplex-android.googlesource.com/"
                    "platform/tools/adt/idea\n",
                    encoding="utf-8")
                fb = resolve_commit_dialect(sandbox)
                self.assertEqual(
                    (fb.dialect, fb.source),
                    (CommitDialect.STUDIO_BRACKET, "remote_config"))

            bad_ws = Path(tmp) / "bad_manifest_ws"
            _write_manifest(bad_ws, "<manifest><unclosed>")
            bad_repo = bad_ws / "tools" / "adt" / "idea"
            with TempGitRepo(bad_repo):
                res_bad = resolve_commit_dialect(bad_repo)
                self.assertEqual(
                    (res_bad.dialect, res_bad.source),
                    (CommitDialect.STUDIO_BRACKET, "repo_rel_path"))

            snap = RepoManifestSnapshot(
                workspace_root=ws,
                manifest_files=(),
                remotes=MappingProxyType({}),
                default=RepoDefault(),
                projects=MappingProxyType({
                    "sub/custom":
                        RepoProject(name="platform/tools/vendor/google",
                                    path="sub/custom")
                }),
            )
            custom_dir = ws / "sub" / "custom"
            with TempGitRepo(custom_dir):
                res_snap = resolve_commit_dialect(custom_dir,
                                                  manifest_snapshot=snap)
                self.assertEqual(
                    (res_snap.dialect, res_snap.source),
                    (CommitDialect.STUDIO_BRACKET, "manifest_project"))

    def test_commondir_repo_project_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "rws"
            git_store = (ws / ".repo" / "projects" / "hardware" / "generic" /
                         "goldfish.git")
            git_store.mkdir(parents=True, exist_ok=True)
            for sub in ("objects", "refs"):
                (git_store / sub).mkdir(exist_ok=True)
            (git_store / "HEAD").write_text("ref: refs/heads/studio-main\n",
                                            encoding="utf-8")
            (git_store / "config").write_text(
                "[core]\n\trepositoryformatversion = 0\n", encoding="utf-8")
            wt_dir = Path(tmp) / "detached_copy"
            wt_gitdir = git_store / "worktrees" / "detached_copy"
            wt_gitdir.mkdir(parents=True, exist_ok=True)
            (wt_gitdir / "HEAD").write_text("ref: refs/heads/studio-main\n",
                                            encoding="utf-8")
            (wt_gitdir / "commondir").write_text("../..\n", encoding="utf-8")
            wt_dir.mkdir(parents=True, exist_ok=True)
            (wt_dir / ".git").write_text(f"gitdir: {wt_gitdir}\n",
                                         encoding="utf-8")
            res = resolve_commit_dialect(wt_dir)
            self.assertEqual((res.dialect, res.source, res.rel_path),
                             (CommitDialect.AEMU_SEMANTIC, "repo_rel_path",
                              "hardware/generic/goldfish"))
            self.assertIsInstance(res, DialectResolution)

    def test_explicit_empty_null_and_remote_error_fallbacks(self) -> None:
        self.assertEqual(resolve_commit_dialect(None).source, "default")
        explicit_p = resolve_commit_dialect(
            project_name="platform/tools/vendor/google/emu-dev-cli")
        self.assertEqual((explicit_p.dialect, explicit_p.source),
                         (CommitDialect.AEMU_SEMANTIC, "explicit_project"))
        explicit_r = resolve_commit_dialect(project_name="unmapped/name",
                                            rel_path="tools/adt/idea")
        self.assertEqual((explicit_r.dialect, explicit_r.source),
                         (CommitDialect.STUDIO_BRACKET, "explicit_rel_path"))
        unbacked = resolve_commit_dialect("/nonexistent/tools/adt/idea")
        self.assertEqual((unbacked.dialect, unbacked.source),
                         (CommitDialect.STUDIO_BRACKET, "path_suffix"))
        unmatched = resolve_commit_dialect("/nonexistent/random/repo",
                                           default=CommitDialect.GENERIC)
        self.assertEqual((unmatched.dialect, unmatched.source),
                         (CommitDialect.GENERIC, "default"))
        with self.assertRaises(ValueError):
            resolve_commit_dialect("/bad\x00path")

        with tempfile.TemporaryDirectory() as tmp:
            aemu_cwd = Path(tmp) / "hardware" / "google" / "aemu"
            with TempGitRepo(aemu_cwd):
                prev_cwd = os.getcwd()
                try:
                    os.chdir(aemu_cwd)
                    for empty_root in ("", "   "):
                        res = resolve_commit_dialect(
                            empty_root, default=CommitDialect.GENERIC)
                        self.assertEqual((res.dialect, res.source),
                                         (CommitDialect.GENERIC, "default"))
                finally:
                    os.chdir(prev_cwd)

        with tempfile.TemporaryDirectory() as tmp:
            err_dir = Path(tmp) / "tools" / "base"
            with TempGitRepo(err_dir):
                with mock.patch(
                        "lib.commit_dialects.lookup_gerrit_project_name",
                        side_effect=GitRefSnapshotError("unreadable config")):
                    err_res = resolve_commit_dialect(err_dir)
                self.assertEqual((err_res.dialect, err_res.source),
                                 (CommitDialect.STUDIO_BRACKET, "path_suffix"))

    def test_validate_commit_message_file_and_repo_root(self) -> None:
        studio_msg = "[AI Glasses] Add 测试_🚀_é\n\nBody.\n\nBug: 1\nTest: u\n"
        self.assertEqual(
            validate_commit_message(studio_msg,
                                    repo_root="/nonexistent/tools/base"), [])
        with tempfile.TemporaryDirectory() as tmp:
            p_missing = Path(tmp) / "missing.txt"
            self.assertTrue(
                any("does not exist" in e
                    for e in validate_commit_message_file(p_missing)))
            p_empty = Path(tmp) / "empty.txt"
            p_empty.write_text("  \n", encoding="utf-8")
            self.assertTrue(
                any("empty" in e
                    for e in validate_commit_message_file(p_empty)))
            p_ok = Path(tmp) / "ok_测试_🚀_é.txt"
            p_ok.write_text(studio_msg, encoding="utf-8")
            self.assertEqual(
                validate_commit_message_file(
                    p_ok, dialect=CommitDialect.STUDIO_BRACKET), [])
            self.assertEqual(
                validate_commit_message_file(
                    p_ok, repo_root="/nonexistent/tools/base"), [])
            p_bad_utf8 = Path(tmp) / "bad.bin"
            p_bad_utf8.write_bytes(b"\xff\xfe")
            self.assertTrue(
                any("Error reading" in e
                    for e in validate_commit_message_file(p_bad_utf8)))

    def test_gfxstream_uses_generic_dialect_without_fallback(self) -> None:
        by_proj = resolve_commit_dialect(
            project_name="platform/hardware/google/gfxstream")
        self.assertEqual((by_proj.dialect, by_proj.source, by_proj.is_fallback,
                          by_proj.matched_rule),
                         (CommitDialect.GENERIC, "explicit_project", False,
                          "hardware/google/gfxstream"))

        by_path = resolve_commit_dialect(
            "/work/emu-main-dev/hardware/google/gfxstream")
        self.assertEqual((by_path.dialect, by_path.source, by_path.is_fallback),
                         (CommitDialect.GENERIC, "path_suffix", False))

        upstream_msg = (
            "host/vulkan: support external sync fd in decoder ring 测试_🚀_é\n\n"
            f"Change-Id: {_SAMPLE_CID}\n")
        self.assertEqual(
            validate_commit_message(
                upstream_msg,
                project_name="platform/hardware/google/gfxstream",
                require_change_id=True), [])
        res = audit_commit_message(upstream_msg,
                                   dialect=by_proj.spec,
                                   require_change_id=True)
        self.assertTrue(res.valid, res.error_messages)
        self.assertEqual([w.code for w in res.warnings],
                         ["SUBJECT_PREFERRED_LENGTH"])

    def test_parse_and_validate_loose_colon_trailer_paragraphs(self) -> None:
        compact_msg = "feat: Add widget\n\nBody.\n\nBug:123\nTest:unit\n"
        parts = parse_commit_message(compact_msg)
        self.assertEqual(parts.body_lines, ((3, "Body."),))
        self.assertEqual(parts.footer_lines,
                         ((5, "Bug:123"), (6, "Test:unit")))
        self.assertEqual(validate_commit_message(compact_msg), [])

        spaced_colon = "feat: Add widget\n\nBody.\n\nBug : 123\n"
        sp_parts = parse_commit_message(spaced_colon)
        self.assertEqual(sp_parts.body_lines, ((3, "Body."),))
        self.assertEqual(sp_parts.footer_lines, ((5, "Bug : 123"),))
        res_sp = audit_commit_message(spaced_colon)
        self.assertIn("MISSING_BUG_FOOTER", [i.code for i in res_sp.errors])

        no_body = "feat: Add widget\n\nBug:123\n"
        nb_parts = parse_commit_message(no_body)
        self.assertEqual(nb_parts.body_lines, ())
        self.assertEqual(nb_parts.footer_lines, ((3, "Bug:123"),))
        res_nb = audit_commit_message(no_body)
        self.assertIn("MISSING_BODY", [i.code for i in res_nb.errors])

        multi_para = "feat: Add widget\n\nBody.\n\nBug: 123\n\nTest:unit\n"
        mp_parts = parse_commit_message(multi_para)
        self.assertEqual(mp_parts.body_lines, ((3, "Body."),))
        self.assertEqual(mp_parts.footer_lines,
                         ((5, "Bug: 123"), (7, "Test:unit")))
        self.assertEqual(validate_commit_message(multi_para), [])

        mixed_last = "feat: Add widget\n\nBody.\n\nCustom: val\nBug:123\n"
        ml_parts = parse_commit_message(mixed_last)
        self.assertEqual(ml_parts.body_lines, ((3, "Body."),))
        self.assertEqual(ml_parts.footer_lines,
                         ((5, "Custom: val"), (6, "Bug:123")))

        inline_body = "feat: Add widget\n\nBody line.\nBug:123\nTest:unit\n"
        ib_parts = parse_commit_message(inline_body)
        self.assertEqual(ib_parts.body_lines, ((3, "Body line."),))
        self.assertEqual(ib_parts.footer_lines,
                         ((4, "Bug:123"), (5, "Test:unit")))

        indented = "feat: Add widget\n\n    Bug:123\n"
        in_parts = parse_commit_message(indented)
        self.assertEqual(in_parts.body_lines, ((3, "    Bug:123"),))
        self.assertEqual(in_parts.footer_lines, ())

        fenced = "feat: Add widget\n\n```\nBug:123\n```\n"
        fn_parts = parse_commit_message(fenced)
        self.assertEqual(fn_parts.footer_lines, ())


if __name__ == "__main__":
    unittest.main()
