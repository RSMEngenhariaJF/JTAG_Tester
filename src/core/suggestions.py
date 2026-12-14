"""Sugestões de alteração anotadas pelo usuário no próprio programa.

Ficam em ``sugestoes/sugestoes.md`` (fora do git: podem citar projeto e placa),
uma por seção, para serem lidas e tratadas na próxima rodada de desenvolvimento.
O estado de cada uma ("aberta" / "feita" / "descartada") fica no título e pode
ser trocado editando o arquivo.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from core.paths import ROOT

FILE = ROOT / "sugestoes" / "sugestoes.md"
PRIORITIES = ("normal", "alta", "baixa")
_HEAD = re.compile(r"^## (\d{4}-\d{2}-\d{2} \d{2}:\d{2}) — (.*?) \[(\w+)\]\s*$")

_INTRO = """# Sugestões de alteração

Anotadas pelo botão 💡 do JTAG_Tester. O estado fica entre colchetes no fim do título
de cada uma: aberta, feita ou descartada. Arquivo local, fora do git.
"""


@dataclass
class Suggestion:
    when:     str
    where:    str
    text:     str
    priority: str = "normal"
    state:    str = "aberta"


def add(where: str, text: str, priority: str = "normal", path: Path | None = None,
        now: datetime | None = None) -> Suggestion:
    text = text.strip()
    if not text:
        raise ValueError("escreva a sugestão")
    path = path or FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    s = Suggestion((now or datetime.now()).strftime("%Y-%m-%d %H:%M"),
                   where.strip() or "geral", text, priority if priority in PRIORITIES else "normal")
    new = not path.exists()
    with path.open("a", encoding="utf-8") as f:
        if new:
            f.write(_INTRO)
        f.write(f"\n## {s.when} — {s.where} [{s.state}]\n")
        f.write(f"Prioridade: {s.priority}\n\n{s.text}\n")
    return s


def load(path: Path | None = None) -> list[Suggestion]:
    path = path or FILE
    if not path.exists():
        return []
    out: list[Suggestion] = []
    cur: Suggestion | None = None
    body: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        m = _HEAD.match(line)
        if m:
            if cur is not None:
                cur.text = "\n".join(body).strip()
                out.append(cur)
            cur, body = Suggestion(m.group(1), m.group(2), "", state=m.group(3)), []
        elif cur is not None:
            if line.startswith("Prioridade: ") and not body:
                cur.priority = line.removeprefix("Prioridade: ").strip()
            else:
                body.append(line)
    if cur is not None:
        cur.text = "\n".join(body).strip()
        out.append(cur)
    return out


def open_count(path: Path | None = None) -> int:
    return sum(1 for s in load(path) if s.state == "aberta")
