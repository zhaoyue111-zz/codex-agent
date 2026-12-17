import math
import os
from pathlib import Path


class EarlyStop:
    def __init__(self):
        self.best = None
        self.stale = 0
        self.patience = int(os.environ["LAB_PATIENCE"])
        self.path = Path(os.environ["LAB_DIR"]) / "best.ckpt"

    def update(self, value, save):
        value = float(value)
        if not math.isfinite(value):
            raise ValueError("non-finite validation score")
        if self.best is None or (
            value > self.best if os.environ["LAB_MODE"] == "max" else value < self.best
        ):
            save(self.path)
            self.best = value
            self.stale = 0
        else:
            self.stale += 1
        return self.stale >= self.patience
