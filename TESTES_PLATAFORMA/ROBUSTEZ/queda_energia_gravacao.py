"""Bloco — queda de energia durante gravação de flash / atualização (OTA).

Precisa da cooperação do firmware:

1. **Disparo**: uma variável que o depurador escreve para o firmware iniciar a
   rotina de gravação (ex.: ``g_ota_start = 1``).
2. **Boot ok** (opcional): condição que fica verdadeira quando o firmware
   terminou de iniciar (ex.: ``g_ready == 1``).
3. **Integridade** (opcional): regra avaliada depois da volta da energia
   (ex.: ``g_cfg_crc_ok == 1``; mesma sintaxe dos invariantes do firmware).

Pelo menos uma de (2) e (3) é obrigatória. Para cada atraso da lista, o bloco
escreve o disparo, espera o atraso, desliga a saída da fonte por ``t_off_ms``,
religa, espera o boot (reconectando a sonda se o link não voltar e o adaptador
permitir) e avalia a regra. Reprova se alguma tentativa deixar o dispositivo
sem boot ("brick") ou com a regra falsa.

O atraso real (disparo → comando de corte) inclui a latência da sonda e do
SCPI e fica registrado por tentativa. Uma variável de progresso opcional é lida
logo antes do corte para mostrar em que fase da gravação a energia caiu.

Segurança: recusa rodar se ``v_nominal`` > ``v_max_seguro``; trava de software
na fonte e limite de corrente; a saída é SEMPRE religada na tensão nominal no
fim (try/finally). Se o dispositivo ficar sem boot, as tentativas param (pode
ser preciso regravar o firmware).

Ainda não validado em bancada: lógica conferida só com fonte e alvo simulados
(tests/unit/test_robustez_instrumentos.py).
"""

import time
from typing import Any

from core.analysis.evidence import csv_text, save_evidence
from core.analysis.metrics import Measurement, MeasurementSet
from core.firmware.blockkit import ELF_HELP, firmware_audit, load_firmware, table
from core.firmware.elf import ElfError
from core.firmware.expr import locate, read_scalar
from core.firmware.rules import Rule, RuleError, parse_rules
from core.instruments.power_supply import UnsafeSettingError
from core.instruments.robustez import (
    encode_value,
    instruments_table,
    parse_assignment,
    poll,
    read_rule_values,
    restore_supply,
    write_value,
)
from core.instruments.roles import UnsupportedModelError, get_power_supply, usage_record
from tests_builtin.base import BuiltinTest, TestResult
from tests_builtin.params import Bool, Float, Int, Text


def _atrasos(texto: str) -> list[float]:
    out = []
    for parte in texto.replace(";", ",").split(","):
        if parte.strip():
            v = float(parte)
            if v < 0:
                raise ValueError("atrasos não podem ser negativos")
            out.append(v)
    if not out:
        raise ValueError("informe ao menos um atraso (ms)")
    return out


def _uma_regra(texto: str, nome: str) -> Rule | None:
    regras = parse_rules(texto) if texto.strip() else []
    if len(regras) > 1:
        raise RuleError(f"{nome}: informe uma regra só (use 'and' para combinar)")
    return regras[0] if regras else None


def _valores(vals: Any) -> str:
    return ", ".join(f"{k} = {v}" for k, v in vals.items()) if isinstance(vals, dict) else ""


