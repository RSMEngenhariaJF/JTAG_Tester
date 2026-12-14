"""Amostragem de variáveis com o núcleo rodando (leitura pela porta de debug).

A taxa real depende da sonda e do número de variáveis (cada leitura é uma
transação USB): o resultado traz o intervalo efetivamente obtido, que deve ir
para o relatório junto com os valores.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from core.firmware.expr import Location, read_scalar


@dataclass
class SampleRun:
    t: list[float] = field(default_factory=list)                  # s desde o início
    values: dict[str, list[float]] = field(default_factory=dict)  # expr -> amostras

    @property
    def achieved_interval_s(self) -> float:
        if len(self.t) < 2:
            return 0.0
        return (self.t[-1] - self.t[0]) / (len(self.t) - 1)


def sample(mem: Any, locations: list[Location], count: int, interval_s: float,
           clock: Callable[[], float] = time.perf_counter,
           sleep: Callable[[float], None] = time.sleep) -> SampleRun:
    """`count` leituras de cada variável, uma a cada `interval_s` (ou o mais rápido possível)."""
    run = SampleRun(values={loc.expr: [] for loc in locations})
    t0 = clock()
    for i in range(count):
        target = t0 + i * interval_s
        wait = target - clock()
        if wait > 0:
            sleep(wait)
        run.t.append(clock() - t0)
        for loc in locations:
            v = read_scalar(mem, loc)
            run.values[loc.expr].append(float(v))
    return run
