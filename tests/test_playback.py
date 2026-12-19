"""mpv ile oynatma, kalınan yer, bölümler ve Sonra İzle süre özeti testleri."""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import pytest
from PySide6 import QtCore, QtWidgets

from ytrss.chapters import (
    format_clock,
    format_total_duration,
    parse_description_chapters,
    video_chapters,
)
from ytrss.db import Database, ListQuery, build_list_sql
from ytrss.player import MpvPlayer, PlaybackResult, build_mpv_args, is_completed
from ytrss.ui.main_window import MainWindow
from ytrss.ui.theme import apply_dark_theme
from ytrss.ui.video_list import MiddlePane
from tests.test_core import FakeSource

CID = "UC_x5XG1OV2P6uZZ5FSM9Ttw"


@pytest.fixture(scope="module")
def qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    apply_dark_theme(app)
    return app


def _db(tmp_path: Path) -> Database:
    db = Database(tmp_path / "play.sqlite3")
    db.insert_channel(CID, "Kanal", "@kanal", None)
    return db


def _video(db: Database, vid: str, *, duration: int | None, published: int = 1794300000,
           description: str = "") -> None:
    db.upsert_video(video_id=vid, channel_id=CID, title=f"Başlık {vid}", description=description,
                    published_at=published, duration=duration)
    db.set_user_type(vid, "video")


# --- bölümler ve biçimlendirme ------------------------------------------------
def test_parse_description_chapters():
    desc = (
        "Bu videoda neler var:\n"
        "00:00 Giriş\n"
        "1:30 - Birinci konu\n"
        "▶ 12:05 İkinci konu\n"
        "Sponsor 1:00:00\n"
        "Fiyat 2:00 - 3:00 arası değişir\n"
        "https://example.com/watch?t=10:00\n"
    )
    chapters = parse_description_chapters(desc)
    assert [(c["start"], c["title"]) for c in chapters] == [
        (0, "Giriş"), (90, "Birinci konu"), (725, "İkinci konu"), (3600, "Sponsor"),
    ]
    # 0:00 ile başlamayan veya tek satırlık zaman damgaları bölüm sayılmaz
    assert parse_description_chapters("1:00 Bir\n2:00 İki") == []
    assert parse_description_chapters("00:00 Tek") == []
    assert parse_description_chapters(None) == []


def test_video_chapters_prefers_stored_and_formats():
    stored = [{"start": 0, "title": "A"}, {"start": 60, "title": "B"}]
    row = {"chapters_json": json.dumps(stored), "description": "00:00 X\n0:10 Y"}
    assert video_chapters(row) == stored
    assert [c["title"] for c in video_chapters({"chapters_json": None,
                                                "description": "00:00 X\n0:10 Y"})] == ["X", "Y"]
    assert format_clock(75) == "1:15"
    assert format_clock(3725) == "1:02:05"
    assert format_total_duration(12000) == "3 sa 20 dk"
    assert format_total_duration(2700) == "45 dk"
    assert format_total_duration(3600) == "1 sa"
    assert format_total_duration(20) == "1 dk'dan az"


# --- veritabanı -------------------------------------------------------------
def test_migration_adds_playback_columns(tmp_path):
    path = tmp_path / "old.sqlite3"
    Database(path)  # şema oluştur
    con = sqlite3.connect(path)
    for col in ("watch_position", "watch_position_at", "chapters_json"):
        con.execute(f"ALTER TABLE videos DROP COLUMN {col}")
    con.execute("UPDATE meta SET value='2' WHERE key='schema_version'")
    con.commit()
    con.close()

    db = Database(path)
    cols = {r["name"] for r in db.q("PRAGMA table_info(videos)")}
    assert {"watch_position", "watch_position_at", "chapters_json"} <= cols
    assert db.q1("SELECT value FROM meta WHERE key='schema_version'")[0] == "4"
    assert db.get_setting("mpv_max_height") == 1080
    assert db.get_setting("watch_later_sort") == "manual"


def test_watch_position_storage_and_clearing(tmp_path):
    db = _db(tmp_path)
    _video(db, "vidResume01", duration=None)
    db.set_watch_position("vidResume01", 754, 1800)
    row = db.video("vidResume01")
    assert row["watch_position"] == 754
    assert row["watch_position_at"] is not None
    assert row["duration"] == 1800  # oynatıcının bildirdiği süre eksik süreyi tamamlar

    db.set_watch_position("vidResume01", 900, 1)  # var olan süre ezilmez
    assert db.video("vidResume01")["duration"] == 1800

    db.set_watched("vidResume01", True)
    row = db.video("vidResume01")
    assert row["watch_position"] is None and row["is_watched"] == 1

    db.set_chapters("vidResume01", [{"start": 0, "title": "Giriş"}])
    assert json.loads(db.video("vidResume01")["chapters_json"])[0]["title"] == "Giriş"


