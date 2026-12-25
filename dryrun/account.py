"""MFP account model for Dry Run.

The money rules of a MyFundedPerps account, applied to simulated trades:
trailing max-loss floor, leverage cap on size, per-side fees, size step/min,
optional daily-loss limit (off by default -> Elite), and payout eligibility
(profit target, min trading days, consistency rule).

Market constants here are defaults. The real per-market size_step / min_size /
max_leverage come from the MFP API and are already pinned in the Perps Risk
Calculator (r/r); sync them from there before shipping. Anything marked
CONFIRM is a placeholder until checked against the live account.
"""
from __future__ import annotations
from dataclasses import dataclass, field
from datetime import date
from typing import Optional


@dataclass(frozen=True)
class MarketSpec:
    key: str                     # MFP market key, e.g. "composite|XYZ100"
    name: str                    # display name, e.g. "NAS100"
    tick: float                  # price increment
    size_step: float             # smallest size increment
    min_size: float              # smallest tradable size
    max_leverage: float          # account/market leverage cap
    taker_fee_bps: float         # fee per side, basis points of notional (1 bp = 0.01%)
    exposure_cap: float | None = None  # max notional ($); MFP rejects orders over it
    point_value: float = 1.0     # $ per 1.0 price move per unit (futures: ES 50, NQ 20)
    fee_per_contract: float = 0.0  # flat $ per side per contract (futures); 0 -> use bps


# Defaults. MFP's exposure-caps page gives each market's leverage + notional
# cap; crypto fee ~0.03% (3 bps), index fee ~0.001% (0.1 bps) per fill. NAS100's
# exact leverage/notional/size_step come from the live API (the app reads them at
# runtime, like r/r) — the values below are reasonable placeholders for sample
# mode. CONFIRM size_step / min_size / exposure_cap against the live account.
MARKETS = {
    "NAS100": MarketSpec("composite|XYZ100", "NAS100", tick=0.25,
                         size_step=0.1, min_size=0.1, max_leverage=100.0,
                         taker_fee_bps=0.1, exposure_cap=None),
    "BTC": MarketSpec("composite|BTCUSD", "BTC", tick=1.0,
                      size_step=0.001, min_size=0.001, max_leverage=10.0,
                      taker_fee_bps=3.0, exposure_cap=1_000_000.0),
    # CME futures (for charting / replay of ES & NQ exports). size = contracts;
    # P&L = price move * point_value * contracts. Leverage cap set high so it
    # doesn't bind (futures use per-contract margin, not notional leverage).
    "NQ": MarketSpec("cme|NQ", "NQ", tick=0.25, size_step=1.0, min_size=1.0,
                     max_leverage=1e6, taker_fee_bps=0.0, point_value=20.0,
                     fee_per_contract=2.09),
    "ES": MarketSpec("cme|ES", "ES", tick=0.25, size_step=1.0, min_size=1.0,
                     max_leverage=1e6, taker_fee_bps=0.0, point_value=50.0,
                     fee_per_contract=2.09),
    # Popular perps (priced in USD, 1 unit = 1 coin, point_value 1). tick/step
    # scaled to price; leverage + fee are sample placeholders — confirm live.
    "ETH": MarketSpec("composite|ETHUSD", "ETH", tick=0.1, size_step=0.01, min_size=0.01,
                      max_leverage=15.0, taker_fee_bps=3.0, exposure_cap=1_000_000.0),
    "SOL": MarketSpec("composite|SOLUSD", "SOL", tick=0.01, size_step=0.1, min_size=0.1,
                      max_leverage=15.0, taker_fee_bps=3.0, exposure_cap=1_000_000.0),
    "XRP": MarketSpec("composite|XRPUSD", "XRP", tick=0.0001, size_step=1.0, min_size=1.0,
                      max_leverage=15.0, taker_fee_bps=3.0, exposure_cap=1_000_000.0),
    "DOGE": MarketSpec("composite|DOGEUSD", "DOGE", tick=0.00001, size_step=10.0, min_size=10.0,
                       max_leverage=15.0, taker_fee_bps=3.0, exposure_cap=1_000_000.0),
    "BNB": MarketSpec("composite|BNBUSD", "BNB", tick=0.05, size_step=0.01, min_size=0.01,
                      max_leverage=15.0, taker_fee_bps=3.0, exposure_cap=1_000_000.0),
    "AVAX": MarketSpec("composite|AVAXUSD", "AVAX", tick=0.01, size_step=0.1, min_size=0.1,
                       max_leverage=15.0, taker_fee_bps=3.0, exposure_cap=1_000_000.0),
    "LINK": MarketSpec("composite|LINKUSD", "LINK", tick=0.01, size_step=0.1, min_size=0.1,
                       max_leverage=15.0, taker_fee_bps=3.0, exposure_cap=1_000_000.0),
    "HYPE": MarketSpec("composite|HYPEUSD", "HYPE", tick=0.01, size_step=0.1, min_size=0.1,
                       max_leverage=15.0, taker_fee_bps=3.0, exposure_cap=1_000_000.0),
}


