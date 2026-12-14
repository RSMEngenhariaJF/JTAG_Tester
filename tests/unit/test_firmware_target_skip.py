"""Blocos que dependem do Cortex-M pulam (SKIP) com motivo claro num alvo ESP32."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from core.firmware.blockkit import arm_only, target_skip
from core.firmware.elf import FirmwareImage
from core.target.profile import PROFILES
from sim.firmware_target import FirmwareTarget
from tests_builtin.base import TestStatus
from tests_builtin.loader import PluginLoader

ROOT = Path(__file__).resolve().parents[2]
ELF = str(ROOT / "firmware_demo" / "demo.elf")
LIB = ROOT / "TESTES_PLATAFORMA" / "FIRMWARE"

BLOCOS = [
    ("console_swo", "FirmwareConsoleSwo"),
    ("linha_do_tempo", "FirmwareLinhaDoTempo"),
    ("acessos_variavel", "FirmwareAcessosVariavel"),
    ("perfil", "FirmwarePerfil"),
    ("estado", "FirmwareEstado"),
    ("inicializacao", "FirmwareTempoInicializacao"),
    ("pilha", "FirmwareUsoPilha"),
    ("historico_trace", "FirmwareHistoricoTrace"),
    ("vigias_memoria", "FirmwareVigiasMemoria"),
]


class _Esp32(FirmwareTarget):
    target_profile = PROFILES["esp32"]


@pytest.fixture(scope="module")
def image() -> FirmwareImage:
    return FirmwareImage(ELF)


def test_helpers(image):
    assert target_skip(FirmwareTarget(image), "dwt", "itm-swo") is None
    assert "ESP32" in (target_skip(_Esp32(image), "dwt") or "")
    assert arm_only(image, "x") is None


@pytest.mark.parametrize(("arquivo", "classe"), BLOCOS)
def test_bloco_pula_no_esp32(image, arquivo, classe):
    cls = next(c for c in PluginLoader.load_classes(LIB / f"{arquivo}.py")
               if c.__name__ == classe)
    params = {"elf": ELF} if "elf" in cls.params else {}
    if "variavel" in cls.params:
        params["variavel"] = "g_contador"
    r = cls().configure(params).run(SimpleNamespace(mem=_Esp32(image)))
    assert r.status is TestStatus.SKIP, (arquivo, r.status, r.message)
    assert "ESP32" in r.message
