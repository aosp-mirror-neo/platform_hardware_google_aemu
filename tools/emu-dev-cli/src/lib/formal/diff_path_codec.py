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
"""Pure zero-I/O Git unified diff path unquoting and header splitting."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final, Literal

from lib.formal.anchor_primitives import (
    FormalGateError,
    normalize_relative_path,
)

__PURE_ZERO_IO__: Final[bool] = True

PrefixMode = Literal["a/", "b/", "auto", "none"]
DEV_NULL_PATH: Final[str] = "/dev/null"

_C_ESCAPE_BYTES: Final[Mapping[str, int]] = MappingProxyType({
    "a": 0x07,
    "b": 0x08,
    "f": 0x0C,
    "n": 0x0A,
    "r": 0x0D,
    "t": 0x09,
    "v": 0x0B,
    "\\": 0x5C,
    '"': 0x22,
})
_OCTAL_DIGITS: Final[frozenset[str]] = frozenset("01234567")


def _bad_quoted(msg: str, fix: str) -> FormalGateError:
    return FormalGateError(msg,
                           error_code="INVALID_QUOTED_PATH",
                           remediation=fix)


def decode_quoted_git_token(text: str, start: int = 0) -> tuple[str, int]:
    """Reads one C-quoted Git path token starting at `text[start] == '\"'`.

    Raises `FormalGateError` on unclosed quotes, invalid C/octal escapes,
    lone UTF-16 surrogates, or malformed UTF-8 byte sequences.
    """
    n = len(text)
    if start >= n or text[start] != '"':
        raise _bad_quoted(
            f"Expected opening quote in {text!r}.",
            "Regenerate the patch without truncating header quotes.",
        )
    buf = bytearray()
    idx = start + 1
    while idx < n:
        ch = text[idx]
        if ch == '"':
            try:
                return bytes(buf).decode("utf-8", errors="strict"), idx + 1
            except UnicodeDecodeError as exc:
                raise FormalGateError(
                    f"Invalid UTF-8 bytes in quoted path "
                    f"{text[start:idx + 1]!r}.",
                    error_code="INVALID_UTF8_PATH",
                    remediation="Ensure filenames are valid UTF-8 or use "
                    "'git -c core.quotePath=false diff'.",
                    cause=exc,
                ) from exc
        if ch != "\\":
            try:
                buf.extend(ch.encode("utf-8", errors="strict"))
            except UnicodeEncodeError as exc:
                raise FormalGateError(
                    f"Lone surrogate code point in quoted path {text!r}.",
                    error_code="INVALID_UTF8_PATH",
                    remediation="Pass valid UTF-8 diff text without "
                    "surrogateescape characters.",
                    cause=exc,
                ) from exc
            idx += 1
            continue
        if idx + 1 >= n:
            raise _bad_quoted(
                f"Truncated escape in quoted path {text!r}.",
                "Verify the diff header was not cut off inside an escape.",
            )
        nxt = text[idx + 1]
        if nxt in _C_ESCAPE_BYTES:
            buf.append(_C_ESCAPE_BYTES[nxt])
            idx += 2
            continue
        if nxt in _OCTAL_DIGITS:
            oct_seq = text[idx + 1:idx + 4]
            if len(oct_seq) != 3 or not all(c in _OCTAL_DIGITS
                                            for c in oct_seq):
                raise _bad_quoted(
                    f"Malformed octal escape '\\{oct_seq}' in {text!r}.",
                    "Use standard 3-digit Git octal escapes (\\000..\\377).",
                )
            byte_val = int(oct_seq, 8)
            if byte_val > 0xFF:
                raise _bad_quoted(
                    f"Octal escape '\\{oct_seq}' ({byte_val}) > 255 in "
                    f"{text!r}.",
                    "Keep octal escapes within single-byte range \\000..\\377.",
                )
            buf.append(byte_val)
            idx += 4
            continue
        raise _bad_quoted(
            f"Unsupported escape '\\{nxt}' in quoted path {text!r}.",
            "Use valid Git C-escapes (\\\\, \\\", \\a\\b\\f\\n\\r\\t\\v, "
            "or \\NNN octal).",
        )
    raise _bad_quoted(
        f"Unclosed double quote in diff path: {text!r}.",
        "Ensure quoted diff filenames end with a closing '\"'.",
    )


def _strip_diff_prefix(path: str, strip_prefix: PrefixMode) -> str:
    """Strips an optional `a/` or `b/` Git diff prefix."""
    if path == DEV_NULL_PATH:
        return path
    if strip_prefix == "a/":
        return path[2:] if path.startswith("a/") else path
    if strip_prefix == "b/":
        return path[2:] if path.startswith("b/") else path
    if strip_prefix == "auto":
        return path[2:] if path.startswith(("a/", "b/")) else path
    if strip_prefix == "none":
        return path
    raise ValueError(
        f"Invalid strip_prefix={strip_prefix!r}: expected 'a/', 'b/', "
        "'auto', or 'none'.")


def _sanitize_path(raw: str, *, allow_dev_null: bool) -> str:
    """Validates a decoded POSIX diff path against traversal and collisions."""
    if raw == DEV_NULL_PATH:
        if allow_dev_null:
            return DEV_NULL_PATH
        raise FormalGateError(
            "Unexpected '/dev/null' where a repository path is required.",
            error_code="INVALID_DIFF_PATH",
            remediation="Provide a concrete repository-relative file path.",
        )
    try:
        raw.encode("utf-8", errors="strict")
    except UnicodeEncodeError as exc:
        raise FormalGateError(
            f"Diff path contains lone surrogate code point: {raw!r}.",
            error_code="INVALID_UTF8_PATH",
            remediation="Pass valid UTF-8 diff text without surrogates.",
            cause=exc,
        ) from exc
    if "\x00" in raw or "\n" in raw or "\r" in raw:
        raise FormalGateError(
            f"Diff path contains forbidden control byte: {raw!r}.",
            error_code="INVALID_DIFF_PATH",
            remediation="Remove NUL/newline bytes from the diff header path.",
        )
    # Reject literal backslashes inside decoded diff paths so a POSIX filename
    # containing `\` cannot collide with a directory separator `/` after
    # cross-platform path normalization (`validate_relative_repo_path`).
    if "\\" in raw:
        raise FormalGateError(
            f"Diff path contains literal backslash {raw!r}.",
            error_code="INVALID_DIFF_PATH",
            remediation="Literal backslashes are disallowed in diff paths to "
            "prevent POSIX/Windows path-separator collisions.",
        )
    try:
        return normalize_relative_path(raw, label="diff_path")
    except ValueError as exc:
        raise FormalGateError(
            f"Invalid diff path {raw!r}: {exc}",
            error_code="INVALID_DIFF_PATH",
            remediation="Ensure paths are repository-relative without '..' "
            "segments, drive prefixes, or leading '/'.",
            cause=exc,
        ) from exc


def _decode_raw_diff_path(
    raw: str,
    *,
    strip_trailing_timestamp: bool,
) -> str:
    """Decodes raw path token (C-quoted or plain) without prefix stripping."""
    if not isinstance(raw, str):
        raise FormalGateError(
            f"Expected string diff path, got {type(raw).__name__}.",
            error_code="INVALID_DIFF_PATH",
            remediation="Pass the raw header path string from a unified diff.",
        )
    if not raw or not raw.strip():
        raise FormalGateError(
            "Diff path header is empty.",
            error_code="INVALID_DIFF_PATH",
            remediation="Verify the diff header includes a non-empty path.",
        )
    if raw.startswith('"'):
        decoded, end_idx = decode_quoted_git_token(raw, 0)
        trailing = raw[end_idx:]
        tab_ts = strip_trailing_timestamp and trailing.startswith("\t")
        if trailing and not tab_ts and trailing.strip():
            raise _bad_quoted(
                f"Unexpected trailing text after quoted path: {raw!r}.",
                "Separate any timestamp after a quoted path with a TAB.",
            )
        return decoded
    if strip_trailing_timestamp and "\t" in raw:
        return raw.split("\t", 1)[0]
    return raw


def unquote_git_diff_path(
    raw: str,
    *,
    strip_prefix: PrefixMode = "auto",
    allow_dev_null: bool = True,
    strip_trailing_timestamp: bool = True,
) -> str:
    """Decodes an unquoted or C-quoted Git diff path with UTF-8 octal escapes.

    Raises:
        ValueError: When `strip_prefix` is not a supported `PrefixMode`.
        FormalGateError: On non-string/empty input, unclosed quotes, invalid
            escapes or UTF-8 bytes, trailing non-tab text, literal backslashes,
            or escaping/absolute paths.
    """
    path = _decode_raw_diff_path(
        raw, strip_trailing_timestamp=strip_trailing_timestamp)
    return _sanitize_path(_strip_diff_prefix(path, strip_prefix),
                          allow_dev_null=allow_dev_null)


def _pair_prefixed(old_tok: str, new_tok: str) -> tuple[str, str, bool]:
    if old_tok.startswith("a/") and new_tok.startswith("b/"):
        return (
            _sanitize_path(old_tok[2:], allow_dev_null=False),
            _sanitize_path(new_tok[2:], allow_dev_null=False),
            False,
        )
    return (
        _sanitize_path(old_tok, allow_dev_null=False),
        _sanitize_path(new_tok, allow_dev_null=False),
        True,
    )


def _bad_hdr(
    msg: str,
    fix: str,
    *,
    code: str = "MALFORMED_DIFF_HEADER",
) -> FormalGateError:
    return FormalGateError(msg, error_code=code, remediation=fix)


def parse_diff_git_header_info(line: str) -> tuple[str, str, bool]:
    """Parses `diff --git <old> <new>` into `(old_path, new_path, no_prefix)`.

    Heuristic ordering handles C-quoted paths first (Git always quotes filenames
    containing `"` as `\\"` so embedded quotes never alias delimiters), then
    exact symmetric midpoints (handles paths containing literal `" b/"` or
    `--no-prefix` `b/foo b/foo`), then unique `" b/"` rename boundaries. Raises
    `FormalGateError(error_code="AMBIGUOUS_DIFF_HEADER")` when multiple `" b/"`
    split points exist in an unquoted rename.
    """
    if not line.startswith("diff --git "):
        raise _bad_hdr(f"Expected 'diff --git ' header, got {line!r}.",
                       "Generate the diff with 'git diff' header prefixes.")
    rest = line[len("diff --git "):]
    if not rest.strip():
        raise _bad_hdr(f"Truncated 'diff --git' header: {line!r}.",
                       "Include both old and new paths after 'diff --git '.")
    if rest.startswith('"'):
        old_tok, end_old = decode_quoted_git_token(rest, 0)
        if end_old >= len(rest) or rest[end_old] != " ":
            raise _bad_hdr(
                f"Malformed 'diff --git' header missing new path: {line!r}.",
                "Separate old and new paths with one space.")
        tail = rest[end_old + 1:]
        if tail.startswith('"'):
            new_tok, end_new = decode_quoted_git_token(tail, 0)
            if tail[end_new:]:
                raise _bad_hdr(
                    f"Trailing text in 'diff --git' header: {line!r}.",
                    "Include only two path tokens in header.")
            return _pair_prefixed(old_tok, new_tok)
        if '"' in tail:
            raise _bad_hdr(
                f"Unexpected quote in 'diff --git' header: {line!r}.",
                "Quote the full path token or omit raw quotes.")
        return _pair_prefixed(old_tok, tail)
    if rest.endswith('"') and ' "' in rest:
        # Take the first ' "' boundary so `a/x "b/y" "b/z"` fails trailing text.
        split_idx = rest.find(' "')
        old_raw = rest[:split_idx]
        if '"' in old_raw:
            raise _bad_hdr(f"Unexpected quote in unquoted old path: {line!r}.",
                           "Use standard Git C-quoting for paths with quotes.")
        new_tok, end_new = decode_quoted_git_token(rest, split_idx + 1)
        if end_new != len(rest):
            raise _bad_hdr(
                f"Trailing text or extra quote in 'diff --git': {line!r}.",
                "Include exactly two path tokens in header.")
        return _pair_prefixed(old_raw, new_tok)
    if '"' in rest:
        raise _bad_hdr(
            f"Unclosed or unexpected quote in 'diff --git': {line!r}.",
            "Ensure quoted path tokens start and end with '\"'.")
    n = len(rest)
    if n % 2 == 1 and rest[n // 2] == " ":
        left, right = rest[:n // 2], rest[n // 2 + 1:]
        if left == right:
            clean = _sanitize_path(left, allow_dev_null=False)
            return clean, clean, True
        if (left.startswith("a/") and right.startswith("b/") and
                left[2:] == right[2:]):
            clean = _sanitize_path(left[2:], allow_dev_null=False)
            return clean, clean, False
    if rest.startswith("a/") and " b/" in rest:
        if rest.count(" b/") > 1:
            raise _bad_hdr(
                f"Ambiguous unquoted 'diff --git' header with multiple "
                f"' b/' boundaries: {line!r}.",
                "Include explicit 'rename/copy from/to' headers or quote paths.",
                code="AMBIGUOUS_DIFF_HEADER",
            )
        idx = rest.find(" b/")
        return _pair_prefixed(rest[:idx], rest[idx + 1:])
    parts = rest.split(" ")
    if len(parts) == 2 and parts[0] and parts[1]:
        return _pair_prefixed(parts[0], parts[1])
    raise _bad_hdr(
        f"Cannot split 'diff --git' header into old/new paths: {line!r}.",
        "Use standard 'a/'/'b/' prefixes or quoted paths.")


def parse_diff_git_header(line: str) -> tuple[str, str]:
    """Parses `diff --git <old> <new>` supporting quotes and spaces."""
    old_p, new_p, _ = parse_diff_git_header_info(line)
    return old_p, new_p


def _split_unquoted_binary_body(line: str, body: str) -> tuple[str, str, bool]:
    """Splits `<old> and <new>` when `<old>` is not quoted."""
    if body.endswith(" and /dev/null"):
        return body[:-len(" and /dev/null")], DEV_NULL_PATH, False
    if body.startswith("/dev/null and "):
        return DEV_NULL_PATH, body[len("/dev/null and "):], False
    if body.endswith('"') and ' and "' in body:
        idx = body.find(' and "')
        old_part = body[:idx]
        if '"' in old_part:
            raise _bad_hdr(f"Malformed binary diff marker: {line!r}.",
                           "Expected 'Binary files <old> and <new> differ'.")
        new_tok, end_idx = decode_quoted_git_token(body, idx + len(" and "))
        if end_idx != len(body):
            raise _bad_hdr(f"Malformed binary diff marker: {line!r}.",
                           "Expected 'Binary files <old> and <new> differ'.")
        return old_part, new_tok, True
    if (len(body) - 5) >= 2 and (len(body) - 5) % 2 == 0:
        half = (len(body) - 5) // 2
        if body[half:half + 5] == " and ":
            left, right = body[:half], body[half + 5:]
            if left == right:
                return left, right, True
            if (left.startswith("a/") and right.startswith("b/") and
                    left[2:] == right[2:]):
                return left, right, False
    if body.count(" and b/") == 1 and body.startswith("a/"):
        idx = body.index(" and b/")
        return body[:idx], body[idx + 5:], False
    if body.count(" and ") == 1:
        left, right = body.split(" and ", 1)
        return left, right, not (left.startswith("a/") and
                                 right.startswith("b/"))
    raise _bad_hdr(
        f"Ambiguous or malformed binary marker: {line!r}.",
        "Expected unambiguous 'Binary files <old> and <new> differ' line.")


def parse_binary_differ_line(
    line: str,
    *,
    no_prefix: bool = False,
) -> tuple[str | None, str | None] | None:
    """Parses `Binary files <old> and <new> differ` or GNU `Files ...`."""
    if line.startswith("Binary files ") and line.endswith(" differ"):
        body = line[len("Binary files "):-len(" differ")]
    elif line.startswith("Files ") and line.endswith(" differ"):
        body = line[len("Files "):-len(" differ")]
    else:
        return None
    if body.startswith('"'):
        old_raw, after_old = decode_quoted_git_token(body, 0)
        if not body[after_old:].startswith(" and "):
            raise _bad_hdr(f"Malformed binary marker: {line!r}.",
                           "Expected 'Binary files <old> and <new> differ'.")
        new_part = body[after_old + len(" and "):]
        new_raw = _decode_raw_diff_path(new_part,
                                        strip_trailing_timestamp=False)
        strip_old = (not no_prefix and old_raw.startswith("a/") and
                     (new_raw.startswith("b/") or new_raw == DEV_NULL_PATH))
        strip_new = (not no_prefix and new_raw.startswith("b/") and
                     (old_raw.startswith("a/") or old_raw == DEV_NULL_PATH))
        old_norm = _sanitize_path(_strip_diff_prefix(
            old_raw, "a/" if strip_old else "none"),
                                  allow_dev_null=True)
        new_norm = _sanitize_path(_strip_diff_prefix(
            new_raw, "b/" if strip_new else "none"),
                                  allow_dev_null=True)
    else:
        old_part, new_part, exact_raw = _split_unquoted_binary_body(line, body)
        if (not no_prefix and exact_raw and old_part.startswith("a/") and
                new_part.startswith("b/")):
            old_norm = _sanitize_path(old_part[2:], allow_dev_null=True)
            new_norm = _sanitize_path(new_part[2:], allow_dev_null=True)
        elif exact_raw or no_prefix:
            old_norm = unquote_git_diff_path(old_part,
                                             strip_prefix="none",
                                             strip_trailing_timestamp=False)
            new_norm = (_sanitize_path(new_part, allow_dev_null=True)
                        if exact_raw else unquote_git_diff_path(
                            new_part,
                            strip_prefix="none",
                            strip_trailing_timestamp=False))
        else:
            old_norm = unquote_git_diff_path(old_part,
                                             strip_prefix="a/",
                                             strip_trailing_timestamp=False)
            new_norm = unquote_git_diff_path(new_part,
                                             strip_prefix="b/",
                                             strip_trailing_timestamp=False)
    if old_norm == DEV_NULL_PATH and new_norm == DEV_NULL_PATH:
        raise _bad_hdr(
            f"Binary marker lists '/dev/null' on both sides: {line!r}.",
            "At least one side of a binary diff must be real.")
    return (None if old_norm == DEV_NULL_PATH else old_norm,
            None if new_norm == DEV_NULL_PATH else new_norm)


__all__ = [
    "DEV_NULL_PATH",
    "PrefixMode",
    "decode_quoted_git_token",
    "parse_binary_differ_line",
    "parse_diff_git_header",
    "parse_diff_git_header_info",
    "unquote_git_diff_path",
]
