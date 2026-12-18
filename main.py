"""Compatibility entry point: uv run --env-file PATH python main.py."""

from rupost_bot.__main__ import main

if __name__ == "__main__":
    raise SystemExit(main())
