import os, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dryrun.sample import sample_days
from dryrun.sim import aggregate_tf
from dryrun.session import SimSession, JournalStore, PlaybookStore, compute_stats, filter_trades
from dryrun.account import AccountRules, MARKETS


def _mk(pnl, r, side="long", grade=None, setup=None, t=1_700_000_000):
    return {"pnl": pnl, "r_multiple": r, "side": side, "grade": grade,
            "setup_tags": setup or [], "open_time": t, "close_time": t,
            "mae_r": -0.2, "mfe_r": 1.1, "pct_of_best_kept": 0.6, "id": str(t) + str(pnl)}


def test_sample_days_shape_and_ohlc():
    days = sample_days(n_days=5, seed=3)
    assert len(days) == 5
    for day in days:
        assert len(day) == 360
        for c in day:
            assert c.h >= max(c.o, c.c) - 1e-6
            assert c.l <= min(c.o, c.c) + 1e-6
            assert c.l > 0


def test_session_warmup_and_elite_defaults():
    sess = SimSession.from_sample(random_start=False, seed=1)
    st = sess.state()
    assert st["market"] == "NAS100"
    assert len(st["candles"]) == st["bar_index"] + 1
    assert st["account"]["floor"] == 9_500.0        # static elite floor
    assert st["account"]["equity"] == 10_000.0
    assert st["position"] is None


def test_open_and_resolve_updates_account():
    sess = SimSession.from_sample(random_start=False, seed=1)
    entry = sess.sim.bar.c
    sess.open("long", stop=entry - 50, size=1.0, target=entry + 50)
    # reveal to the end; the position must close (target, stop, or gap)
    closed = []
    while not sess.sim.done and sess.sim.position is not None:
        closed += sess.reveal(1)
    st = sess.state()
    # either it closed (account moved) or we ran out of bars still holding
    if closed:
        assert st["account"]["equity"] != 10_000.0
        assert st["trades"]


def test_journal_roundtrip_and_review():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "journal.json")
        j = JournalStore(path)
        j.add({"pnl": 100.0, "r_multiple": 1.0, "open_time": 1_700_000_000,
               "mae_r": -0.3, "mfe_r": 1.5, "pct_of_best_kept": 0.7, "id": "a"})
        j.add({"pnl": -50.0, "r_multiple": -1.0, "open_time": 1_700_003_600,
               "mae_r": -1.0, "mfe_r": 0.4, "pct_of_best_kept": 0.0, "id": "b"})
        assert j.annotate("a", setup_tags=["Sweep"], grade="A", note="clean")
        # reload from disk -> persisted
        j2 = JournalStore(path)
        assert len(j2.trades) == 2
        assert j2.trades[0]["grade"] == "A"
        rev = j2.review()
        assert rev["count"] == 2
        assert rev["win_rate"] == 0.5
        assert rev["total_pnl"] == 50.0
        assert rev["profit_factor"] == 2.0
        assert rev["by_setup"].get("Sweep") == 1.0


def test_compute_stats_extended():
    ts = [_mk(100, 1.0, "long", "A", ["Sweep"], t=1_700_000_000),
          _mk(-50, -1.0, "short", "C", ["Breakout"], t=1_700_086_400),
          _mk(80, 0.8, "long", "A", ["Sweep"], t=1_700_172_800)]
    s = compute_stats(ts)
    assert s["count"] == 3
    assert s["largest_win"] == 100.0 and s["largest_loss"] == -50.0
    assert s["longest_win"] >= 1
    assert "distribution" in s and sum(s["distribution"].values()) == 3
    assert len(s["equity_curve"]) == 3
    assert "Sweep" in s["by_setup"]
    assert set(s["by_side"]) == {"long", "short"}


def test_filter_trades():
    ts = [_mk(100, 1.0, "long", "A", ["Sweep"]), _mk(-50, -1.0, "short", "C", ["Breakout"])]
    assert len(filter_trades(ts, {"side": "long"})) == 1
    assert len(filter_trades(ts, {"result": "win"})) == 1
    assert len(filter_trades(ts, {"setup": "Sweep"})) == 1
    assert len(filter_trades(ts, None)) == 2


def test_playbook_store_crud():
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "pb.json")
        store = PlaybookStore(p)
        pb = store.upsert({"name": "London sweep", "rules": "sweep + IFVG", "checklist": ["SMT"]})
        assert pb["id"]
        pb["name"] = "London sweep v2"; store.upsert(pb)
        store2 = PlaybookStore(p)
        assert store2.items[0]["name"] == "London sweep v2"
        assert store2.delete(pb["id"]) is True
        assert PlaybookStore(p).items == []


def test_session_timeframe_aggregates():
    s1 = SimSession.from_sample(random_start=False, seed=1, tf="1m")
    s5 = SimSession.from_sample(random_start=False, seed=1, tf="5m")
    assert s5.sim.candles and len(s5.sim.candles) < len(s1.sim.candles)
    # set_timeframe re-aggregates live and keeps the account object
    acc = s1.sim.account
    s1.set_timeframe("15m")
    assert s1.tf == "15m" and s1.sim.account is acc
    assert len(s1.sim.candles) < len(aggregate_tf(s1.base, "5m"))


if __name__ == "__main__":
    import traceback
    tests = [v for k, v in dict(globals()).items() if k.startswith("test_") and callable(v)]
    passed = 0
    for fn in tests:
        try:
            fn(); passed += 1
        except Exception:
            print(f"FAIL {fn.__name__}"); traceback.print_exc()
    print(f"\n{passed}/{len(tests)} passed")
