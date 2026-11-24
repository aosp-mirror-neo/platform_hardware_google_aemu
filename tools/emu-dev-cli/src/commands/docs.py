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

from __future__ import annotations

import argparse
from collections.abc import Sequence
import os
import re
import sys
from pathlib import Path
from typing import Any

from core.command import (
    Command,
    CommandGroup,
    CommandResult,
    META_KEY_ALREADY_RENDERED,
)
from core.context import ExecutionContext
from lib import wiki_doc_lint
from lib.output import print_result

from commands.source_directory import (
    build_codesearch_url,
    find_file_in_source_directories,
    get_all_source_directories,
    get_source_directory,
)

# Named documentation & playbook targets
DOC_TARGETS = {
    "cts-verifier-automation": (
        "emu-main-next",
        "third_party/adt-infra/goldfish_test/xts/verifier/README.md",
    ),
    "cts-verifier-automation-development": (
        "emu-main-next",
        "third_party/adt-infra/goldfish_test/xts/verifier/DEVELOPING_CTS_VERIFIER_AUTOMATION.md",
    ),
    "emu-dev-cli-development": (
        "emu-main-next",
        "hardware/google/aemu/tools/emu-dev-cli/docs/DEVELOPMENT.md",
    ),
    "goldfish-architecture": (
        "emu-main-next",
        "hardware/generic/goldfish/ARCHITECTURE.md",
    ),
    "goldfish-agents": (
        "emu-main-next",
        "hardware/generic/goldfish/AGENTS.md",
    ),
    "playbook-index": (
        "emu-main-next",
        "hardware/google/aemu/tools/emu-dev-cli/docs/playbooks/INDEX.md",
    ),
    "playbook-build-and-tidy": (
        "emu-main-next",
        "hardware/google/aemu/tools/emu-dev-cli/docs/playbooks/build_and_tidy.md",
    ),
    "playbook-git-and-gerrit": (
        "emu-main-next",
        "hardware/google/aemu/tools/emu-dev-cli/docs/playbooks/git_and_gerrit.md",
    ),
    "playbook-threading-and-invariants": (
        "emu-main-next",
        "hardware/google/aemu/tools/emu-dev-cli/docs/playbooks/threading_and_invariants.md",
    ),
    "playbook-crash-triage": (
        "emu-main-next",
        "hardware/google/aemu/tools/emu-dev-cli/docs/playbooks/crash_triage.md",
    ),
    "playbook-mcp-server": (
        "emu-main-next",
        "hardware/google/aemu/tools/emu-dev-cli/docs/playbooks/mcp_server.md",
    ),
}

_SKIP_DIRS = wiki_doc_lint.SKIP_DIRS


def resolve_doc_file_path(branch, relative_path):
    """
    Dynamically resolves the absolute path to a documentation file across:
    1. The target's specific branch source directory in ~/.android/emu-dev-cli.json
    2. All registered source directories and workspace roots
    3. Bundled release package docs/ directory or relative traversal from __file__
    """
    # 1. Primary lookup: Check target branch's registered source directory
    src_dir = get_source_directory(branch)
    if src_dir:
        candidate = os.path.join(src_dir, relative_path)
        if os.path.exists(candidate):
            return candidate

    # 2. Search across all registered source directories and workspace roots
    found_path = find_file_in_source_directories(relative_path)
    if found_path:
        return found_path

    # 3. Fallback: Check relative directory structure from this script file location (__file__)
    curr = os.path.abspath(__file__)
    for _ in range(7):
        curr = os.path.dirname(curr)
        candidate = os.path.join(curr, relative_path)
        if os.path.exists(candidate):
            return candidate
        # Also check if relative_path is inside tools/emu-dev-cli/docs/... and curr is release/lib or tools/emu-dev-cli
        marker = "tools/emu-dev-cli/"
        if marker in relative_path:
            sub_rel = relative_path.split(marker, 1)[1]
            sub_cand = os.path.join(curr, sub_rel)
            if os.path.exists(sub_cand):
                return sub_cand

    return None


_get_repo_root_for_file = wiki_doc_lint.get_repo_root_for_file


def discover_wiki_documents(
    source_dirs: Sequence[str | os.PathLike[str]] | None = None,
) -> list[dict[str, str]]:
    """Discovers wiki documents via `lib.wiki_doc_lint.discover_wiki_documents`."""
    roots = get_all_source_directories() if source_dirs is None else source_dirs
    return wiki_doc_lint.discover_wiki_documents(source_dirs=roots)


