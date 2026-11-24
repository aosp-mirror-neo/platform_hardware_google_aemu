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
"""Focused unit tests for `lib.repo_manifest_xml` and `lib.repo_manifest`."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest

from lib.repo_manifest import (
    load_repo_manifest_snapshot,
    load_repo_project_list,
    resolve_enclosing_project_dir,
)
from lib.repo_manifest_xml import (
    RepoDefault,
    RepoManifestError,
    RepoManifestSnapshot,
    RepoProject,
    RepoRemote,
    clean_branch_attr,
    discover_repo_project_from_commondir,
    ensure_contained_path,
    find_longest_project_prefix,
    find_repo_workspace_root,
    normalize_rel_posix_path,
    parse_safe_manifest_xml,
    read_bytes_capped,
    rel_posix_under_workspace,
    resolve_manifest_project_for_path,
    select_manifest_target_branch,
)

SHA1_A = "a" * 40
SHA1_B = "b" * 40
SHA256_A = "0123456789abcdef" * 4


def _make_repo_ws(ws: Path, *, manifest_xml: str | None = None) -> Path:
    repo = ws / ".repo"
    (repo / "manifests").mkdir(parents=True, exist_ok=True)
    if manifest_xml is not None:
        (repo / "manifest.xml").write_text(manifest_xml, encoding="utf-8")
    return ws


class RepoManifestXmlTest(unittest.TestCase):
    """Tests pure path safety, XML guarding, and branch selection rules."""

    def test_clean_branch_attr_rejects_oids_and_non_branch_refs(self) -> None:
        for raw, expected in (
            (None, None),
            ("  ", None),
            (SHA1_A, None),
            (SHA256_A, None),
            ("refs/heads/", None),
            (f"refs/heads/{SHA1_A}", None),
            ("refs/tags/v1.0", None),
            ("refs/heads/feat/café-🚀", "feat/café-🚀"),
            ("studio-main", "studio-main"),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(clean_branch_attr(raw), expected)

    def test_normalize_rel_posix_path_valid_and_invalid(self) -> None:
        self.assertEqual(normalize_rel_posix_path("./a/b/", label="p"), "a/b")
        self.assertEqual(normalize_rel_posix_path(r"a\b\c", label="p"), "a/b/c")
        self.assertEqual(
            normalize_rel_posix_path("../common.xml",
                                     label="inc",
                                     allow_parent_segments=True),
            "../common.xml")
        for bad in ("a\x00b", "", "  ", "/abs/path", "C:/win/path", ".",
                    "../escape"):
            with self.subTest(bad=bad):
                with self.assertRaises(RepoManifestError) as ctx:
                    normalize_rel_posix_path(bad, label="test")
                self.assertEqual(ctx.exception.error_code,
                                 "MANIFEST_PATH_ESCAPE")

    def test_ensure_contained_path_and_read_bytes_capped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "allowed"
            root.mkdir()
            inside = root / "ok.xml"
            inside.write_bytes(b"<manifest/>")
            self.assertEqual(ensure_contained_path(inside, (root,), label="ok"),
                             inside.resolve())
            self.assertEqual(read_bytes_capped(inside, max_bytes=64, label="m"),
                             b"<manifest/>")

            outside = Path(tmp) / "outside.xml"
            outside.write_bytes(b"<manifest/>")
            with self.assertRaises(RepoManifestError) as esc:
                ensure_contained_path(outside, (root,), label="bad")
            self.assertEqual(esc.exception.error_code,
                             "MANIFEST_INCLUDE_ESCAPE")

            with self.assertRaises(RepoManifestError) as big:
                read_bytes_capped(inside, max_bytes=4, label="m")
            self.assertEqual(big.exception.error_code, "MANIFEST_TOO_LARGE")

            with self.assertRaises(RepoManifestError) as missing:
                read_bytes_capped(Path(tmp) / "nope.xml",
                                  max_bytes=64,
                                  label="x")
            self.assertEqual(missing.exception.error_code,
                             "MANIFEST_READ_ERROR")

    def test_parse_safe_manifest_xml_rejects_doctype_xxe_and_bombs(
            self) -> None:
        ok = parse_safe_manifest_xml(b'<?xml version="1.0" encoding="utf-8"?>'
                                     b'<!-- <!DOCTYPE ignored> --><manifest/>')
        self.assertEqual(ok.tag, "manifest")

        with self.assertRaises(RepoManifestError) as big:
            parse_safe_manifest_xml(b"<manifest/>", max_bytes=3)
        self.assertEqual(big.exception.error_code, "MANIFEST_TOO_LARGE")

        for label, payload in (
            ("doctype", b"<!DOCTYPE foo><manifest/>"),
            ("laughs", b'<!DOCTYPE lol [<!ENTITY a "x">'
             b'<!ENTITY b "&a;&a;">]><manifest>&b;</manifest>'),
            ("xxe", b'<!DOCTYPE foo SYSTEM "file:///etc/passwd"><manifest/>'),
            ("notation", b'<!DOCTYPE foo [<!NOTATION n SYSTEM "x">]>'
             b"<manifest/>"),
        ):
            with self.subTest(kind=label):
                with self.assertRaises(RepoManifestError) as ctx:
                    parse_safe_manifest_xml(payload, source_label="attack.xml")
                self.assertEqual(ctx.exception.error_code,
                                 "MANIFEST_UNSAFE_XML")

        with self.assertRaises(RepoManifestError) as bad_xml:
            parse_safe_manifest_xml(b"<manifest><unclosed>")
        self.assertEqual(bad_xml.exception.error_code, "MANIFEST_PARSE_ERROR")

        with self.assertRaises(RepoManifestError) as wrong_root:
            parse_safe_manifest_xml(b"<project/>")
        self.assertEqual(wrong_root.exception.error_code,
                         "MANIFEST_PARSE_ERROR")

    def test_select_manifest_target_branch_order_and_pins(self) -> None:
        default = RepoDefault(remote="goog",
                              revision="default-rev",
                              dest_branch="refs/heads/default-dest",
                              upstream="default-up")
        rem = RepoRemote(name="goog", revision="remote-rev")

        cases = (
            ("dest_wins",
             RepoProject(name="p",
                         path="p",
                         dest_branch="refs/heads/dest-br",
                         upstream="up-br",
                         revision="rev-br"), default, rem, "dest-br"),
            ("upstream_wins_over_sha",
             RepoProject(name="p",
                         path="p",
                         upstream="refs/heads/up-br",
                         revision=SHA1_A), default, rem, "up-br"),
            ("revision_branch",
             RepoProject(name="p", path="p", revision="refs/heads/studio-main"),
             default, rem, "studio-main"),
            ("skip_sha_dest",
             RepoProject(name="p",
                         path="p",
                         dest_branch=SHA1_A,
                         upstream="real"), None, None, "real"),
            ("pinned_sha1_no_default_leak",
             RepoProject(name="p", path="p",
                         revision=SHA1_A), default, rem, None),
            ("pinned_sha256_no_default_leak",
             RepoProject(name="p", path="p",
                         revision=SHA256_A), default, rem, None),
            ("pinned_tag_no_default_leak",
             RepoProject(name="p", path="p",
                         revision="refs/tags/v1.2.3"), default, rem, None),
            ("default_dest", RepoProject(name="p", path="p"), default, rem,
             "default-dest"),
            ("default_upstream", RepoProject(name="p", path="p"),
             RepoDefault(upstream="def-up", revision="def-rev"), rem, "def-up"),
            ("remote_rev", RepoProject(name="p", path="p"),
             RepoDefault(revision="def-rev"), rem, "remote-rev"),
            ("default_rev", RepoProject(name="p", path="p"),
             RepoDefault(revision="def-rev"), None, "def-rev"),
            ("all_empty", RepoProject(name="p", path="p"), None, None, None),
        )
        for label, proj, dflt, rmt, expected in cases:
            with self.subTest(case=label):
                self.assertEqual(
                    select_manifest_target_branch(proj,
                                                  default=dflt,
                                                  remote=rmt), expected)

    def test_workspace_containment_for_relative_traversal_and_symlinks(
        self,) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            (ws / "foo" / "bar").mkdir(parents=True)
            outside = root / "secret_dir"
            outside.mkdir()
            # Symlink inside workspace escaping outside.
            escape_link = ws / "foo" / "escape_link"
            os.symlink(outside, escape_link)

            self.assertEqual(
                rel_posix_under_workspace(ws, "foo/bar/../bar/file.py"),
                "foo/bar/file.py")
            self.assertEqual(rel_posix_under_workspace(ws, ws), "")
            for bad in ("", "foo\x00bar", "../secret_dir",
                        "foo/../../secret_dir", "foo/escape_link", "C:rel",
                        outside):
                with self.subTest(bad=bad):
                    self.assertIsNone(rel_posix_under_workspace(ws, bad))

            snap = RepoManifestSnapshot(
                workspace_root=ws,
                manifest_files=(),
                remotes={},
                default=RepoDefault(),
                projects={"foo": RepoProject(name="p/foo", path="foo")})
            self.assertIsNone(
                resolve_manifest_project_for_path(snap, "../foo/file.py"))
            self.assertIsNone(
                resolve_manifest_project_for_path(snap, "foo/escape_link/x"))
            self.assertEqual(
                find_longest_project_prefix("foo/bar/z", ("foo", "foo/bar")),
                "foo/bar")

    def test_snapshot_lookup_methods_and_commondir_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            cd = ws / ".repo" / "projects" / "hardware" / "google" / "aemu.git"
            cd.mkdir(parents=True)
            f = ws / "sub.txt"
            f.write_text("x", encoding="utf-8")
            self.assertEqual(find_repo_workspace_root(ws), ws.resolve())
            self.assertEqual(find_repo_workspace_root(f), ws.resolve())
            self.assertIsNone(find_repo_workspace_root(Path("/")))
            self.assertIsNone(find_repo_workspace_root("bad\x00path"))

            self.assertEqual(discover_repo_project_from_commondir(cd),
                             (ws.resolve(), "hardware/google/aemu"))
            self.assertIsNone(
                discover_repo_project_from_commondir(ws / ".repo" / "projects"))
            self.assertIsNone(
                discover_repo_project_from_commondir(ws / ".repo" / "projects" /
                                                     ".git"))
            self.assertIsNone(discover_repo_project_from_commondir(ws /
                                                                   "other"))

            outer = RepoProject(name="platform/foo", path="foo")
            inner = RepoProject(name="platform/foo/bar.git", path="foo/bar")
            rem = RepoRemote(name="goog", alias="g-alias")
            snap = RepoManifestSnapshot(workspace_root=ws,
                                        manifest_files=(),
                                        remotes={"goog": rem},
                                        default=RepoDefault(remote="goog"),
                                        projects={
                                            "foo": outer,
                                            "foo/bar": inner
                                        },
                                        project_list_paths=("extra/dir",))
            self.assertEqual(snap.project_by_path("foo/bar/"), inner)
            self.assertEqual(snap.project_by_name("platform/foo"), outer)
            self.assertEqual(snap.project_by_name("platform/foo.git"), outer)
            self.assertEqual(snap.project_by_name("platform/foo/bar"), inner)
            self.assertIsNone(snap.project_by_name(""))
            self.assertIsNone(snap.project_by_name("unknown"))
            self.assertIsNone(snap.resolve_remote(None))
            self.assertEqual(snap.resolve_remote("goog"), rem)
            self.assertEqual(snap.resolve_remote("g-alias"), rem)
            self.assertIsNone(snap.resolve_remote("missing"))
            self.assertEqual(snap.all_project_paths(),
                             ("extra/dir", "foo", "foo/bar"))
            self.assertEqual(
                resolve_manifest_project_for_path(snap, "foo/bar/baz.py"),
                inner)
            self.assertEqual(
                resolve_manifest_project_for_path(snap, ws / "foo" / "x.py"),
                outer)
            self.assertIsNone(resolve_manifest_project_for_path(snap, ws))


class RepoManifestLoaderTest(unittest.TestCase):
    """Tests `.repo` manifest tree expansion, security checks, & overrides."""

    def test_recursive_include_local_manifests_and_superproject_override(
        self,) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws_café_🚀"
            _make_repo_ws(ws,
                          manifest_xml='<?xml version="1.0" encoding="utf-8"?>'
                          '<manifest><include name="default.xml"/></manifest>')
            m_dir = ws / ".repo" / "manifests"
            (m_dir / "sub").mkdir(parents=True)
            (m_dir / "default.xml").write_text(
                '<manifest>'
                '<remote name="goog" fetch=".." review="sso://gp/"/>'
                '<default remote="goog" revision="main" sync-j="4"/>'
                '<superproject name="platform/super/emu" '
                'revision="emu-main-next"/>'
                '<include name="sub/nested.xml"/>'
                '<project name="platform/aemu" path="hardware/google/aemu" '
                'revision="studio-main" dest-branch="refs/heads/studio-main" '
                'groups="dev,emu"/>'
                '<project name="platform/drop" path="drop/me"/>'
                '<project name="" path="ignored/no_name"/>'
                '</manifest>',
                encoding="utf-8")
            (m_dir / "sub" / "nested.xml").write_text(
                '<manifest>'
                '<include name="../shared.xml"/>'
                '<project name="platform/café" path="sub/café_测试"/>'
                '</manifest>',
                encoding="utf-8")
            (m_dir / "shared.xml").write_text(
                '<manifest><project name="platform/shared"/></manifest>',
                encoding="utf-8")
            local_dir = ws / ".repo" / "local_manifests"
            local_dir.mkdir()
            (local_dir / "README.txt").write_text("ignore", encoding="utf-8")
            (local_dir / "01_mods.xml").write_text(
                '<manifest>'
                '<remove-project name="platform/drop" path="drop/me"/>'
                '<extend-project name="platform/aemu" groups="extra,emu"/>'
                '<extend-project name="platform/shared" path="platform/shared" '
                'upstream="custom-up"/>'
                '<include name="02_child.xml"/>'
                '</manifest>',
                encoding="utf-8")
            # Chained include inside local_manifests retains local_dir access.
            (local_dir / "02_child.xml").write_text(
                '<manifest><include name="03_grandchild.xml"/></manifest>',
                encoding="utf-8")
            (local_dir / "03_grandchild.xml").write_text(
                '<manifest><project name="platform/local_exp" '
                'path="vendor/exp" revision="main"/></manifest>',
                encoding="utf-8")
            # superproject_override.xml includes a child preserving override!
            exp_dir = ws / ".repo" / "exp-superproject"
            exp_dir.mkdir()
            (exp_dir / "superproject_override.xml").write_text(
                '<manifest>'
                '<include name="override_part.xml"/>'
                f'<project name="platform/added_by_sp" path="sp/only" '
                f'revision="{SHA1_B}"/>'
                '</manifest>',
                encoding="utf-8")
            (exp_dir / "override_part.xml").write_text(
                f'<manifest>'
                f'<project name="platform/aemu" path="hardware/google/aemu" '
                f'revision="{SHA1_A}" upstream="studio-main"/>'
                f'</manifest>',
                encoding="utf-8")
            (ws / ".repo" / "project.list").write_text(
                "# header\n\nhardware/google/aemu\nlist/only\n"
                "hardware/google/aemu\n",
                encoding="utf-8")
            # Uses git_config_parser (supports [branch.default] and overrides).
            mg = ws / ".repo" / "manifests.git"
            mg.mkdir()
            (mg / "config").write_text(
                '[branch "default"]\n'
                '\tmerge = refs/heads/stale-first ; comment\n'
                '[branch.default]\n'
                '\tmerge = refs/heads/emu-main-next # last wins!\n',
                encoding="utf-8")

            snap = load_repo_manifest_snapshot(ws)
            self.assertEqual(snap.warnings, ())
            self.assertEqual(snap.manifest_branch, "emu-main-next")
            self.assertEqual(snap.superproject_name, "platform/super/emu")
            self.assertNotIn("drop/me", snap.projects)
            self.assertIn("sub/café_测试", snap.projects)
            self.assertIn("vendor/exp", snap.projects)
            self.assertIn("sp/only", snap.projects)
            aemu = snap.projects["hardware/google/aemu"]
            self.assertEqual(aemu.revision, SHA1_A)
            self.assertEqual(aemu.upstream, "studio-main")
            # dest-branch preserved from base manifest through nested override!
            self.assertEqual(aemu.dest_branch, "refs/heads/studio-main")
            self.assertEqual(aemu.groups, ("dev", "emu", "extra"))
            self.assertEqual(snap.projects["platform/shared"].upstream,
                             "custom-up")
            self.assertEqual(load_repo_project_list(ws),
                             ("hardware/google/aemu", "list/only"))
            self.assertEqual(
                resolve_enclosing_project_dir(ws, "list/only/src/a.py"),
                ws.resolve() / "list/only")
            self.assertEqual(
                resolve_enclosing_project_dir(ws,
                                              ws / "hardware" / "google" /
                                              "aemu" / "tools",
                                              snapshot=snap),
                ws.resolve() / "hardware/google/aemu")
            self.assertIsNone(
                resolve_enclosing_project_dir(ws, "../hardware/google/aemu"))
            self.assertIsNone(resolve_enclosing_project_dir(ws, ws))

    def test_project_list_symlink_escape_oversized_and_bad_utf8(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "outside.txt"
            outside.write_text("foo/bar\n", encoding="utf-8")

            ws_sym = root / "ws_sym"
            (ws_sym / ".repo").mkdir(parents=True)
            os.symlink(outside, ws_sym / ".repo" / "project.list")
            with self.assertRaises(RepoManifestError) as esc:
                load_repo_project_list(ws_sym)
            self.assertEqual(esc.exception.error_code,
                             "MANIFEST_INCLUDE_ESCAPE")

            ws_bad = root / "ws_bad"
            (ws_bad / ".repo").mkdir(parents=True)
            (ws_bad / ".repo" / "project.list").write_bytes(b"\xff\xfe\x00")
            with self.assertRaises(RepoManifestError) as dec:
                load_repo_project_list(ws_bad)
            self.assertEqual(dec.exception.error_code, "MANIFEST_READ_ERROR")

            ws_big = root / "ws_big"
            (ws_big / ".repo").mkdir(parents=True)
            (ws_big / ".repo" / "project.list").write_text("a/b/c/d/e/f\n",
                                                           encoding="utf-8")
            with self.assertRaises(RepoManifestError) as big:
                load_repo_project_list(ws_big, max_bytes=4)
            self.assertEqual(big.exception.error_code, "MANIFEST_TOO_LARGE")

            ws_dir = root / "ws_dir"
            (ws_dir / ".repo" / "project.list").mkdir(parents=True)
            self.assertEqual(load_repo_project_list(ws_dir), ())

    def test_missing_manifest_and_superproject_branch_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "empty_ws"
            (ws / ".repo").mkdir(parents=True)
            snap = load_repo_manifest_snapshot(ws)
            self.assertEqual(len(snap.warnings), 1)
            self.assertEqual(snap.manifest_files, ())
            self.assertIsNone(snap.manifest_branch)
            self.assertEqual(load_repo_project_list(ws), ())

            _make_repo_ws(ws,
                          manifest_xml='<manifest><superproject name="s" '
                          'revision="refs/heads/sp-branch"/></manifest>')
            (ws / ".repo" / "manifests.git").mkdir()
            (ws / ".repo" / "manifests.git" / "config").write_text(
                '[branch "default"]\n\tremote = origin\n', encoding="utf-8")
            snap2 = load_repo_manifest_snapshot(ws)
            self.assertEqual(snap2.manifest_branch, "sp-branch")

    def test_include_cycle_escape_symlink_depth_limit_and_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            outside = base / "secret.xml"
            outside.write_text("<manifest/>", encoding="utf-8")

            ws_cyc = _make_repo_ws(
                base / "cyc",
                manifest_xml='<manifest><include name="a.xml"/></manifest>')
            (ws_cyc / ".repo" / "manifests" / "a.xml").write_text(
                '<manifest><include name="b.xml"/></manifest>',
                encoding="utf-8")
            (ws_cyc / ".repo" / "manifests" / "b.xml").write_text(
                '<manifest><include name="a.xml"/></manifest>',
                encoding="utf-8")
            with self.assertRaises(RepoManifestError) as cyc:
                load_repo_manifest_snapshot(ws_cyc)
            self.assertEqual(cyc.exception.error_code, "MANIFEST_INCLUDE_CYCLE")

            ws_esc = _make_repo_ws(
                base / "esc",
                manifest_xml='<manifest><include name="../../secret.xml"/>'
                "</manifest>")
            with self.assertRaises(RepoManifestError) as esc:
                load_repo_manifest_snapshot(ws_esc)
            self.assertEqual(esc.exception.error_code,
                             "MANIFEST_INCLUDE_ESCAPE")

            ws_nesc = _make_repo_ws(
                base / "nesc",
                manifest_xml='<manifest><include name="a.xml"/></manifest>')
            (ws_nesc / ".repo" / "manifests" / "a.xml").write_text(
                '<manifest><include name="../../../secret.xml"/></manifest>',
                encoding="utf-8")
            with self.assertRaises(RepoManifestError) as nesc:
                load_repo_manifest_snapshot(ws_nesc)
            self.assertEqual(nesc.exception.error_code,
                             "MANIFEST_INCLUDE_ESCAPE")

            ws_sym = _make_repo_ws(
                base / "sym",
                manifest_xml='<manifest><include name="link.xml"/></manifest>')
            os.symlink(outside, ws_sym / ".repo" / "manifests" / "link.xml")
            with self.assertRaises(RepoManifestError) as sym:
                load_repo_manifest_snapshot(ws_sym)
            self.assertEqual(sym.exception.error_code,
                             "MANIFEST_INCLUDE_ESCAPE")

            ws_dep = _make_repo_ws(
                base / "dep",
                manifest_xml='<manifest><include name="d1.xml"/></manifest>')
            (ws_dep / ".repo" / "manifests" / "d1.xml").write_text(
                '<manifest><include name="d2.xml"/></manifest>',
                encoding="utf-8")
            (ws_dep / ".repo" / "manifests" / "d2.xml").write_text(
                "<manifest/>", encoding="utf-8")
            with self.assertRaises(RepoManifestError) as dep:
                load_repo_manifest_snapshot(ws_dep, max_include_depth=1)
            self.assertEqual(dep.exception.error_code, "MANIFEST_INCLUDE_DEPTH")
            with self.assertRaises(RepoManifestError) as lim:
                load_repo_manifest_snapshot(ws_dep, max_files=2)
            self.assertEqual(lim.exception.error_code, "MANIFEST_FILE_LIMIT")

            ws_miss = _make_repo_ws(
                base / "miss",
                manifest_xml='<manifest><include name="missing.xml"/>'
                "</manifest>")
            with self.assertRaises(RepoManifestError) as miss:
                load_repo_manifest_snapshot(ws_miss)
            self.assertEqual(miss.exception.error_code,
                             "MANIFEST_INCLUDE_MISSING")

    def test_local_manifest_fallback_and_legacy_symlink_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws_loc = _make_repo_ws(base / "loc", manifest_xml="<manifest/>")
            (ws_loc / ".repo" / "manifests" / "common.xml").write_text(
                '<manifest><project name="p/common"/></manifest>',
                encoding="utf-8")
            loc_dir = ws_loc / ".repo" / "local_manifests"
            loc_dir.mkdir()
            (loc_dir / "ext.xml").write_text(
                '<manifest><include name="common.xml"/></manifest>',
                encoding="utf-8")
            snap_loc = load_repo_manifest_snapshot(ws_loc)
            self.assertIn("p/common", snap_loc.projects)

            (loc_dir / "ext_missing.xml").write_text(
                '<manifest><include name="sub_missing.xml"/></manifest>',
                encoding="utf-8")
            with self.assertRaises(RepoManifestError) as loc_miss:
                load_repo_manifest_snapshot(ws_loc)
            self.assertEqual(loc_miss.exception.error_code,
                             "MANIFEST_INCLUDE_MISSING")

            ws_sl = _make_repo_ws(base / "sl")
            default_f = ws_sl / ".repo" / "manifests" / "default.xml"
            default_f.write_text('<manifest><project name="p/sl"/></manifest>',
                                 encoding="utf-8")
            os.symlink(default_f, ws_sl / ".repo" / "manifest.xml")
            snap_sl = load_repo_manifest_snapshot(ws_sl)
            self.assertIn("p/sl", snap_sl.projects)


if __name__ == "__main__":
    unittest.main()
