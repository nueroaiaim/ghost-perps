"""Live-forward paper trading for Dry Run.

Unlike the replay sim (which scrubs through a fixed, pre-recorded day), a live
session goes FORWARD only. Candles form in real time from MyFundedPerps' quote
feed: each poll reads the book midpoint and folds it into the current minute's
OHLC. When a minute rolls over the bar is finalised and a fresh one starts, so
the chart grows one bar at a time exactly as it would in a real session.

You cannot see the future and you cannot rewind — you trade what prints. Orders,
fills, fees, R and the account model are the SAME tested code as replay; only the
source of bars and the exit trigger differ.

Two feeds behind one session:
- WSFeed (default) streams candles over MFP's market-data WebSocket — one
  connection, prices pushed, so it does NOT burn the account's REST GET quota.
  It can request `historyLimit` recent bars on connect, so the chart isn't empty.
- QuotePollFeed is a REST fallback: it polls the quote endpoint (one GET per
  tick) and folds the midpoint into the forming bar. Heavier on quota.

Exits resolve conservatively against each bar's range (stop before target) for
WS candles, or on live price crossing for the poll feed.
"""
from __future__ import annotations

import asyncio
import bisect
import json
import time
import urllib.parse
import urllib.request
from typing import Optional, Protocol

from .account import Account, AccountRules, MarketSpec, round_to_step
from .sim import Candle, ClosedTrade, Position, ReplaySim, aggregate_tf

# Live timeframes map 1:1 to MFP's WebSocket candle intervals, so history for a
# given TF is pulled natively at that interval (no aggregating a shallow 1m
# backfill, which only yielded a handful of higher-TF bars).
TF_TO_INTERVAL = {"1m": "1m", "2m": "2m", "3m": "3m", "5m": "5m", "15m": "15m",
                  "30m": "30m", "1h": "1h", "4h": "4h", "D": "1d"}
# Interval string -> TradingView/UDF resolution (minutes, or D for daily), for
# the /v1/charts/history endpoint that wants a resolution instead of an interval.
_RESOLUTION = {"1m": "1", "2m": "2", "3m": "3", "5m": "5", "15m": "15",
               "30m": "30", "1h": "60", "4h": "240", "1d": "1D"}
LIVE_TFS = tuple(TF_TO_INTERVAL.keys())

# Field names MFP might use for a market's id / symbol / provider. We don't know
# the exact shape of /v1/markets, so match loosely across these and never crash.
_ID_KEYS = ("market_id", "marketId", "id", "slug")
_SYM_KEYS = ("coin", "symbol", "ticker", "base", "name", "displayName", "display_name")
_PROV_KEYS = ("provider", "venue", "exchange", "source")


def markets_from(data) -> list:
    """Pull a list of market dicts out of whatever /v1/markets returned —
    a bare list, or nested under a common key, or a dict keyed by id."""
    if isinstance(data, list):
        return [m for m in data if isinstance(m, dict)]
    if isinstance(data, dict):
        for k in ("markets", "data", "results", "items", "list", "instruments"):
            v = data.get(k)
            if isinstance(v, list):
                return [m for m in v if isinstance(m, dict)]
        vals = list(data.values())
        if vals and all(isinstance(x, dict) for x in vals):
            return vals
    return []


def _first(m: dict, keys) -> Optional[str]:
    for k in keys:
        v = m.get(k)
        if v not in (None, ""):
            return str(v)
    return None


def _wanted(spec: MarketSpec) -> set:
    """Upper-cased names a market might go by for this spec."""
    base = spec.name.upper()
    return {base, spec.key.split("|")[-1].upper(),
            base + "USD", base + "USDT", base + "-USD", base + "/USD",
            base + "USDC"}


# ---------------- feed interface ----------------

class Feed(Protocol):
    async def resolve(self, spec: MarketSpec) -> Optional[str]: ...
    async def quote(self, market_id: str) -> Optional[float]: ...
    async def close(self) -> None: ...


