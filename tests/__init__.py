"""Tests read the message log back and delete its folder, so there a write is waited for, however slow the disk is."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import store  # noqa: E402

store._WRITE_WAIT = 60
