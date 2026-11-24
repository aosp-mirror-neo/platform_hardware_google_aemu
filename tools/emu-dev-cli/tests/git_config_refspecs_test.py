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
"""Focused tests for git_primitives, git_config_parser, resolver, refspecs."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest import mock

from lib.git_config_parser import (
    extract_project_name_from_url,
    is_self_remote_spec,
    load_git_config,
    parse_git_config_text,
    rewrite_url_for_push,
)
from lib.git_primitives import (
    GitRefSnapshotError,
    UrlRewriteRule,
    is_commit_oid,
    rewrite_url_instead_of,
    rewrite_url_instead_of_match,
    scan_git_config_logical_lines,
    scan_git_config_section_header,
    strip_refs_heads,
    unquote_git_config_value,
)
from lib.git_push_refspecs import expand_push_refspecs
from lib.git_remote_resolver import (
    canonicalize_remote,
    map_branch_to_tracking_ref,
    parse_gerrit_for_ref,
    parse_target_branch_ref,
)

SHA1_A = "a" * 40
SHA256_A = "0123456789abcdef" * 4


class GitPrimitivesAndConfigParserTest(unittest.TestCase):
    """Tests pure git primitives, INI header/line scanner, and URL rewrites."""

    def test_oid_and_strip_refs_heads(self) -> None:
        self.assertTrue(is_commit_oid(SHA1_A))
        self.assertTrue(is_commit_oid(SHA1_A.upper()))
        self.assertTrue(is_commit_oid(SHA256_A))
        for bad in (None, "", "a" * 39, "g" * 40, "main"):
            with self.subTest(bad=bad):
                self.assertFalse(is_commit_oid(bad))
        self.assertEqual(strip_refs_heads("refs/heads/studio-main"),
                         "studio-main")
        self.assertEqual(strip_refs_heads("  studio-main  "), "studio-main")
        self.assertEqual(strip_refs_heads("refs/tags/v1"), "refs/tags/v1")

    def test_url_rewrite_longest_prefix_first_wins_and_identity(self) -> None:
        # Distinct bases ensure shortest-prefix / first-match mutants fail!
        rules = (
            UrlRewriteRule("rpc://generic.example/", "https://code.example/"),
            UrlRewriteRule("rpc://specific.example/",
                           "https://code.example/platform/"),
            UrlRewriteRule("rpc://loser.example/",
                           "https://code.example/platform/"),
        )
        self.assertEqual(
            rewrite_url_instead_of("https://code.example/platform/aemu", rules),
            "rpc://specific.example/aemu")
        rewritten, matched = rewrite_url_instead_of_match(
            "https://unchanged.example/repo", rules)
        self.assertFalse(matched)
        self.assertEqual(rewritten, "https://unchanged.example/repo")

        # Identity pushInsteadOf stops before falling through to insteadOf!
        cfg = parse_git_config_text('[url "https://same.example/"]\n'
                                    '\tpushInsteadOf = https://same.example/\n'
                                    '[url "rpc://fallback.example/"]\n'
                                    '\tinsteadOf = https://same.example/\n')
        self.assertEqual(rewrite_url_for_push("https://same.example/repo", cfg),
                         "https://same.example/repo")

    def test_logical_lines_headers_comments_and_escapes(self) -> None:
        raw = ("orphan = ignored\n"
               "[bad header]\n"
               "[sec.sub space]\n"
               '[unterminated "sub]\n'
               "; comment with trailing slash \\\n"
               "[core] bare ; comment with = inside\n"
               '[sec "a\\"b]c"] inline = value\n'
               "[core]\n"
               "\tcommented # trailing = still ignored\n"
               "\t= emptykey\n"
               '\tquoted = "hello \\"world\\" \\n\\t\\b\\\\" ; ] comment\n'
               "\tmultiline = foo\\\r\nbar\n"
               "\tmultiline_lf = x\\\ny\n"
               "\teven_slash = keep\\\\\n"
               "\tafter = yes\n"
               "[remote.legacy]\n"
               "\turl = https://host.example/org/repo.git\n"
               "trailing\\\n")
        cfg = parse_git_config_text(raw)
        self.assertEqual(cfg.get("core", "bare"), "true")
        self.assertEqual(cfg.get("core", "commented"), "true")
        self.assertEqual(cfg.get("sec", "inline", 'a"b]c'), "value")
        self.assertEqual(cfg.get("core", "quoted"), 'hello "world" \n\t\b\\')
        self.assertEqual(cfg.get("core", "multiline"), "foobar")
        self.assertEqual(cfg.get("core", "multiline_lf"), "xy")
        self.assertEqual(cfg.get("core", "even_slash"), "keep\\")
        self.assertEqual(cfg.get("core", "after"), "yes")
        self.assertIn("legacy", cfg.remotes)
        self.assertEqual(cfg.get("missing", "k", default="d"), "d")
        self.assertIsNone(scan_git_config_section_header("plain"))
        self.assertIsNone(scan_git_config_section_header("[core"))
        self.assertIsNone(scan_git_config_section_header("[]"))
        self.assertIsNone(scan_git_config_section_header("[_bad]"))
        self.assertEqual(
            scan_git_config_section_header('[  remote "origin"  ] k = v'),
            ("remote", "origin", "k = v"))
        self.assertEqual(unquote_git_config_value("  foo   "), "foo")
        self.assertEqual(scan_git_config_logical_lines("a = 1\\"), ["a = 1\\"])
        self.assertEqual(scan_git_config_logical_lines("x = 1 # c\r\ny = 2"),
                         ["x = 1 ", "y = 2"])

    def test_in_order_include_expansion_depth_count_and_byte_caps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inc = root / "extra.cfg"
            inc.write_text(
                '[core]\n\torder = from-include\n'
                '[include]\n\tpath = main.cfg\n'  # cycle safely skipped
                '[remote "inc"]\n\turl = https://inc.example/repo\n',
                encoding="utf-8")
            main_cfg = root / "main.cfg"
            main_cfg.write_text(
                '[core]\n\torder = before-include\n'
                '[include]\n\tpath = extra.cfg\n'
                '[core]\n\torder = after-include\n'
                '[include]\n\tpath = missing.cfg\n'
                '[extensions]\n\tworktreeConfig = true\n',
                encoding="utf-8")
            wt_cfg = root / "config.worktree"
            wt_cfg.write_text('[push]\n\tdefault = current\n', encoding="utf-8")

            loaded = load_git_config(main_cfg, worktree_config_path=wt_cfg)
            self.assertIn("inc", loaded.remotes)
            # In-order expansion preserves Git's last-wins precedence!
            self.assertEqual(loaded.get("core", "order"), "after-include")
            self.assertEqual(
                loaded.get_all("core", "order"),
                ("before-include", "from-include", "after-include"))
            self.assertEqual(loaded.push_default, "current")
            self.assertTrue(loaded.extensions_worktree_config)

            # Respects max_include_depth, max_files, and max_bytes caps.
            shallow = load_git_config(main_cfg, max_include_depth=0)
            self.assertNotIn("inc", shallow.remotes)
            capped_files = load_git_config(main_cfg, max_files=1)
            self.assertNotIn("inc", capped_files.remotes)
            with self.assertRaises(GitRefSnapshotError) as err_bytes:
                load_git_config(main_cfg, max_bytes=10)
            self.assertEqual(err_bytes.exception.error_code, "CONFIG_TOO_LARGE")

            # Existing unreadable primary config fails closed (CONFIG_READ_ERROR).
            def _fail_main(self_path: Path, *args, **kwargs):
                if self_path == main_cfg.resolve():
                    raise PermissionError("denied")
                return orig_open(self_path, *args, **kwargs)

            orig_open = Path.open
            with mock.patch.object(Path, "open", _fail_main):
                with self.assertRaises(GitRefSnapshotError) as err_read:
                    load_git_config(main_cfg)
                self.assertEqual(err_read.exception.error_code,
                                 "CONFIG_READ_ERROR")

            with self.assertRaises(GitRefSnapshotError) as err_dir:
                load_git_config(root)
            self.assertEqual(err_dir.exception.error_code, "CONFIG_READ_ERROR")

            # OSError while reading include is fail-silent matching git.
            def _fail_inc(self_path: Path, *args, **kwargs):
                if self_path == inc.resolve():
                    raise OSError("unreadable")
                return orig_open(self_path, *args, **kwargs)

            with mock.patch.object(Path, "open", _fail_inc):
                safe = load_git_config(main_cfg)
                self.assertNotIn("inc", safe.remotes)

    def test_multi_valued_url_empty_reset(self) -> None:
        cfg = parse_git_config_text('[remote "goog"]\n'
                                    '\turl = .\n'
                                    '\turl =\n'
                                    '\turl = https://a.example/repo\n'
                                    '\turl = https://b.example/repo\n')
        rem = cfg.remotes["goog"]
        self.assertEqual(rem.urls,
                         ("https://a.example/repo", "https://b.example/repo"))
        self.assertEqual(rem.url, "https://b.example/repo")

    def test_self_remote_spec_aliases_and_url_project_extract(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp) / "repo"
            wt.mkdir()
            gd = Path(tmp) / "gitdirs" / "repo_wt"
            gd.mkdir(parents=True)
            (wt / ".git").write_text(f"gitdir: {gd}\n", encoding="utf-8")
            for spec in (
                    ".",
                    "./",
                    ".\\",
                    ".//",
                    "./.",
                    "sub/..",
                    "a/b/../..",
                    ".git",
                    ".git/",
                    "./.git",
                    "file://.",
                    "file://./",
                    "FILE://./.",
                    "file://./.git",
                    f"file://{wt}",
                    f"FILE://localhost{wt}",
                    str(wt),
                    str(wt / ".git"),
                    str(gd),
                    "../repo",
            ):
                with self.subTest(spec=spec):
                    self.assertTrue(
                        is_self_remote_spec(spec, worktree_root=wt, gitdir=gd))

            for ok_spec in (
                    "",
                    "sso://googleplex-android/aemu",
                    "goog",
                    "git@host.example:org/repo.git",
                    "file://remotehost/share",
                    "/other/nonexistent",
            ):
                with self.subTest(ok_spec=ok_spec):
                    self.assertFalse(
                        is_self_remote_spec(ok_spec,
                                            worktree_root=wt,
                                            gitdir=gd))
            # Relative non-dot path without a base returns False cleanly.
            self.assertFalse(is_self_remote_spec("../other"))

        self.assertEqual(
            extract_project_name_from_url(
                "sso://googleplex-android/platform/hardware/google/aemu"),
            "platform/hardware/google/aemu")
        self.assertEqual(
            extract_project_name_from_url(
                "https://code.example/a/platform/foo.git/"), "platform/foo")
        self.assertEqual(
            extract_project_name_from_url("git@host.example:team/bar.git"),
            "team/bar")
        for non_proj in ("", "plain-token", "https://host.example/",
                         "file:///tmp/repo", "FILE:///tmp/repo.git"):
            with self.subTest(url=non_proj):
                self.assertIsNone(extract_project_name_from_url(non_proj))


class RemoteResolverAndPushRefspecsTest(unittest.TestCase):
    """Tests `canonicalize_remote`, tracking refs, and push-refspec expand."""

    def test_canonicalize_remote_multi_url_pushurl_and_self_reject(
            self) -> None:
        cfg = parse_git_config_text(
            '[remote "goog"]\n'
            '\turl = sso://googleplex-android/platform/aemu\n'
            '\tfetch = +refs/heads/*:refs/remotes/goog/*\n'
            '\tprojectname = platform/aemu\n'
            '[remote "mixed"]\n'
            '\turl = .\n'
            '\turl = https://good.example/repo\n'
            '[remote "badpush"]\n'
            '\turl = https://good.example/repo\n'
            '\tpushurl = .git\n'
            '\tpushurl = https://push.example/repo\n'
            '[remote "explicit_push"]\n'
            '\turl = https://read.example/team/p\n'
            '\tpushurl = https://read.example/explicit/p\n'
            '[remote "empty_url"]\n'
            '\tfetch = +refs/heads/*:refs/remotes/empty_url/*\n'
            '[remote "aliasdot"]\n'
            '\turl = evil://self\n'
            '[url "rpc://googleplex-android/"]\n'
            '\tinsteadOf = sso://googleplex-android/\n'
            '[url "https://push-rw.example/"]\n'
            '\tpushInsteadOf = https://read.example/\n'
            '[url "."]\n'
            '\tpushInsteadOf = evil://self\n'
            '[remote "alt"]\n'
            '\turl = https://read.example/team/alt\n'
            '[branch "b1"]\n'
            '\tremote = goog\n'
            '\tpushRemote = alt\n'
            '[branch "b2"]\n'
            '\tremote = goog\n')
        r1 = canonicalize_remote("goog", cfg, is_push=True)
        self.assertEqual(r1.name, "goog")
        self.assertEqual(r1.canonical_url,
                         "rpc://googleplex-android/platform/aemu")
        self.assertTrue(r1.is_named_remote)
        self.assertEqual(
            canonicalize_remote("goog", cfg, is_push=False).canonical_url,
            "rpc://googleplex-android/platform/aemu")

        # Explicit pushurl MUST NOT be rewritten with pushInsteadOf!
        exp_push = canonicalize_remote("explicit_push", cfg, is_push=True)
        self.assertEqual(exp_push.canonical_url,
                         "https://read.example/explicit/p")
        self.assertEqual(
            canonicalize_remote("empty_url", cfg).canonical_url, "")

        # URL matching through insteadOf / pushInsteadOf
        r2 = canonicalize_remote("rpc://googleplex-android/platform/aemu.git/",
                                 cfg)
        self.assertEqual(r2.name, "goog")
        self.assertFalse(r2.is_named_remote)
        r3 = canonicalize_remote("https://push-rw.example/team/alt", cfg)
        self.assertEqual(r3.name, "alt")

        self.assertEqual(
            canonicalize_remote(None, cfg, head_branch="b1").name, "alt")
        self.assertEqual(
            canonicalize_remote(None, cfg, head_branch="b2").name, "goog")
        self.assertIsNone(
            canonicalize_remote("https://unknown.example/r", cfg).name)

        # remote.pushDefault & origin fallback
        cfg_pd = parse_git_config_text(
            '[remote "origin"]\n\turl = https://orig.example/y\n'
            '[remote "up"]\n\turl = https://up.example/z\n'
            '[remote]\n\tpushDefault = up\n')
        self.assertEqual(canonicalize_remote(None, cfg_pd).name, "up")
        cfg_orig = parse_git_config_text(
            '[remote "origin"]\n\turl = https://orig.example/y\n')
        self.assertEqual(canonicalize_remote(None, cfg_orig).name, "origin")
        with self.assertRaises(GitRefSnapshotError) as no_rem:
            canonicalize_remote(None, parse_git_config_text(""))
        self.assertEqual(no_rem.exception.error_code, "REMOTE_NOT_CONFIGURED")

        # Rejects non-final self-remote entry in multi-valued url & pushurl.
        for bad in (".", ".git", "sub/..", "mixed", "badpush", "aliasdot",
                    "evil://self"):
            with self.subTest(bad=bad):
                with self.assertRaises(GitRefSnapshotError) as err:
                    canonicalize_remote(bad, cfg)
                self.assertEqual(err.exception.error_code,
                                 "SELF_REMOTE_REJECTED")

    def test_tracking_refspec_and_target_branch_ref_parsing(self) -> None:
        self.assertEqual(map_branch_to_tracking_ref("goog", "studio-main"),
                         "refs/remotes/goog/studio-main")
        self.assertEqual(
            map_branch_to_tracking_ref(
                "goog", "refs/heads/studio-main",
                ("  ", "bad", "+refs/heads/*:refs/remotes/goog/*")),
            "refs/remotes/goog/studio-main")
        self.assertEqual(
            map_branch_to_tracking_ref(
                "goog", "main",
                ("refs/heads/main:refs/remotes/goog/custom-main",)),
            "refs/remotes/goog/custom-main")
        self.assertEqual(
            map_branch_to_tracking_ref(
                "goog", "main",
                ("^refs/heads/ignored", "+refs/heads/*:refs/remotes/goog/*")),
            "refs/remotes/goog/main")
        self.assertIsNone(
            map_branch_to_tracking_ref(
                "goog", "secret",
                ("^refs/heads/secret", "+refs/heads/*:refs/remotes/goog/*")))
        self.assertIsNone(
            map_branch_to_tracking_ref(
                "goog", "main",
                ("+refs/heads/release/*:refs/remotes/goog/release/*",)))
        self.assertIsNone(
            map_branch_to_tracking_ref(
                "goog", "other", ("refs/heads/main:refs/remotes/goog/main",)))

        p1 = parse_target_branch_ref(
            "refs/for/refs/heads/studio-main%topic=t1,r=u@example.com,")
        self.assertEqual(p1.target_branch, "studio-main")
        self.assertEqual(p1.push_options, ("topic=t1", "r=u@example.com"))
        self.assertTrue(p1.is_gerrit_for)
        self.assertIs(parse_gerrit_for_ref, parse_target_branch_ref)

        # Non-refs/for/ branch containing '%' is NOT stripped as push options!
        p_pct = parse_target_branch_ref("refs/heads/feat%100")
        self.assertEqual(p_pct.target_branch, "feat%100")
        self.assertEqual(p_pct.push_options, ())
        self.assertFalse(p_pct.is_gerrit_for)
        self.assertEqual(
            parse_target_branch_ref("café-🚀").target_branch, "café-🚀")

        for bad in ("", "refs/for/", "refs/for/HEAD", f"refs/for/{SHA1_A}",
                    "refs/for/refs/tags/v1", "refs/tags/v1", "HEAD", SHA1_A):
            with self.subTest(bad=bad):
                with self.assertRaises(GitRefSnapshotError) as err:
                    parse_target_branch_ref(bad)
                self.assertEqual(err.exception.error_code, "INVALID_TARGET_REF")

    def test_expand_push_refspecs_explicit_and_validation(self) -> None:
        cfg = parse_git_config_text(
            '[remote "origin"]\n\turl = https://host.example/repo\n'
            '[branch "feat"]\n\tremote = origin\n'
            '\tmerge = refs/heads/main\n'
            '[push]\n\tdefault = upstream\n')
        _, specs = expand_push_refspecs(
            cfg,
            head_branch="feat",
            raw_refspecs=[
                "^refs/heads/skip",
                "+HEAD:refs/for/refs/heads/main%wip",
                ":old",
                ":refs/heads/old2",
                ":refs/tags/v1",
                ":",
                "HEAD",
                "dev",
                "refs/heads/r1",
                "refs/tags/v1",
                "a:b",
                "a:refs/tags/t1",
            ])
        self.assertTrue(specs[0].is_negative)
        self.assertTrue(specs[1].is_forced)
        self.assertTrue(specs[1].is_gerrit_for)
        self.assertEqual(specs[1].canonical_target_branch, "main")
        self.assertEqual(specs[1].push_options, ("wip",))
        self.assertTrue(specs[2].is_delete)
        self.assertEqual(specs[2].dst_ref, "refs/heads/old")
        self.assertEqual(specs[2].canonical_target_branch, "old")
        self.assertEqual(specs[3].dst_ref, "refs/heads/old2")
        self.assertEqual(specs[3].canonical_target_branch, "old2")
        self.assertEqual(specs[4].dst_ref, "refs/tags/v1")
        self.assertIsNone(specs[4].canonical_target_branch)
        self.assertTrue(specs[5].is_matching)
        # Per git push contract, colonless HEAD targets refs/heads/feat
        # (NOT branch.feat.merge = refs/heads/main even under upstream!).
        self.assertEqual(specs[6].dst_ref, "refs/heads/feat")
        self.assertEqual(specs[6].canonical_target_branch, "feat")
        self.assertEqual(specs[7].dst_ref, "refs/heads/dev")
        self.assertEqual(specs[8].canonical_target_branch, "r1")
        self.assertIsNone(specs[9].canonical_target_branch)
        self.assertEqual(specs[10].dst_ref, "refs/heads/b")
        self.assertEqual(specs[11].dst_ref, "refs/tags/t1")

        with self.assertRaises(GitRefSnapshotError) as det:
            expand_push_refspecs(cfg, head_branch=None, raw_refspecs=["HEAD"])
        self.assertEqual(det.exception.error_code,
                         "DETACHED_HEAD_PUSH_NO_REFSPEC")

        for bad_tok in ("", "   ", "^", "+", "src:", ":refs/heads/", ":refs/"):
            with self.subTest(bad_tok=bad_tok):
                with self.assertRaises(GitRefSnapshotError) as err:
                    expand_push_refspecs(cfg,
                                         head_branch="feat",
                                         raw_refspecs=[bad_tok])
                self.assertEqual(err.exception.error_code, "INVALID_REFSPEC")

    def test_expand_push_refspecs_omitted_modes_and_raw_url_guard(self) -> None:
        base = '[remote "origin"]\n\turl = https://host.example/repo\n'
        # Named remote uses `remote.<name>.push`; matched raw URL must not.
        cfg_rpush = parse_git_config_text(
            base + '\tpush = HEAD:refs/for/studio-main\n'
            '[branch "feat"]\n\tremote = origin\n\tmerge = refs/heads/feat\n')
        _, rp_named = expand_push_refspecs(cfg_rpush, head_branch="feat")
        self.assertEqual(rp_named[0].expansion_source, "remote_push_config")
        self.assertEqual(rp_named[0].canonical_target_branch, "studio-main")

        rem_url, rp_url = expand_push_refspecs(
            cfg_rpush,
            head_branch="feat",
            remote_spec="https://host.example/repo")
        self.assertFalse(rem_url.is_named_remote)
        self.assertEqual(rp_url[0].expansion_source, "push_default_simple")
        self.assertEqual(rp_url[0].dst_ref, "refs/heads/feat")

        # push.default validation
        with self.assertRaises(GitRefSnapshotError) as bad_pd:
            expand_push_refspecs(
                parse_git_config_text(base + "[push]\n\tdefault = bogus\n"),
                head_branch="feat")
        self.assertEqual(bad_pd.exception.error_code, "INVALID_PUSH_DEFAULT")

        with self.assertRaises(GitRefSnapshotError) as nothing_err:
            expand_push_refspecs(
                parse_git_config_text(base + "[push]\n\tdefault = nothing\n"),
                head_branch="feat")
        self.assertEqual(nothing_err.exception.error_code,
                         "PUSH_DEFAULT_NOTHING")

        _, match = expand_push_refspecs(
            parse_git_config_text(base + "[push]\n\tdefault = matching\n"))
        self.assertTrue(match[0].is_matching)

        with self.assertRaises(GitRefSnapshotError) as det:
            expand_push_refspecs(parse_git_config_text(base), head_branch=None)
        self.assertEqual(det.exception.error_code,
                         "DETACHED_HEAD_PUSH_NO_REFSPEC")

        _, cur = expand_push_refspecs(
            parse_git_config_text(base + "[push]\n\tdefault = current\n"),
            head_branch="feat")
        self.assertEqual(cur[0].expansion_source, "push_default_current")

        # Self-remote alias on branch.<name>.remote rejected.
        cfg_dot = parse_git_config_text(base +
                                        '[branch "feat"]\n\tremote = .git\n'
                                        '\tmerge = refs/heads/feat\n')
        with self.assertRaises(GitRefSnapshotError) as dot_err:
            expand_push_refspecs(cfg_dot,
                                 head_branch="feat",
                                 remote_spec="origin")
        self.assertEqual(dot_err.exception.error_code, "SELF_REMOTE_REJECTED")

        # upstream: central OK, missing merge fails, triangular fails!
        cfg_up = parse_git_config_text(
            base + '[remote "fork"]\n\turl = https://fork.example/repo\n'
            '[branch "feat"]\n\tremote = origin\n\tmerge = refs/heads/main\n'
            '[push]\n\tdefault = upstream\n')
        _, up = expand_push_refspecs(cfg_up,
                                     head_branch="feat",
                                     remote_spec="origin")
        self.assertEqual(up[0].dst_ref, "refs/heads/main")
        with self.assertRaises(GitRefSnapshotError) as tri_up:
            expand_push_refspecs(cfg_up, head_branch="feat", remote_spec="fork")
        self.assertEqual(tri_up.exception.error_code,
                         "TRIANGULAR_UPSTREAM_ERROR")
        with self.assertRaises(GitRefSnapshotError) as no_merge:
            expand_push_refspecs(
                parse_git_config_text(base + "[push]\n\tdefault = upstream\n"),
                head_branch="feat")
        self.assertEqual(no_merge.exception.error_code,
                         "MISSING_UPSTREAM_CONFIG")

        # simple: missing upstream, mismatch, exact ok, autoSetupRemote, raw URL
        with self.assertRaises(GitRefSnapshotError) as m_err:
            expand_push_refspecs(parse_git_config_text(base),
                                 head_branch="feat")
        self.assertEqual(m_err.exception.error_code, "MISSING_UPSTREAM_CONFIG")

        cfg_mis = parse_git_config_text(base +
                                        '[branch "feat"]\n\tremote = origin\n'
                                        '\tmerge = refs/heads/other\n')
        with self.assertRaises(GitRefSnapshotError) as s_err:
            expand_push_refspecs(cfg_mis, head_branch="feat")
        self.assertEqual(s_err.exception.error_code, "SIMPLE_UPSTREAM_MISMATCH")

        cfg_ok = parse_git_config_text(base +
                                       '[branch "feat"]\n\tremote = origin\n'
                                       '\tmerge = refs/heads/feat\n')
        _, ok_s = expand_push_refspecs(cfg_ok, head_branch="feat")
        self.assertEqual(ok_s[0].expansion_source, "push_default_simple")

        cfg_auto = parse_git_config_text(base +
                                         "[push]\n\tautoSetupRemote = true\n")
        _, ok_a = expand_push_refspecs(cfg_auto, head_branch="feat")
        self.assertEqual(ok_a[0].dst_ref, "refs/heads/feat")

        # Unmatched raw URL treated as triangular under push.default=simple.
        _, ok_raw = expand_push_refspecs(
            parse_git_config_text(base),
            head_branch="feat",
            remote_spec="https://other.example/repo")
        self.assertEqual(ok_raw[0].expansion_source, "push_default_simple")
        self.assertEqual(ok_raw[0].dst_ref, "refs/heads/feat")

    def test_self_remote_symlinks_windows_file_urls_and_git_case(self) -> None:
        from lib.git_config_parser import _collapse_file_url
        self.assertTrue(is_self_remote_spec(".GIT"))
        self.assertEqual(_collapse_file_url("file:///C:/repo"), "C:/repo")
        self.assertEqual(
            _collapse_file_url("file://localhost/C:/repo"), "C:/repo")
        self.assertEqual(_collapse_file_url("file://C:/repo"), "C:/repo")
        self.assertEqual(_collapse_file_url("file://~/repo"), "~/repo")
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            (ws / ".git").mkdir()
            loop = ws / "loop"
            loop.symlink_to(".")
            self.assertTrue(is_self_remote_spec("loop", worktree_root=ws))
            cfg_empty = parse_git_config_text("")
            with self.assertRaises(GitRefSnapshotError) as self_err:
                canonicalize_remote("loop", cfg_empty, worktree_root=ws)
            self.assertEqual(self_err.exception.error_code,
                             "SELF_REMOTE_REJECTED")
            # Named remote matching a local symlink name still uses remote config.
            cfg_named = parse_git_config_text(
                '[remote "loop"]\n\turl = https://gerrit.example/a/repo\n')
            resolved = canonicalize_remote("loop", cfg_named, worktree_root=ws)
            self.assertEqual(resolved.name, "loop")

    def test_default_origin_triangular_and_merge_qualification(self) -> None:
        remotes = ('[remote "origin"]\n\turl = https://a.example/repo\n'
                   '[remote "fork"]\n\turl = https://b.example/repo\n')
        # Untracked branch pushed to non-origin defaults fetch remote to origin
        # -> triangular under push.default=simple (allowed, pushes head_branch).
        _, simp = expand_push_refspecs(
            parse_git_config_text(remotes),
            remote_spec="fork",
            head_branch="feat")
        self.assertEqual(simp[0].dst_ref, "refs/heads/feat")
        # Under push.default=upstream, pushing to fork is triangular -> error!
        up_cfg = parse_git_config_text(
            remotes + "[push]\n\tdefault = upstream\n"
            '[branch "feat"]\n\tmerge = refs/heads/feat\n')
        with self.assertRaises(GitRefSnapshotError) as t_err:
            expand_push_refspecs(up_cfg, remote_spec="fork", head_branch="feat")
        self.assertEqual(t_err.exception.error_code, "TRIANGULAR_UPSTREAM_ERROR")

        # Shorthand merge under upstream gets qualified to refs/heads/<name>.
        short_up = parse_git_config_text(
            remotes + "[push]\n\tdefault = upstream\n"
            '[branch "feat"]\n\tmerge = other\n')
        _, exp_short = expand_push_refspecs(
            short_up, remote_spec="origin", head_branch="feat")
        self.assertEqual(exp_short[0].dst_ref, "refs/heads/other")
        self.assertEqual(exp_short[0].canonical_target_branch, "other")

        # Non-branch refs/* merge yields canonical_target_branch=None.
        tag_up = parse_git_config_text(
            remotes + "[push]\n\tdefault = upstream\n"
            '[branch "feat"]\n\tmerge = refs/tags/v1\n')
        _, exp_tag = expand_push_refspecs(
            tag_up, remote_spec="origin", head_branch="feat")
        self.assertEqual(exp_tag[0].dst_ref, "refs/tags/v1")
        self.assertIsNone(exp_tag[0].canonical_target_branch)

        # push.default=simple requires fully qualified refs/heads/<head_branch>.
        unqual = parse_git_config_text(
            remotes + '[branch "feat"]\n\tremote = origin\n\tmerge = feat\n')
        with self.assertRaises(GitRefSnapshotError) as s_err:
            expand_push_refspecs(
                unqual, remote_spec="origin", head_branch="feat")
        self.assertEqual(s_err.exception.error_code, "SIMPLE_UPSTREAM_MISMATCH")

    def test_verify_commit_oid_preserves_stderr_and_remediation(self) -> None:
        from core.process import FakeProcessRunner
        from lib.git_remote_target import verify_commit_oid
        runner = FakeProcessRunner()
        runner.queue_response(returncode=128, stderr="fatal: bad object abc")
        with self.assertRaises(GitRefSnapshotError) as err:
            verify_commit_oid(
                Path("/tmp/fake.git"),
                "abc",
                runner,
                5.0,
                error_code="PINNED_REVISION_NOT_FOUND",
            )
        self.assertIn("fatal: bad object abc", str(err.exception))
        self.assertTrue(err.exception.remediation)


if __name__ == "__main__":
    unittest.main()
