"""Gráficos de linha do tempo (faixas) e histograma, no mesmo estilo de chart.py.

Linha do tempo: uma faixa por contexto ou função; a cor diz a FONTE do dado
(principal/funções por amostra de PC = posição 1; interrupção exata = posição 2;
função marcada exata = posição 3) e o nome da faixa diz a identidade. Eventos
(race condition) são linhas verticais tracejadas na cor crítica, com rótulo.
"""

from __future__ import annotations

import html
import math
from typing import Any

from core.analysis.chart import AXIS, CRITICAL, GRID, INK, INK2, SERIES, _fmt, _nice_ticks

_FONT = "font-family:Segoe UI,Arial,sans-serif"
KIND_COLOR = {"principal": SERIES[0], "funcao": SERIES[0], "isr": SERIES[1],
              "marcador": SERIES[2]}
KIND_LABEL = {"principal": "principal / funções (amostras de PC)",
              "isr": "interrupção (exato)", "marcador": "função marcada (exato)"}
_MAX_RECTS = 6000


def _head(width: int, height: int, title: str) -> list[str]:
    return [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
            f'viewBox="0 0 {width} {height}" role="img" style="{_FONT}">',
            f'<rect width="{width}" height="{height}" fill="#ffffff"/>',
            f'<text x="8" y="16" font-size="13" fill="{INK}" font-weight="600">'
            f'{html.escape(title)}</text>']


def _merge(spans: list[tuple[float, float]], tol: float) -> list[list[float]]:
    """Junta trechos mais próximos que `tol` (não se veem separados no desenho)."""
    merged: list[list[float]] = []
    for a, b in sorted(spans):
        if merged and a - merged[-1][1] <= tol:
            merged[-1][1] = max(merged[-1][1], b)
            merged[-1][2] += 1
        else:
            merged.append([a, b, 1])
    return merged


