"""Hosted-competition + auth + crypto checks. Run: python -I tests/test_competitions.py"""
import os, sys, asyncio
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from aiohttp.test_utils import TestServer, TestClient

from competitions.models import CompStore, Entry, open_db
from competitions.scoring import rank_entries, score_entry
from competitions.service import CompetitionService
from competitions.crypto import Crypto
from competitions.auth import AuthStore, AuthError, DevEmailSender
from competitions import sandbox, harden
import subprocess, sys as _sys

NQ_CANDLES = ([(1700000000 + i * 60, 100 + i, 101 + i, 99 + i, 100 + i) for i in range(30)] +
              [(1700000000 + (30 + i) * 60, 129 - i, 130 - i, 128 - i, 129 - i) for i in range(30)])

BUYER = ("class S(Strategy):\n"
         "    def on_bar(self, ctx):\n"
         "        if ctx.index == 5 and ctx.flat:\n"
         "            ctx.buy(1, sl_pts=50)\n"
         "        elif ctx.index == 20 and not ctx.flat:\n"
         "            ctx.close()\n")
DONOTHING = "class S(Strategy):\n    def on_bar(self, ctx): pass\n"


# --------------------------------------------------------------------------- #
# sandbox isolation
# --------------------------------------------------------------------------- #
def test_sandbox_runs_normal():
    r = sandbox.run_strategy_sandboxed(BUYER, NQ_CANDLES, market="NQ")
    assert r.ok, r.error
    assert r.metrics["trades"] == 1


def test_run_manual_server_side():
    from dryrun import strategy as strat
    candles = [strat.Candle(*c) for c in NQ_CANDLES]
    orders = [{"bar": 5, "action": "buy", "size": 1, "sl_pts": 50},
              {"bar": 20, "action": "close"}]
    res = strat.run_manual(orders, candles, market="NQ")
    assert res["metrics"]["trades"] == 1
    assert "trading_days" in res["metrics"]


def test_run_manual_bad_orders():
    from dryrun import strategy as strat
    candles = [strat.Candle(*c) for c in NQ_CANDLES]
    try:
        strat.run_manual([{"action": "jump"}], candles, market="NQ")
        assert False
    except strat.StrategyError:
        pass


def test_sandbox_kills_infinite_loop():
    loop = "class S(Strategy):\n    def on_bar(self, ctx):\n        while True:\n            pass\n"
    r = sandbox.run_strategy_sandboxed(loop, NQ_CANDLES, market="NQ", cpu_s=2, wall_timeout=6)
    assert not r.ok and r.error


def test_sandbox_blocks_import():
    r = sandbox.run_strategy_sandboxed("import os\nclass S(Strategy):\n    def on_bar(s, c): pass\n",
                                       NQ_CANDLES, market="NQ")
    assert not r.ok and "import is disabled" in r.error


def test_sandbox_bad_code_is_error_not_crash():
    r = sandbox.run_strategy_sandboxed("def oops(", NQ_CANDLES, market="NQ")
    assert not r.ok and r.error


def test_isolation_report_shape():
    rep = harden.isolation_report()
    assert rep["rlimits"] is True
    assert "network_isolated" in rep and "filesystem_isolated" in rep
    assert "mode" in rep and "note" in rep


def test_container_mode_when_bwrap_present():
    # bwrap isn't installed in CI here; simulate it to verify the container tier
    orig = harden._probe
    harden._probe = lambda: {"bwrap": "/usr/bin/bwrap", "unshare": "/usr/bin/unshare",
                             "userns_net": True, "net": True}
    try:
        cmd, mode = harden.wrap_command(["/py", "-c", "x"], isolation="auto")
        assert mode == "container"
        assert cmd[0].endswith("bwrap") and "--ro-bind" in cmd and "--unshare-all" in cmd
        rep = harden.isolation_report()
        assert rep["filesystem_isolated"] is True and rep["network_isolated"] is True
    finally:
        harden._probe = orig


