"""Blocos de comunicação — UART, RS485, SPI, I2C, CAN e Ethernet.

O periférico (ex.: USART3, SPI1) é escolhido no Plano de testes entre os do
Pinout do projeto; os pinos são achados pela função (TX/RX, SCK/MISO/MOSI,
SCL/SDA, MDC/MDIO). Registradores e pinos são restaurados no fim de cada bloco.
"""

import random

from core.analysis import MeasurementSet, analyze_ber
from core.analysis.metrics import Measurement
from hal.common import pin_af, restore_pin, set_af, snapshot_pin
from testbench import ComposedTest, Step, Stimulus, Testbench
from testbench.decision import Expect, MatchesDrive
from testbench.gpio import GpioInputMonitor
from testbench.uart import UartLink, UartRxMonitor, UartTxDriver
from tests_builtin.base import BuiltinTest, TestResult
from tests_builtin.params import Bool, Choice, Float, Int, Periph, Text

PADROES = ("contador", "aleatório", "0x55 / 0xAA", "0x00 / 0xFF")


def _padrao(nome: str, n: int, bits: int = 8) -> list[int]:
    mask = (1 << bits) - 1
    if nome == "aleatório":
        rnd = random.Random(1234)                # reprodutível
        return [rnd.getrandbits(bits) for _ in range(n)]
    if nome == "0x55 / 0xAA":
        return [(0x55555555 if i % 2 == 0 else 0xAAAAAAAA) & mask for i in range(n)]
    if nome == "0x00 / 0xFF":
        return [0 if i % 2 == 0 else mask for i in range(n)]
    return [(i * 0x01010101 + i) & mask for i in range(n)]


