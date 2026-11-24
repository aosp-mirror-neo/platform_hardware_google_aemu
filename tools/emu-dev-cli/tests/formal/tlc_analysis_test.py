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
"""Pure zero-I/O unit tests for TLA+/CFG lexing, AST, analysis & coverage."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from types import MappingProxyType
import unittest

from core.errors import FormalGateError
from lib.formal.tlc_ast import parse_tla_module
from lib.formal.tlc_cfg import (
    META_TARGETS,
    TlcCfgSpec,
    extract_constant_overrides,
    parse_tlc_cfg,
)
from lib.formal.tlc_cfg_policy import (
    assert_cfg_obligation_superset,
    assert_cfg_safe,
    render_companion_cfg,
)
from lib.formal.tlc_companion import (
    Phase1CoveragePlan,
    build_companion_spec,
    fast_pass_coverage_result,
    plan_phase1_coverage,
    synthesize_all_vars_operator,
    verify_companion_coverage,
)
from lib.formal.tlc_disjuncts import decompose_next_disjuncts
from lib.formal.tlc_lexer import (
    extract_ident_refs,
    extract_primed_vars,
    find_outer_module_start,
    normalize_tla_expr,
    strip_tla_comments,
    tokenize_tla,
)
from lib.formal.tlc_module_graph import (
    collect_all_operators,
    collect_scoped_operator_closure,
    collect_transitive_assumes,
    collect_transitive_constants,
    collect_transitive_variables,
    expand_primed_vars,
    resolve_operator_in_scope,
    resolve_spec_init_next,
)
from lib.formal.tlc_output import (
    DisjunctCoverage,
    TLC_ASSERT_EXIT_CODES,
    TLC_EXIT_ASSERT_INIT,
    TLC_EXIT_ASSERT_INV,
    TLC_EXIT_ASSERT_NEXT,
    TLC_EXIT_DEADLOCK,
    TLC_EXIT_LIVENESS,
    TLC_EXIT_OK,
    TLC_EXIT_SAFETY,
    TLC_VIOLATION_EXIT_CODES,
    TlcActionCoverage,
    TlcViolationKind,
    lookup_action_coverage,
    lookup_disjunct_coverage,
    parse_tlc_output,
)
from lib.formal.tlc_scope import (
    ActionDisjunct,
    ExistentialBinder,
    LetFrame,
    ScopedActionContext,
)
from lib.formal.tlc_spec_analysis import (
    QuantifierMode,
    analyze_differential_impact,
    assert_shared_tla_environment_defs,
)
from lib.formal.tlc_types import TlcRunResult
from lib.formal.tlc_verdict import (
    assert_passing_non_vacuous,
    verify_expected_violation,
)


def _cov_line(
        name: str,
        line: int,
        distinct: int,
        total: int,
        *,
        mod: str = "M",
        col: int = 1,
        end_line: int | None = None,
        end_col: int = 10,
        sub: tuple[int, int, int, int] | None = None) -> TlcActionCoverage:
    return TlcActionCoverage(
        action_name=name,
        start_line=line,
        start_col=col,
        end_line=end_line if end_line is not None else line,
        end_col=end_col,
        module_name=mod,
        distinct_succs=distinct,
        total_firings=total,
        sub_span=sub,
    )


class TlcLexerTest(unittest.TestCase):
    """Covers `tlc_lexer` comments, strings, multi-char ops, & banner prose."""

    def test_string_and_nested_comments_preserving_newlines(self) -> None:
        src = ('x = "(\\* not a comment (* nested *) \\"quote\\" \\\\)"\n'
               '(* outer (* inner with "unclosed and \\* *) still comment *)\n'
               'y = 1 \\* line comment with (* unclosed " and escape\n'
               "z = 2\n")
        cleaned = strip_tla_comments(src)
        self.assertIn('"(\\* not a comment (* nested *) \\"quote\\" \\\\)"',
                      cleaned)
        self.assertIn("y = 1", cleaned)
        self.assertIn("z = 2", cleaned)
        self.assertNotIn("inner with", cleaned)
        self.assertEqual(cleaned.count("\n"), src.count("\n"))

    def test_unterminated_string_comment_and_stray_close_fail_closed(
            self) -> None:
        with self.assertRaisesRegex(FormalGateError, r"Unterminated string"):
            strip_tla_comments('x = "unterminated\n')
        with self.assertRaisesRegex(FormalGateError, r"block comment"):
            strip_tla_comments("x = 1 (* (* inner *)")
        with self.assertRaisesRegex(FormalGateError,
                                    r"Unmatched block comment"):
            strip_tla_comments("x = 1 *)")
        with self.assertRaisesRegex(FormalGateError, r"Unterminated escape"):
            strip_tla_comments('x = "hi\\')

    def test_banner_and_trailing_prose_outside_module_markers_ignored(
            self) -> None:
        src = ('Banner prose with unclosed "quote and (* open comment\n'
               "---- MODULE Ok ----\n"
               "VARIABLE x\n"
               "Init == x = 0\n"
               "====\n"
               'Trailing notes with stray *) and "unterminated quote\n')
        self.assertGreater(find_outer_module_start(src), 0)
        mod = parse_tla_module(src, source_name="Ok.tla")
        self.assertEqual(mod.name, "Ok")
        self.assertEqual(mod.variables, ("x",))
        self.assertEqual(normalize_tla_expr(mod.operators["Init"].body),
                         "x = 0")

    def test_longest_prefix_multi_char_tokens_and_slashes(self) -> None:
        toks = tokenize_tla("a <=> b <= c |-> d -> e <-> f <- g /= h == <<1>>")
        vals = [t.value for t in toks]
        for op in ("<=>", "<=", "|->", "->", "<->", "<-", "/=", "==", "<<",
                   ">>"):
            self.assertIn(op, vals)
        norm = normalize_tla_expr(
            "x  /\\  y \\* comment\n \\/ \\E p \\in S : p")
        self.assertEqual(norm, "x /\\ y \\/ \\E p \\in S : p")
        dash_toks = tokenize_tla("---- MODULE X ----\n====\n")
        self.assertEqual(dash_toks[0].kind, "DASHES")
        self.assertEqual(dash_toks[-1].kind, "EQS")
        # Backslash escape operators with single-char boundary
        bs_toks = tokenize_tla("a \\in S /\\ ~b /=>> c")
        self.assertIn("\\in", [t.value for t in bs_toks])
        self.assertIn("/=", [t.value for t in bs_toks])

    def test_primed_vars_excludes_identity_frame_and_reads_nested_tuples(
            self) -> None:
        # [200]: identity frame `x' = x` excluded, nested `<<a, <<b, c>>>>'` kept
        self.assertEqual(
            extract_primed_vars("x' = x /\\ y' = y + 1 /\\ r.x' = 0"),
            frozenset({"y"}),
        )
        self.assertEqual(
            extract_primed_vars("x' = x", ignore_identity_frames=False),
            frozenset({"x"}),
        )
        self.assertEqual(
            extract_primed_vars("<<a, <<b, c>>>>' = <<1, <<2, 3>>>>"),
            frozenset({"a", "b", "c"}),
        )
        self.assertEqual(
            extract_primed_vars("<<a, <<b, c>>>>' = x", frozenset({"a", "c"})),
            frozenset({"a", "c"}),
        )
        # Field access inside `<<...>>'` does not pollute var set
        self.assertEqual(
            extract_primed_vars("<<r.fld, x>>' = t"),
            frozenset({"r", "x"}),
        )
        # WF_/SF_ identifier extraction
        refs = extract_ident_refs(tokenize_tla("WF_vars(Inc) /\\ SF_v(r.f)"))
        self.assertIn("vars", refs)
        self.assertIn("Inc", refs)
        self.assertIn("v", refs)
        self.assertNotIn("f", refs)


class TlcCfgAndPolicyTest(unittest.TestCase):
    """Covers `tlc_cfg` parsing, directive-word RHS values, and policy checks."""

    def test_parse_all_directives_singular_plural_and_raw_constants(
            self) -> None:
        cfg = parse_tlc_cfg("""
