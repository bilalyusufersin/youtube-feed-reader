"""Video bölümleri (chapters) ve süre biçimlendirme yardımcıları.

Bölümler önce yt-dlp'nin bildirdiği listeden (``chapters_json``) alınır; yoksa
açıklamadaki zaman damgalarından YouTube'un kurallarına yakın biçimde çıkarılır:
ilk bölüm 0:00'da başlar, en az iki bölüm vardır ve zamanlar artan sıradadır.
"""
from __future__ import annotations

import json
import re

_TIMESTAMP_RE = re.compile(r"(?<![\d:])(?:(\d{1,2}):)?(\d{1,2}):(\d{2})(?![\d:])")
_EDGE_JUNK = " \t-–—:|•·▶►→>)]([*"


def parse_timestamp(text: str) -> int | None:
    m = _TIMESTAMP_RE.fullmatch(text.strip())
    if not m:
        return None
    h, mnt, sec = int(m.group(1) or 0), int(m.group(2)), int(m.group(3))
    if sec >= 60 or (m.group(1) and mnt >= 60):
        return None
    return h * 3600 + mnt * 60 + sec


def parse_description_chapters(description: str | None) -> list[dict]:
    """Açıklamadaki "00:00 Giriş" biçimli satırlardan bölüm listesi çıkarır."""
    chapters: list[dict] = []
    for line in (description or "").splitlines():
        m = _TIMESTAMP_RE.search(line)
        if not m:
            continue
        start = parse_timestamp(m.group(0))
        if start is None:
            continue
        title = (line[:m.start()] + " " + line[m.end():]).strip(_EDGE_JUNK).strip()
        # Satırda başka zaman damgası varsa (ör. "1:00 - 2:00 arası") bölüm başlığı değildir
        if _TIMESTAMP_RE.search(title):
            continue
        if chapters and start <= chapters[-1]["start"]:
            continue
        chapters.append({"start": start, "title": title})
    if len(chapters) < 2 or chapters[0]["start"] != 0:
        return []
    return chapters


def video_chapters(row: dict) -> list[dict]:
    """Kayıtlı yt-dlp bölümleri, yoksa açıklamadan çıkarılan bölümler."""
    raw = row.get("chapters_json")
    if raw:
        try:
            stored = json.loads(raw)
        except ValueError:
            stored = None
        if isinstance(stored, list):
            out = [c for c in stored
                   if isinstance(c, dict) and isinstance(c.get("start"), int)]
            if out:
                return out
    return parse_description_chapters(row.get("description"))


def format_clock(seconds: int | float | None) -> str:
    """12:34 veya 1:02:45 biçiminde saat gösterimi."""
    s = max(0, int(seconds or 0))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def format_total_duration(seconds: int) -> str:
    """Toplam süre özeti: "3 sa 20 dk", "45 dk", "1 dk'dan az"."""
    minutes = max(0, int(seconds)) // 60
    h, m = divmod(minutes, 60)
    if h and m:
        return f"{h} sa {m} dk"
    if h:
        return f"{h} sa"
    if m:
        return f"{m} dk"
    return "1 dk'dan az"
