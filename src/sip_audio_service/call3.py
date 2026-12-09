"""Place one explicitly requested interview call and report its outcome."""

from __future__ import annotations

import argparse
from contextlib import ExitStack
import ipaddress
import json
import os
from pathlib import Path
import re
import select
import signal
import subprocess
import sys
import tempfile
import time

import yaml

from .config import load_settings
from .outbound import CallError, OriginateRejected, OriginateUncertain, originate, wait_for_session


class _Interrupted(Exception):
    pass


def _wait_ready(process: subprocess.Popen, fd: int) -> None:
    deadline = time.monotonic() + 45
    while True:
        if process.poll() is not None:
            raise CallError('SIP-процесс завершился до готовности')
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise CallError('Истекло время ожидания SIP-сервиса')
        readable, _, _ = select.select([fd], [], [], min(remaining, 0.2))
        if readable:
            if os.read(fd, 1) != b'1' or process.poll() is not None:
                raise CallError('SIP-сервис не подтвердил готовность')
            return


def _stop_process(process: subprocess.Popen) -> None:
    if process.poll() is None:
        process.terminate()
    try:
        process.wait(timeout=20)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def _result(session: Path) -> tuple[str, str | None]:
    try:
        with (session / 'result.json').open(encoding='utf-8') as stream:
            technical = json.load(stream)
        with (session / 'interview_result.json').open(encoding='utf-8') as stream:
            interview = json.load(stream)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError('отсутствует или повреждён результат вызова') from exc
    if not isinstance(technical, dict) or not isinstance(interview, dict):
        raise ValueError('неверный формат результата вызова')
    outcome = interview.get('outcome')
    messages = {
        'busy': 'Сейчас неудобно говорить',
        'not_interested': 'Собеседование не интересует',
        'wrong_number': 'Ошиблись номером',
        'stop': 'Собеседник попросил прекратить разговор',
        'do_not_call': 'Собеседник попросил больше не звонить',
        'unconfirmed': 'Не договорились',
    }
    if outcome in ('selected_slot', 'proposed_time'):
        field = 'slot' if outcome == 'selected_slot' else 'proposed_time'
        value = interview.get(field)
        if not isinstance(value, str) or not value.strip():
            raise ValueError('в результате отсутствует согласованное время')
        message = ('Согласовали время: ' if outcome == 'selected_slot' else 'Собеседник предложил: ') + value
    elif isinstance(outcome, str) and outcome in messages:
        message = messages[outcome]
    else:
        raise ValueError('неизвестный исход интервью')

    status, reason = technical.get('status'), technical.get('end_reason')
    error = None
    if status == 'interrupted' and reason == 'remote_hangup':
        if outcome == 'unconfirmed':
            message = 'Разговор прерван, не договорились'
    elif status == 'completed' and reason == 'scenario_complete':
        pass
    elif status == 'failed' or (status == 'interrupted' and reason in ('timeout', 'service_shutdown')):
        error = f'Техническая ошибка вызова: {reason}'
    else:
        raise ValueError('неизвестный технический результат вызова')
    return message if error is None or outcome != 'unconfirmed' else '', error


def _dialogue(session: Path) -> str:
    try:
        with (session / 'dialog_trace.json').open(encoding='utf-8') as stream:
            trace = json.load(stream)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError('Не удалось прочитать диагностическую трассу вызова') from exc
    if not isinstance(trace, dict) or not isinstance(trace.get('turns'), list):
        raise ValueError('Неверный формат диагностической трассы вызова')

    lines = []
    for turn in trace['turns']:
        if not isinstance(turn, dict):
            raise ValueError('Неверный формат диагностической трассы вызова')
        if 'event' in turn:
            continue
        text = turn.get('recognized_text')
        if isinstance(text, str):
            text = ''.join(c if c.isprintable() else ' ' for c in text).strip()
            lines.append(f'Собеседник (распознавание): {text or "[пусто]"}')
        elif turn.get('listen_finished') is False:
            lines.append('Собеседник: [реплика не распознана до завершения звонка]')
        if turn.get('wait_announced'):
            lines.append('Бот (попытка вывода): Одну минуту, пожалуйста.')
        reply = turn.get('reply_text')
        if isinstance(reply, str) and reply.strip():
            reply = ''.join(c if c.isprintable() else ' ' for c in reply).strip()
            label = 'Бот' if turn.get('reply_drained') else 'Бот (вывод не завершён)'
            lines.append(f'{label}: {reply}')
    return 'Диалог (автоматическое распознавание):\n' + (
        '\n'.join(lines) if lines else '[нет записанных реплик]'
    )


