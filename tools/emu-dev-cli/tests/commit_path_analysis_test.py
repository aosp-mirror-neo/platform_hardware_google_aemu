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
"""Standalone unit tests for `commands.harness.commit_path_analysis` (b3)."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from commands.harness import commit_var_arith, commit_var_mutations
from commands.harness.commit_path_analysis import (
    MUTATING_BUILTINS,
    MUTATING_HEADER_KINDS,
    CommitEvalContext,
    arith_mutates_var,
    assignment_has_unquoted_tilde,
    base_var_name,
    clears_env,
    expand_home_tilde_or_none,
    has_env_chdir,
    has_home_mutation,
    has_ifs_mutation,
    is_indirect_param_expansion,
    iter_command_fd_vars,
    reparse_git_invocation_for_segment,
    resolve_commit_path,
    strip_line_cont,
    sub_mutates_any_var,
    token_assignment_has_unquoted_tilde,
    token_has_unquoted_tilde_prefix,
    wrapper_prefix_tokens,
)
from commands.harness.upload_segment_checks import track_windows_cd_shadow
from core import architecture_policies as ap
from core.shell_lexer import CommandHeaderKind, lex_shell_command
from core.shell_segments import scan_normalized_shell_segments


def _make_ctx(command: str, base_cwd: str = "/tmp") -> CommitEvalContext:
    sc = scan_normalized_shell_segments(command, initial_cwd=base_cwd)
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


class CommitPathAnalysisUnitTest(unittest.TestCase):
    """Covers `commit_path_analysis` + `commit_var_mutations` (layers a1/a2/b3)."""

    def test_commit_var_mutations_is_pure_zero_io(self) -> None:
        for mod, rel_path in (
            (commit_var_arith, "src/commands/harness/commit_var_arith.py"),
            (commit_var_mutations,
             "src/commands/harness/commit_var_mutations.py"),
        ):
            self.assertTrue(mod.__PURE_ZERO_IO__)
            src = Path(mod.__file__).resolve().read_text(encoding="utf-8")
            self.assertEqual(
                ap.validate_pure_zero_io_module(src, rel_path),
                [],
                msg=rel_path,
            )
        self.assertIn("trap", MUTATING_BUILTINS)
        self.assertIn(CommandHeaderKind.COND, MUTATING_HEADER_KINDS)

    def test_arith_and_var_mutations(self) -> None:
        for expr in (
                "echo $(( HOME[a[0]] = 1 ))",
                "(( HO\\\nME = 1 ))",
                "X=HOME; (( $X = 1 ))",
                "bash -c '{ true; } {HOME}>/dev/null'",
                'echo "${A[HOME=1]}"',
                'echo "${A[++HOME]}"',
                'echo "${A:HOME=1:1}"',
                'echo "${A:HOME++:1}"',
                'echo "${HO\\\nME:=/evil}"',
                "for HO\\\nME in a; do true; done",
                "select HO\\\nME in a; do true; done",
                "A[HOME=1]=x",
                "A=( [HOME=1]=x )",
                "coproc HOME { true; }",
                "trap 'true; HOME=/evil' DEBUG; true",
                "[[ 0 -eq ++HOME ]]",
                "[[ 0 -eq 1+HOME++ ]]",
                '[[ 0 -eq "0+(HOME=1)" ]]',
                "declare A[HOME=1]=x",
                "declare A[ HOME=1 ]=x",
                "declare A[HOME=1]+=x",
                "declare A[a[HOME=1]]=x",
                'declare "A[HOME=1]"=x',
                "declare +x A[HOME=1]=x",
                "declare +x -n ref=HOME",
                'declare -i Y="HOME=1"',
                'declare -i Y; Y="HOME=1"',
                'declare -xi Y="HOME=1"',
                'declare +x -i Y="HOME=1"',
                'typeset -i Y="HOME=1"',
                'local -i Y="HOME=1"',
                'f() { local -i Y="HOME=1"; }; f',
                'declare -\\\ni Y="HOME=1"',
                'X="A[HOME=1]"; : "${!X}"',
                'X="A[HOME=1]"; : "${!X:-ok}"',
                'X="A[HOME=1]"; : "${!X[0]}"',
                'X="A[HOME=1]"; : "${!X:-foo*}"',
                'X="A[HOME=1]"; : "${!X:-A[@]}"',
                'X="A[HOME=1]"; : "${!X:-@}"',
                'X="A[HOME=1]"; : "${!X%%a*}"',
                'X="A[HOME=1]"; : "${!X/a/*}"',
                'X="A[HOME=1]"; : "${!X[@]:0:1}"',
                'X="A[HOME=1]"; : "${!X[@]:-ok}"',
                'X="A[HOME=1]"; : "${!X@Q}"',
                ': "${!*}"',
                ': "${!@}"',
                ': "${!1}"',
                ': "${!\\\nX}"',
                "bash -c ': \"${!X}\"'",
                "declare {HOME=1,OTHER=2}",
                "declare -a A=( [HOME=1]=x )",
                "declare -a A=([HOME=1]=x)",
                "declare -a A=( [ ++HOME ]=x )",
                "declare -a A=( foo [ HOME=1 ]=x )",
                "A=( [ ++HOME ]=x )",
                "A=( [ HOME=1 ]=x )",
                "A=( '[' [HOME=1]=x )",
                "A[ HOME=1 ]=x",
                "A[ ++HOME ]=x",
                "unset 'A[HOME=1]'",
                "[[ -v A[HOME=1] ]]",
                '[[ -v "A[HOME=1]" ]]',
                "[[ -v A[++HOME] ]]",
                "[[ -v A[ HOME=1 ] ]]",
                '[[ -v "$X" ]]',
                "[[ -v A[$X] ]]",
                "test -v 'A[HOME=1]'",
                "[ -v 'A[HOME=1]' ]",
                'test -v "A[ ++HOME ]"',
                'test -v "$X"',
                'test "$F" "A[HOME=1]"',
                'OP=-v; ARG="A[HOME=1]"; test "$OP" "$ARG"',
                'OP=-v; ARG="A[HOME=1]"; [ "$OP" "$ARG" ]',
                'X="-v A[HOME=1]"; test $X',
                'X="-v A[HOME=1]"; [ $X ]',
                'B=(-v "A[HOME=1]"); test "${B[@]}"',
                'B=(-v "A[HOME=1]"); [ "${B[@]}" ]',
                'test "$@"',
                'test "${@:2}"',
                'test "${!M[@]}"',
                'test "${!GIT_@}"',
                'test "${X:-"${B[@]}"}"',
                'test "${X:-$@}"',
                'test $"$@"',
                'test {-v,"A[HOME=1]"}',
                "test *",
                'test -? "$ARG"',
                'test -[vz] "$ARG"',
                'test [-][v] "$ARG"',
                'test "$(echo -v)" "$ARG"',
                "test $(echo -v)",
                'test -\\\nv "A[HOME=1]"',
                'test -z "" -a -v "A[HOME=1]"',
        ):
            with self.subTest(home_expr=expr):
                sc = scan_normalized_shell_segments(expr)
                assert sc.lex_result is not None
                self.assertTrue(
                    has_home_mutation(
                        sc.segments,
                        sc.lex_result,
                        nested_compound_redirects=sc.nested_compound_redirects,
                    ),
                    msg=expr,
                )

        for benign in (
                "echo $(( HOME == 1 ))",
                "echo $(( HOME != 1 ))",
                "[[ -f $HOME/msg.txt ]]",
                '[[ "$A" == "$B" ]]',
                "for x in HOME; do true; done",
                "coproc OTHER { true; }",
                'declare A="HOME=1"',
                'declare A="foo[HOME=1]"',
                'declare A[0]="foo[HOME=1]"',
                "declare A[0]=1",
                "A=( [0]=1 )",
                'A=( "[HOME=1]" )',
                'echo "[HOME=1]"',
                "[[ -v HOME ]]",
                "[[ -v A[0] ]]",
                "test -v A[0]",
                "[ -v A[0] ]",
                'test -n "A[HOME=1]"',
                '[ "$A" = "$B" ]',
                '[ "$A" != "$B" ]',
                'test "$A" == "$B"',
                'test -n "$A"',
                'test -z "$A"',
                '[ -f "$F" ]',
                'test "$A"',
                '[ "$A" ]',
                'test "${#B[@]}" -gt 0',
                'test "${B[*]}" = "x"',
                'test "$(echo hi)" = "hi"',
                'test "$OP" "A[0]"',
                "declare +i Y=1",
                "declare -- -i",
                ': "${!A[@]}"',
                ': "${!A[*]}"',
                ': "${!GIT_*}"',
                ': "${!GIT_@}"',
                ': "${!}"',
                ': "$!"',
                "unset A[0]",
        ):
            with self.subTest(benign=benign):
                sc = scan_normalized_shell_segments(benign)
                assert sc.lex_result is not None
                self.assertFalse(
                    has_home_mutation(
                        sc.segments,
                        sc.lex_result,
                        nested_compound_redirects=sc.nested_compound_redirects,
                    ),
                    msg=benign,
                )

        for ifs_expr in (
                "[[ 0 -eq ++IFS ]]",
                "trap 'IFS=:' DEBUG",
                "echo $(( IFS[a[0]] = 1 ))",
                "declare A[IFS=1]=x",
                'declare -i Y="IFS=1"',
                'typeset -i Y="IFS=1"',
                'f() { local -i Y="IFS=1"; }; f',
                'X="A[IFS=1]"; : "${!X}"',
                'X="A[IFS=1]"; : "${!X:-ok}"',
                'X="A[IFS=1]"; : "${!X[0]}"',
                'X="A[IFS=1]"; : "${!X:-foo*}"',
                "[[ -v A[IFS=1] ]]",
                "test -v 'A[IFS=1]'",
                'OP=-v; ARG="A[IFS=1]"; test "$OP" "$ARG"',
                'X="-v A[IFS=1]"; test $X',
                'B=(-v "A[IFS=1]"); test "${B[@]}"',
        ):
            with self.subTest(ifs_expr=ifs_expr):
                sc = scan_normalized_shell_segments(ifs_expr)
                assert sc.lex_result is not None
                self.assertTrue(
                    has_ifs_mutation(
                        sc.segments,
                        sc.lex_result,
                        nested_compound_redirects=sc.nested_compound_redirects,
                    ))

        self.assertTrue(is_indirect_param_expansion("!X"))
        self.assertTrue(is_indirect_param_expansion("!X:-foo*"))
        self.assertTrue(is_indirect_param_expansion("!X:-A[@]"))
        self.assertTrue(is_indirect_param_expansion("!*"))
        self.assertTrue(is_indirect_param_expansion("!@"))
        self.assertFalse(is_indirect_param_expansion("!A[@]"))
        self.assertFalse(is_indirect_param_expansion("!A[*]"))
        self.assertFalse(is_indirect_param_expansion("!PREFIX*"))
        self.assertFalse(is_indirect_param_expansion("!PREFIX@"))
        self.assertFalse(is_indirect_param_expansion("!"))
        sub_ind = lex_shell_command(': "${!X}"').substitutions[0]
        self.assertTrue(sub_mutates_any_var(sub_ind))
        sub_keys = lex_shell_command(': "${!A[@]}"').substitutions[0]
        self.assertFalse(sub_mutates_any_var(sub_keys))

        self.assertTrue(arith_mutates_var("HOME[a[b[0]]]++", "HOME"))
        self.assertFalse(arith_mutates_var("$X == 1", "HOME"))
        sc_fd = scan_normalized_shell_segments(
            "bash -c '{ true; } {HOME}>/dev/null'")
        assert sc_fd.lex_result is not None
        self.assertIn(
            "HOME",
            list(
                iter_command_fd_vars(sc_fd.segments, sc_fd.lex_result,
                                     sc_fd.nested_compound_redirects)),
        )

    def test_tilde_and_expanduser_fail_closed(self) -> None:
        self.assertEqual(strip_line_cont("\\\n\\\n~"), "~")
        self.assertEqual(base_var_name("ARR[0]"), "ARR")
        self.assertIsNone(expand_home_tilde_or_none("~+/a", False))
        self.assertIsNone(expand_home_tilde_or_none("~/a", True))
        with mock.patch("os.path.expanduser", side_effect=lambda p: p):
            self.assertIsNone(expand_home_tilde_or_none("~/msg.txt", False))
            self.assertIsNone(
                resolve_commit_path("~/msg.txt",
                                    "/tmp",
                                    expand_tilde=True,
                                    home_mutated=False))
        tok = lex_shell_command("env A=~/x").commands[0].word_tokens[1]
        self.assertTrue(token_assignment_has_unquoted_tilde(tok, "A"))
        assign_tok = lex_shell_command("A=~/x").commands[0].assignments[0]
        self.assertTrue(assignment_has_unquoted_tilde(assign_tok))
        w_tok = lex_shell_command("git ~/msg.txt").commands[0].word_tokens[1]
        self.assertTrue(token_has_unquoted_tilde_prefix(w_tok))
        sc_env = scan_normalized_shell_segments("env -i -C /tmp git status")
        self.assertTrue(clears_env(sc_env.segments[0]))
        self.assertTrue(has_env_chdir(sc_env.segments[0]))
        self.assertGreaterEqual(len(wrapper_prefix_tokens(sc_env.segments[0])),
                                1)

        with tempfile.TemporaryDirectory() as td:
            utf8_home = Path(td).resolve() / "täst_中文_🚀"
            expected = str(utf8_home / "msg_日本語.txt")
            with mock.patch.dict(os.environ, {"HOME": str(utf8_home)}):
                self.assertEqual(
                    expand_home_tilde_or_none("~/msg_日本語.txt", False),
                    expected,
                )
                self.assertEqual(
                    resolve_commit_path(
                        "~/msg_日本語.txt",
                        td,
                        expand_tilde=True,
                        home_mutated=False,
                    ),
                    Path(expected).resolve(strict=False),
                )
                self.assertIsNone(
                    resolve_commit_path(
                        "~/msg_日本語.txt",
                        td,
                        expand_tilde=True,
                        home_mutated=True,
                    ))

    def test_reparse_env_tilde_cross_depth_functions_and_env_wrapper(
            self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_home = str(Path(td) / "home")
            expected_gd = f"{fake_home}/repo/.git"
            with mock.patch.dict(os.environ, {"HOME": fake_home}):
                for cmd in (
                        "export GIT_DIR=~/repo/.git && bash -c 'git commit -m ok'",
                        "GIT_DIR=~/repo/.git bash -c 'git commit -m ok'",
                        "export GIT_DIR=~/repo/.git && echo $(git commit -m ok)",
                        "export GIT_DIR=~/repo/.git; unset -f GIT_DIR; "
                        "git commit -m ok",
                        "export GIT_DIR=~/repo/.git; declare -f GIT_DIR='~/x'; "
                        "git commit -m ok",
                        "export GIT_DIR=~/repo/.git; "
                        "declare +x -f GIT_DIR='~/x'; git commit -m ok",
                        "export GIT_DIR=~/repo/.git; "
                        "declare +x -F GIT_DIR='~/x'; git commit -m ok",
                        "export GIT_DIR=~/repo/.git; "
                        "typeset +x -f GIT_DIR='~/x'; git commit -m ok",
                        'export GIT_DIR=~/repo/.git; local GIT_DIR="~/x"; '
                        "git commit -m ok",
                        'export GIT_DIR=~/repo/.git; '
                        'command local GIT_DIR="~/x"; git commit -m ok',
                        'export GIT_DIR=~/repo/.git; '
                        'builtin local GIT_DIR="~/x"; git commit -m ok',
                        'export GIT_DIR=~/repo/.git; readonly GIT_DIR="~/x"; '
                        "git commit -m ok",
                        'export GIT_DIR=~/repo/.git; '
                        'sudo declare GIT_DIR="~/x"; git commit -m ok',
                        'export GIT_DIR=~/repo/.git; '
                        'env export GIT_DIR="~/x"; git commit -m ok',
                        "export GIT_DIR='~/x'; "
                        "export +n -f GIT_DIR=~/repo/.git; git commit -m ok",
                        "export GIT_DIR=~/repo/.git; g() { unset GIT_DIR; }; "
                        "git commit -m ok",
                        "f() { export GIT_DIR=~/repo/.git; }; "
                        "export GIT_DIR='~/x'; f; git commit -m ok",
                        "f() { export GIT_DIR=~/repo/.git; }; "
                        "g() { f; }; export GIT_DIR='~/x'; g; "
                        "git commit -m ok",
                        "f() { export GIT_DIR=~/repo/.git; }; "
                        "h() { f; }; g() { h; }; export GIT_DIR='~/x'; g; "
                        "git commit -m ok",
                        "bash -c 'export GIT_DIR=~/repo/.git; (unset GIT_DIR); "
                        "(git commit -m ok)'",
                        "env GIT_DIR=~/repo/.git git commit -m ok",
                ):
                    with self.subTest(expand_cmd=cmd):
                        ctx = _make_ctx(cmd, td)
                        idx, seg = next((i, s)
                                        for i, s in enumerate(ctx.segments)
                                        if s.executable == "git")
                        parsed, err = reparse_git_invocation_for_segment(
                            idx, seg, ctx)
                        self.assertIsNone(err, msg=cmd)
                        assert parsed is not None
                        self.assertEqual(parsed.git_dir_override,
                                         expected_gd,
                                         msg=cmd)

                for quoted_cmd in (
                        'env "GIT_DIR=~/repo/.git" git commit -m ok',
                        'export GIT_DIR=~/repo/.git; '
                        'declare +f GIT_DIR="~/x"; git commit -m ok',
                        "f() { export GIT_DIR=~/repo/.git; }; "
                        "g() { command f; }; export GIT_DIR='~/x'; g; "
                        "git commit -m ok",
                        "f() { export GIT_DIR=~/repo/.git; }; "
                        "g() { builtin f; }; export GIT_DIR='~/x'; g; "
                        "git commit -m ok",
                ):
                    with self.subTest(quoted_cmd=quoted_cmd):
                        ctx_q = _make_ctx(quoted_cmd, td)
                        idx_q, seg_q = next(
                            (i, s)
                            for i, s in enumerate(ctx_q.segments)
                            if s.executable == "git")
                        p_q, err_q = reparse_git_invocation_for_segment(
                            idx_q, seg_q, ctx_q)
                        self.assertIsNone(err_q)
                        assert p_q is not None
                        self.assertNotEqual(p_q.git_dir_override,
                                            expected_gd,
                                            msg=quoted_cmd)

    def test_reparse_error_messages_and_cd_slash_d_env_chdir(self) -> None:
        ctx_home = _make_ctx("HOME=/evil; GIT_DIR=~/r/.git git commit -m ok")
        idx, seg = next((i, s)
                        for i, s in enumerate(ctx_home.segments)
                        if s.executable == "git")
        _, err = reparse_git_invocation_for_segment(idx, seg, ctx_home)
        self.assertIsNotNone(err)
        assert err is not None
        self.assertIn("HOME", err)
        self.assertIn("explicit absolute path", err)

        ctx_wt = _make_ctx(
            'cd "$DYN" && git --git-dir=/tmp/b.git --work-tree=rel commit -m ok'
        )
        idx_w, seg_w = next((i, s)
                            for i, s in enumerate(ctx_wt.segments)
                            if s.executable == "git")
        _, err_w = reparse_git_invocation_for_segment(idx_w, seg_w, ctx_wt)
        self.assertIsNotNone(err_w)
        assert err_w is not None
        self.assertIn("rel", err_w)
        self.assertIn("explicit absolute path", err_w)

        sc = scan_normalized_shell_segments(
            "cd /d /root && env -C sub git commit -m ok", initial_cwd="/tmp")
        assert sc.lex_result is not None and sc.scope_map is not None
        synth = CommitEvalContext(
            segments=sc.segments,
            cwd_states=(("/tmp", False), ("/root", False)),
            lex_result=sc.lex_result,
            scope_map=sc.scope_map,
            base_cwd="/tmp",
            home_mutated=False,
        )
        _, err_c = reparse_git_invocation_for_segment(1, sc.segments[1], synth)
        self.assertIsNotNone(err_c)
        assert err_c is not None
        self.assertIn("env -C", err_c)


if __name__ == "__main__":
    unittest.main()
