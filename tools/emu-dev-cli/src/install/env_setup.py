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
"""Install path, release/source/launcher resolution, skill setup, and PATH guidance."""

from __future__ import annotations

from collections.abc import Callable
import logging
import os
from pathlib import Path
import platform
import sys

from lib.workspace import WorkspacePathResolver

try:
    from lib.workspace import EMU_DEV_CLI_REPO_RELPATH, get_default_release_dir
except ImportError:
    EMU_DEV_CLI_REPO_RELPATH = ("hardware", "google", "aemu", "tools", "emu-dev-cli")

    def get_default_release_dir(
        is_windows: bool | None = None,
        *,
        home_dir: str | Path | None = None,
    ) -> Path:
        """Transitional fallback (added Nov 2026) for pre-refactor `lib.workspace`.

        Keep identical to `lib.workspace.get_default_release_dir`. Retire after
        2027-05 (6 months post-rollout) once pre-refactor installs age out.
        """
        win = sys.platform.startswith("win") if is_windows is None else is_windows
        base_home = Path(home_dir) if home_dir is not None else Path.home()
        if win:
            local_appdata = os.environ.get("LOCALAPPDATA") or str(
                base_home / "AppData" / "Local"
            )
            return Path(local_appdata) / "Google" / "EmuDevCLI"
        return base_home / ".android" / "emu-dev-cli"

logger = logging.getLogger(__name__)

_FS_OPS: dict[str, Callable[..., object]] = {}


def configure_user_fs_ops(
    *,
    resolve_session_user_fs: Callable[..., tuple[object, object]],
    resolve_target_user_identity: Callable[[], object],
    ensure_managed_dir: Callable[..., object],
    collect_skill_candidates: Callable[..., list[str]],
    read_first_skill_content: Callable[..., str | None],
    safe_write_text: Callable[..., object],
) -> None:
    """Binds `installer_fs_ops` / `user_home_fs` hooks without importing `install.*`."""
    _FS_OPS.update(
        {
            "resolve_session_user_fs": resolve_session_user_fs,
            "resolve_target_user_identity": resolve_target_user_identity,
            "ensure_managed_dir": ensure_managed_dir,
            "collect_skill_candidates": collect_skill_candidates,
            "read_first_skill_content": read_first_skill_content,
            "safe_write_text": safe_write_text,
        }
    )


def _resolve_identity(target_identity: object = None) -> object:
    if target_identity is not None:
        return target_identity
    resolver = _FS_OPS.get("resolve_target_user_identity")
    return resolver() if resolver is not None else None


def _resolve_session(
    target_identity: object = None,
    user_fs: object = None,
) -> tuple[object, object]:
    resolver = _FS_OPS.get("resolve_session_user_fs")
    if resolver is not None:
        return resolver(target_identity, user_fs)  # type: ignore[return-value]
    ident = target_identity
    if ident is None and user_fs is not None:
        ident = getattr(user_fs, "identity", None)
    return ident, user_fs


def _home_from_identity(ident: object) -> Path | None:
    home = getattr(ident, "home_dir", None)
    return Path(home) if home is not None else None


def _ensure_dir(path: str | Path, user_fs: object = None) -> None:
    ensure_fn = _FS_OPS.get("ensure_managed_dir")
    if ensure_fn is not None:
        ensure_fn(path, user_fs)
        return
    os.makedirs(path, exist_ok=True)


def detect_default_install_path(
    target_identity: object = None,
    user_fs: object = None,
) -> str:
    """Returns the platform default installation path for `emu-dev-cli`."""
    ident, ufs = _resolve_session(target_identity, user_fs)
    home_dir = _home_from_identity(ident)
    system = platform.system().lower()
    if system == "windows":
        emu_dev_dir = get_default_release_dir(is_windows=True, home_dir=home_dir)
        _ensure_dir(emu_dev_dir, ufs)
        return str(emu_dev_dir / "emu-dev-cli.exe")
    base_home = str(home_dir) if home_dir is not None else os.path.expanduser("~")
    try:
        android_bin = os.path.join(base_home, ".android", "bin")
        _ensure_dir(android_bin, ufs)
        return os.path.join(android_bin, "emu-dev-cli")
    except OSError as exc:
        logger.debug("Falling back from ~/.android/bin install path: %s", exc)
        fallback = get_fallback_install_path(target_identity=ident)
        _ensure_dir(os.path.dirname(fallback), ufs)
        return fallback


