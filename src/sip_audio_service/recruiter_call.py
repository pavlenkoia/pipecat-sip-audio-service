"""Structured execution of one prepared interview call."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from contextlib import ExitStack
from collections.abc import Callable

import yaml

from . import call3
from .config import load_settings
from .outbound import CallError
from .spoken_numbers import for_speech


def run_call(*, config_path: Path, credentials: Path, sip_port: int, artifact: Path,
             phone: str, before_originate: Callable[[], None], organization: str | None = None,
             vacancy: str | None = None, interview_time: str | None = None, greeting: str | None = None,
             interview_location: str | None = None,
             lock_fd: int | None = None, existing_artifact: bool = False,
             report: Callable[[str], None] = lambda _: None) -> dict:
    """Run one isolated call. The caller owns the shared SIP lock and artifact directory.

    `before_originate` must durably mark the job as calling; if it fails no AMI request is sent.
    """
    if not re.fullmatch(r'\+?[0-9]+', phone, flags=re.ASCII):
        raise ValueError('invalid phone')
    with config_path.open(encoding='utf-8') as stream:
        config = yaml.safe_load(stream)
    if not isinstance(config, dict):
        raise ValueError('configuration must be a YAML mapping')
    config.setdefault('scenario', {})['call_timeout_seconds'] = 180
    if greeting is not None:
        scenario = config['scenario']
        dialog = scenario['dialog_llm']
        dialog['interview'] = {'organization': organization, 'vacancy': vacancy,
                               'slot': {'offer': interview_time, 'confirmation': interview_time},
                               'greeting': greeting, 'interview_location': interview_location}
    config.setdefault('output', {})['directory'] = str(artifact / 'calls')
    artifact.mkdir(parents=True, exist_ok=existing_artifact, mode=0o700)
    request_fd = os.open(artifact / 'request.json', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(request_fd, 'w', encoding='utf-8') as stream:
        json.dump({'number': phone}, stream, ensure_ascii=False)
    private_config = artifact / 'config.yaml'
    fd = os.open(private_config, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as stream:
        yaml.safe_dump(config, stream, allow_unicode=True)
    settings = load_settings(private_config)
    if settings.dialog_llm is None or settings.dialog_llm.interview is None:
        raise ValueError('требуется scenario.dialog_llm.interview')
    address = ipaddress.ip_address(settings.sip_net_interface)
    if address.version != 4 or not re.fullmatch(r'[A-Za-z0-9_.-]+', settings.sip_user):
        raise ValueError('некорректные настройки SIP')
    from .record_echo import _fetch_silero_prompt

    assert settings.silero_prompt is not None
    try:
        greeting_pcm = asyncio.run(_fetch_silero_prompt(
            settings.silero_prompt[0], for_speech(settings.dialog_llm.interview.greeting)))
    except RuntimeError as exc:
        raise CallError(f'Не удалось подготовить аудио приветствия: {exc}') from exc
    try:
        farewell_pcm = asyncio.run(_fetch_silero_prompt(
            settings.silero_prompt[0], 'К сожалению, наше время закончилось. До свидания.'))
    except RuntimeError as exc:
        raise CallError(f'Не удалось подготовить аудио прощания: {exc}') from exc
    farewell_path = artifact / 'farewell.pcm'
    fd = os.open(farewell_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'wb') as stream:
        stream.write(farewell_pcm)
    greeting_path = artifact / 'greeting.pcm'
    fd = os.open(greeting_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'wb') as stream:
        stream.write(greeting_pcm)
    (settings.output_directory / '.trace-next-dialog').touch(mode=0o600, exist_ok=False)
    with ExitStack() as stack:
        fd = os.open(artifact / 'service.log', os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        log = stack.enter_context(os.fdopen(fd, 'w+', encoding='utf-8'))
        env = os.environ.copy()
        env['LOGURU_LEVEL'] = 'WARNING'
        env['SIP_PREPARED_GREETING_PCM'] = str(greeting_path.resolve())
        env['SIP_RECRUITER_CALL'] = '1'
        env['SIP_RECRUITER_FAREWELL_PCM'] = str(farewell_path.resolve())
        if lock_fd is not None:
            env['SIP_CALL_LOCK_FD'] = str(lock_fd)
            env['SIP_CALL_PARENT_PID'] = str(os.getpid())
        read_fd, write_fd = os.pipe()
        try:
            try:
                process = subprocess.Popen(
                    [sys.executable, '-m', 'sip_audio_service.fixed_port', '--config', str(private_config),
                     '--port', str(sip_port), '--ready-fd', str(write_fd)],
                    pass_fds=(write_fd,) if lock_fd is None else (write_fd, lock_fd),
                    start_new_session=True, stdout=log, stderr=log, env=env)
                stack.callback(call3._stop_process, process)
            finally:
                os.close(write_fd)
            try:
                call3._wait_ready(process, read_fd)
            except CallError as exc:
                log.seek(0)
                errors = [line.removeprefix('Fixed-port startup/runtime error: ').strip()
                          for line in log if line.startswith('Fixed-port startup/runtime error: ')]
                if errors:
                    raise CallError(f'{exc}: {errors[-1]}') from None
                raise
        finally:
            os.close(read_fd)
        if any(path.is_dir() for path in settings.output_directory.iterdir()):
            raise CallError('SIP-сессия уже активна; Originate не отправлен')
        before_originate()
        call3.originate(phone, credentials=credentials, sip_host=str(address), sip_port=sip_port,
                        sip_user=settings.sip_user, report=report)
        session = call3.wait_for_session(settings.output_directory, set(), timeout=settings.call_timeout_seconds + 30)
        if session is None:
            raise CallError('Результат вызова не появился за отведённое время')
        message, technical_error = call3._result(session)
        with (session / 'result.json').open(encoding='utf-8') as stream:
            technical = json.load(stream)
        with (session / 'interview_result.json').open(encoding='utf-8') as stream:
            interview = json.load(stream)
        try:
            dialogue = call3._dialogue_events(session)
            trace_error = None
        except ValueError as exc:
            dialogue = []
            trace_error = str(exc)
        return {'technical': technical, 'interview': interview, 'session': session,
                'message': message, 'dialogue': dialogue, 'trace_error': trace_error,
                'technical_error': technical_error}
