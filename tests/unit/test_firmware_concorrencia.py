"""Parte 3 — concorrência e linha do tempo: decodificador ITM, DWT, análise estática,
linha do tempo, detector de races, regras e os blocos, com fluxo SWO sintético."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from core import paths
from core.firmware.dwt import (
    DWT_CTRL,
    ITM_TCR,
    TraceConfig,
    Watch,
    comp_regs,
    configure,
    pc_period_for,
    pc_setting,
    restore,
)
from core.firmware.elf import FirmwareImage
from core.firmware.itm import ItmStream
from core.firmware.races import Access, accesses, detect
from core.firmware.rules import RuleError, parse_rules
from core.firmware.static_races import analyze
from core.firmware.timeline import build, load_series
from core.firmware.vectors import exception_lanes, vector_table
from sim.firmware_target import FirmwareTarget
from sim.itm_stream import (
    SimSwoProbe,
    StreamBuilder,
    data_pc,
    data_value,
    demo_scenario,
    exc,
    lts,
    pc_sample,
    stim,
)
from tests_builtin.base import TestStatus
from tests_builtin.loader import PluginLoader

ROOT = Path(__file__).resolve().parents[2]
ELF = str(ROOT / "firmware_demo" / "demo.elf")
LIB = ROOT / "TESTES_PLATAFORMA" / "FIRMWARE"
CPU = 16_000_000
TICK = 1 / CPU


@pytest.fixture(scope="module")
def image() -> FirmwareImage:
    return FirmwareImage(ELF)


@pytest.fixture(autouse=True)
def _ambiente(tmp_path, monkeypatch):
    import core.project.config as cfg
    monkeypatch.setattr(paths, "RESULTS_DIR", tmp_path)
    monkeypatch.setattr(cfg, "get_active_project", lambda: None)


@pytest.fixture
def tgt(image) -> FirmwareTarget:
    return FirmwareTarget(image)


def _run(arquivo, nome, mem, **params):
    cls = next(c for c in PluginLoader.load_classes(LIB / arquivo) if c.__name__ == nome)
    return cls().configure({"elf": ELF, **params}).run(SimpleNamespace(mem=mem))


def _pc(image, func: str, rw: str, var: str = "g_corrida") -> int:
    """PC do acesso de `func` a `var` (pela análise estática: não depende do layout)."""
    return next(a.pc for a in analyze(image).accesses
                if a.func == func and a.var == var and a.rw == rw)


def _decode(data: bytes):
    st = ItmStream()
    return st.feed(data) + st.flush(), st


# ── Decodificador ITM ────────────────────────────────────────────────────────

def test_itm_ida_e_volta_com_carimbos():
    b = StreamBuilder()
    b.add(0, stim(0, ord("A"), 1))
    b.add(5, exc(15, "entra"))
    b.add(5, pc_sample(0x08000123))
    b.add(300, exc(15, "sai"))
    b.add(1_000_000, data_pc(2, 0x08000400))
    b.add(1_000_000, data_value(2, True, 0xBEEF, 2))
    ev, st = _decode(b.build() + b"\x70")
    kinds = [(e.kind, e.t) for e in ev]
    assert kinds[:6] == [("estimulo", 0), ("excecao", 5), ("pc", 5), ("excecao", 300),
                         ("dado_pc", 1_000_000), ("dado_valor", 1_000_000)]
    assert ev[1].value == 15 and ev[1].action == "entra" and ev[3].action == "sai"
    assert ev[2].value == 0x08000123
    assert ev[4].port == 2 and ev[5].action == "escrita" and ev[5].value == 0xBEEF
    assert st.overflows == 1 and ev[-1].kind == "overflow"


def test_itm_carimbo_formatos_e_pacotes_ignorados():
    assert lts(3) == bytes([0x30])
    assert lts(200) == bytes([0xC0, 0xC8, 0x01])
    ev, _ = _decode(bytes([0x94, 0x81, 0x01]) + stim(3, 7, 1) + lts(200))   # carimbo global
    assert [(e.kind, e.port, e.t) for e in ev] == [("estimulo", 3, 200)]


def test_itm_byte_perdido_na_linha_nao_estica_o_tempo():
    # Trecho real do NUCLEO-H753ZI (SWO 8 MHz): o último byte do carimbo
    # "c0 e1 ??" se perdeu; sem proteção, "f3 50" vira carimbo de ~20 ms e
    # "0a 00 08" vira estímulo na porta 1.
    trecho = bytes([0x08, 0x17, 0x52, 0x02, 0x00, 0x08, 0xC0, 0xE1,
                    0xF3, 0x50, 0x0A, 0x00, 0x08, 0xC0, 0x30])
    cru = ItmStream()
    cru.feed(trecho)
    assert cru.t > 1_000_000                                  # o defeito reproduzido
    st = ItmStream(max_delta=8 * 2048, ports=(1 << 30) | (1 << 31))
    ev = st.feed(trecho) + st.flush()
    assert st.t < 8 * 2048
    assert st.corrupt >= 1
    assert not any(e.kind == "estimulo" and e.port == 1 for e in ev)


def test_itm_sem_carimbos_sai_na_hora():
    st = ItmStream(timestamps=False)
    assert [e.kind for e in st.feed(exc(11, "entra"))] == ["excecao"]


# ── DWT / ITM ────────────────────────────────────────────────────────────────

def test_periodo_de_amostra_e_banda():
    assert pc_setting(64) == (64, 0, 0)
    assert pc_setting(1000) == (1024, 0, 15)
    assert pc_setting(5000) == (5120, 1, 4)
    assert pc_setting(10**9)[0] == 16384
    real = pc_period_for(16_000_000, 2_000_000, 0.5)       # 100 kB/s de banda útil
    assert 16_000_000 / real * 6.5 <= 100_000 and real == pc_setting(real)[0]


def test_regiao_do_comparador():
    assert Watch("a", 0x20000010, 4).region() == (0x20000010, 2)
    assert Watch("b", 0x20000018, 8).region() == (0x20000018, 3)
    assert Watch("c", 0x20000006, 4).region() == (0x20000000, 4)    # atravessa a palavra


def test_configura_e_restaura(tgt):
    antes = tgt.read_mem32(DWT_CTRL)
    cfg = TraceConfig(exceptions=True, pc_period=1024,
                      watches=[Watch("x", 0x20000040, 4), Watch("y", 0x20000048, 8, True)])
    saved = configure(tgt, cfg, CPU, 2_000_000)
    ctrl = tgt.read_mem32(DWT_CTRL)
    assert ctrl & (1 << 16) and ctrl & (1 << 12) and (ctrl >> 1) & 0xF == 15
    assert tgt.read_mem32(comp_regs(0)[0]) == 0x20000040
    assert tgt.read_mem32(comp_regs(0)[2]) == 0b0011
    assert tgt.read_mem32(comp_regs(1)[1]) == 3 and tgt.read_mem32(comp_regs(1)[2]) == 0b1111
    assert tgt.read_mem32(ITM_TCR) & 0b1011 == 0b1011
    assert tgt.read_mem32(0xE0040010) == 7                       # 16 MHz / 2 MHz - 1
    restore(tgt, saved)
    assert tgt.read_mem32(DWT_CTRL) == antes and tgt.read_mem32(comp_regs(0)[2]) == 0


def test_configura_swo_do_h7_pela_ap2(tgt):
    class Apd:
        def __init__(self):
            self.mem = {}

        def read_mem32(self, a):
            return self.mem.get(a, 0)

        def write_mem32(self, a, v):
            self.mem[a] = v

    apd = Apd()
    configure(tgt, TraceConfig(), 64_000_000, 2_000_000, apd=apd)
    assert apd.mem[0xE00E1004] & (0x7 << 20) == 0x7 << 20
    assert apd.mem[0xE00E3010] == 31 and apd.mem[0xE00E30F0] == 2
    assert apd.mem[0xE00E4000] & 1
    assert 0xE0040010 not in tgt.mem                             # TPIU do F4 intocado


# ── Vetores e análise estática ───────────────────────────────────────────────

def test_tabela_de_vetores(image):
    vec = {v.number: v.handler for v in vector_table(image)}
    assert vec[1] == "Reset_Handler" and vec[15] == "SysTick_Handler"
    assert vec[14] == "PendSV_Handler" and vec[3] == "HardFault_Handler"
    lanes = exception_lanes(image)
    assert lanes[15] == "SysTick_Handler" and "Default_Handler (" in lanes[2]


def test_analise_estatica_do_demo(image):
    rep = analyze(image)
    sev = {f.var: f.severity for f in rep.findings}
    assert sev["g_corrida"] == "alta"
    assert sev["g_sem_volatile"] == "média" and sev["g_tempo_us"] == "média"
    assert sev["g_protegido"] == "baixa" and sev["g_ticks"] == "baixa"
    alta = next(f for f in rep.findings if f.var == "g_corrida")
    assert any("demo.c" in w for w in alta.where)
    assert alta.contexts["principal"] == "L/E" and "SysTick_Handler" in alta.contexts
    assert "incrementa_corrida" in rep.contexts["principal"]
    assert "atraso_curto" in rep.contexts["PendSV_Handler"]
    assert rep.findings[0].var == "g_corrida"                    # mais grave primeiro


def test_analise_estatica_ignora(image):
    sev = {f.var for f in analyze(image, {"g_corrida"}).findings}
    assert "g_corrida" not in sev


# ── Linha do tempo ───────────────────────────────────────────────────────────

def test_linha_do_tempo_do_cenario(image):
    ev, _ = _decode(demo_scenario(image, CPU, 0.05))
    tl = build(ev, TICK, image)
    isr = {s.name: s for s in tl.isr}
    st = isr["SysTick_Handler"]
    assert st.count == 49 and st.dur_avg == pytest.approx(300 * TICK)
    assert st.freq_hz == pytest.approx(1000, rel=0.03)
    assert isr["PendSV_Handler"].count == 9
    assert tl.markers[0].name == "trabalho_pesado"
    assert tl.markers[0].dur_avg == pytest.approx(2500 * TICK)
    assert "trabalho_pesado [marcada]" in tl.lanes() and tl.lanes()[0] == "principal"
    carga = load_series(tl, 0.005, {"ocioso"})
    assert carga["interrupcoes"][3] == pytest.approx(100 * 300 / 16000, rel=0.3)
    assert 50 < carga["ocupacao_total"][3] < 90


def test_linha_do_tempo_aninhada():
    b = StreamBuilder()
    b.add(100, exc(15, "entra"))
    b.add(150, exc(16, "entra"))           # IRQ0 interrompe o SysTick
    b.add(250, exc(16, "sai"))
    b.add(300, exc(15, "sai"))
    ev, _ = _decode(b.build())
    tl = build(ev, 1.0, None)
    st = {s.name: s for s in tl.isr}
    assert st["SysTick"].dur_max == 200 and st["SysTick"].max_depth == 1
    assert st["IRQ0"].max_depth == 2
    segs = [(iv.start, iv.end) for iv in tl.intervals if iv.lane == "SysTick"]
    assert segs == [(0, 50), (150, 200)]                          # parado durante o IRQ0


# ── Races ────────────────────────────────────────────────────────────────────

def _acc(t, rw, ctx, func, active=None):
    return Access(t, "x", rw, 0, 0, func, func, ctx, active or ("principal",)
                  if ctx == "principal" else ("principal", ctx))


def test_detecta_atualizacao_perdida():
    seq = [_acc(1, "leitura", "principal", "inc"), _acc(2, "leitura", "ISR", "isr"),
           _acc(3, "escrita", "ISR", "isr"), _acc(4, "escrita", "principal", "inc")]
    r = detect(seq)
    assert len(r) == 1 and r[0].kind == "atualização perdida"
    assert r[0].intruder.context == "ISR" and r[0].first.t == 1 and r[0].last.t == 4


def test_sem_race_quando_a_interrupcao_vem_depois():
    seq = [_acc(1, "leitura", "principal", "inc"), _acc(2, "escrita", "principal", "inc"),
           _acc(3, "escrita", "ISR", "isr"), _acc(4, "leitura", "principal", "inc"),
           _acc(5, "escrita", "principal", "inc")]
    assert detect(seq) == []


def test_escrita_de_quem_nao_interrompeu_nao_conta():
    seq = [_acc(1, "leitura", "ISR", "isr"),                 # ISR leu e terminou
           _acc(2, "escrita", "principal", "inc"),
           _acc(3, "escrita", "ISR", "isr")]
    assert detect(seq) == []


def test_leitura_rasgada():
    seq = [_acc(1e-6, "leitura", "principal", "le"), _acc(2e-6, "escrita", "ISR", "isr"),
           _acc(3e-6, "leitura", "principal", "le")]
    r = detect(seq, frozenset({"x"}))
    assert [x.kind for x in r] == ["leitura rasgada"]
    assert detect(seq) == []                                   # 32 bits: não se aplica


def test_races_no_cenario(image):
    ev, _ = _decode(demo_scenario(image, CPU, 0.05))
    v = image.variable("g_corrida")
    acc = accesses(ev, TICK, [Watch("g_corrida", v.address, 4)], image)
    assert {a.context for a in acc} == {"principal", "SysTick_Handler"}
    r = detect(acc)
    assert r and all(x.kind == "atualização perdida" for x in r)
    assert "demo.c" in r[0].first.where and r[0].intruder.context == "SysTick_Handler"


def test_contexto_pelo_pc_e_pacote_de_pc_perdido(image):
    # Sem trace de exceções: o contexto vem da função. Caso visto no NUCLEO-H753ZI:
    # o PC da leitura do SysTick não chega e o da escrita vem antes do valor lido.
    from core.firmware.races import contexts_by_function
    v = image.variable("g_corrida")
    le_p, es_p = _pc(image, "incrementa_corrida", "leitura"), _pc(image, "incrementa_corrida",
                                                                  "escrita")
    es_t = _pc(image, "SysTick_Handler", "escrita")
    fluxo = (data_pc(0, le_p) + data_value(0, False, 10) + lts(10)
             + data_value(0, False, 10) + data_pc(0, es_t) + data_value(0, True, 1010)
             + lts(10) + data_pc(0, es_p) + data_value(0, True, 11) + lts(10))
    ev, _ = _decode(fluxo)
    donos = contexts_by_function(image)
    assert donos["SysTick_Handler"] == "SysTick_Handler"
    acc = accesses(ev, TICK, [Watch("g_corrida", v.address, 4)], image, donos)
    assert [(a.rw, a.context) for a in acc] == [
        ("leitura", "principal"), ("leitura", "SysTick_Handler"),
        ("escrita", "SysTick_Handler"), ("escrita", "principal")]
    assert "PC perdido" in acc[1].where
    r = detect(acc)
    assert len(r) == 1 and r[0].intruder.where.startswith("SysTick_Handler")


def test_pc_da_escrita_do_principal_chega_antes_da_escrita_da_interrupcao(image):
    # 2º caso visto na bancada: a escrita do SysTick perde o PC e o PC da escrita
    # do principal chega antes do valor dela (os três no mesmo carimbo).
    from core.firmware.races import contexts_by_function
    v = image.variable("g_corrida")
    le_p, es_p = _pc(image, "incrementa_corrida", "leitura"), _pc(image, "incrementa_corrida",
                                                                  "escrita")
    le_t = _pc(image, "SysTick_Handler", "leitura")
    fluxo = (data_pc(0, le_p) + data_value(0, False, 10) + lts(20)
             + data_pc(0, le_t) + data_value(0, False, 10)
             + data_pc(0, es_p) + data_value(0, True, 1010) + data_value(0, True, 11)
             + lts(10))
    ev, _ = _decode(fluxo)
    acc = accesses(ev, TICK, [Watch("g_corrida", v.address, 4)], image,
                   contexts_by_function(image))
    assert [(a.rw, a.value, a.context) for a in acc] == [
        ("leitura", 10, "principal"), ("leitura", 10, "SysTick_Handler"),
        ("escrita", 1010, "SysTick_Handler"), ("escrita", 11, "principal")]
    r = detect(acc)
    assert len(r) == 1 and r[0].intruder.value == 1010


# ── Regras ───────────────────────────────────────────────────────────────────

def test_regras():
    r1, r2, r3 = parse_rules("a + 1000 * b - c < 1000; g_sensor.raw[2] in (1, 2); "
                             "abs(x - y) <= max(1, z)")
    assert r1.terms == ["a", "b", "c"] and r1.evaluate({"a": 1, "b": 2, "c": 2001})
    assert not r1.evaluate({"a": 1, "b": 2, "c": 1001})
    assert r2.terms == ["g_sensor.raw[2]"] and r2.evaluate({"g_sensor.raw[2]": 2})
    assert r3.evaluate({"x": 5, "y": 4, "z": 0})


@pytest.mark.parametrize("ruim", ["__import__('os')", "open('x')", "a.b()", "lambda: 1",
                                  "[i for i in a]", "1 < 2", "a ="])
def test_regras_recusadas(ruim):
    with pytest.raises(RuleError):
        parse_rules(ruim)


# ── Gráficos ─────────────────────────────────────────────────────────────────

def test_graficos_de_linha_do_tempo_e_histograma(image):
    from core.analysis.chart import png, svg
    from core.firmware.trace_report import hist_chart, timeline_chart
    ev, _ = _decode(demo_scenario(image, CPU, 0.02))
    tl = build(ev, TICK, image)
    c = timeline_chart(tl, 0.0, 0.004, "teste", [(0.0021, "race: g_corrida")])
    s = svg(c)
    assert s.startswith("<svg") and "SysTick_Handler" in s and "race: g_corrida" in s
    assert "stroke-dasharray" in s
    h = svg(hist_chart(tl.isr[0], 20.0))
    assert "<rect" in h and "limite" in h
    assert png(c)[:8] == b"\x89PNG\r\n\x1a\n"


# ── Blocos ───────────────────────────────────────────────────────────────────

def test_blocos_novos_na_biblioteca():
    from tests_builtin.plan import list_library
    nomes = {i.cls.__name__ for i in list_library() if i.cls.category == "Firmware"}
    assert {"FirmwareConcorrenciaEstatica", "FirmwareAcessosVariavel", "FirmwareLinhaDoTempo",
            "FirmwareInvariantes"} <= nomes


def test_bloco_estatico(tgt):
    r = _run("concorrencia_estatica.py", "FirmwareConcorrenciaEstatica", tgt)
    assert r.status is TestStatus.FAIL and "g_corrida" in r.message
    assert r.measurements.get("fw_concorrencia_alta").value == 1
    assert r.details["tabelas"][0]["linhas"][0][1] == "g_corrida"
    r = _run("concorrencia_estatica.py", "FirmwareConcorrenciaEstatica", None,
             ignorar="g_corrida")
    assert r.status is TestStatus.PASS, r.message
    r = _run("concorrencia_estatica.py", "FirmwareConcorrenciaEstatica", tgt, reprovar="média")
    assert r.status is TestStatus.FAIL and "g_sem_volatile" in r.message


def test_bloco_linha_do_tempo(tgt, image):
    tgt.probe = SimSwoProbe(demo_scenario(image, CPU, 0.05))
    r = _run("linha_do_tempo.py", "FirmwareLinhaDoTempo", tgt, cpu_hz=CPU, tempo_s=0.1,
             marcadores=True, janela_ms=4.0)
    assert r.status is TestStatus.PASS, r.message
    assert r.measurements.get("fw_isr_SysTick_Handler_freq").value == pytest.approx(1000, rel=0.03)
    assert r.measurements.get("fw_isr_SysTick_Handler_dur_max").value == pytest.approx(18.75)
    tipos = [g["tipo"] for g in r.details["graficos"]]
    assert tipos[0] == "linha_do_tempo" and "histograma" in tipos and "linha" in tipos
    titulos = [t["titulo"] for t in r.details["tabelas"]]
    assert "Interrupções" in titulos and any("marcadas" in t for t in titulos)
    assert len(r.details["evidencias"]) == 2
    assert tgt.probe.started == 2_000_000 and tgt.probe.stopped
    assert tgt.read_mem32(DWT_CTRL) == 0x40000000                 # restaurado


def test_bloco_linha_do_tempo_limite_e_sem_sonda(tgt, image):
    r = _run("linha_do_tempo.py", "FirmwareLinhaDoTempo", tgt, cpu_hz=CPU, tempo_s=0.05)
    assert r.status is TestStatus.SKIP
    tgt.probe = SimSwoProbe(demo_scenario(image, CPU, 0.02))
    r = _run("linha_do_tempo.py", "FirmwareLinhaDoTempo", tgt, cpu_hz=CPU, tempo_s=0.05,
             isr_max_us=10.0)
    assert r.status is TestStatus.FAIL
    tgt.probe = SimSwoProbe(b"")
    r = _run("linha_do_tempo.py", "FirmwareLinhaDoTempo", tgt, tempo_s=0.05)
    assert r.status is TestStatus.FAIL and "clock" in r.message


def test_bloco_acessos_detecta_race(tgt, image):
    tgt.probe = SimSwoProbe(demo_scenario(image, CPU, 0.05))
    r = _run("acessos_variavel.py", "FirmwareAcessosVariavel", tgt, variaveis="g_corrida",
             cpu_hz=CPU, tempo_s=0.1)
    assert r.status is TestStatus.FAIL, r.message
    assert r.measurements.get("fw_race_g_corrida").value > 0
    resumo, ocorr = r.details["tabelas"]
    assert {row[1] for row in resumo["linhas"]} == {"principal", "SysTick_Handler"}
    assert ocorr["linhas"][0][3] == "atualização perdida"
    graf = r.details["graficos"][0]
    assert graf["marcas"] and graf["marcas"][0][1].startswith("atualização perdida")
    w0 = tgt.writes
    assert any(a == comp_regs(0)[0] and v == image.variable("g_corrida").address for a, v in w0)


def test_bloco_acessos_auto_e_sem_reprovar(tgt, image):
    tgt.probe = SimSwoProbe(demo_scenario(image, CPU, 0.03))
    r = _run("acessos_variavel.py", "FirmwareAcessosVariavel", tgt, variaveis="auto",
             cpu_hz=CPU, tempo_s=0.1, reprovar=False)
    assert r.status is TestStatus.PASS, r.message
    assert "g_corrida @" in r.details["passos"][1][3]
    r = _run("acessos_variavel.py", "FirmwareAcessosVariavel", tgt,
             variaveis="a; b; c; d; e", cpu_hz=CPU)
    assert r.status is TestStatus.FAIL and "comparador" in r.message


def test_bloco_invariantes(tgt):
    tgt.poke("g_chamadas", 10)
    tgt.poke("g_ticks", 3)
    tgt.poke("g_corrida", 3010)
    regra = "g_chamadas + 1000 * g_ticks - g_corrida < 1000"
    r = _run("invariantes.py", "FirmwareInvariantes", tgt, regras=regra, tempo_s=0.05,
             intervalo_ms=10)
    assert r.status is TestStatus.PASS, r.message
    assert not tgt.is_halted()
    tgt.poke("g_corrida", 2010)                                # uma atualização perdida
    r = _run("invariantes.py", "FirmwareInvariantes", tgt, regras=regra, tempo_s=0.05,
             intervalo_ms=10, parar=True)
    assert r.status is TestStatus.FAIL
    linha = r.details["tabelas"][0]["linhas"][0]
    assert linha[0] == "FAIL" and "g_corrida = 2010" in linha[4]
    r = _run("invariantes.py", "FirmwareInvariantes", tgt, regras="__import__('os')")
    assert r.status is TestStatus.FAIL


def test_historico_marca_interrupcao_e_suspeita(tgt, image):
    from test_firmware_segger_blocks import FakeJLink
    addrs = [image.symbol(n).address + 2 for n in ("main", "SysTick_Handler",
                                                   "incrementa_corrida")]
    tgt.jlink = FakeJLink(trace=list(reversed(addrs)))
    r = _run("historico_trace.py", "FirmwareHistoricoTrace", tgt, tempo_s=0.02, ate_falha=False)
    assert r.status is TestStatus.PASS, r.message
    notas = {row[1]: row[3] for row in r.details["tabelas"][0]["linhas"]}
    assert "interrupção (vetor 15)" in notas["SysTick_Handler"]
    assert "acessa g_corrida (alta)" in notas["incrementa_corrida"]
