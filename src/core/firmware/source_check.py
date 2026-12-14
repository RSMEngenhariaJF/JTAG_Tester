"""Análise do código-fonte C do firmware com o próprio GCC (avisos + ``-fanalyzer``).

Não precisa de placa nem de ferramenta nova: usa o arm-none-eabi-gcc que vem com o
STM32CubeIDE (o mesmo do build). Cada arquivo .c é compilado só para diagnóstico
(``-c -o <temporário>``) com um conjunto de avisos e o analisador estático do GCC;
os diagnósticos saem em JSON (``-fdiagnostics-format=json-stderr``, GCC 10 a 14) ou,
se a versão não suportar, em texto, e são classificados nas categorias do instituto.

Por que ``-c`` e não ``-fsyntax-only``: com ``-fsyntax-only`` o GCC 14.3 para antes
do "middle-end" e não emite ``-fanalyzer``, ``-Wimplicit-fallthrough`` nem
``-Wstack-usage`` (conferido com o GCC 14.3 do STM32CubeIDE 2.2).

Por que ``-O0`` por padrão: no GCC 14.3 o analisador deixou de apontar variável não
inicializada e ponteiro nulo depois de malloc quando a otimização estava ligada
(``-Og``/``-O2`` eliminam o caminho antes da análise). A otimização do projeto é
substituída por ``CheckOptions.optimization``; ``-Wstack-usage`` então mede a pilha
sem otimização (pessimista em relação ao build -Og/-O2).

Como saber as flags de cada arquivo, em ordem de preferência:

1. ``compile_commands.json`` (CMake ou STM32CubeIDE 2.x exportam);
2. ``.cproject`` do STM32CubeIDE: include paths (``-I``), símbolos (``-D``), MCU
   (``-mcpu`` deduzido do ``target_mcu``), ``-mfpu``, ``-mfloat-abi``, ``-std``;
3. parâmetros manuais: pasta com .c, pastas de include, defines e ``-mcpu``.

Gravidade (critério documentado; ``RULES`` é a fonte usada no código):

=====================================================  =========  ==========================
Diagnóstico                                            Gravidade  Por quê
=====================================================  =========  ==========================
analisador: ponteiro nulo, uso após liberar, liberar   alta       falha de memória certa
duas vezes, vazamento, fora dos limites                           ou provável no caminho
variável não inicializada (aviso ou analisador)        alta       valor indefinido
recursão infinita, pilha possivelmente sem limite      alta       estouro de pilha
-Woverflow, deslocamentos inválidos                    alta       comportamento indefinido
-Wreturn-type, -Wnull-dereference, -Wuse-after-free    alta       erro de lógica/memória
-Wsign-compare, -Wconversion (inteiro estreitado)      média      valor muda sem aviso
-Wfloat-conversion, conversão inteiro↔float            média      perda de precisão
switch sem caso do enum, fallthrough implícito         média      máquina de estados
-Wstack-usage (acima do limite), -Wframe-larger-than   média      consumo de pilha
-Wcast-align, membro de struct packed                  média      acesso desalinhado
-Wsign-conversion, -Wdouble-promotion                  baixa      quase sempre intencional
-Wswitch-default, -Wpadded, -Wshadow, demais avisos    baixa      estilo/robustez
=====================================================  =========  ==========================

Nome da função: vem do caminho do analisador ou, para os demais avisos, de uma heurística
sobre o fonte (cabeçalho e ``}`` na coluna 0, estilo do CubeMX).

Código do fabricante (``Drivers/`` e ``Middlewares/``, layout do CubeMX) fica de fora
por padrão: não é compilado e os avisos vindos dos seus headers são descartados.

clang-tidy é usado só se já estiver instalado (PATH, STM32CubeIDE ou LLVM). Instalar
exige aprovação da TI e conferência de licença (Apache-2.0 WITH LLVM-exception).
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

# ── Categorias e gravidade ───────────────────────────────────────────────────

CAT_INT = "Overflow/underflow e conversão signed/unsigned"
CAT_FLOAT = "Ponto flutuante (precisão/double)"
CAT_SWITCH = "Máquina de estados (switch incompleto/fallthrough)"
CAT_PTR = "Ponteiro nulo / uso após liberar (analisador)"
CAT_UNINIT = "Variável não inicializada"
CAT_STACK = "Pilha (uso por função, -Wstack-usage)"
CAT_ALIGN = "Alinhamento/padding"
CAT_OTHER = "Outros"
CATEGORIES = (CAT_INT, CAT_FLOAT, CAT_SWITCH, CAT_PTR, CAT_UNINIT, CAT_STACK, CAT_ALIGN,
              CAT_OTHER)

SEVERITIES = ("alta", "média", "baixa")
SEV_RANK = {s: i for i, s in enumerate(SEVERITIES)}

VENDOR_DIRS = ("drivers", "middlewares")


@dataclass(frozen=True)
class Rule:
    """Regra de classificação: ``pattern`` casa com o nome da flag (sem o ``-W``)."""

    pattern:  str
    category: str
    severity: str
    why:      str


def _r(pattern: str, category: str, severity: str, why: str) -> Rule:
    return Rule(pattern, category, severity, why)


# Ordem importa: a primeira regra que casa vence. Padrões são regex com ^...$ implícitos.
RULES: tuple[Rule, ...] = (
    # Analisador do GCC (-fanalyzer)
    _r(r"analyzer-use-of-uninitialized-value", CAT_UNINIT, "alta", "valor indefinido"),
    _r(r"analyzer-(possible-)?null-(dereference|argument)", CAT_PTR, "alta",
       "ponteiro nulo desreferenciado"),
    _r(r"analyzer-(use-after-free|double-free|free-of-non-heap|mismatching-deallocation"
       r"|use-of-pointer-in-stale-stack-frame|out-of-bounds|.*-leak|deref-before-check"
       r"|write-to-const|write-to-string-literal)", CAT_PTR, "alta", "falha de memória"),
    _r(r"analyzer-infinite-(recursion|loop)", CAT_STACK, "alta", "recursão/laço sem fim"),
    _r(r"analyzer-shift-count-.*", CAT_INT, "alta", "deslocamento indefinido"),
    _r(r"analyzer-.*", CAT_PTR, "média", "outro achado do analisador"),
    # Memória (fora do analisador)
    _r(r"null-dereference|use-after-free|free-nonheap-object|return-local-addr"
       r"|dangling-pointer(=\d*)?|array-bounds(=\d*)?|stringop-overflow(=\d*)?",
       CAT_PTR, "alta", "falha de memória"),
    # Não inicializada
    _r(r"(maybe-)?uninitialized", CAT_UNINIT, "alta", "valor indefinido"),
    # Inteiros
    _r(r"overflow|shift-count-(overflow|negative)|shift-negative-value|shift-overflow(=\d*)?"
       r"|div-by-zero", CAT_INT, "alta", "comportamento indefinido"),
    _r(r"sign-compare|strict-overflow(=\d*)?|type-limits|bool-compare", CAT_INT, "média",
       "comparação muda de sentido com valores negativos/limites"),
    _r(r"sign-conversion|char-subscripts", CAT_INT, "baixa", "quase sempre intencional"),
    _r(r"conversion", CAT_INT, "média", "valor pode mudar na conversão"),
    # Ponto flutuante
    _r(r"float-conversion|float-equal", CAT_FLOAT, "média", "perda de precisão"),
    _r(r"double-promotion|unsuffixed-float-constants", CAT_FLOAT, "baixa",
       "conta em double (lenta em FPU de precisão simples)"),
    # Máquina de estados
    _r(r"switch|switch-enum|implicit-fallthrough(=\d*)?|switch-outside-range|switch-bool",
       CAT_SWITCH, "média", "caso não tratado/caindo no próximo"),
    _r(r"switch-default|switch-unreachable", CAT_SWITCH, "baixa", "robustez"),
    # Pilha
    _r(r"infinite-recursion", CAT_STACK, "alta", "estouro de pilha"),
    _r(r"stack-usage(=.*)?|frame-larger-than(=.*)?|vla(-larger-than=.*)?"
       r"|alloca(-larger-than=.*)?", CAT_STACK, "média", "consumo de pilha"),
    # Alinhamento
    _r(r"cast-align(=strict)?|address-of-packed-member", CAT_ALIGN, "média",
       "acesso desalinhado"),
    _r(r"padded|packed(-not-aligned)?|packed-bitfield-compat", CAT_ALIGN, "baixa",
       "memória desperdiçada / layout"),
    # Outros relevantes
    _r(r"return-type|implicit-function-declaration|implicit-int|incompatible-pointer-types"
       r"|int-conversion", CAT_OTHER, "alta", "erro de tipo/retorno"),
    _r(r"format(-.*)?(=\d*)?|parentheses|misleading-indentation|sequence-point"
       r"|restrict|sizeof-.*|memset-.*|logical-.*|int-in-bool-context", CAT_OTHER, "média",
       "erro de lógica provável"),
)

# clang-tidy (nome do check, sem "-W")
CLANG_RULES: tuple[Rule, ...] = (
    _r(r"clang-analyzer-core\.uninitialized\..*|clang-analyzer-core\.UndefinedBinaryOperatorResult"
       r"|clang-analyzer-core\.CallAndMessage", CAT_UNINIT, "alta", "valor indefinido"),
    _r(r"clang-analyzer-(core\.(NullDereference|NonNullParamChecker)|unix\.Malloc.*"
       r"|cplusplus\.NewDelete.*|security\.ArrayBound.*|unix\.cstring\..*)",
       CAT_PTR, "alta", "falha de memória"),
    _r(r"clang-analyzer-core\.(DivideZero|BitwiseShift)", CAT_INT, "alta",
       "comportamento indefinido"),
    _r(r"bugprone-(narrowing-conversions|signed-char-misuse|integer-division"
       r"|implicit-widening-of-multiplication-result|too-small-loop-variable)",
       CAT_INT, "média", "valor pode mudar"),
    _r(r"bugprone-switch-missing-default-case", CAT_SWITCH, "baixa", "robustez"),
    _r(r"clang-analyzer-.*", CAT_PTR, "média", "outro achado do analisador"),
)


def classify(flag: str, message: str = "") -> tuple[str, str]:
    """(categoria, gravidade) de um diagnóstico do GCC ou do clang-tidy.

    ``flag`` é a opção que gerou o aviso (``-Wsign-compare``) ou o check do clang-tidy.
    """
    name = flag.strip()
    if name.startswith(("clang-", "bugprone-", "cert-", "misc-")):
        for rule in CLANG_RULES:
            if re.fullmatch(rule.pattern, name):
                return rule.category, rule.severity
        return CAT_OTHER, "baixa"
    name = name[2:] if name.startswith("-W") else name
    if name in ("conversion",) and re.search(r"\b(float|double)\b", message):
        return CAT_FLOAT, "média"            # -Wconversion entre inteiro e ponto flutuante
    if name.startswith("stack-usage") and "unbounded" in message:
        return CAT_STACK, "alta"
    for rule in RULES:
        if re.fullmatch(rule.pattern, name):
            return rule.category, rule.severity
    return CAT_OTHER, "baixa"


def mapping_rows() -> list[list[str]]:
    """Critério de gravidade em tabela, para o relatório (padrão → categoria, gravidade)."""
    return [["-W" + r.pattern, r.category, r.severity, r.why] for r in RULES]


# ── Ferramentas ──────────────────────────────────────────────────────────────

def _exe(name: str) -> str:
    return name + (".exe" if os.name == "nt" else "")


def find_gcc() -> Path | None:
    """arm-none-eabi-gcc: PATH, ARM_GCC_DIR ou STM32CubeIDE em C:/ST (como stubs/build_stubs)."""
    exe = _exe("arm-none-eabi-gcc")
    if found := shutil.which(exe):
        return Path(found)
    if env := os.environ.get("ARM_GCC_DIR"):
        cand = Path(env) / exe
        if cand.is_file():
            return cand
    pattern = f"STM32CubeIDE*/STM32CubeIDE/plugins/*gnu-tools*/tools/bin/{exe}"
    for cand in sorted(Path("C:/ST").glob(pattern), reverse=True):
        return cand
    return None


def find_clang_tidy() -> Path | None:
    """clang-tidy já instalado (PATH, STM32CubeIDE, LLVM). Nunca instala nada."""
    exe = _exe("clang-tidy")
    if found := shutil.which(exe):
        return Path(found)
    patterns = [("C:/ST", f"STM32CubeIDE*/STM32CubeIDE/plugins/*/tools/bin/{exe}"),
                ("C:/Program Files/LLVM", f"bin/{exe}")]
    for base, pattern in patterns:
        for cand in sorted(Path(base).glob(pattern), reverse=True):
            return cand
    return None


CLANG_TIDY_NOTE = ("clang-tidy não encontrado nesta máquina: análise feita só com o GCC. "
                   "Instalar o clang-tidy exige aprovação da TI e conferência de licença "
                   "(Apache-2.0 WITH LLVM-exception).")


def _run(cmd: Sequence[str], cwd: Path | None = None, timeout: float = 60,
         stdin: str | None = "") -> subprocess.CompletedProcess[str]:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(list(cmd), cwd=cwd, input=stdin, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout,
                          creationflags=flags)


@lru_cache(maxsize=8)
def gcc_version(gcc: str) -> str:
    """Primeira linha de ``gcc --version``."""
    try:
        out = _run([gcc, "--version"], timeout=30).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        return f"(falhou: {exc})"
    return out.splitlines()[0].strip() if out else "(sem saída)"


@lru_cache(maxsize=256)
def _flag_ok(gcc: str, flag: str) -> bool:
    import tempfile
    try:                     # pasta temporária: flags de diagnóstico em arquivo (sarif) gravam ali
        with tempfile.TemporaryDirectory(prefix="gccflag_") as tmp:
            r = _run([gcc, flag, "-fsyntax-only", "-x", "c", "-"], cwd=Path(tmp), timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0 and "unrecognized" not in r.stderr


def supported_flags(gcc: str | Path, flags: Iterable[str]) -> tuple[list[str], list[str]]:
    """(aceitas, recusadas) pelo GCC — cada flag é testada isoladamente (com cache)."""
    ok: list[str] = []
    bad: list[str] = []
    for f in flags:
        (ok if _flag_ok(str(gcc), f) else bad).append(f)
    return ok, bad


@lru_cache(maxsize=8)
def gcc_system_includes(gcc: str) -> tuple[str, ...]:
    """Pastas de include do sistema do GCC (para o clang-tidy achar a newlib)."""
    try:
        err = _run([gcc, "-xc", "-E", "-v", "-"], timeout=30).stderr
    except (OSError, subprocess.SubprocessError):
        return ()
    out, on = [], False
    for line in err.splitlines():
        if line.startswith("#include <...>"):
            on = True
        elif line.startswith("End of search list"):
            break
        elif on and line.startswith(" "):
            out.append(str(Path(line.strip()).resolve()))
    return tuple(out)


# ── Modelo ───────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class CompileUnit:
    """Um .c e as flags do projeto para compilá-lo (sem compilador, -c, -o e o fonte)."""

    source:    Path
    directory: Path
    args:      tuple[str, ...]


@dataclass
class ProjectSetup:
    kind:          str                 # "compile_commands" | "cproject" | "manual"
    root:          Path
    units:         list[CompileUnit]
    origin:        Path | None = None  # arquivo lido (compile_commands.json / .cproject)
    configuration: str = ""
    notes:         list[str] = field(default_factory=list)
    vendor_skipped: int = 0


@dataclass(frozen=True)
class Diagnostic:
    file:     str           # relativo à raiz do projeto (posix) ou absoluto se fora dela
    line:     int
    column:   int
    message:  str
    flag:     str           # "-Wsign-compare", "-Wanalyzer-null-dereference", check do clang-tidy
    category: str
    severity: str
    function: str = ""
    events:   tuple[str, ...] = ()  # caminho do analisador: "estado.c:30: this call could ..."
    cwe:      int | None = None
    tool:     str = "gcc"
    stack_bytes: int | None = None

    @property
    def where(self) -> str:
        return f"{self.file}:{self.line}"


@dataclass
class FileRun:
    source:     str
    command:    list[str]
    cwd:        str
    returncode: int
    duration_s: float
    tool:       str = "gcc"
    errors:     list[str] = field(default_factory=list)
    raw:        Any = None          # JSON do GCC (lista) ou texto do stderr
    found:      int = 0             # diagnósticos (antes do filtro/deduplicação)

    def command_line(self) -> str:
        return _join(self.command)


@dataclass
class CheckOptions:
    warnings:       tuple[str, ...] = ()        # vazio = DEFAULT_WARNINGS
    padded:         bool = False                # -Wpadded (ruidoso)
    stack_limit:    int = 1024                  # -Wstack-usage=N; 0 = desligado
    analyzer:       bool = True                 # -fanalyzer
    optimization:   str = "-O0"                 # ver docstring do módulo
    extra:          tuple[str, ...] = ()        # entram por último (podem sobrescrever)
    include_vendor: bool = False
    use_clang_tidy: bool = True
    timeout_s:      float = 300.0
    jobs:           int = 0                     # 0 = automático


@dataclass
class CheckReport:
    gcc:          str
    gcc_version:  str
    setup:        ProjectSetup
    findings:     list[Diagnostic]
    runs:         list[FileRun]
    flags:        list[str]
    unsupported:  list[str]
    json_output:  bool
    notes:        list[str] = field(default_factory=list)
    clang_tidy:   str = ""
    filtered_vendor: int = 0
    duplicates:   int = 0

    @property
    def errors(self) -> list[str]:
        return [e for r in self.runs if r.tool == "gcc" for e in r.errors]

    def counts(self) -> dict[str, int]:
        return {s: sum(1 for f in self.findings if f.severity == s) for s in SEVERITIES}

    def by_category(self) -> dict[str, list[Diagnostic]]:
        out: dict[str, list[Diagnostic]] = {c: [] for c in CATEGORIES}
        for f in self.findings:
            out[f.category].append(f)
        return out

    def summary(self) -> list[list[Any]]:
        """[categoria, alta, média, baixa, total] na ordem de CATEGORIES."""
        rows = []
        for cat, items in self.by_category().items():
            n = [sum(1 for f in items if f.severity == s) for s in SEVERITIES]
            rows.append([cat, *n, sum(n)])
        return rows


DEFAULT_WARNINGS: tuple[str, ...] = (
    "-Wall", "-Wextra", "-Wconversion", "-Wsign-conversion", "-Wsign-compare",
    "-Wdouble-promotion", "-Wfloat-conversion", "-Wswitch-enum", "-Wswitch-default",
    "-Wimplicit-fallthrough", "-Wcast-align", "-Wshadow", "-Wnull-dereference",
    "-Wstrict-overflow=2", "-Wuninitialized", "-Wmaybe-uninitialized",
)

JSON_FLAG = "-fdiagnostics-format=json-stderr"


def analysis_flags(opt: CheckOptions) -> list[str]:
    """Flags de diagnóstico pedidas (antes de conferir o suporte do GCC)."""
    flags = list(opt.warnings or DEFAULT_WARNINGS)
    if opt.padded:
        flags.append("-Wpadded")
    if opt.stack_limit > 0:
        flags.append(f"-Wstack-usage={int(opt.stack_limit)}")
    if opt.analyzer:
        flags.append("-fanalyzer")
    return flags


# ── Linha de comando ─────────────────────────────────────────────────────────

def split_command(cmd: str) -> list[str]:
    """Divide uma linha de comando como o shell, mas preservando as barras invertidas de
    caminhos Windows: só barra seguida de aspas (escape de aspas) é tratada como escape."""
    out: list[str] = []
    cur: list[str] = []
    quote = ""
    has_token = False
    i = 0
    while i < len(cmd):
        c = cmd[i]
        if c == "\\" and i + 1 < len(cmd) and cmd[i + 1] == '"' and quote != "'":
            cur.append('"')
            has_token = True
            i += 2
            continue
        if quote:
            if c == quote:
                quote = ""
            else:
                cur.append(c)
        elif c in "\"'":
            quote = c
            has_token = True
        elif c.isspace():
            if has_token:
                out.append("".join(cur))
            cur, has_token = [], False
        else:
            cur.append(c)
            has_token = True
        i += 1
    if has_token:
        out.append("".join(cur))
    return out


def _join(cmd: Sequence[str]) -> str:
    return subprocess.list2cmdline(list(cmd)) if os.name == "nt" else shlex.join(cmd)


_DROP_WITH_VALUE = {"-o", "-MF", "-MT", "-MQ"}
_DROP_EXACT = {"-c", "-S", "-E", "-MD", "-MMD", "-MP", "-M", "-MM", "-w", "-Werror",
               "-pedantic-errors", "-flto", "-fstack-usage", "-fcyclomatic-complexity",
               "-fanalyzer"}
_DROP_PREFIX = ("-fdiagnostics-", "-fcallgraph-info", "-save-temps", "-g", "-O", "-flto=",
                "-Wstack-usage=", "-fmax-errors")


def clean_args(args: Sequence[str], source: Path | None = None,
               directory: Path | None = None) -> list[str]:
    """Flags do projeto sem saída, dependências, -Werror e otimização (a análise define)."""
    out: list[str] = []
    skip = False
    src = source.resolve() if source else None
    for a in args:
        if skip:
            skip = False
            continue
        if a in _DROP_WITH_VALUE:
            skip = True
            continue
        if a in _DROP_EXACT or a.startswith(_DROP_PREFIX):
            continue
        if a.startswith("-Werror="):
            out.append("-W" + a[len("-Werror="):])
            continue
        if src is not None and not a.startswith("-") and a.lower().endswith(".c"):
            p = Path(a)
            if not p.is_absolute() and directory is not None:
                p = directory / p
            if p.resolve() == src:
                continue
        out.append(a)
    return out


# ── compile_commands.json ────────────────────────────────────────────────────

def load_compile_commands(path: str | Path, root: str | Path | None = None) -> ProjectSetup:
    """Lê um compile_commands.json. ``directory`` relativo é resolvido a partir do arquivo."""
    path = Path(path).resolve()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"compile_commands.json inválido ({path}): {exc}") from None
    if not isinstance(data, list):
        raise ValueError(f"{path}: esperado uma lista de comandos")
    units: list[CompileUnit] = []
    seen: set[Path] = set()
    for entry in data:
        if not isinstance(entry, dict) or "file" not in entry:
            continue
        d = Path(entry.get("directory") or ".")
        d = (d if d.is_absolute() else path.parent / d).resolve()
        src = Path(entry["file"])
        src = (src if src.is_absolute() else d / src).resolve()
        if src.suffix.lower() != ".c" or src in seen:
            continue
        seen.add(src)
        argv = entry.get("arguments") or split_command(entry.get("command", ""))
        units.append(CompileUnit(src, d, tuple(clean_args(argv[1:], src, d))))
    if not units:
        raise ValueError(f"{path}: nenhum arquivo .c encontrado")
    base = Path(root).resolve() if root else _common_root([u.source for u in units], path.parent)
    return ProjectSetup("compile_commands", base, units, origin=path)


def _common_root(sources: list[Path], fallback: Path) -> Path:
    try:
        common = Path(os.path.commonpath([str(s.parent) for s in sources]))
    except ValueError:
        return fallback
    # Sobe até a pasta que contém Core/, Drivers/ ou o .cproject (raiz do projeto CubeMX)
    for cand in (common, *common.parents):
        if (cand / ".cproject").is_file() or (cand / "Core").is_dir() or \
                (cand / "Drivers").is_dir():
            return cand
    return common


# ── .cproject (STM32CubeIDE) ─────────────────────────────────────────────────

_CORE_BY_FAMILY: tuple[tuple[str, str], ...] = (
    ("WBA", "cortex-m33"), ("WB0", "cortex-m0plus"), ("WB", "cortex-m4"),
    ("WL", "cortex-m4"), ("H7R", "cortex-m7"), ("H7S", "cortex-m7"), ("H7", "cortex-m7"),
    ("H5", "cortex-m33"), ("N6", "cortex-m55"), ("U5", "cortex-m33"), ("U3", "cortex-m33"),
    ("U0", "cortex-m0plus"), ("L5", "cortex-m33"), ("L4", "cortex-m4"), ("L1", "cortex-m3"),
    ("L0", "cortex-m0plus"), ("G4", "cortex-m4"), ("G0", "cortex-m0plus"),
    ("F7", "cortex-m7"), ("F4", "cortex-m4"), ("F3", "cortex-m4"), ("F2", "cortex-m3"),
    ("F1", "cortex-m3"), ("F0", "cortex-m0"), ("C0", "cortex-m0plus"),
)


def core_for_mcu(mcu: str, core_id: str = "") -> str:
    """'STM32H753ZITx' → 'cortex-m7'. H7 dual-core com core_id 1 → 'cortex-m4'."""
    name = mcu.upper().removeprefix("STM32")
    for prefix, core in _CORE_BY_FAMILY:
        if name.startswith(prefix):
            if prefix == "H7" and core_id.strip() == "1":
                return "cortex-m4"
            return core
    return ""


@dataclass
class CProjectConfig:
    name:         str
    includes:     list[str] = field(default_factory=list)   # como estão no arquivo
    defines:      list[str] = field(default_factory=list)
    mcu:          str = ""
    core_id:      str = ""
    mcpu:         str = ""
    fpu:          str = ""
    float_abi:    str = ""
    std:          str = ""
    optimization: str = ""
    other_flags:  list[str] = field(default_factory=list)
    source_entries: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)

    def flags(self, project_dir: Path) -> list[str]:
        f: list[str] = []
        if self.mcpu:
            f += [f"-mcpu={self.mcpu}", "-mthumb"]
        if self.fpu:
            f.append(f"-mfpu={self.fpu}")
        if self.float_abi:
            f.append(f"-mfloat-abi={self.float_abi}")
        if self.std:
            f.append(f"-std={self.std}")
        f += [f"-D{d}" for d in self.defines]
        f += [f"-I{p}" for p in self.include_dirs(project_dir)]
        f += clean_args(self.other_flags)
        return f

    def include_dirs(self, project_dir: Path) -> list[Path]:
        return [resolve_cdt_path(p, project_dir, self.name) for p in self.includes]


def resolve_cdt_path(value: str, project_dir: Path, configuration: str) -> Path:
    """Caminho do CDT → absoluto. Relativo = pasta do build (<projeto>/<configuração>)."""
    v = value.strip().strip('"')
    proj = re.escape("${ProjName}")
    v = re.sub(r"\$\{workspace_loc:/" + proj + r"(/[^}]*)?\}",
               lambda m: str(project_dir) + (m.group(1) or ""), v)
    v = re.sub(r"\$\{workspace_loc:/([^/}]+)(/[^}]*)?\}",
               lambda m: str(project_dir.parent / m.group(1)) + (m.group(2) or ""), v)
    v = v.replace("${ProjDirPath}", str(project_dir)).replace("${ProjName}", project_dir.name)
    p = Path(v)
    return (p if p.is_absolute() else project_dir / (configuration or "Debug") / p).resolve()


def _enum_suffix(value: str) -> str:
    return value.rsplit(".value.", 1)[-1] if ".value." in value else value


def parse_cproject(path: str | Path) -> list[CProjectConfig]:
    """Configurações (Debug, Release...) de um .cproject do STM32CubeIDE."""
    path = Path(path)
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError) as exc:
        raise ValueError(f".cproject inválido ({path}): {exc}") from None
    out: list[CProjectConfig] = []
    for conf in root.iter("configuration"):
        if conf.find("folderInfo") is None and conf.find("sourceEntries") is None:
            continue
        cfg = CProjectConfig(conf.get("name", ""))
        # Opções da pasta raiz (resourcePath vazio); folderInfo de subpastas é ignorado.
        for fi in conf.iter("folderInfo"):
            if fi.get("resourcePath", ""):
                continue
            for opt in fi.iter("option"):
                _apply_option(cfg, opt)
        for entry in conf.iter("entry"):
            if entry.get("kind") == "sourcePath":
                excl = tuple(e for e in (entry.get("excluding") or "").split("|") if e)
                cfg.source_entries.append((entry.get("name", ""), excl))
        out.append(cfg)
    if not out:
        raise ValueError(f"{path}: nenhuma configuração de build encontrada")
    return out


def _apply_option(cfg: CProjectConfig, opt: ET.Element) -> None:
    sc = (opt.get("superClass") or opt.get("id") or "").lower()
    value = opt.get("value") or ""
    values = [v.get("value", "") for v in opt.findall("listOptionValue")
              if v.get("builtIn", "false") != "true"]
    in_c = ".c.compiler." in sc or ".tool.c." in sc
    if ".cpp." in sc or "assembler" in sc or "linker" in sc:
        return
    if sc.endswith(("includepaths", "include.paths")) and in_c:
        cfg.includes += [v for v in values if v not in cfg.includes]
    elif sc.endswith(("definedsymbols", "defs")) and in_c:
        cfg.defines += [v for v in values if v not in cfg.defines]
    elif sc.endswith("target_mcu"):
        cfg.mcu = value
    elif sc.endswith("target_coreid"):
        cfg.core_id = value
    elif sc.endswith("mcpu") or sc.endswith("target_cpu"):
        cfg.mcpu = _enum_suffix(value)
    elif sc.endswith(".fpu"):
        v = _enum_suffix(value)
        cfg.fpu = "" if v in ("", "none", "no", "default") else v
    elif sc.endswith("floatabi"):
        v = _enum_suffix(value)
        cfg.float_abi = v if v in ("soft", "softfp", "hard") else ""
    elif sc.endswith("languagestandard") and in_c:
        v = _enum_suffix(value)
        cfg.std = "" if v in ("", "default") else v
    elif sc.endswith("optimization.level") and in_c:
        v = _enum_suffix(value)
        cfg.optimization = "-" + v[0].upper() + v[1:] if v else ""
    elif sc.endswith("otherflags") and in_c:
        for v in values or [value]:
            cfg.other_flags += split_command(v)


_BUILD_DIRS = {"debug", "release", "build", ".settings", ".git", "cmake-build-debug",
               "cmake-build-release"}


def is_vendor(path: Path, root: Path) -> bool:
    try:
        parts = path.resolve().relative_to(root.resolve()).parts
    except ValueError:
        parts = path.parts
    return any(p.lower() in VENDOR_DIRS for p in parts[:-1])


def _sources(root: Path, entries: list[tuple[str, tuple[str, ...]]],
             skip_dirs: set[str]) -> list[Path]:
    found: list[Path] = []
    for name, excluding in entries or [("", ())]:
        base = (root / name).resolve()
        if not base.is_dir():
            continue
        excl = [(base / e).resolve() for e in excluding]
        for src in sorted(base.rglob("*.c")):
            if any(p.lower() in skip_dirs for p in src.relative_to(base).parts[:-1]):
                continue
            if any(src == e or src.is_relative_to(e) for e in excl):
                continue
            if src not in found:
                found.append(src)
    return found


def setup_from_cproject(project_dir: str | Path, configuration: str = "") -> ProjectSetup:
    """ProjectSetup a partir do .cproject (configuração pedida, Debug ou a primeira)."""
    project_dir = Path(project_dir).resolve()
    configs = parse_cproject(project_dir / ".cproject")
    names = [c.name for c in configs]
    want = configuration.strip()
    if want:
        cfg = next((c for c in configs if c.name.lower() == want.lower()), None)
        if cfg is None:
            raise ValueError(f"configuração '{want}' não existe no .cproject "
                             f"(há: {', '.join(names)})")
    else:
        cfg = next((c for c in configs if c.name.lower() == "debug"), configs[0])
    notes: list[str] = []
    if not cfg.mcpu:
        cfg.mcpu = core_for_mcu(cfg.mcu, cfg.core_id)
        if cfg.mcpu:
            notes.append(f"-mcpu={cfg.mcpu} deduzido do MCU {cfg.mcu}")
        else:
            notes.append(f"MCU '{cfg.mcu}' sem núcleo conhecido: -mcpu não definido "
                         "(informe em flags extras)")
    missing = [str(p) for p in cfg.include_dirs(project_dir) if not p.is_dir()]
    if missing:
        notes.append("pastas de include inexistentes: " + "; ".join(missing[:5]))
    if cfg.optimization:
        notes.append(f"otimização do projeto ({cfg.optimization}) substituída pela da análise")
    flags = tuple(cfg.flags(project_dir))
    skip = _BUILD_DIRS | {n.lower() for n in names}
    build_dir = project_dir / cfg.name
    units = [CompileUnit(s, build_dir if build_dir.is_dir() else project_dir, flags)
             for s in _sources(project_dir, cfg.source_entries, skip)]
    if not units:
        raise ValueError(f"nenhum arquivo .c nas pastas de fonte do .cproject ({project_dir})")
    return ProjectSetup("cproject", project_dir, units, origin=project_dir / ".cproject",
                        configuration=cfg.name, notes=notes)


# ── Manual ───────────────────────────────────────────────────────────────────

def manual_setup(root: str | Path, include_dirs: Sequence[str | Path] = (),
                 defines: Sequence[str] = (), mcpu: str = "", fpu: str = "",
                 float_abi: str = "", extra: Sequence[str] = ()) -> ProjectSetup:
    """Pasta com .c sem metadados de build. Sem ``include_dirs``: toda pasta com .h."""
    root = Path(root).resolve()
    if not root.is_dir():
        raise ValueError(f"pasta não encontrada: {root}")
    notes = []
    incs = [Path(p) if Path(p).is_absolute() else root / p for p in include_dirs]
    if not incs:
        incs = sorted({h.parent for h in root.rglob("*.h")
                       if not any(p.lower() in _BUILD_DIRS for p in h.relative_to(root).parts)})
        notes.append(f"includes deduzidos: {len(incs)} pasta(s) com .h")
    if not mcpu and not any(a.startswith("-mcpu=") for a in extra):
        mcpu = "cortex-m4"
        notes.append("-mcpu não informado: usando cortex-m4 (informe em flags extras)")
    flags: list[str] = [f"-mcpu={mcpu}", "-mthumb"] if mcpu else []
    if fpu:
        flags.append(f"-mfpu={fpu}")
    if float_abi:
        flags.append(f"-mfloat-abi={float_abi}")
    flags += [f"-D{d}" for d in defines] + [f"-I{p.resolve()}" for p in incs]
    units = [CompileUnit(s, root, tuple(flags)) for s in _sources(root, [], _BUILD_DIRS)]
    if not units:
        raise ValueError(f"nenhum arquivo .c em {root}")
    return ProjectSetup("manual", root, units, notes=notes)


_CC_PLACES = ("compile_commands.json", "build/compile_commands.json",
              "Debug/compile_commands.json", "Release/compile_commands.json")


def discover(project: str | Path, configuration: str = "") -> ProjectSetup:
    """compile_commands.json (arquivo dado ou na pasta) > .cproject > pasta manual."""
    p = Path(project)
    if p.is_file():
        if p.suffix.lower() == ".json":
            return load_compile_commands(p)
        if p.name == ".cproject":
            return setup_from_cproject(p.parent, configuration)
        raise ValueError(f"esperado uma pasta, um .cproject ou um compile_commands.json: {p}")
    if not p.is_dir():
        raise ValueError(f"projeto não encontrado: {p}")
    for rel in _CC_PLACES:
        if (p / rel).is_file():
            return load_compile_commands(p / rel, root=p)
    if (p / ".cproject").is_file():
        return setup_from_cproject(p, configuration)
    return manual_setup(p)


def find_project_dir(start: str | Path, levels: int = 4) -> Path | None:
    """Sobe a partir de ``start`` (ex.: pasta do .elf) até achar .cproject/compile_commands."""
    cur = Path(start).resolve()
    if cur.is_file():
        cur = cur.parent
    for cand in [cur, *cur.parents][: levels + 1]:
        if (cand / ".cproject").is_file() or (cand / "compile_commands.json").is_file():
            return cand
    return None


# ── Leitura dos diagnósticos ─────────────────────────────────────────────────

@dataclass(frozen=True)
class RawDiag:
    file:     Path
    line:     int
    column:   int
    kind:     str
    message:  str
    flag:     str
    function: str = ""
    events:   tuple[tuple[Path, int, str], ...] = ()
    cwe:      int | None = None


_ERROR_KINDS = ("error", "fatal error", "sorry", "ice")


def json_documents(text: str) -> list[dict[str, Any]]:
    """Diagnósticos de nível 1 da saída JSON (uma lista por compilação; linhas não-JSON
    no meio, como mensagens do driver, são ignoradas)."""
    try:
        parsed = json.loads(text)
        chunks = [parsed]
    except ValueError:
        chunks = []
        for line in text.splitlines():
            if line.lstrip().startswith("["):
                try:
                    chunks.append(json.loads(line))
                except ValueError:
                    continue
    return [d for c in chunks if isinstance(c, list) for d in c if isinstance(d, dict)]


def parse_json_diagnostics(text: str, cwd: Path) -> list[RawDiag]:
    """Saída de ``-fdiagnostics-format=json-stderr`` → RawDiag (caminhos absolutos)."""
    out: list[RawDiag] = []
    for d in json_documents(text):
        locs = d.get("locations") or [{}]
        caret = locs[0].get("caret") or {}
        events = []
        func = ""
        for ev in d.get("path") or []:
            loc = ev.get("location") or {}
            if loc.get("file"):
                events.append((_abs(loc["file"], cwd), int(loc.get("line", 0)),
                               str(ev.get("description", ""))))
            func = ev.get("function") or func
        out.append(RawDiag(
            _abs(caret.get("file", ""), cwd), int(caret.get("line", 0)),
            int(caret.get("column", 0)), str(d.get("kind", "")), str(d.get("message", "")),
            str(d.get("option") or ""), func, tuple(events),
            (d.get("metadata") or {}).get("cwe")))
    return out


_TEXT_DIAG = re.compile(
    r"^(?P<file>.+?):(?P<line>\d+):(?P<col>\d+): (?P<kind>warning|error|fatal error|note"
    r"|sorry, unimplemented): (?P<msg>.*)$")
_IN_FUNC = re.compile(r"^(?P<file>.+?): In function '(?P<func>[^']+)':")
_TRAILING = re.compile(r"\s*\[([^\]\s]+)\]\s*$")


def parse_text_diagnostics(text: str, cwd: Path) -> list[RawDiag]:
    """Formato texto ``arquivo:linha:coluna: warning: mensagem [-Wflag]`` (GCC/clang-tidy)."""
    out: list[RawDiag] = []
    func = ""
    for line in text.splitlines():
        if m := _IN_FUNC.match(line):
            func = m.group("func")
            continue
        m = _TEXT_DIAG.match(line)
        if not m or m.group("kind") == "note":
            continue
        msg = m.group("msg")
        tags: list[str] = []
        while t := _TRAILING.search(msg):
            tags.insert(0, t.group(1))
            msg = msg[: t.start()]
        flag = next((t for t in reversed(tags) if not t.startswith("CWE-")), "")
        cwe = next((int(t[4:]) for t in tags if re.fullmatch(r"CWE-\d+", t)), None)
        kind = "sorry" if m.group("kind").startswith("sorry") else m.group("kind")
        out.append(RawDiag(_abs(m.group("file"), cwd), int(m.group("line")),
                           int(m.group("col")), kind, msg.strip(), flag, func, (), cwe))
    return out


def _abs(name: str, cwd: Path) -> Path:
    if not name:
        return Path()
    p = Path(name)
    return (p if p.is_absolute() else cwd / p).resolve()


def _rel(p: Path, root: Path) -> str:
    try:
        return p.relative_to(root).as_posix()
    except ValueError:
        return p.as_posix()


_IDENT = re.compile(r"[A-Za-z_]\w*")


@lru_cache(maxsize=512)
def _source_lines(path: str) -> tuple[str, ...]:
    try:
        return tuple(Path(path).read_text(encoding="utf-8", errors="replace").splitlines())
    except OSError:
        return ()


def _ident_at(path: Path, line: int, col: int) -> str:
    lines = _source_lines(str(path))
    if not 0 < line <= len(lines):
        return ""
    m = _IDENT.match(lines[line - 1], max(col - 1, 0))
    return m.group(0) if m else ""


_FUNC_HEAD = re.compile(
    r"^(?:[A-Za-z_][\w\s\*]*?[\s\*])?([A-Za-z_]\w*)\s*\((?:[^;{]*\{.*|[^;]*)$")
_NOT_FUNC = {"if", "for", "while", "switch", "return", "sizeof", "typedef", "struct", "enum",
             "union"}


def _enclosing_function(path: Path, line: int) -> str:
    """Função que contém a linha — heurística do estilo C usual (cabeçalho na coluna 0,
    ``}`` de fechamento na coluna 0). Vazio se a linha está fora de função."""
    lines = _source_lines(str(path))
    for i in range(min(line, len(lines)) - 1, -1, -1):
        text = lines[i]
        if text.startswith("}") and i < line - 1:
            return ""
        if m := _FUNC_HEAD.match(text):
            name = m.group(1)
            return "" if name in _NOT_FUNC or text.startswith("#") else name
    return ""


_STACK = re.compile(r"stack usage (?:is|might be) (\d+) bytes")


def to_diagnostic(raw: RawDiag, root: Path, tool: str = "gcc") -> Diagnostic:
    cat, sev = classify(raw.flag, raw.message)
    func = raw.function
    stack = None
    if raw.flag.startswith("-Wstack-usage") or raw.flag.startswith("-Wframe-larger-than"):
        func = func or _ident_at(raw.file, raw.line, raw.column)
        if m := _STACK.search(raw.message):
            stack = int(m.group(1))
    if not func and raw.file.suffix.lower() == ".c":
        func = _enclosing_function(raw.file, raw.line)
    events = tuple(f"{_rel(f, root)}:{ln}: {desc}" for f, ln, desc in raw.events)
    return Diagnostic(_rel(raw.file, root), raw.line, raw.column, raw.message, raw.flag, cat,
                      sev, func, events, raw.cwe, tool, stack)


# ── Execução ─────────────────────────────────────────────────────────────────

def _jobs(opt: CheckOptions) -> int:
    return opt.jobs if opt.jobs > 0 else max(1, min(8, (os.cpu_count() or 2) - 1))


def _run_gcc(gcc: str, unit: CompileUnit, flags: list[str], opt: CheckOptions,
             use_json: bool, outdir: Path, idx: int, root: Path,
             ) -> tuple[FileRun, list[RawDiag]]:
    obj = outdir / f"u{idx}.o"
    cmd = [gcc, *unit.args, *flags, opt.optimization, *opt.extra, "-c", str(unit.source),
           "-o", str(obj)]
    cmd = [c for c in cmd if c]
    t0 = time.perf_counter()
    try:
        r = _run(cmd, cwd=unit.directory, timeout=opt.timeout_s, stdin=None)
        rc, err = r.returncode, r.stderr
    except subprocess.TimeoutExpired:
        rc, err = -1, ""
        run = FileRun(_rel(unit.source, root), cmd, str(unit.directory), rc,
                      time.perf_counter() - t0,
                      errors=[f"{_rel(unit.source, root)}: tempo esgotado "
                              f"({opt.timeout_s:g} s)"])
        return run, []
    except OSError as exc:
        run = FileRun(_rel(unit.source, root), cmd, str(unit.directory), -1,
                      time.perf_counter() - t0, errors=[f"falha ao executar o GCC: {exc}"])
        return run, []
    dur = time.perf_counter() - t0
    raw_out: Any = err
    docs = json_documents(err) if use_json else []
    if docs or (use_json and not err.strip()):
        raws = parse_json_diagnostics(err, unit.directory)
        raw_out = docs
    else:
        raws = parse_text_diagnostics(err, unit.directory)
    errors = [f"{_rel(d.file, root)}:{d.line}: {d.message}" for d in raws
              if d.kind in _ERROR_KINDS]
    if rc != 0 and not errors:
        tail = err.strip().splitlines()[-1:] or [f"código {rc}"]
        errors = [f"{_rel(unit.source, root)}: GCC terminou com erro ({tail[0][:200]})"]
    run = FileRun(_rel(unit.source, root), cmd, str(unit.directory), rc, dur, "gcc", errors,
                  raw_out, len(raws))
    return run, raws


_CLANG_KEEP = ("-I", "-D", "-U", "-std=", "-mcpu=", "-mfpu=", "-mfloat-abi=", "-mthumb",
               "-isystem", "-include")
CLANG_TIDY_CHECKS = "-*,clang-analyzer-*,bugprone-*,-bugprone-easily-swappable-parameters"


def _run_clang_tidy(tidy: str, gcc: str, unit: CompileUnit, opt: CheckOptions, root: Path,
                    ) -> tuple[FileRun, list[RawDiag]]:
    args = [a for a in unit.args if a.startswith(_CLANG_KEEP)]
    sys_inc = [x for d in gcc_system_includes(gcc) for x in ("-isystem", d)]
    cmd = [tidy, "--quiet", f"--checks={CLANG_TIDY_CHECKS}", str(unit.source), "--",
           "--target=arm-none-eabi", *args, *sys_inc, "-Wno-unknown-warning-option"]
    t0 = time.perf_counter()
    try:
        r = _run(cmd, cwd=unit.directory, timeout=opt.timeout_s, stdin=None)
    except (OSError, subprocess.SubprocessError) as exc:
        return FileRun(_rel(unit.source, root), cmd, str(unit.directory), -1,
                       time.perf_counter() - t0, "clang-tidy", [f"clang-tidy: {exc}"]), []
    raws = parse_text_diagnostics(r.stdout + "\n" + r.stderr, unit.directory)
    errors = [f"{_rel(d.file, root)}:{d.line}: {d.message}" for d in raws
              if d.kind in _ERROR_KINDS]
    raws = [d for d in raws if d.kind == "warning"]
    return FileRun(_rel(unit.source, root), cmd, str(unit.directory), r.returncode,
                   time.perf_counter() - t0, "clang-tidy", errors, r.stdout, len(raws)), raws


def run_check(setup: ProjectSetup, opt: CheckOptions | None = None,
              gcc: str | Path | None = None, clang_tidy: str | Path | None = None,
              ) -> CheckReport:
    """Compila cada .c só para diagnóstico e devolve os achados classificados."""
    opt = opt or CheckOptions()
    gcc_path = Path(gcc) if gcc else find_gcc()
    if gcc_path is None:
        raise ValueError("arm-none-eabi-gcc não encontrado: instale o STM32CubeIDE "
                         "(já homologado) ou defina ARM_GCC_DIR")
    gcc_s = str(gcc_path)
    version = gcc_version(gcc_s)
    flags, unsupported = supported_flags(gcc_s, analysis_flags(opt))
    use_json = _flag_ok(gcc_s, JSON_FLAG)
    if use_json:
        flags.append(JSON_FLAG)
    else:
        flags.append("-fdiagnostics-color=never")
    root = setup.root.resolve()
    notes = list(setup.notes)
    if unsupported:
        notes.append("flags não aceitas por este GCC (ignoradas): " + " ".join(unsupported))
    if not use_json:
        notes.append("GCC sem saída JSON: diagnósticos lidos do texto (sem o caminho do "
                     "analisador)")
    units = setup.units
    skipped = 0
    if not opt.include_vendor:
        kept = [u for u in units if not is_vendor(u.source, root)]
        skipped = len(units) - len(kept)
        units = kept
        if skipped:
            notes.append(f"{skipped} arquivo(s) do fabricante (Drivers/, Middlewares/) "
                         "fora da análise")
    setup.vendor_skipped = skipped

    tidy = ""
    if opt.use_clang_tidy:
        tidy_path = Path(clang_tidy) if clang_tidy else find_clang_tidy()
        if tidy_path is None:
            notes.append(CLANG_TIDY_NOTE)
        else:
            tidy = str(tidy_path)

    runs: list[FileRun] = []
    raws: list[tuple[RawDiag, str]] = []
    with tempfile.TemporaryDirectory(prefix="fonte_c_") as tmp, \
            ThreadPoolExecutor(max_workers=_jobs(opt)) as pool:
        futs = [pool.submit(_run_gcc, gcc_s, u, flags, opt, use_json, Path(tmp), i, root)
                for i, u in enumerate(units)]
        if tidy:
            futs += [pool.submit(_run_clang_tidy, tidy, gcc_s, u, opt, root) for u in units]
        for fut in futs:
            run, diags = fut.result()
            runs.append(run)
            raws += [(d, run.tool) for d in diags]

    findings: list[Diagnostic] = []
    seen: set[tuple[str, int, str, str]] = set()
    vendor = dup = 0
    for raw, tool in raws:
        if raw.kind != "warning":
            continue
        if not opt.include_vendor and is_vendor(raw.file, root):
            vendor += 1
            continue
        d = to_diagnostic(raw, root, tool)
        key = (d.file, d.line, d.flag, d.message)
        if key in seen:
            dup += 1
            continue
        seen.add(key)
        findings.append(d)
    findings.sort(key=lambda f: (SEV_RANK[f.severity], CATEGORIES.index(f.category), f.file,
                                 f.line, f.column))
    return CheckReport(gcc_s, version, setup, findings, runs, flags, unsupported, use_json,
                       notes, tidy, vendor, dup)


def raw_evidence(report: CheckReport) -> dict[str, Any]:
    """Tudo o que saiu das ferramentas, para a evidência JSON do bloco."""
    return {
        "gcc": report.gcc, "gcc_versao": report.gcc_version, "clang_tidy": report.clang_tidy,
        "origem": report.setup.kind, "raiz": str(report.setup.root),
        "configuracao": report.setup.configuration,
        "flags_analise": report.flags, "flags_recusadas": report.unsupported,
        "observacoes": report.notes,
        "execucoes": [{"arquivo": r.source, "ferramenta": r.tool, "comando": r.command,
                       "pasta": r.cwd, "codigo_saida": r.returncode,
                       "duracao_s": round(r.duration_s, 3), "erros": r.errors,
                       "diagnosticos": r.raw} for r in report.runs],
    }
