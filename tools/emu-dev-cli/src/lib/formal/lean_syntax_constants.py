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
"""Pure zero-I/O closed allowlists, regexes, and constants for Lean oracle."""

from __future__ import annotations

from enum import Enum
import re
from typing import Final

__PURE_ZERO_IO__: Final[bool] = True

ALLOWED_IMPORT_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:Init|Std)(?:\.[A-Za-z0-9_']+)*$")

ALLOWED_STANDARD_AXIOMS: Final[frozenset[str]] = frozenset({
    "Classical.choice",
    "Quot.sound",
    "propext",
})

# Linear-time matcher rejecting embedded `._native.` segments before suffix.
BV_DECIDE_AXIOM_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:(?!\._native\.)[A-Za-z0-9_'.])+"
    r"\._native\.bv_decide\.ax_(\d+(?:_\d+)*)$")

NATIVE_DECIDE_AXIOM_RE: Final[re.Pattern[str]] = re.compile(
    r"^.*\._native\.(?:native_decide|decide)\..*$")

# Shared declaration modifier prefix reused across `decls` and `rules`.
DECL_MOD_PREFIX_PATTERN: Final[str] = (
    r"(?:@\s*\[[^\]]*\]\s*|"
    r"(?:private|protected|public|meta|noncomputable|partial|unsafe|"
    r"local|scoped)\s+)*")

BANNED_LEAN_KEYWORDS: Final[frozenset[str]] = frozenset(
    "admit axiom builtin_initialize by_elab class constant csimp dbg_trace "
    "declare_syntax_cat elab elab_rules extern implemented_by infix infixl "
    "infixr initialize macro macro_rules native_decide notation ofReduceBool "
    "opaque postfix prefix run_cmd sorry sorryAx syntax trustCompiler "
    "universe universes unsafe variable variables".split())

PRELUDE_OPERATOR_CLASSES: Final[frozenset[str]] = frozenset(
    "Add AndOp Append BEq Coe CoeDep CoeFun CoeHTCT CoeHead CoeOut CoeSort "
    "CoeTC CoeTail Complement Decidable DecidableEq Div EmptyCollection GE GT "
    "GetElem HAdd HAppend HDiv HMod HMul HPow HSub Hashable Inhabited IntCast "
    "LE LT LawfulBEq Max Membership Min Mod Mul NatCast Neg Nonempty OfNat "
    "OfScientific One OrOp Ord Pow Repr ShiftLeft ShiftRight Sub Subsingleton "
    "ToString Xor Zero".split())

FORBIDDEN_PRINT_DECL_KINDS: Final[frozenset[str]] = frozenset(
    {"axiom", "constant", "instance", "opaque"})

GROUND_INDUCTIVE_HEADS: Final[frozenset[str]] = frozenset(
    {"And", "Eq", "Exists", "Iff", "Ne", "Not", "Or"})

WIDE_SCALAR_TYPE_HEADS: Final[frozenset[str]] = frozenset(
    "Array ByteArray Char Float Float32 ISize Int Int16 Int32 Int64 Int8 List "
    "Nat String Substring UInt16 UInt32 UInt64 UInt8 USize Vector".split())

# Closed set of standard dotted `Init`/`Std` typeclass instance owners.
BENIGN_STD_INST_PREFIXES: Final[tuple[str, ...]] = (
    "BitVec.inst",
    "Bool.inst",
    "Char.inst",
    "Fin.inst",
    "Int.inst",
    "Int16.inst",
    "Int32.inst",
    "Int64.inst",
    "Int8.inst",
    "Nat.inst",
    "UInt16.inst",
    "UInt32.inst",
    "UInt64.inst",
    "UInt8.inst",
)

# Exact `Init`/`Std` prelude-owned instance names (closed suffix checking).
BENIGN_STD_INST_NAMES: Final[frozenset[str]] = frozenset(
    "Nat.instOfNat Nat.instAdd Nat.instHAdd Nat.instSub Nat.instHSub "
    "Nat.instMul Nat.instHMul Nat.instDiv Nat.instHDiv Nat.instMod "
    "Nat.instHMod Nat.instLE Nat.instLT Nat.instBEq Nat.instDecidableEq "
    "Nat.instInhabited Nat.instNeZeroSucc Int.instOfNat Int.instAdd "
    "Int.instSub Int.instMul Int.instNeg Int.instLE Int.instLT Int.instBEq "
    "Int.instDecidableEq Bool.instBEq Bool.instDecidableEq Bool.instInhabited "
    "Char.instBEq Char.instDecidableEq Fin.instOfNat Fin.instBEq "
    "Fin.instDecidableEq UInt8.instOfNat UInt16.instOfNat UInt32.instOfNat "
    "UInt64.instOfNat Int8.instOfNat Int16.instOfNat Int32.instOfNat "
    "Int64.instOfNat BitVec.instOfNat BitVec.instAdd BitVec.instSub "
    "BitVec.instMul BitVec.instBEq BitVec.instDecidableEq".split())


class LeanProofMode(str, Enum):
    """Supported formal proof modes audited by the Lean syntax oracle."""

    STANDALONE = "standalone"
    STATE_TRANSITION = "state_transition_proof"
    EQUIVALENCE = "equivalence_proof"
