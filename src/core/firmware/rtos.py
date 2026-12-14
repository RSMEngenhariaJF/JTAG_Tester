"""FreeRTOS visto pela sonda: tarefas, pilhas, objetos de sincronização, deadlock, inversão.

Tudo sai da memória do alvo com o firmware rodando e dos tipos do DWARF (TCB_t,
List_t, Queue_t), sem mudar o firmware:

- tarefas: varre as listas do kernel (prontas por prioridade, atrasadas,
  suspensas, pendentes); nome, prioridade (atual e base, que mostra herança),
  estado e em que objeto espera (xEventListItem dentro de um Queue_t);
- pilha de cada tarefa: marca d'água (bytes 0xA5 intactos a partir de pxStack;
  o kernel pinta a pilha quando uxTaskGetStackHighWaterMark está habilitado);
- mutex: dono (u.xSemaphore.xMutexHolder); semáforo binário/fila não tem dono;
- deadlock: ciclo no grafo "tarefa espera mutex cujo dono espera ...";
- inversão: tarefa de prioridade alta esperando enquanto outra de prioridade
  menor roda (amostragem rápida de pxCurrentTCB e do objeto esperado).

Nomes dos objetos: registro de filas (vQueueAddToRegistry) ou variável global
que guarda o handle. Multinúcleo (ESP-IDF / FreeRTOS SMP): pxCurrentTCBs[];
escopo aberto, não validado. Ainda não validado em bancada.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from core.firmware.elf import CType, FirmwareImage
from core.firmware.memory import read_bytes, read_words

STACK_FILL = 0xA5A5A5A5
QUEUE_KIND = {0: "fila", 1: "mutex", 2: "semáforo contador", 3: "semáforo binário",
              4: "mutex recursivo"}
MAX_ITEMS = 64


def _member(ct: CType, *path: str) -> tuple[int, CType]:
    off = 0
    for name in path:
        m = ct.member(name)
        off += m.offset
        ct = m.ctype
    return off, ct


@dataclass
class RtosTask:
    tcb:       int
    name:      str
    priority:  int
    base_priority: int
    state:     str
    stack_lo:  int
    stack_hi:  int | None
    top:       int
    mutexes_held: int = 0
    waits_on:  int | None = None        # endereço do objeto (Queue_t)
    running:   bool = False
    stack_size: int | None = None
    free_min:  int | None = None        # marca d'água (bytes nunca usados)

    @property
    def used_pct(self) -> float | None:
        if not self.stack_size or self.free_min is None:
            return None
        return 100.0 * (self.stack_size - self.free_min) / self.stack_size


@dataclass
class SyncObject:
    addr:   int
    name:   str
    kind:   str
    holder: int | None = None           # TCB do dono (mutex)


@dataclass
class RtosSnapshot:
    tasks:   list[RtosTask]
    objects: dict[int, SyncObject] = field(default_factory=dict)
    current: list[int] = field(default_factory=list)

    def by_tcb(self) -> dict[int, RtosTask]:
        return {t.tcb: t for t in self.tasks}


class FreeRtos:
    """Leitor do estado do FreeRTOS. ValueError se o .elf não tiver FreeRTOS com DWARF."""

    def __init__(self, image: FirmwareImage) -> None:
        v = image.variables
        cur = v.get("pxCurrentTCB") or v.get("pxCurrentTCBs")
        if cur is None or "pxReadyTasksLists" not in v:
            raise ValueError("FreeRTOS não encontrado no .elf (pxCurrentTCB / "
                             "pxReadyTasksLists)")
        self.image = image
        self.smp = cur.ctype.kind == "array"
        self.cur_addr = cur.address
        self.cores = cur.ctype.dims[0] if self.smp and cur.ctype.dims else 1
        tcb_ptr = cur.ctype.target if self.smp else cur.ctype
        tcb = tcb_ptr.target if tcb_ptr is not None else None
        if tcb is None or not tcb.members:
            raise ValueError("tipo TCB_t sem membros no DWARF (compile com -g)")
        self.tcb = tcb
        li = tcb.member("xStateListItem").ctype
        self.o_state = tcb.member("xStateListItem").offset
        self.o_event = tcb.member("xEventListItem").offset
        self.o_next = li.member("pxNext").offset
        self.o_owner = li.member("pvOwner").offset
        self.o_container = li.member("pxContainer").offset
        self.o_prio = tcb.member("uxPriority").offset
        self.o_stack = tcb.member("pxStack").offset
        self.o_top = tcb.member("pxTopOfStack").offset
        name = tcb.member("pcTaskName")
        self.o_name, self.name_len = name.offset, name.ctype.size
        names = {m.name for m in tcb.members}
        self.o_base = tcb.member("uxBasePriority").offset if "uxBasePriority" in names else None
        self.o_held = tcb.member("uxMutexesHeld").offset if "uxMutexesHeld" in names else None
        self.o_end = tcb.member("pxEndOfStack").offset if "pxEndOfStack" in names else None
        rl = v["pxReadyTasksLists"]
        lst = rl.ctype.target
        if lst is None or not lst.members:
            raise ValueError("tipo List_t sem membros no DWARF (compile com -g)")
        self.o_count = lst.member("uxNumberOfItems").offset
        self.o_end_item = lst.member("xListEnd").offset
        n_prio = rl.ctype.dims[0] if rl.ctype.dims else 1
        self.lists: list[tuple[int, str]] = [(rl.address + i * lst.size, f"pronta p{i}")
                                             for i in range(n_prio)]
        for nm, label in (("xDelayedTaskList1", "bloqueada (prazo)"),
                          ("xDelayedTaskList2", "bloqueada (prazo)"),
                          ("xSuspendedTaskList", "suspensa"),
                          ("xPendingReadyList", "pronta (pendente)"),
                          ("xTasksWaitingTermination", "terminando")):
            if nm in v:
                self.lists.append((v[nm].address, label))
        self.list_size = lst.size
        self.kernel_lists = {a for a, _ in self.lists}
        # Queue_t (para saber em que objeto a tarefa espera)
        self.queue: CType | None = None
        reg = v.get("xQueueRegistry")
        self.registry = reg
        if reg is not None and reg.ctype.target is not None:
            h = reg.ctype.target.member("xHandle").ctype
            self.queue = h.target if h.kind == "pointer" else None
        if self.queue is not None and self.queue.members:
            q = self.queue
            self.o_wait_rx = q.member("xTasksWaitingToReceive").offset
            self.o_wait_tx = q.member("xTasksWaitingToSend").offset
            self.o_holder = _member(q, "u", "xSemaphore", "xMutexHolder")[0]
            qn = {m.name for m in q.members}
            self.o_qtype = q.member("ucQueueType").offset if "ucQueueType" in qn else None
            self.o_head = q.member("pcHead").offset
        # handles guardados em variáveis globais (nome do objeto)
        self.handle_vars = {k: x.address for k, x in v.items()
                            if x.ctype.kind == "pointer" and "Handle" in x.type_name}

    # ── leitura ──
    def _walk(self, mem: Any, list_addr: int) -> list[int]:
        end = list_addr + self.o_end_item
        out: list[int] = []
        item = mem.read_mem32(end + self.o_next)
        while item and item != end and len(out) < MAX_ITEMS:
            out.append(mem.read_mem32(item + self.o_owner))
            item = mem.read_mem32(item + self.o_next)
        return out

    def _name(self, mem: Any, tcb: int) -> str:
        raw = read_bytes(mem, tcb + self.o_name, self.name_len)
        return raw.split(b"\0", 1)[0].decode("latin-1", "replace") or f"0x{tcb:08X}"

    def current(self, mem: Any) -> list[int]:
        return [mem.read_mem32(self.cur_addr + 4 * i) for i in range(self.cores)]

    def waits_on(self, mem: Any, tcb: int, known: set[int] | None = None) -> int | None:
        """Objeto (Queue_t) em que a tarefa espera, ou None.

        xEventListItem.pxContainer aponta para xTasksWaitingToReceive ou
        xTasksWaitingToSend dentro do Queue_t; qual dos dois sai dos objetos
        conhecidos (nomes) ou, sem isso, do ucQueueType coerente.
        """
        c = int(mem.read_mem32(tcb + self.o_event + self.o_container))
        if not c or self.queue is None or c in self.kernel_lists:
            return None
        rx, tx = c - self.o_wait_rx, c - self.o_wait_tx
        if known:
            if rx in known:
                return rx
            if tx in known:
                return tx
        if self.o_qtype is not None:
            for q in (rx, tx):
                if mem.read_mem32(q + self.o_qtype) & 0xFF in QUEUE_KIND:
                    return q
        return rx

    def _object(self, mem: Any, addr: int, names: dict[int, str]) -> SyncObject:
        kind = "objeto"
        holder = None
        if self.queue is not None and self.o_qtype is not None:
            kind = QUEUE_KIND.get(mem.read_mem32(addr + self.o_qtype) & 0xFF, "objeto")
        elif self.queue is not None:
            kind = "mutex" if mem.read_mem32(addr + self.o_head) == 0 else "fila/semáforo"
        if kind.startswith("mutex"):
            holder = mem.read_mem32(addr + self.o_holder) or None
        return SyncObject(addr, names.get(addr, f"0x{addr:08X}"), kind, holder)

    def object_names(self, mem: Any) -> dict[int, str]:
        names: dict[int, str] = {}
        for var, addr in self.handle_vars.items():
            h = mem.read_mem32(addr)
            if h:
                names.setdefault(h, var)
        item = self.registry.ctype.target if self.registry is not None else None
        if self.registry is not None and self.registry.ctype.dims and item is not None:
            o_n = item.member("pcQueueName").offset
            o_h = item.member("xHandle").offset
            for i in range(self.registry.ctype.dims[0]):
                base = self.registry.address + i * item.size
                h, s = mem.read_mem32(base + o_h), mem.read_mem32(base + o_n)
                if h and s:
                    txt = read_bytes(mem, s, 16).split(b"\0", 1)[0].decode("latin-1", "replace")
                    names[h] = txt or names.get(h, "")
        return names

    def snapshot(self, mem: Any, stack_sizes: dict[str, int] | None = None,
                 watermark: bool = False) -> RtosSnapshot:
        cur = set(self.current(mem))
        seen: dict[int, str] = {}
        for addr, label in self.lists:
            for tcb in self._walk(mem, addr):
                seen.setdefault(tcb, label)
        names = self.object_names(mem)
        snap = RtosSnapshot([], {}, sorted(cur))
        for tcb, state in seen.items():
            if not tcb:
                continue
            w = self.waits_on(mem, tcb, set(names))
            if state == "suspensa" and w is not None:
                state = "bloqueada (sem prazo)"
            lo = mem.read_mem32(tcb + self.o_stack)
            hi = mem.read_mem32(tcb + self.o_end) if self.o_end is not None else None
            t = RtosTask(tcb, self._name(mem, tcb), mem.read_mem32(tcb + self.o_prio),
                         mem.read_mem32(tcb + self.o_base) if self.o_base is not None else -1,
                         "rodando" if tcb in cur else state, lo, hi,
                         mem.read_mem32(tcb + self.o_top),
                         mem.read_mem32(tcb + self.o_held) if self.o_held is not None else 0,
                         w, tcb in cur)
            if hi:
                t.stack_size = hi - lo + 4
            elif stack_sizes and t.name in stack_sizes:
                t.stack_size = stack_sizes[t.name]
            if watermark:
                t.free_min = self.watermark(mem, t)
            if w is not None and w not in snap.objects:
                snap.objects[w] = self._object(mem, w, names)
            snap.tasks.append(t)
        for addr in names:                       # objetos sem ninguém esperando
            if addr not in snap.objects and self.queue is not None:
                snap.objects[addr] = self._object(mem, addr, names)
        snap.tasks.sort(key=lambda t: (-t.priority, t.name))
        return snap

    def watermark(self, mem: Any, task: RtosTask) -> int:
        """Bytes nunca usados no fundo da pilha (pintados com 0xA5 pelo kernel)."""
        limit = task.stack_hi or task.top
        addr, free = task.stack_lo, 0
        while addr < limit:
            n = min(64, (limit - addr) // 4)
            if n <= 0:
                break
            for w in read_words(mem, addr, n):
                if w != STACK_FILL:
                    return free
                free += 4
            addr += 4 * n
        return free


def deadlocks(snap: RtosSnapshot) -> list[list[RtosTask]]:
    """Ciclos tarefa -> dono do mutex que ela espera -> ... (cada ciclo uma vez)."""
    by = snap.by_tcb()
    edge: dict[int, int] = {}
    for t in snap.tasks:
        obj = snap.objects.get(t.waits_on) if t.waits_on is not None else None
        if obj is not None and obj.holder and obj.holder in by:
            edge[t.tcb] = obj.holder
    cycles: list[list[RtosTask]] = []
    done: set[int] = set()
    for start in edge:
        path: list[int] = []
        node: int | None = start
        while node is not None and node not in path and node not in done:
            path.append(node)
            node = edge.get(node)
        if node is not None and node in path:
            cyc = path[path.index(node):]
            cycles.append([by[n] for n in cyc])
        done.update(path)
    return cycles


@dataclass
class WaitStat:
    task:     str
    priority: int
    obj:      str
    kind:     str
    max_s:    float = 0.0
    count:    int = 0
    lower_running: set[str] = field(default_factory=set)   # de prioridade menor, rodando


class WaitTracker:
    """Amostragem rápida: quanto cada tarefa espera em cada objeto e quem roda enquanto isso."""

    def __init__(self, rtos: FreeRtos, snap: RtosSnapshot) -> None:
        self.rtos = rtos
        self.tasks = {t.tcb: t for t in snap.tasks}
        self.objects = dict(snap.objects)
        self.names = {o.addr: o.name for o in snap.objects.values()}
        self.since: dict[int, tuple[int, float]] = {}
        self.stats: dict[tuple[str, str], WaitStat] = {}

    def sample(self, mem: Any, t: float) -> None:
        running = set(self.rtos.current(mem))
        for tcb, task in self.tasks.items():
            w = self.rtos.waits_on(mem, tcb, set(self.names))
            prev = self.since.get(tcb)
            if w is None:
                if prev is not None:
                    self._close(tcb, prev, t)
                    del self.since[tcb]
                continue
            if prev is None or prev[0] != w:
                if prev is not None:
                    self._close(tcb, prev, t)
                self.since[tcb] = (w, t)
                if w not in self.objects:
                    self.objects[w] = self.rtos._object(mem, w, self.names)
            st = self._stat(task, w)
            for r in running:
                rt = self.tasks.get(r)
                if rt is not None and rt.priority < task.priority:
                    st.lower_running.add(rt.name)
            st.max_s = max(st.max_s, t - self.since[tcb][1])

    def _stat(self, task: RtosTask, w: int) -> WaitStat:
        obj = self.objects.get(w)
        key = (task.name, obj.name if obj else f"0x{w:08X}")
        if key not in self.stats:
            self.stats[key] = WaitStat(task.name, task.priority, key[1],
                                       obj.kind if obj else "objeto")
        return self.stats[key]

    def _close(self, tcb: int, prev: tuple[int, float], t: float) -> None:
        st = self._stat(self.tasks[tcb], prev[0])
        st.count += 1
        st.max_s = max(st.max_s, t - prev[1])
