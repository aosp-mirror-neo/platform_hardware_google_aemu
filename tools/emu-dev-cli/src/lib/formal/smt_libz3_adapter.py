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
"""`ctypes` adapter for in-process `libz3.so.4` SMT-LIB2 evaluation."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
import ctypes
from dataclasses import dataclass
import os
import threading
import time
from typing import Any, Final

from core.errors import FormalGateError
from lib.formal.smt_runner_types import (
    MAX_UINT32_PARAM,
    encode_smt_utf8,
    validate_optional_uint_limit,
    validate_timeout_sec,
)

__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)

_ERR_CB_TYPE: Any = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_int)
# Serializes Z3 global `gparams` mutations (`memory_max_size` / `rlimit`)
# alongside `Z3_eval_smtlib2_string` in the same process.
_GLOBAL_PARAM_LOCK: Final[threading.Lock] = threading.Lock()

_REQUIRED_SYMBOLS: Final[tuple[str, ...]] = (
    "Z3_mk_config",
    "Z3_del_config",
    "Z3_set_param_value",
    "Z3_mk_context",
    "Z3_del_context",
    "Z3_interrupt",
    "Z3_set_error_handler",
    "Z3_get_error_code",
    "Z3_get_error_msg",
    "Z3_eval_smtlib2_string",
)


@dataclass(frozen=True)
class LibZ3EvalResult:
    """Immutable raw outcome from a `libz3.so.4` `Z3_eval_smtlib2_string`."""

    stdout: str
    stderr: str
    error_codes: tuple[int, ...]
    timed_out: bool
    duration_sec: float
    version: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "error_codes", tuple(self.error_codes))


def _configure_library(lib: Any, lib_path: str) -> None:
    """Binds C `argtypes`/`restype` prototypes on a loaded Z3 CDLL handle."""
    missing = [s for s in _REQUIRED_SYMBOLS if not hasattr(lib, s)]
    if missing:
        raise FormalGateError(
            f"Shared library {lib_path!r} is missing Z3 symbols: "
            f"{', '.join(missing)}.",
            remediation="Provide a compatible libz3.so.4 or z3 binary.",
            details={
                "libz3_path": lib_path,
                "missing": missing
            },
        )
    lib.Z3_mk_config.argtypes = []
    lib.Z3_mk_config.restype = ctypes.c_void_p
    lib.Z3_del_config.argtypes = [ctypes.c_void_p]
    lib.Z3_del_config.restype = None
    lib.Z3_set_param_value.argtypes = [
        ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p
    ]
    lib.Z3_set_param_value.restype = None
    lib.Z3_mk_context.argtypes = [ctypes.c_void_p]
    lib.Z3_mk_context.restype = ctypes.c_void_p
    lib.Z3_del_context.argtypes = [ctypes.c_void_p]
    lib.Z3_del_context.restype = None
    lib.Z3_interrupt.argtypes = [ctypes.c_void_p]
    lib.Z3_interrupt.restype = None
    lib.Z3_set_error_handler.argtypes = [ctypes.c_void_p, _ERR_CB_TYPE]
    lib.Z3_set_error_handler.restype = None
    lib.Z3_get_error_code.argtypes = [ctypes.c_void_p]
    lib.Z3_get_error_code.restype = ctypes.c_int
    lib.Z3_get_error_msg.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.Z3_get_error_msg.restype = ctypes.c_char_p
    lib.Z3_eval_smtlib2_string.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
    lib.Z3_eval_smtlib2_string.restype = ctypes.c_char_p
    if hasattr(lib, "Z3_global_param_set"):
        lib.Z3_global_param_set.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
        lib.Z3_global_param_set.restype = None
    if hasattr(lib, "Z3_global_param_get"):
        lib.Z3_global_param_get.argtypes = [
            ctypes.c_char_p,
            ctypes.POINTER(ctypes.c_char_p),
        ]
        lib.Z3_global_param_get.restype = ctypes.c_bool
    if hasattr(lib, "Z3_get_version"):
        lib.Z3_get_version.argtypes = [
            ctypes.POINTER(ctypes.c_uint),
            ctypes.POINTER(ctypes.c_uint),
            ctypes.POINTER(ctypes.c_uint),
            ctypes.POINTER(ctypes.c_uint),
        ]
        lib.Z3_get_version.restype = None


def _read_version(lib: Any) -> str:
    if not hasattr(lib, "Z3_get_version"):
        return "unknown"
    maj = ctypes.c_uint(0)
    minor = ctypes.c_uint(0)
    build = ctypes.c_uint(0)
    rev = ctypes.c_uint(0)
    lib.Z3_get_version(ctypes.byref(maj), ctypes.byref(minor),
                       ctypes.byref(build), ctypes.byref(rev))
    return f"{maj.value}.{minor.value}.{build.value}.{rev.value}"


def _decode_cstr(raw: bytes | str | None) -> str:
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return str(raw)


def _read_global_param(lib: Any, key: bytes) -> bytes:
    if not hasattr(lib, "Z3_global_param_get"):
        return b"0"
    out = ctypes.c_char_p()
    if lib.Z3_global_param_get(key,
                               ctypes.byref(out)) and out.value is not None:
        return bytes(out.value)
    return b"0"


@contextmanager
def _scoped_global_params(
    lib: Any,
    *,
    memory_max_mb: int | None,
    rlimit: int | None,
) -> Iterator[None]:
    """Saves, applies, and restores Z3 global `gparams` under a module lock."""
    updates: list[tuple[bytes, bytes]] = []
    if memory_max_mb is not None:
        updates.append((b"memory_max_size", str(memory_max_mb).encode("ascii")))
    if rlimit is not None:
        updates.append((b"rlimit", str(rlimit).encode("ascii")))
    with _GLOBAL_PARAM_LOCK:
        saved: list[tuple[bytes, bytes]] = []
        try:
            if updates and hasattr(lib, "Z3_global_param_set"):
                for key, val in updates:
                    saved.append((key, _read_global_param(lib, key)))
                    lib.Z3_global_param_set(key, val)
            yield
        finally:
            for key, prev in reversed(saved):
                lib.Z3_global_param_set(key, prev)


def _create_context(
    lib: Any,
    *,
    timeout_ms: int,
    rlimit: int | None,
    label: str,
    lib_path: str,
) -> Any:
    cfg = lib.Z3_mk_config()
    if not cfg:
        raise FormalGateError(
            f"libz3 failed to allocate Z3_config for {label}.",
            remediation="Verify host memory availability and libz3 state.",
            details={
                "label": label,
                "libz3_path": lib_path
            },
        )
    try:
        lib.Z3_set_param_value(cfg, b"timeout", str(timeout_ms).encode("ascii"))
        if rlimit is not None:
            lib.Z3_set_param_value(cfg, b"rlimit", str(rlimit).encode("ascii"))
        ctx = lib.Z3_mk_context(cfg)
    finally:
        lib.Z3_del_config(cfg)
    if not ctx:
        raise FormalGateError(
            f"libz3 failed to allocate Z3_context for {label}.",
            remediation="Verify host memory availability and libz3 state.",
            details={
                "label": label,
                "libz3_path": lib_path
            },
        )
    return ctx


def _collect_error_messages(
    lib: Any,
    ctx: Any,
    callback_errors: list[int],
) -> tuple[tuple[int, ...], str]:
    final_code = int(lib.Z3_get_error_code(ctx))
    all_codes = list(callback_errors)
    if final_code != 0 and final_code not in all_codes:
        all_codes.append(final_code)
    err_msgs: list[str] = []
    for code in all_codes:
        msg = _decode_cstr(lib.Z3_get_error_msg(ctx, code))
        if msg:
            err_msgs.append(f"Z3 error {code}: {msg}")
    return tuple(all_codes), "\n".join(err_msgs)


def _start_interrupt_timer(
    lib: Any,
    ctx: Any,
    *,
    timeout_sec: float,
    ctx_lock: threading.Lock,
    ctx_alive: list[bool],
    interrupted: list[bool],
) -> threading.Timer:

    def _on_timeout() -> None:
        with ctx_lock:
            if ctx_alive[0]:
                interrupted[0] = True
                lib.Z3_interrupt(ctx)

    timer = threading.Timer(timeout_sec, _on_timeout)
    timer.daemon = True
    timer.start()
    return timer


class LibZ3Adapter:
    """Resource-safe `ctypes` wrapper around `libz3.so.4`.

    Pins the `Z3_error_handler` `CFUNCTYPE` callback until after
    `Z3_del_context(ctx)`, guards `Z3_interrupt(ctx)` with a lock so timer
    cancellation never races context destruction, and immediately wraps
    allocated `Z3_config` and `Z3_context` handles in `try/finally`.
    """

    def __init__(
        self,
        libz3_path: str | os.PathLike[str],
        *,
        cdll_loader: Callable[[str], Any] | None = None,
        memory_max_mb: int | None = None,
        rlimit: int | None = None,
    ) -> None:
        raw_path = os.fspath(libz3_path).strip()
        if not raw_path:
            raise FormalGateError(
                "libz3_path must be a non-empty path.",
                remediation="Provide a valid path to libz3.so.4.",
            )
        self._path = raw_path
        self._loader = cdll_loader or ctypes.CDLL
        self._memory_max_mb = validate_optional_uint_limit(memory_max_mb,
                                                           name="memory_max_mb",
                                                           label=self._path)
        self._rlimit = validate_optional_uint_limit(rlimit,
                                                    name="rlimit",
                                                    label=self._path)
        self._lib: Any | None = None
        self._version: str = "unknown"
        self._init_lock = threading.Lock()

    @property
    def library_path(self) -> str:
        """Returns the configured path to `libz3.so.4`."""
        return self._path

    def _ensure_loaded(self) -> Any:
        with self._init_lock:
            if self._lib is not None:
                return self._lib
            try:
                handle = self._loader(self._path)
            except OSError as exc:
                raise FormalGateError(
                    f"Failed to load libz3 shared library {self._path!r}: "
                    f"{exc}",
                    remediation=(
                        "Verify the libz3 path passed to SmtRunner exists and "
                        "matches the host architecture."),
                    details={"libz3_path": self._path},
                    cause=exc,
                ) from exc
            _configure_library(handle, self._path)
            self._version = _read_version(handle)
            self._lib = handle
            return handle

    def evaluate(
        self,
        script_text: str,
        *,
        timeout_sec: float,
        label: str = "<smt>",
    ) -> LibZ3EvalResult:
        """Evaluates `script_text` in a fresh isolated `Z3_context`."""
        payload = encode_smt_utf8(script_text, label=label)
        valid_timeout = validate_timeout_sec(timeout_sec,
                                             name="timeout_sec",
                                             label=label)
        timeout_ms = min(MAX_UINT32_PARAM, max(1, int(valid_timeout * 1000)))
        lib = self._ensure_loaded()
        start = time.monotonic()
        with _scoped_global_params(lib,
                                   memory_max_mb=self._memory_max_mb,
                                   rlimit=self._rlimit):
            ctx = _create_context(
                lib,
                timeout_ms=timeout_ms,
                rlimit=self._rlimit,
                label=label,
                lib_path=self._path,
            )
            ctx_lock = threading.Lock()
            ctx_alive = [True]
            interrupted = [False]
            callback_errors: list[int] = []
            # Pin the CFUNCTYPE callback until after `Z3_del_context`.
            err_cb: Any = _ERR_CB_TYPE(
                lambda _c, code: callback_errors.append(int(code)))
            timer: threading.Timer | None = None
            try:
                lib.Z3_set_error_handler(ctx, err_cb)
                timer = _start_interrupt_timer(
                    lib,
                    ctx,
                    timeout_sec=valid_timeout,
                    ctx_lock=ctx_lock,
                    ctx_alive=ctx_alive,
                    interrupted=interrupted,
                )
                raw_out = _decode_cstr(lib.Z3_eval_smtlib2_string(ctx, payload))
                all_codes, stderr = _collect_error_messages(
                    lib, ctx, callback_errors)
            finally:
                if timer is not None:
                    timer.cancel()
                with ctx_lock:
                    ctx_alive[0] = False
                    lib.Z3_del_context(ctx)
                # Keep `err_cb` alive past `Z3_del_context` so GC cannot race C.
                _ = err_cb
        return LibZ3EvalResult(
            stdout=raw_out,
            stderr=stderr,
            error_codes=all_codes,
            timed_out=interrupted[0],
            duration_sec=time.monotonic() - start,
            version=self._version,
        )
