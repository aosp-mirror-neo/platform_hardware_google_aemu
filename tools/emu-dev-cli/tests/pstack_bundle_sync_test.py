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
"""Unit and full-branch tests for pstack bundle sync, check, and command."""

from __future__ import annotations

import argparse
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

REPO_ROOT: Path = Path(__file__).absolute().parents[1]
REAL_SRC_DIR: Path = (REPO_ROOT / "src" / "__main__.py").resolve().parent
REAL_PLUGIN_DIR: Path = (REPO_ROOT / "harness" / "plugin" /
                         "plugin.json").resolve().parent
_SRC_DIR: str = str(REAL_SRC_DIR)
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from commands.harness.payloads import build_harness_uninstall_payload
from commands.harness.pstack_bundle_cmd import (
    HarnessPstackBundleCommand,
    register_pstack_bundle_parser,
    run_harness_pstack_bundle,
)
from core.command import CommandValidationError
from core.context import ExecutionContext
from install import pstack_bundle_hygiene as pbh
from install import pstack_bundle_sync as pbs
from install.plugin_bundle import (
    FIRST_PARTY_SHARED_MANIFEST_RELPATH,
    UPSTREAM_MANIFEST_RELPATH,
)
from testlib.plugin_bundle_fixtures import (
    can_create_symlinks,
    diff_snapshots,
    snapshot_tree,
)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _make_plugin_root(base: Path) -> Path:
    root = base / "plugin"
    _write(
        root / "plugin.json",
        json.dumps({
            "name": "aemu-harness",
            "version": "1.0.0",
            "description": "Test plugin",
            "logo": "assets/logo.svg",
        }) + "\n",
    )
    _write(root / "README.md", "# Readme\n")
    _write(root / "assets" / "logo.svg", "<svg/>\n")
    return root


def _make_upstream_fixture(base: Path) -> tuple[Path, Path]:
    """Creates a synthetic personal pstack + google3 upstream fixture tree."""
    u_root = base / "personal_pstack"
    g3_up = base / "google3" / "third_party" / "cursor_plugins" / "pstack"
    _write(g3_up / "LICENSE", "MIT License\nCopyright 2026\n")
    # 1. Verbatim keep skill (no path/link/mdc rewrites; scripts/ excluded).
    _write(
        g3_up / "skills" / "keep-clean" / "SKILL.md",
        "---\nname: keep-clean\ndescription: Clean MIT skill\n---\n\n# Clean\n",
    )
    _write(
        g3_up / "skills" / "keep-clean" / "scripts" / "log.sh",
        "#!/bin/sh\necho hi\n",
    )
    _write(
        g3_up / "skills" / "keep-extra" / "SKILL.md",
        "---\nname: keep-extra\ndescription: Extra MIT skill\n---\n\n# Extra\n",
    )
    # 2. Path-adapted keep skill (.mdc + sibling link + dropped link + tsv).
    _write(
        g3_up / "skills" / "keep-path" / "SKILL.md",
        "---\nname: keep-path\ndescription: Path adapted skill\n---\n\n"
        "See pstack-models.mdc and [clean](../keep-clean/SKILL.md#top) "
        "and [dropped](../drop-me/SKILL.md).\n",
    )
    _write(
        g3_up / "skills" / "keep-path" / "template.tsv",
        "col1\tcol2\r\na\tb\r\n",
    )
    # 3. Adapted skill (`why`) with upstream SKILL.md, kept ref, overridden ref,
    #    and skipped references/sources/ file.
    _write(
        g3_up / "skills" / "why" / "SKILL.md",
        "---\nname: why\ndescription: Upstream why skill\n---\n\nUpstream.\n",
    )
    _write(
        g3_up / "skills" / "why" / "references" / "epistemics.md",
        "# Epistemics\nUse pstack-pro.\n",
    )
    _write(
        g3_up / "skills" / "why" / "references" / "source-playbook.md",
        "# Overridden upstream playbook\n",
    )
    _write(
        g3_up / "skills" / "why" / "references" / "sources" / "slack.md",
        "# Skipped source\n",
    )
    _write(
        u_root / "skills" / "why" / "SKILL.md",
        "---\nname: why\ndescription: Wrapper why\n"
        "disable-model-invocation: false\n---\n\n"
        "Read [up](google3/third_party/cursor_plugins/pstack/skills/why/SKILL.md)\n"
        "and [epi](google3/third_party/cursor_plugins/pstack/skills/why/references/epistemics.md)\n"
        "and [clean](google3/third_party/cursor_plugins/pstack/skills/keep-clean/SKILL.md)\n"
        "and [rt](../runtime.md).\n",
    )
    # 4. Local first-party shared skill (`state_scan`).
    _write(
        u_root / "skills" / "state_scan" / "SKILL.md",
        "---\nname: state-scan\ndescription: Local state scan\n"
        "disable-model-invocation: true\n---\n\n# State Scan\n",
    )
    # 5. Principle skill with cross-principle link and skill link to unwrap.
    _write(
        g3_up / "skills" / "principle-one" / "SKILL.md",
        "---\nname: principle-one\ndescription: Principle 1\n---\n\n"
        "See [two](../principle-two/SKILL.md) and [clean](../keep-clean/SKILL.md) "
        "and [ext](https://example.com).\n",
    )
    _write(
        g3_up / "skills" / "principle-two" / "SKILL.md",
        "---\nname: principle-two\ndescription: Principle 2\n---\n\nBody.\n",
    )
    # 6. Runtime and agents.
    _write(
        u_root / "runtime.md",
        "# Runtime\n"
        "[README](README.md) [pro](agents/pstack_pro.md) "
        "[fast](agents/pstack_fast.md) [sk](skills/why/SKILL.md) "
        "[doc](google3/foo/bar.md) [ext](https://example.com)\n",
    )
    _write(
        u_root / "agents" / "pstack_pro.md",
        "---\nname: pstack-pro\ndescription: Pro\ntools: [read_file]\n---\n\n"
        "Use `aemu-pstack-pro` and `pstack-pro` and [s](skills/why/SKILL.md).\n",
    )
    _write(
        u_root / "agents" / "pstack_fast.md",
        "---\nname: pstack-fast\ndescription: Fast\ntools: [read_file]\n---\n\n"
        "Use `pstack-fast`.\n",
    )
    _write(
        u_root / "classification.json",
        json.dumps({
            "upstream": {
                "repo": "https://github.com/cursor/plugins",
                "commit": "deadbeef",
                "version": "0.1.0",
                "google3_path": "google3/third_party/cursor_plugins/pstack",
            },
            "categories": {
                "keep": ["keep-clean", "keep-extra", "keep-path"],
                "adapt": {
                    "why": {
                        "dir": "why",
                        "skill_name": "why"
                    },
                },
                "local": {
                    "state-scan": {
                        "dir": "state_scan",
                        "skill_name": "state-scan",
                    },
                },
                "principle": ["principle-one", "principle-two"],
                "drop": ["drop-me"],
            },
        }) + "\n",
    )
    return u_root, g3_up


