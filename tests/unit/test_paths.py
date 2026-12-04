"""core.paths: raiz no repositório e na pasta do .exe (PyInstaller).

Execução:
    pytest tests/unit/test_paths.py -v
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

import core.paths

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture
def reload_paths(monkeypatch):
    yield lambda: importlib.reload(core.paths)
    monkeypatch.undo()                      # desfaz sys.frozen/executable antes de recarregar
    importlib.reload(core.paths)            # volta ao modo repositório para os outros testes


def test_repo_layout() -> None:
    assert core.paths.FROZEN is False
    assert core.paths.ROOT == REPO
    assert (core.paths.ROOT / "pyproject.toml").is_file()
    assert core.paths.BOARDS_DIR == REPO / "src" / "boards"
    assert core.paths.TESTS_LIBRARY_DIR == REPO / "TESTES_PLATAFORMA"


def test_frozen_layout_uses_exe_folder(monkeypatch, tmp_path, reload_paths) -> None:
    exe = tmp_path / "JTAG_Tester" / "JTAG_Tester.exe"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    p = reload_paths()
    assert p.FROZEN is True
    assert exe.parent.resolve() == p.ROOT
    assert exe.parent.resolve() / "projects" == p.PROJECTS_DIR
    assert exe.parent.resolve() / "boards" == p.BOARDS_DIR
    assert exe.parent.resolve() / "instruments.json" == p.INSTRUMENTS_FILE


def test_modules_share_the_same_root() -> None:
    from core.instruments import registry
    from core.project import loader
    from hal import afmap
    from tests_builtin import plan

    root = core.paths.ROOT
    assert root == plan.REPO_ROOT and root / "TESTES_PLATAFORMA" == plan.LIBRARY_DIR
    assert root / "projects" == loader._PROJECTS_DIR
    assert root / "devices" == afmap.DEVICES_DIR
    assert root / "instruments.json" == registry._DEFAULT_PATH   # não depende mais do CWD
