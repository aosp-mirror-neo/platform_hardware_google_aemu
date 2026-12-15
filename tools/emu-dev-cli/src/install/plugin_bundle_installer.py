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
"""Installer and status inspector for the `aemu-harness` Jetski plugin."""

from __future__ import annotations

from collections.abc import Callable
import logging
import os
from pathlib import Path
import sys
import types
from typing import Any

from lib.goldfish_libs_catalog import REUSABLE_LIBS_CATALOG
from lib.source_config import get_all_source_directories, get_source_directory

LOGGER = logging.getLogger(__name__)
PLUGIN_DIR_NAME: str = "aemu-harness"
PLUGIN_EXECUTABLE_MODE: int = 0o755
SIDECAR_LIBS_CATALOG_RELPATH: str = "sidecars/aemu_harness_ui/libs_catalog.json"
SIDECAR_WEB_SECURITY_RELPATH: str = "sidecars/aemu_harness_ui/web_security.py"
_SIBLING_DIR: Path = Path(__file__).resolve().parent
_WEB_SECURITY_SRC: Path = Path(__file__).resolve().parents[1] / "core" / "web" / "security.py"
REQUIRED_PLUGIN_FILES: tuple[str, ...] = (
    "plugin.json",
    "hooks.json",
    "mcp_config.json",
    "rules/AGENTS.md",
    "rules/goldfish-library-reuse.md",
    "rules/error-messages-and-statusor.md",
    "rules/flake-and-sanitizer-debugging.md",
    "agents/aemu-harness-orchestrator.md",
    "agents/aemu-code-reviewer.md",
    "agents/aemu-flake-hunter.md",
    "sidecars/aemu_harness_ui/sidecar.json",
    "sidecars/aemu_harness_ui/server.py",
    "sidecars/aemu_harness_ui/index.html",
    SIDECAR_WEB_SECURITY_RELPATH,
    "sidecars/aemu_gerrit_ui/sidecar.json",
    "sidecars/aemu_gerrit_ui/server.py",
)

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


def _resolve_target_home_dir(home_dir: Path | str | None = None) -> Path:
    """Resolves the target home directory, guarding `sudo` via `SUDO_UID`."""
    if home_dir is not None:
        return Path(home_dir)
    if (sys.platform != "win32" and hasattr(os, "geteuid") and
            os.geteuid() == 0 and
            ("SUDO_UID" in os.environ or "SUDO_USER" in os.environ)):
        return _load_user_home_fs().resolve_target_user_identity().home_dir
    return Path.home()


def get_default_plugin_dest_dir(
    home_dir: Path | str | None = None,
    scope: str = "global",
    workspace_dir: Path | str | None = None,
) -> Path:
    """Returns global (`~/.gemini/config/plugins/...`) or workspace dir."""
    if (scope or "global").strip().lower() == "workspace":
        ws_root = Path(workspace_dir) if workspace_dir else Path.cwd()
        return ws_root / ".agent" / "plugins" / PLUGIN_DIR_NAME
    base_home = _resolve_target_home_dir(home_dir)
    return base_home / ".gemini" / "config" / "plugins" / PLUGIN_DIR_NAME


def resolve_bundled_plugin_source_dir(
    explicit_source_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
) -> Path | None:
    """Locates the bundled `harness/plugin` directory."""
    return _load_installer_config().find_bundled_plugin_source_dir(
        explicit_source_dir,
        module_file=Path(__file__).resolve(),
        home_dir=_resolve_target_home_dir(home_dir),
        cwd_fn=Path.cwd,
        get_source_dir_fn=get_source_directory,
        get_all_source_dirs_fn=get_all_source_directories,
    )


def resolve_emu_dev_cli_command(home_dir: Path | str | None = None) -> str:
    """Resolves the best executable command for invoking `emu-dev-cli`."""
    return _load_installer_config().resolve_emu_dev_cli_command_for_home(
        _resolve_target_home_dir(home_dir),
        module_file=Path(__file__).resolve(),
    )


def _is_plugin_bundle_module(module_name: str) -> bool:
    """Returns True iff `module_name` is a lazy sibling bundle module."""
    if module_name == "install.plugin_bundle_installer":
        return False
    return (module_name in (
        "install.plugin_bundle",
        "install.plugin_installer_config",
        "install.pstack_skills_preference",
    ) or module_name.startswith(
        ("install.plugin_bundle_", "install.user_home_")))


def _drop_cached_module(full_name: str, install_pkg: Any) -> None:
    """Removes a cached `install.*` module from `sys.modules` and `install_pkg`."""
    if sys.modules.get(full_name) is not None:
        sys.modules.pop(full_name, None)
    sub = full_name.removeprefix("install.")
    if install_pkg is not None and hasattr(install_pkg, sub):
        delattr(install_pkg, sub)


