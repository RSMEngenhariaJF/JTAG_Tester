"""Bloco genérico — medidas automáticas do osciloscópio com estatística e limites.

Configura o canal e o trigger (o que for informado), liga a estatística do
próprio instrumento para cada medida, espera N amostras e registra média,
mínimo, máximo, desvio e contagem. Com limites, aprova ou reprova pela média.

Usa só a interface por função (get_oscilloscope); o modelo vem do *IDN?.
Sem o osciloscópio cadastrado e conectado na aba Instrumentos, o teste é
pulado (SKIP), não reprovado.

Limites, um por medida: "frequency=0.99e6..1.01e6; vpp=3.0..3.6; rise_time=..5e-9"
(lado vazio = sem limite naquele lado).
"""

from core.analysis.metrics import Measurement, MeasurementSet
from core.instruments.oscilloscope import MEASUREMENTS, TWO_SOURCE
from core.instruments.roles import get_oscilloscope
from tests_builtin.base import BuiltinTest, TestResult
from tests_builtin.params import Bool, Float, Int, Text

# Unidade de cada medida. O guia não informa a unidade de duty, overshoot,
# preshoot e fase: ficam como o instrumento devolve (conferir em bancada).
_UNIDADES = {
    **dict.fromkeys(("frequency",), "Hz"),
    **dict.fromkeys(("period", "rise_time", "fall_time", "pos_width", "neg_width", "t_vmax",
                     "t_vmin", "delay_rr", "delay_ff", "delay_rf", "delay_fr"), "s"),
    **dict.fromkeys(("vpp", "vmax", "vmin", "vtop", "vbase", "amplitude", "vupper", "vmid",
                     "vlower", "vavg", "vrms", "vrms_period"), "V"),
    "variance": "V²", "pos_slew_rate": "V/s", "neg_slew_rate": "V/s",
    "area": "V·s", "area_period": "V·s",
}


def parse_limites(texto: str) -> dict[str, tuple[float | None, float | None]]:
    """"frequency=0.99e6..1.01e6; vpp=3.0.." → {item: (mín, máx)}."""
    out: dict[str, tuple[float | None, float | None]] = {}
    for parte in texto.replace("\n", ";").split(";"):
        if not parte.strip():
            continue
        item, sep, faixa = parte.partition("=")
        lo, sep2, hi = faixa.partition("..")
        item = item.strip()
        if not sep or not sep2 or item not in MEASUREMENTS:
            raise ValueError(f"Limite inválido: '{parte.strip()}' (ex.: vpp=3.0..3.6)")
        out[item] = (float(lo) if lo.strip() else None, float(hi) if hi.strip() else None)
    return out


