"""Gráficos estáticos dos relatórios (SVG no HTML; PNG no DOCX e no PDF).

Um gráfico é um dict simples, guardado em ``TestResult.details["graficos"]``
para sobreviver à exportação em JSON:

    {"tipo": "linha", "titulo": "g_temp_c", "unidade": "°C", "x_rotulo": "t (s)",
     "x": [0.0, 0.1, ...], "series": {"g_temp_c": [25.0, 25.1, ...]},
     "limite_min": 20.0, "limite_max": 30.0}

    {"tipo": "barras", "titulo": "Tempo por função", "unidade": "%",
     "categorias": ["ocioso", "trabalho_pesado"], "valores": [41.2, 33.0]}

Cores: paleta categórica validada (só as 3 primeiras posições, que passam em
todos os pares para daltonismo), tinta de texto neutra, limites tracejados na
cor de estado "crítico" sempre com rótulo de texto. Fundo branco: o relatório é
documento para impressão.
"""

from __future__ import annotations

import base64
import html
import math
from typing import Any

SERIES = ("#257de0", "#f47230", "#00b894")     # categórica, posições 1-3, ordem fixa
INK, INK2 = "#191919", "#666666"
GRID, AXIS = "#e7e7e7", "#c2c2c2"
CRITICAL = "#dc3c3d"
MAX_SERIES = len(SERIES)
_MAX_POINTS = 600
_FONT = "font-family:Segoe UI,Arial,sans-serif"


def _nice_ticks(lo: float, hi: float, n: int = 5) -> list[float]:
    if not math.isfinite(lo) or not math.isfinite(hi):
        return [0.0]
    if hi == lo:
        hi, lo = hi + (abs(hi) or 1) * 0.5, lo - (abs(lo) or 1) * 0.5
    raw = (hi - lo) / max(n, 1)
    mag = 10 ** math.floor(math.log10(raw))
    step = next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw)
    first = math.floor(lo / step + 1e-9)
    last = max(math.ceil(hi / step - 1e-9), first + 1)     # a última marca cobre o máximo
    return [round(k * step, 12) for k in range(first, last + 1)]


def _fmt(v: float) -> str:
    if v == 0:
        return "0"
    if abs(v) >= 1e5 or abs(v) < 1e-3:
        return f"{v:.3g}"
    return f"{v:.6g}"


