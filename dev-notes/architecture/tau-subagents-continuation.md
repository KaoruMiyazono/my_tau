# Tau Subagents: checkpoints, workflows, and fleet

This phase follows the user-facing shape of
[nicobailon/pi-subagents](https://github.com/nicobailon/pi-subagents), using Tau's
native child-session and UI contracts instead of Pi's detached runner and script
engine.

## Resume from a checkpoint, not a process

`checkpoints.py` stores one versioned, atomically replaced file per background
run. The directory identity hashes the parent session ID and canonical cwd.
Before launching, the registry writes the task and an `interrupted` fallback:
a process exit cannot leave a restored record claiming to be running. When the
child closes, it saves the terminal result and up to 256 KiB of Tau session
entries. The record is limited in size, created with private file permissions,
and restored only within the owning parent session. A parent without an ID
continues to work without filesystem storage. Live tasks always belong to one
extension generation.

`subagent_resume` requires an inactive run, uses the current profile, and checks
that it is not replaying previously trusted context into a now-untrusted project.
It creates a new run with `resumed_from`, preserving the earlier record. Native
entries seed fresh in-memory child storage; if unavailable, the task and saved
result provide a bounded handoff instead. No automatic restart or simultaneous
writer coordination across two frontends is provided.

## Orchestration and observability

`subagent_workflow` validates the entire stage plan before creating a child.
Each stage uses the same foreground task group and global concurrency ceiling
as ordinary delegation. The next stage receives bounded outputs from the
previous stage, with space reserved for each result. Failures prevent subsequent
stages; this is a declarative forward-only workflow, not an interpreter.

The Fleet section uses Tau's public sidebar API and renders a bounded preview.
It refreshes on launch, start, stop, and finish. `/subagent-runs [id]` exposes
full IDs and results even without a sidebar. There are no background-triggered
model turns.

Run `TAU_OFFLINE=1 uv run pytest -q extensions/tau_subagents/tests` for offline
integration tests, including checkpoint replay through a real child session,
parent-session isolation, staged workflow validation, and the sidebar lifecycle.
