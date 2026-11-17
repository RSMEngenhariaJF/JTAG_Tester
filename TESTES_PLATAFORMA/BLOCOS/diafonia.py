"""Bloco de diafonia (crosstalk) — influência de um pino oscilando sobre os demais.

Para cada pino agressor e cada frequência da lista:

    agressor  oscila pela melhor fonte disponível no pino:
              MCO (PA8/PC9, até SYSCLK/2) → canal de timer (até f_tim/2) → laço de CPU
    vítimas   todos os outros pinos (ou só os vizinhos no encapsulamento) como
              entrada com pull-down e depois pull-up internos (~40 kΩ, pior caso)
    detecção  borda nas linhas EXTI (latch assíncrono), em grupos de 16 pinos
    linha de base  o mesmo grupo com o agressor parado: vítima que já comuta sozinha
              (sinal externo, ex. REF_CLK do PHY) é marcada e não conta como diafonia

Resultado: pares agressor → vítima com a menor frequência em que houve influência.
Sem firmware: o testador monta o PLL do projeto (frequências altas de timer/MCO),
grava o laço de CPU na SRAM e restaura clocks, portas, EXTI e SRAM no fim.

Genérico: pinos vêm do encapsulamento (devices/<chip>/package.json, gerado por
tools/gerar_af.py) e as fontes do mapa de AF; o projeto só dá nomes aos pinos e
diz quais são entradas (que não devem ser forçadas como saída).
"""

from __future__ import annotations

import re
import time

from core.analysis.metrics import Measurement, MeasurementSet
from hal import afmap
from hal.clock import ClockConfig, ClockError, H7ClockControl, clock_tree, timer_apb
from hal.common import family, has_register
from hal.crosstalk import (
    CpuAggressor,
    CpuCode,
    ExtiScanner,
    GpioBackup,
    McoAggressor,
    TimerAggressor,
    mco_of,
    parse_pin,
    pin_name,
    set_inputs,
)
from tests_builtin.base import BuiltinTest, TestResult
from tests_builtin.params import Bool, Choice, Float, Int, Text, fmt_hz, parse_freqs

FONTES = ("automática (MCO, timer ou CPU)", "só clock (MCO/timer)", "só CPU (IO)")
VITIMAS = ("todos os pinos", "vizinhos no encapsulamento")
PULLS = {"pull-down e pull-up": ("pull-down", "pull-up"), "pull-down": ("pull-down",),
         "pull-up": ("pull-up",)}
# Funções que são entradas dirigidas por outro chip: não forçar como saída
_ENTRADAS = re.compile(r"^(RX|RXD\d?|CRS_DV|REF_CLK|COL|CRS|RX_ER|RX_DV|MISO|CTS)$")
def _pin_list(text: str, project_names: dict[str, str]) -> set[str]:
    """Nomes de pino ('PA8') ou de sinal do projeto ('rele_1') → {'PA8', ...}."""
    out = set()
    for tok in re.split(r"[,;\s]+", text.strip()):
        if not tok:
            continue
        name = project_names.get(tok.lower(), tok.upper())
        parse_pin(name)                                   # valida
        out.add(name)
    return out


