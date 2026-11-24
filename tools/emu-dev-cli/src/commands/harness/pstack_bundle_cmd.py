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
"""CLI command for `emu-dev-cli harness pstack-bundle` (`--sync`/`--check`)."""

from __future__ import annotations

import argparse
from typing import Any

from core.command import (
    Command,
    CommandResult,
    CommandValidationError,
    bind_command,
)
from core.context import ExecutionContext
from lib.output import print_result


class HarnessPstackBundleCommand(Command[argparse.Namespace, dict[str, Any]]):
    """Command implementation for `emu-dev-cli harness pstack-bundle`."""

    name = "harness pstack-bundle"
    description = "Sync or validate the vendored MIT pstack harness bundle"

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--sync", action="store_true", help="Sync bundle")
        parser.add_argument("--check", action="store_true", help="Check bundle")
        parser.add_argument(
            "--upstream-root",
            type=str,
            default=None,
            help="Path to personal pstack plugin root (required with --sync)",
        )
        parser.add_argument(
            "--plugin-dir",
            type=str,
            default=None,
            help="Override target checkout harness/plugin directory",
        )

    def validate(self, args: argparse.Namespace,
                 ctx: ExecutionContext) -> argparse.Namespace:
        del ctx
        do_sync = bool(getattr(args, "sync", False))
        do_check = bool(getattr(args, "check", False))
        upstream = getattr(args, "upstream_root", None)
        plugin_dir = getattr(args, "plugin_dir", None)
        if do_sync == do_check:
            raise CommandValidationError("Pass exactly one of --sync/--check.")
        if plugin_dir is not None and not str(plugin_dir).strip():
            raise CommandValidationError("--plugin-dir must not be empty.")
        if do_sync:
            if upstream is None:
                raise CommandValidationError("--sync requires --upstream-root.")
            if not str(upstream).strip():
                raise CommandValidationError(
                    "--upstream-root must not be empty.")
        if do_check and upstream is not None:
            raise CommandValidationError("--check rejects --upstream-root.")
        return args

    def execute(self, args: argparse.Namespace,
                ctx: ExecutionContext) -> CommandResult[dict[str, Any]]:
        del ctx
        data = run_harness_pstack_bundle(args, render_output=False)
        if data.get("status") == "error":
            return CommandResult.failure(
                data.get("summary", "pstack-bundle failed."),
                exit_code=int(data.get("exit_code", 1)),
                data=data,
            )
        return CommandResult.success(data, summary=data.get("summary", ""))


def register_pstack_bundle_parser(harness_subparsers: Any) -> Any:
    """Registers the `emu-dev-cli harness pstack-bundle` CLI subparser."""
    sub = harness_subparsers.add_parser("pstack-bundle",
                                        help="Sync or validate pstack bundle")
    bind_command(sub, HarnessPstackBundleCommand())
    return sub


def run_harness_pstack_bundle(args: argparse.Namespace,
                              *,
                              render_output: bool = True) -> dict[str, Any]:
    """CLI handler for `emu-dev-cli harness pstack-bundle`."""
    from install import pstack_bundle_sync  # Lazy: keeps startup isolated.

    mode = "sync" if getattr(args, "sync", False) else "check"
    out: dict[str, Any] = {"action": "harness pstack-bundle", "mode": mode}
    try:
        root = pstack_bundle_sync.resolve_checkout_plugin_root(
            getattr(args, "plugin_dir", None))
        if mode == "sync":
            res = pstack_bundle_sync.sync_pstack_bundle(
                root, getattr(args, "upstream_root"))
            out.update(res,
                       status="success",
                       summary=f"Synced {res['skills_count']} skills")
        else:
            res = pstack_bundle_sync.check_pstack_bundle(root)
            ok = bool(res["ok"])
            findings = res["findings"]
            if ok:
                msg = f"Verified {res['checked_files']} bundle file(s)"
            else:
                preview = "; ".join(str(f) for f in findings[:5])
                extra = (f" (+{len(findings) - 5} more)"
                         if len(findings) > 5 else "")
                msg = (f"Bundle check failed ({len(findings)}): {preview}{extra}. "
                       "Run with --json for full findings or --sync "
                       "--upstream-root <path> to refresh.")
            out.update(res, status="success" if ok else "error", summary=msg)
            if not ok:
                out["exit_code"] = 1
    except Exception as exc:  # pylint: disable=broad-exception-caught
        out.update(
            status="error",
            summary=str(exc),
            error_type=type(exc).__name__,
            findings=[str(exc)],
            exit_code=1,
        )
    if render_output:
        print_result(out,
                     json_mode=bool(getattr(args, "json", False)),
                     is_error=out.get("status") == "error")
    return out
