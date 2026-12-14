"""Adaptador OpenOCD (servidor TCL) contra um servidor falso — sem hardware.

O servidor falso entende o embrulho ``catch`` do cliente e um subconjunto dos
comandos do OpenOCD (read_memory/mdw, write_memory/mww, halt, resume, reset,
targets, curstate, get_reg/reg), com dois núcleos como no ESP32.
"""

from __future__ import annotations

import re
import socket
import socketserver
import sys
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from adapters.openocd import OpenOcdError, OpenOcdMemory, OpenOcdTcl, launch_openocd
from adapters.openocd.launcher import find_openocd
from adapters.openocd.tcl import parse_words
from core.firmware.memory import read_bytes, write_bytes
from core.target.profile import profile_of

_WRAP = re.compile(r'^if \{\[catch \{(.*)\} _hbr_m\]\} \{set _hbr_m "ERR \$_hbr_m"\} '
                   r'else \{set _hbr_m "OK \$_hbr_m"\}$', re.S)


class FakeError(Exception):
    pass


class FakeOpenOcd:
    """Estado de um OpenOCD de mentira com dois núcleos Xtensa."""

    def __init__(self) -> None:
        self.mem: dict[int, int] = {}
        self.read_hook: Callable[[int], int] | None = None
        self.targets = ["esp32.cpu0", "esp32.cpu1"]
        self.current = "esp32.cpu0"
        self.halted = False
        self.has_read_memory = True
        self.has_curstate = True
        self.needs_halt = False          # Xtensa: memória só com o núcleo parado
        self.short_read = False
        self.silent = False              # não responde (testa timeout)
        self.drop = False                # fecha a conexão ao receber comando
        self.log: list[str] = []
        self.pc = 0x400D1234

    # memória
    def rd(self, addr: int) -> int:
        if self.read_hook is not None:
            return self.read_hook(addr) & 0xFFFFFFFF
        return self.mem.get(addr, 0)

    def _check_halt(self) -> None:
        if self.needs_halt and not self.halted:
            raise FakeError(f"[{self.current}] target not halted")

    def run(self, cmd: str) -> str:
        self.log.append(cmd)
        tok = cmd.split()
        if cmd == "version":
            return "Open On-Chip Debugger v0.12.0-esp32-20240318 (2024-03-18-18:25)"
        if cmd == "adapter name":
            return "esp_usb_jtag"
        if cmd == "target current":
            return self.current
        if cmd == "target names":
            return " ".join(self.targets)
        if tok[0] == "targets":
            if len(tok) == 1:
                rows = [f" {i}{'*' if t == self.current else ' '} {t:18} esp32 little "
                        f"{t:18} {'halted' if self.halted else 'running'}"
                        for i, t in enumerate(self.targets)]
                return "    TargetName Type Endian TapName State\n--  ---\n" + "\n".join(rows)
            if tok[1] not in self.targets:
                raise FakeError(f"Target: {tok[1]} is unknown, try one of:")
            self.current = tok[1]
            return ""
        if cmd == "[target current] curstate":
            if not self.has_curstate:
                raise FakeError('invalid command name "curstate"')
            return "halted" if self.halted else "running"
        if cmd == "halt":
            self.halted = True
            return ""
        if cmd == "resume":
            if not self.halted:
                raise FakeError("target not halted")
            self.halted = False
            return ""
        if cmd in ("reset run", "reset halt"):
            self.halted = cmd == "reset halt"
            return ""
        if tok[0] == "read_memory":
            if not self.has_read_memory:
                raise FakeError('invalid command name "read_memory"')
            self._check_halt()
            addr, n = int(tok[1], 0), int(tok[3])
            if self.short_read:
                n -= 1
            return " ".join(f"0x{self.rd(addr + 4 * i):x}" for i in range(n))
        if tok[0] == "mdw":
            self._check_halt()
            addr, n = int(tok[1], 0), int(tok[2])
            linhas = []
            for i in range(0, n, 4):
                ws = " ".join(f"{self.rd(addr + 4 * j):08x}" for j in range(i, min(n, i + 4)))
                linhas.append(f"0x{addr + 4 * i:08x}: {ws} ")
            return "\n".join(linhas)
        if tok[0] == "write_memory":
            if not self.has_read_memory:
                raise FakeError('invalid command name "write_memory"')
            self._check_halt()
            addr = int(tok[1], 0)
            vals = cmd.split("{", 1)[1].rstrip("}").split()
            for i, v in enumerate(vals):
                self.mem[addr + 4 * i] = int(v, 0)
            return ""
        if tok[0] == "mww":
            self._check_halt()
            self.mem[int(tok[1], 0)] = int(tok[2], 0)
            return ""
        if cmd == "[target current] get_reg {pc}":
            self._check_halt()
            return f"pc 0x{self.pc:08x}"
        if cmd == "falha":
            raise FakeError("algo deu errado")
        raise FakeError(f'invalid command name "{tok[0]}"')


