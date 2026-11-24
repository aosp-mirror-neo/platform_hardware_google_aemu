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
"""Integration and unit tests for formal-spec hygiene in `gerrit stack pre-upload`."""

from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import unittest

SRC_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))),
    "src",
)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from commands.gerrit.stack import (
    PreUploadArgs,
    PreUploadReport,
    Severity,
    StackPreUploadCommand,
)
from commands.gerrit.stack.formal_spec_adapter import run_formal_spec_hygiene
from commands.gerrit.stack.pre_upload import TargetCollector
from commands.gerrit.stack.pre_upload_checks import FormalSpecSyncCheck
from commands.gerrit.stack.pre_upload_types import (
    CHECK_COMMIT_MESSAGE,
    CHECK_FORMAL_SPEC_HYGIENE,
    ChangedFile,
    PreUploadTarget,
)
from core.context import ExecutionContext
from core.errors import ExitCode, SubprocessError
from core.git import GitService, ProdGitService
from core.process import (
    ProcessResult,
    ProcessRunner,
    SubprocessRunner,
)
from lib.commit_file_provider import (
    CommitFileProviderError,
    ShallowHistoryBoundaryError,
    TreeDiffEntry,
    WorkingTreeFileProvider,
)
from lib.formal.anchors import FormalGateError
from lib.formal.manifest import (
    VERIFICATION_MANIFEST_PATH,
    check_formal_spec_hygiene,
)
from lib.git_primitives import GitRefSnapshotError
from testlib.git_repo import TempGitRepo

GOOD_MESSAGE = (
    "feat(stack): Add pre-upload audit 测试_🚀_é\n\n"
    "Runs review checks locally so problems surface before upload.\n\n"
    "Bug: 580991599\n"
    "Test: python3 -m unittest\n"
    "Change-Id: I0123456789abcdef0123456789abcdef01234567\n")


def _formal_findings(report: PreUploadReport):
    return [
        f for f in report.targets[0].findings
        if f.check == CHECK_FORMAL_SPEC_HYGIENE
    ]


class _FailingCommandRunner(ProcessRunner):
    """ProcessRunner fake returning failing results for selected git subcommands."""

    def __init__(
        self,
        subcommands: tuple[str, ...],
        *,
        returncode: int = 128,
        stderr: str = "simulated git failure",
        timed_out: bool = False,
    ) -> None:
        self._inner = SubprocessRunner()
        self._subcommands = frozenset(subcommands)
        self._returncode = returncode
        self._stderr = stderr
        self._timed_out = timed_out
        self.intercepted: list[tuple[str, ...]] = []

    def run(self, args, **kwargs) -> ProcessResult:
        str_args = tuple(str(a) for a in args)
        if any(cmd in str_args for cmd in self._subcommands):
            self.intercepted.append(str_args)
            return ProcessResult(
                args=str_args,
                returncode=self._returncode,
                stderr=self._stderr,
                timed_out=self._timed_out,
            )
        return self._inner.run(args, **kwargs)


class _RecordingRunner(ProcessRunner):
    """ProcessRunner delegate that records executed command argument tuples."""

    def __init__(self) -> None:
        self._inner = SubprocessRunner()
        self.commands: list[tuple[str, ...]] = []

    def run(self, args, **kwargs) -> ProcessResult:
        self.commands.append(tuple(str(a) for a in args))
        return self._inner.run(args, **kwargs)


class _StubFormalHygieneProvider:
    """Explicit `FormalHygieneProvider` test double for non-git unit tests."""

    def __init__(
        self,
        diffs: tuple[TreeDiffEntry, ...],
        *,
        base_blobs: dict[str, str] | None = None,
        tip_blobs: dict[str, str] | None = None,
    ) -> None:
        self._diffs = diffs
        self._base_blobs = dict(base_blobs or {})
        self._tip_blobs = dict(tip_blobs or {})
        self._base_ref: str | None = None

    def diff_trees(
        self,
        tree_a: str,
        tree_b: str,
        *,
        detect_renames: bool = True,
        detect_copies: bool = False,
    ) -> tuple[TreeDiffEntry, ...]:
        del tree_b, detect_renames, detect_copies
        self._base_ref = tree_a
        return self._diffs

    def read_blob_text(
        self,
        commit_sha: str,
        rel_path: str,
        *,
        max_bytes: int | None = None,
        encoding_errors: str = "replace",
    ) -> str | None:
        del max_bytes, encoding_errors
        if commit_sha == self._base_ref:
            return self._base_blobs.get(rel_path)
        return self._tip_blobs.get(rel_path)


