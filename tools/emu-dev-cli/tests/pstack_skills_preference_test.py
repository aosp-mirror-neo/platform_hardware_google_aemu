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
"""Unit tests for `install.pstack_skills_preference` (100% coverage)."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import stat
import tempfile
import types
import unittest
from unittest.mock import patch

from core.errors import EmuCliError
from install import pstack_skills_preference as pref
from install.user_home_fs import PosixDirFdUserFs, TargetUserIdentity
from testlib.plugin_bundle_fixtures import can_create_symlinks


class PstackSkillsPreferenceTest(unittest.TestCase):
    """Tests argparse helper, state path resolution, codec, and persistence."""

    def test_add_pstack_skills_argument_defaults_to_none_and_choices(self) -> None:
        parser = argparse.ArgumentParser()
        pref.add_pstack_skills_argument(parser)

        self.assertIsNone(parser.parse_args([]).pstack_skills)
        for choice in ("auto", "bundle", "omit"):
            self.assertEqual(
                parser.parse_args([f"--pstack-skills={choice}"]).pstack_skills,
                choice,
            )
        with self.assertRaises(SystemExit):
            parser.parse_args(["--pstack-skills=invalid"])

    def test_resolve_state_path_precedence_and_env_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            explicit = base / "explicit.json"
            env_path = base / "env_state.json"
            home = base / "home"

            with patch.dict(
                os.environ, {pref.ENV_HARNESS_INSTALL_STATE_FILE: str(env_path)}
            ):
                self.assertEqual(
                    pref.resolve_harness_install_state_path(
                        home_dir=home, state_file=explicit
                    ),
                    explicit,
                )
                self.assertEqual(
                    pref.resolve_harness_install_state_path(home_dir=home),
                    env_path,
                )

            with patch.dict(os.environ, {pref.ENV_HARNESS_INSTALL_STATE_FILE: "  "}):
                self.assertEqual(
                    pref.resolve_harness_install_state_path(home_dir=home),
                    home / ".android" / "emu-dev-cli" / pref.HARNESS_INSTALL_STATE_FILENAME,
                )
                with patch("pathlib.Path.home", return_value=home):
                    self.assertEqual(
                        pref.resolve_harness_install_state_path(),
                        home / ".android" / "emu-dev-cli" / pref.HARNESS_INSTALL_STATE_FILENAME,
                    )

    def test_canonical_dest_key_and_resolve_oserror_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            a = base / "ws1" / ".." / "ws1" / "plugins" / "aemu-harness"
            b = base / "ws1" / "plugins" / "aemu-harness"
            self.assertEqual(
                pref.canonical_dest_dir_key(a),
                pref.canonical_dest_dir_key(b),
            )
            with patch.object(Path, "resolve", side_effect=OSError("bad resolve")):
                key = pref.canonical_dest_dir_key(b)
                self.assertEqual(key, os.path.abspath(str(b)))

    def test_read_write_roundtrip_per_dest_isolation_via_user_home_fs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            home = base / "home_测试_🚀"
            home.mkdir()
            ident = TargetUserIdentity(
                os.geteuid(), os.getegid(), "tester", home, False, "linux"
            )
            ufs = PosixDirFdUserFs(ident, allow_sticky_tmp_parent=True)

            dest_a = home / ".gemini" / "config" / "plugins" / "aemu-harness"
            dest_b = base / "ws_b" / ".agent" / "plugins" / "aemu-harness"

            # Missing file -> None, no problems.
            r0 = pref.read_pstack_skills_preference(dest_a, home_dir=home, fs=ufs)
            self.assertIsNone(r0.mode)
            self.assertEqual(r0.problems, ())

            with patch.dict(os.environ, {pref.ENV_HARNESS_INSTALL_STATE_FILE: ""}):
                written_path = pref.write_pstack_skills_preference(
                    dest_a, "omit", user_fs=ufs
                )
                self.assertEqual(
                    written_path,
                    home / ".android" / "emu-dev-cli" / pref.HARNESS_INSTALL_STATE_FILENAME,
                )
                pref.write_pstack_skills_preference(dest_b, "bundle", user_fs=ufs)

                # Different dest_c not present -> None; A and B remain isolated.
                dest_c = base / "ws_c" / ".agent" / "plugins" / "aemu-harness"
                self.assertEqual(
                    pref.read_pstack_skills_preference(dest_a, home_dir=home, fs=ufs),
                    pref.PreferenceReadResult("omit", ()),
                )
                self.assertEqual(
                    pref.read_pstack_skills_preference(dest_b, home_dir=home, fs=ufs),
                    pref.PreferenceReadResult("bundle", ()),
                )
                self.assertEqual(
                    pref.read_pstack_skills_preference(dest_c, home_dir=home, fs=ufs),
                    pref.PreferenceReadResult(None, ()),
                )

                # Explicit auto overwrites dest_a without clobbering dest_b.
                pref.write_pstack_skills_preference(dest_a, "auto", user_fs=ufs)
                self.assertEqual(
                    pref.read_pstack_skills_preference(dest_a, home_dir=home).mode,
                    "auto",
                )
                self.assertEqual(
                    pref.read_pstack_skills_preference(dest_b, home_dir=home).mode,
                    "bundle",
                )
                doc = json.loads(written_path.read_text(encoding="utf-8"))
                self.assertEqual(doc["version"], 1)

    def test_corrupt_unknown_version_wrong_shape_and_io_faults_return_auto(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            dest = base / "plugins" / "aemu-harness"
            state_file = base / "state.json"

            cases: list[tuple[str, bytes, str]] = [
                ("bad_utf8", b"\xff\xfe", "invalid_preference_utf8"),
                ("bad_json", b"{corrupt", "invalid_preference_json"),
                ("root_list", b"[]", "invalid_preference_shape"),
                (
                    "unknown_ver",
                    json.dumps({"version": 99, "destinations": {}}).encode("utf-8"),
                    "unknown_preference_version",
                ),
                (
                    "bool_ver",
                    json.dumps({"version": True, "destinations": {}}).encode("utf-8"),
                    "unknown_preference_version",
                ),
                (
                    "bad_dests",
                    json.dumps({"version": 1, "destinations": []}).encode("utf-8"),
                    "invalid_preference_shape",
                ),
                (
                    "bad_mode_val",
                    json.dumps({
                        "version": 1,
                        "destinations": {pref.canonical_dest_dir_key(dest): "bogus"},
                    }).encode("utf-8"),
                    "invalid_preference_mode",
                ),
            ]
            for label, payload, expected_code in cases:
                with self.subTest(case=label):
                    state_file.write_bytes(payload)
                    res = pref.read_pstack_skills_preference(dest, state_file=state_file)
                    self.assertEqual(res.mode, "auto")
                    self.assertEqual(len(res.problems), 1)
                    self.assertEqual(res.problems[0].code, expected_code)
                    if label == "unknown_ver":
                        self.assertIn("got 99, expected 1", res.problems[0].detail)
                    elif label == "bad_dests":
                        self.assertIn("got list", res.problems[0].detail)
                    elif label == "bad_mode_val":
                        self.assertIn("got 'bogus'", res.problems[0].detail)
                        self.assertIn("('auto', 'bundle', 'omit')", res.problems[0].detail)

            # Directory instead of file -> invalid_preference_file_type.
            dir_state = base / "dir_state"
            dir_state.mkdir()
            res_dir = pref.read_pstack_skills_preference(dest, state_file=dir_state)
            self.assertEqual(res_dir.mode, "auto")
            self.assertEqual(res_dir.problems[0].code, "invalid_preference_file_type")
            self.assertIn("found dir", res_dir.problems[0].detail)

            # Symlink -> invalid_preference_file_type.
            if can_create_symlinks():
                sym_state = base / "sym_state.json"
                os.symlink(state_file, sym_state)
                res_sym = pref.read_pstack_skills_preference(dest, state_file=sym_state)
                self.assertEqual(res_sym.mode, "auto")
                self.assertEqual(res_sym.problems[0].code, "invalid_preference_file_type")
                self.assertIn("found symlink", res_sym.problems[0].detail)

            # Windows NTFS reparse point & other non-regular file -> invalid_preference_file_type.
            rp_fs = types.SimpleNamespace(
                lstat=lambda _p: types.SimpleNamespace(
                    st_mode=stat.S_IFDIR | 0o755,
                    st_file_attributes=0x0400,
                    st_reparse_tag=0xA0000003,
                ),
                read_bytes=lambda _p: b"",
            )
            res_rp = pref.read_pstack_skills_preference(dest, state_file=state_file, fs=rp_fs)
            self.assertEqual(res_rp.mode, "auto")
            self.assertEqual(res_rp.problems[0].code, "invalid_preference_file_type")
            self.assertIn("found reparse_point", res_rp.problems[0].detail)

            fifo_fs = types.SimpleNamespace(
                lstat=lambda _p: types.SimpleNamespace(st_mode=stat.S_IFIFO | 0o600),
                read_bytes=lambda _p: b"",
            )
            res_fifo = pref.read_pstack_skills_preference(dest, state_file=state_file, fs=fifo_fs)
            self.assertEqual(res_fifo.problems[0].code, "invalid_preference_file_type")
            self.assertIn("found other", res_fifo.problems[0].detail)

            # lstat / read_bytes faults -> preference_read_failed; FileNotFoundError in read_bytes -> None.
            bad_lstat_fs = types.SimpleNamespace(
                lstat=lambda _p: (_ for _ in ()).throw(PermissionError("denied")),
                read_bytes=lambda _p: b"",
            )
            res_lstat = pref.read_pstack_skills_preference(
                dest, state_file=state_file, fs=bad_lstat_fs
            )
            self.assertEqual(res_lstat.mode, "auto")
            self.assertEqual(res_lstat.problems[0].code, "preference_read_failed")

            vanished_fs = types.SimpleNamespace(
                lstat=os.lstat,
                read_bytes=lambda _p: (_ for _ in ()).throw(FileNotFoundError("gone")),
            )
            self.assertEqual(
                pref.read_pstack_skills_preference(dest, state_file=state_file, fs=vanished_fs),
                pref.PreferenceReadResult(None, ()),
            )

            err_read_fs = types.SimpleNamespace(
                lstat=os.lstat,
                read_bytes=lambda _p: (_ for _ in ()).throw(OSError("io fail")),
            )
            res_err_read = pref.read_pstack_skills_preference(
                dest, state_file=state_file, fs=err_read_fs
            )
            self.assertEqual(res_err_read.mode, "auto")
            self.assertEqual(res_err_read.problems[0].code, "preference_read_failed")

    def test_write_fallback_invalid_mode_and_persist_if_explicit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            home = base / "home"
            home.mkdir()
            dest = base / "plugins" / "aemu-harness"
            state_file = base / "outside" / "state.json"

            with self.assertRaisesRegex(
                ValueError, r"got 'bogus', expected one of \('auto', 'bundle', 'omit'\)"
            ):
                pref.write_pstack_skills_preference(dest, "bogus", state_file=state_file)

            # Outside user_fs home -> read_pstack_skills_preference & write fall back cleanly.
            state_file.parent.mkdir(parents=True)
            state_file.write_text(
                json.dumps({
                    "version": 1,
                    "destinations": {"/other": "omit", "/bad": "invalid"},
                }),
                encoding="utf-8",
            )
            ident = TargetUserIdentity(
                os.geteuid(), os.getegid(), "t", home, False, "linux"
            )
            ufs = PosixDirFdUserFs(ident, allow_sticky_tmp_parent=True)
            self.assertEqual(
                pref.read_pstack_skills_preference(
                    "/other", home_dir=home, state_file=state_file, fs=ufs
                ),
                pref.PreferenceReadResult("omit", ()),
            )
            with patch(
                "install.user_home_fs.resolve_target_user_identity",
                return_value=ident,
            ):
                out_path = pref.write_pstack_skills_preference(
                    dest, "bundle", state_file=state_file
                )
            self.assertEqual(out_path, state_file)
            doc = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertEqual(
                doc["destinations"],
                {"/other": "omit", pref.canonical_dest_dir_key(dest): "bundle"},
            )

            # Fallback cleanup when os.replace raises via public API.
            with patch(
                "install.user_home_fs.resolve_target_user_identity",
                return_value=ident,
            ), patch("os.replace", side_effect=OSError("replace failed")):
                with self.assertRaises(OSError):
                    pref.write_pstack_skills_preference(
                        dest, "bundle", state_file=state_file
                    )
            self.assertEqual(
                [p.name for p in state_file.parent.iterdir()],
                ["state.json"],
            )

            # persist_pstack_skills_if_explicit gates on requested_mode and installed==True.
            self.assertIsNone(
                pref.persist_pstack_skills_if_explicit(
                    {"installed": True, "plugin_dir": str(dest)},
                    None,
                    state_file=state_file,
                )
            )
            self.assertIsNone(
                pref.persist_pstack_skills_if_explicit(
                    {"installed": False, "plugin_dir": str(dest)},
                    "omit",
                    state_file=state_file,
                )
            )
            self.assertIsNone(
                pref.persist_pstack_skills_if_explicit(
                    {"installed": True},
                    "omit",
                    state_file=state_file,
                )
            )
            saved = pref.persist_pstack_skills_if_explicit(
                {"installed": True},
                "omit",
                state_file=state_file,
                fallback_dest_dir=dest,
            )
            self.assertEqual(saved, state_file)
            self.assertEqual(
                pref.read_pstack_skills_preference(dest, state_file=state_file).mode,
                "omit",
            )

    def test_relative_state_file_roundtrip_and_sudo_outside_home_refusal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            home = base / "home"
            home.mkdir()
            ident = TargetUserIdentity(
                os.geteuid(), os.getegid(), "tester", home, False, "linux"
            )
            ufs = PosixDirFdUserFs(ident, allow_sticky_tmp_parent=True)
            dest_a = base / "plugins_a" / "aemu-harness"
            dest_b = base / "plugins_b" / "aemu-harness"

            prev_cwd = os.getcwd()
            try:
                os.chdir(base)
                rel_state = os.path.join("home", ".android", "emu-dev-cli", "state.json")
                self.assertTrue(
                    pref.resolve_harness_install_state_path(state_file=rel_state).is_absolute()
                )
                pref.write_pstack_skills_preference(
                    dest_a, "omit", state_file=rel_state, user_fs=ufs
                )
                # Relative state_file inside home must read cleanly and preserve dest_a on second write.
                r_a = pref.read_pstack_skills_preference(
                    dest_a, state_file=rel_state, fs=ufs
                )
                self.assertEqual(r_a, pref.PreferenceReadResult("omit", ()))
                pref.write_pstack_skills_preference(
                    dest_b, "bundle", state_file=rel_state, user_fs=ufs
                )
                with patch.dict(os.environ, {pref.ENV_HARNESS_INSTALL_STATE_FILE: rel_state}):
                    self.assertEqual(
                        pref.read_pstack_skills_preference(dest_a, fs=ufs),
                        pref.PreferenceReadResult("omit", ()),
                    )
                    self.assertEqual(
                        pref.read_pstack_skills_preference(dest_b, fs=ufs),
                        pref.PreferenceReadResult("bundle", ()),
                    )
            finally:
                os.chdir(prev_cwd)

            # Escalated under sudo: outside-home writes raise OUTSIDE_HOME_WRITE_REFUSED
            # and outside-home fallback reads are refused without calling bare os.lstat/Path.read_bytes.
            sudo_ident = TargetUserIdentity(1000, 1000, "tester", home, True, "linux")
            sudo_ufs = PosixDirFdUserFs(sudo_ident, allow_sticky_tmp_parent=True)
            outside_state = base / "outside" / "sudo_state.json"
            outside_state.parent.mkdir(parents=True)
            outside_state.write_text('{"version": 1, "destinations": {}}\n', encoding="utf-8")

            with patch.object(
                pref, "_write_atomic_fallback", side_effect=AssertionError("must not fallback write")
            ), patch("os.lstat", side_effect=AssertionError("must not root lstat")):
                with self.assertRaises(EmuCliError) as exc_ctx:
                    pref.write_pstack_skills_preference(
                        dest_a, "bundle", state_file=outside_state, user_fs=sudo_ufs
                    )
                self.assertEqual(exc_ctx.exception.error_code, "OUTSIDE_HOME_WRITE_REFUSED")

                res_sudo = pref.read_pstack_skills_preference(
                    dest_a, state_file=outside_state, fs=sudo_ufs
                )
                self.assertEqual(res_sudo.mode, "auto")
                self.assertEqual(res_sudo.problems[0].code, "preference_read_failed")
                self.assertIn("sudo", res_sudo.problems[0].detail)

            with patch("os.geteuid", return_value=0), \
                 patch.dict(os.environ, {"SUDO_UID": "1000"}), \
                 patch("os.lstat", side_effect=AssertionError("must not root lstat")), \
                 patch.object(Path, "read_bytes", side_effect=AssertionError("must not root read")):
                res_euid0 = pref.read_pstack_skills_preference(
                    dest_a, home_dir=home, state_file=outside_state
                )
                self.assertEqual(res_euid0.mode, "auto")
                self.assertEqual(res_euid0.problems[0].code, "preference_read_failed")
                self.assertIn("sudo", res_euid0.problems[0].detail)

            with patch("os.geteuid", return_value=0), \
                 patch.dict(os.environ, {"SUDO_UID": "not-an-int"}):
                res_bad_uid = pref.read_pstack_skills_preference(
                    dest_a, state_file=outside_state
                )
                self.assertEqual(res_bad_uid.mode, "auto")
                self.assertEqual(res_bad_uid.problems[0].code, "preference_read_failed")
                self.assertIn("target home", res_bad_uid.problems[0].detail)


if __name__ == "__main__":
    unittest.main()
