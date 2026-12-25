"""Replay-sim state machine for Dry Run.

Candles are revealed one at a time with the future hidden. The user opens a
long or short by hand (entry at the current revealed bar's close), sets a stop
and optional target, and manages it as bars advance. Stop / target fills,
gaps, MAE/MFE and R are resolved against each newly revealed bar.

Intrabar assumption: if a single bar's range covers BOTH the stop and the
target, the stop is taken first (worst case). A bar that opens beyond the stop
or target fills at the open (gap). These are the honest, conservative choices;
they are documented so results aren't flattered.
"""
from __future__ import annotations
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Optional

from .account import Account, MarketSpec, round_to_step


@dataclass
class Candle:
    t: int        # epoch seconds, bar open time
    o: float
    h: float
    l: float
    c: float

    @property
    def day(self) -> date:
        return datetime.fromtimestamp(self.t, tz=timezone.utc).date()


@dataclass
class Position:
    side: str            # "long" or "short"
    entry: float
    stop: Optional[float]   # None = no stop set (naked entry; R is N/A)
    size: float
    target: Optional[float]
    open_index: int
    stop_moved: bool = False
    mae_price: float = field(init=False)   # worst adverse price seen
    mfe_price: float = field(init=False)   # best favorable price seen

    def __post_init__(self):
        self.mae_price = self.entry
        self.mfe_price = self.entry

    @property
    def risk_per_unit(self) -> float:
        return abs(self.entry - self.stop) if self.stop is not None else 0.0

    def pnl_at(self, price: float) -> float:
        d = price - self.entry
        return d * self.size if self.side == "long" else -d * self.size


@dataclass
class ClosedTrade:
    side: str
    entry: float
    exit: float
    stop_initial: float
    size: float
    open_time: int
    close_time: int
    pnl: float
    fees: float
    r_multiple: float
    mae_r: float
    mfe_r: float
    pct_of_best_kept: float
    stop_moved: bool
    reason: str          # "target", "stop", "manual", "gap_stop", "gap_target"
    # journal fields filled in by the UI layer
    setup_tags: list = field(default_factory=list)
    mistake_tags: list = field(default_factory=list)
    grade: Optional[str] = None
    note: str = ""


class ReplaySim:
    def __init__(self, candles: list[Candle], account: Account, spec: MarketSpec):
        if not candles:
            raise ValueError("no candles")
        self.candles = candles
        self.account = account
        self.spec = spec
        self.cursor = 0                 # index of the last revealed bar
        self.position: Optional[Position] = None
        self.trades: list[ClosedTrade] = []

    # --- view ---
    @property
    def bar(self) -> Candle:
        return self.candles[self.cursor]

    @property
    def done(self) -> bool:
        return self.cursor >= len(self.candles) - 1

    def _fee(self, price: float) -> float:
        s = self.spec
        if s.fee_per_contract:
            return s.fee_per_contract * self.position.size
        return price * self.position.size * s.taker_fee_bps / 10_000.0

    # --- order entry ---
    def open(self, side: str, stop: float, size: float,
             target: Optional[float] = None) -> Position:
        if self.position is not None:
            raise RuntimeError("already in a position")
        if self.account.breached:
            raise RuntimeError(f"account breached: {self.account.breached}")
        if side not in ("long", "short"):
            raise ValueError("side must be long or short")
        entry = self.bar.c
        if stop is not None:
            if stop <= 0:
                raise ValueError("invalid stop")
            if side == "long" and stop >= entry:
                raise ValueError("long stop must be below entry")
            if side == "short" and stop <= entry:
                raise ValueError("short stop must be above entry")
        size = round_to_step(size, self.spec.size_step)
        if size < self.spec.min_size:
            raise ValueError("size below market minimum")
        if self.account.leverage_capped(size, entry, self.spec):
            raise ValueError("size exceeds leverage cap")
        self.position = Position(side, entry, stop, size, target, self.cursor)
        return self.position

    def move_stop(self, new_stop: float) -> None:
        if self.position is None:
            raise RuntimeError("no position")
        self.position.stop = new_stop
        self.position.stop_moved = True

    def set_target(self, target: Optional[float]) -> None:
        if self.position is None:
            raise RuntimeError("no position")
        self.position.target = target

    def close_market(self) -> ClosedTrade:
        if self.position is None:
            raise RuntimeError("no position")
        return self._close(self.bar.c, "manual", self.bar)

    # --- advancing time ---
    def reveal_next(self) -> Optional[ClosedTrade]:
        """Reveal the next bar. Returns a ClosedTrade if the bar closed the
        open position via stop/target, else None."""
        if self.done:
            return None
        self.cursor += 1
        bar = self.bar
        if self.position is None:
            return None
        self._update_excursions(bar)
        return self._check_exits(bar)

    def _update_excursions(self, bar: Candle) -> None:
        p = self.position
        if p.side == "long":
            if bar.l < p.mae_price:
                p.mae_price = bar.l
            if bar.h > p.mfe_price:
                p.mfe_price = bar.h
        else:
            if bar.h > p.mae_price:
                p.mae_price = bar.h
            if bar.l < p.mfe_price:
                p.mfe_price = bar.l

    def _check_exits(self, bar: Candle) -> Optional[ClosedTrade]:
        p = self.position
        if p.side == "long":
            gap_stop = p.stop is not None and bar.o <= p.stop
            gap_target = p.target is not None and bar.o >= p.target
            hit_stop = p.stop is not None and bar.l <= p.stop
            hit_target = p.target is not None and bar.h >= p.target
        else:
            gap_stop = p.stop is not None and bar.o >= p.stop
            gap_target = p.target is not None and bar.o <= p.target
            hit_stop = p.stop is not None and bar.h >= p.stop
            hit_target = p.target is not None and bar.l <= p.target
        # gaps first: the open already jumped past a level
        if gap_stop:
            return self._close(bar.o, "gap_stop", bar)
        if gap_target:
            return self._close(bar.o, "gap_target", bar)
        # within the bar, assume the stop before the target (worst case)
        if hit_stop:
            return self._close(p.stop, "stop", bar)
        if hit_target:
            return self._close(p.target, "target", bar)
        return None

    def _close(self, exit_price: float, reason: str, bar: Candle) -> ClosedTrade:
        p = self.position
        pv = self.spec.point_value
        gross = p.pnl_at(exit_price) * pv
        fees = self._fee(p.entry) + self._fee(exit_price)
        pnl = gross - fees
        risk_unit = p.risk_per_unit
        risk_cash = risk_unit * p.size * pv if risk_unit > 0 else 0.0
        r = pnl / risk_cash if risk_cash else 0.0
        mae_r = _excursion_r(p, p.mae_price, risk_unit)    # worst adverse price -> negative
        mfe_r = _excursion_r(p, p.mfe_price, risk_unit)     # favorable -> positive
        best_cash = (abs(p.mfe_price - p.entry)) * p.size * pv
        # share of the best in-trade move actually captured, 0..1. Undefined
        # when the trade never moved in favor (best_cash ~ 0), so call it 0.
        pct_kept = max(0.0, min(1.0, gross / best_cash)) if best_cash > 1e-9 else 0.0
        trade = ClosedTrade(
            side=p.side, entry=p.entry, exit=exit_price, stop_initial=p.stop,
            size=p.size, open_time=self.candles[p.open_index].t, close_time=bar.t,
            pnl=round(pnl, 2), fees=round(fees, 2), r_multiple=round(r, 3),
            mae_r=round(mae_r, 3), mfe_r=round(mfe_r, 3),
            pct_of_best_kept=round(pct_kept, 3), stop_moved=p.stop_moved,
            reason=reason,
        )
        self.trades.append(trade)
        self.account.apply(pnl, bar.day)
        self.position = None
        return trade


