"""Leitor de ELF, expressões, RTT, perfil, falhas, pilha e flash — contra o firmware_demo."""

from __future__ import annotations

from pathlib import Path

import pytest

from core.firmware.elf import ElfError, FirmwareImage
from core.firmware.expr import locate, read_scalar, read_string, read_tree, text_of
from core.firmware.fault import read_core_state, read_fault_status
from core.firmware.flashcheck import check_flash, parse_ranges
from core.firmware.memory import read_bytes, write_bytes
from core.firmware.profiler import build_profile, enable_dwt, sample_pcs
from core.firmware.rtt import RttConsole, RttError, find_control_block
from core.firmware.stack import measure, paint, stack_region
from sim.firmware_target import FirmwareTarget

ELF = Path(__file__).resolve().parents[2] / "firmware_demo" / "demo.elf"


@pytest.fixture(scope="module")
def img() -> FirmwareImage:
    return FirmwareImage(ELF)


@pytest.fixture
def tgt(img) -> FirmwareTarget:
    return FirmwareTarget(img)


# ── ELF ──────────────────────────────────────────────────────────────────────

def test_identidade_e_debug(img):
    assert img.has_debug_info
    assert len(img.sha256) == 64
    assert img.identity()["arquivo"] == "demo.elf"


def test_simbolos_e_funcoes(img):
    main = img.symbol("main")
    assert main.kind == "FUNC" and main.address & 1 == 0
    assert img.function_at(main.address + 6) == ("main", 6)
    assert img.function_at(0x1234) is None
    assert img.symbol("_Min_Stack_Size").absolute


def test_where_tem_arquivo_e_linha(img):
    texto = img.where(img.symbol("ocioso").address + 4)
    assert texto.startswith("ocioso+0x4 (demo.c:")


def test_variaveis_incluem_static_e_globais(img):
    v = img.variables
    for nome in ("g_sensor", "g_sensor_ptr", "g_flags", "s_privado", "_SEGGER_RTT"):
        assert nome in v
    with pytest.raises(ElfError, match="parecidas"):
        img.variable("g_sens")


def test_segmentos_pelo_endereco_de_carga(img):
    segs = img.load_segments()
    assert all(a >= 0x08000000 for a, _ in segs)          # .data aparece na flash (LMA)


def test_arquivo_inexistente():
    with pytest.raises(ElfError, match="não encontrado"):
        FirmwareImage("nao_existe.elf")


# ── Expressões ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize(("expr", "esperado"), [
    ("g_sensor.raw[2]", 300),
    ("g_sensor.cal.ganho", 1.5),
    ("g_sensor.cal.offset", -12),
    ("g_sensor_ptr->milivolts", 3300),
    ("g_flags.ligado", 1),
    ("g_flags.nivel", 5),
    ("g_flags.contagem", 9),
    ("g_palavra.u32", 0x11223344),
    ("g_palavra.bytes[0]", 0x44),
    ("g_hist[0]", -4),
    ("g_temp_c", 25.5),
    ("s_privado", 0xCAFEF00D),
    ("0x20000004:u16", 100),
])
def test_expressoes(img, tgt, expr, esperado):
    assert read_scalar(tgt, locate(img, expr, tgt)) == pytest.approx(esperado)


def test_enum_por_nome(img, tgt):
    loc = locate(img, "g_sensor.modo", tgt)
    assert text_of(read_scalar(tgt, loc), loc.ctype) == "MODO_PARADO (0)"


def test_ponteiro_e_struct_completa(img, tgt):
    folhas = read_tree(tgt, locate(img, "*g_sensor_ptr", tgt))
    assert [f.text for f in folhas][:4] == ["100", "200", "300", "400"]
    assert folhas[-1].text == "MODO_PARADO (0)"


def test_string(img, tgt):
    assert read_string(tgt, locate(img, "g_fw_version")) == "demo-1.0.0"


def test_ponteiro_sem_sonda(img):
    with pytest.raises(ElfError, match="sonda"):
        locate(img, "g_sensor_ptr->milivolts")


@pytest.mark.parametrize(("expr", "erro"), [
    ("g_sensor.nada", "não tem o campo"),
    ("g_sensor.raw[9]", "fora de"),
    ("g_loops->x", "não é ponteiro"),
    ("g_sensor +", "inválida"),
])
def test_expressoes_invalidas(img, tgt, expr, erro):
    with pytest.raises(ElfError, match=erro):
        locate(img, expr, tgt)