def test_watch_later_sort_by_remaining_time(tmp_path):
    db = _db(tmp_path)
    _video(db, "vidLong0001", duration=3600)    # 60 dk, 50 dk'sı izlenmiş → kalan 10 dk
    _video(db, "vidMid00001", duration=1200)    # 20 dk
    _video(db, "vidShort001", duration=300)     # 5 dk
    _video(db, "vidUnknown1", duration=None)
    for vid in ("vidLong0001", "vidMid00001", "vidShort001", "vidUnknown1"):
        db.set_watch_later(vid, True)
    db.set_watch_position("vidLong0001", 3000)

    def order(sort: str) -> list[str]:
        sql, params = build_list_sql(ListQuery(node="watch_later", queue_sort=sort),
                                     db.visibility_defaults())
        return [r["video_id"] for r in db.q(sql, params)]

    assert order("manual") == ["vidLong0001", "vidMid00001", "vidShort001", "vidUnknown1"]
    assert order("shortest") == ["vidShort001", "vidLong0001", "vidMid00001", "vidUnknown1"]
    assert order("longest") == ["vidMid00001", "vidLong0001", "vidShort001", "vidUnknown1"]

    sql, params = build_list_sql(ListQuery(node="watch_later"), db.visibility_defaults())
    rows = db.q(sql, params)
    assert MiddlePane.queue_remaining_seconds(rows) == (600 + 1200 + 300, 1)
    db.set_watched("vidMid00001", True)
    rows = db.q(sql, params)
    assert MiddlePane.queue_remaining_seconds(rows) == (600 + 300, 1)


# --- oynatıcı mantığı ---------------------------------------------------------
def test_build_mpv_args():
    args = build_mpv_args("dQw4w9WgXcQ", start=125.7, socket_path=Path("/run/x.sock"),
                          max_height=720, title="Başlık", ytdl="/opt/yt-dlp")
    assert args[-1] == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    assert "--input-ipc-server=/run/x.sock" in args
    assert "--start=125" in args
    assert "--ytdl-format=bestvideo[height<=?720]+bestaudio/best[height<=?720]/best" in args
    assert "--script-opts-append=ytdl_hook-ytdl_path=/opt/yt-dlp" in args
    assert "--force-media-title=Başlık" in args
    plain = build_mpv_args("dQw4w9WgXcQ", start=None, socket_path=Path("/s"), max_height=0)
    assert not any(a.startswith(("--start", "--ytdl-format")) for a in plain)


def test_mpv_error_summary():
    from ytrss.player import mpv_error_summary

    out = ("[ytdl_hook] ERROR: [youtube] aaaaaaaaaaa: Video unavailable\n"
           "[ytdl_hook] youtube-dl failed: unexpected error occurred\n"
           "Failed to recognize file format.\n")
    assert mpv_error_summary(out, 2) == "Video unavailable"
    assert mpv_error_summary("", 2) == "mpv çıkış kodu 2"
    assert mpv_error_summary("Some error\n", 1) == "Some error"


def test_is_completed():
    assert is_completed(None, None, eof=True)
    assert is_completed(960, 1000, eof=False)
    assert not is_completed(900, 1000, eof=False)
    assert not is_completed(500, None, eof=False)


def test_player_tracks_ipc_messages(qapp):
    player = MpvPlayer()
    player._reset_state("vidIpc00001")
    player.handle_message({"event": "property-change", "name": "duration", "data": 1000.0})
    player.handle_message({"event": "property-change", "name": "time-pos", "data": 432.6})
    player.handle_message({"event": "property-change", "name": "time-pos", "data": None})
    assert player._result() == PlaybackResult("vidIpc00001", 432, 1000, False)

    player.handle_message({"event": "property-change", "name": "time-pos", "data": 4.0})
    assert player._result().position is None  # çok erken bırakıldı

    player.handle_message({"event": "end-file", "reason": "eof"})
    assert player._result() == PlaybackResult("vidIpc00001", None, 1000, True)


# --- arayüz -----------------------------------------------------------------
class FakePlayer(QtCore.QObject):
    started = QtCore.Signal(str)
    progress = QtCore.Signal(str, int, object)
    ended = QtCore.Signal(object)
    failed = QtCore.Signal(str, str)
    segmentSkipped = QtCore.Signal(str, object)

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple] = []
        self.kwargs: list[dict] = []
        self.segment_updates: list[tuple] = []
        self.quality_changes: list[int] = []
        self.playing: str | None = None
        self.stopped = False

    def available(self) -> bool:
        return True

    def current_video_id(self):
        return self.playing

    def play(self, video_id, *, start=None, max_height=1080, title=None, **kw):
        self.calls.append((video_id, start, max_height, title))
        self.kwargs.append(kw)
        self.playing = video_id
        self.started.emit(video_id)

    def set_segments(self, video_id, segments):
        self.segment_updates.append((video_id, segments))

    def set_quality(self, max_height):
        self.quality_changes.append(max_height)
        return True

    def stop(self, wait_ms: int = 3000):
        self.stopped = True


