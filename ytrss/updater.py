"""`ytrss --update`: kurulu kopyayı kaynak klasöründen günceller.

Qt veya diğer bağımlılıkları içe aktarmaz; böylece kurulumun Python ortamı bozuk olsa
bile (ör. sistem Python sürümü değiştiğinde) çalışabilir. Asıl işi kaynak klasördeki
`scripts/install_linux.py` yapar; bu modül yalnızca onu bulup sistem Python'u ile çalıştırır.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys

INSTALLER = Path("scripts") / "install_linux.py"


class UpdateError(Exception):
    pass


def find_installer(app_root: Path) -> tuple[Path, Path | None]:
    """(yükleyici betiği, kurulum klasörü) döndürür.

    `app_root` kaynak klasörse kurulum klasörü None'dır (yükleyicinin varsayılanı
    kullanılır); kurulu kopyaysa kaynak `installation.json` içinden okunur.
    """
    if (app_root / INSTALLER).is_file():
        return app_root / INSTALLER, None
    state_file = app_root / "installation.json"
    if not state_file.is_file():
        raise UpdateError(
            "Bu kurulumun kaynak klasörü bilinmiyor. Fedora RPM paketiyle kurduysanız "
            "yeni sürümü `sudo dnf install ./paket.rpm` ile kurun."
        )
    try:
        source = Path(json.loads(state_file.read_text(encoding="utf-8"))["source"])
    except (OSError, ValueError, KeyError) as e:
        raise UpdateError(f"installation.json okunamadı: {e}") from e
    installer = source / INSTALLER
    if not installer.is_file():
        raise UpdateError(
            f"Kaynak klasör bulunamadı: {source}\n"
            "Klasörü taşıdıysanız yeni konumunda `./install.sh` çalıştırın."
        )
    return installer, app_root


def build_command(app_root: Path, upgrade_deps: bool = False) -> list[str]:
    installer, prefix = find_installer(app_root)
    python = shutil.which("python3") or sys.executable
    cmd = [python, str(installer)]
    if prefix is not None:
        cmd += ["--prefix", str(prefix)]
    if upgrade_deps:
        cmd.append("--upgrade-deps")
    return cmd


def run(argv: list[str]) -> int:
    app_root = Path(__file__).resolve().parent.parent
    try:
        cmd = build_command(app_root, upgrade_deps="--upgrade-deps" in argv)
    except UpdateError as e:
        print(f"Güncellenemedi: {e}", file=sys.stderr)
        return 1
    sys.stdout.flush()
    os.execv(cmd[0], cmd)
    return 0  # ulaşılmaz
