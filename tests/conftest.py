"""Shared test setup: the package is imported from this checkout, never from elsewhere."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