def main() -> int:
    parser = argparse.ArgumentParser(description='Один звонок для согласования собеседования')
    parser.add_argument('number', help='номер: цифры и необязательный ведущий +')
    parser.add_argument('--config', type=Path, default=Path.home() / '.config/sip-audio-service/config.interview.yaml')
    parser.add_argument('--credentials', type=Path, default=Path.home() / '.config/sip-audio-service/ami.json')
    parser.add_argument('--sip-port', type=int, default=53305)
    args = parser.parse_args()
    if not re.fullmatch(r'\+?[0-9]+', args.number, flags=re.ASCII):
        parser.error('номер должен содержать только цифры и необязательный ведущий +')
    if not 1 <= args.sip_port <= 65535:
        parser.error('некорректный SIP порт')

    process = None
    artifact_root = None
    old_handlers = {}
    def interrupt(_signum, _frame):
        raise _Interrupted()
    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            old_handlers[sig] = signal.signal(sig, interrupt)
        with ExitStack() as stack:
            with args.config.open(encoding='utf-8') as stream:
                config = yaml.safe_load(stream)
            if not isinstance(config, dict):
                raise ValueError('configuration must be a YAML mapping')
            output = config.get('output', {})
            if not isinstance(output, dict):
                raise ValueError('output must be a YAML mapping')
            output_value = output.get('directory', 'data/calls')
            if not isinstance(output_value, str) or not output_value.strip():
                raise ValueError('output.directory must be a non-empty path')
            archive = Path(output_value) / 'call3'
            archive.mkdir(parents=True, exist_ok=True, mode=0o700)
            artifact_root = Path(tempfile.mkdtemp(prefix='call-', dir=archive)).resolve()
            root = artifact_root
            output['directory'] = str(root / 'calls')
            config['output'] = output
            config_path = root / 'config.yaml'
            config_fd = os.open(config_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(config_fd, 'w', encoding='utf-8') as stream:
                yaml.safe_dump(config, stream, allow_unicode=True)
            settings = load_settings(config_path)
            (settings.output_directory / '.trace-next-dialog').touch(mode=0o600, exist_ok=False)
            request_fd = os.open(root / 'request.json', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(request_fd, 'w', encoding='utf-8') as stream:
                json.dump({'number': args.number}, stream, ensure_ascii=False)
            if settings.dialog_llm is None or settings.dialog_llm.interview is None:
                raise ValueError('требуется scenario.dialog_llm.interview')
            try:
                address = ipaddress.ip_address(settings.sip_net_interface)
            except ValueError as exc:
                raise ValueError('требуется IPv4 sip.net_interface') from exc
            if address.version != 4:
                raise ValueError('требуется IPv4 sip.net_interface')
            if not re.fullmatch(r'[A-Za-z0-9_.-]+', settings.sip_user):
                raise ValueError('некорректный SIP user')
            log_fd = os.open(root / 'service.log', os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
            service_log = stack.enter_context(os.fdopen(log_fd, 'w+', encoding='utf-8'))
            child_env = os.environ.copy()
            child_env['LOGURU_LEVEL'] = 'WARNING'
            read_fd, write_fd = os.pipe()
            try:
                try:
                    process = subprocess.Popen(
                        [sys.executable, '-m', 'sip_audio_service.fixed_port', '--config', str(config_path),
                         '--port', str(args.sip_port), '--ready-fd', str(write_fd)],
                        pass_fds=(write_fd,), start_new_session=True,
                        stdout=service_log, stderr=service_log, env=child_env,
                    )
                    stack.callback(_stop_process, process)
                finally:
                    os.close(write_fd)
                try:
                    _wait_ready(process, read_fd)
                except CallError as exc:
                    service_log.seek(0)
                    errors = [line.removeprefix('Fixed-port startup/runtime error: ').strip()
                              for line in service_log
                              if line.startswith('Fixed-port startup/runtime error: ')]
                    if errors:
                        raise CallError(f'{exc}: {errors[-1]}') from None
                    raise
            finally:
                os.close(read_fd)
            originate(args.number, credentials=args.credentials, sip_host=str(address), sip_port=args.sip_port,
                      sip_user=settings.sip_user, report=lambda message: print(message, file=sys.stderr, flush=True))
            session = wait_for_session(settings.output_directory, set(), timeout=settings.call_timeout_seconds + 30)
            if session is None:
                raise CallError('Результат вызова не появился за отведённое время')
            message, error = _result(session)
            if message:
                print(message)
            if error:
                print(error, file=sys.stderr)
            try:
                print(_dialogue(session))
            except ValueError as exc:
                print(str(exc), file=sys.stderr)
                return 1
            return 1 if error else 0
    except OriginateRejected as exc:
        print(f'Вызов не состоялся: {exc}', file=sys.stderr)
    except OriginateUncertain:
        print('Исход вызова неизвестен. Не повторяйте автоматически', file=sys.stderr)
    except _Interrupted:
        print('Вызов прерван', file=sys.stderr)
    except (OSError, ValueError, TypeError, UnicodeError, yaml.YAMLError, CallError) as exc:
        print(f'Ошибка: {exc}', file=sys.stderr)
    finally:
        for sig, handler in old_handlers.items():
            signal.signal(sig, handler)
        if artifact_root is not None:
            print(f'Материалы звонка: {artifact_root}', file=sys.stderr)
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
