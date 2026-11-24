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
"""Pure constants, YAML frontmatter, digests, and transforms for `pstack`."""

from __future__ import annotations

from collections.abc import Mapping
import hashlib
from pathlib import PurePosixPath
import re
from typing import Any

import yaml

DECLARATIVE_PLUGIN_SUBDIRS: tuple[str, ...] = (
    "skills",
    "agents",
    "rules",
    "third_party",
)
# Excludes .py/.sh/.ts under DECLARATIVE_PLUGIN_SUBDIRS: _render_plugin_file
# rewrites/chmods .py files, and architecture_ratchet_test.py scans every
# non-test .py under tools/emu-dev-cli/.
ALLOWED_DECLARATIVE_EXTS: frozenset[str] = frozenset(
    ".md .json .tsv .txt .svg .png".split())
BINARY_ASSET_EXTS: frozenset[str] = frozenset({".png"})
ALLOWED_EXTENSIONLESS_NAMES: frozenset[str] = frozenset({"LICENSE"})
FORBIDDEN_NESTED_MANIFESTS: frozenset[str] = frozenset(
    "plugin.json hooks.json mcp_config.json libs_catalog.json".split())
FORBIDDEN_BAZEL_FILENAMES: frozenset[str] = frozenset(
    "BUILD BUILD.bazel WORKSPACE WORKSPACE.bazel MODULE.bazel REPO.bazel".split(
    ))
MAX_ROUTER_SKILL_LINES: int = 99
MAX_TOPIC_SKILL_LINES: int = 499
EXPECTED_WRAPPER_SKILL_DIRS: frozenset[str] = frozenset(
    "how no_comments poteto_mode pstack_swarm state_scan statechart why".split(
    ))
UPSTREAM_PROVENANCE_MODES: frozenset[str] = frozenset(
    "upstream_verbatim upstream_path_adapted aemu_adapted".split())
FIRST_PARTY_PROVENANCE_MODES: frozenset[str] = frozenset(
    {"aemu_first_party_shared"})
RETIRED_AGENT_TOOLS: frozenset[str] = frozenset(
    ("view_file write_to_file replace_file_content multi_replace_file_content "
     "grep_search find_by_name list_dir manage_subagents command_status "
     "send_command_input").split())
ONE_WAY_LINK_PREFIXES: tuple[str, ...] = (
    "agents/",
    "rules/",
    "third_party/pstack/",
)
MANAGED_AGENT_RELPATHS: frozenset[str] = frozenset({
    "agents/aemu-pstack-pro.md",
    "agents/aemu-pstack-fast.md",
})
KEBAB_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*", re.ASCII)
PRINCIPLE_RE = re.compile(r"principle-[a-z0-9]+(?:-[a-z0-9]+)*", re.ASCII)
LINK_RE = re.compile(r"\[([^\]]*)\]\(([^)]+)\)")
_PORTABLE_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*", re.ASCII)
_WIN_RES = frozenset("CON PRN AUX NUL".split()) | frozenset(
    f"{p}{i}" for p in ("COM", "LPT") for i in range(1, 10))

