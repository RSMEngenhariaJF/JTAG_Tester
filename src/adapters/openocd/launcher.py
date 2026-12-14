"""Inicia o OpenOCD (fork da Espressif) como processo externo, se o usuário quiser.

Nada é baixado nem distribuído com a plataforma: o executável é o que estiver
instalado na máquina (instalação pela TI — ferramenta nova exige aprovação).
Ordem de busca: parâmetro ``openocd_path``, variável de ambiente
``OPENOCD_ESP32``, ``openocd`` no PATH.

O OpenOCD é GPL-2.0; aqui ele roda como programa separado (subprocesso +
socket TCL), sem ser ligado ao código nem empacotado no instalador.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from adapters.openocd.tcl import DEFAULT_TCL_PORT, OpenOcdError

ENV_VAR = "OPENOCD_ESP32"


def find_openocd(openocd_path: str | None = None) -> Path:
    """Caminho do executável do OpenOCD; OpenOcdError com orientação se não achar."""
    for cand in (openocd_path, os.environ.get(ENV_VAR)):
        if cand:
            p = Path(cand)
            if p.is_dir():
                for nome in ("openocd.exe", "openocd", "bin/openocd.exe", "bin/openocd"):
                    if (p / nome).is_file():
                        return p / nome
            if p.is_file():
                return p
            raise OpenOcdError(f"OpenOCD não encontrado em '{cand}'")
    achado = shutil.which("openocd")
    if achado:
        return Path(achado)
    raise OpenOcdError(
        f"OpenOCD não encontrado: defina a variável {ENV_VAR} com o caminho do openocd "
        "da Espressif (openocd-esp32) ou coloque-o no PATH. A instalação é feita pela TI.")


@dataclass
class OpenOcdProcess:
    """Processo do OpenOCD iniciado por launch_openocd (pare com stop() ou ``with``)."""

    popen: subprocess.Popen[bytes]
    log_path: Path
    tcl_port: int

    @property
    def running(self) -> bool:
        return self.popen.poll() is None

    def log_tail(self, lines: int = 15) -> str:
        try:
            txt = self.log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""
        return "\n".join(txt.splitlines()[-lines:])

    def stop(self, timeout_s: float = 5.0) -> None:
        if self.popen.poll() is None:
            self.popen.terminate()
            try:
                self.popen.wait(timeout_s)
            except subprocess.TimeoutExpired:
                self.popen.kill()
                self.popen.wait(timeout_s)

    def __enter__(self) -> OpenOcdProcess:
        return self

    def __exit__(self, *_: object) -> None:
        self.stop()


def _port_open(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), 0.3):
            return True
    except OSError:
        return False


def launch_openocd(board_cfg: str | list[str] | tuple[str, ...],
                   openocd_path: str | None = None, *,
                   tcl_port: int = DEFAULT_TCL_PORT, scripts_dir: str | None = None,
                   extra_args: tuple[str, ...] = (), log_path: str | Path | None = None,
                   wait_s: float = 15.0, host: str = "127.0.0.1") -> OpenOcdProcess:
    """Inicia o OpenOCD e espera a porta TCL abrir.

    ``board_cfg``: um .cfg (vira ``-f <cfg>``, ex. "board/esp32s3-builtin.cfg") ou a
    lista completa de argumentos (ex. ``TargetProfile.openocd_args``:
    ``("-f", "interface/ftdi/esp32_devkitj_v1.cfg", "-f", "target/esp32.cfg")``).
    A saída do OpenOCD vai para ``log_path`` (padrão: pasta temporária).
    """
    exe = find_openocd(openocd_path)
    if _port_open(host, tcl_port):
        raise OpenOcdError(f"a porta {tcl_port} já está em uso — já há um OpenOCD rodando? "
                           "Use-o direto (OpenOcdMemory) ou encerre-o antes.")
    args: list[str] = [str(exe)]
    if scripts_dir:
        args += ["-s", scripts_dir]
    args += ["-f", board_cfg] if isinstance(board_cfg, str) else list(board_cfg)
    if tcl_port != DEFAULT_TCL_PORT:
        args += ["-c", f"tcl port {tcl_port}"]
    args += list(extra_args)

    log = Path(log_path) if log_path else Path(tempfile.gettempdir()) / "openocd_esp32.log"
    with open(log, "wb") as fh:
        try:
            popen = subprocess.Popen(args, stdout=fh, stderr=subprocess.STDOUT,
                                     stdin=subprocess.DEVNULL)
        except OSError as exc:
            raise OpenOcdError(f"não foi possível iniciar o OpenOCD ({exe}): {exc}") from exc
    proc = OpenOcdProcess(popen, log, tcl_port)

    fim = time.monotonic() + wait_s
    while time.monotonic() < fim:
        if popen.poll() is not None:
            raise OpenOcdError(
                f"o OpenOCD terminou (código {popen.returncode}) antes de abrir a porta "
                f"{tcl_port}. Placa ligada? .cfg certo? Últimas linhas do log "
                f"({log}):\n{proc.log_tail()}")
        if _port_open(host, tcl_port):
            return proc
        time.sleep(0.2)
    proc.stop()
    raise OpenOcdError(f"o OpenOCD não abriu a porta {tcl_port} em {wait_s:g} s. Log ({log}):"
                       f"\n{proc.log_tail()}")
