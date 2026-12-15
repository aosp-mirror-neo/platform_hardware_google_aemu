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
"""Pure zero-I/O SMT-LIB2 top-level command extractor and allowlist checker."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Final

from lib.formal.smt_lexer import parse_smtlib2
from lib.formal.smt_sexpr import (
    SmtAtom,
    SmtExpr,
    SmtList,
    collect_named_annotation_labels,
    collect_raw_symbols,
    strip_named_annotations,
    symbol_name,
)
from lib.formal.smt_types import (
    ALLOWED_SMT_TOP_COMMANDS,
    SmtDatatypeCtor,
    SmtDefineFun,
    SmtParam,
    SmtParsedScript,
    SmtZeroArityDecl,
    gate_error,
)

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)

_MAX_ARITY_DIGITS: Final[int] = 9
_ALLOWLIST_REM: Final[str] = (
    "Use only commands in ALLOWED_SMT_TOP_COMMANDS "
    "(e.g., declare-const, declare-fun () Sort, define-fun, assert, "
    "check-sat).")


def _require_sym(expr: SmtExpr, label: str, cmd: SmtList, what: str) -> str:
    name = symbol_name(expr)
    if name is None:
        raise gate_error(label, cmd, f"expected symbol for {what}.",
                         f"Replace the {what} token with a bare symbol.")
    return name


def _parse_arity_numeral(tok: SmtExpr, label: str, cmd: SmtList,
                         what: str) -> int:
    if not (isinstance(tok, SmtAtom) and tok.kind == "numeral"):
        raise gate_error(label, cmd, f"{what} arity must be a numeral.",
                         f"Supply a non-negative integer numeral for {what}.")
    if len(tok.value) > _MAX_ARITY_DIGITS:
        raise gate_error(
            label, cmd,
            f"{what} arity numeral exceeds {_MAX_ARITY_DIGITS} digits.",
            f"Use a bounded integer numeral for {what} arity.")
    return int(tok.value)


@dataclass
class _ParseAccum:
    label: str
    logic: str | None = None
    decl_commands: list[SmtList] = field(default_factory=list)
    pre_assertions: list[SmtList] = field(default_factory=list)
    sorts: set[str] = field(default_factory=set)
    sort_aliases: dict[str, SmtExpr] = field(default_factory=dict)
    datatypes: dict[str, tuple[SmtDatatypeCtor,
                               ...]] = field(default_factory=dict)
    nullary: set[str] = field(default_factory=set)
    arities: dict[str, int] = field(default_factory=dict)
    selectors: set[str] = field(default_factory=set)
    enums: set[str] = field(default_factory=set)
    zero_decls: dict[str, SmtZeroArityDecl] = field(default_factory=dict)
    zero_order: list[str] = field(default_factory=list)
    define_funs: dict[str, SmtDefineFun] = field(default_factory=dict)
    define_order: list[str] = field(default_factory=list)
    used_values: set[str] = field(default_factory=set)

    def claim_value(self, name: str, cmd: SmtList) -> None:
        if name in self.used_values or name in self.arities:
            raise gate_error(
                self.label, cmd, f"duplicate symbol declaration {name!r}.",
                f"Rename or remove the duplicate declaration for {name!r}.")
        self.used_values.add(name)

    def claim_sort(self, name: str, cmd: SmtList) -> None:
        if name in self.sorts or name in self.datatypes:
            raise gate_error(
                self.label, cmd, f"duplicate sort {name!r}.",
                f"Rename or remove the duplicate sort declaration {name!r}.")
        self.sorts.add(name)


def _parse_datatype_body(
        dt_name: str, arity: int, decl_expr: SmtExpr, label: str,
        cmd: SmtList) -> tuple[tuple[SmtDatatypeCtor, ...], bool]:
    dt_rem = f"Check constructor list syntax for datatype {dt_name!r}."
    if not isinstance(decl_expr, SmtList) or not decl_expr.items:
        raise gate_error(label, cmd,
                         f"malformed datatype declaration for {dt_name!r}.",
                         dt_rem)
    ctor_list: SmtList = decl_expr
    is_param = arity > 0
    if symbol_name(decl_expr.items[0]) == "par":
        if (len(decl_expr.items) != 3 or
                not isinstance(decl_expr.items[1], SmtList) or
                not isinstance(decl_expr.items[2], SmtList)):
            raise gate_error(
                label, cmd,
                f"malformed (par ...) datatype declaration for {dt_name!r}.",
                dt_rem)
        is_param = True
        ctor_list = decl_expr.items[2]
    if not ctor_list.items:
        raise gate_error(
            label, cmd, f"datatype {dt_name!r} must declare >= 1 constructor.",
            dt_rem)
    ctors: list[SmtDatatypeCtor] = []
    for raw_ctor in ctor_list.items:
        if not isinstance(raw_ctor, SmtList) or not raw_ctor.items:
            raise gate_error(
                label, cmd,
                f"datatype {dt_name!r} constructor must be parenthesized.",
                dt_rem)
        cname = _require_sym(raw_ctor.items[0], label, cmd,
                             f"{dt_name} constructor name")
        sels: list[str] = []
        sorts: list[SmtExpr] = []
        for sel_expr in raw_ctor.items[1:]:
            if not isinstance(sel_expr, SmtList) or len(sel_expr.items) != 2:
                raise gate_error(
                    label, cmd, f"malformed selector in constructor {cname!r}.",
                    "Write each selector field as (<name> <Sort>).")
            sels.append(_require_sym(sel_expr.items[0], label, cmd, "selector"))
            sorts.append(sel_expr.items[1])
        ctors.append(
            SmtDatatypeCtor(cname, dt_name, len(sels), tuple(sels),
                            tuple(sorts)))
    is_enum = (not is_param) and all(c.arity == 0 for c in ctors)
    return tuple(ctors), is_enum


def _register_datatype(acc: _ParseAccum, dt_name: str, arity: int,
                       decl_expr: SmtExpr, cmd: SmtList) -> None:
    acc.claim_sort(dt_name, cmd)
    ctors, is_enum = _parse_datatype_body(dt_name, arity, decl_expr, acc.label,
                                          cmd)
    acc.datatypes[dt_name] = ctors
    if is_enum:
        acc.enums.add(dt_name)
    for ctor in ctors:
        if ctor.name in acc.arities or ctor.name in acc.used_values:
            raise gate_error(acc.label, cmd,
                             f"duplicate constructor name {ctor.name!r}.",
                             "Use unique names for all datatype constructors.")
        acc.arities[ctor.name] = ctor.arity
        if ctor.arity == 0:
            acc.nullary.add(ctor.name)
        acc.selectors.update(ctor.selector_names)


def _parse_sorted_vars(expr: SmtExpr, label: str, cmd: SmtList,
                       context: str) -> tuple[SmtParam, ...]:
    if not isinstance(expr, SmtList):
        raise gate_error(label, cmd, f"{context} parameter list must be (...).",
                         "Wrap parameters as ((p1 Sort1) ...).")
    seen: set[str] = set()
    params: list[SmtParam] = []
    for item in expr.items:
        if not isinstance(item, SmtList) or len(item.items) != 2:
            raise gate_error(label, cmd, f"malformed parameter in {context}.",
                             "Write each parameter as (<name> <Sort>).")
        p_name = _require_sym(item.items[0], label, cmd, "parameter name")
        if p_name in seen:
            raise gate_error(label, cmd,
                             f"duplicate parameter {p_name!r} in {context}.",
                             "Use unique parameter names inside define-fun.")
        seen.add(p_name)
        params.append(SmtParam(p_name, item.items[1]))
    return tuple(params)


def _dispatch_pre_command(acc: _ParseAccum, idx: int, cmd: SmtList) -> None:
    head = symbol_name(cmd.items[0])
    lbl = acc.label
    if head == "set-logic":
        if acc.logic is not None:
            raise gate_error(lbl, cmd, "duplicate (set-logic ...) command.",
                             "Emit at most one (set-logic ...) before #1.")
        if len(cmd.items) != 2:
            raise gate_error(lbl, cmd, "(set-logic ...) expects 1 logic name.",
                             "Use (set-logic ALL).")
        acc.logic = _require_sym(cmd.items[1], lbl, cmd, "logic name")
        acc.decl_commands.append(cmd)
    elif head == "declare-sort":
        if len(cmd.items) != 3:
            raise gate_error(lbl, cmd,
                             "(declare-sort ...) expects name and arity.",
                             "Use (declare-sort <Name> <arity>).")
        sname = _require_sym(cmd.items[1], lbl, cmd, "sort name")
        _parse_arity_numeral(cmd.items[2], lbl, cmd, "declare-sort")
        acc.claim_sort(sname, cmd)
        acc.decl_commands.append(cmd)
    elif head == "define-sort":
        if len(cmd.items) != 4 or not isinstance(cmd.items[2], SmtList):
            raise gate_error(
                lbl, cmd, "(define-sort ...) expects name, params, and sort.",
                "Use (define-sort <Name> (<p>...) <Sort>).")
        sname = _require_sym(cmd.items[1], lbl, cmd, "sort alias name")
        for p in cmd.items[2].items:
            _require_sym(p, lbl, cmd, "sort parameter")
        acc.claim_sort(sname, cmd)
        if not cmd.items[2].items:
            acc.sort_aliases[sname] = cmd.items[3]
        acc.decl_commands.append(cmd)
    elif head == "declare-datatype":
        if len(cmd.items) != 3:
            raise gate_error(lbl, cmd,
                             "(declare-datatype ...) expects name and body.",
                             "Use (declare-datatype <Name> ((<Ctor>)...)).")
        dname = _require_sym(cmd.items[1], lbl, cmd, "datatype name")
        _register_datatype(acc, dname, 0, cmd.items[2], cmd)
        acc.decl_commands.append(cmd)
    elif head == "declare-datatypes":
        if (len(cmd.items) != 3 or not isinstance(cmd.items[1], SmtList) or
                not isinstance(cmd.items[2], SmtList)):
            raise gate_error(lbl, cmd,
                             "(declare-datatypes ...) expects two lists.",
                             "Provide matching sort-decl and body lists.")
        sdecls, bodies = cmd.items[1].items, cmd.items[2].items
        if not sdecls or len(sdecls) != len(bodies):
            raise gate_error(lbl, cmd,
                             "(declare-datatypes ...) list length mismatch.",
                             "Match sort-decl count to datatype body count.")
        for sdecl, body_expr in zip(sdecls, bodies):
            if not isinstance(sdecl, SmtList) or len(sdecl.items) != 2:
                raise gate_error(
                    lbl, cmd,
                    "declare-datatypes sort entry must be (Name arity).",
                    "Write each entry as (<Name> <arity>).")
            dname = _require_sym(sdecl.items[0], lbl, cmd, "datatype name")
            arity = _parse_arity_numeral(sdecl.items[1], lbl, cmd,
                                         f"datatype {dname!r}")
            _register_datatype(acc, dname, arity, body_expr, cmd)
        acc.decl_commands.append(cmd)
    elif head == "declare-const":
        if len(cmd.items) != 3:
            raise gate_error(lbl, cmd,
                             "(declare-const ...) expects name and sort.",
                             "Use (declare-const <name> <Sort>).")
        cname = _require_sym(cmd.items[1], lbl, cmd, "constant name")
        acc.claim_value(cname, cmd)
        acc.zero_decls[cname] = SmtZeroArityDecl(cname, cmd.items[2], cmd, True,
                                                 idx)
        acc.zero_order.append(cname)
        acc.decl_commands.append(cmd)
    elif head == "declare-fun":
        if len(cmd.items) != 4 or not isinstance(cmd.items[2], SmtList):
            raise gate_error(
                lbl, cmd, "(declare-fun ...) expects name, (), return sort.",
                "Only 0-arity (declare-fun <name> () <Sort>) is allowed.")
        fname = _require_sym(cmd.items[1], lbl, cmd, "constant name")
        if cmd.items[2].items:
            raise gate_error(
                lbl, cmd, f"uninterpreted function {fname!r} has arity "
                f"{len(cmd.items[2].items)}; only 0-arity declarations "
                "(declare-const / declare-fun () Sort) are permitted.",
                "Replace uninterpreted n-ary functions with define-fun.")
        acc.claim_value(fname, cmd)
        acc.zero_decls[fname] = SmtZeroArityDecl(fname, cmd.items[3], cmd,
                                                 False, idx)
        acc.zero_order.append(fname)
        acc.decl_commands.append(cmd)
    elif head == "define-fun":
        if len(cmd.items) != 5:
            raise gate_error(
                lbl, cmd,
                "(define-fun ...) expects name, params, return sort, body.",
                "Use (define-fun <name> ((<p> <S>)...) <Ret> <body>).")
        fname = _require_sym(cmd.items[1], lbl, cmd, "function name")
        acc.claim_value(fname, cmd)
        params = _parse_sorted_vars(cmd.items[2], lbl, cmd,
                                    f"define-fun {fname!r}")
        acc.define_funs[fname] = SmtDefineFun(fname, params, cmd.items[3],
                                              cmd.items[4], cmd, idx)
        acc.define_order.append(fname)
    elif head == "assert":
        if len(cmd.items) != 2:
            raise gate_error(lbl, cmd,
                             "(assert ...) expects exactly 1 term argument.",
                             "Pass a single Boolean term to (assert ...).")
        acc.pre_assertions.append(cmd)
    else:
        raise gate_error(lbl, cmd, f"unhandled top-level command {head!r}.",
                         _ALLOWLIST_REM)


def _check_named_annotations(
    commands: tuple[SmtList, ...],
    acc: _ParseAccum,
    label: str,
) -> None:
    """Rejects `:named` label collisions and any cross-assertion alias use."""
    named_labels = collect_named_annotation_labels(commands, label=label)
    if not named_labels:
        return
    declared = acc.used_values | set(acc.arities)
    clashes = sorted(named_labels & declared)
    if clashes:
        raise gate_error(
            label, None,
            f"':named' label(s) {clashes!r} collide with declared symbols.",
            "Give each :named annotation a fresh, unreferenced label.")
    for cmd in commands:
        refs = collect_raw_symbols(strip_named_annotations(cmd))
        leaked = sorted(named_labels & refs)
        if leaked:
            raise gate_error(
                label, cmd,
                f"referenced ':named' label(s) {leaked!r} are forbidden "
                "(prevents alias hijacking across assertions).",
                "Remove references to :named labels or express the predicate "
                "explicitly via define-fun.")


def extract_parsed_script(source: str,
                          *,
                          label: str = "<smt>") -> SmtParsedScript:
    """Parses and validates structural allowlist & 2-`check-sat` invariants."""
    commands = parse_smtlib2(source, label=label)
    check_indices: list[int] = []
    for idx, cmd in enumerate(commands):
        head = _require_sym(cmd.items[0], label, cmd, "command head")
        if head not in ALLOWED_SMT_TOP_COMMANDS:
            raise gate_error(
                label, cmd,
                f"command {head!r} is outside ALLOWED_SMT_TOP_COMMANDS.",
                _ALLOWLIST_REM)
        if head == "check-sat":
            if len(cmd.items) != 1:
                raise gate_error(label, cmd, "(check-sat) takes 0 arguments.",
                                 "Use bare (check-sat) with no arguments.")
            check_indices.append(idx)
    if len(check_indices) != 2:
        raise gate_error(
            label, None, f"expected exact total (check-sat) count == 2, found "
            f"{len(check_indices)}.",
            "Emit precondition (check-sat), one negated goal (assert ...), "
            "and final (check-sat).")
    cs1, cs2 = check_indices[0], check_indices[1]
    if cs2 != len(commands) - 1:
        raise gate_error(
            label, commands[cs2 + 1],
            "found trailing command(s) after (check-sat) #2; expected 0.",
            "Remove all commands after the second (check-sat).")
    if cs2 - cs1 != 2:
        raise gate_error(
            label, commands[cs1],
            f"expected literally 1 top-level (assert ...) between "
            f"(check-sat) #1 and #2, found {cs2 - cs1 - 1}.",
            "Place exactly one (assert <negated_goal>) between the two "
            "(check-sat) calls.")
    post_cmd = commands[cs1 + 1]
    if symbol_name(post_cmd.items[0]) != "assert" or len(post_cmd.items) != 2:
        raise gate_error(
            label, post_cmd,
            "the sole command between (check-sat) #1 and #2 must be "
            "a single-argument (assert <term>).",
            "Replace the command between check-sat #1 and #2 with (assert ...)."
        )
    acc = _ParseAccum(label=label)
    for idx in range(cs1):
        _dispatch_pre_command(acc, idx, commands[idx])
    _check_named_annotations(commands, acc, label)
    return SmtParsedScript(
        label=label,
        commands=commands,
        logic=acc.logic,
        check_sat_indices=(cs1, cs2),
        decl_commands=tuple(acc.decl_commands),
        pre_assertions=tuple(acc.pre_assertions),
        post_assertion=post_cmd,
        declared_sorts=frozenset(acc.sorts),
        declared_datatypes=acc.datatypes,
        declared_nullary_constructors=frozenset(acc.nullary),
        constructor_arities=acc.arities,
        selector_names=frozenset(acc.selectors),
        enum_datatype_names=frozenset(acc.enums),
        zero_arity_decls=acc.zero_decls,
        zero_arity_order=tuple(acc.zero_order),
        define_funs=acc.define_funs,
        define_fun_order=tuple(acc.define_order),
        sort_aliases=acc.sort_aliases,
    )
