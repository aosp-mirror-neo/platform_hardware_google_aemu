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
"""Pure zero-I/O commit-message parser and validator for `lib.commit_dialects`."""

from __future__ import annotations

from collections.abc import Sequence
import re
from typing import Final

from lib.commit_dialect_specs import (
    ALLOWED_SEMANTIC_TYPES, BRACKET_SUBJECT_PATTERN, BRACKET_TAG_PATTERN,
    BUG_LINE_PATTERN, CHANGE_ID_LINE_PATTERN, CommitDialect, CommitIssue,
    CommitMessageParts, CommitValidationResult, DialectSpec, IssueSeverity,
    ORIGINAL_AUTHOR_LINE_PATTERN, TEST_LINE_PATTERN,
    UNIVERSAL_FORBIDDEN_EQ_TRAILERS, coerce_commit_dialect,
    extract_all_change_ids, find_banned_codename_lines,
    non_imperative_lead_word, semantic_pattern_for_spec)

__PURE_ZERO_IO__: Final[bool] = True

_FOOTER_LINE_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:BREAKING CHANGE|[\w-]+)(?::[ \t]+|:[ \t]*$|=).*$")
_FORBIDDEN_EQ_ALTS: Final[str] = "|".join(
    re.escape(k.lower()) for k in sorted(UNIVERSAL_FORBIDDEN_EQ_TRAILERS))
_KNOWN_FOOTER_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:(?:bug|test|change-id|flag|signed-off-by|co-authored-by|reviewed-by|"
    r"acked-by|tested-by|merged-in|ignore-aosp-first|topic|fixes|"
    rf"breaking change)[ \t]*:|(?:{_FORBIDDEN_EQ_ALTS})[ \t]*=)",
    re.IGNORECASE,
)
_EQ_TRAILER_RE: Final[re.Pattern[str]] = re.compile(
    r"^[ \t]*([A-Za-z][A-Za-z0-9_-]*)[ \t]*=")
_COLON_TRAILER_RE: Final[re.Pattern[str]] = re.compile(
    r"^[ \t]*([A-Za-z][A-Za-z0-9_-]*)[ \t]*:")


def _fenced_line_numbers(raw_lines: Sequence[str],
                         start_idx: int = 0) -> frozenset[int]:
    """Returns 1-based line numbers delimiting or inside ``` fences."""
    fenced: set[int] = set()
    in_fence = False
    for idx in range(start_idx, len(raw_lines)):
        if raw_lines[idx].strip().startswith("```"):
            fenced.add(idx + 1)
            in_fence = not in_fence
        elif in_fence:
            fenced.add(idx + 1)
    return frozenset(fenced)


def _is_trailer_line_candidate(ln_no: int, line: str,
                               fenced: frozenset[int]) -> bool:
    return ln_no not in fenced and not line.startswith("    ")


def _is_footer_paragraph(para: Sequence[tuple[int, str]],
                         fenced: frozenset[int]) -> bool:
    return (all(
        _is_trailer_line_candidate(n, ln, fenced) and
        (_FOOTER_LINE_RE.match(ln.strip()) or
         _KNOWN_FOOTER_RE.match(ln.strip())) for n, ln in para) and
            any(_KNOWN_FOOTER_RE.match(ln.strip()) for _, ln in para))


def parse_commit_message(message: str) -> CommitMessageParts:
    """Splits a raw commit message into indexed subject, body, and footers."""
    raw = message.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    while raw and raw[-1] == "":
        raw.pop()
    subj_idx = next((i for i, ln in enumerate(raw) if ln.strip()), None)
    if subj_idx is None:
        return CommitMessageParts("", 0, (), (), tuple(raw))
    rest = [(i + 1, raw[i]) for i in range(subj_idx + 1, len(raw))]
    paras: list[list[tuple[int, str]]] = []
    cur: list[tuple[int, str]] = []
    for item in rest:
        if item[1].strip():
            cur.append(item)
        elif cur:
            paras.append(cur)
            cur = []
    if cur:
        paras.append(cur)
    if not paras:
        return CommitMessageParts(raw[subj_idx], subj_idx + 1, (), (),
                                  tuple(raw))
    fenced = _fenced_line_numbers(raw, subj_idx + 1)
    f_blocks: list[list[tuple[int, str]]] = []
    last = paras[-1]
    if _is_footer_paragraph(last, fenced):
        f_blocks.append(paras.pop())
        while paras and _is_footer_paragraph(paras[-1], fenced):
            f_blocks.append(paras.pop())
    else:
        split = len(last)
        while split > 0:
            ln_no, ln = last[split - 1]
            if (_is_trailer_line_candidate(ln_no, ln, fenced) and
                    _KNOWN_FOOTER_RE.match(ln.strip())):
                split -= 1
            else:
                break
        if split < len(last):
            f_blocks.append(last[split:])
            if split:
                paras[-1] = last[:split]
            else:
                paras.pop()
                while paras and _is_footer_paragraph(paras[-1], fenced):
                    f_blocks.append(paras.pop())
    footer = tuple(item for blk in reversed(f_blocks) for item in blk)
    if not paras:
        body: tuple[tuple[int, str], ...] = ()
    else:
        lo, hi = paras[0][0][0], paras[-1][-1][0]
        body = tuple((n, t) for n, t in rest if lo <= n <= hi)
    return CommitMessageParts(raw[subj_idx], subj_idx + 1, body, footer,
                              tuple(raw))


