"""Gráfico de linha do tempo interativo (faixas por interrupção / função / variável).

Roda do mouse = zoom no ponto do cursor; arrastar = deslocar; duplo clique = tudo.
Passar o mouse sobre um trecho mostra faixa, início e duração. Desenha só o que
cabe na janela e junta trechos menores que um pixel — aguenta capturas longas.
"""

from __future__ import annotations

import bisect
import math

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QMouseEvent, QPainter, QPen, QWheelEvent
from PySide6.QtWidgets import QToolTip, QWidget

from core.analysis.chart import CRITICAL, SERIES
from core.firmware.timeline import Interval, Timeline

KIND_COLOR = {"principal": SERIES[0], "funcao": SERIES[0], "isr": SERIES[1],
              "marcador": SERIES[2]}
RESET_COLOR = "#6B6B6B"


def nice_step(span: float, n: int = 8) -> float:
    raw = span / max(n, 1)
    mag = 10 ** math.floor(math.log10(raw)) if raw > 0 else 1.0
    return next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw)


def fmt_time(t: float, step: float) -> str:
    """Rótulo do eixo: ms ou µs conforme o passo."""
    if step < 1e-5:
        return f"{t * 1e6:.1f} µs" if step < 1e-6 else f"{t * 1e6:.0f} µs"
    dec = max(0, -math.floor(math.log10(step * 1e3) + 1e-9)) if step < 1e-3 else 0
    return f"{t * 1e3:.{dec}f} ms"


