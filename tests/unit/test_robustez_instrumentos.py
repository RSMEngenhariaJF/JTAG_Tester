"""Fase 4 — robustez com instrumentos: fonte programável e gerador de funções (modelos
SCPI genéricos, simulação no MockDriver, rastreabilidade) e os blocos de
TESTES_PLATAFORMA/ROBUSTEZ (brown-out, queda de energia na gravação, bounce).

Sem hardware: instrumentos simulados (MockDriver com params["simular"]) ligados a
um alvo simulado (FirmwareTarget com o firmware_demo/demo.elf).

Execução:
    pytest tests/unit/test_robustez_instrumentos.py -v
"""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from core import paths
from core.firmware.elf import FirmwareImage
from core.instruments.config import DriverType, InstrumentConfig
from core.instruments.oscilloscope import Waveform
from core.instruments.power_supply import UnsafeSettingError
from core.instruments.registry import InstrumentRegistry
from core.instruments.robustez import (
    counter_delta,
    encode_value,
    instruments_table,
    parse_assignment,
)
from core.instruments.roles import (
    UnsupportedModelError,
    get_function_generator,
    get_power_supply,
    usage_record,
)
from core.instruments.traceability import InstrumentIdentity
from core.pal.access import PeripheralAccessLayer
from core.svd.parser import parse
from instruments.discovery import DiscoveredInstrument
from instruments.drivers.mock_driver import MockDriver
from instruments.drivers.mock_sim import FunctionGenSim, PowerSupplySim
from instruments.models import find_model
from instruments.models.scpi_fonte import RigolDP800, ScpiPowerSupply
from instruments.models.scpi_gerador import RigolDG, ScpiFunctionGenerator
from sim.firmware_target import FirmwareTarget
from tests_builtin.base import TestStatus
from tests_builtin.loader import PluginLoader

ROOT = Path(__file__).resolve().parents[2]
ELF = str(ROOT / "firmware_demo" / "demo.elf")
LIB = ROOT / "TESTES_PLATAFORMA" / "ROBUSTEZ"
SVD = ROOT / "devices" / "stm32f446" / "STM32F446.svd"

RCC_CSR = 0x40023874                       # STM32F4: RCC base 0x40023800 + 0x74
RMVF, BORRSTF, PADRSTF, PORRSTF = 1 << 24, 1 << 25, 1 << 26, 1 << 27
_FLAGS = 0xFE000000


@pytest.fixture(scope="module")
def image() -> FirmwareImage:
    return FirmwareImage(ELF)


@pytest.fixture(scope="module")
def svd():
    return parse(SVD)


@pytest.fixture(autouse=True)
def _ambiente(tmp_path, monkeypatch):
    import core.project.config as cfg
    monkeypatch.setattr(paths, "RESULTS_DIR", tmp_path)
    monkeypatch.setattr(cfg, "get_active_project", lambda: None)
    InstrumentRegistry._instance = None
    yield
    InstrumentRegistry._instance = None


def _conectar(nome: str, **params) -> MockDriver:
    reg = InstrumentRegistry.instance()
    reg.add_config(InstrumentConfig(nome, DriverType.MOCK, "mock://", params=params))
    reg.connect(nome)
    drv = reg.get(nome)
    assert isinstance(drv, MockDriver)
    return drv


def _bloco(arquivo: str):
    return PluginLoader.load_classes(LIB / arquivo)[0]


def _run(arquivo: str, pal, **params):
    return _bloco(arquivo)().configure({"elf": ELF, **params}).run(pal)


def _mock(**params) -> MockDriver:
    return MockDriver(InstrumentConfig("x", DriverType.MOCK, "mock://", params=params))


# ── Alvos simulados ──────────────────────────────────────────────────────────

