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
"""Pure zero-I/O catalog of diff-triggered reliability checks."""

from __future__ import annotations

import re
from typing import Final

from lib.commit_dialect_specs import (
    DIALECT_SPECS,
    UNIVERSAL_FORBIDDEN_EQ_TRAILERS,
)
from lib.formal.reliability_checks_types import (
    MAX_RELIABILITY_CHECK_CATALOG,
    ROLE_COMMIT_BUG,
    ROLE_CONCURRENCY,
    ROLE_CONSTANTS,
    ROLE_CONTROL_FLOW,
    ROLE_DUPLICATION,
    ROLE_ERROR_STATUS,
    ROLE_MODULARITY,
    ROLE_UNICODE,
    ReliabilityCheckSpec,
    VALID_MATCH_TARGETS,
    VALID_TARGET_SPECIALISTS,
)

__PURE_ZERO_IO__: Final[bool] = True

_CPP_EXTS: Final[tuple[str, ...]] = (
    ".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx", ".mm",
)
_PY_EXTS: Final[tuple[str, ...]] = (".py",)
_TS_EXTS: Final[tuple[str, ...]] = (".js", ".jsx", ".mjs", ".ts", ".tsx")
_BAZEL_EXTS: Final[tuple[str, ...]] = (".bazel", ".bzl")
_FORBIDDEN_EQ_TRAILER_ALTS: Final[str] = "|".join(
    re.escape(key) for key in sorted(UNIVERSAL_FORBIDDEN_EQ_TRAILERS))
_FORBIDDEN_COLON_TRAILERS: Final[frozenset[str]] = frozenset().union(
    *(spec.forbidden_colon_trailers for spec in DIALECT_SPECS.values()))
_FORBIDDEN_COLON_TRAILER_ALTS: Final[str] = "|".join(
    re.escape(key) for key in sorted(_FORBIDDEN_COLON_TRAILERS))