@dataclass
class AccountRules:
    start_equity: float
    max_loss: float                      # distance from the reference to the floor
    trailing: bool = True                # floor trails the equity high-water mark
    daily_loss: Optional[float] = None   # None -> no daily loss limit (Elite)
    profit_target: Optional[float] = None
    min_trading_days: Optional[int] = None
    consistency_pct: Optional[float] = None  # no single day > this share of total profit
    max_leverage: Optional[float] = None     # account-wide leverage cap; None -> market cap only
                                             # (MFP Elite: 40x total exposure on indices)

    @classmethod
    def elite(cls, size: float, dll: bool = False) -> "AccountRules":
        """MFP Elite (1-Step), the live model on myfundedperpetuals.com:
        10% profit target, 5% STATIC max loss (floor does not trail), 3% daily
        loss — or none for the No-DLL variant. No consistency rule, no minimum
        trading days, no time limit."""
        size = float(size)
        return cls(start_equity=size,
                   max_loss=round(0.05 * size, 2),
                   trailing=False,
                   daily_loss=(round(0.03 * size, 2) if dll else None),
                   profit_target=round(0.10 * size, 2),
                   min_trading_days=None, consistency_pct=None,
                   max_leverage=ELITE_MAX_LEVERAGE)

    @classmethod
    def elite_10k(cls) -> "AccountRules":
        # Back-compat: 10K Elite, No DLL (the account r/r was approved on).
        return cls.elite(10_000, dll=False)


# Current MFP lineup (myfundedperpetuals.com, Dec 2026). All 1-Step, STATIC
# drawdown from the starting balance, DLL resets at midnight NY, no consistency
# rule, no minimum days, no time limit. Sourced from the live site (Elite tiers,
# Direct instant) and the published rule tables (Select/Prime/Signature %).
#   Select   9% target / 3% floor / 3% daily   · $10K–$100K
#   Elite   10% target / 5% floor / 3% or none · $5K–$50K  (DLL toggle)
#   Direct   no target / 4% floor / no daily   · $2.5K–$25K (instant funded)
#   Prestige / Ascent — "Coming Soon" / promo only, rules not yet published.
#   (Prime and Signature were retired by MFP and are intentionally omitted.)
MFP_MODELS = [
    {"id": "select", "name": "Select", "target": 0.09, "maxloss": 0.03,
     "daily": 0.03, "sizes": [10_000, 25_000, 50_000, 100_000]},
    {"id": "elite", "name": "Elite", "target": 0.10, "maxloss": 0.05,
     "daily": 0.03, "sizes": [5_000, 10_000, 25_000, 50_000], "elite": True},
    {"id": "direct", "name": "Direct", "target": None, "maxloss": 0.04,
     "daily": None, "sizes": [1_000, 2_500, 5_000, 10_000, 25_000], "instant": True},
]

