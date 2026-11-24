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
"""Pure zero-I/O argv validation, runner detection, and `--nocache` pass."""

from __future__ import annotations

from collections.abc import Sequence
import re
import shlex
from typing import Final

from lib.formal.red_green_types import (RunnerKind, ensure_utf8_scalar,
                                        gate_error)

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)

CACHE_TEST_RESULTS_FLAG: Final[str] = "--cache_test_results"
NOCACHE_TEST_RESULTS_FLAG: Final[str] = "--nocache_test_results"
TRUE_LITS: Final[frozenset[str]] = frozenset({"true", "1", "yes"})
FALSE_LITS: Final[frozenset[str]] = frozenset({"false", "0", "no"})
AUTO_CACHE_LITS: Final[frozenset[str]] = frozenset({"auto"})

_ENV_BOOL_LONG_FLAGS: Final[frozenset[str]] = frozenset(
    {"-", "--ignore-environment", "--null", "--debug"})
_BAZEL_EXES: Final[frozenset[str]] = frozenset(
    {"bazel", "bazelisk", "blaze", "blaze-for-agents"})
BAZEL_TEST_SUBCMDS: Final[frozenset[str]] = frozenset({"test", "coverage"})
# Only Bazel startup options that consume a separate following value token.
# Boolean `--[no]write_command_log` is deliberately excluded.
_BAZEL_STARTUP_VALUE_FLAGS: Final[frozenset[str]] = frozenset({
    "--bazelrc", "--blazerc", "--connect_timeout_secs", "--digest_function",
    "--host_jvm_args", "--install_base", "--invocation_policy",
    "--local_startup_timeout_secs", "--max_idle_secs", "--output_base",
    "--output_user_root", "--server_javabase"
})
_BAZEL_SHORT_VALUE_FLAGS: Final[frozenset[str]] = frozenset({"-c", "-j"})
_BAZEL_CMD_VALUE_FLAGS: Final[frozenset[str]] = frozenset({
    "--action_env", "--build_tag_filters", "--compilation_mode", "--conlyopt",
    "--copt", "--cpu", "--cxxopt", "--define", "--disk_cache", "--features",
    "--flaky_test_attempts", "--host_action_env", "--host_copt",
    "--host_cxxopt", "--host_linkopt", "--instrumentation_filter",
    "--java_runtime_version", "--jobs", "--linkopt", "--output_filter",
    "--override_module", "--override_repository", "--platforms",
    "--remote_cache", "--repo_env", "--run_under", "--runs_per_test",
    "--spawn_strategy", "--strategy", "--test_arg", "--test_env",
    "--test_filter", "--test_lang_filters", "--test_output",
    "--test_size_filters", "--test_strategy", "--test_summary",
    "--test_tag_filters", "--test_timeout", "--test_timeout_filters",
    "--test_tmpdir", "--tool_java_runtime_version"
})
_PYTHON_EXES: Final[frozenset[str]] = frozenset(
    {"python", "python3", "py", "pypy3"})
_NODE_WRAPPERS: Final[frozenset[str]] = frozenset(
    {"npx", "pnpm", "yarn", "bunx"})
_SHELL_EXES: Final[frozenset[str]] = frozenset(
    {"sh", "bash", "dash", "zsh", "ksh", "cmd"})
_SHELL_OPT_VALUE_FLAGS: Final[frozenset[str]] = frozenset(
    {"-o", "+o", "-O", "+O", "--rcfile", "--init-file"})
_SHELL_PUNCT_CHARS: Final[str] = "();<>|&\n"
_SHELL_DELIM_CHARS: Final[frozenset[str]] = frozenset(
    {";", "|", "&", "\n", "(", ")"})
_SHELL_FALLBACK_RE: Final[re.Pattern[str]] = re.compile(
    r"(\n|&&|\|\||(?<![<>])&(?![<>])|[;|()])|\s+")
_ENV_ASSIGN_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_PY_VER_RE: Final[re.Pattern[str]] = re.compile(r"^python3(?:\.\d+)+\Z")


def exe_stem(token: str) -> str:
    """Extracts the lowercased basename without Windows/script extension."""
    leaf = token.replace("\\", "/").rsplit("/", 1)[-1].lower()
    for ext in (".exe", ".bat", ".cmd", ".sh", ".py"):
        if leaf.endswith(ext) and len(leaf) > len(ext):
            return leaf[:-len(ext)]
    return leaf


