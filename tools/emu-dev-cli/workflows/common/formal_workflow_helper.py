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
"""Shared stdlib-only init and report gate helpers for formal workflows.

Provides two `--mode` entrypoints invoked by `yaml_runner.py` (`shell=False`):
- `formal-dir`: Validates `--slug` and resolves an expanded absolute scratch
  directory strictly inside `~/.cache/emu-dev-cli/formal/<workflow>/`.
- `verify-report`: Atomically validates that a report file is a non-symlink
  regular file containing non-empty, valid UTF-8 Markdown text.
"""

from __future__ import annotations

import argparse
import codecs
from collections.abc import Sequence
import contextlib
import errno
import os
from pathlib import Path
import re
import stat
import sys
from typing import BinaryIO

_WORKFLOW_PATTERN = r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}"
_STATE_ID_PATTERN = r"[A-Za-z0-9_-]{1,64}"
_WORKFLOW_RE = re.compile(rf"^{_WORKFLOW_PATTERN}\Z")
_STATE_ID_RE = re.compile(rf"^{_STATE_ID_PATTERN}\Z")
_PLACEHOLDER_RE = re.compile(r"^\{[a-zA-Z0-9_.-]+\}\Z")
_MAX_SLUG_CHARS = 64
_MAX_SLUG_BYTES = 128
_PREVIEW_CHARS = 64
_SCAN_CHUNK_BYTES = 8192
_MAX_REPORT_SCAN_BYTES = 262144
_MAX_UTF8_CONT_BYTES = 3
_SYMLINK_ERRNOS = frozenset(
    code
    for code in (
        errno.ELOOP,
        getattr(errno, "EMLINK", -1),
        getattr(errno, "EFTYPE", -1),
    )
    if code > 0
)


def _preview(value: str, limit: int = _PREVIEW_CHARS) -> str:
    """Returns a length-bounded repr for diagnostic error messages."""
    shown = value if len(value) <= limit else f"{value[:limit]}..."
    return repr(shown)


def validate_slug(slug: str) -> str:
    """Validates a single-segment Unicode directory slug (rejects traversal)."""
    raw = str(slug) if slug is not None else ""
    if any(ch in raw for ch in ("\x00", "\n", "\r")):
        raise ValueError("slug must not contain NUL or newline characters.")
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("slug must be non-empty.")
    if len(cleaned) > _MAX_SLUG_CHARS:
        raise ValueError(
            f"slug must be at most {_MAX_SLUG_CHARS} characters "
            f"(got {len(cleaned)}: {_preview(cleaned)})."
        )
    if cleaned.startswith("-"):
        raise ValueError(
            f"slug must not start with '-' (got {_preview(cleaned)})."
        )
    if not all(ch.isalnum() or ch in ("_", "-") for ch in cleaned):
        raise ValueError(
            f"slug {_preview(cleaned)} may contain only letters, digits, "
            "'_' and '-'."
        )
    byte_len = len(cleaned.encode("utf-8", errors="strict"))
    if byte_len > _MAX_SLUG_BYTES:
        raise ValueError(
            f"slug exceeds {_MAX_SLUG_BYTES} UTF-8 bytes "
            f"(got {byte_len} bytes: {_preview(cleaned)})."
        )
    return cleaned


def _reject_symlink_component(candidate: Path) -> None:
    """Rejects `candidate` when `os.lstat` reveals a symlink or symlink loop."""
    try:
        st = os.lstat(candidate)
    except FileNotFoundError:
        return
    except OSError as exc:
        if exc.errno in _SYMLINK_ERRNOS:
            raise ValueError(
                f"Refusing symlink in formal-dir path: '{candidate}'."
            ) from exc
        raise
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(
            f"Refusing symlink in formal-dir path: '{candidate}'."
        )