class AlvoAlimentado:
    """Firmware alimentado pela fonte simulada: abaixo de ``v_bor`` o contador para
    (brown-out) e abaixo de ``v_link`` a sonda deixa de responder. Ao voltar acima
    de ``v_bor`` o firmware reinicia (contador do zero, BORRSTF + PADRSTF)."""

    def __init__(self, image, fonte: PowerSupplySim, v_bor=2.0, v_link=1.8, taxa=20_000.0,
                 contador="g_ticks") -> None:
        self.tgt = FirmwareTarget(image)
        self.addr = image.variable(contador).address & ~3
        self.v_bor, self.v_link, self.taxa = v_bor, v_link, taxa
        self.v = 0.0
        self.vivo = False
        self.ligou = False
        self.base, self.t0 = 0, time.perf_counter()
        fonte.listeners.append(self._fonte)
        self._fonte(fonte)

    def _valor(self) -> int:
        if not self.vivo:
            return self.base
        return self.base + int((time.perf_counter() - self.t0) * self.taxa)

    def _fonte(self, fonte: PowerSupplySim) -> None:
        v = fonte.output_voltage(1)
        if self.vivo and v < self.v_bor:
            self.base, self.vivo = self._valor(), False
        elif not self.vivo and v >= self.v_bor:
            self.base, self.t0, self.vivo = 0, time.perf_counter(), True
            self.tgt.mem[RCC_CSR] = self.tgt.mem.get(RCC_CSR, 0) | (
                BORRSTF | PADRSTF if self.ligou else PORRSTF | PADRSTF)
            self.ligou = True
        self.v = v

    def _link(self) -> None:
        if self.v < self.v_link:
            raise ConnectionError("sonda sem resposta (alvo sem alimentação)")

    def read_mem32(self, addr: int) -> int:
        self._link()
        if addr & ~3 == self.addr:
            return self._valor() & 0xFFFFFFFF
        return self.tgt.read_mem32(addr)

    def write_mem32(self, addr: int, value: int) -> None:
        self._link()
        if addr == RCC_CSR and value & RMVF:
            self.tgt.mem[RCC_CSR] = value & ~(_FLAGS | RMVF)
            return
        self.tgt.write_mem32(addr, value)


class AlvoOta:
    """Firmware com rotina de gravação disparada por ``g_cmd = 1``.

    A gravação dura ``janela_ms`` a partir do disparo; um corte de energia dentro
    dela tem o efeito ``modo``: "robusto" (nada), "corrompe" (flag de integridade
    g_chamadas vai a 0) ou "brick" (não volta: g_ready fica 0). Boot (g_ready = 1)
    ``boot_s`` depois de religar. Sem energia, a sonda não responde.
    """

    def __init__(self, image, fonte: PowerSupplySim, modo="robusto", janela_ms=(30, 150),
                 boot_s=0.03) -> None:
        self.tgt = FirmwareTarget(image)
        self.img = image
        self.modo, self.janela, self.boot_s = modo, janela_ms, boot_s
        self.ready = image.variable("g_ready").address & ~3
        self.cmd = image.variable("g_cmd").address & ~3
        self.prog = image.variable("g_loops").address & ~3
        self.tgt.poke("g_chamadas", 1)                       # "CRC ok"
        self.ligado = False
        self.t_on = 0.0
        self.t_cmd: float | None = None
        self.bricked = False
        self.cortes: list[float] = []
        fonte.listeners.append(self._fonte)
        self._fonte(fonte)

    def _fonte(self, fonte: PowerSupplySim) -> None:
        ligado = fonte.output_voltage(1) >= 2.5
        if self.ligado and not ligado:                      # corte
            if self.t_cmd is not None:
                dt = (time.perf_counter() - self.t_cmd) * 1000
                self.cortes.append(dt)
                if self.janela[0] <= dt <= self.janela[1]:
                    if self.modo == "corrompe":
                        self.tgt.poke("g_chamadas", 0)
                    elif self.modo == "brick":
                        self.bricked = True
            self.t_cmd = None
        elif ligado and not self.ligado:
            self.t_on = time.perf_counter()
        self.ligado = ligado

    def read_mem32(self, addr: int) -> int:
        if not self.ligado:
            raise ConnectionError("sem alimentação")
        if addr & ~3 == self.ready:
            pronto = not self.bricked and time.perf_counter() - self.t_on >= self.boot_s
            sh = (self.img.variable("g_ready").address & 3) * 8
            return (self.tgt.read_mem32(addr) & ~(0xFF << sh)) | (int(pronto) << sh)
        if addr & ~3 == self.prog and self.t_cmd is not None:
            return int((time.perf_counter() - self.t_cmd) * 1000)
        return self.tgt.read_mem32(addr)

    def write_mem32(self, addr: int, value: int) -> None:
        if not self.ligado:
            raise ConnectionError("sem alimentação")
        if addr == self.cmd and value == 1:
            self.t_cmd = time.perf_counter()
        self.tgt.write_mem32(addr, value)


