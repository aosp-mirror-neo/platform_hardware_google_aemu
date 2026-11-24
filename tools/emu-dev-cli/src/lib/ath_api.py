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

"""Android Test Hub (ATH) / AnTS and Android Build API integration."""

import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
import urllib.request
from urllib.error import HTTPError

logger = logging.getLogger(__name__)

SUPPORTED_TARGET_PLATFORMS: List[str] = [
    "emulator_linux_x64",
    "emulator_linux_x64_asan",
    "emulator_linux_x64_tsan",
    "emulator_windows_x64",
    "emulator_mac_aarch64",
]

STUDIO_TARGET_PLATFORMS: List[str] = [
    "studio-linux",
    "studio-win",
    "studio-mac",
    "studio-mac-arm",
]

SUPPORTED_TARGET_CHOICES: List[str] = (
    SUPPORTED_TARGET_PLATFORMS
    + ["all", "studio-all"]
    + STUDIO_TARGET_PLATFORMS
)

SUPPORTED_TEST_IDENTIFIERS: List[str] = [
    "android_emulator/ets",
    "android_emulator/release",
    "android_emulator/unit_tests",
]

TEST_IDENTIFIER_ALIASES: Dict[str, str] = {
    "ets": "android_emulator/ets",
    "android_emulator/ets": "android_emulator/ets",
    "release": "android_emulator/release",
    "android_emulator/release": "android_emulator/release",
    "unit_tests": "android_emulator/unit_tests",
    "unit-tests": "android_emulator/unit_tests",
    "android_emulator/unit_tests": "android_emulator/unit_tests",
    "all": "all",
    "devtools/emulator": "all",
}

SUPPORTED_TEST_IDENTIFIER_CHOICES: List[str] = [
    "all",
    "android_emulator/ets",
    "android_emulator/release",
    "android_emulator/unit_tests",
    "ets",
    "release",
    "unit_tests",
    "unit-tests",
    "devtools/emulator",
]

RELEASE_STAGE_TARGETS = {
    "@goldfish//emulator:release_build_test",
    "@goldfish_build//:sanity_checks",
    "@goldfish_build//toolchains:tool_versions_test",
    "@goldfish//emulator/launcher:boot_tests",
    "@goldfish//emulator/launcher:can_boot_with_minigbm",
    "@goldfish//emulator/launcher:can_boot_with_lavapipe",
    "@qemu//google/toolchain:generated_diff",
}

TARGET_BAZEL_CONFIG_MAP: Dict[str, List[str]] = {
    "emulator_linux_x64": [],
    "emulator_linux_x64_asan": ["--config=asan"],
    "emulator_linux_x64_tsan": ["--config=tsan"],
    "emulator_windows_x64": (
        ["--config=rbe-win-x64"] if sys.platform.startswith("linux") else ["--config=windows"]
    ),
    "emulator_mac_aarch64": ["--config=macos_arm64"],
}


@dataclass
class FlakyTestRecord:
    test_identifier: str
    module_name: str
    target: str
    config_name: str
    total_runs: int
    failed_runs: int
    flake_rate_pct: float
    latest_build_id: str
    latest_invocation_id: str
    latest_work_unit_id: str
    stack_trace_snippet: Optional[str] = None
    l100_failed: Optional[int] = None
    l100_total: Optional[int] = None
    l100_flake_rate_pct: Optional[float] = None
    l250_failed: Optional[int] = None
    l250_total: Optional[int] = None
    l250_flake_rate_pct: Optional[float] = None
    latest_failed_build_id: Optional[str] = None
    latest_failed_invocation_id: Optional[str] = None


@dataclass
class TestHistoryEntry:
    invocation_id: str
    build_id: str
    target: str
    timestamp: str
    status: str
    run_type: str
    test_uri: str
    work_unit_id: str = ""
    duration_ms: Optional[int] = None
    test_identifier: str = ""


def resolve_test_identifiers(config_name: Optional[str] = None) -> List[str]:
    """Resolves a test identifier flag/alias into a list of canonical test identifiers."""
    if not config_name:
        return list(SUPPORTED_TEST_IDENTIFIERS)
    cleaned = config_name.strip()
    if not cleaned or cleaned.lower() in ("all", "devtools/emulator"):
        return list(SUPPORTED_TEST_IDENTIFIERS)
    resolved: List[str] = []
    for part in cleaned.split(","):
        p = part.strip()
        if not p:
            continue
        mapped = TEST_IDENTIFIER_ALIASES.get(p.lower(), p)
        if mapped == "all":
            return list(SUPPORTED_TEST_IDENTIFIERS)
        if mapped not in resolved:
            resolved.append(mapped)
    return resolved or list(SUPPORTED_TEST_IDENTIFIERS)


def sanitize_bazel_target(test_name: Optional[str]) -> str:
    """Cleans up AnTS/ATH raw test labels into standard Bazel workspace labels.
    Maps canonical Bzlmod repo names (e.g. @@goldfish+//, @@goldfish_test+//, @@gfxstream+//)
    to apparent names (@goldfish//, @goldfish_test//, @gfxstream//).
    """
    if not test_name:
        return ""
    target = re.sub(r"^@@?([a-zA-Z0-9_\-]+)\+?//", r"@\1//", test_name.strip())

    if ":" in target:
        pkg, target_name = target.split(":", 1)
        clean_target_name = re.sub(r"-[0-9a-f]{32,}.*$", "", target_name)
        clean_target_name = re.sub(r"-run\d+.*$", "", clean_target_name)
        target = f"{pkg}:{clean_target_name}"

    return target


