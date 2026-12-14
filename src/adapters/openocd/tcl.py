"""Cliente do servidor TCL RPC do OpenOCD (porta 6666 por padrão).

Protocolo: cada comando é texto terminado pelo byte 0x1A; a resposta é o
resultado do comando, também terminado por 0x1A. O servidor não diz se o
comando falhou — o texto de erro volta como resultado. Por isso cada comando é
embrulhado em ``catch`` e a resposta chega como "OK <resultado>" ou
"ERR <mensagem>".

Funciona com o OpenOCD oficial e com o fork da Espressif (openocd-esp32),
usado com ESP-PROG ou com o USB-JTAG embutido (ESP32-S3/C3/C6/H2).

O OpenOCD é GPL-2.0: aqui ele é só um programa externo acessado por socket —
não é distribuído nem ligado ao código da plataforma.
"""

from __future__ import annotations

import socket

DEFAULT_HOST = "127.0.0.1"
DEFAULT_TCL_PORT = 6666
_EOT = b"\x1a"
_RECV = 65536


class OpenOcdError(RuntimeError):
    """Falha de comunicação com o OpenOCD ou comando recusado por ele."""


def _wrap(command: str) -> str:
    # if/catch devolvem o valor do último comando do ramo: "OK ..." ou "ERR ...".
    return (f"if {{[catch {{{command}}} _hbr_m]}} {{set _hbr_m \"ERR $_hbr_m\"}} "
            f"else {{set _hbr_m \"OK $_hbr_m\"}}")


class OpenOcdTcl:
    """Conexão com o servidor TCL do OpenOCD.

    Exemplo::

        with OpenOcdTcl() as ocd:
            ocd.command("halt")
            print(ocd.command("read_memory 0x3ffb0000 32 4"))
    """

    def __init__(self, host: str = DEFAULT_HOST, port: int = DEFAULT_TCL_PORT,
                 timeout_s: float = 5.0) -> None:
        self.host = host
        self.port = int(port)
        self.timeout_s = float(timeout_s)
        self._sock: socket.socket | None = None
        self._buf = b""

    # ── Conexão ──────────────────────────────────────────────────────────

    def connect(self) -> None:
        if self._sock is not None:
            return
        try:
            self._sock = socket.create_connection((self.host, self.port), self.timeout_s)
        except OSError as exc:
            raise OpenOcdError(
                f"OpenOCD não respondeu na porta {self.port} ({self.host}) — ele está rodando? "
                "Inicie o OpenOCD da Espressif com o .cfg da placa (ver docs/esp32_escopo.md)."
            ) from exc
        self._buf = b""

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            finally:
                self._sock = None
                self._buf = b""

    @property
    def connected(self) -> bool:
        return self._sock is not None

    def __enter__(self) -> OpenOcdTcl:
        self.connect()
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    # ── Comandos ─────────────────────────────────────────────────────────

    def raw(self, text: str, timeout_s: float | None = None) -> str:
        """Envia `text` como está e devolve a resposta (sem tratar erro do comando)."""
        if self._sock is None:
            self.connect()
        sock = self._sock
        assert sock is not None
        tmo = self.timeout_s if timeout_s is None else float(timeout_s)
        try:
            sock.settimeout(tmo)
            sock.sendall(text.encode("utf-8") + _EOT)
            while _EOT not in self._buf:
                chunk = sock.recv(_RECV)
                if not chunk:
                    self.close()
                    raise OpenOcdError("o OpenOCD fechou a conexão TCL (processo encerrado?)")
                self._buf += chunk
        except TimeoutError as exc:
            self.close()                    # resposta atrasada viria fora de ordem
            raise OpenOcdError(
                f"OpenOCD não respondeu em {tmo:g} s ao comando '{_short(text)}'") from exc
        except OSError as exc:
            self.close()
            raise OpenOcdError(f"erro na conexão com o OpenOCD: {exc}") from exc
        reply, _, self._buf = self._buf.partition(_EOT)
        return reply.decode("utf-8", errors="replace")

    def command(self, command: str, timeout_s: float | None = None) -> str:
        """Executa um comando do OpenOCD; OpenOcdError com a mensagem dele se falhar.

        O texto vai dentro de chaves de Tcl: deve ter chaves balanceadas.
        """
        reply = self.raw(_wrap(command), timeout_s)
        status, _, rest = reply.partition(" ")
        if status == "OK":
            return rest.strip()
        if status == "ERR":
            raise OpenOcdError(f"OpenOCD recusou '{_short(command)}': {rest.strip()}")
        # Sem o prefixo: servidor que não avaliou o embrulho (não deveria acontecer).
        raise OpenOcdError(f"resposta inesperada do OpenOCD a '{_short(command)}': "
                           f"{_short(reply)}")

    def try_command(self, command: str, timeout_s: float | None = None) -> str | None:
        """Como command(), mas devolve None se o OpenOCD recusar o comando."""
        try:
            return self.command(command, timeout_s)
        except OpenOcdError:
            if self._sock is None:          # conexão caiu: isso não é "comando recusado"
                raise
            return None


def _short(text: str, n: int = 80) -> str:
    t = " ".join(str(text).split())
    return t if len(t) <= n else t[: n - 1] + "…"


def parse_words(text: str) -> list[int]:
    """Números de uma resposta: "0x1 0x2" (read_memory) ou linhas do mdw.

    mdw: "0x3ffb0000: 12345678 9abcdef0 ..." — o endereço antes de ':' é ignorado
    e as palavras são hexadecimais sem prefixo.
    """
    out: list[int] = []
    for line in text.replace("{", " ").replace("}", " ").splitlines():
        if ":" in line:
            body = line.split(":", 1)[1]
            out += [int(w, 16) for w in body.split() if _is_hex(w)]
        else:
            out += [int(w, 0) for w in line.split() if _is_num(w)]
    return out


def _is_hex(w: str) -> bool:
    try:
        int(w, 16)
    except ValueError:
        return False
    return True


def _is_num(w: str) -> bool:
    try:
        int(w, 0)
    except ValueError:
        return False
    return True


def as_list(text: str) -> list[str]:
    """Lista Tcl simples (sem chaves aninhadas) → lista de str."""
    return text.replace("{", " ").replace("}", " ").split()


__all__ = ["DEFAULT_TCL_PORT", "OpenOcdError", "OpenOcdTcl", "as_list", "parse_words"]
