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
"""Focused tests for `test-driven-bug-fixer` RED/GREEN integration & I/O."""

from __future__ import annotations

import errno
import io
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from core.process import FakeProcessRunner
from lib.formal.red_green import (
    FailureKind,
    RedGreenPhase,
    RedGreenStatus,
    RedGreenVerdict,
    RunnerKind,
)
from testlib import TempGitRepo
from workflows.core.yaml_runner import (
    init_workflow_session,
    load_state_yaml,
    save_state_yaml,
)
from workflows.test_driven_bug_fixer import detect_env
from workflows.test_driven_bug_fixer import target_utils
from workflows.test_driven_bug_fixer import verdict_io
from workflows.test_driven_bug_fixer.verify_compile import (
    MAX_TEST_TARGET_BYTES,
    _build_shell_cmd,
    format_verdict_summary,
    main as verify_compile_main,
    parse_test_command,
    read_test_target_file,
    verify_compile,
)

_TESTS_DIR = Path(__file__).resolve().parent
_EMU_DEV_CLI_DIR = _TESTS_DIR.parent
_SRC_DIR = _EMU_DEV_CLI_DIR / "src"
_WORKFLOW_DIR = _EMU_DEV_CLI_DIR / "workflows" / "test_driven_bug_fixer"
_WORKFLOW_YAML = _WORKFLOW_DIR / "workflow.yaml"
_DETECT_ENV_PY = _WORKFLOW_DIR / "detect_env.py"
_VERIFY_COMPILE_PY = _WORKFLOW_DIR / "verify_compile.py"
_YAML_RUNNER_PY = _EMU_DEV_CLI_DIR / "workflows" / "core" / "yaml_runner.py"


def _quote_executable(exe: str) -> str:
    """Quotes `sys.executable` safely for both POSIX and Windows command lines."""
    if os.name == "nt":
        return f'"{exe}"' if any(c.isspace() for c in exe) else exe
    return shlex.quote(exe)


def _sample_verdict(
    *,
    phase: RedGreenPhase = RedGreenPhase.GREEN,
    status: RedGreenStatus = RedGreenStatus.UNEXPECTED_FAIL,
    passed: bool = False,
    returncode: int | None = 1,
    failure_kind: FailureKind | None = FailureKind.ASSERTION_FAILURE,
    stdout_excerpt: str = "",
    stderr_excerpt: str = "",
    evidence_lines: tuple[str, ...] = (),
    remediation: str = "",
    summary: str = "sample verdict",
) -> RedGreenVerdict:
    return RedGreenVerdict(
        phase=phase,
        status=status,
        passed=passed,
        runner_kind=RunnerKind.PYTEST,
        original_argv=("pytest", "t.py"),
        effective_argv=("pytest", "t.py"),
        returncode=returncode,
        failure_kind=failure_kind,
        evidence_lines=evidence_lines,
        stdout_excerpt=stdout_excerpt,
        stderr_excerpt=stderr_excerpt,
        remediation=remediation,
        summary=summary,
    )


