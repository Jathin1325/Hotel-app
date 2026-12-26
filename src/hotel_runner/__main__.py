"""Allow running via `python -m hotel_runner`."""

from hotel_runner.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
