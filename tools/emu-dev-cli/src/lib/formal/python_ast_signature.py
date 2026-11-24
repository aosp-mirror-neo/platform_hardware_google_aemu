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
"""Pure zero-I/O AST signature, docstring stripping, and span pair helpers."""

from __future__ import annotations

import ast
from collections.abc import Sequence
import math
import re
import threading
from typing import Any, Final
import warnings

from lib.formal.normalizer_types import (
    NormalizationFallbackReason,
    NormalizedTokenResult,
)
from lib.formal.normalizer_validation import (
    make_fallback_result,
    split_blob_lines,
)

__PURE_ZERO_IO__: Final[bool] = True

MAX_AST_DEPTH: Final[int] = 256
_CODING_COOKIE_RE: Final[re.Pattern[str]] = re.compile(
    r"^\ufeff?[ \t\f]*#.*?coding[:=][ \t]*([-\w.]+)")
_BLANK_OR_COMMENT_RE: Final[re.Pattern[str]] = re.compile(
    r"^\ufeff?[ \t\f]*(?:#.*)?$")
# `warnings.catch_warnings()` mutates global `warnings.filters`; lock protects
# concurrent calls under `asyncio.to_thread` on Python < 3.14.
_WARNINGS_LOCK: Final[threading.Lock] = threading.Lock()
_BODY_ATTRS: Final[frozenset[str]] = frozenset(
    {"body", "orelse", "finalbody", "handlers", "cases"})
DOCSTRING_OWNERS: Final[tuple[type[ast.AST], ...]] = (
    ast.Module,
    ast.ClassDef,
    ast.FunctionDef,
    ast.AsyncFunctionDef,
)


def extract_coding_cookie_with_line(text: str) -> tuple[str | None, int | None]:
    """Returns `(canonical_encoding, line_no)` per PEP 263 rules.

    Line 2 is inspected strictly when line 1 is blank or a `#` comment.
    """
    lines = split_blob_lines(text)
    if not lines:
        return None, None
    match = _CODING_COOKIE_RE.match(lines[0])
    if match:
        return match.group(1).lower().replace("_", "-"), 1
    if len(lines) >= 2 and _BLANK_OR_COMMENT_RE.match(lines[0]):
        match2 = _CODING_COOKIE_RE.match(lines[1])
        if match2:
            return match2.group(1).lower().replace("_", "-"), 2
    return None, None


def extract_coding_cookie(text: str) -> str | None:
    """Returns canonical PEP 263 coding cookie name from lines 1-2, if any."""
    cookie, _ = extract_coding_cookie_with_line(text)
    return cookie


def references_dunder_doc(tree: ast.AST) -> bool:
    """Returns True if the AST references `__doc__` anywhere."""
    return any((isinstance(n, ast.Name) and n.id == "__doc__") or
               (isinstance(n, ast.Attribute) and n.attr == "__doc__")
               for n in ast.walk(tree))


def is_docstring_stmt(stmt: ast.stmt) -> bool:
    """Returns True when `stmt` is a bare string-constant expression."""
    return (isinstance(stmt, ast.Expr) and
            isinstance(stmt.value, ast.Constant) and
            isinstance(stmt.value.value, str))


def strip_docstring_body(body: Sequence[ast.stmt]) -> list[ast.stmt]:
    """Strips only the leading docstring expression of a suite body."""
    if body and is_docstring_stmt(body[0]):
        return list(body[1:])
    return list(body)


def canonical_constant(value: Any) -> tuple[Any, ...]:
    """Produces a type-exact key preventing `True == 1` or `-0.0 == 0.0`."""
    if value is None:
        return ("NoneType",)
    if value is Ellipsis:
        return ("ellipsis",)
    if isinstance(value, bool):
        return ("bool", value)
    if isinstance(value, int):
        return ("int", value)
    if isinstance(value, float):
        if math.isnan(value):
            return ("float", "nan")
        if value == 0.0:
            return ("float", "zero", math.copysign(1.0, value) < 0)
        return ("float", value)
    if isinstance(value, complex):
        return ("complex", canonical_constant(value.real),
                canonical_constant(value.imag))
    if isinstance(value, (str, bytes)):
        return (type(value).__name__, value)
    return (type(value).__name__, repr(value))