class AlvoBotao:
    """Contador g_pendsv incrementado pelas rajadas do gerador simulado: com
    debounce, +1 por rajada; sem debounce, +N (uma por borda de subida)."""

    def __init__(self, image, gerador: FunctionGenSim, debounce=True) -> None:
        self.tgt = FirmwareTarget(image)
        self.debounce = debounce
        self.vistas = 0
        self.tgt.poke("g_pendsv", 1000)
        gerador.listeners.append(self._gerador)

    def _gerador(self, g: FunctionGenSim) -> None:
        for _, ciclos, _estado in g.bursts[self.vistas:]:
            atual = self.tgt.read_mem32(self.tgt.image.variable("g_pendsv").address)
            self.tgt.poke("g_pendsv", atual + (1 if self.debounce else ciclos))
        self.vistas = len(g.bursts)

    def read_mem32(self, addr: int) -> int:
        return self.tgt.read_mem32(addr)

    def write_mem32(self, addr: int, value: int) -> None:
        self.tgt.write_mem32(addr, value)


# ── Modelos SCPI ─────────────────────────────────────────────────────────────

class TestModelos:
    def test_fonte_generica_comandos(self) -> None:
        drv = _mock()
        f = ScpiPowerSupply(drv)
        f.set_current_limit(0.25, 2)
        f.set_voltage(3.3, 2)
        f.output(True, 2)
        f.measure_voltage(2)
        f.set_voltage(5.0)                                   # sem canal: não seleciona
        assert [c for c, _ in drv.log] == [
            "INST:NSEL 2", "CURR 0.2500", "INST:NSEL 2", "VOLT 3.3000", "INST:NSEL 2",
            "OUTP ON", "INST:NSEL 2", "MEAS:VOLT?", "VOLT 5.0000"]

    def test_rigol_dp800_canal_e_saida(self) -> None:
        drv = _mock()
        f = RigolDP800(drv)
        f.set_voltage(1.8, 3)
        f.output(False, 3)
        assert [c for c, _ in drv.log] == [":INST CH3", "VOLT 1.8000", ":OUTP CH3,OFF"]

    def test_trava_de_tensao_e_canal(self) -> None:
        drv = _mock()
        f = ScpiPowerSupply(drv)
        f.v_limit = 3.6
        with pytest.raises(UnsafeSettingError):
            f.set_voltage(3.7, 1)
        with pytest.raises(UnsafeSettingError):
            f.set_voltage(-1.0)
        with pytest.raises(ValueError):
            f.set_voltage(1.0, 4)
        assert drv.log == []                                 # nada chegou ao instrumento

    def test_gerador_generico_rajada(self) -> None:
        drv = _mock()
        g = ScpiFunctionGenerator(drv)
        g.set_high_z(1)
        g.set_square(10e3, 3.3, 1.65, 1)
        g.set_burst(20, 1)
        g.output(True, 1)
        g.trigger(1)
        assert [c for c, _ in drv.log] == [
            "OUTP1:LOAD INF", "SOUR1:FUNC SQU", "SOUR1:FREQ 10000", "SOUR1:VOLT 3.3",
            "SOUR1:VOLT:OFFS 1.65", "SOUR1:FUNC:SQU:DCYC 50", "TRIG1:SOUR BUS",
            "SOUR1:BURS:MODE TRIG", "SOUR1:BURS:NCYC 20", "SOUR1:BURS:STAT ON", "OUTP1 ON",
            "TRIG1"]

    def test_gerador_rigol_e_validacoes(self) -> None:
        drv = _mock()
        g = RigolDG(drv)
        g.set_high_z(2)
        g.set_pulse(1e3, 5e-6, 3.3, 1.65, 2)
        g.set_burst(3, 2)
        g.trigger(2)
        cmds = [c for c, _ in drv.log]
        assert cmds[0] == ":OUTP2:IMP INF"
        assert ":SOUR2:PULS:WIDT 5e-06" in cmds
        assert cmds[-2:] == [":SOUR2:BURS:STAT ON", ":SOUR2:BURS:TRIG"]
        with pytest.raises(ValueError):
            g.set_pulse(1e3, 2e-3, 3.3)                      # largura > período
        with pytest.raises(ValueError):
            g.set_burst(0)
        with pytest.raises(ValueError):
            g.output(True, 3)


