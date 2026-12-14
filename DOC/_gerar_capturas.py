"""Gera as capturas de tela da GUI usadas no guia (DOC/img/gui_*.png).

Capturas com a placa real: ligue uma NUCLEO-H753ZI pelo ST-Link (V3 embarcado) com o
firmware de demonstração gravado (firmware_demo/demo.hex — o bloco "Identidade" confere).
A janela, a conexão, a execução da suíte, os logs, os gráficos e o Analisador de trace
são os do programa, com resultados medidos na placa.

Ficam com dados de exemplo (não há o arquivo/aparelho na bancada): a importação do .ioc
(arquivo sintético dos testes) e a detecção/cadastro de instrumentos.

Os projetos de projects/ são só lidos: o projeto da captura é montado em memória a partir
de projects/nucleo_h753_basico.json, com os blocos de firmware acrescentados.

Rodar a partir da raiz do repositório, antes de DOC/_gerar_word.py:
    python DOC/_gerar_capturas.py
"""

import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "DOC" / "img"
OUT.mkdir(parents=True, exist_ok=True)
os.chdir(ROOT)
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from PySide6.QtCore import QEventLoop, QPoint, QRect, Qt, QTimer  # noqa: E402
from PySide6.QtGui import QColor, QFont, QPainter, QPen  # noqa: E402
from PySide6.QtWidgets import QApplication, QMenu, QMessageBox  # noqa: E402

app = QApplication(sys.argv)

from app.log_buffer import install as _install_logs  # noqa: E402

_install_logs()                       # como o programa: logs da sessão vão para a janela Logs
import logging  # noqa: E402

logging.getLogger().setLevel(logging.INFO)

from app.gui import main_window as mw_mod  # noqa: E402
from app.gui import project_dialog as pd_mod  # noqa: E402
from core.project.config import ProjectConfig, TestPlanEntry  # noqa: E402

IOC_PATH = Path(tempfile.gettempdir()) / "PLACA_TESTE.ioc"
PLUGIN = ROOT / "TESTES_PLATAFORMA" / "IO" / "teste_gpio_output.py"
FW = "TESTES_PLATAFORMA/FIRMWARE/"
SWO = {"cpu_hz": 64_000_000, "swo_hz": 8_000_000, "ref_hz": 64_000_000}   # H753 com HSI

# Blocos de firmware acrescentados ao plano da NUCLEO-H753ZI para as capturas.
FIRMWARE_PLAN = [
    ("identidade.py:FirmwareIdentidade", "Firmware gravado", {}),
    ("estado.py:FirmwareEstado", "Núcleo rodando", {}),
    ("variaveis.py:FirmwareVariaveis", "Temperatura e modo",
     {"variaveis": "g_temp_c = 20..30 °C; g_modo; g_ticks", "amostras": 40,
      "intervalo_ms": 50}),
    ("perfil.py:FirmwarePerfil", "Carga de CPU", {}),
    ("linha_do_tempo.py:FirmwareLinhaDoTempo", "Interrupções",
     {**SWO, "tempo_s": 0.5, "janela_ms": 3.0}),
    ("vigias_memoria.py:FirmwareVigiasMemoria", "Estouro de g_rx_buf (defeito ligado)",
     {**SWO, "tempo_s": 2.0, "vetores": "g_rx_buf", "donos": "zera_vizinho",
      "estados": "g_estado", "acoes": "g_bug = 1 @ 0.5 s"}),
    ("auditoria_estatica.py:FirmwareAuditoriaEstatica", "Auditoria do binário", {}),
]


def pump(n=5):
    for _ in range(n):
        app.processEvents()


def wait_signal(signal, timeout_s):
    loop = QEventLoop()
    out = []
    signal.connect(lambda *a: (out.append(a), loop.quit()))
    QTimer.singleShot(int(timeout_s * 1000), loop.quit)
    loop.exec()
    return out


# ── Projetos (só leitura) ────────────────────────────────────────────────────

def _load(name):
    return ProjectConfig.from_dict(json.loads((ROOT / "projects" / name)
                                              .read_text(encoding="utf-8")))


H753 = _load("nucleo_h753_basico.json")
H753.firmware_elf = "firmware_demo/demo.elf"
H753.test_plan = [e for e in H753.test_plan if e.enabled] + [
    TestPlanEntry(FW + ref, label, params) for ref, label, params in FIRMWARE_PLAN]
F446 = _load("nucleo_f446_basico.json")
mw_mod.find_projects = lambda: [H753, F446]
mw_mod.save_project = lambda *a, **k: None          # nada é gravado em projects/
pd_mod.save_project = lambda *a, **k: None


# ── Anotação ─────────────────────────────────────────────────────────────────

RED = QColor(0xD0, 0x10, 0x10)


def rect_of(widget, top):
    return QRect(widget.mapTo(top, QPoint(0, 0)), widget.size())


