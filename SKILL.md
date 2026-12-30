---
name: inspect-context-compactions
description: Verify Codex context compactions privately, coordinate workspace handoffs without duplicate project files, and optionally recycle registered Windows Desktop workspaces after confirmed deletion of projectless chats.
---

# Inspect Context Compactions

Resolve scripts relative to this `SKILL.md`. In the commands below,
`$SKILL_DIR` stands for that absolute directory. Keep the working directory
at the workspace where the task started.

## Choose one workflow

- For a count, audit, or explicit rollout, run the read-only inspector.
- Read applicable project instructions first. The helper recognizes common
  policies but cannot interpret arbitrary prose. When the project manages
  handoff, prefer its inspector and follow its threshold and paths. Check
  once per event. Skip the user-level writer and duplicate outputs.
- For a workspace handoff authorized by the user or standing instructions
  outside a project-managed workflow, use the optional sync command below.
  It already invokes the inspector. Installation alone schedules no checks.
- Enable automatic workspace cleanup only with explicit user authorization.
  A read-only count, plain sync, or handoff never triggers cleanup.

## Read-only inspection

```bash
python3 -I -B -X utf8 "$SKILL_DIR/scripts/inspect_context_compactions.py"
```

The default invocation reads `CODEX_THREAD_ID`, searches the active Codex
sessions directory, and uses a threshold of five. Override inputs only when the
current runtime does not expose them:

```bash
python3 "$SKILL_DIR/scripts/inspect_context_compactions.py" \
  --thread-id <thread-id> \
  --sessions-root <sessions-directory> \
  --threshold <positive-integer>

python3 "$SKILL_DIR/scripts/inspect_context_compactions.py" \
  --rollout <exact-rollout.jsonl> \
  --threshold <positive-integer>
```

Prefer `--rollout` only when the exact file is already known. The default
sessions directory is `$CODEX_HOME/sessions` when `CODEX_HOME` is set and
`~/.codex/sessions` otherwise. When `--rollout` is provided without an explicit
`--thread-id`, ignore `CODEX_THREAD_ID` and recover the identity from that
rollout. Add `--thread-id` only when the caller wants an identity cross-check.

The inspector retries a changing file or a possibly partial tail twice with a
short delay. Override this bounded behavior only for diagnostics with
`--stability-retries` and `--retry-delay-seconds`.

## Interpret the report

Use the JSON `status` before reading the count:

- `available`: Trust `compaction_count` and `threshold_reached`.
- `unavailable`: Report the exact count as unavailable; do not infer one.
- `inconsistent`: Report that the rollout metadata failed validation; do not
  use the partial record count as an exact count.

Treat `errors` as stable machine-readable reason codes. Use `window_numbers`,
timestamps, and the mirrored-event cross-check only as metadata evidence.

## Optional workspace handoff

Use Python 3.11+ for this helper. On Windows, use the local Python executable
in place of `python3`. Run the command once at each check requested by the
workflow, for example at session start, resume, and after compaction.

```bash
python3 -I -B -X utf8 "$SKILL_DIR/scripts/sync_compaction_state.py"
```

1. Both stages check project instructions and hooks before writing.
   On `reason=project_managed`, stop the global workflow and follow the
   indicated project policy. On `status=already_saved`, do not repeat the
   handoff. Never work around a skip by writing copies manually.
2. Only `status=available` updates `.session/compaction-state.md` for the
   current `CODEX_THREAD_ID`. A missing or inconsistent count cannot trigger
   a handoff. Use the paths returned by the helper. If another thread or
   an unowned file occupies the default paths, the helper isolates this
   thread under `.session/threads/<thread-id>/`.
3. Only when `needs_handoff=true` (at least five verified compactions and
   an incomplete handoff), finish the current safe step. Write a concise
   summary in the user's language covering the objective, agreed constraints,
   completed changes, verification, relevant paths, and next action. Exclude
   secrets, transcripts, and unrelated personal data.
