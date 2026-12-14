"""Bloco — auditoria de configuração do chip (clock de periféricos, flash, BOR, watchdog).

Com o firmware rodando, lê pela sonda os registradores do RCC, da FLASH e dos
option bytes (pelo SVD do projeto) e cruza com o que o .elf usa:

- periférico acessado pelo código (ou atribuído a um handle da HAL) com o clock
  desligado agora; periféricos com clock ligado que o código não usa (consumo);
- wait states da flash x clock da CPU (STM32F4: tabela do RM0390; demais
  famílias: valor lido para conferência);
- nível do BOR e modo do watchdog nos option bytes.

Rode depois que o firmware terminou a inicialização (o clock de um periférico
pode ser ligado só quando ele é usado). Ainda não validado em bancada.
"""

from core.analysis.metrics import Measurement, MeasurementSet
from core.firmware.blockkit import ELF_HELP, firmware_audit, load_firmware, table
from core.firmware.config_check import check
from core.firmware.trace_report import project_cpu_hz
from tests_builtin.base import BuiltinTest, TestResult
from tests_builtin.params import Choice, Int, Text

_RANK = {"alta": 0, "média": 1, "baixa": 2}


class FirmwareConfiguracaoChip(BuiltinTest):
    """Confere a configuração do chip contra o que o firmware usa."""

    name        = "Firmware — Configuração do chip (clock, flash, BOR, watchdog)"
    category    = "Firmware"
    description = ("Lê RCC, FLASH e option bytes pela sonda (SVD) e aponta periférico usado com "
                   "clock desligado, wait states da flash errados para o clock, BOR desligado e "
                   "modo do watchdog.")
    params = {
        "elf":      Text(".elf (opcional)", "", "vazio = .elf do projeto", help=ELF_HELP),
        "hclk_hz":  Int("Clock da CPU/HCLK (0 = do projeto)", 0, minimum=0,
                        maximum=1_000_000_000, unit="Hz"),
        "ignorar":  Text("Periféricos a ignorar", "", "nomes do SVD separados por ';'"),
        "reprovar": Choice("Reprovar a partir de", ("alta", "média", "nunca"), "alta"),
    }

    def _run(self, pal) -> TestResult:
        p = self.p
        if pal is None or not hasattr(pal, "device"):
            return self._skip("precisa da placa conectada com o SVD do projeto")
        try:
            image = load_firmware(p.elf)
        except ValueError as exc:
            return self._fail(str(exc))
        self.audit["firmware"] = firmware_audit(image, pal.mem)
        ignorar = {s.strip() for s in p.ignorar.split(";") if s.strip()}
        rep = check(image, pal, p.hclk_hz or project_cpu_hz(), ignorar)
        self.audit["tabelas"] = [
            table("Achados", ["Gravidade", "O quê", "Detalhe"],
                  [[i.severity.upper(), i.title, i.detail] for i in rep.items], [10, 28, 62]),
            table("Periféricos usados pelo código", ["Periférico", "Base", "Funções",
                                                     "Clock", "Bit"],
                  [[u.name, f"0x{u.base:08X}", ", ".join(u.funcs[:5]),
                    "—" if u.enabled is None else ("ligado" if u.enabled else "DESLIGADO"),
                    u.enable or "(sem bit no RCC)"] for u in rep.used], [14, 14, 34, 12, 26]),
            table("Configuração lida", ["Grandeza", "Valor", "Observação"], rep.facts,
                  [36, 12, 52]),
        ]
        if rep.unused_on:
            self.audit["tabelas"].append(table(
                "Clock ligado sem uso no código (consumo; pode ser usado por ponteiro)",
                ["Bit"], [[x] for x in rep.unused_on], [100]))
        self.audit["passos"] = [["1", "Escopo", "",
                                 f"{device_name(pal)}; {len(rep.used)} periférico(s) "
                                 "referenciado(s) no .elf", ""]]
        corte = _RANK.get(p.reprovar, -1)
        ms = MeasurementSet()
        for s in _RANK:
            n = sum(1 for i in rep.items if i.severity == s)
            ms.add(Measurement(f"fw_config_{s.replace('é', 'e')}", n, "achados",
                               limit_max=0 if _RANK[s] <= corte else None,
                               description=f"achados de gravidade {s}",
                               limit_source="parâmetro do bloco" if _RANK[s] <= corte else ""))
        msg = (f"{len(rep.items)} achado(s); {len(rep.used)} periférico(s) usados, "
               f"{len(rep.unused_on)} ligados sem uso")
        if rep.items:
            msg += ": " + "; ".join(i.title for i in rep.items[:4])
        if not ms.all_within_limits():
            return self._fail(msg, measurements=ms)
        return self._pass(msg, measurements=ms)


def device_name(pal) -> str:
    try:
        return pal.device.name
    except AttributeError:
        return "?"
