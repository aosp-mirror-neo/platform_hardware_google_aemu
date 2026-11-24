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
"""Hermetic unit tests for the pure zero-I/O Lean 4 syntax oracle."""

from __future__ import annotations

import ast
from dataclasses import FrozenInstanceError
import inspect
import time
from types import MappingProxyType
import unittest

from core.errors import FormalGateError
from lib.formal import lean_syntax_alpha
from lib.formal import lean_syntax_axioms
from lib.formal import lean_syntax_bundle
from lib.formal import lean_syntax_constants
from lib.formal import lean_syntax_contracts
from lib.formal import lean_syntax_decls
from lib.formal import lean_syntax_evaluator
from lib.formal import lean_syntax_expr
from lib.formal import lean_syntax_lexer
from lib.formal import lean_syntax_liveness
from lib.formal import lean_syntax_oracle as oracle
from lib.formal import lean_syntax_pinning
from lib.formal import lean_syntax_rules
from lib.formal import lean_syntax_telescope
from lib.formal import lean_syntax_types
from lib.formal import lean_syntax_witness


def _codes(verdict: oracle.LeanSyntaxVerdict) -> set[str]:
    return {v.code for v in verdict.violations}


class TestExportsAndImmutability(unittest.TestCase):
    """Verifies re-exports, `__PURE_ZERO_IO__` tags, and deep freezing."""

    def test_all_submodules_declare_pure_zero_io(self) -> None:
        mods = (
            lean_syntax_alpha,
            lean_syntax_axioms,
            lean_syntax_bundle,
            lean_syntax_constants,
            lean_syntax_contracts,
            lean_syntax_decls,
            lean_syntax_evaluator,
            lean_syntax_expr,
            lean_syntax_lexer,
            lean_syntax_liveness,
            oracle,
            lean_syntax_pinning,
            lean_syntax_rules,
            lean_syntax_telescope,
            lean_syntax_types,
            lean_syntax_witness,
        )
        banned_mods = frozenset({
            "ctypes",
            "fcntl",
            "glob",
            "http",
            "importlib",
            "io",
            "mmap",
            "os",
            "pathlib",
            "shutil",
            "socket",
            "sqlite3",
            "ssl",
            "subprocess",
            "tempfile",
            "urllib",
        })
        banned_calls = frozenset(
            {"open", "eval", "exec", "compile", "input", "__import__"})
        for mod in mods:
            self.assertTrue(getattr(mod, "__PURE_ZERO_IO__", False),
                            mod.__name__)
            tree = ast.parse(inspect.getsource(mod))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".", 1)[0]
                        self.assertNotIn(top, banned_mods, mod.__name__)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    top = node.module.split(".", 1)[0]
                    self.assertNotIn(top, banned_mods, mod.__name__)
                elif isinstance(node, ast.Call) and isinstance(
                        node.func, ast.Name):
                    self.assertNotIn(node.func.id, banned_calls, mod.__name__)

    def test_oracle_facade_declares_literal_all_without_logic(self) -> None:
        tree = ast.parse(inspect.getsource(oracle))
        fn_defs = [
            n.name
            for n in tree.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef,
                              ast.ClassDef))
        ]
        self.assertEqual(fn_defs, [])
        all_nodes = [
            n for n in tree.body if isinstance(n, ast.AnnAssign) and
            isinstance(n.target, ast.Name) and n.target.id == "__all__"
        ]
        self.assertEqual(len(all_nodes), 1)
        self.assertIsInstance(all_nodes[0].value, ast.Tuple)

    def test_public_all_exports_resolve(self) -> None:
        self.assertGreater(len(oracle.__all__), 40)
        for name in oracle.__all__:
            self.assertTrue(hasattr(oracle, name), f"Missing export {name}")

    def test_dataclasses_deep_freeze_nested_containers(self) -> None:
        src_dict = {"k": "v"}
        binder = oracle.LeanBinder("x", "Nat", "implicit", False)
        inst_b = oracle.LeanBinder("_i", "BEq Nat", "instance", False, True)
        tele = oracle.LeanTheoremTelescope(
            name="T",
            binders=[binder, inst_b],  # type: ignore[arg-type]
            body_type="Nat",
            modifiers=["defeq"],  # type: ignore[arg-type]
        )
        self.assertIsInstance(tele.binders, tuple)
        self.assertEqual(tele.arity, 2)
        self.assertEqual(tele.explicit_arity, 0)
        self.assertTrue(tele.has_implicit_prefix)
        self.assertTrue(tele.has_instance_prefix)

        viol = oracle.LeanViolation("ERR", "bad news", line=3, column=2)
        self.assertEqual(viol.format_line(), "[ERR] L3:2 bad news")
        self.assertEqual(
            oracle.LeanViolation("X", "no loc").format_line(), "[X] no loc")

        verdict = oracle.LeanSyntaxVerdict(
            ok=True,
            imports=["Init"],  # type: ignore[arg-type]
            declared_enums={"Mode"},  # type: ignore[arg-type]
            declared_prop_defs=src_dict,
            is_constant_state_reset=True,
            witness_checks={"w": True},
            metadata={"line_count": "1"},
        )
        src_dict["k"] = "mutated"
        self.assertEqual(verdict.declared_prop_defs["k"], "v")
        self.assertIsInstance(verdict.declared_prop_defs, MappingProxyType)
        self.assertIsInstance(verdict.theorem_telescopes, MappingProxyType)
        self.assertIsInstance(verdict.witness_checks, MappingProxyType)
        self.assertIsInstance(verdict.axiom_checks, MappingProxyType)
        self.assertIsInstance(verdict.metadata, MappingProxyType)
        self.assertIsInstance(verdict.imports, tuple)
        self.assertIsInstance(verdict.declared_enums, frozenset)
        self.assertTrue(verdict.requires_stage2_scope_audit)
        with self.assertRaises(FrozenInstanceError):
            verdict.ok = False  # type: ignore[misc]
        with self.assertRaises(TypeError):
            verdict.metadata["x"] = "y"  # type: ignore[index]

    def test_raise_for_errors_behavior(self) -> None:
        oracle.LeanSyntaxVerdict(ok=True).raise_for_errors()
        single = oracle.LeanSyntaxVerdict(
            ok=False,
            violations=(oracle.LeanViolation("A",
                                             "single issue",
                                             remediation="fix A."),),
        )
        self.assertEqual(single.error_messages(), ("[A] single issue",))
        with self.assertRaises(FormalGateError) as ctx:
            single.raise_for_errors()
        self.assertIn("single issue", str(ctx.exception))
        self.assertEqual(ctx.exception.remediation, "fix A.")

        multi = oracle.LeanSyntaxVerdict(
            ok=False,
            violations=(
                oracle.LeanViolation("A", "first"),
                oracle.LeanViolation("B", "second"),
            ),
        )
        with self.assertRaises(FormalGateError) as ctx2:
            multi.raise_for_errors()
        self.assertIn("2 violation(s)", str(ctx2.exception))
        self.assertEqual(ctx2.exception.details["violation_codes"], ["A", "B"])


class TestLexerAndGuillemets(unittest.TestCase):
    """Covers comments, raw/interp/plain strings, char literals, guillemets."""

    def test_comments_strings_raw_strings_and_newlines(self) -> None:
        src = ("def ok1 : Nat := 1 -- axiom sorry /- \"unclosed\r\n"
               "/- outer /- inner sorry axiom -/ still comment -/\n"
               "/-- doc comment with native_decide -/\n"
               "/-! module doc with variable -/\n"
               'def s1 : String := "axiom \\"sorry\\" \\\\"\n'
               'def s2 : String := "line1\naxiom\nline3"\n'
               'def r0 : String := r"axiom sorry"\n'
               'def r1 : String := r#"axiom "sorry" -- fake\nvariable"#\n'
               'def r2 : String := r##"end"# axiom sorry"##\n'
               "def c1 : Char := 'a'\n"
               "def c2 : Char := '\\''\n"
               "def c3 : Char := '\\\\'\n"
               "def c4 : Char := '\\n'\n"
               "def c5 : Char := '\\x41'\n"
               "def c6 : Char := '\\u03b1'\n"
               "def x' : Nat := 1\n"
               "def x'' : Nat := x'\n"
               "def foo_r : String := \"ok\"\n")
        lex = oracle.lex_lean_source(src)
        self.assertEqual(lex.errors, ())
        self.assertEqual(lex.raw_string_count, 3)
        self.assertNotIn("sorry", lex.stripped_source)
        self.assertNotIn("axiom", lex.stripped_source)
        self.assertNotIn("native_decide", lex.stripped_source)
        self.assertIn("def x' : Nat := 1", lex.stripped_source)
        self.assertIn("def x'' : Nat := x'", lex.stripped_source)
        self.assertEqual(lex.line_count, 22)

    def test_interpolation_holes_remain_unblanked(self) -> None:
        src = ('def a : String := s!"ok \\{axiom} \\" \\\\ {(sorry : Nat)}"\n'
               'def b : String := m!"{ -- sorry\n 42 }"\n'
               'def c : String := f!"{s!"{(admit : Nat)}"}"\n'
               'def d : String := s!"rec={({ val := 1 })}"\n')
        lex = oracle.lex_lean_source(src)
        self.assertEqual(lex.errors, ())
        self.assertEqual(len(lex.interpolation_hole_spans), 5)
        self.assertNotIn("axiom", lex.stripped_source)
        self.assertIn("sorry", lex.stripped_source)
        self.assertIn("admit", lex.stripped_source)
        hits, errs = oracle.scan_banned_patterns(lex.stripped_source)
        self.assertEqual(sorted(hits), ["admit", "sorry"])
        self.assertEqual(len(errs), 2)

    def test_lexer_fails_closed_on_unterminated_constructs(self) -> None:
        cases = (
            ("def a := /- unclosed", "UNTERMINATED_BLOCK_COMMENT"),
            ("def a := /- a /- b -/", "UNTERMINATED_BLOCK_COMMENT"),
            ("def a := /-/", "UNTERMINATED_BLOCK_COMMENT"),
            ("def a := -/", "UNMATCHED_BLOCK_COMMENT_CLOSE"),
            ('def a := "unclosed', "UNTERMINATED_STRING"),
            ('def a := "esc\\', "UNTERMINATED_STRING"),
            ('def a := r#"unclosed"', "UNTERMINATED_RAW_STRING"),
            ('def a := s!"unclosed', "UNTERMINATED_STRING"),
            ('def a := s!"esc\\', "UNTERMINATED_STRING"),
            ('def a := s!"{1 + 2', "UNTERMINATED_INTERP_HOLE"),
            ("def a := ''", "UNTERMINATED_CHAR_LITERAL"),
            ("def a := '", "UNTERMINATED_CHAR_LITERAL"),
            ("def a := '\\", "UNTERMINATED_CHAR_LITERAL"),
            ("def a := '\\xZ1'", "UNTERMINATED_CHAR_LITERAL"),
            ("def a := '\\u12'", "UNTERMINATED_CHAR_LITERAL"),
            ("def a := 'ab'", "UNTERMINATED_CHAR_LITERAL"),
            ("def «unclosed := 1", "UNTERMINATED_GUILLEMET"),
            ("def «a\nb» := 1", "UNTERMINATED_GUILLEMET"),
            ("def «a«b» := 1", "UNTERMINATED_GUILLEMET"),
            ("def bad» := 1", "UNMATCHED_GUILLEMET"),
        )
        for src, expected_code in cases:
            with self.subTest(src=src):
                lex = oracle.lex_lean_source(src)
                codes = {e.code for e in lex.errors}
                self.assertIn(expected_code, codes, lex.errors)

    def test_guillemet_stripping_blocks_bypass_and_gluing(self) -> None:
        src = ("set_option «debug».«skipKernelTC» true\n"
               "@[«implemented_by» fake] def g : Nat := 0\n"
               "def x := «-- ok»\n"
               "def y := f«sorry»\n"
               "def z := «axiom»foo\n")
        lex = oracle.lex_lean_source(src)
        self.assertEqual(lex.errors, ())
        self.assertEqual(lex.guillemet_count, 6)
        self.assertIn("debug.skipKernelTC", lex.stripped_source)
        self.assertIn("@[implemented_by fake]", lex.stripped_source)
        self.assertIn("f sorry", lex.stripped_source)
        self.assertIn("axiom foo", lex.stripped_source)
        self.assertEqual(oracle.strip_guillemets("plain"), "plain")
        starts = oracle.line_starts("a\nb")
        self.assertEqual(oracle.offset_to_line_col(starts, -1), (1, 1))
        self.assertEqual(oracle.offset_to_line_col(starts, 2), (2, 1))
        self.assertEqual(oracle.lex_lean_source("").line_count, 0)