_BAZEL_RULE_RE = re.compile(
    r"\b(?:cc_library|cc_test|cc_binary|py_library|py_test|py_binary|rust_library|rust_test|alias|clang_tidy_test)\s*\([^)]*?\bname\s*=\s*\"([^\"]+)\"",
    re.DOTALL,
)
_SOURCE_EXTS = (
    ".h",
    ".hpp",
    ".cc",
    ".cpp",
    ".c",
    ".mm",
    ".py",
    ".rs",
    ".tsx",
    ".ts",
    ".ini",
    ".proto",
)


def _expand_query_term_variants(term: str) -> list[str]:
    """Expands a query term into lowercase, snake_case, hyphenated, and underscore-stripped variants."""
    low = term.lower()
    snake = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", term).lower()
    stem = re.sub(r"_impl$", "", snake)
    hyphen = low.replace("_", "-")
    underscored = low.replace("-", "_")
    no_us = low.replace("_", "").replace("-", "")
    variants = []
    for v in (low, snake, stem, hyphen, underscored, no_us):
        if v and v not in variants:
            variants.append(v)
    return variants


def _term_matches_text(term_variants: list[str], text_lower: str) -> bool:
    text_no_us = text_lower.replace("_", "").replace("-", "")
    return any(v in text_lower or (len(v) >= 4 and v in text_no_us) for v in term_variants)


def _extract_package_brief(
    doc_path: Path, workspace_root: Path, term_variant_groups: list[list[str]]
) -> dict:
    """Extracts Bazel targets and source/header files for the package containing doc_path."""
    doc_dir = doc_path.parent
    repo_root = _get_repo_root_for_file(doc_path, workspace_root)
    rel_repo = (
        repo_root.relative_to(workspace_root).as_posix()
        if repo_root.is_relative_to(workspace_root)
        else ""
    )
    if rel_repo == "hardware/generic/goldfish" or repo_root.name == "goldfish":
        repo_prefix = "@goldfish"
    elif rel_repo == "hardware/google/aemu" or repo_root.name == "aemu":
        repo_prefix = "@aemu"
    elif rel_repo == "external/qemu" or repo_root.name == "qemu":
        repo_prefix = "@qemu"
    else:
        repo_prefix = ""

    doc_rel = (
        doc_dir.relative_to(repo_root).as_posix()
        if doc_dir.is_relative_to(repo_root)
        else ""
    )
    if doc_rel == ".":
        doc_rel = ""

    # Locate BUILD.bazel in doc_dir or up to 2 ancestor directories within repo_root
    build_dir = doc_dir
    build_file = build_dir / "BUILD.bazel"
    if not build_file.is_file():
        build_file = build_dir / "BUILD"
    steps_up = 0
    while not build_file.is_file() and build_dir != repo_root and steps_up < 2:
        parent = build_dir.parent
        if not parent.is_relative_to(repo_root) or parent == repo_root:
            break
        build_dir = parent
        build_file = build_dir / "BUILD.bazel"
        if not build_file.is_file():
            build_file = build_dir / "BUILD"
        steps_up += 1

    build_pkg_rel = (
        build_dir.relative_to(repo_root).as_posix()
        if build_dir.is_relative_to(repo_root)
        else ""
    )
    if build_pkg_rel == ".":
        build_pkg_rel = ""

    build_text = ""
    targets = []
    if build_file.is_file():
        try:
            build_text = build_file.read_text(encoding="utf-8")
        except OSError:
            build_text = ""
        for match in _BAZEL_RULE_RE.finditer(build_text):
            tname = match.group(1)
            if tname == "tidy" or tname.endswith("_tidy"):
                continue
            label = (
                f"{repo_prefix}//{build_pkg_rel}:{tname}"
                if build_pkg_rel
                else f"{repo_prefix}//:{tname}"
            )
            if label not in targets:
                targets.append(label)

    pkg_files = []
    file_stems = set()
    if doc_dir.is_dir():
        for root_dir, dirnames, filenames in os.walk(doc_dir):
            cur_dir = Path(root_dir)
            if not doc_rel:
                # For repository-root docs, only inspect root-level source files
                dirnames[:] = []
            elif cur_dir != doc_dir:
                # Do not descend into child Bazel packages
                if (cur_dir / "BUILD.bazel").is_file() or (
                    cur_dir / "BUILD"
                ).is_file():
                    dirnames[:] = []
                    continue
            dirnames[:] = [
                d
                for d in sorted(dirnames)
                if d not in _SKIP_DIRS and not d.startswith("bazel-")
            ]
            for fname in sorted(filenames):
                if fname.endswith(_SOURCE_EXTS):
                    full_f = cur_dir / fname
                    f_rel = (
                        full_f.relative_to(doc_dir).as_posix()
                        if full_f.is_relative_to(doc_dir)
                        else fname
                    )
                    pkg_files.append(f_rel)
                    file_stems.add(Path(fname).stem.lower())

    dir_stem = doc_dir.name.lower()
    # Prioritize files and targets that match query terms and local directory stems
    if term_variant_groups or file_stems:
        pkg_files.sort(
            key=lambda f: (
                -sum(
                    1
                    for tv in term_variant_groups
                    if _term_matches_text(tv, f.lower())
                ),
                0 if dir_stem and dir_stem in f.lower() else 1,
                0
                if f.endswith((".h", ".py", ".ini", "_test.cc", "_test.py"))
                else 1,
                f,
            )
        )
        targets.sort(
            key=lambda lbl: (
                -sum(
                    1
                    for tv in term_variant_groups
                    if _term_matches_text(tv, lbl.lower())
                ),
                0
                if dir_stem
                and dir_stem.replace("_", "")
                in lbl.split(":")[-1].lower().replace("_", "")
                else 1,
                0
                if lbl.endswith(("_test", "_unittests", "_tests"))
                else 1,
                lbl,
            )
        )

    return {
        "build_text": build_text,
        "targets": targets[:10],
        "files": pkg_files[:14],
    }


