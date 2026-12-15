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
"""Pure zero-I/O deep-frozen datatypes and error builder for SMT oracle."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Final

from core.errors import FormalGateError
from lib.formal.smt_sexpr import (
    SmtAtom,
    SmtExpr,
    SmtList,
    sexpr_signature,
)

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)

ALLOWED_SMT_TOP_COMMANDS: Final[frozenset[str]] = frozenset({
    "assert",
    "check-sat",
    "declare-const",
    "declare-datatype",
    "declare-datatypes",
    "declare-fun",
    "declare-sort",
    "define-fun",
    "define-sort",
    "set-logic",
})


def gate_error(
    label: str,
    cmd: SmtList | None,
    msg: str,
    remediation: str | None = None,
) -> FormalGateError:
    """Builds a structured `FormalGateError` with optional source line/col."""
    details: dict[str, object] = {"label": label}
    if cmd is not None:
        loc = f"{label}:{cmd.line}:{cmd.col}"
        details["line"] = cmd.line
        details["col"] = cmd.col
    else:
        loc = label
    return FormalGateError(
        f"SMT oracle rejected {loc}: {msg}",
        remediation=(remediation or
                     "Inspect the SMT-LIB2 command referenced above."),
        details=details,
    )


def freeze_str_map(raw: Mapping[str, str]) -> Mapping[str, str]:
    """Deep-freezes a string-to-string mapping using MappingProxyType."""
    return MappingProxyType({str(k): str(v) for k, v in raw.items()})


def freeze_int_map(raw: Mapping[str, int]) -> Mapping[str, int]:
    """Deep-freezes a string-to-int mapping using MappingProxyType."""
    return MappingProxyType({str(k): int(v) for k, v in raw.items()})


@dataclass(frozen=True)
class SmtParam:
    """Typed formal parameter of an SMT-LIB2 `define-fun`."""

    name: str
    sort: SmtExpr

    @property
    def sort_str(self) -> str:
        """Canonical rendered representation of this parameter's sort."""
        return sexpr_signature(self.sort)


@dataclass(frozen=True)
class SmtDefineFun:
    """Parsed non-recursive `define-fun` declaration."""

    name: str
    params: tuple[SmtParam, ...]
    return_sort: SmtExpr
    body: SmtExpr
    raw_cmd: SmtList
    index: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "params", tuple(self.params))

    @property
    def return_sort_str(self) -> str:
        """Canonical rendered representation of the return sort."""
        return sexpr_signature(self.return_sort)

    @property
    def signature_str(self) -> str:
        """Parameter-name-erased signature `((S1 S2 ...) -> Ret)`."""
        args = " ".join(p.sort_str for p in self.params)
        return f"(({args}) -> {self.return_sort_str})"


@dataclass(frozen=True)
class SmtZeroArityDecl:
    """Parsed 0-arity `declare-const` or `declare-fun x () Sort`."""

    name: str
    sort: SmtExpr
    raw_cmd: SmtList
    is_const_syntax: bool
    index: int

    @property
    def sort_str(self) -> str:
        """Canonical rendered representation of the declared sort."""
        return sexpr_signature(self.sort)


@dataclass(frozen=True)
class SmtDatatypeCtor:
    """Parsed constructor of an algebraic `declare-datatype[s]` declaration."""

    name: str
    datatype_name: str
    arity: int
    selector_names: tuple[str, ...]
    field_sorts: tuple[SmtExpr, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "selector_names", tuple(self.selector_names))
        object.__setattr__(self, "field_sorts", tuple(self.field_sorts))


