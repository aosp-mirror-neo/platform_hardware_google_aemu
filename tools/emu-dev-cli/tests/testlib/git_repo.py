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
"""Temporary Git repository fixture for workflow and VCS integration tests."""

from __future__ import annotations

from collections.abc import Mapping
import os
from pathlib import Path
import tempfile
from typing import Literal

from core.git import GitService, ProdGitService

ReftableMarkerMode = Literal["dir", "extension", "invalid_head"]


def _validate_rel_ref(ref_name: str) -> str:
    """Validates a repository ref name relative to `gitdir` (`refs/...`)."""
    cleaned = ref_name.strip().replace("\\", "/")
    if not cleaned.startswith("refs/") or ".." in cleaned.split("/"):
        raise ValueError(f"Expected safe ref name under refs/: {ref_name!r}")
    return cleaned


def _read_gitdir_pointer(dot_git: Path) -> Path:
    """Resolves a `.git` file containing `gitdir: <path>` cleanly."""
    lines = dot_git.read_text(encoding="utf-8").splitlines()
    if not lines:
        raise ValueError(f"Empty .git gitfile at {dot_git}")
    first = lines[0].strip()
    if not first.lower().startswith("gitdir:"):
        raise ValueError(f"Malformed .git gitfile at {dot_git}: {first!r}")
    target = Path(first[len("gitdir:"):].strip())
    if not target.is_absolute():
        target = dot_git.parent / target
    return target.resolve()


