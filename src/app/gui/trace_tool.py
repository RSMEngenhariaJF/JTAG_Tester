"""Analisador de trace — ferramenta à parte (fora do plano de testes).

Captura o SWO com o firmware rodando e mostra a linha do tempo enquanto grava;
pode disparar no reset do alvo (botão da placa, NRST controlado por outro
equipamento, watchdog) ou aplicar o reset ela mesma. Ao terminar, o gráfico
fica navegável (zoom/arrastar) com o reset e as races marcados, e as tabelas de
interrupções, funções e races. "Salvar evidência" grava CSV, PNG e resumo em
resultados/.

Abre pelo menu Ferramentas da janela principal (usa a conexão dela) ou sozinha:
``python -m app.gui.trace_tool`` (conecta por conta própria).
"""

from __future__ import annotations

import logging
import sys
import traceback
from pathlib import Path
from typing import Any

from PySide6.QtCore import QBuffer, QIODevice, Qt, QThread, QTimer, Signal
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from app.gui.suggestion_dialog import suggestion_button
from app.gui.timeline_view import CRITICAL, RESET_COLOR, TimelineView
from core.firmware.trace_session import (
    INCONCLUSIVE,
    START_MODES,
    SessionConfig,
    SessionResult,
    TraceSession,
    analyze,
)

logger = logging.getLogger(__name__)
LIVE_WINDOW_S = 0.05            # prévia ao vivo: últimos 50 ms do alvo


class _Worker(QThread):
    done = Signal(object)
    failed = Signal(str)

    def __init__(self, session: TraceSession) -> None:
        super().__init__()
        self.session = session

    def run(self) -> None:
        try:
            self.done.emit(self.session.run())
        except Exception as exc:
            logger.exception("captura falhou")
            self.failed.emit(f"{exc}\n\n{traceback.format_exc(limit=3)}")


def _spin(lo: int, hi: int, val: int, suffix: str = "") -> QSpinBox:
    s = QSpinBox()
    s.setRange(lo, hi)
    s.setValue(val)
    s.setSuffix(suffix)
    s.setGroupSeparatorShown(True)
    return s


def _dspin(lo: float, hi: float, val: float, suffix: str, dec: int = 2) -> QDoubleSpinBox:
    s = QDoubleSpinBox()
    s.setRange(lo, hi)
    s.setDecimals(dec)
    s.setValue(val)
    s.setSuffix(suffix)
    return s


