from pathlib import Path
import os

ZY = Path(
    os.environ.get("CODEX_LAB_HOME", Path(__file__).resolve().parent.parent)
).resolve()
STATE = ZY / "codex-lab-state"
CONFIG = ZY / "codex-lab-config"
STATE.mkdir(parents=True, exist_ok=True)
