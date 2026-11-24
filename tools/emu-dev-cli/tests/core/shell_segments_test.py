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
"""Comprehensive tests for `core.shell_segments` (`:emu_core`, zero-I/O).

Includes frame-scoped `cwd`/`env` tracking, `GIT_CONFIG_*` triple analysis,
post-order recursive extraction across substitutions / heredocs / `sh -c` /
stdin shell scripts, indirect-exec classifiers, `MAX_SUBSTITUTION_DEPTH = 8`,
non-ASCII UTF-8 fixtures, and a deterministic `random.Random(0x5EED58E1)`
1,500-case property & `shlex.split` differential sweep.
"""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from pathlib import PurePosixPath
import random
import re
import shlex
from types import MappingProxyType
import unittest

from core.shell_lexer import (
    CommandHeaderKind,
    lex_shell_command,
)
from core.shell_segments import (
    MAX_SUBSTITUTION_DEPTH,
    ScannedShellSegment,
    SegmentOrigin,
    ShellSegmentScan,
    find_command_segment,
    is_git_env_var,
    is_stdin_fd,
    is_tracked_env_var,
    iter_command_segments,
    iter_normalized_shell_segments,
    scan_normalized_shell_segments,
)

_UTF8_DIR = "测试_🚀_é"
_FUZZ_SEED = 0x5EED58E1
_FUZZ_CASES = 1500


def _scan(
    command: str,
    cwd: str = "/ws",
    **kwargs,
) -> list[ScannedShellSegment]:
    return list(
        iter_normalized_shell_segments(command, initial_cwd=cwd, **kwargs))


def _assert_segment_invariants(
    tc: unittest.TestCase,
    source: str,
    segs: list[ScannedShellSegment],
) -> None:
    """Checks deep immutability, index monotonicity, and slice invariants."""
    for expected_idx, seg in enumerate(segs):
        tc.assertEqual(seg.index, expected_idx)
        tc.assertIsInstance(seg.env_overrides, MappingProxyType)
        tc.assertIsInstance(seg.argv, tuple)
        tc.assertIsInstance(seg.raw_words, tuple)
        tc.assertIsInstance(seg.wrappers, tuple)
        tc.assertIsInstance(seg.dynamic_env_vars, frozenset)
        tc.assertIsInstance(seg.indirect_exec_reasons, tuple)
        tc.assertEqual(seg.cwd, seg.command_cwd)
        tc.assertGreaterEqual(seg.depth, 0)
        if seg.depth == 0 and seg.origin == SegmentOrigin.TOP_LEVEL:
            tc.assertEqual(source[seg.start:seg.end], seg.raw_text)


class LegacyCompatibilityAndTypesTest(unittest.TestCase):
    """Tests drop-in legacy exports, deep freezing, and arg validation."""

    def test_iter_command_segments_and_find_command_segment(self) -> None:
        self.assertEqual(list(iter_command_segments("")), [])
        self.assertEqual(list(iter_command_segments("   \t\n  # only comment")),
                         [])

        cmd = ('cd /src && bazel test //a:b | tee log; '
               'echo "x; y" \'p | q\' \\; done')
        segs = list(iter_command_segments(cmd, posix=True))
        for start, text in segs:
            self.assertEqual(cmd[start:start + len(text)], text)
        self.assertEqual(
            [t for _, t in segs],
            [
                "cd /src",
                "bazel test //a:b",
                "tee log",
                'echo "x; y" \'p | q\' \\; done',
            ],
        )

        win = 'cd "C:\\src\\" && git commit -m x'
        self.assertEqual(
            [t for _, t in iter_command_segments(win, posix=False)],
            ['cd "C:\\src\\"', "git commit -m x"],
        )

        # Heredoc and comments.
        hd = (f"cat > notes_{_UTF8_DIR}.txt <<'EOF'\n"
              "Don't forget; bazel test //x:y\nEOF\ngit commit -m wip")
        self.assertEqual(
            [t for _, t in iter_command_segments(hd, posix=True)],
            [f"cat > notes_{_UTF8_DIR}.txt <<'EOF'", "git commit -m wip"],
        )

        pat = re.compile(r"^bazel\s+test\b")
        hit = find_command_segment(cmd, pat, posix=True)
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertEqual(hit[1], "bazel test //a:b")
        self.assertEqual(cmd[hit[0]:hit[0] + len(hit[1])], hit[1])
        self.assertIsNone(find_command_segment("echo hi", pat, posix=True))

    def test_input_validation_and_deep_freezing(self) -> None:
        with self.assertRaises(TypeError):
            list(iter_normalized_shell_segments(123))  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            list(iter_normalized_shell_segments("echo", max_depth=True))
        with self.assertRaises(TypeError):
            list(iter_normalized_shell_segments(
                "echo", max_depth="2"))  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            list(iter_normalized_shell_segments("echo", max_depth=-1))

        self.assertEqual(_scan(""), [])
        seg_empty = ScannedShellSegment(
            raw_text="git",
            start=0,
            end=3,
            env_overrides=None,  # type: ignore[arg-type]
        )
        self.assertEqual(dict(seg_empty.env_overrides), {})
        seg = ScannedShellSegment(
            raw_text="git status",
            start=0,
            end=10,
            origin="top_level",  # type: ignore[arg-type]
            header_kind="",  # type: ignore[arg-type]
            env_overrides={"GIT_DIR": "/r"},
            argv=["git", "status"],  # type: ignore[arg-type]
            dynamic_env_vars={"GIT_WORK_TREE"},
        )
        self.assertEqual(seg.origin, SegmentOrigin.TOP_LEVEL)
        self.assertEqual(seg.header_kind, CommandHeaderKind.NONE)
        self.assertIsInstance(seg.env_overrides, MappingProxyType)
        with self.assertRaises(TypeError):
            seg.env_overrides["X"] = "1"  # type: ignore[index]
        with self.assertRaises(FrozenInstanceError):
            seg.executable = "other"  # type: ignore[misc]
        self.assertEqual(seg.cwd, ".")

        self.assertTrue(is_tracked_env_var("GIT_DIR"))
        self.assertTrue(is_tracked_env_var("git_config_key_0"))
        self.assertTrue(is_tracked_env_var("AEMU_SKIP_REVIEW_SWARM"))
        self.assertTrue(is_tracked_env_var("AEMU_ALLOW_REVIEW_FINDINGS"))
        self.assertTrue(is_tracked_env_var("AEMU_STAGE0_ONLY_MAX_CODE_LINES"))
        self.assertFalse(is_tracked_env_var("HOME"))
        self.assertTrue(is_git_env_var("GIT_SSH_COMMAND"))
        self.assertTrue(is_git_env_var("GIT_DIR"))
        self.assertTrue(is_git_env_var("GIT_CONFIG_VALUE_0"))
        self.assertFalse(is_git_env_var("AEMU_SKIP_REVIEW_SWARM"))

        self.assertEqual(
            _scan("git status", cwd=PurePosixPath("/repo"))[0].command_cwd,
            "/repo",
        )


