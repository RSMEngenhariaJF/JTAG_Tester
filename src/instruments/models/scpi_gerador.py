"""Gerador de funções SCPI genérico (estilo Keysight 33500/33600) + variação Rigol DG.

CONCEITUAL: escrito a partir da sintaxe SCPI usual dessas famílias, sem acesso
aos equipamentos nem aos guias de programação nesta versão. Ainda não validado
em bancada: conferir cada comando com o guia do modelo e com um osciloscópio
(nível, largura e número de bordas da rajada) antes de usar como critério.

Genérico / Keysight 33500 (canal n)::

    OUTP<n>:LOAD INF               carga alta impedância
    SOUR<n>:FUNC SQU | PULS        forma de onda
    SOUR<n>:FREQ <f>               frequência
    SOUR<n>:VOLT <vpp>             amplitude pico a pico
    SOUR<n>:VOLT:OFFS <v>          offset
    SOUR<n>:FUNC:SQU:DCYC <%>      ciclo de trabalho da quadrada
    SOUR<n>:FUNC:PULS:WIDT <s>     largura do pulso
    TRIG<n>:SOUR BUS               disparo por software
    SOUR<n>:BURS:MODE TRIG         rajada disparada
    SOUR<n>:BURS:NCYC <n>          ciclos por rajada
    SOUR<n>:BURS:STAT ON|OFF       liga/desliga a rajada
    OUTP<n> ON|OFF                 saída
    TRIG<n>                        dispara agora

Rigol DG (DG800/DG900/DG1000Z): impedância por ``:OUTP<n>:IMP INF``, largura
por ``:SOUR<n>:PULS:WIDT``, disparo da rajada por ``:SOUR<n>:BURS:TRIG:SOUR MAN``
e ``:SOUR<n>:BURS:TRIG``.

Nível de repouso entre rajadas: depende do gerador (fase inicial da rajada);
conferir no osciloscópio se a entrada fica no nível de "botão solto".
"""

from __future__ import annotations

from core.instruments.function_generator import FunctionGenerator
from core.instruments.scpi import read_error_queue


def _check_levels(freq_hz: float, amplitude_v: float) -> None:
    if freq_hz <= 0:
        raise ValueError("Frequência deve ser positiva")
    if amplitude_v <= 0:
        raise ValueError("Amplitude deve ser positiva")


class ScpiFunctionGenerator(FunctionGenerator):
    """Gerador SCPI genérico (sintaxe Keysight 33500)."""

    def _w(self, cmd: str) -> None:
        self._d.write(cmd)

    def set_high_z(self, ch: int = 1) -> None:
        self._check_channel(ch)
        self._w(f"OUTP{ch}:LOAD INF")

    def set_square(self, freq_hz: float, amplitude_v: float, offset_v: float = 0.0,
                   ch: int = 1, duty_pct: float = 50.0) -> None:
        self._check_channel(ch)
        _check_levels(freq_hz, amplitude_v)
        self._w(f"SOUR{ch}:FUNC SQU")
        self._w(f"SOUR{ch}:FREQ {freq_hz:g}")
        self._w(f"SOUR{ch}:VOLT {amplitude_v:g}")
        self._w(f"SOUR{ch}:VOLT:OFFS {offset_v:g}")
        self._w(f"SOUR{ch}:FUNC:SQU:DCYC {duty_pct:g}")

    def _pulse_width(self, ch: int, width_s: float) -> None:
        self._w(f"SOUR{ch}:FUNC:PULS:WIDT {width_s:g}")

    def set_pulse(self, freq_hz: float, width_s: float, amplitude_v: float,
                  offset_v: float = 0.0, ch: int = 1) -> None:
        self._check_channel(ch)
        _check_levels(freq_hz, amplitude_v)
        if not 0 < width_s < 1 / freq_hz:
            raise ValueError("Largura do pulso deve ser positiva e menor que o período")
        self._w(f"SOUR{ch}:FUNC PULS")
        self._w(f"SOUR{ch}:FREQ {freq_hz:g}")
        self._w(f"SOUR{ch}:VOLT {amplitude_v:g}")
        self._w(f"SOUR{ch}:VOLT:OFFS {offset_v:g}")
        self._pulse_width(ch, width_s)

    def set_burst(self, ncycles: int, ch: int = 1) -> None:
        self._check_channel(ch)
        if ncycles < 1:
            raise ValueError("A rajada precisa de ao menos 1 ciclo")
        self._w(f"TRIG{ch}:SOUR BUS")
        self._w(f"SOUR{ch}:BURS:MODE TRIG")
        self._w(f"SOUR{ch}:BURS:NCYC {int(ncycles)}")
        self._w(f"SOUR{ch}:BURS:STAT ON")

    def burst_off(self, ch: int = 1) -> None:
        self._check_channel(ch)
        self._w(f"SOUR{ch}:BURS:STAT OFF")

    def output(self, on: bool, ch: int = 1) -> None:
        self._check_channel(ch)
        self._w(f"OUTP{ch} {'ON' if on else 'OFF'}")

    def trigger(self, ch: int = 1) -> None:
        self._check_channel(ch)
        self._w(f"TRIG{ch}")

    def errors(self) -> list[tuple[int, str]]:
        return read_error_queue(self._d)


class RigolDG(ScpiFunctionGenerator):
    """Rigol DG800/DG900/DG1000Z: impedância, largura e disparo com outra sintaxe."""

    def set_high_z(self, ch: int = 1) -> None:
        self._check_channel(ch)
        self._w(f":OUTP{ch}:IMP INF")

    def _pulse_width(self, ch: int, width_s: float) -> None:
        self._w(f":SOUR{ch}:PULS:WIDT {width_s:g}")

    def set_burst(self, ncycles: int, ch: int = 1) -> None:
        self._check_channel(ch)
        if ncycles < 1:
            raise ValueError("A rajada precisa de ao menos 1 ciclo")
        self._w(f":SOUR{ch}:BURS:MODE TRIG")
        self._w(f":SOUR{ch}:BURS:NCYC {int(ncycles)}")
        self._w(f":SOUR{ch}:BURS:TRIG:SOUR MAN")
        self._w(f":SOUR{ch}:BURS:STAT ON")

    def trigger(self, ch: int = 1) -> None:
        self._check_channel(ch)
        self._w(f":SOUR{ch}:BURS:TRIG")
