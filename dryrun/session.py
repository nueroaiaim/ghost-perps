"""Session + journal layer that sits between the web client and the engine.

SimSession wraps a ReplaySim: it tracks how many bars are revealed, serialises
state for the client, and applies the user's actions. JournalStore persists
closed trades (with tags/grade/note) and computes the review stats.
"""
from __future__ import annotations
import json
import os
import random
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .account import Account, AccountRules, MarketSpec, MARKETS
from .sim import Candle, ReplaySim, ClosedTrade, aggregate, aggregate_tf

WARMUP_BARS = 40          # bars shown before the user starts acting


class SimSession:
    def __init__(self, candles: list[Candle], spec: MarketSpec,
                 rules: AccountRules, warmup: int = WARMUP_BARS,
                 tf: str = "1m"):
        self.spec = spec
        self.base = candles            # retained 1-min base, so TF can switch live
        self.tf = tf
        self.warmup = warmup
        self._build(Account(rules))

    def _build(self, account: Account):
        agg = aggregate_tf(self.base, self.tf)
        self.sim = ReplaySim(agg, account, self.spec)
        target = min(max(self.warmup, 1), len(agg)) - 1
        while self.sim.cursor < target:
            self.sim.reveal_next()

    def set_timeframe(self, tf: str):
        """Re-aggregate the base to a new timeframe, keeping your place in time,
        any open position, closed trades and the account (equity, floor). Like
        flipping the timeframe in TradingView — you don't lose your spot."""
        old = self.sim
        cur_t = old.bar.t                # timestamp you're currently sitting on
        pos = old.position               # carry an open trade across the switch
        trades = old.trades              # carry this session's closed trades
        acc = old.account
        self.tf = tf
        agg = aggregate_tf(self.base, tf)
        sim = ReplaySim(agg, acc, self.spec)
        # place the cursor on the bucket that covers cur_t — no fill reprocessing
        idx = 0
        for i, c in enumerate(agg):
            if c.t <= cur_t:
                idx = i
            else:
                break
        # stay at the same point in TIME — never fast-forward past where you are
        # (only apply the warmup floor when you'd otherwise be before it in time)
        if idx < 1:
            idx = min(max(self.warmup, 1), len(agg)) - 1
        sim.cursor = max(0, min(idx, len(agg) - 1))
        if pos is not None:
            # the carried position's open_index refers to the old aggregation;
            # clamp it into the new bar array so close()/duration stay valid
            pos.open_index = max(0, min(pos.open_index, sim.cursor))
        sim.position = pos
        sim.trades = trades
        self.sim = sim

    @classmethod
    def from_sample(cls, spec_name: str = "NAS100",
                    rules: Optional[AccountRules] = None,
                    random_start: bool = True, seed: Optional[int] = None,
                    tf: str = "1m") -> "SimSession":
        from .sample import sample_days, SAMPLE_MARKETS
        spec = MARKETS[spec_name]
        rules = rules or AccountRules.elite_10k()
        s = seed if seed is not None else random.randint(1, 1_000_000)
        price, vs = SAMPLE_MARKETS.get(spec_name, (24_000.0, 1.0))
        days = sample_days(n_days=10, seed=s, start_price=price, vol_scale=vs)
        day = random.Random(s).choice(days) if random_start else days[0]
        warmup = random.Random(s + 1).randint(30, 90) if random_start else WARMUP_BARS
        return cls(day, spec, rules, warmup=warmup, tf=tf)

    # --- actions ---
    def reveal(self, steps: int = 1) -> list[dict]:
        closed = []
        for _ in range(max(1, steps)):
            if self.sim.done:
                break
            t = self.sim.reveal_next()
            if t is not None:
                closed.append(_trade_dict(t))
        return closed

    def open(self, side, stop, size, target=None):
        st = float(stop) if stop not in (None, "", 0, 0.0, "0") else None
        tg = float(target) if target not in (None, "", 0, 0.0, "0") else None
        self.sim.open(side, st, float(size), tg)

    def move_stop(self, new_stop):
        self.sim.move_stop(float(new_stop))

    def set_target(self, target):
        self.sim.set_target(float(target) if target is not None else None)

    def close(self) -> dict:
        return _trade_dict(self.sim.close_market())

    # --- state for the client ---
    def state(self) -> dict:
        sim = self.sim
        acc = sim.account
        visible = [_candle_dict(c) for c in sim.candles[: sim.cursor + 1]]
        pos = None
        if sim.position is not None:
            p = sim.position
            price = sim.bar.c
            risk_cash = p.risk_per_unit * p.size
            pnl = p.pnl_at(price)
            pos = {
                "side": p.side, "entry": p.entry, "stop": p.stop,
                "target": p.target, "size": p.size,
                "open_pnl": round(pnl, 2),
                "open_r": round(pnl / risk_cash, 3) if risk_cash else 0.0,
                "stop_moved": p.stop_moved,
            }
        return {
            "market": self.spec.name,
            "timeframe": self.tf,
            "bar_index": sim.cursor,
            "bar_count": len(sim.candles),
            "done": sim.done,
            "candles": visible,
            "position": pos,
            "account": self._account_dict(),
            "trades": [_trade_dict(t) for t in sim.trades],
            "max_size": acc.max_size(sim.bar.c, self.spec),
        }

    def _account_dict(self) -> dict:
        acc = self.sim.account
        st = acc.payout_status()
        st.update({
            "equity": round(acc.equity, 2),
            "start_equity": acc.rules.start_equity,
            "high_water": round(acc.high_water, 2),
            "floor": round(acc.floor, 2),
            "trailing": acc.rules.trailing,
            "daily_loss": acc.rules.daily_loss,
        })
        return st


