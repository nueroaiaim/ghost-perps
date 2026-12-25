"""EA runner checks for Ghost Perps. Run: python -I -m pytest tests -q  (or this file directly)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from dryrun.account import AccountRules, MARKETS
from dryrun.sim import Candle
from dryrun.strategy import (
    Strategy, Context, BotRunner, StrategyError, load_strategy, run_backtest,
)


def bars(seq, start_t=1_700_000_000, step=60):
    """seq of (o,h,l,c) -> candles `step` seconds apart."""
    return [Candle(t=start_t + i * step, o=o, h=h, l=l, c=c)
            for i, (o, h, l, c) in enumerate(seq)]


# --------------------------------------------------------------------------- #
# loader / sandbox
# --------------------------------------------------------------------------- #
def test_loads_valid_strategy():
    s = load_strategy("class S(Strategy):\n"
                      "    def on_bar(self, ctx):\n"
                      "        pass\n")
    assert isinstance(s, Strategy)


def test_missing_on_bar_rejected():
    with pytest.raises(StrategyError):
        load_strategy("class S(Strategy):\n    pass\n")


def test_no_strategy_subclass_rejected():
    with pytest.raises(StrategyError):
        load_strategy("x = 5\n")


def test_syntax_error_rejected():
    with pytest.raises(StrategyError):
        load_strategy("class S(Strategy)\n  def on_bar(self, ctx): pass\n")


def test_import_is_blocked():
    code = ("class S(Strategy):\n"
            "    def on_bar(self, ctx):\n"
            "        import os\n"
            "        ctx.log(os.listdir('.'))\n")
    strat = load_strategy(code)          # loads fine; the import runs per-bar
    r = BotRunner(strat, market="NQ")
    # the illegal import happens inside on_bar and is trapped+logged, not raised
    r.backtest(bars([(100, 101, 99, 100)] * 3))
    assert any("import is disabled" in ln for ln in r.log_lines)


def test_open_builtin_unavailable():
    code = ("class S(Strategy):\n"
            "    def on_bar(self, ctx):\n"
            "        open('/etc/passwd')\n")
    r = BotRunner(load_strategy(code), market="NQ")
    r.backtest(bars([(100, 101, 99, 100)] * 2))
    assert any("error" in ln.lower() for ln in r.log_lines)


# --------------------------------------------------------------------------- #
# trade math through the real engine
# --------------------------------------------------------------------------- #
DETERMINISTIC = """
class S(Strategy):
    def on_bar(self, ctx):
        if ctx.index == 3 and ctx.flat:
            ctx.buy(1, sl_pts=50)       # stop at 80, well below the 129+ lows
        elif ctx.index == 6 and not ctx.flat:
            ctx.close()
