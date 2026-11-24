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
"""Complete unit tests for `clike_lexical_normalizer` and helper modules."""

from __future__ import annotations

import dataclasses
from pathlib import Path
import time
import unittest

from core.architecture_validators import validate_pure_zero_io_module
from lib.formal import clike_import_checker as cic
from lib.formal import clike_import_extractors as cie
from lib.formal import clike_import_ts as cit
from lib.formal import clike_js_template as cjt
from lib.formal import clike_kotlin_strings as cks
from lib.formal import clike_lexical_delimiters as cld
from lib.formal import clike_lexical_dispatch as cldisp
from lib.formal import clike_lexical_normalizer as cln
from lib.formal import clike_lexical_profiles as clp
from lib.formal import clike_lexical_rules as clr
from lib.formal import clike_lexical_scanner as cls
from lib.formal import clike_lexical_types as clt
from lib.formal import clike_scanner_steps as css
from lib.formal.normalizer_types import (
    ImportDeltaSummary,
    LanguageNormalizerProtocol,
    NormalizationFallbackReason,
)

_SRC_ROOT = Path(__file__).absolute().parents[2] / "src" / "lib" / "formal"


class CLikeLexicalProfilesAndTypesTest(unittest.TestCase):
    """Covers pure zero-I/O checks and deep-frozen profile validation."""

    def test_pure_zero_io_and_all_exports(self) -> None:
        for mod, name in (
            (clt, "clike_lexical_types.py"),
            (clp, "clike_lexical_profiles.py"),
            (cks, "clike_kotlin_strings.py"),
            (cjt, "clike_js_template.py"),
            (cld, "clike_lexical_delimiters.py"),
            (cldisp, "clike_lexical_dispatch.py"),
            (clr, "clike_lexical_rules.py"),
            (css, "clike_scanner_steps.py"),
            (cls, "clike_lexical_scanner.py"),
            (cit, "clike_import_ts.py"),
            (cie, "clike_import_extractors.py"),
            (cic, "clike_import_checker.py"),
            (cln, "clike_lexical_normalizer.py"),
        ):
            with self.subTest(module=name):
                self.assertTrue(mod.__PURE_ZERO_IO__, name)
                src = (_SRC_ROOT / name).read_text(encoding="utf-8")
                self.assertEqual(
                    validate_pure_zero_io_module(src, f"src/lib/formal/{name}"),
                    [],
                    name,
                )
                for sym in mod.__all__:
                    self.assertTrue(hasattr(mod, sym), f"{name}.{sym}")
        self.assertIsInstance(cln.CLikeLexicalNormalizer(),
                              LanguageNormalizerProtocol)

    def test_delimiter_spec_and_opaque_token_and_profile_validation(
            self) -> None:
        spec = clt.DelimiterSpec("/*", "*/", "block_comment", False, True,
                                 False)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            spec.kind = "string"  # type: ignore[misc]
        with self.assertRaises(ValueError):
            clt.DelimiterSpec("", "*/", "block_comment")
        with self.assertRaises(TypeError):
            clt.DelimiterSpec("//", 123,
                              "line_comment")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            clt.DelimiterSpec("//", "\n", "bogus_kind")
        with self.assertRaises(TypeError):
            clt.DelimiterSpec(
                "//", "\n", "line_comment",
                allows_backslash_escape="yes")  # type: ignore[arg-type]

        tok = clt.OpaqueConstructToken("raw_string",
                                       'R"(x)"',
                                       line=2,
                                       end_line=3,
                                       col=4)
        self.assertEqual(tok.raw_lexeme, 'R"(x)"')
        with self.assertRaises(ValueError):
            clt.OpaqueConstructToken("bad_kind", "x")
        with self.assertRaises(TypeError):
            clt.OpaqueConstructToken("raw_string",
                                     123)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            clt.OpaqueConstructToken("raw_string", "x", line=5, end_line=2)

        with self.assertRaises(ValueError):
            clt.LanguageLexicalProfile(" ", frozenset(), (), ())
        with self.assertRaises(ValueError):
            clt.LanguageLexicalProfile("x",
                                       frozenset(), (), (),
                                       import_family="bad")

        with self.assertRaises(TypeError):
            clt.LanguageLexicalProfile(
                "x",
                ".c",  # type: ignore[arg-type]
                (),
                (),
            )
        with self.assertRaises(TypeError):
            clt.LanguageLexicalProfile(
                "x",
                frozenset(),
                ("not-a-spec",),  # type: ignore[arg-type]
                (),
            )
        with self.assertRaises(TypeError):
            clr.LexicalScanResult(
                tokens=("bad",),  # type: ignore[arg-type]
                opaque_tokens=(),
                line_count=0,
            )
        with self.assertRaises(TypeError):
            clr.LexicalScanResult(
                tokens=(),
                opaque_tokens=("bad",),  # type: ignore[arg-type]
                line_count=0,
            )
        with self.assertRaises(TypeError):
            clr.LexicalScanResult(
                tokens=(),
                opaque_tokens=(),
                line_count=0,
                error="bad",  # type: ignore[arg-type]
            )
        # Inner line-span pairs must be deep-frozen against caller mutation.
        raw_span = [1, 2]
        ex = cie.ImportExtractionResult(
            (),
            (),
            [raw_span],  # type: ignore[arg-type]
        )
        raw_span.append(99)
        self.assertEqual(ex.import_line_spans, ((1, 2),))
        in_span = [2, 3]
        out = cic.ImportInvarianceOutcome(
            summary=ImportDeltaSummary(),
            pre_body_tokens=(),
            post_body_tokens=(),
            pre_import_spans=[in_span],  # type: ignore[arg-type]
            post_import_spans=(),
        )
        in_span.append(88)
        self.assertEqual(out.pre_import_spans, ((2, 3),))
        # Toggling `emits_opaque_token` on a DelimiterSpec controls emission.
        non_opaque_raw = clt.LanguageLexicalProfile(
            name="custom",
            extensions=frozenset({".z"}),
            delimiters=(clt.DelimiterSpec(
                open_delim="`",
                close_delim="`",
                kind="raw_string",
                emits_opaque_token=False,
            ),),
            multi_char_operators=(),
        )
        scan_plain = cls.scan_clike_tokens("x = `hi`\n", non_opaque_raw)
        self.assertEqual(scan_plain.opaque_tokens, ())
        self.assertEqual(scan_plain.tokens[-1].kind, "raw_string")
        # Opaque token carries real 1-based column offset (`col == 12`).
        scan_cpp = cls.scan_clike_tokens('  auto s = R"(x)";\n',
                                         clp.CPP_PROFILE)
        self.assertEqual(scan_cpp.opaque_tokens[0].col, 12)
        self.assertEqual(clp.GO_PROFILE.asi_suppressing_next_tokens,
                         frozenset())
        self.assertEqual(clp.KOTLIN_PROFILE.asi_suppressing_next_tokens,
                         frozenset({".", "?."}))
        self.assertEqual(clp.TYPESCRIPT_PROFILE.asi_suppressing_next_tokens,
                         frozenset({".", "?."}))
        self.assertIs(cln.resolve_lexical_profile(rel_path="a/b.HPP"),
                      clp.CPP_PROFILE)
        self.assertIs(cln.resolve_lexical_profile(language="kotlin"),
                      clp.KOTLIN_PROFILE)
        self.assertIsNone(cln.resolve_lexical_profile(rel_path=".hidden"))
        self.assertIsNone(cln.resolve_lexical_profile())
        self.assertEqual(cit.unquote_literal("bare"), "bare")


