"""Gerador de funções — interface por função, independente de fabricante.

O teste usa só esta interface; o modelo concreto vem do *IDN? em
core.instruments.roles.get_function_generator(). Sem modelo específico, vale o
gerador SCPI genérico (instruments.models.scpi_gerador).

Exemplo (rajada de 20 bordas de 10 kHz numa entrada de 3,3 V)::

    ger = get_function_generator("gerador")
    ger.set_high_z(1)                       # carga alta impedância: níveis valem na entrada
    ger.set_square(10e3, amplitude_v=3.3, offset_v=1.65, ch=1)
    ger.set_burst(20, ch=1)                 # N ciclos a cada disparo por software
    ger.output(True, 1)
    ger.trigger(1)

Níveis em volts sobre carga de alta impedância (set_high_z). Sem isso, muitos
geradores supõem carga de 50 Ω e entregam o DOBRO da amplitude numa entrada
de MCU.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from core.instruments.traceability import InstrumentIdentity


class FunctionGenerator(ABC):
    """Operações comuns a geradores de funções. Canais numerados a partir de 1."""

    channels: int = 2

    def __init__(self, driver: Any, identity: InstrumentIdentity | None = None) -> None:
        self._d = driver
        self.identity = identity

    def _check_channel(self, ch: int) -> None:
        if not 1 <= ch <= self.channels:
            raise ValueError(f"Canal {ch} inválido (1..{self.channels})")

    @abstractmethod
    def set_high_z(self, ch: int = 1) -> None:
        """Carga de saída = alta impedância (níveis programados = níveis na entrada)."""

    @abstractmethod
    def set_square(self, freq_hz: float, amplitude_v: float, offset_v: float = 0.0,
                   ch: int = 1, duty_pct: float = 50.0) -> None: ...

    @abstractmethod
    def set_pulse(self, freq_hz: float, width_s: float, amplitude_v: float,
                  offset_v: float = 0.0, ch: int = 1) -> None: ...

    @abstractmethod
    def set_burst(self, ncycles: int, ch: int = 1) -> None:
        """Rajada de `ncycles` ciclos a cada disparo por software (trigger())."""

    @abstractmethod
    def burst_off(self, ch: int = 1) -> None: ...

    @abstractmethod
    def output(self, on: bool, ch: int = 1) -> None: ...

    @abstractmethod
    def trigger(self, ch: int = 1) -> None:
        """Disparo por software da rajada."""

    def errors(self) -> list[tuple[int, str]]:
        """Esvazia e devolve a fila de erros SCPI ([] se não houver)."""
        raise NotImplementedError(f"{type(self).__name__} não implementa errors")
