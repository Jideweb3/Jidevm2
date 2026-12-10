#!/usr/bin/env python3
"""Earn or Die — orchestrator (the manager / referee / clock).

Spawns 10 OpenCode agents (AgentRouter Astra, LSE-style trading brain),
each in a sealed room with its own session, RNG name and $100 unified
balance (API life + trading capital). Broadcasts every game prompt to all
alive agents IN PARALLEL (one ship, same second), charges each agent its
measured token burn after every turn, runs 30-minute scalping stages with
5-minute heartbeats, and eliminates the lowest balance at each stage end.

Usage:
  python3 orchestrator.py setup [--agents 10] [--balance 100]
  python3 orchestrator.py run-game [--stages 3] [--stage-minutes 30]
                                   [--heartbeat-minutes 5] [--mock]
  python3 orchestrator.py broadcast announcement|forge [--mock]
  python3 orchestrator.py status

Mock mode uses fake agents (no API spend) to dry-run the whole game.
Stdlib only.
"""
import json, os, random, secrets, shutil, subprocess, sys, threading, time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

BASE = os.path.dirname(os.path.abspath(__file__))
ENGINE_DIR = os.path.join(BASE, "engine")
PROMPTS_DIR = os.path.join(BASE, "prompts")
GAME_DIR = os.path.join(BASE, "game")
ROOMS_DIR = os.path.join(GAME_DIR, "rooms")
KEY_FILE = os.path.join(BASE, ".xingchi-key")
KEY_FILE_2 = os.path.join(BASE, ".xingchi-key-2")  # optional 2nd Xingchi account (Jide, 2026-12-10)
ADMIN_FILE = os.path.join(BASE, ".admin-token")
GAME_CONF = os.path.join(GAME_DIR, "game.json")
ENGINE_URL = "http://127.0.0.1:8791"
MODEL = "gpt-6.1-sol"  # Xingchi GPT group, via Codex
# Game metering rates for life burn (USD per 1M tokens). Xingchi quota
# ($600/day check-in) is the real backstop behind these rates.
RATE_IN, RATE_OUT = 0.0, 0.0  # NO API COST (Jide, 2026-12-10): $100 is pure trading capital
TURN_TIMEOUT = 600  # seconds per agent turn
BOARD_URL = "https://eod-live.boostnest.workers.dev"
PUSH_SECRET_FILE = os.path.join(BASE, ".push-secret")
CONTROL = {"announcements": [], "end_stage": False, "end_game": False}
CONTROL_LOCK = threading.Lock()


def control_poller():
    """Poll the board worker for admin commands from Muse/Jide:
    {type: announce, text} -> injected at the top of every agent's next turn
    {type: end_stage}      -> stage ends at the next heartbeat boundary
    {type: end_game}       -> game ends, leader crowned"""
    try:
        secret = open(PUSH_SECRET_FILE).read().strip()
    except OSError:
        log("CONTROL: no push secret file — remote control disabled")
        return
    while True:
        try:
            req = urllib.request.Request(
                BOARD_URL + "/control",
                headers={"x-push-secret": secret,
                         "User-Agent": "eod-orchestrator"})
            with urllib.request.urlopen(req, timeout=20) as r:
                cmds = json.loads(r.read() or b"[]")
            for c in cmds:
                with CONTROL_LOCK:
                    if c.get("type") == "announce" and c.get("text"):
                        CONTROL["announcements"].append(c["text"])
                        log(f"📣 ADMIN ANNOUNCEMENT QUEUED: {c['text'][:120]}")
                    elif c.get("type") == "end_stage":
                        CONTROL["end_stage"] = True
                        log("⏹️ ADMIN: end_stage received")
                    elif c.get("type") == "end_game":
                        CONTROL["end_game"] = True
                        log("⏹️ ADMIN: end_game received")
        except Exception as e:
            log(f"CONTROL poll failed: {e}")
        time.sleep(15)


def take_announcements():
    with CONTROL_LOCK:
        ann = CONTROL["announcements"]
        CONTROL["announcements"] = []
        return ann


def announcement_prefix():
    ann = take_announcements()
    if not ann:
        return ""
    return ("📣 ANNOUNCEMENT FROM THE ARENA MASTER — READ FIRST:\n"
            + "\n".join(ann) + "\n\n---\n\n")

