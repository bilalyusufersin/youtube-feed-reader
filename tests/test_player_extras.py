"""SponsorBlock, mpv bölüm aktarımı, kalite değişimi ve uosc kurulumu testleri."""
from __future__ import annotations

import hashlib
import io
import json
import os
import time
import zipfile
from pathlib import Path

import pytest
from PySide6 import QtWidgets

from ytrss import mpv_ui, sponsorblock
from ytrss.db import Database
from ytrss.player import (
    MpvPlayer,
    build_mpv_args,
    chapter_display_title,
    merge_chapter_list,
)
from ytrss.ui.dialogs import GlobalSettingsDialog
from ytrss.ui.theme import apply_dark_theme
from ytrss.youtube.http import NetError
from tests.test_playback import CID, FakePlayer, _db, _video, _window

SEG = {"start": 112.0, "end": 147.69, "category": "sponsor", "uuid": "1397bb858663d045"}


@pytest.fixture(scope="module")
def qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    apply_dark_theme(app)
    return app


# --- SponsorBlock -------------------------------------------------------------
def test_hash_prefix_and_parse_response():
    assert sponsorblock.hash_prefix("BujHGTGm23M") == hashlib.sha256(b"BujHGTGm23M").hexdigest()[:4]
    payload = [
        {"videoID": "otherVideo1", "segments": [{"segment": [1, 9], "category": "sponsor",
                                                 "actionType": "skip", "UUID": "x"}]},
        {"videoID": "BujHGTGm23M", "segments": [
            {"segment": [500, 520.4], "category": "outro", "actionType": "skip", "UUID": "b" * 64},
            {"segment": [112, 147.689], "category": "sponsor", "actionType": "skip", "UUID": "1397bb858663d04593"},
            {"segment": [30, 30.2], "category": "sponsor", "actionType": "skip", "UUID": "tiny"},
            {"segment": [60, 70], "category": "poi_highlight", "actionType": "poi", "UUID": "p"},
            {"segment": "bozuk", "category": "sponsor", "actionType": "skip"},
        ]},
    ]
    segs = sponsorblock.parse_response(payload, "BujHGTGm23M")
    assert segs == [SEG, {"start": 500.0, "end": 520.4, "category": "outro", "uuid": "b" * 16}]
    assert sponsorblock.filter_segments(segs, ["sponsor"]) == [SEG]
    assert sponsorblock.filter_segments(None, ["sponsor"]) == []


class _Resp:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


class _FakeHttp:
    def __init__(self, resp=None, exc=None):
        self.resp, self.exc, self.calls = resp, exc, []

    def get(self, url, **kw):
        self.calls.append((url, kw))
        if self.exc:
            raise self.exc
        return self.resp


def test_fetch_segments_sends_only_hash_prefix():
    http = _FakeHttp(_Resp(200, [{"videoID": "BujHGTGm23M", "segments": [
        {"segment": [112, 147.689], "category": "sponsor", "actionType": "skip", "UUID": "1397bb858663d045"}]}]))
    assert sponsorblock.fetch_segments(http, "BujHGTGm23M") == [SEG]
    url, kw = http.calls[0]
    assert url.endswith("/api/skipSegments/" + sponsorblock.hash_prefix("BujHGTGm23M"))
    assert "BujHGTGm23M" not in url and "BujHGTGm23M" not in json.dumps(kw["params"])
    assert sponsorblock.fetch_segments(_FakeHttp(_Resp(404, None)), "x") == []
    assert sponsorblock.fetch_segments(_FakeHttp(exc=NetError("yok", "not_found", 404)), "x") == []
    with pytest.raises(NetError):
        sponsorblock.fetch_segments(_FakeHttp(exc=NetError("ağ", "network")), "x")


def test_sponsor_cache(tmp_path):
    db = _db(tmp_path)
    _video(db, "vidSponsor1", duration=1012)
    row = db.video("vidSponsor1")
    assert sponsorblock.cached_segments(row) is None and not sponsorblock.cache_is_fresh(row)
    db.set_sponsor_segments("vidSponsor1", [SEG])
    row = db.video("vidSponsor1")
    assert sponsorblock.cached_segments(row) == [SEG]
    assert sponsorblock.cache_is_fresh(row)
    assert not sponsorblock.cache_is_fresh(row, now=time.time() + sponsorblock.CACHE_SECONDS + 1)
    db.set_sponsor_segments("vidSponsor1", [])
    assert sponsorblock.cached_segments(db.video("vidSponsor1")) == []  # "yok" da önbelleğe alınır


