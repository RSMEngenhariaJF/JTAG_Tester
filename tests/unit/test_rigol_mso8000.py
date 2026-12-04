"""Biblioteca do Rigol MSO8000: comandos conferidos com o MSO8000 Programming Guide
(PGA26105-1110). Sem hardware: o MockDriver registra cada comando enviado.

Execução:
    pytest tests/unit/test_rigol_mso8000.py -v
"""

from __future__ import annotations

import math

import pytest

from core.instruments.config import DriverType, InstrumentConfig
from core.instruments.oscilloscope import MEASUREMENTS, TWO_SOURCE, MeasurementStats
from instruments.drivers.mock_driver import MockDriver
from instruments.models.rigol_mso8000 import _ITEMS, RigolMSO8000


class SeqDriver(MockDriver):
    """MockDriver com respostas em sequência por comando (a última se repete)."""

    def __init__(self) -> None:
        super().__init__(InstrumentConfig("osc", DriverType.MOCK, "mock://"))
        self.seq: dict[str, list[str]] = {}

    def queue(self, cmd: str, *answers: str) -> SeqDriver:
        self.seq[cmd] = list(answers)
        return self

    def query(self, cmd: str, timeout_ms: int | None = None) -> str:
        if cmd in self.seq:
            fila = self.seq[cmd]
            resp = fila.pop(0) if len(fila) > 1 else fila[0]
            self.log.append((cmd, resp))
            return resp
        return super().query(cmd, timeout_ms)


def _block(payload: bytes) -> bytes:
    n = str(len(payload))
    return f"#{len(n)}{n}".encode() + payload + b"\n"


def _osc(drv: MockDriver | None = None) -> tuple[RigolMSO8000, MockDriver]:
    drv = drv or SeqDriver()
    return RigolMSO8000(drv), drv


def _cmds(drv: MockDriver) -> list[str]:
    return [c for c, _ in drv.log]


# ── Fontes e itens ────────────────────────────────────────────────────────────

class TestSources:
    @pytest.mark.parametrize(("src", "esperado"), [
        (1, "CHANnel1"), ("CH2", "CHANnel2"), ("chan3", "CHANnel3"), ("CHANNEL4", "CHANnel4"),
        ("4", "CHANnel4"), ("D0", "D0"), ("d15", "D15"), ("MATH2", "MATH2")])
    def test_valid(self, src, esperado) -> None:
        osc, _ = _osc()
        assert osc._source(src) == esperado

    @pytest.mark.parametrize("src", [0, 5, "CH5", "D16", "MATH5", "EXT", "x"])
    def test_invalid(self, src) -> None:
        osc, _ = _osc()
        with pytest.raises(ValueError):
            osc._source(src)

    def test_all_41_items_of_the_guide_are_mapped(self) -> None:
        assert len(_ITEMS) == 41                      # §3.23.12: "41 parameters"
        assert set(_ITEMS) == set(MEASUREMENTS)        # a interface genérica lista os mesmos
        assert len(TWO_SOURCE) == 8


# ── Medidas ───────────────────────────────────────────────────────────────────

