"""Alvo simulado rodando um firmware (.elf) — para testar os blocos de FIRMWARE sem placa.

Expõe a mesma interface do adaptador ST-Link (read/write_mem32, read/write_block32,
halt/resume/is_halted, read_core_register, reset_and_halt). A memória começa com
o conteúdo do .elf (flash e imagem inicial de .data na RAM). O "firmware" é
emulado pelo próprio simulador, ligado ao firmware de demonstração
(firmware_demo/demo.c) mas configurável:

    t = FirmwareTarget(FirmwareImage("firmware_demo/demo.elf"))
    t.counter("g_ticks", rate_hz=1000)          # contador que cresce com o tempo
    t.pc_mix({"ocioso": 0.5, "trabalho_pesado": 0.3, "main": 0.2})
    t.rtt_write("boot ok\\n")                   # firmware escrevendo no RTT
    t.raise_fault(cfsr=1 << 25, hfsr=1 << 30, fault_pc_func="provoca_falha")
"""

from __future__ import annotations

import itertools
import time
from collections.abc import Callable

from core.firmware.elf import FirmwareImage

DWT_PCSR, AIRCR = 0xE000101C, 0xE000ED0C
CFSR, HFSR, MMFAR, BFAR = 0xE000ED28, 0xE000ED2C, 0xE000ED34, 0xE000ED38
_RTT_UP = 24                     # descrição do 1º buffer de subida no bloco


