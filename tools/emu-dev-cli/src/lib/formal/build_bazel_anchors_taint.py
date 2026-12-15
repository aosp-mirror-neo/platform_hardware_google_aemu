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
"""Pure zero-I/O alias and taint graph for `BUILD.bazel` mutation tracking."""

from __future__ import annotations

import ast
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Final

from lib.formal.build_bazel_anchors_taint_ast import (
    AliasKey,
    AliasMap,
    COMP_NODES as COMP_NODES,
    CONTAINER_EXPR_NODES,
    GETATTR_BOX_TAG,
    GETATTR_TAG as GETATTR_TAG,
    LIST_MUTATORS as LIST_MUTATORS,
    alias_cache_key,
    child_container_exprs,
    comp_output_exprs,
    filter_alias_map,
    free_name_refs as free_name_refs,
    iter_scoped_nodes,
    resolve_alias,
    trackable_refs,
)
from lib.formal.policy_ast_scan import written_names

__PURE_ZERO_IO__: Final[bool] = True

_MAX_TAINT_STEPS: Final[int] = 50_000
_CompStates = dict[int, "BuildTaintState"] | None
_CompCacheKey = tuple[int, int, AliasKey]
_CompInnerEntry = tuple[
    "BuildTaintState",
    frozenset[str],
    dict[str, str],
    dict[int, "BuildTaintState"],
]


def _default_taint_steps() -> int:
    return _MAX_TAINT_STEPS


@dataclass
class _TaintContext:
    """Shared step budget, state versioning, and comprehension memo tables."""

    steps_left: int = field(default_factory=_default_taint_steps)
    next_state_id: int = 1
    comp_inner_cache: dict[_CompCacheKey, _CompInnerEntry] = field(default_factory=dict)
    comp_recv_cache: dict[_CompCacheKey, frozenset[str]] = field(default_factory=dict)

    def charge(self, steps: int = 1) -> None:
        self.steps_left -= steps
        if self.steps_left <= 0:
            raise RecursionError("taint analysis step budget exceeded")

    def alloc_state_id(self) -> int:
        sid = self.next_state_id
        self.next_state_id = sid + 1
        return sid


def target_container_roots(
    target: ast.AST, taint_state: BuildTaintState, alias_map: AliasMap = None,
) -> tuple[str, ...]:
    """Returns container root names mutated by a subscript/attribute target."""
    raw = set(written_names(target))
    start = target.value if isinstance(target, (ast.Subscript, ast.Attribute)) else target
    stack: list[ast.AST] = [start]
    while stack:
        cur = stack.pop()
        while isinstance(cur, (ast.Subscript, ast.Attribute, ast.Starred)):
            cur = cur.value
        if isinstance(cur, ast.Name):
            raw.add(cur.id)
        elif isinstance(cur, (ast.Call, *COMP_NODES)):
            raw.update(taint_state.bound_receivers(cur, alias_map), free_name_refs(cur))
        else:
            stack.extend(child_container_exprs(cur))
    raw.discard("getattr")
    if alias_map:
        raw.update(alias_map[name] for name in list(raw) if name in alias_map)
    return tuple(sorted(raw))


def split_target_names(
    target: ast.AST, taint_state: BuildTaintState | None = None, alias_map: AliasMap = None,
) -> tuple[list[str], list[str]]:
    """Splits an assignment target into plain names and member container roots."""
    plain: list[str] = []
    members: list[str] = []
    stack: list[ast.AST] = [target]
    while stack:
        cur = stack.pop()
        if isinstance(cur, ast.Name):
            plain.append(cur.id)
            continue
        if isinstance(cur, (ast.Tuple, ast.List)):
            stack.extend(reversed(cur.elts))
            continue
        if isinstance(cur, ast.Starred):
            stack.append(cur.value)
            continue
        if isinstance(cur, (ast.Subscript, ast.Attribute)):
            members.extend(
                target_container_roots(cur, taint_state, alias_map)
                if taint_state is not None else written_names(cur))
    return plain, members


def _mutator_receiver_expr(
    node: ast.AST, taint_state: BuildTaintState, alias_map: AliasMap = None,
) -> ast.AST | None:
    if isinstance(node, ast.Attribute) and node.attr in LIST_MUTATORS:
        return node.value
    if (not isinstance(node, ast.Call)
            or GETATTR_TAG not in taint_state.expr_tags(node.func, alias_map)
            or (not node.args and not node.keywords)):
        return None
    if len(node.args) >= 2 and not any(isinstance(a, ast.Starred) for a in node.args[:2]):
        attr = node.args[1]
        if (isinstance(attr, ast.Constant) and isinstance(attr.value, str)
                and attr.value not in LIST_MUTATORS):
            return None
        return node.args[0]
    return ast.Tuple(elts=[*node.args, *(kw.value for kw in node.keywords)], ctx=ast.Load())