def test_network_blocked_when_isolation_available():
    # only meaningful where unshare works; skip the assertion otherwise
    if not harden.isolation_available():
        return
    cmd, mode = harden.wrap_command(
        [_sys.executable, "-c", "import socket; socket.create_connection(('1.1.1.1',53),2)"])
    assert mode != "none"
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    assert p.returncode != 0          # no network inside the namespace


# --------------------------------------------------------------------------- #
# crypto
# --------------------------------------------------------------------------- #
def test_password_hash_verify():
    c = Crypto()
    h = c.hash_password("correct horse battery")
    assert h.startswith("scrypt$")
    assert c.verify_password("correct horse battery", h)
    assert not c.verify_password("wrong", h)


def test_password_min_length():
    c = Crypto()
    try:
        c.hash_password("short")
        assert False, "should reject short passwords"
    except ValueError:
        pass


def test_encrypt_roundtrip_and_opacity():
    c = Crypto()
    tok = c.encrypt("class S(Strategy): pass")
    assert "Strategy" not in tok                 # ciphertext hides the code
    assert c.decrypt(tok) == "class S(Strategy): pass"


def test_blind_index_is_deterministic_and_distinct():
    c = Crypto()
    assert c.blind_index("A@x.com") == c.blind_index("a@x.com ")   # normalized
    assert c.blind_index("a@x.com") != c.blind_index("b@x.com")


def test_code_hash_verify():
    c = Crypto()
    code = c.new_code()
    assert len(code) == 6 and code.isdigit()
    h = c.hash_code(code)
    assert c.verify_code(code, h)
    assert not c.verify_code("999999" if code != "999999" else "000000", h)


# --------------------------------------------------------------------------- #
# auth store
# --------------------------------------------------------------------------- #
def _auth():
    crypto = Crypto()
    return AuthStore(open_db(":memory:"), crypto, DevEmailSender()), crypto


def test_register_verify_login():
    a, _ = _auth()
    a.register("ash@example.com", "password123")
    code = a.sender.last["ash@example.com"]
    token = a.verify_email("ash@example.com", code)
    u = a.session_user(token)
    assert u and u.email == "ash@example.com" and u.verified
    # password login now works
    tok2 = a.login_password("ash@example.com", "password123")
    assert a.session_user(tok2).email == "ash@example.com"


def test_wrong_password_rejected():
    a, _ = _auth()
    a.register("x@y.com", "password123")
    a.verify_email("x@y.com", a.sender.last["x@y.com"])
    try:
        a.login_password("x@y.com", "nope")
        assert False
    except AuthError as e:
        assert e.status == 401


def test_unverified_cannot_login():
    a, _ = _auth()
    a.register("u@v.com", "password123")
    try:
        a.login_password("u@v.com", "password123")
        assert False
    except AuthError as e:
        assert e.status == 403


def test_duplicate_email_rejected():
    a, _ = _auth()
    a.register("dup@z.com", "password123")
    try:
        a.register("dup@z.com", "password123")
        assert False
    except AuthError as e:
        assert e.status == 409


def test_login_code_flow():
    a, _ = _auth()
    a.register("c@d.com", "password123")
    a.verify_email("c@d.com", a.sender.last["c@d.com"])
    a.request_login_code("c@d.com")
    token = a.login_code("c@d.com", a.sender.last["c@d.com"])
    assert a.session_user(token).email == "c@d.com"


def test_code_attempts_limited():
    a, _ = _auth()
    a.register("e@f.com", "password123")
    for _ in range(5):
        try:
            a.verify_email("e@f.com", "000000")   # wrong
        except AuthError:
            pass
    try:
        a.verify_email("e@f.com", "000000")
        assert False
    except AuthError as e:
        assert e.status in (400, 429)


# --------------------------------------------------------------------------- #
# encryption at rest
# --------------------------------------------------------------------------- #
def test_entry_code_encrypted_at_rest():
    crypto = Crypto()
    conn = open_db(":memory:")
    store = CompStore(conn=conn, crypto=crypto)
    comp = store.create_competition("c", market="NQ", candles=NQ_CANDLES)
    store.add_or_update_entry(Entry(id="e1", comp_id=comp.id, user="u", name="n", code=BUYER))
    raw = conn.execute("SELECT code FROM entries").fetchone()["code"]
    assert "Strategy" not in raw                 # not stored in clear
    assert store.entries_for(comp.id)[0].code == BUYER   # decrypts back


