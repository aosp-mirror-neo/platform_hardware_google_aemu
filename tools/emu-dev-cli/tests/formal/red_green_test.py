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
"""Comprehensive 1:1 unit tests for `lib.formal.red_green` (CL 5b-0)."""

from __future__ import annotations

import ast
import json
from pathlib import Path
import shlex
from types import MappingProxyType
import unittest

from core import architecture_policies as ap
from core.errors import FormalGateError, SubprocessError
from core.process import FakeProcessRunner, SubprocessRunner
from lib.formal import (
    red_green as rg,
    red_green_argv as rg_argv,
    red_green_types as rg_types,
)

_SHA_A = "0123456789abcdef0123456789abcdef01234567"
_SHA_B = "fedcba9876543210fedcba9876543210fedcba98"
_FORMAL_DIR = Path(__file__).absolute().parents[2] / "src" / "lib" / "formal"
_PROD_MODULES = (
    "red_green_argv.py",
    "red_green_classifier.py",
    "red_green_flags.py",
    "red_green_pair.py",
    "red_green_step.py",
    "red_green_types.py",
    "red_green_verdict.py",
    "red_green.py",
)
_PURE_MODULES = (
    "red_green_argv.py",
    "red_green_classifier.py",
    "red_green_flags.py",
    "red_green_pair.py",
    "red_green_types.py",
    "red_green_verdict.py",
)


class _RaisingRunner(FakeProcessRunner):
    """Test double raising a scripted exception instead of returning a result."""

    def __init__(self, exc: BaseException) -> None:
        super().__init__()
        self._exc = exc

    def run(self, args, **kwargs):  # type: ignore[override]
        raise self._exc


class _BadBytesPath:
    """PathLike returning `bytes` to verify `validate_cwd` rejects non-str."""

    def __fspath__(self) -> bytes:
        return b"/tmp/bad"


def _sample_red(**overrides: object) -> rg.RedGreenVerdict:
    kwargs: dict[str,
                 object] = dict(phase=rg.RedGreenPhase.RED,
                                status=rg.RedGreenStatus.RED_CONFIRMED,
                                passed=True,
                                runner_kind=rg.RunnerKind.BAZEL,
                                original_argv=("bazel", "test", "//pkg:测试_🚀_é"),
                                effective_argv=("bazel", "test", "//pkg:测试_🚀_é",
                                                "--nocache_test_results"),
                                injected_flags=("--nocache_test_results",),
                                rejected_flags=frozenset(),
                                violations=(),
                                returncode=3,
                                timed_out=False,
                                duration_sec=1.23456789,
                                failure_kind=rg.FailureKind.ASSERTION_FAILURE,
                                matched_rule="assertion_error",
                                evidence_lines=("AssertionError: 测试_🚀_é",),
                                stdout_excerpt="stdout 测试_🚀_é",
                                stderr_excerpt="stderr bearer mytok",
                                commit_sha=_SHA_A,
                                remediation="",
                                summary="ok red",
                                metadata={"target": "//pkg:测试_🚀_é"})
    kwargs.update(overrides)
    return rg.RedGreenVerdict(**kwargs)  # type: ignore[arg-type]


def _sample_green(**overrides: object) -> rg.RedGreenVerdict:
    kwargs: dict[str,
                 object] = dict(phase=rg.RedGreenPhase.GREEN,
                                status=rg.RedGreenStatus.GREEN_CONFIRMED,
                                passed=True,
                                runner_kind=rg.RunnerKind.BAZEL,
                                original_argv=("bazel", "test", "//pkg:测试_🚀_é"),
                                effective_argv=("bazel", "test", "//pkg:测试_🚀_é",
                                                "--nocache_test_results"),
                                returncode=0,
                                duration_sec=0.5,
                                failure_kind=rg.FailureKind.PASSED,
                                matched_rule="exit_code_0",
                                commit_sha=_SHA_B,
                                summary="passed")
    kwargs.update(overrides)
    return rg.RedGreenVerdict(**kwargs)  # type: ignore[arg-type]


class RedGreenArchitectureAndPolicyTest(unittest.TestCase):
    """Checks Layer-3 zero-I/O markers, LOC caps, and static `__all__`."""

    def test_modules_meet_ratchet_loc_and_import_policies(self) -> None:
        for fname in _PROD_MODULES:
            with self.subTest(module=fname):
                src = (_FORMAL_DIR / fname).read_text(encoding="utf-8")
                loc = len(src.splitlines())
                self.assertLessEqual(loc, ap.DEFAULT_MAX_FILE_LOC)
                rep = ap.analyze_python_source(
                    src, rel_path=f"src/lib/formal/{fname}")
                self.assertEqual(rep.subprocess_lines, ())
                self.assertEqual(rep.exit_lines, ())
                self.assertEqual(rep.sys_path_lines, ())
                self.assertEqual(rep.dynamic_import_lines, ())
                tree = ast.parse(src, filename=fname)
                imported = {
                    a.name.split(".")[0]
                    for n in ast.walk(tree) if isinstance(n, ast.Import)
                    for a in n.names
                } | {(n.module or "").split(".")[0]
                     for n in ast.walk(tree)
                     if isinstance(n, ast.ImportFrom) and n.module}
                self.assertNotIn("subprocess", imported)
                self.assertIn("lib.formal.toolchains",
                              rep.markers.forbidden_dotted_imports)

    def test_pure_zero_io_submodules_pass_validator(self) -> None:
        for fname in _PURE_MODULES:
            with self.subTest(module=fname):
                rel = f"src/lib/formal/{fname}"
                src = (_FORMAL_DIR / fname).read_text(encoding="utf-8")
                self.assertEqual(ap.validate_pure_zero_io_module(src, rel), [])

    def test_static_all_exports_and_closed_status_enum(self) -> None:
        facade_src = (_FORMAL_DIR / "red_green.py").read_text(encoding="utf-8")
        static_exports = ap.extract_package_all_exports(facade_src)
        self.assertEqual(static_exports, frozenset(rg.__all__))
        for name in rg.__all__:
            with self.subTest(symbol=name):
                self.assertTrue(hasattr(rg, name))
        self.assertEqual({s.value for s in rg.RedGreenStatus}, {
            "red_confirmed",
            "green_confirmed",
            "infra_crash",
            "collection_error",
            "flake_flag_rejected",
            "timeout",
            "unexpected_pass",
            "unexpected_fail",
        })
        self.assertEqual(rg.SCHEMA_VERSION, 1)


