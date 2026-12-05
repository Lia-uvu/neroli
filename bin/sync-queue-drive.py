#!/usr/bin/env python3
"""Thin rclone-based Google Drive sync bridge for Neroli file queues."""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass, field
import datetime as dt
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Callable, Mapping, Sequence

DEFAULT_QUEUES: tuple[str, ...] = ("card-queue", "curate-queue", "last24-queue")
DEFAULT_REMOTE = "gdrive:neroli-queue"
DEFAULT_RCLONE_BIN = "/opt/homebrew/bin/rclone"
GOOGLE_DOC_MIME = "application/vnd.google-apps.document"


@dataclass(frozen=True)
class LocalJob:
    key: str
    rel_dir: str
    job_id: str
    meta_path: Path
    prompt_path: Path
    result_path: Path
    has_prompt: bool
    has_result: bool
    prompt_mtime: float | None
    prompt_size: int | None


@dataclass
class SyncSummary:
    exit_code: int = 0
    pulled: int = 0
    pushed: int = 0
    deleted: int = 0
    stale_deleted: int = 0
    orphans_deleted: int = 0
    deduped: bool = False
    import_ran: bool = False
    import_rc: int = 0
    errors: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def has_activity(self) -> bool:
        return bool(
            self.pulled
            or self.pushed
            or self.deleted
            or self.stale_deleted
            or self.orphans_deleted
            or self.deduped
            or self.import_ran
            or self.errors
            or self.exit_code != 0
        )


@dataclass
class CmdResult:
    returncode: int
    stdout: bytes = b""
    stderr: bytes = b""

    @property
    def stdout_text(self) -> str:
        return self.stdout.decode("utf-8", errors="replace")

    @property
    def stderr_text(self) -> str:
        return self.stderr.decode("utf-8", errors="replace")


Runner = Callable[[Sequence[str], Mapping[str, str], Path | None], CmdResult]


def _default_runner(
    args: Sequence[str],
    env: Mapping[str, str],
    cwd: Path | None = None,
) -> CmdResult:
    proc = subprocess.run(
        list(args),
        env=dict(env),
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        check=False,
    )
    return CmdResult(returncode=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)


