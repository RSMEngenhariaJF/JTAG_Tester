"""Bloco — linha do tempo de execução (interrupções e funções) pelo SWO.

O próprio núcleo registra, sem parar o firmware: entrada e saída de cada
interrupção (exato, em ciclos), amostras periódicas de PC (qual função do
principal está rodando, estatístico) e, se o firmware usar ``hbr_trace.h``,
entrada e saída exatas das funções marcadas.

Saída: gráfico de faixas (janela ampliada), carga da CPU no tempo, tabela por
interrupção (vezes, frequência, duração mín./média/máx., aninhamento),
histograma da duração e CSVs completos. Precisa do pino SWO ligado à sonda e do
clock real da CPU. Ainda não validado em bancada.
"""

from core.analysis.evidence import csv_text, save_evidence
from core.analysis.metrics import Measurement, MeasurementSet
from core.firmware.blockkit import ELF_HELP, firmware_audit, load_firmware, table, target_skip
from core.firmware.dwt import (
    TraceConfig,
    TraceUnavailableError,
    bandwidth_note,
    capture,
    pc_period_for,
)
from core.firmware.timeline import (
    MARK_ENTER_PORT,
    MARK_EXIT_PORT,
    build,
    load_series,
    match_lane,
    missed,
    parse_periods,
    starvation,
)
from core.firmware.trace_report import (
    capture_steps,
    events_csv_rows,
    hist_chart,
    isr_table,
    project_cpu_hz,
    timeline_chart,
    window,
)
from tests_builtin.base import BuiltinTest, TestResult
from tests_builtin.params import Bool, Float, Int, Text

OCIOSAS = ("ocioso; idle; Idle; vApplicationIdleHook; prvIdleTask; Idle_Thread; "
           "k_cpu_idle; osRtxIdleThread; _tx_thread_schedule")


def _safe(name: str) -> str:
    return "".join(c if c.isalnum() else "_" for c in name)


