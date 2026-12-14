"""Bloco — console RTT do firmware: mensagens esperadas e proibidas.

Lê o canal RTT pela porta de debug (qualquer sonda), com o instante de chegada
de cada linha. Opcionalmente envia um comando ao firmware no início. Aprova
quando todas as mensagens esperadas aparecem e nenhuma proibida aparece.
O log completo vai para o relatório e para um arquivo de evidência.
"""

import re
import time

from core.analysis.evidence import save_evidence
from core.firmware.blockkit import ELF_HELP, firmware_audit, load_firmware, table
from core.firmware.flashcheck import parse_ranges
from core.firmware.rtt import RttConsole, RttError, find_control_block
from tests_builtin.base import BuiltinTest, TestResult
from tests_builtin.params import Float, Int, Text


def _patterns(text: str) -> list[re.Pattern]:
    return [re.compile(s.strip()) for s in text.split(";") if s.strip()]


class FirmwareConsoleRtt(BuiltinTest):
    """Lê o console RTT e procura mensagens esperadas e proibidas."""

    name        = "Firmware — Console RTT"
    category    = "Firmware"
    description = ("Lê o console RTT do firmware pela porta de debug (ST-Link, FT2232H ou "
                   "J-Link), com hora de chegada de cada linha. Pode enviar um comando. "
                   "Aprova quando as mensagens esperadas aparecem e nenhuma proibida aparece.")
    params = {
        "elf":      Text(".elf (opcional)", "", "vazio = .elf do projeto",
                         help=ELF_HELP + " Usado para achar o símbolo _SEGGER_RTT."),
        "tempo_s":  Float("Tempo de escuta", 5.0, minimum=0.1, maximum=3600.0, unit="s"),
        "esperar":  Text("Mensagens esperadas (regex)", "", "ex.: boot ok; tick \\d+",
                         help="Separadas por ';'. Todas precisam aparecer."),
        "proibir":  Text("Mensagens proibidas (regex)", "", "ex.: erro; assert",
                         help="Separadas por ';'. Nenhuma pode aparecer."),
        "comando":  Text("Comando a enviar (opcional)", "", "ex.: ping",
                         help="Enviado no início, com quebra de linha, pelo canal de descida"),
        "canal":    Int("Canal RTT", 0, minimum=0, maximum=15),
        "busca":    Text("Faixa de busca do bloco (sem .elf)", "0x20000000-0x2001FFFF",
                         help="Usada só se o .elf não tiver o símbolo _SEGGER_RTT"),
    }

    def _run(self, pal) -> TestResult:
        p = self.p
        mem = pal.mem
        try:
            image = load_firmware(p.elf, required=False)
            esperar, proibir = _patterns(p.esperar), _patterns(p.proibir)
            faixa = parse_ranges(p.busca)[0] if p.busca.strip() else None
        except (ValueError, re.error) as exc:
            return self._fail(str(exc))
        self.audit["firmware"] = firmware_audit(image, mem)

        busca = (faixa[0], faixa[1] - faixa[0] + 1) if faixa else None
        addr = find_control_block(mem, image, busca)
        if addr is None:
            return self._fail("bloco RTT não encontrado (o firmware inclui RTT? informe o .elf "
                              "ou ajuste a faixa de busca)")

        t0 = time.perf_counter()
        console = None
        while console is None:                      # o firmware pode ainda estar iniciando
            try:
                console = RttConsole(mem, addr)
            except RttError as exc:
                if time.perf_counter() - t0 > min(p.tempo_s, 2.0):
                    return self._fail(str(exc))
                time.sleep(0.05)
        if p.canal >= len(console.up):
            return self._fail(f"canal {p.canal} não existe (o firmware tem {len(console.up)})")
        if p.comando.strip():
            n = console.write((p.comando.strip() + "\n").encode("utf-8"))
            self.audit["passos"] = [["1", "comando RTT", "0", p.comando.strip(),
                                     f"{n} bytes enviados"]]

        linhas: list[tuple[float, str]] = []
        resto = ""
        fim = time.perf_counter() + p.tempo_s
        while time.perf_counter() < fim:
            data = console.read(p.canal)
            if data:
                agora = time.perf_counter() - t0
                resto += data.decode("utf-8", "replace")
                *completas, resto = resto.split("\n")
                linhas += [(agora, s.rstrip("\r")) for s in completas]
            else:
                time.sleep(0.01)
        if resto:
            linhas.append((time.perf_counter() - t0, resto))

        log = [f"[{t:8.3f} s] {s}" for t, s in linhas]
        self.audit["console"] = log[-400:] if len(log) > 400 else log
        ev = save_evidence(self.name, "console_rtt.txt", "\n".join(log) + "\n",
                           f"{len(linhas)} linha(s) do canal RTT {p.canal}")
        self.audit["evidencias"] = [ev.row()]

        textos = [s for _, s in linhas]
        faltando = [r.pattern for r in esperar if not any(r.search(s) for s in textos)]
        achadas = [(r.pattern, next(s for s in textos if r.search(s)))
                   for r in proibir if any(r.search(s) for s in textos)]
        decis = [["PASS" if r.pattern not in faltando else "FAIL", f"esperada: {r.pattern}"]
                 for r in esperar]
        decis += [["FAIL", f"proibida: {pat} → \"{s}\""] for pat, s in achadas]
        if decis:
            self.audit["tabelas"] = [table("Mensagens verificadas", ["Status", "Regra"], decis,
                                           [12, 88])]
        resumo = f"{len(linhas)} linha(s) em {p.tempo_s:g} s"
        if faltando or achadas:
            partes = []
            if faltando:
                partes.append("faltaram: " + ", ".join(faltando))
            if achadas:
                partes.append("proibidas: " + ", ".join(pat for pat, _ in achadas))
            return self._fail(f"{resumo}; " + "; ".join(partes))
        extra = f"; {len(esperar)} esperada(s) encontrada(s)" if esperar else ""
        return self._pass(resumo + extra)
