"""Bloco — varredura de brown-out com fonte programável.

A fonte cadastrada (aba Instrumentos, função "fonte") alimenta a placa. A
tensão desce de ``v_nominal`` até ``v_min`` em passos de ``passo_v``; em cada
passo o bloco lê duas vezes um contador do firmware (ex.: ``g_ticks``) pela
sonda de debug, separadas por ``tempo_passo_s``:

* contador avançou  → firmware vivo;
* contador parado   → firmware travado/em reset;
* leitura falhou    → "link perdido" (a própria sonda deixa de responder com a
  tensão baixa — esperado abaixo da tensão mínima do MCU);
* contador voltou   → houve reset no passo.

Com o SVD do dispositivo, lê também as flags de causa do reset (RCC_CSR no F4,
RCC_RSR no H7 — mesma leitura do bloco FIRMWARE/estado.py) em cada passo com
link e, de novo, depois de voltar à tensão nominal; as flags são zeradas
(RMVF) antes da descida, se pedido.

Segurança: recusa rodar se ``v_nominal`` > ``v_max_seguro``; a fonte recebe
trava de software (nenhum ajuste acima de ``v_max_seguro``) e limite de
corrente; a tensão nominal é SEMPRE restaurada no fim (try/finally), mesmo com
erro ou interrupção.

Ainda não validado em bancada: lógica conferida só com fonte e alvo simulados
(tests/unit/test_robustez_instrumentos.py). A sonda de debug também é
alimentada pela placa em alguns kits (ST-Link on-board): nesse caso o link cai
junto com a placa e a reconexão depende do adaptador.
"""

import math
import time
from collections.abc import Callable
from typing import Any

from core.analysis.evidence import csv_text, save_evidence
from core.analysis.metrics import Measurement, MeasurementSet
from core.firmware.blockkit import ELF_HELP, firmware_audit, load_firmware, table
from core.firmware.elf import ElfError
from core.firmware.expr import read_scalar
from core.firmware.fault import reset_causes
from core.instruments.power_supply import UnsafeSettingError
from core.instruments.robustez import (
    clear_reset_flags,
    counter_bits,
    instruments_table,
    integer_counter,
    poll,
    restore_supply,
    short_flags,
)
from core.instruments.roles import UnsupportedModelError, get_power_supply, usage_record
from tests_builtin.base import BuiltinTest, TestResult
from tests_builtin.params import Bool, Float, Int, Text

_MAX_PASSOS = 1000


def _tensoes(v_nom: float, v_min: float, passo: float) -> list[float]:
    """v_nom, v_nom - passo, ..., até v_min (incluído)."""
    out, k = [], 0
    while True:
        v = round(v_nom - k * passo, 4)
        if v < v_min - 1e-9:
            break
        out.append(v)
        k += 1
    if out[-1] > v_min + 1e-9:
        out.append(round(v_min, 4))
    return out


def _try(fn: Callable[..., float], *args: object) -> float:
    try:
        return fn(*args)
    except Exception:
        return math.nan


