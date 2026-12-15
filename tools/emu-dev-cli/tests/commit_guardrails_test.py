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
"""Unit tests for fail-closed, dialect-aware `git commit` guardrails."""

from __future__ import annotations

import ast
import importlib
import inspect
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from commands.harness import (
    commit_flag_parser,
    commit_guardrails,
    commit_path_analysis,
    commit_stdin_redirects,
    git_global_scan,
    guardrails,
)
from commands.harness.commit_flag_parser import (
    append_commit_trailers,
    extract_commit_sub_tokens,
    extract_simple_var_name,
    parse_commit_flag_tokens,
    validate_commit_trailers,
)
from commands.harness.commit_path_analysis import (
    base_var_name,
    has_home_mutation,
    has_ifs_mutation,
    resolve_commit_path,
    token_assignment_has_unquoted_tilde,
    token_has_unquoted_tilde_prefix,
    wrapper_prefix_tokens,
)
from commands.harness.commit_stdin_redirects import (
    classify_posix_fd_path,
    decode_unquoted_heredoc,
    extract_stdin_payload,
)
from commands.harness.commit_write_check import has_unquoted_brace_expansion
from commands.harness.git_global_scan import scan_git_global_tokens
from commands.harness.upload_sibling_policy import token_is_dynamic
from core import architecture_policies as ap
from core.shell_lexer import lex_shell_command
from core.shell_segments import scan_normalized_shell_segments
from lib.commit_dialects import CommitDialect, get_dialect_spec
from testlib.commit_fixtures import (
    UNIVERSAL_FORBIDDEN_TRAILERS,
    make_remote_git_dir,
    sample_restricted_codename,
)

VALID_AEMU_MSG = ("feat(harness): Add commit flag table checks\n\n"
                  "Route commit guardrails through structured tokens.\n\n"
                  "Bug: 485291270\n"
                  "Test: unittest\n"
                  "Change-Id: I1234567890abcdef1234567890abcdef12345678\n")

VALID_STUDIO_MSG = ("[Pairing] Add commit dialect checks\n\n"
                    "Route commit guardrails through shared dialect specs.\n\n"
                    "Bug: 485291270\n"
                    "Test: bazel test //tools/base/...\n")

VALID_PLATFORM_MSG = ("[Goldfish] Guard commit message formatting\n\n"
                      "Enforce dialect rules on commit targets.\n\n"
                      "Bug: 485291270\n"
                      "Test: m\n")

_FORBIDDEN_KEY_PREFIX = "TA" + "G"
_FORBIDDEN_TRAILER = f"{_FORBIDDEN_KEY_PREFIX}=agy"
_UNSET_VAR = "EMU_DEV_CLI_COMMIT_GUARDRAIL_UNSET_TEST_VAR"
_TEST_ENV_VAR = "EMU_DEV_CLI_COMMIT_GUARDRAIL_TEST_FILE"


def _lex_args(command: str):
    """Returns `ShellToken` arg tuple for the first top-level command span."""
    return lex_shell_command(command).commands[0].word_tokens[1:]


