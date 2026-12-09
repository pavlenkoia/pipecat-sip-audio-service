"""Shared ownership of the local SIP port and systemd service."""

from __future__ import annotations

import fcntl
import os
from pathlib import Path
import signal
import subprocess
import sys
from contextlib import contextmanager


@contextmanager
def call_lock(path: Path, *, wait: bool = False):
    """Hold the SIP lock until the call and its child process have stopped."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    restore = False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        active = subprocess.run(['systemctl', '--user', 'is-active', '--quiet', 'sip-audio.service'],
                                check=False).returncode == 0
        if active:
            restore = True
            subprocess.run(['systemctl', '--user', 'stop', 'sip-audio.service'], check=True)
        yield fd
    finally:
        try:
            if restore:
                subprocess.run(['systemctl', '--user', 'start', 'sip-audio.service'], check=True)
        finally:
            os.close(fd)


class _Signal(Exception):
    def __init__(self, signum):
        self.signum = signum


def main() -> int:
    if len(sys.argv) < 3:
        raise SystemExit('usage: call_lock LOCK_PATH COMMAND [ARG ...]')
    handlers = {}
    def interrupted(signum, _frame):
        raise _Signal(signum)
    try:
        for signum in (signal.SIGINT, signal.SIGTERM):
            handlers[signum] = signal.signal(signum, interrupted)
        with call_lock(Path(sys.argv[1])) as fd:
            env = os.environ.copy()
            env['SIP_CALL_LOCK_FD'] = str(fd)
            child = subprocess.Popen(sys.argv[2:], env=env, pass_fds=(fd,))
            try:
                return child.wait()
            finally:
                if child.poll() is None:
                    child.terminate()
                    child.wait()
    except _Signal as exc:
        return 128 + exc.signum
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f'Ошибка блокировки или управления SIP-сервисом: {exc}', file=sys.stderr)
        return 1
    finally:
        for signum, handler in handlers.items():
            signal.signal(signum, handler)


if __name__ == '__main__':
    raise SystemExit(main())
