from __future__ import annotations

import sys
from pathlib import Path

# The tools are plain scripts in the folder above, not a package. extension_report.py adds the Phase 0 tool
# folder to sys.path itself, so importing it is enough.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