class FirmwareLinhaDoTempo(BuiltinTest):
    """Interrupções e funções no tempo, pelo trace do núcleo (SWO)."""

    name        = "Firmware — Linha do tempo (SWO)"
    category    = "Firmware"
    description = ("Mostra no tempo quando cada interrupção e cada função rodou, com duração "
                   "e frequência das interrupções e carga da CPU, pelo trace do próprio "
                   "núcleo (sem parar o firmware).")
    params = {
        "elf":        Text(".elf (opcional)", "", "vazio = .elf do projeto", help=ELF_HELP),
        "cpu_hz":     Int("Clock da CPU (0 = do projeto)", 0, minimum=0,
                          maximum=1_000_000_000, unit="Hz"),
        "swo_hz":     Int("Velocidade SWO", 2_000_000, minimum=1_000, maximum=100_000_000,
                          unit="Hz", help="ST-Link V2-1: até 2 MHz; V3 e J-Link: mais"),
        "ref_hz":     Int("Clock de referência do SWO (0 = CPU)", 0, minimum=0,
                          maximum=1_000_000_000, unit="Hz",
                          help="STM32H7: confirmar em bancada qual clock alimenta o SWO"),
        "tempo_s":    Float("Duração da captura", 1.0, minimum=0.01, maximum=600.0, unit="s"),
        "excecoes":   Bool("Interrupções (exato)", True),
        "amostras":   Bool("Amostras de PC (funções do principal)", True),
        "banda_pc":   Int("Banda do SWO para amostras de PC", 35, minimum=5, maximum=90,
                          unit="%"),
        "marcadores": Bool("Marcadores do firmware (hbr_trace.h)", False),
        "janela_ms":  Float("Largura da janela ampliada", 5.0, minimum=0.01, maximum=600_000.0,
                            unit="ms"),
        "inicio_ms":  Float("Início da janela (-1 = começo)", -1.0, minimum=-1.0,
                            maximum=600_000.0, unit="ms"),
        "ociosas":    Text("Funções ociosas", OCIOSAS, "nomes separados por ';'"),
        "isr_max_us": Float("Duração máx. de interrupção (0 = sem limite)", 0.0,
                            maximum=1e9, unit="µs"),
        "carga_max":  Float("Carga de CPU máx. (0 = sem limite)", 0.0, maximum=100.0,
                            unit="%"),
        "fome_max_ms": Float("Tempo máx. sem o principal rodar (0 = sem limite)", 0.0,
                             maximum=600_000.0, unit="ms",
                             help="Pega interrupção em laço (flag não limpa) ou longa demais"),
        "periodos":   Text("Períodos esperados das interrupções", "",
                           "SysTick = 1 ms; TIM2 = 0.5 ms (nome da ISR, com ou sem _Handler)",
                           help="Intervalo maior que 1,5 período = interrupção perdida"),
    }

    def _run(self, pal) -> TestResult:
        p = self.p
        mem = pal.mem
        try:
            image = load_firmware(p.elf)
        except ValueError as exc:
            return self._fail(str(exc))
        self.audit["firmware"] = firmware_audit(image, mem)
        if motivo := target_skip(mem, "dwt", "itm-swo"):
            return self._skip(motivo)
        cpu_hz = p.cpu_hz or project_cpu_hz()
        cfg = TraceConfig(exceptions=p.excecoes, timestamps=True,
                          pc_period=pc_period_for(cpu_hz, p.swo_hz, p.banda_pc / 100)
                          if p.amostras and cpu_hz else 0,
                          stim_ports=(1 << MARK_ENTER_PORT | 1 << MARK_EXIT_PORT)
                          if p.marcadores else 0)
        try:
            cap = capture(mem, cfg, cpu_hz, p.swo_hz, p.tempo_s, p.ref_hz)
        except TraceUnavailableError as exc:
            return self._skip(str(exc)) if "sonda" in str(exc) else self._fail(str(exc))
        _, banda = bandwidth_note(cfg, cpu_hz, p.swo_hz)
        self.audit["passos"] = capture_steps(cap, banda + (
            f"; amostra de PC a cada {cfg.pc_period} ciclos" if cfg.pc_period else ""))
        if not cap.events:
            return self._fail("nada recebido pelo SWO (pino SWO ligado? clock da CPU certo? "
                              "velocidade suportada pela sonda?)")

        try:
            periodos = parse_periods(p.periodos)
        except ValueError as exc:
            return self._fail(str(exc))
        tl = build(cap.events, cap.tick_s, image)
        ociosas = {s.strip() for s in p.ociosas.split(";") if s.strip()}
        x0, x1 = window(tl, None if p.inicio_ms < 0 else p.inicio_ms / 1e3 + p.janela_ms / 2e3,
                        p.janela_ms / 1e3)
        graficos = [timeline_chart(tl, x0, x1, f"Linha do tempo — {x0 * 1e3:.3f} a "
                                               f"{x1 * 1e3:.3f} ms de {tl.duration * 1e3:.1f} ms")]
        carga = load_series(tl, max(tl.duration / 200, 1e-4), ociosas)
        series = {"interrupções": carga["interrupcoes"]}
        if "ocupacao_total" in carga:
            series["CPU total (estimada)"] = carga["ocupacao_total"]
        if carga["t"]:
            graficos.append({"tipo": "linha", "titulo": "Carga da CPU no tempo", "unidade": "%",
                             "x_rotulo": "t (ms)", "x": [t * 1e3 for t in carga["t"]],
                             "series": series, "limite_max": p.carga_max or None})
        for s in tl.isr[:2]:
            if s.count >= 3:
                graficos.append(hist_chart(s, p.isr_max_us or None))
        self.audit["graficos"] = graficos

        tabelas = [isr_table(tl.isr)]
        if tl.markers:
            tabelas.append(isr_table(tl.markers, "Funções marcadas (hbr_trace.h)"))
        if tl.functions:
            total = sum(n for _, n in tl.functions) or 1
            tabelas.append(table(f"Funções pelas amostras de PC ({tl.pc_samples} amostras)",
                                 ["Função", "Amostras", "%"],
                                 [[n, c, f"{100 * c / total:.1f}"] for n, c in tl.functions[:15]],
                                 [60, 20, 20]))
        self.audit["tabelas"] = tabelas
        self.audit["evidencias"] = [
            save_evidence(self.name, "eventos.csv",
                          csv_text(["t_s", "tipo", "porta", "valor", "acao"],
                                   events_csv_rows(cap.events, cap.tick_s)),
                          f"{len(cap.events)} eventos decodificados do SWO").row(),
            save_evidence(self.name, "linha_do_tempo.csv",
                          csv_text(["faixa", "tipo", "inicio_s", "fim_s"],
                                   [[iv.lane, iv.kind, f"{iv.start:.9f}", f"{iv.end:.9f}"]
                                    for iv in tl.intervals]),
                          f"{len(tl.intervals)} intervalos").row()]

        ms = MeasurementSet()
        for s in tl.isr:
            ms.add(Measurement(f"fw_isr_{_safe(s.name)}_dur_max", s.dur_max * 1e6, "µs",
                               limit_max=p.isr_max_us or None,
                               description=f"{s.name}: maior duração ({s.count} vezes)",
                               limit_source="parâmetro do bloco" if p.isr_max_us else ""))
            ms.add(Measurement(f"fw_isr_{_safe(s.name)}_freq", s.freq_hz, "Hz",
                               description=f"{s.name}: frequência média"))
        isr_pct = sum(s.busy_pct for s in tl.isr)
        ms.add(Measurement("fw_carga_interrupcoes", isr_pct, "%",
                           description="tempo dentro de interrupções (exato)"))
        if carga.get("ocupacao_total"):
            total_pct = sum(carga["ocupacao_total"]) / len(carga["ocupacao_total"])
            ms.add(Measurement("fw_carga_cpu_trace", total_pct, "%", limit_max=p.carga_max or None,
                               description="ocupação estimada pelas amostras de PC",
                               limit_source="parâmetro do bloco" if p.carga_max else ""))
        extra = []
        fome = starvation(tl) if p.excecoes else None
        if fome is not None:
            ms.add(Measurement("fw_principal_sem_rodar_ms", fome.duration * 1e3, "ms",
                               limit_max=p.fome_max_ms or None,
                               description=f"maior trecho sem o principal rodar (em "
                                           f"{fome.start * 1e3:.3f} ms; "
                                           f"{fome.culprit or 'nenhuma interrupção'} entrou "
                                           f"{fome.entries} vez(es))",
                               limit_source="parâmetro do bloco" if p.fome_max_ms else ""))
            if p.fome_max_ms and fome.duration * 1e3 > p.fome_max_ms:
                extra.append(f"principal parado {fome.duration * 1e3:.2f} ms em "
                             f"{fome.start * 1e3:.3f} ms ({fome.culprit}: {fome.entries} "
                             "entradas — interrupção em laço?)")
        perdas_rows = []
        lanes = {iv.lane for iv in tl.intervals if iv.kind == "isr"}
        for digitado, per in periodos.items():
            nome = match_lane(digitado, lanes) or digitado
            if nome not in lanes:
                extra.append(f"{nome}: nenhuma entrada na captura")
                ms.add(Measurement(f"fw_isr_{_safe(nome)}_perdidas", tl.duration / per, "",
                                   limit_max=0, description=f"{nome} não apareceu",
                                   limit_source="parâmetro do bloco"))
                continue
            gaps = missed(tl, nome, per)
            perdidas = sum(max(round(g / per) - 1, 1) for _, g in gaps)
            ms.add(Measurement(f"fw_isr_{_safe(nome)}_perdidas", perdidas, "", limit_max=0,
                               description=f"{nome}: entradas que faltaram (período "
                                           f"{per * 1e3:g} ms)",
                               limit_source="parâmetro do bloco"))
            perdas_rows += [[nome, f"{t * 1e3:.3f}", f"{g * 1e3:.3f}", f"{g / per:.1f}"]
                            for t, g in gaps[:30]]
            if gaps:
                extra.append(f"{nome}: {perdidas} entrada(s) perdida(s)")
        if perdas_rows:
            self.audit["tabelas"].append(table(
                "Interrupções atrasadas ou perdidas", ["Interrupção", "t (ms)", "Intervalo (ms)",
                                                        "Períodos"], perdas_rows,
                [34, 22, 22, 22]))
        ms.add(Measurement("fw_trace_overflows", cap.overflows, "",
                           description="pacotes perdidos pelo ITM (0 = captura completa)"))
        msg = (f"{tl.duration * 1e3:.1f} ms; {len(tl.isr)} interrupção(ões), "
               f"{isr_pct:.2f}% em interrupções; {tl.pc_samples} amostras de PC")
        if extra:
            msg += "; " + "; ".join(extra)
        if cap.overflows:
            msg += f"; {cap.overflows} overflow(s) — captura incompleta"
        if not ms.all_within_limits():
            return self._fail(msg, measurements=ms)
        return self._pass(msg, measurements=ms)
