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

"""Named constants and enums for the Android Emulator Jetski Harness."""

from enum import Enum
import re

from core.git_argv import (
    UPLOAD_LONG_VALUE_FLAGS,
    UPLOAD_SHORT_VALUES,
)


class HookEvent(str, Enum):
    """Supported Jetski lifecycle hook events."""

    SESSION_START = "session-start"
    PRE_TOOL = "pre-tool"
    POST_TOOL = "post-tool"
    PRE_INVOCATION = "pre-invocation"
    STOP = "stop"


class HookDecision(str, Enum):
    """PreToolUse and Stop hook decision values."""

    ALLOW = "allow"
    DENY = "deny"
    ASK = "ask"
    CONTINUE = "continue"
    STOP = "stop"


class LedgerEventKind(str, Enum):
    """Types of events recorded in the per-conversation harness ledger."""

    GUARDRAIL_BLOCKED = "guardrail_blocked"
    GUARDRAIL_ALLOWED = "guardrail_allowed"
    CODE_GUARDRAIL_BLOCKED = "code_guardrail_blocked"
    CODE_ADVISORY_ISSUED = "code_advisory_issued"
    COMMAND_REWRITTEN = "command_rewritten"
    DIAGNOSTIC_INJECTED = "diagnostic_injected"
    CONCURRENCY_TEST_WARNING = "concurrency_test_warning"
    EMULATOR_LAUNCHED = "emulator_launched"
    EMULATOR_STOPPED = "emulator_stopped"
    WORKFLOW_UPDATED = "workflow_updated"
    STOP_CONTINUED = "stop_continued"


SIDE_CAR_DIR_NAME: str = "aemu_harness_ui"
DEFAULT_LS_ADDRESS: str = "localhost:5387"

MAX_STOP_CONTINUATIONS: int = 3

MAX_LEDGER_EVENTS: int = 50

SHELL_COMMAND_TOOL_NAMES: frozenset[str] = frozenset({
    "run_command",
    "run_shell_command",
    "bash",
})
FILE_EDIT_TOOL_NAMES: frozenset[str] = frozenset({
    "write_file",
    "edit_file",
    "replace_file_content",
    "multi_replace_file_content",
    "write_to_file",
})

GIT_COMMIT_MSG_FLAG_PATTERN: re.Pattern[str] = re.compile(
    r"(?:^|\s)-m\s+(?:\$'((?:[^'\\]|\\.)*)'|\"((?:[^\"\\]|\\.)*)\"|'([^']*)'|(\S+))"
)
_BATCH_OR_EXE_EXT_RE: str = r"(?:\.(?:cmd|bat|exe))?"
_PY_BIN_NAME_RE: str = r"py(?:thon3?)?"
_EMU_CLI_NAME_RE: str = r"(?:emu-dev-cli|__main__\.py)"
_QUOTED_ARG_RE: str = r"(?:\"([^\"]+)\"|'([^']+)'|(\S+))"


def _cli_exe_re(name_re: str, ext_re: str = r"(?:\.exe)?") -> str:
    """Builds a linear-time pattern matching quoted or unquoted CLI binary paths."""
    return (
        rf"(?:\"[^\"]*{name_re}{ext_re}\""
        rf"|'[^']*{name_re}{ext_re}'"
        rf"|[^\s\"';&|]*{name_re}{ext_re})"
    )


_PY_LAUNCHER_RE: str = (
    rf"(?:{_cli_exe_re(_PY_BIN_NAME_RE)}\s+(?:-\d(?:\.\d+)?\s+)?)?"
)
_REPO_UPLOAD_CMD_RE: str = (
    rf"{_PY_LAUNCHER_RE}{_cli_exe_re('repo', _BATCH_OR_EXE_EXT_RE)}\s+upload\b"
)
_EMU_CLI_CMD_RE: str = (
    rf"{_PY_LAUNCHER_RE}"
    rf"{_cli_exe_re(_EMU_CLI_NAME_RE, _BATCH_OR_EXE_EXT_RE)}"
)

HELP_FLAG_PATTERN: re.Pattern[str] = re.compile(r"(?:^|\s)(?:-h|--help)\b")
REPO_UPLOAD_BRANCH_FLAG_PATTERN: re.Pattern[str] = re.compile(
    rf"(?:^|\s)--br(?:anch)?(?:=|\s+){_QUOTED_ARG_RE}"
)
REPO_UPLOAD_TAIL_PATTERN: re.Pattern[str] = re.compile(
    rf"(?m)(?:^|[;&|])\s*(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*(?:env\s+)?{_REPO_UPLOAD_CMD_RE}([^;&|]*)"
)
MAX_REPO_SUBPROJECT_SCAN_DEPTH: int = 3

