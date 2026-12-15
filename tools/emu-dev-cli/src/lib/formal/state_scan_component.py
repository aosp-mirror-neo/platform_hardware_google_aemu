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
"""Pure zero-I/O parser for Markdown `Component` cell path anchor lists."""

from __future__ import annotations

import re
from typing import Final

from lib.formal.state_scan_primitives import (
    has_unsafe_posix_path_chars,
    normalize_strict_posix_path,
)
from lib.formal.state_scan_results import StateScanViolation
from lib.formal.state_scan_types import StateScanAnchorRef

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "lib.formal.gate_v2_coordinator",
    "lib.formal.receipt_schema",
    "lib.formal.receipt_store",
    "lib.formal.state_surface",
    "lib.formal.upload_gate",
)

_LINE_SPEC_RE: Final[re.Pattern[str]] = re.compile(
    r"^L?(?P<start>\d+)(?:-L?(?P<end>\d+))?$")


def _viol(
    code: str,
    message: str,
    remediation: str,
    *,
    file_path: str = "",
    package_id: str = "",
    entry_id: str = "",
    line: int | None = None,
) -> StateScanViolation:
    return StateScanViolation(
        code=code,
        message=message,
        remediation=remediation,
        file_path=file_path,
        package_id=package_id,
        entry_id=entry_id,
        line=line,
    )


def _parse_single_token(
    token: str,
    *,
    line: int | None,
    package_id: str,
    entry_id: str,
) -> tuple[StateScanAnchorRef | None, StateScanViolation | None]:
    raw = token.strip()
    if not raw:
        return None, _viol(
            "MISSING_COMPONENT_PATH",
            "Empty backticked path token inside Component cell.",
            "Replace empty backticks with a relative file path.",
            package_id=package_id,
            entry_id=entry_id,
            line=line,
        )
    if has_unsafe_posix_path_chars(raw):
        return None, _viol(
            "PATH_TRAVERSAL_IN_COMPONENT",
            f"Invalid Component path {raw!r}: expected relative POSIX path.",
            "Use a repo-relative path like `pkg/file.py:42`.",
            file_path=raw,
            package_id=package_id,
            entry_id=entry_id,
            line=line,
        )
    start_line: int | None = None
    end_line: int | None = None
    path_part = raw
    if "#" in raw:
        path_part, spec = raw.split("#", 1)
        if ":" in path_part:
            return None, _viol(
                "INVALID_LINE_RANGE",
                f"Ambiguous anchor {raw!r}: cannot mix ':' and '#L' specs.",
                "Use either `:line` or `#Lline` on the Component path.",
                file_path=raw,
                package_id=package_id,
                entry_id=entry_id,
                line=line,
            )
        sm = _LINE_SPEC_RE.match(spec.strip())
        if not path_part or not sm:
            return None, _viol(
                "INVALID_LINE_RANGE",
                f"Invalid line anchor {raw!r}: expected #L<line> or "
                "#L<start>-L<end>.",
                "Fix the line suffix on the Component path.",
                file_path=raw,
                package_id=package_id,
                entry_id=entry_id,
                line=line,
            )
        start_line = int(sm.group("start"))
        end_line = int(sm.group("end") or start_line)
    elif ":" in raw:
        path_part, spec = raw.split(":", 1)
        sm = _LINE_SPEC_RE.match(spec.strip())
        if not path_part or not sm:
            return None, _viol(
                "INVALID_LINE_RANGE",
                f"Invalid line anchor {raw!r}: expected :line or :start-end.",
                "Fix the line suffix on the Component path.",
                file_path=raw,
                package_id=package_id,
                entry_id=entry_id,
                line=line,
            )
        start_line = int(sm.group("start"))
        end_line = int(sm.group("end") or start_line)
    if start_line is not None and end_line is not None:
        if start_line < 1 or end_line < start_line:
            return None, _viol(
                "INVALID_LINE_RANGE",
                f"Invalid line span [{start_line}, {end_line}] in {raw!r}.",
                "Use 1-based inclusive bounds with end >= start.",
                file_path=path_part,
                package_id=package_id,
                entry_id=entry_id,
                line=line,
            )
    if path_part.endswith("/"):
        return None, _viol(
            "PATH_TRAVERSAL_IN_COMPONENT",
            f"Component path {raw!r} refers to a directory.",
            "Specify a regular file path, not a directory.",
            file_path=raw,
            package_id=package_id,
            entry_id=entry_id,
            line=line,
        )
    try:
        norm = normalize_strict_posix_path(path_part, label="component_path")
    except ValueError as exc:
        return None, _viol(
            "PATH_TRAVERSAL_IN_COMPONENT",
            f"Unsafe Component path {raw!r}: {exc}",
            "Use a normalized repo-relative path without '..'.",
            file_path=raw,
            package_id=package_id,
            entry_id=entry_id,
            line=line,
        )
    return StateScanAnchorRef(
        file_path=norm,
        start_line=start_line,
        end_line=end_line,
    ), None


