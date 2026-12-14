"""Expressões de variáveis do firmware: "g_sensor.raw[2]", "g_sensor_ptr->cal.ganho".

Sintaxe aceita:
    nome                      variável global ou static (arquivo.c::nome se houver homônimas)
    nome.campo / nome->campo  campo de struct/union (-> segue o ponteiro)
    nome[3] / nome[1][2]      elemento de vetor (ou de ponteiro)
    *ptr                      valor apontado
    0x20000000:u32            endereço direto com tipo (u8 i8 u16 i16 u32 i32 u64 i64 f32 f64)

Ponteiros são seguidos na hora da leitura: se o firmware trocar o ponteiro
entre duas leituras, cada uma lê o objeto apontado naquele instante.
"""

from __future__ import annotations

import re
import struct
from dataclasses import dataclass
from typing import Any

from core.firmware.elf import CType, ElfError, FirmwareImage
from core.firmware.memory import read_bytes

_RAW = re.compile(r"^\s*(0[xX][0-9a-fA-F_]+)\s*:\s*([uif])(8|16|32|64)\s*$")
_TOKEN = re.compile(r"\s*(->|::|\.|\[|\]|\*|[A-Za-z_][A-Za-z0-9_.]*?(?=::)|"
                    r"[A-Za-z_][A-Za-z0-9_]*|0[xX][0-9a-fA-F]+|\d+)")


@dataclass(frozen=True)
class Location:
    """Onde está o valor de uma expressão e como interpretá-lo."""

    expr:      str
    address:   int
    ctype:     CType
    type_name: str
    bit_offset: int | None = None      # campo de bits: bit desde `address`
    bit_size:   int | None = None


def _raw_type(kind: str, bits: int) -> CType:
    size = bits // 8
    if kind == "f":
        if bits not in (32, 64):
            raise ElfError("ponto flutuante só f32 ou f64")
        return CType("base", f"float{bits}", size, "float")
    enc = "signed" if kind == "i" else "unsigned"
    return CType("base", f"{'' if kind == 'i' else 'u'}int{bits}_t", size, enc)


def _tokens(text: str) -> list[str]:
    out, pos = [], 0
    text = text.strip()
    while pos < len(text):
        m = _TOKEN.match(text, pos)
        if not m or m.end() == pos:
            raise ElfError(f"expressão inválida perto de '{text[pos:]}'")
        out.append(m.group(1))
        pos = m.end()
    return out


def _deref(mem: Any, loc_addr: int, ptr: CType, expr: str) -> int:
    if mem is None:
        raise ElfError(f"'{expr}' segue ponteiro: precisa da sonda conectada")
    value = int.from_bytes(read_bytes(mem, loc_addr, ptr.size), "little")
    if value == 0:
        raise ElfError(f"ponteiro nulo em '{expr}'")
    return value


def locate(image: FirmwareImage | None, text: str, mem: Any = None) -> Location:
    """Resolve `text` para endereço + tipo (segue ponteiros com `mem`)."""
    m = _RAW.match(text)
    if m:
        ct = _raw_type(m.group(2), int(m.group(3)))
        return Location(text.strip(), int(m.group(1).replace("_", ""), 16), ct, ct.name)
    if image is None:
        raise ElfError("expressão por nome precisa do .elf do firmware (campo do projeto)")
    toks = _tokens(text)
    deref_first = False
    if toks and toks[0] == "*":
        deref_first, toks = True, toks[1:]
    if not toks:
        raise ElfError("expressão vazia")
    name = toks.pop(0)
    if toks[:1] == ["::"]:                       # arquivo.c::nome
        toks.pop(0)
        name = f"{name}::{toks.pop(0)}"
    var = image.variable(name)
    addr, ct, tname = var.address, var.ctype, var.type_name
    bit_off = bit_size = None
    while toks:
        t = toks.pop(0)
        if t in (".", "->"):
            if not toks:
                raise ElfError(f"falta o nome do campo depois de '{t}' em '{text}'")
            if t == "->":
                if ct.kind != "pointer" or ct.target is None:
                    raise ElfError(f"'->' em algo que não é ponteiro ({tname}) em '{text}'")
                addr = _deref(mem, addr, ct, text)
                ct, tname = ct.target, ct.target_name
            if ct.kind not in ("struct", "union"):
                raise ElfError(f"'{tname}' não é struct/union em '{text}'")
            mb = ct.member(toks.pop(0))
            addr += mb.offset
            ct, tname = mb.ctype, mb.type_name
            if mb.bit_size is not None and mb.bit_offset is not None:
                bit_off, bit_size = mb.bit_offset - mb.offset * 8, mb.bit_size
        elif t == "[":
            if len(toks) < 2 or toks[1] != "]":
                raise ElfError(f"índice inválido em '{text}'")
            idx = int(toks.pop(0), 0)
            toks.pop(0)
            if ct.kind == "pointer" and ct.target is not None:
                base = _deref(mem, addr, ct, text)
                addr, ct, tname = base + idx * ct.target.size, ct.target, ct.target_name
            else:
                off, ct, tname = ct.element(idx)
                addr += off
        else:
            raise ElfError(f"símbolo inesperado '{t}' em '{text}'")
    if deref_first:
        if ct.kind != "pointer" or ct.target is None:
            raise ElfError(f"'*' em algo que não é ponteiro ({tname})")
        addr = _deref(mem, addr, ct, text)
        ct, tname = ct.target, ct.target_name
    return Location(text.strip(), addr, ct, tname, bit_off, bit_size)


