import json
import os
from pathlib import Path
import socket
import sys
import threading

import pytest
import yaml

from sip_audio_service import call3


@pytest.fixture
def setup_call(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    config = tmp_path / 'interview.yaml'
    data = {
        'sip': {'user': 'audio', 'net_interface': '127.0.0.1'},
        'scenario': {'gigaam_url': 'ws://127.0.0.1:8765',
                     'silero_url': 'http://127.0.0.1:1234/synthesize',
                     'dialog_llm': {'base_url': 'https://example.test/v1', 'model': 'test',
                                    'interview': {'organization': 'Компания', 'vacancy': 'инженера',
                                                  'slot': {'offer': 'в четверг', 'confirmation': 'В четверг'}}}},
        'output': {'directory': str(tmp_path / 'original')},
    }
    config.write_text(yaml.safe_dump(data, allow_unicode=True), encoding='utf-8')
    monkeypatch.setenv('DIALOG_LLM_API_KEY', 'test')
    monkeypatch.setenv('TYPESAFE_API_KEY', 'test')
    from sip_audio_service import record_echo
    async def synthesize(url, text):
        return b'\x01\x00' * 160
    monkeypatch.setattr(record_echo, '_fetch_silero_prompt', synthesize)
    monkeypatch.setattr(sys, 'argv', ['call3', '+712345', '--config', str(config)])
    return config


class FakeProcess:
    def __init__(self, args, *, pass_fds, start_new_session, stdout, stderr, env):
        assert stdout is stderr
        assert env['LOGURU_LEVEL'] == 'WARNING'
        assert Path(env['SIP_PREPARED_GREETING_PCM']).read_bytes() == b'\x01\x00' * 160
        assert start_new_session
        stdout.write('DEBUG PipelineFlushFrame: internal diagnostic\n')
        stdout.flush()
        self.config_path = Path(args[args.index('--config') + 1])
        self.config = yaml.safe_load(self.config_path.read_text())
        self.directory = Path(self.config['output']['directory'])
        assert (self.directory / '.trace-next-dialog').is_file()
        self.stopped = False
        os.write(pass_fds[0], b'1')

    def poll(self):
        return 0 if self.stopped else None

    def terminate(self):
        assert self.config_path.exists()
        self.stopped = True

    def wait(self, timeout=None):
        return 0


def _save_result(directory, outcome='selected_slot', status='completed', reason='scenario_complete'):
    directory.mkdir(exist_ok=True)
    (directory / 'interview_result.json').write_text(json.dumps({
        'outcome': outcome, 'slot': 'В пятницу', 'proposed_time': 'во вторник после трёх',
        'closing_drained': False,
    }), encoding='utf-8')
    (directory / 'result.json').write_text(json.dumps({'status': status, 'end_reason': reason}), encoding='utf-8')
    (directory / 'dialog_trace.json').write_text(json.dumps({'turns': [
        {'recognized_text': 'пятница', 'reply_text': 'В пятницу, верно?', 'reply_drained': True}
    ]}), encoding='utf-8')
    (directory / 'input.wav').write_bytes(b'example audio')


def test_complete_call_with_local_sip_and_ami(setup_call, tmp_path, monkeypatch, capsys):
    sip = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sip.bind(('127.0.0.1', 0))
    sip.settimeout(5)
    ami = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    ami.bind(('127.0.0.1', 0))
    ami.listen(1)
    ami.settimeout(5)
    credentials = tmp_path / 'ami.json'
    credentials.write_text(json.dumps({'host': '127.0.0.1', 'port': ami.getsockname()[1],
                                       'username': 'test', 'password': 'secret'}))
    sys.argv.extend(['--sip-port', str(sip.getsockname()[1]), '--credentials', str(credentials)])
    processes = []
    def start(*args, **kwargs):
        process = FakeProcess(*args, **kwargs)
        processes.append(process)
        return process
    monkeypatch.setattr(call3.subprocess, 'Popen', start)
    actions = []
    errors = []

    def sip_server():
        try:
            request, address = sip.recvfrom(65535)
            call_id = next(line for line in request.split(b'\r\n') if line.startswith(b'Call-ID:'))
            sip.sendto(b'SIP/2.0 200 OK\r\n' + call_id + b'\r\n\r\n', address)
        except Exception as exc:
            errors.append(exc)

    def ami_server():
        try:
            connection, _ = ami.accept()
            with connection, connection.makefile('rb') as stream:
                connection.sendall(b'Asterisk Call Manager/5.0\r\n')
                def receive():
                    fields = {}
                    while line := stream.readline():
                        if line == b'\r\n':
                            return fields
                        key, value = line.decode().strip().split(': ', 1)
                        fields[key] = value
                login = receive()
                connection.sendall(f"Response: Success\r\nActionID: {login['ActionID']}\r\n\r\n".encode())
                action = receive()
                actions.append(action)
                _save_result(processes[0].directory / 'session')
                connection.sendall(f"Event: OriginateResponse\r\nResponse: Success\r\nActionID: {action['ActionID']}\r\n\r\n".encode())
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=sip_server), threading.Thread(target=ami_server)]
    for thread in threads:
        thread.start()
    try:
        assert call3.main() == 0
    finally:
        for thread in threads:
            thread.join(timeout=6)
        sip.close()
        ami.close()
    assert not errors
    assert len(actions) == 1
    assert actions[0]['Channel'] == 'PJSIP/+712345@tg400'
    captured = capsys.readouterr()
    assert captured.out == ('Согласовали время: В пятницу\nДиалог (автоматическое распознавание):\n'
                            'Собеседник (распознавание): пятница\nБот: В пятницу, верно?\n')
    assert 'PipelineFlushFrame' not in captured.err
    assert processes[0].stopped
    root = processes[0].config_path.parent
    assert root.stat().st_mode & 0o777 == 0o700
    assert json.loads((root / 'request.json').read_text())['number'] == '+712345'
    assert (root / 'request.json').stat().st_mode & 0o777 == 0o600
    assert (root / 'service.log').exists()
    assert (root / 'calls/session/interview_result.json').exists()
    assert (root / 'calls/session/result.json').exists()
    assert (root / 'calls/session/dialog_trace.json').exists()
    assert (root / 'calls/session/input.wav').exists()
    assert str(root) in captured.err


