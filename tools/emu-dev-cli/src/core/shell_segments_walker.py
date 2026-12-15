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
"""Pure zero-I/O recursive segment walker backing `core.shell_segments`.

Internal helper module; downstream callers should import via
`core.shell_segments`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Final

from core.shell_lexer import (
    ShellCommandSpan,
    ShellLexResult,
    ShellRedirect,
    lex_shell_command,
)
from core.shell_segments_indirect import assess_command_indirection
from core.shell_segments_scope import (
    LexScopeMap,
    apply_frame_mutation,
    build_lex_scope_map,
    parse_git_or_repo,
)
from core.shell_segments_state import (
    FuncSideEffects,
    ShellFrameState,
    apply_frame_events,
)
from core.shell_segments_subs import (
    emit_case_arm_subs,
    emit_compound_redirect_subs,
    emit_heredoc_subs,
    emit_nested_scripts,
    emit_span_substitutions,
)
from core.shell_segments_types import (
    ScannedShellSegment,
    SegmentOrigin,
    build_header_segment,
    build_overflow_placeholder_segment,
    freeze_env_mapping,
)
from core.shell_wrappers import WrapperUnwrapResult, unwrap_command_prefix

__PURE_ZERO_IO__: Final[bool] = True


def _clone_frame_and_tracker(
    entry: tuple[str, ShellFrameState, str | None, ShellFrameState | None],
) -> tuple[ShellFrameState, ShellFrameState | None]:
    _, frame, _, tracker = entry
    return (frame.clone(), tracker.clone() if tracker is not None else None)


def _join_frame_and_tracker(
    entry: tuple[str, ShellFrameState, str | None, ShellFrameState | None],
    baseline: tuple[ShellFrameState, ShellFrameState | None],
) -> None:
    _, frame, _, tracker = entry
    base_frame, base_tracker = baseline
    frame.join_monotonic(base_frame)
    if tracker is not None and base_tracker is not None:
        tracker.join_monotonic(base_tracker)


def _apply_mutation_to_entry(
    span: ShellCommandSpan,
    entry: tuple[str, ShellFrameState, str | None, ShellFrameState | None],
    unwrap: WrapperUnwrapResult,
    func_summaries: dict[str, FuncSideEffects],
    *,
    conditional: bool,
) -> None:
    _, frame, _, tracker = entry
    apply_frame_mutation(span,
                         frame,
                         unwrap,
                         func_summaries,
                         conditional=conditional)
    if tracker is not None:
        apply_frame_mutation(span,
                             tracker,
                             unwrap,
                             func_summaries,
                             conditional=conditional)


class SegmentWalker:
    """Bounded recursive walker yielding post-order `ScannedShellSegment`s."""

    def __init__(
        self,
        *,
        posix: bool,
        max_depth: int,
        allow_crlf: bool | None,
    ) -> None:
        self.posix = posix
        self.max_depth = max_depth
        self.allow_crlf = allow_crlf
        self._next_index = 0
        self.top_lex_result: ShellLexResult | None = None
        self.top_scope_map: LexScopeMap | None = None
        self.nested_compound_redirects: list[ShellRedirect] = []
        self.nested_has_lex_errors: bool = False

    def _alloc_index(self) -> int:
        idx = self._next_index
        self._next_index += 1
        return idx

    def _emit_after_slot(
        self,
        slot: int,
        scope: LexScopeMap,
        frame: ShellFrameState,
        entry_frames: Mapping[int, ShellFrameState],
        depth: int,
        strict_posix: bool,
    ) -> tuple[list[ScannedShellSegment], bool]:
        """Emits compound-redirect & orphan-heredoc subs scheduled here."""
        out: list[ScannedShellSegment] = []
        overflow = False
        for cr in scope.redirects_after_cmd.get(slot, ()):
            entry_cmd = scope.redirect_block_entry_cmd.get(id(cr))
            r_frame = (entry_frames[entry_cmd] if entry_cmd is not None and
                       entry_cmd in entry_frames else frame)
            segs, over = emit_compound_redirect_subs(
                cr,
                r_frame,
                depth,
                max_depth=self.max_depth,
                walk_fn=self.walk,
                strict_posix=strict_posix,
            )
            out.extend(segs)
            overflow = overflow or over
        for hdoc in scope.orphan_heredocs_after_cmd.get(slot, ()):
            segs, over = emit_heredoc_subs(
                hdoc,
                frame,
                depth,
                max_depth=self.max_depth,
                walk_fn=self.walk,
                strict_posix=strict_posix,
            )
            out.extend(segs)
            overflow = overflow or over
        return (out, overflow)

    def _process_simple_span(
        self,
        span: ShellCommandSpan,
        frame: ShellFrameState,
        depth: int,
        origin: SegmentOrigin,
        *,
        extra_stdin: Sequence[ShellRedirect],
        sub_over: bool,
        lex_over: bool,
        lex_errs: bool,
    ) -> tuple[list[ScannedShellSegment], bool, WrapperUnwrapResult]:
        """Unwraps, scores indirection, and lowers a simple command span."""
        unwrap = unwrap_command_prefix(
            span.word_tokens,
            leading_assignments=span.assignments,
            prefix_keywords=span.prefix_keywords,
            posix=self.posix,
        )
        cmd_frame = frame.clone()
        cmd_frame.apply_env_ops(unwrap.env_ops)
        cmd_frame.apply_chdir_ops(unwrap.chdir_ops)
        cwd_taint = cmd_frame.cwd_is_tainted or unwrap.cwd_is_tainted
        env_taint = cmd_frame.is_env_tainted or unwrap.env_is_tainted
        in_sudo = frame.in_sudo or unwrap.wrapped_by_sudo
        sudo_user = (unwrap.sudo_user
                     if unwrap.sudo_user is not None else frame.sudo_user)
        cmd_frame.cwd_is_tainted = cwd_taint
        if unwrap.env_is_tainted:
            cmd_frame.sticky_env_taint = True
        cmd_frame.in_sudo = in_sudo
        cmd_frame.sudo_user = sudo_user

        exe = unwrap.canonical_command_name
        ind = assess_command_indirection(
            exe,
            unwrap.arg_tokens,
            span,
            is_lookup_query=unwrap.is_lookup_query,
            extra_stdin_redirects=extra_stdin,
        )
        child_segs, child_over = emit_nested_scripts(
            ind.nested_scripts,
            cmd_frame,
            depth,
            max_depth=self.max_depth,
            walk_fn=self.walk,
        )
        p_git, p_repo = parse_git_or_repo(exe, unwrap, cmd_frame)
        span_over = sub_over or child_over or lex_over
        seg = ScannedShellSegment(
            raw_text=span.raw_text,
            start=span.start,
            end=span.end,
            depth=depth,
            origin=origin,
            index=self._alloc_index(),
            command_head=unwrap.command_head,
            executable=exe,
            argv=unwrap.argv,
            raw_words=tuple(t.raw_text for t in span.word_tokens),
            prefix_keywords=unwrap.prefix_keywords,
            wrappers=unwrap.wrappers,
            command_cwd=cmd_frame.cwd,
            cwd_is_tainted=cwd_taint,
            env_overrides=freeze_env_mapping(cmd_frame.env_overrides),
            dynamic_env_vars=frozenset(cmd_frame.env_dynamic),
            env_is_tainted=env_taint,
            wrapped_by_sudo=in_sudo,
            sudo_user=sudo_user,
            exec_argv0_override=unwrap.exec_argv0_override,
            is_exec_builtin=unwrap.is_exec_builtin,
            is_lookup_query=unwrap.is_lookup_query,
            is_assignment_only=span.is_assignment_only,
            header_kind=span.header_kind,
            is_indirect_exec=(unwrap.is_indirect_exec or ind.is_indirect_exec),
            indirect_exec_reasons=(*unwrap.indirect_exec_reasons, *ind.reasons),
            exceeded_max_depth=span_over,
            has_dynamic_expansion=span.has_dynamic_expansion,
            had_dynamic_operand=unwrap.had_dynamic_operand,
            has_lex_errors=lex_errs,
            launched_via_python=unwrap.launched_via_python,
            python_script_path=unwrap.python_script_path,
            enclosing_function=span.enclosing_function,
            subshell_depth=span.subshell_depth,
            brace_depth=span.brace_depth,
            in_case_arm=span.in_case_arm,
            piped_from_previous=span.piped_from_previous,
            pipes_to_next=span.pipes_to_next,
            separator_before=span.separator_before,
            separator_after=span.separator_after,
            redirects=span.redirects,
            heredocs=span.heredocs,
            herestrings=span.herestrings,
            tokens=span.word_tokens,
            arg_tokens=unwrap.arg_tokens,
            parsed_git=p_git,
            parsed_repo=p_repo,
            source_span=span,
        )
        return ([*child_segs, seg], span_over, unwrap)

    def walk(
        self,
        command: str,
        initial_frame: ShellFrameState,
        depth: int,
        origin: SegmentOrigin,
        strict_posix: bool,
    ) -> tuple[list[ScannedShellSegment], bool]:
        """Lexes `command` and returns `(segments, any_depth_overflow)`."""
        if not command:
            return ([], False)
        lex_res = lex_shell_command(
            command,
            posix=self.posix,
            allow_crlf=self.allow_crlf,
            strict_posix=strict_posix,
        )
        scope = build_lex_scope_map(lex_res)
        if depth == 0 and self.top_lex_result is None:
            self.top_lex_result = lex_res
            self.top_scope_map = scope
        elif depth > 0:
            if lex_res.compound_redirects:
                self.nested_compound_redirects.extend(
                    lex_res.compound_redirects)
            if lex_res.has_errors:
                self.nested_has_lex_errors = True
        lex_over = lex_res.exceeded_nesting_depth
        lex_errs = lex_res.has_errors
        stack: list[tuple[str, ShellFrameState, str | None,
                          ShellFrameState | None]] = [("root", initial_frame,
                                                       None, None)]
        func_summaries: dict[str, FuncSideEffects] = {}
        and_or_baselines: dict[int, tuple[ShellFrameState,
                                          ShellFrameState | None]] = {}
        pending_and_or: set[int] = set()
        entry_frames: dict[int, ShellFrameState] = {}
        needed_entries = set(scope.redirect_block_entry_cmd.values())
        emitted: list[ScannedShellSegment] = []
        any_overflow = lex_over

        pre_segs, pre_over = self._emit_after_slot(-1, scope, stack[-1][1],
                                                   entry_frames, depth,
                                                   strict_posix)
        emitted.extend(pre_segs)
        any_overflow = any_overflow or pre_over

        for span in lex_res.commands:
            if span.index in needed_entries:
                entry_frames[span.index] = stack[-1][1].clone()
            for arm in scope.arms_before_cmd.get(span.index, ()):
                a_segs, a_over = emit_case_arm_subs(
                    arm,
                    stack[-1][1],
                    depth,
                    max_depth=self.max_depth,
                    walk_fn=self.walk,
                    strict_posix=strict_posix,
                )
                emitted.extend(a_segs)
                any_overflow = any_overflow or a_over

            pre_depth = len(stack)
            if pre_depth in and_or_baselines:
                if span.separator_before == "||":
                    _join_frame_and_tracker(stack[-1],
                                            and_or_baselines[pre_depth])
                elif (span.separator_before != "&&" and
                      not (pre_depth in pending_and_or and
                           span.frame_events_before)):
                    _join_frame_and_tracker(stack[-1],
                                            and_or_baselines.pop(pre_depth))
            pending_and_or.discard(pre_depth)

            apply_frame_events(stack, span.frame_events_before, func_summaries)
            frame = stack[-1][1]
            sub_segs, sub_over = emit_span_substitutions(
                span,
                frame,
                depth,
                max_depth=self.max_depth,
                walk_fn=self.walk,
                strict_posix=strict_posix,
            )
            emitted.extend(sub_segs)

            if span.is_compound_header:
                span_over = sub_over or lex_over
                any_overflow = any_overflow or span_over
                emitted.append(
                    build_header_segment(
                        span,
                        cwd=frame.cwd,
                        cwd_is_tainted=frame.cwd_is_tainted,
                        env_overrides=frame.env_overrides,
                        env_dynamic=frozenset(frame.env_dynamic),
                        env_is_tainted=frame.is_env_tainted,
                        index=self._alloc_index(),
                        depth=depth,
                        origin=origin,
                        exceeded_depth=span_over,
                        has_lex_errors=lex_errs,
                        wrapped_by_sudo=frame.in_sudo,
                        sudo_user=frame.sudo_user,
                    ))
            else:
                seg_batch, span_over, unwrap = self._process_simple_span(
                    span,
                    frame,
                    depth,
                    origin,
                    extra_stdin=scope.cmd_stdin_redirects.get(span.index, ()),
                    sub_over=sub_over,
                    lex_over=lex_over,
                    lex_errs=lex_errs,
                )
                emitted.extend(seg_batch)
                any_overflow = any_overflow or span_over
                is_cond = (span.index in scope.conditional_cmd_indices or
                           span.separator_before == "||")
                _apply_mutation_to_entry(
                    span,
                    stack[-1],
                    unwrap,
                    func_summaries,
                    conditional=is_cond,
                )

            depth_key = len(stack)
            if span.separator_after in ("&&", "||"):
                if (span.separator_before not in ("&&", "||") and
                        depth_key not in and_or_baselines):
                    and_or_baselines[depth_key] = _clone_frame_and_tracker(
                        stack[-1])
                if (span.separator_after == "||" and
                        depth_key in and_or_baselines):
                    _join_frame_and_tracker(stack[-1],
                                            and_or_baselines[depth_key])
                pending_and_or.add(depth_key)
            else:
                pending_and_or.discard(depth_key)
                if depth_key in and_or_baselines:
                    _join_frame_and_tracker(stack[-1],
                                            and_or_baselines.pop(depth_key))

            apply_frame_events(stack, span.frame_events_after, func_summaries)
            for d_key in [k for k in and_or_baselines if k > len(stack)]:
                and_or_baselines.pop(d_key, None)
            pending_and_or.difference_update(
                [k for k in pending_and_or if k > len(stack)])

            post_segs, post_over = self._emit_after_slot(
                span.index, scope, stack[-1][1], entry_frames, depth,
                strict_posix)
            emitted.extend(post_segs)
            any_overflow = any_overflow or post_over

        apply_frame_events(stack, lex_res.trailing_frame_events, func_summaries)
        for arm in scope.trailing_arms:
            a_segs, a_over = emit_case_arm_subs(
                arm,
                stack[-1][1],
                depth,
                max_depth=self.max_depth,
                walk_fn=self.walk,
                strict_posix=strict_posix,
            )
            emitted.extend(a_segs)
            any_overflow = any_overflow or a_over

        if any_overflow:
            if emitted and not any(s.exceeded_max_depth for s in emitted):
                emitted[-1] = replace(emitted[-1], exceeded_max_depth=True)
            elif not emitted:
                top = stack[-1][1]
                emitted.append(
                    build_overflow_placeholder_segment(
                        command,
                        cwd=top.cwd,
                        cwd_is_tainted=top.cwd_is_tainted,
                        env_overrides=top.env_overrides,
                        env_dynamic=frozenset(top.env_dynamic),
                        env_is_tainted=top.is_env_tainted,
                        index=self._alloc_index(),
                        depth=depth,
                        max_depth=self.max_depth,
                        origin=origin,
                        has_lex_errors=lex_errs,
                        wrapped_by_sudo=top.in_sudo,
                        sudo_user=top.sudo_user,
                    ))
        return (emitted, any_overflow)
