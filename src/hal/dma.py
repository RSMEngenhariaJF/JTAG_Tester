"""DMA de uso geral do STM32H7 (DMA1/DMA2 + DMAMUX1) — sem firmware.

Leva bytes entre a SRAM e um periférico na velocidade do periférico: o host
grava o buffer na SRAM pelo SWD (em bloco), arma o stream e só acompanha o
NDTR. Assim um UART a Mbaud fica fora do alcance da latência do SWD.

    s = DmaStream(pal, "DMA1", 7, request("UART8_TX"))
    s.start_m2p(periph_addr=TDR, mem_addr=0x24010000, count=n)
    s.wait_done(timeout_s)        # NDTR chegou a 0 (TCIF)
    s.restore()

Stream n do DMA1 usa o canal n do DMAMUX1; DMA2 usa os canais 8 a 15.
Números de requisição: STM32Cube FW_H7 v1.13.0, stm32h7xx_hal_dma.h
(DMA_REQUEST_xxx), iguais à tabela "DMAMUX1: assignment of multiplexer inputs"
do RM0433.
"""

from __future__ import annotations

import logging
import time

from hal.common import enable_clock

log = logging.getLogger("hal.dma")

_REQUEST = {
    "USART1_RX": 41, "USART1_TX": 42, "USART2_RX": 43, "USART2_TX": 44,
    "USART3_RX": 45, "USART3_TX": 46, "UART4_RX": 63, "UART4_TX": 64,
    "UART5_RX": 65, "UART5_TX": 66, "USART6_RX": 71, "USART6_TX": 72,
    "UART7_RX": 79, "UART7_TX": 80, "UART8_RX": 81, "UART8_TX": 82,
    "LPUART1_RX": 9, "LPUART1_TX": 10,
}

CR_EN, CR_MINC, CR_DIR_M2P = 1 << 0, 1 << 10, 0b01 << 6
CR_PL_HIGH = 0b10 << 16
_FLAG_SHIFT = (0, 6, 16, 22)          # posição dos flags do stream n % 4 no LISR/HISR
FEIF, DMEIF, TEIF, HTIF, TCIF = 1 << 0, 1 << 2, 1 << 3, 1 << 4, 1 << 5


def request(signal: str) -> int:
    """'UART8_TX' → 82."""
    try:
        return _REQUEST[signal.upper()]
    except KeyError:
        raise LookupError(f"requisição de DMA desconhecida: {signal}") from None


def write_bytes(mem, addr: int, data: bytes) -> None:
    """Grava bytes na memória do alvo (bloco de 32 bits quando o adaptador permite)."""
    data = data + b"\x00" * (-len(data) % 4)
    words = [int.from_bytes(data[i:i + 4], "little") for i in range(0, len(data), 4)]
    if hasattr(mem, "write_block32"):
        for i in range(0, len(words), 256):
            mem.write_block32(addr + 4 * i, words[i:i + 256])
    else:
        for i, w in enumerate(words):
            mem.write_mem32(addr + 4 * i, w)


def read_bytes(mem, addr: int, n: int) -> bytes:
    count = (n + 3) // 4
    if hasattr(mem, "read_block32"):
        words = []
        for i in range(0, count, 256):
            words += mem.read_block32(addr + 4 * i, min(256, count - i))
    else:
        words = [mem.read_mem32(addr + 4 * i) for i in range(count)]
    return b"".join(w.to_bytes(4, "little") for w in words)[:n]


class DmaStream:
    def __init__(self, pal, dma: str, stream: int, req: int) -> None:
        if not 0 <= stream <= 7:
            raise ValueError("stream de 0 a 7")
        self.pal, self.dma, self.n, self.req = pal, dma.upper(), stream, req
        self.mux_ch = stream + (8 if self.dma == "DMA2" else 0)
        self.r = {k: f"S{stream}{k}" for k in ("CR", "NDTR", "PAR", "M0AR", "FCR")}
        self.mux = f"DMAMUX_C{self.mux_ch}CR"
        enable_clock(pal, self.dma)
        self._saved = {k: pal.read_reg(self.dma, r) for k, r in self.r.items()}
        self._saved_mux = pal.read_reg("DMAMUX1", self.mux)

    # ── flags ─────────────────────────────────────────────────────────────
    def _flags_regs(self) -> tuple[str, str, int]:
        hi = self.n >= 4
        return ("HISR" if hi else "LISR"), ("HIFCR" if hi else "LIFCR"), _FLAG_SHIFT[self.n % 4]

    def flags(self) -> int:
        isr, _, sh = self._flags_regs()
        return self.pal.read_reg(self.dma, isr) >> sh & 0x3D

    def clear_flags(self) -> None:
        _, ifcr, sh = self._flags_regs()
        self.pal.write_reg(self.dma, ifcr, 0x3D << sh)

    # ── transferência ─────────────────────────────────────────────────────
    def _start(self, direction: int, periph_addr: int, mem_addr: int, count: int) -> None:
        if not 0 < count <= 0xFFFF:
            raise ValueError("NDTR de 1 a 65535 transferências")
        p, d = self.pal, self.dma
        self.stop()
        self.clear_flags()
        p.write_reg("DMAMUX1", self.mux, self.req)
        p.write_reg(d, self.r["PAR"], periph_addr)
        p.write_reg(d, self.r["M0AR"], mem_addr)
        p.write_reg(d, self.r["NDTR"], count)
        p.write_reg(d, self.r["FCR"], 0)                         # modo direto (sem FIFO)
        cr = direction | CR_MINC | CR_PL_HIGH                     # bytes (MSIZE/PSIZE = 0)
        p.write_reg(d, self.r["CR"], cr)
        p.write_reg(d, self.r["CR"], cr | CR_EN)
        log.info("%s S%d: %s %d bytes, req %d, mem 0x%08X", d, self.n,
                 "mem→perif" if direction else "perif→mem", count, self.req, mem_addr)

    def start_m2p(self, periph_addr: int, mem_addr: int, count: int) -> None:
        self._start(CR_DIR_M2P, periph_addr, mem_addr, count)

    def start_p2m(self, periph_addr: int, mem_addr: int, count: int) -> None:
        self._start(0, periph_addr, mem_addr, count)

    def remaining(self) -> int:
        return self.pal.read_reg(self.dma, self.r["NDTR"]) & 0xFFFF

    def wait_done(self, timeout_s: float) -> bool:
        """True se a transferência terminou (NDTR = 0) dentro do prazo."""
        deadline = time.perf_counter() + timeout_s
        while self.remaining():
            if self.flags() & (TEIF | DMEIF):
                return False
            if time.perf_counter() > deadline:
                return False
        return True

    def stop(self) -> None:
        p, d = self.pal, self.dma
        p.write_reg(d, self.r["CR"], p.read_reg(d, self.r["CR"]) & ~CR_EN)
        deadline = time.perf_counter() + 0.05
        while p.read_reg(d, self.r["CR"]) & CR_EN and time.perf_counter() < deadline:
            pass

    def restore(self) -> None:
        self.stop()
        self.clear_flags()
        p, d = self.pal, self.dma
        for k in ("PAR", "M0AR", "NDTR", "FCR"):
            p.write_reg(d, self.r[k], self._saved[k])
        p.write_reg("DMAMUX1", self.mux, self._saved_mux)
        p.write_reg(d, self.r["CR"], self._saved["CR"] & ~CR_EN)
