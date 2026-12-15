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
"""Shared fixtures, write guard, and snapshot oracle for plugin_bundle tests."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
import contextlib
from dataclasses import dataclass, replace
import functools
import io
import json
import logging
import os
from pathlib import Path
import stat
import tempfile
from typing import Any, Literal

REQUIRED_PLUGIN_FIXTURE_FILES: Mapping[str, str] = {
    "hooks.json":
        json.dumps(
            {
                "aemu-harness": {
                    "enabled":
                        True,
                    "PreToolUse": [{
                        "matcher":
                            "*",
                        "hooks": [{
                            "type": "command",
                            "command": ("__EMU_DEV_CLI_BIN__ "
                                        "harness hook --event pre-tool"),
                            "timeout": 15,
                        }],
                    }],
                }
            },
            indent=2,
        ) + "\n",
    "mcp_config.json":
        json.dumps(
            {
                "mcpServers": {
                    "aemu-harness-mcp": {
                        "command": "__EMU_DEV_CLI_BIN__",
                        "args": ["harness", "mcp-server"],
                    }
                }
            },
            indent=2,
        ) + "\n",
    "rules/AGENTS.md":
        "# Harness Rules\n",
    "rules/goldfish-library-reuse.md":
        "# Reuse\n",
    "rules/error-messages-and-statusor.md":
        "# StatusOr\n",
    "rules/flake-and-sanitizer-debugging.md":
        "# Flakes\n",
    "agents/aemu-harness-orchestrator.md":
        "# Orchestrator\n",
    "agents/aemu-code-reviewer.md":
        "# Reviewer\n",
    "agents/aemu-flake-hunter.md":
        "# Flake Hunter\n",
    "sidecars/aemu_harness_ui/sidecar.json":
        '{"id": "aemu_harness_ui"}\n',
    "sidecars/aemu_harness_ui/server.py":
        '#!/usr/bin/env python3\nSRC = "__EMU_DEV_CLI_SRC_DIR__"\n',
    "sidecars/aemu_harness_ui/index.html":
        "<!DOCTYPE html><html></html>\n",
    "sidecars/aemu_harness_ui/libs_catalog.json":
        "[]\n",
    "sidecars/aemu_gerrit_ui/sidecar.json":
        '{"id": "aemu_gerrit_ui"}\n',
    "sidecars/aemu_gerrit_ui/server.py":
        '#!/usr/bin/env python3\nSRC = "__EMU_DEV_CLI_SRC_DIR__"\n',
    "assets/logo.svg":
        "<svg></svg>\n",
}


class _ListLogHandler(logging.Handler):
    """Captures log records without mutating global logging configuration."""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@contextlib.contextmanager
def capture_warnings_and_stdout(
) -> Iterator[tuple[list[logging.LogRecord], io.StringIO]]:
    """Captures plugin installer WARNING records alongside redirected stdout."""
    handler = _ListLogHandler()
    logger_names = (
        "install.plugin_bundle_installer",
        "commands.harness.plugin_installer",
        "_emu_dev_cli_fresh_plugin_installer",
    )
    saved: list[tuple[logging.Logger, int, bool]] = []
    for name in logger_names:
        logger = logging.getLogger(name)
        saved.append((logger, logger.level, logger.propagate))
        logger.addHandler(handler)
        logger.setLevel(logging.WARNING)
        logger.propagate = False
    stdout_buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(stdout_buf):
            yield handler.records, stdout_buf
    finally:
        for logger, old_level, old_propagate in saved:
            logger.removeHandler(handler)
            logger.setLevel(old_level)
            logger.propagate = old_propagate


@dataclass(frozen=True)
class TreeEntrySnapshot:
    """Immutable snapshot of a single path without dereferencing symlinks."""

    kind: Literal["missing", "dir", "file", "symlink", "other"]
    content: bytes | None = None
    link_target: str | None = None
    mode: int | None = None


@dataclass(frozen=True)
class FakeStatResult:
    """Minimal stat-like object for testing reparse points and exotic modes."""

    st_mode: int
    st_file_attributes: int = 0
    st_reparse_tag: int = 0


@functools.lru_cache(maxsize=1)
def can_create_symlinks() -> bool:
    """Returns True if the current environment supports creating symlinks."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        target = root / "target.txt"
        target.write_text("ok", encoding="utf-8")
        link = root / "link.txt"
        try:
            os.symlink(target, link)
            return os.path.islink(link)
        except OSError:
            return False