def search_wiki_documents(
    query: str, source_dirs: list[str] | None = None
) -> list[dict]:
    """
    Searches discovered wiki documents by keyword across title, path, role,
    markdown body, and co-located BUILD.bazel targets and source/header filenames.
    Ranks documents by number of matched query terms and term frequency.
    """
    roots = source_dirs if source_dirs is not None else get_all_source_directories()
    docs_list = discover_wiki_documents(roots)
    raw_terms = [t for t in re.split(r"[\s,;|]+", query) if t.strip()]
    if not raw_terms:
        return docs_list

    term_variant_groups = [_expand_query_term_variants(t) for t in raw_terms]
    resolved_roots = [Path(r).resolve() for r in roots if Path(r).is_dir()]

    results = []
    for doc in docs_list:
        fpath = Path(doc["path"])
        try:
            content = fpath.read_text(encoding="utf-8")
        except OSError:
            content = ""

        workspace_root = fpath.parent
        for rp in resolved_roots:
            if fpath.is_relative_to(rp):
                workspace_root = rp
                break

        brief = _extract_package_brief(
            fpath, workspace_root, term_variant_groups
        )
        haystack_title = doc["title"].lower()
        haystack_path = doc["relative_path"].lower()
        haystack_dirname = fpath.parent.name.lower()
        haystack_role = doc["role"].lower()
        haystack_body = content.lower()
        haystack_pkg = (
            brief["build_text"].lower()
            + "\n"
            + " ".join(brief["files"]).lower()
            + "\n"
            + " ".join(brief["targets"]).lower()
        )

        score = 0
        matched_terms = 0
        matching_snippets = []

        for tv in term_variant_groups:
            in_title = _term_matches_text(tv, haystack_title)
            in_path = _term_matches_text(tv, haystack_path)
            in_dirname = _term_matches_text(tv, haystack_dirname)
            in_role = _term_matches_text(tv, haystack_role)
            in_body = _term_matches_text(tv, haystack_body)
            in_pkg = _term_matches_text(tv, haystack_pkg)
            if not (in_title or in_path or in_role or in_body or in_pkg):
                continue
            matched_terms += 1
            if in_dirname:
                score += 25
            if in_title:
                score += 15
            if in_path:
                score += 12
            if in_pkg:
                score += 10
            if in_role:
                score += 5
            if in_body:
                body_hits = sum(haystack_body.count(v) for v in tv)
                score += min(15, body_hits * 2 + 2)

        if matched_terms == 0:
            continue

        for line in content.splitlines():
            sline = line.strip()
            if sline and any(
                _term_matches_text(tv, sline.lower())
                for tv in term_variant_groups
            ):
                matching_snippets.append(sline[:180])
                if len(matching_snippets) >= 2:
                    break

        entry = dict(doc)
        entry["score"] = score + (matched_terms * 100)
        entry["matched_terms"] = matched_terms
        entry["total_terms"] = len(raw_terms)
        entry["snippets"] = matching_snippets
        entry["targets"] = brief["targets"]
        entry["files"] = brief["files"]
        results.append(entry)

    results.sort(
        key=lambda r: (-r["matched_terms"], -r["score"], r["relative_path"])
    )
    full_matches = [r for r in results if r["matched_terms"] == len(raw_terms)]
    if full_matches:
        return full_matches[:4] + [
            r for r in results if r["matched_terms"] < len(raw_terms)
        ][: max(0, 4 - len(full_matches))]
    return results[:4]


