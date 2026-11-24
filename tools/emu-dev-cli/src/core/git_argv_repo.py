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
"""Pure zero-I/O `repo(1)` global and `repo upload` argv state machine.

Internal helper module; downstream callers should import via `core.git_argv`
(or `clients.git_service`).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import PurePath
from typing import Final

from core.git_argv_config import (
    collect_positional_only,
    consume_short_opt_value,
    is_standalone_help_args,
    resolve_pure_path,
    validate_git_branch_name,
)
from core.git_argv_repo_tables import (
    BUILTIN_REPO_SUBCOMMANDS,
    ParsedRepoInvocation,
    READ_ONLY_REPO_SUBCOMMANDS,
    REPO_BOOL_GLOBALS,
    REPO_COLOR_CHOICES,
    REPO_EARLY_EXIT_GLOBALS,
    REPO_VALUE_GLOBALS,
    UPLOAD_BOOL_FLAG_ATTRS,
    UPLOAD_BOOL_NOOP_FLAGS,
    UPLOAD_LIST_VALUE_ATTRS,
    UPLOAD_LONG_VALUE_FLAGS,
    UPLOAD_SCALAR_VALUE_ATTRS,
    UPLOAD_SHORT_BOOL_ATTRS,
    UPLOAD_SHORT_VALUES,
)

__PURE_ZERO_IO__: Final[bool] = True


def _split_csv(raw: str) -> list[str]:
    """Splits a comma-delimited option value, keeping control chars intact."""
    # Strip literal ASCII spaces only so control bytes (`\n`, `\r`, `\t`) stay
    # visible to `PushOptionPolicy` control-character validation.
    if not raw.strip(" "):
        return [""] if not raw else [raw]
    return [item.strip(" ") for item in raw.split(",")]


@dataclass(frozen=True)
class _RepoGlobalsResult:
    """Immutable result of parsing `repo(1)` pre-subcommand `global_options`."""

    next_index: int
    global_flags: tuple[str, ...]
    submanifest_path: str | None
    early_exit: bool
    unknown_tokens: tuple[str, ...]
    unknown_reasons: tuple[str, ...]


@dataclass(slots=True)
class _UploadState:
    """Mutable accumulator for `repo upload` options during scanning."""

    is_help_or_query: bool = False
    is_dry_run: bool = False
    is_current_branch: bool = False
    branch_override: str | None = None
    dest_branch: str | None = None
    topic: str | None = None
    auto_topic: bool = False
    hashtags: list[str] = field(default_factory=list)
    hashtag_branch: bool = False
    labels: list[str] = field(default_factory=list)
    patchset_description: str | None = None
    reviewers: list[str] = field(default_factory=list)
    cc: list[str] = field(default_factory=list)
    push_options: list[str] = field(default_factory=list)
    no_emails: bool = False
    is_wip: bool = False
    is_private: bool = False
    is_ready: bool = False
    bypass_hooks: bool = False
    ignore_hooks: bool = False
    no_cert_checks: bool = False
    yes: bool = False
    jobs: str | None = None

    def set_value(self, kind: str, val: str) -> None:
        if kind == "push_option":
            self.push_options.append(val)
        elif kind in UPLOAD_LIST_VALUE_ATTRS:
            getattr(self, kind).extend(_split_csv(val))
        else:
            setattr(self, UPLOAD_SCALAR_VALUE_ATTRS[kind], val)

    def build_normalized_push_options(
        self,) -> tuple[tuple[str, ...], list[str], list[str]]:
        """Builds canonical push-option tokens plus smuggling error notices."""
        opts = list(self.push_options)
        bad_tokens: list[str] = []
        bad_reasons: list[str] = []

        opts.extend(f"label={lbl}" for lbl in self.labels)
        if self.is_wip:
            opts.append("wip")
        if self.is_private:
            opts.append("private")
        if self.is_ready:
            opts.append("ready")
        if self.no_emails:
            opts.append("notify=NONE")

        if self.topic is not None:
            if "," in self.topic or "%" in self.topic:
                bad_tokens.append(f"--topic={self.topic}")
                bad_reasons.append(
                    f"Disallowed magic delimiter in '--topic={self.topic}'; "
                    "remove ',' and '%' characters.")
                head, *rest_commas = self.topic.split(",")
                if "%" in head:
                    t_head, t_pct = head.split("%", 1)
                    opts.append(f"topic={t_head}")
                    opts.append(t_pct)
                else:
                    opts.append(f"topic={head}")
                for frag in rest_commas:
                    opts.extend(frag.split("%"))
            else:
                opts.append(f"topic={self.topic}")

        for opt_key, values in (
            ("hashtag", self.hashtags),
            ("r", self.reviewers),
            ("cc", self.cc),
        ):
            for entry in values:
                if "%" in entry:
                    head, tail = entry.split("%", 1)
                    bad_tokens.append(f"{opt_key}={entry}")
                    bad_reasons.append(
                        f"Disallowed '%' delimiter in '{opt_key}={entry}'; "
                        "remove Gerrit refspec suffixes.")
                    opts.append(f"{opt_key}={head}")
                    opts.extend(tail.split(","))
                else:
                    opts.append(f"{opt_key}={entry}")

        if self.patchset_description is not None:
            opts.append(f"m={self.patchset_description}")

        if self.dest_branch is not None:
            raw_dest = self.dest_branch
            if "%" in raw_dest:
                branch_part, raw_suffix = raw_dest.split("%", 1)
                bad_tokens.append(f"--dest={raw_dest}")
                bad_reasons.append(
                    f"Disallowed '%' magic option suffix in destination "
                    f"branch {raw_dest!r}; pass explicit push options via '-o'."
                )
                opts.extend(raw_suffix.split(","))
            else:
                branch_part = raw_dest
            check_branch = branch_part
            if check_branch.startswith("refs/heads/"):
                check_branch = check_branch[len("refs/heads/"):]
            err = validate_git_branch_name(check_branch, full_ref=raw_dest)
            if err:
                bad_tokens.append(f"--dest={raw_dest}")
                bad_reasons.append(err)

        return (tuple(opts), bad_tokens, bad_reasons)

    def to_invocation(
        self,
        *,
        command_cwd: str,
        submanifest_path: str | None,
        projects: Sequence[str],
        global_flags: Sequence[str],
        unknown_tokens: Sequence[str],
        unknown_reasons: Sequence[str],
    ) -> ParsedRepoInvocation:
        """Converts accumulated upload state into a frozen invocation."""
        norm_opts, extra_toks, extra_reasons = (
            self.build_normalized_push_options())
        all_unk = (*unknown_tokens, *extra_toks)
        all_reasons = (*unknown_reasons, *extra_reasons)
        has_bad = bool(all_unk)
        return ParsedRepoInvocation(
            subcommand="upload",
            command_cwd=command_cwd,
            is_help_or_query=self.is_help_or_query and not has_bad,
            mutates_head_or_refs=(not self.is_help_or_query) or has_bad,
            is_dry_run=self.is_dry_run,
            is_current_branch=self.is_current_branch,
            branch_override=self.branch_override,
            dest_branch=self.dest_branch,
            topic=self.topic,
            auto_topic=self.auto_topic,
            hashtags=tuple(self.hashtags),
            hashtag_branch=self.hashtag_branch,
            labels=tuple(self.labels),
            patchset_description=self.patchset_description,
            reviewers=tuple(self.reviewers),
            cc=tuple(self.cc),
            push_options=tuple(self.push_options),
            normalized_push_options=norm_opts,
            no_emails=self.no_emails,
            is_wip=self.is_wip,
            is_private=self.is_private,
            is_ready=self.is_ready,
            bypass_hooks=self.bypass_hooks,
            ignore_hooks=self.ignore_hooks,
            no_cert_checks=self.no_cert_checks,
            yes=self.yes,
            jobs=self.jobs,
            submanifest_path=submanifest_path,
            projects=tuple(projects),
            positional_args=tuple(projects),
            global_flags=tuple(global_flags),
            unknown_tokens=all_unk,
            unknown_reasons=all_reasons,
            has_unknown_flag_or_alias=has_bad)


def _consume_repo_globals(tokens: Sequence[str]) -> _RepoGlobalsResult:
    """Strips `.repo/repo/main.py:98-222` pre-subcommand `global_options`."""
    idx, submanifest, early = 0, None, False
    gflags: list[str] = []
    unk: list[str] = []
    reasons: list[str] = []
    while idx < len(tokens):
        tok = tokens[idx]
        if not tok.startswith("-") or tok == "-":
            break
        if tok == "--":
            unk.append(tok)
            reasons.append("Unexpected '--' before repo subcommand.")
            idx += 1
            break
        if tok in REPO_EARLY_EXIT_GLOBALS:
            gflags.append(tok)
            early = True
            idx += 1
            break
        if tok in REPO_BOOL_GLOBALS:
            gflags.append(tok)
            idx += 1
            continue
        if "=" in tok and tok.startswith("--"):
            name, val = tok.split("=", 1)
            if name in REPO_VALUE_GLOBALS:
                gflags.append(tok)
                if name == "--color" and val not in REPO_COLOR_CHOICES:
                    unk.append(tok)
                    reasons.append(
                        f"Invalid '--color' value {val!r}; expected one of: "
                        "always, auto, never.")
                elif name == "--submanifest-path":
                    submanifest = val
                idx += 1
                continue
        if tok in REPO_VALUE_GLOBALS:
            gflags.append(tok)
            if idx + 1 >= len(tokens):
                unk.append(tok)
                reasons.append(f"Missing value for repo global option {tok!r}.")
                idx += 1
                break
            val = tokens[idx + 1]
            if tok == "--color" and val not in REPO_COLOR_CHOICES:
                unk.append(f"{tok}={val}")
                reasons.append(
                    f"Invalid '--color' value {val!r}; expected one of: "
                    "always, auto, never.")
            elif tok == "--submanifest-path":
                submanifest = val
            idx += 2
            continue
        if len(tok) > 2 and not tok.startswith("--") and all(
                ch in ("h", "p") for ch in tok[1:]):
            gflags.append(tok)
            idx += 1
            if "h" in tok[1:]:
                early = True
                break
            continue
        unk.append(tok)
        reasons.append(f"Unrecognized repo global option {tok!r}.")
        idx += 1
    return _RepoGlobalsResult(next_index=idx,
                              global_flags=tuple(gflags),
                              submanifest_path=submanifest,
                              early_exit=early,
                              unknown_tokens=tuple(unk),
                              unknown_reasons=tuple(reasons))


def _parse_upload_subargs(
    sub_args: Sequence[str],
) -> tuple[_UploadState, tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """Parses `repo upload` options without `STOP_AT_NON_OPTION`."""
    st = _UploadState()
    projects: list[str] = []
    unk: list[str] = []
    reasons: list[str] = []
    idx, after_dd = 0, False
    while idx < len(sub_args):
        tok = sub_args[idx]
        if after_dd or not tok.startswith("-") or tok == "-":
            projects.append(tok)
            idx += 1
        elif tok == "--":
            after_dd = True
            idx += 1
        elif tok.startswith("--"):
            if "=" in tok:
                flag, val = tok.split("=", 1)
                kind = UPLOAD_LONG_VALUE_FLAGS.get(flag)
                if kind is not None:
                    st.set_value(kind, val)
                else:
                    unk.append(tok)
                    reasons.append(
                        f"Unrecognized 'repo upload' option {tok!r}.")
            elif tok in UPLOAD_LONG_VALUE_FLAGS:
                if idx + 1 >= len(sub_args):
                    unk.append(tok)
                    reasons.append(
                        f"Missing value for 'repo upload' option {tok!r}.")
                else:
                    st.set_value(UPLOAD_LONG_VALUE_FLAGS[tok],
                                 sub_args[idx + 1])
                    idx += 1
            elif tok == "--ignore-hooks":
                st.bypass_hooks = True
                st.ignore_hooks = True
            elif tok in UPLOAD_BOOL_FLAG_ATTRS:
                attr, flag_val = UPLOAD_BOOL_FLAG_ATTRS[tok]
                setattr(st, attr, flag_val)
            elif tok not in UPLOAD_BOOL_NOOP_FLAGS:
                unk.append(tok)
                reasons.append(f"Unrecognized 'repo upload' option {tok!r}.")
            idx += 1
        else:
            chars, step = tok[1:], 1
            for pos, ch in enumerate(chars):
                if ch in UPLOAD_SHORT_VALUES:
                    val, step = consume_short_opt_value(chars, pos, sub_args,
                                                        idx)
                    if val is None:
                        unk.append(tok)
                        reasons.append(
                            f"Missing value for 'repo upload' option '-{ch}'.")
                    else:
                        st.set_value(UPLOAD_SHORT_VALUES[ch], val)
                    break
                if ch in UPLOAD_SHORT_BOOL_ATTRS:
                    setattr(st, UPLOAD_SHORT_BOOL_ATTRS[ch], True)
                elif ch not in ("v", "q"):
                    unk.append(tok)
                    reasons.append(
                        f"Unrecognized 'repo upload' short flag '-{ch}' in "
                        f"{tok!r}.")
                    break
            idx += step
    return (st, tuple(projects), tuple(unk), tuple(reasons))


def parse_repo_argv(
    args: Sequence[str],
    command_cwd: str | PurePath = ".",
) -> ParsedRepoInvocation:
    """Parses `repo(1)` argv after `argv0`, stripping global launcher flags."""
    cwd_norm = resolve_pure_path(command_cwd)
    tokens = [str(a) for a in args]
    glob = _consume_repo_globals(tokens)
    if glob.early_exit or glob.next_index >= len(tokens):
        bad = bool(glob.unknown_tokens)
        return ParsedRepoInvocation(subcommand="",
                                    command_cwd=cwd_norm,
                                    is_help_or_query=not bad,
                                    mutates_head_or_refs=bad,
                                    submanifest_path=glob.submanifest_path,
                                    global_flags=glob.global_flags,
                                    unknown_tokens=glob.unknown_tokens,
                                    unknown_reasons=glob.unknown_reasons,
                                    has_unknown_flag_or_alias=bad)
    subcmd = tokens[glob.next_index]
    sub_args = tokens[glob.next_index + 1:]
    if subcmd not in BUILTIN_REPO_SUBCOMMANDS:
        return ParsedRepoInvocation(
            subcommand=subcmd,
            command_cwd=cwd_norm,
            is_help_or_query=False,
            mutates_head_or_refs=True,
            submanifest_path=glob.submanifest_path,
            positional_args=tuple(sub_args),
            global_flags=glob.global_flags,
            unknown_tokens=(*glob.unknown_tokens, subcmd),
            unknown_reasons=(
                *glob.unknown_reasons,
                f"Unrecognized repo subcommand or alias {subcmd!r}.",
            ),
            has_unknown_flag_or_alias=True)
    if subcmd == "upload":
        st, projects, sub_unk, sub_reasons = _parse_upload_subargs(sub_args)
        return st.to_invocation(command_cwd=cwd_norm,
                                submanifest_path=glob.submanifest_path,
                                projects=projects,
                                global_flags=glob.global_flags,
                                unknown_tokens=(*glob.unknown_tokens, *sub_unk),
                                unknown_reasons=(*glob.unknown_reasons,
                                                 *sub_reasons))
    sub_help = (subcmd in ("help", "version") or
                is_standalone_help_args(sub_args))
    bad = bool(glob.unknown_tokens)
    is_ro = subcmd in READ_ONLY_REPO_SUBCOMMANDS or sub_help
    return ParsedRepoInvocation(subcommand=subcmd,
                                command_cwd=cwd_norm,
                                is_help_or_query=sub_help and not bad,
                                mutates_head_or_refs=(not is_ro) or bad,
                                submanifest_path=glob.submanifest_path,
                                positional_args=tuple(
                                    collect_positional_only(sub_args)),
                                global_flags=glob.global_flags,
                                unknown_tokens=glob.unknown_tokens,
                                unknown_reasons=glob.unknown_reasons,
                                has_unknown_flag_or_alias=bad)
