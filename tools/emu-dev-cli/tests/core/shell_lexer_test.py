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
"""Hermetic unit tests for pure zero-I/O `core.shell_lexer*`."""

from __future__ import annotations

import ast
from dataclasses import FrozenInstanceError
from pathlib import Path
import sys
import time
import unittest

from core import architecture_policies as ap
from core import shell_lexer
from core.shell_lexer import (
    CaseArm,
    CommandHeaderKind,
    FrameEvent,
    FrameEventKind,
    FunctionBodyKind,
    FunctionHeader,
    FunctionStyle,
    HeredocRedirect,
    HerestringRedirect,
    IssueSeverity,
    MAX_ALLOWED_NESTING_DEPTH,
    MAX_LEX_NESTING_DEPTH,
    ParenRole,
    QuoteKind,
    ShellCommandSpan,
    ShellComment,
    ShellLexIssue,
    ShellLexResult,
    ShellRedirect,
    ShellToken,
    SubstitutionKind,
    SubstitutionSpan,
    TokenKind,
    WordPart,
    default_posix,
    lex_shell_command,
    split_assignment_word,
)

REPO_ROOT: Path = Path(__file__).absolute().parents[2]
_LEGACY_TYPING_NAMES: frozenset[str] = frozenset({
    "Callable",
    "Dict",
    "List",
    "Optional",
    "Set",
    "Tuple",
    "Union",
})


def _assert_invariants(test: unittest.TestCase, res: ShellLexResult) -> None:
    """Asserts slice bounds and exact substring invariants across `res`."""
    src = res.source
    n = len(src)
    for tok in res.tokens:
        test.assertGreaterEqual(tok.start, 0)
        test.assertLessEqual(tok.start, tok.end)
        test.assertLessEqual(tok.end, n)
        test.assertEqual(src[tok.start:tok.end], tok.raw_text)
    for cmd in res.commands:
        test.assertGreaterEqual(cmd.start, 0)
        test.assertLessEqual(cmd.start, cmd.end)
        test.assertLessEqual(cmd.end, n)
        test.assertEqual(src[cmd.start:cmd.end], cmd.raw_text)
        test.assertLessEqual(cmd.full_start, cmd.start)
    for com in res.comments:
        test.assertEqual(src[com.start:com.end], com.raw_text)
    for sub in res.substitutions:
        test.assertEqual(src[sub.start:sub.end], sub.raw_text)
    for hd in res.heredocs:
        test.assertEqual(src[hd.body_start:hd.body_end], hd.raw_body_text)


def _find_legacy_typing_imports(text: str) -> list[str]:
    """Inspects AST for legacy `from typing import Optional/Union/Callable`."""
    tree = ast.parse(text)
    bad: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "typing":
            for alias in node.names:
                if alias.name in _LEGACY_TYPING_NAMES:
                    bad.append(alias.name)
    return bad


class PurityAndExportsTest(unittest.TestCase):
    """Validates `__PURE_ZERO_IO__`, LOC caps, headers, and frozen outputs."""

    def test_all_shell_lexer_modules_pass_purity_and_loc_caps(self) -> None:
        core_dir = REPO_ROOT / "src" / "core"
        files = sorted(core_dir.glob("shell_lexer*.py"))
        self.assertGreaterEqual(len(files), 1)
        for path in files:
            rel = path.relative_to(REPO_ROOT).as_posix()
            text = path.read_text(encoding="utf-8")
            with self.subTest(module=rel):
                self.assertIn("Copyright 2026 The Android Open Source Project",
                              text)
                self.assertIn("from __future__ import annotations", text)
                self.assertIn("__PURE_ZERO_IO__: Final[bool] = True", text)
                self.assertEqual(_find_legacy_typing_imports(text), [])
                self.assertEqual(ap.validate_pure_zero_io_module(text, rel), [])
                loc = len(text.splitlines())
                self.assertLessEqual(
                    loc,
                    ap.DEFAULT_MAX_FILE_LOC,
                    f"{rel} is {loc} LOC (cap {ap.DEFAULT_MAX_FILE_LOC})",
                )

    def test_all_reexports_exist_and_default_posix(self) -> None:
        for name in shell_lexer.__all__:
            self.assertTrue(hasattr(shell_lexer, name), name)
        self.assertTrue(default_posix("linux"))
        self.assertTrue(default_posix("darwin"))
        self.assertFalse(default_posix("win32"))
        self.assertIsInstance(default_posix(), bool)

    def test_argument_validation(self) -> None:
        with self.assertRaises(TypeError):
            lex_shell_command(123)  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            lex_shell_command("echo hi", max_depth=True)
        with self.assertRaises(TypeError):
            lex_shell_command("echo hi",
                              max_depth="8")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            lex_shell_command("echo hi", max_depth=0)
        with self.assertRaises(ValueError):
            lex_shell_command("echo hi",
                              max_depth=MAX_ALLOWED_NESTING_DEPTH + 1)

    def test_deep_frozen_container_normalization(self) -> None:
        raw_sub = SubstitutionSpan(
            kind=SubstitutionKind.COMMAND,
            raw_text="$(x)",
            inner_text="x",
            start=0,
            end=4,
            children=[],  # type: ignore[arg-type]
        )
        self.assertIsInstance(raw_sub.children, tuple)
        tok = ShellToken(TokenKind.WORD, "a", 0, 1, unquoted_literal_value="a")
        self.assertEqual(tok.effective_text, "a")
        dyn_tok = ShellToken(TokenKind.WORD, "$x", 0, 2)
        self.assertEqual(dyn_tok.effective_text, "$x")
        hd = HeredocRedirect("EOF",
                             False,
                             False,
                             "hi\n",
                             substitutions=[raw_sub])  # type: ignore[arg-type]
        self.assertIsInstance(hd.substitutions, tuple)
        self.assertTrue(hd.has_dynamic_expansion)
        hd_q = HeredocRedirect("EOF",
                               False,
                               True,
                               "hi\n",
                               substitutions=[raw_sub
                                             ])  # type: ignore[arg-type]
        self.assertFalse(hd_q.has_dynamic_expansion)
        hs = HerestringRedirect(tok, substitutions=[raw_sub
                                                   ])  # type: ignore[arg-type]
        self.assertIsInstance(hs.substitutions, tuple)
        arm = CaseArm(tok, patterns=[tok],
                      command_indices=[0])  # type: ignore[arg-type]
        self.assertIsInstance(arm.patterns, tuple)
        self.assertIsInstance(arm.command_indices, tuple)
        src_map = {0: [hd]}
        res = ShellLexResult(source="x", posix=True, command_heredocs=src_map)
        src_map[0] = []
        self.assertEqual(len(res.command_heredocs[0]), 1)
        with self.assertRaises(TypeError):
            res.command_heredocs[1] = ()  # type: ignore[index]
        with self.assertRaises(FrozenInstanceError):
            res.posix = False  # type: ignore[misc]
        for inst in (
                ShellLexIssue("k", "m", 0, 1),
                WordPart(QuoteKind.UNQUOTED, "a", "a", 0, 1),
                ShellRedirect(">", 0, 1),
                FunctionHeader("f", "f()", 0, 3, FunctionStyle.POSIX, True),
                FrameEvent(FrameEventKind.PUSH_BRACE),
                ShellComment("# x", " x", 0, 3),
                ShellCommandSpan(0, 0, 1, "a"),
        ):
            with self.assertRaises(FrozenInstanceError):
                inst.kind = "bad"  # type: ignore[misc,attr-defined]

    def test_result_flag_properties_and_enum_coercion(self) -> None:
        self.assertTrue(
            ShellLexResult("x", True, has_unclosed_compound=True).has_errors)
        self.assertTrue(
            ShellLexResult("x", True, exceeded_nesting_depth=True).has_errors)
        dyn_hs = HerestringRedirect(None, has_dynamic_expansion=True)
        self.assertTrue(
            ShellLexResult("x", True,
                           herestrings=(dyn_hs,)).has_dynamic_expansion)
        self.assertTrue(
            ShellCommandSpan(0, 0, 1, "x",
                             herestrings=(dyn_hs,)).has_dynamic_expansion)
        issue = ShellLexIssue("k", "m", 0, 1, severity="warning")
        self.assertEqual(issue.severity, IssueSeverity.WARNING)
        hdr = FunctionHeader("f", "f()", 0, 3, "posix", True, "subshell")
        self.assertEqual(hdr.style, FunctionStyle.POSIX)
        self.assertEqual(hdr.body_kind, FunctionBodyKind.SUBSHELL)
        span = ShellCommandSpan(0, 0, 1, "x", header_kind="for_arith")
        self.assertEqual(span.header_kind, CommandHeaderKind.FOR_ARITH)
        self.assertIsNone(
            split_assignment_word(ShellToken(TokenKind.OPERATOR, ";", 0, 1)))


