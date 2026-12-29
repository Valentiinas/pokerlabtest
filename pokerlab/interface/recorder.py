"""Background threads: one records tables, one analyses finished hands, one analyses live hands."""
from __future__ import annotations

import logging
import queue
import time
from dataclasses import dataclass

from PySide6.QtCore import QThread, Signal

from ..core.cards import Card
from ..core.tracker import ActiveHand
from ..database.store import Database
from ..poker_engine.analysis import analyze
from ..recognition.ocr import TextReader
from ..recognition.profiles import Profile
from ..recognition.recognizer import Recognizer
from ..recognition.table_text import TableInfo
from ..recognition.tables import TableManager

log = logging.getLogger("pokerlab")


@dataclass(frozen=True)
class TableStatus:
    """What the live page shows for one table: only what is visible on it, never analysis."""
    table_id: str
    title: str
    status: str
    street: str
    hole: tuple[Card, ...]
    board: tuple[Card, ...]
    confidence: float | None
    problem: str
    hands: int
    info: TableInfo | None = None


class Recorder(QThread):
    tables = Signal(list)               # list[TableStatus]
    hand_saved = Signal(str)            # hand id, only ever a completed hand
    message = Signal(str)

    def __init__(self, db: Database, source, interval: float | None = None, recognizer: Recognizer | None = None,
                 clock=time.time, parent=None, text: TextReader | None = None) -> None:
        """`source` offers list_windows(text), capture(handle) and exists(handle)."""
        super().__init__(parent)
        self._db, self._src, self._clock = db, source, clock
        self._rec, self._text = recognizer, text
        self._read = db.get("read_text", True)
        self._interval = interval or db.get("interval", .5)
        self._jobs: queue.Queue = queue.Queue()
        self._quit = False
        self._mgr: TableManager | None = None
        self._saved: dict[str, tuple] = {}
        self._counts: dict[str, int] = {}
        self._follow: tuple[str, ...] = ()
        self._ignored: set[str] = set()
        self._busy = True               # until saved unfinished hands have been checked

    # called from the interface thread
    def follow(self, texts: list[str], profile: Profile) -> None: self._jobs.put(("follow", tuple(texts), profile))
    def add(self, handle: int, title: str, profile: Profile) -> None: self._jobs.put(("add", handle, title, profile))
    def remove(self, table_id: str) -> None: self._jobs.put(("remove", table_id))
    def configure(self, interval: float, hero: str, read_text: bool) -> None: self._jobs.put(("configure", interval, hero, read_text))

    def recognizer(self) -> Recognizer:
        """For checking a layout from the settings page."""
        if self._rec is None:
            self._rec = Recognizer()
        return self._rec

    def stop_all(self) -> None: self._jobs.put(("stop",))

    @property
    def hand_in_progress(self) -> bool:
        return self._busy

    def shutdown(self) -> None:
        self._quit = True
        self._jobs.put(("wake",))
        self.wait(10_000)

    def run(self) -> None:
        try:
            self._mgr = TableManager(self.recognizer(), clock=self._clock, hero_name=self._db.get("hero", ""))
            self._text_on()
            for hand, title, seen in self._db.load_active():
                self._mgr.restore(hand, title, seen)
        except Exception as e:
            log.exception("Recorder could not start")
            self.message.emit(f"Card recognition could not start: {e}")
            return
        while not self._quit:
            t = time.monotonic()
            try:
                self._step()
            except Exception as e:
                log.exception("Recorder step failed")
                self.message.emit(f"Recording problem: {e}")
            try:
                self._handle(self._jobs.get(timeout=max(.01, self._interval - (time.monotonic() - t))))
                while True:
                    self._handle(self._jobs.get_nowait())
            except queue.Empty:
                pass
        for tid in list(self._mgr.sessions):
            self._remember(tid, force=True)

    def _text_on(self) -> None:
        if self._read and self._text is None:
            try:
                self._text = TextReader()
            except Exception as e:                  # cards still work without text
                log.exception("Text reading could not start")
                self.message.emit(f"Names and bets cannot be read: {e}")
                self._read = False
        self._mgr._text = self._text if self._read else None

    def _handle(self, job) -> None:
        m = self._mgr
        if job[0] == "configure":
            self._interval, m.hero_name, self._read = job[1:]
            self._text_on()
        if job[0] == "follow":
            self._follow, self._profile = job[1], job[2]
            self._ignored.clear()
            for s in m.sessions.values():           # recalibrate tables already open
                s.profile, s._frame = job[2], None
        elif job[0] == "add" and str(job[1]) not in m.sessions:
            self._ignored.discard(str(job[1]))
            m.open(str(job[1]), job[3], job[2])
        elif job[0] == "remove" and job[1] in m.sessions:
            self._ignored.add(job[1])
            self._close(job[1])
        elif job[0] == "stop":
            self._follow = ()
            for tid in list(m.sessions):
                self._close(tid)

    def _close(self, tid: str) -> None:
        self._remember(tid, force=True)
        self._mgr.close(tid)
        self._saved.pop(tid, None)

    def _step(self) -> None:
        m = self._mgr
        for text in self._follow:
            for w in self._src.list_windows(text):
                tid = str(w.handle)
                if tid not in m.sessions and tid not in self._ignored and not w.title.startswith("PokerLab"):
                    m.open(tid, self._profile, w.title)
        out = []
        for tid in list(m.sessions):
            if not self._src.exists(int(tid)):
                self._close(tid)
                continue
            try:
                frame = self._src.capture(int(tid))
            except Exception:
                log.exception("Capture failed for %s", tid)
                frame = None
            s = m.sessions[tid]
            done = m.process(tid, frame)
            if done:
                self._store(done, s.title)
            self._remember(tid)
            out.append(self._status(s, frame is not None))
        m.read_text()
        for hand, title in m.release_held():
            self._store(hand, title)
        self._busy = m.hand_in_progress
        self.tables.emit(out)

    def _store(self, hand, title) -> None:
        opp = min(9, max(1, len(hand.shown)))
        self._db.save_hand(hand, title, opponents=opp, villain_range=self._db.get("default_range", "random"))
        self._counts[hand.table_id] = self._counts.get(hand.table_id, 0) + 1
        self.hand_saved.emit(hand.hand_id)

    def _remember(self, tid: str, force: bool = False) -> None:
        """Keep the unfinished hand on disk, so a crash loses nothing."""
        s = self._mgr.sessions[tid]
        a, now = s.tracker.active, self._clock()
        if not a:
            return
        state, (old, at) = (a.hand_id, a.hole, a.board, a.shown), self._saved.get(tid, (None, 0))
        if force or state != old or now - at > 15:
            self._db.save_active(a, s.title, now)
            self._saved[tid] = (state, now)

    def _status(self, s, captured: bool) -> TableStatus:
        a, r = s.tracker.active, s.last
        if s.error:
            status, problem = "Error", s.error
        elif not captured:
            status, problem = "Paused", "Window minimized or not drawable"
        elif r and r.problems:
            status, problem = "Checking", "; ".join(r.problems)
        elif a:
            status, problem = "Hand in progress", ""
        else:
            status, problem = "Waiting for cards", ""
        seen = r and (r.hole or r.board)
        return TableStatus(s.table_id, s.title, status, a.street.value if a else "", a.hole if a else (),
                           a.board if a else (), r.confidence if seen else None, problem, self._counts.get(s.table_id, 0), s.info if captured else None)


