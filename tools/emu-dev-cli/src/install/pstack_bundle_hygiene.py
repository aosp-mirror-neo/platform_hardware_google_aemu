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
"""Offline-hermetic hygiene validator and tree walker for `pstack` bundles."""

from __future__ import annotations

from collections.abc import Iterator
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
from typing import Any

from install.plugin_bundle import (
    ALLOWED_PLUGIN_JSON_KEYS,
    FIRST_PARTY_SHARED_MANIFEST_RELPATH,
    UPSTREAM_MANIFEST_RELPATH,
    BundleProblem,
)
from install.plugin_bundle_fs import (
    inspect_skills_dir,
    load_skill_bundle_manifests,
    read_json_object_no_follow,
)
from install.pstack_bundle_transform import (  # pylint: disable=unused-import
    ALLOWED_DECLARATIVE_EXTS, ALLOWED_EXTENSIONLESS_NAMES, BINARY_ASSET_EXTS,
    DECLARATIVE_PLUGIN_SUBDIRS, EXPECTED_WRAPPER_SKILL_DIRS,
    FIRST_PARTY_PROVENANCE_MODES, FORBIDDEN_BAZEL_FILENAMES,
    FORBIDDEN_NESTED_MANIFESTS, KEBAB_RE, LINK_RE, MANAGED_AGENT_RELPATHS,
    MAX_ROUTER_SKILL_LINES, MAX_TOPIC_SKILL_LINES, ONE_WAY_LINK_PREFIXES,
    PRINCIPLE_RE, RETIRED_AGENT_TOOLS, UPSTREAM_PROVENANCE_MODES,
    compute_skill_bundle_sha256, derive_skill_tier, is_portable_name,
    is_safe_rel_posix, lf_sha256, parse_frontmatter, validate_shape,
)

_DEPOT_RE = re.compile(r"google3/|configs/users/|//depot/|/google/src/")
_MDC_RE, _MDFMT_RE = re.compile(r"\.mdc\b"), re.compile(r"(?m)^: ")
_BANNED_RE = re.compile(
    r"(?<![A-Za-z])(?:\x6a\x69\x6e\x6a\x75|\x68\x61\x65\x61\x6e|"
    r"\x68\x61\x72\x72\x69\x65\x74|\x6d\x61\x72\x74\x68\x61)(?![A-Za-z])",
    re.I,
)
_SPAN_RE = re.compile(r"(`+)[^\n`]*?\1")
_SKIP_LINKS = tuple("http:// https:// mailto: go/ b/ cl/ ag/ aosp/ "
                    "conversation://".split())
_MIT_LICENSE_RE = re.compile(r"\bMIT\b")


def is_mit_license_text(text: str) -> bool:
    """Returns True when `text` contains a word-bounded `MIT` license token."""
    return bool(_MIT_LICENSE_RE.search(text))


def is_installed_release_copy(plugin_root: Path) -> bool:
    """Returns True when `plugin_root` looks like an installed release copy."""
    raw = Path(plugin_root)
    res = raw.resolve(strict=False)
    parents = res.parents
    if (res.name == "plugin" and len(parents) >= 3 and
            res.parent.name == "harness" and parents[1].name == "lib"):
        rel = parents[2]
        if any(p.exists()
               for p in (parents[1] / "__main__.py", rel / "version.json",
                         rel / "emu-dev-cli", rel / "emu-dev-cli.exe")):
            return True
    pj = read_json_object_no_follow(raw / "plugin.json")
    return (isinstance(pj, dict) and isinstance(pj.get("version"), str) and
            "+" in pj["version"])


def resolve_checkout_plugin_root(plugin_dir: Path | str | None = None) -> Path:
    """Resolves a source-checkout `harness/plugin` root, refusing releases."""
    if plugin_dir is not None:
        root = Path(plugin_dir)
    else:
        here = Path(__file__).resolve()
        if here.parents[1].name != "src":
            raise ValueError(f"Refusing installed release copy: {here}")
        root = here.parents[2] / "harness" / "plugin"
    if is_installed_release_copy(root):
        raise ValueError(f"Refusing installed release copy: {root}")
    return root


def walk_entries(root: Path,
                 *,
                 skip_scripts: bool = False) -> Iterator[tuple[str, Path, str]]:
    """Yields `(rel_posix, path, kind)` without following symlinks."""
    stack = [root]
    while stack:
        cur = stack.pop()
        for ch in sorted(cur.iterdir()):
            if ch.name == "__pycache__":
                continue
            rel = ch.relative_to(root).as_posix()
            if ch.is_symlink():
                yield rel, ch, "symlink"
            elif ch.is_dir():
                if skip_scripts and ch.name == "scripts":
                    continue
                yield rel, ch, "dir"
                stack.append(ch)
            elif ch.is_file():
                yield rel, ch, "file"