class JournalStore:
    """Closed trades persisted as JSON; one file, the whole log."""

    def __init__(self, path: str | os.PathLike):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.trades: list[dict] = []
        if self.path.exists():
            try:
                self.trades = json.loads(self.path.read_text("utf-8"))
            except (json.JSONDecodeError, OSError):
                self.trades = []

    def add(self, trade: dict) -> None:
        trade = dict(trade)
        trade.setdefault("id", _new_id())
        self.trades.append(trade)
        self._save()

    def add_many(self, trades: list[dict]) -> int:
        """Append trades, skipping any id already present. Returns count added."""
        have = {t.get("id") for t in self.trades}
        added = 0
        for t in trades:
            t = dict(t)
            t.setdefault("id", _new_id())
            if t["id"] in have:
                continue
            have.add(t["id"])
            self.trades.append(t)
            added += 1
        if added:
            self._save()
        return added

    def set_screenshot(self, trade_id: str, filename: Optional[str]) -> bool:
        for t in self.trades:
            if t.get("id") == trade_id:
                if filename:
                    t["screenshot"] = filename
                else:
                    t.pop("screenshot", None)
                self._save()
                return True
        return False

    def annotate(self, trade_id: str, **fields) -> bool:
        for t in self.trades:
            if t.get("id") == trade_id:
                for k in ("setup_tags", "mistake_tags", "grade", "note", "playbook_id"):
                    if k in fields:
                        t[k] = fields[k]
                self._save()
                return True
        return False

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.trades, indent=2), "utf-8")
        tmp.replace(self.path)

    # --- review ---
    def review(self, filters: Optional[dict] = None) -> dict:
        return compute_stats(filter_trades(self.trades, filters))

    def calendar(self, filters: Optional[dict] = None) -> dict:
        """date iso -> {pnl, r, count} for the calendar heat grid."""
        out: dict[str, dict] = {}
        for t in filter_trades(self.trades, filters):
            d = datetime.fromtimestamp(t.get("close_time", t.get("open_time", 0)), tz=timezone.utc).date().isoformat()
            e = out.setdefault(d, {"pnl": 0.0, "r": 0.0, "count": 0})
            e["pnl"] = round(e["pnl"] + t["pnl"], 2)
            e["r"] = round(e["r"] + t["r_multiple"], 3)
            e["count"] += 1
        return out


WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def filter_trades(trades: list[dict], f: Optional[dict]) -> list[dict]:
    if not f:
        return list(trades)
    acct = f.get("account_id")
    acct_set = set(acct.split(",")) if acct and acct != "all" else None
    out = []
    for t in trades:
        if acct_set is not None and str(t.get("account_id", "")) not in acct_set:
            continue
        if f.get("side") and t.get("side") != f["side"]:
            continue
        if f.get("grade") and t.get("grade") != f["grade"]:
            continue
        if f.get("setup") and f["setup"] not in (t.get("setup_tags") or []):
            continue
        if f.get("playbook_id") and t.get("playbook_id") != f["playbook_id"]:
            continue
        if f.get("result") == "win" and t["pnl"] <= 0:
            continue
        if f.get("result") == "loss" and t["pnl"] >= 0:
            continue
        if f.get("from") and datetime.fromtimestamp(t.get("close_time", t.get("open_time",0)), tz=timezone.utc).date().isoformat() < f["from"]:
            continue
        if f.get("to") and datetime.fromtimestamp(t.get("close_time", t.get("open_time",0)), tz=timezone.utc).date().isoformat() > f["to"]:
            continue
        out.append(t)
    return out


