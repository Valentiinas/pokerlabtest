"""The pages of the main window."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFileDialog, QFormLayout, QFrame, QGridLayout,
                               QHBoxLayout, QInputDialog, QLineEdit, QListWidget, QListWidgetItem, QMessageBox,
                               QPlainTextEdit, QPushButton, QScrollArea, QSpinBox, QSplitter, QVBoxLayout, QWidget)

from ..core.tracker import ActiveHand
from ..database.pokernow import import_log, read_log
from ..database.store import Database, cards_from, cards_text
from ..poker_engine import drill
from ..poker_engine.analysis import CARDS_ON, STREETS, Decision
from ..poker_engine.ranges import parse_range
from ..statistics.summary import export_csv, export_html, export_json, lines, summarise
from .meter import EquityInfo, StrengthPanel
from .recorder import TableStatus
from .settings_page import profile_names
from .table_panel import TablePanel
from .widgets import RATING, CardStrip, fill, fit_height, label, pretty, table

PRESETS = ["random", "top 50%", "top 30%", "top 20%", "top 10%", "22+, A2s+, KTs+, QTs+, JTs, T9s, 98s, ATo+, KJo+"]


def button(text: str, slot, primary: bool = False) -> QPushButton:
    b = QPushButton(text)
    b.clicked.connect(lambda: slot())
    if primary:
        b.setProperty("primary", True)
    return b


def row(*widgets, stretch: bool = True) -> QHBoxLayout:
    h = QHBoxLayout()
    for w in widgets:
        h.addWidget(w)
    if stretch:
        h.addStretch()
    return h


class LivePage(QWidget):
    """Tables being recorded. Shows cards and recognition state only."""

    def __init__(self, recorder, db: Database, source, profile_for, analyst=None, live_analyst=None) -> None:
        super().__init__()
        self._rec, self._db, self._src, self._profile_for = recorder, db, source, profile_for
        self._live_an = live_analyst
        self._live_token = None
        self._live_result = None
        self._live_snap = None
        self._live_title = ""
        self.rows: list[TableStatus] = []
        v = QVBoxLayout(self)
        v.setContentsMargins(20, 16, 20, 16)
        v.setSpacing(10)
        v.addWidget(label("Live tables", "title"))
        v.addWidget(label("Each table shows what is visible on it. The live meter analyses the hand in progress; "
                          "finished hands appear under Last finished hand.", "hint"))
        self.text = QLineEdit(db.get("follow", "Poker Now"))
        self.text.setPlaceholderText("Words from the window title, separated by commas")
        self.text.setMinimumWidth(260)
        self.profile = QComboBox()
        self.profile.addItems(profile_names(db.path.parent))
        self.profile.setCurrentText(db.get("profile", "desktop"))
        self.profile.setToolTip("desktop reads the whole window. browser skips the tabs and address bar at the top. Make your own under Settings.")
        self.start = button("Start recording", self._start, True)
        self.stop = button("Stop", self._stop)
        self.pick = button("Choose a window...", self._pick)
        v.addLayout(row(label("Follow windows named"), self.text, label("Layout"), self.profile, self.start, self.stop, self.pick))
        self.opp = QSpinBox(); self.opp.setRange(1, 9); self.opp.setValue(1)
        self.opp.setToolTip("Opponents for the live equity estimate")
        self.live_range = QComboBox(); self.live_range.setEditable(True); self.live_range.addItems(PRESETS)
        self.live_range.setCurrentText(db.get("default_range", "random")); self.live_range.setMinimumWidth(170)
        v.addLayout(row(label("Live equity: opponents"), self.opp, label("their range"), self.live_range))
        self.opp.valueChanged.connect(self._update_live)
        self.live_range.currentTextChanged.connect(self._update_live)
        self.panels: dict[str, TablePanel] = {}
        area = QScrollArea(); area.setWidgetResizable(True); area.setMinimumHeight(150)
        box = QWidget(); area.setWidget(box)
        self._grid = QGridLayout(box); self._grid.setContentsMargins(0, 0, 0, 0); self._grid.setSpacing(10)
        self._grid.setColumnStretch(0, 1); self._grid.setColumnStretch(1, 1)
        self.empty = label("No tables yet. Open a poker table, then press Start recording.", "hint")
        self.empty.setWordWrap(True)
        v.addWidget(self.empty); v.addWidget(area, 1)
        self.now = StrengthPanel(40)
        self.now.clear("Live hand: no hand in progress")
        v.addWidget(self.now)
        self.last_id: str | None = None
        self.last = StrengthPanel(40)
        self.last.clear("Last finished hand: none yet")
        v.addWidget(self.last)
        recorder.hand_saved.connect(self.show_last)
        if analyst:
            analyst.analysed.connect(lambda h: self.show_last(h) if h == self.last_id else None)
        if live_analyst is not None:
            live_analyst.analysed.connect(self._live_done)
            live_analyst.failed.connect(self._live_failed)
            live_analyst.start()
        self.recording = False
        self._buttons()
        recorder.tables.connect(self.refresh)
        if source is None:
            self.empty.setText("Recording works only on Windows. Practice, imports and reviews work here.")
            for w in (self.start, self.pick):
                w.setEnabled(False)
        rows = self._db.hands(limit=1)
        if rows:
            self.show_last(rows[0].hand.hand_id)

    def show_last(self, hand_id: str) -> None:
        """Replay a hand that has just been completed and saved."""
        r = self._db.hand(hand_id)
        if r:
            new, self.last_id = hand_id != self.last_id, hand_id
            if new:
                self.last.clear()
            self.last.set_completed(r.hand, self._db.analysis(hand_id), f"Last finished hand: {r.table_name}", replay=new)

    def _buttons(self) -> None:
        self.start.setText("Update" if self.recording else "Start recording")
        self.stop.setEnabled(self.recording)

    def _start(self) -> None:
        words = [t.strip() for t in self.text.text().split(",") if t.strip()]
        if not words:
            QMessageBox.information(self, "PokerLab", "Enter part of the table window's title, for example Poker Now.")
            return
        self._db.set("follow", self.text.text()); self._db.set("profile", self.profile.currentText())
        self._rec.follow(words, self._profile_for(self.profile.currentText()))
        self.recording = True
        self.empty.setText(f"Looking for open windows with {' or '.join(repr(w) for w in words)} in the title...")
        self._buttons()

    def _stop(self) -> None:
        self._rec.stop_all()
        self.recording = False
        self.empty.setText("Recording stopped. An unfinished hand opens for review after 10 minutes.")
        self._buttons()

    def _pick(self) -> None:
        d = QDialog(self)
        d.setWindowTitle("Choose a window")
        d.resize(560, 420)
        v, lst = QVBoxLayout(d), QListWidget()
        for w in self._src.list_windows(""):
            if not w.title.startswith("PokerLab"):
                it = QListWidgetItem(w.title)
                it.setData(Qt.ItemDataRole.UserRole, w)
                lst.addItem(it)
        lst.itemDoubleClicked.connect(d.accept)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(d.accept); bb.rejected.connect(d.reject)
        v.addWidget(label("Open windows")); v.addWidget(lst); v.addWidget(bb)
        if d.exec() and lst.currentItem():
            w = lst.currentItem().data(Qt.ItemDataRole.UserRole)
            self._rec.add(w.handle, w.title, self._profile_for(self.profile.currentText()))
            self.recording = True
            self._buttons()

    def refresh(self, rows: list[TableStatus]) -> None:
        if rows == self.rows:
            return
        self.rows = rows
        ids = [r.table_id for r in rows]
        if ids != list(self.panels):
            for tid in [t for t in self.panels if t not in ids]:
                self.panels.pop(tid).deleteLater()
            old, self.panels = self.panels, {}
            for i, tid in enumerate(ids):
                p = old.get(tid)
                if p is None:
                    p = TablePanel(tid)
                    p.remove.connect(self._rec.remove)
                self.panels[tid] = p
                self._grid.addWidget(p, i // 2, i % 2, Qt.AlignmentFlag.AlignTop)
        for r in rows:
            self.panels[r.table_id].show_status(r)
        self.empty.setVisible(not rows)
        self._update_live()

    def _update_live(self) -> None:
        """Show and analyse the hand in progress on the first busy table."""
        r = next((x for x in self.rows if x.status == "Hand in progress" and x.hole), None)
        if r is None:
            self._live_token = None
            self._live_result = None
            self._live_snap = None
            self.now.clear("Live hand: no hand in progress")
            return
        snap = ActiveHand(r.table_id, 0.0, r.hole, r.board)
        title = f"Live hand: {r.title}"
        opponents = self.opp.value()
        villain_range = self.live_range.currentText().strip() or "random"
        token = (r.table_id, r.street, r.hole, r.board, opponents, villain_range)
        analysis = self._live_result[1] if self._live_result and self._live_result[0] == token else None
        self._live_snap, self._live_title = snap, title
        self.now.set_hand(snap, analysis, title)
        if token != self._live_token:
            self._live_token = token
            if self._live_an is None:
                return
            try:
                parse_range(villain_range)
            except ValueError:
                self.now.eq_text.setText(f"Unknown range: {villain_range}")
            else:
                self._live_an.enqueue(token, snap, opponents, villain_range)

    def _live_done(self, token, a) -> None:
        if token == self._live_token and self._live_snap is not None:
            self._live_result = (token, a)
            self.now.set_hand(self._live_snap, a, self._live_title)

    def _live_failed(self, token, e: str) -> None:
        if token == self._live_token:
            self.now.eq_text.setText(f"Live analysis failed: {e}")

    def layouts_changed(self) -> None:
        now = self.profile.currentText()
        self.profile.clear(); self.profile.addItems(profile_names(self._db.path.parent)); self.profile.setCurrentText(now)


class DecisionDialog(QDialog):
    def __init__(self, parent, board_cards: int, opponents: int) -> None:
        super().__init__(parent)
        self.setWindowTitle("Add a decision")
        f = QFormLayout(self)
        self.street = QComboBox(); self.street.addItems([s for s in STREETS if CARDS_ON[s] <= board_cards])
        self.street.setCurrentIndex(self.street.count() - 1)
        self.pot, self.call = QDoubleSpinBox(), QDoubleSpinBox()
        for w in (self.pot, self.call):
            w.setMaximum(1e9); w.setDecimals(2); w.setGroupSeparatorShown(True)
        self.action = QComboBox(); self.action.addItems(["fold", "check", "call", "bet", "raise"])
        self.opp = QSpinBox(); self.opp.setRange(1, 9); self.opp.setValue(opponents)
        f.addRow("Street", self.street)
        f.addRow("Pot, including the bet you faced", self.pot)
        f.addRow("Amount to call (0 if none)", self.call)
        f.addRow("What you did", self.action)
        f.addRow("Opponents still in", self.opp)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept); bb.rejected.connect(self.reject)
        f.addRow(bb)

    def value(self) -> Decision:
        return Decision(self.street.currentText(), self.pot.value(), self.call.value(), self.action.currentText(), self.opp.value())


class HandsPage(QWidget):
    changed = Signal()

    def __init__(self, db: Database, recorder, analyst) -> None:
        super().__init__()
        self._db, self._rec, self._an = db, recorder, analyst
        self._ids: list[str] = []
        self.current: str | None = None
        v = QVBoxLayout(self)
        v.setContentsMargins(20, 16, 20, 16)
        v.addWidget(label("Hands", "title"))
        v.addLayout(row(button("Import Poker Now log...", self._import), button("Export report...", lambda: self._export("html")),
                        button("Export CSV...", lambda: self._export("csv")),
                        button("Export JSON...", lambda: self._export("json"))))
        split = QSplitter()
        self.grid = table(["Ended", "Cards", "Board", "Net", "Table"], 4)
        self.grid.itemSelectionChanged.connect(self._select)
        split.addWidget(self.grid)
        area = QScrollArea(); area.setWidgetResizable(True)
        self.panel = QWidget(); area.setWidget(self.panel)
        split.addWidget(area)
        split.setSizes([470, 720]); split.setChildrenCollapsible(False)
        v.addWidget(split, 1)
        self._build(QVBoxLayout(self.panel))
        analyst.analysed.connect(lambda h: self.show_hand() if h == self.current else None)
        analyst.failed.connect(lambda h, e: self.state.setText(f"Analysis failed: {e}") if h == self.current else None)
        recorder.hand_saved.connect(self._arrived)
        self.reload()

    def _build(self, p: QVBoxLayout) -> None:
        p.setContentsMargins(18, 4, 8, 4); p.setSpacing(8)
        self.head = label("", "section")
        self.hole, self.board, self.shown = CardStrip(2), CardStrip(5), label("", "hint")
        p.addWidget(self.head); p.addLayout(row(self.hole, self.board)); p.addWidget(self.shown)
        self.meter = StrengthPanel(); p.addWidget(self.meter)
        self.opp = QSpinBox(); self.opp.setRange(1, 9)
        self.range = QComboBox(); self.range.setEditable(True); self.range.addItems(PRESETS); self.range.setMinimumWidth(220)
        self.range.setToolTip("Hands you think opponents play, e.g. top 20% or 22+, ATs+, KQo")
        p.addLayout(row(label("Opponents"), self.opp, label("Their range"), self.range, button("Analyse again", self._again, True)))
        self.state = label("", "hint"); p.addWidget(self.state)
        p.addWidget(label("Street by street", "section"))
        self.streets = table(["Street", "Your hand", "Equity", "vs shown", "Outs", "Next card", "By river"], 1); p.addWidget(self.streets)
        self.outs = label("", "hint"); p.addWidget(self.outs)
        p.addWidget(label("Your decisions", "section"))
        self.decs = table(["Street", "Pot", "To call", "Needed", "Equity", "EV of call", "You", "Suggested", "Rating"], 7); p.addWidget(self.decs)
        self.why = label("", "hint"); p.addWidget(self.why)
        self.decs.itemSelectionChanged.connect(self._explain)
        p.addLayout(row(button("Add a decision...", self._add), button("Remove selected", self._remove_decision)))
        p.addWidget(label("Betting", "section")); self.story = label("", "hint"); p.addWidget(self.story)
        p.addWidget(label("Notes", "section"))
        self.notes = QPlainTextEdit(); self.notes.setFixedHeight(70); p.addWidget(self.notes)
        p.addLayout(row(button("Save notes", self._save_notes), button("Correct cards...", self._correct), button("Delete hand...", self._delete)))
        p.addStretch()

    def _arrived(self, hand_id: str) -> None:
        """Move on to a new hand only if the newest one was being viewed."""
        if not self._ids or self.current == self._ids[0]:
            self.current = hand_id
        self.reload()

    def reload(self) -> None:
        rows = self._db.hands()
        self._ids = [r.hand.hand_id for r in rows]
        self.grid.blockSignals(True)
        fill(self.grid, [[datetime.fromtimestamp(r.hand.ended_at).strftime("%d %b %H:%M"), pretty(r.hand.hole), pretty(r.hand.board),
                          "" if r.net is None else f"{r.net:+g}", r.table_name] for r in rows],
             {(i, 3): RATING["good" if r.net > 0 else "bad"] for i, r in enumerate(rows) if r.net})
        if self._ids:
            if self.current not in self._ids:
                self.current = self._ids[0]
            self.grid.selectRow(self._ids.index(self.current))
        else:
            self.current = None
        self.grid.blockSignals(False)
        self.show_hand()
        self.changed.emit()

    def _select(self) -> None:
        i = self.grid.currentRow()
        if 0 <= i < len(self._ids):
            self.current = self._ids[i]
            self.show_hand()

    def show_hand(self) -> None:
        r = self._db.hand(self.current) if self.current else None
        self.panel.setEnabled(r is not None)
        if not r:
            self.head.setText("No hands yet. Record a table or import a log.")
            for t in (self.streets, self.decs):
                t.setRowCount(0); fit_height(t)
            self.hole.set_cards(()); self.board.set_cards(())
            for w in (self.shown, self.outs, self.why, self.state, self.story):
                w.setText("")
            self.notes.setPlainText("")
            self.meter.clear()
            return
        self.head.setText(f"{r.table_name or 'Table'}, {datetime.fromtimestamp(r.hand.ended_at):%d %B %Y %H:%M}" + (" (cards corrected)" if r.corrected else "") + (f", {r.position}" if r.position else ""))
        self.hole.set_cards(r.hand.hole); self.board.set_cards(r.hand.board)
        self.shown.setText("Shown by opponents: " + ", ".join(pretty(s) for s in r.hand.shown) if r.hand.shown else "")
        acts = [x for x in self._db.actions(self.current) if x.action != "return"]
        self.story.setText("\n".join(f"{s.title()}: " + ", ".join(f"{x.player} {'ante' if x.action == 'dead' else x.action}" + (f" {x.amount:g}" if x.amount else "")
                                     for x in acts if x.street == s) for s in STREETS if any(x.street == s for x in acts)) or "Not recorded.")
        self.opp.setValue(r.opponents); self.range.setCurrentText(r.villain_range); self.notes.setPlainText(r.notes)
        a, pct = self._db.analysis(self.current), lambda x: f"{x:.1%}"
        self.state.setText(f"{a.hole_class} is in the best {a.hole_top:.0%} of starting hands. Equity is against {a.opponents} "
                           f"opponent{'s' * (a.opponents > 1)} holding: {a.villain_range}." if a else "Analysing...")
        self.meter.set_completed(r.hand, a, "Hand strength meter")
        self.rep = a.decisions if a else ()
        self.src = " These bets were read from the screen: import the log to confirm them." if r.bets_from == "screen" else ""
        st = a.streets if a else ()
        fill(self.streets, [[s.street.title(), s.strength, pct(s.equity) + (f" ±{s.margin:.1%}" if s.margin else ""),
                             "" if s.equity_vs_shown is None else pct(s.equity_vs_shown), s.outs_count if s.street in ("flop", "turn") else "",
                             pct(s.outs_next) if s.outs_count else "", pct(s.outs_river) if s.outs_count else ""] for s in st])
        self.outs.setText("\n".join(f"{s.street.title()} outs: " + "; ".join(f"{k}: {pretty(cards_from(c))}" for k, c in s.outs.items())
                                    for s in st if s.outs))
        fill(self.decs, [[d.street.title(), f"{d.pot:g}", f"{d.to_call:g}", "" if d.needed is None else pct(d.needed), pct(d.equity),
                          "" if d.ev_call is None else f"{d.ev_call:+.2f}", d.action.title(), d.suggestion.title(), d.rating.title()] for d in self.rep],
             {(i, 8): RATING[d.rating] for i, d in enumerate(self.rep) if d.rating})
        fit_height(self.streets); fit_height(self.decs)
        self.why.setText("" if self.rep or not a else "No bets are stored for this hand. Import the game's log or add a decision to see pot odds and EV.")
        if self.rep:
            self.decs.selectRow(0); self._explain()

    def _explain(self) -> None:
        i = self.decs.currentRow()
        if 0 <= i < len(self.rep):
            self.why.setText(self.rep[i].explanation + " EV assumes no further betting." + self.src)

    def _again(self) -> None:
        text = self.range.currentText().strip()
        try:
            parse_range(text)
        except ValueError as e:
            QMessageBox.warning(self, "Range", f"{e}.\n\nExamples: random, top 20%, or 22+, ATs+, KQo")
            return
        self._db.set_assumptions(self.current, self.opp.value(), text)
        self._queue()

    def _queue(self) -> None:
        self.show_hand()
        self._an.enqueue(self.current)

    def _add(self) -> None:
        r = self._db.hand(self.current)
        d = DecisionDialog(self, len(r.hand.board), r.opponents)
        if d.exec():
            old = self._db.decisions(self.current)
            self._db.set_decisions(self.current, sorted([*old, d.value()], key=lambda x: STREETS.index(x.street)))
            self._queue()

    def _remove_decision(self) -> None:
        i, old = self.decs.currentRow(), self._db.decisions(self.current)
        if 0 <= i < len(old):
            self._db.set_decisions(self.current, old[:i] + old[i + 1:])
            self._queue()

    def _save_notes(self) -> None:
        self._db.set_notes(self.current, self.notes.toPlainText())

    def _correct(self) -> None:
        if self._rec.hand_in_progress:
            QMessageBox.information(self, "Correct cards", "Cards can be corrected when no recorded table has a hand in progress. "
                                    "After you stop recording, that takes 10 minutes.")
            return
        r = self._db.hand(self.current)
        d = QDialog(self); d.setWindowTitle("Correct cards")
        f = QFormLayout(d)
        hole, board = QLineEdit(cards_text(r.hand.hole)), QLineEdit(cards_text(r.hand.board))
        shown = QLineEdit(", ".join(cards_text(p) for p in r.hand.shown))
        f.addRow(label("Write cards as As Kd Th 2c (s spades, h hearts, d diamonds, c clubs).", "hint"))
        f.addRow("Your cards", hole); f.addRow("Board", board); f.addRow("Shown by opponents, comma between players", shown)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(d.accept); bb.rejected.connect(d.reject); f.addRow(bb)
        if d.exec():
            try:
                self._db.correct_cards(self.current, cards_from(hole.text()), cards_from(board.text()),
                                       tuple(cards_from(p) for p in shown.text().split(",") if p.strip()))
            except ValueError as e:
                QMessageBox.warning(self, "Correct cards", str(e))
                return
            self._an.enqueue(self.current)
            self.reload()

    def _delete(self) -> None:
        if QMessageBox.question(self, "Delete hand", "Delete this hand and its analysis? This cannot be undone.") == QMessageBox.StandardButton.Yes:
            self._db.delete_hand(self.current)
            self.reload()

    def _import(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Poker Now log", "", "Poker Now log (*.csv)")
        if path:
            self.import_file(path)

    def import_file(self, path: str, hero: str | None = None) -> str:
        try:
            log = read_log(path)
        except (OSError, ValueError, UnicodeDecodeError) as e:
            QMessageBox.warning(self, "Import", f"This file could not be read. {e}")
            return ""
        if not log.hands:
            QMessageBox.information(self, "Import", "The log has no finished Texas Hold'em hands with your cards. "
                                    "Download it from the browser you played in, so it includes them.")
            return ""
        if not hero and (mine := self._db.get("hero", "").lower()):
            same = [p for p, n in log.players.items() if n.lower() == mine]
            hero = same[0] if len(same) == 1 else None
        hero = hero or log.guess_hero()
        if not hero:
            names = {f"{n} ({p})": p for p, n in log.players.items()}
            pick, ok = QInputDialog.getItem(self, "Import", "Which player are you?", sorted(names), 0, False)
            if not ok:
                return ""
            hero = names[pick]
        done = import_log(self._db, log, hero)
        for h in self._db.unanalysed():
            self._an.enqueue(h)
        self.reload()
        text = (f"Imported as {log.players.get(hero, hero)}: {done['added']} new hands, {done['matched']} joined to recorded hands, "
                f"{done['duplicate']} already imported.")
        if done["updated"]:
            text += f" {done['updated']} older hands completed with player details."
        if log.unfinished:
            text += f" Skipped {log.unfinished} unfinished."
        if log.unread:
            text += f" {log.unread} lines were not understood, so some pots may be wrong."
        self.window().statusBar().showMessage(text, 20_000)
        return text

    def _export(self, kind: str) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "Export", str(Path.home() / f"pokerlab-report.{kind}"),
                                              {"html": "Web page (*.html)", "csv": "Spreadsheet (*.csv)", "json": "JSON (*.json)"}[kind])
        if path:
            try:
                {"html": export_html, "csv": export_csv, "json": export_json}[kind](self._db, path)
            except OSError as e:
                QMessageBox.warning(self, "Export", f"The file could not be saved. {e.strerror}")
                return
            self.window().statusBar().showMessage(f"Saved {path}", 10_000)


class StatsPage(QWidget):
    def __init__(self, db: Database) -> None:
        super().__init__()
        self._db = db
        v = QVBoxLayout(self); v.setContentsMargins(20, 16, 20, 16)
        v.addWidget(label("Statistics", "title"))
        self.which = QComboBox(); self.which.currentIndexChanged.connect(lambda _: self._fill())
        self.which.setMinimumWidth(260)
        v.addLayout(row(label("Table"), self.which))
        h = QHBoxLayout()
        self.grid, self.made = table(["Measure", "Value"], 0), table(["Your hand on the river", "Times"], 0)
        h.addWidget(self.grid, 3); h.addWidget(self.made, 2)
        v.addLayout(h, 1)
        v.addWidget(label("Results over a few hundred hands are mostly luck. Decision ratings are the more useful signal.", "hint"))
        self.reload()

    def reload(self) -> None:
        self._rows, self._an = self._db.hands(), self._db.analyses()
        names = ["All tables", *sorted({r.table_name for r in self._rows if r.table_name})]
        if [self.which.itemText(i) for i in range(self.which.count())] != names:
            now = self.which.currentText()
            self.which.blockSignals(True)
            self.which.clear(); self.which.addItems(names)
            self.which.setCurrentIndex(max(0, self.which.findText(now)))
            self.which.blockSignals(False)
        self._fill()

    def _fill(self) -> None:
        rows = self._rows if self.which.currentIndex() <= 0 else [r for r in self._rows if r.table_name == self.which.currentText()]
        s = summarise(rows, self._an)
        fill(self.grid, [list(x) for x in lines(s)])
        fill(self.made, [list(x) for x in s.river_hands.items()])


class PracticePage(QWidget):
    def __init__(self, db: Database) -> None:
        super().__init__()
        self._db = db
        self.right, self.total = db.get("practice", [0, 0])
        v = QVBoxLayout(self); v.setContentsMargins(0, 12, 0, 0); v.setSpacing(10)
        v.addWidget(label("Call or fold?", "section"))
        v.addWidget(label("The program deals a hand and plays it from preflop to river. Decide first, then see the maths.", "hint"))
        frame = QFrame(); f = QVBoxLayout(frame); f.setContentsMargins(0, 0, 0, 0); f.setSpacing(12)
        self.hole, self.board, self.text = CardStrip(2, 110), CardStrip(5, 110), label("")
        f.addLayout(row(self.hole, self.board)); f.addWidget(self.text)
        self.call, self.fold = button("Call", lambda: self.answer("call"), True), button("Fold", lambda: self.answer("fold"))
        self.next, self.new = button("Next street", self.next_street), button("New hand", self.deal)
        f.addLayout(row(self.call, self.fold, self.next, self.new))
        self.result, self.score = label(""), label("", "hint")
        f.addWidget(self.result); f.addWidget(self.score)
        self.meter = StrengthPanel(); f.addWidget(self.meter)
        v.addWidget(frame); v.addStretch()
        self.deal()

    def deal(self) -> None:
        self.spots, self.at = drill.deal_hand(), 0
        self.meter.clear()
        self._spot()

    def next_street(self) -> None:
        if self.at < len(self.spots) - 1:
            self.at += 1
            self._spot()

    def _spot(self) -> None:
        self.spot = s = self.spots[self.at]
        self.hole.set_cards(s.hole); self.board.set_cards(s.board)
        self.text.setText(f"The pot is {s.pot}, including your opponent's bet of {s.to_call}. It costs {s.to_call} to call. Assume they hold: {s.villain_range}.")
        self.result.setText("")
        self.meter.set_practice(s.hole, s.board, None)
        self.meter.eq_text.setText("Shown after you answer.")
        self._state(False)

    def _state(self, answered: bool) -> None:
        self.call.setEnabled(not answered); self.fold.setEnabled(not answered); self.next.setEnabled(answered and self.at < len(self.spots) - 1)
        self.score.setText(f"Score: {self.right} of {self.total} ({self.right / self.total:.0%})" if self.total else "")

    def answer(self, choice: str) -> None:
        a = drill.check(self.spot, choice)
        e = a.equity
        self.meter.set_practice(self.spot.hole, self.spot.board, EquityInfo(e.equity, e.win, e.tie, f"1 opponent holding: {self.spot.villain_range}"))
        self.total += 1; self.right += a.correct
        self._db.set("practice", [self.right, self.total])
        self.result.setText(f"{'Correct' if a.correct else 'Not this time'}: {a.best} is better. You need {a.needed:.1%} equity and have "
                            f"{a.equity.equity:.1%}, so calling is worth {a.ev:+.1f} on average.")
        self.result.setStyleSheet(f"font-weight:600; color:{RATING['good' if a.correct else 'bad']}")
        self._state(True)