class _Handler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        fake: FakeOpenOcd = self.server.fake  # type: ignore[attr-defined]
        buf = b""
        while True:
            try:
                data = self.request.recv(65536)
            except OSError:
                return
            if not data:
                return
            buf += data
            while b"\x1a" in buf:
                raw, _, buf = buf.partition(b"\x1a")
                if fake.drop:
                    return
                if fake.silent:
                    continue
                text = raw.decode()
                m = _WRAP.match(text)
                if m:
                    try:
                        reply = "OK " + fake.run(m.group(1))
                    except FakeError as exc:
                        reply = "ERR " + str(exc)
                else:
                    reply = "raw:" + text
                self.request.sendall(reply.encode() + b"\x1a")


@pytest.fixture
def fake() -> Iterator[tuple[FakeOpenOcd, int]]:
    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Handler)
    srv.daemon_threads = True
    srv.fake = FakeOpenOcd()  # type: ignore[attr-defined]
    th = threading.Thread(target=srv.serve_forever, args=(0.05,), daemon=True)
    th.start()
    try:
        yield srv.fake, srv.server_address[1]  # type: ignore[attr-defined]
    finally:
        srv.shutdown()
        srv.server_close()


def _mem(port: int, **kw) -> OpenOcdMemory:
    m = OpenOcdMemory(kw.pop("chip", "esp32"), port=port, timeout_s=kw.pop("timeout_s", 2.0),
                      **kw)
    m.open()
    return m


# ── Cliente TCL ──────────────────────────────────────────────────────────────

def test_tcl_comando_e_erro(fake):
    _f, port = fake
    with OpenOcdTcl(port=port) as ocd:
        assert ocd.command("target names") == "esp32.cpu0 esp32.cpu1"
        assert ocd.raw("qualquer") == "raw:qualquer"
        with pytest.raises(OpenOcdError, match="algo deu errado"):
            ocd.command("falha")
        assert ocd.try_command("falha") is None
        assert ocd.connected                       # erro de comando não derruba a conexão


def test_sem_openocd_mensagem_clara():
    with socket.socket() as s:                     # porta livre e fechada
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    with pytest.raises(OpenOcdError, match=rf"não respondeu na porta {port}.*rodando"):
        OpenOcdTcl(port=port, timeout_s=0.5).connect()


def test_timeout_sem_resposta(fake):
    f, port = fake
    f.silent = True
    ocd = OpenOcdTcl(port=port, timeout_s=0.3)
    with pytest.raises(OpenOcdError, match=r"não respondeu em 0\.3 s"):
        ocd.command("version")
    assert not ocd.connected


def test_conexao_fechada_pelo_openocd(fake):
    f, port = fake
    f.drop = True
    ocd = OpenOcdTcl(port=port, timeout_s=1.0)
    with pytest.raises(OpenOcdError, match="fechou a conexão"):
        ocd.command("version")
    with pytest.raises(OpenOcdError):            # try_command não mascara queda de conexão
        OpenOcdTcl(port=port, timeout_s=1.0).try_command("version")


def test_parse_words_read_memory_e_mdw():
    assert parse_words("0x1 0xdeadbeef") == [1, 0xDEADBEEF]
    assert parse_words("0x3ffb0000: 00000001 0000000a \n0x3ffb0008: ffffffff ") == [
        1, 10, 0xFFFFFFFF]


# ── Memória ──────────────────────────────────────────────────────────────────