# Ascent is MFP's tiered "climb" prize model (not an eval): start each level at
# the same balance, keep above a fixed fail line, and hit that level's "pass at"
# balance. Cash the prize or climb to a bigger one. Confirmed from the live card
# ($5,000 Ascent): $4,750 fail line, 30 days per level, 90% prize split.
ASCENT = {
    "id": "ascent", "name": "Ascent", "start": 5_000, "fail_line": 4_750,
    # (level, pass-at balance, prize at that level)
    "levels": [(1, 5_250, None), (2, 5_400, 125), (3, 5_500, 375),
               (4, 5_750, 1_500), (5, 5_950, 7_250)],
}


# MFP Elite caps total index exposure at 40x the balance (NAS100 & SP500 40x,
# US30 25x, gold 20x, oil 10x, BTC 10x). Confirmed on myfundedperpetuals.com.
ELITE_MAX_LEVERAGE = 40.0


def _rules(size, target_pct, maxloss_pct, daily_pct, max_lev=None) -> "AccountRules":
    size = float(size)
    return AccountRules(
        start_equity=size,
        max_loss=round(maxloss_pct * size, 2),
        trailing=False,
        daily_loss=(round(daily_pct * size, 2) if daily_pct else None),
        profit_target=(round(target_pct * size, 2) if target_pct else None),
        min_trading_days=None, consistency_pct=None, max_leverage=max_lev)


def _size_tag(size) -> str:
    return (f"{size / 1000:g}k").replace(".", "_")    # 2500 -> "2_5k", 10000 -> "10k"


def _size_label(size) -> str:
    return f"${size / 1000:g}K"


def mfp_presets() -> dict:
    """preset id -> {group, label, rules} for every live MFP account type."""
    out: dict[str, dict] = {}
    for m in MFP_MODELS:
        for size in m["sizes"]:
            tag, sz = _size_tag(size), _size_label(size)
            tgt = round(m["target"] * size) if m["target"] else None
            floor = round(m["maxloss"] * size)
            daily = round(m["daily"] * size) if m["daily"] else None
            if m.get("elite"):
                out[f"elite_{tag}"] = {"group": "Elite",
                    "label": f"Elite {sz} · No DLL",
                    "rules": _rules(size, m["target"], m["maxloss"], None, ELITE_MAX_LEVERAGE)}
                out[f"elite_{tag}_dll"] = {"group": "Elite",
                    "label": f"Elite {sz} · 3% DLL",
                    "rules": _rules(size, m["target"], m["maxloss"], m["daily"], ELITE_MAX_LEVERAGE)}
            elif m.get("instant"):
                out[f"direct_{tag}"] = {"group": "Direct · Instant funded",
                    "label": f"Direct {sz}",
                    "rules": _rules(size, None, m["maxloss"], None)}
            else:
                out[f"{m['id']}_{tag}"] = {"group": m["name"],
                    "label": f"{m['name']} {sz}",
                    "rules": _rules(size, m["target"], m["maxloss"], m["daily"])}
    # Ascent — tiered prize climb. Each level is its own mini-eval: same start,
    # above the fixed fail line, up to that level's "pass at" balance.
    start, fail = ASCENT["start"], ASCENT["fail_line"]
    sz = _size_label(start)
    for lvl, passat, prize in ASCENT["levels"]:
        prize_txt = f", ${prize:,} prize" if prize else ""
        out[f"ascent_{_size_tag(start)}_l{lvl}"] = {"group": "Ascent · Prize climb",
            "label": f"Ascent {sz} · Level {lvl}",
            "rules": AccountRules(start_equity=float(start), max_loss=float(start - fail),
                                  trailing=False, daily_loss=None,
                                  profit_target=float(passat - start),
                                  min_trading_days=None, consistency_pct=None)}
    return out


