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
"""Pure zero-I/O deep-frozen structural AST dataclasses for `core.shell_lexer`.

Internal data-model module; callers should import via `core.shell_lexer`.
All sequence/mapping fields are normalized to `tuple` or `MappingProxyType`.
Note: for `<<` / `<<-` heredocs, the delimiter `ShellToken` is placed on
`ShellRedirect.target_token` and inside `ShellCommandSpan.tokens` (not inside
`ShellLexResult.tokens`, keeping delimiter words distinct from argument words).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Final

from core.shell_lexer_types import (
    CommandHeaderKind,
    FrameEvent,
    FunctionBodyKind,
    FunctionStyle,
    PIPE_OPERATORS,
    ShellLexIssue,
    ShellToken,
    SubstitutionSpan,
)

__PURE_ZERO_IO__: Final[bool] = True


@dataclass(frozen=True)
class HeredocRedirect:
    """Parsed `<<` / `<<-` here-document attached to its owning command."""

    delimiter: str
    strip_tabs: bool
    delimiter_quoted: bool
    body_text: str
    substitutions: tuple[SubstitutionSpan, ...] = ()
    unterminated: bool = False
    raw_delimiter: str = ""
    raw_body_text: str = ""
    operator_start: int = 0
    operator_end: int = 0
    body_start: int = 0
    body_end: int = 0
    closing_line_start: int = 0
    closing_line_end: int = 0
    fd: str | None = None
    fd_is_var: bool = False
    command_index: int = -1

    def __post_init__(self) -> None:
        object.__setattr__(self, "substitutions", tuple(self.substitutions))

    @property
    def has_dynamic_expansion(self) -> bool:
        """Returns True when the body is unquoted and expands substitutions."""
        return (not self.delimiter_quoted) and bool(self.substitutions)


@dataclass(frozen=True)
class HerestringRedirect:
    """Parsed `<<<` here-string redirection attached to its owning command."""

    word_token: ShellToken | None
    substitutions: tuple[SubstitutionSpan, ...] = ()
    raw_text: str = ""
    unquoted_literal_value: str | None = None
    operator_start: int = 0
    operator_end: int = 0
    fd: str | None = None
    fd_is_var: bool = False
    has_dynamic_expansion: bool = False
    missing_word: bool = False
    command_index: int = -1

    def __post_init__(self) -> None:
        object.__setattr__(self, "substitutions", tuple(self.substitutions))


@dataclass(frozen=True)
class ShellRedirect:
    """Single I/O redirection attached to a command or compound block."""

    operator: str
    start: int
    end: int
    fd: str | None = None
    fd_is_var: bool = False
    target_token: ShellToken | None = None
    heredoc: HeredocRedirect | None = None
    herestring: HerestringRedirect | None = None
    missing_target: bool = False
    command_index: int = -1


@dataclass(frozen=True)
class FunctionHeader:
    """Stripped POSIX `fname ()` or Bash/Ksh `function fname [()]` header."""

    name: str
    raw_text: str
    start: int
    end: int
    style: FunctionStyle | str
    has_parens: bool
    body_kind: FunctionBodyKind | str = FunctionBodyKind.BRACE_GROUP

    def __post_init__(self) -> None:
        if not isinstance(self.style, FunctionStyle):
            object.__setattr__(self, "style", FunctionStyle(self.style))
        if not isinstance(self.body_kind, FunctionBodyKind):
            object.__setattr__(self, "body_kind",
                               FunctionBodyKind(self.body_kind))


@dataclass(frozen=True)
class CaseArm:
    """Pattern arm inside a `case <word> in ... esac` compound statement."""

    case_word: ShellToken | None
    patterns: tuple[ShellToken, ...] = ()
    start: int = 0
    end: int = 0
    had_leading_paren: bool = False
    terminator: str = ""
    command_indices: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "patterns", tuple(self.patterns))
        object.__setattr__(self, "command_indices", tuple(self.command_indices))


@dataclass(frozen=True)
class ShellComment:
    """Unquoted `#` shell comment captured with source span."""

    raw_text: str
    text: str
    start: int
    end: int
    line: int = 1


@dataclass(frozen=True)
class ShellCommandSpan:
    """One partitioned command span inside a `ShellLexResult`."""

    index: int
    start: int
    end: int
    raw_text: str
    full_start: int = 0
    tokens: tuple[ShellToken, ...] = ()
    prefix_keywords: tuple[ShellToken, ...] = ()
    assignments: tuple[ShellToken, ...] = ()
    word_tokens: tuple[ShellToken, ...] = ()
    redirects: tuple[ShellRedirect, ...] = ()
    heredocs: tuple[HeredocRedirect, ...] = ()
    herestrings: tuple[HerestringRedirect, ...] = ()
    substitutions: tuple[SubstitutionSpan, ...] = ()
    separator_before: str = ""
    separator_after: str = ""
    subshell_depth: int = 0
    brace_depth: int = 0
    enclosing_function: str | None = None
    in_case_arm: bool = False
    in_pipe_stdin: bool = False
    header_kind: CommandHeaderKind | str = CommandHeaderKind.NONE
    frame_events_before: tuple[FrameEvent, ...] = ()
    frame_events_after: tuple[FrameEvent, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.header_kind, CommandHeaderKind):
            object.__setattr__(self, "header_kind",
                               CommandHeaderKind(self.header_kind))
        object.__setattr__(self, "tokens", tuple(self.tokens))
        object.__setattr__(self, "prefix_keywords", tuple(self.prefix_keywords))
        object.__setattr__(self, "assignments", tuple(self.assignments))
        object.__setattr__(self, "word_tokens", tuple(self.word_tokens))
        object.__setattr__(self, "redirects", tuple(self.redirects))
        object.__setattr__(self, "heredocs", tuple(self.heredocs))
        object.__setattr__(self, "herestrings", tuple(self.herestrings))
        object.__setattr__(self, "substitutions", tuple(self.substitutions))
        object.__setattr__(self, "frame_events_before",
                           tuple(self.frame_events_before))
        object.__setattr__(self, "frame_events_after",
                           tuple(self.frame_events_after))

    @property
    def command_head_token(self) -> ShellToken | None:
        """Returns the first executable/argument token after assignments."""
        return self.word_tokens[0] if self.word_tokens else None

    @property
    def unquoted_command_head(self) -> str | None:
        """Returns the normalized literal command head, or None if dynamic."""
        head = self.command_head_token
        return head.unquoted_literal_value if head is not None else None

    @property
    def is_assignment_only(self) -> bool:
        """Returns True when the span contains only `VAR=val` assignments."""
        return bool(self.assignments) and not self.word_tokens

    @property
    def is_compound_header(self) -> bool:
        """Returns True for `for`/`select`/`case`/`cond`/`arith_cmd` spans."""
        return self.header_kind != CommandHeaderKind.NONE

    @property
    def piped_from_previous(self) -> bool:
        """Returns True when stdin receives output from a pipeline `|`/`|&`."""
        return self.separator_before in PIPE_OPERATORS or self.in_pipe_stdin

    @property
    def pipes_to_next(self) -> bool:
        """Returns True when stdout pipes directly into `|`/`|&`."""
        return self.separator_after in PIPE_OPERATORS

    @property
    def all_substitutions(self) -> tuple[SubstitutionSpan, ...]:
        """Returns token substitutions plus unquoted heredoc substitutions."""
        items: list[SubstitutionSpan] = list(self.substitutions)
        for hdoc in self.heredocs:
            items.extend(hdoc.substitutions)
        return tuple(items)

    @property
    def has_dynamic_expansion(self) -> bool:
        """Returns True if any token, herestring, or heredoc expands."""
        if any(t.has_dynamic_expansion for t in self.tokens):
            return True
        if any(hs.has_dynamic_expansion for hs in self.herestrings):
            return True
        return any(hd.has_dynamic_expansion for hd in self.heredocs)


def _freeze_heredoc_map(
    raw: Mapping[int, Sequence[HeredocRedirect]],
) -> Mapping[int, tuple[HeredocRedirect, ...]]:
    """Deep-freezes a command-index-to-heredocs mapping."""
    return MappingProxyType({int(k): tuple(v) for k, v in raw.items()})


@dataclass(frozen=True)
class ShellLexResult:
    """Complete deep-frozen output of `lex_shell_command`."""

    source: str
    posix: bool
    tokens: tuple[ShellToken, ...] = ()
    commands: tuple[ShellCommandSpan, ...] = ()
    heredocs: tuple[HeredocRedirect, ...] = ()
    herestrings: tuple[HerestringRedirect, ...] = ()
    compound_redirects: tuple[ShellRedirect, ...] = ()
    command_heredocs: Mapping[int, tuple[HeredocRedirect, ...]] = field(
        default_factory=lambda: MappingProxyType({}))
    substitutions: tuple[SubstitutionSpan, ...] = ()
    comments: tuple[ShellComment, ...] = ()
    function_headers: tuple[FunctionHeader, ...] = ()
    case_arms: tuple[CaseArm, ...] = ()
    issues: tuple[ShellLexIssue, ...] = ()
    warnings: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    trailing_frame_events: tuple[FrameEvent, ...] = ()
    has_unterminated_quote: bool = False
    has_unterminated_heredoc: bool = False
    has_unterminated_substitution: bool = False
    has_unclosed_compound: bool = False
    exceeded_nesting_depth: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "tokens", tuple(self.tokens))
        object.__setattr__(self, "commands", tuple(self.commands))
        object.__setattr__(self, "heredocs", tuple(self.heredocs))
        object.__setattr__(self, "herestrings", tuple(self.herestrings))
        object.__setattr__(self, "compound_redirects",
                           tuple(self.compound_redirects))
        object.__setattr__(self, "command_heredocs",
                           _freeze_heredoc_map(self.command_heredocs))
        object.__setattr__(self, "substitutions", tuple(self.substitutions))
        object.__setattr__(self, "comments", tuple(self.comments))
        object.__setattr__(self, "function_headers",
                           tuple(self.function_headers))
        object.__setattr__(self, "case_arms", tuple(self.case_arms))
        object.__setattr__(self, "issues", tuple(self.issues))
        object.__setattr__(self, "warnings", tuple(self.warnings))
        object.__setattr__(self, "errors", tuple(self.errors))
        object.__setattr__(self, "trailing_frame_events",
                           tuple(self.trailing_frame_events))

    @property
    def has_errors(self) -> bool:
        """Returns True on any lexical failure or unterminated state."""
        return (bool(self.errors) or self.has_unterminated_quote or
                self.has_unterminated_heredoc or
                self.has_unterminated_substitution or
                self.has_unclosed_compound or self.exceeded_nesting_depth)

    @property
    def has_dynamic_expansion(self) -> bool:
        """Returns True if any token, herestring, or heredoc body expands."""
        if any(t.has_dynamic_expansion for t in self.tokens):
            return True
        if any(hs.has_dynamic_expansion for hs in self.herestrings):
            return True
        return any(hd.has_dynamic_expansion for hd in self.heredocs)
