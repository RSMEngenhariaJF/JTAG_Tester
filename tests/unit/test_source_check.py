"""Fase 5 — análise do código-fonte C (core.firmware.source_check e o bloco).

Os testes de leitura (compile_commands.json, .cproject, saída do GCC, classificação)
rodam sempre. Os que executam o GCC são pulados se o arm-none-eabi-gcc não existir.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from core import paths
from core.firmware import source_check as sc
from tests_builtin.base import TestStatus
from tests_builtin.loader import PluginLoader

ROOT = Path(__file__).resolve().parents[2]
FIX = ROOT / "tests" / "fixtures" / "fonte_c"
CC_JSON = FIX / "cmake_build" / "compile_commands.json"
BLOCK = ROOT / "TESTES_PLATAFORMA" / "FIRMWARE_FONTE" / "analise_codigo_fonte.py"

GCC = sc.find_gcc()
needs_gcc = pytest.mark.skipif(GCC is None, reason="arm-none-eabi-gcc não encontrado")

# Defeitos plantados no projeto sintético: (arquivo:linha, flag)
PLANTED = {
    ("Core/Src/sensor.c:7", "-Wsign-compare"),
    ("Core/Src/sensor.c:8", "-Wsign-compare"),
    ("Core/Src/sensor.c:18", "-Wsign-conversion"),
    ("Core/Src/sensor.c:19", "-Wconversion"),
    ("Core/Src/sensor.c:26", "-Wdouble-promotion"),
    ("Core/Src/sensor.c:26", "-Wfloat-conversion"),
    ("Core/Src/estado.c:8", "-Wswitch"),
    ("Core/Src/estado.c:8", "-Wswitch-default"),
    ("Core/Src/estado.c:12", "-Wimplicit-fallthrough="),
    ("Core/Src/estado.c:25", "-Wanalyzer-use-of-uninitialized-value"),
    ("Core/Src/estado.c:31", "-Wanalyzer-possible-null-dereference"),
    ("Core/Src/estado.c:37", "-Wstack-usage="),
}


@pytest.fixture(autouse=True)
def _ambiente(tmp_path, monkeypatch):
    import core.project.config as cfg
    monkeypatch.setattr(paths, "RESULTS_DIR", tmp_path / "resultados")
    monkeypatch.setattr(cfg, "get_active_project", lambda: None)


def _rel(units, base=FIX):
    return sorted(u.source.relative_to(base).as_posix() for u in units)


# ── Linha de comando ─────────────────────────────────────────────────────────

def test_split_command_preserva_caminhos_windows_e_aspas():
    cmd = r'gcc -I"C:\ST\proj dir\Inc" -DNAME=\"x\" C:\src\main.c -o "out dir\m.o"'
    assert sc.split_command(cmd) == ["gcc", r"-IC:\ST\proj dir\Inc", '-DNAME="x"',
                                     r"C:\src\main.c", "-o", r"out dir\m.o"]
    assert sc.split_command("a 'b c' \"d\\\"e\"") == ["a", "b c", 'd"e']


def test_clean_args_remove_saida_dependencias_e_werror(tmp_path):
    src = tmp_path / "a.c"
    args = ["-mcpu=cortex-m4", "-O2", "-g3", "-Werror", "-Werror=switch", "-MMD", "-MP",
            "-MF", "a.d", "-o", "a.o", "-c", "a.c", "-fstack-usage", "-ffunction-sections",
            "-fdiagnostics-color=always", "-I../Inc", "-DX=1"]
    assert sc.clean_args(args, src, tmp_path) == [
        "-mcpu=cortex-m4", "-Wswitch", "-ffunction-sections", "-I../Inc", "-DX=1"]


# ── compile_commands.json ────────────────────────────────────────────────────

def test_compile_commands_resolve_pastas_e_flags():
    s = sc.load_compile_commands(CC_JSON)
    assert s.kind == "compile_commands" and s.root == FIX.resolve()
    assert _rel(s.units) == ["Core/Src/estado.c", "Core/Src/sensor.c",
                             "Drivers/STM32H7xx_HAL_Driver/Src/hal_falso.c"]
    u = next(u for u in s.units if u.source.name == "sensor.c")
    assert u.directory == FIX.resolve()
    assert "-ICore/Inc" in u.args and "-DAPP_BUFFER_LEN=2048" in u.args
    assert not {"-Werror", "-MMD", "-c", "-o", "-Og", "-g3"} & set(u.args)
    e = next(u for u in s.units if u.source.name == "estado.c")   # campo "command"
    assert "-ICore/Inc" in e.args and "-fstack-usage" not in e.args


def test_compile_commands_invalido(tmp_path):
    (tmp_path / "compile_commands.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="lista"):
        sc.load_compile_commands(tmp_path / "compile_commands.json")
    (tmp_path / "compile_commands.json").write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="nenhum arquivo"):
        sc.load_compile_commands(tmp_path / "compile_commands.json")


# ── .cproject ────────────────────────────────────────────────────────────────

def test_parse_cproject_configuracoes():
    debug, release = sc.parse_cproject(FIX / ".cproject")
    assert (debug.name, release.name) == ("Debug", "Release")
    assert debug.mcu == "STM32H753ZITx" and debug.core_id == "0"
    assert (debug.fpu, debug.float_abi, debug.std) == ("fpv5-d16", "hard", "gnu11")
    assert debug.optimization == "-Og" and release.optimization == "-Os"
    assert debug.defines == ["DEBUG", "USE_HAL_DRIVER", "STM32H753xx", "APP_BUFFER_LEN=2048"]
    assert debug.includes[0] == "../Core/Inc"
    assert ("Drivers", ("STM32H7xx_HAL_Driver",)) in release.source_entries


def test_setup_from_cproject_debug():
    s = sc.setup_from_cproject(FIX)
    assert s.kind == "cproject" and s.configuration == "Debug"
    assert _rel(s.units) == ["Core/Src/estado.c", "Core/Src/sensor.c",
                             "Drivers/STM32H7xx_HAL_Driver/Src/hal_falso.c"]
    args = s.units[0].args
    assert args[:4] == ("-mcpu=cortex-m7", "-mthumb", "-mfpu=fpv5-d16", "-mfloat-abi=hard")
    assert f"-I{(FIX / 'Core' / 'Inc').resolve()}" in args
    # ${workspace_loc:/${ProjName}/...} entre aspas
    assert f"-I{(FIX / 'Drivers' / 'STM32H7xx_HAL_Driver' / 'Inc').resolve()}" in args
    assert any("deduzido do MCU" in n for n in s.notes)
    assert not any("inexistentes" in n for n in s.notes)


def test_setup_from_cproject_release_e_configuracao_invalida():
    s = sc.setup_from_cproject(FIX, "release")
    assert _rel(s.units) == ["Core/Src/estado.c", "Core/Src/sensor.c"]   # HAL excluída
    assert "-DAPP_BUFFER_LEN=64" in s.units[0].args and "-DDEBUG" not in s.units[0].args
    with pytest.raises(ValueError, match="há: Debug, Release"):
        sc.setup_from_cproject(FIX, "Teste")


@pytest.mark.parametrize("mcu, core_id, cpu", [
    ("STM32H753ZITx", "0", "cortex-m7"), ("STM32H755ZITx", "1", "cortex-m4"),
    ("STM32F407VGTx", "", "cortex-m4"), ("STM32G071RBTx", "", "cortex-m0plus"),
    ("STM32F030F4Px", "", "cortex-m0"), ("STM32L476RGTx", "", "cortex-m4"),
    ("STM32U575ZITx", "", "cortex-m33"), ("STM32WBA52CGUx", "", "cortex-m33"),
    ("STM32WB55RGVx", "", "cortex-m4"), ("STM32F103C8Tx", "", "cortex-m3"),
    ("STM32MP157", "", ""),
])
def test_core_for_mcu(mcu, core_id, cpu):
    assert sc.core_for_mcu(mcu, core_id) == cpu


def test_resolve_cdt_path(tmp_path):
    proj = tmp_path / "Placa"
    assert sc.resolve_cdt_path("../Core/Inc", proj, "Debug") == (proj / "Core/Inc").resolve()
    assert sc.resolve_cdt_path('"${workspace_loc:/${ProjName}/X/Inc}"', proj, "Debug") == \
        (proj / "X/Inc").resolve()
    assert sc.resolve_cdt_path("${workspace_loc:/Comum/Inc}", proj, "Debug") == \
        (tmp_path / "Comum/Inc").resolve()
    assert sc.resolve_cdt_path("${ProjDirPath}/Y", proj, "Release") == (proj / "Y").resolve()


# ── Descoberta ───────────────────────────────────────────────────────────────

def test_discover_prefere_compile_commands_dado_e_le_cproject_da_pasta():
    assert sc.discover(CC_JSON).kind == "compile_commands"
    assert sc.discover(FIX).kind == "cproject"
    assert sc.discover(FIX / ".cproject").kind == "cproject"


def test_discover_compile_commands_na_pasta(tmp_path):
    (tmp_path / "a.c").write_text("int a;\n", encoding="utf-8")
    (tmp_path / "build").mkdir()
    (tmp_path / "build" / "compile_commands.json").write_text(json.dumps([
        {"directory": "..", "file": "a.c", "command": "gcc -DX -c a.c -o a.o"}]),
        encoding="utf-8")
    (tmp_path / ".cproject").write_text("<cproject/>", encoding="utf-8")
    s = sc.discover(tmp_path)
    assert s.kind == "compile_commands" and s.root == tmp_path.resolve()
    assert s.units[0].args == ("-DX",)


def test_discover_manual(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "inc").mkdir()
    (tmp_path / "src" / "m.c").write_text("int m;\n", encoding="utf-8")
    (tmp_path / "inc" / "m.h").write_text("\n", encoding="utf-8")
    (tmp_path / "Debug").mkdir()
    (tmp_path / "Debug" / "gerado.c").write_text("int g;\n", encoding="utf-8")
    s = sc.discover(tmp_path)
    assert s.kind == "manual" and _rel(s.units, tmp_path) == ["src/m.c"]
    assert "-mcpu=cortex-m4" in s.units[0].args
    assert f"-I{(tmp_path / 'inc').resolve()}" in s.units[0].args
    s2 = sc.manual_setup(tmp_path, ["inc"], ["STM32F407xx"], mcpu="cortex-m4",
                         fpu="fpv4-sp-d16", float_abi="hard")
    assert "-DSTM32F407xx" in s2.units[0].args and "-mfpu=fpv4-sp-d16" in s2.units[0].args
    with pytest.raises(ValueError):
        sc.discover(tmp_path / "nao_existe")


def test_find_project_dir_sobe_a_partir_do_elf():
    assert sc.find_project_dir(FIX / "Core" / "Src" / "estado.c") == FIX.resolve()
    assert sc.find_project_dir(FIX / "Debug" / "fonte_c.elf") == FIX.resolve()


def test_is_vendor():
    assert sc.is_vendor(FIX / "Drivers/STM32H7xx_HAL_Driver/Src/hal_falso.c", FIX)
    assert sc.is_vendor(FIX / "Middlewares/Third_Party/FreeRTOS/tasks.c", FIX)
    assert not sc.is_vendor(FIX / "Core/Src/estado.c", FIX)
    assert not sc.is_vendor(FIX / "Drivers.c", FIX)


def test_funcao_que_contem_a_linha(tmp_path):
    src = tmp_path / "f.c"
    src.write_text("#include <stdint.h>\n"            # 1
                   "static uint32_t\n"                # 2
                   "soma(int a,\n"                    # 3
                   "     int b)\n"                    # 4
                   "{\n"                              # 5
                   "    if (a) {\n"                   # 6
                   "        return a + b;\n"          # 7
                   "    }\n"                          # 8
                   "    return 0;\n"                  # 9
                   "}\n"                              # 10
                   "int global = 3;\n"                # 11
                   "void HAL_X(void) { int y = 1; (void)y; }\n",  # 12
                   encoding="utf-8")
    assert sc._enclosing_function(src, 7) == "soma"
    assert sc._enclosing_function(src, 9) == "soma"
    assert sc._enclosing_function(src, 11) == ""
    assert sc._enclosing_function(src, 12) == "HAL_X"


# ── Leitura da saída do GCC ──────────────────────────────────────────────────

_JSON_SAIDA = json.dumps([
    {"kind": "warning", "message": "dereference of possibly-NULL 'buf'",
     "option": "-Wanalyzer-possible-null-dereference", "metadata": {"cwe": 690},
     "locations": [{"caret": {"file": "Core/Src/x.c", "line": 31, "column": 12}}],
     "path": [{"function": "f", "description": "this call could return NULL",
               "location": {"file": "Core/Src/x.c", "line": 30, "column": 16}},
              {"function": "f", "description": "'buf' could be NULL",
               "location": {"file": "Core/Src/x.c", "line": 31, "column": 12}}]},
    {"kind": "error", "message": "'y' undeclared", "children": [],
     "locations": [{"caret": {"file": "Core/Src/x.c", "line": 5, "column": 3}}]},
])


def test_parse_json_diagnostics(tmp_path):
    ds = sc.parse_json_diagnostics(_JSON_SAIDA, tmp_path)
    assert [d.kind for d in ds] == ["warning", "error"]
    d = ds[0]
    assert d.file == (tmp_path / "Core/Src/x.c").resolve() and (d.line, d.column) == (31, 12)
    assert d.function == "f" and d.cwe == 690 and len(d.events) == 2
    diag = sc.to_diagnostic(d, tmp_path)
    assert diag.where == "Core/Src/x.c:31"
    assert diag.events[0] == "Core/Src/x.c:30: this call could return NULL"
    assert (diag.category, diag.severity) == (sc.CAT_PTR, "alta")
    # Mensagem do driver antes do JSON não atrapalha
    assert len(sc.parse_json_diagnostics("aviso do driver\n" + _JSON_SAIDA, tmp_path)) == 2


def test_parse_text_diagnostics(tmp_path):
    texto = (
        "C:\\proj\\Core\\Src\\a.c: In function 'app_x':\n"
        "C:\\proj\\Core\\Src\\a.c:7:23: warning: comparison of integer expressions of "
        "different signedness: 'int' and 'unsigned int' [-Wsign-compare]\n"
        "    7 |   for (int i = 0; i < n; i++)\n"
        "Core/Src/b.c:31:12: warning: dereference of possibly-NULL 'buf' [CWE-690] "
        "[-Wanalyzer-possible-null-dereference]\n"
        "Core/Src/b.c:3:10: fatal error: hal.h: No such file or directory\n"
        "Core/Src/b.c:40:1: note: declared here\n"
        "Core/Src/c.c:9:5: warning: narrowing [bugprone-narrowing-conversions]\n")
    ds = sc.parse_text_diagnostics(texto, tmp_path)
    assert [(d.kind, d.flag) for d in ds] == [
        ("warning", "-Wsign-compare"), ("warning", "-Wanalyzer-possible-null-dereference"),
        ("fatal error", ""), ("warning", "bugprone-narrowing-conversions")]
    assert ds[0].function == "app_x" and ds[0].line == 7 and ds[0].column == 23
    assert ds[1].cwe == 690 and ds[1].message == "dereference of possibly-NULL 'buf'"


@pytest.mark.parametrize("flag, msg, cat, sev", [
    ("-Wanalyzer-null-dereference", "", sc.CAT_PTR, "alta"),
    ("-Wanalyzer-use-after-free", "", sc.CAT_PTR, "alta"),
    ("-Wanalyzer-double-free", "", sc.CAT_PTR, "alta"),
    ("-Wanalyzer-malloc-leak", "", sc.CAT_PTR, "alta"),
    ("-Wanalyzer-use-of-uninitialized-value", "", sc.CAT_UNINIT, "alta"),
    ("-Wmaybe-uninitialized", "", sc.CAT_UNINIT, "alta"),
    ("-Wuninitialized", "", sc.CAT_UNINIT, "alta"),
    ("-Wsign-compare", "", sc.CAT_INT, "média"),
    ("-Wsign-conversion", "", sc.CAT_INT, "baixa"),
    ("-Wconversion", "conversion from 'long int' to 'short int'", sc.CAT_INT, "média"),
    ("-Wconversion", "conversion from 'int' to 'float' may change value", sc.CAT_FLOAT,
     "média"),
    ("-Woverflow", "", sc.CAT_INT, "alta"),
    ("-Wstrict-overflow", "", sc.CAT_INT, "média"),
    ("-Wfloat-conversion", "", sc.CAT_FLOAT, "média"),
    ("-Wdouble-promotion", "", sc.CAT_FLOAT, "baixa"),
    ("-Wswitch", "", sc.CAT_SWITCH, "média"),
    ("-Wswitch-enum", "", sc.CAT_SWITCH, "média"),
    ("-Wimplicit-fallthrough=", "", sc.CAT_SWITCH, "média"),
    ("-Wswitch-default", "", sc.CAT_SWITCH, "baixa"),
    ("-Wstack-usage=", "stack usage is 2072 bytes", sc.CAT_STACK, "média"),
    ("-Wstack-usage=", "stack usage might be unbounded", sc.CAT_STACK, "alta"),
    ("-Wcast-align", "", sc.CAT_ALIGN, "média"),
    ("-Wpadded", "", sc.CAT_ALIGN, "baixa"),
    ("-Wnull-dereference", "", sc.CAT_PTR, "alta"),
    ("-Wreturn-type", "", sc.CAT_OTHER, "alta"),
    ("-Wshadow", "", sc.CAT_OTHER, "baixa"),
    ("-Wunused-variable", "", sc.CAT_OTHER, "baixa"),
    ("", "", sc.CAT_OTHER, "baixa"),
    ("clang-analyzer-core.NullDereference", "", sc.CAT_PTR, "alta"),
    ("clang-analyzer-core.uninitialized.Assign", "", sc.CAT_UNINIT, "alta"),
    ("bugprone-narrowing-conversions", "", sc.CAT_INT, "média"),
    ("bugprone-macro-parentheses", "", sc.CAT_OTHER, "baixa"),
])
def test_classify(flag, msg, cat, sev):
    assert sc.classify(flag, msg) == (cat, sev)


def test_mapping_rows_cobre_todas_as_regras():
    rows = sc.mapping_rows()
    assert len(rows) == len(sc.RULES)
    assert all(r[1] in sc.CATEGORIES and r[2] in sc.SEVERITIES for r in rows)


def test_analysis_flags():
    f = sc.analysis_flags(sc.CheckOptions())
    assert "-fanalyzer" in f and "-Wstack-usage=1024" in f and "-Wpadded" not in f
    f = sc.analysis_flags(sc.CheckOptions(padded=True, stack_limit=0, analyzer=False))
    assert "-Wpadded" in f and "-fanalyzer" not in f
    assert not any(x.startswith("-Wstack-usage") for x in f)


def test_run_check_sem_gcc(monkeypatch):
    monkeypatch.setattr(sc, "find_gcc", lambda: None)
    with pytest.raises(ValueError, match="arm-none-eabi-gcc"):
        sc.run_check(sc.setup_from_cproject(FIX))


# ── Com o GCC ────────────────────────────────────────────────────────────────

def _achados(report):
    return {(f.where, f.flag) for f in report.findings}


@needs_gcc
def test_gcc_aceita_as_flags_e_json():
    ok, bad = sc.supported_flags(str(GCC), sc.analysis_flags(sc.CheckOptions(padded=True)))
    assert bad == [] and "-fanalyzer" in ok
    assert sc._flag_ok(str(GCC), sc.JSON_FLAG)
    assert not sc._flag_ok(str(GCC), "-Wflag-que-nao-existe")
    assert "arm-none-eabi-gcc" in sc.gcc_version(str(GCC))


@needs_gcc
def test_run_check_cproject_acha_os_defeitos_plantados():
    rep = sc.run_check(sc.setup_from_cproject(FIX), sc.CheckOptions(use_clang_tidy=False))
    assert rep.errors == [] and rep.json_output
    assert _achados(rep) >= PLANTED, PLANTED - _achados(rep)
    assert not any(f.file.startswith("Drivers/") for f in rep.findings)
    assert rep.setup.vendor_skipped == 1
    assert rep.counts()["alta"] == 2
    nulo = next(f for f in rep.findings if "null" in f.flag)
    assert nulo.function == "app_preenche" and nulo.cwe == 690 and nulo.events
    pilha = next(f for f in rep.findings if f.category == sc.CAT_STACK)
    assert pilha.function == "app_filtro" and pilha.stack_bytes and pilha.stack_bytes > 2048
    funcs = {f.where: f.function for f in rep.findings}
    assert funcs["Core/Src/sensor.c:7"] == "app_conta_maiores"
    assert funcs["Core/Src/estado.c:12"] == "app_proximo"
    # deduplicação: duas promoções a double na mesma linha viram uma
    assert sum(1 for f in rep.findings if f.flag == "-Wdouble-promotion") == 1
    assert rep.duplicates >= 1
    resumo = {r[0]: r[1:] for r in rep.summary()}
    assert resumo[sc.CAT_UNINIT] == [1, 0, 0, 1]
    assert all(r.returncode == 0 and "-fanalyzer" in r.command for r in rep.runs)


@needs_gcc
def test_run_check_compile_commands_igual_ao_cproject():
    rep = sc.run_check(sc.load_compile_commands(CC_JSON),
                       sc.CheckOptions(use_clang_tidy=False))
    assert rep.errors == [] and _achados(rep) >= PLANTED


@needs_gcc
def test_run_check_opcoes_vendor_pilha_e_padded():
    rep = sc.run_check(sc.setup_from_cproject(FIX), sc.CheckOptions(
        include_vendor=True, stack_limit=0, extra=("-Wpadded",), use_clang_tidy=False))
    achados = _achados(rep)
    assert ("Drivers/STM32H7xx_HAL_Driver/Src/hal_falso.c:6", "-Wsign-compare") in achados
    assert not any(f.category == sc.CAT_STACK for f in rep.findings)
    assert ("Core/Inc/app.h:21", "-Wpadded") in achados
    assert sum(1 for f in rep.findings if f.flag == "-Wpadded") == 1   # header deduplicado


@needs_gcc
def test_run_check_release_sem_aviso_de_pilha():
    rep = sc.run_check(sc.setup_from_cproject(FIX, "Release"),
                       sc.CheckOptions(use_clang_tidy=False))
    assert not any(f.category == sc.CAT_STACK for f in rep.findings)   # buffer de 64 bytes


@needs_gcc
def test_run_check_erro_de_compilacao(tmp_path):
    (tmp_path / "quebrado.c").write_text('#include "nao_existe.h"\nint x;\n', encoding="utf-8")
    rep = sc.run_check(sc.manual_setup(tmp_path), sc.CheckOptions(use_clang_tidy=False))
    assert len(rep.errors) == 1 and "nao_existe.h" in rep.errors[0]
    assert rep.runs[0].returncode != 0


# ── Bloco ────────────────────────────────────────────────────────────────────

def _bloco(**params):
    cls = next(c for c in PluginLoader.load_classes(BLOCK)
               if c.__name__ == "FirmwareAnaliseCodigoFonte")
    return cls, cls().configure({"usar_clang_tidy": False, **params})


def test_bloco_sem_projeto_orienta():
    _, b = _bloco()
    r = b.run(SimpleNamespace(mem=None))
    assert r.status == TestStatus.FAIL and "Projeto" in r.message


def test_bloco_projeto_inexistente():
    _, b = _bloco(projeto="tests/fixtures/nao_existe")
    r = b.run(SimpleNamespace(mem=None))
    assert r.status == TestStatus.FAIL and "não encontrado" in r.message


def test_bloco_sem_gcc(monkeypatch):
    cls, b = _bloco(projeto="tests/fixtures/fonte_c")
    monkeypatch.setitem(cls._run.__globals__, "find_gcc", lambda: None)
    r = b.run(SimpleNamespace(mem=None))
    assert r.status == TestStatus.FAIL and "arm-none-eabi-gcc" in r.message


@needs_gcc
def test_bloco_reprova_alta_e_registra_auditoria():
    _, b = _bloco(projeto="tests/fixtures/fonte_c")
    r = b.run(None)                                     # sem placa (pal None)
    assert r.status == TestStatus.FAIL, r.message
    assert r.message.startswith("2 alta")
    assert r.measurements.get("fonte_alta").value == 2
    assert r.measurements.get("fonte_media").value >= 8
    assert r.measurements.get("fonte_erros_compilacao").value == 0
    d = r.details
    titulos = [t["titulo"] for t in d["tabelas"]]
    assert titulos[0] == "Resumo por categoria"
    assert sc.CAT_PTR in titulos and sc.CAT_UNINIT in titulos
    assert any(t.startswith("Funções acima de 1024 bytes") for t in titulos)
    passos = d["passos"]
    assert passos[0][4].startswith("arm-none-eabi-gcc")
    gcc_rows = [p for p in passos if p[1] == "gcc"]
    assert len(gcc_rows) == 2 and all("-fanalyzer" in p[3] for p in gcc_rows)
    assert d["firmware"]["origem das flags"].startswith("cproject")
    csv_rel, _, _ = d["evidencias"][0]
    csv_path = Path(csv_rel) if Path(csv_rel).is_absolute() else paths.ROOT / csv_rel
    assert "app_preenche" in csv_path.read_text(encoding="utf-8")
    bruto = json.loads(Path(d["evidencias"][1][0]).read_text(encoding="utf-8"))
    assert bruto["execucoes"][0]["diagnosticos"]


@needs_gcc
def test_bloco_nunca_reprova_e_compile_commands():
    _, b = _bloco(projeto=str(CC_JSON), reprovar="nunca", limite_pilha_bytes=0)
    r = b.run(SimpleNamespace(mem=None))
    assert r.status == TestStatus.PASS, r.message
    assert r.details["firmware"]["origem das flags"].startswith("compile_commands")
    assert not any(t["titulo"].startswith("Funções acima") for t in r.details["tabelas"])
