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

"""External CLI discovery, safe invocation, and agent GCS auth for `otto`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
import html
import os
from pathlib import Path
import re
import shutil
import tempfile

from clients.buganizer_service import DEFAULT_ISSUES_CLI_BIN
from core.actor_principal import is_role_agent_principal
from core.process import ProcessResult, ProcessRunner

DEFAULT_ACLCHECK_BIN = "/google/bin/releases/ganpati-acls/tools/aclcheck"
DEFAULT_GANPATI2_BIN = "/usr/bin/ganpati2"
DEFAULT_AGENT_IDENTITY_BIN = (
    "/google/bin/releases/gemini-agents-agent-identity/agent_identity"
)
DEFAULT_GCLOUD_PAR = "/google/bin/releases/cloud-sdk-build/gcloud.par"
DEFAULT_STUBBY_BIN = "/usr/bin/stubby"
DEFAULT_LOAS_CHECK_BIN = "/usr/bin/loas_check"
DEFAULT_GCERTSTATUS_BIN = "/usr/bin/gcertstatus"
DEFAULT_MARINA_BIN = "/google/bin/releases/jetski-devs/marina/marina"
DEFAULT_GOB_CURL_BIN = "/usr/bin/gob-curl"
DEFAULT_BASH_BIN = "/bin/bash"
DEFAULT_BLAZE_BIN = "/usr/bin/blaze"

SHORT_CLI_TIMEOUT_SEC = 30.0
MEDIUM_CLI_TIMEOUT_SEC = 60.0
LONG_CLI_TIMEOUT_SEC = 120.0

_LOAS_ROLE_RE = re.compile(
    r"^\s*Available LOAS2 default role:\s*mdbuser/([a-zA-Z0-9._-]+)\s*$",
    re.MULTILINE,
)
_EMAIL_DOMAIN_RE = re.compile(r"^[A-Za-z0-9.-]+$")
_OAUTH2_TOKEN_RE = re.compile(r'oauth2_token:\s*"([^"]+)"')
_HTML_STYLE_SCRIPT_RE = re.compile(
    r"<(style|script)\b[^>]*>[\s\S]*?</\1>", re.IGNORECASE
)
_HTML_TITLE_RE = re.compile(r"<title\b[^>]*>([^<]*)</title>", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
# Real gob-curl error pages are under 2 KB; the cap bounds regex work on malformed bodies.
MAX_GOB_CURL_ERROR_BODY_CHARS = 4096
_FORBIDDEN_SHARED_SA_PREFIXES: tuple[str, ...] = (
    "capsule-sa-ar@",
    "insecure-cloudtop-shared-user@",
)


def _locate_executable(
    name: str,
    fallback_paths: Sequence[str],
    *,
    path_env: str | None = None,
) -> str:
    """Locates an executable preferring fallback release paths then PATH."""
    for candidate in fallback_paths:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    found = shutil.which(name, path=path_env)
    if found:
        return found
    return fallback_paths[0] if fallback_paths else name


@dataclass(frozen=True)
class OttoToolPaths:
    """Resolved paths for external CLIs invoked by `emu-dev-cli otto`."""

    aclcheck: str = DEFAULT_ACLCHECK_BIN
    ganpati2: str = DEFAULT_GANPATI2_BIN
    agent_identity: str = DEFAULT_AGENT_IDENTITY_BIN
    issues: str = DEFAULT_ISSUES_CLI_BIN
    gcloud: str = "gcloud"
    stubby: str = DEFAULT_STUBBY_BIN
    loas_check: str = DEFAULT_LOAS_CHECK_BIN
    gcertstatus: str = DEFAULT_GCERTSTATUS_BIN
    marina: str = DEFAULT_MARINA_BIN
    gob_curl: str = "gob-curl"
    bash: str = "bash"
    blaze: str = DEFAULT_BLAZE_BIN

    @classmethod
    def discover(cls, environ: Mapping[str, str] | None = None) -> OttoToolPaths:
        """Discovers installed CLI paths from standard locations and PATH."""
        path_env = None if environ is None else environ.get("PATH", "")
        return cls(
            aclcheck=_locate_executable(
                "aclcheck", (DEFAULT_ACLCHECK_BIN,), path_env=path_env
            ),
            ganpati2=_locate_executable(
                "ganpati2", (DEFAULT_GANPATI2_BIN,), path_env=path_env
            ),
            agent_identity=_locate_executable(
                "agent_identity",
                (DEFAULT_AGENT_IDENTITY_BIN,),
                path_env=path_env,
            ),
            issues=_locate_executable(
                "issues", (DEFAULT_ISSUES_CLI_BIN,), path_env=path_env
            ),
            gcloud=_locate_executable(
                "gcloud",
                ("/usr/bin/gcloud", DEFAULT_GCLOUD_PAR),
                path_env=path_env,
            ),
            stubby=_locate_executable(
                "stubby", (DEFAULT_STUBBY_BIN,), path_env=path_env
            ),
            loas_check=_locate_executable(
                "loas_check", (DEFAULT_LOAS_CHECK_BIN,), path_env=path_env
            ),
            gcertstatus=_locate_executable(
                "gcertstatus", (DEFAULT_GCERTSTATUS_BIN,), path_env=path_env
            ),
            marina=_locate_executable(
                "marina", (DEFAULT_MARINA_BIN,), path_env=path_env
            ),
            gob_curl=_locate_executable(
                "gob-curl", (DEFAULT_GOB_CURL_BIN,), path_env=path_env
            ),
            bash=_locate_executable(
                "bash", (DEFAULT_BASH_BIN,), path_env=path_env
            ),
            blaze=_locate_executable(
                "blaze",
                (DEFAULT_BLAZE_BIN,),
                path_env=path_env,
            ),
        )


def run_cli(
    runner: ProcessRunner,
    argv: Sequence[str],
    *,
    timeout_sec: float = SHORT_CLI_TIMEOUT_SEC,
    env: Mapping[str, str] | None = None,
    cwd: str | os.PathLike[str] | None = None,
) -> ProcessResult:
    """Runs an external CLI with closed stdin (`input_text=''`) so it never hangs."""
    return runner.run(
        list(argv),
        cwd=cwd,
        timeout_sec=timeout_sec,
        env=env,
        input_text="",
        check=False,
    )


def first_non_empty_line(text: str, *, max_chars: int = 200) -> str:
    """Returns a concise single-line diagnostic preview from CLI output."""
    for line in (text or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        return stripped if len(stripped) <= max_chars else stripped[: max_chars - 3] + "..."
    return ""


def summarize_gob_curl_error_body(raw_body: str, *, max_chars: int = 220) -> str:
    """Turns a `gob-curl` error body (HTML or plain text) into a one-line detail."""
    raw = (raw_body or "")[:MAX_GOB_CURL_ERROR_BODY_CHARS]
    title_m = _HTML_TITLE_RE.search(raw)
    if not title_m and not _HTML_TAG_RE.search(raw):
        return first_non_empty_line(raw, max_chars=max_chars) or "empty response"

    title = " ".join(html.unescape(title_m.group(1)).split()) if title_m else ""
    without_head = _HTML_STYLE_SCRIPT_RE.sub(" ", raw)
    without_title = _HTML_TITLE_RE.sub(" ", without_head)
    visible = " ".join(html.unescape(_HTML_TAG_RE.sub(" ", without_title)).split())
    combined = f"{title}: {visible}" if (title and visible) else (title or visible or "empty response")
    return combined if len(combined) <= max_chars else combined[: max_chars - 3] + "..."


def is_valid_email_domain(domain: str) -> bool:
    """Returns True when `domain` matches safe DNS hostname characters."""
    cleaned = domain.strip()
    return bool(cleaned and _EMAIL_DOMAIN_RE.fullmatch(cleaned))


def is_forbidden_shared_sa(account: str | None) -> bool:
    """Returns True when `account` is a shared capsule/cloudtop metadata SA."""
    lowered = (account or "").strip().lower()
    return any(lowered.startswith(prefix) for prefix in _FORBIDDEN_SHARED_SA_PREFIXES)


def detect_loas_principal(
    runner: ProcessRunner, tools: OttoToolPaths
) -> str | None:
    """Returns the default LOAS2 `mdbuser/<principal>` name, or None."""
    result = run_cli(runner, [tools.loas_check], timeout_sec=15.0)
    combined = f"{result.stdout}\n{result.stderr}"
    match = _LOAS_ROLE_RE.search(combined)
    return match.group(1).strip() if match else None


def mint_agent_oauth_token(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    *,
    agent_email: str,
    scope: str,
) -> tuple[str | None, str | None]:
    """Mints a narrow-scope OAuth2 token for `agent_email` via `CorpLogin.Exchange`.

    Returns `(token, None)` on success or `(None, error_detail)` on failure.
    Never falls back to `res.stdout` in error messages so a partial token
    printed before timeout/failure cannot leak.
    """
    if "@" not in agent_email or not is_valid_email_domain(agent_email.split("@", 1)[1]):
        return None, (
            f"Invalid agent email '{agent_email}' for CorpLogin.Exchange; "
            "verify roster email_domain matches ^[A-Za-z0-9.-]+$."
        )
    full_scope = (
        scope
        if scope.startswith("https://")
        else f"https://www.googleapis.com/auth/{scope.strip()}"
    )
    request = (
        f"target {{ scope: GAIA_USER name: '{agent_email}' }} "
        f"target_credential {{ type: OAUTH2_TOKEN "
        f"oauth2_attributes {{ scope: '{full_scope}' }} }}"
    )
    res = run_cli(
        runner,
        [
            tools.stubby,
            "--proto2",
            "call",
            "blade:sso",
            "CorpLogin.Exchange",
            request,
        ],
        timeout_sec=SHORT_CLI_TIMEOUT_SEC,
    )
    if not res.ok:
        detail = first_non_empty_line(res.stderr) or (
            "timed out" if res.timed_out else f"exit {res.returncode}"
        )
        return None, (
            f"CorpLogin.Exchange failed for '{agent_email}' ({detail}); "
            "verify LOAS2 credentials with loas_check or gcert."
        )

    match = _OAUTH2_TOKEN_RE.search(res.stdout)
    if not match or not match.group(1).strip():
        return None, (
            f"CorpLogin.Exchange returned no oauth2_token for '{agent_email}'; "
            "verify LOAS2 credentials with loas_check or gcert."
        )
    return match.group(1).strip(), None


def _write_scoped_token_file(
    token_dir: Path, token_value: str
) -> tuple[Path | None, str | None]:
    """Creates a mode-0600 token file under mode-0700 `token_dir` without fd leaks."""
    try:
        token_dir.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            os.chmod(token_dir, 0o700)
        fd, raw_path = tempfile.mkstemp(
            prefix=".otto_gcs_token.", dir=str(token_dir)
        )
    except OSError as exc:
        return None, (
            f"Could not create scoped GCS token file in '{token_dir}': {exc}. "
            "Check directory permissions and free disk space."
        )

    fd_owned = True
    try:
        if os.name != "nt":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd_owned = False
            handle.write(token_value)
        return Path(raw_path), None
    except OSError as exc:
        if fd_owned:
            os.close(fd)
        Path(raw_path).unlink(missing_ok=True)
        return None, (
            f"Could not write scoped GCS token file in '{token_dir}': {exc}. "
            "Check directory permissions and free disk space."
        )


@dataclass(frozen=True)
class GcsAuthContext:
    """Authentication state for running `gcloud storage` commands safely."""

    ok: bool
    principal: str | None
    account: str | None
    is_agent: bool
    env: Mapping[str, str] | None = None
    error: str | None = None


class GcsAuthSession(AbstractContextManager[GcsAuthContext]):
    """Manages a narrow-scope agent OAuth2 token file for `gcloud storage`.

    On role-agent capsules (`corpagent-*` / `groupagent-*`), mints a narrow-scope
    OAuth2 access token via `CorpLogin.Exchange`, writes it to a mode-0600 file
    under a mode-0700 directory, exposes `CLOUDSDK_AUTH_ACCESS_TOKEN_FILE` and
    `CLOUDSDK_CORE_ACCOUNT`, and unlinks the temporary token file on exit.
    Never falls back to shared capsule metadata SAs (`capsule-sa-ar@...`).
    """

    def __init__(
        self,
        runner: ProcessRunner,
        tools: OttoToolPaths,
        *,
        scope_suffix: str,
        email_domain: str,
        base_env: Mapping[str, str] | None = None,
        token_dir: Path | None = None,
    ) -> None:
        self._runner = runner
        self._tools = tools
        self._scope_suffix = scope_suffix.strip()
        self._email_domain = email_domain.strip() or "google.com"
        self._base_env = dict(os.environ if base_env is None else base_env)
        self._token_dir = token_dir
        self._token_file: Path | None = None
        self._context: GcsAuthContext | None = None

    def _resolve_token_dir(self) -> Path:
        if self._token_dir is not None:
            return self._token_dir
        home_raw = self._base_env.get("HOME") or str(Path.home())
        return Path(home_raw) / ".config" / "gcp"

    def _mint_agent_token_file(self, agent_email: str) -> tuple[Path | None, str | None]:
        token_value, err = mint_agent_oauth_token(
            self._runner,
            self._tools,
            agent_email=agent_email,
            scope=self._scope_suffix,
        )
        if err or not token_value:
            return None, err or f"CorpLogin.Exchange returned no oauth2_token for '{agent_email}'"
        return _write_scoped_token_file(self._resolve_token_dir(), token_value)

    def _open_human_auth(self, principal: str | None) -> GcsAuthContext:
        acct_res = run_cli(
            self._runner,
            [self._tools.gcloud, "config", "get-value", "account"],
            timeout_sec=15.0,
            env=self._base_env,
        )
        account = first_non_empty_line(acct_res.stdout) if acct_res.ok else ""
        if is_forbidden_shared_sa(account):
            return GcsAuthContext(
                ok=False,
                principal=principal,
                account=account,
                is_agent=False,
                error=(
                    f"Refusing to run gcloud storage under shared SA '{account}'. "
                    "Authenticate as a personal or dedicated agent identity."
                ),
            )
        return GcsAuthContext(
            ok=True,
            principal=principal,
            account=account or None,
            is_agent=False,
            env=dict(self._base_env),
        )

    def __enter__(self) -> GcsAuthContext:
        principal = detect_loas_principal(self._runner, self._tools)
        if is_role_agent_principal(principal):
            assert principal is not None
            if not is_valid_email_domain(self._email_domain):
                self._context = GcsAuthContext(
                    ok=False,
                    principal=principal,
                    account=None,
                    is_agent=True,
                    error=(
                        f"Invalid roster email_domain {self._email_domain!r}; "
                        "expected hostname characters matching ^[A-Za-z0-9.-]+$."
                    ),
                )
                return self._context
            agent_email = f"{principal}@{self._email_domain}"
            token_path, err = self._mint_agent_token_file(agent_email)
            if err or token_path is None:
                self._context = GcsAuthContext(
                    ok=False,
                    principal=principal,
                    account=agent_email,
                    is_agent=True,
                    error=err or f"Token exchange failed for '{agent_email}'",
                )
                return self._context
            self._token_file = token_path
            scoped_env = dict(self._base_env)
            scoped_env["CLOUDSDK_AUTH_ACCESS_TOKEN_FILE"] = str(token_path)
            scoped_env["CLOUDSDK_CORE_ACCOUNT"] = agent_email
            self._context = GcsAuthContext(
                ok=True,
                principal=principal,
                account=agent_email,
                is_agent=True,
                env=scoped_env,
            )
            return self._context

        self._context = self._open_human_auth(principal)
        return self._context

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        del exc_type, exc, tb
        if self._token_file is not None:
            try:
                self._token_file.unlink(missing_ok=True)
            except OSError:
                pass
            self._token_file = None