def _decimate(x: list[float], y: list[float]) -> tuple[list[float], list[float]]:
    """Reduz a ~600 pontos guardando mínimo e máximo de cada faixa (picos visíveis)."""
    n = len(y)
    if n <= _MAX_POINTS:
        return x, y
    bucket = math.ceil(n / (_MAX_POINTS // 2))
    xo, yo = [], []
    for i in range(0, n, bucket):
        seg = list(range(i, min(i + bucket, n)))
        a = min(seg, key=lambda k: y[k])
        b = max(seg, key=lambda k: y[k])
        for k in sorted({a, b}):
            xo.append(x[k])
            yo.append(y[k])
    return xo, yo


def svg(chart: dict[str, Any], width: int = 720, height: int = 260) -> str:
    """SVG autocontido do gráfico (tooltips nativos com <title> no HTML)."""
    if chart.get("tipo") == "barras":
        return _svg_bars(chart, width)
    if chart.get("tipo") in ("linha_do_tempo", "histograma"):
        from core.analysis.chart_timeline import svg_hist, svg_timeline
        return (svg_timeline(chart, width) if chart["tipo"] == "linha_do_tempo"
                else svg_hist(chart, width, height))
    return _svg_line(chart, width, height)


def _svg_line(c: dict[str, Any], width: int, height: int) -> str:
    series = {k: [float(v) for v in vs] for k, vs in list(c.get("series", {}).items())[:MAX_SERIES]}
    x_all = [float(v) for v in c.get("x", [])]
    unit = c.get("unidade", "")
    lo_lim, hi_lim = c.get("limite_min"), c.get("limite_max")
    ys = [v for vs in series.values() for v in vs if math.isfinite(v)]
    ys += [v for v in (lo_lim, hi_lim) if v is not None]
    if not ys or not x_all:
        return ""
    legend_h = 22 if len(series) > 1 else 0
    ml, mr, mt, mb = 64, 16, 28 + legend_h, 40
    pw, ph = width - ml - mr, height - mt - mb
    yt = _nice_ticks(min(ys), max(ys))
    xt = _nice_ticks(min(x_all), max(x_all), 6)
    y0, y1 = yt[0], yt[-1]
    x0, x1 = xt[0], xt[-1]

    def px(v: float) -> float:
        return ml + (v - x0) / ((x1 - x0) or 1) * pw

    def py(v: float) -> float:
        return mt + ph - (v - y0) / ((y1 - y0) or 1) * ph

    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
           f'viewBox="0 0 {width} {height}" role="img" style="{_FONT}">',
           f'<rect width="{width}" height="{height}" fill="#ffffff"/>',
           f'<text x="{ml}" y="16" font-size="13" fill="{INK}" font-weight="600">'
           f'{html.escape(c.get("titulo", ""))}</text>']
    for t in yt:
        y = py(t)
        out.append(f'<line x1="{ml}" x2="{ml + pw}" y1="{y:.1f}" y2="{y:.1f}" '
                   f'stroke="{GRID}" stroke-width="1"/>')
        out.append(f'<text x="{ml - 6}" y="{y + 4:.1f}" font-size="11" fill="{INK2}" '
                   f'text-anchor="end">{_fmt(t)}</text>')
    for t in xt:
        x = px(t)
        out.append(f'<text x="{x:.1f}" y="{mt + ph + 16}" font-size="11" fill="{INK2}" '
                   f'text-anchor="middle">{_fmt(t)}</text>')
    out.append(f'<line x1="{ml}" x2="{ml + pw}" y1="{mt + ph}" y2="{mt + ph}" '
               f'stroke="{AXIS}" stroke-width="1"/>')
    out.append(f'<text x="{ml + pw / 2:.1f}" y="{height - 6}" font-size="11" fill="{INK2}" '
               f'text-anchor="middle">{html.escape(c.get("x_rotulo", "t (s)"))}</text>')
    out.append(f'<text x="14" y="{mt + ph / 2:.1f}" font-size="11" fill="{INK2}" '
               f'text-anchor="middle" transform="rotate(-90 14 {mt + ph / 2:.1f})">'
               f'{html.escape(unit)}</text>')
    for lim, nome in ((hi_lim, "máx."), (lo_lim, "mín.")):
        if lim is None:
            continue
        y = py(lim)
        out.append(f'<line x1="{ml}" x2="{ml + pw}" y1="{y:.1f}" y2="{y:.1f}" '
                   f'stroke="{CRITICAL}" stroke-width="1.5" stroke-dasharray="6 4"/>')
        out.append(f'<text x="{ml + pw - 4}" y="{y - 4:.1f}" font-size="11" fill="{INK2}" '
                   f'text-anchor="end">limite {nome} {_fmt(lim)} {html.escape(unit)}</text>')
    for i, (name, ys_) in enumerate(series.items()):
        xs, yv = _decimate(x_all[: len(ys_)], ys_)
        pts = " ".join(f"{px(a):.1f},{py(b):.1f}" for a, b in zip(xs, yv, strict=False)
                       if math.isfinite(b))
        color = SERIES[i]
        out.append(f'<polyline points="{pts}" fill="none" stroke="{color}" stroke-width="2" '
                   f'stroke-linejoin="round" stroke-linecap="round"/>')
        if len(xs) <= 200:                       # alvo de hover maior que a marca
            for a, b in zip(xs, yv, strict=False):
                out.append(f'<circle cx="{px(a):.1f}" cy="{py(b):.1f}" r="6" fill="transparent">'
                           f'<title>{html.escape(name)}: {_fmt(b)} {html.escape(unit)} '
                           f'em {_fmt(a)}</title></circle>')
    if len(series) > 1:
        lx = ml
        for i, name in enumerate(series):
            out.append(f'<rect x="{lx}" y="{28 - 9}" width="14" height="3" rx="1.5" '
                       f'fill="{SERIES[i]}"/>')
            out.append(f'<text x="{lx + 20}" y="{28 - 4}" font-size="11" fill="{INK2}">'
                       f'{html.escape(name)}</text>')
            lx += 30 + 7 * len(name)
    out.append("</svg>")
    return "".join(out)


def _svg_bars(c: dict[str, Any], width: int) -> str:
    cats = [str(k) for k in c.get("categorias", [])]
    vals = [float(v) for v in c.get("valores", [])][: len(cats)]
    if not cats:
        return ""
    unit = c.get("unidade", "")
    row, gap = 20, 2
    label_w = min(260, 12 + 7 * max(len(k) for k in cats))
    ml, mr, mt = label_w, 70, 28
    pw = width - ml - mr
    height = mt + len(cats) * (row + gap) + 12
    top = max(max(vals, default=0), 1e-12)
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
           f'viewBox="0 0 {width} {height}" role="img" style="{_FONT}">',
           f'<rect width="{width}" height="{height}" fill="#ffffff"/>',
           f'<text x="8" y="16" font-size="13" fill="{INK}" font-weight="600">'
           f'{html.escape(c.get("titulo", ""))}</text>',
           f'<line x1="{ml}" x2="{ml}" y1="{mt - 2}" y2="{height - 10}" stroke="{AXIS}"/>']
    for i, (k, v) in enumerate(zip(cats, vals, strict=False)):
        y = mt + i * (row + gap)
        w = max(v / top * pw, 0)
        out.append(f'<text x="{ml - 6}" y="{y + 14}" font-size="11" fill="{INK}" '
                   f'text-anchor="end">{html.escape(k)}</text>')
        out.append(f'<rect x="{ml}" y="{y}" width="{w:.1f}" height="{row}" rx="2" '
                   f'fill="{SERIES[0]}"><title>{html.escape(k)}: {_fmt(v)} {html.escape(unit)}'
                   f'</title></rect>')
        out.append(f'<text x="{ml + w + 6:.1f}" y="{y + 14}" font-size="11" fill="{INK2}">'
                   f'{_fmt(v)} {html.escape(unit)}</text>')
    out.append("</svg>")
    return "".join(out)