class TestSelecaoDeModelo:
    def test_especificos_pelo_idn(self) -> None:
        ident = InstrumentIdentity.parse
        assert find_model("power_supply", ident("RIGOL TECHNOLOGIES,DP832,DP8A1,00.01")).key \
            == "rigol_dp800"
        assert find_model("power_supply", ident("Keysight Technologies,E36313A,MY1,2.0")).key \
            == "keysight_e36xx"
        assert find_model("function_generator", ident("Keysight Technologies,33522B,MY1,4")
                          ).key == "keysight_33500"
        assert find_model("function_generator", ident("Rigol Technologies,DG1062Z,DG1,1")
                          ).key == "rigol_dg"

    def test_generico_quando_nada_casa(self) -> None:
        ident = InstrumentIdentity.parse("ACME,PS-100,1,1")
        assert find_model("power_supply", ident).key == "fonte_scpi"
        assert find_model("function_generator", None).key == "gerador_scpi"
        assert find_model("power_supply", ident, allow_generic=False) is None
        assert find_model("oscilloscope", ident) is None     # osciloscópio não tem genérico

    def test_osciloscopio_conhecido_nao_vira_fonte(self) -> None:
        _conectar("fonte", responses={"*IDN?": "RIGOL TECHNOLOGIES,MSO8104,MS8A1,00.01"})
        with pytest.raises(UnsupportedModelError):
            get_power_supply("fonte")

    def test_roles_e_rastreabilidade(self) -> None:
        _conectar("fonte", simular="fonte", asset_id="PAT-7", calibration_due="2099-01-01")
        _conectar("gerador", simular="gerador")
        fonte = get_power_supply("fonte")
        assert isinstance(fonte, ScpiPowerSupply)
        assert isinstance(get_function_generator("gerador"), ScpiFunctionGenerator)
        assert get_power_supply("nada") is None
        rec = usage_record("fonte", fonte, "fonte")
        assert rec["model"] == "FONTE-SIM" and rec["serial"] == "SIM0001"
        assert rec["asset_id"] == "PAT-7" and rec["calibration"] == "válida"
        assert rec["implementacao"] == "fonte_scpi (SCPI genérico)"
        assert rec["validado_em_bancada"] == "não"
        t = instruments_table([rec])
        assert t["linhas"][0][:4] == ["fonte", "fonte", "MOCK FONTE-SIM", "SIM0001"]

    def test_descoberta_sugere_fonte_e_gerador(self) -> None:
        assert DiscoveredInstrument("a", "RIGOL TECHNOLOGIES,DP832,1,1").suggested_name() \
            == "fonte"
        assert DiscoveredInstrument("b", "Keysight Technologies,33522B,1,1").suggested_name() \
            == "gerador"
        assert DiscoveredInstrument("c", "ACME,PS-100,1,1").suggested_name() == "ps_100"


class TestSimulacao:
    def test_fonte_simulada(self) -> None:
        drv = _mock(simular="fonte")
        f = ScpiPowerSupply(drv)
        f.set_current_limit(0.01, 1)                         # 100 Ω: limita em 1 V
        f.set_voltage(3.3, 1)
        assert f.measure_voltage(1) == 0.0                   # saída desligada
        f.output(True, 1)
        assert f.measure_voltage(1) == pytest.approx(1.0)
        assert f.errors() == []
        assert drv.identify() == PowerSupplySim.idn

    def test_gerador_simulado_niveis(self) -> None:
        drv = _mock(simular="gerador")
        g = ScpiFunctionGenerator(drv)
        g.set_square(1e3, 3.3, 1.65)
        assert drv.sim.levels(1) == pytest.approx((0.0, 6.6))   # 50 Ω suposto: dobra
        g.set_high_z(1)
        assert drv.sim.levels(1) == pytest.approx((0.0, 3.3))
        g.trigger(1)
        assert drv.sim.bursts == []                          # sem saída/rajada: nada
        g.set_burst(4)
        g.output(True)
        g.trigger(1)
        assert [(c, n) for c, n, _ in drv.sim.bursts] == [(1, 4)]


