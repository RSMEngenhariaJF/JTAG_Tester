"""Pedido ao operador (tests_builtin/operator.py + app/gui/operator_dialog.py), EEPROM I2C
(hal/i2c.py write/read + bloco I2cEeprom) e gerador de frequência medido pelo operador.

O simulador de I2C v2 responde em nível de registrador (CR2/ISR/TXDR/RXDR/ICR)
com uma EEPROM 24LC32 (ponteiro de 2 bytes, página de 32 B, NACK durante a
gravação, pino WP) e um dispositivo que só reconhece o endereço (mux).

Execução:
    pytest tests/unit/test_operator_i2c_gerador.py -v
"""

from __future__ import annotations

import random
import threading

import pytest
from test_clock_pwm_rs485 import CLOCKS, SVD_H7, ChipSim

from core.pal.access import PeripheralAccessLayer
from core.project.config import PeripheralRef, PinDef, ProjectConfig, set_active_project
from core.svd.parser import parse
from hal import afmap
from tests_builtin import operator
from tests_builtin.base import TestStatus
from tests_builtin.operator import MeasurementRequest, OperatorAnswer
from tests_builtin.plan import resolve_ref

needs_maps = pytest.mark.skipif(not afmap.load("STM32H753"),
                                reason="devices/stm32h753/af.json ausente (tools/gerar_af.py)")

STOPF, NACKF, TXIS, RXNE, TC = 1 << 5, 1 << 4, 1 << 1, 1 << 2, 1 << 6


class Eeprom24:
    def __init__(self, size=4096, page=32, wp=False, busy_probes=2) -> None:
        rnd = random.Random(7)
        self.mem = bytearray(rnd.randrange(256) for _ in range(size))
        self.size, self.page, self.wp, self.busy_probes = size, page, wp, busy_probes
        self.ptr, self.rx, self.busy = 0, [], 0

    def ack(self) -> bool:
        if self.busy:
            self.busy -= 1
            return False
        return True

    def start_write(self) -> None:
        self.rx = []

    def byte_in(self, b: int) -> None:
        self.rx.append(b)
        if len(self.rx) == 2:
            self.ptr = (self.rx[0] << 8 | self.rx[1]) % self.size

    def stop(self) -> None:
        data = self.rx[2:]
        if data and not self.wp:
            base = self.ptr - self.ptr % self.page
            for i, b in enumerate(data):
                self.mem[base + (self.ptr - base + i) % self.page] = b
            self.busy = self.busy_probes
        self.rx = []

    def byte_out(self) -> int:
        b = self.mem[self.ptr]
        self.ptr = (self.ptr + 1) % self.size
        return b


class AckOnly:
    def ack(self) -> bool:
        return True

    def start_write(self) -> None: ...
    def byte_in(self, b: int) -> None: ...
    def stop(self) -> None: ...

    def byte_out(self) -> int:
        return 0


class I2cSim(ChipSim):
    """ChipSim + I2C3 v2 mestre com dispositivos no barramento."""

    def __init__(self, dev, devices) -> None:
        super().__init__(dev, reset=True)
        i2c = dev.peripheral("I2C3")
        self.r = {n: i2c.address_of(n) for n in ("CR2", "ISR", "ICR", "TXDR", "RXDR")}
        self.devices = devices
        self.isr, self.cur, self.n, self.count, self.rd, self.auto = 0, None, 0, 0, False, True

    def read_mem32(self, addr: int) -> int:
        if addr == self.r["ISR"]:
            return self.isr
        if addr == self.r["RXDR"]:
            b = self.cur.byte_out()
            self.count += 1
            if self.count >= self.n:
                self.isr &= ~RXNE
                self._end()
            return b
        return super().read_mem32(addr)

    def _end(self) -> None:
        if self.auto:
            self.isr |= STOPF
            self.cur.stop()
        else:
            self.isr |= TC

    def write_mem32(self, addr: int, value: int) -> None:
        if addr == self.r["ICR"]:
            self.isr &= ~value
            return
        if addr == self.r["CR2"] and value & 1 << 13:            # START
            a = value >> 1 & 0x7F
            self.rd, self.n = bool(value & 1 << 10), value >> 16 & 0xFF
            self.auto, self.count = bool(value & 1 << 25), 0
            self.isr &= ~(TC | TXIS | RXNE)
            restart = self.cur is not None and self.cur is self.devices.get(a)
            dev = self.devices.get(a)
            if dev is None or (not restart and not dev.ack()):
                self.isr |= NACKF | STOPF
                self.cur = None
                return
            self.cur = dev
            if not self.rd and not restart:
                dev.start_write()
            if self.n == 0:
                self._end()
            else:
                self.isr |= RXNE if self.rd else TXIS
            super().write_mem32(addr, value)
            return
        if addr == self.r["CR2"] and value & 1 << 14:            # STOP manual
            self.isr |= STOPF
            return
        if addr == self.r["TXDR"]:
            self.cur.byte_in(value & 0xFF)
            self.count += 1
            if self.count >= self.n:
                self.isr &= ~TXIS
                self._end()
            return
        super().write_mem32(addr, value)


