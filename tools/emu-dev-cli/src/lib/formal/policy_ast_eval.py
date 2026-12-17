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
"""Pure zero-I/O `ast.parse` evaluator for policy bindings and markers.

Strict policy/manifest files (`strict_statements=True`) use a declarative AST
statement allowlist (including scanning allowed helper and record method bodies
and enforcing declarative-only structure alongside mutable targets). Ordinary
module marker scans check module-level code (not function or method bodies) for
accidental rebinding, direct mutations, `import builtins`, and direct dynamic
namespace calls, and reject `global` declarations of targets anywhere; indirect
aliasing and adversarial CPython runtime escapes are out of scope.
"""

from __future__ import annotations

import ast
from collections.abc import Mapping, Set as AbstractSet
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Final

from core.architecture_eval import is_policy_binding_name, single_target_assignment
from core.architecture_types import ModulePolicyMarkers
from lib.formal.policy_ast_fold import AstNodeEvalError, eval_policy_node
from lib.formal.policy_ast_immutability import (
    is_runtime_immutable_expr,
    validate_mutable_target_module,
)
from lib.formal.policy_ast_record_check import (
    PURE_POST_INIT_COERCIONS,
    has_pure_func_header,
    is_declarative_record_class,
    record_class_spec,
)
from lib.formal.policy_ast_scan import (
    scan_expr_effects,
    scan_global_declarations,
    scan_stmt_mutations,
)
from lib.formal.policy_ast_scan_state import (
    PolicyEvalState,
    has_call_or_walrus,
    import_bound_names,
    is_docstring_expr,
)
from lib.formal.policy_ast_types import (
    AstEvalResult,
    DEFAULT_ALLOWED_RECORD_CALLS,
    MANIFEST_GLOB_KEYS,
    MARKER_BINDING_NAMES,
    MAX_AST_EVAL_DEPTH,
    ManifestAstResult,
    PolicyEvalError,
    PolicyRecordCall,
    parse_module_safe,
)

__PURE_ZERO_IO__: Final[bool] = True

RecordSpec = tuple[tuple[str, ...], Mapping[str, Any]]
RecordSpecMap = dict[str, RecordSpec]


@dataclass(frozen=True)
class MarkerExtractionResult:
    """Extracted module-level ratchet markers and any parse/type errors."""

    markers: ModulePolicyMarkers
    lines: Mapping[str, int] = field(
        default_factory=lambda: MappingProxyType({}))
    errors: tuple[PolicyEvalError, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "lines", MappingProxyType(dict(self.lines)))
        object.__setattr__(self, "errors", tuple(self.errors))

    @property
    def ok(self) -> bool:
        """Returns True when zero marker parsing errors occurred."""
        return not self.errors


def _handle_single_binding(
    name: str,
    val_node: ast.AST,
    ann_node: ast.AST | None,
    ln: int,
    st: PolicyEvalState,
    *,
    stmt_id: int,
) -> None:
    if ann_node is not None:
        scan_expr_effects(ann_node, st, ln)
        if st.strict_statements and has_call_or_walrus(ann_node):
            st.err(ln, name, "call or walrus forbidden in strict annotation")
    scan_expr_effects(val_node, st, ln)
    if name in st.reserved_names:
        st.shadowed.add(name)
    if name in st.target_dep_names():
        st.err(ln, name, f"rebinding of target dependency {name!r} is forbidden")
        st.env.pop(name, None)
        return
    is_tgt = st.want(name)
    if not is_tgt and not is_policy_binding_name(name) and not st.strict_statements:
        st.env.pop(name, None)
        st.env_deps.pop(name, None)
        st.mutable_names.discard(name)
        return
    if (is_tgt and name in st.values) or (st.strict_statements and name in st.env):
        st.err(ln, name, f"duplicate assignment for {name!r}")
        st.env.pop(name, None)
        return
    refs: set[str] = set()
    try:
        val = eval_policy_node(
            val_node,
            st.env,
            st.allowed_records,
            shadowed_names=st.shadowed,
            referenced_names=refs,
        )
    except AstNodeEvalError as exc:
        st.env.pop(name, None)
        if not is_tgt:
            st.env_deps.pop(name, None)
            st.mutable_names.discard(name)
        if is_tgt or st.strict_statements:
            st.err(exc.lineno or ln, name, exc.message)
        return
    st.env[name] = val
    st.folded_stmt_ids.add(stmt_id)
    expanded = set(refs)
    for ref in refs:
        expanded.update(st.env_deps.get(ref, ()))
    if expanded:
        st.env_deps[name] = expanded
    else:
        st.env_deps.pop(name, None)
    is_imm = is_runtime_immutable_expr(val_node, st.mutable_names, st.allowed_records)
    if is_imm:
        st.mutable_names.discard(name)
    else:
        st.mutable_names.add(name)
    if is_tgt:
        st.values[name] = val
        st.lines[name] = ln
        if not is_imm or bool(expanded & st.mutable_names):
            st.has_mutable_target = True


