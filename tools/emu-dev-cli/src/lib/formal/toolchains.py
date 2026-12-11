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
"""`ToolchainResolver`: hermetic Java, TLA+ TLC, Lean 4, and Z3 resolver."""

from __future__ import annotations

from collections.abc import Callable, Mapping, MutableMapping, Sequence
import os
from pathlib import Path
import platform
import shutil
import ssl

from clients.oauth import OAuthTokenManager
from core.actor_policy import CredentialProbeRoots
from core.process import ProcessRunner, SubprocessRunner
from lib.formal.toolchain_archive import (inspect_jar_classfile_versions,
                                          safe_extract_zip)
from lib.formal.toolchain_cache import (CacheFetchConfig, fetch_and_cache_lean,
                                        fetch_and_cache_tla2tools)
from lib.formal.toolchain_gcs import GcsFetcher, create_gcs_token_manager
from lib.formal.toolchain_java import (assert_java_jar_compatible,
                                       iter_jdk_candidates, resolve_java,
                                       validate_tla2tools_jar)
from lib.formal.toolchain_lock import (advisory_file_lock, complete_marker_path,
                                       resolve_cache_dir, resolve_override_path,
                                       validate_path_arg)
from lib.formal.toolchain_models import (
    ArtifactSpec, GcsAttemptRecord, GcsDownloadPolicy, HostPlatform,
    JavaResolution, LeanResolution, TlaToolsResolution, ToolchainManifest,
    ToolchainReport, Z3Resolution, ZipSafetyLimits, default_toolchain_manifest)
from lib.formal.toolchain_parsing import (normalize_host_platform,
                                          platform_for_tag)
from lib.formal.toolchain_tools import (default_z3_fallback_hint,
                                        default_z3_lib_dirs, probe_z3,
                                        validate_lean_installation)
from lib.formal.toolchain_types import (
    COMPLETE_MARKER_PREFIX, DEFAULT_DOWNLOAD_TIMEOUT_SEC, DEFAULT_GCS_BUCKET,
    DEFAULT_GCS_HOST, DEFAULT_JAVA_VERSION_TIMEOUT_SEC,
    DEFAULT_LEAN_SHA256_BY_PLATFORM, DEFAULT_LEAN_VERSION,
    DEFAULT_LOCK_TIMEOUT_SEC, DEFAULT_MIN_JAVA_MAJOR,
    DEFAULT_TLA2TOOLS_MAX_CLASSFILE, DEFAULT_TLA2TOOLS_OBJECT,
    DEFAULT_TLA2TOOLS_SHA256, DEFAULT_TLA2TOOLS_VERSION,
    DEFAULT_TOOL_VERSION_TIMEOUT_SEC, ENV_CACHE_DIR_OVERRIDE, ENV_JAVA_OVERRIDE,
    ENV_LEAN_OVERRIDE, ENV_TLA2TOOLS_OVERRIDE, ENV_Z3_LIB_OVERRIDE,
    ENV_Z3_OVERRIDE, GCS_OAUTH_ENV_VAR, GCS_READONLY_SCOPE, GLINUX_JAVA_BIN,
    LEAN_PLATFORMS, PREBUILT_JDK_SERIES, ResolutionSource, TLC_CLASS_ENTRY,
    ToolchainAuthError, ToolchainError, ToolchainIntegrityError, validate_bool,
    validate_non_negative_float, validate_platform_tag, validate_positive_float)

