"""Exercise the public HTTP contract against deterministic catalog rows."""
import csv
import io
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from fastapi.testclient import TestClient

from keepstack import ingest, search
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


def read_export(client, params):
    response = client.get("/api/assets/export.csv", params=params)
    assert response.status_code == 200
    assert "attachment" in response.headers["content-disposition"]
    reader = csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"), newline=""))
    assert reader.fieldnames == [
        "uuid", "title", "description", "filename", "media_type", "tags", "created_at",
    ]
    return list(reader)


@pytest.mark.parametrize("sort", ["oldest", "newest"])
def test_export_matches_every_page(client, filters, sort):
    params = dict(filters, sort=sort, limit=2)
    pages = [client.get("/api/assets", params=dict(params, offset=n)).json() for n in (0, 2, 4)]
    rows = read_export(client, dict(params, offset=2))
    assert [r["uuid"] for r in rows] == [r["uuid"] for p in pages for r in p["items"]]
    assert rows[0]["description"] == '中文,"码头"\n第二行'
    assert json.loads(rows[0]["tags"]) == ["approved", "campaign"]


def test_empty_and_unauthorized_export(client, filters):
    assert read_export(client, dict(filters, q="unmatchedxyz")) == []
    assert TestClient(app).get("/api/assets/export.csv").status_code == 401


def test_edits_refresh_keyword_filters_and_export(client):
    upload = client.post("/api/assets", data={"run_ai": "false"},
                         files={"files": ("record.txt", b"sample", "text/plain")})
    uid = upload.json()["created"][0]["uuid"]
    path = f"/api/assets/{uid}"

    def check(params, expected):
        page = client.get("/api/assets", params=params).json()
        assert page["total"] == len(expected)
        assert [item["uuid"] for item in page["items"]] == expected
        rows = read_export(client, params)
        assert [row["uuid"] for row in rows] == expected
        return rows

    assert client.patch(path, json={"title": "Oldbeacon", "description": "Oldquay"}).is_success
    check({"q": "Oldbeacon Oldquay"}, [uid])
    changes = {"title": "Newbeacon", "description": "Newquay"}
    assert client.patch(path, json=changes).is_success
    for term in ("Oldbeacon", "Oldquay"):
        check({"q": term}, [])
    row, = check({"q": "Newbeacon Newquay"}, [uid])
    assert all(row[field] == value for field, value in changes.items())
    assert json.loads(row["tags"]) == []

    tag = "dockyard & pier"
    assert client.post(path + "/tags", json={"name": tag}).is_success
    row, = check({"q": "dockyard", "include_tags": tag}, [uid])
    assert json.loads(row["tags"]) == [tag]
    check({"q": "Newquay", "exclude_tags": tag}, [])
    assert client.delete(path + "/tags/" + tag).is_success
    check({"q": "dockyard"}, [])
    check({"tag": tag}, [])
    check({"q": "Newquay", "exclude_tags": tag}, [uid])


def test_concurrent_edits_publish_title_and_index_together(client, monkeypatch):
    upload = client.post("/api/assets", files={"files": ("before.txt", b"concurrent")})
    uid = upload.json()["created"][0]["uuid"]
    path = f"/api/assets/{uid}"
    original = client.get(path).json()["asset"]["title"]
    paused, resume = Event(), Event()
    update = ingest.update_fts

    def pause_first(conn, asset_id):
        if not paused.is_set():
            paused.set()
            assert resume.wait(5)
        update(conn, asset_id)

    monkeypatch.setattr(ingest, "update_fts", pause_first)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(client.patch, path, json={"title": "Lightpier"})
        try:
            assert paused.wait(5)
            second = pool.submit(client.patch, path, json={"title": "Dockstation"})
            # A separate reader must still see the previously committed version.
            assert client.get(path).json()["asset"]["title"] == original
        finally:
            resume.set()
        assert first.result().is_success and second.result().is_success

    assert client.get(path).json()["asset"]["title"] == "Dockstation"
    for term, expected in (("Lightpier", []), ("Dockstation", [uid])):
        params = {"q": term}
        page = client.get("/api/assets", params=params).json()
        assert [row["uuid"] for row in page["items"]] == expected
        assert [row["uuid"] for row in read_export(client, params)] == expected


@pytest.mark.parametrize("legacy", [True, False])
def test_slash_tag_removal(client, legacy):
    uid = client.post("/api/assets", files={
        "files": ("special.txt", str(legacy).encode()),
    }).json()["created"][0]["uuid"]
    path = f"/api/assets/{uid}/tags"
    name = "photo/news"
    assert client.post(path, json={"name": name}).is_success
    params = {"include_tags": name}
    assert client.get("/api/assets", params=params).json()["total"] == 1
    assert [row["uuid"] for row in read_export(client, params)] == [uid]
    if legacy:
        response = client.delete(path + "/photo%2Fnews")
    else:
        response = client.delete(path, params={"name": name})
    assert response.is_success
    assert client.get("/api/assets", params=params).json()["total"] == 0
    assert read_export(client, params) == []


def test_legacy_search_modes(client, filters):
    active = search.search(q="harbor", status="active", collection_id=filters["collection_id"])
    assert active["total"] == 9
    assert all(row["status"] == "active" for row in active["items"])
    client.post("/api/assets", files={"files": ("semantic.txt", b"semantic demo")})
    params = {"q": "harbor", "mode": "semantic"}
    result = client.get("/api/assets", params=params).json()
    assert result["mode"] == "semantic"
    assert result["items"] and "score" in result["items"][0]
    assert client.get("/api/assets", params=dict(params, tag="absenttag")).json()["total"] == 0
    assert client.get("/api/assets/export.csv", params=params).status_code == 422
