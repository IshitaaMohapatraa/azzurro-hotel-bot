import os
import re
import time
import json
import logging
from typing import Dict, Any, List, Optional, Tuple, Set
import requests

BASE_URL = "https://ai-interview.azzurrohotels.com/api/hotel/v1"
API_KEY = os.environ["HOTEL_API_KEY"]

HEADERS = {
    "Authorization": f"Bearer {API_KEY}",
    "Content-Type": "application/json",
    "Accept": "application/json",
}

MIN_REQUEST_INTERVAL = 0.25
POLL_INTERVAL_SECONDS = 1.5

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("hotel_run.log", encoding="utf-8"),
    ],
)
log = logging.getLogger("hotel_bot")

ROOM_RANK = {
    "single": 1, "standard": 1, "studio": 1,
    "double": 2, "twin": 2, "queen": 2, "king": 2,
    "family": 3, "suite": 3, "deluxe": 3,
}


def parse_hhmm(val: str) -> Optional[int]:
    if not val:
        return None
    m = re.search(r"(\d{1,2}):(\d{2})", str(val))
    if not m:
        return None
    return int(m.group(1)) * 60 + int(m.group(2))


class HotelAPI:
    def __init__(self):
        self.last_call = 0.0
        self.session = requests.Session()
        self.session.headers.update(HEADERS)

    def _throttle(self):
        elapsed = time.time() - self.last_call
        if elapsed < MIN_REQUEST_INTERVAL:
            time.sleep(MIN_REQUEST_INTERVAL - elapsed)
        self.last_call = time.time()

    def request(self, method: str, path: str, params=None, json_body=None) -> Dict[str, Any]:
        url = f"{BASE_URL}{path}"
        for attempt in range(4):
            self._throttle()
            try:
                resp = self.session.request(
                    method, url, params=params, json=json_body, timeout=15
                )
                if resp.status_code in (429, 500, 502, 503, 504):
                    wait = 1.0 * (attempt + 1)
                    log.warning(f"{method} {path} -> {resp.status_code}, retrying in {wait}s...")
                    time.sleep(wait)
                    continue
                if resp.status_code == 409:
                    log.info(f"{method} {path} -> 409 (conflict/already handled): {resp.text}")
                    return {"_conflict": True, "_body": resp.text}
                if resp.status_code >= 400:
                    log.error(f"{method} {path} -> {resp.status_code}: {resp.text}")
                    return {"_error": resp.status_code, "_body": resp.text}
                return resp.json()
            except Exception as e:
                wait = 1.0 * (attempt + 1)
                log.warning(f"{method} {path} exception: {e}, retrying in {wait}s...")
                time.sleep(wait)
        return {"_error": "timeout"}

    def get_status(self):
        return self.request("GET", "/status")

    def get_rooms(self):
        return self.request("GET", "/rooms")

    def get_bookings(self):
        return self.request("GET", "/bookings")

    def get_events(self, after: str = ""):
        params = {"after": after} if after != "" else {}
        return self.request("GET", "/events", params=params)

    def assign(self, booking_id: str, room: int):
        return self.request("POST", "/assign", json_body={"booking_id": booking_id, "room": room})

    def clean(self, room: int):
        return self.request("POST", "/clean", json_body={"room": room})

    def repair(self, room: int):
        return self.request("POST", "/repair", json_body={"room": room})

    def reply(self, message_id: str, text: str, topics: List[str], escalate: bool):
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


