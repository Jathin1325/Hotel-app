"""Hot-reloadable mid-day overrides file with atomic updates."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field

from hotel_runner.models import ALLOWED_TOPICS, coerce_room_number


class QueuedManualReply(BaseModel):
    model_config = ConfigDict(extra="ignore")

    message_id: str
    text: str
    topics: list[str] = Field(default_factory=lambda: ["question"])
    escalate: bool = False


class OverridesConfig(BaseModel):
    """Operator overrides hot-reloaded mid-day without restarting the runner."""

    model_config = ConfigDict(extra="ignore")

    paused: bool = False
    pause_categories: list[str] = Field(default_factory=list)
    blocked_rooms: list[int] = Field(default_factory=list)
    out_of_order_rooms: list[int] = Field(default_factory=list)
    blocked_floors: list[int] = Field(default_factory=list)
    noisy_floors: list[int] = Field(default_factory=list)
    elevator_working: bool = True
    force_step_free_bookings: list[str] = Field(default_factory=list)
    pinned_assignments: dict[str, int] = Field(default_factory=dict)
    force_clean_rooms: list[int] = Field(default_factory=list)
    force_repair_rooms: list[int] = Field(default_factory=list)
    queued_replies: list[QueuedManualReply] = Field(default_factory=list)
    room_attributes: dict[str, list[str]] = Field(default_factory=dict)
    booking_notes: dict[str, str] = Field(default_factory=dict)
    max_cleaners: Optional[int] = None
    max_repairers: Optional[int] = None
    assign_lead_minutes: Optional[int] = None

    def is_category_paused(self, category: str) -> bool:
        if self.paused:
            return True
        return category.lower() in {c.strip().lower() for c in self.pause_categories}

    def get_room_attrs(self, room_num: int) -> set[str]:
        raw = self.room_attributes.get(str(room_num), [])
        return {str(a).strip().lower() for a in raw if str(a).strip()}


class OverridesManager:
    """Watches overrides.json by mtime and safely reloads valid edits."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.current = OverridesConfig()
        self._last_mtime_ns: Optional[int] = None
        self.last_error: Optional[str] = None
        self.reload(force=True)

    def reload(self, *, force: bool = False) -> bool:
        """Reload file if modified. Returns True when a new valid config was loaded."""
        if not self.path.exists():
            if force:
                self.current = OverridesConfig()
                self._last_mtime_ns = None
            return False

        try:
            stat = self.path.stat()
        except OSError as exc:
            self.last_error = f"stat failed: {exc}"
            return False

        if not force and self._last_mtime_ns == stat.st_mtime_ns:
            return False

        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("overrides.json root must be a JSON object")
            parsed = self._parse_lenient(raw)
        except Exception as exc:
            # Keep last known-good overrides when a human is mid-edit.
            self.last_error = f"Invalid overrides.json kept previous state: {exc}"
            return False

        self.current = parsed
        self._last_mtime_ns = stat.st_mtime_ns
        self.last_error = None
        return True

    def save(self, config: OverridesConfig) -> None:
        """Atomically persist overrides so the watcher never reads a partial write."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(config.model_dump(mode="json"), indent=2) + "\n"
        fd, tmp_name = tempfile.mkstemp(dir=str(self.path.parent), prefix=".overrides.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, self.path)
        finally:
            if os.path.exists(tmp_name):
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
        self.current = config
        self.last_error = None
        try:
            self._last_mtime_ns = self.path.stat().st_mtime_ns
        except OSError:
            self._last_mtime_ns = None

    def update(self, patch: dict[str, Any]) -> OverridesConfig:
        """Merge a patch dict onto current overrides and persist atomically."""
        merged = self.current.model_dump(mode="json")
        for key, value in patch.items():
            if key == "pinned_assignments" and isinstance(value, dict):
                merged.setdefault("pinned_assignments", {}).update(value)
            elif key == "booking_notes" and isinstance(value, dict):
                merged.setdefault("booking_notes", {}).update(value)
            elif key == "room_attributes" and isinstance(value, dict):
                merged.setdefault("room_attributes", {}).update(value)
            elif key == "queued_replies" and isinstance(value, list):
                existing = merged.setdefault("queued_replies", [])
                seen = {r.get("message_id") for r in existing if isinstance(r, dict)}
                for item in value:
                    if isinstance(item, dict) and item.get("message_id") not in seen:
                        existing.append(item)
                        seen.add(item.get("message_id"))
            elif key in {
                "blocked_rooms",
                "out_of_order_rooms",
                "blocked_floors",
                "noisy_floors",
                "force_step_free_bookings",
                "force_clean_rooms",
                "force_repair_rooms",
                "pause_categories",
            } and isinstance(value, list):
                merged[key] = value
            else:
                merged[key] = value
        updated = self._parse_lenient(merged)
        self.save(updated)
        return updated

    def consume_queued_action(self, category: str, target: int | str) -> None:
        """Remove one-shot queued clean/repair/reply items after execution."""
        data = self.current.model_dump(mode="json")
        changed = False
        if category == "clean" and target in data["force_clean_rooms"]:
            data["force_clean_rooms"] = [r for r in data["force_clean_rooms"] if r != target]
            changed = True
        elif category == "repair" and target in data["force_repair_rooms"]:
            data["force_repair_rooms"] = [r for r in data["force_repair_rooms"] if r != target]
            changed = True
        elif category == "reply":
            before = len(data["queued_replies"])
            data["queued_replies"] = [r for r in data["queued_replies"] if r.get("message_id") != target]
            changed = len(data["queued_replies"]) != before
        if changed:
            self.save(self._parse_lenient(data))

    @staticmethod
    def _parse_lenient(raw: dict[str, Any]) -> OverridesConfig:
        # Normalize pinned room values and room lists cleanly.
        data = dict(raw)
        for key in ("blocked_rooms", "out_of_order_rooms", "force_clean_rooms", "force_repair_rooms"):
            if key in data and isinstance(data[key], list):
                rooms: list[int] = []
                for item in data[key]:
                    num = coerce_room_number(item)
                    if num is not None and num not in rooms:
                        rooms.append(num)
                data[key] = rooms
        if isinstance(data.get("pinned_assignments"), dict):
            pins: dict[str, int] = {}
            for bid, val in data["pinned_assignments"].items():
                num = coerce_room_number(val)
                if num is not None:
                    pins[str(bid)] = num
            data["pinned_assignments"] = pins
        if isinstance(data.get("queued_replies"), list):
            normalized_replies = []
            for entry in data["queued_replies"]:
                if not isinstance(entry, dict) or not entry.get("message_id") or not entry.get("text"):
                    continue
                topics = [
                    str(t).strip().lower()
                    for t in (entry.get("topics") or ["question"])
                    if str(t).strip().lower() in ALLOWED_TOPICS
                ] or ["question"]
                normalized_replies.append(
                    {
                        "message_id": str(entry["message_id"]),
                        "text": str(entry["text"]),
                        "topics": topics,
                        "escalate": bool(entry.get("escalate", False)),
                    }
                )
            data["queued_replies"] = normalized_replies
        return OverridesConfig.model_validate(data)
