"""Leitura e escrita de bytes arbitrários sobre a interface de 32 bits das sondas.

As sondas expõem read_mem32/write_mem32 (e, no ST-Link, read_block32). Aqui
ficam os acessos desalinhados e de tamanho qualquer, usados pelos leitores de
variáveis, RTT e comparação de flash.
"""

from __future__ import annotations

from typing import Any

# Leitura em bloco por vez: limita o tempo de cada transação no ST-Link.
_BLOCK_WORDS = 256


def read_words(mem: Any, addr: int, count: int) -> list[int]:
    """`count` palavras de 32 bits a partir de `addr` (alinhado em 4)."""
    if count <= 0:
        return []
    if hasattr(mem, "read_block32") and count > 1:
        out: list[int] = []
        while count:
            n = min(count, _BLOCK_WORDS)
            out += [int(w) & 0xFFFFFFFF for w in mem.read_block32(addr, n)]
            addr += 4 * n
            count -= n
        return out
    return [int(mem.read_mem32(addr + 4 * i)) & 0xFFFFFFFF for i in range(count)]


def read_bytes(mem: Any, addr: int, size: int) -> bytes:
    """`size` bytes a partir de `addr` (qualquer alinhamento)."""
    if size <= 0:
        return b""
    start = addr & ~3
    end = (addr + size + 3) & ~3
    words = read_words(mem, start, (end - start) // 4)
    raw = b"".join(w.to_bytes(4, "little") for w in words)
    off = addr - start
    return raw[off: off + size]


def write_bytes(mem: Any, addr: int, data: bytes) -> None:
    """Escreve `data` em `addr` por leitura-modificação-escrita de palavras.

    Os bytes vizinhos da mesma palavra são preservados com o valor lido logo
    antes; não use em memória que o firmware altera ao mesmo tempo.
    """
    if not data:
        return
    start = addr & ~3
    end = (addr + len(data) + 3) & ~3
    buf = bytearray(read_bytes(mem, start, end - start))
    off = addr - start
    buf[off: off + len(data)] = data
    for i in range(0, len(buf), 4):
        mem.write_mem32(start + i, int.from_bytes(buf[i: i + 4], "little"))
