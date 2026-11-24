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
"""Stage 0 deterministic Bazel/C++ tree checks and facade re-exports.

Routes `BUILD.bazel` blob reads / `srcs`-`hdrs` `file_exists(...)` checks and
C++ `goldfish` `emulator/**/include/...` `glob_nonempty_files(...)` / header
reads through optional `CommitFileProvider` (`commit_sha`) for immutable
mid-stack SHA audits, with symlink-contained live-disk fallback when
`commit_file_provider` is `None`.
"""

from __future__ import annotations

import ast
from collections.abc import Sequence
from pathlib import Path, PurePosixPath
import re
from typing import Any, Final

from lib.commit_file_provider import CommitFileProvider
from lib.formal.stage0_tree_checks_companion import append_companion_headers
from lib.formal.stage0_tree_checks_io import (
    GOLDFISH_SUBPROJECT_PREFIX,
    MAX_REFERENCED_TYPE_HEADERS,
    PAIRED_HEADER_MAX_LINES,
    REFERENCED_HEADER_MAX_LINES,
    REFERENCED_TYPES_SCAN_LINES,
    REPO_MOUNT_PREFIXES,
    bazel_input_exists,
    load_goldfish_headers,
    read_commit_pre_post_texts,
    read_repo_file_text,
    require_commit_sha,
    resolve_goldfish_prefix,
    resolve_goldfish_root,
    resolve_repo_file,
)

BAZEL_SYNTAX_ERROR_CODE: Final[str] = "STARLARK_SYNTAX_ERROR"
_CPP_TEST_SUFFIXES: Final[tuple[str, ...]] = (
    "_test.cc",
    "_test.cpp",
    "_unittest.cc",
)
_BAZEL_INPUT_KEYWORDS: Final[frozenset[str]] = frozenset({
    "srcs",
    "hdrs",
    "textual_hdrs",
})
_CC_BINARY_RE: Final[re.Pattern[str]] = re.compile(r"^\s*cc_binary\s*\(")
_RAW_FSTREAM_RE: Final[re.Pattern[str]] = re.compile(
    r"\bstd::(?:i|o)?fstream\b")
_GOLDFISH_INCLUDE_RE: Final[re.Pattern[str]] = re.compile(
    r'^\s*#\s*include\s*"(goldfish/[^"]+)"')
_GOLDFISH_INCLUDE_MULTI_RE: Final[re.Pattern[str]] = re.compile(
    r'^\s*#\s*include\s*"(goldfish/[^"]+)"', re.MULTILINE)