class FrameScopeCwdAndEnvTest(unittest.TestCase):
    """Tests `cwd_stack` frames, `cd`/`pushd`/`popd`, and env tracking."""

    def test_subshell_brace_and_function_frame_isolation(self) -> None:
        # Subshell isolates `cd` and `export`.
        segs = _scan(
            f"cd /{_UTF8_DIR} && (cd /sub && export GIT_DIR=/sub/.git && "
            "git status) && git log",
            cwd="/start",
        )
        by_exe = [
            (s.executable, s.command_cwd, dict(s.env_overrides)) for s in segs
        ]
        self.assertEqual(by_exe, [
            ("cd", "/start", {}),
            ("cd", f"/{_UTF8_DIR}", {}),
            ("export", "/sub", {}),
            ("git", "/sub", {
                "GIT_DIR": "/sub/.git"
            }),
            ("git", f"/{_UTF8_DIR}", {}),
        ])

        # Brace group `{ ... }` shares the enclosing frame!
        brace_segs = _scan(
            "{ cd /brace && export GIT_DIR=/b/.git; } && git status",
            cwd="/start",
        )
        self.assertEqual(brace_segs[-1].command_cwd, "/brace")
        self.assertEqual(dict(brace_segs[-1].env_overrides),
                         {"GIT_DIR": "/b/.git"})

        # Function definition body isolates its own `cd`/`export`.
        fn_segs = _scan(
            "f() { cd /fn && export GIT_DIR=/f/.git && git status; }; git log",
            cwd="/start",
        )
        self.assertEqual(fn_segs[2].command_cwd, "/fn")
        self.assertEqual(dict(fn_segs[2].env_overrides), {"GIT_DIR": "/f/.git"})
        self.assertEqual(fn_segs[3].command_cwd, "/start")
        self.assertEqual(dict(fn_segs[3].env_overrides), {})

        # Unbalanced closing syntax never underflows root frame stack.
        unbal = _scan("); echo ok", cwd="/ws")
        self.assertEqual(unbal[-1].command_cwd, "/ws")

        # Pipelines run stages in subshells (do not leak `cd` to next cmd).
        pipe_segs = _scan("cd /tmp | git status; git log", cwd="/ws")
        self.assertEqual(pipe_segs[1].command_cwd, "/ws")
        self.assertEqual(pipe_segs[2].command_cwd, "/ws")

        # `sudo cd` / `env cd` / `command -v cd` do not alter outer frame `cwd`.
        wrap_segs = _scan("sudo cd /a; env cd /b; command -v cd /c; git status",
                          cwd="/ws")
        self.assertEqual(wrap_segs[-1].command_cwd, "/ws")

        # In-process `command cd` and `builtin cd` DO alter outer frame `cwd`.
        in_proc = _scan("command cd /in1; builtin cd sub; git status",
                        cwd="/ws")
        self.assertEqual(in_proc[-1].command_cwd, "/in1/sub")

    def test_cd_pushd_popd_and_taint_rules(self) -> None:
        # Relative, absolute, `--`, `-L`/`-P`/`-e`, bare `cd` w/ and w/o home.
        s1 = _scan("cd -L -P -- sub && cd -e /abs && git status", cwd="/ws")
        self.assertEqual(s1[1].command_cwd, "/ws/sub")
        self.assertEqual(s1[2].command_cwd, "/abs")
        self.assertFalse(s1[2].cwd_is_tainted)

        # Bare `cd` taints without `initial_home`, clears with `initial_home`.
        t_no_home = _scan("cd && echo hi", cwd="/ws")
        self.assertTrue(t_no_home[1].cwd_is_tainted)
        t_home = _scan("cd && echo hi", cwd="/ws", initial_home="/home/u")
        self.assertEqual(t_home[1].command_cwd, "/home/u")
        self.assertFalse(t_home[1].cwd_is_tainted)

        # Dynamic, glob, tilde, unknown flag, empty, too many args all taint!
        for bad_cd in (
                'cd "$DIR" && echo',
                "cd sub* && echo",
                "cd ~ && echo",
                "cd -z foo && echo",
                'cd "" && echo',
                "cd a b && echo",
                "cd - && echo",
        ):
            segs = _scan(bad_cd, cwd="/ws")
            self.assertTrue(segs[-1].cwd_is_tainted, msg=bad_cd)

        # `cd -` after known `cd` swaps best-effort path AND keeps tainted.
        swap = _scan("cd /a && cd /b && cd - && echo ok", cwd="/ws")
        self.assertEqual(swap[-1].command_cwd, "/a")
        self.assertTrue(swap[-1].cwd_is_tainted)

        # Only unexpanded absolute `cd` (or static bare `cd` with home) clears.
        cleared = _scan('cd "$D" && cd rel && echo t && cd /clean && echo ok',
                        cwd="/ws")
        self.assertTrue(cleared[2].cwd_is_tainted)
        self.assertEqual(cleared[4].command_cwd, "/clean")
        self.assertFalse(cleared[4].cwd_is_tainted)

        # `pushd` and `popd` full behavior.
        pd = _scan(
            "pushd /a && pushd rel && pushd -n /n && popd -n && "
            "popd && popd && echo back",
            cwd="/ws",
        )
        self.assertEqual(pd[1].command_cwd, "/a")
        self.assertEqual(pd[2].command_cwd, "/a/rel")
        self.assertEqual(pd[-1].command_cwd, "/ws")
        self.assertFalse(pd[-1].cwd_is_tainted)

        # `pushd` swap with no args (`--`), empty stack, dynamic, offset, `-n`.
        pswap = _scan("pushd -- /a && pushd && echo swapped", cwd="/ws")
        self.assertEqual(pswap[-1].command_cwd, "/ws")
        self.assertFalse(pswap[-1].cwd_is_tainted)

        p_no_rot_swap = _scan("pushd /a && pushd -n && echo stay", cwd="/ws")
        self.assertEqual(p_no_rot_swap[-1].command_cwd, "/a")

        for bad_pd in (
                "pushd && echo",
                "pushd -z /a && echo",
                "pushd a b && echo",
                'pushd "$D" && echo',
                "pushd +1 && echo",
                "popd && echo",
                "popd -- extra && echo",
                "popd -z && echo",
                'popd "$X" && echo',
        ):
            self.assertTrue(_scan(bad_pd, cwd="/ws")[-1].cwd_is_tainted,
                            msg=bad_pd)

        # `pushd -n rel` when tainted retains taint on pushed entry.
        pt = _scan('cd "$X" && pushd -n rel && popd && echo x', cwd="/ws")
        self.assertTrue(pt[-1].cwd_is_tainted)

        # Command-scoped `env -C` clears taint for absolute paths only.
        ec = _scan('cd "$X" && env -C /abs git status && git log', cwd="/ws")
        self.assertEqual(ec[1].command_cwd, "/abs")
        self.assertFalse(ec[1].cwd_is_tainted)
        self.assertTrue(ec[2].cwd_is_tainted)

        # `sudo -D /abs` always remains tainted for that command.
        sd = _scan("sudo -D /abs git status && git log", cwd="/ws")
        self.assertEqual(sd[0].command_cwd, "/abs")
        self.assertTrue(sd[0].cwd_is_tainted)
        self.assertEqual(sd[1].command_cwd, "/ws")
        self.assertFalse(sd[1].cwd_is_tainted)
        sd_rel = _scan("sudo -D rel git status", cwd="/ws")
        self.assertEqual(sd_rel[0].command_cwd, "/ws/rel")
        self.assertTrue(sd_rel[0].cwd_is_tainted)

    def test_env_mutations_git_config_triples_and_parse_git_argv(self) -> None:
        # Stepwise `export` building a complete literal `GIT_CONFIG_*` triple.
        s = _scan(
            "export GIT_CONFIG_COUNT=1; "
            "export GIT_CONFIG_KEY_0=user.email; "
            "git status; "
            "export GIT_CONFIG_VALUE_0=dev@example.com; "
            "git commit -m ok",
            cwd="/repo",
        )
        # Before VALUE_0 is set, triple is incomplete -> tainted!
        self.assertTrue(s[2].env_is_tainted)
        self.assertIsNotNone(s[2].parsed_git)
        assert s[2].parsed_git is not None
        self.assertTrue(s[2].parsed_git.has_unsafe_config_override)
        # After VALUE_0 is set, triple is complete -> untainted & passed to git!
        self.assertFalse(s[4].env_is_tainted)
        self.assertIsNotNone(s[4].parsed_git)
        assert s[4].parsed_git is not None
        self.assertEqual(s[4].parsed_git.user_email_override, "dev@example.com")
        self.assertFalse(s[4].parsed_git.has_unsafe_config_override)

        # Complete literal UNSAFE config key (`core.sshCommand`) hits `git_argv`.
        unsafe_s = _scan(
            "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.sshCommand "
            "GIT_CONFIG_VALUE_0=evil git push origin HEAD:refs/for/main",)
        self.assertFalse(unsafe_s[0].env_is_tainted)
        assert unsafe_s[0].parsed_git is not None
        self.assertTrue(unsafe_s[0].parsed_git.has_unsafe_config_override)

        # Incomplete `GIT_CONFIG_*` triple cases via public `initial_env`.
        for bad_env in (
            {
                "GIT_CONFIG_KEY_0": "a"
            },
            {
                "GIT_CONFIG_COUNT": "abc"
            },
            {
                "GIT_CONFIG_COUNT": "9999"
            },
            {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_5": "k"
            },
            {
                "GIT_CONFIG_COUNT": "1",
                "git_config_count": "1"
            },
        ):
            with self.subTest(bad_env=bad_env):
                res = _scan("git status", initial_env=bad_env)
                self.assertTrue(res[0].env_is_tainted)
        dyn_triple = _scan('GIT_CONFIG_VALUE_0="$V" git status')
        self.assertTrue(dyn_triple[0].env_is_tainted)

    def test_export_declare_unset_and_windows_case_folding(self) -> None:
        # Tracked `AEMU_*` and `GIT_*` + `initial_env` seeding.
        seeded = _scan(
            "env -u GIT_EXEC_PATH git status && git log",
            initial_env={
                "GIT_EXEC_PATH": "/evil",
                "AEMU_SKIP_REVIEW_SWARM": "1",
                "PATH": "/usr/bin",
            },
        )
        self.assertNotIn("PATH", seeded[0].env_overrides)
        self.assertNotIn("GIT_EXEC_PATH", seeded[0].env_overrides)
        self.assertEqual(seeded[0].env_overrides["AEMU_SKIP_REVIEW_SWARM"], "1")
        self.assertEqual(seeded[1].env_overrides["GIT_EXEC_PATH"], "/evil")
        assert seeded[1].parsed_git is not None
        self.assertTrue(seeded[1].parsed_git.has_unsafe_config_override)

        # Standalone assignment, `+=` append (both known & unknown base), unset.
        standalone = _scan(
            "MSG=$UNTRACKED; GIT_DIR=/a; GIT_DIR+=/b; echo ok; "
            "GIT_SSH_COMMAND+=' -v'; echo bad; unset GIT_SSH_COMMAND; echo ok2",
        )
        self.assertFalse(standalone[3].env_is_tainted)
        self.assertEqual(standalone[3].env_overrides["GIT_DIR"], "/a/b")
        self.assertTrue(standalone[5].env_is_tainted)
        self.assertIn("GIT_SSH_COMMAND", standalone[5].dynamic_env_vars)
        self.assertFalse(standalone[7].env_is_tainted)

        # `export` `-f`/`-n`/`-p`/`--`/dynamic/unknown/bare tracked var.
        exp_segs = _scan(
            "export -p; export -f myfn; export -- GIT_DIR=/r; "
            "export -n GIT_DIR; echo a; export -n GIT_DIR=/x; "
            "export GIT_WORK_TREE; echo b; export -z; echo c",)
        self.assertEqual(dict(exp_segs[4].env_overrides), {})
        self.assertIn("GIT_WORK_TREE", exp_segs[7].dynamic_env_vars)
        self.assertTrue(exp_segs[7].env_is_tainted)
        self.assertTrue(exp_segs[9].env_is_tainted)

        exp_dyn = _scan('export "$DYN"; echo x')
        self.assertTrue(exp_dyn[1].env_is_tainted)
        exp_dyn_unset = _scan(
            'unset -f fn; unset -v -- GIT_DIR; unset "$D"; echo')
        self.assertTrue(exp_dyn_unset[-1].env_is_tainted)
        self.assertTrue(_scan("unset -z; echo")[1].env_is_tainted)

        # `declare -x` / `typeset` (only exports with `-x`).
        dec = _scan(
            "declare FOO=1; declare -x -- GIT_CONFIG_PARAMETERS=x; "
            "declare -x $Y; echo ok",)
        self.assertEqual(dec[-1].env_overrides["GIT_CONFIG_PARAMETERS"], "x")
        self.assertTrue(dec[-1].env_is_tainted)
        # `declare -r "$D"` conservatively taints env because dynamic names may
        # mutate an already-exported tracked variable (#5).
        self.assertTrue(_scan('declare -r "$D"; echo')[1].env_is_tainted)

        # Windows `posix=False` case-folding lookup/delete on tracked env vars.
        win_env = _scan(
            "git_dir=/r; GIT_DIR+=/s; echo a; unset git_dir; echo b; "
            "GIT_WORK_TREE+=/x; echo c; unset git_work_tree; echo d",
            posix=False,
        )
        self.assertEqual(win_env[2].env_overrides["GIT_DIR"], "/r/s")
        self.assertEqual(dict(win_env[4].env_overrides), {})
        self.assertTrue(win_env[6].env_is_tainted)
        self.assertFalse(win_env[8].env_is_tainted)

        # Dynamic `env -u` and `env -C` mutate command frame via `apply_*_ops`.
        dyn_u = _scan('env -u "$VAR" git status')
        self.assertTrue(dyn_u[0].env_is_tainted)
        dyn_c = _scan('env -C "$DIR" git status')
        self.assertTrue(dyn_c[0].cwd_is_tainted)

        # `env -i` and `exec -c` clear inherited tainted state for that command.
        clr = _scan("GIT_DIR=$X; env -i git status; exec -c git log")
        self.assertFalse(clr[1].env_is_tainted)
        self.assertEqual(dict(clr[1].env_overrides), {})
        self.assertFalse(clr[2].env_is_tainted)

        # Dashed git plumbing executable `git-send-pack` -> `parsed_git`.
        plumb = _scan("git-send-pack origin HEAD:refs/heads/main")
        assert plumb[0].parsed_git is not None
        self.assertTrue(plumb[0].parsed_git.is_prohibited_remote_plumbing)

        # `repo` via Python launcher -> `parsed_repo`.
        repo_s = _scan(r'py -3 C:\tools\repo upload --cbr -y "/tmp/r"')
        self.assertEqual(repo_s[0].executable, "repo")
        self.assertIsNotNone(repo_s[0].parsed_repo)
        assert repo_s[0].parsed_repo is not None
        self.assertEqual(repo_s[0].parsed_repo.subcommand, "upload")
        self.assertTrue(repo_s[0].parsed_repo.is_current_branch)

        # `command -v git push` does NOT produce `parsed_git` or `indirect`.
        qv = _scan("command -v git push")
        self.assertTrue(qv[0].is_lookup_query)
        self.assertIsNone(qv[0].parsed_git)
        self.assertFalse(qv[0].is_indirect_exec)


