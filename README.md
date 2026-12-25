Ghost Perps
Paper-trade the perps. A desktop paper-trading terminal for MyFundedPerps — practice real trades on live prices against a faithful model of the actual funded-account rules, so you know whether a session would pass and get paid before you risk an eval.
Built for the MyFundedPerps Builders Program. Works with MyFundedPerps; not affiliated with or endorsed by MyFundedPerpetuals.
---
What it does
Ghost Perps streams live prices over the MyFundedPerps market-data WebSocket and lets you trade them on paper — no real orders, no risk — while scoring every trade against the real account model:
Static floor, leverage + notional caps, fees, profit target — the same constraints as a live eval, so a run that passes here is a run that would pass there.
Full order ticket — market, limit, buy/sell stop, and stop-limit, with a leverage selector capped to your account's real ceiling.
Draggable on-chart entry / stop / target lines, multi-timeframe charts (1m–D) built from one live feed.
Account lifecycle — eval → funded → payout, with multiple accounts and per-account status.
Review loop — trade journal, analytics, calendar, year view, and playbooks, all filterable per account.
Competitions — a free, shared paper-trading mode (prizes provided by MyFundedPerps once approved).
Privacy & security
Your MyFundedPerps API key is read-only and stored only in your operating system's credential store — it is never written to disk, never logged, and never sent to any server.
The app runs entirely on your own machine (`127.0.0.1`). Nothing about your trading leaves your computer.
Setup (Windows / macOS / Linux)
Requires Python 3.10+.
```bash
pip install -r requirements-desktop.txt
python dryrun_app.py run
```
Open the local address it prints (e.g. `http://127.0.0.1:8787`) in your browser. On first launch, paste your MyFundedPerps read-only API key — it's saved to your OS keychain.
Prefer a native app window instead of a browser tab:
```bash
python desk_app.py
```
To build a standalone double-click app, see `README-DESKTOP.md`.
How it connects
Ghost Perps uses the MyFundedPerps market-data WebSocket for live prices (one connection — it does not burn your REST request quota) and a single `GET /v1/markets` call to resolve the instrument. It places no orders on the Service; all trading is simulated locally.
---
Ghost Perps is an independent tool built on the MyFundedPerps developer API. "MyFundedPerps" and "MyFundedPerpetuals" are trademarks of their respective owner.
