"""Live hotel state store and event reducer with stale-snapshot reconciliation."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Optional

from hotel_runner.comments import parse_booking_comment
from hotel_runner.models import (
    ARRIVAL_WAIT_MIN,
    CLEAN_DURATION_MIN,
    CLEAN_SLA_MIN,
    HOTEL_DAY_END_MIN,
    HOTEL_DAY_START_MIN,
    MESSAGE_SLA_MIN,
    REPAIR_DURATION_MIN,
    REPAIR_SLA_MIN,
    SAFETY_MESSAGE_SLA_MIN,
    Booking,
    BookingStatus,
    FloorCapRule,
    GuestMessage,
    HotelEvent,
    Notice,
    Room,
    RoomHold,
    ROOM_TYPE_RANK,
    RoomType,
    SLAWarning,
    StaffJob,
    coerce_room_number,
    format_hotel_time,
    infer_floor,
    infer_room_type,
    normalize_room_type,
    parse_hotel_time,
)

_SAFETY_QUICK_RE = re.compile(
    r"\b(?:spark|sparks|sparking|fire|smoke|gas|leak|burning|shock|electr|exposed wire|"
    r"broken glass|glass on floor|slip|slipped|fall|fell|injur|hurt|bleed|blood|"
    r"trapped|locked in|can't get out|emergency|ambulance|heart|faint|unconscious|"
    r"threat|assault|weapon|carbon monoxide|flood(?:ing)?.*outlet|mold|"
    r"fuego|humo|olor a quemado|chispa|vidrio roto|incendie|fumée|feuer|rauch|fuoco|fumo)\b",
    re.IGNORECASE,
)

_NOTICE_FLOOR_RE = re.compile(r"\bfloor\s*([1-4])\b", re.IGNORECASE)
_NOTICE_ROOM_RE = re.compile(r"\b([1-4]0[1-5])\b", re.IGNORECASE)
_MSG_EXPLICIT_ROOM_RE = re.compile(r"\broom\s*([1-4]0[1-5])\b", re.IGNORECASE)
_NOTICE_DEADLINE_RE = re.compile(r"\b(?:by|before|deadline|at)\s+(\d{1,2}:\d{2}(?:\s*(?:am|pm))?)\b", re.IGNORECASE)
_NOTICE_UNTIL_RE = re.compile(r"\buntil\s+(\d{1,2}:\d{2}(?:\s*(?:am|pm))?)\b", re.IGNORECASE)
_NOTICE_FOR_HOURS_RE = re.compile(
    r"\bfor\s+(one|two|three|four|\d+)\s*(hours?|hrs?|minutes?|mins?)\b",
    re.IGNORECASE,
)
_NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4}
_REPAIRABLE_PROBLEM_RE = re.compile(
    r"\b(?:broken|not\s+working|doesn(?:'|o)?t\s+work|stopped\s+working|won(?:'|o)?t\s+(?:turn|work|flush|lock|close|open)|"
    r"leak(?:s|ing|y)?|dripping|no\s+hot\s+water|cold\s+water|shower|toilet|sink|drain|clogged|"
    r"ac\b|a/c|air\s+cond|heating|heater|radiator|thermostat|light(?:s)?\s+(?:out|flicker|broken)|"
    r"outlet|socket|plug|power\s+socket|burning\s+smell|spark|fridge|kettle|lock|door\s+jam|window\s+stuck|"
    r"ducha|no\s+funciona|arreglar\w*|poca\s+agua|calefacci[oó]n|aire\s+acondicionado|inodoro|enchufe|"
    r"douche|ne\s+marche\s+pas|fonctionne\s+pas|dusche|funktioniert\s+nicht|doccia|non\s+funziona)\b",
    re.IGNORECASE,
)
_NOTICE_WITHIN_RE = re.compile(r"\bwithin\s+(\d{1,3})\s*(?:min|mins|minutes)\b", re.IGNORECASE)
_LIFT_STOPS_AT_RE = re.compile(
    r"\b(?:stops?\s+at|only\s+goes?\s+(?:up\s+)?to|only\s+serves?\s+(?:up\s+to\s+)?|"
    r"goes?\s+no\s+higher\s+than|max(?:imum)?\s+floor|nothing\s+above)\s+"
    r"(?:the\s+)?(?:floor\s*([1-4])|([1-4])(?:st|nd|rd|th)\s+floor)\b",
    re.IGNORECASE,
)
_LIFT_CHILDREN_RE = re.compile(
    r"\b(?:child|children|kid|kids|baby|babies|toddler|stroller|pushchair|buggy|family|families)\b",
    re.IGNORECASE,
)
_CHILD_MENTION_RE = re.compile(
    r"\b(?:baby|babies|infant|toddler|newborn|child|children|kid|kids|stroller|pushchair|buggy|crib|cot|"
    r"with\s+(?:my|our)\s+(?:son|daughter))\b",
    re.IGNORECASE,
)
_NEGATED_CHILD_RE = re.compile(
    r"\b(?:no\s+(?:children|kids|baby|babies|stroller)|without\s+(?:children|kids|baby|babies)|adults?\s+only)\b",
    re.IGNORECASE,
)
_COMMON_AREA_SAFETY_RE = re.compile(
    r"\b(?:stairs|stairwell|staircase|corridor|hallway|lobby|reception|front\s+desk|"
    r"lift|elevator|car\s*park|parking|outside|street|pavement|sidewalk|garden|pool|"
    r"restaurant|breakfast\s+area|bar|lounge|gym)\b",
    re.IGNORECASE,
)
_RESOLVED_ISSUE_RE = re.compile(
    r"\b(?:is|are|was|it's|its|seems|working|running)\s+(?:now\s+)?"
    r"(?:fine|good|ok|okay|sorted|fixed|resolved|working|back\s+to\s+normal)(?:\s+now)?\b|"
    r"\bno\s+longer\s+(?:broken|leaking|cold|hot|noisy|an\s+issue)\b|"
    r"\bfixed\s+now\b|\ball\s+good\s+now\b",
    re.IGNORECASE,
)
_EARLY_MSG_RE = re.compile(
    r"\b(?:early\s+check|arrive\s+early|check\s+in\s+early|coming\s+early|"
    r"sooner\s+than\s+(?:planned|expected|booked|scheduled)|"
    r"earlier\s+than\s+(?:planned|expected|booked|scheduled)|"
    r"already\s+in\s+town|get\s+in(?:to\s+(?:the|my|our)\s+room)?\s+(?:sooner|earlier))\b",
    re.IGNORECASE,
)


def _coerce_children(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, str) and value.strip().isdigit():
        return max(0, int(value.strip()))
    return None


def _has_active_repairable_issue(text: str) -> bool:
    """Return True if any clause describes an active (unresolved) room defect."""
    for clause in re.split(r"[.!?;]+", text or ""):
        c = clause.strip()
        if not c or _RESOLVED_ISSUE_RE.search(c):
            continue
        if _REPAIRABLE_PROBLEM_RE.search(c):
            return True
    return False


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "required", "needed", "step_free"}
    return bool(value)


def _normalize_booking_status(raw: Any) -> Optional[BookingStatus]:
    if not isinstance(raw, str):
        return None
    s = raw.strip().lower().replace("-", "_").replace(" ", "_")
    mapping = {
        "expected": BookingStatus.EXPECTED,
        "pending": BookingStatus.EXPECTED,
        "booked": BookingStatus.EXPECTED,
        "confirmed": BookingStatus.EXPECTED,
        "upcoming": BookingStatus.EXPECTED,
        "assigned": BookingStatus.EXPECTED,
        "waiting": BookingStatus.WAITING,
        "arrived": BookingStatus.WAITING,
        "at_desk": BookingStatus.WAITING,
        "checked_in": BookingStatus.CHECKED_IN,
        "checkin": BookingStatus.CHECKED_IN,
        "in_house": BookingStatus.CHECKED_IN,
        "staying": BookingStatus.CHECKED_IN,
        "occupied": BookingStatus.CHECKED_IN,
        "checked_out": BookingStatus.CHECKED_OUT,
        "checkout": BookingStatus.CHECKED_OUT,
        "departed": BookingStatus.CHECKED_OUT,
        "completed": BookingStatus.CHECKED_OUT,
        "cancelled": BookingStatus.CANCELLED,
        "canceled": BookingStatus.CANCELLED,
        "left": BookingStatus.LEFT,
        "no_show": BookingStatus.LEFT,
        "walked": BookingStatus.LEFT,
        "walkout": BookingStatus.LEFT,
    }
    return mapping.get(s)


def _extract_comment(data: dict[str, Any]) -> str:
    for key in ("comment", "comments", "notes", "note", "special_requests", "request"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, list):
            joined = "; ".join(str(x).strip() for x in val if str(x).strip())
            if joined:
                return joined
    return ""


@dataclass(slots=True)
class RunMetrics:
    events_processed: int = 0
    duplicate_events_skipped: int = 0
    assignments_made: int = 0
    upgrades_given: int = 0
    moves_made: int = 0
    in_house_moves_made: int = 0
    arrivals_served: int = 0
    guests_left: int = 0
    cleans_dispatched: int = 0
    cleans_completed: int = 0
    cleans_sla_breached: int = 0
    max_clean_wait_min: int = 0
    repairs_dispatched: int = 0
    repairs_completed: int = 0
    repairs_sla_breached: int = 0
    max_repair_wait_min: int = 0
    replies_sent: int = 0
    replies_sla_breached: int = 0
    safety_replies_sent: int = 0
    safety_replies_breached: int = 0
    escalations_sent: int = 0
    notices_received: int = 0
    constraint_violations: int = 0
    manual_overrides_applied: int = 0
    action_errors: int = 0
    recent_actions: list[str] = field(default_factory=list)


class StateStore:
    """Single-threaded authoritative store reconciling /events and stale /bookings."""

    def __init__(self) -> None:
        self.hotel_time: int = HOTEL_DAY_START_MIN
        self.day_finished: bool = False
        self.status_payload: dict[str, Any] = {}
        self.cursor: Optional[str | int] = None
        self.last_bookings_refresh: Optional[int] = None
        self.last_rooms_refresh: Optional[int] = None

        self.rooms: dict[int, Room] = {}
        self.bookings: dict[str, Booking] = {}
        self.messages: dict[str, GuestMessage] = {}
        self.notices: dict[str, Notice] = {}

        self.active_clean_jobs: dict[int, StaffJob] = {}
        self.active_repair_jobs: dict[int, StaffJob] = {}
        self.active_room_holds: dict[int, RoomHold] = {}
        self.active_floor_caps: list[FloorCapRule] = []
        self.message_reported_broken_rooms: set[int] = set()
        self.cleaners_blocked_until: Optional[int] = None
        self.repairers_blocked_until: Optional[int] = None
        self.rejected_assignments: dict[tuple[str, int], int] = {}  # (booking_id, room) -> retry_after_min
        self.needs_rooms_refresh: bool = False
        self.needs_bookings_refresh: bool = False
        self._cancelled_bookings: dict[str, int] = {}  # booking_id -> cancel occurred_at

        self.seen_event_ids: set[str] = set()
        self.event_seq: int = 0
        self.metrics = RunMetrics()

    # ── Time & job rollover ───────────────────────────────────────────

    def advance_time(self, new_time: Optional[int]) -> list[str]:
        """Update hotel_time monotonically and complete elapsed local job timers."""
        completed: list[str] = []
        if new_time is not None and new_time > self.hotel_time:
            self.hotel_time = new_time

        for room_num, job in list(self.active_clean_jobs.items()):
            if self.hotel_time >= job.ends_at:
                completed.append(f"clean_timer_elapsed:{room_num}")
                room = self.rooms.get(room_num)
                if room:
                    room.cleaning_until = None
                del self.active_clean_jobs[room_num]
                # Force an immediate /rooms sync so we never re-clean a finished room.
                self.needs_rooms_refresh = True

        for room_num, job in list(self.active_repair_jobs.items()):
            if self.hotel_time >= job.ends_at:
                completed.append(f"repair_timer_elapsed:{room_num}")
                room = self.rooms.get(room_num)
                if room:
                    room.repairing_until = None
                del self.active_repair_jobs[room_num]
                self.needs_rooms_refresh = True

        # Expire completed notice room holds once the inspection/closure window ends.
        for room_num, hold in list(self.active_room_holds.items()):
            if self.hotel_time >= hold.end_at:
                completed.append(f"room_hold_expired:{room_num}")
                del self.active_room_holds[room_num]

        if self.active_floor_caps:
            self.active_floor_caps = [
                cap for cap in self.active_floor_caps
                if cap.end_at is None or self.hotel_time < cap.end_at
            ]

        if self.cleaners_blocked_until is not None and self.hotel_time >= self.cleaners_blocked_until:
            self.cleaners_blocked_until = None
        if self.repairers_blocked_until is not None and self.hotel_time >= self.repairers_blocked_until:
            self.repairers_blocked_until = None
        for key, retry_at in list(self.rejected_assignments.items()):
            if self.hotel_time >= retry_at:
                del self.rejected_assignments[key]

        if self.hotel_time >= HOTEL_DAY_END_MIN:
            # Let /status confirm completion, but keep UI aware we're at end-of-day.
            pass
        return completed

    def record_action_log(self, summary: str) -> None:
        stamp = format_hotel_time(self.hotel_time)
        self.metrics.recent_actions.append(f"[{stamp}] {summary}")
        if len(self.metrics.recent_actions) > 40:
            self.metrics.recent_actions = self.metrics.recent_actions[-40:]

    # ── Snapshot ingestion ────────────────────────────────────────────

    def apply_status(self, payload: dict[str, Any]) -> None:
        self.status_payload = payload
        ht = parse_hotel_time(payload)
        if ht is not None:
            self.advance_time(ht)

        state_str = str(payload.get("state") or payload.get("status") or "").lower()
        if (
            bool(payload.get("finished"))
            or bool(payload.get("day_finished"))
            or bool(payload.get("done"))
            or bool(payload.get("completed"))
            or bool(payload.get("day_ended"))
            or state_str in {"finished", "done", "completed", "ended", "closed", "over"}
        ):
            self.day_finished = True

    def apply_rooms_snapshot(self, rows: list[dict[str, Any]]) -> None:
        self.last_rooms_refresh = self.hotel_time
        self.needs_rooms_refresh = False
        for row in rows:
            room_num = coerce_room_number(
                row.get("room") or row.get("room_number") or row.get("number") or row.get("id")
            )
            if room_num is None:
                continue

            existing = self.rooms.get(room_num)
            floor = int(row.get("floor") or infer_floor(room_num))
            raw_type = row.get("type") or row.get("room_type") or row.get("category")
            room_type = normalize_room_type(raw_type, room_num)

            status_str = str(row.get("status") or "").strip().lower()
            clean = self._infer_room_clean(row, status_str, existing.clean if existing else True)
            broken = self._infer_room_broken(row, status_str, existing.broken if existing else False)
            # Don't let a plain GET /rooms snapshot clear a message-reported broken room
            # before a repair has actually been dispatched/completed.
            if room_num in self.message_reported_broken_rooms:
                broken = True
            out_of_order = bool(row.get("out_of_order")) or status_str in {"out_of_order", "closed", "ooo"}
            occupied_by = self._infer_occupant(row)

            # Don't let stale room snapshot erase an active local timer before completion.
            cleaning_until = existing.cleaning_until if existing else None
            if clean and room_num in self.active_clean_jobs:
                self._mark_clean_done(room_num)
                cleaning_until = None
            elif row.get("cleaning_until") is not None:
                cleaning_until = parse_hotel_time(row.get("cleaning_until"))

            repairing_until = existing.repairing_until if existing else None
            if not broken and room_num in self.active_repair_jobs and room_num not in self.message_reported_broken_rooms:
                self._mark_repair_done(room_num)
                repairing_until = None
            elif row.get("repairing_until") is not None:
                repairing_until = parse_hotel_time(row.get("repairing_until"))

            dirty_since = existing.dirty_since if existing else None
            if not clean:
                if dirty_since is None:
                    dirty_since = parse_hotel_time(row.get("dirty_since")) or self.hotel_time
            else:
                dirty_since = None

            broken_since = existing.broken_since if existing else None
            if broken:
                if broken_since is None:
                    broken_since = parse_hotel_time(row.get("broken_since")) or self.hotel_time
            else:
                broken_since = None

            attrs = set(existing.attributes) if existing else set()
            for key in ("attributes", "tags", "features"):
                vals = row.get(key)
                if isinstance(vals, list):
                    attrs.update(str(v).strip().lower() for v in vals if str(v).strip())
            if row.get("quiet") is True:
                attrs.add("quiet")
            if row.get("noisy") is True:
                attrs.add("noisy")

            self.rooms[room_num] = Room(
                room=room_num,
                floor=floor,
                room_type=room_type,
                clean=clean,
                broken=broken,
                out_of_order=out_of_order,
                occupied_by=occupied_by,
                reserved_by=existing.reserved_by if existing else None,
                cleaning_until=cleaning_until,
                repairing_until=repairing_until,
                dirty_since=dirty_since,
                broken_since=broken_since,
                broken_reason=(
                    row.get("broken_reason")
                    or row.get("issue")
                    or (existing.broken_reason if existing and broken else None)
                ),
                broken_safety=existing.broken_safety if existing and broken else False,
                attributes=attrs,
                last_event_seq=existing.last_event_seq if existing else 0,
                raw=row,
            )

        self._rebuild_reservations()
        # Ground-truth sync: if the server reports room.occupied_by == booking_id,
        # that guest is physically in-house even if no separate check_in event arrived.
        for room in self.rooms.values():
            if not room.occupied_by:
                continue
            b = self.bookings.get(room.occupied_by)
            if b is not None and b.status in (BookingStatus.EXPECTED, BookingStatus.WAITING):
                b.status = BookingStatus.CHECKED_IN
                b.checked_in_at = b.checked_in_at or self.hotel_time
                b.assigned_room = room.room
                self.event_seq += 1
                b.status_seq = self.event_seq
                b.room_seq = self.event_seq
                self.metrics.arrivals_served += 1

    def apply_bookings_snapshot(self, rows: list[dict[str, Any]]) -> None:
        """Reconcile a potentially stale hourly GET /bookings snapshot without clobbering events."""
        self.last_bookings_refresh = self.hotel_time
        self.needs_bookings_refresh = False
        for row in rows:
            bid = str(row.get("booking_id") or row.get("id") or "").strip()
            if not bid:
                continue

            existing = self.bookings.get(bid)
            arrival_min = parse_hotel_time(
                row.get("arrival") or row.get("arrival_time") or row.get("check_in") or row.get("checkin_time")
            )
            departure_min = parse_hotel_time(
                row.get("departure") or row.get("departure_time") or row.get("check_out") or row.get("checkout_time")
            )
            room_type = normalize_room_type(
                row.get("room_type") or row.get("type") or row.get("requested_type") or row.get("category")
            )
            step_free = _truthy(
                row.get("step_free")
                or row.get("needs_step_free")
                or row.get("accessible")
                or row.get("wheelchair")
            )
            children = _coerce_children(row.get("children"))
            comment = _extract_comment(row)
            assigned_room = coerce_room_number(row.get("room") or row.get("assigned_room"))
            snap_status = _normalize_booking_status(row.get("status") or row.get("state"))
            guest_name = str(row.get("guest_name") or row.get("guest") or row.get("name") or "Guest")
            vip = _truthy(row.get("vip"))

            if existing is None:
                constraints = parse_booking_comment(comment)
                if constraints.requires_step_free:
                    step_free = True
                self.bookings[bid] = Booking(
                    booking_id=bid,
                    guest_name=guest_name,
                    room_type=room_type,
                    arrival_min=arrival_min if arrival_min is not None else self.hotel_time,
                    departure_min=departure_min,
                    step_free=step_free,
                    children=children or 0,
                    comment=comment,
                    assigned_room=assigned_room,
                    status=snap_status or BookingStatus.EXPECTED,
                    vip=vip,
                    constraints=constraints,
                    raw=row,
                )
            else:
                # Enrich static metadata only; never overwrite newer event-driven transitions.
                if existing.departure_min is None and departure_min is not None:
                    existing.departure_min = departure_min
                if existing.guest_name == "Guest" and guest_name != "Guest":
                    existing.guest_name = guest_name
                if not existing.room_type_confirmed:
                    existing.room_type = room_type
                    existing.room_type_confirmed = True
                elif existing.room_type == RoomType.SINGLE and room_type != RoomType.SINGLE and not existing.raw.get("room_type"):
                    existing.room_type = room_type
                    existing.room_type_confirmed = True
                if vip:
                    existing.vip = True
                if children is not None and children > existing.children:
                    existing.children = children
                if step_free and not existing.step_free:
                    existing.step_free = True
                    existing.constraints.requires_step_free = True
                    existing.constraints.required_floor = 1
                if existing.comment_seq == 0 and comment and comment != existing.comment:
                    existing.comment = comment
                    existing.constraints = parse_booking_comment(comment)
                    if existing.constraints.requires_step_free:
                        existing.step_free = True
                if existing.room_seq == 0 and assigned_room is not None and existing.assigned_room is None:
                    existing.assigned_room = assigned_room
                if existing.status_seq == 0 and snap_status is not None:
                    existing.status = snap_status
                if arrival_min is not None and existing.status == BookingStatus.EXPECTED:
                    existing.arrival_min = arrival_min
                existing.raw = row

        self._rebuild_reservations()

    # ── Event reducer ─────────────────────────────────────────────────

    def apply_event(self, raw_event: dict[str, Any]) -> str:
        """Apply a single event from GET /events idempotently. Returns normalized action tag."""
        raw_id = raw_event.get("event_id") or raw_event.get("id") or raw_event.get("seq")
        event_id = str(raw_id) if raw_id is not None else f"anon-{self.event_seq + 1}"
        if event_id in self.seen_event_ids:
            self.metrics.duplicate_events_skipped += 1
            return "duplicate"
        self.seen_event_ids.add(event_id)
        self.event_seq += 1
        self.metrics.events_processed += 1

        raw_type = str(raw_event.get("type") or raw_event.get("event_type") or raw_event.get("kind") or "unknown").strip().lower()
        event_type = raw_type.replace(".", "_").replace("-", "_")
        event_time = parse_hotel_time(
            raw_event.get("occurred_at")
            or raw_event.get("hotel_time")
            or raw_event.get("time")
            or raw_event.get("at")
            or raw_event.get("timestamp")
        )
        if event_time is not None:
            self.advance_time(event_time)
        effective_time = event_time if event_time is not None else self.hotel_time

        nested = raw_event.get("data") or raw_event.get("payload")
        if isinstance(nested, dict):
            # Keep event envelope fields (like `type: "booking.changed"`) from polluting payload fields.
            data: dict[str, Any] = dict(nested)
        else:
            data = dict(raw_event)

        event = HotelEvent(
            event_id=event_id,
            event_type=event_type,
            hotel_time=effective_time,
            seq=self.event_seq,
            payload=data,
            raw=raw_event,
        )

        # Lifecycle events
        if event_type in {"day_end", "day_ended", "day_finished", "finished", "day_complete", "day_completed", "complete", "completed", "score", "summary"}:
            self.day_finished = True
            if isinstance(data, dict) and data:
                self.status_payload.setdefault("final_event", data)
            return "day_finished"

        # Notice events
        if "notice" in event_type or event_type in {"alert", "announcement", "memo", "deadline_notice"}:
            self._reduce_notice(event)
            return "notice"

        # Message events
        if event_type in {"message", "message_received", "message_created", "guest_message", "new_message", "complaint", "inquiry"} or event_type.endswith("_message"):
            self._reduce_message(event)
            return "message"
        if event_type in {"message_replied", "reply", "reply_sent"}:
            mid = str(data.get("message_id") or data.get("id") or "")
            if mid and mid in self.messages:
                self.messages[mid].replied = True
                self.messages[mid].replied_at = effective_time
            return "message_replied"

        # Booking / arrival / departure events
        if event_type in {"booking", "booking_created", "new_booking", "booking_updated", "booking_modified", "booking_changed"}:
            self._reduce_booking_upsert(event)
            return "booking_upsert"
        if event_type in {"booking_cancelled", "booking_canceled", "cancellation", "cancel"}:
            self._reduce_booking_status(event, BookingStatus.CANCELLED)
            return "booking_cancelled"
        if event_type in {"assigned", "room_assigned", "booking_assigned"}:
            self._reduce_assigned(event)
            return "assigned"
        if event_type in {"arrival", "guest_arrived", "guest_waiting", "arrived"}:
            self._reduce_arrival(event)
            return "arrival"
        if event_type in {"check_in", "checkin", "checked_in", "guest_checked_in", "guest_check_in"}:
            self._reduce_check_in(event)
            return "check_in"
        if event_type in {"check_out", "checkout", "checked_out", "departure", "guest_departed", "guest_checked_out", "guest_check_out"}:
            self._reduce_check_out(event)
            return "check_out"
        if event_type in {"guest_left", "left", "no_show", "guest_no_show", "walkout", "walked", "guest_walked"}:
            self._reduce_guest_left(event)
            return "guest_left"

        # Room cleaning & repair events
        if event_type in {"room_dirty", "dirty", "needs_cleaning", "cleaning_needed", "cleaning_requested"}:
            self._reduce_room_dirty(event)
            return "room_dirty"
        if event_type in {"clean_started", "cleaning_started", "cleaner_dispatched"}:
            room_num = coerce_room_number(data.get("room") or data.get("room_number"))
            if room_num is not None:
                self.record_clean_dispatched(room_num, dispatched_by="event")
            return "clean_started"
        if event_type in {
            "clean_done",
            "clean_finished",
            "clean_complete",
            "clean_completed",
            "cleaning_done",
            "cleaning_finished",
            "cleaning_complete",
            "cleaning_completed",
            "cleaned",
            "room_cleaned",
            "room_clean",
        }:
            room_num = coerce_room_number(data.get("room") or data.get("room_number"))
            if room_num is not None:
                self._mark_clean_done(room_num)
            return "clean_done"
        if event_type in {
            "room_broken",
            "broken",
            "damage",
            "room_damaged",
            "fault",
            "room_fault",
            "room_problem",
            "room_issue",
            "issue_reported",
            "repair_needed",
            "repair_requested",
            "maintenance_needed",
            "problem",
            "issue",
        }:
            self._reduce_room_broken(event)
            return "room_broken"
        if event_type in {"repair_started", "repair_dispatched", "maintenance_started"}:
            room_num = coerce_room_number(data.get("room") or data.get("room_number"))
            if room_num is not None:
                self.record_repair_dispatched(room_num, dispatched_by="event")
            return "repair_started"
        if event_type in {
            "repair_done",
            "repair_finished",
            "repair_complete",
            "repair_completed",
            "maintenance_done",
            "maintenance_finished",
            "repaired",
            "room_repaired",
            "room_fixed",
            "fixed",
        }:
            room_num = coerce_room_number(data.get("room") or data.get("room_number"))
            if room_num is not None:
                self._mark_repair_done(room_num)
            return "repair_done"
        if event_type in {"room_updated", "room_status", "room_changed"}:
            self.apply_rooms_snapshot([data])
            return "room_updated"

        # Unknown event: surface as informational notice so operator doesn't miss surprises.
        notice_id = f"event-{event_id}"
        if notice_id not in self.notices:
            self.notices[notice_id] = Notice(
                notice_id=notice_id,
                title=f"Unhandled event: {event_type}",
                text=str(data.get("text") or data.get("message") or data),
                received_at=effective_time,
                severity="info",
                raw=raw_event,
            )
        return f"unknown:{event_type}"

    # ── Confirmed local action hooks ──────────────────────────────────

    def record_assignment(
        self,
        booking_id: str,
        room_num: int,
        *,
        reason: str = "",
        operator_override: bool = False,
    ) -> None:
        booking = self.bookings.get(booking_id)
        room = self.rooms.get(room_num)
        self.metrics.assignments_made += 1
        if operator_override:
            self.metrics.manual_overrides_applied += 1

        if booking:
            prev_room = booking.assigned_room
            if prev_room is not None and prev_room != room_num:
                self.metrics.moves_made += 1
                booking.move_count += 1
                if reason:
                    booking.move_reasons.append(reason)
                if booking.is_active_in_house:
                    self.metrics.in_house_moves_made += 1
                    # Sync /rooms next tick so the vacated room's dirty status is caught immediately.
                    self.needs_rooms_refresh = True
                old_room = self.rooms.get(prev_room)
                if old_room and old_room.reserved_by == booking_id:
                    old_room.reserved_by = None
                if old_room and old_room.occupied_by == booking_id:
                    old_room.occupied_by = None
                    if room:
                        room.occupied_by = booking_id

            booking.assigned_room = room_num
            self.event_seq += 1
            booking.room_seq = self.event_seq

            if room:
                room.reserved_by = booking_id
                if ROOM_TYPE_RANK[room.room_type] > ROOM_TYPE_RANK[booking.room_type]:
                    self.metrics.upgrades_given += 1
                if booking.step_free and room.floor != 1:
                    self.metrics.constraint_violations += 1
                if ROOM_TYPE_RANK[room.room_type] < ROOM_TYPE_RANK[booking.room_type]:
                    self.metrics.constraint_violations += 1

        self._rebuild_reservations()
        suffix = f" ({reason})" if reason else ""
        self.record_action_log(f"ASSIGN {booking_id} -> {room_num}{suffix}")

    def record_clean_dispatched(self, room_num: int, *, reason: str = "", dispatched_by: str = "auto") -> None:
        room = self.rooms.get(room_num)
        if room is not None and room.is_occupied:
            self.metrics.constraint_violations += 1
        ends_at = self.hotel_time + CLEAN_DURATION_MIN
        self.active_clean_jobs[room_num] = StaffJob(
            kind="clean",
            room=room_num,
            started_at=self.hotel_time,
            ends_at=ends_at,
            reason=reason,
            dispatched_by=dispatched_by,
        )
        if room:
            room.cleaning_until = ends_at
        if dispatched_by != "event":
            self.metrics.cleans_dispatched += 1
            if dispatched_by == "override":
                self.metrics.manual_overrides_applied += 1
            self.record_action_log(f"CLEAN {room_num} (done ~{format_hotel_time(ends_at)})")

    def record_repair_dispatched(self, room_num: int, *, reason: str = "", dispatched_by: str = "auto") -> None:
        ends_at = self.hotel_time + REPAIR_DURATION_MIN
        self.active_repair_jobs[room_num] = StaffJob(
            kind="repair",
            room=room_num,
            started_at=self.hotel_time,
            ends_at=ends_at,
            reason=reason,
            dispatched_by=dispatched_by,
        )
        room = self.rooms.get(room_num)
        if room:
            room.repairing_until = ends_at
        if dispatched_by != "event":
            self.metrics.repairs_dispatched += 1
            if dispatched_by == "override":
                self.metrics.manual_overrides_applied += 1
            self.record_action_log(f"REPAIR {room_num} (done ~{format_hotel_time(ends_at)})")

    def record_reply_sent(
        self,
        message_id: str,
        text: str,
        topics: list[str],
        escalate: bool,
        *,
        dispatched_by: str = "auto",
    ) -> None:
        msg = self.messages.get(message_id)
        if msg:
            msg.replied = True
            msg.replied_at = self.hotel_time
            msg.reply_text = text
            msg.topics = topics
            msg.escalate = escalate
            deadline = msg.effective_deadline()
            if self.hotel_time > deadline:
                self.metrics.replies_sla_breached += 1
                if msg.safety_risk or "safety" in topics:
                    self.metrics.safety_replies_breached += 1
            if msg.safety_risk or "safety" in topics:
                self.metrics.safety_replies_sent += 1
        self.metrics.replies_sent += 1
        if escalate:
            self.metrics.escalations_sent += 1
        if dispatched_by == "override":
            self.metrics.manual_overrides_applied += 1
        esc = " [ESCALATE]" if escalate else ""
        self.record_action_log(f"REPLY {message_id} topics={topics}{esc}")

    # ── SLA warnings ──────────────────────────────────────────────────

    def compute_sla_warnings(self) -> list[SLAWarning]:
        warnings: list[SLAWarning] = []
        now = self.hotel_time

        for b in self.bookings.values():
            if not b.needs_room:
                continue
            if b.assigned_room is not None:
                room = self.rooms.get(b.assigned_room)
                if room and room.is_ready_for_assignment:
                    continue
            deadline = b.wait_deadline
            if deadline is None:
                continue
            remaining = deadline - now
            if b.status == BookingStatus.WAITING or remaining <= 45:
                sev = "breached" if remaining < 0 else ("critical" if remaining <= 15 else "warning")
                warnings.append(
                    SLAWarning(
                        category="arrival",
                        target_id=b.booking_id,
                        severity=sev,
                        deadline_min=deadline,
                        remaining_min=remaining,
                        summary=f"Arrival {b.booking_id} ({b.room_type.value}{', step-free' if b.step_free else ''}) needs room",
                    )
                )

        for r in self.rooms.values():
            if not r.clean and r.clean_deadline is not None:
                remaining = r.clean_deadline - now
                if remaining <= 90:
                    sev = "breached" if remaining < 0 else ("critical" if remaining <= 30 else "warning")
                    warnings.append(
                        SLAWarning(
                            category="clean",
                            target_id=str(r.room),
                            severity=sev,
                            deadline_min=r.clean_deadline,
                            remaining_min=remaining,
                            summary=f"Room {r.room} dirty (clean SLA)",
                        )
                    )
            if r.broken and r.repair_deadline is not None:
                remaining = r.repair_deadline - now
                if remaining <= 60 or r.broken_safety:
                    sev = "breached" if remaining < 0 else ("critical" if remaining <= 20 or r.broken_safety else "warning")
                    warnings.append(
                        SLAWarning(
                            category="repair",
                            target_id=str(r.room),
                            severity=sev,
                            deadline_min=r.repair_deadline,
                            remaining_min=remaining,
                            summary=f"Room {r.room} broken: {r.broken_reason or 'repair needed'}",
                        )
                    )

        for m in self.messages.values():
            if m.replied:
                continue
            deadline = m.effective_deadline()
            remaining = deadline - now
            if remaining <= 45 or m.safety_risk:
                sev = "breached" if remaining < 0 else ("critical" if remaining <= 15 or m.safety_risk else "warning")
                warnings.append(
                    SLAWarning(
                        category="message",
                        target_id=m.message_id,
                        severity=sev,
                        deadline_min=deadline,
                        remaining_min=remaining,
                        summary=f"Message {m.message_id}{' [SAFETY]' if m.safety_risk else ''}: {m.text[:45]}",
                    )
                )

        for n in self.notices.values():
            if n.acknowledged or n.deadline_min is None:
                continue
            remaining = n.deadline_min - now
            if remaining <= 60 or n.severity == "urgent":
                sev = "breached" if remaining < 0 else ("critical" if remaining <= 15 else "warning")
                warnings.append(
                    SLAWarning(
                        category="notice",
                        target_id=n.notice_id,
                        severity=sev,
                        deadline_min=n.deadline_min,
                        remaining_min=remaining,
                        summary=f"Notice: {n.title} - {n.text[:55]}",
                    )
                )

        warnings.sort(key=lambda w: (0 if w.severity == "breached" else (1 if w.severity == "critical" else 2), w.remaining_min))
        return warnings

    # ── Internal reducers ─────────────────────────────────────────────

    def _ensure_room(self, room_num: int) -> Room:
        room = self.rooms.get(room_num)
        if room is None:
            room = Room(
                room=room_num,
                floor=infer_floor(room_num),
                room_type=infer_room_type(room_num),
            )
            self.rooms[room_num] = room
        return room

    def _reduce_booking_upsert(self, event: HotelEvent) -> None:
        d = event.payload
        bid = str(d.get("booking_id") or d.get("id") or "").strip()
        if not bid:
            return
        existing = self.bookings.get(bid)
        comment = _extract_comment(d)
        constraints = parse_booking_comment(comment) if comment else (existing.constraints if existing else parse_booking_comment(""))
        step_free = _truthy(
            d.get("step_free") or d.get("needs_step_free") or d.get("accessible") or d.get("wheelchair")
        ) or constraints.requires_step_free
        if step_free:
            constraints.requires_step_free = True
            constraints.required_floor = 1

        arrival = parse_hotel_time(d.get("arrival") or d.get("arrival_time") or d.get("check_in"))
        departure = parse_hotel_time(d.get("departure") or d.get("departure_time") or d.get("check_out"))
        children = _coerce_children(d.get("children"))
        room_type_raw = d.get("room_type") or d.get("type") or d.get("requested_type")
        room_num = coerce_room_number(d.get("room") or d.get("assigned_room"))

        # Guard against out-of-order booking.created arriving after booking.cancelled.
        is_cancelled = bid in self._cancelled_bookings and (
            (event.hotel_time or self.hotel_time) <= self._cancelled_bookings[bid]
        )

        if existing is None:
            self.bookings[bid] = Booking(
                booking_id=bid,
                guest_name=str(d.get("guest_name") or d.get("guest") or d.get("name") or "Guest"),
                room_type=normalize_room_type(room_type_raw) if room_type_raw else RoomType.SINGLE,
                room_type_confirmed=bool(room_type_raw),
                arrival_min=arrival if arrival is not None else (event.hotel_time or self.hotel_time),
                departure_min=departure,
                step_free=step_free,
                children=children or 0,
                comment=comment,
                assigned_room=room_num,
                status=BookingStatus.CANCELLED if is_cancelled else (_normalize_booking_status(d.get("status")) or BookingStatus.EXPECTED),
                vip=_truthy(d.get("vip")),
                constraints=constraints,
                comment_seq=event.seq or self.event_seq,
                room_seq=(event.seq or self.event_seq) if room_num is not None else 0,
                status_seq=event.seq or self.event_seq,
                raw=event.raw,
            )
        else:
            if room_type_raw:
                existing.room_type = normalize_room_type(room_type_raw)
                existing.room_type_confirmed = True
            if arrival is not None:
                existing.arrival_min = arrival
            if departure is not None:
                existing.departure_min = departure
            if step_free:
                existing.step_free = True
            if children is not None:
                existing.children = children
            if comment:
                existing.comment = comment
                existing.constraints = constraints
                existing.comment_seq = event.seq or self.event_seq
            if room_num is not None and not is_cancelled:
                existing.assigned_room = room_num
                existing.room_seq = event.seq or self.event_seq
            st = _normalize_booking_status(d.get("status"))
            if st is not None and not (existing.status == BookingStatus.CANCELLED and is_cancelled):
                existing.status = st
                existing.status_seq = event.seq or self.event_seq
            if _truthy(d.get("vip")):
                existing.vip = True
        self._rebuild_reservations()

    def _reduce_booking_status(self, event: HotelEvent, status: BookingStatus) -> None:
        bid = str(event.payload.get("booking_id") or event.payload.get("id") or "").strip()
        if not bid:
            return
        if status == BookingStatus.CANCELLED:
            self._cancelled_bookings[bid] = max(
                self._cancelled_bookings.get(bid, -1),
                event.hotel_time or self.hotel_time,
            )
        booking = self.bookings.get(bid)
        if booking:
            if booking.assigned_room is not None:
                room = self.rooms.get(booking.assigned_room)
                if room:
                    if room.reserved_by == bid:
                        room.reserved_by = None
                    if room.occupied_by == bid:
                        room.occupied_by = None
            booking.status = status
            booking.status_seq = event.seq or self.event_seq
        self._rebuild_reservations()

    def _reduce_assigned(self, event: HotelEvent) -> None:
        bid = str(event.payload.get("booking_id") or "").strip()
        room_num = coerce_room_number(event.payload.get("room") or event.payload.get("room_number"))
        if not bid or room_num is None:
            return
        booking = self.bookings.get(bid)
        if booking:
            booking.assigned_room = room_num
            booking.room_seq = event.seq or self.event_seq
        self._rebuild_reservations()

    def _reduce_arrival(self, event: HotelEvent) -> None:
        bid = str(event.payload.get("booking_id") or "").strip()
        t = event.hotel_time or self.hotel_time
        booking = self.bookings.get(bid)
        if booking is None and bid:
            self._reduce_booking_upsert(event)
            booking = self.bookings.get(bid)
            # Refresh /bookings promptly so we pick up true room_type, step_free, and comments.
            self.needs_bookings_refresh = True
        if booking:
            if booking.status in (BookingStatus.EXPECTED, BookingStatus.WAITING):
                booking.status = BookingStatus.WAITING
                booking.arrived_at = booking.arrived_at or t
                booking.status_seq = event.seq or self.event_seq

    def _reduce_check_in(self, event: HotelEvent) -> None:
        d = event.payload
        bid = str(d.get("booking_id") or "").strip()
        room_num = coerce_room_number(d.get("room") or d.get("room_number"))
        t = event.hotel_time or self.hotel_time
        booking = self.bookings.get(bid)
        if booking is None and bid:
            self._reduce_booking_upsert(event)
            booking = self.bookings.get(bid)
            # Refresh /bookings promptly so we pick up true room_type, step_free, and comments.
            self.needs_bookings_refresh = True
        if booking:
            booking.status = BookingStatus.CHECKED_IN
            booking.checked_in_at = t
            booking.status_seq = event.seq or self.event_seq
            if room_num is not None:
                booking.assigned_room = room_num
                booking.room_seq = event.seq or self.event_seq
            elif booking.assigned_room is not None:
                room_num = booking.assigned_room
            self.metrics.arrivals_served += 1
        if room_num is not None:
            room = self._ensure_room(room_num)
            room.occupied_by = bid or "guest"
            room.reserved_by = None
        self._rebuild_reservations()

    def _reduce_check_out(self, event: HotelEvent) -> None:
        d = event.payload
        bid = str(d.get("booking_id") or "").strip()
        room_num = coerce_room_number(d.get("room") or d.get("room_number"))
        t = event.hotel_time or self.hotel_time
        booking = self.bookings.get(bid)
        if booking:
            if room_num is None:
                room_num = booking.assigned_room
            booking.status = BookingStatus.CHECKED_OUT
            booking.checked_out_at = t
            booking.status_seq = event.seq or self.event_seq
        if room_num is not None:
            room = self._ensure_room(room_num)
            room.occupied_by = None
            room.reserved_by = None
            # After checkout, room is dirty unless event explicitly says clean=true.
            if d.get("clean") is not True:
                room.clean = False
                room.dirty_since = room.dirty_since or t
            room.last_event_seq = event.seq or self.event_seq
        self._rebuild_reservations()

    def _reduce_guest_left(self, event: HotelEvent) -> None:
        bid = str(event.payload.get("booking_id") or "").strip()
        t = event.hotel_time or self.hotel_time
        booking = self.bookings.get(bid)
        if booking:
            if booking.assigned_room is not None:
                room = self.rooms.get(booking.assigned_room)
                if room and room.reserved_by == bid:
                    room.reserved_by = None
            booking.status = BookingStatus.LEFT
            booking.left_at = t
            booking.status_seq = event.seq or self.event_seq
            self.metrics.guests_left += 1
        self._rebuild_reservations()

    def _reduce_room_dirty(self, event: HotelEvent) -> None:
        room_num = coerce_room_number(event.payload.get("room") or event.payload.get("room_number"))
        if room_num is None:
            return
        room = self._ensure_room(room_num)
        room.clean = False
        room.dirty_since = room.dirty_since or event.hotel_time or self.hotel_time
        room.last_event_seq = event.seq or self.event_seq

    def _reduce_room_broken(self, event: HotelEvent) -> None:
        d = event.payload
        room_num = coerce_room_number(d.get("room") or d.get("room_number"))
        if room_num is None:
            return
        room = self._ensure_room(room_num)
        reason = str(d.get("reason") or d.get("issue") or d.get("description") or d.get("problem") or "Reported issue")
        room.broken = True
        room.broken_since = room.broken_since or event.hotel_time or self.hotel_time
        room.broken_reason = reason
        if _SAFETY_QUICK_RE.search(reason) or _truthy(d.get("safety")) or _truthy(d.get("urgent")):
            room.broken_safety = True
        room.last_event_seq = event.seq or self.event_seq

    def _mark_clean_done(self, room_num: int) -> None:
        room = self._ensure_room(room_num)
        if room.dirty_since is not None:
            wait = max(0, self.hotel_time - room.dirty_since)
            self.metrics.max_clean_wait_min = max(self.metrics.max_clean_wait_min, wait)
            if self.hotel_time > room.dirty_since + CLEAN_SLA_MIN:
                self.metrics.cleans_sla_breached += 1
        room.clean = True
        room.dirty_since = None
        room.cleaning_until = None
        self.active_clean_jobs.pop(room_num, None)
        self.metrics.cleans_completed += 1

    def _mark_repair_done(self, room_num: int) -> None:
        room = self._ensure_room(room_num)
        if room.broken_since is not None:
            wait = max(0, self.hotel_time - room.broken_since)
            self.metrics.max_repair_wait_min = max(self.metrics.max_repair_wait_min, wait)
            if self.hotel_time > room.broken_since + REPAIR_SLA_MIN:
                self.metrics.repairs_sla_breached += 1
        room.broken = False
        room.out_of_order = False
        room.broken_since = None
        room.broken_reason = None
        room.broken_safety = False
        room.repairing_until = None
        self.active_repair_jobs.pop(room_num, None)
        self.message_reported_broken_rooms.discard(room_num)
        self.metrics.repairs_completed += 1

    def _reduce_message(self, event: HotelEvent) -> None:
        d = event.payload
        mid = str(d.get("message_id") or d.get("id") or f"msg-{event.event_id}").strip()
        if mid in self.messages:
            return
        text = str(d.get("text") or d.get("message") or d.get("body") or "").strip()
        bid = str(d.get("booking_id") or "").strip() or None
        room_num = coerce_room_number(d.get("room") or d.get("room_number"))
        # Prefer an explicit "room XXX" mentioned in the message text over the sender's assigned room.
        explicit_room_match = _MSG_EXPLICIT_ROOM_RE.search(text)
        if room_num is None and explicit_room_match:
            room_num = int(explicit_room_match.group(1))
        # Otherwise resolve the sender's room from booking or occupancy.
        if room_num is None and bid:
            if bid in self.bookings and self.bookings[bid].assigned_room is not None:
                room_num = self.bookings[bid].assigned_room
            else:
                for rm in self.rooms.values():
                    if rm.occupied_by == bid:
                        room_num = rm.room
                        break
        t = event.hotel_time or self.hotel_time
        safety_risk = bool(_SAFETY_QUICK_RE.search(text)) or _truthy(d.get("safety"))
        sla_deadline = parse_hotel_time(d.get("deadline") or d.get("sla_deadline"))
        if sla_deadline is None:
            sla_deadline = t + (SAFETY_MESSAGE_SLA_MIN if safety_risk else MESSAGE_SLA_MIN)

        # Auto-flag broken rooms only for active room defects (not resolved issues like
        # "heating is fine now" and not common-area incidents like "slipped on the wet stairs").
        has_active_defect = _has_active_repairable_issue(text)
        is_common_area_incident = bool(_COMMON_AREA_SAFETY_RE.search(text)) and explicit_room_match is None
        should_flag_repair = has_active_defect or (safety_risk and not is_common_area_incident)
        if room_num is not None and should_flag_repair:
            room = self._ensure_room(room_num)
            room.broken = True
            room.broken_since = room.broken_since or t
            room.broken_reason = text[:60]
            self.message_reported_broken_rooms.add(room_num)
            if safety_risk:
                room.broken_safety = True

        # Reflect early check-in, late arrival, and child/baby hints immediately in booking metadata.
        lower = text.lower()
        if bid and bid in self.bookings:
            b = self.bookings[bid]
            if _EARLY_MSG_RE.search(text):
                b.early_checkin_requested = True
            if _CHILD_MENTION_RE.search(text) and not _NEGATED_CHILD_RE.search(text):
                b.has_child_from_message = True
            if any(p in lower for p in ("late", "delayed", "flight delay", "arrive at")):
                parsed_late = parse_hotel_time(text)
                if parsed_late is not None and parsed_late > b.arrival_min:
                    b.late_arrival_time = parsed_late

        self.messages[mid] = GuestMessage(
            message_id=mid,
            text=text,
            booking_id=bid,
            room=room_num,
            guest_name=str(d.get("guest_name") or d.get("guest") or d.get("from") or "") or None,
            received_at=t,
            safety_risk=safety_risk,
            sla_deadline=sla_deadline,
            raw=event.raw,
        )

    def _reduce_notice(self, event: HotelEvent) -> None:
        d = event.payload
        nid = str(d.get("notice_id") or d.get("id") or f"notice-{event.event_id}").strip()
        if nid in self.notices:
            return
        text = str(d.get("text") or d.get("message") or d.get("body") or d.get("description") or "").strip()
        title = str(d.get("title") or d.get("subject") or d.get("kind") or "Hotel Notice").strip()
        t = event.hotel_time or self.hotel_time
        deadline = parse_hotel_time(d.get("deadline") or d.get("deadline_time") or d.get("by"))
        if deadline is None:
            candidates = [
                parsed
                for m in _NOTICE_DEADLINE_RE.finditer(text)
                if (parsed := parse_hotel_time(m.group(1))) is not None
            ]
            if not candidates:
                candidates = [
                    parsed
                    for m in _NOTICE_UNTIL_RE.finditer(text)
                    if (parsed := parse_hotel_time(m.group(1))) is not None
                ]
            if candidates:
                deadline = min(candidates)
        if deadline is None:
            m2 = _NOTICE_WITHIN_RE.search(text)
            if m2:
                deadline = t + int(m2.group(1))

        suggestions = self._extract_notice_suggestions(text)
        severity = "urgent" if (deadline is not None and deadline - t <= 45) or "urgent" in text.lower() or "safety" in text.lower() or "out of order" in text.lower() else "warning"
        self.notices[nid] = Notice(
            notice_id=nid,
            title=title,
            text=text,
            received_at=t,
            deadline_min=deadline,
            severity=severity,
            suggested_actions=suggestions,
            raw=event.raw,
        )
        self.metrics.notices_received += 1
        self._register_room_holds_from_notice(nid, text, t, deadline)
        self._register_floor_caps_from_notice(nid, text, t, deadline)

    def _register_floor_caps_from_notice(
        self,
        notice_id: str,
        text: str,
        received_at: int,
        deadline: Optional[int],
    ) -> None:
        """Automatically enforce lift-outage / partial-floor notices (e.g. lift stops at floor 2)."""
        lower = text.lower()
        if "lift" not in lower and "elevator" not in lower:
            return

        max_floor: Optional[int] = None
        stop_match = _LIFT_STOPS_AT_RE.search(text)
        if stop_match:
            raw_fl = stop_match.group(1) or stop_match.group(2)
            if raw_fl:
                max_floor = int(raw_fl)
        elif any(kw in lower for kw in ("out of order", "out of service", "broken", "not working", "stopped", "is down")):
            max_floor = 1

        if max_floor is None:
            return

        applies_to_children = bool(_LIFT_CHILDREN_RE.search(text))
        applies_to_all = not applies_to_children and any(
            kw in lower for kw in ("all guests", "every guest", "everyone", "no guest", "nobody")
        )
        if not applies_to_children and not applies_to_all:
            # Default: affect guests with children (step_free guests are already locked to floor 1).
            applies_to_children = True

        # Only set an expiry when the notice specifies a bounded duration ("for X hours"),
        # not when it says "fixed tomorrow" or "everyone who arrives later".
        end_at: Optional[int] = None
        if "tomorrow" not in lower and "arrives later" not in lower:
            dm = _NOTICE_FOR_HOURS_RE.search(text)
            if dm:
                raw_num = dm.group(1).lower()
                qty = _NUMBER_WORDS.get(raw_num, int(raw_num) if raw_num.isdigit() else 1)
                unit = dm.group(2).lower()
                duration_min = qty * 60 if unit.startswith("h") else qty
                end_at = (deadline if deadline is not None else received_at) + duration_min

        self.active_floor_caps.append(
            FloorCapRule(
                max_floor=max_floor,
                applies_to_children=applies_to_children,
                applies_to_all=applies_to_all,
                deadline_min=deadline,
                end_at=end_at,
                source_notice_id=notice_id,
                reason=text[:80],
            )
        )

    def _register_room_holds_from_notice(
        self,
        notice_id: str,
        text: str,
        received_at: int,
        deadline: Optional[int],
    ) -> None:
        """Automatically create enforceable RoomHolds for inspection/closure notices."""
        lower = text.lower()
        requires_empty = any(
            kw in lower
            for kw in (
                "must be empty",
                "empty and clean",
                "stay that way",
                "need to be moved",
                "guests in those rooms",
                "vacate",
                "inspector",
                "closed",
                "out of order",
                "shutoff",
            )
        )
        if not requires_empty:
            return

        must_be_clean = any(kw in lower for kw in ("clean", "spotless", "inspector", "inspection"))
        start_at = deadline if deadline is not None else received_at
        duration_min = 60
        dm = _NOTICE_FOR_HOURS_RE.search(text)
        if dm:
            raw_num = dm.group(1).lower()
            qty = _NUMBER_WORDS.get(raw_num, int(raw_num) if raw_num.isdigit() else 1)
            unit = dm.group(2).lower()
            duration_min = qty * 60 if unit.startswith("h") else qty
        end_at = start_at + duration_min

        target_rooms: set[int] = set()
        for rm in _NOTICE_ROOM_RE.finditer(text):
            target_rooms.add(int(rm.group(1)))
        if not target_rooms:
            for fl_m in _NOTICE_FLOOR_RE.finditer(text):
                fl = int(fl_m.group(1))
                for slot in range(1, 6):
                    target_rooms.add(fl * 100 + slot)

        for room_num in sorted(target_rooms):
            self.active_room_holds[room_num] = RoomHold(
                room=room_num,
                start_at=start_at,
                end_at=end_at,
                must_be_empty=True,
                must_be_clean=must_be_clean,
                source_notice_id=notice_id,
                reason=text[:80],
            )

    @staticmethod
    def _extract_notice_suggestions(text: str) -> list[str]:
        suggestions: list[str] = []
        lower = text.lower()
        if "elevator" in lower or "lift" in lower:
            if any(w in lower for w in ("out", "broken", "down", "maintenance", "closed", "service")):
                suggestions.append("Set elevator_working=false in overrides.json or keep mobility guests on floor 1")
        if "cleaner" in lower and any(w in lower for w in ("sick", "absent", "unavailable", "only 1", "one cleaner")):
            suggestions.append("Run: hotelctl set-cleaners 1")
        for rm in _NOTICE_ROOM_RE.finditer(text):
            room_num = rm.group(1)
            if any(
                w in lower
                for w in (
                    "closed",
                    "block",
                    "out of order",
                    "broken",
                    "leak",
                    "maintenance",
                    "paint",
                    "empty",
                    "inspector",
                    "need to be moved",
                )
            ):
                suggestions.append(f"Run: hotelctl block-room {room_num}")
        for fl in _NOTICE_FLOOR_RE.finditer(text):
            fl_num = fl.group(1)
            if any(w in lower for w in ("noise", "noisy", "construction", "party", "event", "renovation")):
                suggestions.append(f"Add {fl_num} to noisy_floors in overrides.json")
            if any(w in lower for w in ("closed", "shutoff", "no water", "maintenance", "unavailable")):
                suggestions.append(f"Add {fl_num} to blocked_floors in overrides.json")
        return suggestions

    def _rebuild_reservations(self) -> None:
        for room in self.rooms.values():
            room.reserved_by = None
        for b in self.bookings.values():
            if b.assigned_room is None:
                continue
            if b.status in (BookingStatus.CHECKED_OUT, BookingStatus.CANCELLED, BookingStatus.LEFT):
                continue
            room = self.rooms.get(b.assigned_room)
            if room is None:
                continue
            if b.is_active_in_house:
                room.occupied_by = b.booking_id
            elif room.occupied_by is None:
                room.reserved_by = b.booking_id

    @staticmethod
    def _infer_room_clean(row: dict[str, Any], status_str: str, default: bool) -> bool:
        if "clean" in row and isinstance(row["clean"], bool):
            return row["clean"]
        if "is_clean" in row and isinstance(row["is_clean"], bool):
            return row["is_clean"]
        if "dirty" in row and isinstance(row["dirty"], bool):
            return not row["dirty"]
        if "is_dirty" in row and isinstance(row["is_dirty"], bool):
            return not row["is_dirty"]
        if status_str in {"dirty", "needs_cleaning", "unclean", "cleaning"}:
            return False
        if status_str in {"clean", "ready", "available"}:
            return True
        return default

    @staticmethod
    def _infer_room_broken(row: dict[str, Any], status_str: str, default: bool) -> bool:
        if "broken" in row and isinstance(row["broken"], bool):
            return row["broken"]
        if "is_broken" in row and isinstance(row["is_broken"], bool):
            return row["is_broken"]
        if "needs_repair" in row and isinstance(row["needs_repair"], bool):
            return row["needs_repair"]
        if status_str in {"broken", "maintenance", "repair", "repairing", "out_of_order", "ooo"}:
            return True
        if status_str in {"clean", "ready", "available", "dirty"}:
            return False
        return default

    @staticmethod
    def _infer_occupant(row: dict[str, Any]) -> Optional[str]:
        for key in ("occupied_by", "occupant", "current_booking", "active_booking_id"):
            val = row.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
            if isinstance(val, dict):
                bid = val.get("booking_id") or val.get("id")
                if bid:
                    return str(bid)
        if row.get("occupied") is True:
            return str(row.get("booking_id") or "occupied")
        return None
