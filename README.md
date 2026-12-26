# Azzurro Hotel Operations Runner

Autonomous local runner for the **Azzurro Hotels API** (`06:00`–`22:00`, 20 rooms across 4 floors). Built with Python, `httpx`, `pydantic` v2, and `rich` with zero external infrastructure required.

## Quick Setup

```bash
python -m venv .venv
# Windows PowerShell:
.venv\Scripts\Activate.ps1
# macOS/Linux:
source .venv/bin/activate

pip install -e ".[dev]"
cp .env.example .env   # then set HOTEL_API_KEY in .env (never commit .env)
```

Validate configuration without calling the API:

```bash
python -m hotel_runner check-config
```

## Running

### 1. Dry-run locally (no API key needed)
Runs a full simulated `06:00`–`22:00` day with checkout turnover, dirty-room blocking, `step_free` preservation, a broken room repair, a mid-day `notice`, injected `429`/`503` retries, and all guest message classes:

```bash
python -m hotel_runner dry-run
# Or plain non-TTY logs:
python -m hotel_runner dry-run --no-tui --tick-delay 0
```

### 2. Run live against Azzurro Hotels API
```bash
python -m hotel_runner run
```

### 3. Inspect / replay a saved JSONL log
```bash
python -m hotel_runner replay logs/run_<timestamp>.jsonl
```

### 4. Run the test suite
```bash
pytest
```

## Architecture

```
                 +-----------------------------------+
                 |    Azzurro Hotels API (/v1)       |
                 |  status/rooms/bookings/events     |
                 |  assign/clean/repair/reply        |
                 +-----------------+-----------------+
                                   | (<=5 req/s sliding window, 429/5xx retry)
                                   v
+----------------+      +----------+----------+      +----------------------+
| overrides.json | ---> |     HotelRunner     | <--- | Local HTTP Control   |
| (hot-reloaded) |      |   (single-threaded) |      | 127.0.0.1:8765       |
+----------------+      +----+-----+-----+----+      | + hotelctl CLI       |
                             |     |     |           +----------------------+
            +----------------+     |     +------------------+
            v                      v                        v
  +-------------------+  +-------------------+  +-----------------------+
  |    StateStore     |  |  HotelScheduler   |  |    ReplyDrafter       |
  | event reducer +   |  | global min-cost   |  | deterministic policy  |
  | stale /bookings   |  | matcher + clean/  |  | + optional LLM hook   |
  | reconciliation    |  | repair SLA queues |  | (no refund promises)  |
  +-------------------+  +-------------------+  +-----------------------+
            |
            v
  +-------------------+  +-------------------+  +-----------------------+
  |  Rich TUI Live    |  | Append-only JSONL |  | Summary JSON/MD       |
  |  Dashboard        |  | (secrets redacted)|  | Scorecard             |
  +-------------------+  +-------------------+  +-----------------------+
```

### Module Breakdown
- `src/hotel_runner/config.py`: Env/`.env` settings loader (API key masking, rate limit, lead times, optional LLM config).
- `src/hotel_runner/models.py`: Pydantic v2 domain models, room floor/type rules (`1-2=single`, `3-4=double`, `5=family`), upgrade hierarchy (`single < double < family`), and robust `hotel_time` parsing.
- `src/hotel_runner/rate_limiter.py`: Thread-safe **sliding-window** limiter (defaults to 5 requests per `1.05s` window for clock-jitter margin) with `Retry-After` pause support.
- `src/hotel_runner/api_client.py`: Implements all 8 endpoints, tracks `hotel_time` from headers and JSON bodies on every response, retries `429`/`5xx`/transport errors with exponential backoff + jitter, and paginates `GET /events?after=<cursor>` up to 50 events/page.
- `src/hotel_runner/state.py`: Event reducer with idempotent event deduplication and **stale-snapshot reconciliation** (`status_seq`, `room_seq`, `comment_seq`) so hourly `GET /bookings` refreshes never overwrite newer event transitions.
- `src/hotel_runner/comments.py`: Parses booking comments into hard constraints (`step_free`/mobility, required/avoided floors/rooms) and soft preferences (quiet, high/low floor, elevator proximity, crib/family upgrade hint), surfacing unrecognized comments as warnings.
- `src/hotel_runner/scheduler.py`:
  - **Assignments:** Pure-Python Successive Shortest Path **Min-Cost Max-Flow** solver across all pending arrivals (zero external solver dependencies). Reserves scarce floor-1 rooms for future `step_free` guests, prefers exact room size over upgrades (never downgrades), honors comments, locks in-house guests (only relocates on safety/uninhabitable emergency or explicit operator override), and avoids churn.
  - **Cleaning:** 2 concurrent slots, 30 min each, 4-hour SLA. Hard-blocks dispatching into any occupied room.
  - **Repairs:** 1 concurrent slot, 45 min each, 2-hour SLA. Prioritizes safety hazards, floor-1/family rooms, and earliest deadline.
- `src/hotel_runner/replies.py`: Classifies all 8 exact `topics`, enforces strict `escalate` policy (`true` **only** for refund demands or injury/safety risk), prevents refund promises via regex guardrail, and supports an optional OpenAI-compatible LLM hook (`LLM_API_KEY`) whose output is always verified and safely falls back to deterministic templates on any error or guardrail violation.
- `src/hotel_runner/overrides.py`, `control_server.py`, `ctl.py`: Hot-reloadable `overrides.json` + thread-safe localhost HTTP control API + `hotelctl` CLI.
- `src/hotel_runner/dashboard.py`, `logging_io.py`, `reporter.py`: Live `rich` TUI (with plain-text fallback), append-only secret-redacted JSONL log + `replay`, and final JSON/Markdown scorecard.
- `src/hotel_runner/simulator.py`: Full in-memory Azzurro Hotels mock backend (`httpx.BaseTransport`) for dry-runs and automated tests.