_GOLDFISH_CALL_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(goldfish_[a-z0-9_]+)\s*\(")


def _make_finding(
    file_path: str,
    line: int,
    category: str,
    message: str,
    suggested_fix: str,
    *,
    code: str | None = None,
) -> dict[str, Any]:
    finding: dict[str, Any] = dict(
        file=file_path,
        line=line,
        severity="blocking",
        category=category,
        message=message,
        suggested_fix=suggested_fix,
    )
    if code is not None:
        finding["code"] = code
    return finding


def check_bazel_file_stage0(
    file_path: str,
    entries: Sequence[tuple[int, str]],
    repo_root: Path,
    *,
    commit_file_provider: CommitFileProvider | None = None,
    commit_sha: str | None = None,
) -> list[dict[str, Any]]:
    """Checks `BUILD.bazel`/`BUILD` for manifest rules, syntax, and inputs."""
    sha = require_commit_sha(commit_file_provider, commit_sha)
    findings: list[dict[str, Any]] = []
    added = [(ln, txt[1:]) for ln, txt in entries if txt.startswith("+")]
    hunk_blob = "\n".join(txt for _, txt in entries)
    for ln, text in added:
        if (_CC_BINARY_RE.search(text) and "emulator/" in file_path and
                "linkshared" not in hunk_blob and
                "cc_binary_with_manifest" not in hunk_blob):
            msg = ("Executable C++ binary uses raw `cc_binary` instead of "
                   "`cc_binary_with_manifest`, omitting the Windows UTF-8 "
                   "activeCodePage manifest (b/572839247).")
            fix = ("Load and use `cc_binary_with_manifest` from "
                   "`//emulator/tools:cc_binary_with_manifest.bzl`.")
            findings.append(_make_finding(file_path, ln, "build", msg, fix))

    loaded = read_repo_file_text(
        repo_root,
        file_path,
        commit_file_provider=commit_file_provider,
        commit_sha=sha,
    )
    if loaded is None:
        return findings
    resolved_rel, content = loaded
    default_ln = added[0][0] if added else (entries[0][0] if entries else 1)
    try:
        tree = ast.parse(content, filename=file_path)
    except SyntaxError as exc:
        err_ln = exc.lineno or default_ln
        msg = (f"`{file_path}` contains a Starlark syntax error at line "
               f"{err_ln} ({exc.msg}), breaking `bazel build`/`bazel test`.")
        fix = "Fix the unbalanced brackets, quotes, or commas in BUILD.bazel."
        findings.append(
            _make_finding(
                file_path,
                err_ln,
                "build",
                msg,
                fix,
                code=BAZEL_SYNTAX_ERROR_CODE,
            ))
        return findings

    parent = PurePosixPath(resolved_rel).parent
    dir_label = ((repo_root.resolve(strict=False).name or ".")
                 if str(parent) == "." else parent.name)
    changed_lines = {ln for ln, _ in entries}
    for node in ast.walk(tree):
        if (not isinstance(node, ast.keyword) or
                node.arg not in _BAZEL_INPUT_KEYWORDS or
                not isinstance(node.value, ast.List)):
            continue
        for elt in node.value.elts:
            if not isinstance(elt, ast.Constant) or not isinstance(
                    elt.value, str):
                continue
            src_name = elt.value
            if src_name.startswith((":", "//", "@")) or "/" in src_name:
                continue
            if not bazel_input_exists(repo_root, parent, src_name,
                                      commit_file_provider, sha):
                target_ln = (elt.lineno
                             if elt.lineno in changed_lines else default_ln)
                msg = (f"`{file_path}` references `{src_name}` in "
                       f"`{node.arg}`, but `{src_name}` does not exist in "
                       f"`{dir_label}/`.")
                fix = (f"Remove `{src_name}` from `{node.arg}`, add the "
                       "missing file, or replace it with the target's "
                       "dependency label.")
                findings.append(
                    _make_finding(file_path, target_ln, "build", msg, fix))
    return findings


def _check_raw_fstream_usage(
    file_path: str,
    added: Sequence[tuple[int, str]],
) -> list[dict[str, Any]]:
    if file_path.endswith(_CPP_TEST_SUFFIXES):
        return []
    msg = ("Direct use of `std::ifstream`/`std::ofstream`/`std::fstream` "
           "fails on Windows when file paths contain non-ASCII UTF-8 "
           "characters.")
    fix = ("Use `android::base::file` (`//emulator/libs/file`, "
           "`goldfish/file/file.h`) or `android_fopen` "
           "(`android/utils/file_io.h`).")
    findings: list[dict[str, Any]] = []
    for ln, text in added:
        if text.lstrip().startswith(("//", "/*", "*")):
            continue
        if _RAW_FSTREAM_RE.search(text):
            findings.append(_make_finding(file_path, ln, "unicode", msg, fix))
    return findings


def _collect_added_goldfish_headers(
    file_path: str,
    added: Sequence[tuple[int, str]],
    *,
    goldfish_root: Path | None,
    goldfish_prefix: str | None,
    commit_file_provider: CommitFileProvider | None,
    commit_sha: str | None,
    header_cache: dict[str, str | None],
    seen_includes: dict[str, bool],
    collected_headers: dict[str, str],
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    for ln, text in added:
        inc_match = _GOLDFISH_INCLUDE_RE.match(text)
        if not inc_match:
            continue
        inc_rel = inc_match.group(1)
        if inc_rel not in seen_includes:
            exists, loaded_pairs = load_goldfish_headers(
                inc_rel,
                goldfish_root=goldfish_root,
                goldfish_prefix=goldfish_prefix,
                commit_file_provider=commit_file_provider,
                commit_sha=commit_sha,
                text_cache=header_cache,
            )
            seen_includes[inc_rel] = exists
            for hdr_rel, hdr_text in loaded_pairs:
                collected_headers.setdefault(hdr_rel, hdr_text)
        if not seen_includes[inc_rel]:
            msg = (f'`#include "{inc_rel}"` references a missing or empty '
                   "header file, which will fail compilation or provide no "
                   "declarations.")
            fix = (f'Remove `#include "{inc_rel}"` or include the header that '
                   "declares the required symbols.")
            findings.append(_make_finding(file_path, ln, "build", msg, fix))
    return findings


def _collect_tu_goldfish_headers(
    full_text: str,
    *,
    goldfish_root: Path | None,
    goldfish_prefix: str | None,
    commit_file_provider: CommitFileProvider | None,
    commit_sha: str | None,
    header_cache: dict[str, str | None],
    seen_includes: dict[str, bool],
    collected_headers: dict[str, str],
) -> None:
    if not full_text:
        return
    for inc_match in _GOLDFISH_INCLUDE_MULTI_RE.finditer(full_text):
        inc_rel = inc_match.group(1)
        if inc_rel in seen_includes:
            continue
        exists, loaded_pairs = load_goldfish_headers(
            inc_rel,
            goldfish_root=goldfish_root,
            goldfish_prefix=goldfish_prefix,
            commit_file_provider=commit_file_provider,
            commit_sha=commit_sha,
            text_cache=header_cache,
        )
        seen_includes[inc_rel] = exists
        for hdr_rel, hdr_text in loaded_pairs:
            collected_headers.setdefault(hdr_rel, hdr_text)


def _check_undeclared_goldfish_calls(
    file_path: str,
    added: Sequence[tuple[int, str]],
    combined_headers: str,
    full_text: str,
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    for ln, text in added:
        if text.lstrip().startswith(("//", "/*", "*")):
            continue
        for call_match in _GOLDFISH_CALL_RE.finditer(text):
            fn_name = call_match.group(1)
            if fn_name in combined_headers or f" {fn_name}(" in full_text:
                continue
            msg = (f"`{fn_name}(...)` is called at `{file_path}:{ln}` "
                   "but is not declared in any included `goldfish/...` "
                   "header or in this translation unit.")
            fix = (f"Declare `{fn_name}` in the appropriate header or "
                   "call the existing API function declared in the "
                   "included headers.")
            findings.append(_make_finding(file_path, ln, "contracts", msg, fix))
    return findings


def check_cpp_file_stage0(
    file_path: str,
    entries: Sequence[tuple[int, str]],
    repo_root: Path,
    *,
    commit_file_provider: CommitFileProvider | None = None,
    commit_sha: str | None = None,
) -> list[dict[str, Any]]:
    """Checks C/C++ lines for `std::fstream`, missing headers, and symbols."""
    sha = require_commit_sha(commit_file_provider, commit_sha)
    added = [(ln, txt[1:]) for ln, txt in entries if txt.startswith("+")]
    findings = _check_raw_fstream_usage(file_path, added)

    gf_root: Path | None = None
    gf_prefix: str | None = None
    if commit_file_provider is not None and sha is not None:
        gf_prefix = resolve_goldfish_prefix(commit_file_provider, sha)
        if gf_prefix is None:
            return findings
    else:
        gf_root = resolve_goldfish_root(repo_root)
        if gf_root is None:
            return findings

    header_cache: dict[str, str | None] = {}
    seen_includes: dict[str, bool] = {}
    collected_headers: dict[str, str] = {}
    findings.extend(
        _collect_added_goldfish_headers(
            file_path,
            added,
            goldfish_root=gf_root,
            goldfish_prefix=gf_prefix,
            commit_file_provider=commit_file_provider,
            commit_sha=sha,
            header_cache=header_cache,
            seen_includes=seen_includes,
            collected_headers=collected_headers,
        ))
    loaded_file = read_repo_file_text(
        repo_root,
        file_path,
        commit_file_provider=commit_file_provider,
        commit_sha=sha,
    )
    full_text = loaded_file[1] if loaded_file is not None else ""
    _collect_tu_goldfish_headers(
        full_text,
        goldfish_root=gf_root,
        goldfish_prefix=gf_prefix,
        commit_file_provider=commit_file_provider,
        commit_sha=sha,
        header_cache=header_cache,
        seen_includes=seen_includes,
        collected_headers=collected_headers,
    )

    # Skip closed-world symbol checks if any included header or the TU itself
    # could not be read (e.g. BlobTooLargeError / OSError) to avoid false positives.
    all_headers_readable = all(val is not None for val in header_cache.values())
    if collected_headers and loaded_file is not None and all_headers_readable:
        findings.extend(
            _check_undeclared_goldfish_calls(
                file_path,
                added,
                "\n".join(collected_headers.values()),
                full_text,
            ))
    return findings


__all__ = [
    "BAZEL_SYNTAX_ERROR_CODE",
    "GOLDFISH_SUBPROJECT_PREFIX",
    "MAX_REFERENCED_TYPE_HEADERS",
    "PAIRED_HEADER_MAX_LINES",
    "REFERENCED_HEADER_MAX_LINES",
    "REFERENCED_TYPES_SCAN_LINES",
    "REPO_MOUNT_PREFIXES",
    "append_companion_headers",
    "check_bazel_file_stage0",
    "check_cpp_file_stage0",
    "read_commit_pre_post_texts",
    "read_repo_file_text",
    "require_commit_sha",
    "resolve_goldfish_prefix",
    "resolve_goldfish_root",
    "resolve_repo_file",
]
