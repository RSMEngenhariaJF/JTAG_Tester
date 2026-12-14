"""Blocos de injeção: virada de contador e RAM suja (alvo simulado)."""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.firmware.elf import FirmwareImage
from sim.firmware_target import FirmwareTarget
from tests_builtin.base import TestStatus
from tests_builtin.loader import PluginLoader

ROOT = Path(__file__).resolve().parents[2]
ELF = str(ROOT / "firmware_demo" / "demo.elf")
LIB = ROOT / "TESTES_PLATAFORMA" / "FIRMWARE"


@pytest.fixture(scope="module")
def image() -> FirmwareImage:
    return FirmwareImage(ELF)


class _Agenda(FirmwareTarget):
    """uwTick a 4 kHz; agenda_ok conta 1 evento a cada 100 ticks; agenda_bug também, mas
    dispara em rajada (+60) quando o uwTick vira."""

    def __init__(self, image):
        super().__init__(image)
        self.counter("uwTick", 4000, 1000)
        self.t0 = time.perf_counter()
        self._tick = image.variable("uwTick").address
        self._ok = image.variable("g_eventos_ok").address
        self._bug = image.variable("g_eventos_bug").address
        self._last = 0
        self.burst = 0

    def read_mem32(self, addr):
        tick = super().read_mem32(self._tick)
        if tick < self._last:
            self.burst = 60
        self._last = tick
        n = int((time.perf_counter() - self.t0) * 40)
        if addr & ~3 == self._ok:
            return n
        if addr & ~3 == self._bug:
            return n + self.burst
        return super().read_mem32(addr)


def _virada(tgt, **params):
    cls = next(c for c in PluginLoader.load_classes(LIB / "contador_virada.py")
               if c.__name__ == "FirmwareContadorVirada")
    base = {"elf": ELF, "observar": "g_eventos_ok; g_eventos_bug", "antes_s": 0.2,
            "base_s": 0.3, "depois_s": 0.3, "janela_s": 0.02}
    return cls().configure({**base, **params}).run(SimpleNamespace(mem=tgt))


def test_virada_pega_rajada_do_bug(image):
    tgt = _Agenda(image)
    r = _virada(tgt)
    assert r.status is TestStatus.FAIL, r.message
    assert "g_eventos_bug: rajada" in r.message and "g_eventos_ok" not in r.message
    linhas = {row[0]: row for row in r.details["tabelas"][0]["linhas"]}
    assert linhas["g_eventos_ok"][5] == "ok" and linhas["g_eventos_bug"][5] == "FALHA"
    assert "0xfffffc" in r.details["passos"][1][3]           # 4000/s x 0,2 s antes da virada
    assert tgt.burst == 60


def test_virada_erros(image):
    tgt = FirmwareTarget(image)                              # uwTick parado
    r = _virada(tgt, base_s=0.1)
    assert r.status is TestStatus.FAIL and "não andou" in r.message
    r = _virada(tgt, observar="")
    assert r.status is TestStatus.FAIL and "observadas" in r.message
    r = _virada(tgt, contador="g_temp_c")
    assert r.status is TestStatus.FAIL and "não é contador" in r.message


class _Lixo(FirmwareTarget):
    """g_media_bug = 1 + a palavra 64 B abaixo do topo da pilha (local sem valor inicial)."""

    def __init__(self, image):
        super().__init__(image)
        self._slot = image.symbol("_estack").address - 64
        self._bug = image.variable("g_media_bug").address
        self._ok = image.variable("g_media_ok").address

    def resume(self):
        super().resume()
        self.mem[self._bug] = (1 + self.mem.get(self._slot, 0)) & 0xFFFFFFFF
        self.mem[self._ok] = 1


def _ram(tgt, **params):
    cls = next(c for c in PluginLoader.load_classes(LIB / "ram_suja.py")
               if c.__name__ == "FirmwareRamSuja")
    base = {"elf": ELF, "observar": "g_media_ok; g_media_bug", "tempo_s": 0.01}
    return cls().configure({**base, **params}).run(SimpleNamespace(mem=tgt))


def test_ram_suja(image):
    tgt = _Lixo(image)
    r = _ram(tgt)
    assert r.status is TestStatus.FAIL and "g_media_bug" in r.message
    assert "g_media_ok" not in r.message
    linhas = {row[0]: row for row in r.details["tabelas"][0]["linhas"]}
    assert linhas["g_media_bug"][1:4] == ["1", "0", "1515870811"]      # 1 + 0x5A5A5A5A
    assert linhas["g_media_ok"][-1] == "igual"
    r = _ram(tgt, observar="g_media_ok")
    assert r.status is TestStatus.PASS
    r = _ram(tgt, padroes="0x00")
    assert r.status is TestStatus.FAIL and "dois padrões" in r.message
    r = _ram(tgt, area="faixa", faixa="0x20001000-0x20000000")
    assert r.status is TestStatus.FAIL and "vazia" in r.message


def _pal(image):
    from core.pal.access import PeripheralAccessLayer
    from core.svd.parser import parse
    tgt = FirmwareTarget(image)
    return PeripheralAccessLayer(tgt, parse(ROOT / "devices" / "stm32f446" / "STM32F446.svd"))


def _cfg(pal, **params):
    cls = next(c for c in PluginLoader.load_classes(LIB / "configuracao_chip.py")
               if c.__name__ == "FirmwareConfiguracaoChip")
    return cls().configure({"elf": ELF, "hclk_hz": 168_000_000, **params}).run(pal)


def test_configuracao_chip(image):
    from core.firmware.config_check import check
    pal = _pal(image)
    pal.write_reg("FLASH", "ACR", 0)                      # 0 WS a 168 MHz
    pal.modify_field("FLASH", "OPTCR", "BOR_LEV", 3)       # BOR desligado
    pal.modify_field("FLASH", "OPTCR", "WDG_SW", 1)
    pal.modify_field("RCC", "APB1ENR", "TIM2EN", 1)        # ligado e não usado
    rep = check(image, pal, 168_000_000)
    usados = {u.name: u for u in rep.used}
    assert usados["GPIOA"].enable == "RCC.AHB1ENR.GPIOAEN" and usados["GPIOA"].enabled is False
    titulos = [i.title for i in rep.items]
    assert titulos[0] == "Wait states da flash insuficientes"
    assert "GPIOA usado com clock desligado" in titulos and "BOR desligado" in titulos
    assert any(x.startswith("TIM2EN") for x in rep.unused_on)
    pal.modify_field("RCC", "AHB1ENR", "GPIOAEN", 1)
    pal.write_reg("FLASH", "ACR", 5)
    rep = check(image, pal, 168_000_000)
    assert "GPIOA usado com clock desligado" not in [i.title for i in rep.items]
    assert not any(i.severity == "alta" for i in rep.items)

    r = _cfg(pal)
    assert r.status is TestStatus.PASS, r.message
    r = _cfg(pal, reprovar="média")
    assert r.status is TestStatus.FAIL and "BOR desligado" in r.message
    r = _cfg(None)
    assert r.status is TestStatus.SKIP
