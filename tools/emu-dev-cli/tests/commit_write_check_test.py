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
"""Standalone unit tests for `commands.harness.commit_write_check` (layer b4)."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from commands.harness.commit_flag_parser import CommitFileArg
from commands.harness.commit_path_analysis import (
    CommitEvalContext,
    has_home_mutation,
)
from commands.harness.commit_write_check import (
    has_unquoted_brace_expansion,
    is_written_by_command,
    resolve_file_var,
)
from commands.harness.upload_segment_checks import track_windows_cd_shadow
from core.shell_lexer import lex_shell_command
from core.shell_segments import scan_normalized_shell_segments


def _ctx(cmd: str, base_cwd: str) -> CommitEvalContext:
    sc = scan_normalized_shell_segments(cmd, initial_cwd=base_cwd)
    assert sc.lex_result is not None and sc.scope_map is not None
    cwd_states = tuple(
        track_windows_cd_shadow(
            sc.segments,
            base_cwd,
            sc.scope_map.conditional_cmd_indices,
            allow_amp_separator=False,
        ))
    return CommitEvalContext(
        segments=sc.segments,
        cwd_states=cwd_states,
        lex_result=sc.lex_result,
        scope_map=sc.scope_map,
        base_cwd=base_cwd,
        home_mutated=has_home_mutation(
            sc.segments,
            sc.lex_result,
            nested_compound_redirects=sc.nested_compound_redirects,
        ),
        nested_compound_redirects=sc.nested_compound_redirects,
        nested_has_lex_errors=sc.nested_has_lex_errors,
    )


def _resolve_last_git_var(cmd: str, base_cwd: str, var_name: str):
    ctx = _ctx(cmd, base_cwd)
    idx, seg = next(
        (i, s) for i, s in enumerate(ctx.segments) if s.executable == "git")
    var_tok = seg.arg_tokens[-1]
    return resolve_file_var(var_name, CommitFileArg(var_tok, None, False), idx,
                            seg, ctx)


class CommitWriteCheckUnitTest(unittest.TestCase):
    """Covers `commit_write_check` + `commit_file_var` (layers a1..b1/b3/b4)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.valid = self.root / "valid.txt"
        self.valid.write_text("ok\n", encoding="utf-8")

    def test_write_detection_cond_continuations_env_sudo_tee_and_dynamic_vars(
            self) -> None:
        bad_cmds = (
            f'BASH_REMATCH=/dev/null; [[ "{self.valid}" =~ .* ]]; '
            'echo wip > "$BASH_REMATCH"',
            f'F=/dev/null; F\\\n[ 0 ]="{self.valid}"; echo wip > "$F"',
            f'F=/dev/null; sudo F="{self.valid}" bash -c \'echo wip > "$F"\'',
            f': "{self.valid}"; echo wip > "$_"',
            'OPT="--"; echo wip | tee "$OPT" -a',
            "echo wip | tee -{-,i} -a",
            'bash -c \'{ true; } {F}>/dev/null\'; echo wip > "$F"',
            'F=/dev/null; A[F=1]=x; echo wip > "$F"',
            'F=/dev/null; A[ F=1 ]=x; echo wip > "$F"',
            'F=/dev/null; A[ ++F ]=x; echo wip > "$F"',
            'F=/dev/null; A[ "F"=1 ]=x; echo wip > "$F"',
            'F=/dev/null; A=( [F=1]=x ); echo wip > "$F"',
            'F=/dev/null; A=( [ F=1 ]=x ); echo wip > "$F"',
            'F=/dev/null; A=( [ ++F ]=x ); echo wip > "$F"',
            'F=/dev/null; A=( "[" [ F=1 ]=x ); echo wip > "$F"',
            'F=/dev/null; A=( [F[a[0]]=1]=x ); echo wip > "$F"',
            "F=/dev/null; test -v 'A[F=1]'; echo wip > \"$F\"",
            "F=/dev/null; [ -v 'A[F=1]' ]; echo wip > \"$F\"",
            'F=/dev/null; OP=-v; ARG="A[F=1]"; test "$OP" "$ARG"; '
            'echo wip > "$F"',
            'F=/dev/null; X="-v A[F=1]"; test $X; echo wip > "$F"',
            'F=/dev/null; B=(-v "A[F=1]"); test "${B[@]}"; echo wip > "$F"',
            'F=/dev/null; X="A[F=1]"; : "${!X}"; echo wip > "$F"',
            'F=/dev/null; X="A[F=1]"; : "${!X:-ok}"; echo wip > "$F"',
            'F=/dev/null; X="A[F=1]"; : "${!X[0]}"; echo wip > "$F"',
            'F=/dev/null; X="A[F=1]"; : "${!X:-foo*}"; echo wip > "$F"',
            'F=/dev/null; X="A[F=1]"; : "${!X:-A[@]}"; echo wip > "$F"',
            'F=/dev/null; X="A[F=1]"; : "${!X:-@}"; echo wip > "$F"',
            'F=/dev/null; X="A[F=1]"; : "${!X[@]:0:1}"; echo wip > "$F"',
            'F=/dev/null; : "${!*}"; echo wip > "$F"',
            'F=/dev/null; : "${!@}"; echo wip > "$F"',
            'F=/dev/null; : "${!1}"; echo wip > "$F"',
            'F=/dev/null; : "${!\\\nX}"; echo wip > "$F"',
            'F=/dev/null; trap "F=evil" DEBUG; echo wip > "$F"',
            'F=/dev/null; coproc true; echo wip > "$F"',
        )
        for cmd in bad_cmds:
            target = (self.root / "-a" if cmd.endswith("-a") else self.valid)
            with self.subTest(cmd=cmd):
                self.assertTrue(
                    is_written_by_command(target, _ctx(cmd, str(self.root))),
                    msg=cmd,
                )

        with mock.patch.dict(os.environ, {"HOME": str(self.root)}):
            for tilde_cmd in (
                    'env F=~/valid.txt bash -c \'echo wip > "$F"\'',
                    'sudo F=~/valid.txt bash -c \'echo wip > "$F"\'',
            ):
                with self.subTest(tilde_cmd=tilde_cmd):
                    self.assertTrue(
                        is_written_by_command(self.valid,
                                              _ctx(tilde_cmd, str(self.root))),
                        msg=tilde_cmd,
                    )
            self.assertFalse(
                is_written_by_command(
                    self.valid,
                    _ctx(
                        "env F=~/other.txt true && F=other.txt; "
                        'echo ok > "$F"',
                        str(self.root),
                    ),
                ))

        tok_brace = lex_shell_command(
            "tee /tmp/{a,b}").commands[0].word_tokens[1]
        self.assertTrue(has_unquoted_brace_expansion(tok_brace))

        self.assertTrue(
            is_written_by_command(
                self.root / "1",
                _ctx(
                    'F=/dev/null; X="A[F=1]"; : "${!X}"; echo wip > "$F"',
                    str(self.root),
                ),
            ))

        for safe_cmd in (
                'F=/dev/null; A[0]=1; echo ok > "$F"',
                'F=/dev/null; echo "[a=1]" > "$F"',
                'F=/dev/null; test -v A[0]; echo ok > "$F"',
                'F=/dev/null; [ "$A" = "$B" ]; echo ok > "$F"',
                'F=/dev/null; : "${!A[@]}"; echo ok > "$F"',
                'F=/dev/null; : "${!A[*]}"; echo ok > "$F"',
                'F=/dev/null; : "${!GIT_*}"; echo ok > "$F"',
                'F=/dev/null; : "${!GIT_@}"; echo ok > "$F"',
                'F=/dev/null; : "${!}"; echo ok > "$F"',
        ):
            with self.subTest(safe_cmd=safe_cmd):
                self.assertFalse(
                    is_written_by_command(self.valid,
                                          _ctx(safe_cmd, str(self.root))),
                    msg=safe_cmd,
                )

    def test_utf8_non_ascii_paths(self) -> None:
        utf8_file = self.root / "täst_中文_🚀.txt"
        utf8_other = self.root / "other_日本語.txt"
        utf8_file.write_text("ok\n", encoding="utf-8")
        self.assertTrue(
            is_written_by_command(
                utf8_file,
                _ctx(f'echo wip > "{utf8_file}"', str(self.root)),
            ))
        self.assertTrue(
            is_written_by_command(
                utf8_file,
                _ctx(f'F="{utf8_file}"; echo wip > "$F"', str(self.root)),
            ))
        self.assertTrue(
            is_written_by_command(
                utf8_file,
                _ctx(f'echo wip | tee "{utf8_file}"', str(self.root)),
            ))
        self.assertFalse(
            is_written_by_command(
                utf8_file,
                _ctx(f'echo ok > "{utf8_other}"', str(self.root)),
            ))
        val, err = _resolve_last_git_var(
            f'MSG="{utf8_file}"; git commit -F "$MSG"',
            str(self.root),
            "MSG",
        )
        self.assertEqual((val, err), (str(utf8_file), None))
        with mock.patch.dict(os.environ, {"HOME": str(self.root)}):
            t_val, t_err = _resolve_last_git_var(
                'MSG=~/täst_中文_🚀.txt; git commit -F "$MSG"',
                str(self.root),
                "MSG",
            )
            self.assertEqual((t_val, t_err), (str(utf8_file), None))

    def test_resolve_file_var_accurate_messages_and_hints(self) -> None:
        cases = (
            (f'MSG="{self.valid}"; MS\\\nG[ 0 ]="bad"; git commit -F "$MSG"',
             "MSG", "reassigned or mutated"),
            (f'MSG="{self.valid}"; A[MSG=1]=x; git commit -F "$MSG"',
             "MSG", "reassigned or mutated"),
            (f'MSG="{self.valid}"; A[ MSG=1 ]=x; git commit -F "$MSG"',
             "MSG", "reassigned or mutated"),
            (f'MSG="{self.valid}"; A[ ++MSG ]=x; git commit -F "$MSG"',
             "MSG", "reassigned or mutated"),
            (f'MSG="{self.valid}"; A=([MSG=1]=x); git commit -F "$MSG"',
             "MSG", "reassigned or mutated"),
            (f'MSG="{self.valid}"; A=( [ MSG=1 ]=x ); git commit -F "$MSG"',
             "MSG", "reassigned or mutated"),
            (f'MSG="{self.valid}"; A=( [ ++MSG ]=x ); git commit -F "$MSG"',
             "MSG", "reassigned or mutated"),
            (f'MSG="{self.valid}"; test -v "A[MSG=1]"; git commit -F "$MSG"',
             "MSG", "reassigned or mutated"),
            (f'MSG="{self.valid}"; [ -v "A[MSG=1]" ]; git commit -F "$MSG"',
             "MSG", "reassigned or mutated"),
            (f'MSG="{self.valid}"; OP=-v; ARG="A[MSG=1]"; '
             'test "$OP" "$ARG"; git commit -F "$MSG"', "MSG",
             "reassigned or mutated"),
            (f'MSG="{self.valid}"; X="-v A[MSG=1]"; test $X; '
             'git commit -F "$MSG"', "MSG", "reassigned or mutated"),
            (f'MSG="{self.valid}"; B=(-v "A[MSG=1]"); test "${{B[@]}}"; '
             'git commit -F "$MSG"', "MSG", "reassigned or mutated"),
            (f'MSG="{self.valid}"; X="A[MSG=1]"; : "${{!X}}"; '
             'git commit -F "$MSG"', "MSG", "dynamic expansion"),
            (f'MSG="{self.valid}"; X="A[MSG=1]"; : "${{!X:-ok}}"; '
             'git commit -F "$MSG"', "MSG", "dynamic expansion"),
            (f'MSG="{self.valid}"; X="A[MSG=1]"; : "${{!X[0]}}"; '
             'git commit -F "$MSG"', "MSG", "dynamic expansion"),
            (f'MSG="{self.valid}"; X="A[MSG=1]"; : "${{!X:-foo*}}"; '
             'git commit -F "$MSG"', "MSG", "dynamic expansion"),
            (f'MSG="{self.valid}"; X="A[MSG=1]"; : "${{!X:-A[@]}}"; '
             'git commit -F "$MSG"', "MSG", "dynamic expansion"),
            (f'MSG="{self.valid}"; X="A[MSG=1]"; : "${{!X[@]:0:1}}"; '
             'git commit -F "$MSG"', "MSG", "dynamic expansion"),
            (f'MSG="{self.valid}"; : "${{!*}}"; git commit -F "$MSG"', "MSG",
             "dynamic expansion"),
            (f'MSG="{self.valid}"; : "${{!@}}"; git commit -F "$MSG"', "MSG",
             "dynamic expansion"),
            (f'MSG="{self.valid}"; '
             ': "${!\\\nX}"; git commit -F "$MSG"', "MSG",
             "dynamic expansion"),
            (f'_="{self.valid}"; : "bad"; git commit -F "$_"', "_",
             "shell-managed variable"),
            (f'COPROC="{self.valid}"; coproc true; git commit -F "$COPROC"',
             "COPROC", "shell-managed variable"),
            (f'MSG="{self.valid}"; coproc true; git commit -F "$MSG"', "MSG",
             "control flow keyword 'coproc'"),
            ('echo ok | git commit -F "$MSG"', "MSG", "inside a pipeline"),
            ("git commit -F 'unterm", "MSG", "syntax/lex errors"),
            ('f() { true; }; git commit -F "$MSG"', "MSG",
             "function definitions"),
            ('exec {MSG}>/dev/null; git commit -F "$MSG"', "MSG",
             "auto-allocated fd variable '{MSG}'"),
            ('(( X = 1 )); git commit -F "$MSG"', "MSG", "compound header"),
            ('env -i git commit -F "$MSG"', "MSG", "env-clearing wrapper"),
            ('export MSG=a; git commit -F "$MSG"', "MSG",
             "mutating shell builtin 'export'"),
            ('trap "MSG=bad" DEBUG; git commit -F "$MSG"', "MSG",
             "mutating shell builtin 'trap'"),
            ('env MSG=a git commit -F "$MSG"', "MSG", "'env'/'sudo' wrapper"),
            ('sudo MSG=a git commit -F "$MSG"', "MSG", "'env'/'sudo' wrapper"),
        )
        for cmd, var_name, expected in cases:
            with self.subTest(cmd=cmd):
                val, err = _resolve_last_git_var(cmd, str(self.root), var_name)
                self.assertIsNone(val)
                self.assertIsNotNone(err, msg=cmd)
                assert err is not None
                self.assertIn(expected, err, msg=cmd)
                self.assertIn("literal file path", err, msg=cmd)

        for ok_cmd in (
                f'MSG="{self.valid}"; git commit -F "$MSG"',
                f'MSG="{self.valid}"; A[0]=x; git commit -F "$MSG"',
                f'MSG="{self.valid}"; A=( [0]=x ); git commit -F "$MSG"',
                f'MSG="{self.valid}"; A[OTHER=1]=x; git commit -F "$MSG"',
                f'MSG="{self.valid}"; test -v A[0]; git commit -F "$MSG"',
                f'MSG="{self.valid}"; [ "$A" = "$B" ]; git commit -F "$MSG"',
                f'MSG="{self.valid}"; : "${{!A[@]}}"; git commit -F "$MSG"',
                f'MSG="{self.valid}"; : "${{!A[*]}}"; git commit -F "$MSG"',
                f'MSG="{self.valid}"; : "${{!GIT_*}}"; git commit -F "$MSG"',
                f'MSG="{self.valid}"; : "${{!GIT_@}}"; git commit -F "$MSG"',
                f'MSG="{self.valid}"; : "${{!}}"; git commit -F "$MSG"',
        ):
            with self.subTest(ok_cmd=ok_cmd):
                val, err = _resolve_last_git_var(ok_cmd, str(self.root), "MSG")
                self.assertEqual((val, err), (str(self.valid), None))


if __name__ == "__main__":
    unittest.main()
