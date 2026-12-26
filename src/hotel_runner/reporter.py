"""Final run scorecard and JSON/Markdown report generation."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from hotel_runner.api_client import HotelApiClient
from hotel_runner.models import format_hotel_time
from hotel_runner.state import StateStore


def build_summary(store: StateStore, client: HotelApiClient, *, log_path: Path | None = None) -> dict[str, Any]:
    m = store.metrics
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "final_hotel_time": format_hotel_time(store.hotel_time),
        "day_finished": store.day_finished,
        "log_path": str(log_path) if log_path else None,
        "api": {
            "total_requests": client.total_requests,
            "total_retries": client.total_retries,
            "total_429": client.total_429,
            "total_5xx": client.total_5xx,
            "total_errors": client.total_errors,
            "rate_limiter_waits": client.rate_limiter.total_waits,
            "rate_limiter_wait_seconds": round(client.rate_limiter.total_wait_seconds, 3),
        },
        "operations": {
            "events_processed": m.events_processed,
            "duplicate_events_skipped": m.duplicate_events_skipped,
            "assignments_made": m.assignments_made,
            "upgrades_given": m.upgrades_given,
            "moves_made": m.moves_made,
            "in_house_moves_made": m.in_house_moves_made,
            "arrivals_served": m.arrivals_served,
            "guests_left": m.guests_left,
            "cleans_dispatched": m.cleans_dispatched,
            "cleans_completed": m.cleans_completed,
            "cleans_sla_breached": m.cleans_sla_breached,
            "max_clean_wait_min": m.max_clean_wait_min,
            "repairs_dispatched": m.repairs_dispatched,
            "repairs_completed": m.repairs_completed,
            "repairs_sla_breached": m.repairs_sla_breached,
            "max_repair_wait_min": m.max_repair_wait_min,
            "replies_sent": m.replies_sent,
            "replies_sla_breached": m.replies_sla_breached,
            "safety_replies_sent": m.safety_replies_sent,
            "safety_replies_breached": m.safety_replies_breached,
            "escalations_sent": m.escalations_sent,
            "notices_received": m.notices_received,
            "constraint_violations": m.constraint_violations,
            "manual_overrides_applied": m.manual_overrides_applied,
            "action_errors": m.action_errors,
        },
        "server_status": store.status_payload,
    }


def write_summary_reports(summary: dict[str, Any], out_dir: Path, run_id: str) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / f"summary_{run_id}.json"
    md_path = out_dir / f"summary_{run_id}.md"

    json_path.write_text(json.dumps(summary, indent=2, default=str) + "\n", encoding="utf-8")

    ops = summary["operations"]
    api = summary["api"]
    lines = [
        f"# Azzurro Hotel Runner Summary ({run_id})",
        "",
        f"- **Final hotel time:** `{summary['final_hotel_time']}`",
        f"- **Day finished:** `{summary['day_finished']}`",
        f"- **Event/action log:** `{summary['log_path']}`",
        "",
        "## Operations Scorecard",
        "| Metric | Value |",
        "| --- | ---: |",
        f"| Events processed | {ops['events_processed']} |",
        f"| Assignments made | {ops['assignments_made']} |",
        f"| Upgrades given | {ops['upgrades_given']} |",
        f"| Moves made (in-house) | {ops['moves_made']} ({ops['in_house_moves_made']}) |",
        f"| Arrivals served / left | {ops['arrivals_served']} / {ops['guests_left']} |",
        f"| Cleans completed / SLA missed | {ops['cleans_completed']} / {ops['cleans_sla_breached']} |",
        f"| Repairs completed / SLA missed | {ops['repairs_completed']} / {ops['repairs_sla_breached']} |",
        f"| Replies sent / SLA missed | {ops['replies_sent']} / {ops['replies_sla_breached']} |",
        f"| Safety replies / SLA missed | {ops['safety_replies_sent']} / {ops['safety_replies_breached']} |",
        f"| Escalations sent | {ops['escalations_sent']} |",
        f"| Notices received | {ops['notices_received']} |",
        f"| Constraint violations | {ops['constraint_violations']} |",
        f"| Manual overrides applied | {ops['manual_overrides_applied']} |",
        "",
        "## API & Rate Limit Telemetry",
        "| Metric | Value |",
        "| --- | ---: |",
        f"| Total HTTP requests | {api['total_requests']} |",
        f"| Retries (429 / 5xx) | {api['total_retries']} ({api['total_429']} / {api['total_5xx']}) |",
        f"| Rate-limiter waits | {api['rate_limiter_waits']} ({api['rate_limiter_wait_seconds']}s) |",
        f"| Non-retryable errors | {api['total_errors']} |",
        "",
    ]
    md_path.write_text("\n".join(lines), encoding="utf-8")
    return json_path, md_path