class QuotesAndEscapesTest(unittest.TestCase):
    """Tests quoting forms, unquoted_literal_value, and backslash escapes."""

    def test_empty_whitespace_and_comments(self) -> None:
        for text in ("", "  \t  ", "\n\n", "\\\n  "):
            res = lex_shell_command(text, posix=True)
            self.assertEqual(res.commands, ())
            self.assertFalse(res.has_errors, text)
            _assert_invariants(self, res)
        for text in ("\r\n\r\n", "\\\n  \\\r\n"):
            res = lex_shell_command(text, posix=True, allow_crlf=True)
            self.assertEqual(res.commands, ())
            self.assertFalse(res.has_errors, text)

        c1 = lex_shell_command("# just comment", posix=True)
        self.assertEqual(len(c1.comments), 1)
        self.assertEqual(c1.comments[0].text, " just comment")
        self.assertEqual(c1.commands, ())

        c2 = lex_shell_command("echo hi # ignore 'quote; git push\necho ok",
                               posix=True)
        self.assertEqual([c.raw_text for c in c2.commands],
                         ["echo hi", "echo ok"])
        self.assertEqual(c2.comments[0].raw_text, "# ignore 'quote; git push")
        self.assertFalse(c2.has_unterminated_quote)

        c3 = lex_shell_command("echo foo#bar HEAD@{0}#tag ${#ARR} $# \\#lit",
                               posix=True)
        self.assertEqual(c3.comments, ())
        words = c3.commands[0].word_tokens
        self.assertEqual(words[1].unquoted_literal_value, "foo#bar")
        self.assertEqual(words[2].unquoted_literal_value, "HEAD@{0}#tag")
        self.assertEqual(words[5].unquoted_literal_value, "#lit")

    def test_command_head_evasion_normalization(self) -> None:
        cases = (
            ('"git" push', "git"),
            ("'git' push", "git"),
            ("\\git push", "git"),
            ('g"i"t push', "git"),
            ("g'i't push", "git"),
            ("g\\it push", "git"),
            ('""git"" push', "git"),
            ("''repo'' upload", "repo"),
            ("$'git' push", "git"),
            ("$'\\x67\\x69\\x74' push", "git"),
            ("$'gi\\164' push", "git"),
            ("$'\\u0067\\U00000069t' push", "git"),
            ("g\\\nit push", "git"),
            ("'g'\\\nit push", "git"),
        )
        for cmd_text, expected in cases:
            with self.subTest(cmd=cmd_text):
                res = lex_shell_command(cmd_text, posix=True)
                self.assertEqual(len(res.commands), 1)
                self.assertEqual(res.commands[0].unquoted_command_head,
                                 expected)
                self.assertFalse(res.has_errors)
                _assert_invariants(self, res)

    def test_crlf_line_endings_opt_in_vs_strict_lf(self) -> None:
        # With explicit allow_crlf=True, CRLF is normalized.
        merged = lex_shell_command("g\\\r\nit push",
                                   posix=True,
                                   allow_crlf=True)
        self.assertEqual(merged.commands[0].unquoted_command_head, "git")
        self.assertFalse(merged.has_errors)
        pair = lex_shell_command("echo hi\r\necho bye",
                                 posix=True,
                                 allow_crlf=True)
        self.assertEqual([c.raw_text for c in pair.commands],
                         ["echo hi", "echo bye"])
        cmt = lex_shell_command("echo hi # note\r\necho ok",
                                posix=True,
                                allow_crlf=True)
        self.assertEqual(cmt.comments[0].raw_text, "# note")

        # Default LF-only POSIX mode (`allow_crlf=False`) does NOT merge `\<CR>`.
        raw = lex_shell_command("echo a\\\r\ngit push", posix=True)
        self.assertEqual([c.unquoted_command_head for c in raw.commands],
                         ["echo", "git"])
        self.assertTrue(raw.has_errors)
        self.assertTrue(any(i.kind == "crlf_ambiguity" for i in raw.issues))

        # Backslash before CRLF inside double quote also triggers error.
        dq = lex_shell_command('echo "a\\\r\nb"', posix=True)
        self.assertTrue(dq.has_errors)
        self.assertTrue(any(i.kind == "crlf_ambiguity" for i in dq.issues))

    def test_double_backslash_does_not_suppress_substitutions(self) -> None:
        dq = lex_shell_command(
            r'echo "\\$x" "\\$(git push)" "\\`id`" "\\\$lit"', posix=True)
        w = dq.commands[0].word_tokens
        self.assertTrue(w[1].has_dynamic_expansion)
        self.assertEqual(w[1].substitutions[0].kind, SubstitutionKind.VARIABLE)
        self.assertTrue(w[2].has_dynamic_expansion)
        self.assertEqual(w[2].substitutions[0].inner_text, "git push")
        self.assertTrue(w[3].has_dynamic_expansion)
        self.assertEqual(w[3].substitutions[0].inner_text, "id")
        self.assertFalse(w[4].has_dynamic_expansion)
        self.assertEqual(w[4].unquoted_literal_value, r"\$lit")

        bare = lex_shell_command(r"echo \\$(git push) \\\$lit", posix=True)
        bw = bare.commands[0].word_tokens
        self.assertEqual(bw[1].substitutions[0].inner_text, "git push")
        self.assertEqual(bw[2].unquoted_literal_value, r"\$lit")

        hd = lex_shell_command("cat <<EOF\n\\\\$(git push)\n\\\\\\$lit\nEOF\n",
                               posix=True)
        self.assertEqual(len(hd.heredocs[0].substitutions), 1)
        self.assertEqual(hd.heredocs[0].substitutions[0].inner_text, "git push")

        bt_bs = lex_shell_command(r"echo `echo \\` after", posix=True)
        self.assertFalse(bt_bs.has_errors)
        self.assertEqual(bt_bs.substitutions[0].inner_text, "echo \\")
        self.assertEqual(bt_bs.commands[0].word_tokens[2].raw_text, "after")

    def test_empty_substitutions(self) -> None:
        emp = lex_shell_command("echo ${} $() $(()) ``", posix=True)
        self.assertFalse(emp.has_errors, emp.issues)
        self.assertEqual(
            [s.kind for s in emp.substitutions],
            [
                SubstitutionKind.PARAMETER,
                SubstitutionKind.COMMAND,
                SubstitutionKind.ARITHMETIC,
                SubstitutionKind.BACKTICK,
            ],
        )

    def test_standalone_redirect_and_post_assignment_keywords(self) -> None:
        solo = lex_shell_command(">out.txt", posix=True)
        self.assertIsNone(solo.commands[0].command_head_token)
        self.assertIsNone(solo.commands[0].unquoted_command_head)
        post_a = lex_shell_command("FOO=1 if; FOO=1 { a; }", posix=True)
        self.assertFalse(post_a.commands[0].word_tokens[0].is_reserved_word)
        self.assertFalse(post_a.commands[1].word_tokens[0].is_reserved_word)
        piped = lex_shell_command("echo a | ! bash; echo b | time bash",
                                  posix=True)
        self.assertTrue(piped.commands[1].piped_from_previous)
        self.assertEqual(piped.commands[1].unquoted_command_head, "bash")
        self.assertTrue(piped.commands[3].piped_from_previous)
        self.assertEqual(piped.commands[3].unquoted_command_head, "bash")
        assign_cont = lex_shell_command("FO\\\nO=\\\nbar", posix=True)
        a_tok = assign_cont.commands[0].assignments[0]
        self.assertEqual(a_tok.assignment_name, "FOO")
        self.assertEqual(a_tok.assignment_value_literal, "bar")

    def test_single_and_double_quote_escapes(self) -> None:
        res = lex_shell_command(
            r'''echo '' "" '$HOME' "a\$b\`c\"d\\e\nf" "x\
y" "bare$" "$"''',
            posix=True,
        )
        words = res.commands[0].word_tokens
        self.assertEqual(words[1].unquoted_literal_value, "")
        self.assertTrue(words[1].has_single_quote)
        self.assertEqual(words[2].unquoted_literal_value, "")
        self.assertTrue(words[2].has_double_quote)
        self.assertEqual(words[3].unquoted_literal_value, "$HOME")
        self.assertFalse(words[3].has_dynamic_expansion)
        self.assertEqual(words[4].unquoted_literal_value, 'a$b`c"d\\e\\nf')
        self.assertTrue(words[4].has_backslash_escape)
        self.assertEqual(words[5].unquoted_literal_value, "xy")
        self.assertEqual(words[6].unquoted_literal_value, "bare$")
        self.assertEqual(words[7].unquoted_literal_value, "$")
        self.assertFalse(res.has_dynamic_expansion)

        esc = lex_shell_command(r"\; \| \& \( \) \< \> \{ \} \$HOME \`x\`",
                                posix=True)
        self.assertEqual(
            [w.unquoted_literal_value for w in esc.commands[0].word_tokens],
            [";", "|", "&", "(", ")", "<", ">", "{", "}", "$HOME", "`x`"],
        )

    def test_ansi_c_quote_escapes_and_warnings(self) -> None:
        res = lex_shell_command(
            r"echo $'\a\b\e\E\f\n\r\t\v\\\'\"\?' "
            r"$'\7\101\377\401' $'\x41\x' $'\u2603\u' $'\U0001F680\U' "
            r"$'\ca\cA\c[\c?\c\\' $'\z'",
            posix=True,
        )
        self.assertFalse(res.has_errors, res.issues)
        w = res.commands[0].word_tokens
        self.assertEqual(w[1].unquoted_literal_value,
                         "\a\b\x1b\x1b\f\n\r\t\v\\'\"?")
        self.assertTrue(w[1].has_ansi_c_quote)
        self.assertFalse(w[1].has_dynamic_expansion)
        self.assertEqual(w[2].unquoted_literal_value, "\x07A\xff\x01")
        self.assertEqual(w[3].unquoted_literal_value, "A\\x")
        self.assertEqual(w[4].unquoted_literal_value, "\u2603\\u")
        self.assertEqual(w[5].unquoted_literal_value, "\U0001F680\\U")
        self.assertEqual(w[6].unquoted_literal_value, "\x01\x01\x1b\x7f\x1c")
        self.assertEqual(w[7].unquoted_literal_value, "\\z")

        bad_uni = lex_shell_command(r"echo $'\uD800' $'\U00110000'", posix=True)
        self.assertEqual(
            bad_uni.commands[0].word_tokens[1].unquoted_literal_value, "\ufffd")
        self.assertEqual(
            bad_uni.commands[0].word_tokens[2].unquoted_literal_value, "\ufffd")
        self.assertEqual(len(bad_uni.warnings), 2)

        for bad in ("$'", "$'abc\\", "$'\\c", "$'\\c\\"):
            r = lex_shell_command(bad, posix=True)
            self.assertTrue(r.has_unterminated_quote, bad)
            self.assertTrue(r.has_errors, bad)

        dq = lex_shell_command('echo "$\'foo\'"', posix=True)
        self.assertEqual(dq.commands[0].word_tokens[1].unquoted_literal_value,
                         "$'foo'")
        self.assertFalse(dq.commands[0].word_tokens[1].has_ansi_c_quote)

    def test_locale_quote_marks_dynamic_and_scans_inner(self) -> None:
        res = lex_shell_command('echo $"hello $(git push) $USER \\"ok\\""',
                                posix=True)
        tok = res.commands[0].word_tokens[1]
        self.assertTrue(tok.has_locale_quote)
        self.assertTrue(tok.has_quotes)
        self.assertTrue(tok.has_backslash_escape)
        self.assertTrue(tok.has_dynamic_expansion)
        self.assertIsNone(tok.unquoted_literal_value)
        loc = tok.substitutions[0]
        self.assertEqual(loc.kind, SubstitutionKind.LOCALE_QUOTE)
        self.assertEqual([c.kind for c in loc.children],
                         [SubstitutionKind.COMMAND, SubstitutionKind.VARIABLE])
        self.assertEqual(loc.children[0].inner_text, "git push")

        unterm = lex_shell_command('echo $"unterminated $(id)', posix=True)
        self.assertTrue(unterm.has_unterminated_quote)
        self.assertTrue(unterm.commands[0].word_tokens[1].unterminated)
        self.assertTrue(
            unterm.commands[0].word_tokens[1].substitutions[0].unterminated)

    def test_unterminated_quotes_and_trailing_backslash(self) -> None:
        r1 = lex_shell_command("echo 'abc", posix=True)
        self.assertTrue(r1.has_unterminated_quote)
        self.assertTrue(r1.commands[0].word_tokens[1].unterminated)

        r2 = lex_shell_command('echo "abc', posix=True)
        self.assertTrue(r2.has_unterminated_quote)
        self.assertTrue(r2.commands[0].word_tokens[1].unterminated)

        r3 = lex_shell_command('echo "abc\\', posix=True)
        self.assertTrue(r3.has_unterminated_quote)

        r4 = lex_shell_command("echo foo\\", posix=True)
        self.assertTrue(r4.has_errors)
        self.assertTrue(r4.commands[0].word_tokens[1].unterminated)
        self.assertTrue(any(i.kind == "trailing_backslash" for i in r4.issues))

    def test_windows_non_posix_mode(self) -> None:
        res = lex_shell_command(r'cd "C:\src\" && git commit -m x', posix=False)
        self.assertEqual([c.raw_text for c in res.commands],
                         [r'cd "C:\src\"', "git commit -m x"])
        self.assertEqual(res.commands[0].word_tokens[1].unquoted_literal_value,
                         "C:\\src\\")
        self.assertFalse(res.has_errors)

        exe = lex_shell_command(r"C:\tools\bazelisk.exe test //x:y",
                                posix=False)
        self.assertEqual(exe.commands[0].unquoted_command_head,
                         r"C:\tools\bazelisk.exe")

    def test_globs_tilde_and_unicode(self) -> None:
        r = lex_shell_command('ls *.py ?.txt [a] "*.py" ~/doc "~"', posix=True)
        w = r.commands[0].word_tokens
        self.assertTrue(w[1].has_unquoted_glob)
        self.assertTrue(w[2].has_unquoted_glob)
        self.assertTrue(w[3].has_unquoted_glob)
        self.assertFalse(w[4].has_unquoted_glob)
        self.assertTrue(w[5].has_tilde_prefix)
        self.assertFalse(w[6].has_tilde_prefix)

        # Unicode NBSP is NOT a POSIX blank separator.
        nbsp = lex_shell_command("echo\u00a0测试_🚀_é", posix=True)
        self.assertEqual(len(nbsp.commands[0].word_tokens), 1)
        self.assertEqual(nbsp.commands[0].unquoted_command_head,
                         "echo\u00a0测试_🚀_é")


