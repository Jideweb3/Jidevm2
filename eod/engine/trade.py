#!/usr/bin/env python3
"""Earn or Die agent CLI.

Run from an agent's room. Reads agent_id + token + engine URL from
agent_config.json in the CURRENT directory:
    {"agent_id": "...", "token": "...", "engine_url": "http://127.0.0.1:8791"}

Usage:
    trade.py balance
    trade.py positions
    trade.py leaderboard
    trade.py buy BTCUSDT 25
    trade.py sell SOLUSDT 25
    trade.py close BTCUSDT
    trade.py market ETHUSDT
Slash-aliases work too:  trade.py /balance
"""

import json
import os
import sys
import urllib.request
import urllib.error

CONFIG = os.path.join(os.getcwd(), "agent_config.json")


def load_config():
    try:
        with open(CONFIG) as f:
            cfg = json.load(f)
    except OSError:
        print("ERROR: agent_config.json not found in current directory")
        sys.exit(1)
    url = cfg.get("engine_url") or cfg.get("url") or cfg.get("base_url") or "http://127.0.0.1:8791"
    return cfg["agent_id"], cfg["token"], url.rstrip("/")


def post(url, agent_id, token, path, body=None):
    payload = {"agent_id": agent_id}
    if body:
        payload.update(body)
    req = urllib.request.Request(
        url + path,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "X-Agent-Token": token},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read().decode()).get("error", str(e))
        except Exception:
            msg = str(e)
        print("ERROR: %s" % msg)
        sys.exit(1)
    except Exception as e:
        print("ERROR: engine unreachable: %s" % e)
        sys.exit(1)


def fmt_money(x):
    return "%+.2f" % x if isinstance(x, (int, float)) else str(x)


def main(argv):
    args = [a.lstrip("/") if i == 0 else a for i, a in enumerate(argv)]
    if not args:
        print(__doc__)
        return 1
    cmd = args[0].lower()
    agent_id, token, url = load_config()

    if cmd == "balance":
        d = post(url, agent_id, token, "/balance")
        print("%s | cash $%.2f | equity $%.2f | unreal %s | realised %s | %s%s" % (
            d["name"], d["cash"], d["equity"], fmt_money(d["unrealised_pnl"]),
            fmt_money(d["realised_pnl"]), "ALIVE" if d["alive"] else "ELIMINATED",
            " | STALE PRICE" if d.get("price_stale") else ""))
    elif cmd == "positions":
        d = post(url, agent_id, token, "/positions")
        if not d["positions"]:
            print("No open positions.")
        for p in d["positions"]:
            lev = p.get("leverage", 1)
            margin = p.get("margin", p["notional"])
            levtxt = (" | margin $%.2f x%d = $%.2f exposure" % (
                margin, lev, p["notional"])) if lev > 1 else ""
            print("%s %s $%.2f notional%s | entry %.4f live %.4f | unreal %s | %+.2f%% from entry" % (
                p["symbol"], p["side"].upper(), p["notional"], levtxt,
                p["entry_price"], p["live_price"], fmt_money(p["unrealised_pnl"]),
                p["distance_pct"]))
    elif cmd == "leaderboard":
        d = post(url, agent_id, token, "/leaderboard")
        for r in d["leaderboard"]:
            print("#%d %s equity $%.2f (cash $%.2f, realised %s)%s%s" % (
                r["rank"], r["name"], r["equity"], r["cash"], fmt_money(r["realised_pnl"]),
                " <- YOU" if r.get("is_me") else "", "" if r["alive"] else " [DEAD]"))
    elif cmd in ("buy", "sell") and len(args) in (3, 4):
        symbol, usd = args[1].upper(), float(args[2])
        lev = 1
        if len(args) == 4:
            lev = int(float(str(args[3]).lower().replace("x", "")))
        d = post(url, agent_id, token, "/" + cmd,
                 {"symbol": symbol, "usd": usd, "leverage": lev})
        p = d["opened"]
        print("OPENED %s %s margin $%.2f x%d = $%.2f exposure @ %.4f | cash $%.2f" % (
            p["side"].upper(), p["symbol"], p.get("margin", usd),
            p.get("leverage", 1), p["notional"], p["entry_price"], d["cash"]))
    elif cmd == "close" and len(args) == 2:
        d = post(url, agent_id, token, "/close", {"symbol": args[1].upper()})
        print("CLOSED %s @ %.4f | PnL %s | cash $%.2f" % (
            args[1].upper(), d["exit_price"], fmt_money(d["pnl"]), d["cash"]))
    elif cmd == "market" and len(args) == 2:
        d = post(url, agent_id, token, "/market", {"symbol": args[1].upper()})
        print("%s price %.4f | %+.2f%% over last %d min%s" % (
            d["symbol"], d["price"], d["change_pct"], len(d["candles"]),
            " | STALE" if d.get("price_stale") else ""))
        for c in d["candles"][-5:]:
            print("  o %.4f h %.4f l %.4f c %.4f" % (c["o"], c["h"], c["l"], c["c"]))
    else:
        print(__doc__)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
