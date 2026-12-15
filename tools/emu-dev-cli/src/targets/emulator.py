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
"""CLI target handler for fetching Android Emulator build artifacts."""

from __future__ import annotations

import argparse
from dataclasses import replace
import os
import re
import shutil
from typing import Any, Final

from clients.artifact_service import (
    DEFAULT_FETCH_ARTIFACT_BIN as FETCH_ARTIFACT_BIN,
    ArtifactService,
    check_authentication_status,
)
from core.command import (
    Command,
    CommandResult,
    META_KEY_ALREADY_RENDERED,
    bind_command,
)
from core.context import ExecutionContext
from core.process import ProcessRunner, SubprocessRunner
from lib.output import print_result
from targets.emulator_fetch import (
    EmulatorFetchRequest,
    EmulatorFetchResult,
    download_emulator_artifact,
    extract_emulator_archive,
    finalize_output_dir,
    select_main_zips,
)


class FetchEmulatorCommand(Command[argparse.Namespace, dict[str, Any]]):
    """Fetches Android Emulator binaries from Android Build."""

    name = "emulator"
    help = "Fetch Android Emulator binaries"

    def __init__(self, parser: argparse.ArgumentParser | None = None) -> None:
        self._parser = parser

    def execute(
        self, args: argparse.Namespace, ctx: ExecutionContext | None = None
    ) -> CommandResult[dict[str, Any]]:
        del ctx
        if not getattr(args, "build_id", None) and not getattr(args, "latest", False):
            if self._parser is not None:
                self._parser.print_help()
            return CommandResult.success(
                {},
                action="fetch-build emulator",
                metadata={META_KEY_ALREADY_RENDERED: True},
            )
        return run_emulator_fetch(args)


def register_parser(
    subparser: Any, default_host: str
) -> argparse.ArgumentParser:
    """Registers the `fetch-build emulator` subcommand parser and options."""
    parser = subparser.add_parser(
        "emulator",
        help="Fetch Android Emulator binaries",
    )
    build_group = parser.add_mutually_exclusive_group(required=False)
    build_group.add_argument(
        "--build-id",
        "--build_id",
        dest="build_id",
        type=str,
        help="Specific Android Build ID to fetch (e.g. 15943073)",
    )
    build_group.add_argument(
        "--latest",
        action="store_true",
        help="Fetch the latest submitted emulator build on the target branch",
    )
    parser.add_argument(
        "--branch",
        type=str,
        default="emu-main-next",
        choices=["emu-main-dev", "emu-main-next"],
        help="Branch to target when --latest is used (defaults to emu-main-next)",
    )
    parser.add_argument(
        "--host",
        type=str,
        default=default_host,
        choices=["linux-x64", "mac-arm64", "mac-x64", "windows-x64"],
        help=f"Target host OS platform (defaults to auto-detected '{default_host}')",
    )
    parser.add_argument(
        "--output-dir",
        "--output_dir",
        dest="output_dir",
        type=str,
        default=None,
        help=(
            "Directory to store downloaded artifacts "
            "(defaults to /tmp/emulator-<host>-<build-id>)"
        ),
    )
    parser.add_argument(
        "--token",
        type=str,
        default=None,
        help="Explicit OAuth2 access token for Android Build API (useful on macOS)",
    )
    parser.add_argument(
        "--skip-auth-check",
        action="store_true",
        help="Skip preflight authentication readiness check",
    )
    bind_command(parser, FetchEmulatorCommand(parser=parser))
    return parser


def _emit_fetch_result(
    payload: dict[str, Any],
    *,
    json_mode: bool,
    render_output: bool,
    is_error: bool,
) -> CommandResult[dict[str, Any]]:
    if not render_output:
        if is_error:
            return CommandResult.failure(
                payload["summary"],
                data=payload,
                action="fetch-build emulator",
                metadata={META_KEY_ALREADY_RENDERED: True},
            )
        return CommandResult.success(
            payload,
            summary=payload["summary"],
            action="fetch-build emulator",
            metadata={META_KEY_ALREADY_RENDERED: True},
        )
    return print_result(payload, json_mode=json_mode, is_error=is_error)


def _check_emulator_auth(
    token: str | None,
    *,
    json_mode: bool,
    render_output: bool,
) -> CommandResult[dict[str, Any]] | None:
    auth_status = check_authentication_status(token=token)
    if auth_status["valid"]:
        return None
    res_data = {
        "status": "error",
        "action": "fetch-build emulator",
        "summary": "Android Build API authentication check failed",
        "auth_method": auth_status["auth_method"],
        "error_message": auth_status["error_message"],
        "procedure": auth_status["procedure"],
        "exit_code": 1,
    }
    if auth_status.get("file_path"):
        res_data["auth_file"] = auth_status["file_path"]
        res_data["file_exists"] = auth_status["file_exists"]
    return _emit_fetch_result(
        res_data, json_mode=json_mode, render_output=render_output, is_error=True
    )