class SubstitutionsAndDepthTest(unittest.TestCase):
    """Tests `${...}`, `$(...)`, `$((...))`, `<(...)`, `>(...)`, backticks."""

    def test_simple_vars_and_param_expansions(self) -> None:
        cmd = ('echo $FOO $_ $0 $1 $@ $? $# $- $$ $! $ '
               '${REPO} ${var:-"}"} ${var:-\'}\'} ${var:-\\}} '
               '${a:-${b:-"c"}} ${x:-$(git push)} ${x:-`id`} '
               "${y:-$'a}'}"
               ' ${z:-$"}"}'
               ' ${w:-a\\\nb}'
               ' ${#ARR[@]} ${12:-x} ${@} ${#} ${!} ${:foo}')
        res = lex_shell_command(cmd, posix=True)
        self.assertFalse(res.has_errors, res.issues)
        _assert_invariants(self, res)
        self.assertTrue(res.has_dynamic_expansion)
        self.assertTrue(res.commands[0].has_dynamic_expansion)
        params = [
            s for s in res.substitutions if s.kind == SubstitutionKind.PARAMETER
        ]
        self.assertEqual(params[0].var_name, "REPO")
        self.assertEqual(params[1].raw_text, '${var:-"}"}')
        self.assertEqual(params[4].children[0].kind, SubstitutionKind.PARAMETER)
        self.assertEqual(params[5].children[0].kind, SubstitutionKind.COMMAND)
        self.assertEqual(params[5].children[0].inner_text, "git push")
        self.assertEqual(params[6].children[0].kind, SubstitutionKind.BACKTICK)
        self.assertEqual(params[8].children[0].kind,
                         SubstitutionKind.LOCALE_QUOTE)
        self.assertEqual(params[10].var_name, "ARR")
        self.assertEqual(params[11].var_name, "12")
        self.assertEqual(params[12].var_name, "@")
        self.assertEqual(params[13].var_name, "#")
        self.assertEqual(params[14].var_name, "!")
        self.assertIsNone(params[15].var_name)

        dq_param = lex_shell_command('echo "${foo:-"}"}"', posix=True)
        self.assertFalse(dq_param.has_errors)
        self.assertEqual(dq_param.substitutions[0].inner_text, 'foo:-"}"')

        self.assertFalse(
            lex_shell_command("echo ${x:-$}", posix=True).has_errors)
        unterm_p = lex_shell_command("echo ${foo:-bar", posix=True)
        self.assertTrue(unterm_p.has_unterminated_substitution)
        self.assertTrue(unterm_p.substitutions[0].unterminated)

    def test_param_special_length_modifiers(self) -> None:
        r = lex_shell_command(
            "echo ${#-0} ${#:-0} ${#?msg} ${#=x} ${#+y} ${!-0} ${#foo}",
            posix=True,
        )
        names = [s.var_name for s in r.substitutions]
        self.assertEqual(names, ["#", "#", "#", "#", "#", "!", "foo"])

    def test_command_substitution_nesting_and_case_arms(self) -> None:
        cases = (
            'echo $(echo ")")',
            "echo $(echo ')')",
            r"echo $(echo $'\')')",
            'echo $(echo $"hi )")',
            r"echo $(echo \))",
            "echo $( # close ) here\necho ok)",
            "echo $(echo a#b)",
            "echo $(echo $(echo hi))",
            "echo $(echo `echo ')'`)",
            'echo $(echo ${foo:-")"})',
            "echo $( (echo a); (echo b) )",
            'echo $(case "$x" in a) echo 1;; b|c) echo 2;; esac)',
            "echo $(case x in (a|b) echo 1;& c) (echo 2);;& esac)",
            "echo $(case x in a) echo 1; esac)",
            "echo $(case x in a) echo 1\nesac)",
            "echo $(case x in esac)",
            "echo $(case x\n in\n esac)",
            "echo $(case x in @(a|b)) echo 1;; esac)",
            "echo $(if true; then case x in a) echo ok;; esac; fi)",
            "echo $(case a in x) case b in y) echo ok;; esac;; esac)",
            "echo $(echo 'case' \"in\" \\esac)",
            "echo $(case x notin; echo hi)",
            "echo $(case x in foo; echo hi)",
            "echo $(echo hi &> /dev/null; echo ok &>> /dev/null)",
            "echo $(echo hi >| out; echo ok < in; echo <<< ')')",
            "echo $(diff <(echo a) >(cat))",
            "echo $(cat <<EOF\n)\nEOF\n)",
            "echo $(cat <<-EOF\n\t)\n\tEOF\n)",
            "echo $(a\\\nb)",
            "echo $(echo $'hi' $\"loc\" $x)",
            'echo $(echo "\\$x" | cat)',
            "echo $(echo & echo)",
        )
        for cmd in cases:
            with self.subTest(cmd=cmd):
                res = lex_shell_command(cmd, posix=True)
                self.assertFalse(res.has_unterminated_substitution,
                                 f"{cmd}: {res.issues}")
                self.assertEqual(len(res.commands), 1, cmd)
                self.assertEqual(res.substitutions[0].kind,
                                 SubstitutionKind.COMMAND)
                _assert_invariants(self, res)

        crlf_sub = lex_shell_command("echo $( # crlf )\r\necho ok)",
                                     posix=True,
                                     allow_crlf=True)
        self.assertFalse(crlf_sub.has_errors, crlf_sub.issues)

        for bad in ("echo $(echo hi", "echo $( # eof", "echo $(\\",
                    "echo $(cat <<EOF\nbody", "echo $(cat <<EOF)"):
            r = lex_shell_command(bad, posix=True)
            self.assertTrue(r.has_errors, bad)

    def test_arithmetic_and_posix_backtrack(self) -> None:
        r1 = lex_shell_command("echo $((1 + 2)) $(((1 + 2) * 3))", posix=True)
        self.assertFalse(r1.has_errors)
        self.assertEqual([s.kind for s in r1.substitutions],
                         [SubstitutionKind.ARITHMETIC] * 2)
        self.assertEqual(r1.substitutions[0].inner_text, "1 + 2")
        self.assertEqual(r1.substitutions[1].inner_text, "(1 + 2) * 3")

        r2 = lex_shell_command(
            'echo $(($(echo 1) + `echo 2` + ${X} + $Y + "b" + 1\\\n))',
            posix=True,
        )
        self.assertFalse(r2.has_errors, r2.issues)
        self.assertEqual(r2.substitutions[0].kind, SubstitutionKind.ARITHMETIC)
        self.assertEqual(
            [c.kind for c in r2.substitutions[0].children],
            [
                SubstitutionKind.COMMAND,
                SubstitutionKind.BACKTICK,
                SubstitutionKind.PARAMETER,
                SubstitutionKind.VARIABLE,
            ],
        )

        for txt, expected_inner in (
            ("echo $((echo a); (echo b))", "(echo a); (echo b)"),
            ("echo $((git push) && true)", "(git push) && true"),
            ("echo $((echo a) )", "(echo a) "),
        ):
            rb = lex_shell_command(txt, posix=True)
            self.assertFalse(rb.has_errors, txt)
            self.assertEqual(rb.substitutions[0].kind, SubstitutionKind.COMMAND)
            self.assertEqual(rb.substitutions[0].inner_text, expected_inner)

        for bad in ("echo $((1 + 2)", "echo $((1 + 2", "echo $((1 + \\"):
            ru = lex_shell_command(bad, posix=True)
            self.assertTrue(ru.has_unterminated_substitution, bad)

        r3 = lex_shell_command(r"echo $((1 + $ + \2))", posix=True)
        self.assertEqual(r3.substitutions[0].kind, SubstitutionKind.ARITHMETIC)

    def test_process_substitution_and_backticks(self) -> None:
        r = lex_shell_command(
            "diff <(git diff HEAD~1) <(git diff) --out=>(cat)", posix=True)
        self.assertFalse(r.has_errors)
        self.assertEqual(
            [s.kind for s in r.substitutions],
            [
                SubstitutionKind.PROCESS_IN,
                SubstitutionKind.PROCESS_IN,
                SubstitutionKind.PROCESS_OUT,
            ],
        )
        self.assertEqual(r.substitutions[0].inner_text, "git diff HEAD~1")
        self.assertEqual(r.substitutions[2].inner_text, "cat")

        r_redir = lex_shell_command("cat < <(echo hi) > >(cat)", posix=True)
        self.assertFalse(r_redir.has_errors)
        self.assertEqual(len(r_redir.commands[0].redirects), 2)
        self.assertEqual(r_redir.substitutions[0].kind,
                         SubstitutionKind.PROCESS_IN)
        self.assertEqual(r_redir.substitutions[1].kind,
                         SubstitutionKind.PROCESS_OUT)

        ru = lex_shell_command("diff <(echo hi", posix=True)
        self.assertTrue(ru.has_unterminated_substitution)
        self.assertTrue(
            any(i.kind == "unterminated_process_sub" for i in ru.issues))

        bt_bare = lex_shell_command(
            r'echo `echo \`git push\` \$x \\y \z \"q\"`', posix=True)
        self.assertFalse(bt_bare.has_errors)
        self.assertEqual(bt_bare.substitutions[0].inner_text,
                         'echo `git push` $x \\y \\z \\"q\\"')

        bt_dq = lex_shell_command(r'echo "`echo \"hi\"`"', posix=True)
        self.assertFalse(bt_dq.has_errors)
        self.assertTrue(bt_dq.substitutions[0].in_double_quotes)
        self.assertEqual(bt_dq.substitutions[0].inner_text, 'echo "hi"')

        bt_cont = lex_shell_command("echo `echo a\\\nb`", posix=True)
        self.assertEqual(bt_cont.substitutions[0].inner_text, "echo ab")
        self.assertTrue(
            lex_shell_command("echo `echo \\",
                              posix=True).has_unterminated_substitution)

        fp = lex_shell_command(
            'grep -rnoE "bazel test[^`]*" docs/ --include=AGENTS.md',
            posix=True,
        )
        self.assertEqual(fp.commands[0].unquoted_command_head, "grep")
        self.assertTrue(fp.has_unterminated_substitution)

    def test_nesting_depth_caps_do_not_overflow_recursion(self) -> None:
        for opener in ("$(", "${", "$((", "<("):
            payload = opener * 120
            with self.subTest(opener=opener):
                res = lex_shell_command(payload, posix=True, max_depth=8)
                self.assertTrue(res.exceeded_nesting_depth)
                self.assertTrue(res.has_unterminated_substitution)
                self.assertTrue(res.has_errors)
                self.assertTrue(
                    any(i.kind == "nesting_depth_exceeded" for i in res.issues))
                depth_issue = next(
                    i for i in res.issues if i.kind == "nesting_depth_exceeded")
                self.assertIn("(9)", depth_issue.message)
                self.assertIn("(8)", depth_issue.message)
                self.assertIn(f"up to {MAX_ALLOWED_NESTING_DEPTH}",
                              depth_issue.message)
        self.assertEqual(MAX_LEX_NESTING_DEPTH, 64)


