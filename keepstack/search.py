"""Search and discovery.

Three complementary modes over one catalog:

  * keyword  - FTS5 full-text across title, description, tags, metadata
  * filter   - faceted structured filters (media type, tag, status, dates)
  * semantic - embedding cosine ranking ("natural language" / more-like-this)

Facet counts are returned alongside results so the UI can render a live,
drill-down sidebar.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from itertools import groupby

from . import ai
from .db import get_conn

SORTS = {
    "newest": "a.created_at DESC, a.id DESC",
    "oldest": "a.created_at ASC, a.id ASC",
    "name": "a.title ASC, a.id ASC",
    "largest": "a.size DESC, a.id DESC",
}


def _fts_query(q: str) -> str:
    """Turn user text into a safe FTS5 prefix query."""
    terms = [t for t in "".join(c if c.isalnum() or c.isspace() else " " for c in q).split() if t]
    return " ".join(f'"{t}"*' for t in terms)


@dataclass(frozen=True)
class AssetQuery:
    q: str = ""
    status: str = "active"
    media_type: str | None = None
    collection_id: int | None = None
    include_tags: tuple[str, ...] = ()
    exclude_tags: tuple[str, ...] = ()
    sort: str = "newest"

    def compile(self, *, with_tags: bool = False) -> tuple[str, list, str]:
        """Build one row per asset, binding values in predicate order."""
        source = "FROM assets a"
        conditions = ["a.status = ?"]
        params = [self.status]
        terms = _fts_query(self.q)
        if terms:
            source += " JOIN asset_fts ON asset_fts.rowid = a.id"
            conditions.append("asset_fts MATCH ?")
            params.append(terms)
        if with_tags:
            source += """ LEFT JOIN asset_tags links ON links.asset_id = a.id
                          LEFT JOIN tags t ON t.id = links.tag_id"""
        if self.media_type:
            conditions.append("a.media_type = ?")
            params.append(self.media_type)
        if self.collection_id is not None:
            conditions.append("""EXISTS (SELECT 1 FROM collection_assets ca
                               WHERE ca.asset_id = a.id AND ca.collection_id = ?)""")
            params.append(self.collection_id)

        for exclude, tags in ((False, self.include_tags), (True, self.exclude_tags)):
            names = sorted({name.strip().lower() for name in tags if name.strip()})
            if not names:
                continue
            marks = ",".join("?" for _ in names)
            matches = f"""FROM asset_tags link JOIN tags t ON t.id = link.tag_id
                          WHERE link.asset_id = a.id AND t.name IN ({marks})"""
            params.extend(names)
            if exclude:
                conditions.append(f"NOT EXISTS (SELECT 1 {matches})")
            else:
                # Both tag names and (asset_id, tag_id) pairs are unique.
                conditions.append(f"(SELECT COUNT(*) {matches}) = ?")
                params.append(len(names))
        return source + " WHERE " + " AND ".join(conditions), params, SORTS[self.sort]


def search(*, q: str = "", mode: str = "keyword", **filters) -> dict:
    """Python entry point for the original keyword and semantic searches."""
    tag = filters.pop("tag", None)
    if tag:
        filters["include_tags"] = (*filters.get("include_tags", ()), tag)
    limit = filters.pop("limit", 60)
    offset = filters.pop("offset", 0)
    return list_assets(AssetQuery(q=q, **filters), limit, offset, mode)


def list_assets(query: AssetQuery, limit: int, offset: int, mode: str = "keyword") -> dict:
    if mode == "semantic" and query.q.strip():
        return _semantic_search(query, limit, offset)
    conn = get_conn()
    source, params, order = query.compile()
    total = conn.execute(f"SELECT COUNT(*) {source}", params).fetchone()[0]
    rows = conn.execute(
        f"SELECT a.* {source} ORDER BY {order} LIMIT ? OFFSET ?",
        [*params, limit, offset],
    )
    return {
        "total": total,
        "items": [_card(dict(r)) for r in rows],
        "facets": _facets(query.status),
        "mode": "keyword",
    }


def export_rows(query: AssetQuery):
    """Join tags only after filtering. Every sort ends in the unique asset id."""
    source, params, order = query.compile(with_tags=True)
    rows = get_conn().execute(
        f"""SELECT a.uuid, a.title, a.description, a.filename, a.media_type,
                   a.created_at, t.name AS tag
            {source} ORDER BY {order}, t.name""", params,
    )
    for _, group in groupby(rows, key=lambda row: row["uuid"]):
        first = next(group)
        item = dict(first)
        tag = item.pop("tag")
        item["tags"] = [] if tag is None else [tag, *(r["tag"] for r in group)]
        yield item


def _semantic_search(query: AssetQuery, limit: int, offset: int) -> dict:
    qvec = ai.embed(query.q)
    # Apply structured filters without restricting candidates to keyword matches.
    source, params, order = replace(query, q="").compile()
    rows = get_conn().execute(
        f"SELECT a.* {source} AND a.embedding IS NOT NULL ORDER BY {order}", params
    )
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
    return {"total": len(scored), "items": items, "facets": _facets(query.status), "mode": "semantic"}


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
