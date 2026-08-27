import sys
from pathlib import Path

# Make the project root importable so `import llmodem` works regardless of the
# venv's install state. Dropped before use in CI style installs.
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
