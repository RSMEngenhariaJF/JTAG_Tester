"""Compila o firmware de demonstração da análise de firmware.

Uso (a partir da raiz do repositório):
    python firmware_demo/build.py

Gera firmware_demo/demo.elf (com informação de debug, para os blocos de
TESTES_PLATAFORMA/FIRMWARE) e demo.hex (para gravar). Os dois são versionados:
os testes automáticos usam o .elf sem precisar do compilador.

Compilado para Cortex-M4 sem FPU: o mesmo binário roda no F446 (M4) e no
H753 (M7). -O1 com funções noinline mantém o perfil legível.
"""

from __future__ import annotations

import hashlib
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "stubs"))
from build_stubs import find_gcc  # noqa: E402

CFLAGS = [
    "-mcpu=cortex-m4", "-mthumb", "-mfloat-abi=soft", "-O1", "-g",
    "-ffreestanding", "-nostdlib", "-fno-builtin", "-fno-common",
    "-Wall", "-Wextra", "-Werror",
]
# Caminhos relativos no DWARF: o .elf versionado não leva o caminho da máquina
_ROOT = HERE.parent
CFLAGS += [f"-ffile-prefix-map={_ROOT}=.", f"-ffile-prefix-map={_ROOT.as_posix()}=."]


def main() -> None:
    gcc = find_gcc()
    objcopy = gcc.with_name(gcc.name.replace("gcc", "objcopy"))
    elf, hexf = HERE / "demo.elf", HERE / "demo.hex"
    subprocess.run([str(gcc), *CFLAGS, "-T", str(HERE / "demo.ld"), "-o", str(elf),
                    str(HERE / "demo.c"), "-lgcc"], check=True)
    subprocess.run([str(objcopy), "-O", "ihex", str(elf), str(hexf)], check=True)
    digest = hashlib.sha256(elf.read_bytes()).hexdigest()[:16]
    print(f"demo.elf: {elf.stat().st_size} bytes  sha256={digest}")


if __name__ == "__main__":
    main()
