"""Generate the README scenario in a fresh catalog with python -m tests.harbor_demo."""
import io
from uuid import uuid4

from keepstack import ingest
from keepstack.db import get_conn, init_db
from keepstack.seed import _make_image


def main():
    init_db()
    db = get_conn()
    if db.execute("SELECT 1 FROM assets LIMIT 1").fetchone():
        raise SystemExit("Choose an empty KEEPSTACK_DATA_DIR for this demo.")

    stamp = "2026-01-01T12:00:00+00:00"
    cid = db.execute("INSERT INTO collections(uuid,name,created_at) VALUES (?,?,?)",
                     (str(uuid4()), "Harbor Campaign", stamp)).lastrowid
    db.commit()
    for i in range(1, 18):
        # 14 is internal, 15 lacks campaign, 16 is outside the collection,
        # 17 lacks the keyword. The first 13 share one timestamp across two pages.
        title = f"Harbor {i:02}" if i != 17 else "Mountain"
        image = io.BytesIO(_make_image(i, title))
        aid = ingest.ingest_stream(image, f"photo-{i}.jpg", title=title, run_ai=False)["id"]
        db.execute("UPDATE assets SET created_at=? WHERE id=?", (stamp, aid))
        if i != 16:
            db.execute("INSERT INTO collection_assets(collection_id,asset_id) VALUES (?,?)", (cid, aid))
        tags = ["approved"]
        if i != 15:
            tags.append("campaign")
        if i == 14:
            tags.append("internal")
        for name in tags:
            db.execute("INSERT OR IGNORE INTO tags(name) VALUES (?)", (name,))
            db.execute("INSERT INTO asset_tags(asset_id,tag_id) SELECT ?,id FROM tags WHERE name=?",
                       (aid, name))
        db.commit()
        ingest.reindex_fts(aid)
    print("Created 17 assets. Expect 13 matches for the README example.")


if __name__ == "__main__":
    main()
