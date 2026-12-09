"""FTS5 Unicode tokens plus parameterized CJK substring candidates."""

import re

from .models import MemoryCode, MemoryFailure, positive

_UNSEGMENTED = re.compile(r"[\u3040-\u309f\u30a0-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")


def tokens(query: str) -> list[str]:
    if not isinstance(query, str) or len(query) > 4000 or "\x00" in query:
        raise MemoryFailure(MemoryCode.INVALID)
    words = list(dict.fromkeys(re.findall(r"[^\W_]{2,}", query.lower())))
    if len(words) > 32:
        raise MemoryFailure(MemoryCode.INVALID)
    return words


def _fts_query(query: str) -> str:
    return " OR ".join(f"{word}*" if _UNSEGMENTED.search(word) else word for word in tokens(query))


def _cjk_contains(query: str, columns: tuple[str, ...]) -> tuple[str, list[str]]:
    # CJK runs are extracted separately: "Alex咖啡" must also try literal 咖啡.
    if not columns or any(col not in {"f.subject", "f.content", "f.summary"} for col in columns):
        raise MemoryFailure(MemoryCode.INVALID)
    terms = list(dict.fromkeys(re.findall(_UNSEGMENTED.pattern + "{2,}", query)))
    if len(terms) > 32:
        raise MemoryFailure(MemoryCode.INVALID)
    clauses = [f"instr({column}, ?) > 0" for term in terms for column in columns]
    return " OR ".join(clauses), [term for term in terms for _column in columns]


def candidates(query: str, *, episode: bool, top_k: int) -> tuple[str, list[str | int]]:
    positive(top_k, 200)
    fts = _fts_query(query)
    table = "episodes" if episode else "facts"
    columns = ("f.summary",) if episode else ("f.subject", "f.content")
    clause, cjk_parameters = _cjk_contains(query, columns)
    parameters: list[str | int] = [fts, *cjk_parameters]
    where = "m.rowid IS NOT NULL" + (" OR " + clause if clause else "")
    order = "m.rowid IS NULL, m.rank, " + ("f.happened_at DESC, " if episode else "") + "f.id DESC"
    sql = (
        f"WITH matches AS (SELECT rowid, rank FROM {table}_fts WHERE {table}_fts MATCH ?) "
        f"SELECT f.* FROM {table} f LEFT JOIN matches m ON m.rowid=f.id "
        f"WHERE {where} ORDER BY {order} LIMIT ?"
    )
    parameters.append(top_k)
    return sql, parameters
