"""mpv için modern oynatıcı arayüzü: uosc (https://github.com/tomasklaen/uosc, LGPL-2.1).

uosc, uygulamaya özel bir klasöre (~/.local/share/ytrss/mpv-ui/uosc-<sürüm>) kurulur ve
yalnızca uygulamanın açtığı mpv'ye `--script` ile yüklenir; kullanıcının kendi mpv
ayarlarına (~/.config/mpv) dokunulmaz.

Kurulum sabit bir sürümü indirir ve SHA-256 özetini doğrular. Arşivden yalnızca Lua
betikleri, çeviriler ve yazı tipleri alınır: hazır çalıştırılabilir yardımcılar (ziggy;
pano ve dosya seçici için) kurulmaz. uosc'un kendini güncelleme bileşeni, uygulamanın
güncellemeyi yönettiğini bildiren bir yer tutucuyla değiştirilir.
"""
from __future__ import annotations

import hashlib
import io
import logging
import shutil
import zipfile
from pathlib import Path, PurePosixPath

import httpx

from .paths import data_dir

log = logging.getLogger(__name__)

UOSC_VERSION = "5.13.0"
UOSC_URL = f"https://github.com/tomasklaen/uosc/releases/download/{UOSC_VERSION}/uosc.zip"
UOSC_SHA256 = "4be9da3289285300fa374496c3f1bfd7bb20ac08e890d25bd5a06b28eebe4882"

_UPDATER_STUB = """-- YouTube Akış Okuyucu: uosc sürümü uygulama tarafından yönetilir.
-- Kendi kendini güncelleme (kullanıcının ~/.config/mpv klasörüne kurulum betiği
-- indirip çalıştırma) bu kopyada devre dışıdır. Güncellemek için: ytrss --update
local Updater = {}
function Updater:new()
\tmp.osd_message('uosc güncellemeleri YouTube Akış Okuyucu tarafından yönetilir (ytrss --update).', 5)
\treturn self
end
return Updater
"""


class MpvUiError(Exception):
    pass


def base_dir() -> Path:
    return data_dir() / "mpv-ui"


def install_dir(version: str = UOSC_VERSION) -> Path:
    return base_dir() / f"uosc-{version}"


def installed_dir() -> Path | None:
    """Kurulu ve kullanılabilir uosc klasörü (yoksa None)."""
    d = install_dir()
    ok = (d / "scripts" / "uosc" / "main.lua").is_file() and (d / "fonts").is_dir()
    return d if ok else None


def _allowed_member(name: str) -> PurePosixPath | None:
    """Arşivden çıkarılacak güvenli yol (yoksa None)."""
    p = PurePosixPath(name)
    if p.is_absolute() or ".." in p.parts or not p.parts or name.endswith("/"):
        return None
    if p.parts[0] == "fonts" and len(p.parts) == 2:
        return p
    if p.parts[:2] == ("scripts", "uosc") and "bin" not in p.parts[2:3]:
        return p
    return None


def extract(zip_bytes: bytes, dest: Path) -> int:
    """Arşivin izin verilen kısımlarını `dest` klasörüne çıkarır; dosya sayısını döndürür."""
    count = 0
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        for info in zf.infolist():
            rel = _allowed_member(info.filename)
            if rel is None:
                continue
            target = dest.joinpath(*rel.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out)
            count += 1
    updater = dest / "scripts" / "uosc" / "elements" / "Updater.lua"
    if updater.parent.is_dir():
        updater.write_text(_UPDATER_STUB, encoding="utf-8")
    if not (dest / "scripts" / "uosc" / "main.lua").is_file():
        raise MpvUiError("Arşivde uosc betiği bulunamadı.")
    return count


def install(zip_bytes: bytes | None = None, *, timeout: float = 60.0) -> Path:
    """uosc'u indirir (ya da verilen arşivi kullanır), doğrular ve kurar."""
    if zip_bytes is None:
        try:
            resp = httpx.get(UOSC_URL, follow_redirects=True, timeout=timeout)
            resp.raise_for_status()
        except httpx.HTTPError as e:
            raise MpvUiError(f"uosc indirilemedi: {e}") from e
        zip_bytes = resp.content
    digest = hashlib.sha256(zip_bytes).hexdigest()
    if digest != UOSC_SHA256:
        raise MpvUiError(f"uosc arşivinin özeti beklenenle uyuşmuyor ({digest[:12]}…); kurulmadı.")

    final = install_dir()
    staging = final.with_name(final.name + ".new")
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)
    try:
        n = extract(zip_bytes, staging)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    if final.exists():
        shutil.rmtree(final)
    staging.rename(final)
    # Eski sürüm klasörlerini temizle
    for old in base_dir().glob("uosc-*"):
        if old != final and old.is_dir():
            shutil.rmtree(old, ignore_errors=True)
    log.info("uosc %s kuruldu (%d dosya): %s", UOSC_VERSION, n, final)
    return final


def ensure_installed() -> tuple[bool, str]:
    """Kurulu değilse kurar. (başarılı mı, kullanıcıya gösterilecek ileti)."""
    if installed_dir() is not None:
        return True, f"uosc {UOSC_VERSION} zaten kurulu."
    try:
        path = install()
    except MpvUiError as e:
        return False, str(e)
    return True, f"uosc {UOSC_VERSION} kuruldu: {path}"