def _clear_bundle_modules(
    keep: set[str] | frozenset[str] = frozenset(),
    install_pkg: Any = None,
) -> None:
    """Pops sibling bundle entries absent from `keep` (preserving `None`)."""
    for name in [n for n in list(sys.modules)
                 if _is_plugin_bundle_module(n) and n not in keep and sys.modules.get(n) is not None]:
        _drop_cached_module(name, install_pkg)
    if install_pkg is None and sys.modules.get("install") is not None:
        sys.modules.pop("install", None)


def _evict_mismatched_bundle_modules(sibling_dir: Path, install_pkg: Any) -> list[str]:
    """Evicts cached `install.*` bundle modules belonging to other trees."""
    sibling_resolved = sibling_dir.resolve()
    evicted: list[str] = []
    candidates = {n for n in sys.modules if _is_plugin_bundle_module(n)}
    if install_pkg is not None:
        candidates.update(
            f"install.{a}" for a in vars(install_pkg) if _is_plugin_bundle_module(f"install.{a}")
        )
    for full_name in sorted(candidates):
        cached = sys.modules.get(full_name)
        if full_name in sys.modules and cached is None:
            continue
        if cached is None and install_pkg is not None:
            cached = getattr(install_pkg, full_name.removeprefix("install."), None)
        cached_file = getattr(cached, "__file__", None) if cached else None
        if isinstance(cached_file, str) and Path(cached_file).resolve().parent != sibling_resolved:
            _drop_cached_module(full_name, install_pkg)
            evicted.append(full_name)
    return evicted


def _import_sibling_via_stub(
    sibling_dir: Path, sibling_str: str, importer: Callable[[], types.ModuleType],
) -> types.ModuleType:
    """Imports a sibling `install.*` module without mutating `sys.path`."""
    _evict_mismatched_bundle_modules(sibling_dir, None)
    pre_existing = {n for n in sys.modules if _is_plugin_bundle_module(n)}
    stub_pkg = types.ModuleType("install")
    stub_pkg.__path__ = [sibling_str]
    sys.modules["install"] = stub_pkg
    try:
        return importer()
    finally:
        _clear_bundle_modules(keep=pre_existing)


def _load_sibling_module(mod_name: str, importer: Callable[[], types.ModuleType]) -> types.ModuleType:
    """Lazily imports `install.<mod_name>`, preferring this tree's copy."""
    sibling_dir = _SIBLING_DIR.resolve()
    sibling_str = str(sibling_dir)
    has_sibling = sibling_dir.is_dir()
    install_absent = "install" not in sys.modules
    install_pkg = sys.modules.get("install")
    pkg_path = getattr(install_pkg, "__path__", None)
    inserted = False
    if has_sibling:
        _evict_mismatched_bundle_modules(sibling_dir, install_pkg)
        if pkg_path is not None and (not pkg_path or pkg_path[0] != sibling_str):
            pkg_path.insert(0, sibling_str)
            inserted = True
    before = {n for n in sys.modules if _is_plugin_bundle_module(n)}
    try:
        mod = importer()
    except ImportError:
        full_name = f"install.{mod_name}"
        blocked = full_name in sys.modules and sys.modules[full_name] is None
        if has_sibling and install_absent and not blocked:
            _clear_bundle_modules()
            return _import_sibling_via_stub(sibling_dir, sibling_str, importer)
        raise
    finally:
        if inserted and pkg_path and sibling_str in pkg_path:
            pkg_path.remove(sibling_str)
    if has_sibling:
        loaded_file = getattr(mod, "__file__", None)
        wrong = isinstance(loaded_file, str) and Path(loaded_file).resolve().parent != sibling_dir
        leaked = _evict_mismatched_bundle_modules(sibling_dir, install_pkg)
        if wrong or leaked:
            if install_absent:
                _clear_bundle_modules()
                return _import_sibling_via_stub(sibling_dir, sibling_str, importer)
            _clear_bundle_modules(keep=before, install_pkg=install_pkg)
            bad = f"install.{mod_name}" if wrong else leaked[0]
            raise ModuleNotFoundError(f"Sibling {bad!r} missing from {sibling_dir}", name=bad)
    return mod


def _load_plugin_bundle() -> types.ModuleType:
    """Lazily imports `install.plugin_bundle`, preferring this tree's copy."""
    def _do() -> types.ModuleType:
        from install import plugin_bundle
        return plugin_bundle
    return _load_sibling_module("plugin_bundle", _do)


