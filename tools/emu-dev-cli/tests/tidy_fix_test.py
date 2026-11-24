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

"""Unit tests for emu-dev-cli tidy fix."""

import argparse
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from commands.tidy import TidyFixCommand
from commands.tidy.fix_cmd import handle_tidy_fix
from commands.tidy.tx_helpers import (
    _candidate_repo_dirs,
    resolve_tidy_repo_dir,
)
from core.actor_policy import ActorKind, ActorPolicy
from core.context import ExecutionContext
from core.errors import AuthError, UsageError
from core.git import FakeGitService, ProdGitService
from core.process import FakeProcessRunner
from lib.git_transaction import ActiveTransaction, GitTransactionContext
from lib.target_resolver import resolve_dependent_targets

from lib.tidy_engine import (
    _apply_seed_declaration_rename,
    _build_refactor_prompt,
    _extract_rename_symbols,
    _find_yaml_file,
    _run_clang_format,
    finalize_transaction,
)
from lib.tidy_types import TidyDiagnostic, TidyReplacement


class TidyFixTest(unittest.TestCase):

    def test_resolve_dependent_targets_scoped_closure(self):
        mock_runner = MagicMock()
        query_res = MagicMock()
        query_res.returncode = 0
        query_res.stdout = "@goldfish//emulator/libs/sockets:sockets\n@goldfish//emulator/launcher:launcher\n"
        mock_runner.cquery.return_value = query_res

        # Level 1/2: returns package closure
        t1 = resolve_dependent_targets(
            mock_runner, "@goldfish//emulator/libs/sockets:tidy", level=2
        )
        self.assertEqual(t1, ["@goldfish//emulator/libs/sockets:all"])

        # Level 3/4: returns package closure + direct reverse dependencies (rdeps)
        t3 = resolve_dependent_targets(
            mock_runner, "@goldfish//emulator/libs/sockets:tidy", level=3
        )
        self.assertIn("@goldfish//emulator/libs/sockets:all", t3)
        self.assertIn("@goldfish//emulator/launcher:launcher", t3)
        self.assertNotIn("@goldfish//...", t3)

    def test_apply_seed_declaration_rename_scoped_to_line(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            source_file = Path(tmpdir) / "source.cc"
            source_file.write_text(
                "int data = 1;\nint count = 2;\nvoid process(int data, int len) {\n    int data_copy = data;\n}\n",
                encoding="utf-8",
            )

            # Diagnostic points to line 3 (the parameter 'data')
            diag = TidyDiagnostic(
                name="readability-identifier-naming",
                file_path=str(source_file),
                line=3,
                column=18,
                message="invalid case style for parameter 'data'",
                level=2,
            )
            diag.replacements = [
                TidyReplacement(
                    file_path=str(source_file),
                    offset=46,
                    length=4,
                    replacement_text="raw_data",
                    line=3,
                    column=18,
                )
            ]

            success = _apply_seed_declaration_rename(
                source_file, diag, "data", "raw_data"
            )
            self.assertTrue(success)

            result_lines = source_file.read_text(encoding="utf-8").splitlines()
            # Line 1: global data must NOT be touched
            self.assertEqual(result_lines[0], "int data = 1;")
            # Line 2: count must NOT be touched
            self.assertEqual(result_lines[1], "int count = 2;")
            # Line 3: parameter data IS renamed
            self.assertEqual(result_lines[2], "void process(int raw_data, int len) {")
            # Line 4: body data is NOT touched by seed rename (left for compiler oracle + agent)
            self.assertEqual(result_lines[3], "    int data_copy = data;")

    @patch("commands.tidy.fix_cmd.BazelRunner")
    @patch("lib.tidy_runner.parse_fixes_yaml")
    def test_handle_tidy_fix_dry_run(self, mock_parse, mock_bazel):

        mock_parse.return_value = [
            TidyDiagnostic(
                name="modernize-use-nullptr",
                file_path="foo.cc",
                line=10,
                column=5,
                message="use nullptr",
                level=1,
            )
        ]

        with tempfile.NamedTemporaryFile("w", suffix=".yaml") as f:
            args = argparse.Namespace(
                target="@goldfish//emulator/libs/async:tidy",
                target_flag=None,
                level="safe",
                test=None,
                dry_run=True,
                force=True,
                upload=False,
                bug=None,
                continue_tx=False,
                abort=False,
                status=False,
            )
            with patch("commands.tidy.fix_cmd.Path.exists", return_value=True):
                with self.assertLogs("lib.level1_engine", level="INFO") as cm:
                    handle_tidy_fix(args)
                output = "\n".join(cm.output)
                self.assertIn("[Dry Run]", output)
                self.assertIn("Would apply fixes for 1 diagnostics", output)

    @patch("commands.tidy.fix_cmd.GitTransactionContext")
    def test_handle_tidy_fix_status(self, mock_tx_cls):
        mock_tx = MagicMock()
        mock_tx_cls.return_value = mock_tx
        from lib.git_transaction import ActiveTransaction

        mock_tx.get_active_transaction.return_value = ActiveTransaction(
            anchor_commit="1234567890abcdef",
            target="@goldfish//emulator/libs/async:tidy",
            level=2,
            latest_symbol_old="oldName",
            latest_symbol_new="old_name",
            status="IN_PROGRESS",
        )

        args = argparse.Namespace(
            target="@goldfish//emulator/libs/async:tidy",
            target_flag=None,
            level=1,
            test=None,
            dry_run=False,
            force=False,
            upload=False,
            bug=None,
            continue_tx=False,
            abort=False,
            status=True,
            json=False,
        )

        captured_stdout = StringIO()
        with patch("sys.stdout", captured_stdout):
            handle_tidy_fix(args)
        output = captured_stdout.getvalue()
        self.assertIn("Active Tidy Refactoring Transaction", output)
        self.assertIn("@goldfish//emulator/libs/async:tidy", output)
        self.assertIn("oldName -> old_name", output)

    @patch("commands.tidy.fix_cmd.GitTransactionContext")
    @patch("commands.tidy.fix_cmd.CompilerOracle")
    @patch("commands.tidy.fix_cmd.BazelRunner")
    @patch("lib.tidy_runner.parse_fixes_yaml")
    def test_handle_tidy_fix_rollback_on_verification_failure(
        self, mock_parse, mock_bazel, mock_oracle_cls, mock_tx_cls
    ):
        mock_tx = MagicMock()
        mock_tx_cls.return_value = mock_tx
        mock_oracle = MagicMock()
        mock_oracle_cls.return_value = mock_oracle

        # Initial compile check fails, agent dispatched, verify check fails
        mock_fail_report = MagicMock(
            success=False,
            errors=[MagicMock(message="broken call")],
            affected_files=["foo.cc"],
        )
        mock_oracle.run_compilation_check.return_value = mock_fail_report

        mock_parse.return_value = [
            TidyDiagnostic(
                name="readability-identifier-naming",
                file_path="foo.cc",
                line=10,
                column=5,
                message="invalid case style for parameter 'oldName' to 'old_name'",
                level=2,
            )
        ]

        args = argparse.Namespace(
            target="@goldfish//emulator/libs/async:tidy",
            target_flag=None,
            level="local",
            test=None,
            dry_run=False,
            force=True,
            upload=False,
            bug=None,
            continue_tx=False,
            abort=False,
            status=False,
            model="auto",
        )

        with tempfile.NamedTemporaryFile("w", suffix=".yaml") as tmp_yaml:
            with patch(
                "lib.tidy_engine._find_yaml_file", return_value=Path(tmp_yaml.name)
            ):
                with patch(
                    "lib.tidy_engine._apply_seed_declaration_rename", return_value=True
                ):
                    with patch(
                        "lib.tidy_engine.AgentDispatcher.dispatch_refactor_step",
                        return_value=True,
                    ):
                        from core.errors import ExecutionError

                        with self.assertRaises(ExecutionError):
                            handle_tidy_fix(args)

        mock_tx.rollback_step.assert_called_once()

    @patch("commands.tidy.fix_cmd.GitTransactionContext")
    @patch("commands.tidy.fix_cmd.CompilerOracle")
    @patch("commands.tidy.fix_cmd.BazelRunner")
    @patch("lib.tidy_runner.parse_fixes_yaml")
    def test_handle_tidy_fix_abort_on_exception(
        self, mock_parse, mock_bazel, mock_oracle_cls, mock_tx_cls
    ):
        mock_tx = MagicMock()
        mock_tx_cls.return_value = mock_tx

        # Force parse_fixes_yaml to raise an unhandled exception

        from lib.tidy_types import TidyDiagnostic

        valid_diag = TidyDiagnostic(
            name="modernize",
            file_path="foo.cc",
            line=10,
            column=5,
            message="msg",
            level=2,
        )
        mock_parse.side_effect = [
            [valid_diag],
            [valid_diag],  # First call (before loop)
            RuntimeError("Simulated JSON parsing crash"),  # Second call (inside loop)
        ]

        args = argparse.Namespace(
            target="@goldfish//emulator/libs/async:tidy",
            target_flag=None,
            level=2,
            test=None,
            dry_run=False,
            force=True,
            upload=False,
            bug=None,
            continue_tx=False,
            abort=False,
            status=False,
            model="auto",
        )

        with tempfile.NamedTemporaryFile("w", suffix=".yaml") as tmp_yaml:
            with patch(
                "lib.tidy_engine._find_yaml_file", return_value=Path(tmp_yaml.name)
            ):
                with patch(
                    "lib.tidy_engine._apply_seed_declaration_rename", return_value=True
                ):
                    with self.assertRaises(RuntimeError):
                        handle_tidy_fix(args)

        # The global exception wrapper must catch the crash and strictly roll back
        mock_tx.rollback_step.assert_called_once()

    @patch("commands.tidy.fix_cmd.resolve_report_targets", return_value=[])
    @patch("commands.tidy.fix_cmd.GitTransactionContext")
    @patch("commands.tidy.fix_cmd.CompilerOracle")
    @patch("commands.tidy.fix_cmd.BazelRunner")
    def test_handle_tidy_fix_exits_nonzero_in_text_mode_when_no_targets_resolved(
        self, mock_bazel, mock_oracle, mock_tx_cls, mock_resolve
    ):
        args = argparse.Namespace(
            target="@goldfish//emulator/libs/测试_🚀_é:missing",
            target_flag=None,
            level=1,
            test=None,
            dry_run=True,
            force=True,
            upload=False,
            bug=None,
            continue_tx=False,
            abort=False,
            status=False,
            json=False,
        )
        captured_stdout = StringIO()
        with patch("sys.stdout", captured_stdout):
            res = handle_tidy_fix(args)
        self.assertEqual(res.exit_code, 1)
        self.assertIn("测试_🚀_é", captured_stdout.getvalue())

    def test_finalize_transaction_uploads_via_git_service_with_repo_dir_and_policy(
        self,
    ):
        with tempfile.TemporaryDirectory() as tmpdir:
            sub_repo = (Path(tmpdir) / "hardware/generic/goldfish_测试_🚀_é").resolve()
            sub_repo.mkdir(parents=True)
            fake_git = FakeGitService(repo_root=sub_repo)
            fake_git.seed_commit("anchor1111", "chore: anchor")
            tx = GitTransactionContext(workspace_root=sub_repo, git_service=fake_git)
            tx.start_transaction(
                target="@goldfish//emulator/libs/async:tidy", level=2
            )
            fake_git.seed_commit(
                "step2222", "style: step", parents=("anchor1111",)
            )
            policy = ActorPolicy.for_testing(actor_kind=ActorKind.GROUP_AGENT)

            final_sha = finalize_transaction(
                tx,
                "@goldfish//emulator/libs/async:tidy",
                level=2,
                bug_id="123456",
                upload=True,
                actor_policy=policy,
                repo_dir=sub_repo,
            )
            self.assertIsNotNone(final_sha)
            self.assertEqual(len(fake_git.repo_upload_calls), 1)
            call = fake_git.repo_upload_calls[0]
            self.assertEqual(call.repo_dir, sub_repo)
            self.assertEqual(
                call.args,
                (
                    "upload", ".", "--cbr", "-y",
                    "-o", "nokeycheck", "-o", "notify=OWNER",
                ),
            )
            self.assertNotIn("--label", call.args)
            self.assertIs(call.actor_policy, policy)

    def test_finalize_transaction_propagates_upload_failure_and_policy_errors(
        self,
    ):
        policy = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
        fake_git = FakeGitService(repo_root=Path("/tmp/sub"))
        fake_git.queue_repo_upload_response(returncode=1, stderr="rejected 测试_🚀_é")
        mock_tx = MagicMock()
        mock_tx.finalize_and_squash.return_value = "abcdef1234567890"

        with self.assertRaisesRegex(RuntimeError, "rejected 测试_🚀_é"):
            finalize_transaction(
                mock_tx,
                "@goldfish//emulator/libs/async:tidy",
                level=1,
                upload=True,
                git_service=fake_git,
                actor_policy=policy,
                repo_dir=Path("/tmp/sub"),
            )

        def _deny_auth_hook(inv, pol, *, cwd=None) -> None:
            del inv, pol, cwd
            raise AuthError("gate blocked")

        runner = FakeProcessRunner()
        runner.queue_response(returncode=0, stdout="")  # git config push.negotiate
        prod_git = ProdGitService(
            runner,
            actor_policy=policy,
            pre_push_hook=_deny_auth_hook,
        )
        with self.assertRaisesRegex(AuthError, "gate blocked"):
            finalize_transaction(
                mock_tx,
                "@goldfish//emulator/libs/async:tidy",
                level=2,
                upload=True,
                git_service=prod_git,
                actor_policy=policy,
                repo_dir=Path("/tmp/sub"),
            )

    def test_finalize_transaction_respects_injected_process_runner_over_tx_git_service(
        self,
    ):
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_dir = Path(tmpdir).resolve()
            # Default tx wraps live ProdGitService; passing process_runner= must
            # route upload_cl through the injected runner instead of tx.git_service.
            tx = GitTransactionContext(workspace_root=repo_dir)
            runner = FakeProcessRunner()
            runner.queue_response(returncode=0, stdout="")  # git config
            runner.queue_response(returncode=0, stdout="uploaded\n")  # repo upload
            policy = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
            with patch.object(
                tx, "finalize_and_squash", return_value="abcdef1234567890"
            ):
                sha = finalize_transaction(
                    tx,
                    "@goldfish//emulator/libs/async:tidy",
                    level=2,
                    upload=True,
                    process_runner=runner,
                    actor_policy=policy,
                    repo_dir=repo_dir,
                )
            self.assertEqual(sha, "abcdef1234567890")
            self.assertEqual(
                [c.args[:2] for c in runner.calls],
                [("git", "config"), ("repo", "upload")],
            )

    def test_finalize_transaction_skips_upload_when_no_commit_produced(self):
        fake_git = FakeGitService(repo_root=Path("/tmp/sub"))
        mock_tx = MagicMock()
        mock_tx.finalize_and_squash.return_value = None
        captured = StringIO()
        with patch("sys.stdout", captured):
            sha = finalize_transaction(
                mock_tx,
                "@goldfish//emulator/libs/async:tidy",
                level=1,
                upload=True,
                git_service=fake_git,
                repo_dir=Path("/tmp/sub"),
            )
        self.assertIsNone(sha)
        self.assertEqual(fake_git.repo_upload_calls, [])
        self.assertIn("skipping Gerrit upload", captured.getvalue())

    def test_tidy_fix_targetless_status_abort_continue_probes_subrepos(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            super_root = Path(tmpdir).resolve()
            goldfish_dir = super_root / "hardware" / "generic" / "goldfish"
            aemu_dir = super_root / "hardware" / "google" / "aemu"
            (goldfish_dir / ".git").mkdir(parents=True)
            (aemu_dir / ".git").mkdir(parents=True)

            active_tx = ActiveTransaction(
                anchor_commit="1234567890abcdef",
                target="@goldfish//emulator/libs/async:tidy",
                level=2,
                latest_symbol_old="oldSym",
                latest_symbol_new="new_sym",
                status="IN_PROGRESS",
            )
            aborted_roots: list[Path] = []

            def _make_fake_tx_cls(active_by_root: dict[Path, ActiveTransaction]):
                class _FakeTx:
                    def __init__(self, workspace_root, target=None, git_service=None):
                        del target, git_service
                        self.workspace_root = Path(workspace_root)

                    def get_active_transaction(self, workspace_root, git_service=None):
                        del git_service
                        return active_by_root.get(Path(workspace_root))

                    def abort_transaction(self, anchor_commit=None):
                        aborted_roots.append((self.workspace_root, anchor_commit))

                return _FakeTx

            def _base_args(**overrides):
                defaults = dict(
                    target=None,
                    target_flag=None,
                    level=1,
                    test=None,
                    dry_run=False,
                    force=False,
                    upload=False,
                    bug=None,
                    continue_tx=False,
                    abort=False,
                    status=False,
                    json=False,
                )
                defaults.update(overrides)
                return argparse.Namespace(**defaults)

            # Target-less --status finds active transaction inside goldfish sub-repo.
            single_cls = _make_fake_tx_cls({goldfish_dir: active_tx})
            with (
                patch("commands.tidy.fix_cmd.get_source_directory", return_value=str(super_root)),
                patch("commands.tidy.fix_cmd.GitTransactionContext", single_cls),
            ):
                buf_json = StringIO()
                with patch("sys.stdout", buf_json):
                    handle_tidy_fix(_base_args(status=True, json=True))
                payload = json.loads(buf_json.getvalue())
                self.assertTrue(payload["active"])
                self.assertEqual(payload["target"], active_tx.target)

                # Target-less --abort (text & JSON) aborts against goldfish sub-repo.
                buf_abort = StringIO()
                with patch("sys.stdout", buf_abort):
                    res_abort = handle_tidy_fix(_base_args(abort=True, json=False))
                self.assertTrue(res_abort.ok)
                self.assertEqual(aborted_roots[-1], (goldfish_dir, active_tx.anchor_commit))

                buf_abort_json = StringIO()
                with patch("sys.stdout", buf_abort_json):
                    res_abort_json = handle_tidy_fix(_base_args(abort=True, json=True))
                self.assertTrue(res_abort_json.ok)

            # Empty superproject returns active=False (text & JSON) and aborted=False.
            empty_cls = _make_fake_tx_cls({})
            with (
                patch("commands.tidy.fix_cmd.get_source_directory", return_value=str(super_root)),
                patch("commands.tidy.fix_cmd.GitTransactionContext", empty_cls),
            ):
                buf_none_txt = StringIO()
                with patch("sys.stdout", buf_none_txt):
                    handle_tidy_fix(_base_args(status=True, json=False))
                self.assertIn("No active tidy", buf_none_txt.getvalue())

                buf_none_json = StringIO()
                with patch("sys.stdout", buf_none_json):
                    handle_tidy_fix(_base_args(status=True, json=True))
                self.assertFalse(json.loads(buf_none_json.getvalue())["active"])

                buf_abort_none = StringIO()
                with patch("sys.stdout", buf_abort_none):
                    res_none = handle_tidy_fix(_base_args(abort=True, json=False))
                self.assertTrue(res_none.ok)
                self.assertIn("No active transaction", buf_abort_none.getvalue())

                buf_abort_none_json = StringIO()
                with patch("sys.stdout", buf_abort_none_json):
                    res_none_j = handle_tidy_fix(_base_args(abort=True, json=True))
                self.assertTrue(res_none_j.ok)

            # Multiple active sub-repos fail closed with UsageError on --status / --continue.
            both_cls = _make_fake_tx_cls({goldfish_dir: active_tx, aemu_dir: active_tx})
            with (
                patch("commands.tidy.fix_cmd.get_source_directory", return_value=str(super_root)),
                patch("commands.tidy.fix_cmd.GitTransactionContext", both_cls),
            ):
                with self.assertRaisesRegex(UsageError, "Multiple active tidy"):
                    handle_tidy_fix(_base_args(status=True))
                with self.assertRaisesRegex(UsageError, "Multiple active tidy"):
                    handle_tidy_fix(_base_args(continue_tx=True))

            # Empty target returns root; symlinked duplicate candidate is deduped.
            self.assertEqual(
                resolve_tidy_repo_dir(str(super_root), None, None), super_root
            )
            self.assertEqual(_candidate_repo_dirs(goldfish_dir), [goldfish_dir])
            (super_root / ".git").mkdir()
            (super_root / "external").mkdir()
            (super_root / "external" / "qemu").symlink_to(goldfish_dir)
            self.assertEqual(
                _candidate_repo_dirs(super_root),
                [super_root, goldfish_dir, aemu_dir],
            )

    def test_tidy_fix_command_threads_ctx_and_resolved_subrepo_to_finalize(
        self,
    ):
        with tempfile.TemporaryDirectory() as tmpdir:
            super_root = Path(tmpdir).resolve()
            goldfish_dir = super_root / "hardware" / "generic" / "goldfish"
            (goldfish_dir / ".git").mkdir(parents=True)
            ctx = ExecutionContext.for_testing()
            args = argparse.Namespace(
                target="@goldfish//emulator/libs/async:tidy",
                target_flag=None,
                level=2,
                test=None,
                dry_run=False,
                force=True,
                upload=True,
                bug="42",
                checks=None,
                continue_tx=False,
                abort=False,
                status=False,
                model="auto",
                json=False,
            )
            fake_yaml = super_root / "fixes.yaml"
            fake_yaml.write_text("", encoding="utf-8")
            lvl2_diag = TidyDiagnostic(
                name="readability-identifier-naming",
                file_path="foo.cc",
                line=10,
                column=5,
                message="invalid case style for 'oldSym' to 'new_sym'",
                level=2,
            )
            with (
                patch("commands.tidy.fix_cmd.get_source_directory", return_value=str(super_root)),
                patch("commands.tidy.fix_cmd.BazelRunner"),
                patch("commands.tidy.fix_cmd.CompilerOracle"),
                patch("commands.tidy.fix_cmd.AgentDispatcher"),
                patch(
                    "commands.tidy.fix_cmd.resolve_report_targets",
                    return_value=["@goldfish//emulator/libs/async:tidy_report"],
                ),
                patch(
                    "commands.tidy.fix_cmd.resolve_dependent_targets",
                    return_value=["@goldfish//emulator/libs/async:all"],
                ),
                patch("commands.tidy.fix_cmd.Level1RefactoringEngine") as mock_l1_cls,
                patch("commands.tidy.fix_cmd.GitNativeRefactoringEngine"),
                patch("commands.tidy.fix_cmd.GitTransactionContext") as mock_tx_cls,
                patch("lib.tidy_engine._find_yaml_file", return_value=fake_yaml),
                patch("lib.tidy_runner.parse_fixes_yaml", return_value=[lvl2_diag]),
                patch("commands.tidy.fix_cmd.finalize_transaction") as mock_fin,
            ):
                mock_tx_cls.return_value.start_transaction.return_value = "a" * 40
                res = TidyFixCommand().execute(args, ctx)
            self.assertTrue(res.ok)
            l1_kwargs = mock_l1_cls.return_value.run_level1_remediation.call_args.kwargs
            self.assertEqual(l1_kwargs["repo_dir"], goldfish_dir)
            self.assertIs(l1_kwargs["git_service"], ctx.git_service)
            self.assertIs(l1_kwargs["process_runner"], ctx.process_runner)
            self.assertIs(l1_kwargs["actor_policy"], ctx.actor_policy)

            fin_kwargs = mock_fin.call_args.kwargs
            self.assertEqual(fin_kwargs["repo_dir"], goldfish_dir)
            self.assertIs(fin_kwargs["git_service"], ctx.git_service)
            self.assertIs(fin_kwargs["actor_policy"], ctx.actor_policy)
            self.assertEqual(
                mock_tx_cls.call_args.kwargs["workspace_root"], goldfish_dir
            )


if __name__ == "__main__":
    unittest.main()
