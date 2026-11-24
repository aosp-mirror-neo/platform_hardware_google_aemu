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
"""Unit tests for `lib.source_config` and `core.context` config helpers."""

from __future__ import annotations

import argparse
import ast
import io
import json
import os
from pathlib import Path
import tempfile
from types import MappingProxyType
import unittest
from unittest.mock import patch

from commands import source_directory
from core import context as core_context
from core.errors import ExecutionError
from lib import source_config
from lib import workspace
from lib.path_utils import atomic_write_text


def _clear_config_env() -> dict[str, str]:
    """Returns a copy of `os.environ` with `EMU_DEV_CLI_CONFIG_PATH` omitted."""
    env = dict(os.environ)
    env.pop(core_context.ENV_CONFIG_PATH, None)
    return env


class CoreContextConfigHelpersTest(unittest.TestCase):
    """Tests `core.context` shared defaults, path resolution, and loading."""

    def test_defaults_are_single_sourced_immutable_mapping_proxies(
        self,) -> None:
        self.assertIsInstance(core_context.DEFAULT_CODESEARCH_URLS,
                              MappingProxyType)
        self.assertIsInstance(core_context.BAZEL_REPO_DIRS, MappingProxyType)
        self.assertIs(
            source_config.DEFAULT_CODESEARCH_URLS,
            core_context.DEFAULT_CODESEARCH_URLS,
        )
        self.assertIs(
            source_config.BAZEL_REPO_DIRS,
            core_context.BAZEL_REPO_DIRS,
        )
        self.assertIs(
            workspace.BAZEL_REPO_DIRS,
            core_context.BAZEL_REPO_DIRS,
        )
        self.assertIs(
            source_directory.DEFAULT_CODESEARCH_URLS,
            core_context.DEFAULT_CODESEARCH_URLS,
        )
        self.assertIsInstance(source_config.DEFAULT_BRANCHES, tuple)
        for dirs in core_context.BAZEL_REPO_DIRS.values():
            self.assertIsInstance(dirs, tuple)

        with self.assertRaises(TypeError):
            core_context.DEFAULT_CODESEARCH_URLS[
                "new"] = "x"  # type: ignore[index]
        with self.assertRaises(TypeError):
            core_context.BAZEL_REPO_DIRS["@new//"] = ("x",
                                                     )  # type: ignore[index]

        copied = core_context.DEFAULT_CODESEARCH_URLS.copy()
        copied["custom"] = "https://example.invalid/"
        self.assertNotIn("custom", core_context.DEFAULT_CODESEARCH_URLS)

    def test_empty_and_normalize_user_config_dict(self) -> None:
        first = core_context.empty_user_config_dict()
        second = core_context.empty_user_config_dict()
        self.assertEqual(first, {
            "source_directories": {},
            "codesearch_urls": {}
        })
        self.assertIsNot(first, second)

        for bad_root in ([], "text", 42, None, True):
            with self.assertRaises(ValueError):
                core_context.normalize_user_config_dict(bad_root)

        raw_dirs = {"emu-main-next": "/work/源码_🚀_é"}
        normalized = core_context.normalize_user_config_dict({
            "source_directories": raw_dirs,
            "codesearch_urls": ["not-a-dict"],
            "extra_key": "keep-测试_🚀_é",
        })
        self.assertEqual(normalized["source_directories"], raw_dirs)
        self.assertIsNot(normalized["source_directories"], raw_dirs)
        self.assertEqual(normalized["codesearch_urls"], {})
        self.assertEqual(normalized["extra_key"], "keep-测试_🚀_é")

        normalized_bad_dirs = core_context.normalize_user_config_dict({
            "source_directories": "invalid",
            "codesearch_urls": {
                "b": "u"
            }
        })
        self.assertEqual(normalized_bad_dirs["source_directories"], {})
        self.assertEqual(normalized_bad_dirs["codesearch_urls"], {"b": "u"})

        proxy_root = MappingProxyType({
            "source_directories": MappingProxyType({"emu-main-next": "/ws/p"}),
            "codesearch_urls": core_context.DEFAULT_CODESEARCH_URLS,
        })
        normalized_proxy = core_context.normalize_user_config_dict(proxy_root)
        self.assertEqual(normalized_proxy["source_directories"],
                         {"emu-main-next": "/ws/p"})
        self.assertEqual(normalized_proxy["codesearch_urls"],
                         dict(core_context.DEFAULT_CODESEARCH_URLS))

    def test_resolve_user_config_path_precedence(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cfg_测试_🚀_") as tmp_dir:
            explicit = Path(tmp_dir) / "explicit_é.json"
            env_file = Path(tmp_dir) / "env_测试_🚀.json"
            fake_home = Path(tmp_dir) / "home_🚀_é"

            with patch.dict(
                    os.environ,
                {core_context.ENV_CONFIG_PATH: str(env_file)},
            ):
                # Explicit config_file takes highest precedence.
                self.assertEqual(
                    core_context.resolve_user_config_path(explicit,
                                                          home_dir=fake_home),
                    explicit,
                )
                # Explicit home_dir beats EMU_DEV_CLI_CONFIG_PATH.
                self.assertEqual(
                    core_context.resolve_user_config_path(home_dir=fake_home),
                    fake_home / ".android" / "emu-dev-cli.json",
                )
                # Both None honors EMU_DEV_CLI_CONFIG_PATH.
                self.assertEqual(
                    core_context.resolve_user_config_path(),
                    env_file,
                )

            # Whitespace-only override falls back to Path.home().
            with patch.dict(
                    os.environ,
                {core_context.ENV_CONFIG_PATH: "   "},
            ):
                expected = Path.home() / ".android" / "emu-dev-cli.json"
                self.assertEqual(core_context.resolve_user_config_path(),
                                 expected)

            # Unset override falls back to Path.home().
            with patch.dict(os.environ, _clear_config_env(), clear=True):
                expected = Path.home() / ".android" / "emu-dev-cli.json"
                self.assertEqual(core_context.resolve_user_config_path(),
                                 expected)

    def test_load_user_config_dict_missing_corrupt_and_backup_recovery(
        self,) -> None:
        with tempfile.TemporaryDirectory(prefix="bak_测试_🚀_") as tmp_dir:
            cfg = Path(tmp_dir) / "emu-dev-cli.json"
            bak = Path(f"{cfg}.bak")

            # Missing primary & backup -> empty normalized dict.
            self.assertEqual(
                core_context.load_user_config_dict(cfg, strict=False),
                {
                    "source_directories": {},
                    "codesearch_urls": {}
                },
            )
            self.assertEqual(
                core_context.load_user_config_dict(cfg, strict=True),
                {
                    "source_directories": {},
                    "codesearch_urls": {}
                },
            )

            # Missing primary + corrupt backup -> empty normalized dict.
            bak.write_text("{broken", encoding="utf-8")
            self.assertEqual(
                core_context.load_user_config_dict(cfg, strict=True),
                {
                    "source_directories": {},
                    "codesearch_urls": {}
                },
            )

            # Missing primary + valid UTF-8 backup -> recovers backup.
            bak_payload = {
                "source_directories": {
                    "emu-main-next": f"{tmp_dir}/源码_🚀_é"
                },
                "codesearch_urls": {},
            }
            bak.write_text(json.dumps(bak_payload, ensure_ascii=False),
                           encoding="utf-8")
            self.assertEqual(
                core_context.load_user_config_dict(cfg, strict=True),
                bak_payload,
            )

            # Corrupt primary (malformed JSON) + valid backup -> recovers.
            cfg.write_text("{not json", encoding="utf-8")
            self.assertEqual(
                core_context.load_user_config_dict(cfg, strict=False),
                bak_payload,
            )
            self.assertEqual(
                core_context.load_user_config_dict(cfg, strict=True),
                bak_payload,
            )

            # Invalid UTF-8 bytes + corrupt backup.
            cfg.write_bytes(b"\xff\xfe\x00invalid")
            bak.write_text("[]", encoding="utf-8")
            self.assertEqual(
                core_context.load_user_config_dict(cfg, strict=False),
                {
                    "source_directories": {},
                    "codesearch_urls": {}
                },
            )
            with self.assertRaises(ExecutionError) as err_ctx:
                core_context.load_user_config_dict(cfg, strict=True)
            self.assertEqual(
                err_ctx.exception.error_code,
                core_context.CONFIG_ERROR_CODE_CORRUPT,
            )

            # Primary JSON root is a list instead of object, no backup.
            bak.unlink()
            cfg.write_text("[1, 2, 3]", encoding="utf-8")
            self.assertEqual(
                core_context.load_user_config_dict(cfg, strict=False),
                {
                    "source_directories": {},
                    "codesearch_urls": {}
                },
            )
            with self.assertRaises(ExecutionError) as list_err:
                core_context.load_user_config_dict(cfg, strict=True)
            self.assertEqual(list_err.exception.error_code,
                             "CORRUPT_CONFIG_FILE")

            # Directory at primary path triggers OSError -> handled safely.
            cfg.unlink()
            cfg.mkdir()
            self.assertEqual(
                core_context.load_user_config_dict(cfg, strict=False),
                {
                    "source_directories": {},
                    "codesearch_urls": {}
                },
            )
            with self.assertRaises(ExecutionError):
                core_context.load_user_config_dict(cfg, strict=True)

    def test_app_config_parity_with_source_config_and_env_override(
        self,) -> None:
        with tempfile.TemporaryDirectory(prefix="parity_测试_🚀_") as tmp_dir:
            fake_home = Path(tmp_dir) / "home_é"
            home_cfg = fake_home / ".android" / "emu-dev-cli.json"
            home_cfg.parent.mkdir(parents=True)
            src_path = f"{tmp_dir}/ws_测试_🚀_é"
            env_cfg = Path(tmp_dir) / "env_override.json"

            home_cfg.write_text(
                json.dumps(
                    {
                        "source_directories": {
                            "emu-main-next": src_path,
                            "empty-branch": "",
                            "null-branch": None,
                        },
                        "codesearch_urls": {
                            "git_main": "https://cs.example/custom:",
                        },
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            env_cfg.write_text(
                json.dumps(
                    {"source_directories": {
                        "emu-main-next": f"{tmp_dir}/env"
                    }},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            with patch.dict(os.environ,
                            {core_context.ENV_CONFIG_PATH: str(env_cfg)}):
                # home_dir beats EMU_DEV_CLI_CONFIG_PATH in both layers.
                app_home = core_context.AppConfig.from_environment(
                    home_dir=fake_home)
                self.assertEqual(app_home.config_file, home_cfg)
                self.assertEqual(
                    app_home.get_source_directory("emu-main-next"),
                    source_config.get_source_directory("emu-main-next",
                                                       home_dir=fake_home),
                )
                self.assertIsNone(app_home.get_source_directory("empty-branch"))
                self.assertIsNone(app_home.get_source_directory("null-branch"))
                self.assertIsNone(
                    source_config.get_source_directory("empty-branch",
                                                       home_dir=fake_home))
                self.assertIsNone(
                    source_config.get_source_directory("null-branch",
                                                       home_dir=fake_home))
                self.assertEqual(
                    app_home.get_codesearch_url_prefix("git_main"),
                    source_config.get_codesearch_url_prefix("git_main",
                                                            home_dir=fake_home),
                )

                # Unspecified config_file/home_dir honors env var in both.
                app_env = core_context.AppConfig.from_environment()
                self.assertEqual(app_env.config_file, env_cfg)
                self.assertEqual(
                    app_env.get_source_directory("emu-main-next"),
                    f"{tmp_dir}/env",
                )
                self.assertEqual(
                    source_config.get_source_directory("emu-main-next"),
                    f"{tmp_dir}/env",
                )

            # Backup recovery works inside AppConfig.from_environment too.
            bak = Path(f"{home_cfg}.bak")
            bak.write_text(home_cfg.read_text(encoding="utf-8"),
                           encoding="utf-8")
            home_cfg.write_text("{corrupt", encoding="utf-8")
            recovered = core_context.AppConfig.from_environment(
                config_file=home_cfg)
            self.assertEqual(recovered.get_source_directory("emu-main-next"),
                             src_path)


class SourceConfigTest(unittest.TestCase):
    """Comprehensive tests targeting 100% coverage of `lib.source_config`."""

    def test_resolve_config_file_path_branches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            explicit = Path(tmp_dir) / "explicit.json"
            patched = os.path.join(tmp_dir, "patched.json")
            env_cfg = os.path.join(tmp_dir, "env.json")

            self.assertEqual(source_config.resolve_config_file_path(explicit),
                             explicit)
            self.assertEqual(
                source_config.resolve_config_file_path(home_dir=tmp_dir),
                Path(tmp_dir) / ".android" / "emu-dev-cli.json",
            )
            with patch.object(source_config, "CONFIG_FILE_PATH", patched):
                self.assertEqual(source_config.resolve_config_file_path(),
                                 Path(patched))
            with patch.dict(os.environ,
                            {source_config.ENV_CONFIG_PATH: env_cfg}):
                self.assertEqual(source_config.resolve_config_file_path(),
                                 Path(env_cfg))

    def test_save_load_and_custom_text_writer_parity(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sc_测试_🚀_") as tmp_dir:
            cfg_path = Path(tmp_dir) / "nested_é" / "emu-dev-cli.json"
            writes: list[tuple[Path, str]] = []

            def spy_writer(dest: Path, content: str) -> None:
                writes.append((dest, content))
                atomic_write_text(dest, content)

            first_data = {
                "source_directories": {
                    "emu-main-next": f"{tmp_dir}/源码_🚀_é",
                },
                "codesearch_urls": {},
            }
            source_config.save_config(first_data,
                                      config_path=cfg_path,
                                      text_writer=spy_writer)
            self.assertEqual(len(writes), 1)
            self.assertEqual(writes[0][0], cfg_path)
            self.assertIn("源码_🚀_é", writes[0][1])
            self.assertTrue(writes[0][1].endswith("\n"))
            self.assertFalse(Path(f"{cfg_path}.bak").exists())

            second_data = {
                "source_directories": {
                    "emu-main-next": f"{tmp_dir}/源码_🚀_é",
                    "emu-main-dev": f"{tmp_dir}/dev_é",
                },
                "codesearch_urls": {},
            }
            source_config.save_config(second_data,
                                      config_path=cfg_path,
                                      text_writer=spy_writer)
            self.assertEqual(len(writes), 3)
            self.assertEqual(writes[1][0], Path(f"{cfg_path}.bak"))
            self.assertEqual(json.loads(writes[1][1]), first_data)
            self.assertEqual(writes[2][0], cfg_path)
            self.assertEqual(json.loads(writes[2][1]), second_data)

            # Corrupt primary must NOT overwrite valid .bak on direct save.
            prior_bak = Path(f"{cfg_path}.bak").read_text(encoding="utf-8")
            cfg_path.write_text("{corrupt", encoding="utf-8")
            writes.clear()
            source_config.save_config(
                {
                    "source_directories": {
                        "git_main": "/a"
                    },
                    "codesearch_urls": {}
                },
                config_path=cfg_path,
                text_writer=spy_writer,
            )
            self.assertEqual(len(writes), 1)
            self.assertEqual(writes[0][0], cfg_path)
            self.assertEqual(
                Path(f"{cfg_path}.bak").read_text(encoding="utf-8"),
                prior_bak,
            )

    def test_set_and_get_source_directory_with_unicode_and_home_dir(
        self,) -> None:
        with tempfile.TemporaryDirectory(prefix="sd_测试_🚀_") as tmp_dir:
            fake_home = Path(tmp_dir) / "home_é"
            target_ws = Path(tmp_dir) / "repo_测试_🚀_é"
            saved_paths: list[Path] = []

            def recording_writer(dest: Path, content: str) -> None:
                saved_paths.append(dest)
                atomic_write_text(dest, content)

            self.assertIsNone(
                source_config.get_source_directory("emu-main-next",
                                                   home_dir=fake_home))
            saved = source_config.set_source_directory(
                "emu-main-next",
                target_ws,
                home_dir=fake_home,
                text_writer=recording_writer,
            )
            self.assertEqual(saved, os.path.abspath(str(target_ws)))
            self.assertEqual(
                saved_paths,
                [fake_home / ".android" / "emu-dev-cli.json"],
            )
            self.assertEqual(
                source_config.get_source_directory("emu-main-next",
                                                   home_dir=fake_home),
                saved,
            )

    def test_codesearch_urls_get_set_ensure_and_build(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cs_测试_🚀_") as tmp_dir:
            cfg = Path(tmp_dir) / "emu-dev-cli.json"
            writes: list[Path] = []

            def counting_writer(dest: Path, content: str) -> None:
                writes.append(dest)
                atomic_write_text(dest, content)

            # Default URL lookup for known & unknown branches.
            self.assertEqual(
                source_config.get_codesearch_url_prefix("emu-main-dev",
                                                        config_path=cfg),
                source_config.DEFAULT_CODESEARCH_URLS["emu-main-dev"],
            )
            self.assertEqual(
                source_config.get_codesearch_url_prefix("unknown-branch",
                                                        config_path=cfg),
                source_config.DEFAULT_CODESEARCH_URLS["emu-main-next"],
            )

            # ensure_codesearch_urls_config initializes missing file once.
            ensured = source_config.ensure_codesearch_urls_config(
                config_path=cfg, text_writer=counting_writer)
            self.assertEqual(ensured,
                             dict(source_config.DEFAULT_CODESEARCH_URLS))
            self.assertEqual(writes, [cfg])

            # Second call is a no-op because map already matches defaults.
            writes.clear()
            source_config.ensure_codesearch_urls_config(
                config_path=cfg, text_writer=counting_writer)
            self.assertEqual(writes, [])

            # Custom prefix without trailing ':' or '/' auto-appends ':'.
            set_res = source_config.set_codesearch_url_prefix(
                "custom-colon",
                "https://cs.example/branch",
                config_path=cfg,
                text_writer=counting_writer,
            )
            self.assertEqual(set_res, "https://cs.example/branch")
            self.assertEqual(
                source_config.build_codesearch_url("foo/测试_🚀.py",
                                                   "custom-colon",
                                                   config_path=cfg),
                "https://cs.example/branch:foo/测试_🚀.py",
            )

            # Custom prefix ending with '/' does not append ':'.
            source_config.set_codesearch_url_prefix(
                "custom-slash",
                "https://cs.example/root/",
                config_path=cfg,
            )
            self.assertEqual(
                source_config.build_codesearch_url("a/b.py",
                                                   "custom-slash",
                                                   config_path=cfg),
                "https://cs.example/root/a/b.py",
            )

            # Default prefix ending with ':' does not double ':'.
            self.assertTrue(
                source_config.build_codesearch_url(
                    "README.md", "emu-main-next",
                    config_path=cfg).endswith(":README.md"))

            # Corrupt config with no backup is never overwritten.
            bak = Path(f"{cfg}.bak")
            if bak.exists():
                bak.unlink()
            cfg.write_text("{corrupt", encoding="utf-8")
            returned = source_config.ensure_codesearch_urls_config(
                config_path=cfg)
            self.assertEqual(returned,
                             dict(source_config.DEFAULT_CODESEARCH_URLS))
            self.assertEqual(cfg.read_text(encoding="utf-8"), "{corrupt")

    def test_get_all_and_find_file_in_source_directories(self) -> None:
        with tempfile.TemporaryDirectory(prefix="all_测试_🚀_") as tmp_dir:
            root = Path(tmp_dir)
            ws_a = root / "ws_a_测试_🚀"
            ws_a.mkdir()
            (ws_a / "notes_é.txt").write_text("ok", encoding="utf-8")
            missing_ws = root / "does_not_exist"

            ancestor_ws = root / "tree"
            nested = ancestor_ws / "a" / "b" / "c"
            nested.mkdir(parents=True)
            (ancestor_ws / "hardware").mkdir()
            (ancestor_ws / "hardware" / "probe.txt").write_text(
                "here", encoding="utf-8")

            tp_ws = root / "tp_tree"
            (tp_ws / "third_party").mkdir(parents=True)

            cfg = root / "emu-dev-cli.json"
            source_config.save_config(
                {
                    "source_directories": {
                        "b1": str(ws_a),
                        "b2": str(ws_a),  # duplicate path deduplicated
                        "b3": str(missing_ws),
                        "b4": "",
                        "b5": 123,
                    },
                    "codesearch_urls": {},
                },
                config_path=cfg,
            )

            dirs = source_config.get_all_source_directories(config_path=cfg,
                                                            start_dir=nested)
            self.assertIn(str(ws_a), dirs)
            self.assertIn(str(ancestor_ws), dirs)
            self.assertEqual(dirs.count(str(ws_a)), 1)
            self.assertNotIn(str(missing_ws), dirs)

            tp_dirs = source_config.get_all_source_directories(config_path=cfg,
                                                               start_dir=tp_ws)
            self.assertIn(str(tp_ws), tp_dirs)

            # Walk stopping at filesystem root hits `parent == curr` break.
            fs_root_dirs = source_config.get_all_source_directories(
                config_path=cfg, start_dir=os.path.abspath(os.sep))
            self.assertEqual(fs_root_dirs, [str(ws_a)])

            found = source_config.find_file_in_source_directories(
                "notes_é.txt", config_path=cfg, start_dir=nested)
            self.assertEqual(found, os.path.join(str(ws_a), "notes_é.txt"))
            found_hw = source_config.find_file_in_source_directories(
                os.path.join("hardware", "probe.txt"),
                config_path=cfg,
                start_dir=nested,
            )
            self.assertEqual(
                found_hw,
                os.path.join(str(ancestor_ws), "hardware", "probe.txt"),
            )
            self.assertIsNone(
                source_config.find_file_in_source_directories(
                    "missing/file.txt", config_path=cfg, start_dir=nested))


class SourceDirectoryCompatAndCliTest(unittest.TestCase):
    """Tests `commands.source_directory` compat shims and CLI handlers."""

    def test_compat_wrappers_with_patched_config_file_path_and_env(
        self,) -> None:
        with tempfile.TemporaryDirectory(prefix="cli_测试_🚀_") as tmp_dir:
            root = Path(tmp_dir)
            ws = root / "ws_🚀"
            ws.mkdir()
            (ws / "marker.txt").write_text("hi", encoding="utf-8")
            cfg_path = str(root / "emu-dev-cli.json")

            # 1. Patched `source_directory.CONFIG_FILE_PATH` compatibility.
            with patch.object(source_directory, "CONFIG_FILE_PATH", cfg_path):
                saved = source_directory.set_source_directory(
                    "emu-main-next", str(ws))
                self.assertEqual(saved, str(ws))
                self.assertEqual(
                    source_directory.get_source_directory("emu-main-next"),
                    str(ws),
                )
                self.assertEqual(
                    source_directory.load_config()["source_directories"]
                    ["emu-main-next"],
                    str(ws),
                )
                source_directory.set_codesearch_url_prefix(
                    "custom", "https://cs.example/p")
                self.assertEqual(
                    source_directory.get_codesearch_url_prefix("custom"),
                    "https://cs.example/p",
                )
                self.assertEqual(
                    source_directory.build_codesearch_url("a.py", "custom"),
                    "https://cs.example/p:a.py",
                )
                ensured = source_directory.ensure_codesearch_urls_config()
                self.assertEqual(ensured,
                                 dict(core_context.DEFAULT_CODESEARCH_URLS))
                self.assertIn(str(ws),
                              source_directory.get_all_source_directories())
                self.assertEqual(
                    source_directory.find_file_in_source_directories(
                        "marker.txt"),
                    str(ws / "marker.txt"),
                )
                source_directory.save_config({
                    "source_directories": {},
                    "codesearch_urls": {}
                })

            # 2. Unpatched path honors EMU_DEV_CLI_CONFIG_PATH env override.
            env_cfg = str(root / "env_cfg.json")
            with patch.dict(os.environ,
                            {core_context.ENV_CONFIG_PATH: env_cfg}):
                source_directory.set_source_directory("emu-main-next", str(ws))
                self.assertEqual(
                    source_directory.get_source_directory("emu-main-next"),
                    str(ws),
                )
                self.assertEqual(
                    source_directory.ensure_codesearch_urls_config(),
                    dict(core_context.DEFAULT_CODESEARCH_URLS),
                )
                source_directory.set_codesearch_url_prefix(
                    "env-b", "https://cs.example/env/")
                self.assertEqual(
                    source_directory.get_codesearch_url_prefix("env-b"),
                    "https://cs.example/env/",
                )
                self.assertEqual(
                    source_directory.build_codesearch_url("x.py", "env-b"),
                    "https://cs.example/env/x.py",
                )
                self.assertIn(str(ws),
                              source_directory.get_all_source_directories())
                self.assertEqual(
                    source_directory.find_file_in_source_directories(
                        "marker.txt"),
                    str(ws / "marker.txt"),
                )
                self.assertEqual(
                    source_directory.load_config()["source_directories"]
                    ["emu-main-next"],
                    str(ws),
                )
                source_directory.save_config({
                    "source_directories": {},
                    "codesearch_urls": {}
                })

    def test_cli_handlers_and_first_time_setup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            ws = root / "checkout"
            ws.mkdir()
            cfg = str(root / "cfg.json")

            parser = argparse.ArgumentParser(prog="emu-dev-cli")
            sub = parser.add_subparsers(dest="subcommand")
            source_directory.register_parser(sub)
            parsed = parser.parse_args(
                ["source-directory", "get", "emu-main-next", "--url"])
            self.assertTrue(parsed.codesearch_url)

            with patch.dict(os.environ, {core_context.ENV_CONFIG_PATH: cfg}):
                ctx = core_context.ExecutionContext.for_testing(root)
                out_buf = io.StringIO()
                err_buf = io.StringIO()
                with patch("sys.stdout", out_buf), patch("sys.stderr", err_buf):
                    res_list_empty = source_directory.run_list(
                        argparse.Namespace(json=False))
                    self.assertEqual(res_list_empty.exit_code, 0)

                    res_setup = source_directory.run_first_time_setup(
                        interactive=False)
                    self.assertIn("source_directories", res_setup)
                    self.assertEqual(
                        res_setup["codesearch_urls"],
                        dict(core_context.DEFAULT_CODESEARCH_URLS),
                    )
                    # Returns early when source_directories is populated.
                    res_setup_again = source_directory.run_first_time_setup(
                        interactive=False)
                    self.assertEqual(
                        res_setup_again["source_directories"],
                        res_setup["source_directories"],
                    )

                    set_cmd = source_directory.SourceDirectorySetCommand()
                    res_set = set_cmd.execute(
                        argparse.Namespace(
                            branch="emu-main-next",
                            path=str(ws),
                            json=True,
                        ),
                        ctx,
                    )
                    self.assertEqual(res_set.exit_code, 0)
                    self.assertEqual(res_set.data["config_file"], cfg)

                    get_cmd = source_directory.SourceDirectoryGetCommand()
                    res_get_ok = get_cmd.execute(
                        argparse.Namespace(
                            branch="emu-main-next",
                            codesearch_url=False,
                            json=True,
                        ),
                        ctx,
                    )
                    self.assertEqual(res_get_ok.exit_code, 0)
                    self.assertEqual(res_get_ok.data["source_directory"],
                                     str(ws))

                    res_get_text = get_cmd.execute(
                        argparse.Namespace(
                            branch="emu-main-next",
                            codesearch_url=False,
                            json=False,
                        ),
                        ctx,
                    )
                    self.assertEqual(res_get_text.exit_code, 0)
                    self.assertEqual(res_get_text.data["source_directory"],
                                     str(ws))

                    res_url_json = source_directory.run_get(
                        argparse.Namespace(
                            branch="emu-main-next",
                            codesearch_url=True,
                            json=True,
                        ))
                    self.assertEqual(res_url_json.exit_code, 0)
                    self.assertEqual(
                        res_url_json.data["codesearch_url"],
                        core_context.DEFAULT_CODESEARCH_URLS["emu-main-next"],
                    )

                    res_url_text = source_directory.run_get(
                        argparse.Namespace(
                            branch="emu-main-next",
                            codesearch_url=True,
                            json=False,
                        ))
                    self.assertEqual(res_url_text.exit_code, 0)

                    res_get_missing = source_directory.run_get(
                        argparse.Namespace(
                            branch="missing-branch",
                            codesearch_url=False,
                            json=True,
                        ))
                    self.assertEqual(res_get_missing.exit_code, 1)

                    list_cmd = source_directory.SourceDirectoryListCommand()
                    res_list_json = list_cmd.execute(
                        argparse.Namespace(json=True), ctx)
                    self.assertEqual(res_list_json.exit_code, 0)
                    self.assertEqual(res_list_json.data["config_file"], cfg)

                    res_list_text = list_cmd.execute(
                        argparse.Namespace(json=False), ctx)
                    self.assertEqual(res_list_text.exit_code, 0)
                    self.assertIn(str(ws), out_buf.getvalue())

            # Interactive TTY setup populates a path and handles EOFError.
            tty_cfg = str(root / "tty_cfg.json")
            responses = iter([str(ws), EOFError(), "", ""])

            def _fake_input(_prompt: str) -> str:
                nxt = next(responses)
                if isinstance(nxt, BaseException):
                    raise nxt
                return nxt

            class _FakeTty(io.StringIO):

                def isatty(self) -> bool:
                    return True

            with patch.object(source_directory, "CONFIG_FILE_PATH", tty_cfg):
                tty_out = io.StringIO()
                with (
                        patch("sys.stdin", _FakeTty()),
                        patch("sys.stdout", tty_out),
                        patch("builtins.input", side_effect=_fake_input),
                ):
                    tty_res = source_directory.run_first_time_setup(
                        interactive=True)
                self.assertEqual(tty_res["source_directories"]["emu-main-dev"],
                                 str(ws))
                self.assertEqual(tty_res["source_directories"]["emu-main-next"],
                                 "")
                self.assertIn(tty_cfg, tty_out.getvalue())

    def test_save_config_error_handling_and_restore_from_bak(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            cfg = Path(tmp_dir) / "emu-dev-cli.json"
            bak = Path(f"{cfg}.bak")
            initial = {
                "source_directories": {
                    "emu-main-next": tmp_dir
                },
                "codesearch_urls": dict(source_config.DEFAULT_CODESEARCH_URLS),
            }
            source_config.save_config(initial, config_path=cfg)

            # Backup OSError is tolerated while primary write still runs.
            def fail_backup_only(dest: Path, content: str) -> None:
                if dest == bak:
                    raise OSError("backup write failed")
                atomic_write_text(dest, content)

            updated = {
                "source_directories": {
                    "emu-main-next": f"{tmp_dir}/v2"
                },
                "codesearch_urls": dict(source_config.DEFAULT_CODESEARCH_URLS),
            }
            source_config.save_config(updated,
                                      config_path=cfg,
                                      text_writer=fail_backup_only)
            self.assertEqual(
                source_config.get_source_directory("emu-main-next",
                                                   config_path=cfg),
                f"{tmp_dir}/v2",
            )

            # Primary write OSError must propagate loudly.
            def fail_primary(dest: Path, content: str) -> None:
                if dest == cfg:
                    raise OSError("primary disk full")
                atomic_write_text(dest, content)

            with self.assertRaises(OSError):
                source_config.save_config(updated,
                                          config_path=cfg,
                                          text_writer=fail_primary)

            # Missing primary with valid .bak restores primary on ensure call.
            bak.write_text(json.dumps(initial, ensure_ascii=False),
                           encoding="utf-8")
            cfg.unlink()
            ensured = source_config.ensure_codesearch_urls_config(
                config_path=cfg)
            self.assertEqual(ensured,
                             dict(source_config.DEFAULT_CODESEARCH_URLS))
            self.assertTrue(cfg.is_file())
            self.assertEqual(
                source_config.get_source_directory("emu-main-next",
                                                   config_path=cfg),
                tmp_dir,
            )

    def test_target_resolver_find_workspace_root_uses_source_config(
        self,) -> None:
        from lib.perf import target_resolver

        with tempfile.TemporaryDirectory() as tmp_dir:
            isolated = Path(tmp_dir) / "no_workspace"
            isolated.mkdir()
            cfg = Path(tmp_dir) / "emu-dev-cli.json"
            ws = Path(tmp_dir) / "emu_ws_🚀"
            source_config.set_source_directory("emu-main-next",
                                               str(ws),
                                               config_path=cfg)
            with (
                    patch("os.getcwd", return_value=str(isolated)),
                    patch.dict(os.environ,
                               {core_context.ENV_CONFIG_PATH: str(cfg)}),
            ):
                self.assertEqual(target_resolver._find_workspace_root(),
                                 str(ws))


class LayerBoundaryStaticAuditTest(unittest.TestCase):
    """Asserts upward-import cleanup across migrated Layer-1/2/install files."""

    def _imported_modules(self, path: Path) -> set[str]:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        mods: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    mods.add(alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                mods.add(node.module)
        return mods

    def test_no_upward_imports_in_context_and_source_config(self) -> None:
        src_root = Path(core_context.__file__).resolve().parent.parent
        ctx_mods = self._imported_modules(src_root / "core" / "context.py")
        for mod in ctx_mods:
            top = mod.split(".", 1)[0]
            self.assertNotIn(
                top,
                {"lib", "commands", "workflows", "install", "targets"},
                f"core.context must stay pure (:emu_core), "
                f"found import {mod!r}",
            )

        sc_mods = self._imported_modules(src_root / "lib" / "source_config.py")
        for mod in sc_mods:
            top = mod.split(".", 1)[0]
            self.assertNotIn(
                top,
                {
                    "commands",
                    "workflows",
                    "install",
                    "targets",
                    "prebuilts",
                    "yaml",
                    "importlib",
                },
                f"lib.source_config must stay pure Layer-2, found {mod!r}",
            )

    def test_migrated_layer2_and_install_modules_drop_source_directory(
        self,) -> None:
        src_root = Path(core_context.__file__).resolve().parent.parent
        for rel in (
                "lib/workspace.py",
                "lib/perf/target_resolver.py",
                "install/installer.py",
                "install/plugin_bundle_installer.py",
                "commands/harness/plugin_installer.py",
        ):
            mods = self._imported_modules(src_root / rel)
            self.assertNotIn(
                "commands.source_directory",
                mods,
                f"{rel} must import lib.source_config, "
                "not commands.source_directory",
            )

    def test_utf8_bom_mapping_proxy_and_backup_atomicity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "emu-dev-cli.json"
            bak_path = Path(f"{cfg_path}.bak")
            bom_payload = (
                b"\xef\xbb\xbf"
                b'{"source_directories": {"emu-main-next": "/ws/bom"}, '
                b'"codesearch_urls": {}}\n'
            )
            cfg_path.write_bytes(bom_payload)
            loaded = source_config.load_config(config_path=cfg_path)
            self.assertEqual(
                loaded["source_directories"]["emu-main-next"],
                "/ws/bom",
            )

            bak_path.write_text('{"marker": "keep"}\n', encoding="utf-8")
            with self.assertRaises(TypeError):
                source_config.save_config(
                    {"source_directories": {"bad": object()}},
                    config_path=cfg_path,
                )
            self.assertEqual(
                bak_path.read_text(encoding="utf-8"),
                '{"marker": "keep"}\n',
            )

            source_config.save_config(
                {
                    "source_directories": {"emu-main-next": "/ws/ok"},
                    "codesearch_urls": source_config.DEFAULT_CODESEARCH_URLS,
                },
                config_path=cfg_path,
            )
            reloaded = source_config.load_config(config_path=cfg_path)
            self.assertEqual(
                reloaded["codesearch_urls"],
                dict(source_config.DEFAULT_CODESEARCH_URLS),
            )
            self.assertIn("/ws/bom", bak_path.read_text(encoding="utf-8"))

    def test_old_core_context_fallback_loads_in_isolated_subprocess(
            self) -> None:
        src_root = Path(core_context.__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "cfg.json"
            script = (
                "import importlib, sys\n"
                f"sys.path.insert(0, {str(src_root)!r})\n"
                "ctx = importlib.import_module('core.context')\n"
                "for sym in ('BAZEL_REPO_DIRS', 'ENV_CONFIG_PATH', "
                "'load_user_config_dict', 'normalize_user_config_dict', "
                "'resolve_user_config_path'):\n"
                "    delattr(ctx, sym)\n"
                "sys.modules.pop('lib.source_config', None)\n"
                "sc = importlib.import_module('lib.source_config')\n"
                f"sc.set_source_directory('emu-main-next', {tmp!r}, "
                f"config_path={str(cfg)!r})\n"
                f"got = sc.get_source_directory('emu-main-next', "
                f"config_path={str(cfg)!r})\n"
                f"assert got == {tmp!r}, got\n"
                "try:\n"
                "    sc.normalize_user_config_dict([1, 2])\n"
                "    raise AssertionError('expected ValueError')\n"
                "except ValueError as err:\n"
                "    assert 'got list' in str(err), err\n"
                f"corrupt = {str(Path(tmp) / 'bad.json')!r}\n"
                "open(corrupt, 'w', encoding='utf-8').write('{bad')\n"
                "try:\n"
                "    sc.load_user_config_dict(corrupt, strict=True)\n"
                "    raise AssertionError('expected ExecutionError')\n"
                "except sc.ExecutionError as err:\n"
                "    assert err.remediation and corrupt in err.remediation, err\n"
            )
            import subprocess
            import sys
            proc = subprocess.run(
                [sys.executable, "-I", "-c", script],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)

            # Verify remediation field and backup-failure warning attribution.
            bad_cfg = Path(tmp) / "strict_bad.json"
            bad_cfg.write_text("{broken", encoding="utf-8")
            with self.assertRaises(ExecutionError) as err_ctx:
                core_context.load_user_config_dict(bad_cfg, strict=True)
            self.assertIsNotNone(err_ctx.exception.remediation)
            self.assertIn(str(bad_cfg), err_ctx.exception.remediation or "")

            good_cfg = Path(tmp) / "warn_backup.json"
            good_cfg.write_text('{"source_directories": {}}\n',
                                encoding="utf-8")

            def _fail_backup_only(target: Path, text: str) -> None:
                if target.name.endswith(".bak"):
                    raise OSError("read-only backup")
                atomic_write_text(target, text)

            with self.assertLogs(source_config.LOGGER, level="WARNING") as cm:
                source_config.save_config(
                    {"source_directories": {"emu-main-next": "/ws/new"}},
                    config_path=good_cfg,
                    text_writer=_fail_backup_only,
                )
            joined_logs = "\n".join(cm.output)
            self.assertIn(str(good_cfg), joined_logs)
            self.assertIn(f"{good_cfg}.bak", joined_logs)
            self.assertIn("proceeding to write primary configuration",
                          joined_logs)


if __name__ == "__main__":
    unittest.main()