def parse_component_cell(
    cell: str,
    *,
    line: int | None = None,
    package_id: str = "",
    entry_id: str = "",
) -> tuple[tuple[StateScanAnchorRef, ...], tuple[StateScanViolation, ...]]:
    """Parses comma-separated backticked relative paths in a `Component` cell."""
    text = cell.strip()
    if not text:
        return (), (_viol(
            "MISSING_COMPONENT_PATH",
            "Component cell is empty.",
            "Provide one or more backticked relative paths.",
            package_id=package_id,
            entry_id=entry_id,
            line=line,
        ),)
    tokens: list[str] = []
    separators: list[str] = []
    leading = ""
    trailing = ""
    idx = 0
    length = len(text)
    while idx < length:
        if text[idx] == "`":
            end = text.find("`", idx + 1)
            if end == -1:
                return (), (_viol(
                    "MISSING_COMPONENT_PATH",
                    f"Unclosed backtick span in Component cell {text!r}.",
                    "Close every backticked path span cleanly.",
                    package_id=package_id,
                    entry_id=entry_id,
                    line=line,
                ),)
            tokens.append(text[idx + 1:end])
            idx = end + 1
            if idx < length and text[idx] == "`":
                separators.append("")
        else:
            nxt = text.find("`", idx)
            chunk = text[idx:] if nxt == -1 else text[idx:nxt]
            if not tokens:
                leading += chunk
            elif nxt == -1:
                trailing += chunk
            else:
                separators.append(chunk)
            idx = length if nxt == -1 else nxt
    violations: list[StateScanViolation] = []
    if not tokens:
        violations.append(
            _viol(
                "MISSING_COMPONENT_PATH",
                f"No backticked path found in Component cell {text!r}.",
                "Wrap relative file path(s) in backticks.",
                package_id=package_id,
                entry_id=entry_id,
                line=line,
            ))
        return (), tuple(violations)
    if leading.strip() or trailing.strip():
        edge = (leading + trailing).strip()
        violations.append(
            _viol(
                "MISSING_COMPONENT_PATH",
                f"Stray un-backticked text {edge!r} outside Component spans.",
                "List only comma-separated backticked relative paths.",
                package_id=package_id,
                entry_id=entry_id,
                line=line,
            ))
    bad_sep = next((sep for sep in separators if sep.strip() != ","), None)
    if bad_sep is not None:
        msg = (f"Invalid separator {bad_sep!r} between Component paths."
               if bad_sep.strip() else
               "Separate consecutive backticked Component paths with commas.")
        violations.append(
            _viol(
                "MISSING_COMPONENT_PATH",
                msg,
                "Place ', ' between consecutive backticked paths.",
                package_id=package_id,
                entry_id=entry_id,
                line=line,
            ))
    refs: list[StateScanAnchorRef] = []
    seen_keys: set[tuple[str, str, int | None, int | None, str]] = set()
    for tok in tokens:
        ref, err = _parse_single_token(
            tok,
            line=line,
            package_id=package_id,
            entry_id=entry_id,
        )
        if err is not None:
            violations.append(err)
            continue
        assert ref is not None
        if ref.identity_key in seen_keys:
            violations.append(
                _viol(
                    "DUPLICATE_COMPONENT_ANCHOR",
                    f"Duplicate anchor {ref.format_ref()!r} in Component cell.",
                    "Remove the duplicate Component reference.",
                    file_path=ref.file_path,
                    package_id=package_id,
                    entry_id=entry_id,
                    line=line,
                ))
            continue
        seen_keys.add(ref.identity_key)
        refs.append(ref)
    return tuple(refs), tuple(violations)


__all__ = ["parse_component_cell"]
