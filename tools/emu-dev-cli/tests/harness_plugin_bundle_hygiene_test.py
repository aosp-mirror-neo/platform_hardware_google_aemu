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
"""Hygiene, manifest integrity, packaging, and install tests for pstack."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

# Start from non-dereferencing .runfiles root, then dereference the leaf file so
# Bazel runfiles symlinks and synthetic __init__.py stubs are bypassed cleanly.
REPO_ROOT: Path = Path(__file__).absolute().parents[1]
REAL_SRC_DIR: Path = (REPO_ROOT / "src" / "__main__.py").resolve().parent
_SRC_DIR: str = str(REAL_SRC_DIR)
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from commands.harness.plugin_installer import (
    install_harness_plugin,)
from install.installer import (
    _load_fresh_plugin_installer_module,
    copy_src_to_release_lib,
)
from install.plugin_bundle import (
    FIRST_PARTY_SHARED_MANIFEST_RELPATH,
    UPSTREAM_MANIFEST_RELPATH,
)
from install.plugin_bundle_fs import load_skill_bundle_manifests
from install.pstack_bundle_sync import (
    EXPECTED_WRAPPER_SKILL_DIRS,
    FIRST_PARTY_PROVENANCE_MODES,
    MAX_ROUTER_SKILL_LINES,
    RETIRED_AGENT_TOOLS,
    UPSTREAM_PROVENANCE_MODES,
    check_pstack_bundle,
    compute_skill_bundle_sha256,
    derive_skill_tier,
    lf_sha256,
    parse_frontmatter,
)
from testlib.plugin_bundle_fixtures import (
    can_create_symlinks,
    diff_snapshots,
    snapshot_tree,
)

REAL_PLUGIN_DIR: Path = (REPO_ROOT / "harness" / "plugin" /
                         "plugin.json").resolve().parent
DROPPED_SKILLS: frozenset[str] = frozenset({
    "ketchup-video",
    "ketchup_video",
    "make-bot-ui",
    "make_bot_ui",
    "setup-pstack",
    "setup_pstack",
})


class HarnessPluginBundleHygieneTest(unittest.TestCase):
    """Validates the real checked-in `harness/plugin/` vendored pstack tree."""

    def test_real_manifests_closed_inventory_and_bidirectional_equality(
            self) -> None:
        loaded = load_skill_bundle_manifests(REAL_PLUGIN_DIR)
        bundle = loaded.manifest
        self.assertTrue(bundle.upstream.present)
        self.assertTrue(bundle.first_party.present)
        self.assertFalse(bundle.fatal)
        self.assertEqual(bundle.problems, ())

        # Closed inventory: 31 MIT + 1 first-party = 32 skills, 24 principles.
        self.assertEqual(len(bundle.upstream.entries), 31)
        self.assertEqual(len(bundle.first_party.entries), 1)
        self.assertEqual(len(bundle.colliding_skill_dirs), 32)
        self.assertEqual(bundle.first_party_shared_skill_dirs, {"state_scan"})

        # Pairwise disjointness across upstream, first-party shared, native.
        self.assertEqual(
            bundle.upstream_skill_dirs & bundle.first_party_shared_skill_dirs,
            frozenset(),
        )
        self.assertEqual(
            bundle.colliding_skill_dirs & bundle.native_skill_dirs,
            frozenset(),
        )
        self.assertEqual(
            bundle.active_skill_dirs & bundle.retired_skill_dirs,
            frozenset(),
        )

        # Bidirectional set equality with harness/plugin/skills/ minus native.
        actual_skill_dirs = {
            p.name
            for p in (REAL_PLUGIN_DIR / "skills").iterdir()
            if p.is_dir()
        }
        self.assertEqual(
            actual_skill_dirs - bundle.native_skill_dirs,
            bundle.colliding_skill_dirs,
        )
        self.assertFalse(actual_skill_dirs & DROPPED_SKILLS)
        self.assertFalse(actual_skill_dirs & bundle.retired_skill_dirs)

        # 7 wrapper routers (6 MIT aemu_adapted + state_scan) + 25 MIT topics.
        wrappers: set[str] = set()
        topics: set[str] = set()
        seen_names: set[str] = set()
        all_entries = list(bundle.upstream.entries) + list(
            bundle.first_party.entries)
        for entry in all_entries:
            sd = entry.slug.bundled_snake_dir
            md_rel = f"skills/{sd}/SKILL.md"
            md_path = REAL_PLUGIN_DIR / md_rel
            self.assertTrue(md_path.is_file(), msg=md_rel)
            txt = md_path.read_text(encoding="utf-8")
            fm, _ = parse_frontmatter(txt)
            self.assertEqual(fm["name"], entry.slug.frontmatter_kebab_name)
            self.assertEqual(fm["name"].replace("-", "_"), sd)
            self.assertNotIn(fm["name"], seen_names)
            seen_names.add(fm["name"])
            tier = derive_skill_tier(md_rel, entry.provenance_mode)
            if tier == "wrapper":
                wrappers.add(sd)
                self.assertLessEqual(len(txt.splitlines()),
                                     MAX_ROUTER_SKILL_LINES,
                                     msg=md_rel)
                if sd in ("statechart", "state_scan"):
                    self.assertLessEqual(len(txt.splitlines()), 85, msg=md_rel)
            else:
                self.assertEqual(tier, "topic", msg=md_rel)
                topics.add(sd)
        self.assertEqual(wrappers, EXPECTED_WRAPPER_SKILL_DIRS)
        self.assertEqual(len(topics), 25)
        self.assertEqual(len(seen_names), 32)

        # Exactly 24 vendored MIT principle-*.md files.
        principles_dir = REAL_PLUGIN_DIR / "third_party" / "pstack" / "principles"
        principle_files = sorted(p.name for p in principles_dir.glob("*.md"))
        self.assertEqual(len(principle_files), 24)
        self.assertTrue(
            all(name.startswith("principle-") for name in principle_files))

    def test_recorded_digests_verified_from_checked_in_bytes_lf_safe(
            self) -> None:
        # Recompute LF-safe SHA-256 directly from checked-in bytes without
        # regenerating or golden-comparing against a fresh sync.
        for rel, allowed_modes in (
            (UPSTREAM_MANIFEST_RELPATH, UPSTREAM_PROVENANCE_MODES),
            (FIRST_PARTY_SHARED_MANIFEST_RELPATH, FIRST_PARTY_PROVENANCE_MODES),
        ):
            doc = json.loads(
                (REAL_PLUGIN_DIR / rel).read_text(encoding="utf-8"))
            self.assertEqual(doc["schema_version"], 1)
            for f_rel, expected_sha in (doc.get("files") or {}).items():
                raw = (REAL_PLUGIN_DIR / f_rel).read_bytes()
                self.assertEqual(lf_sha256(raw), expected_sha, msg=f_rel)
                # CRLF normalization yields the identical digest.
                crlf = raw.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
                self.assertEqual(lf_sha256(crlf), expected_sha, msg=f_rel)
            for skill in doc.get("skills") or ():
                self.assertIn(skill["provenance_mode"], allowed_modes)
                fmap = skill["files"]
                self.assertTrue(fmap)
                self.assertEqual(
                    skill["bundle_sha256"],
                    compute_skill_bundle_sha256(fmap),
                    msg=skill["bundled_snake_dir"],
                )
                for f_rel, expected_sha in fmap.items():
                    raw = (REAL_PLUGIN_DIR / f_rel).read_bytes()
                    self.assertEqual(lf_sha256(raw), expected_sha, msg=f_rel)

    def test_shared_validator_zero_findings_and_agent_rule_hygiene(
            self) -> None:
        report = check_pstack_bundle(REAL_PLUGIN_DIR)
        self.assertTrue(report["ok"], msg=str(report["findings"]))
        self.assertEqual(report["findings"], [])
        self.assertGreaterEqual(report["checked_files"], 130)

        # All 5 agent definitions exist and use zero retired tool names.
        for agent_name in (
                "aemu-harness-orchestrator.md",
                "aemu-code-reviewer.md",
                "aemu-flake-hunter.md",
                "aemu-pstack-pro.md",
                "aemu-pstack-fast.md",
        ):
            agent_path = REAL_PLUGIN_DIR / "agents" / agent_name
            self.assertTrue(agent_path.is_file(), msg=agent_name)
            fm, _ = parse_frontmatter(agent_path.read_text(encoding="utf-8"))
            self.assertFalse(
                set(fm.get("tools") or []) & RETIRED_AGENT_TOOLS,
                msg=agent_name,
            )

        # rules/AGENTS.md scopes Semantic Commits vs STUDIO_BRACKET.
        rules_txt = (REAL_PLUGIN_DIR / "rules" /
                     "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("STUDIO_BRACKET", rules_txt)
        self.assertIn("hardware/generic/goldfish", rules_txt)
        self.assertIn("tools/adt/idea", rules_txt)

    def test_real_bundle_temp_installs_bundle_omit_and_probe(self) -> None:
        manifest = load_skill_bundle_manifests(REAL_PLUGIN_DIR).manifest
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            dest_bundle = base / "m_bundle" / "plugins" / "aemu-harness"
            dest_omit = base / "m_omit" / "plugins" / "aemu-harness"
            dest_probe_no_sib = base / "p_no_sib" / "plugins" / "aemu-harness"
            dest_probe_sib = base / "p_sib" / "plugins" / "aemu-harness"

            rep_b = install_harness_plugin(
                target_dir=dest_bundle,
                source_plugin_dir=REAL_PLUGIN_DIR,
                cli_command="emu-dev-cli",
                pstack_skills="bundle",
            )
            rep_o = install_harness_plugin(
                target_dir=dest_omit,
                source_plugin_dir=REAL_PLUGIN_DIR,
                cli_command="emu-dev-cli",
                pstack_skills="omit",
            )
            rep_p0 = install_harness_plugin(
                target_dir=dest_probe_no_sib,
                source_plugin_dir=REAL_PLUGIN_DIR,
                cli_command="emu-dev-cli",
            )
            self.assertTrue(rep_b["installed"], msg=str(rep_b))
            self.assertTrue(rep_o["installed"], msg=str(rep_o))
            self.assertTrue(rep_p0["installed"], msg=str(rep_p0))
            self.assertEqual(rep_p0["pstack_skills"]["effective_mode"],
                             "bundle")

            # Sibling pstack link (or dir fallback) switches probe to omit.
            sib_path = dest_probe_sib.parent / "pstack"
            sib_path.parent.mkdir(parents=True, exist_ok=True)
            if can_create_symlinks():
                sib_target = base / "sibling_pstack_target"
                sib_target.mkdir(parents=True)
                (sib_target / "plugin.json").write_text('{"name":"pstack"}\n',
                                                        encoding="utf-8")
                os.symlink(sib_target, sib_path)
            else:
                sib_path.mkdir(parents=True)
                (sib_path / "plugin.json").write_text('{"name":"pstack"}\n',
                                                      encoding="utf-8")
            rep_p1 = install_harness_plugin(
                target_dir=dest_probe_sib,
                source_plugin_dir=REAL_PLUGIN_DIR,
                cli_command="emu-dev-cli",
            )
            self.assertTrue(rep_p1["installed"], msg=str(rep_p1))
            self.assertEqual(rep_p1["pstack_skills"]["effective_mode"], "omit")

            snap_b = snapshot_tree(dest_bundle)
            snap_o = snapshot_tree(dest_omit)
            snap_p0 = snapshot_tree(dest_probe_no_sib)
            snap_p1 = snapshot_tree(dest_probe_sib)
            self.assertEqual(diff_snapshots(snap_b, snap_p0), [])
            self.assertEqual(diff_snapshots(snap_o, snap_p1), [])

            snap_b_no_pj = {
                k: v for k, v in snap_b.items() if k != "plugin.json"
            }
            snap_o_no_pj = {
                k: v for k, v in snap_o.items() if k != "plugin.json"
            }
            only_b = sorted(set(snap_b_no_pj) - set(snap_o_no_pj))
            only_o = sorted(set(snap_o_no_pj) - set(snap_b_no_pj))
            self.assertEqual(only_o, [])
            only_b_skills = {Path(rel).parts[1] for rel in only_b}
            self.assertEqual(only_b_skills, manifest.colliding_skill_dirs)
            self.assertTrue(
                all(Path(rel).parts[0] == "skills" for rel in only_b))
            common_b = {
                k: v for k, v in snap_b_no_pj.items() if k in snap_o_no_pj
            }
            self.assertEqual(diff_snapshots(common_b, snap_o_no_pj), [])

            # Omit leaves zero non-native skill directories.
            omit_skill_dirs = {
                p.name for p in (dest_omit / "skills").iterdir() if p.is_dir()
            }
            self.assertEqual(omit_skill_dirs, manifest.native_skill_dirs)

    def test_release_copy_packaging_and_by_path_loader_parity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            release_dir = base / "release"
            lib_dir = release_dir / "lib"
            lib_dir.mkdir(parents=True)
            copy_src_to_release_lib(str(REAL_SRC_DIR), str(lib_dir))

            # New prod modules are packaged in the release copy.
            for mod_rel in (
                    "install/plugin_bundle_installer.py",
                    "install/plugin_installer_config.py",
                    "install/pstack_bundle_sync.py",
                    "install/pstack_bundle_hygiene.py",
                    "install/pstack_bundle_transform.py",
                    "commands/harness/pstack_bundle_cmd.py",
                    "commands/harness/payloads.py",
            ):
                self.assertTrue((lib_dir / mod_rel).is_file(), msg=mod_rel)

            # Every vendored file including extension-less LICENSE is packaged.
            rel_plugin = lib_dir / "harness" / "plugin"
            self.assertTrue(
                (rel_plugin / "third_party" / "pstack" / "LICENSE").is_file())
            src_files = sorted(
                p.relative_to(REAL_PLUGIN_DIR).as_posix()
                for p in REAL_PLUGIN_DIR.rglob("*")
                if p.is_file() and "__pycache__" not in p.parts)
            rel_files = sorted(
                p.relative_to(rel_plugin).as_posix()
                for p in rel_plugin.rglob("*")
                if p.is_file() and "__pycache__" not in p.parts)
            self.assertEqual(rel_files, src_files)

            # By-path loader install from release copy equals source-tree install.
            fresh_mod = _load_fresh_plugin_installer_module(str(release_dir))
            self.assertIsNotNone(fresh_mod)
            for mode in ("bundle", "omit"):
                d_src = base / f"src_{mode}" / "plugins" / "aemu-harness"
                d_rel = base / f"rel_{mode}" / "plugins" / "aemu-harness"
                rep_src = install_harness_plugin(
                    target_dir=d_src,
                    source_plugin_dir=REAL_PLUGIN_DIR,
                    cli_command="emu-dev-cli",
                    cli_src_dir=lib_dir,
                    pstack_skills=mode,
                )
                rep_rel = fresh_mod.install_harness_plugin(
                    target_dir=d_rel,
                    source_plugin_dir=rel_plugin,
                    cli_command="emu-dev-cli",
                    cli_src_dir=lib_dir,
                    pstack_skills=mode,
                )
                self.assertTrue(rep_src["installed"], msg=str(rep_src))
                self.assertTrue(rep_rel["installed"], msg=str(rep_rel))
                self.assertEqual(
                    diff_snapshots(snapshot_tree(d_src), snapshot_tree(d_rel)),
                    [],
                )

    def test_retired_skill_removed_on_refresh_and_stale_release_not_installed(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            # Simulate an existing release copy populated BEFORE `bro` retired,
            # then updated additively by copy_src_to_release_lib so the stale
            # `skills/bro/` dir still sits in release/lib/harness/plugin/ while
            # UPSTREAM.json marks `bro` retired.
            release_dir = base / "release"
            lib_dir = release_dir / "lib"
            lib_dir.mkdir(parents=True)
            copy_src_to_release_lib(str(REAL_SRC_DIR), str(lib_dir))
            rel_plugin = lib_dir / "harness" / "plugin"
            self.assertTrue(
                (rel_plugin / "skills" / "bro" / "SKILL.md").is_file())

            # Retire `bro` in the release manifest while leaving the stale dir
            # on disk inside the release copy (additive release update).
            up_path = rel_plugin / UPSTREAM_MANIFEST_RELPATH
            up_doc = json.loads(up_path.read_text(encoding="utf-8"))
            up_doc["skills"] = [
                s for s in up_doc["skills"] if s["bundled_snake_dir"] != "bro"
            ]
            up_doc["retired_skill_dirs"] = ["bro"]
            up_path.write_text(json.dumps(up_doc, indent=2) + "\n",
                               encoding="utf-8")

            for mode in ("bundle", "omit"):
                dest = base / f"dest_{mode}" / "plugins" / "aemu-harness"
                # Destination initially holds `bro` from a prior bundle install.
                rep_old = install_harness_plugin(
                    target_dir=dest,
                    source_plugin_dir=REAL_PLUGIN_DIR,
                    cli_command="emu-dev-cli",
                    pstack_skills="bundle",
                )
                self.assertTrue(rep_old["installed"])
                self.assertTrue(
                    (dest / "skills" / "bro" / "SKILL.md").is_file())

                # Refresh from the release copy (which still has stale
                # skills/bro/ on disk) in `mode`: retired `bro` is pruned from
                # destination and the stale release copy dir is NOT installed.
                rep_new = install_harness_plugin(
                    target_dir=dest,
                    source_plugin_dir=rel_plugin,
                    cli_command="emu-dev-cli",
                    pstack_skills=mode,
                )
                self.assertTrue(rep_new["installed"], msg=str(rep_new))
                self.assertFalse((dest / "skills" / "bro").exists())
                self.assertTrue((rel_plugin / "skills" / "bro").is_dir())
                installed_up = json.loads(
                    (dest /
                     UPSTREAM_MANIFEST_RELPATH).read_text(encoding="utf-8"))
                self.assertIn("bro", installed_up["retired_skill_dirs"])


if __name__ == "__main__":
    unittest.main()
