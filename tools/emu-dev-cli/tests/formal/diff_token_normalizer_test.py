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
"""Complete unit tests and corpus validation for `diff_token_normalizer`."""

from __future__ import annotations

from pathlib import Path
import unittest

from core.architecture_policies import DEFAULT_MAX_FILE_LOC
from core.architecture_validators import validate_pure_zero_io_module
from core.errors import FormalGateError
from lib.formal import diff_token_normalizer as dtn
from lib.formal.clike_lexical_normalizer import CLikeLexicalNormalizer
from lib.formal.normalizer_types import (
    LanguageNormalizerProtocol,
    NormalizationFallbackReason,
)

_FORMAL_DIR = Path(__file__).absolute().parents[2] / "src" / "lib" / "formal"

_NORMALIZER_MODULE_FILES: tuple[str, ...] = (
    "normalizer_freeze.py",
    "normalizer_types.py",
    "normalizer_validation.py",
    "python_ast_signature.py",
    "python_ast_imports.py",
    "python_ast_normalizer.py",
    "yaml_quote_scanner.py",
    "yaml_line_scanner.py",
    "yaml_indentation_normalizer.py",
    "clike_lexical_types.py",
    "clike_lexical_profiles.py",
    "clike_kotlin_strings.py",
    "clike_js_template.py",
    "clike_lexical_delimiters.py",
    "clike_lexical_dispatch.py",
    "clike_lexical_rules.py",
    "clike_scanner_steps.py",
    "clike_lexical_scanner.py",
    "clike_import_ts.py",
    "clike_import_extractors.py",
    "clike_import_checker.py",
    "clike_lexical_normalizer.py",
    "diff_token_normalizer.py",
)

# Clean control corpus: comment/docstring/wrap-only edits across all supported
# languages (note `.tsx`/`.jsx` intentionally fail closed as unsupported until
# a balanced JSX/TSX lexical mode is implemented).
_CLEAN_CONTROL_CORPUS: tuple[tuple[str, str, str], ...] = (
    (
        "tools/emu-dev-cli/src/sample.py",
        '"""Old."""\nimport math\nimport os\ndef f(x="测试_🚀_é"):\n    return math.fabs(1)\n',
        '"""New 🚀."""\n# dropped unused os\nimport math\ndef f(\n    x="测试_🚀_é",\n):\n    return math.fabs(1)\n',
    ),
    (
        "workflows/sample/workflow.yaml",
        "name: demo\nsteps:\n  - step: 0\n    label: \"测试_🚀_é\"\n",
        "# header\nname: demo  # keep\nsteps:\n  - step: 0\n    label: \"测试_🚀_é\"\n",
    ),
    (
        "workflows/sample/workflow.yml",
        "max_retries: 3\nnext: 1\n",
        "\nmax_retries: 3 # retry cap\nnext: 1\n",
    ),
    (
        "host/src/codec.c",
        '#include <stdint.h>\nint add(int a, int b) { return a + b; }\n',
        '#include <stdint.h>\n/* sum */\nint add(\n    int a,\n    int b) {\n  return a + b;\n}\n',
    ),
    (
        "host/include/state.hpp",
        '#include "base.h"\nconst int K = 1\'000\'000;\nauto s = R"d(C:\\dir\\)d";\n',
        '#include "base.h"\n// doc 🚀\nconst int K = 1\'000\'000;\nauto s = R"d(C:\\dir\\)d";\n',
    ),
    (
        "java/Sample.java",
        "import java.util.List;\nclass Sample { int n(List x) { return x.size(); } }\n",
        "// Java comment\nimport java.util.List;\nclass Sample {\n  int n(List x) { return x.size(); }\n}\n",
    ),
    (
        "kt/Sample.kt",
        "/* outer /* inner */ */\nfun f() = builder.build().normalize()\n",
        "fun f() = builder.build()\n    .normalize()\n",
    ),
    (
        "src/ui/widget.ts",
        "import './init';\nimport { a, b } from './m';\nexport const v = a().b().c();\n",
        "import './init';\nimport { b, a } from './m';\nexport const v = a()\n  .b()\n  .c();\n",
    ),
    (
        "src/ui/helper.mjs",
        "const r = /foo\\/bar/g;\nconst s = `测试_🚀_é ${r}`;\n",
        "const r = /foo\\/bar/g; // untouched regex\nconst s = `测试_🚀_é ${r}`;\n",
    ),
    (
        "cmd/server.go",
        'package main\nimport "fmt"\nfunc f() { fmt.Println(`C:\\dir\\`) }\n',
        'package main\nimport (\n  "fmt"\n)\n// doc\nfunc f() {\n  fmt.Println(`C:\\dir\\`)\n}\n',
    ),
)

