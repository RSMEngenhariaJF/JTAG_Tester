"""Ponte UART ↔ USB: DMA (hal/dma.py) e bloco UartUsbPonte (comunicacao.py).

Simulador: ChipSim + UART8 (status do H7) + stream 7 do DMA1. Com DMAT, armar o
stream copia os bytes da SRAM para a "linha"; com DMAR, o que a porta COM falsa
escreve cai na SRAM e o NDTR desce. Acima de `perde_acima` baud a linha perde
um pacote a cada 8 (MCU→USB) e corrompe um byte (USB→MCU).

Execução:
    pytest tests/unit/test_uart_usb.py -v
"""

from __future__ import annotations

import inspect

import pytest
from test_clock_pwm_rs485 import CLOCKS, SVD_H7, ChipSim

from core.pal.access import PeripheralAccessLayer
from core.project.config import PeripheralRef, PinDef, ProjectConfig, set_active_project
from core.svd.parser import parse
from hal import afmap
from hal.dma import read_bytes, request, write_bytes
from tests_builtin import operator
from tests_builtin.base import TestStatus
from tests_builtin.operator import ConfirmRequest, OperatorAnswer
from tests_builtin.plan import resolve_ref

REF = "TESTES_PLATAFORMA/BLOCOS/comunicacao.py:UartUsbPonte"
needs_maps = pytest.mark.skipif(not afmap.load("STM32H753"),
                                reason="devices/stm32h753/af.json ausente (tools/gerar_af.py)")


