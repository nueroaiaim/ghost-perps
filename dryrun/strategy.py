"""Ghost Perps — Python EA (strategy) runner.

A user writes a small Python class, and this module runs it against the live
MFP feed (or a backtest candle list) *through the same tested sim engine* that
powers manual trading. Orders the strategy places go through LiveSession, so
fees, leverage caps, breach rules and stop/target fills are identical to what a
human sees on the desk.

Strategy shape (what the user writes):

    class MyStrat(Strategy):
        def on_start(self, ctx):          # optional — set up state
            self.fast, self.slow = 9, 21
        def on_bar(self, ctx):            # required — fires on each closed bar
            f, s = ctx.ema(self.fast), ctx.ema(self.slow)
            if f is None or s is None:
                return
            if ctx.flat and f > s:
                ctx.buy(1, sl_pts=2 * ctx.atr(14), tp_pts=3 * ctx.atr(14))
            elif not ctx.flat and f < s:
                ctx.close()

The context (`ctx`) gives read access to bars + indicators + account/position
state, and three actions: ctx.buy(), ctx.sell(), ctx.close().

SECURITY NOTE — the loader restricts builtins (no import, open, eval, exec) so
an ordinary mistake can't touch the filesystem or network. This is enough for a
user running THEIR OWN strategy on THEIR OWN machine, which is Ghost Perps'
local model. It is NOT a security boundary against a hostile author: a
determined one can escape a restricted-builtins sandbox. Hosted execution of
*other* people's bots (the competitions backend) must run each strategy in a
real sandbox — a separate process with no network/filesystem and CPU/memory
limits (subprocess + seccomp, nsjail, gVisor, or a container). See
run_sandboxed() for the boundary this module does and does not provide.
"""

from __future__ import annotations

import builtins as _builtins
import math
import time
from dataclasses import dataclass
from typing import Optional

from .account import AccountRules, MARKETS, MarketSpec
from .live import LiveSession
from .sim import Candle


class StrategyError(Exception):
    """Raised for a bad strategy: won't load, no on_bar, illegal operation."""


# --------------------------------------------------------------------------- #
# The base class users subclass
# --------------------------------------------------------------------------- #
class Strategy:
    """Subclass this. Override on_bar (required); on_start / on_tick / on_trade
    are optional. Keep per-run state on self."""

    #: optional default params; a runner may override before on_start
    params: dict = {}

    def on_start(self, ctx: "Context") -> None:
        """Called once before the first bar. Set up indicators / state here."""

    def on_bar(self, ctx: "Context") -> None:
        """Called on every closed bar. REQUIRED."""
        raise NotImplementedError("your strategy must define on_bar(self, ctx)")

    def on_tick(self, ctx: "Context") -> None:
        """Called on each intrabar tick in live mode (optional, advanced)."""

    def on_trade(self, ctx: "Context", trade: dict) -> None:
        """Called when a position closes (stop/target/your close). Optional."""


# --------------------------------------------------------------------------- #
# Position snapshot handed to the strategy
# --------------------------------------------------------------------------- #
@dataclass
class PositionView:
    side: str                 # "long" | "short"
    entry: float
    stop: Optional[float]
    target: Optional[float]
    size: float
    bars_held: int
    unrealized: float         # cash P&L at the current mark (incl. point value)