class RedGreenTypesAndValidatorsTest(unittest.TestCase):
    """Covers `red_green_types` validators, excerpt bounding, and leaf DTOs."""

    def test_coerce_enum_rejects_cross_enum_types(self) -> None:
        self.assertIs(
            rg_types.coerce_enum(rg.RedGreenPhase.RED, rg.RedGreenPhase, "p"),
            rg.RedGreenPhase.RED)
        self.assertIs(rg_types.coerce_enum("green", rg.RedGreenPhase, "p"),
                      rg.RedGreenPhase.GREEN)
        for bad in ("yellow", 123, None, rg.FailureKind.TIMEOUT):
            with self.subTest(bad=bad):
                with self.assertRaises(FormalGateError) as ctx:
                    rg_types.coerce_enum(bad, rg.RedGreenStatus, "status")
                self.assertTrue(ctx.exception.remediation)

    def test_validate_commit_sha(self) -> None:
        self.assertIsNone(rg.validate_commit_sha(None))
        self.assertEqual(rg.validate_commit_sha(_SHA_A), _SHA_A)
        bad_values = (
            "",
            "abc1234",
            _SHA_A.upper(),
            _SHA_A + "\n",
            f" {_SHA_A}",
            _SHA_A[:-1] + "g",
            _SHA_A + "0",
            "a" * 64,
            123,
            True,
        )
        for bad in bad_values:
            with self.subTest(bad=bad):
                with self.assertRaises(FormalGateError) as ctx:
                    rg.validate_commit_sha(bad)  # type: ignore[arg-type]
                self.assertIn("40 lowercase", str(ctx.exception))
                self.assertTrue(ctx.exception.remediation)

    def test_validate_timeout_duration_and_overflow(self) -> None:
        self.assertEqual(rg.validate_timeout_sec(5), 5.0)
        self.assertEqual(rg.validate_timeout_sec(0.25), 0.25)
        for bad in (True, False, 0, -1, float("nan"), float("inf"),
                    float("-inf"), 10**309, "10", None):
            with self.subTest(timeout=bad):
                with self.assertRaises(FormalGateError):
                    rg.validate_timeout_sec(bad)  # type: ignore[arg-type]

        self.assertEqual(rg_types.validate_duration_sec(0), 0.0)
        self.assertEqual(rg_types.validate_duration_sec(1.5), 1.5)
        for bad in (True, -0.1, float("nan"), float("inf"), 10**309, "0"):
            with self.subTest(duration=bad):
                with self.assertRaises(FormalGateError):
                    rg_types.validate_duration_sec(bad)

        self.assertEqual(rg.validate_max_excerpt_chars(0), 0)
        self.assertEqual(rg.validate_max_excerpt_chars(100), 100)
        for bad in (True, False, -1, 1.5, "10", None):
            with self.subTest(max_chars=bad):
                with self.assertRaises(FormalGateError):
                    rg.validate_max_excerpt_chars(bad)  # type: ignore[arg-type]

        self.assertEqual(rg_types.validate_int_strict(7, "n"), 7)
        for bad in (True, 1.0, "7", None):
            with self.subTest(integer=bad):
                with self.assertRaises(FormalGateError):
                    rg_types.validate_int_strict(bad, "n")

        self.assertTrue(rg_types.validate_bool_strict(True, "flag"))
        for bad in (1, 0, "true", None):
            with self.subTest(boolean=bad):
                with self.assertRaises(FormalGateError):
                    rg_types.validate_bool_strict(bad, "flag")

    def test_validate_str_seq_surrogates_and_freeze_metadata(self) -> None:
        self.assertEqual(rg_types.validate_str_seq(["a", "测试_🚀_é"], "items"),
                         ("a", "测试_🚀_é"))
        self.assertEqual(
            set(rg_types.validate_str_seq(frozenset({"x", "y"}), "items")),
            {"x", "y"})
        for bad in ("abc", b"abc", bytearray(b"a"), 42, {}):
            with self.subTest(bad=bad):
                with self.assertRaises(FormalGateError):
                    rg_types.validate_str_seq(bad, "items")
        for bad_item in ([1], ["ok", "bad\x00x"], ["\ud800"]):
            with self.subTest(bad_item=bad_item):
                with self.assertRaises(FormalGateError):
                    rg_types.validate_str_seq(bad_item, "items")

        source = {
            "b": "Authorization: Bearer secret123",
            "a": "测试_🚀_é",
            "api_key": "raw_key_value",
        }
        frozen = rg_types.freeze_metadata(source)
        self.assertIsInstance(frozen, MappingProxyType)
        self.assertEqual(list(frozen.keys()), ["a", "api_key", "b"])
        self.assertEqual(frozen["api_key"], "<REDACTED>")
        self.assertNotIn("secret123", frozen["b"])
        source["c"] = "mutated"
        self.assertNotIn("c", frozen)
        with self.assertRaises(TypeError):
            frozen["a"] = "oops"  # type: ignore[index]
        for bad_meta in (None, ["a"], {
                1: "v"
        }, {
                "k": 1
        }, {
                "k\x00": "v"
        }, {
                "k": "v\x00"
        }, {
                "k": "\ud800"
        }):
            with self.subTest(bad_meta=bad_meta):
                with self.assertRaises(FormalGateError):
                    rg_types.freeze_metadata(bad_meta)

    def test_make_bounded_excerpt_sanitizes_redacts_and_caps(self) -> None:
        with self.assertRaises(FormalGateError):
            rg.make_bounded_excerpt(123)  # type: ignore[arg-type]
        self.assertEqual(rg.make_bounded_excerpt("anything", max_chars=0), "")
        self.assertEqual(
            rg.make_bounded_excerpt("a\x00b\ud800 --token=supersecret",
                                    max_chars=200),
            "a\\x00b\ufffd --token=<REDACTED>")
        long_text = "HEAD_测试_🚀 " + ("x" * 300) + " TAIL_token=topsecret"
        clipped = rg.make_bounded_excerpt(long_text, max_chars=80)
        self.assertLessEqual(len(clipped), 80)
        self.assertIn("HEAD_", clipped)
        self.assertIn("... [truncated ", clipped)
        self.assertIn("TAIL_", clipped)
        tiny = rg.make_bounded_excerpt("0123456789abcdef" * 5, max_chars=12)
        self.assertEqual(tiny, "0123456789ab")

    def test_leaf_dto_strict_validation(self) -> None:
        v = rg.FlagViolation(flag="--token=secret",
                             token_index=2,
                             reason="bad --secret=hide",
                             remediation="drop it")
        self.assertNotIn("secret", v.flag)
        self.assertNotIn("hide", v.reason)
        self.assertEqual(rg.FlagViolation.from_dict(v.to_dict()), v)
        bad_dicts = (
            "bad",
            {
                "flag": "--x"
            },
            {
                "flag": "--x",
                "token_index": 0,
                "reason": "r",
                "remediation": "f",
                "extra": 1,
            },
            {
                "flag": "--x",
                "token_index": 0,
                "reason": None,
                "remediation": "f",
            },
            {
                "flag": "--x",
                "token_index": 0,
                "reason": "r",
                "remediation": 123,
            },
            {
                "flag": "   ",
                "token_index": 0,
                "reason": "r",
                "remediation": "f",
            },
            {
                "flag": "--x",
                "token_index": -1,
                "reason": "r",
                "remediation": "f",
            },
        )
        for bad in bad_dicts:
            with self.subTest(bad=bad):
                with self.assertRaises(FormalGateError):
                    rg.FlagViolation.from_dict(bad)  # type: ignore[arg-type]

        prep = rg.PreparedCommand(
            original_argv=["bazel", "test"],
            effective_argv=["bazel", "test"],
            runner_kind="bazel",  # type: ignore[arg-type]
            injected_flags=["--nocache_test_results"],
            test_args_index=1,
            violations=[])
        self.assertTrue(prep.is_clean)
        self.assertIsInstance(prep.original_argv, tuple)
        with self.assertRaises(FormalGateError):
            rg.PreparedCommand(
                original_argv="bazel",  # type: ignore[arg-type]
                effective_argv=("bazel",),
                runner_kind=rg.RunnerKind.BAZEL)
        with self.assertRaises(FormalGateError):
            rg.PreparedCommand(original_argv=("bazel",),
                               effective_argv=("bazel",),
                               runner_kind=rg.RunnerKind.BAZEL,
                               test_args_index=-1)
        with self.assertRaises(FormalGateError):
            rg.PreparedCommand(original_argv=("bazel",),
                               effective_argv=("bazel",),
                               runner_kind=rg.RunnerKind.BAZEL,
                               violations="oops")  # type: ignore[arg-type]
        with self.assertRaises(FormalGateError):
            rg.PreparedCommand(original_argv=("bazel",),
                               effective_argv=("bazel",),
                               runner_kind=rg.RunnerKind.BAZEL,
                               violations=("bad",))  # type: ignore[arg-type]

        cls = rg.FailureClassification(
            kind=rg.FailureKind.ASSERTION_FAILURE,
            is_valid_red=True,
            returncode=1,
            timed_out=False,
            runner_kind=rg.RunnerKind.PYTEST,
            matched_rule="assertion_error",
            evidence_lines=("AssertionError: bearer rawtok",),
            summary="failed")
        self.assertEqual(cls.to_dict()["kind"], "assertion_failure")
        self.assertNotIn("rawtok", cls.evidence_lines[0])
        with self.assertRaises(FormalGateError):
            rg.FailureClassification(
                kind=rg.FailureKind.PASSED,
                is_valid_red=False,
                returncode=0,
                timed_out=False,
                runner_kind=rg.RunnerKind.PYTEST,
                matched_rule="ok",
                evidence_lines="fail")  # type: ignore[arg-type]


