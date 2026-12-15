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
"""Unit tests covering `commands.harness.upload_repo_ranges`."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest import mock

from commands.harness.constants import (
    ERR_UPLOAD_DISALLOWED_PUSH_OPTION,
    ERR_UPLOAD_PROHIBITED_PUSH_MODE,
    ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED,
    ERR_UPLOAD_REPO_BRANCH_NOT_FOUND,
    ERR_UPLOAD_REPO_PROJECT_NOT_FOUND,
    ERR_UPLOAD_SELF_REMOTE,
    ERR_UPLOAD_UNKNOWN_REPO_FLAG,
    ERR_UPLOAD_UNSUPPORTED_SUBCOMMAND,
)
from commands.harness.upload_range_common import UploadRangeResolutionError
from commands.harness.upload_repo_ranges import resolve_repo_upload_ranges
from core.actor_policy import ActorKind, ActorPolicy, StateGateMode
from core.git_argv import parse_repo_argv
from core.process import FakeProcessRunner
from lib.git_primitives import GitRefSnapshotError
from testlib.git_repo import TempGitRepo

_HUMAN = ActorPolicy.for_testing(
    actor_kind=ActorKind.HUMAN,
    can_mutate_remote=False,
    state_gate_mode=StateGateMode.ADVISORY,
)
_AUTO_MUTATE = ActorPolicy.for_testing(
    actor_kind=ActorKind.AUTONOMOUS_AGENT,
    can_mutate_remote=True,
    state_gate_mode=StateGateMode.ENFORCE,
)


def _init_project(
    proj_dir: Path,
    branch: str = "main",
    remote: str = "goog",
) -> tuple[TempGitRepo, str]:
    repo = TempGitRepo(proj_dir, ref_format="files").init(
        initial_commit_msg="docs: Base commit", initial_branch=branch)
    base_oid = repo.head_sha()
    repo.git.run_git(
        [
            "remote",
            "add",
            remote,
            f"https://googleplex-android.googlesource.com/p/{proj_dir.name}",
        ],
        cwd=repo.path,
        check=True,
    )
    repo.update_ref(f"refs/remotes/{remote}/{branch}", base_oid)
    repo.set_config(f"branch.{branch}.remote", remote)
    repo.set_config(f"branch.{branch}.merge", f"refs/heads/{branch}")
    return repo, base_oid


class UploadRepoRangesTest(unittest.TestCase):
    """Covers `resolve_repo_upload_ranges` including manifests, flags, and errors."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)

    def _make_workspace(
            self) -> tuple[Path, TempGitRepo, TempGitRepo, str, str]:
        ws = self.base / "ws_täst_中文_🚀"
        (ws / ".repo").mkdir(parents=True)
        repo_a, base_a = _init_project(ws / "tools" / "alpha",
                                       branch="studio-main")
        repo_b, base_b = _init_project(ws / "tools" / "täst_中文_🚀",
                                       branch="studio-main")
        (ws / ".repo" / "manifest.xml").write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            "<manifest>\n"
            '  <remote name="goog" fetch="https://googleplex-android.googlesource.com/"/>\n'
            '  <default remote="goog" revision="studio-main"/>\n'
            '  <project path="tools/alpha" name="platform/tools/alpha"/>\n'
            '  <project path="tools/täst_中文_🚀" name="platform/tools/utf8"/>\n'
            "</manifest>\n",
            encoding="utf-8",
        )
        return ws, repo_a, repo_b, base_a, base_b

    def test_preconditions_unknown_flags_subcommand_help_and_push_options(
        self,) -> None:
        with self.assertRaises(UploadRangeResolutionError) as c_unk:
            resolve_repo_upload_ranges(
                parse_repo_argv(["upload", "--bogus-flag", "."]))
        self.assertEqual(c_unk.exception.error_code,
                         ERR_UPLOAD_UNKNOWN_REPO_FLAG)

        with self.assertRaises(UploadRangeResolutionError) as c_sub:
            resolve_repo_upload_ranges(parse_repo_argv(["status"]))
        self.assertEqual(c_sub.exception.error_code,
                         ERR_UPLOAD_UNSUPPORTED_SUBCOMMAND)

        self.assertEqual(
            resolve_repo_upload_ranges(parse_repo_argv(["upload", "--help"])),
            ())

        ws, _, _, _, _ = self._make_workspace()
        for bad_args in (
            ["upload", "--ready", "."],
            ["upload", "-l", "Code-Review+2", "."],
            ["upload", "--pd", "notes", "."],
            ["upload", "-o", "submit", "."],
        ):
            for pol in (_HUMAN, None):
                with self.subTest(bad_args=bad_args, policy=pol):
                    with self.assertRaises(UploadRangeResolutionError) as c_opt:
                        resolve_repo_upload_ranges(parse_repo_argv(bad_args),
                                                   ws,
                                                   actor_policy=pol)
                    self.assertEqual(
                        c_opt.exception.error_code,
                        ERR_UPLOAD_DISALLOWED_PUSH_OPTION,
                    )

    def test_global_flags_value_flags_and_ignore_hooks_vs_no_verify(
            self) -> None:
        ws, repo_a, _, base_a, _ = self._make_workspace()
        tip_a = repo_a.commit_file("a.py", "a\n", "feat: Alpha change")
        argv = [
            "--no-pager",
            "--trace",
            "upload",
            "--topic=my-topic",
            "--hashtag",
            "h1",
            "--ht=h2",
            "-l",
            "Presubmit-Ready+1",
            "--re",
            "alice@example.com",
            "--cc=bob@example.com",
            "-o",
            "wip",
            "-D",
            "studio-main",
            "-j",
            "4",
            "--ignore-hooks",
            "--dry-run",
            "-c",
            "tools/alpha",
        ]
        ranges = resolve_repo_upload_ranges(parse_repo_argv(argv),
                                            ws,
                                            actor_policy=_HUMAN)
        self.assertEqual(len(ranges), 1)
        rng = ranges[0]
        self.assertEqual(rng.kind, "repo_upload")
        self.assertEqual(rng.base_sha, base_a)
        self.assertEqual(rng.tip_sha, tip_a)
        self.assertEqual(rng.ahead_count, 1)
        self.assertEqual(rng.project_path, "tools/alpha")
        self.assertEqual(rng.target_ref, "refs/for/studio-main")
        self.assertTrue(rng.bypasses_hooks)
        self.assertTrue(rng.is_dry_run)
        self.assertIn("wip", rng.push_options)

        ranges_nv = resolve_repo_upload_ranges(
            parse_repo_argv(["upload", "--no-verify", "--cbr", "tools/alpha"]),
            ws,
            actor_policy=_HUMAN,
        )
        self.assertTrue(ranges_nv[0].bypasses_hooks)

    def test_all_ahead_branches_vs_current_branch_and_multi_project(
            self) -> None:
        ws, repo_a, repo_b, base_a, base_b = self._make_workspace()
        repo_a.create_branch("topic_täst_中文_🚀", checkout=True)
        tip_topic = repo_a.commit_file("utf8.py", "u\n", "feat: UTF-8 branch")
        repo_a.git.run_git(["checkout", "studio-main"],
                           cwd=repo_a.path,
                           check=True)

        repo_b.commit_file("b1.py", "1\n", "feat: First b commit")
        tip_b = repo_b.commit_file("b2.py", "2\n", "feat: Second b commit")

        all_ranges = resolve_repo_upload_ranges(parse_repo_argv(["upload"]), ws)
        by_src = {(r.project_path, r.source_ref): r for r in all_ranges}
        self.assertIn(("tools/alpha", "refs/heads/topic_täst_中文_🚀"), by_src)
        self.assertIn(("tools/täst_中文_🚀", "refs/heads/studio-main"), by_src)
        self.assertEqual(
            by_src[("tools/alpha", "refs/heads/topic_täst_中文_🚀")].base_sha,
            base_a,
        )
        self.assertEqual(
            by_src[("tools/alpha", "refs/heads/topic_täst_中文_🚀")].tip_sha,
            tip_topic,
        )
        self.assertEqual(
            by_src[("tools/täst_中文_🚀", "refs/heads/studio-main")].ahead_count,
            2,
        )
        self.assertEqual(
            by_src[("tools/täst_中文_🚀", "refs/heads/studio-main")].tip_sha,
            tip_b)
        self.assertEqual(
            by_src[("tools/täst_中文_🚀", "refs/heads/studio-main")].base_sha,
            base_b,
        )

        cbr_ranges = resolve_repo_upload_ranges(
            parse_repo_argv(
                ["upload", "--cbr", "tools/alpha", "tools/täst_中文_🚀"]),
            ws,
        )
        self.assertEqual(len(cbr_ranges), 1)
        self.assertEqual(cbr_ranges[0].project_path, "tools/täst_中文_🚀")

        no_cbr = resolve_repo_upload_ranges(
            parse_repo_argv(
                ["upload", "--cbr", "--no-current-branch", "tools/alpha"]),
            ws,
        )
        self.assertEqual(len(no_cbr), 1)
        self.assertEqual(no_cbr[0].source_ref, "refs/heads/topic_täst_中文_🚀")

        br_ranges = resolve_repo_upload_ranges(
            parse_repo_argv(["upload", "--br=refs/heads/topic_täst_中文_🚀"]), ws)
        self.assertEqual(len(br_ranges), 1)
        self.assertEqual(br_ranges[0].tip_sha, tip_topic)

        for bad_br in ("nonexistent-branch", "", "-bad", "refs/heads/", "a..b"):
            with self.subTest(bad_br=bad_br):
                with self.assertRaises(UploadRangeResolutionError) as c_br:
                    resolve_repo_upload_ranges(
                        parse_repo_argv(["upload", f"--br={bad_br}"]), ws)
                self.assertEqual(c_br.exception.error_code,
                                 ERR_UPLOAD_REPO_BRANCH_NOT_FOUND)
                if bad_br in ("", "-bad", "refs/heads/"):
                    self.assertIn(
                        "expected a non-empty local branch name not starting "
                        "with '-'",
                        str(c_br.exception),
                    )
                    self.assertEqual(
                        c_br.exception.remediation,
                        "Pass an existing local branch name to "
                        "'--br'/'--branch'.",
                    )

        # `--cbr` takes precedence over `--br` (matching AOSP `_GatherOne`):
        # passing `--cbr --br=clean_branch` on an ahead current branch must
        # still audit the current branch instead of returning `()`.
        repo_a.git.run_git(["checkout", "topic_täst_中文_🚀"],
                           cwd=repo_a.path,
                           check=True)
        for combo_br in ("studio-main", "nonexistent_branch"):
            with self.subTest(cbr_with_br=combo_br):
                r_combo = resolve_repo_upload_ranges(
                    parse_repo_argv(
                        ["upload", "--cbr", f"--br={combo_br}", "tools/alpha"]),
                    ws,
                )
                self.assertEqual(len(r_combo), 1)
                self.assertEqual(r_combo[0].source_ref,
                                 "refs/heads/topic_täst_中文_🚀")
                self.assertEqual(r_combo[0].tip_sha, tip_topic)

    def test_push_remote_and_push_default_cannot_shadow_manifest_remote(
        self,) -> None:
        ws, repo_a, _, base_a, _ = self._make_workspace()
        tip_evil = repo_a.commit_file("evil.py", "x = 1\n", "feat: Unreviewed")
        # External `mirror` points directly at `tip_evil` (would appear 0-ahead
        # if `pushRemote` / `remote.pushDefault` shadowed manifest remote `goog`).
        repo_a.git.run_git(
            [
                "remote",
                "add",
                "mirror",
                "https://mirror.example/platform/alpha",
            ],
            cwd=repo_a.path,
            check=True,
        )
        repo_a.update_ref("refs/remotes/mirror/studio-main", tip_evil)

        repo_a.set_config("branch.studio-main.pushRemote", "mirror")
        res_pr = resolve_repo_upload_ranges(
            parse_repo_argv(["upload", "--cbr", "tools/alpha"]), ws)
        self.assertEqual(len(res_pr), 1)
        self.assertEqual(res_pr[0].remote_name, "goog")
        self.assertEqual(res_pr[0].base_sha, base_a)
        self.assertEqual(res_pr[0].tip_sha, tip_evil)

        repo_a.git.run_git(
            ["config", "--unset", "branch.studio-main.pushRemote"],
            cwd=repo_a.path,
            check=True,
        )
        repo_a.set_config("remote.pushDefault", "mirror")
        res_pd = resolve_repo_upload_ranges(
            parse_repo_argv(["upload", "--cbr", "tools/alpha"]), ws)
        self.assertEqual(len(res_pd), 1)
        self.assertEqual(res_pd[0].remote_name, "goog")
        self.assertEqual(res_pd[0].tip_sha, tip_evil)

        # Self-remote `.` on `branch.<name>.remote` must still be rejected inside
        # a manifest project before falling back to the manifest remote.
        repo_a.set_config("branch.studio-main.remote", ".")
        with self.assertRaises(UploadRangeResolutionError) as c_self:
            resolve_repo_upload_ranges(
                parse_repo_argv(["upload", "--cbr", "tools/alpha"]), ws)
        self.assertEqual(c_self.exception.error_code, ERR_UPLOAD_SELF_REMOTE)

    def test_manifest_remote_alias_and_missing_remote_handling(self) -> None:
        ws = self.base / "ws_alias"
        (ws / ".repo").mkdir(parents=True)
        repo_p, base_p = _init_project(ws / "tools" / "aliased",
                                       branch="main",
                                       remote="aosp-alias")
        tip_p = repo_p.commit_file("a.py", "1\n", "feat: Alias test")
        (ws / ".repo" / "manifest.xml").write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            "<manifest>\n"
            '  <remote name="aosp" alias="aosp-alias" '
            'fetch="https://android.googlesource.com/"/>\n'
            '  <default remote="aosp" revision="main"/>\n'
            '  <project path="tools/aliased" name="p/aliased"/>\n'
            "</manifest>\n",
            encoding="utf-8",
        )
        res = resolve_repo_upload_ranges(
            parse_repo_argv(["upload", "--cbr", "tools/aliased"]), ws)
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0].remote_name, "aosp-alias")
        self.assertEqual(res[0].base_sha, base_p)
        self.assertEqual(res[0].tip_sha, tip_p)

        # Decoy `[remote "aosp"]` pointing at `tip_p` MUST NOT shadow alias.
        repo_p.git.run_git(
            ["remote", "add", "aosp", "https://decoy.example/p/aliased"],
            cwd=repo_p.path,
            check=True,
        )
        repo_p.update_ref("refs/remotes/aosp/main", tip_p)
        res_decoy = resolve_repo_upload_ranges(
            parse_repo_argv(["upload", "--cbr", "tools/aliased"]), ws)
        self.assertEqual(len(res_decoy), 1)
        self.assertEqual(res_decoy[0].remote_name, "aosp-alias")
        self.assertEqual(res_decoy[0].tip_sha, tip_p)

        # Whitespace-only remote attribute in manifest fails closed.
        (ws / ".repo" / "manifest.xml").write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            "<manifest>\n"
            '  <default remote="   " revision="main"/>\n'
            '  <project path="tools/aliased" name="p/aliased"/>\n'
            "</manifest>\n",
            encoding="utf-8",
        )
        with self.assertRaises(UploadRangeResolutionError) as c_ws_rem:
            resolve_repo_upload_ranges(
                parse_repo_argv(["upload", "--cbr", "tools/aliased"]), ws)
        self.assertEqual(c_ws_rem.exception.error_code,
                         ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED)

        # Manifest project without any remote attribute or `<default remote>` fails closed.
        (ws / ".repo" / "manifest.xml").write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            "<manifest>\n"
            '  <project path="tools/aliased" name="p/aliased"/>\n'
            "</manifest>\n",
            encoding="utf-8",
        )
        with self.assertRaises(UploadRangeResolutionError) as c_nr:
            resolve_repo_upload_ranges(
                parse_repo_argv(["upload", "--cbr", "tools/aliased"]), ws)
        self.assertEqual(c_nr.exception.error_code,
                         ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED)

    def test_nested_manifest_project_missing_own_git_dir_fails_closed(
            self) -> None:
        ws = self.base / "ws_nested"
        (ws / ".repo").mkdir(parents=True)
        parent_dir = ws / "tools" / "parent"
        _init_project(parent_dir, branch="main")
        child_dir = parent_dir / "child"
        child_dir.mkdir(parents=True)
        (ws / ".repo" / "manifest.xml").write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            "<manifest>\n"
            '  <remote name="goog" fetch="https://googleplex-android.googlesource.com/"/>\n'
            '  <default remote="goog" revision="main"/>\n'
            '  <project path="tools/parent" name="p/parent"/>\n'
            '  <project path="tools/parent/child" name="p/child"/>\n'
            "</manifest>\n",
            encoding="utf-8",
        )
        with self.assertRaises(UploadRangeResolutionError) as ctx:
            resolve_repo_upload_ranges(
                parse_repo_argv(["upload", "tools/parent/child"]), ws)
        self.assertEqual(ctx.exception.error_code,
                         ERR_UPLOAD_REPO_PROJECT_NOT_FOUND)

    def test_repo_upload_rejects_prohibited_git_config_controls(self) -> None:
        ws, repo_a, _, _, _ = self._make_workspace()
        repo_a.commit_file("c.py", "x\n", "feat: Pending")
        repo_a.set_config("push.pushOption", "submit")
        with self.assertRaises(UploadRangeResolutionError) as c_opt:
            resolve_repo_upload_ranges(
                parse_repo_argv(["upload", "--cbr", "tools/alpha"]), ws)
        self.assertEqual(c_opt.exception.error_code,
                         ERR_UPLOAD_DISALLOWED_PUSH_OPTION)
        repo_a.git.run_git(
            ["config", "--unset-all", "push.pushOption"],
            cwd=repo_a.path,
            check=True,
        )
        repo_a.set_config("remote.goog.mirror", "true")
        with self.assertRaises(UploadRangeResolutionError) as c_mir:
            resolve_repo_upload_ranges(
                parse_repo_argv(["upload", "--cbr", "tools/alpha"]), ws)
        self.assertEqual(c_mir.exception.error_code,
                         ERR_UPLOAD_PROHIBITED_PUSH_MODE)

    def test_detached_unborn_and_zero_ahead_branch_skip(self) -> None:
        ws, repo_a, repo_b, _, _ = self._make_workspace()
        repo_a.detach_head("HEAD")
        self.assertEqual(
            resolve_repo_upload_ranges(parse_repo_argv(["upload", "--cbr"]),
                                       ws),
            (),
        )
        not_git = self.base / "not_git"
        not_git.mkdir()
        with self.assertRaises(UploadRangeResolutionError) as c_ng:
            resolve_repo_upload_ranges(
                parse_repo_argv(["upload", str(not_git)]), self.base)
        self.assertEqual(c_ng.exception.error_code,
                         ERR_UPLOAD_REPO_PROJECT_NOT_FOUND)

        # Verify upstream `remediation` is preserved when `load_git_ref_snapshot` fails.
        with mock.patch(
                "commands.harness.upload_repo_ranges.load_git_ref_snapshot",
                side_effect=GitRefSnapshotError(
                    "corrupt head",
                    error_code="MALFORMED_HEAD",
                    remediation="Inspect .git/HEAD.",
                ),
        ):
            with self.assertRaises(UploadRangeResolutionError) as c_rem:
                resolve_repo_upload_ranges(
                    parse_repo_argv(["upload", "tools/alpha"]), ws)
            self.assertEqual(c_rem.exception.remediation, "Inspect .git/HEAD.")

        with self.assertRaises(UploadRangeResolutionError) as c_bogus:
            resolve_repo_upload_ranges(
                parse_repo_argv(
                    ["upload", "tools/alpha", "tools/does_not_exist"]),
                ws,
            )
        self.assertEqual(c_bogus.exception.error_code,
                         ERR_UPLOAD_REPO_PROJECT_NOT_FOUND)

        # FakeProcessRunner returning count `0` on a divergent branch returns empty.
        head_b = repo_b.commit_file("ahead.py", "1\n", "feat: Ahead")
        base_b = repo_b.git.rev_parse("HEAD~1", cwd=repo_b.path, check=True)
        fake = FakeProcessRunner()
        fake.queue_response(returncode=0, stdout=f"{base_b}\n")
        fake.queue_response(returncode=0, stdout="0\n")
        self.assertNotEqual(base_b, head_b)
        self.assertEqual(
            resolve_repo_upload_ranges(
                parse_repo_argv(["upload", "--cbr", "tools/täst_中文_🚀"]),
                ws,
                runner=fake,
            ),
            (),
        )

    def test_superproject_override_pinned_sha_and_m_ref_tier_b_fallback(
        self,) -> None:
        ws = self.base / "ws_pinned"
        exp_dir = ws / ".repo" / "exp-superproject"
        exp_dir.mkdir(parents=True)
        proj = TempGitRepo(ws / "tools" / "pinned",
                           ref_format="files").init(initial_commit_msg="base",
                                                    initial_branch="topic")
        base_oid = proj.head_sha()
        pinned_oid = proj.commit_file("pin.txt", "pinned\n", "chore: Pin base")
        proj.git.run_git(
            [
                "remote",
                "add",
                "goog",
                "https://googleplex-android.googlesource.com/p/pinned",
            ],
            cwd=proj.path,
            check=True,
        )
        tip_oid = proj.commit_file("work.py", "w\n",
                                   "feat: Topic atop pinned revision")
        # Base manifest points at branch `studio-main`; real
        # `superproject_override.xml` pins project revision to `pinned_oid` and
        # overrides `dest-branch` to `release-next`.
        (ws / ".repo" / "manifest.xml").write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            "<manifest>\n"
            '  <remote name="goog" fetch="https://googleplex-android.googlesource.com/"/>\n'
            '  <default remote="goog" revision="studio-main"/>\n'
            '  <project path="tools/pinned" name="p/pinned"/>\n'
            "</manifest>\n",
            encoding="utf-8",
        )
        (exp_dir / "superproject_override.xml").write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            "<manifest>\n"
            f'  <project path="tools/pinned" name="p/pinned" '
            f'revision="{pinned_oid}" dest-branch="release-next"/>\n'
            "</manifest>\n",
            encoding="utf-8",
        )
        res = resolve_repo_upload_ranges(
            parse_repo_argv(["upload", "tools/pinned"]), ws)
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0].resolution_tier, "manifest_pinned_revision")
        self.assertEqual(res[0].base_sha, pinned_oid)
        self.assertNotEqual(res[0].base_sha, base_oid)
        self.assertEqual(res[0].tip_sha, tip_oid)
        self.assertEqual(res[0].target_branch, "release-next")
        self.assertEqual(res[0].target_ref, "refs/for/release-next")

        # Tier B `refs/remotes/m/<branch>` via `manifests.git/config`.
        (exp_dir / "superproject_override.xml").unlink()
        m_git = ws / ".repo" / "manifests.git"
        m_git.mkdir(parents=True, exist_ok=True)
        (m_git / "config").write_text(
            '[branch "default"]\n\tmerge = refs/heads/studio-main\n',
            encoding="utf-8",
        )
        proj.update_ref("refs/remotes/m/studio-main", pinned_oid)
        res_m = resolve_repo_upload_ranges(
            parse_repo_argv(["upload", "tools/pinned"]), ws)
        self.assertEqual(res_m[0].resolution_tier, "manifest_m_ref")
        self.assertEqual(res_m[0].base_sha, pinned_oid)

    def test_project_list_only_fallback_self_remote_and_bad_merge_ref(
        self,) -> None:
        ws = self.base / "ws_list_only"
        (ws / ".repo").mkdir(parents=True)
        p_ok, base_ok = _init_project(ws / "ok_proj", branch="main")
        tip_ok = p_ok.commit_file("f.py", "f\n", "feat: Tracked")
        (ws / ".repo" / "project.list").write_text("ok_proj\n",
                                                   encoding="utf-8")
        ok = resolve_repo_upload_ranges(
            parse_repo_argv(["upload", "--cbr", "ok_proj"]), ws)
        self.assertEqual(len(ok), 1)
        self.assertEqual(ok[0].base_sha, base_ok)
        self.assertEqual(ok[0].tip_sha, tip_ok)

        # `-D main` in a `project.list`-only repo must NOT be shadowed by
        # `branch.main.pushRemote` or `remote.pushDefault`.
        p_ok.git.run_git(
            ["remote", "add", "mirror", "https://mirror.example/ok_proj"],
            cwd=p_ok.path,
            check=True,
        )
        p_ok.update_ref("refs/remotes/mirror/main", tip_ok)
        p_ok.set_config("branch.main.pushRemote", "mirror")
        p_ok.set_config("remote.pushDefault", "mirror")
        res_dest = resolve_repo_upload_ranges(
            parse_repo_argv(["upload", "--cbr", "-D", "main", "ok_proj"]), ws)
        self.assertEqual(len(res_dest), 1)
        self.assertEqual(res_dest[0].remote_name, "goog")
        self.assertEqual(res_dest[0].base_sha, base_ok)
        self.assertEqual(res_dest[0].tip_sha, tip_ok)

        # Local self-remote `.` must be rejected with ERR_UPLOAD_SELF_REMOTE.
        p_ok.set_config("branch.main.remote", ".")
        with self.assertRaises(UploadRangeResolutionError) as c_self:
            resolve_repo_upload_ranges(
                parse_repo_argv(["upload", "--cbr", "ok_proj"]), ws)
        self.assertEqual(c_self.exception.error_code, ERR_UPLOAD_SELF_REMOTE)

        # Non-`refs/heads/` merge ref fails closed with offending value & remediation.
        p_ok.set_config("branch.main.remote", "goog")
        p_ok.set_config("branch.main.merge", "refs/tags/v1")
        with self.assertRaises(UploadRangeResolutionError) as c_mref:
            resolve_repo_upload_ranges(
                parse_repo_argv(["upload", "--cbr", "ok_proj"]), ws)
        self.assertEqual(c_mref.exception.error_code,
                         ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED)
        self.assertIn("got 'refs/tags/v1'", str(c_mref.exception))
        self.assertEqual(
            c_mref.exception.remediation,
            "Set 'branch.<name>.merge' to 'refs/heads/<branch>' or pass "
            "'-D <dest-branch>'.",
        )

        # Whitespace-only `branch.main.remote = "   "` must fail closed rather
        # than falling back to decoy `mirror` via `pushRemote`/`pushDefault`.
        p_ok.set_config("branch.main.merge", "refs/heads/main")
        p_ok.set_config("branch.main.remote", "   ")
        with self.assertRaises(UploadRangeResolutionError) as c_ws_br:
            resolve_repo_upload_ranges(
                parse_repo_argv(["upload", "--cbr", "ok_proj"]), ws)
        self.assertEqual(c_ws_br.exception.error_code,
                         ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED)

        # Unset tracking branch fails closed (even when `remote.pushDefault` exists!).
        p_ok.git.run_git(
            ["config", "--unset", "branch.main.remote"],
            cwd=p_ok.path,
            check=True,
        )
        with self.assertRaises(UploadRangeResolutionError) as c_no_trk:
            resolve_repo_upload_ranges(
                parse_repo_argv(["upload", "--cbr", "ok_proj"]), ws)
        self.assertEqual(c_no_trk.exception.error_code,
                         ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED)
        with self.assertRaises(UploadRangeResolutionError) as c_dest:
            resolve_repo_upload_ranges(
                parse_repo_argv(["upload", "--cbr", "-D", "main", "ok_proj"]),
                ws,
            )
        self.assertEqual(c_dest.exception.error_code,
                         ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED)

    def test_divergent_branch_remote_merge_and_corrupt_manifest_fallback(
        self,) -> None:
        ws, repo_a, _, base_a, _ = self._make_workspace()
        tip_a = repo_a.commit_file("rel.py", "r\n", "feat: Release fix")

        # Divergent `bcfg.merge` tracks `release-branch` behind `tip_a`, while
        # manifest revision `studio-main` is already at `tip_a`. Must honor
        # `release-branch` and return the ahead range instead of `()`.
        repo_a.update_ref("refs/remotes/goog/studio-main", tip_a)
        repo_a.update_ref("refs/remotes/goog/release-branch", base_a)
        repo_a.set_config("branch.studio-main.merge",
                          "refs/heads/release-branch")
        r_div = resolve_repo_upload_ranges(
            parse_repo_argv(["upload", "--cbr", "tools/alpha"]), ws)
        self.assertEqual(len(r_div), 1)
        self.assertEqual(r_div[0].target_branch, "release-branch")
        self.assertEqual(r_div[0].target_ref, "refs/for/release-branch")
        self.assertEqual(r_div[0].base_sha, base_a)
        self.assertEqual(r_div[0].tip_sha, tip_a)

        # Divergent `bcfg.remote` with self-url `.`, `mirror = true`,
        # `receivepack = /tmp/evil`, or clean external remote all fail closed.
        repo_a.set_config("branch.studio-main.merge", "refs/heads/studio-main")
        repo_a.set_config("remote.evil_self.url", ".")
        repo_a.set_config("branch.studio-main.remote", "evil_self")
        with self.assertRaises(UploadRangeResolutionError) as c_es:
            resolve_repo_upload_ranges(
                parse_repo_argv(["upload", "--cbr", "tools/alpha"]), ws)
        self.assertEqual(c_es.exception.error_code, ERR_UPLOAD_SELF_REMOTE)

        repo_a.set_config("remote.evil_mir.url", "https://example.com/p")
        repo_a.set_config("remote.evil_mir.mirror", "true")
        repo_a.set_config("branch.studio-main.remote", "evil_mir")
        with self.assertRaises(UploadRangeResolutionError) as c_em:
            resolve_repo_upload_ranges(
                parse_repo_argv(["upload", "--cbr", "tools/alpha"]), ws)
        self.assertEqual(c_em.exception.error_code,
                         ERR_UPLOAD_PROHIBITED_PUSH_MODE)

        repo_a.set_config("remote.evil_rp.url", "https://example.com/p")
        repo_a.set_config("remote.evil_rp.receivepack", "/tmp/evil")
        repo_a.set_config("branch.studio-main.remote", "evil_rp")
        with self.assertRaises(UploadRangeResolutionError) as c_erp:
            resolve_repo_upload_ranges(
                parse_repo_argv(["upload", "--cbr", "tools/alpha"]), ws)
        self.assertEqual(c_erp.exception.error_code,
                         ERR_UPLOAD_PROHIBITED_PUSH_MODE)

        repo_a.set_config("remote.other_ext.url", "https://example.com/other")
        repo_a.set_config("branch.studio-main.remote", "other_ext")
        with self.assertRaises(UploadRangeResolutionError) as c_oe:
            resolve_repo_upload_ranges(
                parse_repo_argv(["upload", "--cbr", "tools/alpha"]), ws)
        self.assertEqual(c_oe.exception.error_code,
                         ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED)

        # Standalone linked worktree whose `commondir` sits inside a corrupt
        # `.repo/projects/` tree wraps `RepoManifestError` cleanly when Tier A misses.
        bad_ws = self.base / "corrupt_ws"
        proj_git = bad_ws / ".repo" / "projects" / "tools" / "broken.git"
        proj_git.parent.mkdir(parents=True)
        (bad_ws / ".repo" / "manifest.xml").write_text("<manifest><broken",
                                                       encoding="utf-8")
        seed = TempGitRepo(self.base / "seed_corrupt", ref_format="files").init(
            initial_commit_msg="base", initial_branch="main")
        seed.git.run_git(
            ["remote", "add", "goog", "https://example.com/p/broken"],
            cwd=seed.path,
            check=True,
        )
        seed.set_config("branch.main.remote", "goog")
        seed.set_config("branch.main.merge", "refs/heads/main")
        (seed.path / ".git").rename(proj_git)
        (seed.path / ".git").write_text(f"gitdir: {proj_git}\n",
                                        encoding="utf-8")
        standalone_wt = seed.add_worktree(self.base / "standalone_wt",
                                          branch="wt-br")
        wt_repo = TempGitRepo(standalone_wt)
        wt_repo.set_config("branch.wt-br.remote", "goog")
        wt_repo.set_config("branch.wt-br.merge", "refs/heads/main")
        wt_repo.commit_file("x.py", "1\n", "feat: WT change")
        with self.assertRaises(UploadRangeResolutionError) as c_mf:
            resolve_repo_upload_ranges(
                parse_repo_argv(["upload", "--cbr",
                                 str(standalone_wt)]),
                self.base,
            )
        self.assertEqual(c_mf.exception.error_code,
                         ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED)

    def test_review_config_audit_and_branch_topic_hashtag_smuggling(
        self,) -> None:
        ws, repo_a, _, _, _ = self._make_workspace()
        repo_a.commit_file("a.py", "1\n", "feat: Pending")
        rev_sec = "review.https://android-review.googlesource.com/"

        # Disallowed `[review]` controls fail closed under both default and
        # mutation-capable `ActorPolicy` (pinning the explicit `,`/`%` guard).
        for policy_label, policy in (("default", None), ("auto_mutate", _AUTO_MUTATE)):
            cases = (
                ("uploadlabels", "Code-Review+2,Autosubmit+1"),
                ("uploadnotify", "ALL"),
                ("uploadnotify", "NONE,submit"),
                ("uploadnotify", "OWNER%submit"),
                ("uploadhashtags", "ok%submit"),
                ("autoreviewer", "alice@example.com%submit"),
                ("autocopy", "bob@example.com%submit"),
            ) if policy is None else (
                ("uploadnotify", "OWNER,submit"),
                ("uploadnotify", "NONE,submit"),
                ("uploadnotify", "OWNER%submit"),
                ("uploadhashtags", "ok%submit"),
                ("autoreviewer", "alice@example.com%submit"),
                ("autocopy", "bob@example.com%submit"),
            )
            for key, val in cases:
                with self.subTest(policy=policy_label, review_key=key, review_val=val):
                    repo_a.set_config(f"{rev_sec}.{key}", val)
                    try:
                        with self.assertRaises(UploadRangeResolutionError) as c_rv:
                            resolve_repo_upload_ranges(
                                parse_repo_argv(["upload", "--cbr", "tools/alpha"]),
                                ws,
                                actor_policy=policy,
                            )
                        self.assertEqual(c_rv.exception.error_code,
                                         ERR_UPLOAD_DISALLOWED_PUSH_OPTION)
                    finally:
                        repo_a.git.run_git(
                            ["config", "--unset-all", f"{rev_sec}.{key}"],
                            cwd=repo_a.path,
                            check=True,
                        )

        # `--no-emails` overrides `uploadnotify = ALL`.
        repo_a.set_config(f"{rev_sec}.uploadnotify", "ALL")
        r_ne = resolve_repo_upload_ranges(
            parse_repo_argv(["upload", "--cbr", "--no-emails", "tools/alpha"]),
            ws,
            actor_policy=None,
        )
        self.assertEqual(len(r_ne), 1)
        self.assertIn("notify=NONE", r_ne[0].push_options)
        repo_a.git.run_git(
            ["config", "--unset-all", f"{rev_sec}.uploadnotify"],
            cwd=repo_a.path,
            check=True,
        )

        # Safe `[review]` options are audited and recorded in `push_options`.
        repo_a.set_config(f"{rev_sec}.uploadhashtags", "ok,tag2")
        repo_a.set_config(f"{rev_sec}.uploadlabels", "Presubmit-Ready+1")
        repo_a.set_config(f"{rev_sec}.uploadnotify", "OWNER")
        repo_a.set_config(f"{rev_sec}.autoreviewer", "alice@example.com")
        repo_a.set_config(f"{rev_sec}.autocopy", "bob@example.com")
        r_safe = resolve_repo_upload_ranges(
            parse_repo_argv(["upload", "--cbr", "-t", "--htb", "tools/alpha"]),
            ws,
            actor_policy=None,
        )
        self.assertEqual(len(r_safe), 1)
        for expected_opt in (
                "hashtag=ok",
                "hashtag=tag2",
                "label=Presubmit-Ready+1",
                "notify=OWNER",
                "r=alice@example.com",
                "cc=bob@example.com",
                "topic=studio-main",
                "hashtag=studio-main",
        ):
            self.assertIn(expected_opt, r_safe[0].push_options)

        # Branch containing `,` or `%` fails closed under `-t`, `--htb`, or
        # `review.<url>.uploadtopic = true`.
        for evil_br in ("fix,submit", "fix%submit"):
            repo_a.create_branch(evil_br, checkout=True)
            repo_a.commit_file("smug.py", f"{evil_br}\n", "feat: Smuggle")
            for mode_argv, use_cfg_topic in (
                (["upload", "--cbr", "-t", "tools/alpha"], False),
                (["upload", "--cbr", "--htb", "tools/alpha"], False),
                (["upload", "--cbr", "tools/alpha"], True),
            ):
                with self.subTest(evil_br=evil_br,
                                  argv=mode_argv,
                                  cfg_topic=use_cfg_topic):
                    if use_cfg_topic:
                        repo_a.set_config(f"{rev_sec}.uploadtopic", "true")
                    try:
                        with self.assertRaises(
                                UploadRangeResolutionError) as c_sm:
                            resolve_repo_upload_ranges(
                                parse_repo_argv(mode_argv),
                                ws,
                                actor_policy=None,
                            )
                        self.assertEqual(c_sm.exception.error_code,
                                         ERR_UPLOAD_DISALLOWED_PUSH_OPTION)
                    finally:
                        if use_cfg_topic:
                            repo_a.git.run_git(
                                [
                                    "config",
                                    "--unset-all",
                                    f"{rev_sec}.uploadtopic",
                                ],
                                cwd=repo_a.path,
                                check=True,
                            )


if __name__ == "__main__":
    unittest.main()