# --------------------------------------------------------------------------- #
# Context: the strategy's whole view of the world + its only way to act
# --------------------------------------------------------------------------- #
class Context:
    def __init__(self, runner: "BotRunner"):
        self._r = runner
        self.logs: list[str] = []

    # ---- raw bars (closed; the last element is the signal bar) ------------- #
    @property
    def _bars(self) -> list[Candle]:
        return self._r.session.base

    @property
    def index(self) -> int:
        """0-based index of the current (just-closed) bar."""
        return len(self._bars) - 1

    @property
    def bars(self) -> int:
        """How many bars are available so far."""
        return len(self._bars)

    @property
    def bar(self) -> dict:
        b = self._bars[-1]
        return {"t": b.t, "o": b.o, "h": b.h, "l": b.l, "c": b.c}

    @property
    def price(self) -> Optional[float]:
        return self._r.session._mark()

    @property
    def o(self) -> float: return self._bars[-1].o
    @property
    def h(self) -> float: return self._bars[-1].h
    @property
    def l(self) -> float: return self._bars[-1].l
    @property
    def c(self) -> float: return self._bars[-1].c
    @property
    def t(self) -> int: return self._bars[-1].t

    def _src(self, src: str) -> list[float]:
        bs = self._bars
        if src in ("c", "close"): return [b.c for b in bs]
        if src in ("o", "open"):  return [b.o for b in bs]
        if src in ("h", "high"):  return [b.h for b in bs]
        if src in ("l", "low"):   return [b.l for b in bs]
        raise StrategyError(f"unknown price source {src!r} (use o/h/l/c)")

    def closes(self, n: Optional[int] = None) -> list[float]:
        xs = self._src("c")
        return xs[-n:] if n else xs

    def highs(self, n: Optional[int] = None) -> list[float]:
        xs = self._src("h")
        return xs[-n:] if n else xs

    def lows(self, n: Optional[int] = None) -> list[float]:
        xs = self._src("l")
        return xs[-n:] if n else xs

    def ago(self, n: int, src: str = "c") -> Optional[float]:
        """Value n bars back (0 = current). None if not enough history."""
        xs = self._src(src)
        return xs[-1 - n] if len(xs) > n else None

    # ---- indicators (computed on closed bars; None until enough history) --- #
    def sma(self, n: int, src: str = "c") -> Optional[float]:
        xs = self._src(src)
        if len(xs) < n:
            return None
        return sum(xs[-n:]) / n

    def ema(self, n: int, src: str = "c") -> Optional[float]:
        xs = self._src(src)
        if len(xs) < n:
            return None
        k = 2.0 / (n + 1)
        e = sum(xs[:n]) / n            # seed with the first-n SMA
        for x in xs[n:]:
            e = x * k + e * (1 - k)
        return e

    def atr(self, n: int = 14) -> Optional[float]:
        bs = self._bars
        if len(bs) < n + 1:
            return None
        trs = []
        for i in range(len(bs) - n, len(bs)):
            pc = bs[i - 1].c
            trs.append(max(bs[i].h - bs[i].l, abs(bs[i].h - pc), abs(bs[i].l - pc)))
        return sum(trs) / n

    def rsi(self, n: int = 14) -> Optional[float]:
        xs = self._src("c")
        if len(xs) < n + 1:
            return None
        gains = losses = 0.0
        for i in range(len(xs) - n, len(xs)):
            d = xs[i] - xs[i - 1]
            gains += max(d, 0.0)
            losses += max(-d, 0.0)
        if losses == 0:
            return 100.0
        rs = (gains / n) / (losses / n)
        return 100.0 - 100.0 / (1.0 + rs)

    def highest(self, n: int, src: str = "h") -> Optional[float]:
        xs = self._src(src)
        return max(xs[-n:]) if len(xs) >= n else None

    def lowest(self, n: int, src: str = "l") -> Optional[float]:
        xs = self._src(src)
        return min(xs[-n:]) if len(xs) >= n else None

    def cross(self, a: Optional[float], b: Optional[float]) -> int:
        """+1 if a crossed above b on this bar, -1 if below, else 0. Pass the
        CURRENT values of one pair; call it with the same pair each bar. The
        previous bar's pair is remembered and updated once per bar, so calling
        cross/crossed_up/crossed_down several times in the same on_bar is safe."""
        if a is None or b is None:
            return 0
        i = self.index
        if getattr(self, "_cx_bar", None) != i:        # first cross query this bar
            self._cx_prev = getattr(self, "_cx_cur", None)
            self._cx_cur = (a, b)
            self._cx_bar = i
        prev = getattr(self, "_cx_prev", None)
        if prev is None:
            return 0
        pa, pb = prev
        if pa <= pb and a > b:
            return 1
        if pa >= pb and a < b:
            return -1
        return 0

    def crossed_up(self, a: Optional[float], b: Optional[float]) -> bool:
        return self.cross(a, b) == 1

    def crossed_down(self, a: Optional[float], b: Optional[float]) -> bool:
        return self.cross(a, b) == -1

    # ---- account / position ------------------------------------------------ #
    @property
    def equity(self) -> float:
        return self._r.session.sim.account.equity

    @property
    def start_equity(self) -> float:
        return self._r.session.sim.account.rules.start_equity

    @property
    def room_to_floor(self) -> float:
        return self._r.session.sim.account.room_to_floor

    @property
    def breached(self) -> Optional[str]:
        return self._r.session.sim.account.breached

    @property
    def position(self) -> Optional[PositionView]:
        p = self._r.session.sim.position
        if p is None:
            return None
        mk = self._r.session._mark()
        pv = self._r.session.spec.point_value
        held = self.index - p.open_index
        upnl = round(p.pnl_at(mk) * pv, 2) if mk is not None else 0.0
        return PositionView(p.side, p.entry, p.stop, p.target, p.size, held, upnl)

    @property
    def flat(self) -> bool:
        return self._r.session.sim.position is None

    @property
    def long(self) -> bool:
        p = self._r.session.sim.position
        return p is not None and p.side == "long"

    @property
    def short(self) -> bool:
        p = self._r.session.sim.position
        return p is not None and p.side == "short"

    # ---- actions ----------------------------------------------------------- #
    def buy(self, size: Optional[float] = None, sl: Optional[float] = None,
            tp: Optional[float] = None, sl_pts: Optional[float] = None,
            tp_pts: Optional[float] = None) -> Optional[PositionView]:
        """Open a long. sl/tp are absolute prices; sl_pts/tp_pts are distances
        in price points from entry. Ignored if already in a position."""
        return self._enter("long", size, sl, tp, sl_pts, tp_pts)

    def sell(self, size: Optional[float] = None, sl: Optional[float] = None,
             tp: Optional[float] = None, sl_pts: Optional[float] = None,
             tp_pts: Optional[float] = None) -> Optional[PositionView]:
        """Open a short. See buy()."""
        return self._enter("short", size, sl, tp, sl_pts, tp_pts)

    def close(self) -> Optional[dict]:
        """Close the open position at the current mark. No-op if flat."""
        s = self._r.session
        if s.sim.position is None:
            return None
        tr = s.close()
        self._r._on_closed(tr)
        return tr

    def move_stop(self, price: float) -> None:
        if self._r.session.sim.position is not None:
            self._r.session.move_stop(price)

    def set_target(self, price: Optional[float]) -> None:
        if self._r.session.sim.position is not None:
            self._r.session.set_target(price)

    def log(self, *args) -> None:
        msg = " ".join(str(a) for a in args)
        self.logs.append(msg)
        self._r.log(msg)

    def _enter(self, side, size, sl, tp, sl_pts, tp_pts):
        s = self._r.session
        if s.sim.position is not None:
            return None
        mk = s._mark()
        if mk is None:
            raise StrategyError("no price yet — can't enter")
        size = float(size if size is not None else self._r.default_size)
        stop = sl
        if stop is None and sl_pts is not None:
            stop = mk - float(sl_pts) if side == "long" else mk + float(sl_pts)
        tgt = tp
        if tgt is None and tp_pts is not None:
            tgt = mk + float(tp_pts) if side == "long" else mk - float(tp_pts)
        try:
            s.open(side, stop, size, tgt)
        except Exception as e:
            raise StrategyError(f"order rejected: {e}") from e
        return self.position


