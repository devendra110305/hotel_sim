@'
# Autonomous Hotel Operations Bot

An autonomous Python operations agent that manages a 20-room hotel through a REST API—handling guest check-ins, room suitability constraints, housekeeping, maintenance dispatch, multilingual guest messaging, and mid-day operational notices in real time.

## Architecture

| File | Responsibility |
| :--- | :--- |
| `api_client.py` | Rate-limited REST client (under 5 req/s), exponential retry backoff for transient errors, and full pagination across `/bookings`. |
| `main.py` | Stateful event-driven controller (`HotelBot`) managing live room/booking state, `event_id` deduplication, waiting-guest queues, cleaner/repair scheduling, and policy-driven relocations. |
| `rules.py` | Hybrid decision engine combining Groq LLM structured JSON extraction (`openai/gpt-oss-120b` with multi-model and regex fallback) with strict deterministic safety guardrails. |
| `manual.py` | CLI helper for ad-hoc manual intervention and live status inspection during operations. |

## Key Engineering Highlights

- **Resilience Against Legacy API Quirks:** Fetches all booking pages on sync, deduplicates repeated events by `event_id`, and guards state transitions against out-of-order events (such as `booking.created` arriving after `booking.cancelled`).
- **Constraint-Aware Room Allocation:** Enforces hard constraints (`step_free` on floor 1, no room size downgrades, active mid-day floor restrictions) while parsing free-text comments for floor preferences, quiet rooms, extra guests, and proximity to companions.
- **Collision-Free Housekeeping & Repair Dispatch:** Verifies live room occupancy before dispatching cleaners, prioritizes notice-affected, floor-1, and family rooms, and queues single-technician repairs with safety issues first.
- **Prompt-Injection-Safe Guest Triage:** Wraps untrusted guest messages in delimiters, handles English and multilingual/Hinglish text, enforces a post-generation refund guardrail so the bot never promises refunds or free stays, and escalates strictly on `safety` or `refund` topics.
- **Dynamic Mid-Day Notice Handling:** Parses plain-English operational notices into active policies (room/floor evacuations, urgent cleaning/repairs, conditional floor caps such as lift outages for guests with children) and supports a hot-reloadable `override.json` for live policy overrides without restarting the bot.

## Setup & Usage

### 1. Create and activate a virtual environment

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
```

### 2. Install dependencies

```powershell
pip install -r requirements.txt
```

### 3. Configure environment variables

Create a `.env` file in the project root:

```env
BASE_URL=[https://ai-interview.azzurrohotels.com/api/hotel/v1](https://ai-interview.azzurrohotels.com/api/hotel/v1)
API_KEY=your_hotel_api_key_here
GROQ_API_KEY=your_groq_api_key_here
GROQ_MODEL=openai/gpt-oss-120b
```

*(If `GROQ_API_KEY` is omitted, the bot automatically falls back to deterministic local rules.)*

### 4. Run the bot

```powershell
python main.py
```

The bot waits until a hotel day is active on the server, runs until `22:00` hotel time, and logs all events and decisions to `hotel_run.log`.

### 5. Optional live override

To apply emergency rules mid-run without stopping `main.py`, drop an `override.json` file in the project root:

```json
{
  "block_rooms": [],
  "evacuate_rooms": [],
  "urgent_clean": [],
  "urgent_repair": [],
  "max_floor_for_children": null,
  "max_floor_for_all": null
}
```