def _to_bytes(words: list[int], bits: int) -> bytes:
    return b"".join(w.to_bytes(bits // 8, "little") for w in words)


class _PinosAf:
    """Coloca os pinos do periférico em AF e restaura no fim (context manager)."""

    def __init__(self, pal, periph, roles, open_drain=False, pull="nenhum") -> None:
        self.pal, self.periph = pal, periph
        self.sigs = [periph.pin(r) for r in roles]
        self.open_drain, self.pull = open_drain, pull
        self.snaps = []

    def __enter__(self):
        for s in self.sigs:
            self.snaps.append(snapshot_pin(self.pal, s.port, s.pin))
            set_af(self.pal, s.port, s.pin, pin_af(self.pal, s, self.periph.name),
                   open_drain=self.open_drain, pull=self.pull)
        return self

    def __exit__(self, *_exc) -> None:
        for snap in reversed(self.snaps):
            restore_pin(self.pal, snap)


# ── UART ──────────────────────────────────────────────────────────────────────

class UartLoopback(BuiltinTest):
    name        = "UART — Loopback"
    category    = "UART"
    description = ("Envia N bytes e compara o eco: half-duplex interno (só o pino TX, sem fio) "
                   "ou fio TX→RX. BER no relatório (métrica uart_ber_<baud>).")
    params = {
        "periferico": Periph("Periférico", ("UART",)),
        "modo":  Choice("Loopback", ("half-duplex interno (só TX)", "fio externo TX→RX")),
        "baud":  Int("Baud rate", 115200, minimum=300, maximum=12_000_000),
        "bytes": Int("Bytes", 64, minimum=1, maximum=4096),
        "padrao": Choice("Padrão", PADROES),
    }

    def _run(self, pal) -> TestResult:
        from hal.uart import Uart

        half = self.p.modo.startswith("half")
        roles = ("TX",) if half else ("TX", "RX")
        enviado = _padrao(self.p.padrao, self.p.bytes)
        recebido: list[int | None] = []          # None = não chegou (timeout)
        with _PinosAf(pal, self.p.periferico, roles), Uart(pal, self.p.periferico.name) as u:
            real = u.setup(self.p.baud, half_duplex=half)
            perdidos_seguidos = 0
            for b in enviado:
                u.write(b)
                try:
                    recebido.append(u.read())
                    perdidos_seguidos = 0
                except TimeoutError:
                    recebido.append(None)
                    perdidos_seguidos += 1
                    if perdidos_seguidos >= 8:   # linha muda: não espera os restantes
                        break
            erros = dict(u.errors)
        recebido += [None] * (len(enviado) - len(recebido))
        # byte perdido conta como 8 bits errados (complemento do enviado)
        comparado = bytes(r if r is not None else b ^ 0xFF for b, r in zip(enviado, recebido,
                                                                          strict=True))
        ok = sum(1 for b, r in zip(enviado, recebido, strict=True) if r == b)
        divergentes = [(i, b, r) for i, (b, r) in enumerate(zip(enviado, recebido, strict=True))
                       if r != b]
        self.audit["passos"] = [
            [str(i), f"byte {i}", "", f"0x{b:02X}", "nada" if r is None else f"0x{r:02X}"]
            for i, (b, r) in enumerate(zip(enviado, recebido, strict=True))][:300]
        ms = MeasurementSet()
        ms.add(analyze_ber(f"uart_ber_{self.p.baud}", bytes(enviado), comparado,
                           limit_max=0.0))
        ber = ms.get(f"uart_ber_{self.p.baud}")
        msg = (f"{self.p.periferico.name} @ {real:.0f} baud: {ok}/{len(enviado)} bytes iguais, "
               f"BER {ber.value:.2e}" + (f", erros {erros}" if any(erros.values()) else ""))
        if divergentes:
            amostra = ", ".join(f"#{i}: 0x{b:02X}→" + ("nada" if r is None else f"0x{r:02X}")
                                for i, b, r in divergentes[:5])
            msg += f"; divergentes: {amostra}" + (" ..." if len(divergentes) > 5 else "")
        if ms.all_within_limits() and not divergentes:
            return self._pass(msg, measured=ber.value, measurements=ms)
        return self._fail(msg, measured=ber.value, measurements=ms)


# ── SPI ───────────────────────────────────────────────────────────────────────

class SpiLoopback(BuiltinTest):
    name        = "SPI — Loopback MOSI→MISO"
    category    = "SPI"
    description = "Mestre envia palavras e compara o que volta em MISO (jumper MOSI→MISO)."
    params = {
        "periferico": Periph("Periférico", ("SPI",)),
        "palavras":   Int("Palavras", 16, minimum=1, maximum=1024),
        "divisor":    Choice("Divisor de clock", ("/256", "/128", "/64", "/32", "/16", "/8",
                                                  "/4", "/2")),
        "modo":       Choice("Modo SPI (CPOL/CPHA)", ("0", "1", "2", "3")),
        "padrao":     Choice("Padrão", PADROES),
        "ligacao":    Choice("Ligação", ("jumper MOSI→MISO", "só TX (sem MISO)"),
                             help="Só TX: confere que o mestre gera clock e esvazia a FIFO "
                                  "(periféricos TX-only, ex.: SPI4/SPI5)"),
    }

    def _run(self, pal) -> TestResult:
        from hal.spi import Spi

        div_log2 = int(self.p.divisor[1:]).bit_length() - 2
        so_tx = self.p.ligacao.startswith("só TX")
        roles = ("SCK", "MOSI") if so_tx else ("SCK", "MISO", "MOSI")
        with _PinosAf(pal, self.p.periferico, roles), \
                Spi(pal, self.p.periferico.name) as spi:
            spi.setup(div_log2, int(self.p.modo))
            enviado = _padrao(self.p.padrao, self.p.palavras, spi.bits)
            recebido = []
            for w in enviado:
                try:
                    recebido.append(spi.transfer(w))
                except TimeoutError:
                    break
            bits = spi.bits
        ms = MeasurementSet()
        if so_tx:
            perdidas = len(enviado) - len(recebido)
            ms.add(Measurement("spi_tx_palavras_perdidas", float(perdidas), "palavras",
                               limit_max=0.0, description="palavras que não saíram (TX-only)"))
            msg = (f"{self.p.periferico.name} {self.p.divisor} modo {self.p.modo} (só TX): "
                   f"{len(recebido)}/{len(enviado)} palavras de {bits} bits transmitidas")
            if ms.all_within_limits():
                return self._pass(msg, measured=len(recebido), measurements=ms)
            return self._fail(msg + " — clock não anda (SCK em AF? periférico com clock?)",
                              measured=len(recebido), measurements=ms)
        ms.add(analyze_ber("spi_ber", _to_bytes(enviado, bits), _to_bytes(recebido, bits),
                           limit_max=0.0))
        ber = ms.get("spi_ber")
        msg = (f"{self.p.periferico.name} {self.p.divisor} modo {self.p.modo}: "
               f"{len(recebido)}/{len(enviado)} palavras de {bits} bits, BER {ber.value:.2e}")
        if ms.all_within_limits() and len(recebido) == len(enviado):
            return self._pass(msg, measured=ber.value, measurements=ms)
        if all(w == recebido[0] for w in recebido) and recebido:
            msg += f" — MISO fixo em 0x{recebido[0]:X} (jumper MOSI→MISO ligado?)"
        return self._fail(msg, measured=ber.value, measurements=ms)


# ── I2C ───────────────────────────────────────────────────────────────────────

class I2cVarredura(BuiltinTest):
    name        = "I2C — Varredura do barramento"
    category    = "I2C"
    description = ("Procura dispositivos (ACK) de 0x08 a 0x77 e confere os endereços esperados. "
                   "Detecta também barramento preso (SCL/SDA em 0).")
    params = {
        "periferico": Periph("Periférico", ("I2C",)),
        "esperados":  Text("Endereços esperados", "", "ex.: 0x50, 0x68 (vazio = só listar)"),
        "pull_interno": Bool("Pull-up interno", True,
                             help="Desmarque se a placa já tem resistores de pull-up"),
    }

    def _run(self, pal) -> TestResult:
        from hal.i2c import I2c

        try:
            esperados = sorted({int(x, 16) for x in self.p.esperados.replace(";", ",").split(",")
                                if x.strip()})
        except ValueError:
            return self._fail(f"Endereços esperados inválidos: '{self.p.esperados}'")
        pull = "pull-up" if self.p.pull_interno else "nenhum"
        with _PinosAf(pal, self.p.periferico, ("SCL", "SDA"), open_drain=True, pull=pull), \
                I2c(pal, self.p.periferico.name) as bus:
            bus.setup()
            if bus.bus_busy():
                return self._fail(f"{self.p.periferico.name}: barramento ocupado antes do teste "
                                  "(SDA/SCL presos em 0? falta pull-up?)")
            achados = bus.scan()
        lista = ", ".join(f"0x{a:02X}" for a in achados) or "nenhum"
        faltando = [a for a in esperados if a not in achados]
        if faltando:
            return self._fail(f"faltando: {', '.join(f'0x{a:02X}' for a in faltando)} | "
                              f"responderam: {lista}", measured=achados, expected=esperados)
        return self._pass(f"{self.p.periferico.name}: responderam {lista}",
                          measured=achados, expected=esperados or None)


class I2cEeprom(BuiltinTest):
    """EEPROM I2C (24xx): grava e lê de volta páginas espalhadas e restaura o conteúdo.

    Por página: lê o original → grava o padrão A e confere → grava ~A e confere
    (pega bits presos em 0 e em 1) → regrava o original e confere. O fim de cada
    gravação é detectado por ACK polling (o chip não responde enquanto grava).
    O conteúdo original de cada página vai para o registro do teste, para
    recuperação manual se o teste for interrompido no meio.
    """

    name        = "I2C — EEPROM: escrita e leitura"
    category    = "I2C"
    description = ("Grava padrões em páginas espalhadas da EEPROM (24xx), lê de volta, mede o "
                   "tempo de gravação e restaura o conteúdo original. Gravação ignorada com "
                   "leitura intacta indica pino WP ativo.")
    params = {
        "periferico":  Periph("Periférico", ("I2C",)),
        "endereco":    Text("Endereço I2C (7 bits)", "0x50", "ex.: 0x50"),
        "capacidade":  Int("Capacidade (bytes)", 4096, minimum=128, maximum=131_072,
                           help="24LC32 = 4096; 24LC256 = 32768"),
        "pagina":      Int("Tamanho da página (bytes)", 32, minimum=8, maximum=256),
        "bytes_endereco": Choice("Bytes de endereço interno", ("2", "1"),
                                 help="2: 24xx32 a 24xx512; 1: 24xx01 a 24xx16"),
        "paginas":     Int("Páginas testadas", 4, minimum=1, maximum=64,
                           help="espalhadas do início ao fim da memória"),
        "tempo_gravacao_ms": Float("Tempo máximo de gravação (ms)", 10.0, minimum=1.0,
                                   maximum=100.0, help="24LC32: 5 ms (datasheet)"),
        "pull_interno": Bool("Pull-up interno", False,
                             help="Desmarque se a placa já tem resistores de pull-up"),
    }

    def _offsets(self) -> list[int]:
        p = self.p
        n_pag = p.capacidade // p.pagina
        k = min(p.paginas, n_pag)
        idx = sorted({round(i * (n_pag - 1) / max(1, k - 1)) for i in range(k)})
        return [i * p.pagina for i in idx]

    def _addr(self, base: int, off: int) -> tuple[int, bytes]:
        if self.p.bytes_endereco == "2":
            return base, bytes([off >> 8 & 0xFF, off & 0xFF])
        return base | (off >> 8 & 0x7), bytes([off & 0xFF])      # 24xx16: bloco no endereço

    def _run(self, pal) -> TestResult:
        import time

        from hal.i2c import I2c, I2cNackError

        p = self.p
        try:
            base = int(p.endereco, 16)
        except ValueError:
            return self._fail(f"Endereço inválido: '{p.endereco}'")
        if p.capacidade % p.pagina:
            return self._fail("a capacidade deve ser múltipla do tamanho da página")
        pull = "pull-up" if p.pull_interno else "nenhum"
        passos, erros, tempos, falhas = [], 0, [], []
        t0 = time.perf_counter()
        with (_PinosAf(pal, p.periferico, ("SCL", "SDA"), open_drain=True, pull=pull),
              I2c(pal, p.periferico.name) as bus):
            bus.setup()
            if bus.bus_busy():
                return self._fail(f"{p.periferico.name}: barramento ocupado (SDA/SCL em 0?)")
            if not bus.probe(base):
                return self._fail(f"0x{base:02X} não responde em {p.periferico.name}")

            def poll() -> float:
                """Espera o fim da gravação (ACK); devolve o tempo em ms."""
                t = time.perf_counter()
                while not bus.probe(dev):
                    if (time.perf_counter() - t) * 1000 > p.tempo_gravacao_ms:
                        raise TimeoutError(
                            f"gravação não terminou em {p.tempo_gravacao_ms:g} ms")
                return (time.perf_counter() - t) * 1000

            for k, off in enumerate(self._offsets(), 1):
                dev, word = self._addr(base, off)
                orig = b""
                try:
                    orig = bus.write_read(dev, word, p.pagina)
                    a = bytes((off + i) & 0xFF ^ 0xA5 for i in range(p.pagina))
                    obs = []
                    for nome, padrao in (("A", a), ("~A", bytes(b ^ 0xFF for b in a))):
                        bus.write(dev, word + padrao)
                        tempos.append(poll())
                        lido = bus.write_read(dev, word, p.pagina)
                        ruins = sum(x != y for x, y in zip(lido, padrao, strict=True))
                        erros += ruins
                        if ruins and lido == orig:
                            obs.append(f"{nome}: gravação ignorada (WP ativo?)")
                        elif ruins:
                            obs.append(f"{nome}: {ruins} bytes diferentes")
                    bus.write(dev, word + orig)
                    tempos.append(poll())
                    if bus.write_read(dev, word, p.pagina) != orig:
                        falhas.append(f"0x{off:04X}: original NÃO restaurado")
                        obs.append("original não restaurado")
                except (I2cNackError, TimeoutError) as exc:
                    falhas.append(f"0x{off:04X}: {exc}")
                    obs = [str(exc)]
                passos.append([str(k), f"página 0x{off:04X}",
                               f"{(time.perf_counter() - t0) * 1000:.0f}",
                               f"original: {orig.hex(' ')}",
                               "; ".join(obs) or "padrões A e ~A conferidos; original restaurado"])
        self.audit["passos"] = passos
        ms = MeasurementSet()
        ms.add(Measurement("eeprom_bytes_errados", float(erros), "bytes", limit_max=0.0,
                           nominal=0.0, description=f"bytes lidos diferentes do gravado em "
                                                    f"{len(passos)} páginas de {p.pagina} B"))
        if tempos:
            ms.add(Measurement("eeprom_tempo_gravacao_ms", max(tempos), "ms", samples=tempos,
                               limit_max=p.tempo_gravacao_ms,
                               description="tempo até o ACK após gravar (resolução de uma "
                                           "leitura SWD)"))
        resumo = (f"0x{base:02X} em {p.periferico.name}: {len(passos)} páginas, "
                  f"{2 * len(passos) * p.pagina} bytes gravados e conferidos")
        if falhas or erros:
            return self._fail(f"{erros} bytes errados; " + "; ".join(falhas) + " | " + resumo,
                              measurements=ms)
        return self._pass(resumo + f", gravação ≤ {max(tempos):.1f} ms", measurements=ms)


# ── UART ↔ USB (ponte USB-serial, ex.: FT231X) ──────────────────────────────────

SENTIDOS = ("MCU→USB e USB→MCU", "MCU→USB", "USB→MCU")
_SYNC = b"\xA5\x5A"


def pacotes(n: int, tamanho: int) -> bytes:
    """n pacotes: A5 5A | seq (16 bits) | carga | CRC-16/CCITT (sobre cabeçalho + carga)."""
    import binascii

    out = bytearray()
    for seq in range(n):
        corpo = _SYNC + seq.to_bytes(2, "big") + bytes(
            (seq * 13 + i * 7 + 0x3C) & 0xFF for i in range(tamanho - 6))
        out += corpo + binascii.crc_hqx(corpo, 0xFFFF).to_bytes(2, "big")
    return bytes(out)


def contar_pacotes(dados: bytes, n: int, tamanho: int) -> tuple[int, int]:
    """(bons, corrompidos): pacotes com CRC certo e com sincronismo mas CRC errado."""
    import binascii

    bons, ruins, i = set(), 0, 0
    while (j := dados.find(_SYNC, i)) >= 0 and j + tamanho <= len(dados):
        corpo, crc = dados[j:j + tamanho - 2], dados[j + tamanho - 2:j + tamanho]
        seq = int.from_bytes(corpo[2:4], "big")
        if binascii.crc_hqx(corpo, 0xFFFF).to_bytes(2, "big") == crc and seq < n:
            bons.add(seq)
            i = j + tamanho
        else:
            ruins += 1
            i = j + 1
    return len(bons), ruins


def _find_ports(vid_pid: str, porta: str) -> list[str]:
    """Portas COM candidatas: a informada, ou todas com o VID:PID."""
    from serial.tools import list_ports

    if porta.strip():
        return [porta.strip()]
    vid, pid = (int(x, 16) for x in vid_pid.split(":"))
    return [i.device for i in list_ports.comports() if i.vid == vid and i.pid == pid]


def _list_ports() -> str:
    from serial.tools import list_ports

    return ", ".join(f"{i.device} ({i.vid or 0:04X}:{i.pid or 0:04X})"
                     for i in list_ports.comports()) or "nenhuma"


def _open_port(port: str, baud: int):
    import serial

    return serial.Serial(port, baudrate=baud, timeout=0.02, write_timeout=10)


class UartUsbPonte(BuiltinTest):
    """UART do MCU ↔ ponte USB-serial ↔ PC: perda de pacotes e velocidade máxima.

    O operador liga o cabo USB e confirma (ou pula). O PC acha a porta da ponte
    pelo VID:PID; para cada baud o MCU transmite por DMA a partir da SRAM
    (MCU→USB) e recebe por DMA na SRAM (USB→MCU) — a linha roda na velocidade
    real, sem depender da latência do SWD. Cada pacote tem sequência e CRC.
    """

    name        = "UART ↔ USB — Ponte serial: perdas e velocidade máxima"
    category    = "UART"
    description = ("Pede ao operador para ligar o cabo USB da ponte serial; transmite pacotes "
                   "com sequência e CRC nos dois sentidos (DMA no MCU, porta COM no PC) em vários "
                   "baud rates; conta pacotes perdidos/corrompidos, erros da UART e mede a taxa "
                   "efetiva.")
    params = {
        "periferico": Periph("UART ligado à ponte", ("UART",)),
        "conectar":   Text("Instrução ao operador", "Conecte o cabo USB da ponte serial ao PC.",
                           "ex.: Conecte o cabo USB no conector USB-C da placa"),
        "vid_pid":    Text("VID:PID da ponte", "0403:6015", "FT231X = 0403:6015"),
        "porta":      Text("Porta COM (vazio = procurar pelo VID:PID)", "", "ex.: COM7"),
        "bauds":      Text("Baud rates", "115200, 921600, 1000000, 2000000, 3000000",
                           "ex.: 115200, 921600, 3000000"),
        "baud_requerido": Int("Baud exigido sem perdas", 921600, minimum=1200,
                              maximum=12_000_000),
        "pacotes":    Int("Pacotes por sentido", 64, minimum=1, maximum=4096),
        "tamanho":    Int("Tamanho do pacote (bytes)", 256, minimum=8, maximum=1024),
        "sentidos":   Choice("Sentidos", SENTIDOS),
        "espera_usb_s": Float("Espera pela enumeração (s)", 10.0, minimum=1.0, maximum=60.0),
    }

    def _sram(self) -> int:
        from core.board.config import get_active_board
        try:
            return get_active_board().sram_base
        except Exception:
            return 0x24000000

    def _run(self, pal) -> TestResult:
        import time

        from tests_builtin.operator import ConfirmRequest, ask_confirm

        p, per = self.p, self.p.periferico.name
        try:
            bauds = [int(float(x)) for x in p.bauds.replace(";", ",").split(",") if x.strip()]
        except ValueError:
            return self._fail(f"Baud rates inválidos: '{p.bauds}'")
        if not bauds:
            return self._fail("informe ao menos um baud rate")
        if p.pacotes * p.tamanho > 0xFFFF:
            return self._fail("pacotes x tamanho acima de 65535 bytes (limite do NDTR)")
        ok = ask_confirm(ConfirmRequest(
            f"{per}: ponte USB", f"{p.conectar} Depois clique em Continuar: o teste procura a "
                                 f"porta {p.vid_pid} e transmite nos dois sentidos."))
        if ok.skipped:
            return self._skip(f"{per}: operador pulou o teste da ponte USB ({ok.note})")
        ports, t0 = [], time.perf_counter()
        while True:
            ports = _find_ports(p.vid_pid, p.porta)
            if ports or time.perf_counter() - t0 > p.espera_usb_s:
                break
            time.sleep(0.25)
        if len(ports) > 1:
            return self._fail(f"{len(ports)} pontes {p.vid_pid} conectadas ({', '.join(ports)}): "
                              "deixe ligado só o cabo indicado na instrução ou informe a porta "
                              "COM no parâmetro 'Porta COM'")
        port = ports[0] if ports else None
        if port is None:
            return self._fail(f"ponte {p.vid_pid} não enumerou em {p.espera_usb_s:g} s (cabo, "
                              "conector USB, resistores série, alimentação da ponte) | portas "
                              f"vistas: {_list_ports()}")
        return self._medir(pal, port, bauds)

    def _medir(self, pal, port: str, bauds: list[int]) -> TestResult:
        from hal.dma import write_bytes
        from hal.uart import Uart

        p, per = self.p, self.p.periferico.name
        base = self._sram()
        self._mem = {"tx": base + 0x10000, "rx": base + 0x20000}
        self._dados = pacotes(p.pacotes, p.tamanho)
        write_bytes(pal.mem, self._mem["tx"], self._dados)
        sentidos = {"MCU→USB e USB→MCU": ("tx", "rx"), "MCU→USB": ("tx",),
                    "USB→MCU": ("rx",)}[p.sentidos]
        ms, passos, limpos, falhas = MeasurementSet(), [], [], []
        with _PinosAf(pal, p.periferico, ("TX", "RX"), pull="pull-up"):
            for baud in bauds:
                limpo = True
                with Uart(pal, per) as u:
                    try:
                        real = u.setup(baud)
                    except ValueError as exc:
                        passos.append([str(len(passos) + 1), f"{baud} baud", "", "—", str(exc)])
                        continue
                    ser = _open_port(port, baud)
                    try:
                        for sentido in sentidos:
                            r = self._sentido(pal, ser, sentido, baud)
                            rotulo = "MCU→USB" if sentido == "tx" else "USB→MCU"
                            chave = rotulo.replace("→", "_")
                            exigido = baud <= p.baud_requerido
                            erros = ", ".join(r["erros"])
                            ms.add(Measurement(
                                f"uart_usb_perdidos_{chave}_{baud}", float(r["perdidos"]),
                                "pacotes", limit_max=0.0 if exigido else None, nominal=0.0,
                                description=f"{rotulo} a {real:.0f} baud: {r['bons']}/{p.pacotes} "
                                            f"pacotes bons, {r['corr']} corrompidos"
                                            + (f", erros UART: {erros}" if erros else "")))
                            ms.add(Measurement(
                                f"uart_usb_taxa_{chave}_{baud}", r["taxa"] / 1e3, "kB/s",
                                nominal=real / 10 / 1e3,
                                description=f"{rotulo}: taxa efetiva (linha 8N1: "
                                            f"{real / 10 / 1e3:.1f} kB/s)"))
                            if r["perdidos"] or r["corr"] or r["erros"]:
                                limpo = False
                                if exigido:
                                    falhas.append(f"{rotulo} {baud}: {r['perdidos']} perdidos, "
                                                  f"{r['corr']} corrompidos"
                                                  + (f", {erros}" if erros else ""))
                            passos.append([str(len(passos) + 1), f"{rotulo} {baud} baud",
                                           f"{r['dt'] * 1000:.0f}",
                                           f"{p.pacotes} pacotes de {p.tamanho} B "
                                           f"a {real:.0f} baud",
                                           f"{r['bons']} bons, {r['perdidos']} perdidos, "
                                           f"{r['corr']} corrompidos, {r['taxa'] / 1e3:.1f} kB/s"
                                           + (f", erros UART: {erros}" if erros else "")])
                    finally:
                        ser.close()
                if limpo:
                    limpos.append(baud)
        self.audit["passos"] = passos
        maximo = max(limpos, default=0)
        ms.add(Measurement("uart_usb_baud_max", float(maximo), "baud",
                           limit_min=float(p.baud_requerido), nominal=float(max(bauds)),
                           description=f"maior baud sem perdas nem erros ({p.sentidos}) "
                                       f"pela porta {port}"))
        resumo = (f"{per} ↔ {port}: sem perdas até {maximo} baud" if maximo
                  else f"{per} ↔ {port}: perdas em todos os baud rates")
        if falhas or maximo < p.baud_requerido:
            return self._fail("; ".join([*falhas, resumo]), measurements=ms)
        return self._pass(resumo, measurements=ms)

    def _sentido(self, pal, ser, sentido: str, baud: int) -> dict:
        """Uma transferência de todos os pacotes num sentido; devolve contagens e taxa."""
        import time

        from hal.dma import DmaStream, read_bytes, request
        from hal.uart import ST_FE, ST_NF, ST_ORE, ST_PE

        p, per = self.p, self.p.periferico.name
        n = len(self._dados)
        prazo = n * 10 / baud * 3 + 1.0
        cr3_bit = 1 << 7 if sentido == "tx" else 1 << 6               # DMAT / DMAR
        dma = DmaStream(pal, "DMA1", 7, request(f"{per}_{'TX' if sentido == 'tx' else 'RX'}"))
        dev = pal.device.peripheral(per)
        t_ini = t_fim = None
        try:
            pal.write_reg(per, "ICR", ST_ORE | ST_NF | ST_FE | ST_PE)
            pal.write_reg(per, "CR3", pal.read_reg(per, "CR3") | cr3_bit)
            if sentido == "tx":
                ser.reset_input_buffer()
                dma.start_m2p(dev.address_of("TDR"), self._mem["tx"], n)
                rec = bytearray()
                fim = time.perf_counter() + prazo
                while len(rec) < n and time.perf_counter() < fim:
                    chunk = ser.read(4096)
                    if chunk:
                        t_fim = time.perf_counter()
                        t_ini = t_ini or t_fim
                        rec += chunk
            else:
                ser.reset_output_buffer()
                dma.start_p2m(dev.address_of("RDR"), self._mem["rx"], n)
                t_ini = time.perf_counter()
                ser.write(self._dados)
                dma.wait_done(prazo)
                t_fim = time.perf_counter()
                rec = read_bytes(pal.mem, self._mem["rx"], n - dma.remaining())
            isr = pal.read_reg(per, "ISR")
        finally:
            dma.restore()
            pal.write_reg(per, "CR3", pal.read_reg(per, "CR3") & ~cr3_bit)
        erros = [nome for bit, nome in ((ST_ORE, "overrun"), (ST_FE, "framing"),
                                        (ST_NF, "ruído"), (ST_PE, "paridade")) if isr & bit]
        bons, corr = contar_pacotes(bytes(rec), p.pacotes, p.tamanho)
        dt = (t_fim - t_ini) if t_ini and t_fim and t_fim > t_ini else 0.0
        return {"bons": bons, "corr": corr, "perdidos": p.pacotes - bons, "erros": erros,
                "dt": dt, "taxa": len(rec) / dt if dt else 0.0}


# ── CAN ───────────────────────────────────────────────────────────────────────

class CanLoopback(BuiltinTest):
    name        = "CAN — Loopback interno"
    category    = "CAN"
    description = ("Transmite quadros e os recebe de volta dentro do controlador (sem "
                   "transceptor). Valida clock, bit timing, filtros/RAM e o caminho TX→RX.")
    params = {
        "periferico": Periph("Periférico", ("CAN",)),
        "bitrate":    Choice("Bit rate", ("500000", "250000", "125000", "1000000")),
        "quadros":    Int("Quadros", 8, minimum=1, maximum=64),
        "hse_mhz":    Float("HSE / cristal (MHz, FDCAN)", 0.0, maximum=60.0,
                            help="0 = do projeto (.ioc); o FDCAN do H7 usa o HSE como clock"),
    }

    def _run(self, pal) -> TestResult:
        from hal.can import CanInUseError, Frame, can_for

        try:
            from testbench.clock import expected_hz, project_clocks
            drv = can_for(pal, self.p.periferico.name, hse_hz=expected_hz(self.p.hse_mhz, "HSE"),
                          hse_bypass=bool(project_clocks().get("HSE_BYPASS")))
        except LookupError as exc:
            return self._skip(str(exc))
        try:
            real = drv.setup(int(self.p.bitrate))
        except CanInUseError as exc:
            drv.restore()
            return self._skip(str(exc))
        except RuntimeError as exc:
            drv.restore()
            return self._skip(str(exc))
        falhas = []
        try:
            for i in range(self.p.quadros):
                tx = Frame(0x100 + i, bytes((i + k) & 0xFF for k in range(8)))
                rx = drv.send_receive(tx)
                if rx != tx:
                    falhas.append(f"#{i}: enviado {tx.std_id:#x}/{tx.data.hex()} "
                                  f"recebido {rx.std_id:#x}/{rx.data.hex()}")
            tec, rec = drv.error_counters()
        finally:
            drv.restore()
        msg = (f"{self.p.periferico.name} @ {real / 1000:.0f} kbit/s: "
               f"{self.p.quadros - len(falhas)}/{self.p.quadros} quadros iguais, "
               f"TEC={tec} REC={rec}")
        if falhas or tec or rec:
            return self._fail(msg + (" | " + "; ".join(falhas[:3]) if falhas else ""))
        return self._pass(msg)


# ── Ethernet ──────────────────────────────────────────────────────────────────

class EthernetPhy(BuiltinTest):
    name        = "Ethernet — PHY por MDIO"
    category    = "Ethernet"
    description = ("Lê o identificador do PHY e o estado do link pelo MDIO. Valida MAC, pinos "
                   "MDC/MDIO, alimentação/endereço do PHY e, opcionalmente, o cabo (link).")
    params = {
        "periferico": Periph("Interface", ("ETH",)),
        "endereco":   Int("Endereço do PHY", 0, minimum=0, maximum=31),
        "exigir_link": Bool("Exigir link ativo (cabo ligado)", False),
        "varrer":     Bool("Procurar o endereço (0 a 31)", False,
                           help="Usa o primeiro PHY que responder, ignorando 'Endereço'"),
    }

    def _run(self, pal) -> TestResult:
        from hal.eth import EthMdio

        # MII tem RX_CLK/TX_CLK no Pinout; RMII tem REF_CLK/CRS_DV (ou só MDC/MDIO)
        per = self.p.periferico
        try:
            mdio = EthMdio(pal, rmii=not (per.has("RX_CLK") or per.has("TX_CLK")))
        except LookupError as exc:
            return self._skip(str(exc))
        with _PinosAf(pal, self.p.periferico, ("MDC", "MDIO")):
            mdio.setup()
            try:
                enderecos = range(32) if self.p.varrer else (self.p.endereco,)
                for endereco in enderecos:
                    info = mdio.identify(endereco)
                    if info["id1"] not in (0x0000, 0xFFFF):
                        break
            finally:
                mdio.restore()
        ident = f"ID {info['id1']:04X}:{info['id2']:04X} (OUI {info['oui']:06X}, modelo " \
                f"{info['model']}, rev {info['rev']})"
        if info["id1"] in (0x0000, 0xFFFF):
            onde = "em nenhum endereço (0 a 31)" if self.p.varrer else \
                f"no endereço {self.p.endereco}"
            return self._fail(f"PHY não respondeu {onde}: {ident}")
        ident = f"endereço {endereco}, {ident}"
        link = "link ATIVO" if info["link"] else "sem link"
        if self.p.exigir_link and not info["link"]:
            return self._fail(f"{ident}, {link}")
        return self._pass(f"{ident}, {link}")


# ── RS485 ─────────────────────────────────────────────────────────────────────

class _Bytes(Stimulus):
    """Um byte por passo e, no fim, um passo de repouso (barramento livre, DE em 0)."""

    def __init__(self, driver: str, data: list[int], repouso_s: float) -> None:
        self.driver, self.data, self.repouso_s = driver, data, repouso_s

    def steps(self):
        for i, b in enumerate(self.data):
            yield Step({self.driver: b}, 0.0, f"byte {i}")
        yield Step({}, self.repouso_s, "repouso")


class Rs485Eco(ComposedTest):
    """UART com DE por hardware: driver de TX + monitores de DE e de RX (eco)."""

    name        = "RS485 — DE e eco"
    category    = "UART"
    description = ("UART com Driver Enable por hardware: confere o pino DE ativo durante a "
                   "transmissão e em repouso no fim; com eco (receptor sempre ativo ou jumper "
                   "Y→A/Z→B no full-duplex), compara os bytes recebidos.")
    params = {
        "periferico": Periph("Periférico (com pino DE no Pinout)", ("UART",)),
        "modo":   Choice("Eco", ("sem eco (só TX + DE)",
                                 "eco no barramento (receptor ativo ou jumper)")),
        "baud":   Int("Baud rate", 1200, minimum=300, maximum=12_000_000),
        "bytes":  Int("Bytes", 16, minimum=1, maximum=1024),
        "padrao": Choice("Padrão", PADROES),
        "verificar_de": Bool("Conferir o pino DE", True,
                             help="Lido pelo SWD logo após cada byte: confiável até ~2400 baud"),
        "de_ativo_baixo": Bool("DE ativo em nível baixo", False),
    }

    def _run(self, pal) -> TestResult:
        if not self.p.periferico.has("DE"):
            return self._fail(f"{self.p.periferico.name}: sem pino DE no Pinout "
                              "(sinal UARTx_DE do CubeMX)")
        return super()._run(pal)

    def build(self) -> Testbench:
        p = self.p
        eco = p.modo.startswith("eco")
        self.link = UartLink(p.periferico, p.baud, rx=eco, de=True,
                             de_active_low=p.de_ativo_baixo)
        tx = UartTxDriver(self.link)
        monitors, decisions = [], []
        if p.verificar_de:
            de = GpioInputMonitor(p.periferico.pin("DE"), configure=False, raw=True, name="de")
            ativo = 0 if p.de_ativo_baixo else 1
            monitors.append(de)
            decisions.append(Expect("de", lambda o: ativo ^ (o.label == "repouso"),
                                    metric="rs485_de_divergente", label=p.periferico.name,
                                    describe=lambda v: f"DE={v}"))
        if eco:
            rx = UartRxMonitor(self.link)
            monitors.append(rx)
            decisions.append(MatchesDrive(rx.name, tx.name, metric="rs485_eco_divergente",
                                          label=p.periferico.name, describe=_hex))
        repouso = 3 * self.link.byte_s + 0.005
        return Testbench([tx], monitors, _Bytes(tx.name, _padrao(p.padrao, p.bytes), repouso),
                         decisions)

    def summary(self, trace, verdicts) -> str:
        base = f"{self.p.periferico.name} @ {self.link.real_baud:.0f} baud, {self.p.bytes} bytes"
        erros = {k: v for k, v in self.link.errors.items() if v}
        return "; ".join([base] + [v.message for v in verdicts] +
                         ([f"erros {erros}"] if erros else []))


def _hex(v) -> str:
    return "nada" if v is None else f"0x{v:02X}"
