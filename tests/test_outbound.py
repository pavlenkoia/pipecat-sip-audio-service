import json
import socket
import subprocess
import sys
import threading

import pytest


@pytest.mark.parametrize('number', ['+7\r\nAction: Ping', '12@host', '++12', '１２３'])
def test_rejects_invalid_phone_before_network(number, tmp_path):
    result = subprocess.run(
        [sys.executable, '-m', 'sip_audio_service.outbound', number,
         '--credentials', str(tmp_path / 'missing')], capture_output=True, text=True, timeout=5
    )
    assert result.returncode != 0
    assert 'номер должен содержать' in result.stderr


@pytest.mark.parametrize('outcome', ['recording', 'no_recording', 'disconnect', 'rejected'])
def test_originate_tracks_action_and_never_retries(tmp_path, outcome):
    sip = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sip.bind(('127.0.0.1', 0))
    sip.settimeout(10)
    ami = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    ami.bind(('127.0.0.1', 0))
    ami.listen(1)
    ami.settimeout(10)
    credentials = tmp_path / 'ami.json'
    credentials.write_text(json.dumps({'host': '127.0.0.1', 'port': ami.getsockname()[1],
                                       'username': 'test', 'password': 'secret'}))
    calls = tmp_path / 'calls'
    calls.mkdir()
    old = calls / 'old'
    old.mkdir()
    (old / 'result.json').write_text(json.dumps({'recording_path': 'input.wav'}))
    (old / 'input.wav').write_bytes(b'old')
    actions = []
    errors = []

    def sip_server():
        try:
            request, peer = sip.recvfrom(65535)
            call_id = next(line for line in request.split(b'\r\n') if line.startswith(b'Call-ID:'))
            sip.sendto(b'SIP/2.0 200 OK\r\n' + call_id + b'\r\nContent-Length: 0\r\n\r\n', peer)
        except Exception as exc:
            errors.append(exc)

    def ami_server():
        try:
            conn, _ = ami.accept()
            with conn, conn.makefile('rb') as stream:
                conn.sendall(b'Asterisk Call Manager/9.0.0\r\n')
                def read_action():
                    fields = {}
                    while True:
                        line = stream.readline()
                        if line == b'\r\n':
                            return fields
                        key, _, value = line.decode().partition(':')
                        fields[key] = value.strip()
                login = read_action()
                conn.sendall(f"Response: Success\r\nActionID: {login['ActionID']}\r\n\r\n".encode())
                call = read_action()
                actions.append(call)
                if outcome == 'rejected':
                    conn.sendall(f"Event: OriginateResponse\r\nResponse: Failure\r\nActionID: {call['ActionID']}\r\nReason: 5\r\n\r\n".encode())
                elif outcome != 'disconnect':
                    conn.sendall(b'Event: Newchannel\r\nActionID: unrelated\r\n\r\n')
                    conn.sendall(f"Response: Success\r\nActionID: {call['ActionID']}\r\n\r\n".encode())
                    conn.sendall(f"Event: OriginateResponse\r\nResponse: Success\r\nActionID: {call['ActionID']}\r\nReason: 4\r\n\r\n".encode())
                    new = calls / 'new'
                    new.mkdir()
                    if outcome == 'recording':
                        (new / 'input.wav').write_bytes(b'new')
                    (new / 'result.json').write_text(json.dumps({
                        'recording_path': 'input.wav' if outcome == 'recording' else None
                    }))
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=sip_server), threading.Thread(target=ami_server)]
    for thread in threads:
        thread.start()
    try:
        result = subprocess.run(
            [sys.executable, '-m', 'sip_audio_service.outbound', '+79000000000',
             '--credentials', str(credentials), '--sip-host', '127.0.0.1',
             '--sip-port', str(sip.getsockname()[1]), '--output-dir', str(calls)],
            capture_output=True, text=True, timeout=15
        )
        for thread in threads:
            thread.join(10)
        assert not errors
        assert len(actions) == 1
        assert actions[0]['Channel'] == 'PJSIP/+79000000000@tg400'
        assert actions[0]['Context'] == 'stand-pipecat-bridge'
        if outcome == 'disconnect':
            assert result.returncode == 1
            assert 'Не повторяйте автоматически' in result.stderr
        elif outcome == 'rejected':
            assert result.returncode == 1
            assert 'Reason: 5' in result.stderr
            assert 'Не повторяйте автоматически' in result.stderr
        else:
            assert result.returncode == 0
            assert 'успешном Originate' in result.stdout
            if outcome == 'recording':
                assert f'Запись: {calls / "new" / "input.wav"}' in result.stdout
            else:
                assert 'Запись отсутствует' in result.stdout
    finally:
        sip.close()
        ami.close()


def test_waiting_reports_missing_and_ambiguous_results(tmp_path, capsys):
    from sip_audio_service.outbound import _wait_for_recording

    _wait_for_recording(tmp_path, set(), timeout=0)
    assert 'запись не найдена' in capsys.readouterr().out
    (tmp_path / 'one').mkdir()
    (tmp_path / 'two').mkdir()
    _wait_for_recording(tmp_path, set(), timeout=1)
    assert 'определить запись невозможно' in capsys.readouterr().out


def test_wait_for_session_requires_completion_and_rejects_ambiguity(tmp_path):
    from sip_audio_service.outbound import AmbiguousSession, wait_for_session

    old = tmp_path / 'old'
    old.mkdir()
    new = tmp_path / 'new'
    new.mkdir()
    assert wait_for_session(tmp_path, {old}, timeout=0.01) is None
    (new / 'result.json').write_text('{}')
    assert wait_for_session(tmp_path, {old}, timeout=1) == new
    (tmp_path / 'other').mkdir()
    with pytest.raises(AmbiguousSession):
        wait_for_session(tmp_path, {old}, timeout=1)
