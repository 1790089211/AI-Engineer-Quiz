"""Seed the quiz's harbor/approved/campaign/internal scenario on top of the
demo catalog, so the browser-E2E scenario is reproducible from the repo.

Run after ``python -m keepstack seed``::

    python scripts/seed_quiz_scenario.py

Idempotent: re-running does not duplicate assets or collections.
Creates the "Campaign Assets" collection and a set of assets tagged
``approved`` / ``campaign`` / ``internal`` matching the README scenario
(harbor keyword + approved+campaign, excluding internal, active only).
"""
from __future__ import annotations

import io
import os
import sys
import uuid
from pathlib import Path

os.environ.setdefault("KEEPSTACK_AI_ENABLED", "false")
os.environ.setdefault("KEEPSTACK_OCR_ENABLED", "false")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PIL import Image  # noqa: E402

from keepstack import ingest  # noqa: E402
from keepstack.audit import now_iso  # noqa: E402
from keepstack.db import get_conn, init_db  # noqa: E402

COLLECTION = "Campaign Assets"

SCENARIO = [
    ("Harbor campaign map", ["approved", "campaign"], (60, 120, 200), "active"),
    ("Harbor photo", ["approved"], (200, 80, 90), "active"),
    ("Harbor doc internal", ["approved", "campaign", "internal"], (90, 180, 90), "active"),
    ("Beach photo", ["approved", "campaign"], (180, 160, 60), "active"),
    ("City skyline harbor", ["approved", "campaign"], (150, 90, 210), "active"),
    ("Harbor old", ["approved", "campaign"], (100, 100, 100), "deleted"),
]


def _img(color, size=(300, 200)):
    b = io.BytesIO()
    Image.new("RGB", size, color).save(b, format="JPEG")
    return b.getvalue()


def run():
    init_db()
    conn = get_conn()

    # create the collection once
    col = conn.execute("SELECT id FROM collections WHERE name=?", (COLLECTION,)).fetchone()
    if col:
        cid = col["id"]
    else:
        cur = conn.execute(
            "INSERT INTO collections (uuid, name, description, kind, created_by, created_at) "
            "VALUES (?,?,?,'folder',NULL,?)",
            (str(uuid.uuid4()), COLLECTION, "harbor campaign export scenario", now_iso()),
        )
        cid = cur.lastrowid
        conn.commit()

    for title, tags, color, status in SCENARIO:
        if conn.execute("SELECT 1 FROM assets WHERE title=?", (title,)).fetchone():
            continue  # idempotent
        a = ingest.ingest_stream(io.BytesIO(_img(color)), title.replace(" ", "_") + ".jpg",
                                 title=title, run_ai=False)
        for t in tags:
            conn.execute("INSERT OR IGNORE INTO tags (name) VALUES (?)", (t,))
            tid = conn.execute("SELECT id FROM tags WHERE name=?", (t,)).fetchone()["id"]
            conn.execute(
                "INSERT OR IGNORE INTO asset_tags (asset_id, tag_id, source) VALUES (?,?, 'manual')",
                (a["id"], tid),
            )
        if status != "active":
            conn.execute("UPDATE assets SET status=? WHERE id=?", (status, a["id"]))
        conn.commit()
        ingest.reindex_fts(a["id"])

    # every campaign-tagged asset joins the collection
    conn.execute(
        """INSERT OR IGNORE INTO collection_assets (collection_id, asset_id, added_at)
           SELECT ?, at.asset_id, ? FROM asset_tags at
           JOIN tags t ON t.id = at.tag_id WHERE t.name = 'campaign'
           GROUP BY at.asset_id""",
        (cid, now_iso()),
    )
    conn.commit()
    print(f"Quiz scenario ready. Collection '{COLLECTION}' id={cid}. "
          f"Assets: {conn.execute('SELECT COUNT(*) c FROM assets').fetchone()['c']}")


if __name__ == "__main__":
    run()
