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

"""Command definitions and argparse registration for `emu-dev-cli code-health`."""

from __future__ import annotations

import argparse
from typing import Any

from core.command import Command, CommandGroup, CommandResult
from core.context import ExecutionContext

from .constants import (
    DEFAULT_ADH_CACHE_DIR,
    DEFAULT_CACHE_DIR,
    DEFAULT_GCS_BUCKET,
    DEFAULT_GCS_OBJECT,
    DEFAULT_HISTORY_LIMIT,
    PLATFORM_LINUX,
    REPO_EMU_MAIN_NEXT,
    SUPPORTED_PLATFORMS,
    SUPPORTED_REPOS,
    SUPPORTED_SUITES,
)
from .handlers import (
    run_coverage_cmd,
    run_excluded_tests_cmd,
    run_uncovered_cmd,
)
from .publish_handlers import run_history_cmd, run_publish_cmd


def _add_common_filter_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--repo",
        type=str,
        default=REPO_EMU_MAIN_NEXT,
        choices=SUPPORTED_REPOS,
        help="Target repository: emu-main-next (default) or studio-main",
    )
    parser.add_argument(
        "--platform",
        type=str,
        default=PLATFORM_LINUX,
        choices=SUPPORTED_PLATFORMS,
        help="Target host platform (default: linux)",
    )
    parser.add_argument(
        "--suite",
        type=str,
        default=None,
        choices=SUPPORTED_SUITES,
        help="Test suite: 'unit' (default for emu-main-next), 'vitest' (default for studio-main), or 'playwright'",
    )
    parser.add_argument(
        "--build-id",
        "--bid",
        dest="build_id",
        type=str,
        default=None,
        help="Android Build ID override for emu-main-next",
    )
    parser.add_argument(
        "--local-lcov",
        dest="local_lcov",
        type=str,
        default=None,
        help="Path to a local LCOV coverage.dat / lcov.info file",
    )
    parser.add_argument(
        "--adh-dir",
        dest="adh_dir",
        type=str,
        default=None,
        help=f"Android Device Hub coverage cache directory (default: {DEFAULT_ADH_CACHE_DIR})",
    )
    parser.add_argument(
        "--token",
        type=str,
        default=None,
        help="Explicit OAuth2 bearer token for Android Build API",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Output machine-readable JSON",
    )


class CodeHealthCoverageCommand(Command[argparse.Namespace, dict[str, Any]]):
    """Query directory or file coverage percentages from postsubmit LCOV."""

    name = "coverage"
    help_text = "Query directory or file coverage percentages from postsubmit LCOV"
    description = (
        "Query Directory or File Coverage (`emu-dev-cli code-health coverage [path]`)\n\n"
        "Fetches (and caches) the latest green postsubmit `coverage_report.dat` from\n"
        "Android Build (`go/ab`) and prints rolled-up Line, Branch, and Function\n"
        "coverage percentages."
    )

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "path",
            nargs="?",
            default="",
            help="Optional directory prefix or file path filter (e.g. goldfish/emulator/libs)",
        )
        _add_common_filter_args(parser)
        parser.add_argument(
            "--depth",
            type=int,
            default=1,
            help="Directory rollup depth under path (default: 1; use 0 for summary only)",
        )
        parser.add_argument(
            "--files",
            action="store_true",
            help="List individual files matching path instead of directory rollups",
        )
        parser.add_argument(
            "--include-generated",
            action="store_true",
            help="Include generated code files in coverage rollups",
        )
        parser.add_argument(
            "--sort",
            type=str,
            default="name",
            choices=("name", "line", "branch", "func"),
            help="Sort entries by name (default) or ascending coverage percentage",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=50,
            help="Maximum rows to display (default: 50; 0 for unlimited)",
        )

    def execute(
        self, args: argparse.Namespace, ctx: ExecutionContext
    ) -> CommandResult[dict[str, Any]]:
        del ctx
        return run_coverage_cmd(args)


