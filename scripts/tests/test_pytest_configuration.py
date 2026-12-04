import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
PYTEST_CONFIG = BACKEND / "pytest.ini"


class PytestConfigurationTests(unittest.TestCase):
    def test_default_marker_filter_excludes_opt_in_categories(self):
        test_source = """
import pytest

@pytest.mark.postgres
def test_postgres():
    pass

@pytest.mark.live_service
def test_live_service():
    pass

@pytest.mark.real_llm
def test_real_llm():
    pass

@pytest.mark.integration
def test_integration():
    pass

def test_default():
    pass
"""
        with tempfile.TemporaryDirectory() as directory:
            test_file = Path(directory) / "test_marker_selection.py"
            test_file.write_text(test_source, encoding="utf-8")
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "--collect-only",
                    "-q",
                    "-c",
                    str(PYTEST_CONFIG),
                    str(test_file),
                ],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
            )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("test_default", result.stdout)
        for excluded in (
            "test_postgres",
            "test_live_service",
            "test_real_llm",
            "test_integration",
        ):
            self.assertNotIn(excluded, result.stdout)

    def test_pr02_opt_in_modules_collect_without_configuration_errors(self):
        modules = [
            BACKEND / "tests" / "test_durable_indexing_postgres.py",
            BACKEND / "tests" / "test_llm_telemetry_postgres.py",
            BACKEND / "tests" / "test_profile_persistence_postgres.py",
            BACKEND / "tests" / "test_recommendation_refresh_lease_postgres.py",
            BACKEND / "tests" / "test_resume_fix_entitlements_postgres.py",
            BACKEND / "tests" / "test_issue12_integration_safety.py",
        ]
        with tempfile.TemporaryDirectory() as docs_dir:
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "--collect-only",
                    "-q",
                    "-m",
                    "postgres or integration",
                    "-c",
                    str(PYTEST_CONFIG),
                    *[str(module) for module in modules],
                ],
                cwd=BACKEND,
                env={**os.environ, "EVE_DOCS_DIR": docs_dir},
                capture_output=True,
                text=True,
                check=False,
            )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("ERROR collecting", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
