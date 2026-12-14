"""SWO: configuração do ITM/TPIU no alvo e decodificação dos pacotes ITM.

O firmware escreve texto na porta de estímulo 0 do ITM (printf por SWO); o
TPIU serializa em NRZ (UART) no pino SWO; a sonda recebe os bytes. Aqui:

- ``configure_target`` liga ITM e TPIU pela porta de debug (ARMv7-M, C1.10 e
  C1.11) e, no STM32F1/F2/F3/F4/F7/L4, o pino de trace (DBGMCU_CR.TRACE_IOEN).
  O STM32H7 tem TPIU próprio do SWO em outro endereço e não é tratado aqui:
  nele, o firmware deve configurar o SWO.
- ``ItmDecoder`` separa os pacotes de estímulo (porta, dados) do fluxo de bytes.
"""

from __future__ import annotations

from typing import Any, ClassVar

DEMCR, TRCENA = 0xE000EDFC, 1 << 24
ITM_TER, ITM_TPR, ITM_TCR, ITM_LAR = 0xE0000E00, 0xE0000E40, 0xE0000E80, 0xE0000FB0
TPIU_ACPR, TPIU_SPPR, TPIU_FFCR = 0xE0040010, 0xE00400F0, 0xE0040304
DBGMCU_CR_F4, TRACE_IOEN = 0xE0042004, 1 << 5
_UNLOCK = 0xC5ACCE55
_SPPR_NRZ = 2
_TCR = (1 << 0) | (1 << 2) | (1 << 16)        # ITMENA | SYNCENA | TraceBusID=1


def swo_prescaler(cpu_hz: int, swo_hz: int) -> int:
    if swo_hz <= 0 or cpu_hz < swo_hz:
        raise ValueError("velocidade SWO precisa ser > 0 e ≤ clock da CPU")
    return round(cpu_hz / swo_hz) - 1


def configure_target(mem: Any, cpu_hz: int, swo_hz: int, ports: int = 0x1,
                     stm32_trace_pin: bool = True) -> None:
    """Liga ITM (portas `ports`) e TPIU em modo UART na velocidade pedida."""
    mem.write_mem32(DEMCR, mem.read_mem32(DEMCR) | TRCENA)
    if stm32_trace_pin:
        cr = mem.read_mem32(DBGMCU_CR_F4)
        mem.write_mem32(DBGMCU_CR_F4, (cr & ~(0x3 << 6)) | TRACE_IOEN)   # TRACE_MODE = assíncrono
    mem.write_mem32(TPIU_SPPR, _SPPR_NRZ)
    mem.write_mem32(TPIU_ACPR, swo_prescaler(cpu_hz, swo_hz))
    mem.write_mem32(TPIU_FFCR, 0x100)                                    # formatador desligado
    mem.write_mem32(ITM_LAR, _UNLOCK)
    mem.write_mem32(ITM_TCR, _TCR)
    mem.write_mem32(ITM_TPR, 0)
    mem.write_mem32(ITM_TER, ports)


class ItmDecoder:
    """Decodificador incremental: feed(bytes) -> [(porta, dados)] dos pacotes de estímulo."""

    _SIZES: ClassVar[dict[int, int]] = {1: 1, 2: 2, 3: 4}

    def __init__(self) -> None:
        self._need = 0              # bytes de dados que faltam no pacote atual
        self._port = 0
        self._data = bytearray()
        self._skip_cont = False     # pacote de protocolo com bytes de continuação
        self._hardware = False
        self.overflows = 0

    def feed(self, data: bytes) -> list[tuple[int, bytes]]:
        out: list[tuple[int, bytes]] = []
        for b in data:
            if self._need:
                self._data.append(b)
                self._need -= 1
                if not self._need and not self._hardware:
                    out.append((self._port, bytes(self._data)))
                continue
            if self._skip_cont:
                self._skip_cont = bool(b & 0x80)
                continue
            if b == 0x00 or b == 0x80:          # sincronismo (zeros seguidos de 0x80)
                continue
            if b == 0x70:
                self.overflows += 1
                continue
            size = b & 0x03
            if size:                            # pacote de fonte (software ou hardware)
                self._need = self._SIZES[size]
                self._port = b >> 3
                self._hardware = bool(b & 0x04)
                self._data = bytearray()
            else:                               # timestamp/extensão: pula a continuação
                self._skip_cont = bool(b & 0x80)
        return out

    def text(self, data: bytes, port: int = 0) -> str:
        return b"".join(d for p, d in self.feed(data) if p == port).decode("utf-8", "replace")
