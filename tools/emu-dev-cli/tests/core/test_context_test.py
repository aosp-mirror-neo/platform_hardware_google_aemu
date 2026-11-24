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

"""Hermetic unit tests for core.context (AppConfig, ServiceContainer, ExecutionContext)."""

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

SRC_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "src",
)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from clients.agent_runtime_service import (
    FakeAgentRuntimeService,
    ProdAgentRuntimeService,
)
from clients.artifact_service import FakeArtifactService, ProdArtifactService
from clients.buganizer_service import FakeBuganizerService, ProdBuganizerService
from clients.chat_service import (
    FakeChatNotificationService,
    ProdChatNotificationService,
)
from clients.f1_sql_client import FakeF1SqlClient, ProdF1SqlClient
from core.context import (
    ActorKind,
    ActorPolicy,
    AppConfig,
    CredentialProbeRoots,
    ExecutionContext,
    FakeServiceFactory,
    HOST_LINUX_X64,
    HOST_MAC_ARM64,
    HOST_MAC_X64,
    HOST_WINDOWS_X64,
    HostUidClassification,
    PrePushHook,
    PrincipalResolution,
    ProdServiceFactory,
    SERVICE_ACTOR_POLICY,
    ServiceContainer,
    StateGateMode,
    detect_host_platform,
)
from core.errors import ExecutionError, UsageError
from core.process import FakeProcessRunner, SubprocessRunner