def _streaks(trades: list[dict]) -> dict:
    best_win = best_loss = cur = 0
    last_sign = 0
    for t in sorted(trades, key=lambda x: x.get("close_time", x.get("open_time", 0))):
        sign = 1 if t["pnl"] > 0 else (-1 if t["pnl"] < 0 else 0)
        if sign == 0:
            cur = 0; last_sign = 0; continue
        cur = cur + sign if sign == last_sign else sign
        last_sign = sign
        best_win = max(best_win, cur)
        best_loss = min(best_loss, cur)
    return {"longest_win": best_win, "longest_loss": -best_loss}


def _distribution(trades: list[dict]) -> dict:
    # R buckets from <=-2 to >=3
    edges = [(-99, -2), (-2, -1), (-1, 0), (0, 1), (1, 2), (2, 3), (3, 99)]
    labels = ["≤-2", "-2..-1", "-1..0", "0..1", "1..2", "2..3", "≥3"]
    counts = [0] * len(edges)
    for t in trades:
        r = t["r_multiple"]
        for i, (lo, hi) in enumerate(edges):
            if lo <= r < hi:
                counts[i] += 1; break
    return dict(zip(labels, counts))


def compute_stats(ts: list[dict]) -> dict:
    if not ts:
        return {"count": 0}
    wins = [t for t in ts if t["pnl"] > 0]
    losses = [t for t in ts if t["pnl"] < 0]
    gross_win = sum(t["pnl"] for t in wins)
    gross_loss = -sum(t["pnl"] for t in losses)
    total_r = sum(t["r_multiple"] for t in ts)
    total_pnl = sum(t["pnl"] for t in ts)
    eq = peak = max_dd = 0.0
    curve = []
    for t in sorted(ts, key=lambda x: x.get("close_time", x.get("open_time", 0))):
        eq += t["pnl"]; peak = max(peak, eq); max_dd = max(max_dd, peak - eq)
        curve.append(round(eq, 2))
    by_hour: dict = {}; by_setup: dict = {}; by_weekday: dict = {}
    by_side = {"long": 0.0, "short": 0.0}; by_grade: dict = {}
    for t in ts:
        dt = datetime.fromtimestamp(t["open_time"], tz=timezone.utc)
        by_hour[dt.hour] = round(by_hour.get(dt.hour, 0.0) + t["r_multiple"], 3)
        wd = WEEKDAYS[dt.weekday()]
        by_weekday[wd] = round(by_weekday.get(wd, 0.0) + t["r_multiple"], 3)
        by_side[t.get("side", "long")] = round(by_side.get(t.get("side", "long"), 0.0) + t["r_multiple"], 3)
        g = t.get("grade") or "—"
        by_grade[g] = round(by_grade.get(g, 0.0) + t["r_multiple"], 3)
        for tag in (t.get("setup_tags") or ["untagged"]):
            by_setup[tag] = round(by_setup.get(tag, 0.0) + t["r_multiple"], 3)
    n = len(ts)
    # daily P&L (for the bar chart, profitable-days, and a Sharpe proxy)
    day_pnl: dict[str, float] = {}
    for t in ts:
        d = datetime.fromtimestamp(t.get("close_time", t.get("open_time", 0)), tz=timezone.utc).date().isoformat()
        day_pnl[d] = day_pnl.get(d, 0.0) + t["pnl"]
    daily_sorted = sorted(day_pnl.items())
    daily_pnl = [[d, round(v, 2)] for d, v in daily_sorted]
    trading_days = len(daily_sorted)
    profitable_days = sum(1 for _, v in daily_sorted if v > 0)
    vals = [v for _, v in daily_sorted]
    sharpe = None
    if len(vals) > 1:
        import statistics
        sd = statistics.pstdev(vals)
        if sd > 1e-9:
            sharpe = round(statistics.mean(vals) / sd * (252 ** 0.5), 2)
    recovery_factor = round(total_pnl / max_dd, 2) if max_dd > 1e-9 else None
    # per-side detail (net $, wins, losses, win rate) for the MFP-style gauges
    side_detail: dict = {}
    for s in ("long", "short"):
        sl = [t for t in ts if t.get("side") == s]
        sw = [t for t in sl if t["pnl"] > 0]
        side_detail[s] = {
            "count": len(sl), "pnl": round(sum(t["pnl"] for t in sl), 2),
            "wins": len(sw), "losses": len(sl) - len(sw),
            "win_rate": round(len(sw) / len(sl), 3) if sl else 0.0}
    return {
        "count": n,
        "win_rate": round(len(wins) / n, 3),
        "total_r": round(total_r, 2),
        "total_pnl": round(total_pnl, 2),
        "expectancy_r": round(total_r / n, 3),
        "expectancy_cash": round(total_pnl / n, 2),
        "avg_win_r": round(sum(t["r_multiple"] for t in wins) / len(wins), 3) if wins else 0.0,
        "avg_loss_r": round(sum(t["r_multiple"] for t in losses) / len(losses), 3) if losses else 0.0,
        "avg_win_cash": round(gross_win / len(wins), 2) if wins else 0.0,
        "avg_loss_cash": round(-gross_loss / len(losses), 2) if losses else 0.0,
        "gross_profit": round(gross_win, 2),
        "gross_loss": round(-gross_loss, 2),
        "win_count": len(wins), "loss_count": len(losses),
        "largest_win": round(max((t["pnl"] for t in ts), default=0.0), 2),
        "largest_loss": round(min((t["pnl"] for t in ts), default=0.0), 2),
        "profit_factor": round(gross_win / gross_loss, 2) if gross_loss else None,
        "max_drawdown": round(max_dd, 2),
        "recovery_factor": recovery_factor,
        "sharpe": sharpe,
        "trading_days": trading_days,
        "profitable_days": profitable_days,
        "avg_mae_r": round(sum(t["mae_r"] for t in ts) / n, 3),
        "avg_mfe_r": round(sum(t["mfe_r"] for t in ts) / n, 3),
        "avg_pct_kept": round(sum(t["pct_of_best_kept"] for t in ts) / n, 3),
        "equity_curve": curve,
        "daily_pnl": daily_pnl,
        "distribution": _distribution(ts),
        "by_hour": by_hour, "by_setup": by_setup, "by_weekday": by_weekday,
        "by_side": by_side, "by_grade": by_grade, "side_detail": side_detail,
        **_streaks(ts),
    }


