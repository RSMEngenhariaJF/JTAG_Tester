"""Bloco de clock — clock de entrada (cristais), árvore do RCC e frequência real.

Dois modos:

* configurar pelo testador (sem firmware) — o testador monta o clock do zero:

    estímulo  "HSE direto" → "LSE" → "PLL do projeto"
    driver    ClockSourceDriver   — liga o cristal, troca o SYSCLK, monta o PLL1
    monitores ClockTreeMonitor    — o que o RCC diz (registradores)
              CpuClockMonitor     — o que o chip faz (DWT_CYCCNT vs. relógio do PC),
                                    com um laço na SRAM porque não há firmware
    decisões  _Partida            — o oscilador partiu (RDY) e em quanto tempo
              WithinTolerance     — HSE medido ≈ cristal; PLL medido ≈ CPU do projeto;
                                    árvore do RCC ≈ .ioc

  "HSE direto" põe a CPU no cristal sem PLL: a frequência medida é a do próprio
  cristal. Partida lenta ou ausente aponta cristal, capacitores de carga ou
  trilhas OSC_IN/OSC_OUT; frequência errada aponta cristal trocado ou
  oscilando em harmônica. Resolução da medida: ~0,1 %, sem chegar a ppm (para
  isso, MCO no frequencímetro/osciloscópio).

* ler como está (com firmware) — só monitores: compara a árvore que o firmware
  configurou com o projeto e mede a CPU.

Genérico: tudo que é esperado vem do projeto (clock importado do .ioc,
ProjectConfig.clocks). Parâmetro 0 = usar o projeto.
"""

import re

from core.analysis.metrics import Measurement, MeasurementSet
from hal.clock import ClockConfig, ClockError
from testbench import ComposedTest, Decision, Step, Stimulus, Testbench, Trace, Verdict
from testbench.clock import (
    ClockSourceDriver,
    ClockTreeMonitor,
    CpuClockMonitor,
    expected_hz,
    project_clocks,
)
from testbench.decision import WithinTolerance
from testbench.stimulus import Sample
from tests_builtin.base import BuiltinTest, TestResult, TestStatus
from tests_builtin.params import Bool, Choice, Float, Int, Signals, Text

_PROJ = "0 = do projeto (.ioc)"
CONFIGURAR = "configurar pelo testador (sem firmware)"
HSE_STEP, PLL_STEP = "HSE direto", "PLL do projeto"


def _mhz(hz: float) -> str:
    return f"{hz / 1e6:.6g} MHz"


def _sram_base() -> int | None:
    from core.board.config import get_active_board
    try:
        return get_active_board().sram_base
    except Exception:
        return None


class _Sequencia(Stimulus):
    def __init__(self, driver: str, lse: bool) -> None:
        self.driver, self.lse = driver, lse

    def steps(self):
        yield Step({self.driver: "HSE"}, 0.0, HSE_STEP)
        if self.lse:
            yield Step({self.driver: "LSE"}, 0.0, "LSE", sample=False)
        yield Step({self.driver: "PLL"}, 0.0, PLL_STEP)


class _Partida(Decision):
    """O oscilador ficou pronto (RDY) dentro do tempo máximo."""

    def __init__(self, driver: ClockSourceDriver, osc: str, max_ms: float) -> None:
        self.driver, self.osc, self.max_ms, self.name = driver, osc, max_ms, f"partida_{osc}"

    def evaluate(self, trace: Trace) -> Verdict:
        if self.osc in self.driver.errors:
            return Verdict(False, self.driver.errors[self.osc])
        ms = self.driver.startup_ms.get(self.osc)
        if ms is None:
            return Verdict(False, f"{self.osc}: não foi ligado")
        m = Measurement(f"clk_{self.osc.lower()}_partida_ms", ms, "ms", limit_max=self.max_ms,
                        description=f"tempo até {self.osc}RDY (resolução ~1 ms, via SWD)")
        ok = ms <= self.max_ms
        return Verdict(ok, f"{self.osc} partiu em {ms:.1f} ms" +
                       ("" if ok else f" (máx {self.max_ms:g} ms)"), [m])