class ContextTest(unittest.TestCase):
    """Tests AppConfig, ServiceContainer, ServiceFactory, and ExecutionContext."""

    def test_detect_host_platform(self) -> None:
        self.assertEqual(detect_host_platform("Linux", "x86_64"), HOST_LINUX_X64)
        self.assertEqual(detect_host_platform("Darwin", "arm64"), HOST_MAC_ARM64)
        self.assertEqual(detect_host_platform("Darwin", "aarch64"), HOST_MAC_ARM64)
        self.assertEqual(detect_host_platform("Darwin", "x86_64"), HOST_MAC_X64)
        self.assertEqual(detect_host_platform("Windows", "AMD64"), HOST_WINDOWS_X64)

    def test_app_config_loads_utf8_json_and_handles_corrupt_file(self) -> None:
        with tempfile.TemporaryDirectory(prefix="emu_cfg_测试_🚀_") as tmp_dir:
            cfg_file = Path(tmp_dir) / "emu-dev-cli.json"
            cfg_file.write_text(
                json.dumps(
                    {
                        "source_directories": {
                            "emu-main-next": f"{tmp_dir}/源码_🚀_é",
                        },
                        "codesearch_urls": {
                            "custom-branch": "https://cs.corp.google.com/custom:",
                        },
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            cfg = AppConfig.from_environment(
                config_file=cfg_file,
                cache_dir=Path(tmp_dir) / "cache",
                release_dir=Path(tmp_dir) / "release",
                json_mode=True,
                verbose=True,
            )
            self.assertEqual(
                cfg.get_source_directory("emu-main-next"),
                f"{tmp_dir}/源码_🚀_é",
            )
            self.assertIsNone(cfg.get_source_directory("unmapped-branch"))
            self.assertEqual(
                cfg.get_codesearch_url_prefix("custom-branch"),
                "https://cs.corp.google.com/custom:",
            )
            self.assertTrue(cfg.json_mode)
            self.assertTrue(cfg.verbose)

            # Corrupt JSON falls back cleanly without crashing
            cfg_file.write_text("{not valid json", encoding="utf-8")
            fallback_cfg = AppConfig.from_environment(config_file=cfg_file)
            self.assertEqual(fallback_cfg.source_directories, {})

    def test_service_container_lazy_resolution_and_cycle_detection(self) -> None:
        container = ServiceContainer()
        call_count = 0

        def _make_client(_c: ServiceContainer) -> dict[str, int]:
            nonlocal call_count
            call_count += 1
            return {"id": call_count}

        container.register_factory("my_client", _make_client)
        self.assertTrue(container.has("my_client"))
        first = container.resolve("my_client")
        second = container.resolve("my_client")
        self.assertIs(first, second)
        self.assertEqual(call_count, 1)

        # Missing service raises ExecutionError with available service list
        with self.assertRaises(ExecutionError) as missing_err:
            container.resolve("unknown_service")
        self.assertIn("my_client", missing_err.exception.message)

        # Circular dependency detection
        container.register_factory("svc_a", lambda c: c.resolve("svc_b"))
        container.register_factory("svc_b", lambda c: c.resolve("svc_a"))
        with self.assertRaises(ExecutionError) as cycle_err:
            container.resolve("svc_a")
        self.assertIn("Circular service dependency", cycle_err.exception.message)

        with self.assertRaises(UsageError):
            container.register_instance("  ", object())
        with self.assertRaises(UsageError):
            container.register_factory("bad", "not_callable")  # type: ignore[arg-type]

    def test_execution_context_for_testing_and_prod_factory(self) -> None:
        with tempfile.TemporaryDirectory(prefix="emu_ctx_测试_") as tmp_dir:
            fake_factory = FakeServiceFactory(
                services={"custom_service": {"fake": True}}
            )
            ctx = ExecutionContext.for_testing(
                tmp_dir,
                source_directories={"studio-main": tmp_dir},
                factory=fake_factory,
            )
            self.assertIsInstance(ctx.process_runner, FakeProcessRunner)
            self.assertIsInstance(ctx.artifact_service, FakeArtifactService)
            self.assertIsInstance(ctx.f1_sql_client, FakeF1SqlClient)
            self.assertIsInstance(ctx.buganizer_service, FakeBuganizerService)
            self.assertIsInstance(ctx.agent_runtime_service, FakeAgentRuntimeService)
            self.assertIsInstance(ctx.chat_service, FakeChatNotificationService)
            self.assertIs(ctx.fake_process_runner, fake_factory.process_runner)
            self.assertIs(ctx.fake_artifact_service, fake_factory.artifact_service)
            self.assertIs(ctx.fake_f1_sql_client, fake_factory.f1_sql_client)
            self.assertIs(ctx.fake_buganizer_service, fake_factory.buganizer_service)
            self.assertIs(
                ctx.fake_agent_runtime_service,
                fake_factory.agent_runtime_service,
            )
            self.assertIs(ctx.fake_chat_service, fake_factory.chat_service)
            self.assertEqual(
                ctx.services.resolve("custom_service"), {"fake": True}
            )

            derived = ctx.with_flags(json_mode=True, verbose=True)
            self.assertTrue(derived.config.json_mode)
            self.assertTrue(derived.config.verbose)
            self.assertIs(derived.services, ctx.services)

            prod_ctx = ExecutionContext(
                config=AppConfig.for_testing(tmp_dir),
                factory=ProdServiceFactory(record_events=True),
            )
            self.assertIsInstance(prod_ctx.process_runner, SubprocessRunner)
            self.assertIsInstance(prod_ctx.artifact_service, ProdArtifactService)
            self.assertIsInstance(prod_ctx.f1_sql_client, ProdF1SqlClient)
            self.assertIsInstance(prod_ctx.buganizer_service, ProdBuganizerService)
            self.assertIsInstance(
                prod_ctx.agent_runtime_service, ProdAgentRuntimeService
            )
            self.assertIsInstance(
                prod_ctx.chat_service, ProdChatNotificationService
            )
            with self.assertRaises(ExecutionError):
                _ = prod_ctx.fake_process_runner
            with self.assertRaises(ExecutionError):
                _ = prod_ctx.fake_artifact_service
            with self.assertRaises(ExecutionError):
                _ = prod_ctx.fake_f1_sql_client
            with self.assertRaises(ExecutionError):
                _ = prod_ctx.fake_buganizer_service
            with self.assertRaises(ExecutionError):
                _ = prod_ctx.fake_agent_runtime_service
            with self.assertRaises(ExecutionError):
                _ = prod_ctx.fake_chat_service

    def test_actor_policy_exports_factory_forwarding_and_with_flags(
        self,
    ) -> None:
        self.assertIsNotNone(HostUidClassification.VERIFIED_UNPRIVILEGED_HUMAN)
        self.assertIsNotNone(PrincipalResolution)
        self.assertIsNotNone(CredentialProbeRoots)
        self.assertIsNotNone(PrePushHook)

        with tempfile.TemporaryDirectory(prefix="emu_pol_ctx_") as tmp_dir:
            hook_calls: list[str] = []

            def _pre_push(inv, pol, *, cwd=None) -> None:
                del cwd
                hook_calls.append(f"{inv.subcommand}:{pol.state_gate_mode.value}")

            human = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
            prod_factory = ProdServiceFactory(
                record_events=True,
                extra_factories={"custom_dep": lambda _c: {"ok": 42}},
                actor_policy=human,
                pre_push_hook=_pre_push,
            )
            self.assertIs(prod_factory.actor_policy, human)
            self.assertIs(prod_factory.pre_push_hook, _pre_push)

            # ProdServiceFactory.with_actor_policy preserves record_events,
            # extra_factories, and pre_push_hook.
            enforced_policy = human.with_overrides(
                enforce_formal_state_gate=True
            )
            rebound = prod_factory.with_actor_policy(enforced_policy)
            rebound_container = rebound.create_container(
                AppConfig.for_testing(tmp_dir)
            )
            self.assertEqual(
                rebound_container.resolve(SERVICE_ACTOR_POLICY),
                enforced_policy,
            )
            self.assertEqual(rebound_container.resolve("custom_dep"), {"ok": 42})
            self.assertIs(rebound.pre_push_hook, _pre_push)
            self.assertEqual(
                rebound_container.resolve("git_service").actor_policy,
                enforced_policy,
            )
            self.assertIs(
                rebound_container.resolve("git_service").pre_push_hook,
                _pre_push,
            )
            self.assertEqual(
                rebound_container.resolve("chat_service").actor_policy,
                enforced_policy,
            )

            # ExecutionContext.with_flags forwards factory and monotonically
            # narrows advisory -> enforce across container bindings.
            prod_ctx = ExecutionContext(
                config=AppConfig.for_testing(tmp_dir),
                factory=prod_factory,
            )
            self.assertEqual(
                prod_ctx.actor_policy.state_gate_mode, StateGateMode.ADVISORY
            )
            same_pol = prod_ctx.with_flags(verbose=True)
            self.assertIs(same_pol.services, prod_ctx.services)
            self.assertIs(same_pol.factory, prod_ctx.factory)

            strict_ctx = prod_ctx.with_flags(enforce_formal_state_gate=True)
            self.assertTrue(strict_ctx.config.enforce_formal_state_gate)
            self.assertEqual(
                strict_ctx.actor_policy.state_gate_mode, StateGateMode.ENFORCE
            )
            self.assertFalse(strict_ctx.actor_policy.can_mutate_remote)
            self.assertEqual(strict_ctx.services.resolve("custom_dep"), {"ok": 42})
            self.assertEqual(
                strict_ctx.services.resolve(SERVICE_ACTOR_POLICY).state_gate_mode,
                StateGateMode.ENFORCE,
            )
            self.assertIs(strict_ctx.git_service.pre_push_hook, _pre_push)
            self.assertEqual(
                strict_ctx.chat_service.actor_policy.state_gate_mode,
                StateGateMode.ENFORCE,
            )
            from core.events import StepStarted

            strict_ctx.event_bus.publish(StepStarted(step_name="probe"))
            self.assertEqual(len(strict_ctx.event_bus.recorded_events()), 1)
            self.assertEqual(hook_calls, [])

            # create_default rejects combining custom factory with pre_push_hook.
            with self.assertRaises(UsageError):
                ExecutionContext.create_default(
                    factory=prod_factory,
                    pre_push_hook=_pre_push,
                )

            # Narrowing a pre-built ServiceContainer updates SERVICE_ACTOR_POLICY
            # without mutating the caller's original container.
            parent_container = ServiceContainer()
            parent_container.register_instance(SERVICE_ACTOR_POLICY, human)
            narrowed_ctx = ExecutionContext(
                config=AppConfig.for_testing(
                    tmp_dir, enforce_formal_state_gate=True
                ),
                services=parent_container,
            )
            self.assertEqual(
                parent_container.resolve(SERVICE_ACTOR_POLICY).state_gate_mode,
                StateGateMode.ADVISORY,
            )
            self.assertEqual(
                narrowed_ctx.services.resolve(
                    SERVICE_ACTOR_POLICY
                ).state_gate_mode,
                StateGateMode.ENFORCE,
            )
            standalone_ctx = ExecutionContext(
                config=AppConfig.for_testing(tmp_dir),
                services=parent_container,
            )
            tightened = standalone_ctx.with_flags(
                enforce_formal_state_gate=True
            )
            self.assertEqual(
                tightened.services.resolve(SERVICE_ACTOR_POLICY).state_gate_mode,
                StateGateMode.ENFORCE,
            )
            self.assertEqual(
                standalone_ctx.services.resolve(
                    SERVICE_ACTOR_POLICY
                ).state_gate_mode,
                StateGateMode.ADVISORY,
            )

            # Attempting to downgrade ENFORCE -> ADVISORY raises UsageError.
            with self.assertRaises(UsageError):
                strict_ctx.with_flags(enforce_formal_state_gate=False)

            # create_default wires explicit actor_policy & flag without touching prod FS.
            default_ctx = ExecutionContext.create_default(
                enforce_formal_state_gate=True,
                actor_policy=human,
                pre_push_hook=_pre_push,
            )
            self.assertEqual(
                default_ctx.actor_policy.state_gate_mode, StateGateMode.ENFORCE
            )

            # FakeServiceFactory preserves fake instances while tightening gate.
            test_ctx = ExecutionContext.for_testing(tmp_dir)
            self.assertEqual(
                test_ctx.actor_policy.actor_kind, ActorKind.HUMAN
            )
            self.assertEqual(
                test_ctx.actor_policy.state_gate_mode, StateGateMode.ADVISORY
            )
            test_strict = test_ctx.with_flags(enforce_formal_state_gate=True)
            self.assertEqual(
                test_strict.actor_policy.state_gate_mode, StateGateMode.ENFORCE
            )
            self.assertIs(
                test_strict.fake_process_runner, test_ctx.fake_process_runner
            )
            self.assertIs(test_strict.event_bus, test_ctx.event_bus)
            self.assertEqual(
                test_strict.services.resolve(SERVICE_ACTOR_POLICY).state_gate_mode,
                StateGateMode.ENFORCE,
            )
            auto_ctx = ExecutionContext.for_testing(
                tmp_dir,
                actor_policy=ActorPolicy.for_testing(
                    actor_kind=ActorKind.GROUP_AGENT
                ),
            )
            self.assertTrue(auto_ctx.actor_policy.can_mutate_remote)
            self.assertEqual(
                auto_ctx.actor_policy.state_gate_mode, StateGateMode.ENFORCE
            )


if __name__ == "__main__":
    unittest.main()
