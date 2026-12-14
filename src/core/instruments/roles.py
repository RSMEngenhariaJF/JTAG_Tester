"""Acesso por função: o teste pede "o osciloscópio", não um modelo.

    osc   = get_oscilloscope("osc")        # None se não conectado → teste faz _skip
    sa    = get_spectrum_analyzer("sa")
    fonte = get_power_supply("fonte")
    ger   = get_function_generator("gerador")

O modelo vem de InstrumentConfig.params["model"] ou, se ausente, do *IDN?
lido na conexão (ver instruments.models.MODELS).
"""

from __future__ import annotations

from typing import Any, cast

from core.instruments.function_generator import FunctionGenerator
from core.instruments.oscilloscope import Oscilloscope
from core.instruments.power_supply import PowerSupply
from core.instruments.registry import InstrumentRegistry
from core.instruments.spectrum import SpectrumAnalyzer


class UnsupportedModelError(LookupError):
    """O instrumento conectado não tem implementação para a função pedida."""


def _wrap(name: str, kind: str):
    from instruments.models import find_model

    reg = InstrumentRegistry.instance()
    driver = reg.get(name)
    if driver is None:
        return None
    config = reg.config(name)
    identity = reg.identity(name)
    override = config.params.get("model") if config else None
    entry = find_model(kind, identity, override)
    if entry is None:
        raise UnsupportedModelError(
            f"'{name}' ({identity or 'sem *IDN?'}) não é um {kind} suportado — "
            "defina params['model'] ou acrescente o modelo em instruments.models.MODELS"
        )
    obj = entry.cls(driver, identity)
    obj.model_entry = entry                 # rastreabilidade: qual implementação foi usada
    return obj


def get_oscilloscope(name: str) -> Oscilloscope | None:
    return _wrap(name, "oscilloscope")


def get_spectrum_analyzer(name: str) -> SpectrumAnalyzer | None:
    return _wrap(name, "spectrum")


def get_power_supply(name: str) -> PowerSupply | None:
    return cast("PowerSupply | None", _wrap(name, "power_supply"))


def get_function_generator(name: str) -> FunctionGenerator | None:
    return cast("FunctionGenerator | None", _wrap(name, "function_generator"))


def usage_record(name: str, inst: Any = None, funcao: str = "") -> dict[str, str]:
    """Rastreabilidade de um instrumento usado por um bloco (para details/relatório).

    Identificação (*IDN?), patrimônio, validade da calibração e a implementação
    usada (modelo específico ou SCPI genérico; validado em bancada ou não).
    """
    reg = InstrumentRegistry.instance()
    rec = next((r for r in reg.trace_records() if r.name == name), None)
    d = rec.to_dict() if rec else {"name": name}
    entry = getattr(inst, "model_entry", None)
    if funcao:
        d["funcao"] = funcao
    if entry is not None:
        d["implementacao"] = entry.key + (" (SCPI genérico)" if entry.generic else "")
        d["validado_em_bancada"] = "sim" if entry.validated else "não"
    return d