_GS = r"/google/src/(?:cloud|files/head/depot)/(?:<user>/<workspace>/)?"
_TEXT_REWRITES: tuple[tuple[str, str], ...] = (
    (r"(?<!aemu-)\bpstack-(pro|fast)\b", r"aemu-pstack-\1"),
    (r"(?:~/\.cursor/rules/)?pstack-models\.mdc",
     "third_party/pstack/runtime.md"),
    (r"\.mdc\b", "-rule"),
    (_GS + r"configs/users/[^/\s`'\"]+/_agents/plugins/pstack/runtime\.md",
     "${PLUGIN_ROOT}/third_party/pstack/runtime.md"),
    (_GS + r"configs/users/[^/\s`'\"]+/_agents/plugins/pstack",
     "${PLUGIN_ROOT}"),
    (_GS + r"google3/third_party/cursor_plugins/pstack/skills",
     "${PLUGIN_ROOT}/skills"),
    (_GS + r"google3/third_party/cursor_plugins/cursor_team_kit/skills",
     "cursor-team-kit-skills"),
    (r"/google/src/(?:head|files/head)/depot/google3/\S*/"
     r"(gerrilla\.py|check-state-scan)", r"\1"),
    (r"/google/src/files/head/depot/(?:google3|\.\.\.)", "${PLUGIN_ROOT}"),
    (r"/google/src/cloud/(?:\$USER/)?", "<citc-workspace>/"),
    (r"/google/src/", "<depot-src>/"),
    (r"configs/users/[^/\s`'\"]+/_agents/(?:rules/)?", "_agents/"),
    (r"google3/third_party/cursor_plugins/cursor_team_kit/skills/"
     r"([^/\s)]+)/SKILL\.md", r"cursor-team-kit/\1"),
    (r"google3/(?:prototypes/projects/|third_party/cursor_plugins/)?",
     "<monorepo>/"),
    (r"//depot/", "<depot>/"),
    (r"<PSTACK_PLUGIN_DIR>/runtime\.md", "third_party/pstack/runtime.md"),
    (r"<PSTACK_PLUGIN_DIR>/", "${PLUGIN_ROOT}/"),
    (r"<PSTACK_UPSTREAM_SKILLS_DIR>/principle-([a-z0-9<>-]+)/SKILL\.md",
     r"third_party/pstack/principles/principle-\1.md"),
    (r"<PSTACK_UPSTREAM_SKILLS_DIR>/poteto-mode/SKILL\.md",
     "third_party/pstack/references/upstream-poteto-mode-skill.md"),
    (r"<PSTACK_UPSTREAM_SKILLS_DIR>/poteto-mode/playbooks/",
     "skills/poteto_mode/playbooks/"),
    (r"<PSTACK_UPSTREAM_SKILLS_DIR>/", "skills/"),
    (r"skills/poteto-mode/", "skills/poteto_mode/"),
    (r"\[PR #123\]\(url\)", "`[PR #123](url)`"),
)
_AGENT_DUAL_ROOT_RE = re.compile(
    r"Before taking action, read `runtime\.md`\n"
    r"    via dual-root resolution:\n"
    r"    -   `\$\{PLUGIN_ROOT\}/third_party/pstack/runtime\.md`\n"
    r"        when a CitC workspace is active in "
    r"`<google_user_information>`\.\n"
    r"    -   `\$\{PLUGIN_ROOT\}/third_party/pstack/runtime\.md`\n"
    r"        otherwise \(standalone Android / GoB workspaces such as "
    r"`studio-main` and\n"
    r"        `qball`\)\.",)
_AGENT_REWRITES: tuple[tuple[str, str], ...] = (
    (r"for the personal `pstack` Jetski plugin",
     "for the vendored `pstack` bundle inside `aemu-harness`"),)
OVERRIDDEN_ADAPT_FILES: dict[str, frozenset[str]] = {
    "poteto-mode":
        frozenset("playbooks/opening-a-pr.md playbooks/babysit.md "
                  "playbooks/shipping.md playbooks/worktree-cleanup.md "
                  "references/bugbot-triage.md".split()),
    "why":
        frozenset({"references/source-playbook.md"}),
}


class _UniqueYamlLoader(yaml.SafeLoader):
    """YAML SafeLoader that rejects duplicate mapping keys."""


def _unique_mapping(loader: yaml.SafeLoader,
                    node: yaml.MappingNode,
                    deep: bool = False) -> dict[Any, Any]:
    seen: set[Any] = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in seen:
            raise ValueError(f"Duplicate frontmatter key: {key!r}")
        seen.add(key)
    return loader.construct_mapping(node, deep=deep)


_UniqueYamlLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _unique_mapping)


def lf_sha256(data: bytes) -> str:
    """Computes SHA-256 over `data` after CRLF -> LF normalization."""
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