def resolve_formal_dir(
    workflow: str,
    slug: str,
    state_id: str,
    *,
    home_dir: str | os.PathLike[str] | None = None,
) -> Path:
    """Resolves an expanded absolute staging dir under `~/.cache/emu-dev-cli/formal/`."""
    raw_wf = "" if workflow is None else str(workflow)
    wf = raw_wf.strip()
    if any(ch in raw_wf for ch in ("\x00", "\n", "\r")) or not _WORKFLOW_RE.match(
        wf
    ):
        raise ValueError(
            f"Invalid workflow name {_preview(raw_wf)} "
            f"(expected {_WORKFLOW_PATTERN})."
        )
    raw_sid = "" if state_id is None else str(state_id)
    sid = raw_sid.strip()
    if any(ch in raw_sid for ch in ("\x00", "\n", "\r")) or not _STATE_ID_RE.match(
        sid
    ):
        raise ValueError(
            f"Invalid state-id {_preview(raw_sid)} "
            f"(expected {_STATE_ID_PATTERN})."
        )
    clean_slug = validate_slug(slug)
    if home_dir is not None:
        raw_home = os.fspath(home_dir)
        if any(ch in raw_home for ch in ("\x00", "\n", "\r")):
            raise ValueError(
                "Invalid home_dir: must not contain NUL or newline characters."
            )
        if not raw_home.strip():
            raise ValueError("Invalid home_dir: must be non-empty.")
        if _PLACEHOLDER_RE.fullmatch(raw_home.strip()):
            raise ValueError(
                f"Refusing unexpanded placeholder home_dir: "
                f"'{raw_home.strip()}'."
            )
        root = Path(raw_home).expanduser().resolve()
    else:
        root = Path.home().expanduser().resolve()
    cli_cache = root / ".cache" / "emu-dev-cli"
    formal_root = cli_cache / "formal"
    base = formal_root / wf
    leaf = f"{clean_slug}-{sid}"
    target = base / leaf
    if target.parent != base or target.name != leaf:
        raise ValueError(
            f"Resolved formal-dir '{target}' escapes cache root '{base}'."
        )
    for candidate in (cli_cache, formal_root, base, target):
        _reject_symlink_component(candidate)
    return target


def _close_quietly(fd: int) -> None:
    with contextlib.suppress(OSError):
        os.close(fd)


def _check_report_stat(st: os.stat_result, tgt: Path) -> str | None:
    if stat.S_ISLNK(st.st_mode):
        return f"Refusing symlink report file: '{tgt}'."
    if not stat.S_ISREG(st.st_mode):
        return f"Refusing non-regular report file: '{tgt}'."
    return None


def _open_regular_report_fd(tgt: Path) -> tuple[int | None, str | None]:
    """Safely opens `tgt` with `O_NOFOLLOW | O_NONBLOCK | O_BINARY`."""
    # O_NOFOLLOW closes the lstat/open symlink TOCTOU gap; O_NONBLOCK prevents
    # hangs on FIFOs/devices; O_BINARY disables Windows CRT text-mode mangling.
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        st_pre = os.lstat(tgt)
        if err := _check_report_stat(st_pre, tgt):
            return None, err
        fd = os.open(tgt, flags)
    except FileNotFoundError:
        return None, f"Missing report file: '{tgt}'."
    except OSError as exc:
        if exc.errno in _SYMLINK_ERRNOS:
            return None, f"Refusing symlink report file: '{tgt}'."
        return None, f"Cannot read report file '{tgt}': {exc}"
    try:
        st = os.fstat(fd)
    except OSError as exc:
        _close_quietly(fd)
        return None, f"Cannot read report file '{tgt}': {exc}"
    if err := _check_report_stat(st, tgt):
        _close_quietly(fd)
        return None, err
    if st.st_size == 0:
        _close_quietly(fd)
        return None, f"Empty report file: '{tgt}'."
    return fd, None


def _decode_report_chunk(
    chunk: bytes,
    decoder: codecs.IncrementalDecoder,
    bom_checked: bool,
    *,
    final: bool = False,
) -> tuple[bool, bool]:
    """Decodes one byte chunk and returns `(bom_checked, has_non_whitespace)`."""
    text = decoder.decode(chunk, final=final)
    if not bom_checked and text:
        text = text.lstrip("\ufeff")
        bom_checked = True
    return bom_checked, bool(text.strip())