class TestMeasure:
    def test_single_and_two_source(self) -> None:
        drv = SeqDriver().queue(":MEASure:ITEM? RRDelay,CHANnel1,CHANnel2", "1.25E-08")
        osc, _ = _osc(drv)
        assert osc.measure("delay_rr", 1, 2) == pytest.approx(12.5e-9)
        osc.measure("frequency", "D3")
        assert _cmds(drv)[-1] == ":MEASure:ITEM? FREQuency,D3"

    def test_rules(self) -> None:
        osc, _ = _osc()
        with pytest.raises(ValueError, match="ch_b"):
            osc.measure("phase_ff", 1)                  # duas fontes sem a segunda
        with pytest.raises(ValueError, match="uma fonte"):
            osc.measure("vpp", 1, 2)
        with pytest.raises(ValueError, match="digital"):
            osc.measure("vpp", "D1")                    # tensão não aceita canal digital

    def test_statistics_waits_for_count(self) -> None:
        q = ":MEASure:STATistic:ITEM? {},RTIMe,CHANnel2"
        drv = (SeqDriver().queue(q.format("CNT"), "1.000000E+1", "2.500000E+2", "5.000000E+2")
               .queue(q.format("CURRent"), "2.1E-09").queue(q.format("AVERages"), "2.0E-09")
               .queue(q.format("MINimum"), "1.8E-09").queue(q.format("MAXimum"), "2.3E-09")
               .queue(q.format("DEViation"), "1.0E-10"))
        osc, _ = _osc(drv)
        st = osc.measure_statistics("rise_time", 2, count=500, poll_s=0.001)
        assert st == MeasurementStats(2.1e-9, 2.0e-9, 1.8e-9, 2.3e-9, 1.0e-10, 500)
        assert _cmds(drv)[:4] == [
            ":MEASure:STATistic:DISPlay ON", ":MEASure:STATistic:COUNt 500",
            ":MEASure:STATistic:ITEM RTIMe,CHANnel2", ":MEASure:STATistic:RESet"]
        assert _cmds(drv).count(q.format("CNT")) == 3

    def test_statistics_timeout_returns_partial(self) -> None:
        drv = SeqDriver().queue(":MEASure:STATistic:ITEM? CNT,VPP,CHANnel1", "7")
        osc, _ = _osc(drv)
        st = osc.measure_statistics("vpp", 1, count=100, timeout_s=0.02, poll_s=0.005)
        assert st.count == 7

    def test_statistics_two_sources(self) -> None:
        osc, drv = _osc()
        osc.measure_statistics("phase_rr", 1, 3, count=2, timeout_s=0)
        assert ":MEASure:STATistic:ITEM RRPHase,CHANnel1,CHANnel3" in _cmds(drv)

    @pytest.mark.parametrize(("mid_atual", "ordem"), [
        ("50", ["MAX", "MID", "MIN"]),                 # sobe: superior primeiro
        ("80", ["MIN", "MID", "MAX"])])                # desce: inferior primeiro
    def test_threshold_order(self, mid_atual, ordem) -> None:
        drv = SeqDriver().queue(":MEASure:SETup:MID?", mid_atual)
        osc, _ = _osc(drv)
        osc.set_thresholds(70, 40, 10, ch=2)
        setup = [c.split()[0].rsplit(":", 1)[1] for c in _cmds(drv) if ":SETup:" in c and "?"
                 not in c]
        assert setup == ordem
        assert ":MEASure:THReshold:SOURce CHANnel2" in _cmds(drv)
        assert ":MEASure:THReshold:TYPE PERCent" in _cmds(drv)

    def test_threshold_absolute_and_validation(self) -> None:
        osc, drv = _osc()
        osc.set_thresholds(0.15, 0, -0.15, absolute=True)       # exemplo do §4.2
        assert ":MEASure:SETup:MIN -0.15" in _cmds(drv)
        with pytest.raises(ValueError):
            osc.set_thresholds(10, 50, 90)
        with pytest.raises(ValueError):
            osc.set_thresholds(120, 50, 10)


# ── Canais, aquisição, trigger ────────────────────────────────────────────────

class TestConfig:
    def test_channel_impedance_before_scale(self) -> None:
        osc, drv = _osc()
        osc.configure_channel(1, 0.2, impedance="50", bw_limit="20M", probe=10)
        c = _cmds(drv)
        assert c[0] == ":CHANnel1:IMPedance FIFTy"
        assert c.index(":CHANnel1:BWLimit 20M") < c.index(":CHANnel1:SCALe 0.2")

    def test_channel_validation(self) -> None:
        osc, _ = _osc()
        with pytest.raises(ValueError, match="banda"):
            osc.configure_channel(1, 0.2, impedance="50", bw_limit="250M")   # §3.9.1
        with pytest.raises(ValueError, match="ponta"):
            osc.configure_channel(1, 0.2, probe=3)
        with pytest.raises(ValueError, match="Impedância"):
            osc.configure_channel(1, 0.2, impedance="75")

    def test_acquisition(self) -> None:
        osc, drv = _osc()
        osc.set_acquisition("average", averages=64)
        osc.set_memory_depth("10M")
        osc.set_memory_depth(1000)
        assert _cmds(drv) == [":ACQuire:TYPE AVERages", ":ACQuire:AVERages 64",
                              ":ACQuire:MDEPth 10M", ":ACQuire:MDEPth 1000"]
        with pytest.raises(ValueError):
            osc.set_acquisition("average", averages=100)       # não é potência de 2
        with pytest.raises(ValueError):
            osc.set_memory_depth("2M")

    def test_edge_trigger_options(self) -> None:
        osc, drv = _osc()
        osc.set_edge_trigger("EXT", 1.0, coupling="hf_reject", holdoff_s=1e-6,
                             noise_reject=True, sweep="normal")
        c = _cmds(drv)
        assert ":TRIGger:EDGE:SOURce EXT" in c
        assert ":TRIGger:COUPling HFReject" in c and ":TRIGger:HOLDoff 1e-06" in c
        assert ":TRIGger:NREJect ON" in c and c[-1] == ":TRIGger:SWEep NORMal"
        with pytest.raises(ValueError):
            osc.set_edge_trigger(1, 0, holdoff_s=1e-9)

    def test_pulse_trigger(self) -> None:
        osc, drv = _osc()
        osc.set_pulse_trigger(2, 1.65, when="between", lower_s=1e-6, upper_s=5e-6,
                              polarity="negative")
        c = _cmds(drv)
        assert c[:4] == [":TRIGger:MODE PULSe", ":TRIGger:PULSe:SOURce CHANnel2",
                         ":TRIGger:PULSe:POLarity NEGative", ":TRIGger:PULSe:WHEN GLESs"]
        assert c.index(":TRIGger:PULSe:UWIDth 5e-06") < c.index(":TRIGger:PULSe:LWIDth 1e-06")
        with pytest.raises(ValueError):
            osc.set_pulse_trigger(1, 0, when="less")            # falta upper_s
        with pytest.raises(ValueError):
            osc.set_pulse_trigger(1, 0, when="between", lower_s=2e-6, upper_s=1e-6)

    def test_timeout_trigger(self) -> None:
        osc, drv = _osc()
        osc.set_timeout_trigger("D4", 1.4, 2e-3, slope="either")
        assert _cmds(drv)[:4] == [":TRIGger:MODE TIMeout", ":TRIGger:TIMeout:SOURce D4",
                                  ":TRIGger:TIMeout:SLOPe RFALl", ":TRIGger:TIMeout:TIME 0.002"]
        with pytest.raises(ValueError):
            osc.set_timeout_trigger(1, 0, 20)