@dataclass(frozen=True)
class SmtParsedScript:
    """Deep-frozen validated structural AST of a 2-query SMT-LIB2 script."""

    label: str
    commands: tuple[SmtList, ...]
    logic: str | None
    check_sat_indices: tuple[int, int]
    decl_commands: tuple[SmtList, ...]
    pre_assertions: tuple[SmtList, ...]
    post_assertion: SmtList
    declared_sorts: frozenset[str]
    declared_datatypes: Mapping[str, tuple[SmtDatatypeCtor, ...]]
    declared_nullary_constructors: frozenset[str]
    constructor_arities: Mapping[str, int]
    selector_names: frozenset[str]
    enum_datatype_names: frozenset[str]
    zero_arity_decls: Mapping[str, SmtZeroArityDecl]
    zero_arity_order: tuple[str, ...]
    define_funs: Mapping[str, SmtDefineFun]
    define_fun_order: tuple[str, ...]
    sort_aliases: Mapping[str, SmtExpr] = field(
        default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        for attr in ("commands", "decl_commands", "pre_assertions",
                     "zero_arity_order", "define_fun_order"):
            object.__setattr__(self, attr, tuple(getattr(self, attr)))
        for attr in ("declared_sorts", "declared_nullary_constructors",
                     "selector_names", "enum_datatype_names"):
            object.__setattr__(self, attr, frozenset(getattr(self, attr)))
        dt_frozen = {k: tuple(v) for k, v in self.declared_datatypes.items()}
        object.__setattr__(self, "declared_datatypes",
                           MappingProxyType(dt_frozen))
        object.__setattr__(self, "constructor_arities",
                           freeze_int_map(self.constructor_arities))
        object.__setattr__(self, "zero_arity_decls",
                           MappingProxyType(dict(self.zero_arity_decls)))
        object.__setattr__(self, "define_funs",
                           MappingProxyType(dict(self.define_funs)))
        object.__setattr__(self, "sort_aliases",
                           MappingProxyType(dict(self.sort_aliases)))


def resolve_sort_alias(
        sort_expr: SmtExpr,
        script: SmtParsedScript,
        *,
        seen: frozenset[str] = frozenset(),
) -> SmtExpr:
    """Recursively expands zero-argument `(define-sort Alias () Target)`."""
    if isinstance(sort_expr, SmtAtom):
        if (sort_expr.kind == "symbol" and
                sort_expr.value in script.sort_aliases and
                sort_expr.value not in seen):
            return resolve_sort_alias(
                script.sort_aliases[sort_expr.value],
                script,
                seen=seen | {sort_expr.value},
            )
        return sort_expr
    if not sort_expr.items:
        return sort_expr
    head = sort_expr.items[0]
    if isinstance(head,
                  SmtAtom) and head.kind == "symbol" and head.value == "_":
        return sort_expr
    return SmtList(
        tuple(
            resolve_sort_alias(item, script, seen=seen)
            for item in sort_expr.items),
        sort_expr.line,
        sort_expr.col,
    )


def resolved_sort_str(sort_expr: SmtExpr, script: SmtParsedScript) -> str:
    """Canonical string of `sort_expr` with zero-arity aliases expanded."""
    return sexpr_signature(resolve_sort_alias(sort_expr, script))


def resolved_signature_str(fn_def: SmtDefineFun,
                           script: SmtParsedScript) -> str:
    """Signature `((S1 S2 ...) -> Ret)` after zero-arity alias resolution."""
    args = " ".join(resolved_sort_str(p.sort, script) for p in fn_def.params)
    ret = resolved_sort_str(fn_def.return_sort, script)
    return f"(({args}) -> {ret})"


@dataclass(frozen=True)
class SmtEnvironmentDigest:
    """Deep-frozen alpha-normalized cross-file environment digest."""

    declarations: tuple[str, ...]
    pre_assertions: tuple[str, ...]
    root_call_args: tuple[str, ...]
    negated_invariant: str
    shared_helpers: Mapping[str, str] = field(
        default_factory=lambda: MappingProxyType({}))
    step_fn: str = ""
    post_state_var: str = ""
    step_signature: str = ""
    sha256: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "declarations", tuple(self.declarations))
        object.__setattr__(self, "pre_assertions", tuple(self.pre_assertions))
        object.__setattr__(self, "root_call_args", tuple(self.root_call_args))
        object.__setattr__(self, "shared_helpers",
                           freeze_str_map(self.shared_helpers))


@dataclass(frozen=True)
class SmtDifferentialPair:
    """Input bundle representing a `Buggy.smt2` / `Fixed.smt2` pair."""

    buggy_source: str
    fixed_source: str
    step_fn: str
    post_state_var: str
    success_ctor: str | None = None
    allow_constant_state_reset: bool = False
    buggy_label: str = "Buggy.smt2"
    fixed_label: str = "Fixed.smt2"


@dataclass(frozen=True)
class SmtSyntaxVerdict:
    """Complete deep-frozen oracle verdict for one validated SMT-LIB2 script."""

    mode: str
    logic: str
    step_fn: str
    old_step_fn: str | None
    post_state_var: str | None
    old_post_var: str | None
    new_post_var: str | None
    param_names: tuple[str, ...]
    param_sorts: tuple[str, ...]
    return_sort: str
    root_call_args: tuple[str, ...]
    declared_nullary_constructors: frozenset[str]
    constructor_arities: Mapping[str, int]
    enum_datatype_names: frozenset[str]
    zero_arity_symbols: frozenset[str]
    check_sat_count: int
    is_constant_state_reset: bool
    has_domain_restriction: bool
    domain_restriction_reasons: tuple[str, ...]
    constrained_cardinality_params: tuple[str, ...]
    sensitivity_queries: Mapping[str, str]
    cardinality_queries: Mapping[str, str]
    progress_query: str | None
    environment_digest: SmtEnvironmentDigest | None
    private_helper_names: frozenset[str]
    shared_helper_names: frozenset[str]

    def __post_init__(self) -> None:
        for attr in ("param_names", "param_sorts", "root_call_args",
                     "domain_restriction_reasons",
                     "constrained_cardinality_params"):
            object.__setattr__(self, attr, tuple(getattr(self, attr)))
        for attr in ("declared_nullary_constructors", "enum_datatype_names",
                     "zero_arity_symbols", "private_helper_names",
                     "shared_helper_names"):
            object.__setattr__(self, attr, frozenset(getattr(self, attr)))
        object.__setattr__(self, "constructor_arities",
                           freeze_int_map(self.constructor_arities))
        object.__setattr__(self, "sensitivity_queries",
                           freeze_str_map(self.sensitivity_queries))
        object.__setattr__(self, "cardinality_queries",
                           freeze_str_map(self.cardinality_queries))


@dataclass(frozen=True)
class SmtDifferentialPairVerdict:
    """Deep-frozen oracle verdict covering both `Buggy` and `Fixed` scripts."""

    buggy: SmtSyntaxVerdict
    fixed: SmtSyntaxVerdict
    environment_digest: SmtEnvironmentDigest
    is_constant_state_reset: bool
    has_domain_restriction: bool
    buggy_sensitivity_query: str | None = None
