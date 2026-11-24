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
"""Staged, rollback-safe sync for the vendored MIT `pstack` bundle."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import tempfile
from typing import Any

from install.plugin_bundle import (
    FIRST_PARTY_SHARED_MANIFEST_RELPATH,
    UPSTREAM_MANIFEST_RELPATH,
    BundleProblem,
    is_valid_skill_dir_name,
)
from install.plugin_bundle_fs import (
    check_source_dest_aliasing,
    load_skill_bundle_manifests,
    read_json_object_no_follow,
)
from install.pstack_bundle_hygiene import (  # pylint: disable=unused-import
    ALLOWED_DECLARATIVE_EXTS, ALLOWED_EXTENSIONLESS_NAMES, BINARY_ASSET_EXTS,
    DECLARATIVE_PLUGIN_SUBDIRS, EXPECTED_WRAPPER_SKILL_DIRS,
    FIRST_PARTY_PROVENANCE_MODES, FORBIDDEN_BAZEL_FILENAMES,
    FORBIDDEN_NESTED_MANIFESTS, KEBAB_RE, MANAGED_AGENT_RELPATHS,
    MAX_ROUTER_SKILL_LINES, MAX_TOPIC_SKILL_LINES, PRINCIPLE_RE,
    RETIRED_AGENT_TOOLS, UPSTREAM_PROVENANCE_MODES, check_pstack_bundle,
    compute_skill_bundle_sha256, derive_skill_tier, is_installed_release_copy,
    is_portable_name, is_safe_rel_posix, is_mit_license_text, lf_sha256,
    parse_frontmatter, resolve_checkout_plugin_root, validate_shape,
    validate_skill_md, walk_entries,
)
from install.pstack_bundle_transform import (  # pylint: disable=unused-import
    OVERRIDDEN_ADAPT_FILES, transform_files, transform_skill_tree,
)


def _no_symlink_chain(base: Path, segs: tuple[str, ...]) -> Path | None:
    cur = base
    for seg in segs:
        cur = cur / seg
        if cur.is_symlink() or not cur.is_dir():
            return None
    return cur


def _require_real_dir(path: Path, label: str) -> None:
    if path.is_symlink() or not path.is_dir():
        raise ValueError(f"Expected non-symlink directory for {label}: {path}")


def _read_tree(root: Path, *, allow_scripts: bool = False) -> dict[str, bytes]:
    _require_real_dir(root, "source tree")
    out: dict[str, bytes] = {}
    for rel, ch, kind in walk_entries(root, skip_scripts=allow_scripts):
        if kind == "symlink":
            raise ValueError(f"Symlink forbidden in source tree: {rel}")
        if kind == "dir":
            if not is_portable_name(ch.name):
                raise ValueError(f"Non-portable directory: {rel}")
        else:
            errs = validate_shape(rel, ch.name, True)
            if errs:
                raise ValueError("; ".join(errs))
            raw = ch.read_bytes()
            if ch.suffix.lower() not in BINARY_ASSET_EXTS:
                raw = raw.replace(b"\r\n", b"\n")
            out[rel] = raw
    return out


def _skill_rec(up_k: str | None, sn: str, fm: str, mode: str,
               dig: dict[str, str]) -> dict[str, Any]:
    return {
        "upstream_kebab_dir": up_k,
        "bundled_snake_dir": sn,
        "frontmatter_kebab_name": fm,
        "provenance_mode": mode,
        "bundle_sha256": compute_skill_bundle_sha256(dig),
        "files": dig,
    }


def _load_classification(
    u_root: Path,
    p_root: Path,
) -> tuple[dict[str, Any], dict[str, Any], Path]:
    cls = read_json_object_no_follow(u_root / "classification.json")
    if isinstance(cls, BundleProblem):
        raise ValueError(f"Invalid classification.json: {cls.detail}")
    try:
        up_meta, cats = cls["upstream"], cls["categories"]
        if not isinstance(up_meta, dict) or not isinstance(cats, dict):
            raise TypeError("upstream/categories must be mappings")
        raw_g3 = up_meta["google3_path"]
        _ = (up_meta["repo"], up_meta["commit"], up_meta["version"],
             cats["keep"], cats["adapt"], cats["local"], cats["principle"],
             cats["drop"])
    except (KeyError, TypeError) as exc:
        raise ValueError(f"Malformed classification.json: {exc}") from exc
    if not is_safe_rel_posix(raw_g3):
        raise ValueError(f"Unsafe google3_path in classification: {raw_g3!r}")
    segs = tuple(raw_g3.split("/"))
    up_dir = next((d for b in (u_root, *u_root.parents)
                   if (d := _no_symlink_chain(b, segs)) is not None), None)
    if (up_dir is None or (up_dir / "LICENSE").is_symlink() or
            not (up_dir / "LICENSE").is_file()):
        raise ValueError(f"Missing valid upstream pstack/LICENSE: {u_root}")
    up_alias = check_source_dest_aliasing(up_dir, p_root)
    if up_alias is not None:
        raise ValueError(f"Upstream dir aliases plugin root: {up_alias.detail}")
    if (up_dir / "skills").exists() or (up_dir / "skills").is_symlink():
        _require_real_dir(up_dir / "skills", "upstream skills")
    if (u_root / "skills").exists() or (u_root / "skills").is_symlink():
        _require_real_dir(u_root / "skills", "personal skills")
    _require_real_dir(u_root / "agents", "personal agents")
    return up_meta, cats, up_dir


def _validate_categories(
    cats: dict[str, Any]
) -> tuple[list[str], list[str], dict[str, dict[str, Any]], dict[str, dict[
        str, Any]], frozenset[str], dict[str, str]]:
    keep, principles, drop = cats["keep"], cats["principle"], cats["drop"]
    adapt, local = cats["adapt"], cats["local"]
    if (not isinstance(keep, list) or not isinstance(principles, list) or
            not isinstance(drop, (list, dict)) or not isinstance(adapt, dict) or
            not isinstance(local, dict)):
        raise ValueError("Invalid category container type in classification")
    drop_keys = list(drop.keys()) if isinstance(drop, dict) else list(drop)
    for d_key in drop_keys:
        if not isinstance(d_key, str) or not KEBAB_RE.fullmatch(d_key):
            raise ValueError(f"Invalid drop skill key: {d_key!r}")
    smap: dict[str, str] = {}
    for k in keep:
        if not isinstance(k, str) or not KEBAB_RE.fullmatch(k):
            raise ValueError(f"Invalid keep skill key: {k!r}")
        if k in smap:
            raise ValueError(f"Duplicate skill key in classification: {k!r}")
        smap[k] = k.replace("-", "_")
    for bucket, mapping in (("adapt", adapt), ("local", local)):
        for k, spec in mapping.items():
            if not isinstance(k, str) or not KEBAB_RE.fullmatch(k):
                raise ValueError(f"Invalid {bucket} skill key: {k!r}")
            if k in smap:
                raise ValueError(
                    f"Duplicate skill key across categories: {k!r}")
            if (not isinstance(spec, dict) or
                    not isinstance(spec.get("dir"), str) or
                    not isinstance(spec.get("skill_name"), str)):
                raise ValueError(f"Invalid {bucket} spec for {k!r}")
            smap[k] = spec["dir"]
    seen_p: set[str] = set()
    for p in principles:
        if not isinstance(p, str) or not PRINCIPLE_RE.fullmatch(p):
            raise ValueError(f"Invalid principle skill key: {p!r}")
        if p in seen_p:
            raise ValueError(f"Duplicate principle key: {p!r}")
        seen_p.add(p)
    if (any(not is_valid_skill_dir_name(d) for d in smap.values()) or
            len(set(smap.values())) != len(smap)):
        raise ValueError("Invalid or duplicate bundled skill dir name")
    return (list(keep), list(principles), dict(adapt), dict(local),
            frozenset(drop_keys), smap)


def _check_dest_tree_safe(p_root: Path, staged: dict[str, bytes]) -> None:
    p_res = p_root.resolve()
    for sub in ("third_party", "third_party/pstack", "skills", "agents"):
        cand = p_root / sub
        if cand.is_symlink() or (cand.exists() and not cand.is_dir()):
            raise ValueError(f"Unsafe destination directory path: {sub}")
    for rel in sorted(staged):
        if not is_safe_rel_posix(rel):
            raise ValueError(f"Unsafe staged relative path: {rel!r}")
        dst = p_root / rel
        if not dst.resolve(strict=False).is_relative_to(p_res):
            raise ValueError(f"Staged path escapes plugin root: {rel}")
        cur = p_root
        parts = PurePosixPath(rel).parts
        for seg in parts[:-1]:
            cur = cur / seg
            if cur.is_symlink() or (cur.exists() and not cur.is_dir()):
                raise ValueError(
                    f"Unsafe destination parent path: {cur.relative_to(p_root)}"
                )
        if dst.is_symlink() or (dst.exists() and not dst.is_file()):
            raise ValueError(f"Unsafe destination file path: {rel}")


def _commit_staged_bundle(p_root: Path, staged: dict[str, bytes],
                          tracked_old_skills: set[str]) -> None:
    """Writes staged trees and leaves via swap with best-effort rollback."""
    tmp_root = Path(
        tempfile.mkdtemp(prefix=f".{p_root.name}_sync_", dir=p_root.parent))
    stage_dir, bak_dir = tmp_root / "stage", tmp_root / "backup"
    bak_dir.mkdir()
    swapped_dirs: list[tuple[Path, Path | None]] = []
    swapped_files: list[tuple[Path, Path | None]] = []
    rollback_incomplete = False
    try:
        # Materialize all staged files inside `stage_dir` before touching
        # `p_root` (validates disk writeability with zero mutation on fail).
        for rel, data in sorted(staged.items()):
            sp = stage_dir / rel
            sp.parent.mkdir(parents=True, exist_ok=True)
            sp.write_bytes(data)

        def _swap_dir(dst: Path, src: Path | None, tag: str) -> None:
            dst.parent.mkdir(parents=True, exist_ok=True)
            bak: Path | None = None
            if dst.exists():
                bak = bak_dir / tag
                bak.parent.mkdir(parents=True, exist_ok=True)
                os.replace(dst, bak)
            swapped_dirs.append((dst, bak))
            if src is not None:
                os.replace(src, dst)

        new_tp = stage_dir / "third_party" / "pstack"
        _swap_dir(p_root / "third_party" / "pstack",
                  new_tp if new_tp.is_dir() else None, "third_party_pstack")

        st_sk = stage_dir / "skills"
        new_skills = ({d.name for d in st_sk.iterdir() if d.is_dir()}
                      if st_sk.is_dir() else set())
        p_sk = p_root / "skills"
        existing_skills = ({
            d.name for d in p_sk.iterdir()
            if d.is_dir() and not d.is_symlink()
        } if p_sk.is_dir() else set())
        old_skills = existing_skills & tracked_old_skills
        for name in sorted(old_skills | new_skills):
            _swap_dir(p_sk / name,
                      (st_sk / name) if name in new_skills else None,
                      f"skills/{name}")

        for rel in sorted(staged):
            if rel.startswith("third_party/pstack/"):
                continue
            if (rel.startswith("skills/") and
                    rel != FIRST_PARTY_SHARED_MANIFEST_RELPATH):
                continue
            dst = p_root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            bak_f: Path | None = None
            if dst.exists():
                bak_f = bak_dir / "leaves" / rel
                bak_f.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(dst, bak_f)
            swapped_files.append((dst, bak_f))
            os.replace(stage_dir / rel, dst)
    except BaseException:
        for dst, bak_f in reversed(swapped_files):
            try:
                if bak_f is not None and bak_f.exists():
                    os.replace(bak_f, dst)
                elif dst.exists():
                    dst.unlink()
            except OSError:
                rollback_incomplete = True
        for dst, bak in reversed(swapped_dirs):
            try:
                if dst.exists():
                    shutil.rmtree(dst)
                if bak is not None and bak.exists():
                    os.replace(bak, dst)
            except OSError:
                rollback_incomplete = True
        raise
    finally:
        if rollback_incomplete:
            shutil.rmtree(stage_dir, ignore_errors=True)
        else:
            shutil.rmtree(tmp_root, ignore_errors=True)


def sync_pstack_bundle(plugin_root: Path | str,
                       upstream_root: Path | str) -> dict[str, Any]:
    """Stages and swaps vendored `pstack` & first-party shared assets."""
    p_root, u_root = Path(plugin_root), Path(upstream_root)
    if is_installed_release_copy(p_root):
        raise ValueError(f"Refusing to sync into release copy: {p_root}")
    _require_real_dir(p_root, "plugin root")
    if isinstance(read_json_object_no_follow(p_root / "plugin.json"),
                  BundleProblem):
        raise ValueError(f"Missing or invalid plugin.json under {p_root}")
    _require_real_dir(u_root, "upstream root")
    alias = check_source_dest_aliasing(u_root, p_root)
    if alias is not None:
        raise ValueError(f"Upstream root aliases plugin root: {alias.detail}")
    up_meta, cats, up_dir = _load_classification(u_root, p_root)
    keep, principles, adapt, local, dropped, smap = _validate_categories(cats)
    adapt_k = frozenset(adapt)

    # Fail closed on any existing corrupt or invalid manifest BEFORE staging.
    prev = load_skill_bundle_manifests(p_root).manifest
    if prev.fatal or prev.problems:
        details = "; ".join(
            f"[{p.code}] {p.path}: {p.detail}" for p in prev.problems)
        raise ValueError(
            f"Refusing to sync over invalid existing manifest(s): {details}")

    old_up = {e.slug.bundled_snake_dir for e in prev.upstream.entries}
    old_fp = {e.slug.bundled_snake_dir for e in prev.first_party.entries}
    tracked_dirs = (
        old_up | old_fp | prev.first_party.native_skill_dirs
        | prev.retired_skill_dirs
    )
    p_sk = p_root / "skills"
    if p_sk.is_dir() and not p_sk.is_symlink():
        untracked = sorted(
            d.name for d in p_sk.iterdir()
            if d.is_dir() and not d.is_symlink() and d.name not in tracked_dirs
        )
        if untracked:
            raise ValueError(
                f"Refusing to sync with untracked skills/ dir(s): {untracked}. "
                "Add them to native_skill_dirs in "
                "skills/first_party_shared_manifest.json or remove them first.")

    staged: dict[str, bytes] = {}
    up_ent, fp_ent, up_ex, fp_ex = [], [], {}, {}

    def _stage_bytes(
            raw_bytes: dict[str, bytes]) -> tuple[dict[str, str], bool]:
        text_in: dict[str, str] = {}
        dig: dict[str, str] = {}
        for rel, b in sorted(raw_bytes.items()):
            if PurePosixPath(rel).suffix.lower() in BINARY_ASSET_EXTS:
                staged[rel] = b
                dig[rel] = hashlib.sha256(b).hexdigest()
            else:
                try:
                    text_in[rel] = b.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise ValueError(
                        f"Non-UTF-8 text in {rel}: {exc}") from exc
        tx, adapted = transform_files(text_in, smap, adapt_k, dropped)
        for rel, body in sorted(tx.items()):
            data = body.encode("utf-8")
            staged[rel] = data
            dig[rel] = lf_sha256(data)
        return dict(sorted(dig.items())), adapted

    for k in sorted(keep):
        sn = smap[k]
        raw_b = {
            f"skills/{sn}/{r}": b
            for r, b in _read_tree(up_dir / "skills" /
                                   k, allow_scripts=True).items()
        }
        dig, adapted = _stage_bytes(raw_b)
        mode = "upstream_path_adapted" if adapted else "upstream_verbatim"
        up_ent.append(_skill_rec(k, sn, k, mode, dig))
    for k, spec in sorted(adapt.items()):
        sn = spec["dir"]
        raw_b: dict[str, bytes] = {}
        skip = OVERRIDDEN_ADAPT_FILES.get(k, frozenset())
        for r, b in _read_tree(up_dir / "skills" / k,
                               allow_scripts=True).items():
            if r == "SKILL.md":
                ref = f"third_party/pstack/references/upstream-{k}-skill.md"
                up_ex.update(_stage_bytes({ref: b})[0])
            elif r not in skip and not r.startswith("references/sources/"):
                raw_b[f"skills/{sn}/{r}"] = b
        for r, b in _read_tree(u_root / "skills" / sn).items():
            raw_b[f"skills/{sn}/{r}"] = b
        up_ent.append(
            _skill_rec(k, sn, spec["skill_name"], "aemu_adapted",
                       _stage_bytes(raw_b)[0]))
    for spec in (local[k] for k in sorted(local)):
        sn = spec["dir"]
        raw_b = {
            f"skills/{sn}/{r}": b
            for r, b in _read_tree(u_root / "skills" / sn).items()
        }
        fp_ent.append(
            _skill_rec(None, sn, spec["skill_name"], "aemu_first_party_shared",
                       _stage_bytes(raw_b)[0]))
    for p in sorted(principles):
        pf = _read_tree(up_dir / "skills" / p)
        if "SKILL.md" not in pf:
            raise ValueError(f"Principle missing SKILL.md: {p}")
        p_rel = f"third_party/pstack/principles/{p}.md"
        up_ex.update(_stage_bytes({p_rel: pf["SKILL.md"]})[0])
    lic = (up_dir / "LICENSE").read_bytes().replace(b"\r\n", b"\n")
    try:
        lic_txt = lic.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(
            f"Non-UTF-8 text in third_party/pstack/LICENSE: {exc}") from exc
    if not is_mit_license_text(lic_txt):
        raise ValueError(
            "Upstream LICENSE is not MIT (missing word-bounded 'MIT' token)")
    staged["third_party/pstack/LICENSE"] = lic
    up_ex["third_party/pstack/LICENSE"] = lf_sha256(lic)
    for sp, dst, bkt in (
        (u_root / "runtime.md", "third_party/pstack/runtime.md", up_ex),
        (u_root / "agents" / "pstack_pro.md", "agents/aemu-pstack-pro.md",
         fp_ex),
        (u_root / "agents" / "pstack_fast.md", "agents/aemu-pstack-fast.md",
         fp_ex),
    ):
        if sp.is_symlink() or not sp.is_file():
            raise ValueError(f"Missing required source file: {sp}")
        bkt.update(
            _stage_bytes({dst: sp.read_bytes().replace(b"\r\n", b"\n")})[0])

    # Pre-validate all staged SKILL.md files before mutating `p_root`.
    seen_names: set[str] = set()
    for ent in up_ent + fp_ent:
        md_rel = f"skills/{ent['bundled_snake_dir']}/SKILL.md"
        if md_rel not in staged:
            raise ValueError(f"Missing required {md_rel}")
        errs = validate_skill_md(md_rel, staged[md_rel].decode("utf-8"),
                                 ent["bundled_snake_dir"],
                                 ent["frontmatter_kebab_name"],
                                 ent["provenance_mode"], seen_names)
        if errs:
            raise ValueError("; ".join(errs))

    up_ent.sort(key=lambda e: e["bundled_snake_dir"])
    fp_ent.sort(key=lambda e: e["bundled_snake_dir"])
    new_up = {e["bundled_snake_dir"] for e in up_ent}
    new_fp = {e["bundled_snake_dir"] for e in fp_ent}
    active_all = new_up | new_fp
    up_ret = sorted((set(prev.upstream.retired_skill_dirs) |
                     (old_up - new_up)) - active_all)
    fp_ret = sorted((set(prev.first_party.retired_skill_dirs) |
                     (old_fp - new_fp)) - active_all)
    native = sorted(prev.first_party.native_skill_dirs - active_all)
    up_doc = {
        "schema_version": 1,
        "upstream": {
            "repo": up_meta["repo"],
            "commit": up_meta["commit"],
            "version": up_meta["version"],
            "license": "MIT",
        },
        "skills": up_ent,
        "retired_skill_dirs": up_ret,
        "files": dict(sorted(up_ex.items())),
    }
    fp_doc = {
        "schema_version": 1,
        "skills": fp_ent,
        "native_skill_dirs": native,
        "retired_skill_dirs": fp_ret,
        "files": dict(sorted(fp_ex.items())),
    }
    for m_rel, doc in ((UPSTREAM_MANIFEST_RELPATH, up_doc),
                       (FIRST_PARTY_SHARED_MANIFEST_RELPATH, fp_doc)):
        staged[m_rel] = (json.dumps(doc, indent=2, ensure_ascii=False) +
                         "\n").encode("utf-8")

    _check_dest_tree_safe(p_root, staged)
    _commit_staged_bundle(
        p_root, staged, old_up | old_fp | set(prev.retired_skill_dirs))
    return {
        "plugin_dir": str(p_root),
        "skills_count": len(up_ent) + len(fp_ent),
        "principles_count": len(principles),
        "retired_skill_dirs": sorted(set(up_ret) | set(fp_ret)),
        "written_files": len(staged),
    }
