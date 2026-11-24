#!/usr/bin/env python3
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
"""Complete unit tests for `lib.commit_dialect_inputs`."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
from typing import Any
import unittest
from unittest import mock

from lib.commit_dialect_inputs import (
    _has_dialect_identity,
    _is_current_dir_path,
    expand_repo_path,
    first_repo_path,
    format_dialect_names,
    format_forbidden_colon_trailers,
    format_forbidden_eq_trailers,
    normalize_optional_dialect,
    optional_nonblank_str,
    optional_repo_path,
    pick_workspace_repo_path,
    require_optional_str,
    resolve_dialect_input,
    select_target_repo_path,
)
from lib.commit_dialects import (
    CommitDialect,
    DIALECT_SPECS,
    UNIVERSAL_FORBIDDEN_EQ_TRAILERS,
)
from testlib.commit_fixtures import make_remote_git_dir, pushd


class _BytesPathLike:
    """Minimal `os.PathLike[bytes]` test stub for error-branch coverage."""

    def __fspath__(self) -> bytes:
        return b"/tmp/repo"


class CommitDialectInputsTest(unittest.TestCase):
    """Covers every helper, branch, and error case in `lib.commit_dialect_inputs`."""

    def test_optional_nonblank_str(self) -> None:
        self.assertEqual(optional_nonblank_str("  hello  "), "hello")
        for blank_or_non_str in (None, "", "   ", "\t\n", 123, True, ["a"], Path(".")):
            with self.subTest(val=blank_or_non_str):
                self.assertIsNone(optional_nonblank_str(blank_or_non_str))

    def test_normalize_optional_dialect(self) -> None:
        self.assertIsNone(normalize_optional_dialect(None))
        self.assertIsNone(normalize_optional_dialect(""))
        self.assertIsNone(normalize_optional_dialect("  \t "))
        self.assertEqual(normalize_optional_dialect(" studio_bracket "), "studio_bracket")
        self.assertIs(
            normalize_optional_dialect(CommitDialect.ANDROID_PLATFORM),
            CommitDialect.ANDROID_PLATFORM,
        )
        spec = DIALECT_SPECS[CommitDialect.STUDIO_BRACKET]
        self.assertIs(normalize_optional_dialect(spec), spec)
        # Non-string bad types pass through so `coerce_commit_dialect` raises TypeError.
        self.assertEqual(normalize_optional_dialect(123), 123)

    def test_optional_repo_path(self) -> None:
        self.assertEqual(optional_repo_path("/tmp/repo"), "/tmp/repo")
        self.assertEqual(optional_repo_path(" /tmp/repo "), " /tmp/repo ")
        self.assertEqual(optional_repo_path("/tmp/repo "), "/tmp/repo ")
        spaced_path = Path("/tmp/repo ")
        self.assertEqual(optional_repo_path(spaced_path), spaced_path)
        self.assertEqual(
            os.fspath(optional_repo_path(spaced_path) or ""),
            optional_repo_path(os.fspath(spaced_path)),
        )
        for ignored in (None, "", "   ", Path("   "), 123, ["x"], _BytesPathLike()):
            with self.subTest(val=ignored):
                self.assertIsNone(optional_repo_path(ignored))

    def test_is_current_dir_path(self) -> None:
        for cur in (".", "./", ".\\", ".//", "./.", ".\\.", "././", Path(".")):
            with self.subTest(cur=cur):
                self.assertTrue(_is_current_dir_path(cur))
        for other in (
            "",
            "   ",
            " . ",
            ". ",
            " .",
            "..",
            "/",
            "//",
            "/.",
            "/./",
            "/./.",
            "//.",
            " /. ",
            "\\.",
            "\\.\\",
            "\\\\.",
            "C:\\.",
            "C:/.",
            "C:.",
            Path("/."),
            Path(". "),
            "./sub",
            "../other",
            "sub/..",
            "/tmp",
            _BytesPathLike(),
        ):
            with self.subTest(other=other):
                self.assertFalse(_is_current_dir_path(other))

    def test_expand_repo_path_valid_and_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spaced_str = f"{root} "
            leading_str = f" {root}"
            self.assertEqual(os.fspath(expand_repo_path(spaced_str)), spaced_str)
            self.assertEqual(os.fspath(expand_repo_path(leading_str)), leading_str)
            self.assertEqual(os.fspath(expand_repo_path(Path(spaced_str))), spaced_str)
            self.assertEqual(expand_repo_path(root, resolve=True), root.resolve())
        self.assertEqual(expand_repo_path("~"), Path(os.path.expanduser("~")))
        for bad in ("", "   ", Path("   "), "~nosuchuser_999", "/tmp/bad\x00path"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    expand_repo_path(bad, label="repo_dir")
        bad_bytes_path: Any = _BytesPathLike()
        with self.assertRaises(TypeError):
            expand_repo_path(bad_bytes_path)

    def test_resolve_dialect_input_precedence_and_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            studio_repo = make_remote_git_dir(
                Path(tmp) / "studio-main" / "tools" / "base",
                "https://android.googlesource.com/platform/tools/base",
            )
            spaced_repo = make_remote_git_dir(
                Path(tmp) / "studio_spaced ",
                "https://android.googlesource.com/platform/tools/base",
            )
            spec, src = resolve_dialect_input()
            self.assertEqual((spec.dialect, src), (CommitDialect.AEMU_SEMANTIC, "default"))

            # Explicit dialect wins without expanding repo_root.
            spec, src = resolve_dialect_input(
                " studio_bracket ",
                repo_root="~nosuchuser_999",
            )
            self.assertEqual((spec.dialect, src), (CommitDialect.STUDIO_BRACKET, "explicit_dialect"))

            # Blank dialect falls back to repo_root / project_name / rel_path.
            spec, src = resolve_dialect_input("  ", repo_root=str(studio_repo))
            self.assertEqual(spec.dialect, CommitDialect.STUDIO_BRACKET)
            self.assertNotEqual(src, "default")

            # Trailing whitespace on both str and Path repo_root is preserved.
            for raw_spaced in (str(spaced_repo), spaced_repo):
                with self.subTest(spaced_type=type(raw_spaced).__name__):
                    s_spec, s_src = resolve_dialect_input(None, repo_root=raw_spaced)
                    self.assertEqual(s_spec.dialect, CommitDialect.STUDIO_BRACKET)
                    self.assertEqual(s_src, "remote_config")

            spec, src = resolve_dialect_input(None, project_name=" platform/tools/base ")
            self.assertEqual((spec.dialect, src), (CommitDialect.STUDIO_BRACKET, "explicit_project"))

            spec, src = resolve_dialect_input(None, rel_path=" tools/base ")
            self.assertEqual((spec.dialect, src), (CommitDialect.STUDIO_BRACKET, "explicit_rel_path"))

            # Non-string optional metadata ignored safely instead of AttributeError.
            spec, _ = resolve_dialect_input(
                None,
                repo_root=studio_repo,
                project_name=123,
                rel_path=["ignored"],
            )
            self.assertEqual(spec.dialect, CommitDialect.STUDIO_BRACKET)

            # Invalid non-string dialect raises TypeError; unknown string raises ValueError.
            with self.assertRaises(TypeError):
                resolve_dialect_input(123)
            with self.assertRaises(ValueError):
                resolve_dialect_input("bogus_dialect")
            with self.assertRaises(ValueError):
                resolve_dialect_input(None, repo_root="~nosuchuser_999")

    def test_resolve_dialect_input_short_circuits_before_expanding_repo_root(self) -> None:
        for label, bad_repo in (
            ("unexpandable_tilde", "~nosuchuser_999"),
            ("nul_byte_path", "/tmp/repo\x00bad"),
        ):
            with self.subTest(via="project_name", case=label):
                spec, src = resolve_dialect_input(
                    None,
                    repo_root=bad_repo,
                    project_name="platform/tools/base",
                )
                self.assertEqual((spec.dialect, src), (CommitDialect.STUDIO_BRACKET, "explicit_project"))
            with self.subTest(via="rel_path", case=label):
                spec, src = resolve_dialect_input(
                    None,
                    repo_root=bad_repo,
                    rel_path="tools/base",
                )
                self.assertEqual((spec.dialect, src), (CommitDialect.STUDIO_BRACKET, "explicit_rel_path"))

        # Unmatched project_name must still fall through and validate/expand repo_root.
        with self.assertRaises(ValueError):
            resolve_dialect_input(
                None,
                repo_root="~nosuchuser_999",
                project_name="vendor/unmatched",
            )

    def test_formatting_helpers_derive_from_enums_and_constants(self) -> None:
        plain = format_dialect_names()
        ticked = format_dialect_names(backticks=True)
        for member in CommitDialect:
            self.assertIn(member.value, plain)
            self.assertIn(f"`{member.value}`", ticked)

        trailers_ticked = format_forbidden_eq_trailers()
        trailers_plain = format_forbidden_eq_trailers(backticks=False)
        for name in UNIVERSAL_FORBIDDEN_EQ_TRAILERS:
            self.assertIn(f"`{name}=`", trailers_ticked)
            self.assertIn(f"{name}=", trailers_plain)
        self.assertEqual(format_forbidden_eq_trailers(()), "")
        self.assertEqual(
            format_forbidden_eq_trailers(["tag", "TAG", "  ", "conv"]),
            "`CONV=`, `TAG=`",
        )
        self.assertEqual(format_forbidden_colon_trailers(()), "")
        self.assertEqual(
            format_forbidden_colon_trailers(["flag", "FLAG", "  ", "change-id"]),
            "`Change-Id:`, `Flag:`",
        )
        self.assertEqual(
            format_forbidden_colon_trailers(["flag"], backticks=False),
            "Flag:",
        )

    def test_first_repo_path_and_has_dialect_identity(self) -> None:
        spaced = Path("/tmp/spaced ")
        self.assertIsNone(first_repo_path())
        self.assertIsNone(first_repo_path(None, "", "  ", Path(" "), 123, _BytesPathLike()))
        self.assertEqual(first_repo_path(None, "   ", " /tmp/a ", "/tmp/b"), " /tmp/a ")
        self.assertEqual(first_repo_path(123, spaced, "/tmp/b"), spaced)
        self.assertEqual(os.fspath(first_repo_path(spaced) or ""), "/tmp/spaced ")

        self.assertTrue(_has_dialect_identity("platform/tools/base", None))
        self.assertTrue(_has_dialect_identity(None, "tools/base"))
        self.assertTrue(_has_dialect_identity("  vendor/x  ", "  "))
        self.assertFalse(_has_dialect_identity(None, None))
        self.assertFalse(_has_dialect_identity("   ", "\t\n"))
        self.assertFalse(_has_dialect_identity(123, ["tools/base"]))
        self.assertFalse(_has_dialect_identity(Path("tools/base"), None))

    def test_require_optional_str_and_pick_workspace_repo_path(self) -> None:
        self.assertIsNone(require_optional_str(None, "message"))
        self.assertEqual(require_optional_str("", "message"), "")
        self.assertEqual(require_optional_str("ok", "message"), "ok")
        for bad in (123, False, True, ["a"], {"k": "v"}):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(
                    TypeError,
                    f"Expected str for 'message'; got {type(bad).__name__}\\.",
                ):
                    require_optional_str(bad, "message")

        with mock.patch.dict(os.environ, {"WORKSPACE_DIR": "/env/repo"}, clear=False):
            self.assertEqual(pick_workspace_repo_path(None, "   "), "/env/repo")
            self.assertEqual(
                pick_workspace_repo_path("/explicit", "   "), "/explicit"
            )
            self.assertIsNone(
                pick_workspace_repo_path(
                    None, "   ", project_name="vendor/custom"
                )
            )
            self.assertIsNone(
                pick_workspace_repo_path(None, rel_path="tools/custom")
            )
            self.assertEqual(
                pick_workspace_repo_path(
                    "/explicit ", project_name="vendor/custom"
                ),
                "/explicit ",
            )
            self.assertEqual(
                pick_workspace_repo_path(
                    None, project_name="   ", rel_path=123
                ),
                "/env/repo",
            )
            self.assertIsNone(
                pick_workspace_repo_path(env_var="UNSET_CUSTOM_ENV_VAR_999")
            )

    def test_select_target_repo_path_isolation_matrix(self) -> None:
        self.assertEqual(select_target_repo_path("/m", "/c"), "/m")
        self.assertEqual(select_target_repo_path("/m", ".", isolate_cwd=True), "/m")
        self.assertEqual(select_target_repo_path(None, "/c"), "/c")
        self.assertEqual(select_target_repo_path(None, "/c", isolate_cwd=True), "/c")
        self.assertEqual(select_target_repo_path(None, None), ".")
        self.assertEqual(select_target_repo_path("   ", "   "), ".")
        self.assertIsNone(select_target_repo_path(None, None, isolate_cwd=True))
        for cur in (".", "./", ".\\", ".//", "./.", Path(".")):
            with self.subTest(cur=cur):
                self.assertEqual(select_target_repo_path(None, cur, isolate_cwd=False), cur)
                self.assertIsNone(select_target_repo_path(None, cur, isolate_cwd=True))
        for rooted in ("/.", "/./", ". "):
            with self.subTest(rooted=rooted):
                self.assertEqual(
                    select_target_repo_path(None, rooted, isolate_cwd=True), rooted
                )
        spaced = Path("/tmp/studio_spaced ")
        selected = select_target_repo_path(None, spaced, isolate_cwd=True)
        self.assertEqual(selected, spaced)
        self.assertEqual(os.fspath(selected or ""), "/tmp/studio_spaced ")
        self.assertEqual(
            select_target_repo_path(None, "/tmp/studio_spaced ", isolate_cwd=True),
            "/tmp/studio_spaced ",
        )

    def test_resolve_dialect_input_expands_and_resolves_relative_paths(self) -> None:
        # Unexpandable ~user and embedded NUL paths always raise ValueError.
        for bad_repo in ("~nosuchuser_999", "/tmp/bad\x00path"):
            with self.subTest(bad_repo=bad_repo):
                with self.assertRaises(ValueError):
                    resolve_dialect_input(None, repo_root=bad_repo)

        with tempfile.TemporaryDirectory() as tmp:
            base_dir = Path(tmp) / "studio-main" / "tools" / "base"
            sibling_dir = Path(tmp) / "studio-main" / "tools" / "other"
            base_dir.mkdir(parents=True)
            sibling_dir.mkdir(parents=True)
            with pushd(base_dir):
                spec, src = resolve_dialect_input(None, repo_root=".")
                self.assertEqual((spec.dialect, src), (CommitDialect.STUDIO_BRACKET, "path_suffix"))
            with pushd(sibling_dir):
                spec_rel, src_rel = resolve_dialect_input(None, repo_root="../base")
                self.assertEqual((spec_rel.dialect, src_rel), (CommitDialect.STUDIO_BRACKET, "path_suffix"))


if __name__ == "__main__":
    unittest.main()
