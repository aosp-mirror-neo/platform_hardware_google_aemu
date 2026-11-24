# Shipping (Verified Contiguous Stack Submission)

Replaces upstream `shipping.md`. Run this playbook **ONLY** when the user
explicitly instructs you in the current turn to submit, land, or merge a CL or
stack. Green presubmit or merge-ready status from [babysit.md](babysit.md) never
authorizes automatic submission.

## Workflow

1.  **Independent per-CL subagent verification**:
    -   Spawn one fresh `aemu-pstack-pro` subagent per pending CL
        (`Workspace: "inherit"` for read/test checks, or `Workspace: "share"`
        when isolated builds are required). An agent that authored the CL cannot
        issue its shipping verdict.
    -   Each verifier inspects the exact current diff, runs affected
        unit/integration tests and applicable surface checks
        (`blaze-for-agents test` on Google3;
        `<ws>/tools/base/bazel/bazel test --nocache_test_results` or `atest` on
        Android), checks description hygiene (`0` `TAG=`/`CONV=` trailers,
        verified `BUG=`/`TESTED=`), and returns `PASS`, `PASS+NOTES`, or `FAIL`
        with exit-code receipts.
2.  **Identify the contiguous verified run from the root**:
    -   Walk upward from the lowest unsubmitted CL in the `jj` stack or Gerrit
        Relation Chain and stop at the first CL without `PASS` or `PASS+NOTES`.
    -   Only the contiguous verified prefix below that boundary is eligible to
        land. Any verified CL sitting above an unverified parent waits until its
        parent is verified or it is explicitly rebased onto trunk and
        re-verified there.
3.  **Unchanged-diff & approval gate before every submit**:
    -   **Google3 Critique**:
        -   Confirm the Critique latest snapshot matches the exact revision
            audited by the verifier (`critique readonly view --cl=<cl>` and
            `critique readonly diff --cl=<cl>`). Any post-verdict rebase or code
            edit invalidates the verdict unless non-noise parity is re-verified.
        -   Confirm `g4 presubmit -a submit -c <cl>` and
            `critique readonly findings --cl=<cl> --all-lines` show `PASSED`
            with `0` actionable findings, `0` unresolved blocking threads, and
            required human `LGTM` + `Approval` (self-submit without external
            LGTM is valid only for exempt personal paths such as
            `_agents/**`).
    -   **Android Gerrit**:
        -   Compare `git patch-id` at the verified SHA against the current
            patchset head.
        -   Confirm `/google/bin/releases/gemini-agents-gerrit/gerrit info
            --change=<id> --host=<host>` and
            `gerrit labels list --change=<id> --host=<host>` show
            `Code-Review+2`, `Presubmit-Verified+1`, required owner/Dr. No
            votes, and zero unresolved blocking comments.
4.  **Land contiguously bottom-up, one CL at a time**:

    -   **Google3 (`jj`)**:

        ```bash
        jj submit <bottom-rev>
        g4 describe <cl>
        ```

        Verify Piper reports the submitted CL number
        (`Change X is submitted; see Y`), then proceed to the next verified
        child in the run. When the entire personal or stack run finishes, sync
        cleanly (`jj sync -n` when requested).
    -   **Android (`gerrit`)**:

        ```bash
        /google/bin/releases/gemini-agents-gerrit/gerrit submit --change=<id> --host=<host>
        /google/bin/releases/gemini-agents-gerrit/gerrit info --change=<id> --host=<host>
        ```

        Submit strictly parent-to-child in Relation Chain order and confirm
        `MERGED` status before advancing to the next CL.
5.  **Stop immediately on drift or failure**:

    -   Do not modify branches, descriptions, or rebase targets mid-submit. If
        any submit check blocks or conflicts, stop at once and report the exact
        blocker.

## Reply Contract

Report the verified run and its ceiling, each CL's verifier verdict, exact
submitted shortlinks (`cl/<N>` or `ag/<N>`), confirmation output, and what any
remaining upper CLs need next.