def test_leitura_escrita(fake):
    f, port = fake
    f.mem[0x3FFB0000] = 0x12345678
    with OpenOcdMemory("esp32s3", port=port) as m:
        assert m.read_mem32(0x3FFB0000) == 0x12345678
        m.write_mem32(0x3FFB0004, 0x1_CAFEBABE)          # mascarado em 32 bits
        assert f.mem[0x3FFB0004] == 0xCAFEBABE
        m.write_block32(0x3FFB0100, [1, 2, 3])
        assert m.read_block32(0x3FFB0100, 3) == [1, 2, 3]
        assert m.read_block32(0x3FFB0100, 0) == []
    assert any(c.startswith("read_memory 0x3FFB0000 32 1") for c in f.log)
    assert any(c.startswith("write_memory 0x3FFB0100 32 {0x00000001") for c in f.log)


def test_bloco_grande_dividido(fake):
    f, port = fake
    f.read_hook = lambda a: a
    m = _mem(port)
    ws = m.read_block32(0x3FFB0000, 1500)
    assert ws == [0x3FFB0000 + 4 * i for i in range(1500)]
    assert sum(c.startswith("read_memory") for c in f.log) == 2


def test_desalinhado_e_bytes(fake):
    f, port = fake
    f.mem[0x3FFB0000] = 0x44332211
    f.mem[0x3FFB0004] = 0x88776655
    m = _mem(port)
    with pytest.raises(ValueError, match="alinhado"):
        m.read_mem32(0x3FFB0001)
    assert read_bytes(m, 0x3FFB0002, 4) == bytes([0x33, 0x44, 0x55, 0x66])
    write_bytes(m, 0x3FFB0003, b"\xAA")
    assert f.mem[0x3FFB0000] == 0xAA332211


def test_fallback_mdw_mww_openocd_antigo(fake):
    f, port = fake
    f.has_read_memory = False
    f.read_hook = lambda a: a ^ 0xFFFF
    m = _mem(port)
    assert m.read_block32(0x1000, 6) == [(0x1000 + 4 * i) ^ 0xFFFF for i in range(6)]
    m.write_block32(0x2000, [7, 8])
    assert f.mem == {0x2000: 7, 0x2004: 8}
    f.log.clear()
    m.read_mem32(0x1000)
    assert f.log == ["mdw 0x00001000 1"]             # lembra que read_memory não existe


def test_resposta_com_palavras_faltando(fake):
    f, port = fake
    f.short_read = True
    with pytest.raises(OpenOcdError, match="devolveu 3 palavra"):
        _mem(port).read_block32(0x1000, 4)


def test_leitura_do_elf_pelo_openocd(fake):
    """Cadeia dos blocos (locate/read_scalar) sobre o adaptador: mesma coisa que no ST-Link."""
    from core.firmware.elf import FirmwareImage
    from core.firmware.expr import locate, read_scalar
    from sim.firmware_target import FirmwareTarget

    img = FirmwareImage(Path(__file__).resolve().parents[2] / "firmware_demo" / "demo.elf")
    tgt = FirmwareTarget(img)
    f, port = fake
    f.read_hook = tgt.read_mem32
    m = _mem(port)
    assert read_scalar(m, locate(img, "g_temp_c", m)) == pytest.approx(25.5)
    assert read_scalar(m, locate(img, "g_sensor_ptr->milivolts", m)) == 3300


# ── Execução ─────────────────────────────────────────────────────────────────

def test_halt_resume_estado(fake):
    _f, port = fake
    m = _mem(port)
    assert not m.is_halted()
    m.halt()
    assert m.is_halted() and m.state() == "halted"
    m.resume()
    assert not m.is_halted()
    m.resume()                                     # já rodando: não é erro


def test_estado_pela_tabela_targets(fake):
    f, port = fake
    f.has_curstate = False
    f.halted = True
    m = _mem(port, core=1)
    assert m.state() == "halted"
    f.halted = False
    assert not m.is_halted()


def test_resets(fake):
    f, port = fake
    m = _mem(port)
    m.reset_and_halt()
    assert m.is_halted()
    m.reset_system()
    assert not m.is_halted()
    assert "reset halt" in f.log and "reset run" in f.log


