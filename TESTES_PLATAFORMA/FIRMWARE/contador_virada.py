"""Bloco — virada de contador (o "bug dos 49 dias") por injeção pela sonda.

Um contador de ms de 32 bits (uwTick da HAL, xTickCount do FreeRTOS…) vira de
0xFFFFFFFF para 0 depois de 49,7 dias. Comparações do tipo
``if (agora > prazo)`` ou ``if (agora > inicio + espera)`` falham na virada: o
evento dispara sem parar, ou nunca mais. A forma certa é a subtração
``(agora - inicio) >= espera``.

O bloco mede a taxa do contador, escreve nele um valor pouco antes da virada
(sem parar o firmware) e acompanha variáveis observadas (contadores de eventos,
estados) antes e através da virada, em janelas curtas. Aponta rajada (muito
mais eventos do que o normal numa janela) e parada (eventos somem depois da
virada). Ainda não validado em bancada.
"""

import math
import time
from itertools import pairwise

from core.analysis.evidence import csv_text, save_evidence
from core.analysis.metrics import Measurement, MeasurementSet
from core.firmware.blockkit import ELF_HELP, firmware_audit, load_firmware, table
from core.firmware.elf import ElfError
from core.firmware.expr import locate, read_scalar, write_scalar
from tests_builtin.base import BuiltinTest, TestResult
from tests_builtin.params import Float, Text


def _read_all(mem, locs) -> list[int]:
    return [int(read_scalar(mem, loc)) for loc in locs]


