#!/usr/bin/env python3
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
"""Standalone unit tests for `commands.harness.commit_flag_parser` (layer b1)."""

from __future__ import annotations

import ast
import importlib
from pathlib import Path
import unittest

from commands.harness import commit_flag_parser, git_global_scan
from commands.harness.commit_flag_parser import (
    CommitFileArg,
    append_commit_trailers,
    extract_commit_sub_tokens,
    extract_simple_var_name,
    is_double_quoted_simple_var,
    parse_commit_flag_tokens,
    validate_commit_trailers,
)
from commands.harness.git_global_scan import scan_git_global_tokens
from core import architecture_policies as ap
from core.shell_lexer import lex_shell_command
from lib.commit_dialect_specs import CommitDialect, get_dialect_spec
from testlib.commit_fixtures import sample_restricted_codename

_FORBIDDEN_KEY = "TA" + "G"


def _lex_args(command: str):
    """Returns `ShellToken` args after `argv[0]` for a single command."""
    return lex_shell_command(command).commands[0].word_tokens[1:]


class CommitFlagParserUnitTest(unittest.TestCase):
    """Covers `commit_flag_parser` isolated to layers a1/a2/b1."""

    def test_pure_zero_io_and_transitive_imports(self) -> None:
        self.assertTrue(commit_flag_parser.__PURE_ZERO_IO__)
        src_path = Path(commit_flag_parser.__file__).resolve()
        source = src_path.read_text(encoding="utf-8")
        self.assertEqual(
            ap.validate_pure_zero_io_module(
                source, "src/commands/harness/commit_flag_parser.py"),
            [],
        )
        tree = ast.parse(source)
        checked = False
        for node in tree.body:
            if (isinstance(node, ast.If) and isinstance(node.test, ast.Name) and
                    node.test.id == "TYPE_CHECKING"):
                continue
            for sub in ast.walk(node):
                if isinstance(sub, ast.ImportFrom) and sub.module:
                    if sub.module.split(".",
                                        1)[0] in ("commands", "core", "lib"):
                        mod = importlib.import_module(sub.module)
                        self.assertTrue(
                            getattr(mod, "__PURE_ZERO_IO__", False),
                            msg=f"{sub.module!r} lacks __PURE_ZERO_IO__=True",
                        )
                        checked = True
        self.assertTrue(checked)
        self.assertTrue(git_global_scan.__PURE_ZERO_IO__)

    def test_is_double_quoted_simple_var_and_extract_name(self) -> None:
        for ok_expr, expected in (
            ('"$VAR"', "VAR"),
            ('"${VAR}"', "VAR"),
            ('"$a_1"', "a_1"),
            ('"$_x"', "_x"),
        ):
            tok = _lex_args(f"git {ok_expr}")[0]
            with self.subTest(ok_expr=ok_expr):
                self.assertTrue(is_double_quoted_simple_var(tok))
                self.assertEqual(extract_simple_var_name(tok), expected)

        for unquoted_expr, expected in (
            ("$VAR", "VAR"),
            ("${VAR}", "VAR"),
        ):
            tok = _lex_args(f"git {unquoted_expr}")[0]
            with self.subTest(unquoted_expr=unquoted_expr):
                self.assertFalse(is_double_quoted_simple_var(tok))
                self.assertEqual(extract_simple_var_name(tok), expected)

        for bad_expr in (
                '"$@"',
                '"$*"',
                '"$(id)"',
                '"$A$B"',
                '"foo$VAR"',
                '"${VAR:-x}"',
                '"$VAR"foo""',
                '""$VAR""',
                '"unterminated',
                "'$VAR'",
                "literal",
                r'"\$VAR"',
                r"$'ok\x00bad'",
                "$VAR/sub",
                '""$VAR',
                "$@",
                "$(id)",
        ):
            tok = _lex_args(f"git {bad_expr}")[0]
            with self.subTest(bad_expr=bad_expr):
                self.assertFalse(is_double_quoted_simple_var(tok))
                self.assertIsNone(extract_simple_var_name(tok))

    def test_extract_commit_sub_tokens(self) -> None:
        args = _lex_args(
            "git --shallow-file /tmp/s --namespace ns -C /repo commit -m hi")
        out = extract_commit_sub_tokens(
            scan_git_global_tokens(args),
            is_dashed_commit=False,
            has_env_dir_override=False,
        )
        self.assertIsNotNone(out)
        assert out is not None
        self.assertEqual([t.unquoted_literal_value for t in out[0]],
                         ["-m", "hi"])
        self.assertTrue(out[1])

        dashed = extract_commit_sub_tokens(
            scan_git_global_tokens(_lex_args("git-commit --amend --no-edit"),
                                   is_dashed=True),
            is_dashed_commit=True,
            has_env_dir_override=True,
        )
        self.assertIsNotNone(dashed)
        assert dashed is not None
        self.assertTrue(dashed[1])
        self.assertEqual(len(dashed[0]), 2)

        for bad in (
                "git status",
                "git -- commit",
                "git $DYN commit",
                "git {commit,-m,wip}",
                "git --namespace",
                "git -C /repo/{a,b} commit -m hi",
                "git c*mmit -m hi",
        ):
            with self.subTest(bad=bad):
                self.assertIsNone(
                    extract_commit_sub_tokens(
                        scan_git_global_tokens(_lex_args(bad)),
                        is_dashed_commit=False,
                        has_env_dir_override=False,
                    ))

    def test_flag_lifecycle_and_no_file_preserves_prior_file_args(self) -> None:
        toks = _lex_args(
            "git -m old --no-message -m p1 --message=p2 "
            "-F a.txt --no-file --file=b.txt --trailer Bug=1 --no-trailer "
            "--trailer Test=unit --amend --no-amend --amend --no-edit "
            "--gpg-sign=KEY --untracked-files=no -Skey -uno "
            "-U 3 --unified=5 --inter-hunk-context 2 --help-all -- path/*.py")
        parsed = parse_commit_flag_tokens(toks)
        self.assertIsNone(parsed.error)
        self.assertTrue(parsed.amend)
        self.assertTrue(parsed.no_edit)
        self.assertEqual(parsed.messages, ("p1", "p2"))
        # `--no-file` preserves prior `-F` entries matching live `git 2.56.1`.
        self.assertEqual([fa.literal_path for fa in parsed.file_args],
                         ["a.txt", "b.txt"])
        self.assertEqual(parsed.trailers, ("Test=unit",))

        # Abbreviated `--no-fil` also keeps prior `-F` intact.
        abbr = parse_commit_flag_tokens(
            _lex_args("git -F bad.txt --no-fil --amend --no-edit"))
        self.assertIsNone(abbr.error)
        self.assertEqual([fa.literal_path for fa in abbr.file_args],
                         ["bad.txt"])

        self.assertFalse(
            parse_commit_flag_tokens(
                _lex_args("git --amend --no-edit -e")).no_edit)
        self.assertFalse(
            parse_commit_flag_tokens(
                _lex_args("git --amend --no-edit --edit")).no_edit)

        attached = parse_commit_flag_tokens(
            _lex_args("git -amhello -F/tmp/f.txt"))
        self.assertEqual(attached.messages, ("hello",))
        self.assertEqual([fa.literal_path for fa in attached.file_args],
                         ["/tmp/f.txt"])

        # Trailing-free `-F $MSG` / `--file ${UNSET}` and quoted `"$MSG"` stay.
        for ok_var in (
                "git -F $MSG",
                "git --file ${UNSET}",
                'git -F "$MSG" --no-file -m ok',
                'git --file "$MSG" --amend',
        ):
            with self.subTest(ok_var=ok_var):
                res = parse_commit_flag_tokens(_lex_args(ok_var))
                self.assertIsNone(res.error, msg=ok_var)
                self.assertIsInstance(res.file_args[0], CommitFileArg)
                self.assertIsNone(res.file_args[0].literal_path)

    def test_brace_glob_and_dynamic_operand_rejections(self) -> None:
        bad_cases = (
            ("git $FLAG", "dynamic"),
            ("git --allow-empty {--no-message,-m,wip}", "glob or brace"),
            ("git -m {a,--no-message,-m,wip}", "glob or brace"),
            ("git --author {'A <a@b.com>',--no-message,-m,wip}",
             "glob or brace"),
            (f"git -F {{a,--trailer={_FORBIDDEN_KEY}=agy}} -F valid.txt",
             "glob or brace"),
            ("git -F /tmp/*.txt", "glob or brace"),
            ("git --file=/tmp/{a,b}", "glob or brace"),
            ("git -m msg src/*.py", "glob or brace"),
            ("git -m wip -F $UNSET --no-message", "shift later operands"),
            ("git --file $UNSET --no-message", "shift later operands"),
            (f'git --trailer {_FORBIDDEN_KEY}=agy -F "$@" --no-trailer',
             "dynamic operand"),
            ("git -F $(evil) --no-trailer", "dynamic operand"),
            ('git --file ""$(echo x) --no-message', "dynamic operand"),
            ('git -F ""$X --no-file -m ok', "dynamic operand"),
            ("git --message $DYN", "dynamic operand"),
            ("git -m $DYN", "dynamic operand"),
            ("git -t $DYN", "dynamic operand"),
            ("git --message", "missing operand"),
            ("git -m", "missing operand"),
            ("git -F", "missing operand"),
            ("git --bogus", "unrecognized or ambiguous"),
            ("git --amend=1", "boolean option"),
            ("git -X", "unrecognized short option"),
            ("git -- 'unterminated", "unterminated"),
        )
        for cmd, expected in bad_cases:
            with self.subTest(cmd=cmd):
                res = parse_commit_flag_tokens(_lex_args(cmd))
                self.assertIsNotNone(res.error, msg=cmd)
                assert res.error is not None
                self.assertIn(expected, res.error, msg=cmd)

    def test_append_commit_trailers_layout_and_whitespace(self) -> None:
        self.assertEqual(append_commit_trailers("subject", ()), "subject")
        self.assertEqual(append_commit_trailers("  \n\t\n", ("Bug: 1",)),
                         "Bug: 1")
        self.assertEqual(append_commit_trailers("subject\r\n", ("Bug: 1",)),
                         "subject\n\nBug: 1")
        # Trailing whitespace-only line stays in the existing trailer paragraph.
        self.assertEqual(
            append_commit_trailers(
                "feat(core): Fix\n\nBody.\n\nBug: 1\n   \n",
                ("Test: unit",),
            ),
            "feat(core): Fix\n\nBody.\n\nBug: 1\nTest: unit",
        )
        # Mixed trailing paragraph with `Signed-off-by: ` omits blank line when
        # trailer lines are at least 25% of the paragraph (`trailer.c`).
        self.assertEqual(
            append_commit_trailers(
                "feat(core): Fix\n\nNote line\nSigned-off-by: Alice <a@b.com>\n",
                ("Test: unit",),
            ),
            "feat(core): Fix\n\nNote line\nSigned-off-by: Alice <a@b.com>\n"
            "Test: unit",
        )
        self.assertEqual(
            append_commit_trailers(
                "feat(core): Fix\n\n(cherry picked from commit abc123)\nNote\n",
                ("Test: unit",),
            ),
            "feat(core): Fix\n\n(cherry picked from commit abc123)\nNote\n"
            "Test: unit",
        )
        # Below 25% trailer ratio (4 prose lines + 1 Signed-off-by) inserts blank.
        self.assertEqual(
            append_commit_trailers(
                "feat: x\n\nn1\nn2\nn3\nn4\nSigned-off-by: Alice\n",
                ("Test: unit",),
            ),
            "feat: x\n\nn1\nn2\nn3\nn4\nSigned-off-by: Alice\n\nTest: unit",
        )
        # Mixed trailing paragraph without git-generated prefix inserts blank.
        self.assertEqual(
            append_commit_trailers(
                "feat: x\n\nNote\nBug: 1\n",
                ("Test: unit",),
            ),
            "feat: x\n\nNote\nBug: 1\n\nTest: unit",
        )
        # RFC 822 folded continuation in trailer block omits blank line.
        self.assertEqual(
            append_commit_trailers(
                "feat: x\n\nBug: 1\n  cont\n",
                ("Test: unit",),
            ),
            "feat: x\n\nBug: 1\n  cont\nTest: unit",
        )

    def test_validate_commit_trailers(self) -> None:
        studio = get_dialect_spec(CommitDialect.STUDIO_BRACKET)
        norm, errs = validate_commit_trailers(
            (
                "Bug=123",
                f"{_FORBIDDEN_KEY.lower()}=agy",
                "Flag: EXEMPT",
                "plain line",
            ),
            studio,
        )
        self.assertEqual(
            norm,
            ("Bug: 123", f"{_FORBIDDEN_KEY.lower()}: agy", "Flag: EXEMPT",
             "plain line"),
        )
        self.assertEqual(len(errs), 2)
        platform = get_dialect_spec(CommitDialect.ANDROID_PLATFORM)
        _, c_errs = validate_commit_trailers(
            (f"Notes: touches {sample_restricted_codename()}",), platform)
        self.assertEqual(len(c_errs), 1)
        self.assertIn("restricted hardware codename", c_errs[0])


if __name__ == "__main__":
    unittest.main()