@pytest.mark.parametrize('number', ['12@host', '１２３', '+1\r\nAction: Ping'])
def test_invalid_number_precedes_startup(setup_call, monkeypatch, number):
    sys.argv[1] = number
    monkeypatch.setattr(call3.subprocess, 'Popen', lambda *a, **kw: pytest.fail('started process'))
    with pytest.raises(SystemExit) as exc:
        call3.main()
    assert exc.value.code == 2


def test_not_ready_never_originates(setup_call, monkeypatch, capsys):
    class Failed(FakeProcess):
        def __init__(self, *args, **kwargs):
            kwargs['stderr'].write('DEBUG internal diagnostic\nFixed-port startup/runtime error: порт занят\n')
            kwargs['stderr'].flush()
            self.stopped = True
    monkeypatch.setattr(call3.subprocess, 'Popen', Failed)
    monkeypatch.setattr(call3, 'originate', lambda *a, **kw: pytest.fail('originated'))
    assert call3.main() == 1
    captured = capsys.readouterr()
    assert not captured.out
    assert 'порт занят' in captured.err
    assert 'DEBUG' not in captured.err


@pytest.mark.parametrize(('exception', 'text'), [
    (call3.OriginateRejected('Reason: 5'), 'Вызов не состоялся: Reason: 5'),
    (call3.OriginateUncertain('lost'), 'Исход вызова неизвестен. Не повторяйте автоматически'),
])
def test_originate_errors_cleanup(setup_call, monkeypatch, capsys, exception, text):
    processes = []
    def start(*args, **kwargs):
        process = FakeProcess(*args, **kwargs)
        processes.append(process)
        return process
    monkeypatch.setattr(call3.subprocess, 'Popen', start)
    def fail(*args, **kwargs):
        raise exception
    monkeypatch.setattr(call3, 'originate', fail)
    assert call3.main() == 1
    captured = capsys.readouterr()
    assert captured.out == ''
    assert text in captured.err
    assert processes[0].stopped and processes[0].config_path.exists()
    assert (processes[0].config_path.parent / 'service.log').exists()


