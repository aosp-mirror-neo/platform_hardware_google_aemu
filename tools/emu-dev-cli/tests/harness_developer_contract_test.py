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
"""Regression contract tests protecting local developer Gerrit workflows.

Verifies `emu-dev-cli gerrit` and Go `gerrit` CLI compatibility across
`resolve_actor_policy()` tiers, subcommand/flag registration exhaustiveness,
CLI-vs-REST route symmetry, and self-consistency of guardrail remediation
messages.
"""

from __future__ import annotations

import argparse
import ast
from collections.abc import Mapping
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

import core
from commands.gerrit.cmd import GerritCommand
from commands.harness import (
    cli_guard_policy,
    command_rewrite,
    curl_rest_classifier,
    emu_cli_readonly_policy,
    external_cli_guards,
    external_cli_tables,
    gerrit_cli_guards,
    gerrit_cli_tables,
    mise_upload_policy,
    publish_rewrite_offset,
    shell_token_policy,
    upload_sibling_policy,
)
from commands.harness.constants import HookDecision, HookEvent
from commands.harness.curl_route_matcher import GERRIT_AUTONOMOUS_MUTATION_ROUTES
from commands.harness.emu_cli_readonly_policy import (
    EMU_GLOBAL_BOOL_FLAGS,
    EMU_GLOBAL_VALUE_FLAGS,
)
from commands.harness.gerrit_mutation_guardrails import (
    evaluate_gerrit_mutation_command,
)
from commands.harness.guardrails import dispatch_hook_event, handle_pre_tool_hook
from commands.harness.ledger import SessionLedgerStore
from commands.harness.shell_token_policy import is_pure_help_args
from commands.harness.upload_sibling_policy import (
    DEFAULT_SIBLING_POLICY,
    SUDO_PROTECTED_EXECUTABLES,
    UploadSegmentKind,
    classify_upload_segment,
)
from core.actor_policy import (
    ENV_DISABLE_REMOTE_MUTATION,
    ActorKind,
    ActorPolicy,
    CredentialProbeRoots,
    StateGateMode,
    resolve_actor_policy,
)
from core.command import StrictArgumentParser
from core.shell_segments import ScannedShellSegment, iter_normalized_shell_segments
from core.shell_wrappers import PYTHON_BIN_RE
from lib.formal.manifest import PROTECTED_GUARD_TEST_GLOBS

_GERRIT_HOST = "https://googleplex-android-review.git.corp.google.com"

_HUMAN = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
_HUMAN_LOCKED = ActorPolicy.for_testing(
    actor_kind=ActorKind.HUMAN,
    remote_mutation_disabled=True,
)
_AMBIGUOUS = ActorPolicy.for_testing(actor_kind=ActorKind.AMBIGUOUS)
_AUTO_ENFORCE = ActorPolicy.for_testing(
    actor_kind=ActorKind.GROUP_AGENT,
    can_mutate_remote=True,
    state_gate_mode=StateGateMode.ENFORCE,
)
_ALL_POLICIES: tuple[tuple[str, ActorPolicy], ...] = (
    ("human", _HUMAN),
    ("human_locked", _HUMAN_LOCKED),
    ("ambiguous", _AMBIGUOUS),
    ("auto_enforce", _AUTO_ENFORCE),
)

# Explicit tier classification for every `emu-dev-cli gerrit` subcommand.
# Adding a new subcommand to `GerritCommand` fails CI until classified here.
_EMU_GERRIT_TIER_EXPECTATIONS: Mapping[str, str] = {
    "checkout": "READONLY",
    "comments": "READONLY",
    "list": "READONLY",
    "ping-for-review": "AUTONOMOUS_ONLY",
    "reply": "INTERACTIVE_REVIEW",
    "resume": "READONLY",
    "stack": "GROUP",
    "ui": "READONLY",
    "upload": "INTERACTIVE_REVIEW",
    "wait": "READONLY",
}
_EMU_GERRIT_STACK_TIER_EXPECTATIONS: Mapping[str, str] = {
    "pre-upload": "READONLY",
    "status": "READONLY",
    "sync": "INTERACTIVE_REVIEW",
    "watch": "INTERACTIVE_REVIEW",
}
# Non-grouped `emu-dev-cli gerrit` value flags kept test-local (no runtime user).
_EMU_GERRIT_NON_GROUP_VALUE_FLAGS: frozenset[str] = frozenset({
    "--baseline-patchset",
    "--cl",
    "--export-static",
    "--from-queue",
    "--host-addr",
    "--mode",
    "--owner",
    "--port",
    "--project",
    "--prompt",
    "--push-option",
    "--queue-file",
    "--recipient",
    "--sender",
    "--state",
    "--to",
    "--viewer",
    "-o",
})
_TIER_EXPECTATIONS: Mapping[str, Mapping[str, bool]] = {
    "READONLY": {
        "human": True,
        "human_locked": True,
        "ambiguous": True,
        "auto_enforce": True,
    },
    "INTERACTIVE_REVIEW": {
        "human": True,
        "human_locked": False,
        "ambiguous": False,
        "auto_enforce": True,
    },
    "AUTONOMOUS_ONLY": {
        "human": False,
        "human_locked": False,
        "ambiguous": False,
        "auto_enforce": True,
    },
    "ALWAYS_DENY": {
        "human": False,
        "human_locked": False,
        "ambiguous": False,
        "auto_enforce": False,
    },
}


def _partition_parser_flags(
    parser: argparse.ArgumentParser,
) -> tuple[set[str], set[str]]:
    """Splits `-x` / `--flag` options into `(value_flags, bool_flags)` via nargs."""
    value_flags: set[str] = set()
    bool_flags: set[str] = set()
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for child in action.choices.values():
                child_val, child_bool = _partition_parser_flags(child)
                value_flags.update(child_val)
                bool_flags.update(child_bool)
            continue
        opts = [o for o in action.option_strings if o.startswith("-")]
        if not opts:
            continue
        if action.nargs == 0:
            bool_flags.update(opts)
        else:
            value_flags.update(opts)
    bool_flags.difference_update({"-h", "--help"})
    return (value_flags, bool_flags)


def _build_gerrit_parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="emu-dev-cli", allow_abbrev=False)
    sub = root.add_subparsers(dest="command")
    return GerritCommand().register(sub)


def _subcommand_choices(
    parser: argparse.ArgumentParser,
) -> dict[str, argparse.ArgumentParser]:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return dict(action.choices)
    return {}


def _run_pre_tool(
    command: str,
    policy: ActorPolicy,
    store: SessionLedgerStore,
) -> dict[str, object]:
    payload = {
        "conversationId": "contract-test",
        "toolCall": {
            "name": "run_command",
            "args": {"CommandLine": command},
        },
    }
    return handle_pre_tool_hook(payload, store=store, actor_policy=policy)


def _is_allowed(verdict: tuple[bool, str] | None) -> bool:
    return True if verdict is None else verdict[0]


def _empty_probe_roots(root: Path) -> CredentialProbeRoots:
    empty = root / "empty"
    empty.mkdir(exist_ok=True)
    return CredentialProbeRoots(
        loas_credentials_cache_dirs=(empty,),
        loas_ccache_dirs=(empty,),
        tmp_dir=empty,
        sso_ccache_dirs=(empty,),
        capsule_lfa_role_file=root / "missing_lfa_role",
        gitcookies_path=root / "missing_gitcookies",
    )


def _assert_command_tier(
    tc: unittest.TestCase,
    command: str,
    tier: str,
    *,
    via_hook_store: SessionLedgerStore | None = None,
) -> None:
    expected = _TIER_EXPECTATIONS[tier]
    for name, pol in _ALL_POLICIES:
        with tc.subTest(cmd=command, tier=tier, policy=name):
            if via_hook_store is not None:
                out = _run_pre_tool(command, pol, via_hook_store)
                actual = out["decision"] == HookDecision.ALLOW.value
                tc.assertEqual(actual, expected[name], msg=f"out={out!r}")
            else:
                verdict = evaluate_gerrit_mutation_command(
                    command, actor_policy=pol
                )
                tc.assertEqual(
                    _is_allowed(verdict), expected[name], msg=f"verdict={verdict!r}"
                )


