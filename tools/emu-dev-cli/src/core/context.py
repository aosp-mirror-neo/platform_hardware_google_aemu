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

"""Dependency injection container, AppConfig, and ExecutionContext for emu-dev-cli."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
import os
from pathlib import Path
import threading
from typing import Any, TYPE_CHECKING, TypeVar

from core.actor_policy import (
    ActorKind as ActorKind,
    ActorPolicy as ActorPolicy,
    CredentialProbeRoots as CredentialProbeRoots,
    HostUidClassification as HostUidClassification,
    PrePushHook as PrePushHook,
    PrincipalResolution as PrincipalResolution,
    StateGateMode as StateGateMode,
    resolve_actor_policy as resolve_actor_policy,
)
from core.context_config import (
    BAZEL_REPO_DIRS as BAZEL_REPO_DIRS,
    CONFIG_ERROR_CODE_CORRUPT as CONFIG_ERROR_CODE_CORRUPT,
    DEFAULT_BRANCH_MAIN_NEXT as DEFAULT_BRANCH_MAIN_NEXT,
    DEFAULT_CODESEARCH_URLS as DEFAULT_CODESEARCH_URLS,
    ENV_CONFIG_PATH as ENV_CONFIG_PATH,
    HOST_LINUX_X64 as HOST_LINUX_X64,
    HOST_MAC_ARM64 as HOST_MAC_ARM64,
    HOST_MAC_X64 as HOST_MAC_X64,
    HOST_WINDOWS_X64 as HOST_WINDOWS_X64,
    detect_host_platform as detect_host_platform,
    empty_user_config_dict as empty_user_config_dict,
    load_user_config_dict as load_user_config_dict,
    normalize_user_config_dict as normalize_user_config_dict,
    resolve_user_config_path as resolve_user_config_path,
)
from core.errors import ExecutionError, UsageError
from core.events import EventBus
from core.git import FakeGitService, GitService, ProdGitService
from core.process import FakeProcessRunner, ProcessRunner, SubprocessRunner

if TYPE_CHECKING:
    from clients.agent_runtime_service import AgentRuntimeService, FakeAgentRuntimeService
    from clients.artifact_service import ArtifactService, FakeArtifactService
    from clients.buganizer_service import BuganizerService, FakeBuganizerService
    from clients.chat_service import ChatNotificationService, FakeChatNotificationService
    from clients.f1_sql_client import FakeF1SqlClient, F1SqlClient

SERVICE_ACTOR_POLICY = "actor_policy"
SERVICE_EVENT_BUS = "event_bus"
SERVICE_PROCESS_RUNNER = "process_runner"
SERVICE_ARTIFACT = "artifact_service"
SERVICE_F1_SQL = "f1_sql_client"
SERVICE_BUGANIZER = "buganizer_service"
SERVICE_AGENT_RUNTIME = "agent_runtime_service"
SERVICE_CHAT = "chat_service"
SERVICE_GIT = "git_service"

_ServiceT = TypeVar("_ServiceT")


@dataclass(frozen=True)
class AppConfig:
    """Immutable application configuration and workspace directory mappings."""

    config_file: Path
    cache_dir: Path
    release_dir: Path
    host_platform: str = field(default_factory=detect_host_platform)
    source_directories: Mapping[str, str] = field(default_factory=dict)
    codesearch_urls: Mapping[str, str] = field(
        default_factory=lambda: dict(DEFAULT_CODESEARCH_URLS)
    )
    json_mode: bool = False
    verbose: bool = False
    log_file: Path | None = None
    enforce_formal_state_gate: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "config_file", Path(os.fspath(self.config_file)))
        object.__setattr__(self, "cache_dir", Path(os.fspath(self.cache_dir)))
        object.__setattr__(self, "release_dir", Path(os.fspath(self.release_dir)))
        object.__setattr__(
            self,
            "source_directories",
            {
                str(k): ("" if v is None else str(v))
                for k, v in (self.source_directories or {}).items()
            },
        )
        merged_cs = dict(DEFAULT_CODESEARCH_URLS)
        for k, v in (self.codesearch_urls or {}).items():
            if v:
                merged_cs[str(k)] = str(v)
        object.__setattr__(self, "codesearch_urls", merged_cs)
        if self.log_file is not None:
            object.__setattr__(self, "log_file", Path(os.fspath(self.log_file)))

    @classmethod
    def from_environment(
        cls,
        *,
        config_file: str | os.PathLike[str] | None = None,
        cache_dir: str | os.PathLike[str] | None = None,
        release_dir: str | os.PathLike[str] | None = None,
        home_dir: str | os.PathLike[str] | None = None,
        json_mode: bool = False,
        verbose: bool = False,
        log_file: str | os.PathLike[str] | None = None,
        enforce_formal_state_gate: bool = False,
    ) -> AppConfig:
        """Loads AppConfig from standard user paths and config JSON."""
        home = Path(os.path.expanduser(os.fspath(home_dir))) if home_dir is not None else Path.home()
        resolved_config = resolve_user_config_path(config_file, home_dir=home_dir)
        resolved_cache = Path(os.fspath(cache_dir)) if cache_dir is not None else home / ".cache" / "emu-dev-cli"
        resolved_release = Path(os.fspath(release_dir)) if release_dir is not None else home / ".android" / "emu-dev-cli"
        raw_cfg = load_user_config_dict(resolved_config, strict=False)
        raw_dirs = raw_cfg.get("source_directories")
        raw_urls = raw_cfg.get("codesearch_urls")
        return cls(
            config_file=resolved_config,
            cache_dir=resolved_cache,
            release_dir=resolved_release,
            host_platform=detect_host_platform(),
            source_directories=raw_dirs if isinstance(raw_dirs, Mapping) else {},
            codesearch_urls=raw_urls if isinstance(raw_urls, Mapping) else {},
            json_mode=json_mode,
            verbose=verbose,
            log_file=Path(os.fspath(log_file)) if log_file is not None else None,
            enforce_formal_state_gate=bool(enforce_formal_state_gate),
        )

    @classmethod
    def for_testing(
        cls,
        root_dir: str | os.PathLike[str],
        *,
        source_directories: Mapping[str, str] | None = None,
        host_platform: str = HOST_LINUX_X64,
        json_mode: bool = False,
        verbose: bool = False,
        enforce_formal_state_gate: bool = False,
    ) -> AppConfig:
        """Creates a hermetic AppConfig rooted inside `root_dir` for unit tests."""
        base = Path(os.fspath(root_dir))
        return cls(
            config_file=base / "config" / "emu-dev-cli.json",
            cache_dir=base / "cache",
            release_dir=base / "release",
            host_platform=host_platform,
            source_directories=dict(source_directories or {}),
            json_mode=json_mode,
            verbose=verbose,
            enforce_formal_state_gate=bool(enforce_formal_state_gate),
        )

    def get_source_directory(self, branch_name: str) -> str | None:
        """Returns the configured local source directory for `branch_name`, if any."""
        value = self.source_directories.get(branch_name)
        return value if value else None

    def get_codesearch_url_prefix(
        self, branch_name: str = DEFAULT_BRANCH_MAIN_NEXT
    ) -> str:
        """Returns the Code Search URL prefix for `branch_name`."""
        return self.codesearch_urls.get(
            branch_name, DEFAULT_CODESEARCH_URLS[DEFAULT_BRANCH_MAIN_NEXT]
        )


ServiceBuilder = Callable[["ServiceContainer"], Any]


class ServiceContainer:
    """Thread-safe dependency injection container supporting lazy singletons."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._instances: dict[str, Any] = {}
        self._factories: dict[str, ServiceBuilder] = {}
        self._resolving: set[str] = set()

    def register_instance(self, name: str, instance: Any) -> None:
        """Registers an eager singleton instance under `name`."""
        if not name or not name.strip():
            raise UsageError(
                "Service name cannot be empty when registering an instance.",
                remediation="Provide a non-empty identifier such as 'process_runner'.",
            )
        with self._lock:
            self._instances[name] = instance
            self._factories.pop(name, None)

    def register_factory(self, name: str, factory: ServiceBuilder) -> None:
        """Registers a lazy factory callable invoked on first `resolve(name)`."""
        if not name or not name.strip():
            raise UsageError(
                "Service name cannot be empty when registering a factory.",
                remediation="Provide a non-empty identifier such as 'artifact_service'.",
            )
        if not callable(factory):
            raise UsageError(
                f"Service factory for '{name}' must be callable.",
                remediation="Pass a callable taking a single ServiceContainer argument.",
            )
        with self._lock:
            self._factories[name] = factory
            self._instances.pop(name, None)

    def has(self, name: str) -> bool:
        """Returns True if `name` is registered as an instance or factory."""
        with self._lock:
            return name in self._instances or name in self._factories

    def registered_names(self) -> tuple[str, ...]:
        """Returns a sorted tuple of all registered service identifiers."""
        with self._lock:
            return tuple(sorted(set(self._instances) | set(self._factories)))

    def resolve(self, name: str) -> Any:
        """Resolves and caches the service registered under `name`."""
        with self._lock:
            if name in self._instances:
                return self._instances[name]
            if name in self._resolving:
                raise ExecutionError(
                    f"Circular service dependency detected while resolving '{name}'.",
                    remediation="Break the dependency cycle between registered service factories.",
                )
            factory = self._factories.get(name)
            if factory is None:
                available = ", ".join(self.registered_names()) or "<none>"
                raise ExecutionError(
                    f"Service '{name}' is not registered in ServiceContainer (available: {available}).",
                    remediation=f"Register '{name}' via register_instance() or register_factory() before resolving.",
                )
            self._resolving.add(name)
            try:
                instance = factory(self)
            finally:
                self._resolving.discard(name)
            self._instances[name] = instance
            return instance

    def get(self, name: str, default: Any = None) -> Any:
        """Resolves the service registered under `name`, or returns `default` if absent."""
        if default is not None and not self.has(name):
            return default
        return self.resolve(name)

    def clone_with_instance(self, name: str, instance: Any) -> ServiceContainer:
        """Returns a shallow copy with `name` overridden to `instance`."""
        cloned = ServiceContainer()
        with self._lock:
            cloned._instances = dict(self._instances)
            cloned._factories = dict(self._factories)
        cloned.register_instance(name, instance)
        return cloned


