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
"""Hermetic unit tests for `core.actor_policy` (`:emu_core`).

Uses real temporary filesystem fixtures via `CredentialProbeRoots.for_testing`
and injectable `uid_provider` / `uid_lookup` callables (zero blanket `os.path`
or `builtins.open` mocks).
"""

from __future__ import annotations

from dataclasses import FrozenInstanceError
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core.actor_credentials import (
    CredentialEvidence,
    CredentialProbeRoots,
    ENV_LOAS2_CORP_CREDENTIALS,
    ENV_LOAS2_PROD_CREDENTIALS,
    probe_credentials,
)
from core.actor_policy import (
    ActorKind,
    ActorPolicy,
    ENG_ROLE_AGENT_PREFIXES,
    ENV_ALLOW_REVIEW_FINDINGS,
    ENV_DISABLE_REMOTE_MUTATION,
    ENV_ENFORCE_FORMAL_STATE_GATE,
    ENV_SKIP_REVIEW_SWARM,
    ENV_STAGE0_ONLY_MAX_CODE_LINES,
    ERROR_CODE_GATE_BYPASS_BLOCKED,
    ERROR_CODE_POLICY_DENIED,
    HostUidClassification,
    PrePushHook,
    PrincipalResolution,
    ROLE_AGENT_PREFIXES,
    StateGateMode,
    default_lookup_uid_name,
    default_uid_provider,
    find_blocked_gate_bypasses,
    is_engineering_agent_principal,
    is_role_agent_principal,
    normalize_principal_name,
    resolve_actor_policy,
    resolve_host_principal,
    validate_no_gate_bypass,
)
from core.errors import AuthError, ExecutionError, UsageError
from core.git_argv import (
    DEFAULT_PUSH_OPTION_POLICY,
    SupportsRemoteMutationPolicy,
    parse_git_argv,
    validate_push_options_for_actor,
)


