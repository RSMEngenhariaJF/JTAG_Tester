"""Fonte de alimentação SCPI genérica + variações Keysight E36xx e Rigol DP800.

CONCEITUAL: escrito a partir da sintaxe SCPI padrão (SCPI-99, subsistemas
SOURce/OUTPut/MEASure/INSTrument) e do que é usual nas famílias citadas, sem
acesso aos equipamentos nem aos guias de programação nesta versão. Ainda não
validado em bancada: antes de usar como critério de aprovação, conferir cada
comando com o guia do modelo e com o aparelho (firmware em *IDN?).

Genérica (e Keysight E36xx — E3631A, E3646A, E36300, E36100)::

    INST:NSEL <n>        seleciona o canal (só quando o teste pede canal)
    VOLT <v>             tensão programada
    CURR <a>             limite de corrente
    OUTP ON|OFF          saída
    MEAS:VOLT?           tensão medida na saída
    MEAS:CURR?           corrente medida

Rigol DP800 (DP811/DP821/DP831/DP832): seleção de canal ``:INST CH<n>`` e
saída por canal ``:OUTP CH<n>,ON``; o resto igual ao genérico (o DP800 também
aceita ``:INST:NSEL``, conferir no guia).

Uma fonte de um canal só pode rejeitar ``INST:NSEL``: no bloco, use canal 0
(não seleciona).
"""

from __future__ import annotations

from core.instruments.power_supply import PowerSupply
from core.instruments.scpi import read_error_queue, to_float


class ScpiPowerSupply(PowerSupply):
    """Fonte SCPI genérica (vale também para Keysight E36xx)."""

    def _select(self, ch: int | None) -> None:
        self._check_channel(ch)
        if ch is not None:
            self._d.write(f"INST:NSEL {ch}")

    def _set_voltage(self, volts: float, ch: int | None) -> None:
        self._select(ch)
        self._d.write(f"VOLT {volts:.4f}")

    def set_current_limit(self, amps: float, ch: int | None = None) -> None:
        if amps <= 0:
            raise ValueError("Limite de corrente deve ser positivo")
        self._select(ch)
        self._d.write(f"CURR {amps:.4f}")

    def output(self, on: bool, ch: int | None = None) -> None:
        self._select(ch)
        self._d.write(f"OUTP {'ON' if on else 'OFF'}")

    def measure_voltage(self, ch: int | None = None) -> float:
        self._select(ch)
        return to_float(self._d.query("MEAS:VOLT?"))

    def measure_current(self, ch: int | None = None) -> float:
        self._select(ch)
        return to_float(self._d.query("MEAS:CURR?"))

    def errors(self) -> list[tuple[int, str]]:
        return read_error_queue(self._d)


class RigolDP800(ScpiPowerSupply):
    """Rigol DP800: canal por ``:INST CH<n>`` e saída por canal."""

    def _select(self, ch: int | None) -> None:
        self._check_channel(ch)
        if ch is not None:
            self._d.write(f":INST CH{ch}")

    def output(self, on: bool, ch: int | None = None) -> None:
        self._check_channel(ch)
        estado = "ON" if on else "OFF"
        self._d.write(f":OUTP CH{ch},{estado}" if ch is not None else f":OUTP {estado}")
