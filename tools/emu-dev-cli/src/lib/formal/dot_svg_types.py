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
"""Pure zero-I/O data models, ranking helpers, and XML escaping leaf module."""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import re
from types import MappingProxyType
from typing import Final

__PURE_ZERO_IO__: Final[bool] = True

SVG_XMLNS: Final[str] = "http://www.w3.org/2000/svg"
XLINK_XMLNS: Final[str] = "http://www.w3.org/1999/xlink"
VALID_RANKDIRS: Final[frozenset[str]] = frozenset({"TB", "BT", "LR", "RL"})
_BARYCENTER_SWEEPS: Final[int] = 2

XML_CTRL_RE: Final[re.Pattern[str]] = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ufffe\uffff]")
_EMPTY_ATTRS: Final[Mapping[str, str]] = MappingProxyType({})

__all__ = ("DotEdge", "DotGraph", "DotNode", "LayoutBox", "SVG_XMLNS",
           "SvgLayoutOptions", "VALID_RANKDIRS", "XLINK_XMLNS", "XML_CTRL_RE",
           "assign_layered_ranks", "escape_xml_text", "visual_text_width",
           "wrap_label_lines")


def _freeze_attrs(raw: Mapping[str, str]) -> Mapping[str, str]:
    return MappingProxyType({str(k): str(v) for k, v in raw.items()})


def escape_xml_text(text: str) -> str:
    """Strips XML 1.0 illegal control/non-chars and escapes XML entities."""
    cleaned = XML_CTRL_RE.sub("", text)
    for src, dst in (("&", "&amp;"), ("<", "&lt;"), (">", "&gt;"),
                     ('"', "&quot;"), ("'", "&#39;")):
        cleaned = cleaned.replace(src, dst)
    return cleaned


def visual_text_width(line: str) -> float:
    """Estimates glyph width in columns, expanding wide/emoji code points."""
    return sum(1.7 if 0x1100 <= ord(ch) <= 0x115F or ord(ch) >= 0x2E80 else 1.0
               for ch in line)


def wrap_label_lines(label: str, max_chars: int) -> tuple[str, ...]:
    """Splits and soft-wraps a label to `max_chars` without dropping text."""
    if max_chars < 1:
        raise ValueError(f"max_chars must be >= 1, got {max_chars!r}")
    out: list[str] = []
    for raw in label.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        cur = raw
        while len(cur) > max_chars:
            cut = cur.rfind(" ", 0, max_chars + 1)
            cut = max_chars if cut < max_chars // 2 else cut
            out.append(cur[:cut].rstrip())
            cur = cur[cut:].lstrip()
        if cur or not raw:
            out.append(cur)
    return tuple(out) or ("",)


@dataclass(frozen=True)
class DotNode:
    """Immutable Graphviz DOT node (including signed 64-bit TLC IDs)."""

    node_id: str
    label: str
    is_initial: bool = False
    attributes: Mapping[str, str] = field(default_factory=lambda: _EMPTY_ATTRS)

    def __post_init__(self) -> None:
        object.__setattr__(self, "node_id", str(self.node_id))
        object.__setattr__(self, "label", str(self.label))
        object.__setattr__(self, "is_initial", bool(self.is_initial))
        object.__setattr__(self, "attributes", _freeze_attrs(self.attributes))


@dataclass(frozen=True)
class DotEdge:
    """Immutable Graphviz DOT transition edge."""

    source: str
    target: str
    label: str = ""
    attributes: Mapping[str, str] = field(default_factory=lambda: _EMPTY_ATTRS)

    def __post_init__(self) -> None:
        object.__setattr__(self, "source", str(self.source))
        object.__setattr__(self, "target", str(self.target))
        object.__setattr__(self, "label", str(self.label))
        object.__setattr__(self, "attributes", _freeze_attrs(self.attributes))


@dataclass(frozen=True)
class DotGraph:
    """Deep-frozen parsed representation of a Graphviz DOT graph."""

    name: str = ""
    directed: bool = True
    strict: bool = False
    rankdir: str = "TB"
    nodes: tuple[DotNode, ...] = ()
    edges: tuple[DotEdge, ...] = ()
    initial_ids: frozenset[str] = frozenset()
    attributes: Mapping[str, str] = field(default_factory=lambda: _EMPTY_ATTRS)
    rank_groups: tuple[tuple[str, ...], ...] = ()

    def __post_init__(self) -> None:
        norm_dir = str(self.rankdir).upper()
        if norm_dir not in VALID_RANKDIRS:
            norm_dir = "TB"
        nodes_t = tuple(self.nodes)
        inits = frozenset(str(x) for x in self.initial_ids) | frozenset(
            n.node_id for n in nodes_t if n.is_initial)
        groups = tuple(tuple(str(m) for m in grp) for grp in self.rank_groups)
        object.__setattr__(self, "name", str(self.name))
        object.__setattr__(self, "directed", bool(self.directed))
        object.__setattr__(self, "strict", bool(self.strict))
        object.__setattr__(self, "rankdir", norm_dir)
        object.__setattr__(self, "nodes", nodes_t)
        object.__setattr__(self, "edges", tuple(self.edges))
        object.__setattr__(self, "initial_ids", inits)
        object.__setattr__(self, "attributes", _freeze_attrs(self.attributes))
        object.__setattr__(self, "rank_groups", groups)

    @property
    def node_count(self) -> int:
        return len(self.nodes)

    @property
    def edge_count(self) -> int:
        return len(self.edges)

    def node_map(self) -> Mapping[str, DotNode]:
        """Returns a read-only `node_id -> DotNode` mapping."""
        return MappingProxyType({n.node_id: n for n in self.nodes})