def snapshot_tree(root: Path) -> dict[str, TreeEntrySnapshot]:
    """Captures a non-link-following byte-identity snapshot of `root`."""
    result: dict[str, TreeEntrySnapshot] = {}

    def _walk(path: Path, rel: str) -> None:
        try:
            st = os.lstat(path)
        except (FileNotFoundError, NotADirectoryError):
            result[rel] = TreeEntrySnapshot(kind="missing")
            return

        mode = stat.S_IMODE(st.st_mode)
        if stat.S_ISLNK(st.st_mode):
            result[rel] = TreeEntrySnapshot(
                kind="symlink",
                link_target=os.readlink(path),
                mode=mode,
            )
            return
        if stat.S_ISDIR(st.st_mode):
            result[rel] = TreeEntrySnapshot(kind="dir", mode=mode)
            for name in sorted(os.listdir(path)):
                child_rel = f"{rel}/{name}" if rel else name
                _walk(path / name, child_rel)
            return
        if stat.S_ISREG(st.st_mode):
            result[rel] = TreeEntrySnapshot(
                kind="file",
                content=path.read_bytes(),
                mode=mode,
            )
            return
        result[rel] = TreeEntrySnapshot(kind="other", mode=mode)

    _walk(Path(root), "")
    return result


def diff_snapshots(
    before: Mapping[str, TreeEntrySnapshot],
    after: Mapping[str, TreeEntrySnapshot],
) -> list[str]:
    """Returns human-readable differences between two tree snapshots."""
    diffs: list[str] = []
    all_keys = sorted(set(before.keys()) | set(after.keys()))
    for key in all_keys:
        if key not in before:
            diffs.append(f"+ {key}: {after[key].kind}")
        elif key not in after:
            diffs.append(f"- {key}: {before[key].kind}")
        elif before[key] != after[key]:
            diffs.append(f"~ {key}: {before[key]!r} != {after[key]!r}")
    return diffs


