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
"""`go/error-messages` and secret-leakage pre-upload check for C++ and Python."""

from __future__ import annotations

import ast
from collections.abc import Iterator, Sequence
import re

from commands.gerrit.stack.pre_upload_types import (
    CHECK_ERROR_MESSAGES,
    ChangedFile,
    Finding,
    PreUploadCheck,
    PreUploadTarget,
    Severity,
    snippet_text,
)

MIN_SPECIFIC_MESSAGE_WORDS = 4
ROOT_CAUSE_LOOKBACK_LINES = 3
MAX_STATEMENT_LINES = 6

# An identifier holding a credential, in snake_case after camelCase is split.
_SECRET_IDENTIFIER_RE = re.compile(
    r"(?:^|_)(?:token|password|passwd|secret|api_?key|authorization|auth_header|"
    r"cookie|credentials?|private_key)$"
)
_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def is_secret_identifier(identifier: str) -> bool:
    """True for names such as `token`, `access_token_`, `mApiKey`, or `clientSecret`."""
    snake = _CAMEL_BOUNDARY_RE.sub("_", identifier).lower().strip("_")
    if snake.startswith("m_"):
        snake = snake[2:]
    return bool(_SECRET_IDENTIFIER_RE.search(snake))


_CPP_ERROR_CALL_RE = re.compile(r"\babsl::(\w+)Error\s*\(")
_CPP_UNKNOWN_CODE_RE = re.compile(r"\babsl::(?:UnknownError\s*\(|StatusCode::kUnknown\b)")
_CPP_LITERAL_ONLY_ERROR_RE = re.compile(
    r'\babsl::\w+Error\s*\(\s*((?:"(?:[^"\\\n]|\\.)*"\s*)+)\)'
)
_CPP_LOG_RE = re.compile(
    r"\b(?:LOG|VLOG|PLOG|DLOG|LOG_IF|LOG_EVERY_N)\s*\(|\b(?:derror|dwarning|dinfo)\s*\("
)
_CPP_STRING_LITERAL_RE = re.compile(r'"(?:[^"\\\n]|\\.)*"')
_CPP_NOT_OK_RE = re.compile(r"if\s*\(\s*!\s*([A-Za-z_]\w*)(?:\.|->)ok\(\)\s*\)")
_CPP_IDENTIFIER_RE = re.compile(r"[A-Za-z_]\w*")
# Uses of a secret that only reveal its size, emptiness, or Status/StatusOr state.
_CPP_HARMLESS_SECRET_USE_RE = re.compile(
    r"(?:\s*\(\s*\))?\s*(?:\.|->)\s*(?:size|length|empty|status|ok|code|message)\s*\("
)
_CPP_REDACTING_CALL_RE = re.compile(r"(?:Redact|Mask|Sanitize)\w*\s*\(\s*$")
_CPP_REDACTING_NAME_RE = re.compile(r"^(?:Redact|Mask|Sanitize)")
_CPP_IF_RE = re.compile(r"\bif\s*\(")

_EMU_CLI_ERROR_TYPES = frozenset({
    "AuthError",
    "EmuCliError",
    "ExecutionError",
    "RetryableError",
    "SubprocessError",
    "UsageError",
})
# Exceptions whose short, fixed text is idiomatic.
_MESSAGE_EXEMPT_EXCEPTIONS = frozenset({"NotImplementedError", "StopIteration", "SystemExit"})
_PY_LOGGER_NAMES = frozenset({"logging", "logger", "LOGGER", "log", "_LOGGER"})
_PY_LOG_METHODS = frozenset({"debug", "info", "warning", "error", "exception", "critical"})
_BROAD_EXCEPTIONS = frozenset({"Exception", "BaseException"})


def _word_count(text: str) -> int:
    return len(re.findall(r"[A-Za-z0-9']+", text))


def _unless_mentioned(name: str, statement: str) -> str:
    """Returns `name` unless `statement` refers to it."""
    return "" if re.search(rf"\b{re.escape(name)}\b", statement) else name


def _statement_at(lines: Sequence[str], index: int) -> str:
    """Joins source lines from `index` until the statement's `;` (bounded)."""
    end = min(len(lines), index + MAX_STATEMENT_LINES)
    parts: list[str] = []
    for line in lines[index:end]:
        parts.append(line)
        if ";" in line:
            break
    return " ".join(parts)


def leaked_cpp_secrets(statement: str) -> list[str]:
    """Returns secret-looking identifiers a C++ error or log statement prints."""
    code = _CPP_STRING_LITERAL_RE.sub('""', statement)
    leaked: list[str] = []
    for match in _CPP_IDENTIFIER_RE.finditer(code):
        name = match.group(0)
        if not is_secret_identifier(name) or name in leaked or _CPP_REDACTING_NAME_RE.match(name):
            continue
        if _CPP_HARMLESS_SECRET_USE_RE.match(code, match.end()):
            continue
        if _CPP_REDACTING_CALL_RE.search(code[: match.start()]):
            continue
        leaked.append(name)
    return leaked