def _apply_config_gate_policy(
    policy: ActorPolicy, config: AppConfig
) -> ActorPolicy:
    """Applies `AppConfig.enforce_formal_state_gate` monotonically."""
    if not config.enforce_formal_state_gate:
        return policy
    return policy.with_overrides(
        enforce_formal_state_gate=True,
        reason="AppConfig enforce_formal_state_gate",
    )


class ServiceFactory(ABC):
    """Abstract factory for populating a ServiceContainer."""

    @abstractmethod
    def create_container(self, config: AppConfig) -> ServiceContainer:
        """Creates and populates a ServiceContainer for `config`."""


def _build_prod_artifact_service(
    container: ServiceContainer,
) -> ArtifactService:
    from clients.artifact_service import ProdArtifactService

    return ProdArtifactService(
        container.resolve(SERVICE_PROCESS_RUNNER),
        event_bus=container.resolve(SERVICE_EVENT_BUS),
    )


def _build_prod_f1_sql_client(
    container: ServiceContainer, config: AppConfig
) -> F1SqlClient:
    from clients.f1_sql_client import ProdF1SqlClient

    return ProdF1SqlClient(
        container.resolve(SERVICE_PROCESS_RUNNER),
        scratch_dir=config.cache_dir / "f1_sql",
    )


