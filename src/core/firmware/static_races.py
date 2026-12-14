"""Análise estática de variáveis compartilhadas entre interrupções e o principal.

A partir do .elf (Thumb-2, Cortex-M):

1. desmonta cada função (capstone, BSD-3 — já é dependência do pyOCD);
2. acompanha constantes em registradores (``ldr rX, [pc, #n]``, ``movw/movt``,
   ``add``) para resolver os endereços de ``ldr/str`` e mapear em variáveis do
   DWARF;
3. marca trechos protegidos (``cpsid i``…``cpsie i``, ``msr primask/basepri``,
   chamadas a funções com nome de seção crítica) e acessos exclusivos
   (``ldrex/strex``);
4. monta o grafo de chamadas diretas a partir da tabela de vetores: o Reset leva
   ao contexto "principal"; cada outro vetor é um contexto de interrupção;
5. classifica cada variável usada por mais de um contexto.

É heurística: acessos por ponteiro, chamadas indiretas e código fora das
funções do .elf não são seguidos (ficam listados como limitação).
"""

from __future__ import annotations

import bisect
import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from core.firmware.elf import FirmwareImage
from core.firmware.vectors import ImageMemory, vector_table

THREAD = "principal"
_RMW_WINDOW = 24                    # instruções entre a leitura e a escrita
_CALLER_SAVED = ("r0", "r1", "r2", "r3", "r12", "lr")
# Seção crítica e exclusão mútua do RTOS (FreeRTOS, CMSIS-RTOS2): tomar o mutex /
# suspender o escalonador protege; devolver libera. xQueueGenericSend é o "give" do
# semáforo do FreeRTOS (também envio de fila: só desliga uma proteção já ligada).
_ENTER = re.compile(r"disable_?irq|enter_?critical|critical_?enter|irq_?lock|lock_?irq|"
                    r"SemaphoreTake|TakeMutexRecursive|osMutexAcquire|vTaskSuspendAll|"
                    r"k_mutex_lock|tx_mutex_get", re.I)
_EXIT = re.compile(r"enable_?irq|exit_?critical|critical_?exit|irq_?unlock|unlock_?irq|"
                   r"xQueueGenericSend$|SemaphoreGive|GiveMutexRecursive|osMutexRelease|"
                   r"xTaskResumeAll|k_mutex_unlock|tx_mutex_put", re.I)
_SIZES = {"b": 1, "sb": 1, "h": 2, "sh": 2, "d": 8, "": 4}
_MEM_RE = re.compile(r"^(ldr|str)(ex)?(b|sb|h|sh|d)?(ex)?(\.w)?$")


# Código de biblioteca (RTOS e HAL do fabricante): o kernel protege o próprio estado com
# seções críticas no chamador, que a análise por função não modela — as variáveis
# definidas nesses arquivos ficam fora das suspeitas (e da verificação de reentrância).
_LIBRARY_FILES = re.compile(r"^(tasks|queue|list|port|portasm|timers|event_groups|"
                            r"stream_buffer|croutine|heap_[1-5]|cmsis_os2?|freertos)\.c$|"
                            r"^stm32\w+_(hal|ll)(_\w+)?\.c$|^system_stm32\w+\.c$", re.I)


def is_library(image: FirmwareImage, addr: int) -> bool:
    ln = image.line_at(addr)
    return bool(ln and _LIBRARY_FILES.match(ln[0].replace("\\", "/").rsplit("/", 1)[-1]))


@dataclass
class StaticAccess:
    func:      str
    pc:        int
    var:       str
    rw:        str            # leitura | escrita
    size:      int
    protected: bool
    atomic:    bool
    index:     int = 0        # nº da instrução na função


@dataclass
class Finding:
    severity: str             # alta | média | baixa
    var:      str
    type_name: str
    contexts: dict[str, str]  # contexto -> "L", "E" ou "L/E"
    reasons:  list[str]
    where:    list[str]       # arquivo:linha dos acessos mais relevantes


@dataclass
class StaticReport:
    findings:  list[Finding]
    contexts:  dict[str, list[str]]          # contexto -> funções alcançadas
    indirect:  list[str]                     # funções com chamada indireta (não seguida)
    unresolved: int                          # acessos à memória com endereço não resolvido
    functions: int
    accesses:  list[StaticAccess] = field(default_factory=list)