def validate_skill_md(
        md_rel: str,
        md_txt: str,
        sd: str,
        expected_name: str,
        mode: str,
        seen: set[str],
        parsed: tuple[dict[str, Any], str] | None = None) -> list[str]:
    """Validates one `skills/<dir>/SKILL.md` frontmatter, slug, and tier cap."""
    errs: list[str] = []
    try:
        fm, body = parsed if parsed is not None else parse_frontmatter(md_txt)
    except ValueError as exc:
        return [f"Invalid frontmatter in {md_rel}: {exc}"]
    nm, desc = fm.get("name"), fm.get("description")
    if (not isinstance(nm, str) or not KEBAB_RE.fullmatch(nm) or
            nm.replace("-", "_") != sd or nm != expected_name):
        errs.append(f"Skill slug mismatch in {md_rel}: {nm!r}")
    elif nm in seen:
        errs.append(f"Duplicate skill name: {nm}")
    else:
        seen.add(nm)
    if (not isinstance(desc, str) or not desc.strip() or len(desc) > 1024 or
            "<" in desc or ">" in desc):
        errs.append(f"Invalid description in {md_rel}")
    if fm.get("disable-model-invocation") is not True or not body.strip():
        errs.append(f"Missing dmi:true or body in {md_rel}")
    tier = derive_skill_tier(md_rel, mode)
    lim = MAX_ROUTER_SKILL_LINES if tier == "wrapper" else MAX_TOPIC_SKILL_LINES
    line_count = len(md_txt.splitlines())
    if tier and line_count > lim:
        errs.append(f"{md_rel} exceeds {tier} limit ({line_count} > {lim} lines)")
    return errs


def _check_agent_tools(rel: str, raw_tools: Any, findings: list[str]) -> None:
    if raw_tools is None:
        return
    if isinstance(raw_tools, str):
        findings.append(f"Invalid tools field in {rel}: must be list")
        if raw_tools in RETIRED_AGENT_TOOLS:
            findings.append(f"Retired tools in {rel}: {[raw_tools]}")
        return
    if not isinstance(raw_tools, list):
        findings.append(f"Invalid tools field in {rel}: must be list")
        return
    if any(not isinstance(t, str) for t in raw_tools):
        findings.append(f"Invalid tools entry in {rel}: non-string element")
    bad = sorted({t for t in raw_tools if isinstance(t, str)} &
                 RETIRED_AGENT_TOOLS)
    if bad:
        findings.append(f"Retired tools in {rel}: {bad}")


def _check_md(ch: Path, rel: str, txt: str, res_root: Path, sk_res: Path,
              findings: list[str], parsed_cache: dict[str, tuple[dict[str, Any],
                                                                 str]]) -> None:
    if _MDC_RE.search(txt):
        findings.append(f"Forbidden .mdc reference in {rel}")
    if _MDFMT_RE.search(txt):
        findings.append(f"Forbidden '^: ' mdformat wrap in {rel}")
    body = txt
    if txt.startswith("---"):
        try:
            fm, body = parse_frontmatter(txt)
            parsed_cache[rel] = (fm, body)
        except ValueError as exc:
            findings.append(f"Invalid frontmatter in {rel}: {exc}")
            fm = {}
        if rel.startswith("agents/"):
            _check_agent_tools(rel, fm.get("tools"), findings)
    in_f, prose = False, []
    for ln in body.splitlines():
        if ln.lstrip().startswith(("```", "~~~")):
            in_f = not in_f
            continue
        if not in_f:
            prose.append(_SPAN_RE.sub("", ln))
    for _, raw_t in LINK_RE.findall("\n".join(prose)):
        t = raw_t.strip().split()[0].split("#", 1)[0].split("?", 1)[0]
        if not t or t.startswith(_SKIP_LINKS):
            continue
        if t.startswith(("/", "file://")):
            findings.append(f"Absolute link in {rel}: {raw_t}")
            continue
        tgt = (ch.parent / t).resolve()
        if not tgt.is_relative_to(res_root) or not tgt.exists():
            findings.append(f"Broken or escaping link in {rel}: {raw_t}")
        elif rel.startswith(ONE_WAY_LINK_PREFIXES) and tgt.is_relative_to(
                sk_res):
            findings.append(f"One-way link violation in {rel}: {raw_t}")


