"""In-memory simulated Azzurro Hotels API (httpx.BaseTransport) for dry-runs & tests."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Optional

import httpx

from hotel_runner.models import (
    ARRIVAL_WAIT_MIN,
    CLEAN_DURATION_MIN,
    CLEANER_COUNT,
    HOTEL_DAY_END_MIN,
    HOTEL_DAY_START_MIN,
    REPAIR_DURATION_MIN,
    REPAIRER_COUNT,
    ROOM_TYPE_RANK,
    format_hotel_time,
    infer_floor,
    infer_room_type,
)


@dataclass
class SimRoom:
    room: int
    floor: int
    room_type: str
    clean: bool = True
    broken: bool = False
    occupied_by: Optional[str] = None
    cleaning_until: Optional[int] = None
    repairing_until: Optional[int] = None
    dirty_since: Optional[int] = None
    broken_since: Optional[int] = None
    broken_reason: Optional[str] = None


@dataclass
class SimBooking:
    booking_id: str
    guest_name: str
    room_type: str
    arrival_min: int
    departure_min: int
    step_free: bool = False
    comment: str = ""
    assigned_room: Optional[int] = None
    status: str = "expected"  # expected | waiting | checked_in | checked_out | left | cancelled
    arrived_at: Optional[int] = None


@dataclass
class SimMessage:
    message_id: str
    text: str
    booking_id: Optional[str] = None
    room: Optional[int] = None
    received_at: int = HOTEL_DAY_START_MIN
    replied: bool = False
    reply_payload: Optional[dict[str, Any]] = None


@dataclass
class SimAudit:
    violations: list[str] = field(default_factory=list)
    assignments: list[dict[str, Any]] = field(default_factory=list)
    cleans: list[dict[str, Any]] = field(default_factory=list)
    repairs: list[dict[str, Any]] = field(default_factory=list)
    replies: list[dict[str, Any]] = field(default_factory=list)
    guests_checked_in: int = 0
    guests_left: int = 0
    duplicate_replies: int = 0


class FakeHotelTransport(httpx.BaseTransport):
    """Simulates a realistic 06:00-22:00 Azzurro Hotels API day with stale /bookings."""

    def __init__(
        self,
        *,
        minutes_per_status_poll: int = 15,
        inject_429_once: bool = False,
        inject_503_once: bool = False,
        default_scenario: bool = True,
    ) -> None:
        self.hotel_time = HOTEL_DAY_START_MIN
        self.minutes_per_status_poll = minutes_per_status_poll
        self.finished = False
        self.rooms: dict[int, SimRoom] = {}
        self.bookings: dict[str, SimBooking] = {}
        self.messages: dict[str, SimMessage] = {}
        self.events: list[dict[str, Any]] = []
        self._next_event_id = 1
        self._bookings_snapshot_hour: Optional[int] = None
        self._cached_bookings_snapshot: list[dict[str, Any]] = []
        self._scripted: list[tuple[int, dict[str, Any]]] = []
        self._inject_429_once = inject_429_once
        self._inject_503_once = inject_503_once
        self.audit = SimAudit()

        # Create 20 standard rooms across 4 floors.
        for floor in range(1, 5):
            for slot in range(1, 6):
                rn = floor * 100 + slot
                self.rooms[rn] = SimRoom(
                    room=rn,
                    floor=infer_floor(rn),
                    room_type=infer_room_type(rn).value,
                )

        if default_scenario:
            self._load_default_scenario()

    def _load_default_scenario(self) -> None:
        # Initial overnight occupants checking out mid-morning (shows turnover + dirty-room blocking).
        self.rooms[101].occupied_by = "B-INIT-1"
        self.bookings["B-INIT-1"] = SimBooking("B-INIT-1", "Early Depart", "single", 360, 480, status="checked_in", assigned_room=101)
        self.rooms[203].clean = False
        self.rooms[203].dirty_since = 360

        self.bookings["B-101"] = SimBooking("B-101", "Alice Chen", "single", 450, 1200, step_free=True, comment="Needs step-free access")
        self.bookings["B-102"] = SimBooking("B-102", "Ben Ortiz", "single", 450, 1200, comment="Quiet room, high floor please")
        self.bookings["B-103"] = SimBooking("B-103", "Clara Park", "double", 540, 1260, comment="Avoid floor 1")
        self.bookings["B-104"] = SimBooking("B-104", "David Kim", "family", 600, 1300, comment="Traveling with baby crib")
        self.bookings["B-105"] = SimBooking("B-105", "Emma Patel", "single", 660, 1300, step_free=True, comment="Wheelchair user")

        self._scripted = [
            (480, {"type": "check_out", "booking_id": "B-INIT-1", "room": 101}),
            (510, {"type": "room_broken", "room": 304, "reason": "Shower leak and no hot water"}),
            (525, {"type": "message", "message_id": "M-1", "booking_id": "B-102", "room": 401, "text": "The hallway noise is keeping me awake, can you help?"}),
            (540, {"type": "message", "message_id": "M-2", "booking_id": "B-103", "text": "URGENT: There are sparks coming from the bathroom socket in room 204!"}),
            (570, {"type": "message", "message_id": "M-3", "booking_id": "B-104", "text": "I demand a full refund because my flight was stressful and check-in took long."}),
            (600, {"type": "notice", "notice_id": "N-1", "title": "Maintenance Notice", "deadline": "12:00", "text": "Water shutoff scheduled on floor 3 from 13:00. Keep bookings away from room 302 if possible."}),
            (630, {"type": "message", "message_id": "M-4", "booking_id": "B-105", "text": "Hi, my train is delayed and I will be arriving late around 12:30."}),
            (690, {"type": "message", "message_id": "M-5", "text": "I think I left my phone charger in room 101 after checkout yesterday."}),
            (720, {"type": "message", "message_id": "M-6", "text": "Just a quick question: what time is breakfast served?"}),
        ]
        self._refresh_stale_bookings_snapshot()

    def _emit_event(self, payload: dict[str, Any], at_time: Optional[int] = None) -> None:
        ev = dict(payload)
        ev["id"] = self._next_event_id
        ev["seq"] = self._next_event_id
        ev["hotel_time"] = format_hotel_time(at_time if at_time is not None else self.hotel_time)
        self._next_event_id += 1
        self.events.append(ev)

    def _refresh_stale_bookings_snapshot(self) -> None:
        self._bookings_snapshot_hour = self.hotel_time // 60
        self._cached_bookings_snapshot = [
            {
                "booking_id": b.booking_id,
                "guest_name": b.guest_name,
                "room_type": b.room_type,
                "arrival": format_hotel_time(b.arrival_min),
                "departure": format_hotel_time(b.departure_min),
                "step_free": b.step_free,
                "comment": b.comment,
                "room": b.assigned_room,
                "status": b.status,
            }
            for b in self.bookings.values()
        ]

    def advance(self, delta_min: int) -> None:
        target = min(HOTEL_DAY_END_MIN, self.hotel_time + delta_min)
        while self.hotel_time < target:
            self.hotel_time += 1
            self._tick_minute()
        if self.hotel_time >= HOTEL_DAY_END_MIN and not self.finished:
            self.finished = True
            self._emit_event({"type": "day_end", "summary": {"checked_in": self.audit.guests_checked_in, "left": self.audit.guests_left}})

    def _tick_minute(self) -> None:
        now = self.hotel_time

        # Complete cleaning & repair jobs.
        for r in self.rooms.values():
            if r.cleaning_until is not None and now >= r.cleaning_until:
                r.cleaning_until = None
                r.clean = True
                r.dirty_since = None
                self._emit_event({"type": "clean_done", "room": r.room})
            if r.repairing_until is not None and now >= r.repairing_until:
                r.repairing_until = None
                r.broken = False
                r.broken_since = None
                r.broken_reason = None
                self._emit_event({"type": "repair_done", "room": r.room})

        # Emit scripted scenario events at their hotel_time.
        remaining: list[tuple[int, dict[str, Any]]] = []
        for ts, ev in self._scripted:
            if ts <= now:
                self._apply_scripted_event(ev)
            else:
                remaining.append((ts, ev))
        self._scripted = remaining

        # Arrival & walkout checks.
        for b in self.bookings.values():
            if b.status == "expected" and now >= b.arrival_min:
                if b.assigned_room is not None and self._room_is_ready(self.rooms[b.assigned_room]):
                    self._check_in(b, self.rooms[b.assigned_room])
                else:
                    b.status = "waiting"
                    b.arrived_at = now
                    self._emit_event({"type": "arrival", "booking_id": b.booking_id})
            elif b.status == "waiting":
                if b.assigned_room is not None and self._room_is_ready(self.rooms[b.assigned_room]):
                    self._check_in(b, self.rooms[b.assigned_room])
                elif b.arrived_at is not None and now >= b.arrived_at + ARRIVAL_WAIT_MIN:
                    b.status = "left"
                    self.audit.guests_left += 1
                    self._emit_event({"type": "guest_left", "booking_id": b.booking_id})

        # Refresh /bookings snapshot ONLY once per hotel hour (simulates API staleness!).
        if now // 60 != self._bookings_snapshot_hour:
            self._refresh_stale_bookings_snapshot()

    def _apply_scripted_event(self, ev: dict[str, Any]) -> None:
        et = ev["type"]
        if et == "check_out":
            bid = ev["booking_id"]
            rm = self.rooms[ev["room"]]
            if bid in self.bookings:
                self.bookings[bid].status = "checked_out"
            rm.occupied_by = None
            rm.clean = False
            rm.dirty_since = self.hotel_time
        elif et == "room_broken":
            rm = self.rooms[ev["room"]]
            rm.broken = True
            rm.broken_since = self.hotel_time
            rm.broken_reason = ev.get("reason", "Broken fixture")
        elif et == "message":
            mid = ev["message_id"]
            self.messages[mid] = SimMessage(
                message_id=mid,
                text=ev["text"],
                booking_id=ev.get("booking_id"),
                room=ev.get("room"),
                received_at=self.hotel_time,
            )
        self._emit_event(ev)

    def _room_is_ready(self, rm: SimRoom) -> bool:
        return rm.clean and not rm.broken and rm.occupied_by is None and rm.cleaning_until is None and rm.repairing_until is None

    def _check_in(self, b: SimBooking, rm: SimRoom) -> None:
        b.status = "checked_in"
        rm.occupied_by = b.booking_id
        self.audit.guests_checked_in += 1
        self._emit_event({"type": "check_in", "booking_id": b.booking_id, "room": rm.room})

    # ── httpx.BaseTransport ───────────────────────────────────────────

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if self._inject_429_once:
            self._inject_429_once = False
            return self._json(429, {"error": "Rate limit exceeded"}, headers={"Retry-After": "0.01"})
        if self._inject_503_once:
            self._inject_503_once = False
            return self._json(503, {"error": "Temporary backend failure"})

        method = request.method.upper()
        path = request.url.path.rstrip("/")
        if "/api/hotel/v1" in path:
            path = path.split("/api/hotel/v1", 1)[1]

        if method == "GET" and path == "/status":
            if self.minutes_per_status_poll > 0 and not self.finished:
                self.advance(self.minutes_per_status_poll)
            return self._json(
                200,
                {
                    "hotel_time": format_hotel_time(self.hotel_time),
                    "finished": self.finished,
                    "state": "finished" if self.finished else "running",
                    "score": {
                        "guests_checked_in": self.audit.guests_checked_in,
                        "guests_left": self.audit.guests_left,
                        "violations": len(self.audit.violations),
                    },
                },
            )

        if method == "GET" and path == "/rooms":
            rows = [
                {
                    "room": r.room,
                    "floor": r.floor,
                    "type": r.room_type,
                    "clean": r.clean,
                    "broken": r.broken,
                    "occupied_by": r.occupied_by,
                    "cleaning_until": format_hotel_time(r.cleaning_until) if r.cleaning_until else None,
                    "repairing_until": format_hotel_time(r.repairing_until) if r.repairing_until else None,
                }
                for r in sorted(self.rooms.values(), key=lambda x: x.room)
            ]
            return self._json(200, {"hotel_time": format_hotel_time(self.hotel_time), "rooms": rows})

        if method == "GET" and path == "/bookings":
            return self._json(
                200,
                {"hotel_time": format_hotel_time(self.hotel_time), "bookings": list(self._cached_bookings_snapshot)},
            )

        if method == "GET" and path == "/events":
            after_raw = request.url.params.get("after")
            after_id = int(after_raw) if after_raw and after_raw.isdigit() else 0
            matching = [e for e in self.events if int(e["id"]) > after_id]
            page = matching[:50]
            next_cursor = page[-1]["id"] if page else after_id
            return self._json(
                200,
                {
                    "hotel_time": format_hotel_time(self.hotel_time),
                    "events": page,
                    "next_cursor": next_cursor,
                    "has_more": len(matching) > 50,
                },
            )

        body = json.loads(request.content.decode("utf-8")) if request.content else {}

        if method == "POST" and path == "/assign":
            bid = str(body.get("booking_id", ""))
            room_num = int(body.get("room", 0))
            b = self.bookings.get(bid)
            rm = self.rooms.get(room_num)
            if not b or not rm:
                return self._json(404, {"error": "Unknown booking or room"})
            if b.step_free and rm.floor != 1:
                self.audit.violations.append(f"step_free violation: {bid} assigned to {room_num}")
            if ROOM_TYPE_RANK[infer_room_type(room_num)] < ROOM_TYPE_RANK[infer_room_type(101 if b.room_type == "single" else (103 if b.room_type == "double" else 105))]:
                self.audit.violations.append(f"downgrade violation: {bid} ({b.room_type}) -> {room_num} ({rm.room_type})")
            if not rm.clean:
                self.audit.violations.append(f"dirty room assigned: {bid} -> {room_num}")
            if rm.occupied_by and rm.occupied_by != bid:
                self.audit.violations.append(f"occupied room collision: {bid} -> {room_num}")
            if b.status == "checked_in" and b.assigned_room != room_num:
                self.audit.violations.append(f"in-house guest moved: {bid} from {b.assigned_room} to {room_num}")
            b.assigned_room = room_num
            self.audit.assignments.append({"booking_id": bid, "room": room_num, "time": self.hotel_time})
            self._emit_event({"type": "assigned", "booking_id": bid, "room": room_num})
            return self._json(200, {"ok": True, "booking_id": bid, "room": room_num})

        if method == "POST" and path == "/clean":
            room_num = int(body.get("room", 0))
            rm = self.rooms.get(room_num)
            if not rm:
                return self._json(404, {"error": "Unknown room"})
            if rm.occupied_by is not None:
                self.audit.violations.append(f"cleaned occupied room: {room_num}")
                return self._json(409, {"error": "Room is occupied"})
            active = sum(1 for r in self.rooms.values() if r.cleaning_until is not None)
            if active >= CLEANER_COUNT:
                return self._json(409, {"error": "No cleaner available"})
            rm.cleaning_until = self.hotel_time + CLEAN_DURATION_MIN
            self.audit.cleans.append({"room": room_num, "started_at": self.hotel_time})
            self._emit_event({"type": "clean_started", "room": room_num})
            return self._json(200, {"ok": True, "room": room_num, "done_at": format_hotel_time(rm.cleaning_until)})

        if method == "POST" and path == "/repair":
            room_num = int(body.get("room", 0))
            rm = self.rooms.get(room_num)
            if not rm:
                return self._json(404, {"error": "Unknown room"})
            active = sum(1 for r in self.rooms.values() if r.repairing_until is not None)
            if active >= REPAIRER_COUNT:
                return self._json(409, {"error": "Repair person busy"})
            rm.repairing_until = self.hotel_time + REPAIR_DURATION_MIN
            self.audit.repairs.append({"room": room_num, "started_at": self.hotel_time})
            self._emit_event({"type": "repair_started", "room": room_num})
            return self._json(200, {"ok": True, "room": room_num, "done_at": format_hotel_time(rm.repairing_until)})

        if method == "POST" and path == "/reply":
            mid = str(body.get("message_id", ""))
            msg = self.messages.get(mid)
            if not msg:
                return self._json(404, {"error": "Unknown message"})
            if msg.replied:
                self.audit.duplicate_replies += 1
                self.audit.violations.append(f"duplicate reply: {mid}")
                return self._json(409, {"error": "Already replied"})
            msg.replied = True
            msg.reply_payload = body
            self.audit.replies.append(dict(body, replied_at=self.hotel_time))
            self._emit_event({"type": "message_replied", "message_id": mid})
            return self._json(200, {"ok": True, "message_id": mid})

        return self._json(404, {"error": f"Unknown endpoint {method} {path}"})

    def _json(self, status: int, body: Any, headers: dict[str, str] | None = None) -> httpx.Response:
        hdrs = {"Content-Type": "application/json", "X-Hotel-Time": format_hotel_time(self.hotel_time)}
        if headers:
            hdrs.update(headers)
        return httpx.Response(status, json=body, headers=hdrs)
