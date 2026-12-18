#!/usr/bin/env python3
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

"""Jetski Web AuxPane UI Sidecar for the Android Emulator Custom Agent Harness."""

from collections.abc import Iterator
import contextlib
from http.server import ThreadingHTTPServer
import importlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import ModuleType
from typing import Any, Dict, List, Optional

PORT: int = int(os.environ.get("ANTIGRAVITY_SIDECAR_WEB_PORT", "8765"))
UI_TOKEN: str = os.environ.get("ANTIGRAVITY_SIDECAR_UI_TOKEN", "")
UI_TOKEN_HINT: str = "Open this panel from Jetski, which supplies ANTIGRAVITY_SIDECAR_UI_TOKEN."
WEB_SECURITY_FILENAME: str = "web_security.py"
CONFIGURED_SRC_DIR: str = "__EMU_DEV_CLI_SRC_DIR__"
_SRC_BOOTSTRAP_PACKAGES: tuple[str, ...] = ("core", "clients", "lib")


def _resolve_cli_src_dir() -> Optional[Path]:
    """Locates the `emu-dev-cli/src` directory from configured or source-tree paths."""
    candidates: List[Path] = []
    if CONFIGURED_SRC_DIR and not CONFIGURED_SRC_DIR.startswith("__"):
        candidates.append(Path(CONFIGURED_SRC_DIR))
    here = Path(__file__).resolve()
    if len(here.parents) > 4:
        candidates.append(here.parents[4] / "src")
    home = Path.home()
    candidates.extend([
        home / ".android" / "emu-dev-cli" / "lib",
        home / ".android" / "emu-dev-cli" / "lib" / "src",
        home / ".android" / "emu-dev-cli" / "src",
        home / "tools" / "aemu" / "tools" / "emu-dev-cli" / "src",
    ])
    for cand in candidates:
        if (cand / "core" / "web" / "__init__.py").is_file():
            return cand
    return None


@contextlib.contextmanager
def _rollback_sys_modules_on_error() -> Iterator[None]:
    """Removes any `sys.modules` entries added within the block if an exception occurs."""
    before_modules = set(sys.modules)
    try:
        yield
    except BaseException:
        for loaded_name in set(sys.modules) - before_modules:
            sys.modules.pop(loaded_name, None)
        raise