class PureHelpersAndTransformTest(unittest.TestCase):
    """Covers pure hygiene helpers, YAML loader, and transform_skill_tree."""

    def test_payloads_and_startup_import_isolation(self) -> None:
        self.assertEqual(
            build_harness_uninstall_payload({
                "removed": True,
                "plugin_dir": "/p"
            })["summary"],
            "Removed aemu-harness plugin from /p",
        )
        self.assertEqual(
            build_harness_uninstall_payload({
                "removed": False,
                "plugin_dir": "/p"
            })["summary"],
            "No plugin directory found at /p",
        )

        # Startup isolation: executing src/__main__.py startup imports must not
        # preload install.pstack_bundle_sync or install.pstack_bundle_hygiene.
        script = textwrap.dedent(f"""\
            import json, sys
            sys.path.insert(0, {str(REPO_ROOT / 'src')!r})
            from commands import harness
            from install import installer
            print(json.dumps({{
                "has_sync": "install.pstack_bundle_sync" in sys.modules,
                "has_hygiene": "install.pstack_bundle_hygiene" in sys.modules,
                "has_transform": (
                    "install.pstack_bundle_transform" in sys.modules
                ),
                "has_harness": harness is not None and installer is not None,
            }}))
        """)
        proc = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        data = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertTrue(data["has_harness"])
        self.assertFalse(data["has_sync"])
        self.assertFalse(data["has_hygiene"])
        self.assertFalse(data["has_transform"])

    def test_hashes_tiers_frontmatter_and_portable_shape(self) -> None:
        self.assertEqual(pbs.lf_sha256(b"a\r\nb\r\n"), pbs.lf_sha256(b"a\nb\n"))
        self.assertEqual(
            pbs.compute_skill_bundle_sha256({
                "b": "2",
                "a": "1"
            }),
            pbs.compute_skill_bundle_sha256({
                "a": "1",
                "b": "2"
            }),
        )
        self.assertEqual(
            pbs.derive_skill_tier("skills/why/SKILL.md", "aemu_adapted"),
            "wrapper",
        )
        self.assertEqual(
            pbs.derive_skill_tier("skills/s/SKILL.md",
                                  "aemu_first_party_shared"),
            "wrapper",
        )
        self.assertEqual(
            pbs.derive_skill_tier("skills/a/SKILL.md", "upstream_verbatim"),
            "topic",
        )
        self.assertEqual(
            pbs.derive_skill_tier("skills/a/SKILL.md", "upstream_path_adapted"),
            "topic",
        )
        self.assertIsNone(
            pbs.derive_skill_tier("skills/a/references/x.md", "aemu_adapted"))
        self.assertIsNone(
            pbs.derive_skill_tier("skills/a/SKILL.md", "unknown_mode"))

        fm, body = pbs.parse_frontmatter("---\nname: a\n---\r\nHello\r\n")
        self.assertEqual(fm, {"name": "a"})
        self.assertEqual(body, "Hello")
        for bad_fm in (
                "no delimiter",
                "---\nunclosed: 1",
                "---\n: [invalid\n---\n",
                "---\n- list\n---\n",
                "---\nname: a\nname: b\n---\n",
        ):
            with self.assertRaises(ValueError):
                pbs.parse_frontmatter(bad_fm)

        self.assertTrue(pbh.is_portable_name("ok_1.md"))
        self.assertFalse(pbh.is_portable_name("bad name.md"))
        self.assertFalse(pbh.is_portable_name("trailing."))
        self.assertFalse(pbh.is_portable_name("CON.txt"))
        self.assertFalse(pbh.is_portable_name("com1"))
        self.assertEqual(
            pbh.validate_shape("skills/a/LICENSE", "LICENSE", True), [])
        self.assertEqual(pbh.validate_shape("sidecars/s.py", "s.py", False), [])
        self.assertTrue(pbh.validate_shape("skills/a/bad.py", "bad.py", True))
        self.assertTrue(
            pbh.validate_shape("skills/a/BUILD.bazel", "BUILD.bazel", True))
        self.assertTrue(
            pbh.validate_shape("skills/a/plugin.json", "plugin.json", True))
        self.assertTrue(pbh.validate_shape("skills/a/CON.md", "CON.md", True))

    def test_release_copy_detection_and_checkout_root_resolution(self) -> None:
        self.assertEqual(
            pbs.resolve_checkout_plugin_root(None),
            REAL_PLUGIN_DIR,
        )
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            # Plain checkout-like plugin dir passes.
            plain = _make_plugin_root(base)
            self.assertFalse(pbs.is_installed_release_copy(plain))
            self.assertEqual(pbs.resolve_checkout_plugin_root(plain), plain)

            # Release layout with lib/__main__.py is refused.
            rel_plugin = base / "rel" / "lib" / "harness" / "plugin"
            rel_plugin.mkdir(parents=True)
            _write(base / "rel" / "lib" / "__main__.py", "# main\n")
            self.assertTrue(pbs.is_installed_release_copy(rel_plugin))
            with self.assertRaises(ValueError):
                pbs.resolve_checkout_plugin_root(rel_plugin)

            # lib/harness/plugin WITHOUT release markers is NOT a release copy.
            non_rel = base / "other" / "lib" / "harness" / "plugin"
            non_rel.mkdir(parents=True)
            self.assertFalse(pbs.is_installed_release_copy(non_rel))

            # Stamped plugin.json with `+bundle.` is refused as installed copy.
            stamped = base / "installed"
            _write(
                stamped / "plugin.json",
                json.dumps({
                    "name": "a",
                    "version": "1.0.0+bundle.abcdef01"
                }),
            )
            self.assertTrue(pbs.is_installed_release_copy(stamped))
            with self.assertRaises(ValueError):
                pbs.resolve_checkout_plugin_root(stamped)

            # Default resolution when __file__ sits inside `lib/` refuses.
            fake_lib_file = base / "rel" / "lib" / "install" / "pstack_bundle_hygiene.py"
            with patch.object(pbh, "__file__", str(fake_lib_file)):
                with self.assertRaises(ValueError):
                    pbs.resolve_checkout_plugin_root(None)

    def test_transform_skill_tree_rewrites_and_script_exclusion(self) -> None:
        out = pbs.transform_skill_tree(
            {
                "skills/s/scripts/skip.ts": "console.log(1)",
                "skills/s/data.tsv": "a\tb\r\n",
                "skills/s/SKILL.md":
                    ("---\nname: s\ndescription: S\n---\n"
                     "pstack-pro aemu-pstack-fast foo.mdc "
                     "/google/src/other //depot/x [PR #123](url) "
                     "[d](../../docs/x.md)\n"),
                "skills/s/unclosed.md": "---\nname: x\n",
                "skills/no_close/SKILL.md": "no frontmatter\n",
                "agents/a.md": "[bad](skills/s/SKILL.md) [ok](https://x.io)\n",
            },
            "upstream_verbatim",
            skill_dir_map={"s": "s"},
            adapt_kebabs=frozenset(),
            dropped_skills=frozenset(),
        )
        self.assertNotIn("skills/s/scripts/skip.ts", out)
        self.assertEqual(out["skills/s/data.tsv"], "a\tb\n")
        skill_md = out["skills/s/SKILL.md"]
        self.assertIn("disable-model-invocation: true", skill_md)
        self.assertIn("aemu-pstack-pro", skill_md)
        self.assertIn("aemu-pstack-fast", skill_md)
        self.assertNotIn("aemu-aemu-", skill_md)
        self.assertIn("foo-rule", skill_md)
        self.assertIn("<depot-src>/other", skill_md)
        self.assertIn("<depot>/x", skill_md)
        self.assertIn("`[PR #123](url)`", skill_md)
        self.assertNotIn("../../docs/x.md", skill_md)
        self.assertEqual(out["skills/no_close/SKILL.md"], "no frontmatter\n")
        self.assertEqual(out["agents/a.md"],
                         "`skills/s/SKILL.md` [ok](https://x.io)\n")