DIFF_TRIGGERED_RELIABILITY_CHECKS: Final[tuple[ReliabilityCheckSpec, ...]] = (
    ReliabilityCheckSpec(
        check_id="cpp-mutex-lock-order", target_specialist=ROLE_CONCURRENCY,
        topic_tag="aemu/lock-ordering", category="concurrency",
        file_extensions=_CPP_EXTS,
        patterns=(r"\b(?:absl::(?:MutexLock|ReaderMutexLock|WriterMutexLock)"
                  r"|std::(?:lock_guard|unique_lock|scoped_lock|shared_lock))\b",),
        question="Verify lock acquisition order across callers and confirm no "
        "blocking I/O, callbacks, or RPCs run while holding the lock.",
    ),
    ReliabilityCheckSpec(
        check_id="cpp-bql-reentrancy", target_specialist=ROLE_CONCURRENCY,
        topic_tag="qemu/bql-lock-order", category="concurrency",
        file_extensions=_CPP_EXTS,
        patterns=(r"\b(?:bql_lock|bql_unlock|ScopedVmLock"
                  r"|RecursiveScopedVmLock)\b",),
        question="Check BQL lock acquisition against worker/reactor locks to "
        "prevent lock-order inversions and deadlocks during shutdown.",
    ),
    ReliabilityCheckSpec(
        check_id="cpp-reactor-self-delete", target_specialist=ROLE_CONCURRENCY,
        topic_tag="grpc/reactor-ondone", category="concurrency",
        file_extensions=_CPP_EXTS,
        patterns=(r"\bdelete\s+this\b",
                  r"\b(?:StartWrite|StartRead|Finish|OnDone|OnCancel)\s*\("),
        question="Verify one in-flight async op at a time and no `this` access "
        "or deletion after `Finish()` before `OnDone()`.",
    ),
    ReliabilityCheckSpec(
        check_id="cpp-raw-thread-teardown", target_specialist=ROLE_CONCURRENCY,
        topic_tag="cpp/thread-lifetime", category="concurrency",
        file_extensions=_CPP_EXTS,
        patterns=(r"\bstd::(?:thread|jthread|async)\b", r"\bdetach\s*\(\s*\)"),
        question="Confirm threads are joined before destroyed members and "
        "`detach()` cannot observe dangling `this` pointers.",
    ),
    ReliabilityCheckSpec(
        check_id="cpp-condvar-spurious-wake", target_specialist=ROLE_CONCURRENCY,
        topic_tag="cpp/condvar-predicate", category="concurrency",
        file_extensions=_CPP_EXTS,
        patterns=(r"\b(?:CondVar|condition_variable(?:_any)?)\b",
                  r"\bAwait(?:WithTimeout)?\s*\("),
        question="Verify waits re-check the predicate in a loop (spurious "
        "wakeup safety) and unblock on shutdown signals.",
    ),
    ReliabilityCheckSpec(
        check_id="cpp-atomic-memory-order", target_specialist=ROLE_CONCURRENCY,
        topic_tag="cpp/atomic-ordering", category="concurrency",
        file_extensions=_CPP_EXTS,
        patterns=(r"\bmemory_order_(?:relaxed|consume|acquire|release|acq_rel)\b",
                  r"\bstd::atomic(?:_\w+)?\b"),
        question="Confirm atomic memory ordering establishes happens-before "
        "with any companion non-atomic state.",
    ),
    ReliabilityCheckSpec(
        check_id="cpp-shared-ownership-cycle",
        target_specialist=ROLE_CONCURRENCY,
        topic_tag="cpp/raii-ownership", category="concurrency",
        file_extensions=_CPP_EXTS,
        patterns=(r"\b(?:shared_from_this|weak_from_this)\s*\(",
                  r"\b(?:AddCallback|MakeScopedCallback|PostAndWait"
                  r"|PostWithOptions)\s*\("),
        question="Check posted callbacks for ownership cycles or use-after-free "
        "when the target object tears down before execution.",
    ),
    ReliabilityCheckSpec(
        check_id="py-lock-async-cancellation",
        target_specialist=ROLE_CONCURRENCY,
        topic_tag="py/asyncio-safety", category="concurrency",
        file_extensions=_PY_EXTS,
        patterns=(r"\basyncio\.(?:Lock|create_task|to_thread|wait_for)\b",
                  r"\bthreading\.(?:Lock|RLock|Thread|Event)\b"),
        question="Verify locks/resources release in `finally`/`with` on "
        "cancellation or timeout and background threads have bounded cleanup.",
    ),
    ReliabilityCheckSpec(
        check_id="cpp-buffer-narrowing-overflow",
        target_specialist=ROLE_CONCURRENCY,
        topic_tag="cpp/int-narrowing", category="concurrency",
        file_extensions=_CPP_EXTS,
        patterns=(r"\b(?:memcpy|memmove|memset|read|write|pread|pwrite)\s*\(",
                  r"\bstatic_cast<\s*(?:int|uint32_t|int32_t|uint16_t|size_t)\s*>"),
        question="Check buffer-size arithmetic for integer overflow or "
        "narrowing casts and bounds-check lengths before copying.",
    ),
    ReliabilityCheckSpec(
        check_id="cpp-utf8-fstream-windows", target_specialist=ROLE_UNICODE,
        incident_ref="b/572839247", category="unicode",
        file_extensions=_CPP_EXTS,
        patterns=(r"\bstd::(?:i|o)?fstream\b", r"\bfopen\s*\("),
        question="Use UTF-8-safe wrappers (`android::base::file` or "
        "`android_fopen`) so non-ASCII Windows paths do not fail.",
    ),
    ReliabilityCheckSpec(
        check_id="bazel-cc-binary-manifest", target_specialist=ROLE_UNICODE,
        incident_ref="b/572839247", category="build",
        file_extensions=_BAZEL_EXTS, patterns=(r"^\s*cc_binary\s*\(",),
        question="Confirm whether `cc_binary_with_manifest` is required "
        "instead of raw `cc_binary` (unless `linkshared = True`).",
    ),
    ReliabilityCheckSpec(
        check_id="py-subprocess-encoding", target_specialist=ROLE_UNICODE,
        topic_tag="py/win-cp1252-utf8", category="unicode",
        file_extensions=_PY_EXTS,
        patterns=(r"\b(?:text|universal_newlines)\s*=\s*True\b",
                  r"\.(?:read_text|write_text)\s*\("),
        question="Verify explicit `encoding='utf-8'` (and `errors='replace'` "
        "for untrusted bytes) so Windows cp1252 hosts do not crash.",
    ),
    ReliabilityCheckSpec(
        check_id="py-posix-path-separator", target_specialist=ROLE_UNICODE,
        topic_tag="py/win-path-sep", category="unicode",
        file_extensions=_PY_EXTS,
        patterns=(r'\.split\(\s*["\']/["\']\s*\)',
                  r"os\.path\.sep|\.replace\(\s*['\"]\\\\['\"]"),
        question="Check backslash normalization when splitting/matching paths "
        "across Windows and POSIX callers.",
    ),
    ReliabilityCheckSpec(
        check_id="py-path-traversal-symlink", target_specialist=ROLE_CONTROL_FLOW,
        topic_tag="sec/symlink-containment", category="contracts",
        file_extensions=_PY_EXTS,
        patterns=(r"\b(?:resolve|is_relative_to|symlink_to|os\.symlink"
                  r"|os\.replace)\b", r"\bshutil\.(?:rmtree|copytree)\b"),
        question="Verify symlink containment stays within the target root and "
        "rejects escaping links or `..` segments.",
    ),
    ReliabilityCheckSpec(
        check_id="py-shell-injection-argv", target_specialist=ROLE_CONTROL_FLOW,
        topic_tag="sec/argv-injection", category="contracts",
        file_extensions=_PY_EXTS,
        patterns=(r"\bshell\s*=\s*True\b",
                  r"\bsubprocess\.(?:run|Popen|call|check_call|check_output)\b"),
        question="Verify external refs/paths pass `--end-of-options`/`--` to "
        "git and avoid `shell=True` with untrusted inputs.",
    ),
    ReliabilityCheckSpec(
        check_id="py-bool-as-int-validation", target_specialist=ROLE_CONTROL_FLOW,
        topic_tag="py/bool-is-int", category="logic", file_extensions=_PY_EXTS,
        patterns=(),
        conjunctions=((r"\bisinstance\s*\(", r",\s*int\s*\)"),),
        question="Guard against `isinstance(True, int)` with "
        "`not isinstance(x, bool)` when validating numeric indices or counts.",
    ),
    ReliabilityCheckSpec(
        check_id="py-atomic-file-write", target_specialist=ROLE_CONTROL_FLOW,
        topic_tag="io/crash-atomicity", category="logic",
        file_extensions=_PY_EXTS,
        patterns=(r"\.write_text\s*\(", r"\bjson\.dump\s*\("),
        question="Verify shared state/receipt files are staged and atomically "
        "replaced instead of truncated in place.",
    ),
    ReliabilityCheckSpec(
        check_id="ts-innerhtml-or-exec", target_specialist=ROLE_CONTROL_FLOW,
        topic_tag="web/xss-dom-sink", category="contracts",
        file_extensions=_TS_EXTS,
        patterns=(r"\bdangerouslySetInnerHTML\b",
                  r"\b(?:innerHTML|outerHTML|insertAdjacentHTML"
                  r"|document\.write)\b"),
        question="Verify untrusted input is sanitized or escaped before "
        "reaching HTML DOM sink APIs.",
    ),
    ReliabilityCheckSpec(
        check_id="ts-async-promise-race", target_specialist=ROLE_CONTROL_FLOW,
        topic_tag="web/stale-response", category="logic",
        file_extensions=_TS_EXTS,
        patterns=(r"\buseEffect\s*\(", r"\bfetch\s*\("),
        question="Confirm async fetches cancel or ignore stale responses on "
        "unmount or dependency changes.",
    ),
    ReliabilityCheckSpec(
        check_id="cpp-statusor-unchecked-deref",
        target_specialist=ROLE_ERROR_STATUS,
        incident_ref="go/totw/181", category="statusor",
        file_extensions=_CPP_EXTS,
        patterns=(r"\bStatusOr\s*<", r"\.value\s*\(\s*\)"),
        question="Verify `.ok()` before dereferencing `StatusOr`, and avoid "
        "Hungarian `_or`/`maybe_` names (TotW 181).",
    ),
    ReliabilityCheckSpec(
        check_id="py-broad-exception-swallow",
        target_specialist=ROLE_ERROR_STATUS,
        incident_ref="go/error-messages", category="error-message",
        file_extensions=_PY_EXTS,
        patterns=(r"^\s*except(?:\s+(?:Exception|BaseException)"
                  r"(?:\s+as\s+\w+)?)?\s*:",),
        question="Check that exception handlers do not silently swallow "
        "security, cancellation, or corruption errors without failing closed.",
    ),
    ReliabilityCheckSpec(
        check_id="err-secret-token-log", target_specialist=ROLE_ERROR_STATUS,
        topic_tag="sec/redacted-logs", category="error-message",
        patterns=(r"\b(?:Authorization|Bearer|api_key|oauth_token)\b",),
        conjunctions=((r"\b(?:LOG|logger|LOGGER|logging)\b",
                       r"(?i)(?:token|cookie|secret|auth)"),),
        question="Confirm error messages and logs redact credentials, tokens, "
        "cookies, and authorization headers.",
    ),
    ReliabilityCheckSpec(
        check_id="cpp-grpc-raw-reactor", target_specialist=ROLE_DUPLICATION,
        incident_ref="emulator/plugin/grpc/AGENTS.md", category="reuse",
        file_extensions=_CPP_EXTS,
        patterns=(r"\bgrpc::(?:ServerWriteReactor|ServerReadReactor"
                  r"|ServerBidiReactor)\b",),
        question="Check whether a `//emulator/libs/grpc_utils` wrapper fits "
        "instead of subclassing a raw gRPC reactor.",
    ),
    ReliabilityCheckSpec(
        check_id="cpp-grpc-manual-status-map", target_specialist=ROLE_DUPLICATION,
        topic_tag="grpc_utils/absl_translate", category="reuse",
        file_extensions=_CPP_EXTS,
        patterns=(r"\bgrpc::StatusCode::",),
        conjunctions=((r"\bswitch\s*\(", r"\.code\s*\(\s*\)"),),
        question="Prefer `AbslStatusToGrpcStatus`/`GrpcStatusToAbslStatus` "
        "over hand-rolled status switch blocks.",
    ),
    ReliabilityCheckSpec(
        check_id="qemu-virtio-qom-base-reuse", target_specialist=ROLE_DUPLICATION,
        topic_tag="qemu/qom-base-reuse", category="reuse",
        file_extensions=_CPP_EXTS,
        patterns=(r"\bTYPE_VIRTIO_INPUT\b", r"\bVirtIOInputClass\b",
                  r"\bDEFINE_TYPES\s*\(",
                  r"\btype_register_static(?:_array)?\s*\(",
                  r"\bvirtio_pci_types_register\s*\("),
        question="Check whether a more specific `third_party/qemu` QOM parent "
        "(e.g., `TYPE_VIRTIO_INPUT_HID` instead of raw `TYPE_VIRTIO_INPUT`) or "
        "sibling plugin helper already provides lifecycle and subsystem hooks.",
    ),
    ReliabilityCheckSpec(
        check_id="qemu-virtio-capability-parity",
        target_specialist=ROLE_CONTROL_FLOW,
        topic_tag="qemu/virtio-parity", category="contracts",
        file_extensions=_CPP_EXTS,
        patterns=(r"\bvirtio_input_add_config\s*\(", r"\bQemuInputHandler\b",
                  r"\bEV_(?:LED|REP|SW)\b"),
        question="Verify QEMU subsystem parity (HMP/QMP/VNC via "
        "`QemuInputHandler` on both x86_64 and ARM64 without `i8042`) and "
        "confirm every advertised `EV_*` capability (e.g., `EV_LED`) has a "
        "live handler (`handle_status`) or explicit justification.",
    ),
    ReliabilityCheckSpec(
        check_id="qemu-host-inject-lifecycle",
        target_specialist=ROLE_CONTROL_FLOW,
        topic_tag="qemu/runstate-lifecycle", category="logic",
        file_extensions=_CPP_EXTS,
        patterns=(r"\bvirtio_input_send\s*\(", r"\bvirtio_notify\s*\(",
                  r"\bchange_active\b"),
        question="Verify host-to-guest injection guards paused/stopped VMs via "
        "`runstate_get()`/`runstate_is_running()`, guest reset/S3 resyncs host "
        "caches (`active_generation`), and virtqueue backpressure/ordering is "
        "safe under concurrent callers.",
    ),
    ReliabilityCheckSpec(
        check_id="qemu-vmstate-snapshot-compat",
        target_specialist=ROLE_CONTROL_FLOW,
        topic_tag="qemu/snapshot-compat", category="contracts",
        file_extensions=_CPP_EXTS,
        patterns=(r"\bVMStateDescription\b", r"\bkSnapshotVersionBase\b",
                  r"\bvirtio_instance_init_common\s*\("),
        conjunctions=(
            (r"-device", r"\baddr="),
            (r"(?:-pci\b|\bintel-hda\b|\bgoldfish_address_space\b)",
             r"\baddr="),
        ),
        question="Check cross-version/cross-device snapshot compatibility: "
        "confirm old snapshots at the same PCI slot cannot silently load with "
        "mismatched guest/host config (`virtio_load` tolerates `config_len` "
        "diffs) without bumping `kSnapshotVersionBase` or VMState versioning.",
    ),
    ReliabilityCheckSpec(
        check_id="magic-timeout-retry-loop", target_specialist=ROLE_CONSTANTS,
        topic_tag="style/named-constants", category="constants",
        patterns=(r"\b(?:timeout|deadline|retries|max_attempts)\s*=\s*\d{2,}\b",
                  r"\b(?:milliseconds|seconds|hours)\s*\(\s*\d{2,}\s*\)"),
        question="Check whether timeout/retry literals should become named "
        "constants with explicit unit suffixes.",
    ),
    ReliabilityCheckSpec(
        check_id="py-deep-nesting-branching", target_specialist=ROLE_MODULARITY,
        topic_tag="style/modularity-py", category="modularity",
        file_extensions=_PY_EXTS,
        patterns=(r"^\s{16,}(?:if|for|while|elif|try|with|match)\b",),
        question="Verify deeply nested Python control flow (4+ indent levels) "
        "cannot be flattened with early returns or split into a pure helper.",
    ),
    ReliabilityCheckSpec(
        check_id="cpp-deep-nesting-branching", target_specialist=ROLE_MODULARITY,
        topic_tag="style/modularity-cpp", category="modularity",
        file_extensions=_CPP_EXTS,
        patterns=(r"^\s{10,}(?:if|for|while|switch|try)\b",),
        question="Verify deeply nested C/C++ control flow cannot be flattened "
        "with early returns or split into a focused helper.",
    ),
    ReliabilityCheckSpec(
        check_id="commit-forbidden-trailer-hint",
        target_specialist=ROLE_COMMIT_BUG,
        topic_tag="lib/commit_dialects", category="commit-msg",
        match_target="commit_msg",
        patterns=(
            rf"(?i)^\s*(?:{_FORBIDDEN_EQ_TRAILER_ALTS})\s*=",
            *(
                (rf"(?i)^\s*(?:{_FORBIDDEN_COLON_TRAILER_ALTS})\s*:",)
                if _FORBIDDEN_COLON_TRAILER_ALTS else ()
            ),
        ),
        question="Verify commit trailers comply with the active dialect: "
        "always reject forbidden agent `KEY=` trailers (`TAG=`, `CONV=`, etc.), "
        "and reject dialect-scoped colon trailers (`Flag:`) only when forbidden "
        "by the active dialect.",
    ),
)

__all__ = [
    "DIFF_TRIGGERED_RELIABILITY_CHECKS",
    "MAX_RELIABILITY_CHECK_CATALOG",
    "ROLE_COMMIT_BUG",
    "ROLE_CONCURRENCY",
    "ROLE_CONSTANTS",
    "ROLE_CONTROL_FLOW",
    "ROLE_DUPLICATION",
    "ROLE_ERROR_STATUS",
    "ROLE_MODULARITY",
    "ROLE_UNICODE",
    "ReliabilityCheckSpec",
    "VALID_MATCH_TARGETS",
    "VALID_TARGET_SPECIALISTS",
]
