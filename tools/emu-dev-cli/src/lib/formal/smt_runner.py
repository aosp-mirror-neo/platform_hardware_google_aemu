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
"""`ProcessRunner` and `libz3.so.4` SMT-LIB2 solver driver (`SmtRunner`)."""

from __future__ import annotations

import math
import os
from pathlib import Path
import tempfile
from typing import Final

from core.errors import FormalGateError
from core.process import ProcessRunner, SubprocessRunner
from core.process_group import TIMEOUT_EXIT_CODE
from lib.formal.smt_libz3_adapter import LibZ3Adapter, LibZ3EvalResult
from lib.formal.smt_runner_flows import (
    execute_differential_pair,
    execute_equivalence_proof,
)
from lib.formal.smt_runner_types import (
    ALLOWED_SMT_VERDICTS,
    DEFAULT_SMT_TIMEOUT_SEC,
    STATUS_COUNTEREXAMPLE,
    STATUS_INCONCLUSIVE,
    STATUS_REJECTED,
    STATUS_VERIFIED,
    SmtDifferentialRunVerdict,
    SmtEquivalenceRunVerdict,
    SmtQueryOutcome,
    encode_smt_utf8,
    format_solver_preview,
    has_timeout_stdout_token,
    normalize_logic_for_cross_version,
    parse_smt_verdict_lines,
    scan_raw_solver_errors,
    validate_optional_uint_limit,
    validate_timeout_sec,
)
from lib.formal.smt_types import SmtDifferentialPair

__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)

__all__ = (
    "ALLOWED_SMT_VERDICTS",
    "DEFAULT_SMT_TIMEOUT_SEC",
    "LibZ3Adapter",
    "LibZ3EvalResult",
    "STATUS_COUNTEREXAMPLE",
    "STATUS_INCONCLUSIVE",
    "STATUS_REJECTED",
    "STATUS_VERIFIED",
    "SmtDifferentialRunVerdict",
    "SmtEquivalenceRunVerdict",
    "SmtQueryOutcome",
    "SmtRunner",
    "normalize_logic_for_cross_version",
    "parse_smt_verdict_lines",
)

_MAX_CLI_TIMEOUT_SEC: Final[int] = 0x7FFFFFFF


