# Autonomous Hotel Operations Bot

An autonomous Python operations agent that manages a 20-room hotel through a REST API—handling guest check-ins, room suitability constraints, housekeeping, maintenance dispatch, multilingual guest messaging, and mid-day operational notices in real time.

## Architecture

| File | Responsibility |
| :--- | :--- |
| `api_client.py` | Rate-limited REST client (< 5 req/s), exponential retry backoff for transient errors, and full pagination across `/bookings`. |
| `main.py` | Stateful event-driven controller (`HotelBot`) managing live room/booking state, event deduplication, waiting-guest queues, cleaner/repair scheduling, and policy-driven relocations. |
| `rules.py` | Hybrid decision engine combining Groq LLM structured JSON extraction (`openai/gpt-oss-120b` with multi-model & regex fallback) and strict deterministic safety guardrails. |

## Key Engineering Highlights

- **Resilience Against Legacy API Quirks:** Fetches all booking pages on sync, deduplicates repeated events by `event_id`, and guards state transitions against out-of-order events (e.g., `booking.created` arriving after `booking.cancelled`).
- **Constraint-Aware Room Allocation:** Enforces hard constraints (`step_free` on floor 1, never downgrading room size, respecting active mid-day floor restrictions) while parsing free-text comments for floor preferences, quiet rooms, extra guests, and proximity to companions.
- **Collision-Free Housekeeping & Repair Dispatch:** Verifies live room occupancy right before sending cleaners, prioritizes notice-affected and floor-1/family rooms, and orders single-technician repairs with safety issues first.
- **Prompt-Injection-Safe Guest Triage:** Wraps untrusted guest text in delimiters, supports English and multilingual/Hinglish messages, applies a post-generation refund guardrail so the bot never promises money back, and escalates strictly on `safety` or `refund` topics.
- **Dynamic Mid-Day Notice Handling:** Parses plain-English operational notices into active policies (room/floor evacuations, urgent cleaning/repairs, conditional floor caps such as lift outages for guests with children) and supports a hot-reloadable `override.json` for manual live intervention without restarting the bot.

## Setup & Usage

1. **Create and activate a virtual environment:**
   ```bash
   python -m venv .venv
   # Windows PowerShell
   .venv\Scripts\Activate.ps1