def is_bazel_exe(token: str) -> bool:
    """Returns True when `token` names a Bazel/Blaze launcher executable."""
    stem = exe_stem(token)
    return stem in _BAZEL_EXES or stem.startswith(("bazel-", "blaze-"))


def validate_argv_tokens(argv: Sequence[str]) -> tuple[str, ...]:
    """Validates a raw command argv sequence against bad tokens/surrogates."""
    if isinstance(argv,
                  (str, bytes, bytearray)) or not isinstance(argv, Sequence):
        raise gate_error(
            "Command argv must be a non-empty sequence of strings.",
            "Pass argv as a list/tuple like ['bazel', 'test', '//pkg:t'].")
    if not argv:
        raise gate_error("Command argv cannot be empty.",
                         "Provide a test command token list.")
    cleaned: list[str] = []
    for idx, tok in enumerate(argv):
        if not isinstance(tok, str):
            raise gate_error(
                f"argv[{idx}] must be str, got {type(tok).__name__}.",
                "Convert every argv element to a plain UTF-8 str.",
                index=idx)
        if "\x00" in tok:
            raise gate_error(f"argv[{idx}] contains a forbidden NUL byte.",
                             "Remove NUL bytes from command-line arguments.",
                             index=idx)
        if tok == "":
            raise gate_error(f"argv[{idx}] is an empty string token.",
                             "Remove empty tokens or supply a non-empty value.",
                             index=idx)
        ensure_utf8_scalar(tok, f"argv[{idx}]")
        cleaned.append(tok)
    if not cleaned[0].strip():
        raise gate_error("Executable argv[0] cannot be whitespace-only.",
                         "Provide a valid executable name or path in argv[0].")
    return tuple(cleaned)


def _parse_env_short_cluster(tok: str) -> tuple[str, str] | None:
    """Parses bundled GNU `env` short flags, returning `(arg_flag, tail)`."""
    if not tok.startswith("-") or tok.startswith("--") or len(tok) < 2:
        return None
    for pos in range(1, len(tok)):
        ch = tok[pos]
        if ch in ("u", "C", "S"):
            return (ch, tok[pos + 1:])
        if ch not in ("i", "0", "v"):
            return None
    return ("", "")


def _scan_env_prefix(
    tokens: tuple[str, ...],) -> tuple[int, tuple[tuple[int, str], ...]]:
    """Scans leading `env` wrapper options and returns `(cmd_idx, -S items)`."""
    found: list[tuple[int, str]] = []
    idx = 0
    while idx < len(tokens) and exe_stem(tokens[idx]) == "env":
        idx += 1
        while idx < len(tokens):
            tok = tokens[idx]
            if tok == "--":
                idx += 1
                break
            if tok in ("--unset", "--chdir"):
                idx = min(idx + 2, len(tokens))
                continue
            if tok == "--split-string":
                if idx + 1 < len(tokens):
                    found.append((idx + 1, tokens[idx + 1]))
                idx = min(idx + 2, len(tokens))
                continue
            if tok.startswith("--split-string="):
                found.append((idx, tok.partition("=")[2]))
                idx += 1
                continue
            if (tok.startswith(("--unset=", "--chdir=")) or
                    tok in _ENV_BOOL_LONG_FLAGS or _ENV_ASSIGN_RE.match(tok)):
                idx += 1
                continue
            short = _parse_env_short_cluster(tok)
            if short is None:
                break
            flag_ch, tail = short
            if not flag_ch:
                idx += 1
            elif flag_ch == "S":
                if tail:
                    found.append((idx, tail))
                    idx += 1
                else:
                    if idx + 1 < len(tokens):
                        found.append((idx + 1, tokens[idx + 1]))
                    idx = min(idx + 2, len(tokens))
            else:
                idx = idx + 1 if tail else min(idx + 2, len(tokens))
    while idx < len(tokens) and _ENV_ASSIGN_RE.match(tokens[idx]):
        idx += 1
    return (idx, tuple(found))


def skip_env_wrapper(tokens: tuple[str, ...]) -> int:
    """Returns index past leading `env` wrapper flags, or `len(tokens)`."""
    return _scan_env_prefix(tokens)[0]


def extract_env_split_strings(
        tokens: tuple[str, ...]) -> tuple[tuple[int, str], ...]:
    """Returns `(token_index, payload)` pairs from leading `env -S` options."""
    return _scan_env_prefix(tokens)[1]


