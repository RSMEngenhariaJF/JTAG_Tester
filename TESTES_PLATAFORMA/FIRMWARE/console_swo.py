"""Bloco — console SWO (printf pelo ITM): mensagens esperadas e proibidas.

Configura ITM e TPIU pela porta de debug (opcional), liga a captura SWO na
sonda (J-Link ou ST-Link com SWO, pelo pyOCD) e decodifica a porta de
estímulo pedida. Precisa do pino SWO ligado entre placa e sonda e do clock
real da CPU (o divisor do SWO depende dele).
"""

import re
import time

from core.analysis.evidence import save_evidence
from core.firmware.blockkit import table, target_skip
from core.firmware.swo import ItmDecoder, configure_target
from tests_builtin.base import BuiltinTest, TestResult
from tests_builtin.params import Bool, Float, Int, Text


def _patterns(text: str) -> list[re.Pattern]:
    return [re.compile(s.strip()) for s in text.split(";") if s.strip()]


def _cpu_hz_do_projeto() -> int:
    from core.project.config import get_active_project
    clocks = getattr(get_active_project(), "clocks", None) or {}
    return int(clocks.get("CPU") or clocks.get("SYSCLK") or clocks.get("HCLK") or 0)


class FirmwareConsoleSwo(BuiltinTest):
    """Lê o printf do firmware pelo SWO (ITM) e procura mensagens."""

    name        = "Firmware — Console SWO (ITM)"
    category    = "Firmware"
    description = ("Liga o SWO e lê o printf do firmware pela porta de estímulo do ITM, com "
                   "hora de chegada. Aprova quando as mensagens esperadas aparecem e "
                   "nenhuma proibida aparece.")
    params = {
        "cpu_hz":   Int("Clock da CPU (0 = do projeto)", 0, minimum=0, maximum=1_000_000_000,
                        unit="Hz", help="O divisor do SWO depende do clock real do núcleo"),
        "swo_hz":   Int("Velocidade SWO", 1_000_000, minimum=1_000, maximum=100_000_000,
                        unit="Hz"),
        "porta":    Int("Porta de estímulo", 0, minimum=0, maximum=31),
        "tempo_s":  Float("Tempo de escuta", 5.0, minimum=0.1, maximum=3600.0, unit="s"),
        "esperar":  Text("Mensagens esperadas (regex)", "", "ex.: tick \\d+"),
        "proibir":  Text("Mensagens proibidas (regex)", "", "ex.: erro"),
        "configurar": Bool("Configurar ITM/TPIU pela sonda", True,
                           help="Desmarque se o firmware já configura o SWO (obrigatório no H7)"),
        "pino_stm32": Bool("Ligar o pino de trace do STM32 (DBGMCU_CR.TRACE_IOEN)", True,
                           help="STM32F1/F2/F3/F4/F7/L4"),
    }

    def _run(self, pal) -> TestResult:
        p = self.p
        mem = pal.mem
        if motivo := target_skip(mem, "itm-swo"):
            return self._skip(motivo)
        probe = getattr(mem, "probe", None)
        caps = {getattr(c, "name", str(c)) for c in getattr(probe, "capabilities", ())}
        if probe is None or "SWO" not in caps:
            return self._skip("a sonda em uso não captura SWO pelo pyOCD")
        try:
            esperar, proibir = _patterns(p.esperar), _patterns(p.proibir)
        except re.error as exc:
            return self._fail(f"regex inválida: {exc}")
        cpu_hz = p.cpu_hz or _cpu_hz_do_projeto()
        if p.configurar:
            if getattr(mem, "_is_h7", False):
                return self._skip("STM32H7: o SWO tem TPIU próprio; configure-o no firmware e "
                                  "desmarque 'Configurar ITM/TPIU pela sonda'")
            if not cpu_hz:
                return self._fail("informe o clock da CPU (ou importe o .ioc no projeto)")
            configure_target(mem, cpu_hz, p.swo_hz, 1 << p.porta, p.pino_stm32)

        dec = ItmDecoder()
        linhas: list[tuple[float, str]] = []
        resto = ""
        probe.swo_start(p.swo_hz)
        t0 = time.perf_counter()
        try:
            while time.perf_counter() - t0 < p.tempo_s:
                data = bytes(probe.swo_read() or b"")
                if not data:
                    time.sleep(0.01)
                    continue
                agora = time.perf_counter() - t0
                resto += b"".join(d for port, d in dec.feed(data)
                                  if port == p.porta).decode("utf-8", "replace")
                *completas, resto = resto.split("\n")
                linhas += [(agora, s.rstrip("\r")) for s in completas]
        finally:
            probe.swo_stop()
        if resto:
            linhas.append((time.perf_counter() - t0, resto))

        log = [f"[{t:8.3f} s] {s}" for t, s in linhas]
        self.audit["console"] = log[-400:]
        self.audit["evidencias"] = [save_evidence(
            self.name, "console_swo.txt", "\n".join(log) + "\n",
            f"{len(linhas)} linha(s) da porta ITM {p.porta}").row()]
        self.audit["passos"] = [["1", "SWO", "", f"{p.swo_hz} Hz, CPU {cpu_hz} Hz",
                                 f"{dec.overflows} overflow(s) do ITM"]]
        textos = [s for _, s in linhas]
        faltando = [r.pattern for r in esperar if not any(r.search(s) for s in textos)]
        achadas = [r.pattern for r in proibir if any(r.search(s) for s in textos)]
        if esperar or proibir:
            self.audit["tabelas"] = [table(
                "Mensagens verificadas", ["Status", "Regra"],
                [["FAIL" if r.pattern in faltando else "PASS", f"esperada: {r.pattern}"]
                 for r in esperar] + [["FAIL", f"proibida: {pat}"] for pat in achadas],
                [12, 88])]
        resumo = f"{len(linhas)} linha(s) em {p.tempo_s:g} s"
        if faltando or achadas:
            return self._fail(resumo + ("; faltaram: " + ", ".join(faltando) if faltando else "")
                              + ("; proibidas: " + ", ".join(achadas) if achadas else ""))
        if not linhas and not esperar:
            return self._fail(resumo + ": nada recebido (pino SWO ligado? clock da CPU certo?)")
        return self._pass(resumo)
