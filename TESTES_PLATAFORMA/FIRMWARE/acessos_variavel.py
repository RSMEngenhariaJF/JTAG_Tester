"""Bloco — quem lê e quem escreve cada variável, e race condition no momento em que acontece.

O núcleo avisa (DWT, trace de dados pelo SWO) cada leitura e escrita das
variáveis vigiadas (até 4), com o endereço da instrução e o valor. O contexto
(principal ou qual interrupção) sai do endereço da instrução: a análise estática
diz quais funções cada interrupção alcança. O trace de exceções é opcional — em
interrupções curtas que acessam a variável ele faz o ITM perder pacotes
(medido no NUCLEO-H753ZI: ~1 overflow por interrupção). Com isso:

- tabela de quem acessa cada variável, com arquivo:linha;
- **atualização perdida**: o principal lê X, uma interrupção escreve X, o
  principal escreve X por cima (a escrita da interrupção some);
- **leitura rasgada** (variáveis > 32 bits): escrita de outro contexto entre
  duas leituras da mesma variável.

"auto" vigia as suspeitas da análise estática. Banda: variáveis acessadas
muitas vezes por segundo enchem o SWO (overflow é registrado; nenhuma race é
ligada por cima de uma perda). Funções chamadas pelo principal e por
interrupções precisam do trace de exceções para saber o contexto.
"""

from core.analysis.evidence import csv_text, save_evidence
from core.analysis.metrics import Measurement, MeasurementSet
from core.firmware.blockkit import ELF_HELP, firmware_audit, load_firmware, table, target_skip
from core.firmware.dwt import TraceConfig, TraceUnavailableError, Watch, capture, num_comparators
from core.firmware.elf import ElfError
from core.firmware.expr import locate
from core.firmware.races import accesses, capture_problems, contexts_by_function, detect
from core.firmware.timeline import build
from core.firmware.trace_report import (
    ACCESS_LEGEND,
    access_timeline,
    capture_steps,
    project_cpu_hz,
    timeline_chart,
    window,
)
from tests_builtin.base import BuiltinTest, TestResult
from tests_builtin.params import Bool, Choice, Float, Int, Text


def _auto(image, n: int) -> list[str]:
    """Suspeitas de gravidade alta (ou a 1ª média, se não houver alta). Poucas variáveis:
    cada uma acessada numa interrupção curta gera rajadas que o DWT não consegue mandar."""
    from core.firmware.static_races import analyze
    rep = analyze(image)
    altas = [f.var for f in rep.findings if f.severity == "alta"]
    medias = [f.var for f in rep.findings if f.severity == "média"]
    return (altas or medias[:1])[:n]