4. In the same directory, pass that summary as UTF-8 standard input to the
   same command with `--handoff`. This uses the verified state without a
   second count. It creates `SESSION_HANDOFF.md` and `NEW_SESSION_PROMPT.md`
   without replacing existing documents. Verify the absolute handoff path
   in the prompt and share the two paths and starter prompt with the user.
   If saving fails, report the failure and provide the summary in chat.

In Windows PowerShell, explicitly send UTF-8 to preserve non-ASCII text.
With `$summary` set to the prepared handoff, run this only in step 4.

```powershell
& {
    $OutputEncoding = [Text.UTF8Encoding]::new($false)
    $summary | python -I -B -X utf8 "$SKILL_DIR/scripts/sync_compaction_state.py" --handoff
}
```

When resuming from a handoff, read the specified document and check current files.
Start the new thread's count independently.

## Optional cleanup for Windows Desktop

When authorized, add `--cleanup-deleted` to the existing user-level sync
command. Keep the same check schedule and run it only once per event.
Remove the flag to disable cleanup. This requires Python 3.11+ with pywin32
and the packaged Windows app's default local profile and workspace layout.

Each successful global sync in a verified projectless chat registers that
chat and checks earlier registrations. A later sync can send a deleted
chat's **entire directory**, including `work`, `outputs`, and handoff files,
to the Windows Recycle Bin. It never deletes parent folders. There is no
background service. Archiving, a missing thread, and old unregistered
folders cannot trigger cleanup. Restore recycled folders in Windows.

This command previews counts without registering or recycling anything.

```powershell
python -I -B -X utf8 "$SKILL_DIR/scripts/cleanup_deleted_workspaces.py"
```

- The private ledger at `~/.codex/inspect-context-compactions.sqlite3` binds
  the original desktop owner, thread, folder identity, and registration time.
  Only `~/Documents/Codex/YYYY-MM-DD/<chat>` is eligible. Codex's own
  databases, logs and session files are only read.
- A successful Desktop `thread/delete` response for the same ID must follow
  registration. Remaining threads, archived rollouts, locks, overlapping
  projects, changed ownership, later edits, links and unknown formats
  block recycling. Rotated logs can leave a folder unconfirmed.
- Project markers also protect nested repositories. Only independently
  reviewed, unchanged test fixtures fingerprinted at initial enrollment
  under `work/` may be exempt from the marker check. Automatic sync never
  grants exemptions. Never edit the ledger or bypass a failed check.
- Read `cleanup` separately from the compaction result. Report successful
  recycling or a failed move. Never retry with a permanent delete. A move
  is claimed once so a restored directory stays in place.

## Preserve counting and privacy guarantees

- Count only top-level `compacted` records.
- Require consecutive `window_number` values starting at one.
- Cross-check top-level `event_msg` records with payload type
  `context_compacted`, or `item_completed` whose `item.type` is
  `ContextCompaction` / `contextCompaction`. Ignore start events and nested
  conversation content; never add notifications to the compaction count.
- Associate notifications with the preceding top-level `compacted` record.
  Each window needs at least one supported notification. Old and new formats
  may coexist in a window or vary between windows; do not sum their counts.
- Deduplicate completed items by nonempty `item.id` within the rollout, even
  when an identical event is replayed after a later window. Compare payloads
  with item-type spelling normalized; ignore the outer log timestamp.
  Conflicting payloads for one ID, distinct completion IDs in one window,
  missing IDs, notifications before any window, and mismatched event thread
  identities fail validation. Repeated legacy notifications in one window
  are ambiguous without a reliable ID and also fail validation.
- Report version 2 keeps `context_compacted_count` as the raw legacy count;
  `completion_event_count`, `unique_completion_count`,
  `duplicate_completion_count`, and `matched_window_count` expose the modern
  cross-check. Always use the overall `status` to decide whether to trust it.
- Require one rollout session identity and match it to the requested thread.
- Resolve exactly one rollout for automatic thread lookup.
- Return `rollout_changed_during_read` instead of claiming an exact count when
  the file keeps changing across all bounded attempts.
- Never print messages, tool output, `replacement_history`, or other rollout
  content.
- Keep rollout access read-only in both workflows. Do not rewrite, truncate,
  move, or delete rollout files.