def _scan_utf8_report(
    stream: BinaryIO, tgt: Path, max_scan_bytes: int
) -> str | None:
    """Scans up to `max_scan_bytes` (plus <=3 continuation bytes) as UTF-8."""
    decoder = codecs.getincrementaldecoder("utf-8")("strict")
    scanned = 0
    bom_checked = False
    has_content = False
    reached_eof = False
    while scanned < max_scan_bytes:
        chunk = stream.read(min(_SCAN_CHUNK_BYTES, max_scan_bytes - scanned))
        if not chunk:
            reached_eof = True
            break
        if b"\x00" in chunk:
            return f"Invalid report file (binary/NUL byte): '{tgt}'."
        bom_checked, chunk_has = _decode_report_chunk(
            chunk, decoder, bom_checked
        )
        has_content = has_content or chunk_has
        scanned += len(chunk)
    # Drain at most 3 bytes to complete an in-flight UTF-8 scalar straddling
    # `max_scan_bytes` without discarding/skipping boundary continuation bytes.
    drained = 0
    while not reached_eof and decoder.getstate()[0] and drained < _MAX_UTF8_CONT_BYTES:
        nxt = stream.read(1)
        if not nxt:
            reached_eof = True
            break
        if nxt == b"\x00":
            return f"Invalid report file (binary/NUL byte): '{tgt}'."
        bom_checked, chunk_has = _decode_report_chunk(
            nxt, decoder, bom_checked
        )
        has_content = has_content or chunk_has
        drained += 1
    if reached_eof or decoder.getstate()[0]:
        _, tail_has = _decode_report_chunk(
            b"", decoder, bom_checked, final=True
        )
        has_content = has_content or tail_has
    if not has_content:
        return f"Empty or whitespace-only report file: '{tgt}'."
    return None


def verify_report_file(
    path: str | os.PathLike[str],
    *,
    max_scan_bytes: int = _MAX_REPORT_SCAN_BYTES,
) -> str | None:
    """Atomically verifies `path` is a non-empty regular UTF-8 text report."""
    if (
        isinstance(max_scan_bytes, bool)
        or not isinstance(max_scan_bytes, int)
        or max_scan_bytes <= 0
    ):
        raise ValueError(
            f"max_scan_bytes must be a positive integer "
            f"(got {max_scan_bytes!r})."
        )
    raw_p = os.fspath(path)
    if "\x00" in raw_p or not raw_p.strip():
        return "Error: Report path must be non-empty without NUL bytes."
    if _PLACEHOLDER_RE.fullmatch(raw_p.strip()):
        return (
            f"Error: Refusing unexpanded placeholder report path: "
            f"'{raw_p.strip()}'."
        )
    tgt = Path(raw_p)
    fd, open_err = _open_regular_report_fd(tgt)
    if open_err is not None or fd is None:
        return open_err
    try:
        stream = os.fdopen(fd, "rb")
    except OSError as exc:
        _close_quietly(fd)
        return f"Cannot read report file '{tgt}': {exc}"
    except BaseException:
        _close_quietly(fd)
        raise
    try:
        with stream:
            return _scan_utf8_report(stream, tgt, max_scan_bytes)
    except UnicodeDecodeError as exc:
        return f"Invalid report file (not valid UTF-8): '{tgt}': {exc}"
    except OSError as exc:
        return f"Cannot read report file '{tgt}': {exc}"


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for declarative formal workflow init/verifier commands."""
    parser = argparse.ArgumentParser(description="Formal workflow helper.")
    parser.add_argument(
        "--mode",
        required=True,
        choices=["formal-dir", "verify-report"],
    )
    parser.add_argument("--workflow", default="", help="Workflow name.")
    parser.add_argument("--slug", default="", help="Scratch directory slug.")
    parser.add_argument("--state-id", default="", help="Workflow state ID.")
    parser.add_argument("--path", default="", help="Report file path.")
    args = parser.parse_args(argv)
    if args.mode == "formal-dir":
        try:
            print(resolve_formal_dir(args.workflow, args.slug, args.state_id))
            return 0
        except (OSError, RuntimeError, UnicodeEncodeError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
    err = verify_report_file(args.path)
    if err is not None:
        print(err, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
