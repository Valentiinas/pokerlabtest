"""The PokerLab desktop application."""
from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler

import onnxruntime  # noqa: F401  Load before Qt: on Windows, Qt ships older runtime files that can block it.
from PySide6.QtWidgets import QApplication, QMainWindow, QMessageBox, QTabWidget

from .. import __version__
from ..database.store import Database
from ..recognition.profiles import load_profile  # noqa: F401  (used by tests)
from .pages import HandsPage, LivePage, PracticePage, StatsPage
from .players_page import PlayersPage
from .recorder import Analyst, LiveAnalyst, Recorder
from .settings_page import SettingsPage, get_profile
from .training_page import TrainingPage
from .widgets import STYLE

log = logging.getLogger("pokerlab")


class MainWindow(QMainWindow):
    def __init__(self, db: Database, source, recorder: Recorder | None = None) -> None:
        super().__init__()
        self.setWindowTitle(f"PokerLab {__version__}")
        self.resize(1240, 800)
        self.db = db
        self.recorder = recorder or Recorder(db, source)
        self.analyst = Analyst(db)
        self.live_analyst = LiveAnalyst()

        def profile(name: str):
            return get_profile(db.path.parent, name)        # a personal copy overrides the bundled one
        self.live = LivePage(self.recorder, db, source, profile, self.analyst, self.live_analyst)
        self.hands = HandsPage(db, self.recorder, self.analyst)
        self.stats, self.practice = StatsPage(db), PracticePage(db)
        self.players, self.training = PlayersPage(db), TrainingPage(db, self.practice)
        self.settings = SettingsPage(db, self.recorder, source)
        self.settings.saved.connect(self.live.layouts_changed)
        self.tabs = QTabWidget()
        for page, name in ((self.live, "Live tables"), (self.hands, "Hands"), (self.players, "Players"), (self.stats, "Statistics"),
                           (self.training, "Training"), (self.settings, "Settings")):
            self.tabs.addTab(page, name)
        self.tabs.currentChanged.connect(lambda _: self._stats())
        self.hands.changed.connect(self._stats)
        self.analyst.analysed.connect(lambda _: self._stats())
        self.recorder.message.connect(lambda t: self.statusBar().showMessage(t, 15_000))
        self.recorder.hand_saved.connect(self.analyst.enqueue)
        self.recorder.hand_saved.connect(lambda _: self.statusBar().showMessage("Hand complete and saved. The analysis is under Hands.", 8000))
        self.setCentralWidget(self.tabs)
        self.statusBar().showMessage(f"Data stays on this computer: {db.path}")
        self.recorder.start(); self.analyst.start()

    def _stats(self) -> None:
        if self.tabs.currentWidget() is self.stats:
            self.stats.reload()
        elif self.tabs.currentWidget() is self.players:
            self.players.reload()
        elif self.tabs.currentWidget() is self.training:
            self.training.replay.reload()

    def closeEvent(self, e) -> None:
        self.recorder.shutdown(); self.analyst.shutdown(); self.live_analyst.shutdown()
        self.db.close()
        e.accept()


def windows_source():
    if sys.platform != "win32":
        return None
    from ..vision import windows
    return windows


def run() -> int:
    app = QApplication(sys.argv[:1])
    app.setApplicationName("PokerLab"); app.setStyle("Fusion"); app.setStyleSheet(STYLE)
    try:
        db = Database()
    except Exception as e:
        QMessageBox.critical(None, "PokerLab", f"The hand history could not be opened.\n\n{e}")
        return 1
    h = RotatingFileHandler(db.path.parent / "pokerlab.log", maxBytes=500_000, backupCount=1, encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(h)

    def crash(kind, value, tb):
        log.error("Unexpected error", exc_info=(kind, value, tb))
        QMessageBox.warning(None, "PokerLab", f"Something went wrong: {value}\n\nDetails are in {db.path.parent / 'pokerlab.log'}")
    sys.excepthook = crash
    w = MainWindow(db, windows_source())
    w.show()
    return app.exec()