@dataclass
class BuildTaintState:
    """Bidirectional alias/taint graph for Starlark anchor mutation tracking."""

    guarded: frozenset[str]
    taint: dict[str, set[str]] = field(default_factory=dict)
    links: dict[str, set[str]] = field(default_factory=dict)
    bound_muts: dict[str, set[str]] = field(default_factory=dict)
    ctx: _TaintContext = field(default_factory=_TaintContext)
    state_id: int = 0

    def _bump(self) -> None:
        self.state_id = self.ctx.alloc_state_id()

    def component(self, start: str) -> set[str]:
        seen: set[str] = {start}
        stack: list[str] = [start]
        while stack:
            neighbors = self.links.get(stack.pop(), set()) - seen
            seen.update(neighbors)
            stack.extend(neighbors)
        return seen

    def expr_tags(self, node: ast.AST, alias_map: AliasMap = None) -> set[str]:
        tags: set[str] = set()
        scoped = iter_scoped_nodes(node, skip_call_func=True)
        val_refs = {s.id for s, b in scoped if isinstance(s, ast.Name) and s.id not in b}
        for raw_name in free_name_refs(node):
            if raw_name in self.guarded:
                tags.add(raw_name)
            if raw_name == "getattr" and raw_name in val_refs and raw_name not in self.guarded:
                tags.add(GETATTR_TAG)
            var_taint = self.taint.get(resolve_alias(raw_name, alias_map), set())
            tags.update(
                var_taint if raw_name in val_refs or GETATTR_BOX_TAG in var_taint
                else var_taint - {GETATTR_TAG})
        if GETATTR_TAG in tags and any(
            isinstance(sub, CONTAINER_EXPR_NODES) for sub, _ in scoped
        ):
            tags.add(GETATTR_BOX_TAG)
        return tags

    def _merge_component_map(
        self, target_map: dict[str, set[str]], names: Iterable[str], vals: set[str],
    ) -> bool:
        if not vals:
            return False
        changed = False
        for name in names:
            if name in self.guarded:
                continue
            for peer in self.component(name) - self.guarded:
                bucket = target_map.setdefault(peer, set())
                if not vals.issubset(bucket):
                    bucket.update(vals)
                    changed = True
        if changed:
            self._bump()
        return changed

    def add_taint(self, names: Iterable[str], tags: set[str]) -> bool:
        return self._merge_component_map(self.taint, names, tags)

    def add_container_taint(self, names: Iterable[str], tags: set[str]) -> bool:
        merged = (tags | {GETATTR_BOX_TAG}) if GETATTR_TAG in tags else tags
        return self.add_taint(names, merged)

    def add_bound_muts(self, names: Iterable[str], recvs: set[str]) -> bool:
        return self._merge_component_map(self.bound_muts, names, recvs)

    def link_vars(self, left: str, right: str) -> bool:
        if (left == right or left in self.guarded or right in self.guarded
                or left == "getattr" or right == "getattr"):
            return False
        changed = False
        for src, dst in ((left, right), (right, left)):
            peers = self.links.setdefault(src, set())
            if dst not in peers:
                peers.add(dst)
                changed = True
        if not changed:
            return False
        self._bump()
        merged_taint = set(self.taint.get(left, ())) | set(self.taint.get(right, ()))
        self.add_taint((left, right), merged_taint)
        merged_muts = set(self.bound_muts.get(left, ())) | set(self.bound_muts.get(right, ()))
        self.add_bound_muts((left, right), merged_muts)
        return True

    def link_all(self, lefts: Iterable[str], rights: Iterable[str]) -> bool:
        changed = False
        right_list = tuple(rights)
        for left in lefts:
            for right in right_list:
                changed |= self.link_vars(left, right)
        return changed

    def record_exprs_flow(
        self, targets: Iterable[str], exprs: Iterable[ast.AST],
        alias_map: AliasMap = None, *, container: bool = False,
    ) -> bool:
        target_list = tuple(targets)
        expr_list = tuple(exprs)
        tags = {t for expr in expr_list for t in self.expr_tags(expr, alias_map)}
        recvs = {r for expr in expr_list for r in self.bound_receivers(expr, alias_map)}
        srcs = {resolve_alias(r, alias_map)
                for expr in expr_list for r in trackable_refs(expr, self.guarded)}
        changed = (self.add_container_taint(target_list, tags) if container
                   else self.add_taint(target_list, tags))
        changed |= self.add_bound_muts(target_list, recvs)
        return changed | self.link_all(target_list, srcs)

    def clone(self) -> BuildTaintState:
        return BuildTaintState(
            guarded=self.guarded,
            taint={k: set(v) for k, v in self.taint.items()},
            links={k: set(v) for k, v in self.links.items()},
            bound_muts={k: set(v) for k, v in self.bound_muts.items()},
            ctx=self.ctx,
            state_id=self.state_id,
        )

    def reset_var(self, name: str) -> None:
        neighbors = sorted(self.links.pop(name, ()))
        for neighbor in neighbors:
            self.links.get(neighbor, set()).discard(name)
        for other in neighbors[1:]:
            self.link_vars(neighbors[0], other)
        self.taint.pop(name, None)
        self.bound_muts.pop(name, None)
        for recvs in self.bound_muts.values():
            recvs.discard(name)
        self._bump()

    def stage_phantom(self, name: str) -> str:
        """Preserves `name`'s taint, links, and inbound mutators under a phantom key."""
        phantom = f"\0{name}"
        if name in self.taint:
            self.taint[phantom] = set(self.taint[name])
        if name in self.bound_muts:
            self.bound_muts[phantom] = set(self.bound_muts[name])
        self.link_vars(phantom, name)
        for recvs in self.bound_muts.values():
            if name in recvs:
                recvs.add(phantom)
        self._bump()
        return phantom

    def contract_phantom(self, phantom: str) -> None:
        """Contracts a temporary phantom key while preserving bridged edges."""
        peers = self.component(phantom) - {phantom} - self.guarded
        for recvs in self.bound_muts.values():
            if phantom in recvs:
                recvs.discard(phantom)
                recvs.update(peers)
        self.reset_var(phantom)

    def _comp_bound_receivers(self, comp: ast.AST, alias_map: AliasMap = None) -> set[str]:
        cache_key = (id(comp), self.state_id, alias_cache_key(alias_map))
        cached = self.ctx.comp_recv_cache.get(cache_key)
        if cached is not None:
            return set(cached)
        inner, comp_vars, phantoms, _ = _eval_comp_inner(
            comp, self, None, alias_map, run_outer_iter=False)
        cur_map = filter_alias_map(alias_map, set(comp_vars))
        recvs = {
            r for p in comp_output_exprs(comp) for r in inner.bound_receivers(p, cur_map)
        }
        result = frozenset(
            phantoms.get(peer, peer) for recv in recvs
            for peer in inner.component(recv) - comp_vars - inner.guarded
        )
        self.ctx.comp_recv_cache[cache_key] = result
        return set(result)

    def bound_receivers(self, val: ast.AST, alias_map: AliasMap = None) -> set[str]:
        recvs: set[str] = set()
        stack: list[ast.AST] = [val]
        while stack:
            self.ctx.charge()
            sub = stack.pop()
            if isinstance(sub, COMP_NODES):
                recvs.update(self._comp_bound_receivers(sub, alias_map))
                continue
            recv_expr = _mutator_receiver_expr(sub, self, alias_map)
            if recv_expr is not None:
                for ref in trackable_refs(recv_expr, self.guarded):
                    root = resolve_alias(ref, alias_map)
                    recvs.update(self.component(root) - self.guarded)
            elif isinstance(sub, ast.Name):
                recvs.update(self.bound_muts.get(resolve_alias(sub.id, alias_map), ()))
            stack.extend(ast.iter_child_nodes(sub))
        return recvs


