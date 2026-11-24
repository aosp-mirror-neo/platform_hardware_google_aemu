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
"""Pure zero-I/O immutable AST expression folder built on `core.architecture_eval`."""

from __future__ import annotations

import ast
from collections.abc import Mapping, Set as AbstractSet
from typing import Any, Final

from core.architecture_eval import (
    MUTABLE_CALL_NAMES,
    POLICY_CALL_DISPATCH,
    PolicyAstNodeError,
    PolicyEvalOptions,
    eval_pure_policy_ast,
)
from lib.formal.policy_ast_types import MAX_AST_EVAL_DEPTH, PolicyRecordCall

__PURE_ZERO_IO__: Final[bool] = True

# Superset of constructors recognized during frozen Stage 0 folding. Shared
# constants and core node folding live in `core.architecture_eval` so both
# evaluators stay in lockstep on `LayerImportPolicy`, depth caps, and markers.
BASE_CALL_NAMES: Final[frozenset[str]] = (
    POLICY_CALL_DISPATCH | MUTABLE_CALL_NAMES)


class AstNodeEvalError(Exception):
    """Typed failure raised while folding one restricted AST expression."""

    def __init__(self, message: str, lineno: int = 0) -> None:
        super().__init__(message)
        self.message = message
        self.lineno = lineno


def _make_record(
    name: str,
    args: tuple[Any, ...],
    kwargs: Mapping[str, Any],
) -> PolicyRecordCall:
    return PolicyRecordCall(name=name, args=args, kwargs=kwargs)


def eval_policy_node(
    node: ast.AST,
    env: Mapping[str, Any],
    allowed_records: AbstractSet[str],
    depth: int = 0,
    *,
    shadowed_names: AbstractSet[str] = frozenset(),
    referenced_names: set[str] | None = None,
) -> Any:
    """Folds a restricted literal AST node into an immutable Python value."""
    opts = PolicyEvalOptions(
        max_depth=MAX_AST_EVAL_DEPTH,
        freeze_containers=True,
        reject_duplicate_keys=True,
        allow_mutable_ctors=True,
        allowed_records=frozenset(allowed_records),
        record_factory=_make_record,
        shadowed_names=frozenset(shadowed_names),
    )
    try:
        return eval_pure_policy_ast(
            node,
            env=env,
            options=opts,
            depth=depth,
            referenced_names=referenced_names,
        )
    except PolicyAstNodeError as exc:
        raise AstNodeEvalError(exc.message, exc.lineno) from exc


__all__ = ["AstNodeEvalError", "BASE_CALL_NAMES", "eval_policy_node"]
