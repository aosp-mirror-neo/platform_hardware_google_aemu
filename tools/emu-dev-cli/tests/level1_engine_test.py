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

"""Unit tests for lib.level1_engine."""

from io import StringIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from core.actor_policy import ActorKind, ActorPolicy
from core.errors import AuthError
from core.git import FakeGitService
from core.process import FakeProcessRunner
from lib.level1_engine import Level1RefactoringEngine, _build_level1_fixup_prompt
from lib.tidy_types import TidyDiagnostic, TidyReplacement


class Level1EngineTest(unittest.TestCase):

    def test_build_level1_fixup_prompt(self):
        prompt = _build_level1_fixup_prompt("my_target", "error: undeclared identifier")
        self.assertIn("my_target", prompt)
        self.assertIn("error: undeclared identifier", prompt)

    @patch("lib.tidy_engine._find_yaml_file")
    @patch("lib.tidy_runner.parse_fixes_yaml")
    def test_run_level1_remediation_clean_target(self, mock_parse, mock_find):
        mock_find.return_value = Path("/mock/fixes.yaml")
        mock_parse.return_value = []
        mock_runner = MagicMock()
        mock_oracle = MagicMock()
        mock_dispatcher = MagicMock()
        mock_tx = MagicMock()
        mock_tx.is_tree_clean.return_value = True

        engine = Level1RefactoringEngine(
            mock_runner, mock_oracle, mock_dispatcher, "/mock/source"
        )
        res = engine.run_level1_remediation(
            target="@goldfish//emulator/libs/async:tidy",
            report_target="@goldfish//emulator/libs/async:tidy_report",
            tx=mock_tx,
        )
        self.assertTrue(res)

    def test_run_level1_remediation_reraises_emu_cli_and_runtime_errors(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            yaml_path = Path(tmpdir) / "fixes.yaml"
            yaml_path.write_text("", encoding="utf-8")
            sub_repo = Path(tmpdir) / "goldfish_测试_🚀_é"
            sub_repo.mkdir()
            diag = TidyDiagnostic(
                name="modernize-use-nullptr",
                file_path="foo.cc",
                line=1,
                column=1,
                message="use nullptr",
                level=1,
                replacements=[
                    TidyReplacement(
                        file_path="foo.cc",
                        offset=0,
                        length=1,
                        replacement_text="nullptr",
                        line=1,
                        column=1,
                    )
                ],
            )
            fake_git = FakeGitService(repo_root=sub_repo)
            fake_runner = FakeProcessRunner()
            policy = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)

            for exc in (
                AuthError("policy blocked"),
                RuntimeError("upload failed"),
                TypeError("actor_policy must be ActorPolicy"),
                ValueError("invalid upload argument"),
            ):
                with self.subTest(exc_type=type(exc).__name__):
                    mock_runner = MagicMock()
                    mock_oracle = MagicMock()
                    mock_oracle.run_compilation_check.return_value = MagicMock(
                        success=True
                    )
                    mock_dispatcher = MagicMock()
                    mock_tx = MagicMock()
                    mock_tx.is_tree_clean.return_value = True
                    mock_tx.start_transaction.return_value = "a" * 40
                    engine = Level1RefactoringEngine(
                        mock_runner, mock_oracle, mock_dispatcher, tmpdir
                    )
                    with (
                        patch("lib.tidy_engine._find_yaml_file", return_value=yaml_path),
                        patch("lib.tidy_runner.parse_fixes_yaml", return_value=[diag]),
                        patch("lib.tidy_runner.apply_yaml_fixes", return_value=1),
                        patch.object(engine, "format_code"),
                        patch(
                            "lib.level1_engine.finalize_transaction",
                            side_effect=exc,
                        ) as mock_fin,
                    ):
                        with self.assertRaises(type(exc)):
                            engine.run_level1_remediation(
                                target="@goldfish//emulator/libs/async:tidy",
                                report_target="@goldfish//emulator/libs/async:tidy_report",
                                tx=mock_tx,
                                upload=True,
                                git_service=fake_git,
                                process_runner=fake_runner,
                                actor_policy=policy,
                                repo_dir=sub_repo,
                            )
                    self.assertIs(mock_fin.call_args.kwargs["git_service"], fake_git)
                    self.assertIs(
                        mock_fin.call_args.kwargs["process_runner"], fake_runner
                    )
                    self.assertIs(mock_fin.call_args.kwargs["actor_policy"], policy)
                    self.assertEqual(mock_fin.call_args.kwargs["repo_dir"], sub_repo)

    def test_run_level1_remediation_delegates_to_base_resolve_repo_dir(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            super_root = Path(tmpdir).resolve()
            goldfish_dir = super_root / "hardware" / "generic" / "goldfish"
            (goldfish_dir / ".git").mkdir(parents=True)
            yaml_path = super_root / "fixes.yaml"
            yaml_path.write_text("", encoding="utf-8")
            diag = TidyDiagnostic(
                name="modernize-use-nullptr",
                file_path="foo.cc",
                line=1,
                column=1,
                message="use nullptr",
                level=1,
                replacements=[
                    TidyReplacement(
                        file_path="foo.cc",
                        offset=0,
                        length=1,
                        replacement_text="nullptr",
                        line=1,
                        column=1,
                    )
                ],
            )
            fake_git = FakeGitService(inside_work_tree=False)
            fake_runner = FakeProcessRunner()
            mock_oracle = MagicMock()
            mock_oracle.run_compilation_check.return_value = MagicMock(success=True)
            mock_tx = MagicMock()
            mock_tx.is_tree_clean.return_value = True
            mock_tx.start_transaction.return_value = "a" * 40
            engine = Level1RefactoringEngine(
                MagicMock(), mock_oracle, MagicMock(), str(super_root)
            )
            with (
                patch("lib.tidy_engine._find_yaml_file", return_value=yaml_path),
                patch("lib.tidy_runner.parse_fixes_yaml", return_value=[diag]),
                patch("lib.tidy_runner.apply_yaml_fixes", return_value=1),
                patch.object(engine, "format_code") as mock_fmt,
                patch("lib.level1_engine.finalize_transaction") as mock_fin,
            ):
                ok = engine.run_level1_remediation(
                    target="@goldfish//emulator/libs/async:tidy",
                    report_target="@goldfish//emulator/libs/async:tidy_report",
                    tx=mock_tx,
                    git_service=fake_git,
                    process_runner=fake_runner,
                )
            self.assertTrue(ok)
            mock_fmt.assert_called_once_with(goldfish_dir)
            self.assertEqual(mock_fin.call_args.kwargs["repo_dir"], goldfish_dir)
            self.assertIs(
                mock_fin.call_args.kwargs["process_runner"], fake_runner
            )


if __name__ == "__main__":
    unittest.main()
