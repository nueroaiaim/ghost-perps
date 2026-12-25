"""MFP access for Dry Run: key storage, account specs, and historical candles.

Read only. The Live, Read-Only key is pasted once in the app and kept in the OS
credential store (keyring) — never written to a file, logged, or sent to the
page. Historical candles come from the candles.history WebSocket, one request
per trading day, cached on disk so a day is pulled once.

Candle fetching sits behind CandleSource so the server runs on bundled sample
data with no key, and on live MFP data when a key is present.
"""
from __future__ import annotations
import asyncio
import json
import os
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Optional, Protocol

from .sim import Candle

KEYRING_SERVICE = "Dry Run"
KEYRING_USER = "live-read-only"
SYNC_USER = "trade-sync"            # second credential: platform trade-sync key
# Real MyFundedPerps developer endpoints (from developers.myfundedperpetuals.com).
# Live keys (fp_live_*) hit the live host; test keys (fp_test_*) hit sandbox. A
# key sent to the wrong host 401s, so the host is chosen from the key prefix.
LIVE_REST = "https://developers.myfundedperpetuals.com"
SANDBOX_REST = "https://sandbox.myfundedperpetuals.com"
DEFAULT_REST = LIVE_REST
# Legacy: MfpCandleSource (historical WS) is unused — MFP serves no historical
# candles. Live data now streams forward via dryrun.live. Kept for back-compat.
DEFAULT_WS = "wss://api-stream.myfundedperpetuals.com/v1/market-data"
DEFAULT_MCP = "https://mcp.myfundedperpetuals.com"
DEFAULT_DOCS = "https://docs.myfundedperpetuals.com"


def rest_for_key(key: Optional[str]) -> str:
    """Pick the REST base for a key by its prefix. Test keys → sandbox,
    everything else → the live developer host."""
    if key and key.strip().lower().startswith("fp_test_"):
        return SANDBOX_REST
    return LIVE_REST


def appdata_dir() -> Path:
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    d = Path(base) / "Dry Run"
    d.mkdir(parents=True, exist_ok=True)
    return d


def screenshots_dir() -> Path:
    d = appdata_dir() / "screenshots"
    d.mkdir(parents=True, exist_ok=True)
    return d


# ---------------- key storage ----------------

class KeyStore:
    """Prefers the OS credential store (keyring), one slot per `user`. If no
    backend is available (e.g. a headless box), falls back to an in-process
    value for the session — the key is never written to disk either way."""

    def __init__(self):
        try:
            import keyring  # noqa
            self._kr = keyring
        except Exception:
            self._kr = None
        self._mem: dict[str, str] = {}

    def get(self, user: str = KEYRING_USER) -> Optional[str]:
        if self._kr:
            try:
                v = self._kr.get_password(KEYRING_SERVICE, user)
                if v is not None:
                    return v
            except Exception:
                pass
        return self._mem.get(user)

    def set(self, key: str, user: str = KEYRING_USER) -> None:
        key = (key or "").strip()
        if not key:
            raise ValueError("empty key")
        if self._kr:
            try:
                self._kr.set_password(KEYRING_SERVICE, user, key)
                self._mem.pop(user, None)
                return
            except Exception:
                pass
        self._mem[user] = key   # fallback: keep it in memory for this run

    def clear(self, user: str = KEYRING_USER) -> None:
        self._mem.pop(user, None)
        if self._kr:
            try:
                self._kr.delete_password(KEYRING_SERVICE, user)
            except Exception:
                pass

    def has_key(self, user: str = KEYRING_USER) -> bool:
        return bool(self.get(user))


# ---------------- candle sources ----------------

class CandleSource(Protocol):
    async def day(self, market: str, day: date) -> list[Candle]: ...
    def available_days(self) -> list[date]: ...


class SampleCandleSource:
    """No key needed. Deterministic synthetic days, generated per-market so a
    BTC backtest uses BTC-scale prices, a DOGE backtest uses DOGE-scale, etc."""

    def __init__(self, n_days: int = 10, seed: int = 7):
        self.n_days = n_days
        self.seed = seed
        self._cache: dict[str, dict] = {}   # market -> {date: candles}

    def _market_days(self, market: str) -> dict:
        if market not in self._cache:
            from .sample import sample_days, SAMPLE_MARKETS
            price, vs = SAMPLE_MARKETS.get(market, (24_000.0, 1.0))
            days = sample_days(n_days=self.n_days, seed=self.seed,
                               start_price=price, vol_scale=vs)
            self._cache[market] = {d[0].day: d for d in days}
        return self._cache[market]

    async def day(self, market: str, day: date) -> list[Candle]:
        bd = self._market_days(market)
        return bd.get(day, next(iter(bd.values())))

    def available_days(self) -> list[date]:
        return sorted(self._market_days("NAS100"))


