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
"""Standalone unit tests for `commands.harness.commit_stdin_redirects` (b2)."""

from __future__ import annotations

from pathlib import Path
import unittest

from commands.harness import commit_stdin_blocks, commit_stdin_redirects
from commands.harness.commit_stdin_redirects import (
    classify_posix_fd_path,
    decode_unquoted_heredoc,
    extract_stdin_payload,
    has_prior_exec_stdin_redirect,
    split_enclosing_compound_redirects,
)
from core import architecture_policies as ap
from core.shell_lexer import lex_shell_command
from core.shell_segments import scan_normalized_shell_segments


def _git_seg(cmd: str):
    """Returns `(seg_idx, seg, scan)` for the first `git` command in `cmd`."""
    scan = scan_normalized_shell_segments(cmd)
    for idx, seg in enumerate(scan.segments):
        if seg.executable == "git":
            return (idx, seg, scan)
    raise AssertionError(f"no git segment in {cmd!r}")


class CommitStdinRedirectsUnitTest(unittest.TestCase):
    """Covers `commit_stdin_redirects` + `commit_stdin_blocks` (layers a1/a2/b2)."""

    def test_pure_zero_io_modules(self) -> None:
        for mod, rel in (
            (commit_stdin_blocks,
             "src/commands/harness/commit_stdin_blocks.py"),
            (commit_stdin_redirects,
             "src/commands/harness/commit_stdin_redirects.py"),
        ):
            self.assertTrue(mod.__PURE_ZERO_IO__)
            src = Path(mod.__file__).resolve().read_text(encoding="utf-8")
            self.assertEqual(ap.validate_pure_zero_io_module(src, rel), [])

    def test_classify_posix_fd_path_magic_symlinks_and_empty_cwd(self) -> None:
        self.assertEqual(classify_posix_fd_path("/dev/stdin", "/tmp"), "stdin")
        self.assertEqual(classify_posix_fd_path("/dev/fd/0", "/tmp"), "stdin")
        self.assertEqual(classify_posix_fd_path("/proc/self/fd/0", "/tmp"),
                         "stdin")
        self.assertEqual(
            classify_posix_fd_path("/proc/thread-self/fd/0", "/tmp"), "stdin")
        self.assertEqual(
            classify_posix_fd_path("/proc/self/root/dev/stdin", "/tmp"),
            "stdin")
        self.assertEqual(
            classify_posix_fd_path("/proc/thread-self/root/dev/fd/0", "/tmp"),
            "stdin")
        self.assertEqual(
            classify_posix_fd_path("/proc/self/root/proc/self/fd/0", "/tmp"),
            "stdin")
        self.assertEqual(
            classify_posix_fd_path("/proc/self/root/dev/fd/4", "/tmp"), "fd")
        self.assertEqual(
            classify_posix_fd_path("/proc/self/root/proc/self/root/dev/fd/4",
                                   "/tmp"), "fd")
        self.assertEqual(
            classify_posix_fd_path("/proc/123/root/dev/stdin", "/tmp"), "fd")
        self.assertEqual(
            classify_posix_fd_path("/proc/self/task/99/fd/4", "/tmp"), "fd")
        self.assertEqual(
            classify_posix_fd_path("/proc/thread-self/task/99/fd/0", "/tmp"),
            "fd")
        self.assertEqual(
            classify_posix_fd_path("/proc/1234/task/5/fd/3", "/tmp"), "fd")
        self.assertEqual(
            classify_posix_fd_path("/proc/1234/task/1234/root/dev/fd/4",
                                   "/tmp"), "fd")
        self.assertEqual(
            classify_posix_fd_path("/proc/1234/task/1234/root/dev/stdin",
                                   "/tmp"), "fd")
        self.assertEqual(
            classify_posix_fd_path("/proc/self/task/99/root/dev/fd/4", "/tmp"),
            "fd")
        self.assertEqual(
            classify_posix_fd_path("/proc/self/task/99/root/dev/stdin", "/tmp"),
            "fd")
        self.assertEqual(
            classify_posix_fd_path("/proc/thread-self/task/99/root/dev/fd/0",
                                   "/tmp"), "fd")
        self.assertEqual(
            classify_posix_fd_path(
                "/proc/self/task/99/root/proc/self/task/99/root/dev/fd/4",
                "/tmp"), "fd")
        self.assertEqual(
            classify_posix_fd_path("proc/1234/task/1234/root/dev/fd/4", "/"),
            "fd")
        self.assertEqual(classify_posix_fd_path("/proc/self/cwd/stdin", "/tmp"),
                         "fd")
        self.assertEqual(
            classify_posix_fd_path("/proc/self/task/99/cwd/stdin", "/tmp"),
            "fd")
        self.assertEqual(
            classify_posix_fd_path("/proc/self/task/99/cwd", "/tmp"), "fd")
        self.assertEqual(
            classify_posix_fd_path("/proc/1234/task/5/cwd/dev/stdin", "/tmp"),
            "fd")
        self.assertEqual(
            classify_posix_fd_path("/proc/thread-self/task/7/cwd/msg.txt",
                                   "/tmp"), "fd")
        self.assertIsNone(
            classify_posix_fd_path("/proc/1234/task/1234/root/tmp/msg.txt",
                                   "/tmp"))
        self.assertEqual(classify_posix_fd_path("/dev/stdout", "/tmp"), "fd")
        self.assertEqual(classify_posix_fd_path("/dev/stderr", "/tmp"), "fd")
        # Relative path with empty `base_cwd` must NOT synthesize `/dev/stdin`.
        self.assertIsNone(classify_posix_fd_path("dev/stdin", ""))
        self.assertEqual(classify_posix_fd_path("dev/stdin", "/"), "stdin")
        self.assertIsNone(classify_posix_fd_path("C:\\msg.txt", "/tmp"))
        self.assertIsNone(classify_posix_fd_path("/tmp/msg.txt", "/tmp"))
        # Deeply nested `/proc/*/root` chains fail closed.
        deep = "/proc/self/root" * 17 + "/tmp/msg.txt"
        self.assertEqual(classify_posix_fd_path(deep, "/tmp"), "fd")

    def test_split_enclosing_compound_redirects_piped_blocks(self) -> None:
        for cmd in (
                "echo ok | { true; git commit -F -; } <<< 'wip'",
                "echo ok | (true; git commit -F -) <<< 'wip'",
                "echo ok | if true; then git commit -F -; fi <<< 'wip'",
                "echo ok | for i in 1; do git commit -F -; done <<< 'wip'",
                "echo ok | while true; do git commit -F -; break; done <<< 'wip'",
                "echo ok | case x in x) git commit -F -;; esac <<< 'wip'",
                "echo ok | ! { true; git commit -F -; } <<< 'wip'",
                "echo ok | time -p { true; git commit -F -; } <<< 'wip'",
        ):
            with self.subTest(cmd=cmd):
                _, seg, sc = _git_seg(cmd)
                assert sc.lex_result is not None and sc.scope_map is not None
                pre, post = split_enclosing_compound_redirects(
                    seg, sc.lex_result, sc.scope_map)
                body, label, err = extract_stdin_payload(
                    (*post, *seg.redirects),
                    outer_redirects=pre,
                    piped_stdin=seg.piped_from_previous,
                )
                self.assertIsNone(err)
                self.assertEqual(label, "herestring")
                self.assertEqual(body, "wip")

        # Outer `3<<< 'wip'` stays pre-pipe, inner `0<&3` stays post-pipe.
        _, seg, sc = _git_seg(
            "{ echo x | { true; git commit -F -; } 0<&3; } 3<<< 'wip'")
        assert sc.lex_result is not None and sc.scope_map is not None
        pre, post = split_enclosing_compound_redirects(seg, sc.lex_result,
                                                       sc.scope_map)
        self.assertEqual(len(pre), 1)
        self.assertEqual(len(post), 1)
        body, label, err = extract_stdin_payload(
            (*post, *seg.redirects),
            outer_redirects=pre,
            piped_stdin=seg.piped_from_previous,
        )
        self.assertEqual((body, label, err), ("wip", "herestring", None))

        # Pipe directly before `git` keeps enclosing block redirect in pre_pipe.
        _, seg2, sc2 = _git_seg("{ echo ok | git commit -F -; } <<< 'wip'")
        assert sc2.lex_result is not None and sc2.scope_map is not None
        pre2, post2 = split_enclosing_compound_redirects(
            seg2, sc2.lex_result, sc2.scope_map)
        self.assertEqual(len(pre2), 1)
        self.assertEqual(post2, ())
        self.assertEqual(
            extract_stdin_payload(
                (*post2, *seg2.redirects),
                outer_redirects=pre2,
                piped_stdin=seg2.piped_from_previous,
            ),
            (None, None, None),
        )

    def test_extract_stdin_payload_errors_and_tilde(self) -> None:
        # Distinct messages for unterminated vs dynamic heredoc and missing word.
        unterm_hd = lex_shell_command(
            "git commit -F - <<'EOF'\nwip").commands[0]
        _, _, err_u = extract_stdin_payload(unterm_hd.redirects)
        self.assertIsNotNone(err_u)
        assert err_u is not None
        self.assertIn("unterminated heredoc", err_u)
        self.assertNotIn("dynamic", err_u)

        dyn_hd = lex_shell_command(
            "git commit -F - <<EOF\n$DYN\nEOF\n").commands[0]
        _, _, err_d = extract_stdin_payload(dyn_hd.redirects)
        self.assertIsNotNone(err_d)
        assert err_d is not None
        self.assertIn("dynamic heredoc", err_d)

        missing_hd = lex_shell_command("git commit -F - <<").commands[0]
        _, _, err_m = extract_stdin_payload(missing_hd.redirects)
        self.assertIsNotNone(err_m)
        assert err_m is not None
        self.assertIn("missing heredoc", err_m)

        # Auto-allocated `{fd}` and `>&$FD` do NOT claim literal `'<&'`.
        var_fd = lex_shell_command("git commit -F - {fd}<<<'wip'").commands[0]
        _, _, err_v = extract_stdin_payload(var_fd.redirects)
        self.assertIsNotNone(err_v)
        assert err_v is not None
        self.assertIn("auto-allocated variable fd", err_v)
        self.assertNotIn("'<&'", err_v)

        gt_dyn = lex_shell_command("git commit -F - 0>&$FD").commands[0]
        _, _, err_g = extract_stdin_payload(gt_dyn.redirects)
        self.assertIsNotNone(err_g)
        assert err_g is not None
        self.assertIn(">&", err_g)

        # Unquoted tilde herestrings fail closed; quoted `~` stays allowed.
        for bad_hs in ("git commit -F - <<< ~", "git commit -F - <<< ~/msg",
                       "git commit -F - <<< ~+"):
            with self.subTest(bad_hs=bad_hs):
                rd = lex_shell_command(bad_hs).commands[0].redirects
                _, _, err_t = extract_stdin_payload(rd)
                self.assertIsNotNone(err_t, msg=bad_hs)
                assert err_t is not None
                self.assertIn("tilde", err_t)
        for ok_hs in ('git commit -F - <<< "~"', "git commit -F - <<< '~'",
                      r"git commit -F - <<< \~"):
            with self.subTest(ok_hs=ok_hs):
                rd = lex_shell_command(ok_hs).commands[0].redirects
                body, label, err_t = extract_stdin_payload(rd)
                self.assertIsNone(err_t)
                self.assertEqual((body, label), ("~", "herestring"))

        self.assertEqual(
            decode_unquoted_heredoc("a\\\nb\\$c\\`d\\\\e"),
            "ab$c`d\\e",
        )

    def test_has_prior_exec_stdin_redirect_compound_func_and_loop(self) -> None:
        for cmd in (
                "exec 3<<< 'wip'; { git commit -F -; } <&3",
                "exec 3<<< 'wip'; (git commit -F -) <&3",
                "exec 3<<< 'wip'; { git commit -F - <&4; } 4<&3",
                "exec 0<<< 'wip'; { echo ok | git commit -F - <&3; } 3<&0",
                "exec 3<<< 'wip'; echo ok | { git commit -F -; } <&3",
                "f() { git commit -F -; }; exec 0<<< 'wip'; f",
                "for i in 1 2; do git commit -F -; exec 0<<< 'wip'; done",
                "{ exec 0<<< 'wip'; git commit -F -; } <<< 'valid'",
        ):
            with self.subTest(blocked_cmd=cmd):
                idx, seg, sc = _git_seg(cmd)
                assert sc.lex_result is not None and sc.scope_map is not None
                pre, post = split_enclosing_compound_redirects(
                    seg, sc.lex_result, sc.scope_map)
                self.assertTrue(
                    has_prior_exec_stdin_redirect(
                        idx,
                        seg,
                        sc.segments,
                        pre_pipe=pre,
                        post_pipe=post,
                        lex_result=sc.lex_result,
                    ),
                    msg=cmd,
                )

        # Prior `exec 0<<<` overridden by enclosing block's own `<<< 'valid'`.
        for ok_cmd in (
                "exec 0<<< 'wip'; { git commit -F -; } <<< 'valid'",
                "exec 3<&-; git commit -F - <&3",
                "exec 3>/dev/null; git commit -F -",
                "f() { git commit -F - <<< 'valid'; }; exec 0<<< 'wip'; f",
        ):
            with self.subTest(ok_cmd=ok_cmd):
                idx, seg, sc = _git_seg(ok_cmd)
                assert sc.lex_result is not None and sc.scope_map is not None
                pre, post = split_enclosing_compound_redirects(
                    seg, sc.lex_result, sc.scope_map)
                self.assertFalse(
                    has_prior_exec_stdin_redirect(
                        idx,
                        seg,
                        sc.segments,
                        pre_pipe=pre,
                        post_pipe=post,
                        lex_result=sc.lex_result,
                    ),
                    msg=ok_cmd,
                )


if __name__ == "__main__":
    unittest.main()
