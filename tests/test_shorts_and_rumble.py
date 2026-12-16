"""Tests for shorts.build_missing prioritization and RumbleUploader stall retries."""

from __future__ import annotations

import argparse
from pathlib import Path

import pytest

from ytauto import cli
from ytauto.pipeline import shorts as shorts_stage
from ytauto.pipeline import upload_rumble as rumble_stage


def _add_longform(db, title: str, status: str, video_path: str) -> str:
    vid = db.create_video("longform", title, duration_s=120)
    db.set_status(vid, status, video_path=video_path)
    return vid


def test_build_missing_ignores_old_published_missing_media(db, tmp_path, monkeypatch):
    """Old CI-published videos without local media must not starve new renders."""
    for i in range(5):
        _add_longform(db, f"Old published {i}", "published", str(tmp_path / f"gone_{i}.mp4"))

    fresh_mp4 = tmp_path / "fresh.mp4"
    fresh_mp4.write_bytes(b"\0" * 2048)
    fresh_id = _add_longform(db, "Fresh rendered", "rendered", str(fresh_mp4))

    called = []

    def _fake_make_short(video_id, *, db=None, **kw):
        called.append(video_id)
        return shorts_stage.ShortResult(video_id=video_id, short_id="sh-1", video_path=tmp_path / "s.mp4")

    monkeypatch.setattr(shorts_stage, "make_short", _fake_make_short)
    results = shorts_stage.build_missing(db=db, limit=3)

    assert called == [fresh_id]
    assert len(results) == 1
    assert results[0].ok


def test_build_missing_counts_only_successful_cuts_against_limit(db, tmp_path, monkeypatch):
    """Failed cuts on rendered items must not consume slots for remaining items."""
    mp4_1 = tmp_path / "v1.mp4"
    mp4_2 = tmp_path / "v2.mp4"
    mp4_1.write_bytes(b"\0" * 1024)
    mp4_2.write_bytes(b"\0" * 1024)
    v1 = _add_longform(db, "First rendered", "rendered", str(mp4_1))
    v2 = _add_longform(db, "Second rendered", "rendered", str(mp4_2))

    def _fake_make_short(video_id, *, db=None, **kw):
        if video_id == v2:
            return shorts_stage.ShortResult(video_id=video_id, error="ffmpeg failed")
        return shorts_stage.ShortResult(video_id=video_id, short_id="sh-ok", video_path=tmp_path / "s.mp4")

    monkeypatch.setattr(shorts_stage, "make_short", _fake_make_short)
    results = shorts_stage.build_missing(db=db, limit=1)

    assert [r.video_id for r in results] == [v2, v1]
    assert results[-1].ok


def test_rumble_upload_retries_once_on_stall(db, tmp_path, monkeypatch):
    mp4 = tmp_path / "short.mp4"
    mp4.write_bytes(b"\0" * 1024)
    vid = db.create_video("shorts", "My Short", duration_s=50)
    db.set_status(vid, "rendered", video_path=str(mp4))

    attempts = []

    def _fake_once(self, video_id, v, media_path):
        attempts.append(video_id)
        if len(attempts) == 1:
            raise RuntimeError("upload stalled at 82% for 180s")
        self.db.set_status(video_id, "published")
        return True

    monkeypatch.setattr(rumble_stage.RumbleUploader, "_upload_once", _fake_once)
    monkeypatch.setattr(rumble_stage.time, "sleep", lambda s: None)

    uploader = rumble_stage.RumbleUploader(db=db, headless=True)
    assert uploader.upload(vid) is True
    assert attempts == [vid, vid]
    assert db.get_video(vid)["status"] == "published"


def test_rumble_upload_records_last_error_when_retries_exhausted(db, tmp_path, monkeypatch):
    mp4 = tmp_path / "short.mp4"
    mp4.write_bytes(b"\0" * 1024)
    vid = db.create_video("shorts", "My Short", duration_s=50)
    db.set_status(vid, "rendered", video_path=str(mp4))

    def _always_stall(self, video_id, v, media_path):
        raise RuntimeError("upload stalled at 96% for 180s")

    monkeypatch.setattr(rumble_stage.RumbleUploader, "_upload_once", _always_stall)
    monkeypatch.setattr(rumble_stage.time, "sleep", lambda s: None)

    uploader = rumble_stage.RumbleUploader(db=db, headless=True)
    with pytest.raises(RuntimeError, match="stalled at 96%"):
        uploader.upload(vid)

    row = db.get_video(vid)
    assert row["status"] == "rendered"
    assert "stalled at 96%" in (row["last_error"] or "")


def test_rumble_upload_missing_media_does_not_retry(db, monkeypatch):
    vid = db.create_video("shorts", "Missing", duration_s=50)
    db.set_status(vid, "rendered", video_path="/nonexistent/short.mp4")

    sleeps = []
    monkeypatch.setattr(rumble_stage.time, "sleep", sleeps.append)

    uploader = rumble_stage.RumbleUploader(db=db, headless=True)
    with pytest.raises(FileNotFoundError):
        uploader.upload(vid)
    assert sleeps == []


