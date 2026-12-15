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
"""Pure zero-I/O language-scoped regex tables for `skip_sleep_guardrails`."""

from __future__ import annotations

import re
from typing import Final

from lib.formal.skip_sleep_clike_mask import scan_line_comment
from lib.formal.skip_sleep_js_tracker import (
    is_ts_generic_arrow_after,
    scan_js_template_segment,
    scan_ts_generic_arrow_after,
)
from lib.formal.skip_sleep_jsx_scan import scan_jsx_close_positions

__PURE_ZERO_IO__: Final[bool] = True

CPP_EXTS: Final[frozenset[str]] = frozenset(
    {".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx", ".mm"}
)
JVM_EXTS: Final[frozenset[str]] = frozenset({".java", ".kt", ".kts"})
JS_TS_EXTS: Final[frozenset[str]] = frozenset(
    {".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"}
)
GO_EXTS: Final[frozenset[str]] = frozenset({".go"})
RUST_EXTS: Final[frozenset[str]] = frozenset({".rs"})
PY_EXTS: Final[frozenset[str]] = frozenset({".py"})
CLIKE_EXTS: Final[frozenset[str]] = CPP_EXTS | JVM_EXTS | JS_TS_EXTS | GO_EXTS | RUST_EXTS
TEST_SOURCE_EXTS: Final[frozenset[str]] = CLIKE_EXTS | PY_EXTS

TEST_PATH_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:^|/)(?:tests?|testing|__tests__)/"
    r"|(?:_test|_tests|_unittest|_unittests|\.test|\.spec)\.[A-Za-z0-9]+$"
    r"|(?:^|/)test_[^/]+\.[A-Za-z0-9]+$"
    r"|(?:^|/)[A-Z][A-Za-z0-9_]*Tests?\.(?:java|kt|kts)$"
)
# Reject path segments like `a/b/123` while accepting standalone `b/123` and
# explicit `https?://b/123`, `b.corp.google.com`, and `issuetracker.google.com`.
BUG_REF_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<![A-Za-z0-9_/])b/[0-9]+\b"
    r"|https?://b/[0-9]+\b"
    r"|https?://(?:b\.corp|issuetracker)\.google\.com/(?:issues/)?[0-9]+\b"
)
GTEST_DISABLED_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:TEST|TEST_F|TEST_P|TYPED_TEST|TYPED_TEST_P)\s*\(\s*"
    r"(?:DISABLED_[A-Za-z0-9_]+|[A-Za-z0-9_:]+\s*,\s*DISABLED_[A-Za-z0-9_]+)\b"
)
GTEST_MACRO_HEAD_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:TEST|TEST_F|TEST_P|TYPED_TEST|TYPED_TEST_P)\s*\("
)
DISABLED_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"\bDISABLED_[A-Za-z0-9_]+\b")
GO_SKIP_RE: Final[re.Pattern[str]] = re.compile(
    r"\b[A-Za-z_][A-Za-z0-9_]*\.Skip(?:f|Now)?\s*\("
)
RUST_IGNORE_RE: Final[re.Pattern[str]] = re.compile(r"#\s*\[\s*ignore(?:\s*=|\s*\])")
TEST_SKIP_PATTERNS: Final[tuple[tuple[str, frozenset[str], re.Pattern[str]], ...]] = (
    ("GTEST_SKIP()", CPP_EXTS, re.compile(r"\bGTEST_SKIP\s*\(")),
    ("@Ignore", JVM_EXTS, re.compile(r"@\s*(?:[A-Za-z_][A-Za-z0-9_]*\.)*Ignore\b")),
    ("@Disabled", JVM_EXTS, re.compile(r"@\s*(?:[A-Za-z_][A-Za-z0-9_]*\.)*Disabled\b")),
    ("@unittest.skip", PY_EXTS, re.compile(r"@\s*(?:unittest\.)?skip(?:If|Unless)?\s*\(")),
    ("self.skipTest()", PY_EXTS, re.compile(r"\bskipTest\s*\(")),
    ("@pytest.mark.skip", PY_EXTS, re.compile(r"@\s*pytest\.mark\.skip(?:if)?\b")),
    ("pytest.skip()", PY_EXTS, re.compile(r"\bpytest\.skip\s*\(")),
    (".skip()", JS_TS_EXTS, re.compile(r"\b(?:test|it|describe|suite|context)\.skip\s*\(")),
    ("xit/xdescribe/xtest", JS_TS_EXTS, re.compile(r"\b(?:xdescribe|xit|xtest)\s*\(")),
)
TEST_SLEEP_PATTERNS: Final[tuple[tuple[str, frozenset[str], re.Pattern[str]], ...]] = (
    ("sleep_for", CPP_EXTS, re.compile(r"\bsleep_for\s*\(")),
    ("sleep_until", CPP_EXTS, re.compile(r"\bstd::this_thread::sleep_until\s*\(")),
    ("absl/base SleepFor", CPP_EXTS, re.compile(r"\b(?:absl|base)::SleepFor\s*\(")),
    ("usleep", CPP_EXTS, re.compile(r"\busleep\s*\(")),
    ("Thread.sleep", JVM_EXTS, re.compile(r"\bThread\.sleep\s*\(")),
    ("TimeUnit.sleep", JVM_EXTS, re.compile(r"\bTimeUnit\.[A-Z]+\.sleep\s*\(")),
    ("time.sleep", PY_EXTS, re.compile(r"\btime\.sleep\s*\(")),
    ("asyncio.sleep", PY_EXTS, re.compile(r"\basyncio\.sleep\s*\(")),
    ("time.Sleep", GO_EXTS, re.compile(r"\btime\.Sleep\s*\(")),
    ("thread::sleep", RUST_EXTS, re.compile(r"\bthread::sleep\s*\(")),
)
SET_TIMEOUT_RE: Final[re.Pattern[str]] = re.compile(r"\bsetTimeout\s*\(")
PROMISE_OR_AWAIT_RE: Final[re.Pattern[str]] = re.compile(r"\bnew\s+Promise\s*\(|\bawait\b")
COMMENT_PREFIX_RE: Final[re.Pattern[str]] = re.compile(r"^\s*(?:#|//|/\*)")

__all__ = [
    "BUG_REF_RE", "CLIKE_EXTS", "COMMENT_PREFIX_RE", "CPP_EXTS", "DISABLED_TOKEN_RE",
    "GO_EXTS", "GO_SKIP_RE", "GTEST_DISABLED_RE", "GTEST_MACRO_HEAD_RE", "JS_TS_EXTS",
    "JVM_EXTS", "PROMISE_OR_AWAIT_RE", "PY_EXTS", "RUST_EXTS", "RUST_IGNORE_RE",
    "SET_TIMEOUT_RE", "TEST_PATH_RE", "TEST_SKIP_PATTERNS", "TEST_SLEEP_PATTERNS",
    "TEST_SOURCE_EXTS", "is_ts_generic_arrow_after", "scan_js_template_segment",
    "scan_jsx_close_positions", "scan_line_comment", "scan_ts_generic_arrow_after",
]
