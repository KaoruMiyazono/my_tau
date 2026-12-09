"""Deterministic Waku-style contamination guards plus conservative CN patterns."""

import re
from collections.abc import Mapping

_MONEYISH = re.compile(
    r"\$|\busd\b|\bcredits?\b|\bmicro\b|\baccount\b|\bwallet\b|"
    r"\btop(?:ped)?[- ]?up\b|\binsufficient\b|\btreg\b|\bapi\b",
    re.I,
)
_OPS_STATE = re.compile(
    r"\binsufficient\b|\b(?:out of|no|remaining|left in)\s+(?:\w+\s+)?credits?\b|"
    r"\bcredits?\s+(?:left|remaining|balance)\b|\d[\d,.]*\s*micro(?:-?usd)?\b|"
    r"\b(?:http|status(?: code)?|error(?: code)?)\s*[45]\d\d\b|"
    r"\b(?:returned|got|hit|with|at)\s+(?:an?\s+)?(?:http\s+)?(?:402|429)\b|"
    r"\brate[- ]limit|\btoo many requests\b|\bquota (?:exceeded|hit|reached|used)\b|"
    r"\b\d[\d,.]*\s*k?\s*(?:input |output |prompt |completion )?tokens\b|"
    r"\b(?:timed out|returned an error|failed with|tool error)\b|"
    r"\b(?:billing|billed|charged|spend|spent)\b.*\b(?:treg|api|platform|waku|per call|account)\b|"
    r"\b(?:treg|api|platform|waku)\b.*\b(?:billing|billed|charged)\b|"
    r"\b(?:system prompt|context window|tool calls?)\b|"
    r"余额|限流|额度不足|工具报错|上下文窗口|令牌数",
    re.I,
)
_MEMORY_STATE = re.compile(
    r"\b(?:stored|saved|recorded|kept|held|found|listed)\s+in\s+(?:the\s+)?(?:waku\s+)?memory\b|"
    r"\b(?:find|locate|located)\b.*\bin\s+(?:the\s+)?(?:waku\s+)?memory\b|"
    r"\bno\s+(?:record|trace|mention)\s+of\b.*\bmemory\b|"
    r"\bmemory\b.*\bno\s+(?:record|trace|mention)\s+of\b|"
    r"\b(?:waku\s+)?memory\s+(?:has|holds|contains|lacks)\s+(?:no|nothing)\b|"
    r"记忆(?:库)?(?:中|里)?(?:没|未|不|已).{0,8}(?:存|记|找)|(?:存储|记录|找到).{0,8}记忆(?:库)?",
    re.I,
)


def is_ops_state(fact: Mapping[str, object]) -> bool:
    value = f"{fact.get('subject', '')} {fact.get('content', '')}"
    return bool(
        re.search(r"\bbalance\b", value, re.I)
        and _MONEYISH.search(value)
        or _OPS_STATE.search(value)
    )


def is_memory_state(fact: Mapping[str, object]) -> bool:
    return bool(_MEMORY_STATE.search(f"{fact.get('subject', '')} {fact.get('content', '')}"))


def _words(value: str) -> set[str]:
    value = re.sub(r"\\[nrt]", " ", value).replace("\\u2019", "'").replace("\u2019", "'")
    return {
        word
        for token in re.findall(r"[\w$'.,%-]+", value)
        if (word := token.strip("'.,-").lstrip("$").lower().removesuffix("'s"))
    }


def restates(fact: Mapping[str, object], recalled: str) -> bool:
    content = str(fact.get("content", "")).replace("\u2019", "'")
    keys = _words(
        " ".join(
            word
            for word in content.split()
            if any(char.isupper() or char.isdigit() for char in word)
        )
    )
    # Count a Chinese-adjacent number too, but not the digit in a product name
    # such as Mem0. Whole mixed CJK words remain anchors: conservative, not NLP.
    return bool(re.search(r"(?<![A-Za-z0-9])\d", content)) and keys <= _words(recalled)
