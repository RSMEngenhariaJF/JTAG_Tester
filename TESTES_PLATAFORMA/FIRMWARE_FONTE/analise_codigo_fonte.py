"""Bloco — análise do código-fonte C do firmware com o GCC (avisos + -fanalyzer).

Não precisa de placa: compila cada .c do projeto só para diagnóstico, com o
arm-none-eabi-gcc do STM32CubeIDE, e separa os avisos nas categorias do instituto
(conversões, ponto flutuante, máquina de estados, ponteiro nulo, não inicializada,
pilha, alinhamento). Flags de cada arquivo: compile_commands.json, .cproject do
STM32CubeIDE ou, sem nenhum dos dois, a pasta com os .c (includes deduzidos).

Aviso do compilador é suspeita, não defeito confirmado: revise cada item no código.
"""

import json
from pathlib import Path

from core import paths
from core.analysis.evidence import csv_text, save_evidence
from core.analysis.metrics import Measurement, MeasurementSet
from core.firmware.blockkit import table
from core.firmware.context import elf_path, probe_name
from core.firmware.source_check import (
    CAT_STACK,
    SEV_RANK,
    CheckOptions,
    discover,
    find_gcc,
    find_project_dir,
    mapping_rows,
    raw_evidence,
    run_check,
    split_command,
)
from tests_builtin.base import BuiltinTest, TestResult
from tests_builtin.params import Bool, Choice, Int, Text

_PROJETO_HELP = ("Pasta do projeto do STM32CubeIDE (com .cproject), um compile_commands.json "
                 "ou uma pasta só com .c. Relativo à raiz do repositório ou absoluto. Vazio = "
                 "a pasta acima do .elf do projeto que tiver .cproject ou "
                 "compile_commands.json.")
_FLAGS_HELP = ("Entram por último na linha do GCC. Ex.: -Wpadded (desligado por ser ruidoso), "
               "-Wcast-align=strict, -DSTM32H753xx, -mcpu=cortex-m4, -Og (troca a otimização "
               "da análise, que é -O0 para o -fanalyzer achar mais).")