class OscMedidas(BuiltinTest):
    """Medidas automáticas do osciloscópio com estatística, limites e captura da tela."""

    name        = "Osciloscópio — Medidas automáticas com estatística"
    category    = "Instrumentos"
    description = ("Mede no osciloscópio os itens pedidos (frequência, Vpp, tempo de subida, "
                   "atraso entre canais...) usando a estatística do próprio instrumento: média, "
                   "mínimo, máximo e desvio sobre N aquisições. Aprova pela média quando há "
                   "limites. Opcionalmente guarda a imagem da tela como evidência.")
    params = {
        "instrumento": Text("Nome do osciloscópio (aba Instrumentos)", "osc"),
        "canal":       Int("Canal", 1, minimum=1, maximum=4),
        "canal_b":     Int("Canal B (atraso/fase; 0 = não usa)", 0, minimum=0, maximum=4),
        "itens":       Text("Medidas", "frequency, vpp, duty",
                            "ex.: frequency, vpp, rise_time, delay_rr",
                            help="Nomes em core.instruments.oscilloscope.MEASUREMENTS"),
        "limites":     Text("Limites", "", "ex.: frequency=0.99e6..1.01e6; vpp=3.0..3.6"),
        "amostras":    Int("Amostras da estatística", 100, minimum=2, maximum=100_000),
        "escala_v":    Float("Escala vertical (V/div; 0 = não mexe)", 0.0, maximum=10.0,
                             decimals=4),
        "offset_v":    Float("Offset vertical (V)", 0.0, minimum=-100.0, maximum=100.0),
        "base_s":      Float("Base de tempo (s/div; 0 = não mexe)", 0.0, maximum=1000.0,
                             decimals=12),
        "nivel_v":     Float("Nível do trigger (V)", 1.65, minimum=-100.0, maximum=100.0),
        "configurar_trigger": Bool("Configurar trigger de borda no canal", True),
        "tempo_s":     Float("Tempo máximo por medida (s)", 10.0, minimum=0.5, maximum=600.0),
        "imagem":      Bool("Guardar a imagem da tela no registro (PNG em base64)",
                             False),
    }

    def _run(self, pal) -> TestResult:
        p = self.p
        itens = [i.strip() for i in p.itens.replace(";", ",").split(",") if i.strip()]
        invalidos = [i for i in itens if i not in MEASUREMENTS]
        if not itens or invalidos:
            return self._fail(f"Medidas inválidas: {invalidos or 'nenhuma'} | válidas: "
                              f"{', '.join(MEASUREMENTS)}")
        if any(i in TWO_SOURCE for i in itens) and not p.canal_b:
            return self._fail("Atraso/fase precisam do canal B")
        try:
            limites = parse_limites(p.limites)
        except ValueError as exc:
            return self._fail(str(exc))

        osc = get_oscilloscope(p.instrumento)
        if osc is None:
            return self._skip(f"Osciloscópio '{p.instrumento}' não conectado (aba Instrumentos)")
        ident = osc.identity
        self.audit["instrumento"] = str(ident) if ident else p.instrumento

        if p.escala_v > 0:
            osc.configure_channel(p.canal, p.escala_v, p.offset_v)
        if p.base_s > 0:
            osc.set_timebase(p.base_s)
        if p.configurar_trigger:
            osc.set_edge_trigger(p.canal, p.nivel_v, sweep="normal")
        osc.run()

        ms, passos, curtas = MeasurementSet(), [], []
        for item in itens:
            b = p.canal_b if item in TWO_SOURCE else None
            st = osc.measure_statistics(item, p.canal, b, count=p.amostras, timeout_s=p.tempo_s)
            lo, hi = limites.get(item, (None, None))
            fonte = f"CH{p.canal}" + (f"→CH{b}" if b else "")
            ms.add(Measurement(
                f"osc_{item}_{fonte.replace('→', '_')}", st.average, _UNIDADES.get(item, ""),
                limit_min=lo, limit_max=hi,
                description=(f"{item} em {fonte}: média de {st.count} aquisições "
                             f"(mín {st.minimum:.6g}, máx {st.maximum:.6g}, "
                             f"desvio {st.deviation:.3g})"),
                limit_source="parâmetro do bloco" if item in limites else ""))
            passos.append([str(len(passos) + 1), f"{item} {fonte}", "",
                           f"{p.amostras} amostras", f"média {st.average:.6g}, "
                           f"mín {st.minimum:.6g}, máx {st.maximum:.6g}, n={st.count}"])
            if st.count < p.amostras:
                curtas.append(f"{item}: {st.count}/{p.amostras}")
        self.audit["passos"] = passos
        try:
            erros = osc.errors()
        except NotImplementedError:                    # modelo sem fila de erros
            erros = []
        if erros:
            self.audit["erros_scpi"] = erros
        if p.imagem:                                   # base64: o registro é exportado em texto
            import base64

            self.audit["tela_png_base64"] = base64.b64encode(osc.screenshot()).decode("ascii")

        resumo = "; ".join(f"{m.name.removeprefix('osc_')} = {m.value:.6g} {m.unit}".strip()
                           for m in ms)
        if curtas:
            return self._fail(f"estatística incompleta no tempo máximo ({', '.join(curtas)}) | "
                              + resumo, measurements=ms)
        if erros:
            return self._fail(f"erros SCPI: {erros} | {resumo}", measurements=ms)
        if limites and not ms.all_within_limits():
            return self._fail(resumo, measurements=ms)
        return self._pass(resumo, measurements=ms)
