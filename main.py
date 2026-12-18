import os
import sys
import json
import time
import logging
from dotenv import load_dotenv

from api_client import HotelAPIClient
from rules import (
    parse_room_meta,
    choose_best_room,
    analyze_message,
    parse_notice,
    booking_violates_policies,
)

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler("hotel_run.log", encoding="utf-8"),
    ],
)
log = logging.getLogger("hotel")


def parse_hm(tstr: str) -> int:
    if not tstr or ":" not in str(tstr):
        return 0
    s = str(tstr).strip().lower()
    is_pm = "pm" in s
    is_am = "am" in s
    s = s.replace("pm", "").replace("am", "").strip()
    h, m = s.split(":")[:2]
    h, m = int(h), int(m)
    if is_pm and h < 12:
        h += 12
    if is_am and h == 12:
        h = 0
    return h * 60 + m


class HotelBot:
    def __init__(self, client: HotelAPIClient):
        self.client = client
        self.hotel_time = "06:00"
        self.after = 0

        self.rooms = {}
        self.bookings = {}
        self.seen_events = set()
        self.cancelled_ids = set()
        self.checked_out_ids = set()
        self.waiting_guests = {}

        self.dirty_since = {}
        self.cleaning_active = set()
        self.repair_queue = []
        self.repair_active = None

        self.replied_msgs = set()
        self.noisy_rooms = set()

        # Active mid-day notice policies
        self.blocked_rooms = {}        # room_num -> unblock_time_mins
        self.evacuate_rooms = set()    # rooms needing immediate evacuation
        self.urgent_clean_rooms = set()
        self.max_floor_for_children = None
        self.max_floor_for_all = None
        self.policy_until_mins = 9999

        self.samples = {}

    def _save_sample(self, name: str, data):
        if name not in self.samples and data is not None:
            self.samples[name] = data
            with open("debug_samples.json", "w", encoding="utf-8") as f:
                json.dump(self.samples, f, indent=2)

    def _active_policies(self) -> dict:
        now_m = parse_hm(self.hotel_time)
        expired = [r for r, until in self.blocked_rooms.items() if now_m >= until]
        for r in expired:
            log.info(f"Notice hold expired for room {r} at {self.hotel_time}")
            self.blocked_rooms.pop(r, None)

        if now_m >= self.policy_until_mins:
            self.max_floor_for_children = None
            self.max_floor_for_all = None

        return {
            "block_rooms": set(self.blocked_rooms.keys()),
            "evacuate_rooms": set(self.evacuate_rooms),
            "max_floor_for_children": self.max_floor_for_children,
            "max_floor_for_all": self.max_floor_for_all,
        }

    def sync_rooms(self):
        res = self.client.get_rooms()
        if not res or res.get("_error_409"):
            return False
        self._save_sample("rooms", res)
        if isinstance(res, dict) and "hotel_time" in res:
            self.hotel_time = res["hotel_time"]
        room_list = res.get("rooms", res) if isinstance(res, dict) else res
        if not isinstance(room_list, list):
            return False

        active_cleaners = set()
        for r in room_list:
            meta = parse_room_meta(r)
            num = meta["num"]
            self.rooms[num] = r
            if meta["cleaner_inside"]:
                active_cleaners.add(num)
            if not meta["clean"] and not meta["occupied_by"] and num not in self.dirty_since:
                self.dirty_since[num] = self.hotel_time
            if meta["clean"]:
                self.dirty_since.pop(num, None)
                self.urgent_clean_rooms.discard(num)
        self.cleaning_active = active_cleaners
        return True

    def sync_all_bookings(self, initial: bool = False):
        res = self.client.get_all_bookings()
        if not res or res.get("_error_409"):
            return False
        if initial:
            self._save_sample("bookings_all", res)
        if "hotel_time" in res and res["hotel_time"]:
            self.hotel_time = res["hotel_time"]

        for b in res.get("bookings", []):
            bid = b.get("booking_id")
            if not bid:
                continue
            if initial or bid not in self.bookings:
                self.bookings[bid] = dict(b)
            else:
                cur = self.bookings[bid]
                for k in ("guest", "room_type", "children", "step_free", "nights", "comment", "arrival_time", "checkout_due"):
                    if not cur.get(k) and b.get(k) not in (None, ""):
                        cur[k] = b[k]

            if bid in self.cancelled_ids:
                self.bookings[bid]["status"] = "cancelled"
                self.bookings[bid]["room"] = None
            elif bid in self.checked_out_ids:
                self.bookings[bid]["status"] = "checked_out"
                self.bookings[bid]["room"] = None
            elif initial and b.get("status") in ("arrived", "waiting") and not b.get("room"):
                self.waiting_guests[bid] = self.hotel_time

        log.info(f"Synced {len(self.bookings)} total bookings (pages={res.get('pages')})")
        return True

    def poll_events(self):
        while True:
            res = self.client.get_events(after=self.after)
            if not res or res.get("_error_409"):
                return
            self._save_sample("events", res)
            if isinstance(res, dict) and "hotel_time" in res:
                self.hotel_time = res["hotel_time"]

            events = res.get("events", []) if isinstance(res, dict) else res
            next_val = res.get("next") if isinstance(res, dict) else None

            for ev in events:
                eid = ev.get("event_id")
                if eid is not None:
                    if eid in self.seen_events:
                        continue
                    self.seen_events.add(eid)
                self.handle_event(ev)

            if next_val is not None:
                self.after = next_val

            if len(events) < 50:
                break

    def handle_event(self, ev: dict):
        etype = ev.get("type")
        occ = ev.get("occurred_at", self.hotel_time)
        data = ev.get("data") or {}
        log.info(f"[{occ}] EVENT #{ev.get('event_id')} {etype}: {data}")

        if etype == "booking.created":
            bid = data.get("booking_id")
            if bid:
                cur = self.bookings.get(bid)
                if cur and cur.get("status") in ("in_house", "checked_in", "checked_out", "cancelled"):
                    for k, v in data.items():
                        if k not in ("status", "room") and not cur.get(k):
                            cur[k] = v
                else:
                    merged = dict(data)
                    if bid in self.cancelled_ids:
                        merged["status"] = "cancelled"
                        merged["room"] = None
                    elif bid in self.checked_out_ids:
                        merged["status"] = "checked_out"
                        merged["room"] = None
                    self.bookings[bid] = merged

        elif etype == "booking.changed":
            bid = data.get("booking_id")
            if bid:
                existing = self.bookings.get(bid, {"booking_id": bid})
                changes = data.get("changes") if isinstance(data.get("changes"), dict) else data
                for k, v in changes.items():
                    if k != "booking_id":
                        existing[k] = v
                self.bookings[bid] = existing

        elif etype == "booking.cancelled":
            bid = data.get("booking_id")
            if bid:
                self.cancelled_ids.add(bid)
                if bid in self.bookings:
                    self.bookings[bid]["status"] = "cancelled"
                    self.bookings[bid]["room"] = None
                self.waiting_guests.pop(bid, None)

        elif etype == "guest.arrived":
            bid = data.get("booking_id")
            if not bid or bid in self.cancelled_ids or bid in self.checked_out_ids:
                return
            if bid not in self.bookings or not self.bookings[bid].get("room_type"):
                self.sync_all_bookings(initial=False)

            b = self.bookings.setdefault(bid, {"booking_id": bid})
            already_room = b.get("room")
            if already_room:
                rnum = int(str(already_room))
                rm = self.rooms.get(rnum)
                if rm and rm.get("occupied_by") == bid:
                    return

            b["status"] = "arrived"
            self.waiting_guests[bid] = occ

        elif etype == "guest.checked_out":
            bid = data.get("booking_id")
            room = data.get("room")
            if bid:
                self.checked_out_ids.add(bid)
                if bid in self.bookings:
                    self.bookings[bid]["status"] = "checked_out"
                    self.bookings[bid]["room"] = None
                self.waiting_guests.pop(bid, None)
            if room is not None:
                rnum = int(str(room))
                if rnum in self.rooms:
                    self.rooms[rnum]["occupied_by"] = None
                    self.rooms[rnum]["clean"] = False
                self.dirty_since[rnum] = occ

        elif etype == "cleaning.finished":
            room = data.get("room")
            if room is not None:
                rnum = int(str(room))
                self.cleaning_active.discard(rnum)
                self.dirty_since.pop(rnum, None)
                self.urgent_clean_rooms.discard(rnum)
                if rnum in self.rooms:
                    self.rooms[rnum]["clean"] = True
                    self.rooms[rnum]["cleaner_inside"] = False

        elif etype == "repair.finished":
            room = data.get("room")
            log.info(f"Repair finished for room {room}")
            self.repair_active = None

        elif etype == "message.received":
            self.handle_message(data, occ)

        elif etype == "notice":
            self.handle_notice(data, occ)

    def handle_notice(self, data: dict, occ: str):
        text = data.get("text", str(data))
        banner = (
            "\n" + "=" * 70 + "\n"
            f"!!! MID-DAY NOTICE RECEIVED AT {occ} !!!\n"
            f"{text}\n"
            + "=" * 70 + "\n"
        )
        print("\a" + banner, flush=True)
        log.warning(banner)
        with open("NOTICE.txt", "a", encoding="utf-8") as f:
            f.write(banner)

        parsed = parse_notice(text)
        log.warning(f"Parsed notice plan: {parsed}")

        unblock_mins = 9999
        if not parsed.get("until_end_of_day") and parsed.get("deadline"):
            unblock_mins = parse_hm(parsed["deadline"]) + int(parsed.get("duration_mins") or 60)

        for rnum in parsed.get("block_rooms", []):
            self.blocked_rooms[int(rnum)] = unblock_mins
        for rnum in parsed.get("evacuate_rooms", []):
            self.evacuate_rooms.add(int(rnum))
            self.blocked_rooms[int(rnum)] = unblock_mins
        for rnum in parsed.get("urgent_clean_rooms", []):
            self.urgent_clean_rooms.add(int(rnum))
        for rnum in parsed.get("urgent_repair_rooms", []):
            rnum = int(rnum)
            if not any(item[2] == rnum for item in self.repair_queue):
                self.repair_queue.insert(0, (0, parse_hm(occ), rnum))

        if parsed.get("max_floor_for_children") is not None:
            self.max_floor_for_children = int(parsed["max_floor_for_children"])
            self.policy_until_mins = unblock_mins
        if parsed.get("max_floor_for_all") is not None:
            self.max_floor_for_all = int(parsed["max_floor_for_all"])
            self.policy_until_mins = unblock_mins

        # Immediately scan all in-house guests to see who needs to be relocated
        self._scan_policy_relocations()

    def _scan_policy_relocations(self):
        """Find any currently occupied rooms whose guests violate active notice policies."""
        policies = self._active_policies()
        for rnum, rm in self.rooms.items():
            occ_bid = rm.get("occupied_by")
            if not occ_bid:
                continue
            b = self.bookings.get(occ_bid)
            if not b:
                self.sync_all_bookings(initial=False)
                b = self.bookings.get(occ_bid, {"booking_id": occ_bid})
            if booking_violates_policies(b, rnum, policies):
                if rnum not in self.evacuate_rooms:
                    log.warning(
                        f"NOTICE POLICY VIOLATION: {occ_bid} ({b.get('guest')}, children={b.get('children')}) "
                        f"in room {rnum} must be relocated!"
                    )
                self.evacuate_rooms.add(rnum)

    def _load_manual_override(self):
        if not os.path.exists("override.json"):
            return
        try:
            with open("override.json", "r", encoding="utf-8") as f:
                ov = json.load(f)
            for r in ov.get("block_rooms", []):
                self.blocked_rooms[int(r)] = 9999
            for r in ov.get("evacuate_rooms", []):
                self.evacuate_rooms.add(int(r))
                self.urgent_clean_rooms.add(int(r))
            for r in ov.get("urgent_clean", []):
                self.urgent_clean_rooms.add(int(r))
            for r in ov.get("urgent_repair", []):
                rnum = int(r)
                if not any(item[2] == rnum for item in self.repair_queue):
                    self.repair_queue.insert(0, (0, parse_hm(self.hotel_time), rnum))
            if ov.get("max_floor_for_children") is not None:
                self.max_floor_for_children = int(ov["max_floor_for_children"])
            if ov.get("max_floor_for_all") is not None:
                self.max_floor_for_all = int(ov["max_floor_for_all"])
            self._scan_policy_relocations()
        except Exception as e:
            log.warning(f"Failed reading override.json: {e}")

    def _get_reserved_rooms(self) -> set:
        reserved = set()
        for rnum, r in self.rooms.items():
            if r.get("occupied_by"):
                reserved.add(rnum)
        for b in self.bookings.values():
            if b.get("room") and b.get("status") not in ("cancelled", "checked_out"):
                reserved.add(int(str(b["room"])))
        return reserved

    def process_evacuations(self):
        """Relocate guests out of notice-affected rooms and queue cleaning."""
        if not self.evacuate_rooms:
            return
        policies = self._active_policies()
        reserved = self._get_reserved_rooms()
        room_list = list(self.rooms.values())

        for rnum in list(self.evacuate_rooms):
            rm = self.rooms.get(rnum)
            if not rm:
                continue
            occ_bid = rm.get("occupied_by")
            if not occ_bid:
                self.evacuate_rooms.discard(rnum)
                if not rm.get("clean") and rnum in self.blocked_rooms:
                    self.urgent_clean_rooms.add(rnum)
                    self.dirty_since.setdefault(rnum, self.hotel_time)
                continue

            b = self.bookings.get(occ_bid)
            if not b:
                self.sync_all_bookings(initial=False)
                b = self.bookings.get(occ_bid, {"booking_id": occ_bid, "room_type": rm.get("type", "single")})

            new_room = choose_best_room(
                b, room_list, reserved, self.bookings, self.noisy_rooms, policies=policies, relax_soft=False
            )
            if new_room is None:
                new_room = choose_best_room(
                    b, room_list, reserved, self.bookings, self.noisy_rooms, policies=policies, relax_soft=True
                )

            if new_room is not None:
                log.warning(f"NOTICE RELOCATION: Moving {occ_bid} ({b.get('guest')}) from {rnum} -> {new_room}")
                res = self.client.assign(occ_bid, new_room)
                if res is not None and not res.get("_error_409"):
                    b["room"] = new_room
                    self.rooms[rnum]["occupied_by"] = None
                    self.rooms[rnum]["clean"] = False
                    self.rooms[new_room]["occupied_by"] = occ_bid
                    reserved.add(new_room)
                    self.dirty_since[rnum] = self.hotel_time
                    if rnum in self.blocked_rooms:
                        self.urgent_clean_rooms.add(rnum)
                    self.evacuate_rooms.discard(rnum)
            else:
                log.warning(f"Waiting for clean compliant room to relocate {occ_bid} ({b.get('guest')}) from {rnum}")

    def handle_message(self, data: dict, occurred_at: str):
        mid = data.get("message_id")
        if mid in self.replied_msgs:
            return
        bid = data.get("booking_id")
        text = data.get("text", "")
        if bid and bid not in self.bookings:
            self.sync_all_bookings(initial=False)

        booking = self.bookings.get(bid, {})
        guest_name = booking.get("guest", "Guest")
        room = booking.get("room")
        if room is None and bid:
            for rnum, r in self.rooms.items():
                if r.get("occupied_by") == bid:
                    room = rnum
                    break

        try:
            analysis = analyze_message(text, guest_name=guest_name, room=room)
        except Exception as e:
            log.error(f"analyze_message crashed: {e}")
            analysis = None

        if not isinstance(analysis, dict):
            analysis = {
                "topics": ["question"],
                "escalate": False,
                "needs_repair": False,
                "reply": f"Hello {guest_name}, thank you for contacting us. Our team has received your message and will assist you promptly.",
            }

        log.info(f"Message analysis ({mid}, {guest_name}, room={room}): {analysis}")

        res = self.client.reply(
            message_id=mid,
            text=analysis["reply"],
            topics=analysis["topics"],
            escalate=analysis["escalate"],
        )
        if res is not None:
            self.replied_msgs.add(mid)

        if "noise" in analysis["topics"] and room is not None:
            self.noisy_rooms.add(int(str(room)))

        if analysis["needs_repair"] and room is not None:
            rnum = int(str(room))
            prio = 0 if "safety" in analysis["topics"] else 1
            already_queued = any(item[2] == rnum for item in self.repair_queue)
            currently_fixing = self.repair_active and self.repair_active[0] == rnum
            if not already_queued and not currently_fixing:
                self.repair_queue.append((prio, parse_hm(occurred_at), rnum))
                self.repair_queue.sort(key=lambda x: (x[0], x[1]))

    def process_waiting_guests(self):
        if not self.waiting_guests:
            return
        policies = self._active_policies()
        reserved = self._get_reserved_rooms()
        now_m = parse_hm(self.hotel_time)

        ordered = sorted(
            list(self.waiting_guests.items()),
            key=lambda kv: (
                0 if self.bookings.get(kv[0], {}).get("step_free") else 1,
                parse_hm(kv[1]),
            ),
        )

        room_list = list(self.rooms.values())
        for bid, arrived_at in ordered:
            b = self.bookings.get(bid)
            if not b or b.get("status") in ("cancelled", "checked_out"):
                self.waiting_guests.pop(bid, None)
                continue

            if b.get("room") and self.rooms.get(int(str(b["room"])), {}).get("occupied_by") == bid:
                self.waiting_guests.pop(bid, None)
                continue

            waited = now_m - parse_hm(arrived_at)
            chosen = choose_best_room(
                b, room_list, reserved, self.bookings, self.noisy_rooms, policies=policies, relax_soft=False
            )
            if chosen is None and waited >= 18:
                chosen = choose_best_room(
                    b, room_list, reserved, self.bookings, self.noisy_rooms, policies=policies, relax_soft=True
                )

            if chosen is not None:
                res = self.client.assign(bid, chosen)
                if res is not None and not res.get("_error_409"):
                    b["room"] = chosen
                    b["status"] = "in_house"
                    if chosen in self.rooms:
                        self.rooms[chosen]["occupied_by"] = bid
                    reserved.add(chosen)
                    self.waiting_guests.pop(bid, None)
            else:
                log.warning(
                    f"Waiting {waited}m for clean suitable room: {bid} ({b.get('guest')}, "
                    f"type={b.get('room_type')}, children={b.get('children')}, step_free={b.get('step_free')})"
                )

    def process_cleaning(self):
        if len(self.cleaning_active) >= 2:
            return

        occupied_or_assigned = self._get_reserved_rooms()
        candidates = []

        for rnum, r in self.rooms.items():
            meta = parse_room_meta(r)
            if meta["clean"] or meta["occupied_by"] or meta["cleaner_inside"]:
                continue
            if rnum in self.cleaning_active or rnum in occupied_or_assigned:
                continue

            dirty_time = parse_hm(self.dirty_since.get(rnum, self.hotel_time))
            urgency = dirty_time

            if rnum in self.urgent_clean_rooms:
                urgency -= 500
            if meta["floor"] == 1:
                urgency -= 25
            if self.max_floor_for_children and meta["floor"] <= self.max_floor_for_children:
                urgency -= 40
            if meta["type"] == "family":
                urgency -= 20

            for bid in self.waiting_guests:
                wb = self.bookings.get(bid, {})
                if (wb.get("step_free") and meta["floor"] == 1) or (wb.get("room_type") == meta["type"]):
                    urgency -= 150

            candidates.append((urgency, rnum))

        candidates.sort(key=lambda x: x[0])
        for _, rnum in candidates:
            if len(self.cleaning_active) >= 2:
                break
            rm = self.rooms.get(rnum, {})
            if rm.get("occupied_by") or rm.get("clean") or rm.get("cleaner_inside"):
                continue
            res = self.client.clean(rnum)
            if res is not None and not res.get("_error_409"):
                self.cleaning_active.add(rnum)
                self.rooms[rnum]["cleaner_inside"] = True

    def process_repairs(self):
        now_mins = parse_hm(self.hotel_time)
        if self.repair_active and (now_mins - self.repair_active[1]) > 65:
            log.warning("Repair timeout fallback—clearing active repair lock")
            self.repair_active = None

        if self.repair_active or not self.repair_queue:
            return

        prio, occ_m, rnum = self.repair_queue.pop(0)
        res = self.client.repair(rnum)
        if res is not None and not res.get("_error_409"):
            self.repair_active = (rnum, now_mins)

    def wait_for_day_start(self):
        while True:
            st = self.client.get_status()
            if st and not st.get("_error_409"):
                self._save_sample("status", st)
                self.hotel_time = st.get("hotel_time", self.hotel_time)
                log.info(f"Connected! Hotel day active at {self.hotel_time}")
                return
            log.info("Waiting for hotel day to start on webpage...")
            time.sleep(2.0)

    def run(self):
        groq_on = bool(os.getenv("GROQ_API_KEY", "").strip())
        log.info(f"Starting HotelBot v3... (Groq LLM: {'ENABLED' if groq_on else 'DISABLED - fallback rules'})")
        self.wait_for_day_start()
        self.sync_rooms()
        self.sync_all_bookings(initial=True)

        tick = 0
        while True:
            status = self.client.get_status()
            if status is None:
                # 410 Gone or fatal end
                log.info("Status returned None (day likely ended). Stopping cleanly.")
                break
            if not status.get("_error_409"):
                self.hotel_time = status.get("hotel_time", self.hotel_time)
                if status.get("finished") or status.get("status") in ("finished", "ended", "complete", "completed"):
                    log.info(f"Day finished at {self.hotel_time}! Status: {status}")
                    break

            self.poll_events()
            self._load_manual_override()

            if tick % 2 == 0 or self.waiting_guests or self.evacuate_rooms or self.dirty_since:
                self.sync_rooms()

            if self.max_floor_for_children is not None or self.max_floor_for_all is not None:
                self._scan_policy_relocations()

            self.process_evacuations()
            self.process_waiting_guests()
            self.process_cleaning()
            self.process_repairs()

            tick += 1
            time.sleep(1.0)


if __name__ == "__main__":
    base_url = os.getenv("BASE_URL", "https://ai-interview.azzurrohotels.com/api/hotel/v1")
    api_key = os.getenv("API_KEY", "")
    if not api_key:
        print("ERROR: Set API_KEY in .env first!")
        sys.exit(1)
    client = HotelAPIClient(base_url, api_key)
    bot = HotelBot(client)
    bot.run()