"""CLI helper (hotelctl) for mid-day interventions via control API or overrides.json."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import httpx

from hotel_runner.config import RunnerConfig
from hotel_runner.overrides import OverridesManager


def _send_control(cfg: RunnerConfig, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any] | None:
    url = f"http://{cfg.control_host}:{cfg.control_port}{path}"
    headers = {}
    if cfg.control_token:
        headers["Authorization"] = f"Bearer {cfg.control_token}"
    try:
        with httpx.Client(timeout=3.0, headers=headers) as client:
            resp = client.request(method, url, json=body)
            resp.raise_for_status()
            return resp.json()
    except httpx.HTTPError:
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="hotelctl", description="Mid-day control CLI for the Azzurro hotel runner")
    parser.add_argument("--overrides", type=Path, default=None, help="Path to overrides.json fallback")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="Show live runner state")
    sub.add_parser("notices", help="Show active hotel notices")

    p_pause = sub.add_parser("pause", help="Pause auto-actions (optionally specific categories)")
    p_pause.add_argument("--categories", nargs="*", default=[])

    sub.add_parser("resume", help="Resume auto-actions")

    p_assign = sub.add_parser("assign", help="Force-assign a booking to a room")
    p_assign.add_argument("booking_id")
    p_assign.add_argument("room", type=int)

    p_clean = sub.add_parser("clean", help="Dispatch cleaning for a room")
    p_clean.add_argument("room", type=int)

    p_repair = sub.add_parser("repair", help="Dispatch repair for a room")
    p_repair.add_argument("room", type=int)

    p_reply = sub.add_parser("reply", help="Send a manual reply to a guest message")
    p_reply.add_argument("message_id")
    p_reply.add_argument("text")
    p_reply.add_argument("--topics", nargs="+", default=["question"])
    p_reply.add_argument("--escalate", action="store_true")

    p_block = sub.add_parser("block-room", help="Block a room from automatic assignment")
    p_block.add_argument("room", type=int)

    p_cleaners = sub.add_parser("set-cleaners", help="Override max concurrent cleaners (e.g. sick staff notice)")
    p_cleaners.add_argument("count", type=int)

    args = parser.parse_args(argv)
    cfg = RunnerConfig.from_env(require_api_key=False)
    ov_path = args.overrides or cfg.overrides_path
    ov = OverridesManager(ov_path)

    if args.cmd == "status":
        res = _send_control(cfg, "GET", "/state")
        if res is None:
            print("Control server unreachable; showing overrides.json:", file=sys.stderr)
            res = ov.current.model_dump(mode="json")
        print(json.dumps(res, indent=2))
        return 0

    if args.cmd == "notices":
        res = _send_control(cfg, "GET", "/notices")
        if res is None:
            print("Control server unreachable.", file=sys.stderr)
            return 1
        print(json.dumps(res, indent=2))
        return 0

    if args.cmd == "pause":
        res = _send_control(cfg, "POST", "/pause", {"categories": args.categories})
        if res is None:
            ov.update({"paused": True, "pause_categories": args.categories})
            print(f"Updated {ov_path}: paused=true")
        else:
            print(json.dumps(res, indent=2))
        return 0

    if args.cmd == "resume":
        res = _send_control(cfg, "POST", "/resume", {})
        if res is None:
            ov.update({"paused": False, "pause_categories": []})
            print(f"Updated {ov_path}: paused=false")
        else:
            print(json.dumps(res, indent=2))
        return 0

    if args.cmd == "assign":
        res = _send_control(cfg, "POST", "/assign", {"booking_id": args.booking_id, "room": args.room, "force": True})
        if res is None:
            ov.update({"pinned_assignments": {args.booking_id: args.room}})
            print(f"Updated {ov_path}: pinned {args.booking_id} -> {args.room}")
        else:
            print(json.dumps(res, indent=2))
        return 0

    if args.cmd == "clean":
        res = _send_control(cfg, "POST", "/clean", {"room": args.room})
        if res is None:
            rooms = list(ov.current.force_clean_rooms)
            if args.room not in rooms:
                rooms.append(args.room)
            ov.update({"force_clean_rooms": rooms})
            print(f"Updated {ov_path}: force_clean_rooms={rooms}")
        else:
            print(json.dumps(res, indent=2))
        return 0

    if args.cmd == "repair":
        res = _send_control(cfg, "POST", "/repair", {"room": args.room})
        if res is None:
            rooms = list(ov.current.force_repair_rooms)
            if args.room not in rooms:
                rooms.append(args.room)
            ov.update({"force_repair_rooms": rooms})
            print(f"Updated {ov_path}: force_repair_rooms={rooms}")
        else:
            print(json.dumps(res, indent=2))
        return 0

    if args.cmd == "reply":
        payload = {
            "message_id": args.message_id,
            "text": args.text,
            "topics": args.topics,
            "escalate": args.escalate,
        }
        res = _send_control(cfg, "POST", "/reply", payload)
        if res is None:
            ov.update({"queued_replies": [payload]})
            print(f"Updated {ov_path}: queued reply for {args.message_id}")
        else:
            print(json.dumps(res, indent=2))
        return 0

    if args.cmd == "block-room":
        rooms = list(ov.current.blocked_rooms)
        if args.room not in rooms:
            rooms.append(args.room)
        res = _send_control(cfg, "POST", "/overrides", {"blocked_rooms": rooms})
        if res is None:
            ov.update({"blocked_rooms": rooms})
            print(f"Updated {ov_path}: blocked_rooms={rooms}")
        else:
            print(json.dumps(res, indent=2))
        return 0

    if args.cmd == "set-cleaners":
        res = _send_control(cfg, "POST", "/overrides", {"max_cleaners": args.count})
        if res is None:
            ov.update({"max_cleaners": args.count})
            print(f"Updated {ov_path}: max_cleaners={args.count}")
        else:
            print(json.dumps(res, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