def _build_prod_buganizer_service(
    container: ServiceContainer, config: AppConfig
) -> BuganizerService:
    from clients.buganizer_service import ProdBuganizerService

    return ProdBuganizerService(
        container.resolve(SERVICE_PROCESS_RUNNER),
        cache_file=config.cache_dir / "buganizer_cache.json",
    )


def _build_prod_agent_runtime_service(
    container: ServiceContainer,
) -> AgentRuntimeService:
    from clients.agent_runtime_service import ProdAgentRuntimeService

    return ProdAgentRuntimeService(container.resolve(SERVICE_PROCESS_RUNNER))


def _build_prod_chat_service(
    container: ServiceContainer, actor_policy: ActorPolicy | None = None
) -> ChatNotificationService:
    from clients.chat_service import ProdChatNotificationService

    return ProdChatNotificationService(
        container.resolve(SERVICE_PROCESS_RUNNER),
        actor_policy=actor_policy,
    )


class ProdServiceFactory(ServiceFactory):
    """Production ServiceFactory wiring real SubprocessRunner, EventBus, and client services."""

    def __init__(
        self,
        *,
        extra_factories: Mapping[str, ServiceBuilder] | None = None,
        record_events: bool = False,
        actor_policy: ActorPolicy | None = None,
        pre_push_hook: PrePushHook | None = None,
    ) -> None:
        self._extra_factories = dict(extra_factories or {})
        self._record_events = record_events
        self._actor_policy = actor_policy
        self._pre_push_hook = pre_push_hook

    @property
    def actor_policy(self) -> ActorPolicy | None:
        """Returns the bound `ActorPolicy`, or `None` to resolve from host."""
        return self._actor_policy

    @property
    def pre_push_hook(self) -> PrePushHook | None:
        """Returns the configured `PrePushHook`, if any."""
        return self._pre_push_hook

    def with_actor_policy(self, next_policy: ActorPolicy) -> ProdServiceFactory:
        """Returns a copy of this factory bound to `next_policy`."""
        return ProdServiceFactory(
            extra_factories=dict(self._extra_factories),
            record_events=self._record_events,
            actor_policy=next_policy,
            pre_push_hook=self._pre_push_hook,
        )

    def create_container(self, config: AppConfig) -> ServiceContainer:
        raw_policy = self._actor_policy if self._actor_policy is not None else resolve_actor_policy()
        policy = _apply_config_gate_policy(raw_policy, config)
        container = ServiceContainer()
        container.register_instance(SERVICE_ACTOR_POLICY, policy)
        container.register_factory(SERVICE_EVENT_BUS, lambda _c: EventBus(record_history=self._record_events))
        container.register_factory(SERVICE_PROCESS_RUNNER, lambda c: SubprocessRunner(event_bus=c.resolve(SERVICE_EVENT_BUS)))
        container.register_factory(SERVICE_ARTIFACT, _build_prod_artifact_service)
        container.register_factory(SERVICE_F1_SQL, lambda c: _build_prod_f1_sql_client(c, config))
        container.register_factory(SERVICE_BUGANIZER, lambda c: _build_prod_buganizer_service(c, config))
        container.register_factory(SERVICE_AGENT_RUNTIME, _build_prod_agent_runtime_service)
        container.register_factory(SERVICE_CHAT, lambda c, p=policy: _build_prod_chat_service(c, p))
        container.register_factory(SERVICE_GIT, lambda c, p=policy, h=self._pre_push_hook: ProdGitService(c.resolve(SERVICE_PROCESS_RUNNER), actor_policy=p, pre_push_hook=h))
        for name, factory in self._extra_factories.items():
            container.register_factory(name, factory)
        return container