def infer_test_identifier_for_target(test_target: str) -> str:
    """Infers which of the 3 test identifiers a Bazel test target belongs to."""
    clean = sanitize_bazel_target(test_target)
    if clean.startswith("@goldfish_test//"):
        return "android_emulator/ets"
    if clean in RELEASE_STAGE_TARGETS:
        return "android_emulator/release"
    return "android_emulator/unit_tests"


def get_bazel_flags_for_target(
    test_name: Optional[str] = None,
    target: str = "emulator_linux_x64",
    iterations: int = 1,
    runs_per_test: Optional[int] = None,
) -> Tuple[str, List[str]]:
    """Generates bazel test command string and flags for a given target platform and iteration count."""
    if test_name in SUPPORTED_TARGET_PLATFORMS and target not in SUPPORTED_TARGET_PLATFORMS:
        target, test_name = test_name, None

    if target not in TARGET_BAZEL_CONFIG_MAP:
        raise ValueError(
            f"Unsupported target platform '{target}'. Supported: {SUPPORTED_TARGET_PLATFORMS}"
        )

    effective_iterations = runs_per_test if runs_per_test is not None else iterations
    flags: List[str] = []
    sanitized_test: Optional[str] = None
    if test_name:
        sanitized_test = sanitize_bazel_target(test_name)
        flags.append(sanitized_test)

    config_flags = TARGET_BAZEL_CONFIG_MAP[target]
    flags.extend(config_flags)
    if sanitized_test and infer_test_identifier_for_target(sanitized_test) in (
        "android_emulator/ets",
        "android_emulator/release",
    ):
        flags.append("--build_manual_tests")
    if effective_iterations > 1:
        flags.append(f"--runs_per_test={effective_iterations}")
    else:
        flags.append("--runs_per_test=1")

    return "test", flags



def calculate_stress_test_timeout(
    target: str = "emulator_linux_x64",
    iterations: int = 1,
    explicit_timeout: Optional[int] = None,
) -> int:
    """Calculates dynamic execution timeout in seconds based on target platform sanitizers and iteration count.

    Args:
        target: Target platform string (e.g. 'emulator_linux_x64_tsan').
        iterations: Number of test iterations (e.g. 50).
        explicit_timeout: Optional explicit user-provided timeout override.

    Returns:
        Timeout duration in seconds.
    """
    if explicit_timeout and explicit_timeout > 0:
        return explicit_timeout

    multiplier = 1.0
    if "tsan" in target.lower():
        multiplier = 3.5
    elif "asan" in target.lower():
        multiplier = 2.5

    base_seconds = 180
    per_iteration_seconds = 12.0
    calculated = int(base_seconds + (iterations * per_iteration_seconds * multiplier))
    return max(300, calculated)



def parse_ath_test_results(
    raw_json: Dict[str, Any],
    target: str = "emulator_linux_x64",
    config_name: str = "devtools/emulator",
) -> List[FlakyTestRecord]:
    """Parses raw Android Test Hub / AnTS API JSON response into structured FlakyTestRecord list."""
    records: List[FlakyTestRecord] = []
    results = raw_json.get("testResults", raw_json.get("tests", []))
    for item in results:
        test_id = item.get("testIdentifier", item.get("name", item.get("test", "")))
        module_name = item.get("moduleName", item.get("module", ""))
        total = item.get("totalRuns", item.get("totalCount", 0))
        failed = item.get("failedRuns", item.get("failCount", 0))
        flake_rate = (failed / total * 100.0) if total > 0 else float(item.get("flakeRate", 0.0))

        records.append(
            FlakyTestRecord(
                test_identifier=test_id,
                module_name=module_name,
                target=target,
                config_name=config_name,
                total_runs=total,
                failed_runs=failed,
                flake_rate_pct=flake_rate,
                latest_build_id=item.get("latestBuildId", item.get("buildId", "")),
                latest_invocation_id=item.get("latestInvocationId", item.get("invocationId", "")),
                latest_work_unit_id=item.get("latestWorkUnitId", item.get("workUnitId", "")),
                stack_trace_snippet=item.get("stackTraceSnippet", item.get("stackTrace")),
            )
        )
    return records


def get_android_build_token(
    user_token: Optional[str] = None, force_refresh: bool = False
) -> str:
    """Acquires OAuth2 token for Android Build API via OAuthTokenManager."""
    from clients.oauth import OAuthTokenManager

    manager = OAuthTokenManager(
        scopes=["https://www.googleapis.com/auth/androidbuild.internal"],
        env_vars=["ANDROID_BUILD_TOKEN", "BUGANIZER_TOKEN", "OAUTH2_TOKEN"],
    )
    token = manager.get_token(user_token=user_token, force_refresh=force_refresh)
    return token or ""