def load_dotenv(
    env_path: Path,
    *,
    existing_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Read KEY=VALUE pairs from .env without overwriting keys already set."""
    if not env_path.is_file():
        return {}
    protected = os.environ if existing_env is None else existing_env
    loaded: dict[str, str] = {}
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if not key or key in protected:
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
        loaded[key] = val
    return loaded


def parse_scutil_proxy(output: str) -> dict[str, str]:
    """Parse macOS `scutil --proxy` output into HTTP/HTTPS/SOCKS proxy env vars."""
    values: dict[str, str] = {}
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        key = key.strip()
        val = val.strip()
        if key and val and not val.startswith("<array>") and not val.startswith("<dictionary>"):
            values[key] = val

    proxies: dict[str, str] = {}
    if values.get("HTTPSEnable") == "1" and values.get("HTTPSProxy") and values.get("HTTPSPort"):
        url = f"http://{values['HTTPSProxy']}:{values['HTTPSPort']}"
        proxies["HTTPS_PROXY"] = url
        proxies["https_proxy"] = url
    if values.get("HTTPEnable") == "1" and values.get("HTTPProxy") and values.get("HTTPPort"):
        url = f"http://{values['HTTPProxy']}:{values['HTTPPort']}"
        proxies["HTTP_PROXY"] = url
        proxies["http_proxy"] = url
    if not proxies and values.get("SOCKSEnable") == "1" and values.get("SOCKSProxy") and values.get("SOCKSPort"):
        url = f"socks5://{values['SOCKSProxy']}:{values['SOCKSPort']}"
        for k in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
            proxies[k] = url
    return proxies


def _default_scutil_runner() -> str:
    proc = subprocess.run(
        ["scutil", "--proxy"],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.stdout if proc.returncode == 0 else ""


def build_rclone_env(
    base_env: Mapping[str, str],
    *,
    platform: str = sys.platform,
    scutil_runner: Callable[[], str] = _default_scutil_runner,
) -> dict[str, str]:
    """Build subprocess env for rclone, injecting proxy config when running under launchd."""
    env = dict(base_env)
    override = (env.get("NEROLI_DRIVE_PROXY") or "").strip()
    if override:
        if override.lower() in ("none", "direct", "off"):
            return env
        for key in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"):
            env[key] = override
        return env

    if any(env.get(k) for k in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")):
        return env

    if platform == "darwin":
        try:
            detected = parse_scutil_proxy(scutil_runner())
        except OSError:
            detected = {}
        env.update(detected)
    return env


def _parse_rfc3339(value: str | None) -> float | None:
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.timestamp()


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def _join_remote(remote: str, rel_path: str) -> str:
    cleaned_rel = rel_path.lstrip("/")
    if remote.endswith(":"):
        return f"{remote}{cleaned_rel}"
    return f"{remote.rstrip('/')}/{cleaned_rel}"


def _remote_prefix(remote: str) -> str:
    if ":" not in remote:
        return ""
    return remote.split(":", 1)[0] + ":"


def scan_local_queues(
    data_dir: Path,
    queue_names: Sequence[str] = DEFAULT_QUEUES,
) -> dict[str, LocalJob]:
    """Scan data/<queue_name> (up to depth 2) for *.meta.json queue jobs."""
    jobs: dict[str, LocalJob] = {}
    for qname in queue_names:
        qroot = data_dir / qname
        if not qroot.is_dir():
            continue
        search_dirs = [qroot]
        for child in sorted(qroot.iterdir()):
            if child.is_dir() and not child.name.startswith("."):
                search_dirs.append(child)
        for directory in search_dirs:
            for meta_path in sorted(directory.glob("*.meta.json")):
                if meta_path.name.startswith("."):
                    continue
                job_id = meta_path.name[: -len(".meta.json")]
                rel_dir = directory.relative_to(data_dir).as_posix()
                prompt_path = directory / f"{job_id}.prompt.md"
                result_path = directory / f"{job_id}.json"
                has_prompt = prompt_path.is_file()
                has_result = result_path.is_file()
                prompt_mtime: float | None = None
                prompt_size: int | None = None
                if has_prompt:
                    st = prompt_path.stat()
                    prompt_mtime = st.st_mtime
                    prompt_size = st.st_size
                key = f"{rel_dir}/{job_id}"
                jobs[key] = LocalJob(
                    key=key,
                    rel_dir=rel_dir,
                    job_id=job_id,
                    meta_path=meta_path,
                    prompt_path=prompt_path,
                    result_path=result_path,
                    has_prompt=has_prompt,
                    has_result=has_result,
                    prompt_mtime=prompt_mtime,
                    prompt_size=prompt_size,
                )
    return jobs


def _has_completed_local_json(
    data_dir: Path,
    queue_names: Sequence[str] = DEFAULT_QUEUES,
) -> bool:
    for qname in queue_names:
        qroot = data_dir / qname
        if not qroot.is_dir():
            continue
        search_dirs = [qroot]
        for child in qroot.iterdir():
            if child.is_dir() and not child.name.startswith("."):
                search_dirs.append(child)
        for directory in search_dirs:
            for item in directory.glob("*.json"):
                if item.name.startswith(".") or item.name.endswith(".meta.json"):
                    continue
                if item.is_file():
                    return True
    return False


def match_remote_result(
    rel_dir: str,
    job_id: str,
    remote_files: Sequence[Mapping[str, object]],
) -> list[dict[str, object]]:
    """Return matching remote result entries in rel_dir sorted by priority, non-empty, newest."""
    matches: list[tuple[int, int, float, dict[str, object]]] = []
    for raw_entry in remote_files:
        path = str(raw_entry.get("Path") or "")
        if not path or "/" not in path:
            parent_dir = ""
            name = path
        else:
            parent_dir, name = path.rsplit("/", 1)
        if parent_dir != rel_dir:
            continue
        if name.endswith(".meta.json") or name.endswith(".prompt.md"):
            continue
        mime = str(raw_entry.get("MimeType") or "")
        if name == f"{job_id}.json":
            prio = 0
        elif name == f"{job_id}.json.txt":
            prio = 1
        elif name == f"{job_id}.txt":
            prio = 2
        elif name == job_id and mime == GOOGLE_DOC_MIME:
            prio = 3
        else:
            continue
        size_val = raw_entry.get("Size")
        size = int(size_val) if isinstance(size_val, (int, float)) else -1
        empty_rank = 1 if size == 0 else 0
        mtime = _parse_rfc3339(str(raw_entry.get("ModTime") or "")) or 0.0
        matches.append((prio, empty_rank, -mtime, dict(raw_entry)))
    matches.sort(key=lambda item: (item[0], item[1], item[2]))
    return [item[3] for item in matches]


def _resolve_rclone_bin(rclone_bin: str) -> str | None:
    candidate = Path(rclone_bin)
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    return shutil.which(rclone_bin)


def _is_dir_not_found(res: CmdResult) -> bool:
    if res.returncode == 3:
        return True
    err = res.stderr_text.lower()
    return "directory not found" in err


def _is_transient_auth_401(res: CmdResult) -> bool:
    err = res.stderr_text.lower()
    return (
        "error 401" in err
        or "invalid credentials" in err
        or "autherror" in err
    )


def _list_remote_files(
    rclone_exe: str,
    remote: str,
    env: Mapping[str, str],
    runner: Runner,
    *,
    dry_run: bool,
) -> tuple[list[dict[str, object]], str | None]:
    cmd = [rclone_exe, "lsjson", "-R", "--files-only", remote]
    res = runner(cmd, env, None)
    if res.returncode != 0 and _is_transient_auth_401(res):
        # Retry once with a fresh rclone process in case DarkWake froze an old access_token.
        res = runner(cmd, env, None)
    if res.returncode != 0:
        if _is_dir_not_found(res):
            if not dry_run:
                mk = runner([rclone_exe, "mkdir", remote], env, None)
                if mk.returncode != 0:
                    return [], f"rclone mkdir {remote} failed: {mk.stderr_text.strip() or mk.returncode}"
            return [], None
        return [], f"rclone lsjson {remote} failed: {res.stderr_text.strip() or res.returncode}"

    try:
        parsed = json.loads(res.stdout_text or "[]")
    except ValueError as exc:
        return [], f"invalid rclone lsjson output: {exc}"
    if not isinstance(parsed, list):
        return [], "rclone lsjson output is not a JSON list"
    return [dict(item) for item in parsed if isinstance(item, dict)], None


def _delete_remote_file(
    rclone_exe: str,
    remote: str,
    rel_path: str,
    env: Mapping[str, str],
    runner: Runner,
    *,
    dry_run: bool,
) -> str | None:
    if dry_run:
        return None
    target = _join_remote(remote, rel_path)
    res = runner([rclone_exe, "deletefile", target], env, None)
    if res.returncode != 0:
        return f"rclone deletefile {target} failed: {res.stderr_text.strip() or res.returncode}"
    return None


def sync_once(
    *,
    pipeline_dir: Path,
    remote: str = DEFAULT_REMOTE,
    rclone_bin: str = DEFAULT_RCLONE_BIN,
    import_cmd: Sequence[str] | None = None,
    no_import: bool = False,
    queues: Sequence[str] = DEFAULT_QUEUES,
    stale_grace_seconds: float = 60.0,
    dry_run: bool = False,
    check_only: bool = False,
    env: Mapping[str, str] | None = None,
    runner: Runner | None = None,
) -> SyncSummary:
    """Run one bidirectional queue sync cycle between local Neroli queues and Drive."""
    summary = SyncSummary()
    active_runner = runner or _default_runner
    base_env = dict(os.environ if env is None else env)
    if env is None:
        base_env.update(load_dotenv(pipeline_dir / ".env", existing_env=base_env))
    rclone_env = build_rclone_env(base_env)

    rclone_exe = rclone_bin if runner is not None else _resolve_rclone_bin(rclone_bin)
    if not rclone_exe:
        summary.exit_code = 2
        summary.errors.append(f"rclone binary not found: {rclone_bin}")
        return summary

    remote_prefix = _remote_prefix(remote)
    if not remote_prefix:
        summary.exit_code = 2
        summary.errors.append(f"invalid rclone remote (missing ':'): {remote!r}")
        return summary

    lr = active_runner([rclone_exe, "listremotes"], rclone_env, None)
    if lr.returncode != 0:
        summary.exit_code = 2
        summary.errors.append(f"rclone listremotes failed: {lr.stderr_text.strip() or lr.returncode}")
        return summary

    configured_remotes = {line.strip() for line in lr.stdout_text.splitlines() if line.strip()}
    if remote_prefix not in configured_remotes:
        summary.exit_code = 2
        summary.errors.append(
            f"remote {remote_prefix!r} is not configured in rclone (found: {sorted(configured_remotes) or 'none'})"
        )
        return summary

    remote_files, list_err = _list_remote_files(
        rclone_exe,
        remote,
        rclone_env,
        active_runner,
        dry_run=dry_run or check_only,
    )
    if list_err is not None:
        summary.exit_code = 1
        summary.errors.append(list_err)
        return summary

    if check_only:
        summary.notes.append(
            f"remote {remote} reachable ({len(remote_files)} files currently in queue)"
        )
        return summary

    # Dedupe if Google Drive holds duplicate paths.
    path_counts = Counter(str(item.get("Path") or "") for item in remote_files if item.get("Path"))
    if any(count > 1 for count in path_counts.values()):
        if not dry_run:
            ded = active_runner(
                [rclone_exe, "dedupe", "--dedupe-mode", "newest", remote],
                rclone_env,
                None,
            )
            if ded.returncode != 0:
                summary.errors.append(
                    f"rclone dedupe failed: {ded.stderr_text.strip() or ded.returncode}"
                )
            else:
                summary.deduped = True
                remote_files, relist_err = _list_remote_files(
                    rclone_exe, remote, rclone_env, active_runner, dry_run=dry_run
                )
                if relist_err is not None:
                    summary.exit_code = 1
                    summary.errors.append(relist_err)
                    return summary
        else:
            summary.deduped = True

    data_dir = pipeline_dir / "data"
    local_jobs = scan_local_queues(data_dir, queues)
    remote_paths_set = {str(item.get("Path") or "") for item in remote_files if item.get("Path")}
    deleted_remote_paths: set[str] = set()

    # Step D: Pull completed results from Drive.
    for key in sorted(local_jobs):
        job = local_jobs[key]
        if job.has_result:
            continue
        candidates = match_remote_result(job.rel_dir, job.job_id, remote_files)
        if not candidates:
            continue

        cand_mtimes = [
            t for t in (_parse_rfc3339(str(c.get("ModTime") or "")) for c in candidates) if t is not None
        ]
        newest_mtime = max(cand_mtimes) if cand_mtimes else None
        if (
            job.has_prompt
            and job.prompt_mtime is not None
            and newest_mtime is not None
            and newest_mtime < job.prompt_mtime - stale_grace_seconds
        ):
            for cand in candidates:
                cpath = str(cand.get("Path") or "")
                if not cpath or cpath in deleted_remote_paths:
                    continue
                err = _delete_remote_file(
                    rclone_exe, remote, cpath, rclone_env, active_runner, dry_run=dry_run
                )
                if err:
                    summary.errors.append(err)
                else:
                    deleted_remote_paths.add(cpath)
                    summary.deleted += 1
                    summary.stale_deleted += 1
            continue

        pulled_ok = False
        for cand in candidates:
            cpath = str(cand.get("Path") or "")
            if not cpath:
                continue
            target = _join_remote(remote, cpath)
            cat_cmd = [rclone_exe, "cat"]
            if str(cand.get("MimeType") or "") == GOOGLE_DOC_MIME:
                cat_cmd.extend(["--drive-export-formats", "txt"])
            cat_cmd.append(target)

            cat_res = active_runner(cat_cmd, rclone_env, None)
            if cat_res.returncode != 0:
                summary.errors.append(
                    f"rclone cat {target} failed: {cat_res.stderr_text.strip() or cat_res.returncode}"
                )
                continue

            text = cat_res.stdout.decode("utf-8", errors="replace").lstrip("\ufeff")
            if not text.strip():
                continue

            if not dry_run:
                _atomic_write_text(job.result_path, text if text.endswith("\n") else text + "\n")
            summary.pulled += 1
            pulled_ok = True
            break

        if pulled_ok:
            for cand in candidates:
                cpath = str(cand.get("Path") or "")
                if not cpath or cpath in deleted_remote_paths:
                    continue
                err = _delete_remote_file(
                    rclone_exe, remote, cpath, rclone_env, active_runner, dry_run=dry_run
                )
                if err:
                    summary.errors.append(err)
                else:
                    deleted_remote_paths.add(cpath)
                    summary.deleted += 1

            prompt_rel = f"{job.rel_dir}/{job.job_id}.prompt.md"
            if prompt_rel in remote_paths_set and prompt_rel not in deleted_remote_paths:
                err = _delete_remote_file(
                    rclone_exe, remote, prompt_rel, rclone_env, active_runner, dry_run=dry_run
                )
                if err:
                    summary.errors.append(err)
                else:
                    deleted_remote_paths.add(prompt_rel)
                    summary.deleted += 1

    # Step E: Trigger local importer immediately when completed local *.json exists.
    if not no_import and not dry_run and _has_completed_local_json(data_dir, queues):
        cmd = (
            list(import_cmd)
            if import_cmd is not None
            else [str(pipeline_dir / "bin" / "import-card-queue.sh")]
        )
        imp_res = active_runner(cmd, rclone_env, pipeline_dir)
        summary.import_ran = True
        summary.import_rc = imp_res.returncode
        if imp_res.returncode != 0:
            detail = imp_res.stderr_text.strip() or imp_res.stdout_text.strip() or str(imp_res.returncode)
            summary.errors.append(f"importer failed (rc={imp_res.returncode}): {detail.splitlines()[-1]}")

    # Step F: Re-scan local queues, push missing/updated prompts, delete remote orphans.
    local_jobs = scan_local_queues(data_dir, queues)
    desired_prompts: dict[str, LocalJob] = {}
    for job in local_jobs.values():
        if job.has_prompt and not job.has_result:
            desired_prompts[f"{job.rel_dir}/{job.job_id}.prompt.md"] = job

    remote_by_path: dict[str, dict[str, object]] = {}
    for rf in remote_files:
        rpath = str(rf.get("Path") or "")
        if rpath and rpath not in deleted_remote_paths:
            remote_by_path[rpath] = rf

    for rel_prompt_path in sorted(desired_prompts):
        job = desired_prompts[rel_prompt_path]
        remote_entry = remote_by_path.get(rel_prompt_path)
        need_upload = False
        if remote_entry is None:
            need_upload = True
        else:
            rsize = remote_entry.get("Size")
            rsize_int = int(rsize) if isinstance(rsize, (int, float)) else -1
            rmtime = _parse_rfc3339(str(remote_entry.get("ModTime") or ""))
            if job.prompt_size is not None and rsize_int != job.prompt_size:
                need_upload = True
            elif rmtime is not None and job.prompt_mtime is not None and job.prompt_mtime > rmtime + 2.0:
                need_upload = True

        if need_upload:
            if not dry_run:
                target = _join_remote(remote, rel_prompt_path)
                cp_res = active_runner(
                    [rclone_exe, "copyto", str(job.prompt_path), target],
                    rclone_env,
                    None,
                )
                if cp_res.returncode != 0:
                    summary.errors.append(
                        f"rclone copyto {rel_prompt_path} failed: {cp_res.stderr_text.strip() or cp_res.returncode}"
                    )
                    continue
            summary.pushed += 1

    known_prefixes = tuple(f"{q}/" for q in queues)
    for rf in remote_files:
        rpath = str(rf.get("Path") or "")
        if not rpath or rpath in deleted_remote_paths:
            continue
        if not any(rpath.startswith(prefix) for prefix in known_prefixes):
            continue
        if rpath in desired_prompts:
            continue
        err = _delete_remote_file(
            rclone_exe, remote, rpath, rclone_env, active_runner, dry_run=dry_run
        )
        if err:
            summary.errors.append(err)
        else:
            deleted_remote_paths.add(rpath)
            summary.deleted += 1
            summary.orphans_deleted += 1

    if summary.errors or summary.import_rc != 0:
        summary.exit_code = 1
    return summary


def _format_summary(summary: SyncSummary, *, dry_run: bool = False) -> str:
    stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    prefix = "[drive-sync dry-run]" if dry_run else "[drive-sync]"
    lines: list[str] = []
    if summary.notes:
        for note in summary.notes:
            lines.append(f"{prefix} {stamp} {note}")
    elif summary.has_activity():
        parts = [
            f"pulled={summary.pulled}",
            f"pushed={summary.pushed}",
            f"deleted={summary.deleted}",
        ]
        if summary.stale_deleted:
            parts.append(f"stale_deleted={summary.stale_deleted}")
        if summary.orphans_deleted:
            parts.append(f"orphans_deleted={summary.orphans_deleted}")
        if summary.deduped:
            parts.append("deduped=1")
        if summary.import_ran:
            parts.append(f"import_rc={summary.import_rc}")
        lines.append(f"{prefix} {stamp} " + " ".join(parts))
    for err in summary.errors:
        lines.append(f"{prefix} ERROR: {err}")
    return "\n".join(lines)


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    default_pipeline = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description="Sync Neroli queues with Google Drive via rclone.")
    parser.add_argument("--pipeline-dir", type=Path, default=default_pipeline)
    parser.add_argument("--remote", default=None)
    parser.add_argument("--rclone-bin", default=None)
    parser.add_argument("--import-cmd", nargs="+", default=None)
    parser.add_argument("--no-import", action="store_true")
    parser.add_argument("--queues", nargs="+", default=list(DEFAULT_QUEUES))
    parser.add_argument("--stale-grace-seconds", type=float, default=60.0)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--check", action="store_true")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    pipeline_dir = args.pipeline_dir.resolve()
    env_with_dotenv = dict(os.environ)
    env_with_dotenv.update(load_dotenv(pipeline_dir / ".env", existing_env=env_with_dotenv))

    remote = args.remote or env_with_dotenv.get("NEROLI_DRIVE_REMOTE") or DEFAULT_REMOTE
    rclone_bin = args.rclone_bin or env_with_dotenv.get("NEROLI_RCLONE_BIN") or DEFAULT_RCLONE_BIN

    summary = sync_once(
        pipeline_dir=pipeline_dir,
        remote=remote,
        rclone_bin=rclone_bin,
        import_cmd=args.import_cmd,
        no_import=args.no_import,
        queues=tuple(args.queues),
        stale_grace_seconds=args.stale_grace_seconds,
        dry_run=args.dry_run,
        check_only=args.check,
        env=env_with_dotenv,
    )
    rendered = _format_summary(summary, dry_run=args.dry_run)
    if rendered:
        stream = sys.stderr if summary.exit_code != 0 else sys.stdout
        print(rendered, file=stream)
    return summary.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