class FakeServiceFactory(ServiceFactory):
    """Hermetic ServiceFactory wiring FakeProcessRunner, history EventBus, and fake clients."""

    def __init__(
        self,
        *,
        process_runner: FakeProcessRunner | None = None,
        event_bus: EventBus | None = None,
        artifact_service: FakeArtifactService | None = None,
        f1_sql_client: FakeF1SqlClient | None = None,
        buganizer_service: FakeBuganizerService | None = None,
        agent_runtime_service: FakeAgentRuntimeService | None = None,
        chat_service: FakeChatNotificationService | None = None,
        git_service: GitService | None = None,
        actor_policy: ActorPolicy | None = None,
        services: Mapping[str, Any] | None = None,
        factories: Mapping[str, ServiceBuilder] | None = None,
    ) -> None:
        from clients.agent_runtime_service import FakeAgentRuntimeService
        from clients.artifact_service import FakeArtifactService
        from clients.buganizer_service import FakeBuganizerService
        from clients.chat_service import FakeChatNotificationService
        from clients.f1_sql_client import FakeF1SqlClient

        self._event_bus = event_bus or EventBus(record_history=True)
        self._process_runner = process_runner or FakeProcessRunner(
            event_bus=self._event_bus
        )
        self._artifact_service = artifact_service or FakeArtifactService(
            event_bus=self._event_bus
        )
        self._f1_sql_client = f1_sql_client or FakeF1SqlClient()
        self._buganizer_service = buganizer_service or FakeBuganizerService()
        self._agent_runtime_service = (
            agent_runtime_service or FakeAgentRuntimeService()
        )
        self._chat_service = chat_service or FakeChatNotificationService()
        self._git_service = git_service or FakeGitService(
            process_runner=self._process_runner
        )
        self._actor_policy = actor_policy or ActorPolicy.for_testing()
        self._services = dict(services or {})
        self._factories = dict(factories or {})

    @property
    def actor_policy(self) -> ActorPolicy:
        """Returns the hermetic testing `ActorPolicy`."""
        return self._actor_policy

    def with_actor_policy(self, next_policy: ActorPolicy) -> FakeServiceFactory:
        """Returns a copy sharing fake instances bound to `next_policy`."""
        return FakeServiceFactory(
            process_runner=self._process_runner,
            event_bus=self._event_bus,
            artifact_service=self._artifact_service,
            f1_sql_client=self._f1_sql_client,
            buganizer_service=self._buganizer_service,
            agent_runtime_service=self._agent_runtime_service,
            chat_service=self._chat_service,
            git_service=self._git_service,
            actor_policy=next_policy,
            services=dict(self._services),
            factories=dict(self._factories),
        )

    @property
    def event_bus(self) -> EventBus:
        """Returns the hermetic EventBus instance."""
        return self._event_bus

    @property
    def process_runner(self) -> FakeProcessRunner:
        """Returns the hermetic FakeProcessRunner instance."""
        return self._process_runner

    @property
    def artifact_service(self) -> FakeArtifactService:
        """Returns the hermetic FakeArtifactService instance."""
        return self._artifact_service

    @property
    def f1_sql_client(self) -> FakeF1SqlClient:
        """Returns the hermetic FakeF1SqlClient instance."""
        return self._f1_sql_client

    @property
    def buganizer_service(self) -> FakeBuganizerService:
        """Returns the hermetic FakeBuganizerService instance."""
        return self._buganizer_service

    @property
    def agent_runtime_service(self) -> FakeAgentRuntimeService:
        """Returns the hermetic FakeAgentRuntimeService instance."""
        return self._agent_runtime_service

    @property
    def chat_service(self) -> FakeChatNotificationService:
        """Returns the hermetic FakeChatNotificationService instance."""
        return self._chat_service

    @property
    def git_service(self) -> GitService:
        """Returns the injected or hermetic FakeGitService instance."""
        return self._git_service

    def create_container(self, config: AppConfig) -> ServiceContainer:
        policy = _apply_config_gate_policy(self._actor_policy, config)
        container = ServiceContainer()
        container.register_instance(SERVICE_ACTOR_POLICY, policy)
        container.register_instance(SERVICE_EVENT_BUS, self._event_bus)
        container.register_instance(SERVICE_PROCESS_RUNNER, self._process_runner)
        container.register_instance(SERVICE_ARTIFACT, self._artifact_service)
        container.register_instance(SERVICE_F1_SQL, self._f1_sql_client)
        container.register_instance(SERVICE_BUGANIZER, self._buganizer_service)
        container.register_instance(
            SERVICE_AGENT_RUNTIME, self._agent_runtime_service
        )
        container.register_instance(SERVICE_CHAT, self._chat_service)
        container.register_instance(SERVICE_GIT, self._git_service)
        for name, instance in self._services.items():
            container.register_instance(name, instance)
        for name, factory in self._factories.items():
            container.register_factory(name, factory)
        return container


