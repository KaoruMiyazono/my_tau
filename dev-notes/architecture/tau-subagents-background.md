# Tau Subagents: session-owned background runs

This phase borrows `async`, `subagent_status`, `subagent_wait`, and
`subagent_stop` from [nicobailon/pi-subagents](https://github.com/nicobailon/pi-subagents).
Tau keeps foreground as the default and intentionally does not create a
separate runner process or a durable run store yet.

- `extension.py` validates and snapshots each launch exactly as it does for
  foreground work. The same semaphore, child tool allow-list, timeout, and
  cleanup logic apply to both modes.
- `runs.py` owns one background registry per extension generation. Each child
  has its own ID, state and bounded output. The registry limits the backlog and
  evicts only terminal records. No child transcript is persisted.
- A waiter observes a task with `asyncio.wait`; it never becomes the task's
  owner. Timeout, tool cancellation, and cancellation of the waiter do not
  affect the run. Explicit stop or shutdown requests cancellation once and
  waits for child cleanup. The done callback also handles cancellation before
  a queued child's coroutine gets its first scheduling turn.
- The `session_shutdown` hook cancels old work and clears the registry before
  the generation is retired. TUI completion notices are best-effort and do not
  enqueue model turns or inject child output automatically.

Run `TAU_OFFLINE=1 uv run pytest -q extensions/tau_subagents/tests` to exercise
foreground and background behavior through the real Tau extension loader.
This note describes the initial, in-memory background phase. The later
[checkpoint, workflow, and fleet phase](tau-subagents-continuation.md) adds
durable records without changing ownership of live tasks.
