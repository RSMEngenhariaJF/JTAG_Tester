"""Leitura do .elf do firmware: símbolos, tipos (DWARF), linhas e segmentos.

Base de todos os blocos de análise de firmware (TESTES_PLATAFORMA/FIRMWARE).
Usa o pyelftools (dependência do pyOCD, domínio público).

Exemplo::

    img = FirmwareImage("firmware.elf")
    img.sha256                       # rastreabilidade: qual firmware foi analisado
    var = img.variable("g_sensor")   # Variable(name, address, ctype, type_name)
    img.where(0x08000150)            # "main+0x6 (demo.c:243)"
    for addr, data in img.load_segments():   # o que vai gravado na flash
        ...

Só endereços de 32 bits (Cortex-M). Variáveis que o compilador manteve só em
registrador não têm endereço fixo e não aparecem em ``variables``.
"""

from __future__ import annotations

import bisect
import hashlib
import io
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# DW_ATE_* (codificação de tipos base)
_ATE_BOOL, _ATE_FLOAT, _ATE_SIGNED, _ATE_SCHAR, _ATE_UNSIGNED, _ATE_UCHAR = 2, 4, 5, 6, 7, 8
_OP_ADDR, _OP_PLUS_UCONST = 0x03, 0x23
_QUALIFIERS = {"DW_TAG_typedef", "DW_TAG_const_type", "DW_TAG_volatile_type",
               "DW_TAG_restrict_type", "DW_TAG_atomic_type"}


class ElfError(Exception):
    """Arquivo ausente, sem símbolos ou expressão sem correspondência no .elf."""


@dataclass
class CType:
    """Tipo C resolvido (sem typedef/const/volatile).

    kind: "base" | "enum" | "pointer" | "array" | "struct" | "union" | "void" | "func"
    encoding (base/enum): "signed" | "unsigned" | "float" | "bool"
    """

    kind:      str
    name:      str
    size:      int
    encoding:  str = ""
    target:    CType | None = None          # apontado (pointer) ou elemento (array)
    target_name: str = ""
    dims:      list[int] = field(default_factory=list)       # array: contagem por dimensão
    members:   list[Member] = field(default_factory=list)    # struct/union
    enumerators: dict[int, str] = field(default_factory=dict)

    @property
    def is_scalar(self) -> bool:
        return self.kind in ("base", "enum", "pointer")

    @property
    def is_char_array(self) -> bool:
        t = self.target
        return (self.kind == "array" and len(self.dims) == 1 and t is not None
                and t.kind == "base" and t.size == 1 and "char" in t.name)

    def element(self, index: int) -> tuple[int, CType, str]:
        """(deslocamento, tipo, nome do tipo) do elemento `index` na 1ª dimensão."""
        if self.kind != "array" or self.target is None:
            raise ElfError(f"'{self.name}' não é vetor")
        if self.dims and self.dims[0] and not 0 <= index < self.dims[0]:
            raise ElfError(f"índice {index} fora de {self.name} (0..{self.dims[0] - 1})")
        if len(self.dims) > 1:                    # vetor de vetores: devolve a sub-dimensão
            sub = CType("array", "", 0, target=self.target, target_name=self.target_name,
                        dims=self.dims[1:])
            sub.size = self.target.size
            for d in sub.dims:
                sub.size *= d
            sub.name = f"{self.target_name}" + "".join(f"[{d}]" for d in sub.dims)
            return index * sub.size, sub, sub.name
        return index * self.target.size, self.target, self.target_name

    def member(self, name: str) -> Member:
        for m in self.members:
            if m.name == name:
                return m
        nomes = ", ".join(m.name for m in self.members) or "nenhum"
        raise ElfError(f"'{self.name}' não tem o campo '{name}' (há: {nomes})")


@dataclass
class Member:
    name:      str
    offset:    int                 # bytes desde o início da struct
    ctype:     CType
    type_name: str
    bit_offset: int | None = None  # campo de bits: bit desde o início da struct
    bit_size:   int | None = None


@dataclass(frozen=True)
class Variable:
    name:      str
    address:   int
    ctype:     CType
    type_name: str
    source:    str = ""            # unidade de compilação (arquivo .c)
    volatile:  bool = False        # a própria variável é volatile (não o apontado)


