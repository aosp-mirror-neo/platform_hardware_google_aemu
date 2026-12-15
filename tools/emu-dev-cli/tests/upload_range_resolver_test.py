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
"""Unit tests covering `commands.harness.upload_range_resolver`."""

from __future__ import annotations

from dataclasses import replace
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from commands.harness.constants import (
    ERR_UPLOAD_DISALLOWED_PUSH_OPTION,
    ERR_UPLOAD_INVALID_GIT_DIR,
    ERR_UPLOAD_INVALID_REFSPEC,
    ERR_UPLOAD_PROHIBITED_PLUMBING,
    ERR_UPLOAD_PROHIBITED_PUSH_MODE,
    ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED,
    ERR_UPLOAD_SELF_REMOTE,
    ERR_UPLOAD_UNKNOWN_REPO_FLAG,
    ERR_UPLOAD_UNSAFE_CONFIG,
    ERR_UPLOAD_UNSUPPORTED_SUBCOMMAND,
)
from commands.harness.upload_range_resolver import (
    UploadRangeResolutionError,
    extract_extra_instead_of_rules,
    is_only_implicit_zero_refspec,
    resolve_git_push_ranges,
    resolve_upload_commit_ranges,
)
from commands.harness.upload_segment_checks import (
    git_segment_abs_repo_flags,
    validate_upload_segment,
)
from commands.harness.upload_sibling_policy import UploadSegmentKind
from core.actor_policy import ActorKind, ActorPolicy, StateGateMode
from core.git_argv import parse_git_argv, parse_repo_argv
from core.shell_segments import iter_normalized_shell_segments
from lib.git_push_refspecs import ExpandedPushRefspec
from lib.git_remote_resolver import ResolvedRemote
from lib.repo_manifest_xml import RepoManifestError
from testlib.git_repo import TempGitRepo

_HUMAN = ActorPolicy.for_testing(
    actor_kind=ActorKind.HUMAN,
    can_mutate_remote=False,
    state_gate_mode=StateGateMode.ADVISORY,
)
_AUTO = ActorPolicy.for_testing(
    actor_kind=ActorKind.AUTONOMOUS_AGENT,
    can_mutate_remote=True,
    state_gate_mode=StateGateMode.ENFORCE,
)