# Single-value (`nargs=1`) option tokens accepted by `repo upload`, derived
# directly from the canonical Layer-1 `core.git_argv` facade definitions.
REPO_UPLOAD_VALUE_FLAGS: frozenset[str] = (
    frozenset(UPLOAD_LONG_VALUE_FLAGS) |
    frozenset(f"-{flag}" for flag in UPLOAD_SHORT_VALUES))

# Canonical error codes raised by `upload_range_resolver` / `upload_repo_ranges`.
ERR_UPLOAD_PROHIBITED_PLUMBING: str = "UPLOAD_PROHIBITED_PLUMBING"
ERR_UPLOAD_UNSAFE_CONFIG: str = "UPLOAD_UNSAFE_CONFIG"
ERR_UPLOAD_PROHIBITED_PUSH_MODE: str = "UPLOAD_PROHIBITED_PUSH_MODE"
ERR_UPLOAD_INVALID_REFSPEC: str = "UPLOAD_INVALID_REFSPEC"
ERR_UPLOAD_DISALLOWED_PUSH_OPTION: str = "UPLOAD_DISALLOWED_PUSH_OPTION"
ERR_UPLOAD_INVALID_GIT_DIR: str = "UPLOAD_INVALID_GIT_DIR"
ERR_UPLOAD_UNKNOWN_REPO_FLAG: str = "UPLOAD_UNKNOWN_REPO_FLAG"
ERR_UPLOAD_UNSUPPORTED_SUBCOMMAND: str = "UPLOAD_UNSUPPORTED_SUBCOMMAND"
ERR_UPLOAD_REPO_PROJECT_NOT_FOUND: str = "UPLOAD_REPO_PROJECT_NOT_FOUND"
ERR_UPLOAD_REPO_MANIFEST_EMPTY: str = "UPLOAD_REPO_MANIFEST_EMPTY"
ERR_UPLOAD_REPO_BRANCH_NOT_FOUND: str = "UPLOAD_REPO_BRANCH_NOT_FOUND"
ERR_UPLOAD_INVALID_SUBMANIFEST: str = "UPLOAD_INVALID_SUBMANIFEST"
ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED: str = "UPLOAD_REMOTE_TARGET_UNRESOLVED"
ERR_UPLOAD_SELF_REMOTE: str = "UPLOAD_SELF_REMOTE"

_MISE_UPLOAD_CMD_RE: str = (
    rf"{_cli_exe_re('mise', _BATCH_OR_EXE_EXT_RE)}\s+(?:run\s+)?(?:presubmit|submit)\b"
)
GERRIT_UPLOAD_CMD_PATTERN: re.Pattern[str] = re.compile(
    rf"(?m)(?:^|[;&|]\s*)(?:{_REPO_UPLOAD_CMD_RE}"
    rf"|{_EMU_CLI_CMD_RE}\s+(?:gerrit|cr)\s+upload\b"
    rf"|{_MISE_UPLOAD_CMD_RE}"
    rf"|{_cli_exe_re('git')}\s+(?:-C\s+(?:\"[^\"]+\"|'[^']+'|[^\s\"']+)\s+)*push\s+\S+\s+\S*refs/for/)"
)
REPO_DIR_CD_PATTERN: re.Pattern[str] = re.compile(
    r"(?m)(?:^|[;&|]\s*)cd\s+(?:/[dD]\s+)?(?:\"([^\"]+)\"|'([^']+)'|([^;&|<>\r\n]+?)(?=\s*(?:[;&|]|\d*[<>]|$)))"
)
GIT_C_FLAG_PATTERN: re.Pattern[str] = re.compile(rf"(?:^|\s)-C\s+{_QUOTED_ARG_RE}")
REPO_FLAG_PATTERN: re.Pattern[str] = re.compile(
    rf"(?:^|\s)--repo(?:-dir)?(?:=|\s+){_QUOTED_ARG_RE}"
)
_SEGMENT_ENV_PREFIX_RE: str = r"^\s*(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*"


def _segment_exe_re(name_re: str, ext_re: str = r"(?:\.exe)?") -> str:
    """Builds a pattern for the binary that starts a command segment.

    Accepts a bare name or a POSIX or Windows path, an optional extension, and optional
    quotes. Unlike `_cli_exe_re`, the name must start the word or follow a path
    separator, so `legit commit` is not a `git commit`.
    """
    return (
        rf"(?:\"(?:[^\"]*[/\\])?{name_re}{ext_re}\""
        rf"|'(?:[^']*[/\\])?{name_re}{ext_re}'"
        rf"|(?:[^\s\"';&|]*[/\\])?{name_re}{ext_re})"
    )


