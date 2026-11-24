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
"""Comprehensive 1:1 unit tests for `lib.goldfish_libs_catalog`."""

from __future__ import annotations

import ast
import importlib
import json
from pathlib import Path
import unittest

from lib import goldfish_libs_catalog as catalog

_MODULE_PATH = (Path(__file__).resolve().parents[1] / "src" / "lib" /
                "goldfish_libs_catalog.py")
_REQUIRED_KEYS = frozenset(
    {"name", "bazel_target", "header", "namespace", "keywords", "summary"})
_DISALLOWED_PACKAGE_LABELS = frozenset({
    "//emulator/libs/async",
    "//emulator/libs/http",
})


class GoldfishLibsCatalogLayeringTest(unittest.TestCase):
    """Verifies zero-I/O marker, exports, and retirement of legacy module."""

    def test_pure_zero_io_and_no_commands_or_legacy_imports(self) -> None:
        self.assertTrue(catalog.__PURE_ZERO_IO__)
        tree = ast.parse(
            _MODULE_PATH.read_text(encoding="utf-8"),
            filename=str(_MODULE_PATH),
        )
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                self.fail(f"Unexpected import statement: {ast.dump(node)}")
            if isinstance(node, ast.ImportFrom):
                self.assertIn(node.module, {"__future__", "typing"})

    def test_all_exports_and_legacy_module_retired(self) -> None:
        for name in catalog.__all__:
            self.assertTrue(hasattr(catalog, name), msg=f"missing {name}")
        with self.assertRaises(ModuleNotFoundError):
            importlib.import_module("commands.harness.goldfish_libs")


class HeaderTargetLookupTest(unittest.TestCase):
    """Tests `GOLDFISH_HEADER_TO_TARGET` and `target_for_include`."""

    def test_table_entries_are_well_formed_and_unshadowed(self) -> None:
        self.assertIsInstance(catalog.GOLDFISH_HEADER_TO_TARGET, tuple)
        self.assertGreater(len(catalog.GOLDFISH_HEADER_TO_TARGET), 0)
        seen_prefixes: set[str] = set()
        for prefix, target in catalog.GOLDFISH_HEADER_TO_TARGET:
            self.assertIsInstance(prefix, str)
            self.assertIsInstance(target, str)
            self.assertTrue(prefix, msg="empty prefix in table")
            self.assertTrue(target.startswith("//emulator/libs/"), msg=target)
            self.assertNotIn(prefix, seen_prefixes, msg=f"dup: {prefix}")
            seen_prefixes.add(prefix)
            # First-matching-prefix rule: every entry must map to itself.
            self.assertEqual(
                catalog.target_for_include(prefix),
                target,
                msg=f"prefix '{prefix}' is shadowed by an earlier entry",
            )

    def test_target_for_include_exact_prefix_and_fallback_cases(self) -> None:
        expected_hits = (
            ("goldfish/async/testing/fake_loop.h",
             "//emulator/libs/async:async_testing"),
            ("goldfish/async/libuv_event_loop.h",
             "//emulator/libs/async:libuv_event_loop"),
            ("goldfish/async/threaded_event_loop.h",
             "//emulator/libs/async:threaded_event_loop"),
            ("goldfish/async/qemu_event_loop.h",
             "//emulator/libs/async:qemu_event_loop"),
            ("goldfish/async/libuv_socket_factory.h",
             "//emulator/libs/async:libuv_sockets"),
            ("goldfish/async/libuv_process_launcher.h",
             "//emulator/libs/async:libuv_process_launcher"),
            ("goldfish/async/libuv_signal_handlers.h",
             "//emulator/libs/async:libuv_signal_handlers"),
            ("goldfish/async/launch_config.h",
             "//emulator/libs/async:launch_config"),
            ("goldfish/async/uv_to_absl.h", "//emulator/libs/async:uv_to_absl"),
            ("goldfish/async/errno_to_absl.h",
             "//emulator/libs/async:errno_to_absl"),
            ("goldfish/async/async_socket.h",
             "//emulator/libs/async:async_api"),
            ("goldfish/http/web_server.h", "//emulator/libs/http:web_server"),
            ("goldfish/http/other.h", "//emulator/libs/http:http_server"),
            ("goldfish/network/http_client.h",
             "//emulator/libs/network:http_client"),
            ("goldfish/network/generic_netlink_message.h",
             "//emulator/libs/network:generic_netlink_message"),
            ("goldfish/network/io_vector.h",
             "//emulator/libs/network:generic_netlink_message"),
            ("goldfish/network/iovec.h",
             "//emulator/libs/network:generic_netlink_message"),
            ("goldfish/network/dns_resolver.h", "//emulator/libs/network"),
            ("goldfish/file/测试_🚀_é.h", "//emulator/libs/file"),
            ("android/goldfish/ini_file.h", "//emulator/libs/ini_file"),
            ("android/base/testing/test_system.h",
             "//emulator/libs/system:test-headers"),
            ("android/base/system.h", "//emulator/libs/system"),
            ("android/emulation/control/grpc_event_stream_support.h",
             "//emulator/libs/grpc_utils:event-stream"),
            ("android/emulation/control/simple_async_grpc.h",
             "//emulator/libs/grpc_utils:async"),
            ("android/emulation/control/library.h",
             "//emulator/libs/grpc_utils:async"),
            ("android/emulation/control/enum_translate.h",
             "//emulator/libs/grpc_utils:async"),
            ("android/emulation/control/absl_status_translate.h",
             "//emulator/libs/grpc_utils:absl_translate"),
            ("android/emulation/control/utils/service_utils.h",
             "//emulator/libs/grpc_utils:service_utils"),
            ("android/emulation/control/utils/uuid.h",
             "//emulator/libs/grpc_utils:uuid"),
            ("android/emulation/control/interceptor/logging.h",
             "//emulator/libs/grpc_utils:interceptor"),
        )
        for header, expected in expected_hits:
            self.assertEqual(
                catalog.target_for_include(header),
                expected,
                msg=header,
            )

    def test_target_for_include_misses_and_invalid_types(self) -> None:
        for unknown in (
                "",
                "uv.h",
                "/goldfish/file/file.h",
                "GOLDFISH/file/file.h",
                "android/base/system.hpp",
                "android/goldfish/ini_file.h.bak",
                "测试_🚀_é.h",
        ):
            self.assertIsNone(catalog.target_for_include(unknown), msg=unknown)

        # File-exact `.h` entries must not shadow longer extensions (e.g. `.hpp`).
        self.assertEqual(
            catalog.target_for_include("goldfish/http/web_server.hpp"),
            "//emulator/libs/http:http_server",
        )
        self.assertEqual(
            catalog.target_for_include("goldfish/async/libuv_event_loop.hpp"),
            "//emulator/libs/async:async_api",
        )

        for bad_input in (None, 42, b"goldfish/file/file.h", ["x.h"]):
            with self.assertRaises(TypeError) as ctx:
                catalog.target_for_include(bad_input)  # type: ignore[arg-type]
            self.assertIn("include_path", str(ctx.exception))
            self.assertIn(type(bad_input).__name__, str(ctx.exception))