def _resolve_dest_dir(
    custom_output_dir: str | None, host: str, build_id: str | None
) -> str:
    if custom_output_dir:
        return custom_output_dir
    if build_id:
        return f"/tmp/emulator-{host}-{build_id}"
    return f"/tmp/emulator_tmp_{os.getpid()}"


_ZIP_BUILD_ID_RE: Final[re.Pattern[str]] = re.compile(r"-(\d+)\.zip$")


def _infer_build_id_from_zips(
    zips: list[str], resolved_build_id: str | None
) -> str | None:
    if resolved_build_id or not zips:
        return resolved_build_id
    match = _ZIP_BUILD_ID_RE.search(os.path.basename(zips[0]))
    return match.group(1) if match else None


def _build_success_payload(
    request: EmulatorFetchRequest,
    result: EmulatorFetchResult,
    *,
    dest_dir: str,
    zips: list[str],
    extracted_dir: str | None,
    binary_path: str | None,
) -> dict[str, Any]:
    summary_desc = (
        f"Successfully fetched latest emulator build "
        f"({result.build_id or 'latest'}) on {result.branch}"
        if request.is_latest
        else f"Successfully fetched emulator build {result.build_id} "
        f"({request.host}) via branch {result.branch}"
    )
    payload: dict[str, Any] = {
        "status": "success",
        "action": "fetch-build emulator",
        "summary": summary_desc,
        "target_type": "emulator",
        "host": request.host,
        "mode": "latest" if request.is_latest else "build_id",
        "build_id": result.build_id,
        "target": result.target,
        "branch": result.branch,
        "output_directory": dest_dir,
        "downloaded_archives": zips,
    }
    if extracted_dir:
        payload["extracted_directory"] = extracted_dir
    if binary_path:
        payload["emulator_binary"] = binary_path
    return payload


def run_emulator_fetch(
    args: argparse.Namespace,
    *,
    artifact_service: ArtifactService | None = None,
    runner: ProcessRunner | None = None,
    render_output: bool = True,
) -> CommandResult[dict[str, Any]]:
    """Downloads, unpacks, and reports an Android Emulator build artifact."""
    host = args.host.lower()
    build_id = getattr(args, "build_id", None)
    is_latest = getattr(args, "latest", False)
    branch = getattr(args, "branch", "emu-main-next")
    json_mode = getattr(args, "json", False)
    token = getattr(args, "token", None)
    proc_runner = runner or SubprocessRunner()

    if not getattr(args, "skip_auth_check", False):
        auth_err = _check_emulator_auth(
            token, json_mode=json_mode, render_output=render_output
        )
        if auth_err is not None:
            return auth_err

    fetch_tool = (
        FETCH_ARTIFACT_BIN
        if os.path.exists(FETCH_ARTIFACT_BIN)
        else shutil.which("fetch_artifact")
    )
    dest_dir = _resolve_dest_dir(args.output_dir, host, build_id)
    os.makedirs(dest_dir, exist_ok=True)

    request = EmulatorFetchRequest(
        host=host,
        branch=branch,
        build_id=build_id,
        is_latest=is_latest,
        dest_dir=dest_dir,
        token=token,
    )
    fetch_res = download_emulator_artifact(
        request,
        fetch_tool=fetch_tool,
        proc_runner=proc_runner,
        artifact_service=artifact_service,
    )
    if not fetch_res.target:
        desc = f"latest on branch {branch}" if is_latest else f"build {build_id}"
        err_data = {
            "status": "error",
            "action": "fetch-build emulator",
            "summary": f"Failed to fetch emulator artifact for {desc} (host: {host})",
            "error_message": fetch_res.error or "Artifact download failed.",
            "exit_code": 1,
        }
        return _emit_fetch_result(
            err_data, json_mode=json_mode, render_output=render_output, is_error=True
        )

    zips = select_main_zips(dest_dir)
    resolved_bid = _infer_build_id_from_zips(zips, fetch_res.build_id)
    fetch_res = replace(fetch_res, build_id=resolved_bid)
    dest_dir, zips = finalize_output_dir(
        dest_dir, args.output_dir, host, resolved_bid, zips
    )
    extracted_dir, binary_path = (
        extract_emulator_archive(zips[0], dest_dir) if zips else (None, None)
    )
    payload = _build_success_payload(
        request,
        fetch_res,
        dest_dir=dest_dir,
        zips=zips,
        extracted_dir=extracted_dir,
        binary_path=binary_path,
    )
    return _emit_fetch_result(
        payload, json_mode=json_mode, render_output=render_output, is_error=False
    )


__all__ = [
    "FETCH_ARTIFACT_BIN",
    "FetchEmulatorCommand",
    "register_parser",
    "run_emulator_fetch",
]
