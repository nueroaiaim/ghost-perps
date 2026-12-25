"""aiohttp server for Dry Run. Localhost, single user, single live session.

Holds one SimSession and one JournalStore. The web client draws the chart and
sends actions; the server runs the tested engine and auto-journals every closed
trade. A heartbeat from the page keeps the server alive; ~40 s after the page
stops beating, the server exits (so closing the window closes the app).
"""
from __future__ import annotations
import asyncio
import json
import time
import re
from datetime import date, datetime, timezone
import sys
from pathlib import Path
from typing import Optional

from aiohttp import web

from .account import AccountRules, MARKETS, mfp_presets
from .mfp import (KeyStore, SampleCandleSource, MfpCandleSource,
                  ImportedCandleSource, appdata_dir, screenshots_dir, SYNC_USER)
from .session import SimSession, JournalStore, PlaybookStore, compute_stats
from .mfp import rest_for_key
from .live import LiveSession, QuotePollFeed, WSFeed, LIVE_TFS
from .importer import parse_csv, group_by_day
from .pine import compile_pine, PineError
from .strategy import load_strategy, BotRunner, StrategyError
from . import sample as sample_data

def _web_dir() -> Path:
    # When frozen by PyInstaller, bundled data lives under sys._MEIPASS.
    base = getattr(sys, "_MEIPASS", None)
    if base:
        return Path(base) / "web"
    return Path(__file__).resolve().parent.parent / "web"


WEB_DIR = _web_dir()
IDLE_SHUTDOWN_S = 40.0


def build_rules(data: dict) -> AccountRules:
    preset = (data or {}).get("preset")
    presets = mfp_presets()
    if not data or (preset in presets):
        return (presets.get(preset) or presets["elite_10k"])["rules"]
    if preset == "elite_10k":            # back-compat alias
        return AccountRules.elite_10k()
    r = data.get("rules", {})
    return AccountRules(
        start_equity=float(r.get("start_equity", 10_000.0)),
        max_loss=float(r.get("max_loss", 500.0)),
        trailing=bool(r.get("trailing", False)),
        daily_loss=(float(r["daily_loss"]) if r.get("daily_loss") not in (None, "") else None),
        profit_target=(float(r["profit_target"]) if r.get("profit_target") not in (None, "") else None),
        min_trading_days=(int(r["min_trading_days"]) if r.get("min_trading_days") not in (None, "") else None),
        consistency_pct=(float(r["consistency_pct"]) if r.get("consistency_pct") not in (None, "") else None),
    )


