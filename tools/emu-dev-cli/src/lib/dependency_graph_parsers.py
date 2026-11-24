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
"""Pure zero-I/O language import/include parsers and POSIX path helpers."""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import PurePosixPath
import re
from typing import Final

__PURE_ZERO_IO__: Final[bool] = True

# Ordered to mirror `BUILD.bazel` `imports = ["src", ".", "workflows"]`.
PYTHON_PACKAGE_SEARCH_ROOTS: Final[tuple[str, ...]] = ("src", ".", "workflows")
PACKAGE_ROOT_MARKERS: Final[tuple[str, ...]] = (
    "BUILD.bazel",
    "BUILD",
    "pyproject.toml",
)
COMPANION_HEADER_EXTENSIONS: Final[tuple[str, ...]] = (
    ".h",
    ".hpp",
    ".hh",
    ".inc",
    ".inl",
)

PYTHON_EXTENSIONS: Final[frozenset[str]] = frozenset({".py", ".pyi"})
CPP_SOURCE_EXTENSIONS: Final[frozenset[str]] = frozenset(
    {".c", ".cc", ".cpp", ".cxx", ".m", ".mm"})
CPP_HEADER_EXTENSIONS: Final[frozenset[str]] = frozenset(
    (*COMPANION_HEADER_EXTENSIONS, ".hxx"))
CPP_EXTENSIONS: Final[frozenset[str]] = (CPP_SOURCE_EXTENSIONS |
                                         CPP_HEADER_EXTENSIONS)
TS_JS_EXTENSIONS: Final[frozenset[str]] = frozenset(
    {".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"})
JVM_EXTENSIONS: Final[frozenset[str]] = frozenset({".kt", ".java"})
GO_EXTENSIONS: Final[frozenset[str]] = frozenset({".go"})
_HEX_DIGITS: Final[frozenset[str]] = frozenset("0123456789abcdefABCDEF")

_PY_FROM_RE: Final[re.Pattern[str]] = re.compile(
    r"^[ \t]*from[ \t]+(\.*[A-Za-z0-9_.]*)[ \t]+import[ \t]+"
    r"(?:\(([^)]*)\)|([^\r\n#\\]+))",
    re.MULTILINE)
_PY_IMPORT_RE: Final[re.Pattern[str]] = re.compile(
    r"^[ \t]*import[ \t]+([A-Za-z0-9_., \t]+)", re.MULTILINE)
_CPP_INCLUDE_RE: Final[re.Pattern[str]] = re.compile(
    r'^[ \t]*#[ \t]*include[ \t]*"([^"\r\n]+)"', re.MULTILINE)
_TS_FROM_RE: Final[re.Pattern[str]] = re.compile(
    r"""(?:\bimport|\bexport)(?:\s+type\b)?"""
    r"""(?:\s*\*(?:\s+as\s+[\w$]+)?|\s*\{[^}]*\}|"""
    r"""\s+[\w$]+(?:\s*,\s*(?:\{[^}]*\}|\*\s+as\s+[\w$]+))?)"""
    r"""\s*from\s*(['"])([^'"\r\n]+)\1""", re.DOTALL)
_TS_BARE_RE: Final[re.Pattern[str]] = re.compile(
    r"""\bimport\s*(['"])([^'"\r\n]+)\1""")
_TS_DYN_RE: Final[re.Pattern[str]] = re.compile(
    r"""\b(?:import|require)\s*\(\s*(['"])([^'"\r\n]+)\1\s*\)""")
_JVM_IMPORT_RE: Final[re.Pattern[str]] = re.compile(
    r"^[ \t]*import[ \t]+(?:static[ \t]+)?([A-Za-z0-9_.`$*]+)"
    r"(?:[ \t]+as[ \t]+[A-Za-z0-9_`$]+)?[ \t]*;?", re.MULTILINE)
_GO_SINGLE_RE: Final[re.Pattern[str]] = re.compile(
    r"""^[ \t]*import[ \t]+(?:[A-Za-z0-9_.]*[ \t]+)?["`]([^"`\r\n]+)["`]""",
    re.MULTILINE)
_GO_GROUP_RE: Final[re.Pattern[str]] = re.compile(
    r"^[ \t]*import[ \t]*\((.*?)\)", re.MULTILINE | re.DOTALL)
_GO_ITEM_RE: Final[re.Pattern[str]] = re.compile(
    r"""(?:[A-Za-z0-9_.]*[ \t]+)?["`]([^"`\r\n]+)["`]""")
_GO_MOD_RE: Final[re.Pattern[str]] = re.compile(
    r"^[ \t]*module[ \t]+([^\r\n]+)", re.MULTILINE)