class RedGreenVerdictCodecTest(unittest.TestCase):
    """Tests deep-freezing, soundness invariants, and strict RFC 8259 JSON."""

    def test_round_trip_immutability_and_redaction(self) -> None:
        v = _sample_red(
            original_argv=["bazel", "test", "--token=rawtok", "//pkg:t"],
            effective_argv=["bazel", "test", "--token=rawtok", "//pkg:t"],
            evidence_lines=["AssertionError: --api-key=secret_line"],
            metadata={
                "k": "v",
                "auth_token": "hidden_meta"
            })
        self.assertIsInstance(v.original_argv, tuple)
        self.assertIsInstance(v.effective_argv, tuple)
        self.assertIsInstance(v.injected_flags, tuple)
        self.assertIsInstance(v.rejected_flags, frozenset)
        self.assertIsInstance(v.evidence_lines, tuple)
        self.assertIsInstance(v.metadata, MappingProxyType)
        self.assertIn("--token=<REDACTED>", v.original_argv)
        self.assertNotIn("secret_line", v.evidence_lines[0])
        self.assertEqual(v.metadata["auth_token"], "<REDACTED>")
        raw_json = v.to_json(indent=2)
        self.assertNotIn("rawtok", raw_json)
        self.assertNotIn("mytok", raw_json)
        raw_json.encode("utf-8", errors="strict")
        self.assertEqual(rg.RedGreenVerdict.from_json(raw_json), v)
        with self.assertRaises(TypeError):
            v.metadata["new"] = "nope"  # type: ignore[index]

        summary = v.to_summary_dict()
        self.assertNotIn("stdout_excerpt", summary)
        self.assertNotIn("stderr_excerpt", summary)
        self.assertEqual(summary["duration_sec"], 1.234568)
        self.assertEqual(summary["violation_count"], 0)
        self.assertEqual(summary["commit_sha"], _SHA_A)

    def test_cross_phase_and_evidence_soundness_rejected(self) -> None:
        bad_overrides: tuple[dict[str, object], ...] = (
            dict(passed=False),
            dict(status=rg.RedGreenStatus.GREEN_CONFIRMED, passed=False),
            dict(status=rg.RedGreenStatus.GREEN_CONFIRMED, passed=True),
            dict(status=rg.RedGreenStatus.UNEXPECTED_FAIL, passed=False),
            dict(returncode=0),
            dict(returncode=None),
            dict(timed_out=True),
            dict(failure_kind=rg.FailureKind.PASSED),
            dict(rejected_flags=frozenset({"--retry=1"})),
            dict(original_argv=()),
            dict(original_argv=("bazel", "")),
            dict(original_argv="bazel"),
            dict(effective_argv=()),
            dict(effective_argv="bazel"),
            dict(schema_version=2),
            dict(violations="oops"),
            dict(violations=("not-a-violation",)),
            dict(status=rg.RedGreenStatus.UNEXPECTED_PASS,
                 passed=False,
                 returncode=1,
                 failure_kind=rg.FailureKind.PASSED),
            dict(status=rg.RedGreenStatus.TIMEOUT,
                 passed=False,
                 timed_out=False,
                 failure_kind=rg.FailureKind.TIMEOUT),
            dict(status=rg.RedGreenStatus.COLLECTION_ERROR,
                 passed=False,
                 failure_kind=rg.FailureKind.PASSED),
            dict(status=rg.RedGreenStatus.INFRA_CRASH,
                 passed=False,
                 failure_kind=rg.FailureKind.PASSED),
            dict(status=rg.RedGreenStatus.FLAKE_FLAG_REJECTED,
                 passed=False,
                 returncode=None,
                 failure_kind=None,
                 violations=(),
                 rejected_flags=frozenset()),
        )
        for ov in bad_overrides:
            with self.subTest(override=ov):
                with self.assertRaises(FormalGateError):
                    _sample_red(**ov)

        for ov in (
                dict(passed=False),
                dict(status=rg.RedGreenStatus.RED_CONFIRMED, passed=False),
                dict(status=rg.RedGreenStatus.UNEXPECTED_PASS, passed=False),
                dict(returncode=1),
                dict(status=rg.RedGreenStatus.UNEXPECTED_FAIL,
                     passed=False,
                     returncode=0,
                     failure_kind=rg.FailureKind.ASSERTION_FAILURE),
        ):
            with self.subTest(green_override=ov):
                with self.assertRaises(FormalGateError):
                    _sample_green(**ov)

    def test_strict_rfc8259_json_decoding_rejects_duplicates_and_nan(
        self,) -> None:
        base_d = _sample_red().to_dict()
        bad_payloads = (
            "bad",
            {
                "phase": "red"
            },
            dict(base_d, extra_key="nope"),
            dict(base_d, violations="oops"),
            dict(base_d, metadata=None),
            dict(base_d, summary=123),
        )
        for bad in bad_payloads:
            with self.subTest(payload=type(bad).__name__):
                with self.assertRaises(FormalGateError):
                    rg.RedGreenVerdict.from_dict(bad)  # type: ignore[arg-type]

        dup_json = (
            '{"phase":"red","status":"unexpected_pass","passed":false,'
            '"status":"red_confirmed","passed":true,"runner_kind":"pytest",'
            '"original_argv":["pytest"],"effective_argv":["pytest"]}')
        nan_json = ('{"phase":"red","status":"red_confirmed","passed":true,'
                    '"runner_kind":"pytest","original_argv":["pytest"],'
                    '"effective_argv":["pytest"],"duration_sec":NaN}')
        deep_json = '{"a":' + '[' * 1500 + ']' * 1500 + '}'
        huge_int_json = '{"duration_sec":' + '9' * 5000 + '}'
        surrogate_json = json.dumps(dict(base_d,
                                         summary="placeholder")).replace(
                                             "placeholder", r"\ud800")
        for raw in (123, "{not json", "[1, 2]", dup_json, nan_json, deep_json,
                    huge_int_json, surrogate_json, "\ud800"):
            with self.subTest(raw=repr(raw)[:40]):
                with self.assertRaises(FormalGateError):
                    rg.RedGreenVerdict.from_json(raw)  # type: ignore[arg-type]

        flake_v = rg.RedGreenVerdict(
            phase=rg.RedGreenPhase.RED,
            status=rg.RedGreenStatus.FLAKE_FLAG_REJECTED,
            passed=False,
            runner_kind=rg.RunnerKind.BAZEL,
            original_argv=("bazel", "test", "--flaky_test_attempts=2"),
            effective_argv=("bazel", "test", "--flaky_test_attempts=2"),
            rejected_flags=frozenset({"--flaky_test_attempts=2", "--retry=1"}),
            violations=(rg.FlagViolation("--flaky_test_attempts=2", 2, "bad",
                                         "rm"),))
        serialized = flake_v.to_dict()
        self.assertIsNone(serialized["failure_kind"])
        self.assertIsNone(flake_v.to_summary_dict()["failure_kind"])
        self.assertEqual(rg.RedGreenVerdict.from_dict(serialized), flake_v)

    def test_pair_verdict_codec_and_validation(self) -> None:
        r = _sample_red()
        g = _sample_green()
        pair = rg.RedGreenPairVerdict.from_verdicts(r, g, metadata={"k": "v"})
        self.assertTrue(pair.passed)
        self.assertEqual(pair.commit_sha, _SHA_B)
        self.assertEqual(rg.RedGreenPairVerdict.from_json(pair.to_json()), pair)
        self.assertEqual(pair.to_summary_dict()["green"]["phase"], "green")

        pair_only_red = rg.RedGreenPairVerdict.from_verdicts(r, None)
        self.assertFalse(pair_only_red.passed)
        self.assertEqual(pair_only_red.commit_sha, _SHA_A)
        self.assertIsNone(pair_only_red.to_dict()["green"])
        self.assertIsNone(pair_only_red.to_summary_dict()["green"])
        self.assertEqual(
            rg.RedGreenPairVerdict.from_dict(pair_only_red.to_dict()),
            pair_only_red)

        pair_ov = rg.RedGreenPairVerdict.from_verdicts(r, g, commit_sha=_SHA_A)
        self.assertEqual(pair_ov.commit_sha, _SHA_A)

        with self.assertRaises(FormalGateError):
            rg.RedGreenPairVerdict.from_verdicts(
                r, "not-a-verdict")  # type: ignore[arg-type]
        with self.assertRaises(FormalGateError):
            rg.RedGreenPairVerdict.from_verdicts(
                "bad")  # type: ignore[arg-type]
        with self.assertRaises(FormalGateError):
            rg.RedGreenPairVerdict(red=g, green=g, passed=True)
        with self.assertRaises(FormalGateError):
            rg.RedGreenPairVerdict(red=r, green=r, passed=True)
        with self.assertRaises(FormalGateError):
            rg.RedGreenPairVerdict(red=r, green=g, passed=False)
        with self.assertRaises(FormalGateError):
            rg.RedGreenPairVerdict(red=r,
                                   green=g,
                                   passed=True,
                                   schema_version=9)
        pair_d = pair.to_dict()
        for bad in ("bad", {
                "red": r.to_dict()
        }, dict(pair_d, extra=1), dict(pair_d, metadata=None)):
            with self.subTest(bad=bad):
                with self.assertRaises(FormalGateError):
                    rg.RedGreenPairVerdict.from_dict(
                        bad)  # type: ignore[arg-type]
        with self.assertRaises(FormalGateError):
            rg.RedGreenPairVerdict.from_json("{bad")


