# Jetski Worker Dispatch & Isolation Reference (`/pstack-swarm`)

Maps upstream Cursor `Task` parameters (`subagent_type`, `environment: "cloud"`,
`cloud_base_branch`, `third_party/pstack/runtime.md`) to native Jetski
orchestration primitives across Google3 CitC and Android workspaces.

## 1. Choosing the Dispatch Primitive

Pattern                                | Jetski primitive                                                      | When to choose
-------------------------------------- | --------------------------------------------------------------------- | --------------
One-shot parallel map-reduce (default) | `invoke_subagent` (`aemu-pstack-fast` or `aemu-pstack-pro`)                     | Independent coverage slices, verification gauntlets, explorer partitions, or race arms that report once back to the parent.
Multi-turn peer coordination           | `swarm` (`action: "add"`, `post_message`, `read_board`, `swarm_wait`) | Author-to-verifier peer handoffs, shared board coordination, or when the user explicitly requests `/swarm` visibility.
Large staged pipelines (`> 10` items)  | `run_workflow` (`run-workflow` skill)                                 | Deterministic Python fan-out/filter/stage pipelines over dozens of targets or files.

## 2. Subagent & Model Selection

Replace `third_party/pstack/runtime.md` slugs (`grok-4.7-xhigh-fast`,
`claude-opus-5-5-xhigh`) with the plugin's bundled subagents:

-   **`aemu-pstack-fast` (`model: flash`)**: default for read-only coverage matrices,
    build/test execution lanes, log/transcript sweeps, `cs --tool_tag=JETSKI`
    partitions, and metric collection.
-   **`aemu-pstack-pro` (`model: pro`)**: use for adversarial correctness/security
    audits, subtle concurrency/statechart verification, competing code/design
    race arms, and root-cause reproduction lanes.
-   **Model races**: when racing models on identical briefs under native
    `swarm`, inspect `swarm{action: "models"}` and pin distinct model names
    explicitly per arm only when requested by the user; otherwise race distinct
    architectural hypotheses on `aemu-pstack-pro`.

## 3. Workspace Isolation Contract (`inherit` vs `share` vs `branch`)

Two concurrent writers must never mutate the same file or VCS working copy
simultaneously (`principle-separate-before-serializing-shared-state`).

Mode      | Allowed workload                                                                                                                                 | Mandatory VCS & cleanup rules
--------- | ------------------------------------------------------------------------------------------------------------------------------------------------ | -----------------------------
`inherit` | All read-only explorers, auditors, test runners on fixed snapshots, OR non-overlapping file authors with zero concurrent VCS/build contention.   | Workers must NOT run mutating VCS commands (`jj rebase`, `jj split`, `git reset`, `git commit`) while siblings share the working tree.
`share`   | Concurrent Google3 CitC writers, isolated `blaze-for-agents` build/test lanes that generate conflicting outputs, or `autopilot-*` per-CL owners. | In `jj`, a new share starts on `@-`: brief the worker to run `jj new <target-change-id>` before editing. Land or merge accepted diffs **before** `swarm{action: "kill"}` (killing deletes the share workspace).
`branch`  | Competing implementation race arms in Git-backed checkouts or isolated prototype branches.                                                       | Port or merge the winning arm's patch into the parent workspace and verify tests green before killing losing/winning branch workers.

## 4. CitC & Scratch Output Hygiene

-   **Zero CitC scratch writes**: CitC (`<citc-workspace>/...`) is
    world-readable and retains deleted files permanently in `.snapshot/`.
    Workers must NEVER write temporary reports, benchmark CSV/TSV logs, or repro
    scripts into the repository tree.
-   **Canonical scratch path**: Give each worker a dedicated directory under
    `<appDataDir>/brain/<conversation-id>/scratch/pstack-swarm/<lane-name>/`
    using absolute paths.
-   **Google3 search discipline**: Every Google3 worker brief must mandate
    `cs --tool_tag=JETSKI` (never recursive `grep`, `rg`, or `find` over CitC)
    and `/google/bin/releases/arca9-local-blaze-cli/blaze-for-agents` (never
    bare `blaze` or `python3` on Google3 targets).
-   **Studio (`studio-main`) & Emulator (`emu-main-next`) worker discipline**:
    -   **Search & Studio checklist**: Brief workers with the canonical indexed
        GoB Code Search filters and Studio / IntelliJ invariants in
        [runtime.md](../../../third_party/pstack/runtime.md#stack-execution-details).
    -   **Swarm Bazel lane batching**: Never fan out parallel
        `<ws>/tools/base/bazel/bazel test` lanes against the same Bazel output
        base (Bazel serializes on its server lock). Batch related targets into
        one `--nocache_test_results` lane, or isolate lanes via separate
        `--output_base` / `branch` workspaces.

## 5. Self-Contained Worker Brief Checklist

Because subagents and `swarm` workers start cold without the parent's
conversation history, every worker brief must include:

1.  **Goal & User Intent**: 1 to 2 sentences restating the problem being solved.
2.  **Owned Slice / Arm & Fence**: exact files, targets, or hypothesis owned,
    plus what is strictly out of bounds.
3.  **Pinned Revision**: exact `jj` Change ID + Commit ID (or `git` commit SHA)
    so the parent can reject stale-tree receipts.
4.  **Verification Command / Sample Method**: exact `blaze-for-agents test`,
    `<ws>/tools/base/bazel/bazel test --nocache_test_results`, or benchmark
    sample count/order to execute.
5.  **Scratch Path & Return Schema**: exact
    `<appDataDir>/brain/<conversation-id>/scratch/...` path (if writing bulk
    output) and required verdict header (`PASS`, `ISSUES`, or `BLOCKED`) with
    exit codes and `file:line` citations.
