"""Bloco — variáveis do firmware com limites (leitura única ou série no tempo).

Lê as expressões pedidas com o núcleo rodando, pela porta de debug. Com uma
amostra, registra o valor; com várias, registra média, mínimo, máximo e desvio,
guarda o CSV como evidência e desenha a série no relatório. Expressões que
apontam para uma struct ou vetor viram uma tabela com todos os campos.
"""

from core.analysis.evidence import csv_text, evidence_dir, save_evidence
from core.analysis.metrics import Measurement, MeasurementSet
from core.firmware.blockkit import ELF_HELP, firmware_audit, load_firmware, parse_items, table
from core.firmware.expr import locate, read_scalar, read_string, read_tree, text_of
from core.firmware.sampler import sample
from tests_builtin.base import BuiltinTest, TestResult
from tests_builtin.params import Bool, Int, Text


class FirmwareVariaveis(BuiltinTest):
    """Lê variáveis do firmware rodando e compara com limites."""

    name        = "Firmware — Variáveis com limites"
    category    = "Firmware"
    description = ("Lê variáveis do firmware em execução (globais, static, campos de struct, "
                   "vetores, ponteiros) pelo .elf, uma vez ou em série, e aprova pelos "
                   "limites. Série guardada em CSV e desenhada no relatório.")
    params = {
        "elf":        Text(".elf (opcional)", "", "vazio = .elf do projeto", help=ELF_HELP),
        "variaveis":  Text("Variáveis e limites", "g_temp_c = 20..30 °C; g_sensor",
                           "expressão = mín..máx unidade; ...",
                           help="Ex.: g_sensor.raw[2] = 100..500; g_sensor_ptr->milivolts = "
                                "3200..3400 mV; g_modo. Lado vazio = sem limite. Struct ou "
                                "vetor sem limite = tabela com todos os campos."),
        "amostras":   Int("Amostras", 1, minimum=1, maximum=100_000),
        "intervalo_ms": Int("Intervalo entre amostras", 100, minimum=0, maximum=600_000,
                            unit="ms", help="0 = o mais rápido que a sonda permitir"),
        "grafico":    Bool("Desenhar a série no relatório", True),
    }

    def _run(self, pal) -> TestResult:
        p = self.p
        mem = pal.mem
        try:
            image = load_firmware(p.elf)
            items = parse_items(p.variaveis)
        except ValueError as exc:
            return self._fail(str(exc))
        if not items:
            return self._fail("nenhuma variável informada")
        self.audit["firmware"] = firmware_audit(image, mem)

        escalares, tabelas = [], []
        for it in items:
            loc = locate(image, it.expr, mem)
            if loc.ctype.is_scalar:
                escalares.append((it, loc))
                continue
            if it.has_limits:
                return self._fail(f"'{it.expr}' é {loc.type_name}: limites só valem para um "
                                  "campo escalar (ex.: .raw[0])")
            if loc.ctype.is_char_array:
                s = read_string(mem, loc)
                tabelas.append(table(f"{it.expr} ({loc.type_name})", ["Campo", "Valor"],
                                     [[it.expr, f'"{s}"']], [50, 50]))
                continue
            folhas = read_tree(mem, loc)
            tabelas.append(table(f"{it.expr} ({loc.type_name}) em 0x{loc.address:08X}",
                                 ["Campo", "Tipo", "Valor"],
                                 [[f.path, f.type_name, f.text] for f in folhas], [45, 25, 30]))

        ms = MeasurementSet()
        if escalares:
            locs = [loc for _, loc in escalares]
            if p.amostras == 1:
                valores = {loc.expr: [float(read_scalar(mem, loc))] for loc in locs}
                tempos = [0.0]
                intervalo = 0.0
            else:
                run = sample(mem, locs, p.amostras, p.intervalo_ms / 1000)
                valores, tempos, intervalo = run.values, run.t, run.achieved_interval_s
            linhas = []
            graficos = []
            for it, loc in escalares:
                ys = valores[loc.expr]
                unica = len(ys) == 1
                valor = ys[0] if unica else sum(ys) / len(ys)
                if unica:
                    inteiro = loc.ctype.kind in ("enum", "pointer")
                    texto = text_of(int(valor) if inteiro else valor, loc.ctype)
                else:
                    texto = f"{valor:.6g}"
                ms.add(Measurement(
                    f"fw_{it.expr}", valor, it.unit, samples=[] if unica else ys,
                    limit_min=it.lo, limit_max=it.hi,
                    description=(f"{it.expr} ({loc.type_name} em 0x{loc.address:08X})"
                                 + ("" if unica else
                                    f": média de {len(ys)} amostras, intervalo real "
                                    f"{intervalo * 1000:.1f} ms")),
                    limit_source="parâmetro do bloco" if it.has_limits else ""))
                linhas.append([it.expr, loc.type_name, f"0x{loc.address:08X}", texto,
                               "" if unica else f"{min(ys):.6g}",
                               "" if unica else f"{max(ys):.6g}"])
                if not unica and p.grafico and loc.ctype.kind != "pointer":
                    graficos.append({"tipo": "linha", "titulo": it.expr, "unidade": it.unit,
                                     "x_rotulo": "t (s)", "x": tempos,
                                     "series": {it.expr: ys},
                                     "limite_min": it.lo, "limite_max": it.hi})
            tabelas.insert(0, table("Leituras", ["Expressão", "Tipo", "Endereço",
                                                 "Valor (média)", "Mín.", "Máx."],
                                    linhas, [28, 16, 13, 17, 13, 13]))
            if graficos:
                self.audit["graficos"] = graficos
            if p.amostras > 1:
                cab = ["t_s"] + [loc.expr for _, loc in escalares]
                rows = [[f"{t:.6f}"] + [f"{valores[loc.expr][i]:.9g}" for _, loc in escalares]
                        for i, t in enumerate(tempos)]
                ev = save_evidence(self.name, "amostras.csv", csv_text(cab, rows),
                                   f"{len(tempos)} amostras de {len(escalares)} variável(is)",
                                   folder=evidence_dir(self.name))
                self.audit["evidencias"] = [ev.row()]
        self.audit["tabelas"] = tabelas

        resumo = "; ".join(f"{m.name.removeprefix('fw_')} = {m.value:.6g} {m.unit}".strip()
                           for m in ms) or f"{len(tabelas)} estrutura(s) lida(s)"
        if not ms.all_within_limits():
            return self._fail(resumo, measurements=ms)
        return self._pass(resumo, measurements=ms if ms else None)
