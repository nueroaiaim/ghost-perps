import sys, os; sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from dryrun.account import AccountRules, MARKETS
from dryrun.live import LiveSession

def c(ot,o,h,l,cl): return {"interval":"1m","openTime":ot,"closeTime":ot+60000,"open":o,"high":h,"low":l,"close":cl}

def test_elite_leverage_cap():
    ls=LiveSession(MARKETS["NAS100"], AccountRules.elite(10_000))
    assert ls.sim.account.effective_leverage(MARKETS["NAS100"])==40.0
    assert ls.set_leverage(100)==40.0
    assert ls.set_leverage(10)==10.0

def test_chosen_leverage_scales_max_size():
    ls=LiveSession(MARKETS["NAS100"], AccountRules.elite(10_000)); ls.on_candle(c(0,27900,27905,27895,27900))
    a=ls.sim.account; mk=ls._mark()
    assert a.max_size(mk,ls.spec,10) < a.max_size(mk,ls.spec,40)

def test_buy_limit_triggers_on_dip():
    ls=LiveSession(MARKETS["NAS100"], AccountRules.elite(10_000)); ls.on_candle(c(0,27900,27905,27895,27900))
    ls.place_order("long","limit",27850,1.0,stop=27800,target=27950)
    ls.on_candle(c(60000,27890,27895,27840,27860))
    assert ls.sim.position and ls.sim.position.side=="long" and not ls.pending

def test_buy_stop_triggers_on_breakout():
    ls=LiveSession(MARKETS["NAS100"], AccountRules.elite(10_000)); ls.on_candle(c(0,27900,27905,27895,27900))
    ls.place_order("long","stop",27950,1.0)
    ls.on_candle(c(60000,27905,27960,27900,27955))
    assert ls.sim.position and ls.sim.position.side=="long"

def test_directional_guards():
    ls=LiveSession(MARKETS["NAS100"], AccountRules.elite(10_000)); ls.on_candle(c(0,27900,27905,27895,27900))
    for args in [("long","limit",27950,1.0),("short","limit",27850,1.0),
                 ("long","stop",27850,1.0),("short","stop",27950,1.0)]:
        try: ls.place_order(*args); assert False, f"should reject {args}"
        except ValueError: pass

def test_stop_limit_converts_then_fills():
    ls=LiveSession(MARKETS["NAS100"], AccountRules.elite(10_000)); ls.on_candle(c(0,27900,27905,27895,27900))
    ls.place_order("long","stop_limit",27950,1.0,limit_price=27955)
    ls.on_candle(c(60000,27905,27960,27948,27958))  # trips stop; limit 27955 within bar
    # after conversion the resting limit fills on the same/next qualifying bar
    ls.on_candle(c(120000,27958,27960,27950,27956))
    assert ls.sim.position and ls.sim.position.side=="long"

def test_cancel():
    ls=LiveSession(MARKETS["NAS100"], AccountRules.elite(10_000)); ls.on_candle(c(0,27900,27905,27895,27900))
    oid=ls.place_order("long","limit",27800,1.0); ls.cancel_order(oid); assert not ls.pending
    ls.place_order("long","limit",27800,1.0); ls.cancel_all(); assert not ls.pending

if __name__=="__main__":
    for n,f in sorted(globals().items()):
        if n.startswith("test_") and callable(f): f(); print("ok",n)
    print("ALL PASS")
