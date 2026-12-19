"""Small cooperative JSON-file guard; no application/platform initialization."""
from contextlib import contextmanager
import fcntl
import json
import os


@contextmanager
def exclusive_json_lock(path):
    """Stable sidecar inode; never unlink it, including on failure.

    Nonblocking: a busy writer is a retryable pre-write failure, not a UI hang.
    All cooperating writers must use this lock across read/check/replace.
    """
    fd = os.open(os.fspath(path) + '.lock',
                 os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def read_json_file(path, kind):
    """None means genuinely missing; unreadable/corrupt files always raise."""
    try:
        with open(path, 'r', encoding='utf-8') as stream:
            data = json.load(stream)
    except FileNotFoundError:
        if os.path.lexists(path):
            raise
        return None
    if not isinstance(data, kind):
        raise ValueError('invalid JSON shape')
    if kind is list and not all(isinstance(item, str) for item in data):
        raise ValueError('invalid history entry')
    return data
