"""Search and discovery.

Three complementary modes over one catalog:

  * keyword  - FTS5 full-text across title, description, tags, metadata
  * filter   - faceted structured filters (media type, tag, status, dates)
  * semantic - embedding cosine ranking ("natural language" / more-like-this)

Facet counts are returned alongside results so the UI can render a live,
drill-down sidebar.

The quiz adds a combined-filter path (keyword + collection + include-tags +
exclude-tags) with a *stable* sort by creation time, and a CSV export query
that reuses the exact same filter logic so list and export always agree.
"""
from __future__ import annotations

from typing import Optional

from . import ai
from .db import get_conn

SORTS = {
    "newest": "a.created_at DESC",
    "oldest": "a.created_at ASC",
    "name": "a.title ASC",
    "largest": "a.size DESC",
}


def _fts_query(q: str) -> str:
    """Turn user text into a safe FTS5 prefix query."""
    terms = [t for t in "".join(c if c.isalnum() or c.isspace() else " " for c in q).split() if t]
    return " ".join(f'"{t}"*' for t in terms)


def _tag_list(tags) -> list[str]:
    """Normalise a tag list: strip, lowercase, drop empties.

    Tags are stored lowercase (see ingest._set_tags / add_tag), and existing
    search already matches ``tag.lower()``, so include/exclude tags follow the
    same case handling. Duplicates are harmless for both the include join and
    the exclude NOT-EXISTS clause.
    """
    if not tags:
        return []
    out = []
    for t in tags:
        if t is None:
            continue
        t = str(t).strip().lower()
        if t:
            out.append(t)
    return out


def _build_filter(
    *,
    q: str = "",
    media_type: Optional[str] = None,
    tag: Optional[str] = None,
    include_tags=None,
    exclude_tags=None,
    collection_id: Optional[int] = None,
    status: str = "active",
    sort: str = "newest",
):
    """Build the shared WHERE/JOIN/params/order for keyword+filter queries.

    Returns (join, where, params, order). ``join`` is a fragment appended to
    ``FROM assets a``; ``where`` is a list of predicates joined with AND; the
    order clause ends with ``a.id ASC`` so the result is deterministic even
    when many assets share a creation time (stable pagination).
    """
    # Parameter order must match the order of ``?`` in the final SQL. The
    # JOIN ... ON clauses appear *before* the WHERE clause in the query text,
    # so JOIN parameters are bound first, then WHERE parameters.
    where = ["a.status = ?"]
    where_params: list = [status]
    join_params: list = []
    join = ""

    if q.strip():
        join += " JOIN asset_fts f ON f.rowid = a.id"
        where.append("asset_fts MATCH ?")
        where_params.append(_fts_query(q))

    if media_type:
        where.append("a.media_type = ?")
        where_params.append(media_type)

    if tag:
        # Legacy single-tag exact match (kept for backward compatibility).
        join += (" JOIN asset_tags at ON at.asset_id = a.id"
                 " JOIN tags t ON t.id = at.tag_id AND t.name = ?")
        join_params.append(tag.lower())

    if collection_id:
        join += " JOIN collection_assets ca ON ca.asset_id = a.id AND ca.collection_id = ?"
        join_params.append(collection_id)

    # Include tags: the asset must carry EVERY one of them. Each tag gets its
    # own join so the requirement is a conjunction, not a union.
    for i, t in enumerate(_tag_list(include_tags)):
        join += (f" JOIN asset_tags at_{i} ON at_{i}.asset_id = a.id"
                 f" JOIN tags t_{i} ON t_{i}.id = at_{i}.tag_id AND t_{i}.name = ?")
        join_params.append(t)

    # Exclude tags: the asset must carry NONE of them (any match disqualifies).
    for t in _tag_list(exclude_tags):
        where.append(
            "NOT EXISTS (SELECT 1 FROM asset_tags ex"
            " JOIN tags ex_t ON ex_t.id = ex.tag_id"
            " WHERE ex.asset_id = a.id AND ex_t.name = ?)"
        )
        where_params.append(t)

    where_sql = " AND ".join(where)
    params = join_params + where_params

    # A keyword search no longer forces bm25 relevance ordering: the selected
    # sort (newest/oldest/...) always applies, per the quiz spec. ``a.id ASC``
    # is the tiebreaker that makes the ordering stable across pages.
    order = SORTS.get(sort, SORTS["newest"]) + ", a.id ASC"
    return join, where_sql, params, order


