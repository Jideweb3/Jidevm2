"""Earn or Die - paper-trading engine.

Python 3 stdlib only. Library + tiny HTTP server on 127.0.0.1:8791.

State lives in state.json next to this file, guarded by a threading.Lock
and saved atomically (tmp file + os.replace) after every change.
Agent registry lives in agents.json next to this file:
    {agent_id: {"name": ..., "token": ...}}

Auth:
  - Agent endpoints: header X-Agent-Token (token identifies the agent;
    an optional agent_id in the JSON body must match if present).
  - Admin endpoints (/register, /eliminate): header X-Admin-Token, taken
    from env EOD_ADMIN_TOKEN, else from file ../.admin-token.

Prices come from Binance public spot REST (no key). Prices are cached
for 3 seconds; if Binance is unreachable the last cached price is used
and flagged price_stale. Set EOD_PRICE_MODE=stub for offline / tests:
prices then come from the monkeypatchable STUB_PRICES dict and no
network calls are made.
"""

import json
import os
import threading
import time
import urllib.request
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.environ.get("EOD_STATE_FILE", os.path.join(HERE, "state.json"))
AGENTS_FILE = os.environ.get("EOD_AGENTS_FILE", os.path.join(HERE, "agents.json"))

ALLOWED_SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "PAXGUSDT", "XRPUSDT", "DOGEUSDT"]
FEE_RATE = 0  # pilot: no fees. Set a rate here later; applied on close.
PRICE_CACHE_TTL = 10.0
# api.binance.com geo-blocks this box (HTTP 451); the public data mirror
# serves the same market data without restriction.
BINANCE_BASE = "https://data-api.binance.vision"

LOCK = threading.Lock()
STATE = {"agents": {}}          # agent_id -> {name, cash, positions, realised_pnl, alive}
REGISTRY = {}                   # agent_id -> {name, token}

# --- stub price mode (tests / offline) -------------------------------------
STUB_PRICES = {
    "BTCUSDT": 100.0,
    "ETHUSDT": 100.0,
    "SOLUSDT": 100.0,
    "PAXGUSDT": 100.0,
    "XRPUSDT": 100.0,
    "DOGEUSDT": 100.0,
}


def set_stub_price(symbol, price):
    STUB_PRICES[symbol] = float(price)


def price_mode():
    return os.environ.get("EOD_PRICE_MODE", "live").lower()


_price_cache = {}               # symbol -> (price, fetched_at)


# --- persistence ------------------------------------------------------------

