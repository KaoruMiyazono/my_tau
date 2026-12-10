"""Small frontend diagnostics: fixed labels and native structured evidence only."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from enum import StrEnum

import httpx

from tau_agent.messages import AssistantMessage
from tau_personal.alwayson.approval_models import ApprovalFailure
from tau_personal.memory.models import MemoryFailure


class Stage(StrEnum):
    CONFIG = "配置读取/校验"
    LOCK = "进程锁"
    INITIALIZE = "客户端初始化"
    IDENTITY = "Telegram 身份检查"
    WEBHOOK = "Telegram webhook 检查"
    STATE = "渠道状态库"
    MEMORY = "本地记忆"
    POLLING = "Telegram 轮询"
    DELIVERY = "Telegram 发送"
    COLLECTION = "后台腕表采集"
    SESSION = "原生会话准备/操作"
    MODEL = "模型调用"
    COMPACTION = "原生压缩"
    REQUEST = "请求执行"
    SHUTDOWN = "资源关闭"


class Reason(StrEnum):
    UNKNOWN = "原生信息不足，原因未知"
    CONDITION = "未满足原生操作条件，可能已有摘要用量"
    CONFIG = "配置结构/字段不符合新方案"
    READ = "文件不可读或不存在"
    TOML = "TOML 语法无效"
    EMPTY = "必填值为空"
    INVALID = "字段格式/类型/取值无效"
    BUDGET = "输出必须为正整数且小于显式上下文窗口"
    RESOURCE = "资源/扩展开关缺少相应许可"
    APPROVAL_NOT_READY = "审批闭环尚未就绪，不能启用"
    APPROVAL_PENDING = "存在未决或执行未知审批，不能以关闭模式启动；须先明确核对处置"
    RESOURCE_EXISTS = "同名资源已存在且内容不同，未覆盖"
    RESOURCE_PATH = "资源目标为符号链接或不受支持的位置，未写入"
    SKILL = "开发流 Skill 未安装或未启用；本次未调用模型"
    AUTH = "认证失败，检查对应凭证"
    PERMISSION = "权限或访问限制"
    RATE = "请求限流"
    NOT_FOUND = "接口或资源不存在，核对地址/模型 ID"
    UPSTREAM = "上游 HTTP 请求失败"
    CONTEXT = "结构化错误码确认上下文超限"
    OUTPUT = "模型输出截断/达到输出限制"
    CANCELLED = "操作已取消，不代表无副作用或费用"
    TIMEOUT = "操作超时，不代表无副作用或费用"
    QUERY_DATA = "本地采集数据读取失败或格式不可用，本条未调用模型"
    QUERY_TIMEOUT = "本地只读查询超时，未调用模型，读取已清理"
    QUERY_CANCELLED = "本地只读查询取消，未调用模型，不代表尚未读取文件"
    NETWORK = "网络传输异常"
    CONFLICT = "轮询冲突，检查重复 Bot 进程或 webhook"
    STORAGE = "存储操作异常，未自动重试"
    LOCKED = "另一个进程持有状态目录锁"
    PLATFORM = "当前平台不支持所需进程锁"
    WEBHOOK = "已有 webhook，未删除或替换"
    LEGACY = "检测到旧版状态，请使用独立新目录"
    BINDING = "Bot/owner/chat/cwd 绑定不同，不能混用状态目录"
    MISSING_SESSION = "已索引原生会话文件缺失，未偷偷新建替代"
    SESSION_TARGET = "会话编号不存在、已移除或不属于当前 Bot/工作目录，未切换"
    COLLECTION_PERMISSION = "采集未获得显式 --allow-collection 授权，未启动"
    COLLECTION_CHECK = "采集器预检失败或返回格式无效，未启动采集"
    COLLECTION_ROOT = "采集输出根与健康查询根不一致，未启动采集"
    COLLECTION_RAW = "当前仅允许健康结果采集，原始信号开关必须全部关闭"
    COLLECTION_EXIT = "采集子进程意外退出，停止应用且未自动重启"
    COLLECTION_CONFIG = "未启用明确的 collector 配置，不能按采集模式启动"


CONFIG_FIELDS = frozenset(
    {
        "telegram",
        "model",
        "runtime",
        "resources",
        "collector",
        "memory",
        "memory.enabled",
        "memory.root",
        "memory.owner",
        "memory.auto_recall",
        "memory.gate_enabled",
        "collector.enabled",
        "collector.entrypoint",
        "collector.config_file",
        "telegram.token",
        "telegram.user_id",
        "telegram.chat_id",
        "model.api_key",
        "model.name",
        "model.base_url",
        "model.context_window_tokens",
        "model.max_output_tokens",
        "runtime.cwd",
        "runtime.data_dir",
        "runtime.watch_data_root",
        "runtime.system_prompt_file",
        "runtime.alwayson_enabled",
        "runtime.alwayson_timezone",
        "runtime.approvals_enabled",
        "resources.extension_paths",
        "resources.trust_project",
        "resources.skills_enabled",
        "resources.extensions_enabled",
        "resources.project_extensions_enabled",
        "resources.auto_compact_enabled",
    }
)


@dataclass(frozen=True, slots=True)
class Diagnostic:
    stage: Stage
    reason: Reason
    http_status: int | None = None
    api_code: int | None = None
    field: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.stage, Stage) or not isinstance(self.reason, Reason):
            raise ValueError("Diagnostic labels must be fixed enums")
        for value, minimum in ((self.http_status, 100), (self.api_code, 400)):
            if value is not None and (type(value) is not int or not minimum <= value <= 599):
                raise ValueError("Invalid structured status")
        if self.field is not None and self.field not in CONFIG_FIELDS:
            raise ValueError("Invalid safe configuration field")

    def status_text(self) -> str:
        field = f"；字段：{self.field}" if self.field else ""
        return (
            f"阶段：{self.stage}；原因：{self.reason}{field}。\n"
            f"HTTP：{self.http_status if self.http_status is not None else '未报告'}"
            + (f"；Telegram API：{self.api_code}" if self.api_code is not None else "")
            + "。未输出原始错误正文。"
        )


class SafeFailure(RuntimeError):
    def __init__(self, diagnostic: Diagnostic) -> None:
        self.diagnostic = diagnostic
        super().__init__(diagnostic.status_text())


def status_reason(status: int | None) -> Reason:
    if status is None:
        return Reason.UNKNOWN
    return {401: Reason.AUTH, 403: Reason.PERMISSION, 404: Reason.NOT_FOUND, 429: Reason.RATE}.get(
        status, Reason.UPSTREAM if status is not None and status >= 400 else Reason.UNKNOWN
    )


def model_diagnostic(message: AssistantMessage) -> Diagnostic:
    status = None
    context = False
    for diagnostic in message.diagnostics or ():
        if diagnostic.type != "provider_error":
            continue
        details = diagnostic.details or {}
        candidate = details.get("status_code")
        if type(candidate) is int and 100 <= candidate <= 599:
            status = candidate
        event = details.get("event")
        error = event.get("error") if isinstance(event, dict) else None
        if isinstance(error, dict) and error.get("code") in (
            "context_length_exceeded",
            "context_window_exceeded",
        ):
            context = True
    reason = status_reason(status)
    if context and reason in {Reason.UNKNOWN, Reason.UPSTREAM}:
        reason = Reason.CONTEXT
    if reason == Reason.UNKNOWN:
        reason = (
            Reason.OUTPUT
            if message.stop_reason == "length"
            else Reason.CANCELLED
            if message.stop_reason == "aborted"
            else Reason.UNKNOWN
        )
    return Diagnostic(Stage.MODEL, reason, http_status=status)


def exception_diagnostic(error: BaseException, stage: Stage) -> Diagnostic:
    if isinstance(error, ApprovalFailure):
        return Diagnostic(
            stage,
            Reason.APPROVAL_PENDING
            if error.code == "unresolved"
            else Reason.APPROVAL_NOT_READY
            if error.code == "not_ready"
            else Reason.STORAGE,
        )
    if isinstance(error, MemoryFailure):
        return Diagnostic(Stage.MEMORY, Reason.STORAGE)
    if isinstance(error, SafeFailure):
        return error.diagnostic
    if isinstance(error, httpx.HTTPStatusError):
        code = error.response.status_code
        if type(code) is int and 100 <= code <= 599:
            return Diagnostic(stage, status_reason(code), http_status=code)
        return Diagnostic(stage, Reason.UNKNOWN)
    reason = (
        Reason.NETWORK
        if isinstance(error, httpx.TransportError)
        else Reason.STORAGE
        if isinstance(error, (OSError, sqlite3.Error))
        else Reason.UNKNOWN
    )
    return Diagnostic(stage, reason)