class GerritCliTablesAndRatchetTest(unittest.TestCase):
    """Checks purity markers, immutability, disjointness, and sibling wiring."""

    def test_pure_zero_io_markers_and_exports(self) -> None:
        pure_mods = (
            cli_guard_policy,
            curl_rest_classifier,
            emu_cli_readonly_policy,
            external_cli_guards,
            external_cli_tables,
            gerrit_cli_guards,
            gerrit_cli_tables,
            mise_upload_policy,
            publish_rewrite_offset,
            shell_token_policy,
            upload_sibling_policy,
        )
        forbidden_upward = frozenset({
            "commands.harness.command_rewrite",
            "commands.harness.gerrit_mutation_guardrails",
            "commands.harness.guardrails",
            "commands.harness.upload_guardrails",
        })
        for mod in pure_mods:
            with self.subTest(module=mod.__name__):
                self.assertTrue(getattr(mod, "__PURE_ZERO_IO__", False))
                self.assertTrue(hasattr(mod, "__all__"))
                src_path = Path(mod.__file__).absolute()
                tree = ast.parse(
                    src_path.read_text(encoding="utf-8"), filename=str(src_path)
                )
                for node in ast.walk(tree):
                    if isinstance(node, ast.ImportFrom) and node.module:
                        self.assertNotIn(
                            node.module, forbidden_upward, msg=mod.__name__
                        )
                    elif isinstance(node, ast.Import):
                        for alias in node.names:
                            self.assertNotIn(
                                alias.name, forbidden_upward, msg=mod.__name__
                            )
        # Leaf table modules stay independent zero-internal-import modules.
        for table_mod in (external_cli_tables, gerrit_cli_tables):
            t_path = Path(table_mod.__file__).absolute()
            t_tree = ast.parse(
                t_path.read_text(encoding="utf-8"), filename=str(t_path)
            )
            for node in ast.walk(t_tree):
                if isinstance(node, ast.ImportFrom) and node.module:
                    self.assertFalse(
                        node.module.startswith(("commands.", "core.")),
                        msg=f"{table_mod.__name__} must not import {node.module}",
                    )
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertFalse(
                            alias.name.startswith(("commands.", "core.")),
                            msg=f"{table_mod.__name__} must not import {alias.name}",
                        )
        self.assertIn("StrictArgumentParser", core.__all__)
        self.assertIs(core.StrictArgumentParser, StrictArgumentParser)
        self.assertIsInstance(upload_sibling_policy.__all__, list)
        self.assertEqual(
            gerrit_cli_guards.__all__, ["evaluate_gerrit_subcommand"]
        )
        self.assertEqual(command_rewrite.__all__, ["rewrite_command_if_needed"])
        self.assertEqual(
            publish_rewrite_offset.__all__,
            ["find_gerrit_publish_insert_offset", "is_top_level_rewritable"],
        )
        self.assertIn(
            "tests/harness_developer_contract_test.py",
            PROTECTED_GUARD_TEST_GLOBS,
        )
        protected_cli_exes = (
            gerrit_cli_tables.GERRIT_CLI_EXES
            | external_cli_tables.GERRILLA_EXES
            | external_cli_tables.CRITIQUE_EXES
            | external_cli_tables.CHAT_CLI_EXES
        )
        self.assertTrue(protected_cli_exes.issubset(SUDO_PROTECTED_EXECUTABLES))
        self.assertIn(
            "--drafts",
            gerrit_cli_tables.get_group_value_flags("comments", action="publish"),
        )
        with self.assertRaises(TypeError):
            gerrit_cli_tables.SIMPLE_GROUP_READONLY_ACTIONS["x"] = (  # type: ignore[index]
                frozenset()
            )
        with self.assertRaises(TypeError):
            gerrit_cli_tables.GROUP_CHILD_VALUE_FLAGS["x"] = (  # type: ignore[index]
                frozenset()
            )

    def test_chat_cli_flag_tables_are_disjoint_and_well_formed(self) -> None:
        self.assertNotIn("readonly", external_cli_tables.CHAT_READONLY_SUBCMDS)
        self.assertNotIn(
            "watch-events", external_cli_tables.CHAT_READONLY_SUBCMDS
        )
        self.assertNotIn(
            "--target_user", external_cli_tables.CHAT_VALUE_GLOBAL_FLAGS
        )
        self.assertTrue(
            external_cli_tables.GCHAT_BIN_EXES
            <= external_cli_tables.CHAT_CLI_EXES
        )
        buckets = (
            ("blocked", external_cli_tables.CHAT_BLOCKED_PERSISTENT_FLAGS),
            ("gchat_bool", external_cli_tables.GCHAT_VERIFIED_BOOL_FLAGS),
            ("gchat_values", external_cli_tables.GCHAT_VERIFIED_VALUE_FLAGS),
            ("generic_values", external_cli_tables.CHAT_GENERIC_VALUE_FLAG_ALIASES),
        )
        for i, (name_a, set_a) in enumerate(buckets):
            with self.subTest(long_flags=name_a):
                self.assertEqual(
                    frozenset(f for f in set_a if not f.startswith("--")),
                    frozenset(),
                )
            for name_b, set_b in buckets[i + 1 :]:
                with self.subTest(pair=f"{name_a}_vs_{name_b}"):
                    self.assertEqual(set_a & set_b, frozenset())
        with self.assertRaises(TypeError):
            external_cli_tables.GCHAT_SUBCMD_SHORT_VALUE_FLAGS["x"] = (  # type: ignore[index]
                frozenset()
            )
        for subcmd, shorts in (
            external_cli_tables.GCHAT_SUBCMD_SHORT_VALUE_FLAGS.items()
        ):
            with self.subTest(subcmd=subcmd):
                self.assertIn(subcmd, external_cli_tables.CHAT_READONLY_SUBCMDS)
                self.assertTrue(
                    all(
                        len(f) == 2 and f[0] == "-" and f[1].isalnum()
                        for f in shorts
                    ),
                    msg=f"Invalid short flags for {subcmd!r}: {shorts!r}",
                )
                self.assertEqual(
                    shorts & external_cli_tables.GCHAT_VERIFIED_BOOL_FLAGS,
                    frozenset(),
                )
                self.assertEqual(
                    shorts & external_cli_tables.CHAT_BLOCKED_PERSISTENT_FLAGS,
                    frozenset(),
                )

    def test_subcommand_tier_sets_are_pairwise_disjoint(self) -> None:
        buckets = (
            ("readonly", gerrit_cli_tables.GERRIT_READONLY_SUBCMDS),
            ("grouped", gerrit_cli_tables.GROUPED_GERRIT_SUBCMDS),
            ("interactive", gerrit_cli_tables.GERRIT_INTERACTIVE_REVIEW_SUBCMDS),
            ("enforce_blocked", gerrit_cli_tables.GERRIT_ENFORCE_BLOCKED_SUBCMDS),
        )
        for i, (name_a, set_a) in enumerate(buckets):
            for name_b, set_b in buckets[i + 1 :]:
                with self.subTest(pair=(name_a, name_b)):
                    self.assertEqual(set_a & set_b, frozenset())

    def test_grouped_subcmd_tables_stay_synchronized(self) -> None:
        expected_grouped = (
            frozenset(gerrit_cli_tables.SIMPLE_GROUP_READONLY_ACTIONS.keys())
            | gerrit_cli_tables.CUSTOM_GROUPED_SUBCMDS
        )
        self.assertEqual(gerrit_cli_tables.GROUPED_GERRIT_SUBCMDS, expected_grouped)
        self.assertEqual(
            frozenset(gerrit_cli_tables.GROUP_CHILD_VALUE_FLAGS.keys()),
            gerrit_cli_tables.GROUPED_GERRIT_SUBCMDS,
        )
        self.assertTrue(
            gerrit_cli_tables.FLAG_GATED_GROUP_SUBCMDS
            <= gerrit_cli_tables.CUSTOM_GROUPED_SUBCMDS
        )
        self.assertNotIn(
            "--drafts", gerrit_cli_tables.get_group_value_flags("comments")
        )
        self.assertIn(
            "--drafts",
            gerrit_cli_tables.get_group_value_flags("comments", action="publish"),
        )
        self.assertNotIn(
            "--cc", gerrit_cli_tables.get_group_value_flags("reviewers")
        )
        self.assertNotIn(
            "-q", gerrit_cli_tables.get_group_value_flags("reviewers")
        )

    def test_upload_sibling_policy_checks_comments_mutations_and_output(self) -> None:
        # Read-only `emu-dev-cli gerrit comments` stays allowed beside uploads.
        for ok_cmd in (
            "emu-dev-cli gerrit comments 123",
            "emu-dev-cli gerrit comments --all-threads 123",
        ):
            seg = tuple(iter_normalized_shell_segments(ok_cmd))[0]
            with self.subTest(ok_cmd=ok_cmd):
                allowed, reason = DEFAULT_SIBLING_POLICY.check_sibling(seg)
                self.assertTrue(allowed, msg=reason)

        # Mutating actions (anywhere in rem[2:], any case) and `--output` fail.
        for action in sorted(gerrit_cli_tables.COMMENTS_MUTATING_ACTIONS):
            for bad_cmd in (
                f"emu-dev-cli gerrit comments {action} 123",
                f"emu-dev-cli gerrit comments {action.upper()} 123",
                f"emu-dev-cli gerrit comments --all-threads {action} 123",
            ):
                seg = tuple(iter_normalized_shell_segments(bad_cmd))[0]
                with self.subTest(bad_cmd=bad_cmd):
                    allowed, _ = DEFAULT_SIBLING_POLICY.check_sibling(seg)
                    self.assertFalse(allowed)

        for out_cmd in (
            "emu-dev-cli gerrit comments --output /tmp/out.md 123",
            "emu-dev-cli gerrit comments --output=/tmp/out.md 123",
            "emu-dev-cli gerrit comments --out /tmp/out.md 123",
            'emu-dev-cli gerrit comments "$OPT" /tmp/out.md 123',
            "emu-dev-cli docs lint --fix",
            "emu-dev-cli docs lint --f",
            'emu-dev-cli docs lint "$OPT"',
            "emu-dev-cli --log-file /tmp/dirty.log gerrit list",
            "emu-dev-cli --log-file=/tmp/dirty.log status",
            "emu-dev-cli tidy check $OPT",
            "emu-dev-cli workflow list $OPT",
            "emu-dev-cli gerrit stack status $OPT",
            "emu-dev-cli --version $OPT",
        ):
            seg = tuple(iter_normalized_shell_segments(out_cmd))[0]
            with self.subTest(out_cmd=out_cmd):
                allowed, _ = DEFAULT_SIBLING_POLICY.check_sibling(seg)
                self.assertFalse(allowed)

    def test_classify_upload_segment_emu_cli_mise_and_python_launchers(
        self,
    ) -> None:
        for upload_cmd, expected in (
            ("emu-dev-cli -- gerrit upload", UploadSegmentKind.EMU_GERRIT_UPLOAD),
            ("emu-dev-cli gerrit -- upload", UploadSegmentKind.EMU_GERRIT_UPLOAD),
            (
                'emu-dev-cli gerrit "--host=$H" upload',
                UploadSegmentKind.EMU_GERRIT_UPLOAD,
            ),
            (
                "emu-dev-cli gerrit --ho https://example.com upload",
                UploadSegmentKind.EMU_GERRIT_UPLOAD,
            ),
            (
                "emu-dev-cli -- flakiness fix --upload",
                UploadSegmentKind.EMU_FLAKINESS_UPLOAD,
            ),
            (
                "emu-dev-cli flakiness -- fix --upload",
                UploadSegmentKind.EMU_FLAKINESS_UPLOAD,
            ),
            (
                'emu-dev-cli flakiness fix "$OPT"',
                UploadSegmentKind.EMU_FLAKINESS_UPLOAD,
            ),
            (
                "emu-dev-cli tidy -- fix --upload",
                UploadSegmentKind.EMU_TIDY_UPLOAD,
            ),
            (
                "emu-dev-cli tidy fix {--dry-run,--upload}",
                UploadSegmentKind.EMU_TIDY_UPLOAD,
            ),
            (
                "emu-dev-cli tidy fix --up",
                UploadSegmentKind.EMU_TIDY_UPLOAD,
            ),
            ("mise -- presubmit", UploadSegmentKind.MISE_UPLOAD),
            ("mise run -- submit", UploadSegmentKind.MISE_UPLOAD),
            ("mise run submit --version", UploadSegmentKind.MISE_UPLOAD),
            ("mise -q run presubmit", UploadSegmentKind.MISE_UPLOAD),
            ("mise -C /repo presubmit", UploadSegmentKind.MISE_UPLOAD),
            ("mise run -q submit", UploadSegmentKind.MISE_UPLOAD),
            ("mise r presubmit", UploadSegmentKind.MISE_UPLOAD),
            ("mise run --yes submit", UploadSegmentKind.MISE_UPLOAD),
            ('mise --cd="$DIR" presubmit', UploadSegmentKind.MISE_UPLOAD),
            ("mise run $TASK", UploadSegmentKind.MISE_UPLOAD),
            ("mise run lint ::: presubmit", UploadSegmentKind.MISE_UPLOAD),
            ("mise r lint --fix ::: submit", UploadSegmentKind.MISE_UPLOAD),
            ("mise run lint ::: $TASK", UploadSegmentKind.MISE_UPLOAD),
            ('mise run lint ::: "$TASK"', UploadSegmentKind.MISE_UPLOAD),
            ('mise run lint "$SEP" presubmit', UploadSegmentKind.MISE_UPLOAD),
            ("mise run --help ::: presubmit", UploadSegmentKind.MISE_UPLOAD),
            ("mise ::: presubmit", UploadSegmentKind.MISE_UPLOAD),
            ("mise run ::: presubmit", UploadSegmentKind.MISE_UPLOAD),
            ("mise run -- ::: presubmit", UploadSegmentKind.MISE_UPLOAD),
            ("mise run lint ::: ::: presubmit", UploadSegmentKind.MISE_UPLOAD),
            ('mise -C"$EMPTY" run lint', UploadSegmentKind.MISE_UPLOAD),
            ('mise -j"$EMPTY" run lint', UploadSegmentKind.MISE_UPLOAD),
            ('mise -E"$EMPTY" run lint', UploadSegmentKind.MISE_UPLOAD),
            ("pypy3 /opt/repo upload", UploadSegmentKind.REPO_UPLOAD),
            ("py3 /opt/repo.py upload", UploadSegmentKind.REPO_UPLOAD),
            (
                "python3.13t /opt/emu_dev_cli.py gerrit upload",
                UploadSegmentKind.EMU_GERRIT_UPLOAD,
            ),
            (
                "python3-dbg /opt/__main__.py gerrit upload",
                UploadSegmentKind.EMU_GERRIT_UPLOAD,
            ),
            (
                "python3d /opt/emu-dev-cli.py gerrit upload",
                UploadSegmentKind.EMU_GERRIT_UPLOAD,
            ),
            ("emu-dev-cli -vv gerrit upload", UploadSegmentKind.EMU_GERRIT_UPLOAD),
            (
                'emu-dev-cli gerrit "--host"="$H" upload',
                UploadSegmentKind.EMU_GERRIT_UPLOAD,
            ),
            (
                "emu-dev-cli gerrit '--host'=\"$H\" upload",
                UploadSegmentKind.EMU_GERRIT_UPLOAD,
            ),
        ):
            seg = tuple(iter_normalized_shell_segments(upload_cmd))[0]
            with self.subTest(upload_cmd=upload_cmd):
                self.assertEqual(classify_upload_segment(seg), expected)

        for non_upload in (
            "mise -q run lint",
            "mise -q --help",
            "mise run -q --help",
            "mise -V",
            "mise -C/tmp/a=b run lint",
            'mise -C"/tmp/$DIR" run lint',
            "mise run lint ::: test",
            'mise run lint "$FILE"',
            "mise -C /repo test",
            "mise r check",
            "mise gum",
            "emu-dev-cli tidy fix -- --upload",
        ):
            seg = tuple(iter_normalized_shell_segments(non_upload))[0]
            with self.subTest(non_upload=non_upload):
                self.assertIsNone(classify_upload_segment(seg))

        # `--version` is pure help ONLY standalone; never trailing a subcmd.
        self.assertTrue(is_pure_help_args(("--version",)))
        self.assertTrue(is_pure_help_args(("submit", "--help")))
        self.assertFalse(is_pure_help_args(("submit", "--version")))
        self.assertFalse(is_pure_help_args(("run", "submit", "--version")))