def svg_timeline(c: dict[str, Any], width: int = 720) -> str:
    lanes = c.get("faixas", [])
    ivs = c.get("intervalos", [])
    if not lanes or not ivs:
        return ""
    unit = c.get("unidade", "")
    x0 = float(c.get("x0", min(float(i[1]) for i in ivs)))
    x1 = float(c.get("x1", max(float(i[2]) for i in ivs)))
    if x1 <= x0:
        x1 = x0 + 1e-9
    row, gap = 18, 4
    label_w = min(240, 14 + 7 * max(len(str(f["nome"])) for f in lanes))
    present = {("principal" if f.get("tipo") == "funcao" else f.get("tipo")) for f in lanes}
    kinds = [k for k in ("principal", "isr", "marcador") if k in present]
    ml, mr, mt, mb = label_w, 16, 66, 34
    pw = width - ml - mr
    height = mt + len(lanes) * (row + gap) + mb

    def px(v: float) -> float:
        return ml + (v - x0) / (x1 - x0) * pw

    out = _head(width, height, c.get("titulo", ""))
    lx = float(ml)
    labels = {**KIND_LABEL, **c.get("legenda", {})}
    for k in kinds:
        out.append(f'<rect x="{lx:.0f}" y="28" width="12" height="10" rx="2" '
                   f'fill="{KIND_COLOR[k]}"/>')
        out.append(f'<text x="{lx + 16:.0f}" y="37" font-size="11" fill="{INK2}">'
                   f'{html.escape(labels[k])}</text>')
        lx += 30 + 6.0 * len(labels[k])
    for t in [t for t in _nice_ticks(x0, x1, 6) if x0 <= t <= x1]:
        x = px(t)
        out.append(f'<line x1="{x:.1f}" x2="{x:.1f}" y1="{mt - 4}" y2="{height - mb + 2}" '
                   f'stroke="{GRID}"/>')
        out.append(f'<text x="{x:.1f}" y="{height - mb + 16}" font-size="11" fill="{INK2}" '
                   f'text-anchor="middle">{_fmt(t)}</text>')
    out.append(f'<text x="{ml + pw / 2:.1f}" y="{height - 4}" font-size="11" fill="{INK2}" '
               f'text-anchor="middle">tempo ({html.escape(unit)})</text>')
    by_lane: dict[int, list[tuple[float, float]]] = {}
    for lane, a, b in ((int(i[0]), float(i[1]), float(i[2])) for i in ivs):
        if b >= x0 and a <= x1:
            by_lane.setdefault(lane, []).append((max(a, x0), min(b, x1)))
    per_px = (x1 - x0) / pw
    budget = max(_MAX_RECTS // max(len(by_lane), 1), 50)
    for i, f in enumerate(lanes):
        y = mt + i * (row + gap)
        out.append(f'<text x="{ml - 6}" y="{y + 13}" font-size="11" fill="{INK}" '
                   f'text-anchor="end">{html.escape(str(f["nome"]))}</text>')
        spans = by_lane.get(i, [])
        color = KIND_COLOR.get(f.get("tipo", ""), SERIES[0])
        for a, b, n in _merge(spans, per_px * max(0.5, len(spans) / budget)):
            w = max(px(b) - px(a), 1.0)
            tip = (f'{f["nome"]}: {_fmt(a)}–{_fmt(b)} {unit} ({_fmt(b - a)} {unit})'
                   + (f", {int(n)} trechos juntos" if n > 1 else ""))
            out.append(f'<rect x="{px(a):.2f}" y="{y}" width="{w:.2f}" height="{row}" rx="2" '
                       f'fill="{color}"><title>{html.escape(tip)}</title></rect>')
    marks = [(float(t), str(lbl)) for t, lbl in c.get("marcas", []) if x0 <= float(t) <= x1]
    for t, label in marks[:30]:
        x = px(t)
        out.append(f'<line x1="{x:.1f}" x2="{x:.1f}" y1="{mt - 6}" y2="{height - mb}" '
                   f'stroke="{CRITICAL}" stroke-width="1.5" stroke-dasharray="4 3">'
                   f'<title>{html.escape(label)} em {_fmt(t)} {html.escape(unit)}</title></line>')
    if marks:
        x = px(marks[0][0])
        end = x > ml + pw * 0.6
        extra = f" (+{len(marks) - 1})" if len(marks) > 1 else ""
        out.append(f'<text x="{x + (-4 if end else 4):.1f}" y="{mt - 8}" font-size="11" '
                   f'fill="{INK}" text-anchor="{"end" if end else "start"}">▲ '
                   f'{html.escape(marks[0][1])}{extra}</text>')
    out.append("</svg>")
    return "".join(out)


def svg_hist(c: dict[str, Any], width: int = 720, height: int = 240) -> str:
    vals = [float(v) for v in c.get("valores", []) if math.isfinite(float(v))]
    if not vals:
        return ""
    unit = c.get("unidade", "")
    lim = c.get("limite_max")
    lo, hi = min(vals), max(vals)
    if lim is not None:                                  # o limite sempre aparece
        lo, hi = min(lo, float(lim)), max(hi, float(lim))
    if hi - lo <= abs(hi) * 1e-9:                        # todos iguais: uma barra centrada
        pad = abs(hi) * 0.05 or 1e-12
        lo, hi = lo - pad, hi + pad
    nb = max(1, int(c.get("bins", 20)))
    step = (hi - lo) / nb
    counts = [0] * nb
    for v in vals:
        counts[min(int((v - lo) / step), nb - 1)] += 1
    ml, mr, mt, mb = 56, 16, 28, 40
    pw, ph = width - ml - mr, height - mt - mb
    yt = _nice_ticks(0, max(counts), 4)
    out = _head(width, height, c.get("titulo", ""))
    for t in yt:
        y = mt + ph - t / yt[-1] * ph
        out.append(f'<line x1="{ml}" x2="{ml + pw}" y1="{y:.1f}" y2="{y:.1f}" stroke="{GRID}"/>')
        out.append(f'<text x="{ml - 6}" y="{y + 4:.1f}" font-size="11" fill="{INK2}" '
                   f'text-anchor="end">{_fmt(t)}</text>')
    bw = pw / nb
    for i, n in enumerate(counts):
        h = n / yt[-1] * ph
        a, b = lo + i * step, lo + (i + 1) * step
        out.append(f'<rect x="{ml + i * bw + 1:.1f}" y="{mt + ph - h:.1f}" '
                   f'width="{max(bw - 2, 1):.1f}" height="{h:.1f}" rx="2" fill="{SERIES[0]}">'
                   f'<title>{_fmt(a)}–{_fmt(b)} {html.escape(unit)}: {n}</title></rect>')
    for t in (t for t in _nice_ticks(lo, hi, 5) if lo <= t <= hi):
        out.append(f'<text x="{ml + (t - lo) / (hi - lo) * pw:.1f}" y="{mt + ph + 16}" '
                   f'font-size="11" fill="{INK2}" text-anchor="middle">{_fmt(t)}</text>')
    out.append(f'<line x1="{ml}" x2="{ml + pw}" y1="{mt + ph}" y2="{mt + ph}" stroke="{AXIS}"/>')
    out.append(f'<text x="{ml + pw / 2:.1f}" y="{height - 6}" font-size="11" fill="{INK2}" '
               f'text-anchor="middle">{html.escape(c.get("x_rotulo", unit))} '
               f'(eixo vertical: ocorrências)</text>')
    if lim is not None:
        x = ml + (float(lim) - lo) / step * bw
        out.append(f'<line x1="{x:.1f}" x2="{x:.1f}" y1="{mt}" y2="{mt + ph}" '
                   f'stroke="{CRITICAL}" stroke-dasharray="4 3"/>')
        out.append(f'<text x="{x - 4:.1f}" y="{mt + 10}" font-size="11" fill="{INK}" '
                   f'text-anchor="end">limite {_fmt(float(lim))}</text>')
    out.append("</svg>")
    return "".join(out)
