"""Vigias de memória (DWT) e ações durante o teste, com SWO simulado."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from core.firmware.blockkit import parse_actions
from core.firmware.elf import FirmwareImage
from core.firmware.expr import encode_scalar, locate, read_scalar, write_scalar
from core.firmware.guards import array_guard, enum_guard, null_guard, parse_transitions, stack_guard
from core.firmware.static_races import _disassembler, analyze
from core.firmware.vectors import ImageMemory
from sim.firmware_target import FirmwareTarget
from sim.itm_stream import SimSwoProbe, StreamBuilder, data_pc, data_value
from tests_builtin.base import TestStatus
from tests_builtin.loader import PluginLoader

ROOT = Path(__file__).resolve().parents[2]
ELF = str(ROOT / "firmware_demo" / "demo.elf")
LIB = ROOT / "TESTES_PLATAFORMA" / "FIRMWARE"
CPU = 16_000_000


@pytest.fixture(scope="module")
def image() -> FirmwareImage:
    return FirmwareImage(ELF)


def _insn(image, func: str, prefix: str, nth: int = 0) -> int:
    """Endereço da n-ésima instrução de `func` que começa com `prefix`."""
    s = image.symbol(func)
    start = s.address & ~1
    code = ImageMemory(image).read(start, s.size)
    hits = [i.address for i in _disassembler().disasm(code, start)
            if i.mnemonic.startswith(prefix)]
    return hits[nth]


def _static_write(image, func: str, var: str) -> int:
    return next(a.pc for a in analyze(image).accesses
                if a.func == func and a.var == var and a.rw == "escrita")


def test_construcao_dos_vigias(image):
    g = stack_guard(0x20007000, 64)
    assert (g.address, g.size, g.kind) == (0x20007000, 64, "pilha")
    assert stack_guard(0x20006FF0, 50).address == 0x20007000      # alinhada dentro da pilha
    v = array_guard(image, "g_rx_buf")
    assert v.address == image.variable("g_rx_vizinho").address
    assert v.owners == {"zera_vizinho"}
    e = enum_guard(image, "g_estado", "EST_OCIOSO>EST_MEDINDO; 1>2; EST_ENVIANDO>EST_OCIOSO")
    assert e.values == {0: "EST_OCIOSO", 1: "EST_MEDINDO", 2: "EST_ENVIANDO"}
    assert e.allowed == {(0, 1), (1, 2), (2, 0)}
    with pytest.raises(ValueError):
        parse_transitions("EST_XX>1", e.values)
    assert null_guard().watch().region() == (0, 8)


def test_acoes_e_escrita_tipada(image):
    acts = parse_actions("g_bug = 0x10 @ 0.5 s; g_temp_c = 1.5\ng_cmd=1@2")
    assert [(a.expr, a.value, a.at_s) for a in acts] == [
        ("g_bug", 16.0, 0.5), ("g_temp_c", 1.5, 0.0), ("g_cmd", 1.0, 2.0)]
    with pytest.raises(ValueError):
        parse_actions("g_bug += 1")
    tgt = FirmwareTarget(image)
    for expr, val in (("g_temp_c", 1.5), ("g_flags.nivel", 3), ("g_hist[2]", -7),
                      ("g_estado", 2)):
        loc = locate(image, expr, tgt)
        write_scalar(tgt, loc, val)
        assert read_scalar(tgt, loc) == val
    assert read_scalar(tgt, locate(image, "g_flags.contagem", tgt)) == 9   # vizinho intacto
    with pytest.raises(Exception, match="não cabe"):
        encode_scalar(300, image.variable("g_ready").ctype)


def _stream(image) -> bytes:
    b = StreamBuilder()
    t = 1000
    # comparadores na ordem do bloco: 0 pilha, 1 após g_rx_buf, 2 nulo, 3 g_estado
    b.add(t, data_pc(1, _static_write(image, "zera_vizinho", "g_rx_vizinho")))
    b.add(t, data_value(1, True, 0x600DF00D))
    t += 500
    for v in (1, 2, 0, 1):
        b.add(t, data_pc(3, _static_write(image, "maquina", "g_estado")))
        b.add(t, data_value(3, True, v, 1))
        t += 500
    b.add(t, data_pc(1, _insn(image, "copia_comando", "strb")))         # estouro
    b.add(t, data_value(1, True, 0x4C4B4A49))
    t += 500
    b.add(t, data_pc(2, _insn(image, "le_milivolts", "ldr")))           # NULL->milivolts
    b.add(t, data_value(2, False, 0x12345678))
    t += 500
    b.add(t, data_pc(3, _static_write(image, "defeitos_sob_pedido", "g_estado")))
    b.add(t, data_value(3, True, 7, 1))
    t += 500
    b.add(t, data_pc(0, _insn(image, "recursao", "str")))               # fundo da pilha
    b.add(t, data_value(0, True, 90))
    return b.build()


def _run(tgt, **params):
    cls = next(c for c in PluginLoader.load_classes(LIB / "vigias_memoria.py")
               if c.__name__ == "FirmwareVigiasMemoria")
    t = cls().configure({"elf": ELF, "cpu_hz": CPU, "tempo_s": 0.05, **params})
    return t.run(SimpleNamespace(mem=tgt))


def test_bloco_vigias_pega_cada_defeito(image):
    tgt = FirmwareTarget(image)
    tgt.probe = SimSwoProbe(_stream(image))
    r = _run(tgt, vetores="g_rx_buf",
             estados="g_estado = EST_OCIOSO>EST_MEDINDO, EST_MEDINDO>EST_ENVIANDO, "
                     "EST_ENVIANDO>EST_OCIOSO", acoes="g_bug = 0x10")
    assert r.status is TestStatus.FAIL, r.message
    vig, viol = r.details["tabelas"][:2]
    por_vigia = {row[1]: (int(row[2]), int(row[3])) for row in vig["linhas"]}
    assert por_vigia["após g_rx_buf"] == (2, 1)           # a escrita do dono não conta
    assert por_vigia["NULL"] == (1, 1)
    assert por_vigia["pilha"] == (1, 1)
    assert por_vigia["g_estado"][1] == 2      # o 7 (fora do enum) e a transição 1>7; o resto vale
    tipos = {row[2]: row for row in viol["linhas"]}
    assert "copia_comando" in tipos["estouro de vetor"][5]
    assert "le_milivolts" in tipos["ponteiro nulo"][5]
    assert "recursao" in tipos["pilha no limite"][5]
    assert "fora do enum" in tipos["estado inválido"][3]
    trans = r.details["tabelas"][2]
    assert trans["titulo"] == "Transições de g_estado"
    assert any(row[3] == "NÃO" for row in trans["linhas"])          # 1 -> 7
    assert read_scalar(tgt, locate(image, "g_bug", tgt)) == 16      # ação feita
    assert any(p[1] == "Ação" for p in r.details["passos"])


def test_bloco_vigias_limites(image):
    tgt = FirmwareTarget(image)
    tgt.probe = SimSwoProbe(b"")
    r = _run(tgt, vetores="g_rx_buf; g_hist", estados="g_estado")
    assert r.status is TestStatus.FAIL and "comparador" in r.message
    r = _run(tgt, pilha=False, nulo=False)
    assert r.status is TestStatus.FAIL and "nenhum vigia" in r.message
    r = _run(tgt, vetores="nao_existe")
    assert r.status is TestStatus.FAIL
    r = _run(tgt)                                           # pilha + nulo, nada acontece
    assert r.status is TestStatus.PASS, r.message


def _storm() -> bytes:
    """SysTick a cada 1 ms; de 8 a 12 ms o PendSV se re-dispara e o SysTick não entra."""
    from sim.itm_stream import exc
    b = StreamBuilder()
    ms = CPU // 1000
    for k in range(1, 20):
        t = k * ms
        if 8 * ms <= t <= 12 * ms:
            continue
        b.add(t, exc(15, "entra"))
        b.add(t + 200, exc(15, "sai"))
    t = 8 * ms + 1000
    while t < 12 * ms + 1000:
        b.add(t, exc(14, "entra"))
        b.add(t + 300, exc(14, "sai"))
        t += 300
    return b.build()


def test_principal_sem_rodar_e_interrupcao_perdida(image):
    from core.firmware.itm import ItmStream
    from core.firmware.timeline import build, missed, parse_periods, starvation
    st = ItmStream()
    ev = st.feed(_storm())
    tl = build(ev, 1 / CPU, image)
    f = starvation(tl)
    assert f.culprit == "PendSV_Handler" and f.duration == pytest.approx(4e-3, rel=0.02)
    gaps = missed(tl, "SysTick_Handler", 1e-3)
    assert len(gaps) == 1 and gaps[0][1] == pytest.approx(6e-3)
    assert parse_periods("SysTick_Handler = 250 us; X = 2") == {"SysTick_Handler": 250e-6,
                                                                 "X": 2e-3}
    with pytest.raises(ValueError):
        parse_periods("SysTick_Handler = rápido")

    cls = next(c for c in PluginLoader.load_classes(LIB / "linha_do_tempo.py")
               if c.__name__ == "FirmwareLinhaDoTempo")
    tgt = FirmwareTarget(image)
    tgt.probe = SimSwoProbe(_storm())
    r = cls().configure({"elf": ELF, "cpu_hz": CPU, "tempo_s": 0.05, "amostras": False,
                         "fome_max_ms": 1.0,
                         "periodos": "SysTick_Handler = 1 ms; TIM2_IRQHandler = 1 ms"}
                        ).run(SimpleNamespace(mem=tgt))
    assert r.status is TestStatus.FAIL
    assert "interrupção em laço" in r.message and "5 entrada(s) perdida(s)" in r.message
    assert "TIM2_IRQHandler: nenhuma entrada" in r.message
    assert r.measurements.get("fw_principal_sem_rodar_ms").value == pytest.approx(4.0, rel=0.02)
    assert any(t["titulo"] == "Interrupções atrasadas ou perdidas" for t in r.details["tabelas"])


def test_nome_da_faixa_sem_handler():
    """Achado na bancada (H753): o usuário digita "SysTick", a faixa é "SysTick_Handler"."""
    from core.firmware.timeline import match_lane

    lanes = {"SysTick_Handler", "TIM2_IRQHandler", "PendSV_Handler"}
    assert match_lane("SysTick", lanes) == "SysTick_Handler"
    assert match_lane("systick_handler", lanes) == "SysTick_Handler"
    assert match_lane("TIM2", lanes) == "TIM2_IRQHandler"
    assert match_lane("USART1", lanes) is None