\\* header comment
SPECIFICATION Spec
INVARIANT InvA
INVARIANTS
  InvB InvC
PROPERTY PropA
PROPERTIES PropB
CONSTANT
  N = -1
  MV = MV
  Op <- MyMod!MyOp
  Sym <- SymFn
  Tag = "SPECIFICATION"
CONSTRAINT StateC
CONSTRAINTS StateC2
ACTION_CONSTRAINT ActC
ACTION_CONSTRAINTS ActC2
SYMMETRY Perm
CHECK_DEADLOCK TRUE
ALIAS ShowState
POSTCONDITION FinalCheck
TYPE_CONSTRAINT TypeOk
""")
        self.assertEqual(cfg.specification, "Spec")
        self.assertEqual(cfg.invariants, ("InvA", "InvB", "InvC"))
        self.assertEqual(cfg.properties, ("PropA", "PropB"))
        self.assertEqual(cfg.raw_constants["N"], "= -1")
        self.assertEqual(cfg.raw_constants["Op"], "<- MyMod!MyOp")
        self.assertEqual(cfg.constraints, ("StateC", "StateC2"))
        self.assertEqual(cfg.action_constraints, ("ActC", "ActC2"))
        self.assertEqual(cfg.symmetry, "Perm")
        self.assertTrue(cfg.check_deadlock)
        self.assertEqual(cfg.extra_directives["ALIAS"], ("ShowState",))
        self.assertEqual(cfg.extra_directives["POSTCONDITION"], ("FinalCheck",))
        self.assertEqual(cfg.extra_directives["TYPE_CONSTRAINT"], ("TypeOk",))
        overrides = extract_constant_overrides(cfg)
        self.assertIn("Op", overrides)
        self.assertIn("MyOp", overrides["Op"])
        self.assertIn("Sym", overrides)
        self.assertEqual(overrides["Sym"], ("SymFn",))
        self.assertNotIn("N", overrides)
        # Immutability check
        with self.assertRaises(TypeError):
            cfg.constants["X"] = "1"  # type: ignore[index]
        with self.assertRaises(FrozenInstanceError):
            cfg.specification = "Other"  # type: ignore[misc]

    def test_directive_keyword_as_constant_rhs_and_meta_targets(self) -> None:
        # [207] Sequential state machine must not split `ALIAS`/`VIEW` in RHS
        cfg = parse_tlc_cfg(
            "INIT Init\nNEXT Next\nCONSTANT\n  A = VIEW\n  B = {INIT, NEXT}\n")
        self.assertEqual(cfg.raw_constants["A"], "= VIEW")
        self.assertEqual(cfg.views, ())
        self.assertIn("DEADLOCK", META_TARGETS)
        self.assertIn("Assert", META_TARGETS)

    def test_parse_cfg_rejects_malformed_directives(self) -> None:
        with self.assertRaisesRegex(FormalGateError, r"empty SPECIFICATION"):
            parse_tlc_cfg("SPECIFICATION\n")
        with self.assertRaisesRegex(FormalGateError,
                                    r"duplicate SPECIFICATION"):
            parse_tlc_cfg("SPECIFICATION A\nSPECIFICATION B\n")
        with self.assertRaisesRegex(FormalGateError, r"CHECK_DEADLOCK"):
            parse_tlc_cfg("INIT I\nNEXT N\nCHECK_DEADLOCK MAYBE\n")
        with self.assertRaisesRegex(FormalGateError, r"unknown|unexpected"):
            parse_tlc_cfg("BOGUS_TOK\n")
        with self.assertRaisesRegex(FormalGateError, r"SYMMETRY"):
            parse_tlc_cfg("INIT I\nNEXT N\nSYMMETRY\n")
        with self.assertRaisesRegex(FormalGateError,
                                    r"expected '=' or '<-'|missing"):
            parse_tlc_cfg("CONSTANT N\nINIT I\nNEXT N\n")
        with self.assertRaisesRegex(FormalGateError, r"missing|empty"):
            parse_tlc_cfg("CONSTANT N =\n")
        with self.assertRaisesRegex(FormalGateError, r"unexpected token"):
            parse_tlc_cfg("SPECIFICATION 123\n")
        with self.assertRaisesRegex(FormalGateError, r"expects 1 identifier"):
            parse_tlc_cfg("SPECIFICATION A B\n")
        with self.assertRaisesRegex(FormalGateError, r"unexpected token"):
            parse_tlc_cfg("INVARIANT 123\n")
        with self.assertRaisesRegex(FormalGateError, r"empty INVARIANT"):
            parse_tlc_cfg("INVARIANT\nINIT I\n")
        with self.assertRaisesRegex(FormalGateError, r"conflicting bindings"):
            parse_tlc_cfg("CONSTANT N = 1\nN = 2\n")
        with self.assertRaisesRegex(FormalGateError, r"empty CONSTANT"):
            parse_tlc_cfg("CONSTANT\n")
        with self.assertRaisesRegex(FormalGateError, r"unexpected token"):
            parse_tlc_cfg("CONSTANT 1 = 2\n")
        with self.assertRaisesRegex(FormalGateError, r"conflicting duplicate"):
            parse_tlc_cfg("CHECK_DEADLOCK TRUE\nCHECK_DEADLOCK FALSE\n")
        self.assertEqual(parse_tlc_cfg(""), TlcCfgSpec())

    def test_assert_cfg_safe_and_superset_rejections(self) -> None:
        view_cfg = parse_tlc_cfg("SPECIFICATION Spec\nVIEW StateView\n")
        with self.assertRaisesRegex(FormalGateError, r"VIEW.*banned"):
            assert_cfg_safe(view_cfg)
        dl_cfg = parse_tlc_cfg("SPECIFICATION Spec\nCHECK_DEADLOCK FALSE\n")
        with self.assertRaisesRegex(FormalGateError, r"CHECK_DEADLOCK FALSE"):
            assert_cfg_safe(dl_cfg)
        assert_cfg_safe(dl_cfg, allow_deadlock=True)
        both_cfg = parse_tlc_cfg("SPECIFICATION Spec\nINIT I\nNEXT N\n")
        with self.assertRaisesRegex(FormalGateError, r"cannot combine"):
            assert_cfg_safe(both_cfg)
        missing_cfg = parse_tlc_cfg("INIT I\n")
        with self.assertRaisesRegex(FormalGateError, r"must specify"):
            assert_cfg_safe(missing_cfg)

        b_text = "SPECIFICATION BugSpec\nINVARIANT Safe\nPROPERTY Live\n"
        with self.assertRaisesRegex(FormalGateError, r"non-empty"):
            assert_cfg_obligation_superset(b_text, b_text, target="   ")
        with self.assertRaisesRegex(FormalGateError, r"drops INVARIANT"):
            assert_cfg_obligation_superset(
                b_text, "SPECIFICATION FixSpec\nPROPERTY Live\n")
        with self.assertRaisesRegex(FormalGateError, r"drops PROPERTY"):
            assert_cfg_obligation_superset(
                b_text, "SPECIFICATION FixSpec\nINVARIANT Safe\n")
        with self.assertRaisesRegex(FormalGateError, r"CONSTANT"):
            assert_cfg_obligation_superset(f"{b_text}CONSTANT N = 2\n",
                                           f"{b_text}CONSTANT N = 3\n")
        with self.assertRaisesRegex(FormalGateError,
                                    r"CONSTRAINT\[S\] mismatch"):
            assert_cfg_obligation_superset(f"{b_text}CONSTRAINT C1\n",
                                           f"{b_text}CONSTRAINT C2\n")
        with self.assertRaisesRegex(FormalGateError, r"SYMMETRY mismatch"):
            assert_cfg_obligation_superset(f"{b_text}SYMMETRY S1\n",
                                           f"{b_text}SYMMETRY S2\n")
        with self.assertRaisesRegex(FormalGateError, r"POSTCONDITION"):
            assert_cfg_obligation_superset(f"{b_text}POSTCONDITION P1\n",
                                           f"{b_text}POSTCONDITION P2\n")
        with self.assertRaisesRegex(FormalGateError,
                                    r"Target obligation.*Missing"):
            assert_cfg_obligation_superset(b_text, b_text, target="Missing")

        # Superset check accepts new Fixed invariant and skips meta target.
        b_spec, f_spec = assert_cfg_obligation_superset(
            b_text, f"{b_text}INVARIANT Extra\n", target="Safe")
        self.assertEqual(b_spec.invariants, ("Safe",))
        self.assertEqual(f_spec.invariants, ("Safe", "Extra"))

    def test_render_companion_cfg_preserves_raw_constants_and_strips_props(
            self) -> None:
        cfg = parse_tlc_cfg("""
