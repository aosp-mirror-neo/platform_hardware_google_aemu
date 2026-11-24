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
"""Pure zero-I/O anti-flake CLI flag scanner and command preparation."""

from __future__ import annotations

from collections.abc import Sequence
import re
from typing import Final

from lib.formal.red_green_argv import (
    AUTO_CACHE_LITS,
    BAZEL_TEST_SUBCMDS,
    CACHE_TEST_RESULTS_FLAG,
    FALSE_LITS,
    NOCACHE_TEST_RESULTS_FLAG,
    TRUE_LITS,
    classify_cache_flag_token,
    detect_runner_kind_tokens,
    expand_env_split_segments,
    extract_env_split_strings,
    find_bazel_sep_index,
    find_bazel_subcmd,
    find_shell_payload,
    inject_nocache_tokens,
    is_bazel_nocache_effective,
    skip_env_wrapper,
    split_shell_segments,
    validate_argv_tokens,
)
from lib.formal.red_green_types import (
    FlagViolation,
    PreparedCommand,
    RunnerKind,
    coerce_enum,
    gate_error,
    validate_bool_strict,
)

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)

MAX_SHELL_WRAP_DEPTH: Final[int] = 8
_BAD_FILTERS: Final[frozenset[str]] = frozenset(
    {"-", "-*", "-.*", "-**", "^$", "!*", ":"})
_EXCLUDE_ALL_PATTERNS: Final[frozenset[str]] = frozenset(
    {"*", ".*", "**", "*.*"})
_PYTEST_VALUE_FLAGS: Final[frozenset[str]] = frozenset(
    {"--reruns", "--reruns-delay", "--only-rerun", "--flake-runs"})
_RETRY_FLAGS: Final[frozenset[str]] = frozenset({"--retry", "--retries"})
_INT_RE: Final[re.Pattern[str]] = re.compile(r"^-?\d+\Z")
_MAVEN_RERUN_RE: Final[re.Pattern[str]] = re.compile(
    r"^-D(?:surefire|failsafe)\.rerunFailingTestsCount(?:=(.*))?\Z")


def _vio(flag: str, idx: int, reason: str, fix: str) -> FlagViolation:
    return FlagViolation(flag=flag,
                         token_index=idx,
                         reason=reason,
                         remediation=fix)


def _consume_pair(tok: str, has_eq: bool, nxt: str | None) -> tuple[str, int]:
    if not has_eq and nxt is not None and not nxt.startswith("-"):
        return (f"{tok} {nxt}", 2)
    return (tok, 1)


def _parse_runs_per_test(raw: str) -> tuple[bool, int | None, str]:
    trimmed = raw.strip()
    if not trimmed:
        return (False, None, "empty value")
    count_str = trimmed
    if "@" in trimmed:
        regex_part, count_str = trimmed.rsplit("@", 1)
        if not regex_part or not count_str:
            return (False, None, f"malformed regex@count value {raw!r}")
    if not _INT_RE.match(count_str):
        return (False, None, f"non-integer run count {raw!r}")
    count = int(count_str)
    if count <= 0:
        return (False, count, f"non-positive run count {count}")
    return (True, count, "")


def _excludes_all_tests(selector: str) -> bool:
    if selector in _BAD_FILTERS:
        return True
    # Split GTest/Bazel `<positive>-<negative>` selector on its first `-`.
    # An exclusion clause of `*`, `.*`, `**`, or `*.*` filters out every test.
    if "-" not in selector:
        return False
    _, neg = selector.split("-", 1)
    if not neg:
        return False
    parts = [p.strip() for p in neg.split(":")]
    return any(p in _EXCLUDE_ALL_PATTERNS for p in parts)


