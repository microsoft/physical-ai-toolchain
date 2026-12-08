"""The orchestrator imports the controller's mutate.py as a sibling module, as in its image."""

import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(_HERE.parent), str(_HERE.parent.parent / "controller")]