SPECIFICATION Spec
INVARIANT Safe
PROPERTY Live
CONSTANT
  N = -1
  Op <- M!Op
CONSTRAINT C1
ACTION_CONSTRAINT AC1
SYMMETRY Perm
POSTCONDITION Done
""")
        rendered = render_companion_cfg(cfg,
                                        init_op="Init",
                                        companion_next_op="_CompanionNext")
        self.assertIn("INIT Init", rendered)
        self.assertIn("NEXT _CompanionNext", rendered)
        self.assertIn("N = -1", rendered)
        self.assertIn("Op <- M!Op", rendered)
        self.assertIn("INVARIANTS\n  Safe", rendered)
        self.assertIn("CHECK_DEADLOCK FALSE", rendered)
        self.assertIn("POSTCONDITION Done", rendered)
        self.assertNotIn("PROPERTY", rendered)
        self.assertNotIn("Live", rendered)
        self.assertNotIn("SPECIFICATION", rendered)


class TlcAstAndModuleGraphTest(unittest.TestCase):
    """Covers `tlc_ast` module parsing & `tlc_module_graph` scope/spec lookup."""

    def test_parse_named_assume_skips_nested_submodule_and_tracks_instance(
            self) -> None:
        # [196] named ASSUME, [198] nested submodule skipped, [205] INSTANCE
        src = """---- MODULE Outer ----
EXTENDS Naturals
CONSTANT N
VARIABLE x
ASSUME PositiveN == N > 0
AXIOM AxNamed == N < 100
LOCAL Sub == INSTANCE SubMod WITH v <- x
INSTANCE UnaliasedSub
---- MODULE InnerSub ----
VARIABLE inner_v
ASSUME inner_v = 0
InnerOp == inner_v = 1
====
LOCAL Helper == x > 0
Fn[k \\in 1..N] == k + 1
Ho(g(_, _), a) == g(a, a)
Init == x = 0
====
"""
        mod = parse_tla_module(src, source_name="Outer.tla")
        self.assertEqual(mod.name, "Outer")
        self.assertEqual(mod.variables, ("x",))
        self.assertNotIn("inner_v", mod.variables)
        self.assertNotIn("InnerOp", mod.operators)
        self.assertNotIn("PositiveN", mod.operators)
        self.assertNotIn("AxNamed", mod.operators)
        self.assertEqual(mod.assumes, ("N > 0", "N < 100"))
        self.assertEqual(mod.instances, ("SubMod", "UnaliasedSub"))
        self.assertTrue(mod.operators["Helper"].is_local)
        self.assertIn("N", mod.operators["Fn"].referenced_ops)
        self.assertEqual(mod.operators["Fn"].header_signature,
                         "[ k \\in 1 .. N ]")
        self.assertIn("g ( _ , _ )", mod.operators["Ho"].header_signature)

    def test_parse_tla_module_error_paths(self) -> None:
        with self.assertRaisesRegex(FormalGateError, r"missing TLA\+"):
            parse_tla_module("VARIABLE x\n")
        with self.assertRaisesRegex(FormalGateError, r"missing '===='"):
            parse_tla_module("---- MODULE NoEnd ----\nVARIABLE x\n")
        with self.assertRaisesRegex(FormalGateError, r"unbalanced LET/IN"):
            parse_tla_module("---- MODULE BadLet ----\nA == LET y == 1\n====\n")

    def test_module_graph_scoped_local_and_layered_spec_resolver(self) -> None:
        sub = parse_tla_module(
            "---- MODULE Base ----\nVARIABLE x\nCONSTANT K\n"
            "ASSUME K > 0\nLOCAL Priv == x >= 0\nSafe == Priv\n====\n")
        main = parse_tla_module(
            "---- MODULE Main ----\nEXTENDS Base\nVARIABLE y\n"
            "vars == <<x, y>>\n"
            "Init == x = 0 /\\ y = 0\n"
            "Step == x' = x + 1 /\\ y' = y\n"
            "BaseSpec == Init /\\ [][Step]_vars\n"
            "FairSpec == BaseSpec /\\ WF_<<x, y>>(Step)\n"
            "TemporalGuard == []Safe\n"
            "====\n")
        mods = {"Base": sub, "Main": main}
        self.assertEqual(collect_transitive_variables("Main", mods), ("x", "y"))
        self.assertEqual(collect_transitive_constants("Main", mods), ("K",))
        self.assertEqual(collect_transitive_assumes("Main", mods), ("K > 0",))
        merged = collect_all_operators("Main", mods)
        self.assertNotIn("Priv", merged)
        self.assertIn("Safe", merged)
        # Module-scoped closure retains `Base!Priv` (`LOCAL` inside Base)
        closure = collect_scoped_operator_closure(frozenset({"Safe"}), "Main",
                                                  mods)
        self.assertIn(("Base", "Priv"), closure)
        self.assertIsNone(resolve_operator_in_scope("NoSuch", "Missing", mods))
        # Expand zero-arity primed alias `vars'` -> `{"x", "y"}`
        self.assertEqual(
            expand_primed_vars(frozenset({"vars"}), merged,
                               frozenset({"x", "y"})),
            frozenset({"x", "y"}),
        )
        # [208] Layered `FairSpec == BaseSpec /\ WF_<<x, y>>(Step)`
        cfg = parse_tlc_cfg("SPECIFICATION FairSpec\nINVARIANT Safe\n")
        init_op, next_op = resolve_spec_init_next(cfg, merged)
        self.assertEqual((init_op, next_op), ("Init", "Step"))

        # Ambiguous multiple Init or Next candidates rejected
        ambig = parse_tla_module(
            "---- MODULE Ambig ----\nVARIABLE x\nI1 == x = 0\nI2 == x = 1\n"
            "N1 == x' = 1\nN2 == x' = 0\n"
            "BadInit == I1 /\\ I2 /\\ [][N1]_x\n"
            "BadNext == I1 /\\ [][N1]_x /\\ [][N2]_x\n"
            "LeadTemp == []I1 /\\ [][N1]_x\n====\n")
        a_ops = ambig.operators
        with self.assertRaisesRegex(FormalGateError, r"ambiguous|multiple"):
            resolve_spec_init_next(parse_tlc_cfg("SPECIFICATION BadInit\n"),
                                   a_ops)
        with self.assertRaisesRegex(FormalGateError, r"ambiguous|multiple"):
            resolve_spec_init_next(parse_tlc_cfg("SPECIFICATION BadNext\n"),
                                   a_ops)
        with self.assertRaisesRegex(FormalGateError, r"Init"):
            resolve_spec_init_next(parse_tlc_cfg("SPECIFICATION LeadTemp\n"),
                                   a_ops)
        with self.assertRaisesRegex(FormalGateError, r"No VARIABLE"):
            empty_m = parse_tla_module("---- MODULE E ----\nA == 1\n====\n")
            collect_transitive_variables("E", {"E": empty_m})
        with self.assertRaisesRegex(FormalGateError, r"not found"):
            collect_transitive_variables("Missing", mods)
        with self.assertRaisesRegex(FormalGateError, r"not defined"):
            resolve_spec_init_next(parse_tlc_cfg("INIT NoInit\nNEXT Step\n"),
                                   merged)
        with self.assertRaisesRegex(FormalGateError, r"missing SPECIFICATION"):
            resolve_spec_init_next(TlcCfgSpec(), merged)
        with self.assertRaisesRegex(FormalGateError, r"not defined"):
            resolve_spec_init_next(parse_tlc_cfg("SPECIFICATION NoSpec\n"),
                                   merged)


class TlcDisjunctSplitterTest(unittest.TestCase):
    """Covers `tlc_disjuncts` splitting, `ScopedActionContext`, & `[192]`/`[193]`."""

    def test_unparenthesized_prefix_scopes_and_interleaved_frames(self) -> None:
        # [192] & [193]: leading `\E` before `LET` inside unparenthesized body
        mod = parse_tla_module("""---- MODULE S ----
