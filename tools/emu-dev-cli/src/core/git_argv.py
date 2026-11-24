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
"""Pure zero-I/O `git(1)` and `repo(1)` argv state machines and push policy.

Matches `git.c:157-370, 949-975`, `builtin/push.c:707-870`, and
`.repo/repo/main.py:98-222` without subprocesses or filesystem I/O.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import PurePath
from types import MappingProxyType
from typing import Final

from core.git_argv_commit_tables import (
    COMMIT_ALL_LONG_FLAGS,
    COMMIT_HELP_LONG_FLAGS,
    COMMIT_OPTIONAL_VALUE_LONG_FLAGS,
    COMMIT_SHORT_BOOL_CHARS,
    COMMIT_SHORT_OPTIONAL_CHARS,
    COMMIT_SHORT_VALUE_CHARS,
    COMMIT_VALUE_LONG_FLAGS,
    GIT_BOOL_GLOBAL_FLAGS,
    GIT_EARLY_EXIT_QUERY_FLAGS,
    GIT_GLOBAL_VALUE_FLAGS,
    GIT_LONG_EQ_VALUE_GLOBAL_FLAGS,
    resolve_long_flag_prefix,
)
from core.git_argv_config import (
    GitEnvConfigResult,
    MAX_GIT_CONFIG_COUNT,
    PROHIBITED_GIT_PLUMBING_SUBCOMMANDS,
    SAFE_CORE_PAGER_VALUES,
    SAFE_GIT_CONFIG_KEYS,
    SAFE_GIT_CONFIG_PREFIXES,
    SAFE_URL_INSTEADOF_RULES,
    UNSAFE_GIT_ENV_VARS,
    collect_positional_only,
    extract_command_basename,
    has_control_chars,
    is_safe_git_config_entry,
    is_standalone_help_args,
    normalize_git_config_key,
    parse_git_config_env,
    resolve_pure_path,
)
from core.git_argv_policy import (
    ALLOWED_RESTRICTED_BARE_PUSH_OPTIONS,
    ALLOWED_RESTRICTED_LABEL_VALUE,
    ALLOWED_RESTRICTED_NOTIFY_VALUES,
    ALLOWED_RESTRICTED_PARAM_PUSH_KEYS,
    DEFAULT_PUSH_OPTION_POLICY,
    HasPushOptions,
    ParsedPushRefspec,
    PushOptionDecision,
    PushOptionPolicy,
    Stage2Result,
    SupportsRemoteMutationPolicy,
    parse_push_refspec,
    validate_push_options_for_actor,
)
from core.git_argv_push import parse_push_subcmd
from core.git_argv_readonly import (
    READ_ONLY_GIT_SUBCOMMANDS,
    parse_readonly_subcmd,
)
from core.git_argv_repo import parse_repo_argv
from core.git_argv_repo_tables import (
    BUILTIN_REPO_SUBCOMMANDS,
    ParsedRepoInvocation,
    READ_ONLY_REPO_SUBCOMMANDS,
    REPO_EARLY_EXIT_GLOBALS,
    REPO_VALUE_GLOBALS,
)
from core.git_argv_subcmds import (
    CONFIG_QUERY_LONG_FLAGS,
    CONFIG_VALUE_LONG_FLAGS,
    parse_branch_subcmd,
    parse_checkout_subcmd,
    parse_commit_subcmd,
    parse_config_subcmd,
    parse_remote_subcmd,
    parse_restore_subcmd,
)

__PURE_ZERO_IO__: Final[bool] = True

_STAGE2_EXACT_DISPATCH: Final[Mapping[str, Callable[
    [Sequence[str]], Stage2Result]]] = MappingProxyType(
        dict(
            branch=parse_branch_subcmd,
            checkout=parse_checkout_subcmd,
            commit=parse_commit_subcmd,
            config=parse_config_subcmd,
            push=parse_push_subcmd,
            remote=parse_remote_subcmd,
            restore=parse_restore_subcmd,
        ))


@dataclass(frozen=True)
class ParsedGitInvocation:
    """Immutable normalized representation of one `git(1)` invocation."""

    subcommand: str
    repo_identity_path: str
    git_dir_override: str | None = None
    work_tree_override: str | None = None
    repo_override: str | None = None
    is_dry_run: bool = False
    is_help_or_query: bool = False
    mutates_head_or_refs: bool = True
    is_prohibited_remote_plumbing: bool = False
    refspecs: tuple[ParsedPushRefspec, ...] = ()
    push_options: tuple[str, ...] = ()
    user_email_override: str | None = None
    has_unsafe_config_override: bool = False
    has_prohibited_push_mode: bool = False
    positional_args: tuple[str, ...] = ()
    no_verify: bool = False
    effective_cwd: str = "."
    config_entries: tuple[tuple[str, str | None], ...] = ()
    unsafe_config_reasons: tuple[str, ...] = ()
    prohibited_push_reasons: tuple[str, ...] = ()
    subcommand_args_index: int | None = None

    def __post_init__(self) -> None:
        for attr in ("refspecs", "push_options", "positional_args",
                     "config_entries", "unsafe_config_reasons",
                     "prohibited_push_reasons"):
            object.__setattr__(self, attr, tuple(getattr(self, attr)))

    @property
    def all_push_options(self) -> tuple[str, ...]:
        """Returns all `-c`/`GIT_CONFIG`/`-o` AND `%opt` refspec tokens."""
        combined = list(self.push_options)
        for spec in self.refspecs:
            combined.extend(spec.refspec_options)
        return tuple(combined)

    @property
    def target_remote(self) -> str | None:
        """Returns the remote argument (or `--repo` override) for `push`."""
        if self.subcommand.lower() == "push" and self.positional_args:
            return self.positional_args[0]
        return self.repo_override


@dataclass
class _Stage1State:
    effective_cwd: str
    cli_git_dir: str | None = None
    cli_work_tree: str | None = None
    user_email: str | None = None
    early_query: bool = False
    config_entries: list[tuple[str, str | None]] = field(default_factory=list)
    push_options: list[str] = field(default_factory=list)
    unsafe_reasons: list[str] = field(default_factory=list)

    def _extract_policy_fields(self, raw_key: str, raw_val: str | None) -> None:
        norm = normalize_git_config_key(raw_key)
        if norm is None or norm[1]:
            return
        canon = f"{norm[0]}.{norm[2]}"
        # Intentionally retain prior `push.pushoption` values on empty resets
        # (`-c push.pushoption=`) so a chained unsafe token (`submit`) stays
        # visible rather than getting cleared (fail-closed policy audit).
        if canon == "push.pushoption" and raw_val:
            self.push_options.append(raw_val)
        elif canon == "user.email" and raw_val is not None:
            self.user_email = raw_val

    def record_env_entry(self, raw_key: str, raw_val: str | None) -> None:
        """Records an already-validated `GIT_CONFIG_*` env entry."""
        self.config_entries.append((raw_key, raw_val))
        self._extract_policy_fields(raw_key, raw_val)

    def record_cli_spec(self, spec: str) -> None:
        """Parses, validates, and records a literal `-c key[=value]` option."""
        key, val = spec.split("=", 1) if "=" in spec else (spec, None)
        self.config_entries.append((key, val))
        ok, err = is_safe_git_config_entry(key, val)
        if not ok:
            self.unsafe_reasons.append(err)
        self._extract_policy_fields(key, val)

    def apply_global_val(self, flag: str, val: str) -> None:
        if flag in ("--git-dir", "--work-tree"):
            if not val:
                self.unsafe_reasons.append(
                    f"Empty {flag!r} override is invalid.")
            elif flag == "--git-dir":
                self.cli_git_dir = val
            else:
                self.cli_work_tree = val
        elif flag == "--config-env":
            self.unsafe_reasons.append(
                f"Disallowed '--config-env={val}' option; indirect config env "
                "reads are blocked.")


def _extract_dashed_subcommand(argv0: str) -> str | None:
    """Extracts `<subcmd>` when `argv0` is a dashed `git-<subcmd>` binary."""
    base = extract_command_basename(argv0)
    if base.lower().startswith("git-") and len(base) > 4:
        return base[4:].lower()
    return None


def _consume_stage1_config_override(
    tokens: Sequence[str],
    idx: int,
    st: _Stage1State,
) -> int | None:
    """Shared scanner for `-c`, `--exec-path=`, and `--config-env[=]`."""
    tok = tokens[idx]
    if tok.startswith("--exec-path="):
        st.unsafe_reasons.append(f"Disallowed '--exec-path=' override {tok!r}.")
        return 1
    if tok == "-c":
        if idx + 1 >= len(tokens):
            st.unsafe_reasons.append("Missing 'key=value' after '-c'.")
            return 1
        st.record_cli_spec(tokens[idx + 1])
        return 2
    if tok.startswith("-c") and len(tok) > 2:
        st.record_cli_spec(tok[2:])
        return 1
    if tok.startswith("--config-env="):
        st.apply_global_val("--config-env", tok.split("=", 1)[1])
        return 1
    if tok == "--config-env":
        if idx + 1 >= len(tokens):
            st.unsafe_reasons.append("Missing value after '--config-env'.")
            return 1
        st.apply_global_val("--config-env", tokens[idx + 1])
        return 2
    return None


def _scan_stage1_globals(tokens: Sequence[str], st: _Stage1State) -> int:
    """Consumes `git.c` pre-subcommand global flags; returns subcommand idx."""
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if not tok.startswith("-") or tok == "-":
            break
        if tok in GIT_EARLY_EXIT_QUERY_FLAGS or tok.startswith("--list-cmds="):
            st.early_query = True
            idx += 1
            break
        consumed = _consume_stage1_config_override(tokens, idx, st)
        if consumed is not None:
            idx += consumed
        elif tok in GIT_BOOL_GLOBAL_FLAGS:
            idx += 1
        elif tok == "-C":
            if idx + 1 >= len(tokens):
                st.unsafe_reasons.append("Missing directory after '-C'.")
                return idx + 1
            if tokens[idx + 1]:
                st.effective_cwd = resolve_pure_path(st.effective_cwd,
                                                     tokens[idx + 1])
            idx += 2
        elif tok.startswith("-C") and len(tok) > 2:
            st.effective_cwd = resolve_pure_path(st.effective_cwd, tok[2:])
            idx += 1
        elif tok == "--shallow-file":
            if idx + 1 >= len(tokens):
                st.unsafe_reasons.append("Missing path after '--shallow-file'.")
                return idx + 1
            idx += 2
        elif ("=" in tok and
              tok.split("=", 1)[0] in GIT_LONG_EQ_VALUE_GLOBAL_FLAGS):
            name, val = tok.split("=", 1)
            st.apply_global_val(name, val)
            idx += 1
        elif tok in GIT_LONG_EQ_VALUE_GLOBAL_FLAGS:
            if idx + 1 >= len(tokens):
                st.unsafe_reasons.append(f"Missing value after {tok!r}.")
                return idx + 1
            st.apply_global_val(tok, tokens[idx + 1])
            idx += 2
        else:
            st.unsafe_reasons.append(
                f"Unrecognized pre-subcommand git option {tok!r}; failing "
                "closed.")
            idx += 1
    if st.early_query:
        tail = idx
        while tail < len(tokens):
            step = _consume_stage1_config_override(tokens, tail, st)
            tail += step if step is not None else 1
    return idx


def _dispatch_stage2(subcmd: str, sub_args: Sequence[str]) -> Stage2Result:
    """Routes a resolved subcommand to its Stage-2 parser."""
    sub_lower = subcmd.lower()
    if sub_lower in PROHIBITED_GIT_PLUMBING_SUBCOMMANDS:
        return Stage2Result(positional=collect_positional_only(sub_args),
                            mutates_head_or_refs=True)
    if sub_lower == "push":
        return parse_push_subcmd(sub_args)
    if sub_lower == "commit":
        return parse_commit_subcmd(sub_args)
    handler = _STAGE2_EXACT_DISPATCH.get(subcmd)
    if handler is not None:
        return handler(sub_args)
    if subcmd in READ_ONLY_GIT_SUBCOMMANDS:
        return parse_readonly_subcmd(subcmd, sub_args)
    is_help = is_standalone_help_args(sub_args)
    return Stage2Result(positional=collect_positional_only(sub_args),
                        is_help_or_query=is_help,
                        mutates_head_or_refs=not is_help)


def parse_git_argv(
    args: Sequence[str],
    command_cwd: str | PurePath = ".",
    env_overrides: Mapping[str, str] | None = None,
    argv0: str = "git",
) -> ParsedGitInvocation:
    """Parses `git(1)` `args` (excluding `argv0`) via a closed 2-stage FSM."""
    st = _Stage1State(effective_cwd=resolve_pure_path(command_cwd))
    tokens = [str(a) for a in args]

    env_res = parse_git_config_env(env_overrides)
    st.unsafe_reasons.extend(env_res.unsafe_reasons)
    for env_key, env_val in env_res.entries:
        st.record_env_entry(env_key, env_val)

    dashed = _extract_dashed_subcommand(argv0)
    sub_args_idx: int | None = None
    if dashed is not None:
        subcmd, sub_args, sub_args_idx = dashed, tokens, 0
    else:
        idx = _scan_stage1_globals(tokens, st)
        if st.early_query or idx >= len(tokens):
            subcmd, sub_args = "", []
            st.early_query = not st.unsafe_reasons
        else:
            subcmd = tokens[idx]
            sub_args = tokens[idx + 1:]
            sub_args_idx = idx + 1

    # `git.c` applies all `-C` directory changes before evaluating `--git-dir`
    # or `GIT_DIR`, so relative paths resolve against the final `effective_cwd`.
    raw_gd = st.cli_git_dir if st.cli_git_dir is not None else env_res.git_dir
    git_dir_ov = (resolve_pure_path(st.effective_cwd, raw_gd)
                  if raw_gd is not None else None)
    raw_wt = (st.cli_work_tree
              if st.cli_work_tree is not None else env_res.work_tree)
    wt_ov = (resolve_pure_path(st.effective_cwd, raw_wt)
             if raw_wt is not None else None)
    identity = git_dir_ov if git_dir_ov is not None else st.effective_cwd

    if not subcmd:
        has_unsafe = bool(st.unsafe_reasons)
        return ParsedGitInvocation(
            subcommand="",
            repo_identity_path=identity,
            git_dir_override=git_dir_ov,
            work_tree_override=wt_ov,
            is_help_or_query=st.early_query and not has_unsafe,
            mutates_head_or_refs=has_unsafe,
            push_options=tuple(st.push_options),
            user_email_override=st.user_email,
            has_unsafe_config_override=has_unsafe,
            effective_cwd=st.effective_cwd,
            config_entries=tuple(st.config_entries),
            unsafe_config_reasons=tuple(st.unsafe_reasons))

    is_plumbing = subcmd.lower() in PROHIBITED_GIT_PLUMBING_SUBCOMMANDS
    s2 = _dispatch_stage2(subcmd, sub_args)
    all_unsafe = (*st.unsafe_reasons, *s2.unsafe_reasons)
    has_unsafe = bool(all_unsafe)
    return ParsedGitInvocation(
        subcommand=subcmd,
        repo_identity_path=identity,
        git_dir_override=git_dir_ov,
        work_tree_override=wt_ov,
        repo_override=s2.repo_override,
        is_dry_run=s2.is_dry_run,
        is_help_or_query=s2.is_help_or_query and not has_unsafe,
        mutates_head_or_refs=s2.mutates_head_or_refs or has_unsafe,
        is_prohibited_remote_plumbing=is_plumbing,
        refspecs=tuple(s2.refspecs),
        push_options=(*st.push_options, *s2.push_options),
        user_email_override=st.user_email,
        has_unsafe_config_override=has_unsafe,
        has_prohibited_push_mode=bool(s2.prohibited_reasons),
        positional_args=tuple(s2.positional),
        no_verify=s2.no_verify,
        effective_cwd=st.effective_cwd,
        config_entries=tuple(st.config_entries),
        unsafe_config_reasons=all_unsafe,
        prohibited_push_reasons=tuple(s2.prohibited_reasons),
        subcommand_args_index=sub_args_idx,
    )


__all__ = [
    "ALLOWED_RESTRICTED_BARE_PUSH_OPTIONS",
    "ALLOWED_RESTRICTED_LABEL_VALUE",
    "ALLOWED_RESTRICTED_NOTIFY_VALUES",
    "ALLOWED_RESTRICTED_PARAM_PUSH_KEYS",
    "BUILTIN_REPO_SUBCOMMANDS",
    "COMMIT_ALL_LONG_FLAGS",
    "COMMIT_HELP_LONG_FLAGS",
    "COMMIT_OPTIONAL_VALUE_LONG_FLAGS",
    "COMMIT_SHORT_BOOL_CHARS",
    "COMMIT_SHORT_OPTIONAL_CHARS",
    "COMMIT_SHORT_VALUE_CHARS",
    "COMMIT_VALUE_LONG_FLAGS",
    "CONFIG_QUERY_LONG_FLAGS",
    "CONFIG_VALUE_LONG_FLAGS",
    "DEFAULT_PUSH_OPTION_POLICY",
    "GIT_EARLY_EXIT_QUERY_FLAGS",
    "GIT_GLOBAL_VALUE_FLAGS",
    "GitEnvConfigResult",
    "HasPushOptions",
    "MAX_GIT_CONFIG_COUNT",
    "PROHIBITED_GIT_PLUMBING_SUBCOMMANDS",
    "ParsedGitInvocation",
    "ParsedPushRefspec",
    "ParsedRepoInvocation",
    "PushOptionDecision",
    "PushOptionPolicy",
    "READ_ONLY_GIT_SUBCOMMANDS",
    "READ_ONLY_REPO_SUBCOMMANDS",
    "REPO_EARLY_EXIT_GLOBALS",
    "REPO_VALUE_GLOBALS",
    "SAFE_CORE_PAGER_VALUES",
    "SAFE_GIT_CONFIG_KEYS",
    "SAFE_GIT_CONFIG_PREFIXES",
    "SAFE_URL_INSTEADOF_RULES",
    "Stage2Result",
    "SupportsRemoteMutationPolicy",
    "UNSAFE_GIT_ENV_VARS",
    "extract_command_basename",
    "has_control_chars",
    "is_safe_git_config_entry",
    "normalize_git_config_key",
    "parse_git_argv",
    "parse_git_config_env",
    "parse_push_refspec",
    "parse_repo_argv",
    "resolve_long_flag_prefix",
    "resolve_pure_path",
    "validate_push_options_for_actor",
]