def _add(issues: list[CommitIssue],
         code: str,
         msg: str,
         fix: str,
         line: int = 0,
         sev: IssueSeverity = "error") -> None:
    issues.append(CommitIssue(code, sev, msg, fix, line))


def _is_cap_start(desc: str) -> bool:
    ch = desc[0]
    return ch.isupper() or (ch.isalpha() and not ch.islower())


def _is_line_len_exempt(line: str) -> bool:
    return ("://" in line or line.startswith("    ") or
            line.lstrip().startswith("> "))


def _check_subject(parts: CommitMessageParts, spec: DialectSpec,
                   issues: list[CommitIssue]) -> None:
    raw, ln = parts.subject, parts.subject_line
    trimmed = raw.strip()
    if raw.startswith((" ", "\t")):
        _add(issues, "LEADING_SPACES",
             f"Line {ln}: Subject should not start with spaces.",
             "Remove leading whitespace from the subject line.", ln)
    if raw.endswith((" ", "\t")):
        _add(issues, "TRAILING_SPACES",
             f"Line {ln}: Subject should not end with spaces.",
             "Remove trailing whitespace from the subject line.", ln)
    if len(trimmed) > spec.max_subject_len:
        _add(
            issues, "SUBJECT_TOO_LONG",
            f"Line {ln}: Subject exceeds {spec.max_subject_len} characters "
            f"({len(trimmed)} > {spec.max_subject_len}).",
            f"Shorten the subject to <= {spec.max_subject_len} chars.", ln)
    elif len(trimmed) > spec.preferred_subject_len:
        _add(
            issues, "SUBJECT_PREFERRED_LENGTH",
            f"Line {ln}: Subject length ({len(trimmed)}) exceeds preferred "
            f"{spec.preferred_subject_len}-char guideline "
            f"(hard limit: {spec.max_subject_len}).",
            f"Consider trimming the subject to <= {spec.preferred_subject_len} "
            "characters.", ln, "warning")
    desc: str | None = None
    if spec.subject_format == "semantic":
        m = semantic_pattern_for_spec(spec).match(trimmed)
        if not m:
            types = ", ".join(spec.allowed_types or ALLOWED_SEMANTIC_TYPES)
            _add(
                issues, "SUBJECT_FORMAT",
                "Subject must follow Semantic Commit format "
                "'<type>[optional scope]: <description>' with allowed <type>: "
                f"{types}.", spec.remediation_hint, ln)
        else:
            scope, desc = m.group(2), m.group(3).strip()
            if scope is not None and not scope.strip():
                _add(
                    issues, "EMPTY_SCOPE",
                    "Subject scope in '<type>(<scope>): <description>' must "
                    "not be empty.",
                    "Provide a concise scope name or drop the empty '()'.", ln)
    elif spec.subject_format == "bracket":
        m = BRACKET_SUBJECT_PATTERN.match(trimmed)
        if not m:
            _add(
                issues, "SUBJECT_FORMAT",
                f"Subject must follow '[Feature] <Summary>' format for "
                f"{spec.display_name} commits.", spec.remediation_hint, ln)
        else:
            tags = BRACKET_TAG_PATTERN.findall(m.group(1))
            if any(not tag.strip() for tag in tags):
                _add(issues, "EMPTY_BRACKET_TAG",
                     "Subject contains an empty bracket tag '[]'.",
                     "Fill in the subsystem or feature name inside '[...]'.",
                     ln)
            desc = m.group(2).strip()
    else:
        desc = trimmed
    if desc is not None:
        if spec.require_capitalized_description and not _is_cap_start(desc):
            _add(issues, "SUBJECT_CASE",
                 "Subject description must start with a capital letter.",
                 spec.remediation_hint, ln)
        if spec.forbid_trailing_period and desc.endswith("."):
            _add(issues, "SUBJECT_TRAILING_PERIOD",
                 f"Line {ln}: Subject line must not end with a period '.'.",
                 "Remove the trailing period from the subject line.", ln)


