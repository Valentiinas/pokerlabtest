"""Turns per-frame card readings into hands, separately for each table.

Rules
-----
* A reading only counts after `confirm_frames` identical frames in a row, so
  dealing animations and one-off misreads are ignored.
* A hand is complete only when a *new* deal is confirmed, or when the table has
  shown nothing for `idle_timeout` seconds. Cards merely disappearing is not
  enough: the player may have folded while others play on, or another window may
  be covering the table.
* Closing the window or stopping the recorder does not complete a hand either.
  It is suspended, and released only after the same timeout.
* Analysis code accepts both live `ActiveHand` objects and finished
  `CompletedHand` objects: a hand does not have to be complete to be analysed.
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field

from .betting import BetTracker, HandRecord
from .cards import BOARD_STREETS, Card, Street


@dataclass(frozen=True)
class TableReading:
    """What recognition saw in one frame."""
    hole: tuple[Card, ...] = ()
    board: tuple[Card, ...] = ()
    reliable: bool = True


@dataclass
class ActiveHand:
    """A hand still being played. Holds cards only, never any analysis."""
    table_id: str
    started_at: float
    hole: tuple[Card, ...]
    board: tuple[Card, ...] = ()
    hand_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    streets_seen: dict[Street, float] = field(default_factory=dict)
    shown: tuple[tuple[Card, Card], ...] = ()       # opponents' cards seen at showdown
    bets: BetTracker = field(default_factory=BetTracker, repr=False)

    @property
    def street(self) -> Street:
        return BOARD_STREETS[len(self.board)]


@dataclass(frozen=True)
class CompletedHand:
    hand_id: str
    table_id: str
    hole: tuple[Card, ...]
    board: tuple[Card, ...]
    started_at: float
    ended_at: float
    end_reason: str
    shown: tuple[tuple[Card, Card], ...] = ()
    record: HandRecord | None = field(default=None, compare=False, repr=False)      # betting read from the screen


def finish(hand: ActiveHand, ended_at: float, reason: str) -> CompletedHand:
    return CompletedHand(hand.hand_id, hand.table_id, hand.hole, hand.board, hand.started_at, ended_at, reason, hand.shown,
                         hand.bets.record())


def require_completed(hand: ActiveHand | CompletedHand) -> ActiveHand | CompletedHand:
    """Deprecated compatibility shim.

    Analysis accepts live and finished hands alike, so this no longer requires
    a completed hand. New code can just pass the hand to the entry point.
    """
    if not isinstance(hand, (ActiveHand, CompletedHand)):
        raise TypeError("Expected an ActiveHand or a CompletedHand")
    return hand


class HandTracker:
    """Tracks one table. Create one instance per table; nothing is shared."""

    def __init__(self, table_id: str, confirm_frames: int = 3,
                 idle_timeout: float = 600.0, clock=time.time, resume: ActiveHand | None = None) -> None:
        self.table_id = table_id
        self.confirm_frames = confirm_frames
        self.idle_timeout = idle_timeout
        self._clock = clock
        self._pending: TableReading | None = None
        self._count = 0
        self._last_cards_at = clock()
        self._hole_gone = False
        self.active: ActiveHand | None = resume

    @property
    def street(self) -> Street:
        return self.active.street if self.active else Street.WAITING

    def update(self, reading: TableReading | None) -> CompletedHand | None:
        """Feed one frame. Returns a hand at the moment it is known to be over."""
        now = self._clock()
        if reading is None or not reading.reliable:
            # Unreadable frame. Cards may be in play, so it also defers the timeout.
            self._pending, self._count = None, 0
            self._last_cards_at = now
            return None
        if reading.hole or reading.board:
            self._last_cards_at = now
        elif self.active and now - self._last_cards_at >= self.idle_timeout:
            return self._finish("idle", now)

        if reading == self._pending:
            self._count += 1
        else:
            self._pending, self._count = reading, 1
        if self._count != self.confirm_frames:
            return None
        return self._apply(reading, now)

    def suspend(self) -> ActiveHand | None:
        """Recording stopped. The unfinished hand is handed back for live analysis or resumption."""
        hand, self.active = self.active, None
        return hand

    def _apply(self, r: TableReading, now: float) -> CompletedHand | None:
        if len(r.board) not in BOARD_STREETS:
            return None                       # flop still being dealt
        if not r.hole:
            if self.active and not self._hole_gone and (r.board or not self.active.board):
                self.active.bets.hero_folded()
            self._hole_gone = True
        elif self.active and set(r.hole) == set(self.active.hole):
            self._hole_gone = False
        if len(r.hole) == 2 and self._is_correction(r):
            self.active.hole = r.hole
            return None
        if len(r.hole) == 2 and self._is_new_deal(r):
            done = self._finish("new_deal", now) if self.active else None
            self.active = ActiveHand(self.table_id, now, r.hole, r.board)
            self.active.streets_seen[self.active.street] = now
            self._hole_gone = False
            return done
        hand = self.active
        if hand and len(r.board) > len(hand.board) and set(hand.board) <= set(r.board):
            hand.board = r.board
            hand.streets_seen.setdefault(hand.street, now)
        return None

    def _is_correction(self, r: TableReading) -> bool:
        """Before the flop, one changed hole card with no gap in between is a fixed misread."""
        h = self.active
        return bool(h and not h.board and not r.board and not self._hole_gone
                    and len(set(r.hole) & set(h.hole)) == 1)

    def _is_new_deal(self, r: TableReading) -> bool:
        if self.active is None:
            return True
        if set(r.hole) == set(self.active.hole):
            return False
        # Different hole cards on the same board means a misread, not a new deal.
        # Two boards sharing a few cards by chance is normal, sharing three is not.
        return len(set(r.board) & set(self.active.board)) < 3

    def _finish(self, reason: str, now: float) -> CompletedHand:
        h = self.active
        assert h is not None
        self.active = None
        return finish(h, now, reason)
