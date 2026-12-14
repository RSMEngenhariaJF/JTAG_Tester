"""Modelos de instrumento suportados — escolhidos pela resposta de *IDN?.

Para incluir um modelo: implemente a interface por função (Oscilloscope,
SpectrumAnalyzer, PowerSupply, FunctionGenerator) e acrescente uma linha em MODELS.

Fonte e gerador têm um modelo SCPI genérico (generic=True): vale quando o *IDN?
não casa com nenhum modelo específico de nenhuma função. Assim uma fonte ou um
gerador SCPI qualquer funciona sem cadastro, e um osciloscópio conhecido nunca
é tratado por engano como fonte.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from core.instruments.traceability import InstrumentIdentity
from instruments.models.rigol_mso8000 import RigolMSO8000
from instruments.models.rs_fpc import RohdeSchwarzFPC
from instruments.models.scpi_fonte import RigolDP800, ScpiPowerSupply
from instruments.models.scpi_gerador import RigolDG, ScpiFunctionGenerator

# Funções (kind) e nome curto sugerido no cadastro (descoberta VISA, roles).
KINDS: dict[str, str] = {
    "oscilloscope": "osc", "spectrum": "sa", "power_supply": "fonte",
    "function_generator": "gerador",
}


@dataclass(frozen=True)
class ModelEntry:
    key:          str       # valor aceito em InstrumentConfig.params["model"]
    kind:         str       # chave de KINDS
    manufacturer: str       # regex sobre o 1º campo do *IDN?
    model:        str       # regex sobre o 2º campo do *IDN?
    cls:          type
    validated:    bool      # já testado em bancada?
    generic:      bool = False  # SCPI genérico: só quando nenhum específico casa


MODELS: tuple[ModelEntry, ...] = (
    ModelEntry("rigol_mso8000", "oscilloscope", r"RIGOL", r"MSO8\d{3}", RigolMSO8000, False),
    ModelEntry("rs_fpc", "spectrum", r"Rohde|R&S", r"FPC\d{4}", RohdeSchwarzFPC, False),
    ModelEntry("rigol_dp800", "power_supply", r"RIGOL", r"DP8\d{2}[A-Z]?", RigolDP800, False),
    ModelEntry("keysight_e36xx", "power_supply", r"Keysight|Agilent|HEWLETT",
               r"E36\d{2,3}[A-Z]?", ScpiPowerSupply, False),
    ModelEntry("rigol_dg", "function_generator", r"RIGOL", r"DG\d{3,4}Z?(-\w+)?", RigolDG,
               False),
    ModelEntry("keysight_33500", "function_generator", r"Keysight|Agilent",
               r"33[56]\d{2}[AB]?", ScpiFunctionGenerator, False),
    ModelEntry("fonte_scpi", "power_supply", r".*", r".*", ScpiPowerSupply, False, True),
    ModelEntry("gerador_scpi", "function_generator", r".*", r".*", ScpiFunctionGenerator,
               False, True),
)


def _matches(m: ModelEntry, identity: InstrumentIdentity | None) -> bool:
    return bool(identity and re.search(m.manufacturer, identity.manufacturer, re.I)
                and re.fullmatch(m.model, identity.model, re.I))


def find_model(kind: str, identity: InstrumentIdentity | None,
               override: str | None = None, *, allow_generic: bool = True) -> ModelEntry | None:
    """Modelo por chave explícita (params["model"]) ou pelo *IDN?.

    Sem modelo específico, devolve o genérico da função (se houver e
    allow_generic) — a não ser que o *IDN? seja de um modelo conhecido de outra
    função (ex.: osciloscópio cadastrado com o nome da fonte).
    """
    for m in MODELS:
        if m.kind != kind:
            continue
        if override:
            if m.key == override:
                return m
            continue
        if not m.generic and _matches(m, identity):
            return m
    if override or not allow_generic:
        return None
    if any(not m.generic and _matches(m, identity) for m in MODELS):
        return None                                  # aparelho conhecido de outra função
    return next((m for m in MODELS if m.kind == kind and m.generic), None)