class FirmwareContadorVirada(BuiltinTest):
    """Leva um contador do firmware até a virada e vê se a lógica de tempo aguenta."""

    name        = "Firmware — Virada de contador (49 dias) por injeção"
    category    = "Firmware"
    description = ("Escreve no contador de tempo do firmware um valor perto da virada de 32 "
                   "bits e confere se os eventos que dependem dele continuam no ritmo normal "
                   "(sem rajada nem parada).")
    params = {
        "elf":       Text(".elf (opcional)", "", "vazio = .elf do projeto", help=ELF_HELP),
        "contador":  Text("Contador de tempo", "uwTick", "ex.: uwTick, xTickCount, g_ms"),
        "observar":  Text("Variáveis observadas", "",
                          "contadores de eventos separados por ';' (ex.: g_envios; g_timeouts)"),
        "antes_s":   Float("Tempo até a virada", 1.0, minimum=0.05, maximum=3600.0, unit="s"),
        "base_s":    Float("Observação antes da injeção", 2.0, minimum=0.1, maximum=3600.0,
                           unit="s"),
        "depois_s":  Float("Observação depois da virada", 2.0, minimum=0.1, maximum=3600.0,
                           unit="s"),
        "janela_s":  Float("Janela de comparação", 0.05, minimum=0.005, maximum=60.0, unit="s"),
        "tolerancia": Float("Tolerância de ritmo", 50.0, minimum=1.0, maximum=1000.0, unit="%",
                            help="Ritmo depois da virada fora de ±tolerância do normal = falha"),
    }

    def _sample(self, mem, locs, seconds: float, step: float) -> list[tuple[float, list[int]]]:
        out = []
        t0 = time.monotonic()
        while True:
            t = time.monotonic() - t0
            out.append((t, _read_all(mem, locs)))
            if t >= seconds:
                return out
            time.sleep(min(step, max(seconds - t, 0.0)))

    def _run(self, pal) -> TestResult:
        p = self.p
        mem = pal.mem
        try:
            image = load_firmware(p.elf)
            cnt = locate(image, p.contador.strip(), mem)
            nomes = [s.strip() for s in p.observar.split(";") if s.strip()]
            obs = [locate(image, n, mem) for n in nomes]
        except (ValueError, KeyError, ElfError) as exc:
            return self._fail(str(exc))
        self.audit["firmware"] = firmware_audit(image, mem)
        if not obs:
            return self._fail("informe as variáveis observadas (contadores de eventos)")
        bits = 8 * cnt.ctype.size
        if cnt.ctype.encoding == "float" or bits not in (16, 32, 64):
            return self._fail(f"{p.contador}: {cnt.type_name} não é contador inteiro")
        modulo = 1 << bits

        a = int(read_scalar(mem, cnt))
        base = self._sample(mem, obs, p.base_s, p.janela_s)
        b = int(read_scalar(mem, cnt))
        taxa = ((b - a) % modulo) / max(base[-1][0], 1e-9)
        if taxa <= 0:
            return self._fail(f"{p.contador} não andou em {base[-1][0]:.1f} s (firmware parado?)")
        alvo = (modulo - int(taxa * p.antes_s)) % modulo
        for _ in range(3):                         # a interrupção pode sobrescrever a escrita
            write_scalar(mem, cnt, alvo)
            lido = int(read_scalar(mem, cnt))
            if 0 <= (lido - alvo) % modulo < taxa * 0.2 + 2:
                break
        else:
            return self._fail(f"não consegui escrever {p.contador} (lido {lido:#x})")
        depois = self._sample(mem, obs, p.antes_s + p.depois_s, p.janela_s)
        fim = int(read_scalar(mem, cnt))
        virou = fim < alvo

        rows, achados, ms = [], [], MeasurementSet()
        tol = p.tolerancia / 100
        for i, n in enumerate(nomes):
            r0 = ((base[-1][1][i] - base[0][1][i]) % modulo) / max(base[-1][0], 1e-9)
            r1 = ((depois[-1][1][i] - depois[0][1][i]) % modulo) / max(depois[-1][0], 1e-9)
            pico, quando = 0.0, 0.0
            for (ta, va), (tb, vb) in pairwise(depois):
                dt = max(tb - ta, 1e-9)
                esperado = r0 * dt
                excesso = ((vb[i] - va[i]) % modulo) - esperado
                limite = 3 + 3 * math.sqrt(max(esperado, 1.0))
                if excesso > limite and excesso / dt > pico:
                    pico, quando = excesso / dt, ta
            ritmo = r1 / r0 if r0 else (math.inf if r1 else 1.0)
            ok = (1 - tol) <= ritmo <= (1 + tol) and not pico
            if pico:
                achados.append(f"{n}: rajada em {quando:.2f} s ({pico:.0f}/s contra {r0:.1f}/s)")
            elif not ok:
                achados.append(f"{n}: ritmo {ritmo:.2f}x o normal depois da virada")
            rows.append([n, f"{r0:.2f}", f"{r1:.2f}", f"{ritmo:.2f}",
                         f"{pico:.0f} em {quando:.2f} s" if pico else "—",
                         "ok" if ok else "FALHA"])
            ms.add(Measurement(f"fw_virada_{''.join(c if c.isalnum() else '_' for c in n)}",
                               ritmo, "x", limit_min=1 - tol, limit_max=1 + tol,
                               description=f"{n}: ritmo depois da virada / ritmo normal",
                               limit_source="parâmetro do bloco"))
            if pico:
                safe = "".join(c if c.isalnum() else "_" for c in n)
                ms.add(Measurement(f"fw_virada_rajada_{safe}", pico, "/s", limit_max=0,
                                   description=f"{n}: rajada",
                                   limit_source="parâmetro do bloco"))
        self.audit["passos"] = [
            ["1", "Taxa do contador", f"{base[-1][0]:.2f} s", f"{p.contador}: {taxa:.1f}/s", ""],
            ["2", "Injeção", "", f"{p.contador} = {alvo:#x} (vira em ~{p.antes_s:g} s)", ""],
            ["3", "Virada", f"{depois[-1][0]:.2f} s",
             f"{p.contador} terminou em {fim:#x}" + ("" if virou else " — NÃO virou"),
             "" if virou else "aumente a observação"],
        ]
        self.audit["tabelas"] = [table("Ritmo das variáveis observadas (por segundo)",
                                       ["Variável", "Normal", "Através da virada", "Razão",
                                        "Rajada", "Resultado"], rows,
                                       [22, 13, 17, 10, 22, 16])]
        t_vira = p.antes_s
        self.audit["graficos"] = [{
            "tipo": "linha",
            "titulo": f"Variáveis observadas através da virada (vira em ~{t_vira:g} s)",
            "unidade": "contagem", "x_rotulo": "t desde a injeção (s)",
            "x": [t for t, _ in depois],
            "series": {n: [float((v[i] - depois[0][1][i]) % modulo) for _, v in depois]
                       for i, n in enumerate(nomes)}}]
        self.audit["evidencias"] = [save_evidence(
            self.name, "virada.csv",
            csv_text(["fase", "t_s", *nomes],
                     [["antes", f"{t:.3f}", *map(str, v)] for t, v in base]
                     + [["depois", f"{t:.3f}", *map(str, v)] for t, v in depois]),
            f"{len(base) + len(depois)} leituras").row()]
        if not virou:
            return self._fail(f"{p.contador} não virou durante a observação", measurements=ms)
        msg = "; ".join(achados) if achados else f"{len(nomes)} variável(is) no ritmo normal"
        if not ms.all_within_limits():
            return self._fail(msg, measurements=ms)
        return self._pass(msg, measurements=ms)
