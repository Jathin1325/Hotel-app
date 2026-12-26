"""Domain models, hotel constants, enums, and time conversion helpers."""

from __future__ import annotations

import re
from enum import Enum
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

HOTEL_DAY_START_MIN = 6 * 60   # 06:00 -> 360
HOTEL_DAY_END_MIN = 22 * 60    # 22:00 -> 1320

CLEANER_COUNT = 2
CLEAN_DURATION_MIN = 30
CLEAN_SLA_MIN = 240            # 4 hours

REPAIRER_COUNT = 1
REPAIR_DURATION_MIN = 45
REPAIR_SLA_MIN = 120           # 2 hours

ARRIVAL_WAIT_MIN = 30          # guest leaves after 30 min without suitable room
MESSAGE_SLA_MIN = 120          # 2 hours standard
SAFETY_MESSAGE_SLA_MIN = 30    # 30 min if someone could get hurt

ALLOWED_TOPICS: tuple[str, ...] = (
    "room_problem",
    "noise",
    "late_arrival",
    "early_checkin",
    "refund",
    "lost_property",
    "safety",
    "question",
)

TOPIC_SET = frozenset(ALLOWED_TOPICS)

_TIME_RE = re.compile(r"(?:^|[T\s])(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(am|pm)?\b", re.IGNORECASE)
_HOUR_AMPM_RE = re.compile(r"(?:^|[\s,])(\d{1,2})\s*(am|pm)\b", re.IGNORECASE)


class RoomType(str, Enum):
    SINGLE = "single"
    DOUBLE = "double"
    FAMILY = "family"


ROOM_TYPE_RANK: dict[RoomType, int] = {
    RoomType.SINGLE: 1,
    RoomType.DOUBLE: 2,
    RoomType.FAMILY: 3,
}


def infer_floor(room_number: int) -> int:
    """Extract floor number from room number (e.g., 304 -> 3)."""
    return int(room_number) // 100


def infer_room_type(room_number: int) -> RoomType:
    """Derive room capacity category from last digit per hotel rules.

    1 or 2 -> single
    3 or 4 -> double
    5      -> family
    """
    last = int(room_number) % 10
    if last in (1, 2):
        return RoomType.SINGLE
    if last in (3, 4):
        return RoomType.DOUBLE
    if last == 5:
        return RoomType.FAMILY
    raise ValueError(f"Cannot infer room type for room {room_number} (last digit {last})")


def normalize_room_type(raw: Any, room_number: int | None = None) -> RoomType:
    if isinstance(raw, RoomType):
        return raw
    if isinstance(raw, str):
        val = raw.strip().lower()
        if val in {"single", "std", "standard", "1"}:
            return RoomType.SINGLE
        if val in {"double", "dbl", "queen", "king", "twin", "2"}:
            return RoomType.DOUBLE
        if val in {"family", "fam", "suite", "triple", "quad", "3", "4"}:
            return RoomType.FAMILY
    if room_number is not None:
        return infer_room_type(room_number)
    return RoomType.SINGLE


def is_room_size_suitable(booked: RoomType, candidate: RoomType) -> bool:
    """Upgrades allowed (bigger room), downgrades forbidden (smaller room)."""
    return ROOM_TYPE_RANK[candidate] >= ROOM_TYPE_RANK[booked]