@dataclass(frozen=True)
class PythonImportSpec:
    """Normalized Python `import` / `from ... import ...` specification.

    `is_star` records wildcard `from pkg import *` statements for downstream
    callers without reparsing source text.
    """

    level: int
    module: str
    imported_names: tuple[str, ...] = ()
    is_star: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "imported_names", tuple(self.imported_names))


def normalize_repo_path(path: str) -> str:
    """Normalizes a repo-relative POSIX path without filesystem I/O.

    Strips redundant `.` and empty segments; raises `ValueError` on NUL bytes
    or `..` traversal escaping above the repository root.
    """
    if "\x00" in path:
        raise ValueError(
            f"Repository path {path!r} must not contain null bytes; "
            "pass a repository-relative POSIX path without NUL bytes or "
            "leading '..' segments.")
    parts: list[str] = []
    for seg in path.replace("\\", "/").split("/"):
        if not seg or seg == ".":
            continue
        if seg == "..":
            if not parts:
                raise ValueError(
                    f"Path escapes repository root: {path!r}; "
                    "pass a repository-relative POSIX path without NUL bytes "
                    "or leading '..' segments.")
            parts.pop()
            continue
        parts.append(seg)
    return "/".join(parts)


def join_repo_path(base_dir: str, rel_spec: str) -> str | None:
    """Joins `base_dir` and `rel_spec`, returning `None` on root escape."""
    if not rel_spec or "\x00" in rel_spec:
        return None
    parts = [p for p in base_dir.split("/") if p and p != "."]
    for seg in rel_spec.replace("\\", "/").split("/"):
        if not seg or seg == ".":
            continue
        if seg == "..":
            if not parts:
                return None
            parts.pop()
            continue
        parts.append(seg)
    return "/".join(parts)


def parent_dir(rel_path: str) -> str:
    """Returns POSIX parent directory (`""` for top-level files)."""
    normalized = normalize_repo_path(rel_path)
    if "/" not in normalized:
        return ""
    return str(PurePosixPath(normalized).parent)


def path_suffix(rel_path: str) -> str:
    """Returns lowercase extension of `rel_path` (`""` when absent)."""
    return PurePosixPath(rel_path).suffix.lower()


def is_test_filename(rel_path: str) -> bool:
    """Returns True for `.go`/`.kt`/`.java` test filenames (others False)."""
    name = PurePosixPath(rel_path).name
    low = name.lower()
    if low.endswith("_test.go"):
        return True
    if not low.endswith((".kt", ".java")):
        return False
    stem = name[:name.rfind(".")]
    stem_low = stem.lower()
    if stem_low.endswith(
        ("_test", "_unittest")) or stem_low.startswith("test_"):
        return True
    if stem.endswith(("Test", "Tests")) and len(stem) > 4:
        return True
    return stem.startswith("Test") and len(stem) > 4 and stem[4].isupper()


def _skip_quoted(source: str, idx: int, quote: str, escape: bool,
                 stop_nl: bool) -> int:
    n = len(source)
    idx += 1
    while idx < n:
        cur = source[idx]
        if escape and cur == "\\" and idx + 1 < n:
            idx += 2
            continue
        idx += 1
        if cur == quote or (stop_nl and cur == "\n"):
            break
    return idx


_REGEX_PREV_CHARS: Final[frozenset[str]] = frozenset("([{},;=!&|?:~+-*%<>^")
_REGEX_PREV_KW: Final[frozenset[str]] = frozenset(
    "await case delete do else in instanceof new of return throw typeof "
    "void yield".split())


def _can_start_js_regex(prev_text: list[str]) -> bool:
    for idx in range(len(prev_text) - 1, -1, -1):
        stripped = prev_text[idx].rstrip()
        if not stripped:
            continue
        last = stripped[-1]
        if last in _REGEX_PREV_CHARS:
            return True
        if last.isalnum() or last in ("_", "$"):
            tail = "".join(prev_text[max(0, idx - 31):idx + 1]).rstrip()
            end = len(tail)
            start = end
            while start > 0 and (tail[start - 1].isalnum() or
                                 tail[start - 1] in ("_", "$")):
                start -= 1
            return tail[start:end] in _REGEX_PREV_KW
        return False
    return True


def _skip_js_regex(source: str, idx: int) -> int:
    n = len(source)
    cur = idx + 1
    in_class = False
    while cur < n:
        c = source[cur]
        if c == "\n":
            return idx + 1
        if c == "\\" and cur + 1 < n and source[cur + 1] != "\n":
            cur += 2
            continue
        if c == "[":
            in_class = True
        elif c == "]" and in_class:
            in_class = False
        elif c == "/" and not in_class:
            return cur + 1
        cur += 1
    return idx + 1