class ArgparseExhaustivenessTest(unittest.TestCase):
    """Prevents new `emu-dev-cli gerrit` subcommands/flags from drifting."""

    def test_every_registered_gerrit_subcommand_is_classified_and_verified(self) -> None:
        gerrit_parser = _build_gerrit_parser()
        top_choices = _subcommand_choices(gerrit_parser)
        self.assertEqual(
            set(top_choices.keys()),
            set(_EMU_GERRIT_TIER_EXPECTATIONS.keys()),
            msg="Classify new `emu-dev-cli gerrit` subcommands in this table.",
        )
        stack_choices = _subcommand_choices(top_choices["stack"])
        self.assertEqual(
            set(stack_choices.keys()),
            set(_EMU_GERRIT_STACK_TIER_EXPECTATIONS.keys()),
            msg="Classify new `emu-dev-cli gerrit stack` subcommands in this table.",
        )

        sample_cmds: Mapping[str, str] = {
            "checkout": "emu-dev-cli gerrit checkout 43991426",
            "comments": "emu-dev-cli gerrit comments 43991426",
            "list": "emu-dev-cli gerrit list",
            "ping-for-review": "emu-dev-cli gerrit ping-for-review --cl 43991426",
            "reply": 'emu-dev-cli gerrit reply 43991426 --message "Done."',
            "resume": "emu-dev-cli gerrit resume 43991426",
            "ui": "emu-dev-cli gerrit ui --no-browser",
            "upload": "emu-dev-cli gerrit upload",
            "wait": "emu-dev-cli gerrit wait 43991426",
        }
        for subcmd, tier in _EMU_GERRIT_TIER_EXPECTATIONS.items():
            if tier != "GROUP":
                _assert_command_tier(self, sample_cmds[subcmd], tier)

        stack_samples: Mapping[str, str] = {
            "pre-upload": "emu-dev-cli gerrit stack pre-upload",
            "status": "emu-dev-cli gerrit stack status",
            "sync": "emu-dev-cli gerrit stack sync",
            "watch": "emu-dev-cli gerrit stack watch --timeout 10",
        }
        for subcmd, tier in _EMU_GERRIT_STACK_TIER_EXPECTATIONS.items():
            _assert_command_tier(self, stack_samples[subcmd], tier)

        _assert_command_tier(
            self,
            "emu-dev-cli gerrit stack watch --no-rebase --timeout 10",
            "READONLY",
        )
        for presub_cmd in (
            "emu-dev-cli gerrit stack watch --no-rebase --presubmit",
            "emu-dev-cli gerrit stack watch --no-rebase --presub",
        ):
            _assert_command_tier(self, presub_cmd, "INTERACTIVE_REVIEW")
        for ping_cmd in (
            "emu-dev-cli gerrit stack watch --no-rebase --ping alice",
            "emu-dev-cli gerrit stack watch --no-rebase --ping-reviewers",
            "emu-dev-cli gerrit stack watch --no-rebase --ping-r",
        ):
            _assert_command_tier(self, ping_cmd, "AUTONOMOUS_ONLY")

    def test_every_emu_dev_cli_gerrit_flag_arity_matches_tables(self) -> None:
        gerrit_parser = _build_gerrit_parser()
        choices = _subcommand_choices(gerrit_parser)
        value_flags, bool_flags = _partition_parser_flags(gerrit_parser)

        # Strict per-group check: every value flag registered on `comments` or
        # `stack` (including short flags) must belong to that group's table.
        for grp in ("comments", "stack"):
            grp_vals, grp_bools = _partition_parser_flags(choices[grp])
            grp_table = gerrit_cli_tables.get_group_value_flags(grp)
            with self.subTest(group=grp):
                self.assertEqual(sorted(grp_vals - grp_table), [])
                self.assertEqual(sorted(grp_bools & grp_table), [])

        all_known_values = (
            set(gerrit_cli_tables.GERRIT_SHARED_VALUE_FLAGS)
            | set(_EMU_GERRIT_NON_GROUP_VALUE_FLAGS)
        )
        for vset in gerrit_cli_tables.GROUP_CHILD_VALUE_FLAGS.values():
            all_known_values.update(vset)
        self.assertEqual(sorted(value_flags - all_known_values), [])
        self.assertEqual(
            sorted(_EMU_GERRIT_NON_GROUP_VALUE_FLAGS - value_flags), []
        )
        self.assertEqual(
            sorted(bool_flags & gerrit_cli_tables.GERRIT_SHARED_VALUE_FLAGS), []
        )

    _CLI_MAIN_CACHE = None

    @classmethod
    def _load_cli_main_module(cls):
        if cls._CLI_MAIN_CACHE is not None:
            return cls._CLI_MAIN_CACHE
        main_path = (
            Path(gerrit_cli_tables.__file__).absolute().parents[2]
            / "__main__.py"
        )
        saved_path = list(sys.path)
        try:
            spec = importlib.util.spec_from_file_location(
                "emu_dev_cli_main_under_test", main_path
            )
            if spec is None or spec.loader is None:
                raise AssertionError(
                    f"Failed to create import spec for {main_path}"
                )
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
        finally:
            sys.path[:] = saved_path
        cls._CLI_MAIN_CACHE = mod
        return mod

    def test_emu_dev_cli_global_flags_match_upload_sibling_tables(self) -> None:
        cli_main = self._load_cli_main_module()
        root = StrictArgumentParser(prog="emu-dev-cli")
        cli_main.register_global_flags(root)
        val_flags, bool_flags = _partition_parser_flags(root)
        self.assertEqual(bool_flags, EMU_GLOBAL_BOOL_FLAGS)
        self.assertEqual(val_flags, EMU_GLOBAL_VALUE_FLAGS)

    def test_strict_argument_parser_disables_abbrev_recursively(self) -> None:
        class _StopAfterBuild(BaseException):
            pass

        cli_main = self._load_cli_main_module()
        captured: list[argparse.ArgumentParser] = []

        def _capture_parser(parser_self: argparse.ArgumentParser, *_a, **_kw):
            captured.append(parser_self)
            raise _StopAfterBuild()

        with (
            mock.patch.object(cli_main, "ensure_utf8_stdio", return_value=None),
            mock.patch.object(
                cli_main.StrictArgumentParser, "parse_args", _capture_parser
            ),
        ):
            with self.assertRaises(_StopAfterBuild):
                cli_main.main()

        self.assertEqual(len(captured), 1)
        root = captured[0]
        seen_paths: list[str] = []

        def _check_all(parser: argparse.ArgumentParser, path: str) -> None:
            seen_paths.append(path)
            self.assertFalse(
                parser.allow_abbrev,
                msg=f"Subparser {path!r} must have allow_abbrev=False",
            )
            for action in parser._actions:
                if isinstance(action, argparse._SubParsersAction):
                    for name, child in action.choices.items():
                        _check_all(child, f"{path} {name}")

        _check_all(root, "emu-dev-cli")
        self.assertGreaterEqual(len(seen_paths), 24)
        # Direct registration onto plain ArgumentParser also sets False.
        plain = argparse.ArgumentParser(prog="emu-dev-cli")
        p_subs = plain.add_subparsers(dest="subcommand")
        g_parser = GerritCommand().register(p_subs)
        _check_all(g_parser, "emu-dev-cli gerrit")


class ResolveActorPolicyContractTest(unittest.TestCase):
    """Tests real `resolve_actor_policy()` outputs (not `for_testing` fakes)."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.roots = _empty_probe_roots(self.root)
        self.store = SessionLedgerStore(base_dir=self.root / "ledger")

    def test_human_default_and_explicit_zero_unlock_gerrit_review(self) -> None:
        for env in ({}, {ENV_DISABLE_REMOTE_MUTATION: "0"}):
            with self.subTest(env=env):
                policy = resolve_actor_policy(
                    env=env,
                    uid_provider=lambda: (1000, "devuser"),
                    uid_lookup=lambda _uid: "devuser",
                    probe_roots=self.roots,
                )
                self.assertEqual(policy.actor_kind, ActorKind.HUMAN)
                self.assertFalse(policy.can_mutate_remote)
                self.assertFalse(policy.remote_mutation_disabled)
                self.assertTrue(policy.can_review_gerrit)
                self.assertEqual(policy.state_gate_mode, StateGateMode.ADVISORY)
                self.assertEqual(
                    _run_pre_tool(
                        "emu-dev-cli gerrit comments 43991426", policy, self.store
                    )["decision"],
                    HookDecision.ALLOW.value,
                )
                self.assertEqual(
                    _run_pre_tool(
                        'emu-dev-cli gerrit reply 43991426 --message "Done."',
                        policy,
                        self.store,
                    )["decision"],
                    HookDecision.ALLOW.value,
                )

    def test_human_locked_via_env_disables_gerrit_reply_but_allows_read(self) -> None:
        locked = resolve_actor_policy(
            env={ENV_DISABLE_REMOTE_MUTATION: "1"},
            uid_provider=lambda: (1000, "devuser"),
            uid_lookup=lambda _uid: "devuser",
            probe_roots=self.roots,
        )
        self.assertEqual(locked.actor_kind, ActorKind.HUMAN)
        self.assertTrue(locked.remote_mutation_disabled)
        self.assertFalse(locked.can_mutate_remote)
        self.assertFalse(locked.can_review_gerrit)
        self.assertEqual(
            _run_pre_tool(
                'emu-dev-cli gerrit reply 43991426 --message "Done."',
                locked,
                self.store,
            )["decision"],
            HookDecision.DENY.value,
        )
        self.assertEqual(
            _run_pre_tool(
                "emu-dev-cli gerrit comments 43991426", locked, self.store
            )["decision"],
            HookDecision.ALLOW.value,
        )

    def test_ambiguous_identities_fail_closed(self) -> None:
        for amb_env, amb_uid in (
            ({}, (99999, None)),
            ({}, (0, "root")),
            ({"SUDO_UID": "1000"}, (1000, "devuser")),
        ):
            with self.subTest(env=amb_env, uid=amb_uid):
                policy = resolve_actor_policy(
                    env=amb_env,
                    uid_provider=lambda pair=amb_uid: pair,
                    uid_lookup=lambda _uid: "devuser",
                    probe_roots=self.roots,
                )
                self.assertEqual(policy.actor_kind, ActorKind.AMBIGUOUS)
                self.assertFalse(policy.can_mutate_remote)
                self.assertFalse(policy.can_review_gerrit)

    def test_role_agent_requires_active_credential_and_respects_lock(self) -> None:
        uncred = resolve_actor_policy(
            env={},
            uid_provider=lambda: (2000, "groupagent-emulator"),
            uid_lookup=lambda _uid: "groupagent-emulator",
            probe_roots=self.roots,
        )
        self.assertEqual(uncred.actor_kind, ActorKind.GROUP_AGENT)
        self.assertFalse(uncred.can_mutate_remote)
        self.assertFalse(uncred.can_review_gerrit)
        self.assertEqual(uncred.state_gate_mode, StateGateMode.ENFORCE)

        role_cred_dir = self.root / "role_creds"
        role_cred_dir.mkdir()
        (role_cred_dir / "loas-groupagent-emulator.loas2credentials").write_bytes(
            b"dummy"
        )
        role_roots = CredentialProbeRoots(
            loas_credentials_cache_dirs=(role_cred_dir,),
            loas_ccache_dirs=self.roots.loas_ccache_dirs,
            tmp_dir=self.roots.tmp_dir,
            sso_ccache_dirs=self.roots.sso_ccache_dirs,
            capsule_lfa_role_file=self.roots.capsule_lfa_role_file,
            gitcookies_path=self.roots.gitcookies_path,
        )
        verified = resolve_actor_policy(
            env={},
            uid_provider=lambda: (2000, "groupagent-emulator"),
            uid_lookup=lambda _uid: "groupagent-emulator",
            probe_roots=role_roots,
        )
        self.assertEqual(verified.actor_kind, ActorKind.GROUP_AGENT)
        self.assertTrue(verified.can_mutate_remote)
        self.assertTrue(verified.can_review_gerrit)
        self.assertEqual(verified.state_gate_mode, StateGateMode.ENFORCE)

        locked = resolve_actor_policy(
            env={ENV_DISABLE_REMOTE_MUTATION: "1"},
            uid_provider=lambda: (2000, "groupagent-emulator"),
            uid_lookup=lambda _uid: "groupagent-emulator",
            probe_roots=role_roots,
        )
        self.assertFalse(locked.can_mutate_remote)
        self.assertFalse(locked.can_review_gerrit)


class _LedgerTestCase(unittest.TestCase):
    """Shared base providing a cleaned-up temporary `SessionLedgerStore`."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = SessionLedgerStore(base_dir=Path(tmp.name))


