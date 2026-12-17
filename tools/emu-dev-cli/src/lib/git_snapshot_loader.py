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
"""`GitRefSnapshot` container and `files`/`reftable` ref loaders."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType

from core.process import ProcessRunner, SubprocessRunner
from lib.git_config_parser import GitConfigSnapshot
from lib.git_primitives import GitRefSnapshotError, is_commit_oid
from lib.git_worktree_layout import (
    DEFAULT_GIT_TIMEOUT_SEC,
    GitWorktreeLayout,
    discover_layout_with_config,
    read_head_raw,
    read_packed_refs_file,
    resolve_symref_chain,
    scan_loose_refs,
    trace_symref_chain,
)


@dataclass(frozen=True)
class GitRefSnapshot:
    """Immutable snapshot of worktree-local `HEAD`, refs, and `.git/config`."""

    layout: GitWorktreeLayout
    config: GitConfigSnapshot
    head_raw: str
    head_ref: str | None
    head_branch: str | None
    head_oid: str | None
    is_detached: bool
    is_unborn: bool
    refs: Mapping[str, str]
    symbolic_refs: Mapping[str, str]
    loose_refs: frozenset[str]
    packed_refs: Mapping[str, str]
    peeled_tags: Mapping[str, str] = field(
        default_factory=lambda: MappingProxyType({}))
    heads_view: Mapping[str, str] = field(
        default_factory=lambda: MappingProxyType({}))
    remotes_view: Mapping[str, str] = field(
        default_factory=lambda: MappingProxyType({}))
    used_for_each_ref_fallback: bool = False

    @property
    def heads(self) -> Mapping[str, str]:
        """Read-only `O(1)` view of local `refs/heads/*` -> OID."""
        return self.heads_view

    @property
    def remotes(self) -> Mapping[str, str]:
        """Read-only `O(1)` view of `<remote>/<branch>` -> OID."""
        return self.remotes_view

    def resolve_ref_trace(self,
                          ref_name: str) -> tuple[tuple[str, ...], str | None]:
        """Traces `(hops, oid)` across symrefs (empty hops for HEAD/OID)."""
        key = ref_name.strip()
        if not key:
            return (), None
        if is_commit_oid(key):
            return (), key.lower()
        if key == "HEAD":
            return (), self.head_oid
        if key in self.refs or key in self.symbolic_refs:
            return trace_symref_chain(key, self.refs, self.symbolic_refs)
        for prefix in ("refs/heads/", "refs/remotes/", "refs/tags/"):
            cand = prefix + key
            if cand in self.refs or cand in self.symbolic_refs:
                return trace_symref_chain(cand, self.refs, self.symbolic_refs)
        return (), None

    def resolve_ref(self, ref_name: str) -> str | None:
        """Resolves a full ref, `HEAD`, short branch, or OID (cycle-safe)."""
        _, oid = self.resolve_ref_trace(ref_name)
        return oid

    def iter_local_branches(self) -> tuple[tuple[str, str], ...]:
        """Returns sorted `(branch_name, oid)` pairs across `refs/heads/*`."""
        return tuple(sorted(self.heads_view.items()))

    @classmethod
    def from_repo(
        cls,
        repo_path: Path | str,
        *,
        runner: ProcessRunner | None = None,
        timeout_sec: float = DEFAULT_GIT_TIMEOUT_SEC,
    ) -> "GitRefSnapshot":
        """Loads a `GitRefSnapshot` for `repo_path`."""
        return load_git_ref_snapshot(repo_path,
                                     runner=runner,
                                     timeout_sec=timeout_sec)


def _materialize_symrefs(
    direct_refs: Mapping[str, str],
    symbolic_refs: Mapping[str, str],
) -> dict[str, str]:
    resolved = dict(direct_refs)
    for sym_name in sorted(symbolic_refs):
        target_oid = resolve_symref_chain(sym_name, direct_refs, symbolic_refs)
        if target_oid is not None:
            resolved[sym_name] = target_oid
    return resolved


def _make_snapshot(
    layout: GitWorktreeLayout,
    config: GitConfigSnapshot,
    *,
    head_raw: str,
    head_ref: str | None,
    head_oid: str | None,
    is_detached: bool,
    refs: Mapping[str, str],
    symbolic_refs: Mapping[str, str],
    loose_refs: frozenset[str] = frozenset(),
    packed_refs: Mapping[str, str] = MappingProxyType({}),
    peeled_tags: Mapping[str, str] = MappingProxyType({}),
    used_fallback: bool = False,
) -> GitRefSnapshot:
    head_branch = (head_ref[len("refs/heads/"):]
                   if head_ref and head_ref.startswith("refs/heads/") else None)
    heads_map = {
        name[len("refs/heads/"):]: oid
        for name, oid in refs.items()
        if name.startswith("refs/heads/")
    }
    remotes_map = {
        name[len("refs/remotes/"):]: oid
        for name, oid in refs.items()
        if name.startswith("refs/remotes/")
    }
    return GitRefSnapshot(layout=layout,
                          config=config,
                          head_raw=head_raw,
                          head_ref=head_ref,
                          head_branch=head_branch,
                          head_oid=head_oid,
                          is_detached=is_detached,
                          is_unborn=(not is_detached and head_oid is None),
                          refs=MappingProxyType(dict(refs)),
                          symbolic_refs=MappingProxyType(dict(symbolic_refs)),
                          loose_refs=loose_refs,
                          packed_refs=MappingProxyType(dict(packed_refs)),
                          peeled_tags=MappingProxyType(dict(peeled_tags)),
                          heads_view=MappingProxyType(heads_map),
                          remotes_view=MappingProxyType(remotes_map),
                          used_for_each_ref_fallback=used_fallback)


def _load_via_for_each_ref(
    layout: GitWorktreeLayout,
    config: GitConfigSnapshot,
    runner: ProcessRunner,
    timeout_sec: float,
) -> GitRefSnapshot:
    base = [
        "git", "-c", "core.quotePath=false", "--git-dir",
        str(layout.gitdir)
    ]
    fmt = "%(refname)%09%(objectname)%09%(symref)%09%(*objectname)"
    res = runner.run([*base, "for-each-ref", f"--format={fmt}"],
                     timeout_sec=timeout_sec)
    if res.returncode != 0:
        err = res.stderr.strip() or f"exit {res.returncode}"
        raise GitRefSnapshotError(
            f"git for-each-ref failed for {layout.gitdir}: {err}",
            error_code="FOR_EACH_REF_FAILED")
    direct_refs: dict[str, str] = {}
    symbolic_refs: dict[str, str] = {}
    peeled_tags: dict[str, str] = {}
    for line in res.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.rstrip("\r").split("\t")
        ref_name = parts[0].strip()
        oid = parts[1].strip() if len(parts) > 1 else ""
        symref = parts[2].strip() if len(parts) > 2 else ""
        peeled = parts[3].strip() if len(parts) > 3 else ""
        if not ref_name:
            continue
        if symref:
            symbolic_refs[ref_name] = symref
        if is_commit_oid(oid):
            direct_refs[ref_name] = oid.lower()
        if is_commit_oid(peeled):
            peeled_tags[ref_name] = peeled.lower()
    resolved_refs = _materialize_symrefs(direct_refs, symbolic_refs)
    head_sym = runner.run([*base, "symbolic-ref", "--quiet", "HEAD"],
                          timeout_sec=timeout_sec)
    if head_sym.returncode == 0 and head_sym.stdout.strip():
        head_ref = head_sym.stdout.strip()
        return _make_snapshot(layout,
                              config,
                              head_raw=f"ref: {head_ref}",
                              head_ref=head_ref,
                              head_oid=resolve_symref_chain(
                                  head_ref, direct_refs, symbolic_refs),
                              is_detached=False,
                              refs=resolved_refs,
                              symbolic_refs=symbolic_refs,
                              peeled_tags=peeled_tags,
                              used_fallback=True)
    head_rev = runner.run([
        *base, "rev-parse", "--verify", "--quiet", "--end-of-options",
        "HEAD^{commit}"
    ],
                          timeout_sec=timeout_sec)
    oid_text = head_rev.stdout.strip()
    if head_rev.returncode != 0 or not is_commit_oid(oid_text):
        err = head_rev.stderr.strip() or f"exit {head_rev.returncode}"
        raise GitRefSnapshotError(
            f"Unable to resolve HEAD for reftable repo {layout.gitdir}: {err}",
            error_code="MALFORMED_HEAD",
            remediation=(
                "Check repository HEAD and confirm it points to a valid "
                "commit object (`git rev-parse --verify HEAD`)."
            ),
        )
    oid_low = oid_text.lower()
    return _make_snapshot(layout,
                          config,
                          head_raw=oid_low,
                          head_ref=None,
                          head_oid=oid_low,
                          is_detached=True,
                          refs=resolved_refs,
                          symbolic_refs=symbolic_refs,
                          peeled_tags=peeled_tags,
                          used_fallback=True)


def load_git_ref_snapshot(
    repo_path: Path | str,
    *,
    runner: ProcessRunner | None = None,
    timeout_sec: float = DEFAULT_GIT_TIMEOUT_SEC,
) -> GitRefSnapshot:
    """Builds a `GitRefSnapshot`, auto-handling `reftable` fallback."""
    layout, config, head_raw = discover_layout_with_config(repo_path)
    if layout.ref_storage_format == "reftable":
        return _load_via_for_each_ref(layout, config, runner or
                                      SubprocessRunner(), timeout_sec)
    packed, peeled = read_packed_refs_file(layout.commondir / "packed-refs")
    direct_refs: dict[str, str] = dict(packed)
    peeled_tags: dict[str, str] = dict(peeled)
    symbolic_refs: dict[str, str] = {}
    loose_names: set[str] = set()
    scan_loose_refs(layout.commondir / "refs",
                    direct_refs=direct_refs,
                    symbolic_refs=symbolic_refs,
                    loose_names=loose_names,
                    peeled_tags=peeled_tags)
    if layout.is_linked_worktree:
        scan_loose_refs(layout.gitdir / "refs",
                        direct_refs=direct_refs,
                        symbolic_refs=symbolic_refs,
                        loose_names=loose_names,
                        peeled_tags=peeled_tags)
    resolved_refs = _materialize_symrefs(direct_refs, symbolic_refs)
    if not head_raw:
        head_raw = read_head_raw(layout.gitdir)
    if head_raw.startswith("ref:"):
        head_ref = head_raw[4:].strip()
        if not head_ref:
            raise GitRefSnapshotError(
                f"Empty symbolic HEAD in {layout.gitdir}.",
                error_code="MALFORMED_HEAD")
        return _make_snapshot(layout,
                              config,
                              head_raw=head_raw,
                              head_ref=head_ref,
                              head_oid=resolve_symref_chain(
                                  head_ref, direct_refs, symbolic_refs),
                              is_detached=False,
                              refs=resolved_refs,
                              symbolic_refs=symbolic_refs,
                              loose_refs=frozenset(loose_names),
                              packed_refs=packed,
                              peeled_tags=peeled_tags)
    if is_commit_oid(head_raw):
        oid_low = head_raw.lower()
        return _make_snapshot(layout,
                              config,
                              head_raw=oid_low,
                              head_ref=None,
                              head_oid=oid_low,
                              is_detached=True,
                              refs=resolved_refs,
                              symbolic_refs=symbolic_refs,
                              loose_refs=frozenset(loose_names),
                              packed_refs=packed,
                              peeled_tags=peeled_tags)
    raise GitRefSnapshotError(
        f"Unrecognized HEAD content in {layout.gitdir}: {head_raw!r}.",
        error_code="MALFORMED_HEAD")


__all__ = ["GitRefSnapshot", "load_git_ref_snapshot"]
