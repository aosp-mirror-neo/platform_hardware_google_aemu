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
"""Shared commit-dialect test fixtures free of raw restricted codenames."""

from __future__ import annotations

from collections.abc import Iterator
import contextlib
import os
from pathlib import Path

from lib.commit_dialects import UNIVERSAL_FORBIDDEN_EQ_TRAILERS

_RESTRICTED_CODENAME_HEX = "6a696e6a75"

_TRAILER_SAMPLE_VALUES: dict[str, str] = {
    "AGY": "1",
    "CONV": "abc",
    "CONVERSATION": "conv-123",
    "ORIGINAL_AUTHOR": "bot",
    "TAG": "agy",
}
UNIVERSAL_FORBIDDEN_TRAILERS: tuple[str, ...] = tuple(
    f"{key}={_TRAILER_SAMPLE_VALUES.get(key, 'sample')}"
    for key in sorted(UNIVERSAL_FORBIDDEN_EQ_TRAILERS)
)


def sample_restricted_codename() -> str:
    """Returns a decoded sample restricted hardware codename token for tests."""
    return bytes.fromhex(_RESTRICTED_CODENAME_HEX).decode("ascii")


def make_remote_git_dir(
    repo_dir: Path,
    remote_url: str,
    *,
    branch: str | None = None,
) -> Path:
    """Creates a minimal `.git/config` pointing remote `goog` at `remote_url`."""
    git_dir = repo_dir / ".git"
    git_dir.mkdir(parents=True, exist_ok=True)
    (git_dir / "config").write_text(
        f'[remote "goog"]\n\turl = {remote_url}\n',
        encoding="utf-8",
    )
    if branch is not None:
        (git_dir / "HEAD").write_text(
            f"ref: refs/heads/{branch}\n",
            encoding="utf-8",
        )
    return repo_dir


@contextlib.contextmanager
def pushd(target: Path) -> Iterator[None]:
    """Python 3.10-compatible `chdir` context manager matching `contextlib.chdir`."""
    prev_cwd = os.getcwd()
    os.chdir(target)
    try:
        yield
    finally:
        os.chdir(prev_cwd)
