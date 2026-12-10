"""Place one explicitly requested interview call and report its outcome."""

from __future__ import annotations

import argparse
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
        'intermediary': 'Ответил посредник',
        'repeated_dialogue': 'Диалог повторяется',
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


def _dialogue_events(session: Path, *, strict: bool = True) -> list[dict]:
    try:
        text = (session / 'dialog_trace.json').read_text(encoding='utf-8')
    except (OSError, UnicodeError) as exc:
        raise ValueError('Не удалось прочитать диагностическую трассу вызова') from exc
    try:
        trace = json.loads(text)
    except json.JSONDecodeError as exc:
        if strict:
            raise ValueError('Не удалось прочитать диагностическую трассу вызова') from exc
        match = re.match(r'\s*\{\s*"turns"\s*:\s*\[', text)
        if match is None:
            raise ValueError('Неверный формат диагностической трассы вызова') from exc
        decoder = json.JSONDecoder()
        turns = []
        position = match.end()
        while position < len(text):
            position = re.match(r'[\s,]*', text[position:]).end() + position
            try:
                turn, position = decoder.raw_decode(text, position)
            except json.JSONDecodeError:
                break
            turns.append(turn)
        trace = {'turns': turns}
    if not isinstance(trace, dict) or not isinstance(trace.get('turns'), list):
        raise ValueError('Неверный формат диагностической трассы вызова')

    events = []
    for turn in trace['turns']:
        if not isinstance(turn, dict):
            if strict:
                raise ValueError('Неверный формат диагностической трассы вызова')
            continue
        if 'event' in turn:
            continue
        text = turn.get('recognized_text')
        if isinstance(text, str):
            text = ''.join(c if c.isprintable() else ' ' for c in text).strip()
            events.append({'speaker': 'caller', 'text': text, 'recognized': True})
        elif turn.get('listen_finished') is False:
            events.append({'speaker': 'caller', 'text': None, 'recognized': False})
        if turn.get('wait_announced'):
            events.append({'speaker': 'bot', 'text': 'Одну минуту.', 'attempted': True, 'drained': False})
        reply = turn.get('reply_text')
        if isinstance(reply, str) and reply.strip():
            reply = ''.join(c if c.isprintable() else ' ' for c in reply).strip()
            events.append({'speaker': 'bot', 'text': reply, 'attempted': False,
                           'drained': bool(turn.get('reply_drained'))})
    return events


def _format_dialogue(events: list[dict]) -> str:
    lines = []
    for event in events:
        if event['speaker'] == 'caller':
            if event['recognized']:
                lines.append(f'Собеседник (распознавание): {event["text"] or "[пусто]"}')
            else:
                lines.append('Собеседник: [реплика не распознана до завершения звонка]')
        elif event['attempted']:
            lines.append('Бот (попытка вывода): Одну минуту.')
        else:
            label = 'Бот' if event['drained'] else 'Бот (вывод не завершён)'
            lines.append(f'{label}: {event["text"]}')
    return 'Диалог (автоматическое распознавание):\n' + (
        '\n'.join(lines) if lines else '[нет записанных реплик]'
    )


def _dialogue(session: Path) -> str:
    return _format_dialogue(_dialogue_events(session))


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

    artifact_root = None
    old_handlers = {}
    def interrupt(_signum, _frame):
        raise _Interrupted()
    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            old_handlers[sig] = signal.signal(sig, interrupt)
        from .recruiter_call import run_call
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
        lock_fd = int(os.environ['SIP_CALL_LOCK_FD']) if 'SIP_CALL_LOCK_FD' in os.environ else None
        result = run_call(config_path=args.config, credentials=args.credentials, sip_port=args.sip_port,
                          artifact=artifact_root, phone=args.number, before_originate=lambda: None,
                          lock_fd=lock_fd, existing_artifact=True,
                          report=lambda message: print(message, file=sys.stderr, flush=True))
        if result['message']:
            print(result['message'])
        if result['technical_error']:
            print(result['technical_error'], file=sys.stderr)
        if result['trace_error']:
            print(result['trace_error'], file=sys.stderr)
            return 1
        print(_format_dialogue(result['dialogue']))
        return 1 if result['technical_error'] else 0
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
