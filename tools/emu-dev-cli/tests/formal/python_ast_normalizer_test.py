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
"""Complete unit tests for `python_ast_normalizer` and shared normalizer DTOs."""

from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor
import dataclasses
import math
from pathlib import Path
import sys
from types import MappingProxyType
import unittest
from unittest import mock

from core.architecture_validators import validate_pure_zero_io_module
from core.errors import FormalGateError
from lib.formal import normalizer_freeze as nf
from lib.formal import normalizer_types as nt
from lib.formal import normalizer_validation as nv
from lib.formal import python_ast_imports as pi
from lib.formal import python_ast_normalizer as pan
from lib.formal import python_ast_signature as ps

_SRC_ROOT = Path(__file__).absolute().parents[2] / "src" / "lib" / "formal"


class NormalizerTypesAndValidationTest(unittest.TestCase):
    """Covers `normalizer_types` and `normalizer_validation` exhaustively."""

    def test_pure_zero_io_and_all_exports(self) -> None:
        for mod, name in (
            (nf, "normalizer_freeze.py"),
            (nt, "normalizer_types.py"),
            (nv, "normalizer_validation.py"),
            (ps, "python_ast_signature.py"),
            (pi, "python_ast_imports.py"),
            (pan, "python_ast_normalizer.py"),
        ):
            self.assertTrue(mod.__PURE_ZERO_IO__, name)
            src = (_SRC_ROOT / name).read_text(encoding="utf-8")
            self.assertEqual(
                validate_pure_zero_io_module(src, f"src/lib/formal/{name}"),
                [],
                name,
            )
            for sym in mod.__all__:
                self.assertTrue(hasattr(mod, sym), f"{name}.{sym}")

    def test_fallback_reason_str_and_require_int(self) -> None:
        self.assertEqual(str(nt.NormalizationFallbackReason.SYNTAX_ERROR),
                         "syntax_error")
        self.assertEqual(nt.require_non_bool_int(5, label="x", minimum=1), 5)
        with self.assertRaises(TypeError):
            nt.require_non_bool_int(True, label="x")
        with self.assertRaises(TypeError):
            nt.require_non_bool_int("5", label="x")
        with self.assertRaises(ValueError):
            nt.require_non_bool_int(0, label="x", minimum=1)

    def test_validate_max_bytes_and_freeze_mapping(self) -> None:
        self.assertEqual(nv.validate_max_bytes(1024), 1024)
        for bad in (True, "10", 1.5, 0, -5):
            with self.assertRaises(FormalGateError) as ctx:
                nv.validate_max_bytes(bad)  # type: ignore[arg-type]
            self.assertEqual(ctx.exception.error_code, "INVALID_MAX_BYTES")
            self.assertIsNotNone(ctx.exception.remediation)
        raw = {"k": "v"}
        frozen = nt.freeze_str_mapping(raw)
        raw["k"] = "mutated"
        self.assertEqual(frozen["k"], "v")
        self.assertIsInstance(frozen, MappingProxyType)
        with self.assertRaises(TypeError):
            nt.freeze_str_mapping(["not-a-map"])  # type: ignore[arg-type]

    def test_split_blob_lines_and_monotonic_line_pairs(self) -> None:
        self.assertEqual(nv.split_blob_lines(""), ())
        self.assertEqual(nv.split_blob_lines("a\r\nb\nc\n"), ("a", "b", "c"))
        # Unicode line separator U+2028 must NOT split line numbering.
        self.assertEqual(nv.split_blob_lines("a\u2028b"), ("a\u2028b",))
        self.assertEqual(
            nv.normalize_monotonic_line_pairs(
                [(0, 1), (1, 1), (1, 1), (3, 2), (2, 3), (3, 1), (4, 5),
                 (99, 1)],
                origin_line_count=4,
                candidate_line_count=5,
            ),
            ((1, 1), (3, 2), (4, 5)),
        )
        self.assertEqual(
            nv.normalize_monotonic_line_pairs([(1, 1)],
                                              origin_line_count=0,
                                              candidate_line_count=2),
            (),
        )

    def test_aligned_line_pair_and_fallback_record(self) -> None:
        pair = nt.AlignedLinePair(2, 5)
        self.assertEqual(pair.as_tuple(), (2, 5))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            pair.origin_line = 3  # type: ignore[misc]
        with self.assertRaises(ValueError):
            nt.AlignedLinePair(0, 1)

        ctx_in = {"file": "a.py"}
        rec = nt.NormalizationFallbackRecord(
            reason=nt.NormalizationFallbackReason.SYNTAX_ERROR,
            detail="bad syntax",
            remediation="fix syntax",
            origin_line=3,
            candidate_line=4,
            context=ctx_in,
        )
        ctx_in["file"] = "mutated"
        self.assertEqual(rec.context["file"], "a.py")
        d = rec.to_dict()
        self.assertEqual(d["reason"], "syntax_error")
        self.assertEqual(d["origin_line"], 3)
        self.assertEqual(d["candidate_line"], 4)
        self.assertEqual(d["context"], {"file": "a.py"})
        plain = nt.NormalizationFallbackRecord(
            reason=nt.NormalizationFallbackReason.INPUT_TOO_LARGE,
            detail="too large",
            remediation="run full review",
        ).to_dict()
        self.assertNotIn("origin_line", plain)
        self.assertNotIn("context", plain)

        with self.assertRaises(TypeError):
            nt.NormalizationFallbackRecord("syntax_error", "d",
                                           "r")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            nt.NormalizationFallbackRecord(
                nt.NormalizationFallbackReason.SYNTAX_ERROR, "  ", "r")
        with self.assertRaises(ValueError):
            nt.NormalizationFallbackRecord(
                nt.NormalizationFallbackReason.SYNTAX_ERROR, "d", " ")

    def test_import_binding_and_delta_summary(self) -> None:
        b = nt.ImportBinding("pkg.sub",
                             "Sym",
                             "alias",
                             relative_level=1,
                             line=2)
        self.assertEqual(b.binding_triple(), ("pkg.sub", "Sym", "alias"))
        self.assertEqual(
            b.semantic_key(),
            (1, "pkg.sub", "Sym", "alias", False, False, False, False),
        )
        mods = {"a", "b"}
        post = {"a"}
        summary = nt.ImportDeltaSummary(
            pre_modules=mods,  # type: ignore[arg-type]
            post_modules=post,  # type: ignore[arg-type]
            removed_bindings=[("b", "", "b")],  # type: ignore[arg-type]
            added_side_effect_imports={"s"},
            removed_side_effect_imports=set(),
        )
        mods.add("mutated")
        self.assertTrue(summary.is_non_expanding)
        self.assertEqual(summary.removed_modules, frozenset({"b"}))
        self.assertEqual(summary.pre_modules, frozenset({"a", "b"}))
        payload = summary.to_dict()
        self.assertTrue(payload["is_non_expanding"])
        self.assertEqual(payload["removed_modules"], ["b"])
        # Reject bare str/non-str iterables and contradictory module deltas.
        with self.assertRaises(TypeError):
            nt.ImportDeltaSummary(pre_modules="abc")  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            nt.ImportDeltaSummary(pre_modules=[1])  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            nt.ImportDeltaSummary(
                added_bindings="abc")  # type: ignore[arg-type]
        with self.assertRaisesRegex(TypeError, "added_bindings\\[0\\]"):
            nt.ImportDeltaSummary(
                added_bindings=["abc"])  # type: ignore[list-item]
        with self.assertRaisesRegex(ValueError, "added_bindings\\[0\\]"):
            nt.ImportDeltaSummary(
                added_bindings=[("a", "b")])  # type: ignore[list-item]
        with self.assertRaisesRegex(TypeError, "removed_bindings\\[0\\]"):
            nt.ImportDeltaSummary(
                removed_bindings=[(1, "b", "c")])  # type: ignore[list-item]
        list_triple = nt.ImportDeltaSummary(
            added_bindings=[["pkg", "Sym", "alias"]],  # type: ignore[list-item]
        )
        self.assertEqual(list_triple.added_bindings, (("pkg", "Sym", "alias"),))
        with self.assertRaises(FormalGateError):
            nt.ImportDeltaSummary(
                pre_modules={"a"},
                post_modules={"a"},
                added_modules={"z"},
            )
        with self.assertRaises(FormalGateError):
            nt.ImportDeltaSummary(
                pre_modules={"a"},
                post_modules={"a"},
                removed_modules={"z"},
            )
        self.assertEqual(nf.freeze_str_tuple(["x", "y"], label="t"), ("x", "y"))
        self.assertEqual(nv.extract_path_extension(123),
                         "")  # type: ignore[arg-type]
        self.assertEqual(nv.extract_path_extension("file."), "")

    def test_normalized_token_result_invariants_and_serialization(self) -> None:
        ok = nt.NormalizedTokenResult(
            language="python",
            fast_skip_allowed=True,
            aligned_token_line_pairs=[nt.AlignedLinePair(1, 2),
                                      (2, 4)],  # type: ignore[arg-type]
            import_delta_summary=nt.ImportDeltaSummary(pre_modules={"m"},
                                                       post_modules={"m"}),
            pre_token_count=10,
            post_token_count=10,
            diagnostics={"note": "ok"},
        )
        self.assertEqual(ok.aligned_token_line_pairs, ((1, 2), (2, 4)))
        self.assertEqual(len(ok.aligned_pairs), 2)
        as_dict = ok.to_dict()
        self.assertIsNone(as_dict["fallback_reason"])
        self.assertEqual(as_dict["aligned_token_line_pairs"], [[1, 2], [2, 4]])
        fb = nv.make_fallback_result(
            language="python",
            reason=nt.NormalizationFallbackReason.SYNTAX_ERROR,
            detail="bad",
            remediation="fix",
        ).to_dict()
        self.assertEqual(fb["fallback_reason"], "syntax_error")
        self.assertEqual(fb["fallback_record"]["detail"], "bad")
        with self.assertRaises(TypeError):
            ok.diagnostics["k"] = "v"  # type: ignore[index]

        with self.assertRaises(ValueError):
            nt.NormalizedTokenResult(language="  ", fast_skip_allowed=True)
        with self.assertRaises(TypeError):
            nt.NormalizedTokenResult(
                language="python",
                fast_skip_allowed="yes")  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            nt.NormalizedTokenResult(
                language="python",
                fast_skip_allowed=False,
                fallback_reason="syntax_error",  # type: ignore[arg-type]
            )
        with self.assertRaises(FormalGateError):
            nt.NormalizedTokenResult(
                language="python",
                fast_skip_allowed=True,
                fallback_reason=nt.NormalizationFallbackReason.SYNTAX_ERROR,
            )
        with self.assertRaises(FormalGateError):
            nt.NormalizedTokenResult(
                language="python",
                fast_skip_allowed=True,
                fallback_record=nt.NormalizationFallbackRecord(
                    nt.NormalizationFallbackReason.SYNTAX_ERROR, "d", "r"),
            )
        with self.assertRaises(TypeError):
            nt.NormalizedTokenResult(
                language="python",
                fast_skip_allowed=False,
                fallback_reason=nt.NormalizationFallbackReason.SYNTAX_ERROR,
                fallback_record="bad",  # type: ignore[arg-type]
            )
        with self.assertRaises(TypeError):
            nt.NormalizedTokenResult(
                language="python",
                fast_skip_allowed=True,
                import_delta_summary="bad",  # type: ignore[arg-type]
            )
        with self.assertRaises(FormalGateError):
            nt.NormalizedTokenResult(language="python", fast_skip_allowed=False)
        with self.assertRaises(FormalGateError):
            nt.NormalizedTokenResult(
                language="python",
                fast_skip_allowed=False,
                fallback_reason=nt.NormalizationFallbackReason.SYNTAX_ERROR,
                fallback_record=nt.NormalizationFallbackRecord(
                    nt.NormalizationFallbackReason.INPUT_TOO_LARGE, "d", "r"),
            )
        with self.assertRaises(TypeError):
            nt.NormalizedTokenResult(
                language="python",
                fast_skip_allowed=True,
                aligned_token_line_pairs="bad",  # type: ignore[arg-type]
            )
        with self.assertRaises(FormalGateError):
            nt.NormalizedTokenResult(
                language="python",
                fast_skip_allowed=True,
                aligned_token_line_pairs=[(1, 2, 3)],  # type: ignore[list-item]
            )
        with self.assertRaises(FormalGateError):
            nt.NormalizedTokenResult(
                language="python",
                fast_skip_allowed=True,
                aligned_token_line_pairs=((3, 3), (2, 4)),
            )

    def test_validate_blob_text_failures(self) -> None:
        _, err = nv.validate_blob_text(b"bytes",
                                       label="pre_text",
                                       language="python",
                                       max_bytes=100,
                                       rel_path="a.py")
        self.assertIsNotNone(err)
        self.assertEqual(err.fallback_reason,
                         nt.NormalizationFallbackReason.INVALID_INPUT)
        _, err = nv.validate_blob_text("x = 1\x00",
                                       label="pre_text",
                                       language="python",
                                       max_bytes=100,
                                       rel_path="a.py")
        self.assertEqual(err.fallback_reason,
                         nt.NormalizationFallbackReason.ENCODING_OR_NUL_ERROR)
        _, err = nv.validate_blob_text("bad\ud800",
                                       label="pre_text",
                                       language="python",
                                       max_bytes=100,
                                       rel_path="a.py")
        self.assertEqual(err.fallback_reason,
                         nt.NormalizationFallbackReason.ENCODING_OR_NUL_ERROR)
        _, err = nv.validate_blob_text("a" * 20,
                                       label="pre_text",
                                       language="python",
                                       max_bytes=10,
                                       rel_path="a.py")
        self.assertEqual(err.fallback_reason,
                         nt.NormalizationFallbackReason.INPUT_TOO_LARGE)
        _, err = nv.validate_blob_text("a = 1\rb = 2",
                                       label="pre_text",
                                       language="python",
                                       max_bytes=100,
                                       rel_path="a.py")
        self.assertEqual(err.fallback_reason,
                         nt.NormalizationFallbackReason.ENCODING_OR_NUL_ERROR)


