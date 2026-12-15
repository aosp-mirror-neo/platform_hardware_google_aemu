# Google3 & Android Evidence Source Playbook (`/why`)

Replaces upstream SaaS MCP source guides (`linear.md`, `notion.md`, `slack.md`,
`datadog.md`, `sentry.md`, `databricks.md`, `code-archaeology.md`,
`incident-postmortem.md`). Pass **only** the assigned category section (plus
Section 8 for defensive code) to each read-only `aemu-pstack-fast` investigator.

> **Read-Only & Verification Invariant**: Investigators must NEVER post
> comments, send messages, mutate bugs/CLs/docs, or extrapolate display names
> from LDAPs (verify people via
> `/google/bin/releases/gemini-agents-moma/moma_cli person <ldap>` when naming
> roles or authors).

--------------------------------------------------------------------------------

## 1. Source Control & Code Review (`Piper / CitC / Critique` & `Android Git / Gerrit`)

**Best at**: implementation-time rationale, rejected alternatives in review
threads, co-changed tests, and rollback/re-land history.

-   **Google3 CitC (`jj` + `g4` + `critique` + `cs`)**:

    ```bash
    jj file annotate <file>
    g4 filelog -l -m 30 <file>
    g4 describe <cl_number>
    /google/bin/releases/gemini-agents-critique/critique readonly view --cl=<cl_number>
    /google/bin/releases/gemini-agents-critique/critique readonly list-comments --cl=<cl_number>
    /google/bin/releases/gemini-agents-critique/critique readonly search --query='d:"<symbol>" is:submitted'
    cs --tool_tag=JETSKI --format=agent --color=never --nostats --corpus=local --local --experimental --max_num_results=50 -- '<symbol>'
    ```