# ── Contador, DVM, digitais, tela, erros ──────────────────────────────────────

class TestTools:
    def test_counter(self) -> None:
        drv = SeqDriver().queue(":COUNter:CURRent?", "9.999996E+06")
        osc, _ = _osc(drv)
        assert osc.read_counter(3, digits=6, settle_s=0) == pytest.approx(9.999996e6)
        assert _cmds(drv)[:4] == [":COUNter:ENABle ON", ":COUNter:SOURce CHANnel3",
                                  ":COUNter:MODE FREQuency", ":COUNter:NDIGits 6"]

    def test_dvm(self) -> None:
        drv = SeqDriver().queue(":DVM:CURRent?", "3.2995E+00")
        osc, _ = _osc(drv)
        assert osc.read_dvm(1, "dc", settle_s=0) == pytest.approx(3.2995)
        with pytest.raises(ValueError):
            osc.read_dvm("D1", settle_s=0)

    def test_digital(self) -> None:
        osc, drv = _osc()
        osc.enable_digital([3, 0, 3], threshold_v=1.65)
        assert _cmds(drv) == [":LA:STATe ON", ":LA:DIGital:DISPlay D0,ON",
                              ":LA:DIGital:DISPlay D3,ON", ":LA:POD1:THReshold 1.65",
                              ":LA:POD2:THReshold 1.65"]

    def test_screenshot(self) -> None:
        osc, drv = _osc()
        drv.set_raw_response(":SAVE:IMAGe:DATA?", _block(b"\x89PNG..."))
        assert osc.screenshot() == b"\x89PNG..."
        assert ":SAVE:IMAGe:TYPE PNG" in _cmds(drv)
        with pytest.raises(ValueError):
            osc.screenshot("gif")

    def test_error_queue(self) -> None:
        drv = SeqDriver().queue(":SYSTem:ERRor?", '-113,"Undefined header; command cannot be '
                                'found"', '-222,"Data out of range"', '0,"No error"')
        osc, _ = _osc(drv)
        assert osc.errors() == [(-113, "Undefined header; command cannot be found"),
                                (-222, "Data out of range")]

    def test_wait_complete(self) -> None:
        drv = SeqDriver().queue("*OPC?", "0", "1")
        osc, _ = _osc(drv)
        osc.wait_complete(poll_s=0.001)
        drv.queue("*OPC?", "0")
        with pytest.raises(TimeoutError):
            osc.wait_complete(timeout_s=0.01, poll_s=0.002)


