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
"""`emu-dev-cli formal mark-boundary`: `inconclusive_boundary` receipt writer."""

from __future__ import annotations

import argparse
from typing import Any

from commands.formal.anchor_parse import (
    add_receipt_target_flags,
    receipt_options_from_args,
)
from commands.formal.common import ProviderFactory
from commands.formal.receipt_writer import write_boundary_receipt
from core.command import Command, CommandResult
from core.context import ExecutionContext
from lib.formal.receipt_store import MIN_BOUNDARY_REASON_LEN


class FormalMarkBoundaryCommand(Command[argparse.Namespace, dict[str, Any]]):
    """Records a provenance-bound `inconclusive_boundary` authoring receipt."""

    name = "mark-boundary"
    help_text = "Write a cached inconclusive_boundary authoring receipt"
    description = (
        "Compute canonical AuthoringFileProvenance for --target-file via "
        "CommitFileProvider and atomically persist an `inconclusive_boundary` "
        "receipt under ~/.cache/emu-dev-cli/formal/receipts/.")

    def __init__(
        self,
        *,
        provider_factory: ProviderFactory | None = None,
    ) -> None:
        self._provider_factory = provider_factory

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        add_receipt_target_flags(
            parser,
            target_required=True,
            include_inline_anchor=False,
            include_proof_mode=False,
        )
        parser.add_argument(
            "--reason",
            required=True,
            help=("Concrete solver/domain limitation explanation "
                  f"(at least {MIN_BOUNDARY_REASON_LEN} characters)"),
        )
        parser.add_argument(
            "--engine",
            choices=("boundary", "tlc", "lean", "smt"),
            default="boundary",
            help="Engine tag recorded in provenance (default: boundary)",
        )

    def execute(
        self,
        args: argparse.Namespace,
        ctx: ExecutionContext,
    ) -> CommandResult[dict[str, Any]]:
        opts = receipt_options_from_args(
            args,
            proof_mode="inconclusive_boundary",
            boundary_reason=str(args.reason),
        )
        payload = write_boundary_receipt(
            ctx,
            options=opts,
            engine=args.engine,
            metadata={"recorded_via": "mark-boundary"},
            provider_factory=self._provider_factory,
        )
        return CommandResult.success(
            payload,
            action="formal mark-boundary",
            summary=
            (f"Recorded inconclusive_boundary receipt for {payload['rel_path']} "
             f"({payload['cache_filename']})"),
        )