# --------------------------------------------------------------------------- #
# Sandboxed loader
# --------------------------------------------------------------------------- #
_ALLOWED = (
    "abs min max sum len range round enumerate zip sorted reversed map filter "
    "float int bool str list dict tuple set frozenset isinstance issubclass "
    "any all print divmod pow repr hasattr getattr setattr delattr "
    "True False None Exception ValueError ZeroDivisionError KeyError "
    "IndexError TypeError RuntimeError ArithmeticError StopIteration "
    "object property staticmethod classmethod super __build_class__ __name__"
).split()


def _blocked_import(*a, **k):
    raise StrategyError(
        "import is disabled in strategies — `math` is already available; "
        "everything else you need is on ctx")


def _safe_builtins() -> dict:
    b = {}
    for name in _ALLOWED:
        if hasattr(_builtins, name):
            b[name] = getattr(_builtins, name)
    b["__import__"] = _blocked_import
    b["__name__"] = "ghostperps_strategy"
    return b


def load_strategy(code: str, class_name: Optional[str] = None) -> Strategy:
    """Compile + instantiate a user strategy from source. Raises StrategyError
    on any problem (bad syntax, no Strategy subclass, init failure)."""
    if not isinstance(code, str) or not code.strip():
        raise StrategyError("empty strategy code")
    glb = {
        "__builtins__": _safe_builtins(),
        "__name__": "ghostperps_strategy",
        "math": math,
        "Strategy": Strategy,
        "StrategyError": StrategyError,
        "PositionView": PositionView,
    }
    try:
        compiled = compile(code, "<strategy>", "exec")
        exec(compiled, glb)                      # noqa: S102 — restricted globals
    except StrategyError:
        raise
    except SyntaxError as e:
        raise StrategyError(f"syntax error on line {e.lineno}: {e.msg}") from e
    except Exception as e:
        raise StrategyError(f"strategy failed to load: {e}") from e

    cand = None
    if class_name:
        obj = glb.get(class_name)
        if isinstance(obj, type) and issubclass(obj, Strategy):
            cand = obj
    if cand is None:
        for v in glb.values():
            if isinstance(v, type) and issubclass(v, Strategy) and v is not Strategy:
                cand = v
                break
    if cand is None:
        raise StrategyError(
            "no Strategy subclass found — define "
            "`class MyStrat(Strategy): def on_bar(self, ctx): ...`")
    try:
        inst = cand()
    except Exception as e:
        raise StrategyError(f"strategy __init__ failed: {e}") from e
    if getattr(inst.on_bar, "__func__", None) is Strategy.on_bar:
        raise StrategyError("your strategy must define on_bar(self, ctx)")
    return inst


