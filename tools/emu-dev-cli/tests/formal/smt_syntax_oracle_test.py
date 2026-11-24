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
"""Unit tests covering the pure zero-I/O SMT-LIB2 syntax oracle modules."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
import unittest

from core.errors import FormalGateError
from lib.formal import smt_anti_pinning
from lib.formal import smt_ast
from lib.formal import smt_binders
from lib.formal import smt_closure
from lib.formal import smt_digest
from lib.formal import smt_equivalence
from lib.formal import smt_inline
from lib.formal import smt_lexer
from lib.formal import smt_normalize
from lib.formal import smt_queries
from lib.formal import smt_sexpr
from lib.formal import smt_spine
from lib.formal import smt_state_validator
from lib.formal import smt_subst
from lib.formal import smt_syntax_oracle as oracle
from lib.formal import smt_types

_VALID_BUGGY = """
(set-logic ALL)
(declare-const s Int)
(declare-const delta Int)
(declare-const s_next Int)
(define-fun valid_pre ((x Int)) Bool (>= x 0))
(define-fun helper_bug ((d Int)) Int (- 0 d))
(define-fun step ((cur Int) (d Int)) Int (+ cur (helper_bug d)))
(assert (valid_pre s))
(assert (> delta 0))
(assert (= s_next (step s delta)))
(check-sat)
(assert (not (> s_next s)))
(check-sat)
"""

_VALID_FIXED = """
(set-logic ALL)
(declare-const s Int)
(declare-const delta Int)
(declare-const s_next Int)
(define-fun valid_pre ((y Int)) Bool (>= y 0))
(define-fun helper_fix ((a Int) (b Int)) Int (+ a b))
(define-fun step ((cur Int) (d Int)) Int (helper_fix cur d))
(assert (> delta 0))
(assert (! (valid_pre s) :named pre_tag))
(assert (= (step s delta) s_next))
(check-sat)
(assert (not (> s_next s)))
(check-sat)
"""

_VALID_EQUIV_DIRECT = """
(set-logic ALL)
(declare-const a Int)
(declare-const b Int)
(define-fun old_step ((x Int) (y Int)) Int (ite (> x y) (+ x y) (+ y x)))
(define-fun new_step ((p Int) (q Int)) Int (+ q p))
(check-sat)
(assert (distinct (old_step a b) (new_step a b)))
(check-sat)
"""

_VALID_EQUIV_BOUND = """
(set-logic ALL)
(declare-const a Int)
(declare-const b Int)
(declare-const out_old Int)
(declare-const out_new Int)
(define-fun old_step ((x Int) (y Int)) Int (ite (> x y) (+ x y) (+ y x)))
(define-fun new_step ((p Int) (q Int)) Int (+ q p))
(assert (= out_old (old_step a b)))
(assert (= out_new (new_step a b)))
(check-sat)
(assert (not (= out_old out_new)))
(check-sat)
"""


class SmtLexerAndSexprTest(unittest.TestCase):
    """Tests SMT-LIB2 §3.1 lexing, quoted symbol stripping, and rendering."""

    def test_pure_zero_io_markers_set_on_all_oracle_modules(self) -> None:
        for mod in (
                smt_sexpr,
                smt_lexer,
                smt_types,
                smt_ast,
                smt_binders,
                smt_closure,
                smt_inline,
                smt_normalize,
                smt_digest,
                smt_anti_pinning,
                smt_queries,
                smt_spine,
                smt_equivalence,
                smt_state_validator,
                smt_subst,
                oracle,
        ):
            self.assertTrue(getattr(mod, "__PURE_ZERO_IO__", False), mod)
            self.assertEqual(
                getattr(mod, "__FORBIDDEN_DOTTED_IMPORTS__", ()),
                ("lib.formal.toolchains",),
            )

    def test_string_doubled_quotes_and_backslash_is_not_escape(self) -> None:
        # SMT-LIB2 §3.1: `\` inside "..." does NOT escape the closing quote.
        src = '(assert (= s "\\"))\n(reset)\n(assert (= t "a""b"))\n'
        cmds = oracle.parse_smtlib2(src)
        self.assertEqual(len(cmds), 3)
        self.assertEqual(oracle.symbol_name(cmds[1].items[0]), "reset")
        self.assertEqual(cmds[0].items[1].items[2].value, "\\")
        self.assertEqual(cmds[2].items[1].items[2].value, 'a"b')
        self.assertEqual(oracle.format_smt_string('a"b'), '"a""b"')
        # Multi-line string updates line/col cleanly.
        ml = oracle.parse_smtlib2('(assert (= s "line1\nline2"))')
        self.assertEqual(ml[0].items[1].items[2].value, "line1\nline2")

    def test_quoted_symbol_bars_stripped_and_backslash_rejected(self) -> None:
        src = ("(|reset-assertions|)\n"
               "(declare-const |has space| Int)\n"
               "(declare-const |multi\nline| Int)\n"
               "(declare-const |测试_🚀_é| Int)\n"
               "(declare-const || Int)\n")
        cmds = oracle.parse_smtlib2(src)
        self.assertEqual(cmds[0].items[0].value, "reset-assertions")
        self.assertTrue(cmds[0].items[0].is_quoted_symbol)
        self.assertEqual(cmds[1].items[1].value, "has space")
        self.assertEqual(cmds[2].items[1].value, "multi\nline")
        self.assertEqual(cmds[3].items[1].value, "测试_🚀_é")
        self.assertEqual(cmds[4].items[1].value, "")
        self.assertEqual(oracle.format_smt_symbol("has space"), "|has space|")
        self.assertEqual(oracle.format_smt_symbol("测试_🚀_é"), "|测试_🚀_é|")
        self.assertEqual(oracle.format_smt_symbol(""), "||")
        # SMT-LIB 2.6 §3.1: `|` and `\` are forbidden inside quoted symbols.
        for bad_q in (
                "(declare-const |a\\|b| Int)",
                "(declare-const |a\\b| Int)",
                "(declare-const |a\\| (reset) ;| Int)",
        ):
            with self.subTest(bad_q=bad_q):
                with self.assertRaisesRegex(FormalGateError,
                                            r"backslash is forbidden"):
                    oracle.parse_smtlib2(bad_q, label="q.smt2")
        with self.assertRaisesRegex(FormalGateError,
                                    r"cannot contain '\\\\' or '\|'"):
            oracle.format_smt_symbol("a|b")
        with self.assertRaisesRegex(FormalGateError,
                                    r"cannot contain '\\\\' or '\|'"):
            oracle.format_smt_symbol("c\\d")
        self.assertTrue(oracle.is_simple_symbol("foo_1+"))
        self.assertFalse(oracle.is_simple_symbol("1abc"))
        self.assertFalse(oracle.is_simple_symbol("has space"))
        self.assertFalse(oracle.is_simple_symbol("[p0]"))

    def test_literals_comments_and_roundtrip_render(self) -> None:
        src = ("; leading comment\n"
               "(assert (= 42 42)) ; eol comment\n"
               "(assert (= 3.14 3.14))\n"
               "(assert (= #x0A #b1010))\n"
               "(assert (! true :named p1 :pattern ((f x)) :flag extra))\n"
               "; trailing comment without newline")
        cmds = oracle.parse_smtlib2(src)
        self.assertEqual(cmds[0].items[1].items[1].kind, "numeral")
        self.assertEqual(cmds[1].items[1].items[1].kind, "decimal")
        self.assertEqual(cmds[2].items[1].items[1].value, "#x0a")
        self.assertEqual(cmds[2].items[1].items[2].value, "#b1010")
        rendered = oracle.render_sexpr(cmds[2])
        self.assertEqual(rendered, "(assert (= #x0a #b1010))")
        self.assertEqual(
            oracle.render_sexpr(oracle.parse_smtlib2('(echo "x""y")')[0]),
            '(echo "x""y")')
        stripped = oracle.strip_named_annotations(cmds[3].items[1])
        self.assertNotIn(":named", oracle.render_sexpr(stripped))
        self.assertIn(":pattern", oracle.render_sexpr(stripped))
        self.assertIn(":flag", oracle.render_sexpr(stripped))
        simple_named = oracle.parse_smtlib2(
            "(assert (! (> x 0) :named tag))")[0]
        self.assertEqual(oracle.sexpr_signature(simple_named.items[1]),
                         "(> x 0)")
        self.assertIsNone(oracle.symbol_name(simple_named))
        self.assertIn("x", oracle.collect_raw_symbols(simple_named))
        self.assertFalse(
            oracle.expr_contains_symbol(simple_named.items[1], "tag"))
        trailing_kw = oracle.parse_smtlib2("(assert (! x :flag))")[0]
        self.assertEqual(
            oracle.render_sexpr(
                oracle.strip_named_annotations(trailing_kw.items[1])),
            "(! x :flag)",
        )
        raw_attr = oracle.parse_smtlib2("(assert (! x bare_attr))")[0]
        self.assertEqual(
            oracle.render_sexpr(
                oracle.strip_named_annotations(raw_attr.items[1])),
            "(! x bare_attr)",
        )

    def test_lexer_rejects_malformed_inputs(self) -> None:
        bad_cases = (
            ('("unterminated', r"unterminated string literal"),
            ("(|unterminated", r"unterminated \|\.\.\.\| quoted symbol"),
            ("(|bad\\", r"backslash is forbidden"),
            ("(#", r"incomplete '#' bit-vector literal"),
            ("(#z)", r"unsupported literal prefix '#z'"),
            ("(#x)", r"empty '#x' hexadecimal literal"),
            ("(#b)", r"empty '#b' binary literal"),
            ("(#xGG)", r"empty '#x' hexadecimal literal"),
            ("(#b02)", r"invalid character '2' in binary literal"),
            ("(:)", r"bare ':' keyword token"),
            ("(1.)", r"missing fractional digits"),
            ("(1.2a)", r"invalid trailing char 'a' in decimal literal"),
            ("(12abc)", r"invalid trailing char 'a' in numeral literal"),
            ("(0\u00b2)", r"unexpected character|invalid trailing char"),
            ("(0.5\u0660)", r"unexpected character|invalid trailing char"),
            ("(x", r"unterminated '\(' S-expression"),
            (")", r"unexpected closing '\)'"),
            ("()", r"empty top-level command"),
            ("((a) b)", r"top-level command head must be a symbol"),
            ("bare_atom", r"unexpected top-level atom 'bare_atom'"),
            ("([invalid])", r"unexpected character"),
            ("(check-sat)\x00", r"NUL byte"),
        )
        for bad, pat in bad_cases:
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(FormalGateError, pat):
                    oracle.parse_smtlib2(bad, label="bad.smt2")
        # Depth guard (#12): rejects excessive nesting and bad `max_depth`.
        deep = "(check-sat) (assert " + "(not " * 300 + "true" + ")" * 300 + ")"
        with self.assertRaisesRegex(FormalGateError,
                                    r"nesting exceeds max depth"):
            oracle.parse_smtlib2(deep, label="deep.smt2")
        with self.assertRaisesRegex(FormalGateError, r"max_depth must be"):
            oracle.parse_smtlib2("(check-sat)", max_depth=0)
        with self.assertRaisesRegex(FormalGateError, r"max_depth must be"):
            oracle.parse_smtlib2("(check-sat)",
                                 max_depth=True)  # type: ignore[arg-type]


class SmtAstAllowlistTest(unittest.TestCase):
    """Tests `extract_parsed_script`, `ALLOWED_SMT_TOP_COMMANDS`, datatypes."""

    def test_rejects_unallowlisted_and_quoted_commands(self) -> None:
        banned = (
            '(echo "unsat")',
            "(|echo| \"unsat\")",
            "(eval (+ 1 1))",
            "(simplify 1)",
            "(get-value (x))",
            "(get-model)",
            "(set-option :print-success true)",
            "(reset)",
            "(|reset-assertions|)",
            "(push 1)",
            "(|push| 1)",
            "(pop 1)",
            "(define-fun-rec f ((n Int)) Int n)",
            "(|define-fun-rec| f ((n Int)) Int n)",
            "(define-funs-rec ((f ((n Int)) Int)) (n))",
            "(check-sat-assuming (false))",
            "(check-sat-using smt)",
            "(exit)",
        )
        for cmd in banned:
            with self.subTest(cmd=cmd):
                src = f"{cmd}\n(check-sat)\n(assert false)\n(check-sat)\n"
                with self.assertRaisesRegex(
                        FormalGateError, r"outside ALLOWED_SMT_TOP_COMMANDS"):
                    oracle.extract_parsed_script(src, label="bad.smt2")

    def test_check_sat_cardinality_and_placement(self) -> None:
        bad_scripts = (
            ("(check-sat)", r"exact total \(check-sat\) count == 2"),
            ("(check-sat extra)\n(assert false)\n(check-sat)",
             r"\(check-sat\) takes 0 arguments"),
            ("(check-sat)\n(check-sat)\n(check-sat)",
             r"exact total \(check-sat\) count == 2"),
            ("(check-sat)\n(check-sat)",
             r"literally 1 top-level \(assert \.\.\.\)"),
            ("(check-sat)\n(assert true)\n(assert false)\n(check-sat)",
             r"literally 1 top-level \(assert \.\.\.\)"),
            ("(check-sat)\n(declare-const x Int)\n(check-sat)",
             r"sole command between \(check-sat\) #1 and #2 must be"),
            ("(check-sat)\n(assert false)\n(check-sat)\n(assert true)",
             r"trailing command\(s\) after \(check-sat\) #2"),
            ("(check-sat)\n(assert)\n(check-sat)",
             r"sole command between \(check-sat\) #1 and #2 must be"),
        )
        for src, pat in bad_scripts:
            with self.subTest(src=src):
                with self.assertRaisesRegex(FormalGateError, pat):
                    oracle.extract_parsed_script(src)

    def test_declarations_datatypes_and_error_paths(self) -> None:
        good = """
        (set-logic ALL)
        (declare-sort Raw 0)
        (define-sort MyFlag () Bool)
        (declare-datatype Color ((Red) (Green) (Blue)))
        (declare-datatypes ((Pair 2) (Opt 0))
          ((par (X Y) ((mk_pair (fst X) (snd Y))))
           ((None) (Some (val Int)))))
        (declare-fun z () Int)
        (declare-const y Int)
        (check-sat)
        (assert false)
        (check-sat)
        """
        script = oracle.extract_parsed_script(good)
        self.assertEqual(script.logic, "ALL")
        self.assertEqual(script.enum_datatype_names, frozenset({"Color"}))
        self.assertEqual(
            script.declared_nullary_constructors,
            frozenset({"Red", "Green", "Blue", "None"}),
        )
        self.assertEqual(script.constructor_arities["mk_pair"], 2)
        self.assertEqual(script.constructor_arities["Some"], 1)
        self.assertEqual(script.selector_names, frozenset({"fst", "snd",
                                                           "val"}))
        self.assertEqual(script.zero_arity_decls["z"].sort_str, "Int")
        # Deep-frozen checks on MappingProxyType and dataclass.
        with self.assertRaises(TypeError):
            script.constructor_arities["x"] = 1  # type: ignore[index]
        with self.assertRaises(FrozenInstanceError):
            script.logic = "LIA"  # type: ignore[misc]

        bad_decls = (
            ("(set-logic ALL)\n(set-logic LIA)", r"duplicate \(set-logic"),
            ("(set-logic)", r"expects 1 logic name"),
            ("(set-logic 123)", r"expected symbol for logic name"),
            ("(declare-sort S)", r"expects name and arity"),
            ("(declare-sort S bad)", r"arity must be a"),
            ("(declare-sort S 0)\n(declare-sort S 0)", r"duplicate sort"),
            ("(define-sort S 1 Int)", r"expects name, params, and sort"),
            ("(define-sort S (0) Int)", r"expected symbol for sort parameter"),
            ("(define-sort S () Int)\n(define-sort S () Int)",
             r"duplicate sort"),
            ("(declare-datatype D)", r"expects name and body"),
            ("(declare-datatype D bad)", r"malformed datatype declaration"),
            ("(declare-datatype D ())", r"malformed datatype declaration"),
            ("(declare-datatype D (par (X)))", r"malformed \(par"),
            ("(declare-datatype D (par (X) ()))",
             r"must declare >= 1 constructor"),
            ("(declare-datatype D (atom))",
             r"constructor must be parenthesized"),
            ("(declare-datatype D ((C bad)))", r"malformed selector"),
            ("(declare-datatype D ((C (s Int))))\n(declare-datatype D ((E)))",
             r"duplicate sort"),
            ("(declare-datatype A ((Dup)))\n(declare-datatype B ((Dup)))",
             r"duplicate constructor name 'Dup'"),
            ("(declare-datatypes A B)", r"expects two lists"),
            ("(declare-datatypes () ())", r"list length mismatch"),
            ("(declare-datatypes ((A 0)) ())", r"list length mismatch"),
            ("(declare-datatypes (bad) (((C))))",
             r"sort entry must be \(Name arity\)"),
            ("(declare-datatypes ((A x)) (((C))))", r"arity must be a"),
            (f"(declare-datatypes ((A {'9' * 5000})) (((C))))",
             r"arity numeral exceeds 9 digits"),
            ("(declare-const x)", r"expects name and sort"),
            ("(declare-const x Int)\n(declare-const x Int)",
             r"duplicate symbol declaration 'x'"),
            ("(declare-fun f (Int) Int)", r"only 0-arity declarations"),
            ("(declare-fun f bad Int)", r"expects name, \(\), return sort"),
            ("(define-fun f ((x Int)) Int)", r"expects name, params, return"),
            ("(define-fun f bad Int 0)", r"parameter list must be"),
            ("(define-fun f (bad) Int 0)",
             r"malformed parameter in define-fun"),
            ("(define-fun f ((x Int) (x Int)) Int x)", r"duplicate .*param"),
            ("(assert a b)", r"expects exactly 1 term"),
        )
        for decl, pat in bad_decls:
            with self.subTest(decl=decl):
                with self.assertRaisesRegex(FormalGateError, pat):
                    oracle.extract_parsed_script(
                        f"{decl}\n(check-sat)\n(assert false)\n(check-sat)")


class SmtClosureAndNormalizeTest(unittest.TestCase):
    """Tests lexical binders, `(match ...)`, inlining, and alpha-norm."""

    def test_match_pattern_binders_and_shadowing(self) -> None:
        nullary = frozenset({"None", "Red"})
        arities = {"None": 0, "Some": 1, "Pair": 2}
        # Valid bare nullary vs catch-all vs constructor args.
        self.assertEqual(
            oracle.extract_match_pattern_vars(smt_sexpr.make_symbol("None"),
                                              nullary, arities), ())
        self.assertEqual(
            oracle.extract_match_pattern_vars(smt_sexpr.make_symbol("other"),
                                              nullary, arities), ("other",))
        pat_some = oracle.parse_smtlib2("(Some v)")[0]
        self.assertEqual(
            oracle.extract_match_pattern_vars(pat_some, nullary, arities),
            ("v",))
        pat_null_arg = oracle.parse_smtlib2("(Some None)")[0]
        self.assertEqual(
            oracle.extract_match_pattern_vars(pat_null_arg, nullary, arities),
            ("None",))
        self.assertEqual(
            oracle.extract_match_pattern_vars(smt_sexpr.make_symbol("_"),
                                              nullary, arities), ())
        self.assertEqual(
            oracle.extract_match_pattern_vars(
                oracle.parse_smtlib2("(Pair _ _)")[0], nullary, arities), ())
        self.assertEqual(
            oracle.extract_match_pattern_vars(
                oracle.parse_smtlib2("(Pair _ x)")[0], nullary, arities),
            ("x",))
        # Errors: non-symbol atom, empty, wrong arity, dup var, non-sym var.
        for bad_pat, pat in (
            (smt_lexer.SmtAtom("numeral", "1", "1", 1,
                               1), r"atom must be a symbol"),
            (smt_lexer.SmtList((), 1, 1), r"empty match pattern"),
            (smt_lexer.SmtList((smt_lexer.SmtAtom("numeral", "1", "1", 1, 1),),
                               1, 1), r"head must be a symbol"),
            (oracle.parse_smtlib2("(Some a b)")[0],
             r"expects 1 arg\(s\), got 2"),
            (oracle.parse_smtlib2("(Pair a a)")[0],
             r"duplicate match pattern variable 'a'"),
            (oracle.parse_smtlib2("(Some 1)")[0],
             r"variable in 'Some' must be a symbol"),
        ):
            with self.assertRaisesRegex(FormalGateError, pat):
                oracle.extract_match_pattern_vars(bad_pat, nullary, arities)

    def test_collect_free_symbols_binders_and_malformed_errors(self) -> None:
        expr = oracle.parse_smtlib2(
            "(match o ((None k) ((Some k) (+ k m)) (other other)))")[0]
        free = oracle.collect_free_symbols(
            expr,
            nullary_ctors=frozenset({"None"}),
            ctor_arities={
                "None": 0,
                "Some": 1
            },
        )
        self.assertEqual(free, frozenset({"o", "k", "+", "m"}))
        # Shadowed by catch-all or constructor pattern or let/forall/exists.
        shadow_match = oracle.parse_smtlib2(
            "(match o ((None 0) ((Some k) k)))")[0]
        self.assertFalse(
            oracle.has_free_param_occurrence(shadow_match,
                                             "k",
                                             nullary_ctors=frozenset({"None"}),
                                             ctor_arities={
                                                 "None": 0,
                                                 "Some": 1
                                             }))
        shadow_catch = oracle.parse_smtlib2("(match o ((None 0) (k k)))")[0]
        self.assertFalse(
            oracle.has_free_param_occurrence(shadow_catch,
                                             "k",
                                             nullary_ctors=frozenset({"None"})))
        shadow_let = oracle.parse_smtlib2("(let ((k 0)) k)")[0]
        self.assertFalse(oracle.has_free_param_occurrence(shadow_let, "k"))
        let_rhs = oracle.parse_smtlib2("(let ((k k)) 0)")[0]
        self.assertTrue(oracle.has_free_param_occurrence(let_rhs, "k"))
        shadow_q = oracle.parse_smtlib2("(forall ((k Int)) (> k 0))")[0]
        self.assertFalse(oracle.has_free_param_occurrence(shadow_q, "k"))
        idx_and_as = oracle.parse_smtlib2(
            "(and ((_ is Some) o) (= (as nil L) o) (! 0 :named k))")[0]
        self.assertFalse(oracle.has_free_param_occurrence(idx_and_as, "k"))
        self.assertIn("nil", oracle.collect_free_symbols(idx_and_as))
        # Malformed binder shapes fail closed.
        for bad, pat in (
            ("(let bad x)", r"let bindings must be a list"),
            ("(let ((x 1) (x 2)) x)", r"duplicate let binder 'x'"),
            ("(let ((1 2)) x)", r"let binder name must be a symbol"),
            ("(let (bad) x)", r"malformed \(var expr\) in let"),
            ("(let ((x 1)))", r"malformed \(let \.\.\.\)"),
            ("(forall () true)", r"binder list must be non-empty"),
            ("(forall ((x Int) (x Int)) true)", r"duplicate forall binder 'x'"),
            ("(forall ((1 Int)) true)", r"forall binder must be a symbol"),
            ("(forall (bad) true)", r"malformed binder in forall"),
            ("(forall ((x Int)))", r"malformed \(forall \.\.\.\)"),
            ("(match o)", r"malformed \(match \.\.\.\)"),
            ("(match o ())", r"non-empty case list"),
            ("(match o (bad))", r"malformed match case arm"),
        ):
            with self.subTest(bad=bad):
                node = oracle.parse_smtlib2(bad)[0]
                with self.assertRaisesRegex(FormalGateError, pat):
                    oracle.collect_free_symbols(node)

    def test_clone_rename_symbols_respects_scopes(self) -> None:
        expr = oracle.parse_smtlib2("(and (let ((x (+ x 1))) (= x y))"
                                    " (forall ((y Int)) (> y x))"
                                    " (match o ((None x) ((Some x) (+ x y))))"
                                    " ((_ is Some) (as x Int))"
                                    " (! y :pattern ((f y))"
                                    " :no-pattern (g x)))")[0]
        rw = oracle.clone_rename_symbols(
            expr,
            {
                "x": "x__a",
                "y": "y__a",
                "o": "o__a"
            },
            nullary_ctors=frozenset({"None"}),
            ctor_arities={
                "None": 0,
                "Some": 1
            },
        )
        text = oracle.render_sexpr(rw)
        self.assertIn("(let ((x (+ x__a 1))) (= x y__a))", text)
        self.assertIn("(forall ((y Int)) (> y x__a))", text)
        self.assertIn("(None x__a)", text)
        self.assertIn("((Some x) (+ x y__a))", text)
        self.assertIn("(as x__a Int)", text)
        # #9: `:pattern` and `:no-pattern` attribute terms ARE rewritten!
        self.assertIn("(! y__a :pattern ((f y__a)) :no-pattern (g x__a))", text)
        # #9: Capture-avoiding alpha-rename when binder collides with target!
        cap_let = oracle.parse_smtlib2("(let ((y 1)) (+ x y))")[0]
        rw_let = oracle.render_sexpr(
            oracle.clone_rename_symbols(cap_let, {"x": "y"}))
        self.assertIn("(__cl_1 1)", rw_let)
        self.assertIn("(+ y __cl_1)", rw_let)
        cap_q = oracle.parse_smtlib2("(forall ((y Int)) (> x y))")[0]
        rw_q = oracle.render_sexpr(
            oracle.clone_rename_symbols(cap_q, {"x": "y"}))
        self.assertIn("(__cl_1 Int)", rw_q)
        self.assertIn("(> y __cl_1)", rw_q)
        cap_m = oracle.parse_smtlib2("(match o (((Some y) (+ x y))))")[0]
        rw_m = oracle.render_sexpr(
            oracle.clone_rename_symbols(
                cap_m,
                {"x": "y"},
                ctor_arities={"Some": 1},
            ))
        self.assertIn("((Some __cl_1) (+ y __cl_1))", rw_m)
        cap_catch = oracle.parse_smtlib2("(match o ((y (+ x y))))")[0]
        rw_catch = oracle.render_sexpr(
            oracle.clone_rename_symbols(cap_catch, {"x": "y"}))
        self.assertIn("(__cl_1 (+ y __cl_1))", rw_catch)

    def test_assert_closed_pure_define_funs_and_recursion(self) -> None:
        # Global capture directly in step_fn and transitively via helper.
        cap_direct = """
        (declare-const secret Int)
        (define-fun step ((x Int)) Int (+ x secret))
        (check-sat)
        (assert false)
        (check-sat)
        """
        with self.assertRaisesRegex(FormalGateError,
                                    r"captures free global.*secret"):
            oracle.assert_closed_pure_define_funs(
                oracle.extract_parsed_script(cap_direct), ("step",))
        cap_trans = """
        (declare-const secret Int)
        (define-fun h () Int secret)
        (define-fun step ((x Int)) Int (+ x h))
        (check-sat)
        (assert false)
        (check-sat)
        """
        with self.assertRaisesRegex(FormalGateError,
                                    r"captures free global.*secret"):
            oracle.assert_closed_pure_define_funs(
                oracle.extract_parsed_script(cap_trans), ("step",))
        self_rec = """
        (define-fun step ((x Int)) Int (step x))
        (check-sat)
        (assert false)
        (check-sat)
        """
        with self.assertRaisesRegex(FormalGateError,
                                    r"references self/later define-fun 'step'"):
            oracle.assert_closed_pure_define_funs(
                oracle.extract_parsed_script(self_rec), ("step",))
        # Parameter shadowing same name as global is valid and closed.
        shadow_ok = """
        (declare-datatype Opt ((None) (Some (v Int))))
        (declare-const x Int)
        (declare-const other Int)
        (define-fun step ((x Opt)) Int (match x ((None 0) (other 1))))
        (check-sat)
        (assert false)
        (check-sat)
        """
        closed = oracle.assert_closed_pure_define_funs(
            oracle.extract_parsed_script(shadow_ok), ("step",))
        self.assertEqual(closed, frozenset({"step"}))

    def test_alpha_normalize_and_capture_avoiding_inline(self) -> None:
        e1 = oracle.parse_smtlib2(
            "(let ((a 1)) (forall ((q Int)) (match o "
            "((None (+ a q)) ((Some w) (+ w x)) (z z)))))")[0]
        e2 = oracle.parse_smtlib2(
            "(let ((b 1)) (forall ((r Int)) (match o "
            "((None (+ b r)) ((Some u) (+ u y)) (k k)))))")[0]
        n1 = oracle.alpha_normalize_expr(e1,
                                         param_order=("x",),
                                         nullary_ctors=frozenset({"None"}))
        n2 = oracle.alpha_normalize_expr(e2,
                                         param_order=("y",),
                                         nullary_ctors=frozenset({"None"}))
        self.assertEqual(n1, n2)
        # Special atoms inside alpha-norm: string, as, indexed, empty list.
        special = oracle.parse_smtlib2('(and "hi" (_ bv1 8) (as x Int))')[0]
        self.assertIn('"hi"', oracle.alpha_normalize_expr(special))
        self.assertEqual(
            oracle.alpha_normalize_expr(smt_lexer.SmtList((), 1, 1)), "()")
        # Capture avoidance on `let`, `forall`, and `match` during inlining.
        script = oracle.extract_parsed_script("""
        (declare-datatype Opt ((None) (Some (val Int))))
        (define-fun zero_c () Int 5)
        (define-fun wrap_let ((a Int)) Int (let ((x 1)) (+ x a)))
        (define-fun wrap_q ((a Int)) Bool (forall ((x Int)) (> (+ x a) 0)))
        (define-fun wrap_m ((o Opt) (a Int)) Int
          (match o ((None a) ((Some x) (+ x a)))))
        (define-fun wrap_catch ((o Opt) (a Int)) Int
          (match o ((x (+ a 1)))))
        (check-sat)
        (assert false)
        (check-sat)
        """)
        in_let = oracle.inline_trivial_aliases(
            oracle.parse_smtlib2("(wrap_let x)")[0], script.define_funs)
        self.assertEqual(oracle.render_sexpr(in_let), "(+ 1 x)")
        in_q = oracle.inline_trivial_aliases(
            oracle.parse_smtlib2("(wrap_q x)")[0], script.define_funs)
        self.assertIn("x", oracle.render_sexpr(in_q))
        self.assertIn("__in_", oracle.render_sexpr(in_q))
        in_m = oracle.inline_trivial_aliases(
            oracle.parse_smtlib2("(wrap_m o x)")[0],
            script.define_funs,
            nullary_ctors=frozenset({"None"}),
            ctor_arities={
                "None": 0,
                "Some": 1
            },
        )
        self.assertIn("__in_", oracle.render_sexpr(in_m))
        in_c = oracle.inline_trivial_aliases(
            oracle.parse_smtlib2("(wrap_catch o x)")[0],
            script.define_funs,
            nullary_ctors=frozenset({"None"}),
        )
        self.assertIn("__in_", oracle.render_sexpr(in_c))
        in_z = oracle.inline_trivial_aliases(smt_sexpr.make_symbol("zero_c"),
                                             script.define_funs)
        self.assertEqual(oracle.render_sexpr(in_z), "5")
        # Multi-use compound let is kept intact; budget limit halts expansion.
        multi = oracle.parse_smtlib2("(let ((t (+ a 1))) (+ t t))")[0]
        self.assertIn(
            "let", oracle.render_sexpr(oracle.inline_trivial_aliases(multi,
                                                                     {})))
        self.assertEqual(
            oracle.render_sexpr(
                oracle.inline_trivial_aliases(multi, {}, max_nodes=0)),
            oracle.render_sexpr(multi),
        )
        # Exercise remaining binder/empty-list edge branches cleanly.
        empty = smt_lexer.SmtList((), 1, 1)
        self.assertEqual(oracle.collect_free_symbols(empty), frozenset())
        ann_keep = oracle.parse_smtlib2("(! x :pattern ((f x)))")[0]
        # #9: `:pattern` trigger symbols are scanned as free occurrences.
        self.assertEqual(oracle.collect_free_symbols(ann_keep),
                         frozenset({"f", "x"}))
        self.assertEqual(oracle.clone_rename_symbols(empty, {"x": "y"}), empty)
        self.assertEqual(
            oracle.alpha_normalize_expr(
                oracle.parse_smtlib2("(match o (((Some None) 1)))")[0],
                nullary_ctors=frozenset({"None"}),
                ctor_arities={
                    "None": 0,
                    "Some": 1
                },
            ),
            "(match o (((Some [m0]) 1)))",
        )
        self.assertEqual(
            oracle.alpha_normalize_expr(
                oracle.parse_smtlib2("(match o (((Pair _ _) 1)))")[0],
                nullary_ctors=frozenset({"None"}),
                ctor_arities={"Pair": 2},
            ),
            "(match o (((Pair _ _) 1)))",
        )
        # Unused / single-use let inside compound terms via public inliner API.
        compound_let = oracle.parse_smtlib2(
            "(let ((x (+ a 1)) (dead (+ b 2)))"
            " (and (_ bv1 8) (as x Int) (let ((a 0)) a)"
            " (forall ((q Int)) (> q 0))"
            " (match o ((None 0) ((Some w) w)))))")[0]
        inlined_compound = oracle.render_sexpr(
            oracle.inline_trivial_aliases(
                compound_let,
                {},
                nullary_ctors=frozenset({"None"}),
                ctor_arities={
                    "None": 0,
                    "Some": 1
                },
            ))
        self.assertNotIn("dead", inlined_compound)
        self.assertIn("(as (+ a 1) Int)", inlined_compound)
        # Non-colliding binders & empty/indexed expressions during inlining.
        wrap_plain = oracle.extract_parsed_script("""
        (declare-datatype Opt ((None) (Some (v Int))))
        (define-fun h_mix ((a Int) (o Opt)) Int
          (let ((t (+ a 1)))
            (+ (ite (forall ((q Int)) (> q t)) 1 0)
               (match o ((None (_ bv0 1)) ((Some w) (+ w a)))))))
        (check-sat) (assert false) (check-sat)
        """)
        in_mix = oracle.inline_trivial_aliases(
            oracle.parse_smtlib2("(h_mix z o)")[0],
            wrap_plain.define_funs,
            nullary_ctors=frozenset({"None"}),
            ctor_arities={
                "None": 0,
                "Some": 1
            },
        )
        self.assertIn("z", oracle.render_sexpr(in_mix))
        # Tight budget (#4): substitution finishes without leaking callee `a`.
        in_budget = oracle.render_sexpr(
            oracle.inline_trivial_aliases(
                oracle.parse_smtlib2("(wrap_let z)")[0],
                script.define_funs,
                max_nodes=2,
            ))
        self.assertEqual(in_budget, "(let ((x 1)) (+ x z))")
        self.assertEqual(oracle.inline_trivial_aliases(empty, {}), empty)
        bv_const = oracle.parse_smtlib2("(_ bv7 8)")[0]
        self.assertEqual(oracle.inline_trivial_aliases(bv_const, {}), bv_const)
        self.assertEqual(
            oracle.render_sexpr(
                oracle.inline_trivial_aliases(
                    smt_lexer.SmtList(
                        (smt_sexpr.make_symbol("let"),
                         smt_lexer.SmtList((smt_lexer.SmtList(
                             (smt_sexpr.make_symbol("t"),
                              smt_sexpr.make_symbol("x")), 0, 0),), 0,
                                           0), empty), 0, 0), {})),
            "()",
        )
        # Non-list / parametric sort checks via public progress helper.
        self.assertIsNone(
            smt_spine.match_inequality_pair(smt_sexpr.make_symbol("x")))
        par_script = oracle.extract_parsed_script("""
        (declare-datatypes ((Pair 2)) ((par (X Y) ((mk (f X) (s Y))))))
        (declare-const x Int)
        (declare-const r (Pair Int Int))
        (define-fun step ((v Int)) (Pair Int Int) (mk v v))
        (assert (not (> x 0)))
        (assert (= r (step x)))
        (check-sat) (assert (= r r)) (check-sat)
        """)
        self.assertIsNone(
            oracle.build_progress_outcome_expr(
                smt_sexpr.make_symbol("r"),
                oracle.parse_smtlib2("(Pair Int Int)")[0],
                smt_sexpr.make_symbol("x"),
                smt_sexpr.make_symbol("Int"),
                par_script,
            ))
        # Non-pinning `(not (> x 0))` returns None without raising.
        self.assertIsNone(
            oracle.check_precondition_anti_pinning(
                par_script, (par_script.pre_assertions[0].items[1],), ("x",)))


class SmtDifferentialAndQueriesTest(unittest.TestCase):
    """Tests `validate_smt_script`, `validate_differential_pair`, and queries."""

    def test_valid_differential_pair_parity_and_queries(self) -> None:
        pair = oracle.SmtDifferentialPair(
            buggy_source=_VALID_BUGGY,
            fixed_source=_VALID_FIXED,
            step_fn="step",
            post_state_var="s_next",
        )
        verdict = oracle.validate_differential_pair(pair)
        self.assertEqual(verdict.fixed.mode, oracle.MODE_STATE_TRANSITION)
        self.assertEqual(verdict.fixed.root_call_args, ("s", "delta"))
        self.assertTrue(verdict.has_domain_restriction)
        self.assertFalse(verdict.is_constant_state_reset)
        self.assertEqual(verdict.fixed.private_helper_names,
                         frozenset({"helper_fix"}))
        self.assertEqual(verdict.buggy.private_helper_names,
                         frozenset({"helper_bug"}))
        self.assertEqual(verdict.fixed.shared_helper_names,
                         frozenset({"valid_pre"}))
        self.assertEqual(set(verdict.fixed.sensitivity_queries), {"cur", "d"})
        self.assertEqual(set(verdict.fixed.cardinality_queries), {"cur", "d"})
        for q in (*verdict.fixed.sensitivity_queries.values(),
                  *verdict.fixed.cardinality_queries.values()):
            self.assertTrue(q.startswith("(set-logic ALL)\n"))
            self.assertNotIn(":named", q)
            self.assertEqual(q.count("(check-sat)"), 1)
        # Immutability check on verdict maps.
        with self.assertRaises(TypeError):
            verdict.fixed.sensitivity_queries["cur"] = ""  # type: ignore[index]

    def test_declare_const_vs_declare_fun_zero_arity_parity(self) -> None:
        alt_fixed = _VALID_FIXED.replace("(declare-const s Int)",
                                         "(declare-fun s () Int)")
        verdict = oracle.validate_differential_pair(
            oracle.SmtDifferentialPair(_VALID_BUGGY, alt_fixed, "step",
                                       "s_next"))
        self.assertEqual(verdict.buggy.environment_digest,
                         verdict.fixed.environment_digest)

    def test_cross_file_digest_rejects_every_drift(self) -> None:
        muts = (
            ("extra_decl",
             _VALID_FIXED.replace(
                 "(declare-const s_next Int)",
                 "(declare-const s_next Int)\n(declare-const extra Int)"),
             r"environment digest mismatch on: .*declarations"),
            ("strengthen_pre",
             _VALID_FIXED.replace("(assert (> delta 0))",
                                  "(assert (> delta 10))"),
             r"environment digest mismatch on: .*pre_assertions"),
            ("weaken_inv",
             _VALID_FIXED.replace("(assert (not (> s_next s)))",
                                  "(assert (not (>= s_next s)))"),
             r"environment digest mismatch on: .*negated_invariant"),
            ("mutate_shared_helper",
             _VALID_FIXED.replace("(>= y 0)", "(>= y 100)"),
             r"environment digest mismatch on: .*shared_helpers"),
            ("swap_call_args",
             _VALID_FIXED.replace("(step s delta)", "(step delta s)"),
             r"environment digest mismatch on: .*root_call_args"),
            ("logic_diff",
             _VALID_FIXED.replace("(set-logic ALL)", "(set-logic LIA)"),
             r"environment digest mismatch on: .*declarations"),
            ("identical_step", _VALID_BUGGY,
             r"alpha-equivalent after helper/alias expansion"),
        )
        for name, bad_fixed, pat in muts:
            with self.subTest(name=name):
                with self.assertRaisesRegex(FormalGateError, pat):
                    oracle.validate_differential_pair(
                        oracle.SmtDifferentialPair(_VALID_BUGGY, bad_fixed,
                                                   "step", "s_next"))
        # Direct sha256 tampering fails `assert_shared_differential_smt_env`.
        d1 = oracle.SmtEnvironmentDigest((), (), ("s",), "false", sha256="aaa")
        d2 = oracle.SmtEnvironmentDigest((), (), ("s",), "false", sha256="bbb")
        with self.assertRaisesRegex(FormalGateError, r"mismatch on: sha256"):
            oracle.assert_shared_differential_smt_env(d1, d2)

    def test_buggy_may_omit_auxiliary_param(self) -> None:
        buggy = """
        (set-logic ALL)
        (declare-const s Int)
        (declare-const guard Int)
        (declare-const r Int)
        (define-fun step ((cur Int) (g Int)) Int cur)
        (assert (= r (step s guard)))
        (check-sat)
        (assert (not (> r s)))
        (check-sat)
        """
        fixed = buggy.replace("Int cur)", "Int (+ cur g))")
        verdict = oracle.validate_differential_pair(
            oracle.SmtDifferentialPair(buggy, fixed, "step", "r"))
        self.assertFalse(verdict.has_domain_restriction)

    def test_constant_state_reset_tagging_and_buggy_requirement(self) -> None:
        buggy = """
        (set-logic ALL)
        (declare-datatype St ((Idle) (Busy)))
        (declare-const st St)
        (declare-const st_next St)
        (define-fun reset ((cur St)) St cur)
        (assert (distinct st Idle))
        (assert (= st_next (reset st)))
        (check-sat)
        (assert (not (= st_next Idle)))
        (check-sat)
        """
        fixed = buggy.replace("St cur)", "St Idle)")
        # Fails without allow_constant_state_reset=True.
        with self.assertRaisesRegex(FormalGateError,
                                    r"no unshadowed free occurrence"):
            oracle.validate_differential_pair(
                oracle.SmtDifferentialPair(buggy, fixed, "reset", "st_next"))
        # Passes with allow_constant_state_reset=True.
        v = oracle.validate_differential_pair(
            oracle.SmtDifferentialPair(buggy,
                                       fixed,
                                       "reset",
                                       "st_next",
                                       allow_constant_state_reset=True))
        self.assertTrue(v.is_constant_state_reset)
        self.assertIsNotNone(v.fixed.progress_query)
        self.assertIsNotNone(v.buggy_sensitivity_query)
        self.assertEqual(dict(v.fixed.sensitivity_queries), {})
        # Fails when Buggy ALSO ignores `param_0` (bare or dead `let` bind).
        for bad_buggy in (
                buggy.replace("St cur)", "St Busy)"),
                buggy.replace("St cur)", "St (let ((_u cur)) Busy))"),
        ):
            with self.assertRaisesRegex(FormalGateError,
                                        r"constant-state-reset proof requires"):
                oracle.validate_differential_pair(
                    oracle.SmtDifferentialPair(bad_buggy,
                                               fixed,
                                               "reset",
                                               "st_next",
                                               allow_constant_state_reset=True))

    def test_spine_and_occurrence_rejections(self) -> None:
        base_err_cases = (
            ("missing_step", """
             (declare-const s Int) (declare-const r Int)
             (check-sat) (assert (not (= r 0))) (check-sat)""",
             r"missing target \(define-fun step"),
            ("zero_param_step", """
             (declare-const r Int) (define-fun step () Int 1)
             (assert (= r step)) (check-sat) (assert (= r 0)) (check-sat)""",
             r"must declare >= 1 parameter"),
            ("missing_post", """
             (declare-const s Int) (define-fun step ((x Int)) Int (+ x 1))
             (check-sat) (assert false) (check-sat)""",
             r"missing 0-arity post-state symbol 'r'"),
            ("post_sort_mismatch", """
             (declare-const s Int) (declare-const r Bool)
             (define-fun step ((x Int)) Int (+ x 1))
             (assert (= r (step s))) (check-sat) (assert r) (check-sat)""",
             r"sort 'Bool' mismatches 'step' return sort 'Int'"),
            ("no_root_binding", """
             (declare-const s Int) (declare-const r Int)
             (define-fun step ((x Int)) Int (+ x 1))
             (check-sat) (assert (= r 0)) (check-sat)""",
             r"literally 1 pre-#1 root binding"),
            ("two_root_bindings", """
             (declare-const s Int) (declare-const r Int)
             (define-fun step ((x Int)) Int (+ x 1))
             (assert (= r (step s))) (assert (= r (step s)))
             (check-sat) (assert (= r 0)) (check-sat)""",
             r"literally 1 pre-#1 root binding.*found 2"),
            ("wrong_arity_call", """
             (declare-const s Int) (declare-const r Int)
             (define-fun step ((x Int) (y Int)) Int (+ x y))
             (assert (= r (step s))) (check-sat) (assert (= r 0)) (check-sat)""",
             r"root call to 'step' has 1 arg\(s\), expected 2"),
            ("compound_arg", """
             (declare-const s Int) (declare-const r Int)
             (define-fun step ((x Int)) Int (+ x 1))
             (assert (= r (step (+ s 1))))
             (check-sat) (assert (= r 0)) (check-sat)""",
             r"must be a bare 0-arity declared symbol"),
            ("arg_aliases_post", """
             (declare-const r Int)
             (define-fun step ((x Int)) Int (+ x 1))
             (assert (= r (step r)))
             (check-sat) (assert (= r 0)) (check-sat)""",
             r"aliases an output binding variable"),
            ("undeclared_arg", """
             (declare-const r Int)
             (define-fun step ((x Int)) Int (+ x 1))
             (assert (= r (step ghost)))
             (check-sat) (assert (= r 0)) (check-sat)""",
             r"not a declared 0-arity constant"),
            ("arg_sort_mismatch", """
             (declare-const b Bool) (declare-const r Int)
             (define-fun step ((x Int)) Int (+ x 1))
             (assert (= r (step b)))
             (check-sat) (assert (= r 0)) (check-sat)""",
             r"has sort 'Bool', expected 'Int'"),
            ("diagonal_aliasing", """
             (declare-const s Int) (declare-const r Int)
             (define-fun step ((x Int) (y Int)) Int (+ x y))
             (assert (= r (step s s)))
             (check-sat) (assert (= r 0)) (check-sat)""",
             r"duplicate aliased arguments"),
            ("extra_post_pre", """
             (declare-const s Int) (declare-const r Int)
             (define-fun step ((x Int)) Int (+ x 1))
             (assert (> r 0)) (assert (= r (step s)))
             (check-sat) (assert (= r 0)) (check-sat)""",
             r"post_state_var 'r' may not appear free in any pre-#1"),
            ("extra_step_pre", """
             (declare-const s Int) (declare-const r Int)
             (define-fun step ((x Int)) Int (+ x 1))
             (assert (> (step s) 0)) (assert (= r (step s)))
             (check-sat) (assert (= r 0)) (check-sat)""",
             r"step_fn 'step' may not appear free in any pre-#1"),
            ("step_in_other_fun", """
             (declare-const s Int) (declare-const r Int)
             (define-fun step ((x Int)) Int (+ x 1))
             (define-fun leak ((x Int)) Int (step x))
             (assert (= r (step s)))
             (check-sat) (assert (= r 0)) (check-sat)""",
             r"step_fn 'step' must not appear free inside define-fun 'leak'"),
            ("post_in_other_fun", """
             (declare-const s Int) (declare-const r Int)
             (define-fun step ((x Int)) Int (+ x 1))
             (define-fun leak ((x Int)) Int (+ x r))
             (assert (= r (step s)))
             (check-sat) (assert (= r 0)) (check-sat)""",
             r"post_state_var 'r' must not appear free inside define-fun"),
            ("step_in_post_assert", """
             (declare-const s Int) (declare-const r Int)
             (define-fun step ((x Int)) Int (+ x 1))
             (assert (= r (step s)))
             (check-sat) (assert (not (= r (step s)))) (check-sat)""",
             r"step_fn 'step' must not appear free in post-#1"),
            ("post_missing_post_var", """
             (declare-const s Int) (declare-const r Int)
             (define-fun step ((x Int)) Int (+ x 1))
             (assert (= r (step s)))
             (check-sat) (assert false) (check-sat)""",
             r"post_state_var 'r' must appear free in post-#1"),
            ("post_shadowed_post_var", """
             (declare-const s Int) (declare-const r Int)
             (define-fun step ((x Int)) Int (+ x 1))
             (assert (= r (step s)))
             (check-sat) (assert (let ((r 0)) (> r 1))) (check-sat)""",
             r"post_state_var 'r' must appear free in post-#1"),
        )
        for name, src, pat in base_err_cases:
            with self.subTest(name=name):
                with self.assertRaisesRegex(FormalGateError, pat):
                    oracle.validate_smt_script(src,
                                               step_fn="step",
                                               post_state_var="r")

    def test_anti_pinning_domain_fidelity_and_success_ctor(self) -> None:
        pins = (
            "(assert (= x 5))",
            "(assert (= 5 x))",
            "(assert (= (- x 5) 0))",
            "(assert (= (- 5 x) 0))",
            "(assert (= (+ x 2) 7))",
            "(assert (not (distinct x 5)))",
            "(assert (and (> x 0) (= x 5)))",
            "(assert (or (= x 1) (= x 2)))",
            "(assert (or (= x 1) (or (= x 2) (= x 3))))",
        )
        for pin in pins:
            src = f"""
            (declare-const x Int)
            (declare-const r Int)
            (define-fun step ((v Int)) Int (+ v 1))
            {pin}
            (assert (= r (step x)))
            (check-sat)
            (assert (not (> r 0)))
            (check-sat)
            """
            with self.subTest(pin=pin):
                with self.assertRaisesRegex(FormalGateError,
                                            r"pins scalar input 'x'") as cm:
                    oracle.validate_smt_script(src,
                                               step_fn="step",
                                               post_state_var="r")
                self.assertIn("line", cm.exception.details)
                self.assertIn("col", cm.exception.details)
                self.assertNotIn("ALLOWED_SMT_TOP_COMMANDS",
                                 cm.exception.remediation or "")
        # Decomposition `(= x (+ c1 c2))` is allowed + `x__a` collision-safe!
        decomp = """
        (declare-const x Int)
        (declare-const x__a Int)
        (declare-const c1 Int)
        (declare-const c2 Int)
        (declare-const r Int)
        (define-fun pre_cap () Bool (>= x 0))
        (define-fun step ((v Int)) Int (+ v 1))
        (assert (and true true))
        (assert pre_cap)
        (assert (= x (+ c1 c2)))
        (assert (= r (step x)))
        (check-sat)
        (assert (not (> r 0)))
        (check-sat)
        """
        vd = oracle.validate_smt_script(decomp,
                                        step_fn="step",
                                        post_state_var="r")
        self.assertIn("x__a_1", vd.sensitivity_queries["v"])
        self.assertIn("pre_cap__a", vd.sensitivity_queries["v"])
        # Domain restriction tags for `Bool`, `(_ BitVec 1)`, `define-sort`.
        flags = """
        (define-sort Flag () Bool)
        (declare-datatype Mode ((A) (B)))
        (declare-const f Flag)
        (declare-const b (_ BitVec 1))
        (declare-const m Mode)
        (declare-const r Int)
        (define-fun step ((pf Flag) (pb (_ BitVec 1)) (pm Mode)) Int
          (ite (and pf (= pb #b1) (= pm A)) 1 0))
        (assert true)
        (assert (= r (step f b m)))
        (check-sat)
        (assert (not (>= r 0)))
        (check-sat)
        """
        vf = oracle.validate_smt_script(flags,
                                        step_fn="step",
                                        post_state_var="r")
        self.assertTrue(vf.has_domain_restriction)
        self.assertEqual(vf.cardinality_queries, {})
        self.assertIn("bool_param:pf", vf.domain_restriction_reasons)
        self.assertIn("narrow_bitvec_param:pb", vf.domain_restriction_reasons)
        self.assertIn("enum_param:pm:Mode", vf.domain_restriction_reasons)
        # Explicit / auto `success_ctor` handling and validation errors.
        opt_src = """
        (declare-datatype Res ((Fail) (Some (val Int))))
        (declare-const x Int)
        (declare-const r Res)
        (define-fun step ((v Int)) Res (Some v))
        (assert (= r (step x)))
        (check-sat)
        (assert (not ((_ is Some) r)))
        (check-sat)
        """
        vopt = oracle.validate_smt_script(opt_src,
                                          step_fn="step",
                                          post_state_var="r",
                                          success_ctor="Some")
        # #8: IsProgressOutcome lives in standalone `progress_query`.
        self.assertIsNotNone(vopt.progress_query)
        self.assertIn("(_ is Some)", vopt.progress_query or "")
        self.assertNotIn("(_ is Some)", vopt.sensitivity_queries["v"])
        vauto = oracle.validate_smt_script(opt_src,
                                           step_fn="step",
                                           post_state_var="r")
        self.assertIsNotNone(vauto.progress_query)
        self.assertIn("(_ is Some)", vauto.progress_query or "")
        with self.assertRaisesRegex(
                FormalGateError, r"success_ctor 'Bogus' is not a constructor"):
            oracle.validate_smt_script(opt_src,
                                       step_fn="step",
                                       post_state_var="r",
                                       success_ctor="Bogus")
        with self.assertRaisesRegex(FormalGateError,
                                    r"requires a datatype return sort"):
            oracle.validate_smt_script(_VALID_FIXED,
                                       step_fn="step",
                                       post_state_var="s_next",
                                       success_ctor="Some")
        # Parameterless non-sensitivity call validates success_ctor too.
        v_nosens = oracle.validate_smt_script(opt_src,
                                              step_fn="step",
                                              post_state_var="r",
                                              success_ctor="Some",
                                              require_param_sensitivity=False)
        self.assertEqual(dict(v_nosens.sensitivity_queries), {})
        self.assertIsNone(v_nosens.progress_query)


class SmtEquivalenceContractTest(unittest.TestCase):
    """Tests `validate_equivalence_script` (`EquivalenceSoundnessContract`)."""

    def test_valid_direct_and_bound_equivalence(self) -> None:
        v_dir = oracle.validate_equivalence_script(_VALID_EQUIV_DIRECT)
        self.assertEqual(v_dir.mode, oracle.MODE_EQUIVALENCE)
        self.assertEqual(v_dir.root_call_args, ("a", "b"))
        self.assertFalse(v_dir.has_domain_restriction)
        self.assertEqual(set(v_dir.sensitivity_queries), {"p", "q"})
        # Reversed order (new_step vs old_step) also accepted.
        rev = _VALID_EQUIV_DIRECT.replace(
            "(distinct (old_step a b) (new_step a b))",
            "(not (= (new_step a b) (old_step a b)))",
        )
        self.assertEqual(
            oracle.validate_equivalence_script(rev).root_call_args, ("a", "b"))
        # Bound variable form.
        v_bnd = oracle.validate_equivalence_script(_VALID_EQUIV_BOUND,
                                                   old_post_var="out_old",
                                                   new_post_var="out_new")
        self.assertEqual(v_bnd.old_post_var, "out_old")
        self.assertEqual(v_bnd.new_post_var, "out_new")
        self.assertEqual(v_bnd.root_call_args, ("a", "b"))

    def test_equivalence_rejects_cheats_and_bad_args(self) -> None:
        with self.assertRaisesRegex(FormalGateError, r"must be distinct names"):
            oracle.validate_equivalence_script(_VALID_EQUIV_DIRECT,
                                               old_step_fn="s",
                                               new_step_fn="s")
        with self.assertRaisesRegex(FormalGateError,
                                    r"must both be set or both be None"):
            oracle.validate_equivalence_script(_VALID_EQUIV_DIRECT,
                                               old_post_var="out_old")
        with self.assertRaisesRegex(FormalGateError, r"must be distinct\."):
            oracle.validate_equivalence_script(_VALID_EQUIV_BOUND,
                                               old_post_var="out_old",
                                               new_post_var="out_old")
        cheats = (
            ("pre_tautology", """
             (declare-const x Int)
             (define-fun old_step ((v Int)) Int (+ v 0))
             (define-fun new_step ((v Int)) Int (* v 999))
             (assert (= (old_step x) (new_step x)))
             (check-sat)
             (assert (distinct (old_step x) (new_step x)))
             (check-sat)""", r"may not appear free in pre-#1 assertion"),
            ("alpha_copy", """
             (declare-const a Int)
             (define-fun old_step ((x Int)) Int (+ x 1))
             (define-fun new_step ((y Int)) Int (+ y 1))
             (check-sat)
             (assert (distinct (old_step a) (new_step a)))
             (check-sat)""", r"alpha-equivalent after trivial alias/helper"),
            ("alias_let_copy", """
             (declare-const a Int)
             (define-fun old_step ((x Int)) Int (+ x 1))
             (define-fun new_step ((y Int)) Int (let ((t y)) (+ t 1)))
             (check-sat)
             (assert (distinct (old_step a) (new_step a)))
             (check-sat)""", r"alpha-equivalent after trivial alias/helper"),
            ("alias_helper_copy", """
             (declare-const a Int)
             (define-fun h ((z Int)) Int (+ z 1))
             (define-fun old_step ((x Int)) Int (h x))
             (define-fun new_step ((y Int)) Int (+ y 1))
             (check-sat)
             (assert (distinct (old_step a) (new_step a)))
             (check-sat)""", r"alpha-equivalent after trivial alias/helper"),
            ("cross_reference", """
             (declare-const a Int)
             (define-fun old_step ((x Int)) Int (+ x 1))
             (define-fun new_step ((y Int)) Int (old_step y))
             (check-sat)
             (assert (distinct (old_step a) (new_step a)))
             (check-sat)""", r"mutual/cross reference between"),
            ("sig_mismatch", """
             (declare-const a Int)
             (define-fun old_step ((x Int)) Int x)
             (define-fun new_step ((x Bool)) Int 0)
             (check-sat)
             (assert (distinct (old_step a) (new_step a)))
             (check-sat)""", r"signature mismatch:"),
            ("missing_target", """
             (declare-const a Int)
             (define-fun old_step ((x Int)) Int (+ x 1))
             (check-sat) (assert false) (check-sat)""",
             r"missing target \(define-fun new_step"),
            ("zero_param", """
             (define-fun old_step () Int 1)
             (define-fun new_step () Int (+ 0 1))
             (check-sat) (assert (distinct old_step new_step)) (check-sat)""",
             r"must declare >= 1 parameter"),
            ("bad_post_shape", """
             (declare-const a Int)
             (define-fun old_step ((x Int)) Int (+ x 1))
             (define-fun new_step ((x Int)) Int (+ 1 x))
             (check-sat) (assert (= (old_step a) (new_step a))) (check-sat)""",
             r"must be \(distinct ...\) or \(not \(= ...\)\)"),
            ("wrong_post_calls", """
             (declare-const a Int)
             (define-fun old_step ((x Int)) Int (+ x 1))
             (define-fun new_step ((x Int)) Int (+ 1 x))
             (check-sat) (assert (distinct a 0)) (check-sat)""",
             r"must compare \(old_step"),
            ("arg_mismatch", """
             (declare-const a Int) (declare-const b Int)
             (define-fun old_step ((x Int)) Int (+ x 1))
             (define-fun new_step ((x Int)) Int (+ 1 x))
             (check-sat)
             (assert (distinct (old_step a) (new_step b)))
             (check-sat)""", r"differ from new_step args"),
            ("unused_new_param", """
             (declare-const a Int) (declare-const b Int)
             (define-fun old_step ((x Int) (y Int)) Int (+ x y))
             (define-fun new_step ((x Int) (y Int)) Int (+ x 1))
             (check-sat)
             (assert (distinct (old_step a b) (new_step a b)))
             (check-sat)""", r"no unshadowed free occurrence"),
        )
        for name, src, pat in cheats:
            with self.subTest(name=name):
                with self.assertRaisesRegex(FormalGateError, pat):
                    oracle.validate_equivalence_script(src)
        # Bound spine error checks.
        for bad_b, pat in (
            (_VALID_EQUIV_BOUND.replace("(declare-const out_new Int)",
                                        ""), r"missing new_post_var 'out_new'"),
            (_VALID_EQUIV_BOUND.replace("(declare-const out_new Int)",
                                        "(declare-const out_new Bool)"),
             r"sort 'Bool' mismatches"),
            (_VALID_EQUIV_BOUND.replace("(assert (= out_new (new_step a b)))",
                                        ""),
             r"literally 1 pre-#1 root binding"),
            (_VALID_EQUIV_BOUND.replace("(new_step a b)", "(new_step b a)"),
             r"must match new_step|differ from"),
            (_VALID_EQUIV_BOUND.replace("(not (= out_old out_new))",
                                        "(not (= a b))"),
             r"must compare 'out_old' and 'out_new'"),
        ):
            with self.assertRaisesRegex(FormalGateError, pat):
                oracle.validate_equivalence_script(bad_b,
                                                   old_post_var="out_old",
                                                   new_post_var="out_new")
        # Constrained cardinality query generated on equivalence proof.
        with_pre = _VALID_EQUIV_DIRECT.replace(
            "(check-sat)\n(assert (distinct",
            "(assert (>= a 0))\n(check-sat)\n(assert (distinct",
        )
        vp = oracle.validate_equivalence_script(with_pre)
        self.assertTrue(vp.has_domain_restriction)
        self.assertEqual(vp.constrained_cardinality_params, ("p",))
        self.assertIn("p", vp.cardinality_queries)


class SmtQaRegressionTest(unittest.TestCase):
    """Adversarial regression tests covering QA findings #1-#26."""

    def test_named_alias_hijacking_and_malformed_rejected(self) -> None:
        # #1: Referenced `:named` alias across assertions is forbidden.
        bug = """
        (set-logic ALL)
        (declare-const s Int)
        (declare-const s_next Int)
        (define-fun step ((cur Int)) Int (+ cur 1))
        (assert (or (! true :named flag) false))
        (assert (= s_next (step s)))
        (check-sat)
        (assert (and flag (> s_next s)))
        (check-sat)
        """
        with self.assertRaisesRegex(FormalGateError,
                                    r"referenced ':named' label.*'flag'"):
            oracle.validate_smt_script(bug,
                                       step_fn="step",
                                       post_state_var="s_next")
        # #1: Malformed `:named` (missing label, non-symbol, dup, decl clash).
        bad_named = (
            ("(assert (! true :named))", r"missing label symbol"),
            ("(assert (! true :named 123))", r"must be a symbol atom"),
            ("(assert (and (! true :named t) (! false :named t)))",
             r"duplicate ':named' label 't'"),
            ("(declare-const dup Int)\n(assert (! true :named dup))",
             r"collide with declared symbols"),
        )
        for stmt, pat in bad_named:
            src = f"{stmt}\n(check-sat)\n(assert false)\n(check-sat)"
            with self.subTest(stmt=stmt):
                with self.assertRaisesRegex(FormalGateError, pat):
                    oracle.extract_parsed_script(src, label="n.smt2")
        # #1: `:named` forbidden inside root binding assertion (state & equiv).
        root_named = """
        (declare-const s Int)
        (declare-const r Int)
        (define-fun step ((cur Int)) Int (+ cur 1))
        (assert (! (= r (step s)) :named root_lbl))
        (check-sat)
        (assert (not (> r s)))
        (check-sat)
        """
        with self.assertRaisesRegex(FormalGateError,
                                    r"':named' annotation is forbidden inside"):
            oracle.validate_smt_script(root_named,
                                       step_fn="step",
                                       post_state_var="r")
        eq_root_named = _VALID_EQUIV_BOUND.replace(
            "(assert (= out_old (old_step a b)))",
            "(assert (= (! out_old :named alias_o) (old_step a b)))",
        )
        with self.assertRaisesRegex(FormalGateError,
                                    r"':named' annotation is forbidden inside"):
            oracle.validate_equivalence_script(eq_root_named,
                                               old_post_var="out_old",
                                               new_post_var="out_new")
        eq_post_named = _VALID_EQUIV_DIRECT.replace(
            "(distinct (old_step a b) (new_step a b))",
            "(! (distinct (old_step a b) (new_step a b)) :named goal)",
        )
        with self.assertRaisesRegex(FormalGateError,
                                    r"':named' annotation is forbidden inside"):
            oracle.validate_equivalence_script(eq_post_named)

    def test_alpha_norm_bound_placeholders_disjoint_from_dollar_symbols(
            self) -> None:
        # #2: Free `$l0`/`$p0`/`$q0`/`$m0` must NOT collide with binders!
        bug = """
        (set-logic ALL)
        (declare-const $l0 Int)
        (declare-const s Int)
        (declare-const s_next Int)
        (define-fun step ((cur Int)) Int (+ cur 1))
        (assert (= s_next (step s)))
        (check-sat)
        (assert (and (distinct s_next 0) (let ((z 0)) (distinct z $l0))))
        (check-sat)
        """
        fix = """
        (set-logic ALL)
        (declare-const $l0 Int)
        (declare-const s Int)
        (declare-const s_next Int)
        (define-fun step ((cur Int)) Int (+ cur (+ 1 0)))
        (assert (= s_next (step s)))
        (check-sat)
        (assert (and (distinct s_next 0) (let ((z 0)) (distinct z z))))
        (check-sat)
        """
        with self.assertRaisesRegex(
                FormalGateError,
                r"environment digest mismatch on: .*negated_invariant"):
            oracle.validate_differential_pair(
                oracle.SmtDifferentialPair(bug, fix, "step", "s_next"))
        # Also verify direct symbol `[l0]` quotes to `|[l0]|` vs bare `[l0]`.
        n_free = oracle.alpha_normalize_expr(
            oracle.parse_smtlib2("(let ((z 0)) (distinct z |[l0]|))")[0])
        n_bound = oracle.alpha_normalize_expr(
            oracle.parse_smtlib2("(let ((z 0)) (distinct z z))")[0])
        self.assertNotEqual(n_free, n_bound)
        # Disjointness for `$p0`, `$q0`, `$m0`.
        self.assertNotEqual(
            oracle.alpha_normalize_expr(oracle.parse_smtlib2("(+ $p0 x)")[0],
                                        param_order=("x",)),
            oracle.alpha_normalize_expr(oracle.parse_smtlib2("(+ x x)")[0],
                                        param_order=("x",)),
        )
        self.assertNotEqual(
            oracle.alpha_normalize_expr(
                oracle.parse_smtlib2("(forall ((y Int)) (= y $q0))")[0]),
            oracle.alpha_normalize_expr(
                oracle.parse_smtlib2("(forall ((y Int)) (= y y))")[0]),
        )
        self.assertNotEqual(
            oracle.alpha_normalize_expr(
                oracle.parse_smtlib2("(match o ((y (= y $m0))))")[0]),
            oracle.alpha_normalize_expr(
                oracle.parse_smtlib2("(match o ((y (= y y))))")[0]),
        )

    def test_capturing_zero_arity_define_fun_anti_pinning_and_cardinality(
            self) -> None:
        # #3: Wrapped disjunctive pin `(or (= a 0) (= a 1))` caught syntactically.
        pin_wrap = """
        (set-logic ALL)
        (declare-const a Int)
        (define-fun old_step ((x Int)) Int (+ (* x x) 1))
        (define-fun new_step ((x Int)) Int (+ x 1))
        (define-fun ok_domain () Bool (or (= a 0) (= a 1)))
        (assert ok_domain)
        (check-sat)
        (assert (distinct (old_step a) (new_step a)))
        (check-sat)
        """
        with self.assertRaisesRegex(FormalGateError, r"pins scalar input 'a'"):
            oracle.validate_equivalence_script(pin_wrap)
        # #3: Range inside 0-arity helper forces 4-copy cardinality query!
        range_wrap = """
        (set-logic ALL)
        (declare-const a Int)
        (define-fun old_step ((x Int)) Int (+ x 1))
        (define-fun new_step ((y Int)) Int (+ 1 y))
        (define-fun ok_domain () Bool (and (<= 0 a) (<= a 2)))
        (assert ok_domain)
        (check-sat)
        (assert (distinct (old_step a) (new_step a)))
        (check-sat)
        """
        v = oracle.validate_equivalence_script(range_wrap)
        self.assertEqual(v.constrained_cardinality_params, ("y",))
        self.assertIn("y", v.cardinality_queries)
        # #22: Symbolic equality `(= x sum_c)` via capturing helper is NOT a pin.
        sym_eq = """
        (set-logic ALL)
        (declare-const c1 Int)
        (declare-const c2 Int)
        (declare-const x Int)
        (declare-const r Int)
        (define-fun sum_c () Int (+ c1 c2))
        (define-fun step ((v Int)) Int (+ v 1))
        (assert (= x sum_c))
        (assert (= r (step x)))
        (check-sat)
        (assert (not (> r x)))
        (check-sat)
        """
        vs = oracle.validate_smt_script(sym_eq,
                                        step_fn="step",
                                        post_state_var="r")
        self.assertEqual(vs.root_call_args, ("x",))

    def test_inliner_scoping_shadowing_and_parallel_let(self) -> None:
        # #4: `define-fun x () Int 0` shadowed by formal param `(x Int)`.
        param_shadow = """
        (set-logic ALL)
        (declare-const a Int)
        (define-fun x () Int 0)
        (define-fun old_step ((x Int)) Int x)
        (define-fun new_step ((y Int)) Int (+ 0 y))
        (check-sat)
        (assert (distinct (old_step a) (new_step a)))
        (check-sat)
        """
        v_ps = oracle.validate_equivalence_script(param_shadow)
        self.assertEqual(v_ps.param_names, ("y",))
        # #4: `(define-fun k () Int 5)` does not corrupt `match`/`forall` binders.
        match_q = """
        (set-logic ALL)
        (declare-datatype Opt ((None) (Some (val Int))))
        (define-fun k () Int 5)
        (declare-const o Opt)
        (declare-const r Int)
        (define-fun step ((v Opt)) Int
          (match v ((None (ite (forall ((k Int)) (>= k k)) 0 1))
                    ((Some k) k))))
        (assert (= r (step o)))
        (check-sat)
        (assert (not (>= r 0)))
        (check-sat)
        """
        s_bug = oracle.extract_parsed_script(match_q)
        norm_str = smt_spine.alpha_inlined_step(s_bug, "step")
        self.assertIn("(Some [m", norm_str)
        self.assertIn("(forall (([q", norm_str)
        # #4: Parallel `let ((t (+ a 1)) (u t)) (+ t t u)` avoids capturing `t`!
        par_let = oracle.parse_smtlib2("(let ((t (+ a 1)) (u t)) (+ t t u))")[0]
        expanded = oracle.render_sexpr(
            oracle.inline_trivial_aliases(par_let, {}))
        self.assertIn("(u t)", expanded)
        self.assertIn("(+ t t u)", expanded)
        # #4: Annotated `!` and `as` inside `_expand` & `_subst`.
        ann_fn = oracle.extract_parsed_script("""
        (define-fun h ((z Int)) Int (! (as z Int) :pattern ((f z))))
        (check-sat) (assert false) (check-sat)
        """)
        ann_out = oracle.render_sexpr(
            oracle.inline_trivial_aliases(
                oracle.parse_smtlib2("(h (+ p 1))")[0],
                ann_fn.define_funs,
            ))
        self.assertEqual(ann_out, "(! (as (+ p 1) Int) :pattern ((f (+ p 1))))")

    def test_scoped_shadowing_for_post_state_var_and_step_fn(self) -> None:
        # #5: Parameter `r` shadowing global `post_state_var` `r` is VALID.
        src = """
        (set-logic ALL)
        (declare-const s Int)
        (declare-const r Int)
        (define-fun helper ((step Int)) Int (+ step 1))
        (define-fun step ((r Int)) Int (helper r))
        (assert (let ((r 0)) (= r 0)))
        (assert (= r (step s)))
        (check-sat)
        (assert (not (> r s)))
        (check-sat)
        """
        v = oracle.validate_smt_script(src, step_fn="step", post_state_var="r")
        self.assertEqual(v.root_call_args, ("s",))

    def test_reset_check_ordering_after_signature_parity(self) -> None:
        # #16: Mismatched 2-param Buggy + 1-param reset Fixed reports signature
        # mismatch first, NOT a misleading constant-state-reset param error.
        bug = """
        (set-logic ALL)
        (declare-datatype St ((Idle) (Busy)))
        (declare-const st St)
        (declare-const extra Int)
        (declare-const st_next St)
        (define-fun reset ((cur St) (e Int)) St Idle)
        (assert (= st_next (reset st extra)))
        (check-sat)
        (assert (not (= st_next Idle)))
        (check-sat)
        """
        fix = """
        (set-logic ALL)
        (declare-datatype St ((Idle) (Busy)))
        (declare-const st St)
        (declare-const extra Int)
        (declare-const st_next St)
        (define-fun reset ((cur St)) St Idle)
        (assert (= st_next (reset st)))
        (check-sat)
        (assert (not (= st_next Idle)))
        (check-sat)
        """
        with self.assertRaisesRegex(
                FormalGateError,
                r"environment digest mismatch on: .*step_signature"):
            oracle.validate_differential_pair(
                oracle.SmtDifferentialPair(bug,
                                           fix,
                                           "reset",
                                           "st_next",
                                           allow_constant_state_reset=True))

    def test_define_sort_zero_arity_alias_resolution(self) -> None:
        # #17: `(define-sort State () Int)` accepted across spine, post_var,
        # reset eligibility, and equivalence signatures.
        src = """
        (set-logic ALL)
        (define-sort RawInt () Int)
        (define-sort State () RawInt)
        (declare-const s Int)
        (declare-const r State)
        (define-fun step ((cur State)) Int (+ cur 1))
        (assert (= r (step s)))
        (check-sat)
        (assert (not (> r s)))
        (check-sat)
        """
        v = oracle.validate_smt_script(src, step_fn="step", post_state_var="r")
        self.assertEqual(v.return_sort, "Int")
        self.assertEqual(v.param_sorts, ("Int",))
        # Reset eligibility with aliased sorts.
        rst = """
        (set-logic ALL)
        (declare-datatype St ((Idle) (Busy)))
        (define-sort AliasSt () St)
        (declare-const st St)
        (declare-const st_next AliasSt)
        (define-fun reset ((cur AliasSt)) St Idle)
        (assert (distinct st Idle))
        (assert (= st_next (reset st)))
        (check-sat)
        (assert (not (= st_next Idle)))
        (check-sat)
        """
        vr = oracle.validate_smt_script(rst,
                                        step_fn="reset",
                                        post_state_var="st_next",
                                        allow_constant_state_reset=True)
        self.assertTrue(vr.is_constant_state_reset)
        # Compound sort alias resolution inside equivalence proof.
        eq_alias = """
        (set-logic ALL)
        (define-sort Num () Int)
        (declare-const a Int)
        (define-fun old_step ((x Num)) Int (+ x 1))
        (define-fun new_step ((y Int)) Num (+ 1 y))
        (check-sat)
        (assert (distinct (old_step a) (new_step a)))
        (check-sat)
        """
        ve = oracle.validate_equivalence_script(eq_alias)
        self.assertEqual(ve.param_sorts, ("Int",))
        self.assertEqual(ve.return_sort, "Int")
        # Huge BitVec width numeral doesn't throw int_max_str_digits ValueError.
        huge_bv = f"(declare-const b (_ BitVec {'9' * 5000}))\n"
        hs = oracle.extract_parsed_script(
            huge_bv + "(check-sat) (assert false) (check-sat)")
        self.assertFalse(
            oracle.is_finite_small_sort(hs.zero_arity_decls["b"].sort, hs))

    def test_digest_sha256_injective_for_comma_quoted_symbols(self) -> None:
        # #23: `(|a,b|, c)` vs `(a, |b,c|)` MUST hash distinctly!
        s1 = oracle.extract_parsed_script("""
        (declare-const |a,b| Int)
        (declare-const c Int)
        (declare-const r Int)
        (define-fun step ((x Int) (y Int)) Int (+ x y))
        (assert (= r (step |a,b| c)))
        (check-sat)
        (assert (distinct r 0))
        (check-sat)
        """)
        s2 = oracle.extract_parsed_script("""
        (declare-const a Int)
        (declare-const |b,c| Int)
        (declare-const r Int)
        (define-fun step ((x Int) (y Int)) Int (+ x y))
        (assert (= r (step a |b,c|)))
        (check-sat)
        (assert (distinct r 0))
        (check-sat)
        """)
        d1, _, _ = oracle.compute_environment_digest(
            s1,
            step_fn="step",
            post_state_var="r",
            root_assertion_indices=frozenset({0}),
            root_call_args=("a,b", "c"),
        )
        d2, _, _ = oracle.compute_environment_digest(
            s2,
            step_fn="step",
            post_state_var="r",
            root_assertion_indices=frozenset({0}),
            root_call_args=("a", "b,c"),
        )
        self.assertNotEqual(d1.sha256, d2.sha256)
        # #26: `SmtSyntaxVerdict` has no unused `warnings` field.
        self.assertFalse(hasattr(oracle.SmtSyntaxVerdict, "warnings"))

    def test_utf8_quoted_symbols_and_strings_and_error_locations(self) -> None:
        # #18 + UTF-8: line/col populated in `details`, distinct `remediation`.
        src = """
        (set-logic ALL)
        ; comment 测试_🚀_é
        (declare-const |测试_🚀_é| Int)
        (declare-const s_next Int)
        (define-fun step ((cur Int)) Int (+ cur 1))
        (assert (= s_next (step |测试_🚀_é|)))
        (check-sat)
        (assert (not (> s_next |测试_🚀_é|)))
        (check-sat)
        """
        v = oracle.validate_smt_script(src,
                                       step_fn="step",
                                       post_state_var="s_next")
        self.assertEqual(v.root_call_args, ("测试_🚀_é",))
        self.assertIn("|测试_🚀_é__a|", v.sensitivity_queries["cur"])
        # Private string literal round-trip with UTF-8.
        sc = oracle.parse_smtlib2('(assert (= s "测试_🚀_é""q"))')[0]
        self.assertEqual(oracle.render_sexpr(sc), '(assert (= s "测试_🚀_é""q"))')
        # #18: Error from closed define-fun records exact line/col & remediation.
        cap = """(declare-const g Int)
(declare-const s Int)
(declare-const r Int)
(define-fun step ((x Int)) Int (+ x g))
(assert (= r (step s)))
(check-sat)
(assert (> r s))
(check-sat)
"""
        with self.assertRaisesRegex(FormalGateError,
                                    r"captures free global") as cm:
            oracle.validate_smt_script(cap, step_fn="step", post_state_var="r")
        self.assertEqual(cm.exception.details.get("line"), 4)
        self.assertEqual(cm.exception.details.get("col"), 1)
        self.assertNotIn("ALLOWED_SMT_TOP_COMMANDS", cm.exception.remediation or
                         "")

    def test_malformed_binders_and_remaining_edge_branches(self) -> None:
        # `SmtParam.sort_str`, `SmtDefineFun.return_sort_str`, `signature_str`.
        sc = oracle.extract_parsed_script(_VALID_BUGGY)
        fn = sc.define_funs["step"]
        self.assertEqual(fn.params[0].sort_str, "Int")
        self.assertEqual(fn.return_sort_str, "Int")
        self.assertEqual(fn.signature_str, "((Int Int) -> Int)")
        # `collect_named_annotation_labels` with flag & bare/non-kw attributes.
        ann = oracle.parse_smtlib2(
            "(assert (! true :flag :weight 5 bare_attr :named ok_tag))")
        self.assertEqual(
            oracle.collect_named_annotation_labels(ann),
            frozenset({"ok_tag"}),
        )
        # `alpha_normalize_expr` with `:pattern` trigger bound variables.
        trig = oracle.parse_smtlib2(
            "(forall ((k Int)) (! (> k 0) :pattern ((f k)) :qid q))")[0]
        self.assertEqual(
            oracle.alpha_normalize_expr(trig),
            "(forall (([q0] Int)) (! (> [q0] 0) :pattern ((f [q0])) :qid q))",
        )
        # Malformed `let`/`forall`/`match` fail closed across all walkers.
        for bad, pat in (
            ("(let ((x 1)))", r"malformed \(let"),
            ("(forall ((x Int)))", r"malformed \(forall"),
            ("(match o)", r"malformed \(match"),
        ):
            node = oracle.parse_smtlib2(bad)[0]
            with self.assertRaisesRegex(FormalGateError, pat):
                oracle.alpha_normalize_expr(node)
            with self.assertRaisesRegex(FormalGateError, pat):
                oracle.clone_rename_symbols(node, {"x": "y"})
            with self.assertRaisesRegex(FormalGateError, pat):
                oracle.inline_trivial_aliases(node, {})
        # `inline_trivial_aliases` capture avoidance on nested kept `let`!
        let_cap = oracle.extract_parsed_script("""
        (define-fun wrap ((a Int)) Int
          (let ((x (+ a 1))) (+ x x)))
        (check-sat) (assert false) (check-sat)
        """)
        self.assertIn(
            "__in_",
            oracle.render_sexpr(
                oracle.inline_trivial_aliases(
                    oracle.parse_smtlib2("(wrap x)")[0],
                    let_cap.define_funs,
                )),
        )
        # Inner `(! ... :pattern ...)` inside `let` body counts binder uses.
        pat_let = oracle.parse_smtlib2(
            "(let ((t (+ a 1))) (! t :pattern ((f t))))")[0]
        self.assertIn(
            "(let ((t (+ a 1)))",
            oracle.render_sexpr(oracle.inline_trivial_aliases(pat_let, {})),
        )
        # 2-arg unused param with `allow_constant_state_reset=True` is NOT
        # reset-eligible (`len(params) != 1`).
        two_arg = """
        (declare-const a Int) (declare-const b Int) (declare-const r Int)
        (define-fun step ((x Int) (y Int)) Int y)
        (assert (= r (step a b)))
        (check-sat) (assert (> r 0)) (check-sat)
        """
        with self.assertRaisesRegex(FormalGateError,
                                    r"no unshadowed free occurrence"):
            oracle.validate_smt_script(two_arg,
                                       step_fn="step",
                                       post_state_var="r",
                                       allow_constant_state_reset=True)
        # `is_finite_small_sort` on non-BitVec 3-elem list & symbol width.
        self.assertFalse(
            oracle.is_finite_small_sort(
                oracle.parse_smtlib2("(Array Int Int)")[0], sc))
        self.assertFalse(
            oracle.is_finite_small_sort(
                oracle.parse_smtlib2("(_ BitVec w)")[0], sc))
        # Empty `define-sort` cycle stops without infinite recursion.
        cyc = oracle.extract_parsed_script("""
        (define-sort A () B)
        (define-sort B () A)
        (check-sat) (assert false) (check-sat)
        """)
        self.assertEqual(
            oracle.render_sexpr(
                oracle.resolve_sort_alias(smt_sexpr.make_symbol("A"), cyc)),
            "A",
        )


class SmtAstraeaReviewRegressionTest(unittest.TestCase):
    """Regression tests covering Astraea review fixes #1-#9 on CL 3c-1."""

    def test_1_non_named_annotations_unwrapped_in_anti_pinning(self) -> None:
        raw = oracle.parse_smtlib2(
            "(! (and (! (= x 5) :tag eq) (! true :flag)) :qid top)")[0]
        self.assertEqual(oracle.render_sexpr(oracle.strip_all_annotations(raw)),
                         "(and (= x 5) true)")
        for pin in (
                "(assert (! (= x 5) :tag p))",
                "(assert (! (or (= x 1) (= x 2)) :tag p))",
                "(assert (= (! x :tag a) (! 5 :tag b)))",
                "(assert (! (not (! (distinct x 5) :tag q)) :tag p))",
        ):
            src = f"""
            (declare-const x Int)
            (declare-const r Int)
            (define-fun step ((v Int)) Int (+ v 1))
            {pin}
            (assert (= r (step x)))
            (check-sat)
            (assert (not (> r 0)))
            (check-sat)
            """
            with self.subTest(pin=pin):
                with self.assertRaisesRegex(FormalGateError,
                                            r"pins scalar input 'x'"):
                    oracle.validate_smt_script(src,
                                               step_fn="step",
                                               post_state_var="r")

    def test_2_match_pattern_nullary_shadowing_and_wildcard(self) -> None:
        # `(Some None)` binds local `None`, shadowing outer `None` param.
        shadow_src = """
        (declare-datatype Opt ((None) (Some (val Int))))
        (declare-const p Opt)
        (declare-const n Int)
        (declare-const r Int)
        (define-fun step ((o Opt) (None Int)) Int
          (match o ((None 0) ((Some None) (+ None 1)))))
        (assert (= r (step p n)))
        (check-sat)
        (assert (not (>= r 0)))
        (check-sat)
        """
        with self.assertRaisesRegex(FormalGateError,
                                    r"parameter 'None' has no unshadowed"):
            oracle.validate_smt_script(shadow_src,
                                       step_fn="step",
                                       post_state_var="r")
        # Reflexive equivalence `(Some x)` vs `(Some None)` is rejected.
        refl_src = """
        (declare-datatype Opt ((None) (Some (val Int))))
        (declare-const p Opt)
        (define-fun old_step ((o Opt)) Int
          (match o ((None 0) ((Some x) (+ x 1)))))
        (define-fun new_step ((o Opt)) Int
          (match o ((None 0) ((Some None) (+ None 1)))))
        (check-sat)
        (assert (distinct (old_step p) (new_step p)))
        (check-sat)
        """
        with self.assertRaisesRegex(FormalGateError,
                                    r"alpha-equivalent after trivial alias"):
            oracle.validate_equivalence_script(refl_src)
        # Repeatable `_` wildcard in constructor and bare catch-all patterns.
        wild_src = """
        (declare-datatype Pair ((mk (fst Int) (snd Int))))
        (declare-const p Pair)
        (declare-const r Int)
        (define-fun step ((x Pair)) Int
          (match x (((mk _ _) (ite (= x (mk 0 0)) 0 1)) (_ 2))))
        (assert (= r (step p)))
        (check-sat)
        (assert (not (>= r 0)))
        (check-sat)
        """
        vw = oracle.validate_smt_script(wild_src,
                                        step_fn="step",
                                        post_state_var="r")
        self.assertEqual(vw.root_call_args, ("p",))

    def test_3_malformed_binder_arity_reports_counts_loc_remediation(
            self) -> None:
        for bad in (
                "(let ((x 1)))",
                "(forall ((x Int)))",
                "(exists ((x Int)))",
                "(lambda ((x Int)))",
                "(match o)",
        ):
            node = oracle.parse_smtlib2(f"\n  {bad}")[0]
            for fn in (
                    lambda n: oracle.collect_free_symbols(n),
                    lambda n: oracle.clone_rename_symbols(n, {"x": "y"}),
                    lambda n: oracle.inline_trivial_aliases(n, {}),
                    lambda n: oracle.alpha_normalize_expr(n),
            ):
                with self.subTest(bad=bad):
                    with self.assertRaisesRegex(
                            FormalGateError, r"expected 3 items, got ") as cm:
                        fn(node)
                    self.assertEqual(cm.exception.details.get("line"), 2)
                    self.assertEqual(cm.exception.details.get("col"), 3)
                    self.assertNotIn("Inspect the SMT-LIB2 command",
                                     cm.exception.remediation or "")

    def test_4_lambda_binder_handled_across_all_walkers(self) -> None:
        # Post-assertion `(lambda ((r Int)) r)` must NOT satisfy post_state_var.
        vac_post = """
        (set-logic ALL)
        (declare-const s Int)
        (declare-const r Int)
        (define-fun step ((x Int)) Int (+ x 1))
        (assert (= r (step s)))
        (check-sat)
        (assert (not (= (select (lambda ((r Int)) r) 0) 0)))
        (check-sat)
        """
        with self.assertRaisesRegex(FormalGateError,
                                    r"post_state_var 'r' must appear free"):
            oracle.validate_smt_script(vac_post,
                                       step_fn="step",
                                       post_state_var="r")
        # Step parameter shadowed by `lambda` fails free param check.
        shadow_param = """
        (set-logic ALL)
        (declare-const s Int)
        (declare-const r Int)
        (define-fun step ((x Int)) Int (select (lambda ((x Int)) x) 0))
        (assert (= r (step s)))
        (check-sat)
        (assert (not (>= r 0)))
        (check-sat)
        """
        with self.assertRaisesRegex(FormalGateError,
                                    r"parameter 'x' has no unshadowed"):
            oracle.validate_smt_script(shadow_param,
                                       step_fn="step",
                                       post_state_var="r")
        # Closed `lambda` shadowing a global constant is accepted as closed.
        closed_lam = """
        (set-logic ALL)
        (declare-const g Int)
        (declare-const s Int)
        (declare-const r Int)
        (define-fun step ((x Int)) Int
          (+ x (select (lambda ((g Int)) g) 0)))
        (assert (= r (step s)))
        (check-sat)
        (assert (not (>= r 0)))
        (check-sat)
        """
        vc = oracle.validate_smt_script(closed_lam,
                                        step_fn="step",
                                        post_state_var="r")
        self.assertEqual(vc.root_call_args, ("s",))
        # Capture avoidance + alpha-normalization on `lambda`.
        lam_cap = oracle.parse_smtlib2("(lambda ((y Int)) (+ x y))")[0]
        rw_lam = oracle.render_sexpr(
            oracle.clone_rename_symbols(lam_cap, {"x": "y"}))
        self.assertIn("(__cl_1 Int)", rw_lam)
        self.assertIn("(+ y __cl_1)", rw_lam)
        self.assertEqual(
            oracle.alpha_normalize_expr(lam_cap, param_order=("x",)),
            "(lambda (([q0] Int)) (+ [p0] [q0]))",
        )

    def test_5_define_fun_inlining_avoids_enclosing_binder_capture(
            self) -> None:
        # `helper` uses global `x`; `(let ((x 99)) (= helper 5))` still pins `x`.
        pin_via_let = """
        (declare-const x Int)
        (declare-const r Int)
        (define-fun helper () Int x)
        (define-fun step ((v Int)) Int (+ v 1))
        (assert (let ((x 99)) (= helper 5)))
        (assert (= r (step x)))
        (check-sat)
        (assert (not (> r 0)))
        (check-sat)
        """
        with self.assertRaisesRegex(FormalGateError, r"pins scalar input 'x'"):
            oracle.validate_smt_script(pin_via_let,
                                       step_fn="step",
                                       post_state_var="r")
        # Transitive callee + enclosing `forall`/`lambda`/`match`/param capture.
        sc = oracle.extract_parsed_script("""
        (declare-datatype Opt ((None) (Some (val Int))))
        (declare-const x Int)
        (define-fun h1 () Int x)
        (define-fun h2 () Int h1)
        (define-fun h_arg ((a Int)) Int (+ a x))
        (define-fun wrap_p ((x Int)) Int (+ x h2))
        (check-sat) (assert false) (check-sat)
        """)
        for expr_txt in (
                "(let ((x 99)) (+ x h2))",
                "(forall ((x Int)) (> h2 x))",
                "(lambda ((x Int)) (+ h2 x))",
                "(match o ((None 0) ((Some x) (+ x (h_arg 1)))))",
                "(wrap_p 3)",
        ):
            with self.subTest(expr_txt=expr_txt):
                inlined = oracle.inline_trivial_aliases(
                    oracle.parse_smtlib2(expr_txt)[0],
                    sc.define_funs,
                    nullary_ctors=frozenset({"None"}),
                    ctor_arities={"Some": 1},
                )
                self.assertIn("x", oracle.collect_free_symbols(inlined))
        # Callee whose free symbol intersects `initial_shadowed` is NOT expanded.
        skipped = oracle.inline_trivial_aliases(
            oracle.parse_smtlib2("(+ x h2)")[0],
            sc.define_funs,
            initial_shadowed=frozenset({"x"}),
        )
        self.assertEqual(oracle.render_sexpr(skipped), "(+ x h2)")

    def test_6_named_annotation_validation_flattened(self) -> None:
        ann = oracle.parse_smtlib2(
            "(assert (! (and (! x :named a) (! y :qid q :named b)) :flag))")
        self.assertTrue(oracle.contains_named_annotation(ann[0]))
        self.assertEqual(oracle.collect_named_annotation_labels(ann),
                         frozenset({"a", "b"}))

    def test_7_alpha_inlined_step_strips_wrappers_and_canon_numbers(
            self) -> None:
        bypasses = (
            ("non_named_annotation", "(! (+ y 1) :tag diff)"),
            ("bound_var_as", "(+ (as y Int) 1)"),
            ("leading_zero_numeral", "(+ y 01)"),
        )
        for name, rhs in bypasses:
            src = f"""
            (set-logic ALL)
            (declare-const a Int)
            (define-fun old_step ((x Int)) Int (+ x 1))
            (define-fun new_step ((y Int)) Int {rhs})
            (check-sat)
            (assert (distinct (old_step a) (new_step a)))
            (check-sat)
            """
            with self.subTest(name=name):
                with self.assertRaisesRegex(
                        FormalGateError,
                        r"alpha-equivalent after trivial alias/helper"):
                    oracle.validate_equivalence_script(src)
        dec_src = """
        (set-logic ALL)
        (declare-const a Real)
        (define-fun old_step ((x Real)) Real (+ x 1.0))
        (define-fun new_step ((y Real)) Real (+ y 1.00))
        (check-sat)
        (assert (distinct (old_step a) (new_step a)))
        (check-sat)
        """
        with self.assertRaisesRegex(FormalGateError,
                                    r"alpha-equivalent after trivial alias"):
            oracle.validate_equivalence_script(dec_src)
        # Polymorphic `(as nil ...)` on non-bound symbol stays distinct.
        poly_src = """
        (set-logic ALL)
        (declare-datatypes ((L 1)) ((par (T) ((nil) (cons (hd T) (tl (L T)))))))
        (declare-const a Int)
        (define-fun old_step ((x Int)) Bool (= (as nil (L Int)) (as nil (L Int))))
        (define-fun new_step ((y Int)) Bool
          (and (= y y) (= (as nil (L Bool)) (as nil (L Bool)))))
        (check-sat)
        (assert (distinct (old_step a) (new_step a)))
        (check-sat)
        """
        vp = oracle.validate_equivalence_script(poly_src)
        self.assertEqual(vp.root_call_args, ("a",))
        # Differential pair also rejects annotated/as/leading-zero copy.
        diff_bug = """
        (declare-const s Int) (declare-const r Int)
        (define-fun step ((x Int)) Int (+ x 1))
        (assert (= r (step s)))
        (check-sat) (assert (not (> r s))) (check-sat)
        """
        diff_fix = diff_bug.replace("(+ x 1)", "(! (+ (as x Int) 01) :tag d)")
        with self.assertRaisesRegex(FormalGateError, r"alpha-equivalent"):
            oracle.validate_differential_pair(
                oracle.SmtDifferentialPair(diff_bug, diff_fix, "step", "r"))
        # Let-aliases wrapping `(! ...)` or `(as ...)` are re-inlined after canon.
        for let_rhs in (
                "(let ((t (! y :tag a))) (+ t t))",
                "(let ((t (as y Int))) (+ t t))",
                "(let ((t (! y :tag a))) (let ((u (as t Int))) (+ u u)))",
        ):
            let_src = f"""
            (set-logic ALL)
            (declare-const a Int)
            (define-fun old_step ((x Int)) Int (+ x x))
            (define-fun new_step ((y Int)) Int {let_rhs})
            (check-sat)
            (assert (distinct (old_step a) (new_step a)))
            (check-sat)
            """
            with self.subTest(let_rhs=let_rhs):
                with self.assertRaisesRegex(
                        FormalGateError,
                        r"alpha-equivalent after trivial alias/helper"):
                    oracle.validate_equivalence_script(let_src)

    def test_8_malformed_indexed_underscore_fails_closed(self) -> None:
        for bad_body in ("(_)", "(+ y (_))"):
            src = f"""
            (set-logic ALL)
            (declare-const a Int)
            (define-fun old_step ((x Int)) Int (+ x 1))
            (define-fun new_step ((y Int)) Int {bad_body})
            (check-sat)
            (assert (distinct (old_step a) (new_step a)))
            (check-sat)
            """
            with self.subTest(bad_body=bad_body):
                with self.assertRaisesRegex(
                        FormalGateError,
                        r"malformed \(_ \.\.\.\) indexed identifier"):
                    oracle.validate_equivalence_script(src)
        parsed = oracle.extract_parsed_script("""
        (define-fun step ((x Int)) Int (_))
        (check-sat) (assert false) (check-sat)
        """)
        with self.assertRaisesRegex(
                FormalGateError, r"malformed \(_ \.\.\.\) indexed identifier"):
            smt_spine.alpha_inlined_step(parsed, "step")

    def test_9_pattern_triggers_excluded_from_post_and_param_checks(
            self) -> None:
        pat_expr = oracle.parse_smtlib2(
            "(forall ((k Int)) (! (= k (+ k 1)) :pattern ((dummy (+ k r)))))"
        )[0]
        self.assertIn(
            "r",
            oracle.collect_free_symbols(pat_expr,
                                        include_annotation_patterns=True))
        self.assertNotIn(
            "r",
            oracle.collect_free_symbols(pat_expr,
                                        include_annotation_patterns=False))
        vac_pat_post = """
        (set-logic ALL)
        (define-fun dummy ((v Int)) Int v)
        (declare-const s Int)
        (declare-const r Int)
        (define-fun step ((x Int)) Int (+ x 1))
        (assert (= r (step s)))
        (check-sat)
        (assert (forall ((k Int)) (! (= k (+ k 1)) :pattern ((dummy (+ k r))))))
        (check-sat)
        """
        with self.assertRaisesRegex(FormalGateError,
                                    r"post_state_var 'r' must appear free"):
            oracle.validate_smt_script(vac_pat_post,
                                       step_fn="step",
                                       post_state_var="r")
        vac_pat_param = """
        (set-logic ALL)
        (declare-const s Int)
        (declare-const r Bool)
        (define-fun dummy ((v Int)) Int v)
        (define-fun step ((x Int)) Bool
          (forall ((k Int)) (! (> k 0) :pattern ((dummy (+ k x))))))
        (assert (= r (step s)))
        (check-sat)
        (assert (not r))
        (check-sat)
        """
        with self.assertRaisesRegex(FormalGateError,
                                    r"parameter 'x' has no unshadowed"):
            oracle.validate_smt_script(vac_pat_param,
                                       step_fn="step",
                                       post_state_var="r")


if __name__ == "__main__":
    unittest.main()