# --- bölümler -----------------------------------------------------------------
def test_merge_chapter_list():
    mpv_chs = [{"title": "Giriş", "time": 0.0}, {"title": "Sponsor: Abacus", "time": 112.0},
               {"title": "Riemann", "time": 147.0}]
    merged = merge_chapter_list(mpv_chs, [{"start": 0, "title": "Açıklamadan"}], [SEG])
    assert [c["title"] for c in merged] == [
        "Giriş", "Sponsor: Abacus", "Sponsor segment start (1397bb85)", "Riemann",
        "Sponsor segment end (1397bb85) · Riemann",
    ]
    # mpv'de bölüm yoksa uygulamanınkiler; daha önce eklenmiş işaretler tekrar edilmez
    app = [{"start": 0, "title": "A"}, {"start": 60, "title": "B"}]
    assert merge_chapter_list([], app, None) == [{"title": "A", "time": 0.0}, {"title": "B", "time": 60.0}]
    again = merge_chapter_list(merged, app, [SEG])
    assert again == merged
    assert chapter_display_title("Sponsor segment start (1397bb85)") is None
    assert chapter_display_title("Sponsor segment end (1397bb85) · Riemann") == "Riemann"
    assert chapter_display_title("Giriş") == "Giriş"


def test_build_mpv_args_with_uosc():
    args = build_mpv_args("dQw4w9WgXcQ", start=None, socket_path=Path("/s"), max_height=1080,
                          ytdl="/opt/yt-dlp", ui_dir=Path("/ui"))
    assert "--osc=no" in args and "--script=/ui/scripts/uosc" in args
    assert "--osd-fonts-dir=/ui/fonts" in args
    assert "--script-opts-append=uosc-languages=tr,en" in args
    assert "--script-opts-append=ytdl_hook-ytdl_path=/opt/yt-dlp" in args
    assert not any(a.startswith("--script-opts=") for a in args)
    assert "--osc=no" not in build_mpv_args("x", start=None, socket_path=Path("/s"))


class _RecordingPlayer(MpvPlayer):
    def __init__(self):
        super().__init__()
        self.sent: list[list] = []
        self.skipped: list = []
        self.segmentSkipped.connect(lambda vid, seg: self.skipped.append(seg))

    def _send(self, command, request_id=None):
        self.sent.append(command)


def test_player_writes_chapters_and_skips_segments(qapp):
    p = _RecordingPlayer()
    p._reset_state("BujHGTGm23M")
    p._app_chapters = [{"start": 0, "title": "Gidiş"}, {"start": 147, "title": "Riemann"}]
    p._segments = [SEG]

    # Dosya yüklendi, mpv'de (yt-dlp'den) bölüm yok → uygulama bölümleri + sponsor işaretleri yazılır
    p.handle_message({"event": "file-loaded"})
    assert p.sent[-1] == ["get_property", "chapter-list"]
    p.handle_message({"request_id": 100, "error": "success", "data": []})
    cmd = p.sent[-1]
    assert cmd[:2] == ["set_property", "chapter-list"]
    assert [c["title"] for c in cmd[2]][:3] == ["Gidiş", "Sponsor segment start (1397bb85)", "Riemann"]

    # Doğal oynatmayla aralığa girilince sonuna atlanır
    p.handle_message({"event": "property-change", "name": "time-pos", "data": 111.2})
    p.handle_message({"event": "property-change", "name": "time-pos", "data": 112.1})
    assert ["seek", 147.69, "absolute"] in p.sent
    assert p.skipped == [SEG]

    # Kullanıcı aralığın içine kendisi atlarsa atlanmaz
    p.sent.clear()
    for t in (148.2, 148.7, 149.2, 149.7):
        p.handle_message({"event": "property-change", "name": "time-pos", "data": t})
    p.handle_message({"event": "property-change", "name": "time-pos", "data": 130.0})
    p.handle_message({"event": "property-change", "name": "time-pos", "data": 130.4})
    assert not any(c[0] == "seek" for c in p.sent)

    # Bölüm değişince (mpv'nin kendi arayüzünde) ekranda başlık gösterilir; işaretler atlanır
    p.sent.clear()
    p.handle_message({"event": "property-change", "name": "chapter", "data": 2})
    assert p.sent[-1][:2] == ["show-text", "Bölüm 2/2: Riemann"]
    p.sent.clear()
    p.handle_message({"event": "property-change", "name": "chapter", "data": 1})
    assert p.sent == []

    # SponsorBlock sonucu sonradan gelirse bölümler yeniden yazılır
    p.set_segments("BujHGTGm23M", [])
    assert [c["title"] for c in p.sent[-1][2]] == ["Gidiş", "Riemann"]
    p.set_segments("baskaVideo1", [SEG])  # başka videonun sonucu yok sayılır
    assert len([c for c in p.sent if c[0] == "set_property"]) == 1


def _loaded_player(segments):
    p = _RecordingPlayer()
    p._reset_state("BujHGTGm23M")
    p._segments = list(segments)
    p.handle_message({"event": "file-loaded"})
    return p