def get_fallback_install_path(target_identity: object = None) -> str:
    """Returns the user-writable fallback installation path."""
    ident = _resolve_identity(target_identity)
    home_dir = _home_from_identity(ident)
    base_home = str(home_dir) if home_dir is not None else os.path.expanduser("~")
    system = platform.system().lower()
    if system == "windows":
        return os.path.join(base_home, "bin", "emu-dev-cli.exe")
    return os.path.join(base_home, ".local", "bin", "emu-dev-cli")


def _candidate_skill_paths(
    source_dir: str | None,
    *,
    home_dir: Path | None = None,
) -> list[str]:
    base_home = str(home_dir) if home_dir is not None else os.path.expanduser("~")
    repo_skill_rel = "/".join((*EMU_DEV_CLI_REPO_RELPATH, "skills", "SKILL.md"))
    ws_skill = WorkspacePathResolver(
        "emu-main-next", home_dir=home_dir
    ).find_file(repo_skill_rel)
    collector = _FS_OPS.get("collect_skill_candidates")
    candidates: list[str] = (
        collector(source_dir, __file__, base_home, ws_skill)  # type: ignore[assignment]
        if collector is not None
        else []
    )
    release_dir = str(
        get_default_release_dir(
            is_windows=platform.system().lower() == "windows", home_dir=home_dir
        )
    )
    posix_release_dir = str(
        get_default_release_dir(is_windows=False, home_dir=home_dir)
    )
    extra = [
        os.path.join(release_dir, "skills", "SKILL.md"),
        os.path.join(release_dir, "lib", "skills", "SKILL.md"),
        os.path.join(posix_release_dir, "skills", "SKILL.md"),
        os.path.join(posix_release_dir, "lib", "skills", "SKILL.md"),
    ]
    if collector is None:
        if source_dir:
            candidates.append(
                os.path.join(source_dir, *EMU_DEV_CLI_REPO_RELPATH, "skills", "SKILL.md")
            )
            candidates.append(os.path.join(source_dir, "skills", "SKILL.md"))
        pkg_parent = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        candidates.extend(
            [
                os.path.join(os.path.dirname(pkg_parent), "skills", "SKILL.md"),
                os.path.join(pkg_parent, "skills", "SKILL.md"),
            ]
        )
        candidates.extend(extra)
        if ws_skill:
            candidates.append(str(ws_skill))
    else:
        insert_at = len(candidates) - (1 if ws_skill else 0)
        candidates[insert_at:insert_at] = extra
    return list(dict.fromkeys(candidates))


def _read_skill_text(candidates: list[str], user_fs: object = None) -> str | None:
    reader = _FS_OPS.get("read_first_skill_content")
    if reader is not None:
        return reader(candidates, user_fs=user_fs)  # type: ignore[return-value]
    for cand in candidates:
        if not cand or not os.path.exists(cand):
            continue
        try:
            with open(cand, "r", encoding="utf-8") as fh:
                return fh.read()
        except OSError as exc:
            logger.debug("Could not read skill from %s: %s", cand, exc)
    return None


def install_skill(
    source_dir: str | None = None,
    *,
    target_identity: object = None,
    user_fs: object = None,
) -> list[str]:
    """Installs `skills/SKILL.md` into the user's Gemini skill directories."""
    ident, ufs = _resolve_session(target_identity, user_fs)
    home_dir = _home_from_identity(ident)
    base_home = str(home_dir) if home_dir is not None else os.path.expanduser("~")
    target_dirs = [
        os.path.join(base_home, ".gemini", "config", "skills", "emu_dev_cli"),
        os.path.join(base_home, ".gemini", "skills", "emu_dev_cli"),
    ]
    candidates = _candidate_skill_paths(source_dir, home_dir=home_dir)
    content_to_write = _read_skill_text(candidates, user_fs=ufs)
    if not content_to_write:
        searched = ", ".join(c for c in candidates if c)
        logger.warning(
            "Could not locate skills/SKILL.md to install (searched: %s). "
            "Configure the workspace path with "
            "'emu-dev-cli source-directory set emu-main-next <path>'.",
            searched,
        )
        return []

    writer = _FS_OPS.get("safe_write_text")
    installed_files: list[str] = []
    for target_dir in target_dirs:
        try:
            skill_file = os.path.join(target_dir, "SKILL.md")
            if writer is not None:
                writer(skill_file, content_to_write, ufs)
            else:
                os.makedirs(target_dir, exist_ok=True)
                with open(skill_file, "w", encoding="utf-8") as fh:
                    fh.write(content_to_write)
            installed_files.append(skill_file)
        except OSError as exc:
            logger.warning("Could not install skill to %s: %s", target_dir, exc)
    return installed_files


