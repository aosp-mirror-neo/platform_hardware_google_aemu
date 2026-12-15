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

"""Command classes and parser registration for `emu-dev-cli distribution`."""

from __future__ import annotations

import argparse
from typing import Any

from core.command import Command, CommandGroup, CommandResult
from core.context import ExecutionContext

from .constants import (
    BRANCH_COMPARE,
    BRANCH_EMU_MAIN_DEV,
    BRANCH_EMU_MAIN_NEXT,
    BRANCH_STUDIO_MAIN,
    DEFAULT_DIST_GCS_BUCKET,
    DEFAULT_DIST_GCS_HTML_OBJECT,
    DEFAULT_HISTORY_LIMIT,
    PLATFORM_LINUX_X64,
    SUPPORTED_BRANCHES,
    SUPPORTED_DIST_PLATFORMS,
    SUPPORTED_VARIANTS,
    VARIANT_SDK,
)
from .handlers import run_files_cmd, run_publish_cmd, run_sizes_cmd

_LIVE_BRANCH_CHOICES = (
    BRANCH_EMU_MAIN_NEXT,
    BRANCH_EMU_MAIN_DEV,
    BRANCH_STUDIO_MAIN,
)


def _add_source_args(
    parser: argparse.ArgumentParser, *, include_collect_options: bool
) -> None:
    parser.add_argument(
        "--summary-json",
        help="Local dist_size_summary.json path override",
    )
    parser.add_argument(
        "--from-gcs",
        action="store_true",
        help="Fetch dist_size_summary.json from GCS before running",
    )
    parser.add_argument(
        "--collect",
        action="store_true",
        help="Collect live zip sizes and file trees from Android Build (go/ab)",
    )
    if include_collect_options:
        parser.add_argument(
            "--only-branch",
            choices=_LIVE_BRANCH_CHOICES,
            nargs="+",
            help=(
                "When --collect is used, only re-collect these branch(es) and merge "
                "with existing/GCS data"
            ),
        )
        parser.add_argument(
            "--history-limit",
            type=int,
            default=DEFAULT_HISTORY_LIMIT,
            help=(
                "Number of green builds to scan when --collect is used "
                f"(default: {DEFAULT_HISTORY_LIMIT})"
            ),
        )
    parser.add_argument("--token", help="Explicit OAuth2 token")
    parser.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Output machine-readable JSON",
    )


class DistributionSizesCommand(Command[argparse.Namespace, dict[str, Any]]):
    """Compares or lists distribution zip sizes across platforms and branches."""

    name = "sizes"
    help_text = "Compare or list distribution zip sizes across platforms and branches"

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--branch",
            choices=SUPPORTED_BRANCHES,
            default=BRANCH_COMPARE,
            help=(
                "Branch to query (emu-main-next, emu-main-dev, studio-main), "
                "or 'compare' (default: compare)"
            ),
        )
        parser.add_argument(
            "--platform",
            choices=SUPPORTED_DIST_PLATFORMS,
            help="Optional platform filter (e.g. linux_x64, mac_aarch64, windows_x64)",
        )
        parser.add_argument(
            "--variant",
            choices=SUPPORTED_VARIANTS,
            help="Optional variant filter (sdk or g3)",
        )
        _add_source_args(parser, include_collect_options=True)

    def execute(
        self, args: argparse.Namespace, ctx: ExecutionContext
    ) -> CommandResult[dict[str, Any]]:
        del ctx
        return run_sizes_cmd(args)


class DistributionFilesCommand(Command[argparse.Namespace, dict[str, Any]]):
    """Lists the largest packaged files inside a distribution zip."""

    name = "files"
    help_text = "List largest packaged files inside a distribution zip"

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--branch",
            choices=_LIVE_BRANCH_CHOICES,
            default=BRANCH_EMU_MAIN_NEXT,
            help=(
                "Branch to inspect: emu-main-next (default), emu-main-dev, "
                "or studio-main (device-hub_pack.zip)"
            ),
        )
        parser.add_argument(
            "--platform",
            choices=SUPPORTED_DIST_PLATFORMS,
            default=PLATFORM_LINUX_X64,
            help="Platform to inspect (default: linux_x64)",
        )
        parser.add_argument(
            "--variant",
            choices=SUPPORTED_VARIANTS,
            default=VARIANT_SDK,
            help="Variant to inspect (default: sdk)",
        )
        parser.add_argument(
            "--path",
            help="Optional path prefix inside the zip (e.g. emulator/lib64/ or resources/)",
        )
        parser.add_argument(
            "--top",
            type=int,
            default=25,
            help="Number of largest files to list (default: 25)",
        )
        _add_source_args(parser, include_collect_options=False)

    def execute(
        self, args: argparse.Namespace, ctx: ExecutionContext
    ) -> CommandResult[dict[str, Any]]:
        del ctx
        return run_files_cmd(args)


class DistributionPublishCommand(Command[argparse.Namespace, dict[str, Any]]):
    """Generates static go/aemu-distribution HTML and optionally uploads to GCS."""

    name = "publish"
    help_text = (
        "Generate static go/aemu-distribution HTML (with shared sidebar) "
        "and optionally upload to GCS"
    )

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--output",
            help=(
                "Output HTML file path "
                "(default: ~/.cache/emu-dev-cli/distribution/aemu-distribution-generated.html)"
            ),
        )
        _add_source_args(parser, include_collect_options=True)
        parser.add_argument(
            "--upload-gcs",
            action="store_true",
            help=(
                f"Upload rendered HTML to "
                f"gs://{DEFAULT_DIST_GCS_BUCKET}/{DEFAULT_DIST_GCS_HTML_OBJECT}"
            ),
        )
        parser.add_argument(
            "--gcs-bucket",
            default=DEFAULT_DIST_GCS_BUCKET,
            help=f"GCS bucket name (default: {DEFAULT_DIST_GCS_BUCKET})",
        )
        parser.add_argument(
            "--gcs-object",
            default=DEFAULT_DIST_GCS_HTML_OBJECT,
            help=f"GCS object path for HTML (default: {DEFAULT_DIST_GCS_HTML_OBJECT})",
        )

    def execute(
        self, args: argparse.Namespace, ctx: ExecutionContext
    ) -> CommandResult[dict[str, Any]]:
        del ctx
        return run_publish_cmd(args)


class DistributionCommand(CommandGroup):
    """Command group for `emu-dev-cli distribution` (`dist-size`)."""

    name = "distribution"
    aliases = ("dist-size",)
    help_text = (
        "Query emulator and device-hub distribution zip sizes and publish "
        "go/aemu-distribution"
    )
    subcommand_dest = "distribution_cmd"
    subcommand_help = "Distribution subcommand"

    def __init__(self) -> None:
        super().__init__((
            DistributionSizesCommand(),
            DistributionFilesCommand(),
            DistributionPublishCommand(),
        ))


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    """Registers the `distribution` (`dist-size`) command group."""
    return DistributionCommand().register(subparsers)