class BracesCompoundAndFunctionsTest(unittest.TestCase):
    """Tests braces, subshells, `case`, loops, `[[`, arrays, and functions."""

    def test_braces_not_split_inside_argument_words(self) -> None:
        cmd = ('git push origin HEAD@{0}:refs/for/studio-main '
               '${REPO} {a,b} {"message":1} \'{"m":"hi"}\' "{echo"')
        res = lex_shell_command(cmd, posix=True)
        self.assertFalse(res.has_errors)
        self.assertEqual(len(res.commands), 1)
        self.assertEqual(
            [t.raw_text for t in res.commands[0].word_tokens],
            [
                "git",
                "push",
                "origin",
                "HEAD@{0}:refs/for/studio-main",
                "${REPO}",
                "{a,b}",
                '{"message":1}',
                '\'{"m":"hi"}\'',
                '"{echo"',
            ],
        )
        arg_b = lex_shell_command("echo { foo }", posix=True)
        self.assertEqual(len(arg_b.commands), 1)
        self.assertFalse(arg_b.commands[0].word_tokens[1].is_reserved_word)
        self.assertFalse(arg_b.commands[0].word_tokens[3].is_reserved_word)
        q_b = lex_shell_command('"{" foo; \'{\' bar; \\{ baz', posix=True)
        self.assertEqual(len(q_b.commands), 3)
        self.assertEqual(q_b.commands[0].brace_depth, 0)
        self.assertFalse(q_b.has_unclosed_compound)
        no_sp = lex_shell_command("{echo a;}", posix=True)
        self.assertEqual(no_sp.commands[0].unquoted_command_head, "{echo")

    def test_standalone_brace_groups_and_subshells(self) -> None:
        bg = lex_shell_command("{ git status; git push;}", posix=True)
        self.assertFalse(bg.has_errors)
        self.assertEqual([c.raw_text for c in bg.commands],
                         ["git status", "git push"])
        self.assertEqual(bg.commands[0].brace_depth, 1)
        self.assertIn(FrameEvent(FrameEventKind.PUSH_BRACE),
                      bg.commands[0].frame_events_before)
        self.assertIn(FrameEvent(FrameEventKind.POP_BRACE),
                      bg.commands[1].frame_events_after)

        unclosed_bg = lex_shell_command("{ git push }", posix=True)
        self.assertTrue(unclosed_bg.has_unclosed_compound)
        self.assertTrue(unclosed_bg.has_errors)
        self.assertEqual(
            [w.raw_text for w in unclosed_bg.commands[0].word_tokens],
            ["git", "push", "}"],
        )

        sub = lex_shell_command("(cd /a && git push); git status", posix=True)
        self.assertFalse(sub.has_errors)
        self.assertEqual([c.raw_text for c in sub.commands],
                         ["cd /a", "git push", "git status"])
        self.assertEqual([c.subshell_depth for c in sub.commands], [1, 1, 0])
        self.assertEqual(sub.commands[0].frame_events_before,
                         (FrameEvent(FrameEventKind.PUSH_SUBSHELL),))
        self.assertEqual(sub.commands[1].frame_events_after,
                         (FrameEvent(FrameEventKind.POP_SUBSHELL),))

        # `((git push))` retains `git` as head in BOTH Bash and POSIX modes.
        dbl = lex_shell_command("((git push))", posix=True)
        self.assertEqual(dbl.commands[0].header_kind,
                         CommandHeaderKind.ARITH_CMD)
        self.assertEqual(dbl.commands[0].unquoted_command_head, "git")
        dbl_strict = lex_shell_command("((git push))",
                                       posix=True,
                                       strict_posix=True)
        self.assertEqual(dbl_strict.commands[0].unquoted_command_head, "git")
        self.assertEqual(dbl_strict.commands[0].subshell_depth, 2)

        empty_sub = lex_shell_command("(); echo hi", posix=True)
        self.assertEqual(
            empty_sub.commands[0].frame_events_before,
            (
                FrameEvent(FrameEventKind.PUSH_SUBSHELL),
                FrameEvent(FrameEventKind.POP_SUBSHELL),
            ),
        )

        for bad, kind in (
            ("echo a; }", "unmatched_rbrace"),
            (")", "unmatched_rparen"),
            ("fi", "unmatched_fi"),
            ("done", "unmatched_done"),
            ("esac", "unmatched_esac"),
        ):
            r = lex_shell_command(bad, posix=True)
            self.assertTrue(any(i.kind == kind for i in r.issues), bad)

    def test_case_pattern_arms_vs_subshells(self) -> None:
        script = ('case "$x" in\n'
                  "  a|b) echo one ;;\n"
                  "  (c|d) git push origin HEAD:refs/for/main ;&\n"
                  "  e) (git status) ;;&\n"
                  "  @(f|g)) echo extglob ;;\n"
                  "  *) echo fallback\n"
                  "esac\n")
        res = lex_shell_command(script, posix=True)
        self.assertFalse(res.has_errors, res.issues)
        _assert_invariants(self, res)
        self.assertEqual(len(res.case_arms), 5)
        self.assertEqual([a.terminator for a in res.case_arms],
                         [";;", ";&", ";;&", ";;", ""])
        self.assertFalse(res.case_arms[0].had_leading_paren)
        self.assertTrue(res.case_arms[1].had_leading_paren)
        roles = [t.paren_role for t in res.tokens if t.operator in ("(", ")")]
        self.assertIn(ParenRole.CASE_ARM_OPEN, roles)
        self.assertIn(ParenRole.CASE_ARM_CLOSE, roles)
        self.assertIn(ParenRole.SUBSHELL_OPEN, roles)
        self.assertIn(ParenRole.SUBSHELL_CLOSE, roles)
        git_push = [c for c in res.commands if c.unquoted_command_head == "git"]
        self.assertEqual(len(git_push), 2)
        self.assertTrue(all(c.in_case_arm for c in git_push))
        self.assertEqual(git_push[0].subshell_depth, 0)
        self.assertEqual(git_push[1].subshell_depth, 1)

        self.assertFalse(
            lex_shell_command("case x\n in\n esac", posix=True).has_errors)
        r_sub_esac = lex_shell_command("case x in a) (echo hi) esac",
                                       posix=True)
        self.assertFalse(r_sub_esac.has_errors, r_sub_esac.issues)
        r_dyn = lex_shell_command("case $(id) in $(pat)) echo 1;; esac",
                                  posix=True)
        self.assertEqual(len(r_dyn.substitutions), 2)
        for bad in ("case ;", "case x bad", "case x in a ;",
                    "case x in a) echo hi"):
            rb = lex_shell_command(bad, posix=True)
            self.assertTrue(rb.has_errors, bad)

    def test_function_header_stripping_variants(self) -> None:
        p1 = lex_shell_command("f() { git push origin HEAD:refs/for/main; }; f",
                               posix=True)
        self.assertFalse(p1.has_errors, p1.issues)
        self.assertEqual(p1.function_headers[0].name, "f")
        self.assertEqual(p1.function_headers[0].style, FunctionStyle.POSIX)
        self.assertEqual(p1.function_headers[0].body_kind,
                         FunctionBodyKind.BRACE_GROUP)
        self.assertEqual(p1.commands[0].enclosing_function, "f")
        self.assertIsNone(p1.commands[1].enclosing_function)

        variants = (
            ("my-fn ()\n{\n  git push\n}", "my-fn", FunctionStyle.POSIX,
             FunctionBodyKind.BRACE_GROUP),
            ("f() (git push)", "f", FunctionStyle.POSIX,
             FunctionBodyKind.SUBSHELL),
            ("function g { git push; }", "g", FunctionStyle.KEYWORD,
             FunctionBodyKind.BRACE_GROUP),
            ("function g\n{\n  git push\n}", "g", FunctionStyle.KEYWORD,
             FunctionBodyKind.BRACE_GROUP),
            ("function g() { git push; }", "g", FunctionStyle.KEYWORD,
             FunctionBodyKind.BRACE_GROUP),
            ("function g (git push)", "g", FunctionStyle.KEYWORD,
             FunctionBodyKind.SUBSHELL),
            ("f() if true; then git push; fi", "f", FunctionStyle.POSIX,
             FunctionBodyKind.COMPOUND),
            ("f() for x in 1; do git push; done", "f", FunctionStyle.POSIX,
             FunctionBodyKind.COMPOUND),
            ("f() while false; do git push; done", "f", FunctionStyle.POSIX,
             FunctionBodyKind.COMPOUND),
            ("f() case x in a) git push;; esac", "f", FunctionStyle.POSIX,
             FunctionBodyKind.COMPOUND),
            ("f() case x in esac", "f", FunctionStyle.POSIX,
             FunctionBodyKind.COMPOUND),
            ("f() [[ -n a ]]", "f", FunctionStyle.POSIX,
             FunctionBodyKind.COMPOUND),
            ("f() git push; echo outside", "f", FunctionStyle.POSIX,
             FunctionBodyKind.SIMPLE),
        )
        for src, name, style, bkind in variants:
            with self.subTest(src=src):
                r = lex_shell_command(src, posix=True)
                self.assertFalse(r.has_errors, r.issues)
                self.assertEqual(r.function_headers[0].name, name)
                self.assertEqual(r.function_headers[0].style, style)
                self.assertEqual(r.function_headers[0].body_kind, bkind)
                self.assertEqual(r.commands[0].enclosing_function, name)

    def test_nested_functions_empty_body_and_quoted_keywords(self) -> None:
        nested = lex_shell_command(
            "outer() { inner() { git push; }; inner; }; outer", posix=True)
        self.assertEqual([c.enclosing_function for c in nested.commands],
                         ["inner", "outer", None])
        self.assertEqual(
            lex_shell_command("echo function f { x; }",
                              posix=True).function_headers, ())
        self.assertEqual(
            lex_shell_command("$fn() { echo ok; }",
                              posix=True).function_headers, ())
        empty_fn = lex_shell_command("f() { }", posix=True)
        self.assertEqual(
            empty_fn.trailing_frame_events,
            (
                FrameEvent(FrameEventKind.ENTER_FUNC, "f"),
                FrameEvent(FrameEventKind.PUSH_BRACE),
                FrameEvent(FrameEventKind.POP_BRACE),
                FrameEvent(FrameEventKind.EXIT_FUNC, "f"),
            ),
        )
        for kw in ('"if"', "'for'", r"\case", r"\{", r"\}", '"time"',
                   "'function'", r"\!", '"[["', "']]'", '"done"', '"fi"',
                   '"esac"'):
            rk = lex_shell_command(f"{kw} arg", posix=True)
            self.assertFalse(rk.commands[0].word_tokens[0].is_reserved_word, kw)
        for bad in ("function", "function ;", "function f", "f() ;", "f()"):
            self.assertTrue(lex_shell_command(bad, posix=True).has_errors, bad)

    def test_if_and_loop_headers(self) -> None:
        r_if = lex_shell_command(
            "if true; then echo 1; elif false; then echo 2; else echo 3; fi",
            posix=True,
        )
        self.assertFalse(r_if.has_errors)
        self.assertEqual([c.raw_text for c in r_if.commands],
                         ["true", "echo 1", "false", "echo 2", "echo 3"])
        self.assertEqual(r_if.commands[0].prefix_keywords[0].raw_text, "if")
        self.assertEqual(r_if.commands[1].prefix_keywords[0].raw_text, "then")

        r_for = lex_shell_command(
            "for x\n\n in a $(git status); do echo $x; done", posix=True)
        self.assertFalse(r_for.has_errors)
        self.assertTrue(r_for.commands[0].is_compound_header)
        self.assertEqual(r_for.commands[0].header_kind, CommandHeaderKind.FOR)
        self.assertEqual(r_for.substitutions[0].inner_text, "git status")

        self.assertFalse(
            lex_shell_command("for x\ndo echo $x\ndone", posix=True).has_errors)
        self.assertFalse(
            lex_shell_command("for x do echo $x; done", posix=True).has_errors)
        self.assertTrue(
            lex_shell_command("for x in 1 2", posix=True).has_unclosed_compound)
        r_cf = lex_shell_command("for ((i=0; (i<3); i++)); do echo $i; done",
                                 posix=True)
        self.assertFalse(r_cf.has_errors, r_cf.issues)
        self.assertEqual(r_cf.commands[0].header_kind,
                         CommandHeaderKind.FOR_ARITH)
        self.assertTrue(
            lex_shell_command("for ((i=0; i<3",
                              posix=True).has_unclosed_compound)
        r_sel = lex_shell_command("select x in a b; do echo $x; done",
                                  posix=True)
        self.assertEqual(r_sel.commands[0].header_kind,
                         CommandHeaderKind.SELECT)
        self.assertFalse(
            lex_shell_command("until false; do echo ok; done",
                              posix=True).has_errors)

    def test_cond_expr_prefixes_and_arrays(self) -> None:
        r_cond = lex_shell_command(
            "[[ (a == 1 || b == 2) && -n $(git status) ]] && git push",
            posix=True,
        )
        self.assertFalse(r_cond.has_errors)
        self.assertEqual(len(r_cond.commands), 2)
        self.assertEqual(r_cond.commands[0].header_kind, CommandHeaderKind.COND)
        self.assertEqual(r_cond.commands[1].unquoted_command_head, "git")
        self.assertIn(ParenRole.COND_GROUP_OPEN,
                      [t.paren_role for t in r_cond.tokens])
        self.assertTrue(
            lex_shell_command("[[ a == 1", posix=True).has_unclosed_compound)

        rt = lex_shell_command(
            "time -p git push; { time; }; ! git status; coproc sleep 1",
            posix=True,
        )
        self.assertFalse(rt.has_errors)
        self.assertEqual(rt.commands[0].unquoted_command_head, "git")
        self.assertEqual([t.raw_text for t in rt.commands[0].prefix_keywords],
                         ["time", "-p"])
        self.assertEqual(rt.commands[1].raw_text, "time")
        self.assertEqual(rt.commands[2].prefix_keywords[0].raw_text, "!")
        self.assertEqual(rt.commands[3].prefix_keywords[0].raw_text, "coproc")

        ra = lex_shell_command("ARR=(a (b) $(id)); ARR+=()", posix=True)
        self.assertFalse(ra.has_errors)
        self.assertEqual(len(ra.commands), 2)
        self.assertIn(ParenRole.ARRAY_OPEN, [t.paren_role for t in ra.tokens])
        self.assertIn(ParenRole.ARRAY_CLOSE, [t.paren_role for t in ra.tokens])
        self.assertEqual(ra.substitutions[0].inner_text, "id")
        self.assertTrue(
            lex_shell_command("ARR=(a b", posix=True).has_unclosed_compound)


