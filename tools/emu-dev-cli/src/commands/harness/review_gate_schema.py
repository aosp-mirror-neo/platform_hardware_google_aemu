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
"""Pure zero-I/O Draft 2020-12 verifier schema and `<commit>~1` pre-image checks."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
import difflib
from types import MappingProxyType
from typing import Any, Final

from lib.formal.anchors import split_blob_lines
from lib.formal.clike_lexical_normalizer import (
    LanguageLexicalProfile,
    resolve_lexical_profile,
    scan_clike_tokens,
)
from lib.formal.stage0_tree_checks_candidates import (
    STAGE2_COUNT_KEY_BY_ACTION as STAGE2_COUNT_KEY_BY_ACTION,
    VERIFIER_DECISION_ACTIONS as VERIFIER_DECISION_ACTIONS,
)

__PURE_ZERO_IO__: Final[bool] = True

COMMIT_MSG_FILE: Final[str] = "/COMMIT_MSG"
NEAR_HUNK_SNAP_DISTANCE: Final[int] = 8
CODE_REVIEW_EXTENSIONS: frozenset[str] = frozenset(
    ".c .cc .cpp .cxx .h .hh .hpp .hxx .py .kt .kts .java .rs .go .js .ts "
    ".tsx .jsx .sh .bash .mm .m .proto".split())
BLOCKING_CAPABLE_SPECIALISTS: frozenset[str] = frozenset({
    "stage0-deterministic",
    "concurrency-and-safety-auditor",
    "unicode-and-platform-auditor",
    "control-flow-auditor",
})
BLOCKING_CAPABLE_CATEGORIES: frozenset[str] = frozenset(
    {"concurrency", "unicode", "logic", "contracts", "build"})
SEVERITY_RANK: Final[Mapping[str, int]] = MappingProxyType(
    {"blocking": 0, "warning": 1, "nit": 2})
JSON_SCHEMA_DRAFT_2020_12: Final[str] = (
    "https://json-schema.org/draft/2020-12/schema")
RING2_EXEMPTION_VERDICTS: Final[tuple[str, ...]] = (
    "approve_exemption",
    "reject_exemption",
)
_MIN_MEANINGFUL_SNIPPET_LEN: Final[int] = 3
_MAX_SCAN_CHARS: Final[int] = 1_048_576
REFUTATION_VERIFIER_HEADER: Final[str] = (
    "You are the **Stage 2 Refutation Verifier** for the Android Emulator "
    "Pre-Upload Review Gate.\n"
    "Your job is to protect engineers from false-positive blocking reviews "
    "while ensuring genuine severe defects remain `keep_blocking`.\n\n"
    "### Verification Rules\n"
    "For EVERY candidate blocking finding below, inspect the Enclosing File "
    "Context and Unified Diff:\n"
    "1. **`keep_blocking`**: Choose this when the finding identifies a "
    "plausible or definite runtime bug, race condition, deadlock, "
    "memory/lifetime/handle leak, missing null/bounds/status check, API or "
    "state-machine bug, cross-platform/Unicode bug, or build breakage in the "
    "changed code unless you can point to an explicit line in the "
    "Enclosing File Context that ALREADY handles or prevents it.\n"
    "2. **`downgrade_warning`**: Choose this when the finding is a valid "
    "improvement, design/architecture concern, error-message improvement, or "
    "edge-case hardening, OR when you are uncertain whether it is a hard "
    "runtime bug. NEVER use `drop` for plausible code issues; prefer "
    "`downgrade_warning` so useful engineering feedback is preserved without "
    "blocking upload!\n"
    "3. **`downgrade_pre_existing`**: Choose this when the issue ALREADY "
    "existed in the parent commit (`<commit>~1`) unchanged (supply "
    "`pre_image_line` and `pre_image_snippet` - required verbatim full line "
    "for deleted files, optional for modified files matching the parent "
    "line); claims that cannot be verified against `<commit>~1` stay "
    "`keep_blocking`.\n"
    "4. **`drop`**: Choose this ONLY when you can prove from the Enclosing "
    "File Context or Diff that the finding is factually false (e.g., the "
    "lock/check/include it claims is missing is explicitly present in the "
    "file, or it contradicts the code on that line). Do NOT `drop` a "
    "cross-file QEMU parity, runstate/lifecycle, or snapshot-compatibility "
    "finding citing concrete symbols/files merely because the referenced "
    "baseline QEMU type or sibling file sits outside the Enclosing File "
    "Context.\n\n")


def _obj_schema(props: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return dict(
        type="object",
        additionalProperties=False,
        properties=props,
        required=required,
    )


def build_verifier_schema(
    has_ring2_exemption_claim: bool = False,) -> dict[str, Any]:
    """Builds a Draft 2020-12 JSON Schema for Stage 2 verifier output.

    When `has_ring2_exemption_claim=True`, requires `exemption_decisions`
    items (`file`, `verdict` in `RING2_EXEMPTION_VERDICTS`, `reason`).

    Raises:
        TypeError: If `has_ring2_exemption_claim` is not a strict `bool`.
    """
    if not isinstance(has_ring2_exemption_claim, bool):
        raise TypeError("has_ring2_exemption_claim must be a bool, "
                        f"got {type(has_ring2_exemption_claim).__name__}.")
    decision_item = _obj_schema(
        dict(
            candidate_index=dict(type="integer", minimum=0),
            action=dict(type="string", enum=list(VERIFIER_DECISION_ACTIONS)),
            reason=dict(type="string"),
            pre_image_line=dict(type="integer", minimum=1),
            pre_image_snippet=dict(type="string", minLength=1),
        ),
        ["candidate_index", "action", "reason"],
    )
    props: dict[str, Any] = dict(
        decisions=dict(type="array", items=decision_item))
    required: list[str] = ["decisions"]
    if has_ring2_exemption_claim:
        ex_item = _obj_schema(
            dict(
                file=dict(type="string", minLength=1),
                verdict=dict(type="string",
                             enum=list(RING2_EXEMPTION_VERDICTS)),
                reason=dict(type="string"),
            ),
            ["file", "verdict", "reason"],
        )
        props["exemption_decisions"] = dict(type="array", items=ex_item)
        required.append("exemption_decisions")
    return {"$schema": JSON_SCHEMA_DRAFT_2020_12, **_obj_schema(props, required)}


VERIFIER_SCHEMA: dict[str, Any] = build_verifier_schema()


def _strip_leading_slashes(text: str) -> str:
    cleaned = text.lstrip("/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:].lstrip("/")
    return cleaned


def normalize_repo_rel_path(
    file_path: str,
    *,
    strip_git_prefix: bool = False,
) -> str:
    """Normalizes a repository-relative POSIX path or `/COMMIT_MSG`.

    Strips leading `/` and `./` before optionally removing at most one git
    diff prefix (`a/` or `b/`), so `"/b/ren.cc"` -> `"ren.cc"`,
    `"a/b/foo.cc"` -> `"b/foo.cc"`, and `"./COMMIT_MSG"` / `"//COMMIT_MSG"` /
    `("b/COMMIT_MSG", strip_git_prefix=True)` -> `"/COMMIT_MSG"`.
    """
    cleaned = _strip_leading_slashes((file_path or "").strip().replace("\\", "/"))
    if strip_git_prefix and cleaned.startswith(("a/", "b/")):
        cleaned = _strip_leading_slashes(cleaned[2:])
    return COMMIT_MSG_FILE if cleaned == "COMMIT_MSG" else cleaned


def resolve_repo_rel_path(
    raw_path: str,
    *known_maps: Mapping[str, Any],
) -> str:
    """Normalizes `raw_path`, stripping one `a/`/`b/` only if a map matches."""
    norm = normalize_repo_rel_path(raw_path, strip_git_prefix=False)
    if not norm or norm == COMMIT_MSG_FILE:
        return norm
    if any(norm in m for m in known_maps):
        return norm
    if norm.startswith(("a/", "b/")):
        alt = normalize_repo_rel_path(norm, strip_git_prefix=True)
        if any(alt in m for m in known_maps):
            return alt
    return norm


def parse_pos_line(raw: Any) -> int | None:
    """Parses a positive 1-based line number, rejecting `bool` and `float`."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw >= 1 else None
    if isinstance(raw, str):
        try:
            val = int(raw)
        except ValueError:
            return None
        return val if val >= 1 else None
    return None