-   **Android / GoB (`studio-main`, `emu-main-next`, `qball`,
    `extended-reality`)**:

    -   Use the canonical indexed GoB superproject `cs` filters in
        [runtime.md](../../../third_party/pstack/runtime.md#stack-execution-details) to locate
        symbols across repos, then run local Git archaeology commands inside the
        owning checkout (never run raw `git` in `<citc-workspace>/` or
        `/google/cog/`):

    ```bash
    git -C <subrepo> grep -n '<symbol>'
    git -C <subrepo> log --follow --oneline -n 30 -- <file>
    git -C <subrepo> log -S '<exact_string_or_threshold>' -p -- <file>
    git -C <subrepo> log -G '<regex>' --oneline -- <file>
    git -C <subrepo> blame -L <start>,<end> <file>
    ```

    -   Gerrit review history & comments:

    ```bash
    /google/bin/releases/gemini-agents-gerrit/gerrit info --change=<id> --host=<host>
    /google/bin/releases/gemini-agents-gerrit/gerrit comments list --change=<id> --host=<host>
    python3 gerrilla.py fetch --host googleplex-android --cl-id <id> --filter all --output-format markdown
    ```

--------------------------------------------------------------------------------

## 2. Issue & Bug Tracker (`Buganizer`)

**Best at**: product/UX forcing functions, QA/dogfood reproductions,
partner/compliance requirements, and bug duplicate chains.

-   Inspect every `BUG=` / `FIXED=` / `Bug:` / `TODO(b/...)` ID from the code
    anchor, plus keyword searches across the component (`buganizer-cli` and
    `bug-coding-context` skills):

    ```bash
    /google/bin/releases/issues-cli/issues readonly render <bug_id>
    /google/bin/releases/issues-cli/issues readonly list-comments <bug_id>
    /google/bin/releases/issues-cli/issues readonly search "<symbol_or_symptom>"
    ```

-   Read the full comment history (not just bug title) and record linked
    duplicate/blocking bug IDs under `Additional Leads` if they reference docs
    or postmortems.

--------------------------------------------------------------------------------

## 3. Long-Form Design Docs & Internal Knowledge (`Moma`, `g3doc`, `Google Docs`, `YAQS`)

**Best at**: pre-implementation architectural tradeoffs, Blue Docs, one-pagers,
PRDs, privacy/security reviews (PDDs), and internal Q&A.

-   **Checked-in `g3doc` & ADRs**: search via
    `cs --tool_tag=JETSKI -- 'f:g3doc/ <symbol_or_feature>'` (remember `g3doc`
    captures author intent at write-time even when later code drifted).
-   **Moma, Google Drive & YAQS**:
    -   Call `moma_search` with symbol names, Mendel flag names, project
        codenames, and `go/` link stems (verify `go/` resolution via
        `/google/bin/releases/golinks/goctl/goctl.par resolve go/<name>`).
    -   Use the `context-service` (`workspace-search`), `gdrive`, and `gdocs`
        (`gdocs readonly pull`) skills to read Blue Docs, RFCs, and slide decks
        referencing the target symbol or `b/<id>`.
    -   Query `duckie` or `yaqs` skills for historical engineering Q&A threads.

--------------------------------------------------------------------------------

## 4. Real-Time Team Chat & Mail (`Google Chat` & `Gmail`)

**Best at**: ad-hoc debugging huddles, urgent review negotiations, and threshold
choices that never reached a design doc.

-   Load the `context-service` (`workspace-search`) skill first (or `gchat` /
    `gmail` read-only commands) and query for exact symbol names, `cl/<N>`,
    `ag/<N>`, `b/<N>`, and Mendel flag names bounded around the commit
    timestamps from the code anchor.
-   Quote verbatim with sender, space/subject, and timestamp; never post or
    reply to threads.

--------------------------------------------------------------------------------

## 5. Infrastructure Observability & Experimentation (`Monarch`, `Dashkeeper`, `Sherlog`, `Analog`, `Mendel`)

**Best at**: QPS/latency/memory ceilings, timeout budgets, RPC retry behavior,
Borg resource limits, and feature-flag rollout history.

-   **Metrics & SLOs**: use `dashkeeper` / `monarch` skills to inspect RPC
    latency, canonical error codes, and CPU/RAM utilization motivating rate
    limits, batch sizes, or timeouts.
-   **Traces & Borg logs**: use `sherlog` for request trace trees and `analog`
    for Borg job logs.
-   **Feature flags & rollouts**: use `mendel-experiment-metadata`,
    `experiment-summary`, or `conductor` / `rollouts-status` skills to trace why
    a flag is gated, held back, or ramped to a specific slice.

--------------------------------------------------------------------------------

## 6. Error, Crash & Test Failure Tracking (`Coroner`, `Borg Error Explorer`, `AnTS`, `Sponge`, `Listnr`)

**Best at**: specific stack traces, OOMs, ANRs, sanitizer races, and CI flakes
that motivated guards or workarounds.

-   **Backend crashes & exceptions**: query `coroner` (OOMs, `SIGSEGV`, `FATAL`
    stacks) and `borg-error-explorer` (7-day exception breakdowns).
-   **Android / Mobile field telemetry & feedback**: query
    `android-telemetry-query-stats` (APC crash/ANR/memory metrics),
    `analyzing-android-memory-regressions` (Primes), and `listnr-reports` (user
    feedback reports).
-   **Test & CI history**: use `sponge` for Google3 Blaze/TAP failures or
    `/google/bin/releases/android/ants_cli/ants_cli` for Android Build (`I...`)
    test invocations.

--------------------------------------------------------------------------------

## 7. Product Analytics & Data Warehouse (`Plx`, `F1 Query`, `Roboslicer`)

**Best at**: empirical distributions, P50/P95/P99 cutoffs, A/B scorecard
metrics, and data-migration invariants ("why is the cap set to 250?").

-   Discover tables via `data-explorer` / `table-metadata` and run read-only
    queries via `plx`, `sql-script`, `f1`, `roboslicer`, or
    `mendel-experiment-analysis`.
-   Always record the exact fully qualified table or DataSource name, date
    window, filter predicates, and numeric summary in `What I Searched` and
    `Direct/Indirect Evidence`.

--------------------------------------------------------------------------------

## 8. Cross-Cutting: Incidents & Postmortems (`IRM`)

**Attach this section whenever target code is defensive** (null/bounds guards,
`CancellationException` / timeout handlers, retries, rate limiters, circuit
breakers, kill switches, fallback paths).

-   Query `irm-cli`, `irm-api`, or `irm-summarize` skills for incidents (`i_...`
    or OMG IDs) touching the owning team/service or referencing the `BUG=` IDs
    around the commit date.
-   Check postmortem narratives and action-item bugs (`postmortem`,
    `reliability`, `OMG`) to determine whether a production outage forced the
    guard and which invariants must be preserved if the code is refactored.