# Adversarial mutation corpus: executable/unsafe deltas MUST fail closed.
_ADVERSARIAL_MUTATIONS: tuple[tuple[
    str, str, str, NormalizationFallbackReason], ...] = (
        (
            "a.py",
            "if ok:\n    a()\n    b()\n",
            "if ok:\n    a()\nb()\n",
            NormalizationFallbackReason.INDENTATION_MISMATCH,
        ),
        (
            "a.py",
            "import sys\nx = sys.version\n",
            "import sys\nimport subprocess\nx = sys.version\n",
            NormalizationFallbackReason.IMPORT_EXPANSION,
        ),
        (
            "pkg/api.pyi",
            "from ._impl import PublicAPI as PublicAPI\n",
            "",
            NormalizationFallbackReason.IMPORT_BINDING_CHANGED,
        ),
        (
            "pkg/__init__.py",
            "from .impl import PublicAPI\n",
            "",
            NormalizationFallbackReason.IMPORT_BINDING_CHANGED,
        ),
        (
            "workflows/w/workflow.yaml",
            "steps:\n  - step: 0\n    on_failure: stop\n",
            "steps:\n  - step: 0\n  on_failure: stop\n",
            NormalizationFallbackReason.INDENTATION_MISMATCH,
        ),
        (
            "workflows/w/workflow.yml",
            "prompt: |\n  hello\n",
            "prompt: |\n  hello\n",
            NormalizationFallbackReason.BLOCK_SCALAR_UNSAFE,
        ),
        (
            "a.cpp",
            '#include "a.h"\nint x = 1;\n',
            '#include "b.h"\nint x = 1;\n',
            NormalizationFallbackReason.PREPROCESSOR_OR_INCLUDE_DELTA,
        ),
        (
            "a.kt",
            "/* outer /* inner */\nval x = 1\n",
            "val x = 1\n",
            NormalizationFallbackReason.UNCLOSED_COMMENT,
        ),
        (
            "a.ts",
            "import './init';\nexport const x = 1;\n",
            "export const x = 1;\n",
            NormalizationFallbackReason.SIDE_EFFECT_IMPORT_DELTA,
        ),
        (
            "a.js",
            "function f() { return x; }\n",
            "function f() { return\n x; }\n",
            NormalizationFallbackReason.ASI_BOUNDARY_CHANGED,
        ),
        (
            "a.go",
            "func f() { a().b() }\n",
            "func f() { a()\n.b() }\n",
            NormalizationFallbackReason.ASI_BOUNDARY_CHANGED,
        ),
        (
            "a.cc",
            'auto s = R"d(old)d";\n',
            'auto s = R"d(new)d";\n',
            NormalizationFallbackReason.OPAQUE_CONSTRUCT_DELTA,
        ),
        (
            "app.tsx",
            "const el = <span>https://good.com</span>;\n",
            "const el = <span>https://evil.com</span>;\n",
            NormalizationFallbackReason.UNSUPPORTED_LANGUAGE,
        ),
        (
            "app.jsx",
            "const el = <span>a /* live */ b</span>;\n",
            "const el = <span>a /* evil */ b</span>;\n",
            NormalizationFallbackReason.UNSUPPORTED_LANGUAGE,
        ),
    )


