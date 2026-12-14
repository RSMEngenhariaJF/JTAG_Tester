"""Leitor do FreeRTOS: monta TCBs, listas e mutexes na memória simulada do rtos_demo.elf."""

from __future__ import annotations

from pathlib import Path

import pytest

from core.firmware.elf import FirmwareImage
from core.firmware.rtos import STACK_FILL, FreeRtos, WaitTracker, deadlocks
from sim.firmware_target import FirmwareTarget

ROOT = Path(__file__).resolve().parents[2]
ELF = str(ROOT / "firmware_demo" / "rtos" / "rtos_demo.elf")


@pytest.fixture(scope="module")
def image() -> FirmwareImage:
    return FirmwareImage(ELF)


class Kernel:
    """Estado mínimo do kernel montado à mão (mesmos offsets que o DWARF dá)."""

    def __init__(self, image: FirmwareImage) -> None:
        self.img, self.t = image, FirmwareTarget(image)
        self.r = FreeRtos(image)
        self.heap = image.variable("ucHeap").address
        self.next = self.heap
        for addr, _ in self.r.lists:                   # vListInitialise
            end = addr + self.r.o_end_item
            self.t.write_mem32(addr + self.r.o_count, 0)
            self.t.write_mem32(end, 0xFFFFFFFF)
            self.t.write_mem32(end + 4, end)
            self.t.write_mem32(end + 8, end)

    def alloc(self, n: int) -> int:
        a = self.next
        self.next += (n + 7) & ~7
        return a

    def _insert(self, list_addr: int, item: int, owner: int) -> None:
        end = list_addr + self.r.o_end_item
        last = self.t.read_mem32(end + 8)
        self.t.write_mem32(item + self.r.o_next, end)
        self.t.write_mem32(item + 8, last)
        self.t.write_mem32(last + 4, item)
        self.t.write_mem32(end + 8, item)
        self.t.write_mem32(item + self.r.o_owner, owner)
        self.t.write_mem32(item + self.r.o_container, list_addr)
        n = self.t.read_mem32(list_addr + self.r.o_count)
        self.t.write_mem32(list_addr + self.r.o_count, n + 1)

    def task(self, name: str, prio: int, lista: str = "pronta", stack_words: int = 64,
             used: int = 64, base: int | None = None, held: int = 0) -> int:
        r, t = self.r, self.t
        tcb = self.alloc(r.tcb.size)
        stack = self.alloc(stack_words * 4)
        for i in range(stack_words):
            t.write_mem32(stack + 4 * i, STACK_FILL)
        top = stack + stack_words * 4
        for a in range(top - used, top, 4):
            t.write_mem32(a, 0x12345678)
        t._put_bytes(tcb + r.o_name, name.encode()[:11] + b"\0")
        t.write_mem32(tcb + r.o_prio, prio)
        t.write_mem32(tcb + r.o_base, prio if base is None else base)
        t.write_mem32(tcb + r.o_held, held)
        t.write_mem32(tcb + r.o_stack, stack)
        t.write_mem32(tcb + r.o_end, top - 4)
        t.write_mem32(tcb + r.o_top, top - used)
        if lista == "pronta":
            addr = r.lists[prio][0]
        else:
            addr = self.img.variable({"atrasada": "xDelayedTaskList1",
                                      "suspensa": "xSuspendedTaskList"}[lista]).address
        self._insert(addr, tcb + r.o_state, tcb)
        return tcb

    def waits(self, tcb: int, handle_var: str, send: bool = False) -> None:
        q = self.t.read_mem32(self.img.variable(handle_var).address)
        off = self.r.o_wait_tx if send else self.r.o_wait_rx
        self._insert(q + off, tcb + self.r.o_event, tcb)

    def queue(self, handle_var: str, reg_name: str | None, kind: int, holder: int = 0,
              slot: int = 0) -> int:
        r, t = self.r, self.t
        q = self.alloc(r.queue.size)
        for off in (r.o_wait_rx, r.o_wait_tx):
            end = q + off + r.o_end_item
            t.write_mem32(end + 4, end)
            t.write_mem32(end + 8, end)
        t.write_mem32(q + r.o_head, 0 if kind in (1, 4) else q + 80)
        t.write_mem32(q + r.o_holder, holder)
        t.write_mem32(q + r.o_qtype, kind)
        t.write_mem32(self.img.variable(handle_var).address, q)
        if reg_name:
            s = self.alloc(16)
            t._put_bytes(s, reg_name.encode() + b"\0")
            item = r.registry.ctype.target
            base = r.registry.address + slot * item.size
            t.write_mem32(base + item.member("pcQueueName").offset, s)
            t.write_mem32(base + item.member("xHandle").offset, q)
        return q

    def running(self, tcb: int) -> None:
        self.t.write_mem32(self.r.cur_addr, tcb)


def test_offsets_do_dwarf(image):
    r = FreeRtos(image)
    assert (r.o_state, r.o_event, r.o_prio, r.o_stack, r.o_name) == (4, 24, 44, 48, 52)
    assert (r.o_wait_tx, r.o_wait_rx, r.o_qtype, r.o_holder) == (16, 36, 76, 8)
    assert not r.smp and r.cores == 1
    assert {"s_mutex_a", "s_mutex_b", "s_trava"} <= set(r.handle_vars)


def test_sem_freertos_recusa():
    with pytest.raises(ValueError):
        FreeRtos(FirmwareImage(str(ROOT / "firmware_demo" / "demo.elf")))