class GerritCommentsAndAliasesContractTest(_LedgerTestCase):
    """Covers `emu-dev-cli gerrit comments` and short-flag guardrails."""

    def test_emu_dev_cli_gerrit_comments_positional_and_flags_allowed(self) -> None:
        readonly_cmds = (
            "emu-dev-cli gerrit comments",
            "emu-dev-cli gerrit comments 43991426",
            'emu-dev-cli gerrit comments "43991426"',
            "emu-dev-cli gerrit comments '43991426'",
            "emu-dev-cli gerrit comments HEAD",
            "emu-dev-cli gerrit comments HEAD~1",
            "emu-dev-cli gerrit comments ag/43991426",
            "emu-dev-cli gerrit comments Id74ae193331c1f1917bf57b7f8d55ff0cb000f05",
            (
                f"emu-dev-cli gerrit comments "
                f"{_GERRIT_HOST}/c/platform/hardware/google/aemu/+/43991426"
            ),
            "emu-dev-cli gerrit comments --all-threads --context-lines 5 43991426",
            "emu-dev-cli gerrit comments --output /tmp/out.md 43991426",
            "emu-dev-cli gerrit comments --output publish 43991426",
            "emu-dev-cli gerrit comments --repo . --output /tmp/out.md",
            "emu-dev-cli --json gerrit comments 43991426",
            "emu-dev-cli cr comments 43991426",
            "emu-dev-cli cr comments --context-lines 3 HEAD",
        )
        for cmd in readonly_cmds:
            _assert_command_tier(self, cmd, "READONLY", via_hook_store=self.store)

    def test_direct_evaluate_gerrit_subcommand_default_is_emu_cli_false(self) -> None:
        go_cmd = "gerrit comments 43991426"
        go_seg = tuple(iter_normalized_shell_segments(go_cmd))[0]
        verdict = gerrit_cli_guards.evaluate_gerrit_subcommand(
            go_cmd,
            go_seg,
            ("comments", "43991426"),
            _HUMAN,
            allow_missing_notify_rewrite=False,
        )
        self.assertIsNotNone(verdict)
        self.assertFalse(verdict[0])  # type: ignore[index]

        emu_cmd = "emu-dev-cli gerrit comments 43991426"
        emu_seg = tuple(iter_normalized_shell_segments(emu_cmd))[0]
        emu_verdict = gerrit_cli_guards.evaluate_gerrit_subcommand(
            emu_cmd,
            emu_seg,
            ("comments", "43991426"),
            _HUMAN,
            allow_missing_notify_rewrite=False,
            is_emu_cli=True,
        )
        self.assertIsNone(emu_verdict)

    def test_dynamic_glob_brace_and_unquoted_flag_smuggling_fail_closed(self) -> None:
        blocked_cmds = (
            "emu-dev-cli gerrit comments $CL",
            'emu-dev-cli gerrit comments "$CL"',
            "gerrit comments list $EXTRA",
            'gerrit comments list "$EXTRA"',
            "gerrit comments --change $CL list",
            "gerrit comments --change=$CL list",
            'gerrit comments --change="$CL"$EXTRA list',
            'gerrit comments --change "$@" list',
            'gerrit comments --change "${arr[@]}" list',
            "gerrit comments -m$EXTRA list",
            "gerrit comments {list,publish} --change=123",
            "gerrit comments p* --change=123",
            "gerrit {list,submit} 123",
            "gerrit --host $H list",
            "gerrit --host=$H list",
            "emu-dev-cli --log-file $F gerrit list",
            "emu-dev-cli --j gerrit submit 123",
            "emu-dev-cli --verb gerrit list",
            "critique --format $F info 123",
            "critique readonly --format $F view 123",
            "gerrit code-owners list -n $N",
            "gerrit reviewers add --cc $EMAIL --change=123",
            "gerrit attention --list --change=$CL",
            'gerrit attention --list --change 123 "$EXTRA"',
            "gerrit reviewers list --change=123 $EXTRA",
            'gerrit reviewers list --change=123 "$EXTRA"',
            "gerrit stack watch --no-rebase --topic $T",
            'gerrit stack watch --no-rebase "$EXTRA"',
            "gerrit comments publish --change=123 --notify=OWNER --message $MSG",
            # Leading `--` and dynamic top-level `emu-dev-cli` subcommand checks.
            'emu-dev-cli "$CMD" ping-for-review --cl 43991426',
            "emu-dev-cli {gerrit,status} upload",
            "emu-dev-cli g* reply 123",
            "emu-dev-cli -- --unknown",
            "gerrit -- --unknown",
            "critique --unknown view",
            "critique --format",
            "critique -- --unknown",
            # Double-quoted multi-word indirect / prefix / line-continued arrays.
            'gerrit comments --change "${!ref}" list',
            'gerrit comments --change "${!PRE_@}" list',
            'gerrit comments --change "${arr[\\\n@]}" list',
            'gerrit comments --change "${\\\n@}" list',
            'gerrit comments --change "${\\\n@:1:2}" list',
            'gerrit --host "${\\\n@}" list',
            'emu-dev-cli --log-file "${\\\n@}" gerrit list',
            'critique --format "${\\\n@}" info 123',
            # Findings post flags in GROUP_CHILD_VALUE_FLAGS["findings"].
            "gerrit findings post --file $FILE --change=123 --message=ok",
            "gerrit findings post --start-line $L --change=123 --message=ok",
            "gerrit findings post --end-line $L --change=123 --message=ok",
            # Sudo protection across every `CHAT_CLI_EXES` spelling.
            "sudo chat-cli list",
            "sudo chat_cli list",
            "sudo gchat-cli send hi",
            "sudo gchat_cli list",
            # Unblocked `--notify` smuggling past leading `--` & clustering.
            "gerrit -- vote Code-Review 1 --change=123",
            "gerrit -- messages post --change=123 --message=hi",
            "gerrit -- comments publish --change=123 --notify=ALL",
            "gerrit comments -- publish --change=123 --notify=ALL",
            "gerrit comments -qm list publish --change=123 --notify=ALL",
            "gerrit messages -qm list post --change=123",
            "gerrit comments -qm$EXTRA list",
            "gerrit comments publish --change=123 --notify=OWNER -qm $MSG",
            # `submit --version` / `-- submit --help` never pass as pure help.
            "gerrit submit HEAD --version",
            "gerrit -- submit --help",
        )
        for cmd in blocked_cmds:
            _assert_command_tier(
                self, cmd, "ALWAYS_DENY", via_hook_store=self.store
            )

        # Direct Python API callers without lexer metadata still sniff operands.
        dummy_seg = ScannedShellSegment(raw_text="gerrit", start=0, end=6)
        v_crit = external_cli_guards.evaluate_critique_command(
            ["--format", "$F", "info", "123"], _HUMAN
        )
        self.assertIsNotNone(v_crit)
        self.assertFalse(v_crit[0])
        v_ger = gerrit_cli_guards.evaluate_gerrit_subcommand(
            "gerrit comments list --change=$CL",
            dummy_seg,
            ["comments", "list", "--change=$CL"],
            _HUMAN,
            allow_missing_notify_rewrite=False,
        )
        self.assertIsNotNone(v_ger)
        self.assertFalse(v_ger[0])

    def test_short_flag_clusters_and_empty_suffix_guards(self) -> None:
        # Short-flag clustering `-qf` / `-qm` consumes operand before verb.
        _assert_command_tier(
            self,
            "gerrit commit-msg -qf get set --change=123",
            "AUTONOMOUS_ONLY",
            via_hook_store=self.store,
        )
        # Forged `-qm --notify=OWNER` keeps `--notify=OWNER` as message value;
        # auto-rewrite injects the real `--notify=OWNER` on publish.
        rw_cluster = command_rewrite.rewrite_command_if_needed(
            "gerrit comments publish --change=123 -qm --notify=OWNER",
            actor_policy=_HUMAN,
        )
        self.assertIsNotNone(rw_cluster)
        self.assertEqual(
            rw_cluster[0],
            "gerrit comments publish --notify=OWNER --change=123 -qm --notify=OWNER",
        )
        # Dynamic short-flag suffixes that can expand to empty (`-m"$EMPTY"`,
        # `-f"$EMPTY"`, `-qm"$EMPTY"`) flip arity at runtime and must deny.
        for empty_cmd in (
            'gerrit comments publish --change=123 -m"$EMPTY" --notify=OWNER',
            'gerrit comments publish --change=123 -qm"$EMPTY" --notify=ALL',
            'gerrit commit-msg -f"$EMPTY" get --change=123',
            'gerrit messages -m"$EMPTY" list --change=123',
        ):
            with self.subTest(empty_cmd=empty_cmd):
                _assert_command_tier(
                    self, empty_cmd, "ALWAYS_DENY", via_hook_store=self.store
                )
        # Leading `--` blocks both `comments publish` verification & rewrite.
        for sep_cmd in (
            "gerrit -- comments publish --notify=OWNER --change=123",
            "emu-dev-cli -- gerrit comments publish --notify=OWNER --change=123",
            "gerrit comments -- publish --notify=OWNER --change=123",
        ):
            with self.subTest(sep_cmd=sep_cmd):
                _assert_command_tier(
                    self, sep_cmd, "ALWAYS_DENY", via_hook_store=self.store
                )
        for no_rw in (
            "gerrit -- comments publish --change=123",
            "emu-dev-cli -- gerrit comments publish --change=123",
            'gerrit comments publish --change=123 -m"$EMPTY"',
        ):
            with self.subTest(no_rw=no_rw):
                self.assertIsNone(
                    command_rewrite.rewrite_command_if_needed(
                        no_rw, actor_policy=_HUMAN
                    )
                )

