"""Atomic lockfiles safe across local, NFS, Lustre, and GPFS filesystems."""
from contextlib import contextmanager
from datetime import datetime, timezone
import errno
import json
import os
from pathlib import Path
import socket
import time


class LockBusyError(RuntimeError):
    """Raised when a non-blocking portable lock is already held."""


def _is_same_host_dead(lock_path):
    """Return True only when lock metadata belongs to this host and a dead PID."""
    try:
        info = json.loads(lock_path.read_text())
    except (OSError, ValueError):
        return False
    if info.get('hostname') != socket.gethostname():
        return False
    pid = info.get('pid')
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    except OSError as exc:
        return exc.errno == errno.ESRCH
    return False


def _try_acquire(lock_path):
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    try:
        fd = os.open(str(lock_path), flags, 0o644)
    except FileExistsError:
        return False
    payload = json.dumps({
        'pid': os.getpid(),
        'hostname': socket.gethostname(),
        'slurm_job_id': os.environ.get('SLURM_JOB_ID'),
        'created_utc': datetime.now(timezone.utc).isoformat(),
    }, sort_keys=True)
    try:
        os.write(fd, payload.encode('utf-8'))
    finally:
        os.close(fd)
    return True


@contextmanager
def portable_lock(lock_path, blocking=True, timeout=600.0, poll_interval=0.05, on_wait=None):
    """Acquire an atomic O_CREAT|O_EXCL lockfile.

    Yields True if the lock was acquired, or False if `on_wait()` returned True
    while waiting (allowing callers to skip redundant work).
    """
    lock_path = Path(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    acquired = False
    deadline = time.monotonic() + timeout
    delay = poll_interval
    try:
        while True:
            if _try_acquire(lock_path):
                acquired = True
                break
            if _is_same_host_dead(lock_path):
                try:
                    lock_path.unlink()
                    continue
                except FileNotFoundError:
                    continue
                except OSError:
                    pass
            if not blocking:
                holder = ''
                try:
                    holder = f' ({lock_path.read_text().strip()})'
                except OSError:
                    pass
                raise LockBusyError(f'Lock already held: {lock_path}{holder}')
            if on_wait is not None and on_wait():
                break
            if time.monotonic() >= deadline:
                raise TimeoutError(f'Timed out waiting for lock: {lock_path}')
            time.sleep(delay)
            delay = min(delay * 1.5, 0.5)
        yield acquired
    finally:
        if acquired:
            try:
                lock_path.unlink()
            except FileNotFoundError:
                pass
