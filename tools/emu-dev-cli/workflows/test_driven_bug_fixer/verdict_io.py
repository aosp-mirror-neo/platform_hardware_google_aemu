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
"""Command parsing, safe target-file I/O, and verdict persistence helpers."""

from __future__ import annotations

import contextlib
import os
from pathlib import Path
import stat

from core.errors import FormalGateError, redact_sensitive_text
from lib.formal.red_green import (
    RedGreenPhase,
    RedGreenStatus,
    RedGreenVerdict,
)

try:
    from workflows.test_driven_bug_fixer.target_utils import (
        MAX_TEST_TARGET_BYTES,
        SHELL_OPS,
        SYMLINK_ERRNOS,
        atomic_write_utf8,
        check_target_regular_or_absent,
        err_stat,
        is_placeholder,
        single_line_text,
        split_cmd_tokens,
        validate_test_command,
    )
except ImportError:
    from target_utils import (  # type: ignore[import-not-found,no-redef]
        MAX_TEST_TARGET_BYTES,
        SHELL_OPS,
        SYMLINK_ERRNOS,
        atomic_write_utf8,
        check_target_regular_or_absent,
        err_stat,
        is_placeholder,
        single_line_text,
        split_cmd_tokens,
        validate_test_command,
    )

MAX_VERDICT_BYTES = 1048576
MAX_EXCERPT_CHARS = 600
LEGACY_TEST_CMD_TOKENS = frozenset({"{test-cmd}"})
LEGACY_TARGET_TOKENS = frozenset({"{test-target-file}"})
LEGACY_VERDICT_TOKENS = frozenset(
    {"{red-verdict-file}", "{green-verdict-file}"}
)

__all__ = [
    "LEGACY_TARGET_TOKENS",
    "LEGACY_TEST_CMD_TOKENS",
    "LEGACY_VERDICT_TOKENS",
    "MAX_EXCERPT_CHARS",
    "MAX_TEST_TARGET_BYTES",
    "MAX_VERDICT_BYTES",
    "SHELL_OPS",
    "check_prior_verdict",
    "clear_stale_verdict",
    "err_stat",
    "format_verdict_summary",
    "is_placeholder",
    "load_prior_red_verdict",
    "norm_legacy",
    "parse_test_command",
    "read_test_target_file",
    "single_line_text",
    "split_cmd_tokens",
    "write_verdict_file",
]


def norm_legacy(
    val: str | os.PathLike[str] | None,
    legacy: frozenset[str],
) -> str | None:
    """Returns `None` for legacy unexpanded workflow placeholder tokens."""
    if val is None:
        return None
    raw = os.fspath(val)
    return None if raw.strip() in legacy else raw


def parse_test_command(
    raw_cmd: str, *, source: str = "test command"
) -> tuple[tuple[str, ...] | None, str | None]:
    """Parses and validates a single-line test command (`shell=False`)."""
    _, toks, err = validate_test_command(
        raw_cmd,
        source=source,
        include_newline_in_limit=False,
        redact=redact_sensitive_text,
    )
    return toks, err


def _read_bounded_regular_file(
    tgt: Path, label: str, max_bytes: int
) -> tuple[bytes | None, str | None]:
    """Safely reads up to `max_bytes` from a non-symlink regular file."""
    # O_NOFOLLOW closes lstat/open symlink races; O_NONBLOCK prevents FIFO
    # hangs; O_BINARY disables Windows CRT text-mode CRLF/Ctrl-Z mangling.
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        st_pre = os.lstat(tgt)
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        why = (
            "symlink"
            if exc.errno in SYMLINK_ERRNOS
            else redact_sensitive_text(str(exc))
        )
        return None, f"Error: Cannot stat {label} '{tgt}': {why}"
    if err := err_stat(st_pre, tgt, label, max_bytes):
        return None, err
    try:
        fd = os.open(tgt, flags)
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        why = (
            "symlink"
            if exc.errno in SYMLINK_ERRNOS
            else redact_sensitive_text(str(exc))
        )
        return None, f"Error: Cannot read {label} '{tgt}': {why}"
    fd_open = True
    try:
        if err := err_stat(os.fstat(fd), tgt, label, max_bytes):
            return None, err
        stream = os.fdopen(fd, "rb")
        fd_open = False
        with stream:
            raw = stream.read(max_bytes + 1)
    except OSError as exc:
        msg = redact_sensitive_text(str(exc))
        return None, f"Error: Cannot read {label} '{tgt}': {msg}"
    finally:
        if fd_open:
            with contextlib.suppress(OSError):
                os.close(fd)
    if len(raw) > max_bytes:
        return None, f"Error: {label} '{tgt}' exceeds {max_bytes} bytes."
    return raw, None


def read_test_target_file(
    path: str | os.PathLike[str],
) -> tuple[str | None, str | None]:
    """Safely reads a single-line target file (`None, None` if absent)."""
    raw_p = os.fspath(path)
    if "\x00" in raw_p:
        return None, "Error: Test target path contains a NUL byte."
    if is_placeholder(raw_p):
        return None, f"Error: Unexpanded placeholder target '{raw_p.strip()}'."
    tgt = Path(raw_p)
    raw, err = _read_bounded_regular_file(
        tgt, "test target", MAX_TEST_TARGET_BYTES
    )
    if err is not None or raw is None:
        return None, err
    try:
        return single_line_text(
            raw.decode("utf-8", errors="strict"), f"'{tgt}'"
        )
    except UnicodeDecodeError as exc:
        return None, f"Error: '{tgt}' is not valid UTF-8: {exc}"