class ReusableLibsCatalogEntriesTest(unittest.TestCase):
    """Tests `build_catalog_entry` and `REUSABLE_LIBS_CATALOG` integrity."""

    def test_build_catalog_entry_success_and_unknown_header_error(self) -> None:
        entry = catalog.build_catalog_entry(
            name="demo",
            header="goldfish/file/file.h",
            namespace="android::base::file",
            keywords="file io",
            summary="Helper summary.",
        )
        self.assertEqual(
            entry,
            {
                "name": "demo",
                "bazel_target": "//emulator/libs/file",
                "header": "goldfish/file/file.h",
                "namespace": "android::base::file",
                "keywords": "file io",
                "summary": "Helper summary.",
            },
        )

        with self.assertRaises(ValueError) as ctx:
            catalog.build_catalog_entry(
                name="bad_lib",
                header="unknown/测试_🚀_é.h",
                namespace="demo::Bad",
                keywords="bad",
                summary="Unmapped header.",
            )
        msg = str(ctx.exception)
        self.assertIn("bad_lib", msg)
        self.assertIn("unknown/测试_🚀_é.h", msg)
        self.assertIn("GOLDFISH_HEADER_TO_TARGET", msg)

    def test_catalog_entries_unique_complete_and_json_roundtrip(self) -> None:
        self.assertIsInstance(catalog.REUSABLE_LIBS_CATALOG, list)
        self.assertGreaterEqual(len(catalog.REUSABLE_LIBS_CATALOG), 14)
        names: set[str] = set()
        for entry in catalog.REUSABLE_LIBS_CATALOG:
            self.assertEqual(set(entry.keys()), _REQUIRED_KEYS)
            for key, value in entry.items():
                self.assertIsInstance(value, str, msg=f"{entry['name']}.{key}")
                self.assertTrue(value.strip(), msg=f"{entry['name']}.{key}")
            self.assertNotIn(entry["name"], names)
            names.add(entry["name"])
            self.assertEqual(
                entry["bazel_target"],
                catalog.target_for_include(entry["header"]),
                msg=entry["name"],
            )
            self.assertNotIn(entry["bazel_target"], _DISALLOWED_PACKAGE_LABELS)

        roundtrip = json.loads(
            json.dumps(catalog.REUSABLE_LIBS_CATALOG, ensure_ascii=False))
        self.assertEqual(roundtrip, catalog.REUSABLE_LIBS_CATALOG)


if __name__ == "__main__":
    unittest.main()