# --------------------------------------------------------------------------- #
# The runner: drives a strategy over bars through a real LiveSession
# --------------------------------------------------------------------------- #
class BotRunner:
    def __init__(self, strategy: Strategy, market: str = "NQ",
                 rules: Optional[AccountRules] = None, default_size: float = 1.0,
                 name: str = "bot"):
        if market not in MARKETS:
            raise StrategyError(f"unknown market {market!r}")
        self.name = name
        self.strategy = strategy
        self.spec: MarketSpec = MARKETS[market]
        self.market = market
        self.rules = rules or AccountRules.elite_10k()
        self.session = LiveSession(self.spec, self.rules)
        self.default_size = float(default_size)
        self.ctx = Context(self)
        self.equity_curve: list[float] = []
        self.trade_log: list[dict] = []
        self.log_lines: list[str] = []
        self.error: Optional[str] = None
        self._started = False
        self._cpu_budget = 0.0      # seconds of on_bar time consumed

    # ---- logging ----------------------------------------------------------- #
    def log(self, msg: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        line = f"{stamp}  {msg}"
        self.log_lines.append(line)
        if len(self.log_lines) > 500:
            self.log_lines = self.log_lines[-500:]

    def _on_closed(self, trade: dict) -> None:
        self.trade_log.append(trade)
        try:
            self.strategy.on_trade(self.ctx, trade)
        except Exception as e:          # user hook error — don't kill the run
            self.log(f"[warn] on_trade raised: {e}")

    def _ensure_started(self) -> None:
        if self._started:
            return
        self._started = True
        try:
            if getattr(self.strategy, "params", None):
                for k, v in self.strategy.params.items():
                    setattr(self.strategy, k, v)
            self.strategy.on_start(self.ctx)
        except Exception as e:
            raise StrategyError(f"on_start failed: {e}") from e

    # ---- feed one closed bar ----------------------------------------------- #
    def feed_candle(self, ev: dict) -> None:
        closed = self.session.on_candle(ev)     # engine-side stop/target fills
        if closed:
            self._on_closed(closed)
        self._ensure_started()
        t0 = time.perf_counter()
        try:
            self.strategy.on_bar(self.ctx)
        except Exception as e:                  # trap any per-bar error, keep going
            self.log(f"[error] on_bar (bar {self.ctx.index}): {e}")
        finally:
            self._cpu_budget += time.perf_counter() - t0
        self.equity_curve.append(round(self.session.sim.account.equity, 2))

    def feed_tick(self, price: float, t_ms: Optional[int] = None) -> None:
        closed = self.session.on_tick(price, t_ms)
        if closed:
            self._on_closed(closed)
        if hasattr(self.strategy, "on_tick"):
            try:
                self.strategy.on_tick(self.ctx)
            except Exception as e:
                self.log(f"[error] on_tick: {e}")

    # ---- backtest ---------------------------------------------------------- #
    def backtest(self, candles: list[Candle], tf_seconds: int = 60,
                 flatten_at_end: bool = True) -> dict:
        for c in candles:
            ev = {"openTime": c.t * 1000, "open": c.o, "high": c.h,
                  "low": c.l, "close": c.c,
                  "closeTime": (c.t + tf_seconds) * 1000}
            self.feed_candle(ev)
        if flatten_at_end and self.session.sim.position is not None:
            self._on_closed(self.session.close())
        return self.result()

    # ---- metrics + full result -------------------------------------------- #
    def metrics(self) -> dict:
        trs = self.session.sim.trades
        acc = self.session.sim.account
        start = self.rules.start_equity
        n = len(trs)
        pnls = [t.pnl for t in trs]
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p < 0]
        gp = sum(wins)
        gl = -sum(losses)
        net = sum(pnls)
        eq = self.equity_curve or [start]
        peak = start
        mdd = 0.0
        for e in eq:
            peak = max(peak, e)
            mdd = max(mdd, peak - e)
        rs = [t.r_multiple for t in trs if t.stop_initial]
        reasons: dict[str, int] = {}
        for t in trs:
            reasons[t.reason] = reasons.get(t.reason, 0) + 1
        pf = None if gl <= 1e-9 else round(gp / gl, 2)
        target = self.rules.profit_target
        # consistency inputs: distinct trading days + the single best day's share
        import datetime as _dt
        by_day: dict = {}
        for t in trs:
            d = _dt.datetime.utcfromtimestamp(t.close_time).date().isoformat()
            by_day[d] = by_day.get(d, 0.0) + t.pnl
        trading_days = len(by_day)
        best_day_share = (round(max(by_day.values()) / net, 3)
                          if net > 0 and by_day else 0.0)
        return {
            "trades": n,
            "wins": len(wins),
            "losses": len(losses),
            "win_rate": round(100 * len(wins) / n, 1) if n else 0.0,
            "net_pnl": round(net, 2),
            "return_pct": round(100 * net / start, 2) if start else 0.0,
            "profit_factor": pf,
            "avg_win": round(gp / len(wins), 2) if wins else 0.0,
            "avg_loss": round(sum(losses) / len(losses), 2) if losses else 0.0,
            "expectancy": round(net / n, 2) if n else 0.0,
            "avg_r": round(sum(rs) / len(rs), 3) if rs else None,
            "max_drawdown": round(mdd, 2),
            "max_drawdown_pct": round(100 * mdd / start, 2) if start else 0.0,
            "trading_days": trading_days,
            "best_day_share": best_day_share,
            "final_equity": round(acc.equity, 2),
            "breached": acc.breached,
            "passed_target": bool(target is not None and acc.equity - start >= target),
            "exit_reasons": reasons,
            "cpu_seconds": round(self._cpu_budget, 3),
        }

    def result(self) -> dict:
        return {
            "name": self.name,
            "market": self.market,
            "metrics": self.metrics(),
            "equity_curve": self.equity_curve,
            "trades": [self._trade_row(t) for t in self.session.sim.trades],
            "log": self.log_lines[-200:],
            "error": self.error,
        }

    @staticmethod
    def _trade_row(t) -> dict:
        return {
            "side": t.side, "entry": t.entry, "exit": t.exit,
            "size": t.size, "pnl": t.pnl, "r": t.r_multiple,
            "reason": t.reason, "open_time": t.open_time, "close_time": t.close_time,
        }


