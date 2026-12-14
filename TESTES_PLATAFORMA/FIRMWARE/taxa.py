"""Bloco — taxa de contadores do firmware (laços/s, interrupções/s, eventos/s).

Lê cada contador no início e no fim de uma janela de tempo e divide a
diferença pelo tempo do PC. Contadores sem sinal que dão a volta (overflow)
durante a janela são corrigidos uma vez.
"""

import time

from core.analysis.metrics import Measurement, MeasurementSet
from core.firmware.blockkit import ELF_HELP, firmware_audit, load_firmware, parse_items, table
from core.firmware.expr import locate, read_scalar
from tests_builtin.base import BuiltinTest, TestResult
from tests_builtin.params import Float, Text


class FirmwareTaxaContadores(BuiltinTest):
    """Mede a taxa de incremento de contadores do firmware numa janela de tempo."""

    name        = "Firmware — Taxa de contadores"
    category    = "Firmware"
    description = ("Mede quantas vezes por segundo contadores do firmware incrementam "
                   "(laço principal, interrupções, mensagens) e aprova pelos limites.")
    params = {
        "elf":        Text(".elf (opcional)", "", "vazio = .elf do projeto", help=ELF_HELP),
        "contadores": Text("Contadores e limites (por segundo)", "g_loops; g_ticks = 990..1010",
                           "contador = mín..máx; ..."),
        "janela_s":   Float("Janela", 1.0, minimum=0.05, maximum=3600.0, unit="s"),
    }

    def _run(self, pal) -> TestResult:
        p = self.p
        mem = pal.mem
        try:
            image = load_firmware(p.elf)
            items = parse_items(p.contadores)
        except ValueError as exc:
            return self._fail(str(exc))
        if not items:
            return self._fail("nenhum contador informado")
        self.audit["firmware"] = firmware_audit(image, mem)
        locs = []
        for it in items:
            loc = locate(image, it.expr, mem)
            if not loc.ctype.is_scalar or loc.ctype.encoding == "float":
                return self._fail(f"'{it.expr}' ({loc.type_name}) não é contador inteiro")
            locs.append(loc)

        t0 = time.perf_counter()
        v0 = [int(read_scalar(mem, loc)) for loc in locs]
        t0b = time.perf_counter()
        time.sleep(p.janela_s)
        t1 = time.perf_counter()
        v1 = [int(read_scalar(mem, loc)) for loc in locs]
        t1b = time.perf_counter()
        dt = ((t1 + t1b) - (t0 + t0b)) / 2               # meio de cada rodada de leitura
        incerteza = ((t0b - t0) + (t1b - t1)) / 2

        ms, linhas = MeasurementSet(), []
        for it, loc, a, b in zip(items, locs, v0, v1, strict=True):
            d = b - a
            if d < 0 and loc.ctype.encoding != "signed":
                d += 1 << (8 * loc.ctype.size)           # deu a volta uma vez
            taxa = d / dt
            unidade = it.unit or "/s"
            ms.add(Measurement(f"fw_taxa_{it.expr}", taxa, unidade, limit_min=it.lo,
                               limit_max=it.hi,
                               description=(f"Δ{it.expr} = {d} em {dt:.4f} s (incerteza de "
                                            f"tempo ≈ {incerteza * 1000:.1f} ms)"),
                               limit_source="parâmetro do bloco" if it.has_limits else ""))
            linhas.append([it.expr, a, b, d, f"{taxa:.6g}"])
        self.audit["tabelas"] = [table(f"Contadores na janela de {dt:.4f} s",
                                       ["Contador", "Início", "Fim", "Δ", "Taxa (/s)"],
                                       linhas, [30, 17, 17, 14, 22])]
        resumo = "; ".join(f"{m.name.removeprefix('fw_taxa_')} = {m.value:.6g}/s" for m in ms)
        if not ms.all_within_limits():
            return self._fail(resumo, measurements=ms)
        return self._pass(resumo, measurements=ms)
