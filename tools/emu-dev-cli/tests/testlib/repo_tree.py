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
"""Shared core-safe repository tree helpers for hermetic unit tests."""

from __future__ import annotations


def is_bazel_generated_path(parts: tuple[str, ...]) -> bool:
    """Skips Bazel symlinks and `rules_python` runfiles/venv artifacts."""
    if any(p.startswith("bazel-") or p.endswith(".runfiles") for p in parts):
        return True
    if parts and parts[0].startswith("_") and parts[0].endswith(".venv"):
        return True
    return (len(parts) == 1 and parts[0].startswith("_")
            and parts[0].endswith("_stage2_bootstrap.py"))
