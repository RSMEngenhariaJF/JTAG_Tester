"""Linha do tempo de execução a partir dos eventos de trace.

Fontes (combináveis):

- exceções: intervalos exatos de cada interrupção (com preempção);
- amostras de PC: função do principal no tempo (estatístico — cada amostra vale
  até a próxima);
- marcadores do firmware (portas 30/31, ``hbr_trace.h``): entrada e saída
  exatas das funções marcadas; o valor é o endereço do nome da função no .elf.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from itertools import pairwise

from core.firmware.elf import FirmwareImage
from core.firmware.itm import ItmEvent
from core.firmware.vectors import ImageMemory, exception_lanes, lane_name

THREAD = "principal"
MARK_ENTER_PORT, MARK_EXIT_PORT = 30, 31


@dataclass
class Interval:
    lane:  str
    start: float
    end:   float
    kind:  str = "isr"          # isr | funcao | marcador | principal


@dataclass
class IsrStats:
    name:      str
    count:     int
    freq_hz:   float
    dur_min:   float
    dur_avg:   float
    dur_max:   float
    max_depth: int
    busy_pct:  float
    durations: list[float] = field(default_factory=list)


@dataclass
class Timeline:
    intervals: list[Interval]
    duration:  float
    isr:       list[IsrStats]
    functions: list[tuple[str, int]]           # função do principal, nº de amostras
    markers:   list[IsrStats]                  # estatística das funções marcadas
    pc_samples: int = 0
    sleeping:  int = 0
    unmatched: int = 0                          # saídas sem entrada (início da captura)
    samples:   list[tuple[float, str]] = field(default_factory=list)   # (t, função)
    resets:    list[float] = field(default_factory=list)   # reset do núcleo (exceção 1)

    def lanes(self) -> list[str]:
        seen: dict[str, None] = {}
        for kind in ("principal", "funcao", "marcador", "isr"):
            for iv in self.intervals:
                if iv.kind == kind:
                    seen.setdefault(iv.lane)
        return list(seen)


def _stats(name: str, spans: list[tuple[float, float]], depth: int,
           duration: float) -> IsrStats:
    durs = [b - a for a, b in spans]
    busy = sum(durs)
    starts = sorted(a for a, _ in spans)
    if len(starts) >= 2 and starts[-1] > starts[0]:          # período entre entradas
        freq = (len(starts) - 1) / (starts[-1] - starts[0])
    else:
        freq = len(durs) / duration if duration else 0.0
    return IsrStats(name, len(durs), freq,
                    min(durs, default=0.0), busy / len(durs) if durs else 0.0,
                    max(durs, default=0.0), depth,
                    100.0 * busy / duration if duration else 0.0, durs)


def build(events: list[ItmEvent], tick_s: float, image: FirmwareImage | None,
          top_functions: int = 6) -> Timeline:
    lanes = exception_lanes(image)
    imem = ImageMemory(image) if image is not None else None
    names: dict[int, str] = {}

    def marker_name(addr: int) -> str:
        if addr not in names:
            s = imem.cstring(addr) if imem is not None else None
            names[addr] = s or f"0x{addr:08X}"
        return names[addr]

    times = [e.t for e in events]
    t_first = min(times, default=0) * tick_s
    t_last = max(times, default=0) * tick_s
    duration = max(t_last - t_first, 0.0)

    intervals: list[Interval] = []
    spans: dict[str, list[tuple[float, float]]] = defaultdict(list)
    depth_max: dict[str, int] = defaultdict(int)
    stack: list[tuple[int, float, float]] = []     # (exceção, início total, início do trecho)
    thread_from: float | None = t_first
    unmatched = 0
    samples: list[tuple[float, str]] = []
    sleeping = 0
    open_marks: dict[str, list[float]] = defaultdict(list)
    mark_spans: dict[str, list[tuple[float, float]]] = defaultdict(list)

    resets: list[float] = []
    for e in events:
        t = e.t * tick_s - t_first
        if e.kind == "excecao" and e.value == 1 and e.action == "entra":
            # reset do núcleo: o que estava aberto acabou ali; Reset_Handler é o principal
            if stack:
                n, t_all, t_seg = stack[-1]
                intervals.append(Interval(lane_name(lanes, n), t_seg, t))
                stack = []
            elif thread_from is not None:
                intervals.append(Interval(THREAD, thread_from, t, "principal"))
            thread_from = t
            open_marks.clear()
            resets.append(t)
        elif e.kind == "excecao":
            if e.action == "entra":
                if stack:
                    n, t_all, t_seg = stack[-1]
                    intervals.append(Interval(lane_name(lanes, n), t_seg, t))
                elif thread_from is not None:
                    intervals.append(Interval(THREAD, thread_from, t, "principal"))
                    thread_from = None
                stack.append((e.value, t, t))
                name = lane_name(lanes, e.value)
                depth_max[name] = max(depth_max[name], len(stack))
            elif e.action == "sai":
                if not stack or stack[-1][0] != e.value:
                    unmatched += 1
                    stack = [s for s in stack if s[0] != e.value]
                    continue
                n, t_all, t_seg = stack.pop()
                name = lane_name(lanes, n)
                intervals.append(Interval(name, t_seg, t))
                spans[name].append((t_all, t))
                if stack:
                    m, a, _ = stack[-1]
                    stack[-1] = (m, a, t)
                else:
                    thread_from = t
            elif e.action == "retorna" and e.value == 0 and stack:
                # voltou ao principal com algo ainda na pilha: entrada sem saída (pacote
                # perdido ou corrompido) — fecha e recomeça do principal
                n, t_all, t_seg = stack[-1]
                intervals.append(Interval(lane_name(lanes, n), t_seg, t))
                unmatched += len(stack)
                stack = []
                thread_from = t
        elif e.kind in ("overflow", "corrompido"):        # eventos perdidos: recomeça limpo
            if stack:
                n, t_all, t_seg = stack[-1]
                intervals.append(Interval(lane_name(lanes, n), t_seg, t))
                stack = []
                thread_from = t
            open_marks.clear()
            unmatched += 1
        elif e.kind == "pc":
            f = image.function_at(e.value) if image is not None else None
            samples.append((t, f[0] if f else f"0x{e.value:08X}"))
        elif e.kind == "dormindo":
            sleeping += 1
            samples.append((t, "(dormindo)"))
        elif e.kind == "estimulo" and e.port in (MARK_ENTER_PORT, MARK_EXIT_PORT):
            name = marker_name(e.value)
            if e.port == MARK_ENTER_PORT:
                if open_marks[name]:          # saída anterior perdida (marcas não são recursivas)
                    unmatched += 1
                    open_marks[name].clear()
                open_marks[name].append(t)
            elif open_marks[name]:
                a = open_marks[name].pop()
                intervals.append(Interval(f"{name} [marcada]", a, t, "marcador"))
                mark_spans[name].append((a, t))
    if thread_from is not None and duration > thread_from:
        intervals.append(Interval(THREAD, thread_from, duration, "principal"))

    counts = Counter(n for _, n in samples)
    top = [n for n, _ in counts.most_common(top_functions)]
    ends = [t for t, _ in samples[1:]] + ([duration] if samples else [])
    gaps = sorted(b - a for a, b in zip([t for t, _ in samples], ends, strict=False))
    longest = 4 * gaps[len(gaps) // 2] if gaps else 0.0     # silêncio (reset, overflow):
    for (t, fname), end in zip(samples, ends, strict=True):    # não estica a função por cima
        if fname in top:
            intervals.append(Interval(fname, t, min(end, t + longest) if longest else end,
                                      "funcao"))

    isr = sorted((_stats(n, sp, depth_max[n], duration) for n, sp in spans.items()),
                 key=lambda s: -s.busy_pct)
    marks = sorted((_stats(n, sp, 1, duration) for n, sp in mark_spans.items()),
                   key=lambda s: -s.busy_pct)
    return Timeline(intervals, duration, isr, counts.most_common(), marks,
                    len(samples) - sleeping, sleeping, unmatched, samples, resets)


def load_series(tl: Timeline, window: float, idle: set[str]) -> dict[str, list[float]]:
    """Carga por janela: % do tempo em interrupções (exato, pelas exceções) e
    ocupação total estimada pelas amostras de PC (100% - amostras em funções ociosas)."""
    if tl.duration <= 0 or window <= 0:
        return {"t": [], "interrupcoes": []}
    n = max(int(tl.duration / window), 1)
    busy = [0.0] * n
    for iv in tl.intervals:
        if iv.kind != "isr":
            continue
        a, b = iv.start, iv.end
        k = int(a / window)
        while a < b and k < n:
            edge = min(b, (k + 1) * window)
            busy[k] += edge - a
            a, k = edge, k + 1
    out = {"t": [(k + 0.5) * window for k in range(n)],
           "interrupcoes": [min(100.0, 100.0 * v / window) for v in busy]}
    if tl.samples:
        tot = [0] * n
        ociosas = [0] * n
        for t, name in tl.samples:
            k = min(int(t / window), n - 1)
            tot[k] += 1
            ociosas[k] += name in idle or name == "(dormindo)"
        out["ocupacao_total"] = [100.0 * (1 - o / c) if c else 0.0
                                 for o, c in zip(ociosas, tot, strict=True)]
    return out


@dataclass
class Starvation:
    """Maior trecho em que o principal não rodou (interrupção em laço, flag não limpa)."""

    start:    float
    duration: float
    culprit:  str            # interrupção que mais ocupou o trecho
    entries:  int            # entradas dela no trecho


def starvation(tl: Timeline) -> Starvation | None:
    """Maior intervalo entre dois trechos do principal (só com trace de exceções)."""
    # Trecho de duração zero = encadeamento (tail-chain): saída e nova entrada no mesmo
    # carimbo, o principal não chegou a rodar.
    thread = sorted((iv for iv in tl.intervals if iv.kind == "principal" and iv.end > iv.start),
                    key=lambda iv: iv.start)
    if not thread:
        return None
    best = (0.0, 0.0)
    prev_end = 0.0 if thread[0].start > 0 else thread[0].end
    for iv in thread:
        gap = iv.start - prev_end
        if gap > best[1]:
            best = (prev_end, gap)
        prev_end = max(prev_end, iv.end)
    if tl.duration - prev_end > best[1]:
        best = (prev_end, tl.duration - prev_end)
    a, d = best
    busy: dict[str, float] = defaultdict(float)
    count: Counter[str] = Counter()
    for iv in tl.intervals:
        if iv.kind == "isr" and iv.end > a and iv.start < a + d:
            busy[iv.lane] += min(iv.end, a + d) - max(iv.start, a)
            count[iv.lane] += 1
    culprit = max(busy, key=lambda k: busy[k]) if busy else ""
    return Starvation(a, d, culprit, count[culprit])


def missed(tl: Timeline, lane: str, period: float, tolerance: float = 1.5
           ) -> list[tuple[float, float]]:
    """Intervalos entre entradas de `lane` maiores que tolerance * período: (t, intervalo)."""
    starts = sorted(iv.start for iv in tl.intervals if iv.lane == lane and iv.kind == "isr")
    resets = sorted(tl.resets)
    out = []
    for a, b in pairwise(starts):
        if b - a > tolerance * period and not any(a <= r <= b for r in resets):
            out.append((a, b - a))
    return out


def match_lane(name: str, lanes: set[str] | list[str]) -> str | None:
    """Faixa da captura para o nome digitado: "SysTick" acha "SysTick_Handler",
    "TIM2" acha "TIM2_IRQHandler"; maiúsculas não importam."""
    by = {x.lower(): x for x in lanes}
    n = name.strip().lower()
    for cand in (n, n + "_handler", n + "_irqhandler"):
        if cand in by:
            return by[cand]
    return None


def parse_periods(text: str) -> dict[str, float]:
    """ "SysTick_Handler = 0.25 ms; TIM2_IRQHandler = 1 ms" → {nome: segundos}."""
    units = {"s": 1.0, "ms": 1e-3, "us": 1e-6, "µs": 1e-6}
    out = {}
    for part in text.replace("\n", ";").split(";"):
        if not part.strip():
            continue
        name, sep, rhs = part.partition("=")
        bits = rhs.split()
        try:
            if not sep or not bits:
                raise ValueError
            val = float(bits[0].replace(",", "."))
            unit = units[bits[1]] if len(bits) > 1 else 1e-3
        except (ValueError, KeyError):
            raise ValueError(f"período inválido '{part.strip()}' "
                             "(ex.: SysTick_Handler = 1 ms)") from None
        if val <= 0:
            raise ValueError(f"período deve ser positivo em '{part.strip()}'")
        out[name.strip()] = val * unit
    return out
