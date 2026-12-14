"""Fluxo SWO sintético (pacotes ITM/DWT) para testar trace, linha do tempo e races sem placa.

``demo_scenario`` imita o firmware_demo rodando: SysTick a cada 1 ms, PendSV a
cada 5 ticks, amostras de PC no principal, marcadores em trabalho_pesado e o
trace de dados de g_corrida — com a escrita do SysTick caindo, de tempos em
tempos, entre a leitura e a escrita do principal (race proposital).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace

from core.firmware.elf import FirmwareImage

_SIZE_CODE = {1: 1, 2: 2, 4: 3}
_EXC_FN = {"entra": 1, "sai": 2, "retorna": 3}


def _src(ident: int, hardware: bool, payload: bytes) -> bytes:
    return bytes([(ident << 3) | (4 if hardware else 0) | _SIZE_CODE[len(payload)]]) + payload


def stim(port: int, value: int, size: int = 4) -> bytes:
    return _src(port, False, value.to_bytes(size, "little"))


def exc(num: int, action: str) -> bytes:
    return _src(1, True, bytes([num & 0xFF, (num >> 8) & 1 | _EXC_FN[action] << 4]))


def pc_sample(pc: int) -> bytes:
    return _src(2, True, pc.to_bytes(4, "little"))


def data_pc(n: int, pc: int) -> bytes:
    return _src(8 + 2 * n, True, pc.to_bytes(4, "little"))


def data_value(n: int, write: bool, value: int, size: int = 4) -> bytes:
    return _src(16 + 2 * n + (1 if write else 0), True, (value & ((1 << 8 * size) - 1))
                .to_bytes(size, "little"))


def lts(delta: int) -> bytes:
    """Carimbo de tempo local (formato 2 para 1-6, formato 1 nos demais)."""
    out = bytearray()
    while True:
        chunk = min(delta, (1 << 28) - 1)
        if 1 <= chunk <= 6:
            out.append(chunk << 4)
        else:
            groups = []
            v = chunk
            while True:
                groups.append(v & 0x7F)
                v >>= 7
                if not v:
                    break
            out.append(0xC0)
            out += bytes(g | (0x80 if i < len(groups) - 1 else 0) for i, g in enumerate(groups))
        delta -= chunk
        if delta <= 0:
            return bytes(out)


@dataclass
class StreamBuilder:
    items: list[tuple[int, int, bytes]] = field(default_factory=list)

    def add(self, t: int, packet: bytes) -> None:
        self.items.append((t, len(self.items), packet))

    def build(self) -> bytes:
        out = bytearray(b"\x00" * 6 + b"\x80")             # sincronismo
        last = 0
        group_t: int | None = None
        for t, _, pkt in sorted(self.items):
            if group_t is not None and t != group_t:
                out += lts(group_t - last)
                last = group_t
            out += pkt
            group_t = t
        if group_t is not None:
            out += lts(group_t - last)
        return bytes(out)


class SimSwoProbe:
    """Sonda falsa com SWO: entrega o fluxo em pedaços."""

    capabilities = (SimpleNamespace(name="SWO"),)

    def __init__(self, stream: bytes, chunk: int = 8192) -> None:
        self._data, self._chunk, self._pos = stream, chunk, 0
        self.started: int | None = None
        self.stopped = False

    def swo_start(self, baud: int) -> None:
        self.started = baud

    def swo_stop(self) -> None:
        self.stopped = True

    def swo_read(self) -> bytes:
        part = self._data[self._pos:self._pos + self._chunk]
        self._pos += len(part)
        return part


def _func(image: FirmwareImage, name: str) -> int:
    sym = image.symbol(name)
    if sym is None:
        raise KeyError(name)
    return sym.address


def string_address(image: FirmwareImage, text: str) -> int:
    needle = text.encode() + b"\x00"
    for base, data in image.load_segments():
        i = data.find(needle)
        if i >= 0:
            return base + i
    raise KeyError(text)


def demo_scenario(image: FirmwareImage, cpu_hz: int = 16_000_000, seconds: float = 0.05,
                  pc_period: int = 1024, watch_corrida: int | None = 0,
                  markers: bool = True, rmw_every: int = 700, rmw_window: int = 200) -> bytes:
    """Fluxo como o do firmware_demo. `watch_corrida` = comparador de g_corrida (None = sem)."""
    b = StreamBuilder()
    total = int(seconds * cpu_hz)
    period = cpu_hz // 1000
    isr_len, pendsv_len = 300, 400
    systick = [(k * period + 500, k * period + 500 + isr_len) for k in range(1, total // period)]
    pendsv = [(e, e + pendsv_len) for k, (_, e) in enumerate(systick, 1) if k % 5 == 0]
    busy = sorted(systick + pendsv)

    def in_isr(t: int) -> tuple[int, int] | None:
        for a, e in busy:
            if a <= t < e:
                return a, e
        return None

    for a, e in systick:
        b.add(a, exc(15, "entra"))
        b.add(e, exc(15, "sai"))
    for a, e in pendsv:
        b.add(a, exc(14, "entra"))
        b.add(e, exc(14, "sai"))
    thread = ["trabalho_pesado"] * 5 + ["ocioso"] * 3 + ["incrementa_corrida", "trabalho_leve"]
    for k, t in enumerate(range(pc_period, total, pc_period)):
        hit = in_isr(t)
        if hit is not None:
            name = "SysTick_Handler" if hit in systick else "PendSV_Handler"
        else:
            name = thread[k % len(thread)]
        b.add(t, pc_sample(_func(image, name) + 4))
    if markers:
        nome = string_address(image, "trabalho_pesado")
        for t in range(1000, total - 3000, 5000):
            b.add(t, stim(30, nome))
            b.add(t + 2500, stim(31, nome))
    if watch_corrida is not None:
        n = watch_corrida
        valor = 0
        f_main = _func(image, "incrementa_corrida")
        f_isr = _func(image, "SysTick_Handler")
        events: list[tuple[int, str]] = [(a + 20, "isr") for a, _ in systick]
        events += [(t, "main") for t in range(300, total - rmw_window, rmw_every)
                   if in_isr(t) is None]
        lido_main: int | None = None
        for t, who in sorted(events):
            if who == "isr":
                b.add(t, data_pc(n, f_isr + 0x10))
                b.add(t, data_value(n, False, valor))
                valor += 1000
                b.add(t + 6, data_pc(n, f_isr + 0x14))
                b.add(t + 6, data_value(n, True, valor))
            else:
                b.add(t, data_pc(n, f_main + 4))
                b.add(t, data_value(n, False, valor))
                lido_main = valor
                tw = t + rmw_window
                while in_isr(tw) is not None:                 # escrita depois da interrupção
                    tw = in_isr(tw)[1] + 2                    # type: ignore[index]
                b.add(tw, data_pc(n, f_main + 0xC))
                b.add(tw, data_value(n, True, lido_main + 1))
                valor = lido_main + 1
    return b.build()
