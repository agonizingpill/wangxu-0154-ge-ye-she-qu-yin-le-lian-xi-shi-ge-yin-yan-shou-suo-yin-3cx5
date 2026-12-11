"""版本固定后的报表检索。

检索结果由两部分共同裁决：

1. 指定索引代际里的倒排命中（``postings``）；
2. 报告与练习室的**当前**资格（撤回、封馆、读数超限、修订不一致都淘汰）。

因此场号把版次钉在旧代际上时，晚到的撤回记录仍会让那份报告从结果中消失，
但响应里的 ``generation`` 不会改变——版次照旧、报告不再回显。
"""
from domain.generation import tokenize

DOCUMENT_LIMIT = 20


def query_generation(conn, generation, words):
    """Return ranked documents for already-tokenized terms in one generation.

    The SQL join applies exactly the same live eligibility checks as
    ``domain.report.current`` plus the posting/report revision equality that
    the legacy per-document loop enforced.
    """
    if not words or not generation:
        return []
    placeholders = ",".join("?" for _ in words)
    sql = f"""
        SELECT p.report AS report,
               r.room AS room,
               r.reading AS reading
        FROM postings p
        JOIN reports r ON r.report = p.report
        JOIN rooms rm ON rm.room = r.room
        WHERE p.generation = ?
          AND p.term IN ({placeholders})
          AND r.state = 'released'
          AND r.revision = p.revision
          AND rm.state = 'open'
          AND rm.revision = r.room_revision
          AND r.reading <= rm.max_db
    """
    scores = {}
    for row in conn.execute(sql, (generation, *words)):
        key = row["report"]
        document = scores.get(key)
        if document is None:
            document = {
                "report": key,
                "room": row["room"],
                "reading": row["reading"],
                "matches": 0,
            }
            scores[key] = document
        document["matches"] += 1
    return sorted(
        scores.values(),
        key=lambda item: (-item["matches"], item["reading"], item["report"]),
    )[:DOCUMENT_LIMIT]


def search_terms(conn, generation, query):
    """Tokenize a raw query and run the generation-scoped retrieval."""
    words = tokenize(query or "")
    return words, query_generation(conn, generation, words)
