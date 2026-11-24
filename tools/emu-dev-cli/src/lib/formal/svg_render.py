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
"""ProcessRunner-backed 3-tier offline zero-JS SVG renderer for DOT graphs."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from enum import Enum
import math
import os
from pathlib import Path
import shutil
import tempfile
from typing import Final

from core.errors import FormalGateError, SubprocessError
from core.process import ProcessRunner, SubprocessRunner
from lib.formal.dot_svg_codec import (DotGraph, SvgLayoutOptions,
                                      emit_mermaid_state_diagram, parse_dot,
                                      render_chart_html,
                                      render_dot_graph_to_svg, sanitize_svg)

__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)

DEFAULT_GRAPHVIZ_BIN: Final[str] = (
    "/google/bin/releases/graphviz-server-team/tools/graphviz")
DEFAULT_BOXFLOW_BIN: Final[str] = (
    "/google/bin/releases/boxflow-core-cli/boxflow_core.par")
DEFAULT_DOT_CMD: Final[str] = "dot"
DEFAULT_RENDER_TIMEOUT_SEC: Final[float] = 30.0
MAX_DOT_BYTES: Final[int] = 8 * 1024 * 1024
MAX_SVG_BYTES: Final[int] = 16 * 1024 * 1024
_STDERR_PREVIEW_CHARS: Final[int] = 180

__all__ = ("ArtifactOptions", "DEFAULT_BOXFLOW_BIN", "DEFAULT_DOT_CMD",
           "DEFAULT_GRAPHVIZ_BIN", "DEFAULT_RENDER_TIMEOUT_SEC",
           "MAX_DOT_BYTES", "MAX_SVG_BYTES", "RenderBackend",
           "RenderedArtifacts", "SvgRenderResult", "SvgRenderer",
           "SvgToolPaths", "TierAttempt", "render_dot_file_to_artifacts",
           "render_dot_to_artifacts", "write_atomic_text")


class RenderBackend(str, Enum):
    """Supported offline rendering tiers ordered by decreasing fidelity."""

    GRAPHVIZ_LOCAL = "graphviz_local"
    BOXFLOW = "boxflow"
    DOT_CLI = "dot_cli"
    PURE_PYTHON = "pure_python"


@dataclass(frozen=True)
class SvgToolPaths:
    """Explicit or probed tool paths for the 3-tier offline SVG renderer.

    Sentinel contract for `graphviz_bin`, `boxflow_bin`, and `dot_bin`:
      - `None`: probe default BinFS binary path (or `dot` via `PATH`).
      - `""` (empty or whitespace-only): disable that tier explicitly.
      - Bare name (no `/` or `\\`): resolve via `which_fn` (`PATH`).
      - Path containing a separator: check directly as an executable file.
    """

    graphviz_bin: str | None = None
    boxflow_bin: str | None = None
    dot_bin: str | None = None
    prefer_boxflow: bool = False
    boxflow_theme: str = "auto"
    timeout_sec: float = DEFAULT_RENDER_TIMEOUT_SEC

    def __post_init__(self) -> None:
        timeout = self.timeout_sec
        if (isinstance(timeout, bool) or not isinstance(timeout,
                                                        (int, float)) or
                not math.isfinite(timeout) or timeout <= 0.0):
            raise ValueError(
                f"timeout_sec must be finite and > 0, got {timeout!r}")
        for attr in ("graphviz_bin", "boxflow_bin", "dot_bin"):
            val = getattr(self, attr)
            if val is not None and "\x00" in val:
                raise ValueError(f"{attr} must not contain NUL bytes")
        if "\x00" in self.boxflow_theme or not self.boxflow_theme.strip():
            raise ValueError("boxflow_theme must be a non-empty valid string")


@dataclass(frozen=True)
class ArtifactOptions:
    """Immutable filenames and editorial HTML card options for outputs."""

    svg_name: str = "state_graph.svg"
    html_name: str = "chart.html"
    mermaid_name: str | None = "state_graph.mmd"
    title: str | None = None
    subtitle: str = ""
    badge: str = ""
    badge_kind: str = "neutral"
    layout_options: SvgLayoutOptions | None = None


@dataclass(frozen=True)
class TierAttempt:
    """Immutable audit record describing one rendering tier attempt."""

    backend: RenderBackend
    command: tuple[str, ...]
    succeeded: bool
    reason: str
    duration_sec: float = 0.0

    def __post_init__(self) -> None:
        object.__setattr__(self, "command",
                           tuple(str(tok) for tok in self.command))
        object.__setattr__(self, "succeeded", bool(self.succeeded))
        object.__setattr__(self, "reason", str(self.reason))
        object.__setattr__(self, "duration_sec", float(self.duration_sec))


@dataclass(frozen=True)
class SvgRenderResult:
    """Immutable outcome produced by rendering a Graphviz DOT graph."""

    svg_markup: str
    backend: RenderBackend
    mermaid_source: str
    graph: DotGraph
    attempts: tuple[TierAttempt, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "attempts", tuple(self.attempts))


@dataclass(frozen=True)
class RenderedArtifacts:
    """Immutable manifest of atomically written state-graph artifact files."""

    svg_path: Path
    html_path: Path
    mermaid_path: Path | None
    result: SvgRenderResult


def _default_is_executable(path: str, *, os_name: str | None = None) -> bool:
    if not path or "\x00" in path or not os.path.isfile(path):
        return False
    active_os = os.name if os_name is None else os_name
    return True if active_os == "nt" else os.access(path, os.X_OK)


def _validate_filename(name: str, label: str) -> str:
    if "\x00" in name:
        raise FormalGateError(
            f"Invalid {label} filename: NUL byte is disallowed.")
    stripped = name.strip()
    if (not stripped or stripped in (".", "..") or "/" in stripped or
            "\\" in stripped or os.path.basename(stripped) != stripped):
        raise FormalGateError(
            f"Invalid {label} filename {name!r}: must be a bare file name.")
    return stripped


def _read_bounded_utf8(path: Path, max_bytes: int, label: str) -> str:
    """Reads at most `max_bytes` from `path` with strict UTF-8 decoding."""
    try:
        size = path.stat().st_size
        if size > max_bytes:
            raise FormalGateError(
                f"{label} exceeds size limit ({size} > {max_bytes} bytes).")
        with open(path, "rb") as handle:
            raw = handle.read(max_bytes + 1)
    except OSError as exc:
        raise FormalGateError(
            f"Failed to read {label} '{path}': {exc}") from exc
    if len(raw) > max_bytes:
        raise FormalGateError(
            f"{label} exceeds size limit (> {max_bytes} bytes).")
    try:
        return raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise FormalGateError(
            f"Invalid UTF-8 in {label} '{path}': {exc}") from exc


def write_atomic_text(dest: Path, content: str) -> Path:
    """Atomically writes UTF-8 text to `dest`, fsyncing and cleaning temp."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, raw = tempfile.mkstemp(dir=str(dest.parent),
                               prefix=f".{dest.name}.",
                               suffix=".tmp")
    tmp_path: Path | None = Path(raw)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fd = -1
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, dest)
        tmp_path = None
        return dest
    finally:
        if fd >= 0:
            with suppress(OSError):
                os.close(fd)
        if tmp_path is not None:
            with suppress(OSError):
                tmp_path.unlink()