def clear_stale_verdict(out: str | os.PathLike[str] | None) -> None:
    """Unlinks a pre-existing regular verdict file without touching symlinks."""
    if out is None:
        return
    raw_p = os.fspath(out).strip()
    if not raw_p or "\x00" in raw_p or is_placeholder(raw_p):
        return
    tgt = Path(raw_p)
    try:
        if stat.S_ISREG(os.lstat(tgt).st_mode):
            tgt.unlink(missing_ok=True)
    except OSError:
        return


def write_verdict_file(
    out: str | os.PathLike[str], verdict: RedGreenVerdict
) -> str | None:
    """Atomically writes `verdict` JSON (`0o600`), refusing symlinks/non-files."""
    raw_p = os.fspath(out)
    if not raw_p.strip() or "\x00" in raw_p:
        return "Error: --verdict-out must be non-empty without NUL."
    if is_placeholder(raw_p):
        return (
            f"Error: Refusing unexpanded placeholder in --verdict-out: "
            f"'{raw_p.strip()}'."
        )
    tgt = Path(raw_p)
    try:
        if err := check_target_regular_or_absent(tgt, "verdict output"):
            return err
    except OSError as exc:
        msg = redact_sensitive_text(str(exc))
        return f"Error: Cannot stat verdict output '{tgt}': {msg}"
    payload = verdict.to_json(indent=2) + "\n"
    try:
        return atomic_write_utf8(
            tgt,
            payload,
            label="verdict output",
            temp_fallback="verdict",
            prechecked=True,
        )
    except OSError as exc:
        msg = redact_sensitive_text(str(exc))
        return f"Error: Verdict write failed for '{tgt}': {msg}"


def _validate_prior_path(prior: str | None) -> tuple[Path | None, str | None]:
    """Validates an optional `--prior-verdict` path without touching disk."""
    if prior is None or not prior.strip():
        return None, None
    if "\x00" in prior:
        return None, "Error: --prior-verdict contains a NUL byte."
    if is_placeholder(prior):
        return None, (
            f"Error: Refusing unexpanded placeholder in --prior-verdict: "
            f"'{prior.strip()}'."
        )
    return Path(prior), None


def check_prior_verdict(prior: str | None) -> tuple[bool, str | None]:
    """Returns `(exists_regular, err)` for an optional prior RED verdict."""
    tgt, path_err = _validate_prior_path(prior)
    if path_err is not None or tgt is None:
        return False, path_err
    try:
        st = os.lstat(tgt)
    except FileNotFoundError:
        return False, None
    except OSError as exc:
        msg = redact_sensitive_text(str(exc))
        return False, f"Error: Cannot stat prior verdict '{tgt}': {msg}"
    if err := err_stat(st, tgt, "prior verdict"):
        return False, err
    return True, None


def load_prior_red_verdict(
    prior: str | None,
) -> tuple[RedGreenVerdict | None, str | None]:
    """Loads and validates a passing prior RED verdict (`None, None` if absent)."""
    tgt, path_err = _validate_prior_path(prior)
    if path_err is not None or tgt is None:
        return None, path_err
    raw, err = _read_bounded_regular_file(
        tgt, "prior verdict", MAX_VERDICT_BYTES
    )
    if err is not None or raw is None:
        return None, err
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        return (
            None,
            f"Error: Invalid prior RED verdict '{tgt}' (not valid UTF-8): {exc}",
        )
    try:
        verdict = RedGreenVerdict.from_json(text)
    except FormalGateError as exc:
        msg = redact_sensitive_text(str(exc))
        return None, f"Error: Invalid prior RED verdict '{tgt}': {msg}"
    if (
        verdict.phase is not RedGreenPhase.RED
        or not verdict.passed
        or verdict.status is not RedGreenStatus.RED_CONFIRMED
    ):
        return (
            None,
            f"Error: Prior verdict '{tgt}' is not a passing RED verdict "
            f"(phase={verdict.phase.value}, status={verdict.status.value}, "
            f"passed={verdict.passed}). Next step: re-run Step 1 RED "
            "verification so the test fails on an assertion first.",
        )
    return verdict, None


def _tail_excerpt(text: str) -> str:
    stripped = text.strip()
    if len(stripped) > MAX_EXCERPT_CHARS:
        return f"...{stripped[-MAX_EXCERPT_CHARS:]}"
    return stripped


def format_verdict_summary(verdict: RedGreenVerdict) -> str:
    """Formats a concise, redacted `RedGreenVerdict` summary."""
    fk = verdict.failure_kind.value if verdict.failure_kind else "none"
    rc = f" rc={verdict.returncode}" if verdict.returncode is not None else ""
    ph = verdict.phase.value.upper()
    out = [
        f"RedGreenVerdict [{ph}] status={verdict.status.value} "
        f"failure_kind={fk} runner={verdict.runner_kind.value}{rc}",
        f"  command: {' '.join(verdict.effective_argv)}",
    ]
    if verdict.injected_flags:
        out.append(f"  injected_flags: {' '.join(verdict.injected_flags)}")
    if verdict.rejected_flags:
        joined = ", ".join(sorted(verdict.rejected_flags))
        out.append(f"  rejected_flags: {joined}")
    if verdict.summary:
        out.append(f"  summary: {verdict.summary}")
    if verdict.evidence_lines:
        out.append("  evidence:")
        out.extend(f"    {line}" for line in verdict.evidence_lines)
    if not verdict.passed:
        if verdict.remediation:
            out.append(f"  remediation: {verdict.remediation}")
        if verdict.stderr_excerpt.strip():
            out.append(
                f"  stderr_excerpt: {_tail_excerpt(verdict.stderr_excerpt)}"
            )
        if verdict.stdout_excerpt.strip():
            out.append(
                f"  stdout_excerpt: {_tail_excerpt(verdict.stdout_excerpt)}"
            )
    return "\n".join(out)
