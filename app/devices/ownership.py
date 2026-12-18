import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl


@contextmanager
def claim_live_p1(inhibit_file: Path) -> Iterator[None]:
    marker = inhibit_file.resolve()
    path = marker.with_name(f"{marker.name}.owner.lock")
    try:
        lock = path.open("a+b")
    except OSError as exc:
        raise RuntimeError(f"Could not open the live P1 ownership file {path}.") from exc
    with lock:
        try:
            if sys.platform == "win32":
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError(
                f"Could not acquire live P1 ownership at {path}. "
                "Check for another live backend and use one worker per P1."
            ) from exc
        # The OS releases ownership on close or process exit. Keep the file at the same path.
        yield