class DryRunServer:
    def __init__(self, journal_path: Optional[Path] = None,
                 playbook_path: Optional[Path] = None):
        self.keystore = KeyStore()
        self.journal = JournalStore(journal_path or (appdata_dir() / "journal.json"))
        self.playbooks = PlaybookStore(playbook_path or (appdata_dir() / "playbooks.json"))
        self.indicator_src = ""
        self.indicator_program = None
        self.lc = None
        self.accounts_path = (Path(journal_path).parent if journal_path else appdata_dir()) / "accounts.json"
        self.accounts = self._load_accounts()
        self.current_account_id = None
        self.imported: Optional[ImportedCandleSource] = None
        self.imported_name: Optional[str] = None
        self.session: Optional[SimSession] = None
        self.live = None                      # LiveSession when in live mode
        self.live_task = None                 # background poll task
        self.live_feed = None
        self.live_coin = None                 # resolved coin/provider for resubscribe
        self.live_provider = None
        self._last_history_report = None       # last REST backfill report (diagnose)
        self.last_seen = 0.0
        self.started_beating = False
        self._subs: set = set()               # SSE subscriber queues (push live state)
        # --- Python EA (bot) runner state ---
        self.bots: dict = {}                  # id -> {runner, status, created, last_t}
        self._bot_seq = 0
        self._bot_pump_task = None            # feeds live bars to deployed bots

    # --- SSE push: notify every open event-stream of a state change ---
    def _notify(self) -> None:
        for q in list(self._subs):
            try:
                q.put_nowait(True)
            except Exception:
                pass

    # --- helpers ---
    def _source(self, mode: str):
        if mode == "live" and self.keystore.has_key():
            return MfpCandleSource(self.keystore)
        if mode == "imported" and self.imported is not None:
            return self.imported
        return SampleCandleSource()

    # ---- account book (persisted across sessions) ----
    def _load_accounts(self):
        import json
        try:
            return json.loads(self.accounts_path.read_text())
        except Exception:
            return []

    def _save_accounts(self):
        import json
        try:
            self.accounts_path.write_text(json.dumps(self.accounts))
        except Exception:
            pass

    @staticmethod
    def _account_label(preset, rules):
        size = rules.start_equity if rules else 10000
        szs = f"${size/1000:.0f}K" if size >= 1000 else f"${size:.0f}"
        kind = "Eval"
        if preset.startswith("direct"):
            kind = "Direct"
        elif preset.startswith("ascent"):
            kind = "Ascent"
        elif preset.startswith("select"):
            kind = "Select"
        elif preset.startswith("elite"):
            kind = "Elite"
        return f"{szs} {kind}"

    def _sync_account(self, force=False):
        """Mirror the live account's equity/status into its persisted record."""
        if not self.lc or self.live is None:
            return
        acc = self.live.sim.account
        self.lc["equity"] = round(acc.equity, 2)
        self.lc["high_water"] = round(acc.high_water, 2)
        self.lc["market"] = self.live.spec.name
        self.lc["breached"] = acc.breached
        status = "failed" if acc.breached else ("funded" if self.lc.get("phase") in ("funded", "cashed") else "active")
        changed = status != self.lc.get("status")
        self.lc["status"] = status
        if status == "failed" and not self.lc.get("closed"):
            import time
            self.lc["closed"] = int(time.time())
        if changed or force:
            self._save_accounts()

    def _accounts_view(self):
        out = []
        for r in self.accounts:
            eq = r.get("equity", r.get("start_equity", 0))
            out.append({
                "id": r["id"], "label": r.get("label", "Account"), "status": r.get("status", "active"),
                "market": r.get("market", ""), "equity": eq, "start_equity": r.get("start_equity", 0),
                "pnl": round(eq - r.get("start_equity", 0), 2), "created": r.get("created"),
                "current": r["id"] == self.current_account_id,
            })
        out.sort(key=lambda x: (x["status"] != "active", -(x["created"] or 0)))
        return out

    def _journal_closed(self, closed: list[dict]):
        for t in closed:
            if self.current_account_id:
                t["account_id"] = self.current_account_id
            self.journal.add(t)
        self._sync_account(force=True)

    def _state(self) -> dict:
        """Session state decorated with Pine overlays + the account lifecycle."""
        if self.session is None:
            return {"session": False, "live": False, "candles": [], "position": None}
        self._advance_lifecycle()
        self._sync_account()
        st = self.session.state()
        st["indicators"] = []
        if self.indicator_program is not None:
            try:
                st["indicators"] = self.indicator_program.run(st["candles"])["plots"]
            except Exception:
                st["indicators"] = []
        st["lifecycle"] = self._lifecycle_view()
        return st

    # --- account lifecycle: eval -> funded -> payouts (and the Ascent climb) ---
    def _init_lifecycle(self, preset: str, rules=None, market=None):
        import time, uuid
        kind, level = "eval", 1
        if preset.startswith("direct"):
            kind = "instant"
        elif preset.startswith("ascent"):
            kind = "ascent"
            m = re.search(r"_l(\d+)", preset)
            level = int(m.group(1)) if m else 1
        phase = {"instant": "funded", "ascent": "climb", "eval": "eval"}[kind]
        start_eq = rules.start_equity if rules else 10000.0
        rec = {
            "id": uuid.uuid4().hex[:8], "label": self._account_label(preset, rules),
            "preset": preset, "market": market or "NAS100",
            "status": "funded" if phase == "funded" else "active",
            "created": int(time.time()), "closed": None,
            "start_equity": start_eq, "equity": start_eq, "high_water": start_eq,
            "kind": kind, "phase": phase, "level": level, "breached": None,
            "payouts": [], "total_paid": 0.0, "last_payout_day": None, "passed_day": None,
        }
        self.accounts.append(rec)
        self.current_account_id = rec["id"]
        self.lc = rec
        self._save_accounts()

    def _cur_day(self):
        if self.session is None or not self.session.sim.candles:
            return None
        try:
            return datetime.fromtimestamp(self.session.sim.bar.t, tz=timezone.utc).date().isoformat()
        except (IndexError, ValueError, OSError):
            return None

    def _days_elapsed(self):
        s = self.session
        try:
            first = s.base[0].t if getattr(s, "base", None) else s.sim.candles[0].t
            return max(0, int((s.sim.bar.t - first) // 86400))
        except Exception:
            return 0

    def _advance_lifecycle(self):
        lc = getattr(self, "lc", None)
        if not lc or self.session is None or lc["phase"] in ("breached", "cashed"):
            return
        acc = self.session.sim.account
        ps = acc.payout_status()
        if ps["breached"]:
            lc["phase"] = "breached"; return
        if lc["kind"] == "eval" and lc["phase"] == "eval" and ps["eligible"]:
            lc["phase"] = "funded"; lc["passed_day"] = self._cur_day()
            acc.reset_funded()      # funded stage starts fresh at the base balance
            acc.rules.profit_target = None   # funded is uncapped — no target to "pass" again

    def _lifecycle_view(self):
        lc = getattr(self, "lc", None)
        if not lc or self.session is None:
            return None
        acc = self.session.sim.account
        ps = acc.payout_status()
        profit = acc.equity - acc.rules.start_equity
        out = {k: lc[k] for k in ("kind", "phase", "level", "payouts", "total_paid")}
        out.update({
            "start_equity": acc.rules.start_equity, "equity": round(acc.equity, 2),
            "profit": round(profit, 2), "target": acc.rules.profit_target,
            "floor": round(acc.floor, 2), "room": round(acc.room_to_floor, 2),
            "days": self._days_elapsed(),
            "passed_day": lc.get("passed_day"),
        })
        if lc["kind"] == "ascent":
            from .account import ASCENT
            out["pass_at"] = acc.rules.start_equity + (acc.rules.profit_target or 0)
            out["fail_line"] = round(acc.floor, 2)
            lv = next((x for x in ASCENT["levels"] if x[0] == lc["level"]), None)
            out["prize"] = lv[2] if lv else None
            out["top_level"] = len(ASCENT["levels"])
        can = lc["phase"] == "funded" and profit >= 100 and not ps["breached"]
        if can and lc["preset"].startswith("select") and lc["last_payout_day"] == self._cur_day():
            can = False
        out["can_payout"] = can
        out["available_payout"] = round(max(0.0, profit), 2)
        return out

    async def payout(self, req):
        lc = getattr(self, "lc", None)
        if not lc or lc["phase"] != "funded":
            return web.json_response({"error": "Payouts are only available on a funded account."}, status=400)
        amt = float((await req.json()).get("amount", 0))
        acc = self.session.sim.account
        profit = acc.equity - acc.rules.start_equity
        if amt < 100:
            return web.json_response({"error": "Minimum payout is $100."}, status=400)
        if amt > profit + 1e-9:
            return web.json_response({"error": "You can only withdraw profit above your starting balance."}, status=400)
        day = self._cur_day()
        if lc["preset"].startswith("select") and lc["last_payout_day"] == day:
            return web.json_response({"error": "Select allows one payout per day."}, status=400)
        acc.equity = round(acc.equity - amt, 2)
        lc["payouts"].append({"day": day, "amount": round(amt, 2)})
        lc["total_paid"] = round(lc["total_paid"] + amt, 2)
        lc["last_payout_day"] = day
        return web.json_response(self._state())

    async def ascent_climb(self, req):
        lc = getattr(self, "lc", None)
        if not lc or lc["kind"] != "ascent" or lc["phase"] != "climb":
            return web.json_response({"error": "Not on an Ascent account."}, status=400)
        acc = self.session.sim.account
        if not acc.payout_status()["eligible"]:
            return web.json_response({"error": "Clear this level's pass-at first."}, status=400)
        from .account import ASCENT
        lv = lc["level"]
        if lv >= len(ASCENT["levels"]):
            return await self.ascent_cashout(req)
        nxt = ASCENT["levels"][lv]      # levels[lv] is the (lv+1)-th level tuple
        start = float(ASCENT["start"])
        acc.equity = start; acc.high_water = start; acc.day_pnl = {}; acc.breached = None
        acc.rules.profit_target = float(nxt[1] - ASCENT["start"])
        lc["level"] = nxt[0]
        return web.json_response(self._state())

    async def ascent_cashout(self, req):
        lc = getattr(self, "lc", None)
        if not lc or lc["kind"] != "ascent":
            return web.json_response({"error": "Not on an Ascent account."}, status=400)
        from .account import ASCENT
        lv = next((x for x in ASCENT["levels"] if x[0] == lc["level"]), None)
        prize = (lv[2] or 0) if lv else 0
        lc["total_paid"] = round(lc["total_paid"] + prize * 0.9, 2)
        lc["phase"] = "cashed"
        return web.json_response(self._state())

    # --- handlers ---
    async def status(self, req):
        return web.json_response({
            "has_key": self.keystore.has_key(),
            "markets": list(MARKETS),
            "presets": [{"id": k, "label": v["label"], "group": v["group"]} for k, v in mfp_presets().items()] + [{"id": "custom", "label": "Custom…"}],
            "has_session": self.session is not None,
            "imported": self.imported_name,
            "imported_days": [d.isoformat() for d in self.imported.available_days()] if self.imported else [],
        })

    async def set_key(self, req):
        data = await req.json()
        try:
            self.keystore.set(data.get("key", ""))
        except ValueError:
            return web.json_response({"error": "empty key"}, status=400)
        return web.json_response({"ok": True, "has_key": True})

    async def clear_key(self, req):
        self.keystore.clear()
        return web.json_response({"ok": True, "has_key": False})

    async def _backfill_history(self):
        """Pull REST history for the current live timeframe and seed the chart,
        so you don't start at a near-empty chart waiting for bars to form. The WS
        then streams fresh bars on top. Returns the number of bars loaded."""
        if not (self.live and self.live_feed and self.live_coin):
            return 0
        if not hasattr(self.live_feed, "fetch_history"):
            return 0
        if getattr(self, "_rest_history_dead", False):
            return 0                              # already confirmed no REST history this session
        iv = self.live.native_interval
        bars, report = await self.live_feed.fetch_history(
            self.live_coin, self.live_provider, iv, 500)
        self._last_history_report = report
        if not bars:
            self._rest_history_dead = True        # don't retry dead endpoints on every switch
        n = 0
        for b in bars:
            self.live.on_candle({"interval": iv, "openTime": b["openTime"],
                                 "open": b["open"], "high": b["high"],
                                 "low": b["low"], "close": b["close"]})
            n += 1
        if n:
            self.live.feed_msg = f"loaded {n} history bars — streaming live"
        return n

    async def _seed_and_run(self):
        """Backfill REST history (best-effort), then start the WS stream task.
        Shared by every live-start path (connect, account switch, market switch,
        timeframe switch) so the chart always backfills the same way."""
        # Pin which instrument+provider to accept, so MFP streaming a coin from
        # several providers can't mix two price series into one chart.
        if self.live is not None:
            self.live.set_feed_target(self.live_coin, self.live_provider)
        try:
            await self._backfill_history()
        except Exception as e:
            self._last_history_report = {"chosen": None, "endpoints": [],
                                         "error": f"{type(e).__name__}: {e}"}
        self.live_task = asyncio.create_task(
            self.live_feed.run(self.live, self.live_coin, self.live_provider,
                               [self.live.native_interval],
                               on_closed=lambda c: self._journal_closed([c]),
                               on_update=self._notify))

    async def feed_diagnose(self, req):
        """'Diagnose feed' — show exactly which REST endpoint serves history for
        the current (or requested) market + timeframe, and how many bars each
        returned. Read-only."""
        if not self.keystore.has_key():
            return web.json_response({"ok": False, "error": "No key stored yet."}, status=400)
        try:
            data = await req.json()
        except Exception:
            data = {}
        if self.live is not None:
            spec = self.live.spec
            iv = self.live.native_interval
            coin, provider = self.live_coin, self.live_provider
        else:
            market = data.get("market", "NAS100")
            if market not in MARKETS:
                return web.json_response({"ok": False, "error": "unknown market"}, status=400)
            spec = MARKETS[market]
            iv = data.get("interval", "1m")
            coin = provider = None
        key = self.keystore.get()
        feed = WSFeed(rest_for_key(key), key)
        if coin is None:
            try:
                resolved = await feed.resolve(spec)
            except Exception as e:
                return web.json_response({"ok": False,
                    "error": f"Couldn't reach MFP ({type(e).__name__})."}, status=502)
            if not resolved:
                return web.json_response({"ok": False,
                    "error": f"{spec.name} isn't on your MFP market list."}, status=404)
            coin, provider = resolved
        bars, report = await feed.fetch_history(coin, provider, iv, 500)
        return web.json_response({
            "ok": True, "market": spec.name, "interval": iv,
            "coin": coin, "provider": provider,
            "ws_note": "WebSocket candles backfill only a short recent window; "
                       "deep history comes from the REST endpoint below (if any).",
            "chosen": report.get("chosen"),
            "bars_loaded": len(bars),
            "endpoints": report.get("endpoints", []),
        })

    async def live_market(self, req):
        """Switch the live instrument in-place — keep the account, swap the feed."""
        if self.live is None:
            return web.json_response({"error": "Not in a live session."}, status=400)
        data = await req.json()
        market = data.get("market", "")
        if market not in MARKETS:
            return web.json_response({"error": "unknown market"}, status=400)
        if self.live.sim.position is not None:
            return web.json_response({"error": "Close your position before switching assets."}, status=400)
        key = self.keystore.get()
        feed = WSFeed(rest_for_key(key), key)
        try:
            resolved = await feed.resolve(MARKETS[market])
        except Exception as e:
            return web.json_response({"error": f"Couldn't reach MFP ({type(e).__name__})."}, status=502)
        if not resolved:
            return web.json_response({"error": f"{market} isn't on your MFP market list."}, status=404)
        t = self.live_task
        self.live_task = None
        if t:
            t.cancel()
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        if self.live_feed:
            try:
                await self.live_feed.close()
            except Exception:
                pass
        self.live_feed = feed
        self.live.switch_market(MARKETS[market])
        self.live_coin, self.live_provider = resolved
        await self._seed_and_run()
        return web.json_response(self._state())

    async def clear_journal(self, req):
        self.journal.trades = []
        self.journal._save()
        return web.json_response({"ok": True})

    async def reset_all(self, req):
        """Wipe device data: stored API key, every saved account, lifecycle, the
        live session and the journal. A clean slate — back to a fresh install."""
        await self._stop_live()
        try: self.keystore.clear()
        except Exception: pass
        self.accounts = []
        self._save_accounts()
        self.current_account_id = None
        self.lc = None
        self.session = None
        self.live = None
        self.journal.trades = []
        self.journal._save()
        self._notify()
        return web.json_response({"ok": True})

    async def accounts_list(self, req):
        return web.json_response({"accounts": self._accounts_view(), "current": self.current_account_id})

    async def account_switch(self, req):
        data = await req.json()
        rec = next((r for r in self.accounts if r["id"] == data.get("id")), None)
        if not rec:
            return web.json_response({"error": "account not found"}, status=404)
        if rec["id"] == self.current_account_id:
            return web.json_response(self._state())
        if self.live is not None and self.live.sim.position is not None:
            return web.json_response({"error": "Close your position before switching accounts."}, status=400)
        if not self.keystore.has_key():
            return web.json_response({"error": "Add your MFP key first."}, status=400)
        key = self.keystore.get()
        market = rec.get("market") if rec.get("market") in MARKETS else "NAS100"
        spec = MARKETS[market]
        rules = build_rules({"preset": rec["preset"]})
        feed = WSFeed(rest_for_key(key), key)
        try:
            resolved = await feed.resolve(spec)
        except Exception as e:
            return web.json_response({"error": f"Couldn't reach MFP ({type(e).__name__})."}, status=502)
        if not resolved:
            return web.json_response({"error": f"{market} isn't on your MFP market list."}, status=404)
        await self._stop_live()
        self.live = LiveSession(spec, rules)
        acc = self.live.sim.account
        acc.equity = rec.get("equity", rules.start_equity)
        acc.high_water = rec.get("high_water", rules.start_equity)
        acc.breached = rec.get("breached")
        self.session = self.live
        self.live_feed = feed
        self.lc = rec
        self.current_account_id = rec["id"]
        self.live_coin, self.live_provider = resolved
        await self._seed_and_run()
        return web.json_response(self._state())

    async def live_test(self, req):
        """Probe the live connection with the stored key: fetch /v1/markets and
        report the shape + whether the market resolves. Used by 'Test connection'."""
        if not self.keystore.has_key():
            return web.json_response({"ok": False, "error": "No key stored yet."}, status=400)
        try:
            data = await req.json()
        except Exception:
            data = {}
        market = data.get("market", "NAS100")
        if market not in MARKETS:
            return web.json_response({"ok": False, "error": "unknown market"}, status=400)
        key = self.keystore.get()
        feed = WSFeed(rest_for_key(key), key)
        report = await feed.diagnose(MARKETS[market])
        report["key_prefix"] = (key[:8] + "…") if key else None
        return web.json_response(report)

    LIVE_MSG = ("Live replay isn't available yet — MyFundedPerps streams live prices "
                "but doesn't serve historical candles over its API, so there's nothing "
                "to replay from a key. Use Sample to practice, or Import a CSV (export a "
                "day from TradingView or NinjaTrader) to trade real price action.")

    async def _stop_live(self):
        """Tear down any running live poll loop + feed."""
        t = self.live_task
        self.live_task = None
        if t is not None:
            t.cancel()
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        if self.live_feed is not None:
            try:
                await self.live_feed.close()
            except Exception:
                pass
        self.live_feed = None
        self.live = None
        self._notify()

    async def _live_loop(self, feed, market_id: str, interval: float):
        """Poll the feed and fold each price into the live session."""
        sess = self.live
        backoff = interval
        while self.live is sess and sess is not None:
            try:
                price = await feed.quote(market_id)
                if price is None:
                    sess.mark_feed_error("no price from feed")
                else:
                    closed = sess.on_tick(price)
                    if closed is not None:
                        self._journal_closed([closed])
                    self._notify()
                    backoff = interval
            except asyncio.CancelledError:
                break
            except Exception as e:
                sess.mark_feed_error(f"feed error: {type(e).__name__}")
                backoff = min(backoff * 2, 15.0)
            await asyncio.sleep(backoff)

    async def new_session(self, req):
        data = await req.json()
        market = data.get("market", "NAS100")
        if market not in MARKETS:
            return web.json_response({"error": "unknown market"}, status=400)
        mode = data.get("mode", "sample")
        await self._stop_live()
        if mode == "live":
            if not self.keystore.has_key():
                return web.json_response({"error": "Add your MFP key first (Connect)."}, status=400)
            key = self.keystore.get()
            spec = MARKETS[market]
            rules = build_rules(data)
            # WebSocket by default (one connection, no GET-quota burn); REST
            # quote-poll only if explicitly requested.
            use_poll = data.get("feed") == "poll"
            feed = QuotePollFeed(rest_for_key(key), key) if use_poll else WSFeed(rest_for_key(key), key)
            try:
                resolved = await feed.resolve(spec)
            except Exception as e:
                return web.json_response(
                    {"error": f"Couldn't reach MFP ({type(e).__name__}). Check your key and connection."},
                    status=502)
            if not resolved:
                return web.json_response(
                    {"error": f"{spec.name} isn't available on your MFP market list for live trading."},
                    status=404)
            self.live = LiveSession(spec, rules)
            tf = str(data.get("timeframe", "1m"))
            if tf in LIVE_TFS:
                self.live.set_tf(tf)
            self.session = self.live
            self.live_feed = feed
            self._init_lifecycle(data.get("preset", "elite_10k"), rules, spec.name)
            if use_poll:
                interval = float(data.get("poll_seconds", 2.0))
                self.live_coin = self.live_provider = None
                self.live_task = asyncio.create_task(self._live_loop(feed, resolved, interval))
            else:
                self.live_coin, self.live_provider = resolved
                await self._seed_and_run()
            return web.json_response(self._state())
        rules = build_rules(data)
        source = self._source(mode)
        spec = MARKETS[market]
        random_start = bool(data.get("random_start", True))
        tf = str(data.get("timeframe", "1m"))
        if data.get("continuous"):
            if mode == "live" and not self.keystore.has_key():
                return web.json_response({"error": "no key for live mode"}, status=400)
            if mode == "imported" and self.imported is None:
                return web.json_response({"error": "import a CSV first"}, status=400)
            candles = await self._gather_candles(mode, market)
            if not candles:
                return web.json_response({"error": "no candles for that data source"}, status=502)
            self.session = SimSession(candles, spec, rules, tf=tf)
            self._init_lifecycle(data.get("preset", "elite_10k"))
            return web.json_response(self._state())
        if mode in ("live", "imported"):
            if mode == "live" and not self.keystore.has_key():
                return web.json_response({"error": "no key for live mode"}, status=400)
            if mode == "imported" and self.imported is None:
                return web.json_response({"error": "import a CSV first"}, status=400)
            d = data.get("date")
            days = source.available_days()
            day = date.fromisoformat(d) if d else (days[-1] if days else None)
            if day is None:
                return web.json_response({"error": "pick a date"}, status=400)
            candles = await source.day(market, day)
            if not candles:
                return web.json_response({"error": "no candles for that day"}, status=502)
            self.session = SimSession(candles, spec, rules, tf=tf)
        else:
            self.session = SimSession.from_sample(
                spec_name=market, rules=rules, random_start=random_start, tf=tf)
        self._init_lifecycle(data.get("preset", "elite_10k"))
        return web.json_response(self._state())

    async def set_tf(self, req):
        if self.session is None:
            return web.json_response({"error": "no session"}, status=400)
        tf = str((await req.json()).get("timeframe", "1m"))
        if self.live is not None:
            if tf not in LIVE_TFS:
                return web.json_response({"error": "unsupported timeframe"}, status=400)
            # We stream 1m and aggregate up, so a TF switch just re-aggregates the
            # history we've already kept — no reconnect, no clearing the chart.
            self.live.set_tf(tf)
            return web.json_response(self._state())
        self.session.set_timeframe(tf)
        return web.json_response(self._state())

    async def import_csv(self, req):
        reader = await req.multipart()
        field = await reader.next()
        if field is None:
            return web.json_response({"error": "no file"}, status=400)
        chunks = []
        size = 0
        while True:
            chunk = await field.read_chunk(65536)
            if not chunk:
                break
            size += len(chunk)
            if size > 80 * 1024 * 1024:
                return web.json_response({"error": "file too large (80 MB max)"}, status=413)
            chunks.append(chunk)
        text = b"".join(chunks).decode("utf-8", "replace")
        try:
            candles = parse_csv(text)
        except Exception as e:
            return web.json_response({"error": f"parse failed: {e}"}, status=400)
        if not candles:
            return web.json_response({"error": "no rows parsed — check the format"}, status=400)
        days = group_by_day(candles)
        self.imported = ImportedCandleSource(days)
        self.imported_name = getattr(field, "filename", None) or "import.csv"
        return web.json_response({
            "ok": True, "name": self.imported_name,
            "candles": len(candles), "days": [d.isoformat() for d in sorted(days)],
        })

    def _need_session(self):
        if self.session is None:
            raise web.HTTPBadRequest(reason="no session")

    async def reveal(self, req):
        self._need_session()
        if self.live is not None:
            return web.json_response({"error": "Live sessions move forward on their own."}, status=400)
        data = await req.json()
        closed = self.session.reveal(int(data.get("steps", 1)))
        self._journal_closed(closed)
        return web.json_response({"closed": closed, "state": self._state()})

    async def open_pos(self, req):
        self._need_session()
        data = await req.json()
        try:
            self.session.open(data["side"], data.get("stop"), data["size"],
                              data.get("target"))
        except (ValueError, RuntimeError) as e:
            return web.json_response({"error": str(e)}, status=400)
        return web.json_response({"state": self._state()})

    async def set_leverage(self, req):
        self._need_session()
        data = await req.json()
        if self.live is None:
            return web.json_response({"error": "leverage applies to live trading"}, status=400)
        self.live.set_leverage(data.get("leverage"))
        return web.json_response({"state": self._state()})

    async def place_order(self, req):
        self._need_session()
        if self.live is None:
            return web.json_response({"error": "pending orders are live-only"}, status=400)
        data = await req.json()
        try:
            oid = self.live.place_order(
                data["side"], data.get("type", "limit"), data.get("price"),
                data["size"], data.get("stop"), data.get("target"),
                data.get("limit_price"))
        except (ValueError, RuntimeError, KeyError) as e:
            return web.json_response({"error": str(e)}, status=400)
        return web.json_response({"id": oid, "state": self._state()})

    async def cancel_order(self, req):
        self._need_session()
        if self.live is None:
            return web.json_response({"error": "pending orders are live-only"}, status=400)
        data = await req.json()
        try:
            if data.get("all"):
                self.live.cancel_all()
            else:
                self.live.cancel_order(data["id"])
        except (ValueError, KeyError) as e:
            return web.json_response({"error": str(e)}, status=400)
        return web.json_response({"state": self._state()})

    async def move_stop(self, req):
        self._need_session()
        data = await req.json()
        try:
            self.session.move_stop(data["stop"])
        except (ValueError, RuntimeError) as e:
            return web.json_response({"error": str(e)}, status=400)
        return web.json_response({"state": self._state()})

    async def set_target(self, req):
        self._need_session()
        data = await req.json()
        self.session.set_target(data.get("target"))
        return web.json_response({"state": self._state()})

    async def close_pos(self, req):
        self._need_session()
        try:
            closed = self.session.close()
        except RuntimeError as e:
            return web.json_response({"error": str(e)}, status=400)
        self._journal_closed([closed])
        return web.json_response({"closed": closed, "state": self._state()})

    async def get_journal(self, req):
        return web.json_response({"trades": self.journal.trades})

    async def annotate(self, req):
        data = await req.json()
        fields = {k: data[k] for k in
                  ("setup_tags", "mistake_tags", "grade", "note", "playbook_id")
                  if k in data}
        ok = self.journal.annotate(data.get("id", ""), **fields)
        return web.json_response({"ok": ok})

    async def set_screenshot(self, req):
        reader = await req.multipart()
        trade_id = None
        filename = None
        while True:
            field = await reader.next()
            if field is None:
                break
            if field.name == "id":
                trade_id = (await field.read()).decode("utf-8", "replace").strip()
            elif field.name == "file":
                raw = getattr(field, "filename", "") or "shot.png"
                ext = Path(raw).suffix.lower()
                if ext not in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
                    return web.json_response({"error": "image files only"}, status=400)
                if not trade_id:
                    return web.json_response({"error": "missing trade id"}, status=400)
                data = bytearray()
                while True:
                    chunk = await field.read_chunk(65536)
                    if not chunk:
                        break
                    data += chunk
                    if len(data) > 12 * 1024 * 1024:
                        return web.json_response({"error": "image too large (12 MB max)"}, status=413)
                filename = f"{trade_id}{ext}"
                (screenshots_dir() / filename).write_bytes(bytes(data))
        if not trade_id or not filename:
            return web.json_response({"error": "need id and file"}, status=400)
        self.journal.set_screenshot(trade_id, filename)
        return web.json_response({"ok": True, "screenshot": filename})

    async def get_screenshot(self, req):
        fn = req.rel_url.query.get("f", "")
        p = screenshots_dir() / Path(fn).name
        if not fn or not p.exists():
            return web.Response(status=404)
        return web.FileResponse(p)

    @staticmethod
    def _filters(req):
        q = req.rel_url.query
        f = {k: q[k] for k in ("side", "grade", "setup", "result", "from", "to", "playbook_id", "account_id") if q.get(k)}
        return f or None

    async def review(self, req):
        return web.json_response(self.journal.review(self._filters(req)))

    async def calendar(self, req):
        return web.json_response(self.journal.calendar(self._filters(req)))

    async def get_playbooks(self, req):
        out = []
        for pb in self.playbooks.items:
            stats = self.journal.review({"playbook_id": pb["id"]})
            out.append({**pb, "stats": stats})
        return web.json_response({"playbooks": out})

    async def save_playbook(self, req):
        data = await req.json()
        return web.json_response(self.playbooks.upsert(data))

    async def delete_playbook(self, req):
        data = await req.json()
        return web.json_response({"ok": self.playbooks.delete(data.get("id", ""))})

    async def _gather_candles(self, mode: str, market: str) -> list:
        """Concatenate every available day for the 'load full history' option."""
        src = self._source(mode)
        out = []
        for d in src.available_days():
            out.extend(await src.day(market, d))
        return out

    async def get_state(self, req):
        if self.session is None:
            return web.json_response({"error": "no session"}, status=400)
        return web.json_response(self._state())

    # --- pine indicators on the desk ---
    async def set_indicators(self, req):
        data = await req.json()
        src = (data.get("src") or "").strip()
        if not src:
            self.indicator_src = ""; self.indicator_program = None
            return web.json_response({"ok": True, "plots": []})
        try:
            prog = compile_pine(src)
            meta = []
            if self.session is not None:
                r = prog.run(self.session.state()["candles"])
                meta = [{"title": p["title"], "color": p["color"]} for p in r["plots"]]
        except PineError as e:
            return web.json_response({"error": f"Pine error: {e}"}, status=400)
        except Exception as e:
            return web.json_response({"error": f"couldn't run script: {e}"}, status=400)
        self.indicator_program = prog; self.indicator_src = src
        return web.json_response({"ok": True, "plots": meta, "src": src})

    async def get_indicators(self, req):
        return web.json_response({"src": self.indicator_src})

    # --- playbook (setup) screenshots ---
    async def playbook_shot(self, req):
        reader = await req.multipart()
        pid = None
        fname = None
        while True:
            field = await reader.next()
            if field is None:
                break
            if field.name == "id":
                pid = (await field.read()).decode("utf-8", "replace").strip()
            elif field.name == "file":
                raw = getattr(field, "filename", "") or "shot.png"
                ext = Path(raw).suffix.lower()
                if ext not in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
                    return web.json_response({"error": "image files only"}, status=400)
                if not pid:
                    return web.json_response({"error": "missing playbook id"}, status=400)
                data = bytearray()
                while True:
                    chunk = await field.read_chunk(65536)
                    if not chunk:
                        break
                    data += chunk
                    if len(data) > 12 * 1024 * 1024:
                        return web.json_response({"error": "image too large (12 MB max)"}, status=413)
                import time as _t
                fname = f"pb_{pid}_{int(_t.time() * 1000)}{ext}"
                (screenshots_dir() / fname).write_bytes(bytes(data))
        if not pid or not fname:
            return web.json_response({"error": "need id and file"}, status=400)
        self.playbooks.add_shot(pid, fname)
        return web.json_response({"ok": True, "screenshot": fname})

    async def playbook_shot_delete(self, req):
        q = req.rel_url.query
        ok = self.playbooks.remove_shot(q.get("id", ""), q.get("f", ""))
        return web.json_response({"ok": ok})

    async def heartbeat(self, req):
        self.last_seen = time.monotonic()
        self.started_beating = True
        return web.json_response({"ok": True})

    async def events(self, req):
        """Server-Sent Events: push fresh live state the instant the feed moves,
        so the client doesn't poll. Each state change (tick/candle/error) wakes
        every open stream; a periodic comment keeps the connection alive."""
        self.last_seen = time.monotonic()
        self.started_beating = True
        resp = web.StreamResponse(headers={
            "Content-Type": "text/event-stream",
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
        })
        resp.enable_chunked_encoding()
        await resp.prepare(req)
        q: asyncio.Queue = asyncio.Queue()
        self._subs.add(q)
        try:
            # send current state immediately so the client paints without waiting
            await resp.write(b"retry: 2000\n\n")
            await resp.write(b"data: " + json.dumps(self._state()).encode() + b"\n\n")
            while True:
                try:
                    await asyncio.wait_for(q.get(), timeout=15.0)
                    # drain any coalesced notifications; send one fresh snapshot
                    while not q.empty():
                        q.get_nowait()
                    await resp.write(b"data: " + json.dumps(self._state()).encode() + b"\n\n")
                except asyncio.TimeoutError:
                    await resp.write(b": ping\n\n")   # keepalive
        except (asyncio.CancelledError, ConnectionResetError, RuntimeError):
            pass
        finally:
            self._subs.discard(q)
        return resp

    async def index(self, req):
        return web.FileResponse(WEB_DIR / "index.html")

    # --- app wiring ---
    # ------------------------------------------------------------------ #
    # Python EA (bot) runner
    # ------------------------------------------------------------------ #
    STARTER_STRATEGY = (
        "# Ghost Perps strategy. Define a class that subclasses Strategy.\n"
        "# on_bar(ctx) runs on every CLOSED bar. Use ctx to read the market\n"
        "# and ctx.buy / ctx.sell / ctx.close to trade. `math` is available.\n"
        "\n"
        "class EmaCross(Strategy):\n"
        "    def on_start(self, ctx):\n"
        "        self.fast, self.slow, self.atrn = 9, 21, 14\n"
        "\n"
        "    def on_bar(self, ctx):\n"
        "        f = ctx.ema(self.fast)\n"
        "        s = ctx.ema(self.slow)\n"
        "        a = ctx.atr(self.atrn)\n"
        "        if f is None or s is None or a is None:\n"
        "            return                      # not enough history yet\n"
        "        x = ctx.cross(f, s)             # +1 up, -1 down, 0 none\n"
        "        if ctx.flat:\n"
        "            if x > 0:\n"
        "                ctx.buy(1, sl_pts=2 * a, tp_pts=3 * a)\n"
        "            elif x < 0:\n"
        "                ctx.sell(1, sl_pts=2 * a, tp_pts=3 * a)\n"
        "        elif (ctx.long and x < 0) or (ctx.short and x > 0):\n"
        "            ctx.close()\n"
    )

    def _backtest_candles(self, market: str) -> list:
        """Bars to backtest on: the live desk's real MFP history if a live
        session is running that market, otherwise built-in sample data."""
        if self.live is not None and self.live.base:
            finalized = self.live.base[:-1] if len(self.live.base) > 1 else list(self.live.base)
            if finalized:
                return list(finalized)
        return sample_data.sample_day(0)      # offline fallback — try it with no key

    async def bot_template(self, req):
        return web.json_response({"code": self.STARTER_STRATEGY})

    async def bot_backtest(self, req):
        data = await req.json()
        code = data.get("code", "")
        market = data.get("market") or (self.live.spec.name if self.live else "NQ")
        if market not in MARKETS:
            market = "NQ"
        try:
            size = float(data.get("size", 1.0))
        except (TypeError, ValueError):
            size = 1.0
        candles = self._backtest_candles(market)
        if len(candles) < 5:
            return web.json_response(
                {"error": "Not enough price history to backtest yet. Start a live "
                          "session or wait for a few bars."}, status=400)
        tf_seconds = (candles[1].t - candles[0].t) if len(candles) > 1 else 60
        rules = build_rules(data)
        try:
            runner = BotRunner(load_strategy(code), market=market, rules=rules,
                               default_size=size, name="backtest")
            result = runner.backtest(candles, tf_seconds=max(1, tf_seconds))
        except StrategyError as e:
            return web.json_response({"error": str(e)}, status=400)
        result["bars"] = len(candles)
        result["source"] = ("live-history" if (self.live and self.live.base) else "sample")
        return web.json_response(result)

    async def bot_deploy(self, req):
        """Start a strategy running forward on the LIVE feed. The bot trades its
        own isolated paper account, fed the same closed bars as the desk."""
        if self.live is None:
            return web.json_response(
                {"error": "Start a live session first — a deployed bot runs on the live feed."},
                status=400)
        data = await req.json()
        code = data.get("code", "")
        name = (data.get("name") or "bot").strip()[:40] or "bot"
        market = self.live.spec.name
        try:
            size = float(data.get("size", 1.0))
        except (TypeError, ValueError):
            size = 1.0
        rules = build_rules(data)
        try:
            runner = BotRunner(load_strategy(code), market=market, rules=rules,
                               default_size=size, name=name)
        except StrategyError as e:
            return web.json_response({"error": str(e)}, status=400)
        self._bot_seq += 1
        bid = f"bot{self._bot_seq}"
        # seed on existing finalized history so the strategy is warmed up
        last_t = 0
        for c in (self.live.base[:-1] if len(self.live.base) > 1 else []):
            runner.feed_candle({"openTime": c.t * 1000, "open": c.o, "high": c.h,
                                "low": c.l, "close": c.c, "closeTime": (c.t + 60) * 1000})
            last_t = c.t
        self.bots[bid] = {"runner": runner, "status": "running",
                          "created": time.time(), "last_t": last_t,
                          "name": name, "market": market, "code": code}
        if self._bot_pump_task is None or self._bot_pump_task.done():
            self._bot_pump_task = asyncio.create_task(self._bot_pump())
        return web.json_response({"id": bid, **self._bot_card(bid)})

    async def bot_stop(self, req):
        bid = req.query.get("id") or (await req.json()).get("id")
        b = self.bots.get(bid)
        if not b:
            return web.json_response({"error": "no such bot"}, status=404)
        b["status"] = "stopped"
        return web.json_response({"ok": True, **self._bot_card(bid)})

    async def bot_delete(self, req):
        bid = req.query.get("id")
        if bid in self.bots:
            del self.bots[bid]
        return web.json_response({"ok": True})

    async def bots_list(self, req):
        return web.json_response({"bots": [{"id": k, **self._bot_card(k)}
                                           for k in self.bots]})

    async def bot_get(self, req):
        bid = req.query.get("id")
        b = self.bots.get(bid)
        if not b:
            return web.json_response({"error": "no such bot"}, status=404)
        res = b["runner"].result()
        res["id"] = bid
        res["status"] = b["status"]
        return web.json_response(res)

    def _bot_card(self, bid: str) -> dict:
        b = self.bots[bid]
        r = b["runner"]
        m = r.metrics()
        return {"name": b["name"], "market": b["market"], "status": b["status"],
                "created": b["created"], "trades": m["trades"],
                "net_pnl": m["net_pnl"], "return_pct": m["return_pct"],
                "win_rate": m["win_rate"], "equity": m["final_equity"],
                "breached": m["breached"]}

    async def _bot_pump(self):
        """Feed newly-closed live bars to every running bot. One shared loop,
        no extra feed connection — it reads the desk's growing candle list."""
        while any(b["status"] == "running" for b in self.bots.values()):
            try:
                if self.live is not None and len(self.live.base) > 1:
                    finalized = self.live.base[:-1]   # exclude the forming bar
                    for b in self.bots.values():
                        if b["status"] != "running" or b["market"] != self.live.spec.name:
                            continue
                        for c in finalized:
                            if c.t > b["last_t"]:
                                b["runner"].feed_candle(
                                    {"openTime": c.t * 1000, "open": c.o, "high": c.h,
                                     "low": c.l, "close": c.c, "closeTime": (c.t + 60) * 1000})
                                b["last_t"] = c.t
            except Exception:
                pass
            await asyncio.sleep(1.0)
        self._bot_pump_task = None

    def make_app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/", self.index)
        app.router.add_get("/api/status", self.status)
        app.router.add_post("/api/key", self.set_key)
        app.router.add_delete("/api/key", self.clear_key)
        app.router.add_post("/api/live/test", self.live_test)
        app.router.add_post("/api/live/diagnose", self.feed_diagnose)
        app.router.add_post("/api/live/market", self.live_market)
        app.router.add_delete("/api/journal", self.clear_journal)
        app.router.add_get("/api/accounts", self.accounts_list)
        app.router.add_post("/api/account/switch", self.account_switch)
        app.router.add_post("/api/reset", self.reset_all)
        app.router.add_post("/api/session", self.new_session)
        app.router.add_post("/api/reveal", self.reveal)
        app.router.add_post("/api/open", self.open_pos)
        app.router.add_post("/api/leverage", self.set_leverage)
        app.router.add_post("/api/order/pending", self.place_order)
        app.router.add_post("/api/order/cancel", self.cancel_order)
        app.router.add_post("/api/move_stop", self.move_stop)
        app.router.add_post("/api/set_target", self.set_target)
        app.router.add_post("/api/close", self.close_pos)
        app.router.add_get("/api/journal", self.get_journal)
        app.router.add_post("/api/journal/annotate", self.annotate)
        app.router.add_post("/api/journal/screenshot", self.set_screenshot)
        app.router.add_get("/api/journal/screenshot", self.get_screenshot)
        app.router.add_get("/api/review", self.review)
        app.router.add_get("/api/calendar", self.calendar)
        app.router.add_post("/api/import", self.import_csv)
        app.router.add_get("/api/playbooks", self.get_playbooks)
        app.router.add_post("/api/playbooks", self.save_playbook)
        app.router.add_delete("/api/playbooks", self.delete_playbook)
        app.router.add_post("/api/playbooks/screenshot", self.playbook_shot)
        app.router.add_delete("/api/playbooks/screenshot", self.playbook_shot_delete)
        app.router.add_get("/api/state", self.get_state)
        app.router.add_post("/api/timeframe", self.set_tf)
        app.router.add_post("/api/payout", self.payout)
        app.router.add_post("/api/ascent/climb", self.ascent_climb)
        app.router.add_post("/api/ascent/cashout", self.ascent_cashout)
        app.router.add_get("/api/indicators", self.get_indicators)
        app.router.add_post("/api/indicators", self.set_indicators)
        app.router.add_post("/api/heartbeat", self.heartbeat)
        app.router.add_get("/api/events", self.events)
        app.router.add_get("/api/bot/template", self.bot_template)
        app.router.add_post("/api/bot/backtest", self.bot_backtest)
        app.router.add_post("/api/bot/deploy", self.bot_deploy)
        app.router.add_post("/api/bot/stop", self.bot_stop)
        app.router.add_delete("/api/bot", self.bot_delete)
        app.router.add_get("/api/bots", self.bots_list)
        app.router.add_get("/api/bot", self.bot_get)
        if WEB_DIR.exists():
            app.router.add_static("/web/", WEB_DIR)
        return app

    async def _idle_watch(self):
        while True:
            await asyncio.sleep(5)
            if self.started_beating and time.monotonic() - self.last_seen > IDLE_SHUTDOWN_S:
                raise web.GracefulExit()


async def _run(host: str, port: int):
    srv = DryRunServer()
    app = srv.make_app()
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host, port)
    await site.start()
    print(f"Dry Run on http://{host}:{port}")
    try:
        await srv._idle_watch()
    finally:
        await runner.cleanup()


def run(host: str = "127.0.0.1", port: int = 8789):
    try:
        asyncio.run(_run(host, port))
    except (KeyboardInterrupt, web.GracefulExit):
        pass