class UploadRangeResolverTest(unittest.TestCase):
    """Covers `git push` 0-refspec/multi-refspec & unified facade resolution."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self._repo_obj = TempGitRepo(self.base / "repo_täst_中文_🚀",
                                     ref_format="files").init(
                                         initial_commit_msg="base",
                                         initial_branch="main")
        self.repo = self._repo_obj.path
        self.c_base = self._repo_obj.head_sha()
        self._git(self.repo, "remote", "add", "goog",
                  "sso://googleplex-android/platform/test")
        self._repo_obj.update_ref("refs/remotes/goog/main", self.c_base)
        self._repo_obj.update_ref("refs/remotes/goog/studio-main", self.c_base)
        self._repo_obj.set_config("branch.main.remote", "goog")
        self._repo_obj.set_config("branch.main.merge", "refs/heads/main")
        self.c1 = self._repo_obj.commit_file("one.py", "one\n",
                                             "feat: First change")
        self.c2 = self._repo_obj.commit_file("two.py", "two\n",
                                             "feat: Second change")

    def _git(self, cwd: Path, *args: str) -> str:
        return self._repo_obj.git.run_git(list(args), cwd=cwd,
                                          check=True).stdout.strip()

    def _clone_bare(self, dest: Path, url: str) -> None:
        self._repo_obj.git.run_git(
            ["clone", "--bare", str(self.repo),
             str(dest)],
            cwd=self.base,
            check=True,
        )
        self._git(self.base, "--git-dir", str(dest), "remote", "add", "goog",
                  url)
        self._git(self.base, "--git-dir", str(dest), "update-ref",
                  "refs/remotes/goog/main", self.c_base)

    def test_extract_extra_instead_of_rules_and_is_only_implicit_zero(
        self,) -> None:
        pg = parse_git_argv([
            "-c",
            "url.rpc://googleplex-android/.insteadOf=sso://googleplex-android/",
            "-c",
            "user.name=Dev",
            "push",
            "goog",
        ])
        rules = extract_extra_instead_of_rules(pg)
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0].base, "rpc://googleplex-android/")
        self.assertEqual(rules[0].instead_of_prefix,
                         "sso://googleplex-android/")
        self.assertTrue(is_only_implicit_zero_refspec(pg))

        pg_empty = replace(
            pg,
            config_entries=(
                ("badkey", "v"),
                ("a.b", ""),
                ("url.x.insteadOf", None),
            ),
        )
        self.assertEqual(extract_extra_instead_of_rules(pg_empty), ())

        self.assertFalse(
            is_only_implicit_zero_refspec(
                parse_git_argv(["push", "--all", "goog"])))
        self.assertFalse(
            is_only_implicit_zero_refspec(
                parse_git_argv(
                    ["push", "--recurse-submodules=on-demand", "goog"])))

    def test_preconditions_plumbing_unsafe_config_modes_help_and_options(
        self,) -> None:
        for cmd in ("send-pack", "http-push", "receive-pack", "daemon"):
            pg = parse_git_argv([cmd, "goog"])
            with self.assertRaises(UploadRangeResolutionError) as ctx:
                resolve_git_push_ranges(pg, self.repo)
            self.assertEqual(ctx.exception.error_code,
                             ERR_UPLOAD_PROHIBITED_PLUMBING)

        for unsafe in (
            [
                "-c", "http.extraheader=X:1", "push", "goog",
                "HEAD:refs/for/main"
            ],
            ["push", "--receive-pack=evil", "goog", "HEAD:refs/for/main"],
            ["push", "--exec=evil", "goog", "HEAD:refs/for/main"],
        ):
            with self.assertRaises(UploadRangeResolutionError) as ctx:
                resolve_git_push_ranges(parse_git_argv(unsafe), self.repo)
            self.assertEqual(ctx.exception.error_code, ERR_UPLOAD_UNSAFE_CONFIG)

        with self.assertRaises(UploadRangeResolutionError) as c_sub:
            resolve_git_push_ranges(parse_git_argv(["status"]), self.repo)
        self.assertEqual(c_sub.exception.error_code,
                         ERR_UPLOAD_UNSUPPORTED_SUBCOMMAND)

        self.assertEqual(
            resolve_git_push_ranges(parse_git_argv(["push", "--help"]),
                                    self.repo),
            (),
        )

        for mode_argv in (
            ["push", "--all", "goog"],
            ["push", "--branches", "goog"],
            ["push", "--mirror", "goog"],
            ["push", "--tags", "goog"],
            ["push", "--delete", "goog", "main"],
            ["push", "-d", "goog", "main"],
            [
                "push", "--recurse-submodules=on-demand", "goog",
                "HEAD:refs/for/main"
            ],
            [
                "push", "--recurse-submodules", "only", "goog",
                "HEAD:refs/for/main"
            ],
            ["push", "goog", ":refs/heads/main"],
            ["push", "goog", "^HEAD:refs/for/main"],
            ["push", "goog", "main"],
            ["push", "goog", "HEAD:refs/heads/main"],
        ):
            with self.subTest(mode_argv=mode_argv):
                with self.assertRaises(UploadRangeResolutionError) as cm:
                    resolve_git_push_ranges(parse_git_argv(mode_argv),
                                            self.repo)
                self.assertEqual(cm.exception.error_code,
                                 ERR_UPLOAD_PROHIBITED_PUSH_MODE)

        # Synthetic prohibited refspec with `has_prohibited_push_mode=False` still fails closed.
        ok_pg = parse_git_argv(["push", "goog", "HEAD:refs/for/main"])
        bad_spec = replace(ok_pg,
                           refspecs=(replace(ok_pg.refspecs[0],
                                             is_negative=True),))
        with self.assertRaises(UploadRangeResolutionError) as c_rs:
            resolve_git_push_ranges(bad_spec, self.repo)
        self.assertEqual(c_rs.exception.error_code, ERR_UPLOAD_INVALID_REFSPEC)

        empty_rs = replace(ok_pg, refspecs=())
        with self.assertRaises(UploadRangeResolutionError) as c_emp:
            resolve_git_push_ranges(empty_rs, self.repo)
        self.assertEqual(c_emp.exception.error_code, ERR_UPLOAD_INVALID_REFSPEC)

        # Disallowed push options fail closed for BOTH explicit policy and `None`.
        for pol in (_HUMAN, None):
            with self.subTest(actor_policy=pol):
                with self.assertRaises(UploadRangeResolutionError) as c_opt:
                    resolve_git_push_ranges(
                        parse_git_argv([
                            "push", "-o", "submit", "goog", "HEAD:refs/for/main"
                        ]),
                        self.repo,
                        actor_policy=pol,
                    )
                self.assertEqual(c_opt.exception.error_code,
                                 ERR_UPLOAD_DISALLOWED_PUSH_OPTION)

    def test_double_plus_and_malformed_src_rev_rejected_and_qualified_allowed(
        self,) -> None:
        # Distinct branches `topic` (clean `c1`) and `+topic` (unreviewed `c2`).
        self._repo_obj.create_branch("topic", self.c1)
        self._repo_obj.create_branch("+topic", self.c2)
        for bad_spec in (
                "++topic:refs/for/main",
                "++HEAD:refs/for/main",
                "-topic:refs/for/main",
                " HEAD:refs/for/main",
                "HEAD :refs/for/main",
        ):
            with self.subTest(bad_spec=bad_spec):
                with self.assertRaises(UploadRangeResolutionError) as ctx:
                    resolve_git_push_ranges(
                        parse_git_argv(["push", "--", "goog", bad_spec]),
                        self.repo)
                self.assertEqual(ctx.exception.error_code,
                                 ERR_UPLOAD_INVALID_REFSPEC)

        # Same `++topic` inside configured `remote.goog.push` must fail closed.
        self._git(
            self.repo,
            "config",
            "--replace-all",
            "remote.goog.push",
            "++topic:refs/for/main",
        )
        with self.assertRaises(UploadRangeResolutionError) as c_cfg:
            resolve_git_push_ranges(parse_git_argv(["push", "goog"]), self.repo)
        self.assertEqual(c_cfg.exception.error_code, ERR_UPLOAD_INVALID_REFSPEC)
        self._git(self.repo, "config", "--unset-all", "remote.goog.push")

        # Explicit qualified `+refs/heads/+topic:refs/for/main` resolves `c2`.
        res = resolve_git_push_ranges(
            parse_git_argv(["push", "goog",
                            "+refs/heads/+topic:refs/for/main"]),
            self.repo,
        )
        self.assertEqual(res[0].tip_sha, self.c2)
        self.assertTrue(res[0].is_forced)

    def test_git_config_push_controls_and_mirror_enforcement(self) -> None:
        # `push.pushOption = submit` in `.git/config` blocks both HUMAN and AUTO.
        self._repo_obj.set_config("push.pushOption", "submit")
        for pol in (_HUMAN, _AUTO, None):
            with self.assertRaises(UploadRangeResolutionError) as c_opt:
                resolve_git_push_ranges(
                    parse_git_argv(["push", "goog", "HEAD:refs/for/main"]),
                    self.repo,
                    actor_policy=pol,
                )
            self.assertEqual(c_opt.exception.error_code,
                             ERR_UPLOAD_DISALLOWED_PUSH_OPTION)

        # Empty reset clears `submit`, retaining only subsequent `wip` in range.
        self._repo_obj.set_config("push.pushOption", "", add=True)
        self._repo_obj.set_config("push.pushOption", "wip", add=True)
        ok_reset = resolve_git_push_ranges(
            parse_git_argv(["push", "goog", "HEAD:refs/for/main"]),
            self.repo,
            actor_policy=_HUMAN,
        )
        self.assertIn("wip", ok_reset[0].push_options)
        self._git(self.repo, "config", "--unset-all", "push.pushOption")

        # `push.followTags = true` rejected.
        self._repo_obj.set_config("push.followTags", "true")
        with self.assertRaises(UploadRangeResolutionError) as c_ft:
            resolve_git_push_ranges(
                parse_git_argv(["push", "goog", "HEAD:refs/for/main"]),
                self.repo,
            )
        self.assertEqual(c_ft.exception.error_code,
                         ERR_UPLOAD_PROHIBITED_PUSH_MODE)
        self._git(self.repo, "config", "--unset", "push.followTags")

        # `push.recurseSubmodules = on-demand` / `only` rejected; `check` allowed.
        for bad_sub in ("on-demand", "only"):
            self._repo_obj.set_config("push.recurseSubmodules", bad_sub)
            with self.assertRaises(UploadRangeResolutionError) as c_sub:
                resolve_git_push_ranges(
                    parse_git_argv(["push", "goog", "HEAD:refs/for/main"]),
                    self.repo,
                )
            self.assertEqual(c_sub.exception.error_code,
                             ERR_UPLOAD_PROHIBITED_PUSH_MODE)
        self._repo_obj.set_config("push.recurseSubmodules", "check")
        self.assertEqual(
            resolve_git_push_ranges(
                parse_git_argv(["push", "goog", "HEAD:refs/for/main"]),
                self.repo,
            )[0].tip_sha,
            self.c2,
        )
        self._git(self.repo, "config", "--unset", "push.recurseSubmodules")

        # `remote.goog.mirror = true` blocked for named remote, URL, & 0-refspec.
        self._repo_obj.set_config("remote.goog.mirror", "true")
        with self.assertRaises(UploadRangeResolutionError) as c_mir:
            resolve_git_push_ranges(
                parse_git_argv(["push", "goog", "HEAD:refs/for/main"]),
                self.repo,
            )
        self.assertEqual(c_mir.exception.error_code,
                         ERR_UPLOAD_PROHIBITED_PUSH_MODE)
        with self.assertRaises(UploadRangeResolutionError) as c_mir_url:
            resolve_git_push_ranges(
                parse_git_argv([
                    "-c",
                    "url.rpc://googleplex-android/.insteadOf=sso://googleplex-android/",
                    "push",
                    "rpc://googleplex-android/platform/test",
                    "HEAD:refs/for/main",
                ]),
                self.repo,
            )
        self.assertEqual(c_mir_url.exception.error_code,
                         ERR_UPLOAD_PROHIBITED_PUSH_MODE)
        self._repo_obj.set_config("remote.goog.push", "HEAD:refs/for/main")
        with self.assertRaises(UploadRangeResolutionError) as c_mir_zero:
            resolve_git_push_ranges(parse_git_argv(["push", "goog"]), self.repo)
        self.assertEqual(c_mir_zero.exception.error_code,
                         ERR_UPLOAD_PROHIBITED_PUSH_MODE)

    def test_explicit_multi_refspec_force_detached_untracked_and_instead_of(
        self,) -> None:
        self._repo_obj.create_branch("täst_中文_🚀", self.c1)
        pg = parse_git_argv([
            "push",
            "--no-verify",
            "--dry-run",
            "--recurse-submodules=check",
            "-o",
            "wip",
            "goog",
            "+HEAD~1:refs/for/refs/heads/main%topic=multi_täst",
            "täst_中文_🚀:refs/for/studio-main",
            "HEAD:refs/for/main",
        ])
        ranges = resolve_git_push_ranges(pg, self.repo, actor_policy=_HUMAN)
        self.assertEqual(len(ranges), 3)
        self.assertEqual(ranges[0].base_sha, self.c_base)
        self.assertEqual(ranges[0].tip_sha, self.c1)
        self.assertTrue(ranges[0].is_forced)
        self.assertTrue(ranges[0].is_dry_run)
        self.assertTrue(ranges[0].bypasses_hooks)
        self.assertEqual(ranges[0].ahead_count, 1)
        self.assertEqual(ranges[0].target_branch, "main")
        self.assertEqual(ranges[0].push_options, ("wip", "topic=multi_täst"))
        self.assertEqual(ranges[1].tip_sha, self.c1)
        self.assertEqual(ranges[1].target_branch, "studio-main")
        self.assertEqual(ranges[2].tip_sha, self.c2)
        self.assertEqual(ranges[2].ahead_count, 2)

        self._repo_obj.detach_head(self.c2)
        det = resolve_git_push_ranges(
            parse_git_argv(["push", "goog", "HEAD:refs/for/main"]),
            self.repo,
            actor_policy=_HUMAN,
        )
        self.assertEqual(det[0].tip_sha, self.c2)
        self.assertEqual(det[0].base_sha, self.c_base)
        self._git(self.repo, "checkout", "main")

        url_pg = parse_git_argv([
            "-c",
            "url.rpc://googleplex-android/.insteadOf=sso://googleplex-android/",
            "push",
            "rpc://googleplex-android/platform/test",
            "HEAD:refs/for/main",
        ])
        url_r = resolve_git_push_ranges(url_pg, self.repo, actor_policy=_HUMAN)
        self.assertEqual(url_r[0].remote_name, "goog")
        self.assertEqual(url_r[0].tip_sha, self.c2)

    def test_zero_refspec_remote_push_config_repo_override_and_rejections(
        self,) -> None:
        for pd in ("simple", "current", "upstream", "matching", "nothing"):
            self._repo_obj.set_config("push.default", pd)
            with self.subTest(push_default=pd):
                with self.assertRaises(UploadRangeResolutionError):
                    resolve_git_push_ranges(
                        parse_git_argv(["push", "goog"]),
                        self.repo,
                        actor_policy=_HUMAN,
                    )
        self._git(self.repo, "config", "--unset", "push.default")

        self._repo_obj.set_config("remote.goog.push",
                                  "HEAD~1:refs/for/refs/heads/main%wip",
                                  add=True)
        self._repo_obj.set_config("remote.goog.push",
                                  "HEAD:refs/for/studio-main",
                                  add=True)
        for argv in (
            ["push"],
            ["push", "goog"],
            ["push", "--repo=goog"],
            ["push", "--repo=bogus", "goog"],
        ):
            with self.subTest(argv=argv):
                res = resolve_git_push_ranges(parse_git_argv(argv),
                                              self.repo,
                                              actor_policy=_HUMAN)
                self.assertEqual(len(res), 2)
                self.assertEqual(res[0].expansion_source, "remote_push_config")
                self.assertEqual(res[0].tip_sha, self.c1)
                self.assertEqual(res[1].tip_sha, self.c2)

        # Disallowed `%submit` inside `remote.goog.push` fails closed for both HUMAN and None!
        self._git(
            self.repo,
            "config",
            "--replace-all",
            "remote.goog.push",
            "HEAD:refs/for/main%submit",
        )
        for pol in (_HUMAN, None):
            with self.assertRaises(UploadRangeResolutionError) as c_sub:
                resolve_git_push_ranges(
                    parse_git_argv(["push", "--repo=goog"]),
                    self.repo,
                    actor_policy=pol,
                )
            self.assertEqual(c_sub.exception.error_code,
                             ERR_UPLOAD_DISALLOWED_PUSH_OPTION)

        for bad_cfg in (
                "HEAD:refs/heads/main",
                ":refs/heads/main",
                "^HEAD:refs/for/main",
                ":",
                "HEAD",
                "refs/heads/*:refs/for/main",
                "HEAD:refs/for/bad..name",
        ):
            self._git(self.repo, "config", "--replace-all", "remote.goog.push",
                      bad_cfg)
            with self.subTest(bad_cfg=bad_cfg):
                with self.assertRaises(UploadRangeResolutionError):
                    resolve_git_push_ranges(
                        parse_git_argv(["push", "goog"]),
                        self.repo,
                        actor_policy=_HUMAN,
                    )

        # Synthetic empty expansion fails closed (explicit keyword ResolvedRemote).
        with mock.patch(
                "commands.harness.upload_range_resolver.expand_push_refspecs",
                return_value=(
                    ResolvedRemote(
                        name="goog",
                        raw_spec="goog",
                        raw_url="sso://x",
                        canonical_url="sso://x",
                        is_named_remote=True,
                    ),
                    (),
                ),
        ):
            with self.assertRaises(UploadRangeResolutionError) as c_empty:
                resolve_git_push_ranges(parse_git_argv(["push", "goog"]),
                                        self.repo)
            self.assertEqual(c_empty.exception.error_code,
                             ERR_UPLOAD_INVALID_REFSPEC)

        # Synthetic matching `:` expansion fails closed.
        with mock.patch(
                "commands.harness.upload_range_resolver.expand_push_refspecs",
                return_value=(
                    ResolvedRemote(
                        name="goog",
                        raw_spec="goog",
                        raw_url="sso://x",
                        canonical_url="sso://x",
                        push_refspecs=(":",),
                        is_named_remote=True,
                    ),
                    (ExpandedPushRefspec(
                        raw=":",
                        src_ref="",
                        dst_ref="",
                        is_matching=True,
                        expansion_source="push_default_matching",
                    ),),
                ),
        ):
            with self.assertRaises(UploadRangeResolutionError) as c_m:
                resolve_git_push_ranges(parse_git_argv(["push", "goog"]),
                                        self.repo)
            self.assertEqual(c_m.exception.error_code,
                             ERR_UPLOAD_PROHIBITED_PUSH_MODE)

        # Detached HEAD with vs without `remote.goog.push`.
        self._git(
            self.repo,
            "config",
            "--replace-all",
            "remote.goog.push",
            "HEAD:refs/for/main",
        )
        self._repo_obj.detach_head(self.c2)
        det = resolve_git_push_ranges(parse_git_argv(["push", "goog"]),
                                      self.repo,
                                      actor_policy=_AUTO)
        self.assertEqual(det[0].tip_sha, self.c2)
        self._git(self.repo, "config", "--unset-all", "remote.goog.push")
        with self.assertRaises(UploadRangeResolutionError):
            resolve_git_push_ranges(parse_git_argv(["push", "goog"]), self.repo)
        self._git(self.repo, "checkout", "main")

        # Self-remote rejection (`.`).
        self._repo_obj.set_config("branch.main.remote", ".")
        with self.assertRaises(UploadRangeResolutionError) as c_self:
            resolve_git_push_ranges(parse_git_argv(["push", "."]), self.repo)
        self.assertEqual(c_self.exception.error_code, ERR_UPLOAD_SELF_REMOTE)

    def test_git_dir_overrides_and_nonexistent_or_nested_dir_checks(
        self,) -> None:
        outside = self.base / "outside"
        outside.mkdir()
        r_std = resolve_git_push_ranges(
            parse_git_argv([
                f"--git-dir={self.repo / '.git'}",
                "push",
                "goog",
                "HEAD:refs/for/main",
            ]),
            outside,
        )
        self.assertEqual(r_std[0].repo_root, self.repo.resolve(strict=False))

        # Non-existent `--git-dir` (both outside and nested inside repo) fails closed.
        for bad_gd in (
                self.base / "missing_gd",
                self.repo / "nonexistent_nested_gd",
        ):
            with self.subTest(bad_gd=bad_gd):
                with self.assertRaises(UploadRangeResolutionError) as c_gd:
                    resolve_git_push_ranges(
                        parse_git_argv([
                            f"--git-dir={bad_gd}",
                            "push",
                            "goog",
                            "HEAD:refs/for/main",
                        ]),
                        self.repo,
                    )
                self.assertEqual(c_gd.exception.error_code,
                                 ERR_UPLOAD_INVALID_GIT_DIR)

        # Existing non-git subdirectory nested inside repo must NOT walk up to `.git`.
        nested_dir = self.repo / "sub_not_git"
        nested_dir.mkdir()
        with self.assertRaises(UploadRangeResolutionError) as c_sub_gd:
            resolve_git_push_ranges(
                parse_git_argv([
                    f"--git-dir={nested_dir}",
                    "push",
                    "goog",
                    "HEAD:refs/for/main",
                ]),
                self.repo,
            )
        self.assertEqual(c_sub_gd.exception.error_code,
                         ERR_UPLOAD_INVALID_GIT_DIR)

        # Non-existent `-C` target nested inside audited repo must fail closed.
        with self.assertRaises(UploadRangeResolutionError) as c_bad_c:
            resolve_git_push_ranges(
                parse_git_argv([
                    "-C",
                    str(self.repo / "does_not_exist"),
                    "push",
                    "goog",
                    "HEAD:refs/for/main",
                ]),
                self.repo,
            )
        self.assertEqual(c_bad_c.exception.error_code,
                         ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED)

        # Non-git directory without `--git-dir`.
        with self.assertRaises(UploadRangeResolutionError) as c_ng:
            resolve_git_push_ranges(
                parse_git_argv(["push", "goog", "HEAD:refs/for/main"]), outside)
        self.assertEqual(c_ng.exception.error_code,
                         ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED)

    def test_linked_worktree_intact_and_orphaned_gitdir_resolution(
        self,) -> None:
        outside = self.base / "outside"
        outside.mkdir()
        wt_dir = self._repo_obj.add_worktree(self.base / "linked_wt_täst",
                                             branch="wt-br",
                                             start_point=self.c2)
        wt_repo = TempGitRepo(wt_dir)
        wt_sha = wt_repo.commit_file("wt_only.py", "w\n", "feat: WT tip")
        wt_gd = Path((wt_dir / ".git").read_text(encoding="utf-8").split(
            "gitdir:", 1)[1].strip()).resolve()

        # Intact linked worktree resolves via bidirectional backref.
        r_wt = resolve_git_push_ranges(
            parse_git_argv(
                [f"--git-dir={wt_gd}", "push", "goog", "HEAD:refs/for/main"]),
            outside,
        )
        self.assertEqual(r_wt[0].repo_root, wt_dir.resolve(strict=False))
        self.assertEqual(r_wt[0].tip_sha, wt_sha)

        # Passing `--git-dir` pointing to a regular `.git` pointer file
        # (used by linked worktrees / submodules) resolves cleanly.
        r_gitfile = resolve_git_push_ranges(
            parse_git_argv([
                f"--git-dir={wt_dir / '.git'}",
                "push",
                "goog",
                "HEAD:refs/for/main",
            ]),
            outside,
        )
        self.assertEqual(r_gitfile[0].repo_root, wt_dir.resolve(strict=False))
        self.assertEqual(r_gitfile[0].tip_sha, wt_sha)

        # Passing an ordinary non-gitfile regular file reports an accurate error.
        bad_file = self.base / "not_a_gitfile.txt"
        bad_file.write_text("hello world\n", encoding="utf-8")
        with self.assertRaises(UploadRangeResolutionError) as c_bf:
            resolve_git_push_ranges(
                parse_git_argv([
                    f"--git-dir={bad_file}",
                    "push",
                    "goog",
                    "HEAD:refs/for/main",
                ]),
                outside,
            )
        self.assertEqual(c_bf.exception.error_code, ERR_UPLOAD_INVALID_GIT_DIR)
        self.assertIn("not a valid gitdir pointer file", str(c_bf.exception))

        # Removing checkout `.git` file (orphaned worktree): MUST audit `wt_sha`,
        # NEVER walk up and capture main repo's `self.c2`!
        (wt_dir / ".git").unlink()
        r_orphan = resolve_git_push_ranges(
            parse_git_argv(
                [f"--git-dir={wt_gd}", "push", "goog", "HEAD:refs/for/main"]),
            self.repo,
        )
        self.assertEqual(r_orphan[0].tip_sha, wt_sha)
        self.assertNotEqual(r_orphan[0].tip_sha, self.c2)
        self.assertEqual(r_orphan[0].repo_root, wt_gd)

    def test_bare_repo_and_malformed_or_forged_gitdir_backref_fallbacks(
        self,) -> None:
        outside = self.base / "outside"
        outside.mkdir()
        bare = self.base / "bare_clone.git"
        self._clone_bare(bare, "sso://googleplex-android/platform/bare")

        # Separate bare clone pushed to a distinct `c_clean` so forged backref
        # pointing to `self.repo/.git` cannot swap tips!
        clean_repo = TempGitRepo(self.base / "clean_decoy",
                                 ref_format="files").init(
                                     initial_commit_msg="clean",
                                     initial_branch="main")
        clean_base = clean_repo.head_sha()
        self._git(clean_repo.path, "remote", "add", "goog",
                  "sso://example/clean")
        clean_repo.update_ref("refs/remotes/goog/main", clean_base)

        r_bare_cwd = resolve_git_push_ranges(
            parse_git_argv(["push", "goog", "HEAD:refs/for/main"]), bare)
        self.assertEqual(r_bare_cwd[0].repo_root, bare.resolve(strict=False))

        for bad_bytes in (
                b"bad\x00path",
                b"\xff\xfe",
            (str(self.base / "not_a_dot_git")).encode("utf-8"),
            (str(clean_repo.path / ".git") + "\n").encode("utf-8"),
                b"~/clean_decoy/.git\n",
                b"line1\nline2\n",
        ):
            with self.subTest(bad_bytes=bad_bytes):
                (bare / "gitdir").write_bytes(bad_bytes)
                res = resolve_git_push_ranges(
                    parse_git_argv([
                        f"--git-dir={bare}", "push", "goog",
                        "HEAD:refs/for/main"
                    ]),
                    outside,
                )
                self.assertEqual(res[0].repo_root, bare.resolve(strict=False))
                self.assertEqual(res[0].tip_sha, self.c2)

        # Forged `.git` file pointing elsewhere must fail the bidirectional check.
        decoy_wt = self.base / "decoy_wt"
        decoy_wt.mkdir()
        (decoy_wt / ".git").write_text(f"gitdir: {clean_repo.path / '.git'}\n",
                                       encoding="utf-8")
        (bare / "gitdir").write_text(str(decoy_wt / ".git"), encoding="utf-8")
        res_forged = resolve_git_push_ranges(
            parse_git_argv(
                [f"--git-dir={bare}", "push", "goog", "HEAD:refs/for/main"]),
            outside,
        )
        self.assertEqual(res_forged[0].repo_root, bare.resolve(strict=False))
        self.assertEqual(res_forged[0].tip_sha, self.c2)

        # OSError reading `<gitdir>/gitdir` falls back cleanly through public API.
        bad_backref = bare / "gitdir"
        orig_read_text = Path.read_text

        def _deny_backref_read(self_path: Path, *args: object,
                               **kwargs: object) -> str:
            if self_path == bad_backref:
                raise OSError("denied")
            return orig_read_text(self_path, *args,
                                  **kwargs)  # type: ignore[arg-type]

        with mock.patch.object(Path,
                               "read_text",
                               autospec=True,
                               side_effect=_deny_backref_read):
            r_err = resolve_git_push_ranges(
                parse_git_argv(
                    [f"--git-dir={bare}", "push", "goog",
                     "HEAD:refs/for/main"]),
                outside,
            )
            self.assertEqual(r_err[0].repo_root, bare.resolve(strict=False))
        bad_backref.unlink()

    def test_repo_projects_commondir_requires_dot_git_and_supports_symlinks(
        self,) -> None:
        outside = self.base / "outside"
        outside.mkdir()
        ws_c = self.base / "ws_commondir"
        proj_wt = ws_c / "tools" / "demo"
        proj_git = ws_c / ".repo" / "projects" / "tools" / "demo.git"
        (ws_c / ".repo").mkdir(parents=True)
        proj_wt.mkdir(parents=True)
        self._clone_bare(proj_git, "sso://googleplex-android/platform/demo")

        # Without `tools/demo/.git`, bare `.repo/projects/*.git` stays `proj_git`.
        r_no_dot = resolve_git_push_ranges(
            parse_git_argv(
                [f"--git-dir={proj_git}", "push", "goog",
                 "HEAD:refs/for/main"]),
            outside,
        )
        self.assertEqual(r_no_dot[0].repo_root, proj_git.resolve(strict=False))

        # With `tools/demo/.git` present, resolves working-tree `proj_wt`.
        (proj_wt / ".git").write_text(f"gitdir: {proj_git}\n", encoding="utf-8")
        r_with_dot = resolve_git_push_ranges(
            parse_git_argv(
                [f"--git-dir={proj_git}", "push", "goog",
                 "HEAD:refs/for/main"]),
            outside,
        )
        self.assertEqual(r_with_dot[0].repo_root, proj_wt.resolve(strict=False))

        # Separate bare clone symlinking only `config` into `.repo/projects/`
        # (with distinct `objects/`) MUST stay `sym_gd`, never redirect to
        # `proj_wt` where commits unique to `sym_gd` do not exist.
        sym_gd = self.base / "sym_clone.git"
        self._clone_bare(sym_gd, "sso://googleplex-android/platform/demo")
        (sym_gd / "config").unlink()
        os.symlink(proj_git / "config", sym_gd / "config")
        r_sym = resolve_git_push_ranges(
            parse_git_argv(
                [f"--git-dir={sym_gd}", "push", "goog", "HEAD:refs/for/main"]),
            outside,
        )
        self.assertEqual(r_sym[0].repo_root, sym_gd.resolve(strict=False))

        # Unrelated standalone `.git` dir at `proj_wt` must NOT match `proj_git`.
        (proj_wt / ".git").unlink()
        TempGitRepo(proj_wt,
                    ref_format="files").init(initial_commit_msg="unrelated",
                                             initial_branch="main")
        r_unrel = resolve_git_push_ranges(
            parse_git_argv(
                [f"--git-dir={proj_git}", "push", "goog",
                 "HEAD:refs/for/main"]),
            outside,
        )
        self.assertEqual(r_unrel[0].repo_root, proj_git.resolve(strict=False))

        # Classic `.repo` checkout whose `.git/objects` symlinks to `proj_git/objects`
        # verifies shared object store and maps back to `proj_wt`.
        dot_git_dir = proj_wt / ".git"
        for child in (dot_git_dir / "objects").iterdir():
            if child.is_dir():
                for sub in child.iterdir():
                    sub.unlink()
                child.rmdir()
            else:
                child.unlink()
        (dot_git_dir / "objects").rmdir()
        os.symlink(proj_git / "objects", dot_git_dir / "objects")
        r_shared_obj = resolve_git_push_ranges(
            parse_git_argv(
                [f"--git-dir={proj_git}", "push", "goog",
                 "HEAD:refs/for/main"]),
            outside,
        )
        self.assertEqual(r_shared_obj[0].repo_root,
                         proj_wt.resolve(strict=False))

        # Orphaned linked worktree of `proj_git` must stay on its own `wt_gd`.
        wt_orphan = self.base / "demo_wt_orphan"
        self._git(self.base, "--git-dir", str(proj_git), "worktree", "add",
                  "-b", "wt-demo", str(wt_orphan), "main")
        wt_gd = Path((wt_orphan / ".git").read_text(encoding="utf-8").split(
            "gitdir:", 1)[1].strip()).resolve()
        (wt_orphan / ".git").unlink()
        r_orph_demo = resolve_git_push_ranges(
            parse_git_argv(
                [f"--git-dir={wt_gd}", "push", "goog", "HEAD:refs/for/main"]),
            outside,
        )
        self.assertEqual(r_orph_demo[0].repo_root, wt_gd)

    def test_unresolvable_targets_orphan_branch_and_manifest_remediation(
        self,) -> None:
        with self.assertRaises(UploadRangeResolutionError):
            resolve_git_push_ranges(
                parse_git_argv(["push", "goog", "HEAD:refs/for/nonexistent"]),
                self.repo,
            )
        with self.assertRaises(UploadRangeResolutionError):
            resolve_git_push_ranges(
                parse_git_argv(["push", "unknown_remote",
                                "HEAD:refs/for/main"]),
                self.repo,
            )
        self._git(self.repo, "checkout", "--orphan", "orphan_br")
        self._repo_obj.commit_file("o.txt", "orphan\n", "orphan")
        with self.assertRaises(UploadRangeResolutionError):
            resolve_git_push_ranges(
                parse_git_argv(["push", "goog", "HEAD:refs/for/main"]),
                self.repo,
            )
        self._git(self.repo, "checkout", "main")

        # RepoManifestError forwards remediation text cleanly.
        with mock.patch(
                "commands.harness.upload_range_resolver.resolve_remote_target_merge_base",
                side_effect=RepoManifestError("bad manifest",
                                              remediation="Fix manifest XML."),
        ):
            with self.assertRaises(UploadRangeResolutionError) as c_mf:
                resolve_git_push_ranges(
                    parse_git_argv(["push", "goog", "HEAD:refs/for/main"]),
                    self.repo,
                )
            self.assertEqual(c_mf.exception.error_code,
                             ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED)
            self.assertEqual(c_mf.exception.remediation, "Fix manifest XML.")

    def test_unified_resolve_upload_commit_ranges_facade_and_taint_gates(
        self,) -> None:
        r_pg = resolve_upload_commit_ranges(
            parse_git_argv(["push", "goog", "HEAD:refs/for/main"]), self.repo)
        self.assertEqual(r_pg[0].tip_sha, self.c2)

        r_pr = resolve_upload_commit_ranges(
            parse_repo_argv(["upload", "--cbr", "."]), self.repo)
        self.assertEqual(r_pr[0].tip_sha, self.c2)
        self.assertEqual(r_pr[0].ahead_count, 2)

        # Tainted segment fails closed by default (`allow_resolved_cwd_taint=False`).
        segs_tainted = list(
            iter_normalized_shell_segments(
                'cd "$UNKNOWN" && git push goog HEAD:refs/for/main',
                initial_cwd=str(self.repo),
            ))
        with self.assertRaises(UploadRangeResolutionError) as c_tg:
            resolve_upload_commit_ranges(segs_tainted[-1], self.repo)
        self.assertEqual(c_tg.exception.error_code,
                         ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED)

        # Windows `cd /d` segment succeeds ONLY when caller passes explicit opt-in.
        segs_win = list(
            iter_normalized_shell_segments(
                f'cd /d "{self.repo}" & git push goog HEAD:refs/for/main',
                initial_cwd=str(self.base),
            ))
        with self.assertRaises(UploadRangeResolutionError):
            resolve_upload_commit_ranges(segs_win[-1], self.repo)
        r_seg = resolve_upload_commit_ranges(segs_win[-1],
                                             self.repo,
                                             allow_resolved_cwd_taint=True)
        self.assertEqual(r_seg[0].tip_sha, self.c2)

        # Tainted `repo upload` segment also fails closed (including `--submanifest-path`).
        for rcmd in (
                'cd "$X" && repo upload .',
                f'cd "$X" && repo --submanifest-path sub upload {self.repo}',
        ):
            rsegs = list(
                iter_normalized_shell_segments(rcmd,
                                               initial_cwd=str(self.repo)))
            with self.assertRaises(UploadRangeResolutionError) as c_rt:
                resolve_upload_commit_ranges(rsegs[-1], self.repo)
            self.assertEqual(c_rt.exception.error_code,
                             ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED)

        seg_repo = list(
            iter_normalized_shell_segments("repo --no-pager upload --cbr .",
                                           initial_cwd=str(self.repo)))[0]
        r_rseg = resolve_upload_commit_ranges(seg_repo, self.repo)
        self.assertEqual(r_rseg[0].kind, "repo_upload")

        # Static help queries return empty tuple.
        seg_gh = list(iter_normalized_shell_segments("git push --help"))[0]
        self.assertEqual(resolve_upload_commit_ranges(seg_gh, self.repo), ())
        seg_rh = list(iter_normalized_shell_segments("repo upload --help"))[0]
        self.assertEqual(resolve_upload_commit_ranges(seg_rh, self.repo), ())

        # Unquoted tilde, partially-quoted attached tilde, brace, glob, and
        # case-insensitive env tilde fail closed.
        for bad_git_cmd in (
                "git push {-v,-o} --help goog HEAD:refs/for/main",
                "git push goog HEAD:refs/for/{a,b}",
                "git -C ~/evil push goog HEAD:refs/for/main",
                "git -C~/evil push goog HEAD:refs/for/main",
                'git -C /abs/repo -C~/evil"" push goog HEAD:refs/for/main',
                "git --git-dir ~/evil/.git push goog HEAD:refs/for/main",
                "git --git-dir=~/evil/.git push goog HEAD:refs/for/main",
                'git -C /abs/repo --git-dir=~/evil"/.git" push goog HEAD:refs/for/main',
                "GIT_DIR=~/evil/.git git push goog HEAD:refs/for/main",
                "git_dir=~/evil/.git git push goog HEAD:refs/for/main",
        ):
            with self.subTest(cmd=bad_git_cmd):
                seg_bad = list(
                    iter_normalized_shell_segments(bad_git_cmd,
                                                   initial_cwd=str(
                                                       self.repo)))[0]
                with self.assertRaises(UploadRangeResolutionError) as c_bg:
                    resolve_upload_commit_ranges(seg_bad, self.repo)
                self.assertEqual(c_bg.exception.error_code,
                                 ERR_UPLOAD_PROHIBITED_PUSH_MODE)

        for bad_repo_cmd in (
                "repo upload {-q,--topic} --help .",
                "repo upload {a,b}",
                "repo upload ~/evil",
                "repo --submanifest-path=~/sub upload",
                'repo --submanifest-path=~/ws/sub"" upload',
        ):
            with self.subTest(cmd=bad_repo_cmd):
                seg_bad = list(
                    iter_normalized_shell_segments(bad_repo_cmd,
                                                   initial_cwd=str(
                                                       self.repo)))[0]
                with self.assertRaises(UploadRangeResolutionError) as c_br:
                    resolve_upload_commit_ranges(seg_bad, self.repo)
                self.assertEqual(c_br.exception.error_code,
                                 ERR_UPLOAD_UNKNOWN_REPO_FLAG)

        seg_echo = list(iter_normalized_shell_segments("echo hi"))[0]
        with self.assertRaises(UploadRangeResolutionError) as c_echo:
            resolve_upload_commit_ranges(seg_echo, self.repo)
        self.assertEqual(c_echo.exception.error_code,
                         ERR_UPLOAD_UNSUPPORTED_SUBCOMMAND)

        with self.assertRaises(TypeError):
            resolve_upload_commit_ranges("bad",
                                         self.repo)  # type: ignore[arg-type]

    def test_physical_dash_c_symlink_dotdot_and_quoted_literal_tilde(
        self,) -> None:
        # Symlink `/tmp/.../link_a -> /tmp/.../real/deep/a`: sequential `-C`
        # physical `chdir()` traverses from `real/deep/a` to `real/deep/decoy`,
        # NOT lexically to `<base>/decoy`.
        real_parent = self.base / "real" / "deep"
        real_a = real_parent / "a"
        real_a.mkdir(parents=True)
        link_a = self.base / "link_a"
        os.symlink(real_a, link_a)

        decoy_lex = TempGitRepo(self.base / "decoy", ref_format="files").init(
            initial_commit_msg="base", initial_branch="main")
        lex_base = decoy_lex.head_sha()
        self._git(decoy_lex.path, "remote", "add", "goog",
                  "sso://googleplex-android/platform/decoy")
        decoy_lex.update_ref("refs/remotes/goog/main", lex_base)

        decoy_real = TempGitRepo(real_parent / "decoy",
                                 ref_format="files").init(
                                     initial_commit_msg="base",
                                     initial_branch="main")
        real_base = decoy_real.head_sha()
        self._git(decoy_real.path, "remote", "add", "goog",
                  "sso://googleplex-android/platform/decoy")
        decoy_real.update_ref("refs/remotes/goog/main", real_base)
        real_tip = decoy_real.commit_file("evil.py", "x = 1\n",
                                          "feat: Real unreviewed")

        for cmd in (
                f'git -C "{link_a}" -C ../decoy push goog HEAD:refs/for/main',
                f'git -C "{link_a}" --git-dir ../decoy/.git push goog HEAD:refs/for/main',
                f'GIT_DIR=../decoy/.git git -C "{link_a}" push goog HEAD:refs/for/main',
        ):
            with self.subTest(symlink_cmd=cmd):
                seg = list(
                    iter_normalized_shell_segments(cmd,
                                                   initial_cwd=str(
                                                       self.base)))[0]
                ranges = resolve_upload_commit_ranges(seg, self.base)
                self.assertEqual(ranges[0].repo_root,
                                 decoy_real.path.resolve(strict=False))
                self.assertEqual(ranges[0].tip_sha, real_tip)
                self.assertNotEqual(ranges[0].tip_sha, lex_base)

        # Quoted literal `'~/clean'` resolves under `sandbox/~/clean`, NOT `$HOME`.
        sandbox = self.base / "sandbox"
        tilde_repo = TempGitRepo(sandbox / "~" / "clean",
                                 ref_format="files").init(
                                     initial_commit_msg="base",
                                     initial_branch="main")
        t_base = tilde_repo.head_sha()
        self._git(tilde_repo.path, "remote", "add", "goog",
                  "sso://googleplex-android/platform/tilde")
        tilde_repo.update_ref("refs/remotes/goog/main", t_base)
        tilde_repo.set_config("branch.main.remote", "goog")
        tilde_repo.set_config("branch.main.merge", "refs/heads/main")
        t_tip = tilde_repo.commit_file("t.py", "t\n", "feat: Tilde literal")

        seg_repo_tilde = list(
            iter_normalized_shell_segments("repo upload --cbr '~/clean'",
                                           initial_cwd=str(sandbox)))[0]
        r_tilde = resolve_upload_commit_ranges(seg_repo_tilde, sandbox)
        self.assertEqual(len(r_tilde), 1)
        self.assertEqual(r_tilde[0].repo_root,
                         tilde_repo.path.resolve(strict=False))
        self.assertEqual(r_tilde[0].tip_sha, t_tip)

        # Wrapper `env -C ../decoy` after `cd "<link_a>"` fails closed rather
        # than resolving the lexically collapsed `<base>/decoy`.
        for rel_wrap_cmd in (
                f'cd "{link_a}" && env -C ../decoy git push goog HEAD:refs/for/main',
                f'cd "{link_a}" && env --chdir=../decoy git push goog HEAD:refs/for/main',
                f'cd "{link_a}" && env -C ../decoy repo upload --cbr .',
        ):
            with self.subTest(rel_wrap_cmd=rel_wrap_cmd):
                segs = list(
                    iter_normalized_shell_segments(rel_wrap_cmd,
                                                   initial_cwd=str(self.base)))
                with self.assertRaises(UploadRangeResolutionError) as c_rw:
                    resolve_upload_commit_ranges(segs[-1], self.base)
                self.assertEqual(c_rw.exception.error_code,
                                 ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED)

        # Absolute `env -C "<link_a>/../decoy"` resolves symlink physically.
        seg_abs_wrap = list(
            iter_normalized_shell_segments(
                f'env -C "{link_a}/../decoy" git push goog HEAD:refs/for/main',
                initial_cwd=str(self.base),
            ))[0]
        r_abs_wrap = resolve_upload_commit_ranges(seg_abs_wrap, self.base)
        self.assertEqual(r_abs_wrap[0].repo_root,
                         decoy_real.path.resolve(strict=False))
        self.assertEqual(r_abs_wrap[0].tip_sha, real_tip)

    def test_wrapper_expansions_security_flags_repo_cwd_case_env_and_long_paths(
        self,) -> None:
        # Wrapper-level tilde, brace, and glob tokens in `seg.tokens` fail closed.
        for bad_wrap_git in (
                "env -C ~/evil git push goog HEAD:refs/for/main",
                "env --chdir=~/evil git push goog HEAD:refs/for/main",
                "env -C~/evil git push goog HEAD:refs/for/main",
                "env -C {a,b} git push goog HEAD:refs/for/main",
                "env -C dec* git push goog HEAD:refs/for/main",
                "env -C {a,b} git push --help",
        ):
            with self.subTest(bad_wrap_git=bad_wrap_git):
                seg = list(
                    iter_normalized_shell_segments(bad_wrap_git,
                                                   initial_cwd=str(
                                                       self.repo)))[0]
                with self.assertRaises(UploadRangeResolutionError) as c_wg:
                    resolve_upload_commit_ranges(seg, self.repo)
                self.assertEqual(c_wg.exception.error_code,
                                 ERR_UPLOAD_PROHIBITED_PUSH_MODE)

        seg_wrap_repo = list(
            iter_normalized_shell_segments(
                "env -C ~/evil repo upload --cbr .",
                initial_cwd=str(self.repo),
            ))[0]
        with self.assertRaises(UploadRangeResolutionError) as c_wr:
            resolve_upload_commit_ranges(seg_wrap_repo, self.repo)
        self.assertEqual(c_wr.exception.error_code,
                         ERR_UPLOAD_UNKNOWN_REPO_FLAG)

        # Tainted env (`GIT_DIR="$EVIL"`), sudo, indirect exec, max depth fail closed.
        for bad_sec_cmd, exp_code in (
            ('GIT_DIR="$EVIL" git push goog HEAD:refs/for/main',
             ERR_UPLOAD_UNSAFE_CONFIG),
            ('GIT_DIR="$EVIL" repo upload --cbr .', ERR_UPLOAD_UNSAFE_CONFIG),
            ("sudo git push goog HEAD:refs/for/main",
             ERR_UPLOAD_PROHIBITED_PUSH_MODE),
        ):
            with self.subTest(bad_sec_cmd=bad_sec_cmd):
                seg = list(
                    iter_normalized_shell_segments(bad_sec_cmd,
                                                   initial_cwd=str(
                                                       self.repo)))[0]
                with self.assertRaises(UploadRangeResolutionError) as c_sec:
                    resolve_upload_commit_ranges(seg, self.repo)
                self.assertEqual(c_sec.exception.error_code, exp_code)

        base_seg = list(
            iter_normalized_shell_segments(
                "git push goog HEAD:refs/for/main",
                initial_cwd=str(self.repo),
            ))[0]
        for mutated in (
                replace(base_seg, exceeded_max_depth=True),
                replace(base_seg,
                        is_indirect_exec=True,
                        indirect_exec_reasons=("indirect",)),
        ):
            with self.assertRaises(UploadRangeResolutionError):
                resolve_upload_commit_ranges(mutated, self.repo)

        # `ScannedShellSegment` `repo upload` respects `cd sub_evil` `command_cwd`.
        sub_evil = TempGitRepo(self.repo / "sub_evil", ref_format="files").init(
            initial_commit_msg="base", initial_branch="main")
        sub_base = sub_evil.head_sha()
        self._git(sub_evil.path, "remote", "add", "goog",
                  "sso://googleplex-android/platform/sub_evil")
        sub_evil.update_ref("refs/remotes/goog/main", sub_base)
        sub_evil.set_config("branch.main.remote", "goog")
        sub_evil.set_config("branch.main.merge", "refs/heads/main")
        sub_tip = sub_evil.commit_file("evil.py", "e\n", "feat: Sub evil")
        segs_sub = list(
            iter_normalized_shell_segments("cd sub_evil && repo upload --cbr .",
                                           initial_cwd=str(self.repo)))
        r_sub = resolve_upload_commit_ranges(segs_sub[-1], self.repo)
        self.assertEqual(len(r_sub), 1)
        self.assertEqual(r_sub[0].repo_root,
                         sub_evil.path.resolve(strict=False))
        self.assertEqual(r_sub[0].tip_sha, sub_tip)
        self.assertNotEqual(r_sub[0].tip_sha, self.c2)

        # Non-uppercase `git_dir` / `git_work_tree` rejected fail-closed and
        # never trusted as an authoritative override on POSIX.
        for bad_case_cmd in (
                f'git_dir="{self.repo / ".git"}" git push goog HEAD:refs/for/main',
                f'git_work_tree="{self.repo}" git push goog HEAD:refs/for/main',
        ):
            with self.subTest(bad_case_cmd=bad_case_cmd):
                seg_lc = list(
                    iter_normalized_shell_segments(bad_case_cmd,
                                                   initial_cwd=str(
                                                       self.base)))[0]
                self.assertEqual(git_segment_abs_repo_flags(seg_lc),
                                 (False, False))
                with self.assertRaises(UploadRangeResolutionError) as c_lc:
                    resolve_upload_commit_ranges(seg_lc, self.base)
                self.assertEqual(c_lc.exception.error_code,
                                 ERR_UPLOAD_PROHIBITED_PUSH_MODE)

        # Oversized 5000-char `-C` and `--git-dir` paths raise
        # `UploadRangeResolutionError` (never uncaught `OSError`).
        long_seg_name = "a" * 5000
        for long_cmd, exp_code in (
            (f"git -C {long_seg_name} push goog HEAD:refs/for/main",
             ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED),
            (f"git --git-dir={long_seg_name} push goog HEAD:refs/for/main",
             ERR_UPLOAD_INVALID_GIT_DIR),
        ):
            with self.subTest(exp_code=exp_code):
                seg_long = list(
                    iter_normalized_shell_segments(long_cmd,
                                                   initial_cwd=str(
                                                       self.base)))[0]
                with self.assertRaises(UploadRangeResolutionError) as c_long:
                    resolve_upload_commit_ranges(seg_long, self.base)
                self.assertEqual(c_long.exception.error_code, exp_code)
                self.assertIsInstance(c_long.exception.__cause__, OSError)

        with self.assertRaises(UploadRangeResolutionError) as c_long_pg:
            resolve_git_push_ranges(
                parse_git_argv(
                    ["-C", long_seg_name, "push", "goog",
                     "HEAD:refs/for/main"]),
                self.base,
            )
        self.assertEqual(c_long_pg.exception.error_code,
                         ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED)

        # `validate_upload_segment` rejects unquoted braces and globs on
        # `emu-dev-cli gerrit upload`.
        for bad_emu_cmd in (
                f'emu-dev-cli gerrit upload --repo="{self.repo}" {{-o,submit}}',
                f'emu-dev-cli gerrit upload --repo="{self.repo}" {{--repo,"/evil"}}',
                "emu-dev-cli gerrit upload --repo=/tmp/evi*",
                f'env -C {{a,b}} emu-dev-cli gerrit upload --repo="{self.repo}"',
        ):
            with self.subTest(bad_emu_cmd=bad_emu_cmd):
                seg_emu = list(
                    iter_normalized_shell_segments(bad_emu_cmd,
                                                   initial_cwd=str(
                                                       self.base)))[0]
                err = validate_upload_segment(
                    seg_emu,
                    UploadSegmentKind.EMU_GERRIT_UPLOAD,
                    cwd_tainted=False,
                    actor_policy=_HUMAN,
                )
                self.assertIsNotNone(err, msg=bad_emu_cmd)

    def test_git_dir_gitfile_target_and_backref_os_errors_are_wrapped(
            self) -> None:
        """Wraps OSError from gitfile targets and backref resolution."""
        # A `gitdir:` target with a 5000-char component triggers ENAMETOOLONG
        # inside `read_gitdir_file` and must surface as a resolver error.
        gitfile = self.base / "long_gitfile"
        gitfile.write_text("gitdir: /" + "a" * 5000 + "\n", encoding="utf-8")
        pg_long = parse_git_argv(
            ["--git-dir", str(gitfile), "push", "goog", "HEAD:refs/for/main"])
        with self.assertRaises(UploadRangeResolutionError) as ctx_long:
            resolve_git_push_ranges(pg_long, self.base)
        self.assertEqual(ctx_long.exception.error_code,
                         ERR_UPLOAD_INVALID_GIT_DIR)
        self.assertIsInstance(ctx_long.exception.__cause__, OSError)

        # An unreadable `--git-dir` causes `resolve_gitdir_backref` to raise
        # `PermissionError`; it must also be wrapped instead of escaping raw.
        pg_backref = parse_git_argv([
            "--git-dir",
            str(self.repo / ".git"), "push", "goog", "HEAD:refs/for/main"
        ])
        with mock.patch(
                "commands.harness.upload_git_push_helpers.resolve_gitdir_backref",
                side_effect=PermissionError("denied"),
        ):
            with self.assertRaises(UploadRangeResolutionError) as ctx_perm:
                resolve_git_push_ranges(pg_backref, self.base)
        self.assertEqual(ctx_perm.exception.error_code,
                         ERR_UPLOAD_INVALID_GIT_DIR)
        self.assertIsInstance(ctx_perm.exception.__cause__, PermissionError)


if __name__ == "__main__":
    unittest.main()
