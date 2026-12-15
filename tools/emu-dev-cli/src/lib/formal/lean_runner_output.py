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
"""Pure zero-I/O parser splitting `_OracleHarness.lean` stdout and stderr."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import re
from types import MappingProxyType
from typing import Final, TypeVar

from core.errors import FormalGateError
from lib.formal.lean_runner_types import (
    MAX_DIAGNOSTIC_CHARS,
    MAX_DIAGNOSTIC_LINES,
    SPEC_CANDIDATE_MODULE,
    freeze_attr,
)
from lib.formal.lean_syntax_oracle import (
    DECL_MOD_PREFIX_PATTERN,
    LeanPrintDecl,
    parse_print_declaration,
    strip_guillemets,
)

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)

_DIAG_HEADER_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:(?:[A-Za-z]:)?[^\r\n:]+:\d+:\d+:\s*)?"
    r"(?P<level>error|warning|info)(?:\([^)]*\))?:\s*(?P<rest>.*)$")
_DECL_START_RE: Final[re.Pattern[str]] = re.compile(
    rf"^(?:{DECL_MOD_PREFIX_PATTERN})"
    r"(?:theorem|def|abbrev|opaque|axiom|constant|inductive|structure|"
    r"instance|lemma)\s+[A-Za-z_«]")
_AXIOM_NONE_RE: Final[re.Pattern[str]] = re.compile(
    r"^'[^\n]+?'\s+does\s+not\s+depend\s+on\s+any\s+axioms\.?\s*$")
_AXIOM_LIST_RE: Final[re.Pattern[str]] = re.compile(
    r"^'[^\n]+?'\s+depends\s+on\s+axioms:\s*\[.*$")


@dataclass(frozen=True)
class ParsedHarnessOutput:
    """Deep-frozen parsed `_OracleHarness.lean` stdout and stderr buckets."""

    print_outputs: Mapping[str, str]
    parsed_decls: Mapping[str, LeanPrintDecl]
    axioms_stdout: str
    error_lines: tuple[str, ...]
    warning_lines: tuple[str, ...]
    unparsed_lines: tuple[str, ...]

    def __post_init__(self) -> None:
        p_map = {str(k): str(v) for k, v in self.print_outputs.items()}
        freeze_attr(self, "print_outputs", MappingProxyType(p_map))
        freeze_attr(self, "parsed_decls",
                    MappingProxyType(dict(self.parsed_decls)))
        freeze_attr(self, "error_lines", tuple(self.error_lines))
        freeze_attr(self, "warning_lines", tuple(self.warning_lines))
        freeze_attr(self, "unparsed_lines", tuple(self.unparsed_lines))


def strip_root_prefix(name: str) -> str:
    """Strips guillemets and leading `_root_.` prefix from a Lean name."""
    clean = strip_guillemets(name).strip()
    return clean[7:] if clean.startswith("_root_.") else clean


_V = TypeVar("_V")


def resolve_named_entry(
    mapping: Mapping[str, _V],
    name: str,
) -> tuple[str, _V] | None:
    """Looks up exact, `_root_.`-stripped, or `SpecCandidate.`-qualified key."""
    if name in mapping:
        return name, mapping[name]
    clean = strip_root_prefix(name)
    if clean in mapping:
        return clean, mapping[clean]
    prefixed = f"{SPEC_CANDIDATE_MODULE}.{clean}"
    if prefixed in mapping:
        return prefixed, mapping[prefixed]
    for k, v in mapping.items():
        if strip_root_prefix(k) == clean:
            return k, v
    return None


def extract_lean_diagnostics(
    stdout: str,
    stderr: str,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Extracts `(error_lines, warning_lines)` from Lean stdout/stderr."""
    errs: list[str] = []
    warns: list[str] = []
    for stream in (stderr, stdout):
        for raw in stream.splitlines():
            s = raw.strip()
            if not s:
                continue
            m = _DIAG_HEADER_RE.match(s)
            if m is None:
                continue
            lvl = m.group("level").lower()
            if lvl == "error":
                errs.append(s)
            elif lvl == "warning":
                warns.append(s)
    return tuple(dict.fromkeys(errs)), tuple(dict.fromkeys(warns))


def format_diagnostic_preview(
    error_lines: Sequence[str],
    stdout: str,
    stderr: str,
) -> str:
    """Builds a bounded human-readable preview of failing Lean diagnostics."""
    if error_lines:
        body = " | ".join(line.strip() for line in error_lines[:3])
    else:
        src = stderr if stderr.strip() else stdout
        lines = [ln.strip() for ln in src.splitlines() if ln.strip()]
        body = " | ".join(lines[:3]) if lines else ""
    if len(body) > MAX_DIAGNOSTIC_CHARS:
        return body[:MAX_DIAGNOSTIC_CHARS - 3] + "..."
    return body


def clip_diagnostic_text(text: str) -> str:
    """Bounds stdout/stderr previews stored in `FormalGateError.details`."""
    cleaned = text.strip()
    if len(cleaned) <= MAX_DIAGNOSTIC_CHARS:
        return cleaned
    return cleaned[:MAX_DIAGNOSTIC_CHARS - 3] + "..."


_AXIOM_LIST_OPEN_RE: Final[re.Pattern[str]] = re.compile(
    r"depends\s+on\s+axioms:\s*\[")


def _axiom_list_closes_on_line(line: str) -> bool:
    """Checks for a closing `]` strictly after `'depends on axioms: ['`."""
    match = _AXIOM_LIST_OPEN_RE.search(line)
    return match is not None and "]" in line[match.end():]


