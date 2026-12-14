"""Driver simulado para uso em pytest — sem hardware real necessário."""

from __future__ import annotations

from typing import TYPE_CHECKING

from core.instruments.driver import InstrumentDriver

if TYPE_CHECKING:
    from core.instruments.config import InstrumentConfig
    from instruments.drivers.mock_sim import InstrumentSim


class MockDriver(InstrumentDriver):
    """Instrumento falso configurável para testes unitários.

    Use ``responses`` em ``InstrumentConfig.params`` para mapear
    comandos a respostas:

        params={"responses": {"MEAS:VOLT:DC?": "3.300", "*IDN?": "MOCK,1.0"}}

    Qualquer comando não mapeado retorna ``"0.000"``.
    Todos os comandos/respostas enviados ficam em ``driver.log``.

    ``params={"simular": "fonte"}`` (ou ``"gerador"``) liga um instrumento
    simulado com estado (instruments.drivers.mock_sim), acessível em
    ``driver.sim``; a tabela ``responses`` continua valendo para o resto.
    """

    def __init__(self, config: InstrumentConfig) -> None:
        super().__init__(config)
        self._responses: dict[str, str] = config.params.get("responses", {})
        self._raw: dict[str, bytes] = {}
        self.log: list[tuple[str, str]] = []   # [(cmd, response), ...]
        self.sim: InstrumentSim | None = None
        kind = config.params.get("simular")
        if kind:
            from instruments.drivers.mock_sim import make_sim
            self.sim = make_sim(str(kind))

    def connect(self) -> None:
        self._connected = True

    def disconnect(self) -> None:
        self._connected = False

    def write(self, cmd: str) -> None:
        self.log.append((cmd, ""))
        if self.sim is not None:
            self.sim.write(cmd)

    def read(self) -> str:
        return "0.000"

    def query(self, cmd: str, timeout_ms: int | None = None) -> str:
        response = self._responses.get(cmd)
        if response is None and self.sim is not None:
            response = self.sim.query(cmd)
        if response is None:
            response = "0.000"
        self.log.append((cmd, response))
        return response

    def query_raw(self, cmd: str, timeout_ms: int | None = None) -> bytes:
        response = self._raw.get(cmd, b"#10")
        self.log.append((cmd, f"<{len(response)} bytes>"))
        return response

    def identify(self) -> str:
        """*IDN? sem registrar no log (o registry chama ao conectar)."""
        default = self.sim.idn if self.sim is not None else "MOCK,SIMULADO,0,0"
        return self._responses.get("*IDN?", default)

    def set_response(self, cmd: str, response: str) -> None:
        """Configura resposta para um comando específico em tempo de teste."""
        self._responses[cmd] = response

    def set_raw_response(self, cmd: str, response: bytes) -> None:
        """Configura resposta binária (ex.: bloco IEEE 488.2) para query_raw()."""
        self._raw[cmd] = response

    def clear_log(self) -> None:
        self.log.clear()