class RecursivePostOrderAndIndirectExecTest(unittest.TestCase):
    """Tests nested substitution extraction, depth cutoffs, and indirect exec."""

    def test_post_order_substitutions_and_arith_cmd(self) -> None:
        cmd = "echo $(a $(b)) `c` ${v:-$(d)} $((1 + $(e))) $\"hi $(f)\""
        segs = _scan(cmd, cwd="/ws")
        _assert_segment_invariants(self, cmd, segs)
        order = [(s.executable, s.depth, s.origin) for s in segs]
        self.assertEqual(order, [
            ("b", 2, SegmentOrigin.CMD_SUB),
            ("a", 1, SegmentOrigin.CMD_SUB),
            ("c", 1, SegmentOrigin.BACKTICK),
            ("d", 1, SegmentOrigin.PARAM_SUB),
            ("e", 1, SegmentOrigin.ARITH_SUB),
            ("f", 1, SegmentOrigin.CMD_SUB),
            ("echo", 0, SegmentOrigin.TOP_LEVEL),
        ])

        # Process substitution `<(...)` and `>(...)`.
        ps = _scan("diff <(git log -1) >(tee out)")
        self.assertEqual(
            [(s.executable, s.depth, s.origin) for s in ps],
            [
                ("git", 1, SegmentOrigin.PROC_IN),
                ("tee", 1, SegmentOrigin.PROC_OUT),
                ("diff", 0, SegmentOrigin.TOP_LEVEL),
            ],
        )

        # Nested container inside `${...}` (`${a:-${b:-$(inner)}}`).
        nested_p = _scan("echo ${a:-${b:-$(inner)}}")
        self.assertEqual(nested_p[0].executable, "inner")
        self.assertEqual(nested_p[0].depth, 2)
        self.assertEqual(nested_p[0].origin, SegmentOrigin.PARAM_SUB)

        # `(( ... ))` (`ARITH_CMD`) does NOT unwrap `env` as executable, DOES
        # emit nested `$(git status)` first!
        arith = _scan("(( env = $(git status) + 1 ))")
        self.assertEqual(len(arith), 2)
        self.assertEqual(arith[0].executable, "git")
        self.assertEqual(arith[0].depth, 1)
        self.assertTrue(arith[1].is_compound_header)
        self.assertEqual(arith[1].header_kind, CommandHeaderKind.ARITH_CMD)
        self.assertIsNone(arith[1].executable)
        self.assertFalse(arith[1].is_indirect_exec)

        # Compound headers `for` / `case` / `[[ ... ]]` + case pattern sub.
        case_s = _scan("case $(git branch) in $(pat)) echo ok;; esac")
        self.assertIn("git", [s.executable for s in case_s])
        self.assertIn("pat", [s.executable for s in case_s])

        # Compound redirects `{ ... } <<EOF`, `( ... ) <<< "..."`, `> $(mk)`.
        cr1 = _scan("{ echo ok; } <<EOF\n$(hd_cmd)\nEOF")
        self.assertEqual(cr1[-1].executable, "hd_cmd")
        self.assertEqual(cr1[-1].origin, SegmentOrigin.HEREDOC_EXPANSION)
        cr2 = _scan('( echo ok ) <<< "$(hs_cmd)"')
        self.assertEqual(cr2[-1].executable, "hs_cmd")
        self.assertEqual(cr2[-1].origin, SegmentOrigin.HERESTRING_EXPANSION)
        cr3 = _scan("{ echo ok; } > $(mk_cmd)")
        self.assertEqual(cr3[-1].executable, "mk_cmd")
        cr4 = _scan("{ echo ok; } > plain.txt")
        self.assertEqual(len(cr4), 1)
        cr5 = _scan("{ echo ok; } >")
        self.assertEqual(len(cr5), 1)
        # Unattached heredoc inside a compound header (`[[ <<EOF ]]`).
        cr_un = _scan("[[ <<EOF ]]\n$(un_cmd)\nEOF")
        self.assertIn("un_cmd", [s.executable for s in cr_un])

    def test_heredoc_herestring_and_posix_shell_recursion(self) -> None:
        # Unquoted `<<EOF` and `<<-EOF` expand; quoted `<<'EOF'` does NOT.
        hd_u = _scan("cat <<EOF\n$(git status)\nEOF")
        self.assertEqual(
            [(s.executable, s.origin) for s in hd_u],
            [("git", SegmentOrigin.HEREDOC_EXPANSION),
             ("cat", SegmentOrigin.TOP_LEVEL)],
        )
        hd_tab = _scan("cat <<-EOF\n\t$(git diff)\n\tEOF")
        self.assertEqual(hd_tab[0].executable, "git")
        hd_q = _scan("cat <<'EOF'\n$(git push)\nEOF")
        self.assertEqual([s.executable for s in hd_q], ["cat"])

        # Herestring expansion on non-shell command.
        hs = _scan('cat <<< "$(git log)"')
        self.assertEqual(
            [(s.executable, s.origin) for s in hs],
            [("git", SegmentOrigin.HERESTRING_EXPANSION),
             ("cat", SegmentOrigin.TOP_LEVEL)],
        )

        # Literal `sh`/`bash`/`zsh`/`dash`/`ksh` `-c` command strings inherit
        # command-scoped `cwd`/`env`/sudo!
        for sh_cmd in (
                "sh -c 'git status'",
                "bash -euo pipefail -c 'git status'",
                "zsh -f -c 'git status'",
                "dash -ce 'git status'",
                "ksh --posix -c 'git status'",
                "bash +e -c 'git status'",
        ):
            segs = _scan(sh_cmd, cwd="/repo")
            self.assertEqual(segs[0].executable, "git", msg=sh_cmd)
            self.assertEqual(segs[0].origin, SegmentOrigin.SHELL_DASH_C)
            self.assertEqual(segs[0].depth, 1)
            self.assertFalse(segs[1].is_indirect_exec, msg=sh_cmd)

        # `--rcfile` / `--init-file` executes startup script: lower `-c` body
        # AND flag outer shell as `is_indirect_exec = True` (#3).
        rc_segs = _scan(
            "bash --rcfile /tmp/rc --init-file=/tmp/i -c -- 'git status'",
            cwd="/repo",
        )
        self.assertEqual(rc_segs[0].executable, "git")
        self.assertEqual(rc_segs[0].origin, SegmentOrigin.SHELL_DASH_C)
        self.assertTrue(rc_segs[1].is_indirect_exec)

        inherited = _scan(
            "sudo -u bob env -C /sub GIT_DIR=/sub/.git bash -c 'git status'",
            cwd="/ws",
        )
        self.assertEqual(inherited[0].executable, "git")
        self.assertEqual(inherited[0].command_cwd, "/sub")
        self.assertEqual(dict(inherited[0].env_overrides),
                         {"GIT_DIR": "/sub/.git"})
        self.assertTrue(inherited[0].wrapped_by_sudo)
        self.assertEqual(inherited[0].sudo_user, "bob")
        self.assertTrue(inherited[0].env_is_tainted)

        # Strict POSIX mode inside `sh -c` splits `&>`.
        sh_strict = _scan("sh -c 'echo hi &> out'")
        self.assertEqual(sh_strict[0].executable, "echo")

        # Stdin shell scripts via heredoc and herestring.
        b_hd = _scan("bash <<'EOF'\ngit push origin HEAD:refs/for/main\nEOF")
        self.assertEqual(b_hd[0].executable, "git")
        self.assertEqual(b_hd[0].origin, SegmentOrigin.SHELL_STDIN_HEREDOC)
        self.assertFalse(b_hd[1].is_indirect_exec)

        b_s = _scan("sh -s arg1 <<EOF\ngit status\nEOF")
        self.assertEqual(b_s[0].executable, "git")
        self.assertEqual(b_s[0].origin, SegmentOrigin.SHELL_STDIN_HEREDOC)

        b_dash = _scan("bash - <<'EOF'\ngit status\nEOF")
        self.assertEqual(b_dash[0].executable, "git")
        b_dev = _scan("bash /dev/stdin <<'EOF'\ngit status\nEOF")
        self.assertEqual(b_dev[0].executable, "git")

        b_hs = _scan("bash <<< 'git status'")
        self.assertEqual(b_hs[0].executable, "git")
        self.assertEqual(b_hs[0].origin, SegmentOrigin.SHELL_STDIN_HERESTRING)

        # Safe non-stdin / query shell invocations.
        self.assertFalse(_scan("bash --version")[0].is_indirect_exec)
        self.assertFalse(_scan("bash script.sh")[0].is_indirect_exec)
        self.assertFalse(_scan("bash + script.sh")[0].is_indirect_exec)
        self.assertFalse(_scan("bash -- -c")[0].is_indirect_exec)
        self.assertFalse(_scan("bash")[0].is_indirect_exec)
        self.assertFalse(_scan("bash 3</tmp/fd")[0].is_indirect_exec)

        # Fail-closed indirect shell forms.
        for bad_sh in (
                "echo 'git push' | sh",
                "sh < script.sh",
                "bash 0< script.sh",
                "sh -s < script.sh",
                'bash -c "$CMD"',
                "bash -c",
                "bash --bogus",
                "bash --bogus=1",
                "bash --rcfile",
                "bash -o",
                "bash -Z",
                "bash +c",
                "bash <(echo id)",
                'bash <<< "$CMD"',
        ):
            segs = _scan(bad_sh)
            self.assertTrue(any(s.is_indirect_exec for s in segs), msg=bad_sh)

    def test_max_substitution_depth_boundary_8_vs_9(self) -> None:
        self.assertEqual(MAX_SUBSTITUTION_DEPTH, 8)
        # Depth 8 (`$(...)` nested 8 times) MUST emit inner `git` without flag!
        cmd8 = "git status"
        for _ in range(8):
            cmd8 = f"echo $({cmd8})"
        s8 = _scan(cmd8)
        self.assertEqual(s8[0].executable, "git")
        self.assertEqual(s8[0].depth, 8)
        self.assertFalse(any(s.exceeded_max_depth for s in s8))

        # Depth 9 (`$(...)` nested 9 times) MUST cut off and set flag!
        cmd9 = f"echo $({cmd8})"
        s9 = _scan(cmd9)
        self.assertNotIn("git", [s.executable for s in s9])
        self.assertTrue(any(s.exceeded_max_depth for s in s9))
        self.assertTrue(s9[-1].exceeded_max_depth)

        # `${...}` depth cutoff via `max_depth=1`.
        sp = _scan("echo ${a:-${b:-$(id)}}", max_depth=1)
        self.assertTrue(sp[-1].exceeded_max_depth)
        self.assertNotIn("id", [s.executable for s in sp])

        # `sh -c` recursion shares the SAME depth budget (`max_depth=0`).
        sc = _scan("sh -c 'git push'", max_depth=0)
        self.assertEqual(len(sc), 1)
        self.assertTrue(sc[0].exceeded_max_depth)

        # Compound redirect overflow propagates to preceding segment.
        cr_over = _scan("{ echo ok; } <<EOF\n$(echo hi)\nEOF", max_depth=0)
        self.assertTrue(cr_over[-1].exceeded_max_depth)

    def test_indirect_exec_classifiers_and_false_positive_guards(self) -> None:
        indirect_cmds = (
            "eval 'git push'",
            "source env.sh",
            ". ./env.sh",
            "echo a | xargs git status",
            "find . -name '*.py' -exec echo {} +",
            "find . -execdir git status \\;",
            "find . -ok rm {} \\;",
            "find . -okdir rm {} \\;",
            "env -S 'git push'",
            "env --split-string='git push'",
            "python3 -c 'import os'",
            "python3 -m http.server",
            "py -3 -c 'print(1)'",
            "py -m pip list",
            "node -e 'console.log(1)'",
            "node --eval '1'",
            "node --eval=1",
            "node -p '1+1'",
            "nodejs --print=1",
            "perl -e 'print 1'",
            "perl -E 'say 1'",
            "perl -ne 'print'",
            "ruby -e 'puts 1'",
            "ruby -pe 'chomp'",
            "php -r 'echo 1;'",
            "lua -e 'print(1)'",
            "osascript -e 'beep'",
            "pwsh -Command 'ls'",
            "echo 'print(1)' | python3",
            "python3 <<'EOF'\nprint(1)\nEOF",
            "node <<< '1+1'",
            "perl < script.pl",
            "ruby - < code.rb",
        )
        for cmd in indirect_cmds:
            segs = _scan(cmd)
            self.assertTrue(
                any(s.is_indirect_exec for s in segs),
                msg=f"Expected is_indirect_exec=True for {cmd!r}",
            )

        benign_cmds = (
            "find . -name '*.py'",
            "python3 script.py < data.txt",
            "node app.js -e arg",
            "node -- app.js",
            "perl script.pl -e arg",
            "ruby script.rb -e arg",
            "php index.php -r arg",
            "php -n index.php",
            "php --file index.php",
            "lua main.lua -e arg",
            "pwsh script.ps1 -c arg",
            "cat data.txt | python3 process.py",
            'cat data.txt | node -- "$SCRIPT"',
            "cat data.txt | node -- app.js",
            "node -- $VAR",
            "perl -- $VAR",
            "perl -I/home/dev script.pl",
            "ruby -- $VAR",
            "php -- $VAR",
            "echo ok | php -f index.php",
            "echo ok | php --file=index.php",
            "pwsh -- $VAR",
            "pwsh -File script.ps1",
            "pwsh -File=script.ps1",
            "echo ok | node script.js",
            "command -v eval",
            "command -V xargs",
        )
        for cmd in benign_cmds:
            with self.subTest(cmd=cmd):
                segs = _scan(cmd)
                self.assertFalse(
                    any(s.is_indirect_exec for s in segs),
                    msg=f"Unexpected is_indirect_exec=True for {cmd!r}: {segs}",
                )

        # Dynamic pre-`--` tokens on non-POSIX interpreters fail closed (#6).
        for dyn_interp in (
                'cat data.txt | node "$SCRIPT"',
                "node $VAR",
                "perl $VAR",
                "ruby $VAR",
                "php $VAR",
                "pwsh $VAR",
        ):
            with self.subTest(dyn_interp=dyn_interp):
                self.assertTrue(
                    any(s.is_indirect_exec for s in _scan(dyn_interp)),
                    msg=dyn_interp,
                )

        # Duplicate sub dedup check (`has_lex_errors` stays accurate).
        dup = _scan('echo "unterm')
        self.assertTrue(dup[0].has_lex_errors)
        self.assertFalse(_scan("echo 'ok'")[0].has_lex_errors)