NAME_POOL = [
    "VIPER", "GHOST", "RAZOR", "BLITZ", "NOVA", "SNIPER", "HAVOC", "TURBO",
    "PHANTOM", "ZERO", "COBRA", "FALCON", "JACKAL", "ONYX", "RAVEN", "SABLE",
    "TITAN", "VORTEX", "WOLF", "ZEPHYR", "ORION", "LYNX", "MAGMA", "QUARTZ",
    "ROGUE", "SPECTRE", "TEMPEST", "UMBRA", "VECTOR", "WRAITH", "XENON",
    "YETI", "ZULU", "ATLAS", "BOLT", "CIPHER", "DRIFT", "EMBER", "FLINT",
    "GLITCH", "HYDRA", "IRON", "JADE", "KARMA", "LOTUS", "METEOR", "NOMAD",
]

sys.path.insert(0, PROMPTS_DIR)
import format_prompts  # noqa: E402


def render_tpl(name, values):
    return format_prompts.render(name + ".txt",
                                 {k: str(v) for k, v in values.items()})


# --- small helpers ----------------------------------------------------------

def log(msg):
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    os.makedirs(GAME_DIR, exist_ok=True)
    with open(os.path.join(GAME_DIR, "game.log"), "a") as f:
        f.write(line + "\n")