def _bind_comp_gen(
    inner: BuildTaintState, gen: ast.comprehension, comp_vars: set[str],
    phantoms: dict[str, str], alias_map: AliasMap = None,
) -> bool:
    tags = inner.expr_tags(gen.iter, alias_map)
    recvs = inner.bound_receivers(gen.iter, alias_map)
    raw_srcs = ({resolve_alias(r, alias_map) for r in free_name_refs(gen.iter)}
                - inner.guarded - {"getattr"})
    exp_srcs = {p for s in raw_srcs for p in inner.component(s) - inner.guarded - {"getattr"}}
    plain_tgts, mem_tgts = split_target_names(gen.target, inner, alias_map)
    targets = [name for name in plain_tgts if name not in inner.guarded]
    new_targets = [name for name in targets if name not in comp_vars]
    for name in new_targets:
        phantom = inner.stage_phantom(name)
        phantoms[phantom] = name
        if name in exp_srcs:
            exp_srcs.add(phantom)
        if name in recvs:
            recvs.add(phantom)
    comp_vars.update(new_targets)
    exp_srcs.difference_update(new_targets)
    recvs.difference_update(new_targets)
    for name in new_targets:
        inner.reset_var(name)
    mem_all = [resolve_alias(n, alias_map) for n in mem_tgts if n not in inner.guarded]
    all_targets = [*targets, *mem_all]
    changed = bool(new_targets)
    changed |= inner.add_taint(targets, tags)
    changed |= inner.add_container_taint(mem_all, tags)
    changed |= inner.add_bound_muts(all_targets, recvs)
    return changed | inner.link_all(all_targets, exp_srcs)


