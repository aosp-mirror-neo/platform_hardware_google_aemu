# `pstack` Jetski Runtime & Anti-Corruption Boundary

Read this file before executing any `pstack` wrapper skill, playbook, or
upstream file under `third_party/cursor_plugins/pstack/`. Every translation and
guardrail in this document overrides conflicting Cursor, Claude Code, GitHub
(`gh`), or worktree instructions in upstream `pstack` files.

## 1. Dual-Root Path Resolution

Never hardcode a specific CitC workspace name. Resolve `<PSTACK_PLUGIN_DIR>`,
`<PSTACK_UPSTREAM_SKILLS_DIR>`, and `<PSTACK_TEAM_KIT_SKILLS_DIR>` from the
active session environment:

1.  **Active CitC workspace** (present in `<google_user_information>`):
    -   `<PSTACK_PLUGIN_DIR>`:
        `${PLUGIN_ROOT}`
    -   `<PSTACK_UPSTREAM_SKILLS_DIR>`:
        `${PLUGIN_ROOT}/skills`
    -   `<PSTACK_TEAM_KIT_SKILLS_DIR>`:
        `cursor-team-kit-skills`
2.  **Standalone Android / Git-on-Borg fallback** (`studio-main`,
    `emu-main-next`, `qball`, `extended-reality`, or when
    `third_party/cursor_plugins` is unmaterialized):
    -   `<PSTACK_PLUGIN_DIR>`:
        `${PLUGIN_ROOT}`
    -   `<PSTACK_UPSTREAM_SKILLS_DIR>`:
        `${PLUGIN_ROOT}/skills`
    -   `<PSTACK_TEAM_KIT_SKILLS_DIR>`:
        `cursor-team-kit-skills`

## 2. Multi-Stack Environment Matrix

Surface      | Google3 CitC             | Studio (`studio-main`) & Emulator (`emu-main-next`) | Platform (`qball`, `extended-reality`)
:----------- | :----------------------- | :-------------------------------------------------- | :-------------------------------------
VCS          | `jj` (`vcs`), `g4`       | Native `git`, `repo` (no `commit.py`)               | `git`, `repo` (`commit.py` if needed)
Review       | `critique readonly ...`  | `gerrit` / `gerrilla` (`ag/`)                       | `gerrit` / `gerrilla` (`ag/`)
Build & Test | `blaze-for-agents`       | `<ws>/tools/base/bazel/bazel test`                  | `atest` / hermetic build
Deps & Lint  | `build_cleaner`, `glaze` | `ktfmt` / `yapf` / `clang-format`, `alint`          | `alint`, `ktfmt`
Upload       | `jj upload` (draft only) | `repo upload` / `git push goog`                     | `repo upload` / `git push goog`
Code Search  | `cs --tool_tag=JETSKI`   | `cs` `git:...` superproject, `git -C` grep          | `git -C` grep, `repo grep`
Bugs & Docs  | Buganizer, Moma, g3doc   | Buganizer, Moma, gdocs                              | Buganizer, Moma, gdocs
Chat         | Google Chat (read-only)  | Google Chat (read-only)                             | Google Chat (read-only)
Telemetry    | Monarch, Sherlog, Analog | Monarch, Sherlog, Perfetto                          | Monarch, Sherlog, Perfetto
Analytics    | Plx, F1 Query            | Plx, F1 Query                                       | Plx, F1 Query

### Stack Execution Details

-   **Google3 CitC**:
    -   Manage revisions with `jj` (`vcs` skill) and inspect Piper CL metadata
        with `g4 describe <CL>` or
        `critique readonly view|findings|list-comments|wait`.
    -   Build and test strictly via
        `/google/bin/releases/arca9-local-blaze-cli/blaze-for-agents`, update
        dependencies with `build_cleaner` or `glaze`, and search source strictly
        with `cs --tool_tag=JETSKI` (never recursive `grep`, `rg`, or `find`
        over CitC).
