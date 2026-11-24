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
"""Stdlib-only command parsing, stat checks, and atomic write helpers."""

from __future__ import annotations

from collections.abc import Callable
import contextlib
import errno
import os
from pathlib import Path
import re
import shlex
import stat
import tempfile

MAX_TEST_TARGET_BYTES = 4096
SHELL_OPS = frozenset({"&&", "||", ";", "|", "&", ">", ">>", "<", "<<"})
PLACEHOLDER_RE = re.compile(r"^\{[a-zA-Z0-9_.-]+\}\Z")
SYMLINK_ERRNOS = frozenset(
    code
    for code in (
        errno.ELOOP,
        getattr(errno, "EMLINK", -1),
        getattr(errno, "EFTYPE", -1),
    )
    if code > 0
)


def is_placeholder(text: str) -> bool:
    """Returns True when `text` is a bare `{placeholder}` token."""
    return bool(PLACEHOLDER_RE.fullmatch(text.strip()))


def _is_windows() -> bool:
    return os.name == "nt"


def split_cmd_tokens(body: str) -> list[str]:
    """Splits a single-line command, preserving Windows backslashes."""
    if not _is_windows():
        return shlex.split(body, posix=True)
    lex = shlex.shlex(body, posix=True)
    lex.whitespace_split = True
    lex.commenters = ""
    lex.escape = ""
    lex.escapedquotes = ""
    return list(lex)


def err_stat(
    st: os.stat_result, target: Path, label: str, cap: int = 0
) -> str | None:
    """Validates `st` refers to a non-symlink regular file under `cap` bytes."""
    if stat.S_ISLNK(st.st_mode):
        return f"Error: Refusing symlink {label} '{target}'."
    if not stat.S_ISREG(st.st_mode):
        return f"Error: {label} '{target}' is not a regular file."
    if cap and st.st_size > cap:
        return f"Error: {label} '{target}' exceeds {cap} bytes."
    return None


def check_target_regular_or_absent(target: Path, label: str) -> str | None:
    """Rejects existing symlink/non-regular paths via `lstat` (absent ok)."""
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        return None
    return err_stat(st, target, label)


def single_line_text(text: str, label: str) -> tuple[str | None, str | None]:
    """Validates non-empty single-line text without NUL bytes."""
    if "\x00" in text:
        return None, f"Error: {label} contains a NUL byte."
    body = text.strip()
    if not body:
        return None, f"Error: {label} is empty."
    if "\n" in body or "\r" in body:
        return None, f"Error: {label} must be a single-line command."
    return body, None


def validate_test_command(
    raw_cmd: str,
    *,
    source: str = "test command",
    include_newline_in_limit: bool = False,
    redact: Callable[[str], str] | None = None,
) -> tuple[str | None, tuple[str, ...] | None, str | None]:
    """Validates and tokenizes a single-line test command (`shell=False`)."""
    body, err = single_line_text(raw_cmd, source)
    if err or body is None:
        return None, None, err
    if is_placeholder(body):
        return (
            None,
            None,
            f"Error: Unexpanded placeholder in {source}: '{body}'.",
        )
    try:
        byte_len = len(body.encode("utf-8", errors="strict"))
        effective_len = byte_len + (1 if include_newline_in_limit else 0)
        if effective_len > MAX_TEST_TARGET_BYTES:
            note = " (with newline)" if include_newline_in_limit else ""
            return (
                None,
                None,
                f"Error: {source} exceeds {MAX_TEST_TARGET_BYTES} bytes{note}.",
            )
        toks = split_cmd_tokens(body)
    except (UnicodeEncodeError, ValueError) as exc:
        msg = redact(str(exc)) if redact is not None else str(exc)
        return None, None, f"Error: Invalid {source} ({msg})."
    if not toks or any(t == "" for t in toks) or not toks[0].strip():
        return None, None, f"Error: {source} contains an empty or blank token."
    op = next((t for t in toks if t in SHELL_OPS), None)
    if op is not None:
        return (
            None,
            None,
            f"Error: {source} disallows shell operator {op!r} under "
            "shell=False. Next step: pass a single direct test command "
            "without shell chaining or redirection.",
        )
    return body, tuple(toks), None


def safe_temp_prefix(name: str, fallback: str = "tmp") -> str:
    """Bounds temp-file prefix under 48 UTF-8 bytes to avoid ENAMETOOLONG."""
    head = name.encode("utf-8", errors="ignore")[:48].decode(
        "utf-8", errors="ignore"
    )
    return f".{head or fallback}."


def atomic_write_utf8(
    target: Path,
    payload: str,
    *,
    label: str,
    temp_fallback: str = "tmp",
    prechecked: bool = False,
) -> str | None:
    """Atomically writes LF-normalized UTF-8 `payload` (`0o600`) to `target`."""
    if not prechecked:
        if err := check_target_regular_or_absent(target, label):
            return err
    target.parent.mkdir(parents=True, exist_ok=True)
    fd: int | None = None
    tmp: str | None = None
    try:
        fd, tmp = tempfile.mkstemp(
            prefix=safe_temp_prefix(target.name, temp_fallback),
            dir=target.parent,
        )
        fh = os.fdopen(fd, "w", encoding="utf-8", newline="\n")
        fd = None
        with fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        if err := check_target_regular_or_absent(target, label):
            return err
        os.replace(tmp, target)
        tmp = None
        return None
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
        if tmp is not None:
            with contextlib.suppress(OSError):
                Path(tmp).unlink(missing_ok=True)