class ErrorMessageCheck(PreUploadCheck):
    """go/error-messages: specific text, canonical codes, kept root causes, no secrets."""

    name = CHECK_ERROR_MESSAGES
    title = "go/error-messages"

    def run(self, target: PreUploadTarget) -> list[Finding]:
        return [finding for changed in target.files for finding in self._file_findings(changed)]

    def _file_findings(self, changed: ChangedFile) -> list[Finding]:
        if changed.is_cpp:
            return self._cpp_findings(changed)
        if changed.is_python:
            return self._python_findings(changed)
        return []

    def _finding(
        self, severity: Severity, changed: ChangedFile, line: int, message: str, remediation: str
    ) -> Finding:
        return Finding(self.name, severity, message, remediation, changed.path, line)

    def _cpp_findings(self, changed: ChangedFile) -> list[Finding]:
        lines = changed.content_lines()
        findings: list[Finding] = []
        for line_no, text in sorted(changed.added_lines.items()):
            is_error_site = bool(_CPP_ERROR_CALL_RE.search(text))
            if not (is_error_site or _CPP_LOG_RE.search(text)):
                continue
            statement = _statement_at(lines, line_no - 1) if line_no <= len(lines) else text
            findings.extend(self._cpp_secret_findings(changed, line_no, statement))
            if is_error_site:
                findings.extend(
                    self._cpp_error_site_findings(changed, line_no, text, statement, lines)
                )
        return findings

    def _cpp_secret_findings(
        self, changed: ChangedFile, line_no: int, statement: str
    ) -> Iterator[Finding]:
        for name in leaked_cpp_secrets(statement):
            yield self._finding(
                Severity.ERROR,
                changed,
                line_no,
                f"This error or log statement prints '{name}', which looks like a credential.",
                "Leave the secret out of the message, or print a redacted form such as its length.",
            )

    def _cpp_error_site_findings(
        self, changed: ChangedFile, line_no: int, text: str, statement: str, lines: Sequence[str]
    ) -> Iterator[Finding]:
        if _CPP_UNKNOWN_CODE_RE.search(text):
            yield self._finding(
                Severity.WARNING,
                changed,
                line_no,
                "UNKNOWN is not a specific status code, so callers cannot react to the failure.",
                "Pick the canonical code for the failure class, such as NOT_FOUND, "
                "INVALID_ARGUMENT, FAILED_PRECONDITION, or UNAVAILABLE.",
            )
        literal = _CPP_LITERAL_ONLY_ERROR_RE.search(text)
        if (
            literal
            and not changed.is_test
            and _word_count(literal.group(1)) < MIN_SPECIFIC_MESSAGE_WORDS
        ):
            yield self._finding(
                Severity.WARNING,
                changed,
                line_no,
                f"Error text {snippet_text(literal.group(1))} does not say what failed or why.",
                "Name the operation, the cause, and the offending value, and add a next step "
                "when one exists (go/error-messages).",
            )
        dropped = self._dropped_status(lines, line_no, statement)
        if dropped:
            yield self._finding(
                Severity.WARNING,
                changed,
                line_no,
                f"This error replaces the failed status '{dropped}' without its message, "
                "so the root cause is lost.",
                f"Include {dropped}.status() or {dropped}.message() in the new error, or "
                "propagate it with absl::StatusBuilder.",
            )

    @staticmethod
    def _dropped_status(lines: Sequence[str], line_no: int, statement: str) -> str:
        """Returns the variable of the guarding `if (!x.ok())` when the new error ignores it.

        Looks at the error's own line, then up to ROOT_CAUSE_LOOKBACK_LINES lines back,
        stopping at a closing brace so an error after the guarded block is not blamed.
        """
        current = lines[line_no - 1] if 0 < line_no <= len(lines) else statement
        guard = _CPP_NOT_OK_RE.search(current)
        if guard:
            after_guard = statement.split(guard.group(0), 1)[-1]
            return _unless_mentioned(guard.group(1), after_guard)
        if _CPP_IF_RE.search(current):
            return ""
        start = max(0, line_no - 1 - ROOT_CAUSE_LOOKBACK_LINES)
        for previous in reversed(lines[start : line_no - 1]):
            guard = _CPP_NOT_OK_RE.search(previous)
            if guard:
                return _unless_mentioned(guard.group(1), statement)
            if "}" in previous:
                return ""
        return ""

    def _python_findings(self, changed: ChangedFile) -> list[Finding]:
        try:
            tree = ast.parse(changed.content)
        except (SyntaxError, ValueError):
            return []
        added = set(changed.added_lines)
        nodes = list(ast.walk(tree))
        handlers = [n for n in nodes if isinstance(n, ast.ExceptHandler)]
        raises = [n for n in nodes if isinstance(n, ast.Raise) and n.lineno in added]
        log_calls = [
            n
            for n in nodes
            if isinstance(n, ast.Call) and n.lineno in added and _is_logging_call(n)
        ]
        # A raise in nested handlers is reached from each of them; key by identity to report once.
        handler_raises = {
            id(n): n for handler in handlers for n in ast.walk(handler) if isinstance(n, ast.Raise)
        }
        findings: list[Finding] = []
        for handler in handlers:
            findings.extend(self._python_silent_handler_findings(changed, handler, added))
        for node in handler_raises.values():
            findings.extend(self._python_unchained_findings(changed, node, added))
        for node in raises:
            findings.extend(self._python_raise_findings(changed, node))
        for call in log_calls:
            findings.extend(self._python_secret_findings(changed, call, call.args))
        return findings

    def _python_silent_handler_findings(
        self, changed: ChangedFile, handler: ast.ExceptHandler, added: set[int]
    ) -> Iterator[Finding]:
        if handler.lineno in added and _is_broad(handler) and _is_silent(handler.body):
            yield self._finding(
                Severity.WARNING,
                changed,
                handler.lineno,
                "This handler catches every exception and discards it, hiding real failures.",
                "Catch the specific exception you expect, or log it with context before continuing.",
            )

    def _python_unchained_findings(
        self, changed: ChangedFile, node: ast.Raise, added: set[int]
    ) -> Iterator[Finding]:
        if node.lineno not in added or node.exc is None or node.cause is not None:
            return
        if isinstance(node.exc, ast.Name):
            return
        yield self._finding(
            Severity.WARNING,
            changed,
            node.lineno,
            "This raise inside an except block does not chain the caught exception, so "
            "the root cause is lost.",
            "Raise the new error with `from exc` (or `from None` when hiding it on purpose).",
        )

    def _python_raise_findings(self, changed: ChangedFile, node: ast.Raise) -> Iterator[Finding]:
        call = node.exc if isinstance(node.exc, ast.Call) else None
        if call is None:
            return
        name = _call_name(call)
        literal = _literal_message(call)
        checks_text = not changed.is_test and name not in _MESSAGE_EXEMPT_EXCEPTIONS
        if (
            literal is not None
            and checks_text
            and _word_count(literal) < MIN_SPECIFIC_MESSAGE_WORDS
        ):
            yield self._finding(
                Severity.WARNING,
                changed,
                node.lineno,
                f"Error text '{snippet_text(literal)}' does not say what failed or why.",
                "Name the operation, the cause, and the offending value (go/error-messages).",
            )
        has_remediation = any(kw.arg == "remediation" for kw in call.keywords)
        if name in _EMU_CLI_ERROR_TYPES and not has_remediation and not changed.is_test:
            yield self._finding(
                Severity.WARNING,
                changed,
                node.lineno,
                f"{name} is raised without a remediation, so the user gets no next step.",
                "Pass remediation='...' with the concrete action that fixes the problem.",
            )
        values = [*call.args, *(kw.value for kw in call.keywords)]
        yield from self._python_secret_findings(changed, call, values)

    def _python_secret_findings(
        self, changed: ChangedFile, call: ast.Call, values: Sequence[ast.expr]
    ) -> Iterator[Finding]:
        for name in _python_leaked_secrets(values):
            yield self._finding(
                Severity.ERROR,
                changed,
                call.lineno,
                f"This error or log message prints '{name}', which looks like a credential.",
                "Leave the secret out of the message, or print a redacted form such as its length.",
            )