-   **Studio (`studio-main`: `tools/adt/idea`, `tools/base`,
    `tools/vendor/google`)**:

    -   Follow the strict `studio-main` order: format Kotlin in place with
        `<ws>/prebuilts/tools/common/ktfmt/ktfmt` -> batch related test targets
        into one
        `<ws>/tools/base/bazel/bazel test --nocache_test_results <targets>`
        invocation (never run parallel Bazel commands on the same output base)
        -> native `git commit` / `git commit --amend` (`[Feature] Summary`
        `< 72` chars, `Flag:` forbidden, never `commit.py`) ->
        `(cd <repo-root> && /google/bin/releases/alint/alint)` ->
        `repo upload --yes --topic=<topic> <project>`.
    -   **Canonical Studio / IntelliJ Invariants**: enforce `@UiThread`
        anti-mutex discipline (`Dispatchers.EDT` vs `Dispatchers.UI`, never hold
        blocking locks on EDT), `e.throwIfCancellation()` as the first statement
        in coroutine `catch` blocks, `Disposer.register(dialog.disposable)`
        teardown wiring,
        `@Suppress("unused") // used by IntelliJ component system` (valid
        framework reflection entrypoint; never delete as slop),
        `# managed by go/iml_to_build` (`.iml` + `BUILD` sync), and
        `StudioFlags.java` runtime feature gates.
    -   **Canonical Indexed GoB Code Search** (omit `--corpus=` and `--local`,
        since `--corpus=google3` returns `0` hits on `git:` filters; group paths
        with `f:(a|b)`):

        ```bash
        cs --tool_tag=JETSKI -- 'git:googleplex-android/platform/superproject/base@studio-main f:(tools/adt/idea|tools/base|tools/vendor/google) <query>'
        ```

        Pair with sub-repo `git -C <subrepo> grep` / `blame` / `log -S`.
-   **Emulator (`emu-main-next`: `goldfish`, `aemu`)**:

    -   Use native `git commit` (Semantic Commits `<= 50` chars, never
        `commit.py`), `yapf --style=google` / `clang-format`, batched Bazel
        tests with `--nocache_test_results`, and canonical GoB Code Search
        (omitting `--corpus=` and `--local`):

        ```bash
        cs --tool_tag=JETSKI -- 'git:googleplex-android/platform/superproject/emu-main-next@emu-main-next f:(hardware/google/aemu|external/qemu) <query>'
        ```

        Pair with sub-repo `git -C <subrepo> grep` / `blame` / `log -S`.
-   **Platform (`qball`, `extended-reality`)**:

    -   Run `atest` or repo hermetic checks, search with `git -C <subrepo> grep`
        and `repo grep`, use `commit.py` only when platform preupload hooks
        require `Flag:`, and obey go/xr-banned-word strictly.

## 3. Harness & Copybara-Exclusion Matrix

Upstream Reference              | Jetski Mapping
:------------------------------ | :---------------------------------------------
`poteto-agent`, `comment-sicko` | `invoke_subagent` (`aemu-pstack-pro`)
`third_party/pstack/runtime.md`             | `aemu-pstack-pro`, `aemu-pstack-fast`, `self`
`../<name>/SKILL.md` (adapted)  | Local wrapper in `skills/<snake_name>/`
`../<name>/SKILL.md` (upstream) | `skills/<name>/`
`deslop`, `control-*`           | `<PSTACK_TEAM_KIT_SKILLS_DIR>/<name>/`
`create-skill`                  | `skill-creator` skill
`check-plan.mjs`                | Manual plan skeleton check
`watch-pr`, `/loop`             | `critique readonly wait` or `schedule`
`worktree-audit.sh`             | `g4 clients -u $USER`, `jj workspace list`
`../../docs/*` (excluded)       | [README.md](../../README.md) & upstream `README.md`
`agent-transcripts/*.jsonl`     | Jetski `transcript.jsonl` in `brain/`
`/tmp/arena-*`, `git worktree`  | `brain/<id>/scratch/` or `share`/`branch`
`.cursor/skills/*`, `~/.cursor` | `_agents/skills/<snake>` or `.agents/`
`/swarm`                        | `/pstack-swarm`
`setup-pstack`, `make-bot-ui`   | Dropped (with `ketchup-video`)
`/technical-writing` (Docs)     | Defer to `corakwue-design-doc-workflow`
`statechart` (`mise`)           | Local `/statechart` (3-tier solvers + Boxflow)
`state-scan` (`gpstack`)        | Local `/state-scan` (`check-state-scan` Go)