def test_tarefas_estado_e_pilha(image):
    k = Kernel(image)
    sensor = k.task("sensor", 2, used=200)
    k.task("idle", 0, used=40)
    k.task("alta", 3, lista="atrasada", used=100)
    k.running(sensor)
    snap = k.r.snapshot(k.t, watermark=True)
    nomes = [t.name for t in snap.tasks]
    assert nomes == ["alta", "sensor", "idle"]          # por prioridade
    by = {t.name: t for t in snap.tasks}
    assert by["sensor"].state == "rodando" and by["sensor"].running
    assert by["alta"].state == "bloqueada (prazo)"
    assert by["idle"].state == "pronta p0"
    assert by["sensor"].stack_size == 256
    assert by["sensor"].free_min == 256 - 200
    assert by["sensor"].used_pct == pytest.approx(200 / 256 * 100)


def test_deadlock_por_ciclo_de_mutex(image):
    k = Kernel(image)
    sensor = k.task("sensor", 2, lista="suspensa", held=1)
    comms = k.task("comms", 2, lista="suspensa", held=1)
    k.queue("s_mutex_a", "mutex_a", 1, holder=sensor, slot=0)
    k.queue("s_mutex_b", "mutex_b", 1, holder=comms, slot=1)
    k.waits(sensor, "s_mutex_b")
    k.waits(comms, "s_mutex_a")
    idle = k.task("idle", 0)
    k.running(idle)
    snap = k.r.snapshot(k.t)
    by = {t.name: t for t in snap.tasks}
    assert by["sensor"].state == "bloqueada (sem prazo)"
    assert snap.objects[by["sensor"].waits_on].name == "mutex_b"
    assert snap.objects[by["comms"].waits_on].kind == "mutex"
    ciclos = deadlocks(snap)
    assert len(ciclos) == 1
    assert sorted(t.name for t in ciclos[0]) == ["comms", "sensor"]


def test_sem_deadlock_quando_dono_roda(image):
    k = Kernel(image)
    sensor = k.task("sensor", 2, held=1)
    comms = k.task("comms", 2, lista="suspensa")
    k.queue("s_mutex_a", "mutex_a", 1, holder=sensor)
    k.waits(comms, "s_mutex_a")
    k.running(sensor)
    assert deadlocks(k.r.snapshot(k.t)) == []


def test_inversao_semaforo_binario(image):
    """Alta espera a trava (semáforo binário: sem herança) enquanto media roda."""
    k = Kernel(image)
    baixa = k.task("baixa", 1)
    media = k.task("media", 2)
    alta = k.task("alta", 3, lista="suspensa")
    k.queue("s_trava", "trava", 3, slot=2)
    k.waits(alta, "s_trava")
    k.running(baixa)
    snap = k.r.snapshot(k.t)
    w = WaitTracker(k.r, snap)
    w.sample(k.t, 0.0)
    k.running(media)
    w.sample(k.t, 0.030)
    w.sample(k.t, 0.060)
    st = w.stats[("alta", "trava")]
    assert st.kind == "semáforo binário"
    assert st.max_s == pytest.approx(0.060)
    assert st.lower_running == {"baixa", "media"}
    # a alta é liberada: fecha a espera
    k.t.write_mem32(alta + k.r.o_event + k.r.o_container, 0)
    w.sample(k.t, 0.070)
    assert st.count == 1 and st.max_s == pytest.approx(0.070)


def _bloco():
    from tests_builtin.loader import PluginLoader
    lib = ROOT / "TESTES_PLATAFORMA" / "FIRMWARE" / "rtos_freertos.py"
    return next(c for c in PluginLoader.load_classes(lib) if c.__name__ == "FirmwareRtosFreertos")


def test_bloco_deadlock_pilha_inversao(image):
    from types import SimpleNamespace

    from tests_builtin.base import TestStatus

    k = Kernel(image)
    sensor = k.task("sensor", 2, lista="suspensa", held=1, used=120)
    comms = k.task("comms", 2, lista="suspensa", held=1)
    k.queue("s_mutex_a", "mutex_a", 1, holder=sensor, slot=0)
    k.queue("s_mutex_b", "mutex_b", 1, holder=comms, slot=1)
    k.waits(sensor, "s_mutex_b")
    k.waits(comms, "s_mutex_a")
    estouro = k.task("estouro", 1, stack_words=32, used=124)        # 124/128 B = 97%
    alta = k.task("alta", 3, lista="suspensa")
    k.queue("s_trava", "trava", 3, slot=2)
    k.waits(alta, "s_trava")
    k.running(estouro)
    cfg = {"elf": ELF, "tempo_s": 0.1, "intervalo_s": 0.01}
    r = _bloco()().configure(cfg).run(SimpleNamespace(mem=k.t))
    assert r.status is TestStatus.FAIL, r.message
    assert r.message.startswith("DEADLOCK — ")
    m = r.measurements
    assert m.get("fw_rtos_deadlocks").value == 1
    assert m.get("fw_rtos_pilha_estouro").value == pytest.approx(124 / 128 * 100)
    assert m.get("fw_rtos_inversao_ms").value > 50
    titulos = [t["titulo"] for t in r.details["tabelas"]]
    assert titulos[:2] == ["Tarefas", "Objetos de sincronização"] and "Deadlock" in titulos


def test_bloco_pula_sem_freertos():
    from types import SimpleNamespace

    from tests_builtin.base import TestStatus

    demo = str(ROOT / "firmware_demo" / "demo.elf")
    tgt = FirmwareTarget(FirmwareImage(demo))
    r = _bloco()().configure({"elf": demo, "tempo_s": 0.1}).run(SimpleNamespace(mem=tgt))
    assert r.status is TestStatus.SKIP
