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
"""Pure zero-I/O TLC `.cfg` parser, obligation checker, and renderer."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Final

from core.errors import FormalGateError
from lib.formal.tlc_lexer import (
    TlaToken,
    strip_tla_comments,
    tokenize_tla,
    update_bracket_depth,
)

__PURE_ZERO_IO__: Final[bool] = True

_EXTRA_DIRECTIVE_NAMES: Final[frozenset[str]] = frozenset(
    "ALIAS POSTCONDITION TERMINAL TYPE TYPE_CONSTRAINT".split())
_CFG_DIRECTIVES: Final[frozenset[str]] = frozenset(
    "ACTION_CONSTRAINT ACTION_CONSTRAINTS CHECK_DEADLOCK CONSTANT CONSTANTS "
    "CONSTRAINT CONSTRAINTS INIT INVARIANT INVARIANTS NEXT PROPERTIES "
    "PROPERTY SPECIFICATION SYMMETRY VIEW".split()) | _EXTRA_DIRECTIVE_NAMES

META_TARGETS: Final[frozenset[str]] = frozenset(
    {"Assert", "DEADLOCK", "PROPERTY", "Temporal"})


def _freeze_extra(
    raw: Mapping[str, Sequence[str]],) -> Mapping[str, tuple[str, ...]]:
    return MappingProxyType({str(k): tuple(v) for k, v in raw.items()})


@dataclass(frozen=True)
class TlcCfgSpec:
    """Deep-frozen parsed representation of a TLC `.cfg` file.

    `constants` stores normalized comparison strings (`"<op> <toks>"`);
    `raw_constants` preserves original spacing (`-1`, `[model value]`, `M!Op`)
    for rendering companion `.cfg` files without syntax distortion.
    `extra_directives` stores parsed identifier operands for auxiliary TLC
    directives (`ALIAS`, `POSTCONDITION`, `TERMINAL`, `TYPE`,
    `TYPE_CONSTRAINT`) so differential checks detect silent modifications and
    `render_companion_cfg` preserves them verbatim.
    """

    specification: str | None = None
    init_op: str | None = None
    next_op: str | None = None
    invariants: tuple[str, ...] = ()
    properties: tuple[str, ...] = ()
    constants: Mapping[str, str] = field(
        default_factory=lambda: MappingProxyType({}))
    raw_constants: Mapping[str, str] = field(
        default_factory=lambda: MappingProxyType({}))
    constraints: tuple[str, ...] = ()
    action_constraints: tuple[str, ...] = ()
    symmetry: str | None = None
    check_deadlock: bool | None = None
    views: tuple[str, ...] = ()
    extra_directives: Mapping[str, tuple[str, ...]] = field(
        default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        for attr in ("invariants", "properties", "constraints",
                     "action_constraints", "views"):
            object.__setattr__(self, attr, tuple(getattr(self, attr)))
        object.__setattr__(
            self, "constants",
            MappingProxyType({
                str(k): str(v) for k, v in self.constants.items()
            }))
        raw_map = (self.raw_constants if self.raw_constants else self.constants)
        object.__setattr__(
            self, "raw_constants",
            MappingProxyType({
                str(k): str(v) for k, v in raw_map.items()
            }))
        object.__setattr__(self, "extra_directives",
                           _freeze_extra(self.extra_directives))


def _is_top_directive(tok: TlaToken, tokens: tuple[TlaToken, ...], idx: int,
                      depth: int) -> bool:
    if depth != 0 or tok.kind != "IDENT" or tok.value not in _CFG_DIRECTIVES:
        return False
    return not (idx + 1 < len(tokens) and tokens[idx + 1].value in ("=", "<-"))


def _read_single(tokens: tuple[TlaToken, ...], idx: int, directive: str,
                 source: str) -> tuple[str, int]:
    if idx >= len(tokens):
        raise FormalGateError(
            f"{source}: empty {directive} directive.",
            remediation=f"Provide an identifier after {directive}.",
            details={
                "source": source,
                "directive": directive
            })
    tok = tokens[idx]
    if tok.kind != "IDENT":
        raise FormalGateError(
            f"{source}:{tok.line}:{tok.col}: unexpected token {tok.value!r} "
            f"in {directive}.",
            remediation=f"Use a valid TLA+ operator identifier for {directive}.",
            details={
                "source": source,
                "directive": directive
            })
    if idx + 1 < len(tokens) and not _is_top_directive(tokens[idx + 1], tokens,
                                                       idx + 1, 0):
        extra = tokens[idx + 1]
        raise FormalGateError(
            f"{source}:{extra.line}:{extra.col}: {directive} expects 1 "
            f"identifier, got extra token {extra.value!r}.",
            remediation=f"Supply exactly one identifier to {directive}.",
            details={
                "source": source,
                "directive": directive
            })
    return tok.value, idx + 1


def _read_ident_run(tokens: tuple[TlaToken, ...], idx: int, directive: str,
                    source: str) -> tuple[list[str], int]:
    out: list[str] = []
    while idx < len(tokens) and not _is_top_directive(tokens[idx], tokens, idx,
                                                      0):
        tok = tokens[idx]
        if tok.kind != "IDENT":
            raise FormalGateError(
                f"{source}:{tok.line}:{tok.col}: unexpected token "
                f"{tok.value!r} in {directive}.",
                remediation=f"List only identifiers inside {directive}.",
                details={
                    "source": source,
                    "directive": directive
                })
        out.append(tok.value)
        idx += 1
    if not out:
        raise FormalGateError(
            f"{source}: empty {directive} directive.",
            remediation=f"Provide at least one identifier after {directive}.",
            details={
                "source": source,
                "directive": directive
            })
    return out, idx


def _parse_constant_run(
    stripped: str,
    tokens: tuple[TlaToken, ...],
    idx: int,
    constants: dict[str, str],
    raw_constants: dict[str, str],
    source: str,
) -> int:
    """State-machine CONSTANT[S] parser keeping RHS directive names intact."""
    parsed_any = False
    while idx < len(tokens):
        if tokens[idx].value == ",":
            idx += 1
            continue
        if parsed_any and _is_top_directive(tokens[idx], tokens, idx, 0):
            break
        tok = tokens[idx]
        if tok.kind != "IDENT":
            raise FormalGateError(
                f"{source}:{tok.line}:{tok.col}: unexpected token "
                f"{tok.value!r} in CONSTANT[S].",
                remediation="Use `Name = Expr` or `Name <- Expr` entries.",
                details={
                    "source": source,
                    "token": tok.value
                })
        name = tok.value
        if idx + 1 >= len(tokens) or tokens[idx + 1].value not in ("=", "<-"):
            raise FormalGateError(
                f"{source}:{tok.line}:{tok.col}: expected '=' or '<-' after "
                f"constant {name!r}.",
                remediation=f"Bind constant {name!r} with '=' or '<-'.",
                details={
                    "source": source,
                    "constant": name
                })
        op_tok = tokens[idx + 1]
        j, depth = idx + 2, 0
        rhs: list[TlaToken] = []
        while j < len(tokens):
            cur = tokens[j]
            if depth == 0 and rhs:
                if _is_top_directive(cur, tokens, j, 0):
                    break
                if (cur.kind == "IDENT" and j + 1 < len(tokens) and
                        tokens[j + 1].value in ("=", "<-")):
                    break
                if cur.value == ",":
                    j += 1
                    break
            rhs.append(cur)
            depth = update_bracket_depth(cur, depth)
            j += 1
        if not rhs:
            raise FormalGateError(
                f"{source}:{tok.line}:{tok.col}: missing RHS for constant "
                f"{name!r}.",
                remediation=f"Provide a value/operator RHS for {name!r}.",
                details={
                    "source": source,
                    "constant": name
                })
        norm_rhs = f"{op_tok.value} " + " ".join(t.value for t in rhs)
        raw_rhs = f"{op_tok.value} " + stripped[rhs[0].start:rhs[-1].end].strip(
        )
        prev = constants.get(name)
        if prev is not None and prev != norm_rhs:
            raise FormalGateError(
                f"{source}:{tok.line}:{tok.col}: conflicting bindings for "
                f"constant {name!r}: {prev!r} vs {norm_rhs!r}.",
                remediation=f"Keep a single binding for constant {name!r}.",
                details={
                    "source": source,
                    "constant": name
                })
        constants[name] = norm_rhs
        raw_constants[name] = raw_rhs
        parsed_any = True
        idx = j
    if not parsed_any:
        raise FormalGateError(
            f"{source}: empty CONSTANT[S] directive.",
            remediation="Add at least one `Name = Expr` or `Name <- Expr`.",
            details={
                "source": source,
                "directive": "CONSTANT"
            })
    return idx


def _set_unique(cur: str | None, val: str, directive: str, source: str) -> str:
    if cur is not None and cur != val:
        raise FormalGateError(
            f"{source}: conflicting duplicate {directive} "
            f"({cur!r} vs {val!r}).",
            remediation=f"Declare {directive} only once in {source}.",
            details={
                "source": source,
                "directive": directive
            })
    return val


def parse_tlc_cfg(text: str, *, source_name: str = "<cfg>") -> TlcCfgSpec:
    """Parses a TLC `.cfg` sequentially after string/comment stripping."""
    stripped = strip_tla_comments(text, source_name=source_name)
    tokens = tokenize_tla(stripped,
                          source_name=source_name,
                          already_stripped=True)
    if not tokens:
        return TlcCfgSpec()
    spec_name: str | None = None
    init_op: str | None = None
    next_op: str | None = None
    invs: list[str] = []
    props: list[str] = []
    consts: dict[str, str] = {}
    raw_consts: dict[str, str] = {}
    constraints: list[str] = []
    act_constraints: list[str] = []
    symmetry: str | None = None
    check_deadlock: bool | None = None
    views: list[str] = []
    extra: dict[str, list[str]] = {}
    buckets = {
        "INVARIANT": invs,
        "INVARIANTS": invs,
        "PROPERTY": props,
        "PROPERTIES": props,
        "CONSTRAINT": constraints,
        "CONSTRAINTS": constraints,
        "ACTION_CONSTRAINT": act_constraints,
        "ACTION_CONSTRAINTS": act_constraints,
        "VIEW": views,
    }
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok.kind != "IDENT" or tok.value not in _CFG_DIRECTIVES:
            raise FormalGateError(
                f"{source_name}:{tok.line}:{tok.col}: unexpected token "
                f"{tok.value!r} before first .cfg directive.",
                remediation="Start each .cfg section with a TLC keyword.",
                details={
                    "source": source_name,
                    "token": tok.value
                })
        dname = tok.value
        idx += 1
        if dname == "SPECIFICATION":
            val, idx = _read_single(tokens, idx, dname, source_name)
            spec_name = _set_unique(spec_name, val, dname, source_name)
        elif dname == "INIT":
            val, idx = _read_single(tokens, idx, dname, source_name)
            init_op = _set_unique(init_op, val, dname, source_name)
        elif dname == "NEXT":
            val, idx = _read_single(tokens, idx, dname, source_name)
            next_op = _set_unique(next_op, val, dname, source_name)
        elif dname == "SYMMETRY":
            val, idx = _read_single(tokens, idx, dname, source_name)
            symmetry = _set_unique(symmetry, val, dname, source_name)
        elif dname in ("CONSTANT", "CONSTANTS"):
            idx = _parse_constant_run(stripped, tokens, idx, consts, raw_consts,
                                      source_name)
        elif dname == "CHECK_DEADLOCK":
            raw, idx = _read_single(tokens, idx, dname, source_name)
            flag_s = raw.upper()
            if flag_s not in ("TRUE", "FALSE"):
                raise FormalGateError(
                    f"{source_name}: CHECK_DEADLOCK must be TRUE or FALSE, "
                    f"got {flag_s!r}.",
                    remediation="Set CHECK_DEADLOCK to TRUE or FALSE.",
                    details={
                        "source": source_name,
                        "value": flag_s
                    })
            flag = flag_s == "TRUE"
            if check_deadlock is not None and check_deadlock != flag:
                raise FormalGateError(
                    f"{source_name}: conflicting duplicate CHECK_DEADLOCK "
                    f"({check_deadlock} vs {flag}).",
                    remediation="Declare CHECK_DEADLOCK only once.",
                    details={"source": source_name})
            check_deadlock = flag
        elif dname in buckets:
            vals, idx = _read_ident_run(tokens, idx, dname, source_name)
            buckets[dname].extend(vals)
        else:
            vals, idx = _read_ident_run(tokens, idx, dname, source_name)
            extra.setdefault(dname, []).extend(vals)
    return TlcCfgSpec(
        specification=spec_name,
        init_op=init_op,
        next_op=next_op,
        invariants=tuple(dict.fromkeys(invs)),
        properties=tuple(dict.fromkeys(props)),
        constants=consts,
        raw_constants=raw_consts,
        constraints=tuple(dict.fromkeys(constraints)),
        action_constraints=tuple(dict.fromkeys(act_constraints)),
        symmetry=symmetry,
        check_deadlock=check_deadlock,
        views=tuple(dict.fromkeys(views)),
        extra_directives={
            k: tuple(dict.fromkeys(v)) for k, v in extra.items()
        },
    )


def extract_constant_overrides(cfg: TlcCfgSpec) -> dict[str, tuple[str, ...]]:
    """Maps `Op <- Expr` constant override LHS names to RHS identifiers."""
    out: dict[str, tuple[str, ...]] = {}
    for name, binding in cfg.constants.items():
        if not binding.startswith("<- "):
            continue
        toks = tokenize_tla(binding[3:], already_stripped=True)
        # Skip `[model value]` literals whose brackets contain non-operator tags.
        if toks and toks[0].value == "[":
            continue
        idents = tuple(dict.fromkeys(
            t.value for t in toks if t.kind == "IDENT"))
        if idents:
            out[name] = idents
    return out
