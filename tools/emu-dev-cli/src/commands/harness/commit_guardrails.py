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
"""Fail-closed, dialect-aware `git commit` PreToolUse guardrail helper."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Final

from commands.harness.code_guardrails import find_goldfish_repo_root
from commands.harness.commit_flag_parser import (ParsedCommitFlags,
                                                 append_commit_trailers,
                                                 extract_commit_sub_tokens,
                                                 extract_simple_var_name,
                                                 parse_commit_flag_tokens,
                                                 validate_commit_trailers)
from commands.harness.commit_path_analysis import (
    CommitEvalContext, expand_home_tilde_or_none, has_env_chdir,
    has_home_mutation, reparse_git_invocation_for_segment, resolve_commit_path,
    token_has_unquoted_tilde_prefix)
from commands.harness.commit_stdin_redirects import (
    classify_posix_fd_path, extract_stdin_payload,
    has_prior_exec_stdin_redirect, split_enclosing_compound_redirects)
from commands.harness.commit_write_check import (has_unquoted_brace_expansion,
                                                 is_written_by_command,
                                                 resolve_file_var)
from commands.harness.git_global_scan import scan_git_global_tokens
from commands.harness.upload_segment_checks import (
    check_commit_segment_security, track_windows_cd_shadow)
from commands.harness.upload_sibling_policy import (is_absolute_path_literal,
                                                    is_static_git_help,
                                                    normalize_exe_base)
from core.actor_policy import ActorPolicy
from core.git_argv import ParsedGitInvocation
from core.shell_segments import (ScannedShellSegment, ShellSegmentScan,
                                 scan_normalized_shell_segments)
from lib import wiki_doc_lint
from lib.commit_dialects import (DialectSpec, resolve_commit_dialect,
                                 validate_commit_message)

SEMANTIC_COMMIT_BLOCK_PREFIX: Final[str] = (
    "Blocked by AEMU Harness Semantic Commit Guardrail")


def _deny(message: str) -> tuple[bool, str]:
    return (False, f"{SEMANTIC_COMMIT_BLOCK_PREFIX}: {message}")


def _format_dialect_error(spec: DialectSpec, errors: Sequence[str]) -> str:
    bullets = "\n".join(f"  - {err}" for err in errors)
    return (f"{SEMANTIC_COMMIT_BLOCK_PREFIX} ({spec.display_name} / "
            f"{spec.dialect.value}):\n{bullets}\nTip: {spec.remediation_hint} "
            "Or run 'emu-dev-cli workflow create-commit' / "
            "'emu-dev-cli workflow amend-commit'.")


def _eval_stdin(
    seg_idx: int,
    seg: ScannedShellSegment,
    spec: DialectSpec,
    trailers: Sequence[str],
    ctx: CommitEvalContext,
) -> tuple[bool, str]:
    pre_pipe, post_pipe = split_enclosing_compound_redirects(
        seg, ctx.lex_result, ctx.scope_map)
    body, label, err = extract_stdin_payload(
        (*post_pipe, *seg.redirects),
        outer_redirects=pre_pipe,
        piped_stdin=seg.piped_from_previous,
    )
    if err is not None:
        return _deny(err)
    if seg.depth == 0 and has_prior_exec_stdin_redirect(
            seg_idx, seg, ctx.segments, pre_pipe=pre_pipe, post_pipe=post_pipe,
            lex_result=ctx.lex_result):
        return _deny(
            "cannot verify persistent 'exec' stdin redirect for commit message "
            "stdin; pass a literal message with '-m' or file path to '-F'.")
    if body is None:
        if seg.depth > 0:
            return _deny(
                "cannot verify enclosing stdin redirect for '-F -'; pass a "
                "heredoc directly on the command or use '-m'.")
        return (True, "Skipped Semantic Commit validation: message is read "
                "from stdin (-F -)")
    full_msg = append_commit_trailers(body, trailers)
    errors = validate_commit_message(full_msg, dialect=spec)
    if errors:
        return (False, _format_dialect_error(spec, errors))
    return (True,
            f"Verified {spec.display_name} commit message from {label} (-F -)")


def _check_goldfish_drift(target_dir: Path) -> tuple[bool, str] | None:
    try:
        goldfish_root = (find_goldfish_repo_root(target_dir)
                         if target_dir.is_dir() else None)
        if goldfish_root is None:
            return None
        in_repo = (goldfish_root.parent.name == "generic" and
                   goldfish_root.parent.parent.name == "hardware")
        scan_root = (goldfish_root.parent.parent.parent
                     if in_repo else goldfish_root)
        raw_issues = wiki_doc_lint.lint_wiki_documents([str(scan_root)
                                                       ]).get("issues", [])
    except (OSError, RuntimeError, ValueError):
        return None
    issues = [
        issue for issue in raw_issues
        if "goldfish" in issue.get("file", "") or scan_root == goldfish_root
    ]
    if not issues:
        return None
    bullets = "\n".join(f"  - [{item['kind']}] {item['file']}: "
                        f"{item['message']}" for item in issues[:5])
    return (False,
            f"Blocked by AEMU Harness Documentation Drift Guardrail:\n{bullets}"
            "\nTip: Update out-of-sync AGENTS.md / ARCHITECTURE.md references "
            "or run 'emu-dev-cli docs lint --fix' before committing.")


def _eval_file_arg(
    seg_idx: int,
    seg: ScannedShellSegment,
    ctx: CommitEvalContext,
    effective_cwd: str,
    spec: DialectSpec,
    flags: ParsedCommitFlags,
    trailers: Sequence[str],
    *,
    has_abs_dash_c: bool,
) -> tuple[bool, str]:
    for prior in flags.file_args[:-1]:
        if (prior.literal_path is None or prior.token.has_unquoted_glob or
                has_unquoted_brace_expansion(prior.token)):
            return _deny(
                f"cannot resolve dynamic, glob, or brace prior '-F' path "
                f"{prior.token.raw_text!r}; pass a single literal '-F' path.")
    file_arg = flags.file_args[-1]
    raw_label = (file_arg.literal_path if file_arg.literal_path is not None else
                 file_arg.token.raw_text)
    file_literal = file_arg.literal_path
    expand_tilde = token_has_unquoted_tilde_prefix(file_arg.token)
    if file_literal is None:
        var_name = extract_simple_var_name(file_arg.token)
        if var_name is None:
            return _deny(f"cannot resolve dynamic '-F' path {raw_label!r}.")
        file_literal, var_err = resolve_file_var(var_name, file_arg, seg_idx,
                                                 seg, ctx)
        if var_err is not None:
            return _deny(var_err)
        if file_literal is None:
            if len(flags.file_args) > 1 or flags.messages:
                return _deny(f"unresolved '{raw_label}' alongside '-F'/'-m'.")
            return (True, "Skipped Semantic Commit validation: could not "
                    f"resolve shell variables in commit message path "
                    f"'{raw_label}'")
        expand_tilde = False
    if file_literal == "-":
        return _eval_stdin(seg_idx, seg, spec, trailers, ctx)
    if (file_arg.literal_path is not None and
        (file_arg.token.has_unquoted_glob or
         has_unquoted_brace_expansion(file_arg.token))):
        return _deny(
            f"cannot safely resolve glob or brace '-F' path '{raw_label}'.")
    resolved_raw = file_literal
    if expand_tilde and file_literal.startswith("~"):
        expanded = expand_home_tilde_or_none(file_literal, ctx.home_mutated)
        if expanded is None:
            return _deny(f"cannot safely resolve '-F' path '{raw_label}'.")
        resolved_raw = expanded
    if (ctx.cwd_states[seg_idx][1] and not has_abs_dash_c and
            not is_absolute_path_literal(resolved_raw)):
        return _deny(
            f"relative '-F' path '{raw_label}' after tainted dir change.")
    fd_kind = classify_posix_fd_path(resolved_raw, effective_cwd)
    if fd_kind == "stdin":
        return _eval_stdin(seg_idx, seg, spec, trailers, ctx)
    if fd_kind == "fd":
        return _deny(
            f"cannot inspect file descriptor path '{raw_label}' for '-F'.")
    msg_path = resolve_commit_path(resolved_raw,
                                   effective_cwd,
                                   expand_tilde=False,
                                   home_mutated=ctx.home_mutated)
    if msg_path is None:
        return _deny(f"cannot safely resolve '-F' path '{raw_label}'.")
    if is_written_by_command(msg_path, ctx):
        return _deny(
            f"commit message file '{msg_path}' (from -F '{raw_label}') is "
            "written by this same command, so the PreToolUse hook cannot "
            "validate it before git reads it. Write the file in a separate "
            f"command first, then run 'git commit -F {raw_label}' on its own.")
    try:
        if not msg_path.is_file():
            return _deny(
                f"commit message file '{msg_path}' (from -F '{raw_label}') "
                "does not exist when the PreToolUse hook runs. Create it in a "
                "separate command before running 'git commit -F', or use "
                "'emu-dev-cli workflow create-commit'.")
        content = msg_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return _deny(
            f"cannot inspect commit message file '{raw_label}' "
            f"({type(exc).__name__}); verify the file is readable UTF-8 text "
            "and retry.")
    errors = ([f"Commit message file '{msg_path}' is empty."]
              if not content.strip() else validate_commit_message(
                  append_commit_trailers(content, trailers), dialect=spec))
    if errors:
        return (False, _format_dialect_error(spec, errors))
    return (True,
            f"Verified {spec.display_name} commit message file '{raw_label}'")


def _check_segment_drift(
    seg_idx: int,
    seg: ScannedShellSegment,
    parsed: ParsedGitInvocation,
    has_dir_override: bool,
    ctx: CommitEvalContext,
) -> tuple[bool, str] | None:
    """Checks distinct targeted repo directories for goldfish doc drift."""
    drift_candidates: list[Path] = []
    seen_dirs: set[Path] = set()
    for raw_dir in (parsed.work_tree_override, parsed.repo_identity_path,
                    parsed.effective_cwd):
        if not raw_dir:
            continue
        resolved = resolve_commit_path(raw_dir,
                                       ctx.base_cwd,
                                       expand_tilde=False,
                                       home_mutated=ctx.home_mutated)
        if resolved is None:
            return _deny(f"cannot expand repository path '{raw_dir}'; pass an "
                         "explicit absolute '-C <repo>' path.")
        if resolved not in seen_dirs:
            seen_dirs.add(resolved)
            drift_candidates.append(resolved)
    has_dir_change = (
        has_dir_override or parsed.work_tree_override is not None or
        seg.command_cwd != ctx.base_cwd or
        any(str(cand) != ctx.base_cwd for cand in drift_candidates) or
        has_env_chdir(seg) or any(
            normalize_exe_base(prev.executable) in ("cd", "pushd")
            for prev in ctx.segments[:seg_idx]))
    if not (ctx.has_explicit_cwd or has_dir_change):
        return None
    for cand_dir in drift_candidates:
        drift = _check_goldfish_drift(cand_dir)
        if drift is not None and not drift[0]:
            return drift
    return None


def _resolve_segment_dialect(
    parsed: ParsedGitInvocation,
) -> tuple[DialectSpec | None, tuple[bool, str] | None]:
    """Resolves the target repository's `DialectSpec`, with safe errors."""
    try:
        resolution = resolve_commit_dialect(parsed.repo_identity_path)
        if not resolution.is_fallback:
            return (resolution.spec, None)
        for alt_path in (parsed.work_tree_override, parsed.effective_cwd):
            if not alt_path or alt_path == parsed.repo_identity_path:
                continue
            alt_res = resolve_commit_dialect(alt_path)
            if not alt_res.is_fallback:
                return (alt_res.spec, None)
        return (resolution.spec, None)
    except (OSError, RuntimeError, ValueError) as exc:
        return (None,
                _deny(f"failed to resolve commit dialect for "
                      f"'{parsed.repo_identity_path}' "
                      f"({type(exc).__name__}); verify the repository path "
                      "and Git metadata, or pass '-C <repo>'."))