@dataclass(frozen=True)
class SvgLayoutOptions:
    """Immutable styling and spacing knobs for pure-Python SVG synthesis."""

    rankdir: str | None = None
    node_padding_x: int = 16
    node_padding_y: int = 10
    layer_gap: int = 64
    sibling_gap: int = 28
    margin: int = 28
    font_size: int = 12
    include_legend: bool = True
    max_label_chars: int = 52
    title: str | None = None

    def __post_init__(self) -> None:
        if self.node_padding_x < 4 or self.node_padding_y < 4:
            raise ValueError(
                f"node_padding_x and node_padding_y must be >= 4 px "
                f"(got node_padding_x={self.node_padding_x!r}, "
                f"node_padding_y={self.node_padding_y!r})")
        if self.layer_gap < 16 or self.sibling_gap < 8 or self.margin < 8:
            raise ValueError(
                f"layout gaps must satisfy layer_gap >= 16, sibling_gap >= 8, "
                f"margin >= 8 (got layer_gap={self.layer_gap!r}, "
                f"sibling_gap={self.sibling_gap!r}, margin={self.margin!r})")
        if self.font_size < 8 or self.max_label_chars < 8:
            raise ValueError(
                f"font_size and max_label_chars must be >= 8 "
                f"(got font_size={self.font_size!r}, "
                f"max_label_chars={self.max_label_chars!r})")


@dataclass(frozen=True)
class LayoutBox:
    """Computed node rectangle inside SVG canvas coordinates."""

    x: float
    y: float
    width: float
    height: float
    lines: tuple[str, ...]
    rank: int

    @property
    def cx(self) -> float:
        return self.x + self.width / 2.0

    @property
    def cy(self) -> float:
        return self.y + self.height / 2.0


def _bfs_assign(seeds: Sequence[str], out_adj: Mapping[str, Sequence[str]],
                rank: dict[str, int]) -> None:
    queue: deque[str] = deque()
    for seed in seeds:
        if seed not in rank:
            rank[seed] = 0
            queue.append(seed)
    while queue:
        node_id = queue.popleft()
        next_rank = rank[node_id] + 1
        for neighbor in out_adj[node_id]:
            if neighbor not in rank:
                rank[neighbor] = next_rank
                queue.append(neighbor)


def assign_layered_ranks(
        graph: DotGraph) -> tuple[dict[str, int], list[list[str]]]:
    """Assigns deterministic BFS layer ranks and applies barycenter sorting."""
    ids = [node.node_id for node in graph.nodes]
    id_set = set(ids)
    out_adj: dict[str, list[str]] = {nid: [] for nid in ids}
    in_adj: dict[str, list[str]] = {nid: [] for nid in ids}
    for edge in graph.edges:
        if (edge.source != edge.target and edge.source in id_set and
                edge.target in id_set):
            out_adj[edge.source].append(edge.target)
            in_adj[edge.target].append(edge.source)
    rank: dict[str, int] = {}
    roots = [nid for nid in ids if nid in graph.initial_ids]
    if not roots:
        roots = [nid for nid in ids if not in_adj[nid]]
    _bfs_assign(roots, out_adj, rank)
    for nid in ids:
        if nid not in rank:
            _bfs_assign((nid,), out_adj, rank)
    for group in graph.rank_groups:
        present = [member for member in group if member in rank]
        if len(present) > 1:
            shared = min(rank[member] for member in present)
            for member in present:
                rank[member] = shared
    buckets: dict[int, list[str]] = {}
    for nid in ids:
        buckets.setdefault(rank[nid], []).append(nid)
    layers = [buckets[idx] for idx in sorted(buckets)]
    for new_rank, layer in enumerate(layers):
        for nid in layer:
            rank[nid] = new_rank
    orig_order = {nid: idx for idx, nid in enumerate(ids)}

    def _sort_layer(idx: int, ref_idx: int, adj: Mapping[str,
                                                         list[str]]) -> None:
        ref_pos = {n: i for i, n in enumerate(layers[ref_idx])}

        def _bary(nid: str) -> tuple[float, int]:
            hits = [ref_pos[p] for p in adj[nid] if p in ref_pos]
            orig = orig_order[nid]
            if hits:
                return (sum(hits) / len(hits), orig)
            return (float(orig), orig)

        layers[idx].sort(key=_bary)

    for _ in range(_BARYCENTER_SWEEPS):
        for r_idx in range(1, len(layers)):
            _sort_layer(r_idx, r_idx - 1, in_adj)
        for r_idx in range(len(layers) - 2, -1, -1):
            _sort_layer(r_idx, r_idx + 1, out_adj)
    return rank, layers
