"""Configuração do trace por hardware (DWT + ITM + SWO) e captura pelo pino SWO.

O que o núcleo emite, sem parar o firmware (ARMv7-M: Cortex-M3/M4/M7):

- trace de exceções (DWT_CTRL.EXCTRCENA): entrada, saída e retorno de cada
  interrupção;
- amostras periódicas de PC (PCSAMPLENA) a cada 64·(N+1) ou 1024·(N+1) ciclos;
- trace de dados: até 4 comparadores (DWT_COMPn/MASKn/FUNCTIONn) emitem PC e
  valor de cada leitura/escrita na faixa vigiada;
- carimbo de tempo local (ITM_TCR.TSENA) em ciclos do núcleo / prescaler.

STM32F4/F7/L4: TPIU em 0xE0040000 e pino ligado por DBGMCU_CR.TRACE_IOEN.
STM32H7: SWO próprio na APB-D (AP2: SWO 0xE00E3000, SWTF 0xE00E4000) e clocks de
trace em DBGMCU_CR; o clock de referência do SWO no H7 ainda precisa ser
confirmado em bancada (parâmetro ``ref_hz``). Endereços conferidos no manual de
referência, mas este caminho não foi validado em hardware.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from core.firmware.itm import ItmEvent, ItmStream
from core.firmware.swo import (
    DBGMCU_CR_F4,
    DEMCR,
    ITM_LAR,
    ITM_TCR,
    ITM_TER,
    ITM_TPR,
    TPIU_ACPR,
    TPIU_FFCR,
    TPIU_SPPR,
    TRACE_IOEN,
    TRCENA,
)

DWT_CTRL, DWT_CYCCNT, DWT_LAR = 0xE0001000, 0xE0001004, 0xE0001FB0
_UNLOCK = 0xC5ACCE55
CYCCNTENA, CYCTAP, PCSAMPLENA, EXCTRCENA = 1 << 0, 1 << 9, 1 << 12, 1 << 16
_SYNCTAP_24 = 1 << 10
ITMENA, TSENA, SYNCENA, TXENA = 1 << 0, 1 << 1, 1 << 2, 1 << 3
_TRACE_BUS_ID = 1 << 16
TS_PRESCALE = {1: 0, 4: 1, 16: 2, 64: 3}

FUNC_PC_DATA_RW = 0b0011       # emite PC + valor em leitura e escrita
FUNC_PC_DATA_W = 0b1111        # emite PC + valor só em escrita

# STM32H7, vistos pela AP2 (APB-D)
H7_DBGMCU_CR = 0xE00E1004
H7_TRACE_CLOCKS = 0x7 << 20    # TRACECLKEN | D1DBGCKEN | D3DBGCKEN
H7_SWO_BASE, H7_SWTF_BASE = 0xE00E3000, 0xE00E4000

SWO_BITS_PER_BYTE = 10         # NRZ (UART): 1 start + 8 dados + 1 stop
_BYTES = {"excecao": 6.0, "pc": 8.0, "dado": 12.0}  # média com carimbo local (medido no H753)


def comp_regs(n: int) -> tuple[int, int, int]:
    base = 0xE0001020 + 16 * n
    return base, base + 4, base + 8


@dataclass
class Watch:
    """Variável vigiada por um comparador do DWT."""

    name:    str
    address: int
    size:    int
    writes_only: bool = False

    def region(self) -> tuple[int, int]:
        """(endereço alinhado, nº de bits ignorados) que cobre a variável inteira."""
        bits = max(0, math.ceil(math.log2(max(self.size, 1))))
        while True:
            base = self.address & ~((1 << bits) - 1)
            if base + (1 << bits) >= self.address + self.size:
                return base, bits
            bits += 1


@dataclass
class TraceConfig:
    exceptions:  bool = True
    pc_period:   int = 0                     # ciclos entre amostras de PC (0 = desligado)
    timestamps:  bool = True
    ts_prescale: int = 1
    watches:     list[Watch] = field(default_factory=list)
    stim_ports:  int = 0                     # portas de estímulo ligadas (bit n = porta n)


# ── Amostragem de PC e banda ─────────────────────────────────────────────────

PC_PERIODS = sorted({(64 * (p + 1), 0, p) for p in range(16)}
                    | {(1024 * (p + 1), 1, p) for p in range(16)})


def pc_setting(period: int) -> tuple[int, int, int]:
    """(período real, CYCTAP, POSTPRESET): o menor período disponível ≥ o pedido."""
    for real, tap, post in PC_PERIODS:
        if real >= period:
            return real, tap, post
    return PC_PERIODS[-1]


def swo_capacity(swo_hz: int) -> float:
    """Bytes por segundo que o SWO consegue levar."""
    return swo_hz / SWO_BITS_PER_BYTE


def pc_period_for(cpu_hz: int, swo_hz: int, share: float = 0.5) -> int:
    """Menor período de amostra de PC que usa no máximo `share` da banda do SWO."""
    budget = swo_capacity(swo_hz) * share
    for real, _, _ in PC_PERIODS:
        if cpu_hz / real * _BYTES["pc"] <= budget:
            return real
    return PC_PERIODS[-1][0]


def bandwidth_note(cfg: TraceConfig, cpu_hz: int, swo_hz: int) -> tuple[float, str]:
    """Fração da banda usada só pelas amostras de PC e texto para o relatório."""
    cap = swo_capacity(swo_hz)
    pc_bps = cpu_hz / cfg.pc_period * _BYTES["pc"] if cfg.pc_period else 0.0
    frac = pc_bps / cap if cap else 1.0
    return frac, (f"SWO {swo_hz / 1e6:g} MHz ≈ {cap / 1000:.0f} kB/s; amostras de PC usam "
                  f"{frac * 100:.0f}% (exceções e acessos usam o restante)")


# ── Configuração no alvo ─────────────────────────────────────────────────────

def num_comparators(mem: Any) -> int:
    return int(mem.read_mem32(DWT_CTRL) >> 28) & 0xF


def _write(mem: Any, addr: int, value: int) -> None:
    mem.write_mem32(addr, value & 0xFFFFFFFF)


def configure(mem: Any, cfg: TraceConfig, cpu_hz: int, swo_hz: int, ref_hz: int = 0,
              apd: Any = None, stm32_trace_pin: bool = True) -> dict[int, int]:
    """Liga o trace pedido; devolve o estado anterior para ``restore``."""
    saved = {a: mem.read_mem32(a) for a in (DEMCR, DWT_CTRL, ITM_TCR, ITM_TER, ITM_TPR)}
    for n in range(len(cfg.watches)):
        for a in comp_regs(n):
            saved[a] = mem.read_mem32(a)

    _write(mem, DEMCR, saved[DEMCR] | TRCENA)
    ref = ref_hz or cpu_hz
    prescaler = max(round(ref / swo_hz) - 1, 0)
    if apd is not None:                                       # STM32H7
        apd.write_mem32(H7_DBGMCU_CR, apd.read_mem32(H7_DBGMCU_CR) | H7_TRACE_CLOCKS)
        for base in (H7_SWO_BASE, H7_SWTF_BASE):
            apd.write_mem32(base + 0xFB0, _UNLOCK)
        apd.write_mem32(H7_SWO_BASE + 0x010, prescaler)
        apd.write_mem32(H7_SWO_BASE + 0x0F0, 2)               # NRZ
        apd.write_mem32(H7_SWTF_BASE, apd.read_mem32(H7_SWTF_BASE) | 1)   # porta 0 = CM7
    else:
        if stm32_trace_pin:
            cr = mem.read_mem32(DBGMCU_CR_F4)
            _write(mem, DBGMCU_CR_F4, (cr & ~(0x3 << 6)) | TRACE_IOEN)
        _write(mem, TPIU_SPPR, 2)
        _write(mem, TPIU_ACPR, prescaler)
        _write(mem, TPIU_FFCR, 0x100)

    _write(mem, DWT_LAR, _UNLOCK)                              # sem efeito no M3/M4
    _write(mem, ITM_LAR, _UNLOCK)
    _write(mem, ITM_TCR, 0)                                    # desliga para trocar
    ctrl = CYCCNTENA | _SYNCTAP_24
    if cfg.pc_period:
        _, tap, post = pc_setting(cfg.pc_period)
        ctrl |= (post << 1) | (post << 5) | (CYCTAP if tap else 0)
    _write(mem, DWT_CTRL, ctrl)                                # recarrega o contador de PC
    if cfg.pc_period:
        ctrl |= PCSAMPLENA
    if cfg.exceptions:
        ctrl |= EXCTRCENA
    for n, w in enumerate(cfg.watches):
        comp, mask, func = comp_regs(n)
        base, bits = w.region()
        _write(mem, func, 0)
        _write(mem, comp, base)
        _write(mem, mask, bits)
        _write(mem, func, FUNC_PC_DATA_W if w.writes_only else FUNC_PC_DATA_RW)
    _write(mem, DWT_CTRL, ctrl)
    tcr = ITMENA | SYNCENA | TXENA | _TRACE_BUS_ID
    if cfg.timestamps:
        tcr |= TSENA | TS_PRESCALE.get(cfg.ts_prescale, 0) << 8
    _write(mem, ITM_TPR, 0)
    _write(mem, ITM_TER, cfg.stim_ports)
    _write(mem, ITM_TCR, tcr)
    return saved


def restore(mem: Any, saved: dict[int, int]) -> None:
    """Devolve DWT/ITM ao estado anterior (comparadores antes do controle)."""
    funcs = [a for a in saved if 0xE0001028 <= a < 0xE0001060 and (a - 0xE0001028) % 16 == 0]
    for a in funcs:
        _write(mem, a, 0)
    for a, v in saved.items():
        if a not in funcs and a != DWT_CTRL:
            _write(mem, a, v)
    for a in funcs:
        _write(mem, a, saved[a])
    _write(mem, DWT_CTRL, saved[DWT_CTRL])


# ── Captura ──────────────────────────────────────────────────────────────────

class TraceUnavailableError(RuntimeError):
    """A sonda ou o alvo não permitem a captura pedida."""


@dataclass
class TraceCapture:
    events:      list[ItmEvent]
    overflows:   int
    bytes:       int
    seconds:     float               # duração da captura no relógio do PC
    tick_s:      float               # segundos por tique de carimbo
    stopped_by:  str = "tempo"
    corrupt:     int = 0
    notes:       list[str] = field(default_factory=list)

    def at(self, t: int) -> float:
        return t * self.tick_s


def swo_probe(mem: Any) -> Any:
    probe = getattr(mem, "probe", None)
    caps = {getattr(c, "name", str(c)) for c in getattr(probe, "capabilities", ())}
    if probe is None or "SWO" not in caps:
        raise TraceUnavailableError("a sonda em uso não captura SWO pelo pyOCD")
    return probe


def capture(mem: Any, cfg: TraceConfig, cpu_hz: int, swo_hz: int, seconds: float,
            ref_hz: int = 0, stm32_trace_pin: bool = True,
            stop: Callable[[list[ItmEvent]], bool] | None = None,
            max_events: int = 2_000_000,
            on_poll: Callable[[], bool] | None = None,
            keep_events: bool = True) -> TraceCapture:
    """Configura, captura por `seconds` (ou até `stop(eventos)` devolver True) e restaura.

    ``on_poll()`` é chamado a cada volta do laço, com ou sem dados (no mesmo thread,
    pode usar a sonda): devolver True encerra a captura. Serve para parar pela
    interface e para vigiar o reset do alvo. Com ``keep_events=False`` os eventos só
    passam por ``stop`` (capturas longas sem acumular na memória)."""
    probe = swo_probe(mem)
    if cpu_hz <= 0:
        raise TraceUnavailableError("informe o clock da CPU (ou importe o .ioc no projeto)")
    if swo_hz > (ref_hz or cpu_hz):
        raise TraceUnavailableError("a velocidade do SWO não pode passar do clock de referência")
    apd = getattr(mem, "system_debug_ap", None)
    max_delta = 8 * cfg.pc_period // cfg.ts_prescale if cfg.pc_period else 0
    stream = ItmStream(timestamps=cfg.timestamps, max_delta=max_delta, ports=cfg.stim_ports)
    events: list[ItmEvent] = []
    saved = configure(mem, cfg, cpu_hz, swo_hz, ref_hz, apd, stm32_trace_pin)
    motivo = "tempo"
    t0 = time.perf_counter()
    probe.swo_start(swo_hz)
    try:
        while time.perf_counter() - t0 < seconds:
            if on_poll is not None and on_poll():
                motivo = "parada pelo usuário"
                break
            data = bytes(probe.swo_read() or b"")
            if not data:
                time.sleep(0.005)
                continue
            new = stream.feed(data)
            if keep_events:
                events += new
            if stop is not None and new and stop(new):
                motivo = "condição de parada"
                break
            if len(events) >= max_events:
                motivo = f"limite de {max_events} eventos"
                break
    finally:
        probe.swo_stop()
        restore(mem, saved)
    events += stream.flush()
    tick = cfg.ts_prescale / cpu_hz if cfg.timestamps else 0.0
    notes = []
    if apd is not None:
        notes.append("STM32H7: SWO configurado pela AP2 (debug do sistema, APB-D)")
    if stream.corrupt:
        notes.append(f"{stream.corrupt} trecho(s) corrompido(s) no transporte SWO (byte perdido "
                     "na linha ou na sonda) descartado(s) — reduza a velocidade do SWO")
    if stream.overflows:
        notes.append(f"{stream.overflows} overflow(s) do ITM: há eventos perdidos — "
                     "a captura está incompleta (reduza a taxa de PC ou suba o SWO)")
    return TraceCapture(events, stream.overflows, stream.bytes, time.perf_counter() - t0,
                        tick, motivo, stream.corrupt, notes)