class GrammarPropertyAndShlexDifferentialTest(unittest.TestCase):
    """Deterministic `random.Random(0x5EED58E1)` 1,500-case property & shlex sweep."""

    def test_1500_case_random_grammar_and_shlex_differential(self) -> None:
        rng = random.Random(_FUZZ_SEED)
        simple_heads = (
            "git",
            "echo",
            "repo",
            "cat",
            "bazel",
            "true",
            "grep",
            f"tool_{_UTF8_DIR}",
        )
        simple_args = (
            "status",
            "alpha",
            f"file_{_UTF8_DIR}.txt",
            '"hello world"',
            "'single quoted'",
            r'"a \"b\" c"',
            r"foo\ bar",
            "--flag=val",
            "-n",
            "HEAD@{0}:refs/for/main",
        )
        wrappers = (
            "",
            "env ",
            "env -i ",
            "env -u GIT_DIR ",
            "env -C /sub ",
            "timeout 10 ",
            "nice -n 5 ",
            "nohup ",
            "stdbuf -oL ",
            "setsid -w ",
            "command -p ",
            "builtin ",
            "sudo -n ",
            "sudo -u bob ",
            "time -p ",
        )
        seps = (" && ", " || ", " ; ", " | ", "\n")
        assignments = (
            "",
            "FOO=bar ",
            "GIT_DIR=/r/.git ",
            "AEMU_SKIP_TEST=1 ",
            f"MSG={_UTF8_DIR} ",
        )

        # First 750 cases: static single commands verifying exact `shlex.split`
        # argv differential equivalence against unwrapped/bare quoting.
        for _ in range(_FUZZ_CASES // 2):
            head = rng.choice(simple_heads)
            if rng.random() < 0.25:
                head_tok = f'"{head}"'
            elif rng.random() < 0.25:
                head_tok = f"'{head}'"
            else:
                head_tok = head
            args = [rng.choice(simple_args) for _ in range(rng.randint(0, 5))]
            cmd = " ".join([head_tok, *args])
            expected_argv = tuple(shlex.split(cmd, posix=True))
            segs = _scan(cmd, cwd="/fuzz", posix=True)
            self.assertEqual(len(segs), 1, msg=cmd)
            self.assertEqual(segs[0].argv, expected_argv, msg=cmd)
            self.assertEqual(segs[0].executable, head.lower(), msg=cmd)
            _assert_segment_invariants(self, cmd, segs)

        # Next 750 cases: multi-segment scripts with wrappers, subshells,
        # brace groups, `cd`/`pushd`/`popd`, `$()`, backticks, `bash -c`,
        # heredocs, and comments testing crash-freedom & deep invariants.
        for case_i in range(_FUZZ_CASES // 2):
            parts: list[str] = []
            seg_count = rng.randint(1, 5)
            for _ in range(seg_count):
                kind = rng.randrange(8)
                if kind == 0:
                    w = rng.choice(wrappers)
                    a = rng.choice(assignments)
                    h = rng.choice(simple_heads)
                    arg = rng.choice(simple_args)
                    parts.append(f"{a}{w}{h} {arg}")
                elif kind == 1:
                    parts.append(
                        rng.choice(("cd /abs", "cd rel", "cd -", 'cd "$D"',
                                    "pushd /p", "popd")))
                elif kind == 2:
                    parts.append(
                        rng.choice((
                            "export GIT_DIR=/r",
                            "unset GIT_DIR",
                            "GIT_CONFIG_COUNT=1",
                            "GIT_CONFIG_KEY_0=color.ui",
                            "GIT_CONFIG_VALUE_0=auto",
                        )))
                elif kind == 3:
                    parts.append(f"(cd /sub_{case_i} && git status)")
                elif kind == 4:
                    parts.append("{ echo inner; git status; }")
                elif kind == 5:
                    sub_form = rng.choice((
                        "echo $(git status)",
                        "echo `git status`",
                        "echo ${v:-$(git status)}",
                        "bash -c 'git status'",
                        "bash <<< 'git status'",
                    ))
                    parts.append(sub_form)
                elif kind == 6:
                    parts.append("cat <<'EOF'\nbody; ignored\nEOF")
                else:
                    parts.append(
                        rng.choice((
                            "command -v git",
                            "env -S 'echo hi'",
                            "python3 -c 'print(1)'",
                            f"(( x = {case_i} ))",
                            "sh -c 'echo ok'",
                        )))
            script = ""
            for p_idx, p in enumerate(parts):
                if p_idx > 0:
                    prev = parts[p_idx - 1]
                    sep = "\n" if "\n" in prev else rng.choice(seps)
                    script += sep
                script += p
            segs = _scan(script, cwd="/fuzz", posix=True)
            _assert_segment_invariants(self, script, segs)
            # Legacy `iter_command_segments` slice invariant holds on every case.
            for start, text in iter_command_segments(script, posix=True):
                self.assertEqual(script[start:start + len(text)], text)

        # Sanity-check lexer line consistency for non-ASCII quoted heredoc.
        lex_u = lex_shell_command(f"bash <<'EOF'\necho {_UTF8_DIR}\nEOF")
        self.assertFalse(lex_u.has_errors)


class QaReviewRegressionTest(unittest.TestCase):
    """Regression suite covering all QA review findings (#1-#25)."""

    def test_compound_command_stdin_redirects_routed_to_inner_cmds(
            self) -> None:
        # #1: Compound-command stdin redirects feed enclosed interpreters.
        cases = (
            ("{ bash; } <<'EOF'\ngit push origin HEAD:refs/for/main\nEOF",
             SegmentOrigin.SHELL_STDIN_HEREDOC),
            ("(sh) <<< 'git push origin HEAD:refs/for/main'",
             SegmentOrigin.SHELL_STDIN_HERESTRING),
            ("if true; then bash; fi <<'EOF'\ngit push origin HEAD\nEOF",
             SegmentOrigin.SHELL_STDIN_HEREDOC),
            ("case $X in 1) bash;; esac <<< 'git push origin HEAD'",
             SegmentOrigin.SHELL_STDIN_HERESTRING),
            ("echo before; { bash; } <<< 'git push origin HEAD'; echo after",
             SegmentOrigin.SHELL_STDIN_HERESTRING),
        )
        for cmd, expected_origin in cases:
            with self.subTest(cmd=cmd):
                segs = _scan(cmd, cwd="/repo")
                git_segs = [s for s in segs if s.executable == "git"]
                self.assertEqual(len(git_segs), 1, msg=segs)
                self.assertEqual(git_segs[0].origin, expected_origin)
                self.assertEqual(git_segs[0].depth, 1)

        # File-redirected / non-POSIX compound stdin MUST fail closed.
        for bad_cmd in (
                "{ bash; } < evil.sh",
                "while read x; do bash; done < evil.sh",
                "{ python3; } <<'EOF'\nimport os\nEOF",
                "(perl) <<< 'print 1'",
        ):
            with self.subTest(bad_cmd=bad_cmd):
                segs = _scan(bad_cmd, cwd="/repo")
                self.assertTrue(any(s.is_indirect_exec for s in segs), msg=segs)

        # Nested block stdin overrides outer compound block.
        nested = _scan("{ (bash) <<< 'git status'; } <<< 'echo outer'",
                       cwd="/repo")
        exes = [s.executable for s in nested]
        self.assertIn("git", exes)
        self.assertNotIn("echo", exes)

        # Inner command's own pipe takes precedence over enclosing heredoc.
        piped = _scan("{ echo a | bash; } <<< 'echo safe'", cwd="/repo")
        bash_seg = [s for s in piped if s.executable == "bash"][0]
        self.assertTrue(bash_seg.is_indirect_exec)

    def test_unquoted_heredoc_expansions_escapes_and_unterminated(self) -> None:
        # #2: Dynamic/escaped/unterminated unquoted heredocs fail closed.
        for bad_hd in (
                "X='hi\"; git push #'; bash <<EOF\necho \"$X\"\nEOF",
                "bash <<EOF\necho \\$X\nEOF",
                "bash <<EOF\necho \\`id\\`\nEOF",
                "bash <<EOF\necho \\\\x\nEOF",
                "bash <<EOF\necho hi\n",
                "bash <<'EOF'\ngit status\n",
        ):
            with self.subTest(bad_hd=bad_hd):
                segs = _scan(bad_hd, cwd="/repo")
                bash_segs = [s for s in segs if s.executable == "bash"]
                self.assertTrue(bash_segs)
                self.assertTrue(bash_segs[0].is_indirect_exec, msg=bash_segs)

        # Static expansion-free unquoted heredoc stays lowered cleanly.
        clean = _scan("sh -s arg1 <<EOF\ngit status\nEOF", cwd="/repo")
        self.assertEqual(clean[0].executable, "git")
        self.assertFalse(clean[1].is_indirect_exec)

    def test_posix_shell_option_scanner_edge_cases(self) -> None:
        # #3: `sh -c - '<cmd>'` consumes `-` as end-of-options.
        s_dash = _scan("sh -c - 'git push origin HEAD:refs/for/main'")
        self.assertEqual(s_dash[0].executable, "git")
        self.assertEqual(s_dash[0].origin, SegmentOrigin.SHELL_DASH_C)
        self.assertFalse(s_dash[1].is_indirect_exec)

        # Dynamic pre-`--` option token fails closed.
        self.assertTrue(_scan('bash "$OPT" "git push"')[0].is_indirect_exec)

        # Stdin aliases `/dev/fd/0` and `/proc/self/fd/0`.
        for alias in ("/dev/fd/0", "/proc/self/fd/0", "-"):
            with self.subTest(alias=alias):
                segs = _scan(f"bash {alias} <<'EOF'\ngit push\nEOF")
                self.assertEqual(segs[0].executable, "git")
                self.assertFalse(segs[1].is_indirect_exec)

        # `+s` does NOT set `dash_s`; interactive script path stops cleanly.
        plus_s = _scan("bash +s script.sh <<'EOF'\ngit push\nEOF")
        self.assertEqual([s.executable for s in plus_s], ["bash"])
        self.assertFalse(plus_s[0].is_indirect_exec)

        # Process substitution inside operand after `--` fails closed.
        proc = _scan("bash -- <(echo hi)")
        self.assertTrue(any(s.is_indirect_exec for s in proc))

        # `--rcfile` without `-c` sets indirect flag.
        rc_stdin = _scan("bash --rcfile=/tmp/rc <<< 'echo ok'")
        self.assertEqual(rc_stdin[0].executable, "echo")
        self.assertTrue(rc_stdin[1].is_indirect_exec)

    def test_wrapper_dynamic_operand_and_time_handling(self) -> None:
        # #4: `had_dynamic_operand` exposed on `ScannedShellSegment`.
        seg_ok = _scan('timeout -- "$DUR" git push')[0]
        self.assertEqual(seg_ok.executable, "git")
        self.assertTrue(seg_ok.had_dynamic_operand)
        self.assertFalse(seg_ok.is_indirect_exec)

        for cmd in (
                'timeout "$OPT" 30 git push',
                'taskset "$OPT" 0x1 git push',
                'chrt "$OPT" 0 git push',
                'python3 "$F" "import os"',
        ):
            with self.subTest(cmd=cmd):
                seg = _scan(cmd)[0]
                self.assertTrue(seg.is_indirect_exec)
                self.assertTrue(seg.had_dynamic_operand)

        # #7: `time` reserved word pre-stripped by lexer.
        self.assertEqual(_scan("time -- git push")[0].executable, "git")
        self.assertEqual(_scan("time -p -- git push")[0].executable, "git")
        self.assertTrue(_scan("time -f %e git push")[0].is_indirect_exec)
        self.assertEqual(_scan("\\time git push")[0].executable, "git")
        self.assertEqual(
            _scan("/usr/bin/time -f %e git push")[0].executable, "git")
        self.assertTrue(_scan("/usr/bin/time -z git push")[0].is_indirect_exec)

    def test_export_and_declare_append_and_unexport_mutations(self) -> None:
        # #5: `export +=` and `declare +=` / `declare` without `-x`.
        s1 = _scan("export GIT_SSH_COMMAND='ssh'; "
                   "export GIT_SSH_COMMAND+=' -v'; git push")
        self.assertEqual(s1[2].env_overrides["GIT_SSH_COMMAND"], "ssh -v")
        self.assertFalse(s1[2].env_is_tainted)

        s2 = _scan("export GIT_SSH_COMMAND+='evil'; git push")
        self.assertTrue(s2[1].env_is_tainted)
        self.assertIn("GIT_SSH_COMMAND", s2[1].dynamic_env_vars)

        s3 = _scan('export GIT_SSH_COMMAND+="$X"; git push')
        self.assertTrue(s3[1].env_is_tainted)

        s4 = _scan("export GIT_DIR=/safe; declare GIT_DIR=/evil; git push")
        self.assertEqual(s4[2].env_overrides["GIT_DIR"], "/evil")

        s5 = _scan("declare -x GIT_EXEC_PATH; git push")
        self.assertTrue(s5[1].env_is_tainted)
        self.assertIn("GIT_EXEC_PATH", s5[1].dynamic_env_vars)

        s6 = _scan("export GIT_DIR=/safe; declare +x GIT_DIR; git status")
        self.assertEqual(dict(s6[2].env_overrides), {})

        s7 = _scan("export GIT_DIR=/safe; declare +x GIT_DIR=/v; git status")
        self.assertEqual(dict(s7[2].env_overrides), {})

        s8 = _scan('declare "$F" GIT_EXEC_PATH=/evil; git push')
        self.assertTrue(s8[1].env_is_tainted)
        self.assertEqual(s8[1].env_overrides["GIT_EXEC_PATH"], "/evil")

        s9 = _scan("declare -f fn; git status")
        self.assertFalse(s9[1].env_is_tainted)

    def test_non_posix_interpreters_2arg_options_and_bundles(self) -> None:
        # #6 & #18: 2-arg flags must not stop scan before inline flag/stdin.
        for bad_cmd in (
                "perl -I /tmp -e 'system(\"git push\")'",
                "node -r fs -e '1'",
                "node --require fs --eval='1'",
                "ruby -r json -e '1'",
                "php -nr 'echo 1;'",
                "php -d x=1 -r 'echo 1;'",
                "php --run 'echo 1;'",
                "lua -l mod -e '1'",
                "osascript -l JavaScript -e '1'",
                "pwsh -ExecutionPolicy Bypass -Command 'ls'",
                "echo 'print(1)' | perl -I /tmp",
                "echo '1' | php -d x=1",
                "echo '1' | php -f -",
                "echo '1' | php --file=-",
                'node "$F" "evil"',
        ):
            with self.subTest(bad_cmd=bad_cmd):
                segs = _scan(bad_cmd)
                self.assertTrue(any(s.is_indirect_exec for s in segs), msg=segs)

        # Benign attached path containing 'e' must NOT false-positive!
        for ok_cmd in (
                "perl -I/home/dev script.pl",
                "perl -C0 -i.bak script.pl",
                "perl -I /home/dev script.pl",
                "node -r fs app.js",
                "php -fscript.php",
                "echo hi | php -f script.php",
                "echo hi | php --file script.php",
                "pwsh -ExecutionPolicy Bypass -File script.ps1",
        ):
            with self.subTest(ok_cmd=ok_cmd):
                segs = _scan(ok_cmd)
                self.assertFalse(any(s.is_indirect_exec for s in segs),
                                 msg=segs)

    def test_iter_command_segments_splits_nested_substitutions(self) -> None:
        # #8: `iter_command_segments` covers `$(...)`/`<(...)`/`>(...)`/backtick.
        for cmd, expected in (
            ("x=$(git push origin HEAD:refs/for/main)",
             "git push origin HEAD:refs/for/main"),
            ("echo $(git commit -m wip) && repo upload", "git commit -m wip"),
            ("diff <(git status) >(cat)", "git status"),
            ("echo `git push`", "git push"),
            ("echo ${X:-$(git push)}", "git push"),
            ("echo $((1 + $(git status)))", "git status"),
            ("echo $(echo $(git push))", "git push"),
        ):
            with self.subTest(cmd=cmd):
                items = list(iter_command_segments(cmd))
                for start, text in items:
                    self.assertEqual(cmd[start:start + len(text)], text)
                self.assertIn(expected, [t.strip() for _, t in items])

    def test_conditional_branches_and_function_summaries(self) -> None:
        # #9: Untaken branches cannot erase `GIT_*` or clear `cwd_is_tainted`.
        s_and = _scan(
            "export GIT_SSH_COMMAND=evil; false && unset GIT_SSH_COMMAND; "
            "git push")
        self.assertEqual(s_and[-1].env_overrides.get("GIT_SSH_COMMAND"), "evil")
        self.assertTrue(s_and[-1].env_is_tainted)
        assert s_and[-1].parsed_git is not None
        self.assertTrue(s_and[-1].parsed_git.has_unsafe_config_override)

        s_or = _scan(
            "export GIT_SSH_COMMAND=evil; true || unset GIT_SSH_COMMAND && "
            "git push")
        self.assertEqual(s_or[-1].env_overrides.get("GIT_SSH_COMMAND"), "evil")
        self.assertTrue(s_or[-1].env_is_tainted)

        s_brace = _scan(
            "export GIT_SSH_COMMAND=evil; "
            "false && { export GIT_DIR=/a; unset GIT_SSH_COMMAND; }; git push")
        self.assertEqual(s_brace[-1].env_overrides.get("GIT_SSH_COMMAND"),
                         "evil")
        self.assertTrue(s_brace[-1].env_is_tainted)

        s_if = _scan("if true; then export GIT_EXEC_PATH=/evil; "
                     "else unset GIT_EXEC_PATH; fi; git push")
        self.assertEqual(s_if[-1].env_overrides.get("GIT_EXEC_PATH"), "/evil")
        self.assertTrue(s_if[-1].env_is_tainted)

        s_case = _scan("case $X in 1) export GIT_SSH_COMMAND=evil;; "
                       "2) unset GIT_SSH_COMMAND;; esac; git push")
        self.assertEqual(s_case[-1].env_overrides.get("GIT_SSH_COMMAND"),
                         "evil")
        self.assertTrue(s_case[-1].env_is_tainted)

        s_cwd = _scan('cd "$EVIL"; false && cd /safe; git push', cwd="/ws")
        self.assertTrue(s_cwd[-1].cwd_is_tainted)

        # Same `&&` chain keeps exact untainted `cwd`.
        s_ok = _scan("cd /a && git status; echo ok", cwd="/ws")
        self.assertEqual(s_ok[1].command_cwd, "/a")
        self.assertFalse(s_ok[1].cwd_is_tainted)
        self.assertEqual(s_ok[2].command_cwd, "/a")
        self.assertFalse(s_ok[2].cwd_is_tainted)

        # Function call propagates captured `cd` & `export` side effects.
        s_fn = _scan(
            "f() { cd /evil; export GIT_SSH_COMMAND=evil; }; f; git push",
            cwd="/ws",
        )
        self.assertEqual(s_fn[-1].command_cwd, "/evil")
        self.assertEqual(s_fn[-1].env_overrides["GIT_SSH_COMMAND"], "evil")
        assert s_fn[-1].parsed_git is not None
        self.assertTrue(s_fn[-1].parsed_git.has_unsafe_config_override)

        # `unset -f f` removes summary cleanly; relative `cd` in func taints.
        s_fn_unset = _scan("f() { cd /evil; }; unset -f -- f; f; git status",
                           cwd="/ws")
        self.assertEqual(s_fn_unset[-1].command_cwd, "/ws")
        s_fn_rel = _scan("g() { cd sub; }; g; git status", cwd="/ws")
        self.assertTrue(s_fn_rel[-1].cwd_is_tainted)

    def test_pushd_popd_taint_rotation_and_home_invalidation(self) -> None:
        # #10: `pushd +N` / `popd +N` taint ALL `dir_stack` entries.
        s1 = _scan(
            "pushd /tmp/_a && pushd /tmp/_b && pushd +1 && popd && git status",
            cwd="/tmp",
        )
        self.assertTrue(s1[-1].cwd_is_tainted)

        s2 = _scan(
            "pushd /tmp/_a && pushd /tmp/_b && popd +1 && popd && git status",
            cwd="/tmp",
        )
        self.assertTrue(s2[-1].cwd_is_tainted)

        # Bare `pushd -n` must NOT drop or discard top entry of `dir_stack`.
        s3 = _scan("pushd /tmp/_a && pushd -n && popd && git status",
                   cwd="/tmp")
        self.assertEqual(s3[-1].command_cwd, "/tmp")
        self.assertFalse(s3[-1].cwd_is_tainted)

        # `HOME` mutation invalidates `initial_home`.
        for cmd in (
                "HOME=/evil; cd; git status",
                "export HOME=/evil; cd; git status",
                "unset HOME; cd; git status",
                "declare HOME=/evil; cd; git status",
                "env -i echo ok; unset HOME; cd; git status",
        ):
            with self.subTest(cmd=cmd):
                sh = _scan(cmd, cwd="/ws", initial_home="/home/u")
                self.assertTrue(sh[-1].cwd_is_tainted)

    def test_compound_redirect_interleaving_overflow_and_sudo_header(
            self) -> None:
        # #12: Compound heredoc evaluated before subsequent `unset` / `cd`.
        script = (f"export GIT_DIR=/{_UTF8_DIR}/.git; "
                  "{ echo ok; } <<EOF\n$(git status)\nEOF\n"
                  "unset GIT_DIR; cd /other")
        segs = _scan(script, cwd="/start")
        git_seg = [s for s in segs if s.executable == "git"][0]
        self.assertEqual(git_seg.command_cwd, "/start")
        self.assertEqual(git_seg.env_overrides["GIT_DIR"], f"/{_UTF8_DIR}/.git")

        # Empty command list with `max_depth=0` emits overflow placeholder.
        ov_segs = _scan("{ } <<EOF\n$(echo hi)\nEOF", max_depth=0)
        self.assertEqual(len(ov_segs), 1)
        self.assertTrue(ov_segs[0].exceeded_max_depth)
        self.assertTrue(ov_segs[0].is_indirect_exec)

        # Quoted compound heredoc never falls through to `target_token`.
        qh = _scan("{ echo ok; } <<'EOF'\n$(git push)\nEOF")
        self.assertEqual([s.executable for s in qh], ["echo"])

        # #20: Windows `.cmd`/`.bat` normalized to `parsed_git`/`parsed_repo`.
        g_cmd = _scan("git.cmd push origin HEAD:refs/for/main", posix=False)
        self.assertIsNotNone(g_cmd[0].parsed_git)
        r_cmd = _scan("repo.bat upload", posix=False)
        self.assertIsNotNone(r_cmd[0].parsed_repo)

        # #21: `build_header_segment` retains `sudo` context.
        hdr = _scan("sudo -u root sh -c 'for x in a; do echo $x; done'")
        for_seg = [s for s in hdr if s.is_compound_header][0]
        self.assertTrue(for_seg.wrapped_by_sudo)
        self.assertEqual(for_seg.sudo_user, "root")

    def test_trailing_case_arms_branches_and_env_edge_cases(self) -> None:
        # Dynamic `sh -c -- "$CMD"` command string hits dash_c fail-closed path.
        self.assertTrue(_scan('sh -c -- "$CMD"')[0].is_indirect_exec)

        # Extra non-POSIX interpreter boolean/long option paths.
        self.assertFalse(
            _scan("pwsh -NoProfile script.ps1")[0].is_indirect_exec)
        self.assertFalse(_scan("node --no-warnings app.js")[0].is_indirect_exec)
        self.assertFalse(
            _scan("echo hi | expect -- run.exp")[1].is_indirect_exec)
        self.assertTrue(_scan("echo hi | expect -")[1].is_indirect_exec)
        self.assertTrue(_scan('echo hi | expect "$S"')[1].is_indirect_exec)
        self.assertTrue(
            _scan("echo hi | python3 -W ignore")[1].is_indirect_exec)

        # Trailing empty `case` arm pattern substitution.
        cs = _scan("case $X in $(echo hit)) ;; esac")
        self.assertIn("echo", [s.executable for s in cs])

        # Unterminated `if ...; then` keeps body inside conditional range.
        uif = _scan("export GIT_DIR=/a; if true; then unset GIT_DIR")
        self.assertTrue(any(s.has_lex_errors for s in uif))

        # Unfinished `&&` inside subshell drains inner baseline cleanly.
        self.assertEqual(_scan("(true &&); echo ok")[-1].executable, "echo")

        # `HOME` and `sticky_env_taint` via `env -u`, `export`, `declare`, `&&`,
        # and function summary diffs (`unset` inside function body).
        self.assertEqual(
            _scan(
                "export HOME; declare HOME; declare GIT_DIR=$V; "
                "declare -x $X; declare $Y=1; env -u HOME git status",
                initial_home="/home/u")[-1].executable,
            "git",
        )
        fn_unset = _scan(
            "export GIT_DIR=/r; f() { unset GIT_DIR; HOME=/x; export -z; "
            "export GIT_EXEC_PATH=/e; }; false || f; git status",
            initial_home="/home/u",
        )
        self.assertTrue(fn_unset[-1].env_is_tainted)
        self.assertEqual(fn_unset[-1].env_overrides["GIT_EXEC_PATH"], "/e")

        # `join_monotonic` home / sticky taint / changed literal value / Windows.
        jm = _scan(
            "export GIT_DIR=/a; false && export GIT_DIR=/b && export -z && "
            "HOME=/x; cd; git status",
            initial_home="/home/u",
        )
        self.assertTrue(jm[-1].cwd_is_tainted)
        self.assertTrue(jm[-1].env_is_tainted)

        win_cond = _scan(
            "if true; then export GIT_DIR=$X; else unset git_dir; fi; git status",
            posix=False,
        )
        self.assertTrue(win_cond[-1].env_is_tainted)

        # `iter_command_segments` deep substitution cap & backtick unescape.
        deep = "echo " + "$(" * 10 + "echo hi" + ")" * 10
        for st, txt in iter_command_segments(deep):
            self.assertEqual(deep[st:st + len(txt)], txt)
        esc_bt = 'echo "`echo \\`hi\\``"; echo "$(unterm'
        for st, txt in iter_command_segments(esc_bt):
            self.assertEqual(esc_bt[st:st + len(txt)], txt)

    def test_astraea_review_regressions_1_and_4_through_11(self) -> None:
        # #1: `iter_command_segments` recurses into unquoted heredocs,
        # compound redirects, and `case` arm pattern substitutions.
        for cmd, expected in (
            ("cat <<EOF\n$(git push origin HEAD:refs/for/main)\nEOF",
             "git push origin HEAD:refs/for/main"),
            ("{ echo ok; } > $(git push origin HEAD)", "git push origin HEAD"),
            ("case $x in $(git push)) echo ok;; esac", "git push"),
        ):
            with self.subTest(cmd=cmd):
                items = list(iter_command_segments(cmd))
                for start, text in items:
                    self.assertEqual(cmd[start:start + len(text)], text)
                self.assertIn(expected, [t.strip() for _, t in items])
        # Quoted heredoc must NOT extract substitutions in `iter_command_segments`.
        q_items = list(iter_command_segments("cat <<'EOF'\n$(git push)\nEOF"))
        self.assertEqual([t for _, t in q_items], ["cat <<'EOF'"])

        # #4: `perl -M strict` / `perl -m strict` take space-separated module.
        for perl_cmd in (
                "perl -M strict -e 'system(\"git push\")'",
                "perl -m strict -e 'system(\"git push\")'",
                "echo 'system(\"git push\")' | perl -M strict",
        ):
            with self.subTest(perl_cmd=perl_cmd):
                segs = _scan(perl_cmd)
                self.assertTrue(any(s.is_indirect_exec for s in segs), msg=segs)
        self.assertFalse(_scan("perl -m strict script.pl")[0].is_indirect_exec)

        # #5: `pwsh -File=-` reads stdin rather than a disk file.
        for pwsh_cmd in (
                "pwsh -File=- <<< 'git push'",
                "echo 'git push' | pwsh -File=-",
                "pwsh -file=- arg1 <<< 'git push'",
        ):
            with self.subTest(pwsh_cmd=pwsh_cmd):
                segs = _scan(pwsh_cmd)
                self.assertTrue(any(s.is_indirect_exec for s in segs), msg=segs)
        self.assertFalse(_scan("pwsh -File=script.ps1")[0].is_indirect_exec)

        # #6: `[[ ... ]]` and `(( ... ))` own trailing compound redirects.
        for comp_cmd in (
                "{ bash; }; [[ -t 0 ]] <<< 'git push'",
                "if true; then bash; fi; (( 1 )) <<< 'git push'",
        ):
            with self.subTest(comp_cmd=comp_cmd):
                segs = _scan(comp_cmd)
                self.assertNotIn("git", [s.executable for s in segs])
                bash_seg = [s for s in segs if s.executable == "bash"][0]
                self.assertFalse(bash_seg.is_indirect_exec)

        # #7: Function summaries track mutations against a clean baseline.
        fn_env = _scan(
            "export GIT_SSH_COMMAND=evil; "
            "f() { export GIT_SSH_COMMAND=evil; }; "
            "unset GIT_SSH_COMMAND; f; git push",
            cwd="/ws",
        )
        self.assertEqual(fn_env[-1].env_overrides.get("GIT_SSH_COMMAND"),
                         "evil")
        assert fn_env[-1].parsed_git is not None
        self.assertTrue(fn_env[-1].parsed_git.has_unsafe_config_override)

        fn_cwd = _scan(
            "cd /evil; f() { cd /evil; }; cd /safe; f; git push",
            cwd="/ws",
        )
        self.assertEqual(fn_cwd[-1].command_cwd, "/evil")

        # #8: Appending to an already-dynamic env var preserves dynamic taint.
        dyn_app = _scan(
            "export GIT_DIR=/a; "
            "if false; then export GIT_DIR=/b; fi; "
            "export GIT_DIR+=/c; git status",)
        self.assertTrue(dyn_app[-1].env_is_tainted)
        self.assertIn("GIT_DIR", dyn_app[-1].dynamic_env_vars)

        # #9: `apply_func_effects` case-folds `env_overrides` under `posix=False`.
        win_fn = _scan(
            "git_dir=/a; f() { export GIT_DIR=/b; }; f; git status",
            posix=False,
        )
        self.assertEqual(dict(win_fn[-1].env_overrides), {"GIT_DIR": "/b"})
        self.assertFalse(win_fn[-1].env_is_tainted)

        # #10: Overflow placeholder includes configured `max_depth`.
        ov_segs = _scan("{ } <<EOF\n$(echo hi)\nEOF", max_depth=0)
        self.assertEqual(len(ov_segs), 1)
        self.assertIn("0", ov_segs[0].indirect_exec_reasons[0])

        # #11a: `and_or_baselines` joins on `||` transition while keeping chain.
        or_env = _scan(
            "export GIT_SSH_COMMAND=evil; "
            "false && unset GIT_SSH_COMMAND || git push",)
        self.assertEqual(or_env[-1].env_overrides.get("GIT_SSH_COMMAND"),
                         "evil")
        self.assertTrue(or_env[-1].env_is_tainted)
        assert or_env[-1].parsed_git is not None
        self.assertTrue(or_env[-1].parsed_git.has_unsafe_config_override)

        or_cwd = _scan('cd "$EVIL"; false && cd /safe || git push', cwd="/ws")
        self.assertTrue(or_cwd[-1].cwd_is_tainted)

        # #11b: Subshell ending `;`-terminated `&&` chain drains baseline.
        sub_and = _scan(
            "cd /a; true && (echo x); cd /b; git status",
            cwd="/ws",
        )
        self.assertEqual(sub_and[-1].command_cwd, "/b")
        self.assertFalse(sub_and[-1].cwd_is_tainted)

        sub_and2 = _scan(
            "cd /a; false && cd /bad && (echo x); (git status)",
            cwd="/ws",
        )
        self.assertTrue(sub_and2[-1].cwd_is_tainted)

        # #12: `set_tracked_var` does not record `deleted_env` in func summaries.
        for fn_body in (
                'if false; then export GIT_SSH_COMMAND="$X"; fi',
                "if false; then export GIT_SSH_COMMAND+=x; fi",
        ):
            with self.subTest(fn_body=fn_body):
                fn_keep = _scan(
                    f"export GIT_SSH_COMMAND=evil; f() {{ {fn_body}; }}; "
                    "f; git push",)
                self.assertEqual(
                    fn_keep[-1].env_overrides.get("GIT_SSH_COMMAND"), "evil")
                self.assertTrue(fn_keep[-1].env_is_tainted)
                assert fn_keep[-1].parsed_git is not None
                self.assertTrue(
                    fn_keep[-1].parsed_git.has_unsafe_config_override)

        fn_real_unset = _scan(
            "export GIT_SSH_COMMAND=evil; f() { unset GIT_SSH_COMMAND; }; "
            "f; git push",)
        self.assertNotIn("GIT_SSH_COMMAND", fn_real_unset[-1].env_overrides)
        assert fn_real_unset[-1].parsed_git is not None
        self.assertFalse(
            fn_real_unset[-1].parsed_git.has_unsafe_config_override)

        # #13: `||` transition immediately after a subshell joins baseline.
        for sub_or_cmd in (
                "export GIT_SSH_COMMAND=evil; "
                "false && unset GIT_SSH_COMMAND && (echo x) || git push",
                "export GIT_SSH_COMMAND=evil; "
                "false && unset GIT_SSH_COMMAND && (echo x) || "
                "unset GIT_SSH_COMMAND || git push",
        ):
            with self.subTest(sub_or_cmd=sub_or_cmd):
                sub_or_env = _scan(sub_or_cmd)
                self.assertEqual(
                    sub_or_env[-1].env_overrides.get("GIT_SSH_COMMAND"), "evil")
                self.assertTrue(sub_or_env[-1].env_is_tainted)
                assert sub_or_env[-1].parsed_git is not None
                self.assertTrue(
                    sub_or_env[-1].parsed_git.has_unsafe_config_override)

        sub_or_cwd = _scan(
            'cd "$EVIL"; false && cd /safe && (echo x) || git push',
            cwd="/ws",
        )
        self.assertTrue(sub_or_cwd[-1].cwd_is_tainted)

    def test_is_stdin_fd_and_scan_normalized_shell_segments(self) -> None:
        self.assertTrue(is_stdin_fd(None, False))
        self.assertFalse(is_stdin_fd("", False))
        self.assertTrue(is_stdin_fd("0", False))
        self.assertTrue(is_stdin_fd("000", False))
        # Exceeds CPython's default 4300-digit `int()` conversion cap.
        self.assertTrue(is_stdin_fd("0" * 5000, False))
        self.assertFalse(is_stdin_fd("0" * 5000 + "1", False))
        self.assertFalse(is_stdin_fd("٠", False))
        self.assertFalse(is_stdin_fd("0", True))
        self.assertFalse(is_stdin_fd("1", False))

        empty_scan = scan_normalized_shell_segments("", initial_cwd="/ws")
        self.assertIsInstance(empty_scan, ShellSegmentScan)
        self.assertEqual(empty_scan.segments, ())
        self.assertIsNone(empty_scan.lex_result)
        self.assertIsNone(empty_scan.scope_map)
        self.assertEqual(empty_scan.nested_compound_redirects, ())
        self.assertFalse(empty_scan.nested_has_lex_errors)

        for cmd in (
                "bash -c -e 'if true; then echo x; fi > out.txt'",
                "{ bash; } <<'EOF'\nif true; then echo x; fi > out.txt\nEOF",
                "bash -c 'echo $(if true; then echo x; fi > out.txt)'",
                "echo $(if true; then echo x; fi > out.txt)",
        ):
            with self.subTest(cmd=cmd):
                sc = scan_normalized_shell_segments(cmd, initial_cwd="/ws")
                self.assertIsNotNone(sc.lex_result)
                self.assertIsNotNone(sc.scope_map)
                self.assertTrue(sc.nested_compound_redirects)
                self.assertEqual(
                    sc.nested_compound_redirects[0].operator,
                    ">",
                )

        bad_nested = scan_normalized_shell_segments(
            'bash -c "echo \'unterminated"', initial_cwd="/ws")
        self.assertTrue(bad_nested.nested_has_lex_errors)


if __name__ == "__main__":
    unittest.main()
