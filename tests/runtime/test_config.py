"""Tests for config topology, pure loading, and fail-fast validation."""
from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import config  # noqa: E402


class ConfigValidationTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "prompts" / "personas").mkdir(parents=True)
        (self.root / "prompts" / "personas" / "den.md").write_text("den\n", encoding="utf-8")
        (self.root / "prompts" / "personas" / "loft.md").write_text("loft\n", encoding="utf-8")
        self.den_dir = self.root / "den"
        self.loft_dir = self.root / "loft"
        self.proj_den = self.root / "proj-den"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_valid_topology_with_pure_reader_and_sources(self) -> None:
        cfg = config.from_dicts(
            {
                "rooms": [
                    {
                        "name": "den",
                        "dir": str(self.den_dir),
                        "outputs": {
                            "cards_last24": True,
                            "last24_summary": True,
                            "midlayer": True,
                        },
                    },
                    {
                        "name": "loft",
                        "dir": str(self.loft_dir),
                        "outputs": {"cards_last24": True},
                    },
                    {"name": "workshop"},
                    {"name": "studio"},
                ],
                "sources": [
                    {"adapter": "porch", "rooms": ["den", "loft"], "cards": True},
                    {
                        "adapter": "claude-code",
                        "room": "den",
                        "path": str(self.proj_den),
                        "watch": False,
                        "cards": True,
                    },
                    {"adapter": "claude-ai", "room": "den", "cards": False},
                ],
            },
            base_dir=self.root,
        )
        self.assertEqual(cfg.room_names, ("den", "loft", "workshop", "studio"))
        self.assertEqual([r.name for r in cfg.rooms_with("cards_last24")], ["den", "loft"])
        self.assertEqual([r.name for r in cfg.rooms_with("last24_summary")], ["den"])
        self.assertEqual([r.name for r in cfg.rooms_with("midlayer")], ["den"])
        self.assertEqual([r.name for r in cfg.rooms_with_dir()], ["den", "loft"])
        self.assertEqual(
            cfg.room("den").persona,
            self.root / "prompts" / "personas" / "den.md",
        )
        self.assertEqual(cfg.room("workshop").outputs, frozenset())
        self.assertIsNone(cfg.room("workshop").dir)
        self.assertEqual(
            cfg.room_for_source_path(self.proj_den / "abc.jsonl"),
            "den",
        )
        self.assertIsNone(cfg.room_for_source_path(self.root / "other" / "abc.jsonl"))
        self.assertEqual(cfg.sources(adapter="claude-code", watch=True), ())
        self.assertEqual(len(cfg.sources(adapter="claude-code", watch=False)), 1)
        self.assertIsNotNone(cfg.validate_source_room("porch", "loft"))

    def test_missing_persona_fails_fast_for_outputs_and_card_sources(self) -> None:
        with self.assertRaisesRegex(ValueError, "without persona file"):
            config.from_dicts(
                {
                    "rooms": [
                        {
                            "name": "ghost",
                            "dir": str(self.root / "ghost"),
                            "outputs": {"midlayer": True},
                        }
                    ]
                },
                base_dir=self.root,
            )

        with self.assertRaisesRegex(ValueError, "without persona file"):
            config.from_dicts(
                {
                    "rooms": [
                        {
                            "name": "ghost",
                            "dir": str(self.root / "ghost"),
                            "outputs": {"last24_summary": True},
                        }
                    ]
                },
                base_dir=self.root,
            )

        with self.assertRaisesRegex(ValueError, "without persona file"):
            config.from_dicts(
                {
                    "rooms": [{"name": "ghost"}],
                    "sources": [{"adapter": "porch", "rooms": ["ghost"], "cards": True}],
                },
                base_dir=self.root,
            )

    def test_output_without_dir_fails_fast(self) -> None:
        with self.assertRaisesRegex(ValueError, "without 'dir'"):
            config.from_dicts(
                {
                    "rooms": [
                        {
                            "name": "den",
                            "outputs": {"cards_last24": True},
                        }
                    ]
                },
                base_dir=self.root,
            )

    def test_unregistered_room_and_wildcard_and_duplicates_fail_fast(self) -> None:
        with self.assertRaisesRegex(ValueError, "unregistered room"):
            config.from_dicts(
                {
                    "rooms": [{"name": "den"}],
                    "sources": [{"adapter": "porch", "rooms": ["loft"], "cards": False}],
                },
                base_dir=self.root,
            )

        with self.assertRaisesRegex(ValueError, "cannot be used as a room name"):
            config.from_dicts({"rooms": [{"name": "*"}]}, base_dir=self.root)

        with self.assertRaisesRegex(ValueError, "duplicate room name"):
            config.from_dicts(
                {"rooms": [{"name": "den"}, {"name": "den"}]},
                base_dir=self.root,
            )

        with self.assertRaisesRegex(ValueError, "duplicate source declaration"):
            config.from_dicts(
                {
                    "rooms": [{"name": "den"}],
                    "sources": [
                        {"adapter": "porch", "room": "den", "cards": False},
                        {"adapter": "porch", "rooms": ["den"], "cards": False},
                    ],
                },
                base_dir=self.root,
            )

    def test_validate_source_room_rejects_unlisted_room(self) -> None:
        cfg = config.from_dicts(
            {
                "rooms": [{"name": "den"}, {"name": "workshop"}],
                "sources": [{"adapter": "porch", "rooms": ["den"], "cards": True}],
            },
            base_dir=self.root,
        )
        with self.assertRaisesRegex(ValueError, "no source authorization"):
            cfg.validate_source_room("porch", "workshop")
        with self.assertRaisesRegex(ValueError, "unknown room"):
            cfg.validate_source_room("porch", "nope")

    def test_source_min_first_session_turns_parsing_and_validation(self) -> None:
        cfg = config.from_dicts(
            {
                "rooms": [{"name": "den"}],
                "sources": [
                    {
                        "adapter": "porch",
                        "rooms": ["den"],
                        "cards": True,
                        "min_first_session_turns": 0,
                    },
                    {
                        "adapter": "claude-code",
                        "room": "den",
                        "path": str(self.proj_den),
                        "cards": True,
                        "min_first_session_turns": 3,
                    },
                    {
                        "adapter": "claude-ai",
                        "room": "den",
                        "cards": False,
                    },
                ],
            },
            base_dir=self.root,
        )
        self.assertEqual(cfg.source_for("porch", "den").min_first_session_turns, 0)
        self.assertEqual(cfg.source_for("claude-code", "den").min_first_session_turns, 3)
        self.assertIsNone(cfg.source_for("claude-ai", "den").min_first_session_turns)

        for bad_value in (-1, True, False, "3"):
            with self.subTest(bad_value=bad_value), self.assertRaisesRegex(
                ValueError, "non-negative integer"
            ):
                config.from_dicts(
                    {
                        "rooms": [{"name": "den"}],
                        "sources": [
                            {
                                "adapter": "porch",
                                "rooms": ["den"],
                                "cards": False,
                                "min_first_session_turns": bad_value,
                            }
                        ],
                    },
                    base_dir=self.root,
                )

    def test_model_profiles_and_per_source_card_model_routing(self) -> None:
        settings = {
            "model_profiles": {
                "_comment": "ignored comment entry",
                "cli-default": {
                    "provider": "cli",
                    "cli_cmd": "agy --model {model} -p",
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
            "entity_resolve": {"judge_profile": "cli-default"},
            "last24_summary": {"model_profile": "cli-default"},
            "midlayer": {"model_profile": "cli-default"},
        }
        cfg = config.from_dicts(
            {
                "rooms": [{"name": "den"}, {"name": "loft"}],
                "sources": [
                    {
                        "adapter": "pi",
                        "rooms": ["den"],
                        "cards": True,
                        "card_model": "cli-default",
                    },
                    {
                        "adapter": "agy",
                        "room": "loft",
                        "cards": True,
                        "card_model": "deepseek-api",
                    },
                    {
                        "adapter": "phone",
                        "rooms": ["den"],
                        "cards": True,
                    },
                ],
            },
            settings,
            base_dir=self.root,
        )
        self.assertEqual(cfg.card_profile_for("pi", "den").name, "cli-default")
        self.assertEqual(cfg.card_profile_for("agy", "loft").name, "deepseek-api")
        self.assertEqual(cfg.card_profile_for("phone", "den").name, "cli-default")
        self.assertEqual(cfg.profile_for_section("entity_resolve", "judge_profile").name, "cli-default")

        with self.assertRaisesRegex(ValueError, "unknown model profile"):
            config.from_dicts(
                {
                    "rooms": [{"name": "den"}],
                    "sources": [
                        {
                            "adapter": "pi",
                            "rooms": ["den"],
                            "cards": True,
                            "card_model": "missing-profile",
                        }
                    ],
                },
                settings,
                base_dir=self.root,
            )

        with self.assertRaisesRegex(ValueError, "unknown model profile"):
            config.from_dicts(
                {"rooms": [{"name": "den"}]},
                {
                    "model_profiles": settings["model_profiles"],
                    "card_gen": {"model_profile": "no-such-profile"},
                },
                base_dir=self.root,
            )

    def test_queue_model_profile_parsing_and_validation(self) -> None:
        cfg = config.from_dicts(
            {"rooms": [{"name": "den"}]},
            {
                "model_profiles": {
                    "gemini-app": {
                        "provider": "queue",
                        "model": "gemini-app",
                        "queue_dir": "data/card-queue",
                    },
                    "abs-queue": {
                        "provider": "queue",
                        "model": "ext",
                        "queue_dir": str(self.root / "abs-q"),
                    },
                },
                "card_gen": {"model_profile": "gemini-app"},
            },
            base_dir=self.root,
        )
        self.assertEqual(cfg.model_profile("gemini-app").provider, "queue")
        self.assertEqual(
            cfg.model_profile("gemini-app").queue_dir,
            self.root / "data" / "card-queue",
        )
        self.assertEqual(
            cfg.model_profile("abs-queue").queue_dir,
            self.root / "abs-q",
        )

        with self.assertRaisesRegex(ValueError, "requires 'queue_dir'"):
            config.from_dicts(
                {"rooms": [{"name": "den"}]},
                {
                    "model_profiles": {
                        "bad-queue": {
                            "provider": "queue",
                            "model": "gemini-app",
                        }
                    }
                },
                base_dir=self.root,
            )

        with self.assertRaisesRegex(ValueError, "'queue_dir' must be a non-empty string"):
            config.from_dicts(
                {"rooms": [{"name": "den"}]},
                {
                    "model_profiles": {
                        "bad-queue": {
                            "provider": "queue",
                            "model": "gemini-app",
                            "queue_dir": "",
                        }
                    }
                },
                base_dir=self.root,
            )

    def test_load_settings_missing_default_returns_empty_but_explicit_raises(self) -> None:
        missing = self.root / "missing-settings.json"
        with mock.patch.object(config, "SETTINGS_FILE", missing):
            self.assertEqual(config.load_settings(), {})
        with self.assertRaises(FileNotFoundError):
            config.load_settings(missing)

    def test_modules_have_no_import_time_config_reads(self) -> None:
        code = (
            "import sys\n"
            f"sys.path.insert(0, {str(ROOT / 'src')!r})\n"
            "import config\n"
            "def _boom(*_a, **_kw): raise AssertionError('config read at import time')\n"
            "config.load = _boom\n"
            "config.load_settings = _boom\n"
            "for name in ('outputs', 'policy', 'workbench', 'timefmt', 'embedding', "
            "'entity_resolve', 'graph', 'community', 'treesnap', 'context', 'last24', "
            "'curator', 'gen_cards', 'card_queue', 'pipeline', 'db', 'loaders'):\n"
            "    __import__(name)\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
