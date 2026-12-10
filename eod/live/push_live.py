#!/usr/bin/env python3
"""Push the Earn or Die leaderboard to the Cloudflare worker every 20s.
Reads the same on-disk state the orchestrator writes, so it survives
independently and can be restarted on its own:
    nohup python3 live/push_live.py > live/push.log 2>&1 &
"""
import json
import os
import sys
import time
import urllib.request

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
URL = "https://eod-live.boostnest.workers.dev/push"
SECRET_FILE = os.path.join(BASE, ".push-secret")


META_FILE = os.path.join(BASE, "live", "live_meta.json")


def load_meta():
    try:
        return json.load(open(META_FILE))
    except Exception:
        return {}


def save_meta(m):
    tmp = META_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(m, f)
    os.replace(tmp, META_FILE)


def build_payload():
    import orchestrator as orc
    sys.path.insert(0, os.path.join(BASE, "engine"))
    import engine as eng
    game = orc.load_game()
    eq, alive_rank = orc.rankings()
    # --- open trades with live PnL ---
    positions = []
    st = json.load(open(os.path.join(BASE, "engine", "state.json")))
    for a in st["agents"].values():
        for p in a.get("positions", []):
            try:
                live, _s = eng.get_price(p["symbol"])
                unreal = eng.position_pnl(p, live)
            except Exception:
                live, unreal = p["entry_price"], 0.0
            positions.append({
                "name": a["name"], "side": p["side"], "symbol": p["symbol"],
                "margin": p.get("margin", p["notional"]),
                "leverage": p.get("leverage", 1),
                "exposure": round(p["notional"], 2),
                "entry": p["entry_price"], "live": live,
                "unreal": round(unreal, 2)})
    positions.sort(key=lambda x: x["unreal"], reverse=True)
    rank_of = {v["name"]: i + 1 for i, v in enumerate(alive_rank)}
    rows = []
    for aid, a in game["agents"].items():
        e = eq.get(aid, {})
        rows.append({"name": a["name"],
                     "equity": e.get("equity", 0),
                     "cash": e.get("cash", 0), "alive": a["alive"],
                     "rank": rank_of.get(a["name"], 0),
                     "turns": a["turns"]})
    rows.sort(key=lambda x: (x["alive"], x["rank"] or 999), reverse=False)
    rows.sort(key=lambda x: (not x["alive"], x["rank"] == 0,
                             x["rank"] or 999))
    cp = game.get("cp", {})
    run = game.get("run", {})
    # --- runtime meta (persisted so the page can show clocks) ---
    meta = load_meta()
    now = int(time.time())
    if not meta.get("game_start_ts"):
        meta["game_start_ts"] = now
    stage_now = cp.get("stage", 1)
    if meta.get("stage") != stage_now or (
            cp.get("stage_open") and not meta.get("stage_open")):
        meta["stage"] = stage_now
        meta["stage_start_ts"] = now
        meta["stage_open"] = bool(cp.get("stage_open"))
        save_meta(meta)
    events = []
    for logname in ("game.log", "live-game.log"):
        logp = os.path.join(BASE, "game", logname)
        if os.path.exists(logp):
            for line in open(logp):
                if any(k in line for k in ("ELIMINATION", "WINNER", "RESUME",
                                           "BROADCAST", "turn ", "STAGE",
                                           "FAILED", "DEAD")):
                    events.append(line.strip().split("] ", 1)[-1])
            break
    events = events[-12:]
    # --- agent feed: each agent's latest turn words, for ringside eyes ---
    feed = []
    for aid, a in game["agents"].items():
        entry = {"name": a["name"], "turn": a["turns"], "text": ""}
        try:
            raw = open(os.path.join(a["room"], "TURN_LOG.md")).read()
            last = raw.rsplit("## Turn", 1)[-1]
            entry["text"] = last.split("\n", 1)[-1].strip()[:400] if "\n" in last else ""
        except Exception:
            pass
        feed.append(entry)
    # --- rooms snapshot: strategy + turn log per agent, so the champion's
    # real playbook survives the runner (Jide, 2026-12-10) ---
    rooms = {}
    for aid, a in game["agents"].items():
        snap = {}
        for fname, cap in (("strategy.md", 4000), ("TURN_LOG.md", 6000)):
            try:
                snap[fname] = open(os.path.join(a["room"], fname)).read()[-cap:]
            except Exception:
                snap[fname] = ""
        rooms[a["name"]] = snap
    return {"ts": int(time.time()), "rows": rows, "feed": feed,
            "rooms": rooms,
            "stage": min(cp.get("stage", 1), run.get("stages", 3)),
            "stages": run.get("stages", 3),
            "stage_minutes": run.get("stage_minutes", 30),
            "heartbeat_minutes": run.get("heartbeat_minutes", 5),
            "hb_done": cp.get("hb", 0),
            "intro": bool(cp.get("intro")),
            "forge": bool(cp.get("forge")),
            "stage_open": bool(cp.get("stage_open")),
            "alive": len(alive_rank),
            "finished": bool(cp.get("finished")),
            "positions": positions,
            "game_start_ts": meta.get("game_start_ts"),
            "stage_start_ts": meta.get("stage_start_ts"),
            "events": events}


def main():
    secret = open(SECRET_FILE).read().strip()
    import subprocess
    while True:
        try:
            payload = json.dumps(build_payload())
            # urllib is mangled by this box's egress proxy (403s); curl
            # takes the working path, same as the LSE bridge lessons.
            r = subprocess.run(
                ["curl", "-s", "-X", "POST", URL,
                 "-H", "content-type: application/json",
                 "-H", "x-push-secret: " + secret,
                 "-d", "@-", "-w", "\n%{http_code}"],
                input=payload, capture_output=True, text=True, timeout=30)
            if '"ok"' not in r.stdout and "\n200" not in r.stdout:
                print("push failed:", r.stdout[-120:], r.stderr[-120:],
                      flush=True)
        except Exception as e:
            print("push failed:", e, flush=True)
        time.sleep(10)


if __name__ == "__main__":
    main()