class PythonAstNormalizerTest(unittest.TestCase):
    """Covers AST comparison, imports, docstrings, wraps, and error paths."""

    def setUp(self) -> None:
        self.norm = pan.PythonAstNormalizer()

    def test_protocol_conformance(self) -> None:
        self.assertIsInstance(self.norm, pan.LanguageNormalizerProtocol)

    def test_comments_blank_lines_docstrings_and_yapf_wrap(self) -> None:
        pre = ('"""Old module doc."""\n'
               "import sys\n"
               "\n"
               "def compute(alpha, beta, label='测试_🚀_é'):\n"
               '    """Old fn doc."""\n'
               "    total = alpha + beta\n"
               "    return (total, label)\n")
        post = ('"""Updated multi-line\n'
                'module docstring with 🚀."""\n'
                "# Leading comment\n"
                "\n"
                "import sys  # inline comment\n"
                "\n"
                "def compute(\n"
                "    alpha,\n"
                "    beta,\n"
                "    label='测试_🚀_é',\n"
                "):\n"
                '    """Updated docstring."""\n'
                "    # explain math\n"
                "    total = (\n"
                "        alpha\n"
                "        + beta\n"
                "    )\n"
                "    return (total, label)\n")
        res = self.norm.compare_blobs(pre, post, rel_path="src/demo.py")
        self.assertTrue(res.fast_skip_allowed, res.fallback_record)
        self.assertIsNone(res.fallback_reason)
        self.assertGreater(len(res.aligned_token_line_pairs), 3)
        # Verify strict line-bounds & monotonicity matching anchors.py contract.
        pre_n = len(nv.split_blob_lines(pre))
        post_n = len(nv.split_blob_lines(post))
        prev = (0, 0)
        for o_ln, c_ln in res.aligned_token_line_pairs:
            self.assertGreaterEqual(o_ln, 1)
            self.assertLessEqual(o_ln, pre_n)
            self.assertGreaterEqual(c_ln, 1)
            self.assertLessEqual(c_ln, post_n)
            self.assertGreaterEqual(o_ln, prev[0])
            self.assertGreaterEqual(c_ln, prev[1])
            prev = (o_ln, c_ln)

    def test_docstring_addition_removal_and_non_docstring_string_expr(
            self) -> None:
        pre = "class Foo:\n    async def run(self):\n        return 1\n"
        post = ('class Foo:\n    """Class doc."""\n'
                '    async def run(self):\n        """Method doc."""\n'
                "        return 1\n")
        self.assertTrue(self.norm.compare_blobs(pre, post).fast_skip_allowed)
        # Docstring-only body change allowed.
        self.assertTrue(
            self.norm.compare_blobs(
                'def f():\n    """a"""\n',
                'def f():\n    """b"""\n',
            ).fast_skip_allowed)
        # Trailing (second) bare string expression is NOT a docstring.
        r = self.norm.compare_blobs(
            "def f():\n    x = 1\n    'keep'\n",
            "def f():\n    x = 1\n    'changed'\n",
        )
        self.assertFalse(r.fast_skip_allowed)
        self.assertEqual(
            r.fallback_reason,
            nt.NormalizationFallbackReason.AST_STRUCTURE_CHANGED,
        )

    def test_implicit_string_concat_and_crlf_and_empty_files(self) -> None:
        self.assertTrue(
            self.norm.compare_blobs(
                "msg = 'hello world'\r\n",
                "msg = (\n    'hello '\n    'world'\n)\n",
            ).fast_skip_allowed)
        # Wrapped `IfExp` produces strictly monotonic `(origin, candidate)` pairs.
        wrapped = self.norm.compare_blobs(
            "x = a if cond else b\n",
            "x = (\n    a\n    if cond\n    else b\n)\n",
        )
        self.assertTrue(wrapped.fast_skip_allowed)
        self.assertTrue(wrapped.aligned_token_line_pairs)
        empty = self.norm.compare_blobs("# a\n", "\n# b\n")
        self.assertTrue(empty.fast_skip_allowed)
        self.assertEqual(empty.aligned_token_line_pairs, ())

    def test_constant_type_distinction_prevents_bool_int_float_aliasing(
            self) -> None:
        for a, b in (
            ("x = True\n", "x = 1\n"),
            ("x = False\n", "x = 0\n"),
            ("x = 0\n", "x = 0.0\n"),
            ("x = 'a'\n", "x = b'a'\n"),
            ("x = ...\n", "x = None\n"),
            ("x = 1j\n", "x = 1\n"),
        ):
            r = self.norm.compare_blobs(a, b)
            self.assertFalse(r.fast_skip_allowed, f"{a!r} vs {b!r}")
        # Negative zero, nan, complex, fallback repr branch of canonical_constant.
        self.assertNotEqual(ps.canonical_constant(-0.0),
                            ps.canonical_constant(0.0))
        self.assertEqual(ps.canonical_constant(float("nan")), ("float", "nan"))
        self.assertEqual(ps.canonical_constant(1.5 + 2.0j)[0], "complex")
        self.assertEqual(ps.canonical_constant(object())[0], "object")
        self.assertEqual(ps.canonical_constant(math.pi), ("float", math.pi))

    def test_imports_reorder_unused_drop_and_relative_imports(self) -> None:
        pre = ("from __future__ import annotations\n"
               "import json\n"
               "import math\n"
               "import re\n"
               "from . import helper\n"
               "from pkg.mod import Alpha, Unused\n"
               "def f() -> 'Alpha':\n"
               "    return math.sqrt(helper())\n")
        post = ("from __future__ import annotations\n"
                "from pkg.mod import Alpha\n"
                "from . import helper\n"
                "import math\n"
                "def f() -> 'Alpha':\n"
                "    return math.sqrt(helper())\n")
        res = self.norm.compare_blobs(pre, post, rel_path="mod.py")
        self.assertTrue(res.fast_skip_allowed, res.fallback_record)
        assert res.import_delta_summary is not None
        self.assertTrue(res.import_delta_summary.is_non_expanding)
        self.assertEqual(
            res.import_delta_summary.removed_modules,
            frozenset({"json", "re"}),
        )
        # Reordered same-root dotted imports are allowed.
        self.assertTrue(
            self.norm.compare_blobs(
                "import xml.dom\nimport xml.etree\n",
                "import xml.etree\nimport xml.dom\n",
            ).fast_skip_allowed)
        # Trailing import block anchors when post also has imports after stmt.
        self.assertTrue(
            self.norm.compare_blobs(
                "x = 1\nimport os\n",
                "x = 1\n# c\nimport os\n",
            ).fast_skip_allowed)

    def test_import_failures_expand_used_drop_shadow_wildcard_future(
            self) -> None:
        # Adding a new module -> IMPORT_EXPANSION.
        r = self.norm.compare_blobs("import math\n", "import math\nimport os\n")
        self.assertFalse(r.fast_skip_allowed)
        self.assertEqual(r.fallback_reason,
                         nt.NormalizationFallbackReason.IMPORT_EXPANSION)
        # Adding a new binding from already-imported module -> IMPORT_BINDING_CHANGED.
        r = self.norm.compare_blobs("from pkg import a\n",
                                    "from pkg import a, b\n")
        self.assertEqual(
            r.fallback_reason,
            nt.NormalizationFallbackReason.IMPORT_BINDING_CHANGED,
        )
        # Dropping a referenced import.
        r = self.norm.compare_blobs("import math\nx = math.pi\n",
                                    "x = math.pi\n")
        self.assertEqual(
            r.fallback_reason,
            nt.NormalizationFallbackReason.IMPORT_BINDING_CHANGED,
        )
        # Dropping an import referenced inside quoted annotation or __all__.
        r = self.norm.compare_blobs("from pkg import T\nx: 'T' = 1\n",
                                    "x: 'T' = 1\n")
        self.assertEqual(
            r.fallback_reason,
            nt.NormalizationFallbackReason.IMPORT_BINDING_CHANGED,
        )
        r = self.norm.compare_blobs(
            "from pkg import T\ndef f(x: 'T') -> None:\n    return None\n",
            "def f(x: 'T') -> None:\n    return None\n",
        )
        self.assertEqual(
            r.fallback_reason,
            nt.NormalizationFallbackReason.IMPORT_BINDING_CHANGED,
        )
        r = self.norm.compare_blobs("from pkg import T\n__all__ = ['T']\n",
                                    "__all__ = ['T']\n")
        self.assertEqual(
            r.fallback_reason,
            nt.NormalizationFallbackReason.IMPORT_BINDING_CHANGED,
        )
        # Dynamic __all__ rejects dropping any import.
        r = self.norm.compare_blobs(
            "import unused\n__all__: list = build()\n",
            "__all__: list = build()\n",
        )
        self.assertEqual(
            r.fallback_reason,
            nt.NormalizationFallbackReason.IMPORT_BINDING_CHANGED,
        )
        r = self.norm.compare_blobs(
            "import unused\n__all__ = ['a', dyn]\n",
            "__all__ = ['a', dyn]\n",
        )
        self.assertEqual(
            r.fallback_reason,
            nt.NormalizationFallbackReason.IMPORT_BINDING_CHANGED,
        )
        # Dropping wildcard import.
        r = self.norm.compare_blobs("from pkg import *\n", "")
        self.assertEqual(
            r.fallback_reason,
            nt.NormalizationFallbackReason.IMPORT_BINDING_CHANGED,
        )
        # Matching wildcard import in both blobs skips cleanly in conflict scan.
        self.assertTrue(
            self.norm.compare_blobs(
                "from pkg import *\nx = 1\n",
                "from pkg import *  # keep\nx = 1\n",
            ).fast_skip_allowed)
        # Reordering shadowing alias imports changes winner.
        r = self.norm.compare_blobs(
            "from a import f as x\nfrom b import g as x\n",
            "from b import g as x\nfrom a import f as x\n",
        )
        self.assertEqual(
            r.fallback_reason,
            nt.NormalizationFallbackReason.IMPORT_BINDING_CHANGED,
        )
        # Moving import across top-level statement changes side-effect order.
        r = self.norm.compare_blobs(
            "import a\nrun()\nimport b\n",
            "import a\nimport b\nrun()\n",
        )
        self.assertEqual(
            r.fallback_reason,
            nt.NormalizationFallbackReason.IMPORT_BINDING_CHANGED,
        )
        # __future__ import change.
        r = self.norm.compare_blobs(
            "from __future__ import annotations\nx = 1\n",
            "x = 1\n",
        )
        self.assertEqual(
            r.fallback_reason,
            nt.NormalizationFallbackReason.IMPORT_BINDING_CHANGED,
        )
        # __future__ with alias exercises alias path in partition.
        r = self.norm.compare_blobs(
            "from __future__ import annotations as ann\nx = 1\n",
            "from __future__ import annotations as ann\nx = 1\n",
        )
        self.assertTrue(r.fast_skip_allowed)
        # Nested function import added -> IMPORT_EXPANSION.
        r = self.norm.compare_blobs(
            "def f():\n    return 1\n",
            "def f():\n    import secret\n    return 1\n",
        )
        self.assertEqual(r.fallback_reason,
                         nt.NormalizationFallbackReason.IMPORT_EXPANSION)
        # Structured ImportSlotsOutcome API + strict zip slot mismatch guard.
        outcome = pi.check_import_slots([[]], [[]], frozenset(), False,
                                        frozenset({"a"}), frozenset({"a", "b"}))
        self.assertEqual(outcome.fallback_reason,
                         nt.NormalizationFallbackReason.IMPORT_EXPANSION)
        self.assertFalse(outcome.summary.is_invariant)
        outcome2 = pi.check_import_slots(
            [ast.parse("import x\nimport y\n").body],  # type: ignore[list-item]
            [[]],
            frozenset({"x", "y"}),
            False,
            frozenset({"x", "y"}),
            frozenset(),
        )
        self.assertEqual(outcome2.fallback_reason,
                         nt.NormalizationFallbackReason.IMPORT_BINDING_CHANGED)
        with self.assertRaises(ValueError):
            pi.check_import_slots([[]], [[], []], frozenset(), False,
                                  frozenset(), frozenset())

    def test_indent_dedent_block_scope_shifts_and_syntax_errors(self) -> None:
        # Dedenting `b()` out of `if flag:` keeps identical flattened stmts.
        r = self.norm.compare_blobs(
            "if flag:\n    a()\n    b()\n",
            "if flag:\n    a()\nb()\n",
        )
        self.assertFalse(r.fast_skip_allowed)
        self.assertEqual(
            r.fallback_reason,
            nt.NormalizationFallbackReason.INDENTATION_MISMATCH,
        )
        # Compound try/except/finally & match/case flattening coverage.
        pre_try = ("try:\n    a()\nexcept ValueError:\n    b()\n"
                   "else:\n    c()\nfinally:\n    d()\n")
        post_try = ("try:\n    a()\nexcept ValueError:\n    b()\n"
                    "else:\n    c()\n    d()\n")
        r_try = self.norm.compare_blobs(pre_try, post_try)
        self.assertFalse(r_try.fast_skip_allowed)
        self.assertEqual(
            r_try.fallback_reason,
            nt.NormalizationFallbackReason.INDENTATION_MISMATCH,
        )
        pre_m = "match x:\n    case 1:\n        a()\n        b()\n"
        post_m = "match x:\n    case 1:\n        a()\nb()\n"
        self.assertEqual(
            self.norm.compare_blobs(pre_m, post_m).fallback_reason,
            nt.NormalizationFallbackReason.INDENTATION_MISMATCH,
        )
        # Extra/removed trailing statement length mismatch.
        self.assertEqual(
            self.norm.compare_blobs("x = 1\ny = 2\n",
                                    "x = 1\n").fallback_reason,
            nt.NormalizationFallbackReason.AST_STRUCTURE_CHANGED,
        )
        self.assertEqual(
            self.norm.compare_blobs("x = 1\n",
                                    "x = 1\ny = 2\n").fallback_reason,
            nt.NormalizationFallbackReason.AST_STRUCTURE_CHANGED,
        )
        # SyntaxError, IndentationError, TabError, coding cookie, invalid text.
        self.assertEqual(
            self.norm.compare_blobs("def broken(:\n",
                                    "x = 1\n").fallback_reason,
            nt.NormalizationFallbackReason.SYNTAX_ERROR,
        )
        self.assertEqual(
            self.norm.compare_blobs("x = 1\n",
                                    "def broken(:\n").fallback_reason,
            nt.NormalizationFallbackReason.SYNTAX_ERROR,
        )
        self.assertEqual(
            self.norm.compare_blobs("  x = 1\n", "x = 1\n").fallback_reason,
            nt.NormalizationFallbackReason.INDENTATION_MISMATCH,
        )
        self.assertEqual(
            self.norm.compare_blobs(
                "def f():\n\tx = 1\n        y = 2\n",
                "x = 1\n",
            ).fallback_reason,
            nt.NormalizationFallbackReason.TAB_INDENTATION,
        )
        self.assertEqual(
            self.norm.compare_blobs(
                "# -*- coding: utf-8 -*-\nx = 1\n",
                "# -*- coding: latin-1 -*-\nx = 1\n",
            ).fallback_reason,
            nt.NormalizationFallbackReason.ENCODING_OR_NUL_ERROR,
        )
        self.assertEqual(
            self.norm.compare_blobs("x = 1\x00", "x = 1").fallback_reason,
            nt.NormalizationFallbackReason.ENCODING_OR_NUL_ERROR,
        )
        self.assertEqual(
            self.norm.compare_blobs("x = 1", "x = 1\x00").fallback_reason,
            nt.NormalizationFallbackReason.ENCODING_OR_NUL_ERROR,
        )

    def test_recursion_and_deep_ast_boundaries(self) -> None:
        # Exact unmocked BinOp depth equal to MAX_AST_DEPTH (256) must not crash.
        boundary = "x = 1" + " + 1" * 255 + "\n"
        r_same = self.norm.compare_blobs(boundary, boundary)
        self.assertTrue(r_same.fast_skip_allowed, r_same.fallback_record)
        r_diff = self.norm.compare_blobs(boundary, "y = 1\n")
        self.assertFalse(r_diff.fast_skip_allowed)
        self.assertEqual(
            r_diff.fallback_reason,
            nt.NormalizationFallbackReason.RECURSION_ERROR,
        )
        # Exceeding MAX_AST_DEPTH cleanly returns RECURSION_ERROR without mocks.
        too_deep = "x = 1" + " + 1" * 270 + "\n"
        r_deep = self.norm.compare_blobs(too_deep, too_deep)
        self.assertFalse(r_deep.fast_skip_allowed)
        self.assertEqual(
            r_deep.fallback_reason,
            nt.NormalizationFallbackReason.RECURSION_ERROR,
        )
        # Unmocked RecursionError path inside flatten_simple_stmt_signatures.
        with self.assertRaises(RecursionError):
            ps.flatten_simple_stmt_signatures(ast.parse("x = 1\n").body,
                                              depth=ps.MAX_AST_DEPTH + 1)
        with self.assertRaises(RecursionError):
            ps.collect_parallel_line_pairs(
                ast.parse("x = 1\n"),
                ast.parse("x = 1\n"),
                [],
                depth=ps.MAX_AST_DEPTH + 1,
            )
        # CPython parser RecursionError / ValueError error-handling paths.
        with mock.patch.object(ast, "parse",
                               side_effect=RecursionError("deep")):
            self.assertEqual(
                self.norm.compare_blobs("x = 1\n", "x = 1\n").fallback_reason,
                nt.NormalizationFallbackReason.RECURSION_ERROR,
            )
        with mock.patch.object(ast, "parse", side_effect=ValueError("nul")):
            self.assertEqual(
                self.norm.compare_blobs("x = 1\n", "x = 1\n").fallback_reason,
                nt.NormalizationFallbackReason.ENCODING_OR_NUL_ERROR,
            )

    def test_qa_regressions_imports_future_doc_cookies_and_headers(
            self) -> None:
        cases = (
            ("dotted_as_alias", "import xml.dom\nuse(xml)\n",
             "import xml.dom as xml\nuse(xml)\n",
             nt.NormalizationFallbackReason.IMPORT_BINDING_CHANGED),
            ("dotted_as_alias_reorder",
             "import xml.dom as xml\nimport xml.etree\nuse(xml)\n",
             "import xml.etree\nimport xml.dom as xml\nuse(xml)\n",
             nt.NormalizationFallbackReason.IMPORT_BINDING_CHANGED),
            ("wildcard_reorder", "from a import *\nfrom b import x\nuse(x)\n",
             "from b import x\nfrom a import *\nuse(x)\n",
             nt.NormalizationFallbackReason.IMPORT_BINDING_CHANGED),
            ("two_wildcards_reorder",
             "from a import *\nfrom b import *\nuse(x)\n",
             "from b import *\nfrom a import *\nuse(x)\n",
             nt.NormalizationFallbackReason.IMPORT_BINDING_CHANGED),
            ("misplaced_future",
             "from __future__ import annotations\nimport sys\nx = 1\n",
             "import sys\nfrom __future__ import annotations\nx = 1\n",
             nt.NormalizationFallbackReason.SYNTAX_ERROR),
            ("nested_future", "def f():\n    return 1\n",
             "def f():\n    from __future__ import annotations\n    return 1\n",
             nt.NormalizationFallbackReason.SYNTAX_ERROR),
            ("future_alias_reorder", "from __future__ import annotations as f\n"
             "from __future__ import division as f\nuse(f)\n",
             "from __future__ import division as f\n"
             "from __future__ import annotations as f\nuse(f)\n",
             nt.NormalizationFallbackReason.IMPORT_BINDING_CHANGED),
            ("all_augassign", "from m import Foo\n__all__ = []\n"
             "__all__ += ['Foo']\n", "__all__ = []\n__all__ += ['Foo']\n",
             nt.NormalizationFallbackReason.IMPORT_BINDING_CHANGED),
            ("all_append",
             "from m import Foo\n__all__ = []\n__all__.append('Foo')\n",
             "__all__ = []\n__all__.append('Foo')\n",
             nt.NormalizationFallbackReason.IMPORT_BINDING_CHANGED),
            ("all_subscript",
             "from m import Foo\n__all__ = ['x']\n__all__[0] = 'Foo'\n",
             "__all__ = ['x']\n__all__[0] = 'Foo'\n",
             nt.NormalizationFallbackReason.IMPORT_BINDING_CHANGED),
            ("all_unpack", "from m import Foo\n_, __all__ = 0, ['Foo']\n",
             "_, __all__ = 0, ['Foo']\n",
             nt.NormalizationFallbackReason.IMPORT_BINDING_CHANGED),
            ("dynamic_globals", "from m import Foo\nx = globals()\n",
             "x = globals()\n",
             nt.NormalizationFallbackReason.IMPORT_BINDING_CHANGED),
            ("unicode_forward_ref",
             "from m import αβ\ndef f() -> 'αβ':\n    pass\n",
             "def f() -> 'αβ':\n    pass\n",
             nt.NormalizationFallbackReason.IMPORT_BINDING_CHANGED),
            ("cross_slot_shadow",
             "from a import foo as x\ny = 1\nfrom b import bar as x\n",
             "from a import foo as x\ny = 1\n",
             nt.NormalizationFallbackReason.IMPORT_BINDING_CHANGED),
            ("redundant_reexport_from",
             "from ._impl import PublicAPI as PublicAPI\nx = 1\n", "x = 1\n",
             nt.NormalizationFallbackReason.IMPORT_BINDING_CHANGED),
            ("redundant_reexport_import", "import pkg as pkg\nx = 1\n",
             "x = 1\n", nt.NormalizationFallbackReason.IMPORT_BINDING_CHANGED),
            ("cookie_after_code",
             "#!/usr/bin/env python3\n# -*- coding: latin-1 -*-\nx = 'a'\n",
             "x = 'a'\n# -*- coding: latin-1 -*-\n",
             nt.NormalizationFallbackReason.ENCODING_OR_NUL_ERROR),
            ("cookie_in_docstring", "# -*- coding: latin-1 -*-\nx = 'a'\n",
             '"""\n# -*- coding: latin-1 -*-\n"""\nx = \'a\'\n',
             nt.NormalizationFallbackReason.ENCODING_OR_NUL_ERROR),
            ("dunder_doc_ref", '"""safe"""\nHELP = __doc__\n',
             '"""changed"""\nHELP = __doc__\n',
             nt.NormalizationFallbackReason.AST_STRUCTURE_CHANGED),
            ("dunder_doc_swap_future",
             '"""doc"""\nfrom __future__ import annotations\nHELP = __doc__\n',
             'from __future__ import annotations\n"""doc"""\nHELP = __doc__\n',
             nt.NormalizationFallbackReason.AST_STRUCTURE_CHANGED),
            ("dunder_doc_drop_leading_import",
             'import json\n"""s"""\nHELP = __doc__\n',
             '"""s"""\nHELP = __doc__\n',
             nt.NormalizationFallbackReason.AST_STRUCTURE_CHANGED),
            ("dunder_doc_attr",
             'def f():\n    """safe"""\n    return f.__doc__\n',
             'def f():\n    """changed"""\n    return f.__doc__\n',
             nt.NormalizationFallbackReason.AST_STRUCTURE_CHANGED),
            ("header_cond_edit", "if is_admin:\n    allow()\n",
             "if True:\n    allow()\n",
             nt.NormalizationFallbackReason.AST_STRUCTURE_CHANGED),
            ("signed_zero_e2e", "x = -0.0\n", "x = 0.0\n",
             nt.NormalizationFallbackReason.AST_STRUCTURE_CHANGED),
            ("fstring_change", 's = f"val={x}"\n', 's = f"val={y}"\n',
             nt.NormalizationFallbackReason.AST_STRUCTURE_CHANGED),
        )
        for label, pre, post, expected in cases:
            with self.subTest(case=label):
                res = self.norm.compare_blobs(pre, post)
                self.assertFalse(res.fast_skip_allowed)
                self.assertEqual(res.fallback_reason, expected)

        # Bare leading docstring before `from __future__` with `__doc__` ref.
        self.assertTrue(
            self.norm.compare_blobs(
                '"""keep"""\nfrom __future__ import annotations\nH = __doc__\n',
                '"""keep"""\nfrom __future__ import annotations\n# c\nH = __doc__\n',
            ).fast_skip_allowed)
        doc_same = self.norm.compare_blobs(
            '"""keep"""\nH = __doc__\n',
            '"""keep"""\n# comment\nH = __doc__\n',
        )
        self.assertTrue(doc_same.fast_skip_allowed, doc_same.fallback_record)
        self.assertIn((1, 1), doc_same.aligned_token_line_pairs)
        self.assertIn((2, 3), doc_same.aligned_token_line_pairs)
        # Future alias reorder detail must name distinct before/after order.
        r_fut_order = self.norm.compare_blobs(
            "from __future__ import annotations as f\n"
            "from __future__ import division as f\nuse(f)\n",
            "from __future__ import division as f\n"
            "from __future__ import annotations as f\nuse(f)\n",
        )
        assert r_fut_order.fallback_record is not None
        self.assertIn("('annotations', 'division')",
                      r_fut_order.fallback_record.detail)
        self.assertIn("('division', 'annotations')",
                      r_fut_order.fallback_record.detail)
        # Matching empty/same PEP 263 cookie & f-string comment edit.
        self.assertIsNone(ps.extract_coding_cookie(""))
        self.assertTrue(
            self.norm.compare_blobs(
                's = f"x={a}"\n',
                's = f"x={a}"  # fmt\n',
            ).fast_skip_allowed)
        # Barrel modules `__init__.py`, `.pyi`, and empty-body modules refuse drop.
        for path in ("pkg/__init__.py", "pkg/api.pyi"):
            with self.subTest(barrel=path):
                r = self.norm.compare_blobs("from .impl import PublicAPI\n",
                                            "",
                                            rel_path=path)
                self.assertEqual(
                    r.fallback_reason,
                    nt.NormalizationFallbackReason.IMPORT_BINDING_CHANGED,
                )
        # Bare relative import adds `.secret` to `import_delta_summary`.
        r_rel = self.norm.compare_blobs(
            "from . import a\ndef f():\n    return a()\n",
            "from . import a\ndef f():\n    from . import secret\n    return a()\n",
        )
        self.assertEqual(r_rel.fallback_reason,
                         nt.NormalizationFallbackReason.IMPORT_EXPANSION)
        assert r_rel.import_delta_summary is not None
        self.assertEqual(r_rel.import_delta_summary.added_modules,
                         frozenset({".secret"}))
        self.assertFalse(r_rel.import_delta_summary.is_invariant)
        # PEP 695 TypeAlias / TypeVar/ParamSpec/TypeVarTuple on Python 3.12+.
        if sys.version_info >= (3, 12):
            self.assertEqual(
                self.norm.compare_blobs(
                    "from m import Widget\ntype Box = 'Widget'\n",
                    "type Box = 'Widget'\n",
                ).fallback_reason,
                nt.NormalizationFallbackReason.IMPORT_BINDING_CHANGED,
            )
            self.assertEqual(
                self.norm.compare_blobs(
                    "from m import Bound\ndef f[T: 'Bound'](x: T) -> T:\n    return x\n",
                    "def f[T: 'Bound'](x: T) -> T:\n    return x\n",
                ).fallback_reason,
                nt.NormalizationFallbackReason.IMPORT_BINDING_CHANGED,
            )
        if sys.version_info >= (3, 13):
            self.assertEqual(
                self.norm.compare_blobs(
                    "from m import Def\ndef f[T = 'Def'](x: T) -> T:\n    return x\n",
                    "def f[T = 'Def'](x: T) -> T:\n    return x\n",
                ).fallback_reason,
                nt.NormalizationFallbackReason.IMPORT_BINDING_CHANGED,
            )
            self.assertEqual(
                self.norm.compare_blobs(
                    "from m import Def\ndef f[**P = 'Def'](x: P) -> None:\n    pass\n",
                    "def f[**P = 'Def'](x: P) -> None:\n    pass\n",
                ).fallback_reason,
                nt.NormalizationFallbackReason.IMPORT_BINDING_CHANGED,
            )
        # PEP 701 quote-reusing f-strings on Python 3.12+.
        if sys.version_info >= (3, 12):
            self.assertTrue(
                self.norm.compare_blobs(
                    's = f"hi {d["k"]}"\n',
                    's = f"hi {d["k"]}"  # pep701\n',
                ).fast_skip_allowed)
        # Thread-safe concurrent parsing with SyntaxWarning-emitting string.
        def _run_one(_: int) -> bool:
            return self.norm.compare_blobs(
                'x = "\\d"\n', 'x = "\\d"  # escape\n').fast_skip_allowed

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertTrue(all(pool.map(_run_one, range(16))))


if __name__ == "__main__":
    unittest.main()