def _ensure_package_loaded(pkg_name: str, pkg_dir: Path) -> ModuleType:
    """Loads a package into `sys.modules` via `importlib.util` without mutating `sys.path`."""
    existing = sys.modules.get(pkg_name)
    if existing is not None:
        return existing
    init_py = pkg_dir / "__init__.py"
    spec = importlib.util.spec_from_file_location(
        pkg_name,
        init_py,
        submodule_search_locations=[str(pkg_dir)],
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load package {pkg_name} from {pkg_dir}")
    with _rollback_sys_modules_on_error():
        module = importlib.util.module_from_spec(spec)
        sys.modules[pkg_name] = module
        spec.loader.exec_module(module)
    return module


def _bootstrap_src_packages(src_dir: Path) -> None:
    """Idempotently loads `core`, `clients`, and `lib` in order without mutating `sys.path`."""
    with _rollback_sys_modules_on_error():
        for pkg_name in _SRC_BOOTSTRAP_PACKAGES:
            pkg_dir = src_dir / pkg_name
            if pkg_name not in sys.modules and (pkg_dir / "__init__.py").is_file():
                _ensure_package_loaded(pkg_name, pkg_dir)


def _import_src_module(module_name: str) -> ModuleType:
    """Imports `module_name` directly or after bootstrapping `src/` packages."""
    try:
        return importlib.import_module(module_name)
    except ImportError:
        src_dir = _resolve_cli_src_dir()
        if src_dir is None:
            raise
        _bootstrap_src_packages(src_dir)
        return importlib.import_module(module_name)


def _load_web_security() -> ModuleType:
    """Loads the CLI's request checks without importing the CLI.

    `emu-dev-cli harness install` copies `src/core/web/security.py` next to this file.
    When running from the source tree, the module is loaded from `src/core/web` instead.
    """
    here = Path(__file__).resolve()
    candidates = [here.with_name(WEB_SECURITY_FILENAME)]
    src_dir = _resolve_cli_src_dir()
    if src_dir is not None:
        candidates.append(src_dir / "core" / "web" / "security.py")
        candidates.append(src_dir / "lib" / WEB_SECURITY_FILENAME)
    for candidate in candidates:
        if not candidate.is_file():
            continue
        spec = importlib.util.spec_from_file_location("aemu_harness_web_security", candidate)
        if spec is not None and spec.loader is not None:
            module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = module
            spec.loader.exec_module(module)
            return module
    raise ImportError(
        f"aemu-harness sidecar cannot find {WEB_SECURITY_FILENAME} (looked in "
        f"{', '.join(str(c) for c in candidates)}). Re-run 'emu-dev-cli harness install'."
    )


def _load_understand_prove_presenter() -> Optional[ModuleType]:
    """Loads `lib.formal.understand_prove_presenter`, logging on failure."""
    try:
        return _import_src_module("lib.formal.understand_prove_presenter")
    except ImportError as exc:
        print(
            "warning: aemu-harness sidecar could not load "
            f"lib.formal.understand_prove_presenter ({exc}); the "
            "Understand & Prove tab will stay empty. Verify the emu-dev-cli "
            "src/ directory or re-run 'emu-dev-cli harness install'.",
            file=sys.stderr,
        )
        return None


core_actor_policy = _import_src_module("core.actor_policy")
core_web = _import_src_module("core.web")
workflow_state_summary = _import_src_module("lib.workflow_state_summary")
commit_dialects = _import_src_module("lib.commit_dialects")
commit_dialect_inputs = _import_src_module("lib.commit_dialect_inputs")
understand_prove_presenter: Optional[ModuleType] = (
    _load_understand_prove_presenter()
)
web_security = _load_web_security()
AgentProxy = core_web.AgentProxy
JsonRequestHandler = core_web.JsonRequestHandler
Router = core_web.Router
SecurityPolicy = core_web.SecurityPolicy
SIDECAR_PRELOAD_JS: str = core_web.SIDECAR_PRELOAD_JS
WebRequest = core_web.WebRequest

LIBS_CATALOG_PATH: Path = Path(__file__).with_name("libs_catalog.json")


def _load_libs_catalog() -> List[Dict[str, str]]:
    """Loads the reusable-library catalog rendered next to this file.

    The sidecar runs standalone and cannot import the CLI, so `emu-dev-cli harness install`
    writes `libs_catalog.json` from `lib.goldfish_libs_catalog.REUSABLE_LIBS_CATALOG`.
    Returns an empty list, with a warning, if the file is missing or malformed.
    """
    try:
        catalog = json.loads(LIBS_CATALOG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        catalog = None
        reason = str(exc)
    else:
        reason = f"expected a JSON list, got {type(catalog).__name__}"
    if isinstance(catalog, list):
        return catalog
    print(
        f"warning: aemu-harness sidecar could not load the library catalog "
        f"'{LIBS_CATALOG_PATH}' ({reason}), so the Libraries panel is empty. "
        "Re-run 'emu-dev-cli harness install' to regenerate it.",
        file=sys.stderr,
    )
    return []


SIDE_CAR_LIBS_CATALOG: List[Dict[str, str]] = _load_libs_catalog()


def _get_harness_dir() -> Path:
    env_dir = os.environ.get("EMU_DEV_CLI_HARNESS_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".cache" / "emu-dev-cli" / "harness"


def _default_workspace_repo_dir() -> Optional[Path]:
    """Returns `WORKSPACE_DIR` as a `Path` when configured and existing."""
    raw = os.environ.get("WORKSPACE_DIR", "").strip()
    if not raw:
        return None
    try:
        cand = Path(raw).expanduser()
    except RuntimeError:
        return None
    return cand if cand.is_dir() else None


def _empty_understand_prove_payload() -> Dict[str, Any]:
    """Returns a full-schema empty payload when presenter is unavailable."""
    up = understand_prove_presenter
    if up is not None:
        return up.build_empty_understand_prove_payload()
    return {
        "status": "empty",
        "summary": {
            "receipt_count": 0,
            "total_receipt_count": 0,
            "degraded_count": 0,
            "matching_head_count": 0,
            "artifact_count": 0,
            "total_artifact_count": 0,
            "statechart_count": 0,
            "renderable_count": 0,
            "spec_count": 0,
            "skipped_outside_roots": 0,
            "truncated_listing": False,
        },
        "roots": [],
        "receipts": [],
        "artifacts": [],
        "statecharts": [],
        "git_context": {
            "available": False,
            "head_sha": "",
            "short_sha": "",
            "subject": "",
        },
        "actions": [],
        "csp_policy": "",
    }


def _get_workflow_state_dir() -> Path:
    return workflow_state_summary.resolve_default_state_base_dir(create=False)


def _sanitize_conv_id(conv_id: Optional[str]) -> str:
    raw = (conv_id or "").strip()
    safe = "".join(c for c in raw if c.isalnum() or c in ("-", "_"))
    return safe or "default"


def validate_commit_message_live(
    message: Optional[str],
    *,
    dialect: object = None,
    repo_dir: object = None,
    project_name: object = None,
    rel_path: object = None,
) -> Dict[str, Any]:
    """Validates `message` (`dialect` -> `project_name`/`rel_path` -> `repo_dir`/`WORKSPACE_DIR`).

    Blank `dialect` falls back to auto-resolution. Raises `TypeError` (bad
    `message`/`dialect` type) or `ValueError` (unknown dialect / invalid `repo_dir`).
    """
    message_text = commit_dialect_inputs.require_optional_str(
        message, "message"
    ) or ""
    spec, source = commit_dialect_inputs.resolve_dialect_input(
        dialect,
        repo_root=commit_dialect_inputs.pick_workspace_repo_path(
            repo_dir, project_name=project_name, rel_path=rel_path
        ),
        project_name=project_name,
        rel_path=rel_path,
        path_label="repo_dir",
    )
    result = commit_dialects.audit_commit_message(
        message_text, dialect=spec, check_imperative=False)
    return {
        "valid": result.valid,
        "dialect": result.dialect.value,
        "display_name": spec.display_name,
        "source": source,
        "max_subject_length": spec.max_subject_len,
        "preferred_subject_length": spec.preferred_subject_len,
        "max_line_length": spec.max_line_len,
        "subject_length": result.subject_length,
        "max_body_line_length": result.max_body_line_length,
        "errors": list(result.error_messages),
        "warnings": list(result.warning_messages),
    }


def load_ledger_data(conversation_id: Optional[str]) -> Dict[str, Any]:
    """Reads the session ledger for conversation_id or the most recent active ledger."""
    sessions_dir = _get_harness_dir() / "sessions"
    if conversation_id:
        safe_id = _sanitize_conv_id(conversation_id)
        target = sessions_dir / f"{safe_id}.json"
        if target.is_file():
            try:
                return json.loads(target.read_text(encoding="utf-8"))
            except Exception:
                pass

    if not conversation_id and sessions_dir.is_dir():
        files = sorted(
            sessions_dir.glob("*.json"),
            key=lambda p: p.stat().st_mtime if p.exists() else 0,
            reverse=True,
        )
        for file_path in files:
            try:
                return json.loads(file_path.read_text(encoding="utf-8"))
            except Exception:
                continue

    return {
        "conversation_id": _sanitize_conv_id(conversation_id),
        "active_emulators": [],
        "stop_continuations": 0,
        "stats": {
            "commits_verified": 0,
            "guardrails_blocked": 0,
            "commands_rewritten": 0,
            "diagnostics_injected": 0,
            "emulators_launched": 0,
        },
        "events": [],
    }


def list_workflow_sessions(conversation_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Reads recent `emu-dev-cli` workflow state files via `workflow_state_summary`."""
    state_root = _get_workflow_state_dir()
    summaries = workflow_state_summary.list_workflow_summaries(
        state_root=state_root,
        active_only=False,
        include_sub_workflows=False,
        limit=15,
    )
    sessions: List[Dict[str, Any]] = []
    for item in summaries:
        wf_conv = item["conversation_id"]
        sessions.append({
            "workflow_name": item["workflow_name"],
            "state_id": item["state_id"],
            "state": item["state"],
            "step": item["step"],
            "retries": item["retries"],
            "stuck_reason": item["stuck_reason"],
            "conversation_id": wf_conv,
            "matches_conversation": bool(conversation_id and wf_conv == conversation_id),
            "updated_at": item["updated_at"],
            "is_runner_active": item["is_runner_active"],
            "runner_lease_status": item["runner_lease_status"],
            "is_display_active": item["is_display_active"],
            "is_auto_resumable": item["is_auto_resumable"],
        })
    return sessions


def _run_sidecar_agentapi(args: List[str], project_id: Optional[str] = None) -> Dict[str, Any]:
    """Invokes `agentapi` for Jetski Web sidecar conversation integration."""
    agentapi_bin = shutil.which("agentapi")
    if not agentapi_bin:
        cand = Path.home() / ".gemini" / "jetski" / "bin" / "agentapi"
        agentapi_bin = str(cand) if cand.is_file() else "agentapi"
    env = os.environ.copy()
    if project_id:
        env["ANTIGRAVITY_PROJECT_ID"] = project_id
    res = subprocess.run(
        [agentapi_bin, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        check=False,
        timeout=30,
    )
    if res.returncode != 0:
        raise RuntimeError(f"agentapi failed: {(res.stderr or '').strip()}")
    out = (res.stdout or "").strip()
    return json.loads(out) if out else {}


INDEX_HTML_PATH: Path = Path(__file__).with_name("index.html")


def build_actor_policy_context(actor_policy: Any = None) -> Dict[str, Any]:
    """Returns ActorPolicy-derived verdict filename, workflow, and gating flags."""
    policy = (
        actor_policy
        if actor_policy is not None
        else core_actor_policy.resolve_actor_policy()
    )
    verdict_filename = core_actor_policy.resolve_expected_review_verdict_filename(policy)
    can_mutate_remote = bool(policy.can_mutate_remote)
    can_review_gerrit = bool(policy.can_review_gerrit)
    wf_name = core_actor_policy.resolve_address_review_workflow_name(policy)
    wf_label = (
        "💬 Address Gerrit Review" if can_review_gerrit else "💬 Address Review (Local)"
    )
    return {
        "actor_kind": policy.actor_kind.value,
        "state_gate_mode": policy.state_gate_mode.value,
        "can_mutate_remote": can_mutate_remote,
        "can_review_gerrit": can_review_gerrit,
        "allow_remote_gerrit_staging": can_mutate_remote,
        "verdict_filename": verdict_filename,
        "address_review_workflow": wf_name,
        "address_review_label": wf_label,
    }


def _render_harness_index_html(actor_policy: Any = None) -> str:
    """Loads `index.html`, inlines `preload.js` and `ActorPolicy`, and injects the tab."""
    try:
        html = core_web.render_html_shell(
            INDEX_HTML_PATH,
            inline_preload=True,
            inline_preview_sandbox=False,
        )
    except OSError as exc:
        raise FileNotFoundError(
            f"aemu-harness sidecar cannot find '{INDEX_HTML_PATH}': {exc}. "
            "Re-run 'emu-dev-cli harness install' to restore it."
        ) from exc
    policy_ctx = build_actor_policy_context(actor_policy)
    html = (
        html.replace("__ACTOR_POLICY_JSON__", json.dumps(policy_ctx))
        .replace("__ADDRESS_REVIEW_LABEL__", policy_ctx["address_review_label"])
        .replace("__VERDICT_FILENAME__", policy_ctx["verdict_filename"])
    )
    up = understand_prove_presenter
    return up.inject_understand_prove_tab(html) if up is not None else html


_HARNESS_ROUTER = Router()
_HARNESS_AGENT_PROXY = AgentProxy(invoker=_run_sidecar_agentapi)
_HARNESS_AGENT_PROXY.register_routes(_HARNESS_ROUTER)


class HarnessSidecarHandler(JsonRequestHandler):
    """HTTP handler for the AEMU Harness Jetski Web AuxPane UI sidecar (`core.web`)."""

    security_policy = SecurityPolicy(
        expected_token="",
        token_hint=UI_TOKEN_HINT,
        public_get_routes=frozenset({"", "/", "/index.html", "/preload.js"}),
        protected_get_prefixes=("/api/",),
        enable_cors=False,
    )
    router = _HARNESS_ROUTER

    def _resolve_expected_token(self) -> str:
        """Returns the configured UI token from the handler, server, or module global."""
        if self.ui_token is not None:
            return str(self.ui_token)
        server_token = getattr(self.server, "ui_token", None)
        if server_token is not None:
            return str(server_token)
        return UI_TOKEN

    def handle_get_preload_js(self, _request: WebRequest) -> None:
        """Serves `/preload.js`."""
        self.send_javascript(SIDECAR_PRELOAD_JS)

    def handle_get_index(self, _request: WebRequest) -> None:
        """Serves `/` and `/index.html`."""
        self.send_html(
            _render_harness_index_html(getattr(self.server, "actor_policy", None))
        )

    def handle_get_state(self, request: WebRequest) -> None:
        """Serves `GET /api/state`."""
        conv_id = request.query_opt_str("conversationId")
        up = understand_prove_presenter
        if up is not None:
            up_data = up.build_understand_prove_payload(
                harness_root=_get_harness_dir(),
                repo_dir=_default_workspace_repo_dir(),
            )
        else:
            up_data = _empty_understand_prove_payload()
        self.send_json(
            {
                "ledger": load_ledger_data(conv_id),
                "workflows": list_workflow_sessions(conv_id),
                "libraries": SIDE_CAR_LIBS_CATALOG,
                "understand_prove": up_data,
                "actor_policy": build_actor_policy_context(
                    getattr(self.server, "actor_policy", None)
                ),
            }
        )

    def handle_get_understand_prove(self, request: WebRequest) -> None:
        """Serves `GET /api/understand-prove`."""
        up = understand_prove_presenter
        if up is None:
            self.send_json(_empty_understand_prove_payload())
            return
        workspace_repo = _default_workspace_repo_dir()
        raw_repo = request.query_opt_str("repo")
        if raw_repo:
            roots = (workspace_repo,) if workspace_repo is not None else ()
            status, payload = up.present_understand_prove_http_response(
                dict(request.query_params),
                roots,
                harness_root=_get_harness_dir(),
            )
            self.send_json(payload, status=status)
            return
        payload = up.build_understand_prove_payload(
            harness_root=_get_harness_dir(),
            repo_dir=workspace_repo,
            target_id=request.query_opt_str("target"),
            include_digests=request.query_bool("digests"),
        )
        self.send_json(payload)

    def handle_get_artifact(self, request: WebRequest) -> None:
        """Serves `GET /api/artifact` confined to formal and harness roots."""
        up = understand_prove_presenter
        if up is None:
            self.send_json(
                {
                    "error": (
                        "lib.formal.understand_prove_presenter failed to load; "
                        "check sidecar stderr logs or re-run "
                        "'emu-dev-cli harness install'."
                    )
                },
                status=503,
            )
            return
        roots = (up.get_formal_cache_root(), _get_harness_dir())
        status, payload = up.present_artifact_http_response(
            request.query_opt_str("path"), roots
        )
        self.send_json(payload, status=status)

    def handle_post_commit_validate(self, request: WebRequest) -> None:
        """Serves `POST /api/commit/validate`."""
        try:
            raw_repo = commit_dialect_inputs.first_repo_path(
                request.body.get("repo_dir"), request.body.get("workspace_dir")
            )
            payload = validate_commit_message_live(
                request.body.get("message"),
                dialect=request.body.get("dialect"),
                repo_dir=raw_repo,
                project_name=request.body.get("project_name"),
                rel_path=request.body.get("rel_path"),
            )
        except (TypeError, ValueError) as exc:
            self.send_json({"error": str(exc)}, status=400)
            return
        self.send_json(payload)

    def handle_post_workflow_approve(self, request: WebRequest) -> None:
        """Serves `POST /api/workflow/approve`."""
        state_id = request.body_str("state_id", strip=True)
        if not state_id:
            self.send_json({"error": "Missing state_id"}, status=400)
            return
        try:
            res = subprocess.run(
                ["emu-dev-cli", "workflow", "approve", "--state", state_id],
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except OSError as exc:
            self.send_json(
                {
                    "error": f"Failed to execute 'emu-dev-cli workflow approve --state {state_id}': {exc}",
                    "state_id": state_id,
                },
                status=500,
            )
            return
        if res.returncode != 0:
            detail = (res.stderr or res.stdout or f"exit code {res.returncode}").strip()
            self.send_json(
                {
                    "error": (
                        f"Failed to approve workflow state '{state_id}' "
                        f"(exit code {res.returncode}): {detail}"
                    ),
                    "state_id": state_id,
                    "exit_code": res.returncode,
                },
                status=500,
            )
            return
        self.send_json({"status": "approved", "state_id": state_id})


_HARNESS_ROUTER.add_get("/preload.js", HarnessSidecarHandler.handle_get_preload_js)
_HARNESS_ROUTER.add_get("/", HarnessSidecarHandler.handle_get_index)
_HARNESS_ROUTER.add_get("/index.html", HarnessSidecarHandler.handle_get_index)
_HARNESS_ROUTER.add_get("/api/state", HarnessSidecarHandler.handle_get_state)
_HARNESS_ROUTER.add_get(
    "/api/understand-prove",
    HarnessSidecarHandler.handle_get_understand_prove,
)
_HARNESS_ROUTER.add_get(
    "/api/artifact",
    HarnessSidecarHandler.handle_get_artifact,
)
_HARNESS_ROUTER.add_post(
    "/api/commit/validate", HarnessSidecarHandler.handle_post_commit_validate
)
_HARNESS_ROUTER.add_post(
    "/api/workflow/approve", HarnessSidecarHandler.handle_post_workflow_approve
)


def main() -> None:
    if not UI_TOKEN:
        print(
            "warning: ANTIGRAVITY_SIDECAR_UI_TOKEN is unset, so the aemu-harness sidecar rejects "
            "every API request. Start it from Jetski, which sets the token.",
            file=sys.stderr,
        )
    server = ThreadingHTTPServer(("127.0.0.1", PORT), HarnessSidecarHandler)
    server.serve_forever()


if __name__ == "__main__":
    main()
