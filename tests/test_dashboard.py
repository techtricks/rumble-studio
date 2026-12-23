"""Tests for per-channel today upload counts in dashboard/dashboard.py."""
from __future__ import annotations

import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "dashboard"))
import dashboard  # noqa: E402

IST = ZoneInfo("Asia/Kolkata")


def _make_db(path: Path, rows: list[tuple[str, str, str | None]]) -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        "create table videos (id text primary key, status text, kind text, published_at text)"
    )
    for idx, (status, kind, pub_at) in enumerate(rows):
        conn.execute(
            "insert into videos (id, status, kind, published_at) values (?, ?, ?, ?)",
            (f"v{idx}", status, kind, pub_at),
        )
    conn.commit()
    conn.close()


def test_today_uploads_ist_boundary_and_channel_split(tmp_path, monkeypatch):
    hist_db = tmp_path / "hist.db"
    blue_db = tmp_path / "blue.db"
    missing_space_db = tmp_path / "missing_space.db"

    _make_db(
        hist_db,
        [
            ("published", "longform", "2026-12-22T18:30:00+00:00"),  # 00:00 IST Dec 23 -> today
            ("published", "short", "2026-12-23T01:00:00Z"),         # 06:30 IST Dec 23 -> today
            ("published", "longform", "2026-12-22T18:29:59+00:00"),  # 23:59 IST Dec 22 -> yesterday
            ("failed", "longform", "2026-12-23T02:00:00+00:00"),    # not published
            ("published", "longform", None),                        # null timestamp
        ],
    )
    _make_db(
        blue_db,
        [
            ("published", "longform", "2026-12-23T05:00:00+00:00"),  # 10:30 IST Dec 23 -> today
        ],
    )

    monkeypatch.setattr(dashboard, "CI_DB", hist_db)
    monkeypatch.setattr(dashboard, "DB", hist_db)
    monkeypatch.setitem(dashboard.CHANNELS["history"], "db", None)
    monkeypatch.setitem(dashboard.CHANNELS["blue"], "db", blue_db)
    monkeypatch.setitem(dashboard.CHANNELS["space"], "db", missing_space_db)

    today_date, counts = dashboard._today_uploads(datetime(2026, 12, 23, 12, 0, tzinfo=IST))
    assert today_date == "2026-12-23"
    by_ch = {row["channel"]: row for row in counts}
    assert by_ch["history"]["total"] == 2
    assert by_ch["history"]["longform"] == 1
    assert by_ch["history"]["shorts"] == 1
    assert by_ch["blue"]["total"] == 1
    assert by_ch["blue"]["longform"] == 1
    assert by_ch["blue"]["shorts"] == 0
    assert by_ch["space"]["total"] == 0


def test_render_page_includes_today_cards_and_channel_hrefs():
    html = dashboard.render_page(
        "blue",
        href_hist="./index.html",
        href_blue="./blue.html",
        href_space="./space.html",
    )
    assert 'id="today-cards"' in html
    assert "history:'./index.html'" in html
    assert "blue:'./blue.html'" in html
    assert "space:'./space.html'" in html