def canonical_ast_value(
    value: Any,
    depth: int = 0,
    *,
    strip_docstrings: bool = True,
) -> Any:
    """Builds an immutable structural signature for an AST node or value."""
    if depth > MAX_AST_DEPTH:
        raise RecursionError("AST nesting depth exceeded maximum limit.")
    if isinstance(value, ast.AST):
        if isinstance(value, ast.Constant):
            return ("Constant", canonical_constant(value.value))
        fields: list[tuple[str, Any]] = []
        strip_body = strip_docstrings and isinstance(value, DOCSTRING_OWNERS)
        for field_name in value._fields:
            raw_field = getattr(value, field_name)
            if strip_body and field_name == "body":
                raw_field = strip_docstring_body(raw_field)
            fields.append((
                field_name,
                canonical_ast_value(raw_field,
                                    depth + 1,
                                    strip_docstrings=strip_docstrings),
            ))
        return (type(value).__name__, tuple(fields))
    if isinstance(value, list):
        return tuple(
            canonical_ast_value(
                item, depth + 1, strip_docstrings=strip_docstrings)
            for item in value)
    return value


def collect_parallel_line_pairs(
    pre_node: Any,
    post_node: Any,
    out: list[tuple[int, int]],
    depth: int = 0,
    *,
    strip_docstrings: bool = True,
) -> None:
    """Collects `(origin_line, candidate_line)` pairs for isomorphic ASTs."""
    if depth > MAX_AST_DEPTH:
        raise RecursionError("AST nesting depth exceeded maximum limit.")
    if isinstance(pre_node, ast.AST) and isinstance(post_node, ast.AST):
        p_ln = getattr(pre_node, "lineno", None)
        q_ln = getattr(post_node, "lineno", None)
        if isinstance(p_ln, int) and isinstance(q_ln, int):
            out.append((p_ln, q_ln))
        p_end = getattr(pre_node, "end_lineno", None)
        q_end = getattr(post_node, "end_lineno", None)
        if (isinstance(p_end, int) and isinstance(q_end, int) and
                isinstance(p_ln, int) and isinstance(q_ln, int) and
            (p_end != p_ln or q_end != q_ln)):
            out.append((p_end, q_end))
        # Short-circuit leaf constants to match canonical_ast_value's depth bound.
        if isinstance(pre_node, ast.Constant):
            return
        strip_body = strip_docstrings and isinstance(pre_node, DOCSTRING_OWNERS)
        for field_name in pre_node._fields:
            p_val = getattr(pre_node, field_name)
            q_val = getattr(post_node, field_name)
            if strip_body and field_name == "body":
                p_val = strip_docstring_body(p_val)
                q_val = strip_docstring_body(q_val)
            collect_parallel_line_pairs(p_val,
                                        q_val,
                                        out,
                                        depth + 1,
                                        strip_docstrings=strip_docstrings)
    elif isinstance(pre_node, list) and isinstance(post_node, list):
        for p_item, q_item in zip(pre_node, post_node):
            collect_parallel_line_pairs(p_item,
                                        q_item,
                                        out,
                                        depth + 1,
                                        strip_docstrings=strip_docstrings)


def _header_signature(
    node: ast.AST,
    depth: int,
    *,
    strip_docstrings: bool,
) -> tuple[Any, ...]:
    """Captures non-body header fields so header edits do not look like indent."""
    parts = tuple(
        (f,
         canonical_ast_value(
             getattr(node, f), depth + 1, strip_docstrings=strip_docstrings))
        for f in node._fields
        if f not in _BODY_ATTRS)
    return (type(node).__name__, "HEADER", parts)


