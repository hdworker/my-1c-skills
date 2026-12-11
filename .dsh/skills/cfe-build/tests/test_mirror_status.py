import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "cfe-build.py"
spec = importlib.util.spec_from_file_location("cfe_build", SCRIPT)
cfe_build = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = cfe_build
spec.loader.exec_module(cfe_build)


class MirrorStatusTests(unittest.TestCase):
    @staticmethod
    def built_summary():
        return {
            "extension": {"name": "TestExtension", "version": "1.2"},
            "output": {"path": "build/TestExtension.cfe", "size": 12,
                       "sha256": "0123456789abcdef"},
            "total_ms": 5, "verify": None, "work_kept": False,
        }

    def invoke_main(self, json_path, flags, mirror_result=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch.object(cfe_build, "build", return_value=self.built_summary()),
            patch.object(cfe_build, "_cc_export_log") as export_log,
            patch.object(cfe_build, "run_commit_mirror", return_value=mirror_result) as mirror,
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            result = cfe_build.main([
                "-SourceDir", "src/TestExtension", "-OutputFile", "build/TestExtension.cfe",
                "-Json", str(json_path), *flags,
            ])
        summary = json.loads(json_path.read_text(encoding="utf-8"))
        return result, summary, export_log, mirror, stdout.getvalue(), stderr.getvalue()

    def test_no_mirror_is_reported_in_console_json_and_log(self):
        with tempfile.TemporaryDirectory() as temp:
            json_path = Path(temp) / "build.json"
            result, summary, export_log, mirror, stdout, _ = self.invoke_main(
                json_path, ["-NoMirror"])
        self.assertEqual(result, cfe_build.EXIT_OK)
        self.assertEqual(summary["mirror"]["status"], "skipped")
        self.assertIn("Зеркало XML: пропущено", stdout)
        mirror.assert_not_called()
        self.assertEqual(export_log.call_args_list[-1].args[3], "cfe-build-mirror-skipped")

    def test_updated_mirror_is_reported_in_console_json_and_log(self):
        updated = {"ok": True, "target": r"D:\mirror\TestExtension", "version": "1.2",
                   "files": 4, "sourceDir": "src/TestExtension"}
        with tempfile.TemporaryDirectory() as temp:
            json_path = Path(temp) / "build.json"
            result, summary, export_log, mirror, stdout, _ = self.invoke_main(
                json_path, [], updated)
        self.assertEqual(result, cfe_build.EXIT_OK)
        self.assertEqual(summary["mirror"]["status"], "updated")
        self.assertIn("Зеркало XML: обновлено", stdout)
        mirror.assert_called_once()
        self.assertEqual(export_log.call_args_list[-1].args[3], "cfe-build-mirror")

    def test_mirror_error_is_reported_but_keeps_built_artifact_success(self):
        failed = {"ok": False, "error": "denied"}
        with tempfile.TemporaryDirectory() as temp:
            json_path = Path(temp) / "build.json"
            result, summary, export_log, mirror, _, stderr = self.invoke_main(
                json_path, [], failed)
        self.assertEqual(result, cfe_build.EXIT_OK)
        self.assertEqual(summary["mirror"]["status"], "error")
        self.assertIn("ошибка обновления", stderr)
        self.assertEqual(export_log.call_args_list[-1].args[3], "cfe-build-mirror-error")

    def test_no_mirror_and_legacy_no_commit_are_aliases(self):
        parser = cfe_build.build_parser()
        base = ["-SourceDir", "src", "-OutputFile", "build/test.cfe"]
        self.assertTrue(parser.parse_args(base + ["-NoMirror"]).no_commit)
        self.assertTrue(parser.parse_args(base + ["-NoCommit"]).no_commit)
        self.assertFalse(parser.parse_args(base).no_commit)

    def test_expected_target_obeys_argument_environment_and_default(self):
        with patch.dict(os.environ, {"ONEC_COMMIT_DIR": r"E:\mirror"}):
            args = SimpleNamespace(commit_dir=r"F:\override")
            self.assertEqual(cfe_build.expected_mirror_target("Test", args), r"F:\override\Test")
            args.commit_dir = None
            self.assertEqual(cfe_build.expected_mirror_target("Test", args), r"E:\mirror\Test")
        with patch.dict(os.environ, {}, clear=True):
            args = SimpleNamespace(commit_dir=None)
            self.assertEqual(cfe_build.expected_mirror_target("Test", args),
                             r"D:\Общая 1с\Grishin1C\_COMMIT\Test")

    def test_all_outcomes_have_distinct_export_log_events(self):
        self.assertEqual(cfe_build.mirror_log_operation("updated"), "cfe-build-mirror")
        self.assertEqual(cfe_build.mirror_log_operation("skipped"), "cfe-build-mirror-skipped")
        self.assertEqual(cfe_build.mirror_log_operation("error"), "cfe-build-mirror-error")
        with self.assertRaises(KeyError):
            cfe_build.mirror_log_operation("unknown")


if __name__ == "__main__":
    unittest.main()