class TestAuxiliares:
    def test_atribuicao_e_codificacao(self, image) -> None:
        from core.firmware.expr import locate

        assert parse_assignment("g_cmd = 0x10") == ("g_cmd", 16)
        assert parse_assignment(" g_temp_c=2.5 ") == ("g_temp_c", 2.5)
        with pytest.raises(ValueError):
            parse_assignment("g_cmd == 1")
        assert encode_value(locate(image, "g_cmd"), 1) == b"\x01\x00\x00\x00"
        assert encode_value(locate(image, "g_hist[0]"), -2) == b"\xfe\xff"
        with pytest.raises(ValueError):
            encode_value(locate(image, "g_ready"), 300)
        assert counter_delta(0xFFFFFFF0, 0x10, 32) == 0x20


# ── Bloco: brown-out ─────────────────────────────────────────────────────────

def _brownout(image, svd, **kw):
    drv = _conectar("fonte", simular="fonte")
    alvo = AlvoAlimentado(image, drv.sim)
    params = {"v_nominal": 3.3, "v_min": 1.7, "passo_v": 0.1, "tempo_passo_s": 0.02,
              "tempo_retorno_s": 0.0, "parar_na_falha": False, **kw}
    r = _run("brownout.py", PeripheralAccessLayer(alvo, svd), **params)
    return r, drv, alvo


class TestBrownout:
    def test_varredura_completa(self, image, svd) -> None:
        r, drv, _ = _brownout(image, svd, v_min_exigido=2.0)
        assert r.status == TestStatus.PASS, r.message
        assert "operou até 2.000 V" in r.message
        assert "em 1.900 V: parado" in r.message
        assert "BORRSTF" in r.message and "recuperou" in r.message
        assert r.measurements.get("brownout_v_min_operacao").value == pytest.approx(2.0)
        tab = r.details["tabelas"][0]["linhas"]
        sit = {row[0]: row[7] for row in tab}
        assert sit["3.300"] == "operando" and sit["2.000"] == "operando"
        assert sit["1.900"] == "parado" and sit["1.700"] == "link perdido"
        assert len(tab) == 17
        assert drv.sim.ch[1].v_set == pytest.approx(3.3) and drv.sim.ch[1].on
        assert drv.sim.ch[1].i_lim == pytest.approx(0.3)
        flags = r.details["tabelas"][1]["linhas"]
        assert any("BORRSTF" in f[0] for f in flags)
        assert not any("PORRSTF" in f[0] for f in flags)     # zeradas por RMVF antes
        g = r.details["graficos"][0]
        assert g["x"][0] == 3.3 and g["series"]
        inst = r.details["tabelas"][-1]
        assert inst["linhas"][0][0] == "fonte" and r.details["instrumentos"][0]["serial"]
        assert r.details["evidencias"]

    def test_reprova_acima_da_tensao_exigida(self, image, svd) -> None:
        r, _, _ = _brownout(image, svd, v_min_exigido=1.95, v_min=1.9)
        assert r.status == TestStatus.FAIL
        assert "não operou corretamente até 1.95 V" in r.message
        sit = {row[0]: row[7] for row in r.details["tabelas"][0]["linhas"]}
        assert sit["1.950"] == "parado"                      # a tensão exigida entra na grade

    def test_para_na_primeira_falha(self, image, svd) -> None:
        r, drv, _ = _brownout(image, svd, parar_na_falha=True)
        assert r.status == TestStatus.PASS
        assert len(r.details["tabelas"][0]["linhas"]) == 15  # 3.3 .. 1.9
        assert drv.sim.ch[1].v_set == pytest.approx(3.3)

    def test_recusa_nominal_acima_do_seguro(self, image, svd) -> None:
        drv = _conectar("fonte", simular="fonte")
        alvo = AlvoAlimentado(image, drv.sim)
        r = _run("brownout.py", PeripheralAccessLayer(alvo, svd), v_nominal=5.0,
                 v_max_seguro=3.6)
        assert r.status == TestStatus.FAIL and "recusado" in r.message
        assert drv.log == []

    def test_sem_fonte_pula(self, image, svd) -> None:
        r = _run("brownout.py", SimpleNamespace(mem=FirmwareTarget(image)))
        assert r.status == TestStatus.SKIP
        assert "Fonte programável 'fonte' não conectada" in r.message

    def test_restaura_nominal_mesmo_com_erro(self, image, svd) -> None:
        drv = _conectar("fonte", simular="fonte")
        alvo = AlvoAlimentado(image, drv.sim)
        original = drv.sim.write
        falhou = []

        def write(cmd: str) -> None:
            if cmd.startswith("VOLT 2.5") and not falhou:
                falhou.append(cmd)
                raise RuntimeError("falha de comunicação com a fonte")
            original(cmd)

        drv.sim.write = write
        r = _run("brownout.py", PeripheralAccessLayer(alvo, svd), tempo_passo_s=0.01,
                 v_min=1.7, passo_v=0.1, parar_na_falha=False)
        assert r.status == TestStatus.ERROR and "falha de comunicação" in r.message
        assert falhou
        assert drv.sim.ch[1].v_set == pytest.approx(3.3) and drv.sim.ch[1].on