class RobustezBrownout(BuiltinTest):
    """Desce a alimentação em passos e registra até onde o firmware opera."""

    name        = "Robustez — Varredura de brown-out"
    category    = "Robustez"
    description = ("Com a fonte programável alimentando a placa, desce a tensão em passos e "
                   "verifica em cada um se o firmware segue vivo (contador avançando pela "
                   "sonda), se o link de debug caiu e quais flags de reset o RCC registrou. "
                   "Informa a menor tensão com operação correta e onde houve reset. Restaura "
                   "sempre a tensão nominal.")
    params = {
        "elf":       Text(".elf (opcional)", "", "vazio = .elf do projeto", help=ELF_HELP),
        "fonte":     Text("Fonte (nome na aba Instrumentos)", "fonte"),
        "canal":     Int("Canal da fonte (0 = fonte de um canal, não seleciona)", 1,
                         minimum=0, maximum=4),
        "contador":  Text("Contador do firmware", "g_ticks", "ex.: g_ticks",
                          help="Variável inteira que o firmware incrementa sempre (SysTick, "
                               "laço principal). Parada = firmware não está operando."),
        "v_nominal": Float("Tensão nominal", 3.3, minimum=0.5, maximum=60.0, unit="V"),
        "v_min":     Float("Tensão mínima da varredura", 1.7, minimum=0.0, maximum=60.0,
                           unit="V"),
        "passo_v":   Float("Passo", 0.1, minimum=0.005, maximum=10.0, unit="V"),
        "tempo_passo_s": Float("Tempo em cada passo", 0.5, minimum=0.01, maximum=600.0,
                               unit="s"),
        "limite_corrente_a": Float("Limite de corrente da fonte", 0.3, minimum=0.001,
                                   maximum=20.0, unit="A"),
        "v_max_seguro": Float("Tensão máxima segura da placa", 3.6, minimum=0.5, maximum=60.0,
                              unit="V", help="Trava: o bloco recusa rodar com nominal acima "
                                             "deste valor e a fonte nunca é ajustada acima."),
        "v_min_exigido": Float("Operar corretamente até (0 = só registrar)", 0.0, minimum=0.0,
                               maximum=60.0, unit="V",
                               help="Reprova se o firmware falhar em alguma tensão igual ou "
                                    "acima deste valor (ela entra na varredura)."),
        "parar_na_falha": Bool("Parar a descida no primeiro passo sem operação", True),
        "limpar_flags": Bool("Zerar as flags de reset do RCC antes (RMVF)", True),
        "tempo_retorno_s": Float("Espera após voltar ao nominal", 1.0, minimum=0.0,
                                 maximum=60.0, unit="s"),
        "reconectar": Bool("Reconectar a sonda se o link não voltar", True,
                           help="No ST-Link em modo under-reset a reconexão reseta o alvo."),
    }

    def _run(self, pal: Any) -> TestResult:
        p = self.p
        mem = pal.mem
        if p.v_nominal > p.v_max_seguro:
            return self._fail(f"recusado: tensão nominal {p.v_nominal:g} V acima da máxima "
                              f"segura {p.v_max_seguro:g} V")
        if p.v_min >= p.v_nominal:
            return self._fail("a tensão mínima precisa ser menor que a nominal")
        if p.v_min_exigido > 0 and p.v_min > p.v_min_exigido:
            return self._fail(f"a varredura precisa descer até a tensão exigida "
                              f"({p.v_min_exigido:g} V): ajuste a tensão mínima")
        tensoes = _tensoes(p.v_nominal, p.v_min, p.passo_v)
        if p.v_min_exigido > 0 and not any(abs(v - p.v_min_exigido) < 1e-6 for v in tensoes):
            tensoes = sorted({*tensoes, round(p.v_min_exigido, 4)}, reverse=True)
        if len(tensoes) > _MAX_PASSOS:
            return self._fail(f"{len(tensoes)} passos: aumente o passo (máx. {_MAX_PASSOS})")
        try:
            fonte = get_power_supply(p.fonte)
        except UnsupportedModelError as exc:
            return self._fail(str(exc))
        if fonte is None:
            return self._skip(f"Fonte programável '{p.fonte}' não conectada (aba Instrumentos): "
                              "a varredura de brown-out precisa da fonte alimentando a placa")
        try:
            image = load_firmware(p.elf)
            loc = integer_counter(image, p.contador, mem)
        except (ValueError, KeyError, ElfError) as exc:
            return self._fail(str(exc))
        self.audit["firmware"] = firmware_audit(image, mem)
        trace = [usage_record(p.fonte, fonte, "fonte")]
        self.audit["instrumentos"] = trace
        ch = p.canal or None
        bits = counter_bits(loc)
        fonte.v_limit = p.v_max_seguro

        def ler() -> int:
            return int(read_scalar(mem, loc))

        def flags() -> list[str] | None:
            try:
                return reset_causes(pal)
            except Exception:
                return None

        passos: list[list[str]] = []
        linhas: list[list[str]] = []
        csv_rows: list[list[object]] = []
        resultados: list[tuple[float, bool, str]] = []     # (tensão, ok, situação)
        x_v, taxa, corrente = [], [], []
        vistas: set[str] = set()
        rmvf = ""
        restaurado, erro_restauro = False, ""
        t_inicio = time.perf_counter()
        try:
            fonte.set_current_limit(p.limite_corrente_a, ch)
            fonte.set_voltage(p.v_nominal, ch)
            fonte.output(True, ch)
            time.sleep(p.tempo_retorno_s)            # placa estabiliza (se estava desligada)
            if p.limpar_flags:
                try:
                    rmvf = clear_reset_flags(pal)
                except Exception as exc:
                    rmvf = f"falhou ({exc})"
            # flags que já estavam ligadas (antes da descida) não contam como reset no passo
            base = flags()
            vistas.update(c.split(" ")[0] for c in base or [])
            for v in tensoes:
                fonte.set_voltage(v, ch)
                t_ms = (time.perf_counter() - t_inicio) * 1000
                c0: int | None = None
                c1: int | None = None
                erro = ""
                t0 = time.perf_counter()
                try:
                    c0 = ler()
                except Exception as exc:
                    erro = str(exc) or type(exc).__name__
                time.sleep(p.tempo_passo_s)
                try:
                    c1 = ler()
                except Exception as exc:
                    erro = erro or str(exc) or type(exc).__name__
                dt = time.perf_counter() - t0
                v_med = _try(fonte.measure_voltage, ch)
                i_med = _try(fonte.measure_current, ch)
                link = c0 is not None and c1 is not None
                novas: list[str] = []
                if link:
                    atuais = flags()
                    if atuais is not None:
                        nomes = [c.split(" ")[0] for c in atuais]
                        novas = [n for n in nomes if n not in vistas]
                        vistas.update(nomes)
                if c0 is None or c1 is None:
                    situacao, rate = "link perdido", 0.0
                elif c1 < c0 and bits >= 32:
                    situacao, rate = "reiniciou (contador voltou)", 0.0
                elif c1 == c0:
                    situacao, rate = "parado", 0.0
                else:
                    situacao = "operando"
                    rate = ((c1 - c0) % (1 << bits)) / dt if dt > 0 else 0.0
                ok = situacao == "operando" and not novas
                if situacao == "operando" and novas:
                    situacao = "operando após reset"
                resultados.append((v, ok, situacao))
                x_v.append(v)
                taxa.append(round(rate, 3))
                corrente.append(i_med * 1000 if math.isfinite(i_med) else math.nan)
                cont = (f"{c0 if c0 is not None else '—'} → {c1 if c1 is not None else '—'}")
                obs = ", ".join(novas) if novas else ""
                if erro and not link:
                    obs = (obs + "; " if obs else "") + erro[:60]
                linhas.append([f"{v:.3f}", f"{v_med:.3f}" if math.isfinite(v_med) else "—",
                               f"{i_med * 1000:.1f}" if math.isfinite(i_med) else "—", cont,
                               "sim" if link and c1 != c0 else "não",
                               "sim" if link else "não", "sim" if ok else "não", situacao, obs])
                csv_rows.append([f"{v:.4f}", "" if not math.isfinite(v_med) else f"{v_med:.4f}",
                                 "" if not math.isfinite(i_med) else f"{i_med:.6f}",
                                 "" if c0 is None else c0, "" if c1 is None else c1,
                                 int(link), int(ok), situacao, obs])
                passos.append([str(len(passos) + 1), f"Fonte em {v:.3f} V", f"{t_ms:.0f}",
                               f"VOLT {v:.3f} V; espera {p.tempo_passo_s:g} s",
                               f"contador {cont}: {situacao}" + (f" ({obs})" if obs else "")])
                if not ok and p.parar_na_falha:
                    break
        except UnsafeSettingError as exc:
            erro_restauro = f"ajuste recusado pela trava: {exc}"
        finally:
            falhas = restore_supply(fonte, p.v_nominal, ch)
            restaurado = not falhas
            if falhas:
                erro_restauro = (erro_restauro + "; " if erro_restauro else "") + \
                    "falha ao restaurar a tensão nominal: " + "; ".join(falhas)

        # ── Volta ao nominal: firmware recuperou? causa do reset ──────────
        time.sleep(p.tempo_retorno_s)
        rec: dict[str, int] = {}

        def avancou(_v: int) -> bool:
            if "c" not in rec:
                rec["c"] = _v
                return False
            return _v != rec["c"]

        ok_volta, _, _, notas = poll(ler, avancou, max(2.0, 4 * p.tempo_passo_s),
                                           mem=mem, reconnect=p.reconectar)
        causas = flags()
        passos.append([str(len(passos) + 1), f"Volta a {p.v_nominal:.3f} V",
                       f"{(time.perf_counter() - t_inicio) * 1000:.0f}",
                       "VOLT nominal + OUTP ON" + ("" if restaurado else " (FALHOU)"),
                       ("firmware operando" if ok_volta else "firmware NÃO voltou a operar")
                       + f"; flags de reset: {short_flags(causas)}"
                       + (f"; {', '.join(notas)}" if notas else "")])

        # ── Resultado ────────────────────────────────────────────────────
        v_ok = None
        primeira_falha = None
        for v, ok, situacao in resultados:
            if ok and primeira_falha is None:
                v_ok = v
            elif not ok and primeira_falha is None:
                primeira_falha = (v, situacao)
        tabelas = [
            table("Varredura de tensão",
                  ["V ajustada", "V medida", "I (mA)", "Contador", "Avançou?", "Link ok?",
                   "Vivo?", "Situação", "Flags de reset novas / erro"],
                  linhas, [9, 9, 8, 17, 8, 7, 6, 14, 22]),
            table("Causa do reset (RCC) após voltar ao nominal", ["Flag"],
                  [[c] for c in causas] if causas else
                  [["nenhuma flag ligada" if causas is not None else
                    "sem SVD do dispositivo: flags não lidas"]]),
            instruments_table(trace),
        ]
        self.audit["tabelas"] = tabelas
        self.audit["passos"] = passos
        graficos = [{"tipo": "linha", "titulo": "Taxa do contador por tensão",
                     "unidade": "contagens/s", "x_rotulo": "tensão ajustada (V)", "x": x_v,
                     "series": {f"{p.contador} (0 = parado ou sem link)": taxa}}]
        if corrente and all(math.isfinite(i) for i in corrente):
            graficos.append({"tipo": "linha", "titulo": "Corrente por tensão", "unidade": "mA",
                             "x_rotulo": "tensão ajustada (V)", "x": x_v,
                             "series": {"corrente da fonte": corrente}})
        self.audit["graficos"] = graficos
        self.audit["evidencias"] = [save_evidence(
            self.name, "brownout.csv",
            csv_text(["v_ajustada", "v_medida", "i_a", "contador_ini", "contador_fim",
                      "link_ok", "vivo", "situacao", "obs"], csv_rows),
            f"{len(csv_rows)} passos de tensão").row()]
        if rmvf:
            self.audit["passos"].insert(0, ["0", "Zera flags de reset", "0",
                                            f"RMVF em {rmvf}", ""])

        ms = MeasurementSet()
        if v_ok is not None:
            ms.add(Measurement(
                "brownout_v_min_operacao", v_ok, "V",
                limit_max=p.v_min_exigido if p.v_min_exigido > 0 else None,
                description=(f"menor tensão com {p.contador} avançando e sem reset, descendo de "
                             f"{p.v_nominal:g} V em passos de {p.passo_v:g} V"),
                limit_source="parâmetro do bloco" if p.v_min_exigido > 0 else ""))

        partes = []
        if v_ok is not None:
            partes.append(f"operou até {v_ok:.3f} V")
        if primeira_falha:
            partes.append(f"em {primeira_falha[0]:.3f} V: {primeira_falha[1]}")
        else:
            partes.append(f"sem falha até {tensoes[-1]:.3f} V")
        partes.append(f"reset: {short_flags(causas)}")
        partes.append("recuperou no nominal" if ok_volta else "NÃO recuperou no nominal")
        msg = "; ".join(partes)

        if erro_restauro:
            return self._fail(f"{erro_restauro} | {msg}", measurements=ms or None)
        if v_ok is None:
            return self._fail(f"firmware não operava na tensão nominal | {msg}",
                              measurements=ms or None)
        if not ok_volta:
            return self._fail(msg, measurements=ms)
        if p.v_min_exigido > 0 and v_ok > p.v_min_exigido + 1e-9:
            return self._fail(f"não operou corretamente até {p.v_min_exigido:g} V | {msg}",
                              measurements=ms)
        return self._pass(msg, measurements=ms)
