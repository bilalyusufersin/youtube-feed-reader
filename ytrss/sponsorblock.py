"""SponsorBlock: videodaki sponsor ve benzeri bölümleri atlamak için.

Gizlilik: sunucuya video kimliği gönderilmez. Kimliğin SHA-256 özetinin ilk 4
karakteri gönderilir; sunucu bu öneke uyan tüm videoların bölümlerini döner ve
eşleştirme burada yapılır (k-anonimlik). Veri topluluk katkısıdır:
https://sponsor.ajay.app
"""
from __future__ import annotations

import hashlib
import json
import logging
import time

from .youtube.http import Http, NetError

log = logging.getLogger(__name__)

API_URL = "https://sponsor.ajay.app/api/skipSegments/{prefix}"
HASH_PREFIX_LEN = 4
CACHE_SECONDS = 6 * 3600  # topluluk yeni bölüm ekleyebilir; önbellek bu süreden eskiyse yeniden sorulur

# Atlanabilen kategoriler ve Türkçe adları (sıra ayarlar penceresindeki sıradır)
CATEGORIES: dict[str, str] = {
    "sponsor": "Sponsor",
    "selfpromo": "Kendi tanıtımı / ürün",
    "interaction": "Abone ol, beğen hatırlatması",
    "intro": "Giriş animasyonu",
    "outro": "Bitiş / kapanış",
    "preview": "Önizleme / özet",
    "filler": "Konu dışı dolgu",
    "music_offtopic": "Müzik videosunda müzik dışı kısım",
}
DEFAULT_CATEGORIES = ["sponsor", "selfpromo", "interaction"]


def hash_prefix(video_id: str) -> str:
    return hashlib.sha256(video_id.encode()).hexdigest()[:HASH_PREFIX_LEN]


def parse_response(payload, video_id: str) -> list[dict]:
    """API yanıtından yalnızca bu videonun "skip" bölümlerini çıkarır."""
    out: list[dict] = []
    for item in payload if isinstance(payload, list) else []:
        if not isinstance(item, dict) or item.get("videoID") != video_id:
            continue
        for seg in item.get("segments") or []:
            try:
                start, end = (float(x) for x in seg["segment"])
            except (KeyError, TypeError, ValueError):
                continue
            category = seg.get("category")
            if seg.get("actionType", "skip") != "skip" or category not in CATEGORIES:
                continue
            if end - start < 0.5:
                continue
            out.append({
                "start": round(start, 2),
                "end": round(end, 2),
                "category": category,
                "uuid": str(seg.get("UUID") or "")[:16],
            })
    out.sort(key=lambda s: s["start"])
    return out


def fetch_segments(http: Http, video_id: str, cancel=None) -> list[dict]:
    """Tüm atlanabilen kategorilerin bölümlerini getirir (kategori süzmesi oynatırken yapılır)."""
    params = {
        "categories": json.dumps(list(CATEGORIES)),
        "actionTypes": json.dumps(["skip"]),
    }
    try:
        resp = http.get(API_URL.format(prefix=hash_prefix(video_id)), params=params,
                        cancel=cancel, ok_statuses=(200, 404))
    except NetError as e:
        if e.kind == "not_found":
            return []
        raise
    if resp.status_code == 404:  # bu önekte hiç bölüm yok
        return []
    try:
        return parse_response(resp.json(), video_id)
    except ValueError as e:
        raise NetError(f"SponsorBlock yanıtı okunamadı: {e}", "http") from e


def cached_segments(row) -> list[dict] | None:
    """Önbellekteki bölümler; hiç sorulmadıysa None."""
    raw = row["sponsor_json"] if row is not None else None
    if raw is None:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, list) else None


def cache_is_fresh(row, now: float | None = None) -> bool:
    checked = row["sponsor_checked_at"] if row is not None else None
    return checked is not None and (now or time.time()) - checked < CACHE_SECONDS


def filter_segments(segments: list[dict] | None, categories) -> list[dict]:
    wanted = set(categories or [])
    return [s for s in segments or [] if s.get("category") in wanted]
