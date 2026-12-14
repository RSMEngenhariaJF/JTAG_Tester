"""Blocos de TESTES_PLATAFORMA/FIRMWARE contra o alvo simulado (firmware_demo)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from core import paths
from core.firmware.elf import FirmwareImage
from sim.firmware_target import FirmwareTarget
from tests_builtin.base import TestStatus
from tests_builtin.loader import PluginLoader

ROOT = Path(__file__).resolve().parents[2]
ELF = str(ROOT / "firmware_demo" / "demo.elf")
LIB = ROOT / "TESTES_PLATAFORMA" / "FIRMWARE"


def _cls(arquivo: str, nome: str):
    return next(c for c in PluginLoader.load_classes(LIB / arquivo) if c.__name__ == nome)


@pytest.fixture(autouse=True)
def _resultados(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "RESULTS_DIR", tmp_path)


@pytest.fixture
def tgt() -> FirmwareTarget:
    return FirmwareTarget(FirmwareImage(ELF))


def _run(arquivo, nome, tgt, **params):
    test = _cls(arquivo, nome)().configure({"elf": ELF, **params})
    return test.run(SimpleNamespace(mem=tgt))


def test_todos_os_blocos_carregam():
    from tests_builtin.plan import list_library
    nomes = {i.cls.__name__ for i in list_library() if i.cls.category == "Firmware"}
    assert {"FirmwareIdentidade", "FirmwareEstado", "FirmwareVariaveis", "FirmwareConsoleRtt",
            "FirmwarePerfil", "FirmwareTempoInicializacao", "FirmwareTaxaContadores",
            "FirmwareUsoPilha"} <= nomes


# ── Identidade ───────────────────────────────────────────────────────────────

def test_identidade_aprova_e_registra(tgt):
    r = _run("identidade.py", "FirmwareIdentidade", tgt, versao="g_fw_version",
             versao_esperada="demo-1.0.0")
    assert r.status is TestStatus.PASS, r.message
    fw = r.details["firmware"]
    assert fw["versao"] == "demo-1.0.0" and fw["flash_confere"].startswith("sim")


def test_identidade_reprova_flash_alterada(tgt):
    tgt.mem[0x08000200] ^= 1
    r = _run("identidade.py", "FirmwareIdentidade", tgt)
    assert r.status is TestStatus.FAIL and "0x08000200" in r.message


def test_identidade_reprova_versao(tgt):
    r = _run("identidade.py", "FirmwareIdentidade", tgt, versao="g_fw_version",
             versao_esperada="2.0")
    assert r.status is TestStatus.FAIL and "versão" in r.message


def test_sem_elf_orienta(tgt, monkeypatch):
    monkeypatch.setattr("core.project.config.get_active_project", lambda: None)
    test = _cls("identidade.py", "FirmwareIdentidade")().configure({})
    r = test.run(SimpleNamespace(mem=tgt))
    assert r.status is TestStatus.FAIL and "Firmware do projeto" in r.message


# ── Estado ───────────────────────────────────────────────────────────────────

def test_estado_rodando(tgt):
    tgt.pc_mix({"ocioso": 0.6, "main": 0.4})
    r = _run("estado.py", "FirmwareEstado", tgt)
    assert r.status is TestStatus.PASS, r.message
    assert "rodando" in r.message


def test_estado_hardfault_aponta_linha(tgt):
    tgt.raise_fault(cfsr=1 << 25)
    tgt.pc_mix({"HardFault_Handler": 1.0})
    r = _run("estado.py", "FirmwareEstado", tgt)
    assert r.status is TestStatus.FAIL
    assert "HardFault causada em provoca_falha" in r.message and "DIVBYZERO" in r.message
    titulos = [t["titulo"] for t in r.details["tabelas"]]
    assert any(t.startswith("Pilha da exceção") for t in titulos)


def test_estado_trap_ubsan(tgt):
    """udf #255 (UBSan em modo trap) no PC empilhado: o veredito explica a causa."""
    tgt.raise_fault(cfsr=1 << 16)                          # UNDEFINSTR
    pc_f = tgt.image.symbol("provoca_falha").address + 4
    tgt._put_bytes(pc_f & ~1, (0xDEFF).to_bytes(2, "little"))
    tgt.pc_mix({"HardFault_Handler": 1.0})
    r = _run("estado.py", "FirmwareEstado", tgt)
    assert r.status is TestStatus.FAIL
    assert "UNDEFINSTR" in r.message and "UBSan" in r.message


def test_estado_so_registrar(tgt):
    tgt.raise_fault(cfsr=1 << 25)
    r = _run("estado.py", "FirmwareEstado", tgt, esperado="sempre (só registrar)")
    assert r.status is TestStatus.PASS


# ── Variáveis ────────────────────────────────────────────────────────────────

def test_variaveis_leitura_unica_com_limites(tgt):
    r = _run("variaveis.py", "FirmwareVariaveis", tgt,
             variaveis="g_temp_c = 20..30 °C; g_sensor.raw[3] = ..500; g_sensor")
    assert r.status is TestStatus.PASS, r.message
    nomes = [m.name for m in r.measurements]
    assert nomes == ["fw_g_temp_c", "fw_g_sensor.raw[3]"]
    assert r.measurements.get("fw_g_temp_c").unit == "°C"
    assert any("struct sensor" in t["titulo"] for t in r.details["tabelas"])


def test_variaveis_fora_do_limite(tgt):
    r = _run("variaveis.py", "FirmwareVariaveis", tgt, variaveis="g_sensor.raw[0] = 150..")
    assert r.status is TestStatus.FAIL


