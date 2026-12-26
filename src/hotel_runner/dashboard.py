"""Rich TUI dashboard with clean plain-text fallback."""

from __future__ import annotations

from typing import Optional

from rich.console import Console
from rich.layout import Layout
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from hotel_runner.api_client import HotelApiClient
from hotel_runner.models import (
    HOTEL_DAY_END_MIN,
    HOTEL_DAY_START_MIN,
    BookingStatus,
    Room,
    format_hotel_time,
)
from hotel_runner.overrides import OverridesConfig
from hotel_runner.state import StateStore


def _room_cell(room: Optional[Room], room_num: int, overrides: OverridesConfig) -> Text:
    if room is None:
        return Text(f"{room_num}\n--", style="dim")
    kind = room.room_type.value[0].upper()
    tags: list[str] = []
    style = "green"
    if room.room in overrides.blocked_rooms or room.floor in overrides.blocked_floors:
        tags.append("BLK")
        style = "bold magenta"
    if room.broken or room.out_of_order:
        tags.append("BRK")
        style = "bold red"
    if room.is_repairing:
        tags.append("REP")
        style = "yellow"
    elif room.is_cleaning:
        tags.append("CLN")
        style = "cyan"
    elif not room.clean:
        tags.append("DRT")
        style = "dark_orange"
    if room.is_occupied:
        tags.append("OCC")
        if style == "green":
            style = "bold blue"
    elif room.reserved_by:
        tags.append("RES")
        if style == "green":
            style = "bright_green"
    if not tags:
        tags.append("RDY")
    return Text(f"{room_num} ({kind})\n{'/'.join(tags)}", style=style)


