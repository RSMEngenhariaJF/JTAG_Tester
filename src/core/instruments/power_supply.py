"""Fonte de alimentação programável — interface por função, independente de fabricante.

O teste usa só esta interface; o modelo concreto vem do *IDN? em
core.instruments.roles.get_power_supply(). Sem modelo específico, vale a
fonte SCPI genérica (instruments.models.scpi_fonte).

Exemplo::

    fonte = get_power_supply("fonte")
    if fonte is None:
        return self._skip("Fonte 'fonte' não conectada (aba Instrumentos)")
    fonte.v_limit = 3.6                     # trava de software: recusa tensão acima
    fonte.set_current_limit(0.3, ch=1)
    fonte.set_voltage(3.3, ch=1)
    fonte.output(True, ch=1)
    v, i = fonte.measure_voltage(1), fonte.measure_current(1)

Canal ``None`` = não seleciona canal (fonte de um canal só). Valores em volts
e ampères.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from core.instruments.traceability import InstrumentIdentity


class UnsafeSettingError(ValueError):
    """Ajuste recusado pela trava de software (ex.: tensão acima de v_limit)."""


class PowerSupply(ABC):
    """Operações comuns a fontes programáveis. Canais numerados a partir de 1."""

    channels: int = 3

    def __init__(self, driver: Any, identity: InstrumentIdentity | None = None) -> None:
        self._d = driver
        self.identity = identity
        self.v_limit: float | None = None       # trava de software (None = sem trava)

    def _check_channel(self, ch: int | None) -> None:
        if ch is not None and not 1 <= ch <= self.channels:
            raise ValueError(f"Canal {ch} inválido (1..{self.channels})")

    def _check_voltage(self, volts: float) -> None:
        if volts < 0:
            raise UnsafeSettingError(f"Tensão negativa recusada: {volts:g} V")
        if self.v_limit is not None and volts > self.v_limit + 1e-9:
            raise UnsafeSettingError(
                f"Tensão {volts:g} V acima do limite seguro de {self.v_limit:g} V")

    # ── Ajustes ──────────────────────────────────────────────────────────
    def set_voltage(self, volts: float, ch: int | None = None) -> None:
        """Tensão programada. Recusa (UnsafeSettingError) acima de v_limit."""
        self._check_channel(ch)
        self._check_voltage(volts)
        self._set_voltage(volts, ch)

    @abstractmethod
    def _set_voltage(self, volts: float, ch: int | None) -> None: ...

    @abstractmethod
    def set_current_limit(self, amps: float, ch: int | None = None) -> None: ...

    @abstractmethod
    def output(self, on: bool, ch: int | None = None) -> None:
        """Liga/desliga a saída."""

    # ── Medidas ──────────────────────────────────────────────────────────
    @abstractmethod
    def measure_voltage(self, ch: int | None = None) -> float: ...

    @abstractmethod
    def measure_current(self, ch: int | None = None) -> float: ...

    # ── Opcionais ────────────────────────────────────────────────────────
    def errors(self) -> list[tuple[int, str]]:
        """Esvazia e devolve a fila de erros SCPI ([] se não houver)."""
        raise NotImplementedError(f"{type(self).__name__} não implementa errors")