def http(path, body, admin=False, token=None, timeout=30):
    req = urllib.request.Request(
        ENGINE_URL + path, data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json",
                 **({"X-Admin-Token": open(ADMIN_FILE).read().strip()} if admin else {}),
                 **({"X-Agent-Token": token} if token else {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def engine_alive():
    """Probe the HTTP server (any HTTP response = up). Also returns the
    state dict if the state file exists yet."""
    import urllib.error
    try:
        urllib.request.urlopen(
            urllib.request.Request(ENGINE_URL + "/leaderboard",
                                   data=b"{}", method="POST"), timeout=3)
        up = True
    except urllib.error.HTTPError:
        up = True  # 401/4xx still means the server is answering
    except Exception:
        up = False
    try:
        st = json.load(open(os.path.join(ENGINE_DIR, "state.json")))
    except Exception:
        st = None
    return up, st


def target_note(stage, target1=110.0):
    t = target1 + (stage - 1) * 10.0
    return (f"\\n\\n🎯 ROUND {stage} TARGET: You MUST finish Round {stage} "
            f"with at least ${t:.2f}. The target rises $10 EVERY round "
            f"($110 → $120 → $130 → …). Finish below ${t:.2f} and you "
            f"are ELIMINATED — no exceptions, even if you are not last. "
            f"Hiding flat after a good round WILL kill you next round. "
            f"Keep trading, keep banking profit.")
ENGINE_PID_FILE = os.path.join(BASE, "game", "engine.pid")


def kill_engine():
    """Cross-platform engine stop: PID file first, pkill fallback (POSIX)."""
    try:
        pid = int(open(ENGINE_PID_FILE).read().strip())
        os.kill(pid, 9)
    except Exception:
        pass
    if os.name != "nt":
        subprocess.run(["pkill", "-f", "engine/engine.py"],
                       capture_output=True)
    time.sleep(1)


def start_engine(fresh=False):
    """(Re)start the engine server. fresh=True wipes engine state files."""
    kill_engine()
    if fresh:
        for fn in ("state.json", "agents.json"):
            p = os.path.join(ENGINE_DIR, fn)
            if os.path.exists(p):
                os.remove(p)
    if not os.path.exists(ADMIN_FILE):
        with open(ADMIN_FILE, "w") as f:
            f.write(secrets.token_hex(16))
        os.chmod(ADMIN_FILE, 0o600)
    env = {**os.environ, "EOD_ADMIN_TOKEN": open(ADMIN_FILE).read().strip()}
    try:
        proc = subprocess.Popen(
            [sys.executable, os.path.join(ENGINE_DIR, "engine.py")],
            env=env, stdout=open(os.path.join(GAME_DIR, "engine.log"), "a"),
            stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            start_new_session=True)
    except Exception:
        proc = subprocess.Popen(
            [sys.executable, os.path.join(ENGINE_DIR, "engine.py")],
            env=env, stdout=open(os.path.join(GAME_DIR, "engine.log"), "a"),
            stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
    with open(ENGINE_PID_FILE, "w") as f:
        f.write(str(proc.pid))
    for _ in range(30):
        ok, _ = engine_alive()
        if ok:
            return True
        time.sleep(0.5)
    return False


def load_game():
    return json.load(open(GAME_CONF))


def save_game(g):
    tmp = GAME_CONF + ".tmp"
    json.dump(g, open(tmp, "w"), indent=1)
    os.replace(tmp, GAME_CONF)


def equity_map():
    """Manager-side ranking straight from engine state (agents never see
    this file; they only get the /leaderboard endpoint)."""
    _, st = engine_alive()
    out = {}
    if not st:
        return out
    sys.path.insert(0, ENGINE_DIR)
    import engine as eng
    prices = {}
    for a in st["agents"].values():
        for pos in a.get("positions", []):
            sym = pos["symbol"]
            if sym not in prices:
                try:
                    prices[sym], _stale = eng.get_price(sym)
                except Exception:
                    prices[sym] = None
    for aid, a in st["agents"].items():
        eq = a["cash"]
        for pos in a.get("positions", []):
            p = prices.get(pos["symbol"])
            if p is not None:
                eq += eng.position_pnl(pos, p)
        out[aid] = {"name": a["name"], "cash": a["cash"],
                    "equity": round(eq, 2), "alive": a["alive"]}
    return out


def rankings():
    eq = equity_map()
    alive = sorted((v for v in eq.values() if v["alive"]),
                   key=lambda v: -v["equity"])
    return eq, alive


# --- setup ------------------------------------------------------------------

ROOM_CODEX_CONFIG = """model = "gpt-6.1-sol"
model_provider = "xingchi"
approval_policy = "never"
sandbox_mode = "workspace-write"

[model_providers.xingchi]
name = "Xingchi"
base_url = "https://api.xingchiapi.com/v1"
env_key = "XINGCHI_API_KEY"
wire_api = "responses"

[sandbox_workspace_write]
network_access = true
"""


def setup(n_agents=10, balance=100.0):
    if os.path.exists(GAME_DIR):
        shutil.rmtree(GAME_DIR)
    os.makedirs(ROOMS_DIR)
    if not start_engine(fresh=True):
        log("ENGINE FAILED TO START")
        return False
    rng = random.SystemRandom()
    names_file = os.path.join(BASE, "names.txt")
    if os.path.exists(names_file):
        names = [l.strip() for l in open(names_file) if l.strip()]
        names = names[:n_agents]
        log(f"Roster pinned from names.txt: {', '.join(names)}")
    else:
        names = rng.sample(NAME_POOL, n_agents)
    game = {"created": int(time.time()), "balance": balance, "agents": {}}
    for i, name in enumerate(names, 1):
        aid = f"agent-{i:02d}"
        token = secrets.token_hex(16)
        room = os.path.join(ROOMS_DIR, f"{aid}-{name.lower()}")
        os.makedirs(room)
        shutil.copy(os.path.join(ENGINE_DIR, "trade.py"), room)
        json.dump({"agent_id": aid, "token": token, "engine_url": ENGINE_URL},
                  open(os.path.join(room, "agent_config.json"), "w"), indent=1)
        os.makedirs(os.path.join(room, "codex-home"))
        with open(os.path.join(room, "codex-home", "config.toml"), "w") as f:
            f.write(ROOM_CODEX_CONFIG)
        with open(os.path.join(room, "strategy.md"), "w") as f:
            f.write("# Strategy — not written yet.\n")
        http("/register", {"agent_id": aid, "name": name, "token": token,
                           "start_balance": balance}, admin=True)
        game["agents"][aid] = {"name": name, "number": i, "room": room,
                               "session": None, "alive": True, "turns": 0,
                               "tokens_in": 0, "tokens_out": 0, "burned": 0.0}
        log(f"Contestant #{i}: {name} ({aid}) — ${balance:.2f}")
    # Defending champion: seed champion.md into contestant #1's room
    champ = os.path.join(BASE, "champion.md")
    if os.path.exists(champ) and names:
        room1 = game["agents"]["agent-01"]["room"]
        shutil.copy(champ, os.path.join(room1, "champion_notes.md"))
        log(f"👑 Champion notes seeded for {names[0]}")
    save_game(game)
    log(f"SETUP COMPLETE — {n_agents} agents, ${balance:.2f} each")
    return True


# --- agent turns --------------------------------------------------------------

MOCK_SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "PAXGUSDT"]


def mock_turn(agent, prompt):
    """Fake agent for dry runs: writes a strategy on forge prompts, makes
    one random trade on stage prompts, uses the real trade CLI."""
    room = agent["room"]
    txt = prompt.lower()
    if "build" in txt and "strategy" in txt:
        with open(os.path.join(room, "strategy.md"), "w") as f:
            f.write("# Mock strategy\nScalp momentum on %s, $20 risk, "
                    "tight stops.\n" % random.choice(MOCK_SYMBOLS))
        reply = "Strategy written. Mock plan: momentum scalps, $20 risk."
    elif "start trading" in txt or "heartbeat" in txt or "challenge" in txt:
        sym = random.choice(MOCK_SYMBOLS)
        side = random.choice(["buy", "sell"])
        subprocess.run([sys.executable, "trade.py", side, sym, "20"],
                       cwd=room, capture_output=True, stdin=subprocess.DEVNULL)
        reply = f"Took a mock {side} on {sym} for $20."
    else:
        reply = f"{agent['name']} alive and understands the game."
    return {"text": reply, "session": agent["session"] or "mock-session",
            "tokens_in": random.randint(6000, 12000),
            "tokens_out": random.randint(300, 900), "ok": True}


def live_turn(agent, prompt):
    codex_bin = (shutil.which("codex")
                 or os.path.expanduser("~/.local/bin/codex"))
    env = dict(os.environ)
    env["CODEX_HOME"] = os.path.join(agent["room"], "codex-home")
    # Split the field across Xingchi accounts (Jide, 2026-12-10): use every
    # key file present (.xingchi-key, -2, -3, -4, -5), agents round-robin so
    # 10 keys = 1 agent per pipe, 5 keys = 2 per pipe, 2 keys = 5 per pipe, 1 key = all on one.
    key_files = [KEY_FILE] + [os.path.join(BASE, f".xingchi-key-{i}")
                              for i in range(2, 11)
                              if os.path.exists(os.path.join(BASE, f".xingchi-key-{i}"))]
    key_path = key_files[(agent.get("number", 1) - 1) % len(key_files)]
    try:
        env["XINGCHI_API_KEY"] = open(key_path).read().strip()
    except OSError:
        pass
    base = [codex_bin, "exec"]
    if agent["session"]:
        base += ["resume", agent["session"]]
    cmd = base + ["--json", "--skip-git-repo-check", prompt]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True,
                           cwd=agent["room"], env=env,
                           stdin=subprocess.DEVNULL, timeout=TURN_TIMEOUT)
    except subprocess.TimeoutExpired:
        return {"text": "", "session": agent["session"], "tokens_in": 0,
                "tokens_out": 0, "ok": False, "error": "timeout"}
    tin = tout = 0
    texts, session = [], agent["session"]
    for line in p.stdout.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("type") == "thread.started":
            session = ev.get("thread_id") or session
        item = ev.get("item") or {}
        if (ev.get("type") == "item.completed"
                and item.get("type") == "agent_message"):
            texts.append(item.get("text", ""))
        if ev.get("type") == "turn.completed":
            usage = ev.get("usage") or {}
            tin += usage.get("input_tokens", 0)
            tout += usage.get("output_tokens", 0)
    return {"text": "\n".join(texts).strip(), "session": session,
            "tokens_in": tin, "tokens_out": tout,
            "ok": bool(texts) or p.returncode == 0,
            "error": (p.stderr or "")[-300:] if p.returncode else ""}


def run_turn(game, aid, prompt, mock=False):
    agent = game["agents"][aid]
    res = mock_turn(agent, prompt) if mock else live_turn(agent, prompt)
    agent["session"] = res["session"]
    agent["turns"] += 1
    agent["tokens_in"] += res["tokens_in"]
    agent["tokens_out"] += res["tokens_out"]
    burn = round((res["tokens_in"] * RATE_IN + res["tokens_out"] * RATE_OUT)
                 / 1_000_000, 4)
    agent["burned"] = round(agent["burned"] + burn, 4)
    if burn > 0:
        try:
            r = http("/adjust", {"agent_id": aid, "delta": -burn,
                                 "reason": "api burn turn %d" % agent["turns"]},
                     admin=True)
            if r.get("cash", 1) <= 0:
                agent["alive"] = False
                http("/eliminate", {"agent_id": aid}, admin=True)
                log(f"☠️ {agent['name']} BURNED TO $0 — DEAD (burn ${burn})")
        except Exception as e:
            log(f"adjust failed for {aid}: {e}")
    with open(os.path.join(agent["room"], "TURN_LOG.md"), "a") as f:
        f.write(f"\n## Turn {agent['turns']} — burn ${burn}\n{res['text']}\n")
        if not res['ok']:
            f.write(f"\n⚠️ FAILED error: {str(res.get('error',''))[-500:]}\n")
    log(f"{agent['name']}: turn {agent['turns']} burn ${burn} "
        f"{'OK' if res['ok'] else 'FAILED ' + str(res.get('error', ''))[-300:]}")
    return res


def broadcast(game, template, mock=False, **values):
    """One ship: every alive agent gets the prompt in parallel."""
    alive = [aid for aid, a in game["agents"].items() if a["alive"]]
    log(f"BROADCAST {template} -> {len(alive)} agents (parallel)")

    def one(pair):
        idx, aid = pair
        time.sleep(idx * 8)  # stagger starts: eases Xingchi free-tier queueing
        a = game["agents"][aid]
        vals = {"name": a["name"], "number": a["number"], **values}
        prompt = render_tpl(template, vals)
        return aid, run_turn(game, aid, prompt, mock=mock)

    with ThreadPoolExecutor(max_workers=len(alive) or 1) as ex:
        results = dict(ex.map(one, enumerate(alive)))
    save_game(game)
    return results


# --- game flow ----------------------------------------------------------------

def positions_summary(aid):
    _, st = engine_alive()
    if not st:
        return "no positions"
    a = st["agents"].get(aid, {})
    pos = a.get("positions", [])
    if not pos:
        return "no open positions"
    return "; ".join(f"{p['side']} {p['symbol']} ${p['notional']:.0f} "
                     f"@ {p['entry_price']}" for p in pos)


def run_game(stages=3, stage_minutes=30, heartbeat_minutes=5, mock=False,
             target1=110.0,
             resume=False):
    """Checkpointed game flow. Every completed step is recorded in
    game['cp'] on disk, so if the box dies mid-game, `resume` continues
    exactly where it stopped: same sessions, same ledgers, same stage."""
    threading.Thread(target=control_poller, daemon=True).start()
    game = load_game()
    if not start_engine(fresh=False):
        log("ENGINE NOT RUNNING — run setup first")
        return
    if not resume or "cp" not in game:
        game["cp"] = {"intro": False, "forge": False, "stage": 1, "hb": 0,
                      "stage_open": False, "finished": False}
        game["run"] = {"stages": stages, "stage_minutes": stage_minutes,
                       "heartbeat_minutes": heartbeat_minutes, "mock": mock}
        save_game(game)
    else:
        r = game["run"]
        stages, stage_minutes = r["stages"], r["stage_minutes"]
        heartbeat_minutes, mock = r["heartbeat_minutes"], r["mock"]
        log(f"RESUME from checkpoint: stage {game['cp']['stage']}, "
            f"hb {game['cp']['hb']}, intro={game['cp']['intro']}, "
            f"forge={game['cp']['forge']}")
    cp = game["cp"]
    if cp.get("finished"):
        log("Game already finished — nothing to resume.")
        return
    if not cp["intro"]:
        broadcast(game, "announcement", mock=mock)
        game = load_game(); game["cp"]["intro"] = True; save_game(game)
    if not cp["forge"]:
        broadcast(game, "forge", mock=mock)
        game = load_game(); game["cp"]["forge"] = True; save_game(game)
    hb_per_stage = (max(1, int(stage_minutes // heartbeat_minutes) - 1)
                    if heartbeat_minutes else 0)  # 0 = NO SLEEP continuous (Jide 2026-12-10)
    for stage in range(cp["stage"], stages + 1):
        if CONTROL["end_game"]:
            log("⏹️ Game ended early by admin command — leader crowned")
            break
        game = load_game()
        _, alive_rank = rankings()
        if len(alive_rank) <= 1:
            break
        if not game["cp"].get("stage_open"):
            broadcast(game, "stage_start", mock=mock, stage=stage,
                      minutes=int(stage_minutes), alive_count=len(alive_rank),
                      target_note=target_note(stage, target1))
            game = load_game(); game["cp"]["stage_open"] = True
            save_game(game)
        stage_secs = 2 if mock else stage_minutes * 60
        hb_secs = 1 if mock else heartbeat_minutes * 60
        elapsed = game["cp"]["hb"] * hb_secs
        if not heartbeat_minutes and not mock:
            # NO SLEEP: each agent loops turn-after-turn until stage deadline.
            # Thinking is free + 1 key per agent (Jide 2026-12-10).
            deadline = time.time() + stage_secs
            prefix = announcement_prefix()
            fails = {}
            def agent_loop(pair):
                idx, (aid, a) = pair
                time.sleep(idx * 3)
                first = True
                while time.time() < deadline:
                    if CONTROL["end_stage"] or CONTROL["end_game"]:
                        return
                    g = load_game()
                    if not g["agents"].get(aid, {}).get("alive"):
                        return
                    eq, alive_rank = rankings()
                    rank_of = {v["name"]: i + 1 for i, v in enumerate(alive_rank)}
                    vals = {"stage": stage,
                            "minutes_left": max(0, int((deadline - time.time()) / 60)),
                            "balance": f"{eq.get(aid, {}).get('equity', 0):.2f}",
                            "rank": rank_of.get(a["name"], 0),
                            "target_note": target_note(stage, target1),
                            "positions_summary": positions_summary(aid)}
                    prompt = (prefix if first else "") + render_tpl("heartbeat", vals)
                    first = False
                    res = run_turn(g, aid, prompt, mock=mock)
                    if not res.get("ok"):
                        fails[aid] = fails.get(aid, 0) + 1
                        if fails[aid] >= 3:
                            # wedged session: drop it, next turn starts fresh
                            g2 = load_game()
                            g2["agents"][aid]["session"] = None
                            save_game(g2)
                            fails[aid] = 0
                            log(f"{a['name']}: session reset after repeated FAILED")
                        time.sleep(45)  # backoff, never hammer a dead pipe
                    else:
                        fails[aid] = 0
            game = load_game()
            jobs = [(aid, a) for aid, a in list(game["agents"].items()) if a["alive"]]
            with ThreadPoolExecutor(max_workers=len(jobs) or 1) as ex:
                list(ex.map(agent_loop, enumerate(jobs)))
            if CONTROL["end_stage"]:
                CONTROL["end_stage"] = False
            elapsed = stage_secs
        for hb in range(game["cp"]["hb"], hb_per_stage):
            time.sleep(min(hb_secs, max(0, stage_secs - elapsed)))
            elapsed += hb_secs
            if CONTROL["end_stage"] or CONTROL["end_game"]:
                log("⏹️ Stage ended early by admin command")
                CONTROL["end_stage"] = False
                break
            game = load_game()
            eq, alive_rank = rankings()
            rank_of = {v["name"]: i + 1 for i, v in enumerate(alive_rank)}
            prefix = announcement_prefix()
            jobs = []
            for aid, a in list(game["agents"].items()):
                if not a["alive"]:
                    continue
                vals = {"stage": stage,
                        "minutes_left": max(0, int(stage_minutes - elapsed / 60)),
                        "balance": f"{eq.get(aid, {}).get('equity', 0):.2f}",
                        "rank": rank_of.get(a["name"], 0),
                        "target_note": target_note(stage, target1),
                        "positions_summary": positions_summary(aid)}
                jobs.append((aid, prefix + render_tpl("heartbeat", vals)))
            # PARALLEL heartbeat: all agents wake together (was sequential —
            # a major cause of stage drift, fixed 2026-12-10)
            def hb_one(pair):
                idx, (aid, prompt) = pair
                time.sleep(idx * 3)
                run_turn(game, aid, prompt, mock=mock)
            with ThreadPoolExecutor(max_workers=len(jobs) or 1) as ex:
                list(ex.map(hb_one, enumerate(jobs)))
            game = load_game()
            game["cp"]["hb"] = hb + 1
            save_game(game)
        time.sleep(0 if mock else max(0, stage_secs - elapsed))
        # --- elimination ---
        game = load_game()
        eq, alive_rank = rankings()
        if len(alive_rank) <= 1:
            break
        # Escalating target every round (Jide 2026-12-10): $110/$120/$130…
        # Below target = dead, every round. No hiding flat.
        stage_target = target1 + (stage - 1) * 10.0
        below = [r for r in alive_rank if r["equity"] < stage_target]
        if len(below) == len(alive_rank):
            log(f"☠️ ROUND {stage}: EVERYONE missed the ${stage_target:.0f} "
                f"target — leader takes the crown by default")
            break
        losers = below
        if not losers:
            log(f"✅ ROUND {stage}: ALL hit the ${stage_target:.0f} target "
                f"— no cut, target rises again")
        if not losers:
            game["cp"]["stage"] = stage + 1
            game["cp"]["hb"] = 0
            game["cp"]["stage_open"] = False
            save_game(game)
            continue
        for loser in losers:
            loser_aid = next(aid for aid, v in eq.items()
                             if v["name"] == loser["name"])
            game["agents"][loser_aid]["alive"] = False
            http("/eliminate", {"agent_id": loser_aid}, admin=True)
            log(f"☠️ STAGE {stage} ELIMINATION: {loser['name']} "
                f"(${loser['equity']:.2f}) — DEAD")
        game["cp"]["stage"] = stage + 1
        game["cp"]["hb"] = 0
        game["cp"]["stage_open"] = False
        save_game(game)
        _, alive_rank = rankings()
        rank_of = {v["name"]: i + 1 for i, v in enumerate(alive_rank)}
        for loser in losers:
            for aid, a in game["agents"].items():
                if not a["alive"]:
                    continue
                vals = {"stage": stage, "eliminated_name": loser["name"],
                        "eliminated_balance": f"{loser['equity']:.2f}",
                        "your_rank": rank_of.get(a["name"], 0),
                        "your_balance":
                            f"{eq.get(aid, {}).get('equity', 0):.2f}",
                        "alive_count": len(alive_rank)}
                prompt = render_tpl("elimination", vals)
                run_turn(game, aid, prompt, mock=mock)
        save_game(game)
    # --- winner ---
    game = load_game()
    _, alive_rank = rankings()
    if alive_rank:
        w = alive_rank[0]
        log(f"🏆 WINNER: {w['name']} — ${w['equity']:.2f} "
            f"({len(alive_rank)} survivors)")
        for aid, a in game["agents"].items():
            if a["alive"]:
                prompt = render_tpl("winner", {"winner_name": w["name"],
                               "final_balance": f"{w['equity']:.2f}"})
                run_turn(game, aid, prompt, mock=mock)
    game = load_game()
    game["cp"]["finished"] = True
    save_game(game)



def status():
    game = load_game()
    eq, alive_rank = rankings()
    print(f"{'RANK':<5}{'NAME':<10}{'EQUITY':>9}{'CASH':>9}  STATE")
    for i, v in enumerate(alive_rank, 1):
        print(f"{i:<5}{v['name']:<10}{v['equity']:>9.2f}{v['cash']:>9.2f}  ALIVE")
    for v in eq.values():
        if not v["alive"]:
            print(f"{'-':<5}{v['name']:<10}{v['equity']:>9.2f}{v['cash']:>9.2f}  DEAD")
    for aid, a in game["agents"].items():
        print(f"  {a['name']}: turns={a['turns']} burned=${a['burned']:.2f} "
              f"tokens={a['tokens_in'] + a['tokens_out']}")


def main(argv):
    if not argv:
        print(__doc__)
        return
    cmd = argv[0]
    def opt(name, default):
        return type(default)(argv[argv.index(name) + 1]) if name in argv else default
    if cmd == "setup":
        setup(opt("--agents", 10), opt("--balance", 100.0))
    elif cmd == "run-game":
        run_game(stages=opt("--stages", 3),
                 stage_minutes=opt("--stage-minutes", 30),
                 heartbeat_minutes=opt("--heartbeat-minutes", 5),
                 target1=opt("--target", 110.0),
                 mock="--mock" in argv)
    elif cmd == "resume":
        run_game(resume=True)
    elif cmd == "broadcast":
        game = load_game()
        broadcast(game, argv[1], mock="--mock" in argv)
    elif cmd == "status":
        status()


if __name__ == "__main__":
    main(sys.argv[1:])
