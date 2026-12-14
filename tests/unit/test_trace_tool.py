"""Analisador de trace (sessão com disparo por reset), linha do tempo com reset,
gráficos no painel de detalhes e registro de sugestões."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from core import paths, suggestions
from core.firmware.elf import FirmwareImage
from core.firmware.itm import ItmStream
from core.firmware.timeline import build
from core.firmware.trace_session import DHCSR, S_RESET_ST, SessionConfig, TraceSession
from sim.firmware_target import FirmwareTarget
from sim.itm_stream import SimSwoProbe, StreamBuilder, demo_scenario, exc

ROOT = Path(__file__).resolve().parents[2]
ELF = str(ROOT / "firmware_demo" / "demo.elf")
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


def _systicks(b: StreamBuilder, t0: int, n: int, period: int = 4000) -> int:
    for k in range(n):
        t = t0 + k * period
        b.add(t, exc(15, "entra"))
        b.add(t + 300, exc(15, "sai"))
        b.add(t + 300, exc(0, "retorna"))
    return t0 + n * period


def _reset_stream() -> tuple[bytes, int]:
    b = StreamBuilder()
    t = _systicks(b, 1000, 20)                          # firmware rodando
    t_reset = t + 50_000                                # silêncio do reset e o boot
    b.add(t_reset, exc(1, "entra"))
    _systicks(b, t_reset + 5000, 20)
    return b.build(), t_reset


# ── Linha do tempo ───────────────────────────────────────────────────────────

def test_reset_na_linha_do_tempo_e_pilha_limpa_no_retorno():
    data, t_reset = _reset_stream()
    st = ItmStream()
    ev = st.feed(data) + st.flush()
    tl = build(ev, TICK, None)
    t_first = min(e.t for e in ev)
    assert tl.resets == [pytest.approx((t_reset - t_first) * TICK)]
    assert "Reset" not in tl.lanes()                    # o boot é o principal, não faixa
    # entrada perdida/corrompida: o retorno ao principal limpa a pilha
    b = StreamBuilder()
    b.add(100, exc(15, "entra"))                         # sem saída
    b.add(400, exc(0, "retorna"))
    b.add(1000, exc(14, "entra"))
    b.add(1200, exc(14, "sai"))
    b.add(1200, exc(0, "retorna"))
    ev = st.feed(b.build()) + st.flush()
    tl = build(ev, TICK, None)
    pend = next(s for s in tl.isr if s.name.startswith("PendSV") or "14" in s.name)
    assert pend.max_depth == 1 and tl.unmatched >= 1


# ── Sessão ───────────────────────────────────────────────────────────────────

def test_sessao_imediata(image):
    tgt = FirmwareTarget(image)
    tgt.probe = SimSwoProbe(demo_scenario(image, CPU, 0.03))
    cfg = SessionConfig(cpu_hz=CPU, swo_hz=2_000_000, seconds=0.15, markers=True)
    s = TraceSession(tgt, image, cfg)
    r = s.run()
    assert r.trigger_s is None and r.events
    assert any(st.name == "SysTick_Handler" for st in r.timeline.isr)
    assert s.recent(0.01)                                # prévia ao vivo
    assert tgt.probe.stopped


def test_sessao_aplica_reset_e_marca_pelo_trace(image):
    data, _ = _reset_stream()
    tgt = FirmwareTarget(image)
    tgt.probe = SimSwoProbe(data, chunk=64)
    pulsos = []

    def pulse() -> None:                                 # NRST: o DHCSR acusa o reset
        pulsos.append(1)
        tgt.mem[DHCSR] = S_RESET_ST

    tgt.pulse_reset_pin = pulse
    real = tgt.read_mem32

    def read(addr: int) -> int:                          # S_RESET_ST zera na leitura
        v = real(addr)
        if addr == DHCSR:
            tgt.mem[DHCSR] = 0
        return v

    tgt.read_mem32 = read
    cfg = SessionConfig(cpu_hz=CPU, swo_hz=2_000_000, start="aplicar_reset", seconds=0.1,
                        pre_ms=0.0, pc_samples=False, markers=False, max_wait_s=3)
    r = TraceSession(tgt, image, cfg).run()
    assert pulsos == [1]
    assert any("exceção Reset" in n for n in r.notes)
    assert r.trigger_s == pytest.approx(0.0, abs=1e-6)  # nada guardado antes (pre_ms = 0)
    assert r.timeline.resets == [pytest.approx(0.0, abs=1e-6)]


def test_sessao_armada_sem_reset_avisa(image):
    tgt = FirmwareTarget(image)
    tgt.probe = SimSwoProbe(demo_scenario(image, CPU, 0.01))
    cfg = SessionConfig(cpu_hz=CPU, swo_hz=2_000_000, start="reset", max_wait_s=0.2,
                        pc_samples=False)
    r = TraceSession(tgt, image, cfg).run()
    assert r.trigger_s is None and "nenhum reset detectado" in r.notes


# ── Sugestões ────────────────────────────────────────────────────────────────

def test_sugestoes_gravam_e_leem(tmp_path):
    f = tmp_path / "s.md"
    suggestions.add("Analisador de trace", "mostrar duração no gráfico", "alta", f,
                    datetime(2026, 12, 4, 15, 30))
    suggestions.add("", "outra\ncom duas linhas", path=f)
    lst = suggestions.load(f)
    assert [(s.where, s.priority, s.state) for s in lst] == [
        ("Analisador de trace", "alta", "aberta"), ("geral", "normal", "aberta")]
    assert lst[0].when == "2026-12-04 15:30" and lst[1].text == "outra\ncom duas linhas"
    f.write_text(f.read_text(encoding="utf-8").replace("[aberta]", "[feita]", 1),
                 encoding="utf-8")
    assert suggestions.open_count(f) == 1
    with pytest.raises(ValueError):
        suggestions.add("x", "   ", path=f)


# ── Painel de detalhes com gráfico ───────────────────────────────────────────

def test_painel_de_detalhes_mostra_graficos():
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication

    from app.gui.test_detail import TestDetailPanel
    _app = QApplication.instance() or QApplication([])
    grafico = {"tipo": "linha_do_tempo", "titulo": "Linha do tempo", "unidade": "ms",
               "faixas": [{"nome": "SysTick", "tipo": "isr"}], "intervalos": [[0, 0.1, 0.2]],
               "x0": 0.0, "x1": 1.0, "marcas": []}
    res = SimpleNamespace(name="t", status=SimpleNamespace(value="PASS"), duration_ms=1.0,
                          message="ok", measurements=[], details={"graficos": [grafico]})
    p = TestDetailPanel()
    p.show_result(res)
    assert "grafico:0" in p.browser.images
    assert not p.browser.images["grafico:0"].isNull()
    assert "<img" in p.browser.toHtml()


# ── Qualidade da captura de acessos ──────────────────────────────────────────

def _a(var: str, rw: str, ctx: str):
    from core.firmware.races import Access
    return Access(0.0, var, rw, 0, None, "f", "?", ctx)


def test_captura_sem_dado_nao_aprova():
    # padrão visto na bancada com 'auto' (3 variáveis no SysTick): escritas de g_corrida
    # perdidas e 75% dos acessos sem PC
    from core.firmware.dwt import Watch
    from core.firmware.races import capture_problems
    ws = [Watch("g_corrida", 0x20000090, 4), Watch("g_tempo_us", 0x200000A0, 8)]
    acc = ([_a("g_corrida", "leitura", "SysTick_Handler")] * 100
           + [_a("g_tempo_us", "escrita", "?")] * 300)
    probs = capture_problems(acc, ws, overflows=3)
    assert any("overflow" in p for p in probs)
    assert any("sem o endereço" in p for p in probs)
    assert any("g_corrida" in p and "escritas se perderam" in p for p in probs)
    bom = ([_a("g_corrida", "leitura", "principal"), _a("g_corrida", "escrita", "principal")]
           * 100)
    assert capture_problems(bom, ws[:1]) == []


def test_auto_vigia_so_a_suspeita_alta(image):
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "acessos_variavel", ROOT / "TESTES_PLATAFORMA" / "FIRMWARE" / "acessos_variavel.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod._auto(image, 4) == ["g_corrida"]