class FirmwareAnaliseCodigoFonte(BuiltinTest):
    """Avisos do GCC e do analisador estático no código C do firmware, sem placa."""

    name        = "Firmware — Análise do código-fonte C (GCC, sem placa)"
    category    = "Firmware"
    description = ("Compila cada .c do firmware só para diagnóstico com o GCC do "
                   "STM32CubeIDE (avisos + -fanalyzer) e aponta arquivo e linha de "
                   "conversões perigosas, switch incompleto, ponteiro nulo, variável não "
                   "inicializada e uso de pilha por função.")
    params = {
        "projeto":            Text("Projeto (pasta ou compile_commands.json)", "",
                                   "vazio = pasta do .elf do projeto", help=_PROJETO_HELP),
        "configuracao":       Text("Configuração do .cproject", "", "vazio = Debug",
                                   help="Debug, Release... (só para .cproject)"),
        "incluir_vendor":     Bool("Incluir Drivers/ e Middlewares/", False,
                                   help="Código do fabricante (HAL, CMSIS, FreeRTOS). Lento "
                                        "e ruidoso; desligado por padrão."),
        "limite_pilha_bytes": Int("Limite de pilha por função", 1024, 0, 1_000_000, "bytes",
                                  help="-Wstack-usage: avisa funções acima disto. 0 = "
                                       "desligado."),
        "reprovar":           Choice("Reprovar a partir de", ("alta", "média", "nunca"),
                                     "alta"),
        "extra_flags":        Text("Flags extras do GCC", "", "ex.: -Wpadded", help=_FLAGS_HELP),
        "usar_clang_tidy":    Bool("Usar clang-tidy se já instalado", True,
                                   help="Nunca instala: sem o clang-tidy na máquina, só o GCC "
                                        "é usado."),
    }

    def _run(self, pal) -> TestResult:
        p = self.p
        projeto = self._projeto(p.projeto)
        if isinstance(projeto, str):
            return self._fail(projeto)
        gcc = find_gcc()
        if gcc is None:
            return self._fail("arm-none-eabi-gcc não encontrado: instale o STM32CubeIDE "
                              "(já homologado) ou defina ARM_GCC_DIR")
        try:
            setup = discover(projeto, p.configuracao)
            extra = tuple(split_command(p.extra_flags))
            rep = run_check(setup, CheckOptions(
                stack_limit=p.limite_pilha_bytes, extra=extra,
                include_vendor=p.incluir_vendor, use_clang_tidy=p.usar_clang_tidy), gcc)
        except ValueError as exc:
            return self._fail(str(exc))

        self.audit["firmware"] = {
            "projeto": str(setup.root), "origem das flags": setup.kind + (
                f" ({setup.origin})" if setup.origin else ""),
            "configuração": setup.configuration or "—",
            "arquivos analisados": str(sum(1 for r in rep.runs if r.tool == "gcc")),
            "compilador": rep.gcc, "versão do GCC": rep.gcc_version,
            "clang-tidy": rep.clang_tidy or "não instalado (não usado)",
            "sonda": probe_name(getattr(pal, "mem", None)),
        }
        tabelas = [table("Resumo por categoria",
                         ["Categoria", "Alta", "Média", "Baixa", "Total"], rep.summary(),
                         [52, 12, 12, 12, 12])]
        for cat, items in rep.by_category().items():
            if not items:
                continue
            rows = [[f.severity.upper(), f.where, f.function or "—",
                     f.message + ("\n" + "\n".join(f.events) if f.events else ""),
                     f.flag] for f in items]
            tabelas.append(table(cat, ["Gravidade", "Arquivo:linha", "Função", "Mensagem",
                                       "Flag"], rows, [9, 22, 14, 37, 18]))
        pilha = sorted((f for f in rep.findings if f.category == CAT_STACK and f.stack_bytes),
                       key=lambda f: -(f.stack_bytes or 0))
        if pilha:
            tabelas.append(table(f"Funções acima de {p.limite_pilha_bytes} bytes de pilha "
                                 "(medido sem otimização)", ["Função", "Bytes", "Onde"],
                                 [[f.function or "—", f.stack_bytes, f.where] for f in pilha],
                                 [40, 15, 45]))
        if rep.errors:
            tabelas.append(table("Erros de compilação (arquivo não analisado por completo)",
                                 ["Erro"], [[e] for e in rep.errors], [100]))
        tabelas.append(table("Critério de gravidade (core.firmware.source_check.RULES)",
                             ["Flag (regex)", "Categoria", "Gravidade", "Por quê"],
                             mapping_rows(), [34, 30, 10, 26]))
        self.audit["tabelas"] = tabelas

        passos = [["1", "GCC", "", "--version", rep.gcc_version],
                  ["2", "Flags", "", " ".join(rep.flags),
                   "recusadas: " + (" ".join(rep.unsupported) or "nenhuma")]]
        for r in sorted(rep.runs, key=lambda r: (r.tool, r.source)):
            obs = "; ".join(r.errors) if r.errors else f"{r.found} diagnóstico(s)"
            passos.append([str(len(passos) + 1), r.tool, f"{r.duration_s * 1000:.0f}",
                           r.command_line(), obs])
        for n in rep.notes:
            passos.append([str(len(passos) + 1), "Observação", "", n, ""])
        self.audit["passos"] = passos

        header = ["gravidade", "categoria", "arquivo", "linha", "coluna", "funcao", "flag",
                  "mensagem", "caminho_analisador", "cwe", "ferramenta"]
        linhas = [[f.severity, f.category, f.file, f.line, f.column, f.function, f.flag,
                   f.message, " | ".join(f.events), f.cwe or "", f.tool] for f in rep.findings]
        ev = save_evidence(self.name, "analise_codigo_fonte.csv", csv_text(header, linhas),
                           f"{len(linhas)} aviso(s) em {len(rep.runs)} execução(ões)")
        ev_raw = save_evidence(self.name, "analise_codigo_fonte_bruto.json",
                               json.dumps(raw_evidence(rep), ensure_ascii=False, indent=1),
                               "saída bruta do GCC (JSON) e linhas de comando",
                               folder=ev.path.parent)
        self.audit["evidencias"] = [ev.row(), ev_raw.row()]

        conta = rep.counts()
        ms = MeasurementSet()
        corte = SEV_RANK.get(p.reprovar, -1)          # "nunca" = nenhuma gravidade reprova
        for s, n in conta.items():
            reprova = SEV_RANK[s] <= corte
            ms.add(Measurement(f"fonte_{s.replace('é', 'e')}", n, "avisos",
                               limit_max=0 if reprova else None,
                               description=f"avisos de gravidade {s} no código-fonte",
                               limit_source="parâmetro do bloco" if reprova else ""))
        ms.add(Measurement("fonte_erros_compilacao", len(rep.errors), "erros", limit_max=0,
                           description="arquivos que não compilaram (análise incompleta)",
                           limit_source="padrão do teste"))
        msg = (f"{conta['alta']} alta, {conta['média']} média, {conta['baixa']} baixa em "
               f"{sum(1 for r in rep.runs if r.tool == 'gcc')} arquivo(s)")
        if rep.errors:
            return self._fail(f"{msg}; {len(rep.errors)} erro(s) de compilação: "
                              f"{rep.errors[0]}", measurements=ms)
        if not ms.all_within_limits():
            piores = [f"{f.where} ({f.flag})" for f in rep.findings
                      if SEV_RANK[f.severity] <= corte]
            return self._fail(f"{msg}: {', '.join(piores[:4])}", measurements=ms)
        return self._pass(msg, measurements=ms)

    @staticmethod
    def _projeto(texto: str) -> Path | str:
        """Caminho do projeto (Path) ou mensagem de erro (str)."""
        texto = texto.strip().strip('"')
        if texto:
            p = Path(texto)
            p = p if p.is_absolute() else paths.ROOT / p
            return p if p.exists() else f"projeto não encontrado: {p}"
        elf = elf_path()
        if elf is None:
            return ("informe o parâmetro Projeto (pasta do STM32CubeIDE ou "
                    "compile_commands.json) ou o .elf do projeto")
        achado = find_project_dir(elf)
        return achado or (f"nenhum .cproject ou compile_commands.json acima de {elf}: "
                          "informe o parâmetro Projeto")