def _check_filter(flag_name: str, tok: str, has_eq: bool, raw_val: str,
                  nxt: str | None,
                  rep: int) -> tuple[FlagViolation | None, int]:
    if has_eq:
        val, shown, step = raw_val, tok, 1
    elif nxt is None or nxt.startswith("--"):
        return (_vio(tok, rep, f"Missing or malformed value for {flag_name}.",
                     f"Pass a non-empty selector for {flag_name}."), 1)
    else:
        val, shown, step = nxt, f"{tok} {nxt}", 2
    s = val.strip()
    if not s or "\n" in val or "\r" in val:
        return (_vio(shown, rep, f"{flag_name} cannot be empty or multi-line.",
                     f"Provide a valid single-line pattern for {flag_name}."),
                step)
    if _excludes_all_tests(s):
        return (_vio(shown, rep, f"{flag_name}={s!r} excludes all tests.",
                     f"Use a real test selector for {flag_name}."), step)
    return (None, step)


def _check_detects_flakes(tok: str, has_eq: bool, raw_val: str, nxt: str | None,
                          rep: int) -> tuple[FlagViolation | None, int, bool]:
    reason = "--runs_per_test_detects_flakes converts mixed runs to FLAKY."
    fix = "Remove --runs_per_test_detects_flakes."
    if has_eq:
        bad = raw_val.strip().lower() not in FALSE_LITS
        return (_vio(tok, rep, reason, fix) if bad else None, 1, bad)
    if nxt is not None and nxt.strip().lower() in (TRUE_LITS | FALSE_LITS):
        bad = nxt.strip().lower() in TRUE_LITS
        return (_vio(f"{tok} {nxt}", rep, reason, fix) if bad else None, 2, bad)
    return (_vio(tok, rep, reason, fix), 1, True)


def _check_runs_per_test(
    tok: str, has_eq: bool, raw_val: str, nxt: str | None, rep: int,
    allow_stress: bool
) -> tuple[FlagViolation | None, tuple[int, str, int] | None, int]:
    if has_eq:
        val, shown, step = raw_val, tok, 1
    elif nxt is not None and not nxt.startswith("-"):
        val, shown, step = nxt, f"{tok} {nxt}", 2
    else:
        return (_vio(tok, rep, "Missing value for --runs_per_test.",
                     "Remove --runs_per_test or supply =1."), None, 1)
    ok, count, err = _parse_runs_per_test(val)
    if not ok:
        return (_vio(shown, rep, f"Invalid --runs_per_test: {err}.",
                     "Remove --runs_per_test or set =1."), None, step)
    if count is not None and count > 1:
        if allow_stress:
            return (None, (rep, shown, count), step)
        return (_vio(shown, rep,
                     f"--runs_per_test={val} runs {count} attempts.",
                     "Remove --runs_per_test or set =1."), None, step)
    return (None, None, step)


def _check_cache_flag(tokens: tuple[str, ...], i: int,
                      rep: int) -> tuple[FlagViolation | None, int]:
    tok = tokens[i]
    low, has_eq, raw_val = tok.partition("=")
    low = low.lower()
    state, step = classify_cache_flag_token(tokens, i, len(tokens))
    shown = f"{tok} {tokens[i + 1]}" if step == 2 else tok
    if low == CACHE_TEST_RESULTS_FLAG:
        fix = "Use --nocache_test_results or --cache_test_results=no."
        if state is True:
            return (None, step)
        if not has_eq and step == 1:
            return (_vio(tok, rep, "Bare --cache_test_results enables caching.",
                         fix), 1)
        return (_vio(shown, rep, f"Test caching flag {shown!r} masks runs.",
                     fix), step)
    fix = "Use bare --nocache_test_results or --nocache_test_results=true."
    if state is True:
        return (None, step)
    if has_eq and raw_val.strip().lower() not in (TRUE_LITS | FALSE_LITS |
                                                  AUTO_CACHE_LITS):
        return (_vio(tok, rep, f"Invalid flag value {tok!r} for nocache.",
                     fix), 1)
    return (_vio(shown, rep, f"Flag {shown!r} re-enables test caching.",
                 fix), step)


