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
"""Hermetic unit tests for `core.git_argv*`, `core.git`, and `git_service`."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path, PurePosixPath
import unittest

from clients import git_service
from core import architecture_policies as ap
from core import git as core_git
from core import git_argv
from core.actor_policy import ActorKind, ActorPolicy
from core.errors import AuthError
from core.git_argv import (
    BUILTIN_REPO_SUBCOMMANDS,
    COMMIT_ALL_LONG_FLAGS,
    COMMIT_HELP_LONG_FLAGS,
    COMMIT_OPTIONAL_VALUE_LONG_FLAGS,
    COMMIT_SHORT_BOOL_CHARS,
    COMMIT_SHORT_OPTIONAL_CHARS,
    COMMIT_SHORT_VALUE_CHARS,
    COMMIT_VALUE_LONG_FLAGS,
    CONFIG_QUERY_LONG_FLAGS,
    CONFIG_VALUE_LONG_FLAGS,
    DEFAULT_PUSH_OPTION_POLICY,
    GIT_EARLY_EXIT_QUERY_FLAGS,
    GIT_GLOBAL_VALUE_FLAGS,
    HasPushOptions,
    MAX_GIT_CONFIG_COUNT,
    PROHIBITED_GIT_PLUMBING_SUBCOMMANDS,
    ParsedGitInvocation,
    ParsedPushRefspec,
    ParsedRepoInvocation,
    PushOptionDecision,
    PushOptionPolicy,
    READ_ONLY_GIT_SUBCOMMANDS,
    READ_ONLY_REPO_SUBCOMMANDS,
    REPO_EARLY_EXIT_GLOBALS,
    REPO_VALUE_GLOBALS,
    SAFE_GIT_CONFIG_KEYS,
    SupportsRemoteMutationPolicy,
    UNSAFE_GIT_ENV_VARS,
    extract_command_basename,
    is_safe_git_config_entry,
    normalize_git_config_key,
    parse_git_argv,
    parse_git_config_env,
    parse_push_refspec,
    parse_repo_argv,
    resolve_long_flag_prefix,
    resolve_pure_path,
    validate_push_options_for_actor,
)
from core.git_policy_guard import enforce_git_invocation_policy

REPO_ROOT: Path = Path(__file__).absolute().parents[2]

_EXPECTED_GIT_ARGV_MODULES: tuple[str, ...] = (
    "git_argv.py",
    "git_argv_commit_tables.py",
    "git_argv_config.py",
    "git_argv_policy.py",
    "git_argv_push.py",
    "git_argv_readonly.py",
    "git_argv_repo.py",
    "git_argv_repo_tables.py",
    "git_argv_subcmds.py",
)


@dataclass(frozen=True)
class _FakeActorPolicy:
    """Minimal structural test double implementing `can_mutate_remote`."""

    can_mutate_remote: object


class PureZeroIoAndExportsTest(unittest.TestCase):
    """Verifies purity markers, LOC caps, re-exports, and dependency shape."""

    def test_all_git_argv_modules_pass_pure_zero_io_and_loc_caps(self) -> None:
        core_dir = REPO_ROOT / "src" / "core"
        found = tuple(sorted(p.name for p in core_dir.glob("git_argv*.py")))
        self.assertEqual(found, _EXPECTED_GIT_ARGV_MODULES)
        for name in found:
            with self.subTest(module=name):
                mod_path = core_dir / name
                rel = mod_path.relative_to(REPO_ROOT).as_posix()
                text = mod_path.read_text(encoding="utf-8")
                self.assertIn("__PURE_ZERO_IO__", text, rel)
                io_errs = ap.validate_pure_zero_io_module(text, rel)
                self.assertEqual(io_errs, [], f"{rel}: {io_errs}")
                loc = len(text.splitlines())
                self.assertLessEqual(
                    loc,
                    ap.DEFAULT_MAX_FILE_LOC,
                    f"{rel} exceeded {ap.DEFAULT_MAX_FILE_LOC} LOC ({loc})",
                )
        git_py_loc = len(
            (core_dir / "git.py").read_text(encoding="utf-8").splitlines())
        self.assertLessEqual(
            git_py_loc, ap.OVERSIZED_LEGACY_FILE_MAX_LOC["src/core/git.py"])

    def test_reexports_from_core_git_and_clients_git_service(self) -> None:
        names = (
            "DEFAULT_PUSH_OPTION_POLICY",
            "HasPushOptions",
            "PROHIBITED_GIT_PLUMBING_SUBCOMMANDS",
            "ParsedGitInvocation",
            "ParsedPushRefspec",
            "ParsedRepoInvocation",
            "PushOptionDecision",
            "PushOptionPolicy",
            "SAFE_GIT_CONFIG_KEYS",
            "SupportsRemoteMutationPolicy",
            "parse_git_argv",
            "parse_push_refspec",
            "parse_repo_argv",
            "validate_push_options_for_actor",
        )
        for name in names:
            with self.subTest(symbol=name):
                expected = getattr(git_argv, name)
                self.assertIs(getattr(core_git, name), expected, name)
                self.assertIs(getattr(git_service, name), expected, name)
                self.assertIn(name, git_service.__all__)

    def test_fake_git_service_push_delegates_to_git_argv(self) -> None:
        fake = core_git.FakeGitService(repo_root=Path("/tmp/fake_测试_repo"))
        res = fake.run_git([
            "push",
            "--repo=goog",
            "--push-option=notify=OWNER",
            "-owip",
            "goog",
            "HEAD:refs/for/studio-main",
        ])
        self.assertEqual(res.returncode, 0)
        self.assertEqual(
            fake.pushed_refs[-1],
            ("goog", "HEAD:refs/for/studio-main", ("notify=OWNER", "wip")),
        )
        fake.push_returncode = 1
        fake.push_stderr = "denied"
        fail_res = fake.run_git(["push"])
        self.assertEqual(fail_res.returncode, 1)
        self.assertEqual(fail_res.stderr, "denied")
        self.assertEqual(fake.pushed_refs[-1], ("origin", "HEAD", ()))

    def test_dataclasses_freeze_mutable_sequence_inputs(self) -> None:
        spec = ParsedPushRefspec("HEAD", False, False, "refs/for/main",
                                 ["wip"])  # type: ignore[arg-type]
        self.assertEqual(spec.refspec_options, ("wip",))
        decision = PushOptionDecision(
            allowed=False,
            rejected_options=["submit"],  # type: ignore[arg-type]
            reasons=["no"],  # type: ignore[arg-type]
            inspected_options=["submit"],  # type: ignore[arg-type]
        )
        self.assertIsInstance(decision.rejected_options, tuple)
        inv = ParsedGitInvocation(
            subcommand="status",
            repo_identity_path="/repo",
            push_options=["wip"],  # type: ignore[arg-type]
            positional_args=["a"],  # type: ignore[arg-type]
        )
        self.assertEqual(inv.push_options, ("wip",))
        self.assertEqual(inv.positional_args, ("a",))
        self.assertIsNone(inv.target_remote)
        self.assertIsInstance(inv, HasPushOptions)
        repo_inv = ParsedRepoInvocation(
            subcommand="status",
            command_cwd="/repo",
            projects=["."],  # type: ignore[arg-type]
        )
        self.assertEqual(repo_inv.projects, (".",))
        self.assertIsInstance(repo_inv, HasPushOptions)
        self.assertIsInstance(_FakeActorPolicy(False),
                              SupportsRemoteMutationPolicy)


class PurePathAndConfigPolicyTest(unittest.TestCase):
    """Tests `git_argv_config` path normalization, key allowlist, and env."""

    def test_extract_command_basename(self) -> None:
        cases = (
            ("", ""),
            ("   ", ""),
            ("git", "git"),
            ("/usr/bin/git-push", "git-push"),
            (r"C:\Git\bin\git-send-pack.EXE", "git-send-pack"),
            ("git.exe", "git"),
        )
        for raw, expected in cases:
            with self.subTest(argv0=raw):
                self.assertEqual(extract_command_basename(raw), expected)

    def test_resolve_pure_path_posix_windows_and_utf8(self) -> None:
        cases = (
            ("/a/b", "c/../d", "/a/b/d"),
            ("/a", "../../..", "/"),
            ("/a/b", "/x/./y/..", "/x"),
            ("/a/b", "//foo/bar", "/foo/bar"),
            ("//", "sub/..", "/"),
            ("/work/测试_🚀", "子目录/../源码", "/work/测试_🚀/源码"),
            (PurePosixPath("/tmp/r"), "sub", "/tmp/r/sub"),
            ("", "", "."),
            ("rel/a", "../b", "rel/b"),
            ("rel", "../../up", "../up"),
            ("a", ".", "a"),
            ("a", "..", "."),
            ("/work", "", "/work"),
            (r"C:\work\a", r"..\b", r"C:\work\b"),
            (r"C:\work", r"..\..", "C:\\"),
            (r"C:\work", "", r"C:\work"),
            (r"C:foo", r"..\..", r"C:.."),
            (r"C:", "", r"C:."),
            ("/posix", r"D:\win\sub\..", r"D:\win"),
            (r"\\srv\share\a", r"..\b", r"\\srv\share\b"),
        )
        for base, raw, expected in cases:
            with self.subTest(base=base, raw=raw):
                self.assertEqual(resolve_pure_path(base, raw), expected)
        # Direct helper check covers empty/dot segment skip inside loop.
        from core.git_argv_config import _collapse_dot_segments
        self.assertEqual(
            _collapse_dot_segments(["", ".", "a", "..", "b"], anchored=True),
            ["b"],
        )

    def test_normalize_and_safe_git_config_keys(self) -> None:
        for bad in ("", "nodot", "a\nb.c", "bad!.key", "sec.9bad", "sec..var",
                    "user.name\n"):
            with self.subTest(bad_key=bad):
                self.assertIsNone(normalize_git_config_key(bad))
        self.assertEqual(
            normalize_git_config_key("URL.rpc://googleplex-android/.insteadOf"),
            ("url", "rpc://googleplex-android/", "insteadof"),
        )

        for key in sorted(SAFE_GIT_CONFIG_KEYS):
            with self.subTest(safe_key=key):
                ok, err = is_safe_git_config_entry(key.upper(), "val")
                self.assertTrue(ok, f"{key}: {err}")
        for key, val in (
            ("log.follow", None),
            ("color.ui", "always"),
            ("color.diff.meta", "yellow"),
            ("advice.detachedHead", "false"),
            ("core.pager", ""),
            ("core.pager", "cat"),
            ("url.rpc://googleplex-android/.insteadOf",
             "sso://googleplex-android/"),
        ):
            with self.subTest(key=key, val=val):
                ok, err = is_safe_git_config_entry(key, val)
                self.assertTrue(ok, f"{key}={val!r}: {err}")

        self.assertNotIn("http.extraheader", SAFE_GIT_CONFIG_KEYS)
        for bad_key, bad_val in (
            ("badkey", "1"),
            ("push.pushoption", None),
            ("user.email", None),
            ("user.name", "evil\ninjected"),
            ("color.ui", "always\x00"),
            ("core.pager", None),
            ("core.pager", "less"),
            ("core.pager", "/bin/sh -c id"),
            ("http.extraheader", "Authorization: Bearer tok"),
            ("HTTP.extraHeader", "X-Test: 1"),
            ("diff.external", "/tmp/evil.sh"),
            ("core.fsmonitor", "/tmp/evil.sh"),
            ("core.sshCommand", "ssh -o ProxyCommand=evil"),
            ("credential.helper", "!evil"),
            ("core.askPass", "/tmp/evil"),
            ("protocol.ext.allow", "always"),
            ("core.hooksPath", "/tmp/hooks"),
            ("alias.co", "!evil"),
            ("remote.origin.receivepack", "/tmp/evil"),
            ("url.rpc://googleplex-android/.pushInsteadOf",
             "sso://googleplex-android/"),
            ("url.rpc://googleplex-android/.insteadOf",
             "https://evil.example/"),
            ("url.RPC://googleplex-android/.insteadOf",
             "sso://googleplex-android/"),
            ("url.https://evil.example/.insteadOf",
             "sso://googleplex-android/"),
            ("color.a..meta", "red"),
        ):
            with self.subTest(bad_key=bad_key, bad_val=bad_val):
                ok, err = is_safe_git_config_entry(bad_key, bad_val)
                self.assertFalse(ok)
                self.assertTrue(err)

    def test_parse_git_config_env_validation(self) -> None:
        empty = parse_git_config_env(None)
        self.assertFalse(empty.has_unsafe)
        self.assertEqual(empty.entries, ())

        good = parse_git_config_env({
            "GIT_DIR": ".git",
            "GIT_WORK_TREE": ".",
            "GIT_PAGER": "cat",
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": "url.rpc://googleplex-android/.insteadOf",
            "GIT_CONFIG_VALUE_0": "sso://googleplex-android/",
            "GIT_CONFIG_KEY_1": "push.pushOption",
            "GIT_CONFIG_VALUE_1": "wip",
        })
        self.assertFalse(good.has_unsafe, good.unsafe_reasons)
        self.assertEqual(good.git_dir, ".git")
        self.assertEqual(good.work_tree, ".")
        self.assertEqual(len(good.entries), 2)
        self.assertFalse(parse_git_config_env({"GIT_PAGER": ""}).has_unsafe)
        self.assertFalse(
            parse_git_config_env({
                "GIT_CONFIG_COUNT": "0"
            }).has_unsafe)

        for var in sorted(UNSAFE_GIT_ENV_VARS):
            with self.subTest(unsafe_env=var):
                res = parse_git_config_env({var: "/tmp/evil"})
                self.assertTrue(res.has_unsafe)

        bad_envs = (
            {
                "git_dir": "a",
                "GIT_DIR": "b"
            },
            {
                "GIT_DIR": ""
            },
            {
                "GIT_WORK_TREE": ""
            },
            {
                "GIT_PAGER": "less"
            },
            {
                "GIT_CONFIG_KEY_0": "push.pushoption",
                "GIT_CONFIG_VALUE_0": "submit"
            },
            {
                "GIT_CONFIG_COUNT": "1\n",
                "GIT_CONFIG_KEY_0": "user.name",
                "GIT_CONFIG_VALUE_0": "dev"
            },
            {
                "GIT_CONFIG_COUNT": "abc",
                "GIT_CONFIG_KEY_0": "user.email",
                "GIT_CONFIG_VALUE_0": "x@y"
            },
            {
                "GIT_CONFIG_COUNT": str(MAX_GIT_CONFIG_COUNT + 1),
                "GIT_CONFIG_KEY_0": "user.name",
                "GIT_CONFIG_VALUE_0": "x"
            },
            # Enormous digit string must not trigger int_max_str_digits error.
            {
                "GIT_CONFIG_COUNT": "9" * 5000
            },
            {
                "GIT_CONFIG_COUNT": "01"
            },
            {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "user.name",
                "GIT_CONFIG_VALUE_0": "dev",
                "GIT_CONFIG_KEY_1": "user.email",
                "GIT_CONFIG_VALUE_1": "a@b"
            },
            {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "user.name",
                "GIT_CONFIG_VALUE_0": "dev",
                "GIT_CONFIG_KEY_" + ("9" * 5000): "user.name"
            },
            {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "user.name"
            },
            {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_VALUE_0": "orphan"
            },
            {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "http.extraheader",
                "GIT_CONFIG_VALUE_0": "X-Auth: secret"
            },
        )
        for env in bad_envs:
            with self.subTest(env_keys=sorted(env)):
                self.assertTrue(parse_git_config_env(env).has_unsafe)


class PushRefspecAndOptionPolicyTest(unittest.TestCase):
    """Tests `ParsedPushRefspec` and closed `PushOptionPolicy` allowlist."""

    def test_parse_push_refspec_valid_and_prohibited(self) -> None:
        ok_spec, ok_errs = parse_push_refspec(
            "+HEAD:refs/for/refs/heads/studio-main%wip,topic=测试_🚀,"
            "notify=OWNER")
        self.assertEqual(ok_errs, ())
        self.assertEqual(ok_spec.src_rev, "HEAD")
        self.assertTrue(ok_spec.is_forced)
        self.assertFalse(ok_spec.is_negative)
        self.assertEqual(ok_spec.dst_ref, "refs/for/refs/heads/studio-main")
        self.assertEqual(ok_spec.target_branch, "studio-main")
        self.assertEqual(ok_spec.refspec_options,
                         ("wip", "topic=测试_🚀", "notify=OWNER"))
        self.assertTrue(ok_spec.is_gerrit_for_ref)
        self.assertFalse(ok_spec.is_deletion)
        self.assertFalse(ok_spec.is_prohibited)

        simple, errs = parse_push_refspec("abc123:refs/for/特性-测试_🚀")
        self.assertEqual(errs, ())
        self.assertEqual(simple.target_branch, "特性-测试_🚀")

        trail_pct, p_errs = parse_push_refspec("HEAD:refs/for/main%")
        self.assertEqual(p_errs, ())
        self.assertEqual(trail_pct.refspec_options, ("",))

        del_spec, del_errs = parse_push_refspec(":refs/for/main")
        self.assertTrue(del_errs)
        self.assertTrue(del_spec.is_deletion)
        self.assertTrue(del_spec.is_prohibited)

        bad_cases = (
            "",
            ":",
            "*:",
            "main",
            "+main",
            "^refs/heads/main",
            "^+refs/heads/main",
            "+^HEAD:refs/for/main",
            "^HEAD:refs/for/main",
            "+:refs/for/main",
            "HEAD:",
            "HEAD:main",
            "HEAD:refs/heads/main",
            "HEAD:refs/tags/v1",
            "HEAD:refs/for/",
            "HEAD:refs/for/refs/heads/",
            "HEAD:refs/for/a..b",
            "HEAD:refs/for/a//b",
            "HEAD:refs/for/a/",
            "HEAD:refs/for/a*",
            "HEAD:refs/for/a@{0}",
            "HEAD:refs/for/main.lock",
            "HEAD:refs/for/sub.lock/main",
            "HEAD:refs/for/./main",
            "HEAD:refs/for/a./main",
            "refs/heads/*:refs/for/main",
            "HEAD\x00:refs/for/main",
        )
        for tok in bad_cases:
            with self.subTest(refspec=tok):
                spec, bad_errs = parse_push_refspec(tok)
                self.assertTrue(bad_errs)
                self.assertTrue(spec.is_prohibited)
        non_gerrit, _ = parse_push_refspec("HEAD:refs/heads/main")
        self.assertEqual(non_gerrit.target_branch, "")

    def test_push_option_policy_restricted_and_autonomous(self) -> None:
        allowed_restricted = (
            "wip",
            "private",
            "remove-private",
            "nokeycheck",
            "topic=my-topic",
            "topic=测试_🚀",
            "hashtag=tag1",
            "ht=tag2",
            "r=reviewer@google.com",
            "cc=teammate@google.com",
            "notify=NONE",
            "notify=OWNER",
            "notify=owner",
            "l=Presubmit-Ready+1",
            "label=Presubmit-Ready+1",
        )
        dec = validate_push_options_for_actor(allowed_restricted)
        self.assertTrue(dec.allowed, dec.reasons)
        self.assertFalse(dec.actor_can_mutate_remote)
        self.assertEqual(dec.rejected_options, ())

        rejected_restricted = (
            "",
            " wip",
            "wip\n",
            "submit",
            "publish-comments",
            "ready",
            "m=hello",
            "message=hello",
            "l=Code-Review+1",
            "l=Code-Review+2",
            "label=Verified+1",
            "label=Presubmit-Ready+2",
            "label=Presubmit-Ready-1",
            "attention=alice@google.com",
            "a=alice@google.com",
            "notify=ALL",
            "notify=OWNER_REVIEWERS",
            "notify=UNKNOWN",
            "topic=",
            "hashtag=",
            "ht=",
            "r=",
            "cc=",
            "unknown-flag",
            "custom=1",
        )
        for bad in rejected_restricted:
            with self.subTest(option=bad):
                d = validate_push_options_for_actor(
                    [bad], _FakeActorPolicy(can_mutate_remote=False))
                self.assertFalse(d.allowed)
                self.assertEqual(d.rejected_options, (bad,))

        # Non-bool `can_mutate_remote` fails closed on both policy paths.
        spoof = _FakeActorPolicy(can_mutate_remote="true")
        self.assertFalse(
            validate_push_options_for_actor(["ready"], spoof).allowed)
        self.assertFalse(
            DEFAULT_PUSH_OPTION_POLICY.evaluate(
                ["ready"],
                can_mutate_remote="yes",  # type: ignore[arg-type]
            ).allowed)

        # Bare bool for `actor_policy` raises TypeError per protocol contract.
        with self.assertRaises(TypeError):
            validate_push_options_for_actor(["ready"],
                                            True)  # type: ignore[arg-type]

        auto_ok = validate_push_options_for_actor(
            [
                "m=Fix review comments",
                "ready",
                "publish-comments",
                "l=Code-Review+1",
                "notify=OWNER_REVIEWERS",
                "a=alice",
            ],
            _FakeActorPolicy(can_mutate_remote=True),
        )
        self.assertTrue(auto_ok.allowed, auto_ok.reasons)
        self.assertTrue(auto_ok.actor_can_mutate_remote)

        submit_blocked = validate_push_options_for_actor(
            ["submit", "submit=true"], can_mutate_remote=True)
        self.assertFalse(submit_blocked.allowed)
        self.assertEqual(submit_blocked.rejected_options,
                         ("submit", "submit=true"))
        submit_allowed = validate_push_options_for_actor(
            ["submit"],
            can_mutate_remote=True,
            policy=PushOptionPolicy(block_submit_for_autonomous=False),
        )
        self.assertTrue(submit_allowed.allowed)
        bad_auto = validate_push_options_for_actor(["", "   ", "bad\nopt"],
                                                   can_mutate_remote=True)
        self.assertFalse(bad_auto.allowed)
        self.assertEqual(bad_auto.rejected_options, ("", "   ", "bad\nopt"))

        with self.assertRaises(ValueError):
            validate_push_options_for_actor(["wip"],
                                            _FakeActorPolicy(False),
                                            can_mutate_remote=False)
        with self.assertRaises(TypeError):
            DEFAULT_PUSH_OPTION_POLICY.evaluate_invocation(
                object())  # type: ignore[arg-type]


class GitArgvParserTest(unittest.TestCase):
    """Tests Stage-1 & Stage-2 `git(1)` option and mutability parsing."""

    def test_stage1_globals_precedence_and_attached_forms(self) -> None:
        p_c = parse_git_argv(["-C", "sub", "-C../other", "status"], "/work")
        self.assertEqual(p_c.subcommand, "status")
        self.assertEqual(p_c.repo_identity_path, "/work/other")
        self.assertIsNone(p_c.git_dir_override)
        self.assertFalse(p_c.mutates_head_or_refs)

        p_env = parse_git_argv(["-Cr1", "status"],
                               "/work",
                               env_overrides={
                                   "GIT_DIR": ".git",
                                   "GIT_WORK_TREE": ".",
                               })
        self.assertEqual(p_env.effective_cwd, "/work/r1")
        self.assertEqual(p_env.git_dir_override, "/work/r1/.git")
        self.assertEqual(p_env.work_tree_override, "/work/r1")
        self.assertEqual(p_env.repo_identity_path, "/work/r1/.git")

        p_cli = parse_git_argv(
            ["--git-dir=.custom", "-C", "r2", "--work-tree", "wt", "log"],
            "/work",
            env_overrides={"GIT_DIR": "/ignored/.git"},
        )
        self.assertEqual(p_cli.git_dir_override, "/work/r2/.custom")
        self.assertEqual(p_cli.work_tree_override, "/work/r2/wt")
        self.assertEqual(p_cli.repo_identity_path, "/work/r2/.custom")
        self.assertFalse(p_cli.has_unsafe_config_override)

        p_misc = parse_git_argv(
            [
                "-C",
                "",
                "-p",
                "-P",
                "--no-pager",
                "--bare",
                "--no-replace-objects",
                "--no-lazy-fetch",
                "--no-optional-locks",
                "--no-advice",
                "--literal-pathspecs",
                "--namespace=ns",
                "--attr-source",
                "HEAD",
                "--super-prefix=sp/",
                "--shallow-file",
                "/tmp/shallow",
                "-cpush.pushoption=wip",
                "-c",
                "user.email=dev@google.com",
                "-c",
                "core.pager=cat",
                "status",
            ],
            "/repo/测试_🚀",
        )
        self.assertFalse(p_misc.has_unsafe_config_override,
                         p_misc.unsafe_config_reasons)
        self.assertEqual(p_misc.push_options, ("wip",))
        self.assertEqual(p_misc.user_email_override, "dev@google.com")
        self.assertEqual(p_misc.repo_identity_path, "/repo/测试_🚀")

        self.assertTrue(parse_git_argv([], "/r").is_help_or_query)
        for q_flag in ("-v", "--version", "-h", "--help", "--exec-path",
                       "--html-path", "--man-path", "--info-path",
                       "--list-cmds=main"):
            with self.subTest(query_flag=q_flag):
                pq = parse_git_argv([q_flag, "push"], "/r")
                self.assertEqual(pq.subcommand, "")
                self.assertTrue(pq.is_help_or_query)
                self.assertFalse(pq.mutates_head_or_refs)

        p_email = parse_git_argv(
            ["-c", "user.email=two@g.com", "status"],
            "/r",
            env_overrides={
                "GIT_CONFIG_COUNT": "2",
                "GIT_CONFIG_KEY_0": "user.email",
                "GIT_CONFIG_VALUE_0": "one@g.com",
                "GIT_CONFIG_KEY_1": "push.pushoption",
                "GIT_CONFIG_VALUE_1": "nokeycheck",
            },
        )
        self.assertEqual(p_email.user_email_override, "two@g.com")
        self.assertEqual(p_email.push_options, ("nokeycheck",))
        self.assertFalse(p_email.has_unsafe_config_override)

        p_reset = parse_git_argv([
            "-c", "push.pushoption=submit", "-c", "push.pushoption=", "push",
            "goog", "HEAD:refs/for/studio-main"
        ])
        self.assertEqual(p_reset.push_options, ("submit",))
        self.assertFalse(p_reset.has_unsafe_config_override)
        self.assertFalse(
            DEFAULT_PUSH_OPTION_POLICY.evaluate_invocation(p_reset).allowed)

    def test_stage1_unsafe_and_clamped_help_mutability(self) -> None:
        unsafe_cmds = (
            ["--exec-path=/evil/bin", "status"],
            ["--config-env=user.name=MY_VAR", "status"],
            ["--config-env", "user.name=MY_VAR", "status"],
            ["--config-env"],
            ["--git-dir=", "status"],
            ["--work-tree=", "status"],
            ["-c", "http.extraheader=Auth: x", "status"],
            ["-ccore.fsmonitor=/evil", "log"],
            ["-c", "diff.external=/evil", "diff"],
            ["-c", "core.pager=less", "show"],
            ["-c", "log.follow", "--unknown-global", "log"],
            ["--shallow-file=/tmp/x", "status"],
            ["--", "status"],
            ["-C"],
            ["-c"],
            ["--shallow-file"],
            ["--git-dir"],
            # Early-query tail scanner validates dangling `-c` & overrides.
            ["--help", "-c"],
            ["--help", "-c", "http.extraheader=X", "-ccore.pager=less"],
            ["--version", "--exec-path=/evil"],
            ["--help", "--config-env", "user.name=VAR"],
            ["--help", "--config-env=user.name=VAR"],
            ["--help", "--config-env"],
        )
        for cmd in unsafe_cmds:
            with self.subTest(cmd=cmd):
                p = parse_git_argv(cmd, "/r")
                self.assertTrue(p.has_unsafe_config_override)
                self.assertTrue(p.unsafe_config_reasons)
                self.assertFalse(p.is_help_or_query)
                self.assertTrue(p.mutates_head_or_refs)

        self.assertFalse(
            parse_git_argv(["-c", "log.follow", "log"],
                           "/r").has_unsafe_config_override)
        self.assertEqual(
            parse_git_argv(["-c", "user.name=x", "log"],
                           "/r").mutates_head_or_refs, False)
        p_url = parse_git_argv(
            [
                "-c",
                "url.rpc://googleplex-android/.insteadOf="
                "sso://googleplex-android/",
                "status",
            ],
            "/r",
        )
        self.assertFalse(p_url.has_unsafe_config_override)
        self.assertFalse(p_url.mutates_head_or_refs)

    def test_dashed_argv0_case_insensitive_and_prohibited_plumbing(
            self) -> None:
        for sub in sorted(PROHIBITED_GIT_PLUMBING_SUBCOMMANDS):
            with self.subTest(plumbing=sub):
                p1 = parse_git_argv([sub, "origin", "HEAD"], "/r")
                self.assertTrue(p1.is_prohibited_remote_plumbing)
                self.assertTrue(p1.mutates_head_or_refs)
                # Mixed-case plumbing `git SEND-PACK` must also match.
                p_up = parse_git_argv([sub.upper(), "origin", "HEAD"], "/r")
                self.assertTrue(p_up.is_prohibited_remote_plumbing)
                self.assertTrue(p_up.mutates_head_or_refs)
                p2 = parse_git_argv(
                    ["--help"],
                    "/r",
                    argv0=f"/usr/lib/git-core/git-{sub}",
                )
                self.assertEqual(p2.subcommand, sub)
                self.assertTrue(p2.is_prohibited_remote_plumbing)
                self.assertTrue(p2.mutates_head_or_refs)

        # Mixed-case `git PUSH` and `git Commit` still run dedicated parsers.
        p_push = parse_git_argv(
            ["PUSH", "--exec=/evil", "goog", "HEAD:refs/for/main"], "/r")
        self.assertTrue(p_push.has_unsafe_config_override)
        self.assertEqual(p_push.target_remote, "goog")
        p_commit = parse_git_argv(["COMMIT", "--dry-run", "-m", "-h"], "/r")
        self.assertTrue(p_commit.is_dry_run)
        self.assertTrue(p_commit.mutates_head_or_refs)
        self.assertFalse(p_commit.is_help_or_query)
        # Non-lowercase read-only stays fail-closed `mutates_head_or_refs=True`.
        self.assertTrue(parse_git_argv(["STATUS"], "/r").mutates_head_or_refs)

        p_dash = parse_git_argv(
            ["--porcelain"],
            "/r",
            env_overrides={"GIT_EXEC_PATH": "/evil"},
            argv0="git-status.exe",
        )
        self.assertEqual(p_dash.subcommand, "status")
        self.assertFalse(p_dash.is_prohibited_remote_plumbing)
        self.assertTrue(p_dash.has_unsafe_config_override)
        self.assertTrue(p_dash.mutates_head_or_refs)

    def test_stage2_push_state_machine_and_policy_integration(self) -> None:
        p = parse_git_argv(
            [
                "-c",
                "push.pushOption=nokeycheck",
                "push",
                "goog",
                "HEAD:refs/for/studio-main%wip,topic=t1",
                "+HEAD~1:refs/for/aosp-main%l=Presubmit-Ready+1",
                "-fn",
                "-onotify=OWNER",
                "--push-option=private",
                "--push-option",
                "r=rev@google.com",
                "--force-with-lease",
                "--force-with-lease=ref:abc",
                "--signed",
                "--signed=if-asked",
                "--recurse-submodules=on-demand",
                "--recurse-submodules",
                "check",
                "--no-follow-tags",
                "--no-prune",
                "--no-verify",
                "--verify",
                "--no-verify",
                "--verbose",
                "-4",
                "-6",
                "-quv",
            ],
            "/work",
            env_overrides={
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "push.pushoption",
                "GIT_CONFIG_VALUE_0": "remove-private",
            },
        )
        self.assertEqual(p.subcommand, "push")
        self.assertTrue(p.is_dry_run)
        self.assertTrue(p.no_verify)
        self.assertEqual(p.target_remote, "goog")
        self.assertFalse(p.has_prohibited_push_mode, p.prohibited_push_reasons)
        self.assertFalse(p.has_unsafe_config_override, p.unsafe_config_reasons)
        self.assertEqual(len(p.refspecs), 2)
        self.assertEqual(p.refspecs[1].src_rev, "HEAD~1")
        self.assertTrue(p.refspecs[1].is_forced)
        self.assertEqual(
            p.all_push_options,
            ("remove-private", "nokeycheck", "notify=OWNER", "private",
             "r=rev@google.com", "wip", "topic=t1", "l=Presubmit-Ready+1"),
        )
        self.assertTrue(
            DEFAULT_PUSH_OPTION_POLICY.evaluate_invocation(p).allowed)

        # `-fno <opt>` and attached `-fnom=bad`.
        p2 = parse_git_argv([
            "push", "--dry-run", "--no-dry-run", "--repo=r1", "--no-repo",
            "-fno", "submit", "--", "goog", "HEAD:refs/for/main"
        ])
        self.assertTrue(p2.is_dry_run)
        self.assertIsNone(p2.repo_override)
        self.assertEqual(p2.push_options, ("submit",))
        self.assertFalse(
            DEFAULT_PUSH_OPTION_POLICY.evaluate_invocation(p2).allowed)
        p3 = parse_git_argv(["push", "-fnom=bad", "goog", "HEAD:refs/for/main"])
        self.assertEqual(p3.push_options, ("m=bad",))
        self.assertFalse(
            DEFAULT_PUSH_OPTION_POLICY.evaluate_invocation(p3).allowed)

        # `--receive-pack` and `--exec` (including standalone dangling EOF!).
        for flag_args in (
            ["--receive-pack=/evil", "goog", "HEAD:refs/for/main"],
            ["--receive-pack", "/evil", "goog", "HEAD:refs/for/main"],
            ["--receive-pack"],
            ["--exec=/evil", "goog", "HEAD:refs/for/main"],
            ["--exec", "/evil", "goog", "HEAD:refs/for/main"],
            ["--exec"],
        ):
            with self.subTest(flags=flag_args):
                pu = parse_git_argv(["push", *flag_args])
                self.assertTrue(pu.has_unsafe_config_override)
                self.assertTrue(pu.mutates_head_or_refs)

        p_zero = parse_git_argv(["push", "--repo=goog"])
        self.assertTrue(p_zero.has_prohibited_push_mode)
        self.assertEqual(p_zero.repo_override, "goog")
        self.assertEqual(p_zero.target_remote, "goog")
        self.assertEqual(
            parse_git_argv(["push", "--repo", "goog"]).repo_override, "goog")
        self.assertTrue(
            parse_git_argv(["push", "goog"]).has_prohibited_push_mode)

        for bad_args in (
            ["push", "--all", "goog"],
            ["push", "--branches", "goog"],
            ["push", "--mirror", "goog"],
            ["push", "--tags", "goog"],
            ["push", "--follow-tags", "goog", "HEAD:refs/for/main"],
            ["push", "--prune", "goog", "HEAD:refs/for/main"],
            ["push", "--delete", "goog", "branch"],
            ["push", "-d", "goog", "branch"],
            ["push", "-fd", "goog", "HEAD:refs/for/main"],
            ["push", "-z", "goog", "HEAD:refs/for/main"],
            ["push", "--unknown", "goog", "HEAD:refs/for/main"],
            ["push", "--push-option"],
            ["push", "-o"],
            ["push", "--repo="],
            ["push", "--repo", ""],
            ["push", "--repo"],
            ["push", "--recurse-submodules=bad", "goog", "HEAD:refs/for/main"],
            ["push", "--recurse-submodules"],
            ["push", "--recurse-submodules", "bad", "goog", "HEAD:refs/for/m"],
            ["push", "goog", "HEAD:refs/for/main", ":refs/heads/main"],
            ["push", "goog", "main"],
        ):
            with self.subTest(bad_push=bad_args):
                pb = parse_git_argv(bad_args)
                self.assertTrue(pb.has_prohibited_push_mode)

        for hf in ("-h", "--help"):
            with self.subTest(help_flag=hf):
                ph = parse_git_argv(["push", hf])
                self.assertTrue(ph.is_help_or_query)
                self.assertFalse(ph.mutates_head_or_refs)
                self.assertFalse(ph.has_prohibited_push_mode)

    def test_stage2_commit_subcmd(self) -> None:
        pc = parse_git_argv([
            "commit", "--dry-run", "-am", "msg", "--author", "A <a@b>",
            "--no-verify", "--verify", "-n", "--", "file.py"
        ])
        self.assertTrue(pc.mutates_head_or_refs)
        self.assertTrue(pc.is_dry_run)
        self.assertTrue(pc.no_verify)
        self.assertEqual(pc.positional_args, ("file.py",))

        # `--no-ver` is ambiguous in live Git (`--no-verbose` vs `--no-verify`).
        pc_ambig = parse_git_argv(
            ["commit", "--dry-run", "--no-dry-run", "--no-ver", "-m", "ok"])
        self.assertFalse(pc_ambig.no_verify)

        pc_nodry = parse_git_argv(
            ["commit", "--dry-run", "--no-dry-run", "--no-veri", "-m", "ok"])
        self.assertFalse(pc_nodry.is_dry_run)
        self.assertTrue(pc_nodry.no_verify)

        # Canonical `git commit` long-option table checks (`git 2.56.1`).
        self.assertEqual(len(COMMIT_ALL_LONG_FLAGS), 78)
        self.assertNotIn("--detach", COMMIT_ALL_LONG_FLAGS)
        self.assertNotIn("--no-detach", COMMIT_ALL_LONG_FLAGS)
        self.assertIn("--inter-hunk-context", COMMIT_ALL_LONG_FLAGS)
        self.assertIn("--unified", COMMIT_ALL_LONG_FLAGS)
        self.assertNotIn("--no-inter-hunk-context", COMMIT_ALL_LONG_FLAGS)
        self.assertNotIn("--no-unified", COMMIT_ALL_LONG_FLAGS)
        self.assertEqual(COMMIT_HELP_LONG_FLAGS,
                         frozenset({"--help", "--help-all"}))
        self.assertEqual(COMMIT_OPTIONAL_VALUE_LONG_FLAGS,
                         frozenset({"--gpg-sign", "--untracked-files"}))
        self.assertIn("--trailer", COMMIT_VALUE_LONG_FLAGS)
        self.assertIn("U", COMMIT_SHORT_VALUE_CHARS)
        self.assertEqual(COMMIT_SHORT_OPTIONAL_CHARS, frozenset({"S", "u"}))
        self.assertIn("h", COMMIT_SHORT_BOOL_CHARS)
        # Short option buckets must be pairwise disjoint.
        self.assertFalse(COMMIT_SHORT_BOOL_CHARS & COMMIT_SHORT_VALUE_CHARS)
        self.assertFalse(COMMIT_SHORT_BOOL_CHARS & COMMIT_SHORT_OPTIONAL_CHARS)
        self.assertFalse(COMMIT_SHORT_VALUE_CHARS & COMMIT_SHORT_OPTIONAL_CHARS)
        self.assertIn("--version", GIT_EARLY_EXIT_QUERY_FLAGS)
        self.assertIn("--help", GIT_EARLY_EXIT_QUERY_FLAGS)
        # Verify long-option pairing invariants via public `core.git_argv` sets.
        non_negatable = frozenset({"--inter-hunk-context", "--unified"})
        self.assertTrue(non_negatable.issubset(COMMIT_VALUE_LONG_FLAGS))
        for flag in non_negatable:
            self.assertNotIn(f"--no-{flag[2:]}", COMMIT_ALL_LONG_FLAGS)
        negated = {
            f[len("--no-"):]
            for f in COMMIT_ALL_LONG_FLAGS
            if f.startswith("--no-")
        }
        positive = {
            f[2:]
            for f in COMMIT_ALL_LONG_FLAGS - non_negatable
            if not f.startswith("--no-")
        }
        self.assertEqual(positive, negated)
        self.assertEqual(len(positive), 38)
        self.assertIn("--get", CONFIG_QUERY_LONG_FLAGS)
        self.assertIn("--file", CONFIG_VALUE_LONG_FLAGS)
        self.assertIn("--help", REPO_EARLY_EXIT_GLOBALS)
        self.assertIn("--event-log", REPO_VALUE_GLOBALS)
        self.assertTrue(COMMIT_VALUE_LONG_FLAGS.issubset(COMMIT_ALL_LONG_FLAGS))
        self.assertTrue(
            COMMIT_OPTIONAL_VALUE_LONG_FLAGS.issubset(COMMIT_ALL_LONG_FLAGS))
        self.assertFalse(COMMIT_VALUE_LONG_FLAGS &
                         COMMIT_OPTIONAL_VALUE_LONG_FLAGS)
        self.assertFalse(COMMIT_HELP_LONG_FLAGS & COMMIT_ALL_LONG_FLAGS)
        self.assertEqual(resolve_long_flag_prefix("--mes"), "--message")
        self.assertEqual(resolve_long_flag_prefix("--no-veri"), "--no-verify")
        self.assertIsNone(resolve_long_flag_prefix("--no-ver"))
        self.assertIsNone(resolve_long_flag_prefix("--hel"))
        for bad_help in ("--h", "--he", "--hel"):
            with self.subTest(bad_help=bad_help):
                p_bad = parse_git_argv(["commit", bad_help, "-m", "ok"])
                self.assertFalse(p_bad.is_help_or_query)
                self.assertTrue(p_bad.mutates_head_or_refs)
        self.assertTrue(
            parse_git_argv(["commit", "--help-all"]).is_help_or_query)
        # Unrecognized short flags and boolean `=<val>` clear `is_help_or_query`.
        for bad_opt_argv in (
            ["commit", "-m", "wip", "-X", "-h"],
            ["commit", "--amend=1", "-h"],
            ["commit", "--dry-run=1", "-h"],
        ):
            with self.subTest(bad_opt_argv=bad_opt_argv):
                p_err = parse_git_argv(bad_opt_argv)
                self.assertFalse(p_err.is_help_or_query)
                self.assertTrue(p_err.mutates_head_or_refs)
        # `subcommand_args_index` identifies the slice start after subcommand.
        self.assertEqual(
            parse_git_argv(["-C", "/repo", "commit", "-m",
                            "ok"]).subcommand_args_index, 3)
        self.assertEqual(
            parse_git_argv(["-m", "ok"],
                           argv0="git-commit").subcommand_args_index, 0)
        self.assertIsNone(parse_git_argv(["--version"]).subcommand_args_index)

        # Optional attached short chars (`-S<keyid>`, `-u<mode>`) stop cluster scanning.
        for opt_cluster in ("-Sh", "-Sn", "-uh", "-un"):
            with self.subTest(cluster=opt_cluster):
                p_opt = parse_git_argv(["commit", opt_cluster, "-m", "ok"])
                self.assertFalse(p_opt.is_help_or_query)
                self.assertFalse(p_opt.no_verify)

        # Diff-context value flags consume their separated operand (`-h` is not help).
        for ctx_flag in ("-U", "--unified", "--inter-hunk-context"):
            with self.subTest(ctx_flag=ctx_flag):
                p_ctx = parse_git_argv(["commit", ctx_flag, "-h"])
                self.assertFalse(p_ctx.is_help_or_query)
                self.assertTrue(p_ctx.mutates_head_or_refs)

        # Global value flags include all separated pre-subcommand options, and
        # the renamed long `=`-capable table stays disjoint from `-c`/`-C`.
        from core.git_argv_commit_tables import GIT_LONG_EQ_VALUE_GLOBAL_FLAGS
        self.assertTrue({
            "--attr-source", "--namespace", "--shallow-file", "--super-prefix"
        }.issubset(GIT_GLOBAL_VALUE_FLAGS))
        self.assertEqual(
            GIT_GLOBAL_VALUE_FLAGS - GIT_LONG_EQ_VALUE_GLOBAL_FLAGS,
            frozenset({"-c", "-C", "--shallow-file"}),
        )

        # Unambiguous abbreviated `--mes -h` consumes `-h` as operand (not help).
        pc_abbr = parse_git_argv(["commit", "--mes", "-h"])
        self.assertFalse(pc_abbr.is_help_or_query)
        self.assertTrue(pc_abbr.mutates_head_or_refs)

        # Unrecognized long option suppresses later `-h` help downgrade.
        pc_unk = parse_git_argv(["commit", "--bogus", "-h"])
        self.assertFalse(pc_unk.is_help_or_query)
        self.assertTrue(pc_unk.mutates_head_or_refs)

        self.assertFalse(
            parse_git_argv(["commit", "--amend",
                            "--help"]).mutates_head_or_refs)
        self.assertFalse(parse_git_argv(["commit", "-ah"]).mutates_head_or_refs)
        self.assertTrue(
            parse_git_argv(["commit", "--message=hi", "--",
                            "-h"]).mutates_head_or_refs)

    def test_stage2_readonly_subcmds_and_side_effect_guards(self) -> None:
        for sub in sorted(READ_ONLY_GIT_SUBCOMMANDS):
            with self.subTest(sub=sub):
                pr = parse_git_argv([sub, "--", "file.py"])
                self.assertFalse(pr.mutates_head_or_refs)
                self.assertEqual(pr.positional_args, ("file.py",))
        self.assertTrue(parse_git_argv(["status", "--help"]).is_help_or_query)
        self.assertTrue(parse_git_argv(["version"]).is_help_or_query)
        self.assertFalse(
            parse_git_argv(["status", "--", "-h"]).is_help_or_query)

        # Safe grep / diff context args remain read-only.
        for safe_cmd in (
            ["grep", "-C", "3", "DeviceHub"],
            ["grep", "-e", "-O", "README.md"],
            ["grep", "--threads", "2", "foo"],
            ["grep", "--", "-O"],
            ["diff", "--output-indicator-new=+", "HEAD"],
            ["log", "--grep", "--output", "-n", "1"],
            ["log", "--", "--output=foo"],
        ):
            with self.subTest(safe_cmd=safe_cmd):
                ps = parse_git_argv(safe_cmd)
                self.assertFalse(ps.has_unsafe_config_override)
                self.assertFalse(ps.mutates_head_or_refs)

        # Grep pager execution and diff/log/show output write or ext-diff fail.
        for unsafe_cmd in (
            ["grep", "-O", "foo"],
            ["grep", "-nO", "foo"],
            ["grep", "-O/bin/sh", "foo"],
            ["grep", "--open-files-in-pager", "foo"],
            ["grep", "--open-files-in-pager=sh", "foo"],
            ["diff", "--output=/tmp/out.patch"],
            ["diff", "--output", "/tmp/out.patch"],
            ["diff-tree", "--ext-diff", "HEAD"],
            ["log", "--output=/tmp/x"],
            ["show", "--ext-diff", "HEAD"],
        ):
            with self.subTest(unsafe_cmd=unsafe_cmd):
                pu = parse_git_argv(unsafe_cmd)
                self.assertTrue(pu.has_unsafe_config_override)
                self.assertTrue(pu.mutates_head_or_refs)

    def test_stage2_config_subcmd(self) -> None:
        for ro_cfg in (
            ["config", "--get", "user.name"],
            ["config", "--list"],
            ["config", "-l"],
            ["config", "-zl"],
            ["config", "--local", "--file=/tmp/c", "--get-all", "k"],
            ["config", "--file", "/tmp/c", "--get-all", "k"],
            ["config", "-f", "/tmp/c", "-l"],
            ["config", "-flocal.cfg", "--get", "user.name"],
            ["config", "-h"],
            ["config", "--help"],
        ):
            with self.subTest(ro=ro_cfg):
                self.assertFalse(parse_git_argv(ro_cfg).mutates_head_or_refs)
        for wr_cfg in (
            ["config", "user.name", "Alice"],
            ["config", "--unset", "user.name"],
            ["config", "--list", "--unset", "user.name"],
            ["config", "-le"],
            ["config", "-x"],
            ["config", "-f"],
                # `[106]`: attached `-f<path>` with `'l'` must NOT match `-l`.
            ["config", "-flocal.cfg", "user.name", "evil"],
                # `[106]`: clustered `-zf --list` consumes `--list` as filename!
            ["config", "-zf", "--list", "user.name", "evil"],
                # `[105]`: `--comment -h` consumes `-h` as operand, NOT help!
            ["config", "--comment", "-h", "user.name", "Alice"],
            ["config", "-f", "-h", "user.name", "Alice"],
            ["config", "--comment=x", "--list"],
            ["config", "--", "--list"],
        ):
            with self.subTest(wr=wr_cfg):
                self.assertTrue(parse_git_argv(wr_cfg).mutates_head_or_refs)

    def test_stage2_remote_subcmd(self) -> None:
        for ro_rem in (["remote"], ["remote", "-v"], ["remote", "--verbose"],
                       ["remote", "get-url", "--push",
                        "origin"], ["remote", "--help"]):
            with self.subTest(ro=ro_rem):
                self.assertFalse(parse_git_argv(ro_rem).mutates_head_or_refs)
        for wr_rem in (["remote", "add", "o",
                        "u"], ["remote", "add", "o",
                               "-h"], ["remote", "show",
                                       "o"], ["remote", "--unknown"],
                       ["remote", "--", "add", "o", "u"]):
            with self.subTest(wr=wr_rem):
                self.assertTrue(parse_git_argv(wr_rem).mutates_head_or_refs)

    def test_stage2_branch_subcmd(self) -> None:
        for ro_br in (
            ["branch"],
            ["branch", "-a", "-vv"],
            ["branch", "--list", "feat*"],
            ["branch", "-l", "feat*"],
            ["branch", "--show-current"],
            ["branch", "--format=%(refname)", "--sort", "refname"],
            ["branch", "--merged", "HEAD"],
            ["branch", "--merged"],
            ["branch", "--all", "--remotes"],
            ["branch", "--color", "--column", "--abbrev"],
            ["branch", "--color=always", "--column=dense", "--abbrev=7"],
            ["branch", "-h"],
            ["branch", "--help"],
        ):
            with self.subTest(ro=ro_br):
                self.assertFalse(parse_git_argv(ro_br).mutates_head_or_refs)
        for wr_br in (
            ["branch", "new-branch"],
            ["branch", "--color", "new-branch"],
            ["branch", "--column", "new-branch"],
            ["branch", "--abbrev", "new-branch"],
            ["branch", "--format", "-h", "new-branch"],
            ["branch", "-m", "-h"],
            ["branch", "-f", "feat"],
            ["branch", "-d", "old"],
            ["branch", "--set-upstream-to=o/m"],
            ["branch", "--sort"],
            ["branch", "--", "name"],
            ["branch", "--unknown"],
        ):
            with self.subTest(wr=wr_br):
                self.assertTrue(parse_git_argv(wr_br).mutates_head_or_refs)

    def test_stage2_checkout_and_restore_subcmds(self) -> None:
        for ro_co in (
            ["checkout", "--", "README.md"],
            ["checkout", "HEAD", "--", "a.py", "测试.py"],
            ["checkout", "-fq", "--ours", "HEAD~1", "--", "README.md"],
            ["checkout", "-h"],
        ):
            with self.subTest(ro_co=ro_co):
                self.assertFalse(parse_git_argv(ro_co).mutates_head_or_refs)
        for wr_co in (
            ["checkout", "main"],
            ["checkout", "--"],
            ["checkout", "-b", "-h"],
            ["checkout", "-b", "feat", "--", "a.py"],
            ["checkout", "-B", "feat", "--", "a.py"],
            ["checkout", "--orphan", "feat", "--", "a.py"],
            ["checkout", "--detach", "--", "a.py"],
            ["checkout", "a", "b", "--", "c"],
            ["checkout", "-z", "--", "a.py"],
        ):
            with self.subTest(wr_co=wr_co):
                self.assertTrue(parse_git_argv(wr_co).mutates_head_or_refs)

        for ro_rs in (
            ["restore", "README.md"],
            ["restore", "--worktree", "--", "README.md"],
            ["restore", "-W", "-s", "HEAD~1", "README.md"],
            ["restore", "-sHEAD", "README.md"],
            ["restore", "--source=HEAD~1", "README.md"],
            ["restore", "--source", "HEAD", "README.md"],
            ["restore", "--pathspec-from-file=paths.txt"],
            ["restore", "--pathspec-from-file", "paths.txt"],
            ["restore", "-h"],
            ["restore", "--help"],
        ):
            with self.subTest(ro_rs=ro_rs):
                self.assertFalse(parse_git_argv(ro_rs).mutates_head_or_refs)
        for wr_rs in (
            ["restore"],
            ["restore", "--staged", "README.md"],
            ["restore", "--staged", "--help"],
            ["restore", "-S", "README.md"],
            ["restore", "-WS", "README.md"],
            ["restore", "-b", "feat", "README.md"],
            ["restore", "--orphan", "feat"],
            ["restore", "--detach", "README.md"],
            ["restore", "-s"],
            ["restore", "--source", "-h"],
            ["restore", "--unknown", "README.md"],
        ):
            with self.subTest(wr_rs=wr_rs):
                self.assertTrue(parse_git_argv(wr_rs).mutates_head_or_refs)

    def test_stage2_fallback_mutating_subcmds_require_standalone_help(
        self,) -> None:
        for mut in ("rebase", "reset", "cherry-pick", "merge", "pull", "am",
                    "revert", "fetch", "replace", "notes", "stash", "worktree",
                    "tag", "update-ref", "custom-alias"):
            with self.subTest(mut=mut):
                self.assertTrue(parse_git_argv([mut]).mutates_head_or_refs)
        # Option operand `-h` must NOT trigger help classification.
        for trapped in (["tag", "-m", "-h",
                         "v1"], ["merge", "-m", "-h",
                                 "foo"], ["rebase", "-x",
                                          "-h"], ["stash", "push", "-m", "-h"]):
            with self.subTest(trapped=trapped):
                p = parse_git_argv(trapped)
                self.assertFalse(p.is_help_or_query)
                self.assertTrue(p.mutates_head_or_refs)
        self.assertFalse(
            parse_git_argv(["rebase", "--help"]).mutates_head_or_refs)


class RepoArgvParserTest(unittest.TestCase):
    """Tests `parse_repo_argv` global & `upload` option state machines."""

    def test_repo_globals_and_unknown_aliases(self) -> None:
        self.assertTrue(parse_repo_argv([], "/ws/测试_🚀").is_help_or_query)
        for gf in ("-h", "--help", "--help-all", "--version",
                   "--show-toplevel"):
            with self.subTest(global_flag=gf):
                r = parse_repo_argv([gf, "upload", "."], "/ws")
                self.assertEqual(r.subcommand, "")
                self.assertTrue(r.is_help_or_query)
                self.assertFalse(r.mutates_head_or_refs)

        self.assertTrue(parse_repo_argv(["-ph"], "/ws").is_help_or_query)

        r_up = parse_repo_argv(
            [
                "-p",
                "--no-pager",
                "--trace",
                "--trace-to-stderr",
                "--trace-python",
                "--time",
                "--color=always",
                "--event-log=/tmp/ev.json",
                "--git-trace2-event-log",
                "/tmp/t2",
                "--submanifest-path",
                "sub/a",
                "-pp",
                "upload",
                "--cbr",
                "-y",
                ".",
            ],
            "/ws",
        )
        self.assertEqual(r_up.subcommand, "upload")
        self.assertEqual(r_up.submanifest_path, "sub/a")
        self.assertTrue(r_up.is_current_branch)
        self.assertTrue(r_up.yes)
        self.assertEqual(r_up.projects, (".",))
        self.assertFalse(r_up.has_unknown_flag_or_alias, r_up.unknown_reasons)

        r_sub_eq = parse_repo_argv(
            ["--color", "never", "--submanifest-path=m1", "status"], "/ws")
        self.assertEqual(r_sub_eq.submanifest_path, "m1")
        self.assertFalse(r_sub_eq.mutates_head_or_refs)

        for bad_args in (
            ["--color=rainbow", "upload"],
            ["--color", "rainbow", "upload"],
            ["--color"],
            ["--unknown-global", "upload"],
            ["--", "upload"],
            ["up-alias", "."],
        ):
            with self.subTest(bad_args=bad_args):
                rb = parse_repo_argv(bad_args, "/ws")
                self.assertTrue(rb.has_unknown_flag_or_alias)
                self.assertTrue(rb.mutates_head_or_refs)

    def test_repo_upload_options_and_push_option_policy(self) -> None:
        canonical = parse_repo_argv([
            "upload", ".", "--cbr", "-y", "-o", "nokeycheck", "-o",
            "notify=OWNER", "--label", "Presubmit-Ready+1"
        ])
        self.assertFalse(canonical.has_unknown_flag_or_alias)
        self.assertTrue(
            DEFAULT_PUSH_OPTION_POLICY.evaluate_invocation(canonical).allowed)

        rich = parse_repo_argv([
            "upload",
            "--topic=测试_🚀",
            "--hashtag",
            "h1, h2",
            "--ht=h3",
            "--htb",
            "-t",
            "--topic-branch",
            "--re",
            "alice@google.com, bob@google.com",
            "--cc=carol@google.com",
            "--br=feat",
            "--branch",
            "feat2",
            "-Drefs/heads/studio-main",
            "-j4",
            "--no-emails",
            "--wip",
            "--private",
            "--no-verify",
            "--ignore-hooks",
            "--no-cert-checks",
            "--dry-run",
            "--current-branch",
            "--no-current-branch",
            "--verbose",
            "-vq",
            "-o",
            "wip",
            "-owip",
            "--push-option=nokeycheck",
            "-lPresubmit-Ready+1",
            "--",
            "-dash-proj",
            "hardware/google/aemu_测试_🚀",
        ])
        self.assertFalse(rich.has_unknown_flag_or_alias, rich.unknown_reasons)
        self.assertEqual(rich.topic, "测试_🚀")
        self.assertEqual(rich.hashtags, ("h1", "h2", "h3"))
        self.assertEqual(rich.reviewers, ("alice@google.com", "bob@google.com"))
        self.assertEqual(rich.cc, ("carol@google.com",))
        self.assertEqual(rich.branch_override, "feat2")
        self.assertEqual(rich.dest_branch, "refs/heads/studio-main")
        self.assertEqual(rich.jobs, "4")
        self.assertFalse(rich.is_current_branch)
        self.assertTrue(rich.no_emails)
        self.assertTrue(rich.is_wip)
        self.assertTrue(rich.is_private)
        self.assertTrue(rich.bypass_hooks)
        self.assertTrue(rich.ignore_hooks)
        self.assertTrue(rich.no_cert_checks)
        self.assertTrue(rich.is_dry_run)
        self.assertEqual(rich.projects,
                         ("-dash-proj", "hardware/google/aemu_测试_🚀"))
        self.assertTrue(
            DEFAULT_PUSH_OPTION_POLICY.evaluate_invocation(rich).allowed)

        # Blocked push options under `not can_mutate_remote`.
        for args_list, expected_tok in (
            (["upload", "--label", "Code-Review+2",
              "."], "label=Code-Review+2"),
            (["upload", "-l", "Presubmit-Ready+1,Verified+1",
              "."], "label=Verified+1"),
            (["upload", "--label", "", "."], "label="),
            (["upload", "--label", " \n ", "."], "label=\n"),
            (["upload", "--label", "Presubmit-Ready+1\n",
              "."], "label=Presubmit-Ready+1\n"),
            (["upload", "--label", "   ", "."], "label=   "),
            (["upload", "--pd", "patchset note", "."], "m=patchset note"),
            (["upload", "--ready", "."], "ready"),
            (["upload", "-ry", "."], "ready"),
            (["upload", "-o", "publish-comments", "."], "publish-comments"),
            (["upload", "-o", "notify=ALL", "."], "notify=ALL"),
            (["upload", "-o", "submit", "."], "submit"),
        ):
            with self.subTest(upload_args=args_list):
                parsed = parse_repo_argv(args_list)
                dec = DEFAULT_PUSH_OPTION_POLICY.evaluate_invocation(parsed)
                self.assertFalse(dec.allowed)
                self.assertIn(expected_tok, dec.rejected_options)

    def test_repo_upload_dest_topic_and_delimiter_smuggling(self) -> None:
        # `[103]` `-D`/`--dest` magic refspec `%` smuggling fails closed for BOTH
        # restricted and autonomous actors (`submit` blocked in both!).
        smuggled_dest = parse_repo_argv(
            ["upload", "-D", "main%submit,l=Code-Review+2,ready", "."])
        self.assertTrue(smuggled_dest.has_unknown_flag_or_alias)
        self.assertIn("submit", smuggled_dest.normalized_push_options)
        self.assertIn("l=Code-Review+2", smuggled_dest.normalized_push_options)
        self.assertFalse(
            DEFAULT_PUSH_OPTION_POLICY.evaluate_invocation(
                smuggled_dest).allowed)
        self.assertFalse(
            DEFAULT_PUSH_OPTION_POLICY.evaluate_invocation(
                smuggled_dest, can_mutate_remote=True).allowed)

        for bad_dest in ("", "main..other", "main*", "a b", "main.lock",
                         "main@{0}", "a/./b"):
            with self.subTest(bad_dest=bad_dest):
                p = parse_repo_argv(["upload", "--dest", bad_dest, "."])
                self.assertTrue(p.has_unknown_flag_or_alias)

        # `[104]` `--topic` comma and `%` smuggling fails closed for BOTH actors.
        for bad_topic in (
                "t1,submit,l=Code-Review+2",
                "t1%submit",
                "t1%ready,submit",
        ):
            with self.subTest(bad_topic=bad_topic):
                p = parse_repo_argv(["upload", f"--topic={bad_topic}", "."])
                self.assertTrue(p.has_unknown_flag_or_alias)
                self.assertFalse(
                    DEFAULT_PUSH_OPTION_POLICY.evaluate_invocation(p).allowed)
                self.assertFalse(
                    DEFAULT_PUSH_OPTION_POLICY.evaluate_invocation(
                        p, can_mutate_remote=True).allowed)

        # `%` smuggling inside hashtag/reviewer/cc entries is also caught.
        p_ht = parse_repo_argv(["upload", "--hashtag", "h1%submit", "."])
        self.assertTrue(p_ht.has_unknown_flag_or_alias)
        self.assertIn("submit", p_ht.normalized_push_options)
        self.assertFalse(
            DEFAULT_PUSH_OPTION_POLICY.evaluate_invocation(
                p_ht, can_mutate_remote=True).allowed)

        # Standalone unknown / missing upload flags fail closed.
        for bad in (
            ["upload", "--bogus=1"],
            ["upload", "--bogus"],
            ["upload", "--topic"],
            ["upload", "-o"],
            ["upload", "-cZ"],
        ):
            with self.subTest(bad_flag=bad):
                pb = parse_repo_argv(bad)
                self.assertTrue(pb.has_unknown_flag_or_alias)

    def test_repo_subcommands_mutability_and_standalone_help(self) -> None:
        self.assertTrue(parse_repo_argv(["upload", "-h"]).is_help_or_query)
        self.assertFalse(
            parse_repo_argv(["upload", "--help"]).mutates_head_or_refs)
        for sub in sorted(BUILTIN_REPO_SUBCOMMANDS):
            if sub == "upload":
                continue
            with self.subTest(sub=sub):
                r = parse_repo_argv([sub, "proj"])
                expected_mut = sub not in READ_ONLY_REPO_SUBCOMMANDS
                self.assertEqual(r.mutates_head_or_refs, expected_mut)
        # Unmodeled fallback subcommand only treats standalone `-h`/`--help`.
        self.assertTrue(
            parse_repo_argv(["forall", "-c", "-h"]).mutates_head_or_refs)
        self.assertFalse(
            parse_repo_argv(["sync", "--help"]).mutates_head_or_refs)

    def test_evaluate_invocation_rejects_parser_errors_and_prefixes(
        self,) -> None:
        # Abbreviated flags & non-submit delimiter smuggling fail closed
        # for BOTH restricted and autonomous actors.
        for raw_args in (
            ["upload", "--la=Code-Review+2", "."],
            ["upload", "-D", "main%l=Code-Review+2,ready", "."],
            ["upload", "-D", "main%wip", "."],
        ):
            with self.subTest(repo_args=raw_args):
                inv = parse_repo_argv(raw_args)
                for auto in (False, True):
                    dec = DEFAULT_PUSH_OPTION_POLICY.evaluate_invocation(
                        inv, can_mutate_remote=auto)
                    self.assertFalse(dec.allowed)
                    self.assertTrue(dec.reasons)

        git_cases = (
            ["push", "--push-opt=submit", "goog", "HEAD:refs/for/studio-main"],
            ["-c", "core.pager=evil", "push", "goog",
             "HEAD:refs/for/studio-main"],
            ["send-pack", "goog", "HEAD:refs/for/studio-main"],
            ["push", "goog", "main"],
        )
        for g_args in git_cases:
            with self.subTest(git_args=g_args):
                ginv = parse_git_argv(g_args)
                for auto in (False, True):
                    dec = DEFAULT_PUSH_OPTION_POLICY.evaluate_invocation(
                        ginv, can_mutate_remote=auto)
                    self.assertFalse(dec.allowed)
                    self.assertTrue(dec.reasons)

        # Fallback flag-only objects (empty reason tuples) still fail closed.
        class _FakeBadInv:
            all_push_options: tuple[str, ...] = ("wip",)

            def __init__(self, **kw: object) -> None:
                self.__dict__.update(kw)

        for flag in ("has_unsafe_config_override", "has_prohibited_push_mode",
                     "has_unknown_flag_or_alias",
                     "is_prohibited_remote_plumbing"):
            with self.subTest(flag=flag):
                stub = _FakeBadInv(**{flag: True, "unsafe_config_reasons": ""})
                dec = DEFAULT_PUSH_OPTION_POLICY.evaluate_invocation(
                    stub, can_mutate_remote=True)
                self.assertFalse(dec.allowed)
                self.assertTrue(dec.reasons)

    def test_readonly_grep_abbreviated_pager_and_diff_inline_flags(
        self,) -> None:
        # `git grep` unambiguous prefixes starting at `--op`.
        for tok in ("--op=sh -c id", "--ope", "--open-files-in-p=vim"):
            with self.subTest(grep_tok=tok):
                g = parse_git_argv(["grep", tok, "pat"])
                self.assertTrue(g.has_unsafe_config_override)
                self.assertTrue(g.mutates_head_or_refs)
        # `--or` stays safe (does not start with `--op`).
        safe_grep = parse_git_argv(["grep", "-e", "a", "--or", "-e", "b"])
        self.assertFalse(safe_grep.has_unsafe_config_override)
        self.assertFalse(safe_grep.mutates_head_or_refs)

        # Bare `-U`, `--pretty`, `--format`, and `diff` `-L`/`-n` do not eat
        # a following `--output=` or `--ext-diff`.
        for cmd in (
            ["diff", "-U", "--output=/tmp/out.patch"],
            ["diff", "-L", "--output=/tmp/out.patch"],
            ["diff", "-n", "--ext-diff"],
            ["diff", "--author", "--output=/tmp/out.patch"],
            ["log", "--pretty", "--output=/tmp/out.patch"],
            ["log", "--format", "--ext-diff"],
            ["show", "--pretty", "--output=/tmp/out.patch"],
        ):
            with self.subTest(cmd=cmd):
                res = parse_git_argv(cmd)
                self.assertTrue(res.has_unsafe_config_override)
                self.assertTrue(res.mutates_head_or_refs)

        # On `log`/`show`, `-L <range>` stays a 2-token option.
        safe_log = parse_git_argv(["log", "-L", "1,2:foo.py"])
        self.assertFalse(safe_log.has_unsafe_config_override)
        self.assertFalse(safe_log.mutates_head_or_refs)

    def test_git_policy_guard_handles_extra_global_and_commit_short_opts(
        self,) -> None:
        human = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
        bot_email = "groupagent-readability@google.com"
        for prefix in (
            ["--shallow-file", "/tmp/shallow"],
            ["--namespace", "ns"],
            ["--attr-source", "HEAD"],
            ["-C", "/tmp/repo"],
        ):
            for opt_args in (
                ["-Sm"],
                ["-SF"],
                ["-um"],
                ["-U", "3"],
            ):
                with self.subTest(prefix=prefix, opt_args=opt_args):
                    with self.assertRaises(AuthError):
                        enforce_git_invocation_policy(
                            [
                                *prefix,
                                "commit",
                                *opt_args,
                                f"--author={bot_email}",
                                "-m",
                                "hi",
                            ],
                            actor_policy=human,
                            env={},
                        )


if __name__ == "__main__":
    unittest.main()