def lint_wiki_documents(
    source_dirs: Sequence[str | os.PathLike[str]] | None = None,
    fix: bool = False,
) -> dict[str, Any]:
    """Audits wiki documents via `lib.wiki_doc_lint.lint_wiki_documents`."""
    roots = get_all_source_directories() if source_dirs is None else source_dirs
    return wiki_doc_lint.lint_wiki_documents(source_dirs=roots, fix=fix)


class DocsIndexCommand(Command[argparse.Namespace, dict[str, Any]]):
    """Lists all indexed ARCHITECTURE.md, DESIGN.md, AGENTS.md, and operational playbooks."""

    name = "index"
    help = "List all indexed ARCHITECTURE.md, DESIGN.md, AGENTS.md, and operational playbooks"

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--category",
            choices=["all", "architecture", "design", "agents", "playbook"],
            default="all",
            help="Filter by document category",
        )

    def execute(
        self, args: argparse.Namespace, ctx: ExecutionContext
    ) -> CommandResult[dict[str, Any]]:
        del ctx
        return run_docs_index(args)


class DocsSearchCommand(Command[argparse.Namespace, dict[str, Any]]):
    """Searches across all ARCHITECTURE.md, DESIGN.md, AGENTS.md, and operational playbooks."""

    name = "search"
    help = "Search across all ARCHITECTURE.md, DESIGN.md, AGENTS.md, and operational playbooks"

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "query",
            nargs="+",
            help="Search query terms (e.g. 'VideoRecorder', 'push.negotiate', 'RenderThread')",
        )

    def execute(
        self, args: argparse.Namespace, ctx: ExecutionContext
    ) -> CommandResult[dict[str, Any]]:
        del ctx
        return run_docs_search(args)


class DocsLintCommand(Command[argparse.Namespace, dict[str, Any]]):
    """Audits ARCHITECTURE.md, DESIGN.md, and AGENTS.md files for stale locations and broken links."""

    name = "lint"
    help = "Audit ARCHITECTURE.md, DESIGN.md, and AGENTS.md files for stale locations, moved Bazel targets, broken links, and unrouted AGENTS.md files"

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--fix",
            action="store_true",
            help="Automatically fix stale **Location:** headers in-place",
        )

    def execute(
        self, args: argparse.Namespace, ctx: ExecutionContext
    ) -> CommandResult[dict[str, Any]]:
        del ctx
        return run_docs_lint(args)


class DocsTargetCommand(Command[argparse.Namespace, dict[str, Any]]):
    """Resolves a named documentation or playbook target."""

    def __init__(self, target_name: str) -> None:
        self.name = target_name

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--codesearch-url",
            "--cs-url",
            "--url",
            dest="codesearch_url",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Outputs the Code Search web URL instead of local file path",
        )

    def execute(
        self, args: argparse.Namespace, ctx: ExecutionContext
    ) -> CommandResult[dict[str, Any]]:
        del ctx
        return run_doc_target(self.name, args)


class DocsCommand(CommandGroup):
    """Parent command group for `emu-dev-cli docs`."""

    name = "docs"
    help = "Access, search, and lint the Android Emulator codebase wiki and documentation"
    subcommand_dest = "docs_cmd"
    subcommands = (
        DocsIndexCommand(),
        DocsSearchCommand(),
        DocsLintCommand(),
        *(DocsTargetCommand(target_name) for target_name in DOC_TARGETS),
    )

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--codesearch-url",
            "--cs-url",
            "--url",
            dest="codesearch_url",
            action="store_true",
            help="Outputs the Code Search web URL instead of local file path",
        )
        super().configure_parser(parser)


def register_parser(subparsers):
    return DocsCommand().register(subparsers)


def run_docs_index(args) -> CommandResult[dict[str, Any]]:
    json_mode = getattr(args, "json", False)
    category = getattr(args, "category", "all")
    docs_list = discover_wiki_documents()
    if category != "all":
        docs_list = [d for d in docs_list if d["category"] == category]

    if json_mode:
        return print_result(
            {
                "status": "success",
                "action": "docs index",
                "count": len(docs_list),
                "documents": docs_list,
            },
            json_mode=True,
        )

    print(f"Indexed {len(docs_list)} codebase wiki document(s):\n")
    for doc in docs_list:
        role_str = f" ({doc['role']})" if doc["role"] else ""
        print(f"  [{doc['category'].upper()}] {doc['relative_path']}")
        print(f"      {doc['title']}{role_str}")
    return CommandResult.success(
        {"count": len(docs_list), "documents": docs_list},
        action="docs index",
        metadata={META_KEY_ALREADY_RENDERED: True},
    )


