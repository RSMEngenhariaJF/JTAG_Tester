"""Acesso dos blocos de FIRMWARE ao .elf do projeto ativo e à sonda.

O .elf é lido uma vez e guardado enquanto o arquivo não mudar (data e tamanho),
porque vários blocos do mesmo plano usam o mesmo firmware.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from core import paths
from core.firmware.elf import ElfError, FirmwareImage

_cache: dict[Path, tuple[tuple[float, int], FirmwareImage]] = {}


def elf_path(project: Any = None, override: str = "") -> Path | None:
    """Caminho do .elf: parâmetro do bloco (se dado) ou campo do projeto."""
    text = (override or "").strip()
    if not text:
        if project is None:
            from core.project.config import get_active_project
            project = get_active_project()
        text = (getattr(project, "firmware_elf", "") or "").strip()
    if not text:
        return None
    p = Path(text)
    return p if p.is_absolute() else paths.ROOT / p


def load_image(path: Path) -> FirmwareImage:
    path = path.resolve()
    if not path.is_file():
        raise ElfError(f"Arquivo .elf não encontrado: {path}")
    st = path.stat()
    key = (st.st_mtime, st.st_size)
    hit = _cache.get(path)
    if hit and hit[0] == key:
        return hit[1]
    img = FirmwareImage(path)
    _cache[path] = (key, img)
    return img


def firmware_image(project: Any = None, override: str = "") -> FirmwareImage | None:
    """FirmwareImage do projeto ativo, ou None se nenhum .elf foi informado."""
    p = elf_path(project, override)
    return load_image(p) if p else None


def probe_name(mem: Any) -> str:
    """Descrição curta do adaptador de debug em uso (para o relatório)."""
    name = type(mem).__name__
    return {"StLinkADIv5": "ST-Link (pyOCD)", "PyocdADIv5": "pyOCD", "ADIv5": "FT2232H (SWD)",
            "OpenOcdMemory": "OpenOCD (JTAG)"}.get(name, name)


def can_halt(mem: Any) -> bool:
    return all(hasattr(mem, a) for a in ("halt", "resume", "is_halted", "read_core_register"))
