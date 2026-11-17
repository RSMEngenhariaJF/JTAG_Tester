"""Pedidos ao operador durante um teste: medida num instrumento, confirmação visual.

O teste roda na thread do runner e chama ``ask_measurement(...)``; a chamada
bloqueia até a resposta. Quem mostra a pergunta é o handler registrado com
``set_handler`` — a GUI registra um diálogo (app.gui.operator_dialog); sem
handler (linha de comando, testes unitários) a pergunta é pulada e a resposta
volta com ``skipped=True``, para o teste seguir sem travar.

Uso num teste::

    ans = ask_measurement(MeasurementRequest(
        title="Saída de clock — 1 kHz", instruction="Meça a frequência no conector...",
        quantity="Frequência", unit="Hz", nominal=1000.0))
    if ans.skipped: ...           # operador clicou em "Prosseguir sem medir"
    else: ans.value               # valor digitado

    ok = ask_confirm(ConfirmRequest("USB", "Conecte o cabo USB e clique em Continuar."))
    if ok.skipped: ...            # operador clicou em "Pular teste"
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass

log = logging.getLogger("tests.operador")


@dataclass(frozen=True)
class MeasurementRequest:
    title:       str                  # título do diálogo
    instruction: str                  # o que medir e onde
    quantity:    str = "Valor"        # nome da grandeza ("Frequência")
    unit:        str = ""             # "Hz", "V"...
    nominal:     float | None = None  # valor esperado (mostrado ao operador)
    step:        str = ""             # "2 de 3"


@dataclass(frozen=True)
class ConfirmRequest:
    """Ação do operador antes de continuar (ligar cabo, posicionar ponta de prova)."""

    title:        str
    instruction:  str
    confirm_text: str = "Continuar"
    skip_text:    str = "Pular teste"


@dataclass(frozen=True)
class OperatorAnswer:
    value:   float | None
    skipped: bool
    note:    str = ""                 # comentário opcional do operador


Handler = Callable[["MeasurementRequest | ConfirmRequest"], OperatorAnswer]

_lock = threading.Lock()
_handler: Handler | None = None


def set_handler(handler: Handler | None) -> None:
    """Registra quem responde às perguntas (None = pular todas)."""
    global _handler
    with _lock:
        _handler = handler


def has_handler() -> bool:
    return _handler is not None


def ask_measurement(req: MeasurementRequest) -> OperatorAnswer:
    """Pergunta ao operador e espera a resposta (bloqueia a thread do teste)."""
    with _lock:
        handler = _handler
    if handler is None:
        log.info("%s: sem interface para o operador — etapa pulada", req.title)
        return OperatorAnswer(None, True, "sem interface para o operador")
    log.info("%s: aguardando o operador (%s)", req.title, req.instruction)
    ans = handler(req)
    if ans.skipped:
        log.info("%s: operador prosseguiu sem medir", req.title)
    else:
        log.info("%s: operador informou %s %s", req.title, ans.value, req.unit)
    return ans


def ask_confirm(req: ConfirmRequest) -> OperatorAnswer:
    """Pede uma ação ao operador e espera "Continuar" (skipped=False) ou "Pular" (True)."""
    with _lock:
        handler = _handler
    if handler is None:
        log.info("%s: sem interface para o operador — etapa pulada", req.title)
        return OperatorAnswer(None, True, "sem interface para o operador")
    log.info("%s: aguardando o operador (%s)", req.title, req.instruction)
    ans = handler(req)
    log.info("%s: operador %s", req.title, "pulou" if ans.skipped else "confirmou")
    return ans
