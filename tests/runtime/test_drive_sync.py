"""Tests for bin/sync-queue-drive.py using an in-memory fake rclone runner."""
from __future__ import annotations

from dataclasses import dataclass
import datetime as dt
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SYNC_SCRIPT = ROOT / "bin" / "sync-queue-drive.py"

_SPEC = importlib.util.spec_from_file_location("sync_queue_drive", SYNC_SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
sync_drive = importlib.util.module_from_spec(_SPEC)
sys.modules["sync_queue_drive"] = sync_drive
_SPEC.loader.exec_module(sync_drive)


@dataclass
class FakeRemoteFile:
    path: str
    content: bytes
    mod_time: str = "2026-12-04T15:00:00Z"
    mime_type: str = "application/json"
    size_override: int | None = None

    def to_lsjson(self) -> dict[str, object]:
        name = self.path.rsplit("/", 1)[-1]
        size = self.size_override if self.size_override is not None else len(self.content)
        return {
            "Path": self.path,
            "Name": name,
            "Size": size,
            "MimeType": self.mime_type,
            "ModTime": self.mod_time,
            "IsDir": False,
        }


class FakeRcloneHarness:
    def __init__(
        self,
        *,
        remotes: list[str] | None = None,
        remote_dir_exists: bool = True,
        on_import: object | None = None,
        import_rc: int = 0,
        lsjson_errors: list[sync_drive.CmdResult] | None = None,
    ) -> None:
        self.remotes = ["gdrive:"] if remotes is None else remotes
        self.remote_dir_exists = remote_dir_exists
        self.files: list[FakeRemoteFile] = []
        self.commands: list[list[str]] = []
        self.on_import = on_import
        self.import_rc = import_rc
        self.lsjson_errors = list(lsjson_errors or [])

    def add_remote_file(
        self,
        rel_path: str,
        content: bytes | str,
        *,
        mod_time: str = "2026-12-04T15:00:00Z",
        mime_type: str = "application/json",
        size_override: int | None = None,
    ) -> None:
        raw = content.encode("utf-8") if isinstance(content, str) else content
        self.files.append(
            FakeRemoteFile(
                path=rel_path,
                content=raw,
                mod_time=mod_time,
                mime_type=mime_type,
                size_override=size_override,
            )
        )

    def _strip_remote(self, remote_arg: str) -> str:
        prefix = "gdrive:neroli-queue"
        if remote_arg == prefix:
            return ""
        if remote_arg.startswith(prefix + "/"):
            return remote_arg[len(prefix) + 1 :]
        raise AssertionError(f"unexpected remote target: {remote_arg}")

    def __call__(
        self,
        args: list[str] | tuple[str, ...],
        env: dict[str, str],
        cwd: Path | None,
    ) -> sync_drive.CmdResult:
        cmd = list(args)
        self.commands.append(cmd)
        if cmd[0] == "/fake/import.sh":
            if callable(self.on_import):
                self.on_import()
            return sync_drive.CmdResult(returncode=self.import_rc, stdout=b"imported\n")

        sub = cmd[1]
        if sub == "listremotes":
            stdout = "".join(f"{r}\n" for r in self.remotes).encode("utf-8")
            return sync_drive.CmdResult(returncode=0, stdout=stdout)

        if sub == "lsjson":
            if self.lsjson_errors:
                return self.lsjson_errors.pop(0)
            if not self.remote_dir_exists:
                return sync_drive.CmdResult(returncode=3, stderr=b"directory not found\n")
            payload = json.dumps([f.to_lsjson() for f in self.files]).encode("utf-8")
            return sync_drive.CmdResult(returncode=0, stdout=payload)

        if sub == "mkdir":
            self.remote_dir_exists = True
            return sync_drive.CmdResult(returncode=0)

        if sub == "dedupe":
            by_path: dict[str, FakeRemoteFile] = {}
            for f in self.files:
                prev = by_path.get(f.path)
                if prev is None or f.mod_time >= prev.mod_time:
                    by_path[f.path] = f
            self.files = list(by_path.values())
            return sync_drive.CmdResult(returncode=0)

        if sub == "cat":
            target = cmd[-1]
            rel = self._strip_remote(target)
            matches = [f for f in self.files if f.path == rel]
            if not matches:
                return sync_drive.CmdResult(returncode=3, stderr=b"object not found\n")
            chosen = matches[-1]
            if chosen.mime_type == sync_drive.GOOGLE_DOC_MIME and "--drive-export-formats" not in cmd:
                return sync_drive.CmdResult(returncode=1, stderr=b"missing --drive-export-formats\n")
            return sync_drive.CmdResult(returncode=0, stdout=chosen.content)

        if sub == "deletefile":
            rel = self._strip_remote(cmd[-1])
            self.files = [f for f in self.files if f.path != rel]
            return sync_drive.CmdResult(returncode=0)

        if sub == "copyto":
            src = Path(cmd[2])
            rel = self._strip_remote(cmd[3])
            data = src.read_bytes()
            self.files = [f for f in self.files if f.path != rel]
            self.files.append(
                FakeRemoteFile(
                    path=rel,
                    content=data,
                    mod_time="2099-01-01T00:00:00Z",
                    mime_type="text/markdown",
                )
            )
            return sync_drive.CmdResult(returncode=0)

        raise AssertionError(f"unhandled command: {cmd}")


class DriveSyncTests(unittest.TestCase):
    def _write_job(
        self,
        qdir: Path,
        job_id: str,
        *,
        prompt_text: str = "prompt body\n",
        prompt_mtime: float | None = None,
        with_result: bool = False,
    ) -> tuple[Path, Path, Path]:
        qdir.mkdir(parents=True, exist_ok=True)
        meta = qdir / f"{job_id}.meta.json"
        prompt = qdir / f"{job_id}.prompt.md"
        result = qdir / f"{job_id}.json"
        meta.write_text(json.dumps({"job_id": job_id}) + "\n", encoding="utf-8")
        prompt.write_text(prompt_text, encoding="utf-8")
        if prompt_mtime is not None:
            os.utime(prompt, (prompt_mtime, prompt_mtime))
        if with_result:
            result.write_text('[{"headline":"done"}]', encoding="utf-8")
        return meta, prompt, result

    def test_pull_triggers_importer_and_pushes_new_last24_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = Path(tmp)
            card_dir = pipe / "data" / "card-queue" / "room-a"
            l24_dir = pipe / "data" / "last24-queue" / "room-a"
            meta, prompt, result = self._write_job(card_dir, "job-1", prompt_mtime=1_700_000_000)

            def simulate_import() -> None:
                # Importer consumes card-queue/room-a/job-1.* and exports last24-room-a.
                meta.unlink()
                prompt.unlink()
                result.unlink()
                self._write_job(l24_dir, "last24-room-a", prompt_text="new last24 prompt\n")

            fake = FakeRcloneHarness(on_import=simulate_import)
            fake.add_remote_file(
                "card-queue/room-a/job-1.prompt.md",
                "prompt body\n",
                mod_time="2026-12-04T10:00:00Z",
                mime_type="text/markdown",
            )
            fake.add_remote_file(
                "card-queue/room-a/job-1.json",
                '[{"headline": "ok"}]',
                mod_time="2026-12-04T10:05:00Z",
            )

            summary = sync_drive.sync_once(
                pipeline_dir=pipe,
                import_cmd=["/fake/import.sh"],
                runner=fake,
                env={},
            )
            self.assertEqual(summary.exit_code, 0)
            self.assertEqual(summary.pulled, 1)
            self.assertEqual(summary.deleted, 2)
            self.assertEqual(summary.pushed, 1)
            self.assertTrue(summary.import_ran)
            self.assertEqual(summary.import_rc, 0)
            remote_paths = {f.path for f in fake.files}
            self.assertEqual(remote_paths, {"last24-queue/room-a/last24-room-a.prompt.md"})

    def test_google_doc_and_txt_fallback_strip_bom(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = Path(tmp)
            qdir = pipe / "data" / "card-queue" / "room-a"
            self._write_job(qdir, "job-doc", prompt_mtime=1_700_000_000)
            self._write_job(qdir, "job-txt", prompt_mtime=1_700_000_000)

            fake = FakeRcloneHarness()
            fake.add_remote_file(
                "card-queue/room-a/job-doc",
                "\ufeff{\"digest\": \"from doc\"}",
                mod_time="2026-12-04T10:05:00Z",
                mime_type=sync_drive.GOOGLE_DOC_MIME,
                size_override=-1,
            )
            fake.add_remote_file(
                "card-queue/room-a/job-txt.json.txt",
                "\ufeff{\"summary\": \"from txt\"}",
                mod_time="2026-12-04T10:05:00Z",
                mime_type="text/plain",
            )

            summary = sync_drive.sync_once(
                pipeline_dir=pipe,
                no_import=True,
                runner=fake,
                env={},
            )
            self.assertEqual(summary.exit_code, 0)
            self.assertEqual(summary.pulled, 2)
            self.assertEqual((qdir / "job-doc.json").read_text(encoding="utf-8"), '{"digest": "from doc"}\n')
            self.assertEqual((qdir / "job-txt.json").read_text(encoding="utf-8"), '{"summary": "from txt"}\n')

    def test_never_uploads_meta_or_local_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = Path(tmp)
            qdir = pipe / "data" / "card-queue" / "room-a"
            self._write_job(qdir, "pending-job", prompt_text="pending\n")
            self._write_job(qdir, "done-job", prompt_text="done\n", with_result=True)

            fake = FakeRcloneHarness()
            summary = sync_drive.sync_once(
                pipeline_dir=pipe,
                no_import=True,
                runner=fake,
                env={},
            )
            self.assertEqual(summary.exit_code, 0)
            self.assertEqual(summary.pushed, 1)
            self.assertEqual(
                {f.path for f in fake.files},
                {"card-queue/room-a/pending-job.prompt.md"},
            )

    def test_stale_remote_result_is_deleted_without_pulling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = Path(tmp)
            qdir = pipe / "data" / "last24-queue" / "room-a"
            # Local prompt was regenerated at 2026-12-04T12:00:00Z.
            prompt_ts = dt.datetime(2026, 12, 4, 12, 0, 0, tzinfo=dt.timezone.utc).timestamp()
            self._write_job(
                qdir,
                "last24-room-a",
                prompt_text="fresh prompt\n",
                prompt_mtime=prompt_ts,
            )

            fake = FakeRcloneHarness()
            fake.add_remote_file(
                "last24-queue/room-a/last24-room-a.json",
                '{"summary": "stale"}',
                mod_time="2026-12-04T11:50:00Z",  # 10 min older than local prompt
            )

            summary = sync_drive.sync_once(
                pipeline_dir=pipe,
                no_import=True,
                stale_grace_seconds=60.0,
                runner=fake,
                env={},
            )
            self.assertEqual(summary.exit_code, 0)
            self.assertEqual(summary.pulled, 0)
            self.assertEqual(summary.stale_deleted, 1)
            self.assertEqual(summary.pushed, 1)
            self.assertFalse((qdir / "last24-room-a.json").exists())
            self.assertEqual(
                {f.path for f in fake.files},
                {"last24-queue/room-a/last24-room-a.prompt.md"},
            )

    def test_orphan_cleanup_only_deletes_inside_queue_prefixes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = Path(tmp)
            qdir = pipe / "data" / "card-queue" / "room-a"
            self._write_job(qdir, "active-job", prompt_text="active\n")

            fake = FakeRcloneHarness()
            fake.add_remote_file("card-queue/room-a/orphan.prompt.md", "old\n")
            fake.add_remote_file("curate-queue/room-a/orphan.json", "{}")
            fake.add_remote_file("notes/keep-me.txt", "untouched")

            summary = sync_drive.sync_once(
                pipeline_dir=pipe,
                no_import=True,
                runner=fake,
                env={},
            )
            self.assertEqual(summary.exit_code, 0)
            self.assertEqual(summary.orphans_deleted, 2)
            self.assertEqual(summary.pushed, 1)
            self.assertEqual(
                {f.path for f in fake.files},
                {"card-queue/room-a/active-job.prompt.md", "notes/keep-me.txt"},
            )

    def test_duplicate_drive_paths_trigger_dedupe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = Path(tmp)
            qdir = pipe / "data" / "card-queue" / "room-a"
            self._write_job(qdir, "dup-job", prompt_mtime=1_700_000_000)

            fake = FakeRcloneHarness()
            fake.add_remote_file(
                "card-queue/room-a/dup-job.json",
                '[{"headline": "old"}]',
                mod_time="2026-12-04T10:00:00Z",
            )
            fake.add_remote_file(
                "card-queue/room-a/dup-job.json",
                '[{"headline": "new"}]',
                mod_time="2026-12-04T10:05:00Z",
            )

            summary = sync_drive.sync_once(
                pipeline_dir=pipe,
                no_import=True,
                runner=fake,
                env={},
            )
            self.assertEqual(summary.exit_code, 0)
            self.assertTrue(summary.deduped)
            self.assertEqual(summary.pulled, 1)
            self.assertIn("--dedupe-mode", [arg for cmd in fake.commands for arg in cmd])
            self.assertEqual((qdir / "dup-job.json").read_text(encoding="utf-8"), '[{"headline": "new"}]\n')

    def test_scutil_proxy_and_override(self) -> None:
        scutil_out = """<dictionary> {
  HTTPEnable : 1
  HTTPPort : 7897
  HTTPProxy : 127.0.0.1
  HTTPSEnable : 1
  HTTPSPort : 7897
  HTTPSProxy : 127.0.0.1
}
"""
        parsed = sync_drive.parse_scutil_proxy(scutil_out)
        self.assertEqual(parsed["HTTPS_PROXY"], "http://127.0.0.1:7897")
        self.assertEqual(parsed["HTTP_PROXY"], "http://127.0.0.1:7897")

        auto_env = sync_drive.build_rclone_env({}, platform="darwin", scutil_runner=lambda: scutil_out)
        self.assertEqual(auto_env["HTTPS_PROXY"], "http://127.0.0.1:7897")

        override_env = sync_drive.build_rclone_env(
            {"NEROLI_DRIVE_PROXY": "http://127.0.0.1:8888"},
            platform="darwin",
            scutil_runner=lambda: scutil_out,
        )
        self.assertEqual(override_env["HTTPS_PROXY"], "http://127.0.0.1:8888")

        direct_env = sync_drive.build_rclone_env(
            {"NEROLI_DRIVE_PROXY": "none"},
            platform="darwin",
            scutil_runner=lambda: scutil_out,
        )
        self.assertNotIn("HTTPS_PROXY", direct_env)

    def test_missing_remote_returns_exit_code_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake = FakeRcloneHarness(remotes=[])
            summary = sync_drive.sync_once(
                pipeline_dir=Path(tmp),
                runner=fake,
                env={},
            )
            self.assertEqual(summary.exit_code, 2)
            self.assertTrue(summary.errors)

    def test_lsjson_retries_once_on_transient_401(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake = FakeRcloneHarness(
                lsjson_errors=[
                    sync_drive.CmdResult(
                        returncode=1,
                        stderr=b"googleapi: Error 401: Request had invalid authentication credentials. Reason: authError, Message: Invalid Credentials\n",
                    )
                ]
            )
            summary = sync_drive.sync_once(
                pipeline_dir=Path(tmp),
                check_only=True,
                runner=fake,
                env={},
            )
            self.assertEqual(summary.exit_code, 0)
            self.assertFalse(summary.errors)
            lsjson_calls = [cmd for cmd in fake.commands if len(cmd) > 1 and cmd[1] == "lsjson"]
            self.assertEqual(len(lsjson_calls), 2)

    def test_lsjson_does_not_retry_on_non_401_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake = FakeRcloneHarness(
                lsjson_errors=[
                    sync_drive.CmdResult(
                        returncode=1,
                        stderr=b"oauth2: cannot fetch token: 400 Bad Request invalid_grant\n",
                    )
                ]
            )
            summary = sync_drive.sync_once(
                pipeline_dir=Path(tmp),
                check_only=True,
                runner=fake,
                env={},
            )
            self.assertEqual(summary.exit_code, 1)
            self.assertTrue(summary.errors)
            lsjson_calls = [cmd for cmd in fake.commands if len(cmd) > 1 and cmd[1] == "lsjson"]
            self.assertEqual(len(lsjson_calls), 1)


if __name__ == "__main__":
    unittest.main()