def _write_file(path: Path, content: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _write_gitcookie_line(
    host: str,
    principal: str,
    token: str = "SUPER_SECRET_TOKEN_SHOULD_NEVER_BE_STORED",
    *,
    domain: str = "google.com",
    httponly: bool = False,
) -> str:
    prefix = "#HttpOnly_" if httponly else ""
    return (f"{prefix}{host}\tFALSE\t/\tTRUE\t2147483647\to\t"
            f"git-{principal}.{domain}={token}\n")


class PrincipalNormalizationTest(unittest.TestCase):
    """Tests `normalize_principal_name` and role prefix predicates."""

    def test_role_prefix_constants_and_predicates(self) -> None:
        self.assertEqual(ROLE_AGENT_PREFIXES, ("groupagent-", "corpagent-"))
        self.assertEqual(ENG_ROLE_AGENT_PREFIXES,
                         ("groupagent-", "corpagent-eng-"))

        self.assertTrue(
            is_role_agent_principal("groupagent-android-emulator@google.com"))
        self.assertTrue(
            is_role_agent_principal("  CORPAGENT-ENG-ALICE@google.com "))
        self.assertTrue(is_role_agent_principal("corpagent-lean-bot"))
        self.assertFalse(is_role_agent_principal("corakwue@google.com"))
        self.assertFalse(is_role_agent_principal("zamm_agent"))
        self.assertFalse(is_role_agent_principal(None))
        self.assertFalse(is_role_agent_principal(""))

        self.assertTrue(
            is_engineering_agent_principal("groupagent-android-emulator"))
        self.assertTrue(
            is_engineering_agent_principal("corpagent-eng-corakwue@google.com"))
        self.assertFalse(is_engineering_agent_principal("corpagent-lean-bot"))
        self.assertFalse(is_engineering_agent_principal("corakwue"))

    def test_normalize_handles_domains_slashes_and_rejects_bad_chars(
        self,) -> None:
        self.assertEqual(normalize_principal_name("CORP\\Alice@google.com"),
                         "alice")
        self.assertEqual(normalize_principal_name("bob.smith_1-2"),
                         "bob.smith_1-2")
        for bad in (None, "", "   ", "a/b", "a\nb", "a\x00b", "a\x7fb", "a\tb",
                    "-leading", ".", "..", "测试_🚀"):
            self.assertEqual(normalize_principal_name(bad), "", f"bad={bad!r}")

    def test_default_uid_helpers_handle_boundaries(self) -> None:
        self.assertIsNone(default_lookup_uid_name(-1))
        self.assertIsNone(default_lookup_uid_name(2**31 - 1))
        uid, name = default_uid_provider()
        if hasattr(os, "getuid"):
            self.assertEqual(uid, os.getuid())
            self.assertTrue(name is None or isinstance(name, str))
        with patch.object(os,
                          "getuid",
                          side_effect=OSError("blocked"),
                          create=True):
            self.assertEqual(default_uid_provider(), (None, None))


class HostPrincipalResolutionTest(unittest.TestCase):
    """Tests 3-way `HostUidClassification` partitioning and `SUDO_UID`."""

    def test_verified_unprivileged_human_and_ignores_mutable_env(self) -> None:
        res = resolve_host_principal(
            env={
                "USER": "groupagent-android-emulator",
                "LOGNAME": "corpagent-eng-alice",
                "USERNAME": "groupagent-spoof",
                "SUDO_UID": "   ",
            },
            uid_provider=lambda: (500, "alice"),
        )
        self.assertEqual(res.classification,
                         HostUidClassification.VERIFIED_UNPRIVILEGED_HUMAN)
        self.assertEqual(res.principal_name, "alice")
        self.assertEqual(res.email, "alice@google.com")
        self.assertTrue(res.is_verified_human)
        self.assertFalse(res.is_role_agent)
        self.assertFalse(res.is_engineering_agent)

    def test_verified_role_agent_accepts_any_positive_uid(self) -> None:
        res_grp = resolve_host_principal(
            env={},
            uid_provider=lambda: (150, "groupagent-android-emulator"),
        )
        self.assertEqual(res_grp.classification,
                         HostUidClassification.VERIFIED_ROLE_AGENT)
        self.assertEqual(res_grp.principal_name, "groupagent-android-emulator")
        self.assertTrue(res_grp.is_role_agent)
        self.assertTrue(res_grp.is_engineering_agent)
        self.assertFalse(res_grp.is_verified_human)

        res_other = resolve_host_principal(
            env={},
            uid_provider=lambda: (2002, "corpagent-lean-helper"),
        )
        self.assertEqual(res_other.classification,
                         HostUidClassification.VERIFIED_ROLE_AGENT)
        self.assertTrue(res_other.is_role_agent)
        self.assertFalse(res_other.is_engineering_agent)

    def test_privileged_or_ambiguous_cases_fail_closed(self) -> None:
        cases = [
            (0, "root"),
            (0, "groupagent-root"),
            (-1, "alice"),
            (1, "daemon"),
            (499, "sysacct"),
            (65534, "nobody"),
            (65534, "nfsnobody"),
            (1000, "root"),
            (None, None),
            (1000, None),
            (1000, ""),
            (1000, "alice@google.com"),
            (1000, "CORP\\alice"),
            (1000, "bad/name"),
            (1000, "bad\nname"),
            (1000, ".."),
            (True, "alice"),
        ]
        for raw_uid, raw_name in cases:
            res = resolve_host_principal(
                env={},
                uid_provider=lambda u=raw_uid, n=raw_name:
                (u, n),  # type: ignore[misc]
            )
            self.assertEqual(
                res.classification,
                HostUidClassification.PRIVILEGED_OR_AMBIGUOUS,
                f"Expected ambiguous for ({raw_uid!r}, {raw_name!r})",
            )
            self.assertIsNone(res.principal_name)
            self.assertIsNone(res.email)
            self.assertFalse(res.is_verified_human)
            self.assertFalse(res.is_role_agent)

    def test_uid_provider_exceptions_fail_closed(self) -> None:
        for exc in (ImportError("win"), AttributeError("getuid"), KeyError(99),
                    OSError("io"), ValueError("bad")):

            def _boom(e: BaseException = exc) -> tuple[int | None, str | None]:
                raise e

            res = resolve_host_principal(env={}, uid_provider=_boom)
            self.assertEqual(res.classification,
                             HostUidClassification.PRIVILEGED_OR_AMBIGUOUS)
            self.assertIsNone(res.uid)
            self.assertIsNone(res.kernel_username)

    def test_sudo_uid_parsing_and_lookup_errors(self) -> None:
        res_ok = resolve_host_principal(
            env={"SUDO_UID": "2000"},
            uid_provider=lambda: (0, "root"),
            uid_lookup=lambda u: "groupagent-android-emulator"
            if u == 2000 else None,
        )
        self.assertEqual(res_ok.classification,
                         HostUidClassification.PRIVILEGED_OR_AMBIGUOUS)
        self.assertEqual(res_ok.sudo_uid, "2000")
        self.assertEqual(res_ok.sudo_username, "groupagent-android-emulator")
        self.assertFalse(res_ok.sudo_uid_malformed)

        def _bad_lookup(_uid: int) -> str | None:
            raise KeyError("missing")

        res_unmapped = resolve_host_principal(
            env={"SUDO_UID": "99999"},
            uid_provider=lambda: (0, "root"),
            uid_lookup=_bad_lookup,
        )
        self.assertIsNone(res_unmapped.sudo_username)
        self.assertFalse(res_unmapped.sudo_uid_malformed)

        for bad_sudo in ("not-int", "-1", "12abc", "١٢٣"):
            res_bad = resolve_host_principal(
                env={"SUDO_UID": bad_sudo},
                uid_provider=lambda: (1000, "alice"),
            )
            self.assertEqual(res_bad.classification,
                             HostUidClassification.PRIVILEGED_OR_AMBIGUOUS)
            self.assertTrue(res_bad.sudo_uid_malformed, bad_sudo)
            self.assertIsNone(res_bad.sudo_username)


class CredentialProbeTest(unittest.TestCase):
    """Tests `CredentialProbeRoots` & `probe_credentials` on real temp files."""

    def test_for_testing_probes_all_sources_and_omits_secrets(self) -> None:
        secret = "1//0DO_NOT_LEAK_SECRET_COOKIE_VALUE_XYZ"
        with tempfile.TemporaryDirectory(prefix="actor_测试_🚀_é_") as tmp:
            root = Path(tmp)
            roots = CredentialProbeRoots.for_testing(root)

            _write_file(
                root / "run_credentials_cache" / "loas-groupagent-emu" /
                "cookies" / "groupagent-emu.loas2credentials",
                "SECRET_LOAS_BYTES",
            )
            _write_file(
                root / "run_credentials_cache" / "loas-stale-empty" /
                "cookies" / "stale-empty.loas2credentials",
                "",
            )
            _write_file(
                root / "var_run_credentials_cache" / "loas-2000" / "cookies" /
                "corpagent-eng-bot.loas2credentials",
                "data",
            )
            _write_file(
                root / "run_credentials_cache" /
                "loas-directuser.loas2credentials",
                "data",
            )
            _write_file(
                root / "run_credentials_cache" / "sandbox-abc123" / "cookies" /
                "groupagent-sbox.loas2credentials",
                "data",
            )
            _write_file(
                root / "run_credentials_cache" / "sandbox-groupagent-tag" /
                "groupagent-tag.loas2credentials",
                "data",
            )
            _write_file(root / "run_ccache" / "loas-ccacheuser", "tok")
            _write_file(
                root / "run_ccache" / "loas-corpagent-lean-a" / "ticket",
                "tok",
            )
            _write_file(root / "tmp" / "loas-tmpuser.ccache", "tok")
            corp_env = _write_file(
                root / "env_loas" / "corpagent-eng-env.loas2credentials",
                "tok",
            )
            prod_env = _write_file(
                root / "env_loas" / "loas-groupagent-prod" / "cookies" /
                "raw.bin",
                "tok",
            )
            _write_file(
                root / "var_run_ccache" / "sso-groupagent-sso" / "ticket.bound",
                "ticket",
            )
            _write_file(
                root / "var_run_ccache" / "sso-empty" / "ticket.bound",
                "",
            )
            _write_file(
                root / "capsule" / "lfa_role",
                "# capsule comment\nignored=foo\nrole=groupagent-emu@google.com\n",
            )
            cookies_text = (
                "# comment line\n\n"
                "short\tline\n"
                "\tFALSE\t/\tTRUE\t0\to\tgit-blank.google.com=tok\n"
                "host.example\tFALSE\t/\tTRUE\t0\to\tno_equals_sign\n" +
                _write_gitcookie_line("android-review.example", "cookiehuman",
                                      secret) + _write_gitcookie_line(
                                          "android-review.example",
                                          "groupagent-cookie",
                                          secret,
                                          domain="corp.google.com",
                                          httponly=True,
                                      ))
            _write_file(root / "home" / ".gitcookies", cookies_text)

            ev = probe_credentials(
                roots=roots,
                env={
                    ENV_LOAS2_CORP_CREDENTIALS: str(corp_env),
                    ENV_LOAS2_PROD_CREDENTIALS: str(prod_env),
                },
            )
            self.assertNotIn("2000", ev.all_principals)
            self.assertNotIn("abc123", ev.all_principals)
            self.assertNotIn("stale-empty", ev.all_principals)
            self.assertNotIn("empty", ev.all_principals)
            self.assertIn("groupagent-emu", ev.loas_principals)
            self.assertIn("corpagent-eng-bot", ev.loas_principals)
            self.assertIn("directuser", ev.loas_principals)
            self.assertIn("groupagent-sbox", ev.loas_principals)
            self.assertIn("groupagent-tag", ev.loas_principals)
            self.assertIn("ccacheuser", ev.loas_principals)
            self.assertIn("corpagent-lean-a", ev.loas_principals)
            self.assertIn("tmpuser", ev.loas_principals)
            self.assertEqual(
                ev.env_loas_principals,
                ("corpagent-eng-env", "groupagent-prod"),
            )
            self.assertEqual(ev.sso_principals, ("groupagent-sso",))
            self.assertEqual(ev.lfa_role_principal, "groupagent-emu")
            self.assertEqual(
                ev.gitcookies_principals,
                ("cookiehuman", "groupagent-cookie"),
            )
            self.assertEqual(
                set(ev.active_sources),
                {"env_loas2", "gitcookies", "lfa_role", "loas2", "sso"},
            )
            self.assertTrue(ev.has_active_role_cred("groupagent-emu"))
            self.assertTrue(ev.has_any_active_human_cred)
            self.assertNotIn(secret, repr(ev))
            self.assertNotIn("SECRET_LOAS_BYTES", repr(ev))

    def test_env_loas_variants_and_disabled_env_probing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            direct = _write_file(root / "loas-groupagent-direct.cred", "tok")
            sbox = _write_file(root / "sandbox-groupagent-env" / "bin.dat",
                               "tok")
            unattr = _write_file(root / "opaque.dat", "tok")

            roots = CredentialProbeRoots.for_testing(root)
            ev = probe_credentials(
                roots=roots,
                env={
                    ENV_LOAS2_CORP_CREDENTIALS: str(direct),
                    ENV_LOAS2_PROD_CREDENTIALS: str(sbox),
                },
            )
            self.assertEqual(ev.env_loas_principals,
                             ("groupagent-direct", "groupagent-env"))

            ev_unattr = probe_credentials(
                roots=roots,
                env={ENV_LOAS2_CORP_CREDENTIALS: str(unattr)},
            )
            self.assertEqual(ev_unattr.env_loas_principals, ())

            roots_no_env = CredentialProbeRoots.for_testing(
                root, allow_env_credential_paths=False)
            ev_off = probe_credentials(
                roots=roots_no_env,
                env={ENV_LOAS2_CORP_CREDENTIALS: str(direct)},
            )
            self.assertEqual(ev_off.env_loas_principals, ())

    def test_lfa_role_plain_line_and_default_roots_builder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            roots = CredentialProbeRoots.for_testing(root)
            _write_file(root / "capsule" / "lfa_role", "corpagent-eng-bob\n")
            ev = probe_credentials(roots=roots, env={})
            self.assertEqual(ev.lfa_role_principal, "corpagent-eng-bob")

            dflt_home = CredentialProbeRoots.default(
                env={"TMPDIR": str(root / "t")}, home_dir=root / "h")
            self.assertEqual(dflt_home.tmp_dir, root / "t")
            self.assertEqual(dflt_home.gitcookies_path,
                             root / "h" / ".gitcookies")

            dflt_env_home = CredentialProbeRoots.default(
                env={"HOME": str(root / "eh")})
            self.assertEqual(dflt_env_home.gitcookies_path,
                             root / "eh" / ".gitcookies")

            dflt_path_home = CredentialProbeRoots.default(env={})
            self.assertIsNotNone(dflt_path_home.gitcookies_path)

            _write_file(root / "var_run_ccache" / "other_dir" / "ticket.bound",
                        "t")
            _write_file(root / "capsule" / "lfa_role", "# only comments\n\n")
            ev_missing = probe_credentials(
                roots=roots,
                env={ENV_LOAS2_CORP_CREDENTIALS: str(root / "does_not_exist")},
            )
            self.assertIsNone(ev_missing.lfa_role_principal)
            self.assertEqual(ev_missing.env_loas_principals, ())
            self.assertEqual(ev_missing.sso_principals, ())

            loop_dir = root / "loop_ccache"
            loop_link = root / "eloop_entry"
            try:
                os.symlink(loop_link, loop_link)
                os.symlink(loop_link, loop_dir)
            except OSError:
                pass
            else:
                ev_loop = probe_credentials(
                    roots=CredentialProbeRoots(
                        loas_credentials_cache_dirs=(loop_dir,),
                        loas_ccache_dirs=(loop_dir,),
                        sso_ccache_dirs=(loop_dir,),
                        capsule_lfa_role_file=loop_link,
                        gitcookies_path=loop_link,
                        allow_env_credential_paths=False,
                    ),
                    env={},
                )
                self.assertEqual(ev_loop.all_principals, frozenset())

            empty_ev = CredentialEvidence()
            self.assertEqual(empty_ev.all_principals, frozenset())
            self.assertFalse(empty_ev.has_any_active_human_cred)
            self.assertFalse(empty_ev.has_active_role_cred("groupagent-x"))


class ActorPolicyLatticeTest(unittest.TestCase):
    """Tests 2-axis product lattice (`can_mutate_remote`, `state_gate_mode`)."""

    def test_verified_human_precedence_over_stale_role_and_zamm_creds(
        self,) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            roots = CredentialProbeRoots.for_testing(root)
            _write_file(
                root / "home" / ".gitcookies",
                _write_gitcookie_line("gob.example", "groupagent-stale"),
            )
            _write_file(
                root / "run_credentials_cache" / "loas-alice" / "cookies" /
                "zamm_agent.loas2credentials",
                "cert",
            )
            policy = resolve_actor_policy(
                env={
                    "USER": "groupagent-spoof",
                    "LOGNAME": "root"
                },
                uid_provider=lambda: (1001, "alice"),
                probe_roots=roots,
            )
            self.assertEqual(policy.actor_kind, ActorKind.HUMAN)
            self.assertEqual(policy.actor_kind.value, "human_interactive")
            self.assertFalse(policy.can_mutate_remote)
            self.assertFalse(policy.is_autonomous_agent)
            self.assertEqual(policy.policy_tier, "human_interactive")
            self.assertEqual(policy.state_gate_mode, StateGateMode.ADVISORY)
            self.assertEqual(policy.state_gate_mode, "ADVISORY")
            self.assertTrue(policy.is_advisory)
            self.assertFalse(policy.is_enforce)
            self.assertTrue(policy.is_verified_human)
            self.assertEqual(policy.principal_name, "alice")
            self.assertIsInstance(policy, SupportsRemoteMutationPolicy)

    def test_verified_group_agent_matrix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            roots = CredentialProbeRoots.for_testing(root)
            uid_fn = lambda: (2000, "groupagent-emu")

            no_cred = resolve_actor_policy(env={},
                                           uid_provider=uid_fn,
                                           probe_roots=roots)
            self.assertEqual(no_cred.actor_kind, ActorKind.GROUP_AGENT)
            self.assertFalse(no_cred.can_mutate_remote)
            self.assertEqual(no_cred.state_gate_mode, StateGateMode.ENFORCE)

            _write_file(
                root / "run_credentials_cache" / "loas-groupagent-emu" /
                "cookies" / "groupagent-emu.loas2credentials",
                "loas",
            )
            active = resolve_actor_policy(env={},
                                          uid_provider=uid_fn,
                                          probe_roots=roots)
            self.assertEqual(active.actor_kind, ActorKind.GROUP_AGENT)
            self.assertTrue(active.can_mutate_remote)
            self.assertEqual(active.policy_tier, "autonomous_agent")
            self.assertEqual(active.state_gate_mode, StateGateMode.ENFORCE)

            lfa = _write_file(root / "capsule" / "lfa_role",
                              "groupagent-other\n")
            mismatch = resolve_actor_policy(env={},
                                            uid_provider=uid_fn,
                                            probe_roots=roots)
            self.assertFalse(mismatch.can_mutate_remote)
            self.assertEqual(mismatch.state_gate_mode, StateGateMode.ENFORCE)
            lfa.unlink()

            _write_file(root / "tmp" / "loas-alice", "planted")
            co = resolve_actor_policy(env={},
                                      uid_provider=uid_fn,
                                      probe_roots=roots)
            self.assertFalse(co.can_mutate_remote)
            self.assertEqual(co.state_gate_mode, StateGateMode.ENFORCE)
            self.assertIn("alice", co.matched_human_principals)

    def test_corpagent_eng_vs_non_eng_role_accounts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            roots = CredentialProbeRoots.for_testing(root)
            _write_file(
                root / "var_run_ccache" / "sso-corpagent-eng-alice" /
                "ticket.bound",
                "t",
            )
            eng = resolve_actor_policy(
                env={},
                uid_provider=lambda: (2001, "corpagent-eng-alice"),
                probe_roots=roots,
            )
            self.assertEqual(eng.actor_kind, ActorKind.CORP_AGENT_ENG)
            self.assertTrue(eng.can_mutate_remote)
            self.assertEqual(eng.state_gate_mode, StateGateMode.ENFORCE)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            roots = CredentialProbeRoots.for_testing(root)
            _write_file(
                root / "var_run_ccache" / "sso-corpagent-lean-bot" /
                "ticket.bound",
                "t",
            )
            lean = resolve_actor_policy(
                env={},
                uid_provider=lambda: (2002, "corpagent-lean-bot"),
                probe_roots=roots,
            )
            self.assertEqual(lean.actor_kind, ActorKind.CORP_AGENT_OTHER)
            self.assertTrue(lean.can_mutate_remote)
            self.assertEqual(lean.state_gate_mode, StateGateMode.ADVISORY)

            _write_file(
                root / "var_run_ccache" / "sso-groupagent-x" / "ticket.bound",
                "t",
            )
            lean_esc = resolve_actor_policy(
                env={},
                uid_provider=lambda: (2002, "corpagent-lean-bot"),
                probe_roots=roots,
            )
            self.assertEqual(lean_esc.state_gate_mode, StateGateMode.ENFORCE)

    def test_privileged_or_ambiguous_never_human_and_locks_enforce(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            roots = CredentialProbeRoots.for_testing(root)

            root_clean = resolve_actor_policy(env={},
                                              uid_provider=lambda: (0, "root"),
                                              probe_roots=roots)
            self.assertEqual(root_clean.actor_kind, ActorKind.AMBIGUOUS)
            self.assertNotEqual(root_clean.actor_kind, ActorKind.HUMAN)
            self.assertFalse(root_clean.can_mutate_remote)
            self.assertEqual(root_clean.state_gate_mode, StateGateMode.ADVISORY)

            sudo_eng = resolve_actor_policy(
                env={"SUDO_UID": "2000"},
                uid_provider=lambda: (0, "root"),
                uid_lookup=lambda u: "corpagent-eng-alice"
                if u == 2000 else None,
                probe_roots=roots,
            )
            self.assertEqual(sudo_eng.actor_kind, ActorKind.AMBIGUOUS)
            self.assertFalse(sudo_eng.can_mutate_remote)
            self.assertEqual(sudo_eng.state_gate_mode, StateGateMode.ENFORCE)

            sudo_self = resolve_actor_policy(
                env={"SUDO_UID": "1001"},
                uid_provider=lambda: (2000, "groupagent-emu"),
                uid_lookup=lambda _u: "alice",
                probe_roots=roots,
            )
            self.assertEqual(sudo_self.state_gate_mode, StateGateMode.ENFORCE)
            self.assertFalse(sudo_self.can_mutate_remote)

            _write_file(root / "capsule" / "lfa_role", "corpagent-lean-bot\n")
            malformed_sudo = resolve_actor_policy(
                env={"SUDO_UID": "bad-uid"},
                uid_provider=lambda: (0, "root"),
                probe_roots=roots,
            )
            self.assertFalse(malformed_sudo.can_mutate_remote)
            self.assertEqual(malformed_sudo.state_gate_mode,
                             StateGateMode.ENFORCE)

            _write_file(root / "tmp" / "loas-alice", "planted")
            _write_file(
                root / "home" / ".gitcookies",
                _write_gitcookie_line("gob.example", "groupagent-emu"),
            )
            root_eng = resolve_actor_policy(env={},
                                            uid_provider=lambda: (0, "root"),
                                            probe_roots=roots)
            self.assertFalse(root_eng.can_mutate_remote)
            self.assertEqual(root_eng.state_gate_mode, StateGateMode.ENFORCE)

            win_eng = resolve_actor_policy(env={},
                                           uid_provider=lambda: (None, None),
                                           probe_roots=roots)
            self.assertFalse(win_eng.can_mutate_remote)
            self.assertEqual(win_eng.state_gate_mode, StateGateMode.ENFORCE)

    def test_env_toggles_and_monotonic_with_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            roots = CredentialProbeRoots.for_testing(root)
            _write_file(
                root / "run_credentials_cache" / "loas-corpagent-lean-a" /
                "cookies" / "corpagent-lean-a.loas2credentials",
                "tok",
            )
            narrowed = resolve_actor_policy(
                env={
                    ENV_ENFORCE_FORMAL_STATE_GATE: "1",
                    ENV_DISABLE_REMOTE_MUTATION: "true",
                },
                uid_provider=lambda: (2002, "corpagent-lean-a"),
                probe_roots=roots,
            )
            self.assertFalse(narrowed.can_mutate_remote)
            self.assertEqual(narrowed.state_gate_mode, StateGateMode.ENFORCE)

        human = ActorPolicy.for_testing()
        self.assertIs(human.with_overrides(), human)
        human_enf = human.with_overrides(enforce_formal_state_gate=True,
                                         reason="cli flag")
        self.assertTrue(human_enf.can_review_gerrit)
        self.assertFalse(human_enf.can_mutate_remote)
        self.assertEqual(human_enf.state_gate_mode, StateGateMode.ENFORCE)
        self.assertIn("cli flag", human_enf.reasons)

        human_enf_str = human.with_overrides(state_gate_mode="ENFORCE")
        self.assertEqual(human_enf_str.state_gate_mode, StateGateMode.ENFORCE)

        auto = ActorPolicy.for_testing(actor_kind=ActorKind.GROUP_AGENT)
        auto_ro = auto.restrict_overrides(disable_remote_mutation=True)
        self.assertFalse(auto_ro.can_mutate_remote)
        self.assertEqual(auto_ro.state_gate_mode, StateGateMode.ENFORCE)
        auto_ro_kw = auto.with_overrides(can_mutate_remote=False)
        self.assertFalse(auto_ro_kw.can_mutate_remote)
        self.assertEqual(auto_ro_kw.state_gate_mode, StateGateMode.ENFORCE)

        from_str = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN,
                                           state_gate_mode="enforce")
        self.assertEqual(from_str.state_gate_mode, StateGateMode.ENFORCE)

        with self.assertRaises(UsageError):
            human.with_overrides(can_mutate_remote=True)
        with self.assertRaises(UsageError):
            auto.with_overrides(state_gate_mode=StateGateMode.ADVISORY)
        with self.assertRaises(UsageError):
            auto.with_overrides(disable_remote_mutation=True,
                                can_mutate_remote=True)
        with self.assertRaises(UsageError):
            human.with_overrides(enforce_formal_state_gate=True,
                                 state_gate_mode="ADVISORY")
        with self.assertRaises(UsageError):
            human.with_overrides(can_mutate_remote=1)  # type: ignore[arg-type]
        with self.assertRaises(UsageError):
            human.with_overrides(state_gate_mode="BOGUS")

        p = human.principal
        with self.assertRaises(TypeError):
            ActorPolicy("human", False, StateGateMode.ADVISORY,
                        p)  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            ActorPolicy(ActorKind.HUMAN, 0, StateGateMode.ADVISORY,
                        p)  # type: ignore[arg-type]
        with self.assertRaises(TypeError) as err_ctx:
            ActorPolicy(ActorKind.HUMAN, False, StateGateMode.ADVISORY, p,
                        remote_mutation_disabled=1)  # type: ignore[arg-type]
        self.assertIn("int", str(err_ctx.exception))
        with self.assertRaises(UsageError):
            human.with_overrides(
                disable_remote_mutation=1)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            ActorPolicy(ActorKind.GROUP_AGENT, True, StateGateMode.ENFORCE, p,
                        remote_mutation_disabled=True)
        with self.assertRaises(FrozenInstanceError):
            human.can_mutate_remote = True  # type: ignore[misc]

        audit = human_enf.to_dict()
        self.assertEqual(audit["actor_kind"], "human_interactive")
        self.assertEqual(audit["state_gate_mode"], "ENFORCE")
        self.assertFalse(audit["can_mutate_remote"])
        self.assertTrue(audit["can_review_gerrit"])
        self.assertFalse(audit["remote_mutation_disabled"])

    def test_can_review_gerrit_capability_matrix(self) -> None:
        from core.repo_policy_guard import resolve_repo_actor_policy

        human = ActorPolicy.for_testing()
        self.assertTrue(human.can_review_gerrit)
        human_locked = human.with_overrides(disable_remote_mutation=True,
                                            reason="kill switch")
        self.assertIsNot(human_locked, human)
        self.assertTrue(human_locked.remote_mutation_disabled)
        self.assertFalse(human_locked.can_mutate_remote)
        self.assertFalse(human_locked.can_review_gerrit)
        self.assertIn("kill switch", human_locked.reasons)

        with tempfile.TemporaryDirectory() as tmp:
            roots = CredentialProbeRoots.for_testing(Path(tmp))
            resolved_locked = resolve_actor_policy(
                env={ENV_DISABLE_REMOTE_MUTATION: "1"},
                uid_provider=lambda: (1000, "alice"),
                probe_roots=roots,
            )
            self.assertEqual(resolved_locked.actor_kind, ActorKind.HUMAN)
            self.assertTrue(resolved_locked.remote_mutation_disabled)
            self.assertFalse(resolved_locked.can_review_gerrit)

        ambiguous = ActorPolicy.for_testing(actor_kind=ActorKind.AMBIGUOUS)
        self.assertFalse(ambiguous.can_review_gerrit)
        self.assertFalse(
            ActorPolicy.for_testing(
                actor_kind=ActorKind.GROUP_AGENT,
                can_mutate_remote=False).can_review_gerrit)
        agent_locked = ActorPolicy.for_testing(
            actor_kind=ActorKind.GROUP_AGENT,
            remote_mutation_disabled=True)
        self.assertFalse(agent_locked.can_mutate_remote)
        self.assertTrue(agent_locked.remote_mutation_disabled)
        self.assertFalse(agent_locked.can_review_gerrit)
        agent = ActorPolicy.for_testing(actor_kind=ActorKind.GROUP_AGENT)
        self.assertTrue(agent.can_review_gerrit)

        human_other = ActorPolicy.for_testing()
        self.assertTrue(resolve_repo_actor_policy(human, human_other).can_review_gerrit)
        self.assertFalse(resolve_repo_actor_policy(human, human_other).remote_mutation_disabled)
        self.assertFalse(resolve_repo_actor_policy(human, human_locked).can_review_gerrit)
        self.assertFalse(resolve_repo_actor_policy(human, ambiguous).can_review_gerrit)
        self.assertFalse(resolve_repo_actor_policy(agent, human).can_mutate_remote)

    def test_for_testing_covers_all_actor_kinds_and_push_policy_protocol(
        self,) -> None:
        for kind in ActorKind:
            pol = ActorPolicy.for_testing(actor_kind=kind)
            self.assertEqual(pol.actor_kind, kind)
        pol_auto = ActorPolicy.for_testing(
            actor_kind=ActorKind.AUTONOMOUS_AGENT)
        pol_human = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)

        parsed = parse_git_argv(
            ["push", "goog", "HEAD:refs/for/studio-main", "-o", "m=note"])
        self.assertTrue(
            DEFAULT_PUSH_OPTION_POLICY.evaluate_invocation(parsed,
                                                           pol_auto).allowed)
        self.assertFalse(
            DEFAULT_PUSH_OPTION_POLICY.evaluate_invocation(parsed,
                                                           pol_human).allowed)
        self.assertTrue(
            validate_push_options_for_actor(["notify=OWNER"],
                                            pol_human).allowed)
        with self.assertRaises(TypeError):
            validate_push_options_for_actor(["notify=OWNER"],
                                            True)  # type: ignore[arg-type]

        def _hook(inv, pol, *, cwd=None) -> None:
            del inv, pol, cwd

        self.assertIsInstance(_hook, PrePushHook)

    def test_require_remote_mutation_and_gate_bypass_validation(self) -> None:
        auto = ActorPolicy.for_testing(actor_kind=ActorKind.GROUP_AGENT)
        auto.require_remote_mutation("chat ping")

        human = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
        with self.assertRaises(AuthError) as auth_cm:
            human.require_remote_mutation("chat ping")
        self.assertEqual(auth_cm.exception.error_code, ERROR_CODE_POLICY_DENIED)

        bypass_env = {
            ENV_SKIP_REVIEW_SWARM: "1",
            ENV_ALLOW_REVIEW_FINDINGS: "1",
            ENV_STAGE0_ONLY_MAX_CODE_LINES: "50",
        }
        self.assertEqual(
            find_blocked_gate_bypasses(human,
                                       env=bypass_env,
                                       skip_review_swarm=True),
            (),
        )
        human.validate_no_gate_bypass(env=bypass_env, skip_review_swarm=True)

        enforced = human.with_overrides(enforce_formal_state_gate=True)
        safe_env = {
            ENV_SKIP_REVIEW_SWARM: "0",
            ENV_ALLOW_REVIEW_FINDINGS: "false",
            ENV_STAGE0_ONLY_MAX_CODE_LINES: "",
        }
        enforced.validate_no_gate_bypass(
            env=safe_env, cli_args=("--skip-review-swarm=false",))

        blocked = find_blocked_gate_bypasses(enforced,
                                             env=bypass_env,
                                             skip_review_swarm=True)
        self.assertEqual(
            blocked,
            (
                "--skip-review-swarm",
                "AEMU_SKIP_REVIEW_SWARM=1",
                "AEMU_ALLOW_REVIEW_FINDINGS=1",
                "AEMU_STAGE0_ONLY_MAX_CODE_LINES=50",
            ),
        )
        with self.assertRaises(ExecutionError) as err_cm:
            validate_no_gate_bypass(
                enforced,
                env={ENV_STAGE0_ONLY_MAX_CODE_LINES: "0"},
                cli_args=("--skip-review-swarm",),
            )
        self.assertEqual(err_cm.exception.error_code,
                         ERROR_CODE_GATE_BYPASS_BLOCKED)
        self.assertIn("--skip-review-swarm", err_cm.exception.message)
        self.assertIn("AEMU_STAGE0_ONLY_MAX_CODE_LINES=0",
                      err_cm.exception.message)

        cli_eq = find_blocked_gate_bypasses(enforced,
                                            env={},
                                            cli_args=("--skip-review-swarm=1",))
        self.assertEqual(cli_eq, ("--skip-review-swarm=1",))

    def test_loas_prefix_stripped_for_loas2credentials_files_and_env(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            roots = CredentialProbeRoots.for_testing(root)
            _write_file(
                root / "run_credentials_cache" / "loas-2000" / "cookies" /
                "loas-groupagent-emu.loas2credentials",
                "tok",
            )
            _write_file(
                root / "run_credentials_cache" / "loas-2001" / "cookies" /
                "loas-2001.loas2credentials",
                "tok",
            )
            env_eng = root / "loas-corpagent-eng-ci.loas2credentials"
            env_num = root / "loas-2000.loas2credentials"
            _write_file(env_eng, "tok")
            _write_file(env_num, "tok")

            ev = probe_credentials(
                roots=roots,
                env={
                    ENV_LOAS2_CORP_CREDENTIALS: str(env_eng),
                    ENV_LOAS2_PROD_CREDENTIALS: str(env_num),
                },
            )
            self.assertEqual(ev.loas_principals, ("groupagent-emu",))
            self.assertEqual(ev.env_loas_principals, ("corpagent-eng-ci",))
            self.assertEqual(ev.human_principals, frozenset())
            self.assertEqual(
                ev.eng_role_principals,
                frozenset({"groupagent-emu", "corpagent-eng-ci"}),
            )

            amb = resolve_actor_policy(
                env={ENV_LOAS2_CORP_CREDENTIALS: str(env_eng)},
                uid_provider=lambda: (0, "root"),
                probe_roots=roots,
            )
            self.assertEqual(amb.state_gate_mode, StateGateMode.ENFORCE)
            self.assertFalse(amb.can_mutate_remote)

    def test_static_lfa_role_alone_cannot_grant_remote_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            roots = CredentialProbeRoots.for_testing(root)
            _write_file(root / "capsule" / "lfa_role", "groupagent-emu\n")

            ev = probe_credentials(roots=roots, env={})
            self.assertEqual(ev.lfa_role_principal, "groupagent-emu")
            self.assertEqual(ev.transport_principals, frozenset())
            self.assertIn("groupagent-emu", ev.role_principals)
            self.assertFalse(ev.has_active_role_cred("groupagent-emu"))

            pol = resolve_actor_policy(
                env={},
                uid_provider=lambda: (2000, "groupagent-emu"),
                probe_roots=roots,
            )
            self.assertFalse(pol.can_mutate_remote)
            self.assertEqual(pol.state_gate_mode, StateGateMode.ENFORCE)

            _write_file(
                root / "var_run_ccache" / "sso-groupagent-emu" / "ticket.bound",
                "t",
            )
            pol_active = resolve_actor_policy(
                env={},
                uid_provider=lambda: (2000, "groupagent-emu"),
                probe_roots=roots,
            )
            self.assertTrue(pol_active.can_mutate_remote)

    def test_credential_probe_boundaries_gitcookies_rhs_windows_and_eacces(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            roots = CredentialProbeRoots.for_testing(root)
            cookies_path = root / "home" / ".gitcookies"
            _write_file(
                cookies_path,
                "\n".join([
                    "gob.example\tFALSE\t/\tTRUE\t0\to\tgit-groupagent-empty.google.com=",
                    "gob.example\tFALSE\t/\tTRUE\t0\to\tgit-groupagent-space.google.com=   ",
                    "gob.example\tFALSE\t/\tTRUE\t0\to\tgit-groupagent-ok.google.com=tok123",
                ]) + "\n",
            )
            ev = probe_credentials(roots=roots, env={})
            self.assertEqual(ev.gitcookies_principals, ("groupagent-ok",))

            win_roots = CredentialProbeRoots.default(env={
                "USERPROFILE": str(root / "winhome"),
                "TEMP": str(root / "wintemp"),
            })
            self.assertEqual(win_roots.tmp_dir, root / "wintemp")
            self.assertEqual(win_roots.gitcookies_path,
                             root / "winhome" / ".gitcookies")

            from unittest.mock import patch

            _write_file(root / "run_credentials_cache" / "loas-alice" / "f",
                        "x")
            with patch.object(
                    Path, "is_dir", side_effect=PermissionError("eacces")):
                safe_ev = probe_credentials(roots=roots, env={})
                self.assertEqual(safe_ev.loas_principals, ())

    def test_public_module_all_exports_resolve_cleanly(self) -> None:
        import clients
        import clients.git_service
        import core
        import core.actor_policy

        for mod in (core, core.actor_policy, clients, clients.git_service):
            for name in mod.__all__:
                self.assertTrue(
                    hasattr(mod, name),
                    msg=f"{mod.__name__}.__all__ lists missing {name!r}",
                )
        self.assertIs(clients.StateGateMode, StateGateMode)

    def test_resolve_expected_review_verdict_filename_orthogonal_to_state_gate(
        self, ) -> None:
        from core.actor_policy import (
            REVIEW_VERDICT_GERRIT_FILENAME,
            REVIEW_VERDICT_LOCAL_FILENAME,
            resolve_expected_review_verdict_filename,
        )

        self.assertEqual(REVIEW_VERDICT_GERRIT_FILENAME,
                         "gerrit_review_payload.json")
        self.assertEqual(REVIEW_VERDICT_LOCAL_FILENAME,
                         "local_review_verdict.json")

        for mode in (StateGateMode.ADVISORY, StateGateMode.ENFORCE):
            for kind in (ActorKind.HUMAN, ActorKind.AMBIGUOUS):
                policy = ActorPolicy.for_testing(actor_kind=kind,
                                                 state_gate_mode=mode)
                self.assertEqual(
                    resolve_expected_review_verdict_filename(policy),
                    "local_review_verdict.json",
                )
            auto_ro = ActorPolicy.for_testing(
                actor_kind=ActorKind.AUTONOMOUS_AGENT,
                can_mutate_remote=False,
                state_gate_mode=mode,
            )
            self.assertEqual(
                resolve_expected_review_verdict_filename(auto_ro),
                "local_review_verdict.json",
            )
            auto_rw = ActorPolicy.for_testing(
                actor_kind=ActorKind.AUTONOMOUS_AGENT,
                can_mutate_remote=True,
                state_gate_mode=mode,
            )
            self.assertEqual(
                resolve_expected_review_verdict_filename(auto_rw),
                "gerrit_review_payload.json",
            )

    def test_resolve_address_review_workflow_name(self) -> None:
        from core.actor_policy import resolve_address_review_workflow_name

        unlocked_human = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
        locked_human = ActorPolicy.for_testing(
            actor_kind=ActorKind.HUMAN,
            remote_mutation_disabled=True,
        )
        ambiguous = ActorPolicy.for_testing(actor_kind=ActorKind.AMBIGUOUS)
        auto_rw = ActorPolicy.for_testing(actor_kind=ActorKind.AUTONOMOUS_AGENT)
        auto_ro = ActorPolicy.for_testing(
            actor_kind=ActorKind.AUTONOMOUS_AGENT,
            can_mutate_remote=False,
        )
        for policy, expect_wf in (
            (unlocked_human, "address-review"),
            (locked_human, "address-review-local"),
            (ambiguous, "address-review-local"),
            (auto_rw, "address-review"),
            (auto_ro, "address-review-local"),
        ):
            self.assertEqual(resolve_address_review_workflow_name(policy),
                             expect_wf)


if __name__ == "__main__":
    unittest.main()
