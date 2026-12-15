"""Thin public-API owner of a native Tau coding session, not another agent runtime."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from tau_agent.events import MessageEndEvent, MessageUpdateEvent
from tau_agent.messages import AssistantMessage
from tau_agent.provider import ModelProvider
from tau_agent.provider_events import TextDeltaEvent
from tau_agent.session import JsonlSessionStorage
from tau_coding.events import CodingSessionEvent
from tau_coding.extensions.api import NullUiBridge
from tau_coding.paths import TauPaths
from tau_coding.provider_config import OpenAICompatibleProviderConfig, ProviderSettings
from tau_coding.resources import TauResourcePaths
from tau_coding.session import CodingSession, CodingSessionConfig
from tau_coding.session_manager import SessionManager, validate_session_id
from tau_coding.session_preparation import PreparedCodingSession, prepare_coding_session
from tau_personal.alwayson.parking import ParkedOutcome
from tau_personal.memory import MemoryConfig
from tau_personal.runtime.alwayson_environment import (
    AlwaysOnBinding,
    binding_environment,
    require_run,
)
from tau_personal.runtime.approvals_runtime import ApprovalRuntime, approval_environment
from tau_personal.runtime.diagnostics import (
    Diagnostic,
    Reason,
    SafeFailure,
    Stage,
    model_diagnostic,
)
from tau_personal.runtime.mcp_environment import McpBinding, mcp_environment
from tau_personal.runtime.memory_consolidation import ConsolidationClient, ConsolidationOwner
from tau_personal.runtime.memory_gate import GateClient
from tau_personal.runtime.memory_recall import user_turn
from tau_personal.runtime.memory_runtime import MemoryBinding, MemoryRuntime, memory_environment
from tau_personal.runtime.progress import Progress, native_progress
from tau_personal.runtime.session_preview import PREVIEW_PREFIX, local_preview_title
from tau_personal.runtime.timezones import parse_zone

Operation = Literal["prompt", "compact", "new", "resume"]
Profile = Literal["personal", "coding"]
_PERSONAL_ROOT = Path(__file__).resolve().parents[1]
_PERSONAL_MCP_ENTRY = _PERSONAL_ROOT / "extensions" / "mcp_tools.py"


class PersonalResourceError(ValueError):
    def __init__(self, field: str) -> None:
        self.field = field
        super().__init__(f"Personal profile disallows {field}")


def personal_extension_paths(
    *,
    trust_project: bool,
    project_extensions_enabled: bool,
    skills_enabled: bool,
    extensions_enabled: bool,
    extension_paths: tuple[Path, ...],
) -> tuple[Path, ...]:
    """Validate the explicit resource policy for TOML and direct SDK callers."""
    for field, value in (
        ("resources.trust_project", trust_project),
        ("resources.project_extensions_enabled", project_extensions_enabled),
        ("resources.skills_enabled", skills_enabled),
    ):
        if value is not False:
            raise PersonalResourceError(field)
    field = "resources.extension_paths"
    if type(extensions_enabled) is not bool:
        raise PersonalResourceError("resources.extensions_enabled")
    if not extensions_enabled and not extension_paths:
        return ()
    if not extensions_enabled or not extension_paths:
        raise PersonalResourceError(field)
    try:
        official = _PERSONAL_MCP_ENTRY.resolve(strict=True)
        valid = official.is_file() and all(
            isinstance(path, Path) and path.resolve(strict=True) == official
            for path in extension_paths
        )
    except (OSError, RuntimeError, ValueError):
        raise PersonalResourceError(field) from None
    if not valid:
        raise PersonalResourceError(field)
    # Store the verified canonical target, not the caller's potentially mutable alias.
    return (official,)


@dataclass(frozen=True, slots=True)
class HostSettings:
    cwd: Path
    data_dir: Path
    model: str
    context_window_tokens: int
    max_output_tokens: int = 16384
    trust_project: bool = False
    skills_enabled: bool = False
    extensions_enabled: bool = False
    extension_paths: tuple[Path, ...] = ()
    project_extensions_enabled: bool = False
    auto_compact_enabled: bool = False
    alwayson_enabled: bool = False
    alwayson_timezone: str | None = None
    memory: MemoryConfig | None = None
    passive_web: bool = False
    profile: Profile = "coding"  # Preserve direct SDK callers; Telegram TOML requires selection.
    turn_timeout_seconds: int = 180

    @property
    def tau_paths(self) -> TauPaths:
        return TauPaths(home=self.data_dir / "tau", agents_home=self.data_dir / "agents")

    @property
    def headless_mcp_enabled(self) -> bool:
        if not self.extensions_enabled or not self.extension_paths:
            return False
        try:
            official = _PERSONAL_MCP_ENTRY.resolve(strict=True)
            return any(path.resolve() == official for path in self.extension_paths)
        except (OSError, RuntimeError, ValueError):
            return False

    def __post_init__(self) -> None:
        if self.profile not in ("personal", "coding"):
            raise ValueError("Invalid runtime.profile")
        if type(self.turn_timeout_seconds) is not int or not 1 <= self.turn_timeout_seconds <= 3600:
            raise ValueError("Invalid runtime.turn_timeout_seconds")
        if (
            type(self.passive_web) is not bool
            or self.passive_web
            and (
                self.profile == "personal"
                or self.alwayson_enabled
                or self.skills_enabled
                or self.extensions_enabled
                or self.auto_compact_enabled
                or self.trust_project
                or self.memory is not None
            )
        ):
            raise ValueError("Invalid passive Web profile")
        if self.profile == "personal":
            paths = personal_extension_paths(
                trust_project=self.trust_project,
                project_extensions_enabled=self.project_extensions_enabled,
                skills_enabled=self.skills_enabled,
                extensions_enabled=self.extensions_enabled,
                extension_paths=self.extension_paths,
            )
            object.__setattr__(self, "extension_paths", paths)
        if type(self.alwayson_enabled) is not bool:
            raise ValueError("Invalid always-on switch")
        if self.alwayson_timezone is not None:
            parse_zone(self.alwayson_timezone)
        if not self.cwd.is_dir() or not self.model.strip():
            raise ValueError("Invalid coding-session settings")
        if (
            type(self.context_window_tokens) is not int
            or type(self.max_output_tokens) is not int
            or not 0 < self.max_output_tokens < self.context_window_tokens
        ):
            raise ValueError("Invalid explicit model budget")
        if self.memory is not None:
            if not self.memory.enabled or self.memory.scope.workspace != self.cwd.resolve():
                raise ValueError("Invalid memory scope or switch")
            root = self.memory.root
            if root.is_relative_to(self.cwd.resolve()) or self.cwd.resolve().is_relative_to(root):
                raise ValueError("Memory must be outside workspace")
        if self.extension_paths and not self.extensions_enabled:
            raise ValueError("Explicit extensions require opt-in")
        if self.project_extensions_enabled and not (self.extensions_enabled and self.trust_project):
            raise ValueError("Project extensions require explicit trust and opt-in")


@dataclass(frozen=True, slots=True)
class RunResult:
    ok: bool
    text: str
    diagnostic: Diagnostic | None = None
    empty_reply: bool = False
    parked: ParkedOutcome | None = None


class CodingSessionHost:
    """Borrow a provider; native SessionManager/Storage remain history owners."""

    def __init__(
        self,
        settings: HostSettings,
        provider: ModelProvider,
        *,
        alwayson: AlwaysOnBinding | None = None,
        memory: MemoryRuntime | None = None,
        gate: GateClient | None = None,
        consolidator: ConsolidationClient | None = None,
        allow_consolidation: bool = False,
        approvals: ApprovalRuntime | None = None,
    ) -> None:
        if settings.alwayson_enabled and (alwayson is None or not alwayson.active):
            raise SafeFailure(Diagnostic(Stage.SESSION, Reason.CONDITION))
        self.alwayson = alwayson if settings.alwayson_enabled else None
        self.approvals = approvals
        if approvals is not None:
            approvals.validate_settings(settings)
            if self.alwayson is None or self.alwayson.store is not approvals.store:
                raise SafeFailure(Diagnostic(Stage.SESSION, Reason.RESOURCE))
        if memory is not None and memory.config != settings.memory:
            raise SafeFailure(Diagnostic(Stage.SESSION, Reason.BINDING))
        self.memory = memory or (MemoryRuntime(settings.memory) if settings.memory else None)
        self._owns_memory = memory is None and self.memory is not None
        if (
            settings.memory
            and settings.memory.auto_recall
            and settings.memory.gate_enabled
            and (gate is None or gate.model != settings.model)
        ):
            raise SafeFailure(Diagnostic(Stage.MEMORY, Reason.RESOURCE))
        if (
            settings.memory
            and settings.memory.consolidation_enabled
            and (
                allow_consolidation is not True
                or consolidator is None
                or consolidator.model != settings.model
            )
        ):
            raise SafeFailure(Diagnostic(Stage.MEMORY, Reason.RESOURCE))
        self.consolidator = consolidator
        self.consolidations: dict[str, ConsolidationOwner] = {}
        self.gate = gate
        self.settings = settings
        self.provider = provider
        self.paths = settings.tau_paths
        self.manager = SessionManager(self.paths)
        self.session: CodingSession
        self._mcp: tuple[CodingSession, McpBinding] | None = None
        self._lock = asyncio.Lock()
        self._closed = False
        self.preview_warnings = 0

    @classmethod
    async def open(
        cls,
        settings: HostSettings,
        provider: ModelProvider,
        *,
        session_id: str | None = None,
        fresh: bool = False,
        alwayson: AlwaysOnBinding | None = None,
        memory: MemoryRuntime | None = None,
        gate: GateClient | None = None,
        consolidator: ConsolidationClient | None = None,
        allow_consolidation: bool = False,
        approvals: ApprovalRuntime | None = None,
    ) -> CodingSessionHost:
        if fresh and session_id is not None:
            raise ValueError("Fresh session cannot select an existing identifier")
        host = cls(
            settings,
            provider,
            alwayson=alwayson,
            memory=memory,
            gate=gate,
            consolidator=consolidator,
            allow_consolidation=allow_consolidation,
            approvals=approvals,
        )
        try:
            if host.memory is not None:
                await host.memory.start()
            host.session = await host._prepare(fresh=fresh, session_id=session_id)
            return host
        except BaseException:
            if host._owns_memory and host.memory is not None:
                await host.memory.aclose()
            raise

    async def _prepare(self, *, fresh: bool, session_id: str | None = None) -> CodingSession:
        settings = self.settings
        personal = settings.profile == "personal" and self.approvals is None
        custom_prompt = None
        if settings.passive_web:
            custom_prompt = (_PERSONAL_ROOT / "prompts" / "web_agent.md").read_text(
                encoding="utf-8"
            )
        elif personal:
            custom_prompt = (_PERSONAL_ROOT / "prompts" / "personal_agent.md").read_text(
                encoding="utf-8"
            )
            if not custom_prompt.strip():
                raise SafeFailure(Diagnostic(Stage.SESSION, Reason.RESOURCE))
        archived = False
        if session_id is not None:
            record = self.manager.get_session(session_id, cwd=settings.cwd)
            if record is None:
                record = next(
                    (
                        r
                        for r in self.manager.list_archived_sessions(cwd=settings.cwd)
                        if r.id == session_id
                    ),
                    None,
                )
                archived = record is not None
            if record is None or record.cwd.resolve() != settings.cwd.resolve():
                raise SafeFailure(Diagnostic(Stage.SESSION, Reason.SESSION_TARGET))
        else:
            record = None if fresh else self.manager.latest_session_for_cwd(settings.cwd)
        created = record is None
        if record is None:
            record = self.manager.prepare_session(
                cwd=settings.cwd, model=settings.model, provider_name="personal", title="Telegram"
            )
        elif (
            record.cwd.resolve() != settings.cwd.resolve()
            or not record.path.resolve().is_relative_to(self.paths.sessions_dir.resolve())
        ):
            raise SafeFailure(Diagnostic(Stage.SESSION, Reason.SESSION_TARGET))
        else:
            try:
                validate_session_id(record.id)
            except ValueError:
                raise SafeFailure(Diagnostic(Stage.SESSION, Reason.SESSION_TARGET)) from None
            expected = self.paths.project_session_dir(settings.cwd) / f"{record.id}.jsonl"
            if record.path.is_symlink() or record.path.resolve() != expected.resolve():
                raise SafeFailure(Diagnostic(Stage.SESSION, Reason.SESSION_TARGET))
            if not record.path.is_file():
                raise SafeFailure(Diagnostic(Stage.SESSION, Reason.MISSING_SESSION))
        metadata = OpenAICompatibleProviderConfig(
            name="personal",
            models=(settings.model,),
            default_model=settings.model,
            context_windows={settings.model: settings.context_window_tokens},
            max_retries=0,
        )
        managed: list[Path] = []
        if settings.alwayson_enabled:
            managed.append(Path(__file__).parents[1] / "extensions" / "alwayson_tools.py")
        if settings.memory is not None:
            managed.append(Path(__file__).parents[1] / "extensions" / "memory_tools.py")
        if self.approvals is not None:
            managed.append(Path(__file__).parents[1] / "extensions" / "approvals_tools.py")
        extra_paths = tuple(dict.fromkeys((*managed, *settings.extension_paths)))
        allowed: set[str] = set()
        if settings.alwayson_enabled:
            allowed.update({"schedule_task", "list_waiting", "cancel_waiting"})
        if settings.memory is not None:
            allowed.update({"memory_save", "memory_manage", "memory_add_rule"})
        if personal and settings.extension_paths:
            allowed.add("mcp")
        owner = (
            ConsolidationOwner(self.memory, self.consolidator)
            if self.memory is not None
            and settings.memory is not None
            and settings.memory.consolidation_enabled
            and self.consolidator is not None
            and not settings.alwayson_enabled
            else None
        )
        config = CodingSessionConfig(
            provider=self.provider,
            model=settings.model,
            storage=JsonlSessionStorage(record.path),
            cwd=settings.cwd,
            custom_system_prompt=custom_prompt,
            session_id=record.id,
            session_manager=self.manager,
            provider_name="personal",
            requested_model=settings.model,
            provider_settings=ProviderSettings(default_provider="personal", providers=(metadata,)),
            # A static borrowed provider needs metadata, not native credential reload.
            runtime_provider_config=None,
            owns_initial_provider=False,
            resource_paths=TauResourcePaths(
                root=self.paths.home,
                cwd=settings.cwd,
                agents_root=self.paths.agents_home,
                paths=self.paths,
            ),
            trust_override="approve" if settings.trust_project else "decline",
            trust_interactive=False,
            skills_enabled=settings.skills_enabled,
            # Explicit paths still load; personal must never scan ambient extension directories.
            extensions_enabled=settings.extensions_enabled and not personal,
            extension_paths=extra_paths,
            allowed_tool_names=(
                frozenset(allowed | self.approvals.registry.names)
                if self.approvals is not None
                else frozenset()
                if settings.passive_web
                else frozenset(allowed)
                if personal
                else None
            ),
            project_extensions_enabled=settings.project_extensions_enabled,
            auto_compact_enabled=settings.auto_compact_enabled,
        )
        mcp = McpBinding() if settings.headless_mcp_enabled else None
        with mcp_environment(mcp):
            prepared = (
                await self._prepare_native(config, consolidation=owner)
                if owner
                else await self._prepare_native(config)
            )
        try:
            session = await prepared.adopt()
        except BaseException:
            await prepared.abort()
            raise
        try:
            if personal and {tool.name for tool in session.tools} != allowed:
                raise SafeFailure(Diagnostic(Stage.SESSION, Reason.RESOURCE))
            if self.approvals is not None and (
                session.resource_diagnostics
                or not self.approvals.registry.names <= {tool.name for tool in session.tools}
                or not {tool.name for tool in session.tools}
                <= allowed | self.approvals.registry.names
            ):
                raise SafeFailure(Diagnostic(Stage.SESSION, Reason.RESOURCE))
            if settings.alwayson_enabled and not {
                "schedule_task",
                "list_waiting",
                "cancel_waiting",
            } <= {tool.name for tool in session.tools}:
                raise SafeFailure(Diagnostic(Stage.SESSION, Reason.RESOURCE))
            if settings.memory is not None and not {
                "memory_save",
                "memory_manage",
                "memory_add_rule",
            } <= {tool.name for tool in session.tools}:
                raise SafeFailure(Diagnostic(Stage.SESSION, Reason.RESOURCE))
            if created:
                self.manager.index_session(record)
            if archived and not self.manager.unarchive_session(record.id):
                raise SafeFailure(Diagnostic(Stage.SESSION, Reason.SESSION_TARGET))
            # Preserve user/native titles; only untitled sessions need a non-model fallback.
            if not record.title:
                await session.set_session_name("Telegram")
            session.extension_runtime.set_ui_bridge(NullUiBridge())
            if owner is not None:
                await owner.attach(session)
                self.consolidations[record.id] = owner
            await session.emit_pending_session_start()
            await self._refresh_preview(session)
        except BaseException:
            await session.aclose()
            raise
        self._mcp = (session, mcp) if mcp is not None else None
        return session

    @property
    def mcp_binding(self) -> McpBinding | None:
        if self._closed or self._mcp is None or self._mcp[0] is not self.session:
            return None
        return self._mcp[1]

    async def _prepare_native(
        self, config: CodingSessionConfig, *, consolidation: ConsolidationOwner | None = None
    ) -> PreparedCodingSession:
        memory_binding = (
            MemoryBinding(
                self.memory,
                await self.memory.call(lambda service: service.rules_text()),
                self.gate,
                consolidation,
            )
            if self.memory is not None
            else None
        )
        with (
            binding_environment(self.alwayson),
            memory_environment(memory_binding),
            approval_environment(self.approvals),
        ):
            return await prepare_coding_session(config)

    async def _refresh_preview(self, session: CodingSession) -> None:
        try:
            title = session.session_title
            if title not in {None, "Telegram"} and not (title or "").startswith(PREVIEW_PREFIX):
                return
            preview = local_preview_title(session.state)
            if preview is not None and preview != title:
                await session.set_session_name(preview)
        except Exception:
            # Native title/index metadata is auxiliary; do not fail or retry a completed task.
            self.preview_warnings += 1

    async def execute(
        self,
        operation: Operation,
        text: str = "",
        *,
        on_progress: Callable[[Progress], None] | None = None,
        on_text: Callable[[str], None] | None = None,
    ) -> RunResult:
        if self.approvals is None:
            return await self._execute_native(
                operation, text, on_progress=on_progress, on_text=on_text
            )
        assert self.alwayson is not None
        if self.session.resource_diagnostics or any(
            tool.parameters != self.approvals.registry.tool(tool.name).parameters
            for tool in self.session.tools
            if tool.name in self.approvals.registry.names
        ):
            return RunResult(False, "审批 profile 的资源/工具登记不一致；未调用模型。")
        lease = require_run(self.alwayson)
        if (
            lease.route is None
            or self.approvals.store.db.execute(
                "SELECT 1 FROM approval_slots WHERE conversation_id=?",
                (lease.route.conversation_id,),
            ).fetchone()
        ):
            return RunResult(False, "请先解决当前会话的主人审批；未切换或调用模型。")
        with self.approvals.turn(self.session, self.alwayson) as turn:
            try:
                result = await self._execute_native(
                    operation, text, on_progress=on_progress, on_text=on_text
                )
            except BaseException:
                outcome = await self.approvals.settle_drained(turn)
                if outcome is not None:
                    return RunResult(True, "", empty_reply=True, parked=outcome)
                raise
            outcome = await self.approvals.settle_drained(turn)
            return RunResult(True, "", empty_reply=True, parked=outcome) if outcome else result

    async def _execute_native(
        self,
        operation: Operation,
        text: str = "",
        *,
        on_progress: Callable[[Progress], None] | None = None,
        on_text: Callable[[str], None] | None = None,
    ) -> RunResult:
        if self._closed or self._lock.locked():
            raise RuntimeError("CodingSession owner is closed or busy")
        async with self._lock:
            if operation == "resume":
                if self.session.session_id == text:
                    return RunResult(True, "已经在该会话，无需重复切换。")
                try:
                    candidate = await self._prepare(fresh=False, session_id=text)
                except SafeFailure as error:
                    if error.diagnostic.reason in {Reason.SESSION_TARGET, Reason.MISSING_SESSION}:
                        return RunResult(False, "未切换，会话保持不变。", error.diagnostic)
                    raise
                previous, self.session = self.session, candidate
                await previous.aclose()
                self.consolidations.pop(previous.session_id or "", None)
                return RunResult(True, "已恢复所选原生会话；未重新运行历史模型/工具。")
            if operation == "new":
                candidate = await self._prepare(fresh=True)
                previous, self.session = self.session, candidate
                await previous.aclose()
                self.consolidations.pop(previous.session_id or "", None)
                return RunResult(True, "已建立新会话；原生旧会话仍保留。")
            if operation == "compact":
                try:
                    result = await self.session.compact_detailed()
                except ValueError:
                    return RunResult(
                        False,
                        "未压缩：原生压缩未满足条件；未转发错误正文。可能已有摘要用量。",
                        Diagnostic(Stage.COMPACTION, Reason.CONDITION),
                    )
                await self.request_consolidation()
                return RunResult(
                    True,
                    f"压缩完成：替换 {result.replaced_entry_count} 条上下文；"
                    f"token 估算 {result.tokens_before} → {result.estimated_tokens_after}。"
                    "原始会话保留；摘要正文不回显。",
                )
            if operation != "prompt" or not text.strip() or len(text) > 16000:
                raise ValueError("Invalid frontend request")
            if text.split(maxsplit=1)[0] == "/skill:development-workflow" and not any(
                skill.name == "development-workflow" for skill in self.session.skills
            ):
                return RunResult(
                    False,
                    "请先离线安装开发流 Skill，开启 resources.skills_enabled 并重启。",
                    Diagnostic(Stage.SESSION, Reason.SKILL),
                )
            last: AssistantMessage | None = None
            # Native prompt is an async generator, annotated upstream as AsyncIterator.
            events = cast(AsyncGenerator[CodingSessionEvent, None], self.session.prompt(text))
            # Active-mode input may be a platform template/merged event, not raw
            # human text. Until its ingress supplies provenance, skip auto recall.
            owner = self.consolidations.get(self.session.session_id or "")
            admission = None
            if owner is not None and not text.lstrip().startswith("/"):
                with suppress(Exception):
                    admission = await owner.admit_turn(text)
            completed = False
            try:
                with user_turn(
                    text if not self.settings.alwayson_enabled else None,
                    session_id=self.session.session_id,
                    scope_key=self.memory.config.scope.key if self.memory else None,
                ):
                    async with aclosing(events) as stream:
                        async for event in stream:
                            if (
                                on_text is not None
                                and isinstance(event, MessageUpdateEvent)
                                and isinstance(event.assistant_message_event, TextDeltaEvent)
                            ):
                                on_text(event.assistant_message_event.delta)
                            progress = native_progress(event)
                            if on_progress is not None and progress is not None:
                                on_progress(progress)
                            if isinstance(event, MessageEndEvent) and isinstance(
                                event.message, AssistantMessage
                            ):
                                last = event.message
                completed = last is not None and last.stop_reason == "stop"
            finally:
                if owner is not None and admission is not None:
                    with suppress(Exception):
                        await owner.finish_turn(admission, ok=completed)
            await self._refresh_preview(self.session)
            if last is None:
                return RunResult(
                    True, "请求已由原生输入流程处理；无最终文本回复。", empty_reply=True
                )
            if last.stop_reason != "stop":
                diagnostic = model_diagnostic(last)
                return RunResult(False, "模型未产生正常最终回答。", diagnostic)
            return RunResult(
                True, last.text or "模型未返回可显示的文本。", empty_reply=not last.text
            )

    async def request_consolidation(self) -> str:
        owner = self.consolidations.get(self.session.session_id or "")
        if owner is None:
            return "自动巩固未启用或无可信用户来源；未调用蒸馏模型。"
        status = await owner.request(force=True)
        return "巩固请求状态：" + status + "。异步结果见 /memory stats；未知或失败批次不自动重跑。"

    def cancel(self) -> None:
        self.session.cancel()

    def status_text(self) -> str:
        session = self.session
        usage, stats = session.context_usage, session.session_stats
        source = (
            "显式配置"
            if session.context_window_source == "configured catalog"
            else "原生 Provider 声明"
        )
        return (
            f"后端：Tau CodingSession；窗口 {session.context_window_tokens} tokens"
            f"（{source}）；输出设置 {self.settings.max_output_tokens}。\n"
            f"原生上下文估算 {usage.total_tokens} tokens；投影 {len(session.messages)} 条；"
            f"原生条目 {len(session.state.entries)}。\n"
            f"原生统计：输入 {stats.input_tokens} / 输出 {stats.output_tokens}；"
            f"缓存读 {stats.cached_input_tokens} / 写 {stats.cache_write_tokens}。"
            "原生数值不区分所有未上报/零值，不是完整账单。\n"
            f"Skills {len(session.skills)}；扩展 {len(session.extension_names)}；"
            f"资源诊断 {len(session.resource_diagnostics)}；"
            f"本地概览更新警告 {self.preview_warnings}。"
        )

    async def aclose(self) -> None:
        if self._lock.locked():
            raise RuntimeError("Drain the owner task before closing CodingSession")
        if not self._closed:
            self._closed = True
            self._mcp = None  # The extension revokes and drains its own binding before closing.
            try:
                await self.session.aclose()
            finally:
                try:
                    for owner in tuple(self.consolidations.values()):
                        await owner.aclose()
                    self.consolidations.clear()
                finally:
                    if self._owns_memory and self.memory is not None:
                        await self.memory.aclose()
