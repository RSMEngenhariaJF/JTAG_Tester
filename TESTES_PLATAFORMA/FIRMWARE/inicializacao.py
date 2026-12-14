"""Bloco — tempo de inicialização: do reset até o firmware sinalizar "pronto".

Reseta o microcontrolador sem parar o núcleo (SYSRESETREQ no AIRCR) e lê a
condição o mais rápido que a sonda permite até ela ficar verdadeira. A
resolução é a do intervalo entre leituras (registrado no relatório), da ordem
de milissegundos — adequado para boot de dezenas a milhares de ms.
"""

import time
from contextlib import suppress

from core.analysis.metrics import Measurement, MeasurementSet
from core.firmware.blockkit import (
    ELF_HELP,
    check,
    firmware_audit,
    load_firmware,
    parse_condition,
    target_skip,
)
from core.firmware.expr import locate, read_scalar
from tests_builtin.base import BuiltinTest, TestResult
from tests_builtin.params import Float, Text

AIRCR = 0xE000ED0C
_SYSRESETREQ = 0x05FA0004


class FirmwareTempoInicializacao(BuiltinTest):
    """Mede o tempo do reset até uma variável do firmware indicar 'pronto'."""

    name        = "Firmware — Tempo de inicialização"
    category    = "Firmware"
    description = ("Reseta o microcontrolador e mede quanto tempo o firmware leva até uma "
                   "condição ficar verdadeira (ex.: g_ready == 1). Aprova pelo limite.")
    params = {
        "elf":        Text(".elf (opcional)", "", "vazio = .elf do projeto", help=ELF_HELP),
        "condicao":   Text("Condição de pronto", "g_ready == 1", "expressão op valor",
                           help="Operadores: == != >= <= > <"),
        "limite_ms":  Float("Tempo máximo aceito (0 = sem limite)", 0.0, maximum=600_000.0,
                            unit="ms"),
        "espera_s":   Float("Desistir depois de", 10.0, minimum=0.1, maximum=600.0, unit="s"),
    }

    def _run(self, pal) -> TestResult:
        p = self.p
        mem = pal.mem
        try:
            image = load_firmware(p.elf)
            expr, op, alvo = parse_condition(p.condicao)
        except ValueError as exc:
            return self._fail(str(exc))
        self.audit["firmware"] = firmware_audit(image, mem)
        if motivo := target_skip(mem, "cortexm-scb"):
            return self._skip(motivo)
        loc = locate(image, expr, mem)

        with suppress(Exception):                   # a sonda pode perder a resposta do reset
            mem.write_mem32(AIRCR, _SYSRESETREQ)
        t0 = time.perf_counter()
        leituras, erros, ultimo = 0, 0, None
        pronto_em = None
        anterior = t0
        maior_intervalo = 0.0
        while time.perf_counter() - t0 < p.espera_s:
            try:
                v = float(read_scalar(mem, loc))
            except Exception:
                erros += 1                          # alvo ainda reiniciando
                time.sleep(0.001)
                continue
            agora = time.perf_counter()
            maior_intervalo = max(maior_intervalo, agora - anterior)
            anterior = agora
            leituras += 1
            ultimo = v
            if check(op, v, alvo):
                pronto_em = agora - t0
                break
        intervalo_ms = 1000 * (anterior - t0) / max(leituras, 1)
        self.audit["passos"] = [
            ["1", "reset (SYSRESETREQ)", "0", "AIRCR = 0x05FA0004", ""],
            ["2", "leitura da condição", f"{(pronto_em or p.espera_s) * 1000:.1f}",
             p.condicao, f"{leituras} leituras, {erros} falhas de leitura, último valor "
                         f"{ultimo}; intervalo médio {intervalo_ms:.2f} ms, maior "
                         f"{maior_intervalo * 1000:.2f} ms"]]
        if pronto_em is None:
            return self._fail(f"'{p.condicao}' não ficou verdadeira em {p.espera_s:g} s "
                              f"(último valor {ultimo})")
        ms = MeasurementSet()
        ms.add(Measurement("fw_tempo_inicializacao", pronto_em * 1000, "ms",
                           limit_max=p.limite_ms or None,
                           description=(f"do reset até {p.condicao}; resolução ≈ "
                                        f"{intervalo_ms:.2f} ms (intervalo entre leituras)"),
                           limit_source="parâmetro do bloco" if p.limite_ms else ""))
        msg = f"pronto em {pronto_em * 1000:.1f} ms (resolução ≈ {intervalo_ms:.1f} ms)"
        if not ms.all_within_limits():
            return self._fail(msg, measurements=ms)
        return self._pass(msg, measurements=ms)