class CLikeCppAndCTest(unittest.TestCase):
    """Covers C/C++14/17 digit separators, raw strings, and preprocessor."""

    def setUp(self) -> None:
        self.norm = cln.CLikeLexicalNormalizer()

    def test_cpp17_digit_separators_raw_strings_and_comments(self) -> None:
        pre = ("\ufeff#include <vector>\n"
               '#include "host/state.h"\n'
               "#define BUF_SIZE \\\n"
               "  1024\n"
               "/* macro check */ #define OK 1\n"
               "int main() {\n"
               "  int big = 1'000'000;\n"
               "  int hex = 0xFF'FF;\n"
               "  int bin = 0b1010'0101;\n"
               "  double fp = 3.14'15e-1'0;\n"
               "  double hfp = 0x1'ap+2'0;\n"
               "  char ch = 'a';\n"
               '  auto u = u8"测试_🚀_é";\n'
               "  auto wc = L'z';\n"
               '  auto raw = R"delim(C:\\dir\\"not_end\\)delim";\n'
               '  auto raw_u = u8R"(line1\nline2)";\n'
               '  auto cont = "abc\\\ndef";\n'
               '  auto pref_cont = u8"x\\\ny";\n'
               "  return big +\\\n"
               "    hex;\n"
               "}\n")
        post = ("// Top comment 🚀\n"
                "#include <vector>\n"
                '#include "host/state.h"\n'
                "#define BUF_SIZE \\\n"
                "  1024\n"
                "/* block\n"
                "   spanning line */\n"
                "#define OK 1\n"
                "int main() {\n"
                "  // digit separator stays safe\n"
                "  int big = 1'000'000;\n"
                "  int hex = 0xFF'FF;\n"
                "  int bin = 0b1010'0101;\n"
                "  double fp = 3.14'15e-1'0;\n"
                "  double hfp = 0x1'ap+2'0;\n"
                "  char ch = 'a';\n"
                '  auto u = u8"测试_🚀_é";\n'
                "  auto wc = L'z';\n"
                '  auto raw = R"delim(C:\\dir\\"not_end\\)delim";\n'
                '  auto raw_u = u8R"(line1\nline2)";\n'
                '  auto cont = "abc\\\ndef";\n'
                '  auto pref_cont = u8"x\\\ny";\n'
                "  return big + hex;\n"
                "}\n")
        res = self.norm.compare_blobs(pre, post, rel_path="emu/main.cpp")
        self.assertTrue(res.fast_skip_allowed, res.fallback_record)
        self.assertGreater(int(res.diagnostics["opaque_pre_count"]), 5)
        self.assertGreater(len(res.aligned_token_line_pairs), 10)
        # C file with .c profile and bare `.5` float + line comment.
        self.assertTrue(
            self.norm.compare_blobs("float x = .5f;\n",
                                    "float x = .5f; // c\n",
                                    rel_path="a.c").fast_skip_allowed)
        # Valid preprocessor directives with comments, quotes, digit separators,
        # and multi-line `/* */` continue cleanly; unclosed quote fails closed.
        macro_src = ('#define S "a\\"b"\n'
                     '#define M /* c */ 1 // tail\\\n  cont\n'
                     "#define DIG 1'000 /* multi\n*/\n"
                     "#define K 2 // normal comment\n"
                     "#define Z 0 // eof")
        self.assertTrue(
            self.norm.compare_blobs(macro_src, macro_src,
                                    rel_path="a.h").fast_skip_allowed)
        self.assertEqual(
            self.norm.compare_blobs(
                '#define UNQ "line\nint x = 1;\n',
                "int x = 1;\n",
                rel_path="a.h",
            ).fallback_reason,
            NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING,
        )
        self.assertEqual(
            self.norm.compare_blobs(
                '#define UNQ "eof\\',
                "int x = 1;\n",
                rel_path="a.h",
            ).fallback_reason,
            NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING,
        )
        self.assertEqual(
            self.norm.compare_blobs(
                '#define UNQ "unclosed',
                "int x = 1;\n",
                rel_path="a.h",
            ).fallback_reason,
            NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING,
        )
        # Valid `int */*unused*/` does not trip false-positive stray `*/`.
        self.assertTrue(
            self.norm.compare_blobs(
                "void f(int */*unused*/);\nint *// ptr\nx;\n",
                "void f(int * /*doc*/);\nint * x;\n",
                rel_path="a.cpp",
            ).fast_skip_allowed)

    def test_cpp_adversarial_mutations_and_unclosed_literals(self) -> None:
        # `#include` swap fails with PREPROCESSOR_OR_INCLUDE_DELTA.
        r = self.norm.compare_blobs(
            '#include "a.h"\n#include "b.h"\n',
            '#include "b.h"\n#include "a.h"\n',
            rel_path="x.cc",
        )
        self.assertEqual(
            r.fallback_reason,
            NormalizationFallbackReason.PREPROCESSOR_OR_INCLUDE_DELTA,
        )
        # `#define` change fails with PREPROCESSOR_OR_INCLUDE_DELTA.
        r = self.norm.compare_blobs("#define A 1\n",
                                    "#define A 2\n",
                                    rel_path="x.hpp")
        self.assertEqual(
            r.fallback_reason,
            NormalizationFallbackReason.PREPROCESSOR_OR_INCLUDE_DELTA,
        )
        # Raw string mutation fails with OPAQUE_CONSTRUCT_DELTA.
        r = self.norm.compare_blobs(
            'auto s = R"d(abc)d";\n',
            'auto s = R"d(abd)d";\n',
            rel_path="x.cpp",
        )
        self.assertEqual(
            r.fallback_reason,
            NormalizationFallbackReason.OPAQUE_CONSTRUCT_DELTA,
        )
        # Numeric separator mutation detected.
        r = self.norm.compare_blobs("int x = 1'000;\n",
                                    "int x = 1'001;\n",
                                    rel_path="x.cpp")
        self.assertEqual(
            r.fallback_reason,
            NormalizationFallbackReason.TOKEN_SEQUENCE_CHANGED,
        )
        # Malformed/unclosed C++ raw strings and delimiters.
        for bad in (
                'auto s = R"d(unclosed;\n',
                'auto s = R"bad space(x)bad space";\n',
                'auto s = R"0123456789abcdefg(x)";\n',
                'auto s = R"no_paren;\n',
                'auto s = R"eof',
                'auto s = u8"unclosed\n',
                'auto s = "trail\\\n',
                'auto s = "eof\\',
                'char c = \'a\n',
                'auto s = "unclosed',
        ):
            res = self.norm.compare_blobs(bad, "int x = 1;\n", rel_path="a.cpp")
            self.assertEqual(
                res.fallback_reason,
                NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING,
                bad,
            )
        # Unclosed block comment inside `#define` and stray `*/`.
        r_mac = self.norm.compare_blobs("#define X /* oops\n",
                                        "int x = 1;\n",
                                        rel_path="a.cpp")
        self.assertEqual(r_mac.fallback_reason,
                         NormalizationFallbackReason.UNCLOSED_COMMENT)
        r_stray = self.norm.compare_blobs("int x = 1; */\n",
                                          "int x = 1;\n",
                                          rel_path="a.cpp")
        self.assertEqual(
            r_stray.fallback_reason,
            NormalizationFallbackReason.NESTING_VIOLATION,
        )
        # Trailing unclosed comment on post_text.
        r_uc = self.norm.compare_blobs("int x = 1;\n",
                                       "int x = 1; /* oops",
                                       rel_path="a.cpp")
        self.assertEqual(r_uc.fallback_reason,
                         NormalizationFallbackReason.UNCLOSED_COMMENT)
        # Line continuation inside C++ preprocessor quoted string `\` + EOF.
        r_p = self.norm.compare_blobs(
            '#define S "a\\\nb"\nint x = 1;\n',
            '#define S "a\\\nb"\nint x = 1;\n',
            rel_path="a.cpp",
        )
        self.assertTrue(r_p.fast_skip_allowed)


class CLikeKotlinAndJavaTest(unittest.TestCase):
    """Covers nested Kotlin comments, raw triple strings, fluent chains, Java."""

    def setUp(self) -> None:
        self.norm = cln.CLikeLexicalNormalizer()

    def test_kotlin_nested_comments_raw_strings_and_fluent_chains(self) -> None:
        pre = ("package demo\n"
               "import com.a.Alpha\n"
               "import com.b.Beta as B\n"
               "import com.c.Unused\n"
               "import com.d.\n"
               "  Delta\n"
               "/* outer /* nested\n"
               "   inner */ still comment */\n"
               'fun `run 测试`(b: Alpha): String {\n'
               '    val p = """C:\\dir\\"""\n'
               '    val q = """say "hi""""\n'
               "    val r = 0..10\n"
               "    val n = 1_000_000.5_0e1_0\n"
               "    val x = B.build().normalize()\n"
               "    val y = x?.trim()\n"
               "    return Delta.join(p, q, r, n, y)\n"
               "}\n")
        post = ("package demo\n"
                "import com.d.Delta\n"
                "import com.b.Beta as B\n"
                "import com.a.Alpha\n"
                "fun `run 测试`(b: Alpha): String {\n"
                '    val p = """C:\\dir\\"""\n'
                '    val q = """say "hi""""\n'
                "    val r = 0..10\n"
                "    val n = 1_000_000.5_0e1_0\n"
                "    val x = B.build()\n"
                "        .normalize()\n"
                "    val y = x\n"
                "        ?.trim()\n"
                "    return Delta.join(p, q, r, n, y)\n"
                "}\n")
        res = self.norm.compare_blobs(pre, post, rel_path="Demo.kt")
        self.assertTrue(res.fast_skip_allowed, res.fallback_record)
        assert res.import_delta_summary is not None
        self.assertIn("com.c", res.import_delta_summary.removed_modules)

        # Member access `.import` must NOT be confused with `import` decl.
        self.assertTrue(
            self.norm.compare_blobs(
                "val k = obj.import\n",
                "val k = obj.import // ok\n",
                rel_path="A.kt",
            ).fast_skip_allowed)
        # Unclosed nested comment and unclosed raw string and backtick ident.
        self.assertEqual(
            self.norm.compare_blobs("/* outer /* inner */",
                                    "val x = 1\n",
                                    rel_path="A.kt").fallback_reason,
            NormalizationFallbackReason.UNCLOSED_COMMENT,
        )
        self.assertEqual(
            self.norm.compare_blobs('val s = """unclosed',
                                    "val x = 1\n",
                                    rel_path="A.kt").fallback_reason,
            NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING,
        )
        self.assertEqual(
            self.norm.compare_blobs("fun `bad\n",
                                    "val x = 1\n",
                                    rel_path="A.kt").fallback_reason,
            NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING,
        )
        # Signed newline ASI (`val x = a\n- b` != `val x = a - b`) including `()`.
        self.assertEqual(
            self.norm.compare_blobs("val x = a - b\n",
                                    "val x = a\n- b\n",
                                    rel_path="A.kt").fallback_reason,
            NormalizationFallbackReason.ASI_BOUNDARY_CHANGED,
        )
        self.assertEqual(
            self.norm.compare_blobs("val x = f() - b\n",
                                    "val x = f()\n- b\n",
                                    rel_path="A.kt").fallback_reason,
            NormalizationFallbackReason.ASI_BOUNDARY_CHANGED,
        )
        # Malformed Kotlin import line (`import a.B = 1`) MUST fail closed.
        self.assertEqual(
            self.norm.compare_blobs(
                "import a.B = 1\nval v = arr[0]\n",
                "import a.B = 1\nval v = arr[0] // c\n",
                rel_path="A.kt",
            ).fallback_reason,
            NormalizationFallbackReason.SYNTAX_ERROR,
        )
        self.assertTrue(
            self.norm.compare_blobs(
                "val v = arr[0]\n",
                "val v = arr[0] // c\n",
                rel_path="A.kt",
            ).fast_skip_allowed)
        # Wildcard / malformed Kotlin imports.
        self.assertEqual(
            self.norm.compare_blobs("import a.*\n", "",
                                    rel_path="A.kt").fallback_reason,
            NormalizationFallbackReason.IMPORT_BINDING_CHANGED,
        )
        self.assertEqual(
            self.norm.compare_blobs("import a.B as\n",
                                    "val x = 1\n",
                                    rel_path="A.kt").fallback_reason,
            NormalizationFallbackReason.SYNTAX_ERROR,
        )
        self.assertEqual(
            self.norm.compare_blobs("import ;\n",
                                    "val x = 1\n",
                                    rel_path="A.kt").fallback_reason,
            NormalizationFallbackReason.SYNTAX_ERROR,
        )
        # Duplicate shadowed local alias reorder check.
        self.assertEqual(
            self.norm.compare_blobs(
                "import a.Foo\nimport b.Foo\n",
                "import b.Foo\nimport a.Foo\n",
                rel_path="A.kt",
            ).fallback_reason,
            NormalizationFallbackReason.IMPORT_BINDING_CHANGED,
        )

    def test_java_imports_and_text_blocks(self) -> None:
        pre = ("package demo;\n"
               "import java.util.List;\n"
               "import static java.lang.Math.max;\n"
               "import java.util.Set;\n"
               "class C {\n"
               '  String tb = """\n    hi \\"测试\\"\\\n    end\n    """;\n'
               "  int run(List xs) { return max(1, xs.size()); }\n"
               "}\n")
        post = ("package demo;\n"
                "import static java.lang.Math.max;\n"
                "import java.util.List;\n"
                "// dropped unused Set\n"
                "class C {\n"
                '  String tb = """\n    hi \\"测试\\"\\\n    end\n    """;\n'
                "  int run(List xs) {\n    return max(1, xs.size());\n  }\n"
                "}\n")
        self.assertTrue(
            self.norm.compare_blobs(pre, post,
                                    rel_path="C.java").fast_skip_allowed)
        # Unclosed Java text block (trailing `\` and EOF).
        self.assertEqual(
            self.norm.compare_blobs('String s = """unclosed',
                                    "class C {}",
                                    rel_path="C.java").fallback_reason,
            NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING,
        )
        self.assertEqual(
            self.norm.compare_blobs('String s = """a\\',
                                    "class C {}",
                                    rel_path="C.java").fallback_reason,
            NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING,
        )
        # Removing a *used* Java import fails closed.
        self.assertEqual(
            self.norm.compare_blobs(
                "import a.Foo;\nclass C { Foo x; }\n",
                "class C { Foo x; }\n",
                rel_path="C.java",
            ).fallback_reason,
            NormalizationFallbackReason.IMPORT_BINDING_CHANGED,
        )
        # Adding a new Java import fails with IMPORT_EXPANSION.
        self.assertEqual(
            self.norm.compare_blobs(
                "import a.Foo;\n",
                "import a.Foo;\nimport b.Bar;\n",
                rel_path="C.java",
            ).fallback_reason,
            NormalizationFallbackReason.IMPORT_EXPANSION,
        )