def test_email_encrypted_at_rest():
    crypto = Crypto()
    conn = open_db(":memory:")
    a = AuthStore(conn, crypto, DevEmailSender())
    a.register("secret@person.com", "password123")
    row = conn.execute("SELECT email_enc, email_idx FROM users").fetchone()
    assert "secret@person.com" not in (row["email_enc"] or "")   # encrypted
    assert row["email_idx"] == crypto.blind_index("secret@person.com")  # looked up by index


# --------------------------------------------------------------------------- #
# store + scoring
# --------------------------------------------------------------------------- #
def test_store_roundtrip():
    s = CompStore(":memory:")
    c = s.create_competition("Weekly", market="NQ", candles=NQ_CANDLES)
    assert s.get_competition(c.id).name == "Weekly"
    s.add_or_update_entry(Entry(id="e1", comp_id=c.id, user="ash", name="v1", code=BUYER,
                                score=3.2, metrics={"return_pct": 3.2}))
    assert len(s.entries_for(c.id)) == 1 and s.entries_for(c.id)[0].score == 3.2


def test_breach_is_disqualified():
    assert score_entry({"return_pct": 9.0, "breached": "max_loss"})[1] == "disqualified"
    assert score_entry({"return_pct": 2.0, "breached": None})[1] == "eligible"


def test_eligibility_gates():
    from competitions.scoring import eligibility
    rules = {"min_trades": 5, "min_days": 2, "max_day_share": 0.6}
    # a one-shot gamble: 1 trade, 1 day, all profit in one day -> ineligible
    st, flags = eligibility({"return_pct": 40, "trades": 1, "trading_days": 1,
                             "net_pnl": 4000, "best_day_share": 1.0}, rules)
    assert st == "ineligible"
    assert "too_few_trades" in flags and "too_few_days" in flags and "inconsistent" in flags
    # a solid entry clears the gates
    st, flags = eligibility({"return_pct": 8, "trades": 20, "trading_days": 6,
                             "net_pnl": 800, "best_day_share": 0.3}, rules)
    assert st == "eligible" and not flags
    # a breach always disqualifies, gates or not
    assert eligibility({"breached": "max_loss"}, rules)[0] == "disqualified"


def test_eligibility_tiers_rank_below():
    from competitions.models import Entry
    def mk(uid, ret, status):
        return Entry(id=uid, comp_id="c", user=uid, name="n", code="", score=ret,
                     status=status, metrics={"return_pct": ret, "max_drawdown_pct": 3})
    elig = mk("e", 3.0, "eligible")
    inel = mk("i", 50.0, "ineligible")   # higher return but gated
    dq = mk("d", 99.0, "disqualified")
    ranked = rank_entries([dq, inel, elig])
    assert [x.id for x in ranked] == ["e", "i", "d"]   # eligible beats a gamed 50%/99%


def test_ranking_order():
    def mk(uid, ret, breached=None, pf=2.0, dd=3.0):
        sc, st = score_entry({"return_pct": ret, "breached": breached,
                              "profit_factor": pf, "max_drawdown_pct": dd})
        return Entry(id=uid, comp_id="c", user=uid, name="n", code="", score=sc, status=st,
                     metrics={"return_pct": ret, "breached": breached,
                              "profit_factor": pf, "max_drawdown_pct": dd})
    win, mid, dq = mk("win", 5.0), mk("mid", 2.0), mk("dq", 9.0, breached="max_loss")
    ranked = rank_entries([dq, mid, win])
    assert [e.id for e in ranked] == ["win", "mid", "dq"]
    assert win.rank == 1 and dq.rank == 3