def test_acesso_para_o_nucleo_quando_exigido(fake):
    """Xtensa: memória só com o núcleo parado — modo automático para e volta a rodar."""
    f, port = fake
    f.needs_halt = True
    f.mem[0x3FFB0000] = 42
    m = _mem(port)
    assert m.read_mem32(0x3FFB0000) == 42
    assert not f.halted                            # voltou a rodar
    f.log.clear()
    m.write_mem32(0x3FFB0000, 43)                  # já sabe: para antes, sem tentar
    assert f.mem[0x3FFB0000] == 43 and not f.halted
    assert [c for c in f.log if c in ("halt", "resume")] == ["halt", "resume"]
    assert not any("not halted" in c for c in f.log)


def test_paused_agrupa_leituras(fake):
    f, port = fake
    f.needs_halt = True
    m = _mem(port, halt_for_access=True)
    with m.paused():
        m.read_block32(0, 2)
        m.read_mem32(8)
        assert f.halted
    assert not f.halted
    assert f.log.count("halt") == 1 and f.log.count("resume") == 1


def test_sem_parar_nucleo_erro_e_repassado(fake):
    f, port = fake
    f.needs_halt = True
    m = _mem(port, halt_for_access=False)
    with pytest.raises(OpenOcdError, match="not halted"):
        m.read_mem32(0)
    assert "halt" not in f.log


def test_registrador_por_nome(fake):
    f, port = fake
    m = _mem(port)
    assert m.read_register("pc") == 0x400D1234
    assert not f.halted                            # parou só para ler
    with pytest.raises(OpenOcdError, match="inválido"):
        m.read_register("pc; shutdown")


# ── Dois núcleos ─────────────────────────────────────────────────────────────

def test_escolha_de_nucleo(fake):
    f, port = fake
    m = _mem(port, core=1)
    assert m.current_core == "esp32.cpu1" and f.current == "esp32.cpu1"
    assert m.cores() == ["esp32.cpu0", "esp32.cpu1"]
    assert m.select_core("esp32.cpu0") == "esp32.cpu0"
    assert f.current == "esp32.cpu0"
    with pytest.raises(OpenOcdError, match="núcleo 2 não existe"):
        m.select_core(2)
    with pytest.raises(OpenOcdError, match="não existe — disponíveis"):
        m.select_core("esp32.cpu7")
    with pytest.raises(OpenOcdError, match="inválido"):
        m.select_core("cpu0}; shutdown {")


def test_nucleo_atual_e_descricao(fake):
    _f, port = fake
    m = _mem(port, chip="esp32-s3")
    assert m.current_core == "esp32.cpu0"
    d = m.probe_description
    assert "OpenOCD" in d and "esp_usb_jtag" in d and "ESP32-S3 (esp32.cpu0)" in d
    assert profile_of(m).family == "esp32s3"


# ── Inicialização do OpenOCD ─────────────────────────────────────────────────

def test_openocd_nao_instalado(monkeypatch, tmp_path):
    monkeypatch.delenv("OPENOCD_ESP32", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(OpenOcdError, match="OPENOCD_ESP32"):
        find_openocd()
    with pytest.raises(OpenOcdError, match="não encontrado em"):
        find_openocd(str(tmp_path / "nao_existe.exe"))


def test_openocd_pela_variavel_de_ambiente(monkeypatch, tmp_path):
    exe = tmp_path / "openocd.exe"
    exe.write_bytes(b"")
    monkeypatch.setenv("OPENOCD_ESP32", str(tmp_path))
    assert find_openocd() == exe


def test_openocd_termina_antes_da_porta(tmp_path):
    """Executável que sai na hora (aqui, o Python recusando "-f"): erro com o log."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    with pytest.raises(OpenOcdError, match=r"terminou .* antes de abrir a porta"):
        launch_openocd("board/esp32s3-builtin.cfg", sys.executable, tcl_port=port,
                       log_path=tmp_path / "ocd.log", wait_s=10)


def test_porta_ocupada(fake, tmp_path):
    _f, port = fake
    with pytest.raises(OpenOcdError, match="já está em uso"):
        launch_openocd("x.cfg", sys.executable, tcl_port=port, log_path=tmp_path / "l.log")