class TestScopesImportsAndBannedRules(unittest.TestCase):
    """Covers scope stack balance, import allowlist, escapes, and axioms."""

    def test_balanced_and_unbalanced_scopes(self) -> None:
        ok_src = ("namespace Foo.Bar\n"
                  "section Inner\n"
                  "section\n"
                  "mutual\n"
                  "def a : Nat := 0\n"
                  "end\n"
                  "end\n"
                  "end Inner\n"
                  "def uses := (section_val + (1))\n"
                  "section; end\n"
                  "end Foo.Bar\n")
        res = oracle.scan_balanced_scopes(ok_src)
        self.assertTrue(res.balanced, res.violations)
        self.assertEqual(res.max_depth, 5)

        bad_cases = (
            ("namespace\ndef x := 1\n", "MALFORMED_NAMESPACE"),
            ("namespace Foo\ndef x := 1\n", "UNCLOSED_SCOPE"),
            ("section\ndef x := 1\n", "UNCLOSED_SCOPE"),
            ("mutual\ndef x := 1\n", "UNCLOSED_SCOPE"),
            ("end\n", "UNMATCHED_END"),
            ("namespace Foo\nend\n", "MISMATCHED_END"),
            ("namespace Foo\nend Bar\n", "MISMATCHED_END"),
            ("section\nend Foo\n", "MISMATCHED_END"),
            ("mutual\nend M\n", "MISMATCHED_END"),
        )
        for src, code in bad_cases:
            with self.subTest(src=src):
                r = oracle.scan_balanced_scopes(src)
                self.assertFalse(r.balanced)
                self.assertIn(code, {v.code for v in r.violations})

    def test_import_allowlist(self) -> None:
        good = ("import Init\n"
                "import Std\n"
                "import Init.Core\n"
                "import Std.Tactic.BVDecide\n"
                "import Std.Data.HashMap'\n")
        ok, bad, errs = oracle.validate_imports(good)
        self.assertEqual(len(ok), 5)
        self.assertEqual(bad, ())
        self.assertEqual(errs, ())

        bad_src = ("import Lean\n"
                   "import Lean.Meta\n"
                   "import Mathlib.Tactic\n"
                   "import Init.\n"
                   "import Init..Core\n"
                   "import\n"
                   "public import Init\n"
                   "meta import Std\n"
                   "import all Init.Core\n"
                   "def a := 1; import Spec\n")
        _, bad_mods, bad_errs = oracle.validate_imports(bad_src)
        self.assertIn("Lean", bad_mods)
        self.assertIn("Lean.Meta", bad_mods)
        self.assertIn("Spec", bad_mods)
        self.assertIn("DISALLOWED_IMPORT_MODIFIER", {v.code for v in bad_errs})
        self.assertIn("DISALLOWED_IMPORT", {v.code for v in bad_errs})

    def test_all_banned_soundness_escapes(self) -> None:
        for kw in sorted(oracle.BANNED_LEAN_KEYWORDS):
            hits, errs = oracle.scan_banned_patterns(f"def x := {kw}")
            self.assertIn(kw, hits)
            self.assertTrue(any(e.code == "BANNED_KEYWORD" for e in errs))

        # Word-boundary immunity (must NOT false-trigger).
        safe = ("def my_variable : Nat := 1\n"
                "def variable' : Nat := 2\n"
                "def axiom_tag : Nat := 3\n"
                "def infix_mode : Bool := true\n"
                "set_option autoImplicit false\n"
                "theorem t : 1 + 1 = 2 := by decide\n"
                "theorem t2 : 1 + 1 = 2 := by decide +kernel\n"
                "#guard 1 + 1 == 2\n"
                "structure State where count : Nat deriving DecidableEq\n"
                "inductive Mode where | idle | busy deriving DecidableEq\n")
        hits, errs = oracle.scan_banned_patterns(safe)
        self.assertEqual(hits, ())
        self.assertEqual(errs, ())

        bad_snippets = (
            ("#eval 1 + 1", "BANNED_EVAL_DIRECTIVE"),
            ("theorem t : 1 = 1 := by decide +native", "BANNED_DECIDE_NATIVE"),
            ("theorem t : 1 = 1 := by decide (config := x) +kernel +native",
             "BANNED_DECIDE_NATIVE"),
            ("set_option debug.skipKernelTC true", "BANNED_DEBUG_OPTION"),
            ("set_option autoImplicit true", "BANNED_UNSAFE_OPTION"),
            ("set_option warn.sorry false", "BANNED_UNSAFE_OPTION"),
            ("set_option pp.explicit false", "BANNED_UNSAFE_OPTION"),
            ("@[instance 1000] def f : OfNat Nat 2 := x",
             "BANNED_INSTANCE_ATTR"),
            ("@[default_instance] def f := x", "BANNED_INSTANCE_ATTR"),
            ("attribute [local instance] myInst", "BANNED_INSTANCE_ATTR"),
            ("instance (priority := 10000) : OfNat Nat 2 where ofNat := 1",
             "BANNED_INSTANCE_DECL"),
            ("instance : CustomClass Nat where a := 1", "BANNED_INSTANCE_DECL"),
            ("instance bad := 1", "BANNED_INSTANCE_DECL"),
            ("structure SafeClaim : Prop where holds : False -> 1 = 2",
             "BANNED_PROP_WRAPPER"),
            ("inductive Wrap (n : Nat) : Prop where | mk : Wrap n",
             "BANNED_PROP_WRAPPER"),
            ("inductive Even : Nat → Prop where | z : Even 0",
             "BANNED_PROP_WRAPPER"),
            ("structure Low : Sort 0 where p : Nat", "BANNED_PROP_WRAPPER"),
            ("structure Wrap (n : Nat) : Prop deriving Repr",
             "BANNED_PROP_WRAPPER"),
        )
        for snip, code in bad_snippets:
            with self.subTest(snip=snip):
                _, verrs = oracle.scan_banned_patterns(snip)
                self.assertIn(code, {v.code for v in verrs}, verrs)

        # Uncovered corner where structure has trailing tokens / `:=` before `:`
        _, no_col_errs = oracle.scan_banned_patterns(
            "structure Tiny (a : Nat) := mk ::")
        self.assertEqual(no_col_errs, ())

    def test_print_axioms_and_shadowed_instances(self) -> None:
        self.assertEqual(oracle.classify_axiom_name("propext"), "standard")
        self.assertEqual(
            oracle.classify_axiom_name("Spec.t._native.bv_decide.ax_1"),
            "bv_decide")
        self.assertEqual(
            oracle.classify_axiom_name(
                "_private.Spec.0.t._native.bv_decide.ax_1_5"), "bv_decide")
        self.assertEqual(
            oracle.classify_axiom_name("Spec.t._native.native_decide.ax_1_1"),
            "native_decide")
        self.assertEqual(
            oracle.classify_axiom_name("Spec.t._native.decide.ax_1_1"),
            "native_decide")
        self.assertEqual(oracle.classify_axiom_name("sorryAx"), "disallowed")

        stdout = ("'Spec.pure_thm' does not depend on any axioms\n"
                  "'Spec.bv_thm' depends on axioms: [propext,\n"
                  " Classical.choice,\n"
                  " Quot.sound,\n"
                  " Spec.bv_thm._native.bv_decide.ax_1_5, ]\n"
                  "'Spec.bad_thm' depends on axioms: [propext, sorryAx, "
                  "Lean.ofReduceBool, Lean.trustCompiler, "
                  "Spec.bad_thm._native.decide.ax_1_1]\n")
        parsed = oracle.parse_print_axioms(stdout)
        self.assertTrue(parsed["Spec.pure_thm"].is_clean)
        self.assertTrue(parsed["Spec.bv_thm"].is_clean)
        self.assertEqual(parsed["Spec.bv_thm"].bv_decide_axioms,
                         ("Spec.bv_thm._native.bv_decide.ax_1_5",))
        self.assertFalse(parsed["Spec.bad_thm"].is_clean)
        self.assertEqual(
            parsed["Spec.bad_thm"].disallowed_axioms,
            frozenset({
                "sorryAx",
                "Lean.ofReduceBool",
                "Lean.trustCompiler",
                "Spec.bad_thm._native.decide.ax_1_1",
            }),
        )

        dup_print = ("(@Nat.instOfNat 0) (Init.Core.instOfNat) "
                     "(SneakyOfNat.instOfNatNatOfNat_p3) "
                     "(SneakyOfNat.instOfNatNatOfNat_p3)")
        sh = oracle.check_explicit_print_for_shadowed_instances(dup_print)
        self.assertEqual(len(sh), 1)
        self.assertEqual(sh[0].code, "SHADOWED_PRELUDE_INSTANCE")


