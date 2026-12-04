"""Gera o ícone da aplicação (chip com pinos + "JTAG" + selo de teste aprovado).

Desenha com o PySide6 (sem dependências extras) em 16-256 px e monta o .ico
à mão (entradas PNG, aceitas pelo Windows Vista em diante).

Uso (da raiz do repositório):
    python tools/gerar_icone.py
Saída:
    src/app/gui/assets/jtag_tester.ico   (16, 24, 32, 48, 64, 128, 256 px)
    src/app/gui/assets/jtag_tester.png   (256 px, ícone da janela no Qt)
"""

from __future__ import annotations

import os
import struct
import sys
from pathlib import Path

# No Windows a plataforma nativa (sem abrir janela) tem as fontes do sistema; "offscreen" não.
if sys.platform != "win32":
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QPointF, QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QGuiApplication,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
)

OUT = Path(__file__).resolve().parents[1] / "src" / "app" / "gui" / "assets"
SIZES = (16, 24, 32, 48, 64, 128, 256)

FUNDO_1, FUNDO_2 = QColor("#0E2A47"), QColor("#1F6FB2")
CHIP, BORDA, PINO = QColor("#1B2128"), QColor("#8FA3B8"), QColor("#D5DEE7")
VERDE, BRANCO = QColor("#2EA043"), QColor("#FFFFFF")


def desenhar(px: int) -> QImage:
    img = QImage(px, px, QImage.Format.Format_ARGB32)
    img.fill(Qt.GlobalColor.transparent)
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setRenderHint(QPainter.RenderHint.TextAntialiasing)
    p.scale(px / 256, px / 256)                     # desenho em coordenadas 256 x 256
    pequeno = px < 48

    # fundo arredondado com degradê
    g = QLinearGradient(0, 0, 256, 256)
    g.setColorAt(0, FUNDO_1)
    g.setColorAt(1, FUNDO_2)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(g)
    p.drawRoundedRect(QRectF(4, 4, 248, 248), 44, 44)

    # pinos (4 por lado; 3 nos tamanhos pequenos para não virar borrão)
    n = 3 if pequeno else 4
    chip = QRectF(62, 62, 132, 132)
    passo = chip.width() / n
    larg, comp = (22 if pequeno else 14), 30
    p.setBrush(PINO)
    for k in range(n):
        c = chip.left() + passo * (k + 0.5)
        p.drawRect(QRectF(c - larg / 2, chip.top() - comp, larg, comp))      # cima
        p.drawRect(QRectF(c - larg / 2, chip.bottom(), larg, comp))          # baixo
        p.drawRect(QRectF(chip.left() - comp, c - larg / 2, comp, larg))     # esquerda
        p.drawRect(QRectF(chip.right(), c - larg / 2, comp, larg))           # direita

    # corpo do chip + marca do pino 1
    p.setPen(QPen(BORDA, 6 if pequeno else 4))
    p.setBrush(CHIP)
    p.drawRoundedRect(chip, 12, 12)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(BORDA)
    p.drawEllipse(QPointF(chip.left() + 22, chip.top() + 22), 8, 8)

    # texto "JTAG" (só onde é legível)
    if not pequeno:
        f = QFont("Segoe UI", 1, QFont.Weight.Black)
        f.setPixelSize(44)
        f.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 1)
        p.setFont(f)
        p.setPen(BRANCO)
        p.drawText(chip.adjusted(0, 0, 0, -10), Qt.AlignmentFlag.AlignCenter, "JTAG")

    # selo verde com ✓ (testador)
    r = 50 if pequeno else 44
    centro = QPointF(256 - r - 10, 256 - r - 10)
    p.setPen(QPen(FUNDO_1, 8))
    p.setBrush(VERDE)
    p.drawEllipse(centro, r, r)
    check = QPainterPath(QPointF(centro.x() - r * 0.45, centro.y() + r * 0.02))
    check.lineTo(centro.x() - r * 0.1, centro.y() + r * 0.38)
    check.lineTo(centro.x() + r * 0.48, centro.y() - r * 0.36)
    pen = QPen(BRANCO, r * (0.30 if pequeno else 0.24))
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawPath(check)
    p.end()
    return img


def png_bytes(img: QImage) -> bytes:
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.save(buf, "PNG")
    return bytes(ba.data())


def montar_ico(imagens: list[tuple[int, bytes]]) -> bytes:
    """ICONDIR + ICONDIRENTRY por tamanho + dados PNG."""
    cab = struct.pack("<HHH", 0, 1, len(imagens))
    deslocamento = 6 + 16 * len(imagens)
    entradas, dados = b"", b""
    for px, png in imagens:
        lado = 0 if px >= 256 else px                   # 0 = 256 no formato ICO
        entradas += struct.pack("<BBBBHHII", lado, lado, 0, 0, 1, 32, len(png), deslocamento)
        dados += png
        deslocamento += len(png)
    return cab + entradas + dados


def main() -> int:
    _app = QGuiApplication(sys.argv)
    OUT.mkdir(parents=True, exist_ok=True)
    imagens = [(px, png_bytes(desenhar(px))) for px in SIZES]
    (OUT / "jtag_tester.ico").write_bytes(montar_ico(imagens))
    (OUT / "jtag_tester.png").write_bytes(imagens[-1][1])
    print(f"ícone gerado em {OUT} ({', '.join(str(s) for s, _ in imagens)} px)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
