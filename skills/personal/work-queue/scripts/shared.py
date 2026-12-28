"""Makes the ticket code importable: `work-ticket` is installed beside this skill."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "work-ticket" / "scripts"))

import supported  # noqa: F401
