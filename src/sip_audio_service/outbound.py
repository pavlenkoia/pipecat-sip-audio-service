"""Place one explicitly requested call through the configured Asterisk AMI."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import socket
import sys
import time
import uuid


class CallError(Exception):
    """The call could not be initiated or its outcome is unknown."""


def _check_sip(host: str, port: int, user: str) -> None:
    token = uuid.uuid4().hex
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(3)
        sock.connect((host, port))
        local_host, local_port = sock.getsockname()
        via = f"{local_host}:{local_port}"
        request = (
            f"OPTIONS sip:{user}@{host}:{port} SIP/2.0\r\n"
            f"Via: SIP/2.0/UDP {via};branch=z9hG4bK{token};rport\r\n"
            f"From: <sip:check@{via}>;tag={token}\r\n"
            f"To: <sip:{user}@{host}>\r\nCall-ID: {token}@{via}\r\n"
            "CSeq: 1 OPTIONS\r\nMax-Forwards: 70\r\nContent-Length: 0\r\n\r\n"
        )
        sock.send(request.encode('ascii'))
        response = sock.recv(65535).decode('utf-8', errors='replace')
        if not response.startswith('SIP/2.0 200 ') or f'{token}@{via}' not in response:
            raise CallError('SIP-сервис не подтвердил готовность (OPTIONS)')


def _read_message(stream) -> dict[str, str]:
    result = {}
    while True:
        line = stream.readline(65537)
        if not line:
            raise ConnectionError('AMI connection closed')
        if len(line) > 65536:
            raise CallError('Слишком длинная строка AMI')
        if line in (b'\r\n', b'\n'):
            if result:
                return result
            continue
        key, sep, value = line.decode('utf-8', errors='replace').partition(':')
        if sep:
            result[key.strip().lower()] = value.strip()


def _send(sock: socket.socket, fields: dict[str, str]) -> None:
    sock.sendall(('\r\n'.join(f'{key}: {value}' for key, value in fields.items()) + '\r\n\r\n').encode())


def _credentials(path: Path) -> tuple[str, int, str, str]:
    with path.open(encoding='utf-8') as stream:
        data = json.load(stream)
    host, port, username, password = (data[key] for key in ('host', 'port', 'username', 'password'))
    if not isinstance(host, str) or not host or not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise ValueError('Некорректный адрес AMI')
    if any(not isinstance(value, str) or not value or '\r' in value or '\n' in value
           for value in (username, password)):
        raise ValueError('Некорректные учётные данные AMI')
    return host, port, username, password


def _wait_for_recording(directory: Path, previous: set[Path], timeout: float = 630) -> None:
    """Report a new completed session; attribution assumes calls do not overlap."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        new = {path for path in directory.iterdir() if path.is_dir()} - previous
        if len(new) > 1:
            print('Найдено несколько новых вызовов; определить запись невозможно.')
            return
        if new:
            session = next(iter(new))
            result_file = session / 'result.json'
            if result_file.is_file():
                result = json.loads(result_file.read_text(encoding='utf-8'))
                if result.get('recording_path') == 'input.wav' and (session / 'input.wav').is_file():
                    print(f'Запись: {(session / "input.wav").resolve()}')
                else:
                    print('Запись отсутствует: аудиосценарий не сохранил WAV.')
                return
        time.sleep(0.2)
    print('Результат вызова не появился за отведённое время; запись не найдена.')


def main() -> int:
    parser = argparse.ArgumentParser(description='Один исходящий звонок через Asterisk')
    parser.add_argument('number', help='номер: цифры и необязательный ведущий +')
    parser.add_argument('--credentials', type=Path,
                        default=Path.home() / '.config/sip-audio-service/ami.json')
    parser.add_argument('--sip-host', default='192.168.0.108')
    parser.add_argument('--sip-port', type=int, default=53305)
    parser.add_argument('--sip-user', default='audio')
    parser.add_argument('--output-dir', type=Path, default=Path('data/calls'),
                        help='каталог output.directory SIP-сервиса (по умолчанию data/calls)')
    args = parser.parse_args()
    if not re.fullmatch(r'\+?[0-9]+', args.number, flags=re.ASCII):
        parser.error('номер должен содержать только цифры и необязательный ведущий +')
    if not re.fullmatch(r'[A-Za-z0-9_.-]+', args.sip_user) or not 1 <= args.sip_port <= 65535:
        parser.error('некорректный SIP user или порт')
    sent_originate = False
    try:
        host, port, username, password = _credentials(args.credentials)
        _check_sip(args.sip_host, args.sip_port, args.sip_user)
        output_directory = args.output_dir.resolve()
        previous_sessions = {path for path in output_directory.iterdir() if path.is_dir()}
        with socket.create_connection((host, port), timeout=5) as sock:
            sock.settimeout(40)
            stream = sock.makefile('rb')
            with stream:
                greeting = stream.readline(65537)
                if not greeting.startswith(b'Asterisk Call Manager/'):
                    raise CallError('Некорректное приветствие AMI')
                login_id = uuid.uuid4().hex
                _send(sock, {'Action': 'Login', 'ActionID': login_id, 'Username': username,
                             'Secret': password, 'Events': 'on'})
                while True:
                    msg = _read_message(stream)
                    if msg.get('actionid') == login_id and 'response' in msg:
                        if msg['response'].lower() != 'success':
                            raise CallError('Авторизация AMI отклонена')
                        break
                action_id = uuid.uuid4().hex
                # Once sending begins, a failure cannot establish whether Asterisk executed it.
                sent_originate = True
                _send(sock, {'Action': 'Originate', 'ActionID': action_id,
                             'Channel': f'PJSIP/{args.number}@tg400',
                             'Context': 'stand-pipecat-bridge', 'Exten': 's', 'Priority': '1',
                             'Timeout': '30000', 'Async': 'true'})
                print(f'Запрос отправлен. ActionID: {action_id}', flush=True)
                while True:
                    msg = _read_message(stream)
                    if msg.get('actionid') != action_id:
                        continue
                    if msg.get('event', '').lower() == 'originateresponse':
                        if msg.get('response', '').lower() != 'success':
                            raise CallError(f"Originate завершился неудачей (Reason: {msg.get('reason', 'неизвестно')})")
                        print('Asterisk сообщил об успешном Originate; ожидается завершение аудиосценария.', flush=True)
                        _wait_for_recording(output_directory, previous_sessions)
                        return 0
                    if 'response' in msg:
                        if msg['response'].lower() != 'success':
                            raise CallError('Asterisk отклонил Originate')
                        print('Asterisk принял запрос; ожидается результат звонка.', flush=True)
    except (OSError, KeyError, TypeError, ValueError, CallError) as exc:
        print(f'Ошибка: {exc}', file=sys.stderr)
        if sent_originate:
            print('Не повторяйте автоматически: звонок мог быть выполнен.', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