class CodeHealthUncoveredCommand(Command[argparse.Namespace, dict[str, Any]]):
    """List exact uncovered line ranges and functions for a source file."""

    name = "uncovered"
    help_text = "List exact uncovered line ranges and functions for a source file"
    description = (
        "List Uncovered Lines for a File (`emu-dev-cli code-health uncovered <file>`)\n\n"
        "Finds the target source file in the postsubmit (or local) LCOV report and\n"
        "returns exact uncovered line ranges and uncovered functions."
    )

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "file",
            type=str,
            help="Source file path or unambiguous suffix (e.g. file.cc)",
        )
        _add_common_filter_args(parser)

    def execute(
        self, args: argparse.Namespace, ctx: ExecutionContext
    ) -> CommandResult[dict[str, Any]]:
        del ctx
        return run_uncovered_cmd(args)


class CodeHealthExcludedTestsCommand(Command[argparse.Namespace, dict[str, Any]]):
    """Show the Bazel coverage command and unit tests excluded from the report."""

    name = "excluded-tests"
    help_text = "Show the Bazel coverage command and unit tests excluded from the report"
    description = (
        "Show Coverage Command & Excluded Tests (`emu-dev-cli code-health excluded-tests`)\n\n"
        "Prints the exact Bazel / test command that produced the coverage report and\n"
        "enumerates all test suites and packages currently excluded from LCOV collection."
    )

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--repo",
            type=str,
            default=REPO_EMU_MAIN_NEXT,
            choices=SUPPORTED_REPOS,
            help="Target repository: emu-main-next (default) or studio-main",
        )
        parser.add_argument(
            "--platform",
            type=str,
            default=PLATFORM_LINUX,
            choices=SUPPORTED_PLATFORMS,
            help="Target host platform (default: linux)",
        )
        parser.add_argument(
            "--suite",
            type=str,
            default=None,
            choices=SUPPORTED_SUITES,
            help="Test suite: 'unit' (default for emu-main-next), 'vitest', or 'playwright'",
        )
        parser.add_argument(
            "--json",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Output machine-readable JSON",
        )

    def execute(
        self, args: argparse.Namespace, ctx: ExecutionContext
    ) -> CommandResult[dict[str, Any]]:
        del ctx
        return run_excluded_tests_cmd(args)


class CodeHealthHistoryCommand(Command[argparse.Namespace, dict[str, Any]]):
    """Show build-over-build postsubmit code coverage trends for emu-main-next."""

    name = "history"
    help_text = "Show build-over-build postsubmit code coverage trends for emu-main-next"
    description = (
        "Query Historical Coverage Trends (`emu-dev-cli code-health history [path]`)\n\n"
        "Collects and caches postsubmit `coverage_report.dat` summaries across green\n"
        "`git_emu-main-next` (`emulator_linux_x64` or `emulator_mac_aarch64`) builds\n"
        "and prints build-over-build Line %, Branch %, and Function % trends."
    )

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "path",
            nargs="?",
            default="",
            help="Optional top-level directory filter ('goldfish' or 'gfxstream')",
        )
        parser.add_argument(
            "--platform",
            type=str,
            default=PLATFORM_LINUX,
            choices=SUPPORTED_PLATFORMS,
            help="Target host platform: linux (default) or macos",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=DEFAULT_HISTORY_LIMIT,
            help=f"Maximum number of builds to display (default: {DEFAULT_HISTORY_LIMIT}; 0 for all)",
        )
        parser.add_argument(
            "--include-generated",
            action="store_true",
            help="Include generated code files in historical coverage percentages",
        )
        parser.add_argument(
            "--token",
            type=str,
            default=None,
            help="Explicit OAuth2 bearer token for Android Build API",
        )
        parser.add_argument(
            "--json",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Output machine-readable JSON",
        )

    def execute(
        self, args: argparse.Namespace, ctx: ExecutionContext
    ) -> CommandResult[dict[str, Any]]:
        del ctx
        return run_history_cmd(args)


