---
name: pstack-swarm
description: Fans out parallel Jetski workers for coverage sweeps, verification gauntlets, races, and partitioned exploration, then drains and aggregates one evidence-backed report. Use for /pstack-swarm or parallel pstack fan-outs. Don't use for single-agent tasks.
disable-model-invocation: true
---

# Pstack Swarm (`/pstack-swarm`)

Fan out `N` parallel workers across partitioned slices, verification gauntlets,
or competing race arms, drain all results, and return one consolidated
evidence-backed report. Exposed as `/pstack-swarm` (`skills/pstack_swarm/`) so
it coexists cleanly with Jetski's built-in `/swarm` command while servicing all
swarm fan-outs from `poteto-mode`, `autopilot-full`, and `autopilot-stack`.

## 0. Bootstrap & Upstream Mapping

1.  Resolve `<PSTACK_PLUGIN_DIR>` and `<PSTACK_UPSTREAM_SKILLS_DIR>` via
    dual-root resolution (active CitC `<citc-workspace>/<user>/<workspace>/...`
    first, else `${PLUGIN_ROOT}` for standalone Android/GoB
    checkouts).
2.  Read `third_party/pstack/runtime.md`, the
    [upstream swarm skill](../../third_party/pstack/references/upstream-swarm-skill.md),
    and local [worker-dispatch.md](references/worker-dispatch.md).
3.  Replace Cursor
    `Task(environment: "cloud", cloud_base_branch, third_party/pstack/runtime.md)` with
    Jetski subagent and swarm primitives defined in
    [worker-dispatch.md](references/worker-dispatch.md).

## 1. Four-Phase Execution Contract

Track the four phases explicitly (`Frame`, `Fan out`, `Aggregate`, `Report`):

### Phase A: Frame

1.  State the exact done predicate and the consolidated artifact or table the
    run must return.
2.  Select the topology:
    -   **Partition**: disjoint file/package/angle slices for full coverage.
    -   **Race**: `N` workers tackling the same brief independently; declare the
        selection rule (`first pass`, `rank all`, or `best-of`) **before**
        spawning.
    -   **Gauntlet / Verification**: independent read/test lanes auditing a
        single candidate revision (`jj` Change/Commit ID or `git` SHA).
3.  Select worker mechanism, model tier (`aemu-pstack-fast` vs `aemu-pstack-pro`), and
    workspace isolation (`inherit`, `share`, or `branch`) per
    [worker-dispatch.md](references/worker-dispatch.md).
4.  Pin exact revision identifiers (`jj log -r @ --no-graph` commit/change IDs
    in Google3; `git rev-parse HEAD` in Android) and measurement sample
    protocols inside every brief.

### Phase B: Fan Out

1.  Launch all `N` workers in a single parallel tool-call batch:
    -   **One-shot map-reduce fan-out (default)**: call `invoke_subagent` with
        `aemu-pstack-fast` (for coverage sweeps, test lanes, Code Search partitions)
        or `aemu-pstack-pro` (for deep diff/invariant audits and code races).
    -   **Peer-coordinated multi-turn swarm**: use `swarm` (`action: "add"`,
        `read_board`, `post_message`, `swarm_wait`) when workers hand off
        artifacts to peer verifiers or the user asked for a live Swarm board.
2.  Direct all scratch files, logs, and intermediate JSON/Markdown outputs
    strictly to
    `<appDataDir>/brain/<conversation-id>/scratch/pstack-swarm/<lane>/`. Never
    write temporary files into CitC.
3.  Require every worker brief to stand alone and return `PASS`, `ISSUES`
    (listing **all** provable defects, not just the first), or `BLOCKED` with
    command exit codes and citations.

### Phase C: Aggregate

1.  Wait reactively for worker completion notifications (never poll in a busy
    loop).
2.  Audit receipts: reject any worker report that omits the pinned revision ID,
    skips the required verification command, or hand-waves without exit-code
    evidence. Respawn a non-compliant or dropped worker **once** with
    consolidated scope; record a second miss as an explicit `GAP` (never count a
    `GAP` as `PASS`).
3.  If `share` or `branch` workspaces were spawned on a `swarm` board, integrate
    or land accepted changes before calling `swarm{action: "kill"}` on helper
    workers.

### Phase D: Report

Return one concise in-chat synthesis containing:

-   Summary table (`Lane`, `Slice / Arm`, `Model`, `Verdict`, `Key Receipt`).
-   Proven `ISSUES` one-liners with exact `file:line` or test target evidence.
-   Explicit `GAP` / dropout disclosures and (for races) the pre-declared
    selection rule and winner rationale. Do not paste raw worker transcripts.
