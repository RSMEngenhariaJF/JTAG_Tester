"""Bloco — perfil de execução por amostragem do PC (carga de CPU e % por função).

Lê o DWT_PCSR muitas vezes com o núcleo rodando: cada leitura diz onde o núcleo
estava. Agrupado pelas funções do .elf, dá o % do tempo de cada uma; as funções
declaradas ociosas dão a carga de CPU (100% - ociosas). Não precisa de trace nem
de mudança no firmware. A incerteza estatística vai junto no relatório.
"""

from core.analysis.evidence import csv_text, save_evidence
from core.analysis.metrics import Measurement, MeasurementSet
from core.firmware.blockkit import ELF_HELP, firmware_audit, load_firmware, table, target_skip
from core.firmware.context import can_halt
from core.firmware.profiler import (
    build_profile,
    enable_dwt,
    pcsr_available,
    restore_dwt,
    sample_pcs,
)
from tests_builtin.base import BuiltinTest, TestResult
from tests_builtin.params import Bool, Float, Int, Text

OCIOSAS_PADRAO = ("ocioso; idle; Idle; vApplicationIdleHook; prvIdleTask; Idle_Thread; "
                  "k_cpu_idle; osRtxIdleThread; _tx_thread_schedule")


class FirmwarePerfil(BuiltinTest):
    """Perfil estatístico do PC: % de tempo por função e carga de CPU."""

    name        = "Firmware — Perfil de execução (amostragem do PC)"
    category    = "Firmware"
    description = ("Mostra em que funções o firmware passa o tempo e a carga de CPU, por "
                   "amostragem do PC (DWT_PCSR) sem parar o núcleo e sem trace. Aprova se a "
                   "carga ficar abaixo do limite.")
    params = {
        "elf":       Text(".elf (opcional)", "", "vazio = .elf do projeto", help=ELF_HELP),
        "amostras":  Int("Amostras do PC", 2000, minimum=50, maximum=1_000_000),
        "ociosas":   Text("Funções ociosas", OCIOSAS_PADRAO, "nomes separados por ';'",
                          help="Tempo nelas conta como CPU livre (laço ocioso, idle do RTOS)"),
        "carga_max": Float("Carga de CPU máxima (0 = sem limite)", 0.0, maximum=100.0,
                           unit="%"),
        "top":       Int("Funções no gráfico", 12, minimum=3, maximum=50),
        "intrusivo": Bool("Sem PCSR: parar o núcleo a cada amostra", False,
                          help="Só para núcleos sem DWT_PCSR. Altera o tempo do firmware."),
    }

    def _run(self, pal) -> TestResult:
        p = self.p
        mem = pal.mem
        try:
            image = load_firmware(p.elf)
        except ValueError as exc:
            return self._fail(str(exc))
        self.audit["firmware"] = firmware_audit(image, mem)
        if motivo := target_skip(mem, "pc-sampling"):
            return self._skip(motivo)
        if hasattr(mem, "is_halted") and mem.is_halted():
            return self._fail("núcleo parado: o perfil precisa do firmware rodando")

        demcr = enable_dwt(mem)
        try:
            intrusivo = False
            if not pcsr_available(mem):
                if not (p.intrusivo and can_halt(mem)):
                    return self._skip("DWT_PCSR não disponível neste núcleo (ou núcleo em "
                                      "baixo consumo); ative o modo intrusivo se aceitável")
                intrusivo = True
            pcs = sample_pcs(mem, p.amostras, intrusive=intrusivo)
        finally:
            restore_dwt(mem, demcr)

        ociosas = [s for s in p.ociosas.split(";") if s.strip()]
        prof = build_profile(image, pcs, ociosas)
        if not prof.total:
            return self._fail("nenhuma amostra válida do PC")
        metodo = "parando o núcleo a cada amostra (intrusivo)" if intrusivo else \
            "DWT_PCSR, sem parar o núcleo"

        rows = [[name, n, f"{pct:.1f}", f"± {prof.uncertainty_pct(pct):.1f}"]
                for name, n, pct in prof.rows]
        self.audit["tabelas"] = [table(f"Tempo por função ({prof.total} amostras; {metodo})",
                                       ["Função", "Amostras", "%", "Incerteza (1σ)"],
                                       rows[:60], [52, 14, 14, 20])]
        top = prof.rows[: p.top]
        self.audit["graficos"] = [{"tipo": "barras", "titulo": "Tempo por função (%)",
                                   "unidade": "%", "categorias": [r[0] for r in top],
                                   "valores": [round(r[2], 2) for r in top]}]
        ev = save_evidence(self.name, "perfil.csv",
                           csv_text(["funcao", "amostras", "pct"],
                                    [[n, c, f"{pct:.4f}"] for n, c, pct in prof.rows]),
                           f"histograma de {prof.total} amostras do PC")
        self.audit["evidencias"] = [ev.row()]

        ms = MeasurementSet()
        if prof.load_pct is not None:
            ms.add(Measurement("fw_carga_cpu", prof.load_pct, "%",
                               limit_max=p.carga_max or None,
                               description=(f"100% - tempo nas funções ociosas "
                                            f"({', '.join(ociosas)}); ± "
                                            f"{prof.uncertainty_pct(prof.load_pct):.1f} pp (1σ), "
                                            f"{metodo}"),
                               limit_source="parâmetro do bloco" if p.carga_max else ""))
        principal = prof.rows[0]
        msg = (f"carga de CPU {prof.load_pct:.1f}%; " if prof.load_pct is not None else
               "nenhuma função ociosa encontrada; ") + \
            f"mais tempo em {principal[0]} ({principal[2]:.1f}%)"
        if prof.invalid:
            msg += f"; {prof.invalid} amostra(s) inválida(s)"
        if prof.load_pct is None and p.carga_max:
            return self._fail("carga não calculada: nenhuma das funções ociosas apareceu; " + msg)
        if not ms.all_within_limits():
            return self._fail(msg, measurements=ms)
        return self._pass(msg, measurements=ms if ms else None)
