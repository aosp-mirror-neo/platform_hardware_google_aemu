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

"""CLI command for uploading local screenshots to screenshot.googleplex.com (SnipIt)."""

from __future__ import annotations

import argparse
import os
from typing import Any

from core.command import Command, CommandResult
from core.context import ExecutionContext
from lib.corp_sso import build_media_dry_run_payload
from lib.output import ensure_utf8_stdio, print_result, print_status
from lib.snipit import (
    get_platform_auth_hint,
    inspect_transports,
    upload_snipit,
    validate_image_file,
    validate_scale_factor,
)


class SnipitCommand(Command[argparse.Namespace, dict[str, Any]]):
    """Uploads a local static image to screenshot.googleplex.com (SnipIt)."""

    name = "snipit"
    help = "Upload a local screenshot (.png, .jpg, .jpeg, .webp, .gif) to SnipIt"
    description = (
        "Uploads a local static screenshot (.png, .jpg, .jpeg, .webp, .gif) to "
        "screenshot.googleplex.com (SnipIt) and returns the shareable shortlink and URL."
    )

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "image_file",
            help="Path to the local image file (.png, .jpg, .jpeg, .webp, or .gif) to upload",
        )
        parser.add_argument(
            "-t",
            "--title",
            default="",
            help="Optional title for the SnipIt upload (defaults to the image filename)",
        )
        parser.add_argument(
            "--device-scale-factor",
            type=float,
            default=1.0,
            help="Device pixel scale factor of the capture (e.g. 2 for 2x HiDPI displays; default: 1)",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Validate the image file and inspect local corporate auth transports without uploading",
        )
        parser.add_argument(
            "--json",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Output results in machine-readable JSON format",
        )

    def execute(
        self, args: argparse.Namespace, ctx: ExecutionContext | None = None
    ) -> CommandResult[dict[str, Any]]:
        del ctx
        return run_snipit_cmd(args)


def register_parser(subparsers: argparse._SubParsersAction) -> None:
    """Registers the `snipit` subcommand parser."""
    SnipitCommand().register(subparsers)


def _emit_dry_run_result(
    *,
    abs_path: str,
    mime_type: str,
    size_bytes: int,
    resolved_title: str,
    scale_factor: float,
    json_mode: bool,
) -> CommandResult[dict[str, Any]]:
    """Emits `--dry-run` validation and corporate transport diagnostics."""
    payload, is_error = build_media_dry_run_payload(
        action="snipit",
        abs_path=abs_path,
        mime_type=mime_type,
        size_bytes=size_bytes,
        resolved_title=resolved_title,
        diag=inspect_transports(),
        auth_hint=get_platform_auth_hint(),
        json_mode=json_mode,
        extra_fields={"device_scale_factor": scale_factor},
    )
    return print_result(payload, json_mode=json_mode, is_error=is_error)


def run_snipit_cmd(args: argparse.Namespace) -> CommandResult[dict[str, Any]]:
    """Executes `emu-dev-cli snipit <image_file>`."""
    ensure_utf8_stdio()
    json_mode = bool(getattr(args, "json", False))
    image_arg = getattr(args, "image_file", "")
    title_arg = getattr(args, "title", "")
    raw_scale = getattr(args, "device_scale_factor", 1.0)
    dry_run = bool(getattr(args, "dry_run", False))

    try:
        scale_factor = validate_scale_factor(float(raw_scale))
        abs_path, mime_type, size_bytes = validate_image_file(image_arg)
    except (FileNotFoundError, ValueError, OSError) as exc:
        return print_result(
            {
                "status": "error",
                "action": "snipit",
                "summary": str(exc),
                "source_file": image_arg,
                "exit_code": 1,
            },
            json_mode=json_mode,
            is_error=True,
        )

    resolved_title = (title_arg or "").strip() or os.path.basename(abs_path)
    if dry_run:
        return _emit_dry_run_result(
            abs_path=abs_path,
            mime_type=mime_type,
            size_bytes=size_bytes,
            resolved_title=resolved_title,
            scale_factor=scale_factor,
            json_mode=json_mode,
        )

    print_status(
        f"📷 Uploading {os.path.basename(abs_path)} to screenshot.googleplex.com...",
        json_mode=json_mode,
    )
    try:
        result = upload_snipit(
            image_path=abs_path,
            title=resolved_title,
            device_scale_factor=scale_factor,
        )
    except Exception as exc:
        return print_result(
            {
                "status": "error",
                "action": "snipit",
                "summary": str(exc),
                "source_file": abs_path,
                "exit_code": 1,
            },
            json_mode=json_mode,
            is_error=True,
        )

    return print_result(
        {
            "status": "success",
            "action": "snipit",
            "summary": (
                f"Uploaded {os.path.basename(result.source_file)} -> "
                f"{result.shortlink} ({result.url})"
            ),
            "url": result.url,
            "shortlink": result.shortlink,
            "trailer": f"Screenshot: {result.shortlink}",
            "id": result.image_id,
            "title": result.title,
            "source_file": result.source_file,
            "mime_type": result.mime_type,
            "size_bytes": result.size_bytes,
            "transport": result.transport,
        },
        json_mode=json_mode,
    )
