"""Vigias em execução pelos comparadores do DWT (data trace com PC pelo SWO).

Cada vigia ocupa um comparador (Cortex-M3/M4/M7: 4; M33: até 4; M0+: 2 sem
trace de dados) e transforma um defeito de memória em evento com o PC de quem o
causou:

- guarda de pilha: escrita na faixa do fundo da pilha (principal ou de uma
  tarefa) = a pilha chegou perto de estourar ou estourou;
- guarda de vetor: escrita no vizinho logo depois de um vetor feita por uma
  função que não é dona do vizinho = estouro do vetor;
- ponteiro nulo: leitura ou escrita em 0x00..0xFF (desreferência de NULL,
  inclusive campo de struct). No STM32H7 o endereço 0 é a ITCM e no F4 é o
  alias da flash: o acesso não falha, por isso só o DWT o vê;
- máquina de estados: escritas numa variável enum — valores fora do enum (do
  DWARF) e transições não permitidas.

Limitações: o comparador cobre uma faixa alinhada em potência de 2; o pacote
de PC pode se perder em rajadas (o PC então fica desconhecido); no F4 com VTOR =
0 a busca de vetores lê 0x00..0xFF e aparece no vigia de nulo sem PC (por isso
acessos sem PC são listados à parte).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from core.firmware.dwt import Watch
from core.firmware.elf import FirmwareImage
from core.firmware.races import Access

NULL_RANGE = 256


@dataclass
class Guard:
    kind:    str                   # pilha | vetor | nulo | estado
    name:    str
    address: int
    size:    int
    writes_only: bool = True
    owners:  set[str] = field(default_factory=set)        # funções que podem escrever
    values:  dict[int, str] = field(default_factory=dict)  # estado: valores do enum
    allowed: set[tuple[int, int]] | None = None            # estado: transições permitidas
    note:    str = ""

    def watch(self) -> Watch:
        return Watch(self.name, self.address, self.size, self.writes_only)


@dataclass
class Violation:
    t:       float
    guard:   str
    kind:    str
    what:    str
    where:   str
    context: str
    value:   int


# ── Construção dos vigias ────────────────────────────────────────────────

def stack_guard(bottom: int, guard_bytes: int = 64, name: str = "pilha") -> Guard:
    """Faixa [bottom, bottom + guard_bytes) — o fundo da pilha (ela cresce para baixo)."""
    size = 1 << max(2, (max(guard_bytes, 4) - 1).bit_length())
    base = (bottom + size - 1) & ~(size - 1)                    # alinhada dentro da pilha
    return Guard("pilha", name, base, size, True,
                 note=f"fundo da pilha 0x{bottom:08X}; vigia 0x{base:08X}..+{size}")


def null_guard() -> Guard:
    return Guard("nulo", "NULL", 0, NULL_RANGE, False,
                 note="leituras e escritas em 0x00000000..0x000000FF")


def _static_writers(image: FirmwareImage, var: str) -> set[str]:
    from core.firmware.static_races import analyze
    return {a.func for a in analyze(image).accesses if a.var == var and a.rw == "escrita"}


def array_guard(image: FirmwareImage, array: str, owners: set[str] | None = None) -> Guard:
    """Vigia a palavra logo depois do vetor. Donos = quem escreve no vizinho pelo código
    (análise estática) + os informados."""
    v = image.variable(array)
    end = v.address + (v.ctype.size or 0)
    addr = (end + 3) & ~3
    neighbor = ""
    for key, other in image.variables.items():
        if other.address <= addr < other.address + max(other.ctype.size, 1):
            neighbor = key
            break
    legit = set(owners or ())
    if neighbor:
        legit |= _static_writers(image, neighbor)
    note = (f"palavra 0x{addr:08X} depois de {array} "
            + (f"(início de {neighbor}; donos: {', '.join(sorted(legit)) or 'nenhum'})"
               if neighbor else "(folga)"))
    return Guard("vetor", f"após {array}", addr, 4, True, legit, note=note)


def enum_guard(image: FirmwareImage, var: str, transitions: str = "") -> Guard:
    """Escritas na variável enum; `transitions` "A>B; B>C" (nomes ou números)."""
    v = image.variable(var)
    ct = v.ctype
    values = dict(ct.enumerators) if ct.kind == "enum" else {}
    allowed = parse_transitions(transitions, values) if transitions.strip() else None
    return Guard("estado", var, v.address, max(ct.size, 1), True, values=values,
                 allowed=allowed,
                 note=f"{v.type_name}: {', '.join(f'{n}={k}' for k, n in values.items())}"
                 if values else f"{v.type_name} (não é enum: só as transições)")


def parse_transitions(text: str, values: dict[int, str]) -> set[tuple[int, int]]:
    by_name = {n: k for k, n in values.items()}

    def num(tok: str) -> int:
        tok = tok.strip()
        if tok in by_name:
            return by_name[tok]
        try:
            return int(tok, 0)
        except ValueError:
            raise ValueError(f"estado '{tok}' não existe (use o nome do enum ou o número)") \
                from None

    out = set()
    for part in text.replace("\n", ";").split(";"):
        if not part.strip():
            continue
        if ">" not in part:
            raise ValueError(f"transição '{part.strip()}': use ORIGEM>DESTINO")
        a, b = part.split(">", 1)
        out.add((num(a), num(b)))
    return out


# ── Avaliação ────────────────────────────────────────────────────────────

def evaluate(acc: list[Access], guards: list[Guard], start_values: dict[str, int] | None = None
             ) -> tuple[list[Violation], dict[str, dict[tuple[int, int], int]]]:
    """Violações e, para cada vigia de estado, a contagem de transições observadas."""
    by_name = {g.name: g for g in guards}
    out: list[Violation] = []
    trans: dict[str, dict[tuple[int, int], int]] = {g.name: {} for g in guards
                                                     if g.kind == "estado"}
    last: dict[str, int | None] = dict(start_values or {})
    for a in acc:
        g = by_name.get(a.var)
        if g is None:
            continue
        if g.kind == "pilha" and a.rw == "escrita":
            out.append(Violation(a.t, g.name, "pilha no limite",
                                 f"escrita no fundo da pilha (valor 0x{a.value:X})",
                                 a.where, a.context, a.value))
        elif g.kind == "nulo":
            out.append(Violation(a.t, g.name, "ponteiro nulo",
                                 f"{a.rw} perto do endereço 0" + ("" if a.pc is not None else
                                                                  " (sem PC: pode ser a busca "
                                                                  "de vetor com VTOR = 0)"),
                                 a.where, a.context, a.value))
        elif g.kind == "vetor" and a.rw == "escrita" and a.func not in g.owners:
            out.append(Violation(a.t, g.name, "estouro de vetor",
                                 f"{a.func or '?'} escreveu 0x{a.value:X} além do fim do vetor",
                                 a.where, a.context, a.value))
        elif g.kind == "estado" and a.rw == "escrita":
            prev = last.get(g.name)
            if g.values and a.value not in g.values:
                out.append(Violation(a.t, g.name, "estado inválido",
                                     f"valor {a.value} fora do enum", a.where, a.context,
                                     a.value))
            if prev is not None and prev != a.value:
                key = (prev, a.value)
                trans[g.name][key] = trans[g.name].get(key, 0) + 1
                if g.allowed is not None and key not in g.allowed:
                    nm = g.values
                    out.append(Violation(a.t, g.name, "transição proibida",
                                         f"{nm.get(prev, prev)} → {nm.get(a.value, a.value)}",
                                         a.where, a.context, a.value))
            last[g.name] = a.value
    return out, trans
