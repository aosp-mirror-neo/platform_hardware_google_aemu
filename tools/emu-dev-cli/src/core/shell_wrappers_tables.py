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
"""Pure zero-I/O declarative wrapper tables populated from spec dataclasses.

Internal helper module; downstream callers should import via
`core.shell_wrappers`. Short-option characters are derived automatically from
each `*_flags` `frozenset`.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

from core.shell_wrappers_specs import (
    CommandBuiltinSpec,
    PythonScriptLauncherSpec,
    SudoWrapperSpec,
    WrapperOptionSpec,
)

__PURE_ZERO_IO__: Final[bool] = True

SUDO_WRAPPER_SPEC: Final[SudoWrapperSpec] = SudoWrapperSpec()
COMMAND_BUILTIN_SPEC: Final[CommandBuiltinSpec] = CommandBuiltinSpec()
PYTHON_LAUNCHER_SPEC: Final[PythonScriptLauncherSpec] = (
    PythonScriptLauncherSpec())

WRAPPER_OPTION_SPECS: Final[Mapping[str, WrapperOptionSpec]] = MappingProxyType(
    {
        "builtin":
            WrapperOptionSpec(
                name="builtin",
                requires_command=False,
                is_shell_builtin=True,
            ),
        "chrt":
            WrapperOptionSpec(
                name="chrt",
                bool_flags=frozenset({
                    "-a",
                    "--all-tasks",
                    "-b",
                    "--batch",
                    "-d",
                    "--deadline",
                    "-f",
                    "--fifo",
                    "-i",
                    "--idle",
                    "-o",
                    "--other",
                    "-r",
                    "--rr",
                    "-R",
                    "--reset-on-fork",
                    "-v",
                    "--verbose",
                }),
                value_flags=frozenset({
                    "-T",
                    "--sched-runtime",
                    "-P",
                    "--sched-period",
                    "-D",
                    "--sched-deadline",
                }),
                pid_mode_flags=frozenset({"-p", "--pid"}),
                query_only_flags=frozenset({"-m", "--max"}),
                positional_operands_before_cmd=1,
                optional_int_operand_flags=frozenset({
                    "-b",
                    "--batch",
                    "-d",
                    "--deadline",
                    "-i",
                    "--idle",
                    "-o",
                    "--other",
                }),
                required_operand_reset_flags=frozenset(
                    {"-f", "--fifo", "-r", "--rr"}),
            ),
        "env":
            WrapperOptionSpec(
                name="env",
                bool_flags=frozenset({
                    "-0",
                    "--null",
                    "-i",
                    "--ignore-environment",
                    "-v",
                    "--debug",
                }),
                value_flags=frozenset({"-C", "--chdir", "-u", "--unset"}),
                indirect_exec_flags=frozenset({"-S", "--split-string"}),
                accepts_inline_assignments=True,
                accepts_bare_dash_clear_env=True,
                requires_command=False,
                clears_env_flags=frozenset({"-i", "--ignore-environment"}),
                unset_env_flags=frozenset({"-u", "--unset"}),
                chdir_flags=frozenset({"-C", "--chdir"}),
            ),
        "exec":
            WrapperOptionSpec(
                name="exec",
                bool_flags=frozenset({"-c", "-l"}),
                value_flags=frozenset({"-a"}),
                requires_command=False,
                is_shell_builtin=True,
                clears_env_flags=frozenset({"-c"}),
                argv0_flags=frozenset({"-a"}),
            ),
        "ionice":
            WrapperOptionSpec(
                name="ionice",
                bool_flags=frozenset({"-t", "--ignore"}),
                value_flags=frozenset({"-c", "--class", "-n", "--classdata"}),
                pid_value_flags=frozenset(
                    {"-p", "--pid", "-P", "--pgid", "-u", "--uid"}),
                requires_command=False,
            ),
        "nice":
            WrapperOptionSpec(
                name="nice",
                value_flags=frozenset({"-n", "--adjustment"}),
                accepts_negative_int_flag=True,
                requires_command=False,
            ),
        "nohup":
            WrapperOptionSpec(
                name="nohup",
                requires_command=True,
            ),
        "setsid":
            WrapperOptionSpec(
                name="setsid",
                bool_flags=frozenset(
                    {"-c", "--ctty", "-f", "--fork", "-w", "--wait"}),
                requires_command=True,
            ),
        "stdbuf":
            WrapperOptionSpec(
                name="stdbuf",
                value_flags=frozenset(
                    {"-e", "--error", "-i", "--input", "-o", "--output"}),
                requires_command=True,
            ),
        "taskset":
            WrapperOptionSpec(
                name="taskset",
                bool_flags=frozenset({"-a", "--all-tasks", "-c", "--cpu-list"}),
                pid_mode_flags=frozenset({"-p", "--pid"}),
                positional_operands_before_cmd=1,
            ),
        "time":
            WrapperOptionSpec(
                name="time",
                bool_flags=frozenset({
                    "-a",
                    "--append",
                    "-p",
                    "--portability",
                    "-q",
                    "--quiet",
                    "-v",
                    "--verbose",
                }),
                value_flags=frozenset({
                    "-f",
                    "--format",
                    "-o",
                    "--output",
                }),
                requires_command=True,
            ),
        "timeout":
            WrapperOptionSpec(
                name="timeout",
                bool_flags=frozenset({
                    "--foreground",
                    "--preserve-status",
                    "-v",
                    "--verbose",
                }),
                value_flags=frozenset({"-k", "--kill-after", "-s", "--signal"}),
                positional_operands_before_cmd=1,
            ),
    })