VARIABLE x
Next ==
  \\E k \\in {1, 2} :
    LET nxt == k + 1 IN
      \\/ x = 0 /\\ x' = nxt
      \\/ x = 1 /\\ x' = k
====
""")
        disj = decompose_next_disjuncts("Next", mod.operators, frozenset({"x"}))
        self.assertEqual(len(disj), 2)
        frames = disj[0].context.frames
        self.assertIsInstance(frames[0], ExistentialBinder)
        self.assertIsInstance(frames[1], LetFrame)
        self.assertEqual(disj[0].context.all_params(), ("k",))

    def test_if_then_else_and_forall_not_shredded_by_infix_cut(self) -> None:
        # [192]: `\/` inside `IF ... THEN A \/ B ELSE C` MUST NOT drop guard!
        mod = parse_tla_module("""---- MODULE IfMod ----
VARIABLE x
Next == IF x = 0 THEN x' = 1 \\/ x' = 2 ELSE x' = 0
====
""")
        disj = decompose_next_disjuncts("Next", mod.operators, frozenset({"x"}))
        self.assertEqual(len(disj), 1)
        self.assertTrue(disj[0].body.startswith("IF x = 0"))

    def test_cartesian_conjunction_and_wrapper_inlining(self) -> None:
        mod = parse_tla_module("""---- MODULE Cart ----
VARIABLE x, y
SubWrap == LET d == 1 IN (x' = d \\/ x' = d + 1)
Next == (x' = 1 \\/ x' = 2) /\\ (y' = 0 \\/ y' = 1) \\/ SubWrap
====
""")
        disj = decompose_next_disjuncts("Next", mod.operators,
                                        frozenset({"x", "y"}))
        # (2 * 2 from Cartesian `(A \/ B) /\ (C \/ D)`) + 2 from SubWrap = 6
        self.assertEqual(len(disj), 6)
        self.assertTrue(any(d.is_nested_in_conjunction for d in disj))

    def test_tuple_existential_and_scoped_context_helpers(self) -> None:
        ex = ExistentialBinder(("a", "b"), "<<a, b>>", "S")
        ctx = ScopedActionContext(lets=("l == 1",), existentials=(ex,))
        self.assertEqual(ctx.all_params(), ("a", "b"))
        self.assertEqual(len(ctx.frames), 2)
        ctx2 = ctx.with_conjuncts(("x = 0",), (3,))
        self.assertEqual(ctx2.enclosing_conjuncts, ("x = 0",))
        self.assertEqual(ctx2.enclosing_conjunct_cols, (3,))

        mod = parse_tla_module("""---- MODULE Tpl ----
VARIABLE x
Act(a, b) == x' = a + b
Next == \\E <<a, b>> \\in S : Act(a, b)
====
""")
        disj = decompose_next_disjuncts("Next", mod.operators, frozenset({"x"}))
        self.assertEqual(len(disj), 1)
        self.assertEqual(disj[0].context.all_params(), ("a", "b"))
        self.assertEqual(disj[0].name, "Act")


class TlcDifferentialAndParityTest(unittest.TestCase):
    """Covers `tlc_spec_analysis` parity checks (`[195]`–`[200]`, `[203]`)."""

    def test_override_assume_local_and_fn_domain_parity_caught(self) -> None:
        # [195] CONSTANT Op <- Override RHS tampering
        b_mod = parse_tla_module("""---- MODULE B ----
EXTENDS Naturals
CONSTANT N
VARIABLE x
MyVal == 5
F[k \\in 1..2] == k
Init == x = 0
Next == x' = x + 1
Safe == x <= N /\\ F[1] = 1
====
""")
        f_bad_override = parse_tla_module(b_mod_src := """---- MODULE F ----
EXTENDS Naturals
CONSTANT N
VARIABLE x
MyVal == 999
F[k \\in 1..2] == k
Init == x = 0
Next == x' = x + 1
Safe == x <= N /\\ F[1] = 1
====
""")
        del b_mod_src
        cfg = parse_tlc_cfg(
            "CONSTANT N <- MyVal\nINIT Init\nNEXT Next\nINVARIANT Safe\n")
        with self.assertRaisesRegex(FormalGateError, r"MyVal differs"):
            assert_shared_tla_environment_defs({"B": b_mod},
                                               cfg, {"F": f_bad_override},
                                               cfg,
                                               buggy_root_module="B",
                                               fixed_root_module="F")

        # [203] Function-operator header domain `[k \in 1..3]` vs `[k \in 1..2]`
        f_bad_dom = parse_tla_module("""---- MODULE F ----