class QuotePollFeed:
    """Live feed over MFP's confirmed REST quote endpoint.

    - GET {rest}/v1/markets                       -> market list (no key)
    - GET {rest}/v1/markets/{market_id}/quote     -> {bid, ask, mid, time}

    We resolve each market's real `market_id` from the list by matching the
    spec's coin/name, then poll the quote endpoint and use `mid` (falling back
    to (bid+ask)/2) as the live price. All network calls run in a thread so the
    aiohttp loop never blocks.
    """

    def __init__(self, rest: str, key: str, timeout: float = 6.0):
        self.rest = rest.rstrip("/")
        self.key = key
        self.timeout = timeout
        self._markets: Optional[list[dict]] = None

    def _get(self, path: str, auth: bool) -> dict:
        url = self.rest + path
        req = urllib.request.Request(url, method="GET")
        req.add_header("Accept", "application/json")
        if auth:
            req.add_header("Authorization", f"Bearer {self.key}")
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            return json.loads(r.read().decode("utf-8"))

    async def _markets_list(self) -> list:
        if self._markets is None:
            data = await asyncio.to_thread(self._get, "/v1/markets", False)
            self._markets = markets_from(data)
        return self._markets

    async def resolve(self, spec: MarketSpec) -> Optional[str]:
        """Find the real market_id for a spec by matching coin / symbol / name."""
        want = _wanted(spec)
        try:
            markets = await self._markets_list()
        except Exception:
            return None
        for m in markets:
            mid_id = _first(m, _ID_KEYS)
            if not mid_id:
                continue
            cand = {str(m.get(k, "")).upper() for k in _SYM_KEYS + _ID_KEYS}
            if want & cand:
                return mid_id
        return None

    async def quote(self, market_id: str) -> Optional[float]:
        enc = urllib.parse.quote(market_id, safe="")
        data = await asyncio.to_thread(self._get, f"/v1/markets/{enc}/quote", True)
        if not isinstance(data, dict):
            return None
        mid = data.get("mid")
        if mid is None:
            bid, ask = data.get("bid"), data.get("ask")
            if bid is not None and ask is not None:
                mid = (float(bid) + float(ask)) / 2.0
        return float(mid) if mid is not None else None

    async def close(self) -> None:
        return None