def _tick(p, *times):
    for t in times:
        p.handle_message({"event": "property-change", "name": "time-pos", "data": t})


def test_skip_when_playback_starts_inside_segment(qapp):
    # Kalınan yer sponsorun ortası (ör. 112 sn, aralık 87–174): devam edince hemen atlanır
    seg = {"start": 87.67, "end": 174.06, "category": "sponsor", "uuid": "42f34ea1acd445b1"}
    p = _loaded_player([seg])
    _tick(p, 112.0)
    assert ["seek", 174.06, "absolute"] in p.sent and p.skipped == [seg]

    # mpv önce 0 bildirip sonra başlangıç noktasına gelse de aynı
    p = _loaded_player([seg])
    _tick(p, 0.0, 112.0, 112.3)
    assert p.skipped == [seg]


def test_skip_when_segments_arrive_late(qapp):
    seg = {"start": 87.67, "end": 174.06, "category": "sponsor", "uuid": "42f34ea1acd445b1"}
    p = _loaded_player([])
    _tick(p, 112.0, 112.4, 112.8, 113.2, 113.6, 114.0, 114.4)
    assert p.skipped == []
    p.set_segments("BujHGTGm23M", [seg])  # SponsorBlock sonucu geç geldi; hâlâ aralığın içindeyiz
    assert p.skipped == [seg]

    # Kullanıcı aralığın içine kendisi atladıysa, sonuç geç gelse de atlanmaz
    p = _loaded_player([])
    _tick(p, 10.0, 10.4, 10.8, 11.2, 11.6, 12.0, 120.0, 120.4)
    p.set_segments("BujHGTGm23M", [seg])
    assert p.skipped == []


def test_player_set_quality_reloads_at_position(qapp, monkeypatch):
    p = _RecordingPlayer()
    p._reset_state("BujHGTGm23M")
    p._position = 321.7
    monkeypatch.setattr(p, "is_running", lambda: True)
    assert p.set_quality(720)
    assert ["set_property", "ytdl-format", "bestvideo[height<=?720]+bestaudio/best[height<=?720]/best"] in p.sent
    assert ["loadfile", "https://www.youtube.com/watch?v=BujHGTGm23M", "replace", -1, "start=321"] in p.sent
    monkeypatch.setattr(p, "is_running", lambda: False)
    assert not p.set_quality(480)


# --- uosc kurulumu ------------------------------------------------------------
def _fake_uosc_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("scripts/uosc/main.lua", "-- uosc")
        zf.writestr("scripts/uosc/elements/Updater.lua", "-- gerçek güncelleyici")
        zf.writestr("scripts/uosc/intl/tr.json", "{}")
        zf.writestr("scripts/uosc/bin/ziggy-linux", "ELF")
        zf.writestr("fonts/uosc_icons.otf", "font")
        zf.writestr("../kacak.lua", "x")
        zf.writestr("/etc/mutlak.lua", "x")
        zf.writestr("README.md", "x")
    return buf.getvalue()


def test_uosc_install_extracts_safely(tmp_path, monkeypatch):
    monkeypatch.setenv("YTRSS_HOME", str(tmp_path / "home"))
    data = _fake_uosc_zip()
    with pytest.raises(mpv_ui.MpvUiError, match="özeti"):
        mpv_ui.install(data)
    assert mpv_ui.installed_dir() is None

    monkeypatch.setattr(mpv_ui, "UOSC_SHA256", hashlib.sha256(data).hexdigest())
    path = mpv_ui.install(data)
    assert mpv_ui.installed_dir() == path
    files = sorted(str(p.relative_to(path)) for p in path.rglob("*") if p.is_file())
    assert files == ["fonts/uosc_icons.otf", "scripts/uosc/elements/Updater.lua",
                     "scripts/uosc/intl/tr.json", "scripts/uosc/main.lua"]
    assert "ytrss --update" in (path / "scripts/uosc/elements/Updater.lua").read_text()
    assert not (tmp_path / "kacak.lua").exists()
    assert mpv_ui.ensure_installed()[0]


