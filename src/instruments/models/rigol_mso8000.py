"""Rigol MSO8000 (MSO8064 / MSO8104 / MSO8204) — osciloscópio via SCPI.

Fonte: RIGOL, "MSO8000 Programming Guide", publicação PGA26105-1110 (V2.0, 2024),
baixado de download.rigol.com. Os números "§3.x" nas docstrings são as seções
desse guia. A linha MSO8000A (MSO8074A/8154A/8304A) tem outro guia
(PGA31100-1110) e não foi conferida aqui.

Ainda não validado em bancada: os comandos foram conferidos com o guia, não
com o instrumento. Antes de usar uma medida como critério de aprovação,
confirmar no equipamento (firmware em *IDN?) e registrar a evidência.

Forma de onda (§3.34, :WAVeform:PREamble?):
    format, type, points, count, xincrement, xorigin, xreference,
    yincrement, yorigin, yreference
    tensão[i] = (byte[i] - yorigin - yreference) * yincrement
    tempo[i]  = (i - xreference) * xincrement + xorigin

Uso típico (o teste pede a função "osc"; o modelo vem do *IDN?)::

    osc = get_oscilloscope("osc")
    osc.configure_channel(1, scale_v=0.5, offset_v=-1.65, impedance="1M", bw_limit="20M")
    osc.set_timebase(200e-9)
    osc.set_edge_trigger(1, level_v=1.65, sweep="normal")
    osc.set_thresholds(90, 50, 10)                     # % da amplitude (padrão do guia)
    st = osc.measure_statistics("rise_time", 1, count=500)
    f = osc.read_counter(1)                            # contador de frequência (§3.11)
    png = osc.screenshot()                             # evidência para o relatório
"""

from __future__ import annotations

import math
import re
import time
from collections.abc import Iterable

from core.instruments.oscilloscope import (
    TWO_SOURCE,
    MeasurementStats,
    Oscilloscope,
    Waveform,
)
from core.instruments.scpi import parse_ieee_block, to_float

# §3.23 Measurement Parameters / §3.23.34 :MEASure:ITEM — os 41 itens do guia.
_ITEMS: dict[str, str] = {
    "frequency": "FREQuency", "period": "PERiod", "rise_time": "RTIMe", "fall_time": "FTIMe",
    "pos_width": "PWIDth", "neg_width": "NWIDth", "duty": "PDUTy", "neg_duty": "NDUTy",
    "t_vmax": "TVMAX", "t_vmin": "TVMIN",
    "vpp": "VPP", "vmax": "VMAX", "vmin": "VMIN", "vtop": "VTOP", "vbase": "VBASe",
    "amplitude": "VAMP", "vupper": "VUPPer", "vmid": "VMID", "vlower": "VLOWer",
    "vavg": "VAVG", "vrms": "VRMS", "vrms_period": "PVRMs", "variance": "VARiance",
    "overshoot": "OVERshoot", "preshoot": "PREShoot",
    "pos_slew_rate": "PSLewrate", "neg_slew_rate": "NSLewrate",
    "area": "MARea", "area_period": "MPARea",
    "pos_pulses": "PPULses", "neg_pulses": "NPULses",
    "rising_edges": "PEDGes", "falling_edges": "NEDGes",
    "delay_rr": "RRDelay", "delay_ff": "FFDelay", "delay_rf": "RFDelay", "delay_fr": "FRDelay",
    "phase_rr": "RRPHase", "phase_ff": "FFPHase", "phase_rf": "RFPHase", "phase_fr": "FRPHase",
}
# §3.23.34: só estes itens aceitam canal digital (D0..D15) como fonte.
_DIGITAL_OK = frozenset({"frequency", "period", "pos_width", "neg_width", "duty", "neg_duty"}
                        | TWO_SOURCE)

_SLOPES = {"rising": "POSitive", "falling": "NEGative", "either": "RFALl"}     # §3.33.8.2
_SWEEPS = {"single": "SINGle", "normal": "NORMal", "auto": "AUTO"}            # §3.33.4
_COUPLINGS = {"DC", "AC", "GND"}                                              # §3.9.2
_TRIG_COUPLINGS = {"dc": "DC", "ac": "AC", "lf_reject": "LFReject",           # §3.33.2
                   "hf_reject": "HFReject"}
