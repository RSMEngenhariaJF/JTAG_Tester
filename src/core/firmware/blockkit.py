"""Peças comuns aos blocos de TESTES_PLATAFORMA/FIRMWARE.

Os arquivos da biblioteca são carregados um a um (sem import entre eles), por
isso o que é compartilhado fica aqui.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from core.firmware.context import firmware_image, probe_name
from core.firmware.elf import FirmwareImage

ELF_HELP = ("Vazio = o .elf do projeto (campo Firmware). Caminho relativo à raiz do "
            "repositório ou absoluto.")


@dataclass(frozen=True)
class Item:
    expr:  str
    lo:    float | None = None
    hi:    float | None = None
    unit:  str = ""

    @property
    def has_limits(self) -> bool:
        return self.lo is not None or self.hi is not None


_RANGE = re.compile(r"^\s*([^.\s][^\s]*?|)\s*\.\.\s*([^\s]*)\s*(.*)$")


def parse_items(text: str) -> list[Item]:
    """ "g_temp_c = 20..30 °C; g_sensor.raw[0]; g_loops = 100.." -> [Item].

    Um item por linha ou separado por ';'. Lado vazio do intervalo = sem limite.
    """
    out: list[Item] = []
    for part in text.replace("\n", ";").split(";"):
        if not part.strip():
            continue
        expr, sep, rhs = part.partition("=")
        expr = expr.strip()
        if sep and expr.endswith(("!", "<", ">")):
            raise ValueError(f"'{part.strip()}': use 'expressão = mín..máx'")
        if not sep:
            out.append(Item(expr))
            continue
        m = _RANGE.match(rhs)
        if not m:
            raise ValueError(f"limite inválido em '{part.strip()}' (ex.: g_temp = 20..30 °C)")
        lo, hi, unit = m.group(1), m.group(2), m.group(3).strip()
        try:
            out.append(Item(expr, float(lo) if lo else None, float(hi) if hi else None, unit))
        except ValueError:
            raise ValueError(f"número inválido em '{part.strip()}'") from None
    return out


_COND = re.compile(r"^\s*(.+?)\s*(==|!=|>=|<=|>|<)\s*(\S+)\s*$")


def parse_condition(text: str) -> tuple[str, str, float]:
    """ "g_ready == 1" -> ("g_ready", "==", 1.0)."""
    m = _COND.match(text)
    if not m:
        raise ValueError(f"condição inválida '{text}' (ex.: g_ready == 1)")
    return m.group(1), m.group(2), float(int(m.group(3), 0)) if re.fullmatch(
        r"[-+]?(0[xX][0-9a-fA-F]+|\d+)", m.group(3)) else float(m.group(3))


def check(op: str, a: float, b: float) -> bool:
    return {"==": a == b, "!=": a != b, ">=": a >= b, "<=": a <= b, ">": a > b,
            "<": a < b}[op]


def load_firmware(override: str = "", required: bool = True) -> FirmwareImage | None:
    """FirmwareImage do bloco ou do projeto; ValueError com orientação se faltar."""
    img = firmware_image(override=override)
    if img is None and required:
        raise ValueError("nenhum .elf informado: preencha o campo Firmware do projeto ou o "
                         "parâmetro .elf do bloco")
    return img


def firmware_audit(image: FirmwareImage | None, mem: Any) -> dict[str, str]:
    d = image.identity() if image else {"arquivo": "(sem .elf)"}
    d["sonda"] = probe_name(mem)
    return d


def table(title: str, cols: list[str], rows: list[list[Any]],
          widths: list[int] | None = None) -> dict[str, Any]:
    return {"titulo": title, "colunas": cols, "linhas": [[str(c) for c in r] for r in rows],
            "larguras": widths or []}


@dataclass(frozen=True)
class Action:
    """Escrita feita pelo host durante o teste ("g_bug = 0x10 @ 0.5 s")."""

    expr:  str
    value: float
    at_s:  float = 0.0


_ACTION = re.compile(r"^\s*(.+?)\s*=\s*([-+]?(?:0[xX][0-9a-fA-F]+|[\d.]+(?:[eE][-+]?\d+)?))"
                     r"\s*(?:@\s*([\d.]+)\s*s?)?\s*$")


def parse_actions(text: str) -> list[Action]:
    """ "g_bug = 0x10 @ 0.5; g_cmd = 1" → [Action] (sem "@": no início)."""
    out = []
    for part in text.replace("\n", ";").split(";"):
        if not part.strip():
            continue
        m = _ACTION.match(part)
        if not m or m.group(1).endswith(("+", "-", "*", "/", "!", "<", ">", "|", "&", "^")):
            raise ValueError(f"ação inválida '{part.strip()}' (ex.: g_bug = 0x10 @ 0.5 s)")
        v = m.group(2)
        num = float(int(v, 0)) if re.fullmatch(r"[-+]?(0[xX][0-9a-fA-F]+|\d+)", v) else float(v)
        out.append(Action(m.group(1), num, float(m.group(3) or 0.0)))
    return out


class ActionRunner:
    """Faz as escritas na hora marcada; chamar `poll()` durante a captura."""

    def __init__(self, image: Any, mem: Any, actions: list[Action]) -> None:
        from core.firmware.expr import locate

        self.mem = mem
        self.todo = sorted(((a, locate(image, a.expr, mem)) for a in actions),
                           key=lambda x: x[0].at_s)
        self.done: list[tuple[float, Action]] = []
        self.t0: float | None = None

    def poll(self) -> bool:
        import time

        from core.firmware.expr import write_scalar

        now = time.monotonic()
        if self.t0 is None:
            self.t0 = now
        while self.todo and now - self.t0 >= self.todo[0][0].at_s:
            a, loc = self.todo.pop(0)
            write_scalar(self.mem, loc, a.value)
            self.done.append((now - self.t0, a))
        return False

    def finish(self) -> None:
        """Faz as que não chegaram a ser feitas (captura curta)."""
        while self.todo:
            self.t0 = (self.t0 or 0.0) - 1e9
            self.poll()


def target_skip(mem: Any, *caps: str) -> str | None:
    """Motivo (português) para SKIP se o alvo ligado não tem as capacidades; senão None.

    Ex.: ESP32 (Xtensa) não tem DWT/ITM/SWO. Sem o módulo de perfis, não pula.
    """
    try:
        from core.target.profile import profile_of, require
    except ImportError:
        return None
    return require(profile_of(mem), *caps)


def arm_only(image: FirmwareImage, what: str) -> str | None:
    """Motivo para SKIP se o .elf não é ARM (Cortex-M); senão None."""
    try:
        from core.target.profile import profile_from_elf
    except ImportError:
        return None
    prof = profile_from_elf(image)
    if prof.is_arm:
        return None
    return (f"{prof.label}: {what} só entende ARM Thumb-2 (Cortex-M) por enquanto — "
            "ver docs/esp32_escopo.md")