def _write_file_content(path: Path, content: str | bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")


def build_plugin_source_tree(
    root: Path,
    *,
    plugin_json: Mapping[str, Any] | str | None = None,
    include_plugin_json: bool = True,
    upstream_manifest: Mapping[str, Any] | str | None = None,
    first_party_manifest: Mapping[str, Any] | str | None = None,
    skill_files: Mapping[str, Mapping[str, str | bytes]] | None = None,
    third_party_files: Mapping[str, str | bytes] | None = None,
    extra_files: Mapping[str, str | bytes] | None = None,
    include_required_files: bool = True,
) -> Path:
    """Builds a synthetic plugin source directory under `root`."""
    root.mkdir(parents=True, exist_ok=True)
    if include_required_files:
        for rel, content in REQUIRED_PLUGIN_FIXTURE_FILES.items():
            _write_file_content(root / rel, content)

    if include_plugin_json:
        if isinstance(plugin_json, str):
            _write_file_content(root / "plugin.json", plugin_json)
        else:
            payload = (dict(plugin_json) if plugin_json is not None else {
                "name": "aemu-harness",
                "version": "0.1.1",
                "description": "Fixture harness plugin",
                "author": {
                    "name": "Test Team"
                },
                "logo": "assets/logo.svg",
            })
            _write_file_content(
                root / "plugin.json",
                json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
            )

    if upstream_manifest is not None:
        upstream_text = (
            upstream_manifest if isinstance(upstream_manifest, str) else
            json.dumps(upstream_manifest, indent=2, ensure_ascii=False) + "\n")
        _write_file_content(
            root / "third_party" / "pstack" / "UPSTREAM.json",
            upstream_text,
        )

    if first_party_manifest is not None:
        fp_text = (
            first_party_manifest if isinstance(first_party_manifest, str) else
            json.dumps(first_party_manifest, indent=2, ensure_ascii=False) +
            "\n")
        _write_file_content(
            root / "skills" / "first_party_shared_manifest.json",
            fp_text,
        )

    if skill_files:
        for skill_name, files in skill_files.items():
            for rel_name, body in files.items():
                _write_file_content(
                    root / "skills" / skill_name / rel_name,
                    body,
                )

    if third_party_files:
        for rel_name, body in third_party_files.items():
            _write_file_content(root / "third_party" / rel_name, body)

    if extra_files:
        for rel_name, body in extra_files.items():
            _write_file_content(root / rel_name, body)

    return root


def build_standard_reconciliation_fixture(
    root: Path,
    *,
    retired_upstream: Sequence[str] = (),
    retired_first_party: Sequence[str] = (),
    include_unlisted: bool = True,
) -> Path:
    """Builds standard fixture with alpha, beta, native, unlisted, decoys."""
    upstream_doc: dict[str, Any] = {
        "schema_version":
            1,
        "skills": [{
            "upstream_kebab_dir": "alpha",
            "bundled_snake_dir": "alpha",
            "frontmatter_kebab_name": "alpha",
            "provenance_mode": "upstream_verbatim",
        }],
    }
    if retired_upstream:
        upstream_doc["retired_skill_dirs"] = list(retired_upstream)

    fp_doc: dict[str, Any] = {
        "schema_version": 1,
        "skills": [{
            "bundled_snake_dir": "beta",
            "frontmatter_kebab_name": "beta",
            "provenance_mode": "aemu_first_party_shared",
        }],
        "native_skill_dirs": ["native"],
    }
    if retired_first_party:
        fp_doc["retired_skill_dirs"] = list(retired_first_party)

    skill_files: dict[str, dict[str, str]] = {
        "alpha": {
            "SKILL.md": "---\nname: alpha\n---\nAlpha skill\n",
            "references/guide.md": "# Alpha ref\n",
        },
        "beta": {
            "SKILL.md": "---\nname: beta\n---\nBeta skill\n",
            "playbooks/run.md": "# Beta playbook\n",
        },
        "native": {
            "SKILL.md": "---\nname: native\n---\nNative skill\n",
            "alpha/nested.md": "# Nested alpha inside native\n",
        },
    }
    if include_unlisted:
        skill_files["unlisted"] = {
            "SKILL.md": "---\nname: unlisted\n---\nLeftover unlisted skill\n",
        }
    for retired in (*retired_upstream, *retired_first_party):
        skill_files[retired] = {
            "SKILL.md": f"---\nname: {retired}\n---\nRetired skill\n",
        }

    return build_plugin_source_tree(
        root,
        upstream_manifest=upstream_doc,
        first_party_manifest=fp_doc,
        skill_files=skill_files,
        third_party_files={
            "pstack/LICENSE": "MIT License\n",
            "pstack/principles/principle-1.md": "# Principle 1\n",
        },
        extra_files={
            "alpha/decoy.md": "# Top-level decoy named alpha\n",
            "agents/alpha.md": "# Agent decoy named alpha\n",
        },
    )


def build_minimal_cli_src(
    root: Path,
    *,
    overrides: Mapping[str, str | bytes] | None = None,
) -> Path:
    """Builds a minimal `cli_src_dir` covering watched sidecar/UI files."""
    defaults: dict[str, str | bytes] = {
        "core/web/security.py":
            "# fixture web_security\nALLOWED = True\n",
        "templates/gerrit_ui_polygerrit.html":
            "<!doctype html><title>UI</title>\n",
        "templates/gerrit_ui_react.bundle.js":
            "console.log('ui');\n",
        "commands/gerrit/ui_server.py":
            "# ui_server\n",
        "ui/gerrit/styles/main.css":
            "body { color: #000; }\n",
        "ui/gerrit/scripts/app.js":
            "window.app = 1;\n",
        "ui/gerrit/partials/header.html":
            "<header></header>\n",
    }
    if overrides:
        defaults.update(overrides)
    for rel, body in defaults.items():
        _write_file_content(root / rel, body)
    return root


def build_release_layout(repo_tool_root: Path, release_dir: Path) -> Path:
    """Builds an authentic release layout via real `copy_src_to_release_lib`."""
    from install.installer import copy_src_to_release_lib

    release_lib = release_dir / "lib"
    copy_src_to_release_lib(str(repo_tool_root / "src"), str(release_lib))
    return release_dir


def build_legacy_stamped_destination(
    dest_dir: Path,
    *,
    legacy_hex: str = "a1b2c3d4",
    colliding_skills: Sequence[str] = ("alpha", "beta"),
    extra_files: Mapping[str, str | bytes] | None = None,
) -> Path:
    """Creates a pre-P1 legacy-stamped installed destination directory."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    for rel, content in REQUIRED_PLUGIN_FIXTURE_FILES.items():
        _write_file_content(dest_dir / rel, content)
    _write_file_content(
        dest_dir / "sidecars" / "aemu_harness_ui" / "web_security.py",
        "# legacy web_security\n",
    )
    legacy_plugin = {
        "name": "aemu-harness",
        "version": f"0.1.1+{legacy_hex}",
        "description": "Legacy plugin",
        "keywords": ["legacy"],
        "icon": "assets/logo.svg",
    }
    _write_file_content(
        dest_dir / "plugin.json",
        json.dumps(legacy_plugin, indent=2) + "\n",
    )
    for skill in colliding_skills:
        _write_file_content(
            dest_dir / "skills" / skill / "SKILL.md",
            f"---\nname: {skill}\n---\nLegacy {skill}\n",
        )
    if extra_files:
        for rel, content in extra_files.items():
            _write_file_content(dest_dir / rel, content)
    return dest_dir


def make_raising(
    exc: BaseException,
    *,
    when: Callable[..., bool] | None = None,
    fallback: Callable[..., Any] | None = None,
) -> Callable[..., Any]:
    """Returns a callable raising `exc` unconditionally or on `when(*args)`."""

    def _fn(*args: Any, **kwargs: Any) -> Any:
        if when is None or when(*args, **kwargs):
            raise exc
        if fallback is not None:
            return fallback(*args, **kwargs)
        return None

    return _fn


def build_write_guarded_fs(
        allowed_roots: Sequence[Path],
        base_fs: Any,
        *,
        allowed_files: Sequence[Path] = (),
) -> Any:
    """Wraps `PluginBundleFs` mutations to assert writes stay inside roots."""
    resolved_roots = tuple(Path(r).resolve(strict=False) for r in allowed_roots)
    resolved_files = tuple(Path(f).resolve(strict=False) for f in allowed_files)

    def _in_roots(path: Path) -> bool:
        return any(path == root or path.is_relative_to(root)
                   for root in resolved_roots)

    def _assert_inside(path: Path, op: str) -> None:
        candidate = Path(path)
        parent_real = candidate.parent.resolve(strict=False)
        target_real = candidate.resolve(strict=False)
        ok_parent = _in_roots(parent_real)
        ok_target = _in_roots(target_real)
        if op == "unlink":
            if not ok_parent:
                raise AssertionError(
                    f"Write guard blocked {op} outside allowed roots: "
                    f"{candidate}")
            return
        if (op == "mkdir" and target_real in resolved_roots and
                not os.path.islink(candidate)):
            return
        if (op == "write_text" and target_real in resolved_files and
                not os.path.islink(candidate)):
            return
        if not (ok_parent and ok_target):
            raise AssertionError(
                f"Write guard blocked {op} outside allowed roots: "
                f"{candidate} (resolved={target_real})")

    def _unlink(path: Path) -> None:
        _assert_inside(path, "unlink")
        base_fs.unlink(path)

    def _rmtree(path: Path) -> None:
        _assert_inside(path, "rmtree")
        base_fs.rmtree(path)

    def _rmdir(path: Path) -> None:
        _assert_inside(path, "rmdir")
        base_fs.rmdir(path)

    def _write_text(path: Path, text: str) -> None:
        _assert_inside(path, "write_text")
        base_fs.write_text(path, text)

    def _copy2(src: Path, dst: Path) -> Any:
        _assert_inside(dst, "copy2")
        return base_fs.copy2(src, dst)

    def _mkdir(path: Path) -> None:
        _assert_inside(path, "mkdir")
        base_fs.mkdir(path)

    def _chmod(path: Path, mode: int) -> None:
        _assert_inside(path, "chmod")
        base_fs.chmod(path, mode)

    return replace(
        base_fs,
        unlink=_unlink,
        rmtree=_rmtree,
        rmdir=_rmdir,
        write_text=_write_text,
        copy2=_copy2,
        mkdir=_mkdir,
        chmod=_chmod,
    )