def _skip_triple_quote(source: str, idx: int, *, escape: bool) -> int:
    cur, n = idx + 3, len(source)
    while cur < n:
        if escape and source[cur] == "\\":
            cur += 2
        elif source.startswith('"""', cur):
            return cur + 3
        else:
            cur += 1
    return n


def _skip_cpp_raw_string(source: str, idx: int) -> int | None:
    if not source.startswith('R"', idx):
        return None
    if idx > 0 and source[idx - 1].isalnum():
        pfx = source[max(0, idx - 2):idx]
        if pfx not in ("u8", "u", "U", "L") and not (
                len(pfx) == 2 and pfx[1] in "uUL" and not pfx[0].isalnum()):
            return None
    open_p = source.find("(", idx + 2, min(len(source), idx + 19))
    delim = "" if open_p == -1 else source[idx + 2:open_p]
    if open_p == -1 or any(c.isspace() or c in ")\\" for c in delim):
        return None
    end = source.find(f"){delim}\"", open_p + 1)
    return len(source) if end == -1 else end + len(delim) + 2


def strip_clike_comments(
    source: str, *, nested_block_comments: bool = False,
    allow_triple_double: bool = False, escape_triple_double: bool = False,
    allow_backtick_strings: bool = True, escape_in_backticks: bool = True,
    allow_digit_separator: bool = False, allow_regex_literals: bool = False,
    allow_cpp_raw_strings: bool = False, mask_multiline_strings: bool = False,
) -> str:
    """Replaces C-like `//` and `/* ... */` comments preserving line breaks."""
    out: list[str] = []
    idx, n = 0, len(source)
    while idx < n:
        ch = source[idx]
        if allow_triple_double and source.startswith('"""', idx):
            nxt = _skip_triple_quote(source, idx, escape=escape_triple_double)
            seg = source[idx:nxt]
            out.append("\n" * seg.count("\n") if mask_multiline_strings else seg)
            idx = nxt
            continue
        if allow_cpp_raw_strings and ch == "R":
            nxt_raw = _skip_cpp_raw_string(source, idx)
            if nxt_raw is not None:
                seg = source[idx:nxt_raw]
                out.append("\n" * seg.count("\n") if mask_multiline_strings else seg)
                idx = nxt_raw
                continue
        if (allow_digit_separator and ch == "'" and 0 < idx < n - 1 and
                source[idx - 1] in _HEX_DIGITS and source[idx + 1] in _HEX_DIGITS):
            out.append(ch); idx += 1; continue
        if ch in ('"', "'"):
            nxt = _skip_quoted(source, idx, ch, escape=True, stop_nl=True)
            out.append(source[idx:nxt]); idx = nxt; continue
        if allow_backtick_strings and ch == "`":
            nxt = _skip_quoted(source, idx, "`", escape=escape_in_backticks, stop_nl=False)
            out.append(source[idx:nxt]); idx = nxt; continue
        if ch == "/" and idx + 1 < n and source[idx + 1] == "/":
            nl = source.find("\n", idx + 2)
            idx = n if nl == -1 else nl
            continue
        if ch == "/" and idx + 1 < n and source[idx + 1] == "*":
            depth = 1
            idx += 2
            emitted_sep = False
            while idx < n and depth > 0:
                pair = source[idx:idx + 2]
                if nested_block_comments and pair == "/*":
                    depth += 1
                    idx += 2
                elif pair == "*/":
                    depth -= 1
                    idx += 2
                else:
                    out.append("\n" if source[idx] == "\n" else " ")
                    emitted_sep = True
                    idx += 1
            if not emitted_sep:
                out.append(" ")
            continue
        if allow_regex_literals and ch == "/" and _can_start_js_regex(out):
            nxt = _skip_js_regex(source, idx)
            out.append(source[idx:nxt])
            idx = nxt
            continue
        out.append(ch)
        idx += 1
    return "".join(out)