__all__ = (
    "ArtifactSpec",
    "COMPLETE_MARKER_PREFIX",
    "DEFAULT_DOWNLOAD_TIMEOUT_SEC",
    "DEFAULT_GCS_BUCKET",
    "DEFAULT_GCS_HOST",
    "DEFAULT_JAVA_VERSION_TIMEOUT_SEC",
    "DEFAULT_LEAN_SHA256_BY_PLATFORM",
    "DEFAULT_LEAN_VERSION",
    "DEFAULT_LOCK_TIMEOUT_SEC",
    "DEFAULT_MIN_JAVA_MAJOR",
    "DEFAULT_TLA2TOOLS_MAX_CLASSFILE",
    "DEFAULT_TLA2TOOLS_OBJECT",
    "DEFAULT_TLA2TOOLS_SHA256",
    "DEFAULT_TLA2TOOLS_VERSION",
    "DEFAULT_TOOL_VERSION_TIMEOUT_SEC",
    "ENV_CACHE_DIR_OVERRIDE",
    "ENV_JAVA_OVERRIDE",
    "ENV_LEAN_OVERRIDE",
    "ENV_TLA2TOOLS_OVERRIDE",
    "ENV_Z3_LIB_OVERRIDE",
    "ENV_Z3_OVERRIDE",
    "GCS_OAUTH_ENV_VAR",
    "GCS_READONLY_SCOPE",
    "GLINUX_JAVA_BIN",
    "GcsAttemptRecord",
    "GcsDownloadPolicy",
    "GcsFetcher",
    "HostPlatform",
    "JavaResolution",
    "LEAN_PLATFORMS",
    "LeanResolution",
    "PREBUILT_JDK_SERIES",
    "ResolutionSource",
    "TLC_CLASS_ENTRY",
    "TlaToolsResolution",
    "ToolchainAuthError",
    "ToolchainError",
    "ToolchainIntegrityError",
    "ToolchainManifest",
    "ToolchainReport",
    "ToolchainResolver",
    "Z3Resolution",
    "ZipSafetyLimits",
    "advisory_file_lock",
    "assert_java_jar_compatible",
    "complete_marker_path",
    "create_gcs_token_manager",
    "default_toolchain_manifest",
    "default_z3_fallback_hint",
    "default_z3_lib_dirs",
    "inspect_jar_classfile_versions",
    "iter_jdk_candidates",
    "normalize_host_platform",
    "probe_z3",
    "resolve_cache_dir",
    "resolve_java",
    "safe_extract_zip",
)