def _has_record_call(val: Any, name: str) -> bool:
    if isinstance(val, PolicyRecordCall):
        if val.name == name:
            return True
        return _has_record_call(val.args, name) or _has_record_call(val.kwargs, name)
    if isinstance(val, (tuple, list, set, frozenset)):
        return any(_has_record_call(x, name) for x in val)
    if isinstance(val, (dict, MappingProxyType)):
        return any(_has_record_call(x, name) for x in val.values())
    return False


def _scan_top_level_stmt(
    stmt: ast.stmt,
    st: PolicyEvalState,
    *,
    allow_pure_defs: bool,
    record_specs: RecordSpecMap,
) -> bool:
    ln = getattr(stmt, "lineno", 1)
    name, val_node, ann_node = single_target_assignment(stmt)
    if name is not None and val_node is not None:
        _handle_single_binding(name, val_node, ann_node, ln, st, stmt_id=id(stmt))
        return False
    is_pure_def = (
        allow_pure_defs
        and isinstance(stmt, ast.FunctionDef)
        and stmt.name not in st.reserved_names
        and has_pure_func_header(stmt)
        and not (stmt.name.startswith("__") and stmt.name.endswith("__"))
    )
    is_rec = st.strict_statements and is_declarative_record_class(stmt, st)
    if isinstance(stmt, (ast.Import, ast.ImportFrom)):
        if any(nm in record_specs for nm in import_bound_names(stmt)):
            st.err(ln, "<module>", "redefinition of record class via import is forbidden")
    if is_rec and isinstance(stmt, ast.ClassDef):
        already_used = stmt.name in record_specs or any(
            _has_record_call(v, stmt.name)
            for v in (*st.values.values(), *st.env.values())
        )
        if already_used:
            st.err(ln, "<module>", f"redefinition of record class {stmt.name!r} is forbidden")
        else:
            record_specs[stmt.name] = record_class_spec(stmt, st)
    allowed_strict = (
        isinstance(stmt, (ast.Import, ast.ImportFrom))
        or is_docstring_expr(stmt)
        or is_rec
        or is_pure_def
    )
    if st.strict_statements and not allowed_strict:
        st.err(ln, "<module>", f"non-declarative top-level {type(stmt).__name__} forbidden")
    scan_stmt_mutations(stmt, st, nested=False, is_allowed_record=is_rec)
    return is_rec and isinstance(stmt, ast.ClassDef) and any(
        isinstance(sub, ast.FunctionDef) and sub.name == "__post_init__"
        for sub in stmt.body
    )


