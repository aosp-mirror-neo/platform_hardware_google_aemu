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
"""Unit tests covering `commands.harness.upload_repo_targets`."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
from types import MappingProxyType
import unittest
from unittest import mock

from commands.harness.constants import (
    ERR_UPLOAD_DISALLOWED_PUSH_OPTION,
    ERR_UPLOAD_INVALID_SUBMANIFEST,
    ERR_UPLOAD_PROHIBITED_PUSH_MODE,
    ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED,
    ERR_UPLOAD_REPO_MANIFEST_EMPTY,
    ERR_UPLOAD_REPO_PROJECT_NOT_FOUND,
    ERR_UPLOAD_SELF_REMOTE,
    REPO_UPLOAD_VALUE_FLAGS,
)
from commands.harness.upload_range_common import (
    RepoProjectTarget,
    ResolvedUploadRange,
    UploadRangeResolutionError,
    count_ahead_commits,
    map_snapshot_error,
    normalize_base_cwd,
    resolve_path_from_base,
    validate_git_push_config,
    validate_push_options,
    validate_remote_mirror_config,
)
from commands.harness.upload_repo_targets import (
    active_manifest_paths,
    resolve_repo_upload_targets,
)
from core.actor_policy import ActorKind, ActorPolicy, StateGateMode
from core.git_argv import (
    IMPLICIT_ZERO_REFSPEC_REASON_PREFIX,
    UPLOAD_LONG_VALUE_FLAGS,
    UPLOAD_SHORT_VALUES,
    parse_git_argv,
    parse_repo_argv,
)
from core.process import FakeProcessRunner
from lib.git_config_parser import parse_git_config_text
from lib.git_primitives import GitRefSnapshotError
from lib.repo_manifest import load_repo_manifest_snapshot
from lib.repo_manifest_xml import RepoDefault, RepoManifestSnapshot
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


def _write_manifest(ws: Path, body: str) -> None:
    repo_dir = ws / ".repo"
    manifests_dir = repo_dir / "manifests"
    manifests_dir.mkdir(parents=True, exist_ok=True)
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<manifest>\n"
        '  <remote name="goog" fetch="https://googleplex-android.googlesource.com/"/>\n'
        '  <default remote="goog" revision="main"/>\n'
        f"{body}\n"
        "</manifest>\n")
    (repo_dir / "manifest.xml").write_text(xml, encoding="utf-8")


class UploadRepoTargetsTest(unittest.TestCase):
    """Covers dataclasses, error mapping, option validation, and `.repo` lookup."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)

    def test_single_sourced_constants_contracts(self) -> None:
        expected_flags = frozenset(UPLOAD_LONG_VALUE_FLAGS) | frozenset(
            f"-{k}" for k in UPLOAD_SHORT_VALUES)
        self.assertEqual(REPO_UPLOAD_VALUE_FLAGS, expected_flags)
        pg = parse_git_argv(["push", "goog"])
        self.assertEqual(len(pg.prohibited_push_reasons), 1)
        self.assertTrue(pg.prohibited_push_reasons[0].startswith(
            IMPLICIT_ZERO_REFSPEC_REASON_PREFIX))

    def test_dataclass_commit_range_and_push_options_normalization(
            self) -> None:
        rng = ResolvedUploadRange(
            repo_root=self.base,
            base_sha="a" * 40,
            tip_sha="b" * 40,
            remote_name="goog",
            target_ref="refs/for/main",
            source_ref="HEAD",
            kind="git_push",
            push_options=["wip", "topic=täst_中文_🚀"],  # type: ignore[arg-type]
        )
        self.assertEqual(rng.push_options, ("wip", "topic=täst_中文_🚀"))
        self.assertEqual(rng.commit_range, f"{'a' * 40}..{'b' * 40}")
        tgt = RepoProjectTarget(self.base, None, None, "proj/a")
        self.assertEqual(tgt.rel_path, "proj/a")

    def test_path_helpers_and_error_wrapping(self) -> None:
        sub = resolve_path_from_base("rel/täst_中文_🚀", self.base)
        self.assertEqual(sub, (self.base / "rel" /
                               "täst_中文_🚀").resolve(strict=False))
        abs_p = (self.base / "abs_dir").resolve(strict=False)
        self.assertEqual(resolve_path_from_base(abs_p, Path("/other")), abs_p)
        self.assertEqual(normalize_base_cwd(str(self.base)),
                         self.base.resolve(strict=False))
        self.assertEqual(normalize_base_cwd(self.base),
                         self.base.resolve(strict=False))

        # Literal `~/...` stays anchored under `base_dir`, never `$HOME`.
        tilde_sub = resolve_path_from_base("~/clean", self.base)
        self.assertEqual(tilde_sub,
                         (self.base / "~" / "clean").resolve(strict=False))

        orig_resolve = Path.resolve
        bad_target = self.base / "bad_resolve_target"

        def _scoped_resolve(self_p: Path, *args: object,
                            **kwargs: object) -> Path:
            if self_p == bad_target:
                raise OSError("bad path")
            return orig_resolve(self_p, *args,
                                **kwargs)  # type: ignore[arg-type]

        with mock.patch.object(Path,
                               "resolve",
                               autospec=True,
                               side_effect=_scoped_resolve):
            with self.assertRaises(UploadRangeResolutionError) as ctx_rel:
                resolve_path_from_base("bad_resolve_target", self.base)
            self.assertEqual(ctx_rel.exception.error_code,
                             ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED)
            with self.assertRaises(UploadRangeResolutionError) as ctx_cwd:
                normalize_base_cwd(bad_target)
            self.assertEqual(ctx_cwd.exception.error_code,
                             ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED)

    def test_map_snapshot_error_classifies_self_remote_and_generic(
            self) -> None:
        self_err = GitRefSnapshotError(
            "local '.'",
            error_code="SELF_REMOTE_REJECTED",
            remediation="Use external remote",
        )
        mapped_self = map_snapshot_error(self_err, "ctx")
        self.assertEqual(mapped_self.error_code, ERR_UPLOAD_SELF_REMOTE)
        self.assertEqual(mapped_self.remediation, "Use external remote")
        self.assertIn("ctx:", str(mapped_self))

        other = GitRefSnapshotError("missing ref",
                                    error_code="REMOTE_NOT_FOUND")
        mapped_other = map_snapshot_error(other, "push")
        self.assertEqual(mapped_other.error_code,
                         ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED)

    def test_count_ahead_commits_short_circuit_success_and_failures(
            self) -> None:
        fake = FakeProcessRunner()
        sha = "1" * 40
        self.assertEqual(
            count_ahead_commits(self.base, sha, sha, fake, 5.0, label="same"),
            0)
        self.assertEqual(len(fake.calls), 0)

        fake.queue_response(returncode=0, stdout="3\n")
        self.assertEqual(
            count_ahead_commits(self.base,
                                "a" * 40,
                                "b" * 40,
                                fake,
                                5.0,
                                label="ok"),
            3,
        )

        # Non-zero exit with stderr and without stderr.
        fake.queue_response(returncode=128,
                            stdout="",
                            stderr="fatal: bad object")
        with self.assertRaises(UploadRangeResolutionError) as c1:
            count_ahead_commits(self.base,
                                "a" * 40,
                                "b" * 40,
                                fake,
                                5.0,
                                label="broken")
        self.assertEqual(c1.exception.error_code,
                         ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED)
        self.assertIn("fatal: bad object", str(c1.exception))

        # Non-ASCII digit like `²` must fail closed (`isdigit` is True, `isascii` is False).
        fake.queue_response(returncode=0, stdout="²\n")
        with self.assertRaises(UploadRangeResolutionError) as c2:
            count_ahead_commits(self.base,
                                "a" * 40,
                                "b" * 40,
                                fake,
                                5.0,
                                label="unicode-digit")
        self.assertEqual(c2.exception.error_code,
                         ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED)
        self.assertIn("unexpected non-numeric count output '²'",
                      str(c2.exception))

        fake.queue_response(returncode=0, stdout="bogus")
        with self.assertRaises(UploadRangeResolutionError) as c3:
            count_ahead_commits(self.base,
                                "a" * 40,
                                "b" * 40,
                                fake,
                                5.0,
                                label="nan")
        self.assertEqual(c3.exception.error_code,
                         ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED)
        self.assertIn("unexpected non-numeric count output 'bogus'",
                      str(c3.exception))

    def test_validate_push_options_human_vs_auto(self) -> None:
        validate_push_options((), _HUMAN, context="empty")
        validate_push_options(["wip", "topic=täst_中文_🚀", "notify=OWNER"],
                              _HUMAN,
                              context="ok")
        with self.assertRaises(UploadRangeResolutionError) as ctx_h:
            validate_push_options(["submit"], _HUMAN, context="blocked")
        self.assertEqual(ctx_h.exception.error_code,
                         ERR_UPLOAD_DISALLOWED_PUSH_OPTION)
        with self.assertRaises(UploadRangeResolutionError):
            validate_push_options(["ready"], _HUMAN, context="blocked")
        with self.assertRaises(UploadRangeResolutionError):
            validate_push_options(["submit"], None, context="none-policy")
        validate_push_options(["wip", "private", "notify=OWNER"],
                              _AUTO,
                              context="ok-auto")
        with self.assertRaises(UploadRangeResolutionError) as ctx_a:
            validate_push_options(["submit"], _AUTO, context="blocked-auto")
        self.assertEqual(ctx_a.exception.error_code,
                         ERR_UPLOAD_DISALLOWED_PUSH_OPTION)

    def test_validate_git_push_config_controls_and_mirror(self) -> None:
        cfg_ok = parse_git_config_text(
            "[push]\n"
            "\tpushOption = submit\n"
            "\tpushOption =\n"
            "\tpushOption = wip\n"
            "\tfollowTags = false\n"
            "\trecurseSubmodules = check\n"
            '[remote "goog"]\n'
            "\turl = https://googleplex-android.googlesource.com/p\n"
            "\tmirror = false\n")
        self.assertEqual(validate_git_push_config(cfg_ok, _HUMAN), ("wip",))
        validate_remote_mirror_config(cfg_ok, "goog")
        validate_remote_mirror_config(cfg_ok, None)
        validate_remote_mirror_config(cfg_ok, "other")

        cfg_submit = parse_git_config_text("[push]\n\tpushOption = submit\n")
        with self.assertRaises(UploadRangeResolutionError) as c_sub:
            validate_git_push_config(cfg_submit, None)
        self.assertEqual(c_sub.exception.error_code,
                         ERR_UPLOAD_DISALLOWED_PUSH_OPTION)

        for val in ("true", "yes", "on", "1", "2", "-1", "01", "0x1", "+1",
                    "1k", "maybe", '"   "'):
            with self.subTest(follow_tags=val):
                cfg_ft = parse_git_config_text(
                    f"[push]\n\tfollowTags = {val}\n")
                with self.assertRaises(UploadRangeResolutionError) as c_ft:
                    validate_git_push_config(cfg_ft, _HUMAN)
                self.assertEqual(c_ft.exception.error_code,
                                 ERR_UPLOAD_PROHIBITED_PUSH_MODE)

        for ok_falsy in ("", "0", "false", "no", "off", "FALSE"):
            with self.subTest(ok_follow_tags=ok_falsy):
                cfg_ok_ft = parse_git_config_text(
                    f"[push]\n\tfollowTags = {ok_falsy}\n"
                    f"\trecurseSubmodules = {ok_falsy}\n"
                    '[remote "goog"]\n'
                    "\turl = https://googleplex-android.googlesource.com/p\n"
                    f"\tmirror = {ok_falsy}\n"
                    "\treceivepack = git-receive-pack\n")
                validate_git_push_config(cfg_ok_ft, _HUMAN)
                validate_remote_mirror_config(cfg_ok_ft, "goog")

        for sub_val in ("on-demand", "only", "ON-DEMAND", "2", "-1", "01",
                        "0x1", "+1", "1k", "bogus"):
            with self.subTest(recurse=sub_val):
                cfg_rs = parse_git_config_text(
                    f"[push]\n\trecurseSubmodules = {sub_val}\n")
                with self.assertRaises(UploadRangeResolutionError) as c_rs:
                    validate_git_push_config(cfg_rs, _HUMAN)
                self.assertEqual(c_rs.exception.error_code,
                                 ERR_UPLOAD_PROHIBITED_PUSH_MODE)

        for mir_val in ("true", "yes", "on", "1", "2", "-1", "01", "0x1", "+1",
                        "1k", "maybe"):
            with self.subTest(mirror=mir_val):
                cfg_mir = parse_git_config_text(
                    '[remote "goog"]\n'
                    "\turl = https://googleplex-android.googlesource.com/p\n"
                    f"\tmirror = {mir_val}\n")
                with self.assertRaises(UploadRangeResolutionError) as c_mir:
                    validate_remote_mirror_config(cfg_mir, "goog")
                self.assertEqual(c_mir.exception.error_code,
                                 ERR_UPLOAD_PROHIBITED_PUSH_MODE)

        # Unexpanded `[includeIf]` stanza fails closed.
        cfg_inc_if = parse_git_config_text(
            '[includeIf "gitdir:/"]\n\tpath = extra.gitconfig\n')
        with self.assertRaises(UploadRangeResolutionError) as c_inc:
            validate_git_push_config(cfg_inc_if, _HUMAN)
        self.assertEqual(c_inc.exception.error_code,
                         ERR_UPLOAD_PROHIBITED_PUSH_MODE)

        # Custom, empty, or multi-valued `remote.<name>.receivepack` fails closed
        # because Git uses first-wins semantics and empty values do not reset.
        for bad_rp_lines in (
                "\treceivepack = /tmp/evil-receive-pack\n",
                "\treceivepack = /tmp/evil\n\treceivepack =\n",
                "\treceivepack = /tmp/evil\n\treceivepack = git-receive-pack\n",
                "\treceivepack =\n",
                '\treceivepack = "   "\n',
        ):
            with self.subTest(bad_rp_lines=bad_rp_lines):
                cfg_rp = parse_git_config_text(
                    '[remote "goog"]\n'
                    "\turl = https://googleplex-android.googlesource.com/p\n"
                    f"{bad_rp_lines}")
                with self.assertRaises(UploadRangeResolutionError) as c_rp:
                    validate_remote_mirror_config(cfg_rp, "goog")
                self.assertEqual(c_rp.exception.error_code,
                                 ERR_UPLOAD_PROHIBITED_PUSH_MODE)

    def test_active_manifest_paths_manifest_vs_project_list(self) -> None:
        ws_list = self.base / "ws_list"
        (ws_list / ".repo").mkdir(parents=True)
        (ws_list / ".repo" / "project.list").write_text("z/proj\na/täst_中文_🚀\n",
                                                        encoding="utf-8")
        snap_list = load_repo_manifest_snapshot(ws_list)
        self.assertEqual(active_manifest_paths(snap_list),
                         ("a/täst_中文_🚀", "z/proj"))

        ws_xml = self.base / "ws_xml"
        _write_manifest(
            ws_xml,
            '  <project path="tools/b" name="platform/tools/b"/>\n'
            '  <project path="tools/a" name="platform/tools/a"/>',
        )
        snap_xml = load_repo_manifest_snapshot(ws_xml)
        self.assertEqual(active_manifest_paths(snap_xml),
                         ("tools/a", "tools/b"))

    def test_active_manifest_paths_ignores_stale_project_list_when_xml_empty(
        self,) -> None:
        ws = self.base / "ws_all_removed"
        _write_manifest(ws, '  <project path="tools/a" name="platform/a"/>')
        loc = ws / ".repo" / "local_manifests"
        loc.mkdir(parents=True)
        (loc / "rm.xml").write_text(
            '<manifest><remove-project name="platform/a"/></manifest>\n',
            encoding="utf-8",
        )
        # Stale `.repo/project.list` must NOT resurrect removed XML projects.
        (ws / ".repo" / "project.list").write_text("tools/a\n",
                                                   encoding="utf-8")
        (ws / "tools" / "a").mkdir(parents=True)
        snap = load_repo_manifest_snapshot(ws)
        self.assertTrue(snap.manifest_files)
        self.assertEqual(active_manifest_paths(snap), ())
        with self.assertRaises(UploadRangeResolutionError) as ctx:
            resolve_repo_upload_targets(parse_repo_argv(["upload"]), ws)
        self.assertEqual(ctx.exception.error_code,
                         ERR_UPLOAD_REPO_MANIFEST_EMPTY)

    def test_resolve_targets_manifest_xml_and_name_and_local_manifests_and_dedup(
        self,) -> None:
        ws = self.base / "ws_full"
        _write_manifest(
            ws,
            '  <project path="tools/emu" name="platform/tools/emu"/>\n'
            '  <project path="tools/täst_中文_🚀" name="platform/dup"/>\n'
            '  <project path="alt/dup_copy" name="platform/dup.git"/>\n'
            '  <project path="removed/proj" name="platform/removed"/>\n'
            '  <project path="opt/notdef" name="platform/notdef" groups="notdefault"/>',
        )
        loc_dir = ws / ".repo" / "local_manifests"
        loc_dir.mkdir(parents=True)
        (loc_dir / "rm.xml").write_text(
            "<manifest><remove-project name='platform/removed'/></manifest>\n",
            encoding="utf-8",
        )
        for rel in ("tools/emu/sub", "tools/täst_中文_🚀", "alt/dup_copy"):
            (ws / rel).mkdir(parents=True, exist_ok=True)
        (ws / ".repo" / "project.list").write_text(
            "tools/emu\ntools/täst_中文_🚀\nalt/dup_copy\n", encoding="utf-8")

        # Exact path, nested subdir, duplicate-by-name (without `.git`), and deduplication.
        pr = parse_repo_argv([
            "upload",
            "tools/emu",
            str(ws / "tools" / "emu" / "sub"),
            "platform/dup",
        ])
        targets = resolve_repo_upload_targets(pr, ws)
        self.assertEqual(
            [t.rel_path for t in targets],
            ["tools/emu", "alt/dup_copy", "tools/täst_中文_🚀"],
        )

        # Match project name with `.git` exact stripping.
        pr_git = parse_repo_argv(["upload", "platform/tools/emu.git"])
        tg_git = resolve_repo_upload_targets(pr_git, ws / "tools" / "täst_中文_🚀")
        self.assertEqual([t.rel_path for t in tg_git], ["tools/emu"])

        # Empty-args manifest-wide skips missing `notdefault` project cleanly.
        wide = resolve_repo_upload_targets(parse_repo_argv(["upload"]), ws)
        self.assertEqual(
            [t.rel_path for t in wide],
            ["alt/dup_copy", "tools/emu", "tools/täst_中文_🚀"],
        )

        # Explicit missing `notdefault` project fails closed.
        with self.assertRaises(UploadRangeResolutionError) as ctx_missing:
            resolve_repo_upload_targets(
                parse_repo_argv(["upload", "opt/notdef"]), ws)
        self.assertEqual(ctx_missing.exception.error_code,
                         ERR_UPLOAD_REPO_PROJECT_NOT_FOUND)

        # Removed project fails closed.
        with self.assertRaises(UploadRangeResolutionError) as ctx_rm:
            resolve_repo_upload_targets(
                parse_repo_argv(["upload", "removed/proj"]), ws)
        self.assertEqual(ctx_rm.exception.error_code,
                         ERR_UPLOAD_REPO_PROJECT_NOT_FOUND)

        # Bogus / dot-at-root / `.git` / slash-only / whitespace / NUL fail closed.
        for bad in ("does/not/exist", ".", ".git", "///", "   ", "bad\x00name"):
            with self.subTest(bad=bad):
                with self.assertRaises(UploadRangeResolutionError) as ctx_b:
                    resolve_repo_upload_targets(
                        parse_repo_argv(["upload", bad]), ws)
                self.assertEqual(ctx_b.exception.error_code,
                                 ERR_UPLOAD_REPO_PROJECT_NOT_FOUND)

    def test_ambiguous_operand_returns_union_of_cwd_root_and_name_matches(
        self,) -> None:
        ws = self.base / "ws_collision"
        _write_manifest(
            ws,
            '  <project path="foo" name="other/foo"/>\n'
            '  <project path="tools/foo" name="tools/foo_repo"/>\n'
            '  <project path="bar" name="foo"/>',
        )
        for rel in ("foo", "tools/foo", "bar"):
            (ws / rel).mkdir(parents=True)

        # From `<ws>/tools`, operand `foo` matches cwd-rel `tools/foo`,
        # root-rel `foo`, AND manifest name `bar` (`name="foo"`).
        targets = resolve_repo_upload_targets(
            parse_repo_argv(["upload", "foo"]), ws / "tools")
        self.assertEqual([t.rel_path for t in targets],
                         ["tools/foo", "foo", "bar"])

        # From `<ws>`, operand `foo` covers both path `foo` and name `foo` (`bar`).
        root_targets = resolve_repo_upload_targets(
            parse_repo_argv(["upload", "foo"]), ws)
        self.assertEqual([t.rel_path for t in root_targets], ["foo", "bar"])

    def test_empty_manifest_and_missing_checked_out_project_fail_closed(
            self) -> None:
        ws_empty = self.base / "ws_empty"
        (ws_empty / ".repo").mkdir(parents=True)
        empty_snap = RepoManifestSnapshot(
            workspace_root=ws_empty,
            manifest_files=(),
            remotes=MappingProxyType({}),
            default=RepoDefault(),
            projects=MappingProxyType({}),
        )
        with self.assertRaises(UploadRangeResolutionError) as c_wide:
            resolve_repo_upload_targets(
                parse_repo_argv(["upload"]),
                ws_empty,
                manifest_snapshot=empty_snap,
            )
        self.assertEqual(c_wide.exception.error_code,
                         ERR_UPLOAD_REPO_MANIFEST_EMPTY)
        with self.assertRaises(UploadRangeResolutionError) as c_op:
            resolve_repo_upload_targets(
                parse_repo_argv(["upload", "foo"]),
                ws_empty,
                manifest_snapshot=empty_snap,
            )
        self.assertEqual(c_op.exception.error_code,
                         ERR_UPLOAD_REPO_MANIFEST_EMPTY)

        # Only `notdefault` projects and NONE checked out on disk -> fail closed.
        ws_opt_only = self.base / "ws_opt_only"
        _write_manifest(
            ws_opt_only,
            '  <project path="opt/x" name="x" groups="notdefault"/>')
        with self.assertRaises(UploadRangeResolutionError) as c_opt:
            resolve_repo_upload_targets(parse_repo_argv(["upload"]),
                                        ws_opt_only)
        self.assertEqual(c_opt.exception.error_code,
                         ERR_UPLOAD_REPO_MANIFEST_EMPTY)

        # Required default project absent on disk -> fail closed.
        ws_miss = self.base / "ws_miss"
        _write_manifest(ws_miss,
                        '  <project path="req/proj" name="platform/req"/>')
        with self.assertRaises(UploadRangeResolutionError) as c_miss:
            resolve_repo_upload_targets(parse_repo_argv(["upload"]), ws_miss)
        self.assertEqual(c_miss.exception.error_code,
                         ERR_UPLOAD_REPO_PROJECT_NOT_FOUND)

        # Unparseable XML manifest fails closed cleanly.
        ws_bad_xml = self.base / "ws_bad_xml"
        (ws_bad_xml / ".repo").mkdir(parents=True)
        (ws_bad_xml / ".repo" / "manifest.xml").write_text("<manifest><broken",
                                                           encoding="utf-8")
        with self.assertRaises(UploadRangeResolutionError) as c_xml:
            resolve_repo_upload_targets(parse_repo_argv(["upload"]), ws_bad_xml)
        self.assertEqual(c_xml.exception.error_code,
                         ERR_UPLOAD_REPO_PROJECT_NOT_FOUND)

    def test_submanifest_path_resolution_and_containment_errors(self) -> None:
        ws = self.base / "ws_parent"
        _write_manifest(ws, '  <project path="root_p" name="root_p"/>')
        sub_ws = ws / "sub_täst_中文_🚀"
        _write_manifest(sub_ws, '  <project path="inner/p" name="inner/p"/>')
        (sub_ws / "inner" / "p").mkdir(parents=True)

        targets = resolve_repo_upload_targets(
            parse_repo_argv(["--submanifest-path", "sub_täst_中文_🚀", "upload"]),
            ws,
        )
        self.assertEqual([t.rel_path for t in targets], ["inner/p"])

        # Missing `.repo` inside submanifest fails closed.
        empty_sub = ws / "no_repo_sub"
        empty_sub.mkdir()
        with self.assertRaises(UploadRangeResolutionError) as c_no_repo:
            resolve_repo_upload_targets(
                parse_repo_argv(["--submanifest-path", "no_repo_sub",
                                 "upload"]),
                ws,
            )
        self.assertEqual(c_no_repo.exception.error_code,
                         ERR_UPLOAD_INVALID_SUBMANIFEST)

        # Symlinked `sub/.repo` escaping parent workspace fails closed.
        ext_ws = self.base / "external_sub"
        _write_manifest(ext_ws, '  <project path="p" name="p"/>')
        sym_sub = ws / "sym_sub"
        sym_sub.mkdir()
        os.symlink(ext_ws / ".repo", sym_sub / ".repo")
        with self.assertRaises(UploadRangeResolutionError) as c_sym:
            resolve_repo_upload_targets(
                parse_repo_argv(["--submanifest-path", "sym_sub", "upload"]),
                ws)
        self.assertEqual(c_sym.exception.error_code,
                         ERR_UPLOAD_INVALID_SUBMANIFEST)

        # Malformed XML inside submanifest retains ERR_UPLOAD_INVALID_SUBMANIFEST.
        bad_sub = ws / "bad_xml_sub"
        (bad_sub / ".repo").mkdir(parents=True)
        (bad_sub / ".repo" / "manifest.xml").write_text("<manifest><broken",
                                                        encoding="utf-8")
        with self.assertRaises(UploadRangeResolutionError) as c_bxml:
            resolve_repo_upload_targets(
                parse_repo_argv(["--submanifest-path", "bad_xml_sub",
                                 "upload"]),
                ws,
            )
        self.assertEqual(c_bxml.exception.error_code,
                         ERR_UPLOAD_INVALID_SUBMANIFEST)
        self.assertTrue(c_bxml.exception.remediation)

        # Parent traversal escaping workspace fails closed.
        with self.assertRaises(UploadRangeResolutionError) as c_esc:
            resolve_repo_upload_targets(
                parse_repo_argv(["--submanifest-path", "../outside", "upload"]),
                ws,
            )
        self.assertEqual(c_esc.exception.error_code,
                         ERR_UPLOAD_INVALID_SUBMANIFEST)

        # Missing enclosing workspace / empty / NUL fails closed.
        outside = self.base / "outside_dir"
        outside.mkdir()
        with self.assertRaises(UploadRangeResolutionError) as c_none:
            resolve_repo_upload_targets(
                parse_repo_argv(["--submanifest-path", "sub", "upload"]),
                outside)
        self.assertEqual(c_none.exception.error_code,
                         ERR_UPLOAD_INVALID_SUBMANIFEST)
        self.assertIn("without an enclosing '.repo' workspace",
                      str(c_none.exception))
        for bad_sub in ("", "   ", "a\x00b"):
            with self.subTest(bad_sub=bad_sub):
                with self.assertRaises(UploadRangeResolutionError) as c_bad:
                    resolve_repo_upload_targets(
                        parse_repo_argv(
                            ["--submanifest-path", bad_sub, "upload"]),
                        ws,
                    )
                self.assertEqual(c_bad.exception.error_code,
                                 ERR_UPLOAD_INVALID_SUBMANIFEST)
                self.assertNotIn("without an enclosing", str(c_bad.exception))
                self.assertIn("non-empty relative path without NUL",
                              str(c_bad.exception))
                self.assertIn("non-empty relative path without NUL",
                              c_bad.exception.remediation or "")

        # Overlong `--submanifest-path` raises UploadRangeResolutionError cleanly.
        with self.assertRaises(UploadRangeResolutionError) as c_long_sub:
            resolve_repo_upload_targets(
                parse_repo_argv(["--submanifest-path", "a" * 500, "upload"]),
                ws,
            )
        self.assertEqual(c_long_sub.exception.error_code,
                         ERR_UPLOAD_INVALID_SUBMANIFEST)

        # Symlinked manifest project pointing outside workspace fails closed on
        # both manifest-wide `repo upload` and explicit `repo upload <rel>`.
        ws_esc = self.base / "ws_proj_escape"
        ext_proj = self.base / "external_proj"
        ext_proj.mkdir()
        _write_manifest(ws_esc, '  <project path="tools/esc" name="p/esc"/>')
        (ws_esc / "tools").mkdir()
        os.symlink(ext_proj, ws_esc / "tools" / "esc")
        for esc_argv in (["upload"], ["upload", "tools/esc"],
                         ["upload", "./tools/esc"]):
            with self.subTest(esc_argv=esc_argv):
                with self.assertRaises(UploadRangeResolutionError) as c_pesc:
                    resolve_repo_upload_targets(parse_repo_argv(esc_argv),
                                                ws_esc)
                self.assertEqual(c_pesc.exception.error_code,
                                 ERR_UPLOAD_REPO_PROJECT_NOT_FOUND)

        # Overlong operand inside a `.repo` workspace fails closed (no raw OSError).
        with self.assertRaises(UploadRangeResolutionError) as c_long_in:
            resolve_repo_upload_targets(parse_repo_argv(["upload", "a" * 500]),
                                        ws)
        self.assertEqual(c_long_in.exception.error_code,
                         ERR_UPLOAD_REPO_PROJECT_NOT_FOUND)

    def test_standalone_and_cross_workspace_operands(self) -> None:
        standalone = TempGitRepo(self.base / "standalone_git").init(
            initial_commit_msg=None, initial_branch="main")
        outside = self.base / "scratch_cwd"
        outside.mkdir()

        # Empty projects outside `.repo`: optional unless require_repo_manifest=True.
        t_no_req = resolve_repo_upload_targets(parse_repo_argv(["upload"]),
                                               standalone.path)
        self.assertEqual(len(t_no_req), 1)
        self.assertEqual(t_no_req[0].repo_dir,
                         standalone.path.resolve(strict=False))

        # Symlinked `base_dir` outside `.repo` normalizes via `.resolve()`.
        sym_base = self.base / "sym_standalone"
        os.symlink(standalone.path, sym_base)
        t_sym = resolve_repo_upload_targets(parse_repo_argv(["upload"]),
                                            sym_base)
        self.assertEqual(len(t_sym), 1)
        self.assertEqual(t_sym[0].repo_dir,
                         standalone.path.resolve(strict=False))

        with self.assertRaises(UploadRangeResolutionError) as c_req:
            resolve_repo_upload_targets(
                parse_repo_argv(["upload"]),
                standalone.path,
                require_repo_manifest=True,
            )
        self.assertEqual(c_req.exception.error_code,
                         ERR_UPLOAD_REPO_PROJECT_NOT_FOUND)

        # Explicit standalone dir operand cached & validated.
        t_op = resolve_repo_upload_targets(
            parse_repo_argv(["upload", str(standalone.path)]), outside)
        self.assertEqual(t_op[0].repo_dir,
                         standalone.path.resolve(strict=False))
        with self.assertRaises(UploadRangeResolutionError):
            resolve_repo_upload_targets(
                parse_repo_argv(["upload", str(standalone.path)]),
                outside,
                require_repo_manifest=True,
            )

        # Non-existent / empty / NUL / overlong operand outside `.repo` fails closed.
        for bad in ("missing_dir", "  ", "bad\x00op", "a" * 500):
            with self.subTest(bad=bad):
                with self.assertRaises(UploadRangeResolutionError) as c_bad_op:
                    resolve_repo_upload_targets(
                        parse_repo_argv(["upload", bad]), outside)
                self.assertEqual(c_bad_op.exception.error_code,
                                 ERR_UPLOAD_REPO_PROJECT_NOT_FOUND)
                self.assertTrue(c_bad_op.exception.remediation)
                if bad in ("  ", "bad\x00op"):
                    self.assertIn("empty or NUL-containing",
                                  str(c_bad_op.exception))

        # Cross-workspace operands load other `.repo` once (exercising ws_cache hit).
        ws_other = self.base / "other_ws"
        _write_manifest(
            ws_other,
            '  <project path="p1" name="platform/p1"/>\n'
            '  <project path="p2" name="platform/p2"/>',
        )
        (ws_other / "p1").mkdir(parents=True)
        (ws_other / "p2").mkdir(parents=True)
        cross = resolve_repo_upload_targets(
            parse_repo_argv(
                ["upload", str(ws_other / "p1"),
                 str(ws_other / "p2")]),
            outside,
            require_repo_manifest=True,
        )
        self.assertEqual([t.rel_path for t in cross], ["p1", "p2"])


if __name__ == "__main__":
    unittest.main()
