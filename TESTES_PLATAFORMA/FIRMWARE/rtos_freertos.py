"""Bloco — FreeRTOS pela sonda: tarefas, pilhas, deadlock e inversão de prioridade.

Com o firmware rodando, lê pelo .elf (DWARF) as listas do kernel e mostra cada
tarefa (prioridade atual e base, estado, em que objeto espera, pilha usada pela
marca d'água). Durante o período amostra quem roda e quem espera:

- deadlock: ciclo "tarefa espera mutex cujo dono espera ..." visto duas vezes
  seguidas (descarta leitura no meio de uma troca);
- inversão de prioridade: tarefa esperando mais que o limite enquanto rodam
  tarefas de prioridade menor (semáforo binário não herda prioridade; mutex herda,
  mas uma tarefa média ainda pode atrasar a dona);
- pilha: % usado de cada tarefa (bytes 0xA5 intactos; exige
  INCLUDE_uxTaskGetStackHighWaterMark ou configCHECK_FOR_STACK_OVERFLOW > 1).

Não muda o firmware. Precisa do .elf com -g (tipos TCB_t / Queue_t). Para nomes
dos mutexes/filas use vQueueAddToRegistry (configQUEUE_REGISTRY_SIZE > 0) ou
guarde os handles em variáveis globais. FreeRTOS SMP (ESP-IDF): escopo aberto,
não validado.
"""

import time

from core.analysis.metrics import Measurement, MeasurementSet
from core.firmware.blockkit import (
    ELF_HELP,
    ActionRunner,
    firmware_audit,
    load_firmware,
    parse_actions,
    table,
)
from core.firmware.elf import ElfError
from core.firmware.rtos import FreeRtos, WaitTracker, deadlocks
from tests_builtin.base import BuiltinTest, TestResult
from tests_builtin.params import Float, Text


def _stack_sizes(image) -> dict[str, int]:
    try:
        from core.firmware.audit_static import find_tasks
        return {t.name: t.stack for t in find_tasks(image) if t.stack}
    except Exception:                       # capstone ausente ou alvo não-ARM
        return {}


