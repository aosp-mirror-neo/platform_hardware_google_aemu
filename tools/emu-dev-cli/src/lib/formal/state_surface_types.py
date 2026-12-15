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
"""Pure zero-I/O immutable types and verdict aggregation for Stage A."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Any, Final, Literal, get_args

from lib.formal.anchor_primitives import (
    UNSET,
    UnsetType,
    normalize_relative_path,
    require_bool,
    require_str,
)
from lib.formal.anchor_types import StatefulHunkSpan
from lib.formal.normalizer_types import (
    NormalizationFallbackReason,
    freeze_str_tuple,
)

__PURE_ZERO_IO__: Final[bool] = True

DiffTier = Literal["tier_a", "tier_b", "tier_c", "tier_d"]
FileDisposition = Literal[
    "stateful",
    "verifier_self_modification",
    "stateless_fast_skip",
    "non_state_code",
]
MatchedRing = Literal["ring1", "ring2", "none"]

VALID_DIFF_TIERS: Final[frozenset[str]] = frozenset(get_args(DiffTier))
VALID_FILE_DISPOSITIONS: Final[frozenset[str]] = frozenset(
    get_args(FileDisposition))
VALID_MATCHED_RINGS: Final[frozenset[str]] = frozenset(get_args(MatchedRing))

TIER_PRECEDENCE: Final[Mapping[str, int]] = MappingProxyType({
    "tier_a": 0,
    "tier_b": 1,
    "tier_c": 2,
    "tier_d": 3,
})

_DISPOSITION_PRECEDENCE: Final[Mapping[str, int]] = MappingProxyType({
    "stateless_fast_skip": 0,
    "non_state_code": 1,
    "stateful": 2,
    "verifier_self_modification": 3,
})

_RING_PRECEDENCE: Final[Mapping[str, int]] = MappingProxyType({
    "none": 0,
    "ring2": 1,
    "ring1": 2,
})


@dataclass(frozen=True)
class StateSurfaceFileDecision:
    """Immutable Stage A classification for a single changed file."""

    rel_path: str
    disposition: FileDisposition
    fast_skip_reason: str = ""
    verifier_self_modification: bool = False
    matched_ring: MatchedRing = "none"
    matched_tokens: tuple[str, ...] = ()
    stateful_hunks: tuple[StatefulHunkSpan, ...] = ()
    old_path: str | None = None
    is_file_deletion: bool = False
    normalization_fallback_reason: NormalizationFallbackReason | None = None
    companion_carrier_paths: tuple[str, ...] = ()
    diff_tier: DiffTier = "tier_c"
    fail_closed_detail: str = ""

    def __post_init__(self) -> None:
        clean_path = normalize_relative_path(self.rel_path, label="rel_path")
        clean_old = (normalize_relative_path(self.old_path, label="old_path")
                     if self.old_path is not None else None)
        if self.disposition not in VALID_FILE_DISPOSITIONS:
            raise ValueError(
                f"Invalid disposition={self.disposition!r}: expected one of "
                f"{sorted(VALID_FILE_DISPOSITIONS)}.")
        if self.matched_ring not in VALID_MATCHED_RINGS:
            raise ValueError(
                f"Invalid matched_ring={self.matched_ring!r}: expected one of "
                f"{sorted(VALID_MATCHED_RINGS)}.")
        if self.diff_tier not in VALID_DIFF_TIERS:
            raise ValueError(
                f"Invalid diff_tier={self.diff_tier!r}: expected one of "
                f"{sorted(VALID_DIFF_TIERS)}.")
        skip_reason = require_str(self.fast_skip_reason,
                                  label="fast_skip_reason").strip()
        detail = require_str(self.fail_closed_detail,
                             label="fail_closed_detail").strip()
        is_self_mod = require_bool(self.verifier_self_modification,
                                   label="verifier_self_modification")
        is_del = require_bool(self.is_file_deletion, label="is_file_deletion")
        if (self.normalization_fallback_reason is not None and
                not isinstance(self.normalization_fallback_reason,
                               NormalizationFallbackReason)):
            raise TypeError("normalization_fallback_reason must be "
                            "NormalizationFallbackReason | None.")
        tokens = freeze_str_tuple(self.matched_tokens, label="matched_tokens")
        hunks = tuple(self.stateful_hunks)
        for idx, h in enumerate(hunks):
            if not isinstance(h, StatefulHunkSpan):
                raise TypeError(
                    f"stateful_hunks[{idx}] must be StatefulHunkSpan, got "
                    f"{type(h).__name__}.")
        companions = tuple(
            normalize_relative_path(p, label="companion_carrier_paths")
            for p in self.companion_carrier_paths)
        if self.disposition == "stateless_fast_skip":
            if not skip_reason:
                raise ValueError(
                    "stateless_fast_skip requires a non-empty fast_skip_reason."
                )
            if self.matched_ring != "none" or is_self_mod or hunks or detail:
                raise ValueError(
                    "stateless_fast_skip cannot carry matched_ring, "
                    "verifier_self_modification, stateful_hunks, or "
                    "fail_closed_detail.")
        elif self.disposition == "non_state_code":
            if (self.matched_ring != "none" or is_self_mod or skip_reason or
                    hunks):
                raise ValueError(
                    "non_state_code requires matched_ring='none', "
                    "verifier_self_modification=False, empty fast_skip_reason, "
                    "and no stateful_hunks.")
        elif self.disposition == "stateful":
            if self.matched_ring == "none" or skip_reason:
                raise ValueError(
                    "stateful disposition requires matched_ring in "
                    "('ring1', 'ring2') and empty fast_skip_reason.")
        elif self.disposition == "verifier_self_modification":
            if not is_self_mod or self.matched_ring == "none" or skip_reason:
                raise ValueError(
                    "verifier_self_modification disposition requires "
                    "verifier_self_modification=True, matched_ring in "
                    "('ring1', 'ring2'), and empty fast_skip_reason.")
        object.__setattr__(self, "rel_path", clean_path)
        object.__setattr__(self, "old_path", clean_old)
        object.__setattr__(self, "fast_skip_reason", skip_reason)
        object.__setattr__(self, "verifier_self_modification", is_self_mod)
        object.__setattr__(self, "is_file_deletion", is_del)
        object.__setattr__(self, "matched_tokens", tokens)
        object.__setattr__(self, "stateful_hunks", hunks)
        object.__setattr__(self, "companion_carrier_paths", companions)
        object.__setattr__(self, "fail_closed_detail", detail)

    @property
    def requires_formal_receipt(self) -> bool:
        """Returns True when this file requires a formal proof/exemption."""
        return self.disposition in ("stateful", "verifier_self_modification")

    @property
    def is_fast_skipped(self) -> bool:
        """Returns True when Stage A fast-skipped this file."""
        return self.disposition == "stateless_fast_skip"

    @property
    def is_stateful(self) -> bool:
        """Returns True when Ring 1 or Ring 2 matched executable state."""
        return self.disposition == "stateful"

    def to_dict(self) -> dict[str, Any]:
        """Returns a deterministic JSON-serializable snapshot."""
        return {
            "rel_path": self.rel_path,
            "old_path": self.old_path,
            "disposition": self.disposition,
            "fast_skip_reason": self.fast_skip_reason,
            "verifier_self_modification": self.verifier_self_modification,
            "matched_ring": self.matched_ring,
            "matched_tokens": list(self.matched_tokens),
            "is_file_deletion": self.is_file_deletion,
            "normalization_fallback_reason":
                (None if self.normalization_fallback_reason is None else
                 self.normalization_fallback_reason.value),
            "companion_carrier_paths": list(self.companion_carrier_paths),
            "diff_tier": self.diff_tier,
            "hunk_count": len(self.stateful_hunks),
            "fail_closed_detail": self.fail_closed_detail,
        }


def _derive_verdict_aggregates(
    decisions: tuple[StateSurfaceFileDecision, ...],) -> dict[str, Any]:
    stateful: list[str] = []
    self_mod: list[str] = []
    fast_skipped: list[str] = []
    non_state: list[str] = []
    hunks_map: dict[str, tuple[StatefulHunkSpan, ...]] = {}
    max_tier: DiffTier = "tier_a"
    seen_paths: set[str] = set()
    for dec in decisions:
        if dec.rel_path in seen_paths:
            raise ValueError(
                f"Duplicate file_decisions entry for {dec.rel_path!r}.")
        seen_paths.add(dec.rel_path)
        if TIER_PRECEDENCE[dec.diff_tier] > TIER_PRECEDENCE[max_tier]:
            max_tier = dec.diff_tier
        if dec.verifier_self_modification:
            self_mod.append(dec.rel_path)
        if dec.requires_formal_receipt:
            stateful.append(dec.rel_path)
            if dec.stateful_hunks:
                hunks_map[dec.rel_path] = dec.stateful_hunks
        elif dec.is_fast_skipped:
            fast_skipped.append(dec.rel_path)
        else:
            non_state.append(dec.rel_path)
    return {
        "requires_formal_receipt": bool(stateful),
        "verifier_self_modification": bool(self_mod),
        "diff_tier": max_tier,
        "stateful_files": tuple(stateful),
        "verifier_self_modification_files": tuple(self_mod),
        "fast_skipped_files": tuple(fast_skipped),
        "non_state_code_files": tuple(non_state),
        "stateful_hunks_by_file": MappingProxyType(hunks_map),
        "fast_skip_all": all(d.is_fast_skipped for d in decisions),
    }


@dataclass(frozen=True)
class StateSurfaceVerdict:
    """Immutable commit-level Stage A state-surface filter verdict."""

    commit_sha: str | None = None
    requires_formal_receipt: bool = UNSET  # type: ignore[assignment]
    verifier_self_modification: bool = UNSET  # type: ignore[assignment]
    diff_tier: DiffTier = UNSET  # type: ignore[assignment]
    file_decisions: tuple[StateSurfaceFileDecision, ...] = ()
    stateful_files: tuple[str, ...] = UNSET  # type: ignore[assignment]
    verifier_self_modification_files: tuple[str,
                                            ...] = (UNSET
                                                   )  # type: ignore[assignment]
    fast_skipped_files: tuple[str, ...] = UNSET  # type: ignore[assignment]
    non_state_code_files: tuple[str, ...] = UNSET  # type: ignore[assignment]
    stateful_hunks_by_file: Mapping[str,
                                    tuple[StatefulHunkSpan,
                                          ...]] = (UNSET
                                                  )  # type: ignore[assignment]
    fast_skip_all: bool = UNSET  # type: ignore[assignment]

    def __post_init__(self) -> None:
        decisions = tuple(self.file_decisions)
        for idx, dec in enumerate(decisions):
            if not isinstance(dec, StateSurfaceFileDecision):
                raise TypeError(
                    f"file_decisions[{idx}] must be StateSurfaceFileDecision.")
        derived = _derive_verdict_aggregates(decisions)
        bool_fields = (
            "requires_formal_receipt",
            "verifier_self_modification",
            "fast_skip_all",
        )
        tuple_fields = (
            "stateful_files",
            "verifier_self_modification_files",
            "fast_skipped_files",
            "non_state_code_files",
        )
        for fname in bool_fields:
            raw = getattr(self, fname)
            if not isinstance(raw, UnsetType):
                val = require_bool(raw, label=fname)
                if val != derived[fname]:
                    raise ValueError(f"Mismatched {fname}={val!r}: expected "
                                     f"{derived[fname]!r} from file_decisions.")
        if not isinstance(self.diff_tier, UnsetType):
            if self.diff_tier not in VALID_DIFF_TIERS:
                raise ValueError(f"Invalid diff_tier={self.diff_tier!r}.")
            if self.diff_tier != derived["diff_tier"]:
                raise ValueError(
                    f"Mismatched diff_tier={self.diff_tier!r}: expected "
                    f"{derived['diff_tier']!r} from file_decisions.")
        for fname in tuple_fields:
            raw = getattr(self, fname)
            if not isinstance(raw, UnsetType):
                tup = freeze_str_tuple(raw, label=fname)
                if tup != derived[fname]:
                    raise ValueError(f"Mismatched {fname}={tup!r}: expected "
                                     f"{derived[fname]!r} from file_decisions.")
        if not isinstance(self.stateful_hunks_by_file, UnsetType):
            if not isinstance(self.stateful_hunks_by_file, Mapping):
                raise TypeError("stateful_hunks_by_file must be a Mapping.")
            frozen_hunks = MappingProxyType({
                str(k): tuple(v)
                for k, v in sorted(self.stateful_hunks_by_file.items())
            })
            if frozen_hunks != derived["stateful_hunks_by_file"]:
                raise ValueError(
                    "Mismatched stateful_hunks_by_file vs file_decisions.")

        object.__setattr__(self, "file_decisions", decisions)
        for fname, val in derived.items():
            object.__setattr__(self, fname, val)

    def decision_for(self, rel_path: str) -> StateSurfaceFileDecision | None:
        """Looks up the `StateSurfaceFileDecision` for `rel_path`."""
        norm = normalize_relative_path(rel_path, label="rel_path")
        for dec in self.file_decisions:
            if dec.rel_path == norm:
                return dec
        return None

    def to_dict(self) -> dict[str, Any]:
        """Returns a deterministic JSON-serializable verdict summary."""
        return {
            "commit_sha":
                self.commit_sha,
            "requires_formal_receipt":
                self.requires_formal_receipt,
            "verifier_self_modification":
                self.verifier_self_modification,
            "diff_tier":
                self.diff_tier,
            "stateful_files":
                list(self.stateful_files),
            "verifier_self_modification_files":
                list(self.verifier_self_modification_files),
            "fast_skipped_files":
                list(self.fast_skipped_files),
            "non_state_code_files":
                list(self.non_state_code_files),
            "fast_skip_all":
                self.fast_skip_all,
            "file_decisions": [d.to_dict() for d in self.file_decisions],
        }


def _merge_file_decisions(
    existing: StateSurfaceFileDecision,
    incoming: StateSurfaceFileDecision,
) -> StateSurfaceFileDecision:
    """Merges duplicate-path `StateSurfaceFileDecision` entries."""
    disp = max((existing, incoming),
               key=lambda d: _DISPOSITION_PRECEDENCE[d.disposition]).disposition
    ring = max((existing, incoming),
               key=lambda d: _RING_PRECEDENCE[d.matched_ring]).matched_ring
    higher_tier = max((existing, incoming),
                      key=lambda d: TIER_PRECEDENCE[d.diff_tier])
    tier = higher_tier.diff_tier
    skip_reason = (higher_tier.fast_skip_reason
                   if disp == "stateless_fast_skip" else "")
    tokens = (() if disp == "stateless_fast_skip" else tuple(
        dict.fromkeys((*existing.matched_tokens, *incoming.matched_tokens))))
    companions = tuple(
        dict.fromkeys((*existing.companion_carrier_paths,
                       *incoming.companion_carrier_paths)))
    base_idx = max(
        (h.hunk_index for h in existing.stateful_hunks), default=-1) + 1
    shifted = tuple(
        replace(h, hunk_index=base_idx + idx)
        for idx, h in enumerate(incoming.stateful_hunks))
    norm = (higher_tier.normalization_fallback_reason
            if higher_tier.normalization_fallback_reason is not None else
            (existing.normalization_fallback_reason or
             incoming.normalization_fallback_reason))
    detail = ("" if disp == "stateless_fast_skip" else "; ".join(
        dict.fromkeys(d for d in (existing.fail_closed_detail,
                                  incoming.fail_closed_detail) if d)))
    return StateSurfaceFileDecision(
        rel_path=existing.rel_path,
        disposition=disp,
        fast_skip_reason=skip_reason,
        verifier_self_modification=(existing.verifier_self_modification or
                                    incoming.verifier_self_modification),
        matched_ring=ring,
        matched_tokens=tokens,
        stateful_hunks=(*existing.stateful_hunks, *shifted),
        old_path=(existing.old_path
                  if existing.old_path is not None else incoming.old_path),
        is_file_deletion=(existing.is_file_deletion or
                          incoming.is_file_deletion),
        normalization_fallback_reason=norm,
        companion_carrier_paths=companions,
        diff_tier=tier,
        fail_closed_detail=detail,
    )


def build_state_surface_verdict(
    commit_sha: str | None,
    decisions: Sequence[StateSurfaceFileDecision],
) -> StateSurfaceVerdict:
    """Aggregates per-file `StateSurfaceFileDecision` items into a verdict."""
    merged_by_path: dict[str, StateSurfaceFileDecision] = {}
    for dec in decisions:
        prev = merged_by_path.get(dec.rel_path)
        merged_by_path[dec.rel_path] = (dec if prev is None else
                                        _merge_file_decisions(prev, dec))
    return StateSurfaceVerdict(
        commit_sha=commit_sha,
        file_decisions=tuple(merged_by_path.values()),
    )


__all__ = (
    "DiffTier",
    "FileDisposition",
    "MatchedRing",
    "StateSurfaceFileDecision",
    "StateSurfaceVerdict",
    "TIER_PRECEDENCE",
    "VALID_DIFF_TIERS",
    "VALID_FILE_DISPOSITIONS",
    "VALID_MATCHED_RINGS",
    "build_state_surface_verdict",
)
