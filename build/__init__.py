import os
import sys
from pathlib import Path

_checkout = Path(os.environ.get("LAWCORE_PATH", Path(__file__).resolve().parents[2] / "casa-specialist-law"))
_server = _checkout / "plugins/law/server"
if not (_server / "lawcore").is_dir():
    raise ImportError("Missing lawcore. Set LAWCORE_PATH to a casa-specialist-law checkout.")
sys.path.insert(0, str(_server))