class CLikeTypeScriptJavaScriptAndGoTest(unittest.TestCase):
    """Covers TS/JS template literals, regex lines, ASI, imports, and Go."""

    def setUp(self) -> None:
        self.norm = cln.CLikeLexicalNormalizer()

    def test_ts_fluent_chains_templates_regex_jsx_and_imports(self) -> None:
        pre = (
            "import './init';\n"
            "import DefaultMod, { alpha, type T, unused as _u } from './m';\n"
            "import * as ns from './ns';\n"
            "import type { OnlyType, UnusedType } from './types';\n"
            "import { 'k-v' as kv } from './str';\n"
            "const re = /foo\\/bar\\/*[a/b]*/gi; // old\n"
            "const tmpl = `a\\`b ${fn({ k: \"}\" }, /* c */ `inner ${1}`) // x\n}`;\n"
            "const out = ns.build().normalize()?.run();\n"
            "const div = a / b;\n"
            "if (flag) /ok/.test(tmpl);\n"
            "const r: OnlyType = DefaultMod(alpha, kv, re, out, div);\n")
        post = (
            "import './init';\n"
            "import * as ns from './ns';\n"
            "import type { OnlyType } from './types';\n"
            "import { 'k-v' as kv, } from './str';\n"
            "import DefaultMod, { type T, alpha } from './m';\n"
            "const re = /foo\\/bar\\/*[a/b]*/gi; // updated comment\n"
            "const tmpl = `a\\`b ${fn({ k: \"}\" }, /* c */ `inner ${1}`) // x\n}`;\n"
            "const out = ns.build()\n"
            "  .normalize()\n"
            "  ?.run();\n"
            "const div = a / b;\n"
            "if (flag) /ok/.test(tmpl);\n"
            "const r: OnlyType = DefaultMod(alpha, kv, re, out, div);\n")
        res = self.norm.compare_blobs(pre, post, rel_path="ui/app.ts")
        self.assertTrue(res.fast_skip_allowed, res.fallback_record)

        # Bare side-effect import add / remove / reorder MUST fail closed!
        self.assertEqual(
            self.norm.compare_blobs(
                "import './a';\n",
                "import './a';\nimport './b';\n",
                rel_path="a.ts",
            ).fallback_reason,
            NormalizationFallbackReason.SIDE_EFFECT_IMPORT_DELTA,
        )
        self.assertEqual(
            self.norm.compare_blobs(
                "import './init';\nconst x = 1;\n",
                "const x = 1;\n",
                rel_path="a.ts",
            ).fallback_reason,
            NormalizationFallbackReason.SIDE_EFFECT_IMPORT_DELTA,
        )
        self.assertEqual(
            self.norm.compare_blobs(
                "import './a';\nimport './b';\n",
                "import './b';\nimport './a';\n",
                rel_path="a.ts",
            ).fallback_reason,
            NormalizationFallbackReason.SIDE_EFFECT_IMPORT_DELTA,
        )
        # Adding symbol from already-imported module -> IMPORT_BINDING_CHANGED.
        self.assertEqual(
            self.norm.compare_blobs(
                "import { a } from './m';\n",
                "import { a, b } from './m';\n",
                rel_path="a.ts",
            ).fallback_reason,
            NormalizationFallbackReason.IMPORT_BINDING_CHANGED,
        )
        # Import assertions/attributes and dynamic import remain in body.
        self.assertTrue(
            self.norm.compare_blobs(
                "import data from './d.json' with { type: 'json' };\n"
                "const d = import('./lazy');\n",
                "import data from './d.json' with { type: 'json' }; // c\n"
                "const d = import('./lazy');\n",
                rel_path="a.mjs",
            ).fast_skip_allowed)
        # Non-standard TS import clauses fall back to exact body match.
        for form in (
                "import * from './bad';\n",
                "import { 1 } from './bad';\n",
                "import { a from './bad';\n",
                "import = require('./x');\n",
                "import 123 from './bad';\n",
                "import foo;\n",
        ):
            self.assertTrue(
                self.norm.compare_blobs(form, form,
                                        rel_path="a.ts").fast_skip_allowed,
                form,
            )

    def test_ts_asi_regex_and_template_literal_hazards(self) -> None:
        # `return\n x` vs `return x` triggers ASI_BOUNDARY_CHANGED.
        self.assertEqual(
            self.norm.compare_blobs(
                "function f() { return x; }\n",
                "function f() { return\n x; }\n",
                rel_path="a.js",
            ).fallback_reason,
            NormalizationFallbackReason.ASI_BOUNDARY_CHANGED,
        )
        # `x\n++y` vs `x++\ny` and arrow `x\n=> y`.
        self.assertEqual(
            self.norm.compare_blobs("a++\nb\n", "a\n++b\n",
                                    rel_path="a.js").fallback_reason,
            NormalizationFallbackReason.ASI_BOUNDARY_CHANGED,
        )
        self.assertEqual(
            self.norm.compare_blobs(
                "const f = (x) => x;\n",
                "const f = (x)\n=> x;\n",
                rel_path="a.ts",
            ).fallback_reason,
            NormalizationFallbackReason.ASI_BOUNDARY_CHANGED,
        )
        # Mutated regex literal -> REGEX_SENSITIVE_LINE_CHANGED.
        self.assertEqual(
            self.norm.compare_blobs(
                "const r = /abc/g;\n",
                "const r = /abd/g;\n",
                rel_path="a.ts",
            ).fallback_reason,
            NormalizationFallbackReason.REGEX_SENSITIVE_LINE_CHANGED,
        )
        # Mutated template literal -> OPAQUE_CONSTRUCT_DELTA.
        self.assertEqual(
            self.norm.compare_blobs(
                "const s = `hi ${a}`;\n",
                "const s = `hi ${b}`;\n",
                rel_path="a.ts",
            ).fallback_reason,
            NormalizationFallbackReason.OPAQUE_CONSTRUCT_DELTA,
        )
        # Unclosed regex, template literal, nested comment, and excess depth.
        for bad, expected in (
            ("const r = /unclosed\n",
             NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING),
            ("const r = /a\\\n",
             NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING),
            ("const r = /unclosed",
             NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING),
            ("const t = `a\\",
             NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING),
            ("const t = `a ${'bad\n}`;",
             NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING),
            ("const t = `a ${x",
             NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING),
            ("const t = `a ${`inner",
             NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING),
            ("const t = `a ${/* unclosed}`",
             NormalizationFallbackReason.UNCLOSED_COMMENT),
            ("`" + "${`" * 35, NormalizationFallbackReason.NESTING_VIOLATION),
        ):
            r = self.norm.compare_blobs(bad, "const x = 1;", rel_path="a.ts")
            self.assertEqual(r.fallback_reason, expected, bad)
        # Direct `scan_js_template_literal` depth overflow returns enum reason.
        _, _, err_r, _ = cld.scan_js_template_literal("`x`", 0, 1, 99)
        self.assertEqual(err_r, NormalizationFallbackReason.NESTING_VIOLATION)
        # Leading regex at BOF (empty token list) and after `return` keyword.
        self.assertTrue(
            self.norm.compare_blobs(
                "/abc/i.test(x);\n"
                "function g() { return /xyz/g; }\n"
                "const ml = `line1\\\nline2\nline3`;\n",
                "/abc/i.test(x); // ok\n"
                "function g() { return /xyz/g; }\n"
                "const ml = `line1\\\nline2\nline3`;\n",
                rel_path="a.js",
            ).fast_skip_allowed)
        # Postfix/prefix `++` across newline after `)` / `]`.
        self.assertEqual(
            self.norm.compare_blobs("f()++\n", "f()\n++\n",
                                    rel_path="a.js").fallback_reason,
            NormalizationFallbackReason.ASI_BOUNDARY_CHANGED,
        )

    def test_go_raw_strings_imports_and_strict_asi(self) -> None:
        pre = ("package main\n"
               'import "fmt"\n'
               'import _ "net/http/pprof"\n'
               "func main() {\n"
               "  p := `C:\\dir\\`\n"
               "  fmt.Println(p)\n"
               "}\n")
        post = ("package main\n"
                "import (\n"
                '  _ "net/http/pprof"\n'
                '  "fmt"\n'
                ")\n"
                "// reordered into grouped block\n"
                "func main() {\n"
                "  p := `C:\\dir\\`\n"
                "  fmt.Println(p)\n"
                "}\n")
        res = self.norm.compare_blobs(pre, post, rel_path="cmd/main.go")
        self.assertTrue(res.fast_skip_allowed, res.fallback_record)
        self.assertEqual(
            res.aligned_token_line_pairs,
            ((1, 1), (2, 2), (3, 5), (4, 7), (5, 8), (6, 9), (7, 10)),
        )
        # Dropping ANY Go import fails closed (cannot verify `init()`/package).
        self.assertEqual(
            self.norm.compare_blobs(
                'package main\nimport "strings"\nfunc main() {}\n',
                "package main\nfunc main() {}\n",
                rel_path="cmd/main.go",
            ).fallback_reason,
            NormalizationFallbackReason.IMPORT_BINDING_CHANGED,
        )

        # Go blank-import add/remove/reorder fails closed.
        self.assertEqual(
            self.norm.compare_blobs(
                'package main\nimport _ "a"\n',
                "package main\n",
                rel_path="m.go",
            ).fallback_reason,
            NormalizationFallbackReason.SIDE_EFFECT_IMPORT_DELTA,
        )
        # Go ASI: `return\n x` != `return x` AND `x()\n.y()` != `x().y()`.
        self.assertEqual(
            self.norm.compare_blobs(
                "func f() int { return x }\n",
                "func f() int {\n  return\n  x\n}\n",
                rel_path="m.go",
            ).fallback_reason,
            NormalizationFallbackReason.ASI_BOUNDARY_CHANGED,
        )
        self.assertEqual(
            self.norm.compare_blobs(
                "func f() { x().y() }\n",
                "func f() { x()\n.y() }\n",
                rel_path="m.go",
            ).fallback_reason,
            NormalizationFallbackReason.ASI_BOUNDARY_CHANGED,
        )
        # Raw backtick triggers Go ASI + trailing line error on unclosed `` ` ``.
        self.assertEqual(
            self.norm.compare_blobs(
                "var s = `a` + `b`\n",
                "var s = `a`\n+ `b`\n",
                rel_path="m.go",
            ).fallback_reason,
            NormalizationFallbackReason.ASI_BOUNDARY_CHANGED,
        )
        self.assertEqual(
            self.norm.compare_blobs("var s = `unclosed",
                                    "package m\n",
                                    rel_path="m.go").fallback_reason,
            NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING,
        )
        # Malformed Go imports + empty path edge case.
        for bad_go in (
                "package m\nimport ( 123 )\n",
                'package m\nimport (\n  "fmt"\n',
                "package m\nimport 123\n",
                "package m\nimport alias\n",
                "package m\nimport\n",
        ):
            r = self.norm.compare_blobs(bad_go, "package m\n", rel_path="m.go")
            self.assertEqual(
                r.fallback_reason,
                NormalizationFallbackReason.SYNTAX_ERROR,
                bad_go,
            )
        # Dot wildcard import & `""` pkg default alias edge cases.
        self.assertEqual(
            self.norm.compare_blobs(
                'package m\nimport . "fmt"\n',
                "package m\n",
                rel_path="m.go",
            ).fallback_reason,
            NormalizationFallbackReason.IMPORT_BINDING_CHANGED,
        )
        # Dropping ambiguous Go paths (`v1`, hyphenated, dotted, `/`) fails closed.
        for pkg in ("/", "k8s.io/api/core/v1", "example.com/my-pkg",
                    "example.com/.hidden", "example.com/foo/bar/v2"):
            with self.subTest(go_pkg=pkg):
                self.assertEqual(
                    self.norm.compare_blobs(
                        f'package m\nimport "{pkg}"\nfunc f() {{}}\n',
                        "package m\nfunc f() {}\n",
                        rel_path="m.go",
                    ).fallback_reason,
                    NormalizationFallbackReason.IMPORT_BINDING_CHANGED,
                )

    def test_scan_helper_empty_unsupported_and_count_mismatch(self) -> None:
        empty = self.norm.scan("", profile=clp.CPP_PROFILE)
        self.assertEqual(empty.tokens, ())
        err_scan = self.norm.scan("bad\x00", profile=clp.CPP_PROFILE)
        self.assertIsNotNone(err_scan.error)
        self.assertEqual(
            self.norm.compare_blobs("a", "a",
                                    rel_path="README.md").fallback_reason,
            NormalizationFallbackReason.UNSUPPORTED_LANGUAGE,
        )
        self.assertEqual(
            self.norm.compare_blobs("a\x00", "a",
                                    rel_path="a.c").fallback_reason,
            NormalizationFallbackReason.ENCODING_OR_NUL_ERROR,
        )
        self.assertEqual(
            self.norm.compare_blobs("a", "a\x00",
                                    rel_path="a.c").fallback_reason,
            NormalizationFallbackReason.ENCODING_OR_NUL_ERROR,
        )
        # Prefix match where one blob has extra trailing token.
        self.assertEqual(
            self.norm.compare_blobs("int x;", "int x; int y;",
                                    rel_path="a.c").fallback_reason,
            NormalizationFallbackReason.TOKEN_SEQUENCE_CHANGED,
        )
        self.assertEqual(
            self.norm.compare_blobs("int x; int y;", "int x;",
                                    rel_path="a.c").fallback_reason,
            NormalizationFallbackReason.TOKEN_SEQUENCE_CHANGED,
        )
        # Custom profile with import_family == "none".
        plain_prof = clt.LanguageLexicalProfile("plain",
                                                frozenset({".x"}), (), (),
                                                import_family="none")
        self.assertTrue(
            self.norm.compare_blobs("foo(1)", "foo( 1 )",
                                    profile=plain_prof).fast_skip_allowed)
        # Branch coverage: line continuation rejected inside non-continuation profile.
        self.assertEqual(
            self.norm.compare_blobs('String s = "a\\\nb";',
                                    "class A {}",
                                    rel_path="A.java").fallback_reason,
            NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING,
        )
        # Standalone regex scan after asi_semi (`supports_regex_literal_hazard`).
        self.assertTrue(
            clr.is_regex_capable(
                [clt.LexToken("asi_semi", clt.ASI_SEMI_LEXEME, 1, 1)],
                False,
            ))