def search(
    *,
    q: str = "",
    media_type: Optional[str] = None,
    tag: Optional[str] = None,
    include_tags=None,
    exclude_tags=None,
    collection_id: Optional[int] = None,
    status: str = "active",
    sort: str = "newest",
    mode: str = "keyword",
    limit: int = 60,
    offset: int = 0,
) -> dict:
    conn = get_conn()

    # Semantic mode ranks the candidate pool by embedding similarity.
    if mode == "semantic" and q.strip():
        return _semantic_search(q, media_type, status, limit, offset)

    join, where_sql, params, order = _build_filter(
        q=q, media_type=media_type, tag=tag, include_tags=include_tags,
        exclude_tags=exclude_tags, collection_id=collection_id,
        status=status, sort=sort,
    )

    total = conn.execute(
        f"SELECT COUNT(DISTINCT a.id) AS c FROM assets a{join} WHERE {where_sql}", params
    ).fetchone()["c"]

    rows = conn.execute(
        f"""SELECT a.* FROM assets a{join} WHERE {where_sql}
            ORDER BY {order} LIMIT ? OFFSET ?""",
        [*params, limit, offset],
    ).fetchall()

    return {
        "total": total,
        "items": [_card(dict(r)) for r in rows],
        "facets": _facets(status),
        "mode": mode,
    }


def export_rows(
    *,
    q: str = "",
    media_type: Optional[str] = None,
    tag: Optional[str] = None,
    include_tags=None,
    exclude_tags=None,
    collection_id: Optional[int] = None,
    status: str = "active",
    sort: str = "newest",
) -> list[dict]:
    """All rows matching the *same* filter as search(), for CSV export.

    Deliberately ignores limit/offset (export is the full match set) and orders
    by the same stable clause so the exported list mirrors the on-screen list.
    Tags are aggregated per asset; ``|`` is the join delimiter (documented in
    SUBMISSION.md / the export header).
    """
    conn = get_conn()
    join, where_sql, params, order = _build_filter(
        q=q, media_type=media_type, tag=tag, include_tags=include_tags,
        exclude_tags=exclude_tags, collection_id=collection_id,
        status=status, sort=sort,
    )
    rows = conn.execute(
        f"""SELECT a.uuid, a.title, a.description, a.filename, a.media_type,
                   a.created_at,
                   (SELECT GROUP_CONCAT(t.name, '|') FROM asset_tags at2
                     JOIN tags t ON t.id = at2.tag_id
                    WHERE at2.asset_id = a.id ORDER BY t.name) AS tags
              FROM assets a{join} WHERE {where_sql}
              ORDER BY {order}""",
        params,
    ).fetchall()
    return [dict(r) for r in rows]


def _semantic_search(q, media_type, status, limit, offset) -> dict:
    conn = get_conn()
    qvec = ai.embed(q)
    where = ["status = ?", "embedding IS NOT NULL"]
    params: list = [status]
    if media_type:
        where.append("media_type = ?")
        params.append(media_type)
    rows = conn.execute(
        f"SELECT * FROM assets WHERE {' AND '.join(where)}", params
    ).fetchall()
    scored = []
    for r in rows:
        score = ai.cosine(qvec, ai.unpack_embedding(r["embedding"]))
        scored.append((score, r))
    scored.sort(key=lambda x: x[0], reverse=True)
    page = scored[offset:offset + limit]
    items = []
    for score, r in page:
        card = _card(dict(r))
        card["score"] = round(score, 4)
        items.append(card)
    return {"total": len(scored), "items": items, "facets": _facets(status), "mode": "semantic"}


def more_like(asset_id: int, limit: int = 12) -> list[dict]:
    conn = get_conn()
    base = conn.execute("SELECT embedding FROM assets WHERE id = ?", (asset_id,)).fetchone()
    if not base or not base["embedding"]:
        return []
    bvec = ai.unpack_embedding(base["embedding"])
    rows = conn.execute(
        "SELECT * FROM assets WHERE id != ? AND status = 'active' AND embedding IS NOT NULL",
        (asset_id,),
    ).fetchall()
    scored = [(ai.cosine(bvec, ai.unpack_embedding(r["embedding"])), r) for r in rows]
    scored.sort(key=lambda x: x[0], reverse=True)
    out = []
    for score, r in scored[:limit]:
        card = _card(dict(r))
        card["score"] = round(score, 4)
        out.append(card)
    return out


def _facets(status: str) -> dict:
    conn = get_conn()
    media = conn.execute(
        "SELECT media_type, COUNT(*) c FROM assets WHERE status = ? GROUP BY media_type ORDER BY c DESC",
        (status,),
    ).fetchall()
    tags = conn.execute(
        """SELECT t.name, COUNT(*) c FROM tags t
           JOIN asset_tags at ON at.tag_id = t.id
           JOIN assets a ON a.id = at.asset_id AND a.status = ?
           GROUP BY t.name ORDER BY c DESC LIMIT 25""",
        (status,),
    ).fetchall()
    return {
        "media_types": [{"value": r["media_type"], "count": r["c"]} for r in media],
        "tags": [{"value": r["name"], "count": r["c"]} for r in tags],
    }


def _card(a: dict) -> dict:
    """Compact asset representation for grid/list views."""
    return {
        "id": a["id"],
        "uuid": a["uuid"],
        "title": a["title"],
        "filename": a["filename"],
        "media_type": a["media_type"],
        "mime_type": a["mime_type"],
        "ext": a["ext"],
        "size": a["size"],
        "width": a["width"],
        "height": a["height"],
        "alt_text": a["alt_text"],
        "status": a["status"],
        "created_at": a["created_at"],
    }
