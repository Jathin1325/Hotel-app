"""Localhost HTTP control server for live mid-day operator interventions."""

from __future__ import annotations

import json
import queue
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Optional

from hotel_runner.models import ALLOWED_TOPICS, ControlCommand, coerce_room_number


class ControlServer:
    """Lightweight localhost HTTP endpoint allowing pause/assign/clean/repair/reply mid-day."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 8765,
        token: Optional[str] = None,
        state_provider: Callable[[], dict[str, Any]],
        notices_provider: Callable[[], list[dict[str, Any]]],
    ) -> None:
        self.host = host
        self.port = port
        self.token = token
        self.command_queue: queue.Queue[ControlCommand] = queue.Queue()
        self._state_provider = state_provider
        self._notices_provider = notices_provider
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def bound_port(self) -> int:
        if self._server is not None:
            return int(self._server.server_address[1])
        return self.port

    def start(self) -> None:
        if self._server is not None:
            return
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _authorized(self) -> bool:
                if not parent.token:
                    return True
                header = self.headers.get("Authorization", "")
                return header == f"Bearer {parent.token}"

            def _send_json(self, status: int, body: Any) -> None:
                raw = json.dumps(body, default=str).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _read_json(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length", "0") or 0)
                if length == 0:
                    return {}
                raw = self.rfile.read(length)
                data = json.loads(raw.decode("utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("Request body must be a JSON object")
                return data

            def do_GET(self) -> None:  # noqa: N802
                path = self.path.split("?", 1)[0].rstrip("/") or "/"
                if path == "/health":
                    self._send_json(200, {"ok": True, "queued_commands": parent.command_queue.qsize()})
                    return
                if not self._authorized():
                    self._send_json(401, {"error": "Unauthorized"})
                    return
                if path == "/state":
                    self._send_json(200, parent._state_provider())
                    return
                if path == "/notices":
                    self._send_json(200, {"notices": parent._notices_provider()})
                    return
                self._send_json(404, {"error": f"Unknown endpoint {path}"})

            def do_POST(self) -> None:  # noqa: N802
                if not self._authorized():
                    self._send_json(401, {"error": "Unauthorized"})
                    return
                path = self.path.split("?", 1)[0].rstrip("/")
                try:
                    body = self._read_json()
                except Exception as exc:
                    self._send_json(400, {"error": f"Invalid JSON: {exc}"})
                    return

                if path == "/pause":
                    cmd = ControlCommand(action="pause", payload=body)
                elif path == "/resume":
                    cmd = ControlCommand(action="resume", payload=body)
                elif path == "/assign":
                    bid = str(body.get("booking_id") or "").strip()
                    room = coerce_room_number(body.get("room"))
                    if not bid or room is None:
                        self._send_json(400, {"error": "booking_id and room are required"})
                        return
                    cmd = ControlCommand(
                        action="assign",
                        payload={"booking_id": bid, "room": room, "force": bool(body.get("force", True))},
                    )
                elif path == "/clean":
                    room = coerce_room_number(body.get("room"))
                    if room is None:
                        self._send_json(400, {"error": "room is required"})
                        return
                    cmd = ControlCommand(action="clean", payload={"room": room})
                elif path == "/repair":
                    room = coerce_room_number(body.get("room"))
                    if room is None:
                        self._send_json(400, {"error": "room is required"})
                        return
                    cmd = ControlCommand(action="repair", payload={"room": room})
                elif path == "/reply":
                    mid = str(body.get("message_id") or "").strip()
                    text = str(body.get("text") or "").strip()
                    if not mid or not text:
                        self._send_json(400, {"error": "message_id and text are required"})
                        return
                    topics = [
                        str(t).strip().lower()
                        for t in (body.get("topics") or ["question"])
                        if str(t).strip().lower() in ALLOWED_TOPICS
                    ] or ["question"]
                    cmd = ControlCommand(
                        action="reply",
                        payload={
                            "message_id": mid,
                            "text": text,
                            "topics": topics,
                            "escalate": bool(body.get("escalate", False)),
                        },
                    )
                elif path == "/overrides":
                    cmd = ControlCommand(action="update_overrides", payload=body)
                else:
                    self._send_json(404, {"error": f"Unknown endpoint {path}"})
                    return

                parent.command_queue.put(cmd)
                self._send_json(202, {"queued": True, "action": cmd.action, "payload": cmd.payload})

        self._server = ThreadingHTTPServer((self.host, self.port), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True, name="hotel-control")
        self._thread.start()

    def drain_commands(self) -> list[ControlCommand]:
        cmds: list[ControlCommand] = []
        while True:
            try:
                cmds.append(self.command_queue.get_nowait())
            except queue.Empty:
                break
        return cmds

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