def run_docs_search(args) -> CommandResult[dict[str, Any]]:
    json_mode = getattr(args, "json", False)
    query_str = " ".join(args.query)
    results = search_wiki_documents(query_str)

    if json_mode:
        return print_result(
            {
                "status": "success",
                "action": "docs search",
                "query": query_str,
                "count": len(results),
                "results": results,
            },
            json_mode=True,
        )

    if not results:
        print(f"No wiki documents matched query: '{query_str}'")
        return CommandResult.success(
            {"query": query_str, "count": 0, "results": []},
            action="docs search",
            metadata={META_KEY_ALREADY_RENDERED: True},
        )

    print(f"Found {len(results)} wiki document(s) matching '{query_str}':\n")
    for r in results:
        print(f"  • {r['path']}  (score: {r['score']})")
        print(f"    Title: {r['title']}")
        if r.get("targets"):
            print(f"    Targets: {', '.join(r['targets'])}")
        if r.get("files"):
            print(f"    Files: {', '.join(r['files'])}")
        for snip in r.get("snippets", []):
            print(f"      > {snip}")
        print()
    return CommandResult.success(
        {"query": query_str, "count": len(results), "results": results},
        action="docs search",
        metadata={META_KEY_ALREADY_RENDERED: True},
    )


def run_docs_lint(args) -> CommandResult[dict[str, Any]]:
    json_mode = getattr(args, "json", False)
    fix = getattr(args, "fix", False)
    report = lint_wiki_documents(fix=fix)
    issues = report["issues"]

    if json_mode:
        return print_result(
            {
                "status": "success" if not issues else "error",
                "action": "docs lint",
                "files_checked": report["files_checked"],
                "issue_count": len(issues),
                "issues": issues,
                "fixed_files": report["fixed_files"],
            },
            json_mode=True,
            is_error=bool(issues),
        )

    if report["fixed_files"]:
        print(f"Fixed {len(report['fixed_files'])} file(s):")
        for f in report["fixed_files"]:
            print(f"  ✓ {f}")

    if not issues:
        print(
            f"✓ Wiki lint passed: {report['files_checked']} ARCHITECTURE.md/DESIGN.md/AGENTS.md file(s) verified with 0 issues."
        )
        return CommandResult.success(
            report,
            action="docs lint",
            metadata={META_KEY_ALREADY_RENDERED: True},
        )

    print(
        f"✗ Wiki lint found {len(issues)} issue(s) across {report['files_checked']} checked file(s):\n"
    )
    for issue in issues:
        print(f"  • [{issue['kind']}] {issue['file']}: {issue['message']}")
    return CommandResult.failure(
        f"Wiki lint found {len(issues)} issue(s)",
        data=report,
        action="docs lint",
        metadata={META_KEY_ALREADY_RENDERED: True},
    )


def run_doc_target(target_name, args) -> CommandResult[dict[str, Any]]:
    json_mode = getattr(args, "json", False)
    target_info = DOC_TARGETS.get(target_name)
    if not target_info:
        return print_result(
            {
                "status": "error",
                "action": f"docs {target_name}",
                "error_message": f"Unknown doc target '{target_name}'",
                "exit_code": 1,
            },
            json_mode=json_mode,
            is_error=True,
        )

    branch, rel_path = target_info
    use_cs_url = getattr(args, "codesearch_url", False)

    full_doc_path = resolve_doc_file_path(branch, rel_path)
    cs_url = build_codesearch_url(rel_path, branch_name=branch)

    if json_mode:
        return print_result(
            {
                "status": "success",
                "action": f"docs {target_name}",
                "branch": branch,
                "doc_path": full_doc_path,
                "codesearch_url": cs_url,
                "exists_locally": bool(full_doc_path),
            },
            json_mode=True,
        )
    if use_cs_url or not full_doc_path:
        if not full_doc_path and not use_cs_url:
            sys.stderr.write(
                f"⚠️ Local file not found ('{rel_path}'). Falling back to Code Search URL:\n"
            )
        print(cs_url)
    else:
        print(full_doc_path)
    return CommandResult.success(
        {
            "branch": branch,
            "doc_path": full_doc_path,
            "codesearch_url": cs_url,
            "exists_locally": bool(full_doc_path),
        },
        action=f"docs {target_name}",
        metadata={META_KEY_ALREADY_RENDERED: True},
    )


def run_cts_verifier_automation_docs(args):
    return run_doc_target("cts-verifier-automation", args)


def run_emu_dev_cli_development_docs(args):
    return run_doc_target("emu-dev-cli-development", args)