class _FonteEsperada(Decision):
    """A fonte do SYSCLK é a esperada e o oscilador/PLL dela está pronto."""

    def __init__(self, monitor: ClockTreeMonitor, fonte: str,
                 driver: ClockSourceDriver | None = None) -> None:
        self.monitor, self.fonte, self.driver, self.name = monitor, fonte, driver, "fonte_sysclk"

    def evaluate(self, trace: Trace) -> Verdict:
        tree = self.monitor.tree
        if tree is None:
            return Verdict(False, "árvore de clock não lida")
        origem = tree.source + (f" ← {tree.pll_src}" if tree.source.startswith("PLL") else "")
        falhas = list(tree.notes)
        if self.driver is not None and "PLL" in self.driver.errors:
            falhas.append(self.driver.errors["PLL"])
        if self.fonte != "qualquer" and tree.source != self.fonte:
            falhas.append(f"SYSCLK vem de {tree.source} (esperado {self.fonte})")
        if not tree.ready.get(tree.source, True):
            falhas.append(f"{tree.source} não está pronto (RDY=0)")
        if falhas:
            return Verdict(False, "; ".join(falhas))
        return Verdict(True, f"fonte {origem}")


class AnaliseClock(ComposedTest):
    name        = "Clock — Cristais, árvore e frequência real"
    category    = "Clock"
    description = ("Sem firmware: liga o HSE (e o LSE), mede o cristal rodando a CPU direto "
                   "nele, monta o PLL do .ioc e mede de novo. Com firmware: compara a árvore "
                   "configurada com o projeto. Valida cristais, trilhas e PLL.")
    params = {
        "modo":       Choice("Modo", (CONFIGURAR, "ler como está (com firmware)")),
        "hse_mhz":    Float("HSE / cristal (MHz)", 0.0, maximum=60.0, help=_PROJ),
        "tol_hse_pct": Float("Tolerância do HSE medido (%)", 0.5, minimum=0.0, maximum=50.0,
                             help="Limite da medida pelo SWD (~0,1 %); ppm só com instrumento"),
        "partida_hse_ms": Float("Partida máxima do HSE (ms)", 20.0, minimum=0.0, maximum=1000.0),
        "lse":        Choice("Verificar o LSE (32 kHz)", ("do projeto", "sim", "não")),
        "partida_lse_ms": Float("Partida máxima do LSE (ms)", 5000.0, minimum=0.0,
                                maximum=60_000.0),
        "fonte":      Choice("Fonte do SYSCLK", ("do projeto", "PLL1", "HSE", "HSI", "CSI",
                                                 "qualquer")),
        "sysclk_mhz": Float("SYSCLK esperado (MHz)", 0.0, maximum=1000.0, help=_PROJ),
        "cpu_mhz":    Float("CPU esperada (MHz)", 0.0, maximum=1000.0, help=_PROJ),
        "hclk_mhz":   Float("HCLK / AHB esperado (MHz)", 0.0, maximum=1000.0, help=_PROJ),
        "apb1_mhz":   Float("APB1 esperado (MHz)", 0.0, maximum=1000.0, help=_PROJ),
        "apb2_mhz":   Float("APB2 esperado (MHz)", 0.0, maximum=1000.0, help=_PROJ),
        "apb3_mhz":   Float("APB3 esperado (MHz, H7)", 0.0, maximum=1000.0, help=_PROJ),
        "apb4_mhz":   Float("APB4 esperado (MHz, H7)", 0.0, maximum=1000.0, help=_PROJ),
        "tim_mhz":    Float("Clock dos timers APB1/APB2 (MHz)", 0.0, maximum=1000.0, help=_PROJ),
        "tol_cfg_pct": Float("Tolerância da configuração (%)", 0.1, minimum=0.0, maximum=50.0),
        "medir_cpu":  Bool("Medir a frequência real da CPU (DWT)", True),
        "janela_s":   Float("Janela de medida (s)", 0.5, minimum=0.05, maximum=5.0),
        "tol_med_pct": Float("Tolerância da medida real (%)", 1.0, minimum=0.0, maximum=50.0),
        "manter":     Bool("Manter o clock configurado no fim", False,
                           help="Desmarcado: volta ao estado de reset (HSI 64 MHz)"),
    }

    def _configurar(self) -> bool:
        return self.p.modo == CONFIGURAR

    def _run(self, pal):
        if not expected_hz(self.p.hse_mhz, "HSE"):
            return self._fail("HSE desconhecido: informe 'HSE / cristal' ou importe o .ioc "
                              "no projeto (o cristal não fica em registrador)")
        if self._configurar():
            try:
                ClockConfig.from_project(project_clocks())
            except ClockError as exc:
                return self._fail(str(exc))
        return super()._run(pal)

    def build(self) -> Testbench:
        p, clocks = self.p, project_clocks()
        hse = expected_hz(p.hse_mhz, "HSE", clocks)
        self.rcc = ClockTreeMonitor(hse)
        monitors: list = [self.rcc]
        drivers: list = []
        decisions: list[Decision] = []
        self.drv = None
        step = None
        if self._configurar():
            cfg = ClockConfig.from_project(clocks)
            cfg.hse_hz = hse
            lse = p.lse == "sim" or (p.lse == "do projeto" and "LSE" in clocks)
            self.drv = ClockSourceDriver(cfg, hse, hse_bypass=cfg.hse_bypass,
                                         lse_bypass=bool(clocks.get("LSE_BYPASS")),
                                         keep=p.manter)
            drivers.append(self.drv)
            decisions.append(_Partida(self.drv, "HSE", p.partida_hse_ms))
            if lse:
                decisions.append(_Partida(self.drv, "LSE", p.partida_lse_ms))
            stimulus = _Sequencia(self.drv.name, lse)
            step = PLL_STEP
            fonte = "PLL1"
        else:
            stimulus = Sample(1)
            fonte = clocks.get("fonte", "qualquer") if p.fonte == "do projeto" else p.fonte
        if p.fonte not in ("do projeto",):
            fonte = p.fonte
        decisions.insert(0, _FonteEsperada(self.rcc, fonte, self.drv))

        esperados = {"SYSCLK": p.sysclk_mhz, "CPU": p.cpu_mhz, "HCLK": p.hclk_mhz,
                     "APB1": p.apb1_mhz, "APB2": p.apb2_mhz, "APB3": p.apb3_mhz,
                     "APB4": p.apb4_mhz, "TIM_APB1": p.tim_mhz, "TIM_APB2": p.tim_mhz}
        self.verificados = []
        for key, mhz in esperados.items():
            hz = expected_hz(mhz, key, clocks)
            if hz:
                self.verificados.append(key)
                decisions.append(WithinTolerance("rcc", hz, tol_pct=p.tol_cfg_pct, key=key,
                                                 metric=f"clk_{key.lower()}_hz", unit="Hz",
                                                 fmt=_mhz, step=step))
        self.cpu = None
        self.cpu_hz = expected_hz(p.cpu_mhz, "CPU", clocks)
        if p.medir_cpu:
            self.cpu = CpuClockMonitor(p.janela_s, _sram_base())
            monitors.append(self.cpu)
            if self._configurar():
                decisions.append(WithinTolerance(
                    "cpu_medido", hse, tol_pct=p.tol_hse_pct, metric="clk_hse_medido_hz",
                    unit="Hz", label="HSE medido", fmt=_mhz, step=HSE_STEP))
            if self.cpu_hz:
                decisions.append(WithinTolerance(
                    "cpu_medido", self.cpu_hz, tol_pct=p.tol_med_pct,
                    metric="clk_cpu_medido_hz", unit="Hz", label="CPU medida", fmt=_mhz,
                    step=step))
        return Testbench(drivers, monitors, stimulus, decisions)

    def summary(self, trace, verdicts) -> str:
        partes = []
        if self.drv is not None:
            for osc in ("HSE", "LSE"):
                if osc in self.drv.startup_ms:
                    partes.append(f"{osc} partiu em {self.drv.startup_ms[osc]:.1f} ms")
            medido = [o.observed.get("cpu_medido") for o in trace.observations
                      if o.label == HSE_STEP]
            if medido and medido[0]:
                hse = self.rcc.hse_hz
                partes.append(f"HSE medido {_mhz(medido[0])} "
                              f"({(medido[0] / hse - 1) * 100:+.2f} % do cristal)")
        tree = self.rcc.tree
        if tree is not None:
            partes += [f"SYSCLK {_mhz(tree.sysclk)} ({verdicts[0].message})",
                       f"CPU {_mhz(tree.cpu)}", f"HCLK {_mhz(tree.hclk)}"]
            partes += [f"{k} {_mhz(v)}" for k, v in sorted(tree.apb.items())]
        if self.cpu is not None:
            serie = trace.series("cpu_medido")
            if serie and serie[-1] and self.cpu_hz:
                partes.append(f"CPU medida {_mhz(serie[-1])} "
                              f"({(serie[-1] / self.cpu_hz - 1) * 100:+.2f} %)")
            elif self.cpu.error:
                partes.append(f"medida indisponível: {self.cpu.error}")
        if not self.verificados:
            partes.append("nenhum valor esperado (importe o .ioc ou preencha os parâmetros)")
        falhas = [v.message for v in verdicts if v.ok is False]
        return ("FALHAS: " + "; ".join(falhas) + " | " if falhas else "") + ", ".join(partes)


