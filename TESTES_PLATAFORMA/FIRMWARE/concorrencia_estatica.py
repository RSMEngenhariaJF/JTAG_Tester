"""Bloco — variáveis compartilhadas entre interrupções e o principal (análise do .elf).

Não precisa de placa: lê o .elf, desmonta as funções, descobre o que cada
interrupção e o principal acessam e aponta as variáveis compartilhadas sem
proteção. É heurística (ponteiros e chamadas indiretas não são seguidos): use o
resultado como lista de suspeitas e confirme com o bloco "Acessos à variável".
"""

from core.analysis.evidence import csv_text, save_evidence
from core.analysis.metrics import Measurement, MeasurementSet
from core.firmware.blockkit import ELF_HELP, arm_only, firmware_audit, load_firmware, table
from core.firmware.static_races import THREAD, analyze
from tests_builtin.base import BuiltinTest, TestResult
from tests_builtin.params import Choice, Text

_RANK = {"alta": 0, "média": 1, "baixa": 2}


class FirmwareConcorrenciaEstatica(BuiltinTest):
    """Suspeitas de race condition encontradas no .elf, sem placa."""

    name        = "Firmware — Concorrência: análise estática (sem placa)"
    category    = "Firmware"
    description = ("Procura no .elf variáveis usadas por interrupções e pelo principal sem "
                   "proteção (leitura-modificação-escrita, falta de volatile, mais de 32 bits) "
                   "e aponta arquivo e linha de cada acesso.")
    params = {
        "elf":      Text(".elf (opcional)", "", "vazio = .elf do projeto", help=ELF_HELP),
        "ignorar":  Text("Variáveis a ignorar", "", "nomes separados por ';'"),
        "reprovar": Choice("Reprovar a partir de", ("alta", "média", "nunca"), "alta"),
    }

    def _run(self, pal) -> TestResult:
        p = self.p
        try:
            image = load_firmware(p.elf)
        except ValueError as exc:
            return self._fail(str(exc))
        mem = getattr(pal, "mem", None)
        self.audit["firmware"] = firmware_audit(image, mem)
        if motivo := arm_only(image, "a análise estática de concorrência"):
            return self._skip(motivo)
        ignorar = {s.strip() for s in p.ignorar.split(";") if s.strip()}
        try:
            from core.firmware.audit_static import task_roots
            rep = analyze(image, ignorar, task_roots(image))   # tarefas do RTOS = contextos
        except ImportError:
            return self._fail("capstone não instalado (vem com o pyOCD: pip install pyocd)")

        rows = [[f.severity.upper(), f.var, f.type_name,
                 "; ".join(f"{c}: {rw}" for c, rw in f.contexts.items()),
                 " / ".join(f.reasons), "\n".join(f.where)] for f in rep.findings]
        ctx_rows = [[c, len(fs), ", ".join(fs[:12]) + (" …" if len(fs) > 12 else "")]
                    for c, fs in sorted(rep.contexts.items(), key=lambda x: x[0] != THREAD)]
        self.audit["tabelas"] = [
            table("Variáveis compartilhadas (L = lê, E = escreve)",
                  ["Gravidade", "Variável", "Tipo", "Contextos", "Motivo", "Onde"],
                  rows, [9, 14, 13, 20, 24, 20]),
            table("Contextos de execução (a partir da tabela de vetores)",
                  ["Contexto", "Funções", "Quais"], ctx_rows, [22, 10, 68])]
        limites = [f"{rep.unresolved} acesso(s) à memória com endereço não resolvido "
                   "(ponteiros, vetores indexados)"]
        if rep.indirect:
            limites.append("chamadas indiretas não seguidas em: " + ", ".join(rep.indirect[:10]))
        self.audit["passos"] = [[str(i), "Limitação", "", t, ""] for i, t in
                                enumerate(limites, 1)]
        self.audit["evidencias"] = [save_evidence(
            self.name, "concorrencia_estatica.csv",
            csv_text(["gravidade", "variavel", "tipo", "contextos", "motivo", "onde"],
                     [[c.replace("\n", " | ") for c in r] for r in rows]),
            f"{len(rows)} variável(is) compartilhada(s) em {rep.functions} funções").row()]

        conta = {s: sum(1 for f in rep.findings if f.severity == s) for s in _RANK}
        ms = MeasurementSet()
        corte = _RANK.get(p.reprovar, -1)
        for s, n in conta.items():
            ms.add(Measurement(f"fw_concorrencia_{s.replace('é', 'e')}", n, "variáveis",
                               limit_max=0 if _RANK[s] <= corte else None,
                               description=f"variáveis compartilhadas de gravidade {s}",
                               limit_source="parâmetro do bloco" if _RANK[s] <= corte else ""))
        msg = (f"{conta['alta']} alta, {conta['média']} média, {conta['baixa']} baixa "
               f"em {rep.functions} funções")
        if not ms.all_within_limits():
            altas = [f.var for f in rep.findings if _RANK[f.severity] <= corte]
            return self._fail(f"{msg}: {', '.join(altas[:6])}", measurements=ms)
        return self._pass(msg, measurements=ms)