class CodeHealthPublishCommand(Command[argparse.Namespace, dict[str, Any]]):
    """Build the static go/aemu-code-health webpage and optionally upload to GCS."""

    name = "publish"
    help_text = "Build the static go/aemu-code-health webpage and optionally upload to GCS"
    description = (
        "Build & Publish go/aemu-code-health (`emu-dev-cli code-health publish`)\n\n"
        "Builds the standalone static HTML file-tree webpage and optionally uploads it\n"
        "to Google Cloud Storage (`gs://android-devtools-emulator-archive/code-health/index.html`)."
    )

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--out",
            type=str,
            default=None,
            help=f"Output HTML file path (default: {DEFAULT_CACHE_DIR / 'index.html'})",
        )
        parser.add_argument(
            "--build-id",
            "--bid",
            dest="build_id",
            type=str,
            default=None,
            help="Android Build ID override for emu-main-next Linux",
        )
        parser.add_argument(
            "--local-lcov",
            dest="local_lcov",
            type=str,
            default=None,
            help="Local LCOV path override for emu-main-next Linux",
        )
        parser.add_argument(
            "--macos-build-id",
            "--macos-bid",
            dest="macos_build_id",
            type=str,
            default=None,
            help="Android Build ID override for emu-main-next macOS",
        )
        parser.add_argument(
            "--macos-local-lcov",
            dest="macos_local_lcov",
            type=str,
            default=None,
            help="Local LCOV path override for emu-main-next macOS",
        )
        parser.add_argument(
            "--adh-dir",
            dest="adh_dir",
            type=str,
            default=None,
            help=f"Android Device Hub coverage cache directory (default: {DEFAULT_ADH_CACHE_DIR})",
        )
        parser.add_argument(
            "--upload-gcs",
            action="store_true",
            help=f"Upload generated HTML to gs://{DEFAULT_GCS_BUCKET}/{DEFAULT_GCS_OBJECT}",
        )
        parser.add_argument(
            "--gcs-bucket",
            type=str,
            default=DEFAULT_GCS_BUCKET,
            help=f"GCS bucket name (default: {DEFAULT_GCS_BUCKET})",
        )
        parser.add_argument(
            "--gcs-object",
            type=str,
            default=DEFAULT_GCS_OBJECT,
            help=f"GCS object path (default: {DEFAULT_GCS_OBJECT})",
        )
        parser.add_argument(
            "--token",
            type=str,
            default=None,
            help="Explicit OAuth2 bearer token",
        )
        parser.add_argument(
            "--json",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Output machine-readable JSON",
        )

    def execute(
        self, args: argparse.Namespace, ctx: ExecutionContext
    ) -> CommandResult[dict[str, Any]]:
        del ctx
        return run_publish_cmd(args)


class CodeHealthCommand(CommandGroup):
    """Command group for `emu-dev-cli code-health`."""

    name = "code-health"
    help_text = "Query postsubmit code coverage, find uncovered lines, and publish go/aemu-code-health"
    description = (
        "Code Coverage & Code Health Suite (`emu-dev-cli code-health`)\n\n"
        "Provides fast, structured CLI queries for AI agents and developers to inspect\n"
        "Android Emulator (`emu-main-next`) and Android Device Hub (`studio-main`) code\n"
        "coverage, list uncovered line ranges for any file, inspect the exact Bazel\n"
        "coverage command and excluded tests, and publish go/aemu-code-health."
    )
    subcommand_dest = "code_health_cmd"
    subcommand_help = "Available code-health subcommands"

    def __init__(self) -> None:
        super().__init__((
            CodeHealthCoverageCommand(),
            CodeHealthUncoveredCommand(),
            CodeHealthExcludedTestsCommand(),
            CodeHealthHistoryCommand(),
            CodeHealthPublishCommand(),
        ))


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    """Registers `emu-dev-cli code-health` and its subcommands with argparse."""
    return CodeHealthCommand().register(subparsers)
