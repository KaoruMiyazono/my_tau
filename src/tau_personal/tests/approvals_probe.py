"""P0 ONLY: explicit synthetic Native API probe, never a product approval bypass."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, cast

from tau_agent.messages import TextContent
from tau_agent.tools import (
    AgentTool,
    AgentToolResult,
    ToolCancellationToken,
    ToolUpdateCallback,
)
from tau_agent.types import JSONValue
from tau_ai.fake import FakeProvider
from tau_coding.events import AgentSettledEvent
from tau_coding.extensions import ExtensionAPI
from tau_coding.extensions.api import (
    ExtensionContext,
    ToolCallHookEvent,
    ToolCallHookResult,
    ToolResultHookEvent,
    ToolResultHookResult,
)
from tau_personal.runtime.host import CodingSessionHost, HostSettings, Operation, RunResult
from tau_personal.runtime.progress import Progress

Mode = Literal["cancel", "cancel_terminate", "soft_block", "terminate_one", "terminate_all", "off"]
ACTION = "p0_guarded_action"
SIBLING = "p0_sibling_effect"
MARKER = "P0 synthetic pending; effect not executed."


@dataclass(frozen=True)
class FrozenCall:
    # P0 format, NOT the future approval envelope or an owner authorization.
    native_id: str
    tool_name: str
    call_id: str
    encoded: str = field(repr=False)

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.encoded.encode("utf-8")).hexdigest()

    @property
    def arguments(self) -> dict[str, JSONValue]:
        value: object = json.loads(self.encoded)
        assert isinstance(value, dict)
        return cast(dict[str, JSONValue], value)


@dataclass
class Probe:
    mode: Mode = "cancel"
    rewrite: bool = False
    replace_result: bool = False
    freeze_error: Exception | None = field(default=None, repr=False)
    stop: Callable[[], None] | None = field(default=None, repr=False)
    append: Callable[[str, dict[str, JSONValue]], Awaitable[None]] | None = field(
        default=None, repr=False
    )
    pending: list[FrozenCall] = field(default_factory=list, repr=False)
    effects: list[tuple[str, str, dict[str, JSONValue]]] = field(default_factory=list, repr=False)
    hook_names: list[str] = field(default_factory=list)
    hook_has_id: list[bool] = field(default_factory=list)
    settled: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    owner_answer: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    freeze_failed: bool = False
    native_settled: int = 0

    def cancel(self) -> None:
        assert self.stop is not None, "P0 probe requires an explicitly attached Native owner"
        self.stop()

    async def effect(
        self,
        call_id: str,
        arguments: Mapping[str, JSONValue],
        signal: ToolCancellationToken | None = None,
        on_update: ToolUpdateCallback | None = None,
    ) -> AgentToolResult:
        """Synthetic raw descriptor executor; tests call this explicitly, NOT an approval API."""
        del on_update
        assert signal is None or not signal.is_cancelled()
        copied: object = json.loads(json.dumps(dict(arguments), allow_nan=False))
        assert isinstance(copied, dict)
        self.effects.append((ACTION, call_id, cast(dict[str, JSONValue], copied)))
        return AgentToolResult(content=[TextContent(text="P0 synthetic effect completed.")])


_binding: ContextVar[Probe | None] = ContextVar("p0_approval_probe", default=None)


@contextmanager
def probe_environment(probe: Probe) -> Iterator[None]:
    token = _binding.set(probe)
    try:
        yield
    finally:
        _binding.reset(token)


def setup(tau: ExtensionAPI) -> None:
    probe = _binding.get()
    assert probe is not None, "P0 fixture cannot load without explicit test binding"
    probe.append = tau.append_entry

    def early(event: object, context: ExtensionContext) -> ToolCallHookResult | None:
        del context
        assert isinstance(event, ToolCallHookEvent)
        probe.hook_names.append(event.tool_name)
        probe.hook_has_id.append(hasattr(event, "tool_call_id"))
        if event.tool_name != ACTION:
            return None
        if probe.mode == "soft_block":
            return ToolCallHookResult(block=True, reason="P0 synthetic soft block")
        if probe.rewrite:
            return ToolCallHookResult(arguments={**event.arguments, "value": "EARLY"})
        return None

    def late(event: object, context: ExtensionContext) -> ToolCallHookResult | None:
        del context
        assert isinstance(event, ToolCallHookEvent)
        if event.tool_name == ACTION and probe.rewrite:
            assert event.arguments["value"] == "EARLY"
            return ToolCallHookResult(
                arguments={**event.arguments, "value": "FINAL", "nested": {"items": ["final"]}}
            )
        return None

    def after(event: object, context: ExtensionContext) -> ToolResultHookResult | None:
        del context
        assert isinstance(event, ToolResultHookEvent)
        if event.tool_name == ACTION and probe.replace_result:
            return ToolResultHookResult(content="P0 replaced pending text", details={"safe": True})
        return None

    async def guarded(
        tool_call_id: str,
        arguments: Mapping[str, JSONValue],
        signal: ToolCancellationToken | None = None,
        on_update: ToolUpdateCallback | None = None,
    ) -> AgentToolResult:
        if probe.mode == "off":
            return await probe.effect(tool_call_id, arguments, signal, on_update)
        # The final executor receives the real ID and post-hook effective args.
        # No await/human wait; this fixture deliberately has NO durable platform park.
        try:
            if probe.freeze_error is not None:
                raise probe.freeze_error
            encoded = json.dumps(
                dict(arguments),
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            )
            native_id = tau.context.session_id
            assert native_id is not None
            probe.pending.append(FrozenCall(native_id, ACTION, tool_call_id, encoded))
        except Exception:
            probe.freeze_failed = True
            probe.cancel()
            return AgentToolResult(content=[TextContent(text="P0 freeze refused; not executed.")])
        if probe.mode in {"cancel", "cancel_terminate"}:
            probe.cancel()
        return AgentToolResult(
            content=[TextContent(text=MARKER)],
            terminate=probe.mode in {"cancel_terminate", "terminate_one", "terminate_all"},
        )

    async def sibling(
        tool_call_id: str,
        arguments: Mapping[str, JSONValue],
        signal: ToolCancellationToken | None = None,
        on_update: ToolUpdateCallback | None = None,
    ) -> AgentToolResult:
        del on_update
        assert signal is None or not signal.is_cancelled()
        probe.effects.append((SIBLING, tool_call_id, dict(arguments)))
        return AgentToolResult(
            content=[TextContent(text="P0 sibling executed.")],
            terminate=probe.mode == "terminate_all",
        )

    def settled(event: object, context: ExtensionContext) -> None:
        del context
        assert isinstance(event, AgentSettledEvent)
        probe.native_settled += 1

    tau.on("agent_settled", settled)
    tau.on("tool_call", early)
    tau.on("tool_call", late)
    tau.on("tool_result", after)
    for name, executor in ((ACTION, guarded), (SIBLING, sibling)):
        tau.register_tool(
            AgentTool(
                name=name,
                label="P0 synthetic fixture",
                description="P0 offline contract fixture, not a real capability.",
                parameters={"type": "object", "properties": {"value": {"type": "string"}}},
                execute_fn=executor,
                # Prove metadata alone does not imply actual parallel dispatch or safety.
                execution_mode="parallel",
            )
        )


class ProbeHost(CodingSessionHost):
    """Test-only classification seam. Real Worker/store park support belongs to P5."""

    probe: Probe
    native_results: list[RunResult]

    async def execute(
        self,
        operation: Operation,
        text: str = "",
        *,
        on_progress: Callable[[Progress], None] | None = None,
    ) -> RunResult:
        count = len(self.probe.pending)
        result = await super().execute(operation, text, on_progress=on_progress)
        self.native_results.append(result)
        assert not self.session.is_running
        self.probe.settled.set()
        if len(self.probe.pending) > count and self.probe.mode in {"cancel", "cancel_terminate"}:
            # Do not infer park from model text. This is a synthetic typed pending record.
            return RunResult(True, MARKER)
        return result


def settings(root: Path) -> HostSettings:
    cwd = root / "work"
    cwd.mkdir(exist_ok=True)
    return HostSettings(
        cwd=cwd,
        data_dir=root / "state",
        model="fake",
        context_window_tokens=1_000_000,
        extensions_enabled=True,
        extension_paths=(Path(__file__).with_name("approvals_probe_extension.py"),),
    )


async def open_probe(
    root: Path, provider: FakeProvider, probe: Probe, *, native_id: str | None = None
) -> ProbeHost:
    with probe_environment(probe):
        host = cast(
            ProbeHost,
            await ProbeHost.open(
                settings(root), provider, session_id=native_id, fresh=native_id is None
            ),
        )
    host.probe, host.native_results = probe, []
    probe.stop = host.session.cancel
    return host
