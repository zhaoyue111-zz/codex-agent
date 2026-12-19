#!/usr/bin/env python3
import json
import os
import sys
import time
from pathlib import Path

args = sys.argv[1:]
if args == ["--version"]:
    print("codex-cli test-stub 1.0")
    raise SystemExit(0)
if args == ["exec", "--help"]:
    print("--sandbox workspace-write --model -c, --config --json --output-schema --output-last-message --skip-git-repo-check")
    raise SystemExit(0)
if args == ["exec", "resume", "--help"]:
    print("resume --model -c, --config --json --output-schema --output-last-message --skip-git-repo-check")
    raise SystemExit(0)
root = Path.cwd().parent
if (root / "proxy.url").exists():
    assert (root / "online").exists()
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        assert os.environ[key] == (root / "proxy.url").read_text()
    assert "ALL_PROXY" not in os.environ
assert args[0] == "exec" and "--json" in args and "--last" not in args
session = "abcdef01-1111-2222-3333-444444444444"
if (root / "events").exists():
    assert "resume" in args and args[args.index("resume") + 1] == session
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
    return dict(method="Mock", variant=variant, seed=42, hypothesis_id="H1", params={"fixed":fixed}, dataset_split_hash="split", initialization_hash="init", cache_dependencies=[])
jobs = [dict(spec("A"), supplemental=None, analyzer=None, domain_analyzer=None, display_name=None), dict(spec("B"), supplemental=None, analyzer=None, domain_analyzer=None, display_name=None)]
if "cuda_oom" in prompt:
    jobs = [dict(spec("fixed", True), supplemental=None, analyzer=None, domain_analyzer=None, display_name=None)]
if '"limit": "' in prompt:
    jobs = []
update_fields = (
    "findings.md", "failed_approaches.md", "unresolved_questions.md", "next_decisions.md",
    "hypotheses.json", "completion_evidence.json", "analysis_report.md", "ablation_report.md",
    "hypothesis_report.md", "failure_report.md", "public_artifacts.json",
)
answer_path = args[args.index("--output-last-message") + 1]
Path(answer_path).write_text(json.dumps(dict(analysis="分析", jobs=jobs, research_updates={key: None for key in update_fields})))
