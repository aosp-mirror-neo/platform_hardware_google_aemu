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
"""Pure zero-I/O YAML comment-stripping, quote-tracking, and flow checker."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import re
from typing import Final

from lib.formal.normalizer_types import (
    NormalizationFallbackReason,
    NormalizedTokenResult,
)
from lib.formal.normalizer_validation import make_fallback_result

__PURE_ZERO_IO__: Final[bool] = True

DOC_MARKER_TOKENS: Final[frozenset[str]] = frozenset({"---", "..."})
FLOW_OPEN: Final[dict[str, str]] = {"{": "}", "[": "]"}
FLOW_CLOSE: Final[frozenset[str]] = frozenset({"}", "]"})
_TAG_ANCHOR_TOKEN_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:!<[^>\s]+>|![^\s{}\[\],]*|&[^\s{}\[\],]+)")
_ALIAS_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"\*[^\s{}\[\],:]+")
_AFTER_QUOTE_OK: Final[frozenset[str]] = frozenset({",", "]", "}", ":"})


@dataclass(frozen=True)
class QuoteStripResult:
    """Result of stripping trailing `#` comments and balancing quotes."""

    code: str = ""
    unquoted: tuple[tuple[int, str], ...] = ()
    has_trailing_comment: bool = False
    error: NormalizedTokenResult | None = None


def make_yaml_error(
    reason: NormalizationFallbackReason,
    detail: str,
    remediation: str,
    *,
    line_no: int,
    label: str,
) -> NormalizedTokenResult:
    """Builds a fail-closed YAML `NormalizedTokenResult` at `line_no`."""
    return make_fallback_result(
        language="yaml",
        reason=reason,
        detail=detail,
        remediation=remediation,
        origin_line=line_no if label == "pre_text" else None,
        candidate_line=line_no if label == "post_text" else None,
    )


def strip_comment_and_scan_quotes(
    line: str,
    *,
    line_no: int,
    label: str,
    rel_path: str,
) -> QuoteStripResult:
    """Strips unquoted trailing `#` comments with node-start quote tracking."""
    n = len(line)
    in_quote: str | None = None
    unquoted: list[tuple[int, str]] = []
    comment_start = n
    at_node_start = True
    just_closed_quote = False
    after_flow_or_alias = False
    i = 0
    while i < n:
        ch = line[i]
        if in_quote == "'":
            if ch == "'":
                if i + 1 < n and line[i + 1] == "'":
                    i += 2
                    continue
                in_quote = None
                just_closed_quote = True
                at_node_start = False
                after_flow_or_alias = False
            i += 1
            continue
        if in_quote == '"':
            if ch == "\\":
                if i + 1 >= n:
                    err = make_yaml_error(
                        NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING,
                        f"{rel_path}: {label} L{line_no} ends mid-escape.",
                        "Close double-quoted YAML strings on one line.",
                        line_no=line_no,
                        label=label,
                    )
                    return QuoteStripResult(error=err)
                i += 2
                continue
            if ch == '"':
                in_quote = None
                just_closed_quote = True
                at_node_start = False
                after_flow_or_alias = False
            i += 1
            continue
        if ch == "#" and (i == 0 or line[i - 1] in (" ", "\t")):
            comment_start = i
            break
        if ch == "\t":
            err = make_yaml_error(
                NormalizationFallbackReason.TAB_INDENTATION,
                f"{rel_path}: {label} L{line_no} contains unquoted tab.",
                "Replace unquoted tabs with spaces in YAML.",
                line_no=line_no,
                label=label,
            )
            return QuoteStripResult(error=err)
        if ch == " ":
            unquoted.append((i, ch))
            i += 1
            continue
        if just_closed_quote:
            if ch not in _AFTER_QUOTE_OK:
                err = make_yaml_error(
                    NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING,
                    f"{rel_path}: {label} L{line_no} has unexpected content "
                    f"{ch!r} after closing quote.",
                    "Separate quoted YAML scalars cleanly or run full review.",
                    line_no=line_no,
                    label=label,
                )
                return QuoteStripResult(error=err)
            just_closed_quote = False
            unquoted.append((i, ch))
            # After a quoted mapping key or comma, the next value can be quoted.
            at_node_start = ch in (":", ",")
            after_flow_or_alias = ch in ("}", "]")
            i += 1
            continue
        # Open a quoted scalar strictly at node start; mid-scalar `'`/`"` are
        # literal plain-scalar characters per YAML 1.2 §7.3.3.
        if at_node_start and ch in ("'", '"'):
            in_quote = ch
            at_node_start = False
            after_flow_or_alias = False
            i += 1
            continue
        if i == 0 and line[:3] in DOC_MARKER_TOKENS and (n == 3 or line[3]
                                                         in (" ", "\t")):
            for k in range(3):
                unquoted.append((k, line[k]))
            at_node_start = True
            after_flow_or_alias = False
            i = 3
            continue
        if at_node_start and ch in ("!", "&"):
            match = _TAG_ANCHOR_TOKEN_RE.match(line, i)
            if match is not None:
                for k in range(i, match.end()):
                    unquoted.append((k, line[k]))
                i = match.end()
                at_node_start = True
                after_flow_or_alias = False
                continue
        if at_node_start and ch == "*":
            match = _ALIAS_TOKEN_RE.match(line, i)
            if match is not None:
                for k in range(i, match.end()):
                    unquoted.append((k, line[k]))
                i = match.end()
                at_node_start = False
                after_flow_or_alias = True
                continue
        unquoted.append((i, ch))
        if ch in ("{", "[", ","):
            at_node_start = True
            after_flow_or_alias = False
        elif ch in ("}", "]"):
            at_node_start = False
            after_flow_or_alias = True
        elif ch == ":" and (after_flow_or_alias or i + 1 == n or
                            line[i + 1] in (" ", "\t")):
            at_node_start = True
            after_flow_or_alias = False
        elif at_node_start and ch in ("-", "?") and (i + 1 == n or line[i + 1]
                                                     in (" ", "\t")):
            at_node_start = True
            after_flow_or_alias = False
        else:
            at_node_start = False
            after_flow_or_alias = False
        i += 1

    if in_quote is not None:
        err = make_yaml_error(
            NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING,
            f"{rel_path}: {label} L{line_no} has unclosed {in_quote!r} scalar.",
            "Close quoted YAML scalars on one line or run full review.",
            line_no=line_no,
            label=label,
        )
        return QuoteStripResult(error=err)
    code = line[:comment_start].rstrip(" \t")
    cutoff = len(code)
    kept = tuple((idx, c) for idx, c in unquoted if idx < cutoff)
    return QuoteStripResult(
        code=code,
        unquoted=kept,
        has_trailing_comment=(comment_start < n),
    )


def check_flow_balance(
    unquoted_chars: Sequence[tuple[int, str]],
    *,
    line_no: int,
    label: str,
    rel_path: str,
) -> tuple[bool, NormalizedTokenResult | None]:
    """Verifies inline `{...}` / `[...]` flow brackets balance on one line."""
    stack: list[str] = []
    has_flow = False
    for _, ch in unquoted_chars:
        if ch in FLOW_OPEN:
            has_flow = True
            stack.append(FLOW_OPEN[ch])
        elif ch in FLOW_CLOSE:
            has_flow = True
            if not stack or stack[-1] != ch:
                return True, make_yaml_error(
                    NormalizationFallbackReason.FLOW_COLLECTION_DELTA,
                    f"{rel_path}: {label} L{line_no} unmatched flow {ch!r}.",
                    "Run full review for unbalanced/multi-line flow YAML.",
                    line_no=line_no,
                    label=label,
                )
            stack.pop()
    if stack:
        return True, make_yaml_error(
            NormalizationFallbackReason.FLOW_COLLECTION_DELTA,
            f"{rel_path}: {label} L{line_no} opens multi-line flow collection.",
            "Run full review for multi-line YAML flow collections.",
            line_no=line_no,
            label=label,
        )
    return has_flow, None


__all__ = (
    "DOC_MARKER_TOKENS",
    "FLOW_CLOSE",
    "FLOW_OPEN",
    "QuoteStripResult",
    "check_flow_balance",
    "make_yaml_error",
    "strip_comment_and_scan_quotes",
)
