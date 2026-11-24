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
"""Pure zero-I/O `case`/command-position tracker for balanced `$(...)` scans.

Internal helper module; callers should import via `core.shell_lexer`.
Preserves command position across `time [-p]`, `f()`, `function f [()]`,
`coproc [NAME]`, and compound closers so unbalanced `)` in `case ... in
pat) ... ;; esac` arms never close an outer `$(...)` prematurely.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from core.shell_lexer_types import (
    CASE_TERMINATOR_OPERATORS,
    CMD_PREFIX_KEYWORDS,
    RESERVED_WORDS,
)

__PURE_ZERO_IO__: Final[bool] = True

# Keywords keeping the *next* token in command position.
_CMD_SUB_KEEP_POS: Final[frozenset[str]] = (
    (CMD_PREFIX_KEYWORDS - frozenset({"time", "coproc"})) | frozenset({"{"}))
_CLOSING_KEYWORDS: Final[frozenset[str]] = frozenset(
    {"}", "fi", "done", "esac"})


@dataclass
class CaseSubFrame:
    """Tracks one nested `case ... in ... esac` scope inside `$(...)`."""

    stage: str
    base_depth: int
    pat_paren: int = 0
    at_pat_start: bool = True


class SubCmdState:
    """Lightweight state machine tracking `case` arms inside `$(...)`.

    Tracks `time [-p]`, POSIX `fname ()`, Bash/Ksh `function fname [()]`,
    `coproc [NAME]`, and closing `}` / `fi` / `done` / `)` tokens so nested
    `case` blocks after any valid compound prefix stay properly framed.
    """

    __slots__ = (
        "after_close",
        "case_stack",
        "func_stage",
        "in_cmd_pos",
        "last_word_is_for",
        "paren_depth",
        "saw_coproc_name",
        "saw_time",
    )

    def __init__(self) -> None:
        self.case_stack: list[CaseSubFrame] = []
        self.in_cmd_pos: bool = True
        self.after_close: bool = False
        self.paren_depth: int = 0
        # Header lookahead states for `fname ()` and `function fname [()]`:
        # "", "posix_word", "posix_lparen", "kw_expect_name",
        # "kw_after_name", "kw_lparen"
        self.func_stage: str = ""
        self.saw_time: bool = False
        self.saw_coproc_name: str = ""
        self.last_word_is_for: bool = False

    def _top_at_depth(self) -> CaseSubFrame | None:
        if (self.case_stack and
                self.case_stack[-1].base_depth == self.paren_depth):
            return self.case_stack[-1]
        return None

    def in_case_pattern(self) -> bool:
        """Returns True when inside the `pattern` stage of an active `case`."""
        top = self._top_at_depth()
        return top is not None and top.stage == "pattern"

    def can_open_arith_cmd(self) -> bool:
        """Returns True when adjacent `((` can open `(( ... ))` / `for ((`."""
        if self.in_case_pattern():
            return False
        return (self.in_cmd_pos or self.last_word_is_for or
                self.func_stage in ("kw_after_name",) or self.saw_time or
                self.saw_coproc_name in ("expect", "named"))

    def on_word(self, word: str, was_quoted: bool) -> None:
        """Updates `case` / command-position state when a word finishes."""
        self.last_word_is_for = False
        top = self._top_at_depth()
        if top is not None:
            if top.stage == "word":
                top.stage = "in"
                self.in_cmd_pos = False
                self.after_close = False
                return
            if top.stage == "in":
                if not was_quoted and word == "in":
                    top.stage = "pattern"
                    top.at_pat_start = True
                    top.pat_paren = 0
                else:
                    self.case_stack.pop()
                self.in_cmd_pos = False
                self.after_close = False
                return
            if top.stage == "pattern":
                if not was_quoted and word == "esac" and top.at_pat_start:
                    self.case_stack.pop()
                    self.in_cmd_pos = False
                    self.after_close = True
                    return
                top.at_pat_start = False
                self.in_cmd_pos = False
                return
            if (top.stage == "body" and
                (self.in_cmd_pos or self.after_close) and not was_quoted and
                    word == "esac"):
                self.case_stack.pop()
                self.in_cmd_pos = False
                self.after_close = True
                return

        # `function` keyword header consumes `<name>` then stays in command pos.
        if self.func_stage == "kw_expect_name":
            self.func_stage = "kw_after_name"
            self.in_cmd_pos = True
            return
        if self.func_stage == "kw_after_name":
            self.func_stage = ""
        elif self.func_stage in ("posix_word", "posix_lparen", "kw_lparen"):
            self.func_stage = ""

        # `time -p <cmd>` retains command position after optional `-p`.
        if self.saw_time:
            self.saw_time = False
            if not was_quoted and word == "-p":
                self.in_cmd_pos = True
                return

        # `coproc [NAME] <compound>` keeps command position after optional NAME.
        if self.saw_coproc_name == "expect":
            if (not was_quoted and word not in RESERVED_WORDS and
                    "=" not in word):
                self.saw_coproc_name = "named"
                self.in_cmd_pos = True
                return
            self.saw_coproc_name = ""
        elif self.saw_coproc_name == "named":
            self.saw_coproc_name = ""

        if self.in_cmd_pos and not was_quoted:
            self.after_close = False
            if word == "case":
                self.case_stack.append(
                    CaseSubFrame(stage="word", base_depth=self.paren_depth))
                self.in_cmd_pos = False
                return
            if word == "function":
                self.func_stage = "kw_expect_name"
                self.in_cmd_pos = False
                return
            if word == "time":
                self.saw_time = True
                self.in_cmd_pos = True
                return
            if word == "coproc":
                self.saw_coproc_name = "expect"
                self.in_cmd_pos = True
                return
            if word == "for":
                self.last_word_is_for = True
                self.in_cmd_pos = False
                return
            if word in _CMD_SUB_KEEP_POS:
                self.in_cmd_pos = True
                return
            if word in _CLOSING_KEYWORDS:
                self.in_cmd_pos = True
                self.after_close = True
                return
            if word not in RESERVED_WORDS and "=" not in word:
                self.func_stage = "posix_word"
            self.in_cmd_pos = False
            return

        if self.after_close and not was_quoted and word in _CLOSING_KEYWORDS:
            self.in_cmd_pos = True
            self.after_close = True
            return

        self.in_cmd_pos = False
        self.after_close = False

    def on_lparen(self) -> None:
        """Handles an unquoted `(` inside `$(...)`."""
        self.last_word_is_for = False
        self.saw_time = False
        self.saw_coproc_name = ""
        top = self._top_at_depth()
        if top is not None and top.stage == "pattern":
            if top.at_pat_start:
                top.at_pat_start = False
            else:
                top.pat_paren += 1
            return
        if self.func_stage == "posix_word":
            self.func_stage = "posix_lparen"
        elif self.func_stage == "kw_after_name":
            self.func_stage = "kw_lparen"
        else:
            self.func_stage = ""
        self.paren_depth += 1
        self.in_cmd_pos = True
        self.after_close = False

    def on_rparen(self) -> bool:
        """Handles `)`. Returns True if it closes the outer substitution."""
        self.last_word_is_for = False
        self.saw_time = False
        self.saw_coproc_name = ""
        top = self._top_at_depth()
        if top is not None and top.stage == "pattern":
            if top.pat_paren > 0:
                top.pat_paren -= 1
            else:
                top.stage = "body"
                self.in_cmd_pos = True
                self.after_close = False
            return False
        if self.paren_depth > 0:
            self.paren_depth -= 1
            if self.func_stage in ("posix_lparen", "kw_lparen"):
                # Completed `fname ()` or `function fname ()`: next token is
                # the function body in command position (e.g. `f() case ...`).
                self.func_stage = ""
                self.in_cmd_pos = True
                self.after_close = False
            else:
                self.func_stage = ""
                self.in_cmd_pos = False
                self.after_close = True
            return False
        return True

    def on_separator(self, op: str) -> None:
        """Handles list separators and `case` terminators inside `$(...)`."""
        self.last_word_is_for = False
        self.saw_time = False
        self.saw_coproc_name = ""
        top = self._top_at_depth()
        if top is not None:
            if op in CASE_TERMINATOR_OPERATORS and top.stage == "body":
                top.stage = "pattern"
                top.at_pat_start = True
                top.pat_paren = 0
                self.in_cmd_pos = True
                self.after_close = False
                self.func_stage = ""
                return
            if op == "|" and top.stage == "pattern":
                top.at_pat_start = False
                return
            if op == "\n" and top.stage in ("word", "in", "pattern"):
                return
            if top.stage in ("word", "in", "pattern"):
                self.case_stack.pop()
        if op == "\n" and self.func_stage == "kw_after_name":
            self.in_cmd_pos = True
            return
        self.func_stage = ""
        self.in_cmd_pos = True
        self.after_close = False
