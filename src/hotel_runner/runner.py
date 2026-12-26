"""Main autonomous hotel operations orchestrator loop."""

from __future__ import annotations

import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from rich.console import Console
from rich.live import Live

from hotel_runner.api_client import HotelApiClient, HotelApiError
from hotel_runner.config import RunnerConfig
from hotel_runner.control_server import ControlServer
from hotel_runner.dashboard import print_plain_tick, render_dashboard
from hotel_runner.logging_io import JsonlLogger
from hotel_runner.models import ControlCommand, GuestMessage, format_hotel_time, parse_hotel_time
from hotel_runner.overrides import OverridesManager
from hotel_runner.replies import ReplyDrafter, build_reply_drafter
from hotel_runner.reporter import build_summary, write_summary_reports
from hotel_runner.scheduler import HotelScheduler
from hotel_runner.state import StateStore


class HotelRunner:
    """Polls Azzurro API, reduces events, handles overrides, schedules ops, and logs everything."""

    def __init__(
        self,
        config: RunnerConfig,
        *,
        client: HotelApiClient | None = None,
        store: StateStore | None = None,
        scheduler: HotelScheduler | None = None,
        reply_drafter: ReplyDrafter | None = None,
        overrides_manager: OverridesManager | None = None,
        logger: JsonlLogger | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        enable_control_server: bool = True,
    ) -> None:
        self.config = config
        self.run_id = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        self.log_path = config.log_dir / f"run_{self.run_id}.jsonl"
        self.logger = logger or JsonlLogger(self.log_path, secret_to_redact=config.api_key)
        self.store = store or StateStore()
        self.client = client or HotelApiClient(
            config,
            logger=self.logger,
            on_hotel_time=self.store.advance_time,
        )
        self.scheduler = scheduler or HotelScheduler(
            assign_lead_minutes=config.assign_lead_minutes,
            max_cleaners=config.max_cleaners,
            max_repairers=config.max_repairers,
            allow_repair_while_occupied=config.allow_repair_while_occupied,
            relocate_on_safety_message=config.relocate_on_safety_message,
        )
        self.reply_drafter = reply_drafter or build_reply_drafter(config)
        self.overrides_mgr = overrides_manager or OverridesManager(config.overrides_path)
        self._sleep = sleep_fn or time.sleep
        self._warned_sla_keys: set[tuple[str, str, str]] = set()
        self._warned_plan_msgs: set[str] = set()
        self._stop_requested = False

        self.control_server: Optional[ControlServer] = None
        if enable_control_server and config.control_port > 0:
            self.control_server = ControlServer(
                host=config.control_host,
                port=config.control_port,
                token=config.control_token,
                state_provider=self.export_control_state,
                notices_provider=self.export_notices,
            )

    def export_control_state(self) -> dict:
        warnings = [w.model_dump(mode="json") for w in self.store.compute_sla_warnings()]
        return {
            "hotel_time": format_hotel_time(self.store.hotel_time),
            "day_finished": self.store.day_finished,
            "paused": self.overrides_mgr.current.paused,
            "overrides": self.overrides_mgr.current.model_dump(mode="json"),
            "active_clean_jobs": {str(k): v.model_dump(mode="json") for k, v in self.store.active_clean_jobs.items()},
            "active_repair_jobs": {str(k): v.model_dump(mode="json") for k, v in self.store.active_repair_jobs.items()},
            "pending_messages": [
                {"message_id": m.message_id, "text": m.text, "safety_risk": m.safety_risk, "deadline": format_hotel_time(m.effective_deadline())}
                for m in self.store.messages.values()
                if not m.replied
            ],
            "sla_warnings": warnings,
            "metrics": {
                "events_processed": self.store.metrics.events_processed,
                "assignments_made": self.store.metrics.assignments_made,
                "guests_left": self.store.metrics.guests_left,
                "replies_sent": self.store.metrics.replies_sent,
                "constraint_violations": self.store.metrics.constraint_violations,
            },
        }

    def export_notices(self) -> list[dict]:
        return [n.model_dump(mode="json") for n in self.store.notices.values()]

    # ── Lifecycle ─────────────────────────────────────────────────────

    def bootstrap(self) -> None:
        """Initial state sync on startup."""
        self.logger.log(
            "startup",
            hotel_time=self.store.hotel_time,
            message=f"Starting runner against {self.config.base_url} (key={self.config.masked_api_key()})",
            data={"run_id": self.run_id, "overrides_path": str(self.config.overrides_path)},
        )
        if self.control_server is not None:
            try:
                self.control_server.start()
                self.logger.log(
                    "control_server",
                    hotel_time=self.store.hotel_time,
                    message=f"Control API listening on http://{self.config.control_host}:{self.control_server.bound_port}",
                )
            except OSError as exc:
                self.logger.log(
                    "control_server",
                    hotel_time=self.store.hotel_time,
                    level="WARNING",
                    message=(
                        f"Could not bind control API on {self.config.control_host}:{self.config.control_port} "
                        f"({exc}); continuing with overrides.json hot-reload only"
                    ),
                )
                self.control_server = None

        status = self.client.get_status()
        self.store.apply_status(status)
        rooms = self.client.get_rooms()
        self.store.apply_rooms_snapshot(rooms)
        bookings = self.client.get_bookings()
        self.store.apply_bookings_snapshot(bookings)
        self._poll_events()

    def step_once(self) -> None:
        """Execute a single deterministic poll -> reduce -> override -> decide -> act tick."""
        # 1. Hot-reload overrides.json if edited mid-day.
        if self.overrides_mgr.reload():
            self.logger.log(
                "override",
                hotel_time=self.store.hotel_time,
                message="Reloaded overrides.json",
                data=self.overrides_mgr.current.model_dump(mode="json"),
            )
        if self.overrides_mgr.last_error:
            self.logger.log(
                "error",
                hotel_time=self.store.hotel_time,
                level="WARNING",
                message=self.overrides_mgr.last_error,
            )

        # 2. Drain any queued HTTP control commands.
        if self.control_server is not None:
            for cmd in self.control_server.drain_commands():
                self._execute_control_command(cmd)

        # 3. Poll /status and drain /events pages (authoritative source).
        status = self.client.get_status()
        self.store.apply_status(status)
        self._poll_events()

        # 4. Periodic snapshot refreshes (and immediate /rooms sync when a clean/repair timer elapsed).
        if (
            self.store.needs_rooms_refresh
            or self.store.last_rooms_refresh is None
            or self.store.hotel_time - self.store.last_rooms_refresh >= self.config.rooms_refresh_minutes
        ):
            rooms_rows = self.client.get_rooms()
            self.store.apply_rooms_snapshot(rooms_rows)
            self.logger.log(
                "rooms_snapshot",
                hotel_time=self.store.hotel_time,
                message=f"refreshed {len(rooms_rows)} rooms",
                data={
                    "rooms": [
                        {
                            "room": rm.room,
                            "type": rm.room_type.value,
                            "clean": rm.clean,
                            "broken": rm.broken,
                            "ooo": rm.out_of_order,
                            "occ": rm.occupied_by,
                        }
                        for rm in sorted(self.store.rooms.values(), key=lambda x: x.room)
                    ]
                },
            )

        if (
            self.store.needs_bookings_refresh
            or self.store.last_bookings_refresh is None
            or self.store.hotel_time - self.store.last_bookings_refresh >= self.config.bookings_refresh_minutes
        ):
            bookings_rows = self.client.get_bookings()
            self.store.apply_bookings_snapshot(bookings_rows)
            self.logger.log(
                "bookings_snapshot",
                hotel_time=self.store.hotel_time,
                message=f"refreshed {len(bookings_rows)} bookings",
                data={
                    "bookings": [
                        {
                            "booking_id": r.get("booking_id") or r.get("id"),
                            "guest": r.get("guest") or r.get("guest_name"),
                            "room_type": r.get("room_type") or r.get("type"),
                            "step_free": r.get("step_free"),
                            "arrival": r.get("arrival") or r.get("arrival_time"),
                            "room": r.get("room") or r.get("assigned_room"),
                            "status": r.get("status"),
                            "comment": r.get("comment"),
                        }
                        for r in bookings_rows
                    ]
                },
            )

        if self.store.day_finished:
            return

        overrides = self.overrides_mgr.current

        # 5. Execute any one-shot manual replies queued in overrides.json.
        self._process_queued_manual_replies()

        # 6. Auto-replies (strictly once per message_id; safety first).
        if not overrides.is_category_paused("reply"):
            self._process_auto_replies()

        # 7. Schedule room assignments, cleaning, and repairs.
        plan = self.scheduler.plan(self.store, overrides)
        for warning in plan.warnings:
            if warning not in self._warned_plan_msgs:
                self._warned_plan_msgs.add(warning)
                self.logger.log("decision_warning", hotel_time=self.store.hotel_time, level="WARNING", message=warning)

        for assignment in plan.assignments:
            self._execute_assign(
                assignment.booking_id,
                assignment.room,
                reason=assignment.reason,
                operator_override=assignment.operator_override,
            )

        for clean_cmd in plan.cleans:
            if self._execute_clean(clean_cmd.room, reason=clean_cmd.reason, dispatched_by=clean_cmd.dispatched_by):
                if clean_cmd.dispatched_by == "override":
                    self.overrides_mgr.consume_queued_action("clean", clean_cmd.room)

        for repair_cmd in plan.repairs:
            if self._execute_repair(repair_cmd.room, reason=repair_cmd.reason, dispatched_by=repair_cmd.dispatched_by):
                if repair_cmd.dispatched_by == "override":
                    self.overrides_mgr.consume_queued_action("repair", repair_cmd.room)

        # 8. Log new SLA risk warnings once per severity tier.
        for sla in self.store.compute_sla_warnings():
            key = (sla.category, sla.target_id, sla.severity)
            if key not in self._warned_sla_keys:
                self._warned_sla_keys.add(key)
                self.logger.log(
                    "sla_warning",
                    hotel_time=self.store.hotel_time,
                    level="ERROR" if sla.severity == "breached" else "WARNING",
                    message=sla.summary,
                    data=sla.model_dump(mode="json"),
                )

    def run_until_done(self, *, max_ticks: int | None = None) -> dict:
        """Run the full hotel day loop with live TUI (or plain output) until finished."""
        console = Console()
        use_live = self.config.use_tui and sys.stdout.isatty()
        control_url = (
            f"http://{self.config.control_host}:{self.control_server.bound_port}"
            if self.control_server is not None
            else ""
        )

        try:
            self.bootstrap()
            if self.control_server is not None:
                control_url = f"http://{self.config.control_host}:{self.control_server.bound_port}"

            ticks = 0
            if use_live:
                with Live(
                    render_dashboard(self.store, self.overrides_mgr.current, self.client, control_url=control_url),
                    console=console,
                    refresh_per_second=4,
                    screen=False,
                ) as live:
                    while not self._stop_requested and not self.store.day_finished:
                        self.step_once()
                        ticks += 1
                        live.update(
                            render_dashboard(
                                self.store, self.overrides_mgr.current, self.client, control_url=control_url
                            )
                        )
                        if max_ticks is not None and ticks >= max_ticks:
                            break
                        if not self.store.day_finished:
                            self._sleep(self.config.poll_interval_seconds)
            else:
                while not self._stop_requested and not self.store.day_finished:
                    self.step_once()
                    ticks += 1
                    print_plain_tick(self.store, self.overrides_mgr.current, self.client, console=console)
                    if max_ticks is not None and ticks >= max_ticks:
                        break
                    if not self.store.day_finished:
                        self._sleep(self.config.poll_interval_seconds)
        except KeyboardInterrupt:
            self._stop_requested = True
            self.logger.log("shutdown", hotel_time=self.store.hotel_time, message="Interrupted by operator")
        finally:
            if self.control_server is not None:
                self.control_server.stop()

        summary = build_summary(self.store, self.client, log_path=self.log_path)
        json_path, md_path = write_summary_reports(summary, self.config.log_dir, self.run_id)
        self.logger.log("summary", hotel_time=self.store.hotel_time, message="Run complete", data=summary)
        console.print(f"\n[bold green]Run finished at {summary['final_hotel_time']}[/]")
        console.print(f"Summary JSON: [cyan]{json_path}[/]")
        console.print(f"Summary MD:   [cyan]{md_path}[/]")
        console.print(f"Event log:    [cyan]{self.log_path}[/]")
        return summary

    def close(self) -> None:
        if self.control_server is not None:
            self.control_server.stop()
        closer = getattr(self.reply_drafter, "close", None)
        if callable(closer):
            closer()
        self.client.close()
        self.logger.close()

    # ── Event polling ─────────────────────────────────────────────────

    def _poll_events(self) -> None:
        for _ in range(self.config.max_event_pages_per_tick):
            prev_cursor = self.store.cursor
            page = self.client.get_events(after=prev_cursor)
            if not page.events:
                if page.next_cursor is not None:
                    self.store.cursor = page.next_cursor
                break
            for raw_ev in page.events:
                tag = self.store.apply_event(raw_ev)
                rec_type = "notice" if tag == "notice" else "event"
                self.logger.log(
                    rec_type,
                    hotel_time=self.store.hotel_time,
                    level="WARNING" if tag == "notice" else "INFO",
                    message=f"event={tag}",
                    data=raw_ev,
                )
            if page.next_cursor is not None:
                self.store.cursor = page.next_cursor
            if not page.has_more or self.store.cursor == prev_cursor:
                break

    # ── Actions ───────────────────────────────────────────────────────

    def _execute_control_command(self, cmd: ControlCommand) -> None:
        p = cmd.payload
        self.logger.log("override", hotel_time=self.store.hotel_time, message=f"control:{cmd.action}", data=p)
        if cmd.action == "pause":
            patch: dict = {"paused": True}
            if isinstance(p.get("categories"), list):
                patch["pause_categories"] = p["categories"]
            self.overrides_mgr.update(patch)
            self.store.record_action_log("OPERATOR PAUSE")
        elif cmd.action == "resume":
            self.overrides_mgr.update({"paused": False, "pause_categories": []})
            self.store.record_action_log("OPERATOR RESUME")
        elif cmd.action == "update_overrides":
            self.overrides_mgr.update(p)
            self.store.record_action_log("OPERATOR OVERRIDES UPDATED")
        elif cmd.action == "assign":
            bid = str(p["booking_id"])
            room = int(p["room"])
            self._execute_assign(bid, room, reason="operator HTTP command", operator_override=True)
        elif cmd.action == "clean":
            self._execute_clean(int(p["room"]), reason="operator HTTP command", dispatched_by="override")
        elif cmd.action == "repair":
            self._execute_repair(int(p["room"]), reason="operator HTTP command", dispatched_by="override")
        elif cmd.action == "reply":
            self._execute_reply(
                str(p["message_id"]),
                str(p["text"]),
                list(p.get("topics") or ["question"]),
                bool(p.get("escalate", False)),
                dispatched_by="override",
            )

    def _process_queued_manual_replies(self) -> None:
        for entry in list(self.overrides_mgr.current.queued_replies):
            msg = self.store.messages.get(entry.message_id)
            if msg and msg.replied:
                self.overrides_mgr.consume_queued_action("reply", entry.message_id)
                continue
            ok = self._execute_reply(
                entry.message_id,
                entry.text,
                entry.topics,
                entry.escalate,
                dispatched_by="override",
            )
            if ok:
                self.overrides_mgr.consume_queued_action("reply", entry.message_id)

    def _process_auto_replies(self) -> None:
        pending: list[GuestMessage] = [m for m in self.store.messages.values() if not m.replied]
        pending.sort(key=lambda m: (0 if m.safety_risk else 1, m.effective_deadline(), m.message_id))
        for msg in pending:
            booking = self.store.bookings.get(msg.booking_id) if msg.booking_id else None
            room = self.store.rooms.get(msg.room) if msg.room is not None else None
            draft = self.reply_drafter.draft_reply(msg, booking=booking, room=room)
            self._execute_reply(
                msg.message_id,
                draft.text,
                draft.topics,
                draft.escalate,
                dispatched_by=draft.source,
            )

    def _execute_assign(self, booking_id: str, room: int, *, reason: str, operator_override: bool = False) -> bool:
        try:
            self.client.assign(booking_id, room)
        except HotelApiError as exc:
            self.store.metrics.action_errors += 1
            if exc.status_code == 409:
                # Cool down rejected (booking, room) pairs and sync /rooms to avoid 409 storms.
                self.store.rejected_assignments[(booking_id, room)] = self.store.hotel_time + 15
                self.store.needs_rooms_refresh = True
            self.logger.log(
                "error",
                hotel_time=self.store.hotel_time,
                level="ERROR",
                message=f"POST /assign({booking_id}, {room}) failed: {exc}",
                data={"status_code": exc.status_code, "booking_id": booking_id, "room": room},
            )
            return False
        self.store.record_assignment(booking_id, room, reason=reason, operator_override=operator_override)
        self.logger.log(
            "action",
            hotel_time=self.store.hotel_time,
            message=f"assign {booking_id} -> {room}",
            data={"booking_id": booking_id, "room": room, "reason": reason, "operator_override": operator_override},
        )
        return True

    def _execute_clean(self, room: int, *, reason: str, dispatched_by: str = "auto") -> bool:
        room_obj = self.store.rooms.get(room)
        if room_obj is not None and room_obj.is_occupied:
            self.logger.log(
                "decision_warning",
                hotel_time=self.store.hotel_time,
                level="ERROR",
                message=f"Refusing POST /clean on occupied room {room} (occupied by {room_obj.occupied_by})",
            )
            return False
        try:
            self.client.clean(room)
        except HotelApiError as exc:
            self.store.metrics.action_errors += 1
            if exc.status_code == 409 and "until" in str(exc).lower():
                until = parse_hotel_time(str(exc))
                if until is not None:
                    self.store.cleaners_blocked_until = until
            self.logger.log(
                "error",
                hotel_time=self.store.hotel_time,
                level="ERROR",
                message=f"POST /clean({room}) failed: {exc}",
                data={"status_code": exc.status_code, "room": room},
            )
            return False
        self.store.record_clean_dispatched(room, reason=reason, dispatched_by=dispatched_by)
        self.logger.log(
            "action",
            hotel_time=self.store.hotel_time,
            message=f"clean room {room}",
            data={"room": room, "reason": reason, "dispatched_by": dispatched_by},
        )
        return True

    def _execute_repair(self, room: int, *, reason: str, dispatched_by: str = "auto") -> bool:
        try:
            self.client.repair(room)
        except HotelApiError as exc:
            self.store.metrics.action_errors += 1
            if exc.status_code == 409 and "until" in str(exc).lower():
                until = parse_hotel_time(str(exc))
                if until is not None:
                    self.store.repairers_blocked_until = until
            elif exc.status_code in (400, 404, 409, 422) and any(
                phrase in str(exc).lower()
                for phrase in ("not broken", "nothing to repair", "no repair needed", "no active issue", "already fixed")
            ):
                # Server confirmed nothing is broken in this room; clear message-inferred flag.
                self.store.message_reported_broken_rooms.discard(room)
                rm = self.store.rooms.get(room)
                if rm:
                    rm.broken = False
                    rm.broken_safety = False
                    rm.broken_since = None
            self.logger.log(
                "error",
                hotel_time=self.store.hotel_time,
                level="ERROR",
                message=f"POST /repair({room}) failed: {exc}",
                data={"status_code": exc.status_code, "room": room},
            )
            return False
        self.store.record_repair_dispatched(room, reason=reason, dispatched_by=dispatched_by)
        self.logger.log(
            "action",
            hotel_time=self.store.hotel_time,
            message=f"repair room {room}",
            data={"room": room, "reason": reason, "dispatched_by": dispatched_by},
        )
        return True

    def _execute_reply(
        self,
        message_id: str,
        text: str,
        topics: list[str],
        escalate: bool,
        *,
        dispatched_by: str = "auto",
    ) -> bool:
        msg = self.store.messages.get(message_id)
        if msg and msg.replied:
            return True
        try:
            self.client.reply(message_id, text, topics, escalate)
        except HotelApiError as exc:
            if exc.status_code == 409 or "already" in str(exc).lower():
                if msg:
                    msg.replied = True
                self.logger.log(
                    "action",
                    hotel_time=self.store.hotel_time,
                    message=f"reply {message_id} (confirmed already replied via 409)",
                    data={"message_id": message_id, "topics": topics, "escalate": escalate, "source": dispatched_by},
                )
                return True
            self.store.metrics.action_errors += 1
            self.logger.log(
                "error",
                hotel_time=self.store.hotel_time,
                level="ERROR",
                message=f"POST /reply({message_id}) failed: {exc}",
                data={"status_code": exc.status_code, "message_id": message_id},
            )
            return False
        self.store.record_reply_sent(message_id, text, topics, escalate, dispatched_by=dispatched_by)
        self.logger.log(
            "action",
            hotel_time=self.store.hotel_time,
            message=f"reply {message_id}",
            data={"message_id": message_id, "topics": topics, "escalate": escalate, "text": text, "source": dispatched_by},
        )
        return True