# ── Clock externo num pino (ex.: REF_CLK do PHY, que vem do cristal do PHY) ──

class FrequenciaPino(BuiltinTest):
    """Conta bordas de subida no pino com o contador de 32 bits do TIM2/TIM5.

    Modo de clock externo 1 (SMCR.SMS=111) com TI1FP1/TI2FP2: o contador soma uma
    unidade por borda; f = Δcontador / Δt, com Δt pelo relógio do PC (latência de
    uma leitura SWD sobre a janela: ~0,1 % com 0,5 s). A entrada é sincronizada
    pelo clock do timer: precisa de f_tim acima de ~2,5 x a frequência medida,
    por isso o PLL do projeto é montado durante a medida (e desfeito no fim).
    """

    name        = "Clock — Frequência de um clock externo num pino"
    category    = "Clock"
    description = ("Conta as bordas de um clock que chega a um pino com entrada TIM2/TIM5 "
                   "(CH1/CH2), ex.: REF_CLK de 50 MHz do PHY, gerado pelo cristal de 25 MHz "
                   "do PHY. Sem firmware; restaura timer, pino e clock no fim.")
    params = {
        "pino":         Signals("Pino com o clock", types=(), max_count=1),
        "esperado_mhz": Float("Frequência esperada (MHz)", 50.0, minimum=0.001, maximum=200.0),
        "tol_pct":      Float("Tolerância (%)", 0.5, minimum=0.0, maximum=50.0),
        "janela_s":     Float("Janela de contagem (s)", 0.5, minimum=0.05, maximum=10.0),
        "leituras":     Int("Leituras", 3, minimum=1, maximum=20),
        "pll_projeto":  Bool("Montar o PLL do projeto (timer rápido)", True),
    }

    def _run(self, pal) -> TestResult:
        import time

        from hal import afmap
        from hal.clock import H7ClockControl, clock_tree, timer_apb
        from hal.common import enable_clock, family, restore_pin, set_af, snapshot_pin

        p, s = self.p, self.p.pino[0]
        sigs = afmap.signals(pal.device.name, s.port, s.pin)
        cand = [(sig, af) for sig, af in sorted(sigs.items())
                if re.fullmatch(r"TIM[25]_CH[12]", sig)]
        if not cand:
            return self._fail(f"{s.name} (P{s.port[-1]}{s.pin}) sem TIM2/TIM5 CH1/CH2: "
                              "o contador de 32 bits não alcança esse pino")
        sig, af = cand[0]
        tim, ch = sig.split("_CH")[0], int(sig[-1])
        clocks = project_clocks()
        ctl = None
        snap = snapshot_pin(pal, s.port, s.pin)
        enable_clock(pal, tim)
        regs = ("CR1", "SMCR", "CCMR1_Output", "CCER", "PSC", "ARR")
        saved = {r: pal.read_reg(tim, r) for r in regs}
        try:
            if p.pll_projeto:
                ctl = H7ClockControl(pal)
                ctl.use_pll(ClockConfig.from_project(clocks))
            f_tim = clock_tree(pal, float(clocks.get("HSE", 0.0))).timers[
                timer_apb(family(pal), tim)]
            esperado = p.esperado_mhz * 1e6
            if esperado * 2.5 > f_tim:
                return self._fail(f"{tim} a {_mhz(f_tim)} não conta {_mhz(esperado)} "
                                  "(precisa de f_tim > 2,5 x f): monte o PLL do projeto")
            set_af(pal, s.port, s.pin, af, speed=0)
            pal.write_reg(tim, "CR1", 0)
            pal.write_reg(tim, "PSC", 0)
            pal.write_reg(tim, "ARR", 0xFFFFFFFF)
            pal.write_reg(tim, "CCMR1_Output", 0b01 << (0 if ch == 1 else 8))   # CCxS = TIx
            pal.write_reg(tim, "CCER", 0)                                       # borda de subida
            pal.write_reg(tim, "SMCR", 0b111 | (0b101 if ch == 1 else 0b110) << 4)
            pal.write_reg(tim, "EGR", 1)
            pal.write_reg(tim, "CR1", 1)

            def stamped() -> tuple[float, int]:
                t0 = time.perf_counter()
                c = pal.read_reg(tim, "CNT")
                return (t0 + time.perf_counter()) / 2, c

            amostras = []
            for _ in range(p.leituras):
                t0, c0 = stamped()
                time.sleep(p.janela_s)
                t1, c1 = stamped()
                amostras.append(((c1 - c0) & 0xFFFFFFFF) / (t1 - t0))
        finally:
            pal.write_reg(tim, "CR1", 0)
            for r in regs:
                if r != "CR1":
                    pal.write_reg(tim, r, saved[r])
            pal.write_reg(tim, "CR1", saved["CR1"])
            restore_pin(pal, snap)
            if ctl:
                ctl.restore()
        media = sum(amostras) / len(amostras)
        tol = esperado * p.tol_pct / 100
        ms = MeasurementSet()
        ms.add(Measurement(f"freq_{s.name}_hz", media, "Hz", samples=amostras,
                           limit_min=esperado - tol, limit_max=esperado + tol, nominal=esperado,
                           description=f"{s.name}: bordas contadas por {tim}_CH{ch} "
                                       f"(f_tim {_mhz(f_tim)})"))
        erro = (media - esperado) / esperado * 100
        texto = f"{s.name}: {_mhz(media)} ({erro:+.3f} % de {_mhz(esperado)}, {tim}_CH{ch})"
        if media == 0:
            return self._fail(f"{s.name}: nenhuma borda — clock ausente (cristal/oscilador "
                              f"parado ou chip em reset)", measurements=ms)
        if abs(media - esperado) > tol:
            return self._fail(texto, measurements=ms)
        return self._pass(texto, measurements=ms)