def test_missing_trace_reports_failure_and_preserves_result(setup_call, monkeypatch, capsys):
    processes = []
    def start(*args, **kwargs):
        process = FakeProcess(*args, **kwargs)
        processes.append(process)
        return process
    monkeypatch.setattr(call3.subprocess, 'Popen', start)

    def originate(*args, **kwargs):
        session = processes[0].directory / 'session'
        _save_result(session)
        (session / 'dialog_trace.json').unlink()

    monkeypatch.setattr(call3, 'originate', originate)
    assert call3.main() == 1
    captured = capsys.readouterr()
    assert 'Согласовали время: В пятницу' in captured.out
    assert 'Не удалось прочитать диагностическую трассу' in captured.err
    assert (processes[0].directory / 'session/interview_result.json').exists()


def test_failed_call_still_prints_available_dialogue(setup_call, monkeypatch, capsys):
    processes = []

    def start(*args, **kwargs):
        process = FakeProcess(*args, **kwargs)
        processes.append(process)
        return process

    def originate(*args, **kwargs):
        _save_result(processes[0].directory / 'session', 'unconfirmed', 'failed', 'error')

    monkeypatch.setattr(call3.subprocess, 'Popen', start)
    monkeypatch.setattr(call3, 'originate', originate)
    assert call3.main() == 1
    captured = capsys.readouterr()
    assert 'Собеседник (распознавание): пятница' in captured.out
    assert 'Бот: В пятницу, верно?' in captured.out
    assert 'Техническая ошибка вызова: error' in captured.err


def test_multiple_sessions_are_not_attributed(setup_call, monkeypatch, capsys):
    processes = []
    def start(*args, **kwargs):
        process = FakeProcess(*args, **kwargs)
        processes.append(process)
        return process
    monkeypatch.setattr(call3.subprocess, 'Popen', start)
    def originate(*args, **kwargs):
        _save_result(processes[0].directory / 'one')
        _save_result(processes[0].directory / 'two')
    monkeypatch.setattr(call3, 'originate', originate)
    assert call3.main() == 1
    assert capsys.readouterr().out == ''
    assert processes[0].config_path.exists()
    assert (processes[0].directory / 'one/interview_result.json').exists()
    assert (processes[0].directory / 'two/interview_result.json').exists()


def test_do_not_call_is_a_result_and_does_not_block_redial(setup_call, monkeypatch, capsys):
    processes = []
    calls = []

    def start(*args, **kwargs):
        process = FakeProcess(*args, **kwargs)
        processes.append(process)
        return process

    def originate(number, **kwargs):
        calls.append(number)
        if len(calls) == 1:
            _save_result(processes[-1].directory / 'session', 'do_not_call',
                         status='interrupted', reason='remote_hangup')
        else:
            _save_result(processes[-1].directory / 'session')

    monkeypatch.setattr(call3.subprocess, 'Popen', start)
    monkeypatch.setattr(call3, 'originate', originate)
    assert call3.main() == 0
    assert capsys.readouterr().out == (
        'Собеседник попросил больше не звонить\nДиалог (автоматическое распознавание):\n'
        'Собеседник (распознавание): пятница\nБот: В пятницу, верно?\n')
    result = processes[0].directory / 'session/interview_result.json'
    assert json.loads(result.read_text())['outcome'] == 'do_not_call'

    legacy_directory = Path.home() / '.config/sip-audio-service/do-not-call'
    assert not legacy_directory.exists()
    legacy_directory.mkdir(parents=True)
    (legacy_directory / '712345').touch()
    assert call3.main() == 0
    assert calls == ['+712345', '+712345']
    assert capsys.readouterr().out == (
        'Согласовали время: В пятницу\nДиалог (автоматическое распознавание):\n'
        'Собеседник (распознавание): пятница\nБот: В пятницу, верно?\n')


