"""Bloco — histórico de execução por trace de instruções (J-Trace PRO).

Captura o trace contínuo (STRACE da SEGGER, pelos pinos TRACECLK/TRACEDATA)
durante o tempo pedido ou até o núcleo parar/falhar, e mostra as últimas
funções executadas em ordem — o "como chegou aqui" antes de um travamento —
e quantas funções do .elf rodaram na janela.

Cada linha da sequência é marcada quando a função é tratadora de interrupção
(vetor) e quando acessa variável compartilhada suspeita (análise estática).
O pylink entrega só os endereços na ordem (strace_read), sem carimbo de tempo:
a ordem é exata, o tempo não — para tempo, use o bloco "Linha do tempo (SWO)".

Requer J-Trace PRO, os pinos de trace da placa ligados ao conector de 19/20
pinos de trace e o J-Link Software instalado. Bloco ainda não validado em
bancada: a configuração dos pinos de trace no alvo depende do microcontrolador.
"""

import time
from contextlib import suppress

from core.analysis.evidence import csv_text, save_evidence
from core.firmware.blockkit import ELF_HELP, firmware_audit, load_firmware, table, target_skip
from core.firmware.fault import read_fault_status
from core.firmware.segger import collapse_calls, jlink_of
from core.firmware.vectors import vector_table
from tests_builtin.base import BuiltinTest, TestResult
from tests_builtin.params import Bool, Choice, Float, Int, Text


class FirmwareHistoricoTrace(BuiltinTest):
    """Últimas funções executadas, pelo trace de instruções da J-Trace."""

    name        = "Firmware — Histórico de execução (trace, J-Trace)"
    category    = "Firmware"
    description = ("Captura o trace de instruções pela J-Trace PRO e mostra a sequência das "
                   "últimas funções executadas (útil antes de um travamento) e as funções "
                   "que rodaram na janela.")
    params = {
        "elf":        Text(".elf (opcional)", "", "vazio = .elf do projeto", help=ELF_HELP),
        "largura":    Choice("Largura da porta de trace", ("4", "2", "1"), "4", help="bits"),
        "tempo_s":    Float("Tempo máximo de captura", 2.0, minimum=0.01, maximum=600.0,
                            unit="s"),
        "ate_falha":  Bool("Parar a captura quando houver falha ou o núcleo parar", True),
        "instrucoes": Int("Instruções a ler do buffer", 4096, minimum=16, maximum=65536),
        "retomar":    Bool("Retomar o núcleo depois de ler", True),
        "marcar":     Bool("Marcar interrupções e acessos a variáveis suspeitas", True),
    }

    def _run(self, pal) -> TestResult:
        p = self.p
        mem = pal.mem
        if motivo := target_skip(mem, "etm"):
            return self._skip(motivo)
        jl = jlink_of(mem)
        if jl is None:
            return self._skip("trace de instruções precisa da J-Trace (sonda atual não é SEGGER)")
        try:
            image = load_firmware(p.elf)
        except ValueError as exc:
            return self._fail(str(exc))
        self.audit["firmware"] = firmware_audit(image, mem)

        jl.strace_configure(int(p.largura))
        jl.strace_start()
        t0 = time.perf_counter()
        motivo = "tempo esgotado"
        while time.perf_counter() - t0 < p.tempo_s:
            if p.ate_falha:
                if mem.is_halted():
                    motivo = "núcleo parou"
                    break
                if read_fault_status(mem).any:
                    motivo = "falha registrada"
                    break
            time.sleep(0.01)
        parei = False
        if not mem.is_halted():
            mem.halt()                       # o STRACE para sozinho quando o núcleo para
            parei = True
        with suppress(Exception):
            jl.strace_stop()
        addrs = list(reversed(jl.strace_read(p.instrucoes)))     # do mais antigo ao mais novo
        if parei and p.retomar:
            mem.resume()
        if not addrs:
            return self._fail("nenhuma instrução no buffer de trace (pinos de trace ligados e "
                              "configurados? largura da porta certa?)")

        seq = collapse_calls(image, addrs)
        notas = self._notas(image) if p.marcar else {}
        ultimas = seq[-40:]
        executadas = sorted({n for n, _ in seq})
        total = len(image.functions())
        self.audit["tabelas"] = [
            table(f"Últimas funções executadas (mais recente por último; {motivo})",
                  ["#", "Função", "Instruções seguidas", "Observação"],
                  [[i + 1, n, c, notas.get(n, "")] for i, (n, c) in enumerate(ultimas)],
                  [6, 34, 16, 44]),
            table(f"Funções que rodaram na janela ({len(executadas)} de {total} do .elf)",
                  ["Função"], [[n] for n in executadas])]
        ultima = image.where(addrs[-1])
        self.audit["evidencias"] = [save_evidence(
            self.name, "trace.csv",
            csv_text(["ordem", "endereco", "onde"],
                     [[i, f"0x{a:08X}", image.where(a)] for i, a in enumerate(addrs)]),
            f"{len(addrs)} instruções do trace").row()]
        return self._pass(f"{len(addrs)} instruções; última em {ultima}; {motivo}")

    @staticmethod
    def _notas(image) -> dict[str, str]:
        """Função -> "interrupção (vetor N)" e/ou "acessa X (gravidade)"."""
        notas: dict[str, list[str]] = {}
        for v in vector_table(image):
            if v.number >= 2:
                notas.setdefault(v.handler, []).append(f"interrupção (vetor {v.number})")
        try:
            from core.firmware.static_races import analyze
            rep = analyze(image)
        except Exception:                                  # sem capstone: só os vetores
            rep = None
        if rep is not None:
            grav = {f.var: f.severity for f in rep.findings if f.severity != "baixa"}
            for a in rep.accesses:
                if a.var in grav:
                    txt = f"acessa {a.var} ({grav[a.var]})"
                    if txt not in notas.setdefault(a.func, []):
                        notas[a.func].append(txt)
        return {f: "; ".join(v) for f, v in notas.items()}