def _require_fake_service(instance: Any, expected_type: type[_ServiceT]) -> _ServiceT:
    """Validates that `instance` is an instance of `expected_type`, or raises ExecutionError."""
    if not isinstance(instance, expected_type):
        raise ExecutionError(
            f"Expected {expected_type.__name__} in test context, "
            f"but found {type(instance).__name__}.",
            remediation=(
                "Create the ExecutionContext with ExecutionContext.for_testing() "
                "or FakeServiceFactory."
            ),
        )
    return instance


class ExecutionContext:
    """Carries immutable AppConfig and lazy-resolved services across command execution."""

    def __init__(
        self,
        config: AppConfig,
        services: ServiceContainer | None = None,
        *,
        factory: ServiceFactory | None = None,
        actor_policy: ActorPolicy | None = None,
    ) -> None:
        self._config = config
        self._factory: ServiceFactory | None = factory
        if services is not None:
            base_policy = actor_policy or (
                services.resolve(SERVICE_ACTOR_POLICY)
                if services.has(SERVICE_ACTOR_POLICY)
                else resolve_actor_policy()
            )
            eff_policy = _apply_config_gate_policy(base_policy, config)
            if (services.has(SERVICE_ACTOR_POLICY) and
                    services.resolve(SERVICE_ACTOR_POLICY) != eff_policy):
                self._services = services.clone_with_instance(
                    SERVICE_ACTOR_POLICY, eff_policy)
            else:
                self._services = services
                if not services.has(SERVICE_ACTOR_POLICY):
                    services.register_instance(SERVICE_ACTOR_POLICY, eff_policy)
        else:
            active_factory = factory or ProdServiceFactory()
            if (actor_policy is not None and
                    isinstance(active_factory,
                               (ProdServiceFactory, FakeServiceFactory)) and
                    active_factory.actor_policy != actor_policy):
                active_factory = active_factory.with_actor_policy(actor_policy)
            self._factory = active_factory
            self._services = active_factory.create_container(config)
            base_policy = (
                self._services.resolve(SERVICE_ACTOR_POLICY)
                if self._services.has(SERVICE_ACTOR_POLICY)
                else (actor_policy or resolve_actor_policy())
            )
            eff_policy = _apply_config_gate_policy(base_policy, config)
            if (self._services.has(SERVICE_ACTOR_POLICY) and
                    self._services.resolve(SERVICE_ACTOR_POLICY) != eff_policy):
                self._services = self._services.clone_with_instance(
                    SERVICE_ACTOR_POLICY, eff_policy)
            elif not self._services.has(SERVICE_ACTOR_POLICY):
                self._services.register_instance(
                    SERVICE_ACTOR_POLICY, eff_policy)
        self._actor_policy: ActorPolicy = eff_policy

    @classmethod
    def create_default(
        cls,
        *,
        json_mode: bool = False,
        verbose: bool = False,
        log_file: str | os.PathLike[str] | None = None,
        enforce_formal_state_gate: bool = False,
        actor_policy: ActorPolicy | None = None,
        pre_push_hook: PrePushHook | None = None,
        factory: ServiceFactory | None = None,
    ) -> ExecutionContext:
        """Constructs a production ExecutionContext from user environment settings."""
        if factory is not None and pre_push_hook is not None:
            raise UsageError(
                "Cannot combine custom 'factory' with 'pre_push_hook' in "
                "ExecutionContext.create_default().",
                remediation="Bind 'pre_push_hook' directly on ProdServiceFactory.",
            )
        config = AppConfig.from_environment(
            json_mode=json_mode,
            verbose=verbose,
            log_file=log_file,
            enforce_formal_state_gate=enforce_formal_state_gate,
        )
        active_factory = factory or ProdServiceFactory(
            actor_policy=actor_policy, pre_push_hook=pre_push_hook
        )
        return cls(config=config, factory=active_factory, actor_policy=actor_policy)

    @classmethod
    def for_testing(
        cls,
        root_dir: str | os.PathLike[str] = "/tmp/emu-dev-cli-test",
        *,
        source_directories: Mapping[str, str] | None = None,
        host_platform: str = HOST_LINUX_X64,
        json_mode: bool = False,
        verbose: bool = False,
        enforce_formal_state_gate: bool = False,
        actor_policy: ActorPolicy | None = None,
        factory: FakeServiceFactory | None = None,
        services: Mapping[str, Any] | None = None,
    ) -> ExecutionContext:
        """Constructs a hermetic ExecutionContext backed by FakeServiceFactory."""
        config = AppConfig.for_testing(
            root_dir,
            source_directories=source_directories,
            host_platform=host_platform,
            json_mode=json_mode,
            verbose=verbose,
            enforce_formal_state_gate=enforce_formal_state_gate,
        )
        base_policy = (
            actor_policy
            if actor_policy is not None
            else (factory.actor_policy if factory is not None else ActorPolicy.for_testing())
        )
        fake_factory = (
            factory.with_actor_policy(base_policy)
            if factory is not None and actor_policy is not None
            else (factory or FakeServiceFactory(actor_policy=base_policy, services=services))
        )
        return cls(config=config, factory=fake_factory, actor_policy=base_policy)

    @property
    def config(self) -> AppConfig:
        """Returns the immutable AppConfig."""
        return self._config

    @property
    def actor_policy(self) -> ActorPolicy:
        """Returns the effective immutable `ActorPolicy`."""
        return self._actor_policy

    @property
    def factory(self) -> ServiceFactory | None:
        """Returns the `ServiceFactory` used to construct this context, if any."""
        return self._factory

    @property
    def services(self) -> ServiceContainer:
        """Returns the underlying ServiceContainer."""
        return self._services

    @property
    def event_bus(self) -> EventBus:
        """Resolves and returns the EventBus service."""
        return self._services.resolve(SERVICE_EVENT_BUS)

    @property
    def process_runner(self) -> ProcessRunner:
        """Resolves and returns the ProcessRunner service."""
        return self._services.resolve(SERVICE_PROCESS_RUNNER)

    @property
    def runner(self) -> ProcessRunner:
        """Alias for `process_runner` returning the active ProcessRunner service."""
        return self.process_runner

    @property
    def artifact_service(self) -> ArtifactService:
        """Resolves and returns the ArtifactService."""
        return self._services.resolve(SERVICE_ARTIFACT)

    @property
    def f1_sql_client(self) -> F1SqlClient:
        """Resolves and returns the F1SqlClient."""
        return self._services.resolve(SERVICE_F1_SQL)

    @property
    def buganizer_service(self) -> BuganizerService:
        """Resolves and returns the BuganizerService."""
        return self._services.resolve(SERVICE_BUGANIZER)

    @property
    def agent_runtime_service(self) -> AgentRuntimeService:
        """Resolves and returns the AgentRuntimeService."""
        return self._services.resolve(SERVICE_AGENT_RUNTIME)

    @property
    def chat_service(self) -> ChatNotificationService:
        """Resolves and returns the ChatNotificationService."""
        return self._services.resolve(SERVICE_CHAT)

    @property
    def git_service(self) -> GitService:
        """Resolves and returns the GitService."""
        return self._services.resolve(SERVICE_GIT)

    @property
    def fake_process_runner(self) -> FakeProcessRunner:
        """Returns the ProcessRunner typed as FakeProcessRunner for test assertions."""
        return _require_fake_service(self.process_runner, FakeProcessRunner)

    @property
    def fake_artifact_service(self) -> FakeArtifactService:
        """Returns the ArtifactService typed as FakeArtifactService for test assertions."""
        from clients.artifact_service import FakeArtifactService

        return _require_fake_service(self.artifact_service, FakeArtifactService)

    @property
    def fake_f1_sql_client(self) -> FakeF1SqlClient:
        """Returns the F1SqlClient typed as FakeF1SqlClient for test assertions."""
        from clients.f1_sql_client import FakeF1SqlClient

        return _require_fake_service(self.f1_sql_client, FakeF1SqlClient)

    @property
    def fake_buganizer_service(self) -> FakeBuganizerService:
        """Returns the BuganizerService typed as FakeBuganizerService for test assertions."""
        from clients.buganizer_service import FakeBuganizerService

        return _require_fake_service(self.buganizer_service, FakeBuganizerService)

    @property
    def fake_agent_runtime_service(self) -> FakeAgentRuntimeService:
        """Returns the AgentRuntimeService typed as FakeAgentRuntimeService for test assertions."""
        from clients.agent_runtime_service import FakeAgentRuntimeService

        return _require_fake_service(
            self.agent_runtime_service, FakeAgentRuntimeService
        )

    @property
    def fake_chat_service(self) -> FakeChatNotificationService:
        """Returns the ChatNotificationService typed as FakeChatNotificationService for test assertions."""
        from clients.chat_service import FakeChatNotificationService

        return _require_fake_service(
            self.chat_service, FakeChatNotificationService
        )

    @property
    def fake_git_service(self) -> FakeGitService:
        """Returns the GitService typed as FakeGitService for test assertions."""
        return _require_fake_service(self.git_service, FakeGitService)

    def with_flags(
        self,
        *,
        json_mode: bool | None = None,
        verbose: bool | None = None,
        log_file: str | os.PathLike[str] | None = None,
        enforce_formal_state_gate: bool | None = None,
    ) -> ExecutionContext:
        """Returns a new ExecutionContext with updated flags, forwarding `factory`.

        Note: narrowing `ADVISORY -> ENFORCE` on a `ProdServiceFactory`-backed
        context rebuilds the underlying `ServiceContainer` so lazy `git_service`
        and `chat_service` receive the strict policy (previous `EventBus`
        subscribers attached before `with_flags()` are not copied).
        """
        next_policy = self._actor_policy
        if enforce_formal_state_gate is False and (
            self._config.enforce_formal_state_gate
            or self._actor_policy.is_enforce
        ):
            raise UsageError(
                "Cannot relax enforce_formal_state_gate from ENFORCE to ADVISORY.",
                remediation="The formal state gate cannot be disabled once enforced.",
            )
        next_enforce = (
            self._config.enforce_formal_state_gate
            if enforce_formal_state_gate is None
            else (self._config.enforce_formal_state_gate or bool(enforce_formal_state_gate))
        )
        if enforce_formal_state_gate is True:
            next_policy = self._actor_policy.with_overrides(
                enforce_formal_state_gate=True,
                reason="CLI --enforce-formal-state-gate flag",
            )
        updated_config = replace(
            self._config,
            json_mode=self._config.json_mode if json_mode is None else bool(json_mode),
            verbose=self._config.verbose if verbose is None else bool(verbose),
            log_file=self._config.log_file if log_file is None else Path(os.fspath(log_file)),
            enforce_formal_state_gate=next_enforce,
        )
        if next_policy != self._actor_policy and isinstance(self._factory, ProdServiceFactory):
            next_factory = self._factory.with_actor_policy(next_policy)
            return ExecutionContext(config=updated_config, factory=next_factory, actor_policy=next_policy)
        if next_policy != self._actor_policy and isinstance(self._factory, FakeServiceFactory):
            next_factory = self._factory.with_actor_policy(next_policy)
            return ExecutionContext(
                config=updated_config,
                services=next_factory.create_container(updated_config),
                factory=next_factory,
                actor_policy=next_policy,
            )
        return ExecutionContext(
            config=updated_config,
            services=self._services,
            factory=self._factory,
            actor_policy=next_policy,
        )
