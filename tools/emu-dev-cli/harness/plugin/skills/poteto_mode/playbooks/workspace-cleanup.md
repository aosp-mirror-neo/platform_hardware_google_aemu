# Workspace & CitC Cleanup

Replaces upstream `worktree-cleanup.md` for Cloudtop disk reclamation, CitC
workspaces, `jj`-exported Piper CLs, and local Android git worktrees. Because
workspace deletion can discard unsubmitted state without code review, every
destructive step requires verified clean state or explicit user confirmation.

## Workflow

1.  **Read-only audit & disk snapshot**:

    -   Record baseline disk usage with `df -h /`.
    -   Enumerate CitC and `jj` workspaces safely:

        ```bash
        ls <citc-workspace>/$USER
        g4 clients -u $USER
        jj workspace list
        ```

        **CRITICAL**: Never run `g4 citc -d` to list workspaces; `-d` is
        `--delete` and permanently destroys the named CitC client.
    -   In local Android git checkouts (`studio-main`, `emu-main-next`,
        `qball`), list worktrees via `git worktree list` (never run raw `git`
        inside `<citc-workspace>/` or `/google/cog/`).
2.  **Inspect pending edits, open CLs & active sessions**:

    -   For each candidate CitC client, check open files
        (`g4 -c <client> opened`), pending changelists
        (`g4 changes -s pending -c <client>`), and modified files
        (`ls <citc-workspace>/<ws>/.citc/modified` or `jj status`).
    -   Cross-check recent Jetski session transcripts
        (`~/.gemini/jetski/brain/*/.system_generated/logs/transcript.jsonl`) via
        `aemu-pstack-fast` subagents when needed so workspaces used by active chats
        or running swarm workers are held back.
3.  **Mandatory user confirmation on any unsubmitted work**:

    -   Any CitC workspace, `jj` mutable commit, pending CL, or git worktree
        with uncommitted or unsubmitted edits **MUST PAUSE**.
    -   Present a table of candidate workspaces (`Name`, `State`,
        `Pending CLs / Modified Files`, `Proposed Action`) and wait for explicit
        user approval before reverting files, abandoning changes, or deleting
        clients.
4.  **`jj`-exported pending Piper CL cleanup**:

    -   Running `jj abandon <rev>` deletes only the local `jj` commit while
        leaving any uploaded `cl/<N>` open in a separate `jj-export-...` CitC
        client.
    -   Whenever cleaning up an abandoned `jj` change (after user confirmation
        if unsubmitted edits exist), resolve its export client and delete the
        orphaned Piper CL cleanly:

        ```bash
        g4 describe -s <CL>
        g4 -c <jj-export-client-from-g4-describe> change -d --revert_files <CL>
        g4 describe -s <CL>
        ```

        Verify the final `g4 describe -s <CL>` prints
        `<CL> - no such changelist.`.
5.  **Prune only confirmed safe targets & report**:

    -   Delete confirmed clean/obsolete CitC workspaces
        (`g4 citc -d <client_name>`) or confirmed merged local Android git
        worktrees (`git worktree remove <path>` followed by
        `git worktree prune`).
    -   For local Cloudtop disk pressure, audit `~/.cache`, stale Gradle/Bazel
        outputs, or Android emulator temp images via `disk-cleanup` rules before
        deleting user caches.
    -   Re-run `df -h /` and report space before/after, deleted workspaces/CLs,
        and a one-line hold-back reason for every preserved workspace.
