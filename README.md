<p align="center">
  <img src="docs/assets/tau-header.svg" alt="Tau — a Python coding-agent harness inspired by Pi" width="100%" />
</p>

<p align="center">
  <strong>A small, readable terminal coding agent — and a working example of how coding agents are built.</strong>
</p>

<p align="center">
  <a href="https://twotimespi.dev/">Documentation</a>
  ·
  <a href="https://twotimespi.dev/quickstart/">Quickstart</a>
  ·
  <a href="https://twotimespi.dev/internals/architecture/">Architecture</a>
  ·
  <a href="https://pypi.org/project/tau-ai/">PyPI</a>
  ·
  <a href="https://github.com/huggingface/tau/issues/1">Roadmap</a>
</p>

<p align="center">
  <strong><a href="https://link.alejandro-ao.com/tau-discord">Join the Tau Discord community →</a></strong>
</p>

---

## What is Tau?

**Tau is a coding agent that lives in your terminal.** You type requests like
"explain this repo", "add tests", or "fix this stack trace"; Tau can read files,
edit code, run commands, and keep a durable session history while streaming what
it is doing.

Tau is also meant to be read. It is a teaching project for understanding the
shape of a coding-agent system without starting from a giant production
codebase.

```text
tau_coding  →  tau_agent  →  tau_ai
```

- `tau_ai` translates model providers into Tau's provider-neutral stream.
- `tau_agent` owns the portable brain: messages, tools, events, loop, harness,
  and session primitives.
- `tau_coding` wraps the brain as a real coding app: CLI, TUI, file/shell tools,
  provider config, project instructions, skills, and on-disk sessions.

The important boundary is:

```text
AgentHarness = reusable brain
CodingSession = coding-agent environment
TUI = one possible frontend
```

The core does not know about Textual, Rich, local config paths, slash commands,
or rendering. Frontends consume events.

## Personal agent experiment (`bot` branch)

This fork is building a Telegram personal agent for learning and working with Tau
source code, directly on `AgentHarness`. The event-driven runtime reuses Tau's
`read`, `write`, `edit`, and `bash` tools. These tools run with the host user's
permissions; the working directory is **not a sandbox**.

Opt-in persistence now saves completed messages as standard Tau entries in
logically append-only JSONL. Sessions can resume without replaying tools; a
conversation store keeps separate histories and creates new sessions without
removing old ones. This is session history, not long-term factual memory.

A supervised conversation worker adds bounded FIFO queueing, out-of-band cancel
controls, durable deduplication, and per-request failure isolation. Session-write
errors do not kill the worker; unsafe request-log failures visibly disable it.
Interrupted requests are not automatically replayed after restart.

The Telegram frontend now supports owner-only private chats, long polling,
`/help`, `/status`, `/cancel`, `/new`, `/compact`, and a conservative persistent reply outbox.
No existing Tau credentials, `.env`, or project extensions are loaded. Startup
has been reported working by the user; systematic live acceptance remains pending.
Offline HTTP mocks are not a live-service guarantee.

On macOS/Linux, fill one private TOML file using the
[public template](tau-personal.example.toml). From this checkout:

```bash
uv sync --dev --locked
cp -n tau-personal.example.toml tau-personal.toml
chmod 600 tau-personal.toml
# Fill telegram.token/user_id/chat_id and model.api_key/name/base_url locally.
uv run tau-personal --config tau-personal.toml --check-config
uv run tau-personal --config tau-personal.toml --allow-host-tools
```

The local file is Git-ignored and must be selected explicitly. File credentials
are not merged with environment values; `--cwd` / `--data-dir` can override its
paths. See [single-file configuration](dev-notes/bot-config-file.md). The original
explicit `TAU_PERSONAL_*` environment mode remains available without `--config`.

Start it before sending new messages: old backlog is not an execution queue.
Unknown delivery outcomes are not automatically resent or regenerated.
See the [execution plan](dev-notes/bot-vibe-coding-plan.md),
[G1 runtime notes](dev-notes/bot-g1-harness.md),
[G2 persistence notes](dev-notes/bot-g2-sessions.md),
[G3 worker notes](dev-notes/bot-g3-worker.md),
[G4 setup, protocol, safety, and verification](dev-notes/bot-g4-telegram.md), and
[G5 tool acceptance and live smoke checklist](dev-notes/bot-g5-acceptance.md).

