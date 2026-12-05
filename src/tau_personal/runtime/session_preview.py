"""Bounded local request previews, not AI summaries or an extra model call."""

from __future__ import annotations

import re
import unicodedata

from tau_agent.messages import UserMessage
from tau_agent.session import MessageEntry, SessionState
from tau_agent.session.tree import path_to_entry
from tau_coding.skills import parse_skill_invocation

PREVIEW_PREFIX = "本地预览："
MAX_PREVIEW_CHARS = 48
_COMMANDS = frozenset(
    {"/resume", "/session", "/new", "/compact", "/cancel", "/status", "/skill:development-workflow"}
)
_SENSITIVE = re.compile(
    r"(?i)api[ _-]?key|token|password|secret|authorization|bearer|密钥|口令|密码"
)
_CREDENTIAL = re.compile(
    r"(?i)\b(?:sk-|ghp_|github_pat_)[A-Za-z0-9_-]+|\b\d{5,}:[A-Za-z0-9_-]{10,}"
)
_LOCATION = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://\S+|\b[A-Z]:[\\/]\S+|(?<!\w)/[^\s]+")
_OPAQUE = re.compile(r"\b[A-Za-z0-9_+=.-]{24,}\b")


def safe_preview(text: str) -> str:
    cleaned = "".join(c for c in text if not unicodedata.category(c).startswith("C") or c.isspace())
    if _SENSITIVE.search(cleaned) or _CREDENTIAL.search(cleaned):
        return "敏感配置相关请求（内容隐藏）"
    cleaned = _LOCATION.sub(
        lambda match: match.group() if match.group() in _COMMANDS else "[地址/路径]", cleaned
    )
    cleaned = _OPAQUE.sub("[长标识隐藏]", cleaned)
    cleaned = " ".join(cleaned.split())
    return (
        (cleaned[:MAX_PREVIEW_CHARS] + "…")
        if len(cleaned) > MAX_PREVIEW_CHARS
        else cleaned or "无可显示预览"
    )


def local_preview_title(state: SessionState) -> str | None:
    if state.active_leaf_id is None:
        return None
    candidates = []
    # Native public ancestry preserves the active branch and compacted originals.
    for entry in path_to_entry(list(state.entries), state.active_leaf_id):
        if not isinstance(entry, MessageEntry) or not isinstance(entry.message, UserMessage):
            continue
        text = entry.message.text
        invocation = parse_skill_invocation(text)
        if invocation is not None:
            text = invocation.additional_instructions or "开发工作流请求"
        candidates.append(text)
    if not candidates:
        return None
    generic = {"你好", "hello", "hi", "继续", "continue", "谢谢", "thanks"}
    chosen = next(
        (
            text
            for text in candidates
            if len(text.strip()) >= 8 and text.strip().casefold() not in generic
        ),
        candidates[0],
    )
    return PREVIEW_PREFIX + safe_preview(chosen)


def display_preview(title: str | None) -> str:
    if not title or title == "Telegram":
        return "暂无概览（恢复或继续使用后补全）"
    if title.startswith(PREVIEW_PREFIX):
        return PREVIEW_PREFIX + safe_preview(title[len(PREVIEW_PREFIX) :])
    return "原生标题：" + safe_preview(title)
