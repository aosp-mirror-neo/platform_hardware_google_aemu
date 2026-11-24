---
name: statechart
description: >-
  Routes stateful bugs, protocol models, codec invariants, and arithmetic bounds
  across TLA+/TLC, Lean 4, Z3 SMT-LIB2, and bounded conformance sweeps in
  ephemeral scratch, emitting bidirectional mappings and internal diagrams. Use
  when diagnosing stateful concurrency bugs, proving codec or protocol
  invariants, or running /statechart. Don't use for multi-package state censuses
  (use /state-scan) or stateless syntax edits.
disable-model-invocation: true
---

# Statechart (4-Engine Ephemeral Formal Verification Router)

Audit stateful concurrency, protocol, and codec bugs using four complementary
formal engines in ephemeral scratch, then lock counterexamples into native unit
and conformance tests.

## 0. Bootstrap & Upstream References

1.  Resolve `<PSTACK_PLUGIN_DIR>` and `<PSTACK_UPSTREAM_SKILLS_DIR>` via
    dual-root resolution (active CitC `<citc-workspace>/<user>/<workspace>/...`
    first, else `${PLUGIN_ROOT}`).
2.  Read [runtime.md](../../third_party/pstack/runtime.md),
    [upstream statechart](../../third_party/pstack/references/upstream-statechart-skill.md),
    and
    [formal-engines-and-mapping.md](references/formal-engines-and-mapping.md).

## 1. Four-Engine Routing Table

Problem shape                              | Engine      | Scratch runner
:----------------------------------------- | :---------- | :-------------
Async/concurrency, locks, leases, EDT/UI   | TLA+ / TLC  | `statechart check` or `emu-dev-cli formal check-tla`
Pure codecs, wire framing, inductive rules | Lean 4      | `statechart lean` or `emu-dev-cli formal verify-lean`
Retry/backoff math, bitmask/range bounds   | Z3 SMT-LIB2 | `statechart smt` or `emu-dev-cli formal verify-smt`
Prod code vs reference state machine       | Conformance | `blaze-for-agents test` or Studio `bazel test`

## 2. Ephemeral Scratch & Solver Resolution Contract

1.  **Zero Committed Formal Specs by Default**: Keep 100% of `.tla`, `.cfg`,
    `.lean`, `.smt2`, and generated charts inside
    `<appDataDir>/brain/<conversation-id>/scratch/formal/<slug>/`. Commit only
    production code and derived native unit/conformance tests.
2.  **Deterministic 3-Tier Solver Resolution**: Follow Section 1 of
    [formal-engines-and-mapping.md](references/formal-engines-and-mapping.md):
    (1) `emu-dev-cli formal` local toolchain cache +
    `${PLUGIN_DATA}/bin/tlc-shim`; (2) active CitC workspace single-invocation
    `blaze-for-agents build`; or (3) `${PLUGIN_ROOT}`
    standalone Go + `GOOGLE3_ROOT`.

## 3. Non-Vacuous Proof Loop & Mandatory Deliverables

1.  **Differential Buggy-to-Fixed Proof**: Model the flaw under the intended
    invariant first (`Buggy.cfg` `--expect-violation`, Z3 `--expect=sat`, or
    failing Lean `#guard`), prove the repair (`Fixed.cfg` + `Never<State>`
    reachability witness, Z3 `--expect=unsat` with `sat` preconditions, or
    zero-escape Lean theorem with unconditional witness). Never promote buggy
    existing code or weak tests blindly into specs.
2.  **Bidirectional Correspondence Table**: Include a verified
    `Formal Symbol | Production file:line | Conformance Test` table linking
    every modeled state, action, and invariant to live code and tests.
3.  **Derived Native Regression Tests**: Encode every counterexample and
    boundary sweep as native unit tests (`unittest`, `Vitest`, JUnit with
    `TestTimeSource` + `@TestOnly`, or `GTest`) verified red-then-green with
    `--nocache_test_results` on Bazel.
4.  **Internal Diagram Routing**: Render charts via the canonical
    Google-internal diagram routing table in
    [formal-engines-and-mapping.md](references/formal-engines-and-mapping.md).