def _call_name(call: ast.Call) -> str:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    return func.attr if isinstance(func, ast.Attribute) else ""


def _literal_message(call: ast.Call) -> str | None:
    if (
        call.args
        and isinstance(call.args[0], ast.Constant)
        and isinstance(call.args[0].value, str)
    ):
        return call.args[0].value
    return None


def _is_logging_call(call: ast.Call) -> bool:
    func = call.func
    return (
        isinstance(func, ast.Attribute)
        and func.attr in _PY_LOG_METHODS
        and isinstance(func.value, ast.Name)
        and func.value.id in _PY_LOGGER_NAMES
    )


def _is_broad(handler: ast.ExceptHandler) -> bool:
    return handler.type is None or (
        isinstance(handler.type, ast.Name) and handler.type.id in _BROAD_EXCEPTIONS
    )


def _is_silent(body: Sequence[ast.stmt]) -> bool:
    for stmt in body:
        if isinstance(stmt, (ast.Pass, ast.Continue)):
            continue
        if isinstance(stmt, ast.Return) and (
            stmt.value is None
            or (isinstance(stmt.value, ast.Constant) and stmt.value.value is None)
        ):
            continue
        return False
    return True


def _expr_identifier(expr: ast.expr) -> str:
    if isinstance(expr, ast.Name):
        return expr.id
    return expr.attr if isinstance(expr, ast.Attribute) else ""


def _interpolated_values(values: Sequence[ast.expr]) -> Iterator[ast.expr]:
    """Yields each value, or the `{...}` expressions of an f-string value."""
    for value in values:
        if isinstance(value, ast.JoinedStr):
            yield from (
                part.value for part in value.values if isinstance(part, ast.FormattedValue)
            )
        else:
            yield value


def _python_leaked_secrets(values: Sequence[ast.expr]) -> list[str]:
    """Returns secret names interpolated into f-strings or passed straight to a message."""
    names = (_expr_identifier(candidate) for candidate in _interpolated_values(values))
    return list(dict.fromkeys(name for name in names if name and is_secret_identifier(name)))
