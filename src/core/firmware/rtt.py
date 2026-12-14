"""Console RTT pela porta de debug — funciona com qualquer sonda (ST-Link, FT2232H, J-Link).

O RTT é um bloco de controle na RAM do alvo ("SEGGER RTT" + buffers circulares).
O host lê os dados entre RdOff e WrOff e avança RdOff; para enviar, escreve
no buffer de descida e avança WrOff. Layout público do bloco (o mesmo que o
pyOCD descreve em pyocd.debug.rtt):

    char  acID[16]; int32 MaxNumUpBuffers; int32 MaxNumDownBuffers;
    struct { char* sName; char* pBuffer; u32 SizeOfBuffer; u32 WrOff; u32 RdOff;
             u32 Flags; } aUp[MaxNumUpBuffers], aDown[MaxNumDownBuffers];

O firmware precisa incluir uma implementação de RTT (a da SEGGER ou outra com
o mesmo layout, como a do firmware de demonstração).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from core.firmware.elf import FirmwareImage
from core.firmware.memory import read_bytes, read_words, write_bytes

RTT_ID = b"SEGGER RTT"
_HDR = 24
_BUF = 24
_MAX_BUFFERS = 16


class RttError(Exception):
    pass


@dataclass(frozen=True)
class _Ring:
    address: int          # endereço da descrição do buffer
    data: int             # pBuffer
    size: int


def find_control_block(mem: Any, image: FirmwareImage | None = None,
                       search: tuple[int, int] | None = None) -> int | None:
    """Endereço do bloco: símbolo _SEGGER_RTT do .elf ou busca do ID numa faixa de RAM."""
    if image is not None:
        sym = image.symbol("_SEGGER_RTT")
        if sym is not None:
            return sym.address
    if search is None:
        return None
    start, size = search
    chunk = 4096
    for base in range(start & ~3, start + size, chunk):
        data = read_bytes(mem, base, min(chunk + 16, start + size - base))
        i = data.find(RTT_ID)
        if i >= 0 and i % 4 == 0:
            return base + i
    return None


class RttConsole:
    """Leitura e escrita nos canais RTT de um bloco já inicializado pelo firmware."""

    def __init__(self, mem: Any, address: int) -> None:
        self.mem, self.address = mem, address
        head = read_bytes(mem, address, _HDR)
        if not head.startswith(RTT_ID):
            raise RttError(f"bloco RTT não inicializado em 0x{address:08X} "
                           "(o firmware ainda não chamou a inicialização do RTT?)")
        n_up = int.from_bytes(head[16:20], "little", signed=True)
        n_down = int.from_bytes(head[20:24], "little", signed=True)
        if not (0 < n_up <= _MAX_BUFFERS and 0 <= n_down <= _MAX_BUFFERS):
            raise RttError(f"bloco RTT inválido: {n_up} canais de subida, {n_down} de descida")
        self.up = [self._ring(address + _HDR + i * _BUF) for i in range(n_up)]
        base_down = address + _HDR + n_up * _BUF
        self.down = [self._ring(base_down + i * _BUF) for i in range(n_down)]

    def _ring(self, desc: int) -> _Ring:
        w = read_words(self.mem, desc, 3)
        return _Ring(desc, w[1], w[2])

    def read(self, channel: int = 0) -> bytes:
        """Tudo que o firmware escreveu desde a última leitura no canal de subida."""
        r = self.up[channel]
        wr, rd = read_words(self.mem, r.address + 12, 2)
        if r.size == 0 or wr >= r.size or rd >= r.size:
            raise RttError(f"canal {channel}: offsets inválidos (WrOff={wr}, RdOff={rd})")
        if wr == rd:
            return b""
        if wr > rd:
            data = read_bytes(self.mem, r.data + rd, wr - rd)
        else:
            data = read_bytes(self.mem, r.data + rd, r.size - rd) + read_bytes(self.mem, r.data, wr)
        self.mem.write_mem32(r.address + 16, wr)          # RdOff = WrOff
        return data

    def write(self, data: bytes, channel: int = 0) -> int:
        """Envia `data` pelo canal de descida; devolve quantos bytes couberam."""
        if not self.down:
            raise RttError("o firmware não tem canal RTT de descida")
        r = self.down[channel]
        wr, rd = read_words(self.mem, r.address + 12, 2)
        free = (rd - wr - 1) % r.size
        data = data[:free]
        first = min(len(data), r.size - wr)
        write_bytes(self.mem, r.data + wr, data[:first])
        if len(data) > first:
            write_bytes(self.mem, r.data, data[first:])
        self.mem.write_mem32(r.address + 12, (wr + len(data)) % r.size)
        return len(data)