class ToolchainResolver:
    """Resolves, caches, verifies, and fetches formal toolchains."""

    def __init__(
        self,
        *,
        cache_dir: str | os.PathLike[str] | None = None,
        workspace_roots: Sequence[str | os.PathLike[str]] = (),
        manifest: ToolchainManifest | None = None,
        runner: ProcessRunner | None = None,
        fetcher: GcsFetcher | None = None,
        token_manager: OAuthTokenManager | None = None,
        probe_roots: CredentialProbeRoots | None = None,
        quota_project: str | None = None,
        urlopen: Callable[..., object] | None = None,
        ssl_context_factory: Callable[[], ssl.SSLContext] | None = None,
        env: MutableMapping[str, str] | None = None,
        which_fn: Callable[[str], str | None] | None = None,
        platform_info: HostPlatform | None = None,
        glinux_java_bin: str | os.PathLike[str] | None = None,
        z3_lib_dirs: Sequence[str | os.PathLike[str]] | None = None,
        allow_download: bool = True,
        download_policy: GcsDownloadPolicy | None = None,
        gcs_host: str = DEFAULT_GCS_HOST,
        zip_limits: ZipSafetyLimits | None = None,
        lock_timeout_sec: float = DEFAULT_LOCK_TIMEOUT_SEC,
        java_version_timeout_sec: float = DEFAULT_JAVA_VERSION_TIMEOUT_SEC,
        tool_version_timeout_sec: float = DEFAULT_TOOL_VERSION_TIMEOUT_SEC,
        user_token: str | None = None,
    ) -> None:
        validate_bool(allow_download, "allow_download")
        self._env_override = env
        eff_env: Mapping[str, str] = os.environ if env is None else env
        self._platform = (platform_info if platform_info is not None else
                          normalize_host_platform(platform.system(),
                                                  platform.machine()))
        self._cache_dir = resolve_cache_dir(cache_dir, eff_env, self._platform)
        self._workspace_roots = tuple(
            validate_path_arg(r, "workspace_root") for r in workspace_roots)
        self._manifest = (default_toolchain_manifest()
                          if manifest is None else manifest)
        self._runner: ProcessRunner = (SubprocessRunner()
                                       if runner is None else runner)
        self._which_fn = shutil.which if which_fn is None else which_fn
        self._glinux_java_bin = glinux_java_bin
        self._z3_lib_dirs = (None if z3_lib_dirs is None else tuple(
            validate_path_arg(p, "z3_lib_dir") for p in z3_lib_dirs))
        self._allow_download = allow_download
        self._zip_limits = (ZipSafetyLimits()
                            if zip_limits is None else zip_limits)
        self._lock_timeout_sec = validate_non_negative_float(
            lock_timeout_sec, "lock_timeout_sec")
        self._java_version_timeout_sec = validate_positive_float(
            java_version_timeout_sec, "java_version_timeout_sec")
        self._tool_version_timeout_sec = validate_positive_float(
            tool_version_timeout_sec, "tool_version_timeout_sec")
        self._user_token = user_token
        self._fetcher = (fetcher if fetcher is not None else GcsFetcher(
            token_manager=token_manager,
            runner=self._runner,
            probe_roots=probe_roots,
            env=env,
            quota_project=quota_project,
            urlopen=urlopen,
            ssl_context_factory=ssl_context_factory,
            policy=download_policy,
            gcs_host=gcs_host))

    @property
    def cache_dir(self) -> Path:
        """Returns the resolved NVMe cache directory root."""
        return self._cache_dir

    @property
    def platform_info(self) -> HostPlatform:
        """Returns the normalized `HostPlatform`."""
        return self._platform

    @property
    def manifest(self) -> ToolchainManifest:
        """Returns the active `ToolchainManifest`."""
        return self._manifest

    @property
    def token_manager(self) -> OAuthTokenManager:
        """Returns the scoped GCS `OAuthTokenManager`."""
        return self._fetcher.token_manager

    @property
    def last_gcs_attempts(self) -> tuple[GcsAttemptRecord, ...]:
        """Returns token-free audit entries from the last GCS download."""
        return self._fetcher.last_attempts

    def _active_env(self) -> Mapping[str, str]:
        return os.environ if self._env_override is None else self._env_override

    def _fetch_config(self, allow_download: bool,
                      force_refresh: bool) -> CacheFetchConfig:
        return CacheFetchConfig(
            fetcher=self._fetcher,
            limits=self._zip_limits,
            lock_timeout_sec=self._lock_timeout_sec,
            allow_download=allow_download,
            force_refresh=force_refresh,
            user_token=self._user_token,
            probe_timeout_sec=self._tool_version_timeout_sec)

    def resolve_java(
        self,
        explicit_java_bin: str | os.PathLike[str] | None = None,
        *,
        min_major: int = DEFAULT_MIN_JAVA_MAJOR,
        required_classfile_major: int | None = None,
    ) -> JavaResolution:
        """Resolves a modern `java` (`jbr25` -> `jbr-next` -> `jdk17`)."""
        return resolve_java(workspace_roots=self._workspace_roots,
                            platform_info=self._platform,
                            runner=self._runner,
                            env=self._active_env(),
                            explicit_java_bin=explicit_java_bin,
                            glinux_java_bin=self._glinux_java_bin,
                            which_fn=self._which_fn,
                            min_major=min_major,
                            required_classfile_major=required_classfile_major,
                            timeout_sec=self._java_version_timeout_sec)

    def resolve_tla2tools(
        self,
        explicit_jar: str | os.PathLike[str] | None = None,
        *,
        java: JavaResolution | None = None,
        allow_download: bool | None = None,
        force_refresh: bool = False,
    ) -> TlaToolsResolution:
        """Resolves and classfile-validates `tla2tools.jar`."""
        validate_bool(force_refresh, "force_refresh")
        can_dl = (self._allow_download if allow_download is None else
                  validate_bool(allow_download, "allow_download"))
        spec = self._manifest.tla2tools
        override = resolve_override_path(explicit_jar, self._active_env(),
                                         ENV_TLA2TOOLS_OVERRIDE,
                                         "tla2tools_jar")
        if override is not None:
            path, src, _ = override
            return validate_tla2tools_jar(
                path,
                version=spec.version,
                source=src,
                java=java,
                max_bytes=spec.max_bytes,
                max_entries=self._zip_limits.max_entries)
        return fetch_and_cache_tla2tools(
            self._cache_dir / "tlaplus", spec, java,
            self._fetch_config(can_dl, force_refresh))

    def resolve_tlc_pair(
        self,
        explicit_java_bin: str | os.PathLike[str] | None = None,
        explicit_jar: str | os.PathLike[str] | None = None,
        *,
        allow_download: bool | None = None,
        force_refresh: bool = False,
    ) -> tuple[JavaResolution, TlaToolsResolution]:
        """Resolves a bytecode-compatible `(java, tla2tools.jar)` pair."""
        env = self._active_env()
        has_jar_override = (explicit_jar is not None or bool(
            str(env.get(ENV_TLA2TOOLS_OVERRIDE) or "").strip()))
        has_java_override = (explicit_java_bin is not None or bool(
            str(env.get(ENV_JAVA_OVERRIDE) or "").strip()))
        if has_jar_override and not has_java_override:
            pre_jar = self.resolve_tla2tools(explicit_jar=explicit_jar,
                                             allow_download=allow_download,
                                             force_refresh=force_refresh)
            java = self.resolve_java(
                required_classfile_major=pre_jar.max_classfile_major)
            jar = self.resolve_tla2tools(explicit_jar=explicit_jar,
                                         java=java,
                                         allow_download=allow_download,
                                         force_refresh=force_refresh)
            return java, jar
        java = self.resolve_java(explicit_java_bin=explicit_java_bin)
        jar = self.resolve_tla2tools(explicit_jar=explicit_jar,
                                     java=java,
                                     allow_download=allow_download,
                                     force_refresh=force_refresh)
        return java, jar

    def resolve_lean(
        self,
        explicit_lean_bin: str | os.PathLike[str] | None = None,
        *,
        platform_tag: str | None = None,
        allow_download: bool | None = None,
        force_refresh: bool = False,
        require_cadical: bool = True,
        probe_version: bool = False,
    ) -> LeanResolution:
        """Resolves NVMe-cached Lean 4 keeping sibling `{bin,lib}` + cadical."""
        validate_bool(force_refresh, "force_refresh")
        validate_bool(require_cadical, "require_cadical")
        validate_bool(probe_version, "probe_version")
        can_dl = (self._allow_download if allow_download is None else
                  validate_bool(allow_download, "allow_download"))
        tag = (self._platform.lean_tag
               if platform_tag is None else validate_platform_tag(platform_tag))
        target_plat = platform_for_tag(tag, self._platform)
        spec = self._manifest.lean_archives.get(tag)
        ver = DEFAULT_LEAN_VERSION if spec is None else spec.version
        override = resolve_override_path(explicit_lean_bin, self._active_env(),
                                         ENV_LEAN_OVERRIDE, "lean_bin")
        if override is not None:
            path, src, _ = override
            return validate_lean_installation(
                path,
                platform_info=target_plat,
                platform_tag=tag,
                source=src,
                version=ver,
                require_cadical=require_cadical,
                runner=self._runner,
                probe_version=probe_version,
                timeout_sec=self._tool_version_timeout_sec)
        if spec is None:
            raise ToolchainError(
                f"No Lean archive configured for platform tag {tag!r}.",
                remediation=f"Use a configured tag or set {ENV_LEAN_OVERRIDE}.")
        return fetch_and_cache_lean(self._cache_dir / "lean4",
                                    spec,
                                    target_plat,
                                    tag,
                                    self._fetch_config(can_dl, force_refresh),
                                    require_cadical=require_cadical,
                                    runner=self._runner,
                                    probe_version=probe_version)

    def resolve_z3(
        self,
        explicit_z3_bin: str | os.PathLike[str] | None = None,
        explicit_libz3: str | os.PathLike[str] | None = None,
        *,
        required: bool = False,
        probe_version: bool = True,
    ) -> Z3Resolution:
        """Probes `z3` binary / `libz3` library with Lean fallback hints."""
        validate_bool(required, "required")
        validate_bool(probe_version, "probe_version")
        return probe_z3(platform_info=self._platform,
                        runner=self._runner,
                        env=self._active_env(),
                        explicit_z3_bin=explicit_z3_bin,
                        explicit_libz3=explicit_libz3,
                        lib_search_dirs=self._z3_lib_dirs,
                        which_fn=self._which_fn,
                        probe_version=probe_version,
                        required=required,
                        timeout_sec=self._tool_version_timeout_sec)

    def doctor(
        self,
        *,
        allow_download: bool = False,
        probe_versions: bool = True,
    ) -> ToolchainReport:
        """Produces a non-throwing diagnostic snapshot of all 4 toolchains."""
        validate_bool(allow_download, "allow_download")
        validate_bool(probe_versions, "probe_versions")
        warnings: list[str] = []
        java_res: JavaResolution | None = None
        tla_res: TlaToolsResolution | None = None
        lean_res: LeanResolution | None = None
        try:
            java_res = self.resolve_java()
        except ToolchainError as exc:
            warnings.append(f"java: {exc.message}")
        try:
            tla_res = self.resolve_tla2tools(java=java_res,
                                             allow_download=allow_download)
        except ToolchainError as exc:
            warnings.append(f"tla2tools: {exc.message}")
        try:
            lean_res = self.resolve_lean(allow_download=allow_download,
                                         probe_version=probe_versions)
        except ToolchainError as exc:
            warnings.append(f"lean: {exc.message}")
        try:
            z3_res = self.resolve_z3(required=False,
                                     probe_version=probe_versions)
            if not z3_res.available and z3_res.fallback_hint:
                warnings.append(f"z3: {z3_res.fallback_hint}")
        except ToolchainError as exc:
            warnings.append(f"z3: {exc.message}")
            z3_res = Z3Resolution(available=False,
                                  z3_bin=None,
                                  libz3_path=None,
                                  version=None,
                                  source=ResolutionSource.UNAVAILABLE,
                                  fallback_hint=default_z3_fallback_hint(
                                      self._platform))
        return ToolchainReport(platform_tag=self._platform.lean_tag,
                               cache_dir=str(self._cache_dir),
                               java=java_res,
                               tla2tools=tla_res,
                               lean=lean_res,
                               z3=z3_res,
                               warnings=tuple(warnings))
