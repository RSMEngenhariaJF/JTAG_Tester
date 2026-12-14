"""Monitor de heap pela sonda (lê a memória com o firmware rodando).

Alocadores reconhecidos pelos símbolos do .elf:

- FreeRTOS heap_4 / heap_5: ``xFreeBytesRemaining``,
  ``xMinimumEverFreeBytesRemaining`` e a lista livre ``xStart`` → ``pxEnd``
  (BlockLink_t: próximo em +0, tamanho em +4; bit de cima = bloco em uso);
- FreeRTOS heap_1/2/3: só ``xFreeBytesRemaining`` quando existe;
- newlib-nano: lista livre ``__malloc_free_list`` (tamanho em +0, próximo em
  +4) e topo do sbrk (``__sbrk_heap_end`` do sysmem.c do CubeMX ou
  ``__malloc_sbrk_start``); o limite é o fundo da pilha (_estack - _Min_Stack_Size).

Com várias leituras ao longo do tempo: tendência do livre (vazamento),
mínimo e fragmentação (1 - maior bloco livre / total livre). A lista é lida
com o firmware rodando: uma leitura no meio de uma alocação pode sair
inconsistente — essa amostra é descartada (``ok=False``).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from core.firmware.elf import FirmwareImage

ALLOCATED_BIT = 0x80000000
MAX_BLOCKS = 4096


@dataclass
class HeapLayout:
    kind:     str                     # freertos | freertos-simples | newlib-nano | newlib
    free_sym: int | None = None
    min_sym:  int | None = None
    start:    int | None = None       # xStart / __malloc_free_list
    end_ptr:  int | None = None       # &pxEnd
    brk_sym:  int | None = None       # &__sbrk_heap_end
    heap_lo:  int = 0                 # início da área (para validar ponteiros)
    heap_hi:  int = 0
    total:    int = 0

    def label(self) -> str:
        return {"freertos": "FreeRTOS heap_4/heap_5", "freertos-simples": "FreeRTOS (só o livre)",
                "newlib-nano": "newlib-nano (malloc)", "newlib": "newlib (sbrk)"}[self.kind]


@dataclass
class HeapSample:
    t:        float
    free:     int
    min_ever: int | None = None
    largest:  int | None = None
    blocks:   int | None = None
    ok:       bool = True


def _addr(image: FirmwareImage, *names: str) -> int | None:
    for n in names:
        s = image.symbol(n)
        if s is not None:
            return s.address
        v = image.variables.get(n)
        if v is not None:
            return v.address
    return None


def detect(image: FirmwareImage) -> HeapLayout | None:
    free = _addr(image, "xFreeBytesRemaining")
    if free is not None:
        lay = HeapLayout("freertos-simples", free, _addr(image, "xMinimumEverFreeBytesRemaining"))
        start, end = _addr(image, "xStart"), _addr(image, "pxEnd")
        if start is not None and end is not None:
            lay.kind, lay.start, lay.end_ptr = "freertos", start, end
        heap = image.variables.get("ucHeap")
        if heap is not None:
            lay.heap_lo, lay.heap_hi = heap.address, heap.address + heap.ctype.size
            lay.total = heap.ctype.size
        return lay
    brk = _addr(image, "__sbrk_heap_end", "heap_end", "__malloc_sbrk_start")
    if brk is None:
        return None
    lo = _addr(image, "_end", "end", "__heap_start", "_heap_start") or 0
    top = _addr(image, "_estack", "__StackTop")
    size = image.symbol("_Min_Stack_Size")
    hi = (top - size.address) if top is not None and size is not None else 0
    lay = HeapLayout("newlib", brk_sym=brk, heap_lo=lo, heap_hi=hi, total=max(hi - lo, 0))
    fl = _addr(image, "__malloc_free_list")
    if fl is not None:
        lay.kind, lay.start = "newlib-nano", fl
    return lay


def read(mem: Any, lay: HeapLayout, t: float = 0.0) -> HeapSample:
    rd = mem.read_mem32

    def valid(p: int) -> bool:
        return not lay.heap_hi or lay.heap_lo <= p < lay.heap_hi

    if lay.kind.startswith("freertos"):
        free = rd(lay.free_sym)
        s = HeapSample(t, free, rd(lay.min_sym) if lay.min_sym is not None else None)
        if lay.kind != "freertos" or lay.start is None or lay.end_ptr is None:
            return s
        end = rd(lay.end_ptr)
        p, n, largest, total = rd(lay.start), 0, 0, 0
        while p and p != end and n < MAX_BLOCKS:
            if not valid(p):
                s.ok = False
                break
            size = rd(p + 4) & ~ALLOCATED_BIT
            largest, total, n = max(largest, size), total + size, n + 1
            p = rd(p)
        if s.ok and p != end:
            s.ok = False
        s.largest, s.blocks = largest, n
        return s

    brk = rd(lay.brk_sym) if lay.brk_sym is not None else 0
    tail = max(lay.heap_hi - brk, 0) if brk and lay.heap_hi else 0
    if lay.kind == "newlib":
        return HeapSample(t, tail, largest=tail, blocks=0)
    p, n, largest, total = rd(lay.start), 0, tail, tail
    ok = True
    while p and n < MAX_BLOCKS:
        if not valid(p):
            ok = False
            break
        size = rd(p)
        largest, total, n = max(largest, size), total + size, n + 1
        p = rd(p + 4)
    return HeapSample(t, total, largest=largest, blocks=n, ok=ok)


@dataclass
class HeapTrend:
    slope_b_min: float        # bytes livres por minuto (negativo = consumo)
    stderr_b_min: float
    min_free:    int
    frag_max:    float        # 0..1
    drop:        int          # livre no começo - livre no fim

    @property
    def leaking(self) -> bool:
        return self.slope_b_min < 0 and abs(self.slope_b_min) > 3 * self.stderr_b_min


def trend(samples: list[HeapSample]) -> HeapTrend:
    good = [s for s in samples if s.ok]
    n = len(good)
    mins = [s.min_ever for s in good if s.min_ever is not None] + [s.free for s in good]
    frag = max((1 - s.largest / s.free for s in good if s.largest is not None and s.free),
               default=0.0)
    if n < 3:
        return HeapTrend(0.0, math.inf, min(mins, default=0), frag, 0)
    xs = [s.t / 60 for s in good]
    ys = [float(s.free) for s in good]
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx == 0:
        return HeapTrend(0.0, math.inf, min(mins), frag, 0)
    b = sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True)) / sxx
    res = sum((y - (my + b * (x - mx))) ** 2 for x, y in zip(xs, ys, strict=True))
    se = math.sqrt(res / (n - 2) / sxx) if n > 2 else math.inf
    return HeapTrend(b, se, min(mins), frag, int(ys[0] - ys[-1]))
