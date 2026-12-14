"""Bloco — auditoria estática do binário (sem placa).

Lê o .elf (Cortex-M) e procura defeitos clássicos de firmware, bare-metal ou
RTOS, com ou sem HAL: pilha no pior caso (principal, interrupções e tarefas),
recursão, funções não reentrantes, retorno de HAL ignorado, watchdog alimentado
em interrupção, chamada bloqueante ou não reentrante em interrupção, ponto
flutuante por software, alocação dinâmica e o mapa de memória (o vizinho de cada
vetor, que é o que um estouro corrompe).

É heurística: o resultado é uma lista de suspeitas com arquivo e linha, para
revisão por quem conhece o firmware. Os vigias em execução (guarda de pilha,
guarda de vetor, ponteiro nulo, máquina de estados, heap) confirmam na placa.
"""

from core.analysis.evidence import csv_text, save_evidence
from core.analysis.metrics import Measurement, MeasurementSet
from core.firmware.audit_static import ERROR_TYPES, RANK, audit
from core.firmware.blockkit import ELF_HELP, arm_only, firmware_audit, load_firmware, table
from tests_builtin.base import BuiltinTest, TestResult
from tests_builtin.params import Choice, Int, Text

_CHECKS = {
    "pilha": "Pilha", "reentrancia": "Reentrância", "retorno": "Retorno ignorado",
    "watchdog": "Watchdog", "isr": "Interrupção", "float": "Ponto flutuante",
    "heap": "Heap", "memoria": "Memória",
}


class FirmwareAuditoriaEstatica(BuiltinTest):
    """Defeitos clássicos de firmware encontrados no .elf, sem placa."""

    name        = "Firmware — Auditoria estática do binário (sem placa)"
    category    = "Firmware"
    description = ("Analisa o .elf sem placa: pilha no pior caso (principal, interrupções e "
                   "tarefas do RTOS), recursão, reentrância, retorno de HAL ignorado, watchdog "
                   "alimentado em interrupção, chamadas bloqueantes em interrupção, ponto "
                   "flutuante por software, heap e mapa de memória.")
    params = {
        "elf":         Text(".elf (opcional)", "", "vazio = .elf do projeto", help=ELF_HELP),
        "tamanho_pilha": Int("Tamanho da pilha principal (0 = pelo .elf)", 0, minimum=0,
                             maximum=16_777_216, unit="bytes"),
        "profundidade": Int("Profundidade máxima das recursões (0 = desconhecida)", 0,
                            minimum=0, maximum=100_000,
                            help="Com 0, a recursão conta um nível e o pior caso de pilha "
                                 "vira limite inferior"),
        "tipos_erro":  Text("Tipos de retorno que indicam erro", "; ".join(ERROR_TYPES),
                            "separados por ';'",
                            help="Chamadas a funções que devolvem esses tipos precisam ler o "
                                 "retorno (ex.: HAL_StatusTypeDef, esp_err_t, osStatus_t)"),
        "ignorar":     Text("Funções/variáveis a ignorar", "", "nomes separados por ';'"),
        "reprovar":    Choice("Reprovar a partir de", ("alta", "média", "nunca"), "alta"),
    }

    def _run(self, pal) -> TestResult:
        p = self.p
        try:
            image = load_firmware(p.elf)
        except ValueError as exc:
            return self._fail(str(exc))
        mem = getattr(pal, "mem", None)
        self.audit["firmware"] = firmware_audit(image, mem)
        if motivo := arm_only(image, "a auditoria estática"):
            return self._skip(motivo)
        tipos = tuple(s.strip() for s in p.tipos_erro.split(";") if s.strip())
        ignorar = {s.strip() for s in p.ignorar.split(";") if s.strip()}
        try:
            rep = audit(image, p.tamanho_pilha, tipos, ignorar, p.profundidade)
        except ImportError:
            return self._fail("capstone não instalado (vem com o pyOCD: pip install pyocd)")

        rows = [[i.severity.upper(), _CHECKS.get(i.check, i.check), i.title, i.detail,
                 "\n".join(i.where)] for i in rep.items]
        stack_rows = []
        for u in rep.stack:
            pct = f"{100 * u.need / u.available:.0f}%" if u.available else ""
            stack_rows.append([u.context, ("≥ " if u.lower_bound else "") + f"{u.need}",
                               u.available or "", pct, " → ".join(u.path[:10]), u.note])
        tabelas = [
            table("Achados", ["Gravidade", "Verificação", "O quê", "Detalhe", "Onde"], rows,
                  [9, 12, 20, 39, 20]),
            table("Pilha no pior caso (bytes)",
                  ["Contexto", "Pior caso", "Disponível", "Uso", "Caminho", "Observação"],
                  stack_rows, [18, 9, 9, 6, 30, 28]),
        ]
        if rep.tasks:
            tabelas.append(table("Tarefas do RTOS", ["Tarefa", "Função", "Pilha (B)", "Criada por",
                                                     "Onde"],
                                 [[t.name, t.func, t.stack or "?", t.api, t.where]
                                  for t in rep.tasks], [16, 18, 10, 18, 38]))
        if rep.neighbors:
            tabelas.append(table("Mapa de memória: vizinho de cada vetor (o que um estouro "
                                 "corrompe)", ["Vetor", "Termina em", "Vizinho", "Folga (B)"],
                                 rep.neighbors, [40, 16, 30, 14]))
        if rep.padding:
            tabelas.append(table("Folgas (padding) nas structs", ["Struct", "Tamanho",
                                                                  "Folga (B)", "Onde"],
                                 rep.padding, [26, 10, 10, 54]))
        self.audit["tabelas"] = tabelas
        modo = "RTOS" if rep.rtos else "bare-metal"
        fpu = "em uso" if rep.fpu else "não usada"
        limites = [f"{rep.functions} funções analisadas; modo {modo}; FPU {fpu}", *rep.limits]
        self.audit["passos"] = [[str(i), "Limitação" if i > 1 else "Escopo", "", t, ""]
                                for i, t in enumerate(limites, 1)]
        self.audit["evidencias"] = [save_evidence(
            self.name, "auditoria_estatica.csv",
            csv_text(["gravidade", "verificacao", "o_que", "detalhe", "onde"],
                     [[c.replace("\n", " | ") for c in r] for r in rows]),
            f"{len(rows)} achado(s) em {rep.functions} funções").row()]

        corte = RANK.get(p.reprovar, -1)
        ms = MeasurementSet()
        for s in ("alta", "média", "baixa"):
            n = rep.count(s)
            ms.add(Measurement(f"fw_auditoria_{s.replace('é', 'e')}", n, "achados",
                               limit_max=0 if RANK[s] <= corte else None,
                               description=f"achados de gravidade {s}",
                               limit_source="parâmetro do bloco" if RANK[s] <= corte else ""))
        msg = (f"{rep.count('alta')} alta, {rep.count('média')} média, {rep.count('baixa')} "
               f"baixa em {rep.functions} funções ({modo})")
        if not ms.all_within_limits():
            ruins = [i.title for i in rep.items if RANK[i.severity] <= corte]
            return self._fail(f"{msg}: {'; '.join(ruins[:5])}", measurements=ms)
        return self._pass(msg, measurements=ms)