@dataclass(frozen=True)
class Symbol:
    name:    str
    address: int
    size:    int
    kind:    str                   # "FUNC" | "OBJECT" | "NOTYPE"
    absolute: bool = False         # SHN_ABS (ex.: _Min_Stack_Size do linker)


def _name(die: Any) -> str:
    a = die.attributes.get("DW_AT_name")
    if a is None:
        return ""
    v = a.value
    return v.decode("utf-8", "replace") if isinstance(v, bytes) else str(v)


def _ref(die: Any, attr: str) -> Any:
    return die.get_DIE_from_attribute(attr) if attr in die.attributes else None


def _uleb(data: list[int]) -> int:
    out, shift = 0, 0
    for b in data:
        out |= (b & 0x7F) << shift
        shift += 7
        if not b & 0x80:
            break
    return out


def _member_offset(die: Any) -> int:
    a = die.attributes.get("DW_AT_data_member_location")
    if a is None:
        return 0
    if isinstance(a.value, int):
        return a.value
    v = list(a.value)
    if v and v[0] == _OP_PLUS_UCONST:
        return _uleb(v[1:])
    return 0


def _location_addr(die: Any) -> int | None:
    a = die.attributes.get("DW_AT_location")
    if a is None or isinstance(a.value, int):
        return None
    v = list(a.value)
    if len(v) == 5 and v[0] == _OP_ADDR:
        return int.from_bytes(bytes(v[1:5]), "little")
    return None


def _top_volatile(die: Any) -> bool:
    """True se o tipo da variável tem volatile no nível de cima (typedef incluído)."""
    while die is not None and (die.tag in _QUALIFIERS or die.tag == "DW_TAG_typedef"):
        if die.tag == "DW_TAG_volatile_type":
            return True
        die = _ref(die, "DW_AT_type")
    return False


