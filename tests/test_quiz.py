"""Quiz-specific tests: combined filters, pagination, stable ordering, CSV
export consistency, and post-edit query/export correctness.

These extend tests/test_core.py with the behaviour the assignment asks for.
They run against a throwaway data directory created in this module.

Each test isolates its fixtures with a unique tag group so results are
independent of what other tests created earlier in the shared database.
"""
import io
import os
import tempfile

import pytest

os.environ["KEEPSTACK_DATA_DIR"] = tempfile.mkdtemp(prefix="keepstack-quiz-test-")
os.environ["KEEPSTACK_AI_ENABLED"] = "false"
os.environ["KEEPSTACK_OCR_ENABLED"] = "false"

from PIL import Image  # noqa: E402

from keepstack import ingest, search  # noqa: E402
from keepstack.db import get_conn, init_db  # noqa: E402


def _img(color=(120, 160, 200), size=(200, 150)):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG")
    return buf.getvalue()


_mk_counter = [0]


def _mk(title, tags=(), created_at=None, status="active", color=None):
    """Create a unique asset with given title/tags/status/created_at.

    Each call uses a distinct colour so the content-addressed store never
    dedups two fixtures into the same asset, and AI enrichment is off so the
    only tags present are the ones this test set.
    """
    _mk_counter[0] += 1
    c = color or ((_mk_counter[0] * 37) % 255, (_mk_counter[0] * 73) % 255,
                  (_mk_counter[0] * 101) % 255)
    a = ingest.ingest_stream(io.BytesIO(_img(color=c)), title.replace(" ", "_") + ".jpg",
                             title=title, run_ai=False)
    conn = get_conn()
    for t in tags:
        conn.execute("INSERT OR IGNORE INTO tags (name) VALUES (?)", (t,))
        tid = conn.execute("SELECT id FROM tags WHERE name = ?", (t,)).fetchone()["id"]
        conn.execute("INSERT OR IGNORE INTO asset_tags (asset_id, tag_id, source) VALUES (?,?,?)",
                     (a["id"], tid, "manual"))
    if created_at:
        conn.execute("UPDATE assets SET created_at = ? WHERE id = ?", (created_at, a["id"]))
    if status != "active":
        conn.execute("UPDATE assets SET status = ? WHERE id = ?", (status, a["id"]))
    conn.commit()
    ingest.reindex_fts(a["id"])
    return a


def setup_module(_):
    init_db()


# ---------------------------------------------------------------------------
# 1. Combined filtering
# ---------------------------------------------------------------------------
def test_combined_filter_include_and_exclude():
    """keyword + include tags (all) + exclude tags (any)."""
    a1 = _mk("Harbor approved campaign", tags=["approved", "campaign", "harbor", "coastal"])
    a2 = _mk("Harbor approved only", tags=["approved", "harbor"])
    a3 = _mk("Harbor campaign internal", tags=["campaign", "harbor", "internal"])
    _mk("Harbor internal", tags=["harbor", "internal"])

    res = search.search(q="harbor", include_tags=["approved", "campaign"], exclude_tags=["internal"])
    ids = {i["uuid"] for i in res["items"]}
    assert a1["uuid"] in ids           # has approved+campaign, no internal
    assert a2["uuid"] not in ids       # lacks campaign
    assert a3["uuid"] not in ids       # has internal


def test_include_tag_requires_all():
    a = _mk("Both tags", tags=["alpha", "beta"])
    _mk("Only alpha", tags=["alpha"])
    res = search.search(include_tags=["alpha", "beta"])
    assert res["total"] == 1
    assert res["items"][0]["uuid"] == a["uuid"]


def test_exclude_tag_excludes_any():
    _mk("Has red", tags=["red", "blue"])
    a = _mk("No red", tags=["blue"])
    res = search.search(exclude_tags=["red"])
    ids = {i["uuid"] for i in res["items"]}
    assert a["uuid"] in ids                          # no-red asset stays
    assert "Has red" not in {i["title"] for i in res["items"]}  # red asset gone


def test_same_tag_include_and_exclude_returns_empty():
    _mk("Has common", tags=["common", "x"])
    _mk("No common", tags=["x"])
    res = search.search(include_tags=["common"], exclude_tags=["common"])
    assert res["total"] == 0


def test_duplicate_tags_do_not_affect_result():
    a = _mk("Dup", tags=["dup-tag", "other"])
    res = search.search(include_tags=["dup-tag", "dup-tag", "other"])
    assert res["total"] == 1 and res["items"][0]["uuid"] == a["uuid"]


