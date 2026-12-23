import sys
from pathlib import Path

# The server modules live at the repo root; make them importable regardless of the
# directory pytest is invoked from.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