class RedGreenArgvAndNocacheTest(unittest.TestCase):
    """Covers argv validation, runner detection, wrappers, and `--nocache`."""

    def test_validate_argv_tokens_errors(self) -> None:
        for bad in ("pytest tests/", b"pytest", bytearray(b"x"), 123, [],
                    ["pytest", 5], ["pytest", True], ["pytest", "a\x00b"],
                    ["pytest", "\ud800"], ["pytest", ""], ["   ", "test"]):
            with self.subTest(bad=bad):
                with self.assertRaises(FormalGateError) as ctx:
                    rg.validate_argv_tokens(bad)  # type: ignore[arg-type]
                self.assertTrue(ctx.exception.remediation)
        self.assertEqual(rg.validate_argv_tokens(["pytest", "测试_🚀_é.py"]),
                         ("pytest", "测试_🚀_é.py"))

    def test_runner_detection_and_env_edge_cases(self) -> None:
        self.assertEqual(rg_argv.exe_stem(r"C:\tools\bazel.EXE"), "bazel")
        self.assertEqual(rg_argv.exe_stem(".exe"), ".exe")
        self.assertEqual(
            rg_argv.extract_env_split_strings(
                ("env", "-uSECRET", "-C/Src", "pytest")), ())
        self.assertEqual(
            rg_argv.extract_env_split_strings(
                ("env", "-i", "--unset=FOO", "-S", "pytest --reruns=2")),
            ((4, "pytest --reruns=2"),))
        self.assertEqual(
            rg_argv.extract_env_split_strings(
                ("env", "--split-string", "pytest t.py")),
            ((2, "pytest t.py"),))
        self.assertEqual(rg_argv.skip_env_wrapper(()), 0)
        self.assertIsNone(rg_argv.find_shell_payload(("bash",), 1))
        cases = (
            (["bazel", "test", "//a:b"], rg.RunnerKind.BAZEL),
            (["./tools/base/bazel/bazelisk", "test"], rg.RunnerKind.BAZEL),
            (["/google/bin/blaze-for-agents", "test"], rg.RunnerKind.BAZEL),
            (["bazel-9.1", "test"], rg.RunnerKind.BAZEL),
            ([
                "env", "-i", "-u", "FOO", "--unset=BAR", "-C", "/tmp",
                "SKYBUILD=1", "--", "blaze", "test", "//a:b"
            ], rg.RunnerKind.BAZEL),
            (["env", "-u", "pytest"], rg.RunnerKind.GENERIC),
            (["env", "-uSECRET", "pytest", "t.py"], rg.RunnerKind.PYTEST),
            (["env", "-C/Src", "bazel", "test", "//a:b"], rg.RunnerKind.BAZEL),
            (["env", "--unset", "SECRET", "pytest"], rg.RunnerKind.PYTEST),
            (["env", "-", "bazel", "test", "//a:b"], rg.RunnerKind.BAZEL),
            (["env", "-x", "pytest"], rg.RunnerKind.GENERIC),
            (["env", "--split-string"], rg.RunnerKind.GENERIC),
            (["env", "ONLY=1"], rg.RunnerKind.GENERIC),
            (["env", "-S", "pytest t.py"], rg.RunnerKind.GENERIC),
            (["env", "-iS", "pytest t.py"], rg.RunnerKind.GENERIC),
            (["pytest", "tests/"], rg.RunnerKind.PYTEST),
            (["py.test", "tests/"], rg.RunnerKind.PYTEST),
            (["python3.13", "-m", "pytest", "tests/"], rg.RunnerKind.PYTEST),
            (["python", "-u", "-m", "unittest",
              "t.py"], rg.RunnerKind.UNITTEST),
            (["python3", "-m", "http.server"], rg.RunnerKind.GENERIC),
            (["vitest", "run"], rg.RunnerKind.VITEST),
            (["jest", "foo.test.ts"], rg.RunnerKind.JEST),
            (["npx", "vitest", "run"], rg.RunnerKind.VITEST),
            (["pnpm", "jest"], rg.RunnerKind.JEST),
            (["npx", "tsc"], rg.RunnerKind.GENERIC),
            (["cargo", "test"], rg.RunnerKind.CARGO),
            (["cargo", "nextest", "run"], rg.RunnerKind.CARGO),
            (["go", "test", "./..."], rg.RunnerKind.GO_TEST),
            (["./gradlew", "test"], rg.RunnerKind.GRADLE),
            (["mvn", "test"], rg.RunnerKind.MAVEN),
            (["bash", "-lc", "pytest"], rg.RunnerKind.SHELL),
            (["bash", "-c", "--", "pytest"], rg.RunnerKind.SHELL),
            (["bash", "-c", "-o", "pipefail", "pytest"], rg.RunnerKind.SHELL),
            (["bash", "--norc", "+e", "-c", "pytest"], rg.RunnerKind.SHELL),
            (["cmd.exe", "/d", "/s", "/c", "pytest"], rg.RunnerKind.SHELL),
            (["bash", "--version"], rg.RunnerKind.GENERIC),
            (["./my_gtest_bin"], rg.RunnerKind.GENERIC),
        )
        for argv, expected in cases:
            with self.subTest(argv=argv):
                self.assertIs(rg.detect_runner_kind(argv), expected)

    def test_nocache_injection_precedence_and_idempotency(self) -> None:
        eff, added = rg.inject_nocache_test_results(
            ["bazel", "test", "//pkg:测试_🚀_é", "--", "--gtest_filter=*"])
        self.assertTrue(added)
        self.assertEqual(eff,
                         ("bazel", "test", "//pkg:测试_🚀_é",
                          "--nocache_test_results", "--", "--gtest_filter=*"))
        self.assertLess(eff.index("--nocache_test_results"), eff.index("--"))
        eff2, added2 = rg.inject_nocache_test_results(eff)
        self.assertFalse(added2)
        self.assertEqual(eff2, eff)

        # Boolean `--write_command_log` startup option MUST NOT skip `test`.
        wcl, added_wcl = rg.inject_nocache_test_results(
            ["bazel", "--write_command_log", "test", "//pkg:t"])
        self.assertTrue(added_wcl)
        self.assertEqual(wcl[-1], "--nocache_test_results")

        # Value-taking startup options & `env` wrapper.
        eff_s, added_s = rg.inject_nocache_test_results([
            "env", "SKYBUILD=1", "blaze", "--output_base", "/tmp/b", "--batch",
            "--blazerc=/tmp/rc", "coverage", "//pkg:t"
        ])
        self.assertTrue(added_s)
        self.assertEqual(eff_s[-1], "--nocache_test_results")

        # Trailing `--config=ci` overrides earlier `--nocache_test_results`.
        cfg_eff, cfg_added = rg.inject_nocache_test_results([
            "bazel", "test", "--nocache_test_results", "--config=ci", "//pkg:t"
        ])
        self.assertTrue(cfg_added)
        self.assertGreater(len(cfg_eff) - 1, cfg_eff.index("--config=ci"))
        self.assertFalse(rg.inject_nocache_test_results(cfg_eff)[1])

        # Trailing `--cache_test_results=yes` resets earlier `--nocache`.
        _, reset_added = rg.inject_nocache_test_results([
            "bazel", "test", "--nocache_test_results",
            "--cache_test_results=yes", "//pkg:t"
        ])
        self.assertTrue(reset_added)

        # Two-arg `--nocache_test_results` after `--` does NOT satisfy cache.
        eff_after, added_after = rg.inject_nocache_test_results(
            ["bazel", "test", "//pkg:t", "--", "--nocache_test_results"])
        self.assertTrue(added_after)
        self.assertEqual(eff_after.count("--nocache_test_results"), 2)
        self.assertLess(eff_after.index("--nocache_test_results"),
                        eff_after.index("--"))

        # Value-taking Bazel flags like `--test_arg <val>` are skipped properly.
        ta_nc, ta_nc_added = rg.inject_nocache_test_results([
            "bazel", "test", "--test_arg", "--nocache_test_results", "//pkg:t"
        ])
        self.assertTrue(ta_nc_added)
        self.assertEqual(
            ta_nc, ("bazel", "test", "--test_arg", "--nocache_test_results",
                    "//pkg:t", "--nocache_test_results"))
        ta_sep, ta_sep_added = rg.inject_nocache_test_results(
            ["bazel", "test", "--test_arg", "--", "//pkg:t"])
        self.assertTrue(ta_sep_added)
        self.assertEqual(ta_sep, ("bazel", "test", "--test_arg", "--",
                                  "//pkg:t", "--nocache_test_results"))
        ta_real_sep, ta_real_added = rg.inject_nocache_test_results(
            ["bazel", "test", "--test_arg", "--", "//pkg:t", "--", "-v"])
        self.assertTrue(ta_real_added)
        self.assertEqual(ta_real_sep,
                         ("bazel", "test", "--test_arg", "--", "//pkg:t",
                          "--nocache_test_results", "--", "-v"))
        ta_cache_val, ta_cache_added = rg.inject_nocache_test_results([
            "bazel", "test", "--nocache_test_results", "--test_arg",
            "--cache_test_results=yes", "//pkg:t"
        ])
        self.assertFalse(ta_cache_added)
        self.assertEqual(ta_cache_val[-1], "//pkg:t")

        already_cases = (
            ["bazel", "test", "--nocache_test_results", "//pkg:t"],
            ["bazel", "test", "--nocache_test_results=true", "//pkg:t"],
            ["bazel", "test", "--nocache_test_results=1", "//pkg:t"],
            ["bazel", "test", "--nocache_test_results=yes", "//pkg:t"],
            ["bazel", "test", "--nocache_test_results", "true", "//pkg:t"],
            [
                "bazel", "test", "--config=ci", "--nocache_test_results",
                "//pkg:t"
            ],
            ["bazel", "test", "--cache_test_results=no", "//pkg:t"],
            ["bazel", "test", "--cache_test_results=false", "//pkg:t"],
            ["bazel", "test", "--cache_test_results", "no", "//pkg:t"],
        )
        for cmd in already_cases:
            with self.subTest(cmd=cmd):
                got, inj = rg.inject_nocache_test_results(cmd)
                self.assertFalse(inj)
                self.assertEqual(got, tuple(cmd))

        for cmd in (["bazel", "build", "//pkg:t"], ["bazel", "--", "//pkg:t"],
                    ["bazel", "--batch"], ["pytest", "tests/"]):
            with self.subTest(untouched=cmd):
                got, inj = rg.inject_nocache_test_results(cmd)
                self.assertFalse(inj)
                self.assertEqual(got, tuple(cmd))


