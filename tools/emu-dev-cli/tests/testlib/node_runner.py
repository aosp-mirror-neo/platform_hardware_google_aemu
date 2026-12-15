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
"""Shared hermetic Node.js binary resolution helper for unit tests."""

from __future__ import annotations

import os
import shutil
import unittest


def resolve_node_bin(
    test_case: unittest.TestCase | None = None,
    *,
    fail_when_missing: bool = False,
    fail_under_bazel: bool = False,
) -> str | None:
    """Resolves the hermetic Bazel Node binary or host `node` when available.

    Args:
        test_case: Optional active `unittest.TestCase` used for fail messages.
        fail_when_missing: If True, fails the test whenever Node is unavailable.
        fail_under_bazel: If True, fails when `TEST_SRCDIR` is set and no Node
            binary is found so Bazel sandbox tests never silently skip.

    Returns:
        Absolute path to the `node` executable, or `None` when unavailable outside
        Bazel and `fail_when_missing` is False.
    """
    node_env = os.environ.get("NODE_BIN", "").strip()
    test_srcdir = os.environ.get("TEST_SRCDIR", "").strip()
    if node_env:
        candidates = [node_env]
        if test_srcdir:
            rel = (node_env[len("external/"):]
                   if node_env.startswith("external/") else node_env)
            candidates.insert(0, os.path.join(test_srcdir, rel))
            candidates.append(os.path.join(test_srcdir, "_main", node_env))
        for cand in candidates:
            if os.path.isfile(cand):
                return os.path.abspath(cand)
        msg = (
            f"Failed to resolve hermetic Node binary from NODE_BIN={node_env!r} "
            f"(TEST_SRCDIR={test_srcdir!r}). Configure toolchains/data with "
            "`@rules_nodejs//nodejs:current_node_toolchain` in "
            "tools/emu-dev-cli/BUILD.bazel.")
        if test_case is not None:
            test_case.fail(msg)
        raise RuntimeError(msg)

    found = shutil.which("node") or (
        "/usr/bin/node" if os.path.exists("/usr/bin/node") else None
    )
    if not found and (fail_when_missing or (fail_under_bazel and test_srcdir)):
        if test_srcdir:
            msg = (
                "Node.js binary unavailable inside Bazel test sandbox; JS tests "
                "must not silently skip. Ensure `NODE_BIN` is set from "
                "`@rules_nodejs//nodejs:current_node_toolchain`."
            )
        else:
            msg = (
                "Node.js binary unavailable; install `node` on PATH or set "
                "`NODE_BIN` to the path of a `node` executable."
            )
        if test_case is not None:
            test_case.fail(msg)
        raise RuntimeError(msg)
    return found


__all__ = ["resolve_node_bin"]
