import json
import os
from pathlib import Path
import time
from lab_stop import EarlyStop

folder = Path(os.environ["LAB_DIR"])
root = Path(os.environ["LAB_STATE_DIR"]).parents[2]
assert not any(key.lower().endswith("_proxy") for key in os.environ)
assert os.environ["HF_HUB_OFFLINE"] == "1"
assert not (root / "online").exists()
gpu = os.environ["CUDA_VISIBLE_DEVICES"]
with (root / "events").open("a") as events:
    print("start" + gpu, time.time(), file=events)
time.sleep(0.45)
if gpu == "0" and not json.loads((folder / "job.json").read_text())["params"].get(
    "fixed"
):
    print("CUDA out of memory")
    raise SystemExit(17)
stop = EarlyStop()
for value in (0.5, 0.8, 0.7, 0.6, 0.99):
    if stop.update(value, lambda path: path.write_text(str(value))):
        break