class Account:
    """Tracks equity, the trailing floor, and whether a rule has been broken."""

    def __init__(self, rules: AccountRules):
        self.rules = rules
        self.equity = rules.start_equity
        self.high_water = rules.start_equity
        self.day_pnl: dict[date, float] = {}
        self.breached: Optional[str] = None  # None, "max_loss", or "daily_loss"

    # --- floor ---
    @property
    def floor(self) -> float:
        base = self.high_water if self.rules.trailing else self.rules.start_equity
        return base - self.rules.max_loss

    @property
    def room_to_floor(self) -> float:
        return self.equity - self.floor

    # --- sizing ---
    def effective_leverage(self, spec: MarketSpec) -> float:
        """The hard leverage ceiling: the tighter of the market's cap and the
        account plan's cap (e.g. MFP Elite = 40x)."""
        caps = [spec.max_leverage]
        if self.rules.max_leverage:
            caps.append(self.rules.max_leverage)
        return min(caps)

    def max_size(self, price: float, spec: MarketSpec, leverage: float | None = None) -> float:
        """Largest size allowed at this price: the tighter of the leverage cap
        and the market's notional exposure cap, floored to the size step. If a
        chosen `leverage` is given, it is clamped to the hard ceiling and used
        in place of the max (so a lower chosen leverage lowers the max size)."""
        if price <= 0:
            return 0.0
        ceiling = self.effective_leverage(spec)
        use_lev = ceiling if leverage is None else max(0.0, min(float(leverage), ceiling))
        by_leverage = self.equity * use_lev / price
        by_exposure = (spec.exposure_cap / price) if spec.exposure_cap else float("inf")
        raw = min(by_leverage, by_exposure)
        stepped = _floor_to_step(raw, spec.size_step)
        return stepped if stepped >= spec.min_size else 0.0

    def leverage_capped(self, wanted: float, price: float, spec: MarketSpec) -> bool:
        # validate against the hard ceiling (not the chosen display leverage)
        return wanted > self.max_size(price, spec) + 1e-9

    def reset_funded(self) -> None:
        """Passing an eval resets the balance to the starting size for the funded
        stage — eval profit does not carry over (MFP behaviour)."""
        self.equity = self.rules.start_equity
        self.high_water = self.rules.start_equity
        self.day_pnl = {}

    # --- applying a trade ---
    def apply(self, pnl: float, day: date) -> None:
        """Book a closed trade's P&L and update floor / breach state."""
        self.equity += pnl
        self.day_pnl[day] = self.day_pnl.get(day, 0.0) + pnl
        if self.equity > self.high_water:
            self.high_water = self.equity
        if self.breached is None:
            if self.equity <= self.floor + 1e-9:
                self.breached = "max_loss"
            elif (self.rules.daily_loss is not None
                  and self.day_pnl[day] <= -self.rules.daily_loss + 1e-9):
                self.breached = "daily_loss"

    # --- payout ---
    @property
    def total_profit(self) -> float:
        return self.equity - self.rules.start_equity

    @property
    def days_traded(self) -> int:
        return sum(1 for v in self.day_pnl.values() if v != 0.0)

    def consistency_ok(self) -> bool:
        if self.rules.consistency_pct is None:
            return True
        if self.total_profit <= 0:
            return False
        best_day = max((v for v in self.day_pnl.values()), default=0.0)
        return best_day <= self.rules.consistency_pct * self.total_profit + 1e-9

    def payout_status(self) -> dict:
        r = self.rules
        target_ok = r.profit_target is None or self.total_profit >= r.profit_target - 1e-9
        days_ok = r.min_trading_days is None or self.days_traded >= r.min_trading_days
        cons_ok = self.consistency_ok()
        profit_ok = self.total_profit > 1e-9   # can't be payout-eligible at/below breakeven
        return {
            "eligible": bool(self.breached is None and profit_ok and target_ok and days_ok and cons_ok),
            "breached": self.breached,
            "total_profit": round(self.total_profit, 2),
            "profit_target": r.profit_target,
            "target_ok": target_ok,
            "days_traded": self.days_traded,
            "min_trading_days": r.min_trading_days,
            "days_ok": days_ok,
            "consistency_ok": cons_ok,
            "room_to_floor": round(self.room_to_floor, 2),
        }


def _floor_to_step(value: float, step: float) -> float:
    if step <= 0:
        return value
    n = int((value + 1e-9) / step)
    return round(n * step, 10)


def round_to_step(value: float, step: float) -> float:
    """Nearest valid size on the step grid (not floored)."""
    if step <= 0:
        return value
    n = round(value / step)
    return round(n * step, 10)
