---
name: how
description: Explains subsystem architecture, runtime execution flow, ownership boundaries, and code placement using parallel explorers, an explainer, and a critic pass. Use for /how, how-does-X-work questions, or pre-change walkthroughs. Don't use for historical design motivation.
disable-model-invocation: true
---

# How (Architecture Walkthrough & Critic Verification)

Explore the codebase to answer "how does X work?" and ownership/placement
questions at the level of a senior engineer onboarding onto a subsystem.

## 0. Bootstrap & Upstream References

1.  Resolve `<PSTACK_PLUGIN_DIR>` and `<PSTACK_UPSTREAM_SKILLS_DIR>` via
    dual-root resolution (active CitC `<citc-workspace>/<user>/<workspace>/...`
    first, else `${PLUGIN_ROOT}` for standalone Android/GoB
    checkouts).
2.  Read `third_party/pstack/runtime.md` and the
    [upstream how skill](../../third_party/pstack/references/upstream-how-skill.md).
3.  Load upstream prompt templates from
    `skills/how/references/`:
    -   [explorer-prompt.md](references/explorer-prompt.md)
    -   [explainer-prompt.md](references/explainer-prompt.md)
4.  Load local critic templates from
    [critic-prompt.md](references/critic-prompt.md) and
    [critique-rubric.md](references/critique-rubric.md).

## 1. Search & Subagent Rules

Every subagent spawned by `/how` runs via `invoke_subagent` with
`Workspace: "inherit"` in strict read-only posture (zero file edits or VCS
mutations). Inject the active workspace search rules into every explorer,
explainer, and critic brief:

Stack                                               | Required search & file discovery tools
--------------------------------------------------- | --------------------------------------
Google3 CitC                                        | `cs --tool_tag=JETSKI --corpus=local --local --experimental -- '<query>'` and `read_file` (never recursive `grep`/`find`).
Studio (`studio-main`) & Emulator (`emu-main-next`) | Indexed GoB `cs` superproject filters (omit `--corpus=`/`--local`), `git -C <subrepo> grep`, and `read_file`; see [critic-prompt.md](references/critic-prompt.md).
Platform (`qball`, `extended-reality`)              | `git -C <subrepo> grep`, `repo grep`, and `read_file` (or `gerrit` `files`/`cat`/`diff` outside Git).

## 2. Execution Pipeline

1.  **Assess complexity**:
    -   **Simple** (single module, utility, or narrow function trace): skip Step
        2 explorers and spawn one `aemu-pstack-pro` explainer using
        [explainer-prompt.md](references/explainer-prompt.md),
        then run Step 4.
    -   **Complex** (multi-file subsystem, IPC/RPC flow, DI graph, or
        placement/layering call): run Steps 2 through 5.
2.  **Explore in parallel (`aemu-pstack-fast`)**:
    -   Decompose the question into 2 to 4 orthogonal angles (e.g., entrypoints
        & state model, execution/IPC pipeline, DI/configuration wiring, error &
        lifecycle boundaries).
    -   Spawn all `aemu-pstack-fast` explorers in a single parallel batch, each
        populated from
        [explorer-prompt.md](references/explorer-prompt.md)
        (`skills/how/references/explorer-prompt.md`).
3.  **Synthesize draft explanation (`aemu-pstack-pro`)**:
    -   Once explorers return, spawn one `aemu-pstack-pro` explainer populated from
        [explainer-prompt.md](references/explainer-prompt.md)
        (`skills/how/references/explainer-prompt.md`) with
        all explorer reports. Require it to reconcile contradictions directly
        against live code.
4.  **Run adversarial critic pass (`aemu-pstack-pro`)**:
    -   Spawn a fresh `aemu-pstack-pro` critic subagent using
        [critic-prompt.md](references/critic-prompt.md) and
        [critique-rubric.md](references/critique-rubric.md) to verify every
        load-bearing claim, symbol, call edge, and layering boundary against
        live source files.
5.  **Reconcile & present**:
    -   Apply every `Act on` correction and worthwhile `Consider` tightening
        (`Noted` gets at most one caveat sentence; `Dismissed` is dropped).
    -   Present the final architectural explanation (`Overview`, `Key Concepts`,
        `How It Works`, `Where Things Live`, `Gotchas`) with verified `file://`
        links to workspace files and zero unverified claims.
