"""Diafonia (crosstalk): HAL (hal/crosstalk.py) e bloco TESTES_PLATAFORMA/BLOCOS/diafonia.py.

O simulador estende o ChipSim com um modelo de acoplamento: quando um agressor
começa a oscilar (timer com CEN, MCO em AF0 ou núcleo rodando o laço da SRAM),
as vítimas acopladas que estão como entrada e armadas no EXTI marcam a
pendência em EXTI_CPUPR1 — como o latch de borda do chip.

Execução:
    pytest tests/unit/test_crosstalk.py -v
"""

from __future__ import annotations

import inspect
import time

import pytest
from test_clock_pwm_rs485 import CLOCKS, SVD_H7, ChipSim

from core.pal.access import PeripheralAccessLayer
from core.project.config import PeripheralRef, PinDef, ProjectConfig, set_active_project
from core.svd.parser import parse
from hal import afmap
from hal.clock import DWT_CYCCNT
from hal.crosstalk import _DELAY, _FAST, ExtiScanner, McoAggressor, _words, parse_pin
from tests_builtin.base import TestStatus
from tests_builtin.plan import resolve_ref

REF = "TESTES_PLATAFORMA/BLOCOS/diafonia.py:Diafonia"
needs_maps = pytest.mark.skipif(
    not afmap.package_pins("STM32H753") or not afmap.load("STM32H753"),
    reason="devices/stm32h753/af.json e package.json ausentes (gere com tools/gerar_af.py)")


