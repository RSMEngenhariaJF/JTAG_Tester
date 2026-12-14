"""Auditoria estática do binário contra os defeitos plantados no firmware_demo."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from core.firmware.audit_static import _Func, _sccs, _worst, audit
from core.firmware.elf import FirmwareImage
from tests_builtin.base import TestStatus
from tests_builtin.loader import PluginLoader

ROOT = Path(__file__).resolve().parents[2]
ELF = str(ROOT / "firmware_demo" / "demo.elf")
LIB = ROOT / "TESTES_PLATAFORMA" / "FIRMWARE"


@pytest.fixture(scope="module")
def image() -> FirmwareImage:
    return FirmwareImage(ELF)


@pytest.fixture(scope="module")
def rep(image):
    return audit(image)


def _find(rep, check, text=""):
    return [i for i in rep.items if i.check == check and text in i.title + i.detail]


def test_watchdog_alimentado_no_systick(rep):
    (w,) = _find(rep, "watchdog", "interrupção")
    assert w.severity == "alta" and "SysTick_Handler" in w.detail
    assert "demo.c" in w.where[0]


def test_hal_delay_em_interrupcao(rep):
    (d,) = _find(rep, "isr", "HAL_Delay")
    assert d.severity == "alta" and "PendSV_Handler" in d.title


def test_retorno_ignorado_so_na_chamada_sem_tratamento(rep):
    (r,) = _find(rep, "retorno", "demo_i2c_envia")
    assert "1 chamada" in r.detail                   # a chamada com "!= HAL_OK" não conta
    assert r.severity == "média"


def test_reentrancia(rep):
    (r,) = _find(rep, "reentrancia", "formata_valor")
    assert "PendSV_Handler" in r.detail and "principal" in r.detail and "g_fmt_ultimo" in r.detail
    # funções chamadas por dois contextos que só mexem na pilha não aparecem
    assert not _find(rep, "reentrancia", "atraso_curto")


def test_recursao_float_heap(rep):
    assert _find(rep, "pilha", "recursao")
    assert _find(rep, "float", "sem FPU") and not rep.fpu
    (h,) = _find(rep, "heap")
    assert "usa_heap" in h.where[0]
    assert not rep.rtos and not rep.tasks


def test_pilha_pior_caso(image, rep):
    msp = rep.stack[0]
    assert msp.context.startswith("pilha principal") and msp.available == 4096
    assert msp.lower_bound                           # recursão sem profundidade informada
    assert not _find(rep, "pilha", "no limite")
    fundo = audit(image, recursion_depth=91)          # o BUG_PILHA chama recursao(90)
    msp = fundo.stack[0]
    assert not msp.lower_bound and msp.need > 4096
    (alta,) = _find(fundo, "pilha", "no limite")
    assert alta.severity == "alta" and "recursao" in alta.where[0]
    # quadro conhecido da recursão: push {lr} + sub sp, #0x34
    assert fundo.frames["recursao"] == 56


def test_mapa_de_memoria(rep):
    viz = {r[0].split()[0]: r[2] for r in rep.neighbors}
    assert viz["g_rx_buf"] == "g_rx_vizinho"


def test_grafo_recursao_e_pior_caso():
    g = {"a": {"b"}, "b": {"c", "a"}, "c": set(), "d": {"d"}}
    comps = sorted(sorted(c) for c in _sccs(g))
    assert comps == [["a", "b"], ["d"]]
    funcs = {"r": _Func("r", 0, 1, frame=8, calls={"f", "g"}),
             "f": _Func("f", 0, 1, frame=40), "g": _Func("g", 0, 1, frame=16, calls={"f"})}
    n, path, low = _worst(funcs, "r", {})
    assert (n, path, low) == (64, ["r", "g", "f"], False)
    funcs["g"].indirect = True
    assert _worst(funcs, "r", {})[2] is True


def _run(**params):
    cls = next(c for c in PluginLoader.load_classes(LIB / "auditoria_estatica.py")
               if c.__name__ == "FirmwareAuditoriaEstatica")
    t = cls().configure({"elf": ELF, **params})
    return t, t.run(SimpleNamespace(mem=None))


def test_bloco_reprova_os_defeitos_plantados():
    t, r = _run()
    assert r.status is TestStatus.FAIL and "Watchdog" in r.message
    titulos = [tb["titulo"] for tb in t.audit["tabelas"]]
    assert titulos[:2] == ["Achados", "Pilha no pior caso (bytes)"]
    assert any(x.startswith("Mapa de memória") for x in titulos)


def test_bloco_so_informa_e_ignora():
    _, r = _run(reprovar="nunca")
    assert r.status is TestStatus.PASS
    _, r = _run(ignorar="HAL_Delay", reprovar="alta", profundidade=0)
    assert r.status is TestStatus.FAIL and "HAL_Delay" not in r.message
