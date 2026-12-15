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
"""Pure zero-I/O stdin/fd-duplication helpers for `git commit -F -`."""

from __future__ import annotations

from collections.abc import Sequence
import posixpath
import re
from typing import Final, TYPE_CHECKING

from commands.harness.commit_stdin_blocks import (
    PIPE_OPS,
    enclosing_redirect_pairs,
    scan_compound_blocks,
    split_enclosing_compound_redirects,
)
from commands.harness.upload_sibling_policy import (
    is_absolute_path_literal,
    token_is_dynamic,
)
from core.shell_segments import STDIN_PATH_ALIASES

if TYPE_CHECKING:
    from core.shell_lexer import ShellLexResult, ShellRedirect
    from core.shell_segments import ScannedShellSegment

__PURE_ZERO_IO__: Final[bool] = True

_STDIN_REDIRECT_OPS: Final[frozenset[str]] = frozenset(
    {"<", "<>", "<<", "<<-", "<<<", "<&"})
_DEFAULT_FD1_OPS: Final[frozenset[str]] = frozenset({">", ">>", ">|", ">&"})
_HEREDOC_ESC_RE: Final[re.Pattern[str]] = re.compile(r"\\(\n|[$`\\])")
_PROC_ROOT_PREFIX_RE: Final[re.Pattern[str]] = re.compile(
    r"\A/proc/(self|thread-self|\d+)(?:/task/(\d+))?/root(?=/|\Z)")
_PROC_CWD_PATH_RE: Final[re.Pattern[str]] = re.compile(
    r"\A/proc/(?:self|thread-self|\d+)(?:/task/\d+)?/cwd(?:/|\Z)")
_FD_PATH_RE: Final[re.Pattern[str]] = re.compile(
    r"\A/(?:dev/fd/\d+|proc/(?:self|thread-self|\d+)(?:/task/\d+)?/fd/\d+)\Z")
_SPECIAL_FD_PATHS: Final[frozenset[str]] = frozenset(
    {"/dev/stdout", "/dev/stderr"})
_STDIN_HINT: Final[str] = "Pass a literal message with '-m' or file to '-F'."


def classify_posix_fd_path(raw: str, base_cwd: str) -> str | None:
    """Returns `'stdin'`, `'fd'`, or `None` for normalized POSIX fd paths."""
    if is_absolute_path_literal(raw) and not raw.startswith("/"):
        return None
    if not raw.startswith("/"):
        if not base_cwd:
            return None
        joined = f"{base_cwd.rstrip('/')}/{raw}"
    else:
        joined = raw
    norm = posixpath.normpath(joined)
    if norm.startswith("//"):
        norm = "/" + norm.lstrip("/")
    other_pid_root = False
    for _ in range(16):
        match = _PROC_ROOT_PREFIX_RE.match(norm)
        if not match:
            break
        if match.group(1).isdigit() or match.group(2) is not None:
            other_pid_root = True
        norm = norm[match.end():] or "/"
    else:
        return "fd"
    if _PROC_CWD_PATH_RE.match(norm):
        return "fd"
    if norm in STDIN_PATH_ALIASES or norm == "/proc/thread-self/fd/0":
        return "fd" if other_pid_root else "stdin"
    if _FD_PATH_RE.match(norm) or norm in _SPECIAL_FD_PATHS:
        return "fd"
    return None


def decode_unquoted_heredoc(body: str) -> str:
    """Decodes POSIX line-continuation and `\\$`/`\\``/`\\\\` inside heredocs."""
    return _HEREDOC_ESC_RE.sub(
        lambda m: "" if m.group(1) == "\n" else m.group(1), body)


def _canon_fd(raw: str | None) -> str | None:
    if raw is None:
        return "0"
    return (raw.lstrip("0") or "0") if raw.isascii() and raw.isdigit() else None


def _redir_target_fd(redir: ShellRedirect) -> str | None:
    if redir.fd is not None:
        return _canon_fd(redir.fd)
    return "1" if redir.operator in _DEFAULT_FD1_OPS else "0"


def _dup_source(redir: ShellRedirect) -> tuple[str | None, bool, bool]:
    """Returns `(src_fd, close_src, is_dynamic)` for `<&` / `>&` duplication."""
    tok = redir.target_token
    raw = (None if (tok is None or token_is_dynamic(tok)) else
           tok.unquoted_literal_value)
    if raw is None:
        return (None, False, True)
    if raw == "-":
        return (None, False, False)
    if raw.endswith("-") and len(raw) > 1:
        return (_canon_fd(raw[:-1]), True, False)
    return (_canon_fd(raw), False, False)


def _is_var_fd_input_redir(redir: ShellRedirect) -> bool:
    """Returns True when a `{var}` redirect can populate a readable fd."""
    if redir.operator in _STDIN_REDIRECT_OPS:
        return True
    if redir.operator == ">&":
        src, _, is_dyn = _dup_source(redir)
        return is_dyn or src is not None
    return False


