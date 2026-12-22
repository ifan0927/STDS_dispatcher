"""STDS dispatch flow 2.1. GitHub keeps business facts, Restate keeps the process."""

import sys
from pathlib import Path

# The verified adapters stay flat in the repository root, shared with the old dispatcher until it is retired.
_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