EXTENDS Naturals
CONSTANT N
VARIABLE x
MyVal == 5
F[k \\in 1..3] == k
Init == x = 0
Next == x' = x + 1
Safe == x <= N /\\ F[1] = 1
====
""")
        with self.assertRaisesRegex(FormalGateError, r"operator B!F differs"):
            assert_shared_tla_environment_defs({"B": b_mod},
                                               cfg, {"F": f_bad_dom},
                                               cfg,
                                               buggy_root_module="B",
                                               fixed_root_module="F")

    def test_named_assume_and_local_extended_helper_parity_caught(self) -> None:
        # [196] named ASSUME body tamper
        b = parse_tla_module(
            "---- MODULE B ----\nCONSTANT K\nVARIABLE x\n"
            "ASSUME Pos == K > 0\nInit == x = 0\nNext == x' = 1\nSafe == x >= 0\n====\n"
        )
        f = parse_tla_module(
            "---- MODULE F ----\nCONSTANT K\nVARIABLE x\n"
            "ASSUME Pos == K >= 0\nInit == x = 0\nNext == x' = 1\nSafe == x >= 0\n====\n"
        )
        cfg = parse_tlc_cfg("INIT Init\nNEXT Next\nINVARIANT Safe\n")
        with self.assertRaisesRegex(FormalGateError, r"ASSUME/AXIOM mismatch"):
            assert_shared_tla_environment_defs({"B": b},
                                               cfg, {"F": f},
                                               cfg,
                                               buggy_root_module="B",
                                               fixed_root_module="F")

        # [197] LOCAL helper inside EXTENDS module tampered
        hb = parse_tla_module(
            "---- MODULE H ----\nVARIABLE x\nLOCAL Guard == x <= 1\n"
            "Safe == Guard\n====\n")
        hf = parse_tla_module(
            "---- MODULE H ----\nVARIABLE x\nLOCAL Guard == TRUE\n"
            "Safe == Guard\n====\n")
        root = parse_tla_module(
            "---- MODULE R ----\nEXTENDS H\nInit == x = 0\nNext == x' = 1\n====\n"
        )
        with self.assertRaisesRegex(FormalGateError, r"H!Guard differs"):
            assert_shared_tla_environment_defs({
                "R": root,
                "H": hb
            },
                                               cfg, {
                                                   "R": root,
                                                   "H": hf
                                               },
                                               cfg,
                                               buggy_root_module="R",
                                               fixed_root_module="R")

        # [205] LOCAL helper inside INSTANCE module tampered
        ib = parse_tla_module(
            "---- MODULE Sub ----\nVARIABLE x\nLOCAL Priv == x <= 1\n"
            "Safe == Priv\nStep == x' = 2\n====\n")
        if_bad = parse_tla_module(
            "---- MODULE Sub ----\nVARIABLE x\nLOCAL Priv == TRUE\n"
            "Safe == Priv\nStep == x' = 1\n====\n")
        mr = parse_tla_module(
            "---- MODULE M ----\nVARIABLE x\nS == INSTANCE Sub\n"
            "Init == x = 0\nNext == S!Step\nInv == S!Safe\n====\n")
        icfg = parse_tlc_cfg("INIT Init\nNEXT Next\nINVARIANT Inv\n")
        with self.assertRaisesRegex(FormalGateError, r"Sub!Priv differs"):
            assert_shared_tla_environment_defs({
                "M": mr,
                "Sub": ib
            },
                                               icfg, {
                                                   "M": mr,
                                                   "Sub": if_bad
                                               },
                                               icfg,
                                               buggy_root_module="M",
                                               fixed_root_module="M")

        # Tampered `WITH` substitution inside `S == INSTANCE Sub WITH x <- ...`
        mr_with_b = parse_tla_module(
            "---- MODULE M ----\nVARIABLE x\nS == INSTANCE Sub WITH x <- x\n"
            "Init == x = 0\nNext == S!Step\nInv == S!Safe\n====\n")
        mr_with_f = parse_tla_module(
            "---- MODULE M ----\nVARIABLE x\nS == INSTANCE Sub WITH x <- 0\n"
            "Init == x = 0\nNext == S!Step\nInv == S!Safe\n====\n")
        self.assertIn("S", mr_with_b.operators)
        with self.assertRaisesRegex(FormalGateError, r"M!S differs"):
            assert_shared_tla_environment_defs({
                "M": mr_with_b,
                "Sub": ib
            },
                                               icfg, {
                                                   "M": mr_with_f,
                                                   "Sub": ib
                                               },
                                               icfg,
                                               buggy_root_module="M",
                                               fixed_root_module="M")
        # Renamed `BuggyInit != FixedInit` with identical body allowed
        ren_b = parse_tla_module(
            "---- MODULE R ----\nCONSTANT C\nVARIABLE x\n"
            "Helper == C > 0\nASSUME Helper\n"
            "Sym == {}\nBInit == x = 0\nBNext == x' = 1\nSafe == x >= 0\n====\n"
        )
        ren_f = parse_tla_module(
            "---- MODULE R ----\nCONSTANT C\nVARIABLE x\n"
            "Helper == C > 0\nASSUME Helper\n"
            "Sym == {}\nFInit == x = 0\nFNext == x' = 1\nSafe == x >= 0\n====\n"
        )
        c_b = parse_tlc_cfg(
            "INIT BInit\nNEXT BNext\nINVARIANT Safe\nSYMMETRY Sym\n")
        c_f = parse_tlc_cfg(
            "INIT FInit\nNEXT FNext\nINVARIANT Safe\nSYMMETRY Sym\n")
        assert_shared_tla_environment_defs({"R": ren_b},
                                           c_b, {"R": ren_f},
                                           c_f,
                                           buggy_root_module="R",
                                           fixed_root_module="R")
        # Missing operator referenced by .cfg rejected on Buggy and Fixed
        bad_cfg = parse_tlc_cfg(
            "INIT BInit\nNEXT BNext\nINVARIANT Safe\nINVARIANT MissingInv\n")
        with self.assertRaisesRegex(FormalGateError, r"missing operator"):
            assert_shared_tla_environment_defs({"R": ren_b},
                                               bad_cfg, {"R": ren_f},
                                               c_f,
                                               buggy_root_module="R",
                                               fixed_root_module="R")
        with self.assertRaisesRegex(FormalGateError, r"missing operator"):
            assert_shared_tla_environment_defs(
                {"R": ren_b},
                parse_tlc_cfg("INIT BInit\nNEXT BNext\nINVARIANT Safe\n"),
                {"R": ren_f},
                parse_tlc_cfg(
                    "INIT FInit\nNEXT FNext\nINVARIANT Safe\nINVARIANT Ghost\n"
                ),
                buggy_root_module="R",
                fixed_root_module="R")

    def test_deleted_parameterized_disjunct_and_per_variable_obligations(
            self) -> None:
        # [199] Dropping `Act(2)` while `Act(1)` remains MUST emit obligation!
        bug = parse_tla_module("""---- MODULE B ----
VARIABLE x, y
Init == x = 0 /\\ y = 0
Act(k) == x' = k /\\ y' = k
Next == Act(1) \\/ Act(2)
Safe == x <= 1
====
""")
        fix = parse_tla_module("""---- MODULE F ----
VARIABLE x, y
Init == x = 0 /\\ y = 0
Act(k) == x' = k /\\ y' = y
Next == Act(1)
Safe == x <= 1
====
""")
        cfg = parse_tlc_cfg("INIT Init\nNEXT Next\nINVARIANT Safe\n")
        impact = analyze_differential_impact({"B": bug},
                                             cfg, {"F": fix},
                                             cfg,
                                             buggy_root_module="B",
                                             fixed_root_module="F")
        self.assertEqual(len(impact.deleted_disjuncts), 1)
        self.assertEqual(impact.deleted_disjuncts[0].body, "Act(2)")
        # [200] Separate per-variable obligations emitted for `x` and `y`
        targets = {o.target_var: o for o in impact.deleted_obligations}
        self.assertEqual(set(targets), {"x", "y"})
        self.assertEqual(len(targets["x"].surviving_target_disjuncts), 1)
        # `y' = y` is an identity frame so NO surviving disjunct mutates `y`!
        self.assertEqual(targets["y"].surviving_target_disjuncts, ())

    def test_single_module_parity_and_var_const_init_mismatches(self) -> None:
        src = """---- MODULE Dual ----
