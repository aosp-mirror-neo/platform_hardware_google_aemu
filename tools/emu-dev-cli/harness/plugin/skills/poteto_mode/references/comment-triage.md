# Review & Analyzer Comment Triage Rubric

Use this reference from [babysit.md](../playbooks/babysit.md) when triaging
**Tricorder**, **Critique AI reviewers** (`cl_review_agent`,
`groupagent-review`, `autoreview`), **Gerrit analyzers** (AyeAye, Android Lint,
ErrorProne), and **human reviewer** threads.

## Hard Non-Mutation Rule

Unlike upstream `bugbot-triage.md`, neither `fix` nor `dismiss` may post
comments, publish drafts, resolve threads, or pre-stage comment `.json` files on
Critique, Gerrit, or Buganizer. Every reply is drafted as plain text in chat for
`corakwue` to review and send manually:

-   Use `Done.` when a straightforward request or valid finding was addressed in
    code.
-   For dismissals, tradeoffs, or answers, draft one short, warm plain-text
    sentence (no Markdown bold, no `[text](url)` links, bare `cl/<N>`, `ag/<N>`,
    `b/<N>`, `go/<link>` shortlinks, and first names rather than LDAPs).

## Decision Rubric

Bucket    | When it applies                                                                                                               | Required action
--------- | ----------------------------------------------------------------------------------------------------------------------------- | ---------------
`fix`     | Real correctness, null/cancellation, concurrency, leak, security/privacy, test coverage, or blocking lint/readability defect. | Fix with test proof in the owning commit, re-verify locally, upload silently, and draft `Done.` in chat.
`dismiss` | Low-risk analyzer or AI nitpick disproved by live code, types, snapshot history, or verified upstack usage.                   | Leave code unchanged (never churn code to quiet a bot) and draft a 1-sentence factual disproof in chat.
`ask`     | Security, privacy, auth, data/PII, migration, product behavior change, ambiguous human preference, or test-contract question. | Present the thread quote, verified code facts, and options in chat; wait for the user's call.

When in doubt, choose `ask`. Never relax, delete, or dilute unit test assertions
or expected terminal states to clear a finding.

## High-Signal Google3 & Android Triage Patterns

### 1. Actionable Static Analysis & Readability Blockers (`fix`)

-   **Confidence**: strong
-   **Fix immediately when**: Tricorder, `alint`, or `skill-readability` flags
    `CheckMarkdownFormat`, `LINE_OVER_80`, `SNIPPET_EM_DASH`, `CommonTypos`,
    `IfThisThenThat`, `build_cleaner`, `GoUnused`, `ProductiveCoverage`,
    `Mutants`, or any Studio / IntelliJ invariant violation from
    [runtime.md](../../../third_party/pstack/runtime.md#stack-execution-details).
-   **Do not dismiss**: Presubmit gates block submission on these findings and
    deterministic local tools verify the fix in seconds.

### 2. Stacked CL or Cross-Repo Topic Usage Invisible to Single-CL Bots (`dismiss`)

-   **Confidence**: recurring
-   **Dismiss when**: An AI reviewer or unused-symbol hint claims a new helper,
    binding, or proto field is unused, and `jj log` / upper-stack diffs or a
    sibling Gerrit CL under `--topic=<topic>` demonstrably consumes it, or flags
    a protected IntelliJ component-system `@Suppress("unused")` entrypoint per
    [runtime.md](../../../third_party/pstack/runtime.md#stack-execution-details).
-   **Do not dismiss when**: `GoUnused`, Java/Kotlin dead-code compilation
    errors, or `dead-class-name` fail the current CL's own Blaze/Bazel build
    (each commit in a stack must compile and pass tests on its own).
-   **Drafted chat reply shape**:
    `Used in the child CL cl/<N> for the <feature> wiring.`

### 3. Stale Critique Snapshot or Pre-Fix Analyzer Finding (`dismiss` after check)

-   **Confidence**: recurring
-   **Dismiss when**: A finding or AI review comment cites a snapshot older than
    the current tip (for example when `critique readonly findings` ran before
    the latest snapshot finished processing) and reading the current file +
    running tests confirms the guard already landed.
-   **Do not dismiss when**: Coverage for the cited failure mode is still
    missing on the tip.

### 4. Deliberately Narrow Error or Fallback Condition (`dismiss`)

-   **Confidence**: candidate
-   **Dismiss when**: An AI reviewer suggests widening a narrow `ENOENT` /
    binary-missing fallback (`os.path.exists` check before PATH fallback) or
    specific status-code handler into a blanket catch-all that would swallow
    `CancellationException` or mask real execution errors.
-   **Do not dismiss when**: Another error code in the exact same failure class
    (`EACCES` on an unexecutable binary path) is unhandled or partial state
    leaks.

### 5. Contract or Golden Staleness Claims (`verify` before classifying)

-   **Confidence**: strong
-   **Action**: Run the cited validator (`validate_skill`, `sync_check.py`, or
    the unit test target with `--nocache_test_results`) on the current working
    tree before classifying. A red run routes to `fix` (using input-source
    SHA-256 fingerprinting rather than byte-for-byte toolchain goldens); a green
    run supplies exact command proof for `dismiss`.

## Mandatory `ask` Escalations

Always escalate to the user instead of dismissing:

-   Privacy, PII/SPII, Faroe, DMA, Bermuda, Datapol annotations, or Android
    permission/Intent exposure (`android-intent-security`,
    `android-permissions-security`).
-   Public API surface changes, proto wire-compatibility questions, Spanner
    schema migrations, or Mendel rollout traffic safety.
-   Human reviewer design pushback where two valid architectures trade off
    complexity vs scope.