def _dedupe_ordered(items: list[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    ordered: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            ordered.append(item)
    return tuple(ordered)


def _fallback_python_imports(source: str) -> tuple[PythonImportSpec, ...]:
    specs: list[PythonImportSpec] = []
    for m in _PY_FROM_RE.finditer(source):
        target = m.group(1)
        level = len(target) - len(target.lstrip("."))
        module = target[level:]
        if module == "__future__":
            continue
        raw_group = m.group(2) if m.group(2) is not None else m.group(3)
        raw_names = " ".join(
            ln.split("#", 1)[0] for ln in raw_group.splitlines()).strip()
        if "*" in raw_names:
            specs.append(
                PythonImportSpec(level=level, module=module, is_star=True))
            continue
        names = tuple(
            chunk.strip().split()[0]
            for chunk in raw_names.split(",")
            if chunk.strip() and chunk.strip().split()[0].isidentifier())
        specs.append(
            PythonImportSpec(level=level, module=module, imported_names=names))
    for m in _PY_IMPORT_RE.finditer(source):
        for chunk in m.group(1).split(","):
            mod = chunk.strip().split()[0] if chunk.strip() else ""
            if mod and mod != "__future__":
                specs.append(PythonImportSpec(level=0, module=mod))
    return tuple(specs)


def extract_python_imports(source: str) -> tuple[PythonImportSpec, ...]:
    """Extracts Python imports via `ast.parse`, with syntax-error fallback."""
    if not source:
        return ()
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return _fallback_python_imports(source)
    specs: list[PythonImportSpec] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name and alias.name != "__future__":
                    specs.append(PythonImportSpec(level=0, module=alias.name))
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level == 0 and mod == "__future__":
                continue
            is_star = any(alias.name == "*" for alias in node.names)
            names = tuple(
                a.name for a in node.names if a.name and a.name != "*")
            specs.append(
                PythonImportSpec(node.level, mod, names, is_star=is_star))
    return tuple(specs)


def extract_cpp_includes(source: str) -> tuple[str, ...]:
    """Extracts quoted `#include "..."` directives ignoring comments."""
    if not source:
        return ()
    cleaned = strip_clike_comments(source, allow_backtick_strings=False,
                                   allow_digit_separator=True,
                                   allow_cpp_raw_strings=True,
                                   mask_multiline_strings=True)
    cleaned = cleaned.replace("\\\r\n", "").replace("\\\n", "")
    return _dedupe_ordered(
        [m.group(1).strip() for m in _CPP_INCLUDE_RE.finditer(cleaned)])


def extract_ts_js_specifiers(source: str) -> tuple[str, ...]:
    """Extracts TS/JS relative imports, dynamic imports, and barrel exports."""
    if not source:
        return ()
    cleaned = strip_clike_comments(source,
                                   allow_backtick_strings=True,
                                   allow_regex_literals=True)
    specs = [m.group(2).strip() for m in _TS_FROM_RE.finditer(cleaned)]
    specs.extend(m.group(2).strip() for m in _TS_BARE_RE.finditer(cleaned))
    specs.extend(m.group(2).strip() for m in _TS_DYN_RE.finditer(cleaned))
    return _dedupe_ordered(specs)


def extract_jvm_imports(source: str, *, is_kotlin: bool) -> tuple[str, ...]:
    """Extracts Kotlin/Java `import` targets with backticks stripped."""
    if not source:
        return ()
    cleaned = strip_clike_comments(source, nested_block_comments=is_kotlin,
                                   allow_triple_double=True,
                                   escape_triple_double=not is_kotlin,
                                   allow_backtick_strings=False,
                                   mask_multiline_strings=True)
    return _dedupe_ordered([
        m.group(1).replace("`", "").strip()
        for m in _JVM_IMPORT_RE.finditer(cleaned)
    ])


def extract_go_imports(source: str) -> tuple[str, ...]:
    """Extracts Go single and grouped `import` paths ignoring comments."""
    if not source:
        return ()
    cleaned = strip_clike_comments(source,
                                   allow_backtick_strings=True,
                                   escape_in_backticks=False)
    specs = [m.group(1).strip() for m in _GO_SINGLE_RE.finditer(cleaned)]
    for block in _GO_GROUP_RE.finditer(cleaned):
        for line in block.group(1).splitlines():
            item = _GO_ITEM_RE.match(line.strip())
            if item:
                specs.append(item.group(1).strip())
    return _dedupe_ordered(specs)


def parse_go_mod_module(go_mod_text: str) -> str | None:
    """Extracts the declared `module <path>` name from `go.mod` text."""
    match = _GO_MOD_RE.search(go_mod_text)
    if not match:
        return None
    raw = match.group(1).split("//", 1)[0].strip()
    if not raw:
        return None
    return raw.split()[0].strip('"').rstrip("/")


__all__ = [
    "COMPANION_HEADER_EXTENSIONS", "CPP_EXTENSIONS", "CPP_HEADER_EXTENSIONS",
    "CPP_SOURCE_EXTENSIONS", "GO_EXTENSIONS", "JVM_EXTENSIONS",
    "PACKAGE_ROOT_MARKERS", "PYTHON_EXTENSIONS", "PYTHON_PACKAGE_SEARCH_ROOTS",
    "PythonImportSpec", "TS_JS_EXTENSIONS", "extract_cpp_includes",
    "extract_go_imports", "extract_jvm_imports", "extract_python_imports",
    "extract_ts_js_specifiers", "is_test_filename", "join_repo_path",
    "normalize_repo_path", "parent_dir", "parse_go_mod_module", "path_suffix",
    "strip_clike_comments"
]
