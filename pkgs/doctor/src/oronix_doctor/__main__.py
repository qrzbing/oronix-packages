"""Module entry point for `python3 -m oronix_doctor`."""

from __future__ import annotations

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
