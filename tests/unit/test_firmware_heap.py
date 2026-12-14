"""Monitor de heap (layout do heap_4 do FreeRTOS no firmware_demo)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from core.firmware.elf import FirmwareImage
from core.firmware.heap import HeapSample, detect, read, trend
from sim.firmware_target import FirmwareTarget
from tests_builtin.base import TestStatus
from tests_builtin.loader import PluginLoader

ROOT = Path(__file__).resolve().parents[2]
ELF = str(ROOT / "firmware_demo" / "demo.elf")
LIB = ROOT / "TESTES_PLATAFORMA" / "FIRMWARE"


@pytest.fixture(scope="module")
def image() -> FirmwareImage:
    return FirmwareImage(ELF)


def _heap(image, tgt, sizes=(600, 400), used_bit=False):
    """Monta a lista livre: xStart -> blocos em ucHeap -> pxEnd."""
    base = image.variable("ucHeap").address
    end = base + 3072 - 8
    tgt.poke("pxEnd", end)
    addrs = [base + 1000 * i for i in range(len(sizes))]
    tgt.write_mem32(image.variable("xStart").address, addrs[0])
    for a, nxt, size in zip(addrs, [*addrs[1:], end], sizes, strict=True):
        tgt.write_mem32(a, nxt)
        tgt.write_mem32(a + 4, size | (0x80000000 if used_bit else 0))
    tgt.write_mem32(end, 0)
    tgt.poke("xFreeBytesRemaining", sum(sizes))
    tgt.poke("xMinimumEverFreeBytesRemaining", sum(sizes) - 100)


def test_detecta_e_le_heap4(image):
    lay = detect(image)
    assert lay.kind == "freertos" and lay.total == 3072
    tgt = FirmwareTarget(image)
    _heap(image, tgt)
    s = read(tgt, lay)
    assert (s.free, s.min_ever, s.largest, s.blocks, s.ok) == (1000, 900, 600, 2, True)
    tgt.write_mem32(image.variable("xStart").address, 0x20000000 - 64)   # fora do ucHeap
    assert read(tgt, lay).ok is False


def test_tendencia():
    vaza = [HeapSample(t, 3000 - 10 * t + (t % 2)) for t in range(0, 60)]
    tr = trend(vaza)
    assert tr.leaking and tr.slope_b_min == pytest.approx(-600, rel=0.02)
    estavel = [HeapSample(t, 3000 + (5 if t % 2 else -5), largest=1500) for t in range(60)]
    tr = trend(estavel)
    assert not tr.leaking and tr.frag_max == pytest.approx(1 - 1500 / 3005)


def _run(tgt, **params):
    cls = next(c for c in PluginLoader.load_classes(LIB / "heap_monitor.py")
               if c.__name__ == "FirmwareHeapMonitor")
    return cls().configure({"elf": ELF, "tempo_s": 0.3, "intervalo_s": 0.02, **params}
                           ).run(SimpleNamespace(mem=tgt))


def test_bloco_heap_vazamento_e_estavel(image):
    tgt = FirmwareTarget(image)
    _heap(image, tgt)
    r = _run(tgt, frag_max=50.0)
    assert r.status is TestStatus.PASS, r.message
    assert r.measurements.get("fw_heap_fragmentacao").value == pytest.approx(40.0)
    tgt.counter("xFreeBytesRemaining", -1000, 1000)                 # 1000 B/s somem
    r = _run(tgt, acoes="g_bug = 16")
    assert r.status is TestStatus.FAIL and r.message.startswith("VAZAMENTO")
    assert r.measurements.get("fw_heap_consumo").value == pytest.approx(60_000, rel=0.1)
    assert r.details["graficos"][0]["tipo"] == "linha"
    r = _run(tgt, vazamento_max=1e6)
    assert r.status is TestStatus.PASS