def flatten_simple_stmt_signatures(
    stmts: Sequence[ast.stmt],
    depth: int = 0,
    *,
    strip_docstrings: bool = True,
) -> tuple[Any, ...]:
    """Flattens non-compound statements to detect INDENT/DEDENT scope shifts."""
    if depth > MAX_AST_DEPTH:
        raise RecursionError("AST nesting depth exceeded maximum limit.")
    out: list[Any] = []
    for stmt in stmts:
        body = getattr(stmt, "body", None)
        if isinstance(body, list):
            inner = (strip_docstring_body(body) if
                     (strip_docstrings and
                      isinstance(stmt, DOCSTRING_OWNERS)) else body)
            out.append(
                _header_signature(stmt,
                                  depth,
                                  strip_docstrings=strip_docstrings))
            out.extend(
                flatten_simple_stmt_signatures(
                    inner, depth + 1, strip_docstrings=strip_docstrings))
            for attr in ("orelse", "finalbody"):
                branch = getattr(stmt, attr, None)
                if isinstance(branch, list) and branch:
                    out.extend(
                        flatten_simple_stmt_signatures(
                            branch,
                            depth + 1,
                            strip_docstrings=strip_docstrings))
            handlers = getattr(stmt, "handlers", None)
            if isinstance(handlers, list):
                for handler in handlers:
                    out.append(
                        _header_signature(handler,
                                          depth,
                                          strip_docstrings=strip_docstrings))
                    out.extend(
                        flatten_simple_stmt_signatures(
                            handler.body,
                            depth + 1,
                            strip_docstrings=strip_docstrings))
        elif isinstance(getattr(stmt, "cases", None), list):
            out.append(
                _header_signature(stmt,
                                  depth,
                                  strip_docstrings=strip_docstrings))
            for case in stmt.cases:  # type: ignore[attr-defined]
                out.append(
                    _header_signature(case,
                                      depth,
                                      strip_docstrings=strip_docstrings))
                out.extend(
                    flatten_simple_stmt_signatures(
                        case.body, depth + 1,
                        strip_docstrings=strip_docstrings))
        else:
            out.append(
                canonical_ast_value(stmt,
                                    depth + 1,
                                    strip_docstrings=strip_docstrings))
    return tuple(out)


def parse_python_blob(
    text: str,
    *,
    rel_path: str,
    label: str,
) -> tuple[ast.Module | None, NormalizedTokenResult | None]:
    """Parses a Python source string with stdlib `ast.parse` (zero I/O)."""
    try:
        with _WARNINGS_LOCK:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", SyntaxWarning)
                warnings.simplefilter("ignore", DeprecationWarning)
                tree = ast.parse(text, filename=rel_path)
    except TabError as exc:
        ln = exc.lineno if exc.lineno and exc.lineno >= 1 else None
        return None, make_fallback_result(
            language="python",
            reason=NormalizationFallbackReason.TAB_INDENTATION,
            detail=f"{rel_path}: {label} tab indentation error: {exc.msg}.",
            remediation="Replace mixed tabs/spaces with consistent spaces.",
            origin_line=ln if label == "pre_text" else None,
            candidate_line=ln if label == "post_text" else None,
        )
    except IndentationError as exc:
        ln = exc.lineno if exc.lineno and exc.lineno >= 1 else None
        return None, make_fallback_result(
            language="python",
            reason=NormalizationFallbackReason.INDENTATION_MISMATCH,
            detail=f"{rel_path}: {label} indentation error: {exc.msg}.",
            remediation="Fix the Python indentation error or run full review.",
            origin_line=ln if label == "pre_text" else None,
            candidate_line=ln if label == "post_text" else None,
        )
    except SyntaxError as exc:
        ln = exc.lineno if exc.lineno and exc.lineno >= 1 else None
        return None, make_fallback_result(
            language="python",
            reason=NormalizationFallbackReason.SYNTAX_ERROR,
            detail=f"{rel_path}: {label} syntax error: {exc.msg}.",
            remediation="Fix Python syntax error before relying on fast-skip.",
            origin_line=ln if label == "pre_text" else None,
            candidate_line=ln if label == "post_text" else None,
        )
    except RecursionError:
        return None, make_fallback_result(
            language="python",
            reason=NormalizationFallbackReason.RECURSION_ERROR,
            detail=f"{rel_path}: {label} exceeded parser recursion limit.",
            remediation="Simplify deeply nested code or run full review.",
        )
    except ValueError as exc:
        return None, make_fallback_result(
            language="python",
            reason=NormalizationFallbackReason.ENCODING_OR_NUL_ERROR,
            detail=f"{rel_path}: {label} could not be parsed ({exc}).",
            remediation="Ensure valid Python UTF-8 source without NUL bytes.",
        )
    return tree, None


def count_ast_nodes(tree: ast.Module) -> int:
    """Returns total number of `ast.AST` nodes inside `tree`."""
    return sum(1 for _ in ast.walk(tree))


__all__ = (
    "DOCSTRING_OWNERS",
    "MAX_AST_DEPTH",
    "canonical_ast_value",
    "canonical_constant",
    "collect_parallel_line_pairs",
    "count_ast_nodes",
    "extract_coding_cookie",
    "extract_coding_cookie_with_line",
    "flatten_simple_stmt_signatures",
    "is_docstring_stmt",
    "parse_python_blob",
    "references_dunder_doc",
    "strip_docstring_body",
)
