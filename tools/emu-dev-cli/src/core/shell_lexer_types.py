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
"""Pure zero-I/O enums, shared constants, and token types for `shell_lexer`.

Internal data-model module; callers should import via `core.shell_lexer`.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Final

__PURE_ZERO_IO__: Final[bool] = True

MAX_LEX_NESTING_DEPTH: Final[int] = 64
# Upper bound keeps nested recursive dispatch safely under default Python stack.
MAX_ALLOWED_NESTING_DEPTH: Final[int] = 128
# Cap raw NUL diagnostics so pathological NUL-only inputs cannot bloat memory.
MAX_NUL_BYTE_ISSUES: Final[int] = 16

POSIX_BLANK_CHARS: Final[frozenset[str]] = frozenset({" ", "\t"})

SPECIAL_VAR_CHARS: Final[frozenset[str]] = frozenset(set("!#$*-0123456789?@"))

# Single source of truth for word / heredoc-delimiter stop characters.
# Bare `\r` is intentionally excluded: under POSIX LF-only mode `\r` is literal.
WORD_STOP_CHARS: Final[frozenset[str]] = frozenset(
    {" ", "\t", "\n", ";", "&", "|", "(", ")", "<", ">"})

# POSIX 2.2.3 double-quote escapable characters; shared with heredoc delimiters.
DQUOTE_ESCAPABLES: Final[frozenset[str]] = frozenset({"$", "`", '"', "\\"})
# POSIX 2.6.3 / 2.7.4 backslash escapes inside unquoted backticks and heredocs.
BACKTICK_BARE_ESCAPABLES: Final[frozenset[str]] = frozenset({"$", "`", "\\"})
BACKTICK_DQUOTE_ESCAPABLES: Final[frozenset[str]] = DQUOTE_ESCAPABLES
HEREDOC_ESCAPABLES: Final[frozenset[str]] = BACKTICK_BARE_ESCAPABLES

MULTI_CHAR_OPERATORS: Final[tuple[str, ...]] = (
    ";;&",
    ";;",
    ";&",
    "&&",
    "||",
    "|&",
)

SINGLE_CHAR_OPERATORS: Final[frozenset[str]] = frozenset(
    {"\n", "&", "(", ")", ";", "|"})

LIST_SEPARATOR_OPERATORS: Final[frozenset[str]] = frozenset(
    {"\n", "&", "&&", ";", ";&", ";;", ";;&", "|", "|&", "||"})

PIPELINE_AND_LIST_CONTINUATION_OPS: Final[frozenset[str]] = frozenset(
    {"|", "|&", "&&", "||"})

PIPE_OPERATORS: Final[frozenset[str]] = frozenset({"|", "|&"})

CASE_TERMINATOR_OPERATORS: Final[frozenset[str]] = frozenset(
    {";&", ";;", ";;&"})

REDIRECT_OPERATORS: Final[tuple[str, ...]] = (
    "<<<",
    "<<-",
    "<<",
    "&>>",
    "&>",
    ">>",
    ">|",
    "<>",
    "<&",
    ">&",
    "<",
    ">",
)

POSIX_STRICT_REDIRECT_OPERATORS: Final[tuple[str, ...]] = (
    "<<<",
    "<<-",
    "<<",
    ">>",
    ">|",
    "<>",
    "<&",
    ">&",
    "<",
    ">",
)

RESERVED_WORDS: Final[frozenset[str]] = frozenset({
    "!",
    "[[",
    "]]",
    "case",
    "coproc",
    "do",
    "done",
    "elif",
    "else",
    "esac",
    "fi",
    "for",
    "function",
    "if",
    "in",
    "select",
    "then",
    "time",
    "until",
    "while",
    "{",
    "}",
})

CMD_PREFIX_KEYWORDS: Final[frozenset[str]] = frozenset({
    "!",
    "coproc",
    "do",
    "elif",
    "else",
    "if",
    "then",
    "time",
    "until",
    "while",
})

GLOB_META_CHARS: Final[frozenset[str]] = frozenset({"*", "?", "["})


class TokenKind(str, Enum):
    """High-level lexical category for a tokenized shell unit."""

    WORD = "word"
    OPERATOR = "operator"
    REDIRECT = "redirect"
    RESERVED_WORD = "reserved_word"


class SubstitutionKind(str, Enum):
    """Category of an embedded dynamic shell expansion or substitution."""

    COMMAND = "command"
    BACKTICK = "backtick"
    PARAMETER = "parameter"
    ARITHMETIC = "arithmetic"
    PROCESS_IN = "process_in"
    PROCESS_OUT = "process_out"
    VARIABLE = "variable"
    LOCALE_QUOTE = "locale_quote"


class ParenRole(str, Enum):
    """Disambiguated syntactic role of `(` and `)` operator tokens."""

    NONE = "none"
    SUBSHELL_OPEN = "subshell_open"
    SUBSHELL_CLOSE = "subshell_close"
    CASE_ARM_OPEN = "case_arm_open"
    CASE_ARM_CLOSE = "case_arm_close"
    FUNC_DEF_OPEN = "func_def_open"
    FUNC_DEF_CLOSE = "func_def_close"
    ARRAY_OPEN = "array_open"
    ARRAY_CLOSE = "array_close"
    COND_GROUP_OPEN = "cond_group_open"
    COND_GROUP_CLOSE = "cond_group_close"
    ARITH_OPEN = "arith_open"
    ARITH_CLOSE = "arith_close"


class QuoteKind(str, Enum):
    """Quoting context of a contiguous fragment within a shell word."""

    UNQUOTED = "unquoted"
    SINGLE = "single"
    DOUBLE = "double"
    ANSI_C = "ansi_c"
    LOCALE = "locale"
    BACKSLASH = "backslash"
    SUBSTITUTION = "substitution"


class IssueSeverity(str, Enum):
    """Severity tag for a `ShellLexIssue`."""

    ERROR = "error"
    WARNING = "warning"


class FrameEventKind(str, Enum):
    """Typed scope-transition event emitted around compound boundaries."""

    PUSH_SUBSHELL = "push_subshell"
    POP_SUBSHELL = "pop_subshell"
    PUSH_BRACE = "push_brace"
    POP_BRACE = "pop_brace"
    ENTER_FUNC = "enter_func"
    EXIT_FUNC = "exit_func"


class FunctionStyle(str, Enum):
    """Syntax variant of a stripped shell function header."""

    POSIX = "posix"
    KEYWORD = "keyword"


class FunctionBodyKind(str, Enum):
    """Syntactic body shape following a function definition header."""

    BRACE_GROUP = "brace_group"
    SUBSHELL = "subshell"
    COMPOUND = "compound"
    SIMPLE = "simple"
    MISSING = "missing"


class CommandHeaderKind(str, Enum):
    """Structural header kind for non-simple `ShellCommandSpan` entries."""

    NONE = ""
    FOR = "for"
    SELECT = "select"
    FOR_ARITH = "for_arith"
    ARITH_CMD = "arith_cmd"
    CASE = "case"
    COND = "cond"


@dataclass(frozen=True, slots=True)
class FrameEvent:
    """Typed scope-transition event (`name` avoids `:` ambiguity in funcs)."""

    kind: FrameEventKind
    name: str | None = None


@dataclass(frozen=True)
class ShellLexIssue:
    """Fail-closed warning or error captured without raising during lexing."""

    kind: str
    message: str
    start: int
    end: int
    line: int = 1
    column: int = 1
    severity: IssueSeverity | str = IssueSeverity.ERROR

    def __post_init__(self) -> None:
        if not isinstance(self.severity, IssueSeverity):
            object.__setattr__(self, "severity", IssueSeverity(self.severity))


@dataclass(frozen=True)
class SubstitutionSpan:
    """Span of a shell substitution (`$(...)`, backtick, `${...}`, etc.)."""

    kind: SubstitutionKind
    raw_text: str
    inner_text: str
    start: int
    end: int
    in_double_quotes: bool = False
    in_heredoc: bool = False
    unterminated: bool = False
    depth: int = 1
    var_name: str | None = None
    children: tuple[SubstitutionSpan, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "children", tuple(self.children))


@dataclass(frozen=True, slots=True)
class DoubleQuoteScanResult:
    """Frozen structured result of scanning `\"...\"` or `$\"...\"`."""

    next_pos: int
    literal: str | None
    substitutions: tuple[SubstitutionSpan, ...]
    has_backslash: bool
    unterminated: bool


@dataclass(frozen=True)
class WordPart:
    """Single quoted, escaped, literal, or substitution fragment of a word."""

    kind: QuoteKind
    raw_text: str
    literal_value: str | None
    start: int
    end: int
    substitution: SubstitutionSpan | None = None


@dataclass(frozen=True)
class ShellToken:
    """Immutable token produced by the POSIX/Bash shell lexer."""

    kind: TokenKind
    raw_text: str
    start: int
    end: int
    unquoted_literal_value: str | None = None
    operator: str | None = None
    line: int = 1
    column: int = 1
    has_quotes: bool = False
    has_single_quote: bool = False
    has_double_quote: bool = False
    has_ansi_c_quote: bool = False
    has_locale_quote: bool = False
    has_backslash_escape: bool = False
    has_dynamic_expansion: bool = False
    has_unquoted_glob: bool = False
    has_tilde_prefix: bool = False
    has_nul_byte: bool = False
    is_reserved_word: bool = False
    is_assignment_word: bool = False
    assignment_name: str | None = None
    assignment_append: bool = False
    assignment_value_raw: str | None = None
    assignment_value_literal: str | None = None
    paren_role: ParenRole = ParenRole.NONE
    io_number: str | None = None
    fd_var_name: str | None = None
    command_index: int = -1
    unterminated: bool = False
    substitutions: tuple[SubstitutionSpan, ...] = ()
    parts: tuple[WordPart, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "substitutions", tuple(self.substitutions))
        object.__setattr__(self, "parts", tuple(self.parts))

    @property
    def is_quoted(self) -> bool:
        """Returns True if any quote or backslash escape modified the token."""
        return self.has_quotes or self.has_backslash_escape

    @property
    def effective_text(self) -> str:
        """Returns unquoted literal text when static, else the raw slice."""
        if self.unquoted_literal_value is not None:
            return self.unquoted_literal_value
        return self.raw_text
