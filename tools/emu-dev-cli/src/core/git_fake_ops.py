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
"""Internal subcommand simulation helpers for `core.git.FakeGitService`."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
import re
from typing import TYPE_CHECKING

from core.git_argv import parse_git_argv

if TYPE_CHECKING:
    from core.git import FakeGitService


def handle_fake_merge_tree(fake: FakeGitService,
                           args: Sequence[str]) -> tuple[int, str, str]:
    """Simulates `git merge-tree --write-tree` against in-memory state."""
    positional = [a for a in args[1:] if not a.startswith("-")]
    base_ref = positional[-2] if len(positional) >= 2 else ""
    branch_ref = positional[-1] if positional else ""
    base_sha = fake.refs.get(base_ref, base_ref)
    branch_sha = fake.refs.get(branch_ref, branch_ref)
    has_conflict = ((base_ref, branch_ref) in fake.merge_tree_conflicts or
                    (base_sha, branch_sha) in fake.merge_tree_conflicts or
                    branch_ref in fake.rebase_conflicts or
                    branch_sha in fake.rebase_conflicts)
    if has_conflict:
        return (
            1,
            "CONFLICT (content): Merge conflict in fake_file.py\n",
            "Auto-merging failed\n",
        )
    return (0, f"{'d' * 40}\n", "")


def handle_fake_rebase(fake: FakeGitService,
                       args: Sequence[str]) -> tuple[int, str, str]:
    """Simulates `git rebase --abort` / `--onto` against in-memory commits."""
    if "--abort" in args:
        fake.status_output = ""
        return (0, "", "")
    if "--onto" not in args:
        return (0, "", "")
    idx = list(args).index("--onto")
    new_base = args[idx + 1] if idx + 1 < len(args) else "HEAD"
    upstream = args[idx + 2] if idx + 2 < len(args) else "HEAD~1"
    branch = args[idx + 3] if idx + 3 < len(args) else "HEAD"
    target_commit = fake._resolve_commit(branch)
    new_base_commit = fake._resolve_commit(new_base)
    new_base_sha = (new_base_commit.sha if new_base_commit is not None else
                    fake.refs.get(new_base, new_base))
    target_sha = target_commit.sha if target_commit is not None else branch
    if (branch in fake.rebase_conflicts or
            target_sha in fake.rebase_conflicts or
        (new_base, branch) in fake.merge_tree_conflicts or
        (new_base_sha, branch) in fake.merge_tree_conflicts or
        (new_base_sha, target_sha) in fake.merge_tree_conflicts):
        fake.status_output = "UU fake_conflict.py\n"
        return (
            1,
            "CONFLICT (content): Merge conflict in fake_conflict.py\n",
            f"error: could not apply {target_sha[:7]} (upstream {upstream})\n",
        )
    rebased_sha = f"{len(fake.commits) + 101:040x}"
    message = target_commit.message if target_commit is not None else ""
    changed = target_commit.changed_files if target_commit is not None else ()
    fake.seed_commit(
        rebased_sha,
        message,
        parents=(new_base_sha,),
        changed_files=changed,
        update_head=True,
    )
    fake.ancestors.add((new_base_sha, rebased_sha))
    # Rebasing a commit (not a branch) leaves HEAD detached, as in real git.
    is_commit = target_commit is not None and target_commit.sha == branch
    if (branch != "HEAD" and not is_commit and
            not re.fullmatch(r"[0-9a-fA-F]{7,40}", branch)):
        fake.refs[branch] = rebased_sha
        fake.current_branch_name = branch
    return (0, f"Successfully rebased and updated {branch}.\n", "")


def handle_fake_checkout(fake: FakeGitService,
                         args: Sequence[str]) -> tuple[int, str, str]:
    """Simulates `git checkout` / `git checkout -b|-B` in memory."""
    if "-B" in args or "-b" in args:
        flag = "-B" if "-B" in args else "-b"
        idx = list(args).index(flag)
        branch = args[idx + 1] if idx + 1 < len(args) else "main"
        start_point = args[idx + 2] if idx + 2 < len(args) else "HEAD"
        commit = fake._resolve_commit(start_point)
        sha = (commit.sha if commit is not None else fake.refs.get(
            start_point, start_point))
        fake.refs[branch] = sha
        fake.refs["HEAD"] = sha
        fake.current_branch_name = branch
        return (0, f"Switched to and reset branch '{branch}'\n", "")
    target = args[-1] if len(args) > 1 else "HEAD"
    commit = fake._resolve_commit(target)
    if commit is not None:
        fake.refs["HEAD"] = commit.sha
    if (target in fake.refs and not re.fullmatch(r"[0-9a-fA-F]{7,40}", target)):
        fake.current_branch_name = target
    return (0, "", "")


def handle_fake_push(fake: FakeGitService,
                     args: Sequence[str]) -> tuple[int, str, str]:
    """Simulates `git push` recording `(remote, ref, push_options)`."""
    parsed = parse_git_argv(args, fake.repo_root)
    remote = parsed.target_remote or "origin"
    ref = (parsed.positional_args[1]
           if len(parsed.positional_args) > 1 else "HEAD")
    fake.pushed_refs.append((remote, ref, parsed.push_options))
    if fake.push_returncode != 0:
        return (
            fake.push_returncode,
            "",
            fake.push_stderr or "fatal: remote rejected push\n",
        )
    return (0, "", f"To {remote}\n * [new reference] {ref}\n")


def handle_fake_rev_parse(fake: FakeGitService,
                          args: Sequence[str]) -> tuple[int, str, str]:
    """Simulates `git rev-parse` against in-memory refs and commits."""
    if "--is-inside-work-tree" in args:
        if fake.inside_work_tree:
            return (0, "true\n", "")
        return (128, "", "fatal: not a git repository\n")
    if "--show-toplevel" in args:
        if fake.inside_work_tree:
            return (0, f"{fake.repo_root}\n", "")
        return (128, "", "fatal: not a git repository\n")
    if "--git-dir" in args:
        if fake.inside_work_tree:
            return (0, ".git\n", "")
        return (128, "", "fatal: not a git repository\n")
    if "--abbrev-ref" in args:
        return (0, f"{fake.current_branch_name or 'HEAD'}\n", "")
    ref = args[-1].removesuffix("^{commit}")
    commit = fake._resolve_commit(ref)
    if commit is not None:
        return (0, f"{commit.sha}\n", "")
    if ref in fake.refs:
        return (0, f"{fake.refs[ref]}\n", "")
    return (128, "", f"fatal: Needed a single revision ({ref})\n")


def handle_fake_log(fake: FakeGitService,
                    args: Sequence[str]) -> tuple[int, str, str]:
    """Simulates `git log` queries (`--grep`, `--oneline`, `-1`)."""
    grep_arg = next(
        (a.split("=", 1)[1] for a in args if a.startswith("--grep=")),
        None,
    )
    if grep_arg is not None:
        is_fixed = "-F" in args or "--fixed-strings" in args
        matched = next(
            (c.sha
             for c in reversed(fake.commits)
             if (grep_arg in c.message if is_fixed else bool(
                 re.search(grep_arg, c.message, re.MULTILINE)))),
            "",
        )
        return (0, f"{matched}\n" if matched else "", "")
    if "--oneline" in args:
        range_arg = next((a for a in args[1:] if not a.startswith("-")), "")
        range_commits = fake._log_range_commits(range_arg)
        lines = [
            f"{c.sha[:7] if re.fullmatch(r'[0-9a-fA-F]{40}', c.sha) else c.sha}"
            f" {c.subject}" for c in range_commits
        ]
        return (0, ("\n".join(lines) + "\n") if lines else "", "")
    ref = args[-1] if not args[-1].startswith("-") else "HEAD"
    commit = fake._resolve_commit(ref)
    if commit is None:
        return (128, "", f"fatal: bad revision '{ref}'\n")
    if "--format=%s" in args:
        return (0, f"{commit.subject}\n", "")
    return (0, f"{commit.message}\n", "")


def handle_fake_commit(fake: FakeGitService,
                       args: Sequence[str]) -> tuple[int, str, str]:
    """Simulates `git commit` (`-m`, `-F`, `--amend`, `--no-edit`)."""
    msg = ""
    if "-m" in args:
        idx = list(args).index("-m")
        if idx + 1 < len(args):
            msg = args[idx + 1]
    elif "-F" in args:
        idx = list(args).index("-F")
        if idx + 1 < len(args):
            msg_path = Path(args[idx + 1])
            if msg_path.is_file():
                msg = msg_path.read_text(encoding="utf-8")
    elif "--no-edit" in args and fake.commits:
        msg = fake.commits[-1].message
    amend = "--amend" in args
    new_sha = f"{len(fake.commits) + 1:040x}"
    parents: Sequence[str] = ()
    if amend and fake.commits:
        prev = fake.commits.pop()
        parents = prev.parents
        changed = tuple(fake.staged_files) or prev.changed_files
    else:
        changed = tuple(fake.staged_files)
    fake.seed_commit(new_sha, msg, parents=parents, changed_files=changed)
    fake.staged_files.clear()
    fake.status_output = ""
    return (0, "", "")