class PythonLauncherAndExternalCliContractTest(_LedgerTestCase):
    """Covers Python launcher unwrapping, `gchat` guards, and quoted options."""

    def test_python_launcher_unwrapping_via_shell_wrappers(self) -> None:
        # Static benign `-u` flags reach `_dispatch_cli_target` and separate
        # read-only from mutating invocations for `pypy3` / `python3.13t` /
        # `python3-dbg` / `py3`.
        for safe_py in (
            "pypy3 --version",
            "pypy3 -u /tmp/critique.py info 123",
            "python3.13t -B /tmp/gerrit.py list",
            "python3-dbg /path/to/__main__.py gerrit status",
            "py3 -u /tmp/normal_script.py",
        ):
            with self.subTest(safe_py=safe_py):
                self.assertIsNone(
                    evaluate_gerrit_mutation_command(
                        safe_py, actor_policy=_HUMAN
                    )
                )
        for mut_py, expected_tier in (
            (
                "pypy3 -u /tmp/critique.py mail --cl=123",
                "AUTONOMOUS_ONLY",
            ),
            (
                "python3.13t /path/to/emu_dev_cli.py gerrit ping-for-review --cl 43991426",
                "AUTONOMOUS_ONLY",
            ),
            (
                "python3-dbg /path/to/__main__.py gerrit ping-for-review --cl 43991426",
                "AUTONOMOUS_ONLY",
            ),
            (
                "python3 /path/to/emu-dev-cli.py gerrit ping-for-review --cl 43991426",
                "AUTONOMOUS_ONLY",
            ),
        ):
            with self.subTest(mut_py=mut_py):
                _assert_command_tier(
                    self, mut_py, expected_tier, via_hook_store=self.store
                )
        # Unrecognized options, dynamic script paths, and inline execution on
        # extended `PYTHON_BIN_RE` binaries fail closed via `shell_wrappers`.
        for blocked_py in (
            "pypy3 -uW ignore gob-curl.py -X POST "
            "https://android-review.googlesource.com/a/changes/123/submit",
            "python3.13t -Wonce critique.py mail --cl=123",
            "python3-dbg --jit off critique.py mail --cl=123",
            'pypy3 "--check-hash-based-pycs=$MODE" critique.py mail --cl=123',
            'pypy3 "$DIR/critique.py" mail --cl=123',
            "pypy3 $DIR/critique.py mail --cl=123",
            "pypy3 -m critique mail --cl=123",
            "python3.13t -c 'print(1)'",
            "pypy3 -",
        ):
            with self.subTest(blocked_py=blocked_py):
                _assert_command_tier(
                    self, blocked_py, "ALWAYS_DENY", via_hook_store=self.store
                )

    def test_gchat_readonly_and_target_user_impersonation_guard(self) -> None:
        # Real `gchat` and `gchat readonly` subcommands with root flags.
        for safe_gchat in (
            "gchat readonly list-spaces",
            "gchat readonly list-messages --space=s",
            "gchat readonly search-messages --query=hi",
            'gchat readonly search-messages --query "$QUERY"',
            "gchat readonly read-thread --thread=t",
            "gchat --json readonly list-spaces",
            'gchat "--project_number=$P" readonly list-spaces',
            "gchat readonly --json list-spaces",
        ):
            _assert_command_tier(
                self, safe_gchat, "READONLY", via_hook_store=self.store
            )
        _assert_command_tier(
            self,
            "gchat readonly send --space=s --text=hi",
            "AUTONOMOUS_ONLY",
            via_hook_store=self.store,
        )
        _assert_command_tier(
            self,
            "gchat readonly watch-events --force",
            "AUTONOMOUS_ONLY",
            via_hook_store=self.store,
        )
        # `--target_user` fails closed both before AND after the verb.
        for denied_gchat in (
            'gemini-agents-gchat readonly "$SUB"',
            "gchat --target_user alice readonly list-spaces",
            "gchat readonly list-spaces --target_user alice",
            "gchat list-spaces --target_user=alice",
            'gchat list-spaces "--target_user=$U"',
            "gchat list-spaces --target-user alice",
            "gchat readonly list-spaces $FLAG",
        ):
            with self.subTest(denied_gchat=denied_gchat):
                _assert_command_tier(
                    self, denied_gchat, "ALWAYS_DENY", via_hook_store=self.store
                )

    def test_brace_and_glob_short_flag_clusters_fail_closed(self) -> None:
        for cmd in (
            "gerrit comments publish --notify=OWNER -{q,q}m --notify=ALL --change=123",
            "gerrit comments publish --notify=OWNER -{1..2}m --notify=ALL --change=123",
            "gerrit comments publish --notify=OWNER -*m --notify=ALL --change=123",
            "gerrit messages -{q,q}m post --change=123",
            "gerrit commit-message -{q,q}f set --change=123",
            "gerrit reviewers suggest -{v,v}q --ready --change=123",
            "gerrit comments publish --{notify,tag}=ALL --change=123",
        ):
            with self.subTest(cmd=cmd):
                _assert_command_tier(
                    self, cmd, "ALWAYS_DENY", via_hook_store=self.store
                )
        for bad_rewrite in (
            "gerrit comments -{q,q}m publish --change=123",
            "gerrit comments publish --change=123 -{q,q}m --notify=ALL",
            "gerrit comments publish --change=123 -*m --notify=ALL",
        ):
            with self.subTest(bad_rewrite=bad_rewrite):
                self.assertIsNone(
                    command_rewrite.rewrite_command_if_needed(
                        bad_rewrite, actor_policy=_HUMAN
                    )
                )

    def test_clustered_emu_globals_and_quoted_dynamic_eq_flags(self) -> None:
        for safe_cmd in (
            "emu-dev-cli -vv gerrit list",
            "emu-dev-cli -vq gerrit status",
            'emu-dev-cli "--log-file=$LOG" gerrit list',
            'gerrit comments list "--change=$CL"',
            'gerrit "--host=$HOST" list',
            'critique "--format=$FMT" info 123',
            "gerrit '--host'=\"$HOST\" list",
        ):
            with self.subTest(safe_cmd=safe_cmd):
                _assert_command_tier(
                    self, safe_cmd, "READONLY", via_hook_store=self.store
                )
        for denied_cmd in (
            'gerrit comments list "--change=$@"',
            'gerrit comments list "--change=${!ref}"',
            'gerrit "--host=$@" list',
            'emu-dev-cli "--log-file=$@" gerrit list',
            'critique "--format=$@" info 123',
            'gerrit "--$FLAG=1" list',
            'gerrit comments publish "--notify=$MODE" --change=123',
            'gerrit comments list "-mhello $USER"',
            'gerrit comments list "-mfoo=bar $USER"',
        ):
            with self.subTest(denied_cmd=denied_cmd):
                _assert_command_tier(
                    self, denied_cmd, "ALWAYS_DENY", via_hook_store=self.store
                )
        # Escapes/backslashes inside a flag value after `=` remain allowed.
        _assert_command_tier(
            self,
            'gerrit comments list "--message=C:\\\\tmp\\\\$FILE"',
            "READONLY",
            via_hook_store=self.store,
        )
        # Double-quoted dynamic positional after `publish` must NOT rewrite.
        self.assertIsNone(
            command_rewrite.rewrite_command_if_needed(
                'gerrit comments publish "$EXTRA"', actor_policy=_HUMAN
            )
        )
        # `--actor-policy` overrides inside `emu-dev-cli` always deny,
        # including quoted dynamic forms placed after the subcommand.
        for ap_cmd in (
            "emu-dev-cli --actor-policy=autonomous gerrit list",
            'emu-dev-cli gerrit list "--actor-policy=$P"',
            "emu-dev-cli gerrit list '--actor-policy'=\"$P\"",
        ):
            with self.subTest(ap_cmd=ap_cmd):
                _assert_command_tier(
                    self, ap_cmd, "ALWAYS_DENY", via_hook_store=self.store
                )
        rw = command_rewrite.rewrite_command_if_needed(
            'gerrit comments "--change=$CL" publish', actor_policy=_HUMAN
        )
        self.assertIsNotNone(rw)
        assert rw is not None
        self.assertEqual(
            rw[0], 'gerrit comments "--change=$CL" publish --notify=OWNER'
        )
        rw_host = command_rewrite.rewrite_command_if_needed(
            'gerrit "--host=$HOST" comments publish --change=123',
            actor_policy=_HUMAN,
        )
        self.assertIsNotNone(rw_host)
        assert rw_host is not None
        self.assertIn("publish --notify=OWNER", rw_host[0])

    def test_non_interpreter_py_tools_and_post_separator_readonly(self) -> None:
        # Non-interpreter `py*` developer tools are NOT hijacked as launchers.
        for tool_cmd in (
            "pytest critique.py mail",
            "pylint gerrit.py submit",
            "pyright gerrilla.py",
            "pydoc curl.py",
        ):
            with self.subTest(tool_cmd=tool_cmd):
                self.assertIsNone(
                    evaluate_gerrit_mutation_command(
                        tool_cmd, actor_policy=_HUMAN
                    )
                )
        # Post-`--` `readonly` namespace must NOT re-trigger `is_pure_help_args`.
        for post_sep_cmd in (
            "critique -- readonly mail --help",
            "gchat -- readonly send --help",
        ):
            with self.subTest(post_sep_cmd=post_sep_cmd):
                _assert_command_tier(
                    self,
                    post_sep_cmd,
                    "AUTONOMOUS_ONLY",
                    via_hook_store=self.store,
                )

class BazelAndRewriteContractTest(_LedgerTestCase):
    """Covers Bazel startup-flag normalization and publish command rewrites."""

    def test_bazel_rewrite_startup_flag_edge_cases(self) -> None:
        for untouched in (
            "bazel --nowatchfs help test",
            "bazel -- help test",
            "bazel --output_user_root test build //a:t",
            "bazel --unknown_startup_flag test //a:t",
            'bazel --output_base "$BASE" build //a:t',
        ):
            with self.subTest(untouched=untouched):
                self.assertIsNone(
                    command_rewrite.rewrite_command_if_needed(
                        untouched, actor_policy=_HUMAN
                    )
                )
        for src_cmd, want_cmd in (
            (
                "bazel --nowatchfs test //a:t",
                "bazel --nowatchfs test --test_output=errors //a:t",
            ),
            (
                'bazel "--output_base=$DIR" test //a:t',
                'bazel "--output_base=$DIR" test --test_output=errors //a:t',
            ),
            (
                "bazel test //a:t -- --test_output=all",
                "bazel test --test_output=errors //a:t -- --test_output=all",
            ),
        ):
            with self.subTest(src_cmd=src_cmd):
                rw = command_rewrite.rewrite_command_if_needed(
                    src_cmd, actor_policy=_HUMAN
                )
                self.assertIsNotNone(rw)
                assert rw is not None
                self.assertEqual(rw[0], want_cmd)

    def test_leading_double_dash_preserves_policy_tiers(self) -> None:
        _assert_command_tier(
            self,
            "emu-dev-cli -- gerrit ping-for-review --cl 43991426",
            "AUTONOMOUS_ONLY",
            via_hook_store=self.store,
        )
        _assert_command_tier(
            self,
            'emu-dev-cli -- gerrit reply 43991426 --message "hi"',
            "INTERACTIVE_REVIEW",
            via_hook_store=self.store,
        )
        _assert_command_tier(
            self,
            "emu-dev-cli gerrit stack -- watch --ping alice@google.com",
            "AUTONOMOUS_ONLY",
            via_hook_store=self.store,
        )
        _assert_command_tier(
            self,
            "gerrit attention -- list --add alice@google.com --change=123",
            "INTERACTIVE_REVIEW",
            via_hook_store=self.store,
        )
        _assert_command_tier(
            self,
            "gerrit reviewers -- list --ready --change=123",
            "INTERACTIVE_REVIEW",
            via_hook_store=self.store,
        )
        _assert_command_tier(
            self,
            "gerrit -- submit --change=123",
            "ALWAYS_DENY",
            via_hook_store=self.store,
        )
        auto_advisory = ActorPolicy.for_testing(
            actor_kind=ActorKind.GROUP_AGENT,
            state_gate_mode=StateGateMode.ADVISORY,
        )
        self.assertEqual(
            _run_pre_tool("gerrit -- submit --change=123", auto_advisory, self.store)[
                "decision"
            ],
            HookDecision.ALLOW.value,
        )
        _assert_command_tier(
            self, "emu-dev-cli -- gerrit list", "READONLY", via_hook_store=self.store
        )
        _assert_command_tier(
            self, "emu-dev-cli gerrit -- list", "READONLY", via_hook_store=self.store
        )
        _assert_command_tier(
            self, "critique -- readonly view --cl=123", "READONLY", via_hook_store=self.store
        )
        _assert_command_tier(
            self, "critique -- mail --version", "AUTONOMOUS_ONLY", via_hook_store=self.store
        )
        _assert_command_tier(
            self, "gchat -- list", "READONLY", via_hook_store=self.store
        )

    def test_quoted_dynamic_operands_and_pflag_booleans_allowed(self) -> None:
        for cmd in (
            'gerrit --host "$HOST" list',
            'emu-dev-cli --log-file "$LOG" gerrit list',
            'critique --format "$FMT" info 123',
            'gerrit code-owners list -n "$N"',
            'gerrit comments list --change="$CL"',
            'gerrit comments list --change "$CL"',
            'gerrit comments list --change "$(git rev-parse $BRANCH)"',
            'gerrit comments list --change "${#arr[@]}"',
            'gerrit comments list --change "${#@}"',
            'gerrit attention --list --change="$CL"',
            'gerrit comments publish --change=123 --notify=OWNER --message="$MSG"',
            'gerrit comments publish --change=123 --notify=OWNER --message "$MSG"',
            'gerrit comments publish --change=123 --notify=OWNER --message "$(cat $MSG_FILE)"',
            'gerrit comments publish --change=123 --notify=OWNER -m"$X=1"',
            'gerrit comments publish --change=123 --notify=OWNER -m"it\'s=ok"',
            'gerrit reviewers suggest --change=123 -q"o\'brien=1"',
            'gerrit reviewers add --change=123 "o\'brien@google.com"',
            "gerrit --staging=true info 43991426",
            "gerrit --json=true list",
            "critique --json=true readonly view --cl 123",
            "critique readonly --json=true view --cl 123",
            "gerrit comments --notify OWNER --change=123 publish",
        ):
            with self.subTest(quoted_ok=cmd):
                out = _run_pre_tool(cmd, _HUMAN, self.store)
                self.assertEqual(out["decision"], HookDecision.ALLOW.value)
        _assert_command_tier(
            self,
            'gerrit reviewers add --cc "$EMAIL" --change=123',
            "INTERACTIVE_REVIEW",
            via_hook_store=self.store,
        )

    def test_comments_publish_and_bazel_rewrite_edge_cases(self) -> None:
        for orig, want in (
            (
                "gerrit comments --change=123 publish",
                "gerrit comments --change=123 publish --notify=OWNER",
            ),
            (
                'gerrit comments --change="$CL" publish',
                'gerrit comments --change="$CL" publish --notify=OWNER',
            ),
            (
                'gerrit --host "$HOST" comments publish --change=123',
                'gerrit --host "$HOST" comments publish --notify=OWNER --change=123',
            ),
            (
                'gerrit comments publish --change=123 -m"--notify=OWNER"',
                'gerrit comments publish --notify=OWNER --change=123 -m"--notify=OWNER"',
            ),
            (
                "bazel test //a:t && bazel test //b:t",
                "bazel test --test_output=errors //a:t && bazel test --test_output=errors //b:t",
            ),
        ):
            with self.subTest(orig=orig):
                rw = command_rewrite.rewrite_command_if_needed(
                    orig, actor_policy=_HUMAN
                )
                self.assertIsNotNone(rw)
                self.assertEqual(rw[0], want)
        hook_rw = _run_pre_tool(
            "gerrit comments --change=123 publish", _HUMAN, self.store
        )
        self.assertEqual(hook_rw["decision"], HookDecision.ALLOW.value)
        self.assertEqual(
            hook_rw["overwrite"]["CommandLine"],
            "gerrit comments --change=123 publish --notify=OWNER",
        )
        # Help/version, existing dynamic `--notify`, and Bazel startup flag value.
        for untouched in (
            "gerrit comments publish --version",
            "gerrit comments publish --help=true",
            'gerrit comments publish --change=123 --notify="$VAL"',
            "bazel --output_user_root test build //a:all",
        ):
            with self.subTest(untouched=untouched):
                self.assertIsNone(
                    command_rewrite.rewrite_command_if_needed(
                        untouched, actor_policy=_HUMAN
                    )
                )

