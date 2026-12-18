import importlib.util
import json
import os
from pathlib import Path
import sys


def main():
    for key in list(os.environ):
        if key.lower().endswith("_proxy") or key in ("OPENAI_API_KEY", "CODEX_API_KEY"):
            del os.environ[key]
    os.environ.update(
        HF_HUB_OFFLINE="1",
        TRANSFORMERS_OFFLINE="1",
        HF_DATASETS_OFFLINE="1",
        HF_HUB_DISABLE_TELEMETRY="1",
        WANDB_MODE="offline",
        PIP_NO_INDEX="1",
        CONDA_OFFLINE="true",
        NO_ALBUMENTATIONS_UPDATE="1",
    )
    folder = Path(os.environ["LAB_DIR"])
    manifest = json.loads((Path(os.environ.get("LAB_STATE_DIR", folder)).parents[1] / "config.json").read_text()).get(
        "offline", {}
    )
    sys.path[0] = str(Path.cwd())
    for name in (sys.argv[1],):
        if not Path(name).is_file():
            raise FileNotFoundError(name)
    for key in ("weights", "datasets"):
        for value in manifest.get(key, []):
            path = Path(value)
            if not os.access(path, os.R_OK) or not (
                (path.is_file() and path.stat().st_size)
                or (key == "datasets" and path.is_dir() and any(path.iterdir()))
            ):
                raise FileNotFoundError(f"offline.{key}: {path}")
    for name in manifest.get("modules", []):
        if importlib.util.find_spec(name) is None:
            raise ModuleNotFoundError(name)
    os.execv(sys.executable, [sys.executable, "-u", sys.argv[1]])


if __name__ == "__main__":
    main()
