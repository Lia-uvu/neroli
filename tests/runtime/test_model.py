"""Model runner retry semantics."""
from __future__ import annotations

import io
import json
import subprocess
import shlex
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from config import ModelProfile
from model import (
    APIChatModel,
    CLIModel,
    _build_codex_cmd_with_effort,
    _codex_bin,
    build_model_from_profile,
    default_codex_command,
)


class CLIModelSuccessArtifactTest(unittest.TestCase):
    def test_empty_stdout_with_success_artifact_does_not_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            artifact = Path(tmp) / "submission.json"

            def run_once(*_args, **_kwargs):
                artifact.write_text('{"digest":"ok"}', encoding="utf-8")
                return subprocess.CompletedProcess(["fake"], 0, stdout="", stderr="")

            runner = CLIModel("fake", cwd=tmp, success_artifact="submission.json")
            with mock.patch("model.subprocess.run", side_effect=run_once) as run, \
                    mock.patch("model.time.sleep") as sleep:
                output = runner.run("prompt")

            self.assertEqual(output, "(success artifact: submission.json)")
            self.assertEqual(run.call_count, 1)
            sleep.assert_not_called()

    def test_empty_stdout_without_artifact_keeps_existing_retry_behavior(self):
        result = subprocess.CompletedProcess(["fake"], 0, stdout="", stderr="")
        with tempfile.TemporaryDirectory() as tmp:
            runner = CLIModel("fake", cwd=tmp, success_artifact="submission.json")
            with mock.patch("model.subprocess.run", return_value=result) as run, \
                    mock.patch("model.time.sleep") as sleep:
                with self.assertRaisesRegex(RuntimeError, "empty output"):
                    runner.run("prompt")

            self.assertEqual(run.call_count, 4)
            self.assertEqual([c.args[0] for c in sleep.call_args_list], [30, 60, 120])

    def test_nonzero_exit_with_success_artifact_does_not_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            artifact = Path(tmp) / "submission.json"

            def submitted_then_cleanup_failed(*_args, **_kwargs):
                artifact.write_text('{"digest":"ok"}', encoding="utf-8")
                return subprocess.CompletedProcess(
                    ["fake"], 1, stdout="", stderr="telemetry cleanup failed"
                )

            runner = CLIModel("fake", cwd=tmp, success_artifact="submission.json")
            with mock.patch("model.subprocess.run", side_effect=submitted_then_cleanup_failed) as run, \
                    mock.patch("model.time.sleep") as sleep:
                output = runner.run("prompt")

            self.assertEqual(output, "(success artifact: submission.json)")
            self.assertEqual(run.call_count, 1)
            sleep.assert_not_called()
            self.assertEqual(runner.last_attempts[0]["status"], "exit_nonzero")

    def test_timeout_with_success_artifact_does_not_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            artifact = Path(tmp) / "submission.json"

            def submitted_then_timed_out(*_args, **_kwargs):
                artifact.write_text('{"digest":"ok"}', encoding="utf-8")
                raise subprocess.TimeoutExpired(["fake"], 300, output="", stderr="hung after submit")

            runner = CLIModel("fake", cwd=tmp, success_artifact="submission.json")
            with mock.patch("model.subprocess.run", side_effect=submitted_then_timed_out) as run, \
                    mock.patch("model.time.sleep") as sleep:
                output = runner.run("prompt")

            self.assertEqual(output, "(success artifact: submission.json)")
            self.assertEqual(run.call_count, 1)
            sleep.assert_not_called()
            self.assertEqual(runner.last_attempts[0]["status"], "timeout")


class CodexCommandTest(unittest.TestCase):
    def test_codex_bin_finds_current_chatgpt_app_layout_without_path(self):
        current = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex"
        with mock.patch.dict("model.os.environ", {}, clear=True), \
                mock.patch("model.shutil.which", return_value=None), \
                mock.patch("model.os.path.exists", side_effect=lambda path: path == current):
            self.assertEqual(_codex_bin(), current)

    def assert_uses_minimal_instructions(self, command: str):
        argv = shlex.split(command)
        overrides = [argv[i + 1] for i, arg in enumerate(argv[:-1]) if arg == "-c"]
        instruction_overrides = [
            value for value in overrides if value.startswith("model_instructions_file=")
        ]

        self.assertEqual(len(instruction_overrides), 1)
        path = Path(instruction_overrides[0].split("=", 1)[1].strip('"'))
        self.assertTrue(path.is_absolute())
        self.assertEqual(path.read_text(encoding="utf-8"), ".\n")

    def test_effort_command_replaces_codex_base_instructions(self):
        self.assert_uses_minimal_instructions(
            _build_codex_cmd_with_effort("gpt-test", "low")
        )

    def test_default_command_replaces_codex_base_instructions(self):
        self.assert_uses_minimal_instructions(default_codex_command("gpt-test"))

    def test_build_model_from_profile_rejects_queue_provider(self):
        profile = ModelProfile(
            name="gemini-app",
            provider="queue",
            model="gemini-app",
            queue_dir=Path("/tmp/card-queue"),
        )
        with self.assertRaisesRegex(ValueError, "provider='queue'"):
            build_model_from_profile(profile)


