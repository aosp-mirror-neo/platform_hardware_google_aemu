#!/usr/bin/env python3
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

"""Gerrit Commit Message Formatter and Linter.

Implements the Gerrit format protocol for commit messages, providing parsing,
validation, lint error detection, and formatting.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import os
import re
from typing import List, Optional

from lib.commit_dialect_inputs import resolve_dialect_input
from lib.commit_dialects import (
    CommitDialect,
    DEFAULT_COMMIT_DIALECT,
    DIALECT_SPECS,
    DialectSpec,
)


class ErrorType(str, Enum):
    SUBJECT_TOO_LONG = "SUBJECT_TOO_LONG"
    LINE_TOO_LONG = "LINE_TOO_LONG"
    MISSING_BLANK_LINE = "MISSING_BLANK_LINE"
    EXTRA_BLANK_LINE = "EXTRA_BLANK_LINE"
    INVALID_INDENTATION = "INVALID_INDENTATION"
    TRAILING_SPACES = "TRAILING_SPACES"
    COMMENT_LINE = "COMMENT_LINE"
    LEADING_SPACES = "LEADING_SPACES"


@dataclass
class FormattingError:
    type: ErrorType
    message: str
    line: Optional[int] = None


@dataclass
class CommitMessage:
    subject: str = ""
    body: List[str] = field(default_factory=list)
    footer: List[str] = field(default_factory=list)
    has_trailing_blank_line: bool = False


_DEFAULT_SPEC: DialectSpec = DIALECT_SPECS[DEFAULT_COMMIT_DIALECT]
MAX_SUBJECT_LENGTH: int = _DEFAULT_SPEC.max_subject_len
MAX_LINE_LENGTH: int = _DEFAULT_SPEC.max_line_len
INDENTATION_THRESHOLD: int = 4
BULLET_POINT_REGEX: re.Pattern = re.compile(r"^\s*[-+*#]\s")
FOOTER_REGEX: re.Pattern = re.compile(r"^(BREAKING CHANGE|[\w-]+)(?::[ \t]+|=)(.*)$")


def port_footers_from_body(message: CommitMessage) -> CommitMessage:
    """Moves trailing footer-shaped lines from `message.body` to `footer`.

    Note: Does not support multi-line footers.
    """
    footers_to_port_over: List[str] = []
    for i in range(len(message.body) - 1, -1, -1):
        line = message.body[i]
        match = FOOTER_REGEX.match(line)
        # If it's a footer line or an empty blank line, then we remove it from the body
        if match or line.strip() == "":
            if line.strip() != "":
                footers_to_port_over.append(line)
            message.body.pop()
        else:
            break

    if footers_to_port_over:
        footers_to_port_over.reverse()
        message.footer = footers_to_port_over + message.footer

    return message


def format_subject(subject: str) -> str:
    """Formats the commit subject line by stripping whitespace."""
    return subject.strip()


def is_untouched_line(line: str, previous_was_empty: bool) -> bool:
    """Returns true if the line will not be modified by the formatter.

    For example, quotes, bullet points, and indented lines are untouched.
    """
    return bool(
        line.lstrip().startswith("> ")
        or (
            len(line) >= INDENTATION_THRESHOLD
            and line[:INDENTATION_THRESHOLD].strip() == ""
        )
        or BULLET_POINT_REGEX.search(line)
        or (
            not previous_was_empty
            and len(line.lstrip()) > 0
            and line != line.lstrip()
        )
    )


def split_paragraph(paragraph: str, max_line_length: int = MAX_LINE_LENGTH) -> List[str]:
    """Splits a single-line paragraph into wrapped lines of at most `max_line_length`."""
    words = re.split(r"\s+", paragraph.strip())
    if not words or words == [""]:
        return []

    lines: List[str] = []
    current_line = ""

    for word in words:
        if len(word) > max_line_length:
            if current_line:
                lines.append(current_line)
                current_line = ""
            lines.append(word)
        elif current_line and len(current_line) + len(word) + 1 > max_line_length:
            lines.append(current_line)
            current_line = word
        else:
            current_line += (" " if current_line else "") + word

    if current_line:
        lines.append(current_line)

    return lines


def remove_consecutive_blank_lines(lines: List[str]) -> List[str]:
    """Removes consecutive blank lines as well as leading and trailing blank lines."""
    filtered_lines: List[str] = []
    previous_line_blank = False

    for line in lines:
        is_blank = line.strip() == ""
        if not is_blank or not previous_line_blank:
            filtered_lines.append(line)
        previous_line_blank = is_blank

    # Remove leading and trailing blank lines
    while filtered_lines and filtered_lines[0].strip() == "":
        filtered_lines.pop(0)
    while filtered_lines and filtered_lines[-1].strip() == "":
        filtered_lines.pop()

    return filtered_lines


def format_body(body: List[str], max_line_length: int = MAX_LINE_LENGTH) -> List[str]:
    """Formats the commit body, wrapping regular paragraphs and preserving code/quotes/lists."""
    in_code_block = False
    paragraph_lines: List[str] = []
    formatted_body: List[str] = []
    previous_was_bullet_point = False
    previous_was_empty = True  # Track if previous line was empty

    for line in body:
        if line.strip().startswith("```"):
            in_code_block = not in_code_block
            formatted_body.append(line.rstrip())
            previous_was_empty = False
            continue

        if in_code_block or is_untouched_line(line, previous_was_empty):
            if not in_code_block:
                previous_was_bullet_point = bool(BULLET_POINT_REGEX.search(line))
            if paragraph_lines:
                formatted_body.extend(split_paragraph(" ".join(paragraph_lines), max_line_length))
                paragraph_lines = []
            formatted_body.append(line.rstrip())
            previous_was_empty = False
            continue

        if previous_was_bullet_point and line.startswith("  "):
            formatted_body.append(line.rstrip())
            previous_was_empty = False
            continue

        if line.strip() == "":
            if paragraph_lines:
                formatted_body.extend(split_paragraph(" ".join(paragraph_lines), max_line_length))
                paragraph_lines = []
            formatted_body.append("")
            previous_was_bullet_point = False
            previous_was_empty = True
        else:
            paragraph_lines.append(line.strip())
            previous_was_empty = False

    if paragraph_lines:
        formatted_body.extend(split_paragraph(" ".join(paragraph_lines), max_line_length))

    return remove_consecutive_blank_lines(formatted_body)


def format_footer(footer: List[str]) -> List[str]:
    """Formats the commit footer lines."""
    formatted_footer = [line.strip() for line in footer]
    return remove_consecutive_blank_lines(formatted_footer)


def format_commit_message(
    message: CommitMessage,
    *,
    dialect: CommitDialect | DialectSpec | str | None = None,
    repo_root: os.PathLike[str] | str | None = None,
    project_name: Optional[str] = None,
    rel_path: Optional[str] = None,
) -> CommitMessage:
    """Formats a CommitMessage object according to the resolved dialect."""
    spec, _ = resolve_dialect_input(
        dialect,
        repo_root=repo_root,
        project_name=project_name,
        rel_path=rel_path,
    )
    msg_copy = port_footers_from_body(
        CommitMessage(
            subject=message.subject,
            body=list(message.body),
            footer=list(message.footer),
            has_trailing_blank_line=message.has_trailing_blank_line,
        )
    )
    return CommitMessage(
        subject=format_subject(message.subject),
        body=format_body(msg_copy.body, max_line_length=spec.max_line_len),
        footer=format_footer(msg_copy.footer),
        has_trailing_blank_line=msg_copy.has_trailing_blank_line,
    )


def find_start_of_paragraph(lines: List[str], last_line_in_paragraph: int) -> int:
    """Finds the start index of the paragraph ending at last_line_in_paragraph."""
    for i in range(last_line_in_paragraph, -1, -1):
        if lines[i].strip() == "":
            return i + 1
    # On line 0 is subject
    return 1


def first_non_empty_line_index(lines: List[str], index: int, direction: int) -> int:
    """Returns the index of the first non-empty line in the given direction (1 or -1)."""
    while 0 <= index < len(lines) and lines[index].strip() == "":
        index += direction
    return index


def parse_commit_message_string(message_string: str) -> CommitMessage:
    """Parses a raw commit message string into structured CommitMessage."""
    lines = message_string.split("\n")
    # Remove leading blank lines
    while lines and lines[0].strip() == "":
        lines.pop(0)

    subject = ""
    body: List[str] = []
    footer: List[str] = []
    has_trailing_blank_line = False

    if len(lines) == 0:
        return CommitMessage(subject, body, footer, has_trailing_blank_line)

    if len(lines) == 1:
        subject = lines[0]
        return CommitMessage(subject, body, footer, has_trailing_blank_line)

    subject = lines[0]  # Subject is always the first line
    has_trailing_blank_line = len(lines) > 0 and lines[-1].strip() == ""

    last_line = len(lines) - 2 if has_trailing_blank_line else len(lines) - 1
    footer_start_index = find_start_of_paragraph(lines, last_line)

    footer = list(lines[footer_start_index:])
    if has_trailing_blank_line and footer:
        footer.pop()

    # Extract body lines, removing all leading/trailing blank lines
    start_body = first_non_empty_line_index(lines, 1, 1)
    end_body = first_non_empty_line_index(lines, footer_start_index - 1, -1)
    if start_body <= end_body and start_body < len(lines) and end_body >= 0:
        body = list(lines[start_body : end_body + 1])
    else:
        body = []

    # Check if footer contains any lines in the format "key: value"
    # If not, move footer lines to body and make footer empty
    has_formatted_footer_line = any(bool(FOOTER_REGEX.search(line.strip())) for line in footer)
    if not has_formatted_footer_line and footer:
        if body:
            body.append("")
        body.extend(footer)
        footer = []

    return CommitMessage(
        subject=subject,
        body=body,
        footer=footer,
        has_trailing_blank_line=has_trailing_blank_line,
    )


def format_commit_message_to_string(message: CommitMessage) -> str:
    """Serializes a CommitMessage back into a standard formatted string."""
    result = message.subject
    if message.body:
        result += "\n\n" + "\n".join(message.body)
    if message.footer:
        result += "\n\n" + "\n".join(message.footer)
    if message.has_trailing_blank_line:
        result += "\n"
    return result


def format_commit_message_string(
    message_string: str,
    *,
    dialect: CommitDialect | DialectSpec | str | None = None,
    repo_root: os.PathLike[str] | str | None = None,
    project_name: Optional[str] = None,
    rel_path: Optional[str] = None,
) -> str:
    """Parses and formats a commit message string according to the dialect."""
    formatted = format_commit_message(
        parse_commit_message_string(message_string),
        dialect=dialect,
        repo_root=repo_root,
        project_name=project_name,
        rel_path=rel_path,
    )
    return format_commit_message_to_string(formatted)


def _check_section_lines(
    section_lines: List[str],
    start_line: int,
    max_line_len: int,
    in_code_block: bool,
    *,
    check_leading: bool,
) -> tuple[List[FormattingError], bool]:
    """Collects formatting errors for body/footer lines; returns `(errors, fence)`."""
    found: List[FormattingError] = []
    for offset, line in enumerate(section_lines):
        ln_no = start_line + offset
        if line.strip().startswith("```"):
            in_code_block = not in_code_block
        if (
            not in_code_block
            and not is_untouched_line(line, False)
            and len(line) > max_line_len
            and "://" not in line
        ):
            found.append(
                FormattingError(ErrorType.LINE_TOO_LONG,
                                f"Line exceeds {max_line_len} characters",
                                ln_no))
        if line.endswith(" "):
            found.append(
                FormattingError(ErrorType.TRAILING_SPACES,
                                "Line should not end with spaces", ln_no))
        if check_leading and line.startswith(" "):
            found.append(
                FormattingError(ErrorType.LEADING_SPACES,
                                "Line should not start with spaces", ln_no))
    return found, in_code_block


def detect_formatting_errors(
    message: CommitMessage,
    message_string: str,
    *,
    dialect: CommitDialect | DialectSpec | str | None = None,
    repo_root: os.PathLike[str] | str | None = None,
    project_name: Optional[str] = None,
    rel_path: Optional[str] = None,
) -> List[FormattingError]:
    """Detects formatting errors in a CommitMessage for the resolved dialect."""
    spec, _ = resolve_dialect_input(
        dialect,
        repo_root=repo_root,
        project_name=project_name,
        rel_path=rel_path,
    )
    errors: List[FormattingError] = []

    def add(kind: ErrorType, msg: str, line_no: int) -> None:
        errors.append(FormattingError(kind, msg, line_no))

    if len(message.subject) > spec.max_subject_len:
        add(ErrorType.SUBJECT_TOO_LONG,
            f"Subject exceeds {spec.max_subject_len} characters", 1)
    if message.subject.startswith(" "):
        add(ErrorType.LEADING_SPACES, "Subject should not start with spaces", 1)
    if message.subject.endswith(" "):
        add(ErrorType.TRAILING_SPACES, "Subject should not end with spaces", 1)
    lines = message_string.split("\n")
    for i, line in enumerate(lines):
        if line.strip().startswith("#"):
            add(ErrorType.COMMENT_LINE,
                "'#' at line start is a comment marker in Git. "
                "Line will be ignored", i + 1)
        if i > 0 and not line.strip() and not lines[i - 1].strip():
            add(ErrorType.EXTRA_BLANK_LINE,
                "Consecutive blank lines are not allowed", i + 1)
    body_errors, fence = _check_section_lines(
        message.body, 3, spec.max_line_len, False, check_leading=False
    )
    errors.extend(body_errors)
    footer_errors, _ = _check_section_lines(
        message.footer,
        len(message.body) + 4,
        spec.max_line_len,
        fence,
        check_leading=True,
    )
    errors.extend(footer_errors)
    return errors


def detect_formatting_errors_in_string(
    message_string: str,
    *,
    dialect: CommitDialect | DialectSpec | str | None = None,
    repo_root: os.PathLike[str] | str | None = None,
    project_name: Optional[str] = None,
    rel_path: Optional[str] = None,
) -> List[FormattingError]:
    """Detects formatting errors in a raw commit message string for the dialect."""
    return detect_formatting_errors(
        parse_commit_message_string(message_string),
        message_string,
        dialect=dialect,
        repo_root=repo_root,
        project_name=project_name,
        rel_path=rel_path,
    )
