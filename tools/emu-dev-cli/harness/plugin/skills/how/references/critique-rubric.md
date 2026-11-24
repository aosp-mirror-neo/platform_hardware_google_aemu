# Explanation Critique Rubric (`/how`)

Every finding from [critic-prompt.md](critic-prompt.md) is assigned one of four
dispositions so the parent orchestrator reconciles the final walkthrough
deterministically without diluting accuracy or padding prose.

## Disposition Definitions

Disposition | Criteria                                                                                                                                                                                                                              | Parent action
----------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------
`Act on`    | Factual error, inverted caller/callee edge, hallucinated or deleted symbol/path, stale `g3doc` claim contradicted by live code, violated `BUILD` visibility/layering rule, or omitted invariant that would cause a bug if acted upon. | Mandatory fix in the explanation before presenting to the user (re-read source if needed to confirm).
`Consider`  | Technically accurate section that buries the lead, narrates line-by-line syntax instead of the mental model, uses vague "delegates to" phrasing instead of concrete symbols, or includes a confusing diagram.                         | Apply when it tightens clarity without lengthening the output; skip if purely stylistic.
`Noted`     | Valid adjacent nuance, platform caveating, or secondary code path outside the main question's critical path.                                                                                                                          | Fold at most one crisp sentence into `Gotchas`, or omit if tangential.
`Dismissed` | Pedantic nitpick, speculative edge case disproved by code/types, or request to exhaustively list every helper method.                                                                                                                 | Drop silently; never bloat an architectural walkthrough to satisfy pedantry.

## Audit Checklist

1.  **Control-Flow & Data-Shape Fidelity (`Act on` when wrong)**:
    -   Does the trigger actually enter at the named method/handler?
    -   Are synchronous calls vs asynchronous hops (coroutines, `Flow`,
        `ListenableFuture`, Stubby/gRPC, Binder IPC, broadcast intents, work
        queues) accurately distinguished?
    -   Does the named state owner actually mutate/persist the state, or is it a
        pass-through?
2.  **Build, DI & Boundary Ownership (`Act on` when wrong)**:
    -   On placement questions ("which package owns X?"), would placing code in
        the recommended package violate `BUILD` `visibility`, `package_group`
        rules, circular dependency constraints, or Dagger/Hilt scope boundaries?
    -   Are feature flags (Mendel `.gcl`, `StudioFlags.java`, Android `aconfig`)
        accurately separated between build-time flavors and runtime flags?
    -   On Android Studio (`tools/adt/idea`, `tools/base`), flag violations of
        the canonical Studio / IntelliJ invariants in
        [runtime.md](../../../third_party/pstack/runtime.md#stack-execution-details) as `Act on`.
3.  **Live Code Over Stale Documentation (`Act on` when wrong)**:
    -   Did the draft repeat an outdated `g3doc`, README, or comment regarding
        removed flags, deprecated receivers, or renamed targets? Verify every
        cited `BUILD` target and class path exists on disk.
4.  **Senior-Engineer Signal Density (`Consider` when noisy)**:
    -   Does `Overview` state what the subsystem is and why it exists in 1 to 2
        paragraphs?
    -   Does `How It Works` name concrete types and methods
        (`FooService.refresh()`) without dumping multi-page code blocks or
        reading like line-by-line source commentary?
    -   Does any Mermaid diagram use supported syntax with quoted
        special-character node labels (`id["Label (Detail)"]`) and genuinely
        clarify multi-component flow?
