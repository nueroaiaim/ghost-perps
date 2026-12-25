"""Deterministic synthetic NAS100-style candles so Dry Run works with no key.

Not real data — a seeded random walk with session structure (a quieter
overnight, a livelier NY morning). Good enough to click through the sim and
demo every screen. Real days come from the MFP candles.history WS.
"""
from __future__ import annotations
import math
import random
from datetime import datetime, timedelta, timezone

from .sim import Candle

# a trading "day" we expose in sample mode: 06:00–12:00 ET as 1-minute bars.
# Stored in UTC (ET+5 in winter); the exact offset doesn't matter for the sim.
_SESSION_MIN = 6 * 60       # minutes into the UTC day we start each sample day
_BARS_PER_DAY = 6 * 60      # 6 hours of 1-minute bars


# start price and per-minute volatility scale by instrument (synthetic)
SAMPLE_MARKETS = {
    "NAS100": (24_000.0, 1.0), "NQ": (21_000.0, 1.0),
    "ES": (5_900.0, 0.9), "BTC": (68_000.0, 1.8),
    "ETH": (3_500.0, 2.2), "SOL": (180.0, 2.6), "XRP": (2.3, 2.8),
    "DOGE": (0.38, 3.0), "BNB": (620.0, 2.0), "AVAX": (40.0, 2.8),
    "LINK": (22.0, 2.6), "HYPE": (35.0, 3.2),
}


def sample_days(n_days: int = 10, seed: int = 7, start_price: float = 24_000.0,
                vol_scale: float = 1.0) -> list[list[Candle]]:
    """Return n_days, each a list of 1-minute Candles."""
    rng = random.Random(seed)
    price = start_price
    base = datetime(2026, 11, 2, tzinfo=timezone.utc)  # a Monday
    days: list[list[Candle]] = []
    d = 0
    made = 0
    while made < n_days:
        day0 = base + timedelta(days=d)
        d += 1
        if day0.weekday() >= 5:            # skip weekends
            continue
        made += 1
        day_open = day0 + timedelta(minutes=_SESSION_MIN)
        candles: list[Candle] = []
        # a gentle daily drift so days aren't all flat
        drift = rng.uniform(-0.04, 0.04) / _BARS_PER_DAY
        # decimals scaled to price so sub-dollar coins keep real precision
        dec = 2 if start_price >= 50 else (4 if start_price >= 1 else 6)
        rp = lambda x: round(x, dec)
        for i in range(_BARS_PER_DAY):
            t = int((day_open + timedelta(minutes=i)).timestamp())
            # livelier around the NY open (~3.5h in)
            hour_frac = i / _BARS_PER_DAY
            # volatility PROPORTIONAL to price (~0.035% baseline, ~0.095% at peak)
            vol = price * (0.00035 + 0.0006 * math.exp(-((hour_frac - 0.58) ** 2) / 0.02)) * vol_scale
            o = price
            step = rng.gauss(drift * price, vol)
            c = max(1e-6, o + step)
            # wick sizes proportional to the move + noise
            hi = max(o, c) + abs(rng.gauss(0, vol * 0.6))
            lo = max(1e-6, min(o, c) - abs(rng.gauss(0, vol * 0.6)))
            candles.append(Candle(t=t, o=rp(o), h=rp(hi), l=rp(lo), c=rp(c)))
            price = c
        days.append(candles)
    return days


def sample_day(index: int = 0, **kw) -> list[Candle]:
    days = sample_days(n_days=max(index + 1, 1), **kw)
    return days[index]
