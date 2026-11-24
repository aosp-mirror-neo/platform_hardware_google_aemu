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
"""Pure zero-I/O consumers for `sudo`, `command`, and Python script launchers.

Internal helper module; downstream callers should import via
`core.shell_wrappers`.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from core.shell_wrappers_consume import GnuFlagSchema, scan_gnu_flag_tokens
from core.shell_wrappers_specs import (
    ChdirOp,
    PY_VERSION_FLAG_RE,
    WrapperStep,
)
from core.shell_wrappers_tables import (
    COMMAND_BUILTIN_SPEC,
    PYTHON_LAUNCHER_SPEC,
    SUDO_WRAPPER_SPEC,
)
from core.shell_wrappers_tokens import (
    Tok,
    UnwrapState,
    consume_inline_assignments_checked,
    effective_path_text,
    extract_raw_filename,
)

__PURE_ZERO_IO__: Final[bool] = True


def consume_sudo_wrapper(
    items: Sequence[Tok],
    start: int,
    st: UnwrapState,
    *,
    posix: bool,
) -> tuple[int, bool]:
    """Consumes `sudo(8)` options according to `SUDO_WRAPPER_SPEC`."""
    spec = SUDO_WRAPPER_SPEC
    head_tok = items[start]
    st.wrapped_by_sudo = True
    n = len(items)
    flags: list[str] = []
    consumed: list[str] = [head_tok.raw]

    def _on_sudo_flag(
        flag_name: str,
        val_lit: str | None,
        raw_val: str,
        is_dynamic: bool,
        _tok_raw: str,
    ) -> None:
        st.sudo_flags.append(flag_name)
        if flag_name in spec.env_taint_flags:
            st.env_is_tainted = True
        if flag_name in spec.cwd_taint_flags:
            st.cwd_is_tainted = True
        if flag_name in spec.user_flags:
            st.sudo_user = val_lit if val_lit is not None else (raw_val or None)
        if flag_name in spec.chdir_flags:
            st.chdir_ops.append(
                ChdirOp(
                    path=None if (is_dynamic or not val_lit) else val_lit,
                    is_dynamic=is_dynamic,
                    taints_cwd=True,
                    source_wrapper=spec.name,
                    raw_text=raw_val,
                ))

    def _on_sudo_missing(flag_name: str) -> None:
        _on_sudo_flag(flag_name, None, "", True, "")

    schema = GnuFlagSchema(
        name=spec.name,
        bool_flags=spec.bool_flags,
        short_bool_chars=spec.short_bool_chars,
        value_flags=spec.value_flags,
        short_value_chars=spec.short_value_chars,
        optional_eq_flags=spec.optional_eq_flags,
    )
    pos, ok, saw_dd = scan_gnu_flag_tokens(
        items,
        start,
        schema,
        st,
        flags_out=flags,
        consumed_out=consumed,
        on_flag=_on_sudo_flag,
        on_missing=_on_sudo_missing,
        posix=posix,
    )
    if saw_dd:
        st.sudo_flags.append("--")
    if not ok:
        return (start, False)

    stopped = False
    if spec.accepts_inline_assignments:
        pos, stopped = consume_inline_assignments_checked(
            items,
            pos,
            spec.name,
            st,
            consumed,
            saw_double_dash=saw_dd,
        )
    st.wrappers.append(
        WrapperStep(spec.name, head_tok.raw, tuple(consumed), tuple(flags)))
    if stopped:
        return (pos, False)

    has_shell = any(f in spec.shell_exec_flags for f in flags)
    if pos >= n:
        has_reset = any(f in ("-k", "--reset-timestamp", "-K",
                              "--remove-timestamp") for f in flags)
        if has_reset and not has_shell:
            return (start, False)
        st.flag_indirect(f"Missing target command for {spec.name!r} wrapper.")
        return (start, False)
    if has_shell:
        st.flag_indirect(
            "Shell execution via 'sudo -s/-i' passes operands to '$SHELL -c'.")
        return (pos, False)
    return (pos, True)


def consume_command_builtin(
    items: Sequence[Tok],
    start: int,
    st: UnwrapState,
) -> tuple[int, bool]:
    """Consumes POSIX `command [-p] [-v|-V] [--] <cmd>` builtin."""
    spec = COMMAND_BUILTIN_SPEC
    head_tok = items[start]
    n = len(items)
    pos = start + 1
    flags: list[str] = []
    consumed: list[str] = [head_tok.raw]
    is_lookup = False
    while pos < n:
        tok = items[pos]
        if tok.has_dynamic or tok.literal is None:
            if is_lookup:
                st.is_lookup_query = True
                return (start, False)
            st.had_dynamic_operand = True
            st.flag_indirect(
                f"Dynamic pre-'--' token {tok.raw!r} on {spec.name!r} "
                "may hide options.")
            st.wrappers.append(
                WrapperStep(spec.name, head_tok.raw, tuple(consumed),
                            tuple(flags)))
            return (pos, False)
        lit = tok.literal
        if not lit.startswith("-") or lit == "-":
            break
        if lit == "--":
            flags.append("--")
            consumed.append(tok.raw)
            pos += 1
            break
        if lit.startswith("--"):
            st.flag_indirect(
                f"Unrecognized {spec.name!r} option {lit!r}; failing closed.")
            return (start, False)
        for ch in lit[1:]:
            if ch not in spec.short_bool_chars:
                st.flag_indirect(
                    f"Unrecognized {spec.name!r} option '-{ch}' in {lit!r}; "
                    "failing closed.")
                return (start, False)
            sf = f"-{ch}"
            flags.append(sf)
            if sf in spec.lookup_query_flags:
                is_lookup = True
        consumed.append(tok.raw)
        pos += 1
    if is_lookup:
        st.is_lookup_query = True
        return (start, False)
    if pos >= n:
        return (start, False)
    st.wrappers.append(
        WrapperStep(spec.name, head_tok.raw, tuple(consumed), tuple(flags)))
    return (pos, True)


def consume_python_launcher(
    items: Sequence[Tok],
    start: int,
    launcher_base: str,
    st: UnwrapState,
    *,
    posix: bool,
) -> int:
    """Unwraps `py`/`python`/`python3` targeting `repo` or `emu-dev-cli`."""
    spec = PYTHON_LAUNCHER_SPEC
    head_tok = items[start]
    n = len(items)
    pos = start + 1
    flags: list[str] = []
    consumed: list[str] = [head_tok.raw]

    while pos < n:
        tok = items[pos]
        if tok.has_dynamic or tok.literal is None:
            st.had_dynamic_operand = True
            st.flag_indirect(
                f"Dynamic option or script token {tok.raw!r} passed to "
                f"{head_tok.raw!r}.")
            return start
        lit = tok.literal
        if lit == "-":
            st.flag_indirect(
                f"Inline stdin script via '{launcher_base} -' is indirect "
                "exec.")
            return start
        if not lit.startswith("-"):
            break
        if lit in spec.query_flags:
            return start
        if PY_VERSION_FLAG_RE.match(lit):
            flags.append(lit)
            consumed.append(tok.raw)
            pos += 1
            continue
        if lit.startswith("--"):
            st.flag_indirect(
                f"Unrecognized Python launcher option {lit!r}; failing closed.")
            return start
        for ch in lit[1:]:
            if ch in spec.indirect_exec_short_chars:
                st.flag_indirect(f"Inline Python execution flag '-{ch}' via "
                                 f"{head_tok.raw!r}.")
                return start
            if ch not in spec.benign_short_chars:
                st.flag_indirect(
                    f"Unrecognized Python launcher option '-{ch}' in {lit!r}; "
                    "failing closed.")
                return start
            flags.append(f"-{ch}")
        consumed.append(tok.raw)
        pos += 1

    if pos >= n:
        return start
    script_tok = items[pos]
    script_text = effective_path_text(script_tok, posix=posix) or script_tok.raw
    file_name = extract_raw_filename(script_text).lower()
    mapped = spec.script_target_map.get(file_name)
    if mapped is None:
        return start
    st.launched_via_python = True
    st.python_launcher = launcher_base.lower()
    st.python_script_path = script_text
    st.synthetic_head_name = mapped
    st.wrappers.append(
        WrapperStep(
            wrapper=launcher_base.lower(),
            raw_name=head_tok.raw,
            consumed_tokens=tuple(consumed),
            flags=tuple(flags),
            operand_tokens=(script_text,),
        ))
    return pos
