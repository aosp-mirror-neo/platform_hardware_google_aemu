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
"""Pure zero-I/O `git push` option state machine (`builtin/push.c`).

Internal helper module; downstream callers should import via `core.git_argv`
(or `clients.git_service`).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from core.git_argv_config import consume_short_opt_value
from core.git_argv_policy import Stage2Result, parse_push_refspec

__PURE_ZERO_IO__: Final[bool] = True

_PUSH_BOOL_LONG_FLAGS: Final[frozenset[str]] = frozenset({
    "--atomic",
    "--force",
    "--force-if-includes",
    "--ipv4",
    "--ipv6",
    "--no-all",
    "--no-atomic",
    "--no-branches",
    "--no-delete",
    "--no-exec",
    "--no-follow-tags",
    "--no-force",
    "--no-force-if-includes",
    "--no-force-with-lease",
    "--no-mirror",
    "--no-porcelain",
    "--no-progress",
    "--no-prune",
    "--no-push-option",
    "--no-quiet",
    "--no-receive-pack",
    "--no-set-upstream",
    "--no-signed",
    "--no-tags",
    "--no-thin",
    "--no-verbose",
    "--porcelain",
    "--progress",
    "--quiet",
    "--set-upstream",
    "--thin",
    "--verbose",
})

_PUSH_PROHIBITED_LONG_FLAGS: Final[frozenset[str]] = frozenset({
    "--all",
    "--branches",
    "--delete",
    "--follow-tags",
    "--mirror",
    "--prune",
    "--tags",
})

_PUSH_RECURSE_VALUES: Final[frozenset[str]] = frozenset({
    "check",
    "no",
    "on-demand",
    "only",
})
_PROHIBITED_PUSH_RECURSE_VALUES: Final[frozenset[str]] = frozenset({
    "on-demand",
    "only",
})
_PUSH_RECURSE_ALLOWED_MSG: Final[str] = ", ".join(
    sorted(_PUSH_RECURSE_VALUES - _PROHIBITED_PUSH_RECURSE_VALUES))

# Single-sourced diagnostic prefix emitted for implicit 0-refspec `git push`.
IMPLICIT_ZERO_REFSPEC_REASON_PREFIX: Final[str] = (
    "Implicit 0-refspec 'git push' targeting ")

_PUSH_OPTARG_FLAGS: Final[frozenset[str]] = frozenset({
    "--force-with-lease",
    "--signed",
})
_PUSH_OPTARG_PREFIXES: Final[tuple[str, ...]] = tuple(
    f"{flag}=" for flag in sorted(_PUSH_OPTARG_FLAGS))

_UNSAFE_PUSH_EXEC_MSG_TEMPLATE: Final[str] = (
    "Unsafe 'git push' command option {tok!r}; '--receive-pack' and "
    "'--exec' invoke arbitrary remote helper commands and are blocked.")


def _validate_push_recurse_submodules(
    val: str,
    res: Stage2Result,
) -> str | None:
    """Validates one `--recurse-submodules` value; records errors on `res`."""
    if val not in _PUSH_RECURSE_VALUES:
        res.prohibited_reasons.append(
            f"Invalid '--recurse-submodules' value {val!r} in 'git push'; "
            f"expected one of: {_PUSH_RECURSE_ALLOWED_MSG}.")
        return None
    return val


def _handle_long_push_flag(
    tok: str,
    args: Sequence[str],
    idx: int,
    res: Stage2Result,
) -> tuple[int, str | None]:
    """Processes one `--...` option for `git push`; returns `(step, mode)`."""
    if tok == "--help":
        res.is_help_or_query = True
    elif tok == "--dry-run":
        res.is_dry_run = True
    elif tok == "--no-dry-run":
        res.is_dry_run = False
    elif tok == "--no-verify":
        res.no_verify = True
    elif tok == "--verify":
        res.no_verify = False
    elif tok == "--no-repo":
        res.repo_override = None
    elif tok == "--no-recurse-submodules":
        return 1, "no"
    elif tok in _PUSH_PROHIBITED_LONG_FLAGS:
        res.prohibited_reasons.append(
            f"Prohibited 'git push' mode flag {tok!r}; push explicit "
            "'<src>:refs/for/<branch>' refspecs instead.")
    elif tok in _PUSH_BOOL_LONG_FLAGS or tok in _PUSH_OPTARG_FLAGS:
        pass
    elif tok.startswith(_PUSH_OPTARG_PREFIXES):
        pass
    elif tok.startswith("--push-option="):
        res.push_options.append(tok.split("=", 1)[1])
    elif tok == "--push-option":
        if idx + 1 >= len(args):
            res.prohibited_reasons.append(
                "Missing value for '--push-option' in 'git push'.")
        else:
            res.push_options.append(args[idx + 1])
            return 2, None
    elif tok.startswith("--repo="):
        val = tok.split("=", 1)[1]
        if not val:
            res.prohibited_reasons.append(
                "Empty '--repo=' override in 'git push'; specify a remote "
                "name.")
        else:
            res.repo_override = val
    elif tok == "--repo":
        if idx + 1 >= len(args):
            res.prohibited_reasons.append(
                "Missing remote name after '--repo' in 'git push'.")
        elif not args[idx + 1]:
            res.prohibited_reasons.append(
                "Empty '--repo' override in 'git push'; specify a remote "
                "name.")
            return 2, None
        else:
            res.repo_override = args[idx + 1]
            return 2, None
    elif tok.startswith(("--receive-pack=", "--exec=")):
        res.unsafe_reasons.append(
            _UNSAFE_PUSH_EXEC_MSG_TEMPLATE.format(tok=tok))
    elif tok in ("--receive-pack", "--exec"):
        res.unsafe_reasons.append(
            _UNSAFE_PUSH_EXEC_MSG_TEMPLATE.format(tok=tok))
        return (2 if idx + 1 < len(args) else 1), None
    elif tok.startswith("--recurse-submodules="):
        return 1, _validate_push_recurse_submodules(tok.split("=", 1)[1], res)
    elif tok == "--recurse-submodules":
        if idx + 1 >= len(args):
            res.prohibited_reasons.append(
                "Missing value for '--recurse-submodules' in 'git push'; "
                f"expected one of: {_PUSH_RECURSE_ALLOWED_MSG}.")
        else:
            return 2, _validate_push_recurse_submodules(args[idx + 1], res)
    else:
        res.prohibited_reasons.append(
            f"Unrecognized 'git push' option {tok!r}; failing closed.")
    return 1, None


def parse_push_subcmd(args: Sequence[str]) -> Stage2Result:
    """Parses `git push` argv matching `builtin/push.c:707-870`."""
    res = Stage2Result(mutates_head_or_refs=True)
    idx = 0
    after_dd = False
    recurse_mode: str | None = None
    while idx < len(args):
        tok = args[idx]
        if after_dd or not tok.startswith("-") or tok == "-":
            res.positional.append(tok)
            idx += 1
        elif tok == "--":
            after_dd = True
            idx += 1
        elif tok.startswith("--"):
            step, new_mode = _handle_long_push_flag(tok, args, idx, res)
            if new_mode is not None:
                recurse_mode = new_mode
            idx += step
        else:
            chars = tok[1:]
            step = 1
            for pos, ch in enumerate(chars):
                if ch == "o":
                    val, step = consume_short_opt_value(chars, pos, args, idx)
                    if val is None:
                        res.prohibited_reasons.append(
                            "Missing push option after '-o' in 'git push'.")
                    else:
                        res.push_options.append(val)
                    break
                if ch == "d":
                    res.prohibited_reasons.append(
                        "Prohibited 'git push' delete flag '-d'; deleting "
                        "remote refs is disallowed.")
                elif ch == "n":
                    res.is_dry_run = True
                elif ch == "h":
                    res.is_help_or_query = True
                elif ch not in ("v", "q", "f", "u", "4", "6"):
                    res.prohibited_reasons.append(
                        f"Unrecognized short flag '-{ch}' in {tok!r}.")
                    break
            idx += step

    if recurse_mode in _PROHIBITED_PUSH_RECURSE_VALUES:
        res.prohibited_reasons.append(
            f"Prohibited 'git push' flag '--recurse-submodules={recurse_mode}'"
            "; may push unreviewed submodule commits. Pass 'check' or 'no'.")
    if res.is_help_or_query and not res.unsafe_reasons:
        res.mutates_head_or_refs = False
    if len(res.positional) >= 2:
        for raw_spec in res.positional[1:]:
            spec, errs = parse_push_refspec(raw_spec)
            res.refspecs.append(spec)
            res.prohibited_reasons.extend(errs)
    elif not res.is_help_or_query:
        target = (res.positional[0] if res.positional else
                  (res.repo_override or "<default>"))
        res.prohibited_reasons.append(
            f"{IMPLICIT_ZERO_REFSPEC_REASON_PREFIX}{target!r} fails "
            "closed; pass explicit '<src>:refs/for/<branch>' refspecs.")
    return res