def _check_body_and_structure(parts: CommitMessageParts, spec: DialectSpec,
                              fenced: frozenset[int],
                              issues: list[CommitIssue]) -> int:
    raw, start = parts.raw_lines, parts.subject_line
    if start < len(raw) and raw[start].strip():
        _add(
            issues, "MISSING_BLANK_LINE",
            f"Line {start + 1}: Missing blank line separating subject and "
            "body.", "Insert a blank line directly after the subject line.",
            start + 1)
    for idx in range(start, len(raw)):
        ln_no = idx + 1
        if ln_no in fenced:
            continue
        stripped = raw[idx].strip()
        if stripped.startswith("#"):
            _add(
                issues, "COMMENT_LINE",
                f"Line {ln_no}: '#' at line start is a comment marker in Git. "
                "Line will be ignored.",
                "Remove or indent the leading '#' comment line.", ln_no)
        if idx > start and not stripped and not raw[idx - 1].strip():
            _add(issues, "EXTRA_BLANK_LINE",
                 f"Line {ln_no}: Consecutive blank lines are not allowed.",
                 "Collapse consecutive blank lines into one.", ln_no)
    max_body = 0
    for ln_no, line in parts.body_lines:
        if ln_no not in fenced and not _is_line_len_exempt(line):
            max_body = max(max_body, len(line))
            if len(line) > spec.max_line_len:
                _add(
                    issues, "LINE_TOO_LONG",
                    f"Line {ln_no}: Line exceeds {spec.max_line_len} "
                    f"characters ({len(line)} > {spec.max_line_len}).",
                    f"Wrap the line at <= {spec.max_line_len} columns.", ln_no)
        if line.endswith((" ", "\t")):
            _add(issues, "TRAILING_SPACES",
                 f"Line {ln_no}: Line should not end with spaces.",
                 "Strip trailing whitespace from the line.", ln_no)
    for ln_no, line in parts.footer_lines:
        if line.startswith((" ", "\t")):
            _add(issues, "LEADING_SPACES",
                 f"Line {ln_no}: Footer line should not start with spaces.",
                 "Align the trailer flush left.", ln_no)
        if line.endswith((" ", "\t")):
            _add(issues, "TRAILING_SPACES",
                 f"Line {ln_no}: Footer line should not end with spaces.",
                 "Strip trailing whitespace from the footer line.", ln_no)
        if len(line) > spec.max_line_len and "://" not in line:
            _add(
                issues, "LINE_TOO_LONG",
                f"Line {ln_no}: Line exceeds {spec.max_line_len} characters "
                f"({len(line)} > {spec.max_line_len}).",
                f"Shorten or wrap the line to <= {spec.max_line_len} chars.",
                ln_no)
    if spec.require_body and not any(
            ln.strip() and not ORIGINAL_AUTHOR_LINE_PATTERN.match(ln)
            for _, ln in parts.body_lines):
        _add(
            issues, "MISSING_BODY",
            "Commit message is missing an explanatory body paragraph between "
            "the subject and footers (explain what and why).",
            spec.remediation_hint)
    return max_body


def _forbidden_eq_msg(ln_no: int, key_upper: str) -> str:
    if key_upper == "TAG":
        return (f"Line {ln_no}: Commit message contains forbidden trailer "
                "'TAG=' ('Tag=' and 'TAG=' tracking trailers are not allowed).")
    if key_upper in ("CONV", "CONVERSATION"):
        return (f"Line {ln_no}: Commit message contains forbidden trailer "
                f"'{key_upper}=' ('CONV=' and 'CONVERSATION=' tracking "
                "trailers are not allowed).")
    return (f"Line {ln_no}: Commit message contains forbidden trailer "
            f"'{key_upper}=' (agent trailers are not allowed in Gerrit commit "
            "messages).")


def _is_own_paragraph(raw_lines: Sequence[str], idx: int, subject_line: int) -> bool:
    """Returns True when 1-based line `idx` is isolated by blank lines."""
    return (idx > subject_line + 1 and not raw_lines[idx - 2].strip() and
            (idx == len(raw_lines) or not raw_lines[idx].strip()))