# ── Decodificação ───────────────────────────────────────────────────────────

def decode_scalar(raw: bytes, ct: CType, bit_offset: int | None = None,
                  bit_size: int | None = None) -> int | float | bool:
    """Bytes da memória → número, conforme o tipo."""
    if bit_size is not None and bit_offset is not None:
        v = (int.from_bytes(raw, "little") >> bit_offset) & ((1 << bit_size) - 1)
        if ct.encoding == "signed" and v >> (bit_size - 1):
            v -= 1 << bit_size
        return v
    if ct.encoding == "float":
        if ct.size == 4:
            return float(struct.unpack("<f", raw[:4])[0])
        if ct.size == 8:
            return float(struct.unpack("<d", raw[:8])[0])
    v = int.from_bytes(raw[: ct.size], "little", signed=ct.encoding == "signed")
    if ct.encoding == "bool":
        return bool(v)
    return v


def _span(loc: Location) -> tuple[int, int]:
    if loc.bit_size is not None and loc.bit_offset is not None:
        return loc.address, (loc.bit_offset + loc.bit_size + 7) // 8
    return loc.address, loc.ctype.size


def read_scalar(mem: Any, loc: Location) -> int | float | bool:
    if not loc.ctype.is_scalar:
        raise ElfError(f"'{loc.expr}' é {loc.type_name}: escolha um campo ou elemento")
    addr, size = _span(loc)
    return decode_scalar(read_bytes(mem, addr, size), loc.ctype, loc.bit_offset, loc.bit_size)


def text_of(value: int | float | bool, ct: CType) -> str:
    """Valor legível: enum pelo nome, ponteiro em hexa, float com 6 dígitos."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if ct.kind == "enum":
        name = ct.enumerators.get(int(value))
        return f"{name} ({value})" if name else str(value)
    if ct.kind == "pointer":
        return f"0x{int(value):08X}"
    if isinstance(value, float):
        return f"{value:.6g}"
    return str(value)


def read_string(mem: Any, loc: Location, max_len: int = 256) -> str:
    """Vetor de char → texto até o primeiro zero."""
    size = min(loc.ctype.size or max_len, max_len)
    raw = read_bytes(mem, loc.address, size)
    return raw.split(b"\0", 1)[0].decode("utf-8", "replace")


@dataclass(frozen=True)
class Leaf:
    """Um valor escalar dentro de uma struct/vetor (para tabelas)."""

    path:  str
    value: int | float | bool | str
    text:  str
    type_name: str


def read_tree(mem: Any, loc: Location, max_leaves: int = 512) -> list[Leaf]:
    """Todos os escalares de `loc` (struct, vetor ou escalar), lidos de uma vez."""
    addr, size = _span(loc)
    raw = read_bytes(mem, addr, max(size, 1))
    out: list[Leaf] = []

    def walk(path: str, off: int, ct: CType, tname: str,
             boff: int | None = None, bsize: int | None = None) -> None:
        if len(out) >= max_leaves:
            return
        if ct.is_char_array:
            s = raw[off: off + ct.size].split(b"\0", 1)[0].decode("utf-8", "replace")
            out.append(Leaf(path, s, f'"{s}"', tname))
        elif ct.is_scalar:
            span = (boff + bsize + 7) // 8 if bsize is not None and boff is not None else ct.size
            v = decode_scalar(raw[off: off + span], ct, boff, bsize)
            out.append(Leaf(path, v, text_of(v, ct), tname))
        elif ct.kind in ("struct", "union"):
            for mb in ct.members:
                if mb.bit_size is not None and mb.bit_offset is not None:
                    walk(f"{path}.{mb.name}", off + mb.offset, mb.ctype, mb.type_name,
                         mb.bit_offset - mb.offset * 8, mb.bit_size)
                else:
                    walk(f"{path}.{mb.name}", off + mb.offset, mb.ctype, mb.type_name)
        elif ct.kind == "array" and ct.dims:
            for i in range(ct.dims[0]):
                eoff, et, en = ct.element(i)
                walk(f"{path}[{i}]", off + eoff, et, en)

    walk(loc.expr, 0, loc.ctype, loc.type_name, loc.bit_offset, loc.bit_size)
    return out


def encode_scalar(value: float, ct: CType) -> bytes:
    """Número → bytes da memória, conforme o tipo (inverso de decode_scalar)."""
    if ct.encoding == "float":
        return struct.pack("<f" if ct.size == 4 else "<d", float(value))
    v = int(value)
    bits = 8 * ct.size
    if not -(1 << (bits - 1)) <= v < (1 << bits):
        raise ElfError(f"{value} não cabe em {ct.name} ({ct.size} bytes)")
    return (v & ((1 << bits) - 1)).to_bytes(ct.size, "little")


def write_scalar(mem: Any, loc: Location, value: float) -> None:
    """Escreve um escalar (campo de bits por leitura-modificação-escrita)."""
    from core.firmware.memory import write_bytes

    if not loc.ctype.is_scalar:
        raise ElfError(f"'{loc.expr}' é {loc.type_name}: escolha um campo ou elemento")
    if loc.bit_size is not None and loc.bit_offset is not None:
        addr, size = _span(loc)
        word = int.from_bytes(read_bytes(mem, addr, size), "little")
        mask = ((1 << loc.bit_size) - 1) << loc.bit_offset
        word = (word & ~mask) | ((int(value) << loc.bit_offset) & mask)
        write_bytes(mem, addr, word.to_bytes(size, "little"))
        return
    write_bytes(mem, loc.address, encode_scalar(value, loc.ctype))
