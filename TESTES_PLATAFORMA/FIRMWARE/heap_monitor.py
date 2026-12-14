"""Bloco — monitor de heap (vazamento, mínimo livre e fragmentação).

Lê pela sonda, com o firmware rodando, os contadores e a lista livre do
alocador (FreeRTOS heap_4/heap_5, newlib-nano ou newlib) várias vezes durante
o teste e calcula a tendência do livre (bytes por minuto). Vazamento = queda
consistente (inclinação negativa maior que 3 erros-padrão e acima do limite).

Sem mudar o firmware; precisa do .elf com símbolos. Exercite o firmware no
período (ou use "Ações durante o teste" para ligar um modo de teste).
"""

import time

from core.analysis.evidence import csv_text, save_evidence
from core.analysis.metrics import Measurement, MeasurementSet
from core.firmware.blockkit import (
    ELF_HELP,
    ActionRunner,
    firmware_audit,
    load_firmware,
    parse_actions,
    table,
)
from core.firmware.elf import ElfError
from core.firmware.heap import detect, read, trend
from tests_builtin.base import BuiltinTest, TestResult
from tests_builtin.params import Float, Int, Text


class FirmwareHeapMonitor(BuiltinTest):
    """Acompanha o heap do firmware no tempo: vazamento, mínimo livre e fragmentação."""

    name        = "Firmware — Monitor de heap (vazamento e fragmentação)"
    category    = "Firmware"
    description = ("Lê o heap pela sonda várias vezes com o firmware rodando (FreeRTOS heap_4/5, "
                   "newlib-nano) e aponta vazamento (queda contínua do livre), mínimo livre e "
                   "fragmentação.")
    params = {
        "elf":          Text(".elf (opcional)", "", "vazio = .elf do projeto", help=ELF_HELP),
        "tempo_s":      Float("Duração", 30.0, minimum=0.1, maximum=86_400.0, unit="s",
                              help="Vazamento lento pede observação longa"),
        "intervalo_s":  Float("Intervalo entre leituras", 0.5, minimum=0.005, maximum=3600.0,
                              unit="s"),
        "vazamento_max": Float("Consumo máximo aceito", 0.0, minimum=0.0, maximum=1e9,
                               unit="B/min", help="0 = qualquer queda consistente reprova"),
        "livre_min":    Int("Livre mínimo aceito (0 = sem limite)", 0, minimum=0,
                            maximum=1 << 31, unit="bytes"),
        "frag_max":     Float("Fragmentação máxima (0 = sem limite)", 0.0, minimum=0.0,
                              maximum=100.0, unit="%"),
        "acoes":        Text("Ações durante o teste", "", "g_modo_teste = 1 @ 1 s; ..."),
    }

    def _run(self, pal) -> TestResult:
        p = self.p
        mem = pal.mem
        try:
            image = load_firmware(p.elf)
            acoes = ActionRunner(image, mem, parse_actions(p.acoes))
        except (ValueError, KeyError, ElfError) as exc:
            return self._fail(str(exc))
        self.audit["firmware"] = firmware_audit(image, mem)
        lay = detect(image)
        if lay is None:
            return self._skip("alocador não reconhecido no .elf (procurei xFreeBytesRemaining, "
                              "__malloc_free_list e __sbrk_heap_end)")
        samples = []
        t0 = time.monotonic()
        try:
            while True:
                acoes.poll()
                t = time.monotonic() - t0
                samples.append(read(mem, lay, t))
                if t >= p.tempo_s:
                    break
                time.sleep(min(p.intervalo_s, max(p.tempo_s - t, 0.0)))
        except Exception as exc:
            if len(samples) < 3:
                return self._fail(f"leitura do heap falhou: {exc}")
        acoes.finish()
        tr = trend(samples)
        bad = sum(1 for s in samples if not s.ok)
        passos = [["1", "Alocador", "", f"{lay.label()}"
                   + (f"; área {lay.total} B" if lay.total else ""), ""],
                  ["2", "Leituras", f"{samples[-1].t:.1f} s",
                   f"{len(samples)} leituras ({bad} descartada(s) por lista em mudança)", ""]]
        for t, a in acoes.done:
            passos.append([str(len(passos) + 1), "Ação", f"{t:.2f} s",
                           f"{a.expr} = {a.value:g}", ""])
        self.audit["passos"] = passos
        good = [s for s in samples if s.ok]
        x = [s.t for s in good]
        series = {"livre (B)": [float(s.free) for s in good]}
        if any(s.largest is not None for s in good):
            series["maior bloco livre (B)"] = [float(s.largest or 0) for s in good]
        self.audit["graficos"] = [{"tipo": "linha", "titulo": "Heap livre no tempo",
                                   "unidade": "bytes", "x_rotulo": "t (s)", "x": x,
                                   "series": series,
                                   "limite_min": p.livre_min or None}]
        self.audit["tabelas"] = [table("Resumo do heap", ["Grandeza", "Valor"], [
            ["Livre no início / fim", f"{good[0].free} / {good[-1].free} B" if good else "—"],
            ["Tendência", f"{tr.slope_b_min:+.1f} B/min (± {tr.stderr_b_min:.1f})"],
            ["Mínimo livre", f"{tr.min_free} B"],
            ["Fragmentação máxima", f"{100 * tr.frag_max:.1f}%"],
            ["Blocos livres (último)", str(good[-1].blocks) if good and good[-1].blocks is not None
             else "—"],
        ], [40, 60])]
        self.audit["evidencias"] = [save_evidence(
            self.name, "heap.csv",
            csv_text(["t_s", "livre", "minimo", "maior_bloco", "blocos", "ok"],
                     [[f"{s.t:.3f}", str(s.free), str(s.min_ever or ""), str(s.largest or ""),
                       str(s.blocks or ""), str(s.ok)] for s in samples]),
            f"{len(samples)} leituras").row()]

        ms = MeasurementSet()
        consumo = -tr.slope_b_min if tr.leaking else 0.0
        ms.add(Measurement("fw_heap_consumo", consumo, "B/min", limit_max=p.vazamento_max,
                           description="queda consistente do livre (0 = sem vazamento)",
                           limit_source="parâmetro do bloco"))
        ms.add(Measurement("fw_heap_livre_min", tr.min_free, "B", limit_min=p.livre_min or None,
                           description="menor livre visto (inclui o mínimo do FreeRTOS)",
                           limit_source="parâmetro do bloco" if p.livre_min else ""))
        ms.add(Measurement("fw_heap_fragmentacao", 100 * tr.frag_max, "%",
                           limit_max=p.frag_max or None,
                           description="1 - maior bloco livre / total livre",
                           limit_source="parâmetro do bloco" if p.frag_max else ""))
        msg = (f"{lay.label()}: livre {good[-1].free if good else '?'} B, "
               f"tendência {tr.slope_b_min:+.0f} B/min, mínimo {tr.min_free} B, "
               f"fragmentação {100 * tr.frag_max:.0f}%")
        if tr.leaking and consumo > p.vazamento_max:
            msg = "VAZAMENTO — " + msg
        if not ms.all_within_limits():
            return self._fail(msg, measurements=ms)
        return self._pass(msg, measurements=ms)