# --------------------------------------------------------------------------- #
# service (end to end, authenticated)
# --------------------------------------------------------------------------- #
async def _svc_run():
    svc = CompetitionService(":memory:")
    client = TestClient(TestServer(svc.make_app()))
    await client.start_server()
    try:
        # register -> verify -> token
        r = await client.post("/auth/register", json={"email": "ash@gp.com", "password": "password123"})
        assert r.status == 200, await r.json()
        code = svc.auth.sender.last["ash@gp.com"]
        r = await client.post("/auth/verify", json={"email": "ash@gp.com", "code": code})
        token = (await r.json())["token"]
        hdr = {"Authorization": f"Bearer {token}"}

        # /auth/me
        r = await client.get("/auth/me", headers=hdr)
        assert (await r.json())["user"]["email"] == "ash@gp.com"

        # create a competition
        r = await client.post("/comp", json={"name": "Builders Cup", "market": "NQ",
                                             "candles": NQ_CANDLES})
        cid = (await r.json())["id"]

        # enter WITHOUT a token -> 401
        r = await client.post(f"/comp/{cid}/enter", json={"name": "x", "code": BUYER})
        assert r.status == 401

        # enter WITH token
        r = await client.post(f"/comp/{cid}/enter", headers=hdr,
                              json={"name": "buyer", "code": BUYER})
        assert r.status == 200, await r.json()

        # second user via passwordless login code
        await client.post("/auth/register", json={"email": "sam@gp.com", "password": "password123"})
        await client.post("/auth/verify", json={"email": "sam@gp.com",
                                                "code": svc.auth.sender.last["sam@gp.com"]})
        await client.post("/auth/login/code", json={"email": "sam@gp.com"})
        r = await client.post("/auth/login/code/verify",
                             json={"email": "sam@gp.com", "code": svc.auth.sender.last["sam@gp.com"]})
        hdr2 = {"Authorization": f"Bearer {(await r.json())['token']}"}
        r = await client.post(f"/comp/{cid}/enter", headers=hdr2,
                             json={"name": "flat", "code": DONOTHING})
        assert r.status == 200

        # leaderboard has both
        board = (await (await client.get(f"/comp/{cid}/leaderboard")).json())["leaderboard"]
        assert len(board) == 2 and {b["rank"] for b in board} == {1, 2}

        # bad strategy -> 400; infinite loop -> 400 (handled, not a crash)
        r = await client.post(f"/comp/{cid}/enter", headers=hdr, json={"name": "bad", "code": "def ("})
        assert r.status == 400
        r = await client.post(f"/comp/{cid}/enter", headers=hdr,
                             json={"name": "loop", "code": "class S(Strategy):\n    def on_bar(s,c):\n        while True: pass\n"})
        assert r.status == 400

        # close -> further entries rejected
        await client.post(f"/comp/{cid}/close")
        r = await client.post(f"/comp/{cid}/enter", headers=hdr, json={"name": "z", "code": DONOTHING})
        assert r.status == 400
        print("competition service (authenticated) OK")
    finally:
        await client.close()


async def _health_run():
    svc = CompetitionService(":memory:")
    client = TestClient(TestServer(svc.make_app()))
    await client.start_server()
    try:
        r = await client.get("/health")
        j = await r.json()
        assert r.status == 200 and j["ok"] is True
        assert "mode" in j["sandbox"] and "filesystem_isolated" in j["sandbox"]
        # the web client is served at /
        r = await client.get("/")
        assert r.status == 200
    finally:
        await client.close()


def test_health_and_index():
    asyncio.run(_health_run())


async def _open_signup_run():
    import os as _os
    svc = CompetitionService(":memory:")
    client = TestClient(TestServer(svc.make_app()))
    await client.start_server()
    _os.environ["GP_OPEN_SIGNUP"] = "1"
    try:
        r = await client.post("/auth/register", json={"email": "a@b.com", "password": "password123"})
        j = await r.json()
        assert j["next"] == "ready" and j["token"]          # signed in immediately
        r = await client.get("/auth/me", headers={"Authorization": "Bearer " + j["token"]})
        assert (await r.json())["user"]["email"] == "a@b.com"
    finally:
        _os.environ.pop("GP_OPEN_SIGNUP", None)
        await client.close()


