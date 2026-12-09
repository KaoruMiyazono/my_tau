"""Conservative local screening, NOT a complete DLP or medical classifier."""

import re

_SENSITIVE = re.compile(
    r"心率|血氧|血压|病史|用药|药物|诊断|健康基线|身份证|住址|姓名|手机号|出生|生日|名单|参与者|"
    r"\b(?:health|medical|diagnosis|medication|spo2|bpm|blood.pressure|"
    r"uid|user_id|participant|roster|heart[ _-]?rate|pulse|oxygen|sleep|age|birthday|"
    r"password|passwd|secret|token|credential|api[ _-]?key|"
    r"mqtt|broker|mac|birth|address|phone|full[ _-]?name)\b|"
    r"https?://|(?<![\w.+-])[\w.+-]+@[\w.-]+\.[a-z]{2,}|(?:/Users/|/home/|[A-Z]:\\)|"
    r"\b(?:\d{1,3}\.){3}\d{1,3}\b|\b\d{11,18}\b|\b[0-9a-f]{24,}\b|"
    r"\b(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}\b|"
    r"(?:sk-|Bearer\s+)[A-Za-z0-9_-]{8,}",
    re.IGNORECASE,
)


def sensitive(value: str) -> bool:
    return bool(_SENSITIVE.search(value))
