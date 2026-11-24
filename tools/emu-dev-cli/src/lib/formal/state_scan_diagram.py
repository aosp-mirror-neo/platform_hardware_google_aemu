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
"""Pure zero-I/O validator for Mermaid `stateDiagram-v2` simplification blocks."""

from __future__ import annotations

import re
from typing import Final

from lib.formal.state_scan_primitives import (
    iter_mermaid_body_lines,
    strip_mermaid_comment,
)
from lib.formal.state_scan_results import StateScanViolation

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "lib.formal.gate_v2_coordinator",
    "lib.formal.receipt_schema",
    "lib.formal.receipt_store",
    "lib.formal.state_surface",
    "lib.formal.upload_gate",
)

_STATE_BLOCK_RE: Final[re.Pattern[str]] = re.compile(
    r'^state\s+(?:"([^"]*)"\s+as\s+)?([A-Za-z0-9_]+)\s*\{\s*$')
_COMP_DESC_RE: Final[re.Pattern[str]] = re.compile(r"^(Before|After)\s*:\s*\S")
_TRANSITION_RE: Final[re.Pattern[str]] = re.compile(
    r"^(\[\*\]|[A-Za-z0-9_.\-]+)\s*-->\s*(\[\*\]|[A-Za-z0-9_.\-]+)"
    r"(?:\s*:\s*.*)?$")
_SINGLE_ARROW_RE: Final[re.Pattern[str]] = re.compile(r"(?<!-)->(?!>)")
_QUOTED_RE: Final[re.Pattern[str]] = re.compile(r'"[^"]*"')


def _v(code: str, msg: str, fix: str, line: int) -> StateScanViolation:
    return StateScanViolation(code=code,
                              message=msg,
                              remediation=fix,
                              line=line)


def _cyclic_rank_sccs(unique_edges: list[tuple[str, str]]) -> int:
    """Computes naming-invariant Tarjan SCC cyclic rank `sum(|E(S)|-|S|+1)`."""
    adj: dict[str, list[str]] = {}
    nodes: set[str] = set()
    edge_set: set[tuple[str, str]] = set()
    for src, dst in unique_edges:
        if src == "[*]" or dst == "[*]":
            continue
        nodes.add(src)
        nodes.add(dst)
        adj.setdefault(src, []).append(dst)
        edge_set.add((src, dst))
    index_by_node: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    on_stack: set[str] = set()
    tarjan_stack: list[str] = []
    sccs: list[set[str]] = []
    next_index = 0

    def _strongconnect(start: str) -> None:
        nonlocal next_index
        call_stack: list[tuple[str, list[str], int]] = []
        index_by_node[start] = next_index
        lowlink[start] = next_index
        next_index += 1
        tarjan_stack.append(start)
        on_stack.add(start)
        call_stack.append((start, adj.get(start, []), 0))
        while call_stack:
            v, nbrs, pos = call_stack[-1]
            if pos < len(nbrs):
                call_stack[-1] = (v, nbrs, pos + 1)
                w = nbrs[pos]
                if w not in index_by_node:
                    index_by_node[w] = next_index
                    lowlink[w] = next_index
                    next_index += 1
                    tarjan_stack.append(w)
                    on_stack.add(w)
                    call_stack.append((w, adj.get(w, []), 0))
                elif w in on_stack:
                    lowlink[v] = min(lowlink[v], index_by_node[w])
            else:
                call_stack.pop()
                if call_stack:
                    parent = call_stack[-1][0]
                    lowlink[parent] = min(lowlink[parent], lowlink[v])
                if lowlink[v] == index_by_node[v]:
                    comp: set[str] = set()
                    while True:
                        member = tarjan_stack.pop()
                        on_stack.remove(member)
                        comp.add(member)
                        if member == v:
                            break
                    sccs.append(comp)

    for node in sorted(nodes):
        if node not in index_by_node:
            _strongconnect(node)
    rank = 0
    for comp in sccs:
        internal_edges = sum(1 for u, v in edge_set if u in comp and v in comp)
        if len(comp) > 1 or internal_edges > 0:
            rank += internal_edges - len(comp) + 1
    return rank


def _graph_metrics(edges: list[tuple[str, str]]) -> tuple[int, int, int, int]:
    """Returns `(vertices, unique_edge_count, max_out_degree, cyclic_rank)`."""
    unique_edges = sorted(set(edges))
    verts: set[str] = set()
    out_deg: dict[str, int] = {}
    for src, dst in unique_edges:
        if src != "[*]":
            verts.add(src)
            out_deg[src] = out_deg.get(src, 0) + 1
        if dst != "[*]":
            verts.add(dst)
    return (
        len(verts),
        len(unique_edges),
        max(out_deg.values(), default=0),
        _cyclic_rank_sccs(unique_edges),
    )