class FirmwareAcessosVariavel(BuiltinTest):
    """Acessos às variáveis vigiadas e detecção de race condition (SWO)."""

    name        = "Firmware — Concorrência: acessos à variável e race (SWO)"
    category    = "Firmware"
    description = ("Vigia até 4 variáveis pelo trace do núcleo: mostra quem lê e escreve "
                   "(principal ou interrupção, com arquivo:linha) e detecta atualização perdida "
                   "e leitura rasgada no momento em que acontecem.")
    params = {
        "elf":       Text(".elf (opcional)", "", "vazio = .elf do projeto", help=ELF_HELP),
        "variaveis": Text("Variáveis (até 4)", "auto", "ex.: g_contador; fila.head",
                          help="'auto' = suspeitas de gravidade alta da análise estática. "
                               "Prefira uma variável por vez: várias acessadas na mesma "
                               "interrupção fazem o núcleo perder pacotes"),
        "modo":      Choice("Acessos", ("leituras e escritas", "só escritas"),
                            "leituras e escritas",
                            help="Detectar race precisa das leituras"),
        "tempo_s":   Float("Duração da captura", 1.0, minimum=0.01, maximum=600.0, unit="s"),
        "cpu_hz":    Int("Clock da CPU (0 = do projeto)", 0, minimum=0, maximum=1_000_000_000,
                         unit="Hz"),
        "swo_hz":    Int("Velocidade SWO", 2_000_000, minimum=1_000, maximum=100_000_000,
                         unit="Hz"),
        "ref_hz":    Int("Clock de referência do SWO (0 = CPU)", 0, minimum=0,
                         maximum=1_000_000_000, unit="Hz"),
        "excecoes":  Bool("Trace de exceções", False,
                          help="Mostra as interrupções no gráfico e resolve funções usadas "
                               "por mais de um contexto; em interrupções curtas causa overflow"),
        "parar":     Bool("Parar na primeira race", False),
        "reprovar":  Bool("Reprovar se houver race", True),
        "janela_ms": Float("Janela do gráfico em torno da 1ª race", 2.0, minimum=0.01,
                           maximum=600_000.0, unit="ms"),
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
        ncomp = num_comparators(mem) or 4
        nomes = [s.strip() for s in p.variaveis.split(";") if s.strip()]
        if nomes == ["auto"]:
            nomes = _auto(image, ncomp)
            if not nomes:
                return self._pass("a análise estática não achou suspeitas; informe as variáveis")
        if len(nomes) > ncomp:
            return self._fail(f"o núcleo tem {ncomp} comparador(es): vigie no máximo {ncomp}")
        watches = []
        for n in nomes:
            try:
                loc = locate(image, n, mem)
            except (KeyError, ValueError, ElfError) as exc:
                return self._fail(f"variável '{n}': {exc}")
            watches.append(Watch(n, loc.address, max(loc.ctype.size, 1),
                                 p.modo == "só escritas"))
        cpu_hz = p.cpu_hz or project_cpu_hz()
        cfg = TraceConfig(exceptions=p.excecoes, timestamps=True, watches=watches)
        donos = contexts_by_function(image)
        multi = frozenset(w.name for w in watches if w.size > 4)
        tick = 1.0 / cpu_hz if cpu_hz else 0.0
        vistos: list = []

        def parar(novos: list) -> bool:
            vistos.extend(novos)
            return bool(p.parar and detect(accesses(vistos, tick, watches, image, donos), multi))

        try:
            cap = capture(mem, cfg, cpu_hz, p.swo_hz, p.tempo_s, p.ref_hz, stop=parar)
        except TraceUnavailableError as exc:
            return self._skip(str(exc)) if "sonda" in str(exc) else self._fail(str(exc))
        self.audit["passos"] = capture_steps(cap, ", ".join(
            f"{w.name} @ 0x{w.address:08X} ({w.size} B, comparador {i})"
            for i, w in enumerate(watches)))
        acc = accesses(cap.events, cap.tick_s, watches, image, donos)
        races = detect(acc, multi)

        resumo = []
        for w in watches:
            mine = [a for a in acc if a.var == w.name]
            ctxs = sorted({a.context for a in mine}, key=lambda c: c != "principal")
            for c in ctxs:
                de_c = [a for a in mine if a.context == c]
                onde = list(dict.fromkeys(a.where for a in de_c))[:3]
                resumo.append([w.name, c, sum(a.rw == "leitura" for a in de_c),
                               sum(a.rw == "escrita" for a in de_c), "\n".join(onde)])
        ocorr = [[i + 1, f"{r.t * 1e3:.4f}", r.var, r.kind, r.context, r.first.where,
                  f"{r.intruder.context}: {r.intruder.where}", r.last.where]
                 for i, r in enumerate(races[:40])]
        self.audit["tabelas"] = [
            table("Quem acessa cada variável", ["Variável", "Contexto", "Leituras", "Escritas",
                                                "Onde"], resumo, [16, 18, 10, 10, 46]),
            table(f"Race conditions detectadas ({len(races)})",
                  ["#", "t (ms)", "Variável", "Tipo", "Contexto", "Leu em", "Escrita intrusa",
                   "Escreveu em"], ocorr, [4, 9, 11, 13, 10, 17, 20, 16])]
        tl = build(cap.events, cap.tick_s, image) if p.excecoes else None
        legenda = None
        if tl is None or not tl.intervals:
            tl = access_timeline(acc, acc[-1].t if acc else 0.0)
            legenda = ACCESS_LEGEND
        centro = races[0].t if races else None
        x0, x1 = window(tl, centro, p.janela_ms / 1e3)
        if tl.intervals:
            self.audit["graficos"] = [timeline_chart(
                tl, x0, x1, "Acessos e races" if races else "Acessos na captura",
                [(r.t, r.label()) for r in races], legenda)]
        self.audit["evidencias"] = [
            save_evidence(self.name, "acessos.csv",
                          csv_text(["t_s", "variavel", "acesso", "valor", "contexto", "onde"],
                                   [[f"{a.t:.9f}", a.var, a.rw, str(a.value), a.context, a.where]
                                    for a in acc]),
                          f"{len(acc)} acessos").row(),
            save_evidence(self.name, "races.csv",
                          csv_text(["t_s", "variavel", "tipo", "contexto", "leu_em",
                                    "intrusa", "escreveu_em"],
                                   [[f"{r.t:.9f}", r.var, r.kind, r.context, r.first.where,
                                     f"{r.intruder.context}: {r.intruder.where}", r.last.where]
                                    for r in races]),
                          f"{len(races)} race(s)").row()]
        ms = MeasurementSet()
        for w in watches:
            n = sum(1 for r in races if r.var == w.name)
            ms.add(Measurement(f"fw_race_{''.join(c if c.isalnum() else '_' for c in w.name)}",
                               n, "ocorrências", limit_max=0 if p.reprovar else None,
                               description=f"race conditions em {w.name}",
                               limit_source="parâmetro do bloco" if p.reprovar else ""))
        ms.add(Measurement("fw_trace_overflows", cap.overflows, "",
                           description="pacotes perdidos pelo ITM (0 = captura completa)"))
        msg = f"{len(acc)} acessos a {len(watches)} variável(is); {len(races)} race(s)"
        problemas = capture_problems(acc, watches, cap.overflows, p.modo == "só escritas")
        if problemas:
            self.audit["passos"].append(
                [str(len(self.audit["passos"]) + 1), "Qualidade da captura", "",
                 "; ".join(problemas), "detecção não conclusiva"])
        if p.modo == "só escritas":
            msg += " (só escritas: race não detectável)"
        if not ms.all_within_limits():
            return self._fail(msg, measurements=ms)
        if problemas and not races:                 # "0 race" sem dado suficiente não aprova
            return self._fail(f"inconclusivo — {msg}: {problemas[0]}. Vigie uma variável por "
                              "vez e deixe o trace de exceções desligado", measurements=ms)
        return self._pass(msg, measurements=ms)
