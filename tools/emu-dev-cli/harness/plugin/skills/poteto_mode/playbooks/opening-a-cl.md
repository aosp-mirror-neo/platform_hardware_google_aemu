# Opening a CL (Google3 CitC & Android GoB)

Invoked at the end of implementation playbooks in place of upstream
`opening-a-pr.md`.

## Pre-Upload Hygiene (Both Stacks)

1.  Run the
    deslop skill
    over the diff before finalizing commits, and run `/no-comments`
    (`${PLUGIN_ROOT}/skills/no_comments/SKILL.md`) before uploading for
    review.
2.  Apply the
    [unslop skill](../../../skills/unslop/SKILL.md)
    to commit descriptions and user-facing summaries: short declarative
    sentences, zero long dashes, and concrete verification evidence.
3.  Verify every attached Buganizer ID is currently `OPEN` and specifically
    tracks this change via
    `/google/bin/releases/issues-cli/issues readonly render <bug_id>`. Never
    attach closed or unrelated bugs.
4.  Never add custom metadata trailers (`TAG=` or `CONV=`) to any CL or Git
    commit description.

## Stack A: Google3 CitC (`jj` + Piper / Critique)

1.  **Inspect workspace & existing CL metadata**:
    -   Check working copy state with `jj status`, `jj diff`, and
        `jj log -r "mutable()" --no-graph`.
    -   Prefer narrow, verifiable stacked commits (`jj split` / `jj new`) over
        one monolithic CL.
    -   If the change already maps to an uploaded `cl/<N>`, run
        `g4 describe <CL>` before editing its description so existing `R=`,
        `CC=`, and required footers are preserved verbatim. Never run
        `jj upload --overwrite-remote-changes` without confirming remote
        reviewers and threads are intact.
2.  **Manage dependencies & verify tests**:
    -   Run `build_cleaner` on touched BUILD packages (or
        `glaze <path_to_package>` for Go packages).
    -   Build and run unit tests via
        `/google/bin/releases/arca9-local-blaze-cli/blaze-for-agents test
        //path/to:target`.
    -   For customizations under `_agents/`, format
        Markdown with
        `/google/bin/releases/corpeng-engdoc/tools/mdformat --in_place <file>`
        and run `validate_skill` per
        `_agents/personal-piper-library.md`.
3.  **Format the CL description**:
    -   First line: `[Tag] Concise imperative summary.`
    -   Blank line, then 2 to 4 concise past-tense `- ` bullets explaining what
        changed and why.
    -   Blank line, then bottom trailers only: `BUG=<numeric_id>` (pure digits,
        no `b/` prefix) and a single-line
        `TESTED=<exact targets or commands verified>`.
4.  **Describe & upload silently**:

    ```bash
    jj describe -r <rev> -m "[Area] Summarize change.

    - Updated FooRepository to validate inputs at the boundary.
    - Added unit tests covering empty and malformed payloads.

    BUG=123456789
    TESTED=blaze test //java/com/example/foo:FooRepositoryTest"
    jj upload -r <rev>
    ```

5.  **Stop after upload**: Do NOT mail the CL, do NOT add or ping reviewers, and
    do NOT automatically start [babysit.md](babysit.md). Report `cl/<N>` and
    continue building the stack or return to the user.

## Stack B: Android & GoB (Studio vs Emulator vs Platform)

Follow the strict pre-upload execution order so `alint` never amends an unvetted
commit message:

1.  **Format modified files in-place & verify stack invariants**:
    -   **Studio (`studio-main`: `tools/adt/idea`, `tools/base`,
        `tools/vendor/google`)**: format Kotlin via
        `<workspace-root>/prebuilts/tools/common/ktfmt/ktfmt <paths>` and verify
        the canonical Studio / IntelliJ invariants in
        [runtime.md](../../../third_party/pstack/runtime.md#stack-execution-details).
    -   **Emulator (`emu-main-next`: `goldfish`, `aemu`)**: format
        Python/C++/YAML via `yapf --style=google -i <paths>`, `clang-format`,
        and `yamlfix`.
2.  **Build & run unit tests with cache busting**:
    -   **Studio (`studio-main`) & Emulator (`emu-main-next`)**: batch targets
        into one `<workspace-root>/tools/base/bazel/bazel test <targets>
        --nocache_test_results` call (per
        [runtime.md](../../../third_party/pstack/runtime.md#stack-execution-details); never invoke
        global `bazel`).
    -   **Platform (`qball`, `extended-reality`)**: run `atest <targets>` or the
        repo's hermetic build check.
3.  **Create or amend the Git commit (strict dialect split)**:
    -   **Studio (`studio-main`)**: native `git commit` / `git commit --amend`
        (never `commit.py`), `[Feature] Short summary` (`< 72` chars), body
        wrapped `<= 72` chars, `Bug: <id>` + `Test: <targets>`, **zero** `Flag:`
        trailers.
    -   **Emulator (`emu-main-next`: `goldfish`, `aemu`)**: native `git commit`
        / `git commit --amend` (never `commit.py`), Semantic Commits subject
        (`<= 50` chars, e.g. `fix(harness): ...`), body wrapped `<= 72` chars,
        `Bug:` + `Test:` footers, **zero** `Flag:` trailers.
    -   **Platform (`qball`, `extended-reality`)**: `[Subsystem] Short summary`
        (`< 50` chars preferred, `< 72` max), strict go/xr-banned-word
        compliance (use generic terms such as `physical glasses hardware` or
        `target devices`), and use `commit.py` only when platform preupload
        hooks require `Flag:`.
    -   Preserve `Change-Id: I...` when amending on every GoB repo.
4.  **Run `alint` from the repository root**:

    ```bash
    (cd <repository-root> && /google/bin/releases/alint/alint)
    ```

    Run `/google/bin/releases/alint/alint fix -y` only after the vetted commit
    message is committed.
5.  **Upload non-interactively to Gerrit**:

    ```bash
    repo upload --yes --topic=<topic-name> <relative-project-path>
    ```

    Upload one project at a time with an identical `--topic=<topic-name>` across
    sibling repos (such as `tools/base` and `tools/adt/idea`), or use
    `git push goog HEAD:refs/for/<branch>` where `repo` is not used. Never
    auto-add reviewers or start [babysit.md](babysit.md) unless asked.