class _Types:
    """Converte DIEs de tipo em CType, com cache (tipos recursivos inclusive)."""

    def __init__(self, address_size: int) -> None:
        self._cache: dict[int, CType] = {}
        self._ptr = address_size

    def name_of(self, die: Any) -> str:
        """Nome do tipo como o programador escreveu (typedef preservado)."""
        if die is None:
            return "void"
        tag = die.tag
        if tag in ("DW_TAG_typedef", "DW_TAG_base_type"):
            return _name(die)
        if tag == "DW_TAG_const_type":
            return "const " + self.name_of(_ref(die, "DW_AT_type"))
        if tag == "DW_TAG_volatile_type":
            return "volatile " + self.name_of(_ref(die, "DW_AT_type"))
        if tag in ("DW_TAG_restrict_type", "DW_TAG_atomic_type"):
            return self.name_of(_ref(die, "DW_AT_type"))
        if tag == "DW_TAG_pointer_type":
            return self.name_of(_ref(die, "DW_AT_type")) + "*"
        if tag == "DW_TAG_structure_type":
            return "struct " + (_name(die) or "<anônima>")
        if tag == "DW_TAG_union_type":
            return "union " + (_name(die) or "<anônima>")
        if tag == "DW_TAG_enumeration_type":
            return "enum " + (_name(die) or "<anônimo>")
        if tag == "DW_TAG_array_type":
            dims = "".join(f"[{d}]" for d in self._dims(die))
            return self.name_of(_ref(die, "DW_AT_type")) + dims
        if tag == "DW_TAG_subroutine_type":
            return "função"
        return _name(die) or tag

    @staticmethod
    def _dims(die: Any) -> list[int]:
        dims = []
        for c in die.iter_children():
            if c.tag != "DW_TAG_subrange_type":
                continue
            if "DW_AT_count" in c.attributes and isinstance(c.attributes["DW_AT_count"].value, int):
                dims.append(c.attributes["DW_AT_count"].value)
            elif ("DW_AT_upper_bound" in c.attributes
                  and isinstance(c.attributes["DW_AT_upper_bound"].value, int)):
                dims.append(c.attributes["DW_AT_upper_bound"].value + 1)
            else:
                dims.append(0)                    # vetor flexível / tamanho desconhecido
        return dims

    def resolve(self, die: Any) -> CType:
        while die is not None and die.tag in _QUALIFIERS:
            die = _ref(die, "DW_AT_type")
        if die is None:
            return CType("void", "void", 0)
        key = die.offset
        if key in self._cache:
            return self._cache[key]
        tag = die.tag
        size_attr = die.attributes.get("DW_AT_byte_size")
        size = size_attr.value if size_attr is not None and isinstance(size_attr.value, int) else 0
        t = CType("void", self.name_of(die), size)
        self._cache[key] = t                       # antes dos filhos: tipos recursivos
        if tag == "DW_TAG_base_type":
            enc = die.attributes["DW_AT_encoding"].value
            t.kind = "base"
            t.encoding = {_ATE_BOOL: "bool", _ATE_FLOAT: "float", _ATE_SIGNED: "signed",
                          _ATE_SCHAR: "signed"}.get(enc, "unsigned")
        elif tag == "DW_TAG_enumeration_type":
            t.kind = "enum"
            for c in die.iter_children():
                if c.tag == "DW_TAG_enumerator":
                    t.enumerators[int(c.attributes["DW_AT_const_value"].value)] = _name(c)
            base = _ref(die, "DW_AT_type")
            if base is not None:
                t.encoding = self.resolve(base).encoding or "unsigned"
                t.size = t.size or self.resolve(base).size
            else:
                t.encoding = "signed" if any(v < 0 for v in t.enumerators) else "unsigned"
        elif tag == "DW_TAG_pointer_type":
            t.kind, t.encoding = "pointer", "unsigned"
            t.size = t.size or self._ptr
            tgt = _ref(die, "DW_AT_type")
            t.target_name = self.name_of(tgt)
            t.target = self.resolve(tgt) if tgt is not None else CType("void", "void", 0)
        elif tag == "DW_TAG_array_type":
            t.kind = "array"
            tgt = _ref(die, "DW_AT_type")
            t.target, t.target_name = self.resolve(tgt), self.name_of(tgt)
            t.dims = self._dims(die)
            n = 1
            for d in t.dims:
                n *= d
            t.size = t.size or n * t.target.size
        elif tag in ("DW_TAG_structure_type", "DW_TAG_union_type", "DW_TAG_class_type"):
            t.kind = "union" if tag == "DW_TAG_union_type" else "struct"
            for c in die.iter_children():
                if c.tag != "DW_TAG_member":
                    continue
                mt = _ref(c, "DW_AT_type")
                m = Member(_name(c), _member_offset(c), self.resolve(mt), self.name_of(mt))
                if "DW_AT_bit_size" in c.attributes:
                    m.bit_size = c.attributes["DW_AT_bit_size"].value
                    if "DW_AT_data_bit_offset" in c.attributes:        # DWARF 4+
                        m.bit_offset = c.attributes["DW_AT_data_bit_offset"].value
                    else:                                               # DWARF 2/3
                        storage = (c.attributes["DW_AT_byte_size"].value
                                   if "DW_AT_byte_size" in c.attributes else m.ctype.size)
                        msb = c.attributes.get("DW_AT_bit_offset")
                        m.bit_offset = (m.offset * 8 + storage * 8
                                        - (msb.value if msb else 0) - m.bit_size)
                    m.offset = m.bit_offset // 8
                t.members.append(m)
        elif tag == "DW_TAG_subroutine_type":
            t.kind = "func"
        return t