class TempGitRepo:
    """Manages an isolated temporary Git repository for integration tests."""

    def __init__(
        self,
        root_dir: Path | str | None = None,
        *,
        git_service: GitService | None = None,
        user_name: str = "Test User",
        user_email: str = "test@google.com",
        ref_format: str | None = None,
    ) -> None:
        self._temp_dir: tempfile.TemporaryDirectory[str] | None = None
        self._extra_temp_dirs: list[tempfile.TemporaryDirectory[str]] = []
        if root_dir is None:
            self._temp_dir = tempfile.TemporaryDirectory()
            self.path = Path(self._temp_dir.name) / "repo"
        else:
            self.path = Path(root_dir)
        self.path.mkdir(parents=True, exist_ok=True)
        self.git = git_service or ProdGitService()
        self.user_name = user_name
        self.user_email = user_email
        self.default_ref_format = ref_format

    def init(
        self,
        initial_commit_msg: str |
        None = ("Initial commit\n\nBug: 1\nTest: N/A"),
        *,
        initial_branch: str | None = None,
        ref_format: str | None = None,
    ) -> "TempGitRepo":
        """Initializes the git repository and optionally creates a commit."""
        effective_format = (ref_format if ref_format is not None else
                            self.default_ref_format)
        cmd = ["init"]
        if initial_branch:
            cmd.extend(["-b", initial_branch])
        if effective_format:
            cmd.append(f"--ref-format={effective_format}")
        res = self.git.run_git(cmd, cwd=self.path, check=False)
        if res.returncode != 0 and effective_format == "files" and (
                "unknown option" in res.stderr.lower() or
                "ref-format" in res.stderr.lower()):
            fallback = ["init"]
            if initial_branch:
                fallback.extend(["-b", initial_branch])
            self.git.run_git(fallback, cwd=self.path, check=True)
        elif res.returncode != 0:
            res.check_returncode()
        self.git.run_git(["config", "user.name", self.user_name],
                         cwd=self.path,
                         check=True)
        self.git.run_git(["config", "user.email", self.user_email],
                         cwd=self.path,
                         check=True)
        if initial_commit_msg:
            self.commit_file("initial.txt", "initial content",
                             initial_commit_msg)
        return self

    def resolve_git_dir(self) -> Path:
        """Returns the resolved `.git` directory for this repository."""
        dot_git = self.path / ".git"
        if dot_git.is_dir():
            return dot_git.resolve()
        if dot_git.is_file():
            return _read_gitdir_pointer(dot_git)
        raise FileNotFoundError(f"Missing .git entry in {self.path}")

    def resolve_common_dir(self) -> Path:
        """Returns the resolved common git dir (`commondir` if linked)."""
        git_dir = self.resolve_git_dir()
        common_file = git_dir / "commondir"
        if common_file.is_file():
            raw = common_file.read_text(
                encoding="utf-8").splitlines()[0].strip()
            target = Path(raw)
            if not target.is_absolute():
                target = git_dir / target
            return target.resolve()
        return git_dir

    def write_file(self, rel_path: str, content: str) -> Path:
        """Writes `content` to `rel_path` inside the repository."""
        file_path = self.path / rel_path
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(content, encoding="utf-8")
        return file_path

    def commit_file(self, rel_path: str, content: str, message: str) -> str:
        """Writes `rel_path`, stages, commits with `message`, returns SHA."""
        self.write_file(rel_path, content)
        self.git.add([rel_path], cwd=self.path, check=True)
        self.git.commit(message, cwd=self.path, check=True)
        return self.head_sha()

    def head_sha(self) -> str:
        """Returns the current HEAD commit SHA."""
        return self.git.rev_parse("HEAD", cwd=self.path, check=True)

    def set_config(self, key: str, value: str, *, add: bool = False) -> None:
        """Sets (or appends) a local repository `git config` key."""
        cmd = ["config"]
        if add:
            cmd.append("--add")
        cmd.extend([key, value])
        self.git.run_git(cmd, cwd=self.path, check=True)

    def create_branch(
        self,
        name: str,
        start_point: str = "HEAD",
        *,
        checkout: bool = False,
    ) -> str:
        """Creates a local branch at `start_point` and returns its SHA."""
        if checkout:
            self.git.run_git(["checkout", "-b", name, start_point],
                             cwd=self.path,
                             check=True)
        else:
            self.git.run_git(["branch", name, start_point],
                             cwd=self.path,
                             check=True)
        return self.git.rev_parse(f"refs/heads/{name}",
                                  cwd=self.path,
                                  check=True)

    def detach_head(self, ref: str = "HEAD") -> str:
        """Detaches HEAD at `ref` and returns the resolved commit SHA."""
        self.git.run_git(["checkout", "--detach", ref],
                         cwd=self.path,
                         check=True)
        return self.head_sha()

    def add_worktree(
        self,
        worktree_path: Path | str | None = None,
        *,
        branch: str | None = None,
        start_point: str = "HEAD",
        detach: bool = False,
        relative_gitdir: bool = False,
    ) -> Path:
        """Adds a linked worktree and optionally writes relative `gitdir:`."""
        if worktree_path is None:
            if self._temp_dir is not None:
                base = Path(self._temp_dir.name)
                idx = 1
                while (base / f"worktree_{idx}").exists():
                    idx += 1
                wt_path = base / f"worktree_{idx}"
            else:
                extra = tempfile.TemporaryDirectory()
                self._extra_temp_dirs.append(extra)
                wt_path = Path(extra.name) / "worktree"
        else:
            wt_path = Path(worktree_path)
        wt_path.parent.mkdir(parents=True, exist_ok=True)
        cmd = ["worktree", "add"]
        if detach:
            cmd.append("--detach")
        elif branch:
            cmd.extend(["-b", branch])
        cmd.append(str(wt_path))
        cmd.append(start_point)
        self.git.run_git(cmd, cwd=self.path, check=True)
        if relative_gitdir:
            dot_git = wt_path / ".git"
            target = _read_gitdir_pointer(dot_git)
            rel = Path(os.path.relpath(target, wt_path.resolve())).as_posix()
            dot_git.write_text(f"gitdir: {rel}\n", encoding="utf-8")
        return wt_path

    def pack_refs(self, *, all_refs: bool = True, prune: bool = True) -> Path:
        """Runs `git pack-refs` and returns the path to `packed-refs`."""
        cmd = ["pack-refs"]
        if all_refs:
            cmd.append("--all")
        if prune:
            cmd.append("--prune")
        self.git.run_git(cmd, cwd=self.path, check=True)
        return self.resolve_common_dir() / "packed-refs"

    def write_packed_refs(
        self,
        refs: Mapping[str, str],
        *,
        header: str = "# pack-refs with: peeled fully-peeled sorted ",
        peeled: Mapping[str, str] | None = None,
    ) -> Path:
        """Writes a deterministic `packed-refs` file in `commondir`."""
        common_dir = self.resolve_common_dir()
        lines = [header]
        peeled_map = peeled or {}
        for ref_name in sorted(refs):
            oid = refs[ref_name].strip().lower()
            lines.append(f"{oid} {ref_name}")
            if ref_name in peeled_map:
                lines.append(f"^{peeled_map[ref_name].strip().lower()}")
        packed_path = common_dir / "packed-refs"
        packed_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return packed_path

    def write_loose_ref(self, ref_name: str, target: str) -> Path:
        """Writes a loose OID or symbolic (`ref: ...`) ref under `commondir`."""
        safe_ref = _validate_rel_ref(ref_name)
        ref_path = self.resolve_common_dir() / safe_ref
        ref_path.parent.mkdir(parents=True, exist_ok=True)
        ref_path.write_text(target.rstrip("\n") + "\n", encoding="utf-8")
        return ref_path

    def update_ref(self, ref_name: str, oid: str) -> None:
        """Updates `ref_name` to `oid` via `git update-ref`."""
        safe_ref = _validate_rel_ref(ref_name)
        self.git.run_git(["update-ref", safe_ref, oid],
                         cwd=self.path,
                         check=True)

    def set_symbolic_ref(self, ref_name: str, target_ref: str) -> None:
        """Points `ref_name` symbolically at `target_ref`."""
        safe_ref = _validate_rel_ref(ref_name)
        self.git.run_git(["symbolic-ref", safe_ref, target_ref],
                         cwd=self.path,
                         check=True)

    def delete_loose_ref(self, ref_name: str) -> bool:
        """Deletes a loose ref file under `commondir` if it exists."""
        safe_ref = _validate_rel_ref(ref_name)
        ref_path = self.resolve_common_dir() / safe_ref
        if ref_path.is_file():
            ref_path.unlink()
            return True
        return False

    @classmethod
    def supports_reftable(
        cls,
        git_service: GitService | None = None,
    ) -> bool:
        """Returns True if installed `git` supports `--ref-format=reftable`."""
        svc = git_service or ProdGitService()
        with tempfile.TemporaryDirectory() as probe_dir:
            res = svc.run_git(["init", "--ref-format=reftable", probe_dir],
                              check=False)
            return res.returncode == 0

    def simulate_reftable_marker(self,
                                 *,
                                 mode: ReftableMarkerMode = "dir") -> Path:
        """Plants a reftable marker (`dir`|`extension`|`invalid_head`)."""
        common_dir = self.resolve_common_dir()
        git_dir = self.resolve_git_dir()
        if mode == "dir":
            marker = common_dir / "reftable"
            marker.mkdir(parents=True, exist_ok=True)
            (marker / "tables.list").write_text("", encoding="utf-8")
            return marker
        if mode == "extension":
            cfg = common_dir / "config"
            existing = cfg.read_text(encoding="utf-8") if cfg.is_file() else ""
            if "repositoryformatversion" not in existing.lower():
                existing += "\n[core]\n\trepositoryformatversion = 1\n"
            existing += "\n[extensions]\n\trefStorage = reftable\n"
            cfg.write_text(existing, encoding="utf-8")
            return cfg
        if mode == "invalid_head":
            head = git_dir / "HEAD"
            head.write_text("ref: refs/heads/.invalid\n", encoding="utf-8")
            return head
        raise ValueError(f"Unsupported reftable marker mode: {mode!r}")

    def cleanup(self) -> None:
        """Cleans up any owned temporary directories."""
        for extra in self._extra_temp_dirs:
            extra.cleanup()
        self._extra_temp_dirs.clear()
        if self._temp_dir is not None:
            self._temp_dir.cleanup()
            self._temp_dir = None

    def __enter__(self) -> "TempGitRepo":
        return self.init()

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.cleanup()