def find_bazel_subcmd(tokens: tuple[str, ...],
                      start: int) -> tuple[int, str] | None:
    """Finds the Bazel/Blaze subcommand index past startup options."""
    if start >= len(tokens) or not is_bazel_exe(tokens[start]):
        return None
    idx = start + 1
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--":
            return None
        if tok.startswith("-"):
            idx += (2 if ("=" not in tok and tok in _BAZEL_STARTUP_VALUE_FLAGS)
                    else 1)
            continue
        return (idx, tok)
    return None


def find_shell_payload(tokens: tuple[str, ...],
                       start: int) -> tuple[int, str] | None:
    """Returns `(token_index, script)` for `sh -c`/`bash -lc`/`cmd /c`."""
    if start >= len(tokens):
        return None
    stem = exe_stem(tokens[start])
    if stem not in _SHELL_EXES:
        return None
    saw_c = False
    idx = start + 1
    while idx < len(tokens):
        tok = tokens[idx]
        if stem == "cmd":
            if tok.lower() == "/c":
                return (idx + 1,
                        tokens[idx + 1]) if idx + 1 < len(tokens) else None
            idx += 1
            continue
        if tok == "--":
            return (idx + 1,
                    tokens[idx +
                           1]) if (saw_c and idx + 1 < len(tokens)) else None
        if tok in _SHELL_OPT_VALUE_FLAGS:
            idx += 2
            continue
        if tok.startswith("-") and not tok.startswith("--"):
            if "c" in tok[1:]:
                saw_c = True
            idx += 1
            continue
        if tok.startswith("--") or tok.startswith("+"):
            idx += 1
            continue
        return (idx, tok) if saw_c else None
    return None


def split_shell_segments(script: str) -> tuple[tuple[str, ...], ...]:
    """Splits an inline shell script into token segments across separators."""
    try:
        lexer = shlex.shlex(script,
                            posix=True,
                            punctuation_chars=_SHELL_PUNCT_CHARS)
        lexer.commenters = ""
        lexer.whitespace = " \t\r"
        lexer.whitespace_split = True
        raw = list(lexer)
    except ValueError:
        raw = [p for p in _SHELL_FALLBACK_RE.split(script) if p]
    segs: list[tuple[str, ...]] = []
    cur: list[str] = []
    for tok in raw:
        if tok and set(tok) <= _SHELL_DELIM_CHARS:
            if cur:
                segs.append(tuple(cur))
                cur = []
        else:
            cur.append(tok)
    if cur:
        segs.append(tuple(cur))
    return tuple(segs)


def expand_env_split_segments(
        env_splits: tuple[tuple[int, str], ...],
        tail: tuple[str, ...]) -> tuple[tuple[str, ...], ...]:
    """Combines split `env -S` tokens with trailing `argv` tokens."""
    prefix: list[str] = []
    expanded: list[tuple[str, ...]] = []
    for _, script in env_splits:
        segs = split_shell_segments(script)
        if not segs:
            continue
        if len(segs) == 1:
            prefix.extend(segs[0])
        else:
            expanded.append((*prefix, *segs[0]))
            expanded.extend(segs[1:-1])
            prefix = list(segs[-1])
    combined = (*prefix, *tail)
    if combined:
        expanded.append(combined)
    return tuple(expanded)


def detect_runner_kind_tokens(tokens: tuple[str, ...]) -> RunnerKind:
    """Identifies the test runner family for already-tokenized `tokens`."""
    start = skip_env_wrapper(tokens)
    if start >= len(tokens):
        return RunnerKind.GENERIC
    stem = exe_stem(tokens[start])
    if is_bazel_exe(tokens[start]):
        return RunnerKind.BAZEL
    if find_shell_payload(tokens, start) is not None:
        return RunnerKind.SHELL
    if stem in ("pytest", "py.test"):
        return RunnerKind.PYTEST
    if stem in _PYTHON_EXES or _PY_VER_RE.match(stem):
        for i in range(start + 1, len(tokens) - 1):
            if tokens[i] == "-m":
                mod = tokens[i + 1].lower()
                if mod == "pytest":
                    return RunnerKind.PYTEST
                if mod == "unittest":
                    return RunnerKind.UNITTEST
                break
    if stem in ("vitest", "jest"):
        return RunnerKind.VITEST if stem == "vitest" else RunnerKind.JEST
    if stem in _NODE_WRAPPERS and start + 1 < len(tokens):
        nxt = exe_stem(tokens[start + 1])
        if nxt == "vitest":
            return RunnerKind.VITEST
        if nxt == "jest":
            return RunnerKind.JEST
    if (stem == "cargo" and start + 1 < len(tokens) and
            tokens[start + 1] in ("test", "nextest")):
        return RunnerKind.CARGO
    if stem == "go" and start + 1 < len(tokens) and tokens[start + 1] == "test":
        return RunnerKind.GO_TEST
    if stem in ("gradle", "gradlew"):
        return RunnerKind.GRADLE
    if stem in ("mvn", "mvnw"):
        return RunnerKind.MAVEN
    return RunnerKind.GENERIC


