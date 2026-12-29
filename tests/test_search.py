"""Exercise the public HTTP contract against deterministic catalog rows."""
import pytest
from fastapi.testclient import TestClient

from keepstack.app import app
from keepstack.config import config
from keepstack.db import get_conn
from keepstack.ingest import reindex_fts


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as session:
        login = session.post("/api/auth/login", json={
            "username": config.admin_user, "password": config.admin_password,
        })
        session.headers["Authorization"] = "Bearer " + login.json()["token"]
        yield session


@pytest.fixture(scope="module")
def filters(client):
    db = get_conn()
    cid = db.execute(
        "INSERT INTO collections(uuid,name,created_at) VALUES ('pier','Pier','2026-01-01')"
    ).lastrowid
    # 0..4 qualify. Each subsequent row violates one condition.
    for i in range(12):
        date = "2026-01-02" if i == 0 else "2026-01-01"
        aid = db.execute("""
            INSERT INTO assets(uuid,sha256,filename,storage_key,title,description,
                               created_at,updated_at,media_type,status)
            VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (f"pier-{i}", str(i), f"{i}.jpg", str(i),
             "Inland" if i == 5 else "Harbor", '中文,"码头"\n第二行', date, date,
             "video" if i == 6 else "image", "deleted" if i == 7 else "active")
        ).lastrowid
        if i != 8:
            db.execute("INSERT INTO collection_assets(collection_id,asset_id) VALUES (?,?)", (cid, aid))
        tags = ["approved" if i != 9 else "approved-extra", "campaign"]
        tags += {10: ["internal"], 11: ["draft"]}.get(i, [])
        for tag in tags:
            db.execute("INSERT OR IGNORE INTO tags(name) VALUES (?)", (tag,))
            db.execute("INSERT INTO asset_tags(asset_id,tag_id) SELECT ?,id FROM tags WHERE name=?",
                       (aid, tag))
        reindex_fts(aid)
    return dict(q="harbor", collection_id=cid, media_type="image",
                include_tags=["Approved", "campaign", "approved"],
                exclude_tags=["internal", "draft"])


@pytest.mark.parametrize("sort,order", [("newest", [0, 4, 3, 2, 1]), ("oldest", [1, 2, 3, 4, 0])])
def test_combined_pages(client, filters, sort, order):
    ids = []
    for offset in (0, 2, 4):
        page = client.get("/api/assets", params=dict(filters, sort=sort, limit=2, offset=offset)).json()
        assert page["total"] == 5
        ids.extend(row["uuid"] for row in page["items"])
    assert ids == [f"pier-{i}" for i in order]


def test_conflict_and_whitespace(client, filters):
    conflict = dict(filters, exclude_tags=["APPROVED"])
    assert client.get("/api/assets", params=conflict).json()["total"] == 0
    for q in ("  ", '"*?!'):
        assert client.get("/api/assets", params=dict(filters, q=q)).json()["total"] == 6


@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": 201}, {"offset": -1}])
def test_invalid_page(client, params):
    assert client.get("/api/assets", params=params).status_code == 422