def normalize_line_map(
    raw: Mapping[str, Any] | None,
    *,
    keep_empty: bool = False,
) -> dict[str, set[int]]:
    """Normalizes `{path: lines}` into positive `int` sets preserving `a/`/`b/`."""
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, set[int]] = {}
    for path, lines in raw.items():
        key = normalize_repo_rel_path(str(path), strip_git_prefix=False)
        if not key or isinstance(lines, (str, bytes, bytearray, memoryview, Mapping)) or not isinstance(lines, Iterable):
            continue
        vals = {n for x in lines if (n := parse_pos_line(x)) is not None}
        if vals or keep_empty:
            out.setdefault(key, set()).update(vals)
    return out


def _is_meaningful(text: str) -> bool:
    s = text.strip()
    return len(s) >= _MIN_MEANINGFUL_SNIPPET_LEN and any(c.isalnum() for c in s)


def _pos_line_in_range(raw: Any, total: int) -> int | None:
    if isinstance(raw, bool) or not isinstance(raw, int):
        return None
    return raw if 1 <= raw <= total else None


def _normalize_blob_lines(
    lines: Sequence[str],
    profile: LanguageLexicalProfile | None,
    rel_path: str,
) -> tuple[list[str], list[bool], list[bool]]:
    """Returns `(signatures, meaningful_flags, is_raw_flags)` per line.

    When `profile` exists (C/C++/Java/Kotlin/JS/TS/Go), delegates tokenization
    to `lib.formal.clike_lexical_normalizer` so comments are stripped while raw
    strings, text blocks, backtick templates, regexes, and C++14 digit
    separators stay intact. Non-C-like/unknown paths fail closed to raw lines.
    """
    raw_fallback = (
        [f"raw:{ln.strip()}" for ln in lines],
        [_is_meaningful(ln) for ln in lines],
        [True] * len(lines),
    )
    if profile is None or not lines:
        return raw_fallback
    joined = "\n".join(lines)
    if len(joined) > _MAX_SCAN_CHARS:
        return raw_fallback
    scanned = scan_clike_tokens(joined, profile, rel_path=rel_path)
    if scanned.error is not None:
        return raw_fallback
    count = len(lines)
    by_line: list[list[str]] = [[] for _ in range(count)]
    text_by_line: list[list[str]] = [[] for _ in range(count)]
    multi: dict[int, set[str]] = {}
    for tok in scanned.tokens:
        if tok.kind == "asi_semi":
            continue
        if tok.line != tok.end_line:
            tag = tok.opaque_kind or tok.kind
            for ln_i in range(max(0, tok.line - 1), min(count, tok.end_line)):
                multi.setdefault(ln_i, set()).add(tag)
        elif 1 <= tok.line <= count:
            by_line[tok.line - 1].append(
                f"{tok.kind}:{tok.opaque_kind}:{tok.value}")
            text_by_line[tok.line - 1].append(tok.value)
    sigs, flags, raw_flags = [], [], []
    for idx in range(count):
        if idx in multi:
            s = lines[idx].strip()
            sigs.append(f"multi:{'+'.join(sorted(multi[idx]))}:{s}")
            flags.append(_is_meaningful(s))
            raw_flags.append(True)
        elif not by_line[idx]:
            sigs.append("")
            flags.append(False)
            raw_flags.append(False)
        else:
            sigs.append("tok:" + "\x1f".join(by_line[idx]))
            flags.append(_is_meaningful("".join(text_by_line[idx])))
            raw_flags.append(False)
    return sigs, flags, raw_flags