def test_only_active_assets_returned():
    _mk("Active one", tags=["keep"])
    _mk("Deleted one", tags=["keep"], status="deleted")
    res = search.search(include_tags=["keep"])
    assert res["total"] == 1
    assert res["items"][0]["title"] == "Active one"


def test_tag_match_is_exact_full_name():
    """Tag filter must match the full name, not a substring."""
    _mk("Exact", tags=["harbor"])
    _mk("Substring", tags=["harborview"])
    res = search.search(include_tags=["harbor"])
    titles = [i["title"] for i in res["items"]]
    assert "Exact" in titles
    assert "Substring" not in titles


def test_keyword_empty_means_no_keyword_constraint():
    _mk("Anything A", tags=["t1"])
    res = search.search(q="")
    assert res["total"] >= 1


# ---------------------------------------------------------------------------
# 2. Sorting & pagination
# ---------------------------------------------------------------------------
def test_sort_by_created_at_respected_with_keyword():
    """Even with a keyword, the chosen sort (oldest/newest) must apply."""
    old = _mk("Sortme oldest", tags=["sortgrp"], created_at="2026-01-01T00:00:00Z")
    new = _mk("Sortme newest", tags=["sortgrp"], created_at="2026-06-01T00:00:00Z")
    asc = search.search(q="sortme", sort="oldest")
    assert asc["items"][0]["uuid"] == old["uuid"]
    desc = search.search(q="sortme", sort="newest")
    assert desc["items"][0]["uuid"] == new["uuid"]


def test_same_created_at_stable_pagination():
    """Identical created_at values must not duplicate/skip across pages."""
    ids = []
    for i in range(7):
        a = _mk(f"Tie {i}", tags=["tiegrp"], created_at="2026-03-15T00:00:00Z")
        ids.append(a["uuid"])
    seen = []
    for off in (0, 3, 6):
        res = search.search(sort="newest", include_tags=["tiegrp"], limit=3, offset=off)
        seen += [i["uuid"] for i in res["items"]]
    assert len(set(seen)) == 7
    assert set(seen) == set(ids)


def test_pagination_respects_total_and_bounds():
    _mk("Page A", tags=["pg"])
    _mk("Page B", tags=["pg"])
    _mk("Page C", tags=["pg"])
    res = search.search(include_tags=["pg"], limit=2, offset=0)
    assert res["total"] == 3
    assert len(res["items"]) == 2
    # illegal offset past the end -> empty, not an error
    beyond = search.search(include_tags=["pg"], limit=2, offset=100)
    assert beyond["items"] == []
    assert beyond["total"] == 3


# ---------------------------------------------------------------------------
# 3. CSV export consistency
# ---------------------------------------------------------------------------
def test_export_matches_filter_and_sorted_order():
    a1 = _mk("Export A", tags=["expgrp", "approved", "campaign"], created_at="2026-01-01T00:00:00Z")
    a2 = _mk("Export B", tags=["expgrp", "approved", "campaign"], created_at="2026-02-01T00:00:00Z")
    _mk("Export C", tags=["expgrp", "approved"], created_at="2026-03-01T00:00:00Z")  # lacks campaign

    rows = search.export_rows(include_tags=["expgrp", "approved", "campaign"], sort="oldest")
    got = [r["uuid"] for r in rows]
    assert got == [a1["uuid"], a2["uuid"]]
    # tags aggregated alphabetically within each row, joined by '|'
    assert rows[0]["tags"] == "approved|campaign|expgrp"


def test_export_ignores_page_limits():
    _mk("Full A", tags=["fullexp"])
    _mk("Full B", tags=["fullexp"])
    _mk("Full C", tags=["fullexp"])
    rows = search.export_rows(include_tags=["fullexp"])
    assert len(rows) == 3  # not capped at any page size


def test_export_columns_present():
    a = _mk("Columns", tags=["col-tag"])
    rows = search.export_rows(include_tags=["col-tag"])
    row = rows[0]
    for col in ("uuid", "title", "description", "filename", "media_type", "tags", "created_at"):
        assert col in row
    assert row["uuid"] == a["uuid"]


# ---------------------------------------------------------------------------
# 4. Post-edit correctness
# ---------------------------------------------------------------------------
def test_query_and_export_reflect_edit():
    a = _mk("Before edit", tags=["orig-tag"])
    conn = get_conn()
    conn.execute("UPDATE assets SET title = ? WHERE id = ?", ("After edit", a["id"]))
    conn.commit()
    ingest.reindex_fts(a["id"])

    res = search.search(q="After edit")
    assert any(i["uuid"] == a["uuid"] for i in res["items"])

    rows = search.export_rows(q="After edit")
    assert any(r["uuid"] == a["uuid"] and r["title"] == "After edit" for r in rows)
