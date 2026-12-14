"""Instrumentos simulados com estado, para o MockDriver (``params["simular"]``).

Sem hardware: a fonte lembra tensão/limite/saída por canal e responde às
medidas; o gerador lembra a forma de onda e conta as rajadas disparadas. Os
dois aceitam a sintaxe do modelo SCPI genérico e as variações Rigol
(instruments.models.scpi_fonte / scpi_gerador).

``listeners`` recebem o próprio simulador a cada mudança — é assim que um teste
liga a fonte simulada a um alvo simulado (ex.: abaixo de X V o firmware para).

    InstrumentConfig("fonte", DriverType.MOCK, "mock://", params={"simular": "fonte"})
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field

_NO_ERROR = '0,"No error"'


def _norm(cmd: str) -> str:
    return cmd.strip().lstrip(":").upper()


class InstrumentSim:
    idn = "MOCK,SIMULADO,0,0"

    def __init__(self) -> None:
        self.listeners: list[Callable[[InstrumentSim], None]] = []

    def _notify(self) -> None:
        for fn in list(self.listeners):
            fn(self)

    def write(self, cmd: str) -> None:
        raise NotImplementedError

    def query(self, cmd: str) -> str | None:
        """Resposta simulada ou None (o MockDriver usa a tabela de respostas)."""
        return _NO_ERROR if _norm(cmd) in ("SYST:ERR?", "SYSTEM:ERROR?") else None


@dataclass
class _PsuChannel:
    v_set: float = 0.0
    i_lim: float = 1.0
    on:    bool = False


class PowerSupplySim(InstrumentSim):
    """Fonte simulada: carga resistiva fixa (``load_ohms``), limitação de corrente."""

    idn = "MOCK,FONTE-SIM,SIM0001,1.0"

    def __init__(self, channels: int = 3, load_ohms: float = 100.0) -> None:
        super().__init__()
        self.ch = {n: _PsuChannel() for n in range(1, channels + 1)}
        self.selected = 1
        self.load_ohms = load_ohms
        self.history: list[tuple[int, float]] = []   # (canal, tensão na saída) a cada mudança

    def output_voltage(self, ch: int = 1) -> float:
        c = self.ch[ch]
        if not c.on:
            return 0.0
        return min(c.v_set, c.i_lim * self.load_ohms)        # modo corrente constante

    def write(self, cmd: str) -> None:
        c = _norm(cmd)
        if m := re.fullmatch(r"INST(?:RUMENT)?(?::NSEL(?:ECT)?)?\s+(?:CH)?(\d+)", c):
            self.selected = int(m.group(1))
            return
        if m := re.fullmatch(r"OUTP(?:UT)?(?::STAT(?:E)?)?\s+(?:CH(\d+),)?(ON|OFF|1|0)", c):
            ch = int(m.group(1)) if m.group(1) else self.selected
            self.ch[ch].on = m.group(2) in ("ON", "1")
        elif m := re.fullmatch(r"(?:SOUR(?:CE)?:)?VOLT(?:AGE)?\s+([-+0-9.E]+)", c):
            self.ch[self.selected].v_set = float(m.group(1))
            ch = self.selected
        elif m := re.fullmatch(r"(?:SOUR(?:CE)?:)?CURR(?:ENT)?\s+([-+0-9.E]+)", c):
            self.ch[self.selected].i_lim = float(m.group(1))
            ch = self.selected
        else:
            return
        self.history.append((ch, self.output_voltage(ch)))
        self._notify()

    def query(self, cmd: str) -> str | None:
        c = _norm(cmd)
        if c.startswith("MEAS") and "VOLT" in c:
            return f"{self.output_voltage(self.selected):.4f}"
        if c.startswith("MEAS") and "CURR" in c:
            return f"{self.output_voltage(self.selected) / self.load_ohms:.5f}"
        return super().query(cmd)


@dataclass
class _GenChannel:
    func:   str = "SIN"
    freq:   float = 1e3
    ampl:   float = 0.1
    offs:   float = 0.0
    ncyc:   int = 1
    burst:  bool = False
    out:    bool = False
    high_z: bool = False
    extra:  dict[str, str] = field(default_factory=dict)


class FunctionGenSim(InstrumentSim):
    """Gerador simulado: ``bursts`` guarda (canal, ciclos, estado) de cada disparo."""

    idn = "MOCK,GERADOR-SIM,SIM0002,1.0"

    def __init__(self, channels: int = 2) -> None:
        super().__init__()
        self.ch = {n: _GenChannel() for n in range(1, channels + 1)}
        self.bursts: list[tuple[int, int, _GenChannel]] = []

    def levels(self, ch: int = 1) -> tuple[float, float]:
        """(nível baixo, nível alto) numa entrada de alta impedância.

        Sem set_high_z o gerador supõe carga de 50 Ω: numa entrada de MCU os
        níveis saem dobrados — o simulador reproduz isso.
        """
        c = self.ch[ch]
        k = 1.0 if c.high_z else 2.0
        return k * (c.offs - c.ampl / 2), k * (c.offs + c.ampl / 2)

    def write(self, cmd: str) -> None:
        c = _norm(cmd)
        m = re.fullmatch(r"(SOUR|OUTP|TRIG)(\d?)(?::?(.*?))?(?:\s+(.*))?", c)
        if not m:
            return
        sub, n, path, arg = m.group(1), int(m.group(2) or 1), m.group(3) or "", m.group(4) or ""
        ch = self.ch[n]
        if sub == "OUTP":
            if path == "" and arg:
                ch.out = arg in ("ON", "1")
            elif path in ("LOAD", "IMP"):
                ch.high_z = arg.startswith("INF")
        elif sub == "TRIG":
            if path == "" and not arg:
                self._fire(n)
            else:
                ch.extra[f"TRIG:{path}"] = arg
        else:
            if path == "FUNC":
                ch.func = arg[:4]
            elif path == "FREQ":
                ch.freq = float(arg)
            elif path == "VOLT":
                ch.ampl = float(arg)
            elif path == "VOLT:OFFS":
                ch.offs = float(arg)
            elif path == "BURS:NCYC":
                ch.ncyc = int(float(arg))
            elif path == "BURS:STAT":
                ch.burst = arg in ("ON", "1")
            elif path == "BURS:TRIG" and not arg:
                self._fire(n)
            else:
                ch.extra[path] = arg
        self._notify()

    def _fire(self, n: int) -> None:
        c = self.ch[n]
        if c.out and c.burst:
            snap = _GenChannel(c.func, c.freq, c.ampl, c.offs, c.ncyc, c.burst, c.out,
                               c.high_z, dict(c.extra))
            self.bursts.append((n, c.ncyc, snap))


SIMS: dict[str, type[InstrumentSim]] = {"fonte": PowerSupplySim, "gerador": FunctionGenSim}


def make_sim(kind: str) -> InstrumentSim:
    try:
        return SIMS[kind]()
    except KeyError:
        raise ValueError(f"simulação '{kind}' desconhecida (opções: {', '.join(SIMS)})") from None