# ── Memória ──────────────────────────────────────────────────────────────────

def test_bytes_desalinhados(tgt):
    write_bytes(tgt, 0x20006001, b"\x01\x02\x03\x04\x05")
    assert read_bytes(tgt, 0x20006001, 5) == b"\x01\x02\x03\x04\x05"
    assert read_bytes(tgt, 0x20006000, 1) == b"\x00"


# ── Flash ────────────────────────────────────────────────────────────────────

def test_flash_confere(img, tgt):
    res = check_flash(tgt, img, parse_ranges("0x08000000-0x0FFFFFFF"))
    assert res.ok and res.compared_bytes > 2000


def test_flash_diferente_aponta_endereco(img, tgt):
    tgt.mem[0x08000100] ^= 0xFF
    res = check_flash(tgt, img, parse_ranges("0x08000000-0x0FFFFFFF"))
    assert not res.ok
    assert res.segments[0].first_diff == 0x08000100


def test_faixa_invalida():
    with pytest.raises(ValueError):
        parse_ranges("0x08000000")


# ── RTT ──────────────────────────────────────────────────────────────────────

def test_rtt_leitura_e_escrita(img, tgt):
    addr = find_control_block(tgt, img)
    with pytest.raises(RttError, match="não inicializado"):
        RttConsole(tgt, addr)
    tgt.rtt_write("boot ok\n")
    con = RttConsole(tgt, addr)
    assert con.read() == b"boot ok\n"
    assert con.read() == b""
    tgt.rtt_write("tick 1\n")
    assert con.read() == b"tick 1\n"
    assert con.write(b"ping\n") == 5
    assert tgt.rtt_received() == b"ping\n"


def test_rtt_busca_sem_elf(img, tgt):
    tgt.rtt_write("x")
    assert find_control_block(tgt, None, (0x20000000, 0x8000)) == img.symbol("_SEGGER_RTT").address


def test_rtt_volta_do_buffer(img, tgt):
    con_addr = img.symbol("_SEGGER_RTT").address
    tgt.rtt_write("a" * 1000 + "\n")
    con = RttConsole(tgt, con_addr)
    con.read()
    tgt.rtt_write("0123456789abcdefghijklmnopqrstuvwxyz\n")     # passa do fim (1024)
    assert con.read() == b"0123456789abcdefghijklmnopqrstuvwxyz\n"


# ── Perfil ───────────────────────────────────────────────────────────────────

def test_perfil_por_pcsr(img, tgt):
    tgt.pc_mix({"ocioso": 0.5, "trabalho_pesado": 0.3, "main": 0.2})
    enable_dwt(tgt)
    prof = build_profile(img, sample_pcs(tgt, 1000), ["ocioso"])
    assert prof.rows[0][0] == "ocioso"
    assert prof.load_pct == pytest.approx(50.0)
    assert 0 < prof.uncertainty_pct(50.0) < 2


def test_perfil_sem_pcsr(img):
    t = FirmwareTarget(img, pcsr=False)
    assert all(pc is None for pc in sample_pcs(t, 10))


# ── Falhas ───────────────────────────────────────────────────────────────────

def test_falha_decodificada(img, tgt):
    tgt.raise_fault(cfsr=1 << 25)
    fs = read_fault_status(tgt)
    assert fs.any and [n for n, _ in fs.flags] == ["FORCED", "DIVBYZERO"]
    st = read_core_state(tgt)
    assert st.in_fault and not tgt.halted                     # retomou depois de ler
    assert img.where(st.frame["PC"]).startswith("provoca_falha+0x4")


def test_sem_falha(tgt):
    assert not read_fault_status(tgt).any


# ── Pilha ────────────────────────────────────────────────────────────────────

def test_regiao_da_pilha_pelo_linker(img):
    r = stack_region(img)
    assert (r.bottom, r.top, r.size) == (0x20007000, 0x20008000, 0x1000)
    assert stack_region(img, 0x800).bottom == 0x20007800


def test_marca_dagua(img, tgt):
    r = stack_region(img)
    tgt.uses_stack(0x300)
    tgt.reset_and_halt()
    paint(tgt, r)
    tgt.resume()
    assert measure(tgt, r) == 0x300
