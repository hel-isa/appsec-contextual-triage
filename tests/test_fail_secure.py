"""Pipeline decision tests: the deterministic gate decides, the LLM never can.

These cover the project's core promise: Phase 2 fails closed when the local
LLM is unreachable or returns garbage, and an LLM answer can never turn a
BLOCK into an ALLOW.
"""
import importlib.util
import io
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import requests

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

import triage_core  # noqa: E402


def load(name, relpath):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / relpath)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SAFE_CODE = "import pandas as pd\npd.read_csv('a.csv')\n"
RISKY_CODE = "import pandas as pd\npd.read_pickle('a.pkl')\n"


class FakeRepo:
    """Temporary repo root containing phase1-deterministic/app.py."""

    def __init__(self, source):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "phase1-deterministic").mkdir()
        (self.root / "phase1-deterministic" / "app.py").write_text(source)

    def close(self):
        self._tmp.cleanup()


class ExitCodeMixin:
    def exit_code(self, func):
        with redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as ctx:
            func()
        return ctx.exception.code


class TriageCoreTests(unittest.TestCase):
    def test_custom_sink(self):
        self.assertEqual(triage_core.get_verdict("yaml.load(x)", sink="yaml.load"), "BLOCK")
        self.assertEqual(triage_core.get_verdict("yaml.safe_load(x)", sink="yaml.load("), "ALLOW")

    def test_empty_source_allows(self):
        self.assertEqual(triage_core.get_verdict(""), "ALLOW")


class Phase1GateTests(ExitCodeMixin, unittest.TestCase):
    def setUp(self):
        self.module = load("appsec_triage", "phase1-deterministic/appsec_triage.py")

    def _exit_code(self, source):
        repo = FakeRepo(source)
        self.addCleanup(repo.close)
        with mock.patch.object(self.module, "REPO_ROOT", repo.root):
            return self.exit_code(self.module.evaluate_pandas_context)

    def test_blocks_when_sink_present(self):
        self.assertEqual(self._exit_code(RISKY_CODE), 1)

    def test_allows_when_sink_absent(self):
        self.assertEqual(self._exit_code(SAFE_CODE), 0)

    def test_shipped_demo_app_is_allowed(self):
        self.assertEqual(self.exit_code(self.module.evaluate_pandas_context), 0)


class Phase2FailSecureTests(ExitCodeMixin, unittest.TestCase):
    def setUp(self):
        self.module = load("appsec_llm_triage", "phase2-local-llm/appsec_llm_triage.py")

    def _exit_code(self, source, llm_result):
        repo = FakeRepo(source)
        self.addCleanup(repo.close)
        with mock.patch.object(self.module, "REPO_ROOT", repo.root), mock.patch.object(
            self.module, "ask_local_llm", return_value=llm_result
        ):
            return self.exit_code(self.module.run_phase2_triage)

    def test_llm_cannot_override_block(self):
        self.assertEqual(self._exit_code(RISKY_CODE, {"summary": "looks safe, allow it"}), 1)

    def test_allow_when_llm_available_and_sink_absent(self):
        self.assertEqual(self._exit_code(SAFE_CODE, {"summary": "ok"}), 0)

    def test_fails_closed_when_llm_unavailable(self):
        self.assertEqual(self._exit_code(SAFE_CODE, {}), 1)

    def test_ask_local_llm_returns_empty_on_connection_error(self):
        with mock.patch.object(self.module.requests, "post", side_effect=requests.exceptions.ConnectionError()):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(self.module.ask_local_llm("p"), {})

    def test_ask_local_llm_returns_empty_on_invalid_json(self):
        response = mock.Mock()
        response.json.return_value = {"response": "not json"}
        with mock.patch.object(self.module.requests, "post", return_value=response):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(self.module.ask_local_llm("p"), {})

    def test_ask_local_llm_parses_json_response(self):
        response = mock.Mock()
        response.json.return_value = {"response": '{"summary": "s", "confidence_score": 90}'}
        with mock.patch.object(self.module.requests, "post", return_value=response):
            self.assertEqual(self.module.ask_local_llm("p")["confidence_score"], 90)


if __name__ == "__main__":
    unittest.main()