# --------------------------------------------------------------------------- #
# Convenience: load + backtest in one call (what the server/API uses)
# --------------------------------------------------------------------------- #
def run_backtest(code: str, candles: list[Candle], market: str = "NQ",
                 rules: Optional[AccountRules] = None, default_size: float = 1.0,
                 tf_seconds: int = 60, class_name: Optional[str] = None,
                 name: str = "backtest") -> dict:
    strat = load_strategy(code, class_name)
    runner = BotRunner(strat, market=market, rules=rules,
                       default_size=default_size, name=name)
    return runner.backtest(candles, tf_seconds=tf_seconds)


def _manual_runner(orders: list, candles: list[Candle], market: str,
                   rules: Optional[AccountRules], default_size: float,
                   tf_seconds: int, name: str, flatten: bool) -> BotRunner:
    by_bar: dict[int, list] = {}
    for o in orders:
        try:
            b = int(o["bar"])
        except (KeyError, TypeError, ValueError):
            raise StrategyError("each order needs an integer 'bar'")
        if o.get("action") not in ("buy", "sell", "close"):
            raise StrategyError("order 'action' must be buy, sell or close")
        by_bar.setdefault(b, []).append(o)

    class _Manual(Strategy):
        def on_bar(self, ctx):
            for o in by_bar.get(ctx.index, []):
                a = o["action"]
                if a == "close":
                    ctx.close()
                else:
                    fn = ctx.buy if a == "buy" else ctx.sell
                    fn(o.get("size"), sl=o.get("sl"), tp=o.get("tp"),
                       sl_pts=o.get("sl_pts"), tp_pts=o.get("tp_pts"))

    runner = BotRunner(_Manual(), market=market, rules=rules,
                       default_size=default_size, name=name)
    runner.backtest(candles, tf_seconds=tf_seconds, flatten_at_end=flatten)
    return runner


