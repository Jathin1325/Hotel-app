"""Main CLI entrypoint: run, dry-run, replay, and check-config."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from hotel_runner.api_client import HotelApiClient
from hotel_runner.config import RunnerConfig
from hotel_runner.logging_io import JsonlLogger, summarize_jsonl
from hotel_runner.runner import HotelRunner
from hotel_runner.simulator import FakeHotelTransport


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="hotel-runner", description="Autonomous Azzurro Hotels runner")
    parser.add_argument("--env-file", type=Path, default=None, help="Optional path to .env file")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="Run against the live Azzurro Hotels API until the day ends")
    p_run.add_argument("--no-tui", action="store_true", help="Print plain status lines instead of Rich Live TUI")
    p_run.add_argument("--overrides", type=Path, default=None, help="Path to overrides.json")
    p_run.add_argument("--max-ticks", type=int, default=None, help="Stop after N ticks (debug)")

    p_dry = sub.add_parser("dry-run", help="Run a full simulated hotel day locally with zero API calls")
    p_dry.add_argument("--no-tui", action="store_true", help="Use plain output instead of Rich Live TUI")
    p_dry.add_argument("--step-minutes", type=int, default=15, help="Hotel minutes elapsed per poll")
    p_dry.add_argument("--tick-delay", type=float, default=0.08, help="Wall-clock sleep per tick for live demo pacing")
    p_dry.add_argument("--with-control", action="store_true", help="Also bind localhost control API during dry-run")

    p_replay = sub.add_parser("replay", help="Inspect and summarize a saved JSONL run log")
    p_replay.add_argument("log_path", type=Path)

    sub.add_parser("check-config", help="Validate .env configuration without hitting the API")

    args = parser.parse_args(argv)

    if args.cmd == "check-config":
        cfg = RunnerConfig.from_env(env_file=args.env_file, require_api_key=False)
        print(
            json.dumps(
                {
                    "base_url": cfg.base_url,
                    "api_key": cfg.masked_api_key(),
                    "rate_limit": f"{cfg.rate_limit_max_requests} req / {cfg.rate_limit_window_seconds}s",
                    "overrides_path": str(cfg.overrides_path),
                    "control_api": f"http://{cfg.control_host}:{cfg.control_port}" if cfg.control_port > 0 else "disabled",
                    "llm_hook_enabled": bool(cfg.llm_api_key),
                    "log_dir": str(cfg.log_dir),
                },
                indent=2,
            )
        )
        return 0

    if args.cmd == "replay":
        summary = summarize_jsonl(args.log_path)
        print(json.dumps(summary, indent=2, default=str))
        return 0

    if args.cmd == "dry-run":
        cfg = RunnerConfig.from_env(env_file=args.env_file, require_api_key=False)
        cfg.use_tui = not args.no_tui
        cfg.poll_interval_seconds = max(0.0, args.tick_delay)
        cfg.api_key = "DRY_RUN_KEY"
        if not args.with_control:
            cfg.control_port = 0
        transport = FakeHotelTransport(
            minutes_per_status_poll=args.step_minutes,
            inject_429_once=True,
            inject_503_once=True,
        )
        logger = JsonlLogger(cfg.log_dir / "dry_run_latest.jsonl", secret_to_redact=cfg.api_key)
        client = HotelApiClient(cfg, transport=transport, logger=logger)
        runner = HotelRunner(
            cfg,
            client=client,
            logger=logger,
            enable_control_server=args.with_control,
        )
        runner.log_path = logger.path
        try:
            summary = runner.run_until_done()
            print(
                f"Simulator audit: checked_in={transport.audit.guests_checked_in}, "
                f"left={transport.audit.guests_left}, violations={len(transport.audit.violations)}"
            )
            if transport.audit.violations:
                for v in transport.audit.violations:
                    print(f"  VIOLATION: {v}")
                return 1
            return 0 if summary["operations"]["constraint_violations"] == 0 else 1
        finally:
            runner.close()

    if args.cmd == "run":
        cfg = RunnerConfig.from_env(env_file=args.env_file, require_api_key=True)
        cfg.use_tui = not args.no_tui
        if args.overrides is not None:
            cfg.overrides_path = args.overrides
        runner = HotelRunner(cfg)
        try:
            runner.run_until_done(max_ticks=args.max_ticks)
            return 0
        finally:
            runner.close()

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
