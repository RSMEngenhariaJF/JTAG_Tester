"""Decodificação completa do fluxo ITM/DWT recebido pelo SWO (ARMv7-M, apêndice D4).

Pacotes tratados:

- estímulo (software): porta 0-31, 1/2/4 bytes — printf e marcadores do firmware;
- fonte de hardware (DWT): 1 = trace de exceções (entrada/saída/retorno),
  2 = amostra periódica de PC, 8-23 = trace de dados (PC, deslocamento de
  endereço e valor lido/escrito, por comparador);
- carimbo de tempo local (formatos 1 e 2), sincronismo e overflow;
  extensão e carimbo global são reconhecidos e descartados.

Cada evento sai com ``t`` em tiques de carimbo (ciclos do núcleo divididos pelo
prescaler do ITM). O carimbo local vem depois dos pacotes a que se refere: os
eventos ainda sem carimbo recebem o valor do próximo (precisão de um pacote).
Sem carimbos ligados, os eventos saem na hora, com ``t`` = 0.

Proteção contra bytes perdidos no transporte (linha SWO / sonda): um byte a
menos desalinha o fluxo até o próximo pacote. Com ``max_delta`` (amostragem de
PC ligada, há pacote a cada período), um carimbo maior que o limite é tratado
como corrompido e não soma tempo; com ``ports``, estímulos em portas não
ligadas são descartados. Os dois casos são contados em ``corrupt``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar

EXC_ACTIONS = {1: "entra", 2: "sai", 3: "retorna"}


@dataclass
class ItmEvent:
    kind:   str          # estimulo | excecao | pc | dormindo | dado_pc | dado_endereco |
    #                      dado_valor | overflow | corrompido (trecho perdido no transporte)
    t:      int = 0
    port:   int = 0      # porta de estímulo ou comparador do DWT
    value:  int = 0      # PC, valor, deslocamento de endereço ou nº da exceção
    size:   int = 0
    data:   bytes = b""
    action: str = ""     # exceção: entra/sai/retorna; dado: leitura/escrita


class ItmStream:
    """Decodificador incremental: ``feed(bytes)`` -> eventos já com carimbo."""

    _SIZES: ClassVar[dict[int, int]] = {1: 1, 2: 2, 3: 4}

    def __init__(self, timestamps: bool = True, max_delta: int = 0,
                 ports: int | None = None) -> None:
        self.timestamps = timestamps
        self.max_delta = max_delta
        self.ports = ports
        self.corrupt = 0
        self.t = 0
        self.overflows = 0
        self.bytes = 0
        self._pending: list[ItmEvent] = []
        self._need = 0
        self._hdr = 0
        self._buf = bytearray()
        self._lts: list[int] | None = None
        self._skip_cont = False
        self._zeros = 0
        self.resyncs = 0

    # ── Entrada ──────────────────────────────────────────────────────────

    def feed(self, data: bytes) -> list[ItmEvent]:
        out: list[ItmEvent] = []
        for b in data:
            self.bytes += 1
            if b == 0x00:
                self._zeros += 1
            else:
                if b == 0x80 and self._zeros >= 5:          # sincronismo: realinha o fluxo
                    if self._need or self._lts is not None or self._skip_cont:
                        self.resyncs += 1
                    self._need, self._lts, self._skip_cont = 0, None, False
                    self._zeros = 0
                    continue
                self._zeros = 0
            if self._need:
                self._buf.append(b)
                self._need -= 1
                if not self._need:
                    ev = self._source()
                    if ev is not None and ev.kind == "estimulo" and self.ports is not None \
                            and not self.ports >> ev.port & 1:
                        self._corrupted(out)                 # porta desligada: lixo
                    elif ev is not None:
                        self._queue(ev, out)
                continue
            if self._lts is not None:                    # carimbo local, formato 1
                self._lts.append(b & 0x7F)
                if not b & 0x80 or len(self._lts) == 4:
                    self._stamp(sum(v << (7 * i) for i, v in enumerate(self._lts)), out)
                    self._lts = None
                continue
            if self._skip_cont:
                self._skip_cont = bool(b & 0x80)
                continue
            if b in (0x00, 0x80):                        # sincronismo
                continue
            if b == 0x70:
                self.overflows += 1
                self._queue(ItmEvent("overflow"), out)
                continue
            if b & 0x03:                                 # pacote de fonte
                self._hdr, self._need, self._buf = b, self._SIZES[b & 0x03], bytearray()
                continue
            if b & 0x8F == 0x00:                         # carimbo local, formato 2 (1-6)
                self._stamp((b >> 4) & 0x7, out)
                continue
            if b & 0xCF == 0xC0:                         # carimbo local, formato 1
                self._lts = []
                continue
            self._skip_cont = bool(b & 0x80)             # extensão / carimbo global
        return out

    def flush(self) -> list[ItmEvent]:
        """Eventos que ainda esperavam carimbo (fim da captura)."""
        out = self._pending
        for e in out:
            e.t = self.t
        self._pending = []
        return out

    # ── Internos ─────────────────────────────────────────────────────────

    def _queue(self, ev: ItmEvent, out: list[ItmEvent]) -> None:
        if self.timestamps:
            self._pending.append(ev)
        else:
            ev.t = self.t
            out.append(ev)

    def _corrupted(self, out: list[ItmEvent]) -> None:
        self.corrupt += 1
        self._queue(ItmEvent("corrompido"), out)

    def _stamp(self, delta: int, out: list[ItmEvent]) -> None:
        if self.max_delta and delta > self.max_delta:
            self._corrupted(out)                             # carimbo impossível: descarta
            delta = 0
        self.t += delta
        for e in self._pending:
            e.t = self.t
        out.extend(self._pending)
        self._pending = []

    def _source(self) -> ItmEvent | None:
        hdr, buf = self._hdr, bytes(self._buf)
        value = int.from_bytes(buf, "little")
        ident = hdr >> 3
        if not hdr & 0x04:
            return ItmEvent("estimulo", port=ident, value=value, size=len(buf), data=buf)
        if ident == 1 and len(buf) == 2:
            num = buf[0] | (buf[1] & 0x01) << 8
            return ItmEvent("excecao", value=num, action=EXC_ACTIONS.get((buf[1] >> 4) & 3, "?"))
        if ident == 2:
            if len(buf) == 4:
                return ItmEvent("pc", value=value, size=4)
            return ItmEvent("dormindo", size=len(buf))
        if 8 <= ident <= 15:
            kind = "dado_endereco" if ident & 1 else "dado_pc"
            return ItmEvent(kind, port=(ident >> 1) & 3, value=value, size=len(buf))
        if 16 <= ident <= 23:
            return ItmEvent("dado_valor", port=(ident >> 1) & 3, value=value, size=len(buf),
                            action="escrita" if ident & 1 else "leitura")
        return None                                       # contador de eventos etc.