def annotate(pix, marks, pad=3):
    """marks: lista de (QRect, numero). Desenha contorno e circulo numerado."""
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    font = QFont("Segoe UI", 10)
    font.setBold(True)
    p.setFont(font)
    for r, n in marks:
        r = r.adjusted(-pad, -pad, pad, pad)
        p.setPen(QPen(RED, 2.5))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(r, 4, 4)
        d = 22
        c = QRect(r.left() - d // 2, r.top() - d // 2, d, d)
        c.moveLeft(max(c.left(), 1))
        c.moveTop(max(c.top(), 1))
        p.setBrush(RED)
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(c)
        p.setPen(QColor("white"))
        p.drawText(c, Qt.AlignmentFlag.AlignCenter, str(n))
    p.end()
    return pix


def save(pix, name):
    pix.save(str(OUT / name))
    print("salvo", name, pix.width(), "x", pix.height())


# ── Patches de diálogos (sem janelas modais) ─────────────────────────────────

def fake_open(*args, **kwargs):
    title = args[1] if len(args) > 1 else ""
    if "ioc" in title.lower() or "CubeMX" in title:
        return str(IOC_PATH), ""
    return str(PLUGIN), ""


mw_mod.QFileDialog.getOpenFileName = staticmethod(fake_open)
pd_mod.QFileDialog.getOpenFileName = staticmethod(fake_open)


class CapturingBox(QMessageBox):
    @staticmethod
    def question(parent, title, text, *a, **k):
        box = QMessageBox(QMessageBox.Icon.Question, title, text,
                          QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                          parent)
        box.show()
        pump()
        save(box.grab(), "gui_ioc_confirmacao.png")
        box.close()
        return QMessageBox.StandardButton.Yes


pd_mod.QMessageBox = CapturingBox


def select_project(win, code):
    i = next(i for i in range(win._combo_projects.count())
             if getattr(win._combo_projects.itemData(i), "project_code", "") == code)
    win._combo_projects.setCurrentIndex(i)
    pump()


def show_last_result(panel, height):
    """Rola o painel de detalhes até "Último resultado" (métricas e gráficos)."""
    doc = panel.browser.document()
    cur = doc.find("Último resultado")
    if not cur.isNull():
        y = doc.documentLayout().blockBoundingRect(cur.block()).top()
        panel.browser.verticalScrollBar().setValue(int(y) - 4)
    pump(5)


def row_of(win, part):
    return next(r for r in range(win._table.rowCount()) if part in win._table.item(r, 1).text())


def main():
    from tests.unit.test_project_ioc import _IOC  # .ioc sintético dos testes

    from app.services.device import DeviceService
    from app.services.runner import TestRunnerService
    IOC_PATH.write_text(_IOC, encoding="utf-8")

    dev = DeviceService()
    runner = TestRunnerService(dev)
    win = mw_mod.MainWindow(device=dev, runner=runner)
    win.resize(1360, 800)
    win.move(30, 30)
    win.show()
    pump()

    tabs = win._combo_projects.parentWidget()
    while tabs is not None and tabs.metaObject().className() != "QTabWidget":
        tabs = tabs.parentWidget()

    # 1) Identificar MCU — o chip da placa não é o do projeto (F446 x H753)
    win._refresh_probes()
    select_project(win, F446.project_code)
    win._identify_mcu()
    pump()
    save(tabs.grab(), "gui_mcu_nao_confere.png")

    # 2) Identificar MCU — confere (projeto da NUCLEO-H753ZI)
    select_project(win, H753.project_code)
    win._identify_mcu()
    pump()
    save(tabs.grab(), "gui_mcu_confere.png")

    # 3) Conectar e executar a suíte (embutidos + plano) na placa
    win._toggle_connect()
    pump()
    if not dev.is_connected:
        raise SystemExit("não conectou na placa: " + win._lbl_probe.text())
    win._run_suite()
    if not wait_signal(runner.suite_finished, 300):
        raise SystemExit("a suíte não terminou em 5 min")
    pump(20)
    dev.pal.mem.write_mem32(_addr("g_bug"), 0)          # desliga o defeito injetado
    win.statusBar().clearMessage()
    win._table.clearSelection()
    pump()

    pix = win.grab()
    marks = [
        (rect_of(win._combo_projects, win), 1),
        (rect_of(win._combo_probes, win).united(rect_of(win._btn_refresh, win)), 2),
        (rect_of(win._btn_identify, win).united(rect_of(win._btn_connect, win)), 3),
        (rect_of(tabs.tabBar(), win), 4),
        (rect_of(win._table, win), 5),
        (rect_of(win._btn_report, win).united(rect_of(win._btn_export, win)), 6),
        (rect_of(win._btn_run, win), 7),
        (rect_of(win._sb_board, win).united(rect_of(win._sb_suite, win)), 8),
    ]
    bar = win.menuBar()
    tools = next(a for a in bar.actions() if "Ferramentas" in a.text())
    corner = bar.cornerWidget(Qt.Corner.TopRightCorner)
    g9 = bar.actionGeometry(tools)
    r9 = QRect(bar.mapTo(win, g9.topLeft()), g9.size())
    marks.append((r9.adjusted(4, 4, -4, -4), 9))
    if corner is not None:
        marks.append((rect_of(corner, win), 10))
    save(annotate(pix, marks), "gui_visao_geral.png")

    # 4) Painel de detalhes: resultado com gráfico (variáveis lidas com o firmware rodando)
    win.resize(1360, 1000)
    win._results_split.setSizes([230, 760])
    pump(10)
    win._table.selectRow(row_of(win, "Temperatura e modo"))
    pump(20)
    show_last_result(win._detail, 760)
    pix = win._results_split.grab()
    marks = [(rect_of(win._table, win._results_split), 1),
             (rect_of(win._detail.browser, win._results_split), 2)]
    save(annotate(pix, marks), "gui_detalhe_resultado.png")

    # 5) Vigias: o defeito injetado (estouro de vetor) apontado com função e linha
    win._table.selectRow(row_of(win, "Estouro de g_rx_buf"))
    pump(20)
    show_last_result(win._detail, 760)
    save(win._detail.grab(), "gui_vigias_resultado.png")
    win._results_split.setSizes([520, 470])
    win.resize(1360, 800)
    pump(10)

    # 6) Zoom da linha do tempo (gráfico medido na placa)
    from app.gui.chart_zoom import ChartZoomDialog
    res = win._results_by_name[win._table.item(row_of(win, "Interrupções"), 1).text()]
    chart = next(c for c in res.details["graficos"] if c.get("tipo") == "linha_do_tempo")
    zd = ChartZoomDialog(chart, win)
    zd.resize(1200, 400)
    zd.show()
    pump(20)
    save(zd.grab(), "gui_zoom_linha_do_tempo.png")
    zd.close()

    # 7) Botão direito na tabela: "Limpar resultados" (o menu é desenhado sobre a janela)
    pos = QPoint(160, 60)
    menu = QMenu(win._table)
    act = menu.addAction("Limpar resultados")
    menu.popup(win._table.viewport().mapToGlobal(pos))
    pump(10)
    base = win._results_split.grab()
    p = QPainter(base)
    at = win._table.viewport().mapTo(win._results_split, pos)
    p.drawPixmap(at, menu.grab())
    p.end()
    marks = [(QRect(at, menu.size()), 1)]
    save(annotate(base, marks), "gui_limpar_resultados.png")
    menu.close()
    del act

    # 8) Aba Testes: plano do projeto, embutidos e plugin carregado
    win._load_plugin()
    pump()
    tabs.setCurrentIndex(2)
    pump()
    pix = tabs.grab()
    marks = [
        (rect_of(win._project_tests_list, tabs), 1),
        (rect_of(win._suite_list, tabs), 2),
        (rect_of(win._btn_load_plugin, tabs).united(rect_of(win._plugin_list, tabs)), 3),
    ]
    save(annotate(pix, marks), "gui_aba_testes.png")
    tabs.setCurrentIndex(0)

    # 9) Janela de logs da sessão (registros reais desta execução)
    from app.gui.log_window import LogWindow
    logw = LogWindow(win)
    logw.resize(1100, 480)
    logw.show()
    pump(10)
    for r in range(logw._table.rowCount()):
        if "FAIL" in (logw._table.item(r, 3).text() if logw._table.item(r, 3) else ""):
            logw._table.selectRow(r)
            break
    pump()
    pix = logw.grab()
    marks = [(rect_of(logw._level, logw).united(rect_of(logw._search, logw)), 1),
             (rect_of(logw._table, logw), 2), (rect_of(logw._detail, logw), 3)]
    btns = [b for b in logw.findChildren(pd_mod.QPushButton) if b.text() in ("Salvar...", "Limpar")]
    if btns:
        marks.append((rect_of(btns[0], logw).united(rect_of(btns[-1], logw)), 4))
    save(annotate(pix, marks), "gui_logs.png")
    logw.close()

    # 10) Analisador de trace (Ferramentas): captura real de 0,5 s pelo SWO
    from app.gui.trace_tool import TraceToolWindow
    tt = TraceToolWindow(dev, win)
    tt.resize(1360, 820)
    tt.cpu.setValue(SWO["cpu_hz"])
    tt.swo.setValue(SWO["swo_hz"])
    tt.ref.setValue(SWO["ref_hz"])
    tt.secs.setValue(0.5)
    tt.mode.setCurrentIndex(2)                          # aplicar reset e capturar
    tt.show()
    pump()
    tt._start()
    t0 = time.monotonic()
    while tt._result is None and time.monotonic() - t0 < 30:
        pump()
        time.sleep(0.05)
    pump(20)
    save(tt.grab(), "gui_trace_tool.png")
    tt.close()

    # 11) Sugerir alteração (Ferramentas) — só a janela, nada é salvo
    from app.gui.suggestion_dialog import SuggestionDialog
    sd = SuggestionDialog("Janela principal — tabela de resultados", win)
    sd.text.setPlainText("Ao clicar com o botão direito na tabela de resultados, oferecer "
                         "\"Limpar resultados\" para começar uma rodada nova.")
    sd.show()
    pump()
    save(sd.grab(), "gui_sugestao.png")
    sd.reject()

    dev.disconnect()

    # 12) Editor de projeto + importação .ioc (arquivo sintético)
    dlg = pd_mod.ProjectEditorDialog(win)
    dlg.move(80, 60)
    dlg.show()
    pump()
    dlg._code.setText("PLACA-001")
    btn_ioc = next(b for b in dlg.findChildren(pd_mod.QPushButton)
                   if "ioc" in b.text().lower())
    dlg._import_ioc()
    dlg._pin_table.scrollToTop()
    pump()
    pix = dlg.grab()
    marks = [(rect_of(btn_ioc, dlg), 1), (rect_of(dlg._pin_table, dlg), 2)]
    save(annotate(pix, marks), "gui_ioc_pinout.png")
    dlg.close()

    # 13) Instrumentos: detecção VISA e gerenciador (aparelhos de exemplo)
    from datetime import date, timedelta

    from app.gui import instrument_dialog as id_mod
    from core.instruments.registry import InstrumentRegistry
    from instruments.discovery import DiscoveredInstrument

    found = [
        DiscoveredInstrument("TCPIP::192.168.1.50::INSTR",
                             "RIGOL TECHNOLOGIES,MSO8104,MS8A000000001,00.01.03.00.02"),
        DiscoveredInstrument("TCPIP::192.168.1.51::INSTR",
                             "Rohde&Schwarz,FPC1500,1328.6660K15/100001,V1.70"),
        DiscoveredInstrument("TCPIP::192.168.1.60::INSTR", error="VI_ERROR_TMO"),
    ]
    det = id_mod._DetectDialog(found, set(), set(), win)
    det.show()
    pump()
    save(det.grab(), "gui_instr_detectar.png")
    reg = InstrumentRegistry.instance()
    added = det.selected_configs()
    det.close()
    for cfg in added:
        reg.add_config(cfg)
    today = date.today()
    reg.config("osc").params.update(asset_id="PAT-0001",
                                    calibration_due=str(today + timedelta(days=300)))
    reg.config("sa").params.update(asset_id="PAT-0002",
                                   calibration_due=str(today + timedelta(days=12)))
    mgr = id_mod.InstrumentManagerDialog(win)
    mgr.resize(820, 300)
    mgr.show()
    pump()
    pix = mgr.grab()
    marks = [(rect_of(mgr._btn_detect, mgr), 1), (rect_of(mgr._table, mgr), 2)]
    save(annotate(pix, marks), "gui_instr_gerenciar.png")
    mgr.close()
    for cfg in added:                    # não grava os de exemplo no instruments.json
        reg.remove_config(cfg.name)

    # 14) Plano de testes: bloco de UART e bloco de firmware selecionados
    from app.gui.test_plan_editor import _AddTestDialog
    from tests_builtin.plan import list_library

    ped = pd_mod.ProjectEditorDialog(win, H753)
    ped.resize(1100, 640)
    ped.open_plan()
    ped.show()
    pump()
    plan = ped._plan_editor
    add_btn = next(b for b in plan.findChildren(pd_mod.QPushButton) if "Adicionar" in b.text())
    for part, name in (("USART3 VCP", "gui_plano_testes.png"),
                       ("Interrupções", "gui_plano_firmware.png")):
        row = next(i for i, e in enumerate(plan.entries()) if part in e.label)
        plan._list.setCurrentRow(row)
        pump()
        pix = ped.grab()
        marks = [(rect_of(plan._list, ped), 1), (rect_of(plan._scroll, ped), 2),
                 (rect_of(add_btn, ped), 3)]
        save(annotate(pix, marks), name)
    ped.close()

    # 15) Biblioteca de blocos agrupada por categoria
    add = _AddTestDialog(list_library, win)
    add.resize(820, 600)
    add.show()
    pump()
    save(add.grab(), "gui_adicionar_teste.png")
    add.close()

    win.close()


def _addr(name):
    from core.firmware.elf import FirmwareImage
    return FirmwareImage(str(ROOT / H753.firmware_elf)).variable(name).address


if __name__ == "__main__":
    main()
