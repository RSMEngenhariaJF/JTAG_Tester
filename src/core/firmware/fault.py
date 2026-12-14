"""Estado do núcleo Cortex-M (ARMv7-M): falhas, registradores e causa do reset.

Os registradores de falha do SCB podem ser lidos com o núcleo rodando. Para
saber onde a falha aconteceu é preciso parar o núcleo e ler a pilha de exceção
(R0-R3, R12, LR, PC, xPSR empilhados na entrada do handler).

Referência: ARMv7-M Architecture Reference Manual (B3.2.15-B3.2.18, B1.5.6).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from core.firmware.elf import FirmwareImage
from core.firmware.memory import read_words

ICSR, SHCSR = 0xE000ED04, 0xE000ED24
CFSR, HFSR, DFSR, MMFAR, BFAR = 0xE000ED28, 0xE000ED2C, 0xE000ED30, 0xE000ED34, 0xE000ED38

# (bit no CFSR, nome, descrição)
_CFSR_BITS = (
    (0, "IACCVIOL", "MemManage: busca de instrução em região proibida (MPU/XN)"),
    (1, "DACCVIOL", "MemManage: acesso a dado em região proibida"),
    (3, "MUNSTKERR", "MemManage: erro ao desempilhar na saída da exceção"),
    (4, "MSTKERR", "MemManage: erro ao empilhar na entrada da exceção"),
    (5, "MLSPERR", "MemManage: erro no salvamento preguiçoso da FPU"),
    (7, "MMARVALID", "MMFAR contém o endereço da falha"),
    (8, "IBUSERR", "BusFault: erro de barramento na busca de instrução"),
    (9, "PRECISERR", "BusFault: erro preciso de dado (BFAR válido se BFARVALID)"),
    (10, "IMPRECISERR", "BusFault: erro impreciso de dado (escrita com buffer)"),
    (11, "UNSTKERR", "BusFault: erro ao desempilhar"),
    (12, "STKERR", "BusFault: erro ao empilhar (estouro de pilha?)"),
    (13, "LSPERR", "BusFault: erro no salvamento preguiçoso da FPU"),
    (15, "BFARVALID", "BFAR contém o endereço da falha"),
    (16, "UNDEFINSTR", "UsageFault: instrução indefinida"),
    (17, "INVSTATE", "UsageFault: estado inválido (bit Thumb zerado / salto para ARM)"),
    (18, "INVPC", "UsageFault: EXC_RETURN inválido"),
    (19, "NOCP", "UsageFault: coprocessador ausente/desligado (FPU não habilitada?)"),
    (24, "UNALIGNED", "UsageFault: acesso desalinhado com UNALIGN_TRP"),
    (25, "DIVBYZERO", "UsageFault: divisão por zero com DIV_0_TRP"),
)
_HFSR_BITS = (
    (1, "VECTTBL", "HardFault: erro ao ler a tabela de vetores"),
    (30, "FORCED", "HardFault: falha configurável escalada (ver CFSR)"),
    (31, "DEBUGEVT", "HardFault: evento de debug com debug desligado"),
)
EXCEPTIONS = {0: "Thread (sem exceção)", 1: "Reset", 2: "NMI", 3: "HardFault",
              4: "MemManage", 5: "BusFault", 6: "UsageFault", 11: "SVCall",
              12: "DebugMonitor", 14: "PendSV", 15: "SysTick"}
FAULT_EXCEPTIONS = (3, 4, 5, 6)
REG_NAMES = [f"R{i}" for i in range(13)] + ["SP", "LR", "PC", "xPSR", "MSP", "PSP"]


def exception_name(n: int) -> str:
    return EXCEPTIONS.get(n, f"IRQ{n - 16}" if n >= 16 else f"exceção {n}")


@dataclass
class FaultStatus:
    cfsr: int
    hfsr: int
    mmfar: int
    bfar: int
    flags: list[tuple[str, str]] = field(default_factory=list)

    @property
    def any(self) -> bool:
        return bool(self.cfsr or (self.hfsr & ~(1 << 31)))

    def summary(self) -> str:
        return ", ".join(n for n, _ in self.flags) or "nenhuma falha registrada"


def read_fault_status(mem: Any) -> FaultStatus:
    """CFSR, HFSR, MMFAR e BFAR decodificados (funciona com o núcleo rodando)."""
    cfsr, hfsr = mem.read_mem32(CFSR), mem.read_mem32(HFSR)
    st = FaultStatus(cfsr, hfsr, mem.read_mem32(MMFAR), mem.read_mem32(BFAR))
    st.flags = [(n, d) for b, n, d in _HFSR_BITS if hfsr >> b & 1]
    st.flags += [(n, d) for b, n, d in _CFSR_BITS if cfsr >> b & 1]
    return st


@dataclass
class CoreState:
    halted_before: bool
    regs: dict[str, int]
    exception: int
    frame: dict[str, int] | None = None            # pilha da exceção, se em falha
    frame_note: str = ""

    @property
    def pc(self) -> int:
        return self.regs.get("PC", 0)

    @property
    def in_fault(self) -> bool:
        return self.exception in FAULT_EXCEPTIONS


def read_core_state(mem: Any, keep_halted: bool = False) -> CoreState:
    """Para o núcleo, lê os registradores e a pilha de exceção, e retoma.

    Se o núcleo já estava parado, continua parado. `keep_halted` deixa parado
    mesmo se estava rodando.
    """
    was_halted = bool(mem.is_halted())
    if not was_halted:
        mem.halt()
    try:
        regs = {n: int(mem.read_core_register(i)) & 0xFFFFFFFF for i, n in enumerate(REG_NAMES)}
        exc = regs["xPSR"] & 0x1FF
        st = CoreState(was_halted, regs, exc)
        if exc in FAULT_EXCEPTIONS:
            lr = regs["LR"]
            if lr >> 24 == 0xFF:                    # EXC_RETURN ainda em LR
                sp = regs["PSP"] if lr & 0x4 else regs["MSP"]
                st.frame_note = f"EXC_RETURN 0x{lr:08X} -> pilha {'PSP' if lr & 4 else 'MSP'}"
            else:                                   # o handler já usou LR: melhor estimativa
                sp = regs["SP"]
                st.frame_note = "LR já alterado pelo handler: quadro lido no SP atual (estimado)"
            words = read_words(mem, sp & ~3, 8)
            st.frame = dict(zip(("R0", "R1", "R2", "R3", "R12", "LR", "PC", "xPSR"), words,
                                strict=True))
        return st
    finally:
        if not was_halted and not keep_halted:
            mem.resume()


def reset_causes(pal: Any) -> list[str] | None:
    """Flags de causa do reset do RCC pelo SVD (STM32: RCC_CSR no F4, RCC_RSR no H7).

    None se o dispositivo não tiver o registrador. Os nomes vêm do próprio SVD
    (campos terminados em RSTF).
    """
    try:
        rcc = pal.device.peripheral("RCC")
    except (KeyError, AttributeError):
        return None
    for reg_name in ("RSR", "CSR"):
        try:
            reg = rcc.register(reg_name)
        except KeyError:
            continue
        fields = [f for f in reg.fields if f.name.upper().endswith("RSTF")]
        if not fields:
            continue
        value = pal.mem.read_mem32(rcc.base_address + reg.address_offset)
        return [f"{f.name} ({f.description.strip() or 'flag de reset'})"
                for f in fields if f.extract(value)]
    return None


def describe_frame(image: FirmwareImage | None, frame: dict[str, int]) -> list[list[str]]:
    """Linhas [registrador, valor, onde] para o relatório."""
    rows = []
    for k, v in frame.items():
        onde = image.where(v) if image and k in ("PC", "LR") else ""
        rows.append([k, f"0x{v:08X}", onde])
    return rows


UDF_TRAP = 0xDEFF          # udf #255: __builtin_trap / -fsanitize-undefined-trap-on-error (GCC)


def trap_kind(mem: Any, pc: int) -> str | None:
    """Explica uma instrução 'udf' no PC da falha, ou None se não for udf.

    O GCC gera 'udf #255' para __builtin_trap(), que é o que o UBSan em modo
    trap usa em cada verificação (docs/build_diagnostico_ubsan.md).
    """
    try:
        word = read_words(mem, pc & ~3, 1)[0]
    except Exception:
        return None
    half = (word >> 16) & 0xFFFF if pc & 2 else word & 0xFFFF
    if half == UDF_TRAP:
        return ("trap do UBSan / __builtin_trap (udf #255): comportamento indefinido "
                "detectado nesta linha")
    if half >> 8 == 0xDE:
        return f"instrução udf #{half & 0xFF} (trap intencional no código)"
    return None