def test_dialogue_displays_partial_turns_and_skips_protected_events(tmp_path):
    trace = {'turns': [
        {'recognized_text': 'Алло.\x1b[31m', 'reply_text': 'Здравствуйте!',
         'reply_drained': True},
        {'event': 'speech_ignored_during_response', 'data': {'text': 'не обработано'}},
        {'recognized_text': '', 'reply_text': None, 'listen_finished': True,
         'wait_announced': True},
        {'recognized_text': 'Да.', 'reply_text': 'До свидания.',
         'reply_drained': False},
        {'recognized_text': None, 'listen_finished': False},
    ]}
    (tmp_path / 'dialog_trace.json').write_text(json.dumps(trace), encoding='utf-8')
    assert call3._dialogue(tmp_path) == (
        'Диалог (автоматическое распознавание):\n'
        'Собеседник (распознавание): Алло. [31m\nБот: Здравствуйте!\n'
        'Собеседник (распознавание): [пусто]\n'
        'Бот (попытка вывода): Одну минуту.\n'
        'Собеседник (распознавание): Да.\nБот (вывод не завершён): До свидания.\n'
        'Собеседник: [реплика не распознана до завершения звонка]'
    )


@pytest.mark.parametrize('contents', ['{', '[]', '{"turns":{}}', '{"turns":[42]}'])
def test_dialogue_rejects_corrupt_trace(tmp_path, contents):
    (tmp_path / 'dialog_trace.json').write_text(contents, encoding='utf-8')
    with pytest.raises(ValueError, match='диагностическ'):
        call3._dialogue(tmp_path)


def test_dialogue_without_turns(tmp_path):
    (tmp_path / 'dialog_trace.json').write_text('{"turns":[]}', encoding='utf-8')
    assert call3._dialogue(tmp_path).endswith('[нет записанных реплик]')


@pytest.mark.parametrize(('outcome', 'status', 'reason', 'message', 'error'), [
    ('busy', 'completed', 'scenario_complete', 'Сейчас неудобно говорить', False),
    ('unconfirmed', 'interrupted', 'remote_hangup', 'Разговор прерван, не договорились', False),
    ('selected_slot', 'interrupted', 'remote_hangup', 'Согласовали время: В пятницу', False),
    ('selected_slot', 'failed', 'error', 'Согласовали время: В пятницу', True),
    ('unconfirmed', 'interrupted', 'timeout', '', True),
    ('proposed_time', 'completed', 'scenario_complete', 'Собеседник предложил: во вторник после трёх', False),
])
def test_result_outcomes(tmp_path, outcome, status, reason, message, error):
    _save_result(tmp_path, outcome, status, reason)
    actual, failure = call3._result(tmp_path)
    assert actual == message
    assert bool(failure) is error


@pytest.mark.parametrize('value', ['', '   ', None])
def test_missing_selected_time_is_an_error(tmp_path, value):
    _save_result(tmp_path)
    (tmp_path / 'interview_result.json').write_text(
        json.dumps({'outcome': 'selected_slot', 'slot': value}), encoding='utf-8')
    with pytest.raises(ValueError):
        call3._result(tmp_path)


def test_corrupt_result_does_not_expose_temporary_path(tmp_path):
    _save_result(tmp_path)
    (tmp_path / 'interview_result.json').write_text('{', encoding='utf-8')
    with pytest.raises(ValueError, match='повреждён'):
        call3._result(tmp_path)


@pytest.mark.parametrize(('outcome', 'message'), [
    ('intermediary', 'Ответил посредник'),
    ('repeated_dialogue', 'Диалог повторяется'),
])
def test_recruiter_terminal_outcomes(tmp_path, outcome, message):
    _save_result(tmp_path, outcome=outcome)
    assert call3._result(tmp_path) == (message, None)


