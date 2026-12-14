"""Peças comuns aos blocos de TESTES_PLATAFORMA/ROBUSTEZ (instrumentos + firmware).

Os arquivos da biblioteca são carregados um a um (sem import entre eles), por
isso o que é compartilhado fica aqui: rastreabilidade dos instrumentos usados,
leitura/escrita de variáveis do firmware tolerante a queda do link de debug,
reconexão da sonda e flags de reset do RCC.
"""

from __future__ import annotations

import re
import struct
import time
from collections.abc import Callable
from typing import Any

from core.firmware.elf import FirmwareImage
from core.firmware.expr import Location, locate, read_scalar
from core.firmware.memory import write_bytes
from core.firmware.rules import Rule

# ── Rastreabilidade ─────────────────────────────────────────────────────────

_TRACE_COLS = ["Nome", "Função", "Fabricante / modelo", "Nº de série", "Firmware",
               "Patrimônio", "Calibração até", "Situação", "Implementação",
               "Validado em bancada"]


def instruments_table(records: list[dict[str, str]]) -> dict[str, Any]:
    """Tabela "Instrumentos usados" (formato de details["tabelas"])."""
    rows = []
    for r in records:
        fab = " ".join(x for x in (r.get("manufacturer", ""), r.get("model", "")) if x)
        rows.append([r.get("name", ""), r.get("funcao", ""), fab or "(sem *IDN?)",
                     r.get("serial", ""), r.get("firmware", ""), r.get("asset_id", ""),
                     r.get("calibration_due", ""), r.get("calibration", ""),
                     r.get("implementacao", ""), r.get("validado_em_bancada", "")])
    return {"titulo": "Instrumentos usados (rastreabilidade)", "colunas": _TRACE_COLS,
            "linhas": rows, "larguras": [8, 9, 17, 11, 9, 9, 10, 9, 11, 7]}


# ── Fonte ───────────────────────────────────────────────────────────────────

def restore_supply(fonte: Any, volts: float, ch: int | None) -> list[str]:
    """Volta a fonte à tensão nominal com a saída ligada; tenta os dois passos
    mesmo que um falhe. Devolve as mensagens de erro ([] = restaurada)."""
    erros = []
    try:
        fonte.set_voltage(volts, ch)
    except Exception as exc:
        erros.append(f"tensão: {exc}")
    try:
        fonte.output(True, ch)
    except Exception as exc:
        erros.append(f"saída: {exc}")
    return erros


# ── Variáveis do firmware ───────────────────────────────────────────────────

_ASSIGN = re.compile(r"^\s*(.+?)\s*=\s*([-+]?(?:0[xX][0-9a-fA-F]+|\d+(?:\.\d*)?(?:[eE][-+]?\d+)?))"
                     r"\s*$")


def parse_assignment(text: str) -> tuple[str, int | float]:
    """ "g_cmd = 1" -> ("g_cmd", 1); aceita hexadecimal e ponto flutuante."""
    m = _ASSIGN.match(text)
    if not m or m.group(1).endswith(("=", "!", "<", ">")):
        raise ValueError(f"disparo inválido '{text}' (ex.: g_cmd = 1)")
    raw = m.group(2)
    if re.fullmatch(r"[-+]?(0[xX][0-9a-fA-F]+|\d+)", raw):
        return m.group(1).strip(), int(raw, 0)
    return m.group(1).strip(), float(raw)


def encode_value(loc: Location, value: int | float) -> bytes:
    """Valor -> bytes no tipo da variável (inteiro, enum, bool ou float)."""
    ct = loc.ctype
    if loc.bit_size is not None:
        raise ValueError(f"'{loc.expr}' é campo de bits: escreva na palavra inteira")
    if not ct.is_scalar or ct.kind == "pointer":
        raise ValueError(f"'{loc.expr}' é {loc.type_name}: escolha uma variável escalar")
    if ct.encoding == "float":
        return struct.pack("<f" if ct.size == 4 else "<d", float(value))
    v = int(value)
    signed = ct.encoding == "signed"
    lo, hi = (-(1 << (8 * ct.size - 1)), (1 << (8 * ct.size - 1)) - 1) if signed else \
        (0, (1 << (8 * ct.size)) - 1)
    if not lo <= v <= hi:
        raise ValueError(f"{v} não cabe em '{loc.expr}' ({loc.type_name})")
    return v.to_bytes(ct.size, "little", signed=signed)


