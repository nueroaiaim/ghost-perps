"""Account lifecycle: eval -> funded -> payouts, Direct instant, Ascent climb."""
import asyncio
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from dryrun.server import DryRunServer
from dryrun.session import SimSession
from dryrun.account import AccountRules

passed = failed = 0


def check(name, cond):
    global passed, failed
    if cond:
        passed += 1
    else:
        failed += 1
        print(f"  FAIL: {name}")


class FakeReq:
    def __init__(self, d): self._d = d
    async def json(self): return self._d


def srv():
    d = tempfile.mkdtemp()
    s = DryRunServer(journal_path=os.path.join(d, "j.json"),
                     playbook_path=os.path.join(d, "p.json"))
    s.session = SimSession.from_sample(random_start=False, seed=1, tf="5m",
                                       rules=AccountRules.elite_10k())
    return s


# --- eval -> funded ---
s = srv()
s._init_lifecycle("elite_10k")
check("starts in eval", s.lc["phase"] == "eval")
acc = s.session.sim.account
acc.equity = acc.rules.start_equity + acc.rules.profit_target + 5   # hit target
s._advance_lifecycle()
check("eval passes to funded", s.lc["phase"] == "funded")
check("funded balance resets to start", abs(acc.equity - acc.rules.start_equity) < 1e-6)
# earn profit in the funded stage (eval profit didn't carry), then payout
acc.equity = acc.rules.start_equity + 800
view = s._lifecycle_view()
check("view reports funded + can_payout", view["phase"] == "funded" and view["can_payout"])

# --- payout reduces equity, logs it ---
before = acc.equity
asyncio.run(s.payout(FakeReq({"amount": 500})))
check("payout logged", s.lc["total_paid"] == 500.0 and len(s.lc["payouts"]) == 1)
check("payout reduced equity", abs(acc.equity - (before - 500)) < 1e-6)

# min payout enforced
r = asyncio.run(s.payout(FakeReq({"amount": 50})))
check("min payout enforced", r.status == 400)

# can't withdraw more than profit
r = asyncio.run(s.payout(FakeReq({"amount": 999999})))
check("overdraw blocked", r.status == 400)

# --- breach ---
s2 = srv(); s2._init_lifecycle("elite_10k")
a2 = s2.session.sim.account
a2.equity = a2.floor - 1; a2.breached = "max_loss"
s2._advance_lifecycle()
check("breach detected", s2.lc["phase"] == "breached")

# --- Direct is instant-funded ---
s3 = srv(); s3._init_lifecycle("direct_1k")
check("direct starts funded", s3.lc["phase"] == "funded")

# --- Ascent climb ---
s4 = srv()
s4.session = SimSession.from_sample(random_start=False, seed=1, tf="5m",
                                    rules=__import__("dryrun.account", fromlist=["mfp_presets"]).mfp_presets()["ascent_5k_l1"]["rules"])
s4._init_lifecycle("ascent_5k_l1")
check("ascent starts climb L1", s4.lc["phase"] == "climb" and s4.lc["level"] == 1)
a4 = s4.session.sim.account
a4.equity = a4.rules.start_equity + a4.rules.profit_target + 5   # clear level 1 pass-at
asyncio.run(s4.ascent_climb(FakeReq({})))
check("ascent advances to L2", s4.lc["level"] == 2)
check("ascent L2 target updated", abs(a4.rules.profit_target - 400) < 1e-6)   # 5400-5000

print(f"{passed}/{passed + failed} passed")
sys.exit(1 if failed else 0)
