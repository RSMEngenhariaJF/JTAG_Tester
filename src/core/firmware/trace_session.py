"""Sessão de captura do Analisador de trace (ferramenta à parte, fora do plano de testes).

Captura o SWO com o firmware rodando, opcionalmente disparada pelo reset do alvo:

- ``imediato``      — grava desde já;
- ``reset``         — armada: espera um reset (botão da placa, outro equipamento no
  NRST, watchdog...) e marca o instante; guarda um trecho antes dele;
- ``aplicar_reset`` — igual, mas a própria ferramenta reseta o alvo pela sonda.

O reset é visto pelo bit S_RESET_ST do DHCSR (fica em 1 depois de um reset do
núcleo e zera na leitura). DWT/ITM/TPIU ficam no domínio de debug e normalmente
sobrevivem ao reset do sistema; mesmo assim a configuração é reaplicada logo
depois. Se o firmware mudar o clock no boot (PLL), o SWO só fica legível depois
disso — informe como referência o clock final.

Sem Qt: ``run()`` bloqueia (chamar num thread); ``recent()`` e ``status`` podem
ser lidos de outro thread durante a captura.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any

from core.firmware.dwt import (
    TraceCapture,
    TraceConfig,
    Watch,
    capture,
    configure,
    pc_period_for,
)
from core.firmware.elf import FirmwareImage
from core.firmware.itm import ItmEvent
from core.firmware.races import (
    Access,
    RaceEvent,
    accesses,
    capture_problems,
    contexts_by_function,
    detect,
)
from core.firmware.timeline import MARK_ENTER_PORT, MARK_EXIT_PORT, THREAD, Timeline, build
from core.firmware.trace_report import access_timeline

DHCSR = 0xE000EDF0
S_RESET_ST = 1 << 25
INCONCLUSIVE = "DETECÇÃO DE RACE NÃO CONCLUSIVA: "
START_MODES = {"imediato": "Imediato",
               "reset": "No próximo reset (armar)",
               "aplicar_reset": "Aplicar reset e capturar"}


@dataclass
class SessionConfig:
    cpu_hz:     int
    swo_hz:     int = 8_000_000
    ref_hz:     int = 0
    exceptions: bool = True
    pc_samples: bool = True
    pc_share:   float = 0.35
    markers:    bool = True
    variables:  list[str] = field(default_factory=list)
    start:      str = "imediato"
    seconds:    float = 2.0          # depois do disparo
    pre_ms:     float = 30.0         # guardado antes do reset
    max_wait_s: float = 600.0        # espera máxima pelo reset


@dataclass
class SessionResult:
    capture:   TraceCapture
    events:    list[ItmEvent]
    tick_s:    float
    trigger_s: float | None          # instante do reset na linha do tempo (s)
    timeline:  Timeline
    accesses:  list[Access]
    races:     list[RaceEvent]
    watches:   list[Watch]
    notes:     list[str]


def trace_config(cfg: SessionConfig, watches: list[Watch]) -> TraceConfig:
    pc = pc_period_for(cfg.cpu_hz, cfg.swo_hz, cfg.pc_share) if cfg.pc_samples else 0
    ports = (1 << MARK_ENTER_PORT | 1 << MARK_EXIT_PORT) if cfg.markers else 0
    return TraceConfig(exceptions=cfg.exceptions, pc_period=pc, timestamps=True,
                       watches=watches, stim_ports=ports)


def make_watches(image: FirmwareImage, names: list[str], mem: Any = None) -> list[Watch]:
    from core.firmware.expr import locate
    out = []
    for n in names:
        loc = locate(image, n, mem)
        out.append(Watch(n, loc.address, max(loc.ctype.size, 1), False))
    return out


def analyze(events: list[ItmEvent], tick_s: float, image: FirmwareImage | None,
            watches: list[Watch], donos: dict[str, str] | None = None
            ) -> tuple[Timeline, list[Access], list[RaceEvent]]:
    """Linha do tempo (interrupções, funções, marcas) + faixas de acesso às variáveis."""
    tl = build(events, tick_s, image)
    if not any(e.kind == "excecao" for e in events):      # sem trace de exceções a faixa
        tl.intervals = [iv for iv in tl.intervals if iv.lane != THREAD]   # não informa nada
    acc: list[Access] = []
    races: list[RaceEvent] = []
    if watches:
        acc = accesses(events, tick_s, watches, image, donos)
        races = detect(acc, frozenset(w.name for w in watches if w.size > 4))
        extra = access_timeline(acc, tl.duration)
        tl.intervals.extend(extra.intervals)
    return tl, acc, races


class TraceSession:
    def __init__(self, mem: Any, image: FirmwareImage | None, cfg: SessionConfig) -> None:
        self.mem = mem
        self.image = image
        self.cfg = cfg
        self.watches = make_watches(image, cfg.variables, mem) if image and cfg.variables else []
        self.tcfg = trace_config(cfg, self.watches)
        self.status = "parada"
        self._lock = threading.Lock()
        self._events: list[ItmEvent] = []
        self._stop = threading.Event()
        self._trigger_idx: int | None = None
        self._trigger_host: float | None = None
        self._t0 = 0.0
        self._last_dhcsr = 0.0
        self._reset_sent = False
        self._fed = 0
        self.notes: list[str] = []

    # ── Controle (qualquer thread) ───────────────────────────────────────

    def stop(self) -> None:
        self._stop.set()

    @property
    def triggered(self) -> bool:
        return self._trigger_idx is not None

    def recent(self, last_s: float) -> list[ItmEvent]:
        """Cópia dos eventos dos últimos ``last_s`` segundos do alvo (prévia ao vivo)."""
        tick = self.tcfg.ts_prescale / self.cfg.cpu_hz
        with self._lock:
            if not self._events:
                return []
            t_end = self._events[-1].t
            lim = t_end - last_s / tick
            i = len(self._events)
            while i > 0 and self._events[i - 1].t >= lim:
                i -= 1
            return list(self._events[i:])

    # ── Captura (thread de trabalho) ─────────────────────────────────────

    def _on_events(self, new: list[ItmEvent]) -> bool:
        with self._lock:
            self._fed += len(new)
            self._events.extend(new)
            if self._trigger_idx is None and self.cfg.start != "imediato":
                keep = 200_000                                # antes do disparo: só o fim
                if len(self._events) > 2 * keep:
                    del self._events[:-keep]
        return False

    def _reset_seen(self) -> bool:
        try:
            return bool(self.mem.read_mem32(DHCSR) & S_RESET_ST)
        except Exception:                                     # alvo em reset: tenta de novo
            return False

    def _poll(self) -> bool:
        if self._stop.is_set():
            return True
        now = time.perf_counter()
        if self._trigger_idx is None:
            if self.cfg.start == "aplicar_reset" and not self._reset_sent \
                    and now - self._t0 > self.cfg.pre_ms / 1e3 + 0.2:
                self._reset_sent = True
                self.status = "aplicando reset"
                try:
                    pulse = getattr(self.mem, "pulse_reset_pin", None)
                    if pulse is not None:
                        pulse()                               # NRST: como o botão da placa
                    else:                                     # reset por software: o pyOCD
                        self.mem.reset_system()               # lê o DHCSR e apaga o aviso
                        self._mark_trigger(time.perf_counter())
                except Exception as exc:
                    self.notes.append(f"reset pela sonda falhou: {exc}")
            if now - self._last_dhcsr >= 0.01:
                self._last_dhcsr = now
                if self._trigger_idx is None and self._reset_seen():
                    self._mark_trigger(now)
                    try:                                      # garante DWT/ITM após o reset
                        configure(self.mem, self.tcfg, self.cfg.cpu_hz, self.cfg.swo_hz,
                                  self.cfg.ref_hz, getattr(self.mem, "system_debug_ap", None))
                    except Exception as exc:
                        self.notes.append(f"reconfiguração após o reset falhou: {exc}")
            if self._trigger_idx is None and now - self._t0 > self.cfg.max_wait_s:
                self.notes.append("tempo de espera pelo reset esgotado")
                return True
            return False
        return now - (self._trigger_host or self._t0) >= self.cfg.seconds

    def _mark_trigger(self, now: float) -> None:
        with self._lock:
            self._trigger_idx = len(self._events)
        self._trigger_host = now
        self.status = "capturando (após o reset)"

    def run(self) -> SessionResult:
        self._t0 = time.perf_counter()
        self._reset_seen()                                    # zera o bit (leitura limpa)
        if self.cfg.start == "imediato":
            self._trigger_idx, self._trigger_host = 0, self._t0
            self.status = "capturando"
        else:
            self.status = "aguardando reset"
        limit = self.cfg.seconds + (self.cfg.max_wait_s if self.cfg.start != "imediato" else 0)
        cap = capture(self.mem, self.tcfg, self.cfg.cpu_hz, self.cfg.swo_hz, limit + 1,
                      self.cfg.ref_hz, stop=self._on_events, on_poll=self._poll,
                      keep_events=False)
        self.status = "analisando"
        with self._lock:
            events = list(self._events) + cap.events      # cap.events: só o resto do decodificador
        tick = cap.tick_s
        trigger_s = None
        if self.cfg.start != "imediato":
            if self._trigger_idx is None:
                self.notes.append("nenhum reset detectado")
                ev = events
            else:
                ti = min(self._trigger_idx, len(events) - 1) if events else 0
                ti = self._refine_trigger(events, ti)
                t_trig = events[ti].t if events else 0
                lim = t_trig - self.cfg.pre_ms / 1e3 / tick if tick else t_trig
                start = ti
                while start > 0 and events[start - 1].t >= lim:
                    start -= 1
                ev = events[start:]
                trigger_s = (t_trig - ev[0].t) * tick if ev else 0.0
        else:
            ev = events
        notes = list(cap.notes) + self.notes
        donos = contexts_by_function(self.image) if self.watches else {}
        tl, acc, races = analyze(ev, tick, self.image, self.watches, donos)
        if self.watches:
            probs = capture_problems(acc, self.watches, cap.overflows)
            if probs:
                notes.insert(0, INCONCLUSIVE + "; ".join(probs) + ". Vigie uma variável por "
                             "vez e desligue o trace de exceções.")
        self.status = "concluída"
        return SessionResult(cap, ev, tick, trigger_s, tl, acc, races, self.watches, notes)

    def _refine_trigger(self, events: list[ItmEvent], ti: int) -> int:
        """O host vê o reset alguns ms fora do lugar (dados ainda no buffer da sonda).
        Durante o reset o trace fica mudo: o instante exato é o primeiro evento depois
        do maior silêncio perto do índice (o firmware recomeçando)."""
        lo, hi = max(1, ti - 20_000), min(len(events), ti + 20_000)
        for k in range(lo - 1, hi):                           # o núcleo avisa: exceção 1
            e = events[k]
            if e.kind == "excecao" and e.value == 1 and e.action == "entra":
                self.notes.append("reset localizado no trace (entrada na exceção Reset)")
                return k
        tick = self.tcfg.ts_prescale / self.cfg.cpu_hz
        best, gap = ti, 1e-3 / tick                           # silêncio mínimo: 1 ms
        for k in range(lo, hi):
            d = events[k].t - events[k - 1].t
            if d > gap:
                best, gap = k, d
        if best != ti:
            self.notes.append(f"reset localizado no trace pelo silêncio de "
                              f"{gap * tick * 1e3:.1f} ms (o firmware recomeça aqui)")
        else:
            self.notes.append("reset marcado pelo instante em que a sonda o viu "
                              "(precisão de alguns ms)")
        return best