def _check_go_count_flag(tok: str, has_eq: bool, raw_val: str, nxt: str | None,
                         rep: int) -> tuple[FlagViolation | None, int]:
    if has_eq:
        val, shown, step = raw_val.strip(), tok, 1
    elif nxt is not None and not nxt.startswith("-"):
        val, shown, step = nxt.strip(), f"{tok} {nxt}", 2
    else:
        return (None, 1)
    if _INT_RE.match(val) and int(val) == 0:
        return (_vio(shown, rep, f"go test {shown} disables test execution.",
                     "Use -count=1 to disable cached Go results."), step)
    return (None, step)


def _scan_segment(tokens: tuple[str, ...],
                  *,
                  runner_kind: RunnerKind,
                  allow_stress_runs_per_test: bool,
                  index_override: int | None = None,
                  start_index: int = 0,
                  after_sep_only: bool = False) -> list[FlagViolation]:
    out: list[FlagViolation] = []
    past_sep = after_sep_only
    saw_detects = False
    stress: list[tuple[int, str, int]] = []
    collected_test_args: list[tuple[str, int]] = []
    i = start_index
    while i < len(tokens):
        tok = tokens[i]
        rep = i if index_override is None else index_override
        if not past_sep and tok == "--":
            past_sep = True
            i += 1
            continue
        name, has_eq, raw_val = tok.partition("=")
        low = name.lower()
        nxt = tokens[i + 1] if i + 1 < len(tokens) else None
        if not past_sep and low == "--flaky_test_attempts":
            shown, step = _consume_pair(tok, has_eq, nxt)
            out.append(
                _vio(shown, rep, "Flag --flaky_test_attempts retries failures.",
                     "Remove --flaky_test_attempts."))
            i += step
        elif not past_sep and low == "--runs_per_test_detects_flakes":
            v, step, flagged = _check_detects_flakes(tok, has_eq, raw_val, nxt,
                                                     rep)
            saw_detects = saw_detects or flagged
            if v is not None:
                out.append(v)
            i += step
        elif not past_sep and low == "--runs_per_test":
            v, kept, step = _check_runs_per_test(tok, has_eq, raw_val, nxt, rep,
                                                 allow_stress_runs_per_test)
            if v is not None:
                out.append(v)
            if kept is not None:
                stress.append(kept)
            i += step
        elif not past_sep and low in (CACHE_TEST_RESULTS_FLAG,
                                      NOCACHE_TEST_RESULTS_FLAG):
            v, step = _check_cache_flag(tokens, i, rep)
            if v is not None:
                out.append(v)
            i += step
        elif (not past_sep and low == "--test_filter") or (low
                                                           == "--gtest_filter"):
            v, step = _check_filter(low, tok, has_eq, raw_val, nxt, rep)
            if v is not None:
                out.append(v)
            i += step
        elif not past_sep and low == "--test_arg":
            if has_eq:
                collected_test_args.append((raw_val, rep))
                i += 1
            elif nxt is not None:
                collected_test_args.append((nxt, rep))
                i += 2
            else:
                i += 1
        elif low in _PYTEST_VALUE_FLAGS or low in _RETRY_FLAGS:
            shown, step = _consume_pair(tok, has_eq, nxt)
            out.append(
                _vio(shown, rep, f"Retry/flake flag {name!r} masks failures.",
                     f"Remove {name} from the test command."))
            i += step
        elif low == "--flake-finder":
            out.append(
                _vio(tok, rep, "Pytest --flake-finder is disallowed.",
                     "Remove --flake-finder."))
            i += 1
        elif (runner_kind is RunnerKind.GO_TEST and not past_sep and
              low in ("-count", "--count")):
            v, step = _check_go_count_flag(tok, has_eq, raw_val, nxt, rep)
            if v is not None:
                out.append(v)
            i += step
        else:
            mvn = _MAVEN_RERUN_RE.match(tok)
            if mvn is not None and (mvn.group(1) or "").strip() != "0":
                out.append(
                    _vio(tok, rep, "Maven/Surefire rerun flag masks failures.",
                         "Remove rerunFailingTestsCount or set =0."))
            i += 1
    # Re-scan --test_arg payloads together as one contiguous sequence so split
    # flag/value pairs (`--test_arg=--gtest_filter --test_arg=-*`) are preserved.
    if collected_test_args:
        arg_tokens = tuple(t for t, _ in collected_test_args)
        for v in _scan_segment(arg_tokens,
                               runner_kind=RunnerKind.GENERIC,
                               allow_stress_runs_per_test=False,
                               after_sep_only=True):
            orig_idx = collected_test_args[v.token_index][1]
            out.append(_vio(v.flag, orig_idx, v.reason, v.remediation))
    # Deferred so `--runs_per_test=N` before `--runs_per_test_detects_flakes`
    # still triggers even when stress mode is enabled.
    if saw_detects:
        for r_idx, r_shown, r_cnt in stress:
            out.append(
                _vio(
                    r_shown, r_idx, f"--runs_per_test ({r_cnt}) paired with "
                    "--runs_per_test_detects_flakes masks flakes.",
                    "Remove both --runs_per_test_detects_flakes and "
                    "--runs_per_test."))
    return out


