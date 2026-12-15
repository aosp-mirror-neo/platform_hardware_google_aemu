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

"""LCOV tracefile parsing, path normalization, and per-file detail helpers."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
import re
from typing import Any

EXTERNAL_GOLDFISH_PREFIX = "external/goldfish+/"
EXTERNAL_GFXSTREAM_PREFIX = "external/gfxstream+/"
EXTERNAL_AEMU_PREFIX = "external/aemu+/"
EXTERNAL_PREFIX = "external/"
ADH_SRC_PREFIX = "src/"
ADH_CANONICAL_PREFIX = "cli/android-device-hub/electron/"

GENERATED_CODE_PATTERNS = (
    re.compile(r"^gfxstream/host/vulkan/cereal/"),
    re.compile(r"^gfxstream/host/vulkan/vk_decoder(_snapshot)?\.(cpp|h)$"),
    re.compile(r"^gfxstream/host/vulkan/compositor_(fragment|vertex)_shader\.h$"),
    re.compile(
        r"^gfxstream/host/gl/gles[12]_dec/gles[12]_(dec|opcodes|server_context|server_proc)\.(cpp|h)$"
    ),
    re.compile(
        r"^gfxstream/host/renderControl_dec/renderControl_(dec|opcodes|server_context|server_proc)\.(cpp|h)$"
    ),
    re.compile(
        r"^gfxstream/host/gl/OpenGLESDispatch/gles[12]_stubbed_in_translator_namespace\.cpp$"
    ),
    re.compile(
        r"^gfxstream/host/gl/glestranslator/gles_v2/gles_v3[12]_imp\.cpp$"
    ),
    re.compile(r"^gfxstream/host/include/render-utils/render_api_functions\.h$"),
    re.compile(r"^goldfish/emulator/libs/ver/src/VulkanShaders\.h$"),
    re.compile(
        r"^cli/android-device-hub/electron/src/main/client/emulator/api/web/(core/system_service\.ts|deprecated/)"
    ),
    re.compile(r"(^|/)bazel-out/"),
    re.compile(r"\.pb\.(cc|h|cpp|ts|js)$"),
    re.compile(r"\.grpc\.pb\.(cc|h|cpp)$"),
    re.compile(r"_generated\.(cc|cpp|h|ts|js)$"),
)


def is_generated_code_path(path: str) -> bool:
    """Returns True if the normalized source path is a generated file."""
    return any(pattern.search(path) for pattern in GENERATED_CODE_PATTERNS)


def normalize_emu_path(sf: str) -> str:
    """Normalizes Bzlmod external repository paths in emu-main-next LCOV records."""
    if sf.startswith(EXTERNAL_GOLDFISH_PREFIX):
        return "goldfish/" + sf[len(EXTERNAL_GOLDFISH_PREFIX) :]
    if sf.startswith(EXTERNAL_GFXSTREAM_PREFIX):
        return "gfxstream/" + sf[len(EXTERNAL_GFXSTREAM_PREFIX) :]
    if sf.startswith(EXTERNAL_AEMU_PREFIX):
        return "aemu/" + sf[len(EXTERNAL_AEMU_PREFIX) :]
    if sf.startswith(EXTERNAL_PREFIX):
        rest = sf[len(EXTERNAL_PREFIX) :]
        parts = rest.split("/", 1)
        repo = parts[0].rstrip("+")
        return f"{repo}/{parts[1]}" if len(parts) > 1 else repo
    return sf


def normalize_adh_path(sf: str) -> str:
    """Normalizes Android Device Hub relative paths into studio-main workspace paths."""
    if sf.startswith(ADH_SRC_PREFIX):
        return ADH_CANONICAL_PREFIX + sf
    return sf


def compute_coverage_pct(hit: int, total: int) -> float | None:
    """Computes coverage percentage rounded to 1 decimal place, or None when total is 0."""
    if total <= 0:
        return None
    return round(100.0 * hit / total, 1)


def compress_line_ranges(lines: list[int]) -> list[str]:
    """Compresses sorted line numbers into compact range strings (e.g. ['10-14', '22'])."""
    if not lines:
        return []
    sorted_lines = sorted(set(lines))
    ranges: list[str] = []
    start = sorted_lines[0]
    prev = start
    for num in sorted_lines[1:]:
        if num == prev + 1:
            prev = num
            continue
        ranges.append(f"{start}-{prev}" if prev > start else str(start))
        start = num
        prev = num
    ranges.append(f"{start}-{prev}" if prev > start else str(start))
    return ranges


def _parse_int_safe(raw: str) -> int | None:
    try:
        return int(raw)
    except ValueError:
        return None


@dataclass
class _RecordCounters:
    """Summary counters collected within a single SF..end_of_record block."""

    lf: int = 0
    lh: int = 0
    fnf: int = 0
    fnh: int = 0
    brf: int = 0
    brh: int = 0
    has_lf: bool = False
    has_lh: bool = False
    has_fnf: bool = False
    has_fnh: bool = False
    has_brf: bool = False
    has_brh: bool = False


@dataclass
class _FileCoverageState:
    """Merged coverage state across all TN/SF records for one source path."""

    path: str
    line_hits: dict[int, int] = field(default_factory=dict)
    func_hits: dict[str, int] = field(default_factory=dict)
    branch_hits: dict[tuple[str, str, str], int] = field(default_factory=dict)
    summary_lf: int = 0
    summary_lh: int = 0
    summary_fnf: int = 0
    summary_fnh: int = 0
    summary_brf: int = 0
    summary_brh: int = 0
    has_summary_lf: bool = False
    has_summary_lh: bool = False
    has_summary_fnf: bool = False
    has_summary_fnh: bool = False
    has_summary_brf: bool = False
    has_summary_brh: bool = False

    def apply_da(self, body: str) -> None:
        parts = body.split(",")
        if len(parts) < 2:
            return
        line_no = _parse_int_safe(parts[0])
        hits = _parse_int_safe(parts[1])
        if line_no is None or hits is None:
            return
        self.line_hits[line_no] = max(self.line_hits.get(line_no, 0), hits)

    def apply_fnda(self, body: str) -> None:
        parts = body.split(",", 1)
        if len(parts) < 2:
            return
        hits = _parse_int_safe(parts[0])
        fn_name = parts[1].strip()
        if hits is None or not fn_name:
            return
        self.func_hits[fn_name] = max(self.func_hits.get(fn_name, 0), hits)

    def apply_brda(self, body: str) -> None:
        parts = body.split(",")
        if len(parts) < 4:
            return
        key = (parts[0], parts[1], parts[2])
        raw_hits = parts[3]
        hits = 0 if raw_hits in ("-", "0") else (_parse_int_safe(raw_hits) or 1)
        self.branch_hits[key] = max(self.branch_hits.get(key, 0), hits)

    def merge_summary(self, rec: _RecordCounters) -> None:
        if rec.has_lf and (not self.has_summary_lf or rec.lf > self.summary_lf):
            self.summary_lf = rec.lf
            self.has_summary_lf = True
        if rec.has_lh and (not self.has_summary_lh or rec.lh > self.summary_lh):
            self.summary_lh = rec.lh
            self.has_summary_lh = True
        if rec.has_fnf and (not self.has_summary_fnf or rec.fnf > self.summary_fnf):
            self.summary_fnf = rec.fnf
            self.has_summary_fnf = True
        if rec.has_fnh and (not self.has_summary_fnh or rec.fnh > self.summary_fnh):
            self.summary_fnh = rec.fnh
            self.has_summary_fnh = True
        if rec.has_brf and (not self.has_summary_brf or rec.brf > self.summary_brf):
            self.summary_brf = rec.brf
            self.has_summary_brf = True
        if rec.has_brh and (not self.has_summary_brh or rec.brh > self.summary_brh):
            self.summary_brh = rec.brh
            self.has_summary_brh = True

    def to_summary_dict(self) -> dict[str, Any]:
        da_total = len(self.line_hits)
        da_hit = sum(1 for h in self.line_hits.values() if h > 0)
        fn_total = len(self.func_hits)
        fn_hit = sum(1 for h in self.func_hits.values() if h > 0)
        br_total = len(self.branch_hits)
        br_hit = sum(1 for h in self.branch_hits.values() if h > 0)

        final_lf = (
            max(da_total, self.summary_lf)
            if self.has_summary_lf
            else da_total
        )
        final_lh = (
            max(da_hit, self.summary_lh)
            if (self.has_summary_lh and final_lf > da_total)
            else (da_hit if da_total > 0 else (self.summary_lh if self.has_summary_lh else 0))
        )
        final_fnf = (
            max(fn_total, self.summary_fnf)
            if self.has_summary_fnf
            else fn_total
        )
        final_fnh = (
            max(fn_hit, self.summary_fnh)
            if (self.has_summary_fnh and final_fnf > fn_total)
            else (fn_hit if fn_total > 0 else (self.summary_fnh if self.has_summary_fnh else 0))
        )
        final_brf = (
            max(br_total, self.summary_brf)
            if self.has_summary_brf
            else br_total
        )
        final_brh = (
            max(br_hit, self.summary_brh)
            if (self.has_summary_brh and final_brf > br_total)
            else (br_hit if br_total > 0 else (self.summary_brh if self.has_summary_brh else 0))
        )
        rec: dict[str, Any] = {
            "p": self.path,
            "lh": final_lh,
            "lf": final_lf,
            "brh": final_brh,
            "brf": final_brf,
            "fnh": final_fnh,
            "fnf": final_fnf,
        }
        if is_generated_code_path(self.path):
            rec["gen"] = True
        return rec


_SUMMARY_TAG_MAP: dict[str, tuple[str, str]] = {
    "LF:": ("lf", "has_lf"),
    "LH:": ("lh", "has_lh"),
    "FNF:": ("fnf", "has_fnf"),
    "FNH:": ("fnh", "has_fnh"),
    "BRF:": ("brf", "has_brf"),
    "BRH:": ("brh", "has_brh"),
}


def _apply_record_line(
    state: _FileCoverageState, rec: _RecordCounters, line: str
) -> None:
    if line.startswith("DA:"):
        state.apply_da(line[3:])
        return
    if line.startswith("FNDA:"):
        state.apply_fnda(line[5:])
        return
    if line.startswith("BRDA:"):
        state.apply_brda(line[5:])
        return
    prefix = line[: line.find(":") + 1]
    mapping = _SUMMARY_TAG_MAP.get(prefix)
    if mapping is None:
        return
    val = _parse_int_safe(line[len(prefix) :])
    if val is None:
        return
    setattr(rec, mapping[0], val)
    setattr(rec, mapping[1], True)


def _parse_lcov_states(
    lcov_path: Path, path_normalizer: Callable[[str], str]
) -> dict[str, _FileCoverageState]:
    states: dict[str, _FileCoverageState] = {}
    cur_state: _FileCoverageState | None = None
    cur_rec = _RecordCounters()

    with lcov_path.open("r", encoding="utf-8", errors="replace") as f:
        lines = list(f)

    for raw_line in lines:
        line = raw_line.strip()
        if line.startswith("SF:"):
            norm_path = path_normalizer(line[3:].strip())
            cur_state = states.setdefault(norm_path, _FileCoverageState(norm_path))
            cur_rec = _RecordCounters()
            continue
        if cur_state is None:
            continue
        if line == "end_of_record":
            cur_state.merge_summary(cur_rec)
            cur_state = None
            continue
        _apply_record_line(cur_state, cur_rec, line)

    return states


def parse_lcov(
    lcov_path: Path, path_normalizer: Callable[[str], str] = normalize_emu_path
) -> list[dict[str, Any]]:
    """Parses an LCOV tracefile into a sorted list of merged per-file records."""
    states = _parse_lcov_states(lcov_path, path_normalizer)
    return sorted(
        (state.to_summary_dict() for state in states.values()),
        key=lambda x: x["p"],
    )


def resolve_matching_file_paths(
    all_paths: list[str], target_query: str
) -> list[str]:
    """Finds exact or unambiguous path suffix matches for target_query."""
    cleaned = target_query.strip().strip("/")
    if not cleaned:
        return []
    exact = [p for p in all_paths if p == cleaned]
    if exact:
        return exact
    segment_matches = [p for p in all_paths if p.endswith("/" + cleaned)]
    if segment_matches:
        return sorted(segment_matches)
    suffix_matches = [p for p in all_paths if p.endswith(cleaned)]
    if suffix_matches:
        return sorted(suffix_matches)
    lower_q = cleaned.lower()
    return sorted(p for p in all_paths if lower_q in p.lower())


def parse_lcov_file_detail(
    lcov_path: Path,
    target_query: str,
    path_normalizer: Callable[[str], str] = normalize_emu_path,
) -> dict[str, Any]:
    """Extracts merged line-by-line coverage and uncovered ranges for one file."""
    states = _parse_lcov_states(lcov_path, path_normalizer)
    all_paths = sorted(states.keys())
    matches = resolve_matching_file_paths(all_paths, target_query)
    if not matches:
        return {"found": False, "ambiguous": False, "matches": []}
    if len(matches) > 1:
        return {"found": False, "ambiguous": True, "matches": matches}

    matched_path = matches[0]
    state = states[matched_path]
    summary_entry = state.to_summary_dict()

    covered_lines = sorted(ln for ln, h in state.line_hits.items() if h > 0)
    uncovered_lines = sorted(ln for ln, h in state.line_hits.items() if h == 0)
    uncovered_functions = sorted(
        fn for fn, h in state.func_hits.items() if h == 0
    )

    lh = summary_entry["lh"]
    lf = summary_entry["lf"]
    brh = summary_entry["brh"]
    brf = summary_entry["brf"]
    fnh = summary_entry["fnh"]
    fnf = summary_entry["fnf"]

    return {
        "found": True,
        "ambiguous": False,
        "path": matched_path,
        "lh": lh,
        "lf": lf,
        "line_pct": compute_coverage_pct(lh, lf),
        "brh": brh,
        "brf": brf,
        "branch_pct": compute_coverage_pct(brh, brf),
        "fnh": fnh,
        "fnf": fnf,
        "func_pct": compute_coverage_pct(fnh, fnf),
        "covered_lines_count": len(covered_lines),
        "uncovered_lines_count": len(uncovered_lines),
        "total_instrumented_lines": len(state.line_hits),
        "uncovered_line_ranges": compress_line_ranges(uncovered_lines),
        "uncovered_lines": uncovered_lines,
        "uncovered_functions": uncovered_functions,
    }