def write_value(mem: Any, loc: Location, value: int | float) -> None:
    write_bytes(mem, loc.address, encode_value(loc, value))


def integer_counter(image: FirmwareImage | None, expr: str, mem: Any) -> Location:
    """Localiza um contador inteiro do firmware (ValueError com orientação se não for)."""
    loc = locate(image, expr, mem)
    ct = loc.ctype
    if not ct.is_scalar or ct.encoding == "float" or ct.kind == "pointer":
        raise ValueError(f"'{expr}' ({loc.type_name}) não é um contador inteiro")
    return loc


def counter_bits(loc: Location) -> int:
    return loc.bit_size if loc.bit_size is not None else 8 * loc.ctype.size


def counter_delta(before: int, after: int, bits: int) -> int:
    """Incremento de um contador que dá a volta em 2**bits."""
    return (int(after) - int(before)) % (1 << bits)


def read_rule_values(image: FirmwareImage | None, mem: Any, rule: Rule) -> dict[str, Any]:
    """Valores dos termos da regra (relocaliza: ponteiros podem mudar após um reset)."""
    return {t: read_scalar(mem, locate(image, t, mem)) for t in rule.terms}


# ── Link de debug ───────────────────────────────────────────────────────────

def try_reconnect(mem: Any) -> str:
    """Reabre a sessão da sonda se o adaptador oferecer ``reconnect()``.

    Atenção: no ST-Link em modo "under-reset" a reconexão reseta o alvo.
    """
    fn = getattr(mem, "reconnect", None)
    if fn is None:
        return "sonda sem reconexão"
    try:
        fn()
    except Exception as exc:
        return f"reconexão falhou: {exc}"
    return "reconectado"


def poll(read: Callable[[], Any], ok: Callable[[Any], bool], timeout_s: float, *,
         mem: Any = None, reconnect: bool = False, interval_s: float = 0.05,
         reconnect_every_s: float = 0.5) -> tuple[bool, Any, float, list[str]]:
    """Repete ``read()`` até ``ok(valor)`` ou o tempo acabar, tolerando link caído.

    Devolve (sucesso, último valor ou exceção, tempo decorrido, notas de
    reconexão). Com ``reconnect`` e erro de leitura, tenta reabrir a sonda no
    máximo a cada ``reconnect_every_s``.
    """
    t0 = time.perf_counter()
    last: Any = None
    notas: list[str] = []
    ultima_rec = -reconnect_every_s
    while True:
        agora = time.perf_counter() - t0
        try:
            last = read()
            if ok(last):
                return True, last, agora, notas
        except Exception as exc:
            last = exc
            if reconnect and mem is not None and agora - ultima_rec >= reconnect_every_s:
                ultima_rec = agora
                nota = try_reconnect(mem)
                if not notas or notas[-1] != nota:
                    notas.append(nota)
        if agora >= timeout_s:
            return False, last, agora, notas
        time.sleep(interval_s)


# ── Causa do reset (RCC pelo SVD) ───────────────────────────────────────────

def clear_reset_flags(pal: Any) -> str:
    """Escreve RMVF no RCC_CSR (F4) / RCC_RSR (H7) para zerar as flags de reset.

    Devolve o registrador usado ou "" se o dispositivo (SVD) não tiver o campo.
    """
    try:
        rcc = pal.device.peripheral("RCC")
    except (KeyError, AttributeError):
        return ""
    for reg_name in ("RSR", "CSR"):
        try:
            reg = rcc.register(reg_name)
            f = reg.field("RMVF")
        except KeyError:
            continue
        addr = rcc.base_address + reg.address_offset
        value = pal.mem.read_mem32(addr)
        pal.mem.write_mem32(addr, (value & ~f.mask) | (1 << f.bit_offset))
        return f"RCC_{reg.name}"
    return ""


def short_flags(causas: list[str] | None) -> str:
    """["BORRSTF (descrição)", ...] -> "BORRSTF, PORRSTF"."""
    if causas is None:
        return "(sem SVD)"
    return ", ".join(c.split(" ")[0] for c in causas) or "nenhuma"
