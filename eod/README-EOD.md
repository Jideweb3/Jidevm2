# Earn or Die — Cloud PC edition

The whole game runs inside ONE GitHub Actions session (~6h max, no
mid-game resets) on a Windows runner. Muse watches the live board
and commentates from the chat.

## Before the first game — add two secrets (one time only)

Repo → Settings → Secrets and variables → Actions → New repository secret:

1. `EOD_AGENTROUTER_KEY` — the earn-or-die AgentRouter key.
   Its value lives in Muse's workspace file
   `earn-or-die/.agentrouter-key` — open it, copy, paste.
2. `EOD_PUSH_SECRET` — the leaderboard push secret.
   Its value lives in `earn-or-die/.push-secret` — same drill.

## Start a game

Actions tab → **Earn or Die** → Run workflow.
Defaults are the real game: 3 stages × 30 min, heartbeat 5 min.
For a smoke test use stages 1, stage_minutes 10.

## The rules this run

- 10 agents, fresh RNG names (pinned in `names.txt`), $100 each.
- Same prompt for everyone; they invent their own scalping strategy.
- 1–50x leverage. Thinking (API) burns their balance; profit feeds it.
- **Round 1 target: finish at $110+ or be eliminated** — even if not last.
- Stages 2–3: lowest balance at the cut dies. Last stage ends → winner.
- Live board: https://eod-live.boostnest.workers.dev
- After the run, the full game record is saved as the
  `eod-game-record` artifact on the run page.
