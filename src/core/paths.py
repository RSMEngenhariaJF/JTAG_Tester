"""Pastas da aplicação, num lugar só.

Rodando do repositório, a raiz é a pasta do checkout (onde está o pyproject.toml).
Empacotada (PyInstaller), a raiz é a pasta do .exe: projetos, planos de teste,
macros, perfis de análise, placas, mapas de dispositivos, logs e instruments.json
ficam ao lado do executável, editáveis e preservados entre execuções.

Recursos internos só de leitura (stubs .bin, ícone) continuam vindo do pacote
(``importlib.resources`` / ``__file__``), que o PyInstaller embute no .exe.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Final

FROZEN: Final[bool] = bool(getattr(sys, "frozen", False))


def _root() -> Path:
    if FROZEN:
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]          # src/core/paths.py → raiz


ROOT: Final[Path] = _root()

PROJECTS_DIR: Final[Path] = ROOT / "projects"
TESTS_LIBRARY_DIR: Final[Path] = ROOT / "TESTES_PLATAFORMA"
DEVICES_DIR: Final[Path] = ROOT / "devices"
MACROS_DIR: Final[Path] = ROOT / "macros"
ANALYSIS_CONFIGS_DIR: Final[Path] = ROOT / "analysis_configs"
PRIVADA_DIR: Final[Path] = ROOT / "privada"
INSTRUMENTS_FILE: Final[Path] = ROOT / "instruments.json"
# Evidências das execuções (CSV, logs, gravações): dado local, não versionado
RESULTS_DIR: Final[Path] = ROOT / "resultados"
# No repositório as placas ficam em src/boards; no pacote, em <pasta do .exe>/boards.
BOARDS_DIR: Final[Path] = ROOT / "boards" if FROZEN else ROOT / "src" / "boards"