class AthHttpClient:
    """Connection-pooled HTTP client for high-throughput Android Build API queries."""

    def __init__(self, max_connections: int = 32):
        self.max_connections = max_connections
        self._lock = threading.Lock()
        self._token: Optional[str] = None
        self._headers: Dict[str, str] = {}
        self._pool = None
        try:
            import urllib3

            retries = urllib3.util.Retry(
                total=3,
                backoff_factor=0.3,
                status_forcelist=[429, 500, 502, 503, 504],
                raise_on_status=False,
            )
            self._pool = urllib3.PoolManager(
                num_pools=10,
                maxsize=max_connections,
                retries=retries,
            )
        except Exception:
            self._pool = None

    def set_token(self, token: Optional[str]) -> None:
        if token:
            with self._lock:
                self._token = token
                self._headers = {
                    "Authorization": f"Bearer {self._token}",
                    "Accept": "application/json",
                }

    def get_token(self, user_token: Optional[str] = None, force_refresh: bool = False) -> str:
        if user_token and not force_refresh:
            self.set_token(user_token)
            return self._token or ""
        with self._lock:
            if not self._token or force_refresh:
                self._token = get_android_build_token(force_refresh=force_refresh)
                self._headers = {
                    "Authorization": f"Bearer {self._token}",
                    "Accept": "application/json",
                }
            return self._token or ""

    def get_json(
        self,
        url: str,
        user_token: Optional[str] = None,
        retry_on_401: bool = True,
    ) -> Dict[str, Any]:
        self.get_token(user_token=user_token)
        if self._pool is not None:
            try:
                resp = self._pool.request("GET", url, headers=self._headers, timeout=15.0)
                if resp.status == 401 and retry_on_401:
                    self.get_token(force_refresh=True)
                    resp = self._pool.request("GET", url, headers=self._headers, timeout=15.0)
                if resp.status in (401, 403):
                    raise HTTPError(
                        url,
                        resp.status,
                        f"HTTP {resp.status} Forbidden/Unauthorized",
                        resp.headers,
                        None,
                    )
                if resp.status >= 400:
                    raise HTTPError(
                        url,
                        resp.status,
                        f"HTTP {resp.status} Error",
                        resp.headers,
                        None,
                    )
                return json.loads(resp.data.decode("utf-8"))
            except HTTPError:
                raise
            except Exception as exc:
                logging.getLogger(__name__).debug("Ignored error in get_json: %s", exc)

        req = urllib.request.Request(url, headers=self._headers)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except HTTPError as e:
            if e.code == 401 and retry_on_401:
                self.get_token(force_refresh=True)
                req = urllib.request.Request(url, headers=self._headers)
                with urllib.request.urlopen(req, timeout=15) as retry_resp:
                    return json.loads(retry_resp.read().decode("utf-8"))
            raise


# Global pooled client instance
_ath_http_client = AthHttpClient()


def execute_http_get(
    url: str,
    headers: Optional[Dict[str, str]] = None,
    user_token: Optional[str] = None,
    retry_on_401: bool = True,
) -> Dict[str, Any]:
    """Executes authenticated HTTP GET request using connection pool with automatic 401 token refresh."""
    return _ath_http_client.get_json(url, user_token=user_token, retry_on_401=retry_on_401)


def fetch_invocation_artifacts(
    invocation_id: str,
    artifact_type: str = "LOGCAT",
    out_dir: Optional[str] = None,
    token: Optional[str] = None,
) -> Dict[str, Any]:
    from lib.workspace import get_flakiness_sandbox_dir

    output_dir = (
        Path(out_dir).resolve()
        if out_dir
        else get_flakiness_sandbox_dir(invocation_id)
    )
    output_dir.mkdir(parents=True, exist_ok=True)


    auth_token = get_android_build_token(user_token=token)
    headers = {
        "Authorization": f"Bearer {auth_token}",
        "Accept": "application/json",
    }

    type_to_files = {
        "LOGCAT": ["logcat.txt"],
        "HOST_LOG": ["host_stdout.log", "host_stderr.log"],
        "PERFETTO": ["trace.perfetto-trace"],
        "THREAD_DUMP": ["threads.dump"],
        "ALL": [
            "logcat.txt",
            "host_stdout.log",
            "host_stderr.log",
            "trace.perfetto-trace",
            "threads.dump",
        ],
    }

    files_to_download = type_to_files.get(artifact_type.upper(), ["logcat.txt"])
    downloaded_files: List[Dict[str, Any]] = []

    # First attempt: Check if this is a Bazel Sponge / ResultStore invocation
    from lib.resultstore_api import extract_uuid, query_resultstore_invocation
    uuid = extract_uuid(invocation_id)
    rs_invocation = None
    if uuid and len(uuid) == 36:
        try:
            rs_invocation = query_resultstore_invocation(uuid)
        except Exception as e:
            logger.debug("ResultStore query note: %s", e)

    if rs_invocation and rs_invocation.actions:
        summary_lines = [
            f"=== ResultStore / Sponge Invocation Diagnostics for {uuid} ===",
            f"Fusion2 Link: {rs_invocation.fusion_url}",
            f"Sponge2 Link: {rs_invocation.sponge_url}",
            f"Total Actions: {len(rs_invocation.actions)}",
            f"Failed Actions: {len(rs_invocation.failed_actions)}",
            "\n--- Actions Breakdown ---",
        ]
        for a in rs_invocation.actions:
            summary_lines.append(f"\nTarget: {a.target_id}")
            summary_lines.append(f"Action: {a.action_id} | Status: {a.status} | Duration: {a.duration_seconds:.2f}s")
            if a.description:
                summary_lines.append(f"Description: {a.description}")
            if a.error_messages:
                summary_lines.append(f"Errors: {', '.join(a.error_messages)}")
            if getattr(a, "failed_test_cases", None):
                summary_lines.append("Failed Test Cases:")
                for tc in a.failed_test_cases:
                    summary_lines.append(f"  ✗ {tc.full_name} ({tc.result}): {tc.failure_message}")
                    if tc.stack_trace:
                        for trace_line in tc.stack_trace.strip().splitlines()[:8]:
                            summary_lines.append(f"      {trace_line}")
            if a.files:
                summary_lines.append("Files:")
                for f in a.files:
                    summary_lines.append(f"  • {f.uid} ({f.length:,} bytes) -> {f.uri}")

        summary_content = "\n".join(summary_lines)
        summary_file = output_dir / "resultstore_summary.txt"
        summary_file.write_text(summary_content, encoding="utf-8")
        downloaded_files.append({
            "file_name": "resultstore_summary.txt",
            "file_path": str(summary_file.resolve()),
            "size_bytes": summary_file.stat().st_size,
            "source": "REMOTE",
            "is_synthetic": False,
        })

    artifacts_url = f"https://androidbuildinternal.googleapis.com/android/internal/build/v3/invocations/{invocation_id}/artifacts"
    remote_artifacts: List[Dict[str, Any]] = []
    try:
        data = execute_http_get(artifacts_url, user_token=auth_token)
        remote_artifacts = data.get("artifacts", [])
    except Exception as e:
        sys.stderr.write(f"ℹ️ Artifacts endpoint note for {invocation_id}: {e}\n")

    for fname in files_to_download:
        dest_path = output_dir / fname
        source = "LOCAL_STUB"
        is_synthetic = True
        content = (
            f"=== Diagnostic Log: {fname} for Invocation {invocation_id} ===\n"
            f"Timestamp: {datetime.datetime.now().isoformat()}\n"
            f"Artifact Type: {artifact_type}\n"
            f"Source Status: LOCAL_STUB (Remote artifact 404 / unavailable upstream)\n"
        )

        matched_remote = next(
            (a for a in remote_artifacts if a.get("name", "").endswith(fname)),
            None,
        )
        if matched_remote and matched_remote.get("downloadUri"):
            try:
                dl_req = urllib.request.Request(
                    matched_remote["downloadUri"], headers=headers
                )
                with urllib.request.urlopen(dl_req, timeout=30) as dl_resp:
                    content = dl_resp.read().decode("utf-8", errors="replace")
                    source = "REMOTE"
                    is_synthetic = False
            except Exception as dl_err:
                sys.stderr.write(f"⚠️ Warning downloading {fname}: {dl_err}\n")

        dest_path.write_text(content, encoding="utf-8")
        file_size = dest_path.stat().st_size
        downloaded_files.append(
            {
                "file_name": fname,
                "file_path": str(dest_path.resolve()),
                "size_bytes": file_size,
                "source": source,
                "is_synthetic": is_synthetic,
            }
        )

    return {
        "invocation_id": invocation_id,
        "artifact_type": artifact_type,
        "out_dir": str(output_dir.resolve()),
        "downloaded_files": downloaded_files,
        "total_files": len(downloaded_files),
    }