class FormalSpecSyncPreUploadTest(unittest.TestCase):
    """Tests `formal_spec_adapter` and `FormalSpecSyncCheck` end to end."""

    def _run_real(self, repo: TempGitRepo,
                  **kwargs) -> tuple[PreUploadReport, int]:
        ctx = ExecutionContext.for_testing(
            "/tmp/emu-formal-pre-upload",
            services={"git_service": ProdGitService()})
        res = StackPreUploadCommand().execute(
            PreUploadArgs(repo=str(repo.path), **kwargs), ctx)
        return res.data, int(res)

    @staticmethod
    def _seed_valid_manifest(repo: TempGitRepo) -> str:
        repo.write_file("docs/verification/Spec.tla",
                        "---- MODULE Spec ----\n====\n")
        repo.write_file(
            VERIFICATION_MANIFEST_PATH,
            '{"obligations":[{"obligation_id":"ob1","spec_path":"docs/verification/Spec.tla"}]}',
        )
        repo.git.add(["docs"], cwd=repo.path, check=True)
        repo.git.commit(GOOD_MESSAGE, cwd=repo.path, check=True)
        return repo.head_sha()

    def test_spec_hygiene_violation_details_preserve_distinct_stray_paths(
            self) -> None:
        with TempGitRepo() as repo:
            base = repo.head_sha()
            repo.write_file("a.tla", "---- MODULE A ----\n====\n")
            repo.write_file("dir/a.tla", "---- MODULE DirA ----\n====\n")
            repo.git.add(["a.tla", "dir/a.tla"], cwd=repo.path, check=True)
            repo.git.commit(GOOD_MESSAGE, cwd=repo.path, check=True)
            res = check_formal_spec_hygiene(
                WorkingTreeFileProvider(repo.path).git_provider, base, "HEAD")
            self.assertFalse(res.ok)
            self.assertEqual(len(res.violation_details), len(res.violations))
            self.assertEqual({v.path for v in res.violation_details},
                             {"a.tla", "dir/a.tla"})

    def test_spec_hygiene_violation_details_report_deleted_registered_spec(
            self) -> None:
        with TempGitRepo() as repo:
            self._seed_valid_manifest(repo)
            base = repo.head_sha()
            repo.git.run_git(["rm", "docs/verification/Spec.tla"],
                             cwd=repo.path,
                             check=True)
            repo.git.commit(GOOD_MESSAGE, cwd=repo.path, check=True)
            res = check_formal_spec_hygiene(
                WorkingTreeFileProvider(repo.path).git_provider, base, "HEAD")
            self.assertFalse(res.ok)
            self.assertTrue(
                any(v.path == "docs/verification/Spec.tla"
                    and "cannot be deleted" in v.message
                    for v in res.violation_details),
                res.violation_details,
            )

    def test_spec_hygiene_violation_details_report_missing_registered_spec(
            self) -> None:
        with TempGitRepo() as repo:
            self._seed_valid_manifest(repo)
            base = repo.head_sha()
            repo.commit_file(
                VERIFICATION_MANIFEST_PATH,
                '{"obligations":['
                '{"obligation_id":"ob1","spec_path":"docs/verification/Spec.tla"},'
                '{"obligation_id":"ob2","spec_path":"docs/verification/Missing.tla"}]}',
                GOOD_MESSAGE,
            )
            res = check_formal_spec_hygiene(
                WorkingTreeFileProvider(repo.path).git_provider, base, "HEAD")
            self.assertFalse(res.ok)
            self.assertEqual(len(res.violation_details), 1)
            self.assertEqual(res.violation_details[0].path,
                             "docs/verification/Missing.tla")
            self.assertIn("missing or empty", res.violation_details[0].message)

    def test_formal_spec_sync_committed_zero_byte_and_stray_specs_blocked(
            self) -> None:
        cases = (
            ("stray/Empty.tla", ""),
            ("stray/Empty.lean", ""),
            ("stray/Empty.smt2", ""),
            ("stray/lakefile.toml", ""),
            ("stray/Model.tla", "---- MODULE Model ----\n====\n"),
            ("docs/verification/Model.cfg", "INIT Init\n"),
            ("stray/Proof.lean", "theorem t : True := trivial\n"),
            ("stray/check.smt2", "(check-sat)\n"),
            ("stray/sub/lakefile.toml", 'name = "pkg"\n'),
        )
        with TempGitRepo() as repo:
            base = repo.head_sha()
            for idx, (rel, content) in enumerate(cases):
                with self.subTest(rel=rel):
                    repo.create_branch(f"stray_{idx}",
                                       start_point=base,
                                       checkout=True)
                    repo.commit_file(rel, content, GOOD_MESSAGE)
                    report, exit_code = self._run_real(repo, commit="HEAD")
                    self.assertEqual(exit_code, int(ExitCode.FAILURE), rel)
                    findings = _formal_findings(report)
                    self.assertTrue(findings, rel)
                    self.assertEqual(findings[0].severity, Severity.ERROR)
                    self.assertEqual(findings[0].path, rel)

    def test_formal_spec_sync_clean_non_formal_commit_passes(self) -> None:
        with TempGitRepo() as repo:
            self._seed_valid_manifest(repo)
            repo.commit_file("src/clean.py",
                             "def ok() -> int:\n    return 1\n", GOOD_MESSAGE)
            report, code = self._run_real(repo, commit="HEAD")
            self.assertEqual(code, 0, report.targets[0].findings)
            self.assertEqual(_formal_findings(report), [])

    def test_formal_spec_sync_working_tree_untracked_zero_byte_spec_blocked(
            self) -> None:
        with TempGitRepo() as repo:
            self._seed_valid_manifest(repo)
            repo.write_file("stray/untracked_empty.tla", "")
            report, code = self._run_real(repo, working_tree=True)
            self.assertEqual(code, int(ExitCode.FAILURE))
            findings = _formal_findings(report)
            self.assertEqual(len(findings), 1)
            self.assertEqual(findings[0].severity, Severity.ERROR)
            self.assertEqual(findings[0].path, "stray/untracked_empty.tla")
            self.assertIn("0-byte", findings[0].message)

    def test_formal_spec_sync_working_tree_weakened_manifest_blocked(
            self) -> None:
        with TempGitRepo() as repo:
            self._seed_valid_manifest(repo)
            weak_manifest = (
                '{"obligations":[{"obligation_id":"ob1",'
                '"spec_path":"docs/verification/Spec.tla","required":false}]}')
            repo.write_file(VERIFICATION_MANIFEST_PATH, weak_manifest)
            report, code = self._run_real(repo, working_tree=True)
            self.assertEqual(code, int(ExitCode.FAILURE))
            findings = _formal_findings(report)
            self.assertEqual(len(findings), 1)
            self.assertEqual(findings[0].severity, Severity.ERROR)
            self.assertEqual(findings[0].path, VERIFICATION_MANIFEST_PATH)
            self.assertIn("weakened", findings[0].message)

    def test_formal_spec_sync_working_tree_deleted_manifest_blocked(
            self) -> None:
        with TempGitRepo() as repo:
            self._seed_valid_manifest(repo)
            (repo.path / VERIFICATION_MANIFEST_PATH).unlink()
            report, code = self._run_real(repo, working_tree=True)
            self.assertEqual(code, int(ExitCode.FAILURE))
            findings = _formal_findings(report)
            self.assertEqual(len(findings), 1)
            self.assertEqual(findings[0].severity, Severity.ERROR)
            self.assertEqual(findings[0].path, VERIFICATION_MANIFEST_PATH)
            self.assertIn("cannot be deleted", findings[0].message)

    def test_formal_spec_sync_committed_deleted_manifest_blocked(self) -> None:
        with TempGitRepo() as repo:
            self._seed_valid_manifest(repo)
            repo.git.run_git(["rm", VERIFICATION_MANIFEST_PATH],
                             cwd=repo.path,
                             check=True)
            repo.git.commit(GOOD_MESSAGE, cwd=repo.path, check=True)
            report, code = self._run_real(repo, commit="HEAD")
            self.assertEqual(code, int(ExitCode.FAILURE))
            findings = _formal_findings(report)
            self.assertEqual(len(findings), 1)
            self.assertEqual(findings[0].severity, Severity.ERROR)
            self.assertEqual(findings[0].path, VERIFICATION_MANIFEST_PATH)
            self.assertIn("cannot be deleted", findings[0].message)

    def test_formal_spec_sync_committed_weakened_manifest_blocked(
            self) -> None:
        with TempGitRepo() as repo:
            self._seed_valid_manifest(repo)
            weak_manifest = (
                '{"obligations":[{"obligation_id":"ob1",'
                '"spec_path":"docs/verification/Spec.tla","required":false}]}')
            repo.commit_file(VERIFICATION_MANIFEST_PATH, weak_manifest,
                             GOOD_MESSAGE)
            report, code = self._run_real(repo, commit="HEAD")
            self.assertEqual(code, int(ExitCode.FAILURE))
            findings = _formal_findings(report)
            self.assertEqual(len(findings), 1)
            self.assertEqual(findings[0].severity, Severity.ERROR)
            self.assertEqual(findings[0].path, VERIFICATION_MANIFEST_PATH)
            self.assertIn("weakened", findings[0].message)

    def test_formal_spec_sync_committed_renamed_spec_blocked(self) -> None:
        with TempGitRepo() as repo:
            self._seed_valid_manifest(repo)
            repo.git.run_git(
                [
                    "mv", "docs/verification/Spec.tla",
                    "docs/verification/RenamedSpec.tla"
                ],
                cwd=repo.path,
                check=True,
            )
            repo.git.commit(GOOD_MESSAGE, cwd=repo.path, check=True)
            report, code = self._run_real(repo, commit="HEAD")
            self.assertEqual(code, int(ExitCode.FAILURE))
            findings = _formal_findings(report)
            self.assertEqual(len(findings), 3)
            self.assertTrue(all(f.severity == Severity.ERROR
                                for f in findings))
            self.assertEqual(
                {f.path for f in findings},
                {
                    "docs/verification/Spec.tla",
                    "docs/verification/RenamedSpec.tla",
                },
            )

    def test_formal_spec_sync_committed_renamed_manifest_blocked(self) -> None:
        with TempGitRepo() as repo:
            self._seed_valid_manifest(repo)
            repo.git.run_git(
                [
                    "mv", VERIFICATION_MANIFEST_PATH,
                    "docs/verification/archived.json"
                ],
                cwd=repo.path,
                check=True,
            )
            repo.git.commit(GOOD_MESSAGE, cwd=repo.path, check=True)
            report, code = self._run_real(repo, commit="HEAD")
            self.assertEqual(code, int(ExitCode.FAILURE))
            findings = _formal_findings(report)
            self.assertEqual(len(findings), 1)
            self.assertEqual(findings[0].severity, Severity.ERROR)
            self.assertEqual(findings[0].path, VERIFICATION_MANIFEST_PATH)
            self.assertIn("cannot be deleted", findings[0].message)

    def test_formal_spec_sync_committed_monotonic_manifest_update_passes(
            self) -> None:
        with TempGitRepo() as repo:
            self._seed_valid_manifest(repo)
            repo.write_file("docs/verification/Spec2.lean",
                            "theorem ok : True := trivial\n")
            repo.write_file(
                VERIFICATION_MANIFEST_PATH,
                '{"obligations":['
                '{"obligation_id":"ob1","spec_path":"docs/verification/Spec.tla"},'
                '{"obligation_id":"ob2","spec_path":"docs/verification/Spec2.lean"}]}',
            )
            repo.git.add(["docs"], cwd=repo.path, check=True)
            repo.git.commit(GOOD_MESSAGE, cwd=repo.path, check=True)
            report, code = self._run_real(repo, commit="HEAD")
            self.assertEqual(code, 0, report.targets[0].findings)
            self.assertEqual(_formal_findings(report), [])

    def test_formal_spec_sync_unborn_head_working_tree_tracks_staged_unstaged_intent_and_symlink(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            unborn = TempGitRepo(Path(tmp) /
                                 "unborn").init(initial_commit_msg=None)
            unborn.write_file("stray/Staged.tla",
                              "---- MODULE Staged ----\n====\n")
            unborn.git.add(["stray/Staged.tla"], cwd=unborn.path, check=True)
            unborn.write_file("emulator/edited.cc", "int x = 1;\n")
            unborn.git.add(["emulator/edited.cc"], cwd=unborn.path, check=True)
            unborn.write_file(
                "emulator/edited.cc",
                'int x = 1;\nabsl::Status f() { return absl::UnknownError("bad"); }\n',
            )
            unborn.write_file(
                "emulator/intent.cc",
                'absl::Status g() { return absl::InternalError("bad"); }\n',
            )
            unborn.git.run_git(["add", "-N", "emulator/intent.cc"],
                               cwd=unborn.path,
                               check=True)
            unborn.write_file("stray/ReplacedByLink.tla",
                              "---- MODULE L ----\n====\n")
            unborn.git.add(["stray/ReplacedByLink.tla"],
                           cwd=unborn.path,
                           check=True)
            (unborn.path / "stray/ReplacedByLink.tla").unlink()
            os.symlink("/etc/passwd", unborn.path / "stray/ReplacedByLink.tla")
            unborn.write_file("stray/Untracked.lean", "")

            report, code = self._run_real(unborn, working_tree=True)
            self.assertEqual(code, int(ExitCode.FAILURE))
            formal = _formal_findings(report)
            self.assertEqual(
                {f.path for f in formal},
                {
                    "stray/Staged.tla", "stray/ReplacedByLink.tla",
                    "stray/Untracked.lean"
                },
            )
            symlink_finding = next(f for f in formal
                                   if f.path == "stray/ReplacedByLink.tla")
            self.assertIn("120000", symlink_finding.message)
            err_findings = [
                f for f in report.targets[0].findings
                if f.check == "error-messages"
            ]
            self.assertEqual(
                {(f.path, f.line) for f in err_findings},
                {("emulator/edited.cc", 2), ("emulator/intent.cc", 1)},
            )

    def test_formal_spec_sync_root_commit_stray_spec_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root_repo = TempGitRepo(Path(tmp) /
                                    "root").init(initial_commit_msg=None)
            root_sha = root_repo.commit_file("stray/Root.tla",
                                             "---- MODULE Root ----\n====\n",
                                             GOOD_MESSAGE)
            report, code = self._run_real(root_repo, commit=root_sha)
            self.assertEqual(code, int(ExitCode.FAILURE))
            findings = _formal_findings(report)
            self.assertEqual(len(findings), 1)
            self.assertEqual(findings[0].severity, Severity.ERROR)
            self.assertEqual(findings[0].path, "stray/Root.tla")

    def test_formal_spec_sync_committed_quoted_space_unicode_with_mnemonic_prefix(
            self) -> None:
        with TempGitRepo() as repo:
            repo.set_config("diff.mnemonicPrefix", "true")
            repo.set_config("diff.noprefix", "true")
            repo.set_config("core.quotePath", "true")
            repo.commit_file("stray/my spec 测试.tla",
                             "---- MODULE S ----\n====\n", GOOD_MESSAGE)
            report, code = self._run_real(repo, commit="HEAD")
            self.assertEqual(code, int(ExitCode.FAILURE))
            findings = _formal_findings(report)
            self.assertEqual(len(findings), 1)
            self.assertEqual(findings[0].severity, Severity.ERROR)
            self.assertEqual(findings[0].path, "stray/my spec 测试.tla")

    def test_formal_spec_sync_committed_symlink_spec_blocked(self) -> None:
        with TempGitRepo() as repo:
            (repo.path / "stray").mkdir(parents=True, exist_ok=True)
            (repo.path / "stray" / "target.txt").write_text("hi\n",
                                                            encoding="utf-8")
            os.symlink("target.txt",
                       repo.path / "stray" / "committed_link.tla")
            repo.git.add(["stray/target.txt", "stray/committed_link.tla"],
                         cwd=repo.path,
                         check=True)
            repo.git.commit(GOOD_MESSAGE, cwd=repo.path, check=True)
            report, code = self._run_real(repo, commit="HEAD")
            self.assertEqual(code, int(ExitCode.FAILURE))
            findings = _formal_findings(report)
            self.assertEqual(len(findings), 1)
            self.assertEqual(findings[0].severity, Severity.ERROR)
            self.assertEqual(findings[0].path, "stray/committed_link.tla")
            self.assertIn("120000", findings[0].message)

    def test_formal_spec_sync_working_tree_escaping_and_dangling_symlinks_blocked(
            self) -> None:
        with TempGitRepo() as repo:
            (repo.path / "stray").mkdir(parents=True, exist_ok=True)
            os.symlink("/etc/passwd", repo.path / "stray" / "evil.tla")
            os.symlink("missing.tla", repo.path / "stray" / "broken.tla")
            report, code = self._run_real(repo, working_tree=True)
            self.assertEqual(code, int(ExitCode.FAILURE))
            findings = _formal_findings(report)
            self.assertEqual(len(findings), 2)
            self.assertTrue(
                all(f.severity == Severity.ERROR and "120000" in f.message
                    for f in findings))
            self.assertEqual({f.path for f in findings},
                             {"stray/evil.tla", "stray/broken.tla"})

    def test_formal_spec_sync_working_tree_modified_internal_symlink_blocked(
            self) -> None:
        # Modified committed symlinks emit git diffs with an empty `new_mode`,
        # so `--working-tree` must still detect mode 120000 on disk.
        with TempGitRepo() as repo:
            repo.write_file("docs/verification/TargetA.tla",
                            "---- MODULE TargetA ----\n====\n")
            repo.write_file("docs/verification/TargetB.tla",
                            "---- MODULE TargetB ----\n====\n")
            os.symlink("TargetA.tla", repo.path / "docs/verification/Spec.tla")
            repo.write_file(
                VERIFICATION_MANIFEST_PATH,
                '{"obligations":[{"obligation_id":"ob1","spec_path":"docs/verification/Spec.tla"}]}',
            )
            repo.git.add(["docs"], cwd=repo.path, check=True)
            repo.git.commit(GOOD_MESSAGE, cwd=repo.path, check=True)

            (repo.path / "docs/verification/Spec.tla").unlink()
            os.symlink("TargetB.tla", repo.path / "docs/verification/Spec.tla")
            mod_report, mod_code = self._run_real(repo, working_tree=True)
            self.assertEqual(mod_code, int(ExitCode.FAILURE))
            mod_findings = _formal_findings(mod_report)
            self.assertTrue(
                any(f.path == "docs/verification/Spec.tla"
                    and "120000" in f.message for f in mod_findings),
                mod_findings,
            )

    def test_formal_spec_sync_working_tree_renamed_internal_symlink_blocked(
            self) -> None:
        # 100%-renamed committed symlinks emit git diffs with an empty `new_mode`,
        # so `--working-tree` must still detect mode 120000 on disk.
        with TempGitRepo() as repo:
            repo.write_file("docs/verification/RealSpec.tla",
                            "---- MODULE RealSpec ----\n====\n")
            os.symlink("RealSpec.tla",
                       repo.path / "docs/verification/OldLink.tla")
            repo.write_file(
                VERIFICATION_MANIFEST_PATH,
                '{"obligations":[{"obligation_id":"ob1","spec_path":"docs/verification/Spec.tla"}]}',
            )
            repo.git.add(["docs"], cwd=repo.path, check=True)
            repo.git.commit(GOOD_MESSAGE, cwd=repo.path, check=True)

            repo.git.run_git(
                [
                    "mv",
                    "docs/verification/OldLink.tla",
                    "docs/verification/Spec.tla",
                ],
                cwd=repo.path,
                check=True,
            )
            ren_report, ren_code = self._run_real(repo, working_tree=True)
            self.assertEqual(ren_code, int(ExitCode.FAILURE))
            ren_findings = _formal_findings(ren_report)
            self.assertTrue(
                any(f.path == "docs/verification/Spec.tla"
                    and "120000" in f.message for f in ren_findings),
                ren_findings,
            )

    def test_formal_spec_sync_subrepo_manifest_passes(self) -> None:
        with TempGitRepo() as repo:
            sub_mf = f"tools/emu-dev-cli/{VERIFICATION_MANIFEST_PATH}"
            sub_spec = "tools/emu-dev-cli/docs/verification/SubSpec.tla"
            repo.write_file(sub_spec, "---- MODULE SubSpec ----\n====\n")
            repo.write_file(
                sub_mf,
                '{"obligations":[{"obligation_id":"s1",'
                '"spec_path":"docs/verification/SubSpec.tla"}]}',
            )
            repo.git.add(["tools"], cwd=repo.path, check=True)
            repo.git.commit(GOOD_MESSAGE, cwd=repo.path, check=True)
            sub_ok_report, sub_ok_code = self._run_real(repo, commit="HEAD")
            self.assertEqual(sub_ok_code, 0, sub_ok_report.targets[0].findings)

    def test_formal_spec_sync_subrepo_manifest_blocks_weakening(self) -> None:
        with TempGitRepo() as repo:
            sub_mf = f"tools/emu-dev-cli/{VERIFICATION_MANIFEST_PATH}"
            sub_spec = "tools/emu-dev-cli/docs/verification/SubSpec.tla"
            repo.write_file(sub_spec, "---- MODULE SubSpec ----\n====\n")
            repo.write_file(
                sub_mf,
                '{"obligations":[{"obligation_id":"s1",'
                '"spec_path":"docs/verification/SubSpec.tla"}]}',
            )
            repo.git.add(["tools"], cwd=repo.path, check=True)
            repo.git.commit(GOOD_MESSAGE, cwd=repo.path, check=True)
            repo.commit_file(
                sub_mf,
                '{"obligations":[{"obligation_id":"s1",'
                '"spec_path":"docs/verification/SubSpec.tla","required":false}]}',
                GOOD_MESSAGE,
            )
            sub_weak_report, sub_weak_code = self._run_real(repo,
                                                            commit="HEAD")
            self.assertEqual(sub_weak_code, int(ExitCode.FAILURE))
            sub_weak = _formal_findings(sub_weak_report)
            self.assertEqual(len(sub_weak), 1)
            self.assertEqual(sub_weak[0].severity, Severity.ERROR)
            self.assertEqual(sub_weak[0].path, sub_mf)

    def test_formal_spec_sync_synthetic_deleted_manifest_blocked(self) -> None:
        provider = _StubFormalHygieneProvider(
            (TreeDiffEntry("D", VERIFICATION_MANIFEST_PATH, None, None, None), ),
            base_blobs={
                VERIFICATION_MANIFEST_PATH:
                '{"obligations":[{"obligation_id":"ob1"}]}'
            },
        )
        manifest_del = PreUploadTarget(
            label="abc1234",
            commit="b" * 40,
            commit_message=GOOD_MESSAGE,
            files=(),
            is_goldfish=False,
        )
        findings = FormalSpecSyncCheck(provider=provider).run(manifest_del)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].severity, Severity.ERROR)
        self.assertEqual(findings[0].path, VERIFICATION_MANIFEST_PATH)
        self.assertIn("cannot be deleted", findings[0].message)

    def test_formal_spec_sync_skippable_bad_path_preserves_manifest_rename_span(
            self) -> None:
        diff_text = (
            "diff --git a/bad\\path.py b/bad\\path.py\n"
            "--- a/bad\\path.py\n"
            "+++ b/bad\\path.py\n"
            "@@ -1 +1 @@\n"
            "-x = 1\n"
            "+x = 2\n"
            f"diff --git a/{VERIFICATION_MANIFEST_PATH} b/docs/verification/archived.json\n"
            "similarity index 100%\n"
            f"rename from {VERIFICATION_MANIFEST_PATH}\n"
            "rename to docs/verification/archived.json\n")
        manifest_txt = '{"obligations":[{"obligation_id":"ob1"}]}\n'
        with TempGitRepo() as repo:
            self._seed_valid_manifest(repo)
            repo.git.run_git(
                [
                    "mv", VERIFICATION_MANIFEST_PATH,
                    "docs/verification/archived.json"
                ],
                cwd=repo.path,
                check=True,
            )
            target = PreUploadTarget(
                label="working tree",
                commit="",
                commit_message=GOOD_MESSAGE,
                files=(ChangedFile("docs/verification/archived.json", {},
                                   manifest_txt), ),
                is_goldfish=False,
                repo_root=repo.path,
                diff_text=diff_text,
            )
            findings = FormalSpecSyncCheck().run(target)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].severity, Severity.ERROR)
        self.assertEqual(findings[0].path, VERIFICATION_MANIFEST_PATH)
        self.assertIn("cannot be deleted", findings[0].message)

    def test_formal_spec_sync_working_tree_staged_mv_manifest_blocked(
            self) -> None:
        with TempGitRepo() as repo:
            self._seed_valid_manifest(repo)
            repo.git.run_git(
                [
                    "mv", VERIFICATION_MANIFEST_PATH,
                    "docs/verification/archived.json"
                ],
                cwd=repo.path,
                check=True,
            )
            report, code = self._run_real(repo, working_tree=True)
            self.assertEqual(code, int(ExitCode.FAILURE))
            findings = _formal_findings(report)
            self.assertEqual(len(findings), 1)
            self.assertEqual(findings[0].severity, Severity.ERROR)
            self.assertEqual(findings[0].path, VERIFICATION_MANIFEST_PATH)
            self.assertIn("cannot be deleted", findings[0].message)

    def test_formal_spec_sync_synthetic_manifest_rename_and_replacement_blocked(
            self) -> None:
        old_mf = (
            '{"obligations":[{"obligation_id":"ob1",'
            '"spec_path":"docs/verification/Spec.tla","required":true}]}')
        new_mf = (
            '{"obligations":[{"obligation_id":"ob2",'
            '"spec_path":"docs/verification/Other.tla","required":true}]}')
        provider = _StubFormalHygieneProvider(
            (
                TreeDiffEntry("R", VERIFICATION_MANIFEST_PATH,
                              "docs/verification/archived.json", None, None),
                TreeDiffEntry("A", None, VERIFICATION_MANIFEST_PATH, None,
                              None, new_mode="100644"),
            ),
            base_blobs={
                VERIFICATION_MANIFEST_PATH: old_mf,
                "docs/verification/Spec.tla": "---- MODULE Spec ----\n====\n",
            },
            tip_blobs={
                "docs/verification/archived.json": old_mf,
                VERIFICATION_MANIFEST_PATH: new_mf,
                "docs/verification/Other.tla": "---- MODULE Other ----\n====\n",
            },
        )
        target = PreUploadTarget(
            label="abc1234",
            commit="f" * 40,
            commit_message=GOOD_MESSAGE,
            files=(),
            is_goldfish=False,
        )
        findings = FormalSpecSyncCheck(provider=provider).run(target)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].severity, Severity.ERROR)
        self.assertEqual(findings[0].path, VERIFICATION_MANIFEST_PATH)
        self.assertIn("ob1", findings[0].message)

    def test_formal_spec_sync_synthetic_copy_does_not_synthesize_pre_image(
            self) -> None:
        manifest_txt = (
            '{"obligations":[{"obligation_id":"ob1",'
            '"spec_path":"docs/verification/Spec.tla","required":true}]}\n')
        provider = _StubFormalHygieneProvider(
            (TreeDiffEntry("C", "docs/verification/template.json",
                           VERIFICATION_MANIFEST_PATH, None, None), ),
            tip_blobs={
                VERIFICATION_MANIFEST_PATH: manifest_txt,
                "docs/verification/Spec.tla": "---- MODULE Spec ----\n====\n",
            },
        )
        target = PreUploadTarget(
            label="abc1234",
            commit="f" * 40,
            commit_message=GOOD_MESSAGE,
            files=(),
            is_goldfish=False,
        )
        findings = FormalSpecSyncCheck(provider=provider).run(target)
        self.assertEqual(findings, [])

    def test_formal_spec_sync_copy_registered_spec_does_not_flag_deletion(
            self) -> None:
        with TempGitRepo() as repo:
            self._seed_valid_manifest(repo)
            spec_txt = "---- MODULE Spec ----\n====\n"
            updated_mf = (
                '{"obligations":['
                '{"obligation_id":"ob1","spec_path":"docs/verification/Spec.tla"},'
                '{"obligation_id":"ob2","spec_path":"docs/verification/SpecCopy.tla"}]}\n'
            )
            repo.write_file("docs/verification/SpecCopy.tla", spec_txt)
            repo.write_file(VERIFICATION_MANIFEST_PATH, updated_mf)
            diff_text = (
                "diff --git a/docs/verification/Spec.tla b/docs/verification/SpecCopy.tla\n"
                "similarity index 100%\n"
                "copy from docs/verification/Spec.tla\n"
                "copy to docs/verification/SpecCopy.tla\n"
                f"diff --git a/{VERIFICATION_MANIFEST_PATH} b/{VERIFICATION_MANIFEST_PATH}\n"
                "--- a/" + VERIFICATION_MANIFEST_PATH + "\n"
                "+++ b/" + VERIFICATION_MANIFEST_PATH + "\n"
                "@@ -1,1 +1,1 @@\n"
                '-{"obligations":[{"obligation_id":"ob1","spec_path":"docs/verification/Spec.tla"}]}\n'
                f"+{updated_mf}")
            res = run_formal_spec_hygiene(
                commit="",
                repo_root=repo.path,
                diff_text=diff_text,
                files=(
                    ChangedFile("docs/verification/SpecCopy.tla", {}, spec_txt),
                    ChangedFile(VERIFICATION_MANIFEST_PATH, {1: updated_mf},
                                updated_mf),
                ),
            )
            self.assertTrue(res.ok, res.violations)

    def test_formal_spec_sync_simultaneous_manifest_and_stray_spec_violations(
            self) -> None:
        with TempGitRepo() as repo:
            self._seed_valid_manifest(repo)
            weak_manifest = (
                '{"obligations":[{"obligation_id":"ob1",'
                '"spec_path":"docs/verification/Spec.tla","required":false}]}')
            repo.write_file(VERIFICATION_MANIFEST_PATH, weak_manifest)
            repo.write_file("stray/Extra.tla", "")
            repo.git.add([VERIFICATION_MANIFEST_PATH, "stray/Extra.tla"],
                         cwd=repo.path,
                         check=True)
            repo.git.commit(GOOD_MESSAGE, cwd=repo.path, check=True)
            report, code = self._run_real(repo, commit="HEAD")
            self.assertEqual(code, int(ExitCode.FAILURE))
            findings = _formal_findings(report)
            self.assertEqual(
                {f.path for f in findings},
                {VERIFICATION_MANIFEST_PATH, "stray/Extra.tla"},
            )

    @staticmethod
    def _deleted_spec_fixture(repo: TempGitRepo) -> tuple[str, str, tuple[ChangedFile, ...]]:
        FormalSpecSyncPreUploadTest._seed_valid_manifest(repo)
        repo.git.run_git(["rm", "docs/verification/Spec.tla"],
                         cwd=repo.path,
                         check=True)
        repo.git.commit(GOOD_MESSAGE, cwd=repo.path, check=True)
        del_diff = (
            "diff --git a/docs/verification/Spec.tla b/docs/verification/Spec.tla\n"
            "deleted file mode 100644\n"
            "--- a/docs/verification/Spec.tla\n"
            "+++ /dev/null\n"
            "@@ -1,2 +0,0 @@\n"
            "----- MODULE Spec ----\n"
            "-====\n")
        del_files = (ChangedFile(
            "docs/verification/Spec.tla",
            {},
            "",
            removed_lines={
                1: "---- MODULE Spec ----",
                2: "====",
            },
            is_deleted=True,
        ), )
        return repo.head_sha(), del_diff, del_files

    def test_run_formal_spec_hygiene_propagates_missing_commit_error(
            self) -> None:
        with TempGitRepo() as repo:
            _, del_diff, del_files = self._deleted_spec_fixture(repo)
            with self.assertRaises(CommitFileProviderError):
                run_formal_spec_hygiene(
                    commit="0" * 40,
                    repo_root=repo.path,
                    diff_text=del_diff,
                    files=del_files,
                )

    def test_run_formal_spec_hygiene_propagates_diff_tree_timeout_error(
            self) -> None:
        with TempGitRepo() as repo:
            commit_sha, del_diff, del_files = self._deleted_spec_fixture(repo)
            runner = _FailingCommandRunner(
                ("diff-tree", ),
                returncode=124,
                stderr="diff-tree timed out",
                timed_out=True,
            )
            with self.assertRaises(CommitFileProviderError) as ctx:
                run_formal_spec_hygiene(
                    commit=commit_sha,
                    repo_root=repo.path,
                    diff_text=del_diff,
                    files=del_files,
                    git_service=ProdGitService(runner),
                )
            self.assertEqual(ctx.exception.error_code, "DIFF_TREE_FAILED")
            self.assertIn("diff-tree timed out", str(ctx.exception))
            self.assertTrue(runner.intercepted)

    def test_run_formal_spec_hygiene_propagates_working_tree_base_commit_error(
            self) -> None:
        with TempGitRepo() as repo:
            _, del_diff, del_files = self._deleted_spec_fixture(repo)
            runner = _FailingCommandRunner(
                ("cat-file", "symbolic-ref"),
                returncode=128,
                stderr="symbolic-ref failed",
            )
            with self.assertRaises(CommitFileProviderError) as wt_ctx:
                run_formal_spec_hygiene(
                    commit="",
                    repo_root=repo.path,
                    diff_text=del_diff,
                    files=del_files,
                    git_service=ProdGitService(runner),
                )
            self.assertEqual(wt_ctx.exception.error_code, "COMMIT_NOT_FOUND")
            self.assertTrue(
                any("symbolic-ref" in cmd for cmd in runner.intercepted),
                runner.intercepted,
            )

    def test_run_formal_spec_hygiene_propagates_unborn_head_probe_error(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            unborn = TempGitRepo(Path(tmp) /
                                 "unborn").init(initial_commit_msg=None)
            runner = _FailingCommandRunner(
                ("symbolic-ref", ),
                returncode=128,
                stderr="symbolic-ref failed",
            )
            with self.assertRaises(CommitFileProviderError) as unborn_ctx:
                run_formal_spec_hygiene(
                    commit="",
                    repo_root=unborn.path,
                    diff_text="",
                    files=(),
                    git_service=ProdGitService(runner),
                )
            self.assertEqual(unborn_ctx.exception.error_code,
                             "COMMIT_NOT_FOUND")
            self.assertTrue(runner.intercepted)

    def test_run_formal_spec_hygiene_propagates_bare_repo_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bare = Path(tmp) / "bare.git"
            ProdGitService().run_git(["init", "--bare", str(bare)],
                                     cwd=Path(tmp),
                                     check=True)
            with self.assertRaises(CommitFileProviderError) as ctx:
                run_formal_spec_hygiene(
                    commit="",
                    repo_root=bare,
                    diff_text="",
                    files=(),
                )
            self.assertEqual(ctx.exception.error_code, "BARE_REPOSITORY")

    def test_run_formal_spec_hygiene_fails_closed_on_non_git_root(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            non_git = Path(tmp) / "not-a-repo"
            non_git.mkdir()
            for commit_arg in ("HEAD", ""):
                with self.assertRaises(GitRefSnapshotError) as ctx:
                    run_formal_spec_hygiene(
                        commit=commit_arg,
                        repo_root=non_git,
                        diff_text="",
                        files=(),
                    )
                self.assertEqual(ctx.exception.error_code, "NOT_A_GIT_REPO")

    def test_run_formal_spec_hygiene_fails_closed_on_missing_repo_root(
            self) -> None:
        with self.assertRaises(ValueError):
            run_formal_spec_hygiene(
                commit="HEAD",
                repo_root=None,
                diff_text="",
                files=(),
            )

    def test_working_tree_target_populates_diff_spans(self) -> None:
        with TempGitRepo() as repo:
            self._seed_valid_manifest(repo)
            repo.write_file("stray/Once.tla", "---- MODULE Once ----\n====\n")
            repo.git.add(["stray/Once.tla"], cwd=repo.path, check=True)
            target = TargetCollector(ProdGitService(),
                                     repo.path).working_tree_target(None)
            self.assertIsNotNone(target.diff_spans)
            self.assertEqual(
                [s.canonical_path for s in target.diff_spans or ()],
                ["stray/Once.tla"],
            )
            findings = FormalSpecSyncCheck().run(target)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].path, "stray/Once.tla")

    def test_formal_spec_sync_uses_prebuilt_diff_spans_over_empty_diff_text(
            self) -> None:
        with TempGitRepo() as repo:
            self._seed_valid_manifest(repo)
            repo.write_file("stray/Once.tla", "---- MODULE Once ----\n====\n")
            repo.git.add(["stray/Once.tla"], cwd=repo.path, check=True)
            collected = TargetCollector(ProdGitService(),
                                        repo.path).working_tree_target(None)
            prebuilt_only = PreUploadTarget(
                label=collected.label,
                commit="",
                commit_message=None,
                files=(),
                is_goldfish=False,
                repo_root=repo.path,
                diff_text="",
                diff_spans=collected.diff_spans,
            )
            findings = FormalSpecSyncCheck().run(prebuilt_only)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].path, "stray/Once.tla")

    def test_formal_spec_sync_working_tree_typechange_symlink_to_regular_passes(
            self) -> None:
        with TempGitRepo() as repo:
            repo.write_file("docs/verification/Target.tla",
                            "---- MODULE Target ----\n====\n")
            os.symlink("Target.tla", repo.path / "docs/verification/Spec.tla")
            repo.write_file(
                VERIFICATION_MANIFEST_PATH,
                '{"obligations":['
                '{"obligation_id":"ob1","spec_path":"docs/verification/Spec.tla"},'
                '{"obligation_id":"ob2","spec_path":"docs/verification/Target.tla"}]}',
            )
            repo.git.add(["docs"], cwd=repo.path, check=True)
            repo.git.commit(GOOD_MESSAGE, cwd=repo.path, check=True)

            # Replace committed symlink with a valid non-empty regular file.
            (repo.path / "docs/verification/Spec.tla").unlink()
            repo.write_file("docs/verification/Spec.tla",
                            "---- MODULE Spec ----\n====\n")
            report, code = self._run_real(repo, working_tree=True)
            self.assertEqual(code, 0, _formal_findings(report))
            self.assertEqual(_formal_findings(report), [])

    def test_formal_spec_sync_working_tree_typechange_regular_to_symlink_blocked(
            self) -> None:
        with TempGitRepo() as repo:
            self._seed_valid_manifest(repo)
            repo.write_file("docs/verification/Other.tla",
                            "---- MODULE Other ----\n====\n")
            repo.git.add(["docs/verification/Other.tla"],
                         cwd=repo.path,
                         check=True)
            repo.git.commit(GOOD_MESSAGE, cwd=repo.path, check=True)

            # Replace committed regular file with a symlink.
            (repo.path / "docs/verification/Spec.tla").unlink()
            os.symlink("Other.tla", repo.path / "docs/verification/Spec.tla")
            report, code = self._run_real(repo, working_tree=True)
            self.assertEqual(code, int(ExitCode.FAILURE))
            findings = _formal_findings(report)
            self.assertEqual(len(findings), 1)
            self.assertEqual(findings[0].path, "docs/verification/Spec.tla")
            self.assertIn("120000", findings[0].message)
            self.assertNotIn("cannot be deleted", findings[0].message)

    def test_formal_spec_sync_malformed_formal_hunk_without_diff_spans_fails_closed(
            self) -> None:
        with TempGitRepo() as repo:
            self._seed_valid_manifest(repo)
            target = PreUploadTarget(
                label="working tree",
                commit="",
                commit_message=GOOD_MESSAGE,
                files=(),
                is_goldfish=False,
                repo_root=repo.path,
                diff_text=(
                    "diff --git a/docs/verification/Spec.tla "
                    "b/docs/verification/Spec.tla\n"
                    "--- a/docs/verification/Spec.tla\n"
                    "+++ b/docs/verification/Spec.tla\n"
                    "@@ bad @@\n"),
                diff_spans=None,
            )
            with self.assertRaises(FormalGateError) as err:
                FormalSpecSyncCheck().run(target)
        self.assertEqual(err.exception.error_code, "MALFORMED_HUNK_HEADER")

    def test_working_tree_formal_spec_backslash_path_fails_closed(self) -> None:
        with TempGitRepo() as repo:
            self._seed_valid_manifest(repo)
            bad_spec = "docs/verification/bad\\Spec.tla"
            repo.write_file(bad_spec, "---- MODULE Bad ----\n====\n")
            repo.git.add([bad_spec], cwd=repo.path, check=True)
            repo.git.commit(GOOD_MESSAGE, cwd=repo.path, check=True)
            repo.write_file(bad_spec, "---- MODULE Bad ----\n\\* edit\n====\n")
            with self.assertRaises(FormalGateError) as err:
                self._run_real(repo, working_tree=True)
        self.assertEqual(err.exception.error_code, "INVALID_DIFF_PATH")

    def test_stack_pre_upload_routes_ctx_git_service_runner_to_formal_hygiene(
            self) -> None:
        with TempGitRepo() as repo:
            self._seed_valid_manifest(repo)
            repo.write_file("stray/Routed.tla",
                            "---- MODULE Routed ----\n====\n")
            recorder = _RecordingRunner()
            ctx = ExecutionContext.for_testing(
                "/tmp/emu-routed-pre-upload",
                services={"git_service": ProdGitService(recorder)},
            )
            res = StackPreUploadCommand().execute(
                PreUploadArgs(
                    repo=str(repo.path),
                    working_tree=True,
                    checks=(CHECK_FORMAL_SPEC_HYGIENE, ),
                ),
                ctx,
            )
            self.assertEqual(int(res), int(ExitCode.FAILURE))
            git_dir_calls = [
                cmd for cmd in recorder.commands if "--git-dir" in cmd
            ]
            self.assertTrue(git_dir_calls, recorder.commands)

    def test_run_formal_spec_hygiene_rejects_shallow_graft_and_merge_commits(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            origin = TempGitRepo(Path(tmp) / "origin").init(
                initial_commit_msg=GOOD_MESSAGE)
            self._seed_valid_manifest(origin)
            weak_manifest = (
                '{"obligations":[{"obligation_id":"ob1",'
                '"spec_path":"docs/verification/Spec.tla","required":false}]}')
            graft_sha = origin.commit_file(
                VERIFICATION_MANIFEST_PATH, weak_manifest, GOOD_MESSAGE)

            shallow_dir = Path(tmp) / "shallow"
            ProdGitService().run_git(
                ["clone", "--depth=1", f"file://{origin.path}", str(shallow_dir)],
                cwd=Path(tmp),
                check=True,
            )
            with self.assertRaises(ShallowHistoryBoundaryError):
                run_formal_spec_hygiene(
                    commit=graft_sha,
                    repo_root=shallow_dir,
                    diff_text="",
                    files=(),
                )
            with self.assertRaises(ShallowHistoryBoundaryError):
                self._run_real(TempGitRepo(shallow_dir), commit=graft_sha)

            # True root commit listed in `.git/shallow` (no parent headers) still
            # checks against the empty tree rather than failing as a graft.
            root_repo = TempGitRepo(Path(tmp) / "shallow_root").init(
                initial_commit_msg=None)
            root_sha = root_repo.commit_file(
                "stray/Root.tla", "---- MODULE Root ----\n====\n", GOOD_MESSAGE)
            (root_repo.resolve_common_dir() / "shallow").write_text(
                f"{root_sha}\n", encoding="utf-8")
            root_res = run_formal_spec_hygiene(
                commit=root_sha,
                repo_root=root_repo.path,
                diff_text="",
                files=(),
            )
            self.assertFalse(root_res.ok)
            self.assertEqual(root_res.stray_spec_paths, ("stray/Root.tla",))

        with TempGitRepo() as merge_repo:
            base = merge_repo.head_sha()
            merge_repo.create_branch("side", start_point=base, checkout=True)
            merge_repo.commit_file("side.txt", "side\n", GOOD_MESSAGE)
            merge_repo.git.run_git(["checkout", "HEAD~1"],
                                   cwd=merge_repo.path,
                                   check=True)
            merge_repo.commit_file("main.txt", "main\n", GOOD_MESSAGE)
            merge_repo.git.run_git(
                ["merge", "--no-ff", "side", "-m", GOOD_MESSAGE],
                cwd=merge_repo.path,
                check=True,
            )
            merge_sha = merge_repo.head_sha()
            clean_res = run_formal_spec_hygiene(
                commit=merge_sha,
                repo_root=merge_repo.path,
                diff_text="",
                files=(),
            )
            self.assertTrue(clean_res.ok, clean_res.violations)
            merge_report, merge_code = self._run_real(merge_repo,
                                                      commit=merge_sha)
            self.assertEqual(merge_code, 0, merge_report.targets[0].findings)
            msg_report, msg_code = self._run_real(
                merge_repo, commit=merge_sha, checks=(CHECK_COMMIT_MESSAGE,))
            self.assertEqual(msg_code, 0, msg_report.targets[0].findings)

    def test_conflict_resolved_merge_commit_audits_message_without_formal_error(
            self) -> None:
        with TempGitRepo() as repo:
            repo.commit_file("shared.txt", "base\n", GOOD_MESSAGE)
            base = repo.head_sha()
            repo.create_branch("upstream_branch", start_point=base, checkout=True)
            repo.commit_file("shared.txt", "theirs\n", GOOD_MESSAGE)

            repo.create_branch("local_branch", start_point=base, checkout=True)
            repo.commit_file("shared.txt", "ours\n", GOOD_MESSAGE)
            merge_proc = repo.git.run_git(
                ["merge", "--no-ff", "--no-commit", "upstream_branch"],
                cwd=repo.path,
                check=False,
            )
            self.assertNotEqual(merge_proc.returncode, 0)
            repo.write_file("shared.txt", "resolved\n")
            repo.git.add(["shared.txt"], cwd=repo.path, check=True)
            repo.git.commit("Merge upstream without Bug footer\n",
                            cwd=repo.path,
                            check=True)
            conflict_merge_sha = repo.head_sha()

            msg_only, msg_code = self._run_real(
                repo, commit=conflict_merge_sha, checks=(CHECK_COMMIT_MESSAGE,))
            self.assertEqual(msg_code, int(ExitCode.FAILURE))
            self.assertTrue(
                any("'Bug:" in f.message for f in msg_only.targets[0].findings),
                msg_only.targets[0].findings,
            )
            all_res, all_code = self._run_real(repo, commit=conflict_merge_sha)
            self.assertEqual(all_code, int(ExitCode.FAILURE))
            self.assertEqual(_formal_findings(all_res), [])

    def test_stack_with_merge_commit_catches_stray_spec_from_side_branch(
            self) -> None:
        with TempGitRepo() as repo:
            repo.commit_file("shared.txt", "base\n", GOOD_MESSAGE)
            base = repo.head_sha()
            repo.create_branch("upstream_branch", start_point=base, checkout=True)
            repo.commit_file("upstream.txt", "theirs\n", GOOD_MESSAGE)
            upstream_sha = repo.head_sha()

            repo.create_branch("local_branch", start_point=base, checkout=True)
            repo.commit_file("ours.txt", "ours\n", GOOD_MESSAGE)
            repo.create_branch("side_stray", start_point=upstream_sha, checkout=True)
            repo.commit_file("stray/FromMerge.tla",
                             "---- MODULE FromMerge ----\n====\n",
                             GOOD_MESSAGE)
            repo.git.run_git(["checkout", "local_branch"],
                             cwd=repo.path,
                             check=True)
            repo.git.run_git(
                ["merge", "--no-ff", "side_stray", "-m", GOOD_MESSAGE],
                cwd=repo.path,
                check=True,
            )
            repo.commit_file("src/ok.py", "def ok() -> int:\n    return 1\n",
                             GOOD_MESSAGE)
            stack_res, stack_code = self._run_real(repo, base=base)
            self.assertEqual(stack_code, int(ExitCode.FAILURE))
            self.assertTrue(
                any(f.path == "stray/FromMerge.tla"
                    for t in stack_res.targets for f in t.findings),
                stack_res.targets,
            )

    def test_porcelain_diff_overrides_do_not_bypass_or_break_pre_upload(
            self) -> None:
        with TempGitRepo() as repo:
            self._seed_valid_manifest(repo)
            repo.commit_file("notes.txt", "line1", GOOD_MESSAGE)
            repo.set_config("diff.external", "/bin/true")
            repo.set_config("color.ui", "always")

            # 1) Staged deletion of registered spec with manifest kept -> cannot be deleted.
            repo.git.run_git(["rm", "docs/verification/Spec.tla"],
                             cwd=repo.path,
                             check=True)
            repo.write_file("notes.txt", "line1\nline2")
            repo.git.add(["notes.txt"], cwd=repo.path, check=True)
            del_report, del_code = self._run_real(repo, working_tree=True)
            self.assertEqual(del_code, int(ExitCode.FAILURE))
            self.assertTrue(
                any(f.path == "docs/verification/Spec.tla"
                    and "cannot be deleted" in f.message
                    for f in _formal_findings(del_report)),
                _formal_findings(del_report),
            )

            # 2) Staged deletion + manifest dropping ob1 + missing EOF newline.
            repo.write_file(VERIFICATION_MANIFEST_PATH, '{"obligations":[]}\n')
            repo.git.add([VERIFICATION_MANIFEST_PATH],
                         cwd=repo.path,
                         check=True)

            wt_report, wt_code = self._run_real(repo, working_tree=True)
            self.assertEqual(wt_code, int(ExitCode.FAILURE))
            formal = _formal_findings(wt_report)
            self.assertTrue(
                any("ob1" in f.message and "dropped" in f.message
                    for f in formal),
                formal,
            )

            repo.git.commit(GOOD_MESSAGE, cwd=repo.path, check=True)
            commit_report, commit_code = self._run_real(repo, commit="HEAD")
            self.assertEqual(commit_code, int(ExitCode.FAILURE))
            self.assertTrue(
                any("dropped" in f.message
                    for f in _formal_findings(commit_report)),
                commit_report.targets[0].findings,
            )

    def test_plain_cfg_files_allowed_while_tlc_cfg_screened(self) -> None:
        with TempGitRepo() as repo:
            repo.commit_file("setup.cfg", "[metadata]\nname = aemu\n",
                             GOOD_MESSAGE)
            report_no_mf, code_no_mf = self._run_real(repo, commit="HEAD")
            self.assertEqual(code_no_mf, 0, report_no_mf.targets[0].findings)

            self._seed_subrepo_manifest(repo)

            repo.write_file("PREUPLOAD.cfg", "[Hook Scripts]\nfmt = true\n")
            repo.write_file("protos/aemu-grpc/setup.cfg",
                            "[metadata]\nname = aemu-grpc\n")
            repo.git.add(["PREUPLOAD.cfg", "protos"], cwd=repo.path, check=True)
            repo.git.commit(GOOD_MESSAGE, cwd=repo.path, check=True)
            report_with_mf, code_with_mf = self._run_real(repo, commit="HEAD")
            self.assertEqual(code_with_mf, 0,
                             report_with_mf.targets[0].findings)

            # A .cfg next to an already-committed same-stem .tla is still screened.
            repo.commit_file("stray/Alone.tla",
                             "---- MODULE Alone ----\n====\n", GOOD_MESSAGE)
            repo.commit_file("stray/Alone.cfg", "INIT Init\n", GOOD_MESSAGE)
            cfg_report, cfg_code = self._run_real(repo, commit="HEAD")
            self.assertEqual(cfg_code, int(ExitCode.FAILURE))
            self.assertEqual(
                [f.path for f in _formal_findings(cfg_report)],
                ["stray/Alone.cfg"],
            )

    def _seed_subrepo_manifest(self, repo: TempGitRepo) -> tuple[str, str]:
        sub_mf = f"tools/emu-dev-cli/{VERIFICATION_MANIFEST_PATH}"
        sub_spec = "tools/emu-dev-cli/docs/verification/Spec.tla"
        repo.write_file(sub_spec, "---- MODULE Spec ----\n====\n")
        repo.write_file(
            sub_mf,
            '{"obligations":[{"obligation_id":"ob1",'
            '"spec_path":"docs/verification/Spec.tla"}]}',
        )
        repo.git.add(["tools"], cwd=repo.path, check=True)
        repo.git.commit(GOOD_MESSAGE, cwd=repo.path, check=True)
        return sub_mf, sub_spec

    def test_remediation_per_violation_kind_uses_resolved_subrepo_manifest(
            self) -> None:
        sub_mf = f"tools/emu-dev-cli/{VERIFICATION_MANIFEST_PATH}"
        sub_spec = "tools/emu-dev-cli/docs/verification/Spec.tla"
        valid_mf = (
            '{"obligations":[{"obligation_id":"ob1",'
            '"spec_path":"docs/verification/Spec.tla"}]}')
        spec_txt = "---- MODULE Spec ----\n====\n"
        cases = (
            (
                "unregistered",
                (TreeDiffEntry("A", None,
                               "tools/emu-dev-cli/docs/verification/Extra.tla",
                               None, None, new_mode="100644"),),
                {sub_mf: valid_mf, sub_spec: spec_txt},
                {
                    sub_mf: valid_mf,
                    sub_spec: spec_txt,
                    "tools/emu-dev-cli/docs/verification/Extra.tla": spec_txt,
                },
                sub_mf,
                "Register",
            ),
            (
                "symlink",
                (TreeDiffEntry("M", sub_spec, sub_spec, None, None,
                               old_mode="100644", new_mode="120000"),),
                {sub_mf: valid_mf, sub_spec: spec_txt},
                {sub_mf: valid_mf, sub_spec: spec_txt},
                sub_spec,
                "regular file",
            ),
            (
                "moved_manifest",
                (TreeDiffEntry("R", sub_mf, VERIFICATION_MANIFEST_PATH,
                               None, None),),
                {sub_mf: valid_mf, sub_spec: spec_txt},
                {VERIFICATION_MANIFEST_PATH: valid_mf, sub_spec: spec_txt},
                sub_mf,
                "Restore",
            ),
            (
                "deleted_spec",
                (TreeDiffEntry("D", sub_spec, None, None, None),),
                {sub_mf: valid_mf, sub_spec: spec_txt},
                {sub_mf: valid_mf},
                sub_mf,
                "Restore deleted spec",
            ),
            (
                "dropped_obligation",
                (TreeDiffEntry("M", sub_mf, sub_mf, None, None),),
                {sub_mf: valid_mf, sub_spec: spec_txt},
                {sub_mf: '{"obligations":[]}\n', sub_spec: spec_txt},
                sub_mf,
                "dropped obligation",
            ),
            (
                "empty_spec",
                (TreeDiffEntry("A", None,
                               "tools/emu-dev-cli/docs/verification/Empty.tla",
                               None, None, new_mode="100644"),),
                {sub_mf: valid_mf, sub_spec: spec_txt},
                {
                    sub_mf: valid_mf,
                    sub_spec: spec_txt,
                    "tools/emu-dev-cli/docs/verification/Empty.tla": "",
                },
                sub_mf,
                "Populate",
            ),
        )
        for kind, diffs, base_blobs, tip_blobs, expected_path, expected_phrase in cases:
            with self.subTest(kind=kind):
                provider = _StubFormalHygieneProvider(
                    diffs,
                    base_blobs=base_blobs,
                    tip_blobs=tip_blobs,
                )
                target = PreUploadTarget(
                    label="abc1234",
                    commit="a" * 40,
                    commit_message=GOOD_MESSAGE,
                    files=(),
                    is_goldfish=False,
                )
                findings = FormalSpecSyncCheck(provider=provider).run(target)
                self.assertTrue(findings, kind)
                self.assertTrue(
                    any(expected_path in f.remediation
                        and expected_phrase in f.remediation
                        for f in findings),
                    (kind, findings),
                )

    def test_subrepo_manifest_end_to_end_remediation_wiring(self) -> None:
        with TempGitRepo() as repo:
            sub_mf, _ = self._seed_subrepo_manifest(repo)
            repo.commit_file("tools/emu-dev-cli/docs/verification/Extra.tla",
                             "---- MODULE Extra ----\n====\n", GOOD_MESSAGE)
            report, code = self._run_real(repo, commit="HEAD")
            self.assertEqual(code, int(ExitCode.FAILURE))
            finding = _formal_findings(report)[0]
            self.assertIn(sub_mf, finding.message)
            self.assertIn(sub_mf, finding.remediation)
            self.assertIn("Register", finding.remediation)

    def test_diff_suppress_blank_empty_true_commit_and_working_tree_succeed(
            self) -> None:
        with TempGitRepo() as repo:
            self._seed_valid_manifest(repo)
            repo.commit_file(
                "src/sample.py",
                "def first() -> int:\n\n    value = 1\n\n    return value\n",
                GOOD_MESSAGE,
            )
            repo.set_config("diff.suppressBlankEmpty", "true")
            repo.commit_file(
                "src/sample.py",
                "def first() -> int:\n\n    value = 2\n\n    return value\n",
                GOOD_MESSAGE,
            )
            commit_report, commit_code = self._run_real(repo, commit="HEAD")
            self.assertEqual(commit_code, 0, commit_report.targets[0].findings)

            repo.write_file(
                "src/sample.py",
                "def first() -> int:\n\n    value = 3\n\n    return value\n",
            )
            wt_report, wt_code = self._run_real(repo, working_tree=True)
            self.assertEqual(wt_code, 0, wt_report.targets[0].findings)

    def test_registered_cfg_outside_verification_dir_deleted_blocked_in_pre_upload(
            self) -> None:
        with TempGitRepo() as repo:
            repo.write_file("formal/Model.tla", "---- MODULE Model ----\n====")
            repo.write_file("formal/tlc_small.cfg", "INIT Init\n")
            repo.write_file(
                VERIFICATION_MANIFEST_PATH,
                '{"obligations":[{"obligation_id":"ob1",'
                '"spec_path":"formal/Model.tla",'
                '"cfg_path":"formal/tlc_small.cfg"}]}',
            )
            repo.git.add(["formal", VERIFICATION_MANIFEST_PATH],
                         cwd=repo.path,
                         check=True)
            repo.git.commit(GOOD_MESSAGE, cwd=repo.path, check=True)
            repo.git.run_git(["rm", "formal/tlc_small.cfg"],
                             cwd=repo.path,
                             check=True)
            repo.git.commit(GOOD_MESSAGE, cwd=repo.path, check=True)
            report, code = self._run_real(repo, commit="HEAD")
            self.assertEqual(code, int(ExitCode.FAILURE))
            findings = _formal_findings(report)
            self.assertTrue(
                any(f.path == "formal/tlc_small.cfg"
                    and "cannot be deleted" in f.message for f in findings),
                findings,
            )

    def test_minimal_git_service_routes_through_run_git_without_process_runner(
            self) -> None:
        class _MinimalGitService(GitService):
            def __init__(self) -> None:
                self._inner = SubprocessRunner()
                self.git_calls: list[tuple[tuple[str, ...], float | None]] = []

            def run_git(self, args, *, cwd=None, check=False, timeout_sec=30.0, env=None) -> ProcessResult:
                self.git_calls.append((tuple(args), timeout_sec))
                return self._inner.run(
                    ["git", *args],
                    cwd=cwd,
                    env=env,
                    timeout_sec=timeout_sec,
                    check=check,
                )

            def run_repo_upload(self, repo_dir, args, *, actor_policy=None, check=False, timeout_sec=None, env=None) -> ProcessResult:
                del repo_dir, args, actor_policy, check, timeout_sec, env
                return ProcessResult(args=("repo", "upload"), returncode=0)

        with TempGitRepo() as repo:
            self._seed_valid_manifest(repo)
            repo.write_file("stray/Minimal.tla",
                            "---- MODULE Minimal ----\n====\n")
            minimal = _MinimalGitService()
            self.assertFalse(hasattr(minimal, "process_runner"))
            res = run_formal_spec_hygiene(
                commit="",
                repo_root=repo.path,
                diff_text="",
                files=(ChangedFile("stray/Minimal.tla", {1: "---- MODULE Minimal ----"},
                                   "---- MODULE Minimal ----\n====\n"),),
                git_service=minimal,
            )
            self.assertFalse(res.ok)
            self.assertEqual(res.stray_spec_paths, ("stray/Minimal.tla",))
            self.assertTrue(
                any("--git-dir" in args and timeout_sec == 30.0
                    for args, timeout_sec in minimal.git_calls),
                minimal.git_calls,
            )
            with self.assertRaises(ValueError):
                WorkingTreeFileProvider(
                    repo.path,
                    runner=SubprocessRunner(),
                    git_service=minimal,
                )

    def test_formal_spec_sync_check_is_stateless_across_repos_and_honors_git_service(
            self) -> None:
        shared_check = FormalSpecSyncCheck()
        with TempGitRepo() as repo_a, TempGitRepo() as repo_b:
            self._seed_valid_manifest(repo_a)
            repo_a.write_file("stray/Alpha.tla",
                              "---- MODULE Alpha ----\n====\n")
            self._seed_valid_manifest(repo_b)
            repo_b.write_file("src/clean.py", "x = 1\n")

            ctx_a = ExecutionContext.for_testing(
                "/tmp/emu-stateless-a",
                services={"git_service": ProdGitService()},
            )
            ctx_b = ExecutionContext.for_testing(
                "/tmp/emu-stateless-b",
                services={"git_service": ProdGitService()},
            )
            cmd = StackPreUploadCommand(checks=(shared_check,))
            res_a = cmd.execute(
                PreUploadArgs(repo=str(repo_a.path), working_tree=True),
                ctx_a,
            )
            res_b = cmd.execute(
                PreUploadArgs(repo=str(repo_b.path), working_tree=True),
                ctx_b,
            )
            self.assertEqual(int(res_a), int(ExitCode.FAILURE))
            self.assertEqual([f.path for f in _formal_findings(res_a.data)],
                             ["stray/Alpha.tla"])
            self.assertEqual(int(res_b), 0, _formal_findings(res_b.data))
            self.assertEqual(_formal_findings(res_b.data), [])

            recorder = _RecordingRunner()
            injected_check = FormalSpecSyncCheck(
                git_service=ProdGitService(recorder))
            ctx_injected = ExecutionContext.for_testing(
                "/tmp/emu-custom-check-pre-upload",
                services={"git_service": ProdGitService()},
            )
            res_injected = StackPreUploadCommand(
                checks=(injected_check,)).execute(
                    PreUploadArgs(repo=str(repo_a.path), working_tree=True),
                    ctx_injected,
                )
            self.assertEqual(int(res_injected), int(ExitCode.FAILURE))
            self.assertTrue(
                any("--git-dir" in cmd_args for cmd_args in recorder.commands),
                recorder.commands,
            )


if __name__ == "__main__":
    unittest.main()