def _project(**extra):
    i2c = lambda role: PeripheralRef("I2C", "I2C3", role)   # noqa: E731
    proj = ProjectConfig("X", "X-1", "x", clocks=dict(CLOCKS), pins={
        "i2c3_scl": PinDef("GPIOA", 8, peripheral=i2c("SCL")),
        "i2c3_sda": PinDef("GPIOC", 9, peripheral=i2c("SDA")),
        "saida_clk": PinDef("GPIOE", 9, description="SAIDA_CLK — conector BNC [PE9]"),
        **extra})
    set_active_project(proj)
    return proj


@pytest.fixture
def project():
    yield _project()
    set_active_project(None)


@pytest.fixture
def answers():
    """Respostas do 'operador' em sequência; registra as perguntas recebidas."""
    seen: list[MeasurementRequest] = []
    queue: list = []

    def handler(req):
        seen.append(req)
        return queue.pop(0)(req) if queue else OperatorAnswer(None, True, "fila vazia")

    operator.set_handler(handler)
    yield queue, seen
    operator.set_handler(None)


# ── Operador ──────────────────────────────────────────────────────────────────

class TestOperator:
    def test_without_handler_skips(self) -> None:
        operator.set_handler(None)
        ans = operator.ask_measurement(MeasurementRequest("t", "meça"))
        assert ans.skipped and ans.value is None

    def test_bridge_answers_from_worker_thread(self, qtbot) -> None:
        from app.gui.operator_dialog import OperatorBridge
        bridge = OperatorBridge(show=lambda req, parent: OperatorAnswer(req.nominal * 2, False))
        out = {}
        t = threading.Thread(target=lambda: out.update(a=bridge.ask(
            MeasurementRequest("t", "meça", nominal=21.0))))
        t.start()
        qtbot.waitUntil(lambda: "a" in out, timeout=3000)
        t.join()
        assert out["a"] == OperatorAnswer(42.0, False)

    def test_dialog_scales_to_unit_and_skips(self, qtbot) -> None:
        from app.gui.operator_dialog import MeasurementDialog
        req = MeasurementRequest("SAIDA_CLK", "meça no BNC", "Frequência", "Hz", nominal=1e6)
        dlg = MeasurementDialog(req)
        qtbot.addWidget(dlg)
        assert dlg.value.suffix().strip() == "MHz"
        assert not dlg.btn_ok.isEnabled()                    # sem valor, não confirma
        dlg.value.setValue(0.9995)
        assert dlg.btn_ok.isEnabled()
        dlg.note.setText("osciloscópio")
        dlg.btn_ok.click()
        assert dlg.answer.value == pytest.approx(999_500.0) and not dlg.answer.skipped
        assert dlg.answer.note == "osciloscópio"
        dlg2 = MeasurementDialog(req)
        qtbot.addWidget(dlg2)
        dlg2.btn_skip.click()
        assert dlg2.answer.skipped and dlg2.answer.value is None


# ── EEPROM ────────────────────────────────────────────────────────────────────