def _summarize_failure(stderr: str, rc: int) -> str:
    preview = " ".join(stderr.strip().split())
    if len(preview) > _STDERR_PREVIEW_CHARS:
        preview = preview[:_STDERR_PREVIEW_CHARS] + "..."
    return f"rc={rc}: {preview}" if preview else f"rc={rc}"


def _read_and_validate_svg(out_path: Path, stdout_fallback: str) -> str:
    raw = ""
    if out_path.is_file() and out_path.stat().st_size > 0:
        raw = _read_bounded_utf8(out_path, MAX_SVG_BYTES, "Generated SVG")
    if not raw.strip() and "<svg" in stdout_fallback.lower():
        if len(stdout_fallback.encode("utf-8")) > MAX_SVG_BYTES:
            raise FormalGateError(
                f"Generated stdout SVG exceeds {MAX_SVG_BYTES} byte cap.")
        raw = stdout_fallback
    if not raw.strip():
        raise FormalGateError("missing_output")
    return sanitize_svg(raw, strict=True)


class SvgRenderer:
    """3-tier offline zero-JS renderer backed by `ProcessRunner`."""

    def __init__(self,
                 runner: ProcessRunner | None = None,
                 *,
                 tool_paths: SvgToolPaths | None = None,
                 which_fn: Callable[[str], str | None] = shutil.which,
                 is_executable_fn: Callable[[str], bool] | None = None) -> None:
        self._runner = runner if runner is not None else SubprocessRunner()
        self._tools = tool_paths or SvgToolPaths()
        self._which = which_fn
        self._is_exec = (is_executable_fn if is_executable_fn is not None else
                         _default_is_executable)

    @property
    def tool_paths(self) -> SvgToolPaths:
        return self._tools

    def _resolve_bin(self, configured: str | None, default_path: str | None,
                     label: str) -> tuple[str | None, str]:
        if configured is not None:
            stripped = configured.strip()
            if not stripped:
                return None, "disabled"
            if "/" not in stripped and "\\" not in stripped:
                found = self._which(stripped)
                if found and self._is_exec(found):
                    return found, "ok"
                return None, f"unavailable ({stripped} not on PATH)"
            if self._is_exec(stripped):
                return stripped, "ok"
            return None, f"unavailable ({stripped})"
        candidate = (default_path
                     if default_path is not None else self._which(label))
        if candidate and self._is_exec(candidate):
            return candidate, "ok"
        missing = default_path if default_path is not None else (
            f"{label} not on PATH")
        return None, f"unavailable ({missing})"

    def _resolve_backend_exe(self,
                             backend: RenderBackend) -> tuple[str | None, str]:
        if backend is RenderBackend.GRAPHVIZ_LOCAL:
            return self._resolve_bin(self._tools.graphviz_bin,
                                     DEFAULT_GRAPHVIZ_BIN, "graphviz")
        if backend is RenderBackend.BOXFLOW:
            return self._resolve_bin(self._tools.boxflow_bin,
                                     DEFAULT_BOXFLOW_BIN, "boxflow")
        if backend is RenderBackend.DOT_CLI:
            return self._resolve_bin(self._tools.dot_bin, None, DEFAULT_DOT_CMD)
        raise ValueError(f"Unsupported external backend: {backend!r}")

    def _invoke_tier(
            self,
            backend: RenderBackend,
            cmd: tuple[str, ...],
            out_path: Path,
            *,
            allow_stdout_fallback: bool = False
    ) -> tuple[str | None, TierAttempt]:
        try:
            res = self._runner.run(cmd,
                                   timeout_sec=self._tools.timeout_sec,
                                   check=False,
                                   kill_process_group=True)
        except (OSError, SubprocessError) as exc:
            return None, TierAttempt(backend, cmd, False,
                                     f"runner_error: {exc}")
        if res.timed_out:
            msg = f"timed_out ({self._tools.timeout_sec:.1f}s)"
            return None, TierAttempt(backend, cmd, False, msg, res.duration_sec)
        if not res.ok:
            msg = _summarize_failure(res.stderr, res.returncode)
            return None, TierAttempt(backend, cmd, False, msg, res.duration_sec)
        try:
            fallback = res.stdout if allow_stdout_fallback else ""
            svg = _read_and_validate_svg(out_path, fallback)
        except (FormalGateError, OSError) as exc:
            msg = f"invalid_or_unsafe_svg: {exc}"
            return None, TierAttempt(backend, cmd, False, msg, res.duration_sec)
        return svg, TierAttempt(backend, cmd, True, "ok", res.duration_sec)

    def _run_external_backend(self, backend: RenderBackend, exe: str,
                              dot_file: Path, mmd_file: Path,
                              tmp_dir: Path) -> tuple[str | None, TierAttempt]:
        if backend is RenderBackend.GRAPHVIZ_LOCAL:
            out_svg = tmp_dir / "graphviz.svg"
            cmd = (exe, "--run_locally", "--format=svg", f"--input={dot_file}",
                   f"--output={out_svg}")
            return self._invoke_tier(backend, cmd, out_svg)
        if backend is RenderBackend.BOXFLOW:
            out_svg = tmp_dir / "boxflow.svg"
            cmd = (exe, f"--input={mmd_file}", f"--output={out_svg}",
                   "--format=svg", f"--theme={self._tools.boxflow_theme}")
            return self._invoke_tier(backend, cmd, out_svg)
        if backend is RenderBackend.DOT_CLI:
            out_svg = tmp_dir / "dot.svg"
            cmd = (exe, "-Tsvg", str(dot_file), "-o", str(out_svg))
            return self._invoke_tier(backend,
                                     cmd,
                                     out_svg,
                                     allow_stdout_fallback=True)
        raise ValueError(f"Unsupported external backend: {backend!r}")

    def render(
            self,
            dot_source: str,
            *,
            title: str | None = None,
            layout_options: SvgLayoutOptions | None = None) -> SvgRenderResult:
        """Renders `dot_source` to a validated zero-JS `<svg>` with fallback."""
        if not isinstance(dot_source, str):
            raise FormalGateError("DOT source must be a string.")
        encoded_size = len(dot_source.encode("utf-8"))
        if encoded_size > MAX_DOT_BYTES:
            raise FormalGateError(
                f"DOT source exceeds size limit ({encoded_size} > "
                f"{MAX_DOT_BYTES} bytes).")
        graph = parse_dot(dot_source)
        opt_title = layout_options.title if layout_options is not None else None
        effective_title = title if title is not None else opt_title
        mermaid_src = emit_mermaid_state_diagram(graph, title=effective_title)
        order = ((RenderBackend.BOXFLOW, RenderBackend.GRAPHVIZ_LOCAL,
                  RenderBackend.DOT_CLI) if self._tools.prefer_boxflow else
                 (RenderBackend.GRAPHVIZ_LOCAL, RenderBackend.BOXFLOW,
                  RenderBackend.DOT_CLI))
        attempts: list[TierAttempt] = []
        if graph.node_count > 0:
            resolved = [(b, *self._resolve_backend_exe(b)) for b in order]
            if any(exe is not None for _, exe, _ in resolved):
                dot_clean = dot_source.removeprefix("\ufeff")
                with tempfile.TemporaryDirectory(
                        prefix="emu_svg_render_") as staging:
                    tmp = Path(staging)
                    dot_file = tmp / "input.dot"
                    mmd_file = tmp / "input.mmd"
                    dot_file.write_text(dot_clean, encoding="utf-8")
                    mmd_file.write_text(mermaid_src, encoding="utf-8")
                    for backend, exe, status in resolved:
                        if exe is None:
                            attempts.append(
                                TierAttempt(backend, (), False, status))
                            continue
                        svg, attempt = self._run_external_backend(
                            backend, exe, dot_file, mmd_file, tmp)
                        attempts.append(attempt)
                        if svg is not None:
                            return SvgRenderResult(svg, backend, mermaid_src,
                                                   graph, tuple(attempts))
            else:
                for backend, _, status in resolved:
                    attempts.append(TierAttempt(backend, (), False, status))
        if layout_options is None:
            opts = SvgLayoutOptions(title=effective_title)
        elif effective_title is not None and layout_options.title is None:
            opts = replace(layout_options, title=effective_title)
        else:
            opts = layout_options
        clean_svg = sanitize_svg(render_dot_graph_to_svg(graph, options=opts),
                                 strict=True)
        attempts.append(TierAttempt(RenderBackend.PURE_PYTHON, (), True, "ok"))
        return SvgRenderResult(clean_svg, RenderBackend.PURE_PYTHON,
                               mermaid_src, graph, tuple(attempts))