def _snippet_matches(
    raw_snippet: str,
    parent_line: str,
    expected_sig: str,
    profile: LanguageLexicalProfile | None,
    *,
    expect_raw: bool,
    rel_path: str,
) -> bool:
    parts = split_blob_lines(raw_snippet)
    if len(parts) != 1:
        return False
    stripped = parts[0].strip()
    if not _is_meaningful(stripped):
        return False
    if stripped == parent_line.strip():
        return True
    if expect_raw or profile is None:
        return False
    sigs, flags, raw_flags = _normalize_blob_lines(parts, profile, rel_path)
    return not raw_flags[0] and flags[0] and sigs[0] == expected_sig


def _equal_line_map(pre: Sequence[str], post: Sequence[str]) -> dict[int, int]:
    matcher = difflib.SequenceMatcher(None, pre, post, autojunk=False)
    return {
        j1 + off + 1: i1 + off + 1
        for tag, i1, i2, j1, _ in matcher.get_opcodes() if tag == "equal"
        for off in range(i2 - i1)
    }


def _has_matching_neighbor(
    pre: Sequence[str],
    pre_ok: Sequence[bool],
    pre_ln: int,
    post: Sequence[str],
    post_ln: int,
) -> bool:
    def _pair_count(seq: Sequence[str], a: str, b: str) -> int:
        return sum(1 for k in range(len(seq) - 1) if seq[k] == a and seq[k + 1] == b)

    for off in (-1, 1):
        pi, qi = pre_ln - 1 + off, post_ln - 1 + off
        if 0 <= pi < len(pre) and 0 <= qi < len(post):
            if pre_ok[pi] and pre[pi] == post[qi]:
                pair = ((pre[pi], pre[pre_ln - 1])
                        if off < 0 else (pre[pre_ln - 1], pre[pi]))
                if (_pair_count(pre, *pair) == 1 and
                        _pair_count(post, *pair) == 1):
                    return True
    return False