def _excursion_r(p: Position, price: float, risk_unit: float) -> float:
    if risk_unit <= 0:
        return 0.0
    move = (price - p.entry) if p.side == "long" else (p.entry - price)
    return move / risk_unit


TF_SECONDS = {"30s": 30, "1m": 60, "2m": 120, "3m": 180, "5m": 300,
              "15m": 900, "30m": 1800, "1h": 3600, "4h": 14400}
TIMEFRAMES = ["30s", "1m", "2m", "3m", "5m", "15m", "30m", "1h", "4h", "D", "W", "M"]


def _bucket_key(t: int, tf: str) -> int:
    if tf in TF_SECONDS:
        return t - (t % TF_SECONDS[tf])
    from datetime import datetime as _dt, timezone as _tz, timedelta as _td
    d = _dt.fromtimestamp(t, tz=_tz.utc)
    if tf == "D":
        base = _dt(d.year, d.month, d.day, tzinfo=_tz.utc)
    elif tf == "W":
        monday = d - _td(days=d.weekday())
        base = _dt(monday.year, monday.month, monday.day, tzinfo=_tz.utc)
    elif tf == "M":
        base = _dt(d.year, d.month, 1, tzinfo=_tz.utc)
    else:
        return t
    return int(base.timestamp())


def aggregate_tf(candles: list[Candle], tf: str) -> list[Candle]:
    """Aggregate base (1-minute) candles to any timeframe, 30s through monthly.
    Sub-minute (30s) only differs from 1m when the base data is finer than 1m."""
    if not candles or tf == "1m":
        return candles
    out: list[Candle] = []
    cur: Candle | None = None
    cur_key = None
    for c in candles:
        key = _bucket_key(c.t, tf)
        if cur_key != key:
            if cur is not None:
                out.append(cur)
            cur = Candle(t=key, o=c.o, h=c.h, l=c.l, c=c.c); cur_key = key
        else:
            cur = Candle(t=cur.t, o=cur.o, h=max(cur.h, c.h), l=min(cur.l, c.l), c=c.c)
    if cur is not None:
        out.append(cur)
    return out


def aggregate(candles: list[Candle], minutes: int) -> list[Candle]:
    """Combine 1-minute candles into N-minute candles, aligned to the clock."""
    if minutes <= 1 or not candles:
        return candles
    bucket = minutes * 60
    out: list[Candle] = []
    cur: Candle | None = None
    cur_key = None
    for c in candles:
        key = c.t - (c.t % bucket)
        if cur_key != key:
            if cur is not None:
                out.append(cur)
            cur = Candle(t=key, o=c.o, h=c.h, l=c.l, c=c.c)
            cur_key = key
        else:
            cur = Candle(t=cur.t, o=cur.o, h=max(cur.h, c.h),
                         l=min(cur.l, c.l), c=c.c)
    if cur is not None:
        out.append(cur)
    return out
