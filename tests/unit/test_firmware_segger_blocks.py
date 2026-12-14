"""Blocos SEGGER/SWO (parte 2) com sondas falsas sobre o alvo simulado.

Os objetos falsos imitam só a superfície do pylink/pyOCD que os blocos usam;
o comportamento real das sondas ainda precisa de validação em bancada.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from core import paths
from core.firmware.elf import FirmwareImage
from core.firmware.swo import ItmDecoder, configure_target, swo_prescaler
from sim.firmware_target import FirmwareTarget
from tests_builtin.base import TestStatus
from tests_builtin.loader import PluginLoader

ROOT = Path(__file__).resolve().parents[2]
ELF = str(ROOT / "firmware_demo" / "demo.elf")
LIB = ROOT / "TESTES_PLATAFORMA" / "FIRMWARE"


def _cls(arquivo: str, nome: str):
    return next(c for c in PluginLoader.load_classes(LIB / arquivo) if c.__name__ == nome)


def _run(arquivo, nome, tgt, **params):
    test = _cls(arquivo, nome)().configure(params)
    return test.run(SimpleNamespace(mem=tgt))


@pytest.fixture(autouse=True)
def _resultados(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "RESULTS_DIR", tmp_path)


@pytest.fixture
def image() -> FirmwareImage:
    return FirmwareImage(ELF)


@pytest.fixture
def tgt(image) -> FirmwareTarget:
    return FirmwareTarget(image)


class FakeJLink:
    product_name = "J-Trace PRO V2 Cortex-M"
    serial_number = 123456
    firmware_version = "J-Trace PRO V2 compiled Jan 1 2026"
    hardware_version = "2.00.00"
    features = ["RDI", "FlashBP", "FlashDL", "JFlash", "GDB"]
    licenses = ""

    def __init__(self, voltage_mv=3300, trace=(), channels=(0,), power=()):
        self.hardware_status = SimpleNamespace(voltage=voltage_mv)
        self._trace = list(trace)          # do mais novo ao mais antigo, como o pylink
        self._channels = list(channels)
        self._power = list(power)
        self.calls: list[str] = []

    # STRACE
    def strace_configure(self, width):
        self.calls.append(f"strace_configure({width})")

    def strace_start(self):
        self.calls.append("strace_start")

    def strace_stop(self):
        self.calls.append("strace_stop")

    def strace_read(self, n):
        return self._trace[:n]

    # Power trace
    def power_trace_get_channels(self):
        return self._channels

    def power_trace_configure(self, channels, freq, ref, always):
        self.calls.append(f"power_configure({channels},{freq})")
        return freq

    def power_trace_start(self):
        self.calls.append("power_start")

    def power_trace_stop(self):
        self.calls.append("power_stop")

    def power_trace_read(self, num_items=None):
        return [SimpleNamespace(RefValue=i, Value=v) for i, v in enumerate(self._power)]


# ── Sonda SEGGER ─────────────────────────────────────────────────────────────

def test_sonda_segger_pula_sem_jlink(tgt):
    r = _run("sonda_segger.py", "SondaSegger", tgt)
    assert r.status is TestStatus.SKIP


def test_sonda_segger_registra_e_mede_vtref(tgt):
    tgt.jlink = FakeJLink(voltage_mv=3310)
    r = _run("sonda_segger.py", "SondaSegger", tgt, licencas="JFlash")
    assert r.status is TestStatus.PASS, r.message
    m = r.measurements.get("sonda_vtref")
    assert m.value == pytest.approx(3.31) and m.within_limits
    linhas = dict(r.details["tabelas"][0]["linhas"])
    assert linhas["produto"].startswith("J-Trace PRO") and "JFlash" in linhas["recursos"]


def test_sonda_segger_reprova_vtref_e_licenca(tgt):
    tgt.jlink = FakeJLink(voltage_mv=0)
    r = _run("sonda_segger.py", "SondaSegger", tgt)
    assert r.status is TestStatus.FAIL
    tgt.jlink = FakeJLink()
    r = _run("sonda_segger.py", "SondaSegger", tgt, licencas="Ozone")
    assert r.status is TestStatus.FAIL and "Ozone" in r.message


# ── SWO ──────────────────────────────────────────────────────────────────────

def _itm(port: int, text: str) -> bytes:
    """Codifica um texto como pacotes de 1 byte da porta de estímulo."""
    return b"".join(bytes([(port << 3) | 0x01, c]) for c in text.encode())


def test_itm_decoder_portas_sync_overflow():
    dec = ItmDecoder()
    raw = b"\x00\x00\x00\x80" + _itm(0, "ok") + b"\x70" + _itm(3, "x") + \
        bytes([0x03, ord("a"), ord("b"), ord("c"), ord("d")]) + bytes([0xC0, 0x81, 0x01])
    out = dec.feed(raw)
    assert out == [(0, b"o"), (0, b"k"), (3, b"x"), (0, b"abcd")]
    assert dec.overflows == 1


def test_configure_target_escreve_tpiu_e_itm(tgt):
    assert swo_prescaler(16_000_000, 2_000_000) == 7
    configure_target(tgt, 16_000_000, 2_000_000, 0x1, True)
    assert tgt.read_mem32(0xE0040010) == 7          # TPIU_ACPR
    assert tgt.read_mem32(0xE00400F0) == 2          # TPIU_SPPR = NRZ
    assert tgt.read_mem32(0xE0000E00) == 0x1        # ITM_TER
    assert tgt.read_mem32(0xE0042004) & (1 << 5)    # DBGMCU_CR.TRACE_IOEN


class FakeSwoProbe:
    capabilities = [SimpleNamespace(name="SWO")]

    def __init__(self, chunks):
        self._chunks = list(chunks)
        self.started = None
        self.stopped = False

    def swo_start(self, baud):
        self.started = baud

    def swo_stop(self):
        self.stopped = True

    def swo_read(self):
        return self._chunks.pop(0) if self._chunks else b""


def test_console_swo_pula_sem_suporte(tgt):
    r = _run("console_swo.py", "FirmwareConsoleSwo", tgt, cpu_hz=16_000_000)
    assert r.status is TestStatus.SKIP


def test_console_swo_aprova_mensagens(tgt):
    probe = FakeSwoProbe([_itm(0, "boot ok\r\ntick 1\n"), _itm(1, "lixo\n"), _itm(0, "tick 2\n")])
    tgt.probe = probe
    r = _run("console_swo.py", "FirmwareConsoleSwo", tgt, cpu_hz=16_000_000,
             swo_hz=2_000_000, tempo_s=0.2, esperar=r"boot ok; tick \d+", proibir="erro")
    assert r.status is TestStatus.PASS, r.message
    assert probe.started == 2_000_000 and probe.stopped
    assert [s.split("] ", 1)[1] for s in r.details["console"]] == ["boot ok", "tick 1", "tick 2"]
    assert r.details["evidencias"]


def test_console_swo_reprova_proibida_e_falta(tgt):
    tgt.probe = FakeSwoProbe([_itm(0, "erro: sensor\n")])
    r = _run("console_swo.py", "FirmwareConsoleSwo", tgt, cpu_hz=16_000_000, tempo_s=0.1,
             esperar="pong", proibir="erro")
    assert r.status is TestStatus.FAIL
    assert "pong" in r.message and "erro" in r.message


def test_console_swo_exige_clock(tgt, monkeypatch):
    import core.project.config as cfg
    monkeypatch.setattr(cfg, "get_active_project", lambda: None)
    tgt.probe = FakeSwoProbe([])
    r = _run("console_swo.py", "FirmwareConsoleSwo", tgt, tempo_s=0.1)
    assert r.status is TestStatus.FAIL and "clock" in r.message


# ── Histórico por trace ──────────────────────────────────────────────────────

def _addr(image, nome):
    return next(s for s, _, n in image.functions() if n == nome)


def test_historico_trace_sequencia_de_funcoes(tgt, image):
    seq = ["main", "main", "trabalho_pesado", "trabalho_pesado", "trabalho_pesado",
           "main", "provoca_falha"]
    addrs = [_addr(image, n) + 2 * i for i, n in enumerate(seq)]
    jl = FakeJLink(trace=list(reversed(addrs)))
    tgt.jlink = jl
    r = _run("historico_trace.py", "FirmwareHistoricoTrace", tgt, elf=ELF, tempo_s=0.05,
             ate_falha=False)
    assert r.status is TestStatus.PASS, r.message
    assert jl.calls[:2] == ["strace_configure(4)", "strace_start"]
    ultimas = r.details["tabelas"][0]["linhas"]
    assert [row[1] for row in ultimas] == ["main", "trabalho_pesado", "main", "provoca_falha"]
    assert ultimas[1][2] == "3"
    assert "provoca_falha" in r.message
    assert not tgt.is_halted()                       # retomou o núcleo


def test_historico_trace_para_na_falha_e_buffer_vazio(tgt):
    tgt.jlink = FakeJLink(trace=[])
    tgt.raise_fault(cfsr=1 << 25)
    r = _run("historico_trace.py", "FirmwareHistoricoTrace", tgt, elf=ELF, tempo_s=5.0)
    assert r.status is TestStatus.FAIL and "buffer de trace" in r.message


# ── Corrente × execução ──────────────────────────────────────────────────────

def test_corrente_media_maximo_e_por_funcao(tgt, monkeypatch):
    import core.project.config as cfg
    monkeypatch.setattr(cfg, "get_active_project", lambda: None)
    tgt.pc_mix({"trabalho_pesado": 0.7, "ocioso": 0.3})
    valores = [100.0] * 500 + [300.0] * 500
    jl = FakeJLink(power=valores)
    tgt.jlink = jl
    r = _run("corrente.py", "FirmwareCorrente", tgt, elf=ELF, tempo_s=0.1, freq_hz=10_000,
             fator=0.001, unidade="mA", media_max=0.25)
    assert r.status is TestStatus.PASS, r.message
    media = r.measurements.get("fw_corrente_media")
    assert media.value == pytest.approx(0.2) and media.unit == "mA"
    assert r.measurements.get("fw_corrente_max").value == pytest.approx(0.3)
    assert "power_start" in jl.calls and "power_stop" in jl.calls
    assert r.details["graficos"][0]["series"]["corrente"][0] == pytest.approx(0.1)
    funcs = {row[0] for row in r.details["tabelas"][0]["linhas"]}
    assert funcs <= {"trabalho_pesado", "ocioso"} and funcs


def test_corrente_reprova_acima_do_limite(tgt, monkeypatch):
    import core.project.config as cfg
    monkeypatch.setattr(cfg, "get_active_project", lambda: None)
    tgt.jlink = FakeJLink(power=[500.0] * 100)
    r = _run("corrente.py", "FirmwareCorrente", tgt, elf=ELF, tempo_s=0.05,
             correlacionar=False, media_max=100.0)
    assert r.status is TestStatus.FAIL


def test_corrente_pula_com_isolador_ou_sem_canal(tgt, monkeypatch):
    import core.project.config as cfg
    monkeypatch.setattr(cfg, "get_active_project",
                        lambda: SimpleNamespace(probe={"isolador": "swd"}))
    tgt.jlink = FakeJLink(power=[1.0])
    r = _run("corrente.py", "FirmwareCorrente", tgt, elf=ELF)
    assert r.status is TestStatus.SKIP and "isolador" in r.message
    monkeypatch.setattr(cfg, "get_active_project", lambda: None)
    tgt.jlink = FakeJLink(channels=[], power=[1.0])
    r = _run("corrente.py", "FirmwareCorrente", tgt, elf=ELF)
    assert r.status is TestStatus.SKIP and "canal" in r.message


def test_blocos_segger_aparecem_na_biblioteca():
    from tests_builtin.plan import list_library
    nomes = {i.cls.__name__ for i in list_library() if i.cls.category == "Firmware"}
    assert {"SondaSegger", "FirmwareConsoleSwo", "FirmwareHistoricoTrace",
            "FirmwareCorrente"} <= nomes
