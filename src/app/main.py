"""Entry point da aplicação GUI (Sprint 01)."""

from __future__ import annotations

import contextlib
import logging
import sys
from pathlib import Path

from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication

from app import __version__
from app._metadata import AUTHOR, NAME, build_label
from app.gui.main_window import MainWindow
from app.logging_setup import is_dev_mode, setup_logging

logger = logging.getLogger("app.main")

# Recurso interno (só leitura): no .exe o PyInstaller o embute junto do pacote app.
ICON_PATH = Path(__file__).resolve().parent / "gui" / "assets" / "jtag_tester.png"


def _set_icon(app: QApplication) -> None:
    """Ícone da janela; no Windows, também o da barra de tarefas ao rodar via python."""
    if sys.platform == "win32":
        import ctypes

        with contextlib.suppress(Exception):     # sem ID próprio a barra mostra o do python.exe
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                "JTAGTester.BringupPlatform")
    if ICON_PATH.is_file():
        app.setWindowIcon(QIcon(str(ICON_PATH)))


def main() -> int:
    log_path = setup_logging()

    logger.info("Iniciando %s (build %s)", NAME, build_label())
    logger.info("Autor: %s", AUTHOR)
    logger.info("Modo: %s", "desenvolvimento" if is_dev_mode() else "produção")
    if log_path is not None:
        logger.info("Log de arquivo: %s", log_path)

    app = QApplication(sys.argv)
    app.setApplicationName("Bring-up Platform")
    app.setApplicationDisplayName(NAME)
    app.setApplicationVersion(__version__)
    _set_icon(app)

    window = MainWindow()
    window.show()
    logger.info("Janela principal aberta")

    code = app.exec()
    logger.info("Aplicação encerrada (exit=%d)", code)
    return code


if __name__ == "__main__":
    sys.exit(main())
