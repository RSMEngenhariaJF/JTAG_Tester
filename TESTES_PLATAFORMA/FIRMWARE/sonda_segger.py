"""Bloco — sonda SEGGER (J-Link / J-Trace): identificação, licenças e tensão do alvo.

Registra produto, número de série, firmware, recursos e licenças embutidas da
sonda (o que define se J-Flash, breakpoints ilimitados em flash etc. estão
liberados) e mede a tensão de referência do alvo (VTref) vista pela sonda.
"""

from core.analysis.metrics import Measurement, MeasurementSet
from core.firmware.blockkit import table
from core.firmware.segger import jlink_of, probe_info, target_voltage_mv
from tests_builtin.base import BuiltinTest, TestResult
from tests_builtin.params import Float, Text


class SondaSegger(BuiltinTest):
    """Identifica a J-Link/J-Trace, lista licenças e mede o VTref."""

    name        = "Sonda SEGGER — Identificação, licenças e VTref"
    category    = "Firmware"
    description = ("Registra modelo, série, firmware, recursos e licenças da J-Link/J-Trace "
                   "conectada e mede a tensão do alvo no pino VTref. Pode exigir licenças.")
    params = {
        "vtref_min": Float("VTref mínimo", 1.2, minimum=0.0, maximum=5.5, unit="V"),
        "vtref_max": Float("VTref máximo", 3.6, minimum=0.0, maximum=5.5, unit="V"),
        "licencas":  Text("Recursos exigidos (opcional)", "", "ex.: JFlash; FlashBP",
                          help="Nomes como aparecem na lista de recursos da sonda"),
    }

    def _run(self, pal) -> TestResult:
        p = self.p
        jl = jlink_of(pal.mem)
        if jl is None:
            return self._skip("a sonda conectada não é J-Link/J-Trace")
        info = probe_info(jl)
        self.audit["tabelas"] = [table("Sonda SEGGER", ["Item", "Valor"],
                                       [[k, v] for k, v in info.items()], [25, 75])]
        ms = MeasurementSet()
        mv = target_voltage_mv(jl)
        if mv is not None:
            ms.add(Measurement("sonda_vtref", mv / 1000, "V", limit_min=p.vtref_min,
                               limit_max=p.vtref_max, description="tensão do alvo no VTref",
                               limit_source="parâmetro do bloco"))
        exigidas = [s.strip() for s in p.licencas.split(";") if s.strip()]
        disponiveis = (info.get("recursos", "") + ", " + info.get("licencas", "")).lower()
        faltam = [s for s in exigidas if s.lower() not in disponiveis]
        msg = f"{info.get('produto', 'J-Link')} SN {info.get('serie', '?')}" + (
            f"; VTref {mv / 1000:.2f} V" if mv is not None else "")
        if faltam:
            return self._fail(f"{msg}; faltam recursos: {', '.join(faltam)}", measurements=ms)
        if not ms.all_within_limits():
            return self._fail(msg, measurements=ms)
        return self._pass(msg, measurements=ms if ms else None)