def _register_print_block(
    block: str,
    print_map: dict[str, str],
    decl_map: dict[str, LeanPrintDecl],
    unparsed: list[str],
) -> None:
    text = block.strip()
    try:
        decl = parse_print_declaration(text)
    except ValueError:
        unparsed.append(text.splitlines()[0][:120])
        return
    prev = print_map.get(decl.name)
    if prev is not None and " ".join(prev.split()) != " ".join(text.split()):
        raise FormalGateError(
            f"Conflicting duplicate `#print` output emitted for "
            f"`{decl.name}`.",
            remediation="Ensure each declaration is printed unambiguously "
            "without duplicate conflicting output.",
            details={"declaration": decl.name})
    print_map[decl.name] = text
    decl_map[decl.name] = decl


@dataclass
class _HarnessParseState:
    """Mutable line-by-line accumulator for `_OracleHarness.lean` stdout."""

    print_map: dict[str, str] = field(default_factory=dict)
    decl_map: dict[str, LeanPrintDecl] = field(default_factory=dict)
    axiom_blocks: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    unparsed: list[str] = field(default_factory=list)
    mode: str = "none"
    buf: list[str] = field(default_factory=list)

    def flush(self) -> None:
        chunk = "\n".join(self.buf).strip()
        self.buf.clear()
        prev_mode = self.mode
        self.mode = "none"
        if not chunk:
            return
        if prev_mode == "print":
            _register_print_block(chunk, self.print_map, self.decl_map,
                                  self.unparsed)
            return
        if prev_mode == "axioms":
            self.axiom_blocks.append(chunk)
            return
        if prev_mode == "error":
            self.errors.append(chunk.splitlines()[0])
            return
        if prev_mode == "warning":
            self.warnings.append(chunk.splitlines()[0])

    def _start_axioms(self, line: str) -> None:
        self.mode = "axioms"
        self.buf.append(line)
        if _axiom_list_closes_on_line(line):
            self.flush()

    def _handle_diag_header(self, dm: re.Match[str],
                            stripped: str) -> str | None:
        level = dm.group("level").lower()
        rest = dm.group("rest").strip()
        self.flush()
        if level != "info":
            self.mode = level
            self.buf.append(stripped)
            return None
        return rest or None

    def _handle_axioms_mode(self, raw: str, stripped: str,
                            is_col0: bool) -> bool:
        starts_new = (
            is_col0 and
            (_DECL_START_RE.match(stripped) or _AXIOM_NONE_RE.match(stripped)
             or _AXIOM_LIST_RE.match(stripped)))
        if starts_new:
            self.flush()
            return False
        self.buf.append(raw)
        if "]" in stripped:
            self.flush()
        return True

    def _dispatch_col0(self, raw: str, stripped: str) -> bool:
        if _AXIOM_NONE_RE.match(stripped):
            self.flush()
            self.axiom_blocks.append(stripped)
            return True
        if _AXIOM_LIST_RE.match(stripped):
            self.flush()
            self._start_axioms(stripped)
            return True
        if _DECL_START_RE.match(stripped):
            self.flush()
            self.mode = "print"
            self.buf.append(raw)
            return True
        return False

    def _handle_other_line(self, raw: str, stripped: str,
                           lstripped: str) -> None:
        if self.mode in ("print", "error", "warning"):
            self.buf.append(raw)
        elif _AXIOM_NONE_RE.match(lstripped):
            self.axiom_blocks.append(lstripped)
        elif _AXIOM_LIST_RE.match(lstripped):
            self._start_axioms(lstripped)
        else:
            self.unparsed.append(stripped[:160])

    def feed_line(self, raw: str) -> None:
        lstripped, stripped = raw.lstrip(), raw.strip()
        if not stripped:
            self._handle_blank_line()
            return
        is_col0 = not raw[0].isspace()
        if is_col0 and (dm := _DIAG_HEADER_RE.match(stripped)) is not None:
            rest = self._handle_diag_header(dm, stripped)
            if rest is None:
                return
            raw = stripped = lstripped = rest
        if self.mode == "axioms" and self._handle_axioms_mode(
                raw, stripped, is_col0):
            return
        if is_col0 and self._dispatch_col0(raw, stripped):
            return
        self._handle_other_line(raw, stripped, lstripped)

    def _handle_blank_line(self) -> None:
        if self.mode == "axioms" and self.buf:
            self.buf.append("")
        elif self.mode == "print" and self.buf:
            self.flush()


def parse_harness_stdout(stdout: str, stderr: str = "") -> ParsedHarnessOutput:
    """Splits `_OracleHarness.lean` stdout into `#print` and axiom buckets."""
    state = _HarnessParseState()
    for raw in stdout.splitlines():
        state.feed_line(raw)
    state.flush()
    se_errs, se_warns = extract_lean_diagnostics("", stderr)
    state.errors.extend(e for e in se_errs if e not in state.errors)
    state.warnings.extend(w for w in se_warns if w not in state.warnings)
    if stderr.strip() and not se_errs and not se_warns:
        state.errors.extend(
            ln.strip()[:160] for ln in stderr.splitlines() if ln.strip())
    return ParsedHarnessOutput(
        print_outputs=state.print_map,
        parsed_decls=state.decl_map,
        axioms_stdout="\n".join(state.axiom_blocks),
        error_lines=tuple(state.errors[:MAX_DIAGNOSTIC_LINES]),
        warning_lines=tuple(state.warnings[:MAX_DIAGNOSTIC_LINES]),
        unparsed_lines=tuple(state.unparsed[:MAX_DIAGNOSTIC_LINES]),
    )
