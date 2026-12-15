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
"""Pure zero-I/O facade for formal diff spans, remapping, and anchor checks."""

from __future__ import annotations

from typing import Final

from lib.formal.anchor_checker import StateAnchorChecker
from lib.formal.anchor_primitives import (
    AnchorImageRole,
    DiffFileKind,
    DispositionKind,
    FormalGateError,
    HunkRing,
    PROOF_MODE_PRECEDENCE,
    ProofMode,
    RemapStatus,
    SUCCESSFUL_REMAP_STATUSES,
    UNSET,
    UnsetType,
    VALID_DIFF_FILE_KINDS,
    VALID_DISPOSITION_KINDS,
    VALID_HUNK_RINGS,
    VALID_IMAGE_ROLES,
    VALID_REMAP_STATUSES,
    normalize_line_tuple,
    normalize_path_map,
    normalize_relative_path,
    require_str,
    split_blob_lines,
)
from lib.formal.anchor_text_verifier import (
    build_stateful_hunk_spans,
    contains_symbol_token,
    verify_anchor_against_text,
)
from lib.formal.anchor_types import (
    ApprovedHunkExemption,
    RemappedAnchor,
    StatefulHunkSpan,
    SymbolAnchor,
)
from lib.formal.coverage_map_types import (
    AnchorCheckResult,
    AnchorViolation,
    FileCoverageDisposition,
    ReceiptCoverageMap,
)
from lib.formal.diff_hunk_parser import HUNK_HEADER_RE, classify_hunk_line
from lib.formal.diff_path_codec import (
    DEV_NULL_PATH,
    PrefixMode,
    decode_quoted_git_token,
    parse_binary_differ_line,
    parse_diff_git_header,
    parse_diff_git_header_info,
    unquote_git_diff_path,
)
from lib.formal.diff_span_types import DiffHunkSpan, FileDiffLineSpans
from lib.formal.diff_spans import parse_unified_diff, parse_unified_diff_list
from lib.formal.disposition_remapper import remap_disposition_anchors
from lib.formal.span_remapper import (
    all_anchors_remapped_valid,
    build_line_diff_opcodes,
    remap_anchor_spans_between_blobs,
)

__PURE_ZERO_IO__: Final[bool] = True

__all__ = [
    "AnchorCheckResult",
    "AnchorImageRole",
    "AnchorViolation",
    "ApprovedHunkExemption",
    "DEV_NULL_PATH",
    "DiffFileKind",
    "DiffHunkSpan",
    "DispositionKind",
    "FileCoverageDisposition",
    "FileDiffLineSpans",
    "FormalGateError",
    "HUNK_HEADER_RE",
    "HunkRing",
    "PROOF_MODE_PRECEDENCE",
    "PrefixMode",
    "ProofMode",
    "ReceiptCoverageMap",
    "RemapStatus",
    "RemappedAnchor",
    "SUCCESSFUL_REMAP_STATUSES",
    "StateAnchorChecker",
    "StatefulHunkSpan",
    "SymbolAnchor",
    "UNSET",
    "UnsetType",
    "VALID_DIFF_FILE_KINDS",
    "VALID_DISPOSITION_KINDS",
    "VALID_HUNK_RINGS",
    "VALID_IMAGE_ROLES",
    "VALID_REMAP_STATUSES",
    "all_anchors_remapped_valid",
    "build_line_diff_opcodes",
    "build_stateful_hunk_spans",
    "classify_hunk_line",
    "contains_symbol_token",
    "decode_quoted_git_token",
    "normalize_line_tuple",
    "normalize_path_map",
    "normalize_relative_path",
    "parse_binary_differ_line",
    "parse_diff_git_header",
    "parse_diff_git_header_info",
    "parse_unified_diff",
    "parse_unified_diff_list",
    "remap_anchor_spans_between_blobs",
    "remap_disposition_anchors",
    "require_str",
    "split_blob_lines",
    "unquote_git_diff_path",
    "verify_anchor_against_text",
]