class TraceToolWindow(QMainWindow):
    def __init__(self, device: Any = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Analisador de trace — firmware (SWO)")
        self.resize(1280, 800)
        self._device = device
        self._own: Any = None                       # conexão própria (uso sozinho)
        self._session: TraceSession | None = None
        self._worker: _Worker | None = None
        self._result: SessionResult | None = None
        self._image: Any = None
        self._donos: dict[str, str] = {}
        self._timer = QTimer(self)
        self._timer.setInterval(400)
        self._timer.timeout.connect(self._live)
        self._build()
        self._load_defaults()

    # ── Interface ────────────────────────────────────────────────────────

    def _build(self) -> None:
        left = QWidget()
        lv = QVBoxLayout(left)
        g_fw = QGroupBox("Firmware e clocks")
        f = QFormLayout(g_fw)
        self.elf = QLineEdit()
        self.elf.setPlaceholderText("vazio = .elf do projeto")
        b_elf = QPushButton("…")
        b_elf.setFixedWidth(28)
        b_elf.clicked.connect(self._pick_elf)
        row = QHBoxLayout()
        row.addWidget(self.elf)
        row.addWidget(b_elf)
        f.addRow(".elf", row)
        self.cpu = _spin(0, 1_000_000_000, 0, " Hz")
        self.cpu.setToolTip("Clock do núcleo depois do boot (0 = do projeto)")
        self.swo = _spin(1_000, 100_000_000, 8_000_000, " Hz")
        self.ref = _spin(0, 1_000_000_000, 0, " Hz")
        self.ref.setToolTip("Clock que alimenta o SWO (0 = o da CPU). STM32H7 com HSI: 64 MHz")
        f.addRow("Clock da CPU", self.cpu)
        f.addRow("Velocidade SWO", self.swo)
        f.addRow("Referência do SWO", self.ref)
        self.target = QLineEdit()
        self.target.setPlaceholderText("ex.: stm32h743xx (só sem a janela principal)")
        if self._device is None:
            f.addRow("Alvo pyOCD", self.target)
        lv.addWidget(g_fw)

        g_what = QGroupBox("O que capturar")
        w = QFormLayout(g_what)
        self.exc = QCheckBox("Interrupções (trace de exceções)")
        self.exc.setChecked(True)
        self.pc = QCheckBox("Funções (amostras de PC)")
        self.pc.setChecked(True)
        self.share = _spin(5, 90, 35, " % da banda")
        self.marks = QCheckBox("Funções marcadas (hbr_trace.h)")
        self.marks.setChecked(True)
        self.vars = QLineEdit()
        self.vars.setPlaceholderText("ex.: g_corrida; fila.head (até 4)")
        self.vars.setToolTip("Leituras/escritas destas variáveis e detecção de race. "
                             "Com interrupções curtas que acessam a variável, desligue o "
                             "trace de exceções (evita overflow); o contexto vem do PC.")
        w.addRow(self.exc)
        w.addRow(self.pc)
        w.addRow("   amostras", self.share)
        w.addRow(self.marks)
        w.addRow("Variáveis", self.vars)
        lv.addWidget(g_what)

        g_start = QGroupBox("Início")
        s = QFormLayout(g_start)
        self.mode = QComboBox()
        for k, v in START_MODES.items():
            self.mode.addItem(v, k)
        self.mode.setCurrentIndex(1)
        self.mode.setToolTip("Armar: espera o reset (botão da placa, NRST por outro "
                             "equipamento, watchdog). Aplicar: a ferramenta pulsa o NRST.")
        self.secs = _dspin(0.01, 600.0, 2.0, " s")
        self.pre = _dspin(0.0, 1000.0, 30.0, " ms", 1)
        self.pre.setToolTip("Trecho antes do reset que fica no gráfico (o firmware rodando "
                            "antes; durante o reset o trace fica mudo)")
        self.wait = _dspin(1.0, 3600.0, 300.0, " s", 0)
        s.addRow("Disparo", self.mode)
        s.addRow("Gravar depois do disparo", self.secs)
        s.addRow("Guardar antes do reset", self.pre)
        s.addRow("Esperar o reset por até", self.wait)
        lv.addWidget(g_start)

        self.b_start = QPushButton("▶ Iniciar")
        self.b_start.setMinimumHeight(34)
        self.b_start.clicked.connect(self._start)
        self.b_stop = QPushButton("■ Parar")
        self.b_stop.setEnabled(False)
        self.b_stop.clicked.connect(self._stop)
        rb = QHBoxLayout()
        rb.addWidget(self.b_start)
        rb.addWidget(self.b_stop)
        lv.addLayout(rb)
        self.state = QLabel("Parado")
        self.state.setWordWrap(True)
        lv.addWidget(self.state)
        lv.addStretch(1)
        self.b_save = QPushButton("Salvar evidência")
        self.b_save.setEnabled(False)
        self.b_save.clicked.connect(self._save)
        lv.addWidget(self.b_save)
        lv.addWidget(suggestion_button(self, self._where))
        left.setMaximumWidth(380)

        right = QWidget()
        rv = QVBoxLayout(right)
        top = QHBoxLayout()
        self.view_lbl = QLabel("")
        top.addWidget(self.view_lbl, 1)
        self.view = TimelineView()
        for text, slot in (("Tudo", lambda: self.view.fit()),
                           ("Ir ao reset", self._goto_reset),
                           ("Zoom +", lambda: self._zoom(0.5)),
                           ("Zoom −", lambda: self._zoom(2.0))):
            b = QPushButton(text)
            b.clicked.connect(slot)
            top.addWidget(b)
        rv.addLayout(top)
        self.view.placeholder = ("Configure à esquerda e clique em Iniciar. Com 'armar', a "
                                 "captura começa no próximo reset do alvo.")
        self.view.view_changed.connect(self._on_view)
        scroll = QScrollArea()
        scroll.setWidget(self.view)
        scroll.setWidgetResizable(True)
        self.tabs = QTabWidget()
        self.t_isr = self._table(["Tratador", "Vezes", "Freq. (Hz)", "Mín (µs)", "Média (µs)",
                                  "Máx (µs)", "Ocupação (%)", "Aninh."])
        self.t_fun = self._table(["Função", "Amostras", "%"])
        self.t_mark = self._table(["Função marcada", "Vezes", "Freq. (Hz)", "Mín (µs)",
                                   "Média (µs)", "Máx (µs)", "Ocupação (%)"])
        self.t_race = self._table(["#", "t (ms)", "Variável", "Tipo", "Contexto", "Leu em",
                                   "Escrita intrusa", "Escreveu em"])
        self.t_race.cellClicked.connect(self._goto_race)
        self.notes = QPlainTextEdit()
        self.notes.setReadOnly(True)
        self.tabs.addTab(self.t_isr, "Interrupções")
        self.tabs.addTab(self.t_fun, "Funções (PC)")
        self.tabs.addTab(self.t_mark, "Funções marcadas")
        self.tabs.addTab(self.t_race, "Races")
        self.tabs.addTab(self.notes, "Observações")
        split = QSplitter()
        split.setOrientation(Qt.Orientation.Vertical)
        split.addWidget(scroll)
        split.addWidget(self.tabs)
        split.setStretchFactor(0, 3)
        split.setStretchFactor(1, 1)
        split.setSizes([560, 220])
        rv.addWidget(split, 1)

        main = QSplitter()
        main.addWidget(left)
        main.addWidget(right)
        main.setStretchFactor(1, 1)
        self.setCentralWidget(main)
        self.statusBar()

    @staticmethod
    def _table(cols: list[str]) -> QTableWidget:
        t = QTableWidget(0, len(cols))
        t.setHorizontalHeaderLabels(cols)
        t.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        t.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        t.verticalHeader().setVisible(False)
        t.horizontalHeader().setStretchLastSection(True)
        return t

    @staticmethod
    def _fill(t: QTableWidget, rows: list[list[Any]]) -> None:
        t.setRowCount(len(rows))
        for r, row in enumerate(rows):
            for c, v in enumerate(row):
                t.setItem(r, c, QTableWidgetItem(str(v)))
        t.resizeColumnsToContents()

    def _where(self) -> str:
        return "Analisador de trace"

    def _load_defaults(self) -> None:
        from core.firmware.trace_report import project_cpu_hz
        self.cpu.setValue(project_cpu_hz())
        from core.project.config import get_active_project
        p = get_active_project()
        board = getattr(p, "board", "") or ""
        if "h7" in board.lower():
            self.target.setText("stm32h743xx")

    def _pick_elf(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Escolher .elf", "", "ELF (*.elf *.axf *.out)")
        if path:
            self.elf.setText(path)

    # ── Captura ──────────────────────────────────────────────────────────

    def _mem(self) -> Any:
        if self._device is not None:
            pal = self._device.pal if self._device.is_connected else None
            if pal is None:
                raise RuntimeError("conecte a sonda na janela principal (botão Conectar)")
            return pal.mem
        if self._own is None:
            from adapters.stlink.adiv5 import StLinkADIv5
            if not self.target.text().strip():
                raise RuntimeError("informe o alvo pyOCD (ex.: stm32h743xx)")
            self._own = StLinkADIv5(target=self.target.text().strip(), mode="attach")
            self._own._open()
        return self._own

    def _config(self) -> SessionConfig:
        names = [v.strip() for v in self.vars.text().split(";") if v.strip()]
        if len(names) > 4:
            raise ValueError("no máximo 4 variáveis (comparadores do DWT)")
        if self.cpu.value() <= 0:
            raise ValueError("informe o clock da CPU")
        return SessionConfig(cpu_hz=self.cpu.value(), swo_hz=self.swo.value(),
                             ref_hz=self.ref.value(), exceptions=self.exc.isChecked(),
                             pc_samples=self.pc.isChecked(), pc_share=self.share.value() / 100,
                             markers=self.marks.isChecked(), variables=names,
                             start=self.mode.currentData(), seconds=self.secs.value(),
                             pre_ms=self.pre.value(), max_wait_s=self.wait.value())

    def _start(self) -> None:
        try:
            from core.firmware.blockkit import load_firmware
            self._image = load_firmware(self.elf.text().strip())
            cfg = self._config()
            mem = self._mem()
            self._session = TraceSession(mem, self._image, cfg)
            if cfg.variables:
                from core.firmware.races import contexts_by_function
                self._donos = contexts_by_function(self._image)
        except Exception as exc:
            QMessageBox.warning(self, "Analisador de trace", str(exc))
            return
        self._result = None
        self.b_start.setEnabled(False)
        self.b_stop.setEnabled(True)
        self.b_save.setEnabled(False)
        self.notes.setPlainText("")
        self.state.setText("Iniciando…")
        self.view.set_timeline(None)
        self.view.placeholder = ("Aguardando dados do SWO…" if cfg.start == "imediato" else
                                 "Armado: a prévia aparece assim que chegarem dados")
        self._worker = _Worker(self._session)
        self._worker.done.connect(self._done)
        self._worker.failed.connect(self._failed)
        self._worker.start()
        self._timer.start()

    def _stop(self) -> None:
        if self._session is not None:
            self._session.stop()
            self.state.setText("Parando…")

    def _live(self) -> None:
        s = self._session
        if s is None:
            return
        estado = {"aguardando reset": "⏳ Armado — aguardando reset do alvo (prévia ao vivo)",
                  "aplicando reset": "↻ Aplicando reset…"}.get(s.status, s.status.capitalize())
        self.state.setText(estado)
        ev = s.recent(LIVE_WINDOW_S)
        if not ev:
            return
        tick = s.tcfg.ts_prescale / s.cfg.cpu_hz
        try:
            tl, _, races = analyze(ev, tick, self._image, s.watches, self._donos)
        except Exception:                                   # prévia: nunca derruba a captura
            logger.exception("prévia falhou")
            return
        self.view.set_timeline(tl, [(r.t, "race", CRITICAL) for r in races]
                               + [(t, "reset", RESET_COLOR) for t in tl.resets])
        self.view_lbl.setText(f"Ao vivo — últimos {LIVE_WINDOW_S * 1e3:.0f} ms do alvo")

    def _done(self, res: SessionResult) -> None:
        self._timer.stop()
        self._result = res
        self.b_start.setEnabled(True)
        self.b_stop.setEnabled(False)
        self.b_save.setEnabled(bool(res.events))
        tl = res.timeline
        marks = [(r.t, f"race: {r.var}", CRITICAL) for r in res.races]
        if res.trigger_s is not None:
            marks.append((res.trigger_s, "reset", RESET_COLOR))
        self.view.set_timeline(tl, marks)
        cap = res.capture
        txt = (f"Concluída: {tl.duration * 1e3:.1f} ms, {len(res.events)} eventos, "
               f"{cap.overflows} overflow(s), {len(res.races)} race(s)")
        if any(n.startswith(INCONCLUSIVE) for n in res.notes):
            txt += "\n⚠ Captura incompleta: race não conclusiva (veja Observações)"
            self.tabs.setCurrentWidget(self.notes)
        self.state.setText(txt)
        self._fill(self.t_isr, [[s.name, s.count, f"{s.freq_hz:.1f}", f"{s.dur_min * 1e6:.2f}",
                                 f"{s.dur_avg * 1e6:.2f}", f"{s.dur_max * 1e6:.2f}",
                                 f"{s.busy_pct:.2f}", s.max_depth] for s in tl.isr])
        total = sum(n for _, n in tl.functions) or 1
        self._fill(self.t_fun, [[n, c, f"{100 * c / total:.1f}"] for n, c in tl.functions[:40]])
        self._fill(self.t_mark, [[s.name, s.count, f"{s.freq_hz:.1f}", f"{s.dur_min * 1e6:.2f}",
                                  f"{s.dur_avg * 1e6:.2f}", f"{s.dur_max * 1e6:.2f}",
                                  f"{s.busy_pct:.2f}"] for s in tl.markers])
        self._fill(self.t_race, [[i + 1, f"{r.t * 1e3:.4f}", r.var, r.kind, r.context,
                                  r.first.where, f"{r.intruder.context}: {r.intruder.where}",
                                  r.last.where] for i, r in enumerate(res.races)])
        self.tabs.setTabText(3, f"Races ({len(res.races)})")
        self.notes.setPlainText("\n".join(
            [f"Captura: {cap.bytes} bytes em {cap.seconds:.2f} s; parou por: {cap.stopped_by}",
             *res.notes]))
        if res.trigger_s is not None:
            self._goto_reset()

    def _failed(self, msg: str) -> None:
        self._timer.stop()
        self.b_start.setEnabled(True)
        self.b_stop.setEnabled(False)
        self.state.setText("Falhou")
        QMessageBox.critical(self, "Analisador de trace", msg)

    # ── Navegação ────────────────────────────────────────────────────────

    def _on_view(self, x0: float, x1: float) -> None:
        if self._result is not None:
            self.view_lbl.setText(f"{x0 * 1e3:.4f} a {x1 * 1e3:.4f} ms  "
                                  f"(janela de {(x1 - x0) * 1e3:.4f} ms) — roda do mouse = "
                                  "zoom, arrastar = mover, duplo clique = tudo")

    def _zoom(self, f: float) -> None:
        c = (self.view.x0 + self.view.x1) / 2
        w = (self.view.x1 - self.view.x0) * f
        self.view.set_view(c - w / 2, c + w / 2)

    def _goto_reset(self) -> None:
        r = self._result
        if r is not None and r.trigger_s is not None:
            self.view.set_view(max(0.0, r.trigger_s - 1e-3), r.trigger_s + 4e-3)

    def _goto_race(self, row: int, _col: int) -> None:
        r = self._result
        if r is not None and row < len(r.races):
            race = r.races[row]
            a = race.first.t
            w = max(race.last.t - a, 20e-6) * 3
            self.view.center_on((a + race.last.t) / 2, w)

    # ── Evidência ────────────────────────────────────────────────────────

    def _save(self) -> None:
        r = self._result
        if r is None:
            return
        from core.analysis.evidence import csv_text, evidence_dir, save_evidence
        from core.firmware.trace_report import events_csv_rows
        name = "Analisador de trace"
        folder = evidence_dir(name)
        buf = QBuffer()
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        self.view.grab().save(buf, "PNG")
        files = [save_evidence(name, "linha_do_tempo.png", bytes(buf.data().data()),
                               "gráfico como estava na tela", folder)]
        rows: list[list[object]] = [list(x) for x in
                                    events_csv_rows(r.events, r.tick_s, limit=2_000_000)]
        files.append(save_evidence(name, "eventos.csv",
                                   csv_text(["t_s", "tipo", "porta", "valor", "acao"], rows),
                                   f"{len(rows)} eventos", folder))
        if r.accesses:
            files.append(save_evidence(
                name, "acessos.csv",
                csv_text(["t_s", "variavel", "acesso", "valor", "contexto", "onde"],
                         [[f"{a.t:.9f}", a.var, a.rw, str(a.value), a.context, a.where]
                          for a in r.accesses]), f"{len(r.accesses)} acessos", folder))
        resumo = [self.state.text(), self.notes.toPlainText(),
                  f"reset em {r.trigger_s * 1e3:.4f} ms" if r.trigger_s is not None else ""]
        files.append(save_evidence(name, "resumo.txt", "\n".join(resumo),
                                   "resumo e observações", folder))
        QMessageBox.information(self, "Evidência salva",
                                f"Gravado em:\n{folder}\n\n" + "\n".join(
                                    f"{Path(e.path).name}  sha256 {e.sha256[:16]}…"
                                    for e in files))

    def closeEvent(self, ev: Any) -> None:  # noqa: N802
        if self._session is not None and self._worker is not None and self._worker.isRunning():
            self._session.stop()
            self._worker.wait(3000)
        if self._own is not None:
            self._own._close()
            self._own = None
        super().closeEvent(ev)


def main() -> int:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    app = QApplication.instance() or QApplication(sys.argv)
    w = TraceToolWindow()
    w.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