CONSTANT K
VARIABLE x
Init == x = 0
BugNext == x' = 2
FixNext == x' = 1
BugSpec == Init /\\ [][BugNext]_x
FixSpec == Init /\\ [][FixNext]_x
Safe == x <= 1
====
"""
        m = parse_tla_module(src)
        b_cfg = parse_tlc_cfg("SPECIFICATION BugSpec\nINVARIANT Safe\n")
        f_cfg = parse_tlc_cfg("SPECIFICATION FixSpec\nINVARIANT Safe\n")
        parity = assert_shared_tla_environment_defs({"Dual": m},
                                                    b_cfg, {"Dual": m},
                                                    f_cfg,
                                                    buggy_root_module="Dual",
                                                    fixed_root_module="Dual")
        self.assertTrue(parity.single_module_mode)

        m_var = parse_tla_module(
            "---- MODULE B ----\nVARIABLE x, y\nInit == x = 0\n"
            "Next == x' = 1\nSafe == TRUE\n====\n")
        with self.assertRaisesRegex(FormalGateError, r"VARIABLE mismatch"):
            assert_shared_tla_environment_defs(
                {"Dual": m},
                b_cfg, {"B": m_var},
                parse_tlc_cfg("INIT Init\nNEXT Next\nINVARIANT Safe\n"),
                buggy_root_module="Dual",
                fixed_root_module="B")
        m_const = parse_tla_module(
            "---- MODULE B ----\nCONSTANT Z\nVARIABLE x\nInit == x = 0\n"
            "Next == x' = 1\nSafe == TRUE\n====\n")
        with self.assertRaisesRegex(FormalGateError, r"CONSTANT declaration"):
            assert_shared_tla_environment_defs(
                {"Dual": m},
                b_cfg, {"B": m_const},
                parse_tlc_cfg("INIT Init\nNEXT Next\nINVARIANT Safe\n"),
                buggy_root_module="Dual",
                fixed_root_module="B")
        m_init = parse_tla_module(src.replace("Init == x = 0", "Init == x = 1"))
        with self.assertRaisesRegex(FormalGateError, r"INIT operator mismatch"):
            assert_shared_tla_environment_defs({"Dual": m},
                                               b_cfg, {"Dual": m_init},
                                               f_cfg,
                                               buggy_root_module="Dual",
                                               fixed_root_module="Dual")


class TlcOutputAndVerdictTest(unittest.TestCase):
    """Covers `tlc_output` & `tlc_verdict` (`[194]`, `[202]`, `[204]`, `[218]`)."""

    def test_exit_codes_composed_and_instance_coverage_parsed(self) -> None:
        self.assertEqual(
            TLC_ASSERT_EXIT_CODES,
            frozenset({
                TLC_EXIT_ASSERT_INIT,
                TLC_EXIT_ASSERT_INV,
                TLC_EXIT_ASSERT_NEXT,
            }),
        )
        self.assertIn(TLC_EXIT_DEADLOCK, TLC_VIOLATION_EXIT_CODES)
        # [218] `INSTANCE`-qualified `<Sub!Step ...>` parsed
        out = parse_tlc_output(
            "The coverage statistics at 2026-11-20 00:00:00\n"
            "<Sub!Step line 5, col 1 to line 5, col 9 of module M>: 2:3\n"
            "<<Alt line 6, col 1 to line 6, col 8 of module M (6 1 6 8)>>: 0:4\n"
            "End of statistics.\n"
            "5 states generated, 3 distinct states found.\n"
            "The depth of the complete state graph search is 2.\n",
            "",
            returncode=TLC_EXIT_OK,
        )
        self.assertEqual(out.distinct_states, 3)
        self.assertEqual(out.depth, 2)
        self.assertEqual(out.coverage[0].action_name, "Sub!Step")
        self.assertEqual(lookup_action_coverage(out.coverage, "Sub!Step"),
                         (2, 3))
        self.assertEqual(out.coverage[1].sub_span, (6, 1, 6, 8))

    def test_ambiguous_sibling_coverage_forces_exact_false(self) -> None:
        # [194] Live sibling must NOT mark a dead/stuttering sibling exact=True!
        disj = ActionDisjunct(
            disjunct_id="Act#0",
            name="Act",
            tlc_action_name="Act",
            body="Act(1)",
            normalized_body="Act ( 1 )",
            context=ScopedActionContext(),
            referenced_ops=frozenset({"Act"}),
            mutated_vars=frozenset({"x"}),
            start_line=10,
            end_line=10,
        )
        rows = (_cov_line("Act", 5, 3, 5),)
        res_dup = lookup_disjunct_coverage(
            rows,
            disj,
            name_counts=MappingProxyType({"Act": 2}),
            tlc_action_counts=MappingProxyType({"Act": 2}),
        )
        self.assertEqual(res_dup, DisjunctCoverage(3, 5, False))
        res_uniq = lookup_disjunct_coverage(
            rows,
            disj,
            name_counts=MappingProxyType({"Act": 1}),
            tlc_action_counts=MappingProxyType({"Act": 1}),
        )
        self.assertTrue(res_uniq.is_exact)
        # Disambiguation via sub-span & header-span matching (anonymous disjunct)
        anon = ActionDisjunct(
            disjunct_id="Next#0",
            name=None,
            tlc_action_name="Next",
            body="x' = 1",
            normalized_body="x ' = 1",
            context=ScopedActionContext(),
            referenced_ops=frozenset(),
            mutated_vars=frozenset({"x"}),
            start_line=10,
            end_line=12,
        )
        sub_rows = (_cov_line("Next", 8, 2, 4, sub=(10, 1, 12, 8)),)
        self.assertEqual(
            lookup_disjunct_coverage(sub_rows,
                                     anon,
                                     tlc_action_counts=MappingProxyType(
                                         {"Next": 1})),
            DisjunctCoverage(2, 4, True),
        )
        hdr_rows = (_cov_line("Next", 10, 1, 2, end_line=12),)
        self.assertEqual(
            lookup_disjunct_coverage(hdr_rows,
                                     anon,
                                     tlc_action_counts=MappingProxyType(
                                         {"Next": 1})),
            DisjunctCoverage(1, 2, True),
        )
        # Dead disjunct in Phase-1 planner fails closed
        mod_b = parse_tla_module(
            "---- MODULE B ----\nVARIABLE x\nInit == x = 0\n"
            "Inc == x' = 2\nNext == Inc\nSafe == x <= 1\n====\n")
        mod_f = parse_tla_module(
            "---- MODULE F ----\nVARIABLE x\nInit == x = 0\n"
            "Inc == x' = 1\nNext == Inc\nSafe == x <= 1\n====\n")
        cfg_m = parse_tlc_cfg("INIT Init\nNEXT Next\nINVARIANT Safe\n")
        imp_m = analyze_differential_impact({"B": mod_b},
                                            cfg_m, {"F": mod_f},
                                            cfg_m,
                                            buggy_root_module="B",
                                            fixed_root_module="F")
        with self.assertRaisesRegex(FormalGateError, r"never fired"):
            plan_phase1_coverage(imp_m, ())

    def test_action_property_accepted_on_both_rc12_and_rc13(self) -> None:
        # [202] Action property violation verified on BOTH exit codes 12 and 13
        stdout = ("Error: Action property StepProp is violated.\n"
                  "The behavior up to this point is:\n"
                  "State 1: x = 0\n"
                  "State 2: x = 2\n")
        cfg = parse_tlc_cfg("INIT Init\nNEXT Next\nPROPERTY StepProp\n")
        for rc in (TLC_EXIT_SAFETY, TLC_EXIT_LIVENESS):
            parsed = parse_tlc_output(stdout, "", returncode=rc)
            self.assertEqual(parsed.violated_kind,
                             TlcViolationKind.ACTION_PROPERTY)
            self.assertEqual(
                verify_expected_violation(parsed, cfg, target="StepProp"),
                "StepProp",
            )
        p_wrong = parse_tlc_output(stdout, "", returncode=TLC_EXIT_SAFETY)
        with self.assertRaisesRegex(FormalGateError, r"unrelated action"):
            verify_expected_violation(p_wrong, cfg, target="OtherProp")

    def test_assert_word_boundary_matching_and_same_line_parse(self) -> None:
        # [204] Same-line `was: "msg"`, reject blank target, avoid substring hit
        same_line = parse_tlc_output(
            'Error: The first argument of Assert evaluated to FALSE; '
            'the second argument was: "overflow_err"\n',
            "",
            returncode=TLC_EXIT_ASSERT_INV,
        )
        cfg = parse_tlc_cfg("INIT Init\nNEXT Next\n")
        with self.assertRaisesRegex(FormalGateError, r"cannot be blank"):
            verify_expected_violation(same_line, cfg, target="  ")
        with self.assertRaisesRegex(FormalGateError, r"does not match"):
            verify_expected_violation(same_line, cfg, target="flow")
        self.assertEqual(
            verify_expected_violation(same_line, cfg, target="overflow_err"),
            "overflow_err",
        )
        next_line = parse_tlc_output(
            "Error: The first argument of Assert evaluated to FALSE; "
            'the second argument was:\n"tag_ok bad"\n',
            "",
            returncode=TLC_EXIT_ASSERT_NEXT,
        )
        self.assertEqual(
            verify_expected_violation(next_line, cfg, target="tag_ok"),
            "tag_ok",
        )

    def test_passing_non_vacuous_and_run_result_from_invocation(self) -> None:
        p_to = parse_tlc_output("", "", returncode=0, timed_out=True)
        with self.assertRaisesRegex(FormalGateError, r"timed out"):
            assert_passing_non_vacuous(p_to)
        p_bad = parse_tlc_output("Error: Deadlock reached.", "", returncode=11)
        with self.assertRaisesRegex(FormalGateError, r"rc=11"):
            assert_passing_non_vacuous(p_bad)
        p_vac_s = parse_tlc_output(
            "1 states generated, 1 distinct states found.\n"
            "The depth of the complete state graph search is 2.\n",
            "",
            returncode=0,
        )
        with self.assertRaisesRegex(FormalGateError, r"distinct_states=1"):
            assert_passing_non_vacuous(p_vac_s)
        p_vac_d = parse_tlc_output(
            "3 states generated, 3 distinct states found.\n"
            "The depth of the complete state graph search is 1.\n",
            "",
            returncode=0,
        )
        with self.assertRaisesRegex(FormalGateError, r"depth=1"):
            assert_passing_non_vacuous(p_vac_d)
        p_ok = parse_tlc_output(
            "3 states generated, 3 distinct states found.\n"
            "The depth of the complete state graph search is 2.\n",
            "",
            returncode=0,
        )
        assert_passing_non_vacuous(p_ok)
        dto = TlcRunResult.from_invocation(
            passed=True,
            command=["java"],
            duration_sec=0.1,
            stdout="",
            stderr="",
            parsed=p_ok,
            cfg=TlcCfgSpec(),
            matched_target=None,
            all_variables=("x",),
        )
        self.assertEqual(dto.distinct_states, 3)
        self.assertEqual(dto.with_dot_path("/tmp/a.dot").dot_path, "/tmp/a.dot")


class TlcCompanionBuilderTest(unittest.TestCase):
    """Covers `tlc_companion` 2D bullet padding, interleaved `LET`/`\\E`, & plan."""

    def test_companion_avoids_var_const_param_collisions_and_orders_frames(
            self) -> None:
        # [193] + [201]: nested `LET` inside `\E` stays INSIDE `\E` in `_CompanionNext`
        src = """---- MODULE Comp ----