class WSFeed:
    """Live feed over MFP's market-data WebSocket — ONE connection, prices pushed,
    no per-tick GET (so it doesn't eat the account's REST quota).

    Endpoint: wss://api-stream.myfundedperpetuals.com/v1/market-data, with
    `Authorization: Bearer <key>` on the upgrade. Subscribe to the `candles`
    channel by {symbols:[coin], providers:[provider], intervals:[...],
    historyLimit:N}; candle events arrive in {"op":"events","events":[...]} where
    each event has provider/symbol/interval/openTime/closeTime/open/high/low/
    close/volume/isFinal (times in ms, prices as decimal strings).

    One REST GET to /v1/markets on connect resolves the market's coin+provider;
    everything after that is WebSocket.
    """

    WS_URL = "wss://api-stream.myfundedperpetuals.com/v1/market-data"

    def __init__(self, rest: str, key: str, timeout: float = 8.0,
                 history: int = 5000):
        self.rest = rest.rstrip("/")
        self.key = key
        self.timeout = timeout
        self.history = history
        self._markets: Optional[list[dict]] = None

    def _get(self, path: str, auth: bool = False) -> dict:
        req = urllib.request.Request(self.rest + path, method="GET")
        req.add_header("Accept", "application/json")
        if auth:
            req.add_header("Authorization", f"Bearer {self.key}")
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            return json.loads(r.read().decode("utf-8"))

    def _candles_in(self, raw):
        """Pull a candle array out of whatever shape a response uses."""
        if isinstance(raw, list):
            return raw
        if isinstance(raw, dict):
            for k in ("candles", "data", "results", "items", "bars", "klines", "ohlc"):
                v = raw.get(k)
                if isinstance(v, list):
                    return v
        return []

    def _rows(self, raw):
        """Rows of candle data from any common shape: a list, a list nested
        under a key, or TradingView/UDF parallel arrays {t:[],o:[],h:[],l:[],c:[]}."""
        arr = self._candles_in(raw)
        if arr:
            return arr
        if isinstance(raw, dict) and isinstance(raw.get("t"), list):
            t = raw["t"]; o = raw.get("o", []); h = raw.get("h", [])
            lo = raw.get("l", []); c = raw.get("c", [])
            n = min(len(t), len(o), len(h), len(lo), len(c))
            return [{"openTime": t[i], "open": o[i], "high": h[i],
                     "low": lo[i], "close": c[i]} for i in range(n)]
        return []

    @staticmethod
    def _parse_bar(b):
        """Normalise one raw bar (dict in many key styles, or [t,o,h,l,c] array)
        to {openTime(ms), open, high, low, close}, or None if it can't be read."""
        try:
            if isinstance(b, (list, tuple)) and len(b) >= 5:
                ot = int(float(b[0]))
                o, h, l, c = (float(b[1]), float(b[2]), float(b[3]), float(b[4]))
            elif isinstance(b, dict):
                ot = b.get("openTime", b.get("time", b.get("t",
                     b.get("timestamp", b.get("ts")))))
                ot = int(float(ot))

                def pick(*ks):
                    for k in ks:
                        if b.get(k) is not None:
                            return float(b[k])
                    raise KeyError(ks)
                o = pick("open", "o", "Open"); h = pick("high", "h", "High")
                l = pick("low", "l", "Low"); c = pick("close", "c", "Close")
            else:
                return None
            if ot < 10_000_000_000:          # seconds → ms
                ot *= 1000
            return {"openTime": ot, "open": o, "high": h, "low": l, "close": c}
        except (KeyError, TypeError, ValueError):
            return None

    async def fetch_history(self, coin, provider, interval, limit=500):
        """Actually pull historical candles over REST and return
        (sorted bars, report). Tries the endpoints perps APIs commonly expose for
        the REQUESTED interval, parses whatever shape comes back, and keeps the
        endpoint that yielded the most bars. The report says which endpoint was
        chosen and what each returned — surfaced by the 'Diagnose feed' button."""
        import urllib.parse as _up
        c = _up.quote(str(coin))
        res = _RESOLUTION.get(interval, "60")
        attempts = [
            ("/v1/candles", {"symbol": coin, "interval": interval, "limit": limit}),
            ("/v1/markets/%s/candles" % c, {"interval": interval, "limit": limit}),
            ("/v1/markets/%s/history" % c, {"interval": interval, "limit": limit}),
            ("/v1/klines", {"symbol": coin, "interval": interval, "limit": limit}),
            ("/v1/ohlc", {"symbol": coin, "interval": interval, "limit": limit}),
            ("/v1/charts/history", {"symbol": coin, "resolution": res, "limit": limit}),
        ]
        if provider:
            for _p, params in attempts:
                params.setdefault("provider", provider)
        report = []
        best = []
        chosen = None
        for path, params in attempts:
            q = path + "?" + _up.urlencode(params)
            try:
                raw = await asyncio.to_thread(self._get, q, True)
                bars = [x for x in (self._parse_bar(r) for r in self._rows(raw)) if x]
                report.append({"path": path, "ok": True, "bars": len(bars)})
                if len(bars) > len(best):
                    best, chosen = bars, path
            except Exception as e:
                report.append({"path": path, "ok": False,
                               "err": getattr(e, "code", type(e).__name__)})
        best.sort(key=lambda b: b["openTime"])
        return best, {"chosen": chosen, "interval": interval, "endpoints": report}

    async def probe_history(self, coin, provider) -> list:
        """Try the REST historical-candle endpoints that perps data APIs commonly
        expose. The WS `candles` channel only backfills a short recent window
        (~a few hours — why 1h shows ~9 bars), so deep higher-TF history, if it
        exists at all, lives behind one of these. Read-only; reports what responds."""
        import urllib.parse as _up
        c = _up.quote(str(coin))
        cands = [
            ("/v1/candles", {"symbol": coin, "interval": "1h", "limit": 500}),
            ("/v1/markets/%s/candles" % c, {"interval": "1h", "limit": 500}),
            ("/v1/markets/%s/history" % c, {"interval": "1h", "limit": 500}),
            ("/v1/klines", {"symbol": coin, "interval": "1h", "limit": 500}),
            ("/v1/ohlc", {"symbol": coin, "interval": "1h", "limit": 500}),
            ("/v1/charts/history", {"symbol": coin, "resolution": "60", "limit": 500}),
        ]
        out = []
        for path, params in cands:
            q = path + "?" + _up.urlencode(params)
            try:
                raw = await asyncio.to_thread(self._get, q, True)
                arr = self._candles_in(raw)
                out.append({"path": path, "ok": True, "bars": len(arr),
                            "keys": (list(raw.keys())[:8] if isinstance(raw, dict) else "list")})
            except Exception as e:
                out.append({"path": path, "ok": False, "err": getattr(e, "code", type(e).__name__)})
        return out

    async def _markets_list(self) -> list:
        if self._markets is None:
            data = await asyncio.to_thread(self._get, "/v1/markets")
            self._markets = markets_from(data)
        return self._markets

    async def resolve(self, spec: MarketSpec):
        """Return (coin, provider) for the WebSocket subscription, or None."""
        want = _wanted(spec)
        try:
            markets = await self._markets_list()
        except Exception:
            return None
        for m in markets:
            cand = {str(m.get(k, "")).upper() for k in _SYM_KEYS}
            if want & cand:
                return (_first(m, _SYM_KEYS), _first(m, _PROV_KEYS))
        return None

    async def diagnose(self, spec: MarketSpec) -> dict:
        """Test-connection probe: fetch /v1/markets and report what came back,
        so a mismatch in the response shape can be seen and fixed fast. Never
        raises — returns an {ok, ...} report either way."""
        out = {"host": self.rest}
        try:
            raw = await asyncio.to_thread(self._get, "/v1/markets")
        except Exception as e:
            out.update(ok=False, stage="GET /v1/markets",
                       error=f"{type(e).__name__}: {e}")
            return out
        markets = markets_from(raw)
        out["markets_count"] = len(markets)
        if isinstance(raw, dict):
            out["top_level_keys"] = list(raw.keys())[:12]
        elif isinstance(raw, list):
            out["top_level_keys"] = "(bare list)"
        if markets:
            sample = markets[0]
            out["sample_keys"] = list(sample.keys())[:20]
            out["sample"] = {k: sample[k] for k in list(sample.keys())[:12]}
        resolved = None
        try:
            resolved = await self.resolve(spec)
        except Exception as e:
            out["resolve_error"] = f"{type(e).__name__}: {e}"
        out["resolved"] = resolved
        out["ok"] = bool(resolved)
        if resolved:
            coin, provider = resolved
            try:
                out["history_probe"] = await self.probe_history(coin, provider)
            except Exception as e:
                out["history_probe_error"] = f"{type(e).__name__}: {e}"
        return out

    def build_sub(self, coin: str, provider, intervals) -> dict:
        payload = {"symbols": [coin], "intervals": list(intervals)}
        if provider:
            payload["providers"] = [provider]
        if self.history:
            # MFP's exact history field is unconfirmed, and higher intervals seem
            # to return only a few bars. Send the count under every plausible key
            # so whichever the server honors backfills deeper history.
            payload["historyLimit"] = self.history
            payload["limit"] = self.history
            payload["history"] = self.history
        return {"op": "sub", "id": 1, "channel": "candles", "payload": payload}

    def handle_frame(self, session, frame: dict, on_closed, on_update=None) -> None:
        """Route one decoded WS frame. Candle events feed the session; a closed
        trade is passed to on_closed for journaling. on_update (if given) fires
        once after a frame that changed anything, so a listener (e.g. SSE) can
        push fresh state immediately instead of waiting for a poll."""
        op = frame.get("op")
        if op == "events":
            evs = frame.get("events", [])
            for ev in evs:
                closed = session.on_candle(ev)
                if closed and on_closed:
                    on_closed(closed)
            if evs and on_update:
                on_update()
        elif op == "error":
            session.mark_feed_error(str(frame.get("message") or "stream error"))
            if on_update:
                on_update()
        # sub_ok / pong / other control frames: nothing to do

    async def run(self, session, coin: str, provider, intervals, on_closed=None, on_update=None):
        """Long-lived: connect, subscribe, read candle events into the session.
        Reconnects with backoff; cancel the task to stop."""
        import aiohttp
        backoff = 1.0
        while True:
            try:
                headers = {"Authorization": f"Bearer {self.key}"}
                async with aiohttp.ClientSession() as cs:
                    async with cs.ws_connect(self.WS_URL, headers=headers,
                                             heartbeat=20.0, compress=15,
                                             timeout=self.timeout) as ws:
                        await ws.send_json(self.build_sub(coin, provider, intervals))
                        session.feed_ok = True
                        session.feed_msg = "live"
                        backoff = 1.0
                        async for msg in ws:
                            if msg.type == aiohttp.WSMsgType.TEXT:
                                try:
                                    self.handle_frame(session, json.loads(msg.data), on_closed, on_update)
                                except (ValueError, TypeError):
                                    pass
                            elif msg.type in (aiohttp.WSMsgType.CLOSED,
                                              aiohttp.WSMsgType.ERROR):
                                break
                session.mark_feed_error("stream dropped — reconnecting")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                session.mark_feed_error(f"stream: {type(e).__name__}")
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 15.0)

    async def close(self) -> None:
        return None