def test_structured_recruiter_call_marks_before_originate(setup_call, tmp_path, monkeypatch):
    from sip_audio_service import recruiter_call

    processes = []
    def start(*args, **kwargs):
        assert kwargs['env']['SIP_RECRUITER_CALL'] == '1'
        assert Path(kwargs['env']['SIP_RECRUITER_FAREWELL_PCM']).read_bytes() == b'\x01\x00' * 160
        process = FakeProcess(*args, **kwargs)
        processes.append(process)
        return process
    state = []
    def fake_originate(number, **kwargs):
        assert state == ['calling']
        assert number == '+712345'
        _save_result(processes[0].directory / 'session')
    monkeypatch.setattr(recruiter_call.subprocess, 'Popen', start)
    monkeypatch.setattr(call3, 'originate', fake_originate)
    result = recruiter_call.run_call(
        config_path=setup_call, credentials=tmp_path / 'ami.json', sip_port=53305,
        artifact=tmp_path / 'private', phone='+712345', organization='Эковен',
        vacancy='инженер', interview_time='в четверг', greeting='Приглашение?',
        before_originate=lambda: state.append('calling'))
    assert result['interview']['outcome'] == 'selected_slot'
    assert result['dialogue'][0]['text'] == 'пятница'
    assert processes[0].stopped
    values = processes[0].config['scenario']['dialog_llm']['interview']
    assert values['slot'] == {'offer': 'в четверг', 'confirmation': 'в четверг'}
    assert values['greeting'] == 'Приглашение?'
    assert processes[0].config['scenario']['call_timeout_seconds'] == 180
    assert 'call_timeout_seconds' not in yaml.safe_load(setup_call.read_text())['scenario']
    assert (tmp_path / 'private' / 'greeting.pcm').read_bytes() == b'\x01\x00' * 160

def test_greeting_synthesis_failure_prevents_dial(setup_call, tmp_path, monkeypatch):
    from sip_audio_service import recruiter_call, record_echo

    async def fail(url, text):
        raise RuntimeError('unavailable')

    monkeypatch.setattr(record_echo, '_fetch_silero_prompt', fail)
    monkeypatch.setattr(call3, 'originate', lambda *a, **kw: pytest.fail('dialed'))
    with pytest.raises(recruiter_call.CallError, match='аудио приветствия'):
        recruiter_call.run_call(
            config_path=setup_call, credentials=tmp_path / 'ami.json', sip_port=53305,
            artifact=tmp_path / 'private', phone='+712345',
            before_originate=lambda: pytest.fail('marked calling'))


def test_farewell_synthesis_failure_prevents_dial(setup_call, tmp_path, monkeypatch):
    from sip_audio_service import recruiter_call, record_echo

    async def synthesize(url, text):
        if text == 'К сожалению, наше время закончилось. До свидания.':
            raise RuntimeError('unavailable')
        return b'\x01\x00' * 160

    monkeypatch.setattr(record_echo, '_fetch_silero_prompt', synthesize)
    monkeypatch.setattr(call3, 'originate', lambda *a, **kw: pytest.fail('dialed'))
    with pytest.raises(recruiter_call.CallError, match='аудио прощания'):
        recruiter_call.run_call(
            config_path=setup_call, credentials=tmp_path / 'ami.json', sip_port=53305,
            artifact=tmp_path / 'private', phone='+712345',
            before_originate=lambda: pytest.fail('marked calling'))


def test_fixed_port_children_stop_when_parent_is_killed(tmp_path):
    import signal
    import subprocess
    import time
    ready = tmp_path / 'ready'
    stopped = tmp_path / 'stopped'
    child_code = (
        'import signal,sys,time; from pathlib import Path; '
        'signal.signal(signal.SIGTERM, lambda *a: (Path(sys.argv[2]).touch(), sys.exit(0))); '
        'Path(sys.argv[1]).touch(); time.sleep(30)'
    )
    parent_code = (
        'import os,subprocess,sys,time; from pathlib import Path; '
        'from sip_audio_service.fixed_port import _terminate_with_parent; '
        'pid=os.getpid(); '
        'p=subprocess.Popen([sys.executable,"-c",sys.argv[1],sys.argv[2],sys.argv[3]], '
        'preexec_fn=lambda:_terminate_with_parent(pid,reset_signal=True),stdout=subprocess.DEVNULL); '
        'print(p.pid,flush=True); time.sleep(30)'
    )
    parent = subprocess.Popen([sys.executable, '-c', parent_code, child_code, str(ready), str(stopped)],
                              stdout=subprocess.PIPE, text=True)
    child_pid = int(parent.stdout.readline())
    try:
        deadline = time.monotonic() + 10
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(.01)
        assert ready.exists()
        parent.kill()
        parent.wait(timeout=5)
        while not stopped.exists() and time.monotonic() < deadline:
            time.sleep(.01)
        assert stopped.exists()
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait()
        if not stopped.exists():
            try:
                os.kill(child_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