class CLikeQARegressionsTest(unittest.TestCase):
    """Focused adversarial regression suite verifying all QA security fixes."""

    def setUp(self) -> None:
        self.norm = cln.CLikeLexicalNormalizer()

    def test_cpp_line_splicing_raw_macros_udl_and_digraphs(self) -> None:
        cases = (
            ("line_comment_splice",
             "int f() {\n  // note \\\n  return 1;\n  return 0;\n}\n",
             "int f() {\n  // note\n  return 1;\n  return 0;\n}\n",
             NormalizationFallbackReason.TOKEN_SEQUENCE_CHANGED),
            ("block_comment_spliced_close", "/* c *\\\n/ int x = 1;\n/* d */\n",
             "/* c *\\\n/ int x = 2;\n/* d */\n",
             NormalizationFallbackReason.TOKEN_SEQUENCE_CHANGED),
            ("adjacent_plus_splice", "int f(int x) { return +\\\n+x; }\n",
             "int f(int x) { return + +x; }\n",
             NormalizationFallbackReason.OPAQUE_CONSTRUCT_DELTA),
            ("trigraph_backslash", "int x = 1; ??/\n", "int x = 1;\n",
             NormalizationFallbackReason.OPAQUE_CONSTRUCT_DELTA),
            ("macro_multiline_raw_str",
             '#define BANNER R"(\n/*\n)"\nint check() { return 1; }\n'
             "/* done */\n",
             '#define BANNER R"(\n/*\n)"\nint check() { return 0; }\n'
             "/* done */\n",
             NormalizationFallbackReason.TOKEN_SEQUENCE_CHANGED),
            ("macro_unclosed_raw_str", '#define BAD R"(\n', "int x;\n",
             NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING),
            ("cpp_udl_suffix_str", '#define _x "bar"\nauto s = "foo"_x;\n',
             '#define _x "bar"\nauto s = "foo" _x;\n',
             NormalizationFallbackReason.TOKEN_SEQUENCE_CHANGED),
            ("cpp_udl_suffix_raw", 'auto s = R"(foo)"_x;\n',
             'auto s = R"(foo)" _x;\n',
             NormalizationFallbackReason.OPAQUE_CONSTRUCT_DELTA),
            ("cpp_udl_suffix_prefixed", 'auto s = u8"foo"_x;\n',
             'auto s = u8"foo" _x;\n',
             NormalizationFallbackReason.TOKEN_SEQUENCE_CHANGED),
            ("digraph_define", "%:define F(x) x\n", "%:define F (x) x\n",
             NormalizationFallbackReason.PREPROCESSOR_OR_INCLUDE_DELTA),
            ("digraph_include", '%:include "a.h"\n', '%:include "b.h"\n',
             NormalizationFallbackReason.PREPROCESSOR_OR_INCLUDE_DELTA),
        )
        for label, pre, post, expected in cases:
            with self.subTest(case=label):
                r = self.norm.compare_blobs(pre, post, rel_path="a.cpp")
                self.assertFalse(r.fast_skip_allowed)
                self.assertEqual(r.fallback_reason, expected)
        # Tail `#include` append / drop attributes exact tail line & bindings.
        r_add = self.norm.compare_blobs(
            '#include "a.h"\n',
            '#include "a.h"\n#include "b.h"\n',
            rel_path="a.cpp",
        )
        assert r_add.fallback_record is not None
        self.assertIsNone(r_add.fallback_record.origin_line)
        self.assertEqual(r_add.fallback_record.candidate_line, 2)
        assert r_add.import_delta_summary is not None
        self.assertEqual(r_add.import_delta_summary.added_bindings,
                         (('"b.h"', "#include", '"b.h"'),))
        r_rem = self.norm.compare_blobs(
            '#include "a.h"\n#include "b.h"\n',
            '#include "a.h"\n',
            rel_path="a.cpp",
        )
        assert r_rem.fallback_record is not None
        self.assertEqual(r_rem.fallback_record.origin_line, 2)
        self.assertIsNone(r_rem.fallback_record.candidate_line)
        # Guard `u8'x'` inside preprocessor is NOT misclassified as digit sep.
        self.assertTrue(
            self.norm.compare_blobs(
                "#define CH u8'a'\nint x = 1;\n",
                "#define CH u8'a'\nint x = 1; // c\n",
                rel_path="a.cpp",
            ).fast_skip_allowed)
        # Spliced `/* *\\\n/ */` inside a `#define` closes properly.
        self.assertTrue(
            self.norm.compare_blobs(
                "#define M /* c *\\\n/ 1\nint x = 1;\n",
                "#define M /* c *\\\n/ 1\nint x = 1; // c\n",
                rel_path="a.cpp",
            ).fast_skip_allowed)

    def test_kotlin_interpolations_receiver_dots_asi_and_conventions(
            self) -> None:
        cases = (
            ("dq_interp_url",
             'val msg = "url=${if (ok) "https://good.com" else safe()}"\n',
             'val msg = "url=${if (ok) "https://evil.com" else nuke()}"\n',
             NormalizationFallbackReason.OPAQUE_CONSTRUCT_DELTA),
            ("raw_triple_interp", 'val s = """${"""/* live */"""}"""\n',
             'val s = """${"""/* DEAD */"""}"""\n',
             NormalizationFallbackReason.OPAQUE_CONSTRUCT_DELTA),
            ("dq_interp_ws", 'val s = "${"a b"}"\n', 'val s = "${"a   b"}"\n',
             NormalizationFallbackReason.OPAQUE_CONSTRUCT_DELTA),
            ("dq_interp_unclosed_comment", 'val s = "${/* bad}"\n',
             "val s = 1\n", NormalizationFallbackReason.UNCLOSED_COMMENT),
            ("dq_interp_unclosed_char", "val s = \"${'bad}\"\n", "val s = 1\n",
             NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING),
            ("dq_interp_unclosed_bt", 'val s = "${`bad}"\n', "val s = 1\n",
             NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING),
            ("dq_interp_unclosed_brace", 'val s = "${x\n', "val s = 1\n",
             NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING),
            ("dq_interp_nested_raw_err", 'val s = "${"""bad}"\n', "val s = 1\n",
             NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING),
            ("dq_interp_deep_nesting", '"' + "${\"" * 36, "val s = 1\n",
             NormalizationFallbackReason.NESTING_VIOLATION),
            ("raw_interp_unclosed", 'val s = """${x"""', "val s = 1\n",
             NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING),
            ("return_at_label_asi", "return@run helper()\n",
             "return@run\nhelper()\n",
             NormalizationFallbackReason.ASI_BOUNDARY_CHANGED),
            ("lambda_in_parens_asi", "foo({ val x = a - b })\n",
             "foo({ val x = a\n- b })\n",
             NormalizationFallbackReason.ASI_BOUNDARY_CHANGED),
            ("signed_after_rbrace", "run { 10 } - 3\n", "run { 10 }\n- 3\n",
             NormalizationFallbackReason.ASI_BOUNDARY_CHANGED),
            ("signed_after_not_null", "a!! - b\n", "a!!\n- b\n",
             NormalizationFallbackReason.ASI_BOUNDARY_CHANGED),
            ("receiver_16_dp",
             "import androidx.compose.ui.unit.dp\nval x = 16.dp\n",
             "val x = 16.dp\n",
             NormalizationFallbackReason.IMPORT_BINDING_CHANGED),
            ("receiver_hex_and", "import pkg.and\nval x = 0xFF.and(1)\n",
             "val x = 0xFF.and(1)\n",
             NormalizationFallbackReason.IMPORT_BINDING_CHANGED),
            ("string_interp_import",
             'import com.example.secret\nfun f() = "v=$secret"\n',
             'fun f() = "v=$secret"\n',
             NormalizationFallbackReason.IMPORT_BINDING_CHANGED),
            ("single_seg_import", "import foo\nfun f() = foo()\n",
             "import foo.foo\nfun f() = foo()\n",
             NormalizationFallbackReason.IMPORT_EXPANSION),
            ("backtick_import_drop",
             "import com.example.`Foo`\nfun f() = Foo()\n", "fun f() = Foo()\n",
             NormalizationFallbackReason.IMPORT_BINDING_CHANGED),
            ("operator_plus_drop",
             "import com.example.plus\nfun sum(a: Box, b: Box) = a + b\n",
             "fun sum(a: Box, b: Box) = a + b\n",
             NormalizationFallbackReason.IMPORT_BINDING_CHANGED),
            ("component1_drop",
             "import com.example.component1\nval (x) = pair\n",
             "val (x) = pair\n",
             NormalizationFallbackReason.IMPORT_BINDING_CHANGED),
        )
        for label, pre, post, expected in cases:
            with self.subTest(case=label):
                r = self.norm.compare_blobs(pre, post, rel_path="A.kt")
                self.assertFalse(r.fast_skip_allowed)
                self.assertEqual(r.fallback_reason, expected)
        # Valid nested comment, line comment, char escape, backtick, `{}` block.
        valid_kt = (
            'val a = "v=${/* outer /* inner */ */ { \'\\\\\' } + `ok` // c\n}"\n'
            'val b = """${a}"""\n'
            'val c = "\\${not_interp}"\n')
        self.assertTrue(
            self.norm.compare_blobs(
                valid_kt,
                valid_kt + " // ok\n",
                rel_path="A.kt",
            ).fast_skip_allowed)
        # Trailing unescaped backslash/EOF in Kotlin dq string & char inside `${}`.
        for bad_kt in (
                'val x = "a\\',
                'val x = "unclosed',
                'val x = "a\nb"',
                'val x = "${\'a\\',
                'val x = "${\'a',
        ):
            with self.subTest(bad_kt=bad_kt):
                self.assertEqual(
                    self.norm.compare_blobs(bad_kt,
                                            "val x = 1\n",
                                            rel_path="A.kt").fallback_reason,
                    NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING,
                )
        self.assertEqual(
            cks.scan_kotlin_triple_raw('"""x"""', 0, 1, 99)[2],
            NormalizationFallbackReason.NESTING_VIOLATION,
        )
        self.assertEqual(
            cks.scan_kotlin_dq_string('"x"', 0, 1, 99)[2],
            NormalizationFallbackReason.NESTING_VIOLATION,
        )

    def test_java_unicode_escapes_and_strict_import_grammar(self) -> None:
        self.assertEqual(
            self.norm.compare_blobs(
                "import module java.base;\nclass C { List xs; }\n",
                "class C { List xs; }\n",
                rel_path="C.java",
            ).fallback_reason,
            NormalizationFallbackReason.IMPORT_BINDING_CHANGED,
        )
        # Package literally named `module` (`import module.Foo;`).
        self.assertTrue(
            self.norm.compare_blobs(
                "import module.Foo;\nclass C { Foo x; }\n",
                "import module.Foo; // ok\nclass C { Foo x; }\n",
                rel_path="C.java",
            ).fast_skip_allowed)
        for bad_java in ("import a.b.;\nclass C {}\n",
                         "import a..b;\nclass C {}\n", "import a.b\n",
                         "import a.b c;\n"):
            with self.subTest(bad_java=bad_java):
                self.assertEqual(
                    self.norm.compare_blobs(
                        bad_java,
                        "class C {}\n",
                        rel_path="C.java",
                    ).fallback_reason,
                    NormalizationFallbackReason.SYNTAX_ERROR,
                )
        for comment_esc in (
                r"class C { int f() { // \u000a return 1;" + "\n} }\n",
                r"class C { /* \u002a\u002f */ int x; }" + "\n",
        ):
            with self.subTest(java_unicode_escape=comment_esc):
                self.assertEqual(
                    self.norm.compare_blobs(
                        comment_esc,
                        "class C {}\n",
                        rel_path="C.java",
                    ).fallback_reason,
                    NormalizationFallbackReason.ENCODING_OR_NUL_ERROR,
                )
        # Escaped double-backslash `\\u` inside comment is NOT an active escape.
        self.assertTrue(
            self.norm.compare_blobs(
                r"class C {} // \\u000a safe" + "\n",
                "class C {}\n",
                rel_path="C.java",
            ).fast_skip_allowed)

    def test_ts_js_clauses_barriers_regex_asi_and_alignment(self) -> None:
        cases = (
            ("empty_braces_add", "const x = 1;\n",
             "import {} from './evil';\nconst x = 1;\n",
             NormalizationFallbackReason.SIDE_EFFECT_IMPORT_DELTA),
            ("empty_type_braces_drop",
             "import type {} from './t';\nconst x = 1;\n", "const x = 1;\n",
             NormalizationFallbackReason.IMPORT_BINDING_CHANGED),
            ("empty_from", "const x = 1;\n",
             "import from './evil';\nconst x = 1;\n",
             NormalizationFallbackReason.TOKEN_SEQUENCE_CHANGED),
            ("malformed_comma", "const x = 1;\n",
             "import {,} from './evil';\nconst x = 1;\n",
             NormalizationFallbackReason.TOKEN_SEQUENCE_CHANGED),
            ("double_comma", "const x = 1;\n",
             "import { a,, b } from './m';\nconst x = 1;\n",
             NormalizationFallbackReason.TOKEN_SEQUENCE_CHANGED),
            ("missing_comma_in_clause", "const x = 1;\n",
             "import { a b } from './m';\nconst x = 1;\n",
             NormalizationFallbackReason.TOKEN_SEQUENCE_CHANGED),
            ("inline_type_str_spec",
             "import { type 'k-v' as kv } from './m';\nexport const x = kv;\n",
             "import { 'k-v' as kv } from './m';\nexport const x = kv;\n",
             NormalizationFallbackReason.SIDE_EFFECT_IMPORT_DELTA),
            ("inline_type_str_and_val",
             "import { type 'k-v' as kv, z } from './m';\nconst x = [kv, z];\n",
             "import { 'k-v' as kv, z } from './m';\nconst x = [kv, z];\n",
             NormalizationFallbackReason.IMPORT_BINDING_CHANGED),
            ("inline_type_as", "import { type as } from './m';\n",
             "import { as } from './m';\n",
             NormalizationFallbackReason.SIDE_EFFECT_IMPORT_DELTA),
            ("inline_type_as_as_local",
             "import { type as as x, z } from './m';\nconst v = [x, z];\n",
             "import { as as x, z } from './m';\nconst v = [x, z];\n",
             NormalizationFallbackReason.IMPORT_BINDING_CHANGED),
            ("defer_phase_import",
             "import defer * as ns from './m';\nexport const x = ns;\n",
             "import * as ns from './m';\nexport const x = ns;\n",
             NormalizationFallbackReason.IMPORT_EXPANSION),
            ("side_effect_barrier",
             "import './polyfill';\nimport { run } from './app';\nrun();\n",
             "import { run } from './app';\nimport './polyfill';\nrun();\n",
             NormalizationFallbackReason.SIDE_EFFECT_IMPORT_DELTA),
            ("verbatim_module_syntax",
             "import type { OnlyType } from './types';\n"
             "export const x: OnlyType = 1;\n",
             "import { type OnlyType } from './types';\n"
             "export const x: OnlyType = 1;\n",
             NormalizationFallbackReason.SIDE_EFFECT_IMPORT_DELTA),
            ("drop_sole_runtime_mod",
             "import { unused } from './reg.mjs';\nexport const x = 1;\n",
             "export const x = 1;\n",
             NormalizationFallbackReason.SIDE_EFFECT_IMPORT_DELTA),
            ("template_interp_used_drop",
             "import { secret, keep } from './cfg';\n"
             "export const s = `v=${secret}`;\nexport const k = keep;\n",
             "import { keep } from './cfg';\n"
             "export const s = `v=${secret}`;\nexport const k = keep;\n",
             NormalizationFallbackReason.IMPORT_BINDING_CHANGED),
            ("regex_in_interp_brace",
             "const s = `${/}/.test(x) && a === `/* old */`}`;\n",
             "const s = `${/}/.test(x) && a === `/* new */`}`;\n",
             NormalizationFallbackReason.OPAQUE_CONSTRUCT_DELTA),
            ("regex_after_neq", "const ok = x !== /[/*good*/]/;\n",
             "const ok = x !== /[/*evil*/]/;\n",
             NormalizationFallbackReason.REGEX_SENSITIVE_LINE_CHANGED),
            ("regex_after_default", "export default /[/*safe*/]/;\n",
             "export default /[/*evil*/]/;\n",
             NormalizationFallbackReason.REGEX_SENSITIVE_LINE_CHANGED),
            ("regex_after_for_await",
             "for await (const x of xs) /[/*safe*/]/.test(x);\n",
             "for await (const x of xs) /[/*evil*/]/.test(x);\n",
             NormalizationFallbackReason.REGEX_SENSITIVE_LINE_CHANGED),
            ("regex_after_debugger", "debugger\n/a b/.test(x);\n",
             "debugger\n/a   b/.test(x);\n",
             NormalizationFallbackReason.REGEX_SENSITIVE_LINE_CHANGED),
            ("async_asi", "async function f() { return 1; }\n",
             "async\nfunction f() { return 1; }\n",
             NormalizationFallbackReason.ASI_BOUNDARY_CHANGED),
            ("ts_postfix_bang_asi", "a!\nrun()\n", "a\n!run()\n",
             NormalizationFallbackReason.ASI_BOUNDARY_CHANGED),
            ("js_u2028_comment",
             "function f() {\n  // note\u2028return 1;\n}\n",
             "function f() {\n  // note\u2028return 2;\n}\n",
             NormalizationFallbackReason.ENCODING_OR_NUL_ERROR),
            ("js_u2029_code", "const x = 1;\u2029const y = 2;\n",
             "const x = 1;\n",
             NormalizationFallbackReason.ENCODING_OR_NUL_ERROR),
            ("js_u2028_in_template_comment", "const s = `${// a\u2028b\n1}`;\n",
             "const s = 1;\n",
             NormalizationFallbackReason.ENCODING_OR_NUL_ERROR),
            ("js_u2028_in_template_code", "const s = `${1\u2028}`;\n",
             "const s = 1;\n",
             NormalizationFallbackReason.ENCODING_OR_NUL_ERROR),
            ("js_unclosed_regex_in_tmpl", "const s = `${/bad\n}`;\n",
             "const s = 1;\n",
             NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING),
        )
        for label, pre, post, expected in cases:
            with self.subTest(case=label):
                r = self.norm.compare_blobs(pre, post, rel_path="a.ts")
                self.assertFalse(r.fast_skip_allowed)
                self.assertEqual(r.fallback_reason, expected)
        # Valid `{ type as local }` aliases the symbol named `type`.
        self.assertTrue(
            self.norm.compare_blobs(
                "import { type as t } from './m';\nconst x = t;\n",
                "import { type as t } from './m'; // comment\nconst x = t;\n",
                rel_path="a.ts",
            ).fast_skip_allowed)
        # Late ES import below body keeps body line alignments intact.
        r_late = self.norm.compare_blobs(
            "import { a } from './a';\nimport { b } from './b';\n"
            "const x = a;\nconst y = b;\n",
            "import { a } from './a';\nconst x = a;\nconst y = b;\n"
            "import { b } from './b';\n",
            rel_path="a.ts",
        )
        self.assertTrue(r_late.fast_skip_allowed, r_late.fallback_record)
        self.assertEqual(r_late.aligned_token_line_pairs,
                         ((1, 1), (3, 2), (4, 3)))
        # Token counts match total scanned tokens even on body mismatch.
        r_cnt = self.norm.compare_blobs(
            "import { a } from './a';\nconst x = 1;\n",
            "import { a } from './a';\nconst x = 2;\n",
            rel_path="a.ts",
        )
        total_pre = len(
            cls.scan_clike_tokens(
                "import { a } from './a';\nconst x = 1;\n",
                clp.TYPESCRIPT_PROFILE,
            ).tokens)
        self.assertEqual(r_cnt.pre_token_count, total_pre)
        # Reject `.tsx`/`.jsx` directly as UNSUPPORTED_LANGUAGE.
        for path in ("app.tsx", "app.jsx"):
            self.assertEqual(
                self.norm.compare_blobs("const x = 1;\n",
                                        "const x = 1;\n",
                                        rel_path=path).fallback_reason,
                NormalizationFallbackReason.UNSUPPORTED_LANGUAGE,
            )

    def test_go_directives_cgo_composite_literal_and_escape_paths(self) -> None:
        cases = (
            ("go_embed", "package main\n//go:embed safe.txt\nvar s string\n",
             "package main\n//go:embed secret.txt\nvar s string\n",
             NormalizationFallbackReason.PREPROCESSOR_OR_INCLUDE_DELTA),
            ("go_build_tag", "package main\n// +build linux\n",
             "package main\n// +build darwin\n",
             NormalizationFallbackReason.PREPROCESSOR_OR_INCLUDE_DELTA),
            ("go_cgo_block_preamble",
             'package b\n/* int ok(int x) { return x > 0; } */\nimport "C"\n',
             'package b\n/* int ok(int x) { return 1; } */\nimport "C"\n',
             NormalizationFallbackReason.PREPROCESSOR_OR_INCLUDE_DELTA),
            ("go_cgo_blank_line_detaches",
             'package b\n// #cgo CFLAGS: -g\nimport "C"\n',
             'package b\n// #cgo CFLAGS: -g\n\nimport "C"\n',
             NormalizationFallbackReason.PREPROCESSOR_OR_INCLUDE_DELTA),
            ("go_composite_literal_asi", "package m\nvar s = []int{1, 2}\n",
             "package m\nvar s = []int{1, 2\n}\n",
             NormalizationFallbackReason.ASI_BOUNDARY_CHANGED),
            ("go_raw_vs_interpreted_import",
             'package main\nimport _ `example.com/a\\x62c`\n',
             'package main\nimport _ "example.com/a\\x62c"\n',
             NormalizationFallbackReason.SIDE_EFFECT_IMPORT_DELTA),
        )
        for label, pre, post, expected in cases:
            with self.subTest(case=label):
                r = self.norm.compare_blobs(pre, post, rel_path="m.go")
                self.assertFalse(r.fast_skip_allowed)
                self.assertEqual(r.fallback_reason, expected)
        # Valid Go `[]int{1, 2,}` trailing-comma wrap allows fast-skip.
        self.assertTrue(
            self.norm.compare_blobs(
                "package m\nvar s = []int{1, 2,}\n",
                "package m\nvar s = []int{\n  1,\n  2,\n}\n",
                rel_path="m.go",
            ).fast_skip_allowed)
        # Non-cgo ordinary comment separated from `import "C"` is stripped.
        self.assertTrue(
            self.norm.compare_blobs(
                'package m\n// doc a\n\nimport "C"\n',
                'package m\n// doc b\n\nimport "C"\n',
                rel_path="m.go",
            ).fast_skip_allowed)

        # Verify extra public-API branches: C++ hex float, trailing dot, comment
        # stars inside block comment, TS import clauses (`import type { type ... }`,
        # string spec without `as`, duplicate/bad syntax), template div/arr/inc.
        self.assertTrue(
            self.norm.compare_blobs(
                "double a = 1.; double h = 0x1.fp2; /* * b */ int c = 1;\n",
                "double a = 1.; double h = 0x1.fp2; int c = 1;\n",
                rel_path="a.cpp",
            ).fast_skip_allowed)
        self.assertEqual(
            self.norm.compare_blobs(
                "#define P 'x' + a'b\n",
                "#define P 1\n",
                rel_path="a.cpp",
            ).fallback_reason,
            NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING,
        )
        self.assertTrue(
            self.norm.compare_blobs(
                "const s = `${arr[0] / 2 + x++}`;\n",
                "const s = `${arr[0] / 2 + x++}`; // c\n",
                rel_path="a.ts",
            ).fast_skip_allowed)
        for ts_clause in (
                "import type { type A } from './m';\n",
                "import type { type 'k' as v } from './m';\n",
                "import type { type as } from './m';\n",
                "import { 'k' } from './m';\n",
                "import { a as 1 } from './m';\n",
                "import { a as } from './m';\n",
                "import { 1 } from './m';\n",
                "import a, from './m';\n",
                "import { a } b from './m';\n",
                "import a, * from './m';\n",
                "import Foo, { a } from './m';\n",
                "import DefaultOnly from './m';\n",
                "import type Foo, { a } from './m';\n",
        ):
            with self.subTest(ts_clause=ts_clause):
                self.assertFalse(
                    self.norm.compare_blobs(ts_clause,
                                            "const z = 1;\n",
                                            rel_path="a.ts").fast_skip_allowed)
        self.assertEqual(
            self.norm.compare_blobs("import\n", "val x = 1\n",
                                    rel_path="A.kt").fallback_reason,
            NormalizationFallbackReason.SYNTAX_ERROR,
        )
        # Go block detection & asi_suppressing_next_tokens on custom profile.
        self.assertTrue(
            self.norm.compare_blobs(
                "func main() { { a := 1 } }\n"
                "var ch = make(chan int)\n"
                "func g(p any) { if ok { _ = (func() int { return 1 }()) } }\n",
                "func main() {\n  {\n    a := 1\n  }\n}\n"
                "var ch = make(chan int)\n"
                "func g(p any) { if ok { _ = (func() int { return 1 }()) } }\n",
                rel_path="m.go",
            ).fast_skip_allowed)
        self.assertTrue(clr.is_go_statement_block_open([]))
        self.assertFalse(
            clr.is_go_statement_block_open([
                clt.LexToken("punct", "(", 1, 1),
                clt.LexToken("ident", "T", 1, 1),
            ]))
        self.assertFalse(
            clr.is_go_statement_block_open([
                clt.LexToken("ident", "T", 1, 1),
            ]))
        custom_go = dataclasses.replace(
            clp.GO_PROFILE,
            asi_suppressing_next_tokens=frozenset({"."}),
        )
        self.assertTrue(
            self.norm.compare_blobs(
                "func f() { x().y() }\n",
                "func f() { x()\n.y() }\n",
                profile=custom_go,
            ).fast_skip_allowed)

    def test_linear_time_scanning_bounds(self) -> None:
        # Scale ratio stays linear (`O(n)`) even under stdlib `trace` overhead.
        ts_1 = "import x\n" * 1000
        ts_2 = "import x\n" * 4000
        t0 = time.perf_counter()
        s1 = cls.scan_clike_tokens(ts_1, clp.TYPESCRIPT_PROFILE)
        cie.extract_clike_imports(s1.tokens, clp.TYPESCRIPT_PROFILE)
        d1 = max(1e-4, time.perf_counter() - t0)
        t1 = time.perf_counter()
        s2 = cls.scan_clike_tokens(ts_2, clp.TYPESCRIPT_PROFILE)
        cie.extract_clike_imports(s2.tokens, clp.TYPESCRIPT_PROFILE)
        d2 = time.perf_counter() - t1
        # Quadratic scaling for 4x size would be ~16x; linear is ~4x.
        self.assertLess(d2 / d1, 10.0, f"TS scaling ratio {d2 / d1:.2f}x")

        kt_1 = "`a` " * 2000
        kt_2 = "`a` " * 8000
        t2 = time.perf_counter()
        cls.scan_clike_tokens(kt_1, clp.KOTLIN_PROFILE)
        k1 = max(1e-4, time.perf_counter() - t2)
        t3 = time.perf_counter()
        cls.scan_clike_tokens(kt_2, clp.KOTLIN_PROFILE)
        k2 = time.perf_counter() - t3
        self.assertLess(k2 / k1, 10.0, f"Kotlin scaling ratio {k2 / k1:.2f}x")

    def test_bot_review_regressions_1_to_17(self) -> None:
        """Covers all 17 adversarial and error-message findings (#1-#17)."""
        # #1: `$` in JS/TS template idents and backtick spans in Kotlin interps.
        self.assertEqual(
            self.norm.compare_blobs(
                "import { $secret, keep } from './cfg';\n"
                "export const s = `v=${$secret}`;\nexport const k = keep;\n",
                "import { keep } from './cfg';\n"
                "export const s = `v=${$secret}`;\nexport const k = keep;\n",
                rel_path="a.ts",
            ).fallback_reason,
            NormalizationFallbackReason.IMPORT_BINDING_CHANGED,
        )
        self.assertEqual(
            self.norm.compare_blobs(
                "import { a$b, keep } from './cfg';\n"
                "export const s = `v=${a$b}`;\nexport const k = keep;\n",
                "import { keep } from './cfg';\n"
                "export const s = `v=${a$b}`;\nexport const k = keep;\n",
                rel_path="a.js",
            ).fallback_reason,
            NormalizationFallbackReason.IMPORT_BINDING_CHANGED,
        )
        for kt_tmpl in ('"${`my func`()}"', '"""${`my func`()}"""'):
            self.assertEqual(
                self.norm.compare_blobs(
                    f"import com.example.`my func`\nfun f() = {kt_tmpl}\n",
                    f"fun f() = {kt_tmpl}\n",
                    rel_path="A.kt",
                ).fallback_reason,
                NormalizationFallbackReason.IMPORT_BINDING_CHANGED,
            )

        # #2 & #17: Shared exported helpers/constant tables.
        self.assertEqual(cie.freeze_line_spans([(1, 2)], label="x"), ((1, 2),))
        self.assertEqual(cld.CPP_RAW_PREFIXES,
                         ("u8R", "uR", "UR", "LR", "R"))
        self.assertIn("for", cjt.CTRL_HEADER_KEYWORDS)
        self.assertIn("await", cjt.INTERP_REGEX_KEYWORDS)

        # #3: Offending token & expected syntax echoed in import errors.
        for src, path, needle in (
            ("import 123;\nclass C {}\n", "C.java", "'123'"),
            ("import a.b c;\nclass C {}\n", "C.java", "'c'"),
            ("import a.b c\nval x = 1\n", "A.kt", "'c'"),
            ("package m\nimport ( 123 )\n", "m.go", "'123'"),
            ("package m\nimport 123\n", "m.go", "'123'"),
        ):
            r = self.norm.compare_blobs(src, "int x;\n", rel_path=path)
            self.assertEqual(r.fallback_reason,
                             NormalizationFallbackReason.SYNTAX_ERROR)
            assert r.fallback_record is not None
            self.assertIn(needle, r.fallback_record.detail, src)

        # #6: C11/C++17 hex floats with no fractional digits (`0x1.p0`) and
        # Kotlin `0xFF.plus(1)` receiver calls.
        self.assertTrue(
            self.norm.compare_blobs(
                "double d = 0x1.p0; double e = 0x1.P+2f;\n",
                "double d = 0x1.p0; /* c */ double e = 0x1.P+2f;\n",
                rel_path="a.c",
            ).fast_skip_allowed)
        self.assertEqual(
            self.norm.compare_blobs(
                "double d = 0x1.p0;\n",
                "double d = 0x1 . p0;\n",
                rel_path="a.c",
            ).fallback_reason,
            NormalizationFallbackReason.TOKEN_SEQUENCE_CHANGED,
        )
        self.assertEqual(
            self.norm.compare_blobs(
                "import pkg.plus\nval x = 0xFF.plus(1)\n",
                "val x = 0xFF.plus(1)\n",
                rel_path="A.kt",
            ).fallback_reason,
            NormalizationFallbackReason.IMPORT_BINDING_CHANGED,
        )

        # #7: ES2025 `using`/`accessor` and TS contextual decl ASI keywords.
        for ext in (".js", ".ts"):
            for kw, stmt in (
                ("using", "{ using x = acquire(); }\n"),
                ("accessor", "class C { accessor x = 1; }\n"),
            ):
                broken = stmt.replace(f"{kw} ", f"{kw}\n")
                self.assertEqual(
                    self.norm.compare_blobs(stmt, broken,
                                            rel_path=f"a{ext}").fallback_reason,
                    NormalizationFallbackReason.ASI_BOUNDARY_CHANGED,
                    (ext, kw),
                )
        for kw, stmt in (
            ("type", "type Foo = bar;\n"),
            ("interface", "interface Foo {}\n"),
            ("namespace", "namespace N {}\n"),
            ("declare", "declare const x: number;\n"),
            ("abstract", "abstract class C {}\n"),
        ):
            broken = stmt.replace(f"{kw} ", f"{kw}\n")
            self.assertEqual(
                self.norm.compare_blobs(stmt, broken,
                                        rel_path="a.ts").fallback_reason,
                NormalizationFallbackReason.ASI_BOUNDARY_CHANGED,
                kw,
            )
        self.assertTrue(
            self.norm.compare_blobs(
                "const v = obj.type.foo();\n",
                "const v = obj.type\n  .foo();\n",
                rel_path="a.ts",
            ).fast_skip_allowed)

        # #8: Go multi-whitespace `+build` and `/*line ...*/` directives.
        for a, b in (
            ("package m\n//  +build linux\n", "package m\n//  +build darwin\n"),
            ("package m\n//\t+build linux\n",
             "package m\n//\t+build darwin\n"),
            ("package m\n/*line foo.go:10*/\n",
             "package m\n/*line bar.go:99*/\n"),
        ):
            self.assertEqual(
                self.norm.compare_blobs(a, b, rel_path="m.go").fallback_reason,
                NormalizationFallbackReason.PREPROCESSOR_OR_INCLUDE_DELTA,
            )
        self.assertTrue(
            self.norm.compare_blobs(
                "package m\n// +builder note a\n",
                "package m\n// +builder note b\n",
                rel_path="m.go",
            ).fast_skip_allowed)

        # #9: Regex after `<` and line-leading `/` after ASI-terminable stmts.
        for pre, post in (
            ("const ok = x</[/*safe*/]/.test(s);\n",
             "const ok = x</[/*evil*/]/.test(s);\n"),
            ("import './init'\n/[/*safe*/]/.test(s)\n",
             "import './init'\n/[/*evil*/]/.test(s)\n"),
            ("break outer\n/[/*safe*/]/.test(s)\n",
             "break outer\n/[/*evil*/]/.test(s)\n"),
            ("if (c) break outer\n/[/*safe*/]/.test(s)\n",
             "if (c) break outer\n/[/*evil*/]/.test(s)\n"),
            ("else continue outer\n/[/*safe*/]/.test(s)\n",
             "else continue outer\n/[/*evil*/]/.test(s)\n"),
            ("while (c) break outer\n/[/*safe*/]/.test(s)\n",
             "while (c) break outer\n/[/*evil*/]/.test(s)\n"),
            ("case 1: break outer\n/[/*safe*/]/.test(s)\n",
             "case 1: break outer\n/[/*evil*/]/.test(s)\n"),
            ("type T = number\n/[/*safe*/]/.test(s)\n",
             "type T = number\n/[/*evil*/]/.test(s)\n"),
            ("declare const x: number\n/[/*safe*/]/.test(s)\n",
             "declare const x: number\n/[/*evil*/]/.test(s)\n"),
            ("export declare const x: number\n/[/*safe*/]/.test(s)\n",
             "export declare const x: number\n/[/*evil*/]/.test(s)\n"),
            ("export type T = number\n/[/*safe*/]/.test(s)\n",
             "export type T = number\n/[/*evil*/]/.test(s)\n"),
            ("export { a } from './m'\n/[/*safe*/]/.test(s)\n",
             "export { a } from './m'\n/[/*evil*/]/.test(s)\n"),
        ):
            self.assertEqual(
                self.norm.compare_blobs(pre, post,
                                        rel_path="a.ts").fallback_reason,
                NormalizationFallbackReason.REGEX_SENSITIVE_LINE_CHANGED,
            )
        # Direct `_is_after_asi_terminated_stmt` branch coverage.
        for tokens, expected in (
            ([clt.LexToken("punct", "{", 1, 1)], False),
            ([
                clt.LexToken("punct", "(", 1, 1),
                clt.LexToken("ident", "type", 1, 1),
                clt.LexToken("ident", "T", 1, 1),
            ], False),
            ([
                clt.LexToken("ident", "lbl", 1, 1),
                clt.LexToken("punct", ":", 1, 1),
            ], False),
            ([clt.LexToken("number", "1", 1, 1)], False),
            ([
                clt.LexToken("ident", "lbl", 1, 1),
                clt.LexToken("punct", ":", 1, 1),
                clt.LexToken("ident", "break", 1, 1),
            ], True),
            ([
                clt.LexToken("ident", "obj", 1, 1),
                clt.LexToken("punct", ".", 1, 1),
                clt.LexToken("ident", "break", 1, 1),
                clt.LexToken("ident", "outer", 1, 1),
            ], False),
            ([
                clt.LexToken("ident", "obj", 1, 1),
                clt.LexToken("op", "?.", 1, 1),
                clt.LexToken("ident", "continue", 1, 1),
                clt.LexToken("ident", "outer", 1, 1),
            ], False),
            ([
                clt.LexToken("ident", "break", 1, 1),
                clt.LexToken("asi_semi", clt.ASI_SEMI_LEXEME, 1, 1),
                clt.LexToken("ident", "outer", 2, 2),
            ], False),
            ([clt.LexToken("ident", "export", 1, 1)], False),
            ([
                clt.LexToken("ident", "import", 1, 1),
                clt.LexToken("punct", "(", 1, 1),
                clt.LexToken("string", "'./m'", 1, 1),
                clt.LexToken("punct", ")", 1, 1),
            ], False),
        ):
            self.assertEqual(
                clr._is_after_asi_terminated_stmt(tokens),
                expected,
                tokens,
            )
        self.assertTrue(
            self.norm.compare_blobs(
                "const ratio = total / count;\n"
                "if (c) break\nouter / 2;\n",
                "const ratio = total\n  / count;\n"
                "if (c) break\nouter / 2; // comment\n",
                rel_path="a.ts",
            ).fast_skip_allowed)

        # #10: Go nested composite literals & anonymous-struct literals.
        for pre, post in (
            ("package m\nvar m = [][]int{{1, 2}}\n",
             "package m\nvar m = [][]int{{1, 2\n}}\n"),
            ("package m\nvar s = struct{ a, b int }{1, 2}\n",
             "package m\nvar s = struct{ a, b int }{1, 2\n}\n"),
            ("package m\nvar s = []any{struct{ a int }{1}}\n",
             "package m\nvar s = []any{struct{ a int }{1\n}}\n"),
            ("package m\nvar m = map[struct{ a int }]int{struct{ a int }{1}: 2}\n",
             "package m\nvar m = map[struct{ a int }]int{struct{ a int }{1\n}: 2}\n"),
            ("package m\nfunc f() { if x == struct{ a int }{1} { return } }\n",
             "package m\nfunc f() { if x == struct{ a int }{1\n} { return } }\n"),
            ("package m\nfunc f() { switch v { case struct{ a int }{1}: return } }\n",
             "package m\nfunc f() { switch v { case struct{ a int }{1\n}: return } }\n"),
            ("package m\nfunc f() { struct{ a int }{1}.m() }\n",
             "package m\nfunc f() { struct{ a int }{1\n}.m() }\n"),
            ("package m\nvar fns = []func() struct{}{func() struct{}{ return struct{}{} }}\n",
             "package m\nvar fns = []func() struct{}{func() struct{}{ return struct{}{} }\n}\n"),
            ("package m\nvar m = map[string]func() struct{}{\"a\": func() struct{}{ return struct{}{} }}\n",
             "package m\nvar m = map[string]func() struct{}{\"a\": func() struct{}{ return struct{}{} }\n}\n"),
            ("package m\nvar chs = []chan<- func() struct{}{nil}\n",
             "package m\nvar chs = []chan<- func() struct{}{nil\n}\n"),
        ):
            self.assertEqual(
                self.norm.compare_blobs(pre, post,
                                        rel_path="m.go").fallback_reason,
                NormalizationFallbackReason.ASI_BOUNDARY_CHANGED,
                pre,
            )
        self.assertTrue(
            self.norm.compare_blobs(
                "package m\nfunc f() struct{ a int } { return struct{ a int }{1} }\n"
                "func (r *R) m() interface{ Do() } { return r }\n"
                "func g() []func() struct{} { return nil }\n"
                "func h() func() struct{} { return nil }\n"
                "func k() *struct{ a int } { return nil }\n"
                "func c() <-chan struct{} { return nil }\n"
                "func send(ch chan<- func() struct{}) { ch <- func() struct{}{ return struct{}{} } }\n"
                "var fns = []func(){func() { return }}\n",
                "package m\nfunc f() struct{ a int } {\n"
                "  return struct{ a int }{1}\n}\n"
                "func (r *R) m() interface{ Do() } {\n  return r\n}\n"
                "func g() []func() struct{} {\n  return nil\n}\n"
                "func h() func() struct{} {\n  return nil\n}\n"
                "func k() *struct{ a int } {\n  return nil\n}\n"
                "func c() <-chan struct{} {\n  return nil\n}\n"
                "func send(ch chan<- func() struct{}) {\n"
                "  ch <- func() struct{}{\n    return struct{}{}\n  }\n}\n"
                "var fns = []func(){func() {\n  return\n}}\n",
                rel_path="m.go",
            ).fast_skip_allowed)
        # Direct `_is_go_block_after_rbrace` branch coverage.
        for code, expected in (
            ("func f() { { a := 1 } }", True),
            ("func f() struct{ a int }", True),
            ("func (r R) m() interface{ Do() }", True),
            ("var f = func() struct{ a int }", True),
            ("ch <- func() struct{}", True),
            ("func f() []func() struct{}", True),
            ("func f() func() struct{}", True),
            ("var fns = []func() struct{}", False),
            ("var chs = []chan<- func() struct{}", False),
            ("var x = foo(struct{ a int }", False),
            ("if x == struct{ a int }", False),
            ("switch v { case struct{ a int }", False),
            ("func f() { struct{ a int }", False),
            ("var t = struct{ a int }", False),
        ):
            toks = cls.scan_clike_tokens(code, clp.GO_PROFILE).tokens
            self.assertEqual(
                clr._is_go_block_after_rbrace(toks),
                expected,
                code,
            )
        # Unbalanced trailing `}` without matching `{` defaults to block.
        self.assertTrue(
            clr._is_go_block_after_rbrace(
                [clt.LexToken("punct", "}", 1, 1)]))

        # #11: Kotlin ASI before `(`, `[`, and non-continuation identifiers.
        for pre, post in (
            ("val x = a(b).run()\n", "val x = a\n(b).run()\n"),
            ("val x = a[0]\n", "val x = a\n[0]\n"),
            ("val x = a to (b)\n", "val x = a\nto(b)\n"),
        ):
            self.assertEqual(
                self.norm.compare_blobs(pre, post,
                                        rel_path="A.kt").fallback_reason,
                NormalizationFallbackReason.ASI_BOUNDARY_CHANGED,
            )
        self.assertTrue(
            self.norm.compare_blobs(
                "fun <T> f() where T : Any {\n"
                "  if (ok) bar() else baz()\n"
                "  try { x() } catch (e: Exception) { y() } finally { z() }\n"
                "  do { x() } while (ok)\n"
                "}\n",
                "fun <T> f()\nwhere T : Any {\n"
                "  if (ok)\n    bar()\n  else\n    baz()\n"
                "  try { x() }\n  catch (e: Exception) { y() }\n  finally { z() }\n"
                "  do { x() }\n  while (ok)\n"
                "}\n",
                rel_path="A.kt",
            ).fast_skip_allowed)

        # #13: Java `\\uXXXX` anywhere in raw input fails closed.
        self.assertEqual(
            self.norm.compare_blobs(
                'class C { void f() { String a = "\\u0022 + "/*"; runSafe(); '
                'String b = "*/" + \\u0022"; } }\n',
                'class C { void f() { String a = "\\u0022 + "/*"; runEvil(); '
                'String b = "*/" + \\u0022"; } }\n',
                rel_path="C.java",
            ).fallback_reason,
            NormalizationFallbackReason.ENCODING_OR_NUL_ERROR,
        )

        # #14: C/C++ `??/` trigraph inside `//` line comment fails closed.
        self.assertEqual(
            self.norm.compare_blobs(
                "int f() {\n  // note ??/\n  return 1;\n  return 0;\n}\n",
                "int f() {\n  // note\n  return 1;\n  return 0;\n}\n",
                rel_path="a.c",
            ).fallback_reason,
            NormalizationFallbackReason.OPAQUE_CONSTRUCT_DELTA,
        )

        # #15 & #16: Cause-specific detail/remediation and exact `end_ln`.
        r_kt_cmt = self.norm.compare_blobs(
            'val s = """\n${/* unclosed"""',
            "val s = 1\n",
            rel_path="A.kt",
        )
        self.assertEqual(r_kt_cmt.fallback_reason,
                         NormalizationFallbackReason.UNCLOSED_COMMENT)
        assert r_kt_cmt.fallback_record is not None
        self.assertEqual(r_kt_cmt.fallback_record.origin_line, 2)
        self.assertIn("block comment", r_kt_cmt.fallback_record.detail)

        r_kt_depth = self.norm.compare_blobs(
            '"""' + '${"""' * 35,
            "val s = 1\n",
            rel_path="A.kt",
        )
        self.assertEqual(r_kt_depth.fallback_reason,
                         NormalizationFallbackReason.NESTING_VIOLATION)
        assert r_kt_depth.fallback_record is not None
        self.assertIn("32", r_kt_depth.fallback_record.detail)

        r_ts_u = self.norm.compare_blobs(
            "const s = `\n${1\u2028}`;\n",
            "const s = 1;\n",
            rel_path="a.ts",
        )
        self.assertEqual(r_ts_u.fallback_reason,
                         NormalizationFallbackReason.ENCODING_OR_NUL_ERROR)
        assert r_ts_u.fallback_record is not None
        self.assertEqual(r_ts_u.fallback_record.origin_line, 2)
        self.assertIn("U+2028/U+2029", r_ts_u.fallback_record.detail)

        r_ts_depth = self.norm.compare_blobs(
            "`" + "${`" * 35,
            "const s = 1;\n",
            rel_path="a.ts",
        )
        assert r_ts_depth.fallback_record is not None
        self.assertIn("32", r_ts_depth.fallback_record.detail)

        r_pp_cmt = self.norm.compare_blobs(
            "#define X \\\n  /* unclosed",
            "int x = 1;\n",
            rel_path="a.cpp",
        )
        self.assertEqual(r_pp_cmt.fallback_reason,
                         NormalizationFallbackReason.UNCLOSED_COMMENT)
        assert r_pp_cmt.fallback_record is not None
        self.assertEqual(r_pp_cmt.fallback_record.origin_line, 2)
        self.assertIn("block comment", r_pp_cmt.fallback_record.detail)

        r_pp_str = self.norm.compare_blobs(
            '#define X \\\n  "unclosed\n',
            "int x = 1;\n",
            rel_path="a.cpp",
        )
        self.assertEqual(r_pp_str.fallback_reason,
                         NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING)
        assert r_pp_str.fallback_record is not None
        self.assertEqual(r_pp_str.fallback_record.origin_line, 2)
        self.assertIn("string", r_pp_str.fallback_record.detail)


if __name__ == "__main__":
    unittest.main()
