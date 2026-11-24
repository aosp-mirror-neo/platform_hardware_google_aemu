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
"""Pure zero-I/O Gerrit `RestApiServlet` path validator and route table.

Splits raw URL paths on literal `/` *before* single-pass per-segment
percent-decoding, strips at most one optional leading `"a"` segment, rejects
empty `""` (`//`), `.`/`..` (including case-insensitive `%2e`), double-encoded
`%25`, `%00`/`\\x00`, and `%5c`/`\\` across ALL segments (`LiteralSegment` and
`ParamSegment`), and permits `%2F`/`%2f` solely inside single-segment `{id}`.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import json
from typing import Final

from commands.harness.curl_authority import has_control_chars

__PURE_ZERO_IO__: Final[bool] = True

_HEX_DIGITS: Final[frozenset[str]] = frozenset("0123456789abcdefABCDEF")


@dataclass(frozen=True, slots=True)
class LiteralSegment:
    """Exact static path segment (percent-encoding disallowed)."""

    value: str


@dataclass(frozen=True, slots=True)
class ParamSegment:
    """Single-segment path parameter matcher."""

    name: str
    allow_encoded_slash: bool = False


SegmentMatcher = LiteralSegment | ParamSegment


@dataclass(frozen=True, slots=True)
class GerritRouteSpec:
    """Allowlisted mutating Gerrit REST route under autonomous `ENFORCE` mode."""

    name: str
    allowed_methods: frozenset[str]
    segments: tuple[SegmentMatcher, ...]
    requires_notify_owner: bool = False


_ID_SEG: Final[ParamSegment] = ParamSegment(name="id", allow_encoded_slash=True)
_REV_SEG: Final[ParamSegment] = ParamSegment(name="rev",
                                             allow_encoded_slash=False)
_ACCT_SEG: Final[ParamSegment] = ParamSegment(name="acct",
                                              allow_encoded_slash=False)

GERRIT_AUTONOMOUS_MUTATION_ROUTES: Final[tuple[GerritRouteSpec, ...]] = (
    GerritRouteSpec(
        name="POST /changes/{id}/revisions/{rev}/review",
        allowed_methods=frozenset({"POST"}),
        segments=(
            LiteralSegment("changes"),
            _ID_SEG,
            LiteralSegment("revisions"),
            _REV_SEG,
            LiteralSegment("review"),
        ),
        requires_notify_owner=True,
    ),
    GerritRouteSpec(
        name="POST /changes/{id}/reviewers",
        allowed_methods=frozenset({"POST"}),
        segments=(
            LiteralSegment("changes"),
            _ID_SEG,
            LiteralSegment("reviewers"),
        ),
    ),
    GerritRouteSpec(
        name="DELETE /changes/{id}/reviewers/{acct}",
        allowed_methods=frozenset({"DELETE"}),
        segments=(
            LiteralSegment("changes"),
            _ID_SEG,
            LiteralSegment("reviewers"),
            _ACCT_SEG,
        ),
    ),
    GerritRouteSpec(
        name="POST /changes/{id}/reviewers/{acct}/delete",
        allowed_methods=frozenset({"POST"}),
        segments=(
            LiteralSegment("changes"),
            _ID_SEG,
            LiteralSegment("reviewers"),
            _ACCT_SEG,
            LiteralSegment("delete"),
        ),
    ),
    GerritRouteSpec(
        name="POST /changes/{id}/attention",
        allowed_methods=frozenset({"POST"}),
        segments=(
            LiteralSegment("changes"),
            _ID_SEG,
            LiteralSegment("attention"),
        ),
    ),
    GerritRouteSpec(
        name="DELETE /changes/{id}/attention/{acct}",
        allowed_methods=frozenset({"DELETE"}),
        segments=(
            LiteralSegment("changes"),
            _ID_SEG,
            LiteralSegment("attention"),
            _ACCT_SEG,
        ),
    ),
    GerritRouteSpec(
        name="POST /changes/{id}/attention/{acct}/delete",
        allowed_methods=frozenset({"POST"}),
        segments=(
            LiteralSegment("changes"),
            _ID_SEG,
            LiteralSegment("attention"),
            _ACCT_SEG,
            LiteralSegment("delete"),
        ),
    ),
    GerritRouteSpec(
        name="PUT|DELETE /changes/{id}/topic",
        allowed_methods=frozenset({"PUT", "DELETE"}),
        segments=(
            LiteralSegment("changes"),
            _ID_SEG,
            LiteralSegment("topic"),
        ),
    ),
    GerritRouteSpec(
        name="POST /changes/{id}/hashtags",
        allowed_methods=frozenset({"POST"}),
        segments=(
            LiteralSegment("changes"),
            _ID_SEG,
            LiteralSegment("hashtags"),
        ),
    ),
)


def _scan_raw_percent_escapes(raw_seg: str) -> tuple[bool, str | None]:
    """Validates `%XX` tokens and returns `(has_encoded_slash, error)`."""
    has_encoded_slash = False
    i = 0
    n = len(raw_seg)
    while i < n:
        ch = raw_seg[i]
        if ch != "%":
            i += 1
            continue
        if i + 2 >= n or raw_seg[i + 1] not in _HEX_DIGITS or raw_seg[
                i + 2] not in _HEX_DIGITS:
            return (False,
                    f"Malformed percent-encoding in path segment {raw_seg!r}.")
        pair = raw_seg[i + 1:i + 3].lower()
        if pair == "25":
            return (False,
                    f"Double-encoded '%25' is prohibited in path segment "
                    f"{raw_seg!r}.")
        if pair == "00":
            return (False,
                    f"Encoded NUL byte '%00' is prohibited in path segment "
                    f"{raw_seg!r}.")
        if pair == "5c":
            return (False,
                    f"Encoded backslash '%5c' is prohibited in path segment "
                    f"{raw_seg!r}.")
        if pair == "2f":
            has_encoded_slash = True
        i += 3
    return (has_encoded_slash, None)


def _percent_decode_to_bytes(raw_seg: str) -> bytes:
    """Single-pass percent-decodes a pre-validated UTF-8/ASCII URL segment."""
    out = bytearray()
    i = 0
    n = len(raw_seg)
    while i < n:
        ch = raw_seg[i]
        if ch == "%":
            out.append(int(raw_seg[i + 1:i + 3], 16))
            i += 3
        else:
            out.extend(ch.encode("utf-8"))
            i += 1
    return bytes(out)


def validate_and_decode_segment(
    raw_seg: str,
    *,
    allow_encoded_slash: bool,
) -> tuple[str | None, str | None]:
    """Single-pass validates and percent-decodes one raw URL path segment."""
    if not raw_seg:
        return (None, "Empty URL path segment ('//' or trailing '/') is "
                "prohibited.")
    if "\x00" in raw_seg or has_control_chars(raw_seg):
        return (None,
                f"Control character or NUL byte in path segment {raw_seg!r}.")
    if "\\" in raw_seg:
        return (None, f"Backslash is prohibited in path segment {raw_seg!r}.")

    has_slash_esc, err = _scan_raw_percent_escapes(raw_seg)
    if err is not None:
        return (None, err)
    if has_slash_esc and not allow_encoded_slash:
        return (None, f"Encoded slash '%2F' is prohibited in path segment "
                f"{raw_seg!r}.")

    raw_bytes = _percent_decode_to_bytes(raw_seg)
    if b"\x00" in raw_bytes or b"\\" in raw_bytes:
        return (None, f"Decoded NUL or backslash in path segment {raw_seg!r}.")
    try:
        decoded = raw_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return (None, f"Invalid UTF-8 percent-encoding in segment {raw_seg!r}.")
    if not decoded or has_control_chars(decoded):
        return (None, f"Decoded control character in path segment {raw_seg!r}.")
    if decoded in (".", ".."):
        return (None,
                f"Path traversal segment {raw_seg!r} (decoded {decoded!r}) "
                "is prohibited.")
    if allow_encoded_slash and "/" in decoded:
        for piece in decoded.split("/"):
            if piece in ("", ".", ".."):
                return (None, f"Unsafe encoded slash segment in {raw_seg!r} "
                        f"(decoded {decoded!r}).")
    return (decoded, None)


def split_raw_gerrit_path(
    raw_path: str,) -> tuple[tuple[str, ...] | None, str | None]:
    """Splits raw undecoded URL path on literal `/` & strips <= 1 leading `a`."""
    if not raw_path or not raw_path.startswith("/"):
        return (None,
                f"Gerrit REST path must begin with '/', got {raw_path!r}.")
    if "\x00" in raw_path or has_control_chars(raw_path):
        return (None, f"Control character or NUL byte in path {raw_path!r}.")
    if "\\" in raw_path:
        return (None, f"Backslash is prohibited in path {raw_path!r}.")
    raw_body = raw_path[1:]
    if not raw_body:
        return (None, "Empty Gerrit REST mutation path '/'.")
    parts = raw_body.split("/")
    if any(seg == "" for seg in parts):
        return (None,
                f"Empty path segment ('//' or trailing '/') in {raw_path!r}.")
    # Strip at most one optional leading literal `/a/` auth prefix.
    if parts[0] == "a":
        parts = parts[1:]
        if not parts:
            return (None, "Empty Gerrit REST mutation path '/a'.")
    # Audit every raw segment structurally BEFORE length/template matching so
    # traversal, `%25`, `%00`, `%5c`, or malformed `%` fail closed everywhere.
    for raw_seg in parts:
        _, err = validate_and_decode_segment(raw_seg, allow_encoded_slash=True)
        if err is not None:
            return (None, err)
    return (tuple(parts), None)


def validate_gerrit_readonly_path(raw_path: str) -> str | None:
    """Validates a read-only `GET`/`HEAD` path without rejecting trailing `/`."""
    if not raw_path or raw_path == "/":
        return None
    if not raw_path.startswith("/"):
        return f"URL path must begin with '/', got {raw_path!r}."
    if "\x00" in raw_path or has_control_chars(raw_path):
        return f"Control character or NUL byte in path {raw_path!r}."
    if "\\" in raw_path:
        return f"Backslash is prohibited in path {raw_path!r}."
    if "//" in raw_path:
        return f"Empty path segment ('//') in {raw_path!r}."
    body = raw_path[1:].rstrip("/")
    parts = body.split("/")
    for seg in parts:
        _, err = validate_and_decode_segment(seg, allow_encoded_slash=True)
        if err is not None:
            return err
    return None


def _match_single_segment(
    raw_seg: str,
    matcher: SegmentMatcher,
) -> tuple[bool, str | None]:
    """Matches one raw path segment against a literal or parameter matcher."""
    if isinstance(matcher, LiteralSegment):
        if "%" in raw_seg:
            _, s_err = validate_and_decode_segment(
                raw_seg, allow_encoded_slash=False)
            return (False, s_err or
                    f"Percent-encoding is prohibited in literal segment "
                    f"{raw_seg!r}.")
        return (raw_seg == matcher.value, None)
    decoded, s_err = validate_and_decode_segment(
        raw_seg, allow_encoded_slash=matcher.allow_encoded_slash)
    if s_err is not None or decoded is None:
        return (False, s_err)
    if any(ch.isspace() for ch in decoded):
        return (False, f"Whitespace is prohibited in parameter segment "
                f"{{{matcher.name}}}: {raw_seg!r}.")
    return (True, None)


def _match_route_segments(
    parts: tuple[str, ...],
    route: GerritRouteSpec,
) -> tuple[bool, str | None]:
    """Matches `parts` against `route.segments`; returns `(matched, hint)`."""
    if len(parts) != len(route.segments):
        return (False, None)
    for raw_seg, matcher in zip(parts, route.segments):
        ok, hint = _match_single_segment(raw_seg, matcher)
        if not ok:
            return (False, hint)
    return (True, None)


def match_gerrit_autonomous_route(
    method: str,
    raw_path: str,
) -> tuple[GerritRouteSpec | None, str]:
    """Matches `(method, raw_path)` against exact segment-bounded route table."""
    upper_method = method.upper()
    parts, split_err = split_raw_gerrit_path(raw_path)
    if split_err is not None or parts is None:
        return (None, split_err or f"Invalid Gerrit REST path {raw_path!r}.")

    rejection_hint: str | None = None
    for route in GERRIT_AUTONOMOUS_MUTATION_ROUTES:
        matched, seg_hint = _match_route_segments(parts, route)
        if not matched:
            if rejection_hint is None and seg_hint is not None:
                rejection_hint = seg_hint
            continue
        if upper_method in route.allowed_methods:
            return (route, f"Matched allowlisted Gerrit route {route.name}.")
        rejection_hint = (
            f"HTTP method {upper_method} is not allowed on {raw_path!r} "
            f"(route {route.name} allows "
            f"{'|'.join(sorted(route.allowed_methods))}).")
    if rejection_hint is not None:
        return (None, rejection_hint)
    return (
        None,
        f"Disallowed Gerrit REST mutation route '{upper_method} {raw_path}'; "
        "only read-only GET/HEAD and exact allowlisted review/reviewer/"
        "attention/topic/hashtag endpoints are permitted.",
    )


def verify_review_notify_owner_payload(
    body_texts: Sequence[str],) -> tuple[bool, str]:
    """Verifies top-level JSON body sets `'notify': 'OWNER'` (b/567559614)."""
    non_empty = [b for b in body_texts if b != ""]
    if not non_empty:
        return (
            False,
            "Blocked by AEMU Harness Gerrit Guardrail: 'gob-curl' POST to "
            "Gerrit /review must include '\"notify\": \"OWNER\"' in the "
            "top-level JSON payload (b/567559614).",
        )
    if len(non_empty) > 1:
        raw_body = "&".join(non_empty)
    else:
        raw_body = non_empty[0]
    try:
        parsed = json.loads(raw_body)
    except ValueError:
        return (
            False,
            "Blocked by AEMU Harness Gerrit Guardrail: 'gob-curl' POST to "
            "Gerrit /review must pass a valid JSON object containing "
            "'\"notify\": \"OWNER\"' (b/567559614).",
        )
    if not isinstance(parsed, dict) or parsed.get("notify") != "OWNER":
        return (
            False,
            "Blocked by AEMU Harness Gerrit Guardrail: 'gob-curl' POST to "
            "Gerrit /review must include '\"notify\": \"OWNER\"' in the "
            "top-level JSON payload (b/567559614).",
        )
    return (True, "Verified '\"notify\": \"OWNER\"' on gob-curl review POST")
