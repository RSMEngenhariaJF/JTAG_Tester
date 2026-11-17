"""Diálogo de medida do operador e ponte entre a thread do teste e a da interface.

O teste (thread do runner) chama tests_builtin.operator.ask_measurement(); o
handler registrado aqui emite um sinal para a thread da interface, que mostra o
diálogo, e espera a resposta num threading.Event. Enquanto o diálogo está
aberto, o teste fica parado na etapa (ex.: o timer segue gerando o clock).
"""

from __future__ import annotations

import threading
from collections.abc import Callable

from PySide6.QtCore import QObject, Qt, Signal, Slot
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from tests_builtin.operator import ConfirmRequest, MeasurementRequest, OperatorAnswer

_PREFIX = {"k": 1e3, "M": 1e6, "G": 1e9}


def _fmt(value: float, unit: str) -> str:
    for p, f in (("G", 1e9), ("M", 1e6), ("k", 1e3)):
        if abs(value) >= f:
            return f"{value / f:.6g} {p}{unit}"
    return f"{value:.6g} {unit}"


class MeasurementDialog(QDialog):
    """Mostra o que medir e recebe o valor; "Prosseguir sem medir" pula a etapa."""

    def __init__(self, req: MeasurementRequest, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.req = req
        self.answer = OperatorAnswer(None, True, "diálogo fechado")
        self.setWindowTitle(req.title + (f" ({req.step})" if req.step else ""))
        self.setWindowModality(Qt.ApplicationModal)

        lay = QVBoxLayout(self)
        info = QLabel(req.instruction)
        info.setWordWrap(True)
        lay.addWidget(info)
        if req.nominal is not None:
            nom = QLabel(f"Valor gerado pelo testador: <b>{_fmt(req.nominal, req.unit)}</b>")
            lay.addWidget(nom)

        form = QFormLayout()
        self.prefix = 1.0
        if req.nominal:                                   # entrada na escala do nominal
            for p, f in (("G", 1e9), ("M", 1e6), ("k", 1e3)):
                if abs(req.nominal) >= f:
                    self.prefix, unit = f, p + req.unit
                    break
            else:
                unit = req.unit
        else:
            unit = req.unit
        self.value = QDoubleSpinBox()
        self.value.setDecimals(6)
        self.value.setRange(-1e12, 1e12)
        self.value.setSuffix(f" {unit}" if unit else "")
        if req.nominal is not None:
            self.value.setValue(0.0)
        form.addRow(f"{req.quantity} medida:", self.value)
        self.note = QLineEdit()
        self.note.setPlaceholderText("opcional: instrumento, observação")
        form.addRow("Comentário:", self.note)
        lay.addLayout(form)

        buttons = QDialogButtonBox()
        self.btn_ok = QPushButton("Confirmar medida")
        self.btn_skip = QPushButton("Prosseguir sem medir")
        buttons.addButton(self.btn_ok, QDialogButtonBox.AcceptRole)
        buttons.addButton(self.btn_skip, QDialogButtonBox.RejectRole)
        self.btn_ok.clicked.connect(self._confirm)
        self.btn_skip.clicked.connect(self._skip)
        self.btn_ok.setEnabled(False)                     # sem valor digitado, só "Prosseguir"
        self.value.valueChanged.connect(lambda v: self.btn_ok.setEnabled(v != 0.0))
        lay.addWidget(buttons)

    def _confirm(self) -> None:
        self.answer = OperatorAnswer(self.value.value() * self.prefix, False,
                                     self.note.text().strip())
        self.accept()

    def _skip(self) -> None:
        self.answer = OperatorAnswer(None, True, self.note.text().strip() or
                                     "operador prosseguiu sem medir")
        self.reject()


class ConfirmDialog(QDialog):
    """Pede uma ação ao operador: "Continuar" confirma, o outro botão pula a etapa."""

    def __init__(self, req: ConfirmRequest, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.answer = OperatorAnswer(None, True, "diálogo fechado")
        self.setWindowTitle(req.title)
        self.setWindowModality(Qt.ApplicationModal)
        lay = QVBoxLayout(self)
        info = QLabel(req.instruction)
        info.setWordWrap(True)
        lay.addWidget(info)
        buttons = QDialogButtonBox()
        self.btn_ok = QPushButton(req.confirm_text)
        self.btn_skip = QPushButton(req.skip_text)
        buttons.addButton(self.btn_ok, QDialogButtonBox.AcceptRole)
        buttons.addButton(self.btn_skip, QDialogButtonBox.RejectRole)
        self.btn_ok.clicked.connect(self._confirm)
        self.btn_skip.clicked.connect(self._skip)
        lay.addWidget(buttons)

    def _confirm(self) -> None:
        self.answer = OperatorAnswer(None, False)
        self.accept()

    def _skip(self) -> None:
        self.answer = OperatorAnswer(None, True, "operador pulou a etapa")
        self.reject()


class _Pending:
    def __init__(self, req: MeasurementRequest | ConfirmRequest) -> None:
        self.req = req
        self.answer = OperatorAnswer(None, True, "sem resposta")
        self.done = threading.Event()


_Show = Callable[[MeasurementRequest | ConfirmRequest, QWidget | None], OperatorAnswer]


class OperatorBridge(QObject):
    """Handler de tests_builtin.operator para a GUI (criar na thread da interface)."""

    _request = Signal(object)

    def __init__(self, parent: QWidget | None = None, show: _Show | None = None) -> None:
        super().__init__(parent)
        self._parent = parent
        self._show = show or self._show_dialog
        self._request.connect(self._on_request, Qt.QueuedConnection)

    def ask(self, req: MeasurementRequest | ConfirmRequest) -> OperatorAnswer:
        """Chamado na thread do teste: pede à interface e espera."""
        pending = _Pending(req)
        self._request.emit(pending)
        pending.done.wait()
        return pending.answer

    @Slot(object)
    def _on_request(self, pending: _Pending) -> None:
        try:
            pending.answer = self._show(pending.req, self._parent)
        finally:
            pending.done.set()

    @staticmethod
    def _show_dialog(req, parent: QWidget | None) -> OperatorAnswer:
        dlg = (ConfirmDialog(req, parent) if isinstance(req, ConfirmRequest)
               else MeasurementDialog(req, parent))
        dlg.exec()
        return dlg.answer