def _check_original_author(parts: CommitMessageParts, fenced: frozenset[int],
                           issues: list[CommitIssue]) -> None:
    """Validates optional `ORIGINAL_AUTHOR=<ldap>` attribution lines."""
    first_footer = parts.footer_lines[0][0] if parts.footer_lines else None
    first_trailer = next(
        (i for i, ln in enumerate(parts.raw_lines, start=1)
         if i > parts.subject_line and _is_trailer_line_candidate(i, ln, fenced)
         and _KNOWN_FOOTER_RE.match(ln.strip()) and not _EQ_TRAILER_RE.match(ln)),
        None)
    for idx, line in enumerate(parts.raw_lines, start=1):
        if idx <= parts.subject_line or not _is_trailer_line_candidate(idx, line, fenced):
            continue
        oa_hit = ORIGINAL_AUTHOR_LINE_PATTERN.match(line)
        if not oa_hit:
            continue
        if not oa_hit.group(1).strip():
            _add(issues, "INVALID_ORIGINAL_AUTHOR",
                 f"Line {idx}: 'ORIGINAL_AUTHOR=' must include a non-empty requester LDAP.",
                 "Set 'ORIGINAL_AUTHOR=<ldap>' or remove the line.", idx)
            continue
        misplaced = (
            (first_trailer is not None and idx > first_trailer) or
            (first_footer is not None and idx >= first_footer) or
            not _is_own_paragraph(parts.raw_lines, idx, parts.subject_line))
        if misplaced:
            _add(issues, "MISPLACED_ORIGINAL_AUTHOR",
                 f"Line {idx}: 'ORIGINAL_AUTHOR=' must appear on its own paragraph "
                 "above the bottom Git trailer block, not inside or after it.",
                 "Place 'ORIGINAL_AUTHOR=<ldap>' in its own paragraph above "
                 "the blank line before Bug:/Test:/Change-Id:.", idx)


def _check_trailers_and_codenames(parts: CommitMessageParts, spec: DialectSpec,
                                  fenced: frozenset[int],
                                  issues: list[CommitIssue],
                                  extra_banned_terms: Sequence[str]) -> None:
    _check_original_author(parts, fenced, issues)
    for idx, line in enumerate(parts.raw_lines, start=1):
        if not _is_trailer_line_candidate(idx, line, fenced):
            continue
        eq_hit = _EQ_TRAILER_RE.match(line)
        if eq_hit and eq_hit.group(1).upper() in spec.forbidden_trailers:
            key_u = eq_hit.group(1).upper()
            _add(issues, "FORBIDDEN_TRAILER", _forbidden_eq_msg(idx, key_u),
                 f"Remove the '{key_u}=' line before uploading.", idx)
        colon_hit = _COLON_TRAILER_RE.match(line) if idx > parts.subject_line else None
        if colon_hit and colon_hit.group(1).lower() in spec.forbidden_colon_trailers:
            rk = colon_hit.group(1)
            _add(issues, "FORBIDDEN_COLON_TRAILER",
                 f"Line {idx}: Commit message contains forbidden trailer "
                 f"'{rk}:' (not allowed in {spec.display_name} commits).",
                 f"Remove the '{rk}:' trailer before uploading.", idx)
    footers = [ln for ln_no, ln in parts.footer_lines if ln_no not in fenced]
    if spec.require_bug_footer and not any(BUG_LINE_PATTERN.match(ln) for ln in footers):
        _add(issues, "MISSING_BUG_FOOTER",
             "Commit message is missing required 'Bug: <number>' or 'Bug: N/A' line.",
             "Add a 'Bug: <id>' (or 'Bug: N/A' / 'Bug: None') footer.")
    if spec.require_test_footer and not any(TEST_LINE_PATTERN.match(ln) for ln in footers):
        _add(issues, "MISSING_TEST_FOOTER",
             "Commit message is missing required 'Test: <command>' or 'Test: N/A' line.",
             "Add a 'Test: <command>' (or 'Test: N/A') footer.")
    if spec.check_banned_codenames:
        raw_text = "\n".join(parts.raw_lines)
        for idx in find_banned_codename_lines(raw_text, extra_banned_terms):
            _add(issues, "BANNED_CODENAME",
                 f"Line {idx}: Commit message contains a restricted hardware "
                 "codename (go/xr-banned-word).",
                 "Replace restricted device codenames with generic phrasing "
                 "such as 'target hardware' or 'physical glasses hardware'.", idx)