def parse_comment_constraints(comment: str) -> Dict[str, Any]:
    c = (comment or "").lower()
    prefs = {
        "must_floor_1": False,
        "prefer_high_floor": False,
        "prefer_low_floor": False,
        "exact_floor": None,
        "prefer_quiet": False,
        "prefer_family": False,
    }
    if any(k in c for k in [
        "step free", "step-free", "wheelchair", "no stairs", "ground floor",
        "first floor", "1st floor", "floor 1", "mobility", "broken leg", "crutches"
    ]):
        prefs["must_floor_1"] = True
    elif any(k in c for k in ["pregnant", "elderly"]):
        prefs["prefer_low_floor"] = True

    if any(k in c for k in ["high floor", "top floor", "upper floor", "floor 4", "4th floor"]):
        prefs["prefer_high_floor"] = True
    if any(k in c for k in ["low floor", "lower floor"]):
        prefs["prefer_low_floor"] = True

    m = re.search(r"floor\s*([1-4])", c)
    if m and not prefs["must_floor_1"]:
        prefs["exact_floor"] = int(m.group(1))

    if any(k in c for k in ["quiet", "light sleeper", "peace", "noise", "study", "early flight"]):
        prefs["prefer_quiet"] = True

    if any(k in c for k in ["cot", "crib", "extra bed", "baby", "toddler", "kids", "children", "stroller"]):
        prefs["prefer_family"] = True

    return prefs


def parse_max_floor(comment: str) -> Optional[int]:
    c = (comment or "").lower()
    word_map = {
        "first": 1, "1st": 1,
        "second": 2, "2nd": 2,
        "third": 3, "3rd": 3,
        "fourth": 4, "4th": 4,
    }
    m = re.search(
        r"(?:nothing above|not above|no higher than|below|under)\s+(?:the\s+)?(first|1st|second|2nd|third|3rd|fourth|4th|[1-4])",
        c,
    )
    if m:
        tok = m.group(1)
        val = word_map.get(tok, int(tok) if tok.isdigit() else None)
        if val is not None:
            return max(1, val - 1) if any(w in c for w in ("above", "higher", "below", "under")) else val
    m2 = re.search(r"(?:max(?:imum)? floor|floor)\s*([1-4])\s*(?:or lower|and below|or below)", c)
    if m2:
        return int(m2.group(1))
    return None


def classify_message(text: str) -> Tuple[List[str], bool, bool, str]:
    t = (text or "").lower()
    topics = set()
    needs_repair = False

    safety_kw = [
        "hurt", "injur", "blood", "fire", "smoke", "spark", "electric", "shock",
        "gas", "smell gas", "fall", "fell", "slip", "glass", "broken glass",
        "threat", "fight", "assault", "emergency", "ambulance", "police",
        "locked in", "trapped", "medical", "chest pain", "faint", "burn", "flood"
    ]
    if any(k in t for k in safety_kw):
        topics.add("safety")

    refund_kw = [
        "refund", "money back", "chargeback", "discount", "compensat",
        "reimburs", "overcharg", "free night", "waive", "partial refund", "full refund"
    ]
    if any(k in t for k in refund_kw):
        topics.add("refund")

    broken_kw = [
        "broken", "not working", "doesn't work", "doesnt work", "won't turn on",
        "wont turn on", "leak", "dripping", "no hot water", "cold water",
        "ac ", "air con", "heating", "heater", "radiator", "toilet", "flush",
        "clog", "blocked", "shower", "sink", "tap", "light", "lamp", "bulb",
        "tv", "television", "remote", "wifi", "wi-fi", "internet", "lock",
        "key", "door", "window", "curtain", "fridge", "kettle", "outlet", "socket",
        "drain", "flood", "spark", "dirty", "stain", "smell"
    ]
    repair_trigger_kw = [
        "broken", "not working", "doesn't work", "doesnt work", "won't", "leak",
        "dripping", "no hot water", "clog", "blocked", "flush", "socket", "outlet",
        "light", "bulb", "lock", "door", "window", "ac ", "air con", "heater",
        "heating", "radiator", "tap", "sink", "toilet", "shower", "tv", "fridge",
        "kettle", "spark", "flood"
    ]
    if any(k in t for k in broken_kw):
        topics.add("room_problem")
    if any(k in t for k in repair_trigger_kw):
        needs_repair = True

    if any(k in t for k in ["noise", "noisy", "loud", "music", "party", "shout", "banging", "can't sleep", "cant sleep"]):
        topics.add("noise")

    if any(k in t for k in ["late arrival", "arrive late", "arriving late", "delayed", "late check", "after midnight", "flight delay", "late tonight"]):
        topics.add("late_arrival")

    if any(k in t for k in ["early check", "arrive early", "arriving early", "check in early", "before check"]):
        topics.add("early_checkin")

    if any(k in t for k in ["lost", "left my", "forgot my", "missing", "left behind", "charger", "wallet", "passport", "umbrella", "jacket", "phone"]):
        topics.add("lost_property")

    if not topics or "?" in t or any(k in t for k in ["what time", "where", "how", "can i", "could i", "is there", "do you have", "wifi password", "breakfast", "checkout"]):
        if not topics:
            topics.add("question")

    escalate = ("safety" in topics) or ("refund" in topics)

    parts = ["Thank you for letting us know."]
    if "safety" in topics:
        parts.append("Your safety is our top priority; we have escalated this to our manager for urgent attention.")
    if needs_repair:
        parts.append("We have dispatched our repair person to check and fix the issue in your room as soon as possible.")
    elif "room_problem" in topics:
        parts.append("We have logged this room issue and our team will look into it promptly.")
    if "noise" in topics:
        parts.append("We apologize for the disturbance and will ask guests on the floor to keep noise down during quiet hours.")
    if "late_arrival" in topics:
        parts.append("We have noted your late arrival and will hold your room ready for you.")
    if "early_checkin" in topics:
        parts.append("We have noted your early check-in request and will get a suitable room ready as soon as one is available.")
    if "lost_property" in topics:
        parts.append("We have logged your lost item report and will ask housekeeping to check and get back to you.")
    if "refund" in topics:
        parts.append("I cannot approve refunds directly, so I have escalated your request to a manager who will review it and follow up with you.")
    if "question" in topics and len(topics) == 1:
        parts.append("Our team has received your question and is happy to assist you.")

    return sorted(topics), escalate, needs_repair, " ".join(parts)