An offline end-to-end check executes all four real tools through the Telegram
adapter and Harness, using mocked HTTP peers and disposable temporary files:

```bash
uv run pytest tests/test_personal_delivery.py
```

This validates execution, cancellation and restart/delivery deduplication, not
real-service credentials or model behavior. Live acceptance remains pending.

Implementation is grouped into `application/` (CLI/config), `runtime/`
(Harness/requests/conversations), `persistence/` (session journal), and
`channels/telegram/` (platform adapter and inbox/outbox). Public package exports
and CLI commands stay stable; see the [layout and import map](dev-notes/bot-code-layout.md).
[C1 context budgeting](dev-notes/bot-c1-context-budget.md) now reuses Tau's rough
character/token estimates, checks every Provider call, and reports usage in `/status`.
[Model information](dev-notes/bot-model-capabilities.md) resolves capacity in this order:
explicit `model.context_window_tokens` → startup endpoint capability → exact bundled
provider/endpoint/model match → unknown. Custom gateways are not matched by model name
alone; `model.catalog_provider` is an explicit, unverified catalog mapping.
`/status` shows total window, source, output reserve and input budget without a new query.
Set `model.discover_limits = false` to disable the optional startup metadata request.
`uv run tau-personal --list-models --provider openai` lists the shared bundled catalog
offline, without credentials. Model metadata does not enable image/reasoning support;
`model.max_output_tokens` and the original character guard are not automatically raised.
Authoritative history is never deleted. [C2.1 projection foundations](dev-notes/bot-c21-context-projection.md)
now support SDK-only publication of explicitly supplied summary text with restart-safe checkpoints;
full history and cache accounting stay intact. [C2.2a summary generation](dev-notes/bot-c22a-summary-generation.md)
adds a bounded one-shot SDK `compact()` call with tool-free material and durable attempt usage.
[C2.2b Telegram `/compact`](dev-notes/bot-c22b-telegram-compact.md) queues the manual operation
through the same Worker as ordinary prompts. [Exception-aware compaction](dev-notes/bot-exception-aware-compaction.md)
now permits stable older failed/cancelled/truncated spans with paired tool history,
preserving deterministic exception evidence, originals and versioned replay.
The latest user span stays verbatim; unknown side effects are never automatically replayed.
`/cancel` cancels the active operation without clearing the queue; results show counts, never the summary text.
Expected compaction refusals report a fixed reason and whether the summary flow was
not started, started, or received a response; they are not generic unknown HTTP failures.
Restarted status-only deduplication does not invent lost reason or usage details. Failed/unpublished summaries
may still consume tokens. Automatic compaction is not enabled. The [next-stage policy](dev-notes/bot-next-vibe-coding-policy.md)
keeps automatic/background compaction as a separate future slice.
[`/status` cache usage](dev-notes/bot-cache-usage.md) separately reports the latest
response and session-known totals, distinguishing explicit zeros from missing data.
Hit rates use only records with sufficient reported input/cache information;
old history is not rewritten and status queries do not call the model.
[D1 failure diagnostics](dev-notes/bot-d1-safe-diagnostics.md) now add stable request
IDs, safe categories, last-confirmed stages and structured HTTP codes to failure
replies/status. Raw error bodies are not forwarded; retry and replay policies stay unchanged.

## Install

