"""Kurulum güncelleme (`scripts/install_linux.py`, `ytrss --update`) testleri."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from ytrss import updater

ROOT = Path(__file__).resolve().parents[1]


def _load_installer():
    spec = importlib.util.spec_from_file_location("install_linux", ROOT / "scripts" / "install_linux.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def installer():
    return _load_installer()


def _make_source(root: Path) -> Path:
    src = root / "src"
    (src / "ytrss" / "ui").mkdir(parents=True)
    (src / "ytrss" / "__pycache__").mkdir()
    (src / "docs").mkdir()
    for name in ("main.py", "requirements-runtime.txt", "README.md", "INSTALL_LINUX.md"):
        (src / name).write_text(name)
    (src / "ytrss" / "sync.py").write_text("new")
    (src / "ytrss" / "ui" / "w.py").write_text("ui")
    (src / "ytrss" / "__pycache__" / "x.pyc").write_text("cache")
    (src / "docs" / "a.md").write_text("doc")
    return src


def test_sync_files_mirrors_code_and_drops_stale_modules(tmp_path, installer):
    src = _make_source(tmp_path)
    dst = tmp_path / "dst"
    (dst / "ytrss").mkdir(parents=True)
    (dst / "ytrss" / "sync.py").write_text("old")
    (dst / "ytrss" / "removed_module.py").write_text("stale")
    (dst / "ytrss" / "sync.py.bak").write_text("backup")
    (dst / ".venv").mkdir()
    (dst / ".venv" / "keep").write_text("venv")

    installer.sync_files(src, dst)

    assert (dst / "ytrss" / "sync.py").read_text() == "new"
    assert (dst / "ytrss" / "ui" / "w.py").read_text() == "ui"
    assert not (dst / "ytrss" / "removed_module.py").exists()
    assert not (dst / "ytrss" / "sync.py.bak").exists()
    assert not (dst / "ytrss" / "__pycache__").exists()
    assert (dst / "docs" / "a.md").exists()
    assert (dst / ".venv" / "keep").read_text() == "venv"  # Python ortamına dokunulmaz
    assert not (dst / ".ytrss.new").exists()


def test_venv_python_version(tmp_path, installer):
    env = tmp_path / ".venv"
    assert installer.venv_python_version(env) is None
    (env / "bin").mkdir(parents=True)
    (env / "bin" / "python").write_text("")
    (env / "pyvenv.cfg").write_text("home = /usr/bin\nversion = 3.15.2\n")
    assert installer.venv_python_version(env) == (3, 15)
    (env / "pyvenv.cfg").write_text("home = /usr/bin\nversion_info = 3.14.0.final.0\n")
    assert installer.venv_python_version(env) == (3, 14)


def test_find_installer_from_source_tree():
    installer_path, prefix = updater.find_installer(ROOT)
    assert installer_path == ROOT / "scripts" / "install_linux.py"
    assert prefix is None


def test_find_installer_from_installed_copy(tmp_path):
    src = tmp_path / "src"
    (src / "scripts").mkdir(parents=True)
    (src / "scripts" / "install_linux.py").write_text("")
    inst = tmp_path / "inst"
    inst.mkdir()
    (inst / "installation.json").write_text(json.dumps({"source": str(src), "installation": str(inst)}))

    cmd = updater.build_command(inst, upgrade_deps=True)
    assert cmd[1:] == [str(src / "scripts" / "install_linux.py"), "--prefix", str(inst), "--upgrade-deps"]


def test_find_installer_reports_missing_source(tmp_path):
    inst = tmp_path / "inst"
    inst.mkdir()
    with pytest.raises(updater.UpdateError, match="kaynak klasörü bilinmiyor"):
        updater.find_installer(inst)
    (inst / "installation.json").write_text(json.dumps({"source": str(tmp_path / "moved")}))
    with pytest.raises(updater.UpdateError, match="Kaynak klasör bulunamadı"):
        updater.find_installer(inst)
