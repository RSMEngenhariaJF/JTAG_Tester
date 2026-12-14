"""Arquivos de evidência das execuções (CSV de amostras, logs, capturas).

Cada arquivo fica em resultados/AAAA-MM-DD/HHMMSS_<teste>/ (core.paths.RESULTS_DIR,
fora do Git) e entra no registro do teste com o SHA-256, para que o relatório
aponte para o dado bruto e permita conferir que ele não mudou:

    ev = save_evidence("Variáveis do firmware", "amostras.csv", texto, "amostras")
    self.audit.setdefault("evidencias", []).append(ev.row())
"""

from __future__ import annotations

import csv
import hashlib
import io
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from core import paths


@dataclass(frozen=True)
class Evidence:
    path:        Path
    sha256:      str
    description: str

    def row(self) -> list[str]:
        """[arquivo relativo à raiz, sha256, descrição] para details["evidencias"]."""
        try:
            rel = self.path.relative_to(paths.ROOT).as_posix()
        except ValueError:
            rel = str(self.path)
        return [rel, self.sha256, self.description]


def _slug(text: str) -> str:
    s = re.sub(r"[^0-9A-Za-z]+", "_", text).strip("_")
    return (s or "teste")[:48]


def evidence_dir(test_name: str, when: datetime | None = None,
                 root: Path | None = None) -> Path:
    when = when or datetime.now()
    base = (root or paths.RESULTS_DIR) / when.strftime("%Y-%m-%d")
    d = base / f"{when.strftime('%H%M%S')}_{_slug(test_name)}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def save_evidence(test_name: str, filename: str, data: bytes | str, description: str,
                  folder: Path | None = None) -> Evidence:
    """Grava `data` e devolve caminho + SHA-256. `folder` reaproveita a pasta do teste."""
    raw = data.encode("utf-8") if isinstance(data, str) else data
    d = folder or evidence_dir(test_name)
    path = d / filename
    path.write_bytes(raw)
    return Evidence(path, hashlib.sha256(raw).hexdigest(), description)


def csv_text(header: list[str], rows: list[list[object]]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";", lineterminator="\n")
    w.writerow(header)
    w.writerows(rows)
    return buf.getvalue()