class MockFeed:
    """Deterministic synthetic feed for tests — a random walk around a seed
    price. No network. Used by the test suite and headless checks."""

    def __init__(self, start: float = 100.0, seed: int = 7, step: float = 0.05):
        import random
        self.price = float(start)
        self.step = step
        self._r = random.Random(seed)

    async def resolve(self, spec: MarketSpec) -> Optional[str]:
        return "mock|" + spec.name

    async def quote(self, market_id: str) -> Optional[float]:
        self.price += self._r.uniform(-1, 1) * self.step * self.price * 0.01
        self.price = max(1e-6, self.price)
        return self.price

    async def close(self) -> None:
        return None


# ---------------- live session ----------------

class LiveSession:
    """Forward-only paper-trading session.

    Shares the account model, order validation, fee and close math with the
    replay engine (via a backing ReplaySim), but bars form live and exits fire
    on price crossing rather than on a revealed bar.
    """

    def __init__(self, spec: MarketSpec, rules: AccountRules,
                 bar_seconds: int = 60):
        self.spec = spec
        self.bar_seconds = bar_seconds
        self.tf = "1m"                         # display timeframe
        self.lev: Optional[float] = None       # chosen order leverage (None -> account max)
        self.pending: list[dict] = []          # working/pending orders (limit, stop, stop-limit)
        self._next_oid = 1
        self.native_interval = "1m"            # we always stream 1m + aggregate up
        self.feed_symbol = None                 # only accept this instrument's candles
        self.feed_provider = None               # ...from this provider (avoids mixing feeds)
        self.base: list[Candle] = []          # finalised + forming 1-bar list
        self._cur: Optional[Candle] = None     # forming bar (also base[-1])
        self._cur_start: int = 0               # bucket start (epoch s)
        self.last_price: Optional[float] = None
        self.last_tick_ms: int = 0
        self.pos_open_ms: Optional[int] = None   # wall-clock entry time (exit guard)
        self._cur_ot_ms: int = 0                 # current bar open/close ms
        self._cur_ct_ms: int = 0
        self.feed_ok: bool = True
        self.feed_msg: str = "waiting for first price"
        # backing engine for order/close math; candles filled as bars form
        self._acct = Account(rules)
        self.sim = ReplaySim([Candle(0, 0, 0, 0, 0)], self._acct, spec)
        self.sim.candles = self.base  # share the growing list

    # --- feed ingestion ---
    def on_tick(self, price: float, t_ms: Optional[int] = None) -> Optional[dict]:
        """Fold a live price into the forming bar and resolve any exit.
        Returns a closed-trade dict if the tick closed the position."""
        if price is None or price <= 0:
            return None
        now = int((t_ms or time.time() * 1000))
        self.last_price = float(price)
        self.last_tick_ms = now
        self.feed_ok = True
        self.feed_msg = "live"
        bucket = (now // 1000) // self.bar_seconds * self.bar_seconds
        if self._cur is None or bucket > self._cur_start:
            # roll a new minute (or the very first bar)
            self._cur = Candle(bucket, price, price, price, price)
            self._cur_start = bucket
            self.base.append(self._cur)
        else:
            c = self._cur
            c.c = price
            if price > c.h:
                c.h = price
            if price < c.l:
                c.l = price
        self.sim.cursor = len(self.base) - 1
        if self.sim.position is None and self.pending:
            self._maybe_trigger(price, price)
        return self._check_cross(price, now)

    def mark_feed_error(self, msg: str) -> None:
        self.feed_ok = False
        self.feed_msg = msg

    def set_feed_target(self, coin, provider) -> None:
        """Pin which instrument+provider this session accepts candles from, so a
        coin that MFP streams from several providers (e.g. BTC) can't mix two
        price series into one chart."""
        self.feed_symbol = str(coin) if coin else None
        self.feed_provider = str(provider) if provider else None

    def switch_market(self, spec: MarketSpec) -> None:
        """Switch the live instrument without ending the session — keep the
        account, equity and trade history; just reset the bars for the new feed.
        (Caller must ensure there's no open position.)"""
        self.spec = spec
        self.sim.spec = spec
        self.base.clear()
        self._cur = None
        self.last_price = None
        self.feed_symbol = None                  # cleared; server re-pins after resolve
        self.feed_provider = None
        self.feed_ok = False
        self.feed_msg = "switching market…"

    def set_tf(self, tf: str) -> None:
        """Change the DISPLAY timeframe only. We always stream 1-minute bars and
        aggregate up, so switching just re-aggregates the history we've kept — no
        reconnect, no clearing. (Clearing on every switch, and subscribing per
        interval, was the revamp regression that reset the chart to a handful of
        bars and starved the higher timeframes.)"""
        if tf not in TF_TO_INTERVAL:
            return
        self.tf = tf
        return

    def _set_tf_legacy_unused(self, tf: str) -> None:
        if tf not in TF_TO_INTERVAL:
            return
        self.tf = tf
        self.native_interval = TF_TO_INTERVAL[tf]
        self.base.clear()
        self._cur = None
        if self.sim.position is not None:
            self.sim.position.open_index = 0
        self.feed_msg = "loading " + tf + "…"

    # --- exits on live price crossing (not bar gap) ---
    def _check_cross(self, price: float, now: int) -> Optional[dict]:
        p = self.sim.position
        if p is None:
            return None
        # track excursions against the live price
        if p.side == "long":
            p.mae_price = min(p.mae_price, price)
            p.mfe_price = max(p.mfe_price, price)
            hit_stop = p.stop is not None and price <= p.stop
            hit_target = p.target is not None and price >= p.target
        else:
            p.mae_price = max(p.mae_price, price)
            p.mfe_price = min(p.mfe_price, price)
            hit_stop = p.stop is not None and price >= p.stop
            hit_target = p.target is not None and price <= p.target
        if hit_stop:
            return self._close_at(p.stop, "stop", now)
        if hit_target:
            return self._close_at(p.target, "target", now)
        return None

    def _close_at(self, exit_price: float, reason: str, now: int) -> dict:
        # reuse the tested close math; the current live bar carries the close time
        bar = self.base[-1]
        trade = self.sim._close(exit_price, reason, bar)
        self.pos_open_ms = None
        # stamp the real wall-clock close time (sub-bar precision)
        trade.close_time = (now // 1000) if now else bar.t
        from .session import _trade_dict
        return _trade_dict(trade)

    # --- WS candle ingestion (preferred: one connection, no GET quota burn) ---
    def on_candle(self, ev: dict) -> Optional[dict]:
        """Ingest one candle event from the market-data WebSocket. A candle with
        the same openTime as the current bar REPLACES it (the live bar updating);
        a newer openTime appends a new bar. Returns a closed-trade dict if the
        update resolved an open position."""
        iv = ev.get("interval")
        if iv and iv != self.native_interval:
            return None                          # stale event from a prior TF subscription
        sym = ev.get("symbol", ev.get("coin"))
        if self.feed_symbol and sym is not None \
                and str(sym).upper() != self.feed_symbol.upper():
            return None                          # a different instrument's candle
        prov = ev.get("provider")
        if self.feed_provider and prov is not None \
                and str(prov).upper() != self.feed_provider.upper():
            return None                          # same coin, wrong provider — don't mix feeds
        try:
            ot = int(ev["openTime"]) // 1000
            o = float(ev["open"]); h = float(ev["high"])
            lo = float(ev["low"]); c = float(ev["close"])
        except (KeyError, TypeError, ValueError):
            return None
        self.last_price = c
        self._cur_ot_ms = int(ev["openTime"])
        self._cur_ct_ms = int(ev.get("closeTime") or ev["openTime"])
        self.last_tick_ms = self._cur_ct_ms
        self.feed_ok = True
        self.feed_msg = "live"
        if self.base and self.base[-1].t == ot:
            b = self.base[-1]
            b.o, b.h, b.l, b.c = o, h, lo, c          # replace the forming bar
        elif not self.base or ot > self.base[-1].t:
            self.base.append(Candle(ot, o, h, lo, c))  # new forming bar
        else:
            # Older openTime than the newest bar: this is history backfill (or a
            # gap fill) arriving AFTER a newer bar. Keep it — insert in time
            # order, updating in place if that bar already exists. (The old code
            # dropped these as "out of order", which threw away most backfill.)
            ts = [cc.t for cc in self.base]
            i = bisect.bisect_left(ts, ot)
            if i < len(self.base) and self.base[i].t == ot:
                b = self.base[i]
                b.o, b.h, b.l, b.c = o, h, lo, c
            else:
                self.base.insert(i, Candle(ot, o, h, lo, c))
            self._cur = self.base[-1]
            self._cur_start = self.base[-1].t
            self.sim.cursor = len(self.base) - 1
            return None                                # history bar: no exit check
        self._cur = self.base[-1]
        self._cur_start = self.base[-1].t
        self.sim.cursor = len(self.base) - 1
        if self.sim.position is None and self.pending:
            self._maybe_trigger(lo, h)
        return self._check_candle_exits(lo, h, self.last_tick_ms // 1000)

    def _eval_levels(self, p):
        """Prices where the account's equity INCLUDING this open position (net of
        the round-trip fee) hits the static floor (→ fail) or the profit target
        (→ pass). Open P&L counts, so a position is force-closed there."""
        acc, spec = self.sim.account, self.spec
        pv, size = spec.point_value, p.size
        if size <= 0:
            return None, None
        base = acc.equity

        if spec.fee_per_contract:                       # flat per-contract fee
            rt = spec.fee_per_contract * size * 2
            def px_for(T):
                d = (T + rt) / (size * pv)
                return p.entry + d if p.side == "long" else p.entry - d
        else:                                           # bps-of-notional fee
            f = spec.taker_fee_bps / 10000.0
            def px_for(T):
                if p.side == "long":
                    den = size * (pv - f)
                    return (T + p.entry * size * (pv + f)) / den if den else None
                den = size * (pv + f)
                return (p.entry * size * pv - p.entry * size * f - T) / den if den else None

        floor_px = px_for(acc.floor - base) if acc.floor is not None else None
        pass_px = px_for(acc.rules.start_equity + acc.rules.profit_target - base) \
            if acc.rules.profit_target is not None else None
        return floor_px, pass_px

    def _check_candle_exits(self, low: float, high: float, now: int) -> Optional[dict]:
        """Resolve exits against a bar's range. Adverse side first (worst case).
        Includes the account floor / target on UNREALIZED P&L: hitting the floor
        force-closes and fails; hitting the target closes and passes."""
        p = self.sim.position
        if p is None:
            return None
        # Only evaluate exits against price that actually happened AFTER entry.
        # This is time-based (not bar-index) so it survives a timeframe switch,
        # which clears the base and backfills historical candles — those history
        # bars predate the entry and must NOT retroactively fill a stop/target or
        # the unrealized floor/pass level (at high leverage those sit a hair from
        # entry, so a stale bar would instantly "pass" or "fail" the account).
        om = getattr(self, "pos_open_ms", None)
        if om:
            ct = getattr(self, "_cur_ct_ms", None)
            ot = getattr(self, "_cur_ot_ms", None)
            if ct is not None and ct < om:
                return None                     # whole bar is before entry → ignore
            if ot is not None and ot <= om <= (ct if ct is not None else om):
                c = self.base[-1].c             # entry bar → only the move since entry
                low = min(p.entry, c)
                high = max(p.entry, c)
        floor_px, pass_px = self._eval_levels(p)
        if p.side == "long":
            p.mae_price = min(p.mae_price, low)
            p.mfe_price = max(p.mfe_price, high)
            # adverse (price falling): the highest triggered level fills first
            adverse = []
            if p.stop is not None and low <= p.stop:
                adverse.append((p.stop, "stop"))
            if floor_px is not None and floor_px < p.entry and low <= floor_px:
                adverse.append((floor_px, "liquidation"))
            if adverse:
                px, why = max(adverse, key=lambda x: x[0])
                return self._close_at(px, why, now)
            favor = []
            if p.target is not None and high >= p.target:
                favor.append((p.target, "target"))
            if pass_px is not None and pass_px > p.entry and high >= pass_px:
                favor.append((pass_px, "target"))
            if favor:
                px, why = min(favor, key=lambda x: x[0])
                return self._close_at(px, why, now)
        else:
            p.mae_price = max(p.mae_price, high)
            p.mfe_price = min(p.mfe_price, low)
            adverse = []
            if p.stop is not None and high >= p.stop:
                adverse.append((p.stop, "stop"))
            if floor_px is not None and floor_px > p.entry and high >= floor_px:
                adverse.append((floor_px, "liquidation"))
            if adverse:
                px, why = min(adverse, key=lambda x: x[0])
                return self._close_at(px, why, now)
            favor = []
            if p.target is not None and low <= p.target:
                favor.append((p.target, "target"))
            if pass_px is not None and pass_px < p.entry and low <= pass_px:
                favor.append((pass_px, "target"))
            if favor:
                px, why = max(favor, key=lambda x: x[0])
                return self._close_at(px, why, now)
        return None

    # --- order actions (delegate to the tested engine) ---
    def open(self, side, stop, size, target=None):
        if not self.base:
            raise RuntimeError("no price yet — wait for the feed")
        stopless = stop in (None, "", 0, 0.0, "0")
        tgt = float(target) if target not in (None, "", 0, 0.0, "0") else None
        # stamp the wall-clock entry time so exits ignore any bar before it
        self.pos_open_ms = self.last_tick_ms or int(time.time() * 1000)
        if not stopless:
            self.sim.open(side, float(stop), float(size), tgt)
            return
        # naked entry — no stop required (like a real market order). Validate size
        # and leverage the same way, then place a stopless position (R is N/A).
        sim = self.sim
        if sim.position is not None:
            raise RuntimeError("already in a position")
        if sim.account.breached:
            raise RuntimeError(f"account breached: {sim.account.breached}")
        if side not in ("long", "short"):
            raise ValueError("side must be long or short")
        entry = sim.bar.c
        size = round_to_step(float(size), self.spec.size_step)
        if size < self.spec.min_size:
            raise ValueError("size below market minimum")
        if sim.account.leverage_capped(size, entry, self.spec):
            raise ValueError("size exceeds leverage cap")
        sim.position = Position(side, entry, None, size, tgt, sim.cursor)

    def set_leverage(self, lev):
        """Set the chosen order leverage, clamped to the account's hard ceiling."""
        ceiling = self.sim.account.effective_leverage(self.spec)
        if lev in (None, "", 0, 0.0, "0"):
            self.lev = None
            return self.lev
        x = max(1.0, min(float(lev), ceiling))
        self.lev = x
        return x

    # ---- working / pending orders (limit, buy/sell stop, stop-limit) ----
    ORDER_TYPES = ("limit", "stop", "stop_limit")

    def place_order(self, side, otype, price, size, stop=None, target=None, limit_price=None):
        """Rest a pending order that triggers when price crosses `price`.
        Directional rules (so it doesn't fill instantly):
          buy limit  -> below market   sell limit -> above market
          buy stop   -> above market   sell stop  -> below market
        A stop-limit becomes a resting limit at `limit_price` once the stop trips.
        """
        if side not in ("long", "short"):
            raise ValueError("side must be long or short")
        if otype not in self.ORDER_TYPES:
            raise ValueError("unknown order type")
        if not self.base:
            raise RuntimeError("no price yet - wait for the feed")
        try:
            price = float(price)
        except (TypeError, ValueError):
            raise ValueError("order price required")
        if price <= 0:
            raise ValueError("order price required")
        mk = self._mark()
        size = round_to_step(float(size), self.spec.size_step)
        if size < self.spec.min_size:
            raise ValueError("size below market minimum")
        if self.sim.account.leverage_capped(size, mk or price, self.spec):
            raise ValueError("size exceeds leverage cap")
        # directional sanity against the current mark
        if mk is not None:
            is_buy = side == "long"
            if otype == "limit" and is_buy and price > mk + 1e-9:
                raise ValueError("buy limit must be below the current price")
            if otype == "limit" and not is_buy and price < mk - 1e-9:
                raise ValueError("sell limit must be above the current price")
            if otype in ("stop", "stop_limit") and is_buy and price < mk - 1e-9:
                raise ValueError("buy stop must be above the current price")
            if otype in ("stop", "stop_limit") and not is_buy and price > mk + 1e-9:
                raise ValueError("sell stop must be below the current price")
        lp = None
        if otype == "stop_limit":
            if limit_price in (None, "", 0, 0.0, "0"):
                raise ValueError("stop-limit needs a limit price")
            lp = float(limit_price)
        oid = self._next_oid
        self._next_oid += 1
        order = {"id": oid, "side": side, "type": otype, "price": price,
                 "limit_price": lp, "size": size,
                 "stop": (float(stop) if stop not in (None, "", 0, 0.0, "0") else None),
                 "target": (float(target) if target not in (None, "", 0, 0.0, "0") else None),
                 "lev": self.lev}
        self.pending.append(order)
        return oid

    def cancel_order(self, oid):
        oid = int(oid)
        before = len(self.pending)
        self.pending = [o for o in self.pending if o["id"] != oid]
        if len(self.pending) == before:
            raise ValueError("order not found")

    def cancel_all(self):
        self.pending = []

    def _maybe_trigger(self, low: float, high: float):
        """If flat, fire the first pending order whose trigger is within [low,high].
        A stop-limit converts to a resting limit instead of opening."""
        if self.sim.position is not None or not self.pending:
            return
        for o in list(self.pending):
            p, side, ot = o["price"], o["side"], o["type"]
            hit = ((ot == "limit" and side == "long" and low <= p) or
                   (ot == "limit" and side == "short" and high >= p) or
                   (ot in ("stop", "stop_limit") and side == "long" and high >= p) or
                   (ot in ("stop", "stop_limit") and side == "short" and low <= p))
            if not hit:
                continue
            if ot == "stop_limit":
                # stop tripped -> becomes a resting limit at limit_price
                o["type"] = "limit"
                o["price"] = o["limit_price"]
                continue
            self.pending = [x for x in self.pending if x["id"] != o["id"]]
            try:
                self.open(side, o["stop"], o["size"], o["target"])
            except (ValueError, RuntimeError):
                return
            return

    def _mark(self):
        return self.last_price if self.last_price is not None else (self.base[-1].c if self.base else None)

    def move_stop(self, new_stop):
        # also serves as "add a stop" on a naked position, or clear it (None)
        p = self.sim.position
        if p is None:
            raise RuntimeError("no position")
        if new_stop in (None, "", 0, 0.0, "0"):
            p.stop = None; p.stop_moved = True; return
        s = float(new_stop); mk = self._mark()
        # a stop must sit on the LOSS side of the market, else it would fill
        # instantly as a favorable exit (a "free win"). Reject the wrong side.
        if mk is not None:
            if p.side == "long" and s >= mk:
                raise ValueError("stop must be below the current price")
            if p.side == "short" and s <= mk:
                raise ValueError("stop must be above the current price")
        p.stop = s; p.stop_moved = True

    def set_target(self, target):
        if target in (None, "", 0, 0.0, "0"):
            self.sim.set_target(None); return
        t = float(target); p = self.sim.position; mk = self._mark()
        # a target must sit on the PROFIT side of the market
        if p is not None and mk is not None:
            if p.side == "long" and t <= mk:
                raise ValueError("target must be above the current price")
            if p.side == "short" and t >= mk:
                raise ValueError("target must be below the current price")
        self.sim.set_target(t)

    def close(self) -> dict:
        if not self.base:
            raise RuntimeError("no price yet — wait for the feed")
        bar = self.base[-1]
        trade = self.sim._close(self.last_price, "manual", bar)
        self.pos_open_ms = None
        trade.close_time = (self.last_tick_ms // 1000) or bar.t
        from .session import _trade_dict
        return _trade_dict(trade)

    # --- state (same shape as SimSession.state, plus live fields) ---
    def state(self) -> dict:
        from .session import _candle_dict, _trade_dict
        sim = self.sim
        acc = sim.account
        # base holds bars at the native interval for this TF — no aggregation
        # Aggregate the growing 1-minute base up to the display timeframe, so
        # every TF is built from the full history we've kept (not a fresh, tiny
        # per-interval subscription).
        disp = aggregate_tf(self.base, self.tf) if self.base else []
        agg = disp[-700:]                # cap what we send; chart pans within this
        total = len(agg)
        visible = [_candle_dict(c) for c in agg]
        pos = None
        if sim.position is not None and self.last_price is not None:
            p = sim.position
            risk_cash = p.risk_per_unit * p.size
            pnl = p.pnl_at(self.last_price)
            pos = {
                "side": p.side, "entry": p.entry, "stop": p.stop,
                "target": p.target, "size": p.size,
                "open_pnl": round(pnl, 2),
                "open_r": round(pnl / risk_cash, 3) if risk_cash else 0.0,
                "stop_moved": p.stop_moved,
            }
        st = acc.payout_status()
        st.update({
            "equity": round(acc.equity, 2),
            "start_equity": acc.rules.start_equity,
            "high_water": round(acc.high_water, 2),
            "floor": round(acc.floor, 2),
            "trailing": acc.rules.trailing,
            "daily_loss": acc.rules.daily_loss,
        })
        return {
            "market": self.spec.name,
            "timeframe": self.tf,
            "max_leverage": acc.effective_leverage(self.spec),
            "leverage": self.lev if self.lev else acc.effective_leverage(self.spec),
            "pending": list(self.pending),
            "live": True,
            "feed_ok": self.feed_ok,
            "feed_msg": self.feed_msg,
            "last_price": self.last_price,
            "bar_index": len(agg) - 1,
            "bar_count": total,
            "done": False,
            "candles": visible,
            "position": pos,
            "account": st,
            "trades": [_trade_dict(t) for t in sim.trades],
            "max_size": acc.max_size(self.last_price or 0.0, self.spec, self.lev),
        }
