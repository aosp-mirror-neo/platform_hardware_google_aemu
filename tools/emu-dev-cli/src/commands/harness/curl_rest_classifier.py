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
"""Pure zero-I/O method-first closed `CurlRestRequestClassifier`.

Evaluates every `--next`/`-:` transfer unit in `gob-curl` invocations and any
`curl` invocation targeting or `Host:`/`:authority:`-aliasing protected Gerrit,
GoB, Critique, Buganizer, or Google Chat hosts.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Final

from commands.harness.curl_authority import (
    RestTargetCategory,
    classify_protected_host,
    parse_curl_url,
    redact_url_for_error,
)
from commands.harness.curl_option_specs import (
    CurlTransferUnit,
    tokenize_curl_units,
)
from commands.harness.curl_rest_method import (
    DYNAMIC_INLINE_RE,
    METHOD_TOKEN_RE,
    resolve_effective_method,
    unit_authority_headers,
    unit_targets_protected_or_dynamic_host,
)
from commands.harness.curl_route_matcher import (
    match_gerrit_autonomous_route,
    validate_gerrit_readonly_path,
    verify_review_notify_owner_payload,
)
from commands.harness.upload_sibling_policy import normalize_exe_base
from core.actor_policy import ActorPolicy, StateGateMode

__PURE_ZERO_IO__: Final[bool] = True

CURL_GUARD_PREFIX: Final[str] = "Blocked by AEMU Harness Gerrit Guardrail"
_GOB_CURL_EXES: Final[frozenset[str]] = frozenset({"gob-curl", "gob_curl"})
_CURL_EXES: Final[frozenset[str]] = frozenset({"curl"}) | _GOB_CURL_EXES


@dataclass(frozen=True, slots=True)
class RestClassificationDecision:
    """Immutable verdict for one REST URL transfer check."""

    allowed: bool
    reason: str
    effective_method: str
    target_category: RestTargetCategory | None
    canonical_host: str | None
    matched_route: str | None = None
    is_protected: bool = False


def is_curl_executable(exe_name: str | None) -> bool:
    """Returns True if `exe_name` is `curl` or `gob-curl`."""
    return normalize_exe_base(exe_name) in _CURL_EXES


def is_gob_curl_executable(exe_name: str | None) -> bool:
    """Returns True if `exe_name` is `gob-curl` / `gob_curl`."""
    return normalize_exe_base(exe_name) in _GOB_CURL_EXES


def _require_notify_owner(
    method: str,
    canonical_host: str,
    category: RestTargetCategory,
    route_name: str,
    body_texts: Sequence[str],
) -> RestClassificationDecision | None:
    ok, n_msg = verify_review_notify_owner_payload(body_texts)
    if ok:
        return None
    return RestClassificationDecision(
        allowed=False,
        reason=n_msg,
        effective_method=method,
        target_category=category,
        canonical_host=canonical_host,
        matched_route=route_name,
        is_protected=True,
    )


def _deny(
    reason: str,
    *,
    method: str,
    category: RestTargetCategory | None = None,
    host: str | None = None,
    is_protected: bool = True,
) -> RestClassificationDecision:
    return RestClassificationDecision(
        allowed=False,
        reason=f"{CURL_GUARD_PREFIX}: {reason}",
        effective_method=method,
        target_category=category,
        canonical_host=host,
        is_protected=is_protected,
    )


def _eval_allowlisted_gerrit_mutation(
    method: str,
    raw_path: str,
    canonical_host: str,
    category: RestTargetCategory,
    body_texts: Sequence[str],
    *,
    actor_label: str,
) -> RestClassificationDecision:
    """Enforces exact route allowlist and `notify=OWNER` on Gerrit REST calls."""
    route, route_msg = match_gerrit_autonomous_route(method, raw_path)
    if route is None:
        return _deny(
            f"{route_msg.rstrip('.')} (mode={actor_label}, host={canonical_host!r}).",
            method=method, category=category, host=canonical_host)
    if route.requires_notify_owner:
        denied = _require_notify_owner(method, canonical_host, category,
                                       route.name, body_texts)
        if denied is not None:
            return denied
    return RestClassificationDecision(
        allowed=True,
        reason=f"Allowed {actor_label} {route.name} on {canonical_host}.",
        effective_method=method,
        target_category=category,
        canonical_host=canonical_host,
        matched_route=route.name,
        is_protected=True,
    )


def _eval_autonomous_mutation(
    method: str,
    raw_path: str,
    canonical_host: str,
    category: RestTargetCategory,
    actor_policy: ActorPolicy,
    body_texts: Sequence[str],
) -> RestClassificationDecision:
    """Enforces route table & `notify=OWNER` for autonomous-agent requests."""
    if actor_policy.state_gate_mode == StateGateMode.ENFORCE:
        if category != RestTargetCategory.GERRIT:
            return _deny(
                f"Direct mutating HTTP {method} request to protected "
                f"{category.value} host {canonical_host!r} is blocked "
                "under ENFORCE mode.",
                method=method,
                category=category,
                host=canonical_host,
            )
        return _eval_allowlisted_gerrit_mutation(
            method,
            raw_path,
            canonical_host,
            category,
            body_texts,
            actor_label="autonomous",
        )

    if category == RestTargetCategory.GERRIT and method == "POST":
        route, _ = match_gerrit_autonomous_route(method, raw_path)
        if route is not None and route.requires_notify_owner:
            denied = _require_notify_owner(method, canonical_host, category,
                                           route.name, body_texts)
            if denied is not None:
                return denied
    return RestClassificationDecision(
        allowed=True,
        reason=f"Verified autonomous {method} request to {canonical_host}.",
        effective_method=method,
        target_category=category,
        canonical_host=canonical_host,
        is_protected=True,
    )


def _eval_protected_mutation(
    method: str, raw_path: str, canonical_host: str,
    category: RestTargetCategory, actor_policy: ActorPolicy,
    body_texts: Sequence[str],
) -> RestClassificationDecision:
    """Dispatches non-read-only protected REST calls across policy tiers."""
    if actor_policy.can_mutate_remote:
        return _eval_autonomous_mutation(
            method, raw_path, canonical_host, category, actor_policy, body_texts)
    if category == RestTargetCategory.GERRIT:
        if actor_policy.can_review_gerrit:
            return _eval_allowlisted_gerrit_mutation(
                method, raw_path, canonical_host, category, body_texts,
                actor_label="interactive review")
        if actor_policy.remote_mutation_disabled:
            return _deny(
                f"Non-read-only HTTP {method} request to Gerrit host "
                f"{canonical_host!r} is blocked for actor "
                f"{actor_policy.actor_kind.value!r} (disabled via "
                "AEMU_DISABLE_REMOTE_MUTATION; unset it on a verified account "
                "to re-enable allowlisted notify=OWNER review calls).",
                method=method, category=category, host=canonical_host)
    return _deny(
        f"Non-read-only HTTP {method} request to protected {category.value} "
        f"host {canonical_host!r} is blocked for actor "
        f"{actor_policy.actor_kind.value!r} "
        "(only side-effect-free GET/HEAD requests are allowed).",
        method=method, category=category, host=canonical_host)


def classify_rest_invocation(
        url: str,
        effective_method: str,
        has_body: bool,
        has_get_flag: bool,
        actor_policy: ActorPolicy,
        *,
        globoff: bool = False,
        has_location: bool = False,
        is_gob_curl: bool = False,
        header_hosts: Sequence[tuple[str, str]] = (),
        body_texts: Sequence[str] = (),
) -> RestClassificationDecision:
    """Method-first closed REST request classifier for a single URL target."""
    method = str(effective_method or "").strip().upper()
    if not method or not METHOD_TOKEN_RE.match(method):
        return _deny(
            f"Malformed or empty HTTP method {effective_method!r}.",
            method=method or "",
        )
    if DYNAMIC_INLINE_RE.search(url):
        return _deny(
            f"Dynamic URL expansion {redact_url_for_error(url)!r} cannot be "
            "verified safely.",
            method=method,
        )

    parsed, parse_err = parse_curl_url(url, globoff=globoff)
    if parse_err is not None or parsed is None:
        return _deny(
            parse_err or f"Malformed URL {redact_url_for_error(url)!r}.",
            method=method,
        )

    category = classify_protected_host(parsed.canonical_host)
    if category is None:
        for _, hdr_host in header_hosts:
            hdr_cat = classify_protected_host(hdr_host)
            if hdr_cat is not None:
                return _deny(
                    f"Header authority {hdr_host!r} aliases protected host "
                    f"against URL {parsed.canonical_host!r}.",
                    method=method,
                    category=hdr_cat,
                    host=parsed.canonical_host,
                )
        if not is_gob_curl:
            return RestClassificationDecision(
                allowed=True,
                reason="Unprotected REST host.",
                effective_method=method,
                target_category=None,
                canonical_host=parsed.canonical_host,
                is_protected=False,
            )
        category = RestTargetCategory.GERRIT

    for hdr_name, hdr_host in header_hosts:
        if hdr_host != parsed.canonical_host:
            return _deny(
                f"Header {hdr_name!r} ({hdr_host!r}) does not match URL "
                f"authority ({parsed.canonical_host!r}).",
                method=method,
                category=category,
                host=parsed.canonical_host,
            )

    if has_location and method not in ("GET", "HEAD"):
        return _deny(
            f"Redirect following ('-L'/'--location') is prohibited on "
            f"non-GET/HEAD method {method!r}.",
            method=method,
            category=category,
            host=parsed.canonical_host,
        )
    if has_get_flag and method != "GET":
        return _deny(
            f"Conflicting '-G'/'--get' with effective method {method!r}.",
            method=method,
            category=category,
            host=parsed.canonical_host,
        )
    if method in ("GET", "HEAD") and not has_body:
        ro_err = validate_gerrit_readonly_path(parsed.raw_path)
        if ro_err is not None:
            return _deny(
                ro_err,
                method=method,
                category=category,
                host=parsed.canonical_host,
            )
        return RestClassificationDecision(
            allowed=True,
            reason=f"Verified read-only {method} request to "
            f"{parsed.canonical_host}.",
            effective_method=method,
            target_category=category,
            canonical_host=parsed.canonical_host,
            is_protected=True,
        )
    if method in ("GET", "HEAD") and has_body:
        return _deny(
            f"HTTP {method} with non-query request body is prohibited.",
            method=method,
            category=category,
            host=parsed.canonical_host,
        )
    return _eval_protected_mutation(
        method, parsed.raw_path, parsed.canonical_host,
        category, actor_policy, body_texts)


class CurlRestRequestClassifier:
    """Evaluates all `--next`/`-:` transfer units of one `curl`/`gob-curl`."""

    @staticmethod
    def tokenize(
            args: Sequence[str],
            *,
            dynamic_indices: Collection[int] = (),
    ) -> tuple[CurlTransferUnit, ...]:
        """Tokenizes `args` into per-`--next`/`-:` transfer units."""
        return tokenize_curl_units(args, dynamic_indices=dynamic_indices)

    def _evaluate_unit(
        self,
        unit: CurlTransferUnit,
        *,
        is_gob_curl: bool,
        actor_policy: ActorPolicy,
    ) -> tuple[bool, str] | None:
        if (unit.has_help_or_version and not unit.urls and
                not unit.has_non_query_flags and not unit.denied_reasons and
                not unit.unknown_flags and not unit.at_file_reasons):
            return None
        in_scope, scope_err = unit_targets_protected_or_dynamic_host(
            unit, is_gob_curl=is_gob_curl)
        if scope_err is not None:
            return (False, f"{CURL_GUARD_PREFIX}: {scope_err}")
        if not in_scope:
            return None
        for bucket in (unit.unknown_flags, unit.denied_reasons,
                       unit.at_file_reasons):
            if bucket:
                return (False, f"{CURL_GUARD_PREFIX}: {bucket[0]}")
        if unit.has_dynamic_flag_value:
            return (
                False,
                f"{CURL_GUARD_PREFIX}: Dynamic expansion in curl credential "
                "flag is prohibited on protected hosts.",
            )
        header_hosts, hdr_err = unit_authority_headers(unit)
        if hdr_err is not None:
            return (False, f"{CURL_GUARD_PREFIX}: {hdr_err}")
        if not unit.urls:
            return (
                False,
                f"{CURL_GUARD_PREFIX}: Missing URL in protected curl transfer "
                f"unit #{unit.index}.",
            )
        method, has_body, m_err = resolve_effective_method(unit)
        if m_err is not None or method is None:
            return (False, f"{CURL_GUARD_PREFIX}: {m_err}")
        for flag_label, coll in (
            ("-d/--data", unit.data_plain),
            ("--data-binary", unit.data_binary),
            ("--json", unit.json_bodies),
            ("-F/--form", unit.form_values),
            ("-T/--upload-file", unit.upload_files),
            ("--url-query", unit.url_queries),
        ):
            for _, is_dyn in coll:
                if is_dyn:
                    return (
                        False,
                        f"{CURL_GUARD_PREFIX}: Dynamic payload expansion in "
                        f"{flag_label!r} is prohibited on protected hosts.",
                    )
        body_texts = tuple(v for v, _ in (*unit.json_bodies, *unit.data_plain,
                                          *unit.data_binary))
        last_reason = ""
        for raw_url, url_dyn in unit.urls:
            if url_dyn:
                safe_url = redact_url_for_error(raw_url)
                return (
                    False,
                    f"{CURL_GUARD_PREFIX}: Dynamic URL expansion {safe_url!r} "
                    "is prohibited on protected hosts.",
                )
            dec = classify_rest_invocation(
                raw_url,
                method,
                has_body,
                unit.has_get,
                actor_policy,
                globoff=unit.has_globoff,
                has_location=unit.has_location,
                is_gob_curl=is_gob_curl,
                header_hosts=header_hosts,
                body_texts=body_texts,
            )
            if not dec.allowed:
                return (False, dec.reason)
            if dec.is_protected:
                last_reason = dec.reason
        return (True, last_reason) if last_reason else None

    def classify_invocation(
            self,
            executable: str,
            args: Sequence[str],
            actor_policy: ActorPolicy,
            *,
            dynamic_indices: Collection[int] = (),
    ) -> tuple[bool, str] | None:
        """Evaluates every `--next`/`-:` unit without early-return on ALLOW."""
        if not is_curl_executable(executable):
            return None
        is_gob = is_gob_curl_executable(executable)
        last_allow: str | None = None
        for unit in self.tokenize(args, dynamic_indices=dynamic_indices):
            verdict = self._evaluate_unit(unit,
                                          is_gob_curl=is_gob,
                                          actor_policy=actor_policy)
            if verdict is None:
                continue
            allowed, reason = verdict
            if not allowed:
                return (False, reason)
            last_allow = reason
        return (True, last_allow) if last_allow is not None else None


__all__ = [
    "CURL_GUARD_PREFIX",
    "CurlRestRequestClassifier",
    "RestClassificationDecision",
    "classify_rest_invocation",
    "is_curl_executable",
    "is_gob_curl_executable",
]
