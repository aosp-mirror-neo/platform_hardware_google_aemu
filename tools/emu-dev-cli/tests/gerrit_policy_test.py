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
"""Unit tests for `lib.gerrit_policy` using `FakeGitService` and `FakeProcessRunner`."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from core.actor_policy import (
    ActorKind,
    ActorPolicy,
    ERROR_CODE_GATE_BYPASS_BLOCKED,
    ERROR_CODE_POLICY_DENIED,
    ERROR_CODE_PUSH_OPTION_DENIED,
    StateGateMode,
)
from core.errors import AuthError, ExecutionError, FormalGateError
from core.git import FakeGitService, ProdGitService
from core.process import FakeProcessRunner
import lib.gerrit_policy as gerrit_policy
from lib.gerrit_policy import (
    AUTONOMOUS_UPLOAD_POLICY_REMEDIATION,
    CHANGE_EDIT_GATE_REMEDIATION,
    GERRIT_MUTATION_REMEDIATION,
    GERRIT_REVIEW_REMEDIATION,
    STAGE_ONLY_POLICY_REMEDIATION,
    UPLOAD_POLICY_REMEDIATION,
    enforce_upload_policy,
    require_change_edit_policy,
    require_gerrit_remote_mutation,
    require_gerrit_review_action,
    resolve_effective_actor_policy,
)
from lib.gerrit_upload import upload_cl


class GerritPolicyTest(unittest.TestCase):
    """Covers all public constants, functions, and branches in `lib.gerrit_policy`."""

    def test_public_exports_and_remediation_constants(self) -> None:
        expected = {
            "AUTONOMOUS_UPLOAD_POLICY_REMEDIATION",
            "CHANGE_EDIT_GATE_REMEDIATION",
            "GERRIT_MUTATION_REMEDIATION",
            "GERRIT_REVIEW_REMEDIATION",
            "STAGE_ONLY_POLICY_REMEDIATION",
            "UPLOAD_POLICY_REMEDIATION",
            "enforce_upload_policy",
            "require_change_edit_policy",
            "require_gerrit_remote_mutation",
            "require_gerrit_review_action",
            "resolve_effective_actor_policy",
        }
        self.assertEqual(set(gerrit_policy.__all__), expected)
        self.assertIn("groupagent-*", GERRIT_MUTATION_REMEDIATION)
        self.assertIn("can_review_gerrit", GERRIT_REVIEW_REMEDIATION)
        self.assertIn("StateGateMode.ENFORCE", CHANGE_EDIT_GATE_REMEDIATION)
        self.assertIn("nokeycheck", UPLOAD_POLICY_REMEDIATION)
        self.assertIn("submit", AUTONOMOUS_UPLOAD_POLICY_REMEDIATION)
        self.assertIn("--stage-only", STAGE_ONLY_POLICY_REMEDIATION)

    def test_resolve_effective_actor_policy_precedence(self) -> None:
        human_unlocked = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
        human_locked = ActorPolicy.for_testing(
            actor_kind=ActorKind.HUMAN, remote_mutation_disabled=True
        )
        auto_enforce = ActorPolicy.for_testing(
            actor_kind=ActorKind.AUTONOMOUS_AGENT,
            state_gate_mode=StateGateMode.ENFORCE,
        )
        auto_advisory = ActorPolicy.for_testing(
            actor_kind=ActorKind.AUTONOMOUS_AGENT,
            state_gate_mode=StateGateMode.ADVISORY,
        )
        role_failed = ActorPolicy.for_testing(
            actor_kind=ActorKind.AUTONOMOUS_AGENT,
            can_mutate_remote=False,
            state_gate_mode=StateGateMode.ENFORCE,
        )
        ambiguous = ActorPolicy.for_testing(actor_kind=ActorKind.AMBIGUOUS)
        ctx = SimpleNamespace(actor_policy=auto_enforce)
        empty_ctx = SimpleNamespace(actor_policy=None)

        # Monotonic narrowing: explicit HUMAN + ENFORCE autonomous ctx retains ENFORCE and interactive review.
        narrowed = resolve_effective_actor_policy(human_unlocked, ctx=ctx)
        self.assertFalse(narrowed.can_mutate_remote)
        self.assertTrue(narrowed.can_review_gerrit)
        self.assertEqual(narrowed.state_gate_mode, StateGateMode.ENFORCE)

        # Looser explicit policy cannot relax a stricter context policy.
        human_ctx = SimpleNamespace(actor_policy=human_unlocked)
        from_human = resolve_effective_actor_policy(auto_enforce, ctx=human_ctx)
        self.assertFalse(from_human.can_mutate_remote)
        self.assertTrue(from_human.can_review_gerrit)
        self.assertEqual(from_human.state_gate_mode, StateGateMode.ENFORCE)

        locked_ctx = SimpleNamespace(actor_policy=human_locked)
        from_locked = resolve_effective_actor_policy(auto_advisory, ctx=locked_ctx)
        self.assertFalse(from_locked.can_mutate_remote)
        self.assertFalse(from_locked.can_review_gerrit)
        self.assertTrue(from_locked.remote_mutation_disabled)

        # Exhaustive meet axioms across every pair of policy states.
        states = (
            auto_advisory,
            auto_enforce,
            human_unlocked,
            human_locked,
            role_failed,
            ambiguous,
        )
        for bound in states:
            for override in states:
                eff = resolve_effective_actor_policy(
                    override, ctx=SimpleNamespace(actor_policy=bound)
                )
                self.assertEqual(
                    eff.can_mutate_remote,
                    bound.can_mutate_remote and override.can_mutate_remote,
                )
                self.assertEqual(
                    eff.can_review_gerrit,
                    bound.can_review_gerrit and override.can_review_gerrit,
                )
                self.assertEqual(
                    eff.is_enforce,
                    bound.is_enforce or override.is_enforce,
                )

        with self.assertRaises(TypeError):
            resolve_effective_actor_policy("not-a-policy")  # type: ignore[arg-type]

        self.assertIs(resolve_effective_actor_policy(None, ctx=ctx), auto_enforce)
        self.assertIs(resolve_effective_actor_policy(auto_enforce, ctx=ctx), auto_enforce)
        with patch.object(
            gerrit_policy, "resolve_actor_policy", return_value=ambiguous
        ) as mock_resolve:
            self.assertIs(resolve_effective_actor_policy(None, ctx=empty_ctx), ambiguous)
            self.assertIs(resolve_effective_actor_policy(None, ctx=None), ambiguous)
            self.assertEqual(mock_resolve.call_count, 2)

    def test_require_gerrit_review_action(self) -> None:
        auto_policy = ActorPolicy.for_testing(actor_kind=ActorKind.AUTONOMOUS_AGENT)
        human_policy = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
        self.assertIs(
            require_gerrit_review_action("post reply", actor_policy=auto_policy),
            auto_policy,
        )
        self.assertIs(
            require_gerrit_review_action("post reply", actor_policy=human_policy),
            human_policy,
        )
        self.assertIs(
            require_gerrit_review_action(
                "post reply",
                ctx=SimpleNamespace(actor_policy=human_policy),
            ),
            human_policy,
        )

        locked_human = ActorPolicy.for_testing(
            actor_kind=ActorKind.HUMAN, remote_mutation_disabled=True
        )
        ambiguous = ActorPolicy.for_testing(actor_kind=ActorKind.AMBIGUOUS)
        failed_role = ActorPolicy.for_testing(
            actor_kind=ActorKind.AUTONOMOUS_AGENT, can_mutate_remote=False
        )
        for denied in (locked_human, ambiguous, failed_role):
            with self.assertRaises(AuthError) as cm:
                require_gerrit_review_action("post reply", actor_policy=denied)
            self.assertEqual(cm.exception.error_code, ERROR_CODE_POLICY_DENIED)
            self.assertEqual(cm.exception.remediation, GERRIT_REVIEW_REMEDIATION)
            self.assertFalse(cm.exception.details["can_review_gerrit"])
            self.assertEqual(
                cm.exception.details["remote_mutation_disabled"],
                denied.remote_mutation_disabled,
            )
        # Strict narrowing blocks looser per-call override against locked context.
        with self.assertRaises(AuthError):
            require_gerrit_review_action(
                "post reply",
                actor_policy=auto_policy,
                ctx=SimpleNamespace(actor_policy=locked_human),
            )

    def test_require_gerrit_remote_mutation(self) -> None:
        auto_policy = ActorPolicy.for_testing(actor_kind=ActorKind.AUTONOMOUS_AGENT)
        self.assertIs(
            require_gerrit_remote_mutation("post comment", actor_policy=auto_policy),
            auto_policy,
        )

        ctx = SimpleNamespace(actor_policy=auto_policy)
        self.assertIs(
            require_gerrit_remote_mutation("post comment", ctx=ctx),
            auto_policy,
        )

        for kind in (ActorKind.HUMAN, ActorKind.AMBIGUOUS):
            denied_policy = ActorPolicy.for_testing(actor_kind=kind)
            with self.assertRaises(AuthError) as cm:
                require_gerrit_remote_mutation(
                    "post comment", actor_policy=denied_policy
                )
            self.assertEqual(cm.exception.error_code, ERROR_CODE_POLICY_DENIED)
            self.assertEqual(cm.exception.remediation, GERRIT_MUTATION_REMEDIATION)

            with self.assertRaises(AuthError) as custom_cm:
                require_gerrit_remote_mutation(
                    "stage comment",
                    actor_policy=denied_policy,
                    remediation=STAGE_ONLY_POLICY_REMEDIATION,
                )
            self.assertEqual(
                custom_cm.exception.remediation, STAGE_ONLY_POLICY_REMEDIATION
            )

    def test_require_change_edit_policy(self) -> None:
        human_policy = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
        with self.assertRaises(AuthError) as auth_cm:
            require_change_edit_policy("save edit", actor_policy=human_policy)
        self.assertEqual(auth_cm.exception.error_code, ERROR_CODE_POLICY_DENIED)

        enforce_policy = ActorPolicy.for_testing(
            actor_kind=ActorKind.AUTONOMOUS_AGENT,
            state_gate_mode=StateGateMode.ENFORCE,
        )
        with self.assertRaises(FormalGateError) as gate_cm:
            require_change_edit_policy(
                "save edit on ag/42", ctx=SimpleNamespace(actor_policy=enforce_policy)
            )
        self.assertEqual(gate_cm.exception.error_code, ERROR_CODE_POLICY_DENIED)
        self.assertEqual(gate_cm.exception.remediation, CHANGE_EDIT_GATE_REMEDIATION)
        self.assertEqual(
            gate_cm.exception.details,
            {
                "action": "save edit on ag/42",
                "actor_kind": ActorKind.AUTONOMOUS_AGENT.value,
                "state_gate_mode": StateGateMode.ENFORCE.value,
            },
        )

        advisory_policy = ActorPolicy.for_testing(
            actor_kind=ActorKind.AUTONOMOUS_AGENT,
            state_gate_mode=StateGateMode.ADVISORY,
        )
        self.assertIs(
            require_change_edit_policy("save edit", actor_policy=advisory_policy),
            advisory_policy,
        )

    def test_enforce_upload_policy_normalization_filtering_and_denials(self) -> None:
        human_policy = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
        eff_policy, eff_notify, extra = enforce_upload_policy(
            presubmit=False,
            notify=None,  # type: ignore[arg-type]
            extra_options=("  ", "nokeycheck", " topic=fix "),
            actor_policy=human_policy,
        )
        self.assertIs(eff_policy, human_policy)
        self.assertEqual(eff_notify, "OWNER")
        self.assertEqual(extra, ("nokeycheck", "topic=fix"))

        _, none_notify, _ = enforce_upload_policy(
            presubmit=True,
            notify=" none ",
            actor_policy=human_policy,
        )
        self.assertEqual(none_notify, "NONE")

        # Empty or whitespace-only notify falls back to OWNER rather than sending `notify=`.
        for blank_notify in ("", "   "):
            _, blank_eff_notify, _ = enforce_upload_policy(
                presubmit=True,
                notify=blank_notify,
                actor_policy=human_policy,
            )
            self.assertEqual(blank_eff_notify, "OWNER")

        # Disallowed notify or push option under HUMAN fails with PUSH_OPTION_DENIED.
        with self.assertRaises(AuthError) as notify_cm:
            enforce_upload_policy(
                notify="ALL",
                actor_policy=human_policy,
            )
        self.assertEqual(notify_cm.exception.error_code, ERROR_CODE_PUSH_OPTION_DENIED)
        self.assertEqual(notify_cm.exception.remediation, UPLOAD_POLICY_REMEDIATION)
        self.assertEqual(notify_cm.exception.details["notify"], "ALL")
        self.assertIn("notify=ALL", notify_cm.exception.details["rejected_options"])

        # Autonomous agent still blocks `submit` with autonomous-specific remediation.
        auto_enforce = ActorPolicy.for_testing(
            actor_kind=ActorKind.AUTONOMOUS_AGENT,
            state_gate_mode=StateGateMode.ENFORCE,
        )
        with self.assertRaises(AuthError) as submit_cm:
            enforce_upload_policy(
                extra_options=("submit",),
                ctx=SimpleNamespace(actor_policy=auto_enforce),
            )
        self.assertEqual(submit_cm.exception.error_code, ERROR_CODE_PUSH_OPTION_DENIED)
        self.assertEqual(
            submit_cm.exception.remediation, AUTONOMOUS_UPLOAD_POLICY_REMEDIATION
        )
        self.assertNotIn("autonomous role-agent session", submit_cm.exception.remediation)
        self.assertIn("submit", submit_cm.exception.details["rejected_options"])

        # Gate bypass env vars under ENFORCE fail with FORMAL_GATE_BYPASS_BLOCKED.
        with self.assertRaises(ExecutionError) as bypass_cm:
            enforce_upload_policy(
                actor_policy=auto_enforce,
                env={"AEMU_SKIP_REVIEW_SWARM": "1"},
            )
        self.assertEqual(bypass_cm.exception.error_code, ERROR_CODE_GATE_BYPASS_BLOCKED)

    def test_upload_cl_success_and_presubmit_branches(self) -> None:
        git = FakeGitService()
        git.queue_repo_upload_response(returncode=0, stdout="Upload 测试_🚀_é ok")
        human = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)

        res = upload_cl(
            Path("/tmp/repo"),
            presubmit=True,
            notify="none",
            extra_options=("topic=my-topic", " "),
            git_service=git,
            actor_policy=human,
        )
        self.assertEqual(res["status"], "success")
        self.assertEqual(res["repo_path"], "/tmp/repo")
        self.assertTrue(res["presubmit"])
        self.assertEqual(res["notify"], "NONE")
        self.assertEqual(res["output"], "Upload 测试_🚀_é ok")
        self.assertEqual(git.config_values.get("push.negotiate"), "false")
        self.assertEqual(
            git.repo_upload_calls[0].args,
            (
                "upload",
                ".",
                "--cbr",
                "-y",
                "-o",
                "nokeycheck",
                "-o",
                "notify=NONE",
                "--label",
                "Presubmit-Ready+1",
                "-o",
                "topic=my-topic",
            ),
        )

        # `presubmit=False` omits `--label Presubmit-Ready+1` and uses ProdGitService runner fallback.
        runner2 = FakeProcessRunner()
        runner2.queue_response(returncode=0, stdout="")  # git config push.negotiate
        runner2.queue_response(returncode=0, stdout="No label ok")
        prod_git = ProdGitService(runner2, default_cwd=Path("/tmp/repo2"), actor_policy=human)
        res2 = upload_cl(
            Path("/tmp/repo2"),
            presubmit=False,
            git_service=prod_git,
            actor_policy=human,
        )
        self.assertFalse(res2["presubmit"])
        self.assertEqual(res2["notify"], "OWNER")
        # Call 0 is `git config push.negotiate false`, Call 1 is `repo upload ...`.
        self.assertEqual(
            runner2.calls[0].args, ("git", "config", "push.negotiate", "false")
        )
        self.assertNotIn("--label", runner2.calls[1].args)

    def test_upload_cl_sets_upstream_and_retries(self) -> None:
        git = FakeGitService()
        git.queue_repo_upload_response(
            returncode=1,
            stderr="Run: git branch --set-upstream-to aosp/main",
        )
        git.queue_repo_upload_response(returncode=0, stdout="Upload succeeded")
        res = upload_cl(
            Path("/tmp/repo"),
            presubmit=False,
            git_service=git,
            actor_policy=ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN),
        )
        self.assertEqual(res["status"], "success")
        self.assertIn(
            ("git", "branch", "--set-upstream-to", "aosp/main"),
            git.recorded_commands,
        )
        self.assertEqual(len(git.repo_upload_calls), 2)

    def test_upload_cl_no_verify_advisory_vs_enforce_and_error(self) -> None:
        # ADVISORY allows `--no-verify` retry.
        git_adv = FakeGitService()
        git_adv.queue_repo_upload_response(
            returncode=1, stderr="Use --no-verify to bypass upload hook"
        )
        git_adv.queue_repo_upload_response(returncode=0, stdout="Uploaded with --no-verify")
        advisory = ActorPolicy.for_testing(
            actor_kind=ActorKind.AUTONOMOUS_AGENT,
            state_gate_mode=StateGateMode.ADVISORY,
        )
        res = upload_cl(
            Path("/tmp/repo"),
            git_service=git_adv,
            actor_policy=advisory,
        )
        self.assertEqual(res["status"], "success")
        self.assertEqual(len(git_adv.repo_upload_calls), 2)
        self.assertIn("--no-verify", git_adv.repo_upload_calls[1].args)

        # ENFORCE prohibits `--no-verify` retry and raises RuntimeError.
        git_enf = FakeGitService()
        git_enf.queue_repo_upload_response(
            returncode=1, stderr="Use --no-verify to bypass upload hook"
        )
        enforce = ActorPolicy.for_testing(
            actor_kind=ActorKind.AUTONOMOUS_AGENT,
            state_gate_mode=StateGateMode.ENFORCE,
        )
        with self.assertRaisesRegex(
            RuntimeError,
            r"(?s)repo upload failed.*StateGateMode\.ENFORCE suppressed '--no-verify' retry",
        ):
            upload_cl(
                Path("/tmp/repo"),
                git_service=git_enf,
                actor_policy=enforce,
            )
        self.assertEqual(len(git_enf.repo_upload_calls), 1)

        # Unrecoverable failure raises RuntimeError with exit code and output.
        git_fail = FakeGitService()
        git_fail.queue_repo_upload_response(returncode=2, stderr="network unreachable")
        with self.assertRaisesRegex(RuntimeError, "exit 2"):
            upload_cl(
                Path("/tmp/repo"),
                git_service=git_fail,
                actor_policy=advisory,
            )


if __name__ == "__main__":
    unittest.main()