def extract_text_constraints(text: str) -> Dict[str, Any]:
    t = (text or "").lower()
    out: Dict[str, Any] = {}
    if any(k in t for k in [
        "wheelchair", "step free", "step-free", "no stairs", "cannot use stairs",
        "can't use stairs", "cant use stairs", "ground floor", "first floor", "floor 1"
    ]):
        out["must_floor_1"] = True
    m_above = re.search(r"(?:nothing above|not above|no higher than)\s+(?:the\s+)?(first|1st|second|2nd|third|3rd|fourth|4th|[1-4])", t)
    if m_above:
        wmap = {"first": 1, "1st": 1, "second": 2, "2nd": 2, "third": 3, "3rd": 3, "fourth": 4, "4th": 4}
        tok = m_above.group(1)
        val = wmap.get(tok, int(tok) if tok.isdigit() else None)
        if val is not None:
            out["max_floor"] = max(1, val - 1) if "above" in t or "higher" in t else val
    if any(k in t for k in ["bigger bed", "larger bed", "extra bed", "sister", "brother", "partner", "family", "kids", "children"]):
        out["min_rank"] = 3 if any(k in t for k in ["family", "kids", "children", "two extra"]) else 2
    return out



def combined_guest_constraints(booking: Dict[str, Any]) -> Dict[str, Any]:
    text = " ".join([
        str(booking.get("comment") or ""),
        str(booking.get("notes") or ""),
        str(booking.get("special_requests") or ""),
        str(booking.get("_msg_text") or ""),
    ]).lower()
    ext = booking.get("_ext") or {}
    must_f1 = bool(booking.get("step_free")) or bool(ext.get("must_floor_1")) or any(
        k in text for k in [
            "wheelchair", "step free", "step-free", "no stairs",
            "cannot use stairs", "can't use stairs", "cant use stairs",
            "ground floor", "first floor", "floor 1", "mobility"
        ]
    )
    max_floor = ext.get("max_floor")
    if max_floor is None:
        m = re.search(r"(?:nothing above|not above|no higher than)\s+(?:the\s+)?(first|1st|second|2nd|third|3rd|fourth|4th|[1-4])", text)
        if m:
            wmap = {"first": 1, "1st": 1, "second": 2, "2nd": 2, "third": 3, "3rd": 3, "fourth": 4, "4th": 4}
            tok = m.group(1)
            val = wmap.get(tok, int(tok) if tok.isdigit() else None)
            if val is not None:
                max_floor = max(1, val - 1) if ("above" in text or "higher" in text) else val
    extra_rank = int(ext.get("min_rank") or 0)
    if any(k in text for k in ["bigger bed", "larger bed", "extra bed", "sister", "brother", "partner", "joining me"]):
        base_type = str(booking.get("room_type") or "single").lower()
        extra_rank = max(extra_rank, 3 if base_type in ("double", "family") else 2)
    return {"must_floor_1": must_f1, "max_floor": max_floor, "min_rank": extra_rank}