def _extract_bindings_core(
    source_text: str,
    *,
    filename: str = "<memory>",
    target_names: AbstractSet[str] | None = None,
    allowed_records: AbstractSet[str] = DEFAULT_ALLOWED_RECORD_CALLS,
    strict_statements: bool = False,
    allow_pure_defs: bool = False,
    record_specs: RecordSpecMap | None = None,
) -> AstEvalResult:
    tree, parse_err = parse_module_safe(source_text, filename)
    if tree is None:
        return AstEvalResult({}, {}, (parse_err,) if parse_err else ())
    st = PolicyEvalState(
        filename=filename,
        targets=target_names,
        allowed_records=allowed_records,
        strict_statements=strict_statements,
    )
    post_init_lines: list[int] = []
    specs: RecordSpecMap = {} if record_specs is None else record_specs
    for stmt in tree.body:
        try:
            has_pi = _scan_top_level_stmt(
                stmt, st, allow_pure_defs=allow_pure_defs, record_specs=specs
            )
            if has_pi:
                post_init_lines.append(getattr(stmt, "lineno", 1))
        except RecursionError:
            st.err(
                getattr(stmt, "lineno", 1),
                "<module>",
                "statement is nested too deeply to scan (RecursionError)",
            )
    scan_global_declarations(tree, st)
    if st.has_mutable_target:
        validate_mutable_target_module(tree, st)
    if strict_statements and post_init_lines:
        if st.shadowed & (PURE_POST_INIT_COERCIONS | frozenset({"object"})):
            st.err(
                post_init_lines[0],
                "<module>",
                "shadowing `object` or coercion builtin with `__post_init__` is forbidden",
            )
    return AstEvalResult(values=st.values, lines=st.lines, errors=tuple(st.errors))


def extract_policy_bindings(
    source_text: str,
    *,
    filename: str = "<memory>",
    target_names: AbstractSet[str] | None = None,
    allowed_records: AbstractSet[str] = DEFAULT_ALLOWED_RECORD_CALLS,
    strict_statements: bool = False,
    allow_pure_defs: bool = False,
) -> AstEvalResult:
    """Safely extracts immutable top-level policy bindings via `ast.parse`."""
    return _extract_bindings_core(
        source_text,
        filename=filename,
        target_names=target_names,
        allowed_records=allowed_records,
        strict_statements=strict_statements,
        allow_pure_defs=allow_pure_defs,
    )


def extract_module_ratchet_markers(
    source_text: str,
    *,
    filename: str = "<memory>",
) -> MarkerExtractionResult:
    """Safely extracts module-level ratchet marker constants from AST."""
    res = extract_policy_bindings(
        source_text, filename=filename, target_names=MARKER_BINDING_NAMES
    )
    errors = list(res.errors)
    pure_zero, gate_entry = False, False
    forbidden: tuple[str, ...] = ()
    for key in ("__PURE_ZERO_IO__", "__GATE_CLOSURE_ENTRYPOINT__"):
        if key not in res.values:
            continue
        val = res.values[key]
        if not isinstance(val, bool):
            errors.append(
                PolicyEvalError(
                    filename,
                    res.lines[key],
                    key,
                    f"must be bool literal, got {type(val).__name__}",
                )
            )
        elif key == "__PURE_ZERO_IO__":
            pure_zero = val
        else:
            gate_entry = val
    if "__FORBIDDEN_DOTTED_IMPORTS__" in res.values:
        val = res.values["__FORBIDDEN_DOTTED_IMPORTS__"]
        ln = res.lines["__FORBIDDEN_DOTTED_IMPORTS__"]
        if not isinstance(val, (tuple, frozenset)):
            errors.append(
                PolicyEvalError(
                    filename,
                    ln,
                    "__FORBIDDEN_DOTTED_IMPORTS__",
                    f"must be sequence/set of str, got {type(val).__name__}",
                )
            )
        elif any(not isinstance(item, str) for item in val):
            errors.append(
                PolicyEvalError(
                    filename,
                    ln,
                    "__FORBIDDEN_DOTTED_IMPORTS__",
                    "every entry must be a str literal",
                )
            )
        else:
            forbidden = tuple(sorted(set(val)))
    return MarkerExtractionResult(
        markers=ModulePolicyMarkers(
            pure_zero_io=pure_zero,
            gate_closure_entrypoint=gate_entry,
            forbidden_dotted_imports=forbidden,
        ),
        lines=res.lines,
        errors=tuple(errors),
    )


