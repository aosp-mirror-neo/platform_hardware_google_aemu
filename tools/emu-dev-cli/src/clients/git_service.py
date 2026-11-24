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
"""GitService client facade re-exporting core.git abstractions."""

from __future__ import annotations

from core.git import (
    DEFAULT_GIT_FETCH_TIMEOUT_SEC,
    DEFAULT_GIT_TIMEOUT_SEC,
    DEFAULT_PUSH_OPTION_POLICY,
    DEFAULT_REPO_UPLOAD_TIMEOUT_SEC,
    FakeGitService,
    GitCommitInfo,
    GitService,
    HasPushOptions,
    PROHIBITED_GIT_PLUMBING_SUBCOMMANDS,
    ParsedGitInvocation,
    ParsedPushRefspec,
    ParsedRepoInvocation,
    PrePushHook,
    ProdGitService,
    PushOptionDecision,
    PushOptionPolicy,
    RepoUploadCall,
    SAFE_GIT_CONFIG_KEYS,
    SupportsRemoteMutationPolicy,
    enforce_repo_upload_policy,
    parse_git_argv,
    parse_push_refspec,
    parse_repo_argv,
    validate_push_options_for_actor,
)

__all__ = [
    "DEFAULT_GIT_FETCH_TIMEOUT_SEC",
    "DEFAULT_GIT_TIMEOUT_SEC",
    "DEFAULT_PUSH_OPTION_POLICY",
    "DEFAULT_REPO_UPLOAD_TIMEOUT_SEC",
    "FakeGitService",
    "GitCommitInfo",
    "GitService",
    "HasPushOptions",
    "PROHIBITED_GIT_PLUMBING_SUBCOMMANDS",
    "ParsedGitInvocation",
    "ParsedPushRefspec",
    "ParsedRepoInvocation",
    "PrePushHook",
    "ProdGitService",
    "PushOptionDecision",
    "PushOptionPolicy",
    "RepoUploadCall",
    "SAFE_GIT_CONFIG_KEYS",
    "SupportsRemoteMutationPolicy",
    "enforce_repo_upload_policy",
    "parse_git_argv",
    "parse_push_refspec",
    "parse_repo_argv",
    "validate_push_options_for_actor",
]