class RedGreenFlakeFlagRejectionTest(unittest.TestCase):
    """Covers anti-flake flag rejection across direct and wrapped commands."""

    def test_rejects_bazel_runner_and_wrapper_flags(self) -> None:
        bad_cmds = (
            ["bazel", "test", "--flaky_test_attempts=3", "//a:b"],
            ["bazel", "test", "--flaky_test_attempts", "3", "//a:b"],
            ["bazel", "test", "--flaky_test_attempts", "--test_output=all"],
            ["bazel", "test", "--runs_per_test_detects_flakes", "//a:b"],
            ["bazel", "test", "--runs_per_test_detects_flakes=true", "//a:b"],
            ["bazel", "test", "--runs_per_test_detects_flakes=1", "//a:b"],
            ["bazel", "test", "--runs_per_test_detects_flakes", "yes", "//a:b"],
            ["bazel", "test", "--runs_per_test", "//a:b"],
            ["bazel", "test", "--runs_per_test"],
            ["bazel", "test", "--runs_per_test="],
            ["bazel", "test", "--runs_per_test=0", "//a:b"],
            ["bazel", "test", "--runs_per_test=-2", "//a:b"],
            ["bazel", "test", "--runs_per_test=abc", "//a:b"],
            ["bazel", "test", "--runs_per_test=@3", "//a:b"],
            ["bazel", "test", "--runs_per_test=foo@", "//a:b"],
            ["bazel", "test", "--runs_per_test=foo@5", "//a:b"],
            ["bazel", "test", "--runs_per_test=5", "//a:b"],
            ["bazel", "test", "--runs_per_test", "5", "//a:b"],
            ["bazel", "test", "--cache_test_results", "//a:b"],
            ["bazel", "test", "--cache_test_results=yes", "//a:b"],
            ["bazel", "test", "--cache_test_results=auto", "//a:b"],
            ["bazel", "test", "--cache_test_results", "yes", "//a:b"],
            ["bazel", "test", "--cache_test_results", "--test_output=errors"],
            ["bazel", "test", "--nocache_test_results=false", "//a:b"],
            ["bazel", "test", "--nocache_test_results=0", "//a:b"],
            ["bazel", "test", "--nocache_test_results=no", "//a:b"],
            ["bazel", "test", "--nocache_test_results=auto", "//a:b"],
            ["bazel", "test", "--nocache_test_results=bogus", "//a:b"],
            ["bazel", "test", "--nocache_test_results", "false", "//a:b"],
            ["bazel", "test", "--nocache_test_results", "0", "//a:b"],
            ["bazel", "test", "--nocache_test_results", "no", "//a:b"],
            ["bazel", "test", "--test_filter=", "//a:b"],
            ["bazel", "test", "--test_filter", "   ", "//a:b"],
            ["bazel", "test", "--test_filter", "//a:b\nx"],
            ["bazel", "test", "--test_filter"],
            ["bazel", "test", "--test_filter", "--", "//a:b"],
            ["bazel", "test", "--test_filter", "--nocache_test_results"],
            ["bazel", "test", "--test_filter=-*", "//a:b"],
            ["bazel", "test", "--test_filter", "-*", "//a:b"],
            ["bazel", "test", "--test_filter=-.*", "//a:b"],
            ["bazel", "test", "--test_filter=*-*", "//a:b"],
            ["bazel", "test", "--test_filter=-*:Foo", "//a:b"],
            ["bazel", "test", "--test_filter=Foo.*:-*.*", "//a:b"],
            ["bazel", "test", "--test_filter=^$", "//a:b"],
            ["bazel", "test", "//a:b", "--", "--gtest_filter=-*"],
            ["bazel", "test", "//a:b", "--", "--gtest_filter=*-*"],
            ["bazel", "test", "--test_arg=--reruns=2", "//a:b"],
            ["bazel", "test", "--test_arg", "--retry=3", "//a:b"],
            [
                "bazel", "test", "--test_arg=--gtest_filter", "--test_arg=-*",
                "//a:b"
            ],
            [
                "bazel", "test", "--test_arg=--gtest_filter", "--test_arg=",
                "--test_arg=Foo.*", "//a:b"
            ],
            ["bazel", "test", "--test_arg=--reruns", "--test_arg=2", "//a:b"],
            ["bazel", "test", "//a:b", "--", "--reruns", "2"],
            ["bazel", "test", "//a:b", "--", "--flake-finder"],
            ["pytest", "--reruns=2", "t.py"],
            ["pytest", "--reruns", "3", "t.py"],
            ["pytest", "--flake-finder", "t.py"],
            ["pytest", "--reruns-delay=1", "t.py"],
            ["pytest", "--only-rerun=OSError", "t.py"],
            ["vitest", "run", "--retry=2"],
            ["vitest", "run", "--retry", "2"],
            ["cargo", "nextest", "run", "--retries=2"],
            ["mvn", "test", "-Dsurefire.rerunFailingTestsCount=2"],
            ["go", "test", "-count=0", "./..."],
            ["go", "test", "-count", "0", "./..."],
            ["go", "test", "--count=0", "./..."],
            ["go", "test", "--count", "0", "./..."],
            # env ... -- wrappers must NOT trigger the runner `--` separator!
            ["env", "--", "bazel", "test", "--flaky_test_attempts=3", "//a:b"],
            ["env", "--", "go", "test", "-count=0", "./..."],
            ["env", "-S", "bazel test --flaky_test_attempts=3 //a:b"],
            ["env", "--split-string=pytest --reruns=2 t.py"],
            ["env", "-iS", "pytest --reruns=2 t.py"],
            ["env", "-Spytest --reruns=2 t.py"],
            ["env", "-u", "FOO", "env", "-S", "pytest --reruns=2 t.py"],
            ["env", "-S", "bash -c", "pytest --reruns=2 t.py"],
            ["env", "-S", "go test", "-count=0", "./..."],
            # Multi-line / nested / unbalanced-quote shell wrappers.
            ["bash", "-c", "bazel test --flaky_test_attempts=2 //a:b"],
            ["bash", "-c", "go test 2>&1 -count=0 ./..."],
            ["bash", "-c", "echo a &>/dev/null && pytest --reruns=2 t.py"],
            ["bash", "-c", "echo a <&0 ; go test -count=0 ./..."],
            ["bash", "-c", "echo a |& pytest --reruns=2 t.py"],
            ["bash", "-c", "go test 2>&1 -count=0 'unbalanced"],
            [
                "bash", "-c",
                "echo -- hi\nbazel test --flaky_test_attempts=3 //a:b"
            ],
            ["bash", "-c", "echo hi\ngo test -count=0 ./..."],
            ["bash", "-c", "--", "pytest --reruns=3 tests/"],
            ["bash", "-c", "-o", "pipefail", "pytest --reruns=3 tests/"],
            ["bash", "-c", "sh -c 'pytest --reruns=3 tests/'"],
            ["bash", "-c", "echo a && (pytest --reruns=2 tests/)"],
            [
                "bash", "-c",
                "bazel test --test_filter=Foo#bar --flaky_test_attempts=2 //a:b"
            ],
            ["sh", "-c", "echo hi && pytest --reruns=2 tests/"],
            ["bash", "-c", "pytest --flake-finder;echo 'unbalanced"],
            ["bash", "-c", "pytest --reruns=3 'unbalanced"],
            ["bash", "-c", "bazel test --test_filter '' //a:b"],
            ["bash", "-c", "CGO_ENABLED=0 go test -count=0 ./..."],
            ["cmd.exe", "/c", "bazel test --nocache_test_results=false //a:b"],
        )
        for cmd in bad_cmds:
            with self.subTest(cmd=cmd):
                vios = rg.find_flake_masking_flags(cmd)
                self.assertGreater(len(vios), 0)
                with self.assertRaises(FormalGateError) as ctx:
                    rg.validate_and_prepare_command(cmd)
                self.assertTrue(ctx.exception.remediation)

    def test_wrapped_shell_nesting_depth_and_bazel_nocache_gate(self) -> None:
        cmd: list[str] = ["pytest", "t.py"]
        for _ in range(rg.MAX_SHELL_WRAP_DEPTH + 1):
            cmd = ["sh", "-c", shlex.join(cmd)]
        vios = rg.find_flake_masking_flags(cmd)
        self.assertEqual(len(vios), 1)
        self.assertIn("depth", vios[0].reason)

        # Shell/env -S wrapped `bazel test` missing `--nocache_test_results` is
        # rejected when `inject_nocache=True` and allowed when explicit.
        with self.assertRaises(FormalGateError):
            rg.validate_and_prepare_command(
                ["bash", "-c", "bazel test //pkg:t"])
        with self.assertRaises(FormalGateError):
            rg.validate_and_prepare_command([
                "bash", "-c",
                "bazel test --nocache_test_results --config=ci //pkg:t"
            ])
        ok_wrapped = rg.validate_and_prepare_command(
            ["bash", "-c", "bazel test --nocache_test_results //pkg:t"])
        self.assertTrue(ok_wrapped.is_clean)
        ok_redir = rg.validate_and_prepare_command(
            ["bash", "-c", "bazel test 2>&1 --nocache_test_results //pkg:t"])
        self.assertTrue(ok_redir.is_clean)
        with self.assertRaises(FormalGateError):
            rg.validate_and_prepare_command([
                "bash", "-c",
                "bazel test --test_arg --nocache_test_results //pkg:t"
            ])
        with self.assertRaises(FormalGateError):
            rg.validate_and_prepare_command(
                ["env", "-S", "bazel", "test", "//pkg:t"])
        ok_env_split = rg.validate_and_prepare_command(
            ["env", "-S", "bazel", "test", "--nocache_test_results", "//pkg:t"])
        self.assertTrue(ok_env_split.is_clean)
        ok_build = rg.validate_and_prepare_command(
            ["bash", "-c", "bazel build //pkg:t"])
        self.assertTrue(ok_build.is_clean)
        ok_opt_out = rg.validate_and_prepare_command(
            ["bash", "-c", "bazel test //pkg:t"], inject_nocache=False)
        self.assertTrue(ok_opt_out.is_clean)

        # `test_args_index` skips leading `env --` separator and `--test_arg --`.
        prep_env = rg.validate_and_prepare_command(
            ["env", "--", "bazel", "test", "//pkg:t"])
        self.assertIsNone(prep_env.test_args_index)
        prep_env_sep = rg.validate_and_prepare_command(
            ["env", "--", "bazel", "test", "//pkg:t", "--", "-v"])
        self.assertEqual(prep_env_sep.test_args_index, 6)
        prep_ta_sep = rg.validate_and_prepare_command(
            ["bazel", "test", "--test_arg", "--", "//pkg:t"])
        self.assertIsNone(prep_ta_sep.test_args_index)
        prep_ta_real = rg.validate_and_prepare_command(
            ["bazel", "test", "--test_arg", "--", "//pkg:t", "--", "-v"])
        self.assertEqual(prep_ta_real.test_args_index, 6)

    def test_allows_safe_flags_and_explicit_stress_mode(self) -> None:
        safe_cmds = (
            ["bazel", "test", "--nocache_test_results", "//pkg:测试_🚀_é"],
            ["bazel", "test", "--nocache_test_results=true", "//pkg:t"],
            ["bazel", "test", "--nocache_test_results", "true", "//pkg:t"],
            ["bazel", "test", "--cache_test_results=no", "//pkg:t"],
            ["bazel", "test", "--cache_test_results", "false", "//pkg:t"],
            ["bazel", "test", "--runs_per_test=1", "//pkg:t"],
            ["bazel", "test", "--runs_per_test", "1", "//pkg:t"],
            ["bazel", "test", "--runs_per_test=foo@1", "//pkg:t"],
            [
                "bazel", "test", "--runs_per_test_detects_flakes=false",
                "//pkg:t"
            ],
            [
                "bazel", "test", "--runs_per_test_detects_flakes", "false",
                "//pkg:t"
            ],
            ["bazel", "test", "--test_filter=Suite.测试_🚀_é*", "//pkg:t"],
            ["bazel", "test", "--test_filter=Suite-", "//pkg:t"],
            ["bazel", "test", "--test_filter", "-Suite.Slow", "//pkg:t"],
            [
                "bazel", "test", "--test_arg=--gtest_filter",
                "--test_arg=FooTest.*", "//pkg:t"
            ],
            ["bazel", "test", "--test_arg=-vv", "//pkg:t"],
            ["bazel", "test", "--test_arg=", "//pkg:t"],
            ["bazel", "test", "--test_arg"],
            ["mvn", "test", "-Dsurefire.rerunFailingTestsCount=0"],
            ["go", "test", "-count=1", "./..."],
            ["go", "test", "-count", "1", "./..."],
            ["go", "test", "-count"],
            ["bash", "-c", "echo ok ; pytest -k test_foo"],
        )
        for cmd in safe_cmds:
            with self.subTest(cmd=cmd):
                self.assertEqual(rg.find_flake_masking_flags(cmd), ())

        stress = ["bazel", "test", "--runs_per_test=foo@2", "//pkg:t"]
        self.assertEqual(
            rg.find_flake_masking_flags(stress,
                                        allow_stress_runs_per_test=True), ())
        paired = [
            "bazel", "test", "--runs_per_test=5",
            "--runs_per_test_detects_flakes", "//pkg:t"
        ]
        self.assertEqual(
            len(
                rg.find_flake_masking_flags(paired,
                                            allow_stress_runs_per_test=True)),
            2)
        prep_override = rg.validate_and_prepare_command(
            ["./custom_bin", "--gtest_filter=Suite.测试_🚀_é"],
            runner_kind="gtest")  # type: ignore[arg-type]
        self.assertIs(prep_override.runner_kind, rg.RunnerKind.GTEST)
        prep_no_inj = rg.validate_and_prepare_command(
            ["bazel", "test", "//pkg:t"], inject_nocache=False)
        self.assertEqual(prep_no_inj.injected_flags, ())
        prep_noraise = rg.validate_and_prepare_command(
            ["bazel", "test", "--flaky_test_attempts=2", "//pkg:t"],
            reject_flake_flags=False)
        self.assertFalse(prep_noraise.is_clean)
        self.assertEqual(prep_noraise.injected_flags, ())


