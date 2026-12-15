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
"""The MCP tools: which emu-dev-cli commands agents can call, and how a call runs."""

from __future__ import annotations

from collections.abc import Iterable

from commands.mcp.formal_tools import FORMAL_MCP_TOOLS
from commands.mcp.tool_runtime import (
    ALWAYS_HIDDEN,
    SleepFn,
    ToolResult,
    ToolSpec,
    run_tool,
)

__all__ = (
    "ALWAYS_HIDDEN",
    "FORMAL_MCP_TOOLS",
    "SleepFn",
    "ToolResult",
    "ToolSpec",
    "build_tool_catalog",
    "default_tools",
    "run_tool",
)


def default_tools() -> tuple[ToolSpec, ...]:
    """Returns every tool the server offers, in tools/list order."""
    from commands.crash.find_bug import CrashFindBugCommand
    from commands.crash.list_crashes import CrashListCrashesCommand
    from commands.crash.reproduce import CrashReproduceCommand
    from commands.gerrit.cmd import (
        GerritCommand,
        GerritCommentsCommand,
        GerritReplyCommand,
    )
    from commands.gerrit.ping_for_review import GerritPingForReviewCommand
    from commands.gerrit.stack import (
        StackPreUploadCommand,
        StackStatusCommand,
        StackSyncCommand,
        StackWatchCommand,
    )
    from commands.monitor import MonitorRecordCommand, MonitorSnapshotCommand
    from commands.perf import PerfCompareCommand
    from commands.tidy import TidyCheckCommand

    return (
        ToolSpec(
            name="gerrit_stack_status",
            title="Gerrit stack status",
            description=(
                "Show every CL of a Gerrit relation chain or topic, parent first: patch set, "
                "mergeability, presubmit (Treehugger) results, and which reviewers "
                "Review-Enforcement still needs. Identify the stack by cl (default: the "
                "uploaded HEAD commit of repo) or by topic."
            ),
            command=StackStatusCommand,
            group=GerritCommand,
        ),
        ToolSpec(
            name="gerrit_stack_pre_upload",
            title="Pre-upload review checks",
            description=(
                "Run the local review checks (semantic commit message, cc_binary_with_manifest, "
                "go/error-messages, //emulator/libs reuse) on the local commits of repo, one "
                "commit, or uncommitted changes, before uploading. Fails when a check reports "
                "an error (or a warning with strict=true)."
            ),
            command=StackPreUploadCommand,
            open_world=False,
        ),
        ToolSpec(
            name="gerrit_stack_sync",
            title="Rebase a Gerrit stack",
            description=(
                "Check a CL stack for collisions with upstream changes, rebase it onto its "
                "target branch in repo, and push the new patch sets with notify=OWNER. "
                "Defaults to dry_run=true, which only reports collisions and mergeability; "
                "pass dry_run=false to rebase and push (needs a clean working tree)."
            ),
            command=StackSyncCommand,
            group=GerritCommand,
            defaults={"dry_run": True},
            read_only=False,
            destructive=True,
        ),
        ToolSpec(
            name="gerrit_stack_watch",
            title="Watch a Gerrit stack",
            description=(
                "Poll a CL stack until it merges: report presubmit and merge state, rebase the "
                "CLs left behind when a parent merges, and ping reviewers over Google Chat when "
                "presubmit turns green (ping, ping_reviewers). Defaults to one poll that only "
                "reports (once=true, no_rebase=true); pass once=false with a timeout to keep "
                "watching, and no_rebase=false to allow rebases."
            ),
            command=StackWatchCommand,
            group=GerritCommand,
            defaults={"once": True, "no_rebase": True},
            read_only=False,
            destructive=True,
            takes_sleep_fn=True,
        ),
        ToolSpec(
            name="gerrit_ping_for_review",
            title="Ping a reviewer",
            description=(
                "Send a reviewer a Google Chat DM asking them to review a CL once its "
                "Presubmit-Verified is +2. Checks the CL once by default; pass no_wait=false "
                "to wait up to timeout seconds for the presubmit to pass."
            ),
            command=GerritPingForReviewCommand,
            group=GerritCommand,
            hidden=frozenset({"cl_flag"}),
            defaults={"no_wait": True},
            read_only=False,
            takes_sleep_fn=True,
        ),
        ToolSpec(
            name="gerrit_comments",
            title="Gerrit review comments",
            description=(
                "List the review comment threads of a CL with file, line, author, and "
                "messages: unresolved threads only, unless all_threads=true."
            ),
            command=GerritCommentsCommand,
            group=GerritCommand,
            hidden=frozenset({"context_lines", "output"}),
        ),
        ToolSpec(
            name="gerrit_reply",
            title="Reply on a Gerrit CL",
            description=(
                "Reply to a review comment thread (comment_id and message; the thread is "
                "resolved unless unresolve=true), or post message as a top-level comment when "
                "comment_id is omitted. Never votes or submits."
            ),
            command=GerritReplyCommand,
            group=GerritCommand,
            hidden=frozenset(
                {"resolve", "stage_only", "queue_file", "from_queue"}
            ),
            read_only=False,
        ),
        ToolSpec(
            name="crash_list",
            title="Production crash clusters",
            description=(
                "List production qemu-next crash clusters from crash.prod.latest (F1) with "
                "their go/crash bug links, grouped by stable signature unless raw=true. "
                "print_sql=true returns the F1 query without running it."
            ),
            command=CrashListCrashesCommand,
        ),
        ToolSpec(
            name="crash_find_bug",
            title="Find bugs for a crash",
            description=(
                "Search go/crash links and Buganizer for bugs that match a crash report's "
                "signature and top stack frame, and say whether the crash looks fixed in a "
                "newer build. Takes a crash report ID, not a bug number."
            ),
            command=CrashFindBugCommand,
        ),
        ToolSpec(
            name="crash_reproduce",
            title="Crash reproduction plan",
            description=(
                "Build the plan to reproduce a crash report locally: emulator build, AVD "
                "settings, and the emulator and LLDB command lines. Over MCP this never "
                "downloads or launches the emulator."
            ),
            command=CrashReproduceCommand,
            hidden=frozenset({"dry_run"}),
        ),
        ToolSpec(
            name="perf_compare",
            title="Compare emulator performance",
            description=(
                "Compare the performance of two emulator builds. Saved .json reports compare "
                "in seconds; go/ab build IDs, branch aliases, or local emulator directories "
                "start emulators and run the benchmark suites first, which takes many minutes."
            ),
            command=PerfCompareCommand,
            hidden=frozenset({"format"}),
            read_only=False,
        ),
        ToolSpec(
            name="tidy_check",
            title="clang-tidy diagnostics",
            description=(
                "Report clang-tidy diagnostics for a Bazel target, one source file, or the "
                "files changed in the git diff. With a target, this runs a Bazel build first, "
                "which can take minutes."
            ),
            command=TidyCheckCommand,
            open_world=False,
        ),
        ToolSpec(
            name="monitor_snapshot",
            title="Emulator resource snapshot",
            description=(
                "Capture a single-tick host, emulator, guest, and netsim telemetry "
                "snapshot (schema_version 1 JSON) from the Android Emulator Resource "
                "Monitor. Optionally scope guest telemetry to one serial or AVD via device."
            ),
            command=MonitorSnapshotCommand,
            hidden=frozenset({"adb_path", "csv", "out_dir", "no_summary", "backend"}),
            read_only=True,
            open_world=False,
        ),
        ToolSpec(
            name="monitor_record",
            title="Bounded emulator resource capture",
            description=(
                "Record host, emulator, guest, and netsim telemetry for a bounded "
                "duration in seconds and return aggregated avg/p95/peak metrics "
                "(schema_version 1 JSON). Always requires duration."
            ),
            command=MonitorRecordCommand,
            hidden=frozenset({
                "adb_path",
                "headless",
                "csv",
                "out_dir",
                "no_summary",
                "netsim_pcap",
                "netsim_pcap_max_mb",
                "backend",
            }),
            read_only=True,
            open_world=False,
        ),
        *FORMAL_MCP_TOOLS,
    )


def build_tool_catalog(
    tools: Iterable[ToolSpec] | None = None, *, read_only: bool = False
) -> dict[str, ToolSpec]:
    """Indexes tools by name, keeping only read-only tools when `read_only` is set."""
    specs = default_tools() if tools is None else tuple(tools)
    return {
        spec.name: spec
        for spec in specs if spec.read_only or not read_only
    }