def _eval_segment(
    seg_idx: int,
    seg: ScannedShellSegment,
    ctx: CommitEvalContext,
) -> tuple[bool, str] | None:
    parsed = seg.parsed_git
    if (parsed is None or parsed.subcommand.lower() != "commit" or
            is_static_git_help(seg)):
        return None
    if seg.wrapped_by_sudo or seg.exceeded_max_depth:
        return _deny("unsafe wrapper or exceeded depth on 'git commit'; run "
                     "'git commit' directly without 'sudo'.")
    is_dashed = normalize_exe_base(seg.executable) == "git-commit"
    scan = scan_git_global_tokens(seg.arg_tokens, is_dashed=is_dashed)
    reparsed, tilde_err = reparse_git_invocation_for_segment(seg_idx,
                                                             seg,
                                                             ctx,
                                                             scan=scan)
    if tilde_err is not None or reparsed is None:
        return _deny(tilde_err or "cannot expand repository path.")
    parsed = reparsed
    has_env_dir = ("GIT_DIR" in seg.env_overrides or
                   "GIT_WORK_TREE" in seg.env_overrides)
    sub_result = extract_commit_sub_tokens(scan, is_dashed_commit=is_dashed,
                                           has_env_dir_override=has_env_dir)
    if sub_result is None:
        return _deny("cannot parse dynamic or malformed 'git commit' options; "
                     "pass literal options and retry.")
    sub_tokens, has_dir_override = sub_result
    drift_err = _check_segment_drift(seg_idx, seg, parsed, has_dir_override,
                                     ctx)
    if drift_err is not None:
        return drift_err
    flags = parse_commit_flag_tokens(sub_tokens)
    if flags.error is not None:
        return _deny(flags.error)
    is_no_edit_amend = (flags.amend and flags.no_edit and
                        not flags.file_args and not flags.messages)
    if is_no_edit_amend and not flags.trailers:
        return (True, "Allowed git commit --amend --no-edit")
    spec, dialect_err = _resolve_segment_dialect(parsed)
    if dialect_err is not None or spec is None:
        return dialect_err
    trailers: tuple[str, ...] = ()
    if flags.trailers:
        trailers, trailer_errors = validate_commit_trailers(
            flags.trailers, spec)
        if trailer_errors:
            return (False, _format_dialect_error(spec, trailer_errors))
    if is_no_edit_amend:
        return (True, "Allowed git commit --amend --no-edit")
    verdict: tuple[bool, str] | None = None
    if flags.file_args:
        verdict = _eval_file_arg(seg_idx, seg, ctx, parsed.effective_cwd, spec,
                                 flags, trailers,
                                 has_abs_dash_c=scan.has_abs_dash_c)
        if not verdict[0]:
            return verdict
    if flags.messages:
        paragraphs = [
            part[:-2] if part.endswith("\r\n") else
            (part[:-1] if part.endswith("\n") else part)
            for part in flags.messages
        ]
        msg_text = append_commit_trailers("\n\n".join(paragraphs), trailers)
        errors = validate_commit_message(msg_text, dialect=spec)
        if errors:
            return (False, _format_dialect_error(spec, errors))
        verdict = (True, f"Verified inline {spec.display_name} commit message")
    return verdict


