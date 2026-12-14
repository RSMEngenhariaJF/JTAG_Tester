"""Bloco — glitch / bounce em entrada digital com gerador de funções.

O gerador cadastrado (aba Instrumentos, função "gerador") produz, a cada
disparo por software, uma rajada de N ciclos (quadrada ou pulso) no pino de
entrada — simula o repique de um botão ou ruído na linha. O bloco lê pela
sonda um contador do firmware (variável incrementada a cada evento lógico,
ex.: ``g_botao_eventos``) antes e depois de cada rajada e compara com o
esperado: um firmware com debounce conta 1 evento por rajada; sem debounce,
conta N (ou 2N, se reagir às duas bordas).

Reprova se alguma rajada gerar mais que ``max_eventos`` ou menos que
``eventos_esperados``.

Opcional: com um osciloscópio cadastrado (função "osc") e o nome informado,
captura a primeira rajada no pino como evidência (forma de onda em CSV e nº de
bordas vistas), conferindo que o gerador entregou o que foi pedido.

Segurança: o gerador é posto em carga de alta impedância (níveis programados =
níveis no pino) e o bloco recusa nível alto acima de ``v_max_entrada`` ou nível
baixo abaixo de -0,3 V. A saída do gerador é SEMPRE desligada no fim
(try/finally). Ligar a saída pode, por si só, gerar uma borda: a leitura de
referência é feita depois disso.

Ainda não validado em bancada: lógica conferida só com gerador e alvo
simulados (tests/unit/test_robustez_instrumentos.py). O nível de repouso entre
rajadas depende do gerador — conferir no osciloscópio.
"""

import time
from typing import Any

from core.analysis.evidence import csv_text, evidence_dir, save_evidence
from core.analysis.metrics import Measurement, MeasurementSet
from core.firmware.blockkit import ELF_HELP, firmware_audit, load_firmware, table
from core.firmware.elf import ElfError
from core.firmware.expr import read_scalar
from core.instruments.robustez import (
    counter_bits,
    counter_delta,
    instruments_table,
    integer_counter,
)
from core.instruments.roles import (
    UnsupportedModelError,
    get_function_generator,
    get_oscilloscope,
    usage_record,
)
from tests_builtin.base import BuiltinTest, TestResult
from tests_builtin.params import Choice, Float, Int, Text

_V_MIN_ENTRADA = -0.3