def verify_pre_existing_evidence(
    pre_text: str | None,
    post_text: str | None,
    finding_line: Any,
    *,
    file_path: str | None = None,
    pre_file_path: str | None = None,
    pre_image_line: Any = None,
    pre_image_snippet: Any = None,
) -> bool:
    """Verifies a `downgrade_pre_existing` claim fail-closed against `<commit>~1`.

    Uses `lib.formal.clike_lexical_normalizer` for supported C-like `file_path`
    extensions; unknown, omitted, or non-C-like paths (`.py`, `.sh`, `.bzl`,
    `.yaml`, `.md`, `.tsx`) use exact stripped lines without stripping `//`.
    Duplicated boilerplate lines require a matching meaningful neighbor line.
    Deleted files (`post_text is None`) require `pre_image_line == finding_line`
    and a full-line `pre_image_snippet` matching the parent line
    (token-normalized for single-line C-like files; exact stripped text for
    non-C-like extensions, scanner fallback, >1 MiB blobs, and multi-line
    literals).
    """
    if not pre_text or not pre_text.strip():
        return False
    pre_lines = split_blob_lines(pre_text)
    checked_pre_ln: int | None = None
    if pre_image_line is not None:
        checked_pre_ln = _pos_line_in_range(pre_image_line, len(pre_lines))
        if checked_pre_ln is None:
            return False
    if pre_image_snippet is not None and not isinstance(pre_image_snippet, str):
        return False
    label = str(file_path or "")
    profile = resolve_lexical_profile(rel_path=label) if label else None
    if pre_file_path is not None and profile is not None:
        if resolve_lexical_profile(rel_path=str(pre_file_path)) != profile:
            profile = None
    pre_norm, pre_ok, pre_raw = _normalize_blob_lines(pre_lines, profile, label)
    if post_text is None:
        f_ln = _pos_line_in_range(finding_line, len(pre_lines))
        if (f_ln is None or checked_pre_ln is None or checked_pre_ln != f_ln or
                pre_image_snippet is None or not pre_ok[checked_pre_ln - 1]):
            return False
        idx = checked_pre_ln - 1
        return _snippet_matches(
            pre_image_snippet, pre_lines[idx], pre_norm[idx], profile,
            expect_raw=pre_raw[idx], rel_path=label)
    post_lines = split_blob_lines(post_text)
    post_ln = _pos_line_in_range(finding_line, len(post_lines))
    if post_ln is None:
        return False
    post_norm, post_ok, _ = _normalize_blob_lines(post_lines, profile, label)
    if not post_ok[post_ln - 1]:
        return False
    target = post_norm[post_ln - 1]
    eq_map = _equal_line_map(pre_norm, post_norm)
    unique_pair = pre_norm.count(target) == 1 and post_norm.count(target) == 1
    if checked_pre_ln is not None:
        if pre_norm[checked_pre_ln - 1] != target:
            return False
        aligned = eq_map.get(post_ln) == checked_pre_ln
        has_ctx = (
            unique_pair or _has_matching_neighbor(
                pre_norm, pre_ok, checked_pre_ln, post_norm, post_ln)
            if aligned else unique_pair and _has_matching_neighbor(
                pre_norm, pre_ok, checked_pre_ln, post_norm, post_ln))
        if not has_ctx:
            return False
        matched_pre_ln = checked_pre_ln
    else:
        mapped = eq_map.get(post_ln)
        if mapped is None or not unique_pair:
            return False
        matched_pre_ln = mapped
    if not pre_ok[matched_pre_ln - 1]:
        return False
    if pre_image_snippet is not None:
        idx = matched_pre_ln - 1
        return _snippet_matches(
            pre_image_snippet, pre_lines[idx], pre_norm[idx], profile,
            expect_raw=pre_raw[idx], rel_path=label)
    return True


__all__ = [
    "BLOCKING_CAPABLE_CATEGORIES",
    "BLOCKING_CAPABLE_SPECIALISTS",
    "CODE_REVIEW_EXTENSIONS",
    "COMMIT_MSG_FILE",
    "JSON_SCHEMA_DRAFT_2020_12",
    "NEAR_HUNK_SNAP_DISTANCE",
    "REFUTATION_VERIFIER_HEADER",
    "RING2_EXEMPTION_VERDICTS",
    "SEVERITY_RANK",
    "STAGE2_COUNT_KEY_BY_ACTION",
    "VERIFIER_DECISION_ACTIONS",
    "VERIFIER_SCHEMA",
    "build_verifier_schema",
    "normalize_line_map",
    "normalize_repo_rel_path",
    "parse_pos_line",
    "resolve_repo_rel_path",
    "verify_pre_existing_evidence",
]