class TestExprAlphaAndDecls(unittest.TestCase):
    """Covers expr utilities, live occurrence counter, aliases, and α-norm."""

    def test_delim_and_app_splitting_edges(self) -> None:
        self.assertEqual(oracle.find_matching_delim("x", 0), -1)
        self.assertEqual(oracle.find_matching_delim("(a [b])", 0), 6)
        self.assertEqual(oracle.find_matching_delim("(a]", 0), -1)
        self.assertEqual(oracle.find_matching_delim("(unclosed", 0), -1)
        self.assertEqual(oracle.strip_outer_parens("((a))"), "a")
        self.assertEqual(oracle.strip_outer_parens("(a) + (b)"), "(a) + (b)")
        self.assertEqual(oracle.split_top_level_apps(""), ())
        self.assertEqual(
            oracle.split_top_level_apps("f a (b c) d; e"),
            ("f", "a", "(b c)", "d", ";", "e"),
        )
        self.assertEqual(oracle.split_top_level_apps("(unclosed"),
                         ("(unclosed",))
        self.assertEqual(oracle.split_top_level_apps("f(a) g"), ("f(a)", "g"))
        self.assertEqual(oracle.split_top_level_apps("f(unclosed"),
                         ("f(unclosed",))
        self.assertEqual(oracle.split_top_level_op("", ("=",)), ())
        self.assertEqual(
            oracle.split_top_level_op("a or b or_c (d or e)", ("or",)),
            ("a", "b or_c (d or e)"),
        )
        self.assertEqual(oracle.unwrap_leading_fun("fun _ => 1"), (("_",), "1"))
        self.assertEqual(oracle.unwrap_leading_fun("fun (a b : Nat) => a", 1),
                         (("a",), "fun b => a"))
        self.assertEqual(oracle.unwrap_leading_fun("fun no_arrow"),
                         ((), "fun no_arrow"))
        self.assertEqual(oracle.unwrap_leading_fun("fun => 1"),
                         ((), "fun => 1"))
        self.assertEqual(lean_syntax_expr.split_top_let("let x no_eq"), None)
        self.assertEqual(lean_syntax_expr.split_top_let("let x := 1"), None)
        self.assertEqual(
            lean_syntax_expr.split_top_let("let x := (a + b) in x + 1"),
            ("x", "(a + b)", "x + 1"),
        )
        self.assertEqual(
            lean_syntax_expr.scan_binder_names(["(", "a", ":", "Nat", ")"], 0),
            (["a"], 5),
        )
        self.assertEqual(
            lean_syntax_expr.scan_binder_names(
                ["(", "(", "x", ")", ")", "y", "+", "z", ":", "Nat"], 0),
            (["y", "z"], 8),
        )

    def test_count_unshadowed_free_occurrences(self) -> None:
        cnt = oracle.count_unshadowed_free_occurrences
        self.assertEqual(cnt("x + 1", ""), 0)
        self.assertEqual(cnt("x + 1", "_"), 0)
        self.assertEqual(cnt("x + 1", "_param_0"), 0)
        self.assertEqual(cnt("s.count + 1", "s"), 1)
        self.assertEqual(cnt("s.count + 1", "count"), 0)
        self.assertEqual(cnt("{ count := 1 }", "count"), 0)
        self.assertEqual(cnt("let _u := n; s + 1", "n"), 0)
        self.assertEqual(cnt("let u := n\ns + 1", "n"), 0)
        self.assertEqual(cnt("let a := n; let b := a; s + 1", "n"), 0)
        self.assertEqual(cnt("let a := n + 1; let b := a; s + b", "n"), 1)
        self.assertEqual(cnt("let n := 5; n + 1", "n"), 0)
        self.assertEqual(cnt("let n := n + 1; n * 2", "n"), 1)
        self.assertEqual(cnt("let n := n + 1; 42", "n"), 0)
        self.assertEqual(cnt("fun n => n + 1", "n"), 0)
        self.assertEqual(cnt("(fun (n : Nat) => (n)) + n", "n"), 1)
        self.assertEqual(cnt("match x with | some n => n + 1 | none => 0", "n"),
                         0)
        self.assertEqual(
            cnt("match x with | some (y) => (y + n) | none => n", "n"), 2)
        self.assertEqual(cnt("n + 1", "n", bound_params=("m",)), 1)

    def test_alias_inlining_refs_and_alpha_norm(self) -> None:
        self.assertEqual(oracle.collect_referenced_definitions("a + b", set()),
                         frozenset())
        refs = oracle.collect_referenced_definitions(
            "Spec.helper x + short_fn", {"Spec.helper", "Mod.short_fn"},
            shadowed={"short_fn"})
        self.assertEqual(refs, frozenset({"Spec.helper"}))
        refs2 = oracle.collect_referenced_definitions("short_fn 1",
                                                      {"Mod.short_fn"})
        self.assertEqual(refs2, frozenset({"Mod.short_fn"}))

        defs = {
            "h": (("z",), "z + 1"),
            "cycle": (("z",), "cycle z"),
        }
        self.assertEqual(oracle.inline_trivial_aliases("", defs), "")
        self.assertEqual(
            oracle.inline_trivial_aliases("h x", defs, max_depth=0), "h x")
        self.assertEqual(
            oracle.alpha_normalize_lean_expr(
                oracle.inline_trivial_aliases("let t := x; h t", defs), ("x",)),
            oracle.alpha_normalize_lean_expr("y + 1", ("y",)),
        )
        self.assertEqual(
            oracle.alpha_normalize_lean_expr(
                oracle.inline_trivial_aliases("id (Function.id (h x))", defs),
                ("x",)),
            "$p0 + 1",
        )
        self.assertIn("cycle", oracle.inline_trivial_aliases("cycle x", defs))
        a1 = oracle.alpha_normalize_lean_expr(
            "@Eq (fun (k : Nat) => let q := k; k <= q)", ("x",))
        a2 = oracle.alpha_normalize_lean_expr(
            "Eq (λ (m : Nat) => let r := m; m ≤ r)", ("y",))
        self.assertEqual(a1, a2)

    def test_enum_and_surface_decl_extraction(self) -> None:
        src = ("namespace Foo\n"
               "inductive Mode where\n"
               "  | idle\n"
               "  | busy : Mode\n"
               "  deriving DecidableEq\n"
               "inductive Payload where\n"
               "  | some (x : Nat)\n"
               "structure Flags where\n"
               "  active : Bool\n"
               "  mode : Mode\n"
               "structure State where\n"
               "  count : Nat\n"
               "def f {a : Nat} [BEq Nat] (x y : Nat) : Nat := x + y\n"
               "end Foo\n"
               "def g (z : Nat) : Nat := z\n")
        enums = oracle.extract_declared_user_enums(src)
        self.assertIn("Mode", enums)
        self.assertIn("Flags", enums)
        self.assertNotIn("Payload", enums)
        self.assertNotIn("State", enums)
        decls = oracle.extract_surface_declarations(src)
        names = [d.name for d in decls]
        self.assertEqual(names, ["Foo.f", "g"])
        self.assertEqual(len(decls[0].params), 4)
        self.assertEqual(oracle.parse_print_declarations(""), ())
        self.assertEqual(
            len(
                oracle.parse_print_declarations(
                    "theorem a : True := trivial\n@[defeq] def b : Nat := 1")),
            2,
        )
        with self.assertRaises(ValueError):
            oracle.parse_print_declaration("   ")
        with self.assertRaises(ValueError):
            oracle.parse_print_declaration("not_a_decl x")
        no_col = oracle.parse_print_declaration("axiom bare_ax")
        self.assertEqual(no_col.name, "bare_ax")
        # Edge case: unclosed binder inside surface declaration.
        bad_decl = oracle.extract_surface_declarations("def bad (x : Nat")
        self.assertEqual(len(bad_decl), 1)


class TestTelescopeAndWitnessValidation(unittest.TestCase):
    """Covers `parse_theorem_telescope`, Prop aliases, and ground witnesses."""

    def test_telescope_covers_all_binder_forms(self) -> None:
        t1 = oracle.parse_theorem_telescope(
            "@[defeq, simp] private theorem Spec.t : "
            "∀ {n : Nat} ⦃m : Nat⦄ {{k : Nat}} [NeZero n] (x y : Fin n), "
            "↑x = 0 → ↑x < n := fun x => x")
        self.assertEqual(t1.name, "Spec.t")
        self.assertEqual(t1.modifiers, ("defeq", "simp", "private"))
        self.assertEqual(t1.arity, 7)
        self.assertEqual(t1.explicit_arity, 3)
        self.assertTrue(t1.has_implicit_prefix)
        self.assertTrue(t1.has_instance_prefix)
        errs = oracle.check_zero_implicit_prefix_binders(t1)
        self.assertEqual(len(errs), 4)

        t2 = oracle.parse_theorem_telescope(
            "forall a b : Nat, {{u : Nat}} -> (f : Nat -> Nat) -> [BEq Nat] "
            "-> Nat")
        self.assertEqual(t2.arity, 5)
        self.assertEqual(t2.body_type, "Nat")

        t3 = oracle.parse_theorem_telescope("∀ ( : Nat), True")
        self.assertEqual(t3.arity, 1)
        self.assertEqual(t3.binders[0].name, "_")

        t4 = oracle.parse_theorem_telescope("∀ (), True")
        self.assertEqual(t4.arity, 0)
        self.assertEqual(oracle.parse_theorem_telescope("∀ no_comma").arity, 0)
        self.assertEqual(
            oracle.parse_theorem_telescope("∀ {{unclosed, Nat").arity, 0)
        self.assertEqual(
            oracle.parse_theorem_telescope("∀ (unclosed, Nat").arity, 0)

    def test_param_type_classification(self) -> None:
        c = oracle.classify_param_type
        self.assertTrue(c("Bool", index=0, name="b").is_bool)
        self.assertTrue(
            c("Mode", index=0, name="m", known_enums={"Mode"}).is_user_enum)
        self.assertTrue(c("BitVec 1", index=0, name="v").is_finite_domain)
        self.assertTrue(c("BitVec 8", index=0, name="v").is_scalar_wide)
        self.assertTrue(c("BitVec w", index=0, name="v").is_scalar_wide)
        self.assertTrue(c("Fin 3", index=0, name="f").is_finite_domain)
        self.assertTrue(c("Fin 4", index=0, name="f").is_scalar_wide)
        self.assertTrue(c("Int32", index=0, name="i").is_scalar_wide)
        self.assertFalse(c("State", index=0, name="s").is_finite_domain)
        self.assertEqual(
            oracle.extract_pi_domain_params("Nat → BitVec 16 → Bool")[1],
            "Bool")

    def test_inductive_heads_reflexivity_and_prop_aliases(self) -> None:
        for expr, want in (
            ("@Eq.{1} Nat a b", "Eq"),
            ("a = b", "Eq"),
            ("a ≠ b", "Ne"),
            ("a != b", "Ne"),
            ("¬ P", "Not"),
            ("P ∧ Q", "And"),
            ("P \\/ Q", "Or"),
            ("P ↔ Q", "Iff"),
            ("∃ x, P x", "Exists"),
            ("exists x, P x", "Exists"),
            ("@And P Q", "And"),
            ("HiddenArrow", ""),
            ("True", ""),
            ("∀ x : Nat, x = 0", ""),
            ("False → 1 = 2", ""),
            ("", ""),
        ):
            self.assertEqual(oracle.extract_inductive_prop_head(expr), want,
                             expr)

        self.assertEqual(
            oracle.validate_conclusion_not_reflexive(
                "True").code,  # type: ignore[union-attr]
            "TRIVIAL_TRUE_CONCLUSION",
        )
        self.assertEqual(
            oracle.validate_conclusion_not_reflexive(
                "@Eq Nat x x").code,  # type: ignore[union-attr]
            "REFLEXIVE_CONCLUSION",
        )
        self.assertEqual(
            oracle.validate_conclusion_not_reflexive(
                "x = x").code,  # type: ignore[union-attr]
            "REFLEXIVE_CONCLUSION",
        )
        self.assertEqual(
            oracle.validate_conclusion_not_reflexive(
                "P ↔ P").code,  # type: ignore[union-attr]
            "REFLEXIVE_CONCLUSION",
        )
        self.assertIsNone(oracle.validate_conclusion_not_reflexive("f x = g x"))

        for bad_decl, code in (
            (oracle.LeanPrintDecl("def", "H", "Prop",
                                  "False → 1 = 2"), "PROP_ALIAS_ARROW_HIDING"),
            (oracle.LeanPrintDecl("def", "Q", "Prop", "∀ n : Nat, n = 0"),
             "PROP_ALIAS_QUANTIFIER_HIDING"),
            (oracle.LeanPrintDecl("def", "T", "Prop",
                                  "True"), "TRIVIAL_TRUE_CONCLUSION"),
            (oracle.LeanPrintDecl("def", "L", "Prop",
                                  "fun h => h"), "PROP_ALIAS_EXTRA_LAMBDA"),
            (oracle.LeanPrintDecl("def", "R", "Nat → Prop",
                                  "fun x => x = x"), "REFLEXIVE_CONCLUSION"),
        ):
            errs = oracle.validate_prop_alias_body(bad_decl)
            self.assertIn(code, {e.code for e in errs}, errs)

        self.assertEqual(
            oracle.validate_prop_alias_body(oracle.LeanPrintDecl(
                "def", "P", "Nat → Prop", "fun _ => True"),
                                            allow_trivial_true=True),
            (),
        )
        self.assertEqual(
            oracle.validate_prop_alias_body(
                oracle.LeanPrintDecl("def", "V", "Nat", "0")),
            (),
        )

    def test_ground_witness_validator_and_adversarial_attacks(self) -> None:
        good_eq = ("theorem CodecSpec.w : @Eq UInt8 (f 0) 0 := "
                   "CodecSpec.roundtrip (@OfNat.ofNat UInt8 (nat_lit 0) inst)")
        ok, errs = oracle.validate_ground_witness_print(
            good_eq, target_name="CodecSpec.roundtrip", expected_target_arity=1)
        self.assertTrue(ok, errs)

        good_ex = ("theorem Spec.w : @Exists Nat P := "
                   "@Exists.intro Nat P 1 (@Spec.target 4 inst 0 rfl)")
        ok, errs = oracle.validate_ground_witness_print(
            good_ex, target_name="Spec.target", expected_target_arity=4)
        self.assertTrue(ok, errs)

        good_angle = "theorem Spec.w : ∃ s, P s := ⟨1, Spec.target 1 h⟩"
        ok, errs = oracle.validate_ground_witness_print(
            good_angle, target_name="Spec.target", expected_target_arity=2)
        self.assertTrue(ok, errs)

        good_id = "theorem Spec.w : @Eq Nat a b := @id T (Spec.target 1)"
        ok, errs = oracle.validate_ground_witness_print(
            good_id, target_name="Spec.target", expected_target_arity=1)
        self.assertTrue(ok, errs)

        good_and = ("theorem Spec.w : @And A B := "
                    "@And.intro A B h1 (Spec.target 1)")
        ok, errs = oracle.validate_ground_witness_print(
            good_and,
            target_name="Spec.target",
            expected_target_arity=1,
            allow_and_intro_root=True)
        self.assertTrue(ok, errs)

        good_ne = "theorem Spec.w : 1 ≠ 0 := fun h => absurd h p"
        ok, errs = oracle.validate_ground_witness_print(good_ne)
        self.assertTrue(ok, errs)

        bad_cases = (
            ("not valid", None, None, "MALFORMED_WITNESS_PRINT"),
            ("theorem w : False → 1 = 2 := fun h => False.elim h", None, None,
             "WITNESS_NOT_PI_FREE"),
            ("theorem w : HiddenArrow := fun h => False.elim h", None, None,
             "WITNESS_NON_INDUCTIVE_HEAD"),
            ("theorem w : @Eq Nat 1 1 := rfl", None, None,
             "REFLEXIVE_CONCLUSION"),
            ("theorem w : @Eq Nat 1 2 := fun h => h", None, None,
             "WITNESS_LEADING_LAMBDA"),
            ("theorem w : True := let _u := fun h => Spec.t h; trivial",
             "Spec.t", 1, "WITNESS_ROOT_SPINE_FORBIDDEN_WRAPPER"),
            ("theorem w : Or (False → 1 = 2) True := "
             "@Or.inl (False → 1 = 2) True fun h => Spec.t h", "Spec.t", 1,
             "WITNESS_ROOT_SPINE_MISMATCH"),
            ("theorem w : True := @Or.elim False (Not False) True em f g",
             "Spec.t", 1, "WITNESS_ROOT_SPINE_MISMATCH"),
            ("theorem w : @Eq Nat a b := Spec.t 1", "Spec.t", 2,
             "WITNESS_ARITY_MISMATCH"),
        )
        for txt, tgt, arity, code in bad_cases:
            with self.subTest(code=code, txt=txt[:40]):
                ok_b, e_list = oracle.validate_ground_witness_print(
                    txt, target_name=tgt, expected_target_arity=arity)
                self.assertFalse(ok_b)
                self.assertIn(code, {e.code for e in e_list}, e_list)