def print_path_instructions(installed_bin_path: str) -> None:
    """Prints shell PATH setup instructions when `installed_bin_path` is not on PATH."""
    installed_dir = os.path.dirname(str(installed_bin_path))
    path_dirs = [
        os.path.normpath(p) for p in os.environ.get("PATH", "").split(os.pathsep) if p
    ]
    if os.path.normpath(installed_dir) in path_dirs:
        print(f"  ✓ Directory {installed_dir} is already in your PATH.")
        return

    system = platform.system().lower()
    print("-" * 50)
    print(
        "⚠️  To use 'emu-dev-cli' from any terminal, add its directory to your PATH:"
    )
    if system == "windows":
        print("\n  In PowerShell, run:")
        print(
            '    [Environment]::SetEnvironmentVariable('
            f'"Path", $env:Path + ";{installed_dir}", "User")'
        )
        print("\n  Or in Command Prompt (cmd), run:")
        print(f'    setx PATH "%PATH%;{installed_dir}"')
    else:
        user_shell = os.environ.get("SHELL", "")
        shell_rc = "~/.zshrc" if "zsh" in user_shell else "~/.bashrc"
        print("\n  Run the following command in your terminal:")
        print(
            f"    echo 'export PATH=\"{installed_dir}:$PATH\"' >> {shell_rc} && "
            f"source {shell_rc}"
        )
    print("-" * 50)


def default_user_release_dir(target_identity: object = None) -> Path:
    """Returns the canonical platform user release package root directory."""
    ident = _resolve_identity(target_identity)
    home_dir = _home_from_identity(ident)
    return get_default_release_dir(
        is_windows=platform.system().lower() == "windows",
        home_dir=home_dir,
    )


def get_release_package_directory(
    dest_path: str | Path | None = None,
    target_identity: object = None,
) -> str:
    """Returns the dedicated user release package root directory.

    Retains `dest_path` for callers (`__main__.py`, `commands/update_cmd.py`,
    `commands/gerrit/sidecar_updater.py`, `commands/mcp/cmd.py`).
    """
    del dest_path
    return str(default_user_release_dir(target_identity=target_identity))


def resolve_source_directory(source_dir: str | None = None) -> str:
    """Resolves the `emu-dev-cli/src` directory containing `__main__.py`."""
    if source_dir:
        for cand in (
            os.path.join(source_dir, *EMU_DEV_CLI_REPO_RELPATH, "src"),
            os.path.join(source_dir, "tools", "emu-dev-cli", "src"),
            os.path.join(source_dir, "src"),
            source_dir,
        ):
            if os.path.isfile(os.path.join(cand, "__main__.py")):
                return cand
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def resolve_launcher_binary() -> str:
    """Normalizes `.runfiles` / `emu-dev-cli-backend` paths to the compiled C++ launcher."""
    built_bin = os.path.normpath(
        os.environ.get("EMU_DEV_CLI_LAUNCHER_EXE") or sys.argv[0]
    )
    if ".runfiles" in built_bin:
        built_bin = built_bin.split(".runfiles", 1)[0]
    if "emu-dev-cli-backend" in built_bin:
        candidate_cc_bin = built_bin.replace("emu-dev-cli-backend", "emu-dev-cli")
        if os.path.exists(candidate_cc_bin):
            built_bin = candidate_cc_bin
    return built_bin


__all__ = [
    "configure_user_fs_ops",
    "default_user_release_dir",
    "detect_default_install_path",
    "get_fallback_install_path",
    "get_release_package_directory",
    "install_skill",
    "print_path_instructions",
    "resolve_launcher_binary",
    "resolve_source_directory",
]