class _FakeHTTPResponse:
    def __init__(self, payload: dict) -> None:
        self._data = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._data

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, *_args) -> bool:
        return False


class APIChatModelRetryTest(unittest.TestCase):
    def _runner(self) -> APIChatModel:
        return APIChatModel("deepseek-flash", "https://api.example.com/v1", "test-key")

    def test_retries_on_timeout_then_succeeds(self):
        runner = self._runner()
        ok_resp = _FakeHTTPResponse({"choices": [{"message": {"content": "ok"}}]})
        with mock.patch(
            "model.urllib.request.urlopen",
            side_effect=[
                TimeoutError("The read operation timed out"),
                TimeoutError("The read operation timed out"),
                ok_resp,
            ],
        ) as urlopen, mock.patch("model.time.sleep") as sleep:
            output = runner.run("hello")

        self.assertEqual(output, "ok")
        self.assertEqual(urlopen.call_count, 3)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [2.0, 5.0])

    def test_retries_on_retryable_http_status_then_succeeds(self):
        runner = self._runner()
        err_503 = urllib.error.HTTPError(
            "https://api.example.com/v1/chat/completions",
            503,
            "Service Unavailable",
            hdrs=None,
            fp=io.BytesIO(b"temporarily unavailable"),
        )
        ok_resp = _FakeHTTPResponse({"choices": [{"message": {"content": "recovered"}}]})
        with mock.patch(
            "model.urllib.request.urlopen",
            side_effect=[err_503, ok_resp],
        ) as urlopen, mock.patch("model.time.sleep") as sleep:
            output = runner.run("hello")

        self.assertEqual(output, "recovered")
        self.assertEqual(urlopen.call_count, 2)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [2.0])

    def test_does_not_retry_on_402_insufficient_balance(self):
        runner = self._runner()
        err_402 = urllib.error.HTTPError(
            "https://api.example.com/v1/chat/completions",
            402,
            "Payment Required",
            hdrs=None,
            fp=io.BytesIO(b"Insufficient Balance"),
        )
        with mock.patch(
            "model.urllib.request.urlopen",
            side_effect=err_402,
        ) as urlopen, mock.patch("model.time.sleep") as sleep:
            with self.assertRaisesRegex(RuntimeError, "HTTP 402"):
                runner.run("hello")

        self.assertEqual(urlopen.call_count, 1)
        sleep.assert_not_called()

    def test_exhausts_retries_on_persistent_timeout(self):
        runner = self._runner()
        with mock.patch(
            "model.urllib.request.urlopen",
            side_effect=TimeoutError("The read operation timed out"),
        ) as urlopen, mock.patch("model.time.sleep") as sleep:
            with self.assertRaisesRegex(RuntimeError, "The read operation timed out"):
                runner.run("hello")

        self.assertEqual(urlopen.call_count, 3)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [2.0, 5.0])

    def test_thinking_disabled_payload_toggle(self):
        captured: list[dict] = []

        def fake_urlopen(req, timeout=None):
            captured.append(json.loads(req.data.decode("utf-8")))
            return _FakeHTTPResponse({"choices": [{"message": {"content": "ok"}}]})

        with mock.patch("model.urllib.request.urlopen", side_effect=fake_urlopen):
            APIChatModel("deepseek-flash", "https://api.example.com/v1", "k").run("hi")
            APIChatModel(
                "deepseek-flash", "https://api.example.com/v1", "k", thinking_disabled=True
            ).run("hi")

        self.assertNotIn("thinking", captured[0])
        self.assertEqual(captured[1]["thinking"], {"type": "disabled"})


if __name__ == "__main__":
    unittest.main()