### Translation Rules

-   **Subagents & Model Roles**: Route `poteto-agent`, `comment-sicko`, and
    `third_party/pstack/runtime.md` role lookups to `invoke_subagent`:
    -   [aemu-pstack-pro](../../agents/aemu-pstack-pro.md) (`model: pro`): judgment,
        architecture, nontrivial implementation, explainers, adversarial
        critics, synthesizers, and `Comment Sicko` passes.
    -   [aemu-pstack-fast](../../agents/aemu-pstack-fast.md) (`model: flash`): parallel codebase
        explorers, blame/log investigators, and slice sweep workers.
    -   `self` (`inherit`): run inline in the current agent or omit model
        override when subagent dispatch is unnecessary or quota-limited.
-   **Bundled & Sister-Plugin Skill Resolution**:
    -   Resolve `../<name>/SKILL.md` to
        `${PLUGIN_ROOT}/skills/<snake_name>/SKILL.md` for the 7 adapted and
        local wrapper skills (`poteto-mode` -> `poteto_mode`, `how` -> `how`,
        `why` -> `why`, `no-comments` -> `no_comments`, `swarm` ->
        `pstack_swarm`, `statechart` -> `statechart`, `state-scan` ->
        `state_scan`), and to `skills/<name>/SKILL.md` for
        all `25` upstream flow-through and `24` `principle-<slug>` skills.
    -   Resolve `deslop`, `control-cli`, and `control-ui` to
        `<PSTACK_TEAM_KIT_SKILLS_DIR>/<name>/SKILL.md` (i.e.
        `<depot_or_citc>/cursor-team-kit/<name>`).
    -   Resolve Cursor's built-in `create-skill` to Jetski's `skill-creator`
        skill (and
        `_agents/personal-piper-library.md` for
        personal Piper skills).
-   **Copybara-Excluded Upstream Scripts & Docs**:
    -   `check-plan.mjs`: verify required plan sections, ordered steps, and
        explicit verification gates manually.
    -   `watch-pr` and Cursor built-in `/loop`: use `critique readonly wait` or
        Jetski `schedule` (never shell `sleep` loops).
    -   `worktree-audit.sh`: inspect workspaces via `g4 clients -u $USER`,
        `g4 opened`, and `jj workspace list`.
    -   `../../docs/*` (`docs/guide/*`, `docs/harness/*` referenced by
        `poteto-help` and excluded by `copy.bara.sky`): consult
        [README.md](../../README.md), this `runtime.md`, and
        upstream README.md
        instead of reading excluded `docs/` paths.
-   **Transcripts, Scratch Outputs & Worktree Isolation**:
    -   Replace `~/.cursor/projects/*/agent-transcripts/*.jsonl` with
        `~/.gemini/jetski/brain/<conversation-id>/.system_generated/logs/transcript.jsonl`
        (falling back to `transcript_full.jsonl` only on lines with
        `truncated_fields`).
    -   Replace `/tmp/arena-*`, `git worktree`, and repo-committed `.tsv`
        decision logs with `<appDataDir>/brain/<conversation-id>/scratch/` for
        temporary files/TSVs and
        `invoke_subagent(..., Workspace="share"|"branch")` (or native `swarm`
        `workspace: "share"|"branch"`) for isolated concurrent edits. Never
        write scratch files, TSVs, or `.cursor/` directories inside CitC.
