import time
import logging
import requests

log = logging.getLogger("hotel")


class HotelAPIClient:
    def __init__(self, base_url: str, api_key: str, min_interval: float = 0.25):
        self.base_url = base_url.rstrip("/")
        self.min_interval = min_interval
        self._last_req = 0.0
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        })

    def _throttle(self):
        elapsed = time.time() - self._last_req
        if elapsed < self.min_interval:
            time.sleep(self.min_interval - elapsed)
        self._last_req = time.time()

    def request(self, method: str, path: str, params=None, json_body=None, retries: int = 4):
        url = f"{self.base_url}{path}"
        for attempt in range(retries):
            self._throttle()
            try:
                resp = self.session.request(
                    method, url, params=params, json=json_body, timeout=10
                )
                if resp.status_code == 409:
                    log.warning(f"{method} {path} -> 409: {resp.text}")
                    return {"_error_409": True, "detail": resp.text}
                if resp.status_code == 429 or resp.status_code >= 500:
                    wait = min(2 ** attempt, 6)
                    log.warning(f"{method} {path} -> {resp.status_code}, retrying in {wait}s")
                    time.sleep(wait)
                    continue
                if resp.status_code >= 400:
                    log.error(f"{method} {path} -> {resp.status_code}: {resp.text}")
                    return None
                return resp.json()
            except requests.RequestException as e:
                wait = min(2 ** attempt, 6)
                log.warning(f"{method} {path} error: {e}, retrying in {wait}s")
                time.sleep(wait)
        log.error(f"{method} {path} failed after {retries} retries")
        return None

    def get_status(self):
        return self.request("GET", "/status")

    def get_rooms(self):
        return self.request("GET", "/rooms")

    def get_bookings_page(self, page: int = 1):
        return self.request("GET", "/bookings", params={"page": page})

    def get_all_bookings(self):
        """Fetch EVERY page of /bookings."""
        first = self.get_bookings_page(1)
        if not first or first.get("_error_409"):
            return first
        all_rows = list(first.get("bookings", []))
        total_pages = int(first.get("pages", 1))
        hotel_time = first.get("hotel_time")
        for p in range(2, total_pages + 1):
            nxt = self.get_bookings_page(p)
            if nxt and not nxt.get("_error_409"):
                all_rows.extend(nxt.get("bookings", []))
                hotel_time = nxt.get("hotel_time", hotel_time)
        return {"bookings": all_rows, "pages": total_pages, "hotel_time": hotel_time}

    def get_events(self, after: int = 0):
        return self.request("GET", "/events", params={"after": after})

    def assign(self, booking_id, room):
        log.info(f"ACTION POST /assign booking={booking_id} room={room}")
        return self.request("POST", "/assign", json_body={"booking_id": booking_id, "room": int(room)})

    def clean(self, room):
        log.info(f"ACTION POST /clean room={room}")
        return self.request("POST", "/clean", json_body={"room": int(room)})

    def repair(self, room):
        log.info(f"ACTION POST /repair room={room}")
        return self.request("POST", "/repair", json_body={"room": int(room)})

    def reply(self, message_id, text: str, topics: list, escalate: bool):
        log.info(f"ACTION POST /reply msg={message_id} topics={topics} escalate={escalate}")
        return self.request(
            "POST",
            "/reply",
            json_body={
                "message_id": message_id,
                "text": text,
                "topics": topics,
                "escalate": escalate,
            },
        )