class Diafonia(BuiltinTest):
    name        = "Diafonia (crosstalk) entre pinos"
    category    = "Integridade de sinal"
    description = ("Um pino oscila (MCO, timer ou laço de CPU) de kHz até 200 MHz; os demais "
                   "ficam como entrada com pull interno e o EXTI registra qualquer borda. "
                   "Aponta pares de trilhas/pinos acoplados. Sem firmware; restaura tudo no fim.")
    params = {
        "pinos":      Text("Pinos", "todos", "todos | lista: PA8, PB6, rele_1..."),
        "excluir":    Text("Excluir (nem agressor nem vítima)", "PA13, PA14, PH0, PH1, PC14, PC15",
                           "debug (SWD) e cristais por padrão"),
        "nao_agressores": Text("Só como vítima (não oscilar)", "",
                               "pinos que acionam relés, habilitam fontes etc."),
        "proteger_entradas": Bool("Não oscilar entradas do projeto", True,
                                  help="GPIO_Input e RX/RXD/CRS_DV/REF_CLK/MISO do Pinout "
                                       "(evita disputa com o chip que dirige o pino)"),
        "frequencias": Text("Frequências", "1k, 100k, 1M, 10M, 25M, 50M, 100M, 200M",
                            "ex.: 1k, 1M, 100M (k, M)"),
        "fontes":     Choice("Fonte do agressor", FONTES),
        "vitimas":    Choice("Vítimas", VITIMAS),
        "vizinhanca": Int("Vizinhança (± pinos no encapsulamento)", 4, minimum=1, maximum=72),
        "pulls":      Choice("Pull das vítimas", tuple(PULLS)),
        "permanencia_ms": Float("Tempo por grupo e frequência (ms)", 10.0, minimum=1.0,
                                maximum=1000.0),
        "pll_projeto": Bool("Montar o PLL do projeto (frequências altas)", True,
                            help="Sem PLL: HSI 64 MHz, timers até 32 MHz e sem 200 MHz"),
        "limite":     Int("Pares com influência aceitos", 0, minimum=0, maximum=10_000),
    }

    # ── Seleção ───────────────────────────────────────────────────────────

    def _project(self):
        from core.project.config import get_active_project
        proj = get_active_project()
        names, inputs = {}, set()
        for label, pd in (proj.pins.items() if proj else []):
            pname = pin_name(pd.port, pd.pin)
            names[label.lower()] = pname
            per = pd.peripheral
            if "GPIO_INPUT" in (pd.description or "").upper() or \
                    (per and _ENTRADAS.match((per.role or "").upper())):
                inputs.add(pname)
        labels = {v: k for k, v in names.items()}
        return proj, names, labels, inputs

    def _sram_base(self) -> int | None:
        from core.board.config import get_active_board
        try:
            return get_active_board().sram_base
        except Exception:
            return None

    # ── Execução ──────────────────────────────────────────────────────────

    def _run(self, pal) -> TestResult:
        p = self.p
        if family(pal) != "H7" or not has_register(pal, "EXTI", "CPUPR1"):
            return self._fail("diafonia implementada para o STM32H7 (EXTI/MCO/TIM do H7)")
        package = afmap.package_pins(pal.device.name)
        if not package:
            return self._fail(f"sem devices/{pal.device.name.lower()}/package.json: gere com "
                              "tools/gerar_af.py <MCU> devices/<chip>")
        try:
            freqs = parse_freqs(p.frequencias)
            proj, names, labels, inputs = self._project()
            excluir = _pin_list(p.excluir, names)
            so_vitima = _pin_list(p.nao_agressores, names)
            pinos = (set(package) if p.pinos.strip().lower() in ("", "todos")
                     else _pin_list(p.pinos, names))
        except ValueError as exc:
            return self._fail(str(exc))
        fora = sorted(pinos - set(package))
        if fora:
            return self._fail(f"pinos fora do encapsulamento: {', '.join(fora)}")
        pinos -= excluir
        agressores = sorted(pinos - so_vitima - (inputs if p.proteger_entradas else set()),
                            key=lambda n: package[n])
        if not freqs or not agressores:
            return self._fail("nenhuma frequência ou nenhum pino agressor selecionado")

        nome = lambda n: f"{n} ({labels[n]})" if n in labels else n        # noqa: E731
        ports = [parse_pin(n)[0] for n in pinos]
        backup = GpioBackup(pal, ports)
        scanner = ExtiScanner(pal)
        ctl, code, notas = None, None, []
        try:
            if p.pll_projeto:
                try:
                    ctl = H7ClockControl(pal)
                    ctl.use_pll(ClockConfig.from_project(proj.clocks if proj else {}))
                except ClockError as exc:
                    notas.append(f"PLL do projeto não montado ({exc}); seguindo no HSI")
                    if ctl:
                        ctl.restore()
                    ctl = None
            hse = float((proj.clocks if proj else {}).get("HSE", 0.0))
            tree = clock_tree(pal, hse)
            if p.fontes != FONTES[1]:
                base = self._sram_base()
                if base is None:
                    notas.append("placa sem sram_base: agressor por CPU desabilitado")
                else:
                    try:
                        code = CpuCode(pal, base)
                    except RuntimeError as exc:
                        notas.append(f"agressor por CPU desabilitado: {exc}")
            return self._sweep(pal, package, sorted(pinos, key=lambda n: package[n]), agressores,
                               freqs, tree, hse, code, scanner, nome, notas)
        finally:
            if code:
                code.restore()
            scanner.restore()
            backup.restore()
            if ctl:
                ctl.restore()

    def _sources(self, pal, pname: str, tree, hse: float, code) -> list:
        """Fontes do agressor, em ordem de preferência."""
        p, (port, pin) = self.p, parse_pin(pname)
        out = []
        if p.fontes != FONTES[2]:
            which = mco_of(port, pin)
            if which:
                pll1 = tree.plls.get("PLL1", {})
                out.append(McoAggressor(pal, which, {
                    "SYSCLK": tree.sysclk, "PLL1P": pll1.get("p", 0.0),
                    "PLL1Q": pll1.get("q", 0.0), "HSE": hse if tree.ready.get("HSE") else 0.0,
                    "HSI": 64e6, "HSI48": 0.0, "CSI": 0.0}))     # HSI48/CSI desligados no reset
            fam = family(pal)
            for sig, af in sorted(afmap.signals(pal.device.name, port, pin).items()):
                m = re.fullmatch(r"(TIM\d+)_CH(\d)", sig)
                if not m or not has_register(pal, m.group(1), "CCER"):
                    continue
                try:
                    f_tim = tree.timers[timer_apb(fam, m.group(1))]
                except LookupError:
                    continue
                out.append(TimerAggressor(pal, port, pin, m.group(1), int(m.group(2)), af, f_tim))
                break
        if code is not None and p.fontes != FONTES[1]:
            out.append(CpuAggressor(pal, port, pin, code, tree.cpu))
        return out

    @staticmethod
    def _choose(sources: list, freq: float):
        """Primeira fonte que gera `freq`; (fonte, plano) ou (None, motivo)."""
        motivos = []
        for src in sources:
            plan = src.prepare(freq)
            if plan.actual is not None:
                return src, plan
            motivos.append(f"{plan.method}: {plan.note}")
        return None, "; ".join(motivos) or "sem fonte"

    def _sweep(self, pal, package, pinos, agressores, freqs, tree, hse, code, scanner, nome,
               notas):
        p = self.p
        t0 = time.perf_counter()
        pulls = PULLS[p.pulls]
        dwell = p.permanencia_ms / 1000
        pares: dict[tuple[str, str], dict] = {}          # (agressor, vítima) → 1ª ocorrência
        ativas: set[str] = set()                           # comutam sem agressor
        inalcancaveis: dict[float, set[str]] = {}
        atingidas: list[float] = []
        passos = []
        for k, agr in enumerate(agressores, 1):
            if p.vitimas == VITIMAS[1]:
                vit = [n for n in pinos
                       if n != agr and abs(package[n] - package[agr]) <= p.vizinhanca]
            else:
                vit = [n for n in pinos if n != agr]
            vit_pins = [parse_pin(n) for n in vit]
            groups = scanner.groups(vit_pins)
            sources = self._sources(pal, agr, tree, hse, code)
            aplicado, achados = [], []
            for pull in pulls:
                set_inputs(pal, vit_pins, pull)
                base = []
                for g in groups:                            # linha de base: agressor parado
                    mask = scanner.arm(g)
                    time.sleep(dwell)
                    base.append({pin_name(*v) for v in scanner.pending(g, mask)})
                ativas.update(*base)
                for f in freqs:
                    src, plan = self._choose(sources, f)
                    if src is None:
                        inalcancaveis.setdefault(f, set()).add(agr)
                        if pull == pulls[0]:
                            aplicado.append(f"{fmt_hz(f)}: não atingível")
                        continue
                    if pull == pulls[0]:
                        aplicado.append(f"{fmt_hz(f)} → {fmt_hz(plan.actual)} {plan.method}")
                        atingidas.append(plan.actual)
                    for g, b in zip(groups, base, strict=True):
                        mask = scanner.arm(g)
                        src.start()
                        time.sleep(dwell)
                        src.stop()
                        for v in scanner.pending(g, mask):
                            vn = pin_name(*v)
                            if vn in b:
                                continue
                            key = (agr, vn)
                            if key not in pares or plan.actual < pares[key]["f"]:
                                pares[key] = {"f": plan.actual, "fonte": plan.method,
                                              "pull": pull}
                            achados.append(f"{nome(vn)} @ {fmt_hz(plan.actual)} ({pull})")
                    scanner.clear(0xFFFF)
            for s in sources:
                s.release()
            passos.append([str(k), f"agressor {nome(agr)}",
                           f"{(time.perf_counter() - t0) * 1000:.0f}",
                           "; ".join(aplicado),
                           ("influência em: " + ", ".join(sorted(set(achados))))
                           if achados else f"nenhuma influência em {len(vit)} vítimas"])

        # ── Resultado ─────────────────────────────────────────────────────
        reais = {k: v for k, v in pares.items() if k[1] not in ativas}
        self.audit["passos"] = passos
        ms = MeasurementSet()
        ms.add(Measurement("diafonia_pares", float(len(reais)), "pares", limit_max=float(p.limite),
                           nominal=0.0,
                           description="pares agressor→vítima com borda detectada (exceto "
                                       "vítimas que comutam sozinhas)"))
        for f in sorted({v["f"] for v in reais.values()}):
            n = sum(1 for v in reais.values() if v["f"] == f)
            ms.add(Measurement(f"diafonia_pares_desde_{fmt_hz(f).replace(' ', '')}", float(n),
                               "pares", description=f"pares cuja menor frequência com "
                                                    f"influência foi {fmt_hz(f)}"))
        ms.add(Measurement("diafonia_vitimas_ativas", float(len(ativas)), "pinos",
                           description="pinos que comutam sem agressor (sinal externo): "
                                       + (", ".join(sorted(ativas)) or "nenhum")))
        if atingidas:
            ms.add(Measurement("diafonia_f_max_hz", max(atingidas), "Hz",
                               description="maior frequência de agressor gerada"))
        resumo = [f"{len(agressores)} agressores, {len(freqs)} frequências, "
                  f"{len(PULLS[p.pulls])} pull(s)"]
        if inalcancaveis:
            resumo.append("não atingível: " + "; ".join(
                f"{fmt_hz(f)} em {len(v)} pinos" for f, v in sorted(inalcancaveis.items())))
        if ativas:
            resumo.append("comutam sozinhas (ignoradas): " + ", ".join(sorted(ativas)))
        resumo += notas
        lista = ", ".join(f"{nome(a)}→{nome(v)} ≥{fmt_hz(d['f'])}"
                          for (a, v), d in sorted(reais.items(), key=lambda kv: kv[1]["f"])[:20])
        if len(reais) > 20:
            lista += f" … (+{len(reais) - 20})"
        if len(reais) > p.limite:
            return self._fail(f"{len(reais)} pares com influência: {lista} | " + " | ".join(resumo),
                              measurements=ms)
        return self._pass(("sem influência detectada" if not reais else
                           f"{len(reais)} pares (aceitos ≤ {p.limite}): {lista}")
                          + " | " + " | ".join(resumo), measurements=ms)
