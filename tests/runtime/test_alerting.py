"""Tests for bin/alert-lib.sh and runtime alerting hooks across shell scripts."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ALERT_LIB = ROOT / "bin" / "alert-lib.sh"
WATCH_CARDS = ROOT / "bin" / "watch-cards.sh"
BACKUP_DB = ROOT / "bin" / "backup-db.sh"


class AlertingTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.alert_log = self.root / "alerts.log"
        self.state_dir = self.root / "alert-state"
        self.fake_local = self.root / "fake-alert-local.sh"
        self.fake_local.write_text(
            f'#!/usr/bin/env bash\nprintf "%s\\n" "$1" >> "{self.alert_log}"\n',
            encoding="utf-8",
        )
        self.fake_local.chmod(0o755)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _env(self, **extra: str) -> dict[str, str]:
        env = os.environ.copy()
        env.update(
            {
                "PIPELINE": str(ROOT),
                "NEROLI_ALERT_LOCAL": str(self.fake_local),
                "NEROLI_ALERT_STATE_DIR": str(self.state_dir),
                "NEROLI_ALERT_COOLDOWN_SECONDS": "21600",
            }
        )
        env.update(extra)
        return env

    def test_alert_lib_cooldown_dedup_and_clear_under_bash_and_zsh(self) -> None:
        for shell in ("bash", "zsh"):
            self.alert_log.unlink(missing_ok=True)
            state_dir = self.root / f"state-{shell}"
            script = (
                f'set -euo pipefail; '
                f'PIPELINE="{ROOT}"; '
                f'source "{ALERT_LIB}"; '
                f'neroli_alert "msg-1" "k1" "sig-a" 3600; '
                f'neroli_alert "msg-1-dup" "k1" "sig-a" 3600; '
                f'neroli_alert "msg-2-new-sig" "k1" "sig-b" 3600; '
                f'neroli_alert_clear "k1"; '
                f'neroli_alert "msg-3-after-clear" "k1" "sig-b" 3600; '
                f'neroli_alert "msg-4-no-cooldown" "k2" "sig-c" 0; '
                f'neroli_alert "msg-4-again" "k2" "sig-c" 0'
            )
            res = subprocess.run(
                [shell, "-c", script],
                env=self._env(NEROLI_ALERT_STATE_DIR=str(state_dir)),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=f"{shell} stderr={res.stderr}")
            lines = self.alert_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(
                lines,
                [
                    "msg-1",
                    "msg-2-new-sig",
                    "msg-3-after-clear",
                    "msg-4-no-cooldown",
                    "msg-4-again",
                ],
                msg=f"unexpected alerts for {shell}: {lines}",
            )

    def test_watch_cards_alerts_on_unreadable_db_and_deduplicates(self) -> None:
        missing_db = self.root / "missing.db"
        state_file = self.root / "watermark"
        settings_file = self.root / "settings.json"
        settings_file.write_text(json.dumps({"watcher": {"auto_cards": True}}), encoding="utf-8")

        env = self._env(
            CARD_WATCH_DB=str(missing_db),
            CARD_WATCH_STATE=str(state_file),
            CARD_WATCH_SETTINGS=str(settings_file),
        )
        subprocess.run([str(WATCH_CARDS), "--once"], env=env, capture_output=True, text=True, check=False)
        subprocess.run([str(WATCH_CARDS), "--once"], env=env, capture_output=True, text=True, check=False)

        lines = self.alert_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn("水位", lines[0])

    def test_watch_cards_alerts_when_auto_cards_fails_and_preserves_watermark(self) -> None:
        fake_pipeline = self.root / "fake-pipeline"
        (fake_pipeline / "bin").mkdir(parents=True)
        (fake_pipeline / "data").mkdir(parents=True)
        (fake_pipeline / "config").mkdir(parents=True)

        for name in ("watch-cards.sh", "lock-lib.sh", "alert-lib.sh"):
            target = fake_pipeline / "bin" / name
            target.write_text((ROOT / "bin" / name).read_text(encoding="utf-8"), encoding="utf-8")
            target.chmod(0o755)

        fake_cli = fake_pipeline / "bin" / "cli.py"
        fake_cli.write_text(
            "#!/usr/bin/env python3\n"
            "import sys\n"
            "print('auto-cards error: simulated provider failure')\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        fake_cli.chmod(0o755)

        db_path = fake_pipeline / "data" / "fragments.db"
        conn = sqlite3.connect(db_path)
        conn.execute("CREATE TABLE change_watermarks (name TEXT PRIMARY KEY, revision INTEGER)")
        conn.execute("INSERT INTO change_watermarks (name, revision) VALUES ('nodes', 10)")
        conn.commit()
        conn.close()

        settings_path = fake_pipeline / "config" / "settings.json"
        settings_path.write_text(json.dumps({"watcher": {"auto_cards": True}}), encoding="utf-8")
        wm_state = fake_pipeline / "data" / "card-watch-watermark"
        wm_state.write_text("9\n", encoding="utf-8")

        env = self._env(
            PIPELINE=str(fake_pipeline),
            CARD_WATCH_DB=str(db_path),
            CARD_WATCH_STATE=str(wm_state),
            CARD_WATCH_SETTINGS=str(settings_path),
        )
        res = subprocess.run(
            [str(fake_pipeline / "bin" / "watch-cards.sh"), "--once"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertEqual(wm_state.read_text(encoding="utf-8").strip(), "9")
        lines = self.alert_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn("simulated provider failure", lines[0])

    def test_backup_db_alerts_when_backup_dir_missing(self) -> None:
        fake_pipeline = self.root / "fake-backup-pipeline"
        (fake_pipeline / "bin").mkdir(parents=True)
        for name in ("backup-db.sh", "alert-lib.sh"):
            target = fake_pipeline / "bin" / name
            target.write_text((ROOT / "bin" / name).read_text(encoding="utf-8"), encoding="utf-8")
            target.chmod(0o755)
        fake_cli = fake_pipeline / "bin" / "cli.py"
        fake_cli.write_text("#!/usr/bin/env python3\nprint('')\n", encoding="utf-8")
        fake_cli.chmod(0o755)

        res = subprocess.run(
            [str(fake_pipeline / "bin" / "backup-db.sh")],
            env=self._env(PIPELINE=str(fake_pipeline)),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 1)
        lines = self.alert_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn("backup.dir", lines[0])

    def test_import_queue_alerts_on_resolve_failed_and_clears_on_clean_import(self) -> None:
        fake_pipeline = self.root / "fake-queue-pipeline"
        (fake_pipeline / "bin").mkdir(parents=True)
        (fake_pipeline / "data").mkdir(parents=True)
        card_q = fake_pipeline / "data" / "card-queue"
        curate_q = fake_pipeline / "data" / "curate-queue"
        card_q.mkdir(parents=True)
        curate_q.mkdir(parents=True)
        (card_q / "job1.json").write_text("[]", encoding="utf-8")

        for name in ("import-card-queue.sh", "lock-lib.sh", "alert-lib.sh"):
            target = fake_pipeline / "bin" / name
            target.write_text((ROOT / "bin" / name).read_text(encoding="utf-8"), encoding="utf-8")
            target.chmod(0o755)

        mode_file = self.root / "cli_mode"
        mode_file.write_text("degraded\n", encoding="utf-8")
        fake_cli = fake_pipeline / "bin" / "cli.py"
        fake_cli.write_text(
            "#!/usr/bin/env python3\n"
            f"from pathlib import Path\n"
            f"mode = Path({str(mode_file)!r}).read_text().strip()\n"
            "print('imported job1 [den] (1 cards)')\n"
            "if mode == 'degraded':\n"
            "    print(\"rebuilt index: {'status': 'rebuilt', 'resolve': {'status': 'resolve_failed', 'error': 'API request failed with HTTP 402: Insufficient Balance'}}\")\n",
            encoding="utf-8",
        )
        fake_cli.chmod(0o755)

        env = self._env(
            PIPELINE=str(fake_pipeline),
            CARD_QUEUE_DB=str(fake_pipeline / "data" / "fragments.db"),
            CARD_QUEUE_DIR=str(card_q),
            CURATE_QUEUE_DIR=str(curate_q),
        )
        res1 = subprocess.run([str(fake_pipeline / "bin" / "import-card-queue.sh")], env=env, capture_output=True, text=True, check=False)
        self.assertEqual(res1.returncode, 0, msg=res1.stderr)
        lines1 = self.alert_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines1), 1)
        self.assertIn("HTTP 402", lines1[0])

        # Duplicate degraded run within cooldown is suppressed
        res2 = subprocess.run([str(fake_pipeline / "bin" / "import-card-queue.sh")], env=env, capture_output=True, text=True, check=False)
        self.assertEqual(res2.returncode, 0, msg=res2.stderr)
        self.assertEqual(len(self.alert_log.read_text(encoding="utf-8").splitlines()), 1)

        # Clean import clears state, so next degraded run alerts again
        mode_file.write_text("clean\n", encoding="utf-8")
        subprocess.run([str(fake_pipeline / "bin" / "import-card-queue.sh")], env=env, capture_output=True, text=True, check=False)
        mode_file.write_text("degraded\n", encoding="utf-8")
        subprocess.run([str(fake_pipeline / "bin" / "import-card-queue.sh")], env=env, capture_output=True, text=True, check=False)
        self.assertEqual(len(self.alert_log.read_text(encoding="utf-8").splitlines()), 2)

    def test_drive_sync_debounces_transient_failures_and_alerts_immediately_on_config_error(self) -> None:
        fake_pipeline = self.root / "fake-drive-pipeline"
        (fake_pipeline / "bin").mkdir(parents=True)
        (fake_pipeline / "data").mkdir(parents=True)

        for name in ("sync-queue-drive.sh", "lock-lib.sh", "alert-lib.sh"):
            target = fake_pipeline / "bin" / name
            target.write_text((ROOT / "bin" / name).read_text(encoding="utf-8"), encoding="utf-8")
            target.chmod(0o755)

        mode_file = self.root / "drive_mode"
        fake_py = fake_pipeline / "bin" / "sync-queue-drive.py"
        fake_py.write_text(
            "#!/usr/bin/env python3\n"
            "import sys\n"
            "from pathlib import Path\n"
            f"mode = Path({str(mode_file)!r}).read_text(encoding='utf-8').strip()\n"
            "if mode == 'ok':\n"
            "    print('[drive-sync] 2026-12-05 10:00:00 pulled=0 pushed=1 deleted=0')\n"
            "    sys.exit(0)\n"
            "if mode == 'err1':\n"
            "    print('[drive-sync] ERROR: rclone lsjson gdrive:neroli-queue failed: Error 401', file=sys.stderr)\n"
            "    sys.exit(1)\n"
            "if mode == 'err2':\n"
            "    print('[drive-sync] ERROR: remote gdrive: not configured', file=sys.stderr)\n"
            "    sys.exit(2)\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )

        script = str(fake_pipeline / "bin" / "sync-queue-drive.sh")
        env = self._env(PIPELINE=str(fake_pipeline))
        failcount_file = self.state_dir / "drive-sync.failcount"

        # 1. First transient failure (rc=1): suppressed, failcount=1
        mode_file.write_text("err1\n", encoding="utf-8")
        res1 = subprocess.run([script], env=env, capture_output=True, text=True, check=False)
        self.assertEqual(res1.returncode, 1)
        self.assertIn("1/2", res1.stdout)
        self.assertFalse(self.alert_log.exists())
        self.assertEqual(failcount_file.read_text(encoding="utf-8").strip(), "1")

        # 2. Recovery (rc=0): clears failcount
        mode_file.write_text("ok\n", encoding="utf-8")
        res_ok = subprocess.run([script], env=env, capture_output=True, text=True, check=False)
        self.assertEqual(res_ok.returncode, 0, msg=res_ok.stdout)
        self.assertFalse(failcount_file.exists())

        # 3. Single transient failure again: reset back to 1/2, no alert
        mode_file.write_text("err1\n", encoding="utf-8")
        res2 = subprocess.run([script], env=env, capture_output=True, text=True, check=False)
        self.assertEqual(res2.returncode, 1)
        self.assertIn("1/2", res2.stdout)
        self.assertFalse(self.alert_log.exists())

        # 4. Second consecutive transient failure: triggers alert
        res3 = subprocess.run([script], env=env, capture_output=True, text=True, check=False)
        self.assertEqual(res3.returncode, 1)
        lines = self.alert_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn("连续失败 2 次", lines[0])

        # 5. Third consecutive similar failure: suppressed by cooldown
        res4 = subprocess.run([script], env=env, capture_output=True, text=True, check=False)
        self.assertEqual(res4.returncode, 1)
        self.assertEqual(len(self.alert_log.read_text(encoding="utf-8").splitlines()), 1)

        # 6. Recovery then rc=2 config error: alerts immediately without waiting for 2 failures
        mode_file.write_text("ok\n", encoding="utf-8")
        subprocess.run([script], env=env, capture_output=True, text=True, check=False)
        mode_file.write_text("err2\n", encoding="utf-8")
        res_cfg = subprocess.run([script], env=env, capture_output=True, text=True, check=False)
        self.assertEqual(res_cfg.returncode, 2)
        lines_final = self.alert_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines_final), 2)
        self.assertIn("not configured", lines_final[1])

    def test_curator_feedback_alerts_under_bash_and_zsh_without_cooldown_suppression(self) -> None:
        for shell in ("bash", "zsh"):
            self.alert_log.unlink(missing_ok=True)
            state_dir = self.root / f"fb-state-{shell}"
            script = (
                f'set -euo pipefail; '
                f'PIPELINE="{ROOT}"; '
                f'source "{ALERT_LIB}"; '
                f'neroli_check_curator_feedback "curate den: digest 900字 [submit]"; '
                f'neroli_check_curator_feedback "$(printf "curate den: digest 900字 [submit] [+feedback 42字]\\ncurate greenhouse: digest 800字 [submit] [+feedback 18字]\\ncurate den: digest 900字 [submit] [+feedback 42字]")"; '
                f'neroli_check_curator_feedback "imported 2026-12-08-den [den] (900字) [+feedback 42字]"; '
                f'neroli_check_curator_feedback "imported 2026-12-08-den [den] (900字) [+feedback 42字]"'
            )
            res = subprocess.run(
                [shell, "-c", script],
                env=self._env(NEROLI_ALERT_STATE_DIR=str(state_dir)),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=f"{shell} stderr={res.stderr}")
            lines = self.alert_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(
                lines,
                [
                    "收到新的 curator 反馈（den, greenhouse），详见 reports/curator-feedback.md",
                    "收到新的 curator 反馈（den），详见 reports/curator-feedback.md",
                    "收到新的 curator 反馈（den），详见 reports/curator-feedback.md",
                ],
                msg=f"unexpected feedback alerts for {shell}: {lines}",
            )

    def test_import_card_queue_alerts_on_curate_feedback_even_with_partial_failure(self) -> None:
        fake_pipeline = self.root / "fake-queue-pipeline"
        (fake_pipeline / "bin").mkdir(parents=True)
        (fake_pipeline / "data" / "curate-queue").mkdir(parents=True)
        (fake_pipeline / "data" / "card-queue").mkdir(parents=True)
        (fake_pipeline / "data" / "last24-queue").mkdir(parents=True)

        for name in ("import-card-queue.sh", "lock-lib.sh", "alert-lib.sh"):
            target = fake_pipeline / "bin" / name
            target.write_text((ROOT / "bin" / name).read_text(encoding="utf-8"), encoding="utf-8")
            target.chmod(0o755)

        fake_cli = fake_pipeline / "bin" / "cli.py"
        fake_cli.write_text(
            "#!/usr/bin/env python3\n"
            "import sys\n"
            "print('imported 2026-12-08-den [den] (900字) [+feedback 42字]')\n"
            "print('FAILED 2026-12-08-loft: bad json')\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        fake_cli.chmod(0o755)

        (fake_pipeline / "data" / "curate-queue" / "2026-12-08-den.json").write_text(
            "{}\n", encoding="utf-8"
        )

        res = subprocess.run(
            [str(fake_pipeline / "bin" / "import-card-queue.sh")],
            env=self._env(PIPELINE=str(fake_pipeline)),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 1)
        lines = self.alert_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn("收到新的 curator 反馈（den）", lines[0])
        self.assertIn("队列收摘要失败", lines[1])


if __name__ == "__main__":
    unittest.main()