class CommitFlagParserTest(unittest.TestCase):
    """Covers `commands.harness.commit_flag_parser` and shared pure helpers."""

    def test_commit_flag_parser_is_pure_zero_io(self) -> None:
        for mod, rel_path in (
            (commit_flag_parser, "src/commands/harness/commit_flag_parser.py"),
            (commit_stdin_redirects,
             "src/commands/harness/commit_stdin_redirects.py"),
        ):
            self.assertTrue(mod.__PURE_ZERO_IO__)
            source = Path(mod.__file__).resolve().read_text(encoding="utf-8")
            self.assertEqual(ap.validate_pure_zero_io_module(source, rel_path),
                             [])
        def _is_type_checking_if(node: ast.stmt) -> bool:
            if not isinstance(node, ast.If):
                return False
            test = node.test
            return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING")

        runtime_mods: list[str] = []
        for mod in (commit_flag_parser, commit_stdin_redirects):
            tree = ast.parse(
                Path(mod.__file__).resolve().read_text(encoding="utf-8"))
            for top in tree.body:
                roots = top.orelse if _is_type_checking_if(top) else [top]
                for root in roots:
                    for node in ast.walk(root):
                        if isinstance(node, ast.ImportFrom) and node.module:
                            if node.module.split(".", 1)[0] in ("commands",
                                                                "core", "lib"):
                                runtime_mods.append(node.module)
                        elif isinstance(node, ast.Import):
                            for alias in node.names:
                                if alias.name.split(".",
                                                    1)[0] in ("commands",
                                                              "core", "lib"):
                                    runtime_mods.append(alias.name)
        self.assertIn("commands.harness.git_global_scan", runtime_mods)
        self.assertTrue(git_global_scan.__PURE_ZERO_IO__)
        for mod_name in runtime_mods:
            mod = importlib.import_module(mod_name)
            self.assertTrue(
                getattr(mod, "__PURE_ZERO_IO__", False),
                msg=f"{mod_name!r} imported by pure commit helper lacks "
                "__PURE_ZERO_IO__ = True",
            )
        self.assertNotIn("STDIN_REDIRECT_OPS", commit_flag_parser.__all__)
        self.assertNotIn("TRAILER_LINE_RE", commit_flag_parser.__all__)
        self.assertNotIn("raw_value_has_unquoted_tilde",
                         commit_path_analysis.__all__)

    def test_dynamic_and_simple_var_helpers(self) -> None:
        args = _lex_args('git literal "dbl" $VAR ${VAR} "$VAR" "${VAR}" '
                         '$VAR/sub "${VAR:-x}" $(id) "$A$B" ""$VAR "$@"')
        self.assertFalse(token_is_dynamic(args[0]))
        self.assertFalse(token_is_dynamic(args[1]))
        self.assertTrue(token_is_dynamic(args[2]))
        self.assertEqual(extract_simple_var_name(args[2]), "VAR")
        self.assertEqual(extract_simple_var_name(args[3]), "VAR")
        self.assertEqual(extract_simple_var_name(args[4]), "VAR")
        self.assertEqual(extract_simple_var_name(args[5]), "VAR")
        for complex_tok in args[6:]:
            self.assertIsNone(extract_simple_var_name(complex_tok))

        unterm = _lex_args('git "unterminated')[0]
        self.assertTrue(token_is_dynamic(unterm))
        self.assertIsNone(extract_simple_var_name(unterm))

        nul_tok = _lex_args(r"git $'ok\x00bad'")[0]
        self.assertTrue(token_is_dynamic(nul_tok))
        self.assertIsNone(extract_simple_var_name(nul_tok))

    def test_append_trailers_matches_interpret_trailers_layout(self) -> None:
        self.assertEqual(append_commit_trailers("subject", ()), "subject")
        self.assertEqual(
            append_commit_trailers("   \n", ("Bug: 1",)),
            "Bug: 1",
        )
        self.assertEqual(
            append_commit_trailers("subject\r\n", ("Bug: 1",)),
            "subject\n\nBug: 1",
        )
        self.assertEqual(
            append_commit_trailers(
                "gfxstream: Fix build error",
                ("Signed-off-by: Alice <a@b.com>",),
            ),
            "gfxstream: Fix build error\n\nSigned-off-by: Alice <a@b.com>",
        )
        self.assertEqual(
            append_commit_trailers(
                "feat(core): Fix env\n\nFOO=bar",
                ("Bug: 123", "Test: unit"),
            ),
            "feat(core): Fix env\n\nFOO=bar\n\nBug: 123\nTest: unit",
        )
        self.assertEqual(
            append_commit_trailers(
                "feat(core): Fix env\n\nMy_Key: bar",
                ("Test: unit",),
            ),
            "feat(core): Fix env\n\nMy_Key: bar\n\nTest: unit",
        )
        self.assertEqual(
            append_commit_trailers(
                "feat(core): Fix env\n\nNote line\nBug: 1",
                ("Test: unit",),
            ),
            "feat(core): Fix env\n\nNote line\nBug: 1\n\nTest: unit",
        )
        self.assertEqual(
            append_commit_trailers("subject\n\nBug: 1\n", ("Test: unit",)),
            "subject\n\nBug: 1\nTest: unit",
        )
        self.assertEqual(
            append_commit_trailers(
                "subject\n\nBug: 1\n  folded continuation\n",
                ("Test: unit",),
            ),
            "subject\n\nBug: 1\n  folded continuation\nTest: unit",
        )
        self.assertEqual(
            decode_unquoted_heredoc("TA\\\nG=agy\n\\$x \\`y \\\\z \\q"),
            f"{_FORBIDDEN_TRAILER}\n$x `y \\z \\q",
        )

    def test_validate_commit_trailers_uses_dialect_spec(self) -> None:
        studio_spec = get_dialect_spec(CommitDialect.STUDIO_BRACKET)
        norm, errs = validate_commit_trailers(
            (
                "Bug=123",
                f"{_FORBIDDEN_KEY_PREFIX.lower()}=agy",
                "Flag: EXEMPT",
                "freeform note",
            ),
            studio_spec,
        )
        self.assertEqual(
            norm,
            (
                "Bug: 123",
                f"{_FORBIDDEN_KEY_PREFIX.lower()}: agy",
                "Flag: EXEMPT",
                "freeform note",
            ),
        )
        self.assertEqual(len(errs), 2)
        self.assertIn(_FORBIDDEN_KEY_PREFIX, errs[0])
        self.assertIn("Flag:", errs[1])

        platform_spec = get_dialect_spec(CommitDialect.ANDROID_PLATFORM)
        codename = sample_restricted_codename()
        _, c_errs = validate_commit_trailers(
            (f"Notes: touches {codename}",),
            platform_spec,
        )
        self.assertEqual(len(c_errs), 1)
        self.assertIn("restricted hardware codename", c_errs[0])

    def test_extract_commit_sub_tokens(self) -> None:
        args = _lex_args(
            "git --shallow-file /tmp/s --namespace ns --attr-source HEAD "
            "-C /repo commit -m hi")
        res = extract_commit_sub_tokens(
            scan_git_global_tokens(args, is_dashed=False),
            is_dashed_commit=False,
            has_env_dir_override=False,
        )
        self.assertIsNotNone(res)
        assert res is not None
        sub_toks, has_dir = res
        self.assertTrue(has_dir)
        self.assertEqual(
            [t.unquoted_literal_value for t in sub_toks],
            ["-m", "hi"],
        )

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

        for non_match in (
                "git status",
                "git -- commit",
                "git $DYN commit",
                "git --namespace $DYN commit -m hi",
                "git --shallow-file $DYN commit -m hi",
                "git --namespace",
                "git -",
        ):
            with self.subTest(cmd=non_match):
                self.assertIsNone(
                    extract_commit_sub_tokens(
                        scan_git_global_tokens(_lex_args(non_match),
                                               is_dashed=False),
                        is_dashed_commit=False,
                        has_env_dir_override=False,
                    ))

    def test_parse_commit_flag_tokens_lifecycle(self) -> None:
        toks = _lex_args(
            "git -m old --no-message -m para1 --message=para2 "
            "-F a.txt --no-file --file=b.txt --trailer Bug=1 --no-trailer "
            "--trailer Test=unit --amend --no-amend --amend --no-edit "
            "--gpg-sign=KEY --untracked-files=no -Skey -uno "
            "-U 3 --unified=5 --inter-hunk-context 2 --help-all -- path.py")
        parsed = parse_commit_flag_tokens(toks)
        self.assertIsNone(parsed.error)
        self.assertTrue(parsed.amend)
        self.assertTrue(parsed.no_edit)
        self.assertEqual(parsed.messages, ("para1", "para2"))
        self.assertEqual([fa.literal_path for fa in parsed.file_args],
                         ["a.txt", "b.txt"])
        self.assertEqual(parsed.trailers, ("Test=unit",))

        edited = parse_commit_flag_tokens(_lex_args("git --amend --no-edit -e"))
        self.assertIsNone(edited.error)
        self.assertFalse(edited.no_edit)

        re_edit = parse_commit_flag_tokens(
            _lex_args("git --amend --no-edit --edit"))
        self.assertFalse(re_edit.no_edit)

        attached = parse_commit_flag_tokens(
            _lex_args("git -amhello -F/tmp/f.txt"))
        self.assertEqual(attached.messages, ("hello",))
        self.assertEqual([fa.literal_path for fa in attached.file_args],
                         ["/tmp/f.txt"])

    def test_parse_commit_flag_tokens_rejections(self) -> None:
        bad_cases = (
            ("git $FLAG", "dynamic"),
            ("git --bogus", "unrecognized or ambiguous"),
            ("git --detach", "unrecognized or ambiguous"),
            ("git --no-ver", "unrecognized or ambiguous"),
            ("git --h", "unrecognized or ambiguous"),
            ("git --he", "unrecognized or ambiguous"),
            ("git --hel", "unrecognized or ambiguous"),
            ("git --help=foo", "unrecognized or ambiguous"),
            ("git --amend=1", "boolean option"),
            ("git --message", "missing operand"),
            ("git -m", "missing operand"),
            ("git -F", "missing operand"),
            ("git --message $DYN", "dynamic operand"),
            ("git -m $DYN", "dynamic operand"),
            ("git -t $DYN", "dynamic operand"),
            ("git -X", "unrecognized short option"),
            ("git -F $UNSET --no-file -m ok", "shift later operands"),
            ('git -F ""$(echo x) --no-file -m ok', "dynamic operand"),
            ('git -F ""$X --no-file -m ok', "dynamic operand"),
            ('git -F "$@" --no-file -m ok', "dynamic operand"),
            ("git -- 'unterminated", "unterminated"),
        )
        for cmd, expected in bad_cases:
            with self.subTest(cmd=cmd):
                st = parse_commit_flag_tokens(_lex_args(cmd))
                self.assertIsNotNone(st.error, msg=cmd)
                assert st.error is not None
                self.assertIn(expected, st.error)

    def test_extract_stdin_payload_overrides_and_nul(self) -> None:
        hd_cmd = lex_shell_command(
            "git commit -F - 3<<'X'\nignored\nX\n").commands[0]
        self.assertEqual(extract_stdin_payload(hd_cmd.redirects),
                         (None, None, None))

        for op in ("<", "<>"):
            with self.subTest(op=op):
                ov_cmd = lex_shell_command(
                    f"git commit -F - <<'EOF' {op} other.txt\nwip\nEOF\n"
                ).commands[0]
                self.assertEqual(extract_stdin_payload(ov_cmd.redirects),
                                 (None, None, None))

        unterm_hs = lex_shell_command(
            'git commit -F - <<< "unterminated').commands[0]
        body_u, lbl_u, err_u = extract_stdin_payload(unterm_hs.redirects)
        self.assertEqual((body_u, lbl_u), (None, None))
        self.assertIsNotNone(err_u)
        assert err_u is not None
        self.assertIn("unterminated herestring", err_u)

        nul_hs = lex_shell_command(
            "git commit -F - <<< $'ok\\x00bad'").commands[0]
        body_n, lbl_n, err_n = extract_stdin_payload(nul_hs.redirects)
        self.assertEqual((body_n, lbl_n), (None, None))
        self.assertIsNotNone(err_n)
        assert err_n is not None
        self.assertIn("herestring contains a NUL byte", err_n)

    def test_guardrails_module_has_no_dynamic_sys_path_loader(self) -> None:
        self.assertFalse(hasattr(guardrails, "_load_commit_verifier"))
        self.assertIs(
            guardrails.evaluate_git_commit_command,
            commit_guardrails.evaluate_git_commit_command,
        )