CONSTANT C
VARIABLE _TlcOracleAllVars, x
Init == x = 0 /\\ _TlcOracleAllVars = 0
Next ==
  \\E k \\in {1, 2} :
    LET d == k + 1 IN
      \\/ /\\ x = 0
         /\\ x' = d
      \\/ /\\ x = 1
         /\\ x' = 0
Safe == x <= 3
====
"""
        mod = parse_tla_module(src)
        cfg = parse_tlc_cfg(
            "CONSTANT C = 1\nINIT Init\nNEXT Next\nINVARIANT Safe\n"
            "PROPERTY Live\n")
        disj = decompose_next_disjuncts("Next", mod.operators,
                                        frozenset({"_TlcOracleAllVars", "x"}))
        bundle = build_companion_spec(
            src,
            mod,
            cfg,
            init_op="Init",
            next_op="Next",
            target_disjuncts=disj,
            var_progress_targets=((disj[0], "x"),),
            variables=("_TlcOracleAllVars", "x"),
        )
        # Collision with variable name `_TlcOracleAllVars` yields suffixed op.
        self.assertEqual(bundle.all_vars_op, "_TlcOracleAllVars_1")
        next_line = [
            ln for ln in bundle.tla_text.splitlines()
            if ln.startswith("_CompanionNext") or "\\E k" in ln
        ]
        joined = "\n".join(next_line)
        self.assertLess(joined.index("\\E k"), joined.index("LET d == k + 1"))
        self.assertIn("(x' /= x)", bundle.tla_text)
        self.assertNotIn("PROPERTY", bundle.cfg_text)
        self.assertIn("CHECK_DEADLOCK FALSE", bundle.cfg_text)

    def test_synthesize_all_vars_rejects_empty_and_handles_plan_freeze(
            self) -> None:
        with self.assertRaisesRegex(FormalGateError, r"empty variable list"):
            synthesize_all_vars_operator(())
        defn = synthesize_all_vars_operator(("x", "y"), op_name="_All")
        self.assertEqual(defn, "_All == <<x, y>>")
        plan = Phase1CoveragePlan(
            fast_passed_ids=["a"],  # type: ignore[arg-type]
            need_all=(),
            deleted_checks=(),
            need_any_groups=(),
            companion_targets=[],  # type: ignore[arg-type]
        )
        self.assertIsInstance(plan.fast_passed_ids, tuple)

    def test_empty_impact_defaults_to_all_mode_and_verify_companion(
            self) -> None:
        mod = parse_tla_module("""---- MODULE Same ----
