"""mpv ile oynatma, kalınan yeri izleme, bölümler ve SponsorBlock atlama.

mpv ayrı bir pencerede açılır; JSON IPC soketi üzerinden oynatma konumu ve süre
dinlenir. Oynatıcı kapanınca son konum (ya da videonun bitirildiği) bildirilir.
Aynı anda tek bir mpv penceresi yönetilir: başka bir video istenince önceki
kapatılır (konumu kaydedildikten sonra) ve yenisi açılır.

Dosya yüklenince uygulama, mpv'nin bölüm listesini kendi bildiği bölümlerle
(yt-dlp vermediyse açıklamadakiler) ve SponsorBlock aralıklarıyla tamamlar; böylece
hem uosc'un zaman çubuğunda hem mpv'nin bölüm menüsünde görünürler. SponsorBlock
aralıklarına normal oynatmayla girildiğinde sonuna atlanır.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

from PySide6 import QtCore, QtNetwork

from .chapters import format_clock
from .paths import cache_dir
from .sponsorblock import CATEGORIES as SPONSOR_CATEGORIES
from .youtube.urls import watch_url

log = logging.getLogger(__name__)

# Bu kadar saniyeden önce bırakılan oynatmalar "kalınan yer" olarak saklanmaz.
MIN_RESUME_SECONDS = 10
# Süre okunurken bitişe bu orandan fazla yaklaşıldıysa video izlenmiş sayılır.
COMPLETED_RATIO = 0.95
# Oynatma sürerken konum en sık bu aralıkla bildirilir (çökmeye karşı ara kayıt).
PROGRESS_INTERVAL_S = 10.0
# İki konum bildirimi arasında bundan büyük sıçrama kullanıcı atlaması sayılır;
# kullanıcı bir sponsor aralığının içine kendisi atladıysa atlama yapılmaz.
NATURAL_STEP_S = 2.5
# Dosya yüklendikten sonraki bu kadar konum bildirimi başlangıç konumlanması sayılır
# (mpv saniyede onlarca bildirim gönderir; bu süre saniyenin kesridir).
SETTLE_EVENTS = 5

QUALITY_CHOICES: list[tuple[str, int]] = [
    ("480p", 480), ("720p", 720), ("1080p", 1080), ("1440p", 1440),
    ("2160p (4K)", 2160), ("En iyi", 0),
]

_REQ_CHAPTERS = 100


def mpv_path() -> str | None:
    return shutil.which("mpv")


def ytdlp_path() -> str | None:
    """Uygulamanın kendi ortamındaki yt-dlp (genelde daha güncel), yoksa sistemdeki."""
    local = Path(sys.executable).parent / "yt-dlp"
    if local.is_file() and os.access(local, os.X_OK):
        return str(local)
    return shutil.which("yt-dlp")


def ipc_socket_path() -> Path:
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    base = Path(runtime) if runtime and os.path.isdir(runtime) else cache_dir()
    return base / f"ytrss-mpv-{os.getpid()}.sock"


def ytdl_format(max_height: int) -> str | None:
    if not max_height or max_height <= 0:
        return None
    h = int(max_height)
    return f"bestvideo[height<=?{h}]+bestaudio/best[height<=?{h}]/best"


def build_mpv_args(video_id: str, *, start: float | None, socket_path: Path,
                   max_height: int = 1080, title: str | None = None,
                   ytdl: str | None = None, ui_dir: Path | None = None) -> list[str]:
    args = [
        f"--input-ipc-server={socket_path}",
        "--force-window=immediate",
        "--no-resume-playback",  # kalınan yeri uygulama yönetir
        "--msg-level=all=error",  # yalnızca hatalar: uzun oynatmada çıktı birikmesin
    ]
    if start and start > 0:
        args.append(f"--start={int(start)}")
    fmt = ytdl_format(max_height)
    if fmt:
        args.append(f"--ytdl-format={fmt}")
    # -append tek bir anahtar=değer ekler; değerdeki virgüller bölünmez
    if ytdl:
        args.append(f"--script-opts-append=ytdl_hook-ytdl_path={ytdl}")
    if ui_dir is not None:
        args += [
            "--osc=no",
            "--osd-bar=no",
            f"--script={ui_dir / 'scripts' / 'uosc'}",
            f"--osd-fonts-dir={ui_dir / 'fonts'}",
            "--script-opts-append=uosc-languages=tr,en",
            "--script-opts-append=uosc-stream_quality_options=2160,1440,1080,720,480,360",
        ]
    if title:
        args.append(f"--force-media-title={title}")
    args.append(watch_url(video_id))
    return args


def mpv_error_summary(output: str, exit_code: int) -> str:
    """mpv/yt-dlp çıktısından kullanıcıya gösterilecek tek satırlık hata."""
    lines = [ln.strip() for ln in output.splitlines() if ln.strip()]
    for ln in reversed(lines):
        if "ERROR:" in ln:
            msg = ln.split("ERROR:", 1)[1].strip()
            # "[youtube] VIDEOID: Video unavailable" → "Video unavailable"
            if msg.startswith("[") and ": " in msg:
                msg = msg.split(": ", 1)[1]
            return msg
    return lines[-1] if lines else f"mpv çıkış kodu {exit_code}"


def is_completed(position: float | None, duration: float | None, eof: bool) -> bool:
    if eof:
        return True
    if position is None or not duration or duration <= 0:
        return False
    return position >= duration * COMPLETED_RATIO


def merge_chapter_list(mpv_chapters: list[dict] | None, app_chapters: list[dict] | None,
                       segments: list[dict] | None) -> list[dict]:
    """mpv'ye yazılacak bölüm listesi.

    Taban: mpv'nin (yt-dlp'den) bildiği bölümler, yoksa uygulamanın bildikleri.
    SponsorBlock aralıkları "… segment start (id)" / "… segment end (id)" çiftleri
    olarak eklenir (mpv_sponsorblock ile aynı biçim; uosc bunları renkli aralık
    olarak gösterir). Aralığın sonunda, o noktadaki asıl bölümün adı sürer.
    """
    base = [
        {"title": str(c.get("title") or ""), "time": float(c["time"])}
        for c in (mpv_chapters or []) if isinstance(c, dict) and "time" in c
        and not _is_segment_marker(str(c.get("title") or ""))
    ]
    if not base:
        base = [{"title": str(c.get("title") or ""), "time": float(c["start"])}
                for c in (app_chapters or []) if "start" in c]
    out = list(base)
    for seg in segments or []:
        sid = (seg.get("uuid") or "")[:8] or f"{int(seg['start'])}"
        label = SPONSOR_CATEGORIES.get(seg.get("category"), "Sponsor")
        out.append({"title": f"{label} segment start ({sid})", "time": float(seg["start"])})
        resumed = [c["title"] for c in base if c["time"] <= seg["end"]]
        end_title = f"{label} segment end ({sid})"
        if resumed and resumed[-1]:
            end_title += f" · {resumed[-1]}"
        out.append({"title": end_title, "time": float(seg["end"])})
    out.sort(key=lambda c: c["time"])
    return out


def _is_segment_marker(title: str) -> bool:
    t = title.lower()
    return "segment start (" in t or "segment end (" in t


def chapter_display_title(title: str) -> str | None:
    """Ekranda duyurulacak bölüm adı; SponsorBlock işaretleri için asıl bölüm adı ya da None."""
    if "segment start (" in title.lower():
        return None
    if "segment end (" in title.lower():
        return title.split(" · ", 1)[1] if " · " in title else None
    return title or None


@dataclass(slots=True)
class PlaybackResult:
    video_id: str
    position: int | None    # kalınan yer (saniye); izlendiyse veya çok erken bırakıldıysa None
    duration: int | None
    completed: bool


class MpvPlayer(QtCore.QObject):
    started = QtCore.Signal(str)                          # video_id
    progress = QtCore.Signal(str, int, object)            # video_id, konum, süre | None
    ended = QtCore.Signal(object)                         # PlaybackResult
    failed = QtCore.Signal(str, str)                      # video_id, hata mesajı
    segmentSkipped = QtCore.Signal(str, object)           # video_id, bölüm sözlüğü

    def __init__(self, parent: QtCore.QObject | None = None) -> None:
        super().__init__(parent)
        self._proc: QtCore.QProcess | None = None
        self._sock = QtNetwork.QLocalSocket(self)
        self._sock.readyRead.connect(self._on_ready_read)
        self._sock.connected.connect(self._on_connected)
        self._connect_timer = QtCore.QTimer(self)
        self._connect_timer.setInterval(150)
        self._connect_timer.timeout.connect(self._try_connect)
        self._socket_path = ipc_socket_path()
        self._buffer = b""
        self._pending: tuple | None = None
        self._reset_state(None)

    # --- durum -------------------------------------------------------------
    def _reset_state(self, video_id: str | None) -> None:
        self._video_id = video_id
        self._position: float | None = None
        self._duration: float | None = None
        self._eof = False
        self._last_progress_emit = 0.0
        self._clock = QtCore.QElapsedTimer()
        self._clock.start()
        self._app_chapters: list[dict] = []
        self._segments: list[dict] = []
        self._mpv_chapters: list[dict] | None = None  # dosya yüklenince mpv'den okunur
        self._chapter_titles: list[str] = []
        self._file_loaded = False
        self._announce_chapters = True
        self._max_height = 1080
        self._pos_events = 0       # dosya yüklendikten sonraki konum bildirimi sayısı
        self._user_seeked = False  # kullanıcı oynatma başladıktan sonra kendisi atladı mı
        self._last_skip: tuple[float, int] | None = None  # (aralık başı, ms) — çift atlamayı önler

    @staticmethod
    def available() -> bool:
        return mpv_path() is not None

    def is_running(self) -> bool:
        return self._proc is not None and self._proc.state() != QtCore.QProcess.ProcessState.NotRunning

    def current_video_id(self) -> str | None:
        return self._video_id if self.is_running() else None

    # --- dış arayüz --------------------------------------------------------
    def play(self, video_id: str, *, start: float | None = None, max_height: int = 1080,
             title: str | None = None, chapters: list[dict] | None = None,
             segments: list[dict] | None = None, ui_dir: Path | None = None) -> None:
        """`chapters`: [{"start", "title"}]; `segments`: SponsorBlock aralıkları (atlanacaklar)."""
        if self.is_running():
            if video_id == self._video_id:
                if start is not None:
                    self._send(["seek", float(start), "absolute"])
                if segments is not None:
                    self.set_segments(video_id, segments)
                return
            # Önce açık olanı kapat; konumu `ended` ile kaydedilir, sonra yenisi açılır.
            self._pending = (video_id, start, max_height, title, chapters, segments, ui_dir)
            self._request_quit()
            return
        self._launch(video_id, start, max_height, title, chapters, segments, ui_dir)

    def set_segments(self, video_id: str, segments: list[dict]) -> None:
        """SponsorBlock sonucu oynatma başladıktan sonra gelirse.

        O an bir aralığın içindeysek (ör. kalınan yer sponsorun ortasıysa) ve kullanıcı
        oraya kendisi atlamadıysa hemen atlanır.
        """
        if video_id != self._video_id:
            return
        self._segments = list(segments)
        self._apply_chapters()
        if self._position is not None and not self._user_seeked:
            seg = self._segment_at(self._position)
            if seg is not None:
                self._skip(seg)

    def set_quality(self, max_height: int) -> bool:
        """Açık videoyu yeni kaliteyle, bulunduğu saniyeden yeniden yükler."""
        if not self.is_running() or not self._video_id:
            return False
        self._max_height = max_height
        self._send(["set_property", "ytdl-format", ytdl_format(max_height) or "bestvideo+bestaudio/best"])
        pos = int(self._position or 0)
        self._file_loaded = False
        self._send(["loadfile", watch_url(self._video_id), "replace", -1, f"start={pos}"])
        self._osd(f"Kalite: {self._quality_label(max_height)} — yeniden yükleniyor…", 3000)
        return True

    def stop(self, wait_ms: int = 3000) -> None:
        """Uygulama kapanırken: mpv'yi düzgünce kapatır ki son konum bildirilsin."""
        self._pending = None
        if not self.is_running():
            return
        self._request_quit()
        assert self._proc is not None
        if not self._proc.waitForFinished(wait_ms):
            self._proc.kill()
            self._proc.waitForFinished(1000)

    @staticmethod
    def _quality_label(h: int) -> str:
        return next((lbl for lbl, v in QUALITY_CHOICES if v == h), f"{h}p")

    # --- süreç -------------------------------------------------------------
    def _launch(self, video_id: str, start, max_height: int, title: str | None,
                chapters, segments, ui_dir) -> None:
        exe = mpv_path()
        if exe is None:
            self.failed.emit(video_id, "mpv bulunamadı. Fedora'da: sudo dnf install mpv")
            return
        try:
            self._socket_path.unlink()
        except FileNotFoundError:
            pass
        self._reset_state(video_id)
        self._app_chapters = list(chapters or [])
        self._segments = list(segments or [])
        self._max_height = max_height
        self._announce_chapters = ui_dir is None  # uosc bölüm adını kendisi gösterir
        self._buffer = b""
        proc = QtCore.QProcess(self)
        proc.setProcessChannelMode(QtCore.QProcess.ProcessChannelMode.MergedChannels)
        proc.finished.connect(self._on_finished)
        proc.errorOccurred.connect(self._on_process_error)
        self._proc = proc
        args = build_mpv_args(video_id, start=start, socket_path=self._socket_path,
                              max_height=max_height, title=title, ytdl=ytdlp_path(),
                              ui_dir=ui_dir)
        log.info("mpv başlatılıyor: %s (arayüz: %s)", video_id, "uosc" if ui_dir else "mpv")
        proc.start(exe, args)
        self._connect_timer.start()
        self.started.emit(video_id)

    def _request_quit(self) -> None:
        if self._sock.state() == QtNetwork.QLocalSocket.LocalSocketState.ConnectedState:
            self._send(["quit"])
        elif self._proc is not None:
            self._proc.terminate()

    def _on_process_error(self, err: QtCore.QProcess.ProcessError) -> None:
        if err == QtCore.QProcess.ProcessError.FailedToStart and self._video_id:
            self._connect_timer.stop()
            self.failed.emit(self._video_id, "mpv başlatılamadı.")

    def _on_finished(self, exit_code: int, _status) -> None:
        self._connect_timer.stop()
        self._sock.abort()
        proc, self._proc = self._proc, None
        vid = self._video_id
        if vid is not None:
            if self._position is None and not self._eof and exit_code != 0:
                out = bytes(proc.readAll()).decode(errors="replace") if proc else ""
                self.failed.emit(vid, f"Video oynatılamadı: {mpv_error_summary(out, exit_code)}")
            else:
                self.ended.emit(self._result())
        if proc is not None:
            proc.deleteLater()
        try:
            self._socket_path.unlink()
        except FileNotFoundError:
            pass
        self._reset_state(None)
        if self._pending is not None:
            nxt, self._pending = self._pending, None
            self._launch(*nxt)

    def _result(self) -> PlaybackResult:
        assert self._video_id is not None
        dur = int(self._duration) if self._duration else None
        completed = is_completed(self._position, self._duration, self._eof)
        pos = None
        if not completed and self._position is not None and self._position >= MIN_RESUME_SECONDS:
            pos = int(self._position)
        return PlaybackResult(self._video_id, pos, dur, completed)

    # --- IPC ---------------------------------------------------------------
    def _try_connect(self) -> None:
        if not self.is_running():
            self._connect_timer.stop()
            return
        if self._clock.elapsed() > 30_000:
            self._connect_timer.stop()  # konum izlenemez ama oynatma sürer
            log.warning("mpv IPC soketine bağlanılamadı")
            return
        if self._socket_path.exists():
            self._sock.connectToServer(str(self._socket_path))

    def _on_connected(self) -> None:
        self._connect_timer.stop()
        self._send(["observe_property", 1, "time-pos"])
        self._send(["observe_property", 2, "duration"])
        self._send(["observe_property", 3, "chapter"])
        # IPC bağlanmadan dosya yüklenmiş olabilir: bölümleri yine de iste
        self._send(["get_property", "chapter-list"], request_id=_REQ_CHAPTERS)

    def _send(self, command: list, request_id: int | None = None) -> None:
        if self._sock.state() == QtNetwork.QLocalSocket.LocalSocketState.ConnectedState:
            msg: dict = {"command": command}
            if request_id is not None:
                msg["request_id"] = request_id
            self._sock.write(json.dumps(msg).encode() + b"\n")
            self._sock.flush()

    def _osd(self, text: str, ms: int = 2500) -> None:
        self._send(["show-text", text, ms])

    def _on_ready_read(self) -> None:
        self._buffer += bytes(self._sock.readAll())
        *lines, self._buffer = self._buffer.split(b"\n")
        for line in lines:
            if not line.strip():
                continue
            try:
                self.handle_message(json.loads(line))
            except ValueError:
                continue

    def handle_message(self, msg: dict) -> None:
        """mpv'den gelen tek bir IPC iletisini işler (testlerde doğrudan çağrılır)."""
        if msg.get("request_id") == _REQ_CHAPTERS and "event" not in msg:
            if msg.get("error") == "success":
                self._mpv_chapters = msg.get("data") or []
                self._file_loaded = True
                self._apply_chapters()
            return
        event = msg.get("event")
        if event == "property-change":
            name, data = msg.get("name"), msg.get("data")
            if name == "time-pos" and isinstance(data, (int, float)):
                prev, self._position = self._position, float(data)
                self._maybe_skip_segment(prev, self._position)
                self._maybe_emit_progress()
            elif name == "duration" and isinstance(data, (int, float)) and data > 0:
                self._duration = float(data)
            elif name == "chapter" and isinstance(data, int):
                self._announce_chapter(data)
        elif event == "file-loaded":
            # yt-dlp'nin verdiği bölümler okunur, sonra bizimkilerle birleştirilip yazılır
            self._mpv_chapters = None
            self._pos_events = 0
            self._send(["get_property", "chapter-list"], request_id=_REQ_CHAPTERS)
        elif event == "end-file" and msg.get("reason") == "eof":
            self._eof = True

    def _apply_chapters(self) -> None:
        if not self._file_loaded or self._mpv_chapters is None:
            return
        merged = merge_chapter_list(self._mpv_chapters, self._app_chapters, self._segments)
        self._chapter_titles = [c["title"] for c in merged]
        current = [{"title": c.get("title", ""), "time": c.get("time")} for c in self._mpv_chapters]
        if merged != current:
            self._send(["set_property", "chapter-list", merged])

    def _announce_chapter(self, index: int) -> None:
        if not self._announce_chapters or not (0 <= index < len(self._chapter_titles)):
            return
        title = chapter_display_title(self._chapter_titles[index])
        if not title:
            return
        real = [t for t in self._chapter_titles if not _is_segment_marker(t)]
        n = real.index(title) + 1 if title in real else None
        prefix = f"Bölüm {n}/{len(real)}: " if n else "Bölüm: "
        self._osd(prefix + title, 2500)

    def _segment_at(self, pos: float) -> dict | None:
        for seg in self._segments:
            if float(seg["start"]) <= pos < float(seg["end"]) - 0.5:
                return seg
        return None

    def _skip(self, seg: dict) -> None:
        start, end = float(seg["start"]), float(seg["end"])
        now = self._clock.elapsed()
        # Atlama eşzamansızdır: mpv birkaç bildirim daha eski konumu gönderebilir
        if self._last_skip and self._last_skip[0] == start and now - self._last_skip[1] < 3000:
            return
        self._last_skip = (start, now)
        self._send(["seek", end, "absolute"])
        self._position = end
        label = SPONSOR_CATEGORIES.get(seg.get("category"), "Sponsor")
        self._osd(f"⏭ {label} atlandı ({format_clock(end - start)})", 2500)
        if self._video_id:
            self.segmentSkipped.emit(self._video_id, seg)

    def _maybe_skip_segment(self, prev: float | None, pos: float) -> None:
        """Atlama kuralı:
        - Normal oynatmayla bir aralığa girildiyse atlanır.
        - Oynatma (kalınan yerden devam, kalite değişimi) bir aralığın içinden başladıysa atlanır.
        - Kullanıcı kendisi bir aralığın içine atladıysa atlanmaz.
        """
        self._pos_events += 1
        step = None if prev is None else pos - prev
        natural = step is not None and 0 <= step <= NATURAL_STEP_S
        # Dosya yeni yüklendi (ilk birkaç bildirim, saniyenin kesri): başlangıç konumlanması
        settling = self._pos_events <= SETTLE_EVENTS
        if not natural and prev is not None and not settling:
            self._user_seeked = True
        if not self._segments:
            return
        seg = self._segment_at(pos)
        if seg is None:
            return
        entered_naturally = natural and prev < float(seg["start"]) + 0.5
        started_inside = settling and not self._user_seeked
        if entered_naturally or started_inside:
            self._skip(seg)

    def _maybe_emit_progress(self) -> None:
        now = self._clock.elapsed() / 1000.0
        if self._video_id and now - self._last_progress_emit >= PROGRESS_INTERVAL_S:
            self._last_progress_emit = now
            self.progress.emit(self._video_id, int(self._position or 0),
                               int(self._duration) if self._duration else None)
