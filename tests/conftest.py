"""Run against an unmodified DroppedNeedle v3 checkout, supplied explicitly.

Only the Python plugin helper (``sdk/python/droppedneedle_plugin.py``) is used:
it is the module the server puts on a plugin's import path.
"""

import os
import sys
from pathlib import Path

upstream = Path(os.environ["DROPPEDNEEDLE_SOURCE"]).resolve()
SDK_DIR = upstream / "sdk" / "python"
PLUGIN_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SDK_DIR))
sys.path.insert(0, str(PLUGIN_DIR))