@needs_maps
class TestEeprom:
    REF = "TESTES_PLATAFORMA/BLOCOS/comunicacao.py:I2cEeprom"
    PARAMS = {"periferico": "I2C3", "endereco": "0x50", "capacidade": 4096, "pagina": 32,
              "paginas": 4, "tempo_gravacao_ms": 100.0}

    def _run(self, eeprom, params=None):
        dev = parse(SVD_H7)
        s = I2cSim(dev, {0x50: eeprom, 0x70: AckOnly()} if eeprom else {0x70: AckOnly()})
        return resolve_ref(self.REF)().configure({**self.PARAMS, **(params or {})}, "t").run(
            PeripheralAccessLayer(s, dev))

    def test_write_read_and_restore(self, project) -> None:
        e = Eeprom24()
        before = bytes(e.mem)
        r = self._run(e)
        assert r.status == TestStatus.PASS, r.message
        assert bytes(e.mem) == before                         # conteúdo original restaurado
        assert r.measurements.get("eeprom_bytes_errados").value == 0
        paginas = [row[1] for row in r.details["passos"]]
        assert paginas == ["página 0x0000", "página 0x0540", "página 0x0AA0", "página 0x0FE0"]
        assert r.details["passos"][0][3] == "original: " + before[:32].hex(" ")

    def test_write_protect_is_reported(self, project) -> None:
        r = self._run(Eeprom24(wp=True))
        assert r.status == TestStatus.FAIL and "WP ativo" in str(r.details["passos"])

    def test_absent_device(self, project) -> None:
        r = self._run(None)
        assert r.status == TestStatus.FAIL and "0x50 não responde" in r.message


# ── Gerador de frequência + medida do operador ───────────────────────────────

@needs_maps
class TestGeradorOperador:
    REF = "TESTES_PLATAFORMA/BLOCOS/clock.py:GeradorFrequenciaOperador"
    PARAMS = {"pino": ["saida_clk"], "frequencias": "1k, 100k, 1M", "tol_pct": 1.0,
              "ponto": "no BNC"}

    def _run(self):
        dev = parse(SVD_H7)
        s = ChipSim(dev, reset=True)
        pal = PeripheralAccessLayer(s, dev)
        return resolve_ref(self.REF)().configure(self.PARAMS, "t").run(pal), pal

    def test_three_frequencies_measured_with_clock_running(self, project, answers) -> None:
        queue, seen = answers
        running = []

        def measure(req, k=1.002):
            running.append(pal_ref[0].read_field("TIM1", "CR1", "CEN"))   # sinal ligado
            return OperatorAnswer(req.nominal * k, False, "osc")

        pal_ref = []
        queue += [measure, measure, measure]
        dev = parse(SVD_H7)
        pal = PeripheralAccessLayer(ChipSim(dev, reset=True), dev)
        pal_ref.append(pal)
        r = resolve_ref(self.REF)().configure(self.PARAMS, "t").run(pal)
        assert r.status == TestStatus.PASS, r.message
        assert [q.nominal for q in seen] == [1e3, 1e5, 1e6] and running == [1, 1, 1]
        assert [q.step for q in seen] == ["1 de 3", "2 de 3", "3 de 3"]
        assert "no BNC" in seen[0].instruction
        assert pal.read_field("TIM1", "CR1", "CEN") == 0                  # restaurado
        assert pal.read_field("RCC", "CFGR", "SWS") == 0

    def test_out_of_tolerance_and_skip(self, project, answers) -> None:
        queue, _ = answers
        queue += [lambda q: OperatorAnswer(q.nominal, False),
                  lambda q: OperatorAnswer(None, True, "sem osciloscópio"),
                  lambda q: OperatorAnswer(q.nominal * 1.05, False)]
        r, _ = self._run()
        assert r.status == TestStatus.FAIL and "+5.00 %" in r.message
        assert "sem medida: 100 kHz" in r.message
        assert "não medida (sem osciloscópio)" in r.details["passos"][1][4]

    def test_all_skipped_is_skip(self, project, answers) -> None:
        r, _ = self._run()                                       # fila vazia: tudo pulado
        assert r.status == TestStatus.SKIP and "nenhuma frequência medida" in r.message
