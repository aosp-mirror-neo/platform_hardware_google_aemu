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
"""Pure zero-I/O classifier distinguishing assertion vs. crash/collection errors."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
import re
from typing import Final

from core.errors import redact_sensitive_text
from lib.formal.red_green_types import (
    FailureClassification,
    FailureKind,
    RunnerKind,
    coerce_enum,
    gate_error,
    sanitize_output_text,
    validate_bool_strict,
    validate_int_strict,
)

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)

_MAX_EVIDENCE_LINES: Final[int] = 8
_MAX_EVIDENCE_CHARS: Final[int] = 240
_ANSI_RE: Final[re.Pattern[str]] = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_Rule = tuple[str, FailureKind, re.Pattern[str]]


def _c(pat: str) -> re.Pattern[str]:
    return re.compile(pat)


_TIMEOUT_RULES: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    ("bazel_timeout", _c(r"(?m)^(?:@[^\s/]+)?//\S+\s+TIMEOUT in\b")),
    ("bazel_timeout_banner", _c(r"(?m)^TIMEOUT:\s+(?:@[^\s/]+)?//\S+")),
    ("generic_timeout", _c(r"(?i)\btest timed out\b")),
)

_FLAKY_OR_CACHED_RC0_RULES: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    ("bazel_flaky_rc0", _c(r"(?m)^(?:@[^\s/]+)?//\S+\s+FLAKY(?:,|\s+in\b)")),
    ("bazel_cached_pass",
     _c(r"(?m)^(?:@[^\s/]+)?//\S+\s+\(cached\)\s+PASSED\b")),
    ("go_cached_pass", _c(r"(?m)^ok\s+\S+\s+\(cached\)\s*$")),
)

_ZERO_TESTS_RC0_RULES: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    ("unittest_ran_zero", _c(r"(?im)^Ran 0 tests in\b")),
    ("pytest_collected_zero", _c(r"(?im)collected 0 items\b")),
    ("pytest_no_tests_ran", _c(r"(?i)no tests ran in\b")),
    ("no_tests_were_found", _c(r"(?i)\bno test(?: target)?s? were found\b")),
    ("no_tests_found", _c(r"(?i)\bno test(?: file)?s found\b")),
    ("gtest_zero_tests", _c(r"\[={10}\]\s+Running 0 tests\b")),
    ("go_no_tests_warn", _c(r"testing:\s+warning:\s+no tests to run")),
    ("go_no_test_files", _c(r"\[no test files\]")),
    ("cargo_zero_tests", _c(r"(?m)^running 0 tests\s*$")),
)

# Prevents multi-crate Cargo/Go runs (e.g. `running 0 tests` doc-test banner or
# `[no test files]` package after passing unit tests) from false rejections.
_POSITIVE_TESTS_RE: Final[re.Pattern[str]] = _c(
    r"(?m)(?:test result:\s+ok\.\s+[1-9]\d*\s+passed|---\s+PASS:\s+\S+|"
    r"^ok\s+\S+\s+[0-9.]+s\b|^(?:@[^\s/]+)?//\S+\s+PASSED in\b|"
    r"Ran [1-9]\d* tests? in\b|\b[1-9]\d*\s+passed\b)")

# Evaluated strictly BEFORE `_ASSERTION_RULES` so build/import/syntax/collection
# failures never masquerade as valid RED assertion failures. Python exception
# rules anchor at line start (`:` required) so `AssertionError: ImportError not
# raised` stays classified as an assertion failure.
_ERROR_RULES: Final[tuple[_Rule, ...]] = (
    ("python_syntax_error", FailureKind.SYNTAX_ERROR,
     _c(r"(?m)^\s*(?:E\s+)?(?:[A-Za-z0-9_.]+\.)?"
        r"(?:SyntaxError|IndentationError|TabError)\s*:")),
    ("esbuild_transform_error", FailureKind.SYNTAX_ERROR,
     _c(r"(?m)^Transform failed with \d+ error")),
    ("python_import_error", FailureKind.IMPORT_ERROR,
     _c(r"(?m)^\s*(?:E\s+)?(?:[A-Za-z0-9_.]+\.)?"
        r"(?:ModuleNotFoundError|ImportError)\s*:")),
    ("unittest_failed_import", FailureKind.IMPORT_ERROR,
     _c(r"(?m)Failed to import test module:")),
    ("node_module_not_found", FailureKind.IMPORT_ERROR,
     _c(r"(?:Cannot find module\b|ERR_MODULE_NOT_FOUND|"
        r"Failed to resolve import\b)")),
    ("java_class_not_found", FailureKind.IMPORT_ERROR,
     _c(r"\b(?:NoClassDefFoundError|ClassNotFoundException)\b")),
    ("bazel_target_not_declared", FailureKind.MISSING_TARGET,
     _c(r"ERROR:\s+Target\s+['\"]?[^\n'\"]+['\"]?\s+not declared\b")),
    ("bazel_no_such_target", FailureKind.MISSING_TARGET,
     _c(r"(?:no such target\b|no such package\b|"
        r"BUILD(?:\.bazel)? file not found\b|"
        r"Skipping ['\"][^'\"]+['\"]:\s*no such)")),
    ("pytest_path_not_found", FailureKind.MISSING_TARGET,
     _c(r"ERROR:\s+file or directory not found:")),
    ("cargo_no_test_target", FailureKind.MISSING_TARGET,
     _c(r"\bno test target named\b")),
    ("go_missing_pkg", FailureKind.MISSING_TARGET,
     _c(r"(?:matches no packages\b|no Go files in\b)")),
    ("bazel_build_failed", FailureKind.BUILD_ERROR,
     _c(r"(?:\bBuild failed\b|\bBUILD FAILED\b|"
        r"Build did NOT complete successfully|"
        r"Target\s+(?:@[^\s/]+)?//\S+\s+failed to build)")),
    ("bazel_exited_1", FailureKind.BUILD_ERROR,
     _c(r"(?i)\bBazel exited (?:with (?:exit )?code )?1\b")),
    ("rust_compile_error", FailureKind.BUILD_ERROR,
     _c(r"(?m)^(?:error\[E\d{4}\]:|error:\s+could not compile\b)")),
    ("ts_compile_error", FailureKind.BUILD_ERROR, _c(r"\berror TS\d{4}:")),
    ("generic_compile_error", FailureKind.BUILD_ERROR,
     _c(r"(?:Compilation failed|linker command failed|"
        r"fatal error:\s+[^\n]+file not found|"
        r"\[build failed\]|\[setup failed\])")),
    ("pytest_error_collecting", FailureKind.COLLECTION_ERROR,
     _c(r"ERROR collecting\s+")),
    ("pytest_collection_interrupted", FailureKind.COLLECTION_ERROR,
     _c(r"Interrupted:\s+\d+\s+errors?\s+during collection")),
    ("pytest_errors_banner", FailureKind.COLLECTION_ERROR,
     _c(r"(?m)^={2,}\s*ERRORS\s*={2,}\s*$")),
    ("standalone_errors_banner", FailureKind.COLLECTION_ERROR,
     _c(r"(?m)^\s*ERRORS\s*$")),
    ("pytest_errors_summary", FailureKind.COLLECTION_ERROR,
     _c(r"(?m)^={2,}\s*(?:[^\n]*,\s*)?[1-9]\d*\s+errors?\b")),
    ("python_name_error", FailureKind.COLLECTION_ERROR,
     _c(r"(?m)^\s*(?:E\s+)?(?:[A-Za-z0-9_.]+\.)?"
        r"(?:NameError|UnboundLocalError)\s*:")),
    ("attr_missing_on_type_or_mod", FailureKind.COLLECTION_ERROR,
     _c(r"(?m)^\s*(?:E\s+)?(?:[A-Za-z0-9_.]+\.)?AttributeError:\s*"
        r"(?:type object|module)\s+['\"][^'\"]+['\"]\s+has no attribute\b")),
    ("unittest_failed_errors", FailureKind.COLLECTION_ERROR,
     _c(r"FAILED \([^)]*\berrors=[1-9]\d*[^)]*\)")),
    ("unittest_loader_failed_test", FailureKind.COLLECTION_ERROR,
     _c(r"(?m)^ERROR:\s+\S+.*\(unittest\.loader\._FailedTest")),
    ("js_suite_failed_to_run", FailureKind.COLLECTION_ERROR,
     _c(r"Test suite failed to run")),
    ("junit_init_error", FailureKind.COLLECTION_ERROR,
     _c(r"\bInitializationError\b")),
    ("bazel_exited_4", FailureKind.NO_TESTS_FOUND,
     _c(r"(?i)\bBazel exited (?:with (?:exit )?code )?4\b")),
    ("no_tests_found_nonzero", FailureKind.NO_TESTS_FOUND,
     _c(r"(?i)(?:no test(?: target)?s? were found\b|no test(?: file)?s found\b|"
        r"ran 0 tests\b|collected 0 items\b|no tests ran in\b)")),
    ("bazel_exited_8", FailureKind.INFRA_CRASH,
     _c(r"(?i)\bBazel exited (?:with (?:exit )?code )?8\b")),
    ("pytest_internal_error", FailureKind.INFRA_CRASH,
     _c(r"(?m)^INTERNALERROR>")),
    ("cli_usage_error", FailureKind.INFRA_CRASH,
     _c(r"(?:Unrecognized option|unrecognized arguments:|"
        r"Executable not found:|Permission denied executing|"
        r"OS error executing )")),
    ("crash_signal_text", FailureKind.INFRA_CRASH,
     _c(r"(?:Segmentation fault|SIGSEGV|Fatal Python error:|core dumped|"
        r"Bus error|SIGBUS|OutOfMemoryError|OOMKilled|killed by signal|"
        r"JVM crash)")),
)

# Restrict `SIGABRT` (`-6` / `134`) matching strictly to explicit abort-assert
# markers so a heap/runtime abort after a prior log line stays INFRA_CRASH.
_SIGABRT_ASSERT_RULES: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    ("c_assert_failed", _c(r"Assertion\s+[`'\"].+[`'\"]\s+failed\.")),
    ("rust_panicked_assertion",
     _c(r"panicked at [^\n]*(?:assertion|\r?\n\s*assertion\b)")),
    ("rust_assertion_failed",
     _c(r"(?m)^\s*assertion\s+(?:`[^`]+`\s+)?failed:")),
)

_ASSERTION_RULES: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    ("junit_assertion_failed",
     _c(r"\b(?:AssertionFailedError|ComparisonFailure)\b")),
    ("assertion_error", _c(r"(?m)(?:^|\b)(?:java\.lang\.)?AssertionError\b")),
    ("pytest_rewritten_assert", _c(r"(?m)^E\s+assert\b")),
    ("unittest_failed_failures",
     _c(r"FAILED \([^)]*\bfailures=[1-9]\d*[^)]*\)")),
    ("gtest_failed_line", _c(r"(?m)^\[\s+FAILED\s+\]\s+\S+")),
    *_SIGABRT_ASSERT_RULES,
    ("js_expected_to",
     _c(r"(?im)^(?:\s*(?:AssertionError:|expect\([^\n]+\)\.|→|×|✕|FAIL\s+))?"
        r"\s*expected\s+[^\n]+\s+to\s+"
        r"(?:be|equal|strictly equal|deeply equal|contain|match|"
        r"throw|have|include)\b")),
    ("jest_expected_received",
     _c(r"(?m)^\s*Expected:\s+[^\n]+\r?\n\s*Received:\s+")),
    # Exclude opaque Bazel `FAIL: //pkg:target` / `FAIL: @repo//pkg:target`
    # summary lines so failures hiding logs in test.log fail closed.
    ("fail_colon_line",
     _c(r"(?m)^(?:---\s+FAIL:\s+\S+|FAIL:\s+(?!//|@[^\s/]*//)\S+)")),
    ("pytest_failed_summary",
     _c(r"(?m)^={2,}\s*(?:[^\n]*,\s*)?[1-9]\d*\s+failed\b")),
)


def _matched_raw_lines(text: str, pat: re.Pattern[str]) -> Iterator[str]:
    for match in pat.finditer(text):
        l_start = text.rfind("\n", 0, match.start()) + 1
        l_end = text.find("\n", match.end())
        chunk = text[l_start:(len(text) if l_end == -1 else l_end)]
        yield from chunk.splitlines()


def _collect_evidence(raw_lines: Iterable[str]) -> tuple[str, ...]:
    lines: list[str] = []
    seen: set[str] = set()
    for raw in raw_lines:
        cleaned = redact_sensitive_text(sanitize_output_text(raw).strip())
        if not cleaned or cleaned in seen:
            continue
        lines.append(cleaned[:_MAX_EVIDENCE_CHARS])
        seen.add(cleaned)
        if len(lines) >= _MAX_EVIDENCE_LINES:
            break
    return tuple(lines)


def _evidence_lines(text: str,
                    pat: re.Pattern[str] | None = None) -> tuple[str, ...]:
    if pat is not None:
        matched = _collect_evidence(_matched_raw_lines(text, pat))
        if matched:
            return matched
    return _collect_evidence(text.splitlines())


def _make_cls(kind: FailureKind,
              rc: int,
              runner: RunnerKind,
              rule: str,
              summary: str,
              evidence: tuple[str, ...],
              *,
              valid_red: bool = False,
              timed_out: bool = False) -> FailureClassification:
    return FailureClassification(kind=kind,
                                 is_valid_red=valid_red,
                                 returncode=rc,
                                 timed_out=timed_out,
                                 runner_kind=runner,
                                 matched_rule=rule,
                                 evidence_lines=evidence,
                                 summary=summary)


def _classify_bazel_rc(rc: int, text: str) -> FailureClassification | None:
    if rc == 4:
        return _make_cls(FailureKind.NO_TESTS_FOUND, rc, RunnerKind.BAZEL,
                         "bazel_rc_4",
                         "Bazel exited 4 (no test targets were found).",
                         _evidence_lines(text))
    if rc == 1:
        for rname, kind, pat in _ERROR_RULES:
            if kind is FailureKind.MISSING_TARGET and pat.search(text):
                return _make_cls(kind, rc, RunnerKind.BAZEL, rname,
                                 "Bazel exited 1 with missing target/package.",
                                 _evidence_lines(text, pat))
        return _make_cls(FailureKind.BUILD_ERROR, rc, RunnerKind.BAZEL,
                         "bazel_rc_1",
                         "Bazel exited 1 (build/compilation failure).",
                         _evidence_lines(text))
    if rc in (2, 8, 32, 33, 34, 35, 36, 37):
        msg = {
            2: "command-line/option error",
            8: "interrupted build/test"
        }.get(rc, "environment/external failure")
        return _make_cls(FailureKind.INFRA_CRASH, rc, RunnerKind.BAZEL,
                         f"bazel_rc_{rc}", f"Bazel exited {rc} ({msg}).",
                         _evidence_lines(text))
    return None


def _classify_pytest_rc(rc: int, text: str) -> FailureClassification | None:
    if rc == 5:
        return _make_cls(FailureKind.NO_TESTS_FOUND, rc, RunnerKind.PYTEST,
                         "pytest_rc_5",
                         "pytest exited 5 (no tests were collected).",
                         _evidence_lines(text))
    if rc == 2:
        for rname, kind, pat in _ERROR_RULES:
            if kind in (FailureKind.SYNTAX_ERROR, FailureKind.IMPORT_ERROR,
                        FailureKind.COLLECTION_ERROR) and pat.search(text):
                return _make_cls(kind, rc, RunnerKind.PYTEST,
                                 f"pytest_rc_2:{rname}",
                                 f"pytest exited 2 ({kind.value}).",
                                 _evidence_lines(text, pat))
        return _make_cls(FailureKind.COLLECTION_ERROR, rc, RunnerKind.PYTEST,
                         "pytest_rc_2",
                         "pytest exited 2 (interrupted/collection error).",
                         _evidence_lines(text))
    if rc in (3, 4):
        return _make_cls(FailureKind.INFRA_CRASH, rc, RunnerKind.PYTEST,
                         f"pytest_rc_{rc}",
                         f"pytest exited {rc} (internal/CLI usage error).",
                         _evidence_lines(text))
    return None


def _classify_zero_exit(combined: str,
                        kind: RunnerKind) -> FailureClassification:
    for rname, pat in _FLAKY_OR_CACHED_RC0_RULES:
        if pat.search(combined):
            desc = ("Bazel reported a FLAKY target on exit 0."
                    if rname == "bazel_flaky_rc0" else
                    "Runner returned a cached test result on exit 0.")
            return _make_cls(FailureKind.INFRA_CRASH, 0, kind, rname, desc,
                             _evidence_lines(combined, pat))
    if _POSITIVE_TESTS_RE.search(combined) is None:
        for rname, pat in _ZERO_TESTS_RC0_RULES:
            if pat.search(combined):
                return _make_cls(FailureKind.NO_TESTS_FOUND, 0, kind, rname,
                                 "Command exited 0 but ran zero tests.",
                                 _evidence_lines(combined, pat))
    return _make_cls(FailureKind.PASSED, 0, kind, "exit_code_0",
                     "Test command exited 0 (passed).", ())


def classify_test_failure(
        returncode: int,
        stdout: str = "",
        stderr: str = "",
        *,
        timed_out: bool = False,
        runner_kind: RunnerKind | None = None) -> FailureClassification:
    """Classifies test runner outcome into assertion failure vs. infra error."""
    rc = validate_int_strict(returncode, "returncode")
    is_tout = validate_bool_strict(timed_out, "timed_out")
    if not isinstance(stdout, str) or not isinstance(stderr, str):
        raise gate_error(
            "stdout and stderr must be decoded UTF-8 str values.",
            "Decode subprocess output as UTF-8 before classifying.")
    kind = (RunnerKind.GENERIC if runner_kind is None else coerce_enum(
        runner_kind, RunnerKind, "runner_kind"))
    clean_out = _ANSI_RE.sub("", sanitize_output_text(stdout))
    clean_err = _ANSI_RE.sub("", sanitize_output_text(stderr))
    combined = f"{clean_out}\n{clean_err}".strip()
    if is_tout:
        return _make_cls(FailureKind.TIMEOUT,
                         rc,
                         kind,
                         "timed_out_flag",
                         f"Test command timed out (rc={rc}).",
                         _evidence_lines(combined),
                         timed_out=True)
    if rc == 0:
        return _classify_zero_exit(combined, kind)
    for rname, pat in _TIMEOUT_RULES:
        if pat.search(combined):
            return _make_cls(FailureKind.TIMEOUT,
                             rc,
                             kind,
                             rname,
                             "Test runner reported a test timeout.",
                             _evidence_lines(combined, pat),
                             timed_out=True)
    if rc in (126, 127):
        return _make_cls(FailureKind.INFRA_CRASH, rc, kind, f"exec_rc_{rc}",
                         f"Executable failed to launch (rc={rc}).",
                         _evidence_lines(combined))
    if kind is RunnerKind.BAZEL:
        bazel_cls = _classify_bazel_rc(rc, combined)
        if bazel_cls is not None:
            return bazel_cls
    if kind is RunnerKind.PYTEST:
        pytest_cls = _classify_pytest_rc(rc, combined)
        if pytest_cls is not None:
            return pytest_cls
    for rname, fkind, pat in _ERROR_RULES:
        if pat.search(combined):
            return _make_cls(
                fkind, rc, kind, rname,
                f"Invalid non-assertion failure ({fkind.value}, rc={rc}).",
                _evidence_lines(combined, pat))
    if rc < 0 or rc >= 128:
        if rc in (-6, 134):
            for rname, pat in _SIGABRT_ASSERT_RULES:
                if pat.search(combined):
                    return _make_cls(
                        FailureKind.ASSERTION_FAILURE,
                        rc,
                        kind,
                        rname,
                        f"Abort assertion failure detected ({rname}, rc={rc}).",
                        _evidence_lines(combined, pat),
                        valid_red=True)
        return _make_cls(FailureKind.INFRA_CRASH, rc, kind, "signal_exit_code",
                         f"Process terminated abnormally (signal exit {rc}).",
                         _evidence_lines(combined))
    for rname, pat in _ASSERTION_RULES:
        if pat.search(combined):
            return _make_cls(
                FailureKind.ASSERTION_FAILURE,
                rc,
                kind,
                rname,
                f"Test assertion failure detected ({rname}, rc={rc}).",
                _evidence_lines(combined, pat),
                valid_red=True)
    return _make_cls(
        FailureKind.UNKNOWN_FAILURE, rc, kind, "unclassified_nonzero",
        f"Unclassified non-zero exit (rc={rc}); no assertion marker.",
        _evidence_lines(combined))