# --- arayüz -------------------------------------------------------------------
def test_ui_sponsorblock_flow_and_quality(qapp, tmp_path, monkeypatch):
    db = _db(tmp_path)
    _video(db, "BujHGTGm23M", duration=1012, description="00:00 Giriş\n02:27 Riemann")
    fetched: list[str] = []
    monkeypatch.setattr("ytrss.ui.main_window.MainWindow._fetch_sponsor_segments",
                        lambda self, vid: fetched.append(vid))
    win, player = _window(qapp, tmp_path, monkeypatch, db)
    assert win.middle.select_video("BujHGTGm23M")

    # Önbellek yok: oynatma hemen başlar (bölümlerle), SponsorBlock arka planda sorulur
    win.play_video("BujHGTGm23M")
    assert player.kwargs[-1]["segments"] == []
    assert [c["title"] for c in player.kwargs[-1]["chapters"]] == ["Giriş", "Riemann"]
    assert fetched == ["BujHGTGm23M"]

    outro = {"start": 990.0, "end": 1010.0, "category": "outro", "uuid": "o"}
    win._on_sponsor_segments("BujHGTGm23M", [SEG, outro])
    assert player.segment_updates[-1] == ("BujHGTGm23M", [SEG])  # yalnızca seçili kategoriler
    assert sponsorblock.cached_segments(db.video("BujHGTGm23M")) == [SEG, outro]
    assert win.detail.sponsor_label.isVisible()
    assert "1:52–2:27" in win.detail.sponsor_label.text()

    # Taze önbellekle tekrar sorulmaz; ağ hatası önbelleği bozmaz
    win.play_video("BujHGTGm23M", 0)
    assert player.kwargs[-1]["segments"] == [SEG] and fetched == ["BujHGTGm23M"]
    win._on_sponsor_segments("BujHGTGm23M", None)
    assert sponsorblock.cached_segments(db.video("BujHGTGm23M")) == [SEG, outro]

    # Kalite: oynayan video için yeniden yükleme, başka video için o kaliteyle başlatma
    win.detail._request_quality(720)
    assert player.quality_changes == [720]
    _video(db, "vidOther001", duration=100)
    win.change_quality("vidOther001", 480)
    assert player.calls[-1][0] == "vidOther001" and player.calls[-1][2] == 480
    assert fetched == ["BujHGTGm23M", "vidOther001"]

    # SponsorBlock kapalıysa ne sorulur ne atlanır
    db.set_setting("sponsorblock_enabled", 0)
    win.play_video("vidOther001")
    assert player.kwargs[-1]["segments"] == [] and fetched == ["BujHGTGm23M", "vidOther001"]
    win.close()


def test_ui_real_sponsorblock_worker_survives_repeated_plays_and_close(qapp, tmp_path, monkeypatch):
    """Gerçek arka plan iş parçacığıyla: art arda oynatma ve kapatma hata vermemeli."""
    from PySide6 import QtCore

    db = _db(tmp_path)
    for vid in ("vidSB000001", "vidSB000002", "vidSB000003"):
        _video(db, vid, duration=600)
    calls: list[str] = []

    def fake_fetch(http, video_id, cancel=None):
        calls.append(video_id)
        return [{"start": 10.0, "end": 20.0, "category": "sponsor", "uuid": video_id}]

    monkeypatch.setattr(sponsorblock, "fetch_segments", fake_fetch)
    win, player = _window(qapp, tmp_path, monkeypatch, db)

    def wait_workers():
        deadline = time.time() + 5
        while win._sponsor_workers and time.time() < deadline:
            qapp.processEvents(QtCore.QEventLoop.ProcessEventsFlag.AllEvents, 50)
        for _ in range(5):  # deleteLater ve kuyruklu sinyaller işlensin
            qapp.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
            qapp.processEvents()

    for vid in ("vidSB000001", "vidSB000002", "vidSB000003"):
        win.play_video(vid)
        wait_workers()
    assert calls == ["vidSB000001", "vidSB000002", "vidSB000003"]
    assert all(sponsorblock.cached_segments(db.video(v)) for v in calls)
    assert player.segment_updates[-1][0] == "vidSB000003"

    win.play_video("vidSB000003")  # taze önbellek: yeniden sorulmaz
    assert calls == ["vidSB000001", "vidSB000002", "vidSB000003"]
    win.close()  # silinmiş iş parçacığına dokunmamalı
    assert player.stopped and not win._sponsor_workers


def test_settings_dialog_saves_player_options(qapp, tmp_path, monkeypatch):
    monkeypatch.setenv("YTRSS_HOME", str(tmp_path / "home"))
    db = _db(tmp_path)
    dlg = GlobalSettingsDialog(db)
    assert dlg.btn_install_uosc.isVisibleTo(dlg)  # uosc kurulu değil
    assert dlg.sponsor_checks["sponsor"].isChecked() and not dlg.sponsor_checks["intro"].isChecked()
    dlg.sponsor_checks["intro"].setChecked(True)
    dlg.sponsor_checks["interaction"].setChecked(False)
    dlg.combo_mpv_ui.setCurrentIndex(dlg.combo_mpv_ui.findData("default"))
    dlg.combo_mpv_height.setCurrentIndex(dlg.combo_mpv_height.findData(720))
    dlg._save()
    assert db.get_setting("sponsorblock_categories") == ["sponsor", "selfpromo", "intro"]
    assert db.get_setting("mpv_ui") == "default"
    assert db.get_setting("mpv_max_height") == 720