def test_open_signup_mode():
    asyncio.run(_open_signup_run())


def test_service_full():
    asyncio.run(_svc_run())


async def _svc_prize_run():
    svc = CompetitionService(":memory:")
    client = TestClient(TestServer(svc.make_app()))
    await client.start_server()

    async def signup(email):
        await client.post("/auth/register", json={"email": email, "password": "password123"})
        r = await client.post("/auth/verify", json={"email": email, "code": svc.auth.sender.last[email]})
        return {"Authorization": "Bearer " + (await r.json())["token"]}

    try:
        ash = await signup("ash@p.com")
        sam = await signup("sam@p.com")
        # prize comp with a min-trades gate
        r = await client.post("/comp", json={"name": "Prize Cup", "market": "NQ",
                                             "candles": NQ_CANDLES, "prize": True,
                                             "eligibility": {"min_trades": 1}})
        cid = (await r.json())["id"]

        # MANUAL entry, executed server-side
        r = await client.post(f"/comp/{cid}/enter", headers=ash, json={
            "name": "hand", "kind": "manual",
            "orders": [{"bar": 5, "action": "buy", "sl_pts": 50}, {"bar": 20, "action": "close"}]})
        j = await r.json()
        assert r.status == 200, j
        assert j["entry"]["kind"] == "manual"
        assert j["entry"]["review"] is True            # prize comp holds for review
        assert j["entry"]["status"] in ("eligible", "ineligible")

        # one entry per account in a prize comp -> second (different name) rejected
        r = await client.post(f"/comp/{cid}/enter", headers=ash, json={
            "name": "second", "kind": "manual", "orders": [{"bar": 5, "action": "buy", "sl_pts": 50}]})
        assert r.status == 409

        # a different user from the same client (same IP) gets a shared_ip flag
        r = await client.post(f"/comp/{cid}/enter", headers=sam, json={
            "name": "sam-hand", "kind": "manual",
            "orders": [{"bar": 5, "action": "buy", "sl_pts": 50}, {"bar": 20, "action": "close"}]})
        assert "shared_ip" in (await r.json())["entry"]["flags"]

        # a no-trade EA is ineligible under the min-trades gate
        r = await client.post(f"/comp/{cid}/enter", headers=ash, json={
            "name": "hand", "code": DONOTHING})     # same name -> replaces ash's entry
        assert "too_few_trades" in (await r.json())["entry"]["flags"]
        print("prize comp + anti-abuse OK")
    finally:
        await client.close()


def test_service_prize_and_abuse():
    asyncio.run(_svc_prize_run())


async def _live_clock_run():
    svc = CompetitionService(":memory:")
    client = TestClient(TestServer(svc.make_app()))
    await client.start_server()

    async def signup(email):
        await client.post("/auth/register", json={"email": email, "password": "password123"})
        r = await client.post("/auth/verify", json={"email": email, "code": svc.auth.sender.last[email]})
        return {"Authorization": "Bearer " + (await r.json())["token"]}

    try:
        ash = await signup("ash@live.com")
        svc._now = lambda: 1000.0                      # a fixed, controllable clock
        # live comp: starts at 1100, 1 real second per bar, 60 bars -> ends 1160
        r = await client.post("/comp", json={"name": "Live", "market": "NQ",
                                             "candles": NQ_CANDLES, "mode": "live",
                                             "starts": 1100.0, "tf_seconds": 1})
        c = await r.json(); cid = c["id"]
        assert c["phase"] == "scheduled" and c["revealed"] == 0

        # trading before the window opens is rejected
        r = await client.post(f"/comp/{cid}/order", headers=ash, json={"action": "buy", "sl_pts": 50})
        assert r.status == 400

        # window opens: at t=1105, 6 bars are revealed
        svc._now = lambda: 1105.0
        r = await client.get(f"/comp/{cid}")
        assert (await r.json())["competition"]["revealed"] == 6
        r = await client.post(f"/comp/{cid}/order", headers=ash, json={"action": "buy", "sl_pts": 50})
        j = await r.json()
        assert r.status == 200 and j["revealed"] == 6   # order pinned to the current bar

        # the live desk shows revealed bars + the open position (no future leak)
        dk = await (await client.get(f"/comp/{cid}/desk", headers=ash)).json()
        assert dk["revealed"] == 6 and dk["bar"]["index"] == 5 and len(dk["closes"]) == 6
        assert dk["state"]["position"]["side"] == "long"

        # later in the window, close
        svc._now = lambda: 1130.0
        r = await client.post(f"/comp/{cid}/order", headers=ash, json={"action": "close"})
        assert r.status == 200

        # after the window ends, reads finalize + close the comp over the full series
        svc._now = lambda: 1200.0
        r = await client.get(f"/comp/{cid}")
        d = await r.json()
        assert d["competition"]["phase"] == "ended"
        assert d["competition"]["status"] == "closed"
        assert len(d["leaderboard"]) == 1
        # ordering after the window is now rejected
        r = await client.post(f"/comp/{cid}/order", headers=ash, json={"action": "buy", "sl_pts": 50})
        assert r.status == 400
        print("live clock OK")
    finally:
        await client.close()