class SmtRunner:
    """Executes oracle-validated SMT-LIB2 scripts via `z3` CLI or `libz3`."""

    def __init__(
        self,
        *,
        process_runner: ProcessRunner | None = None,
        z3_bin: str | os.PathLike[str] | None = None,
        libz3_path: str | os.PathLike[str] | None = None,
        libz3_adapter: LibZ3Adapter | None = None,
        prefer_libz3: bool = False,
        default_timeout_sec: float = DEFAULT_SMT_TIMEOUT_SEC,
        memory_max_mb: int | None = None,
        rlimit: int | None = None,
        scratch_dir: str | os.PathLike[str] | None = None,
    ) -> None:
        self._default_timeout_sec = validate_timeout_sec(
            default_timeout_sec, name="default_timeout_sec")
        self._memory_max_mb = validate_optional_uint_limit(memory_max_mb,
                                                           name="memory_max_mb")
        self._rlimit = validate_optional_uint_limit(rlimit, name="rlimit")
        if z3_bin is not None:
            z3_s = os.fspath(z3_bin).strip()
            if not z3_s:
                raise FormalGateError(
                    "z3_bin must be a non-empty path.",
                    remediation="Provide a valid path to the z3 binary.",
                )
            self._z3_bin: str | None = z3_s
        else:
            self._z3_bin = None
        self._libz3 = libz3_adapter
        if self._libz3 is None and libz3_path is not None:
            self._libz3 = LibZ3Adapter(
                libz3_path,
                memory_max_mb=self._memory_max_mb,
                rlimit=self._rlimit,
            )
        self._prefer_libz3 = prefer_libz3
        self._process_runner = process_runner
        self._scratch_dir = (os.fspath(scratch_dir)
                             if scratch_dir is not None else None)

    @property
    def backend_name(self) -> str:
        """Returns active solver backend (`z3_cli`, `libz3`, `unconfigured`)."""
        if self._prefer_libz3 and self._libz3 is not None:
            return "libz3"
        if self._z3_bin is not None:
            return "z3_cli"
        if self._libz3 is not None:
            return "libz3"
        return "unconfigured"

    def _run_cli(
        self,
        payload: bytes,
        timeout_sec: float,
        expected_count: int,
        label: str,
    ) -> SmtQueryOutcome:
        assert self._z3_bin is not None
        runner = self._process_runner or SubprocessRunner()
        cli_sec = min(_MAX_CLI_TIMEOUT_SEC, max(1, math.ceil(timeout_sec)))
        args: list[str] = [self._z3_bin, "-smt2", f"-T:{cli_sec}"]
        if self._memory_max_mb is not None:
            args.append(f"-memory:{self._memory_max_mb}")
        if self._rlimit is not None:
            args.append(f"rlimit={self._rlimit}")
        if self._scratch_dir is not None:
            Path(self._scratch_dir).mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="emu_smt_",
                                         dir=self._scratch_dir) as tmpdir:
            script_path = Path(tmpdir) / "query.smt2"
            script_path.write_bytes(payload)
            result = runner.run([*args, os.fspath(script_path)],
                                cwd=tmpdir,
                                timeout_sec=timeout_sec,
                                check=False,
                                kill_process_group=True)
        if result.timed_out:
            return SmtQueryOutcome(label, "z3_cli", (), result.returncode, True,
                                   result.stdout, result.stderr,
                                   result.duration_sec)
        scan_raw_solver_errors(result.stdout, result.stderr, label=label)
        if has_timeout_stdout_token(result.stdout):
            return SmtQueryOutcome(label, "z3_cli", (), result.returncode, True,
                                   result.stdout, result.stderr,
                                   result.duration_sec)
        if result.returncode != 0:
            preview = format_solver_preview(result.stderr, result.stdout)
            detail_msg = f": {preview}" if preview else ""
            raise FormalGateError(
                f"z3 exited with code {result.returncode} on {label} "
                f"({self._z3_bin}){detail_msg}",
                remediation="Check z3 binary path and stderr diagnostics.",
                details={
                    "label": label,
                    "returncode": result.returncode,
                    "z3_bin": self._z3_bin,
                })
        verdicts = parse_smt_verdict_lines(result.stdout,
                                           result.stderr,
                                           expected_count=expected_count,
                                           label=label)
        return SmtQueryOutcome(label, "z3_cli", verdicts, result.returncode,
                               False, result.stdout, result.stderr,
                               result.duration_sec)

    def _run_libz3(
        self,
        script_text: str,
        timeout_sec: float,
        expected_count: int,
        label: str,
    ) -> SmtQueryOutcome:
        assert self._libz3 is not None
        res = self._libz3.evaluate(script_text,
                                   timeout_sec=timeout_sec,
                                   label=label)
        if res.timed_out:
            return SmtQueryOutcome(label, "libz3", (), TIMEOUT_EXIT_CODE, True,
                                   res.stdout, res.stderr, res.duration_sec,
                                   res.error_codes)
        scan_raw_solver_errors(res.stdout, res.stderr, label=label)
        if has_timeout_stdout_token(res.stdout):
            return SmtQueryOutcome(label, "libz3", (), TIMEOUT_EXIT_CODE, True,
                                   res.stdout, res.stderr, res.duration_sec,
                                   res.error_codes)
        if res.error_codes:
            preview = format_solver_preview(res.stderr, res.stdout)
            detail_msg = f": {preview}" if preview else ""
            raise FormalGateError(
                f"libz3 reported error code(s) {res.error_codes} on "
                f"{label}{detail_msg}",
                remediation="Inspect SMT-LIB2 syntax and type annotations.",
                details={
                    "label": label,
                    "error_codes": list(res.error_codes)
                })
        verdicts = parse_smt_verdict_lines(res.stdout,
                                           res.stderr,
                                           expected_count=expected_count,
                                           label=label)
        return SmtQueryOutcome(label, "libz3", verdicts, 0, False, res.stdout,
                               res.stderr, res.duration_sec, res.error_codes)

    def evaluate_query(
        self,
        script_text: str,
        *,
        expected_count: int,
        timeout_sec: float | None = None,
        label: str = "<smt>",
    ) -> SmtQueryOutcome:
        """Executes a raw SMT-LIB2 script and enforces exact line count."""
        payload = encode_smt_utf8(script_text, label=label)
        timeout = (self._default_timeout_sec
                   if timeout_sec is None else validate_timeout_sec(
                       timeout_sec, name="timeout_sec", label=label))
        backend = self.backend_name
        if backend == "unconfigured":
            raise FormalGateError(
                "SmtRunner requires either `z3_bin` or `libz3_path`.",
                remediation="Pass z3_bin or libz3_path into SmtRunner(...).")
        if backend == "libz3":
            return self._run_libz3(script_text, timeout, expected_count, label)
        return self._run_cli(payload, timeout, expected_count, label)

    def run_differential_pair(
        self,
        pair: SmtDifferentialPair,
        *,
        timeout_sec: float | None = None,
        strict: bool = True,
    ) -> SmtDifferentialRunVerdict:
        """Validates and executes a differential `Buggy`/`Fixed` SMT pair."""
        return execute_differential_pair(
            pair,
            backend=self.backend_name,
            eval_fn=lambda src, cnt, lbl: self.evaluate_query(
                src, expected_count=cnt, timeout_sec=timeout_sec, label=lbl),
            strict=strict,
        )

    def run_equivalence_proof(
        self,
        source: str,
        *,
        old_step_fn: str = "old_step",
        new_step_fn: str = "new_step",
        old_post_var: str | None = None,
        new_post_var: str | None = None,
        success_ctor: str | None = None,
        timeout_sec: float | None = None,
        label: str = "Equiv.smt2",
        strict: bool = True,
    ) -> SmtEquivalenceRunVerdict:
        """Validates and executes an `equivalence_proof` SMT-LIB2 script."""
        return execute_equivalence_proof(
            source,
            backend=self.backend_name,
            eval_fn=lambda src, cnt, lbl: self.evaluate_query(
                src, expected_count=cnt, timeout_sec=timeout_sec, label=lbl),
            old_step_fn=old_step_fn,
            new_step_fn=new_step_fn,
            old_post_var=old_post_var,
            new_post_var=new_post_var,
            success_ctor=success_ctor,
            label=label,
            strict=strict,
        )
