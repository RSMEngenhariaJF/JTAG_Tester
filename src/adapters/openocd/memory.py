"""Acesso à memória do alvo pelo OpenOCD — mesma interface usada pelos blocos.

``OpenOcdMemory`` oferece o que os blocos de FIRMWARE usam de ``pal.mem``
(``read_mem32``/``write_mem32``, ``read_block32``/``write_block32``, ``halt``,
``resume``, ``is_halted``, ``reset_system``, ``reset_and_halt``) sobre o
servidor TCL do OpenOCD. Pensado para ESP32 (fork openocd-esp32 da Espressif),
mas não depende do chip — o perfil (``core.target.profile``) diz o que vale.

Diferenças em relação ao ST-Link/pyOCD (esperadas; NÃO validadas em bancada):

* Xtensa (ESP32/S2/S3): o OpenOCD acessa a memória executando instruções no
  núcleo, que precisa estar parado. Em modo automático, se a leitura for
  recusada com "not halted", o adaptador passa a parar o núcleo em volta de
  cada acesso (``halt`` → lê → ``resume``) — a leitura fica intrusiva.
* Dois núcleos (ESP32, ESP32-S3): o OpenOCD expõe um alvo por núcleo
  (``esp32.cpu0``/``esp32.cpu1``, em grupo SMP). ``core`` escolhe qual fica
  como alvo atual (``targets <nome>``); memória é a mesma para os dois.
* ``read_core_register`` (índices do Cortex-M) não existe aqui de propósito:
  blocos que leem registradores do Cortex-M não devem rodar num ESP32. Use
  ``read_register("pc")`` pelo nome do registrador do OpenOCD.

Exemplo::

    with OpenOcdMemory(chip="esp32s3") as mem:     # OpenOCD já rodando
        mem.read_mem32(0x3FC88000)
        with mem.paused():                          # várias leituras coerentes
            a, b = mem.read_mem32(x), mem.read_mem32(y)
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import partial
from typing import TypeVar

from adapters.openocd.tcl import (
    DEFAULT_HOST,
    DEFAULT_TCL_PORT,
    OpenOcdError,
    OpenOcdTcl,
    as_list,
    parse_words,
)
from core.target.profile import TargetProfile, profile_for

_MASK32 = 0xFFFFFFFF
_BLOCK_WORDS = 1024                    # palavras por comando read_memory/write_memory
_HALT_TIMEOUT_S = 10.0
_RESET_TIMEOUT_S = 20.0
_CORE_NAME = re.compile(r"^[\w.\-]+$")
_HEX = re.compile(r"0x[0-9a-fA-F]+")

_T = TypeVar("_T")


def _unsupported(exc: OpenOcdError) -> bool:
    """O OpenOCD não conhece o comando (versão antiga: sem read_memory/write_memory)."""
    m = str(exc).lower()
    return "invalid command" in m or "unknown command" in m


def _not_halted(exc: OpenOcdError) -> bool:
    return "not halted" in str(exc).lower()


class OpenOcdMemory:
    """Adaptador de memória/execução sobre o servidor TCL do OpenOCD.

    Parâmetros
    ----------
    chip            : nome do chip para o perfil ("esp32", "esp32-s3", "esp32c3"...)
    host, port      : servidor TCL do OpenOCD (padrão 127.0.0.1:6666)
    core            : núcleo a usar — nome do alvo do OpenOCD ("esp32.cpu1") ou índice
                      em ``target names`` (0, 1); None = o atual do OpenOCD
    timeout_s       : tempo máximo por comando comum
    halt_for_access : True = sempre parar o núcleo para acessar a memória; False =
                      nunca; None = automático (para só se o OpenOCD exigir)
    tcl             : cliente já criado (testes)
    """

    def __init__(self, chip: str = "esp32", host: str = DEFAULT_HOST,
                 port: int = DEFAULT_TCL_PORT, core: str | int | None = None,
                 timeout_s: float = 5.0, halt_for_access: bool | None = None,
                 tcl: OpenOcdTcl | None = None) -> None:
        self.chip = chip
        self.target_profile: TargetProfile = profile_for(chip)
        self._tcl = tcl or OpenOcdTcl(host, port, timeout_s)
        self._core_request = core
        self._halt_policy = halt_for_access
        # Automático: chips sem acesso com o núcleo rodando descobrem na 1ª recusa.
        self._halt_needed = bool(halt_for_access)
        self._read_cmd: str | None = None      # "read_memory" | "mdw" (descoberto no uso)
        self._write_cmd: str | None = None     # "write_memory" | "mww"
        self._pause_depth = 0
        self._version = ""
        self._adapter = ""
        self._core = ""

    # ── Abrir / fechar ───────────────────────────────────────────────────

    def __enter__(self) -> OpenOcdMemory:
        self.open()
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def open(self) -> None:
        self._tcl.connect()
        self._version = (self._tcl.try_command("version") or "").strip()
        self._adapter = (self._tcl.try_command("adapter name") or "").strip()
        if self._core_request is not None:
            self.select_core(self._core_request)
        else:
            self._core = (self._tcl.try_command("target current") or "").strip()

    def close(self) -> None:
        self._tcl.close()

    # nomes usados pelo StLinkADIv5 (device service chama _open/_close)
    _open = open
    _close = close

    @property
    def tcl(self) -> OpenOcdTcl:
        return self._tcl

    def command(self, text: str, timeout_s: float | None = None) -> str:
        """Comando livre do OpenOCD (ex.: "esp appimage_offset", "flash banks")."""
        return self._tcl.command(text, timeout_s)

    @property
    def probe_description(self) -> str:
        partes = ["OpenOCD"]
        if self._version:
            partes.append(self._version.removeprefix("Open On-Chip Debugger").strip())
        if self._adapter:
            partes.append(f"— {self._adapter}")
        alvo = self.target_profile.name + (f" ({self._core})" if self._core else "")
        partes.append(f"— {alvo}")
        return " ".join(p for p in partes if p)

    # ── Núcleos ──────────────────────────────────────────────────────────

    def cores(self) -> list[str]:
        """Alvos (núcleos) declarados no OpenOCD, ex.: ["esp32.cpu0", "esp32.cpu1"]."""
        return as_list(self._tcl.command("target names"))

    @property
    def current_core(self) -> str:
        return self._core

    def select_core(self, core: str | int) -> str:
        """Torna `core` o alvo atual do OpenOCD (nome ou índice) e devolve o nome."""
        nomes = self.cores()
        if isinstance(core, int):
            if not 0 <= core < len(nomes):
                raise OpenOcdError(f"núcleo {core} não existe — o OpenOCD tem "
                                   f"{len(nomes)}: {', '.join(nomes) or '(nenhum)'}")
            nome = nomes[core]
        else:
            nome = core.strip()
            if not _CORE_NAME.match(nome):
                raise OpenOcdError(f"nome de núcleo inválido: '{core}'")
            if nomes and nome not in nomes:
                raise OpenOcdError(f"núcleo '{nome}' não existe — disponíveis: "
                                   f"{', '.join(nomes)}")
        self._tcl.command(f"targets {nome}")
        self._core = nome
        return nome

    # ── Execução ─────────────────────────────────────────────────────────

    def state(self) -> str:
        """Estado do núcleo atual: "halted", "running", "reset", "unknown"..."""
        st = self._tcl.try_command("[target current] curstate")
        if st:
            return st.strip()
        return _state_from_targets(self._tcl.command("targets"))

    def is_halted(self) -> bool:
        return self.state() == "halted"

    def halt(self) -> None:
        self._tcl.command("halt", _HALT_TIMEOUT_S)

    def resume(self) -> None:
        try:
            self._tcl.command("resume")
        except OpenOcdError as exc:
            if not _not_halted(exc):            # já rodando: nada a fazer
                raise

    def reset_system(self) -> None:
        """Reset do chip e o firmware volta a rodar (``reset run``)."""
        self._tcl.command("reset run", _RESET_TIMEOUT_S)

    def reset_and_halt(self) -> None:
        """Reset do chip com o núcleo parado no início (``reset halt``)."""
        self._tcl.command("reset halt", _RESET_TIMEOUT_S)

    @contextmanager
    def paused(self) -> Iterator[None]:
        """Núcleo parado dentro do bloco ``with`` (volta a rodar se estava rodando)."""
        if self._pause_depth:
            self._pause_depth += 1
            try:
                yield
            finally:
                self._pause_depth -= 1
            return
        parou = False
        if not self.is_halted():
            self.halt()
            parou = True
        self._pause_depth = 1
        try:
            yield
        finally:
            self._pause_depth = 0
            if parou:
                self.resume()

    def _access(self, fn: Callable[[], _T]) -> _T:
        """Executa `fn` respeitando a política de parar o núcleo para acessar memória."""
        if self._pause_depth or not self._halt_needed:
            try:
                return fn()
            except OpenOcdError as exc:
                if (self._pause_depth or self._halt_policy is False
                        or not _not_halted(exc)):
                    raise
                self._halt_needed = True        # automático: daqui em diante, para antes
        with self.paused():
            return fn()

    # ── Memória ──────────────────────────────────────────────────────────

    def read_mem32(self, addr: int) -> int:
        return self.read_block32(addr, 1)[0]

    def write_mem32(self, addr: int, value: int) -> None:
        self.write_block32(addr, [value])

    def read_block32(self, addr: int, count: int) -> list[int]:
        """`count` palavras de 32 bits a partir de `addr` (alinhado em 4)."""
        if count <= 0:
            return []
        _check_aligned(addr)
        out: list[int] = []
        while count:
            n = min(count, _BLOCK_WORDS)
            out += self._access(partial(self._read_chunk, addr, n))
            addr += 4 * n
            count -= n
        return out

    def write_block32(self, addr: int, words: list[int]) -> None:
        """Escreve palavras de 32 bits a partir de `addr` (alinhado em 4)."""
        _check_aligned(addr)
        vals = [int(w) & _MASK32 for w in words]
        for i in range(0, len(vals), _BLOCK_WORDS):
            chunk = vals[i: i + _BLOCK_WORDS]
            self._access(partial(self._write_chunk, addr + 4 * i, chunk))

    def _read_chunk(self, addr: int, n: int) -> list[int]:
        if self._read_cmd != "mdw":
            try:
                words = parse_words(self._tcl.command(f"read_memory 0x{addr:08X} 32 {n}"))
                self._read_cmd = "read_memory"
                return _expect(words, n, addr)
            except OpenOcdError as exc:
                if self._read_cmd == "read_memory" or not _unsupported(exc):
                    raise
                self._read_cmd = "mdw"          # OpenOCD < 0.12
        words = parse_words(self._tcl.command(f"mdw 0x{addr:08X} {n}"))
        return _expect(words, n, addr)

    def _write_chunk(self, addr: int, vals: list[int]) -> None:
        if self._write_cmd != "mww":
            lista = " ".join(f"0x{v:08X}" for v in vals)
            try:
                self._tcl.command(f"write_memory 0x{addr:08X} 32 {{{lista}}}")
                self._write_cmd = "write_memory"
                return
            except OpenOcdError as exc:
                if self._write_cmd == "write_memory" or not _unsupported(exc):
                    raise
                self._write_cmd = "mww"
        for i, v in enumerate(vals):
            self._tcl.command(f"mww 0x{addr + 4 * i:08X} 0x{v:08X}")

    # ── Registradores (por nome do OpenOCD) ──────────────────────────────

    def read_register(self, name: str) -> int:
        """Registrador do núcleo atual pelo nome do OpenOCD ("pc", "a1", "sp"...).

        Para o núcleo se preciso. Nomes dependem da arquitetura (Xtensa: pc, a0..a15,
        exccause, epc1...; RISC-V: pc, sp, mcause, mepc...).
        """
        if not _CORE_NAME.match(name):
            raise OpenOcdError(f"nome de registrador inválido: '{name}'")

        def ler() -> int:
            txt = self._tcl.try_command(f"[target current] get_reg {{{name}}}")
            if txt is None:
                txt = self._tcl.command(f"reg {name}")
            achados = _HEX.findall(txt)
            if not achados:
                raise OpenOcdError(f"registrador '{name}' sem valor na resposta: {txt!r}")
            return int(achados[-1], 16) & _MASK32

        with self.paused():
            return ler()


def _check_aligned(addr: int) -> None:
    if addr & 3:
        raise ValueError(f"endereço 0x{addr:08X} não alinhado em 4 bytes")


def _expect(words: list[int], n: int, addr: int) -> list[int]:
    if len(words) != n:
        raise OpenOcdError(f"leitura em 0x{addr:08X}: o OpenOCD devolveu {len(words)} "
                           f"palavra(s), esperado {n}")
    return [w & _MASK32 for w in words]


def _state_from_targets(text: str) -> str:
    """Estado do alvo atual na tabela do comando ``targets`` (linha com '*')."""
    for line in text.splitlines():
        tok = line.split()
        if tok and tok[0].endswith("*") and len(tok) >= 2:
            return tok[-1]
    return "unknown"

