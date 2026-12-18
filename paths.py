from pathlib import Path
import os

ROOT = Path(
    os.environ.get(
        "CODEX_AGENT_HOME",
        os.environ.get("CODEX_LAB_HOME", Path(__file__).resolve().parent),
    )
).resolve()
STATE = ROOT / "runtime-state"
CONFIG = ROOT / "private-config"
STATE.mkdir(parents=True, exist_ok=True)