def run_manual(orders: list, candles: list[Candle], market: str = "NQ",
               rules: Optional[AccountRules] = None, default_size: float = 1.0,
               tf_seconds: int = 60, name: str = "manual") -> dict:
    """Execute a MANUAL trader's orders server-side through the sim engine, so
    the result is authoritative (not self-reported). `orders` is a list of
    dicts, each: {"bar": <int index>, "action": "buy"|"sell"|"close",
    optional "size","sl","tp","sl_pts","tp_pts"}. Flattens any open position at
    the end (for final scoring). In a live window the client streams orders
    tagged with the bar they fired on; same execution path."""
    return _manual_runner(orders, candles, market, rules, default_size,
                          tf_seconds, name, flatten=True).result()


def manual_state(orders: list, candles: list[Candle], market: str = "NQ",
                 rules: Optional[AccountRules] = None, default_size: float = 1.0,
                 tf_seconds: int = 60, name: str = "manual") -> dict:
    """Like run_manual but leaves the open position OPEN — for a LIVE desk that
    needs to show the current position + unrealized P&L over the bars revealed
    so far."""
    r = _manual_runner(orders, candles, market, rules, default_size,
                       tf_seconds, name, flatten=False)
    s = r.session
    pos = s.sim.position
    mk = s._mark()
    pv = s.spec.point_value
    position = None
    if pos is not None and mk is not None:
        position = {"side": pos.side, "entry": pos.entry, "size": pos.size,
                    "stop": pos.stop, "target": pos.target,
                    "unrealized": round(pos.pnl_at(mk) * pv, 2)}
    m = r.metrics()
    return {"position": position, "equity": round(s.sim.account.equity, 2),
            "price": mk, "net_pnl": m["net_pnl"], "trades": m["trades"],
            "metrics": m}


def run_sandboxed(*args, **kwargs):
    """Placeholder for the HOSTED path. Local runs use run_backtest/BotRunner,
    whose restricted builtins stop accidents but do not contain a hostile
    author. Before Ghost Perps runs other users' bots on a shared server, this
    must execute the strategy in an isolated process (no network, no
    filesystem, CPU + memory + wall-clock caps) — e.g. subprocess with seccomp,
    nsjail/gVisor, or a disposable container. Wired up in the competitions
    backend (Stage 3), not here."""
    raise NotImplementedError(
        "hosted sandboxed execution is part of the competitions backend; "
        "use run_backtest() / BotRunner for local runs")