# ── Frequência gerada pelo testador e medida pelo operador (instrumento) ─────

class GeradorFrequenciaOperador(BuiltinTest):
    """Gera onda quadrada num pino com canal de timer e pede a medida ao operador.

    Para cada frequência da lista: o timer passa a gerar o sinal e o teste para
    num diálogo (tests_builtin.operator) até o operador digitar a frequência
    medida no instrumento — ou clicar em "Prosseguir sem medir". A medida é
    comparada com a frequência realmente programada (PSC/ARR), não com a pedida.
    Valida o caminho completo até o ponto medido (buffers, conectores).
    """

    name        = "Clock — Gerar frequência e conferir no instrumento"
    category    = "Clock"
    description = ("O testador gera uma onda quadrada no pino (timer em PWM) em cada frequência "
                   "da lista e pede ao operador a frequência medida no osciloscópio ou "
                   "frequencímetro; o sinal segue ligado enquanto o diálogo está aberto. "
                   "Etapas sem medida (Prosseguir) ficam registradas como não verificadas.")
    params = {
        "pino":        Signals("Pino de saída", types=(), max_count=1),
        "frequencias": Text("Frequências", "1k, 100k, 1M", "ex.: 1k, 100k, 1M (k, M)"),
        "duty_pct":    Float("Ciclo de trabalho (%)", 50.0, minimum=1.0, maximum=99.0),
        "tol_pct":     Float("Tolerância da medida (%)", 1.0, minimum=0.0, maximum=50.0),
        "ponto":       Text("Onde medir", "no pino de saída",
                            "ex.: no conector BNC de saída"),
        "pll_projeto": Bool("Montar o PLL do projeto (timer a partir do cristal)", True,
                            help="Sem PLL o timer roda no HSI (±1 % de fábrica)"),
    }

    def _run(self, pal) -> TestResult:
        from hal import afmap
        from hal.clock import H7ClockControl, clock_tree, timer_apb
        from hal.common import family, has_register, restore_pin, set_af, snapshot_pin
        from hal.tim import PwmChannel
        from tests_builtin.operator import MeasurementRequest, ask_measurement
        from tests_builtin.params import fmt_hz, parse_freqs

        p, s = self.p, self.p.pino[0]
        try:
            freqs = parse_freqs(p.frequencias)
        except ValueError as exc:
            return self._fail(str(exc))
        if not freqs:
            return self._fail("informe ao menos uma frequência")
        sigs = afmap.signals(pal.device.name, s.port, s.pin)
        cand = [(sig, af) for sig, af in sorted(sigs.items())
                if (m := re.fullmatch(r"(TIM\d+)_CH\d", sig))
                and has_register(pal, m.group(1), "CCER")]
        if not cand:
            return self._fail(f"{s.name} (P{s.port[-1]}{s.pin}) sem canal de timer (TIMx_CHy)")
        sig, af = cand[0]
        tim, ch = sig.split("_CH")[0], int(sig[-1])
        clocks = project_clocks()
        ctl, pwm = None, None
        snap = snapshot_pin(pal, s.port, s.pin)
        passos, medidas, puladas, fora = [], [], [], []
        ms = MeasurementSet()
        try:
            if p.pll_projeto:
                ctl = H7ClockControl(pal)
                ctl.use_pll(ClockConfig.from_project(clocks))
            f_tim = clock_tree(pal, float(clocks.get("HSE", 0.0))).timers[
                timer_apb(family(pal), tim)]
            pwm = PwmChannel(pal, tim, ch, f_tim)
            set_af(pal, s.port, s.pin, af, speed=3)
            for i, f in enumerate(freqs, 1):
                if f > f_tim / 2:
                    puladas.append(f"{fmt_hz(f)} (acima de f_tim/2)")
                    continue
                st = pwm.generate(f, p.duty_pct / 100 / f)
                ans = ask_measurement(MeasurementRequest(
                    title=f"{s.name}: {fmt_hz(st.freq_hz)}",
                    instruction=(f"O testador está gerando {fmt_hz(st.freq_hz)} "
                                 f"({p.duty_pct:g} % de ciclo) em {s.name} ({tim}_CH{ch}). "
                                 f"Meça a frequência {p.ponto} e digite o valor. O sinal fica "
                                 "ligado até você confirmar ou prosseguir."),
                    quantity="Frequência", unit="Hz", nominal=st.freq_hz,
                    step=f"{i} de {len(freqs)}"))
                if ans.skipped or ans.value is None:
                    puladas.append(fmt_hz(st.freq_hz))
                    passos.append([str(i), fmt_hz(f), "", f"{fmt_hz(st.freq_hz)} em {tim}_CH{ch}",
                                   f"não medida ({ans.note})" if ans.note else "não medida"])
                    continue
                erro = (ans.value - st.freq_hz) / st.freq_hz * 100
                tol = st.freq_hz * p.tol_pct / 100
                ms.add(Measurement(f"freq_{s.name}_{fmt_hz(f).replace(' ', '')}", ans.value, "Hz",
                                   limit_min=st.freq_hz - tol, limit_max=st.freq_hz + tol,
                                   nominal=st.freq_hz,
                                   description=f"{s.name}: medida pelo operador {p.ponto}"
                                               + (f" ({ans.note})" if ans.note else "")))
                medidas.append(f"{fmt_hz(st.freq_hz)} → {fmt_hz(ans.value)} ({erro:+.2f} %)")
                if abs(erro) > p.tol_pct:
                    fora.append(medidas[-1])
                passos.append([str(i), fmt_hz(f), "", f"{fmt_hz(st.freq_hz)} em {tim}_CH{ch}",
                               f"medido {fmt_hz(ans.value)} ({erro:+.2f} %)"
                               + (f" — {ans.note}" if ans.note else "")])
        finally:
            if pwm is not None:
                pwm.restore()
            restore_pin(pal, snap)
            if ctl:
                ctl.restore()
        self.audit["passos"] = passos
        resumo = "; ".join(medidas) or "nenhuma medida"
        if puladas:
            resumo += " | sem medida: " + ", ".join(puladas)
        if not medidas:
            return TestResult(self.name, TestStatus.SKIP,
                              f"{s.name}: nenhuma frequência medida pelo operador | {resumo}",
                              measurements=ms)
        if fora:
            return self._fail(f"{s.name}: fora de ±{p.tol_pct:g} %: " + "; ".join(fora)
                              + " | " + resumo, measurements=ms)
        return self._pass(f"{s.name}: {resumo}", measurements=ms)