class RedGreenClassifierTest(unittest.TestCase):
    """Covers `classify_test_failure` across runners, signals, and Unicode."""

    def test_input_validation_errors(self) -> None:
        with self.assertRaises(FormalGateError):
            rg.classify_test_failure(True, "", "")  # type: ignore[arg-type]
        with self.assertRaises(FormalGateError):
            rg.classify_test_failure(1, "", "",
                                     timed_out="yes")  # type: ignore[arg-type]
        with self.assertRaises(FormalGateError):
            rg.classify_test_failure(1, b"x", "")  # type: ignore[arg-type]
        with self.assertRaises(FormalGateError):
            rg.classify_test_failure(1, "", b"x")  # type: ignore[arg-type]

    def test_timeout_zero_exit_flaky_and_cached_cases(self) -> None:
        t1 = rg.classify_test_failure(124, "out\n", "err\n", timed_out=True)
        self.assertIs(t1.kind, rg.FailureKind.TIMEOUT)
        self.assertTrue(t1.timed_out)
        self.assertFalse(t1.is_valid_red)

        for out in ("//pkg:t TIMEOUT in 60.0s\n", "TIMEOUT: //pkg:t\n",
                    "Test timed out after 30s\n"):
            with self.subTest(out=out):
                t2 = rg.classify_test_failure(3, out, "")
                self.assertIs(t2.kind, rg.FailureKind.TIMEOUT)
                self.assertTrue(t2.timed_out)

        # Passing log containing "test timed out" MUST stay PASSED on rc=0.
        self.assertIs(
            rg.classify_test_failure(
                0, "verified message: test timed out\n1 passed\n", "").kind,
            rg.FailureKind.PASSED)
        self.assertIs(
            rg.classify_test_failure(0, "", "").kind, rg.FailureKind.PASSED)

        # Multi-package non-verbose `go test` and multi-crate `cargo test`.
        self.assertIs(
            rg.classify_test_failure(
                0,
                "ok\texample.com/a\t0.01s\n?\texample.com/b\t[no test files]\n",
                "").kind, rg.FailureKind.PASSED)
        self.assertIs(
            rg.classify_test_failure(
                0, "test result: ok. 5 passed; 0 failed\nrunning 0 tests\n",
                "").kind, rg.FailureKind.PASSED)

        # Zero-test rc=0 outputs MUST be rejected as NO_TESTS_FOUND.
        for zero_out in ("Ran 0 tests in 0.000s\n\nOK\n", "collected 0 items\n",
                         "no tests ran in 0.01s\n", "No tests were found\n",
                         "No test files found\n",
                         "[==========] Running 0 tests from 0 test suites.\n",
                         "testing: warning: no tests to run\n",
                         "?   pkg/foo [no test files]\n", "running 0 tests\n"):
            with self.subTest(zero_out=zero_out):
                res = rg.classify_test_failure(0, zero_out, "")
                self.assertIs(res.kind, rg.FailureKind.NO_TESTS_FOUND)

        # Flaky/cached rc=0 outputs fail closed as INFRA_CRASH.
        for bad_rc0 in ("//pkg:t FLAKY, failed in 1 out of 2 in 0.4s\n",
                        "//pkg:t (cached) PASSED in 0.2s\n",
                        "ok\texample.com/a\t(cached)\n"):
            with self.subTest(bad_rc0=bad_rc0):
                res = rg.classify_test_failure(0, bad_rc0, "")
                self.assertIs(res.kind, rg.FailureKind.INFRA_CRASH)

    def test_valid_red_assertion_failures(self) -> None:
        samples = (
            (1, "AssertionError: 测试_🚀_é != expected\n"),
            (1, "java.lang.AssertionError: boom\n"),
            (1, "\x1b[31mE       assert 1 == 2\x1b[0m\n"),
            (1, "FAIL: test_测试_🚀_é (__main__.T)\nFAILED (failures=1)\n"),
            (1, "--- FAIL: Test测试_🚀_é (0.01s)\n"),
            (1, "[  FAILED  ] Suite.Test_测试_🚀_é (2 ms)\n"),
            (1, "expected '测试_🚀_é' to equal 'other'\n"),
            (1, "  × expected 1 to be 2\n"),
            (1, "Expected: 1\nReceived: 2\n"),
            (101, "thread 'tests::测试_🚀_é' panicked at src/lib.rs:9:5:\n"
             "assertion `left == right` failed\n"),
            (1, "thread 't' panicked at 'assertion failed: a == b'\n"),
            (1, "  assertion failed: false\n"),
            (134, "Assertion 'x > 0' failed.\n"),
            (-6, "Assertion 'x > 0' failed.\n"),
            (1, "org.opentest4j.AssertionFailedError: expected <1>\n"),
            (1, "ComparisonFailure: a vs b\n"),
            (1, "=== 1 passed, 1 failed in 0.2s ===\n"),
            (1, "AssertionError: ImportError not raised\n"),
            (1, "AssertionError: SyntaxError not raised\n"),
        )
        for rc, out in samples:
            with self.subTest(rc=rc, out=out[:40]):
                c = rg.classify_test_failure(rc, out, "")
                self.assertIs(c.kind, rg.FailureKind.ASSERTION_FAILURE)
                self.assertTrue(c.is_valid_red)
                self.assertGreater(len(c.evidence_lines), 0)

    def test_opaque_bazel_summary_and_signals_fail_closed(self) -> None:
        # Opaque Bazel FAIL summary line without assertion traceback MUST NOT
        # pass as RED_CONFIRMED (`--test_output=errors` required).
        for label in ("FAIL: //pkg:测试_🚀_é (see /tmp/t.log)\n",
                      "FAIL: @aemu//pkg:broken_test (see /tmp/t.log)\n"):
            with self.subTest(label=label):
                c = rg.classify_test_failure(3,
                                             label,
                                             "",
                                             runner_kind=rg.RunnerKind.BAZEL)
                self.assertIs(c.kind, rg.FailureKind.UNKNOWN_FAILURE)
                self.assertFalse(c.is_valid_red)

        # Fatal OS signals ALWAYS beat prior stdout assertion markers.
        for rc, out in ((-11, "[  FAILED  ] Suite.TestA\n"),
                        (137, "AssertionError: prior\n"),
                        (-9, "AssertionError: prior\n"), (139,
                                                          "FAIL: test_a (T)\n"),
                        (134, "[  FAILED  ] Suite.TestA\n"),
                        (134, "malloc(): corrupted top size\n")):
            with self.subTest(rc=rc, out=out):
                c = rg.classify_test_failure(rc, out, "")
                self.assertIs(c.kind, rg.FailureKind.INFRA_CRASH)
                self.assertFalse(c.is_valid_red)

        # Non-assertion English `ValueError: expected ... to be ...` must fail closed.
        ve = rg.classify_test_failure(
            1, "ValueError: expected path to be absolute\n", "")
        self.assertIs(ve.kind, rg.FailureKind.UNKNOWN_FAILURE)
        self.assertFalse(ve.is_valid_red)

    def test_invalid_non_assertion_errors_rejected(self) -> None:
        cases = (
            (1, "SyntaxError: invalid syntax\n", rg.FailureKind.SYNTAX_ERROR),
            (1, "IndentationError: unexpected indent\n",
             rg.FailureKind.SYNTAX_ERROR),
            (1, "Transform failed with 1 error:\n",
             rg.FailureKind.SYNTAX_ERROR),
            (1, "ImportError: cannot import name 'x'\n",
             rg.FailureKind.IMPORT_ERROR),
            (1, "FAIL: //pkg:t\nModuleNotFoundError: No module named 'foo'\n",
             rg.FailureKind.IMPORT_ERROR),
            (1, "Failed to import test module: foo\n",
             rg.FailureKind.IMPORT_ERROR),
            (1, "Cannot find module './missing'\n",
             rg.FailureKind.IMPORT_ERROR),
            (1, "java.lang.NoClassDefFoundError: com/Foo\n",
             rg.FailureKind.IMPORT_ERROR),
            (1, "ERROR: Target '//pkg:测试_🚀_é' not declared in package 'pkg'\n",
             rg.FailureKind.MISSING_TARGET),
            (1, "ERROR: no such target '//a:b'\n",
             rg.FailureKind.MISSING_TARGET),
            (1, "ERROR: file or directory not found: missing.py\n",
             rg.FailureKind.MISSING_TARGET),
            (1, "error: no test target named `foo`\n",
             rg.FailureKind.MISSING_TARGET),
            (1, "go: pattern ./x matches no packages\n",
             rg.FailureKind.MISSING_TARGET),
            (1, "Build failed\n", rg.FailureKind.BUILD_ERROR),
            (1, "Bazel exited 1\n", rg.FailureKind.BUILD_ERROR),
            (1, "error[E0425]: cannot find value\n",
             rg.FailureKind.BUILD_ERROR),
            (1, "index.ts(1,1): error TS2304: Cannot find name\n",
             rg.FailureKind.BUILD_ERROR),
            (1, "FAIL pkg [build failed]\n", rg.FailureKind.BUILD_ERROR),
            (1, "ERROR collecting tests/测试_🚀_é.py\n",
             rg.FailureKind.COLLECTION_ERROR),
            (1, "Interrupted: 1 error during collection\n",
             rg.FailureKind.COLLECTION_ERROR),
            (1, "=== ERRORS ===\nboom\n", rg.FailureKind.COLLECTION_ERROR),
            (1, "ERRORS\n", rg.FailureKind.COLLECTION_ERROR),
            (1, "=== 1 error in 0.04s ===\n", rg.FailureKind.COLLECTION_ERROR),
            (1, "=== 1 failed, 2 errors in 0.05s ===\n",
             rg.FailureKind.COLLECTION_ERROR),
            (1, "NameError: name 'missing' is not defined\n",
             rg.FailureKind.COLLECTION_ERROR),
            (1, "AttributeError: type object 'Foo' has no attribute 'bar'\n",
             rg.FailureKind.COLLECTION_ERROR),
            (1, "FAILED (errors=1)\n", rg.FailureKind.COLLECTION_ERROR),
            (1, "FAILED (failures=1, errors=1)\n",
             rg.FailureKind.COLLECTION_ERROR),
            (1, "ERROR: t (unittest.loader._FailedTest.t)\n",
             rg.FailureKind.COLLECTION_ERROR),
            (1, "Test suite failed to run\n", rg.FailureKind.COLLECTION_ERROR),
            (1, "org.junit.runners.model.InitializationError\n",
             rg.FailureKind.COLLECTION_ERROR),
            (4, "Bazel exited 4\n", rg.FailureKind.NO_TESTS_FOUND),
            (5, "no tests were found.\n", rg.FailureKind.NO_TESTS_FOUND),
            (8, "Bazel exited 8\n", rg.FailureKind.INFRA_CRASH),
            (1, "INTERNALERROR> crash\n", rg.FailureKind.INFRA_CRASH),
            (1, "Unrecognized option: --bad\n", rg.FailureKind.INFRA_CRASH),
            (1, "OS error executing pytest: [Errno 8] Exec format error\n",
             rg.FailureKind.INFRA_CRASH),
            (1, "Segmentation fault (core dumped)\n",
             rg.FailureKind.INFRA_CRASH),
            (127, "Executable not found: badbin\n", rg.FailureKind.INFRA_CRASH),
            (126, "Permission denied\n", rg.FailureKind.INFRA_CRASH),
            (-11, "boom\n", rg.FailureKind.INFRA_CRASH),
            (139, "crash\n", rg.FailureKind.INFRA_CRASH),
            (1, "opaque message without assertion markers\n",
             rg.FailureKind.UNKNOWN_FAILURE),
        )
        for rc, out, expected in cases:
            with self.subTest(rc=rc, expected=expected.value):
                c = rg.classify_test_failure(rc, out, "")
                self.assertIs(c.kind, expected)
                self.assertFalse(c.is_valid_red)

    def test_runner_specific_bazel_and_pytest_exit_codes(self) -> None:
        self.assertIs(
            rg.classify_test_failure(4, "", "",
                                     runner_kind=rg.RunnerKind.BAZEL).kind,
            rg.FailureKind.NO_TESTS_FOUND)
        self.assertIs(
            rg.classify_test_failure(1,
                                     "compile error",
                                     "",
                                     runner_kind=rg.RunnerKind.BAZEL).kind,
            rg.FailureKind.BUILD_ERROR)
        self.assertIs(
            rg.classify_test_failure(
                1,
                "ERROR: Target '//a:b' not declared in package 'a'",
                "",
                runner_kind=rg.RunnerKind.BAZEL).kind,
            rg.FailureKind.MISSING_TARGET)
        for rc in (2, 8, 32):
            with self.subTest(bazel_rc=rc):
                c = rg.classify_test_failure(rc,
                                             "msg",
                                             "",
                                             runner_kind=rg.RunnerKind.BAZEL)
                self.assertIs(c.kind, rg.FailureKind.INFRA_CRASH)
        self.assertIs(
            rg.classify_test_failure(3,
                                     "AssertionError: x",
                                     "",
                                     runner_kind=rg.RunnerKind.BAZEL).kind,
            rg.FailureKind.ASSERTION_FAILURE)

        self.assertIs(
            rg.classify_test_failure(5,
                                     "",
                                     "",
                                     runner_kind=rg.RunnerKind.PYTEST).kind,
            rg.FailureKind.NO_TESTS_FOUND)
        self.assertIs(
            rg.classify_test_failure(2,
                                     "ImportError: no mod",
                                     "",
                                     runner_kind=rg.RunnerKind.PYTEST).kind,
            rg.FailureKind.IMPORT_ERROR)
        self.assertIs(
            rg.classify_test_failure(2,
                                     "SyntaxError: bad",
                                     "",
                                     runner_kind=rg.RunnerKind.PYTEST).kind,
            rg.FailureKind.SYNTAX_ERROR)
        self.assertIs(
            rg.classify_test_failure(2,
                                     "interrupted",
                                     "",
                                     runner_kind=rg.RunnerKind.PYTEST).kind,
            rg.FailureKind.COLLECTION_ERROR)
        for rc in (3, 4):
            with self.subTest(pytest_rc=rc):
                self.assertIs(
                    rg.classify_test_failure(
                        rc, "err", "", runner_kind=rg.RunnerKind.PYTEST).kind,
                    rg.FailureKind.INFRA_CRASH)

    def test_evidence_line_caps_secret_redaction_and_nul(self) -> None:
        many = "\n".join(
            f"AssertionError: idx={i} bearer secret_{i}" for i in range(15))
        c = rg.classify_test_failure(1, many, "")
        self.assertEqual(len(c.evidence_lines), 8)
        self.assertTrue(all("secret_" not in ln for ln in c.evidence_lines))
        plain = "\n".join(f"line_{i}" for i in range(15))
        c2 = rg.classify_test_failure(1, plain, "")
        self.assertEqual(len(c2.evidence_lines), 8)
        c_nul = rg.classify_test_failure(1, "AssertionError: a\x00b\ud800\n",
                                         "")
        self.assertIn("a\\x00b\ufffd", c_nul.evidence_lines[0])