_QT_APP = None


def png(chart: dict[str, Any], width: int = 720, height: int = 260, scale: float = 2.0) -> bytes:
    """PNG do mesmo SVG (QtSvg), para o DOCX e o PDF. Vazio se o Qt faltar."""
    doc = svg(chart, width, height)
    if not doc:
        return b""
    try:
        from PySide6.QtCore import QBuffer, QByteArray, QIODevice
        from PySide6.QtGui import QGuiApplication, QImage, QPainter
        from PySide6.QtSvg import QSvgRenderer
    except ImportError:
        return b""
    global _QT_APP
    if QGuiApplication.instance() is None:
        _QT_APP = QGuiApplication([])
    renderer = QSvgRenderer(QByteArray(doc.encode("utf-8")))
    size = renderer.defaultSize()
    img = QImage(int(size.width() * scale), int(size.height() * scale),
                 QImage.Format.Format_ARGB32)
    img.fill(0xFFFFFFFF)
    painter = QPainter(img)
    renderer.render(painter)
    painter.end()
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.save(buf, "PNG")                          # type: ignore[call-overload]
    return bytes(buf.data().data())


def png_data_uri(chart: dict[str, Any], width: int = 720, height: int = 260) -> str:
    data = png(chart, width, height)
    return "data:image/png;base64," + base64.b64encode(data).decode("ascii") if data else ""
