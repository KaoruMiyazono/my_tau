"""Presentation/command adapter shared by native Extension and Telegram, not storage."""

import json
import re
from dataclasses import asdict, dataclass

from tau_personal.memory import MemoryService
from tau_personal.memory.models import MemoryCode, MemoryFailure, Mutation

USAGE = (
    "/memory list | search 关键词 | stats | rules\n"
    "/memory save 主题 | 正文\n"
    "/memory delete f编号 v版本（或 e编号）\n"
    "/memory rule 单行规则（仅候选）| confirm p编号 | cancel p编号\n"
    "/memory recall list | allow f编号 v版本 project（或 preference/background）"
    "| deny f编号 v版本\n"
    "/memory consolidate：请求巩固当前会话的新登记条目；须单独启用并授权辅助模型外发。"
)
RESULT_CHARS = 24000


def cap_result(value: str) -> str:
    if len(value) <= RESULT_CHARS:
        return value
    suffix = "\n[结果已裁剪；请缩窄查询，不代表已展示全部记录。]"
    end = RESULT_CHARS - len(suffix)
    newline = value.rfind("\n", max(0, end - 2000), end)
    return value[: newline if newline > 0 else end] + suffix


@dataclass(frozen=True)
class MemoryCommand:
    action: str
    text: str = ""
    mutation: Mutation | None = None


def parse_command(value: str) -> MemoryCommand:
    if not isinstance(value, str) or len(value) > 16000 or "\x00" in value:
        raise MemoryFailure(MemoryCode.INVALID)
    action, _, argument = value.strip().partition(" ")
    argument = argument.strip()
    if action in {"list", "stats", "rules", "consolidate"} and not argument:
        return MemoryCommand(action)
    if action == "search" and argument and len(argument) <= 4000:
        return MemoryCommand(action, argument)
    if action == "recall" and argument == "list":
        return MemoryCommand("recall_list")
    if action == "recall":
        match = re.fullmatch(
            r"(allow|deny) ([fe])([1-9][0-9]{0,18}) v([1-9][0-9]{0,18})"
            r"(?: (preference|project|background))?",
            argument,
        )
        if not match:
            raise MemoryFailure(MemoryCode.INVALID)
        mode, kind, ident, version, category = match.groups()
        if (mode == "allow") != (category is not None):
            raise MemoryFailure(MemoryCode.INVALID)
        return MemoryCommand(
            action,
            mutation=Mutation(
                "set_recall",
                kind="fact" if kind == "f" else "episode",
                id=int(ident),
                version=int(version),
                category=category or "unreviewed",
                recall_allowed=mode == "allow",
            ),
        )
    if action == "save" and "|" in argument:
        subject, content = argument.split("|", 1)
        return MemoryCommand(action, mutation=Mutation("save", subject=subject, content=content))
    if action == "rule" and argument:
        return MemoryCommand(
            action, mutation=Mutation("propose_rule", kind="rule", content=argument)
        )
    if action in {"confirm", "cancel"} and re.fullmatch(r"p[1-9][0-9]{0,18}", argument):
        return MemoryCommand(
            action, mutation=Mutation(action + "_rule", kind="rule", id=int(argument[1:]))
        )
    match = re.fullmatch(r"([fe])([1-9][0-9]{0,18})(?: v([1-9][0-9]{0,18}))?", argument)
    if action == "delete" and match:
        kind, id, version = match.groups()
        if kind == "f" and version is None or kind == "e" and version is not None:
            raise MemoryFailure(MemoryCode.INVALID)
        return MemoryCommand(
            action,
            mutation=Mutation(
                "delete",
                kind="fact" if kind == "f" else "episode",
                id=int(id),
                version=int(version) if version else None,
            ),
        )
    raise MemoryFailure(MemoryCode.INVALID)


def execute_command(service: MemoryService, command: MemoryCommand, *, key: str) -> str:
    if command.mutation is not None:
        result = service.mutate(command.mutation, key=key)
        body = json.dumps(asdict(result), ensure_ascii=False)
        if result.replayed:
            return body + "\n这是历史回执，不代表当前内容仍存在；请用 list/rules 核对。"
        if command.action == "rule":
            body += (
                f"\n候选 p{result.id}：{command.mutation.content}"
                f"\n尚未生效；请核对后 /memory confirm p{result.id}。"
            )
        if command.action == "recall":
            body += (
                "\n召回授权按版本绑定；允许的内容可送入主模型并保留在原生历史。更正后需重新授权。"
            )
        if command.action == "confirm":
            body += "\n规则已确认；重新准备会话后静态加载，不会热改当前 System Prompt。"
        return cap_result(body)
    if command.action == "recall_list":
        return cap_result(
            json.dumps([asdict(item) for item in service.recall.policies()], ensure_ascii=False)
        )
    if command.action == "list":
        rows = [
            f"f{item.id} v{item.version} [{item.subject}] {item.content}"
            for item in service.facts.list(15)
        ]
        rows += [
            f"e{item.id} ({item.happened_at}) {item.summary}" for item in service.episodes.recent(5)
        ]
        return cap_result("\n".join(rows) or "暂无本地记忆。")
    if command.action == "search":
        facts = service.facts.search_with_ids(command.text)
        episodes = service.episodes.search_with_ids(command.text)
        return cap_result(
            "\n".join(
                [f"f{x.id} v{x.version} [{x.subject}] {x.content}" for x in facts]
                + [f"e{x.id} ({x.happened_at}) {x.summary}" for x in episodes]
            )
            or "未命中本地记忆。"
        )
    if command.action == "stats":
        return json.dumps(service.stats_data(), ensure_ascii=False)
    if command.action == "rules":
        pending = "\n".join(f"p{item.id} 待确认：{item.rule}" for item in service.proposals())
        return cap_result(service.rules_text() + "\n" + pending)
    if command.action == "consolidate":
        return "当前无已授权的巩固适配器；未调用蒸馏模型，未回扫历史。"
    raise MemoryFailure(MemoryCode.INVALID)


def failure_text(error: BaseException) -> str:
    code = error.code.value if isinstance(error, MemoryFailure) else "storage"
    return f"本地记忆操作未确认成功：memory:{code}。未自动重试；请先查询核对。"
