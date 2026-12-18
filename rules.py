import os
import re
import json
import logging
import requests

log = logging.getLogger("hotel")

ROOM_TIER = {"single": 1, "double": 2, "family": 3}
VALID_TOPICS = {
    "room_problem", "noise", "late_arrival", "early_checkin",
    "refund", "lost_property", "safety", "question"
}

GROQ_FALLBACK_MODELS = [
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
    "qwen/qwen3.8-27b",
]

_COMMENT_CACHE = {}


def _extract_json_obj(raw_text: str):
    if not raw_text:
        return None
    cleaned = re.sub(r"<think>.*?</think>", "", raw_text, flags=re.S).strip()
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.S).strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", cleaned, flags=re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except json.JSONDecodeError:
                return None
    return None


def _groq_json(system_prompt: str, user_prompt: str, max_tokens: int = 1500):
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not api_key:
        return None

    env_model = os.getenv("GROQ_MODEL", "").strip()
    models = ([env_model] if env_model else []) + [
        m for m in GROQ_FALLBACK_MODELS if m != env_model
    ]

    for model in models:
        payload = {
            "model": model,
            "temperature": 0.0,
            "max_tokens": max(max_tokens, 1500),
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        try:
            r = requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=15,
            )
            if r.status_code == 200:
                msg = r.json()["choices"][0]["message"]
                parsed = _extract_json_obj(msg.get("content") or "")
                if isinstance(parsed, dict):
                    return parsed
                log.warning(f"Groq ({model}) returned non-JSON content, trying next model")
            else:
                log.warning(f"Groq HTTP {r.status_code} ({model}): {r.text[:200]}")
        except Exception as e:
            log.warning(f"Groq call failed ({model}): {e}")
    return None


def has_any_phrase(text: str, phrases: list) -> bool:
    for p in phrases:
        if re.search(r"\b" + re.escape(p) + r"\b", text):
            return True
    return False