def _record_file_map(label: str,
                     fmap: Any,
                     dst: dict[str, str],
                     findings: list[str],
                     prefix: str | None = None,
                     allowed: frozenset[str] | None = None,
                     disallow: str | None = None) -> bool:
    if not isinstance(fmap, dict):
        findings.append(f"Invalid files map type in {label}")
        return False
    ok = True
    for f_rel, sha in fmap.items():
        if not is_safe_rel_posix(f_rel) or not isinstance(sha, str):
            findings.append(f"Invalid file digest entry in {label}: {f_rel!r}")
            ok = False
            continue
        if disallow and f_rel == disallow:
            findings.append(f"Disallowed file entry in {label}: {f_rel}")
        elif prefix and not f_rel.startswith(prefix):
            findings.append(f"Ownership violation in {label}: {f_rel}")
        elif allowed is not None and f_rel not in allowed:
            findings.append(f"Ownership violation in {label}: {f_rel}")
        if f_rel in dst:
            findings.append(f"Duplicate file entry in {label}: {f_rel}")
            continue
        dst[f_rel] = sha
    return ok


def _audit_manifest_entries(root: Path, raw_b: bytes | None, label: str,
                            modes: frozenset[str], rmap: dict[str, str],
                            entries: tuple[Any, ...], is_upstream: bool,
                            parsed_cache: dict[str, tuple[dict[str, Any], str]],
                            seen: set[str], findings: list[str]) -> None:
    if raw_b is None:
        return
    try:
        doc = json.loads(raw_b.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        findings.append(f"Malformed JSON in {label}: {exc}")
        return
    if not isinstance(doc, dict):
        findings.append(f"Manifest root must be object in {label}")
        return
    sv = doc.get("schema_version")
    if type(sv) is not int or sv != 1:  # pylint: disable=unidiomatic-typecheck
        findings.append(f"Invalid schema_version in {label}: {sv!r}")
    top_files = doc.get("files")
    if top_files is not None:
        _record_file_map(
            label,
            top_files,
            rmap,
            findings,
            prefix="third_party/pstack/" if is_upstream else None,
            allowed=None if is_upstream else MANAGED_AGENT_RELPATHS,
            disallow=UPSTREAM_MANIFEST_RELPATH if is_upstream else None,
        )
    raw_skills = doc.get("skills")
    if not isinstance(raw_skills, list):
        return
    raw_by = {
        s["bundled_snake_dir"]: s
        for s in raw_skills
        if isinstance(s, dict) and isinstance(s.get("bundled_snake_dir"), str)
    }
    for e in entries:
        sd = e.slug.bundled_snake_dir
        if e.provenance_mode not in modes:
            findings.append(f"Invalid provenance for {sd}")
        fmap = (raw_by.get(sd) or {}).get("files")
        if not isinstance(fmap, dict) or not fmap:
            findings.append(f"Missing files map for skill {sd}")
        else:
            valid = _record_file_map(f"{label}:{sd}",
                                     fmap,
                                     rmap,
                                     findings,
                                     prefix=f"skills/{sd}/")
            if valid and e.bundle_sha256 != compute_skill_bundle_sha256(fmap):
                findings.append(f"bundle_sha256 mismatch for skill {sd}")
        md_rel = f"skills/{sd}/SKILL.md"
        md_p = root / md_rel
        if not md_p.is_file() or md_p.is_symlink():
            findings.append(f"Missing {md_rel}")
            continue
        try:
            md_txt = md_p.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            findings.append(f"Non-UTF-8 text in {md_rel}: {exc}")
            continue
        findings.extend(
            validate_skill_md(md_rel, md_txt, sd, e.slug.frontmatter_kebab_name,
                              e.provenance_mode, seen,
                              parsed_cache.get(md_rel)))


def check_pstack_bundle(plugin_root: Path | str) -> dict[str, Any]:
    """Validates a checked-in `harness/plugin` bundle strictly offline."""
    root = Path(plugin_root)
    if is_installed_release_copy(root):
        raise ValueError(f"Refusing to check installed release copy: {root}")
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"Invalid plugin root: {root}")
    findings: list[str] = []
    res_root, sk_res = root.resolve(), (root / "skills").resolve()
    pj = read_json_object_no_follow(root / "plugin.json")
    if isinstance(pj, BundleProblem):
        findings.append(f"Invalid plugin.json: {pj.detail}")
    elif set(pj) - ALLOWED_PLUGIN_JSON_KEYS or "logo" not in pj:
        findings.append(f"Invalid plugin.json keys: {sorted(pj)}")
    lic_p = root / "third_party" / "pstack" / "LICENSE"
    if lic_p.is_symlink() or not lic_p.is_file():
        findings.append("Missing or non-MIT third_party/pstack/LICENSE")
    else:
        try:
            if not is_mit_license_text(lic_p.read_text(encoding="utf-8")):
                findings.append("Missing or non-MIT third_party/pstack/LICENSE")
        except UnicodeDecodeError:
            findings.append("Non-UTF-8 third_party/pstack/LICENSE")
    loaded = load_skill_bundle_manifests(root)
    bundle = loaded.manifest
    if not bundle.upstream.present or not bundle.first_party.present:
        findings.append("Both manifests must exist")
    findings.extend(
        f"Manifest [{p.code}] {p.path}: {p.detail}" for p in bundle.problems)
    checked, managed = 0, set()
    parsed_cache: dict[str, tuple[dict[str, Any], str]] = {}
    decl_pfx = tuple(f"{d}/" for d in DECLARATIVE_PLUGIN_SUBDIRS)
    for rel, ch, kind in walk_entries(root):
        if kind == "symlink":
            findings.append(f"Symlink forbidden: {rel}")
            continue
        if kind == "dir":
            if not is_portable_name(ch.name):
                findings.append(f"Non-portable directory: {rel}")
            continue
        checked += 1
        findings.extend(validate_shape(rel, ch.name, rel.startswith(decl_pfx)))
        if ((rel.startswith("third_party/pstack/") and
             rel != UPSTREAM_MANIFEST_RELPATH) or
            (rel.startswith("skills/") and
             rel != FIRST_PARTY_SHARED_MANIFEST_RELPATH and
             PurePosixPath(rel).parts[1] not in bundle.native_skill_dirs) or
                rel in MANAGED_AGENT_RELPATHS):
            managed.add(rel)
        if ch.suffix.lower() in BINARY_ASSET_EXTS:
            continue
        try:
            txt = ch.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            if rel.startswith(decl_pfx):
                findings.append(f"Non-UTF-8 text in {rel}: {exc}")
            continue
        if _DEPOT_RE.search(txt):
            findings.append(f"Forbidden depot/google3/srcfs token in {rel}")
        if _BANNED_RE.search(txt):
            findings.append(f"Forbidden hardware codename in {rel}")
        if ch.suffix.lower() == ".md":
            _check_md(ch, rel, txt, res_root, sk_res, findings, parsed_cache)
    sk_insp = inspect_skills_dir(root)
    act_dirs = {n for n, k in sk_insp.entries.items() if k == "dir"}
    fp_nm = PurePosixPath(FIRST_PARTY_SHARED_MANIFEST_RELPATH).name
    stray = sorted(
        n for n, k in sk_insp.entries.items() if k == "file" and n != fp_nm)
    if stray:
        findings.append(f"Stray files in skills/: {stray}")
    if (act_dirs - bundle.native_skill_dirs) != bundle.colliding_skill_dirs:
        findings.append("Skill directory set mismatch with parsed manifests")
    if act_dirs & bundle.retired_skill_dirs:
        retired_found = sorted(act_dirs & bundle.retired_skill_dirs)
        findings.append(f"Retired dirs present: {retired_found}")
    rec_up, rec_fp, seen = {}, {}, set()
    _audit_manifest_entries(root, loaded.upstream_raw,
                            UPSTREAM_MANIFEST_RELPATH,
                            UPSTREAM_PROVENANCE_MODES, rec_up,
                            bundle.upstream.entries, True, parsed_cache, seen,
                            findings)
    _audit_manifest_entries(root, loaded.first_party_raw,
                            FIRST_PARTY_SHARED_MANIFEST_RELPATH,
                            FIRST_PARTY_PROVENANCE_MODES, rec_fp,
                            bundle.first_party.entries, False, parsed_cache,
                            seen, findings)
    if set(rec_up) & set(rec_fp):
        findings.append(
            f"Overlapping files: {sorted(set(rec_up) & set(rec_fp))}")
    all_rec = {**rec_up, **rec_fp}
    if set(all_rec) != managed:
        findings.append(f"Managed file bijection mismatch: "
                        f"missing={sorted(set(all_rec) - managed)} "
                        f"extra={sorted(managed - set(all_rec))}")
    for rel in sorted(managed & set(all_rec)):
        fp = root / rel
        if not fp.resolve().is_relative_to(res_root):
            findings.append(f"Escaping managed path: {rel}")
            continue
        raw_bytes = fp.read_bytes()
        digest = (hashlib.sha256(raw_bytes).hexdigest() if fp.suffix.lower()
                  in BINARY_ASSET_EXTS else lf_sha256(raw_bytes))
        if digest != all_rec[rel]:
            findings.append(f"SHA-256 mismatch for {rel}")
    return {
        "ok": not findings,
        "plugin_dir": str(root),
        "checked_files": checked,
        "findings": findings,
    }