class PlaybookStore:
    """User-defined strategies (name, rules, checklist). Trades link by id."""

    def __init__(self, path: str | os.PathLike):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.items: list[dict] = []
        if self.path.exists():
            try:
                self.items = json.loads(self.path.read_text("utf-8"))
            except (json.JSONDecodeError, OSError):
                self.items = []

    def upsert(self, pb: dict) -> dict:
        pb = dict(pb)
        if pb.get("id"):
            for i, x in enumerate(self.items):
                if x["id"] == pb["id"]:
                    self.items[i] = {**x, **pb}; self._save(); return self.items[i]
        pb["id"] = _new_id()
        self.items.append(pb); self._save(); return pb

    def delete(self, pb_id: str) -> bool:
        before = len(self.items)
        self.items = [x for x in self.items if x["id"] != pb_id]
        if len(self.items) != before:
            self._save(); return True
        return False

    def add_shot(self, pb_id: str, filename: str) -> bool:
        for x in self.items:
            if x["id"] == pb_id:
                x.setdefault("shots", []).append(filename)
                self._save(); return True
        return False

    def remove_shot(self, pb_id: str, filename: str) -> bool:
        for x in self.items:
            if x["id"] == pb_id and filename in x.get("shots", []):
                x["shots"].remove(filename)
                self._save(); return True
        return False

    def _save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.items, indent=2), "utf-8")
        tmp.replace(self.path)


def _candle_dict(c: Candle) -> dict:
    return {"t": c.t, "o": c.o, "h": c.h, "l": c.l, "c": c.c}


def _trade_dict(t: ClosedTrade) -> dict:
    d = asdict(t)
    d.setdefault("id", _new_id())
    return d


def _new_id() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f")
