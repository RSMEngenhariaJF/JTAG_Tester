"""Bloco — invariantes entre variáveis do firmware, verificados sem parar.

Regras como ``head - tail <= 64`` ou ``g_chamadas + 1000 * g_ticks - g_corrida
< 1000`` são lidas e avaliadas repetidamente. Detecta o efeito de uma race
condition (estado inconsistente que fica), não o instante em que ela acontece.

Leitura consistente: para o núcleo por alguns microssegundos enquanto lê todas
as variáveis de uma vez — sem isso, a própria leitura pelo depurador pode
misturar valores de antes e depois de uma escrita do firmware.
"""

import time

from core.analysis.evidence import csv_text, save_evidence
from core.analysis.metrics import Measurement, MeasurementSet
from core.firmware.blockkit import ELF_HELP, firmware_audit, load_firmware, table
from core.firmware.context import can_halt
from core.firmware.elf import ElfError
from core.firmware.expr import locate, read_scalar
from core.firmware.rules import RuleError, parse_rules
from tests_builtin.base import BuiltinTest, TestResult
from tests_builtin.params import Bool, Float, Int, Text


class FirmwareInvariantes(BuiltinTest):
    """Verifica regras entre variáveis do firmware durante o tempo pedido."""

    name        = "Firmware — Invariantes entre variáveis"
    category    = "Firmware"
    description = ("Avalia regras entre variáveis do firmware (ex.: head - tail <= 64) "
                   "repetidamente, com leitura consistente opcional. Reprova se alguma regra "
                   "for violada.")
    params = {
        "elf":        Text(".elf (opcional)", "", "vazio = .elf do projeto", help=ELF_HELP),
        "regras":     Text("Regras", "", "ex.: head - tail <= 64; g_modo in (1, 2)",
                           help="Contas e comparações; separe as regras com ';'"),
        "tempo_s":    Float("Duração", 5.0, minimum=0.05, maximum=86400.0, unit="s"),
        "intervalo_ms": Int("Intervalo entre verificações", 50, minimum=0, maximum=60_000,
                            unit="ms"),
        "consistente": Bool("Leitura consistente (para o núcleo durante a leitura)", True),
        "parar":      Bool("Parar na primeira violação", False),
    }

    def _run(self, pal) -> TestResult:
        p = self.p
        mem = pal.mem
        try:
            rules = parse_rules(p.regras)
        except RuleError as exc:
            return self._fail(str(exc))
        if not rules:
            return self._fail("informe ao menos uma regra")
        try:
            image = load_firmware(p.elf, required=False)
        except ValueError as exc:
            return self._fail(str(exc))
        self.audit["firmware"] = firmware_audit(image, mem)
        termos = list(dict.fromkeys(t for r in rules for t in r.terms))
        try:
            locs = {t: locate(image, t, mem) for t in termos}
        except (KeyError, ValueError, ElfError) as exc:
            return self._fail(f"variável não encontrada: {exc}")
        consistente = p.consistente and can_halt(mem)

        def ler() -> dict:
            parou = False
            if consistente and not mem.is_halted():
                mem.halt()
                parou = True
            try:
                return {t: read_scalar(mem, loc) for t, loc in locs.items()}
            finally:
                if parou:
                    mem.resume()

        verif = [0] * len(rules)
        violacoes: list[list] = [[] for _ in rules]
        linhas_csv = []
        t0 = time.perf_counter()
        n = 0
        while True:
            agora = time.perf_counter() - t0
            valores = ler()
            n += 1
            linhas_csv.append([f"{agora:.4f}"] + [str(valores[t]) for t in termos])
            for i, r in enumerate(rules):
                verif[i] += 1
                if not r.evaluate(valores):
                    violacoes[i].append((agora, {t: valores[t] for t in r.terms}))
            if (p.parar and any(violacoes)) or agora >= p.tempo_s:
                break
            if p.intervalo_ms:
                time.sleep(p.intervalo_ms / 1000)

        ms = MeasurementSet()
        rows = []
        for i, r in enumerate(rules):
            v = violacoes[i]
            ms.add(Measurement(f"fw_invariante_{i + 1}", len(v), "violações", limit_max=0,
                               description=r.text, limit_source="regra do bloco"))
            primeira = (f"{v[0][0]:.3f} s: " + ", ".join(f"{k} = {x}" for k, x in v[0][1].items())
                        if v else "")
            rows.append(["FAIL" if v else "PASS", r.text, verif[i], len(v), primeira])
        self.audit["tabelas"] = [table("Regras", ["Status", "Regra", "Verificações",
                                                  "Violações", "Primeira violação"],
                                       rows, [8, 34, 12, 10, 36])]
        self.audit["passos"] = [["1", "Leitura", "", "consistente (núcleo parado durante a "
                                 "leitura)" if consistente else "com o núcleo rodando", ""]]
        self.audit["evidencias"] = [save_evidence(
            self.name, "invariantes.csv", csv_text(["t_s", *termos], linhas_csv),
            f"{n} leituras de {len(termos)} variável(is)").row()]
        msg = f"{n} verificações de {len(rules)} regra(s)"
        total = sum(len(v) for v in violacoes)
        if total:
            return self._fail(f"{msg}; {total} violação(ões)", measurements=ms)
        return self._pass(msg, measurements=ms)
