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
"""Pure zero-I/O Ring-1 state/concurrency/codec and Ring-2 signal matchers."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import re
from typing import Final

from lib.formal.normalizer_types import NormalizationFallbackReason

__PURE_ZERO_IO__: Final[bool] = True

# Ring-1: state machines, persisted state, concurrency, staleness, wire codecs.
_RING1_PATTERNS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    (
        "state_machine",
        re.compile(r"\b(?:enum\s+(?:class\s+)?\w*State\w*"
                   r"|StateFlow|MutableStateFlow|StateMachine|SessionState"
                   r"|WorkflowState|SnapshotState|SnapshotSaveSession"
                   r"|BehaviorSubject|PersistedState|WorkflowStateStore"
                   r"|sessionState|nextState|prevState|currentState|setState"
                   r"|transitionTo|onStateChanged|state_machine|next_state"
                   r"|prev_state|current_state|set_state|save_state|load_state"
                   r"|persist_state|state_store)\b"),
    ),
    (
        "lifecycle_state_const",
        re.compile(r"\b(?:state_|_state)\b"
                   r"|\bstate\s*(?:=|==|!=)"
                   r"|\b(?:status|phase)\b.*\b(?:"
                   r"RUNNING|STARTING|STOPPED|CLOSED|DISPOSED|CORRUPTED"
                   r"|WAITING_HUMAN|STUCK|PAUSED|RETRY|IDLE)\b"
                   r"|\b(?:RUNNING|STARTING|STOPPED|CLOSED|DISPOSED|CORRUPTED"
                   r"|WAITING_HUMAN|STUCK|PAUSED)\b.*\b(?:state|status"
                   r"|phase)\b"),
    ),
    (
        "mutex_lock",
        re.compile(
            r"\b(?:absl::(?:Mutex|MutexLock|ReaderMutexLock|WriterMutexLock"
            r"|CondVar|Notification|Barrier|BlockingCounter)"
            r"|std::(?:mutex|recursive_mutex|shared_mutex|timed_mutex"
            r"|lock_guard|unique_lock|scoped_lock|shared_lock"
            r"|condition_variable(?:_any)?|thread|jthread|async"
            r"|atomic(?:_\w+)?|promise|future|shared_future|latch|barrier"
            r"|counting_semaphore|binary_semaphore)"
            r"|memory_order_\w+"
            r"|bql_lock|bql_unlock|ScopedVmLock|RecursiveScopedVmLock"
            r"|synchronized|ReentrantLock|ReentrantReadWriteLock"
            r"|ReadWriteLock|CountDownLatch|AtomicBoolean|AtomicInteger"
            r"|AtomicLong|AtomicReference|Semaphore|BoundedSemaphore"
            r"|Volatile|Dispatchers\.(?:EDT|UI|IO|Default)"
            r"|CoroutineScope|SupervisorJob|throwIfCancellation"
            r"|CancellationException|DumbService|Disposer|Disposable"
            r"|runWriteAction|runReadAction|invokeLater|ModalityState"
            r"|threading\.(?:Lock|RLock|Condition|Event|Semaphore"
            r"|BoundedSemaphore|Thread)"
            r"|asyncio\.(?:Lock|Event|Queue|Task|Semaphore|Condition"
            r"|create_task|to_thread)"
            r"|fcntl\.flock|msvcrt\.locking|LOCK_EX|LOCK_NB|O_CLOEXEC"
            r"|SessionExecutionLease|PendingWorkflowLaunchLease"
            r"|sync\.(?:Mutex|RWMutex|WaitGroup|Cond|Once|Pool)"
            r"|atomic\.(?:Add|Load|Store|Swap|CompareAndSwap|Int|Uint"
            r"|Bool|Pointer)"
            r"|tokio::sync|RwLock|Condvar|AtomicBool|AtomicUsize"
            r"|AtomicI64|AtomicU64)\b"
            r"|@(?:UiThread|WorkerThread|AnyThread|MainThread|GuardedBy"
            r"|Volatile)\b"
            r"|\bwithLock\s*[\({]"),
    ),
    (
        "timer_callback_reactor",
        re.compile(
            r"(?:->|\.)(?:Post|PostAndWait|PostWithOptions|ScheduleDelayed"
            r"|ScheduleRepeating|CreateTimer)\s*\("
            r"|\b(?:AddCallback|RemoveCallback|MakeScopedCallback"
            r"|AddWatchedLooper|RemoveWatchedLooper)\s*\("
            r"|\bdelete\s+this\b|\b(?:shared_from_this|weak_from_this)\s*\("
            r"|\b(?:ServerBidiReactor|ClientBidiReactor|ServerUnaryReactor"
            r"|ServerWriteReactor|ServerReadReactor|ClientReadReactor"
            r"|ClientWriteReactor|StartRead|StartWrite|StartWriteAndFinish"
            r"|OnDone|OnCancel|OnReadDone|OnWriteDone|TryCancel)\b"
            r"|\b(?:Promise\.race|setTimeout|clearTimeout|setInterval"
            r"|clearInterval|AbortController|AbortSignal|startPromise"
            r"|stopPromise|cancellingStartPromise|flagSecureMonitor)\b"),
    ),
    (
        "epoch_lease_staleness",
        re.compile(r"\b(?:epoch|sessionEpoch|session_epoch|generation"
                   r"|resetGeneration|reset_generation|lifecycleTicket"
                   r"|nextLifecycleTicket|latestStopTicket|watermark"
                   r"|last_continued_watermark|lease|is_stale|stale_"
                   r"|closed_|disposed_|cancelled_|canceled_|in_flight"
                   r"|mtime_ns|version_stamp)\b"),
    ),
    (
        "wire_codec_cursor",
        re.compile(
            r"\b(?:readVarint|writeVarint|readInt32|writeInt32"
            r"|readFloat|writeFloat|Base128|LEB128|ChunkQueue"
            r"|bufferedBytes|buffered_bytes|MAX_CONTROL_BUFFER_BYTES"
            r"|headerBytes|totalConsumedBytes|skippedMarker|SkippedInBuffer"
            r"|ntohl|htonl|ntohs|htons|le32toh|be32toh)\b"
            r"|\bstruct\.(?:pack|unpack)\b"
            r"|<<=|>>=|>>>=|&=|\|=|\^="
            r"|(?:&|\|)\s*0x[0-9a-fA-F]+"
            r"|>>>"),
    ),
)

_WORKFLOW_YAML_RING1_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*-?\s*(?:steps|next|on_failure|on_success|max_retries|retry"
    r"|timeout|state|status|transitions|guard|lock|lease|call_stack)\s*:"
    r"|\bSTATE-")

_STREAM_LINE_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:D?LOG|VLOG|PLOG|QLOG|SYSLOG|std::(?:cout|cerr|clog)"
    r"|ostream|ostringstream|stringstream)\b"
    r"|\boperator\s*<<"
    r"|^\s*(?:out|os|ss|oss|stream|err)\s*<<")
_GO_CHAN_OR_GOROUTINE_RE: Final[re.Pattern[str]] = re.compile(
    r"<-|\bgo\s+[A-Za-z_]\w*\s*\(|\bselect\s*\{")

CONTROL_FLOW_KEYWORDS_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:if|else|elif|switch|case|default|for|while|do|try|catch"
    r"|except|finally|return|break|continue|throw|raise|when|match"
    r"|select|defer|goto)\b")
_RING2_MEMBER_MUTATION_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:(?:self|this)\.[A-Za-z_]\w*|this\s*->\s*[A-Za-z_]\w*"
    r"|m_[A-Za-z_]\w*|[a-z][A-Za-z0-9]*_|m[A-Z][A-Za-z0-9]*)"
    r"\s*(?:\+\+|--|\+=|-=|\*=|/=|&=|\|=|\^=|=(?!=))"
    r"|(?:->|\.)(?:reset|clear|close|release|destroy|cancel|abort"
    r"|consume|skip|enqueue|dequeue)\s*\(")
_RING2_IMPORT_PREPROC_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*(?:#|%:)\s*(?:include|define|undef|if|ifdef|ifndef|elif)\b"
    r"|^\s*(?:import|from\s+\S+\s+import|use\s+\S+)\b"
    r"|\brequire\s*\(")

_IMPORT_OR_PREPROC_FALLBACKS: Final[frozenset[NormalizationFallbackReason]] = (
    frozenset({
        NormalizationFallbackReason.IMPORT_EXPANSION,
        NormalizationFallbackReason.IMPORT_BINDING_CHANGED,
        NormalizationFallbackReason.SIDE_EFFECT_IMPORT_DELTA,
        NormalizationFallbackReason.PREPROCESSOR_OR_INCLUDE_DELTA,
    }))

_YAML_STRUCTURAL_FALLBACKS: Final[frozenset[NormalizationFallbackReason]] = (
    frozenset({
        NormalizationFallbackReason.INDENTATION_MISMATCH,
        NormalizationFallbackReason.TAB_INDENTATION,
        NormalizationFallbackReason.BLOCK_SCALAR_UNSAFE,
        NormalizationFallbackReason.FLOW_COLLECTION_DELTA,
        NormalizationFallbackReason.YAML_ANCHOR_OR_ALIAS_DELTA,
        NormalizationFallbackReason.YAML_DOCUMENT_MARKER_DELTA,
    }))


def _has_bitwise_left_shift(line: str) -> bool:
    if "<<" not in line or "<<=" in line:
        return False
    if _STREAM_LINE_RE.search(line):
        return False
    return True


def _has_bitwise_right_shift(line: str) -> bool:
    """Detects `>>` shift while ignoring nested generic/template closings."""
    # `>>=` and `>>>` are matched by `_RING1_PATTERNS` (`wire_codec_cursor`);
    # skip here so template-closing `>>` disambiguation stays unambiguous.
    if ">>" not in line or ">>=" in line or ">>>" in line:
        return False
    angle_depth = 0
    i = 0
    n = len(line)
    while i < n:
        two = line[i:i + 2]
        if two in ("->", "=>", "<=", ">=", "<<"):
            i += 2
            continue
        if two in ("&&", "||", "==", "!="):
            angle_depth = 0
            i += 2
            continue
        if two == ">>":
            if angle_depth >= 2:
                angle_depth -= 2
                i += 2
                continue
            return True
        ch = line[i]
        if ch == ";":
            angle_depth = 0
        elif ch == "<":
            angle_depth += 1
        elif ch == ">" and angle_depth > 0:
            angle_depth -= 1
        i += 1
    return False


def detect_ring1_signals_in_line(
    line: str,
    *,
    is_workflow: bool = False,
    is_go: bool = False,
) -> tuple[str, ...]:
    """Returns Ring-1 signal tags matched on a single non-comment code line."""
    if not line.strip():
        return ()
    hits: list[str] = []
    if is_workflow and _WORKFLOW_YAML_RING1_RE.search(line):
        hits.append("workflow_transition")
    for label, pattern in _RING1_PATTERNS:
        if pattern.search(line):
            hits.append(label)
    if _has_bitwise_left_shift(line) or _has_bitwise_right_shift(line):
        if "wire_codec_cursor" not in hits:
            hits.append("wire_codec_cursor")
    if is_go and _GO_CHAN_OR_GOROUTINE_RE.search(line):
        hits.append("go_concurrency")
    return tuple(hits)


def detect_ring1_signals(
    line_map: Mapping[int, str] | None,
    target_lines: Iterable[int] | None = None,
    *,
    rel_path: str = "",
    is_workflow: bool = False,
) -> tuple[str, ...]:
    """Collects ordered unique Ring-1 signal labels across `target_lines`."""
    if not line_map:
        return ()
    is_go = rel_path.lower().endswith(".go")
    lines_iter = (sorted(line_map.keys())
                  if target_lines is None else target_lines)
    seen: dict[str, None] = {}
    for ln in lines_iter:
        text = line_map.get(ln, "")
        for tag in detect_ring1_signals_in_line(text,
                                                is_workflow=is_workflow,
                                                is_go=is_go):
            seen.setdefault(tag, None)
    return tuple(seen.keys())


def detect_ring2_signals_in_line(
    line: str,
    *,
    is_workflow: bool = False,
) -> tuple[str, ...]:
    """Returns Ring-2 signal tags matched on a single non-comment code line."""
    if not line.strip():
        return ()
    if is_workflow:
        return ("workflow_structure",)
    hits: list[str] = []
    if CONTROL_FLOW_KEYWORDS_RE.search(line):
        hits.append("control_flow")
    if _RING2_MEMBER_MUTATION_RE.search(line):
        hits.append("member_mutation")
    if _RING2_IMPORT_PREPROC_RE.search(line):
        hits.append("import_or_preprocessor")
    return tuple(hits)


def detect_ring2_signals(
    line_map: Mapping[int, str] | None,
    target_lines: Iterable[int] | None = None,
    *,
    is_workflow: bool = False,
    fallback_reason: NormalizationFallbackReason | None = None,
) -> tuple[str, ...]:
    """Collects ordered unique Ring-2 signal labels across `target_lines`."""
    if line_map is None:
        return ()
    seen: dict[str, None] = {}
    if fallback_reason in _IMPORT_OR_PREPROC_FALLBACKS:
        seen.setdefault("import_or_preprocessor", None)
    if (not is_workflow and fallback_reason
            == NormalizationFallbackReason.INDENTATION_MISMATCH):
        seen.setdefault("indent_scope_shift", None)
    if is_workflow and fallback_reason in _YAML_STRUCTURAL_FALLBACKS:
        seen.setdefault("workflow_structure", None)
    lines_iter = (sorted(line_map.keys())
                  if target_lines is None else target_lines)
    for ln in lines_iter:
        text = line_map.get(ln, "")
        for tag in detect_ring2_signals_in_line(text, is_workflow=is_workflow):
            seen.setdefault(tag, None)
    return tuple(seen.keys())


__all__ = (
    "CONTROL_FLOW_KEYWORDS_RE",
    "detect_ring1_signals",
    "detect_ring1_signals_in_line",
    "detect_ring2_signals",
    "detect_ring2_signals_in_line",
)
