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
"""Pure zero-I/O shared GNU flag scanner and `WrapperOptionSpec` consumer.

Internal helper module; downstream callers should import via
`core.shell_wrappers`. Reused by both `consume_option_wrapper` and
`consume_sudo_wrapper` so long options, short clusters, missing operands, and
fail-closed checks stay unified.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Final

from core.shell_wrappers_specs import (
    ChdirOp,
    DECIMAL_INT_RE,
    EnvOp,
    EnvOpKind,
    NEGATIVE_INT_FLAG_RE,
    WrapperOptionSpec,
    WrapperStep,
)
from core.shell_wrappers_tokens import (
    Tok,
    UnwrapState,
    consume_inline_assignments_checked,
    effective_path_text,
    read_next_operand,
)

__PURE_ZERO_IO__: Final[bool] = True

# Callback `(flag_name, value_literal, value_raw, is_dynamic, token_raw)`.
FlagEventHandler = Callable[[str, str | None, str, bool, str], None]


@dataclass(frozen=True, slots=True)
class GnuFlagSchema:
    """Normalized flag sets passed to `scan_gnu_flag_tokens`."""

    name: str
    bool_flags: frozenset[str]
    short_bool_chars: frozenset[str]
    value_flags: frozenset[str]
    short_value_chars: frozenset[str]
    optional_eq_flags: frozenset[str] = frozenset()
    indirect_flags: frozenset[str] = frozenset()
    indirect_short_chars: frozenset[str] = frozenset()
    accepts_double_dash: bool = True
    accepts_bare_dash: bool = False
    accepts_negative_int: bool = False
    stop_on_dynamic_error: bool = False


def scan_gnu_flag_tokens(
    items: Sequence[Tok],
    start: int,
    schema: GnuFlagSchema,
    st: UnwrapState,
    *,
    flags_out: list[str],
    consumed_out: list[str],
    on_flag: FlagEventHandler,
    on_missing: Callable[[str], None] | None = None,
    posix: bool = True,
) -> tuple[int, bool, bool]:
    """Scans leading GNU options starting at `start + 1`.

    Returns `(next_pos, ok, saw_double_dash)`. On unknown flags or missing
    required operands, records a fail-closed reason on `st` and returns
    `(start, False, False)`.
    """
    pos = start + 1
    n = len(items)
    saw_dd = False
    while pos < n:
        tok = items[pos]
        if tok.has_dynamic or tok.literal is None:
            if schema.stop_on_dynamic_error:
                st.had_dynamic_operand = True
                st.flag_indirect(
                    f"Dynamic pre-'--' token {tok.raw!r} on {schema.name!r} "
                    "may hide options.")
                return (start, False, False)
            break
        lit = tok.literal
        if lit == "-" and schema.accepts_bare_dash:
            flags_out.append("-")
            consumed_out.append(tok.raw)
            on_flag("-", None, "", False, tok.raw)
            pos += 1
            continue
        if not lit.startswith("-") or lit == "-":
            break
        if lit == "--" and schema.accepts_double_dash:
            flags_out.append("--")
            consumed_out.append(tok.raw)
            saw_dd = True
            pos += 1
            break
        if schema.accepts_negative_int and NEGATIVE_INT_FLAG_RE.match(lit):
            flags_out.append(lit)
            consumed_out.append(tok.raw)
            pos += 1
            continue
        if lit.startswith("--"):
            pos, ok = _consume_long_flag(
                items,
                pos,
                tok,
                lit,
                schema,
                st,
                flags_out=flags_out,
                consumed_out=consumed_out,
                on_flag=on_flag,
                on_missing=on_missing,
                posix=posix,
            )
            if not ok:
                return (start, False, False)
            continue
        pos, ok = _consume_short_cluster(
            items,
            pos,
            tok,
            lit,
            schema,
            st,
            flags_out=flags_out,
            consumed_out=consumed_out,
            on_flag=on_flag,
            on_missing=on_missing,
            posix=posix,
        )
        if not ok:
            return (start, False, False)
    return (pos, True, saw_dd)


def _consume_long_flag(
    items: Sequence[Tok],
    pos: int,
    tok: Tok,
    lit: str,
    schema: GnuFlagSchema,
    st: UnwrapState,
    *,
    flags_out: list[str],
    consumed_out: list[str],
    on_flag: FlagEventHandler,
    on_missing: Callable[[str], None] | None,
    posix: bool,
) -> tuple[int, bool]:
    """Consumes one `--long` or `--long=val` flag token."""
    if "=" in lit:
        fname, fval = lit.split("=", 1)
        if fname in schema.indirect_flags:
            st.flag_indirect(
                f"Disallowed {schema.name!r} indirect option {lit!r}.")
            return (pos, False)
        if fname in schema.optional_eq_flags:
            flags_out.append(fname)
            consumed_out.append(tok.raw)
            on_flag(fname, fval, fval, False, tok.raw)
            return (pos + 1, True)
        if fname in schema.value_flags:
            flags_out.append(fname)
            consumed_out.append(tok.raw)
            on_flag(fname, fval, fval, False, tok.raw)
            return (pos + 1, True)
        st.flag_indirect(
            f"Unrecognized {schema.name!r} option {lit!r}; failing closed.")
        return (pos, False)
    if lit in schema.indirect_flags:
        st.flag_indirect(f"Disallowed {schema.name!r} indirect option {lit!r}.")
        return (pos, False)
    if lit in schema.bool_flags:
        flags_out.append(lit)
        consumed_out.append(tok.raw)
        on_flag(lit, None, "", False, tok.raw)
        return (pos + 1, True)
    if lit in schema.value_flags:
        flags_out.append(lit)
        consumed_out.append(tok.raw)
        op_tok, nxt = read_next_operand(items, pos + 1, schema.name, lit, st)
        if op_tok is None:
            if on_missing is not None:
                on_missing(lit)
            return (pos, False)
        consumed_out.append(op_tok.raw)
        val_lit = effective_path_text(op_tok, posix=posix)
        on_flag(lit, val_lit, op_tok.raw, op_tok.has_dynamic, tok.raw)
        return (nxt, True)
    st.flag_indirect(
        f"Unrecognized {schema.name!r} option {lit!r}; failing closed.")
    return (pos, False)


def _consume_short_cluster(
    items: Sequence[Tok],
    pos: int,
    tok: Tok,
    lit: str,
    schema: GnuFlagSchema,
    st: UnwrapState,
    *,
    flags_out: list[str],
    consumed_out: list[str],
    on_flag: FlagEventHandler,
    on_missing: Callable[[str], None] | None,
    posix: bool,
) -> tuple[int, bool]:
    """Consumes one `-x` / `-xyz` / `-oval` short option cluster."""
    chars = lit[1:]
    consumed_out.append(tok.raw)
    for c_idx, ch in enumerate(chars):
        sf = f"-{ch}"
        if ch in schema.indirect_short_chars:
            st.flag_indirect(
                f"Disallowed {schema.name!r} indirect option {sf!r} in "
                f"{lit!r}.")
            return (pos, False)
        if ch in schema.short_bool_chars:
            flags_out.append(sf)
            on_flag(sf, None, "", False, tok.raw)
            continue
        if ch in schema.short_value_chars:
            flags_out.append(sf)
            rest = chars[c_idx + 1:]
            if rest:
                on_flag(sf, rest, rest, False, tok.raw)
                return (pos + 1, True)
            op_tok, nxt = read_next_operand(items, pos + 1, schema.name, sf, st)
            if op_tok is None:
                if on_missing is not None:
                    on_missing(sf)
                return (pos, False)
            consumed_out.append(op_tok.raw)
            val_lit = effective_path_text(op_tok, posix=posix)
            on_flag(sf, val_lit, op_tok.raw, op_tok.has_dynamic, tok.raw)
            return (nxt, True)
        st.flag_indirect(
            f"Unrecognized {schema.name!r} option {sf!r} in {lit!r}; "
            "failing closed.")
        return (pos, False)
    return (pos + 1, True)


def _record_wrapper_opt_value(
    spec: WrapperOptionSpec,
    canon_flag: str,
    val_lit: str | None,
    raw_val: str,
    is_dynamic: bool,
    st: UnwrapState,
) -> None:
    """Applies semantic effects for `env -u`/`-C` and `exec -a` operands."""
    if canon_flag in spec.unset_env_flags:
        if is_dynamic or not val_lit:
            st.env_ops.append(
                EnvOp(
                    kind=EnvOpKind.UNSET,
                    name=None,
                    is_dynamic=True,
                    raw_text=raw_val,
                    source_wrapper=spec.name,
                ))
            st.env_is_tainted = True
        else:
            st.env_ops.append(
                EnvOp(
                    kind=EnvOpKind.UNSET,
                    name=val_lit,
                    is_dynamic=False,
                    raw_text=raw_val,
                    source_wrapper=spec.name,
                ))
    elif canon_flag in spec.chdir_flags:
        if is_dynamic or not val_lit:
            st.chdir_ops.append(
                ChdirOp(
                    path=None,
                    is_dynamic=True,
                    taints_cwd=True,
                    source_wrapper=spec.name,
                    raw_text=raw_val,
                ))
            st.cwd_is_tainted = True
        else:
            st.chdir_ops.append(
                ChdirOp(
                    path=val_lit,
                    is_dynamic=False,
                    taints_cwd=False,
                    source_wrapper=spec.name,
                    raw_text=raw_val,
                ))
    elif canon_flag in spec.argv0_flags:
        st.exec_argv0_override = val_lit if val_lit is not None else raw_val


def consume_option_wrapper(
    spec: WrapperOptionSpec,
    items: Sequence[Tok],
    start: int,
    st: UnwrapState,
    *,
    posix: bool,
) -> tuple[int, bool]:
    """Consumes options, inline assignments, and operands for one wrapper."""
    head_tok = items[start]
    if spec.name == "exec":
        st.is_exec_builtin = True
    n = len(items)
    flags: list[str] = []
    operands: list[str] = []
    consumed: list[str] = [head_tok.raw]
    mode = [False, False, False]  # [pid_mode, query_mode, optional_int_op]

    def _on_flag(
        flag_name: str,
        val_lit: str | None,
        raw_val: str,
        is_dynamic: bool,
        tok_raw: str,
    ) -> None:
        if flag_name == "-" or flag_name in spec.clears_env_flags:
            st.clears_env = True
            st.env_ops.append(
                EnvOp(kind=EnvOpKind.CLEAR,
                      raw_text=tok_raw,
                      source_wrapper=spec.name))
        elif flag_name in spec.pid_mode_flags or (flag_name
                                                  in spec.pid_value_flags):
            mode[0] = True
        elif flag_name in spec.query_only_flags:
            mode[1] = True
        elif flag_name in spec.optional_int_operand_flags:
            mode[2] = True
        elif flag_name in spec.required_operand_reset_flags:
            mode[2] = False
        elif flag_name in spec.value_flags:
            _record_wrapper_opt_value(spec, flag_name, val_lit, raw_val,
                                      is_dynamic, st)

    schema = GnuFlagSchema(
        name=spec.name,
        bool_flags=(spec.bool_flags | spec.pid_mode_flags |
                    spec.query_only_flags),
        short_bool_chars=(spec.short_bool_chars | spec.pid_mode_short_chars |
                          spec.query_only_short_chars),
        value_flags=spec.value_flags | spec.pid_value_flags,
        short_value_chars=spec.short_value_chars | spec.pid_value_short_chars,
        indirect_flags=spec.indirect_exec_flags,
        indirect_short_chars=spec.indirect_exec_short_chars,
        accepts_double_dash=spec.accepts_double_dash,
        accepts_bare_dash=spec.accepts_bare_dash_clear_env,
        accepts_negative_int=spec.accepts_negative_int_flag,
        stop_on_dynamic_error=not spec.accepts_inline_assignments,
    )
    pos, ok, saw_dd = scan_gnu_flag_tokens(
        items,
        start,
        schema,
        st,
        flags_out=flags,
        consumed_out=consumed,
        on_flag=_on_flag,
        posix=posix,
    )
    if not ok:
        return (start, False)

    pid_mode, query_mode, optional_int_op = mode
    if query_mode:
        if pos < n:
            st.flag_indirect(
                f"Unexpected trailing operand after {spec.name!r} query flag.")
            return (start, False)
        st.is_lookup_query = True
        return (start, False)

    if pid_mode:
        tail = items[pos:]
        if spec.name in ("taskset", "chrt") and not tail:
            st.flag_indirect(f"Missing PID operand after {spec.name!r} '-p'.")
        elif any(not t.has_dynamic and t.literal and t.literal.startswith("-")
                 for t in tail):
            st.flag_indirect(
                f"Unexpected option token in {spec.name!r} PID mode.")
        return (start, False)

    if spec.accepts_inline_assignments:
        pos, stopped = consume_inline_assignments_checked(
            items,
            pos,
            spec.name,
            st,
            consumed,
            saw_double_dash=saw_dd,
        )
        if stopped:
            st.wrappers.append(
                WrapperStep(spec.name, head_tok.raw, tuple(consumed),
                            tuple(flags)))
            return (pos, False)

    if optional_int_op and spec.positional_operands_before_cmd == 1:
        if pos < n:
            op_tok = items[pos]
            if op_tok.has_dynamic or op_tok.literal is None:
                st.had_dynamic_operand = True
                st.flag_indirect(
                    f"Dynamic operand {op_tok.raw!r} for {spec.name!r} "
                    "may be priority or command.")
                return (start, False)
            if DECIMAL_INT_RE.match(op_tok.literal):
                operands.append(op_tok.display)
                consumed.append(op_tok.raw)
                pos += 1
    else:
        for _ in range(spec.positional_operands_before_cmd):
            if pos >= n:
                st.flag_indirect(
                    f"Missing required positional operand for {spec.name!r}.")
                return (start, False)
            op_tok = items[pos]
            if op_tok.has_dynamic:
                st.had_dynamic_operand = True
            operands.append(op_tok.display)
            consumed.append(op_tok.raw)
            pos += 1

    if pos >= n:
        if spec.requires_command:
            st.flag_indirect(
                f"Missing target command for {spec.name!r} wrapper.")
            return (start, False)
        st.wrappers.append(
            WrapperStep(spec.name, head_tok.raw, tuple(consumed), tuple(flags),
                        tuple(operands)))
        return (pos if spec.name == "exec" else start, False)

    st.wrappers.append(
        WrapperStep(spec.name, head_tok.raw, tuple(consumed), tuple(flags),
                    tuple(operands)))
    return (pos, True)
