"""Janela de zoom dos gráficos do resultado (clique no gráfico do painel de detalhes).

- linha do tempo: vira o gráfico interativo (roda = zoom, arrastar = mover, dica
  com início e duração de cada trecho);
- demais gráficos (linha, barras, histograma): o desenho vetorial com zoom pela
  roda do mouse e arraste.
"""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import QByteArray, Qt
from PySide6.QtGui import QPainter, QWheelEvent
from PySide6.QtSvgWidgets import QGraphicsSvgItem
from PySide6.QtWidgets import (
    QDialog,
    QGraphicsScene,
    QGraphicsView,
    QLabel,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from app.gui.timeline_view import CRITICAL, TimelineView
from core.firmware.timeline import Interval, Timeline


def timeline_from_chart(c: dict[str, Any]) -> tuple[Timeline, list[tuple[float, str, str]]]:
    """Gráfico 'linha_do_tempo' (ms) -> Timeline (s) e marcas."""
    faixas = c.get("faixas", [])
    ivs = [Interval(faixas[int(i)]["nome"], a / 1e3, b / 1e3, faixas[int(i)].get("tipo", ""))
           for i, a, b in c.get("intervalos", []) if int(i) < len(faixas)]
    dur = max([c.get("x1", 0.0) / 1e3] + [iv.end for iv in ivs])
    marks = [(t / 1e3, str(lbl), CRITICAL) for t, lbl in c.get("marcas", [])]
    return Timeline(ivs, dur, [], [], []), marks


class _SvgView(QGraphicsView):
    def __init__(self, svg: str) -> None:
        super().__init__()
        self.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        scene = QGraphicsScene(self)
        item = QGraphicsSvgItem()
        from PySide6.QtSvg import QSvgRenderer
        self._renderer = QSvgRenderer(QByteArray(svg.encode("utf-8")))
        item.setSharedRenderer(self._renderer)
        scene.addItem(item)
        self.setScene(scene)
        self.scale(1.6, 1.6)

    def wheelEvent(self, ev: QWheelEvent) -> None:  # noqa: N802 — override do Qt
        f = 1.25 if ev.angleDelta().y() > 0 else 0.8
        self.scale(f, f)


class ChartZoomDialog(QDialog):
    def __init__(self, chart: dict[str, Any], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(chart.get("titulo", "Gráfico"))
        self.resize(1200, 600)
        lay = QVBoxLayout(self)
        if chart.get("tipo") == "linha_do_tempo":
            tl, marks = timeline_from_chart(chart)
            view = TimelineView()
            view.set_timeline(tl, marks)
            view.set_view(chart.get("x0", 0.0) / 1e3, chart.get("x1", tl.duration * 1e3) / 1e3)
            scroll = QScrollArea()
            scroll.setWidget(view)
            scroll.setWidgetResizable(True)
            lay.addWidget(QLabel("Roda do mouse = zoom · arrastar = mover · duplo clique = tudo · "
                                 "passe o mouse num trecho para ver início e duração. O relatório "
                                 "guarda só a janela mostrada; a captura inteira fica no "
                                 "Analisador de trace (Ferramentas)."))
            lay.addWidget(scroll, 1)
            self.view: Any = view
        else:
            from core.analysis.chart import svg
            view2 = _SvgView(svg(chart, 900, 340))
            lay.addWidget(QLabel("Roda do mouse = zoom · arrastar = mover"))
            lay.addWidget(view2, 1)
            self.view = view2
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, True)