class CrossSim(ChipSim):
    """ChipSim + EXTI com latch + acoplamentos agressor → vítimas."""

    CYCLES_FAST, CYCLES_DELAY = 8, 6                  # ciclos por volta (modelo)

    def __init__(self, dev, couplings, noisy=()) -> None:
        super().__init__(dev, reset=True)
        self.couplings = couplings                    # {"PA8": {"PA9"}}
        self.noisy = set(noisy)                       # comutam sozinhos (sinal externo)
        exti, syscfg = dev.peripheral("EXTI"), dev.peripheral("SYSCFG")
        self.pr = exti.address_of("CPUPR1")
        self.ex = {r: exti.address_of(r) for r in ("RTSR1", "FTSR1", "CPUIMR1")}
        self.cr = [syscfg.address_of(f"EXTICR{i}") for i in range(1, 5)]
        self.cr1 = {dev.peripheral(t).address_of("CR1"): t for t in dev.peripheral_names()
                    if t.startswith("TIM") and t[3:].isdigit()}
        self.t_resume = 0.0
        self.cyc = 0.0                                # DWT_CYCCNT congela com o núcleo parado
        self.started: list[str] = []

    # ── modelo ───────────────────────────────────────────────────────────
    def _mode(self, name: str) -> int:
        port, pin = parse_pin(name)
        return self._reg(port, "MODER") >> 2 * pin & 3

    def _af(self, name: str) -> int:
        port, pin = parse_pin(name)
        reg = "AFRH" if pin >= 8 else "AFRL"
        return self._reg(port, reg) >> 4 * (pin % 8) & 0xF

    def _armed(self, name: str) -> bool:
        port, line = parse_pin(name)
        en = self.m.get(self.ex["CPUIMR1"], 0) & (self.m.get(self.ex["RTSR1"], 0)
                                                    | self.m.get(self.ex["FTSR1"], 0))
        sel = self.m.get(self.cr[line // 4], 0) >> 4 * (line % 4) & 0xF
        return bool(en >> line & 1) and sel == ord(port[-1]) - ord("A") and self._mode(name) == 0

    def _oscillate(self, agg: str) -> None:
        self.started.append(agg)
        for v in self.couplings.get(agg, ()):
            if self._armed(v):
                self.m[self.pr] = self.m.get(self.pr, 0) | 1 << parse_pin(v)[1]

    # ── barramento ───────────────────────────────────────────────────────
    def read_mem32(self, addr: int) -> int:
        if addr == DWT_CYCCNT:
            run = 0.0 if self.halted else (time.perf_counter() - self.t_resume) * self.cpu_hz()
            return int(self.cyc + run) & 0xFFFFFFFF
        if addr == self.pr:
            for v in self.noisy:
                if self._armed(v):
                    self.m[self.pr] = self.m.get(self.pr, 0) | 1 << parse_pin(v)[1]
        return super().read_mem32(addr)

    def write_mem32(self, addr: int, value: int) -> None:
        if addr == self.pr:                                       # escrever 1 limpa
            self.m[self.pr] = self.m.get(self.pr, 0) & ~value
            return
        if addr in self.cr1 and value & 1 and not self.m.get(addr, 0) & 1:
            super().write_mem32(addr, value)
            tim = self.cr1[addr]
            for agg in afmap.package_pins("STM32H753"):
                if self._mode(agg) != 2:
                    continue
                sigs = afmap.signals("STM32H753", *parse_pin(agg))
                if any(s.startswith(f"{tim}_CH") and af == self._af(agg)
                       for s, af in sigs.items()):
                    self._oscillate(agg)
            return
        super().write_mem32(addr, value)
        for agg in ("PA8", "PC9"):                                # MCO1 / MCO2 em AF0
            port, _ = parse_pin(agg)
            if addr == self.dev.peripheral(port).address_of("MODER") and \
                    self._mode(agg) == 2 and self._af(agg) == 0:
                self._oscillate(agg)

    # ── núcleo rodando o laço da SRAM ────────────────────────────────────
    def resume(self) -> None:
        super().resume()
        self.t_resume = time.perf_counter()
        bsrr, mask = self.regs.get(0, 0), self.regs.get(1, 0)
        for a, port in self._bsrr.items():
            if a == bsrr and mask:
                self._oscillate(f"P{port[-1]}{mask.bit_length() - 1}")

    def halt(self) -> None:
        if not self.halted:
            cycles = (time.perf_counter() - self.t_resume) * self.cpu_hz()
            self.cyc += cycles
            delay = self.regs.get(4, 1)
            per = (self.CYCLES_FAST if self.regs.get(15, 0) & 0x20 == 0
                   else self.CYCLES_FAST + 2 * self.CYCLES_DELAY * delay)
            self.regs[3] = int(cycles / per)
        super().halt()


def _pal(couplings, noisy=()):
    dev = parse(SVD_H7)
    s = CrossSim(dev, couplings, noisy)
    return s, PeripheralAccessLayer(s, dev)


@pytest.fixture
def board():
    from boards.nucleo_h753zi import BOARD
    from core.board.config import set_active_board
    set_active_board(BOARD)
    return BOARD


@pytest.fixture
def project():
    proj = ProjectConfig("X", "X-1", "x", clocks=dict(CLOCKS), pins={
        "led": PinDef("GPIOA", 9, description="LED — GPIO_Output [PA9]",
                      peripheral=PeripheralRef("GPIO", "", "")),
        "pg_in": PinDef("GPIOB", 1, description="PG — GPIO_Input [PB1]",
                        peripheral=PeripheralRef("GPIO", "", "")),
        "rele": PinDef("GPIOD", 12, description="RELE — GPIO_Output [PD12]",
                       peripheral=PeripheralRef("GPIO", "", "")),
    })
    set_active_project(proj)
    yield proj
    set_active_project(None)


def _run(params, pal):
    return resolve_ref(REF)().configure(params, "t").run(pal)


# ── Peças ─────────────────────────────────────────────────────────────────────

class TestPieces:
    def test_thumb_loops(self) -> None:
        assert _words(_FAST) == [0x60026001, 0xE7FB3301]
        assert _words(_DELAY)[-1] == 0xE7F53301          # adds r3,#1; b laço (-22 bytes)

    def test_frequencies(self) -> None:
        mod = inspect.getmodule(resolve_ref(REF))
        parse_freqs, fmt_hz = mod.parse_freqs, mod.fmt_hz
        assert parse_freqs("1k, 100k;1M 200MHz") == [1e3, 1e5, 1e6, 2e8]
        assert fmt_hz(2e8) == "200 MHz" and fmt_hz(1e3) == "1 kHz"
        with pytest.raises(ValueError):
            parse_freqs("abc")

    def test_exti_groups_one_port_per_line(self) -> None:
        vict = [("GPIOA", 1), ("GPIOB", 1), ("GPIOC", 1), ("GPIOA", 2), ("GPIOD", 15)]
        groups = ExtiScanner.groups(vict)
        assert len(groups) == 3                            # linha 1 tem 3 portas
        seen = [(port, line) for g in groups for line, port in g.items()]
        assert sorted(seen) == sorted(vict)

    def test_mco_picks_source_and_prescaler(self) -> None:
        _, pal = _pal({})
        mco = McoAggressor(pal, 2, {"SYSCLK": 400e6, "PLL1P": 400e6, "HSE": 25e6})
        plan = mco.prepare(200e6)
        assert plan.actual == 200e6 and "/2" in plan.method
        assert pal.read_field("RCC", "CFGR", "MCO2PRE") == 2
        assert mco.prepare(1e3).actual is None             # MCO não chega a 1 kHz


# ── Bloco ─────────────────────────────────────────────────────────────────────

@needs_maps
class TestDiafonia:
    PARAMS = {"pinos": "PA8, PA9, PB0, PB1, PD11, PD12, PA1, PC9", "excluir": "",
              "frequencias": "1M, 100M, 200M", "pulls": "pull-down", "permanencia_ms": 1.0}

    def test_finds_couplings_ignores_noisy_and_restores(self, board, project) -> None:
        _, pal = _pal({"PA8": {"PA9"}, "PB0": {"PD12"}, "PD11": {"PA9"}}, noisy={"PA1"})
        before = {(p, r): pal.read_reg(p, r) for p in ("GPIOA", "GPIOB", "GPIOD")
                  for r in ("MODER", "PUPDR", "AFRH")}
        sram = pal.mem.read_mem32(board.sram_base)
        r = _run(self.PARAMS, pal)
        assert r.status == TestStatus.FAIL, r.message
        assert "PA8→PA9 (led)" in r.message and "PB0→PD12 (rele)" in r.message
        assert "PD11→PA9 (led)" in r.message                   # PD11 sem timer: laço de CPU
        assert "comutam sozinhas (ignoradas): PA1" in r.message
        m = {x.name: x for x in r.measurements}
        assert m["diafonia_pares"].value == 3 and m["diafonia_pares"].limit_max == 0
        assert m["diafonia_f_max_hz"].value == pytest.approx(200e6)   # MCO2 = SYSCLK/2
        assert any("MCO2 SYSCLK/2" in row[3] for row in r.details["passos"])
        # tudo de volta: portas, SRAM, clock no HSI
        assert {k: pal.read_reg(*k) for k in before} == before
        assert pal.mem.read_mem32(board.sram_base) == sram
        assert pal.read_field("RCC", "CFGR", "SWS") == 0

    def test_inputs_and_listed_pins_are_not_aggressors(self, board, project) -> None:
        sim, pal = _pal({})
        r = _run({**self.PARAMS, "nao_agressores": "rele"}, pal)
        assert r.status == TestStatus.PASS, r.message
        assert "PB1" not in sim.started and "PD12" not in sim.started
        assert {"PA8", "PB0", "PD11"} <= set(sim.started)

    def test_limit_accepts_known_pairs(self, board, project) -> None:
        _, pal = _pal({"PA8": {"PA9"}})
        r = _run({**self.PARAMS, "limite": 1}, pal)
        assert r.status == TestStatus.PASS and "aceitos ≤ 1" in r.message

    def test_neighbours_only(self, board, project) -> None:
        # PE2(1) e PE3(2) são vizinhos; PG15(132) fica longe
        _, pal = _pal({"PE2": {"PE3", "PG15"}})
        r = _run({**self.PARAMS, "pinos": "PE2, PE3, PG15", "vitimas": "vizinhos no encapsulamento",
                  "vizinhanca": 2, "frequencias": "1M"}, pal)
        assert "PE2→PE3" in r.message and "PG15" not in r.message.split("|")[0]


# ── Clock externo num pino (REF_CLK do PHY) ──────────────────────────────────

class RefClkSim(CrossSim):
    """TIM2 em clock externo: CNT avança f_ext por segundo enquanto CEN=1."""

    def __init__(self, dev, f_ext: float) -> None:
        super().__init__(dev, {})
        t2 = dev.peripheral("TIM2")
        self.t2_cnt, self.t2_cr1 = t2.address_of("CNT"), t2.address_of("CR1")
        self.f_ext, self.t_en = f_ext, None

    def read_mem32(self, addr: int) -> int:
        if addr == self.t2_cnt and self.t_en is not None:
            return int((time.perf_counter() - self.t_en) * self.f_ext) & 0xFFFFFFFF
        return super().read_mem32(addr)

    def write_mem32(self, addr: int, value: int) -> None:
        if addr == self.t2_cr1:
            self.t_en = time.perf_counter() if value & 1 else None
        super().write_mem32(addr, value)


@needs_maps
class TestFrequenciaPino:
    REF = "TESTES_PLATAFORMA/BLOCOS/clock.py:FrequenciaPino"

    @pytest.fixture
    def proj(self):
        p = ProjectConfig("X", "X-1", "x", clocks=dict(CLOCKS), pins={
            "rmii_ref_clk": PinDef("GPIOA", 1, peripheral=PeripheralRef("ETH", "ETH", "REF_CLK")),
            "led": PinDef("GPIOA", 9)})
        set_active_project(p)
        yield p
        set_active_project(None)

    def _run(self, f_ext, pin="rmii_ref_clk"):
        dev = parse(SVD_H7)
        s = RefClkSim(dev, f_ext)
        pal = PeripheralAccessLayer(s, dev)
        r = resolve_ref(self.REF)().configure(
            {"pino": [pin], "esperado_mhz": 50.0, "janela_s": 0.05, "leituras": 2}, "t").run(pal)
        return r, pal

    def test_counts_ref_clk_and_restores(self, proj) -> None:
        r, pal = self._run(50e6)
        assert r.status == TestStatus.PASS, r.message
        assert "TIM2_CH2" in r.message
        assert r.measurements.get("freq_rmii_ref_clk_hz").value == pytest.approx(50e6, rel=0.05)
        assert pal.read_field("RCC", "CFGR", "SWS") == 0          # clock de volta ao HSI
        assert pal.read_field("GPIOA", "MODER", "MODER1") == 0

    def test_wrong_crystal_fails(self, proj) -> None:
        r, _ = self._run(48e6)
        assert r.status == TestStatus.FAIL and "% de 50 MHz" in r.message
        assert r.measurements.get("freq_rmii_ref_clk_hz").value == pytest.approx(48e6, rel=0.05)

    def test_pin_without_32bit_timer(self, proj) -> None:
        r, _ = self._run(50e6, "led")                              # PA9: TIM1_CH2 (16 bits)
        assert r.status == TestStatus.FAIL and "TIM2/TIM5" in r.message
