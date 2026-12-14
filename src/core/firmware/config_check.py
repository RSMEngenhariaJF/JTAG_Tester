"""Auditoria de configuração: o que o firmware usa x como o chip está configurado agora.

Cruza o .elf (endereços de periférico acessados ou atribuídos — inclusive
``h->Instance = USART2`` da HAL) com os registradores lidos pela sonda via SVD:

- periférico usado no código com o clock (bit ``<NOME>EN`` do RCC) desligado
  no momento da leitura, e periférico com clock ligado que o código não usa;
- wait states da flash x clock da CPU (tabela do STM32F4 embutida; nas outras
  famílias só mostra o valor lido);
- nível do BOR nos option bytes (desligado = sem proteção de subtensão);
- watchdog por hardware ou por software (option bytes).

As tabelas e significados de campo foram transcritos dos manuais de referência
(RM0390 para F446, RM0433 para H743/753) e devem ser conferidos pelo revisor.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from core.firmware.audit_static import Item, audit
from core.firmware.elf import FirmwareImage

# RM0390 (STM32F446), Tabela 5, VDD 2,7-3,6 V: HCLK máximo (MHz) para cada wait state.
F4_FLASH_WS_MHZ = (30, 60, 90, 120, 150, 180)
# Significado de BOR_LEV por família (texto, desligado?)
BOR_F4 = {0: ("nível 3 (~2,7 V)", False), 1: ("nível 2 (~2,4 V)", False),
          2: ("nível 1 (~2,1 V)", False), 3: ("desligado (só POR/PDR)", True)}
BOR_H7 = {0: ("desligado (só POR/PDR)", True), 1: ("nível 1 (~2,1 V)", False),
          2: ("nível 2 (~2,4 V)", False), 3: ("nível 3 (~2,7 V)", False)}
_SKIP = {"RCC", "FLASH", "PWR", "DBGMCU", "DBG", "EXTI", "NVIC", "SCB", "SysTick", "MPU",
         "FPU", "STK", "NVIC_STIR", "SCB_ACTRL", "FPU_CPACR", "Ethernet_MAC"}


@dataclass
class PeriphUse:
    name:    str
    base:    int
    funcs:   list[str] = field(default_factory=list)
    enable:  str = ""              # "RCC.AHB1ENR.GPIOAEN"
    enabled: bool | None = None


@dataclass
class ConfigReport:
    items:  list[Item]
    used:   list[PeriphUse]
    unused_on: list[str]
    facts:  list[list[str]]        # [grandeza, valor lido, observação]


def _blocks(device: Any) -> list[tuple[int, int, str]]:
    per = sorted(device.peripherals, key=lambda p: p.base_address)
    out = []
    for i, p in enumerate(per):
        span = max((r.address_offset + 4 for r in p.registers), default=4)
        span = (span + 0x3FF) & ~0x3FF
        nxt = per[i + 1].base_address if i + 1 < len(per) else p.base_address + span
        if nxt > p.base_address:
            span = min(span, nxt - p.base_address)
        out.append((p.base_address, p.base_address + span, p.name))
    return out


def _enable_fields(device: Any) -> dict[str, tuple[str, int, int]]:
    """Campo "XXXEN" -> (registrador, endereço, máscara) nos registradores *ENR do RCC."""
    rcc = device.peripheral("RCC")
    out: dict[str, tuple[str, int, int]] = {}
    for reg in rcc.registers:
        if not reg.name.endswith("ENR") or "LP" in reg.name or reg.name.startswith("C1_"):
            continue
        for f in reg.fields:
            if f.name.endswith("EN"):
                out.setdefault(f.name, (reg.name, rcc.base_address + reg.address_offset, f.mask))
    return out


def _enable_for(name: str, fields: dict[str, tuple[str, int, int]]
                ) -> tuple[str, tuple[str, int, int]] | None:
    alpha = re.sub(r"\d+$", "", name)
    cands = [f"{name}EN", f"{alpha}EN"]
    if alpha == "ADC":
        cands += ["ADC12EN", "ADC1EN"]
    for c in cands:
        if c in fields:
            return c, fields[c]
    return None


def check(image: FirmwareImage, pal: Any, hclk_hz: int = 0,
          ignore: set[str] | None = None) -> ConfigReport:
    device, mem = pal.device, pal.mem
    ignore = ignore or set()
    rep = audit(image)
    blocks = _blocks(device)
    by_name: dict[str, PeriphUse] = {}
    for func, _pc, addr in rep.periph_refs:
        for lo, hi, name in blocks:
            if lo <= addr < hi:
                if name in _SKIP or name in ignore:
                    break
                u = by_name.setdefault(name, PeriphUse(name, lo))
                if func not in u.funcs:
                    u.funcs.append(func)
                break
    fields = _enable_fields(device)
    items: list[Item] = []
    regs_cache: dict[int, int] = {}

    def rd(addr: int) -> int:
        if addr not in regs_cache:
            regs_cache[addr] = mem.read_mem32(addr)
        return regs_cache[addr]

    for u in sorted(by_name.values(), key=lambda u: u.base):
        hit = _enable_for(u.name, fields)
        if hit is None:
            continue
        fname, (reg, addr, mask) = hit
        u.enable = f"RCC.{reg}.{fname}"
        u.enabled = bool(rd(addr) & mask)
        if not u.enabled:
            items.append(Item("config", "média", f"{u.name} usado com clock desligado",
                              f"o código acessa {u.name} (em {', '.join(u.funcs[:4])}) mas "
                              f"{u.enable} = 0 agora: ou esse trecho ainda não rodou, ou falta "
                              "habilitar o clock (o acesso não tem efeito ou trava o "
                              "barramento).", [f"0x{u.base:08X}"]))
    used_en = {u.enable.split(".")[-1] for u in by_name.values() if u.enable}
    unused_on = []
    for fname, (reg, addr, mask) in sorted(fields.items()):
        if fname in used_en or not rd(addr) & mask:
            continue
        unused_on.append(f"{fname} ({reg})")

    facts: list[list[str]] = []
    dev = device.name.upper()
    try:
        lat = pal.read_field("FLASH", "ACR", "LATENCY")
        facts.append(["Wait states da flash (FLASH_ACR.LATENCY)", str(lat), ""])
        if dev.startswith("STM32F4") and hclk_hz:
            mhz = hclk_hz / 1e6
            need = next((ws for ws, top in enumerate(F4_FLASH_WS_MHZ) if mhz <= top), None)
            if need is None:
                items.append(Item("config", "alta", "Clock acima do máximo da tabela",
                                  f"{mhz:.0f} MHz > 180 MHz (RM0390 Tab. 5)", []))
            elif lat < need:
                items.append(Item("config", "alta", "Wait states da flash insuficientes",
                                  f"{lat} WS para {mhz:.0f} MHz; o RM0390 (Tab. 5, 2,7-3,6 V) "
                                  f"pede {need} WS: leitura errada da flash, falhas aleatórias.",
                                  []))
            elif lat > need + 1:
                items.append(Item("config", "baixa", "Wait states da flash acima do necessário",
                                  f"{lat} WS para {mhz:.0f} MHz (bastam {need}): desempenho "
                                  "menor.", []))
            facts[-1][2] = f"{mhz:.0f} MHz pede {need} WS (RM0390 Tab. 5)" \
                if need is not None else ""
        elif dev.startswith("STM32H7"):
            facts.append(["FLASH_ACR.WRHIGHFREQ",
                          str(pal.read_field("FLASH", "ACR", "WRHIGHFREQ")), ""])
            facts.append(["PWR_D3CR.VOS", str(pal.read_field("PWR", "D3CR", "VOS")), ""])
            facts[-3][2] = "tabela do H7 não embutida: conferir RM0433 (depende de VOS e do clock)"
    except (KeyError, AttributeError):
        pass

    for reg, table_, wd in (("OPTCR", BOR_F4, "WDG_SW"), ("OPTSR_CUR", BOR_H7, "IWDG1_SW")):
        try:
            bor = pal.read_field("FLASH", reg, "BOR_LEV")
        except (KeyError, AttributeError):
            continue
        txt, off = table_[bor]
        facts.append([f"BOR (FLASH_{reg}.BOR_LEV)", str(bor), txt + " — conferir no RM"])
        if off:
            items.append(Item("config", "média", "BOR desligado",
                              "sem reset por subtensão: numa queda lenta de alimentação o núcleo "
                              "pode executar errado ou corromper a flash. Ligue o BOR nos option "
                              "bytes ou confirme com o bloco de brown-out.", []))
        try:
            sw = pal.read_field("FLASH", reg, wd)
            facts.append([f"Watchdog (FLASH_{reg}.{wd})", str(sw),
                          "por software (liga no código)" if sw else
                          "por hardware (sempre ligado após o reset)"])
        except (KeyError, AttributeError):
            pass
        break
    rank = {"alta": 0, "média": 1, "baixa": 2, "info": 3}
    items.sort(key=lambda i: rank[i.severity])
    return ConfigReport(items, sorted(by_name.values(), key=lambda u: u.base), unused_on, facts)