def _scan_wrapped_bazel_nocache(seg: tuple[str, ...], rep_idx: int,
                                out: list[FlagViolation]) -> None:
    cmd_start = skip_env_wrapper(seg)
    sub = find_bazel_subcmd(seg, cmd_start)
    if sub is None or sub[1] not in BAZEL_TEST_SUBCMDS:
        return
    sub_idx = sub[0]
    sep = find_bazel_sep_index(seg, sub_idx + 1)
    if not is_bazel_nocache_effective(seg, sub_idx + 1, sep):
        out.append(
            _vio(
                f"{seg[cmd_start]} {seg[sub_idx]}", rep_idx,
                "Wrapped Bazel test lacks explicit --nocache_test_results.",
                "Pass --nocache_test_results inside the wrapped command or "
                "pass direct argv ['bazel', 'test', ...]."))


def _check_wrap_depth(tokens: tuple[str, ...], fallback: str, rep: int,
                      depth: int, out: list[FlagViolation]) -> bool:
    if depth < MAX_SHELL_WRAP_DEPTH:
        return False
    out.append(
        _vio(
            tokens[0] if tokens else fallback, rep,
            f"Shell/env wrapper nesting exceeded depth {MAX_SHELL_WRAP_DEPTH}.",
            "Invoke the test runner directly without deep nesting."))
    return True


def _scan_recursive(tokens: tuple[str, ...], *, runner_kind: RunnerKind,
                    allow_stress: bool, require_wrapped_nocache: bool,
                    index_override: int | None, depth: int,
                    out: list[FlagViolation]) -> None:
    cmd_start = skip_env_wrapper(tokens)
    env_splits = extract_env_split_strings(tokens)
    if env_splits:
        rep = env_splits[0][0] if index_override is None else index_override
        if _check_wrap_depth(tokens, "env", rep, depth, out):
            return
        for seg in expand_env_split_segments(env_splits, tokens[cmd_start:]):
            det = detect_runner_kind_tokens(seg)
            _scan_recursive(
                seg,
                runner_kind=(runner_kind if det is RunnerKind.GENERIC else det),
                allow_stress=allow_stress,
                require_wrapped_nocache=require_wrapped_nocache,
                index_override=rep,
                depth=depth + 1,
                out=out)
        return
    out.extend(
        _scan_segment(tokens,
                      runner_kind=runner_kind,
                      allow_stress_runs_per_test=allow_stress,
                      index_override=index_override,
                      start_index=cmd_start))
    if depth > 0 and require_wrapped_nocache:
        _scan_wrapped_bazel_nocache(tokens, index_override or 0, out)
    sh_info = find_shell_payload(tokens, cmd_start)
    if sh_info is None:
        return
    rep = sh_info[0] if index_override is None else index_override
    if _check_wrap_depth(tokens, "shell", rep, depth, out):
        return
    for seg in split_shell_segments(sh_info[1]):
        _scan_recursive(seg,
                        runner_kind=detect_runner_kind_tokens(seg),
                        allow_stress=allow_stress,
                        require_wrapped_nocache=require_wrapped_nocache,
                        index_override=rep,
                        depth=depth + 1,
                        out=out)


