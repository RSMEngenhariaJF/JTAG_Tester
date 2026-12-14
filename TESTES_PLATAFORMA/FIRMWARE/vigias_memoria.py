"""Bloco — vigias de memória em execução (guarda de pilha, vetor, ponteiro nulo, estado).

Usa os comparadores do DWT com trace de dados pelo SWO (sem mudar o firmware):
cada vigia é uma faixa de memória e cada acesso a ela chega com o PC de quem o
fez. Até 4 vigias no Cortex-M3/M4/M7.

- Pilha: escrita no fundo da pilha principal (faixa de N bytes acima do
  limite do linker) = a pilha encostou no limite.
- Vetores: escrita na palavra logo depois do vetor por função que não é dona
  do vizinho = estouro do vetor (os donos vêm da análise estática do .elf).
- Ponteiro nulo: acesso a 0x00..0xFF (desreferência de NULL ou de campo de
  struct nula). No STM32 esse acesso não falha (H7: ITCM; F4: alias da flash).
- Estados: escritas numa variável enum, valores fora do enum e transições não
  permitidas ("EST_OCIOSO>EST_MEDINDO, ...").

"Ações durante o teste" escreve variáveis na hora marcada — ex.: ligar um modo
de teste do firmware ("g_bug = 1 @ 0.5 s").
"""

import contextlib

from core.analysis.evidence import csv_text, save_evidence
from core.analysis.metrics import Measurement, MeasurementSet
from core.firmware.blockkit import (
    ELF_HELP,
    ActionRunner,
    firmware_audit,
    load_firmware,
    parse_actions,
    table,
    target_skip,
)
from core.firmware.dwt import TraceConfig, TraceUnavailableError, capture, num_comparators
from core.firmware.elf import ElfError
from core.firmware.expr import locate, read_scalar
from core.firmware.guards import array_guard, enum_guard, evaluate, null_guard, stack_guard
from core.firmware.races import accesses, contexts_by_function
from core.firmware.stack import stack_region
from core.firmware.trace_report import capture_steps, project_cpu_hz
from tests_builtin.base import BuiltinTest, TestResult
from tests_builtin.params import Bool, Float, Int, Text


def _specs(text: str) -> list[tuple[str, str]]:
    """ "g_estado = A>B, B>C | outro" → [("g_estado", "A>B; B>C"), ("outro", "")]."""
    out = []
    for part in text.replace("\n", "|").split("|"):
        if not part.strip():
            continue
        var, _, trans = part.partition("=")
        out.append((var.strip(), trans.replace(",", ";").strip()))
    return out