_IMPEDANCES = {"1M": "OMEG", "50": "FIFTy"}                                   # §3.9.11
_BW_LIMITS = {"1M": {"OFF", "20M", "250M"}, "50": {"OFF", "20M"}}             # §3.9.1
_PROBES = (0.0001, 0.0002, 0.0005, 0.001, 0.002, 0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.5,  # §3.9.13
           1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 20000, 50000)
_ACQ_TYPES = {"normal": "NORMal", "average": "AVERages", "peak": "PEAK",      # §3.7.7
              "high_res": "HRESolution"}
_MDEPTHS = ("AUTO", "1k", "10k", "100k", "1M", "10M", "25M", "50M", "100M",   # §3.7.2
            "125M", "250M", "500M")
_PULSE_WHEN = {"greater": "GREater", "less": "LESS", "between": "GLESs"}      # §3.33.9.2
_POLARITY = {"positive": "POSitive", "negative": "NEGative"}                  # §3.33.9.3
_COUNTER_MODES = {"frequency": "FREQuency", "period": "PERiod",               # §3.11.4
                  "totalize": "TOTalize"}
_DVM_MODES = {"ac_rms": "ACRMs", "dc": "DC", "dc_rms": "DCRMs"}               # §3.14.4
_IMAGE_TYPES = {"PNG", "BMP24", "JPEG", "TIFF"}                               # §3.28.6
_STAT_TYPES = (("current", "CURRent"), ("average", "AVERages"), ("minimum", "MINimum"),
               ("maximum", "MAXimum"), ("deviation", "DEViation"))            # §3.23.12

# Pontos por leitura em RAW/BYTE. O guia (§3.34) manda ler a memória em lotes,
# mas não diz o tamanho máximo do lote; 250 k é o valor usado em outras séries
# Rigol (estimativa — conferir no instrumento).
RAW_CHUNK: int = 250_000
_SOURCE_RE = re.compile(r"^(?:CH(?:AN(?:NEL)?)?)?([1-4])$|^D(1[0-5]|[0-9])$|^MATH([1-4])$",
                        re.IGNORECASE)


