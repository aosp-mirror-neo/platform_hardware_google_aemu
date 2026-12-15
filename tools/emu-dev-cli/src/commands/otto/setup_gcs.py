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

"""Per-agent GCS managed folder creation and IAM binding for `otto setup`."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import json
import shlex

from commands.otto.cli_tools import (
    GcsAuthContext,
    GcsAuthSession,
    OttoToolPaths,
    SHORT_CLI_TIMEOUT_SEC,
    run_cli,
)
from commands.otto.doctor_redaction import sanitize_text_snippet
from commands.otto.gcs_probes import is_not_found, is_permission_denied
from commands.otto.roster import AgentEntry, OttoRoster
from commands.otto.setup_models import (
    ManualAction,
    SetupOptions,
    SetupStepResult,
)
from core.process import COMMAND_NOT_FOUND_EXIT_CODE, ProcessRunner


@dataclass(frozen=True)
class _GcsFolderTarget:
    """Resolved managed-folder URL, IAM principal/role, and CLI commands."""

    folder_url: str
    member: str
    role: str
    create_cmd: tuple[str, ...]
    iam_cmd: tuple[str, ...]
    admins_note: str

    @property
    def create_str(self) -> str:
        return shlex.join(self.create_cmd)

    @property
    def iam_str(self) -> str:
        return shlex.join(self.iam_cmd)


def _policy_has_binding(
    raw_json: str, *, member: str, role: str
) -> tuple[bool, str | None]:
    try:
        policy = json.loads(raw_json)
    except ValueError as exc:
        return False, f"Invalid JSON from managed-folders get-iam-policy: {exc}"
    if not isinstance(policy, Mapping):
        return (
            False,
            f"Unexpected IAM policy JSON type: expected object, got {type(policy).__name__}.",
        )
    bindings = policy.get("bindings", [])
    if bindings is None:
        return False, None
    if not isinstance(bindings, list):
        return (
            False,
            f"Unexpected IAM policy bindings type: expected list, got {type(bindings).__name__}.",
        )
    for binding in bindings:
        if not isinstance(binding, Mapping):
            continue
        if binding.get("condition"):
            continue
        if str(binding.get("role") or "").strip() != role:
            continue
        members = binding.get("members")
        if isinstance(members, list) and member in members:
            return True, None
    return False, None


def _gcs_manual_result(
    target: _GcsFolderTarget, *, detail: str, folder_exists: bool = False
) -> tuple[SetupStepResult, list[ManualAction]]:
    if folder_exists:
        summary = f"Caller lacks GCS IAM admin access to bind {target.role} on {target.folder_url}."
        cmds: tuple[str, ...] = (target.iam_str,)
        title = f"Bind IAM on GCS managed folder {target.folder_url}"
    else:
        summary = f"Caller lacks GCS managed-folder admin access for {target.folder_url}."
        cmds = (target.create_str, target.iam_str)
        title = f"Create GCS managed folder {target.folder_url}"
    if target.admins_note:
        summary = f"{summary} {target.admins_note}"
    action = ManualAction(title=title, summary=summary, commands=cmds)
    return (
        SetupStepResult("gcs_folder", "manual", summary, commands=cmds, detail=detail),
        [action],
    )


def _apply_gcs_iam(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    auth: GcsAuthContext,
    target: _GcsFolderTarget,
    *,
    dry_run: bool,
) -> tuple[SetupStepResult, list[ManualAction]]:
    pol_res = run_cli(
        runner,
        [
            tools.gcloud,
            "storage",
            "managed-folders",
            "get-iam-policy",
            target.folder_url,
            "--format=json",
        ],
        timeout_sec=SHORT_CLI_TIMEOUT_SEC,
        env=auth.env,
    )
    if pol_res.ok:
        has_binding, parse_err = _policy_has_binding(
            pol_res.stdout, member=target.member, role=target.role
        )
        if parse_err:
            return (
                SetupStepResult(
                    "gcs_folder",
                    "error",
                    f"Failed to parse IAM policy on {target.folder_url}.",
                    commands=(target.iam_str,),
                    detail=sanitize_text_snippet(parse_err),
                ),
                [],
            )
        if has_binding:
            return (
                SetupStepResult(
                    "gcs_folder",
                    "ok",
                    f"Managed folder {target.folder_url} exists and grants {target.role} to {target.member}.",
                ),
                [],
            )
    elif is_permission_denied(pol_res.stderr, pol_res.stdout):
        if dry_run:
            return (
                SetupStepResult(
                    "gcs_folder",
                    "ok",
                    f"Managed folder {target.folder_url} exists (IAM policy unreadable under read-only/agent scope).",
                    commands=(target.iam_str,),
                ),
                [],
            )
    else:
        detail = sanitize_text_snippet(pol_res.stderr) or sanitize_text_snippet(
            pol_res.stdout
        )
        return (
            SetupStepResult(
                "gcs_folder",
                "error",
                f"Failed to read IAM policy on {target.folder_url} (exit {pol_res.returncode}).",
                commands=(target.iam_str,),
                detail=detail,
            ),
            [],
        )

    if dry_run:
        return (
            SetupStepResult(
                "gcs_folder",
                "would_run",
                f"Managed folder {target.folder_url} exists; would bind {target.role} to {target.member}.",
                commands=(target.iam_str,),
            ),
            [],
        )

    bind_res = run_cli(
        runner, target.iam_cmd, timeout_sec=SHORT_CLI_TIMEOUT_SEC, env=auth.env
    )
    if bind_res.ok:
        return (
            SetupStepResult(
                "gcs_folder",
                "applied",
                f"Bound {target.role} to {target.member} on {target.folder_url}.",
                commands=(target.iam_str,),
            ),
            [],
        )
    detail = sanitize_text_snippet(bind_res.stderr) or sanitize_text_snippet(
        bind_res.stdout
    )
    if is_permission_denied(bind_res.stderr, bind_res.stdout):
        return _gcs_manual_result(target, detail=detail, folder_exists=True)
    return (
        SetupStepResult(
            "gcs_folder",
            "error",
            f"Failed to bind IAM policy on {target.folder_url} (exit {bind_res.returncode}).",
            commands=(target.iam_str,),
            detail=detail,
        ),
        [],
    )


def _create_and_bind_folder(
    runner: ProcessRunner, auth: GcsAuthContext, target: _GcsFolderTarget
) -> tuple[SetupStepResult, list[ManualAction]]:
    create_res = run_cli(
        runner, target.create_cmd, timeout_sec=SHORT_CLI_TIMEOUT_SEC, env=auth.env
    )
    if not create_res.ok:
        detail = sanitize_text_snippet(create_res.stderr) or sanitize_text_snippet(
            create_res.stdout
        )
        if is_permission_denied(create_res.stderr, create_res.stdout):
            return _gcs_manual_result(target, detail=detail)
        return (
            SetupStepResult(
                "gcs_folder",
                "error",
                f"Failed to create managed folder {target.folder_url} (exit {create_res.returncode}).",
                commands=(target.create_str,),
                detail=detail,
            ),
            [],
        )

    bind_res = run_cli(
        runner, target.iam_cmd, timeout_sec=SHORT_CLI_TIMEOUT_SEC, env=auth.env
    )
    if not bind_res.ok:
        detail = sanitize_text_snippet(bind_res.stderr) or sanitize_text_snippet(
            bind_res.stdout
        )
        if is_permission_denied(bind_res.stderr, bind_res.stdout):
            return _gcs_manual_result(target, detail=detail, folder_exists=True)
        return (
            SetupStepResult(
                "gcs_folder",
                "error",
                f"Created {target.folder_url} but failed to bind {target.role} (exit {bind_res.returncode}).",
                commands=(target.create_str, target.iam_str),
                detail=detail,
            ),
            [],
        )
    return (
        SetupStepResult(
            "gcs_folder",
            "applied",
            f"Created managed folder {target.folder_url} and bound {target.role} to {target.member}.",
            commands=(target.create_str, target.iam_str),
        ),
        [],
    )


def step_setup_gcs_folder(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    roster: OttoRoster,
    agent: AgentEntry,
    *,
    options: SetupOptions,
    identity_exists: bool = True,
    base_env: Mapping[str, str] | None = None,
) -> tuple[SetupStepResult, list[ManualAction]]:
    """Ensures the agent's isolated GCS managed folder and IAM binding exist."""
    if options.skip_gcs:
        return SetupStepResult("gcs_folder", "skipped", "Skipped via --skip-gcs."), []
    gcs_cfg = roster.fleet.gcs
    if gcs_cfg is None or not agent.gcs_folder:
        return (
            SetupStepResult(
                "gcs_folder",
                "skipped",
                "GCS bucket or agent gcs_folder is not configured in roster.",
            ),
            [],
        )

    folder_url = f"gs://{gcs_cfg.bucket}/{agent.gcs_folder}"
    member = f"user:{agent.email(roster.fleet.email_domain)}"
    role = gcs_cfg.folder_iam_role
    target = _GcsFolderTarget(
        folder_url=folder_url,
        member=member,
        role=role,
        create_cmd=(tools.gcloud, "storage", "managed-folders", "create", folder_url),
        iam_cmd=(
            tools.gcloud,
            "storage",
            "managed-folders",
            "add-iam-policy-binding",
            folder_url,
            f"--member={member}",
            f"--role={role}",
        ),
        admins_note=gcs_cfg.folder_admins_note,
    )
    if not identity_exists and not options.dry_run:
        return (
            SetupStepResult(
                "gcs_folder",
                "wait",
                f"Waiting for {agent.ldap}.prod in Ganpati before creating/binding {folder_url}.",
                commands=(target.create_str, target.iam_str),
            ),
            [],
        )

    scope = "devstorage.read_only" if options.dry_run else "devstorage.read_write"
    with GcsAuthSession(
        runner,
        tools,
        scope_suffix=scope,
        email_domain=roster.fleet.email_domain,
        base_env=base_env,
    ) as auth:
        if not auth.ok:
            return (
                SetupStepResult(
                    "gcs_folder",
                    "error",
                    auth.error or "GCS authentication unavailable.",
                    commands=(target.create_str, target.iam_str),
                ),
                [],
            )

        desc_res = run_cli(
            runner,
            [
                tools.gcloud,
                "storage",
                "managed-folders",
                "describe",
                folder_url,
                "--format=json",
            ],
            timeout_sec=SHORT_CLI_TIMEOUT_SEC,
            env=auth.env,
        )
        if desc_res.ok:
            return _apply_gcs_iam(
                runner, tools, auth, target, dry_run=options.dry_run
            )

        detail = sanitize_text_snippet(desc_res.stderr) or sanitize_text_snippet(
            desc_res.stdout
        )
        if is_permission_denied(desc_res.stderr, desc_res.stdout):
            return _gcs_manual_result(target, detail=detail)
        is_missing = (
            not desc_res.timed_out
            and desc_res.returncode != COMMAND_NOT_FOUND_EXIT_CODE
            and is_not_found(desc_res.stderr, desc_res.stdout)
        )
        if not is_missing:
            return (
                SetupStepResult(
                    "gcs_folder",
                    "error",
                    f"gcloud managed-folders describe failed for {folder_url} (exit {desc_res.returncode}).",
                    detail=detail,
                ),
                [],
            )
        if options.dry_run:
            return (
                SetupStepResult(
                    "gcs_folder",
                    "would_run",
                    f"Would create managed folder {folder_url} and bind {role} to {member}.",
                    commands=(target.create_str, target.iam_str),
                ),
                [],
            )
        return _create_and_bind_folder(runner, auth, target)
