# Formal Engines, Solver Tiers & Mapping Reference (`/statechart`)

Authoritative execution reference for the 4-engine `/statechart` router across
Google3 CitC, Android Studio (`studio-main`: `tools/adt/idea`, `tools/base`,
`tools/vendor/google`), and Emulator (`emu-main-next`: `goldfish`, `aemu`).

## 1. Deterministic 3-Tier Solver Resolution Contract

Keep 100% of `.tla`, `.cfg`, `.lean`, `.smt2`, and generated chart artifacts
inside `<appDataDir>/brain/<conversation-id>/scratch/formal/<slug>/`. Never run
`mise install`, and never scan `<citc-workspace>/*`.

### Tier 1: `emu-dev-cli formal` & Local Toolchain Cache (Preferred)

When `emu-dev-cli formal` is installed (caching toolchains in
`~/.cache/emu-dev-cli/toolchains/`), invoke it directly (`check-tla`,
`verify-lean`, `verify-smt`, `verify-anchors`).

When invoking Google3 `gpstack`'s `statechart` binary against the Tier-1 cache,
note that `gpstack` `statechart/tlc.go` executes `TLC_BIN` as an executable
binary rather than a raw `.jar`. Stage a 3-line executable shim at
`${PLUGIN_DATA}/bin/tlc-shim` (with
`PLUGIN_DATA="${HOME}/.gemini/jetski/plugin_data/pstack"`):

```bash
#!/usr/bin/env bash
set -euo pipefail
exec java -XX:+UseParallelGC -XX:TieredStopAtLevel=1 \
  -cp "${HOME}/.cache/emu-dev-cli/toolchains/tlaplus/tla2tools-1.7.4.jar" tlc2.TLC "$@"
```

Export `TLC_BIN="${PLUGIN_DATA}/bin/tlc-shim"`, plus `LEAN_BIN` and `LEAN_PATH`
pointing at `~/.cache/emu-dev-cli/toolchains/lean4/lean-4.35.0-linux/`
(`bin/lean` and `lib/lean`). Never pass `-XX:+UseZGC` (compiled out of JetBrains
Runtime).

### Tier 2: Active CitC Workspace Single-Build Solvers

Resolve `<citc-root>` strictly from the active `<google_user_information>` CitC
workspace or a single named CitC client verified via `stat` / `g4 citc -l`
(never glob `<citc-workspace>/*`). Build all solver targets in a single
`blaze-for-agents build` invocation under `skybuild-dbip`:

```bash
(cd <citc-root>/google3 && \
  /google/bin/releases/arca9-local-blaze-cli/blaze-for-agents build \
    //third_party/lean4/lean4/v4_33_0/src/shell:lean \
    //third_party/lean4/lean4/v4_33_0/src:toolchain_data \
    //third_party/cadical:cadical \
    //third_party/java/tlaplus:tlc \
    //third_party/z3:z3)
```

Export solver environment variables pointing at `<g3>=<citc-root>/google3`:

```bash
export TLC_BIN="<g3>/blaze-bin/third_party/java/tlaplus/tlc"
export Z3_BIN="<g3>/blaze-bin/third_party/z3/z3"
export LEAN_BIN="<g3>/blaze-bin/third_party/lean4/lean4/v4_33_0/src/shell/lean"
export LEAN_PATH="<g3>/blaze-bin/third_party/lean4/lean4/v4_33_0/src/lib/lean"
export PATH="<g3>/blaze-bin/third_party/cadical:$PATH"
```

Run `<g3>/prototypes/projects/gpstack/skills/statechart/scripts/statechart`
against models staged in `<scratch>/formal/<slug>/`.

### Tier 3: Depot HEAD Standalone Fallback (`${PLUGIN_ROOT}`)

When working in standalone `~/studio-main` or `~/emu-main-next` without a local
CitC build:

-   Set `PLUGIN_DATA="${HOME}/.gemini/jetski/plugin_data/pstack"`.
-   **Standalone Go tools** (zero solver binaries required): pure-Go
    `check-state-scan` (`--require-slopchart=false`, omitting `--verify-pele`),
    `statechart lean --lint-only`, and `statechart inspect` build and execute
    standalone via depot `go1.26`.
-   **Full solvers via depot `statechart`**: pair Tier-1/2 `TLC_BIN`, `Z3_BIN`,
    and `LEAN_BIN`+`LEAN_PATH` with
    `GOOGLE3_ROOT=${PLUGIN_ROOT}` so `gpstack` `tlc.go`
    `pele.FindPeleJS` resolves cleanly when `cwd` is `~/studio-main` or
    `~/emu-main-next`.

## 2. Four-Engine Soundness & Anti-Vacuity Checklists

See
gpstack formal_engines.md
for full CLI flag documentation. Enforce these gates on every proof:

1.  **TLA+ / TLC (`statechart check`)**:
    -   Use one parameterized `.tla` declaring `CONSTANT Guard` (`Guard = FALSE`
        in `Buggy.cfg`, `Guard = TRUE` in `Fixed.cfg`) so `Init`/`Next` never
        drift.
    -   Put `INVARIANT TypeOK` first; include complete `UNCHANGED <<...>>` on
        every action; keep deadlock checking enabled by adding explicit terminal
        stutters (`Done == state \in Terminal /\ UNCHANGED vars`).
    -   Verify three configs: `Buggy.cfg` (`--expect-violation <Rule>` exits 0),
        `Fixed.cfg` (`exit 0`, distinct states > 1), and a reachability witness
        `Reach.cfg` (`--expect-violation Never<TargetState>`).
    -   Apply `SYMMETRY` (`Permutations(Workers)` with unquoted model values)
        only to safety `INVARIANT` configs, never temporal `PROPERTY` checks.
