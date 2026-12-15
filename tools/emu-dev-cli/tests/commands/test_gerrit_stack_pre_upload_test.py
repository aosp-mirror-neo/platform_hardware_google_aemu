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

"""Hermetic tests for `gerrit stack pre-upload` over FakeGitService (zero @patch)."""

import argparse
from collections.abc import Mapping
import difflib
from io import StringIO
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

SRC_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "src",
)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from commands.gerrit import register_parser
from commands.gerrit.stack import PreUploadArgs, PreUploadReport, Severity, StackPreUploadCommand
from commands.gerrit.stack.diff_lines import parse_tolerant_diff_spans
from commands.gerrit.stack.error_message_check import (
    is_secret_identifier,
    leaked_cpp_secrets,
)
from commands.gerrit.stack.formal_spec_adapter import span_to_tree_diff_entry
from commands.gerrit.stack.pre_upload import (
    MAX_FILE_CONTENT_BYTES,
    TargetCollector,
    render_pre_upload_report,
)
from commands.gerrit.stack import pre_upload_checks
from commands.gerrit.stack.pre_upload_checks import (
    CHECK_NAMES,
    CommitMessageCheck,
    ErrorMessageCheck,
    FormalSpecSyncCheck,
    cc_binary_calls,
    default_pre_upload_checks,
)
from commands.gerrit.stack.pre_upload_types import (
    CHECK_FORMAL_SPEC_HYGIENE,
    ChangedFile,
    PreUploadTarget,
)
from lib.commit_dialects import (
    CommitDialect,
    DialectSpec,
    get_dialect_spec,
    non_imperative_lead_word,
)
from lib.commit_file_provider import (
    EMPTY_TREE_SHA1,
    EMPTY_TREE_SHA256,
    TreeDiffEntry,
)
from lib.formal.manifest import VERIFICATION_MANIFEST_PATH
from testlib.formal_fakes import isolate_state_proof_check
from testlib.git_repo import TempGitRepo
from core.context import ExecutionContext
from core.dispatcher import CliDispatcher, OutputRenderer
from core.errors import ExecutionError, ExitCode, UsageError
from core.git import FakeGitService, ProdGitService
from core.process import FakeProcessCall, ProcessResult

GOLDFISH_ROOT = "/work/hardware/generic/goldfish"
AEMU_ROOT = "/work/hardware/google/aemu"
GOOD_MESSAGE = (
    "feat(stack): Add pre-upload audit 测试_🚀_é\n\n"
    "Runs review checks locally so problems surface before upload.\n\n"
    "Bug: 580991599\n"
    "Test: python3 -m unittest\n"
    "Change-Id: I0123456789abcdef0123456789abcdef01234567\n"
)


_DIFF_CONFIG = (
    "-c",
    "core.quotePath=false",
    "-c",
    "diff.mnemonicPrefix=false",
    "-c",
    "diff.noprefix=false",
)


def unified_diff(path: str, old: str | None, new: str | None) -> str:
    header = f"diff --git a/{path} b/{path}\n"
    if old is None:
        if new == "":
            return f"{header}new file mode 100644\nindex 0000000..e69de29\n"
        old_lines: list[str] = []
        old_name = "/dev/null"
        mode_line = "new file mode 100644\n"
    else:
        old_lines = old.splitlines(keepends=True)
        old_name = f"a/{path}"
        mode_line = ""
    if new is None:
        if old == "":
            return f"{header}deleted file mode 100644\nindex e69de29..0000000\n"
        new_lines: list[str] = []
        new_name = "/dev/null"
        mode_line = "deleted file mode 100644\n"
    else:
        new_lines = new.splitlines(keepends=True)
        new_name = f"b/{path}"
    body = "".join(
        line if line.endswith("\n") else f"{line}\n"
        for line in difflib.unified_diff(old_lines, new_lines, old_name, new_name, n=3)
    )
    return f"{header}{mode_line}{body}"


class FakeRepo:
    """Serves commit diffs, file blobs, and stack listings to a FakeGitService."""

    def __init__(self, root: str = GOLDFISH_ROOT) -> None:
        self.git = FakeGitService(repo_root=Path(root))
        self.diffs: dict[str, str] = {}
        self.blobs: dict[str, str] = {}
        self.local: list[str] = []
        self.show_returncode = 0
        runner = self.git.process_runner
        runner.register_prefix(("git", *_DIFF_CONFIG, "show"), self._show_diff)
        runner.register_prefix(("git", "show"), self._show_blob)
        runner.register_prefix(("git", "rev-list", "--reverse"), self._rev_list)

    def upstream(self, sha: str = "u" * 40) -> None:
        self.git.seed_commit(sha, "chore: Upstream\n")
        self.git.refs["@{upstream}"] = sha

    def commit(self, sha: str, message: str, new: dict[str, str], old: dict[str, str] | None = None) -> None:
        self.git.seed_commit(sha, message)
        old = old or {}
        all_paths = list(dict.fromkeys([*new.keys(), *old.keys()]))
        self.diffs[sha] = "".join(unified_diff(p, old.get(p), new.get(p)) for p in all_paths)
        for path, content in new.items():
            self.blobs[f"{sha}:{path}"] = content
        self.local.append(sha)

    def _show_diff(self, call: FakeProcessCall) -> ProcessResult:
        if self.show_returncode:
            return ProcessResult(args=call.args, returncode=self.show_returncode, stderr="fatal: bad object\n")
        return ProcessResult(args=call.args, returncode=0, stdout=self.diffs.get(call.args[-2], ""))

    def _show_blob(self, call: FakeProcessCall) -> ProcessResult:
        blob = self.blobs.get(call.args[2])
        if blob is None:
            return ProcessResult(args=call.args, returncode=128, stderr="fatal: path not found\n")
        return ProcessResult(args=call.args, returncode=0, stdout=blob)

    def _rev_list(self, call: FakeProcessCall) -> ProcessResult:
        return ProcessResult(args=call.args, returncode=0, stdout="".join(f"{sha}\n" for sha in self.local))

    def context(self, *, json_mode: bool = False) -> ExecutionContext:
        return ExecutionContext.for_testing(
            "/tmp/emu-pre-upload", json_mode=json_mode, services={"git_service": self.git}
        )


