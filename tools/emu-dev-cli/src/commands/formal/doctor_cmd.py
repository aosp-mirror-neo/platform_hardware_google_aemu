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
"""`emu-dev-cli formal doctor`: probes and optionally fetches toolchains."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from typing import Any

from commands.formal.common import ResolverFactory, resolve_toolchain
from core.command import Command, CommandResult
from core.context import ExecutionContext
from lib.formal.toolchains import ToolchainReport


def _render_doctor_table(report: ToolchainReport) -> str:
    rows = [
        "| Toolchain | Status | Source | Path / Note |",
        "| :--- | :--- | :--- | :--- |",
    ]
    if report.java is not None:
        rows.append(
            f"| Java ({report.java.major}) | OK | {report.java.source.value} "
            f"| `{report.java.path}` |")
    else:
        rows.append("| Java | MISSING | - | Install JDK >= 17 |")
    if report.tla2tools is not None:
        rows.append(
            f"| tla2tools ({report.tla2tools.version}) | OK | "
            f"{report.tla2tools.source.value} | `{report.tla2tools.path}` |")
    else:
        rows.append(
            "| tla2tools.jar | MISSING | - | Re-run with `--download` |")
    if report.lean is not None:
        rows.append(f"| Lean 4 ({report.lean.version}) | OK | "
                    f"{report.lean.source.value} | `{report.lean.lean_bin}` |")
    else:
        rows.append("| Lean 4 | MISSING | - | Re-run with `--download` |")
    if report.z3.available:
        z3_loc = report.z3.z3_bin or report.z3.libz3_path or "-"
        rows.append(f"| Z3 ({report.z3.version or 'detected'}) | OK | "
                    f"{report.z3.source.value} | `{z3_loc}` |")
    else:
        hint = report.z3.fallback_hint or "Not installed (optional)"
        rows.append(f"| Z3 | UNAVAILABLE | unavailable | {hint} |")
    return "\n".join(rows)


def _summarize_doctor(
    report: ToolchainReport,
    missing_core: Sequence[str],
    *,
    strict: bool,
) -> str:
    if missing_core:
        return f"Missing required toolchain(s): {', '.join(missing_core)}"
    if strict and report.warnings:
        return (f"--strict rejects {len(report.warnings)} doctor warning(s); "
                f"first: {report.warnings[0]}")
    return (f"Formal toolchains ready on {report.platform_tag} "
            f"(z3={'ok' if report.z3.available else 'unavailable'})")


class FormalDoctorCommand(Command[argparse.Namespace, dict[str, Any]]):
    """Checks Java, TLA+ TLC, Lean 4, and Z3 toolchain availability."""

    name = "doctor"
    help_text = "Check and optionally download pinned formal verification toolchains"
    description = (
        "Inspect local Java, tla2tools.jar, Lean 4, and Z3 availability using "
        "ToolchainResolver. Pass --download to fetch missing pinned archives "
        "from GCS into the local cache.")

    def __init__(
        self,
        *,
        resolver_factory: ResolverFactory | None = None,
    ) -> None:
        self._resolver_factory = resolver_factory

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--download",
            action="store_true",
            default=False,
            help="Download missing pinned toolchain archives from GCS",
        )
        parser.add_argument(
            "--no-probe-versions",
            action="store_true",
            default=False,
            help="Skip spawning version probe subprocesses during discovery",
        )
        parser.add_argument(
            "--toolchain-cache-dir",
            default=None,
            help="Override toolchain cache directory",
        )
        parser.add_argument(
            "--workspace-root",
            action="append",
            default=[],
            help=
            "Additional workspace root to search for prebuilt JDKs (repeatable)",
        )
        parser.add_argument(
            "--strict",
            action="store_true",
            default=False,
            help=
            "Exit non-zero if any required toolchain (java, tla2tools, lean) "
            "is unavailable or doctor reports warnings",
        )

    def execute(
        self,
        args: argparse.Namespace,
        ctx: ExecutionContext,
    ) -> CommandResult[dict[str, Any]]:
        allow_dl = bool(getattr(args, "download", False))
        cache_override = getattr(args, "toolchain_cache_dir", None)
        roots = tuple(getattr(args, "workspace_root", ()) or ())
        resolver = resolve_toolchain(
            ctx,
            cache_dir=cache_override,
            workspace_roots=roots,
            allow_download=allow_dl,
            resolver_factory=self._resolver_factory,
        )
        probe_versions = not bool(getattr(args, "no_probe_versions", False))
        report = resolver.doctor(
            allow_download=allow_dl,
            probe_versions=probe_versions,
        )
        missing_core = [
            name for name, val in (
                ("java", report.java),
                ("tla2tools", report.tla2tools),
                ("lean", report.lean),
            ) if val is None
        ]
        ready = not missing_core
        payload: dict[str, Any] = {
            **report.to_dict(),
            "ready": ready,
            "missing_required": missing_core,
            "z3_available": report.z3.available,
            "download_attempted": allow_dl,
        }
        table = _render_doctor_table(report)
        strict = bool(getattr(args, "strict", False))
        summary = _summarize_doctor(report, missing_core, strict=strict)
        if strict and (not ready or report.warnings):
            return CommandResult.failure(
                summary,
                data=payload,
                action="formal doctor",
                markdown_table=table,
            )
        return CommandResult.success(
            payload,
            action="formal doctor",
            summary=summary,
            markdown_table=table,
        )