class AssignmentsRedirectsAndHeredocsTest(unittest.TestCase):
    """Tests `VAR=val`, redirections, heredocs (`<<`/`<<-`), and `<<<`."""

    def test_assignments_vs_quoted_and_post_command_words(self) -> None:
        r = lex_shell_command(
            'FOO=1 BAR+="a b" BAZ="" EMPTY= DYN="$X" git commit POST=2',
            posix=True,
        )
        cmd = r.commands[0]
        self.assertEqual(len(cmd.assignments), 5)
        self.assertEqual(cmd.assignments[0].assignment_name, "FOO")
        self.assertEqual(cmd.assignments[0].assignment_value_literal, "1")
        self.assertTrue(cmd.assignments[1].assignment_append)
        self.assertEqual(cmd.assignments[1].assignment_value_literal, "a b")
        self.assertEqual(cmd.assignments[2].assignment_value_literal, "")
        self.assertEqual(cmd.assignments[3].assignment_value_literal, "")
        self.assertIsNone(cmd.assignments[4].assignment_value_literal)
        self.assertEqual(cmd.unquoted_command_head, "git")
        post = cmd.word_tokens[2]
        self.assertFalse(post.is_assignment_word)
        self.assertEqual(split_assignment_word(post), ("POST", False, "2", "2"))

        self.assertTrue(
            lex_shell_command("A=1", posix=True).commands[0].is_assignment_only)
        q = lex_shell_command('"FOO"=1 F\'O\'O=1 F\\OO=1 123=x', posix=True)
        self.assertEqual(q.commands[0].assignments, ())
        self.assertEqual(len(q.commands[0].word_tokens), 4)

    def test_redirections_and_fd_prefixes(self) -> None:
        r = lex_shell_command(
            "<in.txt git >out.log 2>&1 10>>a.log >|clob <>rw "
            "&>both &>>aboth {myfd}>&- push |& tee log",
            posix=True,
        )
        self.assertFalse(r.has_errors, r.issues)
        cmd = r.commands[0]
        self.assertEqual([w.unquoted_literal_value for w in cmd.word_tokens],
                         ["git", "push"])
        self.assertEqual(len(cmd.redirects), 9)
        self.assertEqual(cmd.redirects[2].fd, "2")
        self.assertEqual(cmd.redirects[3].fd, "10")
        self.assertEqual(cmd.redirects[8].fd, "{myfd}")
        self.assertTrue(cmd.redirects[8].fd_is_var)
        self.assertTrue(cmd.pipes_to_next)
        self.assertTrue(r.commands[1].piped_from_previous)
        self.assertEqual(len(r.warnings), 1)

        sp = lex_shell_command("echo 2 > out", posix=True)
        self.assertEqual(sp.commands[0].word_tokens[1].raw_text, "2")
        self.assertIsNone(sp.commands[0].redirects[0].fd)
        self.assertTrue(lex_shell_command("echo >", posix=True).has_errors)
        r_nb = lex_shell_command("{x}<(cmd)", posix=True)
        self.assertEqual(r_nb.commands[0].redirects, ())

    def test_heredoc_unquoted_and_multiline_substitutions(self) -> None:
        u = lex_shell_command(
            "cat <<EOF\n"
            "'$(git push)' \"`echo hi`\" ${V:-1} $((1+2)) $USER\n"
            "\\$lit \\`lit\\` \\\\esc \\\"q\\\" \\n a\\\nb\n"
            "EOF\n"
            "echo done",
            posix=True,
        )
        self.assertFalse(u.has_errors, u.issues)
        hd = u.heredocs[0]
        self.assertFalse(hd.delimiter_quoted)
        self.assertFalse(hd.strip_tabs)
        self.assertFalse(hd.unterminated)
        self.assertEqual(
            [s.kind for s in hd.substitutions],
            [
                SubstitutionKind.COMMAND,
                SubstitutionKind.BACKTICK,
                SubstitutionKind.PARAMETER,
                SubstitutionKind.ARITHMETIC,
                SubstitutionKind.VARIABLE,
            ],
        )
        self.assertTrue(all(s.in_heredoc for s in hd.substitutions))
        self.assertEqual(u.commands[0].all_substitutions, hd.substitutions)
        self.assertEqual(u.commands[1].raw_text, "echo done")
        _assert_invariants(self, u)

        ml = lex_shell_command(
            "cat <<EOF && git push\n$(\n  echo hi\n  git status\n)\nEOF\n"
            "echo after",
            posix=True,
        )
        self.assertFalse(ml.has_errors, ml.issues)
        self.assertEqual(len(ml.commands), 3)
        self.assertEqual(ml.commands[1].unquoted_command_head, "git")
        self.assertEqual(ml.commands[0].heredocs[0].substitutions[0].kind,
                         SubstitutionKind.COMMAND)

    def test_heredoc_strip_tabs_and_quoted_delimiters(self) -> None:
        t = lex_shell_command(
            "cat <<-EOF\n\t\tline1 $(id)\n  EOF\nEOF \n\tEOF\necho after",
            posix=True,
        )
        self.assertFalse(t.has_errors, t.issues)
        thd = t.heredocs[0]
        self.assertTrue(thd.strip_tabs)
        self.assertFalse(thd.delimiter_quoted)
        self.assertEqual(thd.body_text, "line1 $(id)\n  EOF\nEOF \n")
        self.assertEqual(thd.substitutions[0].inner_text, "id")
        self.assertEqual(t.commands[1].raw_text, "echo after")

        lc = lex_shell_command("cat <<E\\\nOF\n$X\nEOF\n", posix=True)
        self.assertEqual(lc.heredocs[0].delimiter, "EOF")
        self.assertFalse(lc.heredocs[0].delimiter_quoted)
        self.assertEqual(len(lc.heredocs[0].substitutions), 1)

        for form, want_delim in (
            ("<<'EOF'", "EOF"),
            ("<<-'EOF'", "EOF"),
            ('<<"EOF"', "EOF"),
            (r"<<\EOF", "EOF"),
            (r"<<-\EOF", "EOF"),
            ("<<E'O'F", "EOF"),
            ('<<E"O"F', "EOF"),
            (r"<<E\OF", "EOF"),
            ("<<$'EOF'", "EOF"),
            ('<<$"EOF"', "EOF"),
            ('<<"a\\"b\\nc\\\nd"', 'a"b\\ncd'),
            ("<<''", ""),
            ('<<""', ""),
        ):
            with self.subTest(delim=form):
                rq = lex_shell_command(f"cat {form}\n$(evil)\n{want_delim}\n",
                                       posix=True)
                self.assertFalse(rq.has_errors, f"{form}: {rq.issues}")
                self.assertTrue(rq.heredocs[0].delimiter_quoted)
                self.assertEqual(rq.heredocs[0].delimiter, want_delim)
                self.assertEqual(rq.heredocs[0].substitutions, ())

    def test_heredoc_queued_compound_case_and_errors(self) -> None:
        mq = lex_shell_command(
            "cat <<A; cat <<B\nbodyA $(c1)\nA\nbodyB $(c2)\nB", posix=True)
        self.assertFalse(mq.has_errors, mq.issues)
        self.assertEqual(mq.command_heredocs[0][0].delimiter, "A")
        self.assertEqual(mq.command_heredocs[1][0].delimiter, "B")

        case_hd = lex_shell_command(
            "case x in\n  a) cat <<EOF\nb)\nEOF\n  git push ;;\nesac",
            posix=True,
        )
        self.assertFalse(case_hd.has_errors, case_hd.issues)
        self.assertEqual(len(case_hd.case_arms[0].command_indices), 2)

        fn_hd = lex_shell_command(
            "f() # comment\n{\n  cat {fd}<<EOF\nhello $(id)\nEOF\n} >out 2>&1 "
            "&& f",
            posix=True,
        )
        self.assertFalse(fn_hd.has_errors, fn_hd.issues)
        self.assertEqual(fn_hd.heredocs[0].fd, "{fd}")
        self.assertTrue(fn_hd.heredocs[0].fd_is_var)
        self.assertEqual(len(fn_hd.compound_redirects), 2)

        fd_hd = lex_shell_command("cat 3<<EOF\r\nhi\r\nEOF\r\n",
                                  posix=True,
                                  allow_crlf=True)
        self.assertEqual(fd_hd.heredocs[0].fd, "3")
        self.assertFalse(fd_hd.has_errors)

        comp = lex_shell_command("{ cat; } <<EOF\n$(git push)\nEOF\n",
                                 posix=True)
        self.assertEqual(comp.heredocs[0].command_index, -1)
        self.assertEqual(comp.substitutions[0].inner_text, "git push")

        sp_lc = lex_shell_command("cat << \\\nEOF\nhi\nEOF", posix=True)
        self.assertEqual(sp_lc.heredocs[0].delimiter, "EOF")

        unterm = lex_shell_command("cat <<EOF\n$(git push)", posix=True)
        self.assertTrue(unterm.has_unterminated_heredoc)
        self.assertEqual(unterm.heredocs[0].substitutions[0].inner_text,
                         "git push")
        self.assertTrue(
            lex_shell_command("cat <<EOF", posix=True).has_unterminated_heredoc)
        self.assertTrue(
            lex_shell_command("cat << # comment", posix=True).has_errors)
        self.assertTrue(lex_shell_command("cat <<EOF\\", posix=True).has_errors)
        self.assertTrue(
            lex_shell_command('cat <<"EOF', posix=True).has_unterminated_quote)
        win_hd = lex_shell_command("cat <<EOF\n$(a)\nEOF", posix=False)
        self.assertEqual(win_hd.heredocs[0].substitutions, ())

    def test_herestrings(self) -> None:
        r = lex_shell_command(
            'bash <<< "hi $(git push)"; cat <<< \'lit $(safe)\'; '
            "cat 3<<< bare; cat <<< $'a\\nb'; cat <<< $\"loc\"",
            posix=True,
        )
        self.assertFalse(r.has_errors, r.issues)
        self.assertEqual(len(r.herestrings), 5)
        self.assertTrue(r.herestrings[0].has_dynamic_expansion)
        self.assertEqual(r.herestrings[0].substitutions[0].inner_text,
                         "git push")
        self.assertFalse(r.herestrings[1].has_dynamic_expansion)
        self.assertEqual(r.herestrings[1].unquoted_literal_value, "lit $(safe)")
        self.assertEqual(r.herestrings[2].fd, "3")
        self.assertEqual(r.herestrings[3].unquoted_literal_value, "a\nb")
        self.assertTrue(r.herestrings[4].has_dynamic_expansion)

        missing = lex_shell_command("cat <<<; echo ok", posix=True)
        self.assertTrue(missing.herestrings[0].missing_word)
        self.assertTrue(
            any(i.kind == "missing_herestring_word" for i in missing.issues))
        comp = lex_shell_command('{ cat; } <<< "hello $(id)"', posix=True)
        self.assertEqual(comp.herestrings[0].command_index, -1)
        self.assertEqual(comp.herestrings[0].substitutions[0].inner_text, "id")


