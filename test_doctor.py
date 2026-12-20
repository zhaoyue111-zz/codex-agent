import os
from pathlib import Path
import json
import tempfile
import unittest
from unittest.mock import patch

import agent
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
                result = doctor.inspect(smoke=True, project=project)
            smoke = next(item for item in result["checks"] if item["name"] == "codex_smoke")
            self.assertTrue(smoke["ok"], smoke)
            arguments = json.loads(args_path.read_text())
            self.assertIn("--sandbox", arguments)
            self.assertEqual(arguments[arguments.index("--sandbox") + 1], "read-only")
            schema_path = arguments[arguments.index("--output-schema") + 1]
            self.assertEqual(Path(schema_path).resolve(), doctor.lab.HERE / "schema.json")
            self.assertEqual(arguments[arguments.index("--model") + 1], "local-model")
            self.assertEqual(arguments[arguments.index("-c") + 1], 'model_reasoning_effort="medium"')

    def test_project_context_uses_current_task_config_and_live_options_read_only(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            project = base / "research-project"
            project.mkdir()
            data = base / "data"
            projects = data / "projects"
            private = base / "private"
            private.mkdir()
            binary = base / "codex-stub"
            binary.write_text("#!/bin/sh\ncase \"$*\" in\n  --version) echo 'codex-cli mock 1.0';;\n  'exec --help') echo '--sandbox workspace-write read-only --model -c, --config --json --output-last-message --output-schema --skip-git-repo-check';;\n  'exec resume --help') echo 'resume --model -c, --config --json --output-last-message --output-schema --skip-git-repo-check';;\nesac\n")
            binary.chmod(0o700)
            config_file = private / "config.yaml"
            config_file.write_text(f"codex: {binary}\nproject: /example/that/does/not/exist\nmodel: global-model\nreasoning_effort: medium\n")
            options = project / "codex-agent.yaml"
            options.write_text("model: live-project-model\n")
            mail_status = {
                "recipient_configured": True, "recipient_source": str(private / "mail-to"),
                "checked_paths": [str(private / "mail-to")], "recipient_priority": "temporary config only",
                "credential_status": "stubbed", "credential_python": "/usr/bin/python3",
                "dispatcher_python": "/usr/bin/python3", "counts": {},
            }
            with patch.object(paths, "DATA_ROOT", data), \
                    patch.object(paths, "PROJECTS", projects), \
                    patch.object(paths, "LEGACY_PROJECTS", base / "legacy"), \
                    patch.object(paths, "CONFIG", private), \
                    patch.object(paths, "SOURCE_PRIVATE_CONFIG", base / "legacy-private"), \
                    patch.object(paths, "config_file", return_value=config_file), \
                    patch.object(doctor.lab.mail_notice, "status_snapshot", return_value=mail_status):
                project_data = paths.resolve_project(project)
                run = paths.task_run_path(project_data, "task", "20261220-120000--doctor")
                (run / ".internal").mkdir(parents=True)
                (run / ".internal" / "state.json").write_text("{}")
                saved = doctor.lab.normalize_config({
                    "project": str(project), "codex": str(binary), "model": "saved-model",
                    "reasoning_effort": "medium", "task_slug": "task", "auto_reload": True,
                })
                (run / ".internal" / "config.json").write_text(json.dumps(saved))
                paths.set_current(project_data, run, "task")
                saved_before = (run / ".internal" / "config.json").read_bytes()
                result = doctor.inspect(project=project)
                saved_after = (run / ".internal" / "config.json").read_bytes()
            self.assertTrue(result["ok"], result)
            self.assertEqual(saved_before, saved_after)
            self.assertEqual(result["project"]["path"], str(project))
            self.assertEqual(result["project"]["task"], "task")
            self.assertEqual(result["project"]["model"], "live-project-model")
            self.assertIn(".internal/config.json", result["project"]["configuration_source"])
            self.assertTrue(result["project"]["project_options"]["applied"])
            self.assertTrue(next(item for item in result["checks"] if item["name"] == "project_config_validation")["ok"])

    def test_smoke_without_project_does_not_use_global_example_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            binary = base / "codex-stub"
            log = base / "calls"
            binary.write_text(
                "#!/bin/sh\n"
                "case \"$*\" in\n"
                "  --version) echo 'codex-cli mock 1.0';;\n"
                "  'exec --help') echo '--sandbox read-only --model -c, --config --json --output-last-message --output-schema --skip-git-repo-check';;\n"
                "  'exec resume --help') echo 'resume --model -c, --config --json --output-last-message --output-schema --skip-git-repo-check';;\n"
                "  *) echo called >> \"$DOCTOR_CALL_LOG\";;\n"
                "esac\n"
            )
            binary.chmod(0o700)
            config = base / "config.yaml"
            config.write_text(f"project: /example/not-a-current-project\ncodex: {binary}\nmodel: local-model\nreasoning_effort: medium\n")
            with patch.object(paths, "DATA_ROOT", base / "data"), \
                    patch.object(paths, "CONFIG", base / "private"), \
                    patch.object(paths, "SOURCE_PRIVATE_CONFIG", base / "legacy"), \
                    patch.object(paths, "config_file", return_value=config), \
                    patch.object(doctor.lab.mail_notice, "status_snapshot", return_value={
                        "recipient_configured": False, "recipient_source": None,
                        "checked_paths": [], "recipient_priority": "temporary config only",
                        "credential_status": "no_recipient", "counts": {},
                    }), patch.dict(os.environ, {"DOCTOR_CALL_LOG": str(log)}):
                result = doctor.inspect(smoke=True)
            smoke = next(item for item in result["checks"] if item["name"] == "codex_smoke")
            self.assertFalse(smoke["ok"])
            self.assertIn("explicit project selection", smoke["detail"])
            self.assertFalse(log.exists())

    def test_disabled_flclash_controller_reports_source_without_a_guessed_address(self):
        with patch("mihomo_control.resolve_controller", return_value=(
            None, "external controller disabled in /tmp/flclash/config.yaml"
        )):
            ok, detail = doctor._controller_check({
                "proxy": {"enabled": True, "controller": {"auto_discover": True}}
            })
        self.assertFalse(ok)
        self.assertIn("address=<disabled>", detail)
        self.assertIn("/tmp/flclash/config.yaml", detail)
        self.assertNotIn("59903", detail)

    def test_agent_doctor_returns_failure_status_for_failed_check(self):
        with patch("sys.argv", ["codex-agent", "doctor"]), \
                patch.object(agent.doctor_tools, "inspect", return_value={"ok": False, "checks": []}), \
                patch("builtins.print"):
            self.assertEqual(agent.main(), 1)


if __name__ == "__main__":
    unittest.main()