def test_live_clock():
    asyncio.run(_live_clock_run())


def test_db_layer_sqlite_and_translation():
    from competitions.db import Database, is_pg_url
    assert is_pg_url("postgresql://x") and is_pg_url("postgres://x")
    assert not is_pg_url("/data/x.db") and not is_pg_url(":memory:")
    db = Database(":memory:")
    assert db.is_pg is False
    assert db._t("WHERE a=? AND b=?") == "WHERE a=? AND b=?"   # untouched for sqlite
    db.executescript("CREATE TABLE t(a TEXT, b double precision);")
    db.execute("INSERT INTO t VALUES(?,?)", ("x", 1.5)); db.commit()
    assert db.execute("SELECT b FROM t WHERE a=?", ("x",)).fetchone()["b"] == 1.5


async def _admin_reset_run():
    import os as _os
    svc = CompetitionService(":memory:")
    client = TestClient(TestServer(svc.make_app()))
    await client.start_server()

    async def signup(email):
        await client.post("/auth/register", json={"email": email, "password": "password123"})
        r = await client.post("/auth/verify", json={"email": email, "code": svc.auth.sender.last[email]})
        return {"Authorization": "Bearer " + (await r.json())["token"]}

    try:
        ash = await signup("ash@a.com")
        cid = (await (await client.post("/comp", json={"name": "C", "market": "NQ",
                                                      "candles": NQ_CANDLES})).json())["id"]
        await client.post(f"/comp/{cid}/enter", headers=ash, json={"name": "b", "code": BUYER})
        assert len((await (await client.get(f"/comp/{cid}/leaderboard")).json())["leaderboard"]) == 1

        # reset without the admin token is refused -> board intact
        r = await client.post(f"/comp/{cid}/reset")
        assert r.status == 403
        assert len((await (await client.get(f"/comp/{cid}/leaderboard")).json())["leaderboard"]) == 1

        # with the token, the board clears (only when you say)
        _os.environ["GP_ADMIN_TOKEN"] = "sekret"
        r = await client.post(f"/comp/{cid}/reset", headers={"X-Admin-Token": "sekret"})
        assert r.status == 200 and (await r.json())["cleared"] == 1
        assert len((await (await client.get(f"/comp/{cid}/leaderboard")).json())["leaderboard"]) == 0
        print("admin reset OK")
    finally:
        _os.environ.pop("GP_ADMIN_TOKEN", None)
        await client.close()


def test_admin_reset():
    asyncio.run(_admin_reset_run())


if __name__ == "__main__":
    import traceback
    g = dict(globals())
    tests = [v for k, v in g.items() if k.startswith("test_") and callable(v)]
    passed = 0
    for fn in tests:
        try:
            fn(); passed += 1
        except Exception:
            print(f"FAIL {fn.__name__}"); traceback.print_exc()
    print(f"\n{passed}/{len(tests)} passed")
