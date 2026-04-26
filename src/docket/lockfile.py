"""Lock file management — prevents concurrent task execution using fcntl."""

from __future__ import annotations

import fcntl
import logging
import os
import signal
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

logger = logging.getLogger("docket")


class LockFile:
    """Manage a per-task lock file using fcntl for non-blocking locks.

    The lock file stores the PID and timestamp for debugging.  Locks are
    automatically released when the file descriptor is closed (process exit).

    Args:
        path: Path to the lock file.  Defaults to ``~/.docket/locks/<task_name>.lock``
             if only a task_name is provided.
    """

    def __init__(self, path: str | Path | None = None, *, task_name: str | None = None) -> None:
        if path is not None:
            self._path = Path(path)
        elif task_name is not None:
            self._path = Path.home() / ".docket" / "locks" / f"{task_name}.lock"
        else:
            raise ValueError("Either path or task_name must be provided")
        self._fd: Optional[int] = None
        self._locked = False

    @property
    def path(self) -> Path:
        """Return the lock file path."""
        return self._path

    def acquire(self) -> bool:
        """Try to acquire the lock non-blocking.

        Returns:
            True if the lock was acquired, False if already held by another process.
        """
        self._path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(str(self._path), os.O_RDWR | os.O_CREAT, 0o644)
        except OSError as exc:
            logger.warning("Cannot open lock file %s: %s", self._path, exc)
            return False

        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, BlockingIOError):
            os.close(fd)
            return False

        # Write PID + timestamp for debugging
        now = datetime.now(timezone.utc).isoformat()
        content = f"pid={os.getpid()}\ntimestamp={now}\n"
        try:
            os.ftruncate(fd, 0)
            os.write(fd, content.encode())
        except OSError:
            # Best-effort; lock is still held even if write fails
            pass

        self._fd = fd
        self._locked = True
        logger.debug("Lock acquired: %s", self._path)
        return True

    def release(self) -> None:
        """Release the lock and close the file descriptor."""
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
            self._locked = False
            logger.debug("Lock released: %s", self._path)

    def _read_pid(self) -> int | None:
        """Read the PID from the lock file, or None if unavailable."""
        try:
            text = self._path.read_text().strip()
            for line in text.splitlines():
                if line.startswith("pid="):
                    return int(line.split("=", 1)[1].strip())
        except (OSError, ValueError, IndexError):
            pass
        return None

    def is_locked(self) -> bool:
        """Check whether a live lock exists for this task.

        Returns True if the lock file exists *and* the PID recorded in it is
        still running.  Returns False if no lock file exists or the PID is
        stale (process no longer running).
        """
        if not self._path.exists():
            return False

        pid = self._read_pid()
        if pid is None:
            return False

        return self._pid_alive(pid)

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        """Return True if *pid* is a running process."""
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            # Process exists but we can't signal it — treat as alive.
            return True
        except OSError:
            return False
        return True

    def clean_stale(self) -> int:
        """Remove lock files whose recorded PID is no longer running.

        Returns:
            The number of stale lock files cleaned up.
        """
        locks_dir = self._path.parent
        cleaned = 0
        if not locks_dir.is_dir():
            return 0

        for lock_path in locks_dir.glob("*.lock"):
            try:
                text = lock_path.read_text().strip()
            except OSError:
                continue

            pid: int | None = None
            for line in text.splitlines():
                if line.startswith("pid="):
                    try:
                        pid = int(line.split("=", 1)[1].strip())
                    except (ValueError, IndexError):
                        pass
                    break

            if pid is not None and not self._pid_alive(pid):
                try:
                    lock_path.unlink()
                    cleaned += 1
                    logger.debug("Cleaned stale lock: %s (pid %d)", lock_path, pid)
                except OSError:
                    pass

        return cleaned

    def __enter__(self) -> "LockFile":
        if not self.acquire():
            raise RuntimeError(f"Could not acquire lock: {self._path}")
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()