def _resolve_artifact_names(
        opts: ArtifactOptions) -> tuple[str, str, str | None]:
    safe_svg = _validate_filename(opts.svg_name, "svg")
    safe_html = _validate_filename(opts.html_name, "html")
    safe_mmd = (_validate_filename(opts.mermaid_name, "mermaid")
                if opts.mermaid_name is not None else None)
    names = [safe_svg, safe_html] + ([safe_mmd] if safe_mmd is not None else [])
    if len(set(names)) != len(names):
        raise FormalGateError(
            f"Duplicate artifact output filenames are disallowed: {names!r}")
    return safe_svg, safe_html, safe_mmd


def render_dot_to_artifacts(
        dot_source: str,
        output_dir: Path | str,
        *,
        options: ArtifactOptions | None = None,
        renderer: SvgRenderer | None = None) -> RenderedArtifacts:
    """Renders DOT source and atomically writes `.svg`, `.html`, and `.mmd`."""
    opts = options or ArtifactOptions()
    safe_svg, safe_html, safe_mmd = _resolve_artifact_names(opts)
    active = renderer if renderer is not None else SvgRenderer()
    result = active.render(dot_source,
                           title=opts.title,
                           layout_options=opts.layout_options)
    opt_title = (opts.layout_options.title
                 if opts.layout_options is not None else None)
    resolved_title = (opts.title or opt_title or result.graph.name or
                      "State Graph")
    html_text = render_chart_html(result.svg_markup,
                                  title=resolved_title,
                                  subtitle=opts.subtitle,
                                  badge=opts.badge,
                                  badge_kind=opts.badge_kind,
                                  strict_svg=True)
    out_root = Path(output_dir)
    svg_path = write_atomic_text(out_root / safe_svg, result.svg_markup)
    html_path = write_atomic_text(out_root / safe_html, html_text)
    mmd_path = (write_atomic_text(out_root / safe_mmd, result.mermaid_source)
                if safe_mmd is not None else None)
    return RenderedArtifacts(svg_path, html_path, mmd_path, result)


def render_dot_file_to_artifacts(
        dot_path: Path | str,
        output_dir: Path | str,
        *,
        options: ArtifactOptions | None = None,
        renderer: SvgRenderer | None = None,
        runner: ProcessRunner | None = None,
        tool_paths: SvgToolPaths | None = None,
        which_fn: Callable[[str], str | None] = shutil.which,
        is_executable_fn: Callable[[str], bool] | None = None
) -> RenderedArtifacts:
    """Reads `dot_path` and emits zero-JS `state_graph.svg` and `chart.html`."""
    source_path = Path(dot_path)
    if not source_path.is_file():
        raise FormalGateError(f"DOT input file does not exist: {source_path}")
    dot_source = _read_bounded_utf8(source_path, MAX_DOT_BYTES, "DOT file")
    active = renderer if renderer is not None else SvgRenderer(
        runner=runner,
        tool_paths=tool_paths,
        which_fn=which_fn,
        is_executable_fn=is_executable_fn)
    return render_dot_to_artifacts(dot_source,
                                   output_dir,
                                   options=options,
                                   renderer=active)