def evaluate_git_commit_command(
    command: str,
    default_cwd: Path | None = None,
    *,
    actor_policy: ActorPolicy | None = None,
    scan: ShellSegmentScan | None = None,
) -> tuple[bool, str] | None:
    """Validates every `git commit` segment against its resolved repo dialect.

    Pre-subcommand dynamic expansions in `git` global options or subcommand
    slots (e.g. `git $X commit` or `git -C "$DIR" ...`) fail closed across all
    `git` segments via `check_commit_segment_security`, stopping early on
    `GIT_EARLY_EXIT_QUERY_FLAGS` (`--version`, `--help`, `-h`, `-v`, etc.).

    Returns:
      - `None` when no `git` segment triggers a fail-closed dynamic-option
        block and the command contains no non-help `git commit` invocation (or
        opens an interactive editor with neither `-m`/`-F` nor `--no-edit`).
      - `(True, reason)` when all validated `git commit` segments pass (or read
        a non-heredoc stdin/unresolved single simple `$VAR` skip case).
      - `(False, reason)` on the first security, drift, parse, or dialect block.
    """
    if not command:
        return None
    try:
        base_cwd = str((default_cwd or
                        Path.cwd()).expanduser().resolve(strict=False))
    except (OSError, RuntimeError, ValueError):
        base_cwd = str(default_cwd or ".")

    if (scan is not None and scan.lex_result is not None and
            scan.scope_map is not None):
        active_scan = scan
    else:
        active_scan = scan_normalized_shell_segments(command,
                                                     initial_cwd=base_cwd)
    segs = active_scan.segments
    active_lex = active_scan.lex_result
    active_scope = active_scan.scope_map
    assert active_lex is not None and active_scope is not None
    cwd_states = tuple(
        track_windows_cd_shadow(segs,
                                base_cwd,
                                active_scope.conditional_cmd_indices,
                                allow_amp_separator=False))
    sec_err = check_commit_segment_security(
        command,
        block_prefix=SEMANTIC_COMMIT_BLOCK_PREFIX,
        initial_cwd=base_cwd,
        actor_policy=actor_policy,
        segments=segs,
        cwd_states=cwd_states,
    )
    if sec_err is not None:
        return sec_err
    if not any(seg.parsed_git is not None and seg.parsed_git.subcommand.lower()
               == "commit" and not is_static_git_help(seg) for seg in segs):
        return None
    nested_cr = active_scan.nested_compound_redirects

    ctx = CommitEvalContext(
        segments=segs,
        cwd_states=cwd_states,
        lex_result=active_lex,
        scope_map=active_scope,
        base_cwd=base_cwd,
        home_mutated=has_home_mutation(segs,
                                       active_lex,
                                       nested_compound_redirects=nested_cr),
        nested_compound_redirects=nested_cr,
        nested_has_lex_errors=active_scan.nested_has_lex_errors,
        has_explicit_cwd=default_cwd is not None,
    )
    last_verdict: tuple[bool, str] | None = None
    for idx, seg in enumerate(segs):
        verdict = _eval_segment(idx, seg, ctx)
        if verdict is not None:
            if not verdict[0]:
                return verdict
            last_verdict = verdict
    return last_verdict


__all__: Final[tuple[str, ...]] = (
    "SEMANTIC_COMMIT_BLOCK_PREFIX",
    "evaluate_git_commit_command",
)
