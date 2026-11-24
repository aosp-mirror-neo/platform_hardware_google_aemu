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
"""Pure zero-I/O declarative wrapper spec dataclasses and result types.

Internal data-model module; downstream callers should import via
`core.shell_wrappers`. Short-option character sets are derived directly from
the paired `*_flags` frozensets inside `__post_init__` so they cannot drift.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
import re
from types import MappingProxyType
from typing import Final

from core.shell_lexer import CMD_PREFIX_KEYWORDS, ShellToken

__PURE_ZERO_IO__: Final[bool] = True

# Bound chained wrapper unwrapping (`env env env ...`) so inputs stay O(N).
MAX_WRAPPER_CHAIN_STEPS: Final[int] = 64

# Lowercase unquoted POSIX/Bash prefix keywords (case-sensitive per POSIX).
PREFIX_KEYWORD_NAMES: Final[frozenset[str]] = CMD_PREFIX_KEYWORDS

# Regex matching Windows `py.exe` launcher version flags (`-3`, `-3.11`).
PY_VERSION_FLAG_RE: Final[re.Pattern[str]] = re.compile(
    r"\A-[23](?:\.\d+)?(?:-(?:32|64|arm64))?\Z")

# Matches `py`, `python`, `python2`, `python3`, `python3.11` (case-insensitive).
PYTHON_BIN_RE: Final[re.Pattern[str]] = re.compile(
    r"\A(?:py|python(?:\d+(?:\.\d+)*)?)\Z",
    re.IGNORECASE,
)

# Legacy POSIX `nice -<int>` adjustment flag (e.g. `nice -10 cmd`).
NEGATIVE_INT_FLAG_RE: Final[re.Pattern[str]] = re.compile(r"\A-[0-9]+\Z")

# Non-negative decimal integer operand (e.g. optional `chrt -o <prio>`).
DECIMAL_INT_RE: Final[re.Pattern[str]] = re.compile(r"\A[0-9]+\Z")

# Valid POSIX shell environment variable name (strictly ASCII per IEEE 1003.1).
ENV_VAR_NAME_RE: Final[re.Pattern[str]] = re.compile(
    r"\A[A-Za-z_][A-Za-z0-9_]*\Z")

# Windows drive-letter or UNC root prefix (`C:\...` or `\\server\...`).
WIN_PATH_PREFIX_RE: Final[re.Pattern[str]] = re.compile(
    r"\A(?:[A-Za-z]:\\|\\\\)")


def short_chars_from_flags(flags: frozenset[str]) -> frozenset[str]:
    """Extracts single-letter short option chars from `{"-x", "--long"}`."""
    return frozenset(
        f[1] for f in flags if len(f) == 2 and f[0] == "-" and f[1] != "-")


class EnvOpKind(str, Enum):
    """Atomic environment mutation emitted by inline assignments or wrappers."""

    SET = "set"
    APPEND = "append"
    UNSET = "unset"
    CLEAR = "clear"


@dataclass(frozen=True, slots=True)
class EnvOp:
    """One sequential environment mutation applied before command execution."""

    kind: EnvOpKind
    name: str | None = None
    value: str | None = None
    is_dynamic: bool = False
    raw_text: str = ""
    source_wrapper: str = ""


@dataclass(frozen=True, slots=True)
class ChdirOp:
    """One command-scoped working-directory change (`env -C` or `sudo -D`)."""

    path: str | None
    is_dynamic: bool = False
    taints_cwd: bool = False
    source_wrapper: str = ""
    raw_text: str = ""


@dataclass(frozen=True, slots=True)
class WrapperStep:
    """Audit trace of one wrapper peeled during `unwrap_command_prefix`."""

    wrapper: str
    raw_name: str
    consumed_tokens: tuple[str, ...] = ()
    flags: tuple[str, ...] = ()
    operand_tokens: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "consumed_tokens", tuple(self.consumed_tokens))
        object.__setattr__(self, "flags", tuple(self.flags))
        object.__setattr__(self, "operand_tokens", tuple(self.operand_tokens))


@dataclass(frozen=True, slots=True)
class NormalizedCommandHead:
    """Normalized command head after peeling keywords and wrappers."""

    raw_text: str
    literal_value: str | None
    basename: str | None
    canonical_name: str | None
    is_quoted: bool = False
    has_path_prefix: bool = False
    has_dynamic_expansion: bool = False


@dataclass(frozen=True)
class WrapperOptionSpec:
    """Closed declarative option schema for a POSIX/GNU prefix wrapper."""

    name: str
    bool_flags: frozenset[str] = frozenset()
    value_flags: frozenset[str] = frozenset()
    indirect_exec_flags: frozenset[str] = frozenset()
    pid_value_flags: frozenset[str] = frozenset()
    pid_mode_flags: frozenset[str] = frozenset()
    query_only_flags: frozenset[str] = frozenset()
    short_bool_chars: frozenset[str] = field(init=False)
    short_value_chars: frozenset[str] = field(init=False)
    indirect_exec_short_chars: frozenset[str] = field(init=False)
    pid_value_short_chars: frozenset[str] = field(init=False)
    pid_mode_short_chars: frozenset[str] = field(init=False)
    query_only_short_chars: frozenset[str] = field(init=False)
    positional_operands_before_cmd: int = 0
    accepts_double_dash: bool = True
    accepts_inline_assignments: bool = False
    accepts_bare_dash_clear_env: bool = False
    accepts_negative_int_flag: bool = False
    requires_command: bool = True
    is_shell_builtin: bool = False
    clears_env_flags: frozenset[str] = frozenset()
    unset_env_flags: frozenset[str] = frozenset()
    chdir_flags: frozenset[str] = frozenset()
    argv0_flags: frozenset[str] = frozenset()
    optional_int_operand_flags: frozenset[str] = frozenset()
    required_operand_reset_flags: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        object.__setattr__(self, "short_bool_chars",
                           short_chars_from_flags(self.bool_flags))
        object.__setattr__(self, "short_value_chars",
                           short_chars_from_flags(self.value_flags))
        object.__setattr__(self, "indirect_exec_short_chars",
                           short_chars_from_flags(self.indirect_exec_flags))
        object.__setattr__(self, "pid_value_short_chars",
                           short_chars_from_flags(self.pid_value_flags))
        object.__setattr__(self, "pid_mode_short_chars",
                           short_chars_from_flags(self.pid_mode_flags))
        object.__setattr__(self, "query_only_short_chars",
                           short_chars_from_flags(self.query_only_flags))


@dataclass(frozen=True)
class SudoWrapperSpec:
    """Closed declarative option table for `sudo(8)`."""

    name: str = "sudo"
    bool_flags: frozenset[str] = frozenset({
        "-A",
        "--askpass",
        "-b",
        "--background",
        "-E",
        "--preserve-env",
        "-H",
        "--set-home",
        "-i",
        "--login",
        "-k",
        "--reset-timestamp",
        "-K",
        "--remove-timestamp",
        "-n",
        "--non-interactive",
        "-P",
        "--preserve-groups",
        "-S",
        "--stdin",
        "-s",
        "--shell",
    })
    value_flags: frozenset[str] = frozenset({
        "-u",
        "--user",
        "-g",
        "--group",
        "-C",
        "--close-from",
        "-D",
        "--chdir",
        "-R",
        "--chroot",
        "-T",
        "--command-timeout",
        "-h",
        "--host",
        "-p",
        "--prompt",
    })
    short_bool_chars: frozenset[str] = field(init=False)
    short_value_chars: frozenset[str] = field(init=False)
    optional_eq_flags: frozenset[str] = frozenset({"--preserve-env"})
    shell_exec_flags: frozenset[str] = frozenset({
        "-i",
        "--login",
        "-s",
        "--shell",
    })
    env_taint_flags: frozenset[str] = frozenset({
        "-i",
        "--login",
        "-s",
        "--shell",
        "-u",
        "--user",
        "-R",
        "--chroot",
    })
    cwd_taint_flags: frozenset[str] = frozenset({
        "-i",
        "--login",
        "-D",
        "--chdir",
        "-R",
        "--chroot",
    })
    chdir_flags: frozenset[str] = frozenset({"-D", "--chdir"})
    user_flags: frozenset[str] = frozenset({"-u", "--user"})
    accepts_inline_assignments: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "short_bool_chars",
                           short_chars_from_flags(self.bool_flags))
        object.__setattr__(self, "short_value_chars",
                           short_chars_from_flags(self.value_flags))


@dataclass(frozen=True)
class CommandBuiltinSpec:
    """Closed declarative option table for POSIX `command` builtin."""

    name: str = "command"
    default_path_flags: frozenset[str] = frozenset({"-p"})
    lookup_query_flags: frozenset[str] = frozenset({"-v", "-V"})
    short_bool_chars: frozenset[str] = field(init=False)

    def __post_init__(self) -> None:
        all_flags = self.default_path_flags | self.lookup_query_flags
        object.__setattr__(self, "short_bool_chars",
                           short_chars_from_flags(all_flags))


@dataclass(frozen=True)
class PythonScriptLauncherSpec:
    """Closed declarative spec for `py`/`python`/`python3` script launchers."""

    benign_short_chars: frozenset[str] = frozenset({"B", "u", "E", "s", "I"})
    query_flags: frozenset[str] = frozenset({
        "-V",
        "--version",
        "-h",
        "--help",
    })
    indirect_exec_short_chars: frozenset[str] = frozenset({"c", "m"})
    script_target_map: Mapping[str, str] = field(
        default_factory=lambda: MappingProxyType({
            "repo": "repo",
            "repo.py": "repo",
            "emu-dev-cli": "emu-dev-cli",
            "emu-dev-cli.py": "emu-dev-cli",
            "emu_dev_cli": "emu-dev-cli",
            "emu_dev_cli.py": "emu-dev-cli",
            "__main__.py": "emu-dev-cli",
        }))

    def __post_init__(self) -> None:
        if not isinstance(self.script_target_map, MappingProxyType):
            object.__setattr__(
                self,
                "script_target_map",
                MappingProxyType(dict(self.script_target_map)),
            )


@dataclass(frozen=True)
class WrapperUnwrapResult:
    """Deep-frozen outcome of fixed-point `unwrap_command_prefix`."""

    command_head: NormalizedCommandHead | None = None
    argv: tuple[str, ...] = ()
    remaining_tokens: tuple[ShellToken, ...] = ()
    arg_tokens: tuple[ShellToken, ...] = ()
    prefix_keywords: tuple[str, ...] = ()
    wrappers: tuple[WrapperStep, ...] = ()
    env_ops: tuple[EnvOp, ...] = ()
    chdir_ops: tuple[ChdirOp, ...] = ()
    wrapped_by_sudo: bool = False
    sudo_user: str | None = None
    sudo_flags: tuple[str, ...] = ()
    exec_argv0_override: str | None = None
    is_exec_builtin: bool = False
    clears_env: bool = False
    env_is_tainted: bool = False
    cwd_is_tainted: bool = False
    is_lookup_query: bool = False
    is_indirect_exec: bool = False
    indirect_exec_reasons: tuple[str, ...] = ()
    launched_via_python: bool = False
    python_launcher: str | None = None
    python_script_path: str | None = None
    head_token_index: int | None = None
    had_dynamic_operand: bool = False

    def __post_init__(self) -> None:
        for attr in (
                "argv",
                "remaining_tokens",
                "arg_tokens",
                "prefix_keywords",
                "wrappers",
                "env_ops",
                "chdir_ops",
                "sudo_flags",
                "indirect_exec_reasons",
        ):
            object.__setattr__(self, attr, tuple(getattr(self, attr)))

    @property
    def canonical_command_name(self) -> str | None:
        """Returns the normalized canonical executable name, or `None`."""
        if self.command_head is None:
            return None
        return self.command_head.canonical_name
