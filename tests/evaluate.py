import os
import json
import time
from pathlib import Path

folder = Path(os.environ["LAB_DIR"])
assert not any(key.lower().endswith("_proxy") for key in os.environ)
assert os.environ["WANDB_MODE"] == "offline"
assert not (Path(os.environ["LAB_STATE_DIR"]).parents[2] / "online").exists()
gpu = os.environ["CUDA_VISIBLE_DEVICES"]
assert (folder / "best.ckpt").read_text() == "0.8"
time.sleep(0.1)
(folder / "validation.json").write_text(
    json.dumps(dict(Dice=0.95 if gpu == "0" else 0.8, mIoU=0.7, HD95=2, ASD=1))
)
with (Path(os.environ["LAB_STATE_DIR"]).parents[2] / "events").open("a") as events:
    print("end" + gpu, time.time(), file=events)
