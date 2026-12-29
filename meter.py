"""The hand strength meter and the panel that keeps strength, equity and hand rank apart.

Finished hands, live hands still being played, and hands dealt by Practice are
all shown here.
"""
from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import QEasingCurve, QRectF, QSize, Qt, QTimer, QVariantAnimation
from PySide6.QtGui import QColor, QFont, QLinearGradient, QPainter, QPainterPath
from PySide6.QtWidgets import QButtonGroup, QFrame, QGridLayout, QHBoxLayout, QPushButton, QSizePolicy, QVBoxLayout, QWidget

from ..core.cards import Card
from ..core.tracker import ActiveHand, CompletedHand
from ..poker_engine.analysis import CARDS_ON, STREETS, Analysis
from ..poker_engine.strength import BANDS, HAND_RANKS, band, hand_strength
from .widgets import CardStrip, label

STEP_MS = 1300


def percent(v: float) -> str:
    """Whole percent. Only a true 100% reads as 100%."""
    return f"{round(v * 100) if v >= 1 else min(99, round(v * 100))}%"


class StrengthBar(QWidget):
    """Horizontal bar with an animated fill. `target` is the true value, `shown` the animated one."""

    def __init__(self) -> None:
        super().__init__()
        self.target: float | None = None
        self.shown = 0.0
        self.setMinimumSize(220, 58)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._a = QVariantAnimation(self)
        self._a.setDuration(650)
        self._a.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._a.valueChanged.connect(self._tick)

    def sizeHint(self) -> QSize: return QSize(460, 58)

    def set_value(self, v: float | None, animate: bool = True) -> None:
        if v is not None and not 0 <= v <= 1:
            raise ValueError("Strength must be between 0 and 1")
        self.target = v
        self.setAccessibleName("Hand strength: none" if v is None else f"Hand strength {percent(v)}, {band(v)[0]}")
        self._a.stop()
        if animate and self.isVisible():
            self._a.setStartValue(float(self.shown)); self._a.setEndValue(float(v or 0)); self._a.start()
        else:
            self._tick(v or 0.0)

    def _tick(self, v) -> None:
        self.shown = float(v)
        self.update()

    def color(self) -> QColor:
        return QColor(band(min(max(self.shown, 0), 1))[1])

    def paintEvent(self, _) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        num = 132                                       # room for the large number
        bar = QRectF(1, 6, self.width() - num - 2, 28)
        path = QPainterPath(); path.addRoundedRect(bar, 14, 14)
        p.fillPath(path, QColor("#0d1311"))
        p.save()
        p.setClipPath(path)
        lo = 0.0
        for limit, _, c in BANDS:                       # faint scale behind the fill
            tint = QColor(c); tint.setAlpha(45)
            hi = min(limit, 1)
            p.fillRect(QRectF(bar.x() + bar.width() * lo, bar.y(), bar.width() * (hi - lo), bar.height()), tint)
            lo = hi
        if self.target is not None or self.shown > .001:
            fill, c = QRectF(bar.x(), bar.y(), bar.width() * self.shown, bar.height()), self.color()
            g = QLinearGradient(0, bar.top(), 0, bar.bottom())
            g.setColorAt(0, c.lighter(125)); g.setColorAt(.5, c); g.setColorAt(1, c.darker(125))
            p.fillRect(fill, g)
        p.setPen(QColor(0, 0, 0, 120))
        for limit, *_ in BANDS[:-1]:
            x = bar.x() + bar.width() * limit
            p.drawLine(int(x), int(bar.top()), int(x), int(bar.bottom()))
        p.restore()
        p.setPen(QColor("#40524a")); p.drawPath(path)
        f = QFont(self.font()); f.setPixelSize(11); p.setFont(f); p.setPen(QColor("#a3b3ab"))
        for limit in (0, *(b[0] for b in BANDS[:-1]), 1):
            x = bar.x() + bar.width() * limit
            r = QRectF(x - 20, bar.bottom() + 4, 40, 16)
            al = Qt.AlignmentFlag.AlignLeft if limit == 0 else Qt.AlignmentFlag.AlignRight if limit == 1 else Qt.AlignmentFlag.AlignHCenter
            if limit == 0: r.moveLeft(bar.left() + 2)
            if limit == 1: r.moveRight(bar.right())
            p.drawText(r, al, f"{limit:.0%}")
        f.setPixelSize(38); f.setBold(True); p.setFont(f)
        p.setPen(self.color() if self.target is not None else QColor("#71827a"))
        p.drawText(QRectF(self.width() - num, 0, num - 2, 42), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                   "-" if self.target is None else percent(self.shown))


@dataclass(frozen=True)
class EquityInfo:
    equity: float
    win: float | None
    tie: float | None
    against: str


