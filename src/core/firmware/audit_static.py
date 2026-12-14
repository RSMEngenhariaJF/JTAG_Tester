"""Auditoria estática do binário (.elf Cortex-M, sem placa).

Lê o código de máquina (capstone) e o DWARF e procura defeitos clássicos de
firmware embarcado — bare-metal e RTOS (FreeRTOS / CMSIS-RTOS / ESP-IDF), com ou
sem HAL:

- pilha no pior caso: quadro de cada função (``push``/``sub sp``/``vpush``),
  grafo de chamadas a partir da tabela de vetores e das tarefas criadas
  (``xTaskCreate``/``osThreadNew``), recursão e chamadas indiretas sinalizadas,
  soma das interrupções (aninhamento) comparada com o tamanho da pilha do linker
  e, no RTOS, com a pilha de cada tarefa;
- reentrância: função alcançada por mais de um contexto que escreve variável
  global sem proteção;
- retorno de erro ignorado: chamadas a funções que devolvem HAL_StatusTypeDef,
  esp_err_t, osStatus_t… sem o r0 ser lido depois;
- watchdog alimentado dentro de interrupção (continua alimentado com o laço
  principal travado);
- chamada bloqueante ou não reentrante em interrupção (HAL_Delay, vTaskDelay,
  xQueueReceive sem FromISR, printf, malloc…);
- ponto flutuante por software (sem FPU) e ``double`` emulado em FPU de precisão
  simples;
- alocação dinâmica (malloc/new/pvPortMalloc) e onde é usada;
- mapa de memória: vizinho de cada vetor (quem é corrompido num estouro), última
  variável antes da pilha, folgas (padding) e membros desalinhados das structs.

É heurística: ponteiros de função, código fora das funções do .elf e
otimizações agressivas limitam o que se vê. Cada limitação encontrada vai para
``AuditReport.limits``. Só ARM Thumb-2 (Cortex-M); ESP32 (Xtensa/RISC-V) fica
fora desta análise por enquanto (ver docs/esp32_escopo.md).
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from core.firmware.elf import FirmwareImage
from core.firmware.static_races import THREAD, _disassembler, is_library
from core.firmware.static_races import analyze as analyze_races
from core.firmware.vectors import ImageMemory, vector_table

SEVERITIES = ("alta", "média", "baixa", "info")
RANK = {s: i for i, s in enumerate(SEVERITIES)}

EXC_FRAME = 32                 # empilhamento automático da exceção (sem FPU)
EXC_FRAME_FPU = 104            # com contexto de FPU (empilhamento estendido)
TASK_SWITCH = 68               # r4-r11 + lr + quadro de exceção, na pilha da tarefa
TASK_SWITCH_FPU = 140          # + s16-s31 e quadro estendido

PERIPH_LO, PERIPH_HI = 0x40000000, 0x60000000      # periféricos dos Cortex-M (STM32)

ERROR_TYPES = ("HAL_StatusTypeDef", "esp_err_t", "osStatus_t", "osStatus")

_WDT_FUNC = re.compile(r"^(HAL_IWDG_Refresh|HAL_WWDG_Refresh|LL_IWDG_ReloadCounter|"
                       r"LL_WWDG_SetCounter|IWDG_ReloadCounter|WWDG_SetCounter|"
                       r"esp_task_wdt_reset|wdt_hal_feed|\w*watchdog_?(feed|kick|refresh)\w*|"
                       r"\w*wdt_?(feed|kick|refresh)\w*)$", re.I)
IWDG_KEY_RELOAD = 0xAAAA

_ALLOC = re.compile(r"^(malloc|calloc|realloc|free|_malloc_r|_calloc_r|_realloc_r|_free_r|"
                    r"pvPortMalloc|vPortFree|heap_caps_\w*alloc\w*|heap_caps_free|"
                    r"_Znwj|_Znaj|_ZdlPv\w*|_ZdaPv\w*)$")
_NOT_REENTRANT = re.compile(r"^(printf|sprintf|snprintf|vsprintf|vsnprintf|vprintf|puts|"
                            r"iprintf|siprintf|sniprintf|_vfprintf_r|_svfprintf_r|strtok|rand|"
                            r"asctime|ctime|gmtime|localtime|strerror)$")
_BLOCKING = re.compile(r"^(HAL_Delay|vTaskDelay|vTaskDelayUntil|xTaskDelayUntil|osDelay|"
                       r"osDelayUntil|xQueueReceive|xQueueGenericReceive|xQueueSemaphoreTake|"
                       r"xQueueTakeMutexRecursive|xQueueGenericSend|xEventGroupWaitBits|"
                       r"ulTaskNotifyTake|xTaskNotifyWait|ulTaskGenericNotifyTake|"
                       r"xTaskGenericNotifyWait|osMutexAcquire|osSemaphoreAcquire|"
                       r"osMessageQueueGet|osMessageQueuePut|osThreadFlagsWait|"
                       r"osEventFlagsWait|vTaskSuspendAll)$")
_HAL_POLLING = re.compile(r"^HAL_\w+_(Transmit|Receive|TransmitReceive|Mem_Write|Mem_Read|"
                          r"Master_Transmit|Master_Receive|Slave_Transmit|Slave_Receive|"
                          r"PollFor\w+|Program|Erase\w*)$")
_SCHEDULER = re.compile(r"^(vTaskStartScheduler|xPortStartScheduler|osKernelStart)$")

_SOFT_SINGLE = re.compile(r"^__aeabi_(fadd|fsub|frsub|fmul|fdiv|fcmp\w+|cfcmp\w+|f2\w+|"
                          r"i2f|ui2f|l2f|ul2f)$|^__\w+sf\d$")
_SOFT_DOUBLE = re.compile(r"^__aeabi_(dadd|dsub|drsub|dmul|ddiv|dcmp\w+|cdcmp\w+|cdrcmp\w+|"
                          r"d2\w+|i2d|ui2d|l2d|ul2d|f2d)$|^__\w+df\d$")

_TASK_API = {
    # nome: (registrador da função, registrador da pilha, unidade da pilha)
    "xTaskCreate": ("r0", "r2", 4),
    "xTaskCreateStatic": ("r0", "r2", 4),
    "xTaskCreatePinnedToCore": ("r0", "r2", 1),        # ESP-IDF: pilha em bytes
    "xTaskCreateStaticPinnedToCore": ("r0", "r2", 1),
    "osThreadNew": ("r0", "r2", 0),                    # r2 = osThreadAttr_t*
    "osThreadCreate": ("r0", "", -1),                  # r0 = osThreadDef_t* (CMSIS v1)
}


@dataclass
class Item:
    check:    str            # pilha|reentrancia|retorno|watchdog|isr|float|heap|memoria
    severity: str            # alta | média | baixa | info
    title:    str
    detail:   str
    where:    list[str] = field(default_factory=list)


@dataclass
class StackUse:
    context:  str
    need:     int            # bytes no pior caso
    path:     list[str]
    lower_bound: bool        # recursão, chamada indireta ou alloca: o real pode ser maior
    available: int | None = None
    note:     str = ""


@dataclass
class Task:
    name:   str
    func:   str
    stack:  int | None       # bytes alocados
    api:    str
    where:  str


@dataclass
class AuditReport:
    items:     list[Item]
    stack:     list[StackUse]
    tasks:     list[Task]
    frames:    dict[str, int]
    contexts:  dict[str, set[str]]
    neighbors: list[list[Any]]           # vetor, fim, vizinho, folga
    padding:   list[list[Any]]           # struct, tamanho, folga, onde
    limits:    list[str]
    rtos:      bool
    fpu:       bool
    functions: int
    periph_refs: list[tuple[str, int, int]] = field(default_factory=list)  # (função, pc, end.)

    def count(self, severity: str) -> int:
        return sum(1 for i in self.items if i.severity == severity)


@dataclass
class _Func:
    name:   str
    start:  int
    end:    int
    frame:  int = 0
    dynamic: bool = False
    calls:  set[str] = field(default_factory=set)
    indirect: bool = False
    call_sites: list[tuple[int, str, bool | None]] = field(default_factory=list)
    const_stores: list[tuple[int, int, int | None]] = field(default_factory=list)
    periph_refs: list[tuple[int, int]] = field(default_factory=list)   # (pc, endereço)
    task_calls: list[tuple[int, str, dict[str, int]]] = field(default_factory=list)
    fpu:    bool = False


# ── Desmontagem leve por função ──────────────────────────────────────────

def _reg_list_size(insn: Any) -> int:
    from capstone import arm as cs_arm  # type: ignore[import-untyped]
    n = 0
    for o in insn.operands:
        if o.type == cs_arm.ARM_OP_REG:
            r = insn.reg_name(o.reg)
            if r == "sp":
                continue
            n += 8 if r.startswith("d") else 4
    return n


def _r0_used_after(insns: list[Any], i: int, index_of: dict[int, int], returns_value: bool
                   ) -> bool | None:
    """True se o valor devolvido em r0 é lido; False se é descartado; None se não dá para saber."""
    seen: set[int] = set()
    j = i + 1
    steps = 0
    while j < len(insns) and steps < 24 and j not in seen:
        seen.add(j)
        steps += 1
        insn = insns[j]
        mn = insn.mnemonic.lower().split(".")[0]
        if mn in ("bl", "blx"):
            return None                       # r0 pode ir como argumento
        try:
            read, written = insn.regs_access()
        except Exception:
            return None
        names_r = {insn.reg_name(r) for r in read}
        names_w = {insn.reg_name(r) for r in written}
        if "r0" in names_r or (mn == "push" and "r0" in insn.op_str):
            return True
        if (mn in ("pop", "ldm") and "pc" in insn.op_str) or mn == "bx":
            return returns_value              # o status volta para quem chamou
        if "r0" in names_w:
            return False
        if mn in ("b",) and insn.operands and insn.operands[-1].type == 2:
            target = insn.operands[-1].imm & ~1
            if target in index_of:
                j = index_of[target]
                continue
            return None                       # chamada em cauda: o status segue adiante
        j += 1
    return None


def _scan(md: Any, imem: ImageMemory, start: int, end: int, name: str,
          names_at: dict[int, str], ret_types: dict[str, str],
          error_types: tuple[str, ...] = ERROR_TYPES) -> _Func:
    from capstone import arm as cs_arm

    f = _Func(name, start, end)
    code = imem.read(start, end - start) or b""
    insns: list[Any] = []
    literals: set[int] = set()
    for insn in md.disasm(code, start):
        if insn.address in literals:
            continue
        insns.append(insn)
        for o in insn.operands:
            if o.type == cs_arm.ARM_OP_MEM and o.mem.base and \
                    insn.reg_name(o.mem.base) == "pc":
                lit = ((insn.address + 4) & ~3) + o.mem.disp
                literals.update((lit, lit + 2))
    # Literais decodificados como instrução antes de serem conhecidos: retira.
    insns = [i for i in insns if i.address not in literals
             and not (i.size == 4 and i.address + 2 in literals)]
    index_of = {insn.address: k for k, insn in enumerate(insns)}

    depth = 0
    regs: dict[str, int] = {}
    returns_value = ret_types.get(name, "x") != ""
    for k, insn in enumerate(insns):
        mn = insn.mnemonic.lower()
        base = mn.split(".")[0]
        ops = insn.operands
        rname = insn.reg_name
        if base.startswith("v"):
            f.fpu = True
        # pilha
        on_sp = bool(ops) and ops[0].type == cs_arm.ARM_OP_REG and rname(ops[0].reg) == "sp" \
            and insn.writeback
        if base in ("push", "vpush") or (base in ("stmdb", "stmfd") and on_sp):
            depth += _reg_list_size(insn)
        elif base in ("pop", "vpop") or (base in ("ldm", "ldmia", "ldmfd") and on_sp):
            depth -= _reg_list_size(insn)
        elif base in ("sub", "subw", "add", "addw") and ops and ops[0].type == cs_arm.ARM_OP_REG \
                and rname(ops[0].reg) == "sp":
            if ops[-1].type == cs_arm.ARM_OP_IMM:
                depth += ops[-1].imm if base.startswith("sub") else -ops[-1].imm
            elif base.startswith("sub"):
                f.dynamic = True               # alloca / VLA
        elif base == "mov" and ops and ops[0].type == cs_arm.ARM_OP_REG \
                and rname(ops[0].reg) == "sp" and name != "Reset_Handler":
            f.dynamic = True
        f.frame = max(f.frame, depth)
        depth = max(depth, 0)

        # constantes em registradores (linear, aproximado)
        new: tuple[str, int] | None = None
        mem_ops = [o for o in ops if o.type == cs_arm.ARM_OP_MEM]
        if base == "ldr" and mem_ops and mem_ops[0].mem.base \
                and rname(mem_ops[0].mem.base) == "pc":
            lit = imem.u32(((insn.address + 4) & ~3) + mem_ops[0].mem.disp)
            if lit is not None:
                new = (rname(ops[0].reg), lit)
        elif base in ("mov", "movs", "movw") and len(ops) == 2 \
                and ops[0].type == cs_arm.ARM_OP_REG:
            if ops[1].type == cs_arm.ARM_OP_IMM:
                new = (rname(ops[0].reg), ops[1].imm & 0xFFFFFFFF)
            elif ops[1].type == cs_arm.ARM_OP_REG and rname(ops[1].reg) in regs:
                new = (rname(ops[0].reg), regs[rname(ops[1].reg)])
        elif base == "movt" and len(ops) == 2 and rname(ops[0].reg) in regs:
            r = rname(ops[0].reg)
            new = (r, (regs[r] & 0xFFFF) | (ops[1].imm & 0xFFFF) << 16)
        elif base in ("adr",) and len(ops) == 2 and ops[1].type == cs_arm.ARM_OP_IMM:
            new = (rname(ops[0].reg), ((insn.address + 4) & ~3) + ops[1].imm)
        elif base in ("add", "adds", "addw") and len(ops) >= 2 \
                and ops[-1].type == cs_arm.ARM_OP_IMM:
            src = rname(ops[-2].reg) if ops[-2].type == cs_arm.ARM_OP_REG else ""
            if src in regs:
                new = (rname(ops[0].reg), (regs[src] + ops[-1].imm) & 0xFFFFFFFF)

        if mem_ops and (base.startswith(("str", "ldr"))):
            mo = mem_ops[0].mem
            b = rname(mo.base) if mo.base else ""
            addr = (regs[b] + mo.disp) & 0xFFFFFFFF if b in regs and b != "pc" else None
            if addr is not None and PERIPH_LO <= addr < PERIPH_HI:
                f.periph_refs.append((insn.address, addr))          # acesso direto
            if base.startswith("str") and ops[0].type == cs_arm.ARM_OP_REG:
                val = regs.get(rname(ops[0].reg))
                if val is not None:
                    f.const_stores.append((insn.address, val, None if mo.index else addr))
                    if PERIPH_LO <= val < PERIPH_HI:
                        f.periph_refs.append((insn.address, val))   # ex.: h->Instance = USART2

        if base in ("bl", "blx"):
            if ops and ops[0].type == cs_arm.ARM_OP_IMM:
                callee = names_at.get(ops[0].imm & ~1, f"0x{ops[0].imm & ~1:08X}")
                f.calls.add(callee)
                if ret_types.get(callee, "") in error_types:
                    f.call_sites.append((insn.address, callee,
                                         _r0_used_after(insns, k, index_of, returns_value)))
                else:
                    f.call_sites.append((insn.address, callee, None))
                if callee in _TASK_API:
                    f.task_calls.append((insn.address, callee, dict(regs)))
            else:
                f.indirect = True
            for r in ("r0", "r1", "r2", "r3", "r12", "lr"):
                regs.pop(r, None)
        elif base == "b" and ops and ops[-1].type == cs_arm.ARM_OP_IMM:
            target = ops[-1].imm & ~1
            if not (start <= target < end) and target in names_at:
                f.calls.add(names_at[target])         # chamada em cauda
        elif base == "bx" and ops and rname(ops[0].reg) != "lr":
            f.indirect = True
        elif base in ("ldr",) and ops and rname(ops[0].reg) == "pc":
            f.indirect = True                          # tabela de saltos / ponteiro

        try:
            _, written = insn.regs_access()
        except Exception:
            written = []
        for r in written:
            regs.pop(rname(r), None)
        if new is not None:
            regs[new[0]] = new[1]
    return f


# ── Tarefas do RTOS ──────────────────────────────────────────────────────

def _tasks(image: FirmwareImage, funcs: dict[str, _Func], imem: ImageMemory) -> list[Task]:
    out: list[Task] = []
    for f in funcs.values():
        for pc, api, regs in f.task_calls:
            freg, sreg, unit = _TASK_API[api]
            func_addr = regs.get(freg)
            stack: int | None = None
            tname = ""
            if api == "osThreadNew":
                attr = regs.get("r2")
                if attr:
                    raw = imem.u32(attr + 20)
                    stack = raw or None
                    na = imem.u32(attr)
                    tname = (imem.cstring(na) or "") if na else ""
            elif api == "osThreadCreate":
                d = regs.get("r0")
                if d:
                    func_addr = imem.u32(d + 4)
                    raw = imem.u32(d + 16)
                    stack = raw * 4 if raw else None
                    na = imem.u32(d)
                    tname = (imem.cstring(na) or "") if na else ""
            else:
                raw = regs.get(sreg)
                stack = raw * unit if raw else None
                na = regs.get("r1")
                tname = (imem.cstring(na) or "") if na else ""
            fn = image.function_at(func_addr & ~1) if func_addr else None
            func = fn[0] if fn and fn[1] == 0 else ""
            out.append(Task(tname or func or "?", func, stack, api, image.where(pc)))
    return out


# ── Grafo de chamadas ────────────────────────────────────────────────────

def _sccs(graph: dict[str, set[str]]) -> list[set[str]]:
    """Componentes fortemente conexos (Tarjan, iterativo) com ciclo (recursão)."""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on: set[str] = set()
    stack: list[str] = []
    out: list[set[str]] = []
    counter = 0
    for root in graph:
        if root in index:
            continue
        work: list[tuple[str, Any]] = [(root, iter(sorted(graph.get(root, ()))))]
        index[root] = low[root] = counter
        counter += 1
        stack.append(root)
        on.add(root)
        while work:
            v, it = work[-1]
            advanced = False
            for w in it:
                if w not in graph:
                    continue
                if w not in index:
                    index[w] = low[w] = counter
                    counter += 1
                    stack.append(w)
                    on.add(w)
                    work.append((w, iter(sorted(graph.get(w, ())))))
                    advanced = True
                    break
                if w in on:
                    low[v] = min(low[v], index[w])
            if advanced:
                continue
            work.pop()
            if work:
                low[work[-1][0]] = min(low[work[-1][0]], low[v])
            if low[v] == index[v]:
                comp = set()
                while True:
                    w = stack.pop()
                    on.discard(w)
                    comp.add(w)
                    if w == v:
                        break
                if len(comp) > 1 or v in graph.get(v, ()):
                    out.append(comp)
    return out


def _worst(funcs: dict[str, _Func], root: str, cyc: dict[str, int], depth: int = 0
           ) -> tuple[int, list[str], bool]:
    """Pior caso de pilha a partir de `root`: (bytes, caminho, limite inferior?)."""
    memo: dict[str, tuple[int, list[str], bool]] = {}

    def visit(name: str, active: frozenset[str]) -> tuple[int, list[str], bool]:
        if name in memo:
            return memo[name]
        f = funcs.get(name)
        if f is None:
            return 0, [name], False
        best, path = 0, []
        lower = f.indirect or f.dynamic or (name in cyc and depth <= 0)
        extra = f.frame * (depth - 1) if name in cyc and depth > 1 else 0
        for c in sorted(f.calls):
            if c in active or (c in cyc and cyc.get(c) == cyc.get(name)):
                lower = lower or depth <= 0
                continue
            n, p, low = visit(c, active | {c})
            lower = lower or low
            if n > best:
                best, path = n, p
        res = (f.frame + extra + best,
               [name if not extra else f"{name} x{depth}", *path], lower)
        memo[name] = res
        return res

    return visit(root, frozenset({root}))


def _reach(funcs: dict[str, _Func], roots: dict[str, set[str]]) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for ctx, starts in roots.items():
        seen: set[str] = set()
        todo = list(starts)
        while todo:
            n = todo.pop()
            if n in seen:
                continue
            seen.add(n)
            if n in funcs:
                todo += funcs[n].calls
        out[ctx] = seen
    return out


# ── Memória ──────────────────────────────────────────────────────────────

def _writable(image: FirmwareImage) -> list[tuple[int, int]]:
    out = []
    for sec in image._elf.iter_sections():
        if sec["sh_flags"] & 0x1 and sec["sh_flags"] & 0x2 and sec["sh_size"]:
            out.append((sec["sh_addr"], sec["sh_addr"] + sec["sh_size"]))
    return out


def _memory_map(image: FirmwareImage, stack_bottom: int | None
                ) -> tuple[list[list[Any]], list[list[Any]], list[Item]]:
    ram = _writable(image)
    vars_ = sorted((v.address, v.ctype.size or 0, k, v) for k, v in image.variables.items()
                   if any(a <= v.address < b for a, b in ram))
    neighbors: list[list[Any]] = []
    for i, (addr, size, key, v) in enumerate(vars_):
        if v.ctype.kind != "array":
            continue
        nxt = vars_[i + 1] if i + 1 < len(vars_) else None
        end = addr + size
        label = f"{key} ({v.type_name.replace('volatile volatile', 'volatile')})"
        if nxt is not None:
            neighbors.append([label, f"0x{end:08X}", nxt[2], nxt[0] - end])
        elif stack_bottom is not None:
            neighbors.append([label, f"0x{end:08X}", "(pilha)", stack_bottom - end])
    items: list[Item] = []
    if stack_bottom is not None and vars_:
        last = max(vars_, key=lambda r: r[0] + r[1])
        if last[0] + last[1] <= stack_bottom:
            gap = stack_bottom - (last[0] + last[1])
            items.append(Item("memoria", "info", "Variável logo abaixo da pilha",
                              f"{last[2]} termina {gap} byte(s) antes do fundo da pilha: um "
                              "estouro de pilha a corrompe primeiro (vigie-a com o bloco de "
                              "guarda de pilha).", [image.where(last[0])]))

    padding: list[list[Any]] = []
    seen: set[str] = set()

    def walk(ct: Any) -> None:
        if ct is None:
            return
        if ct.kind == "array":
            walk(ct.target)
            return
        if ct.kind not in ("struct", "union") or ct.name in seen:
            return
        seen.add(ct.name)
        if ct.kind == "struct":
            holes, cur, misaligned = [], 0, []
            for m in sorted(ct.members, key=lambda m: m.offset):
                if m.bit_size is not None:
                    cur = max(cur, m.offset + (m.ctype.size or 0))
                    continue
                if m.offset > cur:
                    holes.append(f"{m.offset - cur} antes de .{m.name}")
                msize = m.ctype.size or 0
                if m.ctype.is_scalar and msize in (2, 4, 8) and m.offset % min(msize, 4):
                    misaligned.append(f".{m.name} em +{m.offset}")
                cur = max(cur, m.offset + msize)
                walk(m.ctype)
            if ct.size > cur:
                holes.append(f"{ct.size - cur} no fim")
            total = sum(int(h.split()[0]) for h in holes)
            if total or misaligned:
                padding.append([ct.name, ct.size, total, "; ".join(holes + [
                    f"desalinhado: {x}" for x in misaligned])])
        for m in ct.members:
            walk(m.ctype)

    for _, _, _, v in vars_:
        walk(v.ctype)
    for row in padding:
        if "desalinhado" in row[3]:
            items.append(Item("memoria", "baixa", f"Membro desalinhado em {row[0]}",
                              "struct empacotada (packed): acesso mais lento no M3/M4/M7 e "
                              "falha (HardFault) no Cortex-M0/M0+ ou com LDRD/LDM.", [row[3]]))
    return neighbors, padding, items


# ── Análise ──────────────────────────────────────────────────────────────

def audit(image: FirmwareImage, stack_size: int = 0,
          error_types: tuple[str, ...] = ERROR_TYPES,
          ignore: set[str] | None = None, recursion_depth: int = 0) -> AuditReport:
    """Roda todas as verificações. `stack_size` (bytes) substitui o tamanho do linker;
    `error_types` são os tipos de retorno que indicam erro; `ignore`, nomes de funções e
    variáveis a não apontar; `recursion_depth`, a profundidade máxima conhecida das
    recursões (0 = desconhecida: conta um nível e marca o resultado como limite inferior)."""
    from core.firmware.stack import stack_region

    ignore = ignore or set()

    md = _disassembler()
    imem = ImageMemory(image)
    names_at = {s: n for s, _, n in image.functions()}
    ret_types = image.return_types()
    funcs: dict[str, _Func] = {}
    for start, end, name in image.functions():
        if name not in funcs:
            funcs[name] = _scan(md, imem, start, end, name, names_at, ret_types,
                                tuple(error_types))
    # apelidos (mesmo endereço, nomes diferentes): o grafo usa o nome de names_at
    limits: list[str] = []
    items: list[Item] = []
    fpu = any(f.fpu for f in funcs.values())
    rtos = any(_SCHEDULER.match(n) for n in funcs)

    # contextos: vetores + tarefas
    roots: dict[str, set[str]] = defaultdict(set)
    isr_ctx: set[str] = set()
    for v in vector_table(image):
        if v.number == 1:
            roots[THREAD].add(v.handler)
        else:
            roots[v.handler].add(v.handler)
            isr_ctx.add(v.handler)
    if not roots and "main" in funcs:
        roots[THREAD].add("main")
        limits.append("tabela de vetores não encontrada: só o principal (main) foi analisado")
    tasks = _tasks(image, funcs, imem)
    for t in tasks:
        if t.func:
            roots[f"tarefa {t.name}"].add(t.func)
        else:
            limits.append(f"{t.api} em {t.where}: função da tarefa não resolvida")
    reach = _reach(funcs, roots)

    def ctxs_of(fname: str) -> list[str]:
        return sorted(c for c, fs in reach.items() if fname in fs)

    # ── pilha ──
    cycles = _sccs({n: f.calls for n, f in funcs.items()})
    cyc = {n: i for i, comp in enumerate(cycles) for n in comp}
    for comp in cycles:
        names = sorted(comp)
        frame = sum(funcs[n].frame for n in names if n in funcs)
        items.append(Item("pilha", "média", "Recursão",
                          f"{' → '.join(names)} chama a si mesma: cada nível gasta {frame} "
                          "bytes de pilha e o pior caso depende da profundidade. Limite a "
                          "profundidade ou troque por laço (MISRA C 17.2).",
                          [image.where(funcs[n].start) for n in names if n in funcs][:3]))
    indirect = sorted(n for n, f in funcs.items() if f.indirect and not n.startswith("__"))
    if indirect:
        limits.append("chamadas indiretas (ponteiro de função) não seguidas em: "
                      + ", ".join(indirect[:10]) + (" …" if len(indirect) > 10 else ""))
    dyn = sorted(n for n, f in funcs.items() if f.dynamic)
    if dyn:
        items.append(Item("pilha", "baixa", "Pilha de tamanho variável (alloca/VLA)",
                          "o quadro depende de um valor calculado em execução: o pior caso "
                          "não é conhecido estaticamente.",
                          [image.where(funcs[n].start) for n in dyn[:4]]))

    uses: list[StackUse] = []
    exc = EXC_FRAME_FPU if fpu else EXC_FRAME
    isr_uses = []
    for ctx in sorted(isr_ctx):
        n, path, low = _worst(funcs, ctx, cyc, recursion_depth)
        isr_uses.append(StackUse(ctx, n + exc, path, low, note=f"+{exc} B do empilhamento"))
    main_n, main_path, main_low = (_worst(funcs, next(iter(roots[THREAD])), cyc,
                                          recursion_depth)
                                   if roots.get(THREAD) else (0, [], False))
    try:
        region = stack_region(image, stack_size)
        avail: int | None = region.size
        bottom: int | None = region.bottom
        origin = region.origin
    except ValueError as exc_:
        avail, bottom, origin = None, None, str(exc_)
        limits.append(f"tamanho da pilha principal desconhecido: {exc_}")
    isr_sum = sum(u.need for u in isr_uses)
    isr_max = max((u.need for u in isr_uses), default=0)
    if rtos:
        need = max(main_n, isr_sum)
        note = ("RTOS: depois do escalonador a pilha principal (MSP) só atende interrupções; "
                f"maior entre o main antes do escalonador ({main_n} B) e a soma das "
                f"interrupções aninhadas ({isr_sum} B)")
    else:
        need = main_n + isr_sum
        note = (f"principal {main_n} B + interrupções aninhadas {isr_sum} B (pior caso: todas "
                f"com prioridades diferentes; sem aninhamento seria {main_n + isr_max} B)")
    uses.append(StackUse("pilha principal (MSP)", need, main_path,
                         main_low or any(u.lower_bound for u in isr_uses), avail,
                         f"{note}; tamanho: {origin}"))
    uses.append(StackUse(THREAD, main_n, main_path, main_low))
    uses += isr_uses
    if avail is not None:
        frac = need / avail if avail else 9.9
        sev = "alta" if frac > 1 else "média" if frac > 0.8 else ""
        if sev:
            items.append(Item("pilha", sev, "Pilha principal no limite",
                              f"pior caso estimado {need} B para {avail} B disponíveis "
                              f"({100 * frac:.0f}%). {note}.",
                              [" → ".join(main_path[:8])]))
    sw = TASK_SWITCH_FPU if fpu else TASK_SWITCH
    for t in tasks:
        if not t.func:
            continue
        n, path, low = _worst(funcs, t.func, cyc, recursion_depth)
        u = StackUse(f"tarefa {t.name}", n + sw, path, low, t.stack,
                     f"+{sw} B da troca de contexto; criada por {t.api} em {t.where}")
        uses.append(u)
        if t.stack:
            frac = u.need / t.stack
            sev = "alta" if frac > 1 else "média" if frac > 0.8 else ""
            if sev:
                items.append(Item("pilha", sev, f"Pilha da tarefa {t.name} no limite",
                                  f"pior caso estimado {u.need} B para {t.stack} B alocados "
                                  f"({100 * frac:.0f}%).", [" → ".join(path[:8])]))

    # ── chamadas proibidas em interrupção ──
    for ctx in sorted(isr_ctx):
        for fname in sorted(reach.get(ctx, ())):
            f = funcs.get(fname)
            if f is None:
                continue
            for pc, callee, _ in f.call_sites:
                if callee in ignore:
                    continue
                sev, why = "", ""
                if _BLOCKING.match(callee):
                    sev, why = "alta", ("bloqueia/espera dentro da interrupção (HAL_Delay depende "
                                        "do SysTick; no RTOS use a versão FromISR)")
                elif _ALLOC.match(callee):
                    sev, why = "alta", "alocação dinâmica em interrupção (não reentrante, tempo "\
                                       "imprevisível)"
                elif _NOT_REENTRANT.match(callee):
                    sev, why = "média", "função de biblioteca não reentrante em interrupção"
                elif _HAL_POLLING.match(callee):
                    sev, why = "média", "operação HAL por varredura (com timeout) dentro da "\
                                        "interrupção: prende a CPU"
                if sev:
                    items.append(Item("isr", sev, f"{callee} em interrupção ({ctx})", why,
                                      [image.where(pc)]))

    # ── watchdog ──
    feeders: list[tuple[str, int, str]] = []
    for f in funcs.values():
        for pc, callee, _ in f.call_sites:
            if _WDT_FUNC.match(callee):
                feeders.append((f.name, pc, callee))
        for pc, val, _addr in f.const_stores:
            if val == IWDG_KEY_RELOAD:
                feeders.append((f.name, pc, "IWDG_KR = 0xAAAA"))
    for fname, pc, how in feeders:
        if _WDT_FUNC.match(fname):
            continue                                   # a própria função de alimentar
        ctxs = ctxs_of(fname)
        bad = [c for c in ctxs if c in isr_ctx]
        if bad:
            items.append(Item("watchdog", "alta", "Watchdog alimentado em interrupção",
                              f"{how} em {fname}, alcançada por {', '.join(bad)}: a interrupção "
                              "continua alimentando o watchdog mesmo com o laço principal ou "
                              "uma tarefa travados. Alimente no laço principal (ou numa tarefa "
                              "de supervisão que confira as demais).", [image.where(pc)]))
    if not feeders:
        items.append(Item("watchdog", "info", "Nenhuma alimentação de watchdog encontrada",
                          "se o watchdog estiver ligado (option bytes/hardware), o firmware "
                          "reinicia; se não estiver, travamentos não são recuperados.", []))

    # ── ponto flutuante ──
    soft_s = {s for s, _, n in image.functions() if _SOFT_SINGLE.match(n)}
    soft_d = {s for s, _, n in image.functions() if _SOFT_DOUBLE.match(n)}
    soft_names_s = {names_at[a] for a in soft_s}
    soft_names_d = {names_at[a] for a in soft_d}
    users_s: dict[str, int] = {}
    users_d: dict[str, int] = {}
    for f in funcs.values():
        if f.name.startswith("__"):
            continue
        for pc, callee, _ in f.call_sites:
            if callee in soft_names_d:
                users_d.setdefault(f.name, pc)
            elif callee in soft_names_s:
                users_s.setdefault(f.name, pc)
    if users_d and fpu:
        items.append(Item("float", "média", "double emulado por software numa FPU de precisão "
                          "simples", "a FPU (fpv4-sp/fpv5-sp) só faz float: cada operação em "
                          "double vira chamada de biblioteca (dezenas de vezes mais lenta). Use "
                          "float e constantes com sufixo f (1.5f), ou -fsingle-precision-constant.",
                          [image.where(pc) for pc in list(users_d.values())[:4]]))
    if (users_s or users_d) and not fpu:
        items.append(Item("float", "baixa", "Ponto flutuante por software (sem FPU)",
                          "o binário não usa instruções de FPU: float/double são emulados. Se a "
                          "MCU tem FPU (M4F/M7/M33), compile com -mfpu=... -mfloat-abi=hard.",
                          [image.where(pc) for pc in list({**users_s, **users_d}.values())[:4]]))
    for ctx in sorted(isr_ctx):
        hit = sorted((set(users_s) | set(users_d)) & reach.get(ctx, set()))
        if hit:
            items.append(Item("float", "média" if not fpu or users_d else "baixa",
                              f"Ponto flutuante em interrupção ({ctx})",
                              "emulado por software" if not fpu else
                              "com FPU: aumenta o empilhamento da exceção (lazy stacking)",
                              [image.where(funcs[h].start) for h in hit[:3]]))

    # ── alocação dinâmica ──
    alloc_users = sorted({f.name for f in funcs.values() if not _ALLOC.match(f.name)
                          and not f.name.startswith("_")
                          for _, c, _ in f.call_sites if _ALLOC.match(c)})
    if alloc_users:
        items.append(Item("heap", "baixa", "Alocação dinâmica em uso",
                          "malloc/new/pvPortMalloc depois da inicialização arrisca vazamento e "
                          "fragmentação: acompanhe com o bloco de monitor de heap.",
                          [f"{u} ({', '.join(ctxs_of(u)) or 'sem contexto'})"
                           for u in alloc_users[:6]]))

    # ── retorno de erro ignorado ──
    ignored: dict[str, list[int]] = defaultdict(list)
    for f in funcs.values():
        for pc, callee, used in f.call_sites:
            if used is False and callee not in ignore:
                ignored[callee].append(pc)
    for callee, pcs in sorted(ignored.items()):
        items.append(Item("retorno", "média", f"Retorno de {callee} ignorado",
                          f"{ret_types.get(callee, '?')} descartado em {len(pcs)} chamada(s): "
                          "falha de I2C/SPI/UART/flash passa despercebida. Trate o erro "
                          "(repetir, sinalizar, ir para estado seguro).",
                          [image.where(pc) for pc in pcs[:4]]))
    if not ret_types:
        limits.append(".elf sem DWARF: tipos de retorno desconhecidos (retorno ignorado não "
                      "verificado)")

    # ── reentrância ──
    try:
        races = analyze_races(image, ignore)
        acc = races.accesses
    except Exception as exc_:
        acc = []
        limits.append(f"acessos a variáveis não analisados: {exc_}")
    writes: dict[str, set[str]] = defaultdict(set)
    for a in acc:
        if a.rw == "escrita" and not a.protected and not a.atomic and a.var not in ignore:
            writes[a.func].add(a.var)
    roots_all = {h for s in roots.values() for h in s}
    for fname, vs in sorted(writes.items()):
        if fname in roots_all or (fname in funcs and is_library(image, funcs[fname].start)):
            continue
        ctxs = ctxs_of(fname)
        if len(ctxs) < 2:
            continue
        preempt = THREAD in ctxs or any(c.startswith("tarefa ") for c in ctxs)
        items.append(Item("reentrancia", "média" if preempt else "baixa",
                          f"{fname} não é reentrante",
                          f"chamada por {', '.join(ctxs)} e escreve {', '.join(sorted(vs))} "
                          "sem proteção: uma chamada interrompida no meio pela outra corrompe "
                          "o estado." + ("" if preempt else " Entre interrupções, só se uma "
                                         "puder interromper a outra (prioridades)."),
                          [image.where(funcs[fname].start)]))

    neighbors, padding, mem_items = _memory_map(image, bottom)
    items += mem_items
    items.sort(key=lambda i: (RANK[i.severity], i.check, i.title))
    frames = {n: f.frame for n, f in funcs.items()}
    refs = [(f.name, pc, a) for f in funcs.values() for pc, a in f.periph_refs]
    return AuditReport(items, uses, tasks, frames, reach, neighbors, padding, limits, rtos, fpu,
                       len(funcs), refs)


def find_tasks(image: FirmwareImage) -> list[Task]:
    """Tarefas criadas no código (xTaskCreate, osThreadNew…) com função e pilha."""
    md = _disassembler()
    imem = ImageMemory(image)
    names_at = {s: n for s, _, n in image.functions()}
    ret_types = image.return_types()
    funcs: dict[str, _Func] = {}
    for start, end, name in image.functions():
        if name not in funcs:
            funcs[name] = _scan(md, imem, start, end, name, names_at, ret_types)
    return _tasks(image, funcs, imem)


def task_roots(image: FirmwareImage) -> dict[str, set[str]]:
    """Contexto de cada tarefa ("tarefa <nome>") -> função de entrada, para static_races."""
    return {f"tarefa {t.name}": {t.func} for t in find_tasks(image) if t.func}