class TimelineView(QWidget):
    view_changed = Signal(float, float)

    LANE_H, GAP, LEFT, TOP, BOTTOM = 20, 6, 190, 26, 30

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMouseTracking(True)
        self.setMinimumHeight(160)
        self._lanes: list[str] = []
        self._kinds: dict[str, str] = {}
        self._by_lane: dict[str, tuple[list[float], list[Interval]]] = {}
        self._marks: list[tuple[float, str, str]] = []      # (t, rótulo, cor)
        self._dur = 0.0
        self.x0, self.x1 = 0.0, 1.0
        self._drag: tuple[float, float, float] | None = None
        self.placeholder = "Sem captura"

    # ── Dados ────────────────────────────────────────────────────────────

    def set_timeline(self, tl: Timeline | None, marks: list[tuple[float, str, str]] | None = None,
                     keep_view: bool = False) -> None:
        self._marks = sorted(marks or [])
        if tl is None:
            self._lanes, self._by_lane, self._dur = [], {}, 0.0
            self.update()
            return
        self._lanes = tl.lanes()
        self._kinds = {}
        groups: dict[str, list[Interval]] = {}
        for iv in tl.intervals:
            self._kinds.setdefault(iv.lane, iv.kind)
            groups.setdefault(iv.lane, []).append(iv)
        self._by_lane = {}
        for lane, ivs in groups.items():
            ivs.sort(key=lambda i: i.start)
            self._by_lane[lane] = ([i.start for i in ivs], ivs)
        self._dur = tl.duration
        if not keep_view or self.x1 <= self.x0:
            self.fit()
        h = self.TOP + len(self._lanes) * (self.LANE_H + self.GAP) + self.BOTTOM
        self.setMinimumHeight(max(160, h))
        self.update()

    def fit(self) -> None:
        self.set_view(0.0, self._dur or 1e-3)

    def set_view(self, x0: float, x1: float) -> None:
        if x1 - x0 < 1e-8:
            c = (x0 + x1) / 2
            x0, x1 = c - 5e-9, c + 5e-9
        self.x0, self.x1 = x0, x1
        self.view_changed.emit(x0, x1)
        self.update()

    def center_on(self, t: float, width: float) -> None:
        self.set_view(t - width / 2, t + width / 2)

    # ── Geometria ────────────────────────────────────────────────────────

    def _pw(self) -> float:
        return max(10.0, self.width() - self.LEFT - 12)

    def _px(self, t: float) -> float:
        return self.LEFT + (t - self.x0) / (self.x1 - self.x0) * self._pw()

    def _t(self, x: float) -> float:
        return self.x0 + (x - self.LEFT) / self._pw() * (self.x1 - self.x0)

    def _lane_at(self, y: float) -> int:
        k = int((y - self.TOP) // (self.LANE_H + self.GAP))
        return k if 0 <= k < len(self._lanes) else -1

    # ── Desenho ──────────────────────────────────────────────────────────

    def paintEvent(self, _ev: object) -> None:  # noqa: N802
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#FFFFFF"))
        if not self._lanes:
            p.setPen(QColor("#777"))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, self.placeholder)
            return
        small = QFont(self.font())
        small.setPointSizeF(8.5)
        p.setFont(small)
        bottom = self.TOP + len(self._lanes) * (self.LANE_H + self.GAP)
        step = nice_step(self.x1 - self.x0)
        t = math.ceil(self.x0 / step) * step
        while t <= self.x1:
            x = self._px(t)
            p.setPen(QPen(QColor("#E6E6E6"), 1))
            p.drawLine(QPointF(x, self.TOP - 4), QPointF(x, bottom))
            p.setPen(QColor("#555"))
            p.drawText(QRectF(x - 50, bottom + 4, 100, 16), Qt.AlignmentFlag.AlignHCenter,
                       fmt_time(t, step))
            t += step
        for k, lane in enumerate(self._lanes):
            y = self.TOP + k * (self.LANE_H + self.GAP)
            p.setPen(QColor("#222"))
            p.drawText(QRectF(4, y, self.LEFT - 10, self.LANE_H),
                       Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                       p.fontMetrics().elidedText(lane, Qt.TextElideMode.ElideMiddle,
                                                  self.LEFT - 14))
            p.fillRect(QRectF(self.LEFT, y, self._pw(), self.LANE_H), QColor("#F7F8FA"))
            color = QColor(KIND_COLOR.get(self._kinds.get(lane, ""), SERIES[0]))
            starts, ivs = self._by_lane.get(lane, ([], []))
            i = max(0, bisect.bisect_left(starts, self.x0) - 1)
            last_px = -1e9
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(color)
            while i < len(ivs) and ivs[i].start <= self.x1:
                iv = ivs[i]
                i += 1
                if iv.end < self.x0:
                    continue
                a = max(self._px(iv.start), self.LEFT)
                b = min(self._px(iv.end), self.LEFT + self._pw())
                if b - a < 1:                                    # menor que um pixel
                    if a - last_px < 1:
                        continue
                    b = a + 1
                p.drawRect(QRectF(a, y + 2, b - a, self.LANE_H - 4))
                last_px = b
        for t, label, col in self._marks:
            if self.x0 <= t <= self.x1:
                x = self._px(t)
                p.setPen(QPen(QColor(col), 1.5, Qt.PenStyle.DashLine))
                p.drawLine(QPointF(x, self.TOP - 6), QPointF(x, bottom))
                p.setPen(QColor(col))
                p.drawText(QPointF(x + 3, self.TOP - 10), label)
        p.end()

    # ── Mouse ────────────────────────────────────────────────────────────

    def wheelEvent(self, ev: QWheelEvent) -> None:  # noqa: N802
        if not self._lanes:
            return
        f = 0.8 if ev.angleDelta().y() > 0 else 1.25
        c = self._t(ev.position().x())
        self.set_view(c - (c - self.x0) * f, c + (self.x1 - c) * f)

    def mousePressEvent(self, ev: QMouseEvent) -> None:  # noqa: N802
        if ev.button() == Qt.MouseButton.LeftButton:
            self._drag = (ev.position().x(), self.x0, self.x1)

    def mouseReleaseEvent(self, _ev: QMouseEvent) -> None:  # noqa: N802
        self._drag = None

    def mouseDoubleClickEvent(self, _ev: QMouseEvent) -> None:  # noqa: N802
        self.fit()

    def mouseMoveEvent(self, ev: QMouseEvent) -> None:  # noqa: N802
        pos = ev.position()
        if self._drag is not None:
            x, a, b = self._drag
            dt = (pos.x() - x) / self._pw() * (b - a)
            self.set_view(a - dt, b - dt)
            return
        k = self._lane_at(pos.y())
        if k < 0 or pos.x() < self.LEFT:
            QToolTip.hideText()
            return
        lane = self._lanes[k]
        t = self._t(pos.x())
        tol = 3 * (self.x1 - self.x0) / self._pw()
        starts, ivs = self._by_lane.get(lane, ([], []))
        i = max(0, bisect.bisect_left(starts, t - tol) - 1)
        hit = None
        while i < len(ivs) and ivs[i].start <= t + tol:
            if ivs[i].end >= t - tol:
                hit = ivs[i]
                break
            i += 1
        if hit is None:
            QToolTip.showText(ev.globalPosition().toPoint(),
                              f"{lane}\nt = {t * 1e3:.4f} ms", self)
            return
        QToolTip.showText(ev.globalPosition().toPoint(),
                          f"{lane}\ninício {hit.start * 1e3:.4f} ms\n"
                          f"duração {(hit.end - hit.start) * 1e6:.2f} µs", self)


__all__ = ["CRITICAL", "RESET_COLOR", "TimelineView", "fmt_time", "nice_step"]
