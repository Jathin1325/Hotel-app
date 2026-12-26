"""Append-only structured JSONL logging with secret redaction and replay."""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from hotel_runner.models import format_hotel_time

_SENSITIVE_KEYS = {"authorization", "api_key", "hotel_api_key", "llm_api_key", "token", "secret"}


def _redact(value: Any, secret: str = "") -> Any:
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            if str(k).lower() in _SENSITIVE_KEYS:
                cleaned[k] = "***REDACTED***"
            else:
                cleaned[k] = _redact(v, secret)
        return cleaned
    if isinstance(value, list):
        return [_redact(item, secret) for item in value]
    if isinstance(value, str) and secret and secret in value:
        return value.replace(secret, "***REDACTED***")
    return value


class JsonlLogger:
    """Thread-safe append-only JSONL event and action logger."""

    def __init__(self, path: Path, *, secret_to_redact: str = "") -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._secret = secret_to_redact
        self._lock = threading.Lock()
        self._fh = self.path.open("a", encoding="utf-8")

    def log(
        self,
        record_type: str,
        *,
        hotel_time: Optional[int] = None,
        level: str = "INFO",
        message: str = "",
        data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "level": level,
            "hotel_time": format_hotel_time(hotel_time) if hotel_time is not None else None,
            "hotel_min": hotel_time,
            "type": record_type,
            "message": _redact(message, self._secret),
            "data": _redact(data or {}, self._secret),
        }
        line = json.dumps(entry, default=str, ensure_ascii=False)
        with self._lock:
            self._fh.write(line + "\n")
            self._fh.flush()
        return entry

    def close(self) -> None:
        with self._lock:
            if not self._fh.closed:
                self._fh.close()

    def __enter__(self) -> "JsonlLogger":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


def iter_jsonl(path: Path) -> Iterator[dict[str, Any]]:
    """Stream records from a JSONL log file, skipping blank or corrupt trailing lines."""
    with Path(path).open("r", encoding="utf-8") as fh:
        for line in fh:
            text = line.strip()
            if not text:
                continue
            try:
                yield json.loads(text)
            except json.JSONDecodeError:
                continue


def summarize_jsonl(path: Path) -> dict[str, Any]:
    """Build a compact audit summary from a saved JSONL run log."""
    counts: dict[str, int] = {}
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    notices: list[dict[str, Any]] = []
    actions: list[dict[str, Any]] = []
    first_time: Optional[str] = None
    last_time: Optional[str] = None
    total = 0

    for rec in iter_jsonl(path):
        total += 1
        rec_type = str(rec.get("type", "unknown"))
        counts[rec_type] = counts.get(rec_type, 0) + 1
        ht = rec.get("hotel_time")
        if ht:
            if first_time is None:
                first_time = ht
            last_time = ht
        if rec_type == "error" or rec.get("level") == "ERROR":
            errors.append(rec)
        elif rec_type == "sla_warning":
            warnings.append(rec)
        elif rec_type == "notice":
            notices.append(rec)
        elif rec_type == "action":
            actions.append(rec)

    return {
        "log_path": str(path),
        "total_records": total,
        "time_span": {"start": first_time, "end": last_time},
        "counts_by_type": counts,
        "actions_count": len(actions),
        "notices_count": len(notices),
        "sla_warnings_count": len(warnings),
        "errors_count": len(errors),
        "recent_errors": errors[-5:],
        "notices": notices,
        "actions": actions,
    }