def test_cmd_rumble_pauses_between_multiple_uploads(db, tmp_path, monkeypatch):
    for name in ("a.mp4", "b.mp4"):
        p = tmp_path / name
        p.write_bytes(b"\0" * 512)
        vid = db.create_video("longform", name, duration_s=60)
        db.set_status(vid, "rendered", video_path=str(p))

    sleeps = []
    uploaded = []

    class FakeUploader:
        def __init__(self, db, headless):
            pass

        def upload(self, video_id):
            uploaded.append(video_id)
            return True

    monkeypatch.setattr(cli, "get_db", lambda: db)
    monkeypatch.setattr("ytauto.pipeline.upload_rumble.RumbleUploader", FakeUploader)
    monkeypatch.setattr("time.sleep", sleeps.append)
    monkeypatch.setenv("DRY_RUN", "0")

    rc = cli.cmd_rumble(argparse.Namespace(headed=False, video_id=None, limit=None, force=True))
    assert rc == 0
    assert len(uploaded) == 2
    assert sleeps == [15]


def test_format_tags_normalises_json_and_csv():
    assert rumble_stage._format_tags('["space", "jwst", "black hole"]') == "space, jwst, black hole"
    assert rumble_stage._format_tags(["a", "b"]) == "a, b"
    assert rumble_stage._format_tags("history, battles") == "history, battles"
    assert rumble_stage._format_tags(None) == ""


def test_make_short_inherits_parent_description_and_tags(db, tmp_path, monkeypatch):
    import json

    src = tmp_path / "long.mp4"
    src.write_bytes(b"\0" * 4096)
    tid = db.add_topic("Battle of Plassey 1757", "rss", url="https://example.com/plassey")
    credits = json.dumps([
        {
            "title": "Plassey map",
            "creator": "Archivist",
            "license_name": "CC BY-SA 4.0",
            "credit": "Archivist / CC BY-SA 4.0",
            "source_page": "https://commons.wikimedia.org/wiki/File:Plassey.jpg",
        }
    ])
    vid = db.create_video(
        "longform",
        "Battle of Plassey 1757",
        description="How a single monsoon afternoon changed Indian history.",
        tags=["indian history", "plassey", "1757"],
        topic_id=tid,
        duration_s=120,
    )
    db.update_video(vid, image_credits=credits, narrator_voice="en-IN-NeerjaNeural")
    db.set_status(vid, "rendered", video_path=str(src))

    monkeypatch.setattr(shorts_stage.ff, "require", lambda: None)
    monkeypatch.setattr(shorts_stage.ff, "probe_duration", lambda p: 120.0 if p == src else 50.0)

    def _fake_ff_run(cmd, timeout=0):
        Path(cmd[-1]).write_bytes(b"\0" * 20_000)

    monkeypatch.setattr(shorts_stage.ff, "run", _fake_ff_run)
    monkeypatch.setattr(shorts_stage, "_media_dir", lambda: tmp_path)

    res = shorts_stage.make_short(vid, db=db)
    assert res.ok, res.error
    short_row = db.get_video(res.short_id)
    assert short_row["description"] == "How a single monsoon afternoon changed Indian history."
    assert '"indian history"' in short_row["tags"]
    assert '"shorts"' in short_row["tags"]
    assert short_row["topic_id"] == tid
    assert short_row["image_credits"] == credits
    assert short_row["narrator_voice"] == "en-IN-NeerjaNeural"

    from ytauto.config import get_settings
    from ytauto.pipeline.upload import _description
    from ytauto.policy import AI_DISCLOSURE

    full_desc = _description(short_row, db=db, settings=get_settings())
    assert "Image credits:" in full_desc
    assert "Plassey map" in full_desc
    assert "https://example.com/plassey" in full_desc
    assert AI_DISCLOSURE in full_desc


def test_rumble_upload_blocks_noncommercial_image_credits(db, tmp_path, monkeypatch):
    import json

    mp4 = tmp_path / "nc.mp4"
    mp4.write_bytes(b"\0" * 1024)
    vid = db.create_video("longform", "NC image video", duration_s=120)
    db.update_video(
        vid,
        image_credits=json.dumps([
            {
                "title": "NC photo",
                "creator": "Someone",
                "license_name": "CC BY-NC 4.0",
                "credit": "Someone / CC BY-NC 4.0",
            }
        ]),
    )
    db.set_status(vid, "rendered", video_path=str(mp4))

    called = []
    monkeypatch.setattr(rumble_stage.RumbleUploader, "_upload_once", lambda *a: called.append(a))

    uploader = rumble_stage.RumbleUploader(db=db, headless=True)
    with pytest.raises(ValueError, match="policy blocked"):
        uploader.upload(vid)

    assert called == []
    assert "forbids commercial use" in (db.get_video(vid)["policy_error"] or "")