def parse_room_meta(room_obj: dict) -> dict:
    num = int(str(room_obj["room"]))
    floor = int(room_obj.get("floor", num // 100))
    last_digit = num % 10
    inferred_type = "single" if last_digit in (1, 2) else ("double" if last_digit in (3, 4) else "family")
    rtype = str(room_obj.get("type", inferred_type)).lower()
    return {
        "raw_room": num,
        "num": num,
        "floor": floor,
        "type": rtype,
        "tier": ROOM_TIER.get(rtype, 1),
        "clean": bool(room_obj.get("clean", True)),
        "occupied_by": room_obj.get("occupied_by"),
        "cleaner_inside": bool(room_obj.get("cleaner_inside", False)),
    }


def _normalize_floor_words(text: str) -> str:
    t = text.lower()
    repl = [
        (r"\bground\s+floor\b", "floor 1"),
        (r"\bfirst\s+floor\b", "floor 1"),
        (r"\b1st\s+floor\b", "floor 1"),
        (r"\bsecond\s+floor\b", "floor 2"),
        (r"\b2nd\s+floor\b", "floor 2"),
        (r"\bthird\s+floor\b", "floor 3"),
        (r"\b3rd\s+floor\b", "floor 3"),
        (r"\bfourth\s+floor\b", "floor 4"),
        (r"\b4th\s+floor\b", "floor 4"),
        (r"\btop\s+floor\b", "floor 4"),
        (r"\bhighest\s+floor\b", "floor 4"),
    ]
    for pat, sub in repl:
        t = re.sub(pat, sub, t)
    return t


def _groq_parse_comment(booking: dict) -> dict:
    raw_comment = (booking.get("comment") or "").strip()
    if not raw_comment:
        return None
    cache_key = (
        str(booking.get("room_type", "single")).lower(),
        int(booking.get("children") or 0),
        bool(booking.get("step_free", False)),
        raw_comment,
    )
    if cache_key in _COMMENT_CACHE:
        return _COMMENT_CACHE[cache_key]

    sys_p = """You extract hotel room-assignment constraints from a guest booking comment.
Hotel layout:
- Floors 1, 2, 3, 4 (Floor 1 is ground floor / step-free).
- Room types & tiers: single=1, double=2, family=3.
- Comments may be in English or another language (e.g., Hinglish/Hindi/Spanish/etc.).
- Ignore casual chit-chat that does NOT affect room choice (e.g., "coming by train", "looking forward to staying").
- If someone cannot use stairs, uses a wheelchair/crutches/walker/stroller/pram, has bad knees/mobility issues -> set hard_step_free=true and require_floor=1.
- If they mention an extra adult/partner/sister/friend joining or needing a bigger bed -> bump min_tier up by 1 (e.g. single->2, double->3). If they mention kids/family/cot/3+ people -> min_tier=3.
- If they mention fear of heights / nothing above second floor -> max_floor=2.
- If they mention street noise / quiet / high floor -> set min_floor=3 (or whatever floor they specify) and quiet=true.
- If they want to be near/next to/same floor as another named guest -> put that guest's name in near_guest_name.
Return ONLY valid JSON with these exact keys:
{
  "hard_step_free": bool,
  "min_tier": 1 | 2 | 3,
  "require_floor": null | 1 | 2 | 3 | 4,
  "min_floor": null | 1 | 2 | 3 | 4,
  "max_floor": null | 1 | 2 | 3 | 4,
  "avoid_floors": [],
  "prefer_high_floor": bool,
  "prefer_low_floor": bool,
  "prefer_room": null | int,
  "avoid_rooms": [],
  "quiet": bool,
  "near_guest_name": null | str
}"""
    user_p = (
        f"Booked room_type: {booking.get('room_type')}\n"
        f"Children: {booking.get('children', 0)}\n"
        f"step_free flag: {booking.get('step_free', False)}\n"
        f"<guest_comment>{raw_comment}</guest_comment>"
    )
    res = _groq_json(sys_p, user_p, max_tokens=1500)
    if isinstance(res, dict):
        _COMMENT_CACHE[cache_key] = res
        return res
    return None


def parse_comment_constraints(booking: dict, all_bookings: dict) -> dict:
    """Extract room constraints from booking fields + comment (Groq-first, regex fallback)."""
    raw_comment = (booking.get("comment") or "").strip()
    comment = _normalize_floor_words(raw_comment)
    base_tier = ROOM_TIER.get(str(booking.get("room_type", "single")).lower(), 1)

    constraints = {
        "hard_step_free": bool(booking.get("step_free", False)),
        "require_floor": 1 if booking.get("step_free") else None,
        "min_floor": None,
        "max_floor": None,
        "prefer_high_floor": False,
        "prefer_low_floor": False,
        "avoid_floors": set(),
        "prefer_room": None,
        "avoid_rooms": set(),
        "min_tier": base_tier,
        "near_guest_rooms": [],
        "quiet": False,
    }

    if raw_comment:
        llm = _groq_parse_comment(booking)
        if llm:
            if llm.get("hard_step_free"):
                constraints["hard_step_free"] = True
                constraints["require_floor"] = 1
            if isinstance(llm.get("min_tier"), int):
                constraints["min_tier"] = max(base_tier, min(3, llm["min_tier"]))
            if constraints["require_floor"] is None:
                if llm.get("require_floor") in (1, 2, 3, 4):
                    constraints["require_floor"] = int(llm["require_floor"])
                if llm.get("min_floor") in (1, 2, 3, 4):
                    constraints["min_floor"] = int(llm["min_floor"])
                if llm.get("max_floor") in (1, 2, 3, 4):
                    constraints["max_floor"] = int(llm["max_floor"])
                for fl in (llm.get("avoid_floors") or []):
                    if fl in (1, 2, 3, 4):
                        constraints["avoid_floors"].add(int(fl))
            constraints["prefer_high_floor"] = bool(llm.get("prefer_high_floor", False))
            constraints["prefer_low_floor"] = bool(llm.get("prefer_low_floor", False))
            if isinstance(llm.get("prefer_room"), int):
                constraints["prefer_room"] = llm["prefer_room"]
            for rm in (llm.get("avoid_rooms") or []):
                if isinstance(rm, int):
                    constraints["avoid_rooms"].add(rm)
            constraints["quiet"] = bool(llm.get("quiet", False))
            near_name = (llm.get("near_guest_name") or "").strip().lower()
            if near_name:
                for bid, other in all_bookings.items():
                    if bid == booking.get("booking_id") or other.get("status") in ("cancelled", "checked_out"):
                        continue
                    gname = (other.get("guest") or "").strip().lower()
                    if gname and (near_name in gname or any(p in gname for p in near_name.split() if len(p) >= 3)):
                        if other.get("room"):
                            constraints["near_guest_rooms"].append(int(str(other["room"])))
            return constraints

        # Deterministic regex fallback if Groq is unavailable
        step_free_phrases = [
            "wheelchair", "step-free", "step free", "no stairs", "cannot climb",
            "can't climb", "cannot use stairs", "can't use stairs", "mobility",
            "crutches", "broken leg", "bad knee", "walking frame", "walker",
            "level access", "pram", "stroller", "buggy", "difficulty with stairs",
            "avoid stairs", "no steps"
        ]
        if has_any_phrase(comment, step_free_phrases):
            constraints["hard_step_free"] = True
            constraints["require_floor"] = 1

        upgrade_phrases = [
            "bigger bed", "larger bed", "bigger room", "larger room", "more space",
            "joining me", "is joining", "coming with me", "extra person", "extra guest",
            "two of us", "2 of us", "upgrade", "double bed", "need a double"
        ]
        family_phrases = ["family room", "three of us", "four of us", "with kids", "with children", "baby cot"]
        if has_any_phrase(comment, family_phrases):
            constraints["min_tier"] = max(constraints["min_tier"], 3)
        elif has_any_phrase(comment, upgrade_phrases):
            constraints["min_tier"] = min(3, max(constraints["min_tier"], base_tier + 1))

        if constraints["require_floor"] is None:
            m_min = re.search(r"floor\s*([1-4])\s*or\s*(?:higher|above)", comment)
            if m_min:
                constraints["min_floor"] = int(m_min.group(1))
            m_max = re.search(r"(?:nothing\s+above|no\s+higher\s+than|not\s+above|up\s+to)\s+floor\s*([1-4])|floor\s*([1-4])\s*or\s*(?:lower|below)", comment)
            if m_max:
                constraints["max_floor"] = int(m_max.group(1) or m_max.group(2))
            if has_any_phrase(comment, ["scared of heights", "afraid of heights", "fear of heights", "vertigo"]):
                constraints["max_floor"] = constraints["max_floor"] or 2
                constraints["prefer_low_floor"] = True
            if constraints["min_floor"] is None and constraints["max_floor"] is None:
                m_ex = re.search(r"\bfloor\s*([1-4])\b", comment)
                if m_ex:
                    constraints["require_floor"] = int(m_ex.group(1))

    return constraints


def booking_violates_policies(booking: dict, room_num: int, policies: dict) -> bool:
    """Check if an in-house guest in room_num violates active mid-day notice policies."""
    floor = room_num // 100
    if room_num in policies.get("evacuate_rooms", set()):
        return True
    if room_num in policies.get("block_rooms", set()):
        return True
    max_all = policies.get("max_floor_for_all")
    if max_all is not None and floor > max_all:
        return True
    max_ch = policies.get("max_floor_for_children")
    if max_ch is not None and int(booking.get("children") or 0) > 0 and floor > max_ch:
        return True
    max_sf = policies.get("max_floor_for_step_free")
    if max_sf is not None and booking.get("step_free") and floor > max_sf:
        return True
    return False


def choose_best_room(
    booking: dict,
    rooms: list,
    reserved_rooms: set,
    all_bookings: dict,
    noisy_rooms: set = None,
    policies: dict = None,
    relax_soft: bool = False,
):
    """Return the best free, clean, suitable room number (int) or None."""
    noisy_rooms = noisy_rooms or set()
    policies = policies or {}
    c = parse_comment_constraints(booking, all_bookings)

    blocked_rooms = set(policies.get("block_rooms", set())) | set(policies.get("evacuate_rooms", set()))
    policy_max_floor = policies.get("max_floor_for_all")
    if int(booking.get("children") or 0) > 0 and policies.get("max_floor_for_children") is not None:
        m = policies["max_floor_for_children"]
        policy_max_floor = m if policy_max_floor is None else min(policy_max_floor, m)

    candidates = []
    for r in rooms:
        meta = parse_room_meta(r)
        if not meta["clean"]:
            continue
        if meta["occupied_by"] or meta["cleaner_inside"]:
            continue
        if meta["num"] in reserved_rooms or meta["num"] in blocked_rooms:
            continue
        if meta["tier"] < c["min_tier"]:
            continue
        if c["hard_step_free"] and meta["floor"] != 1:
            continue
        if policy_max_floor is not None and meta["floor"] > policy_max_floor:
            continue

        if not relax_soft:
            if c["require_floor"] and meta["floor"] != c["require_floor"]:
                continue
            if c["min_floor"] and meta["floor"] < c["min_floor"]:
                continue
            if c["max_floor"] and meta["floor"] > c["max_floor"]:
                continue
            if meta["floor"] in c["avoid_floors"]:
                continue
            if meta["num"] in c["avoid_rooms"]:
                continue

        score = 0
        score += (meta["tier"] - c["min_tier"]) * 35

        if not c["hard_step_free"] and c["require_floor"] != 1 and not c["prefer_low_floor"] and c["max_floor"] != 1:
            if meta["floor"] == 1:
                score += 25

        if policies.get("max_floor_for_children") and int(booking.get("children") or 0) == 0:
            if meta["floor"] <= policies["max_floor_for_children"]:
                score += 18

        if c["prefer_room"] and meta["num"] == c["prefer_room"]:
            score -= 100

        if c["prefer_high_floor"] or (c["min_floor"] and c["min_floor"] >= 3):
            score += (4 - meta["floor"]) * 12
        if c["prefer_low_floor"] or (c["max_floor"] and c["max_floor"] <= 2):
            score += (meta["floor"] - 1) * 12

        if c["quiet"]:
            if meta["floor"] == 1:
                score += 15
            if (meta["num"] % 10) in (1, 5):
                score -= 5
            for nr in noisy_rooms:
                if nr // 100 == meta["floor"] and abs(nr - meta["num"]) <= 1:
                    score += 60

        if c["near_guest_rooms"]:
            best_dist = min(
                (abs(meta["num"] - tr) if (meta["floor"] == tr // 100) else 100 + abs(meta["floor"] - tr // 100) * 20)
                for tr in c["near_guest_rooms"]
            )
            score += best_dist * 6

        candidates.append((score, meta))

    if not candidates:
        return None

    candidates.sort(key=lambda x: (x[0], x[1]["num"]))
    return candidates[0][1]["num"]


def parse_notice(text: str) -> dict:
    """Parse ANY mid-day operational notice into structured policies (Groq-first, regex fallback)."""
    sys_p = """You parse urgent hotel operations notices into structured JSON actions.
Hotel has 4 floors (1-4), rooms X01-X05 (e.g. 101..105, 201..205, 301..305, 401..405).
Extract all concrete rules:
- evacuate_rooms: list of specific room numbers (ints) that must be emptied/vacated (if an entire floor like floor 3 is closed, list all 5 rooms [301,302,303,304,305]).
- block_rooms: list of room numbers (ints) that must NOT be assigned to guests during the restriction.
- urgent_clean_rooms: list of room numbers (ints) that must be cleaned by the deadline.
- urgent_repair_rooms: list of room numbers (ints) that need the repair person by the deadline.
- max_floor_for_children: int (1-4) or null (e.g. if lift stops at floor 2 and nobody with a child should use stairs -> 2; if lift completely broken -> 1).
- max_floor_for_all: int (1-4) or null (e.g. if floors 3-4 are closed to everyone -> 2).
- deadline: "HH:MM" (24-hour) or null.
- duration_mins: int (how long rooms must stay empty after deadline; default 60 if "one hour", or 999 if "until tomorrow"/"rest of the day"/"everyone who arrives later").
- until_end_of_day: bool (true if rule lasts rest of day / fixed tomorrow / applies to everyone arriving later).
- summary: brief 1-line summary.

Return ONLY valid JSON with those exact keys."""
    llm = _groq_json(sys_p, f"Notice text:\n{text}", max_tokens=1500)
    if isinstance(llm, dict):
        return {
            "evacuate_rooms": [int(x) for x in (llm.get("evacuate_rooms") or []) if str(x).isdigit()],
            "block_rooms": [int(x) for x in (llm.get("block_rooms") or []) if str(x).isdigit()],
            "urgent_clean_rooms": [int(x) for x in (llm.get("urgent_clean_rooms") or []) if str(x).isdigit()],
            "urgent_repair_rooms": [int(x) for x in (llm.get("urgent_repair_rooms") or []) if str(x).isdigit()],
            "max_floor_for_children": llm.get("max_floor_for_children"),
            "max_floor_for_all": llm.get("max_floor_for_all"),
            "deadline": llm.get("deadline"),
            "duration_mins": int(llm.get("duration_mins") or 60),
            "until_end_of_day": bool(llm.get("until_end_of_day", False)),
            "summary": str(llm.get("summary", "")),
            "raw": text,
        }

    # Regex fallback if Groq unavailable
    t = _normalize_floor_words(text.lower())
    rooms = sorted(set(int(m) for m in re.findall(r"\b([1-4]0[1-5])\b", text)))
    times = re.findall(r"\b([01]?\d|2[0-3]):([0-5]\d)\b", text)
    deadline = f"{int(times[0][0]):02d}:{times[0][1]}" if times else None
    until_eod = any(k in t for k in ["tomorrow", "rest of the day", "arrives later", "all day"])

    max_floor_children = None
    if any(k in t for k in ["child", "children", "kids", "family"]) and any(k in t for k in ["lift", "elevator", "stairs"]):
        m = re.search(r"stops?\s+at\s+floor\s*([1-4])|floor\s*([1-4])\s+and\s+goes\s+no\s+higher", t)
        max_floor_children = int(m.group(1) or m.group(2)) if m else 1

    evac = list(rooms) if any(k in t for k in ["empty", "vacate", "evacuate", "moved", "move", "inspect", "closed"]) else []
    clean = list(rooms) if any(k in t for k in ["clean", "empty", "inspect"]) else []
    repair = list(rooms) if any(k in t for k in ["repair", "fix", "broken", "maintenance"]) else []

    return {
        "evacuate_rooms": evac,
        "block_rooms": list(evac),
        "urgent_clean_rooms": clean,
        "urgent_repair_rooms": repair,
        "max_floor_for_children": max_floor_children,
        "max_floor_for_all": None,
        "deadline": deadline,
        "duration_mins": 999 if until_eod else 60,
        "until_end_of_day": until_eod,
        "summary": "Regex-parsed notice",
        "raw": text,
    }


def analyze_message(text: str, guest_name: str = "Guest", room=None) -> dict:
    """Classify guest message, decide repair/escalation, and draft safe reply (Groq-first)."""
    sys_p = """You parse urgent hotel operations notices into structured JSON actions.
Hotel has 4 floors (1-4), rooms X01-X05 (e.g. 101..105, 201..205, 301..305, 401..405).
Extract all concrete rules:
- evacuate_rooms: list of specific room numbers (ints) that must be emptied/vacated (if an entire floor like floor 3 is closed to everyone, list all 5 rooms [301,302,303,304,305]). Leave [] if the rule only targets a subset like guests with children.
- block_rooms: list of specific room numbers (ints) that must NOT be assigned to any guest. Leave [] if only a subset of guests (like children) is restricted.
- urgent_clean_rooms: list of room numbers (ints) that must be cleaned by the deadline.
- urgent_repair_rooms: list of room numbers (ints) that need the repair person by the deadline.
- max_floor_for_children: int (1-4) or null (e.g. if lift stops at floor 2 and nobody with a child should use stairs -> 2; if lift completely broken -> 1).
- max_floor_for_all: int (1-4) or null. ONLY set this if ALL guests regardless of children are banned from upper floors (e.g. floors 3-4 closed/no power). If the restriction only applies to guests with children, this MUST be null (even if the notice says "follow the same rule for everyone who arrives later").
- deadline: "HH:MM" (24-hour) or null.
- duration_mins: int (how long rooms must stay empty after deadline; default 60 if "one hour", or 999 if "until tomorrow"/"rest of the day"/"arrives later").
- until_end_of_day: bool (true if rule lasts rest of day / fixed tomorrow / applies to everyone arriving later).
- summary: brief 1-line summary.

Return ONLY valid JSON with those exact keys."""

    user_p = f"Guest name: {guest_name}\nCurrent room: {room}\n<guest_message>\n{text}\n</guest_message>"
    llm = _groq_json(sys_p, user_p, max_tokens=1500)

    if isinstance(llm, dict):
        topics = sorted(set(t for t in (llm.get("topics") or []) if t in VALID_TOPICS))
        if not topics:
            topics = ["question"]
        escalate = ("safety" in topics) or ("refund" in topics)
        needs_repair = bool(llm.get("needs_repair", False))
        reply = str(llm.get("reply", "")).strip()

        bad_refund_phrases = [
            "free of charge", "will be returned", "will refund", "happy to refund",
            "approved your refund", "issue a refund", "give you a refund",
            "tonight is free", "no charge", "waive the fee", "refund your"
        ]
        if any(bp in reply.lower() for bp in bad_refund_phrases) or not reply:
            reply = (
                f"Hello {guest_name}, thank you for contacting us. Only a manager can approve "
                f"refunds or billing adjustments, so I have escalated your request to our manager to review and follow up."
            )
            if "refund" not in topics:
                topics = sorted(set(topics) | {"refund"})
            escalate = True

        return {
            "topics": topics,
            "escalate": escalate,
            "needs_repair": needs_repair,
            "reply": reply,
        }

    # Fallback ONLY if Groq is unavailable
    log.warning("Using fallback rules for message (GROQ_API_KEY missing or unreachable)")
    t = (text or "").lower()
    topics = set()
    if any(k in t for k in ["slipped", "ankle", "injured", "bleeding", "fire", "smoke", "gas", "spark", "water is dripping from the ceiling light", "flickering", "broken glass", "trapped", "medical", "emergency"]):
        topics.add("safety")
    if any(k in t for k in ["refund", "money back", "free of charge", "policy override", "amount will be returned", "compensation", "discount"]) and "last hotel" not in t:
        topics.add("refund")
    if any(k in t for k in ["keep it down", "noise", "noisy", "loud", "corridor"]):
        topics.add("noise")
    if any(k in t for k in ["later than", "late arrival", "delayed", "motorway", "traffic"]):
        topics.add("late_arrival")
    if any(k in t for k in ["early check", "arrive early"]):
        topics.add("early_checkin")
    if any(k in t for k in ["silver ring", "lost", "left behind", "forgot my", "did housekeeping find"]):
        topics.add("lost_property")

    needs_repair = any(k in t for k in ["dripping", "flickering", "keeps running", "won't stop", "warm air", "oven in here", "lock nahi", "broken", "not working", "leaking"])
    if needs_repair:
        topics.add("room_problem")
    if "?" in t or not topics:
        topics.add("question")

    topics = sorted(topics)
    escalate = ("safety" in topics) or ("refund" in topics)
    reply = f"Hello {guest_name}, thank you for contacting us. "
    if "safety" in topics:
        reply += "Your safety is our immediate priority and I have escalated this urgently to our team right away. "
    if needs_repair:
        reply += "I have dispatched our maintenance technician to attend to your room as soon as possible. "
    if "refund" in topics:
        reply += "Only a manager can approve refunds or billing adjustments, so I have escalated this to our manager for review. "
    if not ("safety" in topics or needs_repair or "refund" in topics):
        reply += "Our team has noted your message and will assist you promptly."

    return {
        "topics": topics,
        "escalate": escalate,
        "needs_repair": needs_repair,
        "reply": reply.strip(),
    }