# ── Bloco: queda de energia durante gravação ─────────────────────────────────

def _queda(image, modo, **kw):
    drv = _conectar("fonte", simular="fonte")
    alvo = AlvoOta(image, drv.sim, modo=modo)
    params = {"gatilho": "g_cmd = 1", "atrasos_ms": "0, 80, 300", "t_off_ms": 20,
              "boot_ok": "g_ready == 1", "regra": "g_chamadas == 1", "progresso": "g_loops",
              "tempo_boot_s": 0.5, **kw}
    r = _run("queda_energia_gravacao.py", SimpleNamespace(mem=alvo), **params)
    return r, drv, alvo


class TestQuedaGravacao:
    def test_firmware_robusto(self, image) -> None:
        r, drv, alvo = _queda(image, "robusto")
        assert r.status == TestStatus.PASS, r.message
        linhas = r.details["tabelas"][0]["linhas"]
        assert [row[0] for row in linhas] == ["0", "80", "300"]
        assert all(row[5] == "PASS" and row[6] == "íntegro" for row in linhas)
        assert len(alvo.cortes) == 3 and alvo.cortes[1] >= 30
        assert drv.sim.ch[1].on and drv.sim.ch[1].v_set == pytest.approx(3.3)
        assert r.measurements.get("queda_tentativas_com_falha").value == 0
        assert r.details["tabelas"][-1]["titulo"].startswith("Instrumentos usados")

    def test_corrompe_reprova(self, image) -> None:
        r, _, _ = _queda(image, "corrompe")
        assert r.status == TestStatus.FAIL
        linhas = {row[0]: row for row in r.details["tabelas"][0]["linhas"]}
        assert linhas["0"][5] == "PASS"
        assert linhas["80"][6] == "regra de integridade falsa"
        assert "g_chamadas = 0" in linhas["80"][7]

    def test_brick_interrompe_e_religa(self, image) -> None:
        r, drv, _ = _queda(image, "brick")
        assert r.status == TestStatus.FAIL and "sem boot" in r.message
        linhas = r.details["tabelas"][0]["linhas"]
        assert len(linhas) == 2 and linhas[1][6].startswith("sem boot")
        assert drv.sim.ch[1].on and drv.sim.ch[1].v_set == pytest.approx(3.3)

    def test_so_regra_sem_boot_ok(self, image) -> None:
        r, _, _ = _queda(image, "robusto", boot_ok="", atrasos_ms="0")
        assert r.status == TestStatus.PASS, r.message

    def test_validacoes(self, image) -> None:
        r, _, _ = _queda(image, "robusto", boot_ok="", regra="")
        assert r.status == TestStatus.FAIL and "boot ok" in r.message
        r, _, _ = _queda(image, "robusto", gatilho="g_cmd")
        assert r.status == TestStatus.FAIL and "disparo inválido" in r.message

    def test_sem_fonte_pula(self, image) -> None:
        r = _run("queda_energia_gravacao.py", SimpleNamespace(mem=FirmwareTarget(image)),
                 gatilho="g_cmd = 1")
        assert r.status == TestStatus.SKIP and "não conectada" in r.message


