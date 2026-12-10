#!/usr/bin/env python3
"""Offline tests for the Earn or Die engine.

Run:  python3 test_engine.py
Uses EOD_PRICE_MODE=stub (no Binance calls), a temp state dir, and an
ephemeral port.
"""

import json
import os
import sys
import tempfile
import threading
import urllib.request
import urllib.error

os.environ["EOD_PRICE_MODE"] = "stub"
os.environ["EOD_ADMIN_TOKEN"] = "test-admin"

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import engine  # noqa: E402

TMP = tempfile.mkdtemp(prefix="eod-test-")
engine.STATE_FILE = os.path.join(TMP, "state.json")
engine.AGENTS_FILE = os.path.join(TMP, "agents.json")
engine.reset_state()
engine.set_stub_price("BTCUSDT", 100.0)

SERVER = engine.make_server(port=0)
PORT = SERVER.server_address[1]
threading.Thread(target=SERVER.serve_forever, daemon=True).start()
BASE = "http://127.0.0.1:%d" % PORT

FAILURES = []


def check(label, cond):
    print(("PASS" if cond else "FAIL"), "-", label)
    if not cond:
        FAILURES.append(label)


def post(path, body=None, token=None, admin=False):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["X-Agent-Token"] = token
    if admin:
        headers["X-Admin-Token"] = "test-admin"
    req = urllib.request.Request(BASE + path,
                                 data=json.dumps(body or {}).encode(),
                                 headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


try:
    # --- register two agents ---
    code, a = post("/register", {"agent_id": "a1", "name": "ALPHA", "token": "tok-a",
                                 "start_balance": 100}, admin=True)
    check("register ALPHA", code == 200 and a["cash"] == 100)
    code, b = post("/register", {"agent_id": "b2", "name": "BRAVO", "token": "tok-b",
                                 "start_balance": 100}, admin=True)
    check("register BRAVO", code == 200)

    # --- auth rejection ---
    code, _ = post("/balance", {"agent_id": "a1"}, token="wrong-token")
    check("wrong token rejected (401)", code == 401)
    code, _ = post("/balance", {"agent_id": "a1"})
    check("missing token rejected (401)", code == 401)
    code, _ = post("/register", {"agent_id": "x", "name": "X", "token": "t"})
    check("register without admin token rejected (401)", code == 401)

    # --- long trade: buy $50 BTC @100, price +10% -> 110, close = +$5 ---
    code, d = post("/buy", {"agent_id": "a1", "symbol": "BTCUSDT", "usd": 50}, token="tok-a")
    check("ALPHA opens long", code == 200 and d["opened"]["side"] == "long"
          and d["opened"]["entry_price"] == 100.0)
    code, d = post("/positions", {"agent_id": "a1"}, token="tok-a")
    check("position listed", code == 200 and len(d["positions"]) == 1)
    engine.set_stub_price("BTCUSDT", 110.0)
    code, d = post("/positions", {"agent_id": "a1"}, token="tok-a")
    check("unrealised PnL +5 at +10%", abs(d["positions"][0]["unrealised_pnl"] - 5.0) < 1e-9)
    code, d = post("/close", {"agent_id": "a1", "symbol": "BTCUSDT"}, token="tok-a")
    check("long close PnL +5", code == 200 and abs(d["pnl"] - 5.0) < 1e-9)
    code, d = post("/balance", {"agent_id": "a1"}, token="tok-a")
    check("ALPHA cash 105 after long win", abs(d["cash"] - 105.0) < 1e-9
          and abs(d["realised_pnl"] - 5.0) < 1e-9)

    # --- short trade: sell $50 BTC @110, price falls to 88 (-20%), close = +$10 ---
    code, d = post("/sell", {"agent_id": "b2", "symbol": "BTCUSDT", "usd": 50}, token="tok-b")
    check("BRAVO opens short @110", code == 200 and d["opened"]["side"] == "short"
          and d["opened"]["entry_price"] == 110.0)
    engine.set_stub_price("BTCUSDT", 88.0)
    code, d = post("/close", {"agent_id": "b2", "symbol": "BTCUSDT"}, token="tok-b")
    check("short close PnL +10", code == 200 and abs(d["pnl"] - 10.0) < 1e-6)
    code, d = post("/balance", {"agent_id": "b2"}, token="tok-b")
    check("BRAVO cash 110 after short win", abs(d["cash"] - 110.0) < 1e-6)

    # --- duplicate position on same symbol rejected ---
    post("/buy", {"agent_id": "a1", "symbol": "BTCUSDT", "usd": 10}, token="tok-a")
    code, _ = post("/buy", {"agent_id": "a1", "symbol": "BTCUSDT", "usd": 10}, token="tok-a")
    check("second position on same symbol rejected (409)", code == 409)
    post("/close", {"agent_id": "a1", "symbol": "BTCUSDT"}, token="tok-a")

    # --- leaderboard ordering: BRAVO (110) above ALPHA (105 after scratch close) ---
    code, d = post("/leaderboard", {"agent_id": "a1"}, token="tok-a")
    lb = d["leaderboard"]
    check("leaderboard has 2 agents", code == 200 and len(lb) == 2)
    check("leaderboard order BRAVO #1, ALPHA #2",
          lb[0]["name"] == "BRAVO" and lb[0]["rank"] == 1
          and lb[1]["name"] == "ALPHA" and lb[1]["rank"] == 2)
    check("requester rank marked", d["my_rank"] == 2
          and lb[1].get("is_me") is True and lb[0].get("is_me") is False)
    check("leaderboard has timestamp", isinstance(d.get("timestamp"), int))

    # --- market endpoint in stub mode ---
    code, d = post("/market", {"agent_id": "a1", "symbol": "BTCUSDT"}, token="tok-a")
    check("market returns price + 30 candles", code == 200 and d["price"] == 88.0
          and len(d["candles"]) == 30)

    # --- eliminate ---
    code, d = post("/eliminate", {"agent_id": "b2"}, admin=True)
    check("eliminate BRAVO", code == 200 and d["alive"] is False)
    code, d = post("/balance", {"agent_id": "b2"}, token="tok-b")
    check("BRAVO alive=false after elimination", d["alive"] is False)
    code, _ = post("/buy", {"agent_id": "b2", "symbol": "BTCUSDT", "usd": 10}, token="tok-b")
    check("eliminated agent cannot trade (403)", code == 403)

    # --- persistence files written ---
    check("state.json + agents.json written",
          os.path.exists(engine.STATE_FILE) and os.path.exists(engine.AGENTS_FILE))
finally:
    SERVER.shutdown()

print()
if FAILURES:
    print("FAILED: %d check(s): %s" % (len(FAILURES), FAILURES))
    sys.exit(1)
print("ALL TESTS PASSED")
