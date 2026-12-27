"""Synthetic unit and integration tests for the development checkout."""
from pathlib import Path
import sys

if (_src := str(Path(__file__).resolve().parents[1] / 'src')) not in sys.path:
    sys.path.insert(0, _src)