class Analyst(QThread):
    """Analyses every completed hand that has no analysis yet."""
    analysed = Signal(str)
    failed = Signal(str, str)

    def __init__(self, db: Database, iterations: int = 100_000, parent=None) -> None:
        super().__init__(parent)
        self._db, self._n = db, iterations
        self._q: queue.Queue = queue.Queue()

    def enqueue(self, hand_id: str) -> None: self._q.put(hand_id)

    def shutdown(self) -> None:
        self._quit = True
        self._q.put(None)
        self.wait(10_000)

    _quit = False

    def run(self) -> None:
        for hid in self._db.unanalysed():
            self._q.put(hid)
        while not self._quit:
            hid = self._q.get()
            if hid is None:
                break
            row = self._db.hand(hid)
            if not row or self._db.analysis(hid):
                continue
            try:
                a = analyze(row.hand, row.opponents, row.villain_range, self._db.decisions(hid), self._n)
                now = self._db.hand(hid)
                if now and (now.hand, now.opponents, now.villain_range) == (row.hand, row.opponents, row.villain_range):
                    self._db.save_analysis(hid, a)
                    self.analysed.emit(hid)
                else:
                    self._q.put(hid)            # edited meanwhile
            except Exception as e:
                log.exception("Analysis failed")
                self.failed.emit(hid, str(e))


class LiveAnalyst(QThread):
    """Analyses snapshots of a hand that is still being played, off the interface thread."""
    analysed = Signal(object, object)       # token, Analysis
    failed = Signal(object, str)            # token, error

    def __init__(self, iterations: int = 20_000, parent=None) -> None:
        super().__init__(parent)
        self._n = iterations
        self._q: queue.Queue = queue.Queue()
        self._quit = False

    def enqueue(self, token, hand: ActiveHand, opponents: int, villain_range: str) -> None:
        self._q.put((token, hand, opponents, villain_range))

    def shutdown(self) -> None:
        self._quit = True
        self._q.put(None)
        self.wait(10_000)

    def run(self) -> None:
        while not self._quit:
            item = self._q.get()
            if item is None:
                break
            token, hand, opponents, villain_range = item
            try:
                a = analyze(hand, opponents, villain_range, iterations=self._n)
            except Exception as e:
                log.exception("Live analysis failed")
                self.failed.emit(token, str(e))
            else:
                self.analysed.emit(token, a)
