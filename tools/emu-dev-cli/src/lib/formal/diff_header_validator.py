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
"""Internal pure zero-I/O unified diff header and binary line validation."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Final

from lib.formal.anchor_primitives import FormalGateError
from lib.formal.diff_path_codec import (
    DEV_NULL_PATH,
    PrefixMode,
    parse_binary_differ_line,
    unquote_git_diff_path,
)

if TYPE_CHECKING:
    from lib.formal.diff_hunk_parser import FileBuilder

__PURE_ZERO_IO__: Final[bool] = True

INDEX_HEADER_RE: Final[re.Pattern[str]] = re.compile(
    r"^index [0-9a-fA-F]+\.\.[0-9a-fA-F]+(?: [0-7]{6})?$", re.ASCII)
MODE_RE: Final[re.Pattern[str]] = re.compile(r"^[0-7]{6}$", re.ASCII)
SIMILARITY_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:similarity|dissimilarity) index (\d{1,3})%$", re.ASCII)


def make_diff_error(
    code: str,
    msg: str,
    fix: str,
    **details: object,
) -> FormalGateError:
    """Constructs a structured `FormalGateError` for diff-parsing failures."""
    return FormalGateError(msg,
                           error_code=code,
                           remediation=fix,
                           details=details or None)


def apply_text_header(cur: FileBuilder, side: str, raw_value: str,
                      line_no: int) -> None:
    """Applies and cross-checks a `--- ` (`old`) or `+++ ` (`new`) header."""
    if cur.is_binary:
        tag = "--- " if side == "old" else "+++ "
        raise make_diff_error(
            "MALFORMED_DIFF_HEADER",
            f"Unexpected text header '{tag}' inside binary diff "
            f"{cur.label()!r} at line {line_no}.",
            "Separate binary and text patches with 'diff --git'.",
        )
    is_old = side == "old"
    mode: PrefixMode = ("none" if cur.is_no_prefix else
                        ("a/" if is_old else "b/"))
    decoded = unquote_git_diff_path(raw_value, strip_prefix=mode)
    tag = "--- " if is_old else "+++ "
    flag = cur.is_new_file if is_old else cur.is_deleted_file
    mode_lbl = "new file mode" if is_old else "deleted file mode"
    if flag and decoded != DEV_NULL_PATH:
        msg = (f"Contradictory '{mode_lbl}' with '{tag}' {decoded!r} at "
               f"line {line_no}.")
        raise make_diff_error("MALFORMED_DIFF_HEADER", msg,
                              f"Use '{tag}/dev/null' with '{mode_lbl}'.")
    if (cur.is_rename or cur.is_copy) and decoded == DEV_NULL_PATH:
        raise make_diff_error(
            "MALFORMED_DIFF_HEADER",
            f"Contradictory rename/copy with '{tag}/dev/null' at line "
            f"{line_no}.",
            "Renamed/copied files must have concrete source/target paths.",
        )
    expected_rc = (
        cur.rename_from if cur.is_rename else cur.copy_from) if is_old else (
            cur.rename_to if cur.is_rename else cur.copy_to)
    if expected_rc is not None and decoded != expected_rc:
        msg = (f"Header '{tag}' path {decoded!r} disagrees with "
               f"rename/copy {expected_rc!r} at line {line_no}.")
        raise make_diff_error("MALFORMED_DIFF_HEADER", msg,
                              f"Ensure rename/copy header matches '{tag}'.")
    git_path = cur.old_path if is_old else cur.new_path
    if (cur.has_git_header and not cur.ambiguous_git_header and
            not (cur.is_rename or cur.is_copy) and decoded != DEV_NULL_PATH and
            git_path is not None and decoded != git_path):
        msg = (f"Header '{tag}' path {decoded!r} disagrees with 'diff --git' "
               f"path {git_path!r} at line {line_no}.")
        raise make_diff_error("MALFORMED_DIFF_HEADER", msg,
                              f"Ensure 'diff --git' matches '{tag}'.")
    opp_flag = cur.is_deleted_file if is_old else cur.is_new_file
    if decoded == DEV_NULL_PATH and opp_flag:
        raise make_diff_error(
            "MALFORMED_DIFF_HEADER",
            f"Conflicting '/dev/null' on '{tag}' at line {line_no}.",
            "At least one side of a file diff must be a real path.",
        )
    if is_old:
        cur.saw_minus_header = True
        if decoded == DEV_NULL_PATH:
            cur.is_new_file = True
            cur.old_path = None
        else:
            cur.old_path = decoded
        return
    cur.saw_plus_header = True
    if decoded == DEV_NULL_PATH:
        cur.is_deleted_file = True
        cur.new_path = None
    else:
        cur.new_path = decoded


def _apply_rename_or_copy(cur: FileBuilder, line: str, line_no: int) -> bool:
    specs = (
        ("rename from ", True, "from"),
        ("rename to ", True, "to"),
        ("copy from ", False, "from"),
        ("copy to ", False, "to"),
    )
    for prefix, is_ren, end_kind in specs:
        if not line.startswith(prefix):
            continue
        decoded = unquote_git_diff_path(
            line[len(prefix):],
            strip_prefix="none",
            allow_dev_null=False,
            strip_trailing_timestamp=False,
        )
        attr = ("rename_from"
                if end_kind == "from" else "rename_to") if is_ren else (
                    "copy_from" if end_kind == "from" else "copy_to")
        if getattr(cur, attr) is not None:
            raise make_diff_error(
                "MALFORMED_DIFF_HEADER",
                f"Duplicate '{prefix.strip()}' header at line {line_no}.",
                f"Emit at most one '{prefix.strip()}' header per file.",
            )
        expected = cur.old_path if end_kind == "from" else cur.new_path
        if (cur.has_git_header and not cur.ambiguous_git_header and
                expected is not None and decoded != expected):
            raise make_diff_error(
                "MALFORMED_DIFF_HEADER",
                f"Header '{prefix.strip()}' path {decoded!r} disagrees with "
                f"'diff --git' path {expected!r} at line {line_no}.",
                "Ensure rename/copy header paths match 'diff --git'.",
            )
        if is_ren:
            cur.is_rename = True
        else:
            cur.is_copy = True
        setattr(cur, attr, decoded)
        if end_kind == "from":
            cur.old_path = decoded
        else:
            cur.new_path = decoded
        return True
    return False


def apply_extended_header(cur: FileBuilder, line: str, line_no: int) -> bool:
    """Applies one extended git diff header; returns True if consumed."""
    for pfx, attr in (("old mode ", "old_mode"), ("new mode ", "new_mode"),
                      ("deleted file mode ", "old_mode"), ("new file mode ",
                                                           "new_mode")):
        if line.startswith(pfx):
            mode = line[len(pfx):].strip()
            if not MODE_RE.match(mode):
                raise make_diff_error(
                    "MALFORMED_DIFF_HEADER",
                    f"Malformed mode at line {line_no}: {line!r}.",
                    "Expected a 6-digit octal file mode.",
                )
            setattr(cur, attr, mode)
            if pfx == "deleted file mode ":
                cur.is_deleted_file = True
            elif pfx == "new file mode ":
                cur.is_new_file = True
            return True
    if _apply_rename_or_copy(cur, line, line_no):
        return True
    sim_m = SIMILARITY_RE.match(line)
    if sim_m:
        sim = int(sim_m.group(1))
        if sim > 100:
            raise make_diff_error(
                "MALFORMED_DIFF_HEADER",
                f"Similarity index {sim}% out of 0..100 at line {line_no}.",
                "Expected similarity index between 0% and 100%.",
            )
        if line.startswith("similarity "):
            cur.similarity = sim
        return True
    if line.startswith("index "):
        if not INDEX_HEADER_RE.match(line):
            raise make_diff_error(
                "MALFORMED_DIFF_HEADER",
                f"Malformed git index header at line {line_no}: {line!r}.",
                "Generate a 2-way diff (`index <oid>..<oid>`).",
            )
        return True
    if line == "GIT binary patch":
        cur.is_binary = True
        cur.in_git_binary_patch = True
        return True
    pair = parse_binary_differ_line(line, no_prefix=cur.is_no_prefix)
    if pair is None:
        return False
    old_b, new_b = pair
    if cur.is_new_file and old_b is not None:
        raise make_diff_error(
            "MALFORMED_DIFF_HEADER",
            f"Binary header contradicts 'new file mode': {line!r}.",
            "Added binary files must use '/dev/null' as old path.",
        )
    if cur.is_deleted_file and new_b is not None:
        raise make_diff_error(
            "MALFORMED_DIFF_HEADER",
            f"Binary header contradicts 'deleted file mode': {line!r}.",
            "Deleted binary files must use '/dev/null' as new path.",
        )
    check_git = cur.has_git_header and not cur.ambiguous_git_header
    if (check_git and old_b is not None and cur.old_path is not None and
            old_b != cur.old_path):
        raise make_diff_error(
            "MALFORMED_DIFF_HEADER",
            f"Binary old path {old_b!r} disagrees with {cur.old_path!r}.",
            "Ensure binary marker paths match 'diff --git'.",
        )
    if (check_git and new_b is not None and cur.new_path is not None and
            new_b != cur.new_path):
        raise make_diff_error(
            "MALFORMED_DIFF_HEADER",
            f"Binary new path {new_b!r} disagrees with {cur.new_path!r}.",
            "Ensure binary marker paths match 'diff --git'.",
        )
    cur.is_binary = True
    cur.old_path, cur.new_path = old_b, new_b
    cur.is_new_file = old_b is None
    cur.is_deleted_file = new_b is None
    return True


__all__ = [
    "apply_extended_header",
    "apply_text_header",
    "make_diff_error",
]