class TestPinningAndNonTrivialOutcome(unittest.TestCase):
    """Covers `NonTrivialOutcome` dispatch and `PreconditionAntiPinningPolicy`."""

    def test_nontrivial_outcome_dispatch(self) -> None:
        o_opt = oracle.build_nontrivial_outcome("Option State", "State")
        self.assertEqual(o_opt.category, "option")
        self.assertIn(".isSome = true", o_opt.expression_template)

        o_exc = oracle.build_nontrivial_outcome("Except Err State", "State")
        self.assertEqual(o_exc.category, "except")
        self.assertIn(".isOk = true", o_exc.expression_template)

        o_hom = oracle.build_nontrivial_outcome("State", "State")
        self.assertEqual(o_hom.category, "homogeneous_state")
        self.assertIn("≠ w_1", o_hom.expression_template)
        self.assertFalse(o_hom.requires_aux_sensitivity)

        o_het = oracle.build_nontrivial_outcome("List UInt8", "Int32")
        self.assertEqual(o_het.category, "heterogeneous_total")
        self.assertEqual(o_het.expression_template, "True")
        self.assertTrue(o_het.requires_aux_sensitivity)

    def test_anti_pinning_and_domain_fidelity(self) -> None:
        p_nat = (oracle.classify_param_type("Nat", index=0, name="x"),)
        p_pair = (
            oracle.classify_param_type("Nat", index=0, name="x"),
            oracle.classify_param_type("Nat", index=1, name="y"),
        )
        p_bool = (oracle.classify_param_type("Bool", index=0, name="b"),)

        v_ok, f_ok = oracle.evaluate_precondition_anti_pinning(
            "fun _ => True", p_nat)
        self.assertTrue(v_ok.passed and v_ok.is_trivial_true)
        self.assertFalse(f_ok.has_domain_restriction)
        self.assertFalse(f_ok.requires_four_witness_cardinality)

        v_b, f_b = oracle.evaluate_precondition_anti_pinning(
            "fun _ => True", p_bool)
        self.assertTrue(v_b.passed)
        self.assertTrue(f_b.has_domain_restriction)
        self.assertFalse(f_b.requires_four_witness_cardinality)

        v_rel, f_rel = oracle.evaluate_precondition_anti_pinning(
            "fun x y => 0 ≤ x ∧ x ≤ y", p_pair)
        self.assertTrue(v_rel.passed)
        self.assertTrue(f_rel.has_domain_restriction)
        self.assertTrue(f_rel.requires_four_witness_cardinality)
        self.assertEqual(f_rel.constrained_wide_params, ("x", "y"))

        # Different params inside a disjunction are NOT single-param pinning.
        v_mix, _ = oracle.evaluate_precondition_anti_pinning(
            "fun x y => x = 1 ∨ y = 2", p_pair)
        self.assertTrue(v_mix.passed)

        pinned_eq_cases = (
            "fun x => x = 5",
            "fun x => 5 = x",
            "fun x => @Eq Nat x 5",
            "fun x => @Eq Nat 5 x",
            "fun x => (x == 5) = true",
            "fun x => decide (x = 5) = true",
            "fun x => x - 5 = 0",
            "fun x => 5 - x = 0",
            "fun x => 5 ≤ x ∧ x ≤ 5",
            "fun x => x ≥ 5 ∧ 5 ≥ x",
            "fun x => And (x = 5) (x < 10)",
            "fun x => @Eq Bool (@BEq.beq Nat instBEqNat x 5) Bool.true",
            "fun x => true = (x == 5)",
            "fun x => 5 ≤ x ∧ x ≤ 4",
            "fun x => 5 ≤ x ∧ x ≤ 6",
            "fun x => x < 2",
        )
        for body in pinned_eq_cases:
            with self.subTest(body=body):
                vp, fp = oracle.evaluate_precondition_anti_pinning(body, p_nat)
                self.assertFalse(vp.passed)
                self.assertTrue(vp.has_equality_pinning)
                self.assertTrue(fp.has_domain_restriction)

        pinned_disj_cases = (
            "fun x => x = 1 ∨ x = 2 ∨ x = 3",
            "fun x => x = 5 ∨ x = 6 ∨ False",
            "fun x => Or (x = 1) (x = 2)",
            "fun x => x ∈ [1, 2, 3]",
            "fun x => List.mem x [1, 2]",
            "fun x => List.mem [1, 2] x",
        )
        for body in pinned_disj_cases:
            with self.subTest(body=body):
                vp, _ = oracle.evaluate_precondition_anti_pinning(body, p_nat)
                self.assertFalse(vp.passed)
                self.assertTrue(vp.has_finite_disjunction_pinning)

        # Cover empty precondition body without touching private helpers.
        vp_empty, _ = oracle.evaluate_precondition_anti_pinning("", p_nat)
        self.assertTrue(vp_empty.passed)