-   **Generated & Edited Skill Paths**: Map any `.cursor/skills/<name>` or
    `~/.cursor/skills/<name>` path (`create-verification-skill`,
    `maintain-verification-skill`, `create-formal-verification-skill`,
    `maintain-formal-verification-skill`, `reflect`, `automate-me`) to
    `_agents/skills/<snake_name>/` or project
    `_agents/skills/<snake_name>/` (Google3/CitC; never `~/.cursor/skills/` or
    `~/.gemini/config/skills/`, and never glob CitC recursively) or
    `.agents/skills/<snake_name>/` (Android/GoB), keeping `snake_case` directory
    names matched to `kebab-case` frontmatter `name`.
-   **Slash-Command Renames & Intentional Drops**: Upstream `/swarm` is renamed
    to `/pstack-swarm` so Jetski's native `/swarm` stays intact. `setup-pstack`,
    `make-bot-ui`, and `ketchup-video` are intentionally dropped; skip
    references to them with a one-line note (use `/ketchup` for text catch-ups).
-   **Design-Doc Deferral**: For any Google Doc, Blue Doc, or technical design
    doc, `_agents/design-doc-authoring.md` and
    `corakwue-design-doc-workflow` strictly supersede upstream
    `/technical-writing`.
-   **3-Tier Formal Solver & Internal Diagram Recipe (`/statechart` &
    `/state-scan`)**: Never run `mise install` and never rely on gLinux `node`
    or `tlc_deploy.jar` for statecharts. Keep 100% of `.tla`, `.cfg`, `.lean`,
    and `.smt2` files inside
    `<appDataDir>/brain/<conversation-id>/scratch/formal/<slug>/` (or
    `scratch/state_scan/`) and follow the 3-tier solver resolution contract
    (`emu-dev-cli formal` cache + `${PLUGIN_DATA}/bin/tlc-shim` -> active CitC
    single-build `tlc`/`z3`/`lean`/`cadical` -> depot HEAD standalone Go +
    `GOOGLE3_ROOT=${PLUGIN_ROOT}`) and internal
    Boxflow/Graphviz/Artifacts diagram routing in
    `skills/statechart/references/formal-engines-and-mapping.md`
    and
    `skills/state_scan/references/delivery-and-contract.md`.

## 4. Personal Guardrails (Hard Overrides)

-   **Manual Review Gate**: Never post or publish review comments, inline
    replies, or thread resolutions on Critique, Gerrit, Buganizer, or Google
    Chat, never pre-stage comment `.json` payloads in scratch or artifact
    directories, and never auto-file Buganizer backlog issues (such as
    `/reflect` Step 5) without presenting the proposed title, component, and
    description for explicit user approval first. Fix real defects locally in
    the owning commit and draft concise replies in chat (`Done.` or one short
    natural sentence) for the user to post manually.
-   **No Auto-Mail, Reviewer Pings, or Unrequested Submission**: Never mail CLs,
    ping human reviewers on re-upload, post comments when updating `R=`/`CC=`,
    or submit CLs unless the user explicitly asks in the current turn. Always
    inspect `g4 describe <CL>` before amending so remote `R=` and `CC=` lines
    stay intact.
-   **CL & Commit Message Hygiene**: Never include `TAG` or `CONV` trailer
    lines, and verify via Buganizer that any attached bug ID is open and matches
    the change.
    -   **Google3 CitC**: `[Tag] Summary.` title, blank line, 2–4 concise
        past-tense `- ` bullets, and single-line `TESTED=` plus `BUG=`.
    -   **Android / GoB**: `[Feature] Summary` (<72 chars; <50 chars preferred
        on platform repos), body wrapped at <=72 chars with concise bullets,
        `Bug:` and `Test:` footers, zero `Flag:` trailers, and strict compliance
        with go/xr-banned-word (use generic terms such as "target hardware" or
        "physical glasses hardware", never confidential device codenames).
-   **Exported `jj` Piper CL Deletion**: Because `jj abandon <rev>` leaves any
    uploaded Piper CL open in a `jj-export-...` CitC client, always locate that
    client via `g4 describe -s <CL>`, run
    `g4 -c <jj-export-client> change -d --revert_files <CL>`, and confirm
    `<CL> - no such changelist.`.
