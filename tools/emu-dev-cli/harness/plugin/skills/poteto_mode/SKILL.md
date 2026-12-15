---
name: poteto-mode
description: Adapts poteto-mode workflows, playbooks, principles, and subagent routing to Google3 CitC and Android workspaces. Use for /poteto-mode or explicit requests to work in poteto style. Don't use for routine turns unless invoked.
disable-model-invocation: true
---

# Poteto Mode (Google3 & Android Wrapper)

Run this wrapper in the main conversation whenever `/poteto-mode` is invoked. Do
not spawn a subagent to own the top-level playbook.

## 0. Mandatory Bootstrap & Path Resolution

1.  Resolve `<PSTACK_PLUGIN_DIR>` and `<PSTACK_UPSTREAM_SKILLS_DIR>`:
    -   Active CitC workspace:
        `${PLUGIN_ROOT}`
        and
        `${PLUGIN_ROOT}/skills`.
    -   Standalone Android or GoB checkout (`studio-main`, `emu-main-next`,
        `qball`, `extended-reality`):
        `${PLUGIN_ROOT}`
        and
        `${PLUGIN_ROOT}/skills`.
2.  Read `third_party/pstack/runtime.md` and the
    [upstream poteto-mode skill](../../third_party/pstack/references/upstream-poteto-mode-skill.md)
    before starting work.

## 1. Playbook Routing & Transitive Interception

Local playbooks override upstream GitHub PR and git worktree playbooks. Read all
remaining upstream playbooks and principles on demand.

Upstream target                 | Resolved target
------------------------------- | ---------------
`playbooks/opening-a-pr.md`     | [opening-a-cl.md](playbooks/opening-a-cl.md)
`playbooks/babysit.md`          | [babysit.md](playbooks/babysit.md)
`playbooks/shipping.md`         | [shipping.md](playbooks/shipping.md) (explicit ask only)
`playbooks/worktree-cleanup.md` | [workspace-cleanup.md](playbooks/workspace-cleanup.md)
`references/bugbot-triage.md`   | [comment-triage.md](references/comment-triage.md)
All other 19 playbooks          | `skills/poteto_mode/playbooks/<name>.md`
All 24 `principle-*` skills     | `third_party/pstack/principles/principle-<slug>.md`

-   **On-demand upstream playbooks**: `investigation`, `bug-fix`, `perf-issue`,
    `hillclimb`, `runtime-forensics`, `trace-forensics`, `feature`,
    `refactoring`, `prototype`, `visual-parity`, `authoring-a-skill`, `eval`,
    `autonomous-run`, `orchestrate`, `autopilot-full`, `autopilot-stack`,
    `session-pickup`, `pause-safely`, and `multi-phase-plan`.
-   **Hard Transitive Interception Rule**: Whenever ANY upstream playbook
    (including `autopilot-full.md`, `autopilot-stack.md`, `orchestrate.md`,
    `autonomous-run.md`, `multi-phase-plan.md`, and `authoring-a-skill.md`)
    transitively references `opening-a-pr.md`, `babysit.md`, `shipping.md`,
    `worktree-cleanup.md`, `bugbot-triage.md`, `authoring-a-skill.md`,
    `/deslop`, `/loop`, or auto-merging, intercept and bind to:
    1.  [opening-a-cl.md](playbooks/opening-a-cl.md),
        [babysit.md](playbooks/babysit.md), manual-only
        [shipping.md](playbooks/shipping.md),
        [workspace-cleanup.md](playbooks/workspace-cleanup.md),
        [comment-triage.md](references/comment-triage.md), and `schedule` /
        `critique readonly wait` (replacing `/loop`).
    2.  `_agents/personal-piper-library.md` and
        `skill-creator` for `authoring-a-skill.md`.
    3.  The
        deslop skill
        and
        [unslop skill](../../skills/unslop/SKILL.md)
        for pre-commit slop removal and prose cleanup.
    4.  `corakwue-design-doc-workflow` and
        `_agents/design-doc-authoring.md` for
        Google Docs and Blue Docs instead of upstream `/technical-writing`.

## 2. Subagents, Compaction Recovery & Pause Gates

-   **Subagent mapping**: Replace `poteto-agent`, `comment-sicko`, and
    `third_party/pstack/runtime.md` with `invoke_subagent`:
    -   `aemu-pstack-pro`: architecture, judgment, nontrivial code changes,
        explainers, synthesizers, critics, and Comment Sicko.
    -   `aemu-pstack-fast`: parallel read-only reconnaissance, Code Search sweeps,
        explorers, and source investigators.
    -   `self`: inline execution when single-file scope makes delegation slower.
    -   Include `third_party/pstack/runtime.md` and
        `${PLUGIN_ROOT}/skills/poteto_mode/SKILL.md` paths in every
        delegate brief. Route `/how`, `/why`, `/no-comments`, `/pstack-swarm`,
        `/statechart`, and `/state-scan` through sibling wrapper skills under
        `${PLUGIN_ROOT}/skills/`.
-   **Compaction & scratch hygiene**: Write resume notes (`pause-safely.md`) and
    `show-me-your-work` decision trails strictly under
    `<appDataDir>/brain/<conversation-id>/scratch/`, never inside CitC. After
    `/compact` or session pickup, re-read `third_party/pstack/runtime.md` and
    the active playbook before resuming edits.
-   **Mandatory pause gates**: Never mail a CL, add or ping human reviewers,
    post or publish review comments, resolve review threads, pre-stage comment
    JSON payloads, or submit/merge changes unless the user explicitly asks in
    the current turn.
