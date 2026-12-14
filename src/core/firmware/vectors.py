"""Leitura do conteúdo do .elf como memória e da tabela de vetores do firmware."""

from __future__ import annotations

import bisect
from dataclasses import dataclass

from core.firmware.elf import FirmwareImage
from core.firmware.fault import exception_name

_VECTOR_SECTIONS = (".isr_vector", ".vectors", ".intvec", ".vector_table")
_VECTOR_SYMBOLS = ("g_pfnVectors", "__isr_vector", "__Vectors", "__vector_table", "g_vetores")


class ImageMemory:
    """Bytes de flash do .elf (endereço de carga), para ler código, constantes e vetores."""

    def __init__(self, image: FirmwareImage) -> None:
        segs = sorted(image.load_segments())
        self._starts = [a for a, _ in segs]
        self._segs = segs

    def read(self, addr: int, n: int) -> bytes | None:
        i = bisect.bisect_right(self._starts, addr) - 1
        if i < 0:
            return None
        base, data = self._segs[i]
        off = addr - base
        if off + n > len(data):
            return None
        return data[off:off + n]

    def u32(self, addr: int) -> int | None:
        raw = self.read(addr, 4)
        return int.from_bytes(raw, "little") if raw is not None else None

    def cstring(self, addr: int, max_len: int = 96) -> str | None:
        raw = self.read(addr, 1)
        if raw is None:
            return None
        out = bytearray()
        while len(out) < max_len:
            b = self.read(addr + len(out), 1)
            if not b or b == b"\x00":
                break
            out += b
        return out.decode("utf-8", "replace")


@dataclass
class Vector:
    number:  int          # número da exceção (16 = IRQ0)
    handler: str          # função tratadora
    address: int


def _table_address(image: FirmwareImage) -> tuple[int, int] | None:
    elf = image._elf
    for name in _VECTOR_SECTIONS:
        sec = elf.get_section_by_name(name)
        if sec is not None and sec["sh_size"] >= 8:
            return sec["sh_addr"], sec["sh_size"]
    for name in _VECTOR_SYMBOLS:
        sym = image.symbol(name)
        if sym is not None and sym.size >= 8:
            return sym.address, sym.size
    return None


def vector_table(image: FirmwareImage) -> list[Vector]:
    """Vetores 1..N com tratador conhecido no .elf (1 = Reset)."""
    where = _table_address(image)
    if where is None:
        return []
    mem = ImageMemory(image)
    base, size = where
    out = []
    for n in range(1, min(size // 4, 512)):
        addr = mem.u32(base + 4 * n)
        if not addr:
            continue
        f = image.function_at(addr & ~1)
        if f is not None and f[1] == 0:
            out.append(Vector(n, f[0], addr & ~1))
    return out


def exception_lanes(image: FirmwareImage | None) -> dict[int, str]:
    """Nome da faixa de cada exceção: a função tratadora (com o nome da exceção se repetida)."""
    if image is None:
        return {}
    vecs = [v for v in vector_table(image) if v.number >= 2]
    count: dict[str, int] = {}
    for v in vecs:
        count[v.handler] = count.get(v.handler, 0) + 1
    return {v.number: v.handler if count[v.handler] == 1
            else f"{v.handler} ({exception_name(v.number)})" for v in vecs}


def lane_name(lanes: dict[int, str], number: int) -> str:
    return lanes.get(number) or exception_name(number)
