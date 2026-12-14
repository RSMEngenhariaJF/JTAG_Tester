"""Confere se o que está gravado na flash é o firmware do .elf.

Compara cada segmento carregável do .elf (endereço de carga) com a memória do
alvo. É o elo entre "este relatório analisou o .elf de SHA-256 X" e "a placa
estava rodando exatamente esse código".
"""

from __future__ import annotations

import zlib
from dataclasses import dataclass, field
from typing import Any

from core.firmware.elf import FirmwareImage
from core.firmware.memory import read_bytes

_CHUNK = 4096


@dataclass
class SegmentCheck:
    address: int
    size: int
    crc_elf: int
    crc_target: int
    first_diff: int | None = None          # endereço do 1º byte diferente

    @property
    def ok(self) -> bool:
        return self.first_diff is None


@dataclass
class FlashCheck:
    segments: list[SegmentCheck] = field(default_factory=list)
    skipped: list[tuple[int, int]] = field(default_factory=list)   # fora das faixas

    @property
    def ok(self) -> bool:
        return bool(self.segments) and all(s.ok for s in self.segments)

    @property
    def compared_bytes(self) -> int:
        return sum(s.size for s in self.segments)


def parse_ranges(text: str) -> list[tuple[int, int]]:
    """ "0x08000000-0x081FFFFF; 0x1FF00000-0x1FF0FFFF" -> [(início, fim inclusivo)]."""
    out = []
    for part in text.replace(",", ";").split(";"):
        if not part.strip():
            continue
        a, sep, b = part.partition("-")
        if not sep:
            raise ValueError(f"faixa inválida '{part.strip()}' (ex.: 0x08000000-0x081FFFFF)")
        out.append((int(a.strip(), 0), int(b.strip(), 0)))
    return out


def check_flash(mem: Any, image: FirmwareImage,
                ranges: list[tuple[int, int]]) -> FlashCheck:
    res = FlashCheck()
    for addr, data in image.load_segments():
        end = addr + len(data) - 1
        if not any(lo <= addr and end <= hi for lo, hi in ranges):
            res.skipped.append((addr, len(data)))
            continue
        crc_e = zlib.crc32(data)
        crc_t, first = 0, None
        for off in range(0, len(data), _CHUNK):
            part = data[off: off + _CHUNK]
            got = read_bytes(mem, addr + off, len(part))
            crc_t = zlib.crc32(got, crc_t)
            if first is None and got != part:
                first = addr + off + next(i for i, (x, y) in enumerate(zip(got, part,
                                                                          strict=True)) if x != y)
        res.segments.append(SegmentCheck(addr, len(data), crc_e, crc_t, first))
    return res