"""


def test_deterministic_long_pnl():
    # closes: 100,110,120,130(entry),140,150,160(exit). lows stay above stop.
    seq = [(100, 102, 99, 100), (110, 112, 109, 110), (120, 122, 119, 120),
           (130, 132, 129, 130), (140, 142, 139, 140), (150, 152, 149, 150),
           (160, 162, 159, 160), (160, 162, 159, 160)]
    r = BotRunner(load_strategy(DETERMINISTIC), market="NQ", default_size=1.0)
    res = r.backtest(bars(seq))
    m = res["metrics"]
    assert m["trades"] == 1
    # NQ point_value=20, fee 2.09/side. entry 130 -> exit 160 = +30 pts.
    expected = 30 * 1 * 20 - 2 * 2.09
    assert abs(m["net_pnl"] - round(expected, 2)) < 0.01
    assert res["trades"][0]["reason"] == "manual"


def test_stop_gets_hit():
    # enter long at bar3 (close 130) stop at 130-20=110; bar4 low 105 -> stopped.
    code = ("class S(Strategy):\n"
            "    def on_bar(self, ctx):\n"
            "        if ctx.index == 3 and ctx.flat:\n"
            "            ctx.buy(1, sl_pts=20)\n")
    seq = [(100, 102, 99, 100), (110, 112, 109, 110), (120, 122, 119, 120),
           (130, 132, 129, 130), (130, 131, 105, 108), (108, 109, 107, 108)]
    r = BotRunner(load_strategy(code), market="NQ")
    m = r.backtest(bars(seq))["metrics"]
    assert m["trades"] == 1
    assert m["losses"] == 1
    assert m["net_pnl"] < 0


def test_naked_entry_no_stop():
    code = ("class S(Strategy):\n"
            "    def on_bar(self, ctx):\n"
            "        if ctx.index == 2 and ctx.flat:\n"
            "            ctx.buy(1)\n"            # no stop at all
            "        elif ctx.index == 4:\n"
            "            ctx.close()\n")
    seq = [(100, 101, 99, 100)] * 6
    r = BotRunner(load_strategy(code), market="NQ")
    m = r.backtest(bars(seq))["metrics"]
    assert m["trades"] == 1
    assert m["avg_r"] is None          # R undefined without a stop


def test_short_profit():
    code = ("class S(Strategy):\n"
            "    def on_bar(self, ctx):\n"
            "        if ctx.index == 1 and ctx.flat:\n"
            "            ctx.sell(1, sl_pts=200)\n"
            "        elif ctx.index == 4:\n"
            "            ctx.close()\n")
    seq = [(200, 201, 199, 200), (200, 201, 199, 200), (190, 191, 189, 190),
           (180, 181, 179, 180), (170, 171, 169, 170)]
    r = BotRunner(load_strategy(code), market="NQ")
    m = r.backtest(bars(seq))["metrics"]
    assert m["trades"] == 1
    assert m["net_pnl"] > 0             # short from 200 -> 170


# --------------------------------------------------------------------------- #
# indicators + integration
# --------------------------------------------------------------------------- #
def test_indicators_warm_up_to_none():
    r = BotRunner(load_strategy("class S(Strategy):\n    def on_bar(self, ctx): pass\n"),
                  market="NQ")
    r.backtest(bars([(100, 101, 99, 100)] * 3))
    ctx = r.ctx
    assert ctx.sma(50) is None
    assert ctx.sma(2) is not None
    assert ctx.atr(14) is None


def test_ema_cross_runs_and_trades():
    # up-trend then down-trend forces a fast/slow EMA cross both ways.
    up = [(100 + i, 100 + i + 1, 99 + i, 100 + i) for i in range(40)]
    dn = [(139 - i, 140 - i, 138 - i - 1, 139 - i) for i in range(40)]
    code = """
class EmaCross(Strategy):
    def on_bar(self, ctx):
        f, s, a = ctx.ema(9), ctx.ema(21), ctx.atr(14)
        if f is None or s is None or a is None:
            return
        up = ctx.crossed_up(f, s)
        dn = ctx.crossed_down(f, s)
        if ctx.flat:
            if up:
                ctx.buy(1, sl_pts=2*a, tp_pts=4*a); ctx.log('long')
            elif dn:
                ctx.sell(1, sl_pts=2*a, tp_pts=4*a); ctx.log('short')
        elif (ctx.long and dn) or (ctx.short and up):
            ctx.close()
"""
    res = run_backtest(code, bars(up + dn), market="NQ")
    assert res["metrics"]["trades"] >= 1
    assert len(res["equity_curve"]) == 80
    assert res["error"] is None


def test_result_shape_keys():
    res = run_backtest("class S(Strategy):\n    def on_bar(self, ctx): pass\n",
                       bars([(100, 101, 99, 100)] * 5), market="NQ")
    for k in ("name", "market", "metrics", "equity_curve", "trades", "log", "error"):
        assert k in res
    for k in ("trades", "win_rate", "net_pnl", "return_pct", "profit_factor",
              "max_drawdown", "final_equity", "passed_target", "exit_reasons"):
        assert k in res["metrics"]


def test_unknown_market_rejected():
    with pytest.raises(StrategyError):
        BotRunner(load_strategy("class S(Strategy):\n    def on_bar(self, ctx): pass\n"),
                  market="NOPE")


if __name__ == "__main__":
    import traceback
    g = dict(globals())
    tests = [v for k, v in g.items() if k.startswith("test_") and callable(v)]
    passed = 0
    for fn in tests:
        try:
            fn(); passed += 1
        except Exception:
            print(f"FAIL {fn.__name__}"); traceback.print_exc()
    print(f"\n{passed}/{len(tests)} passed")
