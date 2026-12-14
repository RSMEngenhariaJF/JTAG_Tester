"""Bloco — RAM suja: variável sem inicialização muda o comportamento?

Depois de um reset, a RAM não zerada pelo código de partida (a pilha, seções
.noinit, áreas fora de .data/.bss) guarda o que havia antes. Uma variável local
lida antes de receber valor, ou um buffer usado sem limpar, faz o firmware se
comportar diferente conforme esse lixo — o defeito que "some" com o depurador
e aparece em campo.

O bloco repete N vezes: reset com o núcleo parado no vetor de reset, pinta a
área com um padrão diferente (0x00, 0xFF, 0x5A…), deixa o firmware rodar e lê
as variáveis observadas. Se alguma muda com o padrão, o firmware depende de
memória não inicializada. Ainda não validado em bancada.
"""

import time

from core.analysis.evidence import csv_text, save_evidence
from core.analysis.metrics import Measurement, MeasurementSet
from core.firmware.blockkit import ELF_HELP, firmware_audit, load_firmware, table
from core.firmware.elf import ElfError
from core.firmware.expr import locate, read_scalar, text_of
from core.firmware.stack import stack_region
from tests_builtin.base import BuiltinTest, TestResult
from tests_builtin.params import Choice, Float, Int, Text


def _patterns(text: str) -> list[int]:
    out = []
    for part in text.replace(",", ";").split(";"):
        if part.strip():
            v = int(part.strip(), 0)
            if not 0 <= v <= 0xFF:
                raise ValueError(f"padrão {part.strip()}: use um byte (0x00..0xFF)")
            out.append(v)
    if len(out) < 2:
        raise ValueError("informe pelo menos dois padrões diferentes")
    return out


def _range(text: str) -> tuple[int, int]:
    a, sep, b = text.partition("-")
    if not sep:
        raise ValueError("faixa no formato 0x20000000-0x20001000")
    lo, hi = int(a.strip(), 0) & ~3, int(b.strip(), 0) & ~3
    if hi <= lo:
        raise ValueError("faixa vazia")
    return lo, hi


def _fill(mem, lo: int, hi: int, byte: int) -> None:
    word = byte * 0x01010101
    n = (hi - lo) // 4
    if hasattr(mem, "write_block32"):
        for i in range(0, n, 256):
            mem.write_block32(lo + 4 * i, [word] * min(256, n - i))
    else:
        for i in range(n):
            mem.write_mem32(lo + 4 * i, word)


class FirmwareRamSuja(BuiltinTest):
    """Pinta a RAM não inicializada com padrões diferentes e compara o comportamento."""

    name        = "Firmware — RAM suja (variável sem inicialização)"
    category    = "Firmware"
    description = ("Reseta o microcontrolador várias vezes pintando a pilha (ou outra área não "
                   "inicializada) com padrões diferentes e confere se as variáveis observadas "
                   "mudam: se mudam, o firmware lê memória sem inicializar.")
    params = {
        "elf":       Text(".elf (opcional)", "", "vazio = .elf do projeto", help=ELF_HELP),
        "observar":  Text("Variáveis observadas", "", "separadas por ';' (resultados, estados)"),
        "padroes":   Text("Padrões (bytes)", "0x00; 0xFF; 0x5A", "separados por ';'"),
        "area":      Choice("Área pintada", ("pilha", "faixa"), "pilha"),
        "faixa":     Text("Faixa (se área = faixa)", "", "0x20000000-0x20001000",
                          help="Ex.: seção .noinit. Não pinte .data/.bss: a partida as "
                               "reescreve"),
        "tamanho_pilha": Int("Tamanho da pilha (0 = pelo .elf)", 0, minimum=0,
                             maximum=16_777_216, unit="bytes"),
        "tempo_s":   Float("Tempo rodando antes de ler", 1.0, minimum=0.01, maximum=600.0,
                           unit="s"),
    }

    def _run(self, pal) -> TestResult:
        p = self.p
        mem = pal.mem
        if not all(hasattr(mem, a) for a in ("reset_and_halt", "resume")):
            return self._skip("a sonda em uso não para o núcleo no vetor de reset "
                              "(use o ST-Link ou a J-Link)")
        try:
            image = load_firmware(p.elf)
            pats = _patterns(p.padroes)
            if p.area == "pilha":
                reg = stack_region(image, p.tamanho_pilha)
                lo, hi, origem = reg.bottom, reg.top, f"pilha ({reg.origin})"
            else:
                lo, hi = _range(p.faixa)
                origem = "faixa informada"
            nomes = [s.strip() for s in p.observar.split(";") if s.strip()]
            locs = [locate(image, n, mem) for n in nomes]
        except (ValueError, KeyError, ElfError) as exc:
            return self._fail(str(exc))
        if not locs:
            return self._fail("informe as variáveis observadas")
        self.audit["firmware"] = firmware_audit(image, mem)

        valores: dict[int, list] = {}
        for pat in pats:
            mem.reset_and_halt()
            _fill(mem, lo, hi, pat)
            mem.resume()
            time.sleep(p.tempo_s)
            valores[pat] = [read_scalar(mem, loc) for loc in locs]

        rows, mudam = [], []
        for i, (n, loc) in enumerate(zip(nomes, locs, strict=True)):
            vs = [valores[pat][i] for pat in pats]
            muda = len({repr(v) for v in vs}) > 1
            if muda:
                mudam.append(n)
            rows.append([n, *[text_of(v, loc.ctype) for v in vs],
                         "MUDA com o padrão" if muda else "igual"])
        self.audit["passos"] = [
            ["1", "Área pintada", "", f"0x{lo:08X}..0x{hi:08X} ({hi - lo} B) — {origem}", ""],
            ["2", "Rodadas", "", f"{len(pats)} resets, {p.tempo_s:g} s cada: padrões "
             + ", ".join(f"0x{x:02X}" for x in pats), ""]]
        self.audit["tabelas"] = [table(
            "Variáveis observadas por padrão",
            ["Variável", *[f"0x{x:02X}" for x in pats], "Resultado"], rows)]
        self.audit["evidencias"] = [save_evidence(
            self.name, "ram_suja.csv",
            csv_text(["variavel", *[f"0x{x:02X}" for x in pats], "resultado"], rows),
            f"{len(nomes)} variável(is), {len(pats)} padrões").row()]
        ms = MeasurementSet()
        ms.add(Measurement("fw_ram_suja_variaveis", len(mudam), "variáveis", limit_max=0,
                           description="variáveis que mudam com o conteúdo da RAM não "
                                       "inicializada", limit_source="critério do bloco"))
        if mudam:
            return self._fail(f"dependem de RAM não inicializada: {', '.join(mudam)} "
                              "(procure leitura de local sem valor inicial nas funções que as "
                              "calculam)", measurements=ms)
        return self._pass(f"{len(nomes)} variável(is) iguais com {len(pats)} padrões",
                          measurements=ms)