class FirmwareTarget:
    def __init__(self, image: FirmwareImage, clock: Callable[[], float] = time.perf_counter,
                 pcsr: bool = True) -> None:
        self.image, self.clock = image, clock
        self.mem: dict[int, int] = {}                       # palavra alinhada -> valor
        self.halted = False
        self.pcsr = pcsr
        self.regs = [0] * 19
        self._counters: dict[int, tuple[float, float, int]] = {}  # addr -> (taxa, t0, v0)
        self._pcs = itertools.cycle([0])
        self._ready_after: float | None = None
        self._boot_t0 = clock()
        self._stack_use = 0
        self.writes: list[tuple[int, int]] = []
        self._load()
        self.mem[0xE0001000] = 0x40000000                  # DWT_CTRL: 4 comparadores

    # ── Memória ──────────────────────────────────────────────────────────

    def _addr(self, name: str) -> int:
        sym = self.image.symbol(name)
        if sym is None:
            raise KeyError(f"símbolo '{name}' não existe no .elf")
        return sym.address

    def _put_bytes(self, addr: int, data: bytes) -> None:
        for i, b in enumerate(data):
            a = addr + i
            w = self.mem.get(a & ~3, 0)
            sh = (a & 3) * 8
            self.mem[a & ~3] = (w & ~(0xFF << sh)) | (b << sh)

    def _load(self) -> None:
        import io

        from elftools.elf.elffile import ELFFile

        elf = ELFFile(io.BytesIO(self.image.data))
        for seg in elf.iter_segments():
            if seg["p_type"] == "PT_LOAD" and seg["p_filesz"]:
                data = seg.data()[: seg["p_filesz"]]
                self._put_bytes(seg["p_paddr"], data)          # flash
                self._put_bytes(seg["p_vaddr"], data)          # .data na RAM (após o boot)

    def poke(self, name: str, value: int, size: int = 4) -> None:
        var = self.image.variable(name)
        self._put_bytes(var.address, int(value).to_bytes(size, "little"))

    def read_mem32(self, addr: int) -> int:
        addr &= ~3
        if addr == DWT_PCSR:
            if not self.pcsr or self.halted:
                return 0xFFFFFFFF
            return next(self._pcs)
        if addr in self._counters:
            rate, t0, v0 = self._counters[addr]
            return (v0 + int((self.clock() - t0) * rate)) & 0xFFFFFFFF
        if self._ready_after is not None:
            ready = self.image.variable("g_ready").address
            if addr == ready & ~3:
                done = self.clock() - self._boot_t0 >= self._ready_after
                w = self.mem.get(addr, 0) & ~(0xFF << ((ready & 3) * 8))
                return w | ((1 if done else 0) << ((ready & 3) * 8))
        return self.mem.get(addr, 0)

    def write_mem32(self, addr: int, value: int) -> None:
        addr &= ~3
        self.writes.append((addr, value))
        if addr in self._counters:                        # o host reescreve o contador
            rate, _, _ = self._counters[addr]
            self._counters[addr] = (rate, self.clock(), value & 0xFFFFFFFF)
            return
        if addr == AIRCR and value == 0x05FA0004:
            self._boot_t0 = self.clock()
            return
        self.mem[addr] = value & 0xFFFFFFFF

    def read_block32(self, addr: int, count: int) -> list[int]:
        return [self.read_mem32(addr + 4 * i) for i in range(count)]

    def write_block32(self, addr: int, words: list[int]) -> None:
        for i, w in enumerate(words):
            self.write_mem32(addr + 4 * i, w)

    # ── Núcleo ───────────────────────────────────────────────────────────

    def halt(self) -> None:
        self.halted = True

    def resume(self) -> None:
        if self.halted and self._stack_use:
            top = self._addr("_estack")
            for a in range(top - self._stack_use, top, 4):
                self.mem[a] = 0x20001234                   # o firmware "usa" a pilha
        self.halted = False

    def is_halted(self) -> bool:
        return self.halted

    def read_core_register(self, reg: int) -> int:
        return self.regs[reg]

    def write_core_register(self, reg: int, value: int) -> None:
        self.regs[reg] = value

    def reset_and_halt(self) -> None:
        self.halted = True
        self._boot_t0 = self.clock()

    # ── Comportamento do firmware ────────────────────────────────────────

    def counter(self, name: str, rate_hz: float, start: int = 0) -> None:
        self._counters[self.image.variable(name).address] = (rate_hz, self.clock(), start)

    def pc_mix(self, weights: dict[str, float], total: int = 1000) -> None:
        seq = []
        for name, w in weights.items():
            sym = self.image.symbol(name)
            assert sym is not None, name
            seq += [sym.address + 2] * round(w * total)
        self._pcs = itertools.cycle(seq)

    def ready_after(self, seconds: float) -> None:
        self._ready_after = seconds

    def uses_stack(self, nbytes: int) -> None:
        self._stack_use = nbytes

    def rtt_write(self, text: str) -> None:
        cb = self._addr("_SEGGER_RTT")
        if self.read_mem32(cb) == 0:                            # inicializa como o firmware
            self._put_bytes(cb, b"SEGGER RTT\0\0\0\0\0\0")
            up = self._addr("rtt_up_mem")
            dn = self._addr("rtt_down_mem")
            for desc, buf, size in ((cb + _RTT_UP, up, 1024), (cb + _RTT_UP + 24, dn, 64)):
                self._put_bytes(desc, b"".join(v.to_bytes(4, "little")
                                               for v in (0, buf, size, 0, 0, 0)))
            self._put_bytes(cb + 16, (1).to_bytes(4, "little") + (1).to_bytes(4, "little"))
        desc = cb + _RTT_UP
        buf, size, wr = (self.read_mem32(desc + 4), self.read_mem32(desc + 8),
                         self.read_mem32(desc + 12))
        for ch in text.encode():
            self._put_bytes(buf + wr, bytes([ch]))
            wr = (wr + 1) % size
        self.write_mem32(desc + 12, wr)

    def rtt_received(self) -> bytes:
        """O que o host escreveu no canal de descida (o firmware 'leu')."""
        cb = self._addr("_SEGGER_RTT")
        desc = cb + _RTT_UP + 24
        buf, wr = self.read_mem32(desc + 4), self.read_mem32(desc + 12)
        raw = b"".join(self.read_mem32(buf + i).to_bytes(4, "little") for i in range(0, 64, 4))
        return raw[:wr]

    def raise_fault(self, cfsr: int, hfsr: int = 1 << 30, fault_pc_func: str = "provoca_falha",
                    exception: int = 3, bfar: int = 0) -> None:
        """Firmware parado num HardFault: registradores do SCB e pilha de exceção."""
        self.mem[CFSR], self.mem[HFSR], self.mem[BFAR] = cfsr, hfsr, bfar
        pc_f = self._addr(fault_pc_func) + 4
        handler = self._addr("HardFault_Handler")
        sp = 0x20007F00
        frame = [0, 1, 2, 3, 12, self._addr("main") + 0x10 | 1, pc_f, 0x01000000]
        for i, w in enumerate(frame):
            self.mem[sp + 4 * i] = w
        self.regs[13] = self.regs[17] = sp
        self.regs[14] = 0xFFFFFFF9                              # EXC_RETURN: thread, MSP
        self.regs[15] = handler + 2
        self.regs[16] = 0x01000000 | exception
