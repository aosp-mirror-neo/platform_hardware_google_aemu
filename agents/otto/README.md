# Android Emulator Hub-and-Spoke Otto Provisioning

Automates creating, permissioning, and deploying the four Android Emulator
worker Otto ("spoke") agents per the **Build-A-Agent Workshop: Deploying Otto
Group Agents** guide (`1Dw8EXn6BhbS2TEWYdF5aCyGu8fxgF0m9VPp5lun4uXQ`), and
wires bidirectional trust with **Goldie** (`groupagent-android-emulator`) as
the Hub point of contact.

## Hub & Worker Lanes

| Role / Lane | Agent | Identity | Primary Focus |
| :--- | :--- | :--- | :--- |
| **Hub (POC)** | **Goldie** | `groupagent-android-emulator@google.com` | Human Chat POC, cross-repo triage, dispatch, and digest synthesis |
| **Lane 1** | **Astraea** | `groupagent-android-emulator-astraea@google.com` | First-pass Gerrit code review gatekeeper (`Author != Reviewer`) |
| **Lane 2** | **Vulcan** | `groupagent-android-emulator-vulcan@google.com` | Core C++ implementation & bug fixes (`goldfish`, `qemu`, `aemu`, `gfxstream`) |
| **Lane 3** | **Argus** | `groupagent-android-emulator-argus@google.com` | CI/Treehugger flakiness, Canary QA verification, Crashpad & read-only `192727` triage |
| **Lane 4** | **Seldon** | `groupagent-android-emulator-seldon@google.com` | Performance (`@google_benchmark`), memory, KISS, coverage & `go/aemu-*` dashboards |
| **Lane 5** | **Orion** | `groupagent-android-emulator-orion@google.com` | Developer tooling (`emu-dev-cli`), ADH / `@android/web` UI & documentation |

## Key Behavioral & Security Guarantees

1. **Explicit-Command-Only (`@mention`)**:
   - Sets `--only_reply_when_mentioned=true` on every spoke.
   - Pins `--forced_arms=disable_only_reply_when_mentioned:disabled,proactivity:control,admin_controls:enabled`
     so active Otto fleet studies cannot re-enable unmentioned space replies or
     autonomous daily proactivity DMs.
   - Embeds strict system-instruction rules requiring an explicit `@mention` in
     shared spaces, direct assignment on Buganizer/Gerrit, or a 1:1 DM command.
2. **Immediate Bidirectional Goldie <-> Spoke Communication**:
   - Configures `--authorized_group` on each spoke and patches Goldie's stored
     `authorized_group` in-place (preserving all other UI settings on Goldie)
     with `android-devtools-emulator`, `mdb/android-devtools-emulator-agents`,
     and explicit `user/<identity>` entries.
   - Because Otto's `agent_inbox` evaluates `user/<identity>` in-memory
     (`IsTrivialACL`), Goldie and all four spokes can DM and coordinate on Day 0
     without waiting for 2PC group propagation or the ~19-day Workspace new-bot
     shared-room hold.

## Usage (Run on Workstation / Cloudtop)

Preview everything first with `--dry-run`:

```bash
python3 agents/otto/deploy_spokes.py status
python3 agents/otto/deploy_spokes.py create-identities --dry-run
```

### Step-by-Step Execution (Recommended Due to Async Propagation Windows)

1. **Create the 4 Marina identities** (controlled by `%android-devtools-emulator.prod`):

   ```bash
   python3 agents/otto/deploy_spokes.py create-identities
   ```

2. **Request team, Android source/build/Gerrit, and Cloud ACLs** (once Ganpati
   shows the identities after ~15 minutes, or pass `--wait-for-ganpati`):

   - Submit [go/android-source-agent-access](http://go/android-source-agent-access)
     once for each of the 4 `groupagent-android-emulator-{vulcan,argus,seldon,orion}@google.com`
     emails (creates Component `2183727` tracking tickets).
   - Run permissioning (auto-discovers the `2183727` bugs or accepts `--source-bug`):

   ```bash
   python3 agents/otto/deploy_spokes.py request-permissions --wait-for-ganpati \
     --crash-bug <CRASH_ACCESS_BUG_ID>
   ```

   - Have a second admin in `%android-devtools-emulator-admins.prod` approve the
     printed 2PC Ganpati proposals for `%android-devtools-emulator-agents.prod`.

3. **(Optional) Clone Goldie's default memory group** before first boot:

   ```bash
   python3 agents/otto/deploy_spokes.py clone-memory
   ```

4. **Deploy all 4 spokes & update Goldie's `authorized_group`** (once LFA
   reaches `>= 578` cells after ~4–8h, or pass `--wait-for-lfa` to poll):

   ```bash
   python3 agents/otto/deploy_spokes.py deploy \
     --google3-dir /google/src/cloud/$USER/<citc_workspace>/google3
   ```

   *(You can also run the full end-to-end pipeline with polling in one command
   via `python3 agents/otto/deploy_spokes.py all --google3-dir ...`.)*
