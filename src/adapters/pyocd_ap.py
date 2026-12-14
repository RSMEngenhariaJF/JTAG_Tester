"""Acesso direto às Access Ports (ADIv5) por qualquer sonda do pyOCD (ST-Link, J-Link).

O ST-Link do pyOCD aceita o número da AP nos bits [31:24] do endereço de
read_ap/write_ap. O J-Link (pylink coresight_read/write) não: usa a AP que
estiver selecionada no DP SELECT. Aqui o SELECT é escrito antes de cada acesso
quando a sonda não é ST-Link, e o acesso à memória por uma MEM-AP qualquer é
feito pelos registradores CSW/TAR/DRW (IHI0031, C2.6).
"""

from __future__ import annotations

from typing import Any

DP_SELECT = 0x08
CSW, TAR, DRW = 0x00, 0x04, 0x0C
_CSW_SIZE_MASK, _CSW_SIZE32 = 0x07, 0x02
_CSW_ADDRINC_MASK = 0x30


def is_stlink(probe: Any) -> bool:
    """ST-Link do pyOCD: o enlace (_link) abre APs por número (open_ap)."""
    return (type(probe).__name__ == "StlinkProbe"
            or callable(getattr(getattr(probe, "_link", None), "open_ap", None)))


def is_jlink(probe: Any) -> bool:
    return type(probe).__name__ == "JLinkProbe"


def ap_read(probe: Any, ap: int, reg: int) -> int:
    if is_stlink(probe):
        return int(probe.read_ap((ap << 24) | reg))
    probe.write_dp(DP_SELECT, (ap << 24) | (reg & 0xF0))
    return int(probe.read_ap(reg & 0x0C))


def ap_write(probe: Any, ap: int, reg: int, value: int) -> None:
    if is_stlink(probe):
        probe.write_ap((ap << 24) | reg, value)
        return
    probe.write_dp(DP_SELECT, (ap << 24) | (reg & 0xF0))
    probe.write_ap(reg & 0x0C, value)


class RawApMem:
    """read_mem32/write_mem32 por uma MEM-AP qualquer (ex.: AP2/APB-D do STM32H7)."""

    def __init__(self, probe: Any, ap: int) -> None:
        self.probe, self.ap_num = probe, ap
        csw = ap_read(probe, ap, CSW)
        ap_write(probe, ap, CSW, (csw & ~(_CSW_SIZE_MASK | _CSW_ADDRINC_MASK)) | _CSW_SIZE32)

    def read_mem32(self, addr: int) -> int:
        ap_write(self.probe, self.ap_num, TAR, addr)
        return ap_read(self.probe, self.ap_num, DRW) & 0xFFFFFFFF

    def write_mem32(self, addr: int, value: int) -> None:
        ap_write(self.probe, self.ap_num, TAR, addr)
        ap_write(self.probe, self.ap_num, DRW, value & 0xFFFFFFFF)


class StlinkApMem:
    """Memória de uma AP qualquer pelo ST-Link (o firmware do ST-Link seleciona a AP)."""

    def __init__(self, link: Any, ap: int) -> None:
        self.link, self.ap_num = link, ap
        link.open_ap(ap)

    def read_mem32(self, addr: int) -> int:
        return int.from_bytes(bytes(self.link.read_mem32(addr, 4, self.ap_num, 0)), "little")

    def write_mem32(self, addr: int, value: int) -> None:
        self.link.write_mem32(addr, list((value & 0xFFFFFFFF).to_bytes(4, "little")),
                              self.ap_num, 0)


def ap_mem(probe: Any, ap: int) -> Any:
    """Acesso de 32 bits à memória vista por outra AP (ex.: AP2 = APB-D do STM32H7)."""
    return StlinkApMem(probe._link, ap) if is_stlink(probe) else RawApMem(probe, ap)