def detect_runner_kind(argv: Sequence[str]) -> RunnerKind:
    """Identifies the test runner family for validated `argv` tokens."""
    return detect_runner_kind_tokens(validate_argv_tokens(argv))


def classify_cache_flag_token(tokens: tuple[str, ...], idx: int,
                              end: int) -> tuple[bool | None, int]:
    """Interprets a Bazel test cache/config token; returns `(disabled?, step)`.

    Returns `True` when caching is disabled (`--nocache_test_results`,
    `--cache_test_results=no`), `False` when caching may be enabled/reset
    (`--cache_test_results=yes|auto`, `--nocache_test_results=false`, or
    `--config`), and `None` when the token is unrelated.
    """
    name, has_eq, raw_val = tokens[idx].partition("=")
    low = name.lower()
    nxt = tokens[idx + 1] if idx + 1 < end else None
    if low == NOCACHE_TEST_RESULTS_FLAG:
        if has_eq:
            return (raw_val.strip().lower() in TRUE_LITS, 1)
        if nxt is not None and nxt.strip().lower() in (FALSE_LITS |
                                                       AUTO_CACHE_LITS):
            return (False, 2)
        if nxt is not None and nxt.strip().lower() in TRUE_LITS:
            return (True, 2)
        return (True, 1)
    if low == CACHE_TEST_RESULTS_FLAG:
        if has_eq:
            return (raw_val.strip().lower() in FALSE_LITS, 1)
        if nxt is not None and not nxt.startswith("-"):
            return (nxt.strip().lower() in FALSE_LITS, 2)
        return (False, 1)
    if low == "--config":
        return (False, 1 if has_eq or nxt is None else 2)
    return (None, 1)


def _bazel_value_flag_step(tokens: tuple[str, ...], idx: int, end: int) -> int:
    name, has_eq, _ = tokens[idx].partition("=")
    if not has_eq and idx + 1 < end and (name in _BAZEL_SHORT_VALUE_FLAGS or
                                         name.lower()
                                         in _BAZEL_CMD_VALUE_FLAGS):
        return 2
    return 1


def find_bazel_sep_index(tokens: tuple[str, ...], start: int) -> int:
    """Finds Bazel `--` separator index past `start`, skipping option values."""
    idx = start
    end = len(tokens)
    while idx < end:
        if tokens[idx] == "--":
            return idx
        state, step = classify_cache_flag_token(tokens, idx, end)
        if state is not None:
            idx += step
            continue
        idx += _bazel_value_flag_step(tokens, idx, end)
    return end


def is_bazel_nocache_effective(tokens: tuple[str, ...], start: int,
                               end: int) -> bool:
    """Evaluates left-to-right effective caching state over `[start, end)`."""
    cache_disabled = False
    idx = start
    while idx < end:
        state, step = classify_cache_flag_token(tokens, idx, end)
        if state is not None:
            cache_disabled = state
            idx += step
            continue
        idx += _bazel_value_flag_step(tokens, idx, end)
    return cache_disabled


def inject_nocache_tokens(
        tokens: tuple[str, ...]) -> tuple[tuple[str, ...], bool]:
    """Idempotently inserts `--nocache_test_results` after flags before `--`."""
    sub = find_bazel_subcmd(tokens, skip_env_wrapper(tokens))
    if sub is None or sub[1] not in BAZEL_TEST_SUBCMDS:
        return (tokens, False)
    sub_idx = sub[0]
    sep_idx = find_bazel_sep_index(tokens, sub_idx + 1)
    if is_bazel_nocache_effective(tokens, sub_idx + 1, sep_idx):
        return (tokens, False)
    # Insert at `sep_idx` so `--nocache_test_results` follows any `--config=`
    # flag (last-flag-wins precedence) while remaining strictly before `--`.
    updated = (*tokens[:sep_idx], NOCACHE_TEST_RESULTS_FLAG, *tokens[sep_idx:])
    return (updated, True)


def inject_nocache_test_results(
        argv: Sequence[str]) -> tuple[tuple[str, ...], bool]:
    """Idempotently inserts `--nocache_test_results` for Bazel/Blaze `test`."""
    return inject_nocache_tokens(validate_argv_tokens(argv))
