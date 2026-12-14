"""Bloco — uso máximo da pilha principal (marca d'água), sem mudar o firmware.

Reseta e para o núcleo no vetor de reset, pinta a pilha (MSP) com um padrão,
deixa o firmware rodar pelo tempo pedido e mede até onde o padrão foi
sobrescrito. Os limites da pilha vêm dos símbolos do linker no .elf.

Atenção: o resultado é o máximo atingido no cenário exercitado durante o
teste, não o pior caso possível do firmware.
"""

import time

from core.analysis.metrics import Measurement, MeasurementSet
from core.firmware.blockkit import ELF_HELP, firmware_audit, load_firmware, table, target_skip
from core.firmware.stack import measure, paint, stack_region
from tests_builtin.base import BuiltinTest, TestResult
from tests_builtin.params import Float, Int, Text


class FirmwareUsoPilha(BuiltinTest):
    """Mede o uso máximo da pilha principal com o firmware rodando."""

    name        = "Firmware — Uso de pilha (marca d'água)"
    category    = "Firmware"
    description = ("Reseta o microcontrolador, pinta a pilha principal com um padrão pela "
                   "sonda, deixa o firmware rodar e mede o uso máximo da pilha. Aprova se "
                   "ficar abaixo do limite (% do tamanho reservado).")
    params = {
        "elf":        Text(".elf (opcional)", "", "vazio = .elf do projeto", help=ELF_HELP),
        "tempo_s":    Float("Tempo rodando antes de medir", 2.0, minimum=0.1, maximum=3600.0,
                            unit="s", help="Exercite as funções de interesse nesse período"),
        "tamanho":    Int("Tamanho da pilha (0 = pelo .elf)", 0, minimum=0, maximum=16_777_216,
                          unit="bytes"),
        "limite_pct": Float("Uso máximo aceito", 80.0, minimum=1.0, maximum=100.0, unit="%"),
    }

    def _run(self, pal) -> TestResult:
        p = self.p
        mem = pal.mem
        if not all(hasattr(mem, a) for a in ("reset_and_halt", "resume")):
            return self._skip("a sonda em uso não para o núcleo no vetor de reset "
                              "(use o ST-Link ou a J-Link)")
        try:
            image = load_firmware(p.elf)
            region = stack_region(image, p.tamanho)
        except ValueError as exc:
            return self._fail(str(exc))
        self.audit["firmware"] = firmware_audit(image, mem)
        if motivo := target_skip(mem, "cortexm-scb"):
            return self._skip(motivo)

        mem.reset_and_halt()
        pintados = paint(mem, region)
        mem.resume()
        time.sleep(p.tempo_s)
        if getattr(mem, "_is_h7", False) and hasattr(mem, "reconnect"):
            mem.reconnect()                         # H7: ver StLinkADIv5.reconnect()
        usado = measure(mem, region)
        if hasattr(mem, "is_halted") and mem.is_halted():
            mem.resume()

        pct = 100.0 * usado / region.size
        self.audit["passos"] = [
            ["1", "reset e parada no vetor", "", "reset_and_halt()", ""],
            ["2", "pintura", "", f"{pintados} bytes com 0xA5A5A5A5",
             f"0x{region.bottom:08X}..0x{region.top:08X}"],
            ["3", "execução", f"{p.tempo_s * 1000:.0f}", "resume()", ""],
            ["4", "medição", "", "1ª palavra alterada a partir do fundo",
             f"{usado} de {region.size} bytes"]]
        self.audit["tabelas"] = [table("Pilha principal (MSP)", ["Item", "Valor"], [
            ["Região", f"0x{region.bottom:08X} .. 0x{region.top:08X} ({region.origin})"],
            ["Tamanho reservado", f"{region.size} bytes"],
            ["Uso máximo medido", f"{usado} bytes ({pct:.1f}%)"],
            ["Folga", f"{region.size - usado} bytes"]], [35, 65])]
        ms = MeasurementSet()
        ms.add(Measurement("fw_pilha_uso", pct, "%", limit_max=p.limite_pct,
                           description=(f"{usado} de {region.size} bytes após "
                                        f"{p.tempo_s:g} s de execução"),
                           limit_source="parâmetro do bloco"))
        msg = f"pilha: {usado} de {region.size} bytes ({pct:.1f}%)"
        if usado >= region.size:
            return self._fail(msg + " — padrão todo sobrescrito: estouro de pilha, ou o código "
                              "de inicialização apaga a RAM", measurements=ms)
        if usado == 0:
            return self._fail(msg + " — padrão intacto: o firmware não rodou?", measurements=ms)
        if not ms.all_within_limits():
            return self._fail(msg, measurements=ms)
        return self._pass(msg, measurements=ms)
