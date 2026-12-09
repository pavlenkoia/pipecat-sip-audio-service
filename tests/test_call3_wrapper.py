import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest


@pytest.fixture
def wrapper(tmp_path):
    root = tmp_path / 'project'
    (root / '.venv/bin').mkdir(parents=True)
    (root / 'data/calls').mkdir(parents=True)
    (root / '.venv/bin/python').symlink_to(sys.executable)
    fake = root / '.venv/bin/call3'
    fake.write_text('#!/bin/sh\nif [ "${BLOCK:-0}" = 1 ]; then sleep 30 & wait; else exit "${RESULT:-0}"; fi\n')
    fake.chmod(0o755)
    binary = tmp_path / 'bin'
    binary.mkdir()
    ctl = binary / 'systemctl'
    ctl.write_text('#!/bin/sh\necho "$*" >> "$LOG"\ncase "$2" in is-active) exit "${INACTIVE:-0}";; esac\n')
    ctl.chmod(0o755)
    script = tmp_path / 'call3'
    script.write_text(Path('deploy/call3').read_text().replace('/home/pav/projects/pipecat-sip-audio-service', str(root)))
    script.chmod(0o755)
    log = tmp_path / 'systemctl.log'
    env = dict(os.environ, PATH=f'{binary}:{os.environ["PATH"]}', LOG=str(log),
               PYTHONPATH=str(Path('src').resolve()),
               DIALOG_LLM_API_KEY='key', TYPESAFE_API_KEY='key')
    return script, root, log, env


@pytest.mark.parametrize('result', [0, 1])
def test_service_restored_after_call(wrapper, result):
    script, root, log, env = wrapper
    env['RESULT'] = str(result)
    result = subprocess.run([script, '+123'], env=env)
    assert result.returncode == int(env['RESULT'])
    assert log.read_text().splitlines() == ['--user is-active --quiet sip-audio.service',
        '--user stop sip-audio.service', '--user start sip-audio.service']
    assert not (root / 'data/calls/.trace-next-dialog').exists()


def test_inactive_service_stays_inactive_and_invalid_number_does_not_stop_it(wrapper):
    script, _, log, env = wrapper
    env['INACTIVE'] = '3'
    assert subprocess.run([script, '+123'], env=env).returncode == 0
    assert log.read_text().splitlines() == ['--user is-active --quiet sip-audio.service']
    log.unlink()
    subprocess.run([script, 'bad'], env=env)
    assert not log.exists()


def test_signal_restores_service(wrapper):
    script, root, log, env = wrapper
    env['BLOCK'] = '1'
    process = subprocess.Popen([script, '+123'], env=env)
    try:
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and (not log.exists() or 'stop' not in log.read_text()):
            time.sleep(0.01)
        assert log.exists() and 'stop' in log.read_text()
        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=5) == 143
        assert '--user start sip-audio.service' in log.read_text()
        assert not (root / 'data/calls/.trace-next-dialog').exists()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


def test_manual_call_excludes_recruiter_lock(wrapper):
    from sip_audio_service.call_lock import call_lock

    script, root, log, env = wrapper
    env['BLOCK'] = '1'
    process = subprocess.Popen([script, '+123'], env=env)
    try:
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and (not log.exists() or 'stop' not in log.read_text()):
            time.sleep(.01)
        assert log.exists() and 'stop' in log.read_text()
        with pytest.raises(BlockingIOError):
            with call_lock(root / 'data/calls/.call.lock'):
                pytest.fail('lock must be exclusive')
    finally:
        process.send_signal(signal.SIGTERM)
        process.wait(timeout=5)


def test_call2_respects_shared_sip_lock(tmp_path):
    import fcntl
    root = tmp_path / 'project'
    (root / 'data/calls').mkdir(parents=True)
    script = tmp_path / 'call2'
    script.write_text(Path('deploy/call2').read_text().replace(
        '/home/pav/projects/pipecat-sip-audio-service', str(root)))
    script.chmod(0o755)
    with (root / 'data/calls/.call.lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        result = subprocess.run([script, '+123'], capture_output=True, text=True)
    assert result.returncode == 1
    assert 'параллельный запуск запрещён' in result.stderr
