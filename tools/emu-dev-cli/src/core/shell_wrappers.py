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
"""Pure zero-I/O declarative command-prefix wrapper and launcher unwrapper.

Iteratively peels POSIX prefix keywords (`if`, `while`, `until`, `then`,
`else`, `elif`, `do`, `time`, `!`), leading `VAR=val` assignments, and closed
wrapper/launcher tables (`exec`, `env`, `sudo`, `timeout`, `nice`, `nohup`,
`stdbuf`, `setsid`, `ionice`, `taskset`, `chrt`, `command`, `builtin`, external
`time`, and `py`/`python`/`python3` script launchers) to a fixed point with a
strict fail-closed contract for unknown `-` options and missing operands.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from core.shell_lexer import ShellToken
from core.shell_wrappers_consume import consume_option_wrapper
from core.shell_wrappers_special import (
    consume_command_builtin,
    consume_python_launcher,
    consume_sudo_wrapper,
)
from core.shell_wrappers_specs import (
    ChdirOp,
    CommandBuiltinSpec,
    ENV_VAR_NAME_RE,
    EnvOp,
    EnvOpKind,
    MAX_WRAPPER_CHAIN_STEPS,
    NormalizedCommandHead,
    PREFIX_KEYWORD_NAMES,
    PYTHON_BIN_RE,
    PythonScriptLauncherSpec,
    SudoWrapperSpec,
    WIN_PATH_PREFIX_RE,
    WrapperOptionSpec,
    WrapperStep,
    WrapperUnwrapResult,
)
from core.shell_wrappers_tables import (
    COMMAND_BUILTIN_SPEC,
    PYTHON_LAUNCHER_SPEC,
    SUDO_WRAPPER_SPEC,
    WRAPPER_OPTION_SPECS,
)
from core.shell_wrappers_tokens import (
    Tok,
    UnwrapState,
    adapt_token,
    effective_path_text,
    extract_raw_filename,
    extract_token_assignment,
    make_command_head,
    normalize_executable_name,
    parse_env_assignment_tok,
    token_path_text,
)

__PURE_ZERO_IO__: Final[bool] = True

__all__: Final[tuple[str, ...]] = (
    "COMMAND_BUILTIN_SPEC",
    "ChdirOp",
    "CommandBuiltinSpec",
    "ENV_VAR_NAME_RE",
    "EnvOp",
    "EnvOpKind",
    "MAX_WRAPPER_CHAIN_STEPS",
    "NormalizedCommandHead",
    "PREFIX_KEYWORD_NAMES",
    "PYTHON_BIN_RE",
    "PYTHON_LAUNCHER_SPEC",
    "PythonScriptLauncherSpec",
    "SUDO_WRAPPER_SPEC",
    "SudoWrapperSpec",
    "WIN_PATH_PREFIX_RE",
    "WRAPPER_OPTION_SPECS",
    "WrapperOptionSpec",
    "WrapperStep",
    "WrapperUnwrapResult",
    "extract_raw_filename",
    "extract_token_assignment",
    "normalize_executable_name",
    "token_path_text",
    "unwrap_command_prefix",
)


def _seed_leading_assignments(
    leading_assignments: Sequence[ShellToken | str],
    st: UnwrapState,
) -> None:
    """Records `VAR=val` assignments pre-split by `core.shell_lexer`."""
    for raw_item in leading_assignments:
        if isinstance(raw_item, ShellToken) and raw_item.is_assignment_word:
            kind = (EnvOpKind.APPEND
                    if raw_item.assignment_append else EnvOpKind.SET)
            lit = raw_item.assignment_value_literal
            st.env_ops.append(
                EnvOp(
                    kind=kind,
                    name=raw_item.assignment_name,
                    value=lit,
                    is_dynamic=(lit is None),
                    raw_text=raw_item.raw_text,
                ))
            continue
        parsed = parse_env_assignment_tok(adapt_token(raw_item, -1),
                                          allow_quoted_name=False)
        if parsed is not None:
            st.env_ops.append(parsed)


def _seed_prefix_keywords(
    prefix_keywords: Sequence[ShellToken | str],
    st: UnwrapState,
) -> None:
    """Normalizes leading prefix keywords pre-split by `core.shell_lexer`."""
    for kw in prefix_keywords:
        if isinstance(kw, ShellToken):
            text = (kw.unquoted_literal_value
                    if kw.unquoted_literal_value is not None else kw.raw_text)
        else:
            text = str(kw)
        if text:
            st.prefix_keywords.append(text)


def _consume_time_options(
    items: Sequence[Tok],
    cur: int,
    st: UnwrapState,
    *,
    kw_raw: str = "time",
) -> tuple[int, bool]:
    """Consumes Bash `time` keyword options (`-p`, `--`), failing closed."""
    n = len(items)
    flags: list[str] = []
    consumed: list[str] = [kw_raw]
    while cur < n:
        tok = items[cur]
        if tok.has_dynamic or tok.literal is None:
            break
        lit = tok.literal
        if lit == "-p":
            flags.append("-p")
            consumed.append(tok.raw)
            cur += 1
            continue
        if lit == "--":
            flags.append("--")
            consumed.append(tok.raw)
            cur += 1
            break
        if lit.startswith("-") and lit != "-":
            st.flag_indirect(
                f"Unrecognized 'time' option {lit!r}; failing closed.")
            return (cur, False)
        break
    if flags:
        st.wrappers.append(
            WrapperStep("time", kw_raw, tuple(consumed), tuple(flags)))
    return (cur, True)


def _check_step_budget(steps: int, max_steps: int,
                       st: UnwrapState) -> int | None:
    """Increments unwrap step budget or flags fail-closed depth overflow."""
    if steps >= max_steps:
        st.flag_indirect(f"Wrapper chain exceeded limit of {max_steps} steps.")
        return None
    return steps + 1


def _finalize_result(
    items: Sequence[Tok],
    pos: int,
    st: UnwrapState,
    *,
    posix: bool,
) -> WrapperUnwrapResult:
    """Freezes `UnwrapState` and remaining tokens into `WrapperUnwrapResult`."""
    head: NormalizedCommandHead | None = None
    argv: tuple[str, ...] = ()
    rem_tokens: tuple[ShellToken, ...] = ()
    arg_tokens: tuple[ShellToken, ...] = ()
    head_token_index: int | None = None

    if pos < len(items):
        head_tok = items[pos]
        head = make_command_head(
            head_tok,
            posix=posix,
            canonical_override=st.synthetic_head_name,
        )
        tail = items[pos + 1:]
        if st.synthetic_head_name is not None:
            argv0 = st.synthetic_head_name
        elif not head_tok.has_dynamic and head_tok.literal is not None:
            argv0 = effective_path_text(head_tok, posix=posix) or head_tok.raw
        else:
            argv0 = head_tok.display
        argv_list = [argv0]
        for tok in tail:
            eff_arg = effective_path_text(tok, posix=posix)
            argv_list.append(eff_arg if eff_arg is not None else tok.display)
        argv = tuple(argv_list)
        rem_tokens = tuple(
            t.source_token for t in items[pos:] if t.source_token is not None)
        arg_tokens = tuple(
            t.source_token for t in tail if t.source_token is not None)
        head_token_index = head_tok.orig_index

    return WrapperUnwrapResult(
        command_head=head,
        argv=argv,
        remaining_tokens=rem_tokens,
        arg_tokens=arg_tokens,
        prefix_keywords=tuple(st.prefix_keywords),
        wrappers=tuple(st.wrappers),
        env_ops=tuple(st.env_ops),
        chdir_ops=tuple(st.chdir_ops),
        wrapped_by_sudo=st.wrapped_by_sudo,
        sudo_user=st.sudo_user,
        sudo_flags=tuple(st.sudo_flags),
        exec_argv0_override=st.exec_argv0_override,
        is_exec_builtin=st.is_exec_builtin,
        clears_env=st.clears_env,
        env_is_tainted=st.env_is_tainted,
        cwd_is_tainted=st.cwd_is_tainted,
        is_lookup_query=st.is_lookup_query,
        is_indirect_exec=st.is_indirect_exec,
        indirect_exec_reasons=tuple(st.indirect_reasons),
        launched_via_python=st.launched_via_python,
        python_launcher=st.python_launcher,
        python_script_path=st.python_script_path,
        head_token_index=head_token_index,
        had_dynamic_operand=st.had_dynamic_operand,
    )


def unwrap_command_prefix(
    tokens: Sequence[ShellToken | str],
    *,
    leading_assignments: Sequence[ShellToken | str] = (),
    prefix_keywords: Sequence[ShellToken | str] = (),
    posix: bool = True,
    max_steps: int = MAX_WRAPPER_CHAIN_STEPS,
) -> WrapperUnwrapResult:
    """Iteratively unwraps keywords, assignments, wrappers, and Python scripts.

    Runs to a fixed point capped at `max_steps`. Any unrecognized `-` option,
    missing required operand, `env -S` / `--split-string`, `python -c`/`-m`,
    `sudo -s`/`-i`, or depth overflow sets `is_indirect_exec = True`.
    """
    if isinstance(max_steps, bool) or not isinstance(max_steps, int):
        raise TypeError(
            f"max_steps must be an int, got {type(max_steps).__name__!r}")
    if max_steps < 1:
        raise ValueError(f"max_steps must be >= 1, got {max_steps}")

    st = UnwrapState()
    _seed_leading_assignments(leading_assignments, st)
    _seed_prefix_keywords(prefix_keywords, st)
    items = [adapt_token(t, i) for i, t in enumerate(tokens)]
    pos = 0
    steps = 0
    in_shell_prefix = True

    # `core.shell_lexer` pre-strips reserved word `time` (and literal `-p`)
    # into `prefix_keywords`, leaving trailing `--` or invalid flags in `items`.
    if st.prefix_keywords and (st.prefix_keywords[-1] == "time" or
                               st.prefix_keywords[-2:] == ["time", "-p"]):
        pos, ok = _consume_time_options(items, pos, st)
        if not ok:
            return _finalize_result(items, pos, st, posix=posix)

    while pos < len(items):
        tok = items[pos]
        if in_shell_prefix:
            if (not tok.is_quoted and not tok.has_dynamic and
                    tok.literal in PREFIX_KEYWORD_NAMES):
                nxt_step = _check_step_budget(steps, max_steps, st)
                if nxt_step is None:
                    break
                steps = nxt_step
                if tok.literal == "time":
                    st.prefix_keywords.append("time")
                    new_pos, ok = _consume_time_options(items,
                                                        pos + 1,
                                                        st,
                                                        kw_raw=tok.raw)
                    if not ok:
                        break
                    pos = new_pos
                    continue
                st.prefix_keywords.append(tok.literal)
                pos += 1
                continue

            inline_assign = parse_env_assignment_tok(tok,
                                                     allow_quoted_name=False)
            if inline_assign is not None:
                st.env_ops.append(inline_assign)
                pos += 1
                continue

        if tok.has_dynamic or tok.literal is None:
            break

        text = effective_path_text(tok, posix=posix) or tok.raw
        base, has_prefix = normalize_executable_name(text,
                                                     raw_text=tok.raw,
                                                     posix=posix)
        low = base.lower()

        if low == "command" and not has_prefix:
            nxt_step = _check_step_budget(steps, max_steps, st)
            if nxt_step is None:
                break
            steps = nxt_step
            in_shell_prefix = False
            pos, cont = consume_command_builtin(items, pos, st)
            if not cont:
                break
            continue

        if low == "sudo":
            nxt_step = _check_step_budget(steps, max_steps, st)
            if nxt_step is None:
                break
            steps = nxt_step
            in_shell_prefix = False
            pos, cont = consume_sudo_wrapper(items, pos, st, posix=posix)
            if not cont:
                break
            continue

        spec = WRAPPER_OPTION_SPECS.get(low)
        if spec is not None and not (spec.is_shell_builtin and has_prefix):
            nxt_step = _check_step_budget(steps, max_steps, st)
            if nxt_step is None:
                break
            steps = nxt_step
            in_shell_prefix = False
            pos, cont = consume_option_wrapper(spec,
                                               items,
                                               pos,
                                               st,
                                               posix=posix)
            if not cont:
                break
            continue

        if PYTHON_BIN_RE.match(base):
            pos = consume_python_launcher(items, pos, base, st, posix=posix)
            break

        break

    return _finalize_result(items, pos, st, posix=posix)