def _window(qapp, tmp_path, monkeypatch, db):
    monkeypatch.setenv("YTRSS_HOME", str(tmp_path / "xdg"))
    db.set_setting("mark_read_on_select", 0)
    db.set_setting("tray_enabled", 0)
    player = FakePlayer()
    win = MainWindow(db, source=FakeSource(), auto_start_sync=False, player=player)
    monkeypatch.setattr(win.thumbs, "get_or_fetch", lambda *_: None)
    monkeypatch.setattr(win.thumbs, "get_fitted",
                        lambda *_a, **_k: __import__("PySide6.QtGui").QtGui.QPixmap(112, 64))
    win.show()
    return win, player


def test_play_resume_progress_and_completion(qapp, tmp_path, monkeypatch):
    db = _db(tmp_path)
    desc = "00:00 Giriş\n05:00 Ana konu\n20:00 Kapanış"
    _video(db, "vidPlay0001", duration=1800, description=desc)
    win, player = _window(qapp, tmp_path, monkeypatch, db)

    assert win.middle.select_video("vidPlay0001")
    detail = win.detail
    assert detail.btn_play.isVisible() and detail.btn_play.text() == "▶ Oynat"
    assert not detail.resume_row.isVisible()
    assert detail.chapters_label.isVisible()
    assert "Ana konu" in detail.chapters_label.text()

    detail.btn_play.click()
    assert player.calls[-1] == ("vidPlay0001", None, 1080, "Başlık vidPlay0001")
    assert db.video("vidPlay0001")["is_read"] == 1  # oynatmak okundu sayılır

    player.progress.emit("vidPlay0001", 400, 1800)
    assert db.video("vidPlay0001")["watch_position"] == 400
    player.ended.emit(PlaybackResult("vidPlay0001", 754, 1800, False))
    assert db.video("vidPlay0001")["watch_position"] == 754
    assert detail.btn_play.text() == "▶ Devam Et"
    assert "12:34" in detail.btn_play.toolTip()
    assert detail.resume_row.isVisible()
    assert "12:34 / 30:00" in detail.resume_label.text()
    assert "▶ Ana konu" in detail.chapters_label.text()  # şu anki bölüm vurgulanır
    entry = win.middle.model._entries[win.middle.model.index_for_video("vidPlay0001").row()]
    assert entry.video["watch_position"] == 754  # liste çubuğu yeniden yükleme olmadan güncellenir

    # P kısayolu kalınan yerden devam eder; bölüme tıklamak o noktadan başlatır
    win.play_video("vidPlay0001")
    assert player.calls[-1][1] == 754
    detail._on_chapter_link("t:1200")
    assert player.calls[-1][1] == 1200
    detail.btn_restart.click()
    assert player.calls[-1][1] == 0

    player.ended.emit(PlaybackResult("vidPlay0001", None, 1800, True))
    row = db.video("vidPlay0001")
    assert row["is_watched"] == 1 and row["watch_position"] is None
    assert detail.btn_play.text() == "▶ Oynat"

    win.close()
    assert player.stopped


def test_watch_later_header_shows_remaining_and_sort(qapp, tmp_path, monkeypatch):
    db = _db(tmp_path)
    _video(db, "vidQueueA01", duration=3600)
    _video(db, "vidQueueB01", duration=600)
    for vid in ("vidQueueA01", "vidQueueB01"):
        db.set_watch_later(vid, True)
    db.set_watch_position("vidQueueA01", 1800)
    win, _player = _window(qapp, tmp_path, monkeypatch, db)

    win.middle.set_node("watch_later")
    assert win.middle.queue_bar.isVisible()
    assert win.middle.count_label.text() == "2 içerik"
    assert win.middle.queue_info_label.text() == "Kalan: 40 dk"
    assert win.middle.model.all_video_ids() == ["vidQueueA01", "vidQueueB01"]
    assert win.middle.model.is_watch_later_mode()  # elle sırada sürükleme açık

    win.middle.queue_sort_combo.setCurrentIndex(win.middle.queue_sort_combo.findData("shortest"))
    assert win.middle.model.all_video_ids() == ["vidQueueB01", "vidQueueA01"]
    assert not win.middle.model.is_watch_later_mode()  # süreye göre sıralamada sürükleme kapalı
    assert db.get_setting("watch_later_sort") == "shortest"

    win.middle.set_node("all")
    assert not win.middle.queue_bar.isVisible()
    assert win.middle.count_label.text() == "2 içerik"
    win.close()