class DiffTokenNormalizerTest(unittest.TestCase):
    """Covers facade routing, extension coverage, hygiene, and corpora."""

    def test_all_new_modules_are_pure_zero_io_and_within_loc_cap(self) -> None:
        self.assertTrue(dtn.__PURE_ZERO_IO__)
        for sym in dtn.__all__:
            self.assertTrue(hasattr(dtn, sym), sym)
        for name in _NORMALIZER_MODULE_FILES:
            with self.subTest(module=name):
                src_path = _FORMAL_DIR / name
                self.assertTrue(src_path.is_file(), name)
                src = src_path.read_text(encoding="utf-8")
                self.assertEqual(
                    validate_pure_zero_io_module(src, f"src/lib/formal/{name}"),
                    [],
                )
                loc = len(src.splitlines())
                self.assertLessEqual(
                    loc,
                    DEFAULT_MAX_FILE_LOC,
                    f"{name} has {loc} LOC (> {DEFAULT_MAX_FILE_LOC})",
                )

    def test_extension_mapping_and_detection(self) -> None:
        expected = {
            "a.py": "python",
            "a.pyi": "python",
            "w.yaml": "yaml",
            "w.YML": "yaml",
            "dir\\file.c": "c",
            "a.cc": "cpp",
            "a.cpp": "cpp",
            "a.cxx": "cpp",
            "a.h": "cpp",
            "a.hh": "cpp",
            "a.hpp": "cpp",
            "a.hxx": "cpp",
            "a.inl": "cpp",
            "a.inc": "cpp",
            "A.java": "java",
            "A.kt": "kotlin",
            "build.kts": "kotlin",
            "app.ts": "typescript",
            "app.mts": "typescript",
            "app.cts": "typescript",
            "app.js": "javascript",
            "app.mjs": "javascript",
            "app.cjs": "javascript",
            "main.go": "go",
        }
        for path, lang in expected.items():
            with self.subTest(supported=path):
                self.assertEqual(dtn.detect_normalizer_language(path), lang)
                self.assertTrue(dtn.is_supported_normalizer_path(path))
        for bad in (
                "",
                "   ",
                "BUILD.bazel",
                "README.md",
                "config.json",
                "spec.tla",
                "app.tsx",
                "app.jsx",
                ".py",
                "dir/.yaml",
                "file.",
                "a\x00.py",
                None,
        ):
            with self.subTest(unsupported=repr(bad)):
                self.assertIsNone(
                    dtn.detect_normalizer_language(
                        bad)  # type: ignore[arg-type]
                )
                self.assertFalse(
                    dtn.is_supported_normalizer_path(
                        bad)  # type: ignore[arg-type]
                )

    def test_pyi_stub_dispatch_allows_comments_and_blocks_drops(self) -> None:
        ok = dtn.compare_blobs_for_fast_skip(
            "pkg/api.pyi",
            "def f(x: int) -> str: ...\n",
            "# doc\ndef f(x: int) -> str: ...\n",
        )
        self.assertTrue(ok.fast_skip_allowed, ok.fallback_record)
        self.assertEqual(ok.aligned_token_line_pairs, ((1, 2),))
        dropped = dtn.compare_blobs_for_fast_skip(
            "pkg/api.pyi",
            "from ._impl import PublicAPI\ndef f() -> None: ...\n",
            "def f() -> None: ...\n",
        )
        self.assertFalse(dropped.fast_skip_allowed)
        self.assertEqual(
            dropped.fallback_reason,
            NormalizationFallbackReason.IMPORT_BINDING_CHANGED,
        )

    def test_protocol_conformance_and_argument_order(self) -> None:
        reg = dtn.LanguageTokenNormalizer()
        self.assertIsInstance(reg, LanguageNormalizerProtocol)
        self.assertIsInstance(CLikeLexicalNormalizer(),
                              LanguageNormalizerProtocol)
        res = reg.compare_blobs("x = 1\n", "x = 1 # ok\n", rel_path="a.py")
        self.assertTrue(res.fast_skip_allowed)
        self.assertEqual(res.aligned_token_line_pairs, ((1, 1),))

    def test_default_max_bytes_inherited_when_max_bytes_omitted(self) -> None:
        small = dtn.LanguageTokenNormalizer(default_max_bytes=16)
        payload = "x = 1\n" * 10
        res = dtn.compare_blobs_for_fast_skip("a.py",
                                              payload,
                                              payload,
                                              normalizer=small)
        self.assertFalse(res.fast_skip_allowed)
        self.assertEqual(
            res.fallback_reason,
            NormalizationFallbackReason.INPUT_TOO_LARGE,
        )
        # Explicit max_bytes override takes precedence over default_max_bytes.
        ok = dtn.compare_blobs_for_fast_skip("a.py",
                                             payload,
                                             payload,
                                             max_bytes=256,
                                             normalizer=small)
        self.assertTrue(ok.fast_skip_allowed)

    def test_registry_validation_and_immutability(self) -> None:
        reg = dtn.LanguageTokenNormalizer(
            extension_to_language={".py": "python"})
        self.assertEqual(reg.supported_extensions(), frozenset({".py"}))
        self.assertIsNone(reg.language_for_path(""))
        self.assertEqual(reg.language_for_path("mod.py"), "python")
        with self.assertRaises(TypeError):
            reg.extension_to_language[".go"] = "go"  # type: ignore[index]
        self.assertTrue(
            dtn.compare_blobs_for_fast_skip("x.py",
                                            "a = 1\n",
                                            "a = 1 # c\n",
                                            normalizer=reg).fast_skip_allowed)
        self.assertEqual(
            dtn.compare_blobs_for_fast_skip("x.go",
                                            "package p\n",
                                            "package p\n",
                                            normalizer=reg).fallback_reason,
            NormalizationFallbackReason.UNSUPPORTED_LANGUAGE,
        )
        with self.assertRaises(FormalGateError):
            dtn.LanguageTokenNormalizer(default_max_bytes=0)
        with self.assertRaises(FormalGateError):
            dtn.LanguageTokenNormalizer(
                extension_to_language="bad")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            dtn.LanguageTokenNormalizer(extension_to_language={"py": "python"})
        with self.assertRaises(ValueError):
            dtn.LanguageTokenNormalizer(extension_to_language={".rs": "rust"})
        with self.assertRaises(ValueError):
            dtn.LanguageTokenNormalizer(extension_to_language={
                ".py": "python",
                ".PY": "yaml"
            })
        with self.assertRaises(TypeError):
            dtn.compare_blobs_for_fast_skip(
                "x.py", "a=1", "a=1",
                normalizer="bad")  # type: ignore[arg-type]

    def test_unsupported_invalid_and_oversize_fail_closed(self) -> None:
        for path in ("", "a\x00.py", "README.md", "BUILD.bazel", "dir/.py",
                     "ui/app.tsx", "ui/app.jsx"):
            with self.subTest(path=path):
                res = dtn.compare_blobs_for_fast_skip(path, "hello", "hello")
                self.assertFalse(res.fast_skip_allowed)
                self.assertEqual(
                    res.fallback_reason,
                    NormalizationFallbackReason.UNSUPPORTED_LANGUAGE,
                )
        huge = "x = 1\n" * 20
        r_huge = dtn.compare_blobs_for_fast_skip("a.py",
                                                 huge,
                                                 huge,
                                                 max_bytes=32)
        self.assertEqual(r_huge.fallback_reason,
                         NormalizationFallbackReason.INPUT_TOO_LARGE)
        emoji = 's = "🚀测试"'  # > 12 UTF-8 bytes
        r_utf8 = dtn.compare_blobs_for_fast_skip("a.py",
                                                 emoji,
                                                 emoji,
                                                 max_bytes=12)
        self.assertEqual(r_utf8.fallback_reason,
                         NormalizationFallbackReason.INPUT_TOO_LARGE)

    def test_clean_control_corpus_allows_fast_skip(self) -> None:
        for path, pre, post in _CLEAN_CONTROL_CORPUS:
            with self.subTest(path=path):
                res = dtn.compare_blobs_for_fast_skip(path, pre, post)
                self.assertTrue(
                    res.fast_skip_allowed,
                    f"{path}: unexpected fallback {res.fallback_record}",
                )
                self.assertIsNone(res.fallback_reason)
                self.assertIsInstance(res.aligned_token_line_pairs, tuple)
                prev = (0, 0)
                for pair in res.aligned_token_line_pairs:
                    self.assertGreaterEqual(pair[0], prev[0])
                    self.assertGreaterEqual(pair[1], prev[1])
                    prev = pair

    def test_adversarial_mutation_corpus_fails_closed(self) -> None:
        for path, pre, post, expected in _ADVERSARIAL_MUTATIONS:
            with self.subTest(path=path, expected=expected.value):
                res = dtn.compare_blobs_for_fast_skip(path, pre, post)
                self.assertFalse(res.fast_skip_allowed)
                self.assertEqual(res.fallback_reason, expected)
                self.assertIsNotNone(res.fallback_record)
                assert res.fallback_record is not None
                self.assertTrue(res.fallback_record.remediation)


if __name__ == "__main__":
    unittest.main()