class HotelAgent:
    def __init__(self, api: HotelAPI):
        self.api = api
        self.after_cursor: str = ""
        self.seen_events: Set[str] = set()
        self.rooms: Dict[int, Dict[str, Any]] = {}
        self.bookings: Dict[str, Dict[str, Any]] = {}
        self.dirty_queue: List[int] = []
        self.repair_queue: List[int] = []
        self.repaired_rooms: Set[int] = set()
        self.cleaners_busy_rooms: Set[int] = set()
        self.repair_busy_room: Optional[int] = None
        self.replied_messages: Set[str] = set()
        self.blocked_rooms: Dict[int, Tuple[int, int]] = {}  # room -> (start_min, end_min)
        self.hotel_time_min: int = 6 * 60

    def _update_clock(self, payload: Any):
        if isinstance(payload, dict) and payload.get("hotel_time"):
            t = parse_hhmm(payload["hotel_time"])
            if t is not None:
                self.hotel_time_min = t

    def sync_rooms_and_bookings(self):
        r_data = self.api.get_rooms()
        self._update_clock(r_data)
        rooms_list = r_data.get("rooms") if isinstance(r_data, dict) else (r_data if isinstance(r_data, list) else [])
        busy_cleaners = set()
        for r in rooms_list or []:
            num = int(r["room"])
            self.rooms[num] = r
            if r.get("cleaner_inside"):
                busy_cleaners.add(num)
            if not r.get("clean", True) and not r.get("occupied_by") and not r.get("cleaner_inside"):
                if num not in self.dirty_queue:
                    self.dirty_queue.append(num)
        self.cleaners_busy_rooms = busy_cleaners
        if not getattr(self, "_logged_rooms", False) and self.rooms:
            sample = {k: (v.get("floor"), v.get("type")) for k, v in sorted(self.rooms.items())[:8]}
            log.info(f"ROOM_META_SAMPLE: {sample}")
            self._logged_rooms = True

        room_occupants = {}
        for num, r in self.rooms.items():
            occ = r.get("occupied_by")
            if occ:
                room_occupants[str(occ)] = num

        b_data = self.api.get_bookings()
        self._update_clock(b_data)
        if isinstance(b_data, dict) and "bookings" in b_data:
            for b in b_data["bookings"]:
                bid = b["booking_id"]
                if bid not in self.bookings:
                    self.bookings[bid] = b
                else:
                    existing = self.bookings[bid]
                    merged = dict(b)
                    for k in ("room", "status"):
                        if existing.get(k) is not None and merged.get(k) is None:
                            merged[k] = existing[k]
                    if existing.get("status") in ("arrived", "checked_out", "cancelled") and merged.get("status") == "expected":
                        merged["status"] = existing["status"]
                    existing.update(merged)
                if bid in room_occupants:
                    self.bookings[bid]["room"] = room_occupants[bid]

    def process_events(self):
        while True:
            resp = self.api.get_events(after=self.after_cursor)
            self._update_clock(resp)
            events = resp.get("events", []) if isinstance(resp, dict) else []
            if not events:
                break
            for ev in events:
                eid = str(ev.get("event_id", ""))
                if eid and eid in self.seen_events:
                    continue
                if eid:
                    self.seen_events.add(eid)
                self.handle_event(ev)
            nxt = resp.get("next") if isinstance(resp, dict) else None
            if nxt is not None and str(nxt) != "":
                self.after_cursor = str(nxt)
            elif eid:
                self.after_cursor = eid
            if len(events) < 50:
                break

    def handle_notice(self, text: str):
        print("\n" + "=" * 70)
        print("MID-DAY NOTICE RECEIVED (ACT IMMEDIATELY)")
        print(text)
        print("=" * 70 + "\n")
        log.warning(f"NOTICE: {text}")

        # Parse room numbers and hold window like "Rooms 105 and 402 must be empty and clean at 17:01 and stay that way for one hour."
        room_nums = [int(x) for x in re.findall(r"\b([1-4]0[1-5])\b", text)]
        t_match = re.search(r"at\s+(\d{1,2}:\d{2})", text)
        start_min = parse_hhmm(t_match.group(1)) if t_match else self.hotel_time_min
        dur_min = 60
        if "two hour" in text.lower():
            dur_min = 120
        elif "half hour" in text.lower() or "30 min" in text.lower():
            dur_min = 30

        for rnum in room_nums:
            self.blocked_rooms[rnum] = (start_min, start_min + dur_min)
            room = self.rooms.get(rnum, {})
            occupant = room.get("occupied_by")
            if occupant and occupant in self.bookings:
                b = self.bookings[occupant]
                b["room"] = None
                self.try_assign_booking(occupant, force_move=True)
            if rnum not in self.dirty_queue and not room.get("clean", True):
                self.dirty_queue.insert(0, rnum)

    def handle_event(self, ev: Dict[str, Any]):
        etype = ev.get("type")
        data = ev.get("data", {})
        occurred = ev.get("occurred_at", "")
        t = parse_hhmm(occurred)
        if t is not None:
            self.hotel_time_min = t
        log.info(f"EVENT [{occurred}] {etype}: {json.dumps(data)}")

        if etype == "booking.created":
            bid = data["booking_id"]
            self.bookings[bid] = data
            self.bookings[bid].setdefault("status", "confirmed")
            self.try_assign_booking(bid)

        elif etype == "booking.changed":
            bid = data["booking_id"]
            if bid in self.bookings:
                self.bookings[bid].update(data)
            else:
                self.bookings[bid] = data

        elif etype == "booking.cancelled":
            bid = data["booking_id"]
            if bid in self.bookings:
                self.bookings[bid]["status"] = "cancelled"
                old_room = self.bookings[bid].get("room")
                if old_room and int(old_room) in self.rooms:
                    if self.rooms[int(old_room)].get("occupied_by") == bid:
                        self.rooms[int(old_room)]["occupied_by"] = None

        elif etype == "guest.arrived":
            bid = data["booking_id"]
            if bid in self.bookings:
                self.bookings[bid]["status"] = "arrived"
            else:
                self.bookings[bid] = {"booking_id": bid, "status": "arrived"}
            b = self.bookings[bid]
            assigned = b.get("room")
            if not assigned or not self.is_room_suitable_and_ready(int(assigned), b):
                self.try_assign_booking(bid)

        elif etype == "guest.checked_out":
            bid = data["booking_id"]
            room = int(data["room"])
            if bid in self.bookings:
                self.bookings[bid]["status"] = "checked_out"
            if room in self.rooms:
                self.rooms[room]["occupied_by"] = None
                self.rooms[room]["clean"] = False
            if room not in self.dirty_queue:
                self.dirty_queue.append(room)

        elif etype == "cleaning.finished":
            room = int(data["room"])
            self.cleaners_busy_rooms.discard(room)
            if room in self.rooms:
                self.rooms[room]["clean"] = True
                self.rooms[room]["cleaner_inside"] = False
            if room in self.dirty_queue:
                self.dirty_queue.remove(room)

        elif etype == "repair.finished":
            room = int(data["room"])
            if self.repair_busy_room == room:
                self.repair_busy_room = None
            if room in self.repair_queue:
                self.repair_queue.remove(room)

        elif etype == "message.received":
            msg_id = data["message_id"]
            bid = data.get("booking_id")
            text = data.get("text", "")
            if bid:
                b = self.bookings.setdefault(bid, {"booking_id": bid})
                prev_c = b.get("comment", "")
                b["comment"] = f"{prev_c} {text}".strip()
                ext = extract_text_constraints(text)
                b.setdefault("_ext", {}).update(ext)
                cur_room = b.get("room")
                if cur_room is not None and b.get("status") != "checked_out":
                    r_obj = self.rooms.get(int(cur_room), {})
                    r_floor = int(r_obj.get("floor", 1))
                    r_rank = ROOM_RANK.get(r_obj.get("type", "single"), 1)
                    bad_floor = (ext.get("must_floor_1") and r_floor != 1) or (ext.get("max_floor") and r_floor > ext["max_floor"])
                    bad_size = ext.get("min_rank") and r_rank < ext["min_rank"]
                    if bad_floor or bad_size:
                        b["_needs_reassign"] = True
            if msg_id not in self.replied_messages:
                topics, escalate, needs_repair, reply_text = classify_message(text)
                res = self.api.reply(msg_id, reply_text, topics, escalate)
                if "_error" not in res:
                    self.replied_messages.add(msg_id)
                    log.info(f"REPLIED {msg_id} | topics={topics} | escalate={escalate}")
                if needs_repair and bid in self.bookings:
                    r = self.bookings[bid].get("room")
                    if r and int(r) not in self.repaired_rooms and int(r) not in self.repair_queue:
                        self.repair_queue.append(int(r))
                        log.info(f"QUEUED REPAIR for room {r} (from msg {msg_id})")

        elif etype == "notice":
            self.handle_notice(data.get("text", ""))

    def is_room_blocked(self, room_num: int) -> bool:
        window = self.blocked_rooms.get(room_num)
        if not window:
            return False
        start, end = window
        return (start - 30) <= self.hotel_time_min <= end

    def is_room_suitable_and_ready(self, room_num: int, booking: Dict[str, Any]) -> bool:
        if self.is_room_blocked(room_num):
            return False
        r = self.rooms.get(room_num)
        if not r:
            return False
        if r.get("occupied_by") and r.get("occupied_by") != booking.get("booking_id"):
            return False
        if not r.get("clean", False) or r.get("cleaner_inside", False):
            return False
        req_type = booking.get("room_type", "single")
        if ROOM_RANK.get(r.get("type", "single"), 1) < ROOM_RANK.get(req_type, 1):
            return False
        prefs = parse_comment_constraints(booking.get("comment", ""))
        must_f1 = booking.get("step_free", False) or prefs["must_floor_1"]
        if must_f1 and int(r.get("floor", 9)) != 1:
            return False
        return True

    def score_room(self, room: Dict[str, Any], booking: Dict[str, Any]) -> Optional[int]:
        rnum = int(room["room"])
        if self.is_room_blocked(rnum):
            return None
        if room.get("occupied_by") is not None:
            return None
        if not room.get("clean", False) or room.get("cleaner_inside", False):
            return None

        req_type = booking.get("room_type", "single")
        r_rank = ROOM_RANK.get(room.get("type", "single"), 1)
        req_rank = ROOM_RANK.get(req_type, 1)
        if r_rank < req_rank:
            return None

        prefs = parse_comment_constraints(booking.get("comment", ""))
        floor = int(room.get("floor", 1))
        must_f1 = bool(booking.get("step_free", False)) or prefs["must_floor_1"]
        if must_f1 and floor != 1:
            return None

        score = 100 - (r_rank - req_rank) * 15
        if prefs["exact_floor"] == floor:
            score += 30
        if prefs["prefer_high_floor"]:
            score += floor * 8
        if prefs["prefer_low_floor"]:
            score += (5 - floor) * 8
        if prefs["prefer_quiet"]:
            score += floor * 4
        if prefs["prefer_family"] and room.get("type") == "family":
            score += 20
        if floor == 1 and not must_f1 and not prefs["prefer_low_floor"]:
            score -= 12
        return score

    def try_assign_booking(self, bid: str, force_move: bool = False, allow_fallback: bool = False):
        b = self.bookings.get(bid)
        if not b or b.get("status") in ("cancelled", "checked_out"):
            return
        current_room = b.get("room")
        if current_room is not None:
            current_room = int(current_room)
            if not force_move:
                return
            if not self.is_room_blocked(current_room):
                log.info(f"SKIP MOVE for {bid}: room {current_room} is not blocked by a notice")
                return

        best_room = None
        best_score = -9999
        for rnum, room in self.rooms.items():
            already_reserved = any(
                ob.get("room") == rnum
                and ob.get("booking_id") != bid
                and ob.get("status") not in ("cancelled", "checked_out")
                for ob in self.bookings.values()
            )
            if already_reserved:
                continue
            sc = self.score_room(room, b)
            if sc is not None and sc > best_score:
                best_score = sc
                best_room = rnum

        if best_room is not None:
            if current_room == best_room:
                return
            res = self.api.assign(bid, best_room)
            if "_error" not in res:
                b["room"] = best_room
                log.info(f"ASSIGNED booking {bid} -> Room {best_room} (score={best_score})")
        else:
            log.warning(f"NO READY ROOM YET for booking {bid} ({b.get('room_type')}, step_free={b.get('step_free')})")

    def dispatch_cleaners(self):
        if len(self.cleaners_busy_rooms) >= 2:
            return
        for room_num in list(self.dirty_queue):
            if len(self.cleaners_busy_rooms) >= 2:
                break
            r = self.rooms.get(room_num)
            if not r:
                continue
            if r.get("clean", True):
                self.dirty_queue.remove(room_num)
                continue
            if r.get("occupied_by") is not None:
                continue
            if r.get("cleaner_inside", False) or room_num in self.cleaners_busy_rooms:
                continue
            res = self.api.clean(room_num)
            if res.get("_conflict"):
                self.cleaners_busy_rooms.add(room_num)
                r["cleaner_inside"] = True
            elif "_error" not in res:
                self.cleaners_busy_rooms.add(room_num)
                r["cleaner_inside"] = True
                log.info(f"DISPATCHED CLEANER -> Room {room_num}")

    def dispatch_repairs(self):
        if self.repair_busy_room is not None:
            return
        for room_num in list(self.repair_queue):
            res = self.api.repair(room_num)
            if res.get("_conflict"):
                self.repair_busy_room = room_num
                break
            if "_error" not in res:
                self.repair_busy_room = room_num
                self.repaired_rooms.add(room_num)
                log.info(f"DISPATCHED REPAIR -> Room {room_num}")
                break

    def run(self):
        log.info("Starting Hotel Agent...")
        self.sync_rooms_and_bookings()
        tick = 0
        while True:
            st = self.api.get_status()
            self._update_clock(st)
            if st.get("finished") or st.get("status") == "finished":
                log.info("Hotel day FINISHED!")
                break
            self.process_events()
            if tick % 4 == 0:
                self.sync_rooms_and_bookings()
            for bid, b in list(self.bookings.items()):
                if b.get("status") == "arrived" and not b.get("room"):
                    self.try_assign_booking(bid)
                    if not b.get("room"):
                        arr_t = parse_hhmm(b.get("arrival_time", ""))
                        if arr_t is not None and (self.hotel_time_min - arr_t) >= 15:
                            b_copy = dict(b)
                            cur_type = b_copy.get("room_type", "single")
                            if cur_type == "single":
                                b_copy["room_type"] = "double"
                            elif cur_type == "double":
                                b_copy["room_type"] = "family"
                            orig = self.bookings[bid]
                            self.bookings[bid] = b_copy
                            self.try_assign_booking(bid, allow_fallback=True)
                            if self.bookings[bid].get("room"):
                                orig["room"] = self.bookings[bid]["room"]
                            self.bookings[bid] = orig
            self.dispatch_cleaners()
            self.dispatch_repairs()
            tick += 1
            time.sleep(POLL_INTERVAL_SECONDS)


if __name__ == "__main__":
    api = HotelAPI()
    agent = HotelAgent(api)
    agent.run()