class ImportedCandleSource:
    """Candles parsed from a user CSV (e.g. a NinjaTrader futures export)."""

    def __init__(self, days: dict):
        self._by_date = days

    async def day(self, market: str, day: date) -> list[Candle]:
        return self._by_date.get(day, [])

    def available_days(self) -> list[date]:
        return sorted(self._by_date)


class _CandleCache:
    def __init__(self, root: Optional[Path] = None):
        self.root = (root or appdata_dir()) / "candles"

    def _path(self, market: str, day: date) -> Path:
        safe = market.replace("|", "_").replace("/", "_")
        return self.root / safe / f"{day.isoformat()}.json"

    def read(self, market: str, day: date) -> Optional[list[Candle]]:
        p = self._path(market, day)
        if not p.exists():
            return None
        try:
            rows = json.loads(p.read_text("utf-8"))
            return [Candle(**r) for r in rows]
        except Exception:
            return None

    def write(self, market: str, day: date, candles: list[Candle]) -> None:
        p = self._path(market, day)
        p.parent.mkdir(parents=True, exist_ok=True)
        rows = [{"t": c.t, "o": c.o, "h": c.h, "l": c.l, "c": c.c} for c in candles]
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(rows), "utf-8")
        tmp.replace(p)


class MfpCandleSource:
    """Live candles.history over the WebSocket, cached per day on disk.

    Not exercised by the unit tests (no live host in the build env); run
    `python dryrun_app.py check` on a machine with a key to verify the frame
    shape. The parser accepts result/data/payload/events like the r/r + Tape
    clients did, and honours retryAfterMs for rate limiting.
    """

    def __init__(self, keystore: KeyStore, ws_url: str = DEFAULT_WS,
                 cache: Optional[_CandleCache] = None, interval: str = "1m",
                 min_gap_s: float = 2.1):
        self.keystore = keystore
        self.ws_url = ws_url
        self.cache = cache or _CandleCache()
        self.interval = interval
        self.min_gap_s = min_gap_s
        self._last_req = 0.0

    def available_days(self) -> list[date]:
        return []  # live: any day the API serves; the UI asks by date

    async def day(self, market: str, day: date) -> list[Candle]:
        cached = self.cache.read(market, day)
        if cached:
            return cached
        candles = await self._fetch(market, day)
        if candles:
            self.cache.write(market, day, candles)
        return candles

    async def _throttle(self) -> None:
        wait = self.min_gap_s - (time.monotonic() - self._last_req)
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_req = time.monotonic()

    async def _fetch(self, market: str, day: date) -> list[Candle]:
        import websockets
        key = self.keystore.get()
        if not key:
            raise RuntimeError("no API key stored")
        start = int(datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp())
        end = start + 24 * 3600
        await self._throttle()
        headers = {"Authorization": f"Bearer {key}"}
        async with websockets.connect(self.ws_url, additional_headers=headers,
                                      compression="deflate", max_size=None) as ws:
            req = {"type": "candles.history", "market": market,
                   "interval": self.interval, "from": start, "to": end}
            await ws.send(json.dumps(req))
            while True:
                raw = await asyncio.wait_for(ws.recv(), timeout=30)
                msg = json.loads(raw)
                retry = msg.get("retryAfterMs")
                if retry:
                    await asyncio.sleep(retry / 1000.0)
                    await ws.send(json.dumps(req))
                    continue
                rows = _extract_rows(msg)
                if rows is not None:
                    return _rows_to_candles(rows)


def _extract_rows(msg: dict):
    for k in ("result", "data", "payload", "candles", "events"):
        v = msg.get(k)
        if isinstance(v, list):
            return v
        if isinstance(v, dict):
            for kk in ("candles", "rows", "data"):
                if isinstance(v.get(kk), list):
                    return v[kk]
    return None


def _rows_to_candles(rows: list) -> list[Candle]:
    out = []
    for r in rows:
        if isinstance(r, dict):
            t = int(r.get("t") or r.get("time") or r.get("ts") or r.get("start"))
            o = float(r.get("o", r.get("open")))
            h = float(r.get("h", r.get("high")))
            l = float(r.get("l", r.get("low")))
            c = float(r.get("c", r.get("close")))
        else:  # [t,o,h,l,c,...]
            t, o, h, l, c = int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4])
        if t > 1e12:   # ms -> s
            t = int(t / 1000)
        out.append(Candle(t=t, o=o, h=h, l=l, c=c))
    out.sort(key=lambda c: c.t)
    return out
