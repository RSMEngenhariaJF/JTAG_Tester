"""Uso de pilha pela marca d'água: pinta a pilha com um padrão e vê até onde foi usada.

Feito pela sonda, sem mudar o firmware: com o núcleo parado no vetor de reset
(antes de qualquer código), a área da pilha principal (MSP) é preenchida com o
padrão; o firmware roda; depois, a primeira palavra diferente do padrão a
partir do fundo marca o ponto mais fundo já alcançado.

Limites: só a pilha principal (as pilhas de tarefas de um RTOS ficam no heap
ou em .bss); um código de inicialização que zere toda a RAM apagaria o padrão
(o resultado viraria 100% e o bloco avisa).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from core.firmware.elf import FirmwareImage
from core.firmware.memory import read_words

PATTERN = 0xA5A5A5A5


@dataclass(frozen=True)
class StackRegion:
    bottom: int        # endereço mais baixo (limite da pilha)
    top: int           # topo inicial (_estack); a pilha cresce para baixo
    origin: str        # de onde vieram os limites

    @property
    def size(self) -> int:
        return self.top - self.bottom


def _sym(image: FirmwareImage, *names: str) -> tuple[str, int] | None:
    for n in names:
        s = image.symbol(n)
        if s is not None:
            return n, s.address
    return None


def stack_region(image: FirmwareImage, size_override: int = 0) -> StackRegion:
    """Limites da pilha pelos símbolos do linker (CubeMX, CMSIS ou GNU genérico)."""
    top = _sym(image, "_estack", "__StackTop", "__stack", "_stack_top", "__initial_sp")
    if top is None:
        raise ValueError("topo da pilha não encontrado no .elf (_estack/__StackTop)")
    if size_override:
        return StackRegion(top[1] - size_override, top[1],
                           f"{top[0]} - tamanho informado ({size_override} bytes)")
    bottom = _sym(image, "_sstack", "__StackLimit", "_stack_bottom")
    if bottom is not None and bottom[1] < top[1]:
        return StackRegion(bottom[1], top[1], f"{bottom[0]} .. {top[0]}")
    size = _sym(image, "_Min_Stack_Size", "__stack_size__", "STACK_SIZE")
    if size is not None and 0 < size[1] < top[1]:
        return StackRegion(top[1] - size[1], top[1], f"{top[0]} - {size[0]}")
    raise ValueError("fundo da pilha não encontrado no .elf (_sstack, __StackLimit ou "
                     "_Min_Stack_Size): informe o tamanho no parâmetro do bloco")


def paint(mem: Any, region: StackRegion, keep_top: int = 0) -> int:
    """Preenche [bottom, top - keep_top) com o padrão. Devolve bytes pintados."""
    end = (region.top - keep_top) & ~3
    words = (end - region.bottom) // 4
    if words <= 0:
        return 0
    if hasattr(mem, "write_block32"):
        step = 256
        for i in range(0, words, step):
            n = min(step, words - i)
            mem.write_block32(region.bottom + 4 * i, [PATTERN] * n)
    else:
        for i in range(words):
            mem.write_mem32(region.bottom + 4 * i, PATTERN)
    return words * 4


def measure(mem: Any, region: StackRegion) -> int:
    """Bytes usados: do topo até a primeira palavra alterada a partir do fundo."""
    words = read_words(mem, region.bottom, region.size // 4)
    for i, w in enumerate(words):
        if w != PATTERN:
            return region.top - (region.bottom + 4 * i)
    return 0
