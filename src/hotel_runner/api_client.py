"""HTTP client for the Azzurro Hotels API with rate limiting and retries."""

from __future__ import annotations

import random
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

import httpx

from hotel_runner.config import RunnerConfig
from hotel_runner.logging_io import JsonlLogger
from hotel_runner.models import ALLOWED_TOPICS, parse_hotel_time
from hotel_runner.rate_limiter import SlidingWindowRateLimiter


class HotelApiError(RuntimeError):
    """Structured error raised when an Azzurro API request fails."""

    def __init__(
        self,
        message: str,
        *,
        status_code: Optional[int] = None,
        method: str = "",
        path: str = "",
        body: Any = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.method = method
        self.path = path
        self.body = body


@dataclass(slots=True)
class EventsPage:
    events: list[dict[str, Any]]
    next_cursor: Optional[str | int]
    has_more: bool
    raw: dict[str, Any] | list[Any]


def _extract_hotel_time(payload: Any, headers: httpx.Headers) -> Optional[int]:
    for header_name in ("x-hotel-time", "hotel-time", "x-clock"):
        val = headers.get(header_name)
        parsed = parse_hotel_time(val)
        if parsed is not None:
            return parsed
    if isinstance(payload, dict):
        for key in ("hotel_time", "current_time", "time", "clock", "now"):
            if key in payload:
                parsed = parse_hotel_time(payload[key])
                if parsed is not None:
                    return parsed
        meta = payload.get("meta")
        if isinstance(meta, dict):
            parsed = parse_hotel_time(meta)
            if parsed is not None:
                return parsed
    return None


def _parse_retry_after(header_value: Optional[str]) -> Optional[float]:
    if not header_value:
        return None
    try:
        delay = float(header_value.strip())
        return max(0.0, delay)
    except ValueError:
        return None


class HotelApiClient:
    """Rate-limited, retrying client for all Azzurro Hotels v1 endpoints."""

    def __init__(
        self,
        config: RunnerConfig,
        *,
        rate_limiter: SlidingWindowRateLimiter | None = None,
        transport: httpx.BaseTransport | None = None,
        logger: JsonlLogger | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        on_hotel_time: Callable[[int], None] | None = None,
    ) -> None:
        self.config = config
        self.rate_limiter = rate_limiter or SlidingWindowRateLimiter(
            max_requests=config.rate_limit_max_requests,
            window_seconds=config.rate_limit_window_seconds,
        )
        self.logger = logger
        self._sleep = sleep_fn or time.sleep
        self._on_hotel_time = on_hotel_time
        self._hotel_time_lock = threading.Lock()
        self._hotel_time: Optional[int] = None

        self.total_requests = 0
        self.total_retries = 0
        self.total_429 = 0
        self.total_5xx = 0
        self.total_errors = 0

        headers = {"Accept": "application/json"}
        if config.api_key:
            headers["Authorization"] = f"Bearer {config.api_key}"

        self._client = httpx.Client(
            base_url=config.base_url.rstrip("/"),
            headers=headers,
            timeout=config.request_timeout_seconds,
            transport=transport,
        )

    @property
    def hotel_time(self) -> Optional[int]:
        with self._hotel_time_lock:
            return self._hotel_time

    def _record_hotel_time(self, candidate: Optional[int]) -> None:
        if candidate is None:
            return
        with self._hotel_time_lock:
            if self._hotel_time is None or candidate >= self._hotel_time:
                self._hotel_time = candidate
                current = candidate
            else:
                return
        if self._on_hotel_time is not None:
            self._on_hotel_time(current)

    def _backoff_delay(self, attempt: int) -> float:
        base = self.config.retry_base_delay_seconds * (2 ** attempt)
        jitter = random.uniform(0.0, 0.25 * max(base, 0.1))
        return min(self.config.retry_max_delay_seconds, base + jitter)

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> Any:
        url_path = "/" + path.lstrip("/")
        last_error: Optional[Exception] = None

        for attempt in range(self.config.max_retries + 1):
            waited = self.rate_limiter.acquire()
            self.total_requests += 1
            start_ts = time.monotonic()

            try:
                response = self._client.request(method, url_path, params=params, json=json_body)
            except httpx.TransportError as exc:
                last_error = exc
                if attempt < self.config.max_retries:
                    delay = self._backoff_delay(attempt)
                    self.total_retries += 1
                    self._log(
                        "http_retry",
                        level="WARNING",
                        message=f"Transport error on {method} {url_path}: {exc}; retrying in {delay:.2f}s",
                        data={"method": method, "path": url_path, "attempt": attempt + 1, "delay_s": round(delay, 3)},
                    )
                    self._sleep(delay)
                    continue
                self.total_errors += 1
                raise HotelApiError(
                    f"Transport error on {method} {url_path} after {attempt + 1} attempts: {exc}",
                    method=method,
                    path=url_path,
                ) from exc

            elapsed_ms = round((time.monotonic() - start_ts) * 1000, 1)
            body: Any
            try:
                body = response.json() if response.content else {}
            except ValueError:
                body = {"raw_text": response.text}

            ht = _extract_hotel_time(body, response.headers)
            self._record_hotel_time(ht)

            self._log(
                "http_call",
                hotel_time=ht,
                level="INFO" if response.status_code < 400 else "WARNING",
                message=f"{method} {url_path} -> {response.status_code}",
                data={
                    "method": method,
                    "path": url_path,
                    "params": params,
                    "body": json_body,
                    "status_code": response.status_code,
                    "elapsed_ms": elapsed_ms,
                    "rate_wait_s": round(waited, 4),
                    "attempt": attempt + 1,
                },
            )

            if 200 <= response.status_code < 300:
                return body

            if response.status_code == 429:
                self.total_429 += 1
                retry_after = _parse_retry_after(response.headers.get("Retry-After"))
                delay = retry_after if retry_after is not None else self._backoff_delay(attempt)
                if attempt < self.config.max_retries:
                    self.total_retries += 1
                    self.rate_limiter.penalize(delay)
                    continue
                self.total_errors += 1
                raise HotelApiError(
                    f"HTTP 429 rate-limited on {method} {url_path} after {attempt + 1} attempts",
                    status_code=429,
                    method=method,
                    path=url_path,
                    body=body,
                )

            if 500 <= response.status_code < 600:
                self.total_5xx += 1
                if attempt < self.config.max_retries:
                    delay = self._backoff_delay(attempt)
                    self.total_retries += 1
                    self._sleep(delay)
                    continue
                self.total_errors += 1
                raise HotelApiError(
                    f"HTTP {response.status_code} on {method} {url_path} after {attempt + 1} attempts",
                    status_code=response.status_code,
                    method=method,
                    path=url_path,
                    body=body,
                )

            self.total_errors += 1
            detail = body.get("error") or body.get("message") or body.get("detail") if isinstance(body, dict) else body
            raise HotelApiError(
                f"HTTP {response.status_code} on {method} {url_path}: {detail}",
                status_code=response.status_code,
                method=method,
                path=url_path,
                body=body,
            )

        self.total_errors += 1
        raise HotelApiError(
            f"Request {method} {url_path} failed: {last_error}",
            method=method,
            path=url_path,
        )

    def _log(
        self,
        record_type: str,
        *,
        hotel_time: Optional[int] = None,
        level: str = "INFO",
        message: str = "",
        data: dict[str, Any] | None = None,
    ) -> None:
        if self.logger is not None:
            self.logger.log(
                record_type,
                hotel_time=hotel_time if hotel_time is not None else self.hotel_time,
                level=level,
                message=message,
                data=data,
            )

    # ── Read endpoints ────────────────────────────────────────────────

    def get_status(self) -> dict[str, Any]:
        res = self._request("GET", "/status")
        return res if isinstance(res, dict) else {"raw": res}

    def get_rooms(self) -> list[dict[str, Any]]:
        res = self._request("GET", "/rooms")
        return self._unwrap_list(res, ("rooms", "data", "items"))

    def get_bookings(self) -> list[dict[str, Any]]:
        collected: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        cursor: Optional[str | int] = None
        page_num = 1
        max_pages = 20
        while page_num <= max_pages:
            if cursor is not None and str(cursor) != "":
                params: Optional[dict[str, Any]] = {"after": cursor}
            elif page_num > 1:
                params = {"page": page_num}
            else:
                params = None
            res = self._request("GET", "/bookings", params=params)
            if isinstance(res, dict):
                meta = {
                    k: v
                    for k, v in res.items()
                    if not isinstance(v, list)
                }
                list_summary = {
                    k: len(v)
                    for k, v in res.items()
                    if isinstance(v, list)
                }
                self._log(
                    "bookings_raw_meta",
                    message=f"GET /bookings keys={list(res.keys())} page={page_num}",
                    data={"meta": meta, "list_lengths": list_summary},
                )
                # Merge ALL list values containing booking-like dicts (e.g. bookings, expected, arrivals, upcoming).
                found_any_list = False
                for key in ("bookings", "expected", "arrivals", "upcoming", "in_house", "departures", "data", "items"):
                    val = res.get(key)
                    if isinstance(val, list):
                        found_any_list = True
                        for item in val:
                            if isinstance(item, dict):
                                bid = str(item.get("booking_id") or item.get("id") or "")
                                if bid and bid in seen_ids:
                                    continue
                                if bid:
                                    seen_ids.add(bid)
                                collected.append(item)
                if not found_any_list:
                    for val in res.values():
                        if isinstance(val, list) and any(
                            isinstance(x, dict) and ("booking_id" in x or "room_type" in x) for x in val
                        ):
                            for item in val:
                                if isinstance(item, dict):
                                    bid = str(item.get("booking_id") or item.get("id") or "")
                                    if bid and bid in seen_ids:
                                        continue
                                    if bid:
                                        seen_ids.add(bid)
                                    collected.append(item)

                # Page-number pagination (e.g. Azzurro: {"page": 1, "pages": 3, "bookings": [...]}).
                raw_page = res.get("page")
                raw_pages = res.get("pages") or res.get("total_pages")
                if isinstance(raw_page, int) and isinstance(raw_pages, int) and raw_page < raw_pages:
                    page_num = raw_page + 1
                    continue

                # Cursor pagination fallback.
                next_cursor = res.get("next_cursor") or res.get("cursor")
                has_more = bool(res.get("has_more"))
                if has_more and next_cursor is not None and next_cursor != cursor:
                    cursor = next_cursor
                    page_num += 1
                    continue
                break
            elif isinstance(res, list):
                for item in res:
                    if isinstance(item, dict):
                        bid = str(item.get("booking_id") or item.get("id") or "")
                        if bid and bid in seen_ids:
                            continue
                        if bid:
                            seen_ids.add(bid)
                        collected.append(item)
                break
            else:
                break
        return collected

    def get_events(self, after: str | int | None = None) -> EventsPage:
        params: dict[str, Any] = {}
        if after is not None and str(after) != "":
            params["after"] = after
        res = self._request("GET", "/events", params=params or None)

        if isinstance(res, list):
            events = [e for e in res if isinstance(e, dict)]
            next_cursor = self._cursor_from_last_event(events, after)
            return EventsPage(events=events, next_cursor=next_cursor, has_more=len(events) >= 50, raw=res)

        if isinstance(res, dict):
            raw_events = res.get("events") or res.get("data") or res.get("items") or []
            events = [e for e in raw_events if isinstance(e, dict)]
            next_cursor: Optional[str | int] = None
            for key in ("next_cursor", "cursor", "last_cursor", "after"):
                val = res.get(key)
                if val is not None and str(val) != "":
                    next_cursor = val
                    break
            if next_cursor is None:
                next_cursor = self._cursor_from_last_event(events, after)
            has_more_val = res.get("has_more")
            if isinstance(has_more_val, bool):
                has_more = has_more_val and bool(events)
            else:
                has_more = len(events) >= 50
            return EventsPage(events=events, next_cursor=next_cursor, has_more=has_more, raw=res)

        return EventsPage(events=[], next_cursor=after, has_more=False, raw={})

    # ── Write endpoints ───────────────────────────────────────────────

    def assign(self, booking_id: str, room: int) -> dict[str, Any]:
        res = self._request("POST", "/assign", json_body={"booking_id": str(booking_id), "room": int(room)})
        return res if isinstance(res, dict) else {"raw": res}

    def clean(self, room: int) -> dict[str, Any]:
        res = self._request("POST", "/clean", json_body={"room": int(room)})
        return res if isinstance(res, dict) else {"raw": res}

    def repair(self, room: int) -> dict[str, Any]:
        res = self._request("POST", "/repair", json_body={"room": int(room)})
        return res if isinstance(res, dict) else {"raw": res}

    def reply(self, message_id: str, text: str, topics: list[str], escalate: bool) -> dict[str, Any]:
        valid_topics = []
        for topic in topics:
            t = str(topic).strip().lower()
            if t in ALLOWED_TOPICS and t not in valid_topics:
                valid_topics.append(t)
        if not valid_topics:
            valid_topics = ["question"]
        payload = {
            "message_id": str(message_id),
            "text": text.strip(),
            "topics": valid_topics,
            "escalate": bool(escalate),
        }
        res = self._request("POST", "/reply", json_body=payload)
        return res if isinstance(res, dict) else {"raw": res}

    # ── Helpers ───────────────────────────────────────────────────────

    @staticmethod
    def _unwrap_list(payload: Any, keys: tuple[str, ...]) -> list[dict[str, Any]]:
        if isinstance(payload, list):
            return [x for x in payload if isinstance(x, dict)]
        if isinstance(payload, dict):
            for key in keys:
                val = payload.get(key)
                if isinstance(val, list):
                    return [x for x in val if isinstance(x, dict)]
        return []

    @staticmethod
    def _cursor_from_last_event(events: list[dict[str, Any]], previous: str | int | None) -> Optional[str | int]:
        if not events:
            return previous
        last = events[-1]
        for key in ("cursor", "seq", "id", "event_id"):
            val = last.get(key)
            if val is not None and str(val) != "":
                return val
        return previous

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "HotelApiClient":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
