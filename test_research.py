import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import research as r
import lab


class ResearchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.project = self.root / "project"
        self.project.mkdir()
        (self.project / "train.py").write_text("VALUE=1\n")
        self.store = r.Snapshots(self.root / "versions")
        self.spec = dict(
            method="K0",
            variant="A",
            seed=42,
            hypothesis_id="H1",
            params={"training_budget": 2, "learning_rate": 0.1},
            dataset_split_hash="split",
            initialization_hash="init",
        )

    def snap(self, owner="a"):
        return self.store.acquire(self.project, owner, {"min_free_gib": 0})

    def test_shared_version(self):
        a, x = self.snap()
        b, y = self.snap("b")
        self.assertEqual(a, b)
        self.assertEqual(len(r.read(self.store.root / "index.json")[x]["owners"]), 2)

    def test_dirty_isolation(self):
        a, x = self.snap()
        (self.project / "train.py").write_text("VALUE=2\n")
        b, y = self.snap("b")
        self.assertNotEqual(x, y)
        self.assertEqual((a / "train.py").read_text(), "VALUE=1\n")

    def test_retry(self):
        reg = r.Registry(self.root)
        eid, n = reg.attempt(self.spec, "rev", "j1")
        reg.finish(eid, n, {"error": "interrupted"})
        eid2, n2 = reg.attempt(self.spec, "rev", "j2")
        self.assertEqual(eid, eid2)
        self.assertEqual(n2, 2)

    def test_codex_output_schema_is_strict_and_nullable_updates_are_ignored(self):
        schema = r.read(lab.HERE / "schema.json")
        self.assertEqual(set(schema["properties"]), set(schema["required"]))
        updates = schema["properties"]["research_updates"]
        self.assertEqual(set(updates["properties"]), set(updates["required"]))
        response = {
            "analysis": "No persistent note this turn.",
            "jobs": [],
            "research_updates": {name: None for name in updates["required"]},
        }
        for name, value in response["research_updates"].items():
            self.assertIn("null", updates["properties"][name]["type"])
            self.assertIsNone(value)
        findings = self.root / "findings.md"
        findings.write_text("existing finding\n")
        before = findings.read_text()
        r.apply_updates(self.root, response["research_updates"])
        self.assertEqual(findings.read_text(), before)

    def test_schema_const_and_enum_nodes_have_explicit_compatible_types(self):
        schema = r.read(lab.HERE / "schema.json")
        selection_split = schema["properties"]["jobs"]["items"]["properties"]["supplemental"]["properties"]["selection_split"]
        self.assertEqual(selection_split.get("type"), "string")
        self.assertEqual(selection_split.get("const"), "validation")

        def matches(value, kind):
            if kind == "object":
                return isinstance(value, dict)
            if kind == "array":
                return isinstance(value, list)
            if kind == "string":
                return isinstance(value, str)
            if kind == "integer":
                return type(value) is int
            if kind == "number":
                return type(value) in (int, float)
            if kind == "boolean":
                return type(value) is bool
            if kind == "null":
                return value is None
            return False

        def visit(node, pointer="$"):
            self.assertIsInstance(node, dict, pointer)
            kinds = node.get("type")
            kinds = kinds if isinstance(kinds, list) else [kinds]
            if "const" in node or "enum" in node:
                self.assertIsNotNone(node.get("type"), pointer)
                values = [node["const"]] if "const" in node else node["enum"]
                if "enum" in node:
                    self.assertIsInstance(values, list, pointer)
                for value in values:
                    self.assertTrue(any(matches(value, kind) for kind in kinds), (pointer, value, kinds))
            properties = node.get("properties")
            if isinstance(properties, dict):
                for name, child in properties.items():
                    visit(child, f"{pointer}/properties/{name}")
            items = node.get("items")
            if isinstance(items, dict):
                visit(items, f"{pointer}/items")
            elif isinstance(items, list):
                for index, child in enumerate(items):
                    visit(child, f"{pointer}/items/{index}")
            for keyword in ("allOf", "anyOf", "oneOf"):
                branches = node.get(keyword, [])
                for index, child in enumerate(branches):
                    visit(child, f"{pointer}/{keyword}/{index}")
            for keyword in ("not", "if", "then", "else"):
                child = node.get(keyword)
                if isinstance(child, dict):
                    visit(child, f"{pointer}/{keyword}")
            additional = node.get("additionalProperties")
            if isinstance(additional, dict):
                visit(additional, f"{pointer}/additionalProperties")

        visit(schema)
        visit({"anyOf": [{"type": "string", "const": "x"}, {"type": "null"}]}, "fixture/anyOf")
        visit({"oneOf": [{"type": "integer", "enum": [1, 2]}, {"type": "boolean", "const": False}]}, "fixture/oneOf")

    def test_restart_registry(self):
        eid, n = r.Registry(self.root).attempt(self.spec, "rev", "j1")
        r.Registry(self.root).finish(eid, n, {"error": "interrupted"})
        self.assertEqual(
            r.read(self.root / "experiment_registry.json")[eid]["status"], "failed"
        )

    def test_safe_gc(self):
        p, rev = self.snap()
        self.assertEqual(self.store.collect(), [])
        self.store.release(rev, "a")
        self.assertEqual(self.store.collect(), [])
        self.assertTrue(p.exists())

    def test_cache_binding(self):
        p = self.root / "cache"
        p.write_text("weights")
        dep = dict(
            path=str(p),
            sha256=r.filehash(p),
            checkpoint_hash="init",
            dataset_split_hash="split",
            method_config_hash=r.digest(self.spec["params"]),
        )
        r.cache_acquire(self.root, dep, "one", self.spec)
        r.cache_acquire(self.root, dep, "two", self.spec)
        self.assertEqual(
            len(
                next(iter(r.read(self.root / "cache_dependencies.json").values()))[
                    "owners"
                ]
            ),
            2,
        )
        dep["dataset_split_hash"] = "test"
        with self.assertRaises(ValueError):
            r.cache_acquire(self.root, dep, "bad", self.spec)

    def test_shared_cache_producer_binding(self):
        cache = self.root / "shared-cache"
        cache.write_text("frozen evidence")
        dep = dict(path=str(cache), sha256=r.filehash(cache),
                   checkpoint_hash="init", dataset_split_hash="split",
                   method_config_hash="producer-config")
        with self.assertRaises(ValueError):
            r.validate_cache_dependency(dep, self.spec)
        manifest = self.root / "binding.json"
        manifest.write_text(json.dumps({"dependencies": [dep]}))
        self.spec["params"]["cache_binding_manifest"] = {
            "path": str(manifest), "sha256": r.filehash(manifest)}
        model_dep = dict(dep, sha256="model-transcribed-sha256-is-wrong")
        normalized = r.validate_cache_dependency(model_dep, self.spec)
        self.assertEqual(normalized["sha256"], dep["sha256"])
        self.assertEqual(normalized["path"], str(cache.resolve()))
        r.cache_acquire(self.root, model_dep, "one", self.spec)
        stored = next(iter(r.read(self.root / "cache_dependencies.json").values()))
        self.assertEqual(stored["dependency"]["sha256"], dep["sha256"])

        for field in ("checkpoint_hash", "dataset_split_hash", "method_config_hash", "path"):
            altered = dict(dep, **{field: "wrong"})
            with self.assertRaises(ValueError):
                r.validate_cache_dependency(altered, self.spec)
        normalized = r.validate_cache_dependency(dict(dep, sha256="wrong"), self.spec)
        self.assertEqual(normalized["sha256"], dep["sha256"])
        with self.assertRaises(ValueError):
            r.validate_cache_dependencies([], self.spec)
        cache.write_text("corrupt")
        with self.assertRaises(ValueError):
            r.validate_cache_dependency(model_dep, self.spec)
        cache.write_text("frozen evidence")
        manifest.write_text("{}")
        with self.assertRaises(ValueError):
            r.validate_cache_dependency(model_dep, self.spec)

    def test_scheduler_normalizes_model_cache_sha_from_pinned_manifest(self):
        cache = self.root / "scheduler-cache"
        cache.write_text("weights")
        dep = dict(path=str(cache), sha256=r.filehash(cache),
                   checkpoint_hash="init", dataset_split_hash="split",
                   method_config_hash="producer-config")
        manifest = self.root / "scheduler-binding.json"
        manifest.write_text(json.dumps({"dependencies": [dep]}))
        spec = dict(self.spec, params={
            **self.spec["params"],
            "cache_binding_manifest": {"path": str(manifest), "sha256": r.filehash(manifest)},
        }, cache_dependencies=[dict(dep, sha256="incorrect-model-value")])

        normalized = lab.validate_dispatch(
            self.root,
            {"round": 0, "searches": 0, "repairs": 0},
            {"gpus": [0], "max_searches": 1},
            [spec],
        )
        self.assertEqual(normalized[0]["cache_dependencies"][0]["sha256"], dep["sha256"])

    def test_pinned_manifest_rejects_ambiguous_entries(self):
        cache = self.root / "ambiguous-cache"
        cache.write_text("weights")
        dep = dict(path=str(cache), sha256=r.filehash(cache),
                   checkpoint_hash="init", dataset_split_hash="split",
                   method_config_hash="producer-config")
        manifest = self.root / "ambiguous-binding.json"
        manifest.write_text(json.dumps({"dependencies": [dep, dep]}))
        self.spec["params"]["cache_binding_manifest"] = {
            "path": str(manifest), "sha256": r.filehash(manifest)}
        with self.assertRaises(ValueError):
            r.validate_cache_dependencies([dep], self.spec)

    def test_disk_pause(self):
        with patch("research.shutil.disk_usage") as usage:
            usage.return_value.free = 0
            with self.assertRaises(OSError):
                self.snap()
        self.assertFalse((self.store.root / "index.json").exists())

    def analysis(self, values):
        out = self.root / str(len(list(self.root.iterdir())))
        out.mkdir()
        data = dict(
            actual_config=dict(self.spec, learning_rate=0.1, training_budget=2),
            curve=[{"step": i, "score": v} for i, v in enumerate(values)],
            validation={"score": max(values)},
            checkpoints={},
            sample_metrics=[],
            actual_budget={"optimizer_steps": 2},
            diagnostics={},
        )
        r.write(out / "analysis.json", data)
        return r.analyze(out, self.spec, "score", "max")

    def test_same_peak_different_trajectory(self):
        a = self.analysis([1, 0.5, 0.6])
        b = self.analysis([1, 0.8, 0.9])
        self.assertNotEqual(
            a["post_initialization_peak"], b["post_initialization_peak"]
        )
        self.assertIn("post-initialization training brought no gain", a["facts"])

    def test_unequal_lengths(self):
        reg = r.Registry(self.root)
        for i, v in enumerate(([1, 0.5, 0.6], [1, 0.7, 0.8, 0.9])):
            spec = dict(self.spec, variant=str(i))
            eid, n = reg.attempt(spec, "rev", str(i))
            reg.finish(eid, n, {"research_review": self.analysis(v)})
        r.report(self.root, {})
        text = (self.root / "research_report.md").read_text()
        self.assertIn("Comparable observed steps: [0, 1, 2]", text)

    def test_contract_requires_report(self):
        r.memory(self.root)
        self.assertIn("final_report", r.contract(self.root, {"task_type": "research"}))

    def test_export_whitelist(self):
        out = self.root / "out"
        out.mkdir()
        for name in (
            "validation.json",
            "weights.ckpt",
            "state.json",
            "pid.json",
            "claimed",
            "patient.csv",
        ):
            (out / name).write_text('{"score": 1}')
        (out / "metrics.csv").write_text("patient_id,score\ncase-1,1\n")
        dst = self.root / "artifacts"
        r.export(out, dst, self.spec, "rev")
        self.assertTrue((dst / "validation.json").exists())
        for name in (
            "weights.ckpt",
            "state.json",
            "pid.json",
            "claimed",
            "patient.csv",
            "metrics.csv",
        ):
            self.assertFalse((dst / name).exists())

    def test_explicit_aggregate_export(self):
        out = self.root / "out"
        out.mkdir()
        (out / "metrics.csv").write_text("mean,std\n0.8,0.1\n")
        r.write(
            out / "public_artifacts.json",
            {
                "metrics.csv": {
                    "aggregate_only": True,
                    "contains_sensitive_data": False,
                }
            },
        )
        dst = self.root / "artifacts"
        r.export(out, dst, self.spec, "rev")
        self.assertTrue((dst / "metrics.csv").is_file())

    def test_symlink_export(self):
        out = self.root / "out"
        out.mkdir()
        (out / "validation.json").symlink_to(self.project / "train.py")
        with self.assertRaises(ValueError):
            r.export(out, self.root / "artifacts", self.spec, "rev")

    def test_all_failed_report(self):
        reg = r.Registry(self.root)
        eid, n = reg.attempt(self.spec, "rev", "j")
        reg.finish(eid, n, {"error": "program", "detail": "simulated failure"})
        r.report(self.root, {})
        text = (self.root / "research_report.md").read_text()
        self.assertIn("program", text)
        self.assertIn("failed", text)

    def test_supplement_limits(self):
        p = {
            k: "value"
            for k in (
                "question",
                "observations",
                "hypothesis",
                "variables",
                "control",
                "criterion",
                "budget",
                "completion_impact",
            )
        }
        p.update(round=1, selection_split="validation", budget=1)
        for i in range(6):
            r.supplement(self.root, p)
        with self.assertRaises(ValueError):
            r.supplement(self.root, p)

    def test_research_target_not_completion(self):
        state = dict(
            history=[[{"validation": {"score": 1}}]], round=0, searches=0, repairs=0
        )
        config = dict(
            task_type="research",
            metric="score",
            mode="max",
            target=0.1,
            max_rounds=3,
            max_searches=6,
            max_repairs=2,
        )
        self.assertIsNone(lab.limit(state, config))

    def test_interrupted_claim(self):
        folder = self.root / "job"
        folder.mkdir()
        (folder / "claimed").touch()
        with (self.root / "gate").open("w") as gate:
            self.assertIsNone(lab.launch(self.root, folder, gate))
        self.assertEqual(r.read(folder / "done.json")["error"], "interrupted")

    def test_worker_end_to_end(self):
        config = lab.read(lab.HERE / "config.json")
        config.update(project=str(self.project), metric="score", min_free_gib=0)
        run = self.root / "run"
        run.mkdir()
        (self.project / "train.py").write_text(
            "import os\nfrom pathlib import Path\n"
            "output = Path(os.environ['LAB_DIR']).resolve()\n"
            "(output / 'train-marker.txt').write_text(str(Path.cwd().resolve()))\n"
        )
        data = dict(
            actual_config=dict(self.spec, learning_rate=0.1, training_budget=2),
            curve=[
                {"step": 0, "score": 1},
                {"step": 1, "score": 0.8},
                {"step": 2, "score": 0.9},
            ],
            validation={"score": 1},
            checkpoints={},
            sample_metrics=[],
            actual_budget={"optimizer_steps": 2},
            diagnostics={},
        )
        (self.project / "evaluate.py").write_text(
            'import os,json\nfrom pathlib import Path\np=Path(os.environ["LAB_DIR"]).resolve()\n'
            '(p/"evaluate-marker.txt").write_text(str(Path.cwd().resolve()))\n'
            '(p/"analysis.json").write_text('
            + repr(json.dumps(data))
            + ')\n(p/"validation.json").write_text(json.dumps(dict(score=1)))\n'
        )
        lab.write(run / "config.json", config)
        state = dict(round=0, searches=0, repairs=0, history=[])
        lab.batch(run, state, config, [json.dumps(self.spec)])
        lab.write(run / "state.json", state)
        folder = Path(state["folders"][0])
        with (run / "gate").open("w") as gate:
            results = lab.barrier(run, [folder], gate)
        self.assertNotIn("error", results[0], results[0])
        job = r.read(folder / "job.json")
        output = Path(job["output_directory"])
        snapshot_source = (folder / "src").resolve()
        self.assertTrue((output / "train-marker.txt").is_file())
        self.assertTrue((output / "evaluate-marker.txt").is_file())
        self.assertEqual(Path((output / "train-marker.txt").read_text()), snapshot_source)
        self.assertEqual(Path((output / "evaluate-marker.txt").read_text()), snapshot_source)
        self.assertFalse((snapshot_source / "train-marker.txt").exists())
        self.assertEqual(results[0]["research_review"]["post_initialization_peak"], 0.9)
        exported = Path(job["artifact_directory"])
        self.assertTrue((exported / "curve.json").exists())
        exported_config = r.read(exported / "experiment_config.json")
        self.assertEqual(exported_config["planned"]["method"], "K0")
        self.assertEqual(exported_config["actual"]["method"], "K0")
        self.assertFalse((exported / "job.json").exists())
        self.assertFalse((run / "dispatch.json").exists())

    def test_dispatch_journal_recovery(self):
        run = self.root / "run"
        run.mkdir()
        config = lab.read(lab.HERE / "config.json")
        config.update(project=str(self.project), min_free_gib=0)
        state = dict(round=0, searches=0, repairs=0, history=[])
        original = lab.write

        def fail(path, value):
            if path.name == "job.json":
                raise OSError("simulated interruption")
            return original(path, value)

        with patch("lab.write", side_effect=fail):
            with self.assertRaises(OSError):
                lab.batch(run, state, config, [json.dumps(self.spec)])
        self.assertTrue((run / "dispatch.json").exists())
        lab.batch(run, state, config, [json.dumps(self.spec)])
        row = r.read(run / "experiment_registry.json")["K0_A_seed42"]
        self.assertEqual(len(row["attempts"]), 1)
        self.assertEqual(state["searches"], 1)

    def test_complete_negative_contract(self):
        reg = r.Registry(self.root)
        eid, n = reg.attempt(self.spec, "rev", "j")
        execution_root = self.root / "simulated-execution"
        execution_root.mkdir()
        validation_path = execution_root / "validation.json"
        validation_path.write_text('{"score": 0.0}\n')
        evidence_file = execution_root / "execution_evidence.json"
        proof = {
            "formal_training_completed": True,
            "optimizer_updates": 1,
            "optimizer_update_evidenced": True,
            "independent_evaluation_completed": True,
            "stage_codes": {"train": 0, "evaluate": 0},
            "stages": ["train", "evaluate"],
            "validation_path": str(validation_path),
            "evidence_file": str(evidence_file),
        }
        evidence_file.write_text(json.dumps(proof))
        reg.finish(eid, n, {
            "validation": {"score": 0.0},
            "research_review": {"missing": [], "unresolved": [], "execution_evidence": proof},
        })
        out = self.root / "out"
        out.mkdir()
        artifact_directory = Path(
            r.read(self.root / "experiment_registry.json")[eid]["attempts"][0]["artifact_directory"]
        )
        r.export(out, artifact_directory, self.spec, "rev")
        (self.root / "evidence.md").write_text(
            "Failure evidence: no supported positive result."
        )
        r.write(
            self.root / "hypotheses.json",
            {"H1": {"status": "inconclusive", "evidence": ["evidence.md"]}},
        )
        r.write(
            self.root / "completion_evidence.json",
            {k: ["evidence.md"] for k in r.CHECKS[1:]},
        )
        for name in (
            "analysis_report.md",
            "ablation_report.md",
            "hypothesis_report.md",
            "failure_report.md",
        ):
            (self.root / name).write_text(
                "Negative result: this simulated experiment failed against the predefined "
                "validation protocol. The mechanism remains inconclusive because the "
                "available evidence file evidence.md contains no successful treatment "
                "effect and does not isolate a causal pathway."
            )
        r.write(
            self.root / "public_artifacts.json",
            {
                name: {
                    "aggregate_only": True,
                    "contains_sensitive_data": False,
                }
                for name in (
                    "analysis_report.md",
                    "ablation_report.md",
                    "hypothesis_report.md",
                    "failure_report.md",
                )
            },
        )
        r.export_reports(self.root)
        self.assertEqual(
            r.contract(
                self.root, {"task_type": "research", "experiment_matrix": [eid]}
            ),
            [],
        )


if __name__ == "__main__":
    unittest.main()