class TestWaveform:
    def test_capture_single_shot(self) -> None:
        drv = SeqDriver().queue(":TRIGger:STATus?", "WAIT", "STOP")
        drv.queue(":WAVeform:PREamble?", "0,0,3,1,1e-9,0,0,0.1,0,128")
        drv.set_raw_response(":WAVeform:DATA?", _block(bytes([128, 161, 128])))
        osc, _ = _osc(drv)
        wf = osc.capture(1, level_v=1.65, scale_v=1.0, timebase_s=1e-6, timeout_s=1)
        assert wf.volts == pytest.approx([0.0, 3.3, 0.0]) and wf.source == "CH1"
        c = _cmds(drv)
        assert c.index(":TRIGger:SWEep SINGle") < c.index(":SINGle")

    def test_math_only_normal(self) -> None:
        osc, _ = _osc()
        with pytest.raises(ValueError, match="MATH"):
            osc.get_waveform("MATH1", raw=True)

    def test_invalid_counts_as_nan(self) -> None:
        drv = SeqDriver().queue(":MEASure:ITEM? FREQuency,CHANnel1", "9.9E37")
        osc, _ = _osc(drv)
        assert math.isnan(osc.measure("frequency", 1))


# ── Bloco TESTES_PLATAFORMA/INSTRUMENTOS/osc_medidas.py ───────────────────────

BLOCO = "TESTES_PLATAFORMA/INSTRUMENTOS/osc_medidas.py:OscMedidas"


def _stats(drv: SeqDriver, code: str, src: str, media: str, cnt: str = "100") -> None:
    q = f":MEASure:STATistic:ITEM? {{}},{code},{src}"
    drv.queue(q.format("CNT"), cnt)
    for t in ("CURRent", "AVERages", "MINimum", "MAXimum", "DEViation"):
        drv.queue(q.format(t), media)


def _rodar_bloco(params: dict, drv: MockDriver | None, monkeypatch):
    from tests_builtin.plan import resolve_ref

    cls = resolve_ref(BLOCO)
    osc = RigolMSO8000(drv) if drv else None
    monkeypatch.setitem(cls._run.__globals__, "get_oscilloscope", lambda name: osc)
    return cls().configure(params, "t").run(None)


class TestBlocoOscMedidas:
    def test_parse_limites(self) -> None:
        from tests_builtin.plan import resolve_ref

        parse = resolve_ref(BLOCO)._run.__globals__["parse_limites"]
        assert parse("frequency=0.99e6..1.01e6; vpp=3.0..") == {
            "frequency": (0.99e6, 1.01e6), "vpp": (3.0, None)}
        with pytest.raises(ValueError):
            parse("potencia=1..2")

    def test_pass_and_fail_by_average(self, monkeypatch) -> None:
        from tests_builtin.base import TestStatus

        drv = SeqDriver()
        _stats(drv, "FREQuency", "CHANnel1", "1.0005E+06")
        _stats(drv, "VPP", "CHANnel1", "3.31E+00")
        drv.queue(":SYSTem:ERRor?", '0,"No error"')
        params = {"itens": "frequency, vpp", "amostras": 100,
                  "limites": "frequency=0.99e6..1.01e6; vpp=3.0..3.6"}
        r = _rodar_bloco(params, drv, monkeypatch)
        assert r.status == TestStatus.PASS, r.message
        assert r.measurements.get("osc_frequency_CH1").value == pytest.approx(1.0005e6)
        assert ":TRIGger:EDGE:LEVel 1.65" in _cmds(drv) and ":RUN" in _cmds(drv)

        r2 = _rodar_bloco({**params, "limites": "vpp=3.4..3.6"}, drv, monkeypatch)
        assert r2.status == TestStatus.FAIL

    def test_skip_without_scope_and_invalid_items(self, monkeypatch) -> None:
        from tests_builtin.base import TestStatus

        assert _rodar_bloco({}, None, monkeypatch).status == TestStatus.SKIP
        r = _rodar_bloco({"itens": "frequency, potencia"}, SeqDriver(), monkeypatch)
        assert r.status == TestStatus.FAIL and "potencia" in r.message
        r = _rodar_bloco({"itens": "delay_rr"}, SeqDriver(), monkeypatch)
        assert r.status == TestStatus.FAIL and "canal B" in r.message

    def test_incomplete_statistics_fails(self, monkeypatch) -> None:
        from tests_builtin.base import TestStatus

        drv = SeqDriver()
        _stats(drv, "VPP", "CHANnel1", "3.3", cnt="12")
        drv.queue(":SYSTem:ERRor?", '0,"No error"')
        r = _rodar_bloco({"itens": "vpp", "amostras": 100, "tempo_s": 0.5}, drv, monkeypatch)
        assert r.status == TestStatus.FAIL and "12/100" in r.message
