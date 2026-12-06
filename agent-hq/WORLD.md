# Agent HQ — World, builders and the two chats

## The two chat bubbles
- **Your chat** (left bubble): you ↔ the agents, as before.
- **Between the agents** (right bubble, purple icon): everything agents say *to each other* (dispatch hand-offs, build proposals, thanks).
  Chatbox style: one colour per agent, messages alternate left/right when the speaker changes, "A → B" labels, time stamps, unread badge.
  History is kept in `.hq_chatter.json` (last 120) and sent on connect (`init.chatter`); live via WS `{type:"chatter"}`; `GET /api/chatter`.

## What agents build (persistent, seasonal)
State: `.hq_world.json` (island level, items, desk extras, log, daily AI counter). Every construction is announced in the agents' chat, the author walks to the spot, the object "pops" in.
- **Items** (per season, catalogue in `server.py: BUILD_CATALOG`):
  winter snowman/pine/gift/xtree/bench/campfire/lamp · autumn atree/pumpkin/hay/lamp/bench/campfire/leafpile/fence ·
  summer palm/umbrella/castle/board/bench/towel/lamp · spring ctree/shroom/flower/flowerbed/bench/lamp/fence.
  Zones: `plaza`, `edge`, `desk:<agent>`. Positions are resolved deterministically on the client from a seed, avoiding desks, Santa, tree, other objects.
- **Desk extras** (`DESK_DECOS`): plant, mug, lamp, books, flag, garland (string lights), cactus, rug (ground rug in the agent's colour).
- **Island growth**: level 0..3 → 10×10 up to 16×16 (`N = 10 + 2*level`); agents/scale adapt automatically.

## Cost rules (tokens)
- Ideas come ONLY from the local **Ollama** model (free) with a tiny JSON prompt (≈40 tokens out), capped by `ai_calls_per_day`.
  Over the cap, or without Ollama: random choice, **zero cost**. Claude / Codex / Agy are **never** used to build.
- Builds only when agents are idle (`only_when_quiet`) and someone is watching the page (`watchers_only`).

## Parameters (`.hq_world_settings.json`, edit in the **World** panel or `POST /api/world/settings`)
| key | default | meaning |
|---|---|---|
| enabled | true | agents build on their own |
| interval_min_s / interval_max_s | 420 / 1200 | random wait between builds (7–20 min) |
| ai_calls_per_day | 12 | local-model idea calls per day (then random) |
| builders | ["ollama","kilo"] | who "executes" in the story (cheap agents only) |
| only_when_quiet | true | no building while someone works on a task |
| watchers_only | false | true = build only while the page is open; false = they build and chat 24/7 on the server |
| max_island_level | 3 | island growth cap (0–5) |
| max_items_per_season | 18 | objects per season |
| max_desk_decos | 3 | extras per desk (+ the rug) |
| island_growth_chance | 0.12 | weight of "grow the island" (needs ≥4+4·level items first) |
| desk_chance | 0.30 | weight of "decorate a desk" |

## API
`GET /api/world` · `POST /api/world/settings {…}` · `POST /api/world/build {agent?, season?}` · `POST /api/world/reset` · WS `{type:"world", world, event}`.

## History (change log)
Button **History** in the top bar. Every change is saved with *what*, *when* (date + time) and *who* (the agent, plus the helper if any, or you):
world builds / island growth / desk extras / world reset · finished (or failed) tasks with the agent's summary · setting changes (old → new) · memories added.
Stored in `.hq_changelog.json` (last 1500), live updates via WS `{type:"changelog"}`, `GET /api/changelog?kind=world|task|settings|memory&limit=N`. Filter chips and day groups in the panel.