def _step_fd(
    redir: ShellRedirect,
    table: dict[str, tuple[str, ShellRedirect]],
    *,
    store_inline: bool,
) -> str | None:
    """Applies one redirect to `table`; returns error message on hazard."""
    if redir.fd_is_var:
        if _is_var_fd_input_redir(redir):
            lbl = redir.fd or "{var}"
            return f"auto-allocated variable fd redirect '{lbl}' cannot be verified. {_STDIN_HINT}"
        return None
    op = redir.operator
    if op in ("&>", "&>>"):
        table.pop("1", None)
        table.pop("2", None)
        return None
    fd = _redir_target_fd(redir)
    if fd is None:
        return None
    if op in ("<<", "<<-", "<<<"):
        if store_inline:
            table[fd] = ("hs" if op == "<<<" else "hd", redir)
        else:
            table.pop(fd, None)
        return None
    if op in ("<", "<>", ">", ">>", ">|"):
        table.pop(fd, None)
        return None
    if op not in ("<&", ">&"):
        return None
    src, move, is_dyn = _dup_source(redir)
    if is_dyn:
        if fd == "0":
            return f"dynamic stdin redirect '{op}' cannot be verified. {_STDIN_HINT}"
        table[fd] = ("dyn", redir)
        return None
    entry = table.get(src) if src is not None else None
    if entry is not None:
        table[fd] = entry
    else:
        table.pop(fd, None)
    if move and src is not None and src != fd:
        table.pop(src, None)
    return None


def _apply_fd_redirects(
    redirects: Sequence[ShellRedirect],
    table: dict[str, tuple[str, ShellRedirect]],
    *,
    store_inline: bool = True,
) -> str | None:
    for redir in redirects:
        if (err := _step_fd(redir, table,
                            store_inline=store_inline)) is not None:
            return err
    return None


def extract_stdin_payload(
    redirects: Sequence[ShellRedirect],
    *,
    outer_redirects: Sequence[ShellRedirect] = (),
    piped_stdin: bool = False,
) -> tuple[str | None, str | None, str | None]:
    """Returns `(body, label, error)` for the winning stdin heredoc/herestring."""
    inline: dict[str, tuple[str, ShellRedirect]] = {}
    if (err := _apply_fd_redirects(outer_redirects, inline)) is not None:
        return (None, None, err)
    if piped_stdin:
        inline.pop("0", None)
    if (err := _apply_fd_redirects(redirects, inline)) is not None:
        return (None, None, err)
    kind, winning = inline.get("0", ("", None))
    if kind == "dyn" and winning is not None:
        return (
            None, None,
            f"dynamic stdin redirect '{winning.operator}' cannot be verified. {_STDIN_HINT}"
        )
    if kind == "hs":
        if winning is None or winning.herestring is None:
            return (None, None,
                    f"missing herestring for commit stdin. {_STDIN_HINT}")
        hs = winning.herestring
        wt = hs.word_token
        if wt is not None and wt.has_nul_byte:
            return (None, None,
                    f"herestring contains a NUL byte. {_STDIN_HINT}")
        if hs.missing_word or (wt is not None and wt.unterminated):
            return (None, None, f"unterminated herestring. {_STDIN_HINT}")
        if wt is not None and wt.has_tilde_prefix:
            return (
                None, None,
                f"dynamic herestring with unquoted tilde prefix. {_STDIN_HINT}")
        if hs.has_dynamic_expansion or hs.unquoted_literal_value is None:
            return (
                None, None,
                f"dynamic herestring expansion cannot be verified. {_STDIN_HINT}"
            )
        body, label = hs.unquoted_literal_value, "herestring"
    elif kind == "hd":
        if winning is None or winning.heredoc is None:
            return (None, None,
                    f"missing heredoc for commit stdin. {_STDIN_HINT}")
        hd = winning.heredoc
        if hd.unterminated:
            return (None, None,
                    f"unterminated heredoc delimiter. {_STDIN_HINT}")
        if hd.has_dynamic_expansion:
            return (
                None, None,
                f"dynamic heredoc expansion cannot be verified; use <<'EOF'. {_STDIN_HINT}"
            )
        body = hd.body_text if hd.delimiter_quoted else decode_unquoted_heredoc(
            hd.body_text)
        label = "heredoc"
    else:
        return (None, None, None)
    if "\x00" in body:
        return (None, None, f"{label} contains a NUL byte. {_STDIN_HINT}")
    return (body, label, None)


