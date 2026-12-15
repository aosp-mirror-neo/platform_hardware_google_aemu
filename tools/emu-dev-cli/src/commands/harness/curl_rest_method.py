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
"""Pure zero-I/O `curl` method-precedence & protected-host scope helpers."""

from __future__ import annotations

import re
from typing import Final

from commands.harness.curl_authority import (
    authority_is_opaque_or_globbed,
    classify_protected_host,
    mentions_protected_host_in_spec,
    parse_header_authority,
    redact_url_for_error,
    try_extract_static_host_category,
)
from commands.harness.curl_option_specs import CurlTransferUnit
from core.git_argv import has_control_chars

__PURE_ZERO_IO__: Final[bool] = True

METHOD_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"\A[A-Z][A-Z0-9_-]*\Z")
_HEADER_NAME_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"\A[A-Za-z0-9-]+\Z")
DYNAMIC_INLINE_RE: Final[re.Pattern[str]] = re.compile(
    r"\$\([^)]*\)|\$\{[^}]*\}|\$[A-Za-z_][A-Za-z0-9_]*|`")


def unit_authority_headers(
    unit: CurlTransferUnit,) -> tuple[list[tuple[str, str]], str | None]:
    """Extracts and validates all `Host:` / `:authority:` headers in `unit`."""
    found: list[tuple[str, str]] = []
    for raw_hdr, is_dyn in unit.headers:
        if is_dyn:
            return (
                [],
                "Dynamic expansion in curl '-H'/'--header' value is "
                "prohibited on protected hosts.",
            )
        name, host, err = parse_header_authority(raw_hdr)
        if err is not None:
            return ([], err)
        if name is not None and host is not None:
            found.append((name, host))
    unique_hosts = {h for _, h in found}
    if len(unique_hosts) > 1:
        return (
            [],
            f"Conflicting 'Host:' / ':authority:' headers "
            f"{sorted(unique_hosts)!r}; failing closed.",
        )
    return (found, None)


def _is_statically_non_authority_header(raw_hdr: str) -> bool:
    """Returns True iff `raw_hdr` statically names a non-authority header."""
    if any(
            ord(ch) != 0x09 and has_control_chars(ch) for ch in raw_hdr):
        return False
    unwrapped = raw_hdr.strip(" \t")
    if len(unwrapped) >= 2 and unwrapped[0] == '"' and unwrapped[-1] == '"':
        unwrapped = unwrapped[1:-1]
    stripped = unwrapped.lstrip(" \t")
    if stripped.lower().startswith(":authority"):
        return False
    colon_idx = stripped.find(":")
    if colon_idx <= 0:
        return False
    name = stripped[:colon_idx]
    if DYNAMIC_INLINE_RE.search(name) or "$" in name or "`" in name:
        return False
    norm_name = name.strip(" \t").lower()
    if not _HEADER_NAME_TOKEN_RE.match(norm_name):
        return False
    return norm_name != "host"


def unit_targets_protected_or_dynamic_host(
    unit: CurlTransferUnit,
    *,
    is_gob_curl: bool,
) -> tuple[bool, str | None]:
    """Determines whether a `curl` unit falls inside the protected boundary."""
    if is_gob_curl:
        return (True, None)
    if unit.opaque_denied_reasons:
        return (True, unit.opaque_denied_reasons[0])
    for spec in unit.connect_or_resolve_specs:
        if (mentions_protected_host_in_spec(spec) is not None or
                DYNAMIC_INLINE_RE.search(spec)):
            return (True, None)
    for raw_hdr, is_dyn in unit.headers:
        if (is_dyn or DYNAMIC_INLINE_RE.search(raw_hdr)) and (
                not _is_statically_non_authority_header(raw_hdr)):
            return (
                True,
                "Dynamic expansion in curl '-H'/'--header' authority cannot "
                "be verified safely.",
            )
        hdr_name, host, _ = parse_header_authority(raw_hdr)
        if host is not None and classify_protected_host(host) is not None:
            return (True, None)
        if hdr_name is not None and mentions_protected_host_in_spec(
                raw_hdr) is not None:
            return (True, None)
    for raw_url, is_dyn in unit.urls:
        _, cat, host_is_dyn = try_extract_static_host_category(raw_url)
        if cat is not None:
            return (True, None)
        if authority_is_opaque_or_globbed(raw_url, globoff=unit.has_globoff):
            return (True, None)
        if host_is_dyn or (is_dyn and "://" not in raw_url and
                           not raw_url.startswith("/")):
            safe_url = redact_url_for_error(raw_url)
            return (
                True,
                f"Dynamic host/URL expansion {safe_url!r} in curl cannot "
                "be verified against protected host allowlists.",
            )
    return (False, None)


def resolve_effective_method(
    unit: CurlTransferUnit,) -> tuple[str | None, bool, str | None]:
    """Computes `(effective_method, has_body, error_reason)` per `curl` C rules."""
    has_upload = bool(unit.upload_files)
    has_form = bool(unit.form_values)
    has_json = bool(unit.json_bodies)
    has_bin = bool(unit.data_binary)
    has_plain = bool(unit.data_plain)
    has_explicit = bool(unit.explicit_methods)

    if unit.has_get:
        bad = [
            lbl for flag, lbl in (
                (has_upload, "-T/--upload-file"),
                (has_form, "-F/--form*"),
                (has_json, "--json"),
                (has_bin, "--data-binary"),
                (has_explicit, "-X/--request"),
                (unit.has_head, "-I/--head"),
            ) if flag
        ]
        if bad:
            return (
                None,
                True,
                f"Combining '-G'/'--get' with {', '.join(bad)} is disallowed; "
                "failing closed.",
            )

    if unit.has_head:
        bad_h = [
            lbl for flag, lbl in (
                (has_upload, "-T/--upload-file"),
                (has_form, "-F/--form*"),
                (has_json, "--json"),
                (has_bin, "--data-binary"),
                (has_plain, "-d/--data*"),
                (has_explicit, "-X/--request"),
            ) if flag
        ]
        if bad_h:
            return (
                None,
                True,
                f"Combining '-I'/'--head' with {', '.join(bad_h)} is "
                "disallowed; failing closed.",
            )

    if has_explicit:
        for raw_m, is_dyn in unit.explicit_methods:
            if is_dyn or DYNAMIC_INLINE_RE.search(raw_m):
                return (
                    None,
                    True,
                    f"Dynamic HTTP method {raw_m!r} in '-X'/'--request' "
                    "is prohibited.",
                )
            if not raw_m.strip():
                return (None, True, "Empty '-X'/'--request' HTTP method.")
        last_method = unit.explicit_methods[-1][0].strip().upper()
        if not METHOD_TOKEN_RE.match(last_method):
            return (
                None,
                True,
                f"Malformed HTTP method {last_method!r} in '-X'/'--request'.",
            )
        has_body = has_upload or has_form or has_json or has_bin or has_plain
        if last_method in ("GET", "HEAD") and has_body:
            return (
                None,
                True,
                f"Combining '-X {last_method}' with body/upload options is "
                "disallowed; use '-G' for pure query parameters.",
            )
        return (last_method, has_body, None)

    if has_upload:
        return ("PUT", True, None)
    if unit.has_head:
        return ("HEAD", False, None)
    if has_form or has_json:
        return ("POST", True, None)
    if unit.has_get:
        return ("GET", False, None)
    if has_bin or has_plain:
        return ("POST", True, None)
    return ("GET", False, None)
