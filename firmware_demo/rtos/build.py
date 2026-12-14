"""Compila o firmware de demonstração com FreeRTOS (firmware_demo/rtos).

Uso (a partir da raiz do repositório):
    python firmware_demo/rtos/build.py

O FreeRTOS-Kernel (licença MIT, Amazon) NÃO é versionado: na primeira vez o
script baixa a versão fixada do GitHub, confere o SHA-256 e extrai só os
arquivos usados para firmware_demo/rtos/freertos_kernel/ (no .gitignore).
Gera rtos_demo.elf e rtos_demo.hex (versionados: os testes usam o .elf).
"""

from __future__ import annotations

import hashlib
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent.parent / "stubs"))
from build_stubs import find_gcc  # noqa: E402

VERSION = "11.1.0"
URL = f"https://github.com/FreeRTOS/FreeRTOS-Kernel/archive/refs/tags/V{VERSION}.zip"
SHA256 = "d5875acad2479817b35b2031dc1c7c22d100f45c7f3c9f6039cb217437a298a2"
KERNEL = HERE / "freertos_kernel"
_KEEP = ("tasks.c", "list.c", "queue.c", "LICENSE.md", "include/",
         "portable/GCC/ARM_CM3/", "portable/MemMang/heap_4.c")

CFLAGS = [
    "-mcpu=cortex-m4", "-mthumb", "-mfloat-abi=soft", "-O1", "-g",
    "-ffreestanding", "-nostdlib", "-fno-builtin", "-fno-common", "-Wall", "-Wextra",
]
# Caminhos relativos no DWARF: o .elf versionado não leva o caminho da máquina
_ROOT = HERE.parent.parent
CFLAGS += [f"-ffile-prefix-map={_ROOT}=.", f"-ffile-prefix-map={_ROOT.as_posix()}=."]


def ensure_kernel() -> None:
    if (KERNEL / "tasks.c").is_file():
        return
    dl = HERE / "_kernel_download"
    dl.mkdir(exist_ok=True)
    z = dl / "kernel.zip"
    if not z.is_file():
        print(f"baixando FreeRTOS-Kernel V{VERSION} (MIT) de {URL}")
        urllib.request.urlretrieve(URL, z)  # noqa: S310 — URL fixa (https)
    digest = hashlib.sha256(z.read_bytes()).hexdigest()
    if digest != SHA256:
        raise SystemExit(f"SHA-256 do kernel não confere ({digest}); apague {z} e tente de novo")
    pre = f"FreeRTOS-Kernel-{VERSION}/"
    with zipfile.ZipFile(z) as zf:
        for name in zf.namelist():
            rel = name[len(pre):]
            if name.endswith("/") or ".." in rel or not rel.startswith(_KEEP):
                continue
            out = KERNEL / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(zf.read(name))


def main() -> None:
    ensure_kernel()
    gcc = find_gcc()
    objcopy = gcc.with_name(gcc.name.replace("gcc", "objcopy"))
    elf, hexf = HERE / "rtos_demo.elf", HERE / "rtos_demo.hex"
    srcs = [HERE / "rtos_demo.c", KERNEL / "tasks.c", KERNEL / "list.c", KERNEL / "queue.c",
            KERNEL / "portable/GCC/ARM_CM3/port.c", KERNEL / "portable/MemMang/heap_4.c"]
    incs = [f"-I{HERE}", f"-I{KERNEL / 'include'}", f"-I{KERNEL / 'portable/GCC/ARM_CM3'}"]
    subprocess.run([str(gcc), *CFLAGS, *incs, "-T", str(HERE.parent / "demo.ld"), "-o", str(elf),
                    *map(str, srcs), "-lgcc"], check=True)
    subprocess.run([str(objcopy), "-O", "ihex", str(elf), str(hexf)], check=True)
    digest = hashlib.sha256(elf.read_bytes()).hexdigest()[:16]
    print(f"rtos_demo.elf: {elf.stat().st_size} bytes  sha256={digest}")


if __name__ == "__main__":
    main()