Tau is published on PyPI as `tau-ai` and installs a `tau` command.
It requires Python 3.12 or newer. The recommended installers use
[`uv`](https://docs.astral.sh/uv/) and install it first when necessary.

macOS and Linux:

```bash
curl -LsSf https://twotimespi.dev/install.sh | sh
```

Windows PowerShell:

```powershell
irm https://twotimespi.dev/install.ps1 | iex
```

The installers do not use `sudo`. They announce before installing `uv`, install
Tau in an isolated tool environment, verify `tau --version`, and report if a
shell restart is needed. You can [inspect the shell installer](https://twotimespi.dev/install.sh)
or [PowerShell installer](https://twotimespi.dev/install.ps1) before running it.

Already have a package manager? Install Tau directly:

```bash
uv tool install tau-ai
# or
pipx install tau-ai
# or
python -m pip install tau-ai
```

Then check it worked:

```bash
tau --version
```

Tau is also available on [conda-forge](https://conda-forge.org), and can be installed using [pixi](https://pixi.prefix.dev/latest/#installation):

```bash
pixi global install tau-ai
```

Upgrade a normal installation with:

```bash
tau update
```

For local development:

```bash
git clone https://github.com/huggingface/tau.git
cd tau
uv sync --dev
uv run tau --version
```

To make the checkout-backed command available globally, install it as an
editable tool:

```bash
uv tool install --editable --force .
```

Run that command again after `git pull`. Editable installs expose source-code
changes immediately, but the tool environment's package metadata, dependencies,
and entry points are only refreshed when uv reinstalls the tool. Without the
refresh, `tau --version` can still show the version from the previous install.

## Quickstart

Run Tau from the project you want it to work on:

```bash
cd my-project
tau
```

Then type a request and press **Enter**:

```text
explain what this project does
```

One-shot print mode is useful for scripts and quick prompts:

```bash
tau -p "summarize the architecture"
tau --cwd /path/to/project -p "find the CLI entry point"
```

Tau needs a model provider. Start Tau and connect one with `/login`:

```bash
tau
```

```text
/login
/login openai
/login openai-codex
/model
```

Tau ships with support for OpenAI, Anthropic, OpenAI Codex subscription auth,
OpenRouter, Hugging Face, and custom OpenAI-compatible endpoints, including local
models. See the [providers guide](https://twotimespi.dev/guides/providers-and-models/).

The built-in catalog lives in `src/tau_coding/data/catalog.toml`; add your own
providers and models by dropping a `~/.tau/catalog.toml` with the same schema —
no code changes required.

## What Tau can do

- Interactive Textual TUI and non-interactive print mode.
- Built-in coding tools: `read`, `write`, `edit`, and `bash`.
- Durable JSONL sessions under `~/.tau/sessions/` with resume and branching.
- Slash commands for login, model selection, sessions, compaction, export, theme,
  and more.
- Project instructions from `AGENTS.md`, `.tau/`, and `.agents/` resources.
- User skills, prompt templates, and custom TUI themes.
- Context accounting, manual compaction, and optional automatic compaction.
- Provider-neutral event rendering for Rich, plain text, JSON, transcripts, and
  custom frontends.

## Philosophy

Tau follows a few rules:

- **Small layers beat magic.** Each package has one job and can be read alone.
- **Events are the contract.** Providers, renderers, the TUI, and custom
  frontends meet at a typed event stream.
- **The core stays portable.** The reusable harness does not depend on the CLI,
  Textual, Rich, or Tau's file layout.
- **Tools are ordinary typed functions.** A tool is a schema plus an async
  executor returning a structured result.
- **Sessions are durable and inspectable.** History is append-only JSONL; active
  context can be compacted without rewriting the record.
- **Documentation follows implementation.** The public docs explain the result;
  `dev-notes/` preserves the phase-by-phase build journal.

## Use Tau as a library

```python
from tau_agent import AgentHarness, AgentHarnessConfig

harness = AgentHarness(
    AgentHarnessConfig(
        provider=provider,
        model="my-model",
        system="You are a helpful coding agent.",
        tools=tools,
    )
)

async for event in harness.prompt("Explain this package"):
    print(event)
```

Because the harness emits events instead of rendering UI directly, the same core
can drive the built-in TUI, print mode, or a frontend you build yourself.

## Development

See [CONTRIBUTING.md](CONTRIBUTING.md) for project philosophy, layer boundaries, testing expectations, and pull request guidelines.

```bash
uv sync --dev
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv run mypy
```

Run Tau from the checkout:

```bash
uv run tau
uv run tau -p "explain this repo"
```

Run the Astro documentation site (Node 22.12+):

```bash
cd website
npm ci
npm run dev
```

Open <http://localhost:4321/>. Build with `npm run build`, then
`npm run preview` to test Pagefind search. Run `npm run check`,
`npm run format:check`, and `npm test` (after building) for website checks.

## Documentation

User docs are published at <https://twotimespi.dev/> and live in
`website/content/`.

Useful entry points:

- [What is Tau?](https://twotimespi.dev/what-is-tau/)
- [Quickstart](https://twotimespi.dev/quickstart/)
- [Core concepts](https://twotimespi.dev/concepts/)
- [Architecture overview](https://twotimespi.dev/internals/architecture/)
- [The agent loop & events](https://twotimespi.dev/internals/agent-loop/)
- [CLI reference](https://twotimespi.dev/reference/cli/)

Tau is under active development. The implementation roadmap is tracked in
[GitHub issue #1](https://github.com/huggingface/tau/issues/1).

## License

Tau is released under the [MIT License](LICENSE).