class FirmwareVigiasMemoria(BuiltinTest):
    """Pega estouro de pilha/vetor, ponteiro nulo e estado inválido com o firmware rodando."""

    name        = "Firmware — Vigias de memória (pilha, vetor, nulo, estado)"
    category    = "Firmware"
    description = ("Com o firmware rodando, vigia pelo DWT/SWO o fundo da pilha, o vizinho de "
                   "vetores, o endereço 0 (ponteiro nulo) e variáveis de estado (enum), e "
                   "aponta a função e a linha que causaram cada violação.")
    params = {
        "elf":        Text(".elf (opcional)", "", "vazio = .elf do projeto", help=ELF_HELP),
        "cpu_hz":     Int("Clock da CPU (0 = do projeto)", 0, minimum=0, maximum=1_000_000_000,
                          unit="Hz"),
        "swo_hz":     Int("Velocidade SWO", 2_000_000, minimum=1_000, maximum=100_000_000,
                          unit="Hz"),
        "ref_hz":     Int("Clock de referência do SWO (0 = CPU)", 0, minimum=0,
                          maximum=1_000_000_000, unit="Hz"),
        "tempo_s":    Float("Duração", 2.0, minimum=0.05, maximum=3600.0, unit="s",
                            help="Exercite o firmware nesse período (comandos, entradas)"),
        "pilha":      Bool("Guarda de pilha principal", True),
        "pilha_bytes": Int("Faixa vigiada no fundo da pilha", 64, minimum=4, maximum=65536,
                           unit="bytes"),
        "tamanho_pilha": Int("Tamanho da pilha (0 = pelo .elf)", 0, minimum=0,
                             maximum=16_777_216, unit="bytes"),
        "vetores":    Text("Vetores a guardar", "", "nomes separados por ';'"),
        "donos":      Text("Funções que podem escrever depois dos vetores", "",
                           "além das achadas no .elf; separadas por ';'"),
        "nulo":       Bool("Ponteiro nulo (0x00..0xFF)", True),
        "estados":    Text("Variáveis de estado (enum)", "",
                           "var = ORIGEM>DESTINO, ... | outra_var",
                           help="Sem transições: só valores fora do enum"),
        "acoes":      Text("Ações durante o teste", "", "g_bug = 1 @ 0.5 s; ..."),
        "reprovar":   Bool("Reprovar se houver violação", True),
    }

    def _run(self, pal) -> TestResult:
        p = self.p
        mem = pal.mem
        try:
            image = load_firmware(p.elf)
        except ValueError as exc:
            return self._fail(str(exc))
        self.audit["firmware"] = firmware_audit(image, mem)
        if motivo := target_skip(mem, "dwt", "itm-swo", "data-watch"):
            return self._skip(motivo)
        guards = []
        try:
            if p.pilha:
                reg = stack_region(image, p.tamanho_pilha)
                guards.append(stack_guard(reg.bottom, p.pilha_bytes))
            donos = {s.strip() for s in p.donos.split(";") if s.strip()}
            for v in (s.strip() for s in p.vetores.split(";")):
                if v:
                    guards.append(array_guard(image, v, donos))
            if p.nulo:
                guards.append(null_guard())
            for var, trans in _specs(p.estados):
                guards.append(enum_guard(image, var, trans))
            acoes = ActionRunner(image, mem, parse_actions(p.acoes))
        except (ValueError, KeyError, ElfError) as exc:
            return self._fail(str(exc))
        if not guards:
            return self._fail("nenhum vigia escolhido")
        ncomp = num_comparators(mem) or 4
        if len(guards) > ncomp:
            return self._fail(f"{len(guards)} vigias para {ncomp} comparador(es) do núcleo: "
                              "escolha menos")
        start_values = {}
        for g in guards:
            if g.kind == "estado":
                with contextlib.suppress(Exception):
                    start_values[g.name] = int(read_scalar(mem, locate(image, g.name, mem)))
        cpu_hz = p.cpu_hz or project_cpu_hz()
        watches = [g.watch() for g in guards]
        cfg = TraceConfig(exceptions=False, timestamps=True, watches=watches)
        try:
            cap = capture(mem, cfg, cpu_hz, p.swo_hz, p.tempo_s, p.ref_hz, on_poll=acoes.poll)
        except TraceUnavailableError as exc:
            return self._skip(str(exc)) if "sonda" in str(exc) else self._fail(str(exc))
        acoes.finish()
        acc = accesses(cap.events, cap.tick_s, watches, image, contexts_by_function(image))
        viol, trans = evaluate(acc, guards, start_values)

        passos = capture_steps(cap, "; ".join(g.note for g in guards))
        for t, a in acoes.done:
            passos.append([str(len(passos) + 1), "Ação", f"{t:.2f} s", f"{a.expr} = {a.value:g}",
                           ""])
        self.audit["passos"] = passos
        resumo = []
        for g in guards:
            mine = [x for x in viol if x.guard == g.name]
            hits = sum(1 for a in acc if a.var == g.name)
            resumo.append([g.kind, g.name, hits, len(mine),
                           "\n".join(dict.fromkeys(x.where for x in mine[:20]))
                           if mine else "—"])
        tabelas = [
            table("Vigias", ["Tipo", "Vigia", "Acessos", "Violações", "Onde"], resumo,
                  [9, 22, 10, 10, 49]),
            table(f"Violações ({len(viol)})", ["t (ms)", "Vigia", "Tipo", "O quê", "Contexto",
                                               "Onde"],
                  [[f"{x.t * 1e3:.3f}", x.guard, x.kind, x.what, x.context, x.where]
                   for x in viol[:60]], [9, 14, 14, 25, 14, 24])]
        for g in guards:
            if g.kind == "estado" and trans.get(g.name):
                nm = g.values
                tabelas.append(table(f"Transições de {g.name}", ["De", "Para", "Vezes",
                                                                  "Permitida"],
                                     [[nm.get(a, a), nm.get(b, b), n,
                                       "—" if g.allowed is None else
                                       ("sim" if (a, b) in g.allowed else "NÃO")]
                                      for (a, b), n in sorted(trans[g.name].items())],
                                     [30, 30, 15, 25]))
        self.audit["tabelas"] = tabelas
        self.audit["evidencias"] = [save_evidence(
            self.name, "violacoes.csv",
            csv_text(["t_s", "vigia", "tipo", "o_que", "contexto", "onde", "valor"],
                     [[f"{x.t:.9f}", x.guard, x.kind, x.what, x.context, x.where, str(x.value)]
                      for x in viol]), f"{len(viol)} violação(ões)").row()]

        ms = MeasurementSet()
        for g in guards:
            n = sum(1 for x in viol if x.guard == g.name)
            ms.add(Measurement(f"fw_vigia_{''.join(c if c.isalnum() else '_' for c in g.name)}",
                               n, "violações", limit_max=0 if p.reprovar else None,
                               description=f"{g.kind}: {g.note}",
                               limit_source="parâmetro do bloco" if p.reprovar else ""))
        ms.add(Measurement("fw_trace_overflows", cap.overflows, "",
                           description="pacotes perdidos pelo ITM (0 = captura completa)"))
        tipos = sorted({x.kind for x in viol})
        msg = (f"{len(viol)} violação(ões) em {len(guards)} vigia(s)"
               + (f": {', '.join(tipos)} — {viol[0].where}" if viol else ""))
        if cap.overflows and not viol:
            msg += f" ({cap.overflows} overflow(s): pode ter perdido eventos)"
        if not ms.all_within_limits():
            return self._fail(msg, measurements=ms)
        return self._pass(msg, measurements=ms)