def compute_skill_bundle_sha256(file_digests: Mapping[str, str]) -> str:
    """Computes aggregate SHA-256 from sorted `rel_path:sha256` entries."""
    body = "".join(f"{k}:{v}\n" for k, v in sorted(file_digests.items()))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def derive_skill_tier(rel_path: str, provenance_mode: str) -> str | None:
    """Returns `'wrapper'`, `'topic'`, or `None` for a bundle-relative path."""
    parts = PurePosixPath(rel_path).parts
    if len(parts) == 3 and parts[0] == "skills" and parts[2] == "SKILL.md":
        if provenance_mode in ("aemu_adapted", "aemu_first_party_shared"):
            return "wrapper"
        if provenance_mode in ("upstream_verbatim", "upstream_path_adapted"):
            return "topic"
    return None


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Parses YAML frontmatter rejecting duplicate keys and non-mappings."""
    lines = text.replace("\r\n", "\n").splitlines()
    if not lines or lines[0].strip() != "---":
        raise ValueError("Missing opening '---' YAML frontmatter delimiter")
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"),
               None)
    if end is None:
        raise ValueError("Missing closing '---' YAML frontmatter delimiter")
    try:
        parsed = yaml.load("\n".join(lines[1:end]), Loader=_UniqueYamlLoader)
    except yaml.YAMLError as exc:
        raise ValueError(f"Invalid YAML frontmatter: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("YAML frontmatter must be a mapping")
    return parsed, "\n".join(lines[end + 1:])


def is_portable_name(name: str) -> bool:
    """Returns True iff `name` is portable across Linux, macOS, and Windows."""
    return (bool(_PORTABLE_RE.fullmatch(name)) and not name.endswith(".") and
            name.split(".", 1)[0].upper() not in _WIN_RES)


def is_safe_rel_posix(raw: Any) -> bool:
    """Returns True iff `raw` is a clean relative POSIX path without `..`."""
    if not isinstance(raw,
                      str) or not raw or "\\" in raw or raw.startswith("/"):
        return False
    segs = raw.split("/")
    return (not PurePosixPath(raw).is_absolute() and
            all(s not in ("", ".", "..") for s in segs))


def validate_shape(rel: str, name: str, is_decl: bool) -> list[str]:
    """Checks portable name, Bazel filenames, extension allowlist, manifests."""
    errs: list[str] = []
    if not is_portable_name(name):
        errs.append(f"Non-portable filename: {rel}")
    if name in FORBIDDEN_BAZEL_FILENAMES:
        errs.append(f"Forbidden Bazel file: {rel}")
    ext = PurePosixPath(name).suffix.lower()
    if (is_decl and ext not in ALLOWED_DECLARATIVE_EXTS and
            name not in ALLOWED_EXTENSIONLESS_NAMES):
        errs.append(f"Disallowed declarative extension: {rel}")
    if (rel.startswith(("skills/", "third_party/")) and
            name in FORBIDDEN_NESTED_MANIFESTS):
        errs.append(f"Forbidden nested manifest: {rel}")
    return errs


def _rewrite_link(m: re.Match[str], rel: str, smap: Mapping[str, str],
                  adapt_k: frozenset[str], dropped: frozenset[str]) -> str:
    parts = PurePosixPath(rel).parts
    up = "../" * (len(parts) - 1)
    cur = parts[1] if len(parts) >= 2 and parts[0] == "skills" else ""
    lbl, raw = m.group(1), m.group(2).strip()
    tgt, _, frag = raw.partition("#")
    sfx = f"#{frag}" if frag else ""
    m_up = re.fullmatch(
        r"google3/third_party/cursor_plugins/pstack/skills/([^/]+)/(.+)", tgt)
    if m_up:
        sk, rest = m_up.group(1), m_up.group(2)
        if sk in adapt_k and rest == "SKILL.md":
            return (f"[{lbl}]({up}third_party/pstack/references/"
                    f"upstream-{sk}-skill.md{sfx})")
        if rest.startswith("references/") and smap.get(sk) == cur:
            return f"[{lbl}]({rest}{sfx})"
        dst_sk = smap.get(sk, sk.replace("-", "_"))
        return f"[{lbl}]({up}skills/{dst_sk}/{rest}{sfx})"
    if tgt.startswith(("google3/", "../../docs/")):
        return lbl
    if rel == "third_party/pstack/runtime.md":
        rt = {
            "README.md": "../../README.md",
            "agents/pstack_pro.md": "../../agents/aemu-pstack-pro.md",
            "agents/pstack_fast.md": "../../agents/aemu-pstack-fast.md",
        }
        if tgt in rt:
            return f"[{lbl}]({rt[tgt]}{sfx})"
        if tgt.startswith("skills/"):
            return f"`{raw}`"
    if rel.startswith("third_party/pstack/principles/"):
        mp = re.fullmatch(r"\.\./(principle-[^/]+)/SKILL\.md", tgt)
        return (f"[{lbl}](./{mp.group(1)}.md{sfx})" if mp else
                (lbl if tgt.startswith("../") else m.group(0)))
    if tgt.endswith("/runtime.md") and rel.startswith("skills/"):
        return f"[{lbl}]({up}third_party/pstack/runtime.md{sfx})"
    mr = re.fullmatch(r"\.\./([^/]+)/(.+)", tgt)
    if mr and rel.startswith("skills/"):
        sk, rest = mr.group(1), mr.group(2)
        dst_sk = smap.get(sk, sk.replace("-", "_"))
        return lbl if sk in dropped else f"[{lbl}](../{dst_sk}/{rest}{sfx})"
    if (rel.startswith(ONE_WAY_LINK_PREFIXES) and tgt.startswith(
        ("skills/", "../skills/"))):
        return f"`{raw}`"
    return m.group(0)


def _enforce_dmi(text: str) -> str:
    lines = text.splitlines()
    end = (next((i for i in range(1, len(lines)) if lines[i].strip() == "---"),
                None) if lines and lines[0].strip() == "---" else None)
    if end is None:
        return text
    dmi = next((i for i in range(1, end)
                if lines[i].startswith("disable-model-invocation:")), None)
    if dmi is not None:
        lines[dmi] = "disable-model-invocation: true"
    else:
        lines.insert(end, "disable-model-invocation: true")
    return "\n".join(lines) + "\n"


def transform_files(
    source_files: Mapping[str, str],
    smap: Mapping[str, str],
    adapt_k: frozenset[str],
    dropped: frozenset[str],
) -> tuple[dict[str, str], bool]:
    """Transforms text files and reports whether prose/links changed."""
    out: dict[str, str] = {}
    path_adapted = False
    for rel in sorted(source_files):
        parts = PurePosixPath(rel).parts
        if "scripts" in parts:
            continue
        orig = source_files[rel].replace("\r\n", "\n")
        text = orig
        if rel.lower().endswith(".md"):
            text = LINK_RE.sub(
                lambda m: _rewrite_link(m, rel, smap, adapt_k, dropped), text)
            for pat, repl in _TEXT_REWRITES:
                text = re.sub(pat, repl, text)
            if rel in MANAGED_AGENT_RELPATHS:
                for pat, repl in _AGENT_REWRITES:
                    text = re.sub(pat, repl, text)
                text = _AGENT_DUAL_ROOT_RE.sub(
                    "Before taking action, read\n"
                    "    `${PLUGIN_ROOT}/third_party/pstack/runtime.md`.",
                    text,
                )
            if text != orig:
                path_adapted = True
            if (len(parts) == 3 and parts[0] == "skills" and
                    parts[2] == "SKILL.md"):
                text = _enforce_dmi(text)
        out[rel] = text
    return out, path_adapted


def transform_skill_tree(
        source_files: Mapping[str, str],
        provenance_mode: str,
        *,
        skill_dir_map: Mapping[str, str] | None = None,
        adapt_kebabs: frozenset[str] = frozenset(),
        dropped_skills: frozenset[str] = frozenset(),
) -> dict[str, str]:
    """Pure table-driven vendoring transform over bundle-relative files."""
    del provenance_mode
    out, _ = transform_files(source_files, skill_dir_map or {}, adapt_kebabs,
                             dropped_skills)
    return out
