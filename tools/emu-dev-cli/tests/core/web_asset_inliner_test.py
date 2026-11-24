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
"""Hermetic unit tests for `core.web.asset_inliner.MemoizedAssetInliner`."""

from __future__ import annotations

import base64
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core.web.asset_inliner import (
    DEFAULT_MAX_ASSET_BYTES,
    InlinedAssetResult,
    MAX_INLINED_ASSET_TOTAL_BYTES,
    MemoizedAssetInliner,
    SUPPORTED_IMAGE_MIME_TYPES,
)


class AssetInlinerConstantsAndInitTest(unittest.TestCase):
    """Tests module constants, defaults, and constructor validation."""

    def test_default_limits_and_supported_mime_types(self) -> None:
        self.assertEqual(DEFAULT_MAX_ASSET_BYTES, 512 * 1024)
        self.assertEqual(MAX_INLINED_ASSET_TOTAL_BYTES, 4 * 1024 * 1024)
        self.assertEqual(SUPPORTED_IMAGE_MIME_TYPES[".png"], "image/png")
        self.assertEqual(SUPPORTED_IMAGE_MIME_TYPES[".svg"], "image/svg+xml")
        self.assertEqual(set(SUPPORTED_IMAGE_MIME_TYPES), {".png", ".svg"})

    def test_constructor_validation_and_properties(self) -> None:
        with self.assertRaises(ValueError):
            MemoizedAssetInliner([])
        with self.assertRaises(ValueError):
            MemoizedAssetInliner(["/tmp"], max_asset_bytes=-1)
        with self.assertRaises(ValueError):
            MemoizedAssetInliner(["/tmp"], max_total_bytes=-1)

        inliner = MemoizedAssetInliner(["/tmp"],
                                       max_asset_bytes=1024,
                                       max_total_bytes=4096)
        self.assertEqual(inliner.allowed_roots, (Path("/tmp"),))
        self.assertEqual(inliner.max_asset_bytes, 1024)
        self.assertEqual(inliner.max_total_bytes, 4096)
        self.assertEqual(inliner.total_bytes_inlined, 0)
        self.assertEqual(inliner.remaining_budget_bytes, 4096)
        self.assertEqual(inliner.cached_count, 0)
        self.assertEqual(inliner.cached_uris(), {})

        res_ok = InlinedAssetResult(ref="./a.svg",
                                    data_uri="data:image/svg+xml;base64,")
        res_err = InlinedAssetResult(ref="./bad.svg",
                                     data_uri=None,
                                     reason="not_found")
        self.assertTrue(res_ok.ok)
        self.assertFalse(res_err.ok)


