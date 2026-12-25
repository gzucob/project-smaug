"""Manage the local CLI worker independently of read API requests."""

import asyncio
import hashlib
import logging
import os
import sys
from pathlib import Path

from smaug.shared.config import get_settings

logger = logging.getLogger(__name__)
INITIAL_SYNC_FILE = "initial-sync-pending"
SEED_FILE = "initial-mongo-snapshot.json"


def mark_initial_sync(workspace: Path, *, allow_missing_seed: bool = False) -> None:
    """Persist the paired seed identity before recording its baseline."""
    seed = workspace / SEED_FILE
    if seed.exists():
        digest = hashlib.sha256(seed.read_bytes()).hexdigest()
    elif allow_missing_seed:
        digest = "rebuild"
    else:
        raise FileNotFoundError(seed)
    marker = workspace / INITIAL_SYNC_FILE
    if marker.exists():
        if marker.read_text(encoding="utf-8") != digest:
            raise ValueError("Initial sync seed changed while publication is pending")
        return
    temporary = marker.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        stream.write(digest)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(marker)
    if os.name != "nt":
        directory = os.open(workspace, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def initial_sync_pending(workspace: Path) -> bool:
    """Check a pending marker against the currently installed seed."""
    if not (workspace / INITIAL_SYNC_FILE).exists():
        return False
    mark_initial_sync(workspace, allow_missing_seed=True)
    return True


def retry_delay(interval: int, failures: int) -> int:
    return min(interval, (30, 60, 120, 240, 300)[min(failures, 4)])


async def supervise_price_worker(interval_seconds: int) -> None:
    """Run the background CLI periodically and reap it on shutdown."""
    # Give the local application a head start on the first health and page reads.
    await asyncio.sleep(10)
    failures = 0
    while True:
        process: asyncio.subprocess.Process | None = None
        result = 1
        try:
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "smaug.entrypoints.cli",
                "sync-updates",
                env={
                    **os.environ,
                    "SMAUG_INITIAL_RETRY_SECONDS": str(
                        retry_delay(interval_seconds, failures)
                    ),
                },
            )
            result = await process.wait()
            if result:
                logger.warning("Update CLI exited with status %d; will retry", result)
        except asyncio.CancelledError:
            if process is not None and process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=10)
                except TimeoutError:
                    process.kill()
                    await process.wait()
            raise
        except Exception:
            logger.exception("Could not run automatic update CLI")
        settings = get_settings()
        pending = (
            settings.runtime_context == "installation"
            and (Path(settings.source_artifact_dir) / INITIAL_SYNC_FILE).exists()
        )
        failures = failures + 1 if result and pending else 0
        delay = (
            retry_delay(interval_seconds, failures - 1)
            if failures
            else interval_seconds
        )
        await asyncio.sleep(delay)
