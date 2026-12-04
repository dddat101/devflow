"""Module entrypoint for ``python -m devflow``."""

from __future__ import annotations

from devflow.cli.main import main

if __name__ == "__main__":
    raise SystemExit(main())
