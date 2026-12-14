"""Perfis de alvo (STM32 e ESP32): reconhecimento de nomes, .elf e motivos de SKIP."""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from core.target.profile import (
    GENERIC,
    PROFILES,
    elf_machine,
    elf_mismatch,
    profile_for,
    profile_from_elf,
    profile_of,
    require,
)

ELF = Path(__file__).resolve().parents[2] / "firmware_demo" / "demo.elf"


def _elf_header(machine: int, big: bool = False) -> bytes:
    order = ">" if big else "<"
    ident = b"\x7fELF" + bytes([1, 2 if big else 1, 1]) + bytes(9)
    return ident + struct.pack(order + "HH", 2, machine) + bytes(32)


@pytest.mark.parametrize(("nome", "familia"), [
    ("stm32f446retx", "stm32f4"),
    ("STM32F446RE", "stm32f4"),
    ("stm32h743xx", "stm32h7"),
    ("STM32H753ZITx", "stm32h7"),
    ("stm32g071rb", "stm32-m0"),
    ("stm32u575zi", "stm32-m33"),
    ("stm32l476rg", "stm32"),
    ("esp32", "esp32"),
    ("ESP32-WROOM-32", "esp32"),
    ("esp32-d0wd-v3", "esp32"),
    ("esp32-pico-d4", "esp32"),
    ("esp32-s3", "esp32s3"),
    ("ESP32S3", "esp32s3"),
    ("esp32s2", "esp32s2"),
    ("esp32c3", "esp32c3"),
    ("esp32-c6", "esp32c6"),
    ("esp32h2", "esp32h2"),
    ("esp32p4", "generico"),          # chip ainda sem perfil: conservador
    ("nrf52840", "generico"),
    ("", "generico"),
])
def test_profile_for(nome, familia):
    assert profile_for(nome).family == familia


def test_perfis_coerentes():
    for p in PROFILES.values():
        assert p.cores >= 1
        if p.arch.startswith("xtensa"):
            assert "disasm" not in p.capabilities       # capstone 5 não tem Xtensa
        if p.is_esp:
            assert p.debug == "jtag-openocd"
            assert not p.has("dwt") and not p.has("itm-swo") and not p.has("cortexm-scb")
    assert PROFILES["esp32"].cores == 2 and PROFILES["esp32s3"].cores == 2
    assert PROFILES["esp32c3"].has("disasm")             # RISC-V: capstone 5 desmonta
    assert PROFILES["stm32f4"].has("dwt", "itm-swo", "pc-sampling", "data-watch", "disasm")
    assert GENERIC.capabilities == frozenset({"mem-rw"})


def test_profile_from_elf():
    from core.firmware.elf import FirmwareImage

    img = FirmwareImage(ELF)
    assert elf_machine(img) == 40
    assert profile_from_elf(img).family == "cortex-m"
    assert profile_from_elf(img, hint="stm32h743xx").family == "stm32h7"
    assert profile_from_elf(img, hint="esp32s3").family == "cortex-m"   # hint incompatível
    assert profile_from_elf(_elf_header(94)).family == "esp32-xtensa"
    assert profile_from_elf(_elf_header(94), hint="esp32-s3").family == "esp32s3"
    assert profile_from_elf(_elf_header(243), hint="esp32c6").family == "esp32c6"
    assert profile_from_elf(_elf_header(243)).arch == "riscv32"
    assert elf_machine(_elf_header(94, big=True)) == 94
    assert profile_from_elf(b"nada").family == "generico"


def test_elf_de_outra_arquitetura():
    assert elf_mismatch(PROFILES["esp32"], ELF.read_bytes()) is not None
    assert "ARM" in (elf_mismatch(PROFILES["esp32c3"], ELF.read_bytes()) or "")
    assert elf_mismatch(PROFILES["stm32f4"], ELF.read_bytes()) is None
    assert elf_mismatch(GENERIC, ELF.read_bytes()) is None


def test_require_motivos():
    assert require(PROFILES["stm32f4"], "dwt", "itm-swo") is None
    m = require(PROFILES["esp32"], "dwt", "itm-swo")
    assert m is not None and m.startswith("ESP32:")
    assert "DWT" in m and "app_trace" in m
    assert "Xtensa" in (require(PROFILES["esp32s3"], "disasm") or "")
    assert require(PROFILES["esp32c3"], "disasm") is None
    assert "EXCCAUSE" in (require(PROFILES["esp32"], "cortexm-scb") or "")
    assert "mcause" in (require(PROFILES["esp32c6"], "cortexm-scb") or "")
    assert "ITM/SWO" in (require(PROFILES["stm32-m0"], "itm-swo") or "")
    assert require(GENERIC, "mem-rw") is None


def test_profile_of_mantem_cortex_m_nos_adaptadores_atuais():
    class Qualquer:
        pass

    class ComAlvo:
        _target_str = "stm32h743xx"

    assert profile_of(Qualquer()).family == "cortex-m"     # sim, FT2232H, testes
    assert profile_of(ComAlvo()).family == "stm32h7"       # StLinkADIv5
    ComAlvo._target_str = "alvo-estranho"
    assert profile_of(ComAlvo()).family == "cortex-m"

    class Esp:
        target_profile = PROFILES["esp32c3"]

    assert profile_of(Esp()).family == "esp32c3"