def _atomic_write(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def load_state():
    """Load state.json + agents.json into memory (if they exist)."""
    global STATE, REGISTRY
    with LOCK:
        if os.path.exists(STATE_FILE):
            try:
                with open(STATE_FILE) as f:
                    STATE = json.load(f)
                STATE.setdefault("agents", {})
            except (ValueError, OSError):
                STATE = {"agents": {}}
        if os.path.exists(AGENTS_FILE):
            try:
                with open(AGENTS_FILE) as f:
                    REGISTRY = json.load(f)
            except (ValueError, OSError):
                REGISTRY = {}


def _save_locked():
    """Persist STATE and REGISTRY. Caller must hold LOCK."""
    _atomic_write(STATE_FILE, STATE)
    _atomic_write(AGENTS_FILE, REGISTRY)


def reset_state():
    """Clear all state (used by tests). Caller should redirect files first."""
    with LOCK:
        STATE.clear()
        STATE.update({"agents": {}})
        REGISTRY.clear()
        _save_locked()


# --- prices -----------------------------------------------------------------

def get_price(symbol):
    """Return (price: float, stale: bool). Raises RuntimeError if no price."""
    if symbol not in ALLOWED_SYMBOLS:
        raise ValueError("symbol not allowed: %s" % symbol)
    if price_mode() == "stub":
        return float(STUB_PRICES[symbol]), False

    now = time.time()
    cached = _price_cache.get(symbol)
    if cached and now - cached[1] < PRICE_CACHE_TTL:
        return cached[0], False
    try:
        url = "%s/api/v3/ticker/price?symbol=%s" % (BINANCE_BASE, symbol)
        req = urllib.request.Request(url, headers={"User-Agent": "eod-engine"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode())
        price = float(data["price"])
        _price_cache[symbol] = (price, now)
        return price, False
    except Exception:
        if cached:
            return cached[0], True
        raise RuntimeError("price unavailable for %s" % symbol)


def get_klines(symbol, limit=30):
    """Return list of {o,h,l,c} dicts (oldest first). Stub mode: flat candles."""
    if price_mode() == "stub":
        p, _ = get_price(symbol)
        return [{"o": p, "h": p, "l": p, "c": p} for _ in range(limit)]
    url = "%s/api/v3/klines?symbol=%s&interval=1m&limit=%d" % (BINANCE_BASE, symbol, limit)
    req = urllib.request.Request(url, headers={"User-Agent": "eod-engine"})
    with urllib.request.urlopen(req, timeout=5) as resp:
        rows = json.loads(resp.read().decode())
    return [{"o": float(r[1]), "h": float(r[2]), "l": float(r[3]), "c": float(r[4])}
            for r in rows]


# --- PnL helpers --------------------------------------------------------------

def position_pnl(pos, price):
    entry = pos["entry_price"]
    if entry == 0:
        return 0.0
    frac = (price - entry) / entry
    if pos["side"] == "short":
        frac = -frac
    raw = frac * pos["notional"]
    # Liquidation: a position can never lose more than its margin.
    margin = pos.get("margin", pos["notional"])
    return max(raw, -margin)


def _agent_equity_locked(agent):
    """(equity, unrealised_pnl, stale) for an agent. Caller holds LOCK
    (get_price does not need LOCK)."""
    unreal = 0.0
    stale = False
    for pos in agent["positions"]:
        price, st = get_price(pos["symbol"])
        stale = stale or st
        unreal += position_pnl(pos, price)
    return agent["cash"] + unreal, unreal, stale


# --- auth ---------------------------------------------------------------------

def admin_token_expected():
    tok = os.environ.get("EOD_ADMIN_TOKEN")
    if tok:
        return tok.strip()
    path = os.path.join(HERE, "..", ".admin-token")
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def _agent_id_for_token(token):
    if not token:
        return None
    for aid, info in REGISTRY.items():
        if info.get("token") == token:
            return aid
    return None


# --- core operations (each returns (status_code, dict)) ------------------------

def op_register(body):
    agent_id = str(body.get("agent_id", "")).strip()
    name = str(body.get("name", "")).strip()
    token = str(body.get("token", "")).strip()
    if not agent_id or not name or not token:
        return 400, {"error": "agent_id, name and token are required"}
    try:
        start = float(body.get("start_balance", 100))
    except (TypeError, ValueError):
        return 400, {"error": "start_balance must be a number"}
    with LOCK:
        if agent_id in STATE["agents"]:
            return 409, {"error": "agent already exists"}
        REGISTRY[agent_id] = {"name": name, "token": token}
        STATE["agents"][agent_id] = {
            "name": name, "cash": start, "positions": [],
            "realised_pnl": 0.0, "alive": True,
        }
        _save_locked()
    return 200, {"agent_id": agent_id, "name": name, "cash": start, "alive": True}


def _auth_agent(headers, body):
    """Return agent_id or None. If body carries agent_id it must match."""
    aid = _agent_id_for_token(headers.get("X-Agent-Token"))
    if aid is None:
        return None
    body_aid = body.get("agent_id")
    if body_aid is not None and str(body_aid) != aid:
        return None
    if aid not in STATE.get("agents", {}):
        return None
    return aid


def op_balance(agent_id):
    with LOCK:
        agent = STATE["agents"][agent_id]
        equity, unreal, stale = _agent_equity_locked(agent)
        return 200, {
            "agent_id": agent_id, "name": agent["name"], "cash": round(agent["cash"], 4),
            "equity": round(equity, 4), "unrealised_pnl": round(unreal, 4),
            "realised_pnl": round(agent["realised_pnl"], 4),
            "alive": agent["alive"], "price_stale": stale,
        }


def _open_position(agent_id, body, side):
    symbol = str(body.get("symbol", "")).upper().strip()
    if symbol not in ALLOWED_SYMBOLS:
        return 400, {"error": "symbol not allowed: %s" % symbol}
    try:
        usd = float(body.get("usd"))
    except (TypeError, ValueError):
        return 400, {"error": "usd must be a number"}
    if usd <= 0:
        return 400, {"error": "usd must be > 0"}
    try:
        lev = int(float(body.get("leverage", 1)))
    except (TypeError, ValueError):
        return 400, {"error": "leverage must be a number"}
    if lev < 1 or lev > 50:
        return 400, {"error": "leverage must be between 1 and 50"}
    with LOCK:
        agent = STATE["agents"][agent_id]
        if not agent["alive"]:
            return 403, {"error": "agent is eliminated"}
        if any(p["symbol"] == symbol for p in agent["positions"]):
            return 409, {"error": "position already open on %s (close it first)" % symbol}
        if usd > agent["cash"]:
            return 400, {"error": "insufficient cash: have %.2f" % agent["cash"]}
        try:
            price, stale = get_price(symbol)
        except RuntimeError as e:
            return 502, {"error": str(e)}
        # usd is the MARGIN committed from cash; exposure = margin x lev.
        pos = {"symbol": symbol, "side": side, "entry_price": price,
               "notional": usd * lev, "margin": usd, "leverage": lev,
               "opened_at": int(time.time())}
        agent["positions"].append(pos)
        _save_locked()
        return 200, {"opened": pos, "cash": round(agent["cash"], 4), "price_stale": stale}


def op_close(agent_id, body):
    symbol = str(body.get("symbol", "")).upper().strip()
    with LOCK:
        agent = STATE["agents"][agent_id]
        pos = next((p for p in agent["positions"] if p["symbol"] == symbol), None)
        if pos is None:
            return 404, {"error": "no open position on %s" % symbol}
        try:
            price, stale = get_price(symbol)
        except RuntimeError as e:
            return 502, {"error": str(e)}
        pnl = position_pnl(pos, price)
        fee = abs(pos["notional"]) * FEE_RATE
        pnl -= fee
        agent["cash"] += pnl
        agent["realised_pnl"] += pnl
        agent["positions"].remove(pos)
        _save_locked()
        return 200, {"closed": pos, "exit_price": price, "pnl": round(pnl, 4),
                     "fee": round(fee, 4), "cash": round(agent["cash"], 4),
                     "realised_pnl": round(agent["realised_pnl"], 4),
                     "price_stale": stale}


def op_positions(agent_id):
    with LOCK:
        agent = STATE["agents"][agent_id]
        out, stale_any = [], False
        for pos in agent["positions"]:
            price, stale = get_price(pos["symbol"])
            stale_any = stale_any or stale
            pnl = position_pnl(pos, price)
            dist = (price - pos["entry_price"]) / pos["entry_price"] * 100 if pos["entry_price"] else 0.0
            out.append({**pos, "live_price": price, "unrealised_pnl": round(pnl, 4),
                        "distance_pct": round(dist, 3), "price_change_pct": round(dist, 3)})
        return 200, {"agent_id": agent_id, "positions": out, "price_stale": stale_any}


def op_leaderboard(requester_id):
    with LOCK:
        rows = []
        stale_any = False
        for aid, agent in STATE["agents"].items():
            equity, unreal, stale = _agent_equity_locked(agent)
            stale_any = stale_any or stale
            rows.append({"agent_id": aid, "name": agent["name"],
                         "cash": round(agent["cash"], 4), "equity": round(equity, 4),
                         "unrealised_pnl": round(unreal, 4),
                         "realised_pnl": round(agent["realised_pnl"], 4),
                         "alive": agent["alive"]})
        rows.sort(key=lambda r: r["equity"], reverse=True)
        my_rank = None
        for i, row in enumerate(rows, start=1):
            row["rank"] = i
            row["is_me"] = (row["agent_id"] == requester_id)
            if row["is_me"]:
                my_rank = i
        return 200, {"leaderboard": rows, "my_rank": my_rank,
                     "timestamp": int(time.time()), "price_stale": stale_any}


def op_market(body):
    symbol = str(body.get("symbol", "")).upper().strip()
    if symbol not in ALLOWED_SYMBOLS:
        return 400, {"error": "symbol not allowed: %s" % symbol}
    try:
        price, stale = get_price(symbol)
        candles = get_klines(symbol, limit=30)
    except RuntimeError as e:
        return 502, {"error": str(e)}
    except Exception as e:
        # Klines failing shouldn't kill the price answer.
        try:
            price, stale = get_price(symbol)
            candles = []
        except RuntimeError:
            return 502, {"error": str(e)}
    change = 0.0
    if len(candles) >= 2 and candles[0]["o"]:
        change = (candles[-1]["c"] - candles[0]["o"]) / candles[0]["o"] * 100
    return 200, {"symbol": symbol, "price": price, "candles": candles,
                 "change_pct": round(change, 3), "price_stale": stale,
                 "timestamp": int(time.time())}


def op_adjust(body):
    """Admin: adjust an agent's cash by delta (e.g. negative = API life burn).
    Appends a ledger entry so every adjustment is auditable."""
    agent_id = str(body.get("agent_id", "")).strip()
    try:
        delta = float(body.get("delta", 0))
    except (TypeError, ValueError):
        return 400, {"error": "delta must be a number"}
    reason = str(body.get("reason", "adjust"))[:120]
    with LOCK:
        agent = STATE["agents"].get(agent_id)
        if agent is None:
            return 404, {"error": "unknown agent"}
        agent["cash"] = round(agent["cash"] + delta, 4)
        agent.setdefault("ledger", []).append(
            {"t": int(time.time()), "delta": delta, "reason": reason,
             "cash_after": agent["cash"]})
        _save_locked()
        cash = agent["cash"]
    return 200, {"agent_id": agent_id, "delta": delta, "cash": cash}


def op_eliminate(body):
    agent_id = str(body.get("agent_id", "")).strip()
    with LOCK:
        agent = STATE["agents"].get(agent_id)
        if agent is None:
            return 404, {"error": "unknown agent"}
        agent["alive"] = False
        _save_locked()
    return 200, {"agent_id": agent_id, "alive": False}


# --- HTTP server ---------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # quiet
        pass

    def _reply(self, code, payload):
        raw = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode() or "{}") if length else {}
            if not isinstance(body, dict):
                body = {}
        except (ValueError, UnicodeDecodeError):
            return self._reply(400, {"error": "invalid JSON"})

        path = self.path.split("?")[0].rstrip("/") or "/"

        if path in ("/register", "/eliminate", "/adjust"):
            expected = admin_token_expected()
            if expected is None or self.headers.get("X-Admin-Token") != expected:
                return self._reply(401, {"error": "admin auth required"})
            fn = {"/register": op_register, "/eliminate": op_eliminate,
                  "/adjust": op_adjust}[path]
            code, payload = fn(body)
            return self._reply(code, payload)

        agent_id = _auth_agent(self.headers, body)
        if agent_id is None:
            return self._reply(401, {"error": "agent auth required"})

        try:
            if path == "/balance":
                code, payload = op_balance(agent_id)
            elif path == "/buy":
                code, payload = _open_position(agent_id, body, "long")
            elif path == "/sell":
                code, payload = _open_position(agent_id, body, "short")
            elif path == "/close":
                code, payload = op_close(agent_id, body)
            elif path == "/positions":
                code, payload = op_positions(agent_id)
            elif path == "/leaderboard":
                code, payload = op_leaderboard(agent_id)
            elif path == "/market":
                code, payload = op_market(body)
            else:
                code, payload = 404, {"error": "unknown endpoint"}
        except ValueError as e:
            code, payload = 400, {"error": str(e)}
        return self._reply(code, payload)


def make_server(port=8791, host="127.0.0.1"):
    load_state()
    return ThreadingHTTPServer((host, port), Handler)


def serve(port=8791, host="127.0.0.1"):
    httpd = make_server(port, host)
    print("Earn or Die engine on http://%s:%d" % (host, httpd.server_address[1]), flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    serve(int(os.environ.get("EOD_PORT", "8791")))
