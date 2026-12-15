# State-Scan Delivery, Search & Contract Reference (`/state-scan`)

Detailed multi-repo census commands, 3-tier validator invocation, tractability
and reachability rubrics, and internal diagram delivery rules for `/state-scan`.

## 1. 3-Tier `check-state-scan` & Solver Resolution

Keep 100% of intermediate inventories, `.tla`/`.lean`/`.smt2` formal witnesses,
and report drafts inside
`<appDataDir>/brain/<conversation-id>/scratch/state_scan/`. Never write scratch
files inside CitC or audited Git repositories.

1.  **Tier 1 (`emu-dev-cli formal`)**: When installed, run `emu-dev-cli formal
    check-state-scan --repo-root=<target_repo> <scratch>/state_scan/report.md`
    and `emu-dev-cli formal` solver commands for Stage 1 witnesses.
2.  **Tier 2 (Active CitC workspace)**: Resolve `<citc-root>` strictly from
    `<google_user_information>` (never scan `<citc-workspace>/*`) and
    run:

    ```bash
    PLUGIN_DATA="${HOME}/.gemini/jetski/plugin_data/pstack" \
      <citc-root>/<monorepo>/gpstack/skills/state-scan/scripts/check-state-scan \
      --require-slopchart=false \
      --repo-root=<target_repo> \
      <scratch>/state_scan/report.md
    ```

    For Stage 1 formal witnesses, follow Tier-2 single-build solver setup in
    [formal-engines-and-mapping.md](../../statechart/references/formal-engines-and-mapping.md).
3.  **Tier 3 (Depot HEAD standalone fallback)**: In standalone `~/studio-main`
    or `~/emu-main-next`, pure-Go `check-state-scan` runs standalone via depot
    `go1.26` without Node or Pele when `--verify-pele` is omitted and
    `--require-slopchart=false` is passed:

    ```bash
    PLUGIN_DATA="${HOME}/.gemini/jetski/plugin_data/pstack" \
      check-state-scan \
      --require-slopchart=false \
      --repo-root=<target_repo> \
      <scratch>/state_scan/report.md
    ```

    When running full TLC/Lean/Z3 witnesses in Tier 3, also export
    `GOOGLE3_ROOT=${PLUGIN_ROOT}` alongside Tier-1/2
    `TLC_BIN` (executable shim), `Z3_BIN`, and `LEAN_BIN`+`LEAN_PATH`.

## 2. Multi-Repo Census Discovery

Use the canonical search commands in
[runtime.md](../../../third_party/pstack/runtime.md#stack-execution-details)
(`cs --tool_tag=JETSKI` on CitC, indexed GoB superproject `cs` +
`git -C <subrepo> grep` on `studio-main` and `emu-main-next`, and `git -C` /
`repo grep` on Platform) to build `<scratch>/state_scan/raw_inventory.json`
before hand-reading files.

## 3. Domain State-Carrier Taxonomy

Scan for three state classes across every subsystem:

1.  **Explicit state machines**: Enums, persisted status/phase columns,
    transition tables, and `when`/`switch` dispatchers.
2.  **Implicit composite state machines**: Coupled booleans + enums, nullable
    timestamps, sequence numbers, retry counters, and monotonic epochs.
3.  **Multi-step cross-boundary lifecycles**:
    -   **Android Studio (`tools/adt/idea`, `tools/base`)**: check the canonical
        Studio / IntelliJ invariants in
        [runtime.md](../../../third_party/pstack/runtime.md#stack-execution-details) plus
        `DumbService` smart/dumb transitions and `StateFlow.combine`
        silent-stream deadlocks.
    -   **Emulator (`emu-main-next`: `aemu`, `goldfish`)**: QEMU BQL locks, gRPC
        reactor lifecycles, workflow `STATE-*.yaml` leases, and packet parser
        cursor state.
    -   **Google3 / Platform**: Split read-check/write-commit transactions,
        external RPC teardown paired with storage writes, AIDL/Binder/BLE
        reconnect loops, and background reconciliation sweepers.

For each candidate defect in `census_<subsystem>.md`, record all seven fields:
`file_path`, `line_range`, `state_carrier`, `trigger_event`,
`local_failure_mode`, `direct_callers`, and `downstream_callee_or_store`.

## 4. Tractability Gate, Reachability Audit & Severity Rubric

-   **Mandatory 3-constraint tractability gate (Stage 2)**: Before recommending
    any table, lock, or wire merge, inspect and cite: (1) lock granularity and
    write rates, (2) binary wire/storage layout compatibility, and (3) schema
    blast radius. If a physical merge violates any constraint, reject it
    explicitly and specify a shared pure transition kernel with thin adapters.
-   **4-boundary reachability audit (Stage 3)**: Trace (1) all upstream callers,
    (2) in-function guards, (3) downstream callees/stores (atomic conditional
    writes, unique indexes, shared locks), and (4) concurrency reachability.
    Delete every guarded or unreachable candidate from findings and counts; note
    subtle guards briefly inside the bottom `<details>` block with zero severity
    count.
-   **Severity calibration**:
    -   `P0 Critical`: Reachable split-brain execution, custody/auth breach,
        silent corruption of authoritative state, or failed teardown recorded as
        cleanly closed while the resource stays live.
    -   `P1 High`: Reachable wedged lifecycle, unbounded retry spin starving a
        queue, background poller overwriting terminal/lockout state, or
        boolean/enum contradiction stranding recovery.
    -   `P2 Medium`: Bounded skew, off-by-one boundary drop with manual
        recovery, or bounded reporting delay without corruption or wedge.

## 5. Report Contract & Internal Diagram Delivery

Follow the section order and prose hygiene in
gpstack report-contract.md:

1.  **Required sections**:
    -   Title `# <Sentence-case title>` and an executive summary (`< 200` words)
        leading with global defect totals (`N total: X P0, Y P1, Z P2`) and an
        `IMPORTANT` Markdown callout block.
    -   `## Severity profile across subsystems` with one `radar-beta` Mermaid
        block plotting `P0`, `P1`, and `P2` curves.
    -   `## Architectural simplifications` with 2-5 subsections, each pairing
        prose with one `Before` / `After` `stateDiagram-v2` block.
    -   `## Confirmed findings by subsystem` matching `radar-beta` axis order,
        using
        `ID | Severity | Component | Failure mode and impact | Structural fix`
        tables.
    -   One bottom collapsible `<details>` block with summary
        `State machine census and verified guards`.
2.  **Prose hygiene**: Zero inline backticks outside the `Component` column;
    every `Component` entry must be comma-separated backticked relative paths
    resolving to real regular files under `--repo-root`; sentence case headings;
    zero literal em-dashes (`U+2014`).
3.  **Internal diagram & report delivery**:
    -   Keep `full_state_machine.mmd` out of the `report.md` body.
    -   Route standalone diagrams, shareable reports, and editable vectors per
        the canonical table in
        [formal-engines-and-mapping.md](../../statechart/references/formal-engines-and-mapping.md#5-internal-diagram-routing-canonical).
    -   Attach a bidirectional
        `Formal Symbol | Production file:line | Conformance Test` table whenever
        Stage 1 formal witnesses are converted into follow-up regression tests.
