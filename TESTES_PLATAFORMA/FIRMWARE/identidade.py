"""Bloco — identidade do firmware: a flash da placa é o .elf analisado?

Compara cada segmento gravável do .elf com a flash (CRC-32 e primeiro byte
diferente) e lê, opcionalmente, a string de versão do firmware. Sem este
bloco aprovado, as demais evidências de firmware não dizem de qual código são.
"""

from core.firmware.blockkit import ELF_HELP, firmware_audit, load_firmware, table
from core.firmware.expr import locate, read_scalar, read_string
from core.firmware.flashcheck import check_flash, parse_ranges
from tests_builtin.base import BuiltinTest, TestResult
from tests_builtin.params import Text


class FirmwareIdentidade(BuiltinTest):
    """Confere a flash contra o .elf e registra SHA-256, versão e sonda."""

    name        = "Firmware — Identidade (flash × .elf)"
    category    = "Firmware"
    description = ("Confere se o código gravado na flash é exatamente o do .elf (CRC por "
                   "segmento) e registra SHA-256 do .elf, versão lida do firmware e sonda. "
                   "Base de rastreabilidade das demais análises de firmware.")
    params = {
        "elf":    Text(".elf (opcional)", "", "vazio = .elf do projeto", help=ELF_HELP),
        "faixas": Text("Faixas de flash", "0x08000000-0x0FFFFFFF",
                       "início-fim; início-fim",
                       help="Só os segmentos dentro destas faixas são comparados (RAM fica "
                            "de fora: muda enquanto o firmware roda)."),
        "versao": Text("Variável de versão (opcional)", "", "ex.: g_fw_version",
                       help="String (vetor de char) ou número com a versão do firmware"),
        "versao_esperada": Text("Versão esperada (opcional)", "", "ex.: demo-1.0.0"),
    }

    def _run(self, pal) -> TestResult:
        p = self.p
        mem = pal.mem
        try:
            image = load_firmware(p.elf)
            ranges = parse_ranges(p.faixas)
        except ValueError as exc:
            return self._fail(str(exc))
        fw = firmware_audit(image, mem)
        self.audit["firmware"] = fw

        res = check_flash(mem, image, ranges)
        rows = [[f"0x{s.address:08X}", s.size, f"{s.crc_elf:08X}", f"{s.crc_target:08X}",
                 "PASS" if s.ok else "FAIL",
                 "" if s.ok else f"1º byte diferente em 0x{s.first_diff:08X}"]
                for s in res.segments]
        rows += [[f"0x{a:08X}", n, "—", "—", "INFO", "fora das faixas de flash (não comparado)"]
                 for a, n in res.skipped]
        self.audit["tabelas"] = [table("Segmentos do .elf × flash",
                                       ["Endereço", "Bytes", "CRC .elf", "CRC flash", "Status",
                                        "Observação"], rows, [14, 9, 12, 12, 9, 44])]
        fw["flash_confere"] = ("sim" if res.ok else "NÃO") + f" ({res.compared_bytes} bytes)"

        versao = ""
        if p.versao.strip():
            loc = locate(image, p.versao, mem)
            versao = (read_string(mem, loc) if loc.ctype.is_char_array
                      else str(read_scalar(mem, loc)))
            fw["versao"] = versao

        if not res.segments:
            return self._fail("nenhum segmento do .elf dentro das faixas de flash informadas")
        if not res.ok:
            bad = next(s for s in res.segments if not s.ok)
            return self._fail(f"flash diferente do .elf {image.path.name} "
                              f"(1º byte diferente em 0x{bad.first_diff:08X})",
                              measured=f"CRC {bad.crc_target:08X}",
                              expected=f"CRC {bad.crc_elf:08X}")
        if p.versao_esperada.strip() and versao != p.versao_esperada.strip():
            return self._fail(f"versão lida '{versao}' ≠ esperada '{p.versao_esperada.strip()}'",
                              measured=versao, expected=p.versao_esperada.strip())
        msg = f"flash confere com {image.path.name} ({res.compared_bytes} bytes)"
        return self._pass(msg + (f"; versão {versao}" if versao else ""),
                          measured=image.sha256[:16])