def test_variaveis_serie_gera_csv_e_grafico(tgt, tmp_path):
    tgt.counter("g_loops", rate_hz=1000)
    r = _run("variaveis.py", "FirmwareVariaveis", tgt, variaveis="g_loops", amostras=5,
             intervalo_ms=0)
    assert r.status is TestStatus.PASS, r.message
    assert r.details["graficos"][0]["series"]["g_loops"]
    arq, sha, _ = r.details["evidencias"][0]
    assert Path(arq).name == "amostras.csv" and len(sha) == 64
    assert list(tmp_path.rglob("amostras.csv"))


def test_variaveis_limite_em_struct_reprova(tgt):
    r = _run("variaveis.py", "FirmwareVariaveis", tgt, variaveis="g_sensor = 1..2")
    assert r.status is TestStatus.FAIL and "escalar" in r.message


# ── Console RTT ──────────────────────────────────────────────────────────────

def test_console_rtt(tgt):
    tgt.rtt_write("boot ok demo-1.0.0\ntick 1000\n")
    r = _run("console_rtt.py", "FirmwareConsoleRtt", tgt, tempo_s=0.2,
             esperar=r"boot ok; tick \d+", proibir="erro", comando="ping")
    assert r.status is TestStatus.PASS, r.message
    assert tgt.rtt_received() == b"ping\n"
    assert any("boot ok" in s for s in r.details["console"])


def test_console_rtt_falta_e_proibida(tgt):
    tgt.rtt_write("erro: sensor\n")
    r = _run("console_rtt.py", "FirmwareConsoleRtt", tgt, tempo_s=0.1, esperar="boot ok",
             proibir="erro")
    assert r.status is TestStatus.FAIL
    assert "faltaram: boot ok" in r.message and "proibidas: erro" in r.message


# ── Perfil ───────────────────────────────────────────────────────────────────

def test_perfil_carga(tgt):
    tgt.pc_mix({"ocioso": 0.4, "trabalho_pesado": 0.4, "trabalho_leve": 0.2})
    r = _run("perfil.py", "FirmwarePerfil", tgt, amostras=1000, carga_max=70.0)
    assert r.status is TestStatus.PASS, r.message
    assert r.measurements.get("fw_carga_cpu").value == pytest.approx(60.0)
    assert r.details["graficos"][0]["tipo"] == "barras"


def test_perfil_carga_acima(tgt):
    tgt.pc_mix({"ocioso": 0.1, "trabalho_pesado": 0.9})
    r = _run("perfil.py", "FirmwarePerfil", tgt, amostras=500, carga_max=70.0)
    assert r.status is TestStatus.FAIL


def test_perfil_sem_pcsr_pula(tgt):
    t = FirmwareTarget(FirmwareImage(ELF), pcsr=False)
    r = _run("perfil.py", "FirmwarePerfil", t, amostras=100)
    assert r.status is TestStatus.SKIP


# ── Desempenho ───────────────────────────────────────────────────────────────

def test_tempo_de_inicializacao(tgt):
    tgt.ready_after(0.05)
    r = _run("inicializacao.py", "FirmwareTempoInicializacao", tgt, limite_ms=500.0)
    assert r.status is TestStatus.PASS, r.message
    assert 45 <= r.measurements.get("fw_tempo_inicializacao").value < 300


def test_tempo_de_inicializacao_nunca_fica_pronto(tgt):
    tgt.ready_after(99)
    r = _run("inicializacao.py", "FirmwareTempoInicializacao", tgt, espera_s=0.2)
    assert r.status is TestStatus.FAIL


def test_taxa_de_contadores(tgt):
    tgt.counter("g_ticks", rate_hz=1000)
    tgt.counter("g_loops", rate_hz=250, start=0xFFFFFFF0)        # dá a volta na janela
    r = _run("taxa.py", "FirmwareTaxaContadores", tgt, janela_s=0.2,
             contadores="g_ticks = 900..1100; g_loops = 200..300")
    assert r.status is TestStatus.PASS, r.message


# ── Pilha ────────────────────────────────────────────────────────────────────

def test_uso_de_pilha(tgt):
    tgt.uses_stack(0x600)
    r = _run("pilha.py", "FirmwareUsoPilha", tgt, tempo_s=0.1, limite_pct=50.0)
    assert r.status is TestStatus.PASS, r.message
    assert r.measurements.get("fw_pilha_uso").value == pytest.approx(37.5)


def test_pilha_estourada(tgt):
    tgt.uses_stack(0x1000)
    r = _run("pilha.py", "FirmwareUsoPilha", tgt, tempo_s=0.1)
    assert r.status is TestStatus.FAIL and "estouro" in r.message


def test_pilha_sem_reset_and_halt_pula(tgt):
    mem = SimpleNamespace(read_mem32=tgt.read_mem32, write_mem32=tgt.write_mem32)
    r = _cls("pilha.py", "FirmwareUsoPilha")().configure({"elf": ELF}).run(
        SimpleNamespace(mem=mem))
    assert r.status is TestStatus.SKIP


# ── Relatórios com os novos blocos ───────────────────────────────────────────

def test_relatorios_com_grafico_tabela_e_evidencia(tgt, tmp_path):
    from core.analysis.report import HtmlReport
    from core.analysis.report_docx import DocxReport

    tgt.counter("g_loops", rate_hz=1000)
    tgt.pc_mix({"ocioso": 0.5, "main": 0.5})
    res = [_run("variaveis.py", "FirmwareVariaveis", tgt, variaveis="g_loops", amostras=4,
                intervalo_ms=0),
           _run("perfil.py", "FirmwarePerfil", tgt, amostras=200)]
    html = HtmlReport("t").generate(res)
    assert "<svg" in html and "Firmware analisado" in html and "Arquivos de evidência" in html
    DocxReport("t").save(tmp_path / "r.docx", res)
    assert (tmp_path / "r.docx").stat().st_size > 10_000