VARIABLE x
Init == x = 0
Next == x = 0 /\\ x' = 1
Safe == x <= 1
====
""")
        cfg = parse_tlc_cfg("INIT Init\nNEXT Next\nINVARIANT Safe\n")
        impact = analyze_differential_impact({"Same": mod},
                                             cfg, {"Same": mod},
                                             cfg,
                                             buggy_root_module="Same",
                                             fixed_root_module="Same")
        plan = plan_phase1_coverage(impact, ())
        res = fast_pass_coverage_result(impact, plan)
        # [219] Empty impacted/deleted sets report ALL instead of ANY
        self.assertEqual(res.quantifier_mode, QuantifierMode.ALL)

        # Missing firing in companion fails closed
        bundle = build_companion_spec(
            "---- MODULE Same ----\nVARIABLE x\nInit == x = 0\n"
            "Next == x = 0 /\\ x' = 1\n====\n",
            mod,
            cfg,
            init_op="Init",
            next_op="Next",
            target_disjuncts=impact.fixed_disjuncts,
            variables=("x",),
        )
        p2 = Phase1CoveragePlan(
            fast_passed_ids=(),
            need_all=impact.fixed_disjuncts,
            deleted_checks=(),
            need_any_groups=(),
            companion_targets=impact.fixed_disjuncts,
        )
        with self.assertRaisesRegex(FormalGateError,
                                    r"failed non-stuttering check"):
            verify_companion_coverage(impact, p2, bundle, ())
        ok_cov = (_cov_line("_Progress_0", 8, 0, 1, mod="Same"),)
        ok_res = verify_companion_coverage(impact, p2, bundle, ok_cov)
        self.assertEqual(ok_res.companion_checked_disjuncts, ("Next#0",))

    def test_companion_rejects_empty_targets_and_checks_deleted_fail(
            self) -> None:
        mod = parse_tla_module("---- MODULE D ----\nVARIABLE x\nInit == x = 0\n"
                               "Inc == x = 0 /\\ x' = 1\n"
                               "Next == Inc\nSafe == x <= 1\n====\n")
        cfg = parse_tlc_cfg("INIT Init\nNEXT Next\nINVARIANT Safe\n")
        with self.assertRaisesRegex(FormalGateError, r"at least one target"):
            build_companion_spec("---- MODULE D ----\n====",
                                 mod,
                                 cfg,
                                 init_op="Init",
                                 next_op="Next",
                                 variables=("x",))
        bug = parse_tla_module(
            "---- MODULE B ----\nVARIABLE x, y\nInit == x = 0 /\\ y = 0\n"
            "Bad == x' = 2 /\\ y' = 2\n"
            "Keep == y = 0 /\\ y' = 1 /\\ x' = x\n"
            "Next == Bad \\/ Keep\nSafe == x <= 1\n====\n")
        fix = parse_tla_module(
            "---- MODULE F ----\nVARIABLE x, y\nInit == x = 0 /\\ y = 0\n"
            "Keep == y = 0 /\\ y' = 1 /\\ x' = x\n"
            "Next == Keep\nSafe == x <= 1\n====\n")
        imp = analyze_differential_impact({"B": bug},
                                          cfg, {"F": fix},
                                          cfg,
                                          buggy_root_module="B",
                                          fixed_root_module="F")
        with self.assertRaisesRegex(
                FormalGateError, r"no surviving FixedNext disjunct mutates it"):
            plan_phase1_coverage(imp, ())

    def test_verdict_exhaustive_rejection_branches(self) -> None:
        cfg_two = parse_tlc_cfg(
            "INIT Init\nNEXT Next\nPROPERTY P1\nPROPERTY P2\n")
        cfg_one = parse_tlc_cfg("INIT Init\nNEXT Next\nPROPERTY P1\n")
        timed = parse_tlc_output("", "", returncode=0, timed_out=True)
        with self.assertRaisesRegex(FormalGateError, r"timed out"):
            verify_expected_violation(timed, cfg_one, target="P1")
        with self.assertRaisesRegex(FormalGateError, r"expected deadlock"):
            verify_expected_violation(parse_tlc_output("",
                                                       "",
                                                       returncode=TLC_EXIT_OK),
                                      cfg_one,
                                      expect_deadlock=True)
        with self.assertRaisesRegex(FormalGateError, r"unexpected DEADLOCK"):
            verify_expected_violation(parse_tlc_output(
                "Error: Deadlock reached.", "", returncode=TLC_EXIT_DEADLOCK),
                                      cfg_one,
                                      target="P1")
        # rc=12 without invariant error / without trace / wrong invariant name
        with self.assertRaisesRegex(FormalGateError,
                                    r"did not report an invariant"):
            verify_expected_violation(parse_tlc_output(
                "weird failure", "", returncode=TLC_EXIT_SAFETY),
                                      cfg_one,
                                      target="Inv")
        with self.assertRaisesRegex(FormalGateError,
                                    r"lacks a counterexample trace"):
            verify_expected_violation(parse_tlc_output(
                "Error: Invariant Inv is violated.\n",
                "",
                returncode=TLC_EXIT_SAFETY),
                                      cfg_one,
                                      target="Inv")
        with self.assertRaisesRegex(FormalGateError, r"lacks a counterexample"):
            verify_expected_violation(parse_tlc_output(
                "Error: Action property Step is violated.\n",
                "",
                returncode=TLC_EXIT_SAFETY),
                                      cfg_one,
                                      target="Step")
        with self.assertRaisesRegex(FormalGateError, r"unrelated invariant"):
            verify_expected_violation(parse_tlc_output(
                "Error: Invariant Other is violated.\nState 1: x = 0\n",
                "",
                returncode=TLC_EXIT_SAFETY),
                                      cfg_one,
                                      target="Safe")
        # rc=13 generic temporal property with multiple vs single vs none
        gen_live = parse_tlc_output(
            "Error: Temporal properties were violated.\n"
            "State 1: x = 0\n",
            "",
            returncode=TLC_EXIT_LIVENESS)
        self.assertEqual(
            verify_expected_violation(gen_live, cfg_two, target="Temporal"),
            "Temporal")
        self.assertEqual(
            verify_expected_violation(gen_live, cfg_one, target="P1"), "P1")
        with self.assertRaisesRegex(FormalGateError, r"2 PROPERTY entry"):
            verify_expected_violation(gen_live, cfg_two, target="P1")
        with self.assertRaisesRegex(FormalGateError,
                                    r"did not report a property"):
            verify_expected_violation(parse_tlc_output(
                "other", "", returncode=TLC_EXIT_LIVENESS),
                                      cfg_one,
                                      target="P1")
        # Assert codes without message and generic meta target
        with self.assertRaisesRegex(FormalGateError, r"lacks a TLC!Assert"):
            verify_expected_violation(parse_tlc_output(
                "oops", "", returncode=TLC_EXIT_ASSERT_INIT),
                                      cfg_one,
                                      target="Assert")
        ok_assert = parse_tlc_output(
            "Error: The first argument of Assert evaluated to FALSE; "
            "the second argument was: 42\n",
            "",
            returncode=TLC_EXIT_ASSERT_INV)
        self.assertEqual(
            verify_expected_violation(ok_assert, cfg_one, target="Assert"),
            "Assert")
        self.assertEqual(
            verify_expected_violation(ok_assert, cfg_one, target="42"), "42")
        # Unrecognized exit code prints exact set
        with self.assertRaisesRegex(FormalGateError, r"expected exit code in"):
            verify_expected_violation(parse_tlc_output("syntax err",
                                                       "",
                                                       returncode=255),
                                      cfg_one,
                                      target="P1")
        # Invariant violated by initial state
        init_inv = parse_tlc_output(
            "Error: Invariant InitSafe is violated by the initial state:\n"
            "x = 0\n",
            "",
            returncode=TLC_EXIT_SAFETY)
        self.assertEqual(
            verify_expected_violation(init_inv, cfg_one, target="InitSafe"),
            "InitSafe")


if __name__ == "__main__":
    unittest.main()
