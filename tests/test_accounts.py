"""MFP account-type presets: Select, Elite (DLL toggle), Direct (instant), Ascent."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from dryrun.account import mfp_presets, AccountRules
from dryrun.server import build_rules

passed = failed = 0


def check(name, cond):
    global passed, failed
    if cond:
        passed += 1
    else:
        failed += 1
        print(f"  FAIL: {name}")


p = mfp_presets()
groups = {}
for k, v in p.items():
    groups.setdefault(v["group"], []).append(k)

check("22 presets total", len(p) == 22)
check("Select has 4", len(groups.get("Select", [])) == 4)
check("Elite has 8", len(groups.get("Elite", [])) == 8)
check("Direct has 5", len(groups.get("Direct · Instant funded", [])) == 5)
check("Ascent has 5", len(groups.get("Ascent · Prize climb", [])) == 5)
check("no Prime", not any("prime" in k for k in p))
check("no Signature", not any("signature" in k for k in p))

# Select: 9% target / 3% floor / 3% daily
s = p["select_10k"]["rules"]
check("select target 9%", s.profit_target == 900)
check("select floor 3%", s.max_loss == 300)
check("select daily 3%", s.daily_loss == 300)
check("select static", s.trailing is False)

# Elite: 10% / 5% static, No-DLL vs DLL
check("elite 10k no-dll daily None", p["elite_10k"]["rules"].daily_loss is None)
check("elite 10k dll daily 300", p["elite_10k_dll"]["rules"].daily_loss == 300)
check("elite 50k target 5000", p["elite_50k"]["rules"].profit_target == 5000)

# Direct: instant — no target, 4% static floor, no daily. $1K exists.
d = p["direct_1k"]["rules"]
check("direct 1k floor 4% = 40", d.max_loss == 40)
check("direct no target", d.profit_target is None)
check("direct no daily", d.daily_loss is None)
check("direct 25k floor 1000", p["direct_25k"]["rules"].max_loss == 1000)

# Ascent: start 5000, 250 fail-line, per-level pass-at targets
a4 = p["ascent_5k_l4"]["rules"]
check("ascent start 5000", a4.start_equity == 5000)
check("ascent fail line 250", a4.max_loss == 250)
check("ascent L4 target 750", a4.profit_target == 750)   # pass at 5750
check("ascent L1 target 250", p["ascent_5k_l1"]["rules"].profit_target == 250)
check("ascent L5 target 950", p["ascent_5k_l5"]["rules"].profit_target == 950)

# build_rules routing + back-compat
check("build_rules select", build_rules({"preset": "select_25k"}).profit_target == 2250)
check("build_rules ascent", build_rules({"preset": "ascent_5k_l5"}).profit_target == 950)
check("build_rules default elite_10k", build_rules({}).start_equity == 10_000.0)
check("build_rules custom", build_rules({"preset": "custom", "rules": {"start_equity": 20000, "max_loss": 1000}}).start_equity == 20000.0)
check("elite_10k back-compat", AccountRules.elite_10k().daily_loss is None)

print(f"{passed}/{passed + failed} passed")
sys.exit(1 if failed else 0)