class CommitGuardrailBehaviorTest(unittest.TestCase):
    """Covers fail-closed `evaluate_git_commit_command` end-to-end paths."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.aemu_repo = make_remote_git_dir(
            self.root / "aemu",
            "sso://googleplex-android/platform/hardware/google/aemu",
        )
        self.studio_repo = make_remote_git_dir(
            self.root / "studio-main" / "tools" / "base",
            "https://android.googlesource.com/platform/tools/base",
        )
        self.platform_repo = make_remote_git_dir(
            self.root / "qball" / "frameworks" / "base",
            "https://android.googlesource.com/platform/frameworks/base",
        )
        self.valid_file = self.root / "valid_aemu.txt"
        self.valid_file.write_text(VALID_AEMU_MSG, encoding="utf-8")
        self.bad_file = self.root / "bad_aemu.txt"
        self.bad_file.write_text("wip\n", encoding="utf-8")

    def _assert_allowed(
        self,
        cmd: str,
        default_cwd: Path | None = None,
        contains: str = "",
    ) -> str:
        verdict = commit_guardrails.evaluate_git_commit_command(
            cmd, default_cwd=default_cwd or self.aemu_repo)
        self.assertIsNotNone(verdict, msg=f"expected verdict for {cmd!r}")
        assert verdict is not None
        allowed, reason = verdict
        self.assertTrue(allowed, msg=f"{cmd!r} blocked: {reason}")
        if contains:
            self.assertIn(contains, reason, msg=f"{cmd!r} -> {reason}")
        return reason

    def _assert_blocked(
        self,
        cmd: str,
        reason_contains: str,
        default_cwd: Path | None = None,
    ) -> str:
        verdict = commit_guardrails.evaluate_git_commit_command(
            cmd, default_cwd=default_cwd or self.aemu_repo)
        self.assertIsNotNone(verdict, msg=f"expected verdict for {cmd!r}")
        assert verdict is not None
        allowed, reason = verdict
        self.assertFalse(allowed, msg=f"{cmd!r} allowed: {reason}")
        self.assertIn(reason_contains, reason, msg=f"{cmd!r} -> {reason}")
        return reason

    def test_non_commit_help_and_empty_commands_return_none(self) -> None:
        for cmd in (
                "",
                "git status",
                "git commit --help",
                "git commit --help-all",
                "git commit -h",
                "git commit -m wip --no-message",
                "git commit --amend --no-edit -e",
        ):
            with self.subTest(cmd=cmd):
                self.assertIsNone(
                    commit_guardrails.evaluate_git_commit_command(
                        cmd, default_cwd=self.aemu_repo))

    def test_dynamic_help_flag_bypass_is_blocked(self) -> None:
        for cmd, expected in (
            ('X=""; git commit -m "wip" -m $X -h', "dynamic operand"),
            ('X=""; git commit -m "wip" -m -- -m $X -h', "dynamic operand"),
            (
                'X=""; git --namespace -- commit -m "wip" -m $X -h',
                "dynamic operand",
            ),
            ('FLAG="-m"; git commit $FLAG -h', "dynamic or malformed"),
            ('git commit -m "wip" -X -h', "unrecognized short option"),
            ('git commit -m "wip" --amend=1 -h', "boolean option"),
        ):
            with self.subTest(cmd=cmd):
                self._assert_blocked(cmd, expected)
        for q_cmd in (
                'git --version "$X"',
                'git -v "$X"',
                'git --list-cmds=main "$X"',
        ):
            with self.subTest(q_cmd=q_cmd):
                self.assertIsNone(
                    commit_guardrails.evaluate_git_commit_command(
                        q_cmd, default_cwd=self.aemu_repo))

    def test_partial_quote_and_argv_splitting_bypasses_blocked(self) -> None:
        self._assert_blocked(
            f'git commit -m "{VALID_AEMU_MSG.strip()}" '
            '-F ""$(echo "x --no-message -m wip") --no-file',
            "dynamic operand",
        )
        self._assert_blocked(
            f'git commit -m "{VALID_AEMU_MSG.strip()}" -F "$@" --no-file',
            "dynamic operand",
        )
        self._assert_blocked(
            f'git commit -F ""$(echo "x --trailer {_FORBIDDEN_TRAILER}") '
            f'-F "{self.valid_file}"',
            "dynamic operand",
        )
        self._assert_blocked(
            f'git commit -F "$@" -F "{self.valid_file}"',
            "dynamic operand",
        )
        self._assert_blocked(
            f'git commit -F "${_UNSET_VAR}" -F "{self.valid_file}"',
            "prior '-F' path",
        )
        self._assert_blocked(
            'X=""; git $X commit -m "wip"',
            "global option or subcommand",
        )

    def test_multi_paragraph_m_trailers_and_combined_f_m(self) -> None:
        self._assert_allowed(
            "git commit -m $'feat(core): Handle multi-m\\n' "
            "-m $'Explain why.\\r\\n' "
            "--trailer 'Bug: 123' --trailer 'Test=unit'",
            contains="Verified inline",
        )
        self._assert_allowed(
            "git commit -m 'feat(core): Fix env\n\nFOO=bar' "
            "--trailer 'Bug: 123' --trailer 'Test: unit'",
            contains="Verified inline",
        )
        self._assert_allowed(
            "git commit --amend --no-edit --trailer 'Bug: 123'",
            contains="Allowed git commit --amend --no-edit",
        )
        self._assert_allowed(
            f"git commit --trailer '{_FORBIDDEN_TRAILER}' --no-trailer "
            "--amend --no-edit",
            contains="Allowed git commit --amend --no-edit",
        )
        self._assert_blocked(
            f"git commit -F {self.bad_file} --no-file "
            f"-m '{VALID_AEMU_MSG.strip()}'",
            "Subject must follow Semantic Commit format",
        )
        self._assert_blocked(
            f"git commit -F {self.bad_file} --no-file",
            "Subject must follow Semantic Commit format",
        )
        self._assert_blocked(
            f"git commit -F {self.bad_file} --no-file --amend --no-edit",
            "Subject must follow Semantic Commit format",
        )
        self._assert_blocked(
            f"git commit -F {self.bad_file} --no-fil",
            "Subject must follow Semantic Commit format",
        )
        self._assert_blocked(
            "git commit -F - --no-file <<< 'wip'",
            "Subject must follow Semantic Commit format",
        )
        self._assert_blocked(
            f'git commit -F "{self.valid_file}" -m "wip"',
            "Subject must follow Semantic Commit format",
        )
        self._assert_blocked(
            f'git commit -F "{self.bad_file}" -m "{VALID_AEMU_MSG.strip()}"',
            "Subject must follow Semantic Commit format",
        )
        self._assert_allowed(
            f'git commit -F "{self.valid_file}" -m "{VALID_AEMU_MSG.strip()}"',
            contains="Verified inline",
        )
        self._assert_blocked(
            f"git commit --amend --no-edit --trailer '{_FORBIDDEN_TRAILER}'",
            _FORBIDDEN_KEY_PREFIX,
        )
        self._assert_blocked(
            f"git commit --trailer 'Bug: 1\n{_FORBIDDEN_TRAILER}' "
            "--amend --no-edit",
            _FORBIDDEN_KEY_PREFIX,
        )
        codename = sample_restricted_codename()
        self._assert_blocked(
            f'git -C "{self.platform_repo}" commit --amend --no-edit '
            f'--trailer "Notes: touches {codename}"',
            "restricted hardware codename",
        )
        self._assert_blocked(
            f'git -C "{self.studio_repo}" commit --amend --no-edit '
            '--trailer "Flag: EXEMPT"',
            "Flag:",
        )

    def test_dashed_binary_nested_shell_and_multi_segment(self) -> None:
        self._assert_allowed(
            f'git-commit -m "{VALID_STUDIO_MSG}"',
            default_cwd=self.studio_repo,
        )
        self._assert_allowed(f"bash -c 'git commit -F {self.valid_file}'",)
        self._assert_allowed(
            f'git commit -m "{VALID_PLATFORM_MSG}"',
            default_cwd=self.platform_repo,
        )
        self._assert_blocked(
            f'git commit -F "{self.valid_file}" && git commit -m "wip"',
            "Subject must follow Semantic Commit format",
        )
        self._assert_allowed(
            f'git commit -F "{self.valid_file}" && '
            f'git -C "{self.studio_repo}" commit -m "{VALID_STUDIO_MSG}"',)
        self._assert_blocked(
            f'sudo git commit -m "{VALID_AEMU_MSG}"',
            "unsafe wrapper",
        )
        self._assert_blocked(
            'echo "$(git commit -m wip)"',
            "Subject must follow Semantic Commit format",
        )

    def test_windows_cd_slash_d_shadow_recovery(self) -> None:
        msg_name = "win_msg.txt"
        (self.studio_repo / msg_name).write_text(VALID_STUDIO_MSG,
                                                 encoding="utf-8")
        self._assert_allowed(
            f'cd /d "{self.studio_repo}" && git commit -F {msg_name}',
            default_cwd=self.root,
            contains="Android Studio Bracket",
        )

    def test_fail_closed_dynamic_flags_and_operands(self) -> None:
        cases = (
            ('FLAG="-m"; git commit "$FLAG" "wip"', "dynamic or malformed"),
            ('git commit -t"$E" -m "ok"', "dynamic or malformed"),
            ('git commit -u$E -m "ok"', "dynamic or malformed"),
            ('git commit --cleanup=$E -m "ok"', "dynamic or malformed"),
            ('git commit --author $E -m "ok"', "dynamic operand"),
            (f'git commit "$UNSET"--trailer={_FORBIDDEN_TRAILER}',
             "dynamic or malformed"),
            ('git commit -F"$UNSET"', "dynamic or malformed"),
            ('git commit --file="$UNSET"', "dynamic or malformed"),
            (f"git commit -F ${_UNSET_VAR} bad.txt", "shift later operands"),
            (
                f'git commit -F ${_UNSET_VAR} -F "{self.valid_file}"',
                "shift later operands",
            ),
            (
                f'git commit -F "${_UNSET_VAR}" -m "{VALID_AEMU_MSG}"',
                "unresolved",
            ),
            (
                f'env -i git commit -F ${_UNSET_VAR}',
                "env-clearing wrapper",
            ),
            (
                f'exec -c git commit -F ${_UNSET_VAR}',
                "env-clearing wrapper",
            ),
            (
                f'bash -c \'git commit -F "${_UNSET_VAR}"\'',
                "nested shell",
            ),
            (
                f'git -c core.hooksPath=/tmp/h commit -F "{self.valid_file}"',
                "hooksPath",
            ),
        )
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(_UNSET_VAR, None)
            for cmd, expected in cases:
                with self.subTest(cmd=cmd):
                    self._assert_blocked(cmd, expected)

    def test_var_resolution_fail_closed_on_mutations_and_control_flow(
        self,) -> None:
        cases = (
            (
                f'i\\\nf true; then MSG="{self.valid_file}"; fi; '
                'git commit -F "$MSG"',
                "control flow",
            ),
            (
                f'MSG="{self.valid_file}"; true & git commit -F "$MSG"',
                "control flow",
            ),
            (
                'exec {MSG}>/dev/null; git commit -F "$MSG"',
                "auto-allocated fd variable",
            ),
            (
                f'echo "${{MSG:={self.bad_file}}}"; git commit -F "$MSG"',
                "dynamic expansion",
            ),
            (
                f'{{ cat >/dev/null; }} <<< "${{MSG:={self.bad_file}}}" && '
                'git commit -F "$MSG"',
                "dynamic expansion",
            ),
            (
                f'(( X = 1 )); MSG="{self.valid_file}"; git commit -F "$MSG"',
                "compound header",
            ),
            (
                f'MSG="{self.valid_file}"; MSG="{self.bad_file}"; '
                'git commit -F "$MSG"',
                "ambiguous",
            ),
            (
                f'git commit -F "$MSG"; MSG="{self.valid_file}"',
                "reassigned or mutated",
            ),
            (
                f'MSG="{self.valid_file}"; MSG+=""; git commit -F "$MSG"',
                "reassigned",
            ),
            (
                f'false || MSG="{self.valid_file}"; git commit -F "$MSG"',
                "reassigned",
            ),
            (
                f'false && MSG="{self.valid_file}"; git commit -F "$MSG"',
                "ambiguous",
            ),
            (
                f'MSG="{self.valid_file}" && false || git commit -F "$MSG"',
                "ambiguous",
            ),
            (
                f'export MSG="{self.valid_file}"; git commit -F "$MSG"',
                "mutating shell builtin",
            ),
            (
                'read -r MSG; git commit -F "$MSG"',
                "mutating shell builtin",
            ),
            (
                'printf -v MSG "%s" ok; git commit -F "$MSG"',
                "mutating shell builtin",
            ),
            (
                f'F="-v"; MSG="{self.valid_file}"; '
                f'printf "$F" MSG "%s" "{self.bad_file}"; '
                'git commit -F "$MSG"',
                "mutating shell builtin",
            ),
            (
                f'env MSG="{self.valid_file}" git commit -F "$MSG"',
                "env",
            ),
            (
                f'cd "{self.root}" && git commit -F "$PWD"',
                "dir/HOME change",
            ),
            (
                f'env -C "{self.root}" git commit -F "$PWD"',
                "dir/HOME change",
            ),
            (
                f'IFS=:; MSG="{self.valid_file}"; git commit -F $MSG',
                "IFS assignment",
            ),
            (
                'MSG="a b.txt"; git commit -F $MSG',
                "empty, spaced, or globbed",
            ),
            (
                'MSG=""; git commit -F $MSG',
                "empty, spaced, or globbed",
            ),
            (
                f'MSG="{self.valid_file}"; echo "$(cat "$MSG")"; '
                'git commit -F "$MSG"',
                "dynamic expansion",
            ),
        )
        for cmd, expected in cases:
            with self.subTest(cmd=cmd):
                self._assert_blocked(cmd, expected)

        self._assert_allowed(
            f'MSG="{self.valid_file}"; printf "%s" "-v"; '
            'git commit -F "$MSG"',)
        self._assert_allowed(
            f'true && MSG="{self.valid_file}" && git commit -F "$MSG"',)

    def test_file_errors_and_tilde_handling(self) -> None:
        empty_f = self.root / "empty.txt"
        empty_f.write_text("   \n", encoding="utf-8")
        self._assert_blocked(f'git commit -F "{empty_f}"', "is empty")

        bad_utf8 = self.root / "binary.txt"
        bad_utf8.write_bytes(b"\xff\xfe")
        self._assert_blocked(f'git commit -F "{bad_utf8}"',
                             "cannot inspect commit message file")

        for unsafe_tilde in (
                'git commit -F ~+/msg.txt',
                'git commit -F ~-/msg.txt',
                'git commit -F ~root/msg.txt',
                'HOME=/tmp; git commit -F ~/msg.txt',
                'printf -v HOME /tmp/h2 && git commit -F ~/msg.txt',
                'echo "${HOME:=/tmp/h2}" && git commit -F ~/msg.txt',
                '(( HOME = 1 )) && git commit -F ~/msg.txt',
        ):
            with self.subTest(cmd=unsafe_tilde):
                self._assert_blocked(unsafe_tilde, "cannot safely resolve")

        home_msg = self.root / "home_msg.txt"
        home_msg.write_text(VALID_AEMU_MSG, encoding="utf-8")
        tilde_studio = make_remote_git_dir(
            self.root / "home_studio" / "tools" / "base",
            "https://android.googlesource.com/platform/tools/base",
        )
        (tilde_studio / "studio.txt").write_text(VALID_STUDIO_MSG,
                                                 encoding="utf-8")
        with mock.patch.dict(os.environ, {"HOME": str(self.root)}):
            self._assert_allowed("git commit -F ~/home_msg.txt")
            self._assert_allowed('MSG=~/home_msg.txt; git commit -F "$MSG"')
            self._assert_allowed(
                "git -C ~/home_studio/tools/base commit -F studio.txt",
                contains="Android Studio Bracket",
            )
            self._assert_allowed(
                "git commit -F home_msg.txt",
                default_cwd=Path("~"),
            )
            self._assert_blocked(
                "git -C ~+/sub commit -F home_msg.txt",
                "cannot expand repository path",
            )
            self._assert_blocked(
                'HOME=/tmp; git -C ~/home_studio/tools/base commit -F studio.txt',
                "cannot expand repository path",
            )

    def test_same_command_writes_and_safe_siblings(self) -> None:
        other = self.root / "other.txt"
        sub = self.root / "sub"
        sub.mkdir()
        (sub / "valid.txt").write_text(VALID_AEMU_MSG, encoding="utf-8")
        self._assert_allowed(
            f'echo ok > /dev/null && echo ok > "{other}" && '
            f'echo err >&2 && git commit -F "{self.valid_file}"',)
        write_cases = (
            f'echo wip >> "{self.valid_file}" && git commit -F "{self.valid_file}"',
            f'echo wip >| "{self.valid_file}" && git commit -F "{self.valid_file}"',
            f'echo wip >& "{self.valid_file}" && git commit -F "{self.valid_file}"',
            f'{{ echo wip; }} > "{self.valid_file}" && '
            f'git commit -F "{self.valid_file}"',
            f'cd "{sub}" && {{ echo wip; }} > valid.txt && '
            'git commit -F valid.txt',
            f"bash -c '{{ echo wip; }} > \"{self.valid_file}\"' && "
            f'git commit -F "{self.valid_file}"',
            f"bash -c 'if true; then echo wip; fi > \"{self.valid_file}\"' && "
            f'git commit -F "{self.valid_file}"',
            f'echo wip | tee -- "{self.valid_file}" && '
            f'git commit -F "{self.valid_file}"',
            f'echo wip | tee --output-error "{self.valid_file}" && '
            f'git commit -F "{self.valid_file}"',
            f'echo wip | tee --output-error=warn "{self.valid_file}" && '
            f'git commit -F "{self.valid_file}"',
            f'env F="{self.valid_file}" bash -c \'echo wip > "$F"\' && '
            f'git commit -F "{self.valid_file}"',
            f'echo wip > "${_UNSET_VAR}" && git commit -F "{self.valid_file}"',
            f'F=/dev/null; F=$(echo "{self.valid_file}"); '
            f'echo wip > "$F" && git commit -F "{self.valid_file}"',
            f'F="{self.root}/valid_aemu"; F+=.txt; '
            f'echo wip > "$F" && git commit -F "{self.valid_file}"',
            f'F=/dev/null; printf -v F "{self.valid_file}"; '
            f'echo wip > "$F" && git commit -F "{self.valid_file}"',
            f'F=/dev/null; O="-v"; printf "$O" F "{self.valid_file}"; '
            f'echo wip > "$F" && git commit -F "{self.valid_file}"',
            f'F=/dev/null; read F; '
            f'echo wip > "$F" && git commit -F "{self.valid_file}"',
        )
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(_UNSET_VAR, None)
            for cmd in write_cases:
                with self.subTest(cmd=cmd):
                    self._assert_blocked(cmd, "written by this same command")

        with mock.patch.dict(os.environ, {"HOME": str(self.root)}):
            self._assert_blocked(
                'F=~/valid_aemu.txt; echo wip > "$F" && '
                'git commit -F ~/valid_aemu.txt',
                "written by this same command",
            )

        with mock.patch.dict(os.environ, {_TEST_ENV_VAR: str(self.valid_file)}):
            self._assert_blocked(
                f'echo wip > "${_TEST_ENV_VAR}" && '
                f'{_TEST_ENV_VAR}=/dev/null && '
                f'git commit -F "{self.valid_file}"',
                "written by this same command",
            )

    def test_stdin_heredoc_and_herestring_paths(self) -> None:
        body_with_escaped_trailer = ("feat(x): Valid title\n\nBody line.\n\n"
                                     "TA\\\nG=agy\nBug: 1\nTest: unit\n")
        self._assert_allowed(
            f"git commit -F - <<'EOF'\n{body_with_escaped_trailer}EOF",
            contains="heredoc",
        )
        self._assert_blocked(
            f"git commit -F - <<EOF\n{body_with_escaped_trailer}EOF",
            _FORBIDDEN_KEY_PREFIX,
        )
        self._assert_blocked(
            "{ git commit -F -; } <<'EOF'\nwip\nEOF",
            "Subject must follow Semantic Commit format",
        )
        self._assert_blocked(
            "git commit -F - <<'EOF' 0<&00\nwip\nEOF",
            "Subject must follow Semantic Commit format",
        )
        self._assert_allowed(
            "git commit -F - <<'EOF' <&3\nwip\nEOF",
            contains="stdin",
        )
        self._assert_blocked(
            "git commit -F - <<'EOF' <&$FD\nwip\nEOF",
            "dynamic stdin redirect",
        )
        self._assert_allowed(
            f"git commit -F - <<< '{VALID_AEMU_MSG}'",
            contains="herestring",
        )
        self._assert_blocked(
            "git commit -F - <<< 'wip'",
            "Subject must follow Semantic Commit format",
        )
        self._assert_blocked(
            'git commit -F - <<< "$DYN"',
            "dynamic herestring",
        )
        self._assert_blocked(
            'git commit -F - <<< "wip',
            "unterminated herestring",
        )
        self._assert_blocked(
            "git commit -F - <<EOF\n$DYN\nEOF",
            "dynamic heredoc expansion",
        )
        self._assert_blocked(
            "git commit -F - <<'EOF'\nwip",
            "unterminated heredoc",
        )
        self._assert_blocked(
            "git commit -F - <<'EOF'\nfeat(x): Ok\n\nBody\x00bad\nEOF",
            "NUL byte",
        )
        self._assert_blocked(
            "git commit -F - " + "0" * 4301 + "<<'EOF'\nwip\nEOF",
            "Subject must follow Semantic Commit format",
        )
        for nested_cmd in (
                "bash -c '{ git commit -F -; } <<\"EOF\"\nwip\nEOF'",
                "bash -c 'if true; then git commit -F -; fi <<\"EOF\"\nwip\nEOF'",
                "bash -c 'git commit -F -' <<'EOF'\nwip\nEOF",
                "bash -c '{ git commit -F - 3<<\"X\"\nok\nX\n} <<\"EOF\"\nwip\nEOF'",
        ):
            with self.subTest(cmd=nested_cmd):
                self._assert_blocked(nested_cmd, "enclosing stdin redirect")

    def test_universal_forbidden_trailers_across_flags(self) -> None:
        for trailer in UNIVERSAL_FORBIDDEN_TRAILERS:
            with self.subTest(trailer=trailer):
                self._assert_blocked(
                    f'git commit --amend --no-edit --trailer "{trailer}"',
                    "forbidden trailer",
                )

    def test_goldfish_drift_triggered_across_git_dir_and_work_tree(
            self) -> None:
        goldfish = self.root / "standalone_gf"
        (goldfish / "emulator").mkdir(parents=True)
        (goldfish / ".git").mkdir()
        (goldfish / "MODULE.bazel").write_text("# goldfish\n", encoding="utf-8")
        (goldfish / "emulator" / "BUILD.bazel").write_text("", encoding="utf-8")
        (goldfish / "emulator" / "AGENTS.md").write_text(
            "# Playbook\n\nBroken link [bad](missing_file.h).\n",
            encoding="utf-8",
        )
        other_dir = self.root / "other_workspace"
        other_dir.mkdir()
        for cmd in (
                f'git commit -F "{self.valid_file}"',
                f'git --git-dir="{goldfish / ".git"}" commit -F "{self.valid_file}"',
                f'cd "{other_dir}" && '
                f'git --git-dir="{goldfish / ".git"}" commit -F "{self.valid_file}"',
                f'git --git-dir="{goldfish / ".git"}" '
                f'--work-tree="{other_dir}" commit -F "{self.valid_file}"',
        ):
            with self.subTest(cmd=cmd):
                base = goldfish if cmd.startswith("git commit") else self.root
                self._assert_blocked(
                    cmd,
                    "Documentation Drift Guardrail",
                    default_cwd=base,
                )

    def test_array_assignments_and_mutation_helpers(self) -> None:
        for cmd in (
                f'MSG="{self.valid_file}"; MSG[0]="{self.bad_file}"; '
                'git commit -F "$MSG"',
                f'MSG="{self.valid_file}"; MSG[ 0 ]="{self.bad_file}"; '
                'git commit -F "$MSG"',
                f'MSG=("{self.valid_file}"); git commit -F "$MSG"',
        ):
            with self.subTest(cmd=cmd):
                self._assert_blocked(cmd, "reassigned or mutated")

        for expr in (
                "IFS[0]=:",
                "IFS=(:)",
                'printf -v IFS ":"',
                "unset IFS",
                "read IFS",
                'echo "${IFS:=:}"',
                "(( IFS = 1 ))",
                "echo $(( --IFS ))",
                "bash -c 'echo \"${IFS:=:}\"'",
        ):
            with self.subTest(ifs_expr=expr):
                sc = scan_normalized_shell_segments(expr)
                assert sc.lex_result is not None
                self.assertTrue(
                    has_ifs_mutation(
                        sc.segments,
                        sc.lex_result,
                        nested_compound_redirects=sc.nested_compound_redirects,
                    ))
        for expr in (
                "HOME[0]=/tmp/evil",
                "HOME=(/tmp/evil)",
                "echo $(( ++HOME ))",
                "echo $(( --HOME ))",
                "bash -c 'echo \"${HOME:=/tmp/evil}\" >/dev/null'",
                "bash -c '{ cat >/dev/null; } <<< \"${HOME:=/tmp/evil}\"'",
                "export HOME=/tmp/evil",
                "unset HOME",
        ):
            with self.subTest(home_expr=expr):
                sc = scan_normalized_shell_segments(expr)
                assert sc.lex_result is not None
                self.assertTrue(
                    has_home_mutation(
                        sc.segments,
                        sc.lex_result,
                        nested_compound_redirects=sc.nested_compound_redirects,
                    ))
        eq_scan = scan_normalized_shell_segments("echo $(( HOME == 1 ))")
        assert eq_scan.lex_result is not None
        self.assertFalse(has_home_mutation(eq_scan.segments,
                                           eq_scan.lex_result))

    def test_write_check_arrays_word_split_glob_and_nested_compound(
        self,) -> None:
        nested_cases = (
            f'F=("{self.valid_file}"); echo wip > "$F" && '
            f'git commit -F "{self.valid_file}"',
            f'F=/dev/null; F[0]="{self.valid_file}"; echo wip > "$F" && '
            f'git commit -F "{self.valid_file}"',
            f'F=/dev/null; F[ 0 ]="{self.valid_file}"; echo wip > "$F" && '
            f'git commit -F "{self.valid_file}"',
            f'F="/dev/null {self.valid_file}"; echo wip | tee $F && '
            f'git commit -F "{self.valid_file}"',
            f'F="{self.root}/valid_aemu.tx?"; echo wip | tee $F && '
            f'git commit -F "{self.valid_file}"',
            f"bash -c -e 'if true; then echo wip; fi > \"{self.valid_file}\"' "
            f'&& git commit -F "{self.valid_file}"',
            f"{{ bash; }} <<'EOF'\nif true; then echo wip; fi > "
            f'"{self.valid_file}"\nEOF\ngit commit -F "{self.valid_file}"',
            f"bash -c 'echo $(if true; then echo wip; fi > "
            f"\"{self.valid_file}\")' && git commit -F \"{self.valid_file}\"",
            f'echo "$(if true; then echo wip; fi > "{self.valid_file}")" && '
            f'git commit -F "{self.valid_file}"',
            f"bash -c 'F=\"\"; echo \"${{F:={self.valid_file}}}\" >/dev/null; "
            f'echo wip > "$F"\' && git commit -F "{self.valid_file}"',
            f'for F in "{self.valid_file}"; do echo wip > "$F"; done && '
            f'git commit -F "{self.valid_file}"',
            f'select F in "{self.valid_file}"; do echo wip > "$F"; done && '
            f'git commit -F "{self.valid_file}"',
        )
        for cmd in nested_cases:
            with self.subTest(cmd=cmd):
                self._assert_blocked(cmd, "written by this same command")

        for benign_nested in (
                f"bash -c 'F=/dev/null; echo ok > $F' && "
                f'git commit -F "{self.valid_file}"',
                f"bash -c '{{ git commit -F \"{self.valid_file}\"; }}'",
                f"bash -c '(git commit -F \"{self.valid_file}\")'",
                f"bash -c '{{ echo ok; }} > /dev/null' && "
                f'git commit -F "{self.valid_file}"',
                f"bash -c 'case x in x) echo ok;; esac' && "
                f'git commit -F "{self.valid_file}"',
        ):
            with self.subTest(benign_nested=benign_nested):
                self._assert_allowed(benign_nested, contains="Verified")

        valid_dir = self.valid_file.parent
        valid_name = self.valid_file.name
        glob_brace_cases = (
            f"echo wip | tee {valid_dir}/{valid_name[:-5]}?.txt && "
            f'git commit -F "{self.valid_file}"',
            f"echo wip | tee {valid_dir}/*.txt && "
            f'git commit -F "{self.valid_file}"',
            f"echo wip | tee {valid_dir}/[v]*.txt && "
            f'git commit -F "{self.valid_file}"',
            f"echo wip | tee {valid_dir}/{{other,{valid_name}}} && "
            f'git commit -F "{self.valid_file}"',
            f"echo wip | tee {valid_dir}/{{1..2}}.txt && "
            f'git commit -F "{self.valid_file}"',
            f'echo wip | tee {valid_dir}/{{other,"{valid_name}"}} && '
            f'git commit -F "{self.valid_file}"',
            f"echo wip > {valid_dir}/{valid_name[:-5]}?.txt && "
            f'git commit -F "{self.valid_file}"',
            f"{{ echo wip; }} > {valid_dir}/{{other,{valid_name}}} && "
            f'git commit -F "{self.valid_file}"',
        )
        for cmd in glob_brace_cases:
            with self.subTest(cmd=cmd):
                self._assert_blocked(cmd, "written by this same command")

        for benign_glob_cmd in (
                f"echo ok | tee {valid_dir}/{{foo}} && "
                f'git commit -F "{self.valid_file}"',
                f"echo ok | tee '{valid_dir}/{{other,{valid_name}}}' && "
                f'git commit -F "{self.valid_file}"',
                f'echo ok | tee "{valid_dir}/*.txt" && '
                f'git commit -F "{self.valid_file}"',
                f"echo ok | tee {valid_dir}/\\{{a,b\\}} && "
                f'git commit -F "{self.valid_file}"',
        ):
            with self.subTest(benign_glob_cmd=benign_glob_cmd):
                self._assert_allowed(benign_glob_cmd, contains="Verified")

        self.assertFalse(
            has_unquoted_brace_expansion(
                _lex_args("tee /tmp/{foo},bar{baz}")[0]))
        self.assertFalse(
            has_unquoted_brace_expansion(_lex_args('tee /tmp/{1."".2}')[0]))
        self.assertTrue(
            has_unquoted_brace_expansion(_lex_args("tee /tmp/{a,{b,c}}")[0]))
        self._assert_blocked(
            f"git commit -F {valid_dir}/valid*.txt",
            "glob or brace",
        )
        self._assert_blocked(
            f"git commit -F {valid_dir}/{{other,{valid_name}}}",
            "glob or brace",
        )

        assign_only = scan_normalized_shell_segments("FOO=bar").segments[0]
        self.assertEqual(wrapper_prefix_tokens(assign_only), assign_only.tokens)
        env_seg = scan_normalized_shell_segments(
            "env A=1 git status").segments[0]
        self.assertEqual(
            [t.raw_text for t in wrapper_prefix_tokens(env_seg)],
            ["env", "A=1"],
        )
        self.assertEqual(base_var_name("ARR[0]"), "ARR")
        self.assertEqual(base_var_name(None), "")

        cmd_nested = (
            f"bash -c -e 'if true; then echo wip; fi > \"{self.valid_file}\"' "
            f'&& git commit -F "{self.valid_file}"')
        sc_nested = scan_normalized_shell_segments(cmd_nested,
                                                   initial_cwd=str(
                                                       self.aemu_repo))
        verdict = commit_guardrails.evaluate_git_commit_command(
            cmd_nested, default_cwd=self.aemu_repo, scan=sc_nested)
        self.assertIsNotNone(verdict)
        assert verdict is not None
        self.assertFalse(verdict[0])
        self.assertIn("written by this same command", verdict[1])

    def test_partial_quoted_tildes_and_git_dir_env_expansion(self) -> None:
        for word_cmd, expect in (
            ("git ~/msg.txt", True),
            ("git ~", True),
            ("git ~/'msg.txt'", True),
            ("git ~''/msg.txt", False),
            ('git ~""/msg.txt', False),
            ('git ~"/"msg.txt', False),
            (r"git ~\/msg.txt", False),
        ):
            with self.subTest(word_cmd=word_cmd):
                self.assertEqual(
                    token_has_unquoted_tilde_prefix(_lex_args(word_cmd)[0]),
                    expect,
                )

        home_dir = self.root / "fake_home"
        home_dir.mkdir()
        (home_dir / "msg.txt").write_text(VALID_AEMU_MSG, encoding="utf-8")
        tilde_plat = make_remote_git_dir(
            home_dir / "platform_repo",
            "https://android.googlesource.com/platform/frameworks/base",
        )
        lit_tilde_dir = self.aemu_repo / "~"
        lit_tilde_dir.mkdir()
        lit_tilde_msg = lit_tilde_dir / "msg.txt"
        lit_tilde_msg.write_text("wip\n", encoding="utf-8")

        with mock.patch.dict(os.environ, {"HOME": str(home_dir)}):
            self._assert_blocked("git commit -F ~''/msg.txt",
                                 "Semantic Commit format")
            self._assert_blocked(r'MSG=~\/msg.txt; git commit -F "$MSG"',
                                 "Semantic Commit format")
            self._assert_blocked('MSG="~/msg.txt"; git commit -F "$MSG"',
                                 "Semantic Commit format")
            self._assert_blocked('MSG=~root/msg.txt; git commit -F "$MSG"',
                                 "tilde value")
            lit_tilde_msg.write_text(VALID_AEMU_MSG, encoding="utf-8")
            self._assert_blocked(
                "echo wip > ~''/msg.txt && git commit -F ./~/msg.txt",
                "written by this same command",
            )
            for env_cmd in (
                    f'GIT_DIR=~/platform_repo/.git git commit -m '
                    f'"{VALID_AEMU_MSG}"',
                    f'export GIT_DIR=~/platform_repo/.git && git commit -m '
                    f'"{VALID_AEMU_MSG}"',
                    f'declare -x GIT_DIR=~/platform_repo/.git && git commit '
                    f'-m "{VALID_AEMU_MSG}"',
                    f'GIT_WORK_TREE=~/platform_repo '
                    f'git --git-dir="{self.root / "bare.git"}" commit -m '
                    f'"{VALID_AEMU_MSG}"',
            ):
                with self.subTest(env_cmd=env_cmd):
                    self._assert_blocked(env_cmd, "Android Platform")
            self._assert_allowed(
                f'export GIT_DIR=~/platform_repo/.git && '
                f'git commit -m "{VALID_PLATFORM_MSG}"',
                contains="Android Platform",
            )
            self._assert_allowed(
                f'GIT_DIR=~/platform_repo/.git; '
                f'GIT_DIR="~/platform_repo/.git"; '
                f'git commit -m "{VALID_AEMU_MSG}"',
                contains="Emulator Semantic",
            )
            self._assert_blocked(
                f'HOME=/tmp/evil; export GIT_DIR=~/platform_repo/.git && '
                f'git commit -m "{VALID_PLATFORM_MSG}"',
                "cannot safely resolve GIT_DIR tilde path",
            )
            self._assert_blocked(
                f'env GIT_DIR=~/platform_repo/.git git commit -m '
                f'"{VALID_AEMU_MSG}"',
                "Android Platform",
            )
            for literal_tilde_cmd in (
                    f'export "GIT_DIR=~/platform_repo/.git" && '
                    f'git commit -m "{VALID_AEMU_MSG}"',
                    f"export 'GIT_DIR=~/platform_repo/.git' && "
                    f'git commit -m "{VALID_AEMU_MSG}"',
                    f'env "GIT_DIR=~/platform_repo/.git" git commit -m '
                    f'"{VALID_AEMU_MSG}"',
                    f'GIT_DIR="~/a/.git"; export GIT_DIR=~/platform_repo/.git '
                    f'| true; git commit -m "{VALID_AEMU_MSG}"',
                    f'GIT_DIR="~/a/.git"; '
                    f'(export GIT_DIR=~/platform_repo/.git); '
                    f'(git commit -m "{VALID_AEMU_MSG}")',
            ):
                with self.subTest(literal_tilde_cmd=literal_tilde_cmd):
                    self._assert_allowed(literal_tilde_cmd,
                                         contains="Emulator Semantic")
            self._assert_blocked(
                f'GIT_DIR=~/platform_repo/.git env git commit -m '
                f'"{VALID_AEMU_MSG}"',
                "Android Platform",
            )
            for assign_cmd, expect in (
                ("export F=~/other.txt", True),
                ("export F=~/'other.txt'", True),
                ('export "F=~/other.txt"', False),
                ("export 'F=~/other.txt'", False),
                ('export "F"=~/other.txt', False),
                ('export F"="~/other.txt', False),
                ('export F="~/other.txt"', False),
                (r"export F=\~/other.txt", False),
            ):
                with self.subTest(assign_cmd=assign_cmd):
                    self.assertEqual(
                        token_assignment_has_unquoted_tilde(
                            _lex_args(assign_cmd)[0], "F"),
                        expect,
                    )
            self._assert_allowed(
                f'env F=~/other_file.txt true && F=other.txt; '
                f'echo ok > "$F" && git commit -F "{self.valid_file}"',
                contains="Verified",
            )
            self.assertTrue(tilde_plat.is_dir())

        with mock.patch.dict(os.environ, {_TEST_ENV_VAR: str(self.valid_file)}):
            self._assert_allowed(f'git commit -F "${_TEST_ENV_VAR}"',
                                 contains="Verified")

    def test_stdin_pipe_precedence_and_exec_fd0(self) -> None:
        piped_valid_outer = ("{ echo wip | git commit -F -; } <<'EOF'\n"
                             f"{VALID_AEMU_MSG}EOF")
        self._assert_allowed(piped_valid_outer, contains="Skipped")
        piped_bad_outer = "{ printf ok | git commit -F -; } <<'EOF'\nwip\nEOF"
        self._assert_allowed(piped_bad_outer, contains="Skipped")
        self._assert_blocked(
            "exec 0<<'EOF'\nwip\nEOF\ngit commit -F -",
            "persistent 'exec' stdin redirect",
        )
        self._assert_allowed("exec 3>/dev/null; git commit -F -",
                             contains="Skipped")
        self._assert_blocked(
            "git commit -F - 3<<'EOF' 0<&3\nwip\nEOF",
            "Semantic Commit format",
        )
        self._assert_blocked(
            "git commit -F - 3<<< 'wip' <&3",
            "Semantic Commit format",
        )
        self._assert_blocked(
            "git commit -F - 3<<'EOF' <&3-\nwip\nEOF",
            "Semantic Commit format",
        )
        self._assert_blocked(
            "git commit -F - 3<<'EOF' 4<&3 0<&4\nwip\nEOF",
            "Semantic Commit format",
        )
        self._assert_allowed(
            f"git commit -F - 3<<'EOF' 0<&3\n{VALID_AEMU_MSG}EOF",
            contains="Verified",
        )
        self._assert_blocked(
            "git commit -F - 3<&$FD <&3",
            "dynamic stdin redirect",
        )
        self._assert_blocked(
            "exec 3<<'EOF'\nwip\nEOF\ngit commit -F - <&3",
            "persistent 'exec' stdin redirect",
        )
        self._assert_blocked(
            "exec 3<<< 'wip'\ngit commit -F - <&3",
            "persistent 'exec' stdin redirect",
        )
        self._assert_blocked(
            "exec 3<<'EOF'\nwip\nEOF\nexec 4<&3\ngit commit -F - <&4",
            "persistent 'exec' stdin redirect",
        )
        self._assert_blocked(
            "exec 3<<'EOF'\nwip\nEOF\necho ok | git commit -F - <&3",
            "persistent 'exec' stdin redirect",
        )
        self._assert_blocked(
            "{ git commit -F - <&3; } 3<<'EOF'\nwip\nEOF",
            "Semantic Commit format",
        )
        self._assert_blocked(
            f"{{ git commit -F - <&3; }} 3<<'EOF' 3<<< 'wip'\n"
            f"{VALID_AEMU_MSG}EOF",
            "Semantic Commit format",
        )
        self._assert_blocked(
            f"{{ {{ git commit -F - <&3; }} 3<<< 'wip'; }} 3<<'EOF'\n"
            f"{VALID_AEMU_MSG}EOF",
            "Semantic Commit format",
        )
        self._assert_allowed(
            f"{{ git commit -F - <&3; }} 3<<'EOF'\n{VALID_AEMU_MSG}EOF",
            contains="Verified",
        )
        self._assert_allowed(
            "git commit -F - <<'EOF' <&3\nwip\nEOF",
            contains="Skipped",
        )

    def test_tainted_cwd_rejects_relative_work_tree(self) -> None:
        bare = self.root / "neutral.git"
        bare.mkdir()
        home_dir = self.root / "wt_home"
        home_dir.mkdir()
        plat_wt = make_remote_git_dir(
            home_dir / "plat_wt",
            "https://android.googlesource.com/platform/frameworks/base",
        )
        for bad_cmd in (
                f'cd "$UNKNOWN" && git --git-dir="{bare}" '
                f'--work-tree=rel_repo commit -m "{VALID_AEMU_MSG}"',
                f'cd "$UNKNOWN" && git --git-dir="{bare}" '
                f'--work-tree rel_repo commit -m "{VALID_AEMU_MSG}"',
                f'cd "$UNKNOWN" && GIT_DIR="{bare}" GIT_WORK_TREE=rel_repo '
                f'git commit -m "{VALID_AEMU_MSG}"',
                f'cd "$UNKNOWN" && git --git-dir="{bare}" '
                f'--work-tree=~/plat_wt commit -m "{VALID_AEMU_MSG}"',
                f'cd "$UNKNOWN" && GIT_DIR="{bare}" GIT_WORK_TREE="~/plat_wt" '
                f'git commit -m "{VALID_AEMU_MSG}"',
        ):
            with self.subTest(bad_cmd=bad_cmd):
                self._assert_blocked(bad_cmd, "relative '--work-tree'")

        with mock.patch.dict(os.environ, {"HOME": str(home_dir)}):
            self._assert_allowed(
                f'cd "$UNKNOWN" && git --git-dir="{bare}" '
                f'--work-tree="{plat_wt}" commit -m "{VALID_PLATFORM_MSG}"',
                contains="Android Platform",
            )
            self._assert_allowed(
                f'cd "$UNKNOWN" && git --git-dir="{bare}" '
                f'--work-tree ~/plat_wt commit -m "{VALID_PLATFORM_MSG}"',
                contains="Android Platform",
            )
            self._assert_allowed(
                f'cd "$UNKNOWN" && GIT_DIR="{bare}" GIT_WORK_TREE=~/plat_wt '
                f'git commit -m "{VALID_PLATFORM_MSG}"',
                contains="Android Platform",
            )
            self._assert_allowed(
                f'cd "$UNKNOWN" && git -C "{home_dir}" --git-dir="{bare}" '
                f'--work-tree=plat_wt commit -m "{VALID_PLATFORM_MSG}"',
                contains="Android Platform",
            )

    def test_evaluate_git_commit_command_takes_single_scan_kwarg(self) -> None:
        sig = inspect.signature(commit_guardrails.evaluate_git_commit_command)
        self.assertEqual(
            tuple(sig.parameters),
            ("command", "default_cwd", "actor_policy", "scan"),
        )
        cmd = f'{{ echo ok; }} > other.txt && git commit -F "{self.valid_file}"'
        scan = scan_normalized_shell_segments(cmd,
                                              initial_cwd=str(self.aemu_repo))
        v_fresh = commit_guardrails.evaluate_git_commit_command(
            cmd, default_cwd=self.aemu_repo)
        v_scan = commit_guardrails.evaluate_git_commit_command(
            cmd, default_cwd=self.aemu_repo, scan=scan)
        self.assertEqual(v_fresh, v_scan)
        self.assertIsNotNone(v_scan)
        assert v_scan is not None
        self.assertTrue(v_scan[0], msg=v_scan[1])

    def test_compound_redirect_ordering_var_fd_and_exec_dup(self) -> None:
        self._assert_blocked(
            f"{{ git commit -F -; }} 3<<< 'wip' 0<&3 3<<< '{VALID_AEMU_MSG}'",
            "Blocked",
        )
        self._assert_allowed(
            f"{{ git commit -F -; }} 3<<< '{VALID_AEMU_MSG}' 0<&3 3<<< 'wip'",
            contains="herestring",
        )
        self._assert_blocked(
            "{ git commit -F - <&3; } <<< 'wip' 3<&0",
            "Blocked",
        )
        self._assert_blocked(
            "{ { git commit -F - <&3; } 3<&0; } <<< 'wip'",
            "Blocked",
        )
        self._assert_blocked(
            "{ echo ok | git commit -F - <&3; } <<< 'wip' 3<&0",
            "Blocked",
        )
        self._assert_blocked(
            "echo ok | { git commit -F -; } <<< 'wip'",
            "Blocked",
        )
        self._assert_blocked(
            "{ git commit -F - <&3; } <<< 'wip' 3>&0",
            "Blocked",
        )
        self._assert_blocked(
            "git commit -F - 3<<< 'wip' 0>&3",
            "Blocked",
        )
        self._assert_allowed(
            f"git commit -F - <<< '{VALID_AEMU_MSG}' 2>&1",
            contains="herestring",
        )
        for bad_var_fd in (
                "exec {fd}<<<'wip'; git commit -F - <&10",
                "{ git commit -F - <&10; } {fd}<<<'wip'",
                "git commit -F - {fd}<<<'wip' <&10",
                "exec {fd}>&0; git commit -F - <&10",
        ):
            with self.subTest(cmd=bad_var_fd):
                self._assert_blocked(bad_var_fd, "Blocked")
        self._assert_allowed(
            f"exec {{fd}}>/dev/null; git commit -F - <<< '{VALID_AEMU_MSG}'",
            contains="herestring",
        )
        self._assert_blocked(
            "{ exec 3<&0; git commit -F - <&3; } <<< 'wip'",
            "persistent 'exec' stdin redirect",
        )
        self._assert_blocked(
            "(exec 3<&0; git commit -F - <&3) <<'EOF'\nwip\nEOF",
            "persistent 'exec' stdin redirect",
        )
        self._assert_blocked(
            f"{{ exec 0<<< 'wip'; git commit -F -; }} <<< '{VALID_AEMU_MSG}'",
            "persistent 'exec' stdin redirect",
        )
        self._assert_allowed(
            f"exec 0<<< 'wip'; git commit -F - <<< '{VALID_AEMU_MSG}'",
            contains="herestring",
        )
        self._assert_allowed(
            "exec 3<&-; git commit -F - <&3",
            contains="Skipped Semantic Commit",
        )

    def test_wrapper_chdir_redirect_and_conditional_cd_slash_d(self) -> None:
        other = self.root / "other_dir"
        other.mkdir()
        local_msg = self.aemu_repo / "msg_env.txt"
        local_msg.write_text(VALID_AEMU_MSG, encoding="utf-8")
        for bad_cmd in (
                f'env -C "{other}" printf wip > msg_env.txt && '
                "git commit -F msg_env.txt",
                f'{{ env -C "{other}" printf wip; }} > msg_env.txt && '
                "git commit -F msg_env.txt",
                f'sudo -D "{other}" printf wip > msg_env.txt && '
                "git commit -F msg_env.txt",
        ):
            with self.subTest(cmd=bad_cmd):
                self._assert_blocked(bad_cmd, "written by this same command")
        self._assert_allowed(
            f'env -C "{other}" printf ok > "{other / "ok.log"}" && '
            "git commit -F msg_env.txt",
            contains="msg_env.txt",
        )
        self._assert_allowed(
            f'env -C "{other}" tee other.log && git commit -F msg_env.txt',
            contains="msg_env.txt",
        )
        self._assert_allowed(
            "echo $({ true; } >&/dev/null) && git commit -F msg_env.txt",
            contains="msg_env.txt",
        )
        self._assert_blocked(
            f'if false; then cd /d "{other}"; fi; echo wip > msg_env.txt && '
            f'git commit -F "{local_msg}"',
            "Blocked",
        )
        self._assert_blocked(
            f'if false; then cd /d "{other}"; fi; '
            'git commit -m "feat(core): Summary"',
            "tainted directory change",
        )
        self._assert_blocked(
            f'cd /d "{other}" & echo wip > msg_env.txt && '
            f'git commit -F "{local_msg}"',
            "Blocked",
        )

    def test_fd_path_aliases_detached_git_dir_cwd_and_hook_resilience(
        self,) -> None:
        self.assertEqual(classify_posix_fd_path("/dev/stdin", "/tmp"), "stdin")
        self.assertEqual(classify_posix_fd_path("//dev/./fd/../stdin", "/tmp"),
                         "stdin")
        self.assertEqual(classify_posix_fd_path("/dev/fd/0", "/tmp"), "stdin")
        self.assertEqual(classify_posix_fd_path("/proc/self/fd/0", "/tmp"),
                         "stdin")
        self.assertEqual(
            classify_posix_fd_path("/proc/thread-self/fd/0", "/tmp"), "stdin")
        self.assertEqual(classify_posix_fd_path("/dev/fd/3", "/tmp"), "fd")
        self.assertEqual(classify_posix_fd_path("/proc/12345/fd/0", "/tmp"),
                         "fd")
        self.assertEqual(classify_posix_fd_path("/dev/stdout", "/tmp"), "fd")
        self.assertIsNone(classify_posix_fd_path("/tmp/msg.txt", "/tmp"))

        self._assert_allowed(
            f"git commit -F /dev/stdin <<'EOF'\n{VALID_AEMU_MSG}EOF",
            contains="heredoc",
        )
        self._assert_blocked(
            "git commit -F /proc/self/fd/0 <<< 'wip'",
            "Blocked",
        )
        self._assert_blocked(
            "git commit -F /dev/fd/0 <<< 'wip'",
            "Blocked",
        )
        self._assert_blocked(
            "F=/dev/stdin; git commit -F \"$F\" <<< 'wip'",
            "Blocked",
        )
        self._assert_blocked(
            "git commit -F /dev/fd/3 3<<<'wip'",
            "file descriptor path",
        )
        self._assert_blocked(
            "git commit -F /proc/self/fd/3 3<<<'wip'",
            "file descriptor path",
        )

        sep_git = self.root / "separate.git"
        sep_git.mkdir()
        studio_res = commit_guardrails.evaluate_git_commit_command(
            f'git --git-dir="{sep_git}" commit -m "feat(core): missing"',
            default_cwd=self.studio_repo,
        )
        self.assertIsNotNone(studio_res)
        assert studio_res is not None
        self.assertFalse(studio_res[0])
        self.assertIn("Android Studio", studio_res[1])

        with self.assertRaises(TypeError):
            resolve_commit_path("msg.txt", str(self.aemu_repo), False, False)
        self.assertIsNotNone(
            resolve_commit_path("msg.txt",
                                str(self.aemu_repo),
                                expand_tilde=False,
                                home_mutated=False))

        with mock.patch.object(Path, "cwd", side_effect=FileNotFoundError):
            resp = guardrails.handle_pre_tool_hook({
                "tool_name": "run_command",
                "tool_input": {
                    "CommandLine": "echo ok"
                },
            })
        self.assertEqual(resp.get("decision"), "allow")

    def test_end_to_end_review_regressions(self) -> None:
        for bad_exec in (
                "exec 3<<< 'wip'; { git commit --allow-empty -F -; } <&3",
                "exec 3<<< 'wip'; (git commit --allow-empty -F -) <&3",
                "exec 3<<< 'wip'; { git commit --allow-empty -F - <&4; } 4<&3",
                "exec 0<<< 'wip'; "
                "{ echo ok | git commit --allow-empty -F - <&3; } 3<&0",
                "exec 3<<< 'wip'; echo ok | { git commit --allow-empty -F -; } <&3",
                "f() { git commit -F -; }; exec 0<<< 'wip'; f",
                "for i in 1 2; do git commit -F -; exec 0<<< 'wip'; done",
                f"{{ exec 0<<< 'wip'; git commit -F -; }} <<< '{VALID_AEMU_MSG}'",
        ):
            with self.subTest(bad_exec=bad_exec):
                self._assert_blocked(bad_exec, "persistent 'exec' stdin redirect")
        self._assert_allowed(
            f"exec 0<<< 'wip'; {{ git commit -F -; }} <<< '{VALID_AEMU_MSG}'",
            contains="herestring",
        )

        for piped_cmd in (
                "echo ok | { true; git commit -F -; } <<< 'wip'",
                "echo ok | (true; git commit -F -) <<< 'wip'",
                "echo ok | if true; then git commit -F -; fi <<< 'wip'",
                "{ echo x | { true; git commit -F -; } 0<&3; } 3<<< 'wip'",
        ):
            with self.subTest(piped_cmd=piped_cmd):
                self._assert_blocked(piped_cmd, "Semantic Commit format")

        self._assert_blocked(
            "git commit -F - <<< ~/fix",
            "tilde",
        )
        self._assert_blocked(
            "git commit -F /proc/self/root/dev/fd/4 4<<< 'wip'",
            "file descriptor path",
        )
        self._assert_blocked(
            "git commit -F /proc/1234/task/1234/root/dev/fd/4 4<<< 'wip'",
            "file descriptor path",
        )

        for brace_cmd in (
                "git {commit,--allow-empty,-m,wip}",
                "git {-c,core.hooksPath=/tmp/h} commit -m wip",
                "git c*mmit -m wip",
                "git commit --allow-empty {-v,-m} --help",
                "git commit --allow-empty -? --help",
                f"git commit --allow-empty -F {{a,--trailer={_FORBIDDEN_TRAILER}}} "
                f'-F "{self.valid_file}"',
                f'git commit --allow-empty -m "{VALID_AEMU_MSG.strip()}" '
                "{--no-message,-m,wip}",
                "git commit --allow-empty -m {a,--no-message,-m,wip}",
                "git commit --allow-empty --author "
                "{'A <a@b.com>',--no-message,-m,wip}",
        ):
            with self.subTest(brace_cmd=brace_cmd):
                self._assert_blocked(brace_cmd, "Blocked")

        from commands.harness.commit_flag_parser import (
            CommitFileArg,
            ParsedCommitFlags,
        )
        sc_brace = scan_normalized_shell_segments(
            f'git commit -F {{a,b}} -F "{self.valid_file}"',
            initial_cwd=str(self.aemu_repo),
        )
        assert sc_brace.lex_result is not None and sc_brace.scope_map is not None
        b_seg = sc_brace.segments[0]
        ctx_b = commit_path_analysis.CommitEvalContext(
            segments=sc_brace.segments,
            cwd_states=((str(self.aemu_repo), False),),
            lex_result=sc_brace.lex_result,
            scope_map=sc_brace.scope_map,
            base_cwd=str(self.aemu_repo),
            home_mutated=False,
        )
        fake_flags = ParsedCommitFlags(
            file_args=(
                CommitFileArg(b_seg.arg_tokens[2], "{a,b}", True),
                CommitFileArg(b_seg.arg_tokens[4], str(self.valid_file), False),
            ),)
        ok_fa, reason_fa = commit_guardrails._eval_file_arg(
            0,
            b_seg,
            ctx_b,
            str(self.aemu_repo),
            get_dialect_spec(CommitDialect.AEMU_SEMANTIC),
            fake_flags,
            (),
            has_abs_dash_c=False,
        )
        self.assertFalse(ok_fa)
        self.assertIn("prior '-F' path", reason_fa)

        from core.shell_segments import ShellSegmentScan
        (self.studio_repo / "p_msg.txt").write_text(VALID_STUDIO_MSG,
                                                    encoding="utf-8")
        p_cmd = (f'if false; then echo x; fi; cd /d "{self.studio_repo}" && '
                 "git commit -F p_msg.txt")
        real_scan = scan_normalized_shell_segments(
            p_cmd, initial_cwd=str(self.root))
        partial_scan = ShellSegmentScan(segments=real_scan.segments,
                                        lex_result=None,
                                        scope_map=None)
        pv = commit_guardrails.evaluate_git_commit_command(
            p_cmd, default_cwd=self.root, scan=partial_scan)
        self.assertIsNotNone(pv)
        assert pv is not None
        self.assertTrue(pv[0], msg=pv[1])

        with mock.patch.object(
                commit_guardrails,
                "resolve_commit_dialect",
                side_effect=OSError("secret_internal_detail"),
        ):
            v_err = commit_guardrails.evaluate_git_commit_command(
                f'git commit -m "{VALID_AEMU_MSG}"',
                default_cwd=self.aemu_repo,
            )
        self.assertIsNotNone(v_err)
        assert v_err is not None
        self.assertFalse(v_err[0])
        self.assertIn("failed to resolve commit dialect for", v_err[1])
        self.assertIn("OSError", v_err[1])
        self.assertNotIn("secret_internal_detail", v_err[1])


if __name__ == "__main__":
    unittest.main()
