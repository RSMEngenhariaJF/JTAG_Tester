"""Gera o JTAG_Tester.exe (PyInstaller) e monta a pasta de distribuição.

Uso (da raiz do repositório):
    python installers/build_exe.py                  # só arquivos versionados no Git
    python installers/build_exe.py --incluir-locais # também os arquivos locais

Saída: ~/JTAG_Tester_dist/JTAG_Tester/ (fora do OneDrive; outra pasta com --saida)
    JTAG_Tester.exe, _internal/          programa (gerado pelo PyInstaller)
    projects/, TESTES_PLATAFORMA/,       pastas editáveis, lidas ao lado do .exe
    macros/, analysis_configs/,          (src/core/paths.py)
    devices/, boards/

Por padrão só entram os arquivos versionados no Git. Ficam de fora os locais:
placas e projetos não versionados (ex.: os de P&D) e os mapas gerados do banco
da ST (devices/*/af.json e package.json). Sem esses mapas, os testes que
dependem de função alternativa dos pinos não rodam. Use --incluir-locais para
um .exe de uso interno, e não distribua essa pasta fora do Instituto.

Requer o PyInstaller no ambiente (pip install pyinstaller), com instalação
aprovada pela TI.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = ROOT / "installers" / "jtag_tester.spec"
# Fora do repositório: dentro do OneDrive a sincronização trava a pasta durante o
# build (Acesso negado) e subiria ~170 MB a cada geração.
SAIDA_PADRAO = Path.home() / "JTAG_Tester_dist"
APP = SAIDA_PADRAO / "dist" / "JTAG_Tester"

# pasta no repositório → pasta ao lado do .exe
PASTAS = {
    "projects": "projects",
    "TESTES_PLATAFORMA": "TESTES_PLATAFORMA",
    "macros": "macros",
    "analysis_configs": "analysis_configs",
    "devices": "devices",
    "src/boards": "boards",
}
IGNORAR = shutil.ignore_patterns("__pycache__", "*.pyc", ".gitkeep")


def _versionados(pasta: str) -> list[Path]:
    out = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z", "--", pasta],
                         capture_output=True, check=True)
    return [ROOT / p for p in out.stdout.decode("utf-8").split("\0") if p]


def copiar_pastas(incluir_locais: bool) -> None:
    for origem, destino in PASTAS.items():
        dst = APP / destino
        if dst.exists():
            shutil.rmtree(dst)
        src = ROOT / origem
        if not src.is_dir():
            continue
        if incluir_locais:
            shutil.copytree(src, dst, ignore=IGNORAR)
            n = sum(1 for p in dst.rglob("*") if p.is_file())
        else:
            arquivos = [p for p in _versionados(origem) if p.name != ".gitkeep"]
            for p in arquivos:
                alvo = dst / p.relative_to(src)
                alvo.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(p, alvo)
            dst.mkdir(parents=True, exist_ok=True)
            n = len(arquivos)
        print(f"  {origem:<20} -> {destino:<20} {n} arquivo(s)")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--incluir-locais", action="store_true",
                    help="copia também arquivos não versionados (uso interno)")
    ap.add_argument("--saida", type=Path, default=SAIDA_PADRAO,
                    help=f"pasta de saída (padrão: {SAIDA_PADRAO})")
    args = ap.parse_args()
    global APP
    dist, work = args.saida / "dist", args.saida / "build"
    APP = dist / "JTAG_Tester"
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")    # console cp1252 do Windows

    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        print("PyInstaller não está instalado neste Python. Com a instalação aprovada pela "
              "TI: pip install pyinstaller")
        return 1

    print("Gerando o executável (PyInstaller)…")
    subprocess.run([sys.executable, "-m", "PyInstaller", str(SPEC), "--noconfirm",
                    "--distpath", str(dist), "--workpath", str(work)], check=True, cwd=ROOT)
    print("Copiando pastas editáveis" + (" (inclusive locais)" if args.incluir_locais
                                         else " (só versionadas no Git)") + ":")
    copiar_pastas(args.incluir_locais)
    print(f"Pronto: {APP / 'JTAG_Tester.exe'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