def find_flake_flags_tokens(
        tokens: tuple[str, ...],
        *,
        runner_kind: RunnerKind | None = None,
        allow_stress_runs_per_test: bool = False,
        require_wrapped_nocache: bool = False) -> tuple[FlagViolation, ...]:
    """Scans already-validated `tokens` and nested `env -S`/`sh -c` scripts."""
    kind = (detect_runner_kind_tokens(tokens) if runner_kind is None else
            coerce_enum(runner_kind, RunnerKind, "runner_kind"))
    out: list[FlagViolation] = []
    _scan_recursive(tokens,
                    runner_kind=kind,
                    allow_stress=allow_stress_runs_per_test,
                    require_wrapped_nocache=require_wrapped_nocache,
                    index_override=None,
                    depth=0,
                    out=out)
    return tuple(out)


def find_flake_masking_flags(
        argv: Sequence[str],
        *,
        runner_kind: RunnerKind | None = None,
        allow_stress_runs_per_test: bool = False) -> tuple[FlagViolation, ...]:
    """Scans `argv` (including `env -S` and `sh -c`/`bash -c`) for bad flags."""
    allow = validate_bool_strict(allow_stress_runs_per_test,
                                 "allow_stress_runs_per_test")
    return find_flake_flags_tokens(validate_argv_tokens(argv),
                                   runner_kind=runner_kind,
                                   allow_stress_runs_per_test=allow)


def validate_and_prepare_command(
        argv: Sequence[str],
        *,
        runner_kind: RunnerKind | None = None,
        inject_nocache: bool = True,
        reject_flake_flags: bool = True,
        allow_stress_runs_per_test: bool = False) -> PreparedCommand:
    """Validates `argv`, checks flake flags, and injects `--nocache_test_results`."""
    inj_flag = validate_bool_strict(inject_nocache, "inject_nocache")
    rej_flag = validate_bool_strict(reject_flake_flags, "reject_flake_flags")
    stress_flag = validate_bool_strict(allow_stress_runs_per_test,
                                       "allow_stress_runs_per_test")
    tokens = validate_argv_tokens(argv)
    kind = (detect_runner_kind_tokens(tokens) if runner_kind is None else
            coerce_enum(runner_kind, RunnerKind, "runner_kind"))
    violations = find_flake_flags_tokens(tokens,
                                         runner_kind=kind,
                                         allow_stress_runs_per_test=stress_flag,
                                         require_wrapped_nocache=inj_flag)
    if violations and rej_flag:
        flags_str = ", ".join(v.flag for v in violations)
        raise gate_error(f"Rejected flake-masking/cache flag(s): {flags_str}.",
                         violations[0].remediation,
                         rejected_flags=[v.flag for v in violations],
                         violations=[v.to_dict() for v in violations])
    effective = tokens
    injected: tuple[str, ...] = ()
    if inj_flag and not violations:
        effective, added = inject_nocache_tokens(tokens)
        if added:
            injected = (NOCACHE_TEST_RESULTS_FLAG,)
    cmd_start = skip_env_wrapper(effective)
    sub = find_bazel_subcmd(effective, cmd_start)
    if sub is not None:
        sep_idx = find_bazel_sep_index(effective, sub[0] + 1)
        sep = sep_idx if sep_idx < len(effective) else None
    else:
        sep = (effective.index("--", cmd_start) if
               (cmd_start < len(effective) and
                "--" in effective[cmd_start:]) else None)
    return PreparedCommand(original_argv=tokens,
                           effective_argv=effective,
                           runner_kind=kind,
                           injected_flags=injected,
                           test_args_index=sep,
                           violations=violations)
