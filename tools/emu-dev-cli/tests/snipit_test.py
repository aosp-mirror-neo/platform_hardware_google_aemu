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

"""Unit tests for `lib.snipit` and `commands.snipit`."""

import argparse
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from commands import snipit as snipit_cmd
from lib import snipit as snipit_lib


def _make_minimal_png(width: int = 800, height: int = 600) -> bytes:
    ihdr_data = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", 13)
        + b"IHDR"
        + ihdr_data
        + b"\x00\x00\x00\x00"
    )


def _make_minimal_gif(width: int = 640, height: int = 480) -> bytes:
    return b"GIF89a" + struct.pack("<HH", width, height) + b"\x00\x00\x00;"


def _make_minimal_jpeg(width: int = 1024, height: int = 768) -> bytes:
    app0 = b"\xff\xe0" + struct.pack(">H", 6) + b"JFIF"
    sof0 = b"\xff\xc0" + struct.pack(">HBHHB", 8, 8, height, width, 3)
    return b"\xff\xd8" + app0 + sof0 + b"\xff\xd9"


def _make_minimal_webp_vp8x(width: int = 400, height: int = 300) -> bytes:
    w_minus_1 = (width - 1).to_bytes(3, "little")
    h_minus_1 = (height - 1).to_bytes(3, "little")
    vp8x_payload = b"\x00\x00\x00\x00" + w_minus_1 + h_minus_1
    return b"RIFF" + struct.pack("<I", 22) + b"WEBP" + b"VP8X" + struct.pack("<I", 10) + vp8x_payload


