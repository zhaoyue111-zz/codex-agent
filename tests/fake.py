#!/usr/bin/env python3
import json
import os
import sys
import time
from pathlib import Path

args = sys.argv[1:]
root = Path.cwd().parent
if (root / "proxy.url").exists():
    assert (root / "online").exists()
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        assert os.environ[key] == (root / "proxy.url").read_text()
    assert "ALL_PROXY" not in os.environ
assert args[0] == "exec" and "--json" in args and "--last" not in args
session = "abcdef01-1111-2222-3333-444444444444"
if (root / "events").exists():
    assert "resume" in args and args[-2:] == [session, "-"]
with (root / "events").open("a") as events:
    print("model", time.time(), file=events)
print(json.dumps(dict(type="thread.started", thread_id=session)), flush=True)
prompt = sys.stdin.read()
assert "TESTTASK" in prompt
if (root / "fault").exists():
    if (root / "fault").read_text() == "sleep":
        (root / "sleeping").touch()
        time.sleep(10)
    print(
        json.dumps(
            dict(
                type="turn.failed",
                message=(root / "fault").read_text(),
                resets_at=int(time.time() + 500),
            )
        ),
        flush=True,
    )
    sys.exit(1)
def spec(variant, fixed=False):
    return json.dumps(dict(method="Mock", variant=variant, seed=42, hypothesis_id="H1", params={"fixed":fixed}, dataset_split_hash="split", initialization_hash="init"))
jobs = [spec("A"), spec("B")]
if "cuda_oom" in prompt:
    jobs = [spec("fixed", True)]
if '"limit": "' in prompt:
    jobs = []
Path(args[args.index("-o") + 1]).write_text(
    json.dumps(dict(analysis="分析", jobs=jobs))
)
