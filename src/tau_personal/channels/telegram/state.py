"""Single-owner inbox and conservative outbox, using canonical Tau JSONL entries."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Annotated, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from tau_agent.session import CustomEntry, JsonlSessionStorage, SessionEntry, SessionStorage
from tau_agent.types import JSONValue
from tau_personal.channels.telegram.client import positive_int, split_message
from tau_personal.persistence.session import SessionPersistenceError, read_complete_history


class _Event(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _Message(_Event):
    message_id: int = Field(gt=0)


class _Claim(_Message):
    type: Literal["claim"] = "claim"
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    action: str


class _Admitted(_Message):
    type: Literal["admitted"] = "admitted"


class _Finished(_Message):
    type: Literal["finished"] = "finished"
    status: str
    has_reply: bool = True


class _Queued(_Event):
    type: Literal["queued"] = "queued"
    key: str = Field(pattern=r"^[1-9][0-9]*:(ack|final)$")
    chunks: list[str] = Field(min_length=1, max_length=10)


class _Chunk(_Event):
    key: str
    index: int = Field(ge=0)


class _Sending(_Chunk):
    type: Literal["sending"] = "sending"


class _Sent(_Chunk):
    type: Literal["sent"] = "sent"
    telegram_id: int = Field(gt=0)


class _Retry(_Chunk):
    type: Literal["retry"] = "retry"


class _Failed(_Chunk):
    type: Literal["failed"] = "failed"
    uncertain: bool


type _StateEvent = Annotated[
    _Claim | _Admitted | _Finished | _Queued | _Sending | _Sent | _Retry | _Failed,
    Field(discriminator="type"),
]
_ADAPTER: TypeAdapter[_StateEvent] = TypeAdapter(_StateEvent)


# 一条 Telegram 输入消息的当前状态；用于去重并跟踪 claimed/admitted/completed 流程。
@dataclass(slots=True)
class _Input:
    """"一条 Telegram 输入消息的当前状态；用于去重并跟踪 claimed/admitted/completed 流程。"""
    digest: str
    action: str
    phase: str = "claimed"


# 一条 outbox 回复的发送进度；长回复拆成 chunks，index 指向当前待发送段。
@dataclass(slots=True)
class _Delivery:
    """一条 outbox 回复的发送进度；长回复拆成 chunks，index 指向当前待发送段。"""
    chunks: list[str]
    index: int = 0
    phase: str = "pending"
    attempts: int = 0
    uncertain: bool = False
    telegram_ids: list[int] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class SendAttempt:
    key: str
    index: int
    text: str
    attempts: int


@dataclass(frozen=True, slots=True)
class DeliveryFailure:
    key: str
    index: int
    uncertain: bool

    @property
    def message_id(self) -> int:
        return int(self.key.split(":")[0])