class DetectEnvTestTargetSeedTest(unittest.TestCase):
    """Covers `detect_env.seed_test_target_file` and `--target test-target-file`."""

    def test_empty_test_cmd_returns_path_without_creating_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_dir = Path(tmpdir) / "cache_测试_🚀"
            cache_dir.mkdir()
            target = detect_env.seed_test_target_file(cache_dir, "abc12345", "")
            self.assertEqual(
                target, cache_dir.resolve() / "test_target_abc12345.txt"
            )
            self.assertFalse(target.exists())

    def test_seed_writes_atomic_lf_0600_utf8_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_dir = Path(tmpdir) / "cache_测试_🚀"
            cache_dir.mkdir()
            seeded = detect_env.seed_test_target_file(
                cache_dir,
                "abc12345",
                "  bazel test --test_output=errors //pkg:测试_🚀  ",
            )
            self.assertTrue(seeded.is_file())
            raw = seeded.read_bytes()
            self.assertEqual(
                raw,
                "bazel test --test_output=errors //pkg:测试_🚀\n".encode("utf-8"),
            )
            self.assertNotIn(b"\r\n", raw)
            if os.name == "posix":
                self.assertEqual(seeded.stat().st_mode & 0o777, 0o600)

    def test_roundtrip_exact_max_bytes_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_dir = Path(tmpdir)
            # 4095 ASCII bytes + trailing LF == exact MAX_TEST_TARGET_BYTES (4096).
            max_ascii = "a" * (MAX_TEST_TARGET_BYTES - 1)
            seeded = detect_env.seed_test_target_file(
                cache_dir, "bound1", max_ascii
            )
            self.assertEqual(seeded.stat().st_size, MAX_TEST_TARGET_BYTES)
            loaded, err = read_test_target_file(seeded)
            self.assertIsNone(err)
            self.assertEqual(loaded, max_ascii)
            tokens, parse_err = parse_test_command(loaded or "")
            self.assertIsNone(parse_err)
            self.assertEqual(tokens, (max_ascii,))

            # Multi-byte UTF-8 exact boundary: "测" is 3 bytes + 4092 ASCII + "\n" = 4096.
            utf8_cmd = "测" + "b" * (MAX_TEST_TARGET_BYTES - 4)
            seeded_u = detect_env.seed_test_target_file(
                cache_dir, "boundu", utf8_cmd
            )
            self.assertEqual(seeded_u.stat().st_size, MAX_TEST_TARGET_BYTES)
            loaded_u, err_u = read_test_target_file(seeded_u)
            self.assertIsNone(err_u)
            self.assertEqual(loaded_u, utf8_cmd)

            # 4096 ASCII bytes + trailing LF == 4097 bytes -> must reject!
            with self.assertRaises(ValueError):
                detect_env.seed_test_target_file(
                    cache_dir, "over1", "a" * MAX_TEST_TARGET_BYTES
                )

    def test_size_check_precedes_shlex_tokenization(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            oversized = "pytest " + ("x" * MAX_TEST_TARGET_BYTES)
            with mock.patch.object(
                target_utils,
                "split_cmd_tokens",
                side_effect=AssertionError("tokenizer should not run"),
            ):
                with self.assertRaises(ValueError):
                    detect_env.seed_test_target_file(tmpdir, "big1", oversized)

    def test_rejects_bad_state_ids_and_cache_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            for bad_id in (
                "",
                "../escape",
                "a/b",
                "a\\b",
                "bad id",
                "bad\nid",
                "bad\rid",
                "bad\x00id",
                "x" * 65,
            ):
                with self.subTest(bad_id=repr(bad_id)):
                    with self.assertRaises(ValueError) as ctx:
                        detect_env.resolve_test_target_path(tmpdir, bad_id)
                    msg = str(ctx.exception)
                    self.assertIn("state-id", msg)
                    self.assertIn("[A-Za-z0-9_-]{1,64}", msg)
            for bad_dir in (
                "",
                "   ",
                "/tmp/bad\x00dir",
                "/tmp/bad\ndir",
                "/tmp/bad\rdir",
            ):
                with self.subTest(bad_dir=repr(bad_dir)):
                    with self.assertRaises(ValueError) as ctx:
                        detect_env.resolve_test_target_path(bad_dir, "abc12345")
                    msg = str(ctx.exception)
                    self.assertIn("cache-dir", msg)
                    self.assertNotIn("[A-Za-z0-9_-]{1,64}", msg)

    def test_rejects_unexpanded_placeholder_cache_dir_without_mkdir(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            old_cwd = os.getcwd()
            os.chdir(base)
            try:
                for tok in (
                    "{cache-dir}",
                    "  {cache-dir}  ",
                    "{custom.cache_dir}",
                    Path("{cache-dir}"),
                ):
                    with self.subTest(tok=tok):
                        with self.assertRaises(ValueError) as ctx:
                            detect_env.seed_test_target_file(
                                tok, "abc123", "pytest a.py"
                            )
                        msg = str(ctx.exception).lower()
                        self.assertIn("placeholder", msg)
                        self.assertIn("cache-dir", msg)
                self.assertEqual(list(base.iterdir()), [])
            finally:
                os.chdir(old_cwd)

    def test_shared_target_utils_is_stdlib_only(self) -> None:
        self.assertEqual(
            detect_env.MAX_TEST_TARGET_BYTES,
            target_utils.MAX_TEST_TARGET_BYTES,
        )
        self.assertEqual(
            verdict_io.MAX_TEST_TARGET_BYTES,
            target_utils.MAX_TEST_TARGET_BYTES,
        )
        src_text = (_WORKFLOW_DIR / "target_utils.py").read_text(
            encoding="utf-8"
        )
        for forbidden in ("from core", "from lib", "import core", "import lib"):
            self.assertNotIn(forbidden, src_text)

    def test_rejects_symlinks_and_directories(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_dir = Path(tmpdir)
            outside = cache_dir / "outside.txt"
            outside.write_text("keep\n", encoding="utf-8")

            sym = cache_dir / "test_target_sym1.txt"
            os.symlink(outside, sym)
            with self.assertRaises(ValueError):
                detect_env.seed_test_target_file(cache_dir, "sym1", "pytest a.py")
            self.assertEqual(outside.read_text(encoding="utf-8"), "keep\n")

            dangling = cache_dir / "test_target_sym2.txt"
            os.symlink(cache_dir / "missing.txt", dangling)
            with self.assertRaises(ValueError):
                detect_env.seed_test_target_file(cache_dir, "sym2", "pytest a.py")

            (cache_dir / "test_target_dir1.txt").mkdir()
            with self.assertRaises(ValueError):
                detect_env.seed_test_target_file(cache_dir, "dir1", "pytest a.py")

    def test_rejects_invalid_and_shell_operator_commands(self) -> None:
        bad_cmds = (
            "cmd1\ncmd2",
            "cmd1\rcmd2",
            "pytest\x00a.py",
            "pytest \ud800",
            "pytest 'unclosed",
            "pytest ''",
            'pytest ""',
            "'   ' foo",
            '"  " bar',
            "pytest a.py && echo ok",
            "pytest a.py || echo ok",
            "pytest a.py ; rm -rf /",
            "pytest a.py | cat",
            "pytest a.py &",
            "pytest a.py > out.txt",
            "pytest a.py >> out.txt",
            "pytest a.py < in.txt",
            "pytest a.py << EOF",
            "{unexpanded-cmd}",
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            for bad_cmd in bad_cmds:
                with self.subTest(bad_cmd=repr(bad_cmd)):
                    with self.assertRaises(ValueError):
                        detect_env.seed_test_target_file(
                            tmpdir, "badcmd", bad_cmd
                        )

    def test_windows_backslashes_preserved_during_seeding(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            with mock.patch.object(
                target_utils, "_is_windows", return_value=True
            ):
                cmd = r'C:\Python311\python.exe -B -m unittest tests\unit_test.py'
                seeded = detect_env.seed_test_target_file(tmpdir, "win1", cmd)
                self.assertEqual(
                    seeded.read_text(encoding="utf-8"), cmd + "\n"
                )
                quoted = (
                    r'"C:\Program Files\Python311\python.exe" -m unittest '
                    r'--flag="a b" tests\unit_test.py'
                )
                seeded_q = detect_env.seed_test_target_file(
                    tmpdir, "win2", quoted
                )
                self.assertEqual(
                    seeded_q.read_text(encoding="utf-8"), quoted + "\n"
                )
                for bad in (r'pytest ""', r"pytest ''", r"pytest 'unclosed"):
                    with self.assertRaises(ValueError):
                        detect_env.seed_test_target_file(tmpdir, "winbad", bad)

    def test_seed_cleans_up_temp_file_when_target_replaced_with_symlink(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_dir = Path(tmpdir)
            outside = cache_dir / "outside.txt"
            outside.write_text("untouched\n", encoding="utf-8")
            target = cache_dir.resolve() / "test_target_race1.txt"
            calls = 0
            orig_lstat = os.lstat

            def _swap_before_replace(p):
                nonlocal calls
                if Path(p) == target:
                    calls += 1
                    if calls == 2:
                        os.symlink(outside, target)
                return orig_lstat(p)

            with mock.patch("os.lstat", side_effect=_swap_before_replace):
                with self.assertRaises(ValueError):
                    detect_env.seed_test_target_file(
                        cache_dir, "race1", "pytest a.py"
                    )
            leftovers = [
                p.name for p in cache_dir.iterdir() if p.name.startswith(".")
            ]
            self.assertEqual(leftovers, [])
            self.assertEqual(outside.read_text(encoding="utf-8"), "untouched\n")

    def test_standalone_cli_without_pythonpath_and_leading_dash_state_id(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
            res = subprocess.run(
                [
                    sys.executable,
                    str(_DETECT_ENV_PY),
                    "--target=test-target-file",
                    f"--cache-dir={tmpdir}",
                    "--state-id=-dash01",
                    "--test-cmd=python3 -m unittest test_demo.py",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
                env=env,
            )
            cli_path = Path(res.stdout.strip())
            self.assertEqual(cli_path.name, "test_target_-dash01.txt")
            self.assertEqual(
                cli_path.read_text(encoding="utf-8"),
                "python3 -m unittest test_demo.py\n",
            )

            # Error output must not echo secret tokens from --test-cmd.
            bad_res = subprocess.run(
                [
                    sys.executable,
                    str(_DETECT_ENV_PY),
                    "--target=test-target-file",
                    f"--cache-dir={tmpdir}",
                    "--state-id=cli0002",
                    "--test-cmd=pytest --token=super_secret_xyz 'unclosed",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
                env=env,
            )
            self.assertEqual(bad_res.returncode, 1)
            self.assertNotIn("super_secret_xyz", bad_res.stderr)


class VerdictIoSafetyAndParsingTest(unittest.TestCase):
    """Covers `verdict_io` / `verify_compile` parsing, reading, writing & summary."""

    def test_read_absent_and_valid_target_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            self.assertEqual(
                read_test_target_file(base / "missing.txt"), (None, None)
            )
            ok = base / "ok.txt"
            ok.write_bytes(b"  bazel test //pkg:target  \r\n")
            self.assertEqual(
                read_test_target_file(ok), ("bazel test //pkg:target", None)
            )
            exact = base / "exact.txt"
            payload = "a" * MAX_TEST_TARGET_BYTES
            exact.write_bytes(payload.encode("ascii"))
            self.assertEqual(read_test_target_file(exact), (payload, None))

    def test_read_rejects_malformed_and_unsafe_targets(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            empty = base / "empty.txt"
            empty.write_text("   \n\t\n", encoding="utf-8")
            self.assertIn("empty", (read_test_target_file(empty)[1] or "").lower())

            multi = base / "multi.txt"
            multi.write_text("pytest a.py\npytest b.py\n", encoding="utf-8")
            self.assertIn(
                "single-line", (read_test_target_file(multi)[1] or "").lower()
            )

            real = base / "real.txt"
            real.write_text("pytest a.py\n", encoding="utf-8")
            sym = base / "sym.txt"
            os.symlink(real, sym)
            self.assertIn("symlink", (read_test_target_file(sym)[1] or "").lower())

            dangling = base / "dangling.txt"
            os.symlink(base / "nope.txt", dangling)
            self.assertIn(
                "symlink", (read_test_target_file(dangling)[1] or "").lower()
            )

            subdir = base / "subdir"
            subdir.mkdir()
            self.assertIn(
                "regular file", (read_test_target_file(subdir)[1] or "").lower()
            )

            big = base / "big.txt"
            big.write_text("a" * (MAX_TEST_TARGET_BYTES + 1), encoding="utf-8")
            self.assertIn("exceeds", (read_test_target_file(big)[1] or "").lower())

            bad_utf8 = base / "bad_utf8.txt"
            bad_utf8.write_bytes(b"\xff\xfepytest")
            self.assertIn(
                "utf-8", (read_test_target_file(bad_utf8)[1] or "").lower()
            )

            nul = base / "nul.txt"
            nul.write_bytes(b"pytest\x00a.py")
            self.assertIn("nul", (read_test_target_file(nul)[1] or "").lower())

            val, err_p = read_test_target_file("bad\x00path")
            self.assertIsNone(val)
            self.assertIn("nul", (err_p or "").lower())

            val, err_ph = read_test_target_file("{typo-placeholder}")
            self.assertIsNone(val)
            self.assertIn("placeholder", (err_ph or "").lower())

    @unittest.skipUnless(
        os.name == "posix" and hasattr(os, "mkfifo"),
        "POSIX mkfifo required",
    )
    def test_read_rejects_fifo_without_blocking(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            fifo = Path(tmpdir) / "pipe.txt"
            os.mkfifo(fifo)
            # Pre-stat catches FIFO immediately.
            val, err = read_test_target_file(fifo)
            self.assertIsNone(val)
            self.assertIn("regular file", (err or "").lower())

            # Simulate TOCTOU race past `os.lstat` so `O_NONBLOCK` + `os.fstat`
            # exercises non-blocking FIFO open without hanging.
            reg = Path(tmpdir) / "reg.txt"
            reg.write_text("pytest a.py\n", encoding="utf-8")
            reg_stat = os.lstat(reg)
            orig_lstat = os.lstat

            def _racy_lstat(p):
                return reg_stat if Path(p) == fifo else orig_lstat(p)

            with mock.patch("os.lstat", side_effect=_racy_lstat):
                val2, err2 = read_test_target_file(fifo)
            self.assertIsNone(val2)
            self.assertIn("regular file", (err2 or "").lower())

    def test_read_maps_symlink_open_race_errnos(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            reg = Path(tmpdir) / "race.txt"
            reg.write_text("pytest a.py\n", encoding="utf-8")
            orig_open = os.open
            codes = [errno.ELOOP]
            for name in ("EMLINK", "EFTYPE"):
                code = getattr(errno, name, None)
                if isinstance(code, int) and code > 0:
                    codes.append(code)
            for code in codes:
                with self.subTest(errno_code=code):

                    def _fake_open(p, flags, *args, _c=code):
                        if Path(p) == reg:
                            raise OSError(_c, "symlink loop")
                        return orig_open(p, flags, *args)

                    with mock.patch("os.open", side_effect=_fake_open):
                        val, err = read_test_target_file(reg)
                    self.assertIsNone(val)
                    self.assertIn("symlink", (err or "").lower())

    def test_read_includes_o_binary_when_platform_exposes_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            reg = Path(tmpdir) / "bin.txt"
            reg.write_bytes(b"pytest a.py\n")
            seen_flags: list[int] = []
            orig_open = os.open

            def _spy_open(p, flags, *args):
                if Path(p) == reg:
                    seen_flags.append(flags)
                    return orig_open(p, flags & ~0x8000, *args)
                return orig_open(p, flags, *args)

            with (
                mock.patch.object(os, "O_BINARY", 0x8000, create=True),
                mock.patch("os.open", side_effect=_spy_open),
            ):
                val, err = read_test_target_file(reg)
            self.assertIsNone(err)
            self.assertEqual(val, "pytest a.py")
            self.assertTrue(seen_flags and (seen_flags[0] & 0x8000))

    def test_parse_test_command_rejects_bad_inputs_and_redacts_secrets(
        self,
    ) -> None:
        for bad_cmd in (
            "pytest 'unclosed --token=leak123",
            "pytest ''",
            'pytest ""',
            "'   ' foo",
            '"\t " bar',
            "bazel test //a:b && echo ok",
            "pytest a.py || echo ok",
            "pytest a.py ; rm -rf /",
            "pytest a.py | cat",
            "pytest a.py > out.txt",
            "pytest a.py\npytest b.py",
            "pytest\x00a.py",
            "pytest \ud800",
            "a" * (MAX_TEST_TARGET_BYTES + 1),
            "{unexpanded-cmd}",
        ):
            with self.subTest(bad_cmd=repr(bad_cmd)[:40]):
                toks, err = parse_test_command(bad_cmd)
                self.assertIsNone(toks)
                self.assertIsNotNone(err)
                self.assertNotIn("leak123", err or "")

        toks_op, err_op = parse_test_command("bazel test //a:b && echo ok")
        self.assertIsNone(toks_op)
        low_op = (err_op or "").lower()
        self.assertIn("shell operator '&&'", low_op)
        self.assertIn("shell=false", low_op)
        self.assertIn("single direct test command", low_op)
        self.assertIn("shell chaining or redirection", low_op)

    def test_windows_parsing_preserves_backslashes_and_quotes(self) -> None:
        with mock.patch("os.name", "nt"):
            toks, err = parse_test_command(
                r"C:\Python311\python.exe -B -m unittest tests\unit_test.py"
            )
            self.assertIsNone(err)
            self.assertEqual(
                toks,
                (
                    r"C:\Python311\python.exe",
                    "-B",
                    "-m",
                    "unittest",
                    r"tests\unit_test.py",
                ),
            )
            quoted, err_q = parse_test_command(
                r'"C:\Program Files\Python311\python.exe" --opt="a b" t\x.py'
            )
            self.assertIsNone(err_q)
            self.assertEqual(
                quoted,
                (
                    r"C:\Program Files\Python311\python.exe",
                    "--opt=a b",
                    r"t\x.py",
                ),
            )
            self.assertIsNone(parse_test_command(r'pytest ""')[0])
            self.assertIsNone(parse_test_command(r"pytest 'unclosed")[0])

            orig_exists = os.path.exists

            def _no_bash(p):
                return False if str(p) == "/bin/bash" else orig_exists(p)

            with mock.patch("os.path.exists", side_effect=_no_bash):
                self.assertEqual(
                    _build_shell_cmd(r"C:\Tools\build.exe --out=a\b"),
                    [r"C:\Tools\build.exe", r"--out=a\b"],
                )

    def test_write_verdict_file_long_basename_and_0600_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            verdict = _sample_verdict()
            long_name = ("v_" * 110) + ".json"  # 225 bytes; truncated prefix safe
            target = Path(tmpdir) / long_name
            self.assertIsNone(verdict_io.write_verdict_file(target, verdict))
            self.assertTrue(target.is_file())
            if os.name == "posix":
                self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            loaded = RedGreenVerdict.from_json(target.read_text(encoding="utf-8"))
            self.assertEqual(loaded.status, RedGreenStatus.UNEXPECTED_FAIL)

    def test_write_verdict_file_rejects_placeholders_and_os_errors(self) -> None:
        verdict = _sample_verdict()
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            old_cwd = os.getcwd()
            os.chdir(base)
            try:
                for tok in ("{red-verdict-file}", "{unknown-placeholder}"):
                    err = verdict_io.write_verdict_file(tok, verdict)
                    self.assertIn("placeholder", (err or "").lower())
                    self.assertFalse((base / tok).exists())
            finally:
                os.chdir(old_cwd)

            # Parent is a regular file -> lstat raises NotADirectoryError (`ENOTDIR`).
            file_parent = base / "regular_file"
            file_parent.write_text("x", encoding="utf-8")
            bad_out = file_parent / "v.json"
            err_parent = verdict_io.write_verdict_file(bad_out, verdict)
            self.assertIsNotNone(err_parent)
            self.assertTrue((err_parent or "").startswith("Error:"))
            self.assertIn(f"Cannot stat verdict output '{bad_out}':", err_parent or "")

            # Mocked lstat OSError names operation + target path and redacts secrets.
            stat_tgt = base / "secret_stat.json"
            orig_lstat = os.lstat

            def _eacces_lstat(p):
                if Path(p) == stat_tgt:
                    raise PermissionError(
                        errno.EACCES, "denied --token=secret_lstat_tok"
                    )
                return orig_lstat(p)

            with mock.patch("os.lstat", side_effect=_eacces_lstat):
                err_stat_fail = verdict_io.write_verdict_file(stat_tgt, verdict)
            self.assertIn(
                f"Cannot stat verdict output '{stat_tgt}':",
                err_stat_fail or "",
            )
            self.assertNotIn("secret_lstat_tok", err_stat_fail or "")

            # Directory at target path is refused cleanly.
            dir_tgt = base / "dir_target"
            dir_tgt.mkdir()
            err_dir = verdict_io.write_verdict_file(dir_tgt, verdict)
            self.assertIn("regular file", (err_dir or "").lower())

            # Unwritable parent directory caught cleanly (non-root POSIX).
            if os.name == "posix" and os.geteuid() != 0:
                ro_dir = base / "ro_dir"
                ro_dir.mkdir()
                ro_dir.chmod(0o555)
                try:
                    err_ro = verdict_io.write_verdict_file(
                        ro_dir / "v.json", verdict
                    )
                    self.assertIsNotNone(err_ro)
                    self.assertTrue((err_ro or "").startswith("Error:"))
                finally:
                    ro_dir.chmod(0o755)

    def test_write_verdict_file_cleans_up_temp_on_non_oserror(self) -> None:
        verdict = _sample_verdict()
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "verdict.json"
            with mock.patch(
                "os.replace", side_effect=RuntimeError("boom after write")
            ):
                with self.assertRaises(RuntimeError):
                    verdict_io.write_verdict_file(target, verdict)
            self.assertEqual(list(Path(tmpdir).iterdir()), [])

            # Failure inside `os.fdopen` must close raw `fd` and remove temp.
            closed_fds: list[int] = []
            orig_close = os.close

            def _spy_close(fd: int) -> None:
                closed_fds.append(fd)
                orig_close(fd)

            with (
                mock.patch("os.fdopen", side_effect=RuntimeError("fdopen fail")),
                mock.patch("os.close", side_effect=_spy_close),
            ):
                with self.assertRaises(RuntimeError):
                    verdict_io.write_verdict_file(target, verdict)
            self.assertEqual(len(closed_fds), 1)
            self.assertEqual(list(Path(tmpdir).iterdir()), [])

    def test_write_verdict_file_rechecks_non_regular_target_before_replace(
        self,
    ) -> None:
        verdict = _sample_verdict()
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            target = base / "verdict.json"
            dir_probe = base / "dir_probe"
            dir_probe.mkdir()
            calls = 0
            orig_lstat = os.lstat

            def _swap_to_dir(p):
                nonlocal calls
                if Path(p) == target:
                    calls += 1
                    if calls == 1:
                        raise FileNotFoundError(str(p))
                    return orig_lstat(dir_probe)
                return orig_lstat(p)

            with mock.patch("os.lstat", side_effect=_swap_to_dir):
                err = verdict_io.write_verdict_file(target, verdict)
            self.assertIn("regular file", (err or "").lower())
            self.assertEqual([p.name for p in base.iterdir()], ["dir_probe"])

    def test_check_prior_verdict_rejects_unsafe_and_placeholder_inputs(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            self.assertEqual(verdict_io.check_prior_verdict(None), (False, None))
            self.assertEqual(verdict_io.check_prior_verdict("  "), (False, None))
            self.assertEqual(
                verdict_io.check_prior_verdict(str(base / "absent.json")),
                (False, None),
            )
            ok, err_nul = verdict_io.check_prior_verdict("bad\x00path")
            self.assertFalse(ok)
            self.assertIn("nul", (err_nul or "").lower())
            ok, err_ph = verdict_io.check_prior_verdict("{unknown-prior}")
            self.assertFalse(ok)
            self.assertIn("placeholder", (err_ph or "").lower())

            reg = base / "red.json"
            reg.write_text("{}\n", encoding="utf-8")
            self.assertEqual(verdict_io.check_prior_verdict(str(reg)), (True, None))

            sym = base / "sym.json"
            os.symlink(reg, sym)
            ok, err_sym = verdict_io.check_prior_verdict(str(sym))
            self.assertFalse(ok)
            self.assertIn("symlink", (err_sym or "").lower())

            subdir = base / "dir.json"
            subdir.mkdir()
            ok, err_dir = verdict_io.check_prior_verdict(str(subdir))
            self.assertFalse(ok)
            self.assertIn("regular file", (err_dir or "").lower())

    def test_format_verdict_summary_surfaces_evidence_and_both_tail_excerpts(
        self,
    ) -> None:
        head_noise = "WARNING: deprecated " * 50
        verdict = _sample_verdict(
            stdout_excerpt=f"{head_noise}\nASSERT_TAIL_MARKER: 1 != 2\n",
            stderr_excerpt=f"{head_noise}\nSTDERR_TAIL_MARKER: boom\n",
            evidence_lines=("AssertionError: expected 2 got 1",),
            remediation="Fix the return value.",
        )
        summary = format_verdict_summary(verdict)
        self.assertIn("evidence:", summary)
        self.assertIn("AssertionError: expected 2 got 1", summary)
        self.assertIn("stderr_excerpt:", summary)
        self.assertIn("STDERR_TAIL_MARKER: boom", summary)
        self.assertIn("stdout_excerpt:", summary)
        self.assertIn("ASSERT_TAIL_MARKER: 1 != 2", summary)
        self.assertIn("remediation: Fix the return value.", summary)


class VerifyCompileRedGreenOutcomesTest(unittest.TestCase):
    """Unit tests for `verify_compile` RED/GREEN classification & invariants."""

    def test_red_assertion_failure_passes_and_injects_nocache(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            verdict_path = Path(tmpdir) / "red_verdict.json"
            runner = FakeProcessRunner()
            runner.queue_response(returncode=0, stdout="compiled ok\n")
            runner.queue_response(
                returncode=3,
                stderr="AssertionError: expected 2 == 1 (--token=secret_abc)\n",
            )
            out_buf, err_buf = io.StringIO(), io.StringIO()
            with (
                mock.patch("sys.stdout", out_buf),
                mock.patch("sys.stderr", err_buf),
            ):
                rc = verify_compile(
                    "bazel build //demo:app",
                    cwd=tmpdir,
                    phase="test",
                    test_cmd=(
                        "bazel test --test_output=errors "
                        "--api-key=argv_secret_99 //demo:t -- "
                        "--gtest_filter=Foo*"
                    ),
                    verdict_out=verdict_path,
                    runner=runner,
                )
            self.assertEqual(rc, 0, err_buf.getvalue())
            self.assertEqual(len(runner.calls), 2)
            test_argv = runner.calls[1].args
            self.assertIn("--nocache_test_results", test_argv)
            self.assertLess(
                test_argv.index("--nocache_test_results"),
                test_argv.index("--"),
            )
            self.assertIn("red_confirmed", out_buf.getvalue())
            self.assertNotIn("secret_abc", out_buf.getvalue())
            self.assertNotIn("argv_secret_99", out_buf.getvalue())
            verdict_text = verdict_path.read_text(encoding="utf-8")
            loaded = RedGreenVerdict.from_json(verdict_text)
            self.assertEqual(loaded.status, RedGreenStatus.RED_CONFIRMED)
            self.assertTrue(loaded.passed)
            self.assertNotIn("secret_abc", verdict_text)
            self.assertNotIn("argv_secret_99", verdict_text)

    def test_red_unexpected_pass_fails_and_persists_verdict(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            verdict_path = Path(tmpdir) / "red_verdict.json"
            runner = FakeProcessRunner()
            runner.queue_response(returncode=0)
            runner.queue_response(
                returncode=0, stdout="Ran 1 test in 0.01s\nOK\n"
            )
            err_buf = io.StringIO()
            with (
                mock.patch("sys.stdout", io.StringIO()),
                mock.patch("sys.stderr", err_buf),
            ):
                rc = verify_compile(
                    "true",
                    cwd=tmpdir,
                    phase="test",
                    test_cmd="python3 -m unittest test_x.py",
                    verdict_out=verdict_path,
                    runner=runner,
                )
            self.assertEqual(rc, 1)
            self.assertIn("unexpected_pass", err_buf.getvalue())
            loaded = RedGreenVerdict.from_json(
                verdict_path.read_text(encoding="utf-8")
            )
            self.assertEqual(loaded.status, RedGreenStatus.UNEXPECTED_PASS)
            self.assertFalse(loaded.passed)

    def test_red_collection_errors_fail(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            for err_text in (
                "ModuleNotFoundError: No module named 'nope'\n",
                "SyntaxError: invalid syntax\n",
                "ERROR collecting tests/bad_test.py\n",
            ):
                with self.subTest(err=err_text.strip()):
                    runner = FakeProcessRunner()
                    runner.queue_response(returncode=0)
                    runner.queue_response(returncode=1, stderr=err_text)
                    err_buf = io.StringIO()
                    with (
                        mock.patch("sys.stdout", io.StringIO()),
                        mock.patch("sys.stderr", err_buf),
                    ):
                        rc = verify_compile(
                            "true",
                            cwd=tmpdir,
                            phase="test",
                            test_cmd="python3 -m unittest bad_test.py",
                            runner=runner,
                        )
                    self.assertEqual(rc, 1)
                    self.assertIn("collection_error", err_buf.getvalue())

    def test_red_bazel_build_failure_rc1_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            runner = FakeProcessRunner()
            runner.queue_response(returncode=0)
            runner.queue_response(
                returncode=1,
                stderr=(
                    "ERROR: Target //demo:t failed to build\n"
                    "FAILED: Build did NOT complete successfully\n"
                ),
            )
            err_buf = io.StringIO()
            with (
                mock.patch("sys.stdout", io.StringIO()),
                mock.patch("sys.stderr", err_buf),
            ):
                rc = verify_compile(
                    "true",
                    cwd=tmpdir,
                    phase="test",
                    test_cmd="bazel test --test_output=errors //demo:t",
                    runner=runner,
                )
            self.assertEqual(rc, 1)
            self.assertIn("infra_crash", err_buf.getvalue())

    def test_red_flake_masking_flags_rejected_without_spawning(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            for bad_flag_cmd in (
                "bazel test --flaky_test_attempts=3 //demo:t",
                "bazel test --runs_per_test_detects_flakes //demo:t",
                "bazel test --runs_per_test=5 //demo:t",
                "bazel test --cache_test_results=yes //demo:t",
            ):
                with self.subTest(cmd=bad_flag_cmd):
                    runner = FakeProcessRunner()
                    runner.queue_response(returncode=0)
                    err_buf = io.StringIO()
                    with (
                        mock.patch("sys.stdout", io.StringIO()),
                        mock.patch("sys.stderr", err_buf),
                    ):
                        rc = verify_compile(
                            "true",
                            cwd=tmpdir,
                            phase="test",
                            test_cmd=bad_flag_cmd,
                            runner=runner,
                        )
                    self.assertEqual(rc, 1)
                    self.assertEqual(len(runner.calls), 1)
                    self.assertIn("flake_flag_rejected", err_buf.getvalue())

    def test_legacy_unexpanded_placeholders_fall_back_to_compile_only(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            old_cwd = os.getcwd()
            os.chdir(base)
            try:
                for phase, verdict_tok in (
                    ("test", "{red-verdict-file}"),
                    ("fix", "{green-verdict-file}"),
                ):
                    with self.subTest(phase=phase):
                        runner = FakeProcessRunner()
                        runner.queue_response(returncode=0)
                        with mock.patch("sys.stdout", io.StringIO()):
                            rc = verify_compile(
                                "true",
                                cwd=tmpdir,
                                phase=phase,
                                test_cmd="{test-cmd}",
                                test_target_file="{test-target-file}",
                                verdict_out=verdict_tok,
                                prior_verdict="{red-verdict-file}",
                                runner=runner,
                            )
                        self.assertEqual(rc, 0)
                        self.assertEqual(len(runner.calls), 1)
                        self.assertFalse((base / verdict_tok).exists())
            finally:
                os.chdir(old_cwd)

    def test_arbitrary_unexpanded_verdict_placeholder_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            old_cwd = os.getcwd()
            os.chdir(base)
            try:
                runner = FakeProcessRunner()
                runner.queue_response(returncode=0)
                runner.queue_response(
                    returncode=1, stderr="AssertionError: fail\n"
                )
                err_buf = io.StringIO()
                with (
                    mock.patch("sys.stdout", io.StringIO()),
                    mock.patch("sys.stderr", err_buf),
                ):
                    rc = verify_compile(
                        "true",
                        cwd=tmpdir,
                        phase="test",
                        test_cmd="python3 -m unittest t.py",
                        verdict_out="{typo-verdict-file}",
                        runner=runner,
                    )
                self.assertEqual(rc, 1)
                self.assertIn("placeholder", err_buf.getvalue().lower())
                self.assertFalse((base / "{typo-verdict-file}").exists())
            finally:
                os.chdir(old_cwd)

    def test_compile_failure_clears_stale_verdict_and_redacts_stderr(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            verdict_path = Path(tmpdir) / "green_verdict.json"
            verdict_path.write_text('{"passed": true}\n', encoding="utf-8")
            runner = FakeProcessRunner()
            runner.queue_response(
                returncode=2, stderr="compile broken --token=hide_me\n"
            )
            err_buf = io.StringIO()
            with mock.patch("sys.stderr", err_buf):
                rc = verify_compile(
                    "bazel build //demo:app",
                    cwd=tmpdir,
                    phase="fix",
                    test_cmd="bazel test //demo:t",
                    verdict_out=verdict_path,
                    runner=runner,
                )
            self.assertEqual(rc, 2)
            self.assertEqual(len(runner.calls), 1)
            self.assertNotIn("hide_me", err_buf.getvalue())
            self.assertFalse(verdict_path.exists())

    def test_compile_timeout_clears_stale_verdict(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            verdict_path = Path(tmpdir) / "green_verdict.json"
            verdict_path.write_text('{"passed": true}\n', encoding="utf-8")
            runner = FakeProcessRunner()
            runner.queue_response(returncode=124, timed_out=True)
            with mock.patch("sys.stderr", io.StringIO()):
                rc = verify_compile(
                    "bazel build //demo:app",
                    cwd=tmpdir,
                    phase="fix",
                    verdict_out=verdict_path,
                    runner=runner,
                )
            self.assertEqual(rc, 1)
            self.assertFalse(verdict_path.exists())

    def test_parse_error_clears_stale_verdict(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            verdict_path = Path(tmpdir) / "green_verdict.json"
            verdict_path.write_text('{"passed": true}\n', encoding="utf-8")
            runner = FakeProcessRunner()
            runner.queue_response(returncode=0)
            with (
                mock.patch("sys.stdout", io.StringIO()),
                mock.patch("sys.stderr", io.StringIO()),
            ):
                rc = verify_compile(
                    "true",
                    cwd=tmpdir,
                    phase="fix",
                    test_cmd="pytest 'unclosed",
                    verdict_out=verdict_path,
                    runner=runner,
                )
            self.assertEqual(rc, 1)
            self.assertFalse(verdict_path.exists())

    def test_formal_gate_error_clears_stale_verdict(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            verdict_path = Path(tmpdir) / "green_verdict.json"
            verdict_path.write_text('{"passed": true}\n', encoding="utf-8")
            runner = FakeProcessRunner()
            runner.queue_response(returncode=0)
            err_buf = io.StringIO()
            with (
                mock.patch("sys.stdout", io.StringIO()),
                mock.patch("sys.stderr", err_buf),
            ):
                rc = verify_compile(
                    "true",
                    cwd=tmpdir,
                    phase="fix",
                    test_cmd="python3 -m unittest t.py",
                    test_timeout=-1,
                    verdict_out=verdict_path,
                    runner=runner,
                )
            self.assertEqual(rc, 1)
            self.assertIn("error:", err_buf.getvalue().lower())
            self.assertFalse(verdict_path.exists())

    def test_invalid_phase_clears_stale_verdict(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            verdict_path = Path(tmpdir) / "green_verdict.json"
            verdict_path.write_text('{"passed": true}\n', encoding="utf-8")
            runner = FakeProcessRunner()
            runner.queue_response(returncode=0)
            err_buf = io.StringIO()
            with (
                mock.patch("sys.stdout", io.StringIO()),
                mock.patch("sys.stderr", err_buf),
            ):
                rc = verify_compile(
                    "true",
                    cwd=tmpdir,
                    phase="",
                    test_cmd="python3 -m unittest t.py",
                    verdict_out=verdict_path,
                    runner=runner,
                )
            self.assertEqual(rc, 1)
            self.assertIn("--phase", err_buf.getvalue())
            self.assertFalse(verdict_path.exists())

    def test_runner_exception_clears_stale_verdict(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            verdict_path = Path(tmpdir) / "green_verdict.json"
            verdict_path.write_text('{"passed": true}\n', encoding="utf-8")
            boom_runner = mock.Mock()
            boom_runner.run.side_effect = RuntimeError("spawn failed")
            err_buf = io.StringIO()
            with mock.patch("sys.stderr", err_buf):
                rc = verify_compile(
                    "true",
                    cwd=tmpdir,
                    phase="fix",
                    verdict_out=verdict_path,
                    runner=boom_runner,
                )
            self.assertEqual(rc, 1)
            self.assertIn("spawn failed", err_buf.getvalue())
            self.assertFalse(verdict_path.exists())

    def test_symlink_verdict_out_is_refused_and_never_unlinked(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            outside = Path(tmpdir) / "outside.json"
            outside.write_text("keep\n", encoding="utf-8")
            sym = Path(tmpdir) / "sym_verdict.json"
            os.symlink(outside, sym)

            runner = FakeProcessRunner()
            runner.queue_response(returncode=0)
            runner.queue_response(returncode=1, stderr="AssertionError: fail\n")
            with (
                mock.patch("sys.stdout", io.StringIO()),
                mock.patch("sys.stderr", io.StringIO()),
            ):
                rc = verify_compile(
                    "true",
                    cwd=tmpdir,
                    phase="test",
                    test_cmd="python3 -m unittest t.py",
                    verdict_out=sym,
                    runner=runner,
                )
            self.assertEqual(rc, 1)
            self.assertTrue(sym.is_symlink())
            self.assertEqual(outside.read_text(encoding="utf-8"), "keep\n")

    def test_compile_only_fallback_when_no_target_and_no_prior_verdict(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            absent_target = Path(tmpdir) / "absent_target.txt"
            absent_verdict = Path(tmpdir) / "should_not_exist.json"
            absent_prior = Path(tmpdir) / "absent_red_verdict.json"
            runner = FakeProcessRunner()
            runner.queue_response(returncode=0)
            with mock.patch("sys.stdout", io.StringIO()):
                rc = verify_compile(
                    "true",
                    cwd=tmpdir,
                    phase="fix",
                    test_cmd="",
                    test_target_file=absent_target,
                    verdict_out=absent_verdict,
                    prior_verdict=absent_prior,
                    runner=runner,
                )
            self.assertEqual(rc, 0)
            self.assertEqual(len(runner.calls), 1)
            self.assertFalse(absent_verdict.exists())

    def test_green_missing_target_after_prior_red_verdict_fails_closed(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            prior_red = base / "red_verdict_abc.json"
            prior_red.write_text('{"status": "red_confirmed"}\n', encoding="utf-8")
            stale_green = base / "green_verdict_abc.json"
            stale_green.write_text('{"passed": true}\n', encoding="utf-8")
            runner = FakeProcessRunner()
            runner.queue_response(returncode=0)
            err_buf = io.StringIO()
            with (
                mock.patch("sys.stdout", io.StringIO()),
                mock.patch("sys.stderr", err_buf),
            ):
                rc = verify_compile(
                    "true",
                    cwd=tmpdir,
                    phase="fix",
                    test_cmd="",
                    test_target_file=base / "deleted_target.txt",
                    verdict_out=stale_green,
                    prior_verdict=prior_red,
                    runner=runner,
                )
            self.assertEqual(rc, 1)
            self.assertIn("bypass green", err_buf.getvalue().lower())
            self.assertFalse(stale_green.exists())
            self.assertTrue(prior_red.is_file())

    def test_load_prior_red_verdict_validates_schema_and_safety(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            self.assertEqual(verdict_io.load_prior_red_verdict(None), (None, None))
            self.assertEqual(verdict_io.load_prior_red_verdict("  "), (None, None))
            self.assertEqual(
                verdict_io.load_prior_red_verdict(str(base / "absent.json")),
                (None, None),
            )
            v, err_nul = verdict_io.load_prior_red_verdict("bad\x00path")
            self.assertIsNone(v)
            self.assertIn("nul", (err_nul or "").lower())
            v, err_ph = verdict_io.load_prior_red_verdict("{typo-prior}")
            self.assertIsNone(v)
            self.assertIn("placeholder", (err_ph or "").lower())

            valid_red = RedGreenVerdict(
                phase=RedGreenPhase.RED,
                status=RedGreenStatus.RED_CONFIRMED,
                passed=True,
                runner_kind=RunnerKind.PYTEST,
                original_argv=("pytest", "a.py"),
                effective_argv=("pytest", "a.py"),
                returncode=1,
                failure_kind=FailureKind.ASSERTION_FAILURE,
            )
            ok_path = base / "ok_red.json"
            ok_path.write_text(valid_red.to_json(indent=2), encoding="utf-8")
            loaded, err_ok = verdict_io.load_prior_red_verdict(str(ok_path))
            self.assertIsNone(err_ok)
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded.original_argv, ("pytest", "a.py"))  # type: ignore[union-attr]

            sym = base / "sym.json"
            os.symlink(ok_path, sym)
            v_sym, err_sym = verdict_io.load_prior_red_verdict(str(sym))
            self.assertIsNone(v_sym)
            self.assertIn("symlink", (err_sym or "").lower())

            bad_utf8 = base / "bad_utf8.json"
            bad_utf8.write_bytes(b"\xff\xfe{}")
            v_u, err_u = verdict_io.load_prior_red_verdict(str(bad_utf8))
            self.assertIsNone(v_u)
            self.assertIn("utf-8", (err_u or "").lower())

            bad_json = base / "malformed.json"
            bad_json.write_text("{not-json", encoding="utf-8")
            v_j, err_j = verdict_io.load_prior_red_verdict(str(bad_json))
            self.assertIsNone(v_j)
            self.assertIn("invalid prior red verdict", (err_j or "").lower())

            failed_red = _sample_verdict(
                phase=RedGreenPhase.RED,
                status=RedGreenStatus.UNEXPECTED_PASS,
                passed=False,
                returncode=0,
                failure_kind=FailureKind.PASSED,
            )
            fail_path = base / "failed_red.json"
            fail_path.write_text(failed_red.to_json(), encoding="utf-8")
            v_f, err_f = verdict_io.load_prior_red_verdict(str(fail_path))
            self.assertIsNone(v_f)
            self.assertIn("not a passing red verdict", (err_f or "").lower())

            green_v = _sample_verdict(
                phase=RedGreenPhase.GREEN,
                status=RedGreenStatus.GREEN_CONFIRMED,
                passed=True,
                returncode=0,
                failure_kind=FailureKind.PASSED,
            )
            green_path = base / "green.json"
            green_path.write_text(green_v.to_json(), encoding="utf-8")
            v_g, err_g = verdict_io.load_prior_red_verdict(str(green_path))
            self.assertIsNone(v_g)
            self.assertIn("not a passing red verdict", (err_g or "").lower())

            big_path = base / "big.json"
            big_path.write_bytes(b" " * (verdict_io.MAX_VERDICT_BYTES + 1))
            v_b, err_b = verdict_io.load_prior_red_verdict(str(big_path))
            self.assertIsNone(v_b)
            self.assertIn("exceeds", (err_b or "").lower())

    def test_green_rejects_tampered_target_and_bad_prior_red_verdict(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            target_file = base / "test_target_abc.txt"
            prior_red = base / "red_verdict_abc.json"
            green_out = base / "green_verdict_abc.json"

            # Record a genuine passing RED verdict for `python3 -m unittest t.py`.
            orig_cmd = "python3 -m unittest --api-key=secret_red t.py"
            target_file.write_text(orig_cmd + "\n", encoding="utf-8")
            runner_red = FakeProcessRunner()
            runner_red.queue_response(returncode=0)
            runner_red.queue_response(
                returncode=1, stderr="AssertionError: expected 2 == 1\n"
            )
            with mock.patch("sys.stdout", io.StringIO()):
                rc_red = verify_compile(
                    "true",
                    cwd=tmpdir,
                    phase="test",
                    test_target_file=target_file,
                    verdict_out=prior_red,
                    runner=runner_red,
                )
            self.assertEqual(rc_red, 0)

            # Tampering `test_target_abc.txt` to `true` must fail closed before executing.
            target_file.write_text("true\n", encoding="utf-8")
            green_out.write_text('{"passed": true}\n', encoding="utf-8")
            runner_tamper = FakeProcessRunner()
            runner_tamper.queue_response(returncode=0)
            err_buf = io.StringIO()
            with (
                mock.patch("sys.stdout", io.StringIO()),
                mock.patch("sys.stderr", err_buf),
            ):
                rc_t = verify_compile(
                    "true",
                    cwd=tmpdir,
                    phase="fix",
                    test_target_file=target_file,
                    verdict_out=green_out,
                    prior_verdict=prior_red,
                    runner=runner_tamper,
                )
            self.assertEqual(rc_t, 1)
            self.assertEqual(len(runner_tamper.calls), 1)
            self.assertIn("does not match prior red verdict", err_buf.getvalue().lower())
            self.assertNotIn("secret_red", err_buf.getvalue())
            self.assertFalse(green_out.exists())

            # Tampered command containing a secret must redact the secret in error output.
            target_file.write_text(
                "pytest --token=tamper_secret_99 x.py\n", encoding="utf-8"
            )
            runner_sec = FakeProcessRunner()
            runner_sec.queue_response(returncode=0)
            err_sec = io.StringIO()
            with (
                mock.patch("sys.stdout", io.StringIO()),
                mock.patch("sys.stderr", err_sec),
            ):
                rc_s = verify_compile(
                    "true",
                    cwd=tmpdir,
                    phase="fix",
                    test_target_file=target_file,
                    prior_verdict=prior_red,
                    runner=runner_sec,
                )
            self.assertEqual(rc_s, 1)
            self.assertNotIn("tamper_secret_99", err_sec.getvalue())
            self.assertIn("<REDACTED>", err_sec.getvalue())

            # Matching command (including redacted secret flag) succeeds.
            target_file.write_text(orig_cmd + "\n", encoding="utf-8")
            runner_ok = FakeProcessRunner()
            runner_ok.queue_response(returncode=0)
            runner_ok.queue_response(
                returncode=0, stdout="Ran 1 test in 0.01s\nOK\n"
            )
            with mock.patch("sys.stdout", io.StringIO()):
                rc_ok = verify_compile(
                    "true",
                    cwd=tmpdir,
                    phase="fix",
                    test_target_file=target_file,
                    verdict_out=green_out,
                    prior_verdict=prior_red,
                    runner=runner_ok,
                )
            self.assertEqual(rc_ok, 0)
            self.assertEqual(len(runner_ok.calls), 2)

            # Malformed prior RED verdict fails closed even when target file exists.
            prior_red.write_text('{"corrupt": ', encoding="utf-8")
            runner_bad = FakeProcessRunner()
            runner_bad.queue_response(returncode=0)
            err_bad = io.StringIO()
            with (
                mock.patch("sys.stdout", io.StringIO()),
                mock.patch("sys.stderr", err_bad),
            ):
                rc_bad = verify_compile(
                    "true",
                    cwd=tmpdir,
                    phase="fix",
                    test_target_file=target_file,
                    verdict_out=green_out,
                    prior_verdict=prior_red,
                    runner=runner_bad,
                )
            self.assertEqual(rc_bad, 1)
            self.assertEqual(len(runner_bad.calls), 1)
            self.assertIn("invalid prior red verdict", err_bad.getvalue().lower())
            self.assertFalse(green_out.exists())

            # Non-passing prior RED verdict fails closed even when target file matches.
            failed_red = _sample_verdict(
                phase=RedGreenPhase.RED,
                status=RedGreenStatus.UNEXPECTED_PASS,
                passed=False,
                returncode=0,
                failure_kind=FailureKind.PASSED,
            )
            prior_red.write_text(failed_red.to_json(), encoding="utf-8")
            target_file.write_text("pytest t.py\n", encoding="utf-8")
            runner_np = FakeProcessRunner()
            runner_np.queue_response(returncode=0)
            err_np = io.StringIO()
            with (
                mock.patch("sys.stdout", io.StringIO()),
                mock.patch("sys.stderr", err_np),
            ):
                rc_np = verify_compile(
                    "true",
                    cwd=tmpdir,
                    phase="fix",
                    test_target_file=target_file,
                    prior_verdict=prior_red,
                    runner=runner_np,
                )
            self.assertEqual(rc_np, 1)
            self.assertEqual(len(runner_np.calls), 1)
            self.assertIn("not a passing red verdict", err_np.getvalue().lower())

    def test_compile_only_fallback_clears_stale_verdict_and_unblocks_step3(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            target_file = base / "test_target_fb.txt"
            red_verdict = base / "red_verdict_fb.json"
            green_verdict = base / "green_verdict_fb.json"

            # Failed Step 1 RED attempt persists `red_verdict` (`passed: false`).
            target_file.write_text("python3 -m unittest t.py\n", encoding="utf-8")
            r1 = FakeProcessRunner()
            r1.queue_response(returncode=0)
            r1.queue_response(returncode=0, stdout="Ran 1 test in 0.01s\nOK\n")
            with (
                mock.patch("sys.stdout", io.StringIO()),
                mock.patch("sys.stderr", io.StringIO()),
            ):
                rc1 = verify_compile(
                    "true",
                    cwd=tmpdir,
                    phase="test",
                    test_target_file=target_file,
                    verdict_out=red_verdict,
                    runner=r1,
                )
            self.assertEqual(rc1, 1)
            self.assertTrue(red_verdict.is_file())
            self.assertFalse(
                RedGreenVerdict.from_json(
                    red_verdict.read_text(encoding="utf-8")
                ).passed
            )

            # Retry deletes target file to fall back to compile-only -> clears stale RED verdict.
            target_file.unlink()
            r2 = FakeProcessRunner()
            r2.queue_response(returncode=0)
            with mock.patch("sys.stdout", io.StringIO()):
                rc2 = verify_compile(
                    "true",
                    cwd=tmpdir,
                    phase="test",
                    test_target_file=target_file,
                    verdict_out=red_verdict,
                    runner=r2,
                )
            self.assertEqual(rc2, 0)
            self.assertFalse(red_verdict.exists())

            # Step 3 compile-only fallback now succeeds cleanly.
            r3 = FakeProcessRunner()
            r3.queue_response(returncode=0)
            with mock.patch("sys.stdout", io.StringIO()):
                rc3 = verify_compile(
                    "true",
                    cwd=tmpdir,
                    phase="fix",
                    test_target_file=target_file,
                    verdict_out=green_verdict,
                    prior_verdict=red_verdict,
                    runner=r3,
                )
            self.assertEqual(rc3, 0)
            self.assertFalse(green_verdict.exists())

            # Compile-only fallback must never unlink a symlink at verdict_out.
            outside = base / "keep.json"
            outside.write_text("keep\n", encoding="utf-8")
            sym_verdict = base / "sym_verdict.json"
            os.symlink(outside, sym_verdict)
            r4 = FakeProcessRunner()
            r4.queue_response(returncode=0)
            with mock.patch("sys.stdout", io.StringIO()):
                rc4 = verify_compile(
                    "true",
                    cwd=tmpdir,
                    phase="test",
                    test_target_file=target_file,
                    verdict_out=sym_verdict,
                    runner=r4,
                )
            self.assertEqual(rc4, 0)
            self.assertTrue(sym_verdict.is_symlink())
            self.assertEqual(outside.read_text(encoding="utf-8"), "keep\n")

    def test_green_passing_target_file_via_cli_main(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            target_file = Path(tmpdir) / "test_target_abc12345.txt"
            target_file.write_text("bazel test //demo:target\n", encoding="utf-8")
            verdict_path = Path(tmpdir) / "green_verdict.json"
            runner = FakeProcessRunner()
            runner.queue_response(returncode=0)
            runner.queue_response(
                returncode=0, stdout="//demo:target PASSED in 0.2s\n"
            )
            out_buf = io.StringIO()
            with mock.patch("sys.stdout", out_buf):
                rc = verify_compile_main(
                    [
                        "--cmd",
                        "true",
                        "--cwd",
                        tmpdir,
                        "--phase",
                        "fix",
                        "--test-cmd=",
                        f"--test-target-file={target_file}",
                        "--test-timeout",
                        "90",
                        f"--verdict-out={verdict_path}",
                    ],
                    runner=runner,
                )
            self.assertEqual(rc, 0)
            self.assertIn("--nocache_test_results", runner.calls[1].args)
            self.assertEqual(runner.calls[1].timeout_sec, 90.0)
            self.assertIn("green_confirmed", out_buf.getvalue())
            loaded = RedGreenVerdict.from_json(
                verdict_path.read_text(encoding="utf-8")
            )
            self.assertEqual(loaded.status, RedGreenStatus.GREEN_CONFIRMED)
            self.assertTrue(loaded.passed)

    def test_green_explicit_test_cmd_overrides_target_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            target_file = Path(tmpdir) / "test_target.txt"
            target_file.write_text("bazel test //demo:target\n", encoding="utf-8")
            runner = FakeProcessRunner()
            runner.queue_response(returncode=0)
            runner.queue_response(
                returncode=0, stdout="Ran 1 test in 0.01s\nOK\n"
            )
            with mock.patch("sys.stdout", io.StringIO()):
                rc = verify_compile(
                    "true",
                    cwd=tmpdir,
                    phase="fix",
                    test_cmd="python3 -m unittest override_test.py",
                    test_target_file=target_file,
                    runner=runner,
                )
            self.assertEqual(rc, 0)
            self.assertEqual(
                runner.calls[1].args,
                ("python3", "-m", "unittest", "override_test.py"),
            )

    def test_green_failing_test_and_timeout_fail_with_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            target_file = Path(tmpdir) / "test_target.txt"
            target_file.write_text("bazel test //demo:target\n", encoding="utf-8")

            runner = FakeProcessRunner()
            runner.queue_response(returncode=0)
            runner.queue_response(
                returncode=3,
                stderr="AssertionError: Authorization: Bearer my_secret_tok\n",
            )
            err_buf = io.StringIO()
            with (
                mock.patch("sys.stdout", io.StringIO()),
                mock.patch("sys.stderr", err_buf),
            ):
                rc = verify_compile(
                    "true",
                    cwd=tmpdir,
                    phase="fix",
                    test_target_file=target_file,
                    runner=runner,
                )
            self.assertEqual(rc, 1)
            self.assertIn("unexpected_fail", err_buf.getvalue())
            self.assertNotIn("my_secret_tok", err_buf.getvalue())

            runner2 = FakeProcessRunner()
            runner2.queue_response(returncode=0)
            runner2.queue_response(returncode=124, timed_out=True, stderr="hung")
            err_buf2 = io.StringIO()
            with (
                mock.patch("sys.stdout", io.StringIO()),
                mock.patch("sys.stderr", err_buf2),
            ):
                rc2 = verify_compile(
                    "true",
                    cwd=tmpdir,
                    phase="fix",
                    test_target_file=target_file,
                    runner=runner2,
                )
            self.assertEqual(rc2, 1)
            self.assertIn("timeout", err_buf2.getvalue())

    def test_green_rejects_bazel_cached_flaky_and_unittest_zero_tests(
        self,
    ) -> None:
        cases = (
            (
                "bazel test //demo:target",
                "//demo:target (cached) PASSED in 0.1s\n",
                "infra_crash",
            ),
            (
                "bazel test //demo:target",
                "//demo:target FLAKY, failed in 1 out of 2 in 0.1s\n",
                "infra_crash",
            ),
            (
                "python3 -m unittest test_demo.py",
                "Ran 0 tests in 0.000s\nOK\n",
                "collection_error",
            ),
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            for cmd, fake_out, expect_status in cases:
                with self.subTest(cmd=cmd, expect=expect_status):
                    runner = FakeProcessRunner()
                    runner.queue_response(returncode=0)
                    runner.queue_response(returncode=0, stdout=fake_out)
                    err_buf = io.StringIO()
                    with (
                        mock.patch("sys.stdout", io.StringIO()),
                        mock.patch("sys.stderr", err_buf),
                    ):
                        rc = verify_compile(
                            "true",
                            cwd=tmpdir,
                            phase="fix",
                            test_cmd=cmd,
                            runner=runner,
                        )
                    self.assertEqual(rc, 1)
                    self.assertIn(expect_status, err_buf.getvalue())

    def test_green_rejects_flake_flag_and_empty_saved_target_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            flake_file = Path(tmpdir) / "flake.txt"
            flake_file.write_text(
                "bazel test --flaky_test_attempts=2 //demo:target\n",
                encoding="utf-8",
            )
            runner = FakeProcessRunner()
            runner.queue_response(returncode=0)
            err_buf = io.StringIO()
            with (
                mock.patch("sys.stdout", io.StringIO()),
                mock.patch("sys.stderr", err_buf),
            ):
                rc = verify_compile(
                    "true",
                    cwd=tmpdir,
                    phase="fix",
                    test_target_file=flake_file,
                    runner=runner,
                )
            self.assertEqual(rc, 1)
            self.assertEqual(len(runner.calls), 1)
            self.assertIn("flake_flag_rejected", err_buf.getvalue())

            empty_file = Path(tmpdir) / "empty.txt"
            empty_file.write_text("  \n", encoding="utf-8")
            stale = Path(tmpdir) / "green.json"
            stale.write_text('{"passed": true}\n', encoding="utf-8")
            runner2 = FakeProcessRunner()
            runner2.queue_response(returncode=0)
            err_buf2 = io.StringIO()
            with (
                mock.patch("sys.stdout", io.StringIO()),
                mock.patch("sys.stderr", err_buf2),
            ):
                rc2 = verify_compile(
                    "true",
                    cwd=tmpdir,
                    phase="fix",
                    test_target_file=empty_file,
                    verdict_out=stale,
                    runner=runner2,
                )
            self.assertEqual(rc2, 1)
            self.assertIn("empty", err_buf2.getvalue().lower())
            self.assertFalse(stale.exists())

    def test_direct_cli_with_src_only_pythonpath(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            env = dict(os.environ)
            env["PYTHONPATH"] = str(_SRC_DIR)
            res = subprocess.run(
                [
                    sys.executable,
                    str(_VERIFY_COMPILE_PY),
                    f"--cwd={tmpdir}",
                    "--cmd=true",
                    "--phase=test",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
                env=env,
            )
            self.assertIn("Compilation [test] succeeded.", res.stdout)


class TestDrivenBugFixerRedGreenE2ETest(unittest.TestCase):
    """End-to-end `yaml_runner.py` RED/GREEN and legacy compatibility tests."""

    def _run_runner(
        self, args: list[str], env: dict[str, str], *, cwd: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        child_env = dict(env)
        extra = [
            str(_SRC_DIR),
            str(_EMU_DEV_CLI_DIR),
            str(_EMU_DEV_CLI_DIR / "workflows"),
        ]
        existing = [
            p for p in child_env.get("PYTHONPATH", "").split(os.pathsep) if p
        ]
        child_env["PYTHONPATH"] = os.pathsep.join(
            extra + [p for p in existing if p not in extra]
        )
        return subprocess.run(
            [sys.executable, str(_YAML_RUNNER_PY), str(_WORKFLOW_YAML), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            env=child_env,
            cwd=str(cwd) if cwd is not None else None,
        )

    def _run_e2e_red_green_lifecycle(self, mode: str) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            state_dir = Path(tmpdir) / "state"
            cache_dir = Path(tmpdir) / "cache"
            with TempGitRepo(Path(tmpdir) / "repo") as repo:
                repo.commit_file("app.py", "def value():\n    return 1\n", "init")
                env = os.environ.copy()
                env["EMU_DEV_CLI_WORKFLOW_STATE_DIR"] = str(state_dir)
                env["EMU_DEV_CLI_WORKFLOW_CACHE_DIR"] = str(cache_dir)
                test_cmd_str = (
                    f"{_quote_executable(sys.executable)} -B -m unittest "
                    "test_bug.py"
                )
                init_args = [
                    "init",
                    "553514805",
                    "--repo",
                    str(repo.path),
                    "--compile-cmd-override",
                    "true",
                ]
                if mode == "cli_arg":
                    init_args.extend(["--test-cmd", test_cmd_str])
                init_res = self._run_runner(init_args, env)
                self.assertEqual(init_res.returncode, 0, init_res.stderr)
                match = re.search(r"--state=([a-zA-Z0-9_-]+)", init_res.stdout)
                self.assertIsNotNone(match)
                sid = match.group(1)  # type: ignore[union-attr]
                state_file = (
                    state_dir / "test-driven-bug-fixer" / f"STATE-{sid}.yaml"
                )
                target_file = Path(
                    load_state_yaml(state_file)["metadata"]["test-target-file"]
                )
                if mode == "cli_arg":
                    self.assertTrue(target_file.is_file())
                    self.assertEqual(
                        target_file.read_text(encoding="utf-8").strip(),
                        test_cmd_str,
                    )
                else:
                    self.assertFalse(target_file.exists())

                # Step 0: satisfy bug-to-markdown sub-workflow.
                self.assertEqual(
                    self._run_runner([f"--state={sid}"], env).returncode, 0
                )
                bug_md = cache_dir / "bug-to-markdown" / "b553514805.md"
                bug_md.parent.mkdir(parents=True, exist_ok=True)
                bug_md.write_text(
                    "# Bug 553514805\n- Bug number: 553514805\n"
                    "- Status: Assigned\n- Assignee: dev\n"
                    "- Problem: returns 1\n- Proposed Fix: return 2\n",
                    encoding="utf-8",
                )
                self.assertEqual(
                    self._run_runner([f"--state={sid}"], env).returncode, 0
                )
                if mode == "saved_file":
                    target_file.write_text(test_cmd_str + "\n", encoding="utf-8")

                # Step 1 rejects passing test (`unexpected_pass`).
                repo.write_file(
                    "test_bug.py",
                    "import unittest, app\nclass T(unittest.TestCase):\n"
                    "    def test_v(self): self.assertEqual(app.value(), 1)\n",
                )
                bad_red = self._run_runner([f"--state={sid}"], env)
                self.assertNotEqual(bad_red.returncode, 0)
                self.assertIn("unexpected_pass", bad_red.stderr)

                # Step 1 passes failing assertion test (`red_confirmed`).
                repo.write_file(
                    "test_bug.py",
                    "import unittest, app\nclass T(unittest.TestCase):\n"
                    "    def test_v(self): self.assertEqual(app.value(), 2)\n",
                )
                ok_red = self._run_runner([f"--state={sid}"], env)
                self.assertEqual(ok_red.returncode, 0, ok_red.stderr)
                red_vf = Path(
                    load_state_yaml(state_file)["metadata"]["red-verdict-file"]
                )
                self.assertEqual(
                    RedGreenVerdict.from_json(
                        red_vf.read_text(encoding="utf-8")
                    ).status,
                    RedGreenStatus.RED_CONFIRMED,
                )

                # Step 2: commit test via create-commit sub-workflow.
                child_id = load_state_yaml(state_file)["metadata"][
                    "_sub_workflow"
                ]["state_id"]
                repo.git.add(["test_bug.py"], cwd=repo.path, check=True)
                msg = (
                    cache_dir
                    / "create-commit"
                    / f"proposed_commit_msg_{child_id}.txt"
                )
                msg.write_text(
                    "test: Expose bug 553514805\n\nAdds failing test.\n\n"
                    "Bug: 553514805\nTest: unittest\n",
                    encoding="utf-8",
                )
                self.assertEqual(
                    self._run_runner([f"--state={sid}"], env).returncode, 0
                )
                repo.git.run_git(
                    ["commit", "-F", str(msg)], cwd=repo.path, check=True
                )
                self.assertEqual(
                    self._run_runner([f"--state={sid}"], env).returncode, 0
                )

                # Step 3 before fix rejects GREEN (`unexpected_fail`).
                bad_green = self._run_runner([f"--state={sid}"], env)
                self.assertNotEqual(bad_green.returncode, 0)
                self.assertIn("unexpected_fail", bad_green.stderr)

                # Step 3 after deleting test target in deferred mode MUST fail closed.
                if mode == "saved_file":
                    target_file.unlink()
                    bypass = self._run_runner([f"--state={sid}"], env)
                    self.assertNotEqual(bypass.returncode, 0)
                    self.assertIn("bypass green", bypass.stderr.lower())
                    target_file.write_text(test_cmd_str + "\n", encoding="utf-8")

                # Apply fix -> Step 3 passes GREEN (`green_confirmed`).
                repo.write_file("app.py", "def value():\n    return 2\n")
                ok_green = self._run_runner([f"--state={sid}"], env)
                self.assertEqual(ok_green.returncode, 0, ok_green.stderr)
                green_vf = Path(
                    load_state_yaml(state_file)["metadata"]["green-verdict-file"]
                )
                self.assertEqual(
                    RedGreenVerdict.from_json(
                        green_vf.read_text(encoding="utf-8")
                    ).status,
                    RedGreenStatus.GREEN_CONFIRMED,
                )

    def test_e2e_cli_arg_mode_red_green_lifecycle(self) -> None:
        self._run_e2e_red_green_lifecycle("cli_arg")

    def test_e2e_saved_file_mode_red_green_lifecycle_and_delete_guard(
        self,
    ) -> None:
        self._run_e2e_red_green_lifecycle("saved_file")

    def test_e2e_saved_file_mode_rejects_tampered_target_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            state_dir = Path(tmpdir) / "state"
            cache_dir = Path(tmpdir) / "cache"
            with TempGitRepo(Path(tmpdir) / "repo") as repo:
                repo.commit_file("app.py", "def value():\n    return 1\n", "init")
                env = os.environ.copy()
                env["EMU_DEV_CLI_WORKFLOW_STATE_DIR"] = str(state_dir)
                env["EMU_DEV_CLI_WORKFLOW_CACHE_DIR"] = str(cache_dir)
                test_cmd_str = (
                    f"{_quote_executable(sys.executable)} -B -m unittest "
                    "test_bug.py"
                )
                init_res = self._run_runner(
                    [
                        "init",
                        "553514805",
                        "--repo",
                        str(repo.path),
                        "--compile-cmd-override",
                        "true",
                    ],
                    env,
                )
                self.assertEqual(init_res.returncode, 0, init_res.stderr)
                sid = re.search(r"--state=([a-zA-Z0-9_-]+)", init_res.stdout).group(1)  # type: ignore[union-attr]
                state_file = (
                    state_dir / "test-driven-bug-fixer" / f"STATE-{sid}.yaml"
                )
                target_file = Path(
                    load_state_yaml(state_file)["metadata"]["test-target-file"]
                )

                # Step 0: satisfy bug-to-markdown sub-workflow.
                self.assertEqual(
                    self._run_runner([f"--state={sid}"], env).returncode, 0
                )
                bug_md = cache_dir / "bug-to-markdown" / "b553514805.md"
                bug_md.parent.mkdir(parents=True, exist_ok=True)
                bug_md.write_text(
                    "# Bug 553514805\n- Bug number: 553514805\n"
                    "- Status: Assigned\n- Assignee: dev\n"
                    "- Problem: returns 1\n- Proposed Fix: return 2\n",
                    encoding="utf-8",
                )
                self.assertEqual(
                    self._run_runner([f"--state={sid}"], env).returncode, 0
                )

                # Step 1: passing RED verdict recorded for `test_bug.py`.
                target_file.write_text(test_cmd_str + "\n", encoding="utf-8")
                repo.write_file(
                    "test_bug.py",
                    "import unittest, app\nclass T(unittest.TestCase):\n"
                    "    def test_v(self): self.assertEqual(app.value(), 2)\n",
                )
                self.assertEqual(
                    self._run_runner([f"--state={sid}"], env).returncode, 0
                )

                # Step 2: commit test.
                child_id = load_state_yaml(state_file)["metadata"][
                    "_sub_workflow"
                ]["state_id"]
                repo.git.add(["test_bug.py"], cwd=repo.path, check=True)
                msg = (
                    cache_dir
                    / "create-commit"
                    / f"proposed_commit_msg_{child_id}.txt"
                )
                msg.write_text(
                    "test: Expose bug 553514805\n\nAdds failing test.\n\n"
                    "Bug: 553514805\nTest: unittest\n",
                    encoding="utf-8",
                )
                self.assertEqual(
                    self._run_runner([f"--state={sid}"], env).returncode, 0
                )
                repo.git.run_git(
                    ["commit", "-F", str(msg)], cwd=repo.path, check=True
                )
                self.assertEqual(
                    self._run_runner([f"--state={sid}"], env).returncode, 0
                )

                # Tamper `test_target_{sid}.txt` to `true` before Step 3 -> must reject.
                target_file.write_text("true\n", encoding="utf-8")
                tampered = self._run_runner([f"--state={sid}"], env)
                self.assertNotEqual(tampered.returncode, 0)
                self.assertIn(
                    "does not match prior red verdict",
                    tampered.stderr.lower(),
                )
                self.assertEqual(load_state_yaml(state_file)["step"], 3)

                # Restoring target command & applying fix passes Step 3 GREEN.
                target_file.write_text(test_cmd_str + "\n", encoding="utf-8")
                repo.write_file("app.py", "def value():\n    return 2\n")
                ok = self._run_runner([f"--state={sid}"], env)
                self.assertEqual(ok.returncode, 0, ok.stderr)

    def test_e2e_failed_red_then_compile_only_fallback_clears_stale_verdict(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            state_dir = Path(tmpdir) / "state"
            cache_dir = Path(tmpdir) / "cache"
            with TempGitRepo(Path(tmpdir) / "repo") as repo:
                repo.commit_file("app.py", "def value():\n    return 1\n", "init")
                env = os.environ.copy()
                env["EMU_DEV_CLI_WORKFLOW_STATE_DIR"] = str(state_dir)
                env["EMU_DEV_CLI_WORKFLOW_CACHE_DIR"] = str(cache_dir)
                test_cmd_str = (
                    f"{_quote_executable(sys.executable)} -B -m unittest "
                    "test_bug.py"
                )
                init_res = self._run_runner(
                    [
                        "init",
                        "553514805",
                        "--repo",
                        str(repo.path),
                        "--compile-cmd-override",
                        "true",
                    ],
                    env,
                )
                self.assertEqual(init_res.returncode, 0, init_res.stderr)
                sid = re.search(r"--state=([a-zA-Z0-9_-]+)", init_res.stdout).group(1)  # type: ignore[union-attr]
                state_file = (
                    state_dir / "test-driven-bug-fixer" / f"STATE-{sid}.yaml"
                )
                meta = load_state_yaml(state_file)["metadata"]
                target_file = Path(meta["test-target-file"])
                red_vf = Path(meta["red-verdict-file"])

                # Step 0: satisfy bug-to-markdown sub-workflow.
                self.assertEqual(
                    self._run_runner([f"--state={sid}"], env).returncode, 0
                )
                bug_md = cache_dir / "bug-to-markdown" / "b553514805.md"
                bug_md.parent.mkdir(parents=True, exist_ok=True)
                bug_md.write_text(
                    "# Bug 553514805\n- Bug number: 553514805\n"
                    "- Status: Assigned\n- Assignee: dev\n"
                    "- Problem: returns 1\n- Proposed Fix: return 2\n",
                    encoding="utf-8",
                )
                self.assertEqual(
                    self._run_runner([f"--state={sid}"], env).returncode, 0
                )

                # Step 1 attempt 1: failing RED gate writes `red_verdict_{sid}.json` (`passed: false`).
                target_file.write_text(test_cmd_str + "\n", encoding="utf-8")
                repo.write_file(
                    "test_bug.py",
                    "import unittest, app\nclass T(unittest.TestCase):\n"
                    "    def test_v(self): self.assertEqual(app.value(), 1)\n",
                )
                failed_red = self._run_runner([f"--state={sid}"], env)
                self.assertNotEqual(failed_red.returncode, 0)
                self.assertTrue(red_vf.is_file())

                # Delete target file to fall back to compile-only -> Step 1 clears stale RED verdict.
                target_file.unlink()
                fb_red = self._run_runner([f"--state={sid}"], env)
                self.assertEqual(fb_red.returncode, 0, fb_red.stderr)
                self.assertFalse(red_vf.exists())

                # Step 2: commit test.
                child_id = load_state_yaml(state_file)["metadata"][
                    "_sub_workflow"
                ]["state_id"]
                repo.git.add(["test_bug.py"], cwd=repo.path, check=True)
                msg = (
                    cache_dir
                    / "create-commit"
                    / f"proposed_commit_msg_{child_id}.txt"
                )
                msg.write_text(
                    "test: Expose bug 553514805\n\nAdds test.\n\n"
                    "Bug: 553514805\nTest: unittest\n",
                    encoding="utf-8",
                )
                self.assertEqual(
                    self._run_runner([f"--state={sid}"], env).returncode, 0
                )
                repo.git.run_git(
                    ["commit", "-F", str(msg)], cwd=repo.path, check=True
                )
                self.assertEqual(
                    self._run_runner([f"--state={sid}"], env).returncode, 0
                )

                # Step 3 compile-only passes because stale failed RED verdict was cleared.
                ok_step3 = self._run_runner([f"--state={sid}"], env)
                self.assertEqual(ok_step3.returncode, 0, ok_step3.stderr)
                self.assertEqual(load_state_yaml(state_file)["step"], 4)

    def test_e2e_legacy_pre_red_green_state_yaml_resume(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            state_dir = root / "state"
            cache_dir = root / "cache"
            scratch_cwd = root / "cwd"
            scratch_cwd.mkdir()
            bug_md = cache_dir / "bug-to-markdown" / "b553514805.md"
            bug_md.parent.mkdir(parents=True, exist_ok=True)
            bug_md.write_text("# Bug 553514805\n", encoding="utf-8")
            with TempGitRepo(root / "repo") as repo:
                env = os.environ.copy()
                env["EMU_DEV_CLI_WORKFLOW_STATE_DIR"] = str(state_dir)
                env["EMU_DEV_CLI_WORKFLOW_CACHE_DIR"] = str(cache_dir)
                base_meta = {
                    "bug-number": "553514805",
                    "repo": str(repo.path),
                    "compile-cmd-override": "true",
                    "repo-root": str(repo.path),
                    "compile-cmd": "true",
                    "repo-dir": str(repo.path),
                    "cache-dir": str(cache_dir / "test-driven-bug-fixer"),
                    "bug-markdown-file": str(bug_md),
                }
                for step_idx, sid in ((1, "legacy1"), (3, "legacy3")):
                    with self.subTest(step=step_idx):
                        sf = (
                            state_dir
                            / "test-driven-bug-fixer"
                            / f"STATE-{sid}.yaml"
                        )
                        sf.parent.mkdir(parents=True, exist_ok=True)
                        save_state_yaml(
                            sf,
                            {
                                "step": step_idx,
                                "state": "RUNNING",
                                "retries": 0,
                                "metadata": dict(base_meta),
                            },
                        )
                        res = self._run_runner(
                            [f"--state={sid}"], env, cwd=scratch_cwd
                        )
                        self.assertEqual(res.returncode, 0, res.stderr)
                        self.assertEqual(load_state_yaml(sf)["step"], step_idx + 1)
                self.assertEqual(list(scratch_cwd.iterdir()), [])

    def test_e2e_init_accepts_leading_dash_state_id_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            with (
                TempGitRepo(root / "repo") as repo,
                mock.patch.dict(
                    os.environ,
                    {
                        "EMU_DEV_CLI_WORKFLOW_STATE_DIR": str(root / "state"),
                        "EMU_DEV_CLI_WORKFLOW_CACHE_DIR": str(root / "cache"),
                    },
                ),
            ):
                sid = init_workflow_session(
                    _WORKFLOW_YAML,
                    ["553514805", "--repo", str(repo.path)],
                    state_id_override="-abc123",
                )
                self.assertEqual(sid, "-abc123")
                sf = root / "state" / "test-driven-bug-fixer" / "STATE--abc123.yaml"
                meta = load_state_yaml(sf)["metadata"]
                self.assertTrue(
                    meta["test-target-file"].endswith("test_target_-abc123.txt")
                )


if __name__ == "__main__":
    unittest.main()
