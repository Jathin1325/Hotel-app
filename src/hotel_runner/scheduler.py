"""Deterministic constraint solver and SLA schedulers for hotel operations."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Optional

from hotel_runner.comments import parse_booking_comment
from hotel_runner.models import (
    CLEANER_COUNT,
    REPAIRER_COUNT,
    ROOM_TYPE_RANK,
    Booking,
    BookingStatus,
    Room,
    RoomType,
    is_room_size_suitable,
)
from hotel_runner.overrides import OverridesConfig
from hotel_runner.state import StateStore

_INF = 10 ** 9


@dataclass(slots=True)
class AssignDecision:
    booking_id: str
    room: int
    reason: str
    score: int
    is_upgrade: bool = False
    is_move: bool = False
    is_in_house_move: bool = False
    operator_override: bool = False


@dataclass(slots=True)
class DispatchDecision:
    kind: str  # "clean" | "repair"
    room: int
    reason: str
    priority: int
    dispatched_by: str = "auto"


@dataclass(slots=True)
class SchedulePlan:
    assignments: list[AssignDecision] = field(default_factory=list)
    cleans: list[DispatchDecision] = field(default_factory=list)
    repairs: list[DispatchDecision] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


# ── Pure-Python Min-Cost Max-Flow (Successive Shortest Paths / SPFA) ─────────


class _Edge:
    __slots__ = ("to", "rev", "cap", "cost")

    def __init__(self, to: int, rev: int, cap: int, cost: int) -> None:
        self.to = to
        self.rev = rev
        self.cap = cap
        self.cost = cost


def _min_cost_assignment(
    bookings: list[Booking],
    rooms: list[Room],
    cost_matrix: list[list[Optional[int]]],
    unassigned_penalties: list[int],
) -> dict[int, int]:
    """Solve globally optimal 1-to-1 booking->room assignment.

    Returns mapping ``{booking_index: room_index}`` for assigned pairs.
    """
    n = len(bookings)
    m = len(rooms)
    if n == 0 or m == 0:
        return {}

    src = 0
    b_offset = 1
    r_offset = 1 + n
    unassigned_node = 1 + n + m
    snk = unassigned_node + 1
    num_nodes = snk + 1

    graph: list[list[_Edge]] = [[] for _ in range(num_nodes)]

    def add_edge(u: int, v: int, cap: int, cost: int) -> _Edge:
        fwd = _Edge(v, len(graph[v]), cap, cost)
        bwd = _Edge(u, len(graph[u]), 0, -cost)
        graph[u].append(fwd)
        graph[v].append(bwd)
        return fwd

    pair_edges: list[tuple[int, int, _Edge]] = []
    for i in range(n):
        add_edge(src, b_offset + i, 1, 0)
        for j in range(m):
            c = cost_matrix[i][j]
            if c is not None:
                edge = add_edge(b_offset + i, r_offset + j, 1, c)
                pair_edges.append((i, j, edge))
        add_edge(b_offset + i, unassigned_node, 1, unassigned_penalties[i])

    for j in range(m):
        add_edge(r_offset + j, snk, 1, 0)
    add_edge(unassigned_node, snk, n, 0)

    # Push exactly n units of flow (each booking either takes a room or unassigned dummy).
    for _ in range(n):
        dist = [_INF] * num_nodes
        in_queue = [False] * num_nodes
        prev_node = [-1] * num_nodes
        prev_edge = [-1] * num_nodes
        dist[src] = 0
        q: deque[int] = deque([src])
        in_queue[src] = True

        while q:
            u = q.popleft()
            in_queue[u] = False
            du = dist[u]
            for idx, e in enumerate(graph[u]):
                if e.cap > 0 and du + e.cost < dist[e.to]:
                    dist[e.to] = du + e.cost
                    prev_node[e.to] = u
                    prev_edge[e.to] = idx
                    if not in_queue[e.to]:
                        q.append(e.to)
                        in_queue[e.to] = True

        if dist[snk] >= _INF:
            break

        cur = snk
        while cur != src:
            pu = prev_node[cur]
            pe = prev_edge[cur]
            edge = graph[pu][pe]
            edge.cap -= 1
            graph[cur][edge.rev].cap += 1
            cur = pu

    result: dict[int, int] = {}
    for i, j, edge in pair_edges:
        if edge.cap == 0:
            result[i] = j
    return result


# ── Suitability checker & scorer ──────────────────────────────────────────────


def _effective_step_free(booking: Booking, overrides: OverridesConfig) -> bool:
    return (
        booking.step_free
        or booking.constraints.requires_step_free
        or (booking.booking_id in overrides.force_step_free_bookings)
    )


def _effective_constraints(booking: Booking, overrides: OverridesConfig):
    note = overrides.booking_notes.get(booking.booking_id)
    if note:
        combined = f"{booking.comment}; {note}" if booking.comment else note
        return parse_booking_comment(combined)
    return booking.constraints


def _room_attrs(room: Room, overrides: OverridesConfig) -> set[str]:
    attrs = set(room.attributes)
    attrs.update(overrides.get_room_attrs(room.room))
    if room.floor in overrides.noisy_floors:
        attrs.add("noisy")
    if room.floor == 1:
        attrs.add("ground_floor")
    return attrs


def _effective_max_floor_from_caps(booking: Booking, store: Optional[StateStore]) -> Optional[tuple[int, str]]:
    if store is None or not store.active_floor_caps:
        return None
    best: Optional[tuple[int, str]] = None
    for rule in store.active_floor_caps:
        if rule.end_at is not None and store.hotel_time >= rule.end_at:
            continue
        if rule.applies_to(booking):
            if best is None or rule.max_floor < best[0]:
                best = (rule.max_floor, rule.reason or f"notice requires floor <= {rule.max_floor}")
    return best


def is_room_hard_suitable(
    booking: Booking,
    room: Room,
    overrides: OverridesConfig,
    *,
    allow_occupied_by_same: bool = False,
    store: Optional[StateStore] = None,
) -> tuple[bool, str]:
    """Check all hard constraints for assigning ``booking`` to ``room``."""
    if not room.clean:
        return False, "room is dirty"
    if room.broken:
        return False, "room is broken"
    if room.out_of_order or room.room in overrides.out_of_order_rooms:
        return False, "room is out of order"
    if room.room in overrides.blocked_rooms:
        return False, "room is blocked by override"
    if room.floor in overrides.blocked_floors:
        return False, f"floor {room.floor} is blocked by override"
    if room.is_cleaning:
        return False, "room is being cleaned"
    if room.is_repairing:
        return False, "room is being repaired"
    if room.is_occupied and not (allow_occupied_by_same and room.occupied_by == booking.booking_id):
        return False, f"room occupied by {room.occupied_by}"

    if not is_room_size_suitable(booking.room_type, room.room_type):
        return False, f"downgrade forbidden ({room.room_type.value} < {booking.room_type.value})"

    c = _effective_constraints(booking, overrides)
    if c.requires_upgrade:
        min_rank = min(3, ROOM_TYPE_RANK[booking.room_type] + max(1, c.min_upgrade_steps))
        if ROOM_TYPE_RANK[room.room_type] < min_rank:
            return False, f"comment requires larger room than {booking.room_type.value}"

    if _effective_step_free(booking, overrides) and room.floor != 1:
        return False, "step_free guest must be on floor 1"

    if not overrides.elevator_working and room.floor > 1 and _effective_step_free(booking, overrides):
        return False, "elevator out of service"

    if c.required_floor is not None and room.floor != c.required_floor:
        return False, f"comment requires floor {c.required_floor}"
    if c.min_floor is not None and room.floor < c.min_floor:
        return False, f"comment requires floor >= {c.min_floor}"
    if c.max_floor is not None and room.floor > c.max_floor:
        return False, f"comment requires floor <= {c.max_floor}"
    cap = _effective_max_floor_from_caps(booking, store)
    if cap is not None and room.floor > cap[0]:
        return False, f"notice requires floor <= {cap[0]}"
    if room.floor in c.avoid_floors:
        return False, f"comment avoids floor {room.floor}"
    if room.room in c.avoid_rooms:
        return False, f"comment avoids room {room.room}"

    return True, "ok"


def score_assignment_cost(
    booking: Booking,
    room: Room,
    overrides: OverridesConfig,
    *,
    future_step_free_exists: bool,
    future_family_exists: bool,
) -> int:
    """Lower cost = better match. Balances exact-fit, accessibility preservation, and comments."""
    cost = 0
    step_free = _effective_step_free(booking, overrides)
    c = _effective_constraints(booking, overrides)
    attrs = _room_attrs(room, overrides)

    # 1. Capacity hierarchy: exact fit preferred over upgrades (never downgrade).
    # For an unconfirmed booking (missing from both /bookings and booking.created),
    # bias TOWARD larger rooms (family > double > single) so we never accidentally downgrade!
    if not booking.room_type_confirmed:
        if room.room_type == RoomType.FAMILY:
            cost -= 80
        elif room.room_type == RoomType.DOUBLE:
            cost -= 30
        else:
            cost += 120
    elif c.requires_upgrade:
        # Prefer the smallest upgraded room (e.g. single -> double over family) to save family rooms.
        target_rank = min(3, ROOM_TYPE_RANK[booking.room_type] + max(1, c.min_upgrade_steps))
        extra = ROOM_TYPE_RANK[room.room_type] - target_rank
        cost += extra * 40
    else:
        rank_diff = ROOM_TYPE_RANK[room.room_type] - ROOM_TYPE_RANK[booking.room_type]
        if c.prefers_family_upgrade and room.room_type == RoomType.FAMILY:
            cost -= 30
        elif rank_diff == 1:
            cost += 40
        elif rank_diff == 2:
            cost += 110 if future_family_exists else 80

    # 2. Preserve scarce floor-1 accessible rooms for step_free guests.
    if room.floor == 1 and not step_free and c.required_floor != 1 and not c.prefers_low_floor:
        cost += 220 if future_step_free_exists else 90

    # 3. Soft comment preferences.
    if c.prefers_quiet:
        if "quiet" in attrs:
            cost -= 45
        if "noisy" in attrs or room.floor in overrides.noisy_floors:
            cost += 120
        elif room.floor == 1:
            cost += 20
        elif room.floor >= 3:
            cost -= 15

    if c.prefers_high_floor:
        cost += (4 - room.floor) * 20
    if c.prefers_low_floor:
        if not overrides.elevator_working:
            cost += (room.floor - 1) * 50
        else:
            cost += (room.floor - 1) * 20

    if c.prefers_near_elevator:
        if "near_elevator" in attrs:
            cost -= 35
        elif "away_from_elevator" in attrs:
            cost += 25
    if c.prefers_away_from_elevator:
        if "away_from_elevator" in attrs:
            cost -= 35
        elif "near_elevator" in attrs:
            cost += 35
    if c.prefers_view and "view" in attrs:
        cost -= 25
    if room.room in c.preferred_rooms:
        cost -= 60

    # 4. If elevator is out, softly favor lower floors for all guests.
    if not overrides.elevator_working and room.floor > 1:
        cost += (room.floor - 1) * 25

    # 5. VIP tie-breaker (mildly favors quiet/higher-tier if available).
    if booking.vip and "quiet" in attrs:
        cost -= 10

    # 6. Penalize moving an already-assigned future booking.
    if booking.assigned_room is not None and booking.assigned_room != room.room:
        cost += 300

    # 7. Deterministic tie-breaker: prefer higher floors slightly to keep floor 1 free.
    cost += (4 - room.floor) * 1 + (room.room % 10)
    return cost


def _unassigned_penalty(booking: Booking, now: int, overrides: OverridesConfig) -> int:
    """Urgency weight deciding which guest gets a room if capacity is scarce."""
    step_free = _effective_step_free(booking, overrides)
    if booking.status == BookingStatus.WAITING:
        deadline = booking.wait_deadline or (now + 30)
        remaining = deadline - now
        if remaining <= 10:
            return 20000
        return 12000 + (200 if step_free else 0)

    eta = booking.late_arrival_time if booking.late_arrival_time is not None else booking.arrival_min
    mins_away = max(0, eta - now)
    base = 6000
    if booking.early_checkin_requested:
        base += 2000
    if step_free:
        # Strong reservation weight so non-accessible guests don't consume floor 1 prematurely.
        base += 3500
    if booking.room_type == RoomType.FAMILY:
        base += 1500
    # Earlier arrivals have higher urgency.
    return base + max(0, 600 - mins_away)


# ── Main Scheduler ────────────────────────────────────────────────────────────


class HotelScheduler:
    """Produces deterministic, policy-compliant assignment, clean, and repair plans."""

    def __init__(
        self,
        *,
        assign_lead_minutes: int = 120,
        max_cleaners: int = CLEANER_COUNT,
        max_repairers: int = REPAIRER_COUNT,
        allow_repair_while_occupied: bool = True,
        relocate_on_safety_message: bool = False,
    ) -> None:
        self.assign_lead_minutes = assign_lead_minutes
        self.max_cleaners = max_cleaners
        self.max_repairers = max_repairers
        self.allow_repair_while_occupied = allow_repair_while_occupied
        self.relocate_on_safety_message = relocate_on_safety_message

    def plan(self, store: StateStore, overrides: OverridesConfig) -> SchedulePlan:
        plan = SchedulePlan()
        effective_lead = (
            overrides.assign_lead_minutes
            if overrides.assign_lead_minutes is not None
            else self.assign_lead_minutes
        )
        effective_cleaners = (
            overrides.max_cleaners if overrides.max_cleaners is not None else self.max_cleaners
        )
        effective_repairers = (
            overrides.max_repairers if overrides.max_repairers is not None else self.max_repairers
        )

        # 1. Surface any unparsed booking comments so operators can inspect them.
        for b in store.bookings.values():
            if b.needs_room and b.constraints.unparsed_warnings:
                for w in b.constraints.unparsed_warnings:
                    plan.warnings.append(f"[{b.booking_id}] {w}")

        # 2. Room assignments (respecting pause flag & pinned overrides).
        if not overrides.is_category_paused("assign"):
            self._plan_assignments(store, overrides, effective_lead, plan)

        # 3. Cleaning queue (never occupied, max 2 concurrent cleaners).
        if not overrides.is_category_paused("clean"):
            self._plan_cleans(store, overrides, effective_cleaners, plan)

        # 4. Repair queue (max 1 concurrent repairer).
        if not overrides.is_category_paused("repair"):
            self._plan_repairs(store, overrides, effective_repairers, plan)

        return plan

    def _plan_assignments(
        self,
        store: StateStore,
        overrides: OverridesConfig,
        lead_minutes: int,
        plan: SchedulePlan,
    ) -> None:
        now = store.hotel_time
        reserved_rooms: set[int] = set()
        handled_bookings: set[str] = set()

        # Pass A: Apply explicit operator pinned_assignments first (allowed to move guests!).
        for bid, target_room_num in overrides.pinned_assignments.items():
            booking = store.bookings.get(bid)
            room = store.rooms.get(target_room_num)
            if not booking or not room:
                continue
            if booking.status in (BookingStatus.CHECKED_OUT, BookingStatus.CANCELLED, BookingStatus.LEFT):
                continue
            if booking.assigned_room == target_room_num:
                reserved_rooms.add(target_room_num)
                handled_bookings.add(bid)
                continue
            if room.is_occupied and room.occupied_by != bid:
                plan.warnings.append(
                    f"Pinned override {bid}->{target_room_num} skipped: room occupied by {room.occupied_by}"
                )
                continue
            plan.assignments.append(
                AssignDecision(
                    booking_id=bid,
                    room=target_room_num,
                    reason="operator pinned override",
                    score=0,
                    is_upgrade=ROOM_TYPE_RANK[room.room_type] > ROOM_TYPE_RANK[booking.room_type],
                    is_move=booking.assigned_room is not None,
                    is_in_house_move=booking.is_active_in_house,
                    operator_override=True,
                )
            )
            reserved_rooms.add(target_room_num)
            handled_bookings.add(bid)

        # Pass B: Lock in-house (staying) guests; only move them if room is critically uninhabitable
    # OR an active notice requires that room to be empty (e.g. safety inspection).
        # Also treat a booking as in-house if its assigned room reports occupied_by == booking_id.
        in_house_emergencies: list[Booking] = []
        for b in store.bookings.values():
            if b.booking_id in handled_bookings:
                continue
            assigned_room_obj = store.rooms.get(b.assigned_room) if b.assigned_room is not None else None
            physically_occupied_by_b = (
                assigned_room_obj is not None and assigned_room_obj.occupied_by == b.booking_id
            )
            if not (b.is_active_in_house or physically_occupied_by_b):
                continue
            if b.assigned_room is None:
                in_house_emergencies.append(b)
                continue
            room = assigned_room_obj
            if room is None:
                continue
            hold = store.active_room_holds.get(room.room)
            hold_requires_vacate = hold is not None and hold.must_be_empty and now < hold.end_at
            cap = _effective_max_floor_from_caps(b, store)
            cap_requires_vacate = cap is not None and room.floor > cap[0]
            must_relocate = (
                (self.relocate_on_safety_message and room.broken and room.broken_safety)
                or room.out_of_order
                or hold_requires_vacate
                or cap_requires_vacate
                or room.room in overrides.out_of_order_rooms
                or room.floor in overrides.blocked_floors
                or (b.step_free and room.floor != 1)
                or (ROOM_TYPE_RANK[room.room_type] < ROOM_TYPE_RANK[b.room_type])
            )
            if must_relocate:
                in_house_emergencies.append(b)
                if hold_requires_vacate:
                    reason_txt = f"notice requires room {room.room} empty"
                elif cap_requires_vacate and cap is not None:
                    reason_txt = f"notice requires floor <= {cap[0]}"
                else:
                    reason_txt = "unsuitable/unsafe room"
                plan.warnings.append(
                    f"In-house guest {b.booking_id} in room {room.room} requires relocation ({reason_txt})"
                )
            else:
                reserved_rooms.add(room.room)
                handled_bookings.add(b.booking_id)

        # Pass C: Keep already-assigned future/waiting bookings if their room is still valid & ready.
        solver_bookings: list[Booking] = list(in_house_emergencies)
        for b in sorted(store.bookings.values(), key=lambda x: (x.arrival_min, x.booking_id)):
            if b.booking_id in handled_bookings or not b.needs_room:
                continue
            if b.assigned_room is not None:
                room = store.rooms.get(b.assigned_room)
                hold = store.active_room_holds.get(b.assigned_room)
                if hold is not None and hold.must_be_empty and now < hold.end_at:
                    # Must vacate pre-assigned guest from held room too.
                    solver_bookings.append(b)
                    continue
                if room is not None and room.room not in reserved_rooms:
                    ok, _ = is_room_hard_suitable(b, room, overrides, allow_occupied_by_same=True, store=store)
                    if ok:
                        reserved_rooms.add(room.room)
                        handled_bookings.add(b.booking_id)
                        continue
            solver_bookings.append(b)

        if not solver_bookings:
            return

        candidate_rooms = [
            r
            for r in sorted(store.rooms.values(), key=lambda x: x.room)
            if r.room not in reserved_rooms
            and r.is_ready_for_assignment
            and r.room not in overrides.blocked_rooms
            and r.room not in overrides.out_of_order_rooms
            and r.floor not in overrides.blocked_floors
            and not (r.room in store.active_room_holds and now < store.active_room_holds[r.room].end_at)
        ]

        if not candidate_rooms:
            for b in solver_bookings:
                if b.status == BookingStatus.WAITING or b.is_active_in_house:
                    plan.warnings.append(f"No ready suitable rooms available right now for {b.booking_id}")
            return

        future_step_free = any(_effective_step_free(b, overrides) for b in solver_bookings)
        future_family = any(b.room_type == RoomType.FAMILY for b in solver_bookings)

        cost_matrix: list[list[Optional[int]]] = []
        penalties: list[int] = []
        for b in solver_bookings:
            row: list[Optional[int]] = []
            for r in candidate_rooms:
                if (b.booking_id, r.room) in store.rejected_assignments:
                    row.append(None)
                    continue
                ok, _ = is_room_hard_suitable(b, r, overrides, allow_occupied_by_same=b.is_active_in_house, store=store)
                if not ok:
                    row.append(None)
                else:
                    row.append(
                        score_assignment_cost(
                            b,
                            r,
                            overrides,
                            future_step_free_exists=future_step_free,
                            future_family_exists=future_family,
                        )
                    )
            cost_matrix.append(row)
            penalties.append(30000 if b.is_active_in_house else _unassigned_penalty(b, now, overrides))

        matched = _min_cost_assignment(solver_bookings, candidate_rooms, cost_matrix, penalties)

        for b_idx, b in enumerate(solver_bookings):
            if b_idx not in matched and (b.status == BookingStatus.WAITING or b.is_active_in_house):
                reasons = [
                    f"{r.room}:{'rejected_409' if (b.booking_id, r.room) in store.rejected_assignments else is_room_hard_suitable(b, r, overrides, allow_occupied_by_same=b.is_active_in_house, store=store)[1]}"
                    for r in candidate_rooms
                ]
                plan.warnings.append(
                    f"Unmatched waiting/in-house {b.booking_id} ({b.room_type.value}, comment={b.comment!r}): "
                    + ", ".join(reasons)
                )

        for b_idx, r_idx in matched.items():
            b = solver_bookings[b_idx]
            r = candidate_rooms[r_idx]
            eta = b.late_arrival_time if b.late_arrival_time is not None else b.arrival_min
            should_commit = (
                b.is_active_in_house
                or b.status == BookingStatus.WAITING
                or b.early_checkin_requested
                or eta - now <= lead_minutes
            )
            if not should_commit:
                # Hold reservation mentally in the global solver without locking prematurely.
                continue

            is_upgrade = ROOM_TYPE_RANK[r.room_type] > ROOM_TYPE_RANK[b.room_type]
            is_move = b.assigned_room is not None and b.assigned_room != r.room
            reasons: list[str] = []
            if b.is_active_in_house:
                prev_hold = store.active_room_holds.get(b.assigned_room) if b.assigned_room is not None else None
                prev_cap = _effective_max_floor_from_caps(b, store)
                prev_room = store.rooms.get(b.assigned_room) if b.assigned_room is not None else None
                if prev_hold is not None and prev_hold.must_be_empty and now < prev_hold.end_at:
                    reasons.append(f"notice relocation (room {b.assigned_room} held until {prev_hold.end_at // 60:02d}:{prev_hold.end_at % 60:02d})")
                elif prev_cap is not None and prev_room is not None and prev_room.floor > prev_cap[0]:
                    reasons.append(f"notice relocation (floor <= {prev_cap[0]})")
                else:
                    reasons.append("emergency relocation from unsafe/unsuitable room")
            elif b.status == BookingStatus.WAITING:
                reasons.append("guest waiting at desk")
            elif b.early_checkin_requested:
                reasons.append("early check-in requested")
            else:
                reasons.append(f"pre-assign for arrival {eta // 60:02d}:{eta % 60:02d}")
            if _effective_step_free(b, overrides):
                reasons.append("step_free floor 1")
            if is_upgrade:
                reasons.append(f"upgrade {b.room_type.value}->{r.room_type.value}")

            plan.assignments.append(
                AssignDecision(
                    booking_id=b.booking_id,
                    room=r.room,
                    reason=", ".join(reasons),
                    score=cost_matrix[b_idx][r_idx] or 0,
                    is_upgrade=is_upgrade,
                    is_move=is_move,
                    is_in_house_move=b.is_active_in_house and is_move,
                )
            )

    def _plan_cleans(
        self,
        store: StateStore,
        overrides: OverridesConfig,
        max_cleaners: int,
        plan: SchedulePlan,
    ) -> None:
        now = store.hotel_time
        if store.cleaners_blocked_until is not None and now < store.cleaners_blocked_until:
            return
        free_slots = max(0, max_cleaners - len(store.active_clean_jobs))
        if free_slots == 0:
            return
        waiting_needs_floor1 = any(
            b.needs_room and _effective_step_free(b, overrides) and b.assigned_room is None
            for b in store.bookings.values()
        )
        waiting_needs_family = any(
            b.needs_room and b.room_type == RoomType.FAMILY and b.assigned_room is None
            for b in store.bookings.values()
        )
        imminent_types = {
            b.room_type
            for b in store.bookings.values()
            if b.needs_room and b.assigned_room is None and (b.status == BookingStatus.WAITING or b.arrival_min - now <= 90)
        }

        candidates: list[DispatchDecision] = []
        force_set = set(overrides.force_clean_rooms)

        for room in store.rooms.values():
            # HARD RULE: NEVER send a cleaner into an occupied room.
            if room.is_occupied:
                if room.room in force_set:
                    plan.warnings.append(
                        f"Blocked force_clean on occupied room {room.room} (occupied by {room.occupied_by})"
                    )
                continue
            if room.is_cleaning or room.room in store.active_clean_jobs:
                continue
            if room.is_repairing or room.room in store.active_repair_jobs:
                continue

            is_forced = room.room in force_set
            if room.clean and not is_forced:
                continue

            # Compute urgency (lower score = higher priority).
            deadline = room.clean_deadline if room.clean_deadline is not None else (now + 240)
            remaining = deadline - now
            priority = remaining
            reason_parts = [f"SLA {remaining}m left"]

            if is_forced:
                priority -= 1000
                reason_parts.insert(0, "operator force_clean")
            hold = store.active_room_holds.get(room.room)
            if hold is not None and hold.must_be_clean and now < hold.end_at:
                priority -= 500
                reason_parts.insert(0, f"NOTICE clean by {hold.start_at // 60:02d}:{hold.start_at % 60:02d}")
            if room.floor == 1 and waiting_needs_floor1:
                priority -= 120
                reason_parts.append("needed for step_free")
            if room.room_type == RoomType.FAMILY and waiting_needs_family:
                priority -= 100
                reason_parts.append("family capacity")
            if room.room_type in imminent_types:
                priority -= 60
                reason_parts.append("imminent arrival")
            if room.reserved_by is not None:
                priority -= 140
                reason_parts.append(f"reserved for {room.reserved_by}")

            candidates.append(
                DispatchDecision(
                    kind="clean",
                    room=room.room,
                    reason=", ".join(reason_parts),
                    priority=priority,
                    dispatched_by="override" if is_forced else "auto",
                )
            )

        candidates.sort(key=lambda d: (d.priority, d.room))
        plan.cleans.extend(candidates[:free_slots])

    def _plan_repairs(
        self,
        store: StateStore,
        overrides: OverridesConfig,
        max_repairers: int,
        plan: SchedulePlan,
    ) -> None:
        now = store.hotel_time
        if store.repairers_blocked_until is not None and now < store.repairers_blocked_until:
            return
        free_slots = max(0, max_repairers - len(store.active_repair_jobs))
        if free_slots == 0:
            return
        force_set = set(overrides.force_repair_rooms)
        ooo_set = set(overrides.out_of_order_rooms)
        candidates: list[DispatchDecision] = []

        for room in store.rooms.values():
            if room.is_repairing or room.room in store.active_repair_jobs:
                continue
            if room.is_cleaning or room.room in store.active_clean_jobs:
                continue

            is_forced = room.room in force_set
            needs_repair = room.broken or room.room in ooo_set
            if not needs_repair and not is_forced:
                continue
            if room.is_occupied and not self.allow_repair_while_occupied and not is_forced and not room.broken_safety:
                plan.warnings.append(
                    f"Skipping repair on occupied room {room.room} (allow_repair_while_occupied=false)"
                )
                continue

            deadline = room.repair_deadline if room.repair_deadline is not None else (now + 120)
            remaining = deadline - now
            priority = remaining
            parts = [f"SLA {remaining}m left"]

            if is_forced:
                priority -= 1000
                parts.insert(0, "operator force_repair")
            hold = store.active_room_holds.get(room.room)
            if hold is not None and now < hold.end_at:
                priority -= 350
                parts.insert(0, f"NOTICE room hold by {hold.start_at // 60:02d}:{hold.start_at % 60:02d}")
            if room.broken_safety:
                priority -= 500
                parts.insert(0, "SAFETY hazard")
            if room.floor == 1:
                priority -= 80
                parts.append("floor 1")
            if room.room_type == RoomType.FAMILY:
                priority -= 50
                parts.append("family")
            if room.is_occupied:
                parts.append("occupied room")
            if room.broken_reason:
                parts.append(room.broken_reason[:40])

            candidates.append(
                DispatchDecision(
                    kind="repair",
                    room=room.room,
                    reason=", ".join(parts),
                    priority=priority,
                    dispatched_by="override" if is_forced else "auto",
                )
            )

        candidates.sort(key=lambda d: (d.priority, d.room))
        plan.repairs.extend(candidates[:free_slots])