class _Vars:
    def __init__(self, image: FirmwareImage) -> None:
        rows = []
        for key, v in image.variables.items():
            size = v.ctype.size or 4
            rows.append((v.address, v.address + size, key, v.type_name))
        rows.sort()
        self._starts = [r[0] for r in rows]
        self._rows = rows

    def find(self, addr: int) -> tuple[str, str] | None:
        i = bisect.bisect_right(self._starts, addr) - 1
        if i >= 0 and self._rows[i][0] <= addr < self._rows[i][1]:
            return self._rows[i][2], self._rows[i][3]
        return None


def _disassembler() -> Any:
    from capstone import (  # type: ignore[import-untyped]
        CS_ARCH_ARM,
        CS_MODE_MCLASS,
        CS_MODE_THUMB,
        Cs,
    )

    md = Cs(CS_ARCH_ARM, CS_MODE_THUMB | CS_MODE_MCLASS)
    md.detail = True
    return md


_CALLEE_SAVED = ("r4", "r5", "r6", "r7", "r8", "sb", "sl", "fp")


def _stable(defs: dict[str, list[tuple[int, int | None]]]) -> dict[str, tuple[int, int]]:
    """Registradores preservados que recebem uma constante uma vez só (ou movw+movt):
    valem em todos os blocos depois da definição, mesmo com o código reordenado."""
    out = {}
    for reg, d in defs.items():
        if reg not in _CALLEE_SAVED or not d or any(v is None for _, v in d):
            continue
        if len(d) == 1 or (len(d) == 2 and d[1][0] - d[0][0] <= 4):
            out[reg] = (d[-1][0], d[-1][1])
    return out  # type: ignore[return-value]


def _scan_function(md: Any, imem: ImageMemory, vars_: _Vars, start: int, end: int, name: str,
                   names_at: dict[int, str], stable: dict[str, tuple[int, int]] | None = None,
                   defs: dict[str, list[tuple[int, int | None]]] | None = None
                   ) -> tuple[list[StaticAccess], set[int], bool, int]:
    from capstone import arm as cs_arm

    code = imem.read(start, end - start) or b""
    accesses: list[StaticAccess] = []
    calls: set[int] = set()
    indirect = False
    unresolved = 0
    regs: dict[str, int] = {}
    pending: dict[int, list[dict[str, int]]] = defaultdict(list)
    fallthrough = True
    protected = False

    stable = stable or {}

    def seed(at: int) -> dict[str, int]:
        return {r: v for r, (a, v) in stable.items() if a < at}

    literals: set[int] = set()               # meias-palavras do pool de literais (dados)
    for n_insn, insn in enumerate(md.disasm(code, start)):
        if insn.address in literals or (insn.address + 2 in literals and insn.size == 4):
            fallthrough = False
            continue
        if insn.address in pending:
            states = pending.pop(insn.address) + ([regs] if fallthrough else [])
            regs = {k: v for k, v in states[0].items() if all(s.get(k) == v for s in states[1:])}
            regs.update(seed(insn.address))
        elif not fallthrough:
            regs = seed(insn.address)
        mn = insn.mnemonic.lower()
        ops = insn.operands
        rname = insn.reg_name
        new_const: tuple[str, int] | None = None

        if mn in ("cpsid", "cpsid.w") and "i" in insn.op_str:
            protected = True
        elif mn in ("cpsie", "cpsie.w") and "i" in insn.op_str:
            protected = False
        elif mn == "msr" and re.search(r"primask|basepri", insn.op_str, re.I):
            src = rname(ops[-1].reg) if ops and ops[-1].type == cs_arm.ARM_OP_REG else ""
            protected = bool(regs[src]) if src in regs else not protected

        m = _MEM_RE.match(mn)
        mem_ops = [o for o in ops if o.type == cs_arm.ARM_OP_MEM]
        if m and mem_ops:
            mo = mem_ops[0].mem
            base = rname(mo.base) if mo.base else ""
            if base == "pc" and m.group(1) == "ldr" and not m.group(3):
                lit_addr = ((insn.address + 4) & ~3) + mo.disp
                lit = imem.u32(lit_addr)
                literals.update((lit_addr, lit_addr + 2))
                if lit is not None and ops[0].type == cs_arm.ARM_OP_REG:
                    new_const = (rname(ops[0].reg), lit)
            elif base in regs and not mo.index:
                addr = (regs[base] + mo.disp) & 0xFFFFFFFF
                hit = vars_.find(addr)
                if hit is not None:
                    accesses.append(StaticAccess(
                        name, insn.address, hit[0], "leitura" if m.group(1) == "ldr" else "escrita",
                        _SIZES.get(m.group(3) or "", 4), protected,
                        bool(m.group(2) or m.group(4)), n_insn))
            elif base not in ("sp", "pc"):
                unresolved += 1
        elif mn.startswith(("movw", "mov.w", "movs", "mov")) and len(ops) == 2 \
                and ops[0].type == cs_arm.ARM_OP_REG:
            if ops[1].type == cs_arm.ARM_OP_IMM:
                new_const = (rname(ops[0].reg), ops[1].imm & 0xFFFFFFFF)
            elif ops[1].type == cs_arm.ARM_OP_REG and rname(ops[1].reg) in regs:
                new_const = (rname(ops[0].reg), regs[rname(ops[1].reg)])
        elif mn.startswith("movt") and len(ops) == 2 and rname(ops[0].reg) in regs:
            r = rname(ops[0].reg)
            new_const = (r, (regs[r] & 0xFFFF) | (ops[1].imm & 0xFFFF) << 16)
        elif mn.startswith(("add", "adds")) and ops and ops[-1].type == cs_arm.ARM_OP_IMM:
            regs_in = [rname(o.reg) for o in ops[:-1] if o.type == cs_arm.ARM_OP_REG]
            src = regs_in[-1] if regs_in else ""
            if src in regs and src not in ("sp", "pc"):
                new_const = (regs_in[0], (regs[src] + ops[-1].imm) & 0xFFFFFFFF)

        is_call = mn in ("bl", "blx")
        if is_call:
            if ops and ops[0].type == cs_arm.ARM_OP_IMM:
                target = ops[0].imm & ~1
                calls.add(target)
                callee = names_at.get(target, "")
                if _ENTER.search(callee):
                    protected = True
                elif _EXIT.search(callee):
                    protected = False
            else:
                indirect = True
            for r in _CALLER_SAVED:
                regs.pop(r, None)

        try:
            _, written = insn.regs_access()
        except Exception:
            written = []
        for r in written:
            regs.pop(rname(r), None)
            if defs is not None:
                v = new_const[1] if new_const is not None and new_const[0] == rname(r) else None
                defs.setdefault(rname(r), []).append((insn.address, v))
        if getattr(insn, "writeback", False) and mem_ops and mem_ops[0].mem.base:
            regs.pop(rname(mem_ops[0].mem.base), None)
        if new_const is not None:
            regs[new_const[0]] = new_const[1]

        is_branch = mn.split(".")[0] in ("b", "bx", "cbz", "cbnz") or (
            mn.startswith("b") and len(mn.split(".")[0]) == 3 and mn[1:3] in _CONDS)
        if is_branch and ops and ops[-1].type == cs_arm.ARM_OP_IMM:
            target = ops[-1].imm & ~1
            if start <= target < end and target > insn.address:
                pending[target].append(dict(regs))
            elif not (start <= target < end) and mn.split(".")[0] == "b":
                calls.add(target)                         # chamada em cauda
        unconditional = mn.split(".")[0] in ("b", "bx") or (
            mn.startswith("pop") and "pc" in insn.op_str) or (
            mn.startswith("ldm") and "pc" in insn.op_str)
        fallthrough = not unconditional
    return accesses, calls, indirect, unresolved


