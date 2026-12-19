import os
from pathlib import Path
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
            with patch.object(paths, "config_file", return_value=config), patch.dict(os.environ, {"DOCTOR_CALL_LOG": str(log)}):
                result = doctor.inspect(smoke=False)
            after = sorted(path.name for path in base.iterdir())
            self.assertTrue(result["ok"], result)
            self.assertEqual(before, after)
            self.assertFalse(log.exists())
            self.assertTrue(any(item["name"] == "codex_exec_arguments" and item["ok"] for item in result["checks"]))


if __name__ == "__main__":
    unittest.main()