class TelegramState:
    """One log binds a bot to its configured owner; no model or network calls."""

    def __init__(self, storage: SessionStorage) -> None:
        self._storage = storage
        self._entries: list[SessionEntry] = []
        self._inputs: dict[int, _Input] = {}
        self._deliveries: dict[str, _Delivery] = {}
        self._lock = asyncio.Lock()
        self.changed = asyncio.Event()

    @classmethod
    async def load(
        cls,
        storage: SessionStorage,
        *,
        bot_id: int,
        user_id: int,
        chat_id: int,
    ) -> TelegramState:
        if not all(positive_int(value) for value in (bot_id, user_id, chat_id)):
            raise ValueError("Explicit positive Telegram bot/owner/chat IDs are required")
        state = cls(storage)
        binding: dict[str, JSONValue] = {
            "version": 1,
            "bot_id": bot_id,
            "user_id": user_id,
            "chat_id": chat_id,
        }
        try:
            if isinstance(storage, JsonlSessionStorage):
                storage.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            entries = await read_complete_history(storage)
            if not entries:
                if isinstance(storage, JsonlSessionStorage) and storage.path.exists():
                    raise ValueError("Existing Telegram state is empty")
                await state._append([CustomEntry(namespace="tau.personal.telegram", data=binding)])
            else:
                previous: str | None = None
                seen: set[str] = set()
                for index, entry in enumerate(entries):
                    if (
                        not isinstance(entry, CustomEntry)
                        or entry.namespace != "tau.personal.telegram"
                        or entry.id in seen
                        or entry.parent_id != previous
                    ):
                        raise ValueError("Invalid Telegram state structure")
                    if index == 0:
                        if entry.data != binding or any(
                            type(entry.data.get(key)) is not int for key in binding
                        ):
                            raise ValueError("Telegram state binding mismatch")
                    else:
                        state._apply(
                            _ADAPTER.validate_python(entry.data), state._inputs, state._deliveries
                        )
                    seen.add(entry.id)
                    previous = entry.id
                state._entries = entries
            for key, delivery in list(state._deliveries.items()):
                if delivery.phase == "sending":
                    await state._write([_Failed(key=key, index=delivery.index, uncertain=True)])
            for message_id, item in list(state._inputs.items()):
                if item.phase != "completed":
                    await state.finish(
                        message_id,
                        "上次消息在服务退出时中断，未自动重跑。请先检查状态，再按需发送新消息。",
                        "interrupted",
                    )
            state.changed.set()
        except Exception as exc:
            raise SessionPersistenceError(
                "Cannot restore Telegram inbox/outbox; preserve state for inspection"
            ) from exc
        return state

    @property
    def failed_count(self) -> int:
        return sum(delivery.phase == "failed" for delivery in self._deliveries.values())

    @property
    def latest_failed_delivery(self) -> DeliveryFailure | None:
        """Safe reference from existing failure rows; no text or new log schema."""
        for entry in reversed(self._entries):
            if isinstance(entry, CustomEntry) and entry.data.get("type") == "failed":
                key = entry.data.get("key")
                if isinstance(key, str) and key in self._deliveries:
                    return DeliveryFailure(
                        key, self._deliveries[key].index, self._deliveries[key].uncertain
                    )
        return None

    @property
    def pending_count(self) -> int:
        return sum(
            delivery.phase in {"pending", "sending"} for delivery in self._deliveries.values()
        )

    async def claim(self, message_id: int, action: str, text: str) -> bool:
        """
        
         claim() 是 Telegram 输入的去重登记：在处理一条消息之前，先确认它是不是已经处理过，并把新消息记下来。

        1. 先对 [action, text] 做 SHA-256 摘要；日志存摘要，不存这段正文。
        2. async with self._lock 防止两个协程同时登记同一条消息。
        3. 如果 message_id 已存在：
            - 动作和摘要相同：返回 False，表示这是重复消息，不要再执行。
            - 不同：抛冲突错误，避免同一个 ID 被用来代表不同内容。
        4. 如果是新消息：把 _Claim 持久化成功后返回 True。

        调用方用这个返回值决定是否继续处理；因此重复投递的消息不会再次触发 Agent。
                
        _summary_

        Args:
            message_id (int): _description_
            action (str): _description_
            text (str): _description_

        Raises:
            SessionPersistenceError: _description_

        Returns:
            bool: _description_
        """
        digest = hashlib.sha256(json.dumps([action, text], ensure_ascii=False).encode()).hexdigest()
        async with self._lock:
            existing = self._inputs.get(message_id)
            if existing is not None:
                if existing.digest != digest or existing.action != action:
                    raise SessionPersistenceError("Conflicting Telegram message identity")
                return False
            await self._write([_Claim(message_id=message_id, digest=digest, action=action)])
            return True

    async def admit(self, message_id: int, *, text: str = "已接纳，正在处理或排队。") -> None:
        async with self._lock:
            await self._write(
                [
                    _Queued(key=f"{message_id}:ack", chunks=[text]),
                    _Admitted(message_id=message_id),
                ]
            )

    async def finish(self, message_id: int, text: str | None, status: str) -> None:
        async with self._lock:
            if self._inputs[message_id].phase == "completed":
                return
            events: list[_StateEvent] = []
            if text is not None:
                events.append(_Queued(key=f"{message_id}:final", chunks=split_message(text)))
            events.append(
                _Finished(message_id=message_id, status=status, has_reply=text is not None)
            )
            await self._write(events)

    async def take(self) -> SendAttempt | None:
        async with self._lock:
            for key, delivery in self._deliveries.items():
                if delivery.phase == "pending":
                    index, text = delivery.index, delivery.chunks[delivery.index]
                    await self._write([_Sending(key=key, index=index)])
                    return SendAttempt(key, index, text, self._deliveries[key].attempts)
            self.changed.clear()
            return None

    async def sent(self, attempt: SendAttempt, telegram_id: int) -> None:
        async with self._lock:
            await self._write(
                [_Sent(key=attempt.key, index=attempt.index, telegram_id=telegram_id)]
            )

    async def retry(self, attempt: SendAttempt) -> None:
        async with self._lock:
            await self._write([_Retry(key=attempt.key, index=attempt.index)])

    async def failed(self, attempt: SendAttempt, *, uncertain: bool) -> None:
        async with self._lock:
            await self._write([_Failed(key=attempt.key, index=attempt.index, uncertain=uncertain)])

    async def _append(self, batch: list[SessionEntry]) -> None:
        """"落盘一批 Telegram 状态事件；如果写入失败或未确认，就抛错。"""
        try:
            if await read_complete_history(self._storage) != self._entries:
                raise ValueError("Telegram state changed outside this owner")
            try:
                await self._storage.append_batch(batch)
            except Exception:
                if await read_complete_history(self._storage) != [*self._entries, *batch]:
                    raise
            self._entries.extend(entry.model_copy(deep=True) for entry in batch)
        except Exception as exc:
            raise SessionPersistenceError("Telegram state commit was not confirmed") from exc

    async def _write(self, events: Sequence[_StateEvent]) -> None:
        """ 
        _write() 把一批 Telegram 状态事件校验、写入日志，再更新内存状态。它遵循“先确认落盘，后宣布状态改变”的顺序：

        1. 复制当前状态
            ```python
            inputs, deliveries = deepcopy(...)
            ```
            先在副本上修改，避免写盘失败时内存状态已经变了。

        2. 逐个应用事件并生成日志记录
            ```python
            self._apply(event, inputs, deliveries)
            ```
            _apply() 检查状态迁移是否合法并更新副本。之后把事件序列化成 Tau 的 CustomEntry，通过 parent_id 串成连续日志。

        3. 把这一批记录写入存储
            ```python
            await self._append(batch)
            ```
            写入失败就抛错；真实状态字典还没有被替换。

        4. 写入成功后提交内存状态并唤醒等待者
            ```python
            self._inputs, self._deliveries = inputs, deliveries
            self.changed.set()
            ```
            changed 会叫醒等待 outbox 变化的 sender。

        例如 finish() 可能需要同时记录“最终回复进入发送队列”和“输入已完成”；_write() 会把两个事件作为一批提交，避免只写入其中一个。
        """
        inputs, deliveries = deepcopy(self._inputs), deepcopy(self._deliveries)
        batch: list[SessionEntry] = []
        parent = self._entries[-1].id
        for event in events:
            self._apply(event, inputs, deliveries)
            entry = CustomEntry(
                parent_id=parent,
                namespace="tau.personal.telegram",
                data=cast(dict[str, JSONValue], event.model_dump(mode="json")),
            )
            batch.append(entry)
            parent = entry.id
        await self._append(batch)
        self._inputs, self._deliveries = inputs, deliveries
        self.changed.set()

    @staticmethod
    def _apply(
        event: _StateEvent, inputs: dict[int, _Input], deliveries: dict[str, _Delivery]
    ) -> None:
        """按事件校验并推进状态；只更新内存字典，不写持久化日志。

        输入：_Claim 不存在 → claimed；_Admitted claimed → admitted；
        _Finished 未完成 → completed，并校验 has_reply 与 final 回复是否已入队一致。
        回复：_Queued 为有效输入创建 pending delivery；_Sending 要求当前段
        pending → sending 并增加 attempts；_Sent 要求当前段 sending，记录 Telegram
        ID、推进 index，后续段回到 pending，全部完成则变为 sent；_Retry 将 sending
        段退回 pending；_Failed 将 sending 段变为 failed 并记录 uncertain。
        所有分段事件都必须匹配当前 index；非法顺序会抛 ValueError。
        """
        if isinstance(event, _Claim):
            if event.message_id in inputs:
                raise ValueError("Repeated Telegram claim")
            inputs[event.message_id] = _Input(event.digest, event.action)
        elif isinstance(event, _Admitted):
            if inputs[event.message_id].phase != "claimed":
                raise ValueError("Invalid admission transition")
            inputs[event.message_id].phase = "admitted"
        elif isinstance(event, _Finished):
            if inputs[event.message_id].phase == "completed" or event.has_reply != (
                f"{event.message_id}:final" in deliveries
            ):
                raise ValueError("Invalid completion transition")
            inputs[event.message_id].phase = "completed"
        elif isinstance(event, _Queued):
            owner = inputs.get(int(event.key.split(":")[0]))
            if event.key in deliveries or owner is None or owner.phase == "completed":
                raise ValueError("Invalid outbox identity")
            if any(
                not chunk or len(chunk.encode("utf-16-le")) // 2 > 3500 for chunk in event.chunks
            ):
                raise ValueError("Invalid outbox chunks")
            deliveries[event.key] = _Delivery(event.chunks)
        else:
            delivery = deliveries[event.key]
            if delivery.index != event.index:
                raise ValueError("Invalid outbox chunk cursor")
            if isinstance(event, _Sending):
                if delivery.phase != "pending":
                    raise ValueError("Chunk is not pending")
                delivery.phase = "sending"
                delivery.attempts += 1
            else:
                if delivery.phase != "sending":
                    raise ValueError("Chunk was not attempted")
                if isinstance(event, _Sent):
                    delivery.telegram_ids.append(event.telegram_id)
                    delivery.index += 1
                    delivery.attempts = 0
                    delivery.phase = "sent" if delivery.index == len(delivery.chunks) else "pending"
                elif isinstance(event, _Retry):
                    delivery.phase = "pending"
                else:
                    delivery.phase = "failed"
                    delivery.uncertain = event.uncertain