class CritiqueAndGerritAliasesContractTest(_LedgerTestCase):
    """Covers `critique` / Go `gerrit` read-only aliases and grouped flags."""

    def test_critique_readonly_aliases_vs_legacy_mutators(self) -> None:
        for ro_alias in (
            "describe",
            "show",
            "get",
            "details",
            "query",
            "presubmits",
            "checks",
            "list-findings",
            "is-owner",
            "attention-set",
            "semantic_search",
            "files",
            "metadata",
            "wait",
            "watch",
        ):
            _assert_command_tier(
                self, f"critique readonly {ro_alias} --cl=123", "READONLY"
            )
        for ns_only in ("attention", "description"):
            _assert_command_tier(
                self, f"critique readonly {ns_only} --cl=123", "READONLY"
            )
            _assert_command_tier(
                self, f"critique {ns_only} --cl=123", "AUTONOMOUS_ONLY"
            )

    def test_critique_readonly_flags_and_tool_specific_denial_hint(self) -> None:
        _assert_command_tier(
            self, "critique readonly --cl 123 view", "READONLY"
        )
        _assert_command_tier(
            self, "critique readonly --format json view 123", "READONLY"
        )
        _assert_command_tier(
            self, "critique readonly --format view bogus-verb", "AUTONOMOUS_ONLY"
        )
        _assert_command_tier(
            self, "critique readonly --unknown view", "ALWAYS_DENY"
        )
        denied = _run_pre_tool("critique mail --cl=123", _HUMAN, self.store)
        self.assertEqual(denied["decision"], HookDecision.DENY.value)
        self.assertNotIn("comments publish", str(denied["reason"]))

    def test_comments_drafts_flag_and_discard_drafts(self) -> None:
        self.assertIsNone(
            evaluate_gerrit_mutation_command(
                "gerrit comments --drafts --change=123", actor_policy=_AMBIGUOUS
            )
        )
        for cmd in (
            "gerrit comments --drafts publish --change=123",
            "gerrit comments --drafts post --change=123",
            "gerrit comments --drafts publish --change=123 --notify=ALL",
        ):
            with self.subTest(cmd=cmd):
                v_locked = evaluate_gerrit_mutation_command(
                    cmd, actor_policy=_HUMAN_LOCKED
                )
                self.assertIsNotNone(v_locked)
                self.assertFalse(v_locked[0])  # type: ignore[index]

        v_pub_ok = evaluate_gerrit_mutation_command(
            "gerrit comments publish --drafts PUBLISH_ALL_REVISIONS "
            "--change=123 --notify=OWNER",
            actor_policy=_HUMAN,
        )
        self.assertIsNotNone(v_pub_ok)
        self.assertTrue(v_pub_ok[0])  # type: ignore[index]
        for bad_notify in (
            'gerrit comments publish --drafts "--notify=OWNER" --change=123',
            "gerrit comments --drafts --notify=ALL publish --change=123",
            "gerrit comments --notify ALL publish --change=123",
        ):
            with self.subTest(bad_notify=bad_notify):
                v_bad = evaluate_gerrit_mutation_command(
                    bad_notify,
                    actor_policy=_HUMAN,
                    allow_missing_notify_rewrite=False,
                )
                self.assertIsNotNone(v_bad)
                self.assertFalse(v_bad[0])  # type: ignore[index]

        for cmd in (
            "gerrit comments discard-drafts --change=123",
            "emu-dev-cli gerrit comments discard-drafts --change=123",
        ):
            _assert_command_tier(
                self, cmd, "INTERACTIVE_REVIEW", via_hook_store=self.store
            )

    def test_unicode_reply_message_policy_tiers(self) -> None:
        _assert_command_tier(
            self,
            'emu-dev-cli gerrit reply 43991426 --message "Done 测试_🚀_é"',
            "INTERACTIVE_REVIEW",
            via_hook_store=self.store,
        )

    def test_go_gerrit_readonly_aliases_and_code_owners(self) -> None:
        alias_cmds = (
            "gerrit show 43991426",
            "gerrit get 43991426",
            "gerrit view 43991426",
            "gerrit detail 43991426",
            "gerrit details 43991426",
            "gerrit change_detail 43991426",
            "gerrit change-detail 43991426",
            "gerrit patch 43991426",
            "gerrit git-blame --repo platform/hardware/google/aemu foo.cc",
            "gerrit gitiles-blame --repo platform/hardware/google/aemu foo.cc",
            "gerrit change_files 43991426",
            "gerrit change-files 43991426",
            "gerrit list-files 43991426",
            "gerrit check-submit 43991426",
            'gerrit query "owner:self status:open"',
            "gerrit log --repo platform/hardware/google/aemu",
            "gerrit gitiles-log --repo platform/hardware/google/aemu",
            "gerrit commit --repo platform/hardware/google/aemu HEAD",
            "gerrit show-commit --repo platform/hardware/google/aemu HEAD",
            "gerrit gitiles-commit --repo platform/hardware/google/aemu HEAD",
            "gerrit find-experts --repo platform/hardware/google/aemu foo.cc",
            "gerrit experts --repo platform/hardware/google/aemu foo.cc",
            "gerrit repo-diff --repo platform/hardware/google/aemu HEAD",
            "gerrit code-owners list --repo platform/hardware/google/aemu",
            "gerrit code-owners status --change 43991426",
            "gerrit code-owners suggest --change 43991426",
            "gerrit commit-message get --change=43991426",
            "gerrit commit-message show --change=43991426",
            "gerrit commit-message read --change=43991426",
            "gerrit commit-message view --change=43991426",
            "gerrit commit-msg --change=43991426",
            "gerrit commit-msg get --change=43991426",
            "gerrit commit-msg show --change=43991426",
            "gerrit commit-msg read --change=43991426",
            "gerrit commit-msg view --change=43991426",
            "gerrit reviewers suggest --change=43991426 --query alice",
            "gerrit reviewers suggest --change=43991426 --query --ready",
            "gerrit reviewers suggest --change=43991426 -q --ready",
            "gerrit attention --list --change 43991426",
            "gerrit attention --list=true --change=43991426",
            'gerrit attention --list --reason "--add" --change 43991426',
            "emu-dev-cli gerrit stack watch --no-rebase --topic --ping",
        )
        for cmd in alias_cmds:
            for name, pol in _ALL_POLICIES:
                with self.subTest(cmd=cmd, policy=name):
                    verdict = evaluate_gerrit_mutation_command(
                        cmd, actor_policy=pol
                    )
                    self.assertIsNone(verdict, msg=f"got {verdict!r}")

    def test_grouped_subcommand_mutations_and_fail_closed_verbs(self) -> None:
        autonomous_only = (
            "gerrit comments bogus-action --change=123",
            "gerrit commit-message set --change=123 --message=hi",
            "gerrit commit-message update --change=123 --message=hi",
            "gerrit commit-message edit --change=123 --message=hi",
            "gerrit commit-message change --change=123 --message=hi",
            "gerrit commit-msg set --change=123 --message=hi",
            "gerrit commit-msg update --change=123 --message=hi",
            "gerrit commit-msg edit --change=123 --message=hi",
            "gerrit commit-msg change --change=123 --message=hi",
            "gerrit commit-msg -m hi set --change=123",
            "gerrit code-owners bogus --change=123",
            "gerrit attention bogus --change=123",
            "gerrit reviewers bogus --change=123",
            "emu-dev-cli gerrit stack watch --ping alice@google.com",
            "emu-dev-cli gerrit stack watch --no-rebase --ping-r",
        )
        for cmd in autonomous_only:
            _assert_command_tier(self, cmd, "AUTONOMOUS_ONLY")

        interactive_cmds = (
            "gerrit attention --change 123 --add alice@google.com",
            "gerrit attention --change 123 --remove alice@google.com",
            "gerrit attention --list --add=alice@google.com --change=123",
            "gerrit attention --list --remove alice@google.com --change=123",
            "gerrit attention list --add alice@google.com --change=123",
            "gerrit attention --list=false --change=123",
            "gerrit attention --list --list=false --change=123",
            "gerrit attention --list --list=0 --change=123",
            "gerrit attention --change=123",
            "gerrit reviewers suggest --ready --change=123",
            "gerrit reviewers suggest --cc --ready --change=123 --query alice",
            "emu-dev-cli gerrit stack watch --timeout 10",
            "emu-dev-cli gerrit stack watch --no-rebase --presubmit",
        )
        for cmd in interactive_cmds:
            _assert_command_tier(self, cmd, "INTERACTIVE_REVIEW")


class RemediationAndSymmetryContractTest(_LedgerTestCase):
    """Ensures guardrail denial hints succeed and CLI matches REST allowlist."""

    def test_denied_command_remediation_hints_evaluate_to_allow(self) -> None:
        for unsafe_cmd in (
            "gerrit vote Code-Review 1 --change=123",
            "gerrit messages post --change=123 --message=hi",
            "gerrit messages -m hi post --change=123",
        ):
            with self.subTest(unsafe_cmd=unsafe_cmd):
                denied = _run_pre_tool(unsafe_cmd, _HUMAN, self.store)
                self.assertEqual(denied["decision"], HookDecision.DENY.value)
                reason = str(denied["reason"])
                self.assertIn("emu-dev-cli gerrit reply", reason)
                self.assertIn("gob-curl", reason)
                self.assertIn('"notify": "OWNER"', reason)

        for fallback_cmd in (
            'emu-dev-cli gerrit reply 123 --message "Done."',
            (
                "gob-curl -sS -X POST "
                '-H "Content-Type: application/json" '
                '-d \'{"message": "Done.", "notify": "OWNER"}\' '
                f"{_GERRIT_HOST}/a/changes/123/revisions/current/review"
            ),
            "gerrit comment --change=123",
            "gerrit resolve --change=123",
            "gerrit comments publish --notify=OWNER --change=123",
            "gerrit comments publish --change=123",
        ):
            with self.subTest(fallback_cmd=fallback_cmd):
                out = _run_pre_tool(fallback_cmd, _HUMAN, self.store)
                self.assertEqual(out["decision"], HookDecision.ALLOW.value)

    def test_cli_vs_rest_route_symmetry_covers_every_route_spec(self) -> None:
        route_pairs: Mapping[str, tuple[tuple[str, str], ...]] = {
            "POST /changes/{id}/revisions/{rev}/review": ((
                "gerrit comments publish --notify=OWNER --change=123",
                (
                    "gob-curl -X POST "
                    '-d \'{"message":"ok","notify":"OWNER"}\' '
                    f"{_GERRIT_HOST}/a/changes/123/revisions/current/review"
                ),
            ),),
            "POST /changes/{id}/reviewers": ((
                "gerrit reviewers add --change=123 alice@google.com",
                f'gob-curl -X POST -d \'{{"reviewer":"alice@google.com"}}\' '
                f"{_GERRIT_HOST}/a/changes/123/reviewers",
            ),),
            "DELETE /changes/{id}/reviewers/{acct}": ((
                "gerrit reviewers remove --change=123 alice@google.com",
                f"gob-curl -X DELETE {_GERRIT_HOST}/a/changes/123/reviewers/alice",
            ),),
            "POST /changes/{id}/reviewers/{acct}/delete": ((
                "gerrit reviewers remove --change=123 alice@google.com",
                f"gob-curl -X POST -d '{{}}' "
                f"{_GERRIT_HOST}/a/changes/123/reviewers/alice/delete",
            ),),
            "POST /changes/{id}/attention": ((
                "gerrit attention --add alice@google.com --change=123",
                f'gob-curl -X POST -d \'{{"user":"alice@google.com"}}\' '
                f"{_GERRIT_HOST}/a/changes/123/attention",
            ),),
            "DELETE /changes/{id}/attention/{acct}": ((
                "gerrit attention --remove alice@google.com --change=123",
                f"gob-curl -X DELETE {_GERRIT_HOST}/a/changes/123/attention/alice",
            ),),
            "POST /changes/{id}/attention/{acct}/delete": ((
                "gerrit attention --remove alice@google.com --change=123",
                f"gob-curl -X POST -d '{{}}' "
                f"{_GERRIT_HOST}/a/changes/123/attention/alice/delete",
            ),),
            "PUT|DELETE /changes/{id}/topic": (
                (
                    "gerrit topic --set my-topic --change=123",
                    f'gob-curl -X PUT -d \'{{"topic":"my-topic"}}\' '
                    f"{_GERRIT_HOST}/a/changes/123/topic",
                ),
                (
                    "gerrit topic --delete --change=123",
                    f"gob-curl -X DELETE {_GERRIT_HOST}/a/changes/123/topic",
                ),
            ),
            "POST /changes/{id}/hashtags": (
                (
                    "gerrit hashtags --add tag1 --change=123",
                    f'gob-curl -X POST -d \'{{"add":["tag1"]}}\' '
                    f"{_GERRIT_HOST}/a/changes/123/hashtags",
                ),
                (
                    "gerrit hashtags --remove tag1 --change=123",
                    f'gob-curl -X POST -d \'{{"remove":["tag1"]}}\' '
                    f"{_GERRIT_HOST}/a/changes/123/hashtags",
                ),
            ),
        }
        registered_names = {r.name for r in GERRIT_AUTONOMOUS_MUTATION_ROUTES}
        self.assertEqual(set(route_pairs.keys()), registered_names)

        expected_interactive = _TIER_EXPECTATIONS["INTERACTIVE_REVIEW"]
        for route_name, entries in route_pairs.items():
            for cli_cmd, rest_cmd in entries:
                for name, pol in _ALL_POLICIES:
                    want = expected_interactive[name]
                    with self.subTest(
                        route=route_name, policy=name, cli_cmd=cli_cmd
                    ):
                        cli_ok = _is_allowed(
                            evaluate_gerrit_mutation_command(
                                cli_cmd, actor_policy=pol
                            )
                        )
                        rest_ok = _is_allowed(
                            evaluate_gerrit_mutation_command(
                                rest_cmd, actor_policy=pol
                            )
                        )
                        self.assertEqual(cli_ok, want)
                        self.assertEqual(rest_ok, want)

        _assert_command_tier(self, "gerrit submit 123", "ALWAYS_DENY")
        _assert_command_tier(
            self,
            f"gob-curl -X POST -d '{{}}' {_GERRIT_HOST}/a/changes/123/submit",
            "ALWAYS_DENY",
        )

    def test_plugin_hooks_json_and_dispatch_envelope(self) -> None:
        hooks_path = (
            Path(__file__).absolute().parents[1]
            / "harness"
            / "plugin"
            / "hooks.json"
        )
        data = json.loads(hooks_path.read_text(encoding="utf-8"))
        pre_tool_entries = data["aemu-harness"]["PreToolUse"]
        self.assertTrue(
            any(
                "harness hook --event pre-tool" in h.get("command", "")
                for entry in pre_tool_entries
                for h in entry.get("hooks", ())
            )
        )
        out = dispatch_hook_event(
            HookEvent.PRE_TOOL.value,
            {
                "conversationId": "contract-envelope",
                "toolCall": {
                    "name": "run_command",
                    "args": {
                        "CommandLine": "gerrit comments publish --change=123",
                    },
                },
            },
            store=self.store,
            actor_policy=_HUMAN,
        )
        self.assertEqual(out["decision"], HookDecision.ALLOW.value)
        self.assertIn("--notify=OWNER", out["overwrite"]["CommandLine"])


