# PyInstaller — JTAG Tester (Windows, pasta única com o .exe).
#
# Não rode direto: use  python installers/build_exe.py  (gera o .exe e copia ao
# lado dele as pastas editáveis: projects, TESTES_PLATAFORMA, macros, ...).
#
# Modo "pasta" (onedir) em vez de arquivo único: abre mais rápido e o programa
# acha as pastas editáveis ao lado do .exe (src/core/paths.py).
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_submodules

ROOT = Path(SPECPATH).resolve().parent          # noqa: F821  (SPECPATH vem do PyInstaller)
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))

# Pacotes do projeto: os blocos de TESTES_PLATAFORMA e as placas são carregados
# do disco em tempo de execução e importam qualquer módulo daqui.
PACOTES = ["app", "core", "hal", "tests_builtin", "testbench", "instruments",
           "adapters", "sim", "plugin_api"]
hidden = [m for p in PACOTES for m in collect_submodules(p)]

datas = [
    (str(SRC / "app" / "gui" / "assets"), "app/gui/assets"),     # ícone
    (str(SRC / "core" / "agent" / "bin"), "core/agent/bin"),     # stubs de RAM
]
binaries = []

# Dependências de terceiros carregadas sob demanda (hardware, relatórios).
# As ausentes no ambiente de build são ignoradas.
for nome in ("serial", "pyocd", "pyftdi", "pyvisa", "pyvisa_py", "docx", "usb"):
    try:
        d, b, h = collect_all(nome)
    except Exception:
        continue
    datas += d
    binaries += b
    hidden += h

a = Analysis(  # noqa: F821
    [str(ROOT / "run.py")],
    pathex=[str(SRC)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hidden,
    excludes=["pytest", "pytest_qt", "mypy", "ruff", "tkinter"],
    noarchive=False,
)
pyz = PYZ(a.pure)  # noqa: F821
exe = EXE(  # noqa: F821
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="JTAG_Tester",
    icon=str(SRC / "app" / "gui" / "assets" / "jtag_tester.ico"),
    console=False,                 # aplicação gráfica, sem janela de console
    upx=False,
)
coll = COLLECT(  # noqa: F821
    exe,
    a.binaries,
    a.datas,
    name="JTAG_Tester",
    upx=False,
)
