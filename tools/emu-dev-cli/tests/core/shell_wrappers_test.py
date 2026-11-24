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
"""Comprehensive tests for `core.shell_wrappers` (`:emu_core`, zero-I/O)."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from types import MappingProxyType
import unittest

from core.shell_lexer import (
    CMD_PREFIX_KEYWORDS,
    QuoteKind,
    ShellToken,
    TokenKind,
    WordPart,
    lex_shell_command,
)
from core.shell_wrappers import (
    COMMAND_BUILTIN_SPEC,
    ChdirOp,
    CommandBuiltinSpec,
    EnvOp,
    EnvOpKind,
    MAX_WRAPPER_CHAIN_STEPS,
    NormalizedCommandHead,
    PREFIX_KEYWORD_NAMES,
    PYTHON_LAUNCHER_SPEC,
    PythonScriptLauncherSpec,
    SUDO_WRAPPER_SPEC,
    SudoWrapperSpec,
    WRAPPER_OPTION_SPECS,
    WrapperOptionSpec,
    WrapperStep,
    WrapperUnwrapResult,
    extract_raw_filename,
    extract_token_assignment,
    normalize_executable_name,
    token_path_text,
    unwrap_command_prefix,
)


def _unwrap_cmd(command: str, *, posix: bool = True) -> WrapperUnwrapResult:
    """Lexes a single simple command and runs `unwrap_command_prefix`."""
    res = lex_shell_command(command, posix=posix)
    if not res.commands:
        return unwrap_command_prefix((), posix=posix)
    span = res.commands[0]
    return unwrap_command_prefix(
        span.word_tokens,
        leading_assignments=span.assignments,
        prefix_keywords=span.prefix_keywords,
        posix=posix,
    )


class SpecTablesAndFreezingTest(unittest.TestCase):
    """Validates frozen declarative spec tables and deep-frozen results."""

    def test_spec_tables_and_constants(self) -> None:
        expected_wrappers = {
            "builtin",
            "chrt",
            "env",
            "exec",
            "ionice",
            "nice",
            "nohup",
            "setsid",
            "stdbuf",
            "taskset",
            "time",
            "timeout",
        }
        self.assertEqual(set(WRAPPER_OPTION_SPECS.keys()), expected_wrappers)
        self.assertIsInstance(WRAPPER_OPTION_SPECS, MappingProxyType)
        self.assertIsInstance(SUDO_WRAPPER_SPEC, SudoWrapperSpec)
        self.assertIsInstance(COMMAND_BUILTIN_SPEC, CommandBuiltinSpec)
        self.assertIsInstance(PYTHON_LAUNCHER_SPEC, PythonScriptLauncherSpec)
        self.assertIsInstance(PYTHON_LAUNCHER_SPEC.script_target_map,
                              MappingProxyType)
        self.assertIn("if", PREFIX_KEYWORD_NAMES)
        self.assertIn("!", PREFIX_KEYWORD_NAMES)
        self.assertIs(PREFIX_KEYWORD_NAMES, CMD_PREFIX_KEYWORDS)
        self.assertEqual(MAX_WRAPPER_CHAIN_STEPS, 64)

        custom_py = PythonScriptLauncherSpec(
            script_target_map={"custom.py": "custom"})
        self.assertIsInstance(custom_py.script_target_map, MappingProxyType)
        with self.assertRaises(TypeError):
            custom_py.script_target_map["x"] = "y"  # type: ignore[index]

    def test_result_and_step_deep_freezing(self) -> None:
        step = WrapperStep(
            wrapper="env",
            raw_name="env",
            consumed_tokens=["env", "-i"],  # type: ignore[arg-type]
            flags=["-i"],  # type: ignore[arg-type]
            operand_tokens=[],  # type: ignore[arg-type]
        )
        self.assertIsInstance(step.consumed_tokens, tuple)
        self.assertIsInstance(step.flags, tuple)
        self.assertIsInstance(step.operand_tokens, tuple)

        empty = WrapperUnwrapResult()
        self.assertIsNone(empty.canonical_command_name)
        with self.assertRaises(FrozenInstanceError):
            empty.is_indirect_exec = True  # type: ignore[misc]

        head = NormalizedCommandHead(
            raw_text="git",
            literal_value="git",
            basename="git",
            canonical_name="git",
        )
        populated = WrapperUnwrapResult(command_head=head, argv=("git",))
        self.assertEqual(populated.canonical_command_name, "git")

        self.assertEqual(normalize_executable_name("/usr/bin/git"),
                         ("git", True))
        self.assertEqual(normalize_executable_name("git.EXE"), ("git", False))
        self.assertEqual(
            normalize_executable_name("C:toolsgit.exe",
                                      raw_text=r"C:\tools\git.exe",
                                      posix=True),
            ("git", True),
        )
        self.assertEqual(extract_raw_filename("/a/b/__main__.py"),
                         "__main__.py")
        self.assertEqual(extract_raw_filename(r"C:\src\repo.py"), "repo.py")
        self.assertEqual(extract_raw_filename("plain"), "plain")

    def test_max_steps_validation_and_empty_inputs(self) -> None:
        with self.assertRaises(TypeError):
            unwrap_command_prefix(["git"],
                                  max_steps=True)  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            unwrap_command_prefix(["git"],
                                  max_steps="3")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            unwrap_command_prefix(["git"], max_steps=0)

        empty = unwrap_command_prefix([])
        self.assertIsNone(empty.command_head)
        self.assertEqual(empty.argv, ())
        self.assertFalse(empty.is_indirect_exec)

        only_str_assign = unwrap_command_prefix(
            [],
            leading_assignments=["FOO=1", "not_assign", "BAR+=2"],
            prefix_keywords=["if", ""],
        )
        self.assertEqual(
            [(o.kind, o.name, o.value) for o in only_str_assign.env_ops],
            [(EnvOpKind.SET, "FOO", "1"), (EnvOpKind.APPEND, "BAR", "2")],
        )
        self.assertEqual(only_str_assign.prefix_keywords, ("if",))

    def test_token_assignment_and_partial_quoted_extraction(self) -> None:
        self.assertIsNone(extract_token_assignment("no_equals"))
        self.assertIsNone(extract_token_assignment("=bad"))
        self.assertIsNone(extract_token_assignment("123=bad"))
        op = extract_token_assignment("GIT_DIR=/repo/测试_🚀_é")
        self.assertEqual(
            op,
            EnvOp(EnvOpKind.SET, "GIT_DIR", "/repo/测试_🚀_é", False,
                  "GIT_DIR=/repo/测试_🚀_é", ""))
        append_op = extract_token_assignment("PATH+=/extra")
        self.assertIsNotNone(append_op)
        assert append_op is not None
        self.assertEqual(append_op.kind, EnvOpKind.APPEND)
        self.assertEqual(append_op.name, "PATH")
        self.assertEqual(append_op.value, "/extra")

        # Partial dynamic assignment inside `ShellToken` parts (double-quoted,
        # backtick, unquoted prefix, or None-literal leading part).
        res = lex_shell_command('env "GIT_DIR=$HOME/r" git status')
        w_tok = res.commands[0].word_tokens[1]
        dyn_op = extract_token_assignment(w_tok, allow_quoted_name=True)
        self.assertIsNotNone(dyn_op)
        assert dyn_op is not None
        self.assertEqual(dyn_op.name, "GIT_DIR")
        self.assertTrue(dyn_op.is_dynamic)
        self.assertIsNone(dyn_op.value)

        res_bt = lex_shell_command('env "GIT_DIR=`pwd`" git status')
        bt_op = extract_token_assignment(res_bt.commands[0].word_tokens[1],
                                         allow_quoted_name=True)
        self.assertIsNotNone(bt_op)
        assert bt_op is not None
        self.assertEqual(bt_op.name, "GIT_DIR")
        self.assertTrue(bt_op.is_dynamic)

        res_mix = lex_shell_command("env GIT_DIR='a'\"$X\" git status")
        mix_op = extract_token_assignment(res_mix.commands[0].word_tokens[1],
                                          allow_quoted_name=True)
        self.assertIsNotNone(mix_op)
        assert mix_op is not None
        self.assertEqual(mix_op.name, "GIT_DIR")

        # Word starting with a substitution part (`$X=1`) must NOT parse.
        res_bad = lex_shell_command('env "$X=1" git status')
        self.assertIsNone(
            extract_token_assignment(res_bad.commands[0].word_tokens[1],
                                     allow_quoted_name=True))
        # Direct `WordPart` with `literal_value=None` breaks prefix scan cleanly.
        fake_tok = ShellToken(
            kind=TokenKind.WORD,
            raw_text="x",
            start=0,
            end=1,
            has_dynamic_expansion=True,
            parts=(WordPart(QuoteKind.UNQUOTED, "x", None, 0, 1),),
        )
        self.assertIsNone(
            extract_token_assignment(fake_tok, allow_quoted_name=True))
        # Direct substitution-only WordPart also breaks prefix scan.
        sub_tok = ShellToken(
            kind=TokenKind.WORD,
            raw_text="$(x)",
            start=0,
            end=4,
            has_dynamic_expansion=True,
            parts=(WordPart(QuoteKind.SUBSTITUTION, "$(x)", None, 0, 4),),
        )
        self.assertIsNone(
            extract_token_assignment(sub_tok, allow_quoted_name=True))
        # `ShellToken` unquoted assignment extraction via `split_assignment_word`.
        lex_a = lex_shell_command("FOO=bar")
        tok_a = lex_a.commands[0].assignments[0]
        parsed_a = extract_token_assignment(tok_a, allow_quoted_name=False)
        self.assertEqual(
            parsed_a, EnvOp(EnvOpKind.SET, "FOO", "bar", False, "FOO=bar", ""))

        # Public `unwrap_command_prefix` produces `has_dynamic_expansion` head.
        dyn_res = _unwrap_cmd("$CMD arg")
        self.assertIsNotNone(dyn_res.command_head)
        assert dyn_res.command_head is not None
        self.assertTrue(dyn_res.command_head.has_dynamic_expansion)
        self.assertIsNone(dyn_res.command_head.canonical_name)

        # `allow_append=True` works with `allow_quoted_name=True` (`export +=`).
        lex_app = lex_shell_command("export GIT_SSH_COMMAND+='evil'")
        app_op = extract_token_assignment(
            lex_app.commands[0].word_tokens[1],
            allow_quoted_name=True,
            allow_append=True,
        )
        self.assertEqual(
            app_op,
            EnvOp(
                EnvOpKind.APPEND,
                "GIT_SSH_COMMAND",
                "evil",
                False,
                "GIT_SSH_COMMAND+='evil'",
                "",
            ),
        )
        lex_app_dyn = lex_shell_command('export GIT_SSH_COMMAND+="$X"')
        app_dyn_op = extract_token_assignment(
            lex_app_dyn.commands[0].word_tokens[1],
            allow_quoted_name=True,
            allow_append=True,
        )
        self.assertIsNotNone(app_dyn_op)
        assert app_dyn_op is not None
        self.assertEqual(app_dyn_op.kind, EnvOpKind.APPEND)
        self.assertEqual(app_dyn_op.name, "GIT_SSH_COMMAND")
        self.assertTrue(app_dyn_op.is_dynamic)

        # `token_path_text` preserves Windows backslashes cleanly.
        self.assertEqual(
            token_path_text(
                lex_shell_command(r"C:\src\app",
                                  posix=False).commands[0].word_tokens[0],
                posix=False,
            ),
            r"C:\src\app",
        )


class KeywordsAndEnvWrappersTest(unittest.TestCase):
    """Tests keywords, `exec`, `env`, and inline assignment unwrapping."""

    def test_prefix_keywords_and_time(self) -> None:
        r = unwrap_command_prefix(
            ["if", "while", "until", "then", "else", "elif", "do", "!", "git"])
        self.assertEqual(r.canonical_command_name, "git")
        self.assertEqual(
            r.prefix_keywords,
            ("if", "while", "until", "then", "else", "elif", "do", "!"),
        )
        self.assertFalse(r.is_indirect_exec)

        # Quoted keyword is NOT stripped (executed as literal binary name).
        rq = _unwrap_cmd('"if" arg')
        self.assertEqual(rq.canonical_command_name, "if")
        self.assertEqual(rq.prefix_keywords, ())

        # `time` with `-p`, `--`, bare `time`, and dynamic/unknown flag.
        rt = unwrap_command_prefix(["time", "-p", "--", "git", "status"])
        self.assertEqual(rt.canonical_command_name, "git")
        self.assertEqual(rt.prefix_keywords, ("time",))
        self.assertEqual(rt.wrappers[0].flags, ("-p", "--"))

        rt_bare = unwrap_command_prefix(["time"])
        self.assertIsNone(rt_bare.command_head)
        self.assertEqual(rt_bare.prefix_keywords, ("time",))
        self.assertFalse(rt_bare.is_indirect_exec)

        rt_bad = unwrap_command_prefix(["time", "-f", "%e", "git", "status"])
        self.assertTrue(rt_bad.is_indirect_exec)
        self.assertEqual(rt_bad.canonical_command_name, "time")

        lex_dyn = lex_shell_command("time $CMD")
        r_tdyn = unwrap_command_prefix(
            (ShellToken(TokenKind.WORD, "time", 0, 4,
                        "time"), *lex_dyn.commands[0].word_tokens))
        self.assertIsNotNone(r_tdyn.command_head)
        assert r_tdyn.command_head is not None
        self.assertTrue(r_tdyn.command_head.has_dynamic_expansion)

        # Leading assignment with quoted value in raw word_tokens.
        lex_q = lex_shell_command('echo ok')
        self.assertEqual(lex_q.commands[0].unquoted_command_head, "echo")
        r_asn = _unwrap_cmd('GIT_DIR="/tmp/测试_🚀_é" GIT_WORK_TREE=/w git log')
        self.assertEqual(r_asn.canonical_command_name, "git")
        self.assertEqual(len(r_asn.env_ops), 2)
        self.assertEqual(r_asn.env_ops[0].value, "/tmp/测试_🚀_é")

        # Raw inline assignment via `ShellToken` inside `unwrap_command_prefix`.
        r_after_if = unwrap_command_prefix([
            "if",
            "FOO=bar",
            "git",
            "status",
        ])
        self.assertEqual(r_after_if.canonical_command_name, "git")
        self.assertEqual(r_after_if.env_ops[0].name, "FOO")

        r_tok_dyn = _unwrap_cmd("if A+=$X git status")
        self.assertEqual(r_tok_dyn.canonical_command_name, "git")

    def test_exec_wrapper_and_fail_closed_options(self) -> None:
        r = _unwrap_cmd("exec -cl -a mygit git status")
        self.assertTrue(r.is_exec_builtin)
        self.assertTrue(r.clears_env)
        self.assertEqual(r.exec_argv0_override, "mygit")
        self.assertEqual(r.canonical_command_name, "git")
        self.assertFalse(r.is_indirect_exec)

        # Attached `-amygit` form + `--` separator.
        ra = _unwrap_cmd("exec -afake -- git push")
        self.assertEqual(ra.exec_argv0_override, "fake")
        self.assertEqual(ra.canonical_command_name, "git")

        # Standalone `exec` (e.g. `exec >out.log`) is NOT indirect exec.
        r_solo = _unwrap_cmd("exec >out.log")
        self.assertTrue(r_solo.is_exec_builtin)
        self.assertIsNone(r_solo.command_head)
        self.assertFalse(r_solo.is_indirect_exec)

        # Missing `-a` operand or unknown flag fails closed.
        self.assertTrue(_unwrap_cmd("exec -a").is_indirect_exec)
        self.assertTrue(_unwrap_cmd("exec -z git status").is_indirect_exec)
        self.assertTrue(_unwrap_cmd("exec --bad git status").is_indirect_exec)

        # Path-qualified `/tmp/exec` does NOT match shell builtin `exec`.
        r_path = _unwrap_cmd("/tmp/exec git status")
        self.assertEqual(r_path.canonical_command_name, "exec")
        self.assertFalse(r_path.is_exec_builtin)

    def test_env_wrapper_options_and_split_string_fail_closed(self) -> None:
        r = _unwrap_cmd("env -i -0 -v --unset=FOO -u BAR -C /tmp/测试_🚀_é "
                        "--chdir=sub --debug --ignore-environment --null "
                        "GIT_DIR=/r/.git 'GIT_WORK_TREE=/r' git status")
        self.assertFalse(r.is_indirect_exec)
        self.assertTrue(r.clears_env)
        self.assertEqual(r.canonical_command_name, "git")
        self.assertEqual(r.argv, ("git", "status"))
        self.assertEqual(
            [c.path for c in r.chdir_ops],
            ["/tmp/测试_🚀_é", "sub"],
        )
        unset_names = [o.name for o in r.env_ops if o.kind == EnvOpKind.UNSET]
        self.assertEqual(unset_names, ["FOO", "BAR"])
        set_names = [o.name for o in r.env_ops if o.kind == EnvOpKind.SET]
        self.assertEqual(set_names, ["GIT_DIR", "GIT_WORK_TREE"])

        # Bare `-` shorthand clears environment.
        rdash = _unwrap_cmd("env - FOO=1 git status")
        self.assertTrue(rdash.clears_env)
        self.assertEqual(rdash.canonical_command_name, "git")

        # Separate `--unset VAL`, `--chdir VAL`, bundled `-iC/d`, `-uFOO`, `--`.
        rb = _unwrap_cmd(
            "env --unset FOO --chdir /opt -uBAR -iC/sub -- git log")
        self.assertEqual(rb.canonical_command_name, "git")
        self.assertEqual([c.path for c in rb.chdir_ops], ["/opt", "/sub"])

        # Bare `env` alone prints env (not indirect exec).
        r_bare = _unwrap_cmd("env -0")
        self.assertFalse(r_bare.is_indirect_exec)
        self.assertEqual(r_bare.canonical_command_name, "env")

        # `env -S` / `--split-string` ALWAYS flags `is_indirect_exec = True`!
        for bad_env in (
                "env -S 'git push'",
                "env -iS 'git push'",
                "env --split-string 'git push'",
                "env --split-string='git push'",
                "env -S'git push'",
                "/usr/bin/env -S 'git push'",
        ):
            res = _unwrap_cmd(bad_env)
            self.assertTrue(res.is_indirect_exec, msg=bad_env)

        # Missing operands & unknown options fail closed.
        for bad_env in (
                "env -u",
                "env --unset",
                "env -C",
                "env --chdir",
                "env -z git status",
                "env --bogus git status",
                "env --bogus=1 git status",
                "env FOO=1 -S git",
        ):
            res = _unwrap_cmd(bad_env)
            self.assertTrue(res.is_indirect_exec, msg=bad_env)

        # Empty / dynamic `-u` and `-C` taint `env_is_tainted` / `cwd_is_tainted`.
        ru_dyn = _unwrap_cmd('env -u "$VAR" git status')
        self.assertTrue(ru_dyn.env_is_tainted)
        self.assertTrue(ru_dyn.had_dynamic_operand)
        self.assertEqual(ru_dyn.canonical_command_name, "git")

        rc_dyn = _unwrap_cmd('env -C "$DIR" git status')
        self.assertTrue(rc_dyn.cwd_is_tainted)
        self.assertEqual(rc_dyn.chdir_ops[0],
                         ChdirOp(None, True, True, "env", '"$DIR"'))

        ru_empty = _unwrap_cmd("env --unset= --chdir= git status")
        self.assertTrue(ru_empty.env_is_tainted)
        self.assertTrue(ru_empty.cwd_is_tainted)

        # Dynamic operand before command in `env` fails closed.
        rdyn = _unwrap_cmd('env "$PAIR" git status')
        self.assertTrue(rdyn.is_indirect_exec)
        self.assertTrue(rdyn.had_dynamic_operand)


class SudoAndProcessWrappersTest(unittest.TestCase):
    """Tests `sudo`, `timeout`, `nice`, `nohup`, `stdbuf`, `setsid`, `ionice`,
    `taskset`, `chrt`, `command`, `builtin`, and Python launchers.
    """

    def test_sudo_options_and_tainting(self) -> None:
        # Plain `sudo` records `wrapped_by_sudo` without extra taint.
        r0 = _unwrap_cmd("sudo git status")
        self.assertTrue(r0.wrapped_by_sudo)
        self.assertFalse(r0.env_is_tainted)
        self.assertFalse(r0.cwd_is_tainted)
        self.assertEqual(r0.canonical_command_name, "git")

        # All safe 1-arg bool flags & 2-arg option flags (no `-s`/`-i` shell).
        r1 = _unwrap_cmd(
            "sudo -A -b -E -H -k -K -n -P -S --preserve-env=HOME,PATH "
            "-g wheel -C 3 -T 60 -h myhost -p 'pw:' -- git push")
        self.assertTrue(r1.wrapped_by_sudo)
        self.assertFalse(r1.is_indirect_exec)
        self.assertEqual(r1.canonical_command_name, "git")

        # `sudo -s`/`--shell` and `-i`/`--login` with operands pass to `$SHELL -c`.
        for shell_sudo in (
                "sudo -s 'git push origin HEAD:refs/for/main'",
                "sudo --shell 'git push origin HEAD:refs/for/main'",
                "sudo -i 'git push origin HEAD:refs/for/main'",
                "sudo --login git status",
        ):
            rs = _unwrap_cmd(shell_sudo)
            self.assertTrue(rs.wrapped_by_sudo, msg=shell_sudo)
            self.assertTrue(rs.env_is_tainted, msg=shell_sudo)
            self.assertTrue(rs.is_indirect_exec, msg=shell_sudo)

        # Post-assignment option token after `sudo VAR=val` fails closed.
        r_post_opt = _unwrap_cmd("sudo GIT_DIR=/r -n git push")
        self.assertTrue(r_post_opt.wrapped_by_sudo)
        self.assertTrue(r_post_opt.is_indirect_exec)

        # `-u` taints env (both separate, attached, and `--user=`).
        ru = _unwrap_cmd("sudo -nu bob git status")
        self.assertTrue(ru.wrapped_by_sudo)
        self.assertTrue(ru.env_is_tainted)
        self.assertFalse(ru.cwd_is_tainted)
        self.assertEqual(ru.sudo_user, "bob")

        ru_att = _unwrap_cmd("sudo -ualice git status")
        self.assertEqual(ru_att.sudo_user, "alice")
        self.assertTrue(ru_att.env_is_tainted)

        ru_long = _unwrap_cmd("sudo --user=carol --group admin GIT_DIR=/r git")
        self.assertEqual(ru_long.sudo_user, "carol")
        self.assertEqual(ru_long.canonical_command_name, "git")
        self.assertEqual(ru_long.env_ops[0].name, "GIT_DIR")

        # `-i` taints BOTH env and cwd.
        ri = _unwrap_cmd("sudo -i git status")
        self.assertTrue(ri.env_is_tainted)
        self.assertTrue(ri.cwd_is_tainted)

        # `-D` taints cwd and adds `ChdirOp`.
        rd = _unwrap_cmd("sudo -D /var/repo git status")
        self.assertTrue(rd.cwd_is_tainted)
        self.assertFalse(rd.env_is_tainted)
        self.assertEqual(rd.chdir_ops[0].path, "/var/repo")
        self.assertTrue(rd.chdir_ops[0].taints_cwd)

        # `-R` taints BOTH env and cwd.
        rr = _unwrap_cmd("sudo -R /chroot git status")
        self.assertTrue(rr.env_is_tainted)
        self.assertTrue(rr.cwd_is_tainted)

        # Long `--login` / `--chdir`.
        r_long = _unwrap_cmd("sudo --login --chdir /sub --non-interactive git")
        self.assertTrue(r_long.env_is_tainted)
        self.assertTrue(r_long.cwd_is_tainted)

        # `sudo -k` standalone clears credentials without running a command.
        rk = _unwrap_cmd("sudo -k")
        self.assertTrue(rk.wrapped_by_sudo)
        self.assertFalse(rk.is_indirect_exec)

        # `sudo` missing command / operand / unknown option / dynamic operand.
        for bad_sudo in (
                "sudo",
                "sudo -i",
                "sudo -s",
                "sudo -k -i",
                "sudo -u",
                "sudo --user",
                "sudo -h",
                "sudo -z git status",
                "sudo --bogus git status",
                "sudo --bogus=1 git status",
                'sudo "$X" git status',
                "sudo -n",
        ):
            res = _unwrap_cmd(bad_sudo)
            self.assertTrue(res.wrapped_by_sudo, msg=bad_sudo)
            self.assertTrue(res.is_indirect_exec, msg=bad_sudo)

    def test_timeout_nice_nohup_wrappers(self) -> None:
        r_to = _unwrap_cmd(
            "timeout -k 5s -s TERM --foreground --preserve-status -v 30s "
            "git status")
        self.assertEqual(r_to.canonical_command_name, "git")
        self.assertFalse(r_to.is_indirect_exec)
        self.assertEqual(r_to.wrappers[0].operand_tokens, ("30s",))

        r_to_dyn = _unwrap_cmd('timeout --kill-after=2 -- "$DUR" git push')
        self.assertEqual(r_to_dyn.canonical_command_name, "git")
        self.assertTrue(r_to_dyn.had_dynamic_operand)
        self.assertFalse(r_to_dyn.is_indirect_exec)

        for bad in ("timeout", "timeout 10", "timeout -k", "timeout -z 5 git"):
            with self.subTest(bad=bad):
                self.assertTrue(_unwrap_cmd(bad).is_indirect_exec)

        r_nice = _unwrap_cmd("nice -10 git status")
        self.assertEqual(r_nice.canonical_command_name, "git")
        self.assertEqual(
            _unwrap_cmd("nice -n -5 git status").argv, ("git", "status"))
        self.assertEqual(_unwrap_cmd("nice --adjustment=5 git").argv, ("git",))
        self.assertFalse(_unwrap_cmd("nice").is_indirect_exec)
        self.assertTrue(_unwrap_cmd("nice -n").is_indirect_exec)
        self.assertTrue(_unwrap_cmd("nice -z git").is_indirect_exec)

        self.assertEqual(
            _unwrap_cmd("nohup -- git status").argv, ("git", "status"))
        self.assertTrue(_unwrap_cmd("nohup").is_indirect_exec)
        self.assertTrue(_unwrap_cmd("nohup -x git").is_indirect_exec)

    def test_stdbuf_setsid_ionice_taskset_chrt_wrappers(self) -> None:
        r_sb = _unwrap_cmd("stdbuf -i0 -oL --error=0 git log")
        self.assertEqual(r_sb.canonical_command_name, "git")
        self.assertTrue(_unwrap_cmd("stdbuf -o").is_indirect_exec)
        self.assertTrue(_unwrap_cmd("stdbuf -oL").is_indirect_exec)

        r_ss = _unwrap_cmd("setsid -cfw -- git status")
        self.assertEqual(r_ss.canonical_command_name, "git")
        self.assertTrue(_unwrap_cmd("setsid").is_indirect_exec)

        r_io = _unwrap_cmd("ionice -t -c 3 -n 7 git status")
        self.assertEqual(r_io.canonical_command_name, "git")
        self.assertFalse(_unwrap_cmd("ionice -p 1234").is_indirect_exec)
        self.assertFalse(_unwrap_cmd("ionice -p1234").is_indirect_exec)
        self.assertFalse(_unwrap_cmd("ionice --pid=1234").is_indirect_exec)
        self.assertFalse(_unwrap_cmd("ionice --pid 1234").is_indirect_exec)
        self.assertTrue(_unwrap_cmd("ionice -p").is_indirect_exec)
        self.assertTrue(_unwrap_cmd("ionice -p 1 -z").is_indirect_exec)
        self.assertTrue(_unwrap_cmd("taskset -p -- 1 -z").is_indirect_exec)

        r_ts = _unwrap_cmd("taskset -a -c 0-3 git status")
        self.assertEqual(r_ts.canonical_command_name, "git")
        self.assertFalse(_unwrap_cmd("taskset -p 1234").is_indirect_exec)
        self.assertTrue(_unwrap_cmd("taskset -p").is_indirect_exec)
        self.assertTrue(_unwrap_cmd("taskset 0x1").is_indirect_exec)

        r_ch = _unwrap_cmd("chrt -f -v -T 1000 50 git status")
        self.assertEqual(r_ch.canonical_command_name, "git")
        r_ch_m = _unwrap_cmd("chrt -m")
        self.assertTrue(r_ch_m.is_lookup_query)
        self.assertFalse(r_ch_m.is_indirect_exec)
        r_ch_ml = _unwrap_cmd("chrt --max")
        self.assertTrue(r_ch_ml.is_lookup_query)
        self.assertTrue(_unwrap_cmd("chrt -m extra").is_indirect_exec)
        self.assertFalse(_unwrap_cmd("chrt --pid 42").is_indirect_exec)
        self.assertTrue(_unwrap_cmd("chrt -p").is_indirect_exec)

    def test_qa_regressions_dynamic_wrapper_opts_time_and_batch_exts(
            self) -> None:
        # #4: Dynamic pre-`--` tokens on positional-operand wrappers fail closed.
        for dyn_cmd in (
                'timeout "$OPT" 30 git push origin HEAD:refs/for/main',
                'taskset "$OPT" 0x1 git push',
                'chrt "$OPT" 0 git push',
        ):
            with self.subTest(dyn_cmd=dyn_cmd):
                r = _unwrap_cmd(dyn_cmd)
                self.assertTrue(r.is_indirect_exec)
                self.assertTrue(r.had_dynamic_operand)

        # #7: Lexed `time` prefix keywords (`--`, `-p --`, invalid `-f`) and
        # quoted/external `\time` / `/usr/bin/time`.
        for ok_time in (
                "time -- git push",
                "time -p -- git push",
                "\\time git push",
                "\\time -p -- git push",
                "/usr/bin/time -f %e -o /tmp/t git push",
                "/usr/bin/time -q -v -a --format=%e git push",
        ):
            with self.subTest(ok_time=ok_time):
                r = _unwrap_cmd(ok_time)
                self.assertFalse(r.is_indirect_exec)
                self.assertEqual(r.canonical_command_name, "git")
        for bad_time in (
                "time -f %e git push",
                "time -z git push",
                "/usr/bin/time -z git push",
                "/usr/bin/time -f",
        ):
            with self.subTest(bad_time=bad_time):
                self.assertTrue(_unwrap_cmd(bad_time).is_indirect_exec)

        # #20: Windows `.cmd`/`.bat` suffix normalization alongside `.exe`.
        for raw, expected in (
            ("git.cmd", "git"),
            ("repo.CMD", "repo"),
            ("repo.bat", "repo"),
            (r"C:\tools\emu-dev-cli.BAT", "emu-dev-cli"),
            ("git.exe", "git"),
        ):
            with self.subTest(raw=raw):
                base, _ = normalize_executable_name(raw, posix=False)
                self.assertEqual(base.lower(), expected)

        # #13: Auto-derived `short_*_chars` stay synced with `*_flags`.
        env_spec = WRAPPER_OPTION_SPECS["env"]
        self.assertIn("u", env_spec.short_value_chars)
        self.assertIn("i", env_spec.short_bool_chars)
        self.assertIn("S", env_spec.indirect_exec_short_chars)
        self.assertIn("u", SUDO_WRAPPER_SPEC.short_value_chars)
        self.assertIn("s", SUDO_WRAPPER_SPEC.short_bool_chars)
        self.assertEqual(COMMAND_BUILTIN_SPEC.short_bool_chars,
                         frozenset({"p", "v", "V"}))

        # UTF-8 directory / operand safety.
        r_utf8 = _unwrap_cmd("env -C /tmp/测试_🚀_é GIT_DIR=测试_🚀_é/.git git")
        self.assertEqual(r_utf8.canonical_command_name, "git")
        self.assertEqual(r_utf8.chdir_ops[0].path, "/tmp/测试_🚀_é")
        self.assertFalse(r_utf8.is_indirect_exec)

    def test_command_and_builtin_wrappers(self) -> None:
        r = _unwrap_cmd("command -p -- git status")
        self.assertEqual(r.canonical_command_name, "git")
        self.assertFalse(r.is_lookup_query)
        self.assertFalse(r.is_indirect_exec)

        # `command -v` / `-V` / `-pv` MUST NOT unwrap!
        for q in (
                "command -v git push",
                "command -V git",
                "command -pv git",
                "command -pV repo",
                "command -p -v eval",
        ):
            rq = _unwrap_cmd(q)
            self.assertTrue(rq.is_lookup_query, msg=q)
            self.assertEqual(rq.canonical_command_name, "command", msg=q)
            self.assertFalse(rq.is_indirect_exec, msg=q)

        # Bare `command`, dynamic arg, path-qualified, and invalid flags.
        self.assertFalse(_unwrap_cmd("command").is_indirect_exec)
        self.assertTrue(_unwrap_cmd("command -z git").is_indirect_exec)
        self.assertTrue(_unwrap_cmd("command --bad git").is_indirect_exec)
        r_dyn = _unwrap_cmd('command "$TOOL" status')
        self.assertIsNotNone(r_dyn.command_head)
        assert r_dyn.command_head is not None
        self.assertTrue(r_dyn.command_head.has_dynamic_expansion)
        self.assertTrue(r_dyn.is_indirect_exec)
        self.assertTrue(r_dyn.had_dynamic_operand)
        self.assertEqual(
            _unwrap_cmd("/bin/command git").canonical_command_name, "command")

        # `builtin`
        self.assertEqual(
            _unwrap_cmd("builtin -- cd /tmp").canonical_command_name, "cd")
        self.assertFalse(_unwrap_cmd("builtin").is_indirect_exec)
        self.assertTrue(_unwrap_cmd("builtin -z cd").is_indirect_exec)

    def test_python_script_launchers_and_windows_review_swarm_parity(
            self) -> None:
        # Exact cases from `tests/review_swarm_test.py:327-328` (both POSIX and
        # Windows modes!).
        for posix_mode in (True, False):
            r_repo = _unwrap_cmd(
                r'py -3 C:\tools\repo upload --cbr -y "/tmp/r"',
                posix=posix_mode,
            )
            self.assertEqual(r_repo.canonical_command_name, "repo")
            self.assertTrue(r_repo.launched_via_python)
            self.assertEqual(r_repo.python_launcher, "py")
            self.assertEqual(r_repo.python_script_path, r"C:\tools\repo")
            self.assertEqual(r_repo.argv,
                             ("repo", "upload", "--cbr", "-y", "/tmp/r"))
            self.assertFalse(r_repo.is_indirect_exec)

            r_cli = _unwrap_cmd(
                r'python C:\src\__main__.py gerrit upload --repo "/tmp/r"',
                posix=posix_mode,
            )
            self.assertEqual(r_cli.canonical_command_name, "emu-dev-cli")
            self.assertTrue(r_cli.launched_via_python)
            self.assertEqual(r_cli.python_launcher, "python")
            self.assertEqual(r_cli.python_script_path, r"C:\src\__main__.py")
            self.assertEqual(
                r_cli.argv,
                ("emu-dev-cli", "gerrit", "upload", "--repo", "/tmp/r"),
            )
            self.assertFalse(r_cli.is_indirect_exec)

        # Windows `.exe` basename and benign flags `-B`/`-u`/`-E`/`-s`/`-I`.
        r_exe = _unwrap_cmd(
            r'"C:\Python312\python3.exe" -BuEsI /opt/emu-dev-cli gerrit upload')
        self.assertEqual(r_exe.canonical_command_name, "emu-dev-cli")
        self.assertTrue(r_exe.launched_via_python)

        r_py3 = _unwrap_cmd(
            "python3.11 -B -u -E -s -I /usr/local/bin/repo.py sync")
        self.assertEqual(r_py3.canonical_command_name, "repo")
        self.assertEqual(r_py3.argv, ("repo", "sync"))

        # Query flags and unrelated scripts stay un-unwrapped & safe.
        for safe_py in (
                "python3",
                "python3 --version",
                "python3 -V",
                "python3 --help",
                "python3 -h",
                "python3 -B tools/other.py arg",
        ):
            r = _unwrap_cmd(safe_py)
            self.assertFalse(r.launched_via_python, msg=safe_py)
            self.assertFalse(r.is_indirect_exec, msg=safe_py)

        # Dynamic flags/script fail closed as `is_indirect_exec = True` (#4).
        r_pdyn = _unwrap_cmd('python3 "$SCRIPT" upload')
        self.assertTrue(r_pdyn.had_dynamic_operand)
        self.assertTrue(r_pdyn.is_indirect_exec)
        self.assertFalse(r_pdyn.launched_via_python)
        r_pdyn2 = _unwrap_cmd('python3 -B "$SCRIPT"')
        self.assertTrue(r_pdyn2.had_dynamic_operand)
        self.assertTrue(r_pdyn2.is_indirect_exec)

        # `-c`, `-m`, `-` stdin, and unknown flags fail closed!
        for bad_py in (
                "python3 -c 'import os'",
                "py -3 -c 'print(1)'",
                "python3 -Bc 'x'",
                "python3 -m http.server",
                "py.exe -m pip list",
                "python3 -",
                "python3 -W ignore repo",
                "python3 --unknown repo",
                "python3 -z repo",
        ):
            rb = _unwrap_cmd(bad_py)
            self.assertTrue(rb.is_indirect_exec, msg=bad_py)

    def test_max_wrapper_chain_depth_overflow_fails_closed(self) -> None:
        # Keyword chain limit.
        r_kw = unwrap_command_prefix(["if", "if", "git"], max_steps=1)
        self.assertTrue(r_kw.is_indirect_exec)
        # `command` chain limit.
        r_cmd = unwrap_command_prefix(["if", "command", "git"], max_steps=1)
        self.assertTrue(r_cmd.is_indirect_exec)
        # `sudo` chain limit.
        r_sudo = unwrap_command_prefix(["if", "sudo", "git"], max_steps=1)
        self.assertTrue(r_sudo.is_indirect_exec)
        # `env` / option wrapper chain limit.
        r_env = unwrap_command_prefix(["if", "env", "git"], max_steps=1)
        self.assertTrue(r_env.is_indirect_exec)

        # Chained full gauntlet.
        r_full = _unwrap_cmd(
            "env -i GIT_DIR=/r sudo -u bob timeout 30 nice -n 5 nohup "
            "stdbuf -oL setsid -w ionice -c 3 taskset -c 0 chrt -o 0 "
            "command -p exec -c python3 -B /tools/repo upload")
        self.assertEqual(r_full.canonical_command_name, "repo")
        self.assertEqual(r_full.argv, ("repo", "upload"))
        self.assertTrue(r_full.wrapped_by_sudo)
        self.assertEqual(r_full.sudo_user, "bob")
        self.assertTrue(r_full.launched_via_python)
        self.assertFalse(r_full.is_indirect_exec)

    def test_review_regressions_prefix_gating_dynamic_opts_chrt_and_double_quote(
            self) -> None:
        # #1: Prefix keywords and bare shell assignments stop after a wrapper.
        for time_cmd in (
                "env time -f %e git push",
                "sudo time -f %e git push",
                "command time -f %e git push",
                "time env time -f %e git push",
        ):
            with self.subTest(time_cmd=time_cmd):
                r = _unwrap_cmd(time_cmd)
                self.assertFalse(r.is_indirect_exec)
                self.assertEqual(r.canonical_command_name, "git")
                self.assertEqual(r.argv, ("git", "push"))

        r_exec_asn = _unwrap_cmd("exec FOO=1 git push")
        self.assertEqual(r_exec_asn.canonical_command_name, "foo=1")
        self.assertEqual(r_exec_asn.env_ops, ())
        self.assertEqual(r_exec_asn.argv, ("FOO=1", "git", "push"))

        r_to_asn = _unwrap_cmd("timeout 10 FOO=1 git push")
        self.assertEqual(r_to_asn.canonical_command_name, "foo=1")
        self.assertEqual(r_to_asn.env_ops, ())
        self.assertEqual(r_to_asn.argv, ("FOO=1", "git", "push"))

        for env_if in ("env if git push", "env -- if git push"):
            with self.subTest(env_if=env_if):
                r = _unwrap_cmd(env_if)
                self.assertEqual(r.canonical_command_name, "if")
                self.assertEqual(r.prefix_keywords, ())
                self.assertEqual(r.argv, ("if", "git", "push"))

        # #2: Dynamic pre-`--` tokens fail closed on 0-positional wrappers.
        for dyn_wrap in (
                'exec -a"$ARG0" git push',
                'exec "$OPT" fake git push',
                'nice -n"$ADJ" git push',
                'stdbuf -o"$MODE" git push',
                'nohup "$CMD" arg',
                'setsid "$CMD" arg',
                'ionice "$CMD" arg',
                '/usr/bin/time -f"$FMT" git push',
        ):
            with self.subTest(dyn_wrap=dyn_wrap):
                r = _unwrap_cmd(dyn_wrap)
                self.assertTrue(r.is_indirect_exec)
                self.assertTrue(r.had_dynamic_operand)

        r_cmd_dyn = _unwrap_cmd('command -p "$TOOL" status')
        self.assertTrue(r_cmd_dyn.is_indirect_exec)
        self.assertTrue(r_cmd_dyn.had_dynamic_operand)
        self.assertIsNotNone(r_cmd_dyn.command_head)
        assert r_cmd_dyn.command_head is not None
        self.assertTrue(r_cmd_dyn.command_head.has_dynamic_expansion)

        r_cmd_lookup = _unwrap_cmd('command -v "$TOOL"')
        self.assertTrue(r_cmd_lookup.is_lookup_query)
        self.assertFalse(r_cmd_lookup.is_indirect_exec)

        for dd_dyn in ('exec -- "$CMD" arg', 'command -- "$TOOL" status'):
            with self.subTest(dd_dyn=dd_dyn):
                r = _unwrap_cmd(dd_dyn)
                self.assertFalse(r.is_indirect_exec)
                self.assertIsNotNone(r.command_head)
                assert r.command_head is not None
                self.assertTrue(r.command_head.has_dynamic_expansion)

        # #4: `chrt` optional `<priority>` for non-RT policies (`-o/-b/-i/-d`).
        for chrt_ok, want_cmd, want_argv, want_ops in (
            ("chrt -o git push", "git", ("git", "push"), ()),
            ("chrt --other git push", "git", ("git", "push"), ()),
            ("chrt -b repo upload", "repo", ("repo", "upload"), ()),
            ("chrt --batch repo upload", "repo", ("repo", "upload"), ()),
            ("chrt -i git push", "git", ("git", "push"), ()),
            ("chrt --idle git push", "git", ("git", "push"), ()),
            ("chrt -d -T 100000 -P 200000 -D 300000 git push", "git",
             ("git", "push"), ()),
            ("chrt --deadline git push", "git", ("git", "push"), ()),
            ("chrt -o -- git push", "git", ("git", "push"), ()),
            ("chrt -ov git push", "git", ("git", "push"), ()),
            ("chrt -o 0 git push", "git", ("git", "push"), ("0",)),
            ("chrt -o -f 50 git push", "git", ("git", "push"), ("50",)),
            ("chrt -f -o git push", "git", ("git", "push"), ()),
        ):
            with self.subTest(chrt_ok=chrt_ok):
                r = _unwrap_cmd(chrt_ok)
                self.assertFalse(r.is_indirect_exec)
                self.assertEqual(r.canonical_command_name, want_cmd)
                self.assertEqual(r.argv, want_argv)
                self.assertEqual(r.wrappers[0].operand_tokens, want_ops)

        r_chrt_dyn = _unwrap_cmd('chrt -o "$PRIO" git push')
        self.assertTrue(r_chrt_dyn.is_indirect_exec)
        self.assertTrue(r_chrt_dyn.had_dynamic_operand)
        self.assertTrue(_unwrap_cmd("chrt -o").is_indirect_exec)
        self.assertTrue(_unwrap_cmd("chrt -o 0").is_indirect_exec)

        # #5: Mixed dynamic token starting with static `QuoteKind.DOUBLE`.
        r_dq = _unwrap_cmd('env "GIT_DIR"="$X" git status')
        self.assertFalse(r_dq.is_indirect_exec)
        self.assertEqual(r_dq.canonical_command_name, "git")
        self.assertEqual(
            r_dq.env_ops,
            (EnvOp(EnvOpKind.SET, "GIT_DIR", None, True, '"GIT_DIR"="$X"',
                   "env"),),
        )

        lex_exp = lex_shell_command('export "GIT_DIR"="$X"')
        exp_op = extract_token_assignment(
            lex_exp.commands[0].word_tokens[1],
            allow_quoted_name=True,
            allow_append=True,
        )
        self.assertEqual(
            exp_op,
            EnvOp(EnvOpKind.SET, "GIT_DIR", None, True, '"GIT_DIR"="$X"', ""),
        )

        lex_exp_app = lex_shell_command('export "GIT_DIR"+="$X"')
        exp_app_op = extract_token_assignment(
            lex_exp_app.commands[0].word_tokens[1],
            allow_quoted_name=True,
            allow_append=True,
        )
        self.assertEqual(
            exp_app_op,
            EnvOp(EnvOpKind.APPEND, "GIT_DIR", None, True, '"GIT_DIR"+="$X"',
                  ""),
        )

        r_dq_mid = _unwrap_cmd('env GIT_DIR="abc""$X" git status')
        self.assertFalse(r_dq_mid.is_indirect_exec)
        self.assertEqual(r_dq_mid.canonical_command_name, "git")
        self.assertEqual(r_dq_mid.env_ops[0].name, "GIT_DIR")
        self.assertTrue(r_dq_mid.env_ops[0].is_dynamic)


if __name__ == "__main__":
    unittest.main()