def _check_change_ids(parts: CommitMessageParts, fenced: frozenset[int],
                      expected_cid: str | None, require_cid: bool,
                      issues: list[CommitIssue]) -> None:
    unfenced = "\n".join(
        line for idx, line in enumerate(parts.raw_lines, start=1)
        if idx > parts.subject_line and idx not in fenced)
    count = len(CHANGE_ID_LINE_PATTERN.findall(unfenced))
    valid_ids = extract_all_change_ids(unfenced)
    if count > 1:
        _add(
            issues, "MULTIPLE_CHANGE_IDS",
            f"Multiple 'Change-Id' lines found in commit message ({count}). "
            "Exactly one Change-Id line is allowed.",
            "Keep a single 'Change-Id: I...' footer matching the CL.")
    if expected_cid and expected_cid != "NONE":
        if count == 0:
            _add(
                issues, "MISSING_CHANGE_ID",
                f"Change-Id line is missing. Expected: 'Change-Id: "
                f"{expected_cid}'.",
                "Restore the original 'Change-Id:' footer before amending.")
        elif count == 1 and not valid_ids:
            _add(
                issues, "INVALID_CHANGE_ID",
                f"Change-Id line format is invalid. Expected: 'Change-Id: "
                f"{expected_cid}'.",
                "Restore the valid 40-hex 'Change-Id: I...' footer.")
        elif count == 1 and valid_ids[0] != expected_cid:
            _add(
                issues, "MODIFIED_CHANGE_ID",
                f"Change-Id must not be modified. Expected: '{expected_cid}', "
                f"but found: '{valid_ids[0]}'.",
                "Preserve the existing Gerrit Change-Id when amending.")
        elif count > 1 and expected_cid not in valid_ids:
            _add(
                issues, "MISSING_ORIGINAL_CHANGE_ID",
                f"Original Change-Id is missing. Expected: 'Change-Id: "
                f"{expected_cid}'.",
                "Restore the original 'Change-Id:' line and remove extras.")
        return
    if count >= 1 and not valid_ids:
        _add(
            issues, "INVALID_CHANGE_ID",
            "Change-Id line format is invalid (expected 'I' plus 40 hex "
            "characters).", "Install the Gerrit commit-msg hook and re-run "
            "`git commit --amend --no-edit`.")
    elif require_cid and count == 0:
        _add(
            issues, "MISSING_CHANGE_ID",
            "The commit message has no 'Change-Id:' footer, so Gerrit cannot "
            "match new patch sets to the CL.",
            "Install the Gerrit commit-msg hook and run "
            "`git commit --amend --no-edit`; never type a Change-Id by hand.")


def audit_commit_message(
        message: str,
        dialect: CommitDialect | DialectSpec | str | None = None,
        *,
        expected_change_id: str | None = None,
        require_change_id: bool = False,
        check_imperative: bool = True,
        extra_banned_terms: Sequence[str] = (),
) -> CommitValidationResult:
    """Validates `message` against `dialect`, returning structured issues."""
    spec = coerce_commit_dialect(dialect)
    if not message or not message.strip():
        return CommitValidationResult(
            spec.dialect, spec, "", 0, 0,
            (CommitIssue("EMPTY_MESSAGE", "error", "Commit message is empty.",
                         spec.remediation_hint, 0),))
    parts = parse_commit_message(message)
    fenced = _fenced_line_numbers(parts.raw_lines, parts.subject_line)
    issues: list[CommitIssue] = []
    _check_subject(parts, spec, issues)
    max_body = _check_body_and_structure(parts, spec, fenced, issues)
    _check_trailers_and_codenames(parts, spec, fenced, issues,
                                  extra_banned_terms)
    _check_change_ids(parts, fenced, expected_change_id, require_change_id,
                      issues)
    if check_imperative:
        lead = non_imperative_lead_word(parts.subject, dialect=spec)
        if lead:
            _add(
                issues, "NON_IMPERATIVE_SUBJECT",
                f"The subject description starts with '{lead}', which reads as "
                "past tense or third person.",
                "Use the imperative mood, as in 'Add stack status' rather than "
                "'Added' or 'Adds'.", parts.subject_line, "warning")
    subj = parts.subject.strip()
    return CommitValidationResult(spec.dialect, spec, subj, len(subj), max_body,
                                  tuple(issues))


__all__ = ["__PURE_ZERO_IO__", "audit_commit_message", "parse_commit_message"]
