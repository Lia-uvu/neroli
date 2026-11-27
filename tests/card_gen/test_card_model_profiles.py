"""Tests for per-source card model profile routing and build_model_from_profile."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import cli  # noqa: E402
import config  # noqa: E402
from model import APIChatModel, CLIModel, build_model_from_profile  # noqa: E402


class CardModelProfileRoutingTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "prompts" / "personas").mkdir(parents=True)
        (self.root / "prompts" / "personas" / "den.md").write_text("den", encoding="utf-8")
        (self.root / "prompts" / "personas" / "studio.md").write_text(
            "studio", encoding="utf-8"
        )
        self.cfg = config.from_dicts(
            {
                "rooms": [
                    {"name": "den"},
                    {"name": "studio"},
                ],
                "sources": [
                    {
                        "adapter": "pi",
                        "rooms": ["den"],
                        "cards": True,
                        "card_model": "cli-default",
                    },
                    {
                        "adapter": "agy",
                        "room": "studio",
                        "cards": True,
                        "card_model": "deepseek-api",
                    },
                ],
            },
            {
                "model_profiles": {
                    "cli-default": {
                        "provider": "cli",
                        "cli_cmd": "/usr/local/bin/agy --model {model} -p",
                        "model": "example-cli-model",
                        "reasoning_effort": "medium",
                    },
                    "deepseek-api": {
                        "provider": "api",
                        "base_url": "https://api.deepseek.com/v1",
                        "api_key_env": "DEEPSEEK_API_KEY",
                        "model": "deepseek-chat",
                        "temperature": 0.0,
                        "timeout": 120,
                    },
                },
                "card_gen": {"model_profile": "cli-default"},
            },
            base_dir=self.root,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_build_model_from_profile_cli_and_api(self) -> None:
        cli_runner = build_model_from_profile(self.cfg.model_profile("cli-default"))
        self.assertIsInstance(cli_runner, CLIModel)
        self.assertIn("example-cli-model", cli_runner.name)

        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-test-key"}, clear=False):
            api_runner = build_model_from_profile(self.cfg.model_profile("deepseek-api"))
        self.assertIsInstance(api_runner, APIChatModel)
        self.assertEqual(api_runner.name, "deepseek-chat")
        self.assertEqual(api_runner.base_url, "https://api.deepseek.com/v1")
        self.assertEqual(api_runner.api_key, "sk-test-key")

    def test_card_model_resolver_routes_by_source_and_honors_cli_override(self) -> None:
        import argparse

        args = argparse.Namespace(
            profile=None,
            provider=None,
            model=None,
            model_cmd=None,
            api_base_url=None,
            api_key_env=None,
            api_temperature=None,
            api_max_tokens=None,
            api_timeout=None,
        )
        resolver = cli._card_model_resolver(args, self.cfg)
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-test-key"}, clear=False):
            pi_runner = resolver("pi", "den")
            studio_runner = resolver("agy", "studio")
        self.assertIsInstance(pi_runner, CLIModel)
        self.assertIsInstance(studio_runner, APIChatModel)
        self.assertEqual(studio_runner.name, "deepseek-chat")

        override_args = argparse.Namespace(**{**vars(args), "profile": "cli-default"})
        override_resolver = cli._card_model_resolver(override_args, self.cfg)
        self.assertIsInstance(override_resolver("agy", "studio"), CLIModel)


if __name__ == "__main__":
    unittest.main()
