from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
import uuid

import lab
import paths


class AgentTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.project = self.home / "first project"
        self.other = self.home / "second"
        self.store = self.home / "runtime-state/projects"
        private = self.home / "private-config"
        private.mkdir(mode=0o700)
        (private / "mail-to").write_text("simulated@example.invalid\n")
        self.env = dict(HOME=str(self.home), CODEX_LAB_HOME=str(self.home),
                        PATH=f"{self.home}/bin:/usr/bin:/bin",
                        CODEX_AGENT_CONFIG_DIR=str(private),
                        CODEX_AGENT_MAIL_DISABLE_DISPATCH="1")
        tools = self.home / "bin"
        tools.mkdir()
        installed = shutil.which("codex-agent")
        if installed:
            (tools / "codex-agent").symlink_to(installed)
        else:
            import sys

            (tools / "codex-agent").write_text(
                f'#!/bin/sh\nexec "{sys.executable}" "{lab.HERE}/agent.py" "$@"\n'
            )
            (tools / "codex-agent").chmod(0o700)
        fake = tools / "fake"
        fake.write_text("""#!/usr/bin/python3
import json,sys,uuid
from pathlib import Path
if sys.argv[1:] == ['--version']:
    print('codex-cli test-stub 1.0'); raise SystemExit(0)
if sys.argv[1:] == ['exec','--help']:
    print('--sandbox workspace-write --model -c, --config --json --output-schema --output-last-message --skip-git-repo-check'); raise SystemExit(0)
if sys.argv[1:] == ['exec','resume','--help']:
    print('resume --model -c, --config --json --output-schema --output-last-message --skip-git-repo-check'); raise SystemExit(0)
project = Path.cwd()
session = str(uuid.uuid5(uuid.NAMESPACE_URL,str(project)))
prompt = sys.stdin.read()
assert 'original '+str(project)+' END' in prompt
assert 'replaced' not in prompt
if (project/'AGENTS.md').exists():
    assert 'AGENT RULE' in prompt
args = sys.argv
if (project/'codex-agent.yaml').exists():
    assert args[args.index('--model')+1]=='mock-model'
    assert args[args.index('-c')+1]=='model_reasoning_effort="high"'
if 'resume' in args:
    assert args[args.index('resume')+1]==session
print(json.dumps({'type':'thread.started','thread_id':session}))
fields = ('findings.md','failed_approaches.md','unresolved_questions.md','next_decisions.md','hypotheses.json','completion_evidence.json','analysis_report.md','ablation_report.md','hypothesis_report.md','failure_report.md','public_artifacts.json')
answer = {'analysis':'test','jobs':[] if 'resume' in args else [dict(method='Mock',variant='A',seed=42,hypothesis_id='H1',params={},dataset_split_hash='split',initialization_hash='init',cache_dependencies=[],supplemental=None,analyzer=None,domain_analyzer=None,display_name=None)], 'research_updates':{name:None for name in fields}}
Path(args[args.index('--output-last-message')+1]).write_text(json.dumps(answer))
""")
        fake.chmod(0o700)
        (tools / "nvidia-smi").write_text("#!/bin/sh\necho simulated-gpu\n")
        (tools / "nvidia-smi").chmod(0o700)
        config = lab.read(lab.HERE / "config.json")
        config.update(codex=str(fake), gpus=[3])
        path = self.home / "private-config/config.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        lab.write(path, config)
        for project in (self.project, self.other):
            project.mkdir()
            (project / "task.md").write_text(f"original {project} END")
            for stage in ("train", "evaluate"):
                (project / f"{stage}.py").write_text(f"""from pathlib import Path
from lab_stop import EarlyStop
import json,os,time
assert Path.cwd()!=Path({str(project)!r})
assert os.environ['CUDA_VISIBLE_DEVICES']=='3'
print('output {stage}',flush=True)
folder=Path(os.environ['LAB_DIR'])
with Path({str(project / 'timeline')!r}).open('a') as stream:
    print('{stage}',file=stream)
if '{stage}'=='train':
    time.sleep(1)
    (folder/'best.ckpt').write_text('best')
else:
    (folder/'validation.json').write_text(json.dumps(dict(Dice=1,mIoU=1,HD95=0,ASD=0)))
""")
        (self.project / "AGENTS.md").write_text("AGENT RULE")

    def cli(self, *args, fail=False):
        process = subprocess.run(
            ["codex-agent", *args],
            cwd=self.project,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=8,
        )
        self.assertEqual(process.returncode != 0, fail, process.stdout + process.stderr)
        return process.stdout + process.stderr

    def root(self, project):
        for path in self.store.glob("*/tasks/*/*/.internal/config.json"):
            if lab.read(path)["project"] == str(project):
                return path.parent.parent
        self.fail("missing root")

    def wait(self, root, condition):
        for attempt in range(300):
            if condition():
                return
            time.sleep(0.03)
        self.fail(paths.internal_path(root, "scheduler.log").read_text())

    def test_missing_and_init(self):
        task = self.project / "task.md"
        task.unlink()
        self.assertIn("task.md", self.cli("start", fail=True))
        self.assertFalse(list(self.store.glob("*/tasks/*/*/.internal/state.json")))
        self.cli("init")
        task.write_text("preserve")
        self.cli("init", fail=True)
        self.assertEqual(task.read_text(), "preserve")

    def test_relocated_store_and_disk_pause(self):
        disk = self.home / "disk"
        disk.mkdir()
        self.store.parent.mkdir(parents=True)
        self.store.symlink_to(disk, target_is_directory=True)
        settings = self.project / "codex-agent.yaml"
        settings.write_text(
            "model: mock-model\nreasoning_effort: high\nmin_free_gib: 999999999\n"
        )
        self.cli("start")
        root = self.root(self.project)
        self.wait(root, lambda: not lab.running(root))
        output = self.cli("status")
        self.assertIn("low_disk", output)
        self.assertIn("暂停原因：", output)
        self.assertIn(str(disk), output)
        self.assertFalse(list(paths.internal_dir(root).glob("call-*")))
        settings.write_text("min_free_gib: 0\n")
        self.cli("resume")
        self.wait(root, lambda: not lab.running(root))
        self.assertEqual(lab.status(root)["phase"], "paused")
        self.assertNotIn("pause_detail", lab.status(root))
        self.assertTrue((root / "README.md").is_file())
        self.assertIn("completion_incomplete", self.cli("status"))

    def test_projects(self):
        (self.project / "codex-agent.yaml").write_text(
            "model: mock-model\nreasoning_effort: high\n"
        )
        self.cli("start")
        root = self.root(self.project)
        self.assertIn("resume", self.cli("start", fail=True))
        (self.project / "task.md").write_text("replaced")
        self.wait(root, lambda: (self.project / "timeline").exists())
        self.assertIn("simulated-gpu", self.cli("status"))
        follow = subprocess.Popen(
            ["codex-agent", "logs", "-f"],
            env=self.env,
            cwd=self.project,
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            self.cli("stop")
            (self.other / "task.md").rename(self.other / "experiment2.md")
            self.cli("start", "--project", str(self.other), "--task", "experiment2.md")
            second = self.root(self.other)
            self.wait(root, lambda: not lab.running(root))
            self.wait(second, lambda: not lab.running(second))
            self.assertIsNone(follow.poll())
        finally:
            follow.terminate()
            logs, _ = follow.communicate(timeout=3)
        self.assertIn("output evaluate", logs)
        self.assertIn("output train", self.cli("logs"))
        self.assertIn(str(self.other), self.cli("list"))
        self.assertTrue(paths.internal_path(root, "STOP").exists())
        self.assertEqual(lab.status(second)["phase"], "paused")
        self.cli("resume", "--conda", "voxtell")
        self.wait(root, lambda: not lab.running(root))
        self.assertEqual(lab.read(root / "config.json")["conda_env"], "voxtell")
        self.assertEqual(
            lab.read(next(paths.internal_dir(root).glob("config-before-conda-*.json")))["conda_env"], ""
        )
        for project, run in ((self.project, root), (self.other, second)):
            state = lab.status(run)
            self.assertEqual(state["phase"], "paused")
            self.assertEqual(
                state["session"], str(uuid.uuid5(uuid.NAMESPACE_URL, str(project)))
            )
            self.assertEqual((project / "timeline").read_text(), "train\nevaluate\n")
            self.assertFalse((project / "lab_stop.py").exists())
            self.assertEqual((run / "task.md").read_text(), f"original {project} END")
        self.assertEqual(lab.status(root)["reason"], "completion_incomplete")

    def test_project_controls(self):
        settings = self.project / "codex-agent.yaml"
        settings.write_text("proxy: {enabled: false}")
        self.cli("start", fail=True)
        settings.write_text("conda_env: voxtell\nmax_rounds: 3\ngpus: [1]\n")
        root = self.home / "settings"
        lab.initialize(root, lab.HERE / "config.yaml", self.project, options=settings)
        config = lab.read(root / "config.json")
        self.assertEqual(config["conda_env"], "voxtell")
        self.assertEqual(config["gpus"], ["1"])
        self.assertTrue(config["proxy"]["enabled"])

    def test_pending_reload(self):
        self.cli("start")
        root = self.root(self.project)
        self.wait(root, lambda: (self.project / "timeline").exists())
        self.cli("stop")
        settings = self.project / "codex-agent.yaml"
        settings.write_text(
            "model: mock-model\nreasoning_effort: high\nmax_searches: 60\n"
        )
        self.cli("resume", "--reload-config")
        self.assertEqual(lab.read(root / "config.json")["max_searches"], 8)
        self.wait(root, lambda: lab.status(root)["phase"] == "paused")
        self.wait(root, lambda: not lab.running(root))
        self.assertEqual(lab.read(root / "config.json")["max_searches"], 60)
        self.assertEqual(
            lab.read(next(paths.internal_dir(root).glob("config-before-reload-*.json")))["max_searches"], 8
        )
        self.assertEqual((self.project / "timeline").read_text(), "train\nevaluate\n")
        self.assertEqual(lab.status(root)["searches"], 1)

    def test_cancel_and_resume(self):
        (self.project / "codex-agent.yaml").write_text(
            "model: mock-model\nreasoning_effort: high\n"
        )
        self.cli("start")
        root = self.root(self.project)
        self.wait(root, lambda: (self.project / "timeline").exists())
        self.cli("stop")
        self.cli("resume", "--reload-config")
        self.cli("stop")
        self.wait(root, lambda: not lab.running(root))
        self.assertTrue(paths.internal_path(root, "STOP").exists())
        self.assertFalse((root / "pending-resume.json").exists())
        (self.project / "codex-agent.yaml").write_text("metric: ASD")
        self.cli("resume", "--reload-config", fail=True)
        self.assertTrue(paths.internal_path(root, "STOP").exists())
        (self.project / "codex-agent.yaml").write_text("max_rounds: 30")
        self.cli("resume", "--reload-config")
        self.wait(root, lambda: not lab.running(root))
        self.assertEqual(lab.status(root)["phase"], "paused")
        self.assertEqual(lab.read(root / "config.json")["max_rounds"], 30)

    def test_hot_reload(self):
        path = self.project / "codex-agent.yaml"
        path.write_text("model: mock-model\nreasoning_effort: high\n")
        self.cli("start")
        root = self.root(self.project)
        self.wait(root, lambda: (self.project / "timeline").exists())
        path.write_text("max_rounds: 9\nmax_searches: 15\n")
        self.wait(root, lambda: not lab.running(root))
        self.assertEqual(lab.status(root)["phase"], "paused")
        self.assertEqual(lab.read(root / "config.json")["max_rounds"], 9)
        self.assertIn(
            '"max_searches": 15', next(paths.internal_dir(root).glob("call-001-*/prompt.txt")).read_text()
        )