class FirmwareImage:
    """Um .elf carregado na memória (o arquivo não fica aberto)."""

    def __init__(self, path: Path | str) -> None:
        from elftools.elf.elffile import ELFFile

        self.path = Path(path)
        if not self.path.is_file():
            raise ElfError(f"Arquivo .elf não encontrado: {self.path}")
        self.data = self.path.read_bytes()
        self.sha256 = hashlib.sha256(self.data).hexdigest()
        try:
            self._elf = ELFFile(io.BytesIO(self.data))
        except Exception as exc:
            raise ElfError(f"{self.path.name} não é um ELF válido: {exc}") from exc
        if self._elf.elfclass != 32:
            raise ElfError(f"{self.path.name}: só ELF de 32 bits (Cortex-M)")
        self.symbols: dict[str, Symbol] = {}
        self._funcs: list[tuple[int, int, str]] = []     # (início, fim, nome) ordenado
        self._read_symbols()
        self._vars: dict[str, Variable] | None = None
        self._lines: tuple[list[int], list[tuple[str, int]]] | None = None
        self._types: _Types | None = None

    # ── Identificação ────────────────────────────────────────────────────

    @property
    def has_debug_info(self) -> bool:
        return bool(self._elf.has_dwarf_info()
                    and self._elf.get_section_by_name(".debug_info") is not None)

    @property
    def build_id(self) -> str:
        sec: Any = self._elf.get_section_by_name(".note.gnu.build-id")
        if sec is None:
            return ""
        for note in sec.iter_notes():
            if note["n_type"] == "NT_GNU_BUILD_ID":
                return str(note["n_desc"])
        return ""

    @property
    def entry(self) -> int:
        return int(self._elf.header["e_entry"])

    def identity(self) -> dict[str, str]:
        """Dados para o relatório (seção "Firmware analisado")."""
        d = {"arquivo": self.path.name, "sha256": self.sha256,
             "tamanho": f"{len(self.data)} bytes",
             "informacao_debug": "sim" if self.has_debug_info else "não (só símbolos)"}
        if self.build_id:
            d["build_id"] = self.build_id
        return d

    # ── Segmentos gravados ───────────────────────────────────────────────

    def load_segments(self) -> list[tuple[int, bytes]]:
        """(endereço físico, conteúdo) de cada segmento PT_LOAD com dados no arquivo.

        Usa o endereço de carga (LMA): a imagem de .data aparece onde é gravada
        (flash), não onde roda (RAM).
        """
        out = []
        for seg in self._elf.iter_segments():
            if seg["p_type"] == "PT_LOAD" and seg["p_filesz"] > 0:
                out.append((int(seg["p_paddr"]), seg.data()[: seg["p_filesz"]]))
        return sorted(out)

    # ── Símbolos e funções ───────────────────────────────────────────────

    def _read_symbols(self) -> None:
        tab: Any = self._elf.get_section_by_name(".symtab")
        if tab is None:
            raise ElfError(f"{self.path.name} não tem tabela de símbolos (.elf sem 'strip'?)")
        funcs = []
        for s in tab.iter_symbols():
            if not s.name or s["st_info"]["type"] in ("STT_FILE", "STT_SECTION"):
                continue
            kind = {"STT_FUNC": "FUNC", "STT_OBJECT": "OBJECT"}.get(s["st_info"]["type"],
                                                                     "NOTYPE")
            addr = int(s["st_value"])
            if kind == "FUNC":
                addr &= ~1                                  # bit Thumb
                funcs.append((addr, addr + max(int(s["st_size"]), 1), s.name))
            sym = Symbol(s.name, addr, int(s["st_size"]), kind, s["st_shndx"] == "SHN_ABS")
            if s.name not in self.symbols or s["st_info"]["bind"] == "STB_GLOBAL":
                self.symbols[s.name] = sym
        self._funcs = sorted(funcs)
        self._func_starts = [f[0] for f in self._funcs]

    def symbol(self, name: str) -> Symbol | None:
        return self.symbols.get(name)

    def function_at(self, addr: int) -> tuple[str, int] | None:
        """(função, deslocamento) que contém `addr`, ou None."""
        addr &= ~1
        i = bisect.bisect_right(self._func_starts, addr) - 1
        if i >= 0:
            start, end, name = self._funcs[i]
            if start <= addr < end:
                return name, addr - start
        return None

    def functions(self) -> list[tuple[int, int, str]]:
        return list(self._funcs)

    # ── Linhas de código ─────────────────────────────────────────────────

    def _build_lines(self) -> tuple[list[int], list[tuple[str, int]]]:
        rows: list[tuple[int, str, int]] = []
        if self.has_debug_info:
            dwarf = self._elf.get_dwarf_info()
            for cu in dwarf.iter_CUs():
                lp = dwarf.line_program_for_CU(cu)
                if lp is None:
                    continue
                files = lp["file_entry"]
                base = 0 if lp.header["version"] >= 5 else 1
                for entry in lp.get_entries():
                    st = entry.state
                    if st is None or st.end_sequence:
                        continue
                    idx = st.file - base
                    fname = (files[idx].name.decode("utf-8", "replace")
                             if 0 <= idx < len(files) else "?")
                    rows.append((int(st.address), Path(fname).name, int(st.line)))
        rows.sort()
        return [r[0] for r in rows], [(r[1], r[2]) for r in rows]

    def line_at(self, addr: int) -> tuple[str, int] | None:
        """(arquivo, linha) da instrução em `addr`, pela tabela de linhas do DWARF."""
        if self._lines is None:
            self._lines = self._build_lines()
        addrs, info = self._lines
        addr &= ~1
        i = bisect.bisect_right(addrs, addr) - 1
        if i < 0 or self.function_at(addr) is None:
            return None
        return info[i]

    def where(self, addr: int) -> str:
        """Texto legível: "main+0x6 (demo.c:243)" ou o endereço em hexa."""
        f = self.function_at(addr)
        text = f"{f[0]}+0x{f[1]:X}" if f and f[1] else (f[0] if f else f"0x{addr:08X}")
        ln = self.line_at(addr)
        return f"{text} ({ln[0]}:{ln[1]})" if ln else text

    # ── Variáveis (DWARF) ────────────────────────────────────────────────

    def _read_variables(self) -> dict[str, Variable]:
        out: dict[str, Variable] = {}
        if not self.has_debug_info:
            for s in self.symbols.values():          # sem DWARF: objetos como inteiros
                if s.kind == "OBJECT" and s.size:
                    enc_t = (CType("base", f"uint{s.size * 8}_t", s.size, "unsigned")
                             if s.size in (1, 2, 4, 8) else
                             CType("array", f"uint8_t[{s.size}]", s.size,
                                   target=CType("base", "uint8_t", 1, "unsigned"),
                                   target_name="uint8_t", dims=[s.size]))
                    out[s.name] = Variable(s.name, s.address, enc_t, enc_t.name)
            return out
        dwarf = self._elf.get_dwarf_info()
        for cu in dwarf.iter_CUs():
            if self._types is None:
                self._types = _Types(cu.header["address_size"])
            src = Path(_name(cu.get_top_DIE())).name
            for die in cu.iter_DIEs():
                if die.tag != "DW_TAG_variable":
                    continue
                addr = _location_addr(die)
                if addr is None:
                    continue
                decl = _ref(die, "DW_AT_specification") or _ref(die, "DW_AT_abstract_origin")
                named = die if "DW_AT_name" in die.attributes else decl
                typed = die if "DW_AT_type" in die.attributes else decl
                if named is None or typed is None:
                    continue
                tdie = _ref(typed, "DW_AT_type")
                var = Variable(_name(named), addr, self._types.resolve(tdie),
                               self._types.name_of(tdie), src, _top_volatile(tdie))
                key = var.name
                if key in out and out[key].address != addr:      # static homônima
                    key = f"{src}::{var.name}"
                out.setdefault(key, var)
        return out

    def return_types(self) -> dict[str, str]:
        """Tipo de retorno de cada função com DWARF ("" = void), como o programador escreveu."""
        out: dict[str, str] = {}
        if not self.has_debug_info:
            return out
        dwarf = self._elf.get_dwarf_info()
        for cu in dwarf.iter_CUs():
            if self._types is None:
                self._types = _Types(cu.header["address_size"])
            for die in cu.iter_DIEs():
                if die.tag != "DW_TAG_subprogram":
                    continue
                decl = _ref(die, "DW_AT_specification") or _ref(die, "DW_AT_abstract_origin")
                named = die if "DW_AT_name" in die.attributes else decl
                if named is None:
                    continue
                typed = die if "DW_AT_type" in die.attributes else decl
                tdie = _ref(typed, "DW_AT_type") if typed is not None else None
                out.setdefault(_name(named), self._types.name_of(tdie) if tdie is not None else "")
        return out

    @property
    def variables(self) -> dict[str, Variable]:
        if self._vars is None:
            self._vars = self._read_variables()
        return self._vars

    def variable(self, name: str) -> Variable:
        v = self.variables.get(name)
        if v is None:
            parecidas = [n for n in self.variables if name.lower() in n.lower()][:8]
            dica = f" (parecidas: {', '.join(parecidas)})" if parecidas else ""
            raise ElfError(f"variável '{name}' não está no .elf{dica}")
        return v
