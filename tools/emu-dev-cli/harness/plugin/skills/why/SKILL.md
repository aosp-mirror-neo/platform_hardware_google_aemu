---
name: why
description: Investigates historical motivation, design rationale, regressions, postmortems, and data-backed thresholds across Google3 and Android evidence sources in parallel. Use for /why, why-does-X-work-this-way, or history sweeps. Don't use for current runtime mechanics.
disable-model-invocation: true
---

# Why (Multi-Source Historical & Design Rationale Investigation)

Investigate the motivation, constraints, incidents, and tradeoffs behind
existing code. `/how` explains current runtime mechanics; `/why` reconstructs
the forces that produced that shape, strictly separating documented facts from
inference.

## 0. Bootstrap & Upstream Templates

1.  Resolve `<PSTACK_PLUGIN_DIR>` and `<PSTACK_UPSTREAM_SKILLS_DIR>` via
    dual-root resolution (active CitC `<citc-workspace>/<user>/<workspace>/...`
    first, else `${PLUGIN_ROOT}` for standalone Android/GoB
    checkouts).
2.  Read `third_party/pstack/runtime.md`, the
    [upstream why skill](../../third_party/pstack/references/upstream-why-skill.md),
    and
    [epistemics.md](references/epistemics.md).
3.  Load upstream subagent prompt templates from
    `skills/why/references/`:
    -   [investigator-prompt.md](references/investigator-prompt.md)
    -   [synthesizer-prompt.md](references/synthesizer-prompt.md)
4.  Replace upstream SaaS MCP source playbooks (Linear, Notion, Slack, Datadog,
    Sentry, Databricks) with Google3 and Android playbooks in
    [source-playbook.md](references/source-playbook.md).

## 1. Establish the Code Anchor Inline

Before fanning out investigators, collect seed context for the target files,
line ranges, and symbols:

-   **Google3 CitC**: run `jj file annotate <path>` or
    `g4 filelog -l -m 20 <path>` to identify origin and modifying CLs, extract
    `BUG=` / `FIXED=` IDs, and inspect key CL descriptions and review threads
    via `/google/bin/releases/gemini-agents-critique/critique readonly view
    --cl=<cl>` and `critique readonly list-comments --cl=<cl>`. Resolve
    pre-submit CL numbers to final submitted CL numbers via `g4 describe <cl>`.
-   **Android / GoB (`studio-main`, `emu-main-next`, `qball`,
    `extended-reality`)**: run `git -C <subrepo> blame -L <start>,<end> <file>`,
    `git -C <subrepo> log --follow --oneline -n 20 -- <file>`, and
    `git -C <subrepo> log -S '<symbol>' -- <file>` (plus indexed GoB `cs`
    superproject filters in [source-playbook.md](references/source-playbook.md);
    never raw `git` inside `<citc-workspace>/` or `/google/cog/`). Fetch Gerrit
    review context via `gerrit info` and `gerrit comments list`.

## 2. Spawn Parallel Category Investigators (`aemu-pstack-fast`)

Map the 7 evidence categories to Google-internal and Android tools in
[source-playbook.md](references/source-playbook.md):

1.  Source control & code review (`Piper / Critique` or `Git / Gerrit`)
2.  Issue tracker (`Buganizer`)
3.  Long-form design docs (`Moma`, `g3doc`, `Google Docs`, `YAQS`)
4.  Real-time chat & mail (`Google Chat`, `Gmail` via `context-service`)
5.  Infrastructure observability & flags (`Monarch`, `Dashkeeper`, `Sherlog`,
    `Analog`, `Mendel`)
6.  Error, crash & test tracking (`Coroner`, `Borg Error Explorer`, `AnTS` /
    `Sponge`, `Listnr`)
7.  Product analytics warehouse (`Plx`, `F1 Query`, `Roboslicer`)

-   Spawn one read-only `aemu-pstack-fast` subagent (`Workspace: "inherit"`) per
    applicable category in a single parallel batch using
    [investigator-prompt.md](references/investigator-prompt.md)
    plus its matching section from
    [source-playbook.md](references/source-playbook.md).
-   Whenever target code looks defensive (null/bounds checks, retries, timeouts,
    rate limits, kill-switch flags, OOM/cancellation guards), include the
    Cross-Cutting IRM Postmortem section from
    [source-playbook.md](references/source-playbook.md).
-   Skip a category only when provably irrelevant (e.g., runtime crash telemetry
    for a static Markdown template) or when a tool/permission is genuinely
    unavailable; record the exact skip reason for `Sources Consulted`.

## 3. Synthesize & Spot-Check Citations (`aemu-pstack-pro`)

1.  Spawn one read-only `aemu-pstack-pro` synthesizer (`Workspace: "inherit"`) with
    [synthesizer-prompt.md](references/synthesizer-prompt.md),
    [epistemics.md](references/epistemics.md),
    the code anchor, and all investigator reports.
2.  Require the synthesizer to verify every `Direct` and `Supported` citation
    (`cl/<N>`, `ag/<N>`, `b/<N>`, `go/<link>`, doc ID) with authoritative
    read-only tools before returning, never citing code mechanics as proof of
    author intent.
3.  Present the tiered output (`The Question`, `The Code in Question`,
    `What We Found`, `What We Can Reasonably Infer`, `Competing Hypotheses`,
    `What We Don't Know`, `Sources Consulted`, `Confidence Summary`, plus
    `Preserve / Change / Avoid / Risk` when the user plans to modify the code)
    with epistemic hedging intact.