def _propagate_call_taint(
    node: ast.Call, taint_state: BuildTaintState, alias_map: AliasMap = None,
) -> bool:
    call_recvs = taint_state.bound_receivers(node.func, alias_map)
    recv_expr = _mutator_receiver_expr(node.func, taint_state, alias_map)
    if recv_expr is not None:
        refs = trackable_refs(recv_expr, taint_state.guarded)
        call_recvs.update(resolve_alias(ref, alias_map) for ref in refs)
    if not call_recvs:
        return False
    args = (*node.args, *(kw.value for kw in node.keywords))
    return taint_state.record_exprs_flow(call_recvs, args, alias_map, container=True)


def _eval_comp_inner(
    comp: ast.AST, taint_state: BuildTaintState, comp_states: _CompStates,
    alias_map: AliasMap = None, *, run_outer_iter: bool = True,
) -> tuple[BuildTaintState, frozenset[str], dict[str, str], bool]:
    assert isinstance(comp, COMP_NODES)
    taint_state.ctx.charge()
    changed = False
    if run_outer_iter:
        changed = propagate_expr_taint_once(
            comp.generators[0].iter, taint_state, comp_states, alias_map)
    cache_key = (id(comp), taint_state.state_id, alias_cache_key(alias_map))
    cached = taint_state.ctx.comp_inner_cache.get(cache_key)
    if cached is not None:
        c_inner, c_vars, c_phantoms, c_sub_states = cached
        if comp_states is not None:
            comp_states.update(c_sub_states)
        return c_inner, c_vars, c_phantoms, changed
    inner = taint_state.clone()
    comp_vars: set[str] = set()
    phantoms: dict[str, str] = {}
    local_states: dict[int, BuildTaintState] = {}
    _bind_comp_gen(inner, comp.generators[0], comp_vars, phantoms, alias_map)
    while True:
        inner.ctx.charge()
        step = False
        cur_map = filter_alias_map(alias_map, comp_vars)
        for idx, gen in enumerate(comp.generators):
            if idx > 0:
                step |= propagate_expr_taint_once(gen.iter, inner, local_states, cur_map)
                step |= _bind_comp_gen(inner, gen, comp_vars, phantoms, cur_map)
                cur_map = filter_alias_map(alias_map, comp_vars)
            for cond in gen.ifs:
                step |= propagate_expr_taint_once(cond, inner, local_states, cur_map)
        for part in comp_output_exprs(comp):
            step |= propagate_expr_taint_once(part, inner, local_states, cur_map)
        if not step:
            break
    frozen_vars = frozenset(comp_vars)
    taint_state.ctx.comp_inner_cache[cache_key] = (inner, frozen_vars, phantoms, local_states)
    if comp_states is not None:
        comp_states.update(local_states)
    return inner, frozen_vars, phantoms, changed


def _propagate_comp(
    comp: ast.AST, taint_state: BuildTaintState,
    comp_states: _CompStates, alias_map: AliasMap = None,
) -> bool:
    inner, comp_vars, phantoms, changed = _eval_comp_inner(
        comp, taint_state, comp_states, alias_map)
    if comp_states is not None:
        comp_states[id(comp)] = inner
    for name, tags in inner.taint.items():
        if name not in comp_vars:
            changed |= taint_state.add_taint((phantoms.get(name, name),), tags)
    for name, recvs in inner.bound_muts.items():
        if name not in comp_vars:
            mapped = {phantoms.get(r, r) for r in recvs - comp_vars}
            changed |= taint_state.add_bound_muts((phantoms.get(name, name),), mapped)
    for src in inner.links:
        if src not in comp_vars:
            changed |= taint_state.link_all(
                (phantoms.get(src, src),),
                (phantoms.get(d, d) for d in inner.component(src) - comp_vars))
    return changed


def propagate_expr_taint_once(
    node: ast.AST, taint_state: BuildTaintState,
    comp_states: _CompStates = None, alias_map: AliasMap = None,
) -> bool:
    """Single fixpoint step propagating per-comprehension and call taint."""
    changed = False
    stack: list[ast.AST] = [node]
    while stack:
        taint_state.ctx.charge()
        cur = stack.pop()
        if isinstance(cur, COMP_NODES):
            changed |= _propagate_comp(cur, taint_state, comp_states, alias_map)
            continue
        if isinstance(cur, ast.Call):
            changed |= _propagate_call_taint(cur, taint_state, alias_map)
        stack.extend(ast.iter_child_nodes(cur))
    return changed


__all__ = [
    "BuildTaintState", "COMP_NODES", "GETATTR_TAG", "LIST_MUTATORS", "free_name_refs",
    "propagate_expr_taint_once", "split_target_names", "target_container_roots",
]