class SyncAndCheckLifecycleTest(unittest.TestCase):
    """Covers sync, check, retired append-only semantics, and zero partial writes."""

    def test_sync_idempotency_native_preservation_and_retired_lifecycle(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            p_root = _make_plugin_root(base)
            u_root, g3_up = _make_upstream_fixture(base)

            # Seed an existing native skill declared in first_party manifest.
            _write(
                p_root / "skills" / "aemu_native" / "SKILL.md",
                "---\nname: aemu-native\ndescription: Native\n"
                "disable-model-invocation: true\n---\n\nNative body\n",
            )
            _write(
                p_root / FIRST_PARTY_SHARED_MANIFEST_RELPATH,
                json.dumps({
                    "schema_version": 1,
                    "skills": [],
                    "native_skill_dirs": ["aemu_native"],
                    "retired_skill_dirs": [],
                    "files": {},
                }) + "\n",
            )

            # Sync 1: generates full vendored bundle and passes check cleanly.
            res1 = pbs.sync_pstack_bundle(p_root, u_root)
            self.assertEqual(res1["skills_count"], 5)
            self.assertEqual(res1["principles_count"], 2)
            self.assertEqual(res1["retired_skill_dirs"], [])
            chk1 = pbs.check_pstack_bundle(p_root)
            self.assertTrue(chk1["ok"], msg=str(chk1["findings"]))
            # Native skill preserved untouched.
            self.assertTrue(
                (p_root / "skills" / "aemu_native" / "SKILL.md").is_file())
            # Provenance distinguishes upstream_verbatim vs upstream_path_adapted.
            up_doc = json.loads(
                (p_root /
                 UPSTREAM_MANIFEST_RELPATH).read_text(encoding="utf-8"))
            modes = {
                s["bundled_snake_dir"]: s["provenance_mode"]
                for s in up_doc["skills"]
            }
            self.assertEqual(modes["keep_clean"], "upstream_verbatim")
            self.assertEqual(modes["keep_path"], "upstream_path_adapted")
            self.assertEqual(modes["why"], "aemu_adapted")

            # Idempotent double sync produces byte-identical snapshot.
            snap1 = snapshot_tree(p_root)
            res2 = pbs.sync_pstack_bundle(p_root, u_root)
            self.assertEqual(res2, res1)
            self.assertEqual(diff_snapshots(snap1, snapshot_tree(p_root)), [])

            # CRLF line-ending invariance: rewriting a file with CRLF still passes.
            kp = p_root / "skills" / "keep_path" / "template.tsv"
            kp.write_bytes(kp.read_bytes().replace(b"\n", b"\r\n"))
            self.assertTrue(pbs.check_pstack_bundle(p_root)["ok"])

            # Drop `keep-path` upstream -> appended to retired_skill_dirs.
            cls_p = u_root / "classification.json"
            cls_doc = json.loads(cls_p.read_text(encoding="utf-8"))
            cls_doc["categories"]["keep"] = ["keep-clean", "keep-extra"]
            _write(cls_p, json.dumps(cls_doc) + "\n")
            res_r1 = pbs.sync_pstack_bundle(p_root, u_root)
            self.assertEqual(res_r1["retired_skill_dirs"], ["keep_path"])
            self.assertFalse((p_root / "skills" / "keep_path").exists())
            self.assertTrue(pbs.check_pstack_bundle(p_root)["ok"])

            # Subsequent sync drops `keep-extra` -> earlier `keep_path` preserved!
            cls_doc["categories"]["keep"] = ["keep-clean"]
            _write(cls_p, json.dumps(cls_doc) + "\n")
            res_r2 = pbs.sync_pstack_bundle(p_root, u_root)
            self.assertEqual(res_r2["retired_skill_dirs"],
                             ["keep_extra", "keep_path"])
            self.assertTrue(pbs.check_pstack_bundle(p_root)["ok"])

            # Explicit re-add of `keep-path` removes ONLY `keep_path` from retired.
            cls_doc["categories"]["keep"] = ["keep-clean", "keep-path"]
            _write(cls_p, json.dumps(cls_doc) + "\n")
            res_r3 = pbs.sync_pstack_bundle(p_root, u_root)
            self.assertEqual(res_r3["retired_skill_dirs"], ["keep_extra"])
            self.assertTrue(
                (p_root / "skills" / "keep_path" / "SKILL.md").is_file())
            self.assertTrue(pbs.check_pstack_bundle(p_root)["ok"])

            # Verify g3_up unused var warning avoided by checking scripts skip.
            self.assertTrue((g3_up / "skills" / "keep-clean" / "scripts" /
                             "log.sh").is_file())

    def test_sync_rejections_leave_zero_partial_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            p_root = _make_plugin_root(base)
            u_root, g3_up = _make_upstream_fixture(base)
            pbs.sync_pstack_bundle(p_root, u_root)
            before = snapshot_tree(p_root)

            def _assert_rejected(target_p: Path, target_u: Path) -> None:
                with self.assertRaises(ValueError):
                    pbs.sync_pstack_bundle(target_p, target_u)
                self.assertEqual(diff_snapshots(before, snapshot_tree(p_root)),
                                 [])

            # 1. Release copy refusal.
            rel_p = base / "rel" / "lib" / "harness" / "plugin"
            rel_p.mkdir(parents=True)
            _write(base / "rel" / "lib" / "__main__.py", "")
            with self.assertRaises(ValueError):
                pbs.sync_pstack_bundle(rel_p, u_root)

            # 2. Missing plugin.json.
            no_pj = base / "no_pj"
            no_pj.mkdir()
            with self.assertRaises(ValueError):
                pbs.sync_pstack_bundle(no_pj, u_root)

            # 3. Missing upstream root & aliased upstream root.
            _assert_rejected(p_root, base / "nonexistent")
            _assert_rejected(p_root, p_root)

            # 4. Broken classification.json (missing, bad JSON, malformed keys).
            bad_u = base / "bad_u"
            bad_u.mkdir()
            _assert_rejected(p_root, bad_u)
            _write(bad_u / "classification.json", "{}\n")
            _assert_rejected(p_root, bad_u)
            _write(
                bad_u / "classification.json",
                json.dumps({
                    "upstream": {
                        "repo": "r",
                        "commit": "c",
                        "version": "1",
                        "google3_path": "missing_g3",
                    },
                    "categories": {
                        "keep": [],
                        "adapt": {},
                        "local": {},
                        "principle": [],
                        "drop": [],
                    },
                }),
            )
            _assert_rejected(p_root, bad_u)

            # 5. Non-MIT LICENSE.
            orig_lic = (g3_up / "LICENSE").read_text(encoding="utf-8")
            _write(g3_up / "LICENSE", "Proprietary\n")
            _assert_rejected(p_root, u_root)
            _write(g3_up / "LICENSE", orig_lic)

            # 6. Invalid / duplicate skill dir name.
            cls_p = u_root / "classification.json"
            orig_cls = cls_p.read_text(encoding="utf-8")
            cls_bad = json.loads(orig_cls)
            cls_bad["categories"]["local"]["state-scan"]["dir"] = "Bad-Name"
            _write(cls_p, json.dumps(cls_bad))
            _assert_rejected(p_root, u_root)
            _write(cls_p, orig_cls)

            # 7. Disallowed extension (.py), Bazel file, non-portable dir.
            bad_py = g3_up / "skills" / "keep-clean" / "evil.py"
            _write(bad_py, "print(1)\n")
            _assert_rejected(p_root, u_root)
            bad_py.unlink()

            bad_dir = g3_up / "skills" / "keep-clean" / "bad dir"
            bad_dir.mkdir()
            _assert_rejected(p_root, u_root)
            bad_dir.rmdir()

            # 8. Symlink inside source tree & symlinked directory root.
            if can_create_symlinks():
                sym_f = g3_up / "skills" / "keep-clean" / "sym.md"
                os.symlink(g3_up / "LICENSE", sym_f)
                _assert_rejected(p_root, u_root)
                sym_f.unlink()

            # 9. Missing skill directory (`_read_tree` on missing path).
            cls_miss = json.loads(orig_cls)
            cls_miss["categories"]["keep"].append("no-such-skill")
            _write(cls_p, json.dumps(cls_miss))
            _assert_rejected(p_root, u_root)
            _write(cls_p, orig_cls)

            # 10. Principle missing SKILL.md.
            p2 = g3_up / "skills" / "principle-two" / "SKILL.md"
            p2_txt = p2.read_text(encoding="utf-8")
            p2.unlink()
            _assert_rejected(p_root, u_root)
            _write(p2, p2_txt)

            # 11. Missing required runtime.md.
            rt_p = u_root / "runtime.md"
            rt_txt = rt_p.read_text(encoding="utf-8")
            rt_p.unlink()
            _assert_rejected(p_root, u_root)
            _write(rt_p, rt_txt)

            # 12. Missing SKILL.md inside keep skill, and invalid frontmatter.
            kc = g3_up / "skills" / "keep-clean" / "SKILL.md"
            kc_txt = kc.read_text(encoding="utf-8")
            kc.unlink()
            _assert_rejected(p_root, u_root)
            _write(kc, "---\nname: wrong-name\ndescription: x\n---\nBody\n")
            _assert_rejected(p_root, u_root)
            _write(kc, kc_txt)

    def test_check_pstack_bundle_catches_all_hygiene_violations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            # Release copy & missing root raise ValueError.
            rel_p = base / "rel" / "lib" / "harness" / "plugin"
            rel_p.mkdir(parents=True)
            _write(base / "rel" / "lib" / "__main__.py", "")
            with self.assertRaises(ValueError):
                pbs.check_pstack_bundle(rel_p)
            with self.assertRaises(ValueError):
                pbs.check_pstack_bundle(base / "does_not_exist")

            # Sync a clean baseline bundle and exercise every violation branch.
            p_root = _make_plugin_root(base)
            u_root, _ = _make_upstream_fixture(base)
            pbs.sync_pstack_bundle(p_root, u_root)
            self.assertTrue(pbs.check_pstack_bundle(p_root)["ok"])

            # Non-UTF-8 binary file outside managed dirs (assets/img.png) +
            # __pycache__ ignored cleanly.
            (p_root / "assets" / "img.png").write_bytes(b"\x89PNG\r\n\x1a\xff")
            _write(p_root / "__pycache__" / "x.pyc", "ignored")
            self.assertTrue(pbs.check_pstack_bundle(p_root)["ok"])

            # Mutate a clone for structural + content violations.
            bad = base / "bad_bundle"
            import shutil
            shutil.copytree(p_root, bad)
            # Bad plugin.json keys.
            _write(
                bad / "plugin.json",
                json.dumps({
                    "name": "x",
                    "version": "1",
                    "icon": "i"
                }),
            )
            # Non-MIT LICENSE.
            _write(bad / "third_party" / "pstack" / "LICENSE", "Apache\n")
            # Symlink + non-portable dir + depot token + banned codename.
            if can_create_symlinks():
                os.symlink(bad / "README.md", bad / "sym_link.md")
            (bad / "bad dir").mkdir()
            banned_word = bytes.fromhex("6a696e6a75").decode("ascii")
            _write(
                bad / "agents" / "bad-agent.md",
                "---\nname: bad\ntools: [view_file]\n---\n\n"
                "```md\n[ignored](missing.md)\n```\n"
                "~~~md\n[ignored2](missing.md)\n~~~\n"
                "google3/x foo.mdc\n: wrap\n"
                f"{banned_word}\n"
                "[abs](/etc/passwd) [esc](../../../etc/passwd) "
                "[oneway](../skills/why/SKILL.md) [hash](#top)\n",
            )
            _write(bad / "agents" / "bad-fm.md", "---\n: [bad\n---\nbody\n")
            _write(bad / "skills" / "stray.md", "stray\n")
            # Modified vendored file -> SHA-256 mismatch.
            _write(
                bad / "skills" / "keep_clean" / "SKILL.md",
                "---\nname: keep-clean\ndescription: <bad>\n"
                "disable-model-invocation: false\n---\n",
            )
            # Retired dir present on disk + invalid provenance + bad bundle_sha
            # + overlapping file + missing files map + missing SKILL.md.
            (bad / "skills" / "old_ret").mkdir()
            up_p = bad / UPSTREAM_MANIFEST_RELPATH
            up_d = json.loads(up_p.read_text(encoding="utf-8"))
            up_d["retired_skill_dirs"] = ["old_ret"]
            up_d["skills"][0]["provenance_mode"] = "wrong_mode"
            up_d["skills"][0]["bundle_sha256"] = "0" * 64
            up_d["skills"][1]["files"] = {}
            up_d["files"]["agents/aemu-pstack-pro.md"] = "0" * 64
            _write(up_p, json.dumps(up_d))
            (bad / "skills" / "keep_path" / "SKILL.md").unlink()

            rep = pbs.check_pstack_bundle(bad)
            self.assertFalse(rep["ok"])
            joined = "\n".join(rep["findings"])
            for needle in (
                    "Invalid plugin.json keys",
                    "Missing or non-MIT",
                    "Non-portable directory",
                    "Forbidden depot/google3/srcfs",
                    "Forbidden hardware codename",
                    "Forbidden .mdc reference",
                    "Forbidden '^: '",
                    "Retired tools in agents/bad-agent.md",
                    "Absolute link in agents/bad-agent.md",
                    "Broken or escaping link in agents/bad-agent.md",
                    "One-way link violation in agents/bad-agent.md",
                    "Invalid frontmatter in agents/bad-fm.md",
                    "Stray files in skills/",
                    "Skill directory set mismatch",
                    "Retired dirs present",
                    "Invalid provenance",
                    "bundle_sha256 mismatch",
                    "Missing files map",
                    "Missing skills/keep_path/SKILL.md",
                    "Invalid description",
                    "Missing dmi:true or body",
                    "Overlapping files",
                    "Managed file bijection mismatch",
                    "SHA-256 mismatch",
            ):
                self.assertIn(needle,
                              joined,
                              msg=f"Missing {needle!r} in:\n{joined}")

            # Validate duplicate skill name & tier limit directly.
            seen: set[str] = {"dup"}
            dup_errs = pbh.validate_skill_md(
                "skills/dup/SKILL.md",
                "---\nname: dup\ndescription: ok\n"
                "disable-model-invocation: true\n---\n" + ("line\n" * 105),
                "dup",
                "dup",
                "aemu_adapted",
                seen,
            )
            self.assertTrue(any("Duplicate skill name" in e for e in dup_errs))
            self.assertTrue(any("exceeds wrapper limit" in e for e in dup_errs))
            self.assertTrue(
                any("Invalid frontmatter" in e for e in pbh.validate_skill_md(
                    "skills/x/SKILL.md", "no fm", "x", "x", "aemu_adapted",
                    set())))

            # Missing manifests + invalid plugin.json branch.
            empty = base / "empty"
            empty.mkdir()
            rep_e = pbs.check_pstack_bundle(empty)
            self.assertFalse(rep_e["ok"])
            e_joined = "\n".join(rep_e["findings"])
            self.assertIn("Invalid plugin.json", e_joined)
            self.assertIn("Both manifests must exist", e_joined)

    def test_pstack_bundle_cmd_all_branches(self) -> None:
        ctx = ExecutionContext.for_testing()
        cmd = HarnessPstackBundleCommand()
        p = argparse.ArgumentParser()
        sp = p.add_subparsers(dest="action")
        register_pstack_bundle_parser(sp)
        parsed = p.parse_args(["pstack-bundle", "--check"])
        self.assertIs(cmd.validate(parsed, ctx), parsed)
        with self.assertRaises(CommandValidationError):
            cmd.validate(argparse.Namespace(sync=False, check=False), ctx)

        # Render_output=True on success path.
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            res = run_harness_pstack_bundle(
                argparse.Namespace(
                    sync=False,
                    check=True,
                    plugin_dir=str(REAL_PLUGIN_DIR),
                    json=True,
                ),
                render_output=True,
            )
        self.assertEqual(res["status"], "success")
        self.assertTrue(json.loads(buf.getvalue())["ok"])

    def test_exhaustive_edge_branches_for_hygiene_and_sync(self) -> None:
        # 1. derive_skill_tier, parse_frontmatter, validate_skill_md edges.
        self.assertIsNone(
            pbs.derive_skill_tier("agents/a/SKILL.md", "aemu_adapted"))
        self.assertIsNone(
            pbs.derive_skill_tier("skills/a/other.md", "aemu_adapted"))
        with self.assertRaises(ValueError):
            pbs.parse_frontmatter("")
        for fm_txt, exp in (
            ("---\nname: 123\ndescription: ok\ndisable-model-invocation: true\n---\nB\n",
             "x"),
            ("---\nname: Bad_Name\ndescription: ok\ndisable-model-invocation: true\n---\nB\n",
             "x"),
            ("---\nname: a-b\ndescription: ok\ndisable-model-invocation: true\n---\nB\n",
             "other"),
            ("---\nname: a-b\ndescription: 123\ndisable-model-invocation: true\n---\nB\n",
             "a-b"),
            ("---\nname: a-b\ndescription: \"   \"\ndisable-model-invocation: true\n---\nB\n",
             "a-b"),
            (f"---\nname: a-b\ndescription: {'x' * 1025}\ndisable-model-invocation: true\n---\nB\n",
             "a-b"),
            ("---\nname: a-b\ndescription: a>b\ndisable-model-invocation: true\n---\nB\n",
             "a-b"),
            ("---\nname: a-b\ndescription: ok\ndisable-model-invocation: true\n---\n\n",
             "a-b"),
        ):
            self.assertTrue(
                pbh.validate_skill_md("skills/a_b/SKILL.md", fm_txt, "a_b", exp,
                                      "aemu_adapted", set()))

        # 2. transform_skill_tree default skill_dir_map=None & link edges.
        tx = pbs.transform_skill_tree(
            {
                "README.md":
                    "[x](../other/a.md) [rt](sub/runtime.md)\n",
                "skills/other/SKILL.md":
                    "",
                "skills/other/ref.md":
                    ("[r](google3/third_party/cursor_plugins/pstack/skills/"
                     "why/references/epistemics.md)\n"),
            },
            "upstream_verbatim",
        )
        self.assertIn("../../skills/why/references/epistemics.md",
                      tx["skills/other/ref.md"])
        self.assertEqual(tx["skills/other/SKILL.md"], "")

        # 3. Release copy, plugin.json variants, symlinks, and sync edges.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            not_harness = base / "a" / "b" / "not_harness" / "plugin"
            _write(not_harness / "plugin.json", json.dumps({"version": 123}))
            self.assertFalse(pbs.is_installed_release_copy(not_harness))

            p_root = _make_plugin_root(base)
            u_root, g3_up = _make_upstream_fixture(base)
            pbs.sync_pstack_bundle(p_root, u_root)

            # Symlinked plugin_root and symlinked entries in check_pstack_bundle.
            if can_create_symlinks():
                sym_root = base / "sym_plugin"
                os.symlink(p_root, sym_root)
                with self.assertRaises(ValueError):
                    pbs.check_pstack_bundle(sym_root)
                sym_u = base / "sym_u"
                os.symlink(u_root, sym_u)
                with self.assertRaises(ValueError):
                    pbs.sync_pstack_bundle(p_root, sym_u)

            # plugin.json missing logo, then with keywords, plus missing fp manifest
            # and broken non-escaping link and non-dict files map.
            alt = base / "alt_plugin"
            import shutil
            shutil.copytree(p_root, alt)
            _write(alt / "plugin.json", json.dumps({
                "name": "a",
                "version": "1"
            }))
            self.assertIn("Invalid plugin.json keys",
                          "\n".join(pbs.check_pstack_bundle(alt)["findings"]))
            _write(
                alt / "plugin.json",
                json.dumps({
                    "name": "a",
                    "version": "1",
                    "logo": "x",
                    "keywords": []
                }),
            )
            _write(alt / "agents" / "broken.md", "[b](does_not_exist.md)\n")
            (alt / FIRST_PARTY_SHARED_MANIFEST_RELPATH).unlink()
            up_p = alt / UPSTREAM_MANIFEST_RELPATH
            up_d = json.loads(up_p.read_text(encoding="utf-8"))
            up_d["skills"][0]["files"] = ["not_a_dict"]
            up_d["skills"].append("non_dict_entry")
            up_d["skills"].append({"no_dir_key": 1})
            up_d.pop("files", None)
            _write(up_p, json.dumps(up_d))
            if can_create_symlinks():
                (alt / "third_party" / "pstack" / "LICENSE").unlink()
                os.symlink(alt / "README.md",
                           alt / "third_party" / "pstack" / "LICENSE")
                (alt / "skills" / "keep_clean" / "SKILL.md").unlink()
                os.symlink(alt / "README.md",
                           alt / "skills" / "keep_clean" / "SKILL.md")
            rep_alt = pbs.check_pstack_bundle(alt)
            self.assertFalse(rep_alt["ok"])
            joined = "\n".join(rep_alt["findings"])
            self.assertIn("Both manifests must exist", joined)
            self.assertIn("Broken or escaping link", joined)
            self.assertIn("Missing files map", joined)

            # Sync rejections: missing LICENSE, symlink LICENSE, symlink runtime,
            # symlink skill dir, duplicate snake dir, symlink inside dest skills/.
            lic_p = g3_up / "LICENSE"
            lic_txt = lic_p.read_text(encoding="utf-8")
            lic_p.unlink()
            with self.assertRaises(ValueError):
                pbs.sync_pstack_bundle(p_root, u_root)
            if can_create_symlinks():
                os.symlink(u_root / "runtime.md", lic_p)
                with self.assertRaises(ValueError):
                    pbs.sync_pstack_bundle(p_root, u_root)
                lic_p.unlink()
            _write(lic_p, lic_txt)

            if can_create_symlinks():
                rt_p = u_root / "runtime.md"
                rt_txt = rt_p.read_text(encoding="utf-8")
                rt_p.unlink()
                os.symlink(lic_p, rt_p)
                with self.assertRaises(ValueError):
                    pbs.sync_pstack_bundle(p_root, u_root)
                rt_p.unlink()
                _write(rt_p, rt_txt)

                sym_sk_dir = g3_up / "skills" / "keep-extra"
                extra_txt = (sym_sk_dir /
                             "SKILL.md").read_text(encoding="utf-8")
                shutil.rmtree(sym_sk_dir)
                os.symlink(g3_up / "skills" / "keep-clean", sym_sk_dir)
                with self.assertRaises(ValueError):
                    pbs.sync_pstack_bundle(p_root, u_root)
                sym_sk_dir.unlink()
                _write(sym_sk_dir / "SKILL.md", extra_txt)

            # Duplicate bundled snake dir across categories.
            cls_p = u_root / "classification.json"
            orig_cls = cls_p.read_text(encoding="utf-8")
            dup_cls = json.loads(orig_cls)
            dup_cls["categories"]["local"]["state-scan"]["dir"] = "why"
            _write(cls_p, json.dumps(dup_cls))
            with self.assertRaises(ValueError):
                pbs.sync_pstack_bundle(p_root, u_root)
            _write(cls_p, orig_cls)

            # Symlink inside destination skills/ (pointing to a dir) is skipped.
            if can_create_symlinks():
                sym_target_dir = base / "ext_dir"
                sym_target_dir.mkdir()
                sym_dest = p_root / "skills" / "stale_sym"
                os.symlink(sym_target_dir, sym_dest)
                pbs.sync_pstack_bundle(p_root, u_root)
                self.assertTrue(sym_dest.is_symlink())
                sym_dest.unlink()

                # Symlinked upstream google3_path directory is refused.
                bad_g3_u = base / "bad_g3_sym_u"
                bad_g3_u.mkdir()
                os.symlink(g3_up, bad_g3_u / "linked_up")
                _write(
                    bad_g3_u / "classification.json",
                    json.dumps({
                        "upstream": {
                            "repo": "r",
                            "commit": "c",
                            "version": "1",
                            "google3_path": "linked_up",
                        },
                        "categories": {
                            "keep": [],
                            "adapt": {},
                            "local": {},
                            "principle": [],
                            "drop": [],
                        },
                    }),
                )
                with self.assertRaises(ValueError):
                    pbs.sync_pstack_bundle(p_root, bad_g3_u)


class ReviewSafetyHardeningTest(unittest.TestCase):
    """Focused tests for safety, rollback, ownership, and move hardening."""

    def test_high38_path_traversal_key_validation_and_up_dir_aliasing(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            p_root = _make_plugin_root(base)
            u_root, g3_up = _make_upstream_fixture(base)
            pbs.sync_pstack_bundle(p_root, u_root)
            before = snapshot_tree(p_root)
            cls_p = u_root / "classification.json"
            orig = cls_p.read_text(encoding="utf-8")

            def _reject(mutate) -> None:
                doc = json.loads(orig)
                mutate(doc)
                _write(cls_p, json.dumps(doc))
                with self.assertRaises(ValueError):
                    pbs.sync_pstack_bundle(p_root, u_root)
                self.assertEqual(diff_snapshots(before, snapshot_tree(p_root)),
                                 [])
                _write(cls_p, orig)

            # Unsafe google3_path values (absolute, traversal, backslash, empty).
            for bad_g3 in ("", "/etc", "../escape", "a/./b", "a/../b", "a\\b"):
                _reject(lambda d, g=bad_g3: d["upstream"].update(
                    {"google3_path": g}))
            # Non-mapping upstream/categories.
            _reject(lambda d: d.update({"categories": []}))
            # Non-list/dict containers and invalid keys across buckets.
            _reject(lambda d: d["categories"].update({"keep": "bad"}))
            _reject(lambda d: d["categories"].update({"keep": ["../escape"]}))
            _reject(lambda d: d["categories"].update(
                {"keep": ["keep-clean", "keep-clean"]}))
            _reject(lambda d: d["categories"]["adapt"].update(
                {"../evil": {
                    "dir": "x",
                    "skill_name": "x"
                }}))
            _reject(lambda d: d["categories"]["adapt"].update(
                {"keep-clean": {
                    "dir": "kc",
                    "skill_name": "kc"
                }}))
            _reject(lambda d: d["categories"]["local"].update(
                {"bad-spec": "not-a-dict"}))
            _reject(lambda d: d["categories"].update(
                {"principle": ["not-a-principle"]}))
            _reject(lambda d: d["categories"].update(
                {"principle": ["principle-one", "principle-one"]}))
            _reject(lambda d: d["categories"].update({"drop": ["../bad"]}))

            # up_dir aliasing p_root (nesting plugin inside g3_up).
            nested_p = g3_up / "nested_plugin"
            _write(
                nested_p / "plugin.json",
                json.dumps({
                    "name": "a",
                    "version": "1",
                    "logo": "l"
                }),
            )
            with self.assertRaises(ValueError):
                pbs.sync_pstack_bundle(nested_p, u_root)

            # Symlinked up_dir/skills and u_root/agents rejected.
            if can_create_symlinks():
                import shutil
                ag_dir = u_root / "agents"
                ag_bak = base / "agents_bak"
                shutil.move(str(ag_dir), str(ag_bak))
                os.symlink(ag_bak, ag_dir)
                with self.assertRaises(ValueError):
                    pbs.sync_pstack_bundle(p_root, u_root)
                ag_dir.unlink()
                shutil.move(str(ag_bak), str(ag_dir))

                sk_dir = g3_up / "skills"
                sk_bak = base / "up_skills_bak"
                shutil.move(str(sk_dir), str(sk_bak))
                os.symlink(sk_bak, sk_dir)
                with self.assertRaises(ValueError):
                    pbs.sync_pstack_bundle(p_root, u_root)
                sk_dir.unlink()
                shutil.move(str(sk_bak), str(sk_dir))

    def test_high39_symlink_dest_rejection_and_mid_swap_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            p_root = _make_plugin_root(base)
            u_root, _ = _make_upstream_fixture(base)
            pbs.sync_pstack_bundle(p_root, u_root)
            before = snapshot_tree(p_root)

            # Symlinked plugin root, third_party, skills, agents, leaf rejected.
            if can_create_symlinks():
                sym_root = base / "sym_p"
                os.symlink(p_root, sym_root)
                with self.assertRaises(ValueError):
                    pbs.sync_pstack_bundle(sym_root, u_root)

                import shutil
                ag = p_root / "agents"
                ag_bak = base / "ag_bak"
                shutil.move(str(ag), str(ag_bak))
                os.symlink(ag_bak, ag)
                with self.assertRaises(ValueError):
                    pbs.sync_pstack_bundle(p_root, u_root)
                ag.unlink()
                shutil.move(str(ag_bak), str(ag))

                # Symlink leaf agent rejected before disk mutation.
                pro = p_root / "agents" / "aemu-pstack-pro.md"
                pro_bytes = pro.read_bytes()
                pro.unlink()
                os.symlink(p_root / "README.md", pro)
                with self.assertRaises(ValueError):
                    pbs.sync_pstack_bundle(p_root, u_root)
                pro.unlink()
                pro.write_bytes(pro_bytes)

            # Non-dir file at intermediate directory path is rejected.
            bad_parent = p_root / "skills" / "keep_clean" / "refs_file"
            bad_parent.write_text("file not dir", encoding="utf-8")
            with self.assertRaises(ValueError):
                pbs._check_dest_tree_safe(  # pylint: disable=protected-access
                    p_root, {"skills/keep_clean/refs_file/child.md": b"x"})
            bad_parent.unlink()

            # Check staged-path validator directly rejects traversal.
            with self.assertRaises(ValueError):
                pbs._check_dest_tree_safe(p_root, {"../escape": b"x"})  # pylint: disable=protected-access

            # One-shot OSError mid-swap on modified upstream proves rollback
            # genuinely restores the OLD content (not the modified new content).
            g3_kc = (base / "google3" / "third_party" / "cursor_plugins" /
                     "pstack" / "skills" / "keep-clean" / "SKILL.md")
            orig_kc = g3_kc.read_text(encoding="utf-8")
            _write(g3_kc, orig_kc + "\nMODIFIED_BY_FAILED_SYNC\n")
            real_replace = os.replace
            fired = [False]

            def _failing_once(src, dst):
                if not fired[0] and str(dst).endswith("aemu-pstack-pro.md"):
                    fired[0] = True
                    raise OSError("injected swap fault")
                return real_replace(src, dst)

            with patch.object(pbs.os, "replace", side_effect=_failing_once):
                with self.assertRaises(OSError):
                    pbs.sync_pstack_bundle(p_root, u_root)
            self.assertTrue(fired[0])
            self.assertEqual(diff_snapshots(before, snapshot_tree(p_root)), [])
            self.assertNotIn(
                "MODIFIED_BY_FAILED_SYNC",
                (p_root / "skills" / "keep_clean" /
                 "SKILL.md").read_text(encoding="utf-8"),
            )
            _write(g3_kc, orig_kc)

            # Fresh-destination rollback unlinks newly created leaves (`bak_f is None`).
            fresh_p = _make_plugin_root(base / "fresh_rb")
            fired_fresh = [False]

            def _fail_second_leaf(src, dst):
                if (not fired_fresh[0] and
                        str(dst).endswith("aemu-pstack-pro.md")):
                    fired_fresh[0] = True
                    raise OSError("injected fresh fault")
                return real_replace(src, dst)

            with patch.object(pbs.os, "replace", side_effect=_fail_second_leaf):
                with self.assertRaises(OSError):
                    pbs.sync_pstack_bundle(fresh_p, u_root)
            self.assertFalse(
                (fresh_p / "agents" / "aemu-pstack-fast.md").exists())
            self.assertFalse((fresh_p / "skills" / "keep_clean").exists())
            self.assertFalse((fresh_p / "third_party" / "pstack").exists())

    def test_high40_corrupt_existing_manifest_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            p_root = _make_plugin_root(base)
            u_root, _ = _make_upstream_fixture(base)
            # Seed native skill + initial bundle with retired dir.
            _write(
                p_root / "skills" / "my_native" / "SKILL.md",
                "---\nname: my-native\ndescription: Native\n"
                "disable-model-invocation: true\n---\n\nBody\n",
            )
            _write(
                p_root / FIRST_PARTY_SHARED_MANIFEST_RELPATH,
                json.dumps({
                    "schema_version": 1,
                    "skills": [],
                    "native_skill_dirs": ["my_native"],
                    "retired_skill_dirs": ["prior_retired"],
                    "files": {},
                }) + "\n",
            )
            pbs.sync_pstack_bundle(p_root, u_root)

            # Corrupt UPSTREAM.json -> sync must fail closed without touching disk.
            up_p = p_root / UPSTREAM_MANIFEST_RELPATH
            up_p.write_text("{not valid json", encoding="utf-8")
            corrupt_snap = snapshot_tree(p_root)
            with self.assertRaises(ValueError) as err_ctx:
                pbs.sync_pstack_bundle(p_root, u_root)
            self.assertIn("invalid existing manifest",
                          str(err_ctx.exception).lower())
            self.assertEqual(
                diff_snapshots(corrupt_snap, snapshot_tree(p_root)), [])
            self.assertTrue(
                (p_root / "skills" / "my_native" / "SKILL.md").is_file())

    def test_high41_hygiene_safety_schema_tools_ownership_and_no_escape_read(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            p_root = _make_plugin_root(base)
            u_root, _ = _make_upstream_fixture(base)
            pbs.sync_pstack_bundle(p_root, u_root)

            # 1. Non-UTF-8 LICENSE + non-UTF-8 SKILL.md + scalar/non-list tools.
            (p_root / "third_party" / "pstack" /
             "LICENSE").write_bytes(b"\xff\xfe\x00")
            (p_root / "skills" / "keep_clean" /
             "SKILL.md").write_bytes(b"\xff\xfe\x00")
            _write(
                p_root / "agents" / "scalar-tool.md",
                "---\nname: s\ntools: view_file\n---\nBody\n",
            )
            _write(
                p_root / "agents" / "int-tools.md",
                "---\nname: i\ntools: 123\n---\nBody\n",
            )
            _write(
                p_root / "agents" / "bad-elem.md",
                "---\nname: e\ntools: [read_file, 42]\n---\nBody\n",
            )
            # 2. Bad schema_version (bool True!), duplicate intra-manifest key,
            #    cross-manifest ownership violation, & /etc/passwd traversal key.
            outside_secret = base / "outside_secret.txt"
            _write(outside_secret, "SECRET")
            up_p = p_root / UPSTREAM_MANIFEST_RELPATH
            up_d = json.loads(up_p.read_text(encoding="utf-8"))
            up_d["schema_version"] = True
            up_d["files"]["third_party/pstack/UPSTREAM.json"] = "0" * 64
            up_d["files"]["/etc/passwd"] = "0" * 64
            up_d["files"]["../outside_secret.txt"] = "0" * 64
            up_d["files"]["skills/keep_clean/SKILL.md"] = "0" * 64
            up_d["skills"][0]["files"]["skills/wrong_owner/x.md"] = "0" * 64
            _write(up_p, json.dumps(up_d))

            fp_p = p_root / FIRST_PARTY_SHARED_MANIFEST_RELPATH
            fp_d = json.loads(fp_p.read_text(encoding="utf-8"))
            fp_d["schema_version"] = 2
            fp_d["files"]["third_party/pstack/LICENSE"] = "0" * 64
            _write(fp_p, json.dumps(fp_d))

            rep = pbs.check_pstack_bundle(p_root)
            self.assertFalse(rep["ok"])
            joined = "\n".join(rep["findings"])
            for needle in (
                    "Non-UTF-8 third_party/pstack/LICENSE",
                    "Non-UTF-8 text in skills/keep_clean/SKILL.md",
                    "Invalid tools field in agents/scalar-tool.md",
                    "Retired tools in agents/scalar-tool.md: ['view_file']",
                    "Invalid tools field in agents/int-tools.md",
                    "Invalid tools entry in agents/bad-elem.md",
                    "Invalid schema_version in third_party/pstack/UPSTREAM.json",
                    "Invalid schema_version in skills/first_party_shared_manifest.json",
                    "Disallowed file entry in third_party/pstack/UPSTREAM.json",
                    "Invalid file digest entry in third_party/pstack/UPSTREAM.json: '/etc/passwd'",
                    "Ownership violation in third_party/pstack/UPSTREAM.json",
                    "Ownership violation in skills/first_party_shared_manifest.json",
                    "Duplicate file entry in third_party/pstack/UPSTREAM.json",
            ):
                self.assertIn(needle,
                              joined,
                              msg=f"Missing {needle!r} in:\n{joined}")

            # Malformed JSON / non-object manifest / non-dict files / non-list skills.
            up_p.write_text(
                json.dumps({
                    "schema_version": 1,
                    "files": ["not-a-dict"],
                    "skills": "not-a-list",
                }),
                encoding="utf-8",
            )
            rep_types = pbs.check_pstack_bundle(p_root)
            self.assertIn("Invalid files map type",
                          "\n".join(rep_types["findings"]))
            up_p.write_text("{broken json", encoding="utf-8")
            fp_p.write_text("[]", encoding="utf-8")
            rep_bad = pbs.check_pstack_bundle(p_root)
            self.assertFalse(rep_bad["ok"])
            j_bad = "\n".join(rep_bad["findings"])
            self.assertIn("Malformed JSON", j_bad)
            self.assertIn("Manifest root must be object", j_bad)

    def test_medium42_43_44_cross_manifest_move_binary_png_and_agent_rewrite(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            p_root = _make_plugin_root(base)
            u_root, g3_up = _make_upstream_fixture(base)

            # Binary .png containing CRLF-like raw bytes (`\r\n`) + uppercase .MD.
            png_bytes = b"\x89PNG\r\n\x1a\n\x00\xff\r\nDATA"
            (g3_up / "skills" / "keep-extra" /
             "diagram.png").write_bytes(png_bytes)
            _write(g3_up / "skills" / "keep-extra" / "NOTES.MD",
                   "See `pstack-models.mdc`.\n")

            pbs.sync_pstack_bundle(p_root, u_root)
            self.assertEqual(
                (p_root / "skills" / "keep_extra" / "diagram.png").read_bytes(),
                png_bytes,
            )
            self.assertIn(
                "third_party/pstack/runtime.md",
                (p_root / "skills" / "keep_extra" /
                 "NOTES.MD").read_text(encoding="utf-8"),
            )
            chk = pbs.check_pstack_bundle(p_root)
            self.assertTrue(chk["ok"], msg=str(chk["findings"]))

            # Cross-manifest move: move `keep-extra` from upstream `keep` to `local`.
            _write(
                u_root / "skills" / "keep_extra" / "SKILL.md",
                "---\nname: keep-extra\ndescription: Moved local\n"
                "disable-model-invocation: true\n---\n\nMoved body.\n",
            )
            cls_p = u_root / "classification.json"
            cls_d = json.loads(cls_p.read_text(encoding="utf-8"))
            cls_d["categories"]["keep"].remove("keep-extra")
            cls_d["categories"]["local"]["keep-extra"] = {
                "dir": "keep_extra",
                "skill_name": "keep-extra",
            }
            _write(cls_p, json.dumps(cls_d))
            res_mv = pbs.sync_pstack_bundle(p_root, u_root)
            self.assertNotIn("keep_extra", res_mv["retired_skill_dirs"])
            chk_mv = pbs.check_pstack_bundle(p_root)
            self.assertTrue(chk_mv["ok"], msg=str(chk_mv["findings"]))

            # Agent dual-root deduplication & vendored wording in real plugin.
            real_pro = (REAL_PLUGIN_DIR / "agents" /
                        "aemu-pstack-pro.md").read_text(encoding="utf-8")
            self.assertNotIn("personal `pstack` Jetski plugin", real_pro)
            self.assertNotIn("via dual-root resolution", real_pro)
            self.assertNotIn("skills/poteto-mode/", real_pro)
            self.assertIn(
                "third_party/pstack/references/upstream-poteto-mode-skill.md",
                real_pro,
            )

    def test_non_ascii_utf8_paths_and_content_roundtrip(self) -> None:
        """Covers sync/check under non-ASCII directory path & UTF-8 content."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "täst_中文_🚀"
            base.mkdir()
            p_root = _make_plugin_root(base)
            u_root, g3_up = _make_upstream_fixture(base)
            _write(
                g3_up / "skills" / "keep-clean" / "SKILL.md",
                "---\nname: keep-clean\n"
                "description: Clean UTF-8 résumé 日本語 test skill\n"
                "disable-model-invocation: true\n---\n\n"
                "# Café notes 🚀\n\nBody with naïve Unicode.\n",
            )
            res = pbs.sync_pstack_bundle(p_root, u_root)
            self.assertEqual(res["skills_count"], 5)
            chk = pbs.check_pstack_bundle(p_root)
            self.assertTrue(chk["ok"], msg=str(chk["findings"]))
            body = (p_root / "skills" / "keep_clean" /
                    "SKILL.md").read_text(encoding="utf-8")
            self.assertIn("Café notes 🚀", body)

    def test_review_fixes_mit_boundary_utf8_untracked_and_rollback(
            self) -> None:
        """Regression tests for LICENSE word boundary, UTF-8 errors,
        untracked skills protection, tier-limit bounds, CLI preview, and
        BaseException rollback."""
        import argparse
        from commands.harness.pstack_bundle_cmd import run_harness_pstack_bundle

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            p_root = _make_plugin_root(base)
            u_root, g3_up = _make_upstream_fixture(base)

            # 1. Word-bounded MIT LICENSE rejects LIMITED/LIMITATION disclaimers.
            orig_lic = (g3_up / "LICENSE").read_bytes()
            bsd_text = "BSD License\nINCLUDING, BUT NOT LIMITED TO...\n"
            _write(g3_up / "LICENSE", bsd_text)
            with self.assertRaisesRegex(ValueError, "word-bounded 'MIT'"):
                pbs.sync_pstack_bundle(p_root, u_root)
            (g3_up / "LICENSE").write_bytes(orig_lic)

            pbs.sync_pstack_bundle(p_root, u_root)
            self.assertTrue(pbs.check_pstack_bundle(p_root)["ok"])

            # Check also rejects "LIMITED" inside LICENSE.
            lic_dst = p_root / "third_party" / "pstack" / "LICENSE"
            saved_lic = lic_dst.read_bytes()
            lic_dst.write_text(bsd_text, encoding="utf-8")
            chk_lic = pbs.check_pstack_bundle(p_root)
            self.assertFalse(chk_lic["ok"])
            self.assertIn("Missing or non-MIT third_party/pstack/LICENSE",
                          chk_lic["findings"])
            lic_dst.write_bytes(saved_lic)

            # 2. Tier-limit message includes both actual count and limit.
            errs = pbh.validate_skill_md(
                "skills/poteto_mode/SKILL.md",
                "---\nname: poteto-mode\ndescription: x\n"
                "disable-model-invocation: true\n---\n" + ("x\n" * 105),
                "poteto_mode",
                "poteto-mode",
                "aemu_adapted",
                set(),
            )
            self.assertTrue(
                any("(109 > 99 lines)" in e or "> 99 lines)" in e for e in errs),
                msg=str(errs),
            )

            # 3. Non-UTF-8 file under declarative dir fails check (no silent skip).
            bad_rule = p_root / "rules" / "bad_bytes.md"
            bad_rule.parent.mkdir(parents=True, exist_ok=True)
            bad_rule.write_bytes(b"\xff\xfeinvalid")
            chk_bad = pbs.check_pstack_bundle(p_root)
            self.assertFalse(chk_bad["ok"])
            self.assertTrue(
                any("Non-UTF-8 text in rules/bad_bytes.md" in f
                    for f in chk_bad["findings"]),
                msg=str(chk_bad["findings"]),
            )
            # 4. Non-JSON CLI summary surfaces finding text + next-step hint.
            cli_out = run_harness_pstack_bundle(
                argparse.Namespace(
                    sync=False,
                    check=True,
                    upstream_root=None,
                    plugin_dir=str(p_root),
                    json=False,
                ),
                render_output=False,
            )
            self.assertEqual(cli_out["status"], "error")
            self.assertIn("Non-UTF-8 text in rules/bad_bytes.md",
                          cli_out["summary"])
            self.assertIn("--json", cli_out["summary"])
            bad_rule.unlink()

            # 5. Non-UTF-8 upstream file raises ValueError naming relative path.
            bad_src = g3_up / "skills" / "keep-clean" / "broken.md"
            bad_src.write_bytes(b"\xff\xfe")
            with self.assertRaisesRegex(
                    ValueError, r"Non-UTF-8 text in skills/keep_clean/broken\.md"):
                pbs.sync_pstack_bundle(p_root, u_root)
            bad_src.unlink()

            # 6. Untracked local skills/<dir> refused before staging/mutation.
            untracked = p_root / "skills" / "my_untracked_skill"
            _write(untracked / "SKILL.md", "keep me safe\n")
            with self.assertRaisesRegex(
                    ValueError, r"my_untracked_skill.*native_skill_dirs"):
                pbs.sync_pstack_bundle(p_root, u_root)
            self.assertTrue((untracked / "SKILL.md").is_file())
            import shutil
            shutil.rmtree(untracked)

            # 7. KeyboardInterrupt (BaseException) mid-swap triggers rollback.
            snap_before = snapshot_tree(p_root)
            real_replace = os.replace
            calls = {"n": 0}

            def _interrupt_replace(src: object, dst: object) -> None:
                calls["n"] += 1
                if calls["n"] == 4:
                    raise KeyboardInterrupt("simulated ctrl-c")
                real_replace(src, dst)

            with patch.object(os, "replace", side_effect=_interrupt_replace):
                with self.assertRaises(KeyboardInterrupt):
                    pbs.sync_pstack_bundle(p_root, u_root)
            self.assertEqual(diff_snapshots(snap_before, snapshot_tree(p_root)),
                             [])

            # 8. OSError restoring one item does not abort restoring others.
            rb_calls = {"n": 0, "fail_once": True}

            def _partial_rollback_replace(src: object, dst: object) -> None:
                rb_calls["n"] += 1
                if rb_calls["n"] == 4:
                    raise KeyboardInterrupt("boom")
                # Fail first rollback restore (non-fatal OSError); others run.
                if rb_calls["n"] == 5 and rb_calls["fail_once"]:
                    rb_calls["fail_once"] = False
                    raise OSError("restore blocked on one dir")
                real_replace(src, dst)

            with patch.object(os,
                              "replace",
                              side_effect=_partial_rollback_replace):
                with self.assertRaises(KeyboardInterrupt):
                    pbs.sync_pstack_bundle(p_root, u_root)
            # Earlier-swapped `third_party/pstack` was still restored!
            self.assertTrue(
                (p_root / "third_party" / "pstack" / "LICENSE").is_file())
            # Clean up any preserved sync backup dir in `p_root.parent`.
            for leftover in p_root.parent.glob(f".{p_root.name}_sync_*"):
                shutil.rmtree(leftover, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
