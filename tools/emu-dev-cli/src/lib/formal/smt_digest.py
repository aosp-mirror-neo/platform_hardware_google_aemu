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
"""Pure zero-I/O cross-file `SmtEnvironmentDigest` computation."""

from __future__ import annotations

import hashlib
from typing import Final

from lib.formal.smt_closure import transitive_define_fun_deps
from lib.formal.smt_normalize import alpha_normalize_expr
from lib.formal.smt_sexpr import (
    SmtList,
    format_smt_symbol,
    render_sexpr,
    sexpr_signature,
    symbol_name,
)
from lib.formal.smt_types import (
    SmtEnvironmentDigest,
    SmtParsedScript,
    resolved_signature_str,
)

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)


def canonical_decl_str(cmd: SmtList) -> str:
    """Canonicalizes `declare-const x S` and `declare-fun x () S` identically."""
    head = symbol_name(cmd.items[0])
    if head == "declare-const":
        sym = format_smt_symbol(symbol_name(cmd.items[1]) or "")
        return f"(declare-fun {sym} () {sexpr_signature(cmd.items[2])})"
    if head == "declare-fun":
        sym = format_smt_symbol(symbol_name(cmd.items[1]) or "")
        return f"(declare-fun {sym} () {sexpr_signature(cmd.items[3])})"
    return render_sexpr(cmd)


def _feed_len_framed(hasher: "hashlib._Hash", tag: str, value: str) -> None:
    encoded = value.encode("utf-8")
    hasher.update(tag.encode("ascii"))
    hasher.update(b":")
    hasher.update(f"{len(encoded)}".encode("ascii"))
    hasher.update(b":")
    hasher.update(encoded)
    hasher.update(b"\x00")


def compute_environment_digest(
    script: SmtParsedScript,
    *,
    step_fn: str,
    post_state_var: str,
    root_assertion_indices: frozenset[int],
    root_call_args: tuple[str, ...],
) -> tuple[SmtEnvironmentDigest, frozenset[str], frozenset[str]]:
    """Computes cross-file `SmtEnvironmentDigest` and helper partitions.

    Uses injective length-prefixed framing (`tag:len:bytes\\x00`) so quoted
    symbols containing `,` or `=` can never collide on `sha256`.
    """
    other_asserts = [
        script.pre_assertions[i].items[1]
        for i in range(len(script.pre_assertions))
        if i not in root_assertion_indices
    ]
    post_term = script.post_assertion.items[1]
    shared_helpers = transitive_define_fun_deps(script,
                                                [*other_asserts, post_term])
    step_deps = transitive_define_fun_deps(script, (), seed_fn_names=(step_fn,))
    private_helpers = (step_deps - {step_fn}) - shared_helpers
    decl_strs = tuple(
        sorted(canonical_decl_str(c) for c in script.decl_commands))
    pre_strs = tuple(
        sorted(
            alpha_normalize_expr(
                e,
                nullary_ctors=script.declared_nullary_constructors,
                ctor_arities=script.constructor_arities,
                label=script.label,
            ) for e in other_asserts))
    neg_inv = alpha_normalize_expr(
        post_term,
        nullary_ctors=script.declared_nullary_constructors,
        ctor_arities=script.constructor_arities,
        label=script.label,
    )
    helper_map: dict[str, str] = {}
    for hname in sorted(shared_helpers):
        fn = script.define_funs[hname]
        pnames = tuple(p.name for p in fn.params)
        body_norm = alpha_normalize_expr(
            fn.body,
            param_order=pnames,
            nullary_ctors=script.declared_nullary_constructors,
            ctor_arities=script.constructor_arities,
            label=script.label,
        )
        helper_map[hname] = (
            f"{resolved_signature_str(fn, script)} {body_norm}")
    step_sig = resolved_signature_str(script.define_funs[step_fn], script)
    hasher = hashlib.sha256()
    _feed_len_framed(hasher, "step", step_fn)
    _feed_len_framed(hasher, "post", post_state_var)
    _feed_len_framed(hasher, "sig", step_sig)
    _feed_len_framed(hasher, "argc", str(len(root_call_args)))
    for arg in root_call_args:
        _feed_len_framed(hasher, "arg", arg)
    _feed_len_framed(hasher, "declc", str(len(decl_strs)))
    for d in decl_strs:
        _feed_len_framed(hasher, "decl", d)
    _feed_len_framed(hasher, "prec", str(len(pre_strs)))
    for p in pre_strs:
        _feed_len_framed(hasher, "pre", p)
    _feed_len_framed(hasher, "neg", neg_inv)
    _feed_len_framed(hasher, "hcnt", str(len(helper_map)))
    for key in sorted(helper_map):
        _feed_len_framed(hasher, "hk", key)
        _feed_len_framed(hasher, "hv", helper_map[key])
    digest = SmtEnvironmentDigest(
        declarations=decl_strs,
        pre_assertions=pre_strs,
        root_call_args=root_call_args,
        negated_invariant=neg_inv,
        shared_helpers=helper_map,
        step_fn=step_fn,
        post_state_var=post_state_var,
        step_signature=step_sig,
        sha256=hasher.hexdigest(),
    )
    return digest, private_helpers, shared_helpers