class QaRegressionAndScalingTest(unittest.TestCase):
    """Adversarial regression suite covering QA findings #1-#24 and #26."""

    def test_single_quotes_in_dquote_heredoc_param_and_arith(self) -> None:
        # Double-quoted `${x:-'$(git push)'}` must extract `$(git push)`.
        dq = lex_shell_command('echo "${x:-\'$(git push)\'}"', posix=True)
        self.assertEqual(dq.substitutions[0].children[0].inner_text, "git push")
        self.assertFalse(dq.has_errors, dq.issues)

        # Heredoc `${x:-'$(git push)'}` must extract `$(git push)`.
        hd = lex_shell_command("cat <<EOF\n${x:-'$(git push)'}\nEOF\n",
                               posix=True)
        param = hd.heredocs[0].substitutions[0]
        self.assertEqual(param.children[0].inner_text, "git push")

        # Unpaired `'` inside `"${...}"` flags cross-shell ambiguity at `}`.
        amb = lex_shell_command('echo "${x:-\'}"; git push; echo "\'}"',
                                posix=True)
        self.assertEqual([c.unquoted_command_head for c in amb.commands],
                         ["echo", "git", "echo"])
        self.assertTrue(amb.has_errors)
        self.assertTrue(
            any(i.kind == "ambiguous_param_quote" for i in amb.issues))

        # Arithmetic expansion keeps `'` literal and extracts `$(git push)`.
        ar = lex_shell_command("echo $((0 + '$(git push)'))", posix=True)
        self.assertEqual(ar.substitutions[0].children[0].inner_text, "git push")
        self.assertTrue(
            any(i.kind == "ambiguous_arith_quote" for i in ar.issues))

        # `$'...'` and `$"..."` inside `$((...))`.
        ac = lex_shell_command(r"echo $(($'\''))", posix=True)
        self.assertTrue(
            any(i.kind == "ambiguous_arith_quote" for i in ac.issues))
        self.assertFalse(
            any(i.kind == "unterminated_single_quote" for i in ac.issues))
        loc = lex_shell_command('echo $(($"a"))', posix=True)
        self.assertEqual(loc.substitutions[0].children[0].kind,
                         SubstitutionKind.LOCALE_QUOTE)

    def test_bitshift_inside_arithmetic_commands_not_heredoc(self) -> None:
        loop = lex_shell_command(
            "for ((i=0; i < (1 << true); i++)); do\n  git push\ntrue\ndone",
            posix=True,
        )
        self.assertEqual(loop.heredocs, ())
        self.assertFalse(loop.has_errors, loop.issues)
        self.assertEqual([c.unquoted_command_head for c in loop.commands[1:]],
                         ["git", "true"])

        alone = lex_shell_command("(( 1 << true ))\ngit push\ntrue", posix=True)
        self.assertEqual(alone.heredocs, ())
        self.assertFalse(alone.has_errors, alone.issues)
        self.assertEqual(alone.commands[0].header_kind,
                         CommandHeaderKind.ARITH_CMD)
        self.assertEqual([c.unquoted_command_head for c in alone.commands[1:]],
                         ["git", "true"])

        # Same-line queued heredoc right before `(( 1 << true ))`.
        combo = lex_shell_command(
            "cat <<EOF && (( 1 << true ))\nbody\nEOF\ngit push\ntrue",
            posix=True,
        )
        self.assertEqual(len(combo.heredocs), 1)
        self.assertEqual(combo.heredocs[0].delimiter, "EOF")
        self.assertEqual(combo.commands[2].unquoted_command_head, "git")

        # `if (( 1 << true ))` preserves the `if` prefix cleanly.
        if_ar = lex_shell_command("if (( 1 << true )); then git push; fi",
                                  posix=True)
        self.assertFalse(if_ar.has_errors, if_ar.issues)
        self.assertEqual(if_ar.commands[0].prefix_keywords[0].raw_text, "if")

        # Unbalanced `'` inside `(( ... ))` emits `ambiguous_arith_quote`.
        ar_sq = lex_shell_command("(( 0 + '$(id)' ))", posix=True)
        self.assertTrue(
            any(i.kind == "ambiguous_arith_quote" for i in ar_sq.issues))
        self.assertEqual(ar_sq.substitutions[0].inner_text, "id")

        # Additional token types inside `(( ... ))` (quotes, escapes, backticks).
        ar_mix = lex_shell_command(
            '(( "x" + `id` + $"l" + $ + \\1 + a\\x + 1\\\n2 ))', posix=True)
        self.assertEqual(ar_mix.commands[0].header_kind,
                         CommandHeaderKind.ARITH_CMD)
        ar_crlf = lex_shell_command("(( a\r\nb ))", posix=True, allow_crlf=True)
        self.assertEqual(ar_crlf.commands[0].header_kind,
                         CommandHeaderKind.ARITH_CMD)
        # Bare `$` EOF and space inside `$(...)`, `${...}`, and compound close.
        self.assertTrue(lex_shell_command("echo $($", posix=True).has_errors)
        self.assertFalse(lex_shell_command("echo $($ )", posix=True).has_errors)
        self.assertTrue(lex_shell_command("echo ${x:$", posix=True).has_errors)
        self.assertFalse(
            lex_shell_command("echo $(if true; then (echo hi) fi)",
                              posix=True).has_errors)
        cat_hd = lex_shell_command("cat <<EOF\n$X\nEOF\n", posix=True)
        self.assertTrue(cat_hd.commands[0].has_dynamic_expansion)
        self.assertTrue(cat_hd.has_dynamic_expansion)
        r_trail = lex_shell_command("(( 1 << 2 )) >f", posix=True)
        self.assertEqual(r_trail.heredocs, ())
        self.assertEqual(len(r_trail.compound_redirects), 1)
        self.assertFalse(r_trail.has_errors, r_trail.issues)

        # Inside `$(...)` too.
        in_sub = lex_shell_command(
            "echo $(for ((i=0; i<(1<<true); i++)); do git push; true; done)",
            posix=True,
        )
        self.assertFalse(in_sub.has_errors, in_sub.issues)
        in_sub2 = lex_shell_command(
            'echo $( (( "x" + `id` + $"loc" + $y + \\1 )) )', posix=True)
        self.assertFalse(in_sub2.has_errors, in_sub2.issues)

        # Unattached heredoc inside `[[ ... ]]` is retained and flagged.
        cond_hd = lex_shell_command("[[ <<EOF ]]\nbody\nEOF\n", posix=True)
        self.assertEqual(len(cond_hd.heredocs), 1)
        self.assertTrue(
            any(i.kind == "unattached_heredoc" for i in cond_hd.issues))

    def test_ansi_c_ctrl_framing_and_unicode(self) -> None:
        r = lex_shell_command("echo $'\\c'; git push #'", posix=True)
        self.assertEqual([c.unquoted_command_head for c in r.commands],
                         ["echo", "git"])
        self.assertEqual(r.commands[0].word_tokens[1].unquoted_literal_value,
                         "\\c")
        self.assertFalse(r.has_errors)

        esc_b = lex_shell_command(r"echo $'\c\\'", posix=True)
        self.assertEqual(
            esc_b.commands[0].word_tokens[1].unquoted_literal_value, "\x1c")
        esc_q = lex_shell_command(r"echo $'\c\''", posix=True)
        self.assertEqual(
            esc_q.commands[0].word_tokens[1].unquoted_literal_value, "\x1c'")
        beta = lex_shell_command("echo $'\\cß' '测试_🚀_é'", posix=True)
        self.assertEqual(beta.commands[0].word_tokens[1].unquoted_literal_value,
                         "\\cß")
        self.assertEqual(beta.commands[0].word_tokens[2].unquoted_literal_value,
                         "测试_🚀_é")

    def test_line_continuations_before_lookaheads(self) -> None:
        dq = lex_shell_command('echo "$\\\n(git push)"', posix=True)
        self.assertEqual(dq.substitutions[0].kind, SubstitutionKind.COMMAND)
        self.assertEqual(dq.substitutions[0].inner_text, "git push")

        hd = lex_shell_command("cat <<EOF\n$\\\n(git push)\nEOF\n", posix=True)
        self.assertEqual(hd.heredocs[0].substitutions[0].inner_text, "git push")

        ac = lex_shell_command("$\\\n'\\x67\\x69\\x74' push", posix=True)
        self.assertEqual(ac.commands[0].unquoted_command_head, "git")

        loc = lex_shell_command('echo $\\\n"hi"', posix=True)
        self.assertTrue(loc.commands[0].word_tokens[1].has_locale_quote)

        op = lex_shell_command("git status &\\\n& git push", posix=True)
        self.assertEqual(op.commands[0].separator_after, "&&")
        self.assertEqual(len(op.commands), 2)

        fd = lex_shell_command("echo 2\\\n>/dev/null", posix=True)
        self.assertEqual(fd.commands[0].redirects[0].fd, "2")

        vfd = lex_shell_command("echo {f\\\nd}\\\n>/dev/null", posix=True)
        self.assertEqual(vfd.commands[0].redirects[0].fd, "{fd}")

        ar = lex_shell_command("echo $(\\\n(1+2))", posix=True)
        self.assertEqual(ar.substitutions[0].kind, SubstitutionKind.ARITHMETIC)

        var = lex_shell_command("echo $F\\\nOO", posix=True)
        self.assertEqual(var.substitutions[0].var_name, "FOO")

        ps = lex_shell_command("cat <\\\n(echo ok)", posix=True)
        self.assertEqual(ps.substitutions[0].kind, SubstitutionKind.PROCESS_IN)

    def test_subcmd_case_after_function_time_and_coproc(self) -> None:
        prefixes = (
            "f()",
            "function f",
            "function f()",
            "time",
            "time -p",
            "coproc",
            "coproc M",
        )
        for pfx in prefixes:
            src = f'echo "$({pfx} case x in a) : \'"\';; esac)"; git push #\''
            with self.subTest(prefix=pfx):
                r = lex_shell_command(src, posix=True)
                self.assertEqual([c.unquoted_command_head for c in r.commands],
                                 ["echo", "git"])
                self.assertFalse(r.has_errors, r.issues)
        unfed = lex_shell_command("echo $(cat <<EOF)", posix=True)
        self.assertTrue(unfed.has_unterminated_heredoc)
        self.assertTrue(unfed.has_errors)

    def test_crlf_heredoc_delimiter_mismatch_fails_closed(self) -> None:
        src = "cat <<'EOF'\nEOF\r\necho '\nEOF\ngit push #'"
        r = lex_shell_command(src, posix=True)
        self.assertEqual([c.unquoted_command_head for c in r.commands],
                         ["cat", "git"])
        self.assertTrue(r.has_errors)
        self.assertTrue(
            any(i.kind == "crlf_heredoc_delimiter" for i in r.issues))
        delim_crlf = lex_shell_command("cat <<EOF\\\r\nbody\nEOF\n", posix=True)
        self.assertTrue(
            any(i.kind == "crlf_ambiguity" for i in delim_crlf.issues))

    def test_raw_and_ansi_c_nul_bytes_fail_closed(self) -> None:
        samples = (
            r"$'git\0pad' push",
            r"$'git\x00pad' push",
            r"$'git\u0000pad' push",
            r"$'git\U00000000pad' push",
            r"$'git\c@pad' push",
            "'g\x00it' push",
            '"g\x00it" push',
            "g\x00it push",
            "g\\\x00it push",
        )
        for s in samples:
            with self.subTest(src=s):
                r = lex_shell_command(s, posix=True)
                self.assertTrue(r.has_errors, s)
                head = r.commands[0].command_head_token
                self.assertIsNotNone(head)
                assert head is not None
                self.assertTrue(head.has_nul_byte)
                self.assertIsNone(r.commands[0].unquoted_command_head)
        many = lex_shell_command("\x00" * 40, posix=True)
        self.assertTrue(any(
            i.kind == "nul_byte_truncated" for i in many.issues))
        self.assertEqual(len(many.issues), 17)
        for embedded in (
                'echo $"a\x00b"',
                "echo <(a\x00b)",
                "echo `a\x00b`",
                "echo $(a\x00b)",
                "echo $'a\x00b'",
                "echo a\x00b",
                "echo $",
        ):
            re = lex_shell_command(embedded, posix=True)
            if "\x00" in embedded:
                self.assertTrue(re.has_errors, embedded)
                self.assertTrue(re.commands[0].word_tokens[1].has_nul_byte,
                                embedded)

    def test_piped_from_previous_across_newlines_and_blocks(self) -> None:
        for s in (
                "echo 'git push' |\nbash",
                "echo 'git push' |&\nbash",
                "echo 'git push' | (bash)",
                "echo 'git push' | { bash; }",
                "echo 'git push' |\n(bash)",
        ):
            with self.subTest(src=s):
                r = lex_shell_command(s, posix=True)
                self.assertTrue(r.commands[1].piped_from_previous, s)
        after = lex_shell_command("echo a | { cat; }; echo b", posix=True)
        self.assertTrue(after.commands[1].piped_from_previous)
        self.assertFalse(after.commands[2].piped_from_previous)
        # `&&\n` preserves `&&` continuation separator across blank lines.
        lst = lex_shell_command("echo a &&\n\necho b", posix=True)
        self.assertEqual(lst.commands[1].separator_before, "&&")

    def test_func_stack_does_not_leak_on_malformed_constructs(self) -> None:
        r1 = lex_shell_command(
            "outer() { inner() case ; echo hi; }; echo after", posix=True)
        self.assertIsNone(r1.commands[-1].enclosing_function)
        self.assertEqual(r1.commands[1].enclosing_function, "outer")

        r2 = lex_shell_command("f() time; git push", posix=True)
        self.assertIsNone(r2.commands[-1].enclosing_function)

        r3 = lex_shell_command("{ f() } git push", posix=True)
        self.assertIsNone(r3.commands[-1].enclosing_function)
        self.assertTrue(r3.has_errors)

        r4 = lex_shell_command("f() g() { echo hi; }", posix=True)
        self.assertTrue(r4.has_errors)
        self.assertEqual(r4.commands[0].enclosing_function, "g")

        r5 = lex_shell_command("f() ! }", posix=True)
        self.assertTrue(r5.has_errors)

    def test_compound_edge_cases_and_strict_posix_dialect(self) -> None:
        for_do = lex_shell_command("for x in do a; do git push; done",
                                   posix=True)
        self.assertFalse(for_do.has_errors, for_do.issues)
        self.assertEqual([c.unquoted_command_head for c in for_do.commands],
                         ["x", "git"])

        tp = lex_shell_command("time -p (git push)", posix=True)
        self.assertEqual(len(tp.commands), 1)
        self.assertEqual(tp.commands[0].unquoted_command_head, "git")

        cp = lex_shell_command("coproc M { git push; }", posix=True)
        self.assertFalse(cp.has_errors, cp.issues)
        self.assertEqual(cp.commands[0].unquoted_command_head, "git")

        arr = lex_shell_command("A=\\\n(a b)", posix=True)
        self.assertEqual(len(arr.commands), 1)
        self.assertTrue(arr.commands[0].is_assignment_only)

        idx_a = lex_shell_command("a[0]=1 git push", posix=True)
        self.assertEqual(idx_a.commands[0].assignments[0].assignment_name,
                         "a[0]")

        bad_for = lex_shell_command("for ((i=0; i<3 ) )", posix=True)
        self.assertTrue(bad_for.has_errors)
        self.assertTrue(bad_for.has_unclosed_compound)

        sp = lex_shell_command("echo hi &>/dev/null git push",
                               posix=True,
                               strict_posix=True)
        self.assertEqual([c.unquoted_command_head for c in sp.commands],
                         ["echo", "git"])
        bw = lex_shell_command("echo hi &>/dev/null git push", posix=True)
        self.assertTrue(
            any(i.kind == "dialect_ampersand_redirect" for i in bw.issues))
        self.assertEqual(
            lex_shell_command("echo hi &>/dev/null", posix=True).issues, ())

        # `<<\EOF` distinguishes backslash escape from quote flags.
        esc_hd = lex_shell_command("cat <<\\EOF\nhi\nEOF\n", posix=True)
        dtok = esc_hd.commands[0].redirects[0].target_token
        assert dtok is not None
        self.assertTrue(dtok.has_backslash_escape)
        self.assertFalse(dtok.has_quotes)
        self.assertTrue(dtok.is_quoted)

    def test_malformed_syntax_and_nested_strip_tab_heredoc(self) -> None:
        for bad, kind in (
            ("echo a ;; echo b", "unexpected_case_terminator"),
            ("case x in ) echo hi;; esac", "empty_case_pattern"),
            ("then git push", "unexpected_keyword"),
            ("else git push", "unexpected_keyword"),
            ("elif git push", "unexpected_keyword"),
            ("do git push", "unexpected_keyword"),
            ("git status |", "unexpected_eof_operator"),
            ("git status |&", "unexpected_eof_operator"),
            ("git status &&", "unexpected_eof_operator"),
            ("git status ||", "unexpected_eof_operator"),
            ("git status |\n", "unexpected_eof_operator"),
        ):
            with self.subTest(src=bad):
                r = lex_shell_command(bad, posix=True)
                self.assertTrue(r.has_errors, bad)
                self.assertTrue(any(i.kind == kind for i in r.issues), r.issues)

        tab_hd = lex_shell_command(
            "cat <<-EOF\n\t$(cat <<INNER\n\thi\n\tINNER\n\t)\n\tEOF\n",
            posix=True,
        )
        self.assertFalse(tab_hd.has_errors, tab_hd.issues)
        self.assertEqual(tab_hd.heredocs[0].substitutions[0].kind,
                         SubstitutionKind.COMMAND)

    def test_linear_scaling_and_memoized_backtracking(self) -> None:
        is_traced = sys.gettrace() is not None or (
            hasattr(sys, "monitoring") and
            sys.monitoring.get_tool(sys.monitoring.COVERAGE_ID) is not None)
        trace_scale = 8.0 if is_traced else 1.0

        t0 = time.monotonic()
        r_bt = lex_shell_command("$((:" * 64 + ") )" * 64, posix=True)
        self.assertLess(time.monotonic() - t0, 2.0 * trace_scale)
        _assert_invariants(self, r_bt)

        t1 = time.monotonic()
        r_dq = lex_shell_command('echo "' + "$((:" * 32 + ") )" * 32 + '"',
                                 posix=True)
        self.assertLess(time.monotonic() - t1, 2.0 * trace_scale)
        _assert_invariants(self, r_dq)

        t2 = time.monotonic()
        r_hd = lex_shell_command(": <<E\nx\nE\n" * 2000, posix=True)
        self.assertLess(time.monotonic() - t2, 3.0 * trace_scale)
        self.assertEqual(len(r_hd.heredocs), 2000)

        t3 = time.monotonic()
        r_sc = lex_shell_command("(" * 2000 + "a;" * 2000, posix=True)
        self.assertLess(time.monotonic() - t3, 3.0 * trace_scale)
        self.assertTrue(r_sc.has_unclosed_compound)

        t4 = time.monotonic()
        r_pr = lex_shell_command("(" * 1000 + "a; " + ") " * 1000, posix=True)
        self.assertLess(time.monotonic() - t4, 3.0 * trace_scale)
        _assert_invariants(self, r_pr)

    def test_review_regressions_arith_heredoc_assign_and_func_body(
            self) -> None:
        # Multiline `(( ... ))` with pending heredoc reads body after `))` line.
        ml_hd = lex_shell_command(
            "cat <<EOF && (( 1\n+ 2 )) && git push\nbody\nEOF\n",
            posix=True,
        )
        self.assertFalse(ml_hd.has_errors, ml_hd.issues)
        self.assertEqual(len(ml_hd.heredocs), 1)
        self.assertEqual(ml_hd.heredocs[0].body_text, "body\n")
        self.assertEqual([c.header_kind for c in ml_hd.commands], [
            CommandHeaderKind.NONE,
            CommandHeaderKind.ARITH_CMD,
            CommandHeaderKind.NONE,
        ])
        self.assertEqual(ml_hd.commands[2].unquoted_command_head, "git")

        ml_trap = lex_shell_command(
            "cat <<EOF && (( 1\nEOF\n+ 2 ))\nrealbody\nEOF\n",
            posix=True,
        )
        self.assertFalse(ml_trap.has_errors, ml_trap.issues)
        self.assertEqual(len(ml_trap.heredocs), 1)
        self.assertEqual(ml_trap.heredocs[0].body_text, "realbody\n")

        # `(( ... ))` inside `$(...)` flags `ambiguous_arith_quote` on `'`.
        cmdsub_sq = lex_shell_command("echo $( (( 0 + '$(id)' )) )", posix=True)
        self.assertTrue(cmdsub_sq.has_errors)
        self.assertTrue(
            any(i.kind == "ambiguous_arith_quote" for i in cmdsub_sq.issues))
        self.assertEqual(cmdsub_sq.substitutions[0].children[0].inner_text,
                         "id")
        self.assertFalse(
            lex_shell_command("echo $( (( 1 + $(echo 'hi') )) )",
                              posix=True).has_errors)

        # Shared `$` scanner handles `$'...'` and `$"..."` in `$(...)` / `(( ))`.
        cmdsub_mix = lex_shell_command(
            "echo $( $'a)' $\"$(id)\" ) $( (( 1 + $\"$(date)\" )) )",
            posix=True,
        )
        self.assertFalse(cmdsub_mix.has_errors, cmdsub_mix.issues)
        self.assertEqual(
            [s.children[0].kind for s in cmdsub_mix.substitutions],
            [SubstitutionKind.LOCALE_QUOTE, SubstitutionKind.LOCALE_QUOTE],
        )

        # NUL bytes inside dynamic tokens within `(( ... ))` propagate cleanly.
        for src in (
                "(( 1 + $(echo 'a\x00b') ))",
                '(( 1 + $"a\x00b" ))',
                "(( 1 + `echo a\x00b` ))",
        ):
            with self.subTest(src=src):
                r_nul = lex_shell_command(src, posix=True)
                self.assertTrue(r_nul.has_errors, src)
                self.assertTrue(r_nul.commands[0].word_tokens[-1].has_nul_byte,
                                src)

        # Array-subscript `=` never splits `assignment_value_raw` prematurely.
        for src, is_app, exp_raw in (
            ("a[k=1]=val", False, "val"),
            ("a[k=1]+=val", True, "val"),
            ("a[k\\\n=1]=\\\nval", False, "\\\nval"),
        ):
            with self.subTest(src=src):
                ra = lex_shell_command(src, posix=True)
                self.assertFalse(ra.has_errors, ra.issues)
                atok = ra.commands[0].assignments[0]
                self.assertEqual(atok.assignment_name, "a[k=1]")
                self.assertEqual(atok.assignment_append, is_app)
                self.assertEqual(atok.assignment_value_raw, exp_raw)
                self.assertEqual(atok.assignment_value_literal, "val")

        # `f() (( ... ))` and `function f (( ... ))` classify as COMPOUND.
        for src, style in (
            ("f() (( 1 << 2 ))", FunctionStyle.POSIX),
            ("function f (( 1 << 2 ))", FunctionStyle.KEYWORD),
        ):
            with self.subTest(src=src):
                rf = lex_shell_command(src, posix=True)
                self.assertFalse(rf.has_errors, rf.issues)
                self.assertEqual(rf.heredocs, ())
                self.assertEqual(rf.function_headers[0].style, style)
                self.assertEqual(rf.function_headers[0].body_kind,
                                 FunctionBodyKind.COMPOUND)
                self.assertEqual(rf.commands[0].header_kind,
                                 CommandHeaderKind.ARITH_CMD)
                self.assertEqual(rf.commands[0].enclosing_function, "f")