class TestDifferentialAndEquivalenceSpecs(unittest.TestCase):
    """Covers `validate_lean_differential_spec`, `equivalence`, and bundles."""

    def test_valid_differential_spec_and_constant_reset(self) -> None:
        src = (
            "import Std.Tactic.BVDecide\n"
            "namespace Spec\n"
            "structure State where\n"
            "  count : Nat\n"
            "  deriving DecidableEq\n"
            "abbrev P (s : State) : Prop := True\n"
            "abbrev R (s : State) (out : State) : Prop := out.count = s.count + 1\n"
            "def buggy (s : State) : State := { count := s.count }\n"
            "def fixed (s : State) : State := { count := s.count + 1 }\n"
            "theorem safe (s : State) (h : P s) : R s (fixed s) := rfl\n"
            "end Spec\n")
        v = oracle.validate_lean_differential_spec(
            src,
            precond_name="Spec.P",
            postcond_name="Spec.R",
            buggy_step_name="Spec.buggy",
            fixed_step_name="Spec.fixed",
            theorem_name="Spec.safe",
            witness_name="Spec.wit",
            counterexample_name="Spec.ce",
        )
        self.assertTrue(v.ok, v.violations)
        self.assertEqual(v.domain_arity, 1)
        self.assertFalse(v.is_constant_state_reset)
        self.assertFalse(v.has_domain_restriction)
        self.assertFalse(v.requires_stage2_scope_audit)
        self.assertEqual(
            v.nontrivial_outcome.category,  # type: ignore[union-attr]
            "homogeneous_state")

        reset_src = (
            "import Init\n"
            "structure State where\n"
            "  count : Nat\n"
            "abbrev P (s : State) : Prop := True\n"
            "abbrev R (s : State) (out : State) : Prop := out.count = 0\n"
            "def buggy (s : State) : State := { count := s.count }\n"
            "def fixed (_s : State) : State := { count := 0 }\n"
            "theorem safe (s : State) : R s (fixed s) := rfl\n")
        vr = oracle.validate_lean_differential_spec(
            reset_src,
            precond_name="P",
            postcond_name="R",
            buggy_step_name="buggy",
            fixed_step_name="fixed",
            theorem_name="safe",
            witness_name="wit",
            counterexample_name="ce",
        )
        self.assertTrue(vr.ok, vr.violations)
        self.assertTrue(vr.is_constant_state_reset)
        self.assertTrue(vr.requires_stage2_scope_audit)
        self.assertEqual(
            vr.pre_state_obligation.
            required_witness_mode,  # type: ignore[union-attr]
            "constant_state_reset",
        )

        # Disallowing constant resets fails closed.
        vr_no = oracle.validate_lean_differential_spec(
            reset_src,
            precond_name="P",
            postcond_name="R",
            buggy_step_name="buggy",
            fixed_step_name="fixed",
            theorem_name="safe",
            witness_name="wit",
            counterexample_name="ce",
            allow_constant_state_reset=False,
        )
        self.assertFalse(vr_no.ok)
        self.assertIn("CONSTANT_STATE_RESET_DISALLOWED", _codes(vr_no))

        # Both buggy and fixed ignoring param_0 must fail closed.
        both_const = reset_src.replace("{ count := s.count }", "{ count := 9 }")
        vr_both = oracle.validate_lean_differential_spec(
            both_const,
            precond_name="P",
            postcond_name="R",
            buggy_step_name="buggy",
            fixed_step_name="fixed",
            theorem_name="safe",
            witness_name="wit",
            counterexample_name="ce",
        )
        self.assertIn("RESET_BUGGY_MISSING_PARAM0", _codes(vr_both))

    def test_differential_multi_arg_heterogeneous_and_errors(self) -> None:
        # Point-free `Function.const` and dead `let` both trigger unused param.
        point_free = {
            "P": "abbrev P : Nat → Nat → Prop := fun x y => True",
            "R": "abbrev R : Nat → Nat → Nat → Prop := fun x y o => o > x",
            "buggy": "def buggy : Nat → Nat → Nat := fun x y => x + y",
            "fixed": "def fixed : Nat → Nat → Nat := Function.const Nat",
        }
        v_pf = oracle.validate_lean_differential_spec(
            "",
            precond_name="P",
            postcond_name="R",
            buggy_step_name="buggy",
            fixed_step_name="fixed",
            theorem_name="thm",
            witness_name="wit",
            counterexample_name="ce",
            print_outputs=point_free,
        )
        self.assertFalse(v_pf.ok)
        self.assertIn("AUXILIARY_PARAM_UNUSED", _codes(v_pf))
        self.assertEqual(v_pf.domain_arity, 2)

        # Heterogeneous Base128 encoder `Int32 -> List UInt8`.
        het = ("abbrev P (v : Int32) : Prop := True\n"
               "abbrev R (v : Int32) (o : List UInt8) : Prop := o.length > 0\n"
               "def buggy (v : Int32) : List UInt8 := []\n"
               "def fixed (v : Int32) : List UInt8 := [v.toUInt8]\n")
        v_het = oracle.validate_lean_differential_spec(
            het,
            precond_name="P",
            postcond_name="R",
            buggy_step_name="buggy",
            fixed_step_name="fixed",
            theorem_name="t",
            witness_name="w",
            counterexample_name="ce",
        )
        self.assertTrue(v_het.ok, v_het.violations)
        self.assertEqual(
            v_het.nontrivial_outcome.category,  # type: ignore[union-attr]
            "heterogeneous_total")
        self.assertEqual(len(v_het.auxiliary_obligations), 1)
        self.assertTrue(v_het.auxiliary_obligations[0].is_heterogeneous_encoder)

        # Missing declarations & signature mismatch & identical steps.
        v_miss = oracle.validate_lean_differential_spec(
            "def x : Nat := 0\n",
            precond_name="P",
            postcond_name="R",
            buggy_step_name="buggy",
            fixed_step_name="fixed",
            theorem_name="t",
            witness_name="w",
            counterexample_name="ce",
        )
        self.assertIn("MISSING_DECLARATION", _codes(v_miss))

        bad_pair = oracle.validate_differential_pair(
            precond_decl=oracle.LeanPrintDecl("def", "P", "Nat", "0"),
            postcond_decl=oracle.LeanPrintDecl("def", "R", "Nat", "0"),
            buggy_step_decl=oracle.LeanPrintDecl("def", "b",
                                                 "∀ {k : Nat} (x : Nat), Int",
                                                 "fun x => x"),
            fixed_step_decl=oracle.LeanPrintDecl("def", "f",
                                                 "∀ (x : Bool), Nat",
                                                 "fun x => 1"),
            theorem_name="t",
            witness_name="w",
            counterexample_name="c",
        )
        bcodes = {v.code for v in bad_pair.violations}
        self.assertTrue({
            "IMPLICIT_BINDER_FORBIDDEN",
            "PRECOND_NOT_PROP",
            "POSTCOND_NOT_PROP",
            "ZERO_DOMAIN_ARITY",
            "SIGNATURE_ARITY_MISMATCH",
            "BUGGY_FIXED_SIGNATURE_MISMATCH",
            "POSTCOND_SIGNATURE_MISMATCH",
        }.issubset(bcodes), bcodes)

        # Type mismatch & alpha-identical steps.
        same_pair = oracle.validate_differential_pair(
            precond_decl=oracle.LeanPrintDecl("def", "P", "Int → Prop",
                                              "fun _ => True"),
            postcond_decl=oracle.LeanPrintDecl("def", "R", "Nat → Nat → Prop",
                                               "fun x o => o > x"),
            buggy_step_decl=oracle.LeanPrintDecl("def", "b", "Nat → Nat",
                                                 "fun x => x + 1"),
            fixed_step_decl=oracle.LeanPrintDecl("def", "f", "Nat → Nat",
                                                 "fun y => y + 1"),
            theorem_name="t",
            witness_name="w",
            counterexample_name="c",
        )
        scodes = {v.code for v in same_pair.violations}
        self.assertIn("SIGNATURE_TYPE_MISMATCH", scodes)
        self.assertIn("IDENTICAL_BUGGY_FIXED_STEPS", scodes)

    def test_equivalence_pair_and_contract_failures(self) -> None:
        good_src = (
            "abbrev P (x : Nat) : Prop := True\n"
            "def old_step (x : Nat) : Nat := if x == 0 then 0 else x + 1 - 1\n"
            "def new_step (x : Nat) : Nat := x\n"
            "theorem eq_thm (x : Nat) (h : P x) : old_step x = new_step x := rfl\n"
        )
        prints = {
            "eq_thm": ("theorem eq_thm : ∀ (x : Nat), P x → "
                       "@Eq Nat (old_step x) (new_step x) := fun x h => rfl"),
            "eq_wit": ("theorem eq_wit : @Eq Nat (old_step 1) (new_step 1) := "
                       "eq_thm 1 trivial"),
        }
        axioms = ("'eq_thm' does not depend on any axioms\n"
                  "'eq_wit' does not depend on any axioms\n")
        ve = oracle.validate_lean_equivalence_spec(
            good_src,
            precond_name="P",
            old_step_name="old_step",
            new_step_name="new_step",
            theorem_name="eq_thm",
            witness_name="eq_wit",
            print_outputs=prints,
            axioms_stdout=axioms,
            require_witness_saturation=True,
        )
        self.assertTrue(ve.ok, ve.violations)
        self.assertTrue(ve.witness_checks["eq_wit"])
        self.assertTrue(ve.equivalence_pair.mutually_non_referential
                       )  # type: ignore[union-attr]
        self.assertTrue(ve.equivalence_pair.ast_inequality_holds
                       )  # type: ignore[union-attr]

        # Reject α-renamed wrapper copy.
        copy_src = ("abbrev P (x : Nat) : Prop := True\n"
                    "def helper (z : Nat) : Nat := z + 1\n"
                    "def old_step (x : Nat) : Nat := helper x\n"
                    "def new_step (y : Nat) : Nat := y + 1\n")
        v_copy = oracle.validate_lean_equivalence_spec(
            copy_src,
            precond_name="P",
            old_step_name="old_step",
            new_step_name="new_step",
            theorem_name="t",
            witness_name="w",
        )
        self.assertIn("EQUIV_ALPHA_IDENTICAL", _codes(v_copy))

        # Reject transitive mutual reference.
        ref_src = ("abbrev P (x : Nat) : Prop := True\n"
                   "def hop (z : Nat) : Nat := old_step z\n"
                   "def old_step (x : Nat) : Nat := x + 1\n"
                   "def new_step (x : Nat) : Nat := hop x + 0\n")
        v_ref = oracle.validate_lean_equivalence_spec(
            ref_src,
            precond_name="P",
            old_step_name="old_step",
            new_step_name="new_step",
            theorem_name="t",
            witness_name="w",
        )
        self.assertIn("EQUIV_MUTUAL_REFERENCE", _codes(v_ref))

        # Missing decl + arity / type mismatches.
        v_eq_miss = oracle.validate_lean_equivalence_spec(
            "def a : Nat := 1\n",
            precond_name="P",
            old_step_name="o",
            new_step_name="n",
            theorem_name="t",
            witness_name="w",
        )
        self.assertIn("MISSING_DECLARATION", _codes(v_eq_miss))

        bad_eq = oracle.validate_equivalence_pair(
            precond_decl=oracle.LeanPrintDecl("def", "P", "Nat", "0"),
            old_step_decl=oracle.LeanPrintDecl("def", "o", "Int → Nat",
                                               "fun x => 1"),
            new_step_decl=oracle.LeanPrintDecl("def", "n", "Nat", "0"),
            theorem_name="t",
            witness_name="w",
        )
        ecodes = {v.code for v in bad_eq.violations}
        self.assertIn("PRECOND_NOT_PROP", ecodes)
        self.assertIn("ZERO_DOMAIN_ARITY", ecodes)
        self.assertIn("EQUIV_SIGNATURE_MISMATCH", ecodes)

        bad_p_eq = oracle.validate_equivalence_pair(
            precond_decl=oracle.LeanPrintDecl("def", "P", "Int → Prop",
                                              "fun _ => True"),
            old_step_decl=oracle.LeanPrintDecl("def", "o", "Nat → Nat",
                                               "fun x => x + 1"),
            new_step_decl=oracle.LeanPrintDecl("def", "n", "Nat → Nat",
                                               "fun _ => 2"),
            theorem_name="t",
            witness_name="w",
        )
        self.assertIn("SIGNATURE_TYPE_MISMATCH",
                      {v.code for v in bad_p_eq.violations})
        self.assertIn("AUXILIARY_PARAM_UNUSED",
                      {v.code for v in bad_p_eq.violations})

    def test_print_bundle_and_standalone_reflexive_checks(self) -> None:
        v_bad_bundle = oracle.validate_lean_print_bundle(
            {
                "bad": "not parseable",
                "hidden": "def Spec.H : Prop := False → 1 = 2",
                "refl": "theorem Spec.r : @Eq Nat 1 1 := rfl",
                "tgt": "theorem Spec.t : ∀ (x : Nat), x = 0 := fun x => rfl",
            },
            axioms_stdout="'Spec.r' depends on axioms: [sorryAx]\n",
            target_name="Spec.t",
            witness_name="missing_w",
        )
        bc = _codes(v_bad_bundle)
        self.assertIn("MALFORMED_PRINT_OUTPUT", bc)
        self.assertIn("PROP_ALIAS_ARROW_HIDING", bc)
        self.assertIn("REFLEXIVE_CONCLUSION", bc)
        self.assertIn("DISALLOWED_AXIOM", bc)
        self.assertIn("MISSING_WITNESS_PRINT", bc)

        v_ok_bundle = oracle.validate_lean_print_bundle(
            {
                "Spec.t":
                    "theorem Spec.t : ∀ (x : Nat), f x = g x := fun x => p",
                "Spec.w":
                    "theorem Spec.w : @Eq Nat (f 0) (g 0) := Spec.t 0",
            },
            axioms_stdout="'Spec.t' does not depend on any axioms\n",
            target_name="Spec.t",
            witness_name="Spec.w",
        )
        self.assertTrue(v_ok_bundle.ok, v_ok_bundle.violations)
        self.assertTrue(v_ok_bundle.witness_checks["Spec.w"])

        # Standalone source with reflexive theorem and strict-implicit binders.
        v_sa = oracle.analyze_lean_source(
            "theorem bad_refl (x : Nat) : x = x := rfl\n"
            "def f {a : Nat} ⦃b : Nat⦄ [BEq Nat] (c : Nat) : Nat := c\n")
        self.assertIn("REFLEXIVE_CONCLUSION", _codes(v_sa))

    def test_extra_edge_branches_for_complete_coverage(self) -> None:
        # `forall` with `: Nat` before comma in free-occurrence counter.
        self.assertEqual(
            oracle.count_unshadowed_free_occurrences("∀ x : Nat, x + y", "y"),
            1)
        # Cyclic mutual helper reference check visits already-seen nodes.
        cyc_helpers = {
            "h1": (("x",), "h2 x + h2 x"),
            "h2": (("x",), "h1 x"),
        }
        v_cyc = oracle.validate_equivalence_pair(
            precond_decl=oracle.LeanPrintDecl("def", "P", "∀ (x : Nat), Prop",
                                              "fun _ => True"),
            old_step_decl=oracle.LeanPrintDecl("def", "old_s",
                                               "∀ (x : Nat), Nat", "h1"),
            new_step_decl=oracle.LeanPrintDecl("def", "new_s",
                                               "∀ (x : Nat), Nat",
                                               "fun x => x + 1"),
            theorem_name="t",
            witness_name="w",
            helper_defs=cyc_helpers,
        )
        self.assertTrue(v_cyc.mutually_non_referential)
        # `find_depth0_colon` skips `:=` before finding `:`.
        self.assertEqual(lean_syntax_decls.find_depth0_colon("a := b : c"), 7)
        # `split_top_let` with parenthesized type annotation `(T)` before `:=`.
        self.assertEqual(
            lean_syntax_expr.split_top_let("let x : (Option Nat) := none; x"),
            ("x", "none", "x"),
        )
        # `split_top_level_apps` with trailing whitespace after parens.
        self.assertEqual(oracle.split_top_level_apps("f   "), ("f",))
        # Empty `structure` reaching EOF without `where`/`|`.
        _, s_errs = oracle.scan_banned_patterns("structure Bare : Prop")
        self.assertEqual([e.code for e in s_errs], ["BANNED_PROP_WRAPPER"])
        # Empty `inline_trivial_aliases` after paren stripping `()`.
        self.assertEqual(oracle.inline_trivial_aliases("()", {}), "")
        # Reflexive theorem passed to differential validator audit witness pair.
        v_r = oracle.validate_lean_differential_spec(
            "abbrev P (x : Nat) : Prop := True\n"
            "abbrev R (x : Nat) (o : Nat) : Prop := o > x\n"
            "def buggy (x : Nat) : Nat := x\n"
            "def fixed (x : Nat) : Nat := x + 1\n",
            precond_name="P",
            postcond_name="R",
            buggy_step_name="buggy",
            fixed_step_name="fixed",
            theorem_name="t",
            witness_name="w",
            counterexample_name="c",
            print_outputs={
                "t": "theorem t : ∀ (x : Nat), x = x := fun x => rfl",
                "w": "theorem w : @Eq Nat a b :=",
            },
            require_witness_saturation=True,
        )
        self.assertIn("REFLEXIVE_CONCLUSION", _codes(v_r))
        self.assertIn("WITNESS_ROOT_SPINE_MISMATCH", _codes(v_r))
        # Multi-arg trailing-whitespace header inside `parse_theorem_telescope`.
        self.assertEqual(
            oracle.parse_theorem_telescope("∀ (x : Nat)  , True").arity, 1)
        self.assertEqual(
            oracle.parse_theorem_telescope("∀ {{x : Nat , True").arity, 0)
        self.assertEqual(
            oracle.parse_theorem_telescope("∀ (x : Nat , True").arity, 0)


