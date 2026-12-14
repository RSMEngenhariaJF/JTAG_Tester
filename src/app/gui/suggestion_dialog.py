"""Botão 💡 "Sugerir alteração" e a janela onde a sugestão é escrita."""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from core import suggestions


class SuggestionDialog(QDialog):
    def __init__(self, where: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Sugerir alteração")
        self.resize(560, 360)
        lay = QVBoxLayout(self)
        info = QLabel("Anote o que gostaria de mudar no programa. A sugestão fica salva em "
                      "<code>sugestoes/sugestoes.md</code> para ser tratada na próxima rodada "
                      "de desenvolvimento.")
        info.setWordWrap(True)
        lay.addWidget(info)
        form = QFormLayout()
        self.where = QLineEdit(where)
        self.where.setPlaceholderText("tela ou função (ex.: Analisador de trace — gráfico)")
        self.priority = QComboBox()
        self.priority.addItems(list(suggestions.PRIORITIES))
        self.text = QPlainTextEdit()
        self.text.setPlaceholderText("O que mudar e por quê (ex.: mostrar a duração de cada "
                                     "trecho direto no gráfico)")
        form.addRow("Onde", self.where)
        form.addRow("Prioridade", self.priority)
        form.addRow("Sugestão", self.text)
        lay.addLayout(form)
        abertas = suggestions.open_count()
        self.count = QLabel(f"{abertas} sugestão(ões) em aberto" if abertas else "")
        lay.addWidget(self.count)
        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Save
                                | QDialogButtonBox.StandardButton.Cancel)
        ver = QPushButton("Ver sugestões salvas")
        ver.clicked.connect(self._open_file)
        btns.addButton(ver, QDialogButtonBox.ButtonRole.ActionRole)
        btns.accepted.connect(self._save)
        btns.rejected.connect(self.reject)
        lay.addWidget(btns)

    def _save(self) -> None:
        try:
            suggestions.add(self.where.text(), self.text.toPlainText(),
                            self.priority.currentText())
        except (ValueError, OSError) as exc:
            QMessageBox.warning(self, "Sugestão", str(exc))
            return
        self.accept()

    def _open_file(self) -> None:
        if not suggestions.FILE.exists():
            QMessageBox.information(self, "Sugestões", "Nenhuma sugestão salva ainda.")
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(suggestions.FILE)))


def suggestion_button(parent: QWidget, where: Callable[[], str]) -> QToolButton:
    """Botão 💡 que abre a janela já com o contexto atual em "Onde"."""
    btn = QToolButton(parent)
    btn.setText("💡 Sugerir alteração")
    btn.setToolTip("Anotar uma sugestão de alteração para a próxima rodada de desenvolvimento")
    btn.setAutoRaise(True)

    def _open() -> None:
        dlg = SuggestionDialog(where(), parent)
        if dlg.exec():
            w = parent.window()
            bar = getattr(w, "statusBar", None)
            if callable(bar):
                bar().showMessage("Sugestão salva em sugestoes/sugestoes.md", 5000)

    btn.clicked.connect(_open)
    return btn
