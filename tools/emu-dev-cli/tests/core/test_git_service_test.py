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

"""Hermetic unit tests for core.git and clients.git_service (GitService, ProdGitService, FakeGitService)."""

import os
from pathlib import Path
import tempfile
from types import MappingProxyType
import unittest
from unittest.mock import patch

from clients.git_service import (
    DEFAULT_REPO_UPLOAD_TIMEOUT_SEC,
    FakeGitService,
    GitCommitInfo,
    GitService,
    ParsedRepoInvocation,
    PrePushHook,
    ProdGitService,
    RepoUploadCall,
    enforce_repo_upload_policy,
)
from core.actor_policy import (
    ActorKind,
    ActorPolicy,
    ERROR_CODE_GIT_POLICY_DENIED,
    ERROR_CODE_POLICY_DENIED,
    ERROR_CODE_PUSH_OPTION_DENIED,
    StateGateMode,
)
from core.context import ExecutionContext
from core.errors import AuthError, ExecutionError, SubprocessError, UsageError
from core.git_argv import PushOptionPolicy
from core.git_guard_shared import (
    is_identity_email_key,
    is_role_agent_email_value,
)
from core.process import FakeProcessRunner, ProcessResult


class GitServiceTest(unittest.TestCase):
    """Tests ProdGitService over FakeProcessRunner and FakeGitService in-memory semantics."""

    def test_execution_context_resolves_fake_git_service(self) -> None:
        ctx = ExecutionContext.for_testing()
        self.assertIsInstance(ctx.git_service, GitService)
        self.assertIs(ctx.git_service, ctx.fake_git_service)

    def test_prod_git_service_delegates_to_process_runner(self) -> None:
        runner = FakeProcessRunner()
        runner.register_prefix(
            ["git", "rev-parse", "--show-toplevel"],
            ProcessResult(
                args=("git", "rev-parse", "--show-toplevel"),
                returncode=0,
                stdout="/tmp/repo_测试\n",
            ),
        )
        runner.register_prefix(
            ["git", "status", "--porcelain"],
            ProcessResult(
                args=("git", "status", "--porcelain"),
                returncode=0,
                stdout="",
            ),
        )
        git = ProdGitService(runner, default_cwd="/tmp/repo_测试")
        self.assertEqual(git.top_level(), Path("/tmp/repo_测试").resolve())
        self.assertTrue(git.is_clean())

    def test_fake_git_service_commit_lifecycle_and_ancestry(self) -> None:
        git = FakeGitService(repo_root=Path("/tmp/fake_repo"))
        self.assertTrue(git.is_git_repo())
        self.assertEqual(git.top_level(), Path("/tmp/fake_repo").resolve())

        base = git.seed_commit(
            "1111111111111111111111111111111111111111",
            "feat(core): Initial commit\n\nBug: 123\nChange-Id: I1111111111111111111111111111111111111111",
        )
        self.assertEqual(git.head_sha(), base.sha)
        self.assertEqual(git.commit_subject(), "feat(core): Initial commit")

        git.set_dirty(" M src/a.py\n?? untracked.txt\n")
        self.assertFalse(git.is_clean(untracked=True))
        self.assertFalse(git.is_clean(untracked=False))

        git.add(["src/a.py"])
        git.commit(
            "fix(core): Address issue 测试_🚀\n\nBug: 456\nChange-Id: I2222222222222222222222222222222222222222"
        )
        self.assertTrue(git.is_clean())
        head_sha = git.head_sha()
        self.assertNotEqual(head_sha, base.sha)
        self.assertEqual(git.commit_parents("HEAD"), [base.sha])
        self.assertTrue(git.is_ancestor(base.sha, head_sha))
        self.assertEqual(git.diff_names("HEAD~1", "HEAD"), ["src/a.py"])
        self.assertEqual(
            git.find_commit_by_grep("I2222222222222222222222222222222222222222"),
            head_sha,
        )

        git.set_config("push.negotiate", "false")
        self.assertEqual(git.get_config("push.negotiate"), "false")

        with self.assertRaises(SubprocessError):
            git.rev_parse("nonexistent_ref", check=True)

    def test_rebase_merge_tree_branch_and_push_gerrit(self) -> None:
        git = FakeGitService(current_branch_name="feat-branch")
        self.assertEqual(git.current_branch(), "feat-branch")
        git.current_branch_name = "HEAD"
        self.assertEqual(git.current_branch(), "")

        base = git.seed_commit("base1", "chore: Base\n")
        up = git.seed_commit(
            "up1",
            "feat: Upstream\n",
            parents=(base.sha,),
            changed_files=("src/up_测试.py",),
        )
        local = git.seed_commit(
            "loc1",
            "feat: Local\n",
            parents=(base.sha,),
            changed_files=("src/loc.py",),
        )

        self.assertEqual(git.log_oneline("base1..up1"), ["up1 feat: Upstream"])
        self.assertEqual(git.diff_names("base1", "up1"), ["src/up_测试.py"])

        # Clean merge_tree_check and rebase_onto
        merge_ok = git.merge_tree_check("up1", "loc1", merge_base="base1")
        self.assertEqual(merge_ok.returncode, 0)
        rebase_ok = git.rebase_onto("up1", "base1", "loc1")
        self.assertEqual(rebase_ok.returncode, 0)
        self.assertEqual(git.commit_parents("HEAD"), [up.sha])

        # Rebasing a commit by SHA moves HEAD only; it must not turn the SHA into a branch.
        git.rebase_onto("up1", "base1", "loc1")
        self.assertEqual(git.rev_parse("loc1"), "loc1")
        branch_tip = git.seed_commit("feat_tip", "feat: Branch tip\n", parents=(base.sha,))
        git.refs["feat-branch"] = branch_tip.sha
        git.rebase_onto("up1", "base1", "feat-branch")
        self.assertNotEqual(git.rev_parse("feat-branch"), branch_tip.sha)
        self.assertEqual(git.current_branch(), "feat-branch")

        # Conflicting merge_tree_check and rebase_onto + abort_rebase
        git.merge_tree_conflicts.add(("up1", "loc1"))
        merge_conflict = git.merge_tree_check("up1", "loc1", merge_base="base1")
        self.assertEqual(merge_conflict.returncode, 1)
        rebase_conflict = git.rebase_onto("up1", "base1", "loc1")
        self.assertEqual(rebase_conflict.returncode, 1)
        self.assertFalse(git.is_clean())
        git.abort_rebase()
        self.assertTrue(git.is_clean())

        # checkout_branch and push_gerrit
        git.checkout_branch("synced-branch", local.sha, force=True)
        self.assertEqual(git.current_branch(), "synced-branch")
        push_res = git.push_gerrit(
            "aosp",
            local.sha,
            "studio-main",
            topic="my-topic",
            notify="OWNER",
            presubmit_ready=True,
            extra_options=("wip",),
        )
        self.assertEqual(push_res.returncode, 0)
        self.assertEqual(
            git.pushed_refs[-1],
            (
                "aosp",
                "loc1:refs/for/studio-main",
                ("notify=OWNER", "nokeycheck", "topic=my-topic", "l=Presubmit-Ready+1", "wip"),
            ),
        )

    def test_prod_git_service_blocks_prohibited_plumbing_and_unsafe_configs(
        self,
    ) -> None:
        runner = FakeProcessRunner()
        auto = ActorPolicy.for_testing(actor_kind=ActorKind.GROUP_AGENT)
        git = ProdGitService(runner, default_cwd="/tmp/repo", actor_policy=auto)
        self.assertIs(git.actor_policy, auto)
        self.assertIsNone(git.pre_push_hook)

        for subcmd in ("send-pack", "http-push", "receive-pack", "daemon"):
            with self.assertRaises(ExecutionError) as cm:
                git.run_git([subcmd, "goog"])
            self.assertEqual(cm.exception.error_code, ERROR_CODE_GIT_POLICY_DENIED)

        for unsafe_args in (
            ["-c", "http.extraheader=Authorization: secret", "status"],
            ["-c", "core.sshCommand=evil", "fetch"],
            ["-c", "core.pager=less", "log"],
            ["--config-env=core.pager=PAGER_VAR", "status"],
            ["--exec-path=/tmp/evil", "status"],
            ["push", "--receive-pack=evil", "goog", "HEAD:refs/for/studio-main"],
            ["push", "--exec=evil", "goog", "HEAD:refs/for/studio-main"],
            ["push", "--dry-run", "--exec=evil", "goog", "HEAD:refs/for/studio-main"],
        ):
            with self.assertRaises(ExecutionError) as cm:
                git.run_git(unsafe_args)
            self.assertEqual(cm.exception.error_code, ERROR_CODE_GIT_POLICY_DENIED)

        with self.assertRaises(ExecutionError):
            git.run_git(["status"], env={"GIT_SSH_COMMAND": "evil"})
        with self.assertRaises(ExecutionError):
            git.run_git(["status"], env={"GIT_CONFIG_KEY_0": "push.pushoption"})

        # No subprocesses may have executed for any rejected call.
        self.assertEqual(runner.calls, [])

    def test_prod_git_service_blocks_role_email_spoof_for_restricted_actor(
        self,
    ) -> None:
        runner = FakeProcessRunner()
        human = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
        git = ProdGitService(runner, default_cwd="/tmp/repo", actor_policy=human)

        with self.assertRaises(AuthError) as cm:
            git.run_git([
                "-c", "user.email=groupagent-emu@google.com", "commit", "-m", "hi"
            ])
        self.assertEqual(cm.exception.error_code, ERROR_CODE_POLICY_DENIED)
        self.assertEqual(runner.calls, [])

        # Human email is allowed for restricted actor.
        runner.queue_response(returncode=0, stdout="")
        res = git.run_git(["-c", "user.email=alice@google.com", "status"])
        self.assertEqual(res.returncode, 0)

        # Role email is allowed for autonomous agent.
        auto_runner = FakeProcessRunner()
        auto_runner.queue_response(returncode=0, stdout="")
        auto_git = ProdGitService(
            auto_runner,
            actor_policy=ActorPolicy.for_testing(actor_kind=ActorKind.GROUP_AGENT),
        )
        res_auto = auto_git.run_git([
            "-c", "user.email=groupagent-emu@google.com", "status"
        ])
        self.assertEqual(res_auto.returncode, 0)

    def test_prod_git_service_push_option_policy_and_prohibited_modes(
        self,
    ) -> None:
        human = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
        auto = ActorPolicy.for_testing(actor_kind=ActorKind.GROUP_AGENT)
        runner = FakeProcessRunner()
        git_human = ProdGitService(runner, default_cwd="/tmp/repo", actor_policy=human)

        # Prohibited push modes & refspecs blocked regardless of actor.
        for bad_push in (
            ["push", "goog"],
            ["push", "--all", "goog", "HEAD:refs/for/studio-main"],
            ["push", "--mirror", "goog"],
            ["push", "-d", "goog", "HEAD:refs/for/studio-main"],
            ["push", "goog", ":refs/heads/studio-main"],
            ["push", "goog", "^HEAD:refs/for/studio-main"],
            ["push", "goog", "studio-main"],
            ["push", "goog", "HEAD:refs/heads/studio-main"],
        ):
            with self.assertRaises(ExecutionError):
                git_human.run_git(bad_push)
        self.assertEqual(runner.calls, [])

        # Allowed options under restricted (human) policy.
        for ok_push in (
            [
                "push", "goog", "HEAD:refs/for/studio-main",
                "-o", "wip", "-o", "private", "-o", "remove-private",
                "-o", "nokeycheck", "-o", "topic=my-topic",
                "-o", "hashtag=t1", "-o", "ht=t2",
                "-o", "r=alice@google.com", "-o", "cc=bob@google.com",
                "-o", "notify=NONE", "-o", "notify=OWNER",
                "-o", "l=Presubmit-Ready+1", "-o", "label=Presubmit-Ready+1",
            ],
            ["push", "goog", "HEAD:refs/for/studio-main%wip,topic=x,notify=OWNER"],
            ["-c", "push.pushoption=nokeycheck", "push", "goog", "HEAD:refs/for/studio-main"],
            ["push", "--help"],
        ):
            runner.queue_response(returncode=0, stdout="ok")
            self.assertEqual(git_human.run_git(ok_push).returncode, 0)

        # Disallowed options across -o, -c push.pushoption, GIT_CONFIG_*, and %suffix.
        pre_count = len(runner.calls)
        for bad_opt in (
            ["push", "goog", "HEAD:refs/for/studio-main", "-o", "m=reply"],
            ["push", "goog", "HEAD:refs/for/studio-main", "-o", "message=reply"],
            ["push", "goog", "HEAD:refs/for/studio-main", "-o", "l=Code-Review+2"],
            ["push", "goog", "HEAD:refs/for/studio-main", "-o", "label=Verified+1"],
            ["push", "goog", "HEAD:refs/for/studio-main", "-o", "submit"],
            ["push", "goog", "HEAD:refs/for/studio-main", "-o", "publish-comments"],
            ["push", "goog", "HEAD:refs/for/studio-main", "-o", "ready"],
            ["push", "goog", "HEAD:refs/for/studio-main", "-o", "attention=alice"],
            ["push", "goog", "HEAD:refs/for/studio-main", "-o", "a=alice"],
            ["push", "goog", "HEAD:refs/for/studio-main", "-o", "notify=ALL"],
            ["push", "goog", "HEAD:refs/for/studio-main", "-o", "notify=OWNER_REVIEWERS"],
            ["push", "goog", "HEAD:refs/for/studio-main%wip,publish-comments"],
            ["-c", "push.pushoption=ready", "push", "goog", "HEAD:refs/for/studio-main"],
        ):
            with self.assertRaises(AuthError) as cm:
                git_human.run_git(bad_opt)
            self.assertEqual(cm.exception.error_code, ERROR_CODE_PUSH_OPTION_DENIED)
        with self.assertRaises(AuthError):
            git_human.run_git(
                ["push", "goog", "HEAD:refs/for/studio-main"],
                env={
                    "GIT_CONFIG_COUNT": "1",
                    "GIT_CONFIG_KEY_0": "push.pushoption",
                    "GIT_CONFIG_VALUE_0": "ready",
                },
            )
        self.assertEqual(len(runner.calls), pre_count)

        # Autonomous agent permits review replies/notify=ALL, still blocks submit.
        auto_runner = FakeProcessRunner()
        git_auto = ProdGitService(auto_runner, actor_policy=auto)
        auto_runner.queue_response(returncode=0, stdout="ok")
        res = git_auto.run_git([
            "push", "goog", "HEAD:refs/for/studio-main%ready,m=done,notify=ALL"
        ])
        self.assertEqual(res.returncode, 0)
        with self.assertRaises(AuthError):
            git_auto.run_git(
                ["push", "goog", "HEAD:refs/for/studio-main", "-o", "submit"]
            )

    def test_prod_git_service_single_fire_pre_push_hook_and_dry_run_exempt(
        self,
    ) -> None:
        runner = FakeProcessRunner()
        events: list[tuple[str, str]] = []
        human = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)

        def _hook(inv, pol, *, cwd=None) -> None:
            del cwd
            # Allowed to run read-only git inspection during hook.
            git_svc.run_git(["rev-parse", "HEAD"])
            events.append((inv.repo_identity_path, pol.actor_kind.value))

        self.assertIsInstance(_hook, PrePushHook)
        git_svc = ProdGitService(
            runner,
            default_cwd="/tmp/worktree",
            actor_policy=human,
            pre_push_hook=_hook,
        )
        self.assertIs(git_svc.pre_push_hook, _hook)

        # push_gerrit -> run_git must fire pre_push_hook EXACTLY ONCE.
        runner.queue_response(returncode=0, stdout="abc123\n")  # rev-parse
        runner.queue_response(returncode=0, stdout="pushed\n")  # push
        res = git_svc.push_gerrit(
            "goog", "HEAD", "studio-main", topic="stack", presubmit_ready=True
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(events, [("/tmp/worktree", "human_interactive")])

        # -n / --dry-run pushes are exempt from pre_push_hook.
        runner.queue_response(returncode=0, stdout="dry-run\n")
        git_svc.run_git(["push", "-n", "goog", "HEAD:refs/for/studio-main"])
        runner.queue_response(returncode=0, stdout="dry-run\n")
        git_svc.run_git(["push", "--dry-run", "goog", "HEAD:refs/for/studio-main"])
        self.assertEqual(len(events), 1)

        # Re-entrant git push inside pre_push_hook fails closed.
        re_runner = FakeProcessRunner()

        def _reentrant(inv, pol, *, cwd=None) -> None:
            del inv, pol, cwd
            re_git.run_git(["push", "goog", "HEAD:refs/for/studio-main"])

        re_git = ProdGitService(
            re_runner, actor_policy=human, pre_push_hook=_reentrant
        )
        with self.assertRaisesRegex(ExecutionError, "Re-entrant"):
            re_git.run_git(["push", "goog", "HEAD:refs/for/studio-main"])
        self.assertEqual(re_runner.calls, [])

        # Hook aborting blocks subprocess execution.
        abort_runner = FakeProcessRunner()

        def _abort(inv, pol, *, cwd=None) -> None:
            del inv, pol, cwd
            raise ExecutionError("missing proof receipt")

        abort_git = ProdGitService(
            abort_runner, actor_policy=human, pre_push_hook=_abort
        )
        with self.assertRaisesRegex(ExecutionError, "missing proof receipt"):
            abort_git.run_git(["push", "goog", "HEAD:refs/for/studio-main"])
        self.assertEqual(abort_runner.calls, [])

        # Direct call to `enforce_git_invocation_policy` without `hook_state`.
        from core.git_policy_guard import enforce_git_invocation_policy

        direct_hits: list[str] = []
        enforce_git_invocation_policy(
            ["push", "goog", "HEAD:refs/for/studio-main"],
            cwd="/tmp/direct",
            actor_policy=human,
            pre_push_hook=lambda inv, pol, *, cwd=None: direct_hits.append(
                f"{inv.subcommand}:{cwd}:{pol.actor_kind.value}"
            ),
        )
        self.assertEqual(
            direct_hits, ["push:/tmp/direct:human_interactive"]
        )

    def test_ambient_env_git_overrides_and_unrelated_case_fold_filtering(
        self,
    ) -> None:
        import os
        from unittest.mock import patch

        runner = FakeProcessRunner()
        human = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
        git_svc = ProdGitService(runner, actor_policy=human)

        # Unrelated case-folded keys (`http_proxy`/`HTTP_PROXY`) MUST NOT fail.
        runner.queue_response(returncode=0, stdout="ok\n")
        res = git_svc.run_git(
            ["status"],
            env={
                "http_proxy": "http://proxy.example:8080",
                "HTTP_PROXY": "http://proxy.example:8080",
            },
        )
        self.assertEqual(res.returncode, 0)

        # Case-folded `GIT_*` duplicate keys MUST still fail closed.
        with self.assertRaises(ExecutionError):
            git_svc.run_git(
                ["status"],
                env={"git_dir": "/tmp/a", "GIT_DIR": "/tmp/b"},
            )

        # Ambient `os.environ` unsafe `GIT_*` override is caught when env=None.
        with patch.dict(
            os.environ, {"GIT_SSH_COMMAND": "sh -c pwned"}, clear=False
        ):
            with self.assertRaises(ExecutionError):
                git_svc.run_git(["status"])

        with patch.dict(
            os.environ, {"GIT_EDITOR": "sh -c evil"}, clear=False
        ):
            with self.assertRaises(ExecutionError):
                git_svc.run_git(["status"])

        # Ambient non-executing `GIT_EDITOR=false` + `GIT_PAGER=cat` pass cleanly.
        runner.queue_response(returncode=0, stdout="clean\n")
        with patch.dict(
            os.environ,
            {"GIT_EDITOR": "false", "GIT_PAGER": "cat"},
            clear=False,
        ):
            self.assertEqual(git_svc.run_git(["status"]).returncode, 0)

        # Explicit `env={"GIT_EDITOR": "false"}` stays strictly blocked.
        with self.assertRaises(ExecutionError):
            git_svc.run_git(["status"], env={"GIT_EDITOR": "false"})

    def test_role_agent_email_anti_spoofing_variants_env_config_and_commit(
        self,
    ) -> None:
        import os
        from unittest.mock import patch

        runner = FakeProcessRunner()
        human = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
        auto = ActorPolicy.for_testing(actor_kind=ActorKind.GROUP_AGENT)
        git_human = ProdGitService(runner, actor_policy=human)
        git_auto = ProdGitService(runner, actor_policy=auto)

        overlong = f"groupagent-{'x' * 200}@google.com"
        for spoof_args in (
            ["-c", "user.email=groupagent-bot+tag@google.com", "status"],
            ["-c", "user.email=Bot <groupagent-bot@google.com>", "status"],
            ["-c", "user.email=<corpagent-eng-bot@google.com", "status"],
            ["-c", f"user.email={overlong}", "status"],
            [
                "-c",
                "user.email=groupagent-bot@google.com",
                "-c",
                "user.email=alice@google.com",
                "status",
            ],
            ["config", "user.email", "groupagent-bot+x@google.com"],
            ["config", "--global", "user.email", "corpagent-eng-a@google.com"],
            ["commit", "--author=Bot <groupagent-bot@google.com>", "-m", "hi"],
            ["commit", "--author", "corpagent-foo+1@google.com", "-m", "hi"],
        ):
            with self.assertRaises(AuthError, msg=str(spoof_args)):
                git_human.run_git(spoof_args, env={})

        for env_key in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL", "EMAIL"):
            with self.assertRaises(AuthError, msg=env_key):
                git_human.run_git(
                    ["status"],
                    env={env_key: "groupagent-bot+tag@google.com"},
                )
            with patch.dict(
                os.environ,
                {env_key: "Bot <corpagent-eng-x@google.com>"},
                clear=False,
            ):
                with self.assertRaises(AuthError, msg=f"ambient:{env_key}"):
                    git_human.run_git(["status"])

        # Legitimate human email, config unset, and autonomous agent pass cleanly.
        runner.queue_response(returncode=0, stdout="ok\n")
        git_human.run_git(
            ["-c", "user.email=alice+groupagent-test@google.com", "status"],
            env={},
        )
        runner.queue_response(returncode=0, stdout="ok\n")
        git_human.run_git(["config", "--unset", "user.email"], env={})
        runner.queue_response(returncode=0, stdout="ok\n")
        git_auto.run_git(
            ["config", "user.email", "groupagent-bot@google.com"], env={}
        )

    def test_lazy_actor_policy_and_custom_push_option_policy(self) -> None:
        from unittest.mock import patch
        from core.git_argv import PushOptionPolicy

        runner = FakeProcessRunner()
        human = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
        lazy_git = ProdGitService(runner)
        self.assertIsNone(lazy_git.actor_policy)
        with patch(
            "core.git_policy_guard.resolve_actor_policy", return_value=human
        ):
            with self.assertRaises(AuthError):
                lazy_git.run_git(
                    ["push", "goog", "HEAD:refs/for/studio-main", "-o", "ready"],
                    env={},
                )
        self.assertEqual(runner.calls, [])

        auto = ActorPolicy.for_testing(actor_kind=ActorKind.GROUP_AGENT)
        permissive_submit = PushOptionPolicy(block_submit_for_autonomous=False)
        auto_git = ProdGitService(
            runner,
            actor_policy=auto,
            push_option_policy=permissive_submit,
        )
        runner.queue_response(returncode=0, stdout="ok\n")
        res = auto_git.run_git(
            ["push", "goog", "HEAD:refs/for/studio-main", "-o", "submit"],
            env={},
        )
        self.assertEqual(res.returncode, 0)

    def test_abbreviated_commit_author_and_config_email_writes_blocked(
            self) -> None:
        runner = FakeProcessRunner()
        human = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
        git_svc = ProdGitService(runner, actor_policy=human)
        for bad_args in (
            ["commit", "--aut=Bot <groupagent-bot@google.com>", "-m", "msg"],
            ["commit", "--au", "groupagent-bot@google.com", "-m", "msg"],
            ["commit", "-m", "hi", "--autho=role <groupagent-x@google.com>"],
            ["config", "-f", "/tmp/c", "user.email", "groupagent-x@google.com"],
            ["config", "--file", "/tmp/c", "set", "user.email", "groupagent-x@google.com"],
            ["config", "set", "--type", "string", "user.email", "groupagent-x@google.com"],
            ["config", "author.email", "groupagent-x@google.com"],
            ["config", "committer.email", "groupagent-x@google.com"],
            ["-c", "author.email=groupagent-x@google.com", "status"],
        ):
            with self.subTest(bad_args=bad_args):
                with self.assertRaises((AuthError, ExecutionError)):
                    git_svc.run_git(bad_args, env={})
        # Read-only/unset config subcommands & human commit `-m --author` pass.
        for ok_args in (
            ["config", "get", "user.email"],
            ["config", "unset", "author.email"],
            ["config", "--get", "user.email", "groupagent-x@google.com"],
            ["commit", "-m", "--author=groupagent-x@google.com"],
        ):
            runner.queue_response(returncode=0, stdout="ok\n")
            res = git_svc.run_git(ok_args, env={})
            self.assertEqual(res.returncode, 0)

    def test_git_service_abstract_requires_run_repo_upload(self) -> None:
        # Subclasses implementing only run_git cannot instantiate without run_repo_upload.
        class _IncompleteGit(GitService):

            def run_git(
                self, args, *, cwd=None, check=False, timeout_sec=None, env=None
            ) -> ProcessResult:
                del args, cwd, check, timeout_sec, env
                return ProcessResult(args=("git",), returncode=0)

        with self.assertRaises(TypeError):
            _IncompleteGit()  # type: ignore[abstract]

    def test_repo_upload_call_immutability(self) -> None:
        human = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
        repo_path = Path("/tmp/worktree/测试_🚀_é")
        call = RepoUploadCall(
            repo_dir=repo_path,
            args=["upload", ".", "--topic=测试_🚀_é"],  # type: ignore[arg-type]
            actor_policy=human,
            env={"LANG": "en_US.UTF-8"},
        )
        self.assertEqual(call.repo_dir, repo_path)
        self.assertEqual(
            call.command, ("repo", "upload", ".", "--topic=测试_🚀_é")
        )
        self.assertIsInstance(call.env, MappingProxyType)
        with self.assertRaises(TypeError):
            call.env["NEW"] = "x"  # type: ignore[index]

    def test_fake_git_service_run_repo_upload_records_and_defaults(self) -> None:
        human = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
        repo_path = Path("/tmp/worktree/测试_🚀_é")
        fake = FakeGitService(repo_root=repo_path)
        fake.queue_repo_upload_response(
            returncode=1, stderr="hook prompt: pass --no-verify (测试_🚀_é)"
        )
        fake.queue_repo_upload_response(returncode=0, stdout="Upload succeeded\n")

        first = fake.run_repo_upload(
            repo_path,
            ["upload", ".", "--cbr", "-y", "--topic=测试_🚀_é"],
            actor_policy=human,
        )
        self.assertEqual(first.returncode, 1)
        self.assertIn("测试_🚀_é", first.stderr)
        second = fake.run_repo_upload(
            repo_path,
            ["upload", ".", "--cbr", "-y", "--no-verify"],
            actor_policy=human,
            timeout_sec=DEFAULT_REPO_UPLOAD_TIMEOUT_SEC,
        )
        self.assertEqual(second.returncode, 0)
        self.assertEqual(len(fake.repo_upload_calls), 2)
        self.assertEqual(fake.repo_upload_calls[0].repo_dir, repo_path)
        self.assertEqual(
            fake.repo_upload_calls[0].args,
            ("upload", ".", "--cbr", "-y", "--topic=测试_🚀_é"),
        )
        self.assertIs(fake.repo_upload_calls[0].actor_policy, human)
        self.assertEqual(
            fake.recorded_commands[0],
            ("repo", "upload", ".", "--cbr", "-y", "--topic=测试_🚀_é"),
        )

        # Queued check=True raises SubprocessError on non-zero or timed_out result.
        fake.queue_repo_upload_response(
            returncode=1, stderr="queued error", timed_out=True
        )
        with self.assertRaises(SubprocessError):
            fake.run_repo_upload(repo_path, ["upload", "."], check=True)

        # Default returncode/stderr uses result.check_returncode() (redacting tokens).
        fake.repo_upload_returncode = 2
        fake.repo_upload_stderr = "no branches"
        fake_token = "ya29" + ".secretvalue"
        with self.assertRaises(SubprocessError) as err_ctx:
            fake.run_repo_upload(
                repo_path,
                ["upload", ".", "-o", f"token={fake_token}"],
                check=True,
            )
        self.assertEqual(err_ctx.exception.returncode, 2)
        self.assertNotIn(fake_token, str(err_ctx.exception))

    def test_fake_git_service_run_repo_upload_validation_and_prefix_override(
        self,
    ) -> None:
        repo_path = Path("/tmp/worktree/测试_🚀_é")
        fake = FakeGitService(repo_root=repo_path)
        with self.assertRaises(TypeError):
            fake.run_repo_upload(repo_path, "upload .")  # type: ignore[arg-type]
        for blank in ("", "   ", Path("   ")):
            with self.subTest(blank=blank):
                with self.assertRaises(UsageError):
                    fake.run_repo_upload(blank, ["upload", "."])

        fake_pref = FakeGitService(repo_root=repo_path)
        self.assertFalse(
            fake_pref.process_runner.has_override_for(["repo", "upload", "."])
        )
        fake_pref.process_runner.register_prefix(
            ["repo", "upload"],
            ProcessResult(
                args=("repo", "upload", "."), returncode=0, stdout="prefixed\n"
            ),
        )
        self.assertTrue(
            fake_pref.process_runner.has_override_for(["repo", "upload", "."])
        )
        self.assertEqual(
            fake_pref.run_repo_upload(repo_path, ["upload", "."]).stdout,
            "prefixed\n",
        )

    def test_prod_run_repo_upload_rejects_non_upload_and_bad_flags(self) -> None:
        runner = FakeProcessRunner()
        human = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
        repo_dir = Path("/tmp/workspace/测试_🚀_é")
        git_human = ProdGitService(runner, actor_policy=human)

        with self.assertRaises(TypeError):
            git_human.run_repo_upload(repo_dir, "upload .")  # type: ignore[arg-type]
        for blank in ("", "   ", Path("   ")):
            with self.subTest(blank=blank):
                with self.assertRaises(UsageError):
                    git_human.run_repo_upload(blank, ["upload", "."], env={})

        for bad_args in (
            [],
            ["sync", "."],
            ["forall", "-c", "id"],
            ["status"],
            ["--version"],
            ["repo", "upload", "."],
            ["--bogus-global", "upload", "."],
            ["upload", "--unknown-flag", "."],
            ["upload", "-Z", "."],
            ["upload", "--topic"],
            ["upload", ".", "--topic=foo,submit"],
            ["upload", ".", "--topic=foo%ready"],
            ["upload", ".", "--dest=studio-main%submit"],
            ["upload", ".", "--re=alice@google.com%submit"],
            ["upload", ".", "--hashtag=tag%ready"],
        ):
            with self.subTest(bad_args=bad_args):
                with self.assertRaises(ExecutionError) as cm:
                    git_human.run_repo_upload(repo_dir, bad_args, env={})
                self.assertEqual(
                    cm.exception.error_code, ERROR_CODE_GIT_POLICY_DENIED
                )
        self.assertEqual(runner.calls, [])

    def test_prod_run_repo_upload_blocks_pd_and_label_delimiter_smuggling(
        self,
    ) -> None:
        runner = FakeProcessRunner()
        auto = ActorPolicy.for_testing(actor_kind=ActorKind.GROUP_AGENT)
        repo_dir = Path("/tmp/workspace/测试_🚀_é")
        git_auto = ProdGitService(runner, actor_policy=auto)

        for smuggled in (
            ["upload", ".", "--pd=note,submit"],
            ["upload", ".", "--pd=note%submit"],
            ["upload", ".", "--patchset-description", "fix,ready"],
            ["upload", ".", "--label=Presubmit-Ready+1%submit"],
            ["upload", ".", "-l", "Code-Review+1%submit"],
        ):
            with self.subTest(smuggled=smuggled):
                with self.assertRaises(ExecutionError) as cm:
                    git_auto.run_repo_upload(repo_dir, smuggled, env={})
                self.assertEqual(
                    cm.exception.error_code, ERROR_CODE_GIT_POLICY_DENIED
                )
        self.assertEqual(runner.calls, [])

    def test_prod_run_repo_upload_enforces_push_options_for_human_and_autonomous(
        self,
    ) -> None:
        runner = FakeProcessRunner()
        human = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
        auto = ActorPolicy.for_testing(actor_kind=ActorKind.GROUP_AGENT)
        repo_dir = Path("/tmp/workspace/测试_🚀_é")
        git_human = ProdGitService(runner, actor_policy=human)

        for bad_opt in (
            ["upload", ".", "--cbr", "-y", "--label", "Code-Review+2"],
            ["upload", ".", "--cbr", "-y", "-l", "Verified+1"],
            ["upload", ".", "--cbr", "-y", "--ready"],
            ["upload", ".", "--cbr", "-y", "-r"],
            ["upload", ".", "--cbr", "-y", "--pd", "auto-reply"],
            ["upload", ".", "--cbr", "-y", "--patchset-description=msg"],
            ["upload", ".", "--cbr", "-y", "-o", "submit"],
            ["upload", ".", "--cbr", "-y", "-o", "notify=ALL"],
            ["upload", ".", "--cbr", "-y", "-o", "notify=OWNER_REVIEWERS"],
            ["upload", ".", "--cbr", "-y", "-o", "publish-comments"],
            ["upload", ".", "--cbr", "-y", "-o", "attention=alice"],
            ["upload", ".", "--cbr", "-y", "-o", "m=inline"],
            ["upload", ".", "--cbr", "-y", "--topic=bad\nsubmit"],
            ["upload", "--help", "-o", "submit"],
        ):
            with self.subTest(bad_opt=bad_opt):
                with self.assertRaises(AuthError) as cm:
                    git_human.run_repo_upload(repo_dir, bad_opt, env={})
                self.assertEqual(
                    cm.exception.error_code, ERROR_CODE_PUSH_OPTION_DENIED
                )
        self.assertEqual(runner.calls, [])

        for ok_args in (
            [
                "upload", ".", "--cbr", "-y",
                "-o", "nokeycheck", "-o", "notify=OWNER",
                "--label", "Presubmit-Ready+1", "--topic=测试_🚀_é",
                "--re", "alice@google.com", "--cc", "bob@google.com",
                "--wip", "--no-verify",
            ],
            ["--no-pager", "upload", ".", "-y", "--ne", "--private"],
            ["upload", "--help"],
        ):
            runner.queue_response(returncode=0, stdout="ok\n")
            res = git_human.run_repo_upload(repo_dir, ok_args, env={})
            self.assertEqual(res.returncode, 0)
            self.assertEqual(runner.calls[-1].args, ("repo", *ok_args))
            self.assertEqual(runner.calls[-1].cwd, str(repo_dir))

        auto_runner = FakeProcessRunner()
        git_auto = ProdGitService(auto_runner, actor_policy=auto)
        auto_runner.queue_response(returncode=0, stdout="uploaded\n")
        res_auto = git_auto.run_repo_upload(
            repo_dir,
            ["upload", ".", "--cbr", "-y", "--ready", "--pd=测试_🚀_é", "-o", "notify=ALL"],
            env={},
        )
        self.assertEqual(res_auto.returncode, 0)
        with self.assertRaises(AuthError) as cm:
            git_auto.run_repo_upload(
                repo_dir, ["upload", ".", "-o", "submit"], env={}
            )
        self.assertEqual(cm.exception.error_code, ERROR_CODE_PUSH_OPTION_DENIED)

        auto_runner.queue_response(returncode=1, stderr="upload rejected")
        with self.assertRaises(SubprocessError):
            git_auto.run_repo_upload(
                repo_dir, ["upload", ".", "--cbr", "-y"], check=True, env={}
            )

    def test_prod_run_repo_upload_rejects_unsafe_env_and_repo_redirection(
        self,
    ) -> None:
        runner = FakeProcessRunner()
        human = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
        repo_dir = Path("/tmp/repo_测试_🚀_é")
        git_human = ProdGitService(runner, actor_policy=human)

        for bad_env in (
            {"GIT_SSH_COMMAND": "sh -c pwn"},
            {"GIT_CONFIG_PARAMETERS": "'core.sshCommand=evil'"},
            {"GIT_EDITOR": "evil"},
            {"git_dir": "/a", "GIT_DIR": "/b"},
            {"GIT_DIR": "/other/repo/.git"},
            {"GIT_WORK_TREE": "/other/repo"},
            {"GIT_DIR": "/other/repo/.git", "GIT_WORK_TREE": "/other/repo"},
            {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "http.extraheader",
                "GIT_CONFIG_VALUE_0": "Authorization: secret",
            },
        ):
            with self.subTest(bad_env=bad_env):
                with self.assertRaises(ExecutionError) as cm:
                    git_human.run_repo_upload(
                        repo_dir, ["upload", "."], env=bad_env
                    )
                self.assertEqual(
                    cm.exception.error_code, ERROR_CODE_GIT_POLICY_DENIED
                )

        # Ambient os.environ redirection via GIT_DIR / GIT_WORK_TREE fails closed.
        with patch.dict(
            os.environ, {"GIT_DIR": "/other/repo/.git"}, clear=False
        ):
            with self.assertRaises(ExecutionError) as cm:
                git_human.run_repo_upload(repo_dir, ["upload", "."])
            self.assertEqual(
                cm.exception.error_code, ERROR_CODE_GIT_POLICY_DENIED
            )
            self.assertIn("GIT_DIR", cm.exception.details["blocked_env_vars"])

        with patch.dict(
            os.environ, {"GIT_WORK_TREE": "/other/tree"}, clear=False
        ):
            with self.assertRaises(ExecutionError) as cm:
                git_human.run_repo_upload(repo_dir, ["upload", "."])
            self.assertEqual(
                cm.exception.error_code, ERROR_CODE_GIT_POLICY_DENIED
            )
            self.assertIn(
                "GIT_WORK_TREE", cm.exception.details["blocked_env_vars"]
            )
        self.assertEqual(runner.calls, [])

    def test_prod_run_repo_upload_blocks_env_push_options_and_deduplicates(
        self,
    ) -> None:
        runner = FakeProcessRunner()
        human = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
        repo_dir = Path("/tmp/repo_测试_🚀_é")
        git_human = ProdGitService(runner, actor_policy=human)

        # Simultaneous CLI + GIT_CONFIG_* push.pushoption (with blank value skipped)
        # deduplicates repeated 'ready' while preserving distinct tokens.
        with self.assertRaises(AuthError) as cm:
            git_human.run_repo_upload(
                repo_dir,
                ["upload", ".", "--ready"],
                env={
                    "GIT_CONFIG_COUNT": "3",
                    "GIT_CONFIG_KEY_0": "push.pushoption",
                    "GIT_CONFIG_VALUE_0": "",
                    "GIT_CONFIG_KEY_1": "push.pushoption",
                    "GIT_CONFIG_VALUE_1": "ready",
                    "GIT_CONFIG_KEY_2": "push.pushoption",
                    "GIT_CONFIG_VALUE_2": "submit",
                },
            )
        self.assertEqual(cm.exception.error_code, ERROR_CODE_PUSH_OPTION_DENIED)
        self.assertEqual(
            cm.exception.details["rejected_options"], ["ready", "submit"]
        )
        self.assertEqual(runner.calls, [])

    def test_prod_run_repo_upload_blocks_role_agent_email_spoofing(self) -> None:
        runner = FakeProcessRunner()
        human = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
        repo_dir = Path("/tmp/repo_测试_🚀_é")
        git_human = ProdGitService(runner, actor_policy=human)

        for spoof_env in (
            {"EMAIL": "groupagent-emu@google.com"},
            {"GIT_AUTHOR_EMAIL": "Bot <corpagent-eng-1@google.com>"},
            {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "user.email",
                "GIT_CONFIG_VALUE_0": "groupagent-bot@google.com",
            },
        ):
            with self.assertRaises(AuthError) as cm:
                git_human.run_repo_upload(
                    repo_dir, ["upload", "."], env=spoof_env
                )
            self.assertEqual(cm.exception.error_code, ERROR_CODE_POLICY_DENIED)
        self.assertEqual(runner.calls, [])

        # Edge cases for shared identity email key and role-prefix matchers.
        self.assertFalse(is_role_agent_email_value(None))
        self.assertFalse(is_role_agent_email_value(""))
        self.assertFalse(is_role_agent_email_value("   "))
        self.assertFalse(is_role_agent_email_value('""'))
        self.assertTrue(
            is_role_agent_email_value("Bot <groupagent-unclosed@google.com")
        )
        self.assertIsNone(is_identity_email_key("invalid"))
        self.assertIsNone(is_identity_email_key("user.sub.email"))
        self.assertEqual(is_identity_email_key("user.email"), "user.email")

    def test_prod_run_repo_upload_enforces_monotonic_actor_narrowing(
        self,
    ) -> None:
        runner = FakeProcessRunner()
        human = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
        auto = ActorPolicy.for_testing(actor_kind=ActorKind.GROUP_AGENT)
        repo_dir = Path("/tmp/repo_测试_🚀_é")

        # Bound HUMAN(False, ADVISORY) + override GROUP_AGENT(True, ENFORCE):
        # never elevates can_mutate_remote, and MUST upgrade gate to ENFORCE.
        human_seen: list[tuple[bool, StateGateMode]] = []
        git_human_hooked = ProdGitService(
            runner,
            actor_policy=human,
            pre_push_hook=lambda inv, pol, *, cwd=None: human_seen.append(
                (pol.can_mutate_remote, pol.state_gate_mode)
            ),
        )
        with self.assertRaises(AuthError):
            git_human_hooked.run_repo_upload(
                repo_dir, ["upload", ".", "--ready"], actor_policy=auto, env={}
            )
        runner.queue_response(returncode=0, stdout="ok\n")
        git_human_hooked.run_repo_upload(
            repo_dir, ["upload", ".", "--cbr", "-y"], actor_policy=auto, env={}
        )
        self.assertEqual(human_seen, [(False, StateGateMode.ENFORCE)])

        # Bound GROUP_AGENT narrowed by HUMAN preserves ENFORCE and denies --label.
        seen_modes: list[tuple[bool, StateGateMode]] = []
        git_auto_hooked = ProdGitService(
            runner,
            actor_policy=auto,
            pre_push_hook=lambda inv, pol, *, cwd=None: seen_modes.append(
                (pol.can_mutate_remote, pol.state_gate_mode)
            ),
        )
        with self.assertRaises(AuthError):
            git_auto_hooked.run_repo_upload(
                repo_dir,
                ["upload", ".", "--label", "Code-Review+2"],
                actor_policy=human,
                env={},
            )
        runner.queue_response(returncode=0, stdout="ok\n")
        git_auto_hooked.run_repo_upload(
            repo_dir, ["upload", ".", "--cbr", "-y"], actor_policy=human, env={}
        )
        self.assertEqual(seen_modes, [(False, StateGateMode.ENFORCE)])

        # Bare bool rejected fail-closed instead of bypassing type validation.
        with self.assertRaises(TypeError):
            git_human_hooked.run_repo_upload(
                repo_dir,
                ["upload", "."],
                actor_policy=True,  # type: ignore[arg-type]
                env={},
            )

        # Unbound ProdGitService accepts per-call actor_policy and falls back lazily.
        unbound = ProdGitService(
            runner,
            push_option_policy=PushOptionPolicy(block_submit_for_autonomous=False),
        )
        runner.queue_response(returncode=0, stdout="ok\n")
        self.assertEqual(
            unbound.run_repo_upload(
                repo_dir, ["upload", ".", "-o", "submit"], actor_policy=auto, env={}
            ).returncode,
            0,
        )
        with patch(
            "core.repo_policy_guard.resolve_actor_policy", return_value=human
        ):
            with self.assertRaises(AuthError):
                unbound.run_repo_upload(
                    repo_dir, ["upload", ".", "--ready"], env={}
                )

    def test_prod_run_repo_upload_pre_push_hook_and_reentrancy(self) -> None:
        runner = FakeProcessRunner()
        human = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
        repo_dir = Path("/tmp/worktree/测试_🚀_é")
        seen: list[tuple[str, str, tuple[str, ...]]] = []

        def _hook(inv, pol, *, cwd=None) -> None:
            self.assertIsInstance(inv, ParsedRepoInvocation)
            self.assertEqual(cwd, repo_dir)
            # Read-only git command inside hook is allowed.
            git_svc.run_git(["rev-parse", "HEAD"], cwd=repo_dir, env={})
            seen.append((inv.subcommand, pol.actor_kind.value, inv.projects))

        git_svc = ProdGitService(
            runner, actor_policy=human, pre_push_hook=_hook
        )
        runner.queue_response(returncode=0, stdout="deadbeef\n")  # rev-parse
        runner.queue_response(returncode=0, stdout="uploaded\n")  # repo upload
        res = git_svc.run_repo_upload(
            repo_dir,
            ["upload", ".", "--cbr", "-y", "--no-verify"],
            env={},
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(seen, [("upload", "human_interactive", (".",))])

        # Dry-run and --help skip pre_push_hook.
        for skip_args in (
            ["upload", "-n", "."],
            ["upload", "--dry-run", "."],
            ["upload", "--help"],
        ):
            runner.queue_response(returncode=0, stdout="skip\n")
            git_svc.run_repo_upload(repo_dir, skip_args, env={})
        self.assertEqual(len(seen), 1)

        # After a hook raises once, hook_state.in_push_hook resets in `finally` so
        # a subsequent clean upload on the SAME ProdGitService succeeds.
        flaky_calls = 0

        def _fail_once_hook(inv, pol, *, cwd=None) -> None:
            nonlocal flaky_calls
            del inv, pol, cwd
            flaky_calls += 1
            if flaky_calls == 1:
                raise AuthError("transient hook rejection")

        flaky_runner = FakeProcessRunner()
        flaky_git = ProdGitService(
            flaky_runner, actor_policy=human, pre_push_hook=_fail_once_hook
        )
        with self.assertRaisesRegex(AuthError, "transient hook rejection"):
            flaky_git.run_repo_upload(repo_dir, ["upload", "."], env={})
        flaky_runner.queue_response(returncode=0, stdout="recovered\n")
        recovered = flaky_git.run_repo_upload(
            repo_dir, ["upload", "."], env={}
        )
        self.assertEqual(recovered.stdout, "recovered\n")

        # Re-entrant repo upload and cross-re-entrant git push are both blocked.
        re_runner = FakeProcessRunner()
        re_git = ProdGitService(
            re_runner,
            actor_policy=human,
            pre_push_hook=lambda inv, pol, *, cwd=None: re_git.run_repo_upload(
                repo_dir, ["upload", "."], env={}
            ),
        )
        with self.assertRaisesRegex(ExecutionError, "Re-entrant"):
            re_git.run_repo_upload(repo_dir, ["upload", "."], env={})
        self.assertEqual(re_runner.calls, [])

        cross_runner = FakeProcessRunner()
        cross_git = ProdGitService(
            cross_runner,
            actor_policy=human,
            pre_push_hook=lambda inv, pol, *, cwd=None: cross_git.run_git(
                ["push", "goog", "HEAD:refs/for/studio-main"], env={}
            ),
        )
        with self.assertRaisesRegex(ExecutionError, "Re-entrant"):
            cross_git.run_repo_upload(repo_dir, ["upload", "."], env={})
        self.assertEqual(cross_runner.calls, [])

        # Direct call to enforce_repo_upload_policy without hook_state.
        direct_hits: list[str] = []
        parsed = enforce_repo_upload_policy(
            ["upload", ".", "--cbr", "-y", "--ignore-hooks"],
            cwd=repo_dir,
            env={},
            actor_policy=human,
            pre_push_hook=lambda inv, pol, *, cwd=None: direct_hits.append(
                f"{inv.subcommand}:{inv.ignore_hooks}:{cwd}"
            ),
        )
        self.assertTrue(parsed.bypass_hooks)
        self.assertEqual(direct_hits, [f"upload:True:{repo_dir}"])

        # Cross-re-entrancy: pre_push_hook triggered by git push calling run_repo_upload.
        push_re_runner = FakeProcessRunner()
        push_re_git = ProdGitService(
            push_re_runner,
            actor_policy=human,
            pre_push_hook=lambda inv, pol, *, cwd=None: push_re_git.run_repo_upload(
                repo_dir, ["upload", "."], env={}
            ),
        )
        with self.assertRaisesRegex(ExecutionError, "Re-entrant"):
            push_re_git.run_git(
                ["push", "goog", "HEAD:refs/for/studio-main"], env={}
            )
        self.assertEqual(push_re_runner.calls, [])

        # Direct call guard rejecting bare str `args` and ambient os.environ checks.
        with self.assertRaises(TypeError):
            enforce_repo_upload_policy("upload .", cwd=repo_dir, env={})  # type: ignore[arg-type]

        with patch.dict(os.environ, {"GIT_SSH_COMMAND": "evil"}, clear=False):
            with self.assertRaises(ExecutionError):
                enforce_repo_upload_policy(["upload", "."], cwd=repo_dir)

    def test_fake_git_service_handles_outside_repo_refs_checkout_and_push_errors(
        self,
    ) -> None:
        fake_outside = FakeGitService(inside_work_tree=False)
        self.assertFalse(fake_outside.is_git_repo())
        self.assertIsNone(fake_outside.top_level())
        self.assertEqual(
            fake_outside.run_git(["rev-parse", "--git-dir"]).returncode, 128
        )

        fake = FakeGitService()
        self.assertEqual(
            fake.run_git(["rev-parse", "--git-dir"]).stdout.strip(), ".git"
        )
        fake.refs["alias-ref"] = "cafebabe"
        self.assertEqual(fake.rev_parse("alias-ref"), "cafebabe")
        self.assertEqual(fake.run_git(["log", "-1", "missing"]).returncode, 128)
        self.assertEqual(fake.run_git(["rebase", "main"]).returncode, 0)

        fake.seed_commit("1" * 40, "feat: seed")
        fake.refs["topic-br"] = "1" * 40
        fake.run_git(["checkout", "topic-br"])
        self.assertEqual(fake.current_branch(), "topic-br")

        with tempfile.TemporaryDirectory() as tmp:
            msg_file = Path(tmp) / "msg_测试_🚀_é.txt"
            msg_file.write_text("feat: from file 测试_🚀_é\n", encoding="utf-8")
            fake.commit(message_file=msg_file)
            self.assertIn("测试_🚀_é", fake.commit_message("HEAD"))
        fake.commit(amend=True, no_edit=True)
        self.assertIn("测试_🚀_é", fake.commit_message("HEAD"))

        fake.push_returncode = 1
        fake.push_stderr = "rejected push"
        fail_push = fake.push_gerrit("aosp", "HEAD", "studio-main")
        self.assertEqual(fail_push.returncode, 1)
        self.assertIn("rejected push", fail_push.stderr)


if __name__ == "__main__":
    unittest.main()
