"""Live-forward session tests — forward-only bars, price-cross exits, scoring.
Uses MockFeed (no network). Run: python3 tests/test_live.py"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dryrun.account import AccountRules, MARKETS
from dryrun.live import LiveSession, MockFeed, QuotePollFeed, WSFeed


def _candle_ev(ot_ms, o, h, l, c, interval="1m"):
    return {"provider": "binance", "symbol": "BTCUSDT", "interval": interval,
            "openTime": ot_ms, "closeTime": ot_ms + 59000,
            "open": str(o), "high": str(h), "low": str(l), "close": str(c),
            "volume": "1.0", "isFinal": False}

PASS = 0
FAIL = 0


def ok(cond, msg):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print(f"  FAIL: {msg}")


def test_bars_form_forward():
    s = LiveSession(MARKETS["BTC"], AccountRules.elite_10k())
    # three ticks in the same minute -> one forming bar, OHLC tracks
    t0 = 1_700_000_000_000  # ms, minute-aligned-ish
    s.on_tick(100.0, t0)
    s.on_tick(105.0, t0 + 1000)
    s.on_tick(95.0, t0 + 2000)
    ok(len(s.base) == 1, "one forming bar in the same minute")
    c = s.base[0]
    ok(c.o == 100.0 and c.h == 105.0 and c.l == 95.0 and c.c == 95.0, "OHLC folds live price")
    # next minute -> new bar
    s.on_tick(96.0, t0 + 61_000)
    ok(len(s.base) == 2, "minute roll starts a new bar")
    st = s.state()
    ok(st["live"] is True and st["bar_count"] == 2 and st["done"] is False, "state is live + forward")


def test_long_target_cross():
    s = LiveSession(MARKETS["BTC"], AccountRules.elite_10k())
    t0 = 1_700_000_000_000
    s.on_tick(100.0, t0)
    s.open("long", stop=99.0, size=1.0, target=102.0)
    closed = s.on_tick(101.0, t0 + 1000)      # not yet
    ok(closed is None and s.sim.position is not None, "no exit before target")
    closed = s.on_tick(102.5, t0 + 2000)      # crosses target
    ok(closed is not None, "target cross closes the trade")
    ok(closed and closed["reason"] == "target", "reason=target")
    ok(closed and closed["exit"] == 102.0, "fills at the target level")
    ok(s.sim.position is None, "flat after target")


def test_short_stop_cross():
    s = LiveSession(MARKETS["BTC"], AccountRules.elite_10k())
    t0 = 1_700_000_000_000
    s.on_tick(100.0, t0)
    s.open("short", stop=101.0, size=1.0, target=97.0)
    closed = s.on_tick(101.5, t0 + 1000)      # stop crossed
    ok(closed is not None and closed["reason"] == "stop", "short stop cross closes")
    ok(closed and closed["exit"] == 101.0, "fills at stop level")
    ok(closed and closed["pnl"] < 0, "losing trade is negative")


def test_manual_close_and_journal_shape():
    s = LiveSession(MARKETS["BTC"], AccountRules.elite_10k())
    t0 = 1_700_000_000_000
    s.on_tick(100.0, t0)
    s.open("long", stop=98.0, size=1.0, target=None)
    s.on_tick(103.0, t0 + 1000)
    closed = s.close()
    ok(closed["reason"] == "manual", "manual close")
    ok(closed["exit"] == 103.0, "closes at last price")
    for k in ("side", "entry", "exit", "pnl", "r_multiple", "open_time", "close_time"):
        ok(k in closed, f"journal field {k}")
    ok(len(s.sim.trades) == 1, "trade recorded")


def test_no_order_before_price():
    s = LiveSession(MARKETS["BTC"], AccountRules.elite_10k())
    try:
        s.open("long", stop=1.0, size=1.0)
        ok(False, "should reject order before first price")
    except RuntimeError:
        ok(True, "order rejected before first price")


def test_mock_feed_loop():
    async def run():
        feed = MockFeed(start=100.0, seed=3)
        s = LiveSession(MARKETS["BTC"], AccountRules.elite_10k())
        mid = await feed.resolve(MARKETS["BTC"])
        ok(mid is not None, "mock resolves a market id")
        base_t = 1_700_000_000_000
        for i in range(400):                 # ~400 ticks across several minutes
            p = await feed.quote(mid)
            s.on_tick(p, base_t + i * 1000)
        ok(len(s.base) >= 5, "several bars formed from the feed")
        ok(s.state()["feed_ok"] is True, "feed marked ok")
    asyncio.run(run())


def test_ws_subscribe_message():
    f = WSFeed("https://developers.myfundedperpetuals.com", "fp_live_x", history=250)
    sub = f.build_sub("BTCUSDT", "binance", ["1m"])
    ok(sub["op"] == "sub" and sub["channel"] == "candles", "sub op+channel")
    pl = sub["payload"]
    ok(pl["symbols"] == ["BTCUSDT"], "symbols carries the coin")
    ok(pl["providers"] == ["binance"], "providers carries the provider")
    ok(pl["intervals"] == ["1m"], "intervals set")
    ok(pl["historyLimit"] == 250, "historyLimit for backfill")
    # provider omitted when unknown
    sub2 = f.build_sub("NAS100", None, ["1m"])
    ok("providers" not in sub2["payload"], "no providers key when provider is None")


def test_ws_candle_ingestion():
    s = LiveSession(MARKETS["BTC"], AccountRules.elite_10k())
    t0 = 1_700_000_040_000  # minute-aligned ms
    # history backfill: three finalised bars appended in order
    s.on_candle(_candle_ev(t0, 100, 101, 99, 100.5))
    s.on_candle(_candle_ev(t0 + 60000, 100.5, 102, 100, 101.8))
    s.on_candle(_candle_ev(t0 + 120000, 101.8, 103, 101, 102.4))
    ok(len(s.base) == 3, f"three bars appended from candle events (got {len(s.base)})")
    # a same-openTime event REPLACES the forming bar (live update), not append
    s.on_candle(_candle_ev(t0 + 120000, 101.8, 104, 101, 103.9))
    ok(len(s.base) == 3, "same openTime replaces, not appends")
    ok(s.base[-1].h == 104.0 and s.base[-1].c == 103.9, "forming bar updated in place")
    ok(s.last_price == 103.9, "last price tracks the close")
    # stale (older) event is ignored
    s.on_candle(_candle_ev(t0, 1, 1, 1, 1))
    ok(len(s.base) == 3 and s.base[0].o == 100, "stale out-of-order event ignored")


def test_ws_candle_exits():
    s = LiveSession(MARKETS["BTC"], AccountRules.elite_10k())
    t0 = 1_700_000_040_000
    s.on_candle(_candle_ev(t0, 100, 100, 100, 100))
    s.open("long", stop=98.0, size=1.0, target=105.0)
    # a bar whose low dips to the stop closes at the stop (range-based, worst case)
    closed = s.on_candle(_candle_ev(t0 + 60000, 100, 101, 97.5, 99))
    ok(closed is not None and closed["reason"] == "stop", "range low hits stop")
    ok(closed and closed["exit"] == 98.0, "fills at stop level")
    # target side
    s2 = LiveSession(MARKETS["BTC"], AccountRules.elite_10k())
    s2.on_candle(_candle_ev(t0, 100, 100, 100, 100))
    s2.open("long", stop=98.0, size=1.0, target=105.0)
    c2 = s2.on_candle(_candle_ev(t0 + 60000, 100, 106, 100, 105.5))
    ok(c2 is not None and c2["reason"] == "target" and c2["exit"] == 105.0, "range high hits target")


def test_ws_frame_routing():
    s = LiveSession(MARKETS["BTC"], AccountRules.elite_10k())
    f = WSFeed("https://developers.myfundedperpetuals.com", "fp_live_x")
    journaled = []
    frame = {"op": "events", "sub": "abc", "events": [
        _candle_ev(1_700_000_040_000, 100, 101, 99, 100.5),
        _candle_ev(1_700_000_100_000, 100.5, 102, 100, 101),
    ]}
    f.handle_frame(s, frame, on_closed=lambda c: journaled.append(c))
    ok(len(s.base) == 2, "events frame ingests each candle")
    # error frame marks the feed
    f.handle_frame(s, {"op": "error", "message": "bad sub"}, on_closed=None)
    ok(s.feed_ok is False and "bad sub" in s.feed_msg, "error frame marks feed error")


def test_ws_on_update_fires():
    s = LiveSession(MARKETS["BTC"], AccountRules.elite_10k())
    f = WSFeed("https://developers.myfundedperpetuals.com", "fp_live_x")
    hits = []
    on_up = lambda: hits.append(1)
    # a candle-events frame fires on_update once
    f.handle_frame(s, {"op": "events", "events": [_candle_ev(1_700_000_040_000, 100, 101, 99, 100.5)]},
                   on_closed=None, on_update=on_up)
    ok(len(hits) == 1, "events frame fires on_update once")
    # an error frame fires it too
    f.handle_frame(s, {"op": "error", "message": "x"}, on_closed=None, on_update=on_up)
    ok(len(hits) == 2, "error frame fires on_update")
    # an empty events frame does not
    f.handle_frame(s, {"op": "events", "events": []}, on_closed=None, on_update=on_up)
    ok(len(hits) == 2, "empty events frame does not fire on_update")
    # a control frame does not
    f.handle_frame(s, {"op": "pong"}, on_closed=None, on_update=on_up)
    ok(len(hits) == 2, "control frame does not fire on_update")


def test_rest_host_by_key():
    from dryrun.mfp import rest_for_key, LIVE_REST, SANDBOX_REST
    ok(rest_for_key("fp_live_abc") == LIVE_REST, "live key -> live host")
    ok(rest_for_key("fp_test_abc") == SANDBOX_REST, "test key -> sandbox host")
    ok(rest_for_key(None) == LIVE_REST, "no key -> live host default")


def test_live_timeframe_switch():
    s = LiveSession(MARKETS["BTC"], AccountRules.elite_10k())
    t0 = 1_700_000_040_000
    for m in range(5):
        s.on_candle(_candle_ev(t0 + m * 60_000, 100.0 + m, 100.5 + m, 99.5 + m, 100.2 + m, "1m"))
    ok(s.state()["bar_count"] == 5, "five native 1m bars")
    # switching TF clears the base and flips the native interval (server resubscribes)
    s.set_tf("1h")
    ok(s.tf == "1h" and s.native_interval == "1h", "tf + native interval switch to 1h")
    ok(s.state()["bar_count"] == 0, "base cleared for the new interval's native history")
    s.on_candle(_candle_ev(t0 + 300_000, 1, 1, 1, 1, "1m"))      # stale interval
    ok(s.state()["bar_count"] == 0, "stale 1m events ignored after switching to 1h")
    s.on_candle(_candle_ev(t0, 100, 110, 95, 108, "1h"))
    s.on_candle(_candle_ev(t0 + 3_600_000, 108, 115, 106, 112, "1h"))
    ok(s.state()["bar_count"] == 2, "native 1h bars append")
    s.set_tf("30s")                          # unsupported TF ignored
    ok(s.tf == "1h", "unsupported TF ignored, stays 1h")


def test_unrealized_floor_and_pass():
    from dryrun.account import AccountRules
    t0 = 1_700_000_040_000
    s = LiveSession(MARKETS["BTC"], AccountRules(start_equity=1000, max_loss=100, trailing=False, profit_target=200))
    s.on_candle(_candle_ev(t0, 100, 100, 100, 100, "1m"))
    s.open("long", stop=None, size=10, target=None)        # naked; floor-liq at 90
    c = s.on_candle(_candle_ev(t0 + 60000, 100, 101, 89, 95, "1m"))
    ok(c is not None and c["reason"] == "liquidation", "unrealized loss to floor force-closes")
    ok(abs(c["exit"] - 90.0) < 0.3, "closes near the floor-liquidation price")
    ok(s.sim.account.breached is not None, "account is failed on floor breach")
    # fresh account rallies to the pass level -> closes + passes
    s2 = LiveSession(MARKETS["BTC"], AccountRules(start_equity=1000, max_loss=100, trailing=False, profit_target=200))
    s2.on_candle(_candle_ev(t0, 100, 100, 100, 100, "1m"))
    s2.open("long", stop=None, size=10, target=None)       # pass price at 120
    c2 = s2.on_candle(_candle_ev(t0 + 60000, 100, 121, 100, 118, "1m"))
    ok(c2 is not None and abs(c2["exit"] - 120.0) < 0.3, "closes near the pass price on unrealized gain")
    ok(s2.sim.account.payout_status()["eligible"], "account passes (eligible)")


def test_entry_bar_no_retro_exit():
    from dryrun.account import AccountRules
    t0 = 1_700_000_040_000
    s = LiveSession(MARKETS["BTC"], AccountRules(start_equity=1000, max_loss=100, trailing=False, profit_target=200))
    s.on_candle(_candle_ev(t0, 100, 100, 100, 100, "1m"))   # bar0, entry bar
    s.open("long", stop=None, size=10, target=None)          # pass price ~120
    # same-openTime update whose HIGH already blew past the pass price, but that
    # spike happened BEFORE entry — must NOT retro-trigger a pass on the entry bar
    c = s.on_candle(_candle_ev(t0, 100, 125, 100, 101, "1m"))
    ok(c is None, "pre-entry spike on the entry bar does not retro-trigger a pass")
    ok(s.sim.position is not None, "still in the position after the entry-bar spike")
    # a genuinely new bar that rallies past the pass price does close + pass
    c2 = s.on_candle(_candle_ev(t0 + 60000, 101, 125, 101, 124, "1m"))
    ok(c2 is not None, "a real post-entry rally on a new bar passes")


def test_tf_switch_history_no_retro_exit():
    from dryrun.account import AccountRules
    t0 = 1_700_000_040_000
    s = LiveSession(MARKETS["BTC"], AccountRules(start_equity=1000, max_loss=100, trailing=False, profit_target=200))
    s.on_candle(_candle_ev(t0, 100, 100, 100, 100, "1m"))
    s.on_candle(_candle_ev(t0 + 60000, 100, 100, 100, 100, "1m"))
    s.open("long", stop=None, size=10, target=None)        # entry 100, pass ~120
    # switch TF: base clears, WS resubscribes + backfills HISTORY (bars before entry)
    s.set_tf("1h")
    c = s.on_candle(_candle_ev(t0 - 3_600_000, 100, 180, 90, 110, "1h"))   # pre-entry, wild high
    ok(c is None and s.sim.position is not None, "pre-entry history bar does not retro-pass on TF switch")
    c2 = s.on_candle(_candle_ev(t0 - 7_200_000, 100, 500, 50, 110, "1h"))  # older, huge range
    ok(c2 is None and s.sim.position is not None, "older history bar also ignored")
    # a genuine post-entry 1h bar that rallies past the pass price still passes
    c3 = s.on_candle(_candle_ev(t0 + 3_600_000, 110, 130, 108, 128, "1h"))
    ok(c3 is not None, "real post-entry bar passes")


def test_stop_target_side_validation():
    s = LiveSession(MARKETS["BTC"], AccountRules.elite_10k())
    t0 = 1_700_000_040_000
    s.on_candle(_candle_ev(t0, 100, 100, 100, 100, "1m"))
    s.open("long", stop=None, size=1, target=None)   # mark ~100
    # long: stop above market is a free win -> rejected
    bad = False
    try: s.move_stop(105)
    except ValueError: bad = True
    ok(bad, "long stop above the market is rejected")
    s.move_stop(95); ok(s.sim.position.stop == 95, "long stop below the market is accepted")
    # long: target below market rejected, above accepted
    bad = False
    try: s.set_target(95)
    except ValueError: bad = True
    ok(bad, "long target below the market is rejected")
    s.set_target(120); ok(s.sim.position.target == 120, "long target above the market is accepted")


def test_stopless_entry():
    s = LiveSession(MARKETS["BTC"], AccountRules.elite_10k())
    t0 = 1_700_000_040_000
    s.on_candle(_candle_ev(t0, 100, 100, 100, 100))
    s.open("long", stop=None, size=1.0, target=None)   # naked market entry
    ok(s.sim.position is not None and s.sim.position.stop is None, "stopless position opens")
    # a big down bar must NOT close it (no stop)
    c = s.on_candle(_candle_ev(t0 + 60000, 100, 101, 80, 85))
    ok(c is None and s.sim.position is not None, "no stop -> no stop-out")
    # add a stop below the current market (valid), then a dip triggers it
    s.move_stop(83.0)
    c2 = s.on_candle(_candle_ev(t0 + 120000, 85, 86, 82, 84))
    ok(c2 is not None and c2["reason"] == "stop", "added stop then triggers")
    # stopless manual close works and R is 0 (N/A)
    s2 = LiveSession(MARKETS["BTC"], AccountRules.elite_10k())
    s2.on_candle(_candle_ev(t0, 100, 100, 100, 100))
    s2.open("short", stop=None, size=1.0)
    s2.on_candle(_candle_ev(t0 + 60000, 100, 101, 98, 98.5))
    closed = s2.close()
    ok(closed["reason"] == "manual" and closed["r_multiple"] == 0, "stopless close, R is 0")


if __name__ == "__main__":
    for fn in [test_bars_form_forward, test_long_target_cross, test_short_stop_cross,
               test_manual_close_and_journal_shape, test_no_order_before_price,
               test_mock_feed_loop, test_rest_host_by_key, test_live_timeframe_switch,
               test_ws_subscribe_message, test_ws_candle_ingestion, test_ws_candle_exits,
               test_ws_frame_routing, test_ws_on_update_fires, test_stopless_entry,
               test_unrealized_floor_and_pass, test_entry_bar_no_retro_exit,
               test_tf_switch_history_no_retro_exit, test_stop_target_side_validation]:
        fn()
    print(f"test_live: {PASS} passed, {FAIL} failed")
    sys.exit(1 if FAIL else 0)


def test_backfill_out_of_order_kept():
    """History bars that stream in AFTER a newer live bar must be kept and
    time-ordered, not dropped as 'out of order' (the revamp regression)."""
    from dryrun.live import LiveSession
    from dryrun.account import AccountRules, MARKETS
    ls = LiveSession(MARKETS["NAS100"], AccountRules.elite(10000))

    def ev(ot_s, px):
        ms = ot_s * 1000
        return {"interval": "1m", "openTime": ms, "closeTime": ms + 60000,
                "open": px, "high": px + 2, "low": px - 2, "close": px + 1}

    ls.on_candle(ev(1000 * 60, 25100))                       # newest arrives first
    for k in range(300):                                      # 300 older history bars after
        ls.on_candle(ev((700 + k) * 60, 25000 + k))

    assert len(ls.base) == 301                                # all kept (old code: 1)
    ts = [c.t for c in ls.base]
    assert ts == sorted(ts)                                   # time-ordered
    assert len(ts) == len(set(ts))                            # no dupes
    assert ls.base[-1].t == 1000 * 60                         # newest still newest
    assert ls.sim.cursor == len(ls.base) - 1

    n = len(ls.base)
    ls.on_candle(ev(850 * 60, 99999))                         # re-send an existing ts
    assert len(ls.base) == n                                  # updates in place, no growth
    assert any(c.t == 850 * 60 and c.c == 100000.0 for c in ls.base)


def test_feed_target_rejects_other_provider_and_symbol():
    """A coin MFP streams from several providers must not mix two price series
    (the BTC 49k/27k glitch). Only the pinned symbol+provider is ingested."""
    from dryrun.live import LiveSession
    from dryrun.account import AccountRules, MARKETS
    ls = LiveSession(MARKETS["NAS100"], AccountRules.elite(10000))
    ls.set_feed_target("BTCUSDT", "binance")

    def ev(ot_s, px, sym="BTCUSDT", prov="binance"):
        ms = ot_s * 1000
        return {"interval": "1m", "symbol": sym, "provider": prov,
                "openTime": ms, "closeTime": ms + 60000,
                "open": px, "high": px + 5, "low": px - 5, "close": px + 1}

    for k in range(5):
        ls.on_candle(ev((100 + k) * 60, 49500 + k))
    ls.on_candle(ev(103 * 60, 27934, prov="composite"))   # wrong provider
    ls.on_candle(ev(104 * 60, 27000, sym="BTC-PERP"))      # wrong symbol
    assert len(ls.base) == 5
    assert all(49000 < c.c < 50000 for c in ls.base)       # no 27k contamination


def test_tf_switch_keeps_base_and_aggregates():
    """Switching timeframe re-aggregates the kept 1m history instead of clearing
    it (the revamp regression that reset the chart to a few bars)."""
    from dryrun.live import LiveSession
    from dryrun.account import AccountRules, MARKETS
    ls = LiveSession(MARKETS["NAS100"], AccountRules.elite(10000))
    for k in range(30):
        ls.on_candle({"interval": "1m", "openTime": k * 60000,
                      "open": 100 + k, "high": 101 + k, "low": 99 + k, "close": 100.5 + k})
    assert len(ls.state()["candles"]) == 30          # 1m
    ls.set_tf("5m")
    assert len(ls.base) == 30                         # base NOT cleared
    assert len(ls.state()["candles"]) == 6           # 30 1m -> 6 5m
    assert ls.state()["timeframe"] == "5m"
