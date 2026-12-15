---
name: state-scan
description: >-
  Maps explicit and implicit state machines across multi-package codebases,
  verifies caller and callee reachability, designs tractable lifecycle
  simplifications, and produces a deterministically validated audit report. Use
  when auditing state machines, transition hazards, or lifecycle complexity
  across multiple packages, or when running /state-scan. Don't use for
  single-package stateful bug fixes (use /statechart), pending diff reviews
  (use /interrogate), or architecture onboarding (use /how).
disable-model-invocation: true
---

# State Scan (Multi-Package State-Machine Census & Audit Router)

Inventory explicit and implicit state machines across a multi-package codebase,
eliminate guarded false positives by tracing live callers and stores, design
tractable simplifications, and deliver a deterministically validated report.

## 0. Bootstrap & Upstream References

1.  Resolve `<PSTACK_PLUGIN_DIR>` via dual-root resolution (active CitC
    `<citc-workspace>/<user>/<workspace>/...` first, else
    `${PLUGIN_ROOT}`).
2.  Read [runtime.md](../../third_party/pstack/runtime.md),
    gpstack state-scan,
    and [delivery-and-contract.md](references/delivery-and-contract.md).

## 1. Scope & Neighboring Skills

Task shape                                        | Skill to use
:------------------------------------------------ | :-----------
Multi-package state census & simplification audit | `/state-scan` (this wrapper)
Single-package stateful fix or TLA+/Lean/Z3 proof | [statechart](../statechart/SKILL.md)
Adversarial review of a pending CL or diff        | [interrogate](../../skills/interrogate/SKILL.md)
Architecture walkthrough without defect audit     | [how](../how/SKILL.md)

## 2. Four-Stage Pipeline

Stage all inventories, formal models, and report drafts strictly under one
shared scratch directory
`<appDataDir>/brain/<conversation-id>/scratch/state_scan/`. Leave audited
repository files untouched unless the user explicitly asks to edit code.

Stage                 | Owner                     | Required artifact & gate
:-------------------- | :------------------------ | :-----------------------
1. Census & witness   | `aemu-pstack-fast` mappers     | Partition 3-8 MECE subsystems, write `raw_inventory.json`, `census_<subsys>.md`, and >=1 non-vacuous formal witness in `models/`
2. Simplifications    | `aemu-pstack-pro`              | Design 2-5 cross-cutting simplifications in `simplifications.md` passing the lock/wire/schema tractability gate
3. Reachability audit | Fresh `aemu-pstack-pro` critic | Verify 4 boundaries (callers, in-fn guards, callees/stores, concurrency); delete decoys and calibrate `P0`/`P1`/`P2`
4. Report & verify    | `aemu-pstack-pro`              | Draft `report.md` + `full_state_machine.mmd`, pass `check-state-scan`, and deliver via internal diagram routing

## 3. Verification & Delivery Gates

1.  **3-Tier Pure-Go Validation**: Run `check-state-scan
    --require-slopchart=false --repo-root=<target_repo>
    <scratch>/state_scan/report.md` (omitting `--verify-pele`) via
    `emu-dev-cli formal check-state-scan`, active CitC `gpstack`, or depot HEAD
    (`PLUGIN_DATA="${HOME}/.gemini/jetski/plugin_data/pstack"`) until exit code
    `0` per [delivery-and-contract.md](references/delivery-and-contract.md).
2.  **Bidirectional Grounding & Internal Delivery**: Every `Component` path must
    resolve to a regular file under `--repo-root`. Route diagrams per the
    canonical internal diagram table in
    [formal-engines-and-mapping.md](../statechart/references/formal-engines-and-mapping.md)
    and the `/state-scan` contract in
    [delivery-and-contract.md](references/delivery-and-contract.md).