class _FakeFormalHygieneProvider:
    """Test-double `FormalHygieneProvider` backed by `FakeRepo` diffs and blobs."""

    def __init__(
        self,
        repo: FakeRepo,
        *,
        old_blobs: Mapping[str, str] | None = None,
    ) -> None:
        self._repo = repo
        self._old_blobs = dict(old_blobs or {})
        self._base_ref: str | None = None

    def diff_trees(
        self,
        tree_a: str,
        tree_b: str,
        *,
        detect_renames: bool = True,
        detect_copies: bool = False,
    ) -> tuple[TreeDiffEntry, ...]:
        del detect_renames, detect_copies
        self._base_ref = tree_a
        diff_text = self._repo.diffs.get(tree_b, "")
        return tuple(
            span_to_tree_diff_entry(s)
            for s in parse_tolerant_diff_spans(diff_text)
        )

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
            return self._old_blobs.get(rel_path)
        return self._repo.blobs.get(f"{commit_sha}:{rel_path}")


def _run(
    repo: FakeRepo,
    *,
    old_blobs: Mapping[str, str] | None = None,
    **kwargs,
) -> tuple[PreUploadReport, int]:
    provider = _FakeFormalHygieneProvider(repo, old_blobs=old_blobs)
    checks = tuple(
        FormalSpecSyncCheck(provider=provider) if isinstance(c, FormalSpecSyncCheck) else c
        for c in default_pre_upload_checks()
    )
    result = StackPreUploadCommand(checks=checks).execute(
        PreUploadArgs(repo=str(repo.git.repo_root), **kwargs), repo.context()
    )
    return result.data, int(result)


def _by_check(report: PreUploadReport, check: str) -> list:
    return [f for t in report.targets for f in t.findings if f.check == check]


class HelperFunctionTest(unittest.TestCase):
    def test_non_imperative_lead_word(self) -> None:
        cases = {
            "feat(x): Added stack status": "Added",
            "fix: Adds retries": "Adds",
            "docs: Updating readme": "Updating",
            "fix: Updates the parser": "Updates",
            "feat: Add stack status": "",
            "fix: Address review comments": "",
            "perf: Process events in batches": "",
            "refactor: Focus the input": "",
            "feat: Embed the manifest": "",
            "feat: Ping reviewers": "",
            "Not semantic at all": "",
            "feat: 测试 unicode": "",
            "[Feature] Add panel support": "",
            "[Feature] Added panel support": "Added",
            "[AI Glasses][Pairing] Fixes glitch": "Fixes",
            "[Goldfish] [XR] Add hook": "",
            "[Goldfish] [XR] Added hook": "Added",
            "[Subsystem] Updating docs": "Updating",
            "[Feature] Address feedback": "",
        }
        for subject, expected in cases.items():
            with self.subTest(subject=subject):
                self.assertEqual(non_imperative_lead_word(subject), expected, subject)
        self.assertEqual(
            non_imperative_lead_word("[Feature] Added x", CommitDialect.STUDIO_BRACKET),
            "Added",
        )
        self.assertEqual(
            non_imperative_lead_word(
                "[Goldfish] [XR] Added x",
                get_dialect_spec(CommitDialect.STUDIO_BRACKET),
            ),
            "Added",
        )
        self.assertEqual(
            non_imperative_lead_word("[Feature] Added x", CommitDialect.AEMU_SEMANTIC),
            "",
        )

    def test_secret_identifiers(self) -> None:
        for name in ("token", "access_token_", "mApiKey", "clientSecret", "auth_header", "password", "credentials"):
            self.assertTrue(is_secret_identifier(name), name)
        for name in ("token_count", "tokenizer", "password_hint", "kTokenHeaderName", "secret_name", "path"):
            self.assertFalse(is_secret_identifier(name), name)
        self.assertEqual(leaked_cpp_secrets('LOG(ERROR) << "token: " << token;'), ["token"])
        self.assertEqual(leaked_cpp_secrets('LOG(ERROR) << "bad token " << token.size();'), [])
        self.assertEqual(leaked_cpp_secrets('LOG(ERROR) << RedactToken(token);'), [])
        self.assertEqual(leaked_cpp_secrets('absl::InternalError("Invalid token format")'), [])

    def test_cc_binary_calls_handle_nested_arguments_and_regex_fallback(self) -> None:
        build = (
            'cc_binary(\n    name = "tool",\n    srcs = glob(["*.cc"]),\n)\n'
            'cc_binary(name = "plugin", srcs = select({"//c": ["a.cc"]}), linkshared = True)\n'
            'cc_binary_with_manifest(name = "ok")\n'
        )
        self.assertEqual(cc_binary_calls(build), [("tool", 1, 4, False), ("plugin", 5, 5, True)])
        broken = 'x = (\ncc_binary(name = "regex_tool", srcs = ["a.cc"])\n'
        self.assertEqual(cc_binary_calls(broken), [("regex_tool", 2, 2, False)])


