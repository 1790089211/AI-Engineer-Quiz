"""HTTP-layer tests for the CSV export endpoint and list route guards.

These exercise the actual FastAPI routes (auth, UTF-8 BOM, CSV escaping,
zero-row header, pagination param validation), complementing the function-level
tests in test_quiz.py written by the other workstream.
"""
import csv
import io
import os
import tempfile
from pathlib import Path

import pytest
from PIL import Image

os.environ["KEEPSTACK_AI_ENABLED"] = "false"
os.environ["KEEPSTACK_OCR_ENABLED"] = "false"

from keepstack.config import config  # noqa: E402

_tmp = tempfile.mkdtemp(prefix="keepstack-quiz-api-")
config.data_dir = Path(_tmp)
config.db_path = Path(_tmp) / "keepstack.db"
config.blob_dir = Path(_tmp) / "blobs"
config.thumb_dir = Path(_tmp) / "thumbnails"
config.cache_dir = Path(_tmp) / "cache"

from keepstack import ingest  # noqa: E402
from keepstack.app import app  # noqa: E402
from keepstack.db import get_conn, init_db  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


def _img(color=(90, 130, 240), size=(200, 150)):
    b = io.BytesIO()
    Image.new("RGB", size, color).save(b, format="JPEG")
    return b.getvalue()


def _mk(title, tags=(), desc=None):
    a = ingest.ingest_stream(io.BytesIO(_img()), title.replace(" ", "_") + ".jpg",
                             title=title, run_ai=False)
    conn = get_conn()
    if desc is not None:
        conn.execute("UPDATE assets SET description=? WHERE id=?", (desc, a["id"]))
    for t in tags:
        conn.execute("INSERT OR IGNORE INTO tags (name) VALUES (?)", (t,))
        tid = conn.execute("SELECT id FROM tags WHERE name=?", (t,)).fetchone()["id"]
        conn.execute(
            "INSERT OR IGNORE INTO asset_tags (asset_id, tag_id, source) VALUES (?,?, 'manual')",
            (a["id"], tid),
        )
    conn.commit()
    ingest.reindex_fts(a["id"])
    return a


def setup_module(_):
    init_db()
    # Chinese + comma + quote + newline must survive a CSV round-trip.
    _mk("中文标题, with \"quotes\"", tags=["approved", "campaign", "special"],
        desc="第一行, with, commas\n第二行 \"quoted\" line")


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def _token(client):
    r = client.post("/api/auth/login", json={"username": "admin", "password": "admin"})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["token"]}


def test_export_requires_auth(client):
    assert client.get("/api/assets/export.csv").status_code == 401


def test_export_header_columns(client):
    h = _token(client)
    r = client.get("/api/assets/export.csv", params={"q": "中文"}, headers=h)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/csv")
    assert "attachment" in r.headers.get("content-disposition", "")
    text = r.content.decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(text)))
    assert rows[0] == ["uuid", "title", "description", "filename", "media_type", "tags", "created_at"]


def test_export_csv_roundtrip_escaping(client):
    h = _token(client)
    r = client.get("/api/assets/export.csv", params={"q": "中文"}, headers=h)
    assert r.status_code == 200
    rows = list(csv.reader(io.StringIO(r.content.decode("utf-8-sig"))))
    data = [row for row in rows if row and row[0] != "uuid"]
    assert len(data) >= 1
    assert any("中文标题" in row[1] for row in data)
    assert any(row[2] and "第一行" in row[2] and "第二行" in row[2] for row in data)


def test_export_zero_rows_still_header(client):
    h = _token(client)
    r = client.get("/api/assets/export.csv", params={"q": "nomatch-zzz"}, headers=h)
    assert r.status_code == 200
    rows = list(csv.reader(io.StringIO(r.content.decode("utf-8-sig"))))
    assert len(rows) == 1
    assert rows[0][0] == "uuid"


def test_export_multiple_include_tags_params(client):
    h = _token(client)
    # one tag matches the fixture; a bogus one is AND-ed in -> no rows
    r = client.get("/api/assets/export.csv",
                   params=[("include_tags", "approved"), ("include_tags", "campaign")],
                   headers=h)
    assert r.status_code == 200
    rows = list(csv.reader(io.StringIO(r.content.decode("utf-8-sig"))))
    assert len(rows) >= 2  # header + at least the fixture
    r2 = client.get("/api/assets/export.csv",
                    params=[("include_tags", "approved"), ("include_tags", "nope")],
                    headers=h)
    rows2 = list(csv.reader(io.StringIO(r2.content.decode("utf-8-sig"))))
    assert len(rows2) == 1  # header only


def test_list_assets_rejects_negative_offset(client):
    h = _token(client)
    r = client.get("/api/assets", params={"offset": "-1"}, headers=h)
    assert r.status_code == 422


def test_edit_via_patch_reflected_in_export(client):
    h = _token(client)
    a = ingest.ingest_stream(io.BytesIO(_img(color=(10, 200, 120))), "editme.jpg",
                             title="Edit me original", run_ai=False)
    r = client.patch(f"/api/assets/{a['uuid']}", json={"title": "Edited harbour poster"}, headers=h)
    assert r.status_code == 200
    r2 = client.get("/api/assets/export.csv", params={"q": "harbour"}, headers=h)
    rows = list(csv.reader(io.StringIO(r2.content.decode("utf-8-sig"))))
    assert any(row[1] == "Edited harbour poster" for row in rows)
