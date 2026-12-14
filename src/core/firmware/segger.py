"""Recursos exclusivos das sondas SEGGER (J-Link / J-Trace) usados pelos blocos.

A sessão pylink vem do adaptador do pyOCD já conectado (``mem.jlink``): uma
sonda só tem um dono, e assim os blocos não abrem uma segunda conexão.
Requer o J-Link Software instalado (DLL JLinkARM, proprietária da SEGGER).
"""

from __future__ import annotations

from collections.abc import Iterable
from contextlib import suppress
from typing import Any

from core.firmware.elf import FirmwareImage


def jlink_of(mem: Any) -> Any:
    """pylink.JLink da sessão, ou None se a sonda não for J-Link/J-Trace."""
    return getattr(mem, "jlink", None)


def probe_info(jlink: Any) -> dict[str, str]:
    """Produto, número de série, firmware, recursos e licenças embutidas."""
    d: dict[str, str] = {}
    for key, attr in (("produto", "product_name"), ("serie", "serial_number"),
                      ("firmware", "firmware_version"), ("hardware", "hardware_version")):
        with suppress(Exception):                        # recurso ausente na DLL
            d[key] = str(getattr(jlink, attr))
    with suppress(Exception):
        d["recursos"] = ", ".join(jlink.features) or "nenhum"
    with suppress(Exception):
        d["licencas"] = (jlink.licenses or "").strip() or "nenhuma"
    return d


def target_voltage_mv(jlink: Any) -> int | None:
    """Tensão em VTref vista pela sonda (mV)."""
    try:
        return int(jlink.hardware_status.voltage)
    except Exception:
        return None


def collapse_calls(image: FirmwareImage | None, addrs: Iterable[int]) -> list[tuple[str, int]]:
    """Endereços (do mais antigo ao mais novo) -> [(função, nº de instruções seguidas)]."""
    out: list[tuple[str, int]] = []
    for a in addrs:
        f = image.function_at(a) if image else None
        name = f[0] if f else f"0x{a:08X}"
        if out and out[-1][0] == name:
            out[-1] = (name, out[-1][1] + 1)
        else:
            out.append((name, 1))
    return out