class StackPreUploadCommandTest(unittest.TestCase):
    """Audits fake commits with every check through StackPreUploadCommand."""

    def test_stack_audit_reports_each_local_commit(self) -> None:
        repo = FakeRepo()
        repo.upstream()
        repo.commit("1" * 40, "feat(stack): Added stack status\n\nExplains why.\n", {"tools/a.py": "x = 1\n"})
        repo.commit("2" * 40, GOOD_MESSAGE, {"tools/b.py": "y = 2\n"})
        report, exit_code = _run(repo)

        self.assertEqual(exit_code, int(ExitCode.FAILURE))
        self.assertEqual((report.mode, report.base), ("stack", "@{upstream}"))
        first, second = report.targets
        self.assertEqual(first.label, "1111111")
        messages = [f.message for f in first.findings]
        self.assertTrue(any("'Bug:" in m for m in messages))
        self.assertTrue(any("'Test:" in m for m in messages))
        self.assertTrue(any("no 'Change-Id:' footer" in m for m in messages))
        mood = [f for f in first.findings if f.severity == Severity.WARNING]
        self.assertEqual(len(mood), 1)
        self.assertIn("starts with 'Added'", mood[0].message)
        self.assertEqual(second.findings, ())
        self.assertEqual(second.subject, "feat(stack): Add pre-upload audit 测试_🚀_é")
        self.assertEqual(report.errors, first.count(Severity.ERROR))
        self.assertFalse(report.passed)
        self.assertIn("fix before uploading", report.summary)

    def test_conversation_and_agent_trailers_are_rejected(self) -> None:
        repo = FakeRepo()
        message = GOOD_MESSAGE.replace("Bug:", "CONVERSATION=https://example\nORIGINAL_AUTHOR=someone\nBug:")
        repo.commit("3" * 40, message, {"tools/c.py": "z = 3\n"})
        report, _ = _run(repo, commit="HEAD")
        messages = [f.message for f in _by_check(report, "commit-message")]
        self.assertTrue(any("'CONVERSATION='" in m for m in messages))
        self.assertTrue(any("'ORIGINAL_AUTHOR='" in m for m in messages))

    def test_original_author_above_trailer_block_passes_strict_pre_upload(self) -> None:
        repo = FakeRepo()
        message = GOOD_MESSAGE.replace("Bug:", "ORIGINAL_AUTHOR=joe_username\n\nBug:")
        repo.commit("3" * 40, message, {"tools/c.py": "z = 3\n"})
        report, exit_code = _run(repo, commit="HEAD", strict=True)
        self.assertEqual(exit_code, int(ExitCode.SUCCESS))
        self.assertEqual(_by_check(report, "commit-message"), [])

    def test_cc_binary_manifest_flags_only_touched_raw_executables(self) -> None:
        repo = FakeRepo()
        old_build = 'cc_binary(\n    name = "legacy_tool",\n    srcs = ["legacy.cc"],\n)\n'
        new_build = old_build + (
            '\ncc_binary(\n    name = "new_tool",\n    srcs = glob(["*.cc"]),\n)\n'
            '\ncc_binary(name = "plugin", srcs = ["p.cc"], linkshared = True)\n'
            '\ncc_binary_with_manifest(name = "ok_tool", srcs = ["ok.cc"])\n'
        )
        repo.commit("4" * 40, GOOD_MESSAGE, {"emulator/测试/BUILD.bazel": new_build},
                    old={"emulator/测试/BUILD.bazel": old_build})
        report, exit_code = _run(repo, commit="HEAD")
        findings = _by_check(report, "cc-binary-manifest")
        self.assertEqual(len(findings), 1)
        self.assertEqual((findings[0].path, findings[0].line), ("emulator/测试/BUILD.bazel", 6))
        self.assertIn("cc_binary 'new_tool'", findings[0].message)
        self.assertIn("//emulator/tools:cc_binary_with_manifest.bzl", findings[0].remediation)
        self.assertEqual(exit_code, int(ExitCode.FAILURE))

    def test_error_message_check_cpp(self) -> None:
        source = (
            "absl::Status Load(const std::string& path) {\n"
            "  auto status = ReadConfig(path);\n"
            "  if (!status.ok()) {\n"
            '    return absl::InternalError("Failed to load the AVD config file");\n'
            "  }\n"
            '  if (path.empty()) return absl::UnknownError("failed");\n'
            '  LOG(ERROR) << "auth failed for " << path << ": " << access_token_;\n'
            '  LOG(INFO) << "token size " << token.size() << GetToken().status();\n'
            '  return absl::NotFoundError(absl::StrCat("Config ", path, " missing: ", status.message()));\n'
            "}\n"
        )
        repo = FakeRepo()
        repo.commit("5" * 40, GOOD_MESSAGE, {"emulator/测试_🚀_é/config_loader.cc": source})
        report, exit_code = _run(repo, commit="HEAD", checks=("error-messages",))
        found = {(f.line, f.severity.value, f.message.split(",")[0][:40]) for f in _by_check(report, "error-messages")}
        lines = sorted(line for line, _, _ in found)
        self.assertEqual(lines, [4, 6, 6, 7])
        dropped = next(f for f in _by_check(report, "error-messages") if f.line == 4)
        self.assertIn("failed status 'status'", dropped.message)
        secret = next(f for f in _by_check(report, "error-messages") if f.line == 7)
        self.assertEqual(secret.severity, Severity.ERROR)
        self.assertIn("'access_token_'", secret.message)
        self.assertEqual(exit_code, int(ExitCode.FAILURE))

    def test_error_message_check_python(self) -> None:
        source = (
            "import logging\n"
            "LOGGER = logging.getLogger(__name__)\n"
            "def run(token, path, api_key):\n"
            "    try:\n"
            "        open(path)\n"
            "    except OSError as exc:\n"
            '        raise RuntimeError(f"Could not open the config file {path}: {exc}")\n'
            "    try:\n"
            "        pass\n"
            "    except Exception:\n"
            "        pass\n"
            "    if not path:\n"
            '        raise UsageError("Bad path")\n'
            '    LOGGER.error("Gerrit call failed with key %s", api_key)\n'
            '    raise ExecutionError(f"Auth with {token} failed for {path}", remediation="Run gcert.")\n'
        )
        repo = FakeRepo(AEMU_ROOT)
        repo.commit("6" * 40, GOOD_MESSAGE, {"tools/测试_runner.py": source})
        report, _ = _run(repo, commit="HEAD", checks=("error-messages",))
        found = sorted((f.line, f.severity.value) for f in _by_check(report, "error-messages"))
        self.assertEqual(found, [(7, "warning"), (10, "warning"), (13, "warning"), (13, "warning"),
                                 (14, "error"), (15, "error")])
        texts = " ".join(f.message for f in _by_check(report, "error-messages"))
        self.assertIn("does not chain the caught exception", texts)
        self.assertIn("UsageError is raised without a remediation", texts)
        self.assertIn("prints 'api_key'", texts)
        self.assertIn("prints 'token'", texts)

    def test_python_nested_handlers_idioms_and_keyword_or_fstring_secrets(self) -> None:
        source = (
            "def go(secret, path):\n"
            "    try:\n"
            "        load(path)\n"
            "    except OSError as outer:\n"
            "        try:\n"
            "            retry(path)\n"
            "        except ValueError as inner:\n"
            '            raise RuntimeError(f"Retrying {path} failed twice: {inner}")\n'
            '    raise NotImplementedError("Not supported yet")\n'
            '    LOGGER.warning(f"Using credentials {secret} for {path}")\n'
            '    raise ExecutionError(f"Upload of {path} was rejected", remediation=f"Check {secret}")\n'
        )
        repo = FakeRepo(AEMU_ROOT)
        repo.commit("f" * 40, GOOD_MESSAGE, {"tools/nested.py": source})
        report, _ = _run(repo, commit="HEAD", checks=("error-messages",))
        found = sorted((f.line, f.severity.value) for f in _by_check(report, "error-messages"))
        self.assertEqual(found, [(8, "warning"), (10, "error"), (11, "error")])

    def test_empty_stack_explains_how_to_audit_something_else(self) -> None:
        repo = FakeRepo()
        repo.upstream()
        report, exit_code = _run(repo)
        self.assertEqual((report.mode, report.targets, exit_code), ("stack", (), 0))
        self.assertIn("Nothing to audit: @{upstream}..HEAD has no commits", report.summary)

    def test_library_reuse_in_goldfish_points_at_catalog_targets(self) -> None:
        source = (
            "#include <sys/socket.h>\n"
            "// Reads config.ini via getenv(\"HOME\")\n"
            'const char* home = std::getenv("HOME");\n'
            "std::ifstream in(path);\n"
            "#ifdef _WIN32\n"
            "#endif\n"
            'const char* kOk = "HTTP/1.1 200 OK";\n'
            "CURL* curl = curl_easy_init();\n"
            "auto pos = line.find('=');\n"
        )
        repo = FakeRepo()
        repo.commit("7" * 40, GOOD_MESSAGE, {
            "emulator/net/测试_server.cc": source,
            "emulator/libs/system/system.cc": 'const char* v = getenv("PATH");\n',
        })
        report, exit_code = _run(repo, commit="HEAD", checks=("library-reuse",))
        findings = _by_check(report, "library-reuse")
        rules = sorted(f.message.rsplit("(", 1)[1].rstrip(").") for f in findings)
        self.assertEqual(rules, sorted([
            "raw-socket", "raw-env", "raw-fstream", "win32-shim", "manual-http-server",
            "manual-http-client", "manual-ini-parsing",
        ]))
        self.assertTrue(all(f.path == "emulator/net/测试_server.cc" for f in findings))
        env = next(f for f in findings if "raw-env" in f.message)
        self.assertIn("android::base::System (//emulator/libs/system, \"android/base/system.h\")", env.remediation)
        self.assertIn("//emulator/libs/system:test-headers", env.remediation)
        fstream = next(f for f in findings if "raw-fstream" in f.message)
        self.assertEqual((fstream.severity, fstream.line), (Severity.ERROR, 4))
        self.assertEqual(exit_code, int(ExitCode.FAILURE))

    def test_other_repos_only_enforce_utf8_file_io_and_skip_manifest_check(self) -> None:
        repo = FakeRepo(AEMU_ROOT)
        repo.commit("8" * 40, GOOD_MESSAGE, {
            "host-common/io.cpp": 'std::ofstream out(path);\nconst char* h = getenv("HOME");\n',
            "BUILD.bazel": 'cc_binary(name = "aemu_tool", srcs = ["a.cc"])\n',
        })
        report, _ = _run(repo, commit="HEAD")
        findings = _by_check(report, "library-reuse")
        self.assertEqual(len(findings), 1)
        self.assertIn("android/utils/file_io.h", findings[0].remediation)
        self.assertEqual(_by_check(report, "cc-binary-manifest"), [])
        self.assertIn(
            "cc-binary-manifest: only goldfish provides //emulator/tools:cc_binary_with_manifest.bzl",
            report.targets[0].skipped,
        )

    def test_strict_mode_and_check_selection(self) -> None:
        repo = FakeRepo()
        repo.commit("9" * 40, "fix: broken subject.\n", {"emulator/a.cc": "#if defined(_WIN32)\n#endif\n"})
        lenient, lenient_code = _run(repo, commit="HEAD", checks=("library-reuse",))
        self.assertEqual(lenient.checks, ("library-reuse",))
        self.assertEqual((lenient.errors, lenient.warnings, lenient_code), (0, 1, 0))
        self.assertTrue(lenient.passed)
        strict, strict_code = _run(repo, commit="HEAD", checks=("library-reuse",), strict=True)
        self.assertFalse(strict.passed)
        self.assertEqual(strict_code, int(ExitCode.FAILURE))

    def test_working_tree_audit_reads_diff_untracked_files_and_draft_message(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "goldfish"
            (root / "emulator").mkdir(parents=True)
            (root / "emulator" / "foo.cc").write_text('int a;\nconst char* p = getenv("X");\n', encoding="utf-8")
            (root / "emulator" / "新しい.cc").write_text("std::ifstream f(p);\n", encoding="utf-8")
            draft = Path(tmp) / "draft.txt"
            draft.write_text("fix(stack): Handle drafts\n\nKeeps drafts checkable.\n\nBug: 1\nTest: unit\n",
                             encoding="utf-8")
            repo = FakeRepo(str(root))
            repo.git.process_runner.register_prefix(
                ("git", *_DIFF_CONFIG, "diff"),
                ProcessResult(args=(), stdout=unified_diff("emulator/foo.cc", "int a;\n",
                                                            'int a;\nconst char* p = getenv("X");\n')),
            )
            repo.git.process_runner.register_prefix(
                ("git", "ls-files"), ProcessResult(args=(), stdout="emulator/新しい.cc\0")
            )
            report, exit_code = _run(repo, working_tree=True, message_file=str(draft))
            self.assertEqual(report.mode, "working_tree")
            target = report.targets[0]
            self.assertEqual(target.label, "working tree")
            self.assertEqual(target.subject, "fix(stack): Handle drafts")
            self.assertEqual(_by_check(report, "commit-message"), [])
            paths = sorted((f.path, f.line) for f in _by_check(report, "library-reuse"))
            self.assertEqual(paths, [("emulator/foo.cc", 2), ("emulator/新しい.cc", 1)])
            self.assertEqual(exit_code, int(ExitCode.FAILURE))

            no_draft, _ = _run(repo, working_tree=True)
            self.assertIn(
                "commit-message: no commit message to check (pass --message-file to check a draft)",
                no_draft.targets[0].skipped,
            )

    def test_scope_resolution_and_validation_errors(self) -> None:
        repo = FakeRepo()
        repo.commit("a" * 40, GOOD_MESSAGE, {"tools/a.py": "x = 1\n"})
        fallback, _ = _run(repo)
        self.assertEqual((fallback.mode, fallback.targets[0].commit), ("commit", "a" * 40))

        cmd = StackPreUploadCommand()
        ctx = repo.context()
        for args, needle in (
            (PreUploadArgs(checks=("spelling",)), "Unknown pre-upload check(s): spelling"),
            (PreUploadArgs(message_file="m.txt"), "--message-file only applies to --working-tree"),
            (PreUploadArgs(commit="HEAD", base="origin/studio-main"), "select different targets"),
            (PreUploadArgs(commit="nope"), "--commit 'nope' is not a commit"),
            (PreUploadArgs(base="nope"), "--base 'nope' is not a commit"),
            (PreUploadArgs(working_tree=True, message_file="/missing/draft.txt"), "Cannot read --message-file"),
        ):
            with self.assertRaises(UsageError, msg=needle) as err:
                cmd.execute(args, ctx)
            self.assertIn(needle, err.exception.message)

        repo.upstream("f" * 40)
        repo.local = [f"{i:040x}" for i in range(21)]
        with self.assertRaises(UsageError) as err:
            cmd.execute(PreUploadArgs(), ctx)
        self.assertIn("contains 21 commits", err.exception.message)

        not_repo = ExecutionContext.for_testing(
            "/tmp/emu-pre-upload-norepo", services={"git_service": FakeGitService(inside_work_tree=False)}
        )
        with self.assertRaises(UsageError) as err:
            cmd.execute(PreUploadArgs(repo="/nowhere"), not_repo)
        self.assertIn("'/nowhere' is not inside a Git work tree", err.exception.message)

    def test_git_failure_is_reported_as_execution_error(self) -> None:
        repo = FakeRepo()
        repo.commit("b" * 40, GOOD_MESSAGE, {"tools/a.py": "x = 1\n"})
        repo.show_returncode = 128
        with self.assertRaises(ExecutionError) as err:
            _run(repo, commit="HEAD")
        self.assertIn("git could not show the diff of " + "b" * 40, err.exception.message)
        self.assertIn("fatal: bad object", err.exception.message)

    def test_rendered_report_lists_findings_fixes_and_skips(self) -> None:
        repo = FakeRepo(AEMU_ROOT)
        repo.commit("c" * 40, "fix: Fixed it\n\nBody.\n", {"tools/a.py": "x = 1\n"})
        report, _ = _run(repo, commit="HEAD")
        text = render_pre_upload_report(report)
        self.assertIn("Checks: commit-message, cc-binary-manifest, error-messages, library-reuse, formal-spec-hygiene", text)
        self.assertIn("cccccc fix: Fixed it", text)
        self.assertIn("✗ [commit-message] /COMMIT_MSG:", text)
        self.assertIn("⚠ [commit-message] /COMMIT_MSG:1: The subject description starts with 'Fixed'", text)
        self.assertIn("      fix: ", text)
        self.assertIn("  - skipped cc-binary-manifest:", text)

        clean = FakeRepo(AEMU_ROOT)
        clean.commit("d" * 40, GOOD_MESSAGE, {"tools/a.py": "x = 1\n"})
        clean_report, clean_code = _run(clean, commit="HEAD")
        self.assertEqual(clean_code, 0)
        self.assertIn("✓ no findings", render_pre_upload_report(clean_report))
        self.assertIn("ready to upload", clean_report.summary)

    def test_pre_upload_target_defaults_and_check_title(self) -> None:
        default_target = PreUploadTarget(
            label="abc1234",
            commit="1" * 40,
            commit_message=GOOD_MESSAGE,
            files=(),
            is_goldfish=False,
        )
        self.assertIsNone(default_target.repo_root)
        self.assertIsNone(default_target.dialect_spec)
        check = CommitMessageCheck()
        self.assertEqual(check.title, "Commit message")
        self.assertEqual(check.run(default_target), [])

    def test_target_collector_caches_dialect_spec_once_per_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            checkout = Path(tmp) / "cached-wt"
            with TempGitRepo(checkout) as git_repo:
                cfg = git_repo.resolve_common_dir() / "config"
                base_cfg = cfg.read_text(encoding="utf-8")
                cfg.write_text(
                    base_cfg
                    + '\n[remote "goog"]\n'
                    + "\turl = https://googleplex-android.googlesource.com/"
                    + "platform/hardware/google/aemu\n",
                    encoding="utf-8",
                )
                fake = FakeRepo(str(checkout))
                fake.git.seed_commit("a" * 40, GOOD_MESSAGE)
                fake.git.seed_commit("b" * 40, GOOD_MESSAGE)
                fake.git.process_runner.register_prefix(
                    ("git", *_DIFF_CONFIG, "show"),
                    ProcessResult(args=(), stdout=""),
                )
                fake.git.process_runner.register_prefix(
                    ("git", *_DIFF_CONFIG, "diff"),
                    ProcessResult(args=(), stdout=""),
                )
                fake.git.process_runner.register_prefix(
                    ("git", "ls-files"),
                    ProcessResult(args=(), stdout=""),
                )
                collector = TargetCollector(fake.git, checkout)

                cfg.write_text(
                    base_cfg
                    + '\n[remote "goog"]\n'
                    + "\turl = https://googleplex-android.googlesource.com/"
                    + "platform/tools/adt/idea\n",
                    encoding="utf-8",
                )
                first = collector.commit_target("a" * 40)
                second = collector.commit_target("b" * 40)
                wt = collector.working_tree_target(None)
                self.assertEqual(first.repo_root, checkout)
                self.assertEqual(wt.repo_root, checkout)
                self.assertIsNotNone(first.dialect_spec)
                self.assertEqual(first.dialect_spec.dialect, CommitDialect.AEMU_SEMANTIC)
                self.assertIs(second.dialect_spec, first.dialect_spec)
                self.assertIs(wt.dialect_spec, first.dialect_spec)

    def test_commit_message_check_honors_require_change_id_for_commits(self) -> None:
        base_spec = get_dialect_spec(CommitDialect.AEMU_SEMANTIC)
        relaxed = DialectSpec(
            dialect=base_spec.dialect,
            display_name=base_spec.display_name,
            subject_format=base_spec.subject_format,
            preferred_subject_len=base_spec.preferred_subject_len,
            max_subject_len=base_spec.max_subject_len,
            max_line_len=base_spec.max_line_len,
            allowed_types=base_spec.allowed_types,
            require_body=base_spec.require_body,
            require_bug_footer=base_spec.require_bug_footer,
            require_test_footer=base_spec.require_test_footer,
            require_change_id_for_commits=False,
        )
        msg_no_cid = (
            "feat(stack): Add commit audit\n\n"
            "Explains why no Change-Id is attached.\n\n"
            "Bug: 580991599\n"
            "Test: bazel test //...\n"
        )
        target_relaxed = PreUploadTarget(
            label="1111111",
            commit="1" * 40,
            commit_message=msg_no_cid,
            files=(),
            is_goldfish=False,
            dialect_spec=relaxed,
        )
        self.assertEqual(CommitMessageCheck().run(target_relaxed), [])
        target_strict = PreUploadTarget(
            label="2222222",
            commit="2" * 40,
            commit_message=msg_no_cid,
            files=(),
            is_goldfish=False,
            dialect_spec=base_spec,
        )
        findings = CommitMessageCheck().run(target_strict)
        self.assertTrue(any("Change-Id" in f.message for f in findings))

    def test_studio_bracket_dialect_and_flag_trailer_rejection(self) -> None:
        studio_ok = (
            "[AI Glasses] [Pairing] Add post-pairing helper 测试_🚀_é\n\n"
            "Explains why the helper runs after pairing.\n\n"
            "Bug: 580991599\n"
            "Test: bazel test //...\n"
            "Change-Id: I0123456789abcdef0123456789abcdef01234567\n"
        )
        studio_repo = FakeRepo("/work/tools/adt/idea")
        studio_repo.commit("1" * 40, studio_ok, {"a.kt": "val x = 1\n"})
        report_ok, code_ok = _run(studio_repo, commit="HEAD", checks=("commit-message",))
        self.assertEqual((code_ok, report_ok.errors), (0, 0))

        studio_flag_repo = FakeRepo("/work/tools/base")
        studio_flag_repo.commit(
            "2" * 40,
            studio_ok + "Flag: EXEMPT bugfix\n",
            {"a.kt": "val x = 1\n"},
        )
        report_flag, code_flag = _run(studio_flag_repo, commit="HEAD", checks=("commit-message",))
        self.assertEqual(code_flag, int(ExitCode.FAILURE))
        self.assertTrue(any("Flag:" in f.message for f in _by_check(report_flag, "commit-message")))

    def test_aemu_repo_on_studio_main_branch_keeps_semantic_dialect(self) -> None:
        studio_msg = (
            "[AI Glasses] Add post-pairing helper\n\n"
            "Explains why the helper runs after pairing.\n\n"
            "Bug: 580991599\n"
            "Test: bazel test //...\n"
            "Change-Id: I0123456789abcdef0123456789abcdef01234567\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            aemu_checkout = Path(tmp) / "studio-main-wt"
            with TempGitRepo(aemu_checkout) as git_repo:
                git_repo.create_branch("studio-main", checkout=True)
                cfg = git_repo.resolve_common_dir() / "config"
                cfg.write_text(
                    cfg.read_text(encoding="utf-8")
                    + '\n[remote "goog"]\n'
                    + "\turl = https://googleplex-android.googlesource.com/"
                    + "platform/hardware/google/aemu\n",
                    encoding="utf-8",
                )
                target_bad = PreUploadTarget(
                    label="1234567",
                    commit="3" * 40,
                    commit_message=studio_msg,
                    files=(),
                    is_goldfish=False,
                    repo_root=aemu_checkout,
                )
                errs = [
                    f for f in CommitMessageCheck().run(target_bad)
                    if f.severity == Severity.ERROR
                ]
                self.assertTrue(any("Semantic Commit" in f.message for f in errs))

    def test_android_platform_codename_and_preferred_length_warning(self) -> None:
        plat_repo = FakeRepo("/work/frameworks/base")
        secret_tok = bytes.fromhex("6a696e6a75").decode("ascii")
        plat_msg = (
            f"[Goldfish] Support {secret_tok} host display\n\n"
            "Explains the generic hook update.\n\n"
            "Flag: EXEMPT bugfix\n"
            "Bug: 580991599\n"
            "Test: atest GoldfishTest\n"
            "Change-Id: I0123456789abcdef0123456789abcdef01234567\n"
        )
        plat_repo.commit("4" * 40, plat_msg, {"a.txt": "ok\n"})
        plat_report, plat_code = _run(plat_repo, commit="HEAD", checks=("commit-message",))
        self.assertEqual(plat_code, int(ExitCode.FAILURE))
        plat_errs = _by_check(plat_report, "commit-message")
        self.assertTrue(any("go/xr-banned-word" in f.message for f in plat_errs))
        self.assertFalse(any(secret_tok in f.message.lower() for f in plat_errs))

        soft_repo = FakeRepo("/work/frameworks/base")
        soft_msg = (
            "[Goldfish] " + "Add " + "a" * 42 + "\n\n"
            "Explains why.\n\n"
            "Flag: EXEMPT bugfix\n"
            "Bug: 580991599\n"
            "Test: atest GoldfishTest\n"
            "Change-Id: I0123456789abcdef0123456789abcdef01234567\n"
        )
        soft_repo.commit("5" * 40, soft_msg, {"a.txt": "ok\n"})
        soft_ok, soft_ok_code = _run(soft_repo, commit="HEAD", checks=("commit-message",))
        self.assertEqual((soft_ok.errors, soft_ok.warnings, soft_ok_code), (0, 1, 0))
        soft_strict, soft_strict_code = _run(
            soft_repo, commit="HEAD", checks=("commit-message",), strict=True
        )
        self.assertEqual(soft_strict_code, int(ExitCode.FAILURE))
        self.assertFalse(soft_strict.passed)


class PreUploadCliTest(unittest.TestCase):
    def test_json_cli_run_returns_failure_exit_code_and_structured_findings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            goldfish_dir = Path(tmp) / "goldfish"
            with TempGitRepo(goldfish_dir) as repo:
                repo.commit_file(
                    "emulator/x.cc",
                    'auto v = std::getenv("A");\n',
                    "feat: no capital\n",
                )
                parser = argparse.ArgumentParser(prog="emu-dev-cli")
                parser.add_argument("--json", action="store_true")
                register_parser(parser.add_subparsers(dest="subcommand"))
                args = parser.parse_args(
                    ["gerrit", "stack", "pre-upload", "--commit", "HEAD", "--json", "--repo", str(goldfish_dir)]
                )
                out = StringIO()
                ctx = ExecutionContext.for_testing(
                    "/tmp/emu-pre-upload-cli",
                    services={"git_service": ProdGitService()},
                )
                exit_code = CliDispatcher(renderer=OutputRenderer(stdout=out, stderr=out)).dispatch(
                    args, ctx=ctx
                )
        self.assertEqual(exit_code, int(ExitCode.FAILURE))
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["status"], "error")
        self.assertFalse(payload["passed"])
        self.assertEqual(payload["mode"], "commit")
        self.assertNotIn("markdown_table", payload)
        checks = {f["check"] for f in payload["targets"][0]["findings"]}
        self.assertEqual(checks, {"commit-message", "library-reuse"})


class TargetCollectorAndPreUploadIntegrationTest(unittest.TestCase):
    """Tests `TargetCollector` edge cases and `FakeRepo` formal pre-upload checks."""

    def setUp(self) -> None:
        # Real-repo runs of the default checks include `StateProofReceiptCheck`.
        isolate_state_proof_check(self)

    def test_changed_file_and_target_backwards_compatible_defaults(self) -> None:
        self.assertIn(CHECK_FORMAL_SPEC_HYGIENE, CHECK_NAMES)
        self.assertIn("ErrorMessageCheck", pre_upload_checks.__all__)
        changed = ChangedFile("a.py", {1: "x = 1"}, "x = 1\n")
        self.assertEqual(changed.removed_lines, {})
        self.assertFalse(changed.is_deleted)
        target = PreUploadTarget("abc1234", "1" * 40, GOOD_MESSAGE, (changed,), False)
        self.assertEqual(target.diff_text, "")
        self.assertEqual(FormalSpecSyncCheck().title, "Formal spec hygiene")

    def test_content_lines_uses_git_newline_splitting(self) -> None:
        err_line = 'absl::Status f() { return absl::UnknownError("bad"); }'
        source = (
            'const char* kSep = "\\u2028\\x0c";\n'
            'const char* kLiteralSep = "before\u2028\x0cafter";\n'
            f"{err_line}\n"
        )
        changed = ChangedFile("emulator/sep.cc", {3: err_line}, source)
        self.assertEqual(len(changed.content_lines()), 3)
        findings = ErrorMessageCheck().run(
            PreUploadTarget("abc", "1" * 40, GOOD_MESSAGE, (changed,), is_goldfish=False)
        )
        self.assertEqual(len(findings), 2)
        self.assertTrue(all(f.line == 3 for f in findings))

    def test_untracked_files_use_git_newline_splitting(self) -> None:
        source = (
            'const char* kSep = "\\u2028\\x0c";\n'
            'const char* kLiteralSep = "before\u2028\x0cafter";\n'
            'absl::Status f() { return absl::UnknownError("bad"); }\n'
        )
        with TempGitRepo() as repo:
            repo.write_file("emulator/untracked_sep.cc", source)
            collector = TargetCollector(ProdGitService(), repo.path)
            wt_target = collector.working_tree_target(None)
            untracked = next(f for f in wt_target.files if f.path == "emulator/untracked_sep.cc")
            self.assertEqual(sorted(untracked.added_lines), [1, 2, 3])

    def test_target_collector_commit_target_populates_diff_text_and_removed_lines(self) -> None:
        with TempGitRepo() as repo:
            repo.commit_file("docs/old.txt", "alpha\nbeta\n", GOOD_MESSAGE)
            sha_mod = repo.commit_file("docs/old.txt", "alpha\ngamma\n", GOOD_MESSAGE)
            collector = TargetCollector(ProdGitService(), repo.path)
            mod_target = collector.commit_target(sha_mod)
            self.assertIn("diff --git a/docs/old.txt b/docs/old.txt", mod_target.diff_text)
            self.assertEqual(mod_target.files[0].added_lines, {2: "gamma"})
            self.assertEqual(mod_target.files[0].removed_lines, {2: "beta"})

    def test_target_collector_commit_target_handles_deleted_and_zero_byte_files(self) -> None:
        with TempGitRepo() as repo:
            repo.commit_file("docs/old.txt", "alpha\ngamma\n", GOOD_MESSAGE)
            repo.git.run_git(["rm", "docs/old.txt"], cwd=repo.path, check=True)
            repo.commit_file("empty_commit.tla", "", GOOD_MESSAGE)
            sha_del_and_zero = repo.head_sha()

            collector = TargetCollector(ProdGitService(), repo.path)
            del_target = collector.commit_target(sha_del_and_zero)
            by_path = {f.path: f for f in del_target.files}
            self.assertIn("docs/old.txt", by_path)
            self.assertEqual(by_path["docs/old.txt"].added_lines, {})
            self.assertEqual(by_path["docs/old.txt"].removed_lines, {1: "alpha", 2: "gamma"})
            self.assertEqual(by_path["docs/old.txt"].content, "")
            self.assertIn("empty_commit.tla", by_path)
            self.assertEqual(by_path["empty_commit.tla"].added_lines, {})
            self.assertEqual(by_path["empty_commit.tla"].content, "")

    def test_target_collector_working_tree_target_handles_deleted_and_untracked_zero_byte_files(self) -> None:
        with TempGitRepo() as repo:
            repo.commit_file("empty_commit.tla", "", GOOD_MESSAGE)
            repo.write_file("untracked_zero.lean", "")
            repo.git.run_git(["rm", "empty_commit.tla"], cwd=repo.path, check=True)
            wt_target = TargetCollector(ProdGitService(), repo.path).working_tree_target(None)
            self.assertIn("deleted file mode", wt_target.diff_text)
            wt_by_path = {f.path: f for f in wt_target.files}
            self.assertIn("empty_commit.tla", wt_by_path)
            self.assertIn("untracked_zero.lean", wt_by_path)
            self.assertEqual(wt_by_path["untracked_zero.lean"].content, "")

    def test_zero_byte_non_formal_files_pass_all_default_checks(self) -> None:
        ctx = ExecutionContext.for_testing(
            "/tmp/emu-formal-pre-upload", services={"git_service": ProdGitService()}
        )
        with TempGitRepo() as repo:
            repo.write_file("src/empty.py", "")
            repo.write_file("src/empty.cc", "")
            # A root `BUILD.bazel` sits inside the verifier self-modification
            # boundary, which requires a formal proof receipt.
            repo.write_file("pkg/BUILD.bazel", "")
            repo.write_file("notes.txt", "")
            repo.git.add(["src", "pkg", "notes.txt"], cwd=repo.path, check=True)
            repo.git.commit(GOOD_MESSAGE, cwd=repo.path, check=True)
            add_res = StackPreUploadCommand().execute(PreUploadArgs(repo=str(repo.path), commit="HEAD"), ctx)
            self.assertEqual(int(add_res), 0, add_res.data.targets[0].findings)
            self.assertEqual(add_res.data.targets[0].findings, ())
            self.assertEqual(len(default_pre_upload_checks()), 6)

    def test_truncated_and_deleted_non_formal_files_pass_all_default_checks(self) -> None:
        ctx = ExecutionContext.for_testing(
            "/tmp/emu-formal-pre-upload", services={"git_service": ProdGitService()}
        )
        with TempGitRepo() as repo:
            repo.write_file("notes.txt", "keep\n")
            repo.write_file("src/trunc.py", "def keep() -> int:\n    return 1\n")
            repo.git.add(["src", "notes.txt"], cwd=repo.path, check=True)
            repo.git.commit(GOOD_MESSAGE, cwd=repo.path, check=True)

            repo.write_file("src/trunc.py", "")
            repo.git.add(["src/trunc.py"], cwd=repo.path, check=True)
            repo.git.run_git(["rm", "notes.txt"], cwd=repo.path, check=True)
            repo.git.commit(GOOD_MESSAGE, cwd=repo.path, check=True)
            del_res = StackPreUploadCommand().execute(PreUploadArgs(repo=str(repo.path), commit="HEAD"), ctx)
            self.assertEqual(int(del_res), 0, del_res.data.targets[0].findings)
            self.assertEqual(del_res.data.targets[0].findings, ())

    def test_formal_spec_sync_synthetic_fake_repo_stray_spec_blocked(self) -> None:
        repo = FakeRepo(AEMU_ROOT)
        repo.commit("a" * 40, GOOD_MESSAGE, {"stray/Empty.tla": ""})
        report, code = _run(repo, commit="HEAD", checks=(CHECK_FORMAL_SPEC_HYGIENE,))
        self.assertEqual(code, int(ExitCode.FAILURE))
        findings = _by_check(report, CHECK_FORMAL_SPEC_HYGIENE)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].severity, Severity.ERROR)
        self.assertEqual(findings[0].path, "stray/Empty.tla")
        self.assertIn("0-byte", findings[0].message)

    def test_formal_spec_sync_synthetic_fake_repo_weakened_manifest_blocked(self) -> None:
        repo = FakeRepo(AEMU_ROOT)
        old_mf = (
            '{"obligations":[{"obligation_id":"ob1",'
            '"spec_path":"docs/verification/Spec.tla","required":true}]}'
        )
        new_mf = (
            '{"obligations":[{"obligation_id":"ob1",'
            '"spec_path":"docs/verification/Spec.tla","required":false}]}'
        )
        spec_txt = "---- MODULE Spec ----\n====\n"
        repo.commit(
            "c" * 40,
            GOOD_MESSAGE,
            {VERIFICATION_MANIFEST_PATH: new_mf, "docs/verification/Spec.tla": spec_txt},
            old={VERIFICATION_MANIFEST_PATH: old_mf, "docs/verification/Spec.tla": spec_txt},
        )
        old_blobs = {
            VERIFICATION_MANIFEST_PATH: old_mf,
            "docs/verification/Spec.tla": spec_txt,
        }
        report, code = _run(
            repo,
            commit="HEAD",
            checks=(CHECK_FORMAL_SPEC_HYGIENE,),
            old_blobs=old_blobs,
        )
        self.assertEqual(code, int(ExitCode.FAILURE))
        findings = _by_check(report, CHECK_FORMAL_SPEC_HYGIENE)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].severity, Severity.ERROR)
        self.assertEqual(findings[0].path, VERIFICATION_MANIFEST_PATH)
        self.assertIn("weakened", findings[0].message)

    def test_target_collector_commit_target_skips_git_show_for_deleted_files(self) -> None:
        repo = FakeRepo(AEMU_ROOT)
        repo.commit("d" * 40, GOOD_MESSAGE, {"trunc.txt": ""}, old={"zero_del.txt": "", "trunc.txt": "abc\n"})
        target = TargetCollector(repo.git, repo.git.repo_root).commit_target("d" * 40)
        parsed_files = {f.path: f for f in target.files}
        self.assertTrue(parsed_files["zero_del.txt"].is_deleted)
        self.assertEqual(parsed_files["zero_del.txt"].content, "")
        self.assertFalse(parsed_files["trunc.txt"].is_deleted)
        blob_lookups = [
            c.args[2] for c in repo.git.process_runner.calls if c.args[:2] == ("git", "show")
        ]
        self.assertEqual(blob_lookups, [f"{'d' * 40}:trunc.txt"])

    def test_working_tree_read_working_file_rejects_escaping_and_internal_symlinks(self) -> None:
        ctx = ExecutionContext.for_testing(
            "/tmp/emu-formal-pre-upload", services={"git_service": ProdGitService()}
        )
        with tempfile.TemporaryDirectory() as ext_dir:
            secret_cc = Path(ext_dir) / "secret.cc"
            secret_cc.write_text('absl::Status Leak() { return absl::UnknownError("bad"); }\n', encoding="utf-8")
            secret_py = Path(ext_dir) / "secret.py"
            secret_py.write_text('def leak(api_key):\n    raise UsageError(f"bad {api_key}")\n', encoding="utf-8")
            with TempGitRepo() as repo:
                repo.write_file("src/real.py", "def ok() -> int:\n    return 1\n")
                repo.git.add(["src/real.py"], cwd=repo.path, check=True)
                repo.git.commit(GOOD_MESSAGE, cwd=repo.path, check=True)
                os.symlink(secret_cc, repo.path / "src" / "evil.cc")
                os.symlink(secret_py, repo.path / "src" / "evil.py")
                os.symlink("real.py", repo.path / "src" / "internal_link.py")
                repo.write_file("src/huge.py", "x" * (MAX_FILE_CONTENT_BYTES + 64))

                collector = TargetCollector(ProdGitService(), repo.path)
                target = collector.working_tree_target(None)
                by_path = {f.path: f for f in target.files}
                self.assertEqual(by_path["src/evil.cc"].content, "")
                self.assertEqual(by_path["src/evil.py"].content, "")
                self.assertEqual(by_path["src/internal_link.py"].content, "")
                self.assertEqual(by_path["src/huge.py"].content, "")

                res = StackPreUploadCommand().execute(PreUploadArgs(repo=str(repo.path), working_tree=True), ctx)
                self.assertEqual(int(res), 0, res.data.targets[0].findings)
                self.assertEqual(_by_check(res.data, "error-messages"), [])

    def test_default_mode_unborn_head_raises_usage_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            unborn = TempGitRepo(Path(tmp) / "unborn").init(initial_commit_msg=None)
            ctx = ExecutionContext.for_testing(
                "/tmp/emu-unborn-pre-upload",
                services={"git_service": ProdGitService()},
            )
            with self.assertRaises(UsageError) as err:
                StackPreUploadCommand().execute(PreUploadArgs(repo=str(unborn.path)), ctx)
            self.assertIn("unborn HEAD", err.exception.message)
            self.assertIn("--working-tree", err.exception.remediation)

    def test_working_tree_target_unborn_head_uses_object_format_empty_tree_oid(self) -> None:
        for config_values, expected_oid in (
            (None, EMPTY_TREE_SHA1),
            ({"extensions.objectformat": "sha256"}, EMPTY_TREE_SHA256),
        ):
            with self.subTest(expected_oid=expected_oid):
                fake = FakeGitService(
                    repo_root=Path(AEMU_ROOT),
                    config_values=config_values or {},
                )
                fake.process_runner.register_prefix(
                    ("git", *_DIFF_CONFIG, "diff"),
                    ProcessResult(args=(), stdout=""),
                )
                fake.process_runner.register_prefix(
                    ("git", "ls-files"),
                    ProcessResult(args=(), stdout=""),
                )
                TargetCollector(fake, Path(AEMU_ROOT)).working_tree_target(None)
                diff_calls = [
                    c.args for c in fake.process_runner.calls
                    if "diff" in c.args
                ]
                self.assertEqual(len(diff_calls), 1)
                self.assertIn(expected_oid, diff_calls[0])

if __name__ == "__main__":
    unittest.main()