class FirmwareRtosFreertos(BuiltinTest):
    """Tarefas do FreeRTOS, pilhas, deadlock e inversão de prioridade, com o firmware rodando."""

    name        = "Firmware — RTOS (FreeRTOS): tarefas, deadlock e inversão"
    category    = "Firmware"
    description = ("Lê as tarefas do FreeRTOS pela sonda (estado, prioridade, pilha usada, "
                   "objeto esperado) e aponta deadlock entre mutexes, inversão de prioridade e "
                   "pilha perto do fim.")
    params = {
        "elf":           Text(".elf (opcional)", "", "vazio = .elf do projeto", help=ELF_HELP),
        "tempo_s":       Float("Duração", 5.0, minimum=0.1, maximum=86_400.0, unit="s"),
        "intervalo_s":   Float("Intervalo entre amostras", 0.005, minimum=0.0, maximum=10.0,
                               unit="s", help="0 = o mais rápido que a sonda permitir"),
        "pilha_max":     Float("Pilha usada máxima por tarefa", 90.0, minimum=1.0,
                               maximum=100.0, unit="%"),
        "espera_max_ms": Float("Espera máxima com prioridade menor rodando", 0.0, minimum=0.0,
                               maximum=1e9, unit="ms",
                               help="Inversão de prioridade; 0 = só relata, não reprova"),
        "acoes":         Text("Ações durante o teste", "", "g_bug_rtos = 2 @ 0.5 s; ..."),
    }

    def _run(self, pal) -> TestResult:
        p = self.p
        mem = pal.mem
        try:
            image = load_firmware(p.elf)
            acoes = ActionRunner(image, mem, parse_actions(p.acoes))
        except (ValueError, KeyError, ElfError) as exc:
            return self._fail(str(exc))
        self.audit["firmware"] = firmware_audit(image, mem)
        try:
            rtos = FreeRtos(image)
        except (ValueError, ElfError) as exc:
            return self._skip(str(exc))
        sizes = _stack_sizes(image)
        try:
            snap = rtos.snapshot(mem, sizes)
        except Exception as exc:
            return self._fail(f"leitura das listas do kernel falhou: {exc}")
        if not snap.tasks:
            return self._skip("nenhuma tarefa nas listas do kernel (o escalonador já começou?)")
        tracker = WaitTracker(rtos, snap)
        t0 = time.monotonic()
        n = 0
        while True:
            acoes.poll()
            t = time.monotonic() - t0
            try:
                tracker.sample(mem, t)
                n += 1
            except Exception:                   # lista mudando no meio da leitura
                pass
            if t >= p.tempo_s:
                break
            if p.intervalo_s:
                time.sleep(min(p.intervalo_s, max(p.tempo_s - t, 0.0)))
        acoes.finish()
        final = rtos.snapshot(mem, sizes, watermark=True)
        ciclos = deadlocks(final)
        if ciclos:                              # confirma: o ciclo continua
            time.sleep(0.05)
            again = {frozenset(t.tcb for t in c) for c in deadlocks(rtos.snapshot(mem, sizes))}
            ciclos = [c for c in ciclos if frozenset(t.tcb for t in c) in again]

        objs = final.objects
        linhas = []
        for tk in final.tasks:
            w = objs.get(tk.waits_on) if tk.waits_on is not None else None
            prio = str(tk.priority) + (f" (base {tk.base_priority})"
                                       if tk.base_priority >= 0
                                       and tk.base_priority != tk.priority else "")
            pct = tk.used_pct
            linhas.append([tk.name, prio, tk.state,
                           f"{w.name} ({w.kind})" if w else "—",
                           f"{tk.stack_size - tk.free_min} / {tk.stack_size} B ({pct:.0f}%)"
                           if pct is not None and tk.stack_size and tk.free_min is not None
                           else "—",
                           str(tk.mutexes_held)])
        tabelas = [table("Tarefas", ["Tarefa", "Prioridade", "Estado", "Espera",
                                     "Pilha usada (pico)", "Mutexes"], linhas,
                         [16, 14, 20, 22, 20, 8])]
        mutex_rows = []
        by = final.by_tcb()
        for o in objs.values():
            dono = by[o.holder].name if o.holder in by else ("—" if not o.holder
                                                              else f"0x{o.holder:08X}")
            esperando = ", ".join(t.name for t in final.tasks if t.waits_on == o.addr) or "—"
            mutex_rows.append([o.name, o.kind, dono, esperando])
        if mutex_rows:
            tabelas.append(table("Objetos de sincronização",
                                 ["Objeto", "Tipo", "Dono", "Esperando"], mutex_rows,
                                 [25, 20, 20, 35]))
        inv = [s for s in tracker.stats.values() if s.lower_running]
        inv.sort(key=lambda s: -s.max_s)
        if tracker.stats:
            tabelas.append(table(
                "Esperas observadas",
                ["Tarefa (prio)", "Objeto", "Maior espera", "Vezes",
                 "Prioridade menor rodando"],
                [[f"{s.task} ({s.priority})", f"{s.obj} ({s.kind})", f"{1000 * s.max_s:.1f} ms",
                  str(s.count), ", ".join(sorted(s.lower_running)) or "—"]
                 for s in sorted(tracker.stats.values(), key=lambda s: -s.max_s)],
                [18, 26, 14, 8, 34]))
        if ciclos:
            tabelas.append(table("Deadlock", ["Ciclo"], [[" → ".join(
                f"{t.name} espera {objs[t.waits_on].name}" for t in c
                if t.waits_on is not None) + " → …"] for c in ciclos], [100]))
        self.audit["tabelas"] = tabelas
        self.audit["passos"] = [
            ["1", "Kernel", "", f"{len(final.tasks)} tarefas, {len(objs)} objetos"
             + ("; SMP" if rtos.smp else ""), ""],
            ["2", "Amostragem", f"{p.tempo_s:g} s", f"{n} amostras", ""],
        ] + [[str(3 + i), "Ação", f"{t:.2f} s", f"{a.expr} = {a.value:g}", ""]
             for i, (t, a) in enumerate(acoes.done)]

        ms = MeasurementSet()
        ms.add(Measurement("fw_rtos_deadlocks", len(ciclos), "", limit_max=0,
                           description="ciclos de espera entre mutexes",
                           limit_source="deadlock nunca é aceitável"))
        pior = max(inv, key=lambda s: s.max_s) if inv else None
        ms.add(Measurement("fw_rtos_inversao_ms", 1000 * pior.max_s if pior else 0.0, "ms",
                           limit_max=p.espera_max_ms or None,
                           description="maior espera com tarefa de prioridade menor rodando",
                           limit_source="parâmetro do bloco" if p.espera_max_ms else ""))
        for tk in final.tasks:
            if tk.used_pct is not None:
                ms.add(Measurement(f"fw_rtos_pilha_{tk.name}", tk.used_pct, "%",
                                   limit_max=p.pilha_max,
                                   description=f"pilha usada (pico) da tarefa {tk.name}",
                                   limit_source="parâmetro do bloco"))
        partes = [f"{len(final.tasks)} tarefas"]
        if ciclos:
            partes.insert(0, "DEADLOCK — " + "; ".join(" ↔ ".join(t.name for t in c)
                                                       for c in ciclos))
        if pior is not None:
            partes.append(f"maior espera de {pior.task} em {pior.obj}: "
                          f"{1000 * pior.max_s:.0f} ms com {', '.join(sorted(pior.lower_running))}"
                          " rodando")
        cheias = [tk for tk in final.tasks
                  if tk.used_pct is not None and tk.used_pct > p.pilha_max]
        if cheias:
            partes.append("pilha: " + ", ".join(f"{tk.name} {tk.used_pct:.0f}%" for tk in cheias))
        msg = "; ".join(partes)
        if not ms.all_within_limits():
            return self._fail(msg, measurements=ms)
        return self._pass(msg, measurements=ms)
