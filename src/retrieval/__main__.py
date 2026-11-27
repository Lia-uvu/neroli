"""Package CLI entrypoint: ``python3 -m retrieval``."""
from __future__ import annotations

import sys
from pathlib import Path

_SRC_DIR = str(Path(__file__).resolve().parents[1])
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from retrieval.cli import _main  # noqa: E402

if __name__ == "__main__":
    _main()