class MemoizedAssetInlinerBehaviorTest(unittest.TestCase):
    """Tests confinement, Unicode names, deduplication, and byte budgets."""

    def test_inlines_svg_and_png_with_utf8_math_and_deduplicates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            sub = root / "diagrams"
            sub.mkdir()
            svg_bytes = (
                '<svg xmlns="http://www.w3.org/2000/svg">'
                "<text>测试_🚀_é → ∧ ∨ ∀ ≤ ↦</text></svg>").encode("utf-8")
            svg_file = sub / "state_测试_🚀_é.svg"
            svg_file.write_bytes(svg_bytes)

            png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRfake"
            png_file = root / "SHOT.PNG"
            png_file.write_bytes(png_bytes)

            inliner = MemoizedAssetInliner([root])
            first = inliner.inline_asset("./diagrams/state_测试_🚀_é.svg", root)
            self.assertTrue(first.ok)
            self.assertEqual(first.reason, "ok")
            self.assertFalse(first.deduplicated)
            self.assertEqual(first.mime_type, "image/svg+xml")
            self.assertEqual(first.canonical_path, svg_file)
            self.assertEqual(first.raw_bytes, len(svg_bytes))
            expected_svg_uri = ("data:image/svg+xml;base64," +
                                base64.b64encode(svg_bytes).decode("ascii"))
            self.assertEqual(first.data_uri, expected_svg_uri)
            self.assertEqual(inliner.total_bytes_inlined, len(svg_bytes))
            self.assertEqual(inliner.cached_count, 1)

            # Repeated access via equivalent path & fragment/query reuses cache
            # without double-charging `total_bytes_inlined`.
            dup = inliner.inline_asset("diagrams/./state_测试_🚀_é.svg?v=2#layer1",
                                       root)
            self.assertTrue(dup.ok)
            self.assertTrue(dup.deduplicated)
            self.assertEqual(dup.reason, "cached")
            self.assertEqual(dup.data_uri, expected_svg_uri)
            self.assertEqual(inliner.total_bytes_inlined, len(svg_bytes))
            self.assertEqual(inliner.cached_count, 1)

            # Inline uppercase PNG relative to a subdirectory using `..`.
            png_res = inliner.inline_asset("../SHOT.PNG", sub)
            self.assertTrue(png_res.ok)
            self.assertEqual(png_res.mime_type, "image/png")
            expected_png_uri = ("data:image/png;base64," +
                                base64.b64encode(png_bytes).decode("ascii"))
            self.assertEqual(png_res.data_uri, expected_png_uri)
            self.assertEqual(inliner.inline_uri("./SHOT.PNG", root),
                             expected_png_uri)
            self.assertEqual(inliner.total_bytes_inlined,
                             len(svg_bytes) + len(png_bytes))
            self.assertEqual(inliner.cached_count, 2)
            snapshot = inliner.cached_uris()
            self.assertEqual(snapshot[str(svg_file)], expected_svg_uri)
            self.assertEqual(snapshot[str(png_file)], expected_png_uri)

            # Reset clears memo cache and reclaims full budget.
            inliner.reset()
            self.assertEqual(inliner.cached_count, 0)
            self.assertEqual(inliner.total_bytes_inlined, 0)
            self.assertEqual(inliner.remaining_budget_bytes,
                             MAX_INLINED_ASSET_TOTAL_BYTES)

    def test_zero_byte_asset_and_read_error_handling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            empty_png = root / "empty.png"
            empty_png.write_bytes(b"")
            inliner = MemoizedAssetInliner([root])
            res = inliner.inline_asset("./empty.png", root)
            self.assertFalse(res.ok)
            self.assertEqual(res.reason, "empty_asset")
            self.assertIsNone(res.data_uri)
            self.assertEqual(res.raw_bytes, 0)
            self.assertEqual(inliner.cached_count, 0)

            broken = root / "unreadable.svg"
            broken.write_bytes(b"<svg/>")
            real_open = Path.open

            def scoped_open(path_self: Path, *args: object,
                            **kwargs: object) -> object:
                if path_self.resolve() == broken:
                    raise OSError("io fail")
                return real_open(path_self, *args,
                                 **kwargs)  # type: ignore[arg-type]

            with patch.object(Path, "open", new=scoped_open):
                err = inliner.inline_asset("./unreadable.svg", root)
                # Confirm unrelated `Path.open` calls are unaffected.
                self.assertEqual(empty_png.read_bytes(), b"")
            self.assertFalse(err.ok)
            self.assertEqual(err.reason, "read_error")

    def test_rejects_invalid_refs_schemes_abs_paths_and_extensions(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "notes.txt").write_text("hi", encoding="utf-8")
            (root / "photo.jpg").write_bytes(b"\xff\xd8\xff")
            inliner = MemoizedAssetInliner([root])

            cases = [
                ("", "invalid_ref"),
                ("   ", "invalid_ref"),
                ("./a\x00.svg", "invalid_ref"),
                ("#only-fragment", "invalid_ref"),
                ("?only=query", "invalid_ref"),
                ("https://example.com/a.svg", "unsupported_scheme"),
                ("http://example.com/a.png", "unsupported_scheme"),
                ("data:image/svg+xml;base64,abc", "unsupported_scheme"),
                ("javascript:alert(1)", "unsupported_scheme"),
                ("file:///etc/passwd.svg", "unsupported_scheme"),
                ("//cdn.example.com/a.png", "unsupported_scheme"),
                ("\\\\server\\share\\a.png", "unsupported_scheme"),
                ("C:\\temp\\a.svg", "unsupported_scheme"),
                ("c%3A\\a.svg", "unsupported_scheme"),
                ("https%3A//evil.example/a.svg", "unsupported_scheme"),
                ("/etc/secret.svg", "outside_roots"),
                ("\\etc\\secret.svg", "outside_roots"),
                ("~/secret.svg", "outside_roots"),
                ("%2Fetc%2Fsecret.svg", "outside_roots"),
                ("foo%00.svg", "invalid_ref"),
                ("./notes.txt", "unsupported_extension"),
                ("./photo.jpg", "unsupported_extension"),
                ("./missing.svg", "not_found"),
            ]
            for ref, expected_reason in cases:
                with self.subTest(ref=ref):
                    res = inliner.inline_asset(ref, root)
                    self.assertFalse(res.ok)
                    self.assertEqual(res.reason, expected_reason)
                    self.assertIsNone(inliner.inline_uri(ref, root))

            # Directory matching `.svg` suffix returns `not_found`.
            dir_svg = root / "folder.svg"
            dir_svg.mkdir()
            self.assertEqual(
                inliner.inline_asset("./folder.svg", root).reason, "not_found")

    def test_blocks_traversal_symlink_escape_and_symlink_ext_spoofing(
        self,) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            allowed = base / "allowed"
            outside = base / "outside"
            allowed.mkdir()
            outside.mkdir()

            secret_svg = outside / "secret.svg"
            secret_svg.write_bytes(b"<svg>secret</svg>")
            secret_txt = allowed / "secret.txt"
            secret_txt.write_text("top secret", encoding="utf-8")

            escape_link = allowed / "escape.svg"
            escape_link.symlink_to(secret_svg)
            spoof_link = allowed / "spoof.svg"
            spoof_link.symlink_to(secret_txt)
            good_svg = allowed / "real.svg"
            good_svg.write_bytes(b"<svg/>")
            inside_link = allowed / "alias.svg"
            inside_link.symlink_to(good_svg)

            inliner = MemoizedAssetInliner([allowed])
            self.assertEqual(
                inliner.inline_asset("../outside/secret.svg", allowed).reason,
                "outside_roots",
            )
            self.assertEqual(
                inliner.inline_asset("%2e%2e/outside/secret.svg",
                                     allowed).reason,
                "outside_roots",
            )
            self.assertEqual(
                inliner.inline_asset("./escape.svg", allowed).reason,
                "outside_roots",
            )
            # Base directory itself outside allowed roots must fail closed.
            self.assertEqual(
                inliner.inline_asset("./secret.svg", outside).reason,
                "outside_roots",
            )
            # Symlink named `.svg` pointing to `.txt` inside root is blocked!
            self.assertEqual(
                inliner.inline_asset("./spoof.svg", allowed).reason,
                "unsupported_extension",
            )
            # Symlink inside root deduplicates with canonical target!
            r1 = inliner.inline_asset("./real.svg", allowed)
            r2 = inliner.inline_asset("./alias.svg", allowed)
            self.assertTrue(r1.ok and r2.ok)
            self.assertFalse(r1.deduplicated)
            self.assertTrue(r2.deduplicated)
            self.assertEqual(inliner.cached_count, 1)
            self.assertEqual(inliner.total_bytes_inlined, len(b"<svg/>"))

    def test_enforces_per_asset_and_cumulative_byte_ceilings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            exact_svg = root / "exact.svg"
            exact_svg.write_bytes(b"a" * 64)
            too_big = root / "big.svg"
            too_big.write_bytes(b"b" * 100)
            second = root / "second.png"
            second.write_bytes(b"c" * 40)
            overflow = root / "overflow.png"
            overflow.write_bytes(b"d" * 20)

            inliner = MemoizedAssetInliner([root],
                                           max_asset_bytes=64,
                                           max_total_bytes=100)

            r_big = inliner.inline_asset("./big.svg", root)
            self.assertFalse(r_big.ok)
            self.assertEqual(r_big.reason, "asset_too_large")
            self.assertEqual(r_big.raw_bytes, 100)
            self.assertEqual(inliner.total_bytes_inlined, 0)

            r_exact = inliner.inline_asset("./exact.svg", root)
            self.assertTrue(r_exact.ok)
            self.assertEqual(inliner.total_bytes_inlined, 64)
            self.assertEqual(inliner.remaining_budget_bytes, 36)

            r_over = inliner.inline_asset("./second.png", root)
            self.assertFalse(r_over.ok)
            self.assertEqual(r_over.reason, "budget_exceeded")
            self.assertEqual(r_over.raw_bytes, 40)
            self.assertEqual(inliner.total_bytes_inlined, 64)

            # Smaller asset fitting inside remaining 36-byte budget succeeds.
            r_fit = inliner.inline_asset("./overflow.png", root)
            self.assertTrue(r_fit.ok)
            self.assertEqual(inliner.total_bytes_inlined, 84)
            self.assertEqual(inliner.remaining_budget_bytes, 16)

            # Cached asset still resolves even when budget is nearly exhausted!
            r_cached = inliner.inline_asset("./exact.svg", root)
            self.assertTrue(r_cached.ok)
            self.assertTrue(r_cached.deduplicated)
            self.assertEqual(inliner.total_bytes_inlined, 84)


if __name__ == "__main__":
    unittest.main()