def parse_hotel_time(value: Any) -> Optional[int]:
    """Parse hotel clock values into minutes since midnight (e.g., '09:30' -> 570).

    Supports 'HH:MM', 'HH:MM:SS', ISO-8601 timestamps, integer minutes, or dicts
    containing a nested time field.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        minutes = int(round(value))
        # Treat large epoch-like numbers as unsupported for minutes-since-midnight.
        if 0 <= minutes <= 48 * 60:
            return minutes
        return None
    if isinstance(value, dict):
        for key in ("hotel_time", "time", "minutes", "clock", "now"):
            if key in value:
                parsed = parse_hotel_time(value[key])
                if parsed is not None:
                    return parsed
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.isdigit():
            val = int(text)
            if 0 <= val <= 48 * 60:
                return val
            return None
        match = _TIME_RE.search(text)
        if match:
            hour = int(match.group(1))
            minute = int(match.group(2))
            ampm = (match.group(4) or "").lower()
            if ampm == "pm" and hour < 12:
                hour += 12
            elif ampm == "am" and hour == 12:
                hour = 0
            if 0 <= hour <= 47 and 0 <= minute <= 59:
                return hour * 60 + minute
        hm = _HOUR_AMPM_RE.search(text)
        if hm:
            hour = int(hm.group(1))
            ampm = hm.group(2).lower()
            if 1 <= hour <= 12:
                if ampm == "pm" and hour < 12:
                    hour += 12
                elif ampm == "am" and hour == 12:
                    hour = 0
                return hour * 60
    return None


def format_hotel_time(minutes: Optional[int]) -> str:
    """Format minutes since midnight back to HH:MM."""
    if minutes is None:
        return "--:--"
    h, m = divmod(int(minutes), 60)
    return f"{h:02d}:{m:02d}"


def coerce_room_number(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        digits = re.search(r"\b(\d{3})\b", value.strip())
        if digits:
            return int(digits.group(1))
        if value.strip().isdigit():
            return int(value.strip())
    return None


class BookingStatus(str, Enum):
    EXPECTED = "expected"
    WAITING = "waiting"
    CHECKED_IN = "checked_in"
    CHECKED_OUT = "checked_out"
    CANCELLED = "cancelled"
    LEFT = "left"


class Room(BaseModel):
    model_config = ConfigDict(extra="ignore")

    room: int
    floor: int
    room_type: RoomType
    clean: bool = True
    broken: bool = False
    out_of_order: bool = False
    occupied_by: Optional[str] = None
    reserved_by: Optional[str] = None
    cleaning_until: Optional[int] = None
    repairing_until: Optional[int] = None
    dirty_since: Optional[int] = None
    broken_since: Optional[int] = None
    broken_reason: Optional[str] = None
    broken_safety: bool = False
    attributes: set[str] = Field(default_factory=set)
    last_event_seq: int = 0
    raw: dict[str, Any] = Field(default_factory=dict)

    @property
    def is_occupied(self) -> bool:
        return self.occupied_by is not None

    @property
    def is_cleaning(self) -> bool:
        return self.cleaning_until is not None

    @property
    def is_repairing(self) -> bool:
        return self.repairing_until is not None

    @property
    def is_ready_for_assignment(self) -> bool:
        return (
            self.clean
            and not self.broken
            and not self.out_of_order
            and not self.is_occupied
            and not self.is_cleaning
            and not self.is_repairing
        )

    @property
    def clean_deadline(self) -> Optional[int]:
        if self.clean or self.dirty_since is None:
            return None
        return self.dirty_since + CLEAN_SLA_MIN

    @property
    def repair_deadline(self) -> Optional[int]:
        if not self.broken or self.broken_since is None:
            return None
        return self.broken_since + REPAIR_SLA_MIN


class CommentConstraints(BaseModel):
    """Parsed suitability constraints extracted from a booking comment."""

    required_floor: Optional[int] = None
    min_floor: Optional[int] = None
    max_floor: Optional[int] = None
    avoid_floors: set[int] = Field(default_factory=set)
    avoid_rooms: set[int] = Field(default_factory=set)
    preferred_rooms: set[int] = Field(default_factory=set)
    requires_step_free: bool = False
    prefers_quiet: bool = False
    prefers_high_floor: bool = False
    prefers_low_floor: bool = False
    prefers_near_elevator: bool = False
    prefers_away_from_elevator: bool = False
    prefers_view: bool = False
    prefers_family_upgrade: bool = False
    requires_upgrade: bool = False
    min_upgrade_steps: int = 0
    unparsed_warnings: list[str] = Field(default_factory=list)


class Booking(BaseModel):
    model_config = ConfigDict(extra="ignore")

    booking_id: str
    guest_name: str = "Guest"
    room_type: RoomType
    room_type_confirmed: bool = True
    arrival_min: int
    departure_min: Optional[int] = None
    step_free: bool = False
    children: int = 0
    has_child_from_message: bool = False
    comment: str = ""
    assigned_room: Optional[int] = None
    status: BookingStatus = BookingStatus.EXPECTED
    arrived_at: Optional[int] = None
    checked_in_at: Optional[int] = None
    checked_out_at: Optional[int] = None
    left_at: Optional[int] = None
    early_checkin_requested: bool = False
    late_arrival_time: Optional[int] = None
    vip: bool = False
    move_count: int = 0
    move_reasons: list[str] = Field(default_factory=list)
    constraints: CommentConstraints = Field(default_factory=CommentConstraints)
    # Monotonic event version to protect against stale GET /bookings snapshots.
    status_seq: int = 0
    room_seq: int = 0
    comment_seq: int = 0
    raw: dict[str, Any] = Field(default_factory=dict)

    @property
    def is_active_in_house(self) -> bool:
        return self.status == BookingStatus.CHECKED_IN

    @property
    def needs_room(self) -> bool:
        return self.status in (BookingStatus.EXPECTED, BookingStatus.WAITING)

    @property
    def has_child(self) -> bool:
        return self.children > 0 or self.has_child_from_message

    @property
    def wait_deadline(self) -> Optional[int]:
        if self.status == BookingStatus.WAITING and self.arrived_at is not None:
            return self.arrived_at + ARRIVAL_WAIT_MIN
        if self.status == BookingStatus.EXPECTED:
            base = self.late_arrival_time if self.late_arrival_time is not None else self.arrival_min
            return base + ARRIVAL_WAIT_MIN
        return None


class GuestMessage(BaseModel):
    model_config = ConfigDict(extra="ignore")

    message_id: str
    text: str
    booking_id: Optional[str] = None
    room: Optional[int] = None
    guest_name: Optional[str] = None
    received_at: int
    replied: bool = False
    replied_at: Optional[int] = None
    reply_text: Optional[str] = None
    topics: list[str] = Field(default_factory=list)
    escalate: bool = False
    safety_risk: bool = False
    sla_deadline: Optional[int] = None
    raw: dict[str, Any] = Field(default_factory=dict)

    def effective_deadline(self) -> int:
        if self.sla_deadline is not None:
            return self.sla_deadline
        sla = SAFETY_MESSAGE_SLA_MIN if self.safety_risk else MESSAGE_SLA_MIN
        return self.received_at + sla


class Notice(BaseModel):
    model_config = ConfigDict(extra="ignore")

    notice_id: str
    title: str = "Hotel Notice"
    text: str
    received_at: int
    deadline_min: Optional[int] = None
    severity: Literal["info", "warning", "urgent"] = "warning"
    acknowledged: bool = False
    suggested_actions: list[str] = Field(default_factory=list)
    raw: dict[str, Any] = Field(default_factory=dict)


class HotelEvent(BaseModel):
    model_config = ConfigDict(extra="ignore")

    event_id: str
    event_type: str
    hotel_time: Optional[int] = None
    seq: Optional[int] = None
    payload: dict[str, Any] = Field(default_factory=dict)
    raw: dict[str, Any] = Field(default_factory=dict)


class StaffJob(BaseModel):
    kind: Literal["clean", "repair"]
    room: int
    started_at: int
    ends_at: int
    reason: str = ""
    dispatched_by: str = "auto"


class RoomHold(BaseModel):
    """Temporary room reservation/block triggered by a notice (e.g. safety inspection)."""

    room: int
    start_at: int
    end_at: int
    must_be_empty: bool = True
    must_be_clean: bool = True
    source_notice_id: str = ""
    reason: str = ""


class FloorCapRule(BaseModel):
    """Operational floor cap triggered by a notice (e.g. lift stops at floor 2)."""

    max_floor: int
    applies_to_children: bool = False
    applies_to_all: bool = False
    deadline_min: Optional[int] = None
    end_at: Optional[int] = None
    source_notice_id: str = ""
    reason: str = ""

    def applies_to(self, booking: Booking) -> bool:
        if self.applies_to_all:
            return True
        if self.applies_to_children and booking.has_child:
            return True
        return False


class SLAWarning(BaseModel):
    category: Literal["arrival", "clean", "repair", "message", "notice"]
    target_id: str
    severity: Literal["warning", "critical", "breached"]
    deadline_min: int
    remaining_min: int
    summary: str


class ControlCommand(BaseModel):
    action: Literal["pause", "resume", "assign", "clean", "repair", "reply", "update_overrides"]
    payload: dict[str, Any] = Field(default_factory=dict)
