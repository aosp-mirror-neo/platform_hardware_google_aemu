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
"""Pure zero-I/O segment types and tracked security env constants.

Internal data-model module; downstream callers should import via
`core.shell_segments`.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Final

from core.git_argv import (
    ParsedGitInvocation,
    ParsedRepoInvocation,
    UNSAFE_GIT_ENV_VARS,
)
from core.shell_lexer import (
    CommandHeaderKind,
    HeredocRedirect,
    HerestringRedirect,
    ShellCommandSpan,
    ShellRedirect,
    ShellToken,
)
from core.shell_wrappers import NormalizedCommandHead, WrapperStep

__PURE_ZERO_IO__: Final[bool] = True

# Maximum recursive expansion/interpreter nesting depth (`0` = top-level).
MAX_SUBSTITUTION_DEPTH: Final[int] = 8

# Security-sensitive environment variables tracked verbatim across frames.
TRACKED_SECURITY_ENV_EXACT: Final[frozenset[str]] = (UNSAFE_GIT_ENV_VARS |
                                                     frozenset({
                                                         "GIT_CONFIG_COUNT",
                                                         "GIT_DIR",
                                                         "GIT_WORK_TREE",
                                                     }))

# Security-sensitive environment variable prefixes tracked across frames.
TRACKED_SECURITY_ENV_PREFIXES: Final[tuple[str, ...]] = (
    "AEMU_ALLOW_",
    "AEMU_SKIP_",
    "AEMU_STAGE0_",
    "GIT_CONFIG_KEY_",
    "GIT_CONFIG_VALUE_",
)

# POSIX-compatible shells whose literal `-c` / heredoc / herestring scripts
# are recursively lowered into `ScannedShellSegment` entries.
POSIX_SHELL_NAMES: Final[frozenset[str]] = frozenset({
    "ash",
    "bash",
    "dash",
    "ksh",
    "ksh93",
    "mksh",
    "sh",
    "zsh",
})

# Strict POSIX shells where `&>` splits as `&` + `>` during recursion.
STRICT_POSIX_SHELL_NAMES: Final[frozenset[str]] = frozenset({
    "ash",
    "dash",
    "sh",
})

# Builtin wrappers that still run `cd`/`export`/`unset` in the current frame.
IN_PROCESS_WRAPPER_NAMES: Final[frozenset[str]] = frozenset({
    "builtin",
    "command",
    "time",
})


class SegmentOrigin(str, Enum):
    """Syntactic context from which a `ScannedShellSegment` was extracted."""

    TOP_LEVEL = "top_level"
    CMD_SUB = "command_substitution"
    BACKTICK = "backtick"
    PROC_IN = "process_sub_in"
    PROC_OUT = "process_sub_out"
    PARAM_SUB = "param_substitution"
    ARITH_SUB = "arith_substitution"
    HEREDOC_EXPANSION = "heredoc_expansion"
    HERESTRING_EXPANSION = "herestring_expansion"
    SHELL_DASH_C = "shell_dash_c"
    SHELL_STDIN_HEREDOC = "shell_stdin_heredoc"
    SHELL_STDIN_HERESTRING = "shell_stdin_herestring"


def is_tracked_env_var(name: str) -> bool:
    """Returns True if `name` is a security-sensitive tracked env variable."""
    up = name.upper()
    if up in TRACKED_SECURITY_ENV_EXACT:
        return True
    return up.startswith(TRACKED_SECURITY_ENV_PREFIXES)


def is_git_env_var(name: str) -> bool:
    """Returns True if `name` should be forwarded to `parse_git_argv`."""
    up = name.upper()
    if up in UNSAFE_GIT_ENV_VARS:
        return True
    if up in ("GIT_DIR", "GIT_WORK_TREE", "GIT_CONFIG_COUNT"):
        return True
    return up.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))


def freeze_env_mapping(raw: Mapping[str, str] | None) -> Mapping[str, str]:
    """Deep-freezes a string-to-string env mapping via `MappingProxyType`."""
    if not raw:
        return MappingProxyType({})
    return MappingProxyType({str(k): str(v) for k, v in raw.items()})


@dataclass(frozen=True)
class ScannedShellSegment:
    """Deep-frozen normalized command segment with frame-scoped `cwd`/`env`."""

    raw_text: str
    start: int
    end: int
    depth: int = 0
    origin: SegmentOrigin = SegmentOrigin.TOP_LEVEL
    index: int = 0
    command_head: NormalizedCommandHead | None = None
    executable: str | None = None
    argv: tuple[str, ...] = ()
    raw_words: tuple[str, ...] = ()
    prefix_keywords: tuple[str, ...] = ()
    wrappers: tuple[WrapperStep, ...] = ()
    command_cwd: str = "."
    cwd_is_tainted: bool = False
    env_overrides: Mapping[str, str] = field(
        default_factory=lambda: MappingProxyType({}))
    dynamic_env_vars: frozenset[str] = frozenset()
    env_is_tainted: bool = False
    wrapped_by_sudo: bool = False
    sudo_user: str | None = None
    exec_argv0_override: str | None = None
    is_exec_builtin: bool = False
    is_lookup_query: bool = False
    is_assignment_only: bool = False
    is_compound_header: bool = False
    header_kind: CommandHeaderKind = CommandHeaderKind.NONE
    is_indirect_exec: bool = False
    indirect_exec_reasons: tuple[str, ...] = ()
    exceeded_max_depth: bool = False
    has_dynamic_expansion: bool = False
    had_dynamic_operand: bool = False
    has_lex_errors: bool = False
    launched_via_python: bool = False
    python_script_path: str | None = None
    enclosing_function: str | None = None
    subshell_depth: int = 0
    brace_depth: int = 0
    in_case_arm: bool = False
    piped_from_previous: bool = False
    pipes_to_next: bool = False
    separator_before: str = ""
    separator_after: str = ""
    redirects: tuple[ShellRedirect, ...] = ()
    heredocs: tuple[HeredocRedirect, ...] = ()
    herestrings: tuple[HerestringRedirect, ...] = ()
    tokens: tuple[ShellToken, ...] = ()
    arg_tokens: tuple[ShellToken, ...] = ()
    parsed_git: ParsedGitInvocation | None = None
    parsed_repo: ParsedRepoInvocation | None = None
    source_span: ShellCommandSpan | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.origin, SegmentOrigin):
            object.__setattr__(self, "origin", SegmentOrigin(self.origin))
        if not isinstance(self.header_kind, CommandHeaderKind):
            object.__setattr__(self, "header_kind",
                               CommandHeaderKind(self.header_kind))
        object.__setattr__(self, "env_overrides",
                           freeze_env_mapping(self.env_overrides))
        object.__setattr__(self, "dynamic_env_vars",
                           frozenset(self.dynamic_env_vars))
        for attr in (
                "argv",
                "raw_words",
                "prefix_keywords",
                "wrappers",
                "indirect_exec_reasons",
                "redirects",
                "heredocs",
                "herestrings",
                "tokens",
                "arg_tokens",
        ):
            object.__setattr__(self, attr, tuple(getattr(self, attr)))

    @property
    def cwd(self) -> str:
        """Read-only alias for `command_cwd`."""
        return self.command_cwd


def build_header_segment(
    span: ShellCommandSpan,
    *,
    cwd: str,
    cwd_is_tainted: bool,
    env_overrides: Mapping[str, str],
    env_dynamic: frozenset[str],
    env_is_tainted: bool,
    index: int,
    depth: int,
    origin: SegmentOrigin,
    exceeded_depth: bool,
    has_lex_errors: bool,
    wrapped_by_sudo: bool = False,
    sudo_user: str | None = None,
) -> ScannedShellSegment:
    """Builds a frozen segment for a compound header (`for`/`case`/`[[`)."""
    return ScannedShellSegment(
        raw_text=span.raw_text,
        start=span.start,
        end=span.end,
        depth=depth,
        origin=origin,
        index=index,
        raw_words=tuple(t.raw_text for t in span.word_tokens),
        prefix_keywords=tuple(t.unquoted_literal_value or t.raw_text
                              for t in span.prefix_keywords),
        command_cwd=cwd,
        cwd_is_tainted=cwd_is_tainted,
        env_overrides=freeze_env_mapping(env_overrides),
        dynamic_env_vars=env_dynamic,
        env_is_tainted=env_is_tainted,
        wrapped_by_sudo=wrapped_by_sudo,
        sudo_user=sudo_user,
        is_compound_header=True,
        header_kind=span.header_kind,
        exceeded_max_depth=exceeded_depth,
        has_dynamic_expansion=span.has_dynamic_expansion,
        has_lex_errors=has_lex_errors,
        enclosing_function=span.enclosing_function,
        subshell_depth=span.subshell_depth,
        brace_depth=span.brace_depth,
        in_case_arm=span.in_case_arm,
        piped_from_previous=span.piped_from_previous,
        pipes_to_next=span.pipes_to_next,
        separator_before=span.separator_before,
        separator_after=span.separator_after,
        redirects=span.redirects,
        heredocs=span.heredocs,
        herestrings=span.herestrings,
        tokens=span.word_tokens,
        source_span=span,
    )


def build_overflow_placeholder_segment(
    command: str,
    *,
    cwd: str,
    cwd_is_tainted: bool,
    env_overrides: Mapping[str, str],
    env_dynamic: frozenset[str],
    env_is_tainted: bool,
    index: int,
    depth: int,
    max_depth: int,
    origin: SegmentOrigin,
    has_lex_errors: bool,
    wrapped_by_sudo: bool = False,
    sudo_user: str | None = None,
) -> ScannedShellSegment:
    """Builds a synthetic `exceeded_max_depth` segment for empty scripts."""
    return ScannedShellSegment(
        raw_text=command,
        start=0,
        end=len(command),
        depth=depth,
        origin=origin,
        index=index,
        command_cwd=cwd,
        cwd_is_tainted=cwd_is_tainted,
        env_overrides=freeze_env_mapping(env_overrides),
        dynamic_env_vars=env_dynamic,
        env_is_tainted=env_is_tainted,
        wrapped_by_sudo=wrapped_by_sudo,
        sudo_user=sudo_user,
        is_compound_header=True,
        is_indirect_exec=True,
        indirect_exec_reasons=(
            "Compound substitution or nesting depth exceeded maximum limit of "
            f"{max_depth}.",),
        exceeded_max_depth=True,
        has_lex_errors=has_lex_errors,
    )
