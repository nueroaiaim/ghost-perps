"""Pine subset interpreter + Pine-imported strategy."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from dryrun.pine import compile_pine, PineError
from dryrun.sample import sample_days
from dryrun.account import AccountRules

passed = failed = 0


def check(name, cond):
    global passed, failed
    if cond:
        passed += 1
    else:
        failed += 1
        print(f"  FAIL: {name}")


candles = sample_days(n_days=1, seed=7)[0][:150]
allc = [c for day in sample_days(n_days=10, seed=7) for c in day]

# --- indicator script: two SMA plots ---
ind = """//@version=5
indicator("MAs", overlay=true)
fast = ta.sma(close, 9)
slow = ta.sma(close, 21)
plot(fast, title="Fast", color=color.orange)
plot(slow, title="Slow", color=color.blue)
"""
res = compile_pine(ind).run(candles)
check("two plots", len(res["plots"]) == 2)
check("plot titles", [p["title"] for p in res["plots"]] == ["Fast", "Slow"])
check("plot color resolved", res["plots"][0]["color"] == "#e3a341")
check("sma warms up (some None then values)", res["plots"][0]["values"][0] is None and res["plots"][0]["values"][-1] is not None)
check("sma length matches candles", len(res["plots"][0]["values"]) == len(candles))

# --- comments + headers ignored, trailing // comment stripped ---
res2 = compile_pine("x = ta.sma(close, 5)  // five bar avg\nplot(x)").run(candles)
check("comment stripped, 1 plot", len(res2["plots"]) == 1)

# --- strategy with crossover entries ---
strat = """//@version=5
strategy("x")
f = ta.sma(close, 9)
s = ta.sma(close, 21)
strategy.entry("L", strategy.long, when = ta.crossover(f, s))
strategy.entry("S", strategy.short, when = ta.crossunder(f, s))
"""
r = compile_pine(strat).run(candles)
check("has long signals", sum(r["long"]) >= 1)
check("has short signals", sum(r["short"]) >= 1)

# --- longCondition / shortCondition convention ---
r3 = compile_pine("rsi = ta.rsi(close, 14)\nlongCondition = rsi < 30\nshortCondition = rsi > 70").run(candles)
check("rsi conditions evaluate", isinstance(r3["long"], list) and len(r3["long"]) == len(candles))

# --- logic + arithmetic ---
r4 = compile_pine("longCondition = close > ta.sma(close, 20) and ta.rsi(close,14) < 60").run(candles)
check("and/comparison ok", sum(r4["long"]) >= 0)

# --- errors ---
try:
    compile_pine("x = ta.supertrend(close, 3)").run(candles)
    check("unsupported fn raises", False)
except PineError:
    check("unsupported fn raises", True)

try:
    compile_pine("x = unknownvar + 1").run(candles)
    check("unknown ident raises", False)
except PineError:
    check("unknown ident raises", True)

print(f"{passed}/{passed + failed} passed")
sys.exit(1 if failed else 0)