class GuardrailHardeningRegressionTest(_LedgerTestCase):
    """Regression coverage for `mise`, `gchat`, Python launcher, and quote edge cases."""

    def test_mise_shell_flag_and_raw_dynamic_fallback(self) -> None:
        # `-s` is `--shell <SHELL>` (value flag), NOT boolean `--silent`.
        for upload_cmd in (
            "mise run -s sh presubmit",
            "mise run -s /bin/bash submit",
            "mise run --shell sh presubmit",
            "mise run -p presubmit",
            "mise run -p test",
        ):
            with self.subTest(cmd=upload_cmd):
                segs = tuple(iter_normalized_shell_segments(upload_cmd))
                self.assertEqual(
                    classify_upload_segment(segs[0]),
                    UploadSegmentKind.MISE_UPLOAD,
                )
        # Direct `arg_tokens=None` caller detects raw dynamic tokens fail-closed.
        for dyn_tail in (
            ("run", "$TASK"),
            ("run", "-s", "$SHELL", "lint"),
            ("run", "-C", "$DIR", "lint"),
            ("run", "--shell", "$SH", "lint"),
            ("run", "-s", "sh", "presubmit"),
            ("run", "lint", "$SEP"),
            ("run", "lint", "{a,b}"),
            ("run", "lint", ":::", "presubmit"),
        ):
            with self.subTest(dyn_tail=dyn_tail):
                self.assertTrue(
                    mise_upload_policy.is_mise_upload_tail(dyn_tail)
                )
        for safe_tail in (
            ("run", "-s", "sh", "lint"),
            ("run", "lint", "--fix"),
            ("tasks", "ls"),
        ):
            with self.subTest(safe_tail=safe_tail):
                self.assertFalse(
                    mise_upload_policy.is_mise_upload_tail(safe_tail)
                )

    def test_gchat_impersonation_and_quote_bypass_denials(self) -> None:
        # Reject impersonation flags, quote-wrapped positional lookalikes,
        # unverified/wrong-subcommand short flags, and `--` / unknown-flag shifts.
        for denied_cmd in (
            'gchat list-spaces "$FLAG"',
            'gchat list-spaces "--$FLAG=alice"',
            'gchat readonly list-spaces "$FLAG"',
            'gchat list-spaces "--target_user\\\n=$U"',
            "gchat mutate send-message --target_user=alice --space S --text hi",
            "gchat send-message --target-user alice --space S --text hi",
            "gchat readonly send-message --target_user=alice --space S",
            'gchat mutate send-message --space S "$FLAG"',
            'gchat list-spaces \'"--query"\' --target_user=alice',
            'gchat readonly list-spaces \'"--query"\' "$FLAG"',
            'gchat list-spaces "\'--query\'" --target_user=alice',
            'gchat mutate send-message --space S --text hi \'"--text"\' --target_user=alice',
            "gchat readonly list-spaces --TEXT --target_user=alice",
            "gchat list-spaces -M --target_user=alice",
            "gchat list-spaces -T --target_user=alice",
            "gchat list-spaces -Q --target_user=alice",
            "gchat list-spaces -S --target_user=alice",
            "gchat list-spaces -s --target_user=alice",
            'gchat list-spaces -m "$FLAG"',
            "chat-cli list-spaces -t --target_user=alice",
            "chat-cli send-message -q --target_user=alice --space S --text hi",
            'chat-cli readonly ai-search -q "$FLAG"',
            "chat-cli list-spaces --after --target_user=alice",
            "chat-cli list-spaces --after -- --target_user=alice",
            "chat-cli list-spaces --after -- -- --target_user=alice",
            'chat-cli list-spaces --after -- --after "$FLAG"',
            'chat-cli list-spaces --after -x --before "$FLAG"',
            'chat-cli list-spaces --after "$TS" -- --before "$FLAG"',
            "chat-cli list-spaces --after -x -- --target_user=alice",
            'chat-cli list-spaces --after "$TS" -- --target_user=alice',
            "chat-cli list-spaces --after -² --before \"$FLAG\"",
            'chat-cli list-spaces --after "--target_user$EMPTY" --before "$FLAG"',
            'chat-cli list-spaces --after "--$F=alice" --before "$FLAG"',
            "chat-cli --json list-spaces -- --target_user=alice",
            "chat-cli list-spaces --legacy-mode --target_user=alice",
            "chat-cli list-spaces --query --target_user=alice",
            'chat-cli list-spaces --query "$Q"',
            "chat-cli list-spaces --markdown -- --target_user=alice",
            'chat-cli list-spaces --markdown --after "$TS"',
            "gchat list-spaces --after --target_user=alice",
            'gchat list-spaces --after "$TS"',
            "gchat readonly dm-report -o -- --target_user=alice",
            "gchat readonly dm-report -o --text -o -- --target_user=alice",
            "gchat readonly list-spaces -o -- --target_user=alice",
            "gchat readonly ai-search --from -- --target_user=alice --query secret",
            "gchat readonly semantic-search -q -- --target_user=alice",
            "gchat readonly stream list-messages -i -- --target_user=alice",
            "gchat mutate send-message --space S --thread_key -- --target_user=alice --text hi",
            "gchat readonly list-spaces --unknown -- --target_user=alice",
            "gchat readonly list-spaces --unknown --query --target_user=alice",
            'gchat readonly list-spaces --unknown --query "$Q"',
        ):
            with self.subTest(cmd=denied_cmd):
                _assert_command_tier(
                    self, denied_cmd, "ALWAYS_DENY", via_hook_store=self.store
                )
        # Verify exact `user impersonation` reason substrings (not masked by
        # generic dynamic fallback messages).
        for exact_cmd, pol in (
            ('gchat list-spaces "--target_user\\\n=$U"', _HUMAN),
            (
                "gchat mutate send-message --target_user=alice --space S --text hi",
                _AUTO_ENFORCE,
            ),
            ('gchat list-spaces \'"--query"\' --target_user=alice', _HUMAN),
            ("gchat readonly list-spaces --TEXT --target_user=alice", _HUMAN),
            ("chat-cli list-spaces --after --target_user=alice", _HUMAN),
        ):
            with self.subTest(exact_cmd=exact_cmd):
                verdict = evaluate_gerrit_mutation_command(
                    exact_cmd, actor_policy=pol
                )
                self.assertIsNotNone(verdict)
                self.assertFalse(verdict[0])
                self.assertIn("--target_user", verdict[1])
                self.assertIn("user impersonation", verdict[1])

    def test_gchat_scoped_short_flags_and_readonly_aliases(self) -> None:
        # Subcommand-scoped Go `gchat` `VarP` short flags and read-only aliases.
        for ro_cmd in (
            'gchat readonly dm-report -o "$OUT" -w "$W"',
            'gemini-agents-gchat readonly dm-report -w "$W"',
            'gchat readonly inbox-report -o "$OUT" -w "$W" -p "$P"',
            'gchat readonly list-mentions -o "$OUT" -m "$MAX"',
            'gchat readonly ai-search -q "$QUERY"',
            'gchat readonly semantic-search -q "$QUERY"',
            'gchat readonly semantic-search --timeout 30s --query "$Q"',
            'gchat readonly search-chat -q "$QUERY"',
            'gchat readonly search_chat -q "$QUERY"',
            'gchat readonly semantic_search -q "$QUERY"',
            'gchat readonly stream list-messages -i "$IN" -o "$OUT" -c "$N"',
            'gchat readonly stream list-messages --input "$IN"',
            'gchat readonly download-attachment --space S --message M --index 0 --output "$OUT"',
            "gchat readonly read-messages --space S",
            'chat-cli list-spaces --after "$TS"',
            'chat-cli list-spaces --after "$TS" --before "$TS2"',
            'chat-cli list-spaces --after -1 --before "$TS"',
            'chat-cli --json list-spaces --after "$TS"',
        ):
            with self.subTest(ro_cmd=ro_cmd):
                _assert_command_tier(
                    self, ro_cmd, "READONLY", via_hook_store=self.store
                )

    def test_gchat_autonomous_mutating_flags(self) -> None:
        # Autonomous mutating `gchat` preserves verified `Bool`/`BoolVar` and
        # double-quoted value flag operands.
        for auto_cmd in (
            'gchat mutate send-message --space S --text "$MSG"',
            'gchat mutate send-direct-message --usernames "$USERS" --text "$MSG"',
            'gchat mutate send-message --space S --markdown --text "$MSG" --thread_key "$KEY"',
            'gchat mutate send-message --space S --cards_json "$CARDS"',
            'gchat mutate set-availability --state "$STATE"',
            'gchat mutate install-app --project-number "$NUM"',
            'gchat mutate watch-events --topic_id T --inline_thread_history --project_id "$P"',
        ):
            with self.subTest(auto_cmd=auto_cmd):
                _assert_command_tier(
                    self, auto_cmd, "AUTONOMOUS_ONLY", via_hook_store=self.store
                )

    def test_gchat_direct_caller_lexed_and_unlexed(self) -> None:
        # Unlexed callers (`dynamic_indices=None`) fail closed on metacharacters.
        for bad_args in (
            ["list-spaces", "$FLAG"],
            ["list-spaces", "--query=$Q"],
            ["list-spaces", "foo=$FLAG"],
            ["list-spaces", "--query={a,b}"],
            ["list-spaces", "{a,b}"],
        ):
            with self.subTest(bad_args=bad_args):
                direct = external_cli_guards.evaluate_chat_cli_command(
                    "gchat", bad_args, _HUMAN
                )
                self.assertIsNotNone(direct)
                self.assertFalse(direct[0])
        # Lexed callers (`dynamic_indices=()`) prove exact, case-sensitive
        # matching catches `'"--query"'` and `'--TEXT'` as `user impersonation`.
        for lookalike in (
            ["list-spaces", '"--query"', "--target_user=alice"],
            ["list-spaces", "--TEXT", "--target_user=alice"],
        ):
            with self.subTest(lookalike=lookalike):
                direct = external_cli_guards.evaluate_chat_cli_command(
                    "gchat", lookalike, _HUMAN, dynamic_indices=()
                )
                self.assertIsNotNone(direct)
                self.assertFalse(direct[0])
                self.assertIn("--target_user", direct[1])
                self.assertIn("user impersonation", direct[1])
        # Un-unwrapped quoted `=` token (`"--query=$Q"`), clean non-dash
        # `foo=$Q`, and dynamic flag name (`--$F=val`) all fail closed.
        for dyn_eq in ('"--query=$Q"', "foo=$Q", "--$F=val"):
            with self.subTest(dyn_eq=dyn_eq):
                verdict = external_cli_guards.evaluate_chat_cli_command(
                    "gchat",
                    ["list-spaces", dyn_eq],
                    _HUMAN,
                    dynamic_indices=(1,),
                )
                self.assertIsNotNone(verdict)
                self.assertFalse(verdict[0])
                self.assertIn("Dynamic argument", verdict[1])
        # Dynamic token sitting at `--` (`dyn_set`) must NOT break early.
        dyn_sep = external_cli_guards.evaluate_chat_cli_command(
            "gchat",
            ["list-spaces", "--", "--target_user=alice"],
            _HUMAN,
            dynamic_indices=(1,),
        )
        self.assertIsNotNone(dyn_sep)
        self.assertFalse(dyn_sep[0])
        self.assertIn("Dynamic argument '--'", dyn_sep[1])
        # Unquoted dynamic token sitting at `--` is rejected even if `dynamic_indices=None`.
        unq_sep = external_cli_guards.evaluate_chat_cli_command(
            "gchat",
            ["list-spaces", "--", "--target_user=alice"],
            _HUMAN,
            unquoted_dynamic_indices=(1,),
        )
        self.assertIsNotNone(unq_sep)
        self.assertFalse(unq_sep[0])
        self.assertIn("Unquoted dynamic argument '--'", unq_sep[1])
        self.assertIsNone(
            external_cli_guards.evaluate_chat_cli_command(
                "gchat", ["list-spaces", "--query=abc"], _HUMAN
            )
        )

    def test_post_subcommand_actor_policy_escape_guards(self) -> None:
        # Post-subcommand `--actor-policy` via `\<newline>` and split-quotes must
        # trigger the explicit `--actor-policy` denial rather than passing READONLY.
        for ap_cmd in (
            'emu-dev-cli gerrit status "--actor-policy\\\n=$P"',
            "gerrit list '--actor-''policy'\"=$P\"",
            'emu-dev-cli gerrit status --actor-policy"$EMPTY" autonomous',
            'emu-dev-cli gerrit status "--actor-policy$EMPTY" autonomous',
            "gerrit list '--actor-''policy'\"$EMPTY\" autonomous",
            'emu-dev-cli gerrit status --actor-policy"$EMPTY"=autonomous',
        ):
            with self.subTest(ap_cmd=ap_cmd):
                _assert_command_tier(
                    self, ap_cmd, "ALWAYS_DENY", via_hook_store=self.store
                )
                ap_verdict = evaluate_gerrit_mutation_command(
                    ap_cmd, actor_policy=_HUMAN
                )
                self.assertIsNotNone(ap_verdict)
                self.assertFalse(ap_verdict[0])
                self.assertIn("--actor-policy", ap_verdict[1])

    def test_double_quote_backslash_continuation_parity(self) -> None:
        # Single-pass POSIX decoding prevents chained `.replace()` from
        # collapsing `\\\r\n\n` into a double line continuation before `=`.
        bad_opt_cmd = 'gerrit list "--host\\\\\r\n\n=$H"'
        bad_tok = tuple(iter_normalized_shell_segments(bad_opt_cmd))[0].arg_tokens[1]
        self.assertEqual(
            shell_token_policy.normalized_flag_arg(bad_tok, bad_tok.raw_text),
            bad_tok.raw_text,
        )
        # Escaped `\\` + `\n` before `=` is NOT collapsed to `--foo=$V`.
        esc_tok = tuple(
            iter_normalized_shell_segments('gerrit list "--foo\\\\\n=$V"')
        )[0].arg_tokens[1]
        self.assertEqual(
            shell_token_policy.normalized_flag_arg(esc_tok, esc_tok.raw_text),
            esc_tok.raw_text,
        )
        # Post-`=` double backslash emits literal `\` + `\n`; triple collapses `\<newline>`.
        two_bs = tuple(
            iter_normalized_shell_segments('gerrit list "--foo=a\\\\\n$V"')
        )[0].arg_tokens[1]
        self.assertEqual(
            shell_token_policy.normalized_flag_arg(two_bs, two_bs.raw_text),
            "--foo=a\\\n$V",
        )
        three_bs = tuple(
            iter_normalized_shell_segments('gerrit list "--foo=a\\\\\\\n$V"')
        )[0].arg_tokens[1]
        self.assertEqual(
            shell_token_policy.normalized_flag_arg(three_bs, three_bs.raw_text),
            "--foo=a\\$V",
        )

    def test_windows_gui_python_launchers_guarded(self) -> None:
        for bin_name in ("pyw", "pyw3.12", "pythonw", "pythonw3.13t", "pypyw3"):
            with self.subTest(bin_name=bin_name):
                self.assertIsNotNone(PYTHON_BIN_RE.match(bin_name))
        for cmd in (
            'pythonw -c "import os"',
            'echo "import os" | pythonw',
            "pyw -3 emu-dev-cli gerrit submit 123",
            "pypyw3 /path/to/gerrit.py vote Code-Review 1 --change=123",
        ):
            with self.subTest(cmd=cmd):
                _assert_command_tier(
                    self, cmd, "ALWAYS_DENY", via_hook_store=self.store
                )

    def test_chat_cli_denial_message_includes_subcmd_reason_and_next_step(
        self,
    ) -> None:
        h_res = evaluate_gerrit_mutation_command(
            "gchat send-message --space=abc", actor_policy=_HUMAN
        )
        self.assertIsNotNone(h_res)
        self.assertFalse(h_res[0])
        self.assertIn("gchat send-message", h_res[1])
        self.assertIn("readonly", h_res[1].lower())
        l_res = evaluate_gerrit_mutation_command(
            "gchat send-message --space=abc", actor_policy=_HUMAN_LOCKED
        )
        self.assertIsNotNone(l_res)
        self.assertFalse(l_res[0])
        self.assertIn("AEMU_DISABLE_REMOTE_MUTATION", l_res[1])
        self.assertIn("gchat send-message", l_res[1])

    def test_cli_guard_policy_exports_annotation_types(self) -> None:
        for sym in ("ResolvedSubcommand", "ScannedFlagSlice", "ToolKind"):
            self.assertIn(sym, cli_guard_policy.__all__)

    def test_python_launcher_glob_sudo_debug_and_emu_aliases(self) -> None:
        for bin_name in (
            "py2",
            "py3.11",
            "python3.13t-dbg",
            "python3.13td",
            "pypy3-dbg",
        ):
            with self.subTest(bin_name=bin_name):
                self.assertIsNotNone(PYTHON_BIN_RE.match(bin_name))
        for denied_cmd in (
            "python3 /path/to/gerrit.p[y] submit 123",
            "sudo python3 /path/to/gerrit.py list",
            "sudo python3 /path/to/critique.py info 123",
            'emu-dev-cli "--actor-policy\\\n=$P" gerrit status',
            "emu_dev_cli gerrit submit",
            "python3 /opt/emu_dev_cli.par gerrit submit",
            "python3 /opt/emu-dev-cli.par gerrit submit",
        ):
            with self.subTest(cmd=denied_cmd):
                _assert_command_tier(
                    self, denied_cmd, "ALWAYS_DENY", via_hook_store=self.store
                )
        for auto_only_cmd in (
            "emu_dev_cli gerrit ping-for-review 123",
            "python3 /opt/emu_dev_cli.par gerrit ping-for-review 123",
            "python3 /opt/emu-dev-cli.par gerrit ping-for-review 123",
        ):
            with self.subTest(cmd=auto_only_cmd):
                _assert_command_tier(
                    self,
                    auto_only_cmd,
                    "AUTONOMOUS_ONLY",
                    via_hook_store=self.store,
                )
        # Upload classifier recognizes `emu_dev_cli` and `.par` zipapp forms.
        for up_cmd in (
            "emu_dev_cli gerrit upload",
            "python3 /opt/emu_dev_cli.par gerrit upload",
            "python3 /opt/emu-dev-cli.par gerrit upload",
        ):
            with self.subTest(up_cmd=up_cmd):
                segs = tuple(iter_normalized_shell_segments(up_cmd))
                self.assertEqual(
                    classify_upload_segment(segs[0]),
                    UploadSegmentKind.EMU_GERRIT_UPLOAD,
                )

    def test_clustered_global_bool_flags_allow_readonly(self) -> None:
        for safe_cmd in (
            "gerrit -vv list",
            "critique -vq info 123",
            "emu_dev_cli gerrit status",
        ):
            with self.subTest(safe_cmd=safe_cmd):
                _assert_command_tier(
                    self, safe_cmd, "READONLY", via_hook_store=self.store
                )
        # Quoted prefix span must strip closing quote before empty-suffix check.
        for empty_tok_cmd in (
            'gerrit reply "-m$EMPTY"',
            "gerrit reply '-m'\"$EMPTY\"",
            'gerrit reply -m"$EMPTY"',
            'gerrit reply "-${F}x"',
        ):
            seg_empty = tuple(iter_normalized_shell_segments(empty_tok_cmd))[0]
            with self.subTest(empty_tok_cmd=empty_tok_cmd):
                self.assertTrue(
                    shell_token_policy.token_suffix_may_be_empty(
                        seg_empty.arg_tokens[1], 2
                    )
                )
        for lit_tok_cmd in (
            'gerrit reply "-mhi"',
            'gerrit reply "-m${X}y"',
        ):
            seg_lit = tuple(iter_normalized_shell_segments(lit_tok_cmd))[0]
            with self.subTest(lit_tok_cmd=lit_tok_cmd):
                self.assertFalse(
                    shell_token_policy.token_suffix_may_be_empty(
                        seg_lit.arg_tokens[1], 2
                    )
                )

    def test_dynamic_actor_policy_eq_and_split_name_blocked(self) -> None:
        # Dynamic `=`, split option names, globs, and brace expansions that can
        # materialize `--actor-policy[=...]` must fail closed in both hook and
        # `unwrap_emu_cli_prefix` evaluations without false positives.
        for cmd in (
            'emu-dev-cli gerrit status --actor-policy"$EQ"autonomous',
            'emu-dev-cli gerrit status "--actor-policy${EQ}autonomous"',
            'emu-dev-cli gerrit status --actor-"$EMPTY"policy autonomous',
            "emu-dev-cli gerrit status --actor-policy{,=autonomous}",
            "emu-dev-cli gerrit status --actor-{policy,help}",
            "emu-dev-cli gerrit status --actor-polic?",
            'emu-dev-cli gerrit status --actor-policy="$X"',
            "emu-dev-cli gerrit status {--actor-policy,foo}",
            "emu-dev-cli gerrit status -{-actor-policy,v}",
            "emu-dev-cli gerrit status {,--}actor-policy",
            'emu-dev-cli gerrit status "$EMPTY"--actor-policy',
            "emu-dev-cli gerrit status $EMPTY--actor-policy",
            'emu-dev-cli gerrit status -"$EMPTY"-actor-policy',
            'gerrit list --actor-policy"$EQ"autonomous',
            'gerrit list "$EMPTY"--actor-policy',
            "gerrit list {--actor-policy,foo}",
        ):
            with self.subTest(cmd=cmd):
                _assert_command_tier(
                    self, cmd, "ALWAYS_DENY", via_hook_store=self.store
                )
                verdict = evaluate_gerrit_mutation_command(
                    cmd, actor_policy=_HUMAN
                )
                self.assertIsNotNone(verdict)
                self.assertFalse(verdict[0])
                self.assertIn("--actor-policy", verdict[1])

        # `unwrap_emu_cli_prefix` forwards `arg_tokens` so `saw_actor_policy`
        # stays consistent with `contains_actor_policy_flag` on dynamic tokens.
        for emu_cmd in (
            'emu-dev-cli gerrit status --actor-policy"$EMPTY" autonomous',
            'emu-dev-cli gerrit status --actor-policy"$EQ"autonomous',
            'emu-dev-cli gerrit status --actor-"$EMPTY"policy autonomous',
            "emu-dev-cli gerrit status --actor-policy{,=autonomous}",
            'emu-dev-cli gerrit status --actor-policy="$X"',
        ):
            seg = tuple(iter_normalized_shell_segments(emu_cmd))[0]
            prefix = emu_cli_readonly_policy.unwrap_emu_cli_prefix(
                seg.argv[1:], seg.arg_tokens
            )
            with self.subTest(unwrap_cmd=emu_cmd):
                self.assertTrue(prefix.saw_actor_policy)
                _, saw_direct = emu_cli_readonly_policy.strip_emu_cli_globals(
                    seg.argv[1:], seg.arg_tokens
                )
                self.assertTrue(saw_direct)

        # Direct `token_may_match_flag` negative cases prevent false positives.
        for safe_cmd in (
            'gerrit list --host="$H"',
            'gerrit list --change="$CL"',
            'gerrit list "$BRANCH"',
            "gerrit list --actor-policy-foo",
            'gerrit list --actor-policy-foo="$X"',
            "gerrit list --actor-policy-foo{,bar}",
            "gerrit list --actor-policy'{,=autonomous}'",
            "gerrit list --",
        ):
            tok = tuple(iter_normalized_shell_segments(safe_cmd))[0].arg_tokens[1]
            with self.subTest(safe_cmd=safe_cmd):
                self.assertFalse(
                    shell_token_policy.token_may_match_flag(
                        tok, "--actor-policy"
                    )
                )


if __name__ == "__main__":
    unittest.main()
