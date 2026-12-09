"""Private session updates, atomic and protected from concurrent stale writers."""
import fcntl
import json
import os
import tempfile
from pathlib import Path


def save_session(path, session, expected=None):
    path = Path(path).resolve()
    fd = os.open(path.with_name('.session.lock'), os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        cfg = json.loads(path.read_text(encoding='utf-8'))
        current = cfg.get('session', {})
        if expected is not None and any(current.get(k, '') != v for k, v in expected.items()): return False
        current.update(session)
        cfg['session'] = current
        fd, tmp = tempfile.mkstemp(prefix='.session-', dir=path.parent)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
                f.write('\n'); f.flush(); os.fsync(f.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp): os.unlink(tmp)
        return True
