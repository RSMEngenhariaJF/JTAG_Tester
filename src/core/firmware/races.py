"""Acessos a variáveis vigiadas (trace de dados do DWT) e detecção de race condition.

Cada acesso vem do núcleo com o PC da instrução e o valor; o contexto (principal
ou qual interrupção) sai dos eventos de exceção do mesmo fluxo, que chegam na
ordem em que aconteceram.

Detectores:

- **atualização perdida**: um contexto lê X, é interrompido por outro que escreve
  X, e depois escreve X na mesma função (leitura-modificação-escrita quebrada);
- **leitura rasgada** (variáveis maiores que 32 bits): um contexto lê a
  variável, outro escreve no meio, e o primeiro lê de novo na mesma função
  logo em seguida — as partes lidas podem ser de versões diferentes.

O detector só vê o que o trace entregou: overflow do ITM pode esconder eventos.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from core.firmware.dwt import Watch
from core.firmware.elf import FirmwareImage
from core.firmware.itm import ItmEvent
from core.firmware.timeline import THREAD
from core.firmware.vectors import exception_lanes, lane_name


@dataclass
class Access:
    t:       float
    var:     str
    rw:      str          # leitura | escrita
    value:   int
    pc:      int | None
    func:    str
    where:   str
    context: str
    active:  tuple[str, ...] = ()   # contextos ativos (o de baixo foi interrompido pelo de cima)
    trecho:  int = 0                # muda a cada perda de eventos (overflow / byte corrompido)


@dataclass
class RaceEvent:
    kind:     str         # atualização perdida | leitura rasgada
    var:      str
    t:        float
    context:  str
    first:    Access      # leitura do contexto interrompido
    intruder: Access      # escrita do outro contexto
    last:     Access      # escrita (ou 2ª leitura) do contexto interrompido

    def label(self) -> str:
        return f"{self.kind}: {self.var}"


def contexts_by_function(image: FirmwareImage | None) -> dict[str, str]:
    """Função -> contexto, para as funções que só um contexto alcança (análise estática)."""
    if image is None:
        return {}
    from core.firmware.static_races import analyze
    donos: dict[str, list[str]] = {}
    for ctx, funcs in analyze(image).contexts.items():
        for f in funcs:
            donos.setdefault(f, []).append(ctx)
    return {f: c[0] for f, c in donos.items() if len(c) == 1}


UNKNOWN = "?"
_LOADS = ("ldr", "ldm", "pop", "ldrex", "vldr", "vldm", "vpop", "tbb", "tbh")
_STORES = ("str", "stm", "push", "strex", "vstr", "vstm", "vpush")


class _InsnKind:
    """Leitura ou escrita, pela instrução no endereço (capstone): confere se o pacote de
    PC que chegou é mesmo da instrução que fez o acesso."""

    def __init__(self, image: FirmwareImage | None) -> None:
        self._cache: dict[int, str | None] = {}
        self._md: Any = None
        self._imem: Any = None
        if image is not None:
            try:
                from core.firmware.static_races import _disassembler
                from core.firmware.vectors import ImageMemory
                self._md, self._imem = _disassembler(), ImageMemory(image)
            except ImportError:
                pass

    def __call__(self, pc: int) -> str | None:
        if self._md is None:
            return None
        if pc not in self._cache:
            code = self._imem.read(pc & ~1, 4) or b""
            insn = next(iter(self._md.disasm(code, pc & ~1)), None)
            m = insn.mnemonic.split(".")[0] if insn is not None else ""
            self._cache[pc] = ("leitura" if m.startswith(_LOADS) else
                               "escrita" if m.startswith(_STORES) else None)
        return self._cache[pc]


def accesses(events: list[ItmEvent], tick_s: float, watches: list[Watch],
             image: FirmwareImage | None,
             by_function: dict[str, str] | None = None) -> list[Access]:
    """Acessos com o contexto de cada um. Com ``by_function``, o contexto sai do
    endereço da instrução (sem depender do trace de exceções); funções alcançadas
    por mais de um contexto usam a pilha de exceções, se houver.

    Pacote de PC perdido (visto no Cortex-M7 do STM32H7, com dois acessos à mesma
    variável a poucos ciclos): o PC do 2º acesso chega antes do valor do 1º e o PC
    do 1º some. Por isso o PC é conferido com a instrução (load = leitura, store =
    escrita) e, se dois valores seguidos dividem um só PC compatível com os dois,
    ele fica com o segundo. O acesso que ficou sem PC herda o contexto do vizinho
    com o mesmo carimbo (mesma rajada); sem isso, fica ``?`` e não entra na detecção."""
    lanes = exception_lanes(image)
    by_function = by_function or {}
    kind_at = _InsnKind(image)
    has_exc = any(e.kind == "excecao" for e in events)
    stack: list[str] = []
    pending_pc: dict[int, int] = {}
    owner: dict[int, int] = {}                    # comparador -> índice que usou o último PC
    raw: list[list[Any]] = []                     # [t, porta, ação, valor, pc, pilha, trecho]
    t0 = min((e.t for e in events), default=0)
    trecho = 0
    for e in events:
        if e.kind in ("overflow", "corrompido"):   # contexto incerto: recomeça do principal
            stack.clear()
            pending_pc.clear()
            owner.clear()
            trecho += 1
        elif e.kind == "excecao" and e.value == 1 and e.action == "entra":
            stack.clear()                             # reset do núcleo
            pending_pc.clear()
            trecho += 1
        elif e.kind == "excecao":
            if e.action == "entra":
                stack.append(lane_name(lanes, e.value))
            elif e.action == "sai":
                name = lane_name(lanes, e.value)
                if name in stack:
                    del stack[len(stack) - 1 - stack[::-1].index(name)]
            elif e.action == "retorna" and e.value == 0:
                stack.clear()                         # de volta ao principal
        elif e.kind == "dado_pc":
            pending_pc[e.port] = e.value
            owner.pop(e.port, None)
        elif e.kind == "dado_valor" and e.port < len(watches):
            pc = pending_pc.pop(e.port, None)
            if pc is not None and kind_at(pc) not in (None, e.action):
                pending_pc[e.port] = pc               # PC do próximo acesso: este veio sem PC
                pc = None
            prev = owner.pop(e.port, None)
            if pc is None and prev is not None and raw[prev][0] == e.t:
                ppc = raw[prev][4]
                if kind_at(ppc) in (None, e.action):  # o PC era deste: o anterior perdeu o seu
                    raw[prev][4], pc = None, ppc
            if pc is not None:
                owner[e.port] = len(raw)
            raw.append([e.t, e.port, e.action, e.value, pc, tuple(stack), trecho])

    out: list[Access] = []
    for t, port, action, value, pc, stk, tr in raw:
        f = image.function_at(pc) if image is not None and pc is not None else None
        where = image.where(pc) if image is not None and pc is not None else "?"
        func = f[0] if f else "?"
        ctx = by_function.get(func)
        active: tuple[str, ...]
        if ctx is None and pc is None and not has_exc:
            ctx, active = UNKNOWN, ()
        elif ctx is None:
            ctx, active = (stk[-1] if stk else THREAD), (THREAD, *stk)
        elif ctx in stk:
            active = (THREAD, *stk[:stk.index(ctx) + 1])
        else:
            active = (THREAD,) if ctx == THREAD else (THREAD, ctx)
        out.append(Access((t - t0) * tick_s, watches[port].name, action, value, pc,
                          func, where, ctx, active, tr))
    for k, a in enumerate(out):                   # sem PC: contexto do vizinho da rajada
        if a.context != UNKNOWN:
            continue
        lados = (k - 1, k + 1) if a.rw == "escrita" else (k + 1, k - 1)
        for n in lados:
            if (0 <= n < len(out) and out[n].context != UNKNOWN and out[n].var == a.var
                    and raw[n][0] == raw[k][0] and raw[n][6] == raw[k][6]):
                b = out[n]
                a.context, a.active, a.func = b.context, b.active, b.func
                a.where = f"{b.func} (PC perdido; contexto da rajada)"
                break
    return out


def capture_problems(acc: list[Access], watches: list[Watch], overflows: int = 0,
                     writes_only: bool = False) -> list[str]:
    """Motivos para a detecção não valer nesta captura (lista vazia = captura boa).
    Sem eles, "0 race" pode ser só falta de dado."""
    out = []
    if overflows:
        out.append(f"{overflows} overflow(s) do ITM: pacotes perdidos")
    if acc:
        sem = sum(1 for a in acc if a.context == UNKNOWN)
        if sem > 0.05 * len(acc):
            out.append(f"{100 * sem / len(acc):.0f}% dos acessos chegaram sem o endereço da "
                       "instrução (contexto desconhecido)")
    for w in watches:
        mine = [a for a in acc if a.var == w.name]
        r = sum(a.rw == "leitura" for a in mine)
        wr = len(mine) - r
        if not writes_only and r >= 50 and wr < 0.05 * r:
            out.append(f"{w.name}: {r} leituras e só {wr} escrita(s) — as escritas se perderam")
        if not mine:
            out.append(f"{w.name}: nenhum acesso recebido")
    return out


def detect(acc: list[Access], multiword: frozenset[str] = frozenset(),
           torn_window_s: float = 20e-6) -> list[RaceEvent]:
    """Procura os padrões nos acessos, em ordem. Uma escrita só conta como intrusa para
    os contextos que ela interrompeu (os que estão abaixo dela na pilha de exceções).
    Nada é ligado por cima de uma perda de eventos (``trecho`` diferente)."""
    out: list[RaceEvent] = []
    reads: dict[tuple[str, str], Access] = {}             # (var, contexto) -> última leitura
    dirty: dict[tuple[str, str], Access] = {}             # ... -> escrita intrusa depois dela
    trecho = acc[0].trecho if acc else 0
    for a in acc:
        if a.trecho != trecho:
            reads.clear()
            dirty.clear()
            trecho = a.trecho
        if a.context == UNKNOWN:
            continue
        key = (a.var, a.context)
        if a.rw == "leitura":
            prev, intr = reads.get(key), dirty.get(key)
            if (a.var in multiword and prev is not None and intr is not None
                    and prev.func == a.func and a.t - prev.t <= torn_window_s):
                out.append(RaceEvent("leitura rasgada", a.var, a.t, a.context, prev, intr, a))
            reads[key] = a
            dirty.pop(key, None)
            continue
        prev, intr = reads.pop(key, None), dirty.pop(key, None)
        if prev is not None and intr is not None and prev.func == a.func:
            out.append(RaceEvent("atualização perdida", a.var, a.t, a.context, prev, intr, a))
        suspended = set(a.active[:-1])
        for (var, ctx) in reads:                  # leituras abertas de quem foi interrompido
            if var == a.var and ctx in suspended and (var, ctx) not in dirty:
                dirty[(var, ctx)] = a
    return out
