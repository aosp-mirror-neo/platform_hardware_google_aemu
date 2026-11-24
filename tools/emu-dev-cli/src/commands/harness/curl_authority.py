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
"""Pure zero-I/O URL authority canonicalization and protected host taxonomy.

Provides strict `canonicalize_authority_host`, HTTP `Host:` / `:authority:`
header parsing, curl URL globbing checks, and protected-host classification
for Gerrit/GoB, Critique, Buganizer, and Google Chat REST endpoints.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import ipaddress
import re
from typing import Final

from core.git_argv import has_control_chars

__PURE_ZERO_IO__: Final[bool] = True

_MAX_PORT: Final[int] = 65535
_MAX_HOSTNAME_LEN: Final[int] = 253
_HOST_LABEL_RE: Final[re.Pattern[str]] = re.compile(
    r"\A[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
_SCHEME_RE: Final[re.Pattern[str]] = re.compile(
    r"\A([A-Za-z][A-Za-z0-9+.-]*)://(.*)\Z", re.DOTALL)
_ALLOWED_SCHEMES: Final[frozenset[str]] = frozenset({"http", "https"})
_FORBIDDEN_HOST_CHARS: Final[frozenset[str]] = frozenset(
    " \t\r\n/?#%\\;,'\"`$|{}^<>()*")
_GLOB_CHARS: Final[frozenset[str]] = frozenset("{}[]")

_GERRIT_HOST_SUFFIXES: Final[tuple[str, ...]] = (
    "googlesource.com", "git.corp.google.com", "gerrit.corp.google.com",
)
_GERRIT_EXACT_HOSTS: Final[frozenset[str]] = frozenset({
    "r.android.com", "aosp.dev",
})
_CRITIQUE_HOST_SUFFIXES: Final[tuple[str, ...]] = (
    "critique.corp.google.com", "critique-ng.corp.google.com",
    "critique-api.corp.google.com", "cl.corp.google.com",
)
_BUGANIZER_HOST_SUFFIXES: Final[tuple[str, ...]] = (
    "b.corp.google.com", "buganizer.corp.google.com",
    "buganizer-pa.corp.google.com", "issues.corp.google.com",
    "issuetracker.google.com", "partnerissuetracker.corp.google.com",
)
_CHAT_HOST_SUFFIXES: Final[tuple[str, ...]] = (
    "chat.googleapis.com", "chat.google.com", "chat.corp.google.com",
    "dynamite.corp.google.com", "gchat.corp.google.com",
)


class RestTargetCategory(str, Enum):
    """Protected remote REST endpoint family."""

    GERRIT = "gerrit"
    CRITIQUE = "critique"
    BUGANIZER = "buganizer"
    CHAT = "chat"


@dataclass(frozen=True, slots=True)
class ParsedUrlParts:
    """Decomposed URL keeping exact raw path prior to percent-decoding."""

    scheme: str
    raw_authority: str
    canonical_host: str
    raw_path: str
    query: str
    fragment: str
    port: int | None
    raw_url: str


def redact_authority_for_error(raw_authority: str) -> str:
    """Masks userinfo before `@` in authority strings for error messages."""
    if "@" not in raw_authority:
        return raw_authority
    return f"<redacted>@{raw_authority.rsplit('@', 1)[1]}"


def redact_url_for_error(raw_url: str) -> str:
    """Masks userinfo and strips `?query`/`#fragment` before logging URLs."""
    cut = len(raw_url)
    for sep in ("?", "#"):
        pos = raw_url.find(sep)
        if pos != -1 and pos < cut:
            cut = pos
    head = raw_url[:cut]
    scheme_idx = head.find("://")
    prefix = head[:scheme_idx + 3] if scheme_idx != -1 else ""
    rest = head[scheme_idx + 3:] if scheme_idx != -1 else head
    slash_idx = rest.find("/")
    auth = rest if slash_idx == -1 else rest[:slash_idx]
    path = "" if slash_idx == -1 else rest[slash_idx:]
    return f"{prefix}{redact_authority_for_error(auth)}{path}"


def _normalize_unicode_dots(text: str) -> str:
    """Normalizes Unicode full-stop equivalents to ASCII '.'."""
    return (text.replace("\u3002", ".").replace("\uff0e",
                                                ".").replace("\uff61", "."))


def _matches_domain_suffix(host: str, suffixes: tuple[str, ...]) -> bool:
    """Returns True iff `host` equals or is a subdomain of an entry."""
    return any(host == s or host.endswith(f".{s}") for s in suffixes)


def classify_protected_host(canonical_host: str) -> RestTargetCategory | None:
    """Classifies a canonical lowercase host against protected Google hosts."""
    if not canonical_host:
        return None
    if (canonical_host in _GERRIT_EXACT_HOSTS or
            _matches_domain_suffix(canonical_host, _GERRIT_HOST_SUFFIXES)):
        return RestTargetCategory.GERRIT
    if _matches_domain_suffix(canonical_host, _CRITIQUE_HOST_SUFFIXES):
        return RestTargetCategory.CRITIQUE
    if _matches_domain_suffix(canonical_host, _BUGANIZER_HOST_SUFFIXES):
        return RestTargetCategory.BUGANIZER
    if _matches_domain_suffix(canonical_host, _CHAT_HOST_SUFFIXES):
        return RestTargetCategory.CHAT
    return None


def _parse_port_str(port_str: str,
                    raw_authority: str) -> tuple[int | None, str | None]:
    """Validates a strict decimal port string in `1..65535`."""
    if not port_str or not port_str.isascii() or not port_str.isdigit():
        return (None, f"Malformed port {port_str!r} in authority "
                f"{raw_authority!r}.")
    if len(port_str) > 1 and port_str.startswith("0"):
        return (None, f"Leading zero in port {port_str!r} in authority "
                f"{raw_authority!r}.")
    port = int(port_str)
    if port < 1 or port > _MAX_PORT:
        return (None, f"Port {port} out of range (1..{_MAX_PORT}) in "
                f"authority {raw_authority!r}.")
    return (port, None)


def _canonicalize_ipv6_authority(
    raw: str,
    safe_auth: str,
) -> tuple[str | None, int | None, str | None]:
    """Validates bracketed IPv6 literal `[addr]` with optional `:<port>`."""
    close_idx = raw.find("]")
    if close_idx == -1:
        return (None, None, f"Unclosed IPv6 bracket in authority {safe_auth!r}.")
    inner = raw[1:close_idx]
    tail = raw[close_idx + 1:]
    if not inner or "[" in inner or "%" in inner:
        return (None, None,
                f"Malformed IPv6 literal in authority {safe_auth!r}.")
    try:
        addr = ipaddress.IPv6Address(inner)
    except ValueError:
        return (None, None,
                f"Invalid IPv6 address {inner!r} in {safe_auth!r}.")
    port: int | None = None
    if tail:
        if not tail.startswith(":"):
            return (
                None, None,
                f"Unexpected trailing characters in IPv6 authority {safe_auth!r}."
            )
        port, err = _parse_port_str(tail[1:], safe_auth)
        if err is not None:
            return (None, None, err)
    return (f"[{addr.compressed}]", port, None)


def canonicalize_authority_host_with_port(
    raw_authority: str,) -> tuple[str | None, int | None, str | None]:
    """Validates and strips optional `:<port>` BEFORE IDNA & trailing-dot strip.

    Fails closed on empty strings, whitespace, ASCII control chars, userinfo
    (`user@host`), backslashes, malformed ports (`:443.`, `:0`, `:99999`),
    malformed IPv6 brackets, empty labels (`..`), and invalid IDNA labels.
    """
    if not isinstance(raw_authority, str) or not raw_authority:
        return (None, None, "Empty URL or Host header authority.")
    safe_auth = redact_authority_for_error(raw_authority)
    if has_control_chars(raw_authority):
        return (None, None,
                f"Control character in authority {safe_auth!r}.")
    if "@" in raw_authority:
        return (None, None,
                f"Userinfo ('@') is prohibited in authority {safe_auth!r}.")
    if "\\" in raw_authority:
        return (None, None,
                f"Backslash is prohibited in authority {safe_auth!r}.")
    if raw_authority.startswith("["):
        return _canonicalize_ipv6_authority(raw_authority, safe_auth)
    if "[" in raw_authority or "]" in raw_authority:
        return (None, None,
                f"Malformed IPv6 bracket in authority {safe_auth!r}.")

    port: int | None = None
    host_part = raw_authority
    if ":" in raw_authority:
        if raw_authority.count(":") > 1:
            return (
                None, None,
                f"Unbracketed colon or malformed port in {safe_auth!r}.")
        host_part, port_str = raw_authority.split(":", 1)
        port, err = _parse_port_str(port_str, safe_auth)
        if err is not None:
            return (None, None, err)

    if not host_part or any(ch in _FORBIDDEN_HOST_CHARS for ch in host_part):
        return (None, None,
                f"Malformed hostname in authority {safe_auth!r}.")
    if host_part.startswith(".") or ".." in host_part:
        return (None, None, f"Empty DNS label in authority {safe_auth!r}.")
    # Normalize Unicode dot separators before stripping optional FQDN trailing dot.
    normalized_dots = _normalize_unicode_dots(host_part)
    if normalized_dots.startswith(".") or ".." in normalized_dots:
        return (None, None, f"Empty DNS label in authority {safe_auth!r}.")
    raw_stripped = normalized_dots.rstrip(".")
    if not raw_stripped or len(normalized_dots) - len(raw_stripped) > 1:
        return (None, None,
                f"Malformed trailing dot(s) in authority {safe_auth!r}.")

    try:
        ascii_host = raw_stripped.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return (None, None,
                f"Invalid IDNA hostname in authority {safe_auth!r}.")
    ascii_host = ascii_host.rstrip(".")
    if (not ascii_host or len(ascii_host) > _MAX_HOSTNAME_LEN or
            ".." in ascii_host):
        return (None, None,
                f"Invalid canonical hostname in authority {safe_auth!r}.")
    labels = ascii_host.split(".")
    if any(not _HOST_LABEL_RE.match(lbl) for lbl in labels):
        return (None, None,
                f"Invalid hostname label in authority {safe_auth!r}.")
    return (ascii_host, port, None)


def canonicalize_authority_host(
    raw_authority: str,) -> tuple[str | None, str | None]:
    """Returns `(canonical_host, error_reason)` for a URL or `Host:` value."""
    host, _, err = canonicalize_authority_host_with_port(raw_authority)
    return (host, err)


def parse_header_authority(
    header_line: str,) -> tuple[str | None, str | None, str | None]:
    """Extracts `(header_name, canonical_host, error_reason)` for authority headers.

    Handles both HTTP/1.1 `Host:` (`Host;` in curl) and HTTP/2 `:authority:`.
    Returns `(None, None, None)` for unrelated headers (e.g. `Content-Type:`).
    """
    if has_control_chars(header_line):
        # Permit HTTP OWS horizontal tab (0x09) in general headers, but reject
        # CR/LF/NUL/DEL and all other control chars to block header injection.
        if any(
                ord(ch) != 0x09 and (ord(ch) < 0x20 or ord(ch) == 0x7F)
                for ch in header_line):
            return (":header", None,
                    "Control character / CRLF injection in curl header.")
    stripped = header_line.lstrip(" \t")
    low = stripped.lower()
    if low.startswith(":authority:"):
        raw_val = stripped[len(":authority:"):].strip(" \t")
        if not raw_val:
            return (":authority", None, "Empty ':authority:' header value.")
        host, err = canonicalize_authority_host(raw_val)
        return (":authority", host, err)
    if low.startswith(":authority") and (len(low) == len(":authority") or
                                         low[len(":authority")] in "; \t"):
        return (":authority", None, "Empty/malformed ':authority' header.")
    if low == "host;" or low.startswith("host;"):
        return ("host", None, "Empty 'Host;' header override is disallowed.")
    if ":" in stripped:
        name, raw_val = stripped.split(":", 1)
        if name.strip(" \t").lower() == "host":
            val = raw_val.strip(" \t")
            if not val:
                return ("host", None, "Empty 'Host:' header is disallowed.")
            host, err = canonicalize_authority_host(val)
            return ("host", host, err)
    return (None, None, None)


def _find_unescaped_glob_char(raw_url: str,
                              ipv6_span: tuple[int, int] | None) -> str | None:
    """Returns the first unescaped curl URL globbing char (`{}[]`), else None."""
    i = 0
    n = len(raw_url)
    while i < n:
        ch = raw_url[i]
        if ch == "\\" and i + 1 < n and raw_url[i + 1] in _GLOB_CHARS:
            i += 2
            continue
        if ch in _GLOB_CHARS:
            if (ipv6_span is not None and ch in "[]" and
                    i in (ipv6_span[0], ipv6_span[1])):
                i += 1
                continue
            return ch
        i += 1
    return None


def _unwrap_url_dquotes(raw_url: str) -> str:
    """Strips whitespace and balanced outer double quotes from a URL token."""
    text = raw_url.strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        return text[1:-1]
    return text


def _has_authority_before_path_dynamic(raw_url: str) -> bool:
    """Returns True if raw URL host position holds an unexpanded shell token."""
    text = _unwrap_url_dquotes(raw_url)
    m = _SCHEME_RE.match(text)
    rest = m.group(2) if m else text
    auth, _, _, _ = _split_authority_and_tail(rest)
    return any(marker in auth for marker in ("$", "`", '"', "'", "\\"))


def _split_authority_and_tail(rest: str) -> tuple[str, str, str, str]:
    """Splits `<authority>[/<path>][?<query>][#<frag>]` preserving raw path."""
    cut = len(rest)
    for sep in ("/", "?", "#"):
        idx = rest.find(sep)
        if idx != -1 and idx < cut:
            cut = idx
    raw_auth = rest[:cut]
    tail = rest[cut:]
    fragment = ""
    if "#" in tail:
        tail, fragment = tail.split("#", 1)
    query = ""
    if "?" in tail:
        tail, query = tail.split("?", 1)
    return (raw_auth, tail, query, fragment)


def parse_curl_url(
    raw_url: str,
    *,
    globoff: bool = False,
) -> tuple[ParsedUrlParts | None, str | None]:
    """Parses a `curl` URL target preserving exact raw path and rejecting globs."""
    if not isinstance(raw_url, str) or not raw_url:
        return (None, "Empty URL argument.")
    safe_url = redact_url_for_error(raw_url)
    if has_control_chars(raw_url) or any(ch in " \t" for ch in raw_url):
        return (None, f"Whitespace or control character in URL {safe_url!r}.")

    scheme_match = _SCHEME_RE.match(raw_url)
    if scheme_match:
        scheme = scheme_match.group(1).lower()
        if scheme not in _ALLOWED_SCHEMES:
            return (None, f"Disallowed URL scheme {scheme!r} in {safe_url!r}; "
                    "only http/https are permitted.")
        auth_offset = len(scheme_match.group(1)) + 3
        rest = scheme_match.group(2)
    else:
        scheme = "http"
        auth_offset = 0
        rest = raw_url
        if "://" in raw_url:
            return (None, f"Malformed URL scheme in {safe_url!r}.")
        head_auth, _, _, _ = _split_authority_and_tail(rest)
        if ":" in head_auth and not head_auth.startswith("["):
            _, maybe_port = head_auth.split(":", 1)
            if not (maybe_port.isascii() and maybe_port.isdigit()):
                return (None, f"Disallowed or malformed URL scheme/port in "
                        f"{safe_url!r}.")

    raw_auth, raw_path, query, fragment = _split_authority_and_tail(rest)
    if "\\" in raw_auth:
        return (None, f"Backslash in URL authority is prohibited: {safe_url!r}.")

    ipv6_span: tuple[int, int] | None = None
    if raw_auth.startswith("["):
        close_rel = raw_auth.find("]")
        if close_rel > 0:
            ipv6_span = (auth_offset, auth_offset + close_rel)

    if not globoff:
        bad_glob = _find_unescaped_glob_char(raw_url, ipv6_span)
        if bad_glob is not None:
            return (
                None,
                f"Unescaped curl URL globbing character {bad_glob!r} in "
                f"{safe_url!r}; pass -g/--globoff or avoid unescaped "
                "'{' / '['.",
            )

    host, port, err = canonicalize_authority_host_with_port(raw_auth)
    if err is not None or host is None:
        return (None, err or f"Invalid URL authority in {safe_url!r}.")

    return (
        ParsedUrlParts(scheme=scheme, raw_authority=raw_auth,
                       canonical_host=host, raw_path=raw_path, query=query,
                       fragment=fragment, port=port, raw_url=raw_url),
        None,
    )


def authority_is_opaque_or_globbed(
    raw_url: str,
    *,
    globoff: bool = False,
) -> bool:
    """Returns True if URL authority has `%`, quotes, or curl globbing."""
    text = _unwrap_url_dquotes(raw_url)
    m = _SCHEME_RE.match(text)
    rest = m.group(2) if m else text
    raw_auth, _, _, _ = _split_authority_and_tail(rest)
    if any(ch in raw_auth for ch in ("%", '"', "'", "\\", " ", "\t")):
        return True
    if globoff:
        return False
    if "{" in raw_auth or "}" in raw_auth:
        return True
    if "[" in raw_auth or "]" in raw_auth:
        _, _, err = canonicalize_authority_host_with_port(raw_auth)
        return err is not None
    return False


def try_extract_static_host_category(
    raw_url: str,) -> tuple[str | None, RestTargetCategory | None, bool]:
    """Returns `(host, category, host_is_dynamic)` for fast pre-classification."""
    if _has_authority_before_path_dynamic(raw_url):
        return (None, None, True)
    text = _unwrap_url_dquotes(raw_url)
    m = _SCHEME_RE.match(text)
    rest = m.group(2) if m else text
    raw_auth, _, _, _ = _split_authority_and_tail(rest)
    host, _, err = canonicalize_authority_host_with_port(raw_auth)
    if err is not None or host is None:
        return (None, mentions_protected_host_in_spec(raw_auth), False)
    return (host, classify_protected_host(host), False)


def mentions_protected_host_in_spec(spec: str) -> RestTargetCategory | None:
    """Checks authority/`--connect-to`/`--resolve` tokens for protected hosts."""
    norm = _normalize_unicode_dots(spec.lstrip("+"))
    for piece in re.split(r"[:,\s/@\\]+", norm):
        cleaned = piece.strip("[]").lower().rstrip(".")
        if not cleaned:
            continue
        cat = classify_protected_host(cleaned)
        if cat is not None:
            return cat
    return None
