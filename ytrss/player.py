"""mpv ile oynatma ve kalınan yeri izleme.

mpv ayrı bir pencerede açılır; JSON IPC soketi üzerinden oynatma konumu ve süre
dinlenir. Oynatıcı kapanınca son konum (ya da videonun bitirildiği) bildirilir.
Aynı anda tek bir mpv penceresi yönetilir: başka bir video istenince önceki
kapatılır (konumu kaydedildikten sonra) ve yenisi açılır.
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

from .paths import cache_dir
from .youtube.urls import watch_url

log = logging.getLogger(__name__)

# Bu kadar saniyeden önce bırakılan oynatmalar "kalınan yer" olarak saklanmaz.
MIN_RESUME_SECONDS = 10
# Süre okunurken bitişe bu orandan fazla yaklaşıldıysa video izlenmiş sayılır.
COMPLETED_RATIO = 0.95
# Oynatma sürerken konum en sık bu aralıkla bildirilir (çökmeye karşı ara kayıt).
PROGRESS_INTERVAL_S = 10.0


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


def build_mpv_args(video_id: str, *, start: float | None, socket_path: Path,
                   max_height: int = 1080, title: str | None = None,
                   ytdl: str | None = None) -> list[str]:
    args = [
        f"--input-ipc-server={socket_path}",
        "--force-window=immediate",
        "--no-resume-playback",  # kalınan yeri uygulama yönetir
        "--msg-level=all=error",  # yalnızca hatalar: uzun oynatmada çıktı birikmesin
    ]
    if start and start > 0:
        args.append(f"--start={int(start)}")
    if max_height and max_height > 0:
        h = int(max_height)
        args.append(f"--ytdl-format=bestvideo[height<=?{h}]+bestaudio/best[height<=?{h}]/best")
    if ytdl:
        args.append(f"--script-opts=ytdl_hook-ytdl_path={ytdl}")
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

    @staticmethod
    def available() -> bool:
        return mpv_path() is not None

    def is_running(self) -> bool:
        return self._proc is not None and self._proc.state() != QtCore.QProcess.ProcessState.NotRunning

    def current_video_id(self) -> str | None:
        return self._video_id if self.is_running() else None

    # --- dış arayüz --------------------------------------------------------
    def play(self, video_id: str, *, start: float | None = None, max_height: int = 1080,
             title: str | None = None) -> None:
        if self.is_running():
            if video_id == self._video_id:
                if start is not None:
                    self._send(["seek", float(start), "absolute"])
                return
            # Önce açık olanı kapat; konumu `ended` ile kaydedilir, sonra yenisi açılır.
            self._pending = (video_id, start, max_height, title)
            self._request_quit()
            return
        self._launch(video_id, start, max_height, title)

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

    # --- süreç -------------------------------------------------------------
    def _launch(self, video_id: str, start, max_height: int, title: str | None) -> None:
        exe = mpv_path()
        if exe is None:
            self.failed.emit(video_id, "mpv bulunamadı. Fedora'da: sudo dnf install mpv")
            return
        try:
            self._socket_path.unlink()
        except FileNotFoundError:
            pass
        self._reset_state(video_id)
        self._buffer = b""
        proc = QtCore.QProcess(self)
        proc.setProcessChannelMode(QtCore.QProcess.ProcessChannelMode.MergedChannels)
        proc.finished.connect(self._on_finished)
        proc.errorOccurred.connect(self._on_process_error)
        self._proc = proc
        args = build_mpv_args(video_id, start=start, socket_path=self._socket_path,
                              max_height=max_height, title=title, ytdl=ytdlp_path())
        log.info("mpv başlatılıyor: %s", video_id)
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

    def _send(self, command: list) -> None:
        if self._sock.state() == QtNetwork.QLocalSocket.LocalSocketState.ConnectedState:
            self._sock.write(json.dumps({"command": command}).encode() + b"\n")
            self._sock.flush()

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
        event = msg.get("event")
        if event == "property-change":
            name, data = msg.get("name"), msg.get("data")
            if name == "time-pos" and isinstance(data, (int, float)):
                self._position = float(data)
                self._maybe_emit_progress()
            elif name == "duration" and isinstance(data, (int, float)) and data > 0:
                self._duration = float(data)
        elif event == "end-file" and msg.get("reason") == "eof":
            self._eof = True

    def _maybe_emit_progress(self) -> None:
        now = self._clock.elapsed() / 1000.0
        if self._video_id and now - self._last_progress_emit >= PROGRESS_INTERVAL_S:
            self._last_progress_emit = now
            self.progress.emit(self._video_id, int(self._position or 0),
                               int(self._duration) if self._duration else None)