# ── Bloco: bounce em entrada ─────────────────────────────────────────────────

def _bounce(image, debounce=True, **kw):
    drv = _conectar("gerador", simular="gerador")
    alvo = AlvoBotao(image, drv.sim, debounce=debounce)
    params = {"contador": "g_pendsv", "pulsos": 10, "frequencia_hz": 10_000.0,
              "rajadas": 3, "espera_ms": 5, **kw}
    r = _run("bounce_entrada.py", SimpleNamespace(mem=alvo), **params)
    return r, drv


class _OscFalso:
    """Osciloscópio de mentira: devolve uma rajada de 10 ciclos quadrados."""

    def __init__(self) -> None:
        self.armado = False
        self.model_entry = None

    def set_timebase(self, scale_s, offset_s=0.0) -> None:
        pass

    def set_edge_trigger(self, ch, level_v, slope="rising", sweep="single") -> None:
        pass

    def single(self) -> None:
        self.armado = True

    def acquire_single(self, timeout_s=5.0, poll_s=0.05, arm=True) -> None:
        assert self.armado

    def get_waveform(self, ch, *, raw=False) -> Waveform:
        volts = ([0.0] * 5 + [3.3] * 5) * 10 + [0.0] * 5
        return Waveform(volts, dt=5e-6)


class TestBounce:
    def test_com_debounce_aprova(self, image) -> None:
        r, drv = _bounce(image)
        assert r.status == TestStatus.PASS, r.message
        assert [row[3] for row in r.details["tabelas"][0]["linhas"]] == ["1", "1", "1"]
        assert len(drv.sim.bursts) == 3 and drv.sim.bursts[0][1] == 10
        assert drv.sim.levels(1) == pytest.approx((0.0, 3.3))   # alta impedância
        assert not drv.sim.ch[1].out and not drv.sim.ch[1].burst  # desligado no fim
        assert r.measurements.get("bounce_eventos_max").value == 1

    def test_sem_debounce_reprova(self, image) -> None:
        r, _ = _bounce(image, debounce=False)
        assert r.status == TestStatus.FAIL and "a mais" in r.message
        assert r.measurements.get("bounce_eventos_max").value == 10

    def test_sem_debounce_esperado(self, image) -> None:
        r, _ = _bounce(image, debounce=False, eventos_esperados=10, max_eventos=10,
                       forma="pulso", largura_us=5.0)
        assert r.status == TestStatus.PASS, r.message

    def test_recusa_nivel_acima_da_entrada(self, image) -> None:
        r, drv = _bounce(image, nivel_alto_v=5.0, v_max_entrada=3.6)
        assert r.status == TestStatus.FAIL and "recusado" in r.message
        assert drv.log == []

    def test_sem_gerador_pula(self, image) -> None:
        r = _run("bounce_entrada.py", SimpleNamespace(mem=FirmwareTarget(image)),
                 contador="g_pendsv")
        assert r.status == TestStatus.SKIP and "Gerador de funções" in r.message

    def test_osciloscopio_ausente_so_anota(self, image) -> None:
        r, _ = _bounce(image, osciloscopio="osc")
        assert r.status == TestStatus.PASS
        notas = next(t for t in r.details["tabelas"] if t["titulo"] == "Observações")
        assert "não conectado" in notas["linhas"][0][0]

    def test_captura_no_osciloscopio(self, image, monkeypatch) -> None:
        cls = _bloco("bounce_entrada.py")
        osc = _OscFalso()
        monkeypatch.setitem(cls._run.__globals__, "get_oscilloscope", lambda nome: osc)
        drv = _conectar("gerador", simular="gerador")
        alvo = AlvoBotao(image, drv.sim)
        r = cls().configure({"elf": ELF, "contador": "g_pendsv", "pulsos": 10, "rajadas": 2,
                             "espera_ms": 5, "osciloscopio": "osc"}).run(
            SimpleNamespace(mem=alvo))
        assert r.status == TestStatus.PASS, r.message
        cap = next(t for t in r.details["tabelas"] if t["titulo"].startswith("Captura"))
        assert cap["linhas"][0] == ["bordas vistas", "20"]
        assert r.details["evidencias"]
