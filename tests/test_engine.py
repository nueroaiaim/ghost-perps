"""Engine checks for Dry Run. Run: python -I -m pytest tests -q  (or this file directly)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from datetime import date
from dryrun.account import Account, AccountRules, MarketSpec, round_to_step
from dryrun.sim import ReplaySim, Candle

SPEC = MarketSpec("composite|XYZ100", "NAS100", tick=0.25,
                  size_step=0.1, min_size=0.1, max_leverage=100.0, taker_fee_bps=0.0)


def bars(seq):
    """seq of (o,h,l,c) -> candles one minute apart."""
    return [Candle(t=1_700_000_000 + i * 60, o=o, h=h, l=l, c=c)
            for i, (o, h, l, c) in enumerate(seq)]


def fresh(spec=SPEC, **kw):
    rules = AccountRules(start_equity=10_000.0, max_loss=600.0, **kw)
    return Account(rules)


# ---------- account model ----------

def test_floor_trails_up_then_breach():
    acc = fresh()
    assert acc.floor == 9_400.0
    acc.apply(+500.0, date(2026, 1, 2))      # equity 10,500 -> new high
    assert acc.high_water == 10_500.0
    assert acc.floor == 9_900.0              # floor trailed up
    assert acc.breached is None
    acc.apply(-650.0, date(2026, 1, 2))      # equity 9,850 <= 9,900 floor
    assert acc.breached == "max_loss"


def test_static_floor_does_not_trail():
    acc = fresh(trailing=False)
    acc.apply(+1_000.0, date(2026, 1, 2))
    assert acc.floor == 9_400.0              # unchanged
    acc.apply(-900.0, date(2026, 1, 2))      # equity 10,100, well above floor
    assert acc.breached is None


def test_no_daily_loss_by_default_elite():
    acc = fresh()                            # daily_loss None
    acc.apply(-500.0, date(2026, 1, 2))      # equity 9,500, above 9,400 floor
    assert acc.breached is None              # no DLL -> survives a rough day


def test_daily_loss_when_set():
    acc = fresh(daily_loss=300.0)
    acc.apply(-120.0, date(2026, 1, 2))
    acc.apply(-200.0, date(2026, 1, 2))      # day -320 <= -300
    assert acc.breached == "daily_loss"


def test_leverage_cap_limits_size():
    acc = fresh()
    price = 20_000.0
    cap = acc.max_size(price, SPEC)          # 10,000 * 100 / 20,000 = 50
    assert abs(cap - 50.0) < 1e-6
    assert acc.leverage_capped(50.1, price, SPEC)
    assert not acc.leverage_capped(50.0, price, SPEC)


def test_payout_eligibility_and_consistency():
    acc = fresh(profit_target=800.0, min_trading_days=3, consistency_pct=0.40)
    acc.apply(+300.0, date(2026, 1, 2))
    acc.apply(+300.0, date(2026, 1, 3))
    acc.apply(+300.0, date(2026, 1, 4))      # total 900 >= 800, 3 days
    st = acc.payout_status()
    assert st["days_ok"] and st["target_ok"]
    assert st["consistency_ok"]              # best day 300 <= 0.40*900=360
    assert st["eligible"]


def test_consistency_fails_on_one_big_day():
    acc = fresh(profit_target=800.0, min_trading_days=2, consistency_pct=0.40)
    acc.apply(+850.0, date(2026, 1, 2))      # one day carries almost everything
    acc.apply(+50.0, date(2026, 1, 3))       # total 900, best 850 > 360
    st = acc.payout_status()
    assert not st["consistency_ok"]
    assert not st["eligible"]


# ---------- replay sim ----------

def test_long_hits_target():
    acc = fresh()
    sim = ReplaySim(bars([(100, 100, 100, 100), (100, 100, 100, 100),
                          (100, 112, 99, 110)]), acc, SPEC)
    sim.reveal_next()                        # bar 1, entry bar
    sim.open("long", stop=90.0, size=1.0, target=110.0)
    t = sim.reveal_next()                    # bar 2: high 112 >= 110 target
    assert t is not None and t.reason == "target"
    assert t.r_multiple == 1.0               # +10 profit on 10 risk
    assert acc.equity == 10_010.0


def test_long_stop_before_target_same_bar():
    acc = fresh()
    sim = ReplaySim(bars([(100, 100, 100, 100),
                          (100, 115, 88, 100)]), acc, SPEC)  # bar touches both
    sim.open("long", stop=90.0, size=1.0, target=110.0)
    t = sim.reveal_next()
    assert t.reason == "stop"                # worst-case assumption
    assert t.r_multiple == -1.0


def test_short_gap_stop_fills_at_open():
    acc = fresh()
    sim = ReplaySim(bars([(100, 100, 100, 100),
                          (120, 125, 118, 122)]), acc, SPEC)  # opens above stop
    sim.open("short", stop=110.0, size=1.0, target=80.0)
    t = sim.reveal_next()
    assert t.reason == "gap_stop"
    assert t.exit == 120.0                   # filled at the gap open, worse than stop
    assert t.pnl == -20.0


def test_mae_mfe_and_pct_kept():
    acc = fresh()
    # entry 100, dips to 95 (MAE), runs to 130 (MFE), exits target 120
    sim = ReplaySim(bars([(100, 100, 100, 100),
                          (100, 101, 95, 100),
                          (100, 130, 100, 120)]), acc, SPEC)
    sim.open("long", stop=90.0, size=1.0, target=120.0)
    sim.reveal_next()
    t = sim.reveal_next()
    assert t.reason == "target"
    assert t.mae_r == -0.5                   # dipped 5 on 10 risk
    assert t.mfe_r == 3.0                    # ran 30 on 10 risk
    # kept 20 of a 30 best move
    assert t.pct_of_best_kept == 0.667


def test_cannot_open_after_breach():
    acc = fresh()
    acc.apply(-650.0, date(2026, 1, 2))      # breached
    sim = ReplaySim(bars([(100, 100, 100, 100)]), acc, SPEC)
    try:
        sim.open("long", stop=90.0, size=1.0)
        assert False, "should refuse"
    except RuntimeError:
        pass


def test_elite_10k_preset_matches_published_rules():
    acc = Account(AccountRules.elite_10k())
    assert acc.rules.start_equity == 10_000.0
    assert acc.floor == 9_500.0                 # static $500 max loss
    acc.apply(+2_000.0, date(2026, 1, 2))       # big up day
    assert acc.floor == 9_500.0                 # static: floor does NOT trail up
    assert acc.rules.daily_loss is None          # no DLL
    assert acc.rules.consistency_pct is None     # no consistency rule
    assert acc.rules.min_trading_days is None    # no min days
    st = acc.payout_status()
    assert st["target_ok"]                       # +2,000 >= 1,000 target
    assert st["eligible"]


def test_exposure_cap_can_bind_before_leverage():
    # BTC: 10x leverage but $1,000,000 notional cap. At $100k equity the
    # leverage cap (10x -> $1,000,000) and exposure cap tie; raise equity and
    # exposure binds.
    spec = MarketSpec("composite|BTCUSD", "BTC", tick=1.0, size_step=0.001,
                      min_size=0.001, max_leverage=10.0, taker_fee_bps=0.0,
                      exposure_cap=1_000_000.0)
    acc = Account(AccountRules(start_equity=200_000.0, max_loss=10_000.0))
    price = 100_000.0
    # leverage would allow 200k*10/100k = 20; exposure allows 1,000,000/100k = 10
    assert abs(acc.max_size(price, spec) - 10.0) < 1e-6


def test_round_to_step():
    assert round_to_step(0.14, 0.1) == 0.1
    assert round_to_step(0.16, 0.1) == 0.2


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