class TestAdversarialHardeningRegressions(unittest.TestCase):
    """Targeted regression tests for every security/soundness audit item."""

    def test_guillemet_raw_and_interp_string_boundary(self) -> None:
        raw_src = ('def x := «g»r"\\"\n'
                   "axiom cheat : False\n"
                   'def y : String := "--"\n')
        v_raw = oracle.analyze_lean_source(raw_src)
        self.assertFalse(v_raw.ok)
        self.assertIn("BANNED_KEYWORD", _codes(v_raw))
        v_interp = oracle.analyze_lean_source(
            'def z := «g»s!"{(sorry : Nat)}"\n')
        self.assertFalse(v_interp.ok)
        self.assertIn("BANNED_KEYWORD", _codes(v_interp))
        v_char = oracle.lex_lean_source("def w := «g»'\"'")
        self.assertEqual(v_char.errors, ())
        self.assertEqual(oracle.strip_guillemets("«a»«b»"), "a b")

    def test_guillemet_forbidden_structural_delimiters(self) -> None:
        v_open = oracle.analyze_lean_source(
            "def «(» : Nat := 0\nnamespace Hijack\n")
        self.assertIn("FORBIDDEN_GUILLEMET_DELIM", _codes(v_open))
        self.assertFalse(v_open.scope_balanced)
        v_wrap = oracle.analyze_lean_source(
            "structure Bad («(» : Nat) : Prop where\n  h : False → 1 = 2\n")
        self.assertIn("FORBIDDEN_GUILLEMET_DELIM", _codes(v_wrap))
        self.assertIn("BANNED_PROP_WRAPPER", _codes(v_wrap))

    def test_dbg_trace_banned_and_interp_holes_unblanked(self) -> None:
        v_plain = oracle.analyze_lean_source(
            'def bad : Nat := dbg_trace "v={(sorry : Nat)}"; 1\n')
        hits = set(v_plain.banned_hits)
        self.assertIn("dbg_trace", hits)
        self.assertIn("sorry", hits)
        v_guil = oracle.analyze_lean_source(
            'def bad : Nat := «dbg_trace» "v={(sorry : Nat)}"; 1\n')
        self.assertIn("sorry", set(v_guil.banned_hits))

    def test_deep_nesting_fails_closed_without_recursion_error(self) -> None:
        deep_interp = 's!"{' * 500 + "1" + '}"' * 500
        lex = oracle.lex_lean_source(deep_interp)
        self.assertIn("INTERP_DEPTH_EXCEEDED", {e.code for e in lex.errors})
        nat_a = (oracle.classify_param_type("Nat", index=0, name="a"),)
        deep_and = "And a (" * 1000 + "b" + ")" * 1000
        vp, _ = oracle.evaluate_precondition_anti_pinning(deep_and, nat_a)
        self.assertIsNotNone(vp)

    def test_unwrap_leading_fun_preserves_anon_and_destructuring(self) -> None:
        self.assertEqual(
            oracle.unwrap_leading_fun("fun _ y => y + 1", 2),
            (("_", "y"), "y + 1"),
        )
        self.assertEqual(
            oracle.unwrap_leading_fun("fun (_ : _) => True", 1),
            (("_",), "True"),
        )
        self.assertEqual(
            oracle.unwrap_leading_fun("fun(x : Nat) => x = 5", 1),
            (("x",), "x = 5"),
        )
        self.assertEqual(
            oracle.unwrap_leading_fun("λ(x : Nat) => x = 5", 1),
            (("x",), "x = 5"),
        )
        self.assertEqual(
            oracle.count_unshadowed_free_occurrences("fun ⟨_, b⟩ => b", "b"), 0)
        p_types = (
            oracle.classify_param_type("Bool", index=0, name="_param_0"),
            oracle.classify_param_type("Nat", index=1, name="_param_1"),
        )
        vp, _ = oracle.evaluate_precondition_anti_pinning(
            "fun (_ : Bool) (y : Nat) => y = 5", p_types)
        self.assertFalse(vp.passed)
        pair = oracle.validate_differential_pair(
            precond_decl=oracle.LeanPrintDecl("abbrev", "P",
                                              "∀ (x y : Nat), Prop",
                                              "fun _ _ => True"),
            postcond_decl=oracle.LeanPrintDecl("abbrev", "R",
                                               "∀ (x y o : Nat), Prop",
                                               "fun x y o => o > x"),
            buggy_step_decl=oracle.LeanPrintDecl("def", "b",
                                                 "∀ (x y : Nat), Nat",
                                                 "fun x y => x + y"),
            fixed_step_decl=oracle.LeanPrintDecl("def", "f",
                                                 "∀ (x y : Nat), Nat",
                                                 "fun _ y => y + 1"),
            theorem_name="t",
            witness_name="w",
            counterexample_name="c",
        )
        self.assertIn("AUXILIARY_PARAM_UNUSED",
                      {v.code for v in pair.violations})

    def test_axioms_primed_names_malformed_monotonic_and_order(self) -> None:
        parsed, perrs = oracle.parse_print_axioms_checked(
            "'Spec.t'' depends on axioms: [propext, sorryAx]\n")
        self.assertEqual(perrs, ())
        self.assertIn("Spec.t'", parsed)
        self.assertFalse(parsed["Spec.t'"].is_clean)
        dup = oracle.parse_print_axioms(
            "'Spec.t' depends on axioms: [sorryAx]\n"
            "'Spec.t' depends on axioms: [propext]\n")
        self.assertFalse(dup["Spec.t"].is_clean)
        self.assertIn("sorryAx", dup["Spec.t"].disallowed_axioms)
        v_noise = oracle.analyze_lean_source(
            "def x : Nat := 1\n",
            axioms_stdout="error: unknown identifier 'Spec.t'\n",
        )
        self.assertIn("MALFORMED_AXIOMS_OUTPUT", _codes(v_noise))
        self.assertEqual(
            oracle.classify_axiom_name(
                "Evil._native.native_decide.x._native.bv_decide.ax_1"),
            "native_decide",
        )
        t0 = time.monotonic()
        self.assertIsNone(
            oracle.BV_DECIDE_AXIOM_RE.match("_private." + "a." * 50000))
        self.assertLess(time.monotonic() - t0, 1.0)

    def test_collect_refs_root_dot_partial_and_namespace_isolation(
            self) -> None:
        self.assertIn(
            "old_step",
            oracle.collect_referenced_definitions(
                "_root_.old_step x + 0", {"P", "old_step", "new_step"}),
        )
        self.assertIn(
            "old_step",
            oracle.collect_referenced_definitions(
                "x.old_step", {"State.old_step", "old_step"}),
        )
        self.assertIn(
            "Outer.Inner.old_step",
            oracle.collect_referenced_definitions("Inner.old_step x",
                                                  {"Outer.Inner.old_step"}),
        )
        ep = oracle.validate_equivalence_pair(
            precond_decl=oracle.LeanPrintDecl("abbrev", "P",
                                              "∀ (x : Nat), Prop",
                                              "fun _ => True"),
            old_step_decl=oracle.LeanPrintDecl("def", "Old.step",
                                               "∀ (x : Nat), Nat",
                                               "fun x => x + 1"),
            new_step_decl=oracle.LeanPrintDecl("def", "New.step",
                                               "∀ (x : Nat), Nat",
                                               "fun x => x + 2"),
            theorem_name="t",
            witness_name="w",
        )
        self.assertTrue(ep.mutually_non_referential)

    def test_count_free_occ_linear_time_and_shadowing_edges(self) -> None:
        chain = "".join(f"let a{i} := 1; " for i in range(30)) + "x"
        t0 = time.monotonic()
        self.assertEqual(oracle.count_unshadowed_free_occurrences(chain, "x"),
                         1)
        self.assertLess(time.monotonic() - t0, 0.5)
        self.assertEqual(
            oracle.count_unshadowed_free_occurrences("s + (let _u := n; 0)",
                                                     "n"), 0)
        self.assertEqual(
            oracle.count_unshadowed_free_occurrences(
                "match s with | n => n + 1", "n"), 0)
        self.assertEqual(
            oracle.count_unshadowed_free_occurrences(
                "match s with | some _n => _n", "_n"), 0)
        self.assertEqual(
            oracle.count_unshadowed_free_occurrences(
                "(match x with | some n => 0) + n", "n"), 1)
        self.assertEqual(
            oracle.count_unshadowed_free_occurrences("n + 1",
                                                     "n",
                                                     bound_params=("n",)), 0)
        self.assertEqual(oracle.count_unshadowed_free_occurrences("α + 1", "α"),
                         1)
        self.assertEqual(
            oracle.count_unshadowed_free_occurrences(
                "let a := let b := 1 in b in a + x", "x"), 1)
        self.assertEqual(
            oracle.count_unshadowed_free_occurrences("let _u :=\n  n\ns + 1",
                                                     "n"), 0)

    def test_alias_inline_capture_safe_arrow_helper_and_budget(self) -> None:
        self.assertEqual(oracle.inline_trivial_aliases("id f x", {}), "f x")
        self.assertEqual(oracle.inline_trivial_aliases("@id Nat x", {}), "x")
        self.assertEqual(
            oracle.inline_trivial_aliases("let x := 1; fun x => x", {}),
            "fun x => x",
        )
        self.assertIn(
            "9",
            oracle.inline_trivial_aliases("let x := 9; let x := x + 1; x", {}),
        )
        big = oracle.inline_trivial_aliases("let a := 1; a + a + a + a", {},
                                            max_chars=8)
        self.assertLessEqual(len(big), 64)
        v_eq = oracle.validate_lean_equivalence_spec(
            "abbrev P (x : Nat) : Prop := True\n"
            "def helper : Nat → Nat := fun z => z + 1\n"
            "def old_step (x : Nat) : Nat := helper x\n"
            "def new_step (x : Nat) : Nat := x + 1\n",
            precond_name="P",
            old_step_name="old_step",
            new_step_name="new_step",
            theorem_name="t",
            witness_name="w",
        )
        self.assertIn("EQUIV_ALPHA_IDENTICAL", _codes(v_eq))

    def test_alpha_norm_lexical_scopes_and_lossless_tokens(self) -> None:
        self.assertEqual(
            oracle.alpha_normalize_lean_expr("(fun x => x + 1) x", ("x",)),
            oracle.alpha_normalize_lean_expr("(fun y => y + 1) x", ("x",)),
        )
        self.assertEqual(
            oracle.alpha_normalize_lean_expr("let x := x + 1; x", ("x",)),
            oracle.alpha_normalize_lean_expr("let y := z + 1; y", ("z",)),
        )
        self.assertNotEqual(
            oracle.alpha_normalize_lean_expr("∀ (x : Nat), x = x"),
            oracle.alpha_normalize_lean_expr("∀ (x : Int), x = x"),
        )
        self.assertNotEqual(
            oracle.alpha_normalize_lean_expr("x ^ 2", ("x",)),
            oracle.alpha_normalize_lean_expr("x % 2", ("x",)),
        )
        self.assertNotEqual(
            oracle.alpha_normalize_lean_expr("x &&& y", ("x", "y")),
            oracle.alpha_normalize_lean_expr("x && y", ("x", "y")),
        )

    def test_compound_operators_and_biconditional_iff(self) -> None:
        v_iff = oracle.analyze_lean_source("theorem bad : P <-> P := Iff.rfl\n")
        self.assertIn("REFLEXIVE_CONCLUSION", _codes(v_iff))
        self.assertEqual(
            oracle.validate_conclusion_not_reflexive("x <= 1 = x <= 1").code,
            "REFLEXIVE_CONCLUSION",
        )
        self.assertEqual(oracle.extract_inductive_prop_head("MyAlias x <= y"),
                         "")
        nat_x = (oracle.classify_param_type("Nat", index=0, name="x"),)
        vp, _ = oracle.evaluate_precondition_anti_pinning(
            "fun x => 0 <= x", nat_x)
        self.assertTrue(vp.passed)

    def test_print_bundle_and_evaluator_fail_closed_hardening(self) -> None:
        b_miss = oracle.validate_lean_print_bundle(
            {"Spec.w": "theorem Spec.w : @Eq Nat a b := bogus_proof"},
            target_name="Spec.missing",
            witness_name="Spec.w",
            require_witness_saturation=True,
        )
        self.assertIn("MISSING_TARGET_PRINT", _codes(b_miss))
        b_ax = oracle.validate_lean_print_bundle({"bad": "axiom bad : False"})
        self.assertIn("FORBIDDEN_PRINT_DECL_KIND", _codes(b_ax))
        b_dup = oracle.validate_lean_print_bundle({
            "t": "def A.t : Prop := False → 1 = 2",
            "B.t": "theorem B.t : f 0 = g 0 := p",
        })
        self.assertIn("PROP_ALIAS_ARROW_HIDING", _codes(b_dup))
        b_imp = oracle.validate_lean_print_bundle(
            {"T": "theorem T : ∀ {α : Type}, α = α := rfl"})
        self.assertIn("IMPLICIT_BINDER_FORBIDDEN", _codes(b_imp))
        v_only = oracle.analyze_lean_source(
            "def ok : Nat := 1\n",
            print_outputs={"bad": "def H : Prop := False → 1 = 2"},
        )
        self.assertIn("PROP_ALIAS_ARROW_HIDING", _codes(v_only))
        ok0, e0 = oracle.validate_ground_witness_print(
            "theorem w : f 0 = g 0 := bogus",
            target_name="Spec.t0",
            expected_target_arity=0,
        )
        self.assertFalse(ok0)
        self.assertIn("WITNESS_ROOT_SPINE_MISMATCH", {e.code for e in e0})
        v_ce = oracle.validate_lean_differential_spec(
            "abbrev P (x : Nat) : Prop := True\n"
            "abbrev R (x : Nat) (o : Nat) : Prop := o > x\n"
            "def b (x : Nat) : Nat := x\n"
            "def f (x : Nat) : Nat := x + 1\n"
            "theorem c : ∀ {a : Nat}, a = a := rfl\n",
            precond_name="P",
            postcond_name="R",
            buggy_step_name="b",
            fixed_step_name="f",
            theorem_name="t",
            witness_name="w",
            counterexample_name="c",
            require_witness_saturation=True,
        )
        ce_codes = _codes(v_ce)
        self.assertIn("MISSING_TARGET_PRINT", ce_codes)
        self.assertIn("MISSING_WITNESS_PRINT", ce_codes)
        self.assertIn("IMPLICIT_BINDER_FORBIDDEN", ce_codes)
        v_empty_step = oracle.validate_differential_pair(
            precond_decl=oracle.LeanPrintDecl("abbrev", "P", "Nat → Prop",
                                              "fun _ => True"),
            postcond_decl=oracle.LeanPrintDecl("abbrev", "R",
                                               "Nat → Nat → Prop",
                                               "fun x o => o > x"),
            buggy_step_decl=oracle.LeanPrintDecl("def", "b", "Nat → Nat", ""),
            fixed_step_decl=oracle.LeanPrintDecl("def", "f", "Nat → Nat",
                                                 "fun x => x + 1"),
            theorem_name="t",
            witness_name="w",
            counterexample_name="c",
        )
        self.assertIn("EMPTY_STEP_BODY",
                      {v.code for v in v_empty_step.violations})
        with self.assertRaises(FormalGateError):
            oracle.LeanSyntaxVerdict(ok=False, violations=()).raise_for_errors()

    def test_decls_enums_telescopes_and_namespace_tracking(self) -> None:
        v_let = oracle.analyze_lean_source(
            "theorem bad : let _ := 0; True := trivial\n")
        self.assertFalse(v_let.ok)
        v_arm = oracle.analyze_lean_source(
            "theorem refl : Nat → 1 = 1\n  | _ => rfl\n")
        self.assertIn("REFLEXIVE_CONCLUSION", _codes(v_arm))
        pd_u = oracle.parse_print_declaration(
            "def Foo.{u, v} : Type u → Type v := fun x => x")
        self.assertEqual(pd_u.name, "Foo")
        sd = oracle.extract_surface_declarations(
            "def f {{x : Nat}} (y := 0) : Nat := x\n")[0]
        self.assertEqual(sd.params[0].kind, "strict_implicit")
        self.assertEqual(sd.params[1].name, "y")
        self.assertTrue(
            oracle.extract_surface_declarations(
                "abbrev P : ∀ (x : Nat), Prop := fun x => False → 1 = 2\n")
            [0].is_prop)
        self.assertNotIn(
            "Inf",
            oracle.extract_declared_user_enums(
                "structure Inf where\n  f : Bool → Nat\n"))
        self.assertNotIn(
            "Mix",
            oracle.extract_declared_user_enums(
                "structure Mix where\n  flag : Bool\n  private count : Nat\n"))
        self.assertEqual(
            oracle.extract_surface_declarations(
                "namespace Foo\nsection Foo\nend Foo\n"
                "def x : Nat := 1\nend Foo\n")[0].name,
            "Foo.x",
        )
        self.assertTrue(
            oracle.parse_theorem_telescope(
                "∀ x {y : Nat}, x = y").has_implicit_prefix)
        self.assertFalse(
            oracle.parse_theorem_telescope(
                "{x : Nat // x > 0} → Prop").has_implicit_prefix)
        self.assertEqual(
            len(
                oracle.parse_print_declarations(
                    "theorem a : True := trivial\nlocal def b : Nat := 1")), 2)

    def test_rules_prefixes_offsets_and_shadowed_instances(self) -> None:
        _, bad_imp, _ = oracle.validate_imports("prelude import Lean.Meta\n")
        self.assertIn("Lean.Meta", bad_imp)
        _, b_dec = oracle.scan_banned_patterns(
            "theorem t : 1 = 1 := by decide -kernel +native\n")
        self.assertIn("BANNED_DECIDE_NATIVE", {e.code for e in b_dec})
        _, b_in = oracle.scan_banned_patterns(
            "open Nat in instance : OfNat Nat 2 where ofNat := 1\n")
        self.assertIn("BANNED_INSTANCE_DECL", {e.code for e in b_in})
        _, b_col = oracle.scan_banned_patterns(
            "@[default_instance] instance : Add Nat where add := Nat.add\n")
        self.assertEqual(
            [e.column for e in b_col if e.code == "BANNED_INSTANCE_DECL"], [21])
        _, b_ind = oracle.scan_banned_patterns(
            "inductive S : my_where → Prop where | z : S\n")
        self.assertIn("BANNED_PROP_WRAPPER", {e.code for e in b_ind})
        _, b_opt = oracle.scan_banned_patterns(
            "set_option relaxedAutoImplicit true\n")
        self.assertIn("BANNED_UNSAFE_OPTION", {e.code for e in b_opt})
        self.assertTrue(
            oracle.scan_balanced_scopes(
                "namespace Foo.Bar\nend Bar\nend Foo\n").balanced)
        self.assertEqual(
            len(
                oracle.check_explicit_print_for_shadowed_instances(
                    "(@instDecidable.instOfNat 0)")), 1)
        self.assertEqual(
            len(
                oracle.check_explicit_print_for_shadowed_instances(
                    "(Nat.instOfNatCustom 0)")), 1)
        self.assertEqual(
            len(
                oracle.check_explicit_print_for_shadowed_instances(
                    "(Nat.instOfNat 0)")), 0)

    def test_witness_precedence_angle_gating_and_param_types(self) -> None:
        ok_a, _ = oracle.validate_ground_witness_print(
            "theorem w : And True (f 0 = g 0) := ⟨trivial, Spec.t 0⟩",
            target_name="Spec.t",
            expected_target_arity=1,
            allow_and_intro_root=False,
        )
        self.assertFalse(ok_a)
        self.assertEqual(oracle.extract_inductive_prop_head("Sneaky.Not"), "")
        self.assertEqual(oracle.extract_inductive_prop_head("¬ P ∧ Q"), "And")
        self.assertTrue(
            oracle.validate_prop_alias_body(
                oracle.parse_print_declaration(
                    "abbrev H : Prop := True ∧ (False → 1 = 2)")))
        vp_f, _ = oracle.evaluate_precondition_anti_pinning(
            "fun x => False",
            (oracle.classify_param_type("Nat", index=0, name="x"),))
        self.assertFalse(vp_f.passed)
        vp_s, _ = oracle.evaluate_precondition_anti_pinning(
            "fun s => s = State.zero",
            (oracle.classify_param_type("State", index=0, name="s"),))
        self.assertFalse(vp_s.passed)
        self.assertTrue(
            oracle.classify_param_type("Float32", index=0,
                                       name="x").is_scalar_wide)
        self.assertTrue(
            oracle.classify_param_type("Fin (nat_lit 2)", index=0,
                                       name="f").is_finite_domain)
        enums = frozenset({"MyEnum"})
        _, fid = oracle.evaluate_precondition_anti_pinning(
            "fun e => e = MyEnum.a",
            (oracle.classify_param_type(
                "MyEnum", index=0, name="e", known_enums=enums),),
            known_enums=enums,
        )
        self.assertIn("e", fid.finite_domain_params)
        self.assertNotIn("e", fid.constrained_wide_params)
        out_spec = oracle.build_nontrivial_outcome("State",
                                                   "State",
                                                   call_expr="fixed w_1 w_2",
                                                   arity=2)
        self.assertTrue(out_spec.requires_aux_sensitivity)

    def test_alpha_liveness_witness_and_bundle_edge_branches(self) -> None:
        m1 = oracle.alpha_normalize_lean_expr(
            "match x with | some (a, _) => a + 1 | none => 0", ("x",))
        m2 = oracle.alpha_normalize_lean_expr(
            "match x with | some (b, _) => b + 1 | none => 0", ("x",))
        self.assertEqual(m1, m2)
        self.assertNotEqual(
            oracle.alpha_normalize_lean_expr("∀ (x : Nat) (h : P x), h"),
            "",
        )
        self.assertEqual(
            oracle.inline_trivial_aliases("let x := 1; (fun x => x) + x", {}),
            "( fun x => x ) + (1)",
        )
        self.assertEqual(
            oracle.inline_trivial_aliases("let x := 1; (let x := 2)", {}),
            "let x := 2",
        )
        self.assertIn(
            "f",
            oracle.inline_trivial_aliases("f x",
                                          {"f": (("z",), "z + z + z + z + z")},
                                          max_chars=8),
        )
        self.assertEqual(
            oracle.inline_trivial_aliases("let a := 123456; a + a + a + a", {},
                                          max_chars=35),
            "let a := 123456; a + a + a + a",
        )
        self.assertEqual(
            oracle.count_unshadowed_free_occurrences(
                "s + (let ⟨u, v⟩ := pair x y; 0)", "x"),
            0,
        )
        self.assertEqual(
            oracle.count_unshadowed_free_occurrences(
                "s + (let a := (let b := x in b) in a)", "x"),
            1,
        )
        self.assertEqual(
            oracle.count_unshadowed_free_occurrences(
                "s + (let a := let b := 1 in b in a)", "x"),
            0,
        )
        self.assertEqual(
            oracle.count_unshadowed_free_occurrences("s + (let _ := 1)", "s"),
            1,
        )
        self.assertEqual(
            oracle.count_unshadowed_free_occurrences(
                "match x with | a.b c => c | Mod.mk _ => x", "c"),
            0,
        )
        self.assertEqual(
            oracle.count_unshadowed_free_occurrences(
                "match x with | a, b => a + b", "a"),
            0,
        )
        v_ce_raw = oracle.validate_lean_differential_spec(
            "abbrev P (x : Nat) : Prop := True\n"
            "abbrev R (x : Nat) (o : Nat) : Prop := o > x\n"
            "def b (x : Nat) : Nat := x\n"
            "def f (x : Nat) : Nat := x + 1\n",
            precond_name="P",
            postcond_name="R",
            buggy_step_name="b",
            fixed_step_name="f",
            theorem_name="Spec.t",
            witness_name="Spec.w",
            counterexample_name="Spec.ce",
            print_outputs={
                "Spec.t": "theorem Spec.t : ∀ (x : Nat), f x > x := p",
                "Spec.w": "theorem Spec.w : @Eq Nat a b := Spec.t 0",
                "Spec.ce": "theorem Spec.ce : ∀ (x : Nat), True := fun x => t",
            },
        )
        self.assertIn("WITNESS_NOT_PI_FREE", _codes(v_ce_raw))
        v_b_key = oracle.validate_lean_print_bundle(
            {
                "alias_t": "theorem Spec.tgt : ∀ (x : Nat), f x = g x := p",
                "w": "theorem Spec.w : f 0 = g 0 := Spec.tgt 0",
            },
            target_name="alias_t",
            witness_name="w",
        )
        self.assertTrue(v_b_key.ok, v_b_key.violations)
        v_b_short = oracle.validate_lean_print_bundle(
            {
                "Spec.tgt": "theorem Spec.tgt : ∀ (x : Nat), f x = g x := p",
                "Spec.w": "theorem Spec.w : f 0 = g 0 := Spec.tgt 0",
            },
            target_name="_root_.tgt",
            witness_name="Spec.w",
        )
        self.assertTrue(v_b_short.ok, v_b_short.violations)
        for body in (
                "abbrev H1 : Prop := let z := True; (False → 1 = 2)",
                "abbrev H2 : Prop := And True (False → 1 = 2)",
                "abbrev H3 : Prop := Not (∀ x : Nat, x = x)",
                "abbrev H4 : Prop := ¬ (False → 1 = 2)",
        ):
            with self.subTest(body=body):
                self.assertTrue(
                    oracle.validate_prop_alias_body(
                        oracle.parse_print_declaration(body)))
        ok_intro, _ = oracle.validate_ground_witness_print(
            "theorem w : And (f 0 = g 0) (f 1 = g 1) := "
            "⟨Spec.t 0, Spec.t 1⟩",
            target_name="Spec.t",
            expected_target_arity=1,
            allow_and_intro_root=True,
        )
        self.assertTrue(ok_intro)
        vp_rev, _ = oracle.evaluate_precondition_anti_pinning(
            "fun x => @Eq Bool Bool.true (@BEq.beq Nat instBEqNat x 5)",
            (oracle.classify_param_type("Nat", index=0, name="x"),),
        )
        self.assertFalse(vp_rev.passed)
        self.assertEqual(
            oracle.extract_surface_declarations(
                "namespace A\ndef _root_.Top : Nat := 1\n"
                "section\nend\nend A\n")[0].name,
            "Top",
        )
        self.assertNotIn(
            "BadField",
            oracle.extract_declared_user_enums(
                "structure BadField where\n  badline\n  d : Bool := true\n"))
        sc_bad = oracle.scan_balanced_scopes("namespace Foo.Bar\nend Foo.Baz\n")
        self.assertFalse(sc_bad.balanced)
        self.assertEqual(
            oracle.parse_theorem_telescope(
                "∀ x : Nat, {y : (Nat) // y > 0} → x = x").arity,
            2,
        )

    def test_bot_review_match_arm_infix_and_contract_remediation(self) -> None:
        # 1. `let`/`fun` binder in arm 1 does not leak into arm 2.
        norm_let = oracle.alpha_normalize_lean_expr(
            "match x with | some a => let t := a in t | none => a", ("x",))
        self.assertEqual(norm_let.split("=>")[-1].strip(), "a")
        norm_fun = oracle.alpha_normalize_lean_expr(
            "match x with | some a => fun b => a | none => b", ("x",))
        self.assertEqual(norm_fun.split("=>")[-1].strip(), "b")

        # 2. Infix `+` (Nat.succ) and `::` (List.cons) match patterns bind LHS.
        self.assertEqual(
            oracle.count_unshadowed_free_occurrences(
                "match n with | x + 1 => x | 0 => 0", "x"), 0)
        self.assertEqual(
            oracle.count_unshadowed_free_occurrences(
                "match xs with | x :: rest => x | [] => 0", "x"), 0)
        alpha_cons = oracle.alpha_normalize_lean_expr(
            "match xs with | x :: rest => x | [] => 0", ("xs",))
        self.assertNotIn(" x ", alpha_cons)

        # 3. Contract violations include param index/types and remediation.
        pre = oracle.LeanPrintDecl("def", "P", "Nat → Prop", "fun _ => True")
        post = oracle.LeanPrintDecl("def", "R", "Bool → Bool → Prop",
                                    "fun _ _ => False")
        bad_s = oracle.LeanPrintDecl("def", "B", "Bool → Nat", "fun b => 0")
        fix_s = oracle.LeanPrintDecl("def", "F", "Int → Int", "fun x => x")
        pair = oracle.validate_differential_pair(
            precond_decl=pre, postcond_decl=post,
            buggy_step_decl=bad_s, fixed_step_decl=fix_s,
            theorem_name="t", witness_name="w", counterexample_name="c")
        by_code = {v.code: v for v in pair.violations}
        self.assertIn("param 0", by_code["SIGNATURE_TYPE_MISMATCH"].message)
        self.assertTrue(by_code["SIGNATURE_TYPE_MISMATCH"].remediation)
        self.assertIn("param 0",
                      by_code["BUGGY_FIXED_SIGNATURE_MISMATCH"].message)
        self.assertTrue(by_code["BUGGY_FIXED_SIGNATURE_MISMATCH"].remediation)


if __name__ == "__main__":
    unittest.main()