class RobustezBounceEntrada(BuiltinTest):
    """Rajada de bordas numa entrada e contagem de eventos pelo firmware."""

    name        = "Robustez — Glitch/bounce em entrada"
    category    = "Robustez"
    description = ("O gerador de funções aplica rajadas de N bordas no pino de entrada "
                   "(repique de botão, ruído) e o bloco compara o contador de eventos do "
                   "firmware antes e depois de cada rajada com o número esperado de eventos "
                   "lógicos. Reprova se o firmware contar eventos a mais (ou a menos). "
                   "Captura opcional da rajada no osciloscópio.")
    params = {
        "elf":       Text(".elf (opcional)", "", "vazio = .elf do projeto", help=ELF_HELP),
        "gerador":   Text("Gerador (nome na aba Instrumentos)", "gerador"),
        "canal_gerador": Int("Canal do gerador", 1, minimum=1, maximum=2),
        "contador":  Text("Contador de eventos do firmware", "g_botao_eventos",
                          "ex.: g_botao_eventos",
                          help="Variável inteira incrementada a cada evento lógico (ISR da "
                               "borda ou evento já com debounce)."),
        "forma":     Choice("Forma das bordas", ("quadrada", "pulso"), "quadrada"),
        "frequencia_hz": Float("Frequência das bordas na rajada", 10_000.0, minimum=0.1,
                               maximum=50e6, unit="Hz"),
        "largura_us": Float("Largura do pulso (forma pulso)", 5.0, minimum=0.01,
                            maximum=1e6, unit="µs"),
        "pulsos":    Int("Ciclos por rajada (N)", 10, minimum=1, maximum=100_000),
        "nivel_alto_v": Float("Nível alto", 3.3, minimum=-10.0, maximum=20.0, unit="V"),
        "nivel_baixo_v": Float("Nível baixo", 0.0, minimum=-10.0, maximum=20.0, unit="V"),
        "v_max_entrada": Float("Tensão máxima segura da entrada", 3.6, minimum=0.5,
                               maximum=20.0, unit="V",
                               help="Recusa nível alto acima deste valor (pino 5 V tolerante "
                                    "ou não: conferir no datasheet)."),
        "eventos_esperados": Int("Eventos esperados por rajada", 1, minimum=0,
                                 maximum=1_000_000),
        "max_eventos": Int("Máximo de eventos aceito por rajada", 1, minimum=0,
                           maximum=1_000_000),
        "rajadas":   Int("Rajadas (repetições)", 5, minimum=1, maximum=1000),
        "espera_ms": Int("Espera após a rajada antes de ler", 100, minimum=0, maximum=60_000,
                         unit="ms", help="Cobre o tempo de debounce do firmware."),
        "osciloscopio": Text("Osciloscópio para evidência (vazio = sem captura)", "",
                             "ex.: osc"),
        "canal_osc": Int("Canal do osciloscópio no pino", 1, minimum=1, maximum=4),
    }

    def _run(self, pal: Any) -> TestResult:
        p = self.p
        mem = pal.mem
        hi, lo = p.nivel_alto_v, p.nivel_baixo_v
        if hi > p.v_max_entrada:
            return self._fail(f"recusado: nível alto {hi:g} V acima do máximo seguro da "
                              f"entrada ({p.v_max_entrada:g} V)")
        if lo < _V_MIN_ENTRADA:
            return self._fail(f"recusado: nível baixo {lo:g} V abaixo de {_V_MIN_ENTRADA:g} V")
        if hi <= lo:
            return self._fail("o nível alto precisa ser maior que o baixo")
        if p.max_eventos < p.eventos_esperados:
            return self._fail("o máximo de eventos precisa ser ≥ eventos esperados")
        largura_s = p.largura_us * 1e-6
        if p.forma == "pulso" and largura_s >= 1 / p.frequencia_hz:
            return self._fail("a largura do pulso precisa ser menor que o período")
        try:
            ger = get_function_generator(p.gerador)
        except UnsupportedModelError as exc:
            return self._fail(str(exc))
        if ger is None:
            return self._skip(f"Gerador de funções '{p.gerador}' não conectado (aba "
                              "Instrumentos): o teste de bounce precisa do gerador no pino")
        try:
            image = load_firmware(p.elf)
            loc = integer_counter(image, p.contador, mem)
        except (ValueError, KeyError, ElfError) as exc:
            return self._fail(str(exc))
        self.audit["firmware"] = firmware_audit(image, mem)
        trace = [usage_record(p.gerador, ger, "gerador")]
        notas = []
        osc = None
        if p.osciloscopio.strip():
            try:
                osc = get_oscilloscope(p.osciloscopio.strip())
            except UnsupportedModelError as exc:
                notas.append(f"osciloscópio: {exc}")
            if osc is None and not notas:
                notas.append(f"osciloscópio '{p.osciloscopio}' não conectado: sem captura")
            if osc is not None:
                trace.append(usage_record(p.osciloscopio.strip(), osc, "osciloscópio"))
        self.audit["instrumentos"] = trace

        ch = p.canal_gerador
        bits = counter_bits(loc)
        amp, off = hi - lo, (hi + lo) / 2
        duracao_s = p.pulsos / p.frequencia_hz

        def ler() -> int:
            return int(read_scalar(mem, loc))

        passos: list[list[str]] = []
        linhas: list[list[object]] = []
        deltas: list[int] = []
        captura: tuple[int, int] | None = None
        t_ini = time.perf_counter()
        try:
            ger.output(False, ch)
            ger.set_high_z(ch)
            if p.forma == "pulso":
                ger.set_pulse(p.frequencia_hz, largura_s, amp, off, ch)
            else:
                ger.set_square(p.frequencia_hz, amp, off, ch)
            ger.set_burst(p.pulsos, ch)
            ger.output(True, ch)
            time.sleep(p.espera_ms / 1000)              # borda de ligar a saída já contada
            passos.append(["1", "Gerador", "0",
                           f"{p.forma} {p.frequencia_hz:g} Hz, {lo:g}..{hi:g} V, rajada de "
                           f"{p.pulsos} ciclos, carga alta impedância", "saída ligada"])
            for n in range(1, p.rajadas + 1):
                armou = False
                if osc is not None and n == 1:
                    try:
                        osc.set_timebase(max(duracao_s / 8, 1e-9))
                        osc.set_edge_trigger(p.canal_osc, off, slope="either", sweep="single")
                        osc.single()
                        armou = True
                    except Exception as exc:
                        notas.append(f"osciloscópio não armou: {exc}")
                t_ms = (time.perf_counter() - t_ini) * 1000
                c0 = ler()
                ger.trigger(ch)
                time.sleep(duracao_s + p.espera_ms / 1000)
                c1 = ler()
                d = counter_delta(c0, c1, bits)
                deltas.append(d)
                ok = p.eventos_esperados <= d <= p.max_eventos
                linhas.append([n, c0, c1, d, "PASS" if ok else "FAIL"])
                passos.append([str(len(passos) + 1), f"Rajada {n}", f"{t_ms:.0f}",
                               f"TRIG: {p.pulsos} ciclos", f"{p.contador}: {c0} → {c1} "
                               f"(+{d} evento(s))"])
                if armou:
                    captura = self._captura(osc, p.canal_osc, off, notas)
        finally:
            try:
                ger.output(False, ch)
            except Exception as exc:
                notas.append(f"falha ao desligar a saída do gerador: {exc}")
            try:
                ger.burst_off(ch)
            except Exception as exc:
                notas.append(f"falha ao desligar a rajada do gerador: {exc}")

        tabelas = [table("Rajadas", ["#", "Contador antes", "Contador depois", "Eventos",
                                     "Status"], linhas, [8, 22, 22, 18, 12])]
        if captura is not None:
            tabelas.append(table("Captura no osciloscópio (1ª rajada)", ["Item", "Valor"],
                                 [["bordas vistas", captura[0]],
                                  ["bordas pedidas", 2 * p.pulsos],
                                  ["amostras", captura[1]]], [50, 50]))
        if notas:
            tabelas.append(table("Observações", ["Nota"], [[n] for n in notas]))
        tabelas.append(instruments_table(trace))
        self.audit["tabelas"] = tabelas
        self.audit["passos"] = passos
        self.audit["graficos"] = [{
            "tipo": "linha", "titulo": "Eventos contados por rajada", "unidade": "eventos",
            "x_rotulo": "rajada", "x": list(range(1, len(deltas) + 1)),
            "series": {p.contador: deltas},
            "limite_min": p.eventos_esperados, "limite_max": p.max_eventos}]

        ms = MeasurementSet()
        ms.add(Measurement("bounce_eventos_max", max(deltas), "eventos",
                           samples=[float(d) for d in deltas],
                           limit_max=p.max_eventos,
                           description=(f"maior contagem de {p.contador} numa rajada de "
                                        f"{p.pulsos} ciclos a {p.frequencia_hz:g} Hz"),
                           limit_source="parâmetro do bloco"))
        ms.add(Measurement("bounce_eventos_min", min(deltas), "eventos",
                           limit_min=p.eventos_esperados,
                           description=f"menor contagem de {p.contador} numa rajada",
                           limit_source="parâmetro do bloco"))
        msg = (f"{len(deltas)} rajada(s) de {p.pulsos} ciclos: eventos por rajada "
               f"{min(deltas)}..{max(deltas)} (esperado {p.eventos_esperados}, "
               f"máx. {p.max_eventos})")
        if max(deltas) > p.max_eventos:
            return self._fail(f"firmware contou eventos a mais | {msg}", measurements=ms)
        if min(deltas) < p.eventos_esperados:
            return self._fail(f"firmware perdeu eventos | {msg}", measurements=ms)
        return self._pass(msg, measurements=ms)

    def _captura(self, osc: Any, canal: int, nivel: float,
                 notas: list[str]) -> tuple[int, int] | None:
        """(bordas vistas, nº de amostras) da rajada; grava a forma de onda como evidência."""
        try:
            osc.acquire_single(timeout_s=3.0, arm=False)
            wf = osc.get_waveform(canal)
        except Exception as exc:
            notas.append(f"captura do osciloscópio falhou: {exc}")
            return None
        bordas = len(wf.edges(nivel, "either"))
        rows: list[list[object]] = [[f"{t:.9g}", f"{v:.6g}"]
                                    for t, v in zip(wf.times(), wf.volts, strict=False)]
        ev = save_evidence(self.name, "rajada_osciloscopio.csv", csv_text(["t_s", "v"], rows),
                           f"rajada no pino: {bordas} bordas, {len(wf)} amostras",
                           folder=evidence_dir(self.name))
        self.audit.setdefault("evidencias", []).append(ev.row())
        return bordas, len(wf)
