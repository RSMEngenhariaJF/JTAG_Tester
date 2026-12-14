"""Perfis de alvo: o que cada família de microcontrolador oferece à plataforma.

Até aqui a plataforma só tratava STM32 (Cortex-M) pelo pyOCD. O perfil é o
ponto de extensão para outras famílias — hoje, ESP32 pelo OpenOCD da Espressif
(``adapters.openocd``). Um bloco que depende de um recurso do Cortex-M
pergunta ao perfil antes de tocar em registradores fixos (DWT, ITM, SCB)::

    from core.target.profile import profile_of, require

    motivo = require(profile_of(pal.mem), "dwt", "itm-swo")
    if motivo:
        return self._skip(motivo)

Capacidades (``TargetProfile.capabilities``) — recursos do chip/da depuração,
não do que a plataforma já implementa para ele:

    mem-rw          leitura/escrita de memória pela porta de debug
    mem-rw-running  idem com o núcleo rodando, sem pará-lo (MEM-AP do ARM)
    dwt             DWT do Cortex-M (CYCCNT, comparadores)
    itm-swo         ITM + saída SWO (printf e trace por porta de estímulo)
    pc-sampling     amostragem do PC sem parar o núcleo (DWT_PCSR)
    data-watch      trace de acessos a dados pelos comparadores do DWT
    cortexm-scb     registradores do SCB do Cortex-M (AIRCR, CFSR/HFSR, VTOR, MSP)
    etm             trace de instruções (ETM; exige J-Trace)
    rtt             console SEGGER RTT por leitura de memória
    apptrace        app_trace do ESP-IDF (trace/SystemView pelo JTAG)
    disasm          desmontagem estática disponível no capstone instalado

O capstone 5.0.7 instalado desmonta ARM/Thumb e RISC-V (``CS_ARCH_RISCV``),
mas não Xtensa: ESP32, ESP32-S2 e ESP32-S3 ficam sem "disasm".

Nada dos perfis ESP32 foi validado em bancada (ver docs/esp32_escopo.md).
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

# ── Capacidades ──────────────────────────────────────────────────────────────

CAP_MEM_RW = "mem-rw"
CAP_MEM_RW_RUNNING = "mem-rw-running"
CAP_DWT = "dwt"
CAP_ITM_SWO = "itm-swo"
CAP_PC_SAMPLING = "pc-sampling"
CAP_DATA_WATCH = "data-watch"
CAP_CORTEXM_SCB = "cortexm-scb"
CAP_ETM = "etm"
CAP_RTT = "rtt"
CAP_APPTRACE = "apptrace"
CAP_DISASM = "disasm"

CAPABILITIES: frozenset[str] = frozenset({
    CAP_MEM_RW, CAP_MEM_RW_RUNNING, CAP_DWT, CAP_ITM_SWO, CAP_PC_SAMPLING, CAP_DATA_WATCH,
    CAP_CORTEXM_SCB, CAP_ETM, CAP_RTT, CAP_APPTRACE, CAP_DISASM,
})

# Arquiteturas
ARCH_ARMV6M = "armv6m"
ARCH_ARMV7M = "armv7m"
ARCH_ARMV8M = "armv8m"
ARCH_XTENSA_LX6 = "xtensa-lx6"
ARCH_XTENSA_LX7 = "xtensa-lx7"
ARCH_XTENSA = "xtensa"          # Xtensa sem saber se LX6 ou LX7 (perfil vindo só do .elf)
ARCH_RISCV32 = "riscv32"
ARCH_UNKNOWN = "desconhecida"

# Caminhos de depuração
DEBUG_SWD_PYOCD = "swd-pyocd"
DEBUG_JTAG_OPENOCD = "jtag-openocd"

# e_machine do cabeçalho ELF
EM_ARM = 40
EM_XTENSA = 94
EM_RISCV = 243


@dataclass(frozen=True)
class TargetProfile:
    """Descrição de uma família de alvo e do caminho de depuração usado."""

    family: str                      # "stm32f4", "esp32s3", ...
    arch: str                        # ARCH_*
    cores: int                       # núcleos depuráveis
    debug: str                       # DEBUG_*
    capabilities: frozenset[str]
    label: str = ""                  # nome para mensagens e relatório ("ESP32-S3")
    openocd_args: tuple[str, ...] = ()   # sugestão de -f/-c para o OpenOCD (só ESP)
    notes: str = ""                  # observações para o relatório/documentação

    def has(self, *caps: str) -> bool:
        return all(c in self.capabilities for c in caps)

    @property
    def is_arm(self) -> bool:
        return self.arch.startswith("armv")

    @property
    def is_esp(self) -> bool:
        return self.family.startswith("esp32")

    @property
    def name(self) -> str:
        return self.label or self.family


# ── Perfis registrados ───────────────────────────────────────────────────────

_ARM_FULL = frozenset({CAP_MEM_RW, CAP_MEM_RW_RUNNING, CAP_DWT, CAP_ITM_SWO, CAP_PC_SAMPLING,
                       CAP_DATA_WATCH, CAP_CORTEXM_SCB, CAP_ETM, CAP_RTT, CAP_DISASM})
# ARMv6-M (Cortex-M0/M0+): sem ITM/SWO, sem PCSR, DWT reduzido (sem CYCCNT), sem CFSR.
_ARM_V6M = frozenset({CAP_MEM_RW, CAP_MEM_RW_RUNNING, CAP_RTT, CAP_DISASM})
# Xtensa (ESP32/S2/S3): o OpenOCD acessa a memória executando instruções no núcleo,
# por isso sem "mem-rw-running" (esperado — confirmar em bancada).
_ESP_XTENSA = frozenset({CAP_MEM_RW, CAP_APPTRACE})
# RISC-V (C3/C6/H2): capstone desmonta RV32; acesso com o núcleo rodando depende do
# debug module de cada chip — conservador até a bancada mostrar o contrário.
_ESP_RISCV = frozenset({CAP_MEM_RW, CAP_APPTRACE, CAP_DISASM})

_ESPPROG = ("-f", "interface/ftdi/esp32_devkitj_v1.cfg")   # ESP-PROG / FT2232H

PROFILES: dict[str, TargetProfile] = {p.family: p for p in (
    TargetProfile("stm32f4", ARCH_ARMV7M, 1, DEBUG_SWD_PYOCD, _ARM_FULL, "STM32F4",
                  notes="Cortex-M4F."),
    TargetProfile("stm32h7", ARCH_ARMV7M, 1, DEBUG_SWD_PYOCD, _ARM_FULL, "STM32H7",
                  notes="Cortex-M7. SWO com TPIU próprio (APB-D/AP2). H745/H747/H755/H757 "
                        "têm um Cortex-M4 a mais, não tratado aqui."),
    TargetProfile("stm32-m0", ARCH_ARMV6M, 1, DEBUG_SWD_PYOCD, _ARM_V6M, "STM32 (Cortex-M0/M0+)",
                  notes="F0/L0/G0/C0: sem DWT completo, ITM/SWO e CFSR."),
    TargetProfile("stm32-m33", ARCH_ARMV8M, 1, DEBUG_SWD_PYOCD, _ARM_FULL,
                  "STM32 (Cortex-M33)", notes="L5/U5/H5: ARMv8-M Mainline (TrustZone)."),
    TargetProfile("stm32", ARCH_ARMV7M, 1, DEBUG_SWD_PYOCD, _ARM_FULL, "STM32",
                  notes="Outra família STM32 Cortex-M3/M4/M7."),
    TargetProfile("cortex-m", ARCH_ARMV7M, 1, DEBUG_SWD_PYOCD, _ARM_FULL, "Cortex-M",
                  notes="ARM genérico (ex.: deduzido só pelo .elf)."),
    TargetProfile("esp32", ARCH_XTENSA_LX6, 2, DEBUG_JTAG_OPENOCD, _ESP_XTENSA, "ESP32",
                  (*_ESPPROG, "-f", "target/esp32.cfg"),
                  notes="Dois núcleos Xtensa LX6 (PRO_CPU/APP_CPU); JTAG externo (ESP-PROG)."),
    TargetProfile("esp32s2", ARCH_XTENSA_LX7, 1, DEBUG_JTAG_OPENOCD, _ESP_XTENSA, "ESP32-S2",
                  (*_ESPPROG, "-f", "target/esp32s2.cfg"),
                  notes="Um núcleo Xtensa LX7; sem USB-JTAG embutido (usar ESP-PROG)."),
    TargetProfile("esp32s3", ARCH_XTENSA_LX7, 2, DEBUG_JTAG_OPENOCD, _ESP_XTENSA, "ESP32-S3",
                  ("-f", "board/esp32s3-builtin.cfg"),
                  notes="Dois núcleos Xtensa LX7; USB-JTAG embutido (ou ESP-PROG)."),
    TargetProfile("esp32c3", ARCH_RISCV32, 1, DEBUG_JTAG_OPENOCD, _ESP_RISCV, "ESP32-C3",
                  ("-f", "board/esp32c3-builtin.cfg"),
                  notes="Um núcleo RISC-V (RV32IMC); USB-JTAG embutido."),
    TargetProfile("esp32c6", ARCH_RISCV32, 1, DEBUG_JTAG_OPENOCD, _ESP_RISCV, "ESP32-C6",
                  ("-f", "board/esp32c6-builtin.cfg"),
                  notes="Núcleo RISC-V HP (RV32IMAC) depurável; o núcleo LP não é tratado. "
                        "USB-JTAG embutido."),
    TargetProfile("esp32h2", ARCH_RISCV32, 1, DEBUG_JTAG_OPENOCD, _ESP_RISCV, "ESP32-H2",
                  ("-f", "board/esp32h2-builtin.cfg"),
                  notes="Um núcleo RISC-V (RV32IMAC); USB-JTAG embutido."),
    TargetProfile("esp32-xtensa", ARCH_XTENSA, 2, DEBUG_JTAG_OPENOCD, _ESP_XTENSA,
                  "ESP32 (Xtensa)", notes="Xtensa deduzido só pelo .elf (ESP32, S2 ou S3)."),
    TargetProfile("esp32-riscv", ARCH_RISCV32, 1, DEBUG_JTAG_OPENOCD, _ESP_RISCV,
                  "ESP32 (RISC-V)", notes="RISC-V deduzido só pelo .elf (C3, C6, H2...)."),
)}

GENERIC = TargetProfile("generico", ARCH_UNKNOWN, 1, DEBUG_SWD_PYOCD,
                        frozenset({CAP_MEM_RW}), "alvo desconhecido",
                        notes="Perfil conservador: só leitura/escrita de memória.")

# ESP32 clássico: variantes de encapsulamento/módulo (ESP32-D0WD, ESP32-U4WDH,
# ESP32-PICO-D4, ESP32-WROOM-32...) são o mesmo chip.
_ESP_CLASSIC_VARIANTS = ("d", "u")
_ESP = re.compile(r"^esp32([a-z]\d+)?")


def profile_for(name: str) -> TargetProfile:
    """Perfil pelo nome do alvo (pyOCD, CubeMX ou chip Espressif). Desconhecido → GENERIC.

    Exemplos: "stm32f446retx", "STM32H753ZITx", "stm32h743xx", "esp32", "esp32-s3",
    "ESP32S3", "esp32c3", "esp32-wroom-32".
    """
    n = (name or "").strip().lower()
    if not n:
        return GENERIC
    if n in PROFILES:
        return PROFILES[n]
    if n.startswith("stm32"):
        if n.startswith("stm32f4"):
            return PROFILES["stm32f4"]
        if n.startswith("stm32h7"):
            return PROFILES["stm32h7"]
        if n.startswith(("stm32f0", "stm32l0", "stm32g0", "stm32c0")):
            return PROFILES["stm32-m0"]
        if n.startswith(("stm32l5", "stm32u5", "stm32h5")):
            return PROFILES["stm32-m33"]
        return PROFILES["stm32"]
    compact = n.replace("-", "").replace("_", "").replace(" ", "")
    m = _ESP.match(compact)
    if m:
        variant = m.group(1) or ""
        if not variant or variant.startswith(_ESP_CLASSIC_VARIANTS):
            return PROFILES["esp32"]
        return PROFILES.get("esp32" + variant, GENERIC)
    return GENERIC


# ── Pelo .elf ────────────────────────────────────────────────────────────────

def elf_machine(image: Any) -> int | None:
    """e_machine do cabeçalho ELF.

    Aceita FirmwareImage (usa ``.data``, os bytes do arquivo), ``bytes`` ou
    qualquer objeto com ``.data``. None se não for ELF.
    """
    data = image if isinstance(image, (bytes, bytearray, memoryview)) else getattr(
        image, "data", b"")
    raw = bytes(data[:20])
    if len(raw) < 20 or raw[:4] != b"\x7fELF":
        return None
    big = raw[5] == 2                                   # EI_DATA: 1 = LSB, 2 = MSB
    return int.from_bytes(raw[18:20], "big" if big else "little")


_BY_MACHINE = {EM_ARM: "cortex-m", EM_XTENSA: "esp32-xtensa", EM_RISCV: "esp32-riscv"}
_ARCHS_OF_MACHINE = {
    EM_ARM: (ARCH_ARMV6M, ARCH_ARMV7M, ARCH_ARMV8M),
    EM_XTENSA: (ARCH_XTENSA, ARCH_XTENSA_LX6, ARCH_XTENSA_LX7),
    EM_RISCV: (ARCH_RISCV32,),
}
_MACHINE_NAME = {EM_ARM: "ARM", EM_XTENSA: "Xtensa", EM_RISCV: "RISC-V"}


def profile_from_elf(image: Any, hint: str = "") -> TargetProfile:
    """Perfil pela arquitetura do .elf (e_machine).

    Com ``hint`` (nome do alvo do projeto) compatível com o .elf, devolve o perfil
    do hint — mais preciso (o .elf não diz se é ESP32 ou ESP32-S3). Sem hint, ou
    incompatível, devolve o perfil genérico da arquitetura (ou GENERIC).
    Obs.: hoje os perfis RISC-V genéricos assumem ESP32; um RISC-V de outro
    fabricante cairia aqui também.
    """
    machine = elf_machine(image)
    if machine is None:
        return GENERIC
    if hint:
        p = profile_for(hint)
        if p.arch in _ARCHS_OF_MACHINE.get(machine, ()):
            return p
    fam = _BY_MACHINE.get(machine)
    return PROFILES[fam] if fam else GENERIC


def elf_mismatch(profile: TargetProfile, image: Any) -> str | None:
    """Motivo em português se o .elf não é da arquitetura do perfil; None se combina.

    Ex.: .elf de STM32 (ARM) num projeto ESP32. Perfil GENERIC ou .elf ilegível
    não acusam nada.
    """
    machine = elf_machine(image)
    if machine is None or profile.arch == ARCH_UNKNOWN:
        return None
    if profile.arch in _ARCHS_OF_MACHINE.get(machine, ()):
        return None
    arq = _MACHINE_NAME.get(machine, f"e_machine={machine}")
    return (f"o .elf é de arquitetura {arq}, mas o alvo é {profile.name} ({profile.arch}) — "
            "confira o campo Firmware do projeto")


# ── Perfil do adaptador em uso ───────────────────────────────────────────────

def profile_of(mem: Any) -> TargetProfile:
    """Perfil do alvo ligado ao adaptador de memória de um bloco (``pal.mem``).

    1. atributo ``target_profile`` (ex.: OpenOcdMemory);
    2. nome do alvo do pyOCD (StLinkADIv5);
    3. senão, Cortex-M — todos os adaptadores anteriores (ST-Link, J-Link,
       FT2232H, simuladores) são ARM; manter assim não muda o comportamento atual.
    """
    prof = getattr(mem, "target_profile", None)
    if isinstance(prof, TargetProfile):
        return prof
    name = getattr(mem, "_target_str", "")
    if isinstance(name, str) and name:
        p = profile_for(name)
        return p if p is not GENERIC else PROFILES["cortex-m"]
    return PROFILES["cortex-m"]


# ── Capacidade ausente → motivo para SKIP ────────────────────────────────────

_ESP_TRACE = ("trace pelo app_trace do ESP-IDF (SystemView pelo JTAG) ainda não "
              "implementado na plataforma")

_REASON_ESP: dict[str, str] = {
    CAP_DWT: "não tem DWT/ITM/SWO (são do Cortex-M); " + _ESP_TRACE,
    CAP_ITM_SWO: "não tem ITM/SWO (são do Cortex-M); " + _ESP_TRACE,
    CAP_PC_SAMPLING: ("não tem amostragem de PC sem parar o núcleo (DWT_PCSR é do Cortex-M); "
                      "perfil pelo app_trace/SystemView ainda não implementado"),
    CAP_DATA_WATCH: ("não tem trace de acesso a dados do DWT; os watchpoints do ESP32 param o "
                     "núcleo (2 por núcleo) — vigilância por eles ainda não implementada"),
    CAP_CORTEXM_SCB: ("não tem SCB do Cortex-M (AIRCR, CFSR/HFSR, VTOR, MSP); a causa de "
                      "exceção fica em EXCCAUSE/EPC (Xtensa) ou mcause/mepc (RISC-V) — leitura "
                      "ainda não implementada"),
    CAP_ETM: "não tem ETM; trace de instruções no ESP32 só pelo TRAX/app_trace (não implementado)",
    CAP_RTT: ("ESP-IDF usa app_trace em vez de SEGGER RTT; RTT só funciona se o firmware incluir "
              "a biblioteca RTT (não validado)"),
    CAP_MEM_RW_RUNNING: ("o OpenOCD para o núcleo para acessar a memória (a leitura altera o "
                         "tempo do firmware)"),
}

_REASON_XTENSA_DISASM = ("o capstone instalado (5.x) não desmonta Xtensa; precisa capstone ≥ 6 "
                         "ou outro desmontador (verificar licença antes de adotar)")

_REASON_GENERIC: dict[str, str] = {
    CAP_MEM_RW: "não tem acesso à memória pela porta de debug",
    CAP_MEM_RW_RUNNING: "não lê a memória com o núcleo rodando sem pará-lo",
    CAP_DWT: "não tem DWT",
    CAP_ITM_SWO: "não tem ITM/SWO",
    CAP_PC_SAMPLING: "não tem amostragem de PC (DWT_PCSR)",
    CAP_DATA_WATCH: "não tem trace de acesso a dados (comparadores do DWT)",
    CAP_CORTEXM_SCB: "não tem os registradores SCB do Cortex-M (AIRCR, CFSR, VTOR, MSP)",
    CAP_ETM: "não tem trace de instruções (ETM)",
    CAP_RTT: "não tem console RTT validado",
    CAP_APPTRACE: "não tem app_trace do ESP-IDF",
    CAP_DISASM: "não tem desmontador disponível para a arquitetura",
}


def _reason(profile: TargetProfile, cap: str) -> str:
    if cap == CAP_DISASM and profile.arch.startswith("xtensa"):
        return _REASON_XTENSA_DISASM
    if profile.is_esp and cap in _REASON_ESP:
        return _REASON_ESP[cap]
    return _REASON_GENERIC.get(cap, f"não tem o recurso '{cap}'")


def missing(profile: TargetProfile, caps: Iterable[str]) -> list[str]:
    """Capacidades pedidas que o perfil não tem (na ordem pedida, sem repetir)."""
    return [c for c in dict.fromkeys(caps) if c not in profile.capabilities]


def require(profile: TargetProfile, *caps: str) -> str | None:
    """None se o perfil tem todas as capacidades; senão o motivo (português) para SKIP.

    Ex.: ``require(PROFILES["esp32"], "dwt")`` →
    "ESP32: não tem DWT/ITM/SWO (são do Cortex-M); trace pelo app_trace do ESP-IDF
    (SystemView pelo JTAG) ainda não implementado na plataforma".
    """
    falta = missing(profile, caps)
    if not falta:
        return None
    motivos = list(dict.fromkeys(_reason(profile, c) for c in falta))
    return f"{profile.name}: " + "; ".join(motivos)


__all__ = [
    "CAPABILITIES", "GENERIC", "PROFILES", "TargetProfile", "elf_machine", "elf_mismatch",
    "missing", "profile_for", "profile_from_elf", "profile_of", "require",
]

