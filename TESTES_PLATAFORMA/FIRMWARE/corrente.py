"""Bloco — corrente da placa × execução do firmware (J-Link/J-Trace com medição de corrente).

Liga a medição de corrente da sonda (Power Trace da SEGGER) e, ao mesmo tempo,
amostra o PC pelo DWT_PCSR. Registra a série de corrente, média e máximo, e
uma estimativa da corrente média por função (janelas de 10 ms: a função
predominante na janela recebe a corrente média da janela).

Condições: a placa precisa ser alimentada pela sonda (pino 19, 5 V) e não pode
haver isolador entre sonda e placa. A unidade do valor devolvido pela sonda
não está documentada no pylink: o bloco registra o valor bruto vezes o fator
informado; confirme a escala em bancada contra um amperímetro antes de usar
como evidência. Bloco ainda não validado em bancada.
"""

import time
from collections import Counter, defaultdict

from core.analysis.evidence import csv_text, save_evidence
from core.analysis.metrics import Measurement, MeasurementSet
from core.firmware.blockkit import ELF_HELP, firmware_audit, load_firmware, table
from core.firmware.profiler import enable_dwt, read_pcsr, restore_dwt
from core.firmware.segger import jlink_of
from tests_builtin.base import BuiltinTest, TestResult
from tests_builtin.params import Bool, Float, Int, Text

_JANELA_S = 0.010


def _isolador_no_projeto() -> str:
    from core.project.config import get_active_project
    probe = getattr(get_active_project(), "probe", None) or {}
    iso = probe.get("isolador", "nenhum")
    return "" if iso in ("", "nenhum") else iso


class FirmwareCorrente(BuiltinTest):
    """Corrente da placa no tempo e por função do firmware."""

    name        = "Firmware — Corrente × execução (J-Link/J-Trace)"
    category    = "Firmware"
    description = ("Mede a corrente da placa pela sonda SEGGER enquanto amostra o PC, e "
                   "registra a série, a média, o máximo e a corrente estimada por função.")
    params = {
        "elf":       Text(".elf (opcional)", "", "vazio = .elf do projeto", help=ELF_HELP),
        "canal":     Int("Canal de medição", 0, minimum=0, maximum=7),
        "freq_hz":   Int("Taxa de amostragem", 10_000, minimum=10, maximum=1_000_000, unit="Hz"),
        "tempo_s":   Float("Duração", 2.0, minimum=0.05, maximum=600.0, unit="s"),
        "fator":     Float("Fator de escala (valor bruto × fator)", 1.0, minimum=0.0,
                           maximum=1e9, decimals=9),
        "unidade":   Text("Unidade depois do fator", "bruto", "ex.: mA"),
        "media_max": Float("Média máxima aceita (0 = sem limite)", 0.0, maximum=1e9),
        "correlacionar": Bool("Amostrar o PC junto (corrente por função)", True),
    }

    def _run(self, pal) -> TestResult:
        p = self.p
        mem = pal.mem
        jl = jlink_of(mem)
        if jl is None:
            return self._skip("medição de corrente precisa de sonda SEGGER (J-Link/J-Trace)")
        iso = _isolador_no_projeto()
        if iso:
            return self._skip(f"projeto com isolador ({iso}): a corrente não passa pelo isolador "
                              "e o alvo precisa de alimentação própria")
        image = None
        if p.correlacionar:
            try:
                image = load_firmware(p.elf)
            except ValueError as exc:
                return self._fail(str(exc))
        self.audit["firmware"] = firmware_audit(image, mem)

        canais = list(jl.power_trace_get_channels())
        if p.canal not in canais:
            return self._skip(f"a sonda não tem o canal {p.canal} de corrente (há: {canais})")
        from pylink.enums import JLinkPowerTraceRef

        freq = int(jl.power_trace_configure([p.canal], p.freq_hz, JLinkPowerTraceRef.NONE, False))
        pcs: list[tuple[float, int]] = []
        demcr = enable_dwt(mem) if p.correlacionar else None
        jl.power_trace_start()
        t0 = time.perf_counter()
        try:
            while (agora := time.perf_counter() - t0) < p.tempo_s:
                if p.correlacionar:
                    pc = read_pcsr(mem)
                    if pc is not None:
                        pcs.append((agora, pc))
                else:
                    time.sleep(0.01)
        finally:
            jl.power_trace_stop()
            if demcr is not None:
                restore_dwt(mem, demcr)
        valores = [it.Value * p.fator for it in jl.power_trace_read()]
        if not valores:
            return self._fail("nenhuma amostra de corrente (alvo alimentado pela sonda?)")
        tempos = [i / freq for i in range(len(valores))]

        media, maximo = sum(valores) / len(valores), max(valores)
        ms = MeasurementSet()
        ms.add(Measurement("fw_corrente_media", media, p.unidade,
                           limit_max=p.media_max or None,
                           description=f"{len(valores)} amostras a {freq} Hz no canal {p.canal}",
                           limit_source="parâmetro do bloco" if p.media_max else ""))
        ms.add(Measurement("fw_corrente_max", maximo, p.unidade, description="pico na janela"))

        tabelas = []
        if pcs:
            janelas: dict[int, Counter] = defaultdict(Counter)
            for t, pc in pcs:
                f = image.function_at(pc) if image else None
                janelas[int(t / _JANELA_S)][f[0] if f else f"0x{pc:08X}"] += 1
            por_funcao: dict[str, list[float]] = defaultdict(list)
            n_por_janela = max(int(freq * _JANELA_S), 1)
            for j, cnt in janelas.items():
                fatia = valores[j * n_por_janela:(j + 1) * n_por_janela]
                if fatia:
                    por_funcao[cnt.most_common(1)[0][0]].append(sum(fatia) / len(fatia))
            linhas = sorted(([n, len(v), f"{sum(v) / len(v):.6g}"] for n, v in por_funcao.items()),
                            key=lambda r: -r[1])
            tabelas.append(table(f"Corrente média por função (estimativa; janelas de "
                                 f"{_JANELA_S * 1000:.0f} ms)",
                                 ["Função predominante", "Janelas", f"Média ({p.unidade})"],
                                 linhas[:30], [55, 15, 30]))
        self.audit["tabelas"] = tabelas
        self.audit["graficos"] = [{"tipo": "linha", "titulo": f"Corrente — canal {p.canal}",
                                   "unidade": p.unidade, "x_rotulo": "t (s)", "x": tempos,
                                   "series": {"corrente": valores},
                                   "limite_max": p.media_max or None}]
        self.audit["evidencias"] = [save_evidence(
            self.name, "corrente.csv",
            csv_text(["t_s", f"valor_{p.unidade}"], [[f"{t:.6f}", f"{v:.9g}"]
                                                    for t, v in zip(tempos, valores,
                                                                    strict=True)]),
            f"{len(valores)} amostras a {freq} Hz (fator {p.fator:g})").row()]
        msg = f"média {media:.6g} {p.unidade}, máx. {maximo:.6g} {p.unidade}"
        if not ms.all_within_limits():
            return self._fail(msg, measurements=ms)
        return self._pass(msg, measurements=ms)