class StrengthPanel(QFrame):
    """A: hand strength. B: equity. C: hand rank. Three separate readings of one street."""

    def __init__(self, card_height: int = 0) -> None:
        super().__init__()
        self.setObjectName("meter")
        self.setStyleSheet("#meter { background: #1c2622; border: 1px solid #31403a; border-radius: 8px; } "
                           "#meter QPushButton:checked { background: #2f7d57; color: #ffffff; }")
        v = QVBoxLayout(self); v.setContentsMargins(16, 12, 16, 12); v.setSpacing(6)
        self.hand: tuple[tuple[Card, ...], tuple[Card, ...]] | None = None
        self.street = ""
        self._equity: dict[str, EquityInfo] = {}
        self.head = label("", "section"); self.head.setWordWrap(False)
        top = QHBoxLayout(); top.addWidget(self.head); top.addStretch()
        self.buttons: dict[str, QPushButton] = {}
        group = QButtonGroup(self)
        for s in STREETS:
            b = QPushButton(s.title()); b.setCheckable(True)
            b.clicked.connect(lambda _=False, s=s: (self.timer.stop(), self.show_street(s)))
            group.addButton(b); top.addWidget(b); self.buttons[s] = b
        self.again = QPushButton("Replay"); self.again.clicked.connect(lambda: self.replay()); top.addWidget(self.again)
        v.addLayout(top)
        self.hole = self.board = None
        if card_height:
            self.hole, self.board = CardStrip(2, card_height), CardStrip(5, card_height)
            h = QHBoxLayout(); h.addWidget(self.hole); h.addWidget(self.board); h.addStretch(); v.addLayout(h)
        v.addWidget(label("HAND STRENGTH", "hint"))
        self.bar = StrengthBar(); v.addWidget(self.bar)
        self.band = label(""); self.why = label("", "hint")
        v.addWidget(self.band); v.addWidget(self.why)
        g = QGridLayout(); g.setHorizontalSpacing(28); g.setContentsMargins(0, 6, 0, 0)
        g.addWidget(label("EQUITY", "hint"), 0, 0); g.addWidget(label("HAND RANK", "hint"), 0, 1)
        self.eq, self.rank = label(""), label("")
        for w in (self.eq, self.rank):
            w.setWordWrap(False)
            w.setStyleSheet("font-size: 17pt; font-weight: 600;")
        self.eq_text, self.rank_text = label("", "hint"), label("", "hint")
        g.addWidget(self.eq, 1, 0); g.addWidget(self.rank, 1, 1)
        g.addWidget(self.eq_text, 2, 0, Qt.AlignmentFlag.AlignTop); g.addWidget(self.rank_text, 2, 1, Qt.AlignmentFlag.AlignTop)
        g.setColumnStretch(0, 1); g.setColumnStretch(1, 1)
        v.addLayout(g)
        self.timer = QTimer(self); self.timer.setInterval(STEP_MS); self.timer.timeout.connect(self._next)
        self.clear()

    # input -----------------------------------------------------------------
    def clear(self, text: str = "") -> None:
        self.timer.stop()
        self.hand, self.street, self._equity = None, "", {}
        self.head.setText(text)
        self._sync()

    def set_completed(self, hand: CompletedHand, analysis: Analysis | None, title: str = "", replay: bool = False) -> None:
        """Show a finished hand."""
        self.set_hand(hand, analysis, title, replay)

    def set_hand(self, hand: ActiveHand | CompletedHand, analysis: Analysis | None = None, title: str = "",
                 replay: bool = False) -> None:
        """Show a hand, finished or still being played.

        Live hands are welcome too: call again as new cards are dealt and the
        panel follows the latest street.
        """
        eq = {s.street: EquityInfo(s.equity, s.win, s.tie, f"{analysis.opponents} opponent{'s' * (analysis.opponents > 1)} "
                                   f"holding: {analysis.villain_range}") for s in analysis.streets} if analysis else {}
        same = self.hand == (hand.hole, hand.board)
        self.hand, self._equity = (hand.hole, hand.board), eq
        self.head.setText(title)
        if same and self.street:                    # only the analysis changed: keep the place
            self.show_street(self.street)
        elif replay:
            self.replay()
        else:
            self.timer.stop(); self.show_street(self._last())

    def set_practice(self, hole, board, equity: EquityInfo | None) -> None:
        """Show a hand dealt by the program. Equity stays hidden until it is passed in."""
        for w in (*self.buttons.values(), self.again, self.head):
            w.hide()
        self.hand = (tuple(hole), tuple(board))
        self._equity = {self._last(): equity} if equity else {}
        self.show_street(self._last())

    # streets ---------------------------------------------------------------
    def _last(self) -> str:
        return next(s for s in reversed(STREETS) if CARDS_ON[s] <= len(self.hand[1]))

    def replay(self) -> None:
        if self.hand:
            self.show_street("preflop"); self.timer.start()

    def _next(self) -> None:
        i = STREETS.index(self.street)
        if self.street == self._last():
            self.timer.stop()
        else:
            self.show_street(STREETS[i + 1])

    def show_street(self, street: str) -> None:
        if self.hand and CARDS_ON[street] <= len(self.hand[1]):
            self.street = street
            self._sync()

    def _sync(self) -> None:
        have = self.hand is not None
        for s, b in self.buttons.items():
            b.setEnabled(have and CARDS_ON[s] <= len(self.hand[1]))
            b.setChecked(s == self.street)
        self.again.setEnabled(have and len(self.hand[1]) > 0)
        hole, board = (self.hand[0], self.hand[1][:CARDS_ON[self.street]]) if have else ((), ())
        if self.hole:
            self.hole.set_cards(hole); self.board.set_cards(board)
        if not have:
            self.bar.set_value(None)
            for w in (self.band, self.why, self.eq_text, self.rank_text):
                w.setText("")
            self.eq.setText("-"); self.rank.setText("-")
            return
        s = hand_strength(hole, board)
        name, color = band(s.value)
        self.bar.set_value(s.value)
        self.band.setText(name); self.band.setStyleSheet(f"font-size: 12pt; font-weight: 600; color: {color};")
        self.why.setText(s.text)
        self.rank.setText(s.rank); self.rank_text.setText(f"{s.detail}. Rank {HAND_RANKS.index(s.rank) + 1} of 10.")
        e = self._equity.get(self.street)
        self.eq.setText(f"{e.equity:.1%}" if e else "-")
        if e:
            parts = f"Win {e.win:.1%}, tie {e.tie:.1%}. " if e.win is not None else ""
            self.eq_text.setText(f"{parts}Share of the pot you win on average, ties split, against {e.against}.")
        else:
            self.eq_text.setText("Not available yet.")
