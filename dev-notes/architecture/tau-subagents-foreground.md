# Tau Subagents: foreground delegation

The first phase of the standalone `extensions/tau_subagents` extension follows
[nicobailon/pi-subagents](https://github.com/nicobailon/pi-subagents): the parent
selects a role, passes it a self-contained task, and receives the child result
as a tool response. It does not require modifications to the agent loop, UI,
or Tau's extension loader.

## Follow a request

1. `setup()` registers `subagent_agents`, `/subagents`, and `subagent`.
   `agents.py` merges three built-in roles with Markdown profiles from the Tau
   user's home. A malformed profile cannot grant tools and is skipped.
2. `subagent` validates the complete batch before launching any children. A
   task group owns the children, and a per-generation semaphore limits active
   child sessions even when the parent makes concurrent tool calls.
3. Each task gets a fresh `CodingSession` with `InMemorySessionStorage` and its
   role prompt. There is no transcript fork, background process, or shared
   provider instance. Tau's final tool allow-list limits the model to `read`
   or no tools; selected project inputs follow the parent's trust decision.
   Filesystem extensions are not inherited, so neither are their tool hooks.
4. The tool drains the prompt iterator, checks the final assistant message,
   and closes the child session. Task group exit waits for cleanup on timeout
   or cancellation. Errors stay local to their task; results keep request order
   and are returned as tool text and structured details.

Run `TAU_OFFLINE=1 uv run pytest -q extensions/tau_subagents/tests` for profile
discovery, a fake-provider parent–child round trip, bounded concurrency, and
cancellation tests. For manual use see `extensions/tau_subagents/README.md`.

A later phase can add durable run IDs and status/wait/stop with explicit
session-generation ownership. Project-defined profiles should wait until their
paths participate in Tau's protected-resource detection. Write-capable roles
need a parent policy and workspace coordination story before parallel execution.