class SnipitLibTest(unittest.TestCase):
    """Tests for cross-platform SnipIt upload and image inspection helpers."""

    def test_validate_image_file_supported_formats(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            for ext, expected_mime in (
                (".png", "image/png"),
                (".jpg", "image/jpeg"),
                (".jpeg", "image/jpeg"),
                (".webp", "image/webp"),
                (".gif", "image/gif"),
            ):
                p = Path(tmpdir) / f"sample{ext}"
                p.write_bytes(_make_minimal_png())
                abs_path, mime_type, size_bytes = snipit_lib.validate_image_file(str(p))
                self.assertEqual(abs_path, os.path.abspath(str(p)))
                self.assertEqual(mime_type, expected_mime)
                self.assertGreater(size_bytes, 0)

    def test_validate_image_file_rejects_missing_empty_and_video(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            with self.assertRaises(FileNotFoundError):
                snipit_lib.validate_image_file(os.path.join(tmpdir, "missing.png"))

            empty_file = Path(tmpdir) / "empty.png"
            empty_file.write_bytes(b"")
            with self.assertRaises(ValueError):
                snipit_lib.validate_image_file(str(empty_file))

            video_file = Path(tmpdir) / "clip.mp4"
            video_file.write_bytes(b"mp4-bytes")
            with self.assertRaisesRegex(ValueError, "emu-dev-cli screencast"):
                snipit_lib.validate_image_file(str(video_file))

            with self.assertRaises(ValueError):
                snipit_lib.validate_image_file(tmpdir)

    def test_validate_scale_factor_and_display_px(self) -> None:
        self.assertEqual(snipit_lib.validate_scale_factor(1.0), 1.0)
        self.assertEqual(snipit_lib.validate_scale_factor(2.0), 2.0)
        self.assertEqual(snipit_lib.display_px(900, 1.0), 900)
        self.assertEqual(snipit_lib.display_px(900, 2.0), 450)
        self.assertEqual(snipit_lib.display_px(1, 4.0), 1)

        for bad_scale in (0.0, 0.5, -1.0, float("nan"), float("inf")):
            with self.assertRaisesRegex(ValueError, "--device-scale-factor"):
                snipit_lib.validate_scale_factor(bad_scale)

    def test_detect_image_dimensions_across_formats(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cases = [
                ("a.png", _make_minimal_png(1280, 720), (1280, 720)),
                ("b.gif", _make_minimal_gif(320, 240), (320, 240)),
                ("c.jpg", _make_minimal_jpeg(1920, 1080), (1920, 1080)),
                ("d.webp", _make_minimal_webp_vp8x(450, 900), (450, 900)),
            ]
            for name, raw_bytes, expected in cases:
                path = Path(tmpdir) / name
                path.write_bytes(raw_bytes)
                self.assertEqual(snipit_lib.detect_image_dimensions(str(path)), expected)

    def test_parse_reservation_response_handles_xssi_and_rejects_sso_login(self) -> None:
        raw = (
            ")]}'\n"
            '{"upload_url": "https://api-dot-screenshot.googleplex.com/_ah/upload/tok9", '
            '"image": {"imageid": "nq5AEPvx7hNkeed"}}'
        )
        self.assertEqual(
            snipit_lib.parse_reservation_response(raw),
            (
                "nq5AEPvx7hNkeed",
                "https://api-dot-screenshot.googleplex.com/_ah/upload/tok9",
            ),
        )
        self.assertIsNone(
            snipit_lib.parse_reservation_response(
                "<html>Redirecting to login.corp.google.com</html>"
            )
        )
        self.assertIsNone(
            snipit_lib.parse_reservation_response('{"image": {"imageid": "only_id"}}')
        )

    def test_write_multipart_body_and_unicode_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            unicode_dir = Path(tmpdir) / "目录_测试_🚀_é"
            unicode_dir.mkdir()
            img = unicode_dir / "测试_🚀_é.png"
            png_bytes = _make_minimal_png(900, 1800)
            img.write_bytes(png_bytes)

            reserve_file = os.path.join(tmpdir, "reserve.txt")
            snipit_lib.write_reserve_body(reserve_file, "标题_测试_🚀_é")
            self.assertIn(
                "%E6%A0%87%E9%A2%98", Path(reserve_file).read_text(encoding="utf-8")
            )

            body_file = os.path.join(tmpdir, "body.bin")
            total_bytes = snipit_lib.write_multipart_body(
                body_file=body_file,
                image_id="img_123",
                image_path=str(img),
                mime_type="image/png",
                dimensions=(900, 1800),
                device_scale_factor=2.0,
                boundary="TestSnipitBoundary",
            )
            payload = Path(body_file).read_bytes()
            self.assertEqual(total_bytes, len(payload))
            self.assertIn(b'name="imageid"\r\n\r\nimg_123\r\n', payload)
            self.assertIn(b'name="width"\r\n\r\n450\r\n', payload)
            self.assertIn(b'name="height"\r\n\r\n900\r\n', payload)
            self.assertIn('filename="测试_🚀_é.png"'.encode("utf-8"), payload)
            self.assertIn(b"Content-Type: image/png\r\n\r\n" + png_bytes, payload)
            self.assertTrue(payload.endswith(b"\r\n--TestSnipitBoundary--\r\n"))

    def test_prime_snipit_cookies_redacts_secrets_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            jar_path = os.path.join(tmpdir, "cookies.json")
            failed_proc = subprocess.CompletedProcess(
                args=["gosso"],
                returncode=1,
                stdout="",
                stderr="SSO ticket expired; SACSID=top_secret_cookie",
            )
            with (
                patch("lib.snipit.run_gosso", return_value=failed_proc),
                patch("platform.system", return_value="Windows"),
                self.assertRaises(RuntimeError) as cm,
            ):
                snipit_lib.prime_snipit_cookies(
                    r"C:\Program Files\Google\gosso\gosso.exe", jar_path, {}
                )
            msg = str(cm.exception)
            self.assertIn("exit 1: SSO ticket expired", msg)
            self.assertNotIn("top_secret_cookie", msg)
            self.assertIn("googet install gosso", msg)

    def test_upload_snipit_reserves_fresh_url_on_transport_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            img = Path(tmpdir) / "adh_toolbar.png"
            img.write_bytes(_make_minimal_png(450, 900))

            soecks_calls: list[str] = []
            gosso_calls: list[str] = []

            def fake_soecks(_bin, url, _body, _headers, _cookies):
                soecks_calls.append(url)
                if url == snipit_lib.RESERVE_IMAGE_URL:
                    return (
                        True,
                        '{"upload_url": "https://api-dot-screenshot.googleplex.com/_ah/upload/tok_1", '
                        '"image": {"imageid": "firstId111"}}',
                        "",
                    )
                return (
                    False,
                    "",
                    "POST https://api-dot-screenshot.googleplex.com/_ah/upload/tok_1 failed",
                )

            def fake_gosso_post(_bin, url, _body, _headers, _jar, _env):
                gosso_calls.append(url)
                if url == snipit_lib.RESERVE_IMAGE_URL:
                    return (
                        True,
                        '{"upload_url": "https://api-dot-screenshot.googleplex.com/_ah/upload/tok_2", '
                        '"image": {"imageid": "secondId222"}}',
                        "",
                    )
                return True, '{"status": "ok"}', "HTTP 200"

            with (
                patch("lib.snipit.find_gosso_binary", return_value="/usr/local/bin/gosso"),
                patch(
                    "lib.snipit.find_uplink_soecks_binary",
                    return_value="/usr/local/bin/uplink-soecks",
                ),
                patch("lib.snipit.find_sso_client_binary", return_value=None),
                patch(
                    "lib.snipit.prime_snipit_cookies",
                    return_value={"SACSID": "s1", "xsrf-token": "x1"},
                ),
                patch("lib.snipit._upload_via_uplink_soecks", side_effect=fake_soecks),
                patch("lib.snipit._upload_via_gosso", side_effect=fake_gosso_post),
            ):
                res = snipit_lib.upload_snipit(
                    str(img), title="ADH: AI Glasses Toolbar", device_scale_factor=2.0
                )

            self.assertEqual(res.image_id, "secondId222")
            self.assertEqual(res.shortlink, "snipit/secondId222")
            self.assertEqual(
                res.url, f"{snipit_lib.SNIPIT_WEB_BASE_URL}/secondId222"
            )
            self.assertEqual(res.transport, "gosso")
            self.assertEqual(
                soecks_calls,
                [
                    snipit_lib.RESERVE_IMAGE_URL,
                    "https://api-dot-screenshot.googleplex.com/_ah/upload/tok_1",
                ],
            )
            self.assertEqual(
                gosso_calls,
                [
                    snipit_lib.RESERVE_IMAGE_URL,
                    "https://api-dot-screenshot.googleplex.com/_ah/upload/tok_2",
                ],
            )


class SnipitCommandTest(unittest.TestCase):
    """Tests CLI argument parsing and JSON/human output for `emu-dev-cli snipit`."""

    def _build_parser(self) -> argparse.ArgumentParser:
        root = argparse.ArgumentParser(prog="emu-dev-cli")
        root.add_argument("--json", action="store_true")
        sub = root.add_subparsers(dest="subcommand")
        snipit_cmd.register_parser(sub)
        return root

    def test_parser_preserves_root_and_subcommand_json_flag(self) -> None:
        parser = self._build_parser()
        args_before = parser.parse_args(["--json", "snipit", "ui.png"])
        self.assertTrue(args_before.json)
        self.assertEqual(args_before.image_file, "ui.png")

        args_after = parser.parse_args(
            [
                "snipit",
                "ui.png",
                "--title",
                "Toolbar",
                "--device-scale-factor",
                "2",
                "--json",
            ]
        )
        self.assertTrue(args_after.json)
        self.assertEqual(args_after.title, "Toolbar")
        self.assertEqual(args_after.device_scale_factor, 2.0)

    def test_run_snipit_cmd_dry_run_and_json_success(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            img = Path(tmpdir) / "测试_🚀_é.png"
            img.write_bytes(_make_minimal_png())
            parser = self._build_parser()

            dry_args = parser.parse_args(["--json", "snipit", str(img), "--dry-run"])
            dry_buf = io.StringIO()
            with (
                patch(
                    "commands.snipit.inspect_transports",
                    return_value={
                        "platform": "darwin",
                        "gosso_bin": "/usr/local/bin/gosso",
                        "uplink_soecks_bin": "/usr/local/bin/uplink-soecks",
                        "sso_client_bin": None,
                        "transports": ["uplink-soecks", "gosso", "urllib"],
                    },
                ),
                patch("sys.stdout", dry_buf),
            ):
                dry_res = dry_args._command_instance.execute(dry_args)
            self.assertEqual(dry_res.exit_code, 0)
            dry_payload = json.loads(dry_buf.getvalue())
            self.assertTrue(dry_payload["dry_run"])
            self.assertEqual(dry_payload["mime_type"], "image/png")

            up_args = parser.parse_args(["--json", "snipit", str(img)])
            expected_url = f"{snipit_lib.SNIPIT_WEB_BASE_URL}/abcXYZ123"
            fake_res = snipit_lib.SnipitUploadResult(
                url=expected_url,
                shortlink="snipit/abcXYZ123",
                image_id="abcXYZ123",
                title="测试_🚀_é.png",
                source_file=str(img),
                mime_type="image/png",
                size_bytes=len(img.read_bytes()),
                transport="gosso",
            )
            stdout_buf = io.StringIO()
            with (
                patch("commands.snipit.ensure_utf8_stdio") as mock_utf8,
                patch("commands.snipit.upload_snipit", return_value=fake_res),
                patch("sys.stdout", stdout_buf),
            ):
                res = up_args._command_instance.execute(up_args)

            mock_utf8.assert_called_once()
            self.assertEqual(res.exit_code, 0)
            payload = json.loads(stdout_buf.getvalue())
            self.assertEqual(payload["status"], "success")
            self.assertEqual(payload["shortlink"], "snipit/abcXYZ123")
            self.assertEqual(payload["trailer"], "Screenshot: snipit/abcXYZ123")
            self.assertEqual(payload["url"], expected_url)
            self.assertEqual(payload["id"], "abcXYZ123")


if __name__ == "__main__":
    unittest.main()
