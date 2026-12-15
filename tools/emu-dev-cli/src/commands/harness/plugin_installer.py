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
"""Deprecated compatibility facade re-exporting `install.plugin_bundle_installer`.

Kept temporarily so `commands.harness` callers, untouched P1 tests, and
pre-CL-4a-1 by-path updaters keep working.
TODO(corakwue): migrate remaining importers and retire into
`architecture_policies.RETIRED_PATHS` in the lane-G cleanup CL (`CL 7c-1`).
"""

from __future__ import annotations

from pathlib import Path
import sys
import types


def _load_sibling_installer() -> types.ModuleType:
    """Imports `install.plugin_bundle_installer`, preferring this tree."""
    sibling_dir = (Path(__file__).resolve().parents[2] / "install").resolve()
    sibling_str = str(sibling_dir)
    has_sibling = sibling_dir.is_dir()
    full_name = "install.plugin_bundle_installer"
    install_absent = "install" not in sys.modules
    install_pkg = sys.modules.get("install")
    pkg_path = getattr(install_pkg, "__path__", None)
    inserted = False
    if has_sibling:
        cached = sys.modules.get(full_name)
        if cached is None and full_name not in sys.modules and install_pkg is not None:
            cached = getattr(install_pkg, "plugin_bundle_installer", None)
        cached_file = getattr(cached, "__file__", None) if cached else None
        if (isinstance(cached_file, str) and
                Path(cached_file).resolve().parent != sibling_dir):
            if sys.modules.get(full_name) is not None:
                sys.modules.pop(full_name, None)
            if install_pkg is not None and hasattr(install_pkg,
                                                   "plugin_bundle_installer"):
                delattr(install_pkg, "plugin_bundle_installer")
        if pkg_path is not None and (not pkg_path or
                                     pkg_path[0] != sibling_str):
            pkg_path.insert(0, sibling_str)
            inserted = True
    try:
        from install import plugin_bundle_installer as mod
    except ImportError:
        blocked = full_name in sys.modules and sys.modules[full_name] is None
        if has_sibling and install_absent and not blocked:
            for key in ("install", full_name):
                if sys.modules.get(key) is not None:
                    sys.modules.pop(key, None)
            return _import_via_stub(sibling_str)
        raise
    finally:
        if inserted and pkg_path and sibling_str in pkg_path:
            pkg_path.remove(sibling_str)
    loaded_file = getattr(mod, "__file__", None)
    if (has_sibling and isinstance(loaded_file, str) and
            Path(loaded_file).resolve().parent != sibling_dir):
        if install_absent:
            for key in ("install", full_name):
                if sys.modules.get(key) is not None:
                    sys.modules.pop(key, None)
            return _import_via_stub(sibling_str)
        sys.modules.pop(full_name, None)
        if install_pkg is not None and hasattr(install_pkg,
                                               "plugin_bundle_installer"):
            delattr(install_pkg, "plugin_bundle_installer")
        raise ModuleNotFoundError(
            f"Sibling {full_name!r} missing from {sibling_dir}",
            name=full_name,
        )
    return mod


def _import_via_stub(sibling_str: str) -> types.ModuleType:
    """Loads `install.plugin_bundle_installer` via a transient package stub."""
    stub_pkg = types.ModuleType("install")
    stub_pkg.__path__ = [sibling_str]
    sys.modules["install"] = stub_pkg
    try:
        from install import plugin_bundle_installer as mod
        return mod
    finally:
        for key in ("install", "install.plugin_bundle_installer"):
            if sys.modules.get(key) is not None:
                sys.modules.pop(key, None)


_impl = _load_sibling_installer()

LOGGER = _impl.LOGGER
PLUGIN_DIR_NAME = _impl.PLUGIN_DIR_NAME
PLUGIN_EXECUTABLE_MODE = _impl.PLUGIN_EXECUTABLE_MODE
REQUIRED_PLUGIN_FILES = _impl.REQUIRED_PLUGIN_FILES
SIDECAR_LIBS_CATALOG_RELPATH = _impl.SIDECAR_LIBS_CATALOG_RELPATH
SIDECAR_WEB_SECURITY_RELPATH = _impl.SIDECAR_WEB_SECURITY_RELPATH
get_default_plugin_dest_dir = _impl.get_default_plugin_dest_dir
get_harness_plugin_status = _impl.get_harness_plugin_status
install_harness_plugin = _impl.install_harness_plugin
resolve_bundled_plugin_source_dir = _impl.resolve_bundled_plugin_source_dir
resolve_emu_dev_cli_command = _impl.resolve_emu_dev_cli_command
uninstall_harness_plugin = _impl.uninstall_harness_plugin

__all__: tuple[str, ...] = (
    "LOGGER",
    "PLUGIN_DIR_NAME",
    "PLUGIN_EXECUTABLE_MODE",
    "REQUIRED_PLUGIN_FILES",
    "SIDECAR_LIBS_CATALOG_RELPATH",
    "SIDECAR_WEB_SECURITY_RELPATH",
    "get_default_plugin_dest_dir",
    "get_harness_plugin_status",
    "install_harness_plugin",
    "resolve_bundled_plugin_source_dir",
    "resolve_emu_dev_cli_command",
    "uninstall_harness_plugin",
)