_CONDS = {"eq", "ne", "cs", "hs", "cc", "lo", "mi", "pl", "vs", "vc", "hi", "ls", "ge", "lt",
          "gt", "le"}


def _rmw_pairs(acc: list[StaticAccess]) -> list[tuple[StaticAccess, StaticAccess]]:
    """Leitura seguida de escrita da mesma variável, sem proteção, na mesma função."""
    pairs = []
    for i, w in enumerate(acc):
        if w.rw != "escrita" or w.protected or w.atomic:
            continue
        for r in reversed(acc[:i]):
            if r.var != w.var or r.func != w.func:
                continue
            if r.rw == "leitura" and not r.protected and not r.atomic \
                    and w.index - r.index <= _RMW_WINDOW:
                pairs.append((r, w))
            break
    return pairs


def analyze(image: FirmwareImage, ignore: set[str] | None = None,
            extra_roots: dict[str, set[str]] | None = None) -> StaticReport:
    """`extra_roots`: contextos a mais (ex.: tarefas do RTOS -> função de entrada)."""
    md = _disassembler()
    imem = ImageMemory(image)
    vars_ = _Vars(image)
    funcs = image.functions()
    names_at = {s: n for s, _, n in funcs}
    calls: dict[str, set[str]] = {}
    acc_by_func: dict[str, list[StaticAccess]] = {}
    indirect: list[str] = []
    unresolved = 0
    for start, end, name in funcs:
        defs: dict[str, list[tuple[int, int | None]]] = {}
        _scan_function(md, imem, vars_, start, end, name, names_at, None, defs)
        acc_f, calls_f, ind, unr = _scan_function(md, imem, vars_, start, end, name, names_at,
                                                  _stable(defs))
        acc_by_func[name] = acc_f
        calls[name] = {names_at[t] for t in calls_f if t in names_at}
        if ind:
            indirect.append(name)
        unresolved += unr

    roots: dict[str, set[str]] = defaultdict(set)
    for v in vector_table(image):
        ctx = THREAD if v.number == 1 else v.handler
        roots[ctx].add(v.handler)
    if not roots and "main" in names_at.values():
        roots[THREAD].add("main")
    for ctx, fs in (extra_roots or {}).items():
        roots[ctx] |= set(fs)
    reach: dict[str, set[str]] = {}
    for ctx, starts in roots.items():
        seen: set[str] = set()
        todo = list(starts)
        while todo:
            f = todo.pop()
            if f in seen:
                continue
            seen.add(f)
            todo += calls.get(f, ())
        reach[ctx] = seen

    ignore = ignore or set()
    per_var: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    acc_ctx: list[tuple[str, StaticAccess]] = []
    all_acc: list[StaticAccess] = []
    for fname, acc in acc_by_func.items():
        ctxs = [c for c, fs in reach.items() if fname in fs]
        all_acc += acc
        for a in acc:
            if a.var in ignore:
                continue
            for c in ctxs:
                per_var[a.var][c].add(a.rw)
                acc_ctx.append((c, a))

    rmw_by_ctx: dict[tuple[str, str], list[tuple[StaticAccess, StaticAccess]]] = defaultdict(list)
    for fname, acc in acc_by_func.items():
        ctxs = [c for c, fs in reach.items() if fname in fs]
        for r, w in _rmw_pairs(acc):
            for c in ctxs:
                rmw_by_ctx[(w.var, c)].append((r, w))

    variables = image.variables
    findings = []
    lib_vars = {k for k, v in variables.items() if _LIBRARY_FILES.match(v.source or "")}
    for var, uses in per_var.items():
        if len(uses) < 2 or var in lib_vars:
            continue
        writers = {c for c, rw in uses.items() if "escrita" in rw}
        if not writers:
            continue
        type_name = variables[var].type_name if var in variables else "?"
        size = variables[var].ctype.size if var in variables else 4
        reasons: list[str] = []
        severity = "baixa"
        where: list[str] = []
        rmw_thread = rmw_by_ctx.get((var, THREAD), [])
        if rmw_thread and writers - {THREAD}:
            severity = "alta"
            outros = ", ".join(sorted(writers - {THREAD}))
            reasons.append(f"leitura-modificação-escrita sem proteção no principal; {outros} "
                           "também escreve")
            r, w = rmw_thread[0]
            where += [f"lê em {image.where(r.pc)}", f"escreve em {image.where(w.pc)}"]
        isr_rmw = [c for c in uses if c != THREAD and rmw_by_ctx.get((var, c))]
        if any(writers - {c} - {THREAD} for c in isr_rmw):
            if severity == "baixa":
                severity = "média"
            reasons.append("leitura-modificação-escrita em interrupção e escrita em outra "
                           "interrupção: depende das prioridades")
        if var in variables and not variables[var].volatile:
            if severity == "baixa":
                severity = "média"
            reasons.append("sem volatile: o compilador pode manter cópia em registrador")
        if size > 4:
            if severity == "baixa":
                severity = "média"
            reasons.append(f"{size} bytes: leitura e escrita não são atômicas (leitura rasgada)")
        if extra_roots and writers == {THREAD} and size <= 4:
            severity = "baixa"
            reasons = ["só o principal escreve: com RTOS, normalmente é a inicialização antes "
                       "do escalonador (confira se não muda depois)"]
        if not reasons:
            reasons.append("acesso de uma palavra com volatile; aparentemente seguro")
        for c, a in acc_ctx:
            if a.var == var and len(where) < 4:
                text = f"{c}: {'escreve' if a.rw == 'escrita' else 'lê'} em {image.where(a.pc)}"
                if text not in where:
                    where.append(text)
        findings.append(Finding(severity, var, type_name,
                                {c: "/".join(sorted({"L" if x == "leitura" else "E"
                                                     for x in rw}, reverse=True))
                                 for c, rw in sorted(uses.items())},
                                reasons, where))
    rank = {"alta": 0, "média": 1, "baixa": 2}
    findings.sort(key=lambda f: (rank[f.severity], f.var))
    return StaticReport(findings, {c: sorted(fs) for c, fs in reach.items()}, sorted(indirect),
                        unresolved, len(funcs), all_acc)
