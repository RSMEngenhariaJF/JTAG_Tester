"""Peças de relatório comuns aos blocos de trace (linha do tempo, acessos, races)."""

from __future__ import annotations

from typing import Any

from core.firmware.blockkit import table
from core.firmware.itm import ItmEvent
from core.firmware.races import Access
from core.firmware.timeline import THREAD, Interval, IsrStats, Timeline

MAX_LANES = 14


def project_cpu_hz() -> int:
    from core.project.config import get_active_project
    clocks = getattr(get_active_project(), "clocks", None) or {}
    return int(clocks.get("CPU") or clocks.get("SYSCLK") or clocks.get("HCLK") or 0)


def window(tl: Timeline, start_s: float | None, width_s: float) -> tuple[float, float]:
    """Janela de zoom [x0, x1] em segundos (centrada em `start_s` se for um evento)."""
    if tl.duration <= 0:
        return 0.0, 0.0
    width_s = min(width_s, tl.duration) if width_s > 0 else tl.duration
    if start_s is None:
        return 0.0, width_s
    x0 = min(max(start_s - width_s / 2, 0.0), max(tl.duration - width_s, 0.0))
    return x0, x0 + width_s


def timeline_chart(tl: Timeline, x0: float, x1: float, title: str,
                   marks: list[tuple[float, str]] | None = None,
                   legend: dict[str, str] | None = None) -> dict[str, Any]:
    """Gráfico de faixas em ms, só com as faixas que têm algo na janela."""
    kinds: dict[str, str] = {}
    for iv in tl.intervals:
        kinds.setdefault(iv.lane, iv.kind)
    lanes = [n for n in tl.lanes() if any(iv.lane == n and iv.end >= x0 and iv.start <= x1
                                          for iv in tl.intervals)][:MAX_LANES]
    idx = {n: i for i, n in enumerate(lanes)}
    ivs = [[idx[iv.lane], iv.start * 1e3, iv.end * 1e3] for iv in tl.intervals
           if iv.lane in idx and iv.end >= x0 and iv.start <= x1]
    return {"tipo": "linha_do_tempo", "titulo": title, "unidade": "ms",
            "faixas": [{"nome": n, "tipo": kinds[n]} for n in lanes],
            "intervalos": ivs, "x0": x0 * 1e3, "x1": x1 * 1e3,
            "marcas": [[t * 1e3, lbl] for t, lbl in (marks or [])], "legenda": legend or {}}


ACCESS_LEGEND = {"principal": "principal: da leitura à escrita na mesma função",
                 "isr": "interrupção: acesso"}


def access_timeline(acc: list[Access], duration: float) -> Timeline:
    """Linha do tempo só com os acessos: em cada contexto, a janela entre a leitura e a
    escrita da mesma função (onde uma intrusa causa a race) e os acessos isolados."""
    tick = 0.4e-6
    ivs: list[Interval] = []
    aberta: dict[tuple[str, str], Access] = {}
    for a in acc:
        lane = f"{a.var} — {a.context}"
        kind = "principal" if a.context == THREAD else "isr"
        key = (a.var, a.context)
        if a.rw == "leitura":
            aberta[key] = a
            continue
        r = aberta.pop(key, None)
        start = r.t if r is not None and r.func == a.func else a.t - tick
        ivs.append(Interval(lane, start, max(a.t, start + tick), kind))
    return Timeline(ivs, duration, [], [], [])


def isr_table(stats: list[IsrStats], title: str = "Interrupções") -> dict[str, Any]:
    return table(title, ["Tratador", "Vezes", "Frequência (Hz)", "Duração mín. (µs)",
                         "Média (µs)", "Máx. (µs)", "Ocupação (%)", "Aninhamento"],
                 [[s.name, s.count, f"{s.freq_hz:.1f}", f"{s.dur_min * 1e6:.2f}",
                   f"{s.dur_avg * 1e6:.2f}", f"{s.dur_max * 1e6:.2f}", f"{s.busy_pct:.2f}",
                   s.max_depth] for s in stats],
                 [22, 8, 12, 12, 10, 10, 12, 14])


def hist_chart(s: IsrStats, limit_us: float | None = None) -> dict[str, Any]:
    return {"tipo": "histograma", "titulo": f"Duração de {s.name}", "unidade": "µs",
            "x_rotulo": "duração (µs)", "valores": [d * 1e6 for d in s.durations],
            "bins": 24, "limite_max": limit_us}


def events_csv_rows(events: list[ItmEvent], tick_s: float, limit: int = 200_000
                    ) -> list[list[str]]:
    t0 = min((e.t for e in events), default=0)
    return [[f"{(e.t - t0) * tick_s:.9f}", e.kind, str(e.port), f"0x{e.value:08X}", e.action]
            for e in events[:limit]]


def capture_steps(cap: Any, extra: str = "") -> list[list[str]]:
    rows = [["1", "Captura SWO", "", f"{cap.seconds:.2f} s, {cap.bytes} bytes, "
             f"{len(cap.events)} eventos", f"parou por: {cap.stopped_by}"]]
    if extra:
        rows.append(["2", "Banda", "", extra, ""])
    for i, n in enumerate(cap.notes, len(rows) + 1):
        rows.append([str(i), "Observação", "", n, ""])
    return rows