2.  **Lean 4 (`statechart lean`)**:
    -   Begin every self-contained scratch `.lean` file with
        `set_option autoImplicit false`.
    -   Reject all 13 unsound escapes (`sorry`, `sorryAx`, `admit`, `axiom`,
        `partial def`/`abbrev`/`instance`, `unsafe`, `native_decide`,
        `decide +native`, `implemented_by`, `extern`, `debug.skipKernelTC`,
        `ofReduceBool`, `ofReduceNat`).
    -   Pair every conditional theorem with a separate unconditional witness
        (`Exists` theorem, non-trivial `example`, or `#guard`).
3.  **Z3 SMT-LIB2 (`statechart smt`)**:
    -   Always invoke via `statechart smt` (never bare `z3`) to guard against
        exit-0 `(error ...)` traps and vacuous `unsat`.
    -   Place preconditions first and a single final `(assert (not <Safety>))`
        before `(check-sat)`. Put `(get-model)` only in `--expect=sat` witness
        files; omit `(get-model)` from `--expect=unsat` safety proofs.
4.  **Bounded-Exhaustive Conformance Sweeps**:
    -   Write an independent pure `spec_oracle` in the test file (never calling
        production helpers inside the oracle).
    -   Enumerate all `|Ops|^K` operation sequences up to depth `K`, attach a
        deterministic `replay(ops)` trace formatter on mismatch, and assert
        `sequencesChecked > 0`.

## 3. Multi-Repo State-Machine & Proof Mapping

Target codebase                                | Stateful hazard                                | Primary engine   | Verification command
:--------------------------------------------- | :--------------------------------------------- | :--------------- | :-------------------
Studio (`tools/adt/idea`, `tools/base`)        | `@UiThread` / `Dispatchers.EDT` vs `UI`        | TLA+ / TLC       | `<ws>/tools/base/bazel/bazel test --nocache_test_results`
Studio (`tools/adt/idea`, `tools/base`)        | `DumbService`, `Disposer`, `StateFlow.combine` | TLA+ / TLC       | Bazel JUnit (`TestTimeSource` + `@TestOnly`)
Studio (`tools/vendor/google`, codecs)         | Pure Kotlin/Java/C++/TS wire codecs            | Lean 4 / Z3      | Bazel JUnit, Vitest, or GTest conformance sweep
Emulator (`emu-main-next`: `aemu`, `goldfish`) | QEMU BQL, gRPC reactors, `STATE-*.yaml` leases | TLA+ / TLC       | Bazel `unittest` / `GTest` (`--nocache_test_results`)
Cargo Rust (e.g. `aemu` resource monitor)      | Tokio tasks, signals, child-process state      | TLA+ / TLC       | `emu-dev-cli formal verify-red-green` wrapping `cargo test` (auto-detected `RunnerKind.CARGO`)
Google3 (`<monorepo>/...`)                        | Distributed leases, retries, quotas            | TLA+ / Z3 / Lean | `blaze-for-agents test`

-   **Android Studio specific invariants**:
    -   Model `@UiThread`/`@WorkerThread` lock discipline (`Dispatchers.EDT` vs
        `Dispatchers.UI`, no blocking locks held on EDT), `DumbService`
        smart/dumb mode re-entry, `Disposer.register(dialog.disposable)`
        teardown ordering, `e.throwIfCancellation()` in coroutine `catch`
        blocks, and `StateFlow.combine` silent-stream deadlocks in TLA+.
    -   Use `kotlin.time.TestTimeSource` and
        `org.jetbrains.annotations.TestOnly` hooks for deterministic bounded
        conformance sweeps under
        `<ws>/tools/base/bazel/bazel test --nocache_test_results`.

## 4. Bidirectional Correspondence Table (Mandatory)

Include this mapping in every `/statechart` report and PR/CL verification note
so formal symbols stay auditable against live code and committed tests:

Formal Symbol                     | Production `file:line`  | Conformance Test
:-------------------------------- | :---------------------- | :---------------
`<StateVar / Action / Invariant>` | `path/to/Impl.kt:42-68` | `ImplConformanceTest.test<Case>`

## 5. Internal Diagram Routing (Canonical)

Do not depend on 3rd-party Pele CDN scripts or GCS mirrors. Route diagrams to
Google-internal tools by destination:

Destination                   | Tool / Syntax                                              | Notes
:---------------------------- | :--------------------------------------------------------- | :----
Jetski chat / brain artifacts | Native `mermaid` (`stateDiagram-v2`) fence                 | Quote labels with special characters
Standalone `.svg` / `.png`    | `/google/bin/releases/boxflow-core-cli/boxflow_core.par`   | Offline zero-JS `<svg>` (`--theme=auto`)
TLC `.dot` & `g3doc/` graphs  | `/google/bin/releases/graphviz-server-team/tools/graphviz` | Pass `--run_locally --format=svg --input=<dot> --output=<svg>`; use `dot` fence in `g3doc/`
Shareable interactive report  | `/google/bin/releases/artifacts-cli/artifacts`             | Internal go/artifacts hosting
Editable vector diagrams      | `/drawio` or `/google-drawings-creator`                    | Use `go/draw-io` or `gslides` bound connectors
