import os, sys, asyncio, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pathlib import Path
from aiohttp.test_utils import TestServer, TestClient
from dryrun.server import DryRunServer


async def _run():
    with tempfile.TemporaryDirectory() as d:
        srv = DryRunServer(journal_path=Path(d) / "journal.json")
        server = TestServer(srv.make_app())
        client = TestClient(server)
        await client.start_server()
        try:
            # status
            r = await client.get("/api/status"); s = await r.json()
            assert r.status == 200 and s["has_key"] is False
            assert "NAS100" in s["markets"]

            # new sample session
            r = await client.post("/api/session", json={"market": "NAS100",
                "mode": "sample", "random_start": False})
            st = await r.json()
            assert r.status == 200
            assert st["account"]["floor"] == 9_500.0
            assert st["position"] is None
            assert len(st["candles"]) >= 1

            # open a long below entry
            entry = st["candles"][-1]["c"]
            r = await client.post("/api/open", json={"side": "long",
                "stop": entry - 50, "size": 1.0, "target": entry + 40})
            o = await r.json()
            assert r.status == 200, o
            assert o["state"]["position"]["side"] == "long"

            # reveal until the position closes or bars run out
            closed_total = 0
            for _ in range(400):
                r = await client.post("/api/reveal", json={"steps": 5})
                j = await r.json()
                closed_total += len(j["closed"])
                if j["state"]["position"] is None or j["state"]["done"]:
                    break

            # journal recorded the close(s)
            r = await client.get("/api/journal"); jr = await r.json()
            assert len(jr["trades"]) == closed_total
            if closed_total:
                tid = jr["trades"][0]["id"]
                r = await client.post("/api/journal/annotate", json={"id": tid,
                    "setup_tags": ["Sweep"], "grade": "B", "note": "ok"})
                assert (await r.json())["ok"] is True
                r = await client.get("/api/review"); rev = await r.json()
                assert rev["count"] == closed_total

            # reject an invalid order (long stop above entry) on a fresh session
            await client.post("/api/session", json={"market": "NAS100",
                "mode": "sample", "random_start": False})
            e = st["candles"][-1]["c"]
            r = await client.post("/api/open", json={"side": "long",
                "stop": e + 999999, "size": 1.0})
            assert r.status == 400

            print("server loop OK; closed", closed_total, "trade(s)")

            # --- Python EA (bot) endpoints ---
            r = await client.get("/api/bot/template"); tpl = await r.json()
            assert "Strategy" in tpl["code"]

            # backtest the starter strategy on sample data (no live session)
            r = await client.post("/api/bot/backtest", json={
                "code": tpl["code"], "market": "NQ", "size": 1})
            bt = await r.json()
            assert r.status == 200, bt
            assert "metrics" in bt and "equity_curve" in bt
            assert bt["source"] == "sample"
            assert bt["metrics"]["trades"] >= 0

            # a bad strategy returns a clean 400 with a message
            r = await client.post("/api/bot/backtest", json={"code": "nonsense ("})
            assert r.status == 400
            assert "error" in (await r.json())

            # deploy requires a live session
            r = await client.post("/api/bot/deploy", json={"code": tpl["code"]})
            assert r.status == 400

            print("bot endpoints OK; backtest trades", bt["metrics"]["trades"])
        finally:
            await client.close()


def test_server_full_loop():
    asyncio.run(_run())


async def _run_sse():
    with tempfile.TemporaryDirectory() as d:
        srv = DryRunServer(journal_path=Path(d) / "journal.json")
        server = TestServer(srv.make_app()); client = TestClient(server)
        await client.start_server()
        try:
            r = await client.get("/api/events")
            assert r.status == 200
            assert r.headers["Content-Type"].startswith("text/event-stream")

            async def next_data(timeout=5.0):
                import json as _j
                while True:
                    line = await asyncio.wait_for(r.content.readline(), timeout)
                    if not line:
                        return None
                    if line.startswith(b"data: "):
                        return _j.loads(line[6:].strip())

            # first frame is the current state, pushed immediately
            first = await next_data()
            assert isinstance(first, dict)
            # a _notify() wakes the open stream with a fresh snapshot
            srv._notify()
            pushed = await next_data()
            assert isinstance(pushed, dict)
            assert srv._subs, "stream should be a registered subscriber"
            print("SSE push OK")
        finally:
            await client.close()
        # closing the client tears down the stream; subscriber set empties
        assert not srv._subs


def test_server_sse_push():
    asyncio.run(_run_sse())


async def _run_new():
    import aiohttp
    with tempfile.TemporaryDirectory() as d:
        srv = DryRunServer(journal_path=Path(d) / "j.json", playbook_path=Path(d) / "p.json")
        server = TestServer(srv.make_app()); client = TestClient(server)
        await client.start_server()
        try:
            # import a tiny CSV, then start an imported session
            csv = ("Date,Time,Open,High,Low,Close\n" +
                   "".join(f"2026-11-02,09:{i:02d}:00,{24000+i},{24010+i},{23990+i},{24005+i}\n"
                           for i in range(50)))
            form = aiohttp.FormData()
            form.add_field("file", csv, filename="nq.csv", content_type="text/csv")
            r = await client.post("/api/import", data=form)
            imp = await r.json()
            assert r.status == 200 and imp["candles"] == 50, imp
            day = imp["days"][0]
            r = await client.post("/api/session", json={"market": "NAS100",
                "mode": "imported", "date": day, "timeframe": 5})
            st = await r.json(); assert r.status == 200, st
            assert st["candles"], "imported+aggregated session has candles"

            # playbooks CRUD
            r = await client.post("/api/playbooks", json={"name": "London sweep", "rules": "sweep+IFVG"})
            pb = await r.json(); assert pb["id"]
            r = await client.get("/api/playbooks"); pbs = await r.json()
            assert any(x["id"] == pb["id"] and "stats" in x for x in pbs["playbooks"])
            r = await client.request("DELETE", "/api/playbooks", json={"id": pb["id"]})
            assert (await r.json())["ok"] is True

            # calendar + filtered review don't error with no trades
            r = await client.get("/api/calendar"); assert r.status == 200
            r = await client.get("/api/review?side=long"); assert r.status == 200
            print("new endpoints OK")
        finally:
            await client.close()


def test_server_new_endpoints():
    asyncio.run(_run_new())


if __name__ == "__main__":
    import traceback
    p = 0
    fns = (test_server_full_loop, test_server_new_endpoints, test_server_sse_push)
    for fn in fns:
        try:
            fn(); p += 1
        except Exception:
            print("FAIL", fn.__name__); traceback.print_exc()
    print(f"\n{p}/{len(fns)} passed")
    sys.exit(0 if p == len(fns) else 1)