class LegacyParityAndPrefixFuzzTest(unittest.TestCase):
    """Parity against old `shell_segments` cases & every-prefix fuzz sweep."""

    def test_legacy_shell_segments_regression_cases(self) -> None:
        r1 = lex_shell_command(
            'cd /src && bazel test //a:b | tee log; '
            'echo "x; y" \'p | q\' \\; done',
            posix=True,
        )
        self.assertEqual(
            [c.raw_text for c in r1.commands],
            [
                "cd /src",
                "bazel test //a:b",
                "tee log",
                'echo "x; y" \'p | q\' \\; done',
            ],
        )

        r2 = lex_shell_command(
            "cat > notes.txt <<'EOF'\n"
            "Don't forget; bazel test //x:y\nEOF\ngit commit -m wip",
            posix=True,
        )
        self.assertEqual([c.raw_text for c in r2.commands],
                         ["cat > notes.txt <<'EOF'", "git commit -m wip"])

        r3 = lex_shell_command(
            "cat <<-END <<\"B\"\n\tit's a\n\tEND\nb | c\nB\necho done",
            posix=True,
        )
        self.assertEqual([c.raw_text for c in r3.commands],
                         ['cat <<-END <<"B"', "echo done"])
        self.assertFalse(r3.heredocs[0].delimiter_quoted)
        self.assertTrue(r3.heredocs[1].delimiter_quoted)

        r4 = lex_shell_command("cat <<< \"it's\"; echo ${#ARR} $#", posix=True)
        self.assertEqual([c.raw_text for c in r4.commands],
                         ['cat <<< "it\'s"', "echo ${#ARR} $#"])

    def test_every_prefix_of_complex_scripts_never_crashes(self) -> None:
        scripts = (
            "f() { (cd /a && git push origin HEAD@{0}:refs/for/main); }; f",
            'case "$1" in (a|b) echo $(id);;& *) bash <<EOF\n$(x)\nEOF\nesac',
            "cat <<< $'\\x67\\u0069\\U00000074' && echo $\"$(echo hi)\"",
            'for ((i=0; i<3; i++)); do [[ -n ${v:-"}"} ]] && echo `id`; done',
            "ARR=(a b $((1+2)) $((echo a); (echo b)))",
            r'cd "C:\src\测试_🚀_é" && { echo ok; } >out 2>&1',
        )
        for script in scripts:
            for k in range(len(script) + 1):
                _assert_invariants(self,
                                   lex_shell_command(script[:k], posix=True))
                _assert_invariants(self,
                                   lex_shell_command(script[:k], posix=False))

    def test_pathological_junk_inputs_fail_closed(self) -> None:
        big = "echo 'x' && " * 500 + "git status"
        res = lex_shell_command(big, posix=True)
        self.assertEqual(len(res.commands), 501)
        self.assertEqual(res.commands[-1].unquoted_command_head, "git")
        for junk in ("(" * 200, "{" + " { " * 100, "`" * 201, "'" * 201):
            rj = lex_shell_command(junk, posix=True)
            _assert_invariants(self, rj)
            self.assertTrue(rj.has_errors, repr(junk[:16]))


if __name__ == "__main__":
    unittest.main()