def _unwrap_record_call(
    value: PolicyRecordCall,
    key: str,
    filename: str,
    lineno: int,
    spec: RecordSpec,
) -> tuple[Any, PolicyEvalError | None]:
    spec_fields, spec_defs = spec
    allowed = spec_fields or ("included_subtree_globs",)
    if len(value.args) > len(allowed):
        msg = f"{value.name} takes at most {len(allowed)} positional arg(s), got {len(value.args)}"
        return None, PolicyEvalError(filename, lineno, key, msg)
    unknown = sorted(set(value.kwargs) - set(allowed))
    if unknown:
        msg = f"{value.name} got unexpected keyword arg(s): {unknown}"
        return None, PolicyEvalError(filename, lineno, key, msg)
    dup = [f for f in allowed[: len(value.args)] if f in value.kwargs]
    if dup:
        msg = f"{value.name} got multiple values for {dup[0]!r}"
        return None, PolicyEvalError(filename, lineno, key, msg)
    missing = [
        f
        for f in spec_fields[len(value.args) :]
        if f not in value.kwargs and f not in spec_defs
    ]
    if missing:
        msg = f"{value.name} missing required arg(s): {missing}"
        return None, PolicyEvalError(filename, lineno, key, msg)
    if "included_subtree_globs" in value.kwargs:
        return value.kwargs["included_subtree_globs"], None
    if value.args:
        return value.args[0], None
    if "included_subtree_globs" in spec_defs:
        return spec_defs["included_subtree_globs"], None
    msg = f"{value.name} missing required 'included_subtree_globs' arg"
    return None, PolicyEvalError(filename, lineno, key, msg)


def _unwrap_str_set(
    value: Any,
    key: str,
    filename: str,
    lineno: int,
    record_specs: Mapping[str, RecordSpec] = MappingProxyType({}),
) -> tuple[frozenset[str] | None, PolicyEvalError | None]:
    raw = value
    is_boundary_key = key == "VERIFIER_SELF_MODIFICATION_GLOBS"
    if is_boundary_key and isinstance(value, PolicyRecordCall):
        spec = record_specs.get(value.name, ((), {}))
        raw, err = _unwrap_record_call(value, key, filename, lineno, spec)
        if err is not None:
            return None, err
    elif is_boundary_key and isinstance(value, Mapping):
        spec_fields, _ = record_specs.get("ProtectedPackageBoundary", ((), {}))
        allowed_keys = set(spec_fields) if spec_fields else {"included_subtree_globs"}
        unknown = sorted(repr(k) for k in value if k not in allowed_keys)
        if unknown:
            return None, PolicyEvalError(
                filename, lineno, key, f"unexpected mapping key(s): {unknown}"
            )
        if "included_subtree_globs" not in value:
            return None, PolicyEvalError(
                filename, lineno, key, "mapping missing 'included_subtree_globs'"
            )
        raw = value["included_subtree_globs"]
    if not isinstance(raw, (tuple, frozenset)):
        msg = f"expected str sequence/set, got {type(raw).__name__}"
        return None, PolicyEvalError(filename, lineno, key, msg)
    for item in raw:
        if not isinstance(item, str):
            msg = f"expected str items, got {type(item).__name__}"
            return None, PolicyEvalError(filename, lineno, key, msg)
    return frozenset(raw), None


def extract_manifest_globs(
    source_text: str,
    *,
    filename: str = "src/lib/formal/manifest.py",
) -> ManifestAstResult:
    """Extracts declarative ratchet glob/path sets from `manifest.py` AST."""
    record_specs: RecordSpecMap = {}
    res = _extract_bindings_core(
        source_text,
        filename=filename,
        target_names=frozenset(MANIFEST_GLOB_KEYS),
        strict_statements=True,
        allow_pure_defs=True,
        record_specs=record_specs,
    )
    globs: dict[str, frozenset[str]] = {}
    errors = list(res.errors)
    for key in MANIFEST_GLOB_KEYS:
        if key not in res.values:
            continue
        parsed, err = _unwrap_str_set(
            res.values[key], key, filename, res.lines.get(key, 1), record_specs
        )
        if err is not None:
            errors.append(err)
        elif parsed is not None:
            globs[key] = parsed
    return ManifestAstResult(globs=globs, lines=res.lines, errors=tuple(errors))


__all__ = [
    "AstEvalResult",
    "DEFAULT_ALLOWED_RECORD_CALLS",
    "MANIFEST_GLOB_KEYS",
    "MARKER_BINDING_NAMES",
    "MAX_AST_EVAL_DEPTH",
    "ManifestAstResult",
    "MarkerExtractionResult",
    "PolicyEvalError",
    "PolicyRecordCall",
    "extract_manifest_globs",
    "extract_module_ratchet_markers",
    "extract_policy_bindings",
]