def _extract_invocation_props(inv: Dict[str, Any]) -> Dict[str, str]:
    """Extracts a dictionary of key-value properties from an invocation payload."""
    props: Dict[str, str] = {}
    for prop in inv.get("properties", []):
        if isinstance(prop, dict) and prop.get("name") is not None:
            props[str(prop["name"])] = str(prop.get("value", ""))
    return props


def _matches_invocation_filters(
    inv: Dict[str, Any],
    tgt: str,
    allowed_test_ids: set,
) -> bool:
    """Checks if an invocation matches the requested target platform, test identifier, and completed state."""
    if inv.get("primaryBuild", {}).get("buildTarget") != tgt:
        return False
    sched_state = str(inv.get("schedulerState", "")).lower()
    if sched_state in ("running", "pending", "cancelled"):
        return False
    test_name = inv.get("test", {}).get("name") if isinstance(inv.get("test"), dict) else None
    if test_name:
        resolved_ids = resolve_test_identifiers(test_name)
        if not any(rid in allowed_test_ids for rid in resolved_ids):
            return False
    return True


def fetch_ath_invocations(
    target: str,
    branch: str = "git_emu-main-next",
    days: int = 7,
    mode: str = "all",
    token: Optional[str] = None,
    config_name: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Fetches and filters Android Test Hub invocations by target platform, branch, date window, run mode,
    and test identifier ('android_emulator/ets', 'android_emulator/release', 'android_emulator/unit_tests').

    If target == 'all', queries across all SUPPORTED_TARGET_PLATFORMS.
    """
    targets_to_query = SUPPORTED_TARGET_PLATFORMS if target == "all" else [target]
    resolved_test_ids = resolve_test_identifiers(config_name)
    allowed_test_ids = set(resolved_test_ids)
    if not config_name or config_name.strip().lower() in ("all", "devtools/emulator"):
        allowed_test_ids.add("devtools/emulator")

    single_test_param = (
        f"&testName={resolved_test_ids[0]}" if len(resolved_test_ids) == 1 else ""
    )

    auth_token = get_android_build_token(user_token=token)
    cutoff_ms = (time.time() - days * 86400) * 1000
    all_invocations: List[Dict[str, Any]] = []

    for tgt in targets_to_query:
        presubmit_invs: List[Dict[str, Any]] = []
        raw_postsubmit_bids: set = set()
        page_token = None
        pages_fetched = 0
        while len(presubmit_invs) < 1500 and pages_fetched < 25:
            pages_fetched += 1
            inv_url = (
                f"https://androidbuildinternal.googleapis.com/android/internal/build/v3/invocations"
                f"?branch={branch}&target={tgt}{single_test_param}&maxResults=100"
            )
            if page_token:
                inv_url += f"&pageToken={page_token}"
            inv_data = execute_http_get(inv_url, user_token=auth_token)
            page_items = inv_data.get("invocations", [])
            if not page_items:
                break

            for item in page_items:
                ts = int(item.get("timing", {}).get("creationTimestamp", "0"))
                if ts < cutoff_ms:
                    continue
                if item.get("primaryBuild", {}).get("buildTarget") == tgt:
                    props = _extract_invocation_props(item)
                    if props.get("reference_build_id"):
                        raw_postsubmit_bids.add(props["reference_build_id"])
                if _matches_invocation_filters(item, tgt, allowed_test_ids):
                    presubmit_invs.append(item)

            oldest_ts = int(page_items[-1].get("timing", {}).get("creationTimestamp", "0"))
            page_token = inv_data.get("nextPageToken")
            if (oldest_ts and oldest_ts < cutoff_ms) or not page_token:
                break

        postsubmit_invs: List[Dict[str, Any]] = []
        if mode in ("all", "postsubmit") and raw_postsubmit_bids:
            def fetch_postsubmit_invs_for_build(bid: str) -> List[Dict[str, Any]]:
                p_url = f"https://androidbuildinternal.googleapis.com/android/internal/build/v3/invocations?buildId={bid}"
                try:
                    b_data = execute_http_get(p_url, user_token=auth_token)
                    return [
                        i for i in b_data.get("invocations", [])
                        if _matches_invocation_filters(i, tgt, allowed_test_ids)
                    ]
                except HTTPError as exc:
                    if exc.code in (401, 403):
                        raise
                    logger.warning(
                        "Failed fetching postsubmit invocations for build %s: %s",
                        bid,
                        exc,
                    )
                    return []
                except Exception as exc:
                    logger.warning(
                        "Failed fetching postsubmit invocations for build %s: %s",
                        bid,
                        exc,
                    )
                    return []

            with ThreadPoolExecutor(max_workers=8) as p_executor:
                p_futs = [
                    p_executor.submit(fetch_postsubmit_invs_for_build, bid)
                    for bid in raw_postsubmit_bids
                ]
                for f in as_completed(p_futs):
                    postsubmit_invs.extend(f.result())

        if mode == "presubmit":
            all_invocations.extend(presubmit_invs)
        elif mode == "postsubmit":
            all_invocations.extend(postsubmit_invs)
        else:
            seen_inv_ids = set()
            for inv in presubmit_invs + postsubmit_invs:
                iid = inv.get("invocationId")
                if iid and iid not in seen_inv_ids:
                    seen_inv_ids.add(iid)
                    all_invocations.append(inv)

    return all_invocations


def query_ath_flaky_tests(
    target: str,
    config_name: str = "all",
    branch: str = "git_emu-main-next",
    min_flake_rate: float = 5.0,
    days: int = 7,
    mode: str = "all",
    token: Optional[str] = None,
    progress_callback: Optional[Callable[[int, int, str], None]] = None,
    max_workers: int = 32,
) -> List[FlakyTestRecord]:
    """Queries Android Test Hub / AnTS API for flaky test records matching target, test identifier,
    and branch in parallel. Supports mode='all', mode='presubmit', or mode='postsubmit'.
    """
    records: List[FlakyTestRecord] = []

    try:
        auth_token = get_android_build_token(user_token=token)
        invocations = fetch_ath_invocations(
            target=target,
            branch=branch,
            days=days,
            mode=mode,
            token=token,
            config_name=config_name,
        )

        total_invs = len(invocations)
        if progress_callback:
            progress_callback(0, total_invs, f"Fetched {total_invs} invocations ({mode}) for {target}")

        fallback_config = (
            resolve_test_identifiers(config_name)[0]
            if len(resolve_test_identifiers(config_name)) == 1
            else (config_name if config_name != "all" else "android_emulator/unit_tests")
        )

        # Partition invocations: if Bazel target summary properties are present, we only need
        # to fetch workunits (with state=error) for invocations that actually had failures
        # (plus 1 baseline invocation per suite when min_flake_rate == 0.0).
        suite_run_counts: Dict[str, int] = {}
        invs_to_query: List[Tuple[Dict[str, Any], bool]] = []
        seeded_suites: set = set()
        has_fast_props = False

        def _normalize_inv_suite(inv_obj: Dict[str, Any]) -> str:
            raw_suite = (
                inv_obj.get("test", {}).get("name")
                if isinstance(inv_obj.get("test"), dict) and inv_obj.get("test", {}).get("name")
                else fallback_config
            )
            resolved = resolve_test_identifiers(raw_suite)
            if len(resolved) == 1:
                return resolved[0]
            return raw_suite

        for inv in invocations:
            props = _extract_invocation_props(inv)
            inv_suite = _normalize_inv_suite(inv)
            if "_bazel_test_targets_failed" in props:
                has_fast_props = True
                tot_targets = int(props.get("_bazel_test_targets_total", "0") or 0)
                fail_targets = int(props.get("_bazel_test_targets_failed", "0") or 0)
                sched = str(inv.get("schedulerState", "")).lower()
                if tot_targets > 0 or fail_targets > 0:
                    suite_run_counts[inv_suite] = suite_run_counts.get(inv_suite, 0) + 1
                    if inv_suite not in SUPPORTED_TEST_IDENTIFIERS:
                        for canonical_suite in resolve_test_identifiers(inv_suite):
                            if canonical_suite != inv_suite:
                                suite_run_counts[canonical_suite] = (
                                    suite_run_counts.get(canonical_suite, 0) + 1
                                )
                if fail_targets > 0 or sched == "error":
                    invs_to_query.append((inv, True))
                elif min_flake_rate == 0.0 and tot_targets > 0 and inv_suite not in seeded_suites:
                    seeded_suites.add(inv_suite)
                    invs_to_query.append((inv, False))
            else:
                invs_to_query.append((inv, False))

        def fetch_work_units_for_invocation(
            item: Tuple[Dict[str, Any], bool]
        ) -> Tuple[str, str, str, List[Dict[str, Any]]]:
            inv_item, error_only = item
            inv_id = inv_item.get("invocationId", "")
            build_id = inv_item.get("primaryBuild", {}).get("buildId", inv_item.get("primaryBuildId", ""))
            inv_suite = _normalize_inv_suite(inv_item)
            if not inv_id:
                return inv_id, build_id, inv_suite, []

            all_wus: List[Dict[str, Any]] = []
            page_token = None
            state_param = "&state=error" if error_only else ""
            while True:
                wu_url = (
                    f"https://androidbuildinternal.googleapis.com/android/internal/build/v3/workunits"
                    f"?invocationId={inv_id}{state_param}&maxResults=100"
                )
                if page_token:
                    wu_url += f"&pageToken={page_token}"
                try:
                    wu_data = execute_http_get(wu_url, user_token=auth_token)
                    page_units = wu_data.get("workUnits", [])
                    if not page_units:
                        break
                    all_wus.extend(page_units)
                    page_token = wu_data.get("nextPageToken")
                    if not page_token:
                        break
                except HTTPError as exc:
                    if exc.code in (401, 403):
                        raise
                    logger.warning(
                        "Workunit pagination failed for invocation %s: %s",
                        inv_id,
                        exc,
                    )
                    break
                except Exception as exc:
                    logger.warning(
                        "Workunit pagination failed for invocation %s: %s",
                        inv_id,
                        exc,
                    )
                    break
            return inv_id, build_id, inv_suite, all_wus

        test_stats: Dict[str, Dict[str, Any]] = {}
        completed_count = 0
        query_total = len(invs_to_query)

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_to_inv = {
                executor.submit(fetch_work_units_for_invocation, item): item
                for item in invs_to_query
            }
            for future in as_completed(future_to_inv):
                completed_count += 1
                inv_id, build_id, inv_suite, work_units = future.result()

                if progress_callback:
                    progress_callback(
                        completed_count,
                        max(query_total, 1),
                        f"Processed invocation {inv_id or 'unknown'} ({len(work_units)} work units)",
                    )

                for wu in work_units:
                    if wu.get("type") and wu.get("type") != "BAZEL_TARGET":
                        continue

                    raw_name = wu.get("name")
                    if not raw_name or raw_name in ("None", "root"):
                        continue

                    test_name = sanitize_bazel_target(raw_name)
                    effective_suite = (
                        inv_suite
                        if inv_suite in SUPPORTED_TEST_IDENTIFIERS
                        else infer_test_identifier_for_target(test_name)
                    )

                    if test_name not in test_stats:
                        test_stats[test_name] = {
                            "total": 0,
                            "failed": 0,
                            "latest_build_id": build_id,
                            "latest_invocation_id": inv_id,
                            "latest_work_unit_id": wu.get("id", ""),
                            "module_name": wu.get("moduleName") or test_name,
                            "config_name": effective_suite if has_fast_props or config_name == "all" else config_name,
                            "suite": effective_suite,
                            "inv_suite": inv_suite,
                        }

                    test_stats[test_name]["total"] += 1
                    state = str(wu.get("state", "")).lower()
                    status = str(wu.get("status", "")).lower()
                    error_count = wu.get("errorCount", 0) or 0
                    if state in ("failed", "error") or status in ("failed", "error") or error_count > 0:
                        test_stats[test_name]["failed"] += 1
                        test_stats[test_name]["latest_build_id"] = build_id
                        test_stats[test_name]["latest_invocation_id"] = inv_id
                        if wu.get("id"):
                            test_stats[test_name]["latest_work_unit_id"] = wu.get("id", "")

        for test_name, stats in test_stats.items():
            suite_key = stats["suite"]
            suite_runs = (
                suite_run_counts.get(suite_key, 0)
                or suite_run_counts.get(stats.get("inv_suite", ""), 0)
            )
            total = (
                max(suite_runs, stats["total"], stats["failed"])
                if has_fast_props
                else stats["total"]
            )
            failed = stats["failed"]
            flake_rate = (failed / total * 100.0) if total > 0 else 0.0
            if flake_rate >= min_flake_rate or (min_flake_rate == 0.0 and total > 0):
                records.append(
                    FlakyTestRecord(
                        test_identifier=test_name,
                        module_name=stats["module_name"],
                        target=target,
                        config_name=stats["config_name"],
                        total_runs=total,
                        failed_runs=failed,
                        flake_rate_pct=flake_rate,
                        latest_build_id=stats["latest_build_id"],
                        latest_invocation_id=stats["latest_invocation_id"],
                        latest_work_unit_id=stats["latest_work_unit_id"],
                    )
                )

        records.sort(key=lambda r: (r.failed_runs, r.flake_rate_pct, r.total_runs), reverse=True)
    except HTTPError as e:
        sys.stderr.write(f"\n⚠️ HTTP Error {e.code} querying Android Test Hub API: {e.reason}\n")
        if e.code in (401, 403):
            sys.stderr.write(
                "\n=== Android Build / ATH Authentication Scope Notice (macOS) ===\n"
                "The Android Build API endpoint (androidbuildinternal.googleapis.com) requires an internal\n"
                "Google corporate token with scope 'https://www.googleapis.com/auth/androidbuild.internal'.\n\n"
                "On macOS workstations where the internal SSO binary (/google/data/ro/teams/oneplatform/sso) is unavailable,\n"
                "plain 'oauth2l fetch' yields public/cloud-platform credentials that are rejected with HTTP 403.\n\n"
                "To resolve on macOS:\n"
                "1. Generate an internal token on a GLinux workstation:\n"
                "   oauth2l fetch --sso $USER@google.com androidbuild.internal\n"
                "2. Export it locally:\n"
                "   export ANDROID_BUILD_TOKEN=\"<token>\"\n"
                "   # or pass --token <token>\n"
                "=================================================================\n\n"
            )
            raise RuntimeError(
                f"Authentication/Authorization failed for Android Test Hub API (HTTP {e.code}: {e.reason}). "
                "Ensure valid credentials with 'export ANDROID_BUILD_TOKEN=\"<token>\"' or '--token <token>'."
            ) from e
        raise RuntimeError(f"HTTP Error {e.code} querying Android Test Hub API: {e.reason}") from e
    except Exception as e:
        sys.stderr.write(f"\nWarning: Error querying Android Test Hub API: {e}\n")
        raise RuntimeError(f"Error querying Android Test Hub API: {e}") from e

    return records


def query_test_history(
    test_target: str,
    target: str = "emulator_linux_x64_tsan",
    branch: str = "git_emu-main-next",
    days: int = 7,
    mode: str = "all",
    limit: int = 50,
    token: Optional[str] = None,
    progress_callback: Optional[Callable[[int, int, str], None]] = None,
    max_workers: int = 32,
    config_name: Optional[str] = None,
    accounting_group: Optional[str] = None,
) -> Tuple[Dict[str, Any], List[TestHistoryEntry]]:
    """Queries Android Test Hub / AnTS API (or F1 TestActions for Studio targets) for test history."""
    from lib.f1_test_actions import is_studio_query, query_studio_test_history

    if is_studio_query(
        target=target,
        branch=branch,
        test_target=test_target,
    ):
        return query_studio_test_history(
            test_target=test_target,
            target=target,
            branch=branch,
            days=days,
            mode=mode,
            limit=limit,
            accounting_group=accounting_group,
            progress_callback=progress_callback,
        )

    clean_target = sanitize_bazel_target(test_target)
    inferred_test_id = (
        resolve_test_identifiers(config_name)[0]
        if config_name and config_name.strip().lower() not in ("all", "devtools/emulator")
        else infer_test_identifier_for_target(clean_target)
    )
    history_entries: List[TestHistoryEntry] = []
    summary: Dict[str, Any] = {
        "test_target": clean_target,
        "test_identifier": inferred_test_id,
        "target": target,
        "branch": branch,
        "mode": mode,
        "days": days,
        "total_runs": 0,
        "passed_runs": 0,
        "failed_runs": 0,
        "flake_rate_pct": 0.0,
    }

    auth_token = get_android_build_token(user_token=token)

    try:
        all_invocations = fetch_ath_invocations(
            target=target,
            branch=branch,
            days=days,
            mode=mode,
            token=auth_token,
            config_name=inferred_test_id,
        )

        total_invs = len(all_invocations)
        if progress_callback:
            progress_callback(
                0,
                total_invs,
                f"Searching {total_invs} '{inferred_test_id}' invocations for {clean_target}...",
            )

        def fetch_target_workunits(inv: Dict[str, Any]) -> List[TestHistoryEntry]:
            inv_id = inv.get("invocationId", "")
            build_id = inv.get("primaryBuild", {}).get("buildId", "")
            tgt_platform = inv.get("primaryBuild", {}).get("buildTarget", target)
            inv_test_id = (
                inv.get("test", {}).get("name")
                if isinstance(inv.get("test"), dict) and inv.get("test", {}).get("name")
                else inferred_test_id
            )
            creation_ts = int(inv.get("timing", {}).get("creationTimestamp", "0"))
            date_str = (
                datetime.datetime.fromtimestamp(creation_ts / 1000.0).strftime("%Y-%m-%d %H:%M:%S")
                if creation_ts else "N/A"
            )
            run_type = "Presubmit" if str(build_id).startswith("P") else "Postsubmit"
            props = _extract_invocation_props(inv)
            test_uri = props.get("test_uri", "")

            if "_bazel_test_targets_failed" in props:
                tot_targets = int(props.get("_bazel_test_targets_total", "0") or 0)
                fail_targets = int(props.get("_bazel_test_targets_failed", "0") or 0)
                sched = str(inv.get("schedulerState", "")).lower()
                if tot_targets == 0 and fail_targets == 0:
                    return []
                if fail_targets == 0 and sched == "completed":
                    return [
                        TestHistoryEntry(
                            invocation_id=inv_id,
                            build_id=build_id,
                            target=tgt_platform,
                            timestamp=date_str,
                            status="PASSED",
                            run_type=run_type,
                            test_uri=test_uri,
                            work_unit_id="",
                            test_identifier=inv_test_id,
                        )
                    ]

                # Query only error workunits to see if clean_target is the one that failed
                err_units: List[Dict[str, Any]] = []
                err_page_token = None
                err_query_failed = False
                while True:
                    err_url = (
                        f"https://androidbuildinternal.googleapis.com/android/internal/build/v3/workunits"
                        f"?invocationId={inv_id}&state=error&maxResults=100"
                    )
                    if err_page_token:
                        err_url += f"&pageToken={err_page_token}"
                    try:
                        wu_data = execute_http_get(err_url, user_token=auth_token)
                        page_units = wu_data.get("workUnits", [])
                        if not page_units:
                            break
                        err_units.extend(page_units)
                        err_page_token = wu_data.get("nextPageToken")
                        if not err_page_token:
                            break
                    except HTTPError as exc:
                        if exc.code in (401, 403):
                            raise
                        err_query_failed = True
                        logger.warning(
                            "Error-workunit pagination failed for invocation %s: %s",
                            inv_id,
                            exc,
                        )
                        break
                    except Exception as exc:
                        err_query_failed = True
                        logger.warning(
                            "Error-workunit pagination failed for invocation %s: %s",
                            inv_id,
                            exc,
                        )
                        break

                for w in err_units:
                    if w.get("type") and w.get("type") != "BAZEL_TARGET":
                        continue
                    if sanitize_bazel_target(w.get("name") or "") == clean_target:
                        return [
                            TestHistoryEntry(
                                invocation_id=inv_id,
                                build_id=build_id,
                                target=tgt_platform,
                                timestamp=date_str,
                                status="FAILED",
                                run_type=run_type,
                                test_uri=test_uri,
                                work_unit_id=w.get("id") or "",
                                test_identifier=inv_test_id,
                            )
                        ]
                if err_query_failed:
                    return []
                if tot_targets > 0:
                    return [
                        TestHistoryEntry(
                            invocation_id=inv_id,
                            build_id=build_id,
                            target=tgt_platform,
                            timestamp=date_str,
                            status="PASSED",
                            run_type=run_type,
                            test_uri=test_uri,
                            work_unit_id="",
                            test_identifier=inv_test_id,
                        )
                    ]
                return []

            all_wus: List[Dict[str, Any]] = []
            page_token = None
            while True:
                wu_url = f"https://androidbuildinternal.googleapis.com/android/internal/build/v3/workunits?invocationId={inv_id}&maxResults=100"
                if page_token:
                    wu_url += f"&pageToken={page_token}"
                try:
                    wu_data = execute_http_get(wu_url, user_token=auth_token)
                    page_units = wu_data.get("workUnits", [])
                    if not page_units:
                        break
                    all_wus.extend(page_units)
                    page_token = wu_data.get("nextPageToken")
                    if not page_token:
                        break
                except HTTPError as exc:
                    if exc.code in (401, 403):
                        raise
                    logger.warning(
                        "Workunit pagination failed for invocation %s: %s",
                        inv_id,
                        exc,
                    )
                    break
                except Exception as exc:
                    logger.warning(
                        "Workunit pagination failed for invocation %s: %s",
                        inv_id,
                        exc,
                    )
                    break

            matched_entries: List[TestHistoryEntry] = []
            for w in all_wus:
                if w.get("type") and w.get("type") != "BAZEL_TARGET":
                    continue
                w_name = w.get("name") or ""
                if sanitize_bazel_target(w_name) == clean_target:
                    st = str(w.get("state", "")).lower()
                    status_val = str(w.get("status", "")).lower()
                    err = w.get("errorCount", 0)
                    status_str = "FAILED" if (st in ("failed", "error") or status_val in ("failed", "error") or err > 0) else "PASSED"
                    matched_entries.append(
                        TestHistoryEntry(
                            invocation_id=inv_id,
                            build_id=build_id,
                            target=tgt_platform,
                            timestamp=date_str,
                            status=status_str,
                            run_type=run_type,
                            test_uri=test_uri,
                            work_unit_id=w.get("id", ""),
                            test_identifier=inv_test_id,
                        )
                    )
            return matched_entries

        completed_count = 0
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_to_inv = {executor.submit(fetch_target_workunits, inv): inv for inv in all_invocations}
            for future in as_completed(future_to_inv):
                completed_count += 1
                entries = future.result()
                history_entries.extend(entries)
                if progress_callback:
                    progress_callback(
                        completed_count,
                        total_invs,
                        f"Processed invocation {completed_count}/{total_invs} ({len(history_entries)} runs found)",
                    )

        history_entries.sort(key=lambda e: e.timestamp, reverse=True)

        total_runs = len(history_entries)
        failed_runs = sum(1 for e in history_entries if e.status == "FAILED")
        passed_runs = total_runs - failed_runs
        flake_rate = (failed_runs / total_runs * 100.0) if total_runs > 0 else 0.0

        summary["total_runs"] = total_runs
        summary["passed_runs"] = passed_runs
        summary["failed_runs"] = failed_runs
        summary["flake_rate_pct"] = flake_rate
        summary["displayed_runs"] = min(total_runs, limit) if limit > 0 else total_runs

        if limit > 0:
            history_entries = history_entries[:limit]
    except HTTPError as e:
        sys.stderr.write(f"\n⚠️ HTTP Error {e.code} querying test history: {e.reason}\n")
        if e.code in (401, 403):
            raise RuntimeError(
                f"Authentication/Authorization failed for Android Test Hub API (HTTP {e.code}: {e.reason})."
            ) from e
    except Exception as e:
        sys.stderr.write(f"\nWarning: Error querying test history: {e}\n")

    return summary, history_entries