class RedGreenExecutionTest(unittest.TestCase):
    """Hermetic execution tests using `FakeProcessRunner` per scenario."""

    def test_verify_red_confirmed_with_pgid_and_redaction(self) -> None:
        runner = FakeProcessRunner()
        runner.queue_response(returncode=3,
                              stdout="AssertionError: 测试_🚀_é a\x00b\n"
                              "Authorization: Bearer tok_secret\n",
                              duration_sec=0.42)
        v = rg.verify_red_step(
            ["bazel", "test", "//pkg:测试_🚀_é", "--", "--token=raw_secret"],
            runner=runner,
            cwd=Path("/tmp/测试_🚀_é"),
            env={"FOO": "bar"},
            timeout_sec=15.0,
            commit_sha=_SHA_A,
            metadata={"bug": "b/123"})
        self.assertTrue(v.passed)
        self.assertIs(v.status, rg.RedGreenStatus.RED_CONFIRMED)
        self.assertEqual(v.injected_flags, ("--nocache_test_results",))
        call = runner.calls[0]
        self.assertTrue(call.kill_process_group)
        self.assertFalse(call.check)
        self.assertEqual(call.timeout_sec, 15.0)
        self.assertEqual(call.cwd, "/tmp/测试_🚀_é")
        self.assertIn("--token=raw_secret", call.args)
        self.assertIn("--nocache_test_results", call.args)
        self.assertNotIn("raw_secret", v.to_json())
        self.assertNotIn("tok_secret", v.stdout_excerpt)
        self.assertIn("a\\x00b", v.stdout_excerpt)

    def test_verify_red_failure_statuses(self) -> None:
        cases = (
            (0, "1 passed\n", "", False, ["pytest", "t.py"],
             rg.RedGreenStatus.UNEXPECTED_PASS, ""),
            (1, "", "ModuleNotFoundError: bad\n", False, ["pytest", "t.py"],
             rg.RedGreenStatus.COLLECTION_ERROR, "import_error"),
            (0, "", "Ran 0 tests in 0.00s\n", False,
             ["python3", "-m",
              "unittest"], rg.RedGreenStatus.COLLECTION_ERROR, "target/filter"),
            (1, "mystery failure\n", "", False, ["pytest", "t.py"],
             rg.RedGreenStatus.INFRA_CRASH, "--test_output=errors"),
            (1, "", "Build failed\n", False, ["bazel", "test", "//a:b"],
             rg.RedGreenStatus.INFRA_CRASH, "build/environment"),
            (0, "//pkg:t (cached) PASSED in 0.1s\n", "", False,
             ["bazel", "test", "//pkg:t"
             ], rg.RedGreenStatus.INFRA_CRASH, "--nocache_test_results"),
        )
        for rc, out, err, tout, cmd, exp_status, rem_frag in cases:
            with self.subTest(status=exp_status.value, rem=rem_frag):
                runner = FakeProcessRunner()
                runner.queue_response(returncode=rc,
                                      stdout=out,
                                      stderr=err,
                                      timed_out=tout)
                v = rg.verify_red_step(cmd, runner=runner)
                self.assertFalse(v.passed)
                self.assertIs(v.status, exp_status)
                if rem_frag:
                    self.assertIn(rem_frag, v.remediation)

    def test_verify_red_timeout_and_flake_rejection(self) -> None:
        runner = FakeProcessRunner()
        runner.queue_response(returncode=124, timed_out=True)
        with self.assertRaises(FormalGateError) as ctx:
            rg.verify_red_step(["pytest", "t.py"], runner=runner, strict=True)
        self.assertEqual(ctx.exception.details["status"], "timeout")

        v_fl = rg.verify_red_step(
            ["bazel", "test", "--flaky_test_attempts=3", "//a:b"],
            runner=runner)
        self.assertEqual(len(runner.calls), 1)
        self.assertIs(v_fl.status, rg.RedGreenStatus.FLAKE_FLAG_REJECTED)
        self.assertIn("--flaky_test_attempts=3", v_fl.rejected_flags)
        with self.assertRaises(FormalGateError):
            rg.verify_red_step(
                ["bazel", "test", "--runs_per_test_detects_flakes", "//a:b"],
                runner=None,
                strict=True)

    def test_runner_exception_and_pre_exec_input_validation(self) -> None:
        v_err = rg.verify_red_step(["pytest", "t.py"],
                                   runner=_RaisingRunner(
                                       OSError("exec\x00 --token=secret_err")))
        self.assertIs(v_err.status, rg.RedGreenStatus.INFRA_CRASH)
        self.assertNotIn("secret_err", v_err.stderr_excerpt)
        self.assertEqual(v_err.matched_rule, "runner_exception")

        with self.assertRaises(FormalGateError):
            rg.verify_green_step(["pytest", "t.py"],
                                 runner=_RaisingRunner(SubprocessError("boom")),
                                 strict=True)

        runner = FakeProcessRunner()
        for bad_cwd in (123, "", "   ", "a\x00b", "\ud800", _BadBytesPath()):
            with self.subTest(cwd=bad_cwd):
                with self.assertRaises(FormalGateError):
                    rg.verify_red_step(["pytest", "t.py"],
                                       runner=runner,
                                       cwd=bad_cwd)  # type: ignore[arg-type]
        for bad_env in ("nope", {
                1: "v"
        }, {
                "k": 1
        }, {
                "": "v"
        }, {
                "A=B": "1"
        }, {
                "k\x00": "v"
        }, {
                "k": "v\x00"
        }, {
                "\ud800": "v"
        }, {
                "k": "\ud800"
        }):
            with self.subTest(env=bad_env):
                with self.assertRaises(FormalGateError):
                    rg.verify_red_step(["pytest", "t.py"],
                                       runner=runner,
                                       env=bad_env)  # type: ignore[arg-type]
        with self.assertRaises(FormalGateError) as ctx_nul_val:
            rg.verify_red_step(["pytest", "t.py"],
                               runner=runner,
                               env={"FOO": "secret_val\x00x"})
        self.assertIn("'FOO'", str(ctx_nul_val.exception))
        self.assertIn("value", str(ctx_nul_val.exception))
        self.assertNotIn("secret_val", str(ctx_nul_val.exception))
        self.assertNotIn("env keys", str(ctx_nul_val.exception))
        with self.assertRaises(FormalGateError):
            rg.verify_red_step(["pytest", "t.py"],
                               runner=runner,
                               metadata={1: "bad"})  # type: ignore[dict-item]
        self.assertEqual(runner.calls, [])

    def test_verify_green_step_outcomes(self) -> None:
        runner = FakeProcessRunner()
        runner.queue_response(returncode=0,
                              stdout="5 passed\n",
                              duration_sec=float("nan"))
        g_ok = rg.verify_green_step(["bazel", "test", "//a:b"],
                                    runner=runner,
                                    commit_sha=_SHA_B)
        self.assertTrue(g_ok.passed)
        self.assertIs(g_ok.status, rg.RedGreenStatus.GREEN_CONFIRMED)
        self.assertEqual(g_ok.duration_sec, 0.0)

        runner.queue_response(returncode=1, stdout="AssertionError: bad\n")
        self.assertIs(
            rg.verify_green_step(["pytest", "t.py"], runner=runner).status,
            rg.RedGreenStatus.UNEXPECTED_FAIL)
        runner.queue_response(returncode=1, stdout="mystery\n")
        self.assertIs(
            rg.verify_green_step(["pytest", "t.py"], runner=runner).status,
            rg.RedGreenStatus.UNEXPECTED_FAIL)
        runner.queue_response(returncode=0, stderr="Ran 0 tests in 0.000s\n")
        self.assertIs(
            rg.verify_green_step(["python3", "-m", "unittest"],
                                 runner=runner).status,
            rg.RedGreenStatus.COLLECTION_ERROR)
        runner.queue_response(returncode=1, stderr="Build failed\n")
        self.assertIs(
            rg.verify_green_step(["bazel", "test", "//a:b"],
                                 runner=runner).status,
            rg.RedGreenStatus.INFRA_CRASH)
        runner.queue_response(returncode=124, timed_out=True)
        self.assertIs(
            rg.verify_green_step(["pytest", "t.py"], runner=runner).status,
            rg.RedGreenStatus.TIMEOUT)
        self.assertIs(
            rg.verify_green_step(["vitest", "run", "--retry", "2"],
                                 runner=runner).status,
            rg.RedGreenStatus.FLAKE_FLAG_REJECTED)
        runner.queue_response(returncode=0, stdout="PASSED\n")
        g_stress = rg.verify_green_step(
            ["bazel", "test", "--runs_per_test=5", "//a:b"],
            runner=runner,
            allow_stress_runs_per_test=True)
        self.assertTrue(g_stress.passed)

    def test_verify_red_green_pair_success_and_skips(self) -> None:
        applied: list[str] = []
        runner = FakeProcessRunner()
        runner.queue_response(returncode=1, stdout="AssertionError: bug\n")
        runner.queue_response(returncode=0, stdout="1 passed\n")
        pair = rg.verify_red_green_pair(
            ["pytest", "tests/a_test.py"], ["pytest", "tests/b_test.py"],
            runner=runner,
            red_cwd="/tmp/before",
            green_cwd="/tmp/after",
            red_env={"PHASE": "red"},
            green_env={"PHASE": "green"},
            apply_fix=lambda: applied.append("fixed"),
            red_commit_sha=_SHA_A,
            green_commit_sha=_SHA_B,
            strict=True)
        self.assertTrue(pair.passed)
        self.assertEqual(applied, ["fixed"])
        self.assertEqual(pair.commit_sha, _SHA_B)
        self.assertEqual(runner.calls[0].cwd, "/tmp/before")
        self.assertEqual(runner.calls[1].cwd, "/tmp/after")

        # RED failure skips GREEN and stamps red_commit_sha (NOT unexecuted
        # green_commit_sha!).
        r2 = FakeProcessRunner()
        r2.queue_response(returncode=0, stdout="1 passed\n")
        skipped = rg.verify_red_green_pair(["pytest", "t.py"],
                                           runner=r2,
                                           red_commit_sha=_SHA_A,
                                           green_commit_sha=_SHA_B)
        self.assertFalse(skipped.passed)
        self.assertIsNone(skipped.green)
        self.assertEqual(skipped.commit_sha, _SHA_A)

        r3 = FakeProcessRunner()
        r3.queue_response(returncode=0, stdout="1 passed\n")
        r3.queue_response(returncode=0, stdout="1 passed\n")
        both = rg.verify_red_green_pair(["pytest", "t.py"],
                                        runner=r3,
                                        run_green_on_red_failure=True)
        self.assertFalse(both.passed)
        self.assertIsNotNone(both.green)

    def test_verify_red_green_pair_pre_validation_and_strict(self) -> None:
        called: list[str] = []
        runner = FakeProcessRunner()
        for bad_kwargs in (
                dict(green_argv=[]),
                dict(apply_fix="not-callable"),
                dict(green_commit_sha="short"),
                dict(green_cwd=123),
                dict(green_env={"A=B": "1"}),
        ):
            call_kwargs = dict(bad_kwargs)
            if "apply_fix" not in call_kwargs:
                call_kwargs["apply_fix"] = lambda: called.append("ran")
            with self.subTest(bad=bad_kwargs):
                with self.assertRaises(FormalGateError):
                    rg.verify_red_green_pair(
                        ["pytest", "t.py"], runner=runner,
                        **call_kwargs)  # type: ignore[arg-type]
        self.assertEqual(runner.calls, [])
        self.assertEqual(called, [])

        r_fail_g = FakeProcessRunner()
        r_fail_g.queue_response(returncode=1, stdout="AssertionError: bug\n")
        r_fail_g.queue_response(returncode=1, stdout="AssertionError: still\n")
        with self.assertRaises(FormalGateError) as ctx_g:
            rg.verify_red_green_pair(["pytest", "t.py"],
                                     runner=r_fail_g,
                                     strict=True)
        self.assertIn("GREEN", str(ctx_g.exception))

        r_fail_r = FakeProcessRunner()
        r_fail_r.queue_response(returncode=0, stdout="passed\n")
        with self.assertRaises(FormalGateError) as ctx_r:
            rg.verify_red_green_pair(["pytest", "t.py"],
                                     runner=r_fail_r,
                                     strict=True)
        self.assertIn("RED", str(ctx_r.exception))

    def test_verifier_defaults_frozen_env_and_per_call_overrides(self) -> None:
        default_v = rg.RedGreenVerifier()
        self.assertIsInstance(default_v.runner, SubprocessRunner)
        self.assertIsNone(default_v.env)
        with self.assertRaises(FormalGateError):
            rg.RedGreenVerifier(
                inject_nocache="false")  # type: ignore[arg-type]

        runner = FakeProcessRunner()
        verifier = rg.RedGreenVerifier(runner=runner,
                                       timeout_sec=42.0,
                                       max_excerpt_chars=120,
                                       cwd="/tmp/repo",
                                       env={"K": "V"})
        self.assertIsInstance(verifier.env, MappingProxyType)
        with self.assertRaises(TypeError):
            verifier.env["X"] = "Y"  # type: ignore[index]

        # Verify defaults apply when per-call overrides are omitted.
        runner.queue_response(returncode=1, stdout="AssertionError: d\n")
        self.assertTrue(verifier.verify_red(["pytest", "t.py"]).passed)
        self.assertEqual(runner.calls[-1].cwd, "/tmp/repo")
        self.assertEqual(runner.calls[-1].timeout_sec, 42.0)
        self.assertEqual(runner.calls[-1].env, {"K": "V"})
        runner.queue_response(returncode=0, stdout="ok\n")
        self.assertTrue(verifier.verify_green(["pytest", "t.py"]).passed)
        runner.queue_response(returncode=1, stdout="AssertionError: d\n")
        runner.queue_response(returncode=0, stdout="ok\n")
        self.assertTrue(verifier.verify_pair(["pytest", "t.py"]).passed)

        runner.queue_response(returncode=1,
                              stdout="AssertionError: " + "x" * 100)
        red_v = verifier.verify_red(["pytest", "t.py"],
                                    timeout_sec=7.0,
                                    cwd="/tmp/override",
                                    inject_nocache=False,
                                    max_excerpt_chars=25)
        self.assertTrue(red_v.passed)
        self.assertLessEqual(len(red_v.stdout_excerpt), 25)
        self.assertEqual(runner.calls[-1].timeout_sec, 7.0)
        self.assertEqual(runner.calls[-1].cwd, "/tmp/override")

        runner.queue_response(returncode=0, stdout="ok " + "y" * 100)
        green_v = verifier.verify_green(["pytest", "t.py"],
                                        env={"OVERRIDE": "1"},
                                        inject_nocache=False,
                                        max_excerpt_chars=20)
        self.assertTrue(green_v.passed)
        self.assertLessEqual(len(green_v.stdout_excerpt), 20)
        self.assertEqual(runner.calls[-1].env, {"OVERRIDE": "1"})

        runner.queue_response(returncode=1,
                              stdout="AssertionError: " + "z" * 100)
        runner.queue_response(returncode=0, stdout="ok\n")
        pair = verifier.verify_pair(["pytest", "t.py"],
                                    red_cwd="/tmp/r",
                                    green_cwd="/tmp/g",
                                    timeout_sec=99.0,
                                    inject_nocache=False,
                                    max_excerpt_chars=30)
        self.assertTrue(pair.passed)
        self.assertLessEqual(len(pair.red.stdout_excerpt), 30)
        self.assertEqual(runner.calls[-2].cwd, "/tmp/r")
        self.assertEqual(runner.calls[-1].cwd, "/tmp/g")
        self.assertEqual(runner.calls[-1].timeout_sec, 99.0)


if __name__ == "__main__":
    unittest.main()
