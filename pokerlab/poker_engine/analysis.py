"""Analysis of a hand, whether it is still being played or already finished."""
from __future__ import annotations

from dataclasses import asdict, dataclass

from ..core.cards import Card
from ..core.tracker import ActiveHand, CompletedHand
from .equity import Equity, equity
from .evaluator import describe
from .odds import call_ev, outs, pot_odds
from .ranges import hand_class, percentile

STREETS = ("preflop", "flop", "turn", "river")
CARDS_ON = {"preflop": 0, "flop": 3, "turn": 4, "river": 5}


@dataclass(frozen=True)
class Decision:
    """One of your choices. `pot` includes the bet you face; `to_call` is 0 if there is none."""
    street: str
    pot: float
    to_call: float
    action: str = ""                # fold, check, call, bet, raise, or "" if unknown
    opponents: int = 1
    at: int | None = None           # index in the hand's action list, if it has one

    def __post_init__(self) -> None:
        if self.street not in STREETS:
            raise ValueError(f"Unknown street: {self.street}")
        if self.pot < 0 or self.to_call < 0:
            raise ValueError("Amounts cannot be negative")
        if self.action not in ("", "fold", "check", "call", "bet", "raise"):
            raise ValueError(f"Unknown action: {self.action}")
        if not 1 <= self.opponents <= 9:
            raise ValueError("Between 1 and 9 opponents are supported")


@dataclass(frozen=True)
class StreetReport:
    street: str
    board: str
    strength: str
    equity: float
    margin: float
    method: str
    outs: dict[str, str]
    outs_count: int
    outs_next: float
    outs_river: float
    equity_vs_shown: float | None
    win: float | None = None        # missing in analyses saved by version 0.9
    tie: float | None = None


@dataclass(frozen=True)
class DecisionReport:
    street: str
    pot: float
    to_call: float
    action: str
    opponents: int
    equity: float
    needed: float | None            # pot odds
    ev_call: float | None
    suggestion: str
    rating: str                     # good, close, bad, or "" if the action is unknown
    explanation: str


@dataclass(frozen=True)
class Analysis:
    hole_class: str
    hole_top: float                 # e.g. 0.05 = among the best 5% of starting hands
    opponents: int
    villain_range: str
    streets: tuple[StreetReport, ...]
    decisions: tuple[DecisionReport, ...]

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Analysis":
        return cls(**{**d, "streets": tuple(StreetReport(**s) for s in d["streets"]),
                      "decisions": tuple(DecisionReport(**x) for x in d["decisions"])})


def judge(eq: Equity, pot: float, to_call: float, action: str, opponents: int) -> tuple[str, str, str]:
    """(suggestion, rating, explanation).

    Fold or call follows from pot odds. When to raise is a rule of thumb: equity at least
    1.3 times a fair share of the pot among everyone in it.
    """
    e, fair = eq.equity, 1 / (opponents + 1)
    strong = e >= min(1.3 * fair, .9)
    if to_call <= 0:
        s = "BET" if strong else "CHECK"
        why = (f"{e:.1%} equity is {'well above' if strong else 'not clearly above'} a fair share of {fair:.1%} "
               f"with {opponents + 1} players.")
        return s, "bad" if action == "fold" else "", why + (" Folding was unnecessary: checking was free." if action == "fold" else "")
    need, ev = pot_odds(pot, to_call), call_ev(e, pot, to_call)
    close = abs(e - need) <= max(eq.margin, .02)
    s = "RAISE" if strong and e > need else "CALL" if ev > 0 else "FOLD"
    why = (f"Calling {to_call:g} to win {pot:g} needs {need:.1%} equity. You had {e:.1%}, "
           f"so a call is worth {ev:+.2f} on average.")
    if not action:
        rating = ""
    elif close:
        rating = "close"
    elif action == "raise":
        rating = "good" if strong else "close"          # bluffs cannot be judged by equity alone
        if not strong:
            why += " A raise here relies on making opponents fold, which this analysis does not measure."
    else:
        rating = "good" if (action == "fold") == (ev < 0) else "bad"
    return s, rating, why


def analyze(hand: ActiveHand | CompletedHand, opponents: int = 1, villain_range: str = "random",
            decisions: tuple[Decision, ...] | list[Decision] = (), iterations: int = 100_000,
            seed: int | None = None) -> Analysis:
    if len(hand.hole) != 2:
        raise ValueError("The hand has no hole cards to analyse")

    def boards(n): return hand.board[:n]

    def eq(n, opp): return equity(hand.hole, boards(n), (villain_range,) * opp, iterations, seed)
    cache: dict[tuple[int, int], Equity] = {}

    def cached(n, opp):
        if (n, opp) not in cache:
            cache[n, opp] = eq(n, opp)
        return cache[n, opp]
    known = set(hand.hole) | set(hand.board)
    shown = [p for p in hand.shown if not set(p) & known]
    streets = []
    for name in STREETS:
        n = CARDS_ON[name]
        if n > len(hand.board):
            break
        e = cached(n, opponents)
        o = outs(hand.hole, boards(n)) if n in (3, 4) else None
        vs = equity(hand.hole, boards(n), tuple(_text(p) for p in shown), iterations, seed).equity if shown else None
        streets.append(StreetReport(
            name, " ".join(map(str, boards(n))), describe([*hand.hole, *boards(n)]), e.equity, e.margin, e.method,
            {k: " ".join(map(str, v)) for k, v in o.improving.items()} if o else {}, o.count if o else 0,
            o.next_card if o else 0.0, o.by_river(5 - n) if o else 0.0, vs, e.win, e.tie))
    reports = []
    for d in decisions:
        n = CARDS_ON[d.street]
        if n > len(hand.board):
            continue
        e = cached(n, d.opponents)
        s, rating, why = judge(e, d.pot, d.to_call, d.action, d.opponents)
        reports.append(DecisionReport(d.street, d.pot, d.to_call, d.action, d.opponents, e.equity,
                                      pot_odds(d.pot, d.to_call) if d.to_call > 0 else None,
                                      call_ev(e.equity, d.pot, d.to_call) if d.to_call > 0 else None, s, rating, why))
    cls = hand_class(*hand.hole)
    return Analysis(cls, percentile(cls), opponents, villain_range, tuple(streets), tuple(reports))


def _text(pair: tuple[Card, Card]) -> str:
    return f"{pair[0]}{pair[1]}"
