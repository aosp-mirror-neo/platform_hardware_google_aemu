---
name: no-comments
description: Audits diffs via a Comment Sicko pass on aemu-pstack-pro, deletes redundant narration comments, fixes root causes behind workaround apologies, and proposes structural encodings for constraints. Use for /no-comments or pre-review comment hygiene. Don't use for prose editing.
disable-model-invocation: true
---

# No Comments (Comment Sicko Wrapper on `aemu-pstack-pro`)

Audit code comments and lint/type suppressions in the active diff, eliminate
narration noise, fix in-scope root causes behind apology comments, and offer
structural encodings for prose warnings. Because Copybara excludes
`pstack/agents/comment-sicko.md` from `third_party/cursor_plugins`, this wrapper
dispatches Comment Sicko onto `aemu-pstack-pro` using
[comment-sicko-brief.md](references/comment-sicko-brief.md).

## 0. Bootstrap & Scope

1.  Resolve `<PSTACK_PLUGIN_DIR>` and `<PSTACK_UPSTREAM_SKILLS_DIR>` via
    dual-root resolution (active CitC `<citc-workspace>/<user>/<workspace>/...`
    first, else `${PLUGIN_ROOT}`).
2.  Read `third_party/pstack/runtime.md`, the
    [upstream no-comments skill](../../third_party/pstack/references/upstream-no-comments-skill.md),
    and [comment-sicko-brief.md](references/comment-sicko-brief.md).
3.  Resolve the target scope:
    -   Use caller-specified files or revisions when given.
    -   Otherwise inspect the current working diff (`jj diff` in Google3 CitC;
        `git diff HEAD` and `git diff @{upstream}...HEAD` in local Android Git
        checkouts).

## 1. Workflow

1.  **Dispatch Comment Sicko (`aemu-pstack-pro`, read-only)**:
    -   Spawn a fresh `aemu-pstack-pro` subagent (`Workspace: "inherit"`) with the
        target file paths, diff summary, and
        [comment-sicko-brief.md](references/comment-sicko-brief.md).
    -   Comment Sicko is strictly a read-only auditor; reject any subagent
        report that modifies files directly or widens scope outside touched
        files.
2.  **Audit the report & protect legitimate keeps**:
    -   Inspect every `MUST KILL`, `RESHAPE`, `ENCODE`, and `KEEP` entry against
        live code.
    -   Protect valid domain-invariant comments (Android Studio Section 13),
        single-entry-point lock acquisition/release invariants, required license
        headers, and active `IfThisThenThat` sync blocks defined in
        [comment-sicko-brief.md](references/comment-sicko-brief.md).
    -   Before deleting or keeping an ambiguous `IMPORTANT` or `do not remove`
        comment, run `/how` (`${PLUGIN_ROOT}/skills/how/SKILL.md`) or
        `/why` (`${PLUGIN_ROOT}/skills/why/SKILL.md`) on its symbol to
        establish ground truth.
3.  **Shape nontrivial root-cause fixes**:
    -   Delete accepted `MUST KILL` narration/banner comments directly.
    -   For accepted `RESHAPE` findings (workaround apologies or correctness
        suppressions on our own in-scope code), fix trivial cases directly; if a
        fix crosses module or function boundaries, run the
        [architect skill](../../skills/architect/SKILL.md)
        once to pick the cleanest shape before editing.
4.  **Implement smallest in-scope root-cause fixes**:
    -   Apply `principle-fix-root-causes` and
        `principle-redesign-from-first-principles`
        (`third_party/pstack/principles/principle-fix-root-causes.md`)
        inside the current scope fence, deleting both the workaround and its
        apology comment. Report out-of-scope root causes explicitly without
        widening the diff.
5.  **Offer structural encodings for `ENCODE` constraints**:
    -   When a comment states a real cross-file or ordering constraint
        (`keep in sync with X`, `must be positive`), propose the cheapest
        deterministic check (type invariant, exhaustive `when`/`switch`, `ifttt`
        sync guard, or behavioral unit test). Wait for user approval in
        interactive sessions before adding new cross-file guards, then encode
        and delete the redundant prose warning.
6.  **Format, test & report**:
    -   Format touched files (`ktfmt` + `alint` check on Android; language
        formatters on Google3) and re-run unit tests (`blaze-for-agents test` or
        `<ws>/tools/base/bazel/bazel test --nocache_test_results`).
    -   Report deleted comment count, preserved domain-invariant keeps (with
        1-line reasons), root-cause reshapes, and any proposed or applied
        structural encodings.