class RobustezQuedaGravacao(BuiltinTest):
    """Corta a energia durante a gravação de flash/OTA e verifica boot e integridade."""

    name        = "Robustez — Queda de energia durante gravação (flash/OTA)"
    category    = "Robustez"
    description = ("Dispara a rotina de gravação do firmware pela sonda, corta a alimentação "
                   "da fonte programável após cada atraso da lista, religa e verifica se o "
                   "dispositivo volta (boot ok) com os dados íntegros (regra). Reprova se "
                   "alguma tentativa deixar o dispositivo sem boot ou com a regra falsa.")
    params = {
        "elf":       Text(".elf (opcional)", "", "vazio = .elf do projeto", help=ELF_HELP),
        "fonte":     Text("Fonte (nome na aba Instrumentos)", "fonte"),
        "canal":     Int("Canal da fonte (0 = fonte de um canal, não seleciona)", 1,
                         minimum=0, maximum=4),
        "v_nominal": Float("Tensão nominal", 3.3, minimum=0.5, maximum=60.0, unit="V"),
        "limite_corrente_a": Float("Limite de corrente da fonte", 0.3, minimum=0.001,
                                   maximum=20.0, unit="A"),
        "v_max_seguro": Float("Tensão máxima segura da placa", 3.6, minimum=0.5, maximum=60.0,
                              unit="V"),
        "gatilho":   Text("Disparo da gravação (variável = valor)", "g_ota_start = 1",
                          "ex.: g_cmd = 1",
                          help="Escrito pelo depurador para o firmware iniciar a gravação."),
        "atrasos_ms": Text("Atrasos do corte após o disparo (ms)", "0, 5, 10, 20, 50, 100",
                           "ex.: 0, 5, 10, 20"),
        "t_off_ms":  Int("Tempo sem energia", 300, minimum=1, maximum=60_000, unit="ms",
                         help="Longo o bastante para os capacitores da placa descarregarem."),
        "repeticoes": Int("Tentativas por atraso", 1, minimum=1, maximum=100),
        "boot_ok":   Text("Condição de boot ok (opcional)", "g_ready == 1",
                          "ex.: g_ready == 1"),
        "regra":     Text("Regra de integridade após a volta (opcional)", "",
                          "ex.: g_cfg_crc_ok == 1",
                          help="Contas e comparações entre variáveis do firmware; sem boot "
                               "ok, é repetida até ficar verdadeira ou o tempo acabar."),
        "progresso": Text("Variável de progresso lida antes do corte (opcional)", "",
                          "ex.: g_ota_bytes"),
        "tempo_boot_s": Float("Tempo máximo para o boot", 5.0, minimum=0.1, maximum=600.0,
                              unit="s"),
        "reconectar": Bool("Reconectar a sonda se o link não voltar", True,
                           help="No ST-Link em modo under-reset a reconexão reseta o alvo."),
    }

    def _run(self, pal: Any) -> TestResult:
        p = self.p
        mem = pal.mem
        if p.v_nominal > p.v_max_seguro:
            return self._fail(f"recusado: tensão nominal {p.v_nominal:g} V acima da máxima "
                              f"segura {p.v_max_seguro:g} V")
        try:
            atrasos = _atrasos(p.atrasos_ms)
            var_gatilho, valor_gatilho = parse_assignment(p.gatilho)
            boot = _uma_regra(p.boot_ok, "boot ok")
            regra = _uma_regra(p.regra, "integridade")
        except (ValueError, RuleError) as exc:
            return self._fail(str(exc))
        if boot is None and regra is None:
            return self._fail("informe a condição de boot ok e/ou a regra de integridade")
        try:
            fonte = get_power_supply(p.fonte)
        except UnsupportedModelError as exc:
            return self._fail(str(exc))
        if fonte is None:
            return self._skip(f"Fonte programável '{p.fonte}' não conectada (aba Instrumentos): "
                              "o corte de energia precisa da fonte alimentando a placa")
        try:
            image = load_firmware(p.elf)
            loc_gatilho = locate(image, var_gatilho, mem)
            encode_value(loc_gatilho, valor_gatilho)            # valida tipo e faixa
            loc_prog = locate(image, p.progresso, mem) if p.progresso.strip() else None
        except (ValueError, KeyError, ElfError) as exc:
            return self._fail(str(exc))
        self.audit["firmware"] = firmware_audit(image, mem)
        trace = [usage_record(p.fonte, fonte, "fonte")]
        self.audit["instrumentos"] = trace
        ch = p.canal or None
        fonte.v_limit = p.v_max_seguro
        espera = boot or regra
        assert espera is not None

        def esperar_boot() -> tuple[bool, Any, float, list[str]]:
            return poll(lambda: read_rule_values(image, mem, espera), espera.evaluate,
                        p.tempo_boot_s, mem=mem, reconnect=p.reconectar)

        passos: list[list[str]] = []
        linhas: list[list[object]] = []
        csv_rows: list[list[object]] = []
        falhas = 0
        interrompido = ""
        erro_restauro = ""
        t_ini = time.perf_counter()
        try:
            fonte.set_current_limit(p.limite_corrente_a, ch)
            fonte.set_voltage(p.v_nominal, ch)
            fonte.output(True, ch)
            ok0, ult0, _, _ = esperar_boot()
            passos.append(["1", "Pré-condição", "0", f"fonte em {p.v_nominal:g} V, saída ligada",
                           f"{espera.text}: " + ("verdadeira" if ok0 else
                                                 f"NÃO ficou verdadeira ({ult0})")])
            if not ok0:
                interrompido = (f"pré-condição: '{espera.text}' não ficou verdadeira antes do "
                                "primeiro corte")
            tentativas = [(a, r) for a in atrasos for r in range(1, p.repeticoes + 1)]
            for atraso, rep in tentativas if not interrompido else []:
                t_ms = (time.perf_counter() - t_ini) * 1000
                try:
                    write_value(mem, loc_gatilho, valor_gatilho)
                except Exception as exc:
                    falhas += 1
                    resultado = f"disparo falhou: {exc}"
                    linhas.append([f"{atraso:g}", "—", rep, "—", "—", "FAIL", resultado, ""])
                    csv_rows.append([atraso, "", rep, "", "", "FAIL", resultado, ""])
                    passos.append([str(len(passos) + 1), f"Atraso {atraso:g} ms #{rep}",
                                   f"{t_ms:.0f}", f"{p.gatilho}", resultado])
                    continue
                t0 = time.perf_counter()
                resto = atraso / 1000 - (time.perf_counter() - t0)
                if resto > 0:
                    time.sleep(resto)
                prog = ""
                if loc_prog is not None:
                    try:
                        prog = str(read_scalar(mem, loc_prog))
                    except Exception as exc:
                        prog = f"erro: {exc}"
                fonte.output(False, ch)
                real_ms = (time.perf_counter() - t0) * 1000
                time.sleep(p.t_off_ms / 1000)
                fonte.output(True, ch)
                ult: Any = None
                if boot is not None:
                    b_ok, b_ult, b_t, notas = esperar_boot()
                    if b_ok and regra is not None:
                        try:
                            vals = read_rule_values(image, mem, regra)
                            r_ok, ult = regra.evaluate(vals), vals
                        except Exception as exc:
                            r_ok, ult = False, exc
                    else:
                        r_ok, ult = b_ok, b_ult
                else:
                    b_ok, ult, b_t, notas = esperar_boot()     # espera == regra
                    r_ok = b_ok
                    if not b_ok and isinstance(ult, dict):
                        b_ok = True                              # leu, mas a regra é falsa
                if not b_ok:
                    resultado, status = "sem boot (dispositivo não voltou)", "FAIL"
                elif not r_ok:
                    resultado, status = "regra de integridade falsa", "FAIL"
                else:
                    resultado, status = "íntegro", "PASS"
                if status == "FAIL":
                    falhas += 1
                valores = _valores(ult) if isinstance(ult, dict) else str(ult or "")[:80]
                if notas:
                    valores = (valores + "; " if valores else "") + ", ".join(notas)
                linhas.append([f"{atraso:g}", f"{real_ms:.1f}", rep, prog or "—",
                               f"{b_t:.2f}" if b_ok else "—", status, resultado, valores])
                csv_rows.append([atraso, f"{real_ms:.3f}", rep, prog, f"{b_t:.3f}" if b_ok else "",
                                 status, resultado, valores])
                passos.append([str(len(passos) + 1), f"Atraso {atraso:g} ms #{rep}",
                               f"{t_ms:.0f}",
                               f"{p.gatilho}; corte após {real_ms:.1f} ms por {p.t_off_ms} ms",
                               f"{resultado}" + (f" ({valores})" if valores else "")])
                if not b_ok:
                    interrompido = (f"dispositivo sem boot após o corte com atraso {atraso:g} ms: "
                                    "tentativas interrompidas (pode ser preciso regravar)")
                    break
        except UnsafeSettingError as exc:
            erro_restauro = f"ajuste recusado pela trava: {exc}"
        finally:
            erros = restore_supply(fonte, p.v_nominal, ch)
            if erros:
                erro_restauro = (erro_restauro + "; " if erro_restauro else "") + \
                    "falha ao religar a fonte na tensão nominal: " + "; ".join(erros)

        self.audit["passos"] = passos
        self.audit["tabelas"] = [
            table("Tentativas de corte", ["Atraso (ms)", "Atraso real (ms)", "#",
                                          "Progresso no corte", "Boot (s)", "Status",
                                          "Resultado", "Valores lidos / notas"],
                  linhas, [9, 10, 4, 11, 8, 7, 18, 33]),
            instruments_table(trace),
        ]
        if csv_rows:
            self.audit["evidencias"] = [save_evidence(
                self.name, "queda_energia.csv",
                csv_text(["atraso_ms", "atraso_real_ms", "tentativa", "progresso", "boot_s",
                          "status", "resultado", "valores"], csv_rows),
                f"{len(csv_rows)} tentativas de corte").row()]
        ms = MeasurementSet()
        ms.add(Measurement("queda_tentativas_com_falha", falhas, "tentativas", limit_max=0,
                           description=(f"tentativas sem boot ou com a regra falsa, de "
                                        f"{len(linhas)} executadas"),
                           limit_source="critério do bloco"))
        msg = f"{len(linhas)} corte(s), {falhas} com falha"
        if erro_restauro:
            return self._fail(f"{erro_restauro} | {msg}", measurements=ms)
        if interrompido:
            return self._fail(f"{interrompido} | {msg}", measurements=ms)
        if falhas:
            return self._fail(msg, measurements=ms)
        return self._pass(msg, measurements=ms)