_GIT_OPT_ARG_RE: str = r"(?:\"[^\"]*\"|'[^']*'|[^\s\"']+)"
_GIT_PRE_SUBCMD_OPTS_RE: str = (
    rf"(?:\s+(?:-[Cc]\s+{_GIT_OPT_ARG_RE}"
    rf"|--(?:git-dir|work-tree)(?:=|\s+){_GIT_OPT_ARG_RE}"
    rf"|--no-pager|--bare))*"
)

GIT_COMMIT_SEGMENT_PATTERN: re.Pattern[str] = re.compile(
    rf"{_SEGMENT_ENV_PREFIX_RE}{_segment_exe_re('git')}"
    rf"{_GIT_PRE_SUBCMD_OPTS_RE}\s+commit\b"
)

EMU_LAUNCH_CMD_PATTERN: re.Pattern[str] = re.compile(
    r"\bemu-dev-cli\s+launch\s+(emulator|mesh)\b"
)
EMU_TEARDOWN_CMD_PATTERN: re.Pattern[str] = re.compile(
    r"\b(?:emu-dev-cli\s+mesh\s+teardown|adb\s+.*\bemu\s+kill|pkill\s+.*qemu)\b"
)
AVD_FLAG_PATTERN: re.Pattern[str] = re.compile(
    r"(?:-avd|--name|--prefix)\s+([a-zA-Z0-9_.-]+)"
)
WORKFLOW_STATE_FLAG_PATTERN: re.Pattern[str] = re.compile(
    r"--state(?:=|\s+)([a-zA-Z0-9_-]+)"
)

RAW_CC_BINARY_BLOCK_PATTERN: re.Pattern[str] = re.compile(
    r"(?<!with_manifest\s)\bcc_binary\s*\(([^)]*)\)", re.DOTALL
)
LINKSHARED_TRUE_PATTERN: re.Pattern[str] = re.compile(
    r"\blinkshared\s*=\s*True\b"
)
RAW_FSTREAM_PATTERN: re.Pattern[str] = re.compile(
    r"\bstd::(?:i|o)?fstream\b"
)
STATUSOR_HUNGARIAN_PATTERN: re.Pattern[str] = re.compile(
    r"\b(?:absl::StatusOr\s*<[^>]+>|auto)\s+([a-zA-Z0-9_]+_or|maybe_[a-zA-Z0-9_]+)\s*="
)
GRPC_RAW_REACTOR_INHERITANCE_PATTERN: re.Pattern[str] = re.compile(
    r"\b(?:class|struct)\s+(?!ErrorServerReader\b)((?:\w+::)*\w+)(?:\s+final)?\s*:(?!:)[^{;]*?"
    r"(?:::)?\bgrpc::(Server(?:Write|Read|Bidi)Reactor)\b",
    re.DOTALL,
)
GRPC_MANUAL_STATUS_SWITCH_PATTERN: re.Pattern[str] = re.compile(
    r"(?:\bswitch\s*\([^)]*\.(?:error_)?code\s*\(\s*\)\s*\)"
    r"|\bswitch\s*\([^)]*\)\s*\{[^}]*\bcase\s+(?:::)?(?:absl|grpc)::StatusCode::"
    r"|\bstatic_cast\s*<\s*(?:::)?(?:grpc|absl)::StatusCode\s*>\s*\([^)]*\.(?:error_)?code\s*\(\s*\)\s*\)"
    r"|\bTo(?:Grpc|Absl)Status\s*\()",
    re.DOTALL,
)
ABSL_MUTEX_LOCK_BY_POINTER_PATTERN: re.Pattern[str] = re.compile(
    r"\b(?:absl::)?((?:Reader|Writer|Releasable)?MutexLock)\s+\w+\s*[({]\s*&(?!&)"
)
CPP_COMMENT_PATTERN: re.Pattern[str] = re.compile(r"//[^\n]*|/\*.*?\*/", re.DOTALL)
ABSEIL_BAZEL_DEP_VERSION_PATTERN: re.Pattern[str] = re.compile(
    r'bazel_dep\(\s*name\s*=\s*"abseil-cpp"\s*,\s*version\s*=\s*"(\d{8})\.'
)
ABSL_MUTEX_LOCK_REFERENCE_MIN_LTS: int = 20250814
