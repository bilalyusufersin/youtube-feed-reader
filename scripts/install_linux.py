#!/usr/bin/env python3
"""Install or update the Linux source bundle in the current user's application directory.

Running it again updates an existing installation: the application code is mirrored
(removed modules do not linger), the Python environment is rebuilt only when the system
Python's minor version changed, and dependencies are installed only when they are
missing or requirements changed (or when --upgrade-deps is given).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import venv

COPIED_FILES = ["main.py", "requirements-runtime.txt", "README.md", "INSTALL_LINUX.md"]
COPIED_DIRS = ["ytrss", "docs"]
RUNTIME_IMPORTS = "import PySide6.QtWidgets, feedparser, httpx, yt_dlp"
IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", "*.bak")


def sync_files(source: Path, target: Path) -> None:
    """Copy the application into `target`; each code directory is replaced as a whole."""
    for relative in COPIED_FILES:
        shutil.copy2(source / relative, target / relative)
    for relative in COPIED_DIRS:
        dest = target / relative
        staging = target / f".{relative}.new"
        if staging.exists():
            shutil.rmtree(staging)
        shutil.copytree(source / relative, staging, ignore=IGNORE)
        if dest.exists():
            shutil.rmtree(dest)
        staging.rename(dest)


def venv_python_version(environment: Path) -> tuple[int, int] | None:
    """(major, minor) recorded in the environment's pyvenv.cfg, or None if unusable."""
    cfg = environment / "pyvenv.cfg"
    if not cfg.is_file() or not (environment / "bin/python").exists():
        return None
    for line in cfg.read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        if key.strip() in ("version", "version_info"):
            parts = value.strip().split(".")
            try:
                return int(parts[0]), int(parts[1])
            except (IndexError, ValueError):
                return None
    return None


def requirements_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_state(target: Path) -> dict:
    try:
        return json.loads((target / "installation.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def running_pids(target: Path) -> list[int]:
    """PIDs of processes running this installation's main.py."""
    needle = str(target / "main.py").encode()
    pids = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            cmdline = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        if needle in cmdline.split(b"\0"):
            pids.append(int(entry.name))
    return pids


def deps_importable(python: Path) -> bool:
    result = subprocess.run([str(python), "-c", RUNTIME_IMPORTS],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return result.returncode == 0


def main() -> int:
    parser = argparse.ArgumentParser(description="YouTube Akış Okuyucu — Linux kurulumu / güncellemesi")
    data_home = Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local/share")))
    parser.add_argument("--prefix", type=Path, default=data_home / "youtube-feed-reader", help="Kurulum klasörü")
    parser.add_argument("--no-desktop", action="store_true", help="Menü/masaüstü kısayolu oluşturma")
    parser.add_argument("--upgrade-deps", action="store_true",
                        help="Bağımlılıkları (ör. yt-dlp) en son sürüme yükselt")
    args = parser.parse_args()
    if not sys.platform.startswith("linux"):
        parser.error("Bu sürüm yalnızca Linux için hazırlanmıştır.")
    if sys.version_info < (3, 10):
        parser.error("Python 3.10 veya daha yeni bir sürüm gereklidir.")
    if os.geteuid() == 0:
        parser.error("Bu kullanıcı kurulumunu sudo olmadan çalıştırın.")

    source = Path(__file__).resolve().parents[1]
    target = args.prefix.expanduser().resolve()
    state = read_state(target)
    is_update = bool(state)
    target.mkdir(parents=True, exist_ok=True)
    print(f"{'Güncellenen' if is_update else 'Kurulum'} klasörü: {target}", flush=True)
    if target != source:
        sync_files(source, target)
        print("Uygulama dosyaları kopyalandı.", flush=True)

    environment = target / ".venv"
    python = environment / "bin/python"
    current = sys.version_info[:2]
    recorded = venv_python_version(environment)
    rebuilt = recorded != current
    if rebuilt:
        if recorded is not None:
            print(f"Python {recorded[0]}.{recorded[1]} → {current[0]}.{current[1]}: "
                  "Python ortamı yeniden kuruluyor…", flush=True)
        else:
            print("Python ortamı hazırlanıyor…", flush=True)
        # Existing system Qt packages can be reused; missing dependencies stay in the venv.
        venv.EnvBuilder(with_pip=True, system_site_packages=True, clear=True).create(environment)

    req = target / "requirements-runtime.txt"
    digest = requirements_digest(req)
    need_pip = (args.upgrade_deps or rebuilt or state.get("requirements_sha256") != digest
                or not deps_importable(python))
    if need_pip:
        print("Uygulama bağımlılıkları yükleniyor (internet bağlantısı gerekir)…", flush=True)
        cmd = [str(python), "-m", "pip", "install", "--disable-pip-version-check", "-r", str(req)]
        if args.upgrade_deps:
            cmd.insert(4, "--upgrade")
        subprocess.run(cmd, check=True)
    else:
        print("Bağımlılıklar güncel; yükleme atlandı.", flush=True)

    # mpv için uosc arayüzü (uygulamaya özel klasöre; zaten kuruluysa ağa çıkmaz).
    # Başarısız olursa kurulum durmaz: uygulama mpv'nin kendi arayüzüyle çalışır.
    result = subprocess.run([str(python), str(target / "main.py"), "--install-mpv-ui"],
                            capture_output=True, text=True)
    print((result.stdout or result.stderr).strip() or "uosc kurulumu denendi.", flush=True)

    launcher = Path.home() / ".local/bin/ytrss"
    if not args.no_desktop and (not is_update or not launcher.exists()):
        print("Uygulama menüsü ve masaüstü kısayolu hazırlanıyor…", flush=True)
        subprocess.run([str(python), str(target / "main.py"), "--install-desktop"], check=True)

    (target / "installation.json").write_text(json.dumps({
        "source": str(source), "installation": str(target), "requirements_sha256": digest,
    }, indent=2))

    if is_update:
        print("Güncelleme tamamlandı.", flush=True)
        if running_pids(target):
            print("Uygulama şu an açık: değişikliklerin geçerli olması için kapatıp yeniden açın.",
                  flush=True)
    else:
        print("Kurulum tamamlandı." if args.no_desktop else "Kurulum tamamlandı. Menüde: YouTube Akış Okuyucu",
              flush=True)
        print(f'Elle çalıştırma: "{python}" "{target / "main.py"}"', flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
