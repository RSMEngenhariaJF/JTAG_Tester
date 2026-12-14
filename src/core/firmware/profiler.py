"""Perfil de execução por amostragem do PC — sem trace e sem parar o núcleo.

O DWT_PCSR (ARMv7-M, C1.8.7) devolve o endereço de uma instrução executada
recentemente cada vez que é lido pela porta de debug. Lido muitas vezes, dá o
histograma de onde o núcleo passa o tempo: % por função e, somando as funções
"ociosas", a carga de CPU. A precisão é estatística: com N amostras, o erro de
uma fração p é da ordem de sqrt(p(1-p)/N).

O PCSR é opcional na arquitetura. Se não existir (lê 0 ou 0xFFFFFFFF sempre),
o modo intrusivo para o núcleo a cada amostra para ler o PC — altera o tempo
do firmware e deve ser indicado como tal no relatório.
"""

from __future__ import annotations

import math
from collections import Counter
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any

from core.firmware.elf import FirmwareImage

DEMCR = 0xE000EDFC
TRCENA = 1 << 24
DWT_PCSR = 0xE000101C
DWT_LAR = 0xE0001FB0
_UNLOCK = 0xC5ACCE55
_INVALID = (0x0, 0xFFFFFFFF)


def enable_dwt(mem: Any) -> int:
    """Liga o bloco de trace (TRCENA) e destrava o DWT (Cortex-M7). Devolve o DEMCR anterior."""
    demcr = int(mem.read_mem32(DEMCR))
    if not demcr & TRCENA:
        mem.write_mem32(DEMCR, demcr | TRCENA)
    with suppress(Exception):                     # sem efeito onde não há trava (M3/M4)
        mem.write_mem32(DWT_LAR, _UNLOCK)
    return demcr


def restore_dwt(mem: Any, demcr: int) -> None:
    if not demcr & TRCENA:
        mem.write_mem32(DEMCR, demcr)


def read_pcsr(mem: Any) -> int | None:
    v = int(mem.read_mem32(DWT_PCSR)) & 0xFFFFFFFF
    return None if v in _INVALID else v


def pcsr_available(mem: Any, tries: int = 16) -> bool:
    """True se o PCSR devolve endereços (núcleo rodando e registrador implementado)."""
    return any(read_pcsr(mem) is not None for _ in range(tries))


def sample_pcs(mem: Any, count: int, intrusive: bool = False) -> list[int | None]:
    """`count` amostras de PC. None = amostra inválida (núcleo parado, PCSR ausente)."""
    out: list[int | None] = []
    for _ in range(count):
        if intrusive:
            mem.halt()
            try:
                out.append(int(mem.read_core_register(15)) & 0xFFFFFFFF)
            finally:
                mem.resume()
        else:
            out.append(read_pcsr(mem))
    return out


@dataclass
class Profile:
    total: int                                   # amostras válidas
    invalid: int
    rows: list[tuple[str, int, float]] = field(default_factory=list)   # (função, n, %)
    idle_pct: float | None = None
    idle_functions: list[str] = field(default_factory=list)

    @property
    def load_pct(self) -> float | None:
        return None if self.idle_pct is None else 100.0 - self.idle_pct

    def uncertainty_pct(self, pct: float) -> float:
        """Desvio padrão (em pontos percentuais) de uma fração estimada por amostragem."""
        if not self.total:
            return 0.0
        p = pct / 100
        return 100 * math.sqrt(max(p * (1 - p), 0) / self.total)


def build_profile(image: FirmwareImage | None, pcs: list[int | None],
                  idle: list[str] | None = None) -> Profile:
    """Agrupa as amostras por função (sem .elf: por endereço) e soma as ociosas."""
    valid = [p for p in pcs if p is not None]
    counts: Counter[str] = Counter()
    for pc in valid:
        f = image.function_at(pc) if image else None
        counts[f[0] if f else (f"0x{pc:08X}" if image is None else "<fora de funções>")] += 1
    total = len(valid)
    rows = [(name, n, 100.0 * n / total) for name, n in counts.most_common()] if total else []
    prof = Profile(total, len(pcs) - total, rows)
    if idle and total:
        names = {s.strip() for s in idle if s.strip()}
        prof.idle_functions = sorted(names)
        prof.idle_pct = 100.0 * sum(n for name, n, _ in rows if name in names) / total
    return prof