class UsbUartSim(ChipSim):
    def __init__(self, dev, perde_acima: float = 1e12) -> None:
        super().__init__(dev, reset=True)
        u, d = dev.peripheral("UART8"), dev.peripheral("DMA1")
        self.u = {r: u.address_of(r) for r in ("ISR", "CR3", "BRR", "TDR", "RDR")}
        self.d = {r: d.address_of(f"S7{r}") for r in ("CR", "NDTR", "M0AR")}
        self.hisr = d.address_of("HISR")
        self.perde_acima = perde_acima
        self.para_pc = bytearray()
        self.rx_armado, self.rx_total = False, 0

    def baud(self) -> float:
        brr = self.m.get(self.u["BRR"], 0)
        return 64e6 / brr if brr else 0.0

    def read_mem32(self, addr: int) -> int:
        if addr == self.u["ISR"]:
            return 1 << 21 | 1 << 22 | 1 << 7 | 1 << 6
        return super().read_mem32(addr)

    def _bytes(self, addr: int, n: int) -> bytes:
        words = [self.m.get(addr + 4 * i, 0) for i in range((n + 3) // 4)]
        return b"".join(w.to_bytes(4, "little") for w in words)[:n]

    def _put(self, addr: int, data: bytes) -> None:
        for k, b in enumerate(data):
            a = (addr + k) & ~3
            sh = 8 * ((addr + k) & 3)
            self.m[a] = self.m.get(a, 0) & ~(0xFF << sh) | b << sh

    def write_mem32(self, addr: int, value: int) -> None:
        super().write_mem32(addr, value)
        if addr == self.d["CR"] and value & 1:                      # EN
            n = self.m[self.d["NDTR"]]
            if value >> 6 & 3 == 1 and self.m.get(self.u["CR3"], 0) & 1 << 7:   # mem→perif
                data = bytearray(self._bytes(self.m[self.d["M0AR"]], n))
                if self.baud() > self.perde_acima:
                    for k in range(len(data) // 256 - 1, -1, -8):   # some um pacote a cada 8
                        del data[k * 256:(k + 1) * 256]
                self.para_pc += data
                self.m[self.d["NDTR"]] = 0
                self.m[self.hisr] = self.m.get(self.hisr, 0) | 1 << 27   # TCIF7
            elif value >> 6 & 3 == 0 and self.m.get(self.u["CR3"], 0) & 1 << 6:
                self.rx_armado, self.rx_total = True, n

    def do_pc(self, data: bytes) -> None:
        if not self.rx_armado:
            return
        data = bytearray(data)
        if self.baud() > self.perde_acima and len(data) > 300:
            data[300] ^= 0xFF                                       # corrompe um pacote
        n = self.m[self.d["NDTR"]]
        k = min(n, len(data))
        self._put(self.m[self.d["M0AR"]] + self.rx_total - n, data[:k])
        self.m[self.d["NDTR"]] = n - k


class FakeSerial:
    def __init__(self, sim: UsbUartSim, port: str, baud: int) -> None:
        self.sim, self.port, self.baudrate = sim, port, baud

    def reset_input_buffer(self) -> None:
        self.sim.para_pc.clear()

    def reset_output_buffer(self) -> None: ...

    def read(self, n: int) -> bytes:
        out = bytes(self.sim.para_pc[:n])
        del self.sim.para_pc[:n]
        return out

    def write(self, data: bytes) -> int:
        self.sim.do_pc(data)
        return len(data)

    def close(self) -> None: ...


@pytest.fixture
def project():
    uart = lambda role: PeripheralRef("UART", "UART8", role)   # noqa: E731
    proj = ProjectConfig("X", "X-1", "x", clocks=dict(CLOCKS), pins={
        "uart8_tx": PinDef("GPIOE", 1, peripheral=uart("TX")),
        "uart8_rx": PinDef("GPIOE", 0, peripheral=uart("RX"))})
    set_active_project(proj)
    yield proj
    set_active_project(None)


@pytest.fixture
def operador():
    respostas: list = []
    vistos: list = []

    def handler(req):
        vistos.append(req)
        return respostas.pop(0) if respostas else OperatorAnswer(None, False)

    operator.set_handler(handler)
    yield respostas, vistos
    operator.set_handler(None)


def _run(params, sim, monkeypatch, porta=("COM9",)):
    cls = resolve_ref(REF)
    g = cls._run.__globals__              # namespace que a classe usa (plugin pode ser recarregado)
    monkeypatch.setitem(g, "_find_ports", lambda vid_pid, p: list(porta))
    monkeypatch.setitem(g, "_open_port", lambda port, baud: FakeSerial(sim, port, baud))
    monkeypatch.setitem(g, "_list_ports", lambda: "COM3 (8086:A36D)")
    base = {"periferico": "UART8", "bauds": "115200, 1000000, 2000000", "pacotes": 16,
            "tamanho": 256, "espera_usb_s": 1.0, "baud_requerido": 921600}
    pal = PeripheralAccessLayer(sim, sim.dev)
    return cls().configure({**base, **params}, "t").run(pal), pal


# ── Peças ─────────────────────────────────────────────────────────────────────

class TestPieces:
    def test_dma_request_ids_from_st_header(self) -> None:
        assert request("UART8_TX") == 82 and request("uart8_rx") == 81
        assert request("USART2_TX") == 44
        with pytest.raises(LookupError):
            request("SPI1_TX")

    def test_packets_detect_loss_and_corruption(self) -> None:
        mod = inspect.getmodule(resolve_ref(REF))
        data = bytearray(mod.pacotes(10, 64))
        assert mod.contar_pacotes(bytes(data), 10, 64) == (10, 0)
        del data[3 * 64:4 * 64]                                     # perde o pacote 3
        data[64 + 10] ^= 0x01                                       # corrompe o pacote 1
        assert mod.contar_pacotes(bytes(data), 10, 64) == (8, 1)

    def test_bytes_roundtrip_without_block_access(self) -> None:
        dev = parse(SVD_H7)
        sim = ChipSim(dev, reset=True)
        write_bytes(sim, 0x24010000, b"\x01\x02\x03\x04\x05")
        assert read_bytes(sim, 0x24010000, 5) == b"\x01\x02\x03\x04\x05"


# ── Bloco ─────────────────────────────────────────────────────────────────────

@needs_maps
class TestUartUsbPonte:
    def test_operator_skips(self, project, operador, monkeypatch) -> None:
        respostas, vistos = operador
        respostas.append(OperatorAnswer(None, True, "sem cabo"))
        r, _ = _run({"conectar": "Conecte o cabo USB no conector da ponte."},
                    UsbUartSim(parse(SVD_H7)), monkeypatch)
        assert r.status == TestStatus.SKIP and "sem cabo" in r.message
        assert isinstance(vistos[0], ConfirmRequest)
        assert "conector da ponte" in vistos[0].instruction

    def test_port_not_found(self, project, operador, monkeypatch) -> None:
        r, _ = _run({}, UsbUartSim(parse(SVD_H7)), monkeypatch, porta=())
        assert r.status == TestStatus.FAIL and "não enumerou" in r.message
        assert "COM3 (8086:A36D)" in r.message

    def test_two_bridges_connected_is_refused(self, project, operador, monkeypatch) -> None:
        r, _ = _run({}, UsbUartSim(parse(SVD_H7)), monkeypatch, porta=("COM9", "COM12"))
        assert r.status == TestStatus.FAIL and "2 pontes 0403:6015 conectadas" in r.message
        assert "COM9, COM12" in r.message

    def test_clean_link_both_directions(self, project, operador, monkeypatch) -> None:
        sim = UsbUartSim(parse(SVD_H7))
        r, pal = _run({}, sim, monkeypatch)
        assert r.status == TestStatus.PASS, r.message
        assert "sem perdas até 2000000 baud" in r.message
        assert len(r.details["passos"]) == 6                       # 3 bauds, 2 sentidos
        assert r.measurements.get("uart_usb_perdidos_MCU_USB_115200").value == 0
        assert r.measurements.get("uart_usb_perdidos_USB_MCU_2000000").value == 0
        assert pal.read_field("DMA1", "S7CR", "EN") == 0             # DMA restaurado
        assert pal.read_reg("UART8", "CR3") & (1 << 7 | 1 << 6) == 0

    def test_losses_above_limit_set_max_speed(self, project, operador, monkeypatch) -> None:
        sim = UsbUartSim(parse(SVD_H7), perde_acima=1.5e6)
        r, _ = _run({}, sim, monkeypatch)
        assert r.status == TestStatus.PASS, r.message             # perdas só acima do exigido
        assert r.measurements.get("uart_usb_baud_max").value == 1000000
        assert r.measurements.get("uart_usb_perdidos_MCU_USB_2000000").value == 2
        sim2 = UsbUartSim(parse(SVD_H7), perde_acima=1.5e6)
        r2, _ = _run({"baud_requerido": 2000000}, sim2, monkeypatch)
        assert r2.status == TestStatus.FAIL and "MCU→USB 2000000: 2 perdidos" in r2.message