def render_dashboard(
    store: StateStore,
    overrides: OverridesConfig,
    client: HotelApiClient,
    *,
    control_url: str = "",
) -> Layout:
    """Build a Rich Layout representing live hotel state, SLAs, queues, and notices."""
    layout = Layout()
    layout.split_column(
        Layout(name="header", size=3),
        Layout(name="body", ratio=1),
        Layout(name="footer", size=10),
    )
    layout["body"].split_row(
        Layout(name="rooms", ratio=3),
        Layout(name="right", ratio=2),
    )
    layout["right"].split_column(
        Layout(name="sla", ratio=1),
        Layout(name="notices", ratio=1),
    )
    layout["footer"].split_row(
        Layout(name="metrics", ratio=2),
        Layout(name="actions", ratio=3),
    )

    # Header
    now = store.hotel_time
    pct = max(0.0, min(100.0, (now - HOTEL_DAY_START_MIN) / max(1, HOTEL_DAY_END_MIN - HOTEL_DAY_START_MIN) * 100))
    status_badge = " [bold red]PAUSED[/]" if overrides.paused else " [bold green]AUTO[/]"
    if store.day_finished:
        status_badge = " [bold cyan]FINISHED[/]"
    header_txt = (
        f"[bold]Azzurro Hotel Runner[/] | Clock: [bold cyan]{format_hotel_time(now)}[/] ({pct:.0f}%)"
        f" | Mode:{status_badge}"
        f" | Reqs: {client.total_requests} (429:{client.total_429}, 5xx:{client.total_5xx})"
        f" | Ctrl: {control_url or 'off'}"
    )
    layout["header"].update(Panel(header_txt, style="white on grey15"))

    # Room grid (4 floors x 5 rooms)
    room_table = Table(title="Rooms (Floor x Type: 1-2=S, 3-4=D, 5=F)", expand=True, show_lines=True)
    room_table.add_column("Floor", style="bold", width=6)
    for col in range(1, 6):
        label = "S" if col in (1, 2) else ("D" if col in (3, 4) else "F")
        room_table.add_column(f"x0{col} ({label})", justify="center")
    for floor in (4, 3, 2, 1):
        cells = [Text(f"F{floor}" + (" *" if floor == 1 else ""), style="bold")]
        for slot in range(1, 6):
            rn = floor * 100 + slot
            cells.append(_room_cell(store.rooms.get(rn), rn, overrides))
        room_table.add_row(*cells)

    staff_line = (
        f"Cleaners: {len(store.active_clean_jobs)}/{overrides.max_cleaners or 2} "
        f"({', '.join(f'{r}->{format_hotel_time(j.ends_at)}' for r, j in sorted(store.active_clean_jobs.items())) or 'idle'})"
        f"  |  Repair: {len(store.active_repair_jobs)}/{overrides.max_repairers or 1} "
        f"({', '.join(f'{r}->{format_hotel_time(j.ends_at)}' for r, j in sorted(store.active_repair_jobs.items())) or 'idle'})"
    )
    rooms_wrap = Layout()
    rooms_wrap.split_column(Layout(room_table), Layout(Panel(staff_line, title="Staff Queues"), size=3))
    layout["rooms"].update(rooms_wrap)

    # SLA warnings panel
    warnings = store.compute_sla_warnings()
    sla_table = Table(expand=True, show_header=True, header_style="bold")
    sla_table.add_column("Sev", width=8)
    sla_table.add_column("Cat", width=8)
    sla_table.add_column("Left", width=6)
    sla_table.add_column("Summary")
    for w in warnings[:8]:
        style = "bold red" if w.severity == "breached" else ("yellow" if w.severity == "critical" else "cyan")
        sla_table.add_row(Text(w.severity.upper(), style=style), w.category, f"{w.remaining_min}m", w.summary)
    if not warnings:
        sla_table.add_row(Text("OK", style="green"), "-", "-", "All SLAs healthy")
    layout["sla"].update(Panel(sla_table, title=f"SLA Risks ({len(warnings)})"))

    # Notices panel
    notice_lines: list[str] = []
    open_notices = [n for n in store.notices.values() if not n.acknowledged]
    for n in sorted(open_notices, key=lambda x: x.received_at, reverse=True)[:5]:
        dl = f" [by {format_hotel_time(n.deadline_min)}]" if n.deadline_min is not None else ""
        notice_lines.append(f"[bold yellow]{n.title}[/]{dl}: {n.text[:90]}")
        if n.suggested_actions:
            notice_lines.append(f"  [dim]-> {n.suggested_actions[0]}[/]")
    layout["notices"].update(
        Panel("\n".join(notice_lines) if notice_lines else "[dim]No active notices[/]", title=f"Notices ({len(open_notices)})")
    )

    # Metrics summary
    m = store.metrics
    waiting_cnt = sum(1 for b in store.bookings.values() if b.status == BookingStatus.WAITING)
    pending_msg = sum(1 for msg in store.messages.values() if not msg.replied)
    metrics_text = (
        f"Events: {m.events_processed} (dup skipped: {m.duplicate_events_skipped})\n"
        f"Arrivals: served={m.arrivals_served} waiting={waiting_cnt} left={m.guests_left}\n"
        f"Assigns: {m.assignments_made} (upgrades={m.upgrades_given}, moves={m.moves_made}, in-house={m.in_house_moves_made})\n"
        f"Cleans: disp={m.cleans_dispatched} done={m.cleans_completed} sla_miss={m.cleans_sla_breached}\n"
        f"Repairs: disp={m.repairs_dispatched} done={m.repairs_completed} sla_miss={m.repairs_sla_breached}\n"
        f"Replies: sent={m.replies_sent} pending={pending_msg} esc={m.escalations_sent} violations={m.constraint_violations}"
    )
    layout["metrics"].update(Panel(metrics_text, title="Scorecard"))

    # Recent actions
    actions_text = "\n".join(m.recent_actions[-8:]) if m.recent_actions else "[dim]Waiting for events...[/]"
    layout["actions"].update(Panel(actions_text, title="Recent Actions"))

    return layout


def print_plain_tick(store: StateStore, overrides: OverridesConfig, client: HotelApiClient, console: Console | None = None) -> None:
    """Compact single-line status update for non-TTY logs and CI."""
    m = store.metrics
    waiting_cnt = sum(1 for b in store.bookings.values() if b.status == BookingStatus.WAITING)
    pending_msg = sum(1 for msg in store.messages.values() if not msg.replied)
    mode = "PAUSED" if overrides.paused else "AUTO"
    line = (
        f"[{format_hotel_time(store.hotel_time)}] mode={mode} events={m.events_processed} "
        f"wait={waiting_cnt} assigns={m.assignments_made} cleans={len(store.active_clean_jobs)}/{overrides.max_cleaners or 2} "
        f"repairs={len(store.active_repair_jobs)}/{overrides.max_repairers or 1} pending_msg={pending_msg} "
        f"reqs={client.total_requests} violations={m.constraint_violations}"
    )
    if console:
        console.print(line)
    else:
        print(line, flush=True)