def _apply_exec_seg(seg: ScannedShellSegment,
                    table: dict[str, tuple[str, ShellRedirect]]) -> bool:
    """Marks fd keys opened by a standalone `exec`; True on `{var}` input."""
    for redir in seg.redirects:
        if redir.fd_is_var:
            if _is_var_fd_input_redir(redir):
                return True
            continue
        fd = _redir_target_fd(redir)
        if fd is None:
            continue
        op = redir.operator
        if op in ("<&", ">&"):
            src, _, is_dyn = _dup_source(redir)
            if is_dyn or src is not None or (op == "<&" and fd == "0"):
                table[fd] = ("exec", redir)
        elif op in _STDIN_REDIRECT_OPS:
            table[fd] = ("exec", redir)
    return False


def _is_exec_candidate(prev: ScannedShellSegment,
                       seg: ScannedShellSegment) -> bool:
    return (prev.depth == seg.depth and prev.is_exec_builtin and
            prev.executable is None and
            prev.subshell_depth <= seg.subshell_depth)


def _has_exec_taint_timeline(
    seg_idx: int,
    seg: ScannedShellSegment,
    segments: Sequence[ScannedShellSegment],
    lex_result: ShellLexResult,
) -> bool:
    """Replays `exec`, pipe, and compound redirects in block-entry order."""
    span = seg.source_span
    assert span is not None
    blocks = scan_compound_blocks(lex_result.tokens)
    enc = [
        b for b in blocks
        if b.open_start <= span.start and span.end <= b.close_end
    ]
    loops = [b for b in enc if b.kind == "loop"]
    events: list[tuple[int, int, int, str, object]] = [
        (b.open_start, 0, 0, "pipe", b) for b in enc if b.is_piped
    ]
    for owner, cr in enclosing_redirect_pairs(span.start, span.end, lex_result,
                                              blocks):
        events.append((owner.open_start, 1, cr.start, "redir", cr))
    in_func = seg.enclosing_function is not None
    for idx, prev in enumerate(segments):
        if idx == seg_idx or not _is_exec_candidate(prev, seg):
            continue
        if idx < seg_idx:
            events.append((prev.start, 2, idx, "exec", prev))
        elif in_func:
            events.append((-1, 0, idx, "exec", prev))
        elif (owner_loops := [
                b for b in loops
                if b.open_start <= prev.start and prev.end <= b.close_end
        ]):
            events.append((max(owner_loops,
                               key=lambda b: b.open_start).open_start, 2, idx,
                           "exec", prev))
    events.sort(key=lambda x: (x[0], x[1], x[2]))
    table: dict[str, tuple[str, ShellRedirect]] = {}
    for _, _, _, kind, payload in events:
        if kind == "pipe":
            table.pop("0", None)
        elif kind == "exec":
            if _apply_exec_seg(payload, table):  # type: ignore[arg-type]
                return True
        elif _step_fd(payload, table,
                      store_inline=False) is not None:  # type: ignore[arg-type]
            return True
    if span.separator_before in PIPE_OPS:
        table.pop("0", None)
    if _apply_fd_redirects(seg.redirects, table,
                           store_inline=False) is not None:
        return True
    return "0" in table


def has_prior_exec_stdin_redirect(
    seg_idx: int,
    seg: ScannedShellSegment,
    segments: Sequence[ScannedShellSegment],
    *,
    pre_pipe: Sequence[ShellRedirect] = (),
    post_pipe: Sequence[ShellRedirect] = (),
    lex_result: ShellLexResult | None = None,
) -> bool:
    """True when a standalone `exec` populates `seg`'s stdin fd."""
    if lex_result is not None and seg.depth == 0 and seg.source_span is not None:
        return _has_exec_taint_timeline(seg_idx, seg, segments, lex_result)
    in_func = seg.enclosing_function is not None
    execs = [
        p for i, p in enumerate(segments) if i != seg_idx and
        (i < seg_idx or in_func) and _is_exec_candidate(p, seg)
    ]
    table: dict[str, tuple[str, ShellRedirect]] = {}
    if any(
            _apply_exec_seg(p, table)
            for p in execs
            if p.brace_depth == 0 and p.subshell_depth == 0):
        return True
    if _apply_fd_redirects(pre_pipe, table, store_inline=False) is not None:
        return True
    if seg.piped_from_previous:
        table.pop("0", None)
    if _apply_fd_redirects(post_pipe, table, store_inline=False) is not None:
        return True
    if any(
            _apply_exec_seg(p, table)
            for p in execs
            if p.brace_depth > 0 or p.subshell_depth > 0):
        return True
    if _apply_fd_redirects(seg.redirects, table,
                           store_inline=False) is not None:
        return True
    return "0" in table


__all__: Final[tuple[str, ...]] = (
    "classify_posix_fd_path",
    "decode_unquoted_heredoc",
    "extract_stdin_payload",
    "has_prior_exec_stdin_redirect",
    "split_enclosing_compound_redirects",
)
