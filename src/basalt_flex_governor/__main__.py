"""Package entry point for `python -m basalt_flex_governor`."""
from __future__ import annotations

import sys

from basalt_flex_governor.cli import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
