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
"""Pure zero-I/O `git push` refspec parser, `Stage2Result`, and push policy.

Internal helper module; downstream callers should import via `core.git_argv`
(or `clients.git_service`).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Final, Protocol, runtime_checkable

from core.git_argv_config import has_control_chars, validate_git_branch_name

__PURE_ZERO_IO__: Final[bool] = True

ALLOWED_RESTRICTED_BARE_PUSH_OPTIONS: Final[frozenset[str]] = frozenset({
    "nokeycheck",
    "private",
    "remove-private",
    "wip",
})

ALLOWED_RESTRICTED_PARAM_PUSH_KEYS: Final[frozenset[str]] = frozenset({
    "cc",
    "hashtag",
    "ht",
    "r",
    "topic",
})

ALLOWED_RESTRICTED_NOTIFY_VALUES: Final[frozenset[str]] = frozenset({
    "NONE",
    "OWNER",
})

ALLOWED_RESTRICTED_LABEL_VALUE: Final[str] = "Presubmit-Ready+1"

_ALLOWED_SUMMARY: Final[str] = (
    "wip, private, remove-private, nokeycheck, topic=<val>, "
    "hashtag=<val>/ht=<val>, r=<acct>/cc=<acct>, notify=NONE|OWNER, "
    "l=Presubmit-Ready+1, or label=Presubmit-Ready+1")


@runtime_checkable
class SupportsRemoteMutationPolicy(Protocol):
    """Structural interface implemented by actor policy objects."""

    @property
    def can_mutate_remote(self) -> bool:
        """Returns True when the actor may trigger remote Gerrit mutations."""


@runtime_checkable
class HasPushOptions(Protocol):
    """Structural interface for parsed `git` / `repo` invocations."""

    @property
    def all_push_options(self) -> tuple[str, ...]:
        """Returns all normalized Gerrit push options carried by the call."""


def _strip_gerrit_for_prefix(dst_ref: str) -> str | None:
    """Strips `refs/for/[refs/heads/]` or returns `None` if absent."""
    if not dst_ref.startswith("refs/for/"):
        return None
    tail = dst_ref[len("refs/for/"):]
    if tail.startswith("refs/heads/"):
        tail = tail[len("refs/heads/"):]
    return tail


def _is_valid_gerrit_for_dst(dst_ref: str) -> tuple[bool, str]:
    """Checks `dst_ref` is a well-formed `refs/for/<branch>` target."""
    tail = _strip_gerrit_for_prefix(dst_ref)
    if tail is None:
        return (False, f"Push target {dst_ref!r} must begin with 'refs/for/' "
                "(direct branch or tag pushes are prohibited).")
    if not tail:
        return (False,
                f"Push target {dst_ref!r} is missing a branch name after "
                "'refs/for/'.")
    err = validate_git_branch_name(tail, full_ref=dst_ref)
    if err:
        return (False, err)
    return (True, "")


def _collect_refspec_errors(spec: ParsedPushRefspec) -> tuple[str, ...]:
    """Single source of truth returning every violation for `spec`."""
    label = spec.raw or f"{spec.src_rev}:{spec.dst_ref}"
    if not spec.raw and not spec.src_rev and not spec.dst_ref:
        return ("Empty push refspec is prohibited.",)
    reasons: list[str] = []
    if spec.is_negative:
        reasons.append(f"Negative refspec {label!r} is prohibited.")
    if not spec.dst_ref:
        if spec.raw and ":" in spec.raw:
            if not spec.src_rev:
                reasons.append(
                    f"Deletion refspec {label!r} with empty source rev is "
                    "prohibited.")
            elif "*" in spec.src_rev or has_control_chars(spec.src_rev):
                reasons.append(
                    f"Wildcard or malformed source rev {spec.src_rev!r} in "
                    f"refspec {label!r} is prohibited.")
            reasons.append(
                f"Refspec {label!r} is missing a destination ref after ':'.")
        elif not spec.is_negative:
            reasons.append(
                f"Direct colonless refspec {label!r} is prohibited; use "
                "explicit '<src>:refs/for/<branch>'.")
        return tuple(reasons)
    if not spec.src_rev:
        reasons.append(
            f"Deletion refspec {label!r} with empty source rev is prohibited.")
    elif "*" in spec.src_rev or has_control_chars(spec.src_rev):
        reasons.append(
            f"Wildcard or malformed source rev {spec.src_rev!r} in refspec "
            f"{label!r} is prohibited.")
    ok, dst_err = _is_valid_gerrit_for_dst(spec.dst_ref)
    if not ok:
        reasons.append(dst_err)
    return tuple(reasons)


@dataclass(frozen=True)
class ParsedPushRefspec:
    """Immutable normalized `git push` refspec representation."""

    src_rev: str
    is_forced: bool
    is_negative: bool
    dst_ref: str
    refspec_options: tuple[str, ...] = ()
    raw: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "refspec_options", tuple(self.refspec_options))

    @property
    def is_deletion(self) -> bool:
        """Returns True for `:dst` remote-ref deletion refspecs."""
        return not self.src_rev and bool(self.dst_ref)

    @property
    def is_gerrit_for_ref(self) -> bool:
        """Returns True when `dst_ref` is a valid `refs/for/<branch>` ref."""
        ok, _ = _is_valid_gerrit_for_dst(self.dst_ref)
        return ok

    @property
    def target_branch(self) -> str:
        """Returns the normalized branch name beneath `refs/for/`, or `''`."""
        if not self.is_gerrit_for_ref:
            return ""
        return _strip_gerrit_for_prefix(self.dst_ref) or ""

    @property
    def is_prohibited(self) -> bool:
        """Returns True when refspec violates Gerrit `refs/for/` push rules."""
        return bool(_collect_refspec_errors(self))


@dataclass
class Stage2Result:
    """Mutable intermediate result returned from Stage-2 subcommand parsers."""

    positional: list[str] = field(default_factory=list)
    refspecs: list[ParsedPushRefspec] = field(default_factory=list)
    push_options: list[str] = field(default_factory=list)
    repo_override: str | None = None
    is_dry_run: bool = False
    is_help_or_query: bool = False
    no_verify: bool = False
    mutates_head_or_refs: bool = True
    unsafe_reasons: list[str] = field(default_factory=list)
    prohibited_reasons: list[str] = field(default_factory=list)


def parse_push_refspec(token: str) -> tuple[ParsedPushRefspec, tuple[str, ...]]:
    """Parses one `git push` refspec into `(spec, prohibited_reasons)`."""
    raw = str(token)
    if not raw:
        spec = ParsedPushRefspec(src_rev="",
                                 is_forced=False,
                                 is_negative=False,
                                 dst_ref="",
                                 raw=raw)
        return (spec, _collect_refspec_errors(spec))

    body = raw
    is_forced = False
    is_negative = False
    if body.startswith("^"):
        is_negative = True
        body = body[1:]
        if body.startswith("+"):
            is_forced = True
            body = body[1:]
    elif body.startswith("+"):
        is_forced = True
        body = body[1:]
        if body.startswith("^"):
            is_negative = True
            body = body[1:]

    if ":" not in body:
        spec = ParsedPushRefspec(src_rev=body,
                                 is_forced=is_forced,
                                 is_negative=is_negative,
                                 dst_ref="",
                                 raw=raw)
        return (spec, _collect_refspec_errors(spec))

    src_rev, raw_dst = body.split(":", 1)
    if "%" in raw_dst:
        dst_ref, opts_part = raw_dst.split("%", 1)
        refspec_options = tuple(opts_part.split(","))
    else:
        dst_ref = raw_dst
        refspec_options = ()

    spec = ParsedPushRefspec(src_rev=src_rev,
                             is_forced=is_forced,
                             is_negative=is_negative,
                             dst_ref=dst_ref,
                             refspec_options=refspec_options,
                             raw=raw)
    return (spec, _collect_refspec_errors(spec))


@dataclass(frozen=True)
class PushOptionDecision:
    """Immutable verdict produced by `PushOptionPolicy.evaluate`."""

    allowed: bool
    rejected_options: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()
    inspected_options: tuple[str, ...] = ()
    actor_can_mutate_remote: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "rejected_options",
                           tuple(self.rejected_options))
        object.__setattr__(self, "reasons", tuple(self.reasons))
        object.__setattr__(self, "inspected_options",
                           tuple(self.inspected_options))


def _resolve_can_mutate_remote(
    actor_policy: SupportsRemoteMutationPolicy | None,
    can_mutate_remote: bool | None,
) -> bool:
    """Extracts fail-closed boolean remote-mutation authority.

    Raises:
        ValueError: If both `actor_policy` and `can_mutate_remote` are set.
        TypeError: If a bare `bool` is passed positionally for `actor_policy`.
    """
    if actor_policy is not None and can_mutate_remote is not None:
        raise ValueError(
            "Pass either 'actor_policy' or 'can_mutate_remote', not both.")
    if can_mutate_remote is not None:
        return isinstance(can_mutate_remote, bool) and can_mutate_remote
    if actor_policy is None:
        return False
    if isinstance(actor_policy, bool):
        raise TypeError(
            "Pass a policy object implementing 'can_mutate_remote' for "
            "'actor_policy', or use keyword 'can_mutate_remote=...' instead of "
            "a bare bool.")
    raw_flag = getattr(actor_policy, "can_mutate_remote", False)
    return isinstance(raw_flag, bool) and raw_flag


@dataclass(frozen=True)
class PushOptionPolicy:
    """Closed single-sourced allowlist for Gerrit push options."""

    block_submit_for_autonomous: bool = True

    def check_restricted_option(self, option: str) -> tuple[bool, str]:
        """Checks one normalized push option under restricted actor mode."""
        if not option or has_control_chars(option) or option != option.strip():
            return (False, f"Malformed or empty Gerrit push option {option!r}. "
                    f"Allowed options: {_ALLOWED_SUMMARY}.")
        if "=" not in option:
            if option.lower() in ALLOWED_RESTRICTED_BARE_PUSH_OPTIONS:
                return (True, "")
            return (False,
                    f"Disallowed Gerrit push option {option!r} when remote "
                    "mutations are restricted. Allowed options: "
                    f"{_ALLOWED_SUMMARY}.")
        key, val = option.split("=", 1)
        key_lower = key.lower()
        if key_lower in ALLOWED_RESTRICTED_PARAM_PUSH_KEYS:
            if not val:
                return (False,
                        f"Push option {option!r} requires a non-empty value.")
            return (True, "")
        if key_lower == "notify":
            if val.upper() in ALLOWED_RESTRICTED_NOTIFY_VALUES:
                return (True, "")
            return (False, f"Disallowed notification option {option!r}; only "
                    "'notify=NONE' or 'notify=OWNER' is permitted when remote "
                    "mutations are restricted.")
        if key_lower in ("l", "label"):
            if val == ALLOWED_RESTRICTED_LABEL_VALUE:
                return (True, "")
            return (False, f"Disallowed label vote {option!r}; only "
                    f"{ALLOWED_RESTRICTED_LABEL_VALUE!r} is permitted when "
                    "remote mutations are restricted.")
        return (False, f"Disallowed Gerrit push option {option!r} when remote "
                f"mutations are restricted. Allowed options: "
                f"{_ALLOWED_SUMMARY}.")

    def evaluate(
        self,
        options: Sequence[str],
        *,
        can_mutate_remote: bool = False,
    ) -> PushOptionDecision:
        """Evaluates all push option tokens against the actor policy."""
        is_autonomous = isinstance(can_mutate_remote,
                                   bool) and can_mutate_remote
        inspected = tuple(str(o) for o in options)
        rejected: list[str] = []
        reasons: list[str] = []
        for opt in inspected:
            if not is_autonomous:
                ok, reason = self.check_restricted_option(opt)
                if not ok:
                    rejected.append(opt)
                    reasons.append(reason)
                continue
            if not opt or not opt.strip() or has_control_chars(opt):
                rejected.append(opt)
                reasons.append(
                    f"Malformed or empty Gerrit push option {opt!r}.")
            else:
                low = opt.strip().lower()
                if self.block_submit_for_autonomous and (
                        low == "submit" or low.startswith("submit=")):
                    rejected.append(opt)
                    reasons.append(
                        "Push option 'submit' submits changes directly and is "
                        "blocked for automated uploads.")
        return PushOptionDecision(allowed=not rejected,
                                  rejected_options=tuple(rejected),
                                  reasons=tuple(reasons),
                                  inspected_options=inspected,
                                  actor_can_mutate_remote=is_autonomous)

    def evaluate_invocation(
        self,
        invocation: HasPushOptions,
        actor_policy: SupportsRemoteMutationPolicy | None = None,
        *,
        can_mutate_remote: bool | None = None,
    ) -> PushOptionDecision:
        """Evaluates a `ParsedGitInvocation` or `ParsedRepoInvocation`.

        Raises:
            TypeError: If `invocation` lacks `all_push_options` or a bare
                `bool` is passed for `actor_policy`.
            ValueError: If both `actor_policy` and `can_mutate_remote` are set.
        """
        effective = _resolve_can_mutate_remote(actor_policy, can_mutate_remote)
        if not isinstance(invocation, HasPushOptions):
            raise TypeError("Expected a parsed git or repo invocation exposing "
                            "'all_push_options'.")
        base = self.evaluate(invocation.all_push_options,
                             can_mutate_remote=effective)
        extra_tokens, extra_reasons = _collect_invocation_rejections(invocation)
        if not extra_tokens and not extra_reasons:
            return base
        rejected = list(base.rejected_options)
        for tok in extra_tokens:
            if tok not in rejected:
                rejected.append(tok)
        reasons = list(base.reasons)
        for rsn in extra_reasons:
            if rsn not in reasons:
                reasons.append(rsn)
        return PushOptionDecision(
            allowed=False,
            rejected_options=tuple(rejected),
            reasons=tuple(reasons),
            inspected_options=base.inspected_options,
            actor_can_mutate_remote=base.actor_can_mutate_remote,
        )


def _collect_invocation_rejections(
    invocation: object,
) -> tuple[list[str], list[str]]:
    """Collects fail-closed parser rejections carried on a git/repo invocation."""
    extra_tokens: list[str] = []
    extra_reasons: list[str] = []

    def _extend_strings(target: list[str], attr: str) -> None:
        raw = getattr(invocation, attr, ())
        if isinstance(raw, (str, bytes)):
            return
        for item in raw or ():
            text = str(item)
            if text and text not in target:
                target.append(text)

    _extend_strings(extra_reasons, "unsafe_config_reasons")
    _extend_strings(extra_reasons, "prohibited_push_reasons")
    _extend_strings(extra_reasons, "unknown_reasons")
    _extend_strings(extra_tokens, "unknown_tokens")

    if getattr(invocation, "is_prohibited_remote_plumbing", False):
        sub = str(getattr(invocation, "subcommand", "")) or "plumbing"
        msg = f"Prohibited git remote plumbing subcommand {sub!r}."
        if msg not in extra_reasons:
            extra_reasons.append(msg)
        if sub not in extra_tokens:
            extra_tokens.append(sub)
    if getattr(invocation, "has_unsafe_config_override", False) and not getattr(
            invocation, "unsafe_config_reasons", ()):
        extra_reasons.append("Invocation carries an unsafe git config override.")
    if getattr(invocation, "has_prohibited_push_mode", False) and not getattr(
            invocation, "prohibited_push_reasons", ()):
        extra_reasons.append("Invocation uses a prohibited push mode.")
    if getattr(invocation, "has_unknown_flag_or_alias", False) and not getattr(
            invocation, "unknown_reasons", ()):
        extra_reasons.append("Invocation contains an unrecognized flag or alias.")
    return extra_tokens, extra_reasons


DEFAULT_PUSH_OPTION_POLICY: Final[PushOptionPolicy] = PushOptionPolicy()



def validate_push_options_for_actor(
    options: Sequence[str],
    actor_policy: SupportsRemoteMutationPolicy | None = None,
    *,
    can_mutate_remote: bool | None = None,
    policy: PushOptionPolicy = DEFAULT_PUSH_OPTION_POLICY,
) -> PushOptionDecision:
    """Validates `options` using the closed `PushOptionPolicy` allowlist.

    Raises:
        TypeError: If a bare `bool` is passed for `actor_policy`.
        ValueError: If both `actor_policy` and `can_mutate_remote` are set.
    """
    effective = _resolve_can_mutate_remote(actor_policy, can_mutate_remote)
    return policy.evaluate(options, can_mutate_remote=effective)
