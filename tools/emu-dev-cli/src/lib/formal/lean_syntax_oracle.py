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
"""Pure zero-I/O Lean 4 syntax, anti-vacuity, and soundness oracle facade.

Re-exports the complete public API from the split `lean_syntax_*` modules so
callers (including `LeanRunner`) only import `lib.formal.lean_syntax_oracle`.
"""

from __future__ import annotations

from typing import Final

from lib.formal.lean_syntax_alpha import (
    MAX_INLINE_CHARS,
    alpha_normalize_lean_expr,
    inline_trivial_aliases,
)
from lib.formal.lean_syntax_axioms import (
    check_explicit_print_for_shadowed_instances,
    classify_axiom_name,
    parse_print_axioms,
    parse_print_axioms_checked,
)
from lib.formal.lean_syntax_bundle import validate_lean_print_bundle
from lib.formal.lean_syntax_constants import (
    ALLOWED_IMPORT_RE,
    ALLOWED_STANDARD_AXIOMS,
    BANNED_LEAN_KEYWORDS,
    BENIGN_STD_INST_NAMES,
    BENIGN_STD_INST_PREFIXES,
    BV_DECIDE_AXIOM_RE,
    DECL_MOD_PREFIX_PATTERN,
    FORBIDDEN_PRINT_DECL_KINDS,
    GROUND_INDUCTIVE_HEADS,
    LeanProofMode,
    NATIVE_DECIDE_AXIOM_RE,
    PRELUDE_OPERATOR_CLASSES,
    WIDE_SCALAR_TYPE_HEADS,
)
from lib.formal.lean_syntax_contracts import (
    validate_differential_pair,
    validate_equivalence_pair,
)
from lib.formal.lean_syntax_decls import (
    expand_binder,
    extract_declared_user_enums,
    extract_surface_declarations,
    find_double_brace_end,
    parse_print_declaration,
    parse_print_declarations,
)
from lib.formal.lean_syntax_evaluator import (
    analyze_lean_source,
    validate_lean_differential_spec,
    validate_lean_equivalence_spec,
)
from lib.formal.lean_syntax_expr import (
    find_depth0_arrow,
    find_depth0_assign,
    find_depth0_colon,
    find_matching_delim,
    is_ident_char,
    normalize_lean_type,
    split_top_level_apps,
    split_top_level_op,
    strip_head_symbol,
    strip_outer_parens,
    strip_univ_suffix,
    tokenize_lean_expr,
    unwrap_leading_fun,
)
from lib.formal.lean_syntax_lexer import (
    MAX_INTERP_DEPTH,
    lex_lean_source,
    line_starts,
    offset_to_line_col,
    strip_guillemets,
)
from lib.formal.lean_syntax_liveness import (
    collect_referenced_definitions,
    count_unshadowed_free_occurrences,
)
from lib.formal.lean_syntax_pinning import (
    build_nontrivial_outcome,
    evaluate_precondition_anti_pinning,
)
from lib.formal.lean_syntax_rules import (
    scan_balanced_scopes,
    scan_banned_patterns,
    validate_imports,
)
from lib.formal.lean_syntax_telescope import (
    check_zero_implicit_prefix_binders,
    classify_param_type,
    extract_pi_domain_params,
    parse_theorem_telescope,
)
from lib.formal.lean_syntax_types import (
    AuxiliaryParameterSensitivityObligation,
    DomainFidelityCheck,
    LeanAxiomCheckResult,
    LeanBinder,
    LeanDeclSummary,
    LeanDifferentialPair,
    LeanEquivalencePair,
    LeanLexerResult,
    LeanParamInfo,
    LeanPrintDecl,
    LeanScopeCheckResult,
    LeanScopeFrame,
    LeanSyntaxVerdict,
    LeanTheoremTelescope,
    LeanViolation,
    NonTrivialOutcomeSpec,
    PreStateProgressOrSensitivityObligation,
    PreconditionAntiPinningVerdict,
)
from lib.formal.lean_syntax_witness import (
    extract_inductive_prop_head,
    validate_conclusion_not_reflexive,
    validate_ground_witness_print,
    validate_prop_alias_body,
)

__PURE_ZERO_IO__: Final[bool] = True

__all__: Final[tuple[str, ...]] = (
    "ALLOWED_IMPORT_RE",
    "ALLOWED_STANDARD_AXIOMS",
    "AuxiliaryParameterSensitivityObligation",
    "BANNED_LEAN_KEYWORDS",
    "BENIGN_STD_INST_NAMES",
    "BENIGN_STD_INST_PREFIXES",
    "BV_DECIDE_AXIOM_RE",
    "DECL_MOD_PREFIX_PATTERN",
    "DomainFidelityCheck",
    "FORBIDDEN_PRINT_DECL_KINDS",
    "GROUND_INDUCTIVE_HEADS",
    "LeanAxiomCheckResult",
    "LeanBinder",
    "LeanDeclSummary",
    "LeanDifferentialPair",
    "LeanEquivalencePair",
    "LeanLexerResult",
    "LeanParamInfo",
    "LeanPrintDecl",
    "LeanProofMode",
    "LeanScopeCheckResult",
    "LeanScopeFrame",
    "LeanSyntaxVerdict",
    "LeanTheoremTelescope",
    "LeanViolation",
    "MAX_INLINE_CHARS",
    "MAX_INTERP_DEPTH",
    "NATIVE_DECIDE_AXIOM_RE",
    "NonTrivialOutcomeSpec",
    "PRELUDE_OPERATOR_CLASSES",
    "PreStateProgressOrSensitivityObligation",
    "PreconditionAntiPinningVerdict",
    "WIDE_SCALAR_TYPE_HEADS",
    "__PURE_ZERO_IO__",
    "alpha_normalize_lean_expr",
    "analyze_lean_source",
    "build_nontrivial_outcome",
    "check_explicit_print_for_shadowed_instances",
    "check_zero_implicit_prefix_binders",
    "classify_axiom_name",
    "classify_param_type",
    "collect_referenced_definitions",
    "count_unshadowed_free_occurrences",
    "evaluate_precondition_anti_pinning",
    "expand_binder",
    "extract_declared_user_enums",
    "extract_inductive_prop_head",
    "extract_pi_domain_params",
    "extract_surface_declarations",
    "find_depth0_arrow",
    "find_depth0_assign",
    "find_depth0_colon",
    "find_double_brace_end",
    "find_matching_delim",
    "inline_trivial_aliases",
    "is_ident_char",
    "lex_lean_source",
    "line_starts",
    "normalize_lean_type",
    "offset_to_line_col",
    "parse_print_axioms",
    "parse_print_axioms_checked",
    "parse_print_declaration",
    "parse_print_declarations",
    "parse_theorem_telescope",
    "scan_balanced_scopes",
    "scan_banned_patterns",
    "split_top_level_apps",
    "split_top_level_op",
    "strip_guillemets",
    "strip_head_symbol",
    "strip_outer_parens",
    "strip_univ_suffix",
    "tokenize_lean_expr",
    "unwrap_leading_fun",
    "validate_conclusion_not_reflexive",
    "validate_differential_pair",
    "validate_equivalence_pair",
    "validate_ground_witness_print",
    "validate_imports",
    "validate_lean_differential_spec",
    "validate_lean_equivalence_spec",
    "validate_lean_print_bundle",
    "validate_prop_alias_body",
)