def validate_state_diagram_block(
    body_lines: tuple[str, ...],
    *,
    start_line: int,
) -> tuple[StateScanViolation, ...]:
    """Validates `stateDiagram-v2` syntax and `Before`/`After` simplification."""
    violations: list[StateScanViolation] = []
    blocks: dict[str, list[tuple[str, str]]] = {}
    block_stack: list[str] = []
    depth = 0
    for lineno, raw_s in iter_mermaid_body_lines(body_lines, start_line):
        uncommented = strip_mermaid_comment(raw_s).strip()
        if not uncommented or uncommented == "stateDiagram-v2":
            continue
        clean = _QUOTED_RE.sub('""', uncommented).strip()
        if ";" in clean:
            violations.append(
                _v("BANNED_SEMICOLON_IN_STATE_DIAGRAM",
                   "Unquoted ';' separator in stateDiagram-v2.",
                   "Use newline-separated statements.", lineno))
        if _SINGLE_ARROW_RE.search(clean):
            violations.append(
                _v("BANNED_SINGLE_ARROW_IN_STATE_DIAGRAM",
                   "Single '->' arrow in stateDiagram-v2.",
                   "Replace '->' with '-->'.", lineno))
        if _COMP_DESC_RE.match(uncommented) and "-->" not in uncommented:
            violations.append(
                _v("COMPOSITE_DESCRIPTION_LINE",
                   f"Composite state description {uncommented!r} unsupported.",
                   "Remove colon description lines on composites.", lineno))
        sm = _STATE_BLOCK_RE.match(uncommented)
        if sm:
            state_id = sm.group(2)
            depth += 1
            if state_id in ("Before", "After") and depth == 1:
                if state_id in blocks:
                    violations.append(
                        _v("DUPLICATE_STATE_BLOCK",
                           f"Duplicate top-level `{state_id}` block.",
                           f"Keep a single `{state_id}` composite block.",
                           lineno))
                else:
                    blocks[state_id] = []
                block_stack.append(state_id)
            else:
                block_stack.append(block_stack[-1] if block_stack else "")
            continue
        if uncommented == "}":
            if depth == 0:
                violations.append(
                    _v("UNBALANCED_STATE_DIAGRAM_BRACE",
                       "Stray '}' without matching opening '{'.",
                       "Balance composite state braces in stateDiagram-v2.",
                       lineno))
            else:
                depth -= 1
                block_stack.pop()
            continue
        active = block_stack[-1] if block_stack else ""
        tm = _TRANSITION_RE.match(uncommented)
        if tm and active in ("Before", "After"):
            blocks[active].append((tm.group(1), tm.group(2)))
    if depth != 0:
        violations.append(
            _v("UNBALANCED_STATE_DIAGRAM_BRACE",
               f"Unclosed composite block(s): {depth} missing '}}'.",
               "Close every `state ... {` block with `}`.", start_line))
    before = blocks.get("Before")
    after = blocks.get("After")
    if before is None or after is None or len(before) < 2 or len(after) < 2:
        violations.append(
            _v(
                "MISSING_BEFORE_AFTER_COMPOSITE",
                "stateDiagram-v2 requires top-level `Before` and `After` "
                "composite blocks (>= 2 transitions each).",
                'Add `state "Before: ..." as Before { ... }` and `After`.',
                start_line))
        return tuple(violations)
    bv, be, b_deg, b_cyc = _graph_metrics(before)
    av, ae, _, a_cyc = _graph_metrics(after)
    if b_deg < 2 and b_cyc == 0:
        violations.append(
            _v("DEGENERATE_LINEAR_STATE_DIAGRAM",
               "`Before` diagram is a chordless linear chain.",
               "Model runtime branches or retry cycles in Before.", start_line))
    elif not (av < bv or ae < be or a_cyc < b_cyc):
        violations.append(
            _v(
                "DEGENERATE_LINEAR_STATE_DIAGRAM",
                f"`After` ({av} states, {ae} edges, rank {a_cyc}) does not "
                f"simplify `Before` ({bv} states, {be} edges, rank {b_cyc}).",
                "Reduce states, edges, or cycles in After.", start_line))
    return tuple(violations)


__all__ = ["validate_state_diagram_block"]