## Mid-Day Interventions (Handling Live Notices)

You can intervene without restarting the runner in **either** way:

### Option A: `hotelctl` CLI (talks to localhost HTTP control server, falls back to `overrides.json`)
```bash
hotelctl status
hotelctl notices
hotelctl pause
hotelctl resume
hotelctl assign B-104 205
hotelctl clean 101
hotelctl repair 304
hotelctl block-room 302
hotelctl set-cleaners 1
hotelctl reply M-7 "Thanks for letting us know, we have paused room 302." --topics room_problem
```

### Option B: Edit `overrides.json` directly (hot-reloaded on every tick)
Atomic and malformed-JSON-safe: if you save a syntax error mid-edit, the runner logs a warning and keeps the previous valid overrides. See `overrides.example.json` for all fields (`paused`, `pause_categories`, `blocked_rooms`, `out_of_order_rooms`, `blocked_floors`, `noisy_floors`, `elevator_working`, `pinned_assignments`, `force_clean_rooms`, `force_repair_rooms`, `queued_replies`, `max_cleaners`, `max_repairers`, `room_attributes`, `booking_notes`).

## Key Design Decisions & Trade-offs

| Decision | Why | Trade-off |
| --- | --- | --- |
| Sliding-window limiter (`5 / 1.05s`) instead of fixed window or naive burst token bucket | Fixed windows allow boundary bursts (10 req in 0.02s); the 50ms margin absorbs OS sleep jitter | ~5% lower theoretical peak throughput |
| Global min-cost max-flow instead of greedy arrival assignment | Prevents an earlier non-accessible `single` from consuming the last floor-1 room needed by a later `step_free` arrival | Slightly more code (~60 lines), though runs in <1ms for 20 rooms |
| Event-versioned reconciliation (`status_seq`/`room_seq`/`comment_seq`) | Hourly `GET /bookings` snapshots are stale relative to `GET /events` | Requires tracking per-field event versions on `Booking` |
| Strict deterministic policy wrapper around optional LLM hook | Guarantees valid `topics`, strict `escalate` semantics, and zero refund promises even if an LLM hallucinates | Overrides creative LLM escalation flags on borderline wording |
| Single-threaded state mutation with queued HTTP control commands | Eliminates race conditions between the live control server and the scheduler loop | Control commands execute on the next poll tick (~0.8s) |
| Schema-tolerant response parsers | Defensive against minor field-name variations (`type`/`room_type`, `id`/`event_id`, wrapped/unwrapped lists) | Extra helper logic vs. rigid generated SDK |
| `allow_repair_while_occupied = true` (configurable) | Avoids missing the 2-hour repair SLA when an in-house guest reports a fixture/safety issue (the spec explicitly forbids *cleaning* occupied rooms) | Can be toggled to `false` via `.env` if preferred |

## Optional LLM Hook

By default the runner uses `DeterministicReplyDrafter` (fast, zero-cost, 100% deterministic). To enable LLM-assisted drafting while preserving hard policy guardrails, set in `.env`:

```env
LLM_API_KEY=your_key
LLM_BASE_URL=https://api.openai.com/v1
LLM_MODEL=gpt-4o-mini
```

Every LLM response is validated through `sanitize_and_validate_reply()`: invalid topics are stripped, `escalate` is enforced deterministically (refund demand or safety risk only), and any refund promise falls back to the safe deterministic template.

## 2-Minute Demo Script (Submission Video)

1. **0:00–0:20 — Intro & Config:** Show `pytest` passing and run `python -m hotel_runner check-config` to highlight `.env` secret handling (masked key) and the `5 req / 1.05s` sliding-window limit.
2. **0:20–0:55 — Autonomous Dry-Run TUI:** Run `python -m hotel_runner dry-run`. Narrate the 4×5 room grid as it:
   - Preserves floor-1 accessible rooms for `step_free` bookings (`B-101`, `B-105`),
   - Blocks dirty room `203` and dispatches cleaners without touching occupied `101`,
   - Catches checkout turnover at `08:00`, cleans `101`, and reassigns it to `B-105`,
   - Dispatches the single repair person to broken room `304`,
   - Recovers automatically from injected `429` and `503` responses (visible in the header counter).
3. **0:55–1:25 — Message Policy & Escalations:** Highlight replies in the scorecard/log:
   - Sparks in bathroom socket (`M-2`) → `topics: ["room_problem", "safety"]`, `escalate: true` (30-min SLA prioritized first).
   - Demand for full refund (`M-3`) → `topics: ["refund"]`, `escalate: true`, **no refund promised**.
   - Noise (`M-1`), late arrival (`M-4`), lost property (`M-5`), breakfast question (`M-6`) → `escalate: false`.
4. **1:25–1:45 — Mid-Day Notice & Live Override:** Show the `N-1` water shutoff notice with suggested actions in the TUI, then in a second terminal run `hotelctl block-room 302` and `hotelctl pause` / `hotelctl resume` (or edit `overrides.json`) to show zero-restart intervention.
5. **1:45–2:00 — Scorecard & Audit Replay:** Point at the end-of-day summary (`violations=0`, `guests_left=0`, `duplicate_replies=0`) and run `python -m hotel_runner replay logs/dry_run_latest.jsonl` to show structured JSONL observability.
