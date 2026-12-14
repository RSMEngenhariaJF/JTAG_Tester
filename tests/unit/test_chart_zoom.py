"""Janela de zoom dos gráficos do resultado (sugestão do usuário: gráfico interativo)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6.QtSvgWidgets")

from app.gui.chart_zoom import ChartZoomDialog, timeline_from_chart

LINHA = {"tipo": "linha", "titulo": "Heap livre", "unidade": "bytes", "x_rotulo": "t (s)",
         "x": [0.0, 1.0, 2.0], "series": {"livre": [100.0, 90.0, 80.0]}}
TL = {"tipo": "linha_do_tempo", "titulo": "Linha do tempo", "x0": 0.0, "x1": 10.0,
      "faixas": [{"nome": "SysTick", "tipo": "isr"}, {"nome": "main", "tipo": "principal"}],
      "intervalos": [[0, 1.0, 1.0015], [1, 0.0, 1.0], [0, 2.0, 2.0015]],
      "marcas": [[5.0, "reset"]]}


def _wheel(up: bool):
    return SimpleNamespace(angleDelta=lambda: SimpleNamespace(y=lambda: 120 if up else -120))


def test_grafico_linha_tem_zoom_pela_roda(qtbot):
    dlg = ChartZoomDialog(LINHA)
    qtbot.addWidget(dlg)
    assert dlg.windowTitle() == "Heap livre"
    s0 = dlg.view.transform().m11()
    dlg.view.wheelEvent(_wheel(True))
    assert dlg.view.transform().m11() == pytest.approx(s0 * 1.25)
    dlg.view.wheelEvent(_wheel(False))
    assert dlg.view.transform().m11() == pytest.approx(s0)


def test_linha_do_tempo_vira_timeline_interativa(qtbot):
    tl, marks = timeline_from_chart(TL)
    assert len(tl.intervals) == 3
    isr = [iv for iv in tl.intervals if iv.lane == "SysTick"]
    assert isr[0].end - isr[0].start == pytest.approx(1.5e-6)      # traço curto = ISR de 1,5 µs
    assert marks[0][:2] == (pytest.approx(5e-3), "reset")
    dlg = ChartZoomDialog(TL)
    qtbot.addWidget(dlg)
    assert type(dlg.view).__name__ == "TimelineView"