def _load_installer_config() -> types.ModuleType:
    """Lazily imports `install.plugin_installer_config` from this tree."""
    def _do() -> types.ModuleType:
        from install import plugin_installer_config
        return plugin_installer_config
    return _load_sibling_module("plugin_installer_config", _do)


def _load_user_home_fs() -> types.ModuleType:
    """Lazily imports `install.user_home_fs` from this tree."""
    def _do() -> types.ModuleType:
        from install import user_home_fs
        return user_home_fs
    return _load_sibling_module("user_home_fs", _do)


def _load_pstack_skills_preference() -> types.ModuleType:
    """Lazily imports `install.pstack_skills_preference` from this tree."""
    def _do() -> types.ModuleType:
        from install import pstack_skills_preference
        return pstack_skills_preference
    return _load_sibling_module("pstack_skills_preference", _do)


def _default_fs_for_bundle(bundle: Any = None) -> Any:
    """Returns a `UserHomeFs`-backed `PluginBundleFs` adapter."""
    return _load_user_home_fs().default_plugin_bundle_fs(bundle)


def _make_fallback_install_report(
    dest_dir_str: str, resolved_cli: str, pstack_skills: str | None,
    error: str, extra_problem: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Builds a fallback install report matching the `plugin_bundle` schema."""
    req = "auto" if pstack_skills is None else str(pstack_skills)
    meta = dict.fromkeys(("effective_mode", "decision_origin", "sibling_target"))
    probs = [extra_problem] if extra_problem is not None else []
    return {
        "installed": False, "plugin_dir": dest_dir_str,
        "cli_command": resolved_cli, "installed_files": [], "error": error,
        "pstack_skills": {**meta, "requested_mode": req,
                          "sibling_kind": "unknown", "pruned": [],
                          "problems": probs},
    }


def _make_fallback_status(
    dest_dir_str: str, cli_cmd: str, refresh_reason: str, error: str,
) -> dict[str, Any]:
    """Builds a fallback status dict matching the `plugin_bundle` schema."""
    nulls = dict.fromkeys(("installed_version", "stamped_mode",
                           "sibling_target", "probed_mode", "expected_version"))
    prob = {"code": "status_exception", "path": dest_dir_str, "detail": error}
    return {
        **nulls, "installed": False, "plugin_dir": dest_dir_str,
        "present_files": [], "missing_files": list(REQUIRED_PLUGIN_FILES),
        "cli_command": cli_cmd, "stamp_kind": "unknown",
        "sibling_kind": "unknown", "refresh_due": "unknown",
        "refresh_reason": refresh_reason, "problems": [prob],
    }


def _log_bundle_problems(problems: Any) -> None:
    """Logs each structured `BundleProblem` at WARNING level off stdout."""
    for p in problems:
        LOGGER.warning("aemu-harness plugin problem [%s] %s: %s", p.code, p.path, p.detail)


def _prepare_bundle_call(
    dest_dir: Path,
    requested_mode: str | None,
    default_mode: str | None,
    cli_src_dir: Path | str | None,
    fs: Any,
    bundle: Any,
) -> tuple[Any, Any, list[Any], dict[str, Any]]:
    """Resolves FS adapter, persisted preference, and shared bundle kwargs."""
    use_fs = fs if fs is not None else _default_fs_for_bundle(bundle)
    pref_mod = _load_pstack_skills_preference()
    mode, pref_problems = pref_mod.resolve_effective_pstack_mode(
        dest_dir,
        requested_mode,
        home_dir=_resolve_target_home_dir(),
        fs=use_fs,
        default_mode=default_mode,
        problem_factory=getattr(bundle, "BundleProblem", None),
    )
    spec = bundle.PluginBundleSpec(
        required_plugin_files=REQUIRED_PLUGIN_FILES,
        sidecar_libs_catalog_relpath=SIDECAR_LIBS_CATALOG_RELPATH,
        sidecar_web_security_relpath=SIDECAR_WEB_SECURITY_RELPATH,
        reusable_libs_catalog=REUSABLE_LIBS_CATALOG,
        executable_mode=PLUGIN_EXECUTABLE_MODE,
    )
    cli_root = Path(cli_src_dir).resolve() if cli_src_dir else _SIBLING_DIR.parent
    common = {
        "dest_dir": dest_dir,
        "cli_root": cli_root,
        "spec": spec,
        "requested_mode": mode,
        "fs": use_fs,
    }
    return use_fs, pref_mod, pref_problems, common


def install_harness_plugin(
    target_dir: Path | str | None = None,
    source_plugin_dir: Path | str | None = None,
    cli_command: str | None = None,
    scope: str = "global",
    workspace_dir: Path | str | None = None,
    cli_src_dir: Path | str | None = None,
    pstack_skills: str | None = None,
    fs: Any = None,
) -> dict[str, Any]:
    """Installs the `aemu-harness` plugin into global or workspace dir."""
    dest_dir_str = str(target_dir) if target_dir else ""
    resolved_cli = cli_command or ""
    report: dict[str, Any] | None = None
    problems: list[Any] = []
    try:
        dest_dir = Path(target_dir) if target_dir else get_default_plugin_dest_dir(
            scope=scope, workspace_dir=workspace_dir)
        dest_dir_str = str(dest_dir)
        bundle = _load_plugin_bundle()
        resolved_cli = cli_command or resolve_emu_dev_cli_command()
        src_dir = resolve_bundled_plugin_source_dir(source_plugin_dir)
        if not src_dir or not src_dir.is_dir():
            err = "Could not locate bundled 'harness/plugin' directory."
            LOGGER.warning("aemu-harness plugin install refused: %s", err)
            return _make_fallback_install_report(dest_dir_str, resolved_cli, pstack_skills, err)
        use_fs, pref_mod, pref_problems, common = _prepare_bundle_call(
            dest_dir, pstack_skills, None, cli_src_dir, fs, bundle)
        res = bundle.execute_reconciled_install(
            src_dir=src_dir, resolved_cli=resolved_cli,
            fallback_web_security_src=_WEB_SECURITY_SRC, **common)
        report = res.report
        problems = pref_mod.merge_preference_problems(
            report["pstack_skills"], pref_problems, res.problems)
        if report["installed"]:
            _load_installer_config().enable_plugin_and_sidecar_in_config(
                dest_dir, use_fs, PLUGIN_DIR_NAME)
        _log_bundle_problems(problems)
        if not report["installed"] and "error" in report:
            LOGGER.warning("aemu-harness plugin install %s: %s", res.outcome, report["error"])
        return report
    except Exception as exc:
        _log_bundle_problems(problems)
        err = f"Plugin install failed: {type(exc).__name__}: {exc}"
        LOGGER.warning("aemu-harness plugin install failed: %s", err)
        extra = {"code": "install_exception", "path": dest_dir_str, "detail": err}
        if report is None:
            return _make_fallback_install_report(
                dest_dir_str, resolved_cli, pstack_skills, err, extra)
        report["installed"] = False
        report["error"] = err
        report["pstack_skills"]["problems"] = [p._asdict() for p in problems] + [extra]
        return report


def uninstall_harness_plugin(
    target_dir: Path | str | None = None,
    fs: Any = None,
) -> dict[str, Any]:
    """Removes the installed `aemu-harness` plugin directory or symlink."""
    dest_dir = Path(target_dir) if target_dir else get_default_plugin_dest_dir()
    use_fs = fs if fs is not None else _default_fs_for_bundle()
    return _load_installer_config().uninstall_plugin_entry(dest_dir, use_fs)


def get_harness_plugin_status(
    target_dir: Path | str | None = None,
    source_plugin_dir: Path | str | None = None,
    cli_src_dir: Path | str | None = None,
    fs: Any = None,
) -> dict[str, Any]:
    """Inspects `aemu-harness` install state, stamp mode, and refresh status."""
    dest_dir_str = str(target_dir) if target_dir else ""
    cli_cmd = ""
    loading_bundle = False
    try:
        dest_dir = Path(target_dir) if target_dir else get_default_plugin_dest_dir()
        dest_dir_str = str(dest_dir)
        loading_bundle = True
        bundle = _load_plugin_bundle()
        loading_bundle = False
        cli_cmd = resolve_emu_dev_cli_command()
        _, pref_mod, pref_problems, common = _prepare_bundle_call(
            dest_dir, None, "auto", cli_src_dir, fs, bundle)
        src_dir = resolve_bundled_plugin_source_dir(source_plugin_dir)
        valid_src = src_dir if src_dir and src_dir.is_dir() else None
        res = bundle.inspect_installed_plugin_status(
            src_dir=valid_src, cli_command=cli_cmd, **common)
        problems = pref_mod.merge_preference_problems(
            res.status, pref_problems, res.problems)
        _log_bundle_problems(problems)
        if res.error is not None:
            LOGGER.warning("aemu-harness plugin status failed: %s", res.error)
        return res.status
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        LOGGER.warning("aemu-harness plugin status failed: %s", err)
        reason = "plugin_bundle_unavailable" if loading_bundle else "status_exception"
        return _make_fallback_status(dest_dir_str, cli_cmd, reason, err)