class RigolMSO8000(Oscilloscope):
    channels = 4
    digital_channels = 16

    # ── Utilidades ───────────────────────────────────────────────────────
    def _source(self, src: int | str, *, digital: bool = True, math: bool = True) -> str:
        """1 / "CH1" / "CHAN1" → CHANnel1; "D5" → D5; "MATH2" → MATH2."""
        if isinstance(src, int):
            self._check_channel(src)
            return f"CHANnel{src}"
        m = _SOURCE_RE.match(src.strip())
        if not m:
            raise ValueError(f"Fonte inválida: '{src}' (use 1..4, CH1..CH4, D0..D15, MATH1..4)")
        if m.group(1):
            return f"CHANnel{m.group(1)}"
        if m.group(2) is not None:
            if not digital:
                raise ValueError(f"Fonte digital '{src}' não aceita neste comando")
            return f"D{m.group(2)}"
        if not math:
            raise ValueError(f"Fonte MATH '{src}' não aceita neste comando")
        return f"MATH{m.group(3)}"

    def _sources(self, item: str, ch: int | str, ch_b: int | str | None) -> str:
        if item not in _ITEMS:
            raise ValueError(f"Medida '{item}' não suportada: {sorted(_ITEMS)}")
        digital = item in _DIGITAL_OK
        srcs = [self._source(ch, digital=digital)]
        if item in TWO_SOURCE:
            if ch_b is None:
                raise ValueError(f"'{item}' mede entre duas fontes: informe ch_b")
            srcs.append(self._source(ch_b, digital=digital))
        elif ch_b is not None:
            raise ValueError(f"'{item}' é de uma fonte só (ch_b não se aplica)")
        return ",".join(srcs)

    def _query_float(self, cmd: str) -> float:
        return to_float(self._d.query(cmd))

    def reset(self, timeout_s: float = 10.0) -> None:
        """Volta ao padrão de fábrica (*RST, §3.16.2) e espera terminar."""
        self._d.write("*RST")
        self.wait_complete(timeout_s)

    def clear_status(self) -> None:
        """Limpa registradores de evento e a fila de erros (*CLS, §3.16.3)."""
        self._d.write("*CLS")

    def wait_complete(self, timeout_s: float = 10.0, poll_s: float = 0.1) -> None:
        """Espera as operações pendentes (*OPC? devolve 1 ao terminar, §3.16.6)."""
        deadline = time.monotonic() + timeout_s
        while self._d.query("*OPC?").strip() != "1":
            if time.monotonic() > deadline:
                raise TimeoutError(f"*OPC? não retornou 1 em {timeout_s} s")
            time.sleep(poll_s)

    def errors(self, limit: int = 50) -> list[tuple[int, str]]:
        """Lê e esvazia a fila de erros (:SYSTem:ERRor?, §3.31.6). [] se não houver."""
        out: list[tuple[int, str]] = []
        for _ in range(limit):
            code, _, msg = self._d.query(":SYSTem:ERRor?").strip().partition(",")
            try:
                n = int(code)
            except ValueError:
                break
            if n == 0:
                break
            out.append((n, msg.strip().strip('"')))
        return out

    def autoscale(self) -> None:
        """Ajuste automático de escala, base de tempo e trigger (:AUToscale, §3.1)."""
        self._d.write(":AUToscale")

    def clear_display(self) -> None:
        """Apaga as formas de onda da tela (:CLEar, §3.2)."""
        self._d.write(":CLEar")

    # ── Canais analógicos (§3.9) ─────────────────────────────────────────
    def configure_channel(self, ch: int, scale_v: float, offset_v: float = 0.0, *,
                          coupling: str = "DC", probe: float = 1.0, enabled: bool = True,
                          impedance: str | None = None, bw_limit: str | None = None) -> None:
        """Escala (V/div), offset (V), acoplamento, ponta e, se dados, impedância e banda.

        impedance: "1M" ou "50" (§3.9.11). bw_limit: "OFF", "20M" ou "250M" (250M só
        em 1 MΩ, §3.9.1). A impedância vai antes da escala porque muda a faixa dela.
        """
        self._check_channel(ch)
        if coupling.upper() not in _COUPLINGS:
            raise ValueError(f"Acoplamento inválido: {coupling}")
        if float(probe) not in _PROBES:
            raise ValueError(f"Fator de ponta inválido: {probe} (§3.9.13: {_PROBES})")
        if impedance is not None and impedance not in _IMPEDANCES:
            raise ValueError(f"Impedância inválida: {impedance} (use '1M' ou '50')")
        if bw_limit is not None:
            bw = str(bw_limit).upper()
            if bw not in _BW_LIMITS[impedance or "1M"]:
                raise ValueError(f"Limite de banda '{bw_limit}' inválido para "
                                 f"{impedance or '1M'} Ω: {sorted(_BW_LIMITS[impedance or '1M'])}")
        c = f":CHANnel{ch}"
        if impedance is not None:
            self._d.write(f"{c}:IMPedance {_IMPEDANCES[impedance]}")
        self._d.write(f"{c}:DISPlay {'ON' if enabled else 'OFF'}")
        self._d.write(f"{c}:PROBe {probe:g}")
        self._d.write(f"{c}:COUPling {coupling.upper()}")
        if bw_limit is not None:
            self._d.write(f"{c}:BWLimit {str(bw_limit).upper()}")
        self._d.write(f"{c}:SCALe {scale_v:g}")
        self._d.write(f"{c}:OFFSet {offset_v:g}")

    # ── Aquisição (§3.7) ─────────────────────────────────────────────────
    def set_acquisition(self, mode: str = "normal", averages: int | None = None) -> None:
        """Modo de aquisição; em "average", nº de médias (potência de 2, 2..65536)."""
        if mode not in _ACQ_TYPES:
            raise ValueError(f"Modo de aquisição inválido: {mode} ({sorted(_ACQ_TYPES)})")
        self._d.write(f":ACQuire:TYPE {_ACQ_TYPES[mode]}")
        if averages is not None:
            if averages < 2 or averages > 65536 or averages & (averages - 1):
                raise ValueError("Médias: potência de 2 entre 2 e 65536 (§3.7.1)")
            self._d.write(f":ACQuire:AVERages {averages}")

    def set_memory_depth(self, depth: str | int = "AUTO") -> None:
        """Profundidade de memória: "AUTO", "1k".."500M" ou nº de pontos (§3.7.2).

        Máximo: 500 M com 1 canal, 250 M com 2, 125 M com 4.
        """
        if not isinstance(depth, int) and depth not in _MDEPTHS:
            raise ValueError(f"Profundidade inválida: {depth} ({_MDEPTHS})")
        self._d.write(f":ACQuire:MDEPth {depth}")

    def memory_depth(self) -> float:
        return self._query_float(":ACQuire:MDEPth?")

    def sample_rate(self) -> float:
        """Taxa de amostragem atual em Sa/s (:ACQuire:SRATe?, §3.7.4)."""
        return self._query_float(":ACQuire:SRATe?")

    # ── Base de tempo (§3.32) ────────────────────────────────────────────
    def set_timebase(self, scale_s: float, offset_s: float = 0.0) -> None:
        """Escala (s/div; 500 ps a 1000 s em YT) e posição (s) da base principal."""
        self._d.write(f":TIMebase:MAIN:SCALe {scale_s:g}")
        self._d.write(f":TIMebase:MAIN:OFFSet {offset_s:g}")

    # ── Trigger (§3.33) ──────────────────────────────────────────────────
    def set_sweep(self, sweep: str) -> None:
        """"auto", "normal" ou "single" (:TRIGger:SWEep, §3.33.4)."""
        self._d.write(f":TRIGger:SWEep {_SWEEPS[sweep]}")

    def set_edge_trigger(self, source_ch: int | str, level_v: float, slope: str = "rising",
                         sweep: str = "single", *, coupling: str | None = None,
                         holdoff_s: float | None = None,
                         noise_reject: bool | None = None) -> None:
        """Trigger de borda (§3.33.8). Fonte: canal 1..4, "D0".."D15" ou "EXT".

        Nível válido em canal analógico: ±5 divisões em torno do offset.
        coupling: "dc", "ac", "lf_reject", "hf_reject" (§3.33.2, só canal analógico).
        holdoff_s: 8 ns a 10 s (§3.33.5). noise_reject: §3.33.6.
        """
        src = "EXT" if str(source_ch).upper() == "EXT" else self._source(source_ch, math=False)
        self._d.write(":TRIGger:MODE EDGE")
        self._d.write(f":TRIGger:EDGE:SOURce {src}")
        self._d.write(f":TRIGger:EDGE:SLOPe {_SLOPES[slope]}")
        self._d.write(f":TRIGger:EDGE:LEVel {level_v:g}")
        if coupling is not None:
            self._d.write(f":TRIGger:COUPling {_TRIG_COUPLINGS[coupling]}")
        if holdoff_s is not None:
            if not 8e-9 <= holdoff_s <= 10:
                raise ValueError("Holdoff entre 8 ns e 10 s (§3.33.5)")
            self._d.write(f":TRIGger:HOLDoff {holdoff_s:g}")
        if noise_reject is not None:
            self._d.write(f":TRIGger:NREJect {'ON' if noise_reject else 'OFF'}")
        self._d.write(f":TRIGger:SWEep {_SWEEPS[sweep]}")

    def set_pulse_trigger(self, source: int | str, level_v: float, *, when: str = "greater",
                          lower_s: float | None = None, upper_s: float | None = None,
                          polarity: str = "positive", sweep: str = "single") -> None:
        """Trigger por largura de pulso (§3.33.9).

        when: "greater" (> lower_s), "less" (< upper_s) ou "between" (entre os dois).
        Limite inferior: 800 ps até o superior; superior: até 10 s.
        """
        if when not in _PULSE_WHEN:
            raise ValueError(f"Condição inválida: {when} ({sorted(_PULSE_WHEN)})")
        if when in ("greater", "between") and lower_s is None:
            raise ValueError(f"'{when}' exige lower_s")
        if when in ("less", "between") and upper_s is None:
            raise ValueError(f"'{when}' exige upper_s")
        if lower_s is not None and upper_s is not None and lower_s >= upper_s:
            raise ValueError("lower_s deve ser menor que upper_s")
        self._d.write(":TRIGger:MODE PULSe")
        self._d.write(f":TRIGger:PULSe:SOURce {self._source(source, math=False)}")
        self._d.write(f":TRIGger:PULSe:POLarity {_POLARITY[polarity]}")
        self._d.write(f":TRIGger:PULSe:WHEN {_PULSE_WHEN[when]}")
        if upper_s is not None:                         # superior antes: o inferior não o passa
            self._d.write(f":TRIGger:PULSe:UWIDth {upper_s:g}")
        if lower_s is not None:
            self._d.write(f":TRIGger:PULSe:LWIDth {lower_s:g}")
        self._d.write(f":TRIGger:PULSe:LEVel {level_v:g}")
        self._d.write(f":TRIGger:SWEep {_SWEEPS[sweep]}")

    def set_timeout_trigger(self, source: int | str, level_v: float, timeout_s: float, *,
                            slope: str = "rising", sweep: str = "single") -> None:
        """Dispara quando o sinal fica `timeout_s` sem nova borda (§3.33.14; 16 ns a 10 s)."""
        if not 16e-9 <= timeout_s <= 10:
            raise ValueError("Timeout entre 16 ns e 10 s (§3.33.14.3)")
        self._d.write(":TRIGger:MODE TIMeout")
        self._d.write(f":TRIGger:TIMeout:SOURce {self._source(source, math=False)}")
        self._d.write(f":TRIGger:TIMeout:SLOPe {_SLOPES[slope]}")
        self._d.write(f":TRIGger:TIMeout:TIME {timeout_s:g}")
        self._d.write(f":TRIGger:TIMeout:LEVel {level_v:g}")
        self._d.write(f":TRIGger:SWEep {_SWEEPS[sweep]}")

    def trigger_status(self) -> str:
        """TD, WAIT, RUN, AUTO ou STOP (:TRIGger:STATus?, §3.33.3)."""
        return str(self._d.query(":TRIGger:STATus?")).strip().upper()

    # ── Execução (§3.3-3.6) ──────────────────────────────────────────────
    def run(self) -> None:
        self._d.write(":RUN")

    def stop(self) -> None:
        self._d.write(":STOP")

    def single(self) -> None:
        self._d.write(":SINGle")

    def force_trigger(self) -> None:
        self._d.write(":TFORce")

    def is_stopped(self) -> bool:
        return self.trigger_status() == "STOP"

    # ── Medidas automáticas (§3.23) ──────────────────────────────────────
    def measure(self, item: str, ch: int | str, ch_b: int | str | None = None) -> float:
        """Valor atual da medida (:MEASure:ITEM?, §3.23.34). NaN se inválida.

        Itens de tempo aceitam canal digital ("D3"); atraso/fase pedem ch_b.
        """
        srcs = self._sources(item, ch, ch_b)              # valida item e fontes
        return self._query_float(f":MEASure:ITEM? {_ITEMS[item]},{srcs}")

    def measure_many(self, items: Iterable[str], ch: int | str) -> dict[str, float]:
        """Várias medidas de uma fonte: {item: valor}."""
        return {item: self.measure(item, ch) for item in items}

    def measure_statistics(self, item: str, ch: int | str, ch_b: int | str | None = None, *,
                           count: int = 100, timeout_s: float = 10.0,
                           poll_s: float = 0.2) -> MeasurementStats:
        """Estatística do instrumento: liga, zera e espera `count` amostras (§3.23.10-13).

        Devolve MeasurementStats(current, average, minimum, maximum, deviation, count).
        O osciloscópio precisa estar adquirindo (RUN, trigger auto ou normal).
        Se o tempo acabar antes de `count`, devolve o que acumulou (veja .count).
        """
        srcs = self._sources(item, ch, ch_b)
        code = _ITEMS[item]
        if not 2 <= count <= 100_000:
            raise ValueError("count entre 2 e 100000 (§3.23.13)")
        self._d.write(":MEASure:STATistic:DISPlay ON")
        self._d.write(f":MEASure:STATistic:COUNt {count}")
        self._d.write(f":MEASure:STATistic:ITEM {code},{srcs}")
        self._d.write(":MEASure:STATistic:RESet")
        deadline = time.monotonic() + timeout_s
        n = 0
        while True:
            cnt = self._query_float(f":MEASure:STATistic:ITEM? CNT,{code},{srcs}")
            n = 0 if math.isnan(cnt) else int(cnt)
            if n >= count or time.monotonic() > deadline:
                break
            time.sleep(poll_s)
        vals = {k: self._query_float(f":MEASure:STATistic:ITEM? {t},{code},{srcs}")
                for k, t in _STAT_TYPES}
        return MeasurementStats(count=n, **vals)

    def set_thresholds(self, upper: float, mid: float, lower: float, *, ch: int | str = 1,
                       absolute: bool = False) -> None:
        """Limiares das medidas de tempo/atraso (§3.23.14-16, 29, 36).

        Em % da amplitude (padrão 90/50/10) ou em volts com absolute=True.
        O instrumento recusa um superior abaixo do meio atual (ou um inferior
        acima dele), então a ordem dos comandos depende do meio atual.
        """
        if not upper > mid > lower:
            raise ValueError("Limiares: upper > mid > lower")
        if not absolute and not (lower >= 0 and upper <= 100):
            raise ValueError("Limiares em %: entre 0 e 100")
        self._d.write(f":MEASure:THReshold:SOURce {self._source(ch, digital=False)}")
        self._d.write(f":MEASure:THReshold:TYPE {'ABSolute' if absolute else 'PERCent'}")
        mid_atual = self._query_float(":MEASure:SETup:MID?")
        cmds = {"MAX": upper, "MID": mid, "MIN": lower}
        ordem = (("MAX", "MID", "MIN") if math.isnan(mid_atual) or upper > mid_atual
                 else ("MIN", "MID", "MAX"))
        for k in ordem:
            self._d.write(f":MEASure:SETup:{k} {cmds[k]:g}")

    def default_thresholds(self) -> None:
        """Volta os limiares ao padrão (:MEASure:THReshold:DEFault, §3.23.30)."""
        self._d.write(":MEASure:THReshold:DEFault")

    def set_measure_mode(self, precision: bool) -> None:
        """NORMal (até 1 Mpts) ou PRECision (até 200 Mpts, mais lento) — §3.23.31."""
        self._d.write(f":MEASure:MODE {'PRECision' if precision else 'NORMal'}")

    def set_measure_area(self, area: str = "main") -> None:
        """Região da medida: "main", "zoom" ou "cursor" (§3.23.32)."""
        codes = {"main": "MAIN", "zoom": "ZOOM", "cursor": "CURSor"}
        self._d.write(f":MEASure:AREA {codes[area]}")

    def clear_measurements(self) -> None:
        """Remove todas as medidas da tela (:MEASure:CLEar ALL, §3.23.7)."""
        self._d.write(":MEASure:CLEar ALL")

    # ── Contador de frequência e voltímetro (§3.11, §3.14) ───────────────
    def read_counter(self, source: int | str | None = None, mode: str = "frequency", *,
                     digits: int | None = None, settle_s: float = 0.5) -> float:
        """Liga o contador de hardware e lê (Hz, s ou contagem).

        source: canal 1..4, "D0".."D15" ou "EXT"; None mantém a atual.
        digits: resolução 3..6 (só frequência e período).
        """
        if mode not in _COUNTER_MODES:
            raise ValueError(f"Modo do contador inválido: {mode} ({sorted(_COUNTER_MODES)})")
        self._d.write(":COUNter:ENABle ON")
        if source is not None:
            src = "EXT" if str(source).upper() == "EXT" else self._source(source, math=False)
            self._d.write(f":COUNter:SOURce {src}")
        self._d.write(f":COUNter:MODE {_COUNTER_MODES[mode]}")
        if digits is not None:
            if not 3 <= digits <= 6:
                raise ValueError("digits entre 3 e 6 (§3.11.5)")
            self._d.write(f":COUNter:NDIGits {digits}")
        time.sleep(settle_s)
        return self._query_float(":COUNter:CURRent?")

    def read_dvm(self, ch: int, mode: str = "dc", *, settle_s: float = 0.5) -> float:
        """Voltímetro digital (§3.14): "dc", "ac_rms" ou "dc_rms" no canal 1..4."""
        if mode not in _DVM_MODES:
            raise ValueError(f"Modo do DVM inválido: {mode} ({sorted(_DVM_MODES)})")
        self._d.write(":DVM:ENABle ON")
        self._d.write(f":DVM:SOURce {self._source(ch, digital=False, math=False)}")
        self._d.write(f":DVM:MODE {_DVM_MODES[mode]}")
        time.sleep(settle_s)
        return self._query_float(":DVM:CURRent?")

    # ── Canais digitais (§3.19) ──────────────────────────────────────────
    def enable_digital(self, channels: Iterable[int], *, threshold_v: float | None = None
                       ) -> None:
        """Liga o analisador lógico e os canais D0..D15 pedidos.

        threshold_v vale para os dois grupos: POD1 (D0-D7) e POD2 (D8-D15); ±20 V.
        """
        chs = sorted(set(channels))
        if any(not 0 <= c < self.digital_channels for c in chs):
            raise ValueError("Canais digitais entre 0 e 15")
        self._d.write(":LA:STATe ON")
        for c in chs:
            self._d.write(f":LA:DIGital:DISPlay D{c},ON")
        if threshold_v is not None:
            if not -20 <= threshold_v <= 20:
                raise ValueError("Limiar lógico entre -20 V e +20 V (§3.19.10)")
            for pod in (1, 2):
                self._d.write(f":LA:POD{pod}:THReshold {threshold_v:g}")

    # ── Forma de onda e tela (§3.34, §3.28) ──────────────────────────────
    def get_waveform(self, ch: int | str, *, raw: bool = False) -> Waveform:
        """Forma de onda em volts.

        raw=False: os pontos da tela (modo NORMal, até 1000 pontos).
        raw=True: memória interna em lotes (modo RAW); o guia exige o
        osciloscópio parado — chame stop() ou acquire_single() antes.
        MATH só aceita o modo NORMal (§3.34.2).
        """
        src = self._source(ch, digital=False)
        if raw and src.startswith("MATH"):
            raise ValueError("Fonte MATH só no modo NORMal (§3.34.2)")
        self._d.write(f":WAVeform:SOURce {src}")
        self._d.write(f":WAVeform:MODE {'RAW' if raw else 'NORMal'}")
        self._d.write(":WAVeform:FORMat BYTE")
        pre = [float(x) for x in self._d.query(":WAVeform:PREamble?").split(",")]
        points = int(pre[2])
        xinc, xorg, xref, yinc, yorg, yref = pre[4:10]

        if not raw:
            data = parse_ieee_block(self._d.query_raw(":WAVeform:DATA?"))
        else:
            data = b""
            for start in range(1, points + 1, RAW_CHUNK):
                self._d.write(f":WAVeform:STARt {start}")
                self._d.write(f":WAVeform:STOP {min(start + RAW_CHUNK - 1, points)}")
                data += parse_ieee_block(self._d.query_raw(":WAVeform:DATA?", timeout_ms=30_000))

        volts = [(b - yorg - yref) * yinc for b in data]
        label = src.replace("CHANnel", "CH")
        return Waveform(volts=volts, dt=xinc, t0=xorg - xref * xinc, source=label,
                        meta={"points_declared": points, "mode": "RAW" if raw else "NORMal"})

    def screenshot(self, fmt: str = "PNG") -> bytes:
        """Imagem da tela (:SAVE:IMAGe:TYPE + :SAVE:IMAGe:DATA?, §3.28.6 e §3.28.9)."""
        fmt = fmt.upper()
        if fmt not in _IMAGE_TYPES:
            raise ValueError(f"Formato inválido: {fmt} ({sorted(_IMAGE_TYPES)})")
        self._d.write(f":SAVE:IMAGe:TYPE {fmt}")
        return parse_ieee_block(self._d.query_raw(":SAVE:IMAGe:DATA?", timeout_ms=30_000))

    # ── Alto nível ───────────────────────────────────────────────────────
    def capture(self, ch: int, *, level_v: float, scale_v: float | None = None,
                offset_v: float | None = None, timebase_s: float | None = None,
                slope: str = "rising", timeout_s: float = 5.0, raw: bool = False) -> Waveform:
        """Configura (o que for dado), dispara uma vez na borda de `ch` e lê a forma de onda."""
        if scale_v is not None:
            self.configure_channel(ch, scale_v, offset_v or 0.0)
        if timebase_s is not None:
            self.set_timebase(timebase_s)
        self.set_edge_trigger(ch, level_v, slope=slope, sweep="single")
        self.acquire_single(timeout_s=timeout_s)
        return self.get_waveform(ch, raw=raw)
