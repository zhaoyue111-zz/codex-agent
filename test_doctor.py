import os
from pathlib import Path
import json
import tempfile
import unittest
from unittest.mock import patch

import doctor
import paths


class DoctorTests(unittest.TestCase):
    def test_default_doctor_is_read_only_and_only_probes_cli_metadata(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            log = base / "invocations.log"
            binary = base / "codex-stub"
            binary.write_text(
                "#!/bin/sh\n"
                "case \"$*\" in\n"
                "  --version) echo 'codex-cli mock 1.0';;\n"
                "  'exec --help') echo '--sandbox workspace-write --model -c, --config --json --output-last-message --skip-git-repo-check';;\n"
                "  'exec resume --help') echo 'resume --model -c, --config --json --output-last-message --skip-git-repo-check';;\n"
                "  *) echo called >> \"$DOCTOR_CALL_LOG\"; exit 9;;\n"
                "esac\n"
            )
            binary.chmod(0o700)
            config = base / "config.yaml"
            config.write_text(f"codex: {binary}\nmodel: local-model\nreasoning_effort: medium\n")
            before = sorted(path.name for path in base.iterdir())
            mail_status = {
                "recipient_configured": True, "recipient_source": str(base / "mail-to"),
                "checked_paths": [str(base / "mail-to")], "recipient_priority": "temporary config only",
                "credential_status": "stubbed", "counts": {},
            }
            with patch.object(paths, "DATA_ROOT", base / "data"), \
                    patch.object(paths, "CONFIG", base / "private"), \
                    patch.object(paths, "SOURCE_PRIVATE_CONFIG", base / "legacy-private"), \
                    patch.object(paths, "config_file", return_value=config), \
                    patch.object(doctor.lab.mail_notice, "status_snapshot", return_value=mail_status), \
                    patch.dict(os.environ, {"DOCTOR_CALL_LOG": str(log)}):
                result = doctor.inspect(smoke=False)
            after = sorted(path.name for path in base.iterdir())
            self.assertTrue(result["ok"], result)
            self.assertEqual(before, after)
            self.assertFalse(log.exists())
            self.assertTrue(any(item["name"] == "codex_exec_arguments" and item["ok"] for item in result["checks"]))
            self.assertIn("partial self-repair", next(item["detail"] for item in result["checks"] if item["name"] == "maintenance_auto_repair"))

    def test_explicit_smoke_uses_production_call_builder_and_schema(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            project = base / "project"
            project.mkdir()
            args_path = base / "smoke-args.json"
            binary = base / "codex-stub"
            binary.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, pathlib, sys\n"
                "args = sys.argv[1:]\n"
                "if args == ['--version']:\n"
                " print('codex-cli mock 1.0')\n"
                "elif args == ['exec', '--help']:\n"
                " print('--sandbox workspace-write read-only --model -c, --config --json --output-last-message --output-schema --skip-git-repo-check')\n"
                "elif args == ['exec', 'resume', '--help']:\n"
                " print('resume --model -c, --config --json --output-last-message --output-schema --skip-git-repo-check')\n"
                "else:\n"
                " pathlib.Path(os.environ['DOCTOR_ARGS_PATH']).write_text(json.dumps(args))\n"
                " output = args[args.index('--output-last-message') + 1]\n"
                " answer = {'analysis':'stub response','jobs':[],'research_updates':{key:None for key in ['findings.md','failed_approaches.md','unresolved_questions.md','next_decisions.md','hypotheses.json','completion_evidence.json','analysis_report.md','ablation_report.md','hypothesis_report.md','failure_report.md','public_artifacts.json']}}\n"
                " pathlib.Path(output).write_text(json.dumps(answer))\n"
            )
            binary.chmod(0o700)
            config = base / "config.yaml"
            config.write_text(f"project: {project}\ncodex: {binary}\nmodel: local-model\nreasoning_effort: medium\n")
            mail_status = {
                "recipient_configured": True, "recipient_source": str(base / "mail-to"),
                "checked_paths": [str(base / "mail-to")], "recipient_priority": "temporary config only",
                "credential_status": "stubbed", "counts": {},
            }
            with patch.object(paths, "DATA_ROOT", base / "data"), \
                    patch.object(paths, "CONFIG", base / "private"), \
                    patch.object(paths, "SOURCE_PRIVATE_CONFIG", base / "legacy-private"), \
                    patch.object(paths, "config_file", return_value=config), \
                    patch.object(doctor.lab.mail_notice, "status_snapshot", return_value=mail_status), \
                    patch.dict(os.environ, {"DOCTOR_ARGS_PATH": str(args_path)}):
                result = doctor.inspect(smoke=True)
            smoke = next(item for item in result["checks"] if item["name"] == "codex_smoke")
            self.assertTrue(smoke["ok"], smoke)
            arguments = json.loads(args_path.read_text())
            self.assertIn("--sandbox", arguments)
            self.assertEqual(arguments[arguments.index("--sandbox") + 1], "read-only")
            schema_path = arguments[arguments.index("--output-schema") + 1]
            self.assertEqual(Path(schema_path).resolve(), doctor.lab.HERE / "schema.json")
            self.assertEqual(arguments[arguments.index("--model") + 1], "local-model")
            self.assertEqual(arguments[arguments.index("-c") + 1], 'model_reasoning_effort="medium"')


if __name__ == "__main__":
    unittest.main()
