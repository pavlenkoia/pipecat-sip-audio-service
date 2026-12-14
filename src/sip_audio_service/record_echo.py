"""Record and replay calls through a long-lived public Pipecat pipeline."""

from __future__ import annotations

from contextlib import ExitStack
import copy
import asyncio
import json
import logging
import math
import os
import tempfile
import time
import wave
from pathlib import Path
from typing import Callable

from aiohttp import ClientError, ClientSession, ClientTimeout
from pipecat.frames.frames import (
    EndFrame,
    InterruptionFrame,
    InputAudioRawFrame,
    OutputAudioRawFrame,
    OutputTransportReadyFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.transports.sip.transport import SIPTransport
from pipecat.utils.asyncio.task_manager import TaskManager
from pipecat.workers.base_worker import WorkerParams

from .conversation_recording import ConversationRecording, OutputRecordingProcessor
from .dialog import Conversation, DialogLLMSettings, Jev, REMINDER_CHOICE
from .gigaam import GigaAMStream
from .interview import INTERVIEW_CHOICE, RECRUITER_CHOICE, Interview, question_choice
from .reminder import Reminder
from .spoken_numbers import for_speech, interview_for_speech
from .xiaozhi import XiaozhiSession
from .call import recruiter_deadline

_Transcriber = GigaAMStream

_SAMPLE_RATE = 8_000
_BLOCK_SAMPLES = 160  # 20 ms at 8 kHz.
_BLOCK_BYTES = _BLOCK_SAMPLES * 2
_MAX_QUEUED_BLOCKS = 25
_PIPELINE_FLUSH_TIMEOUT_SECONDS = 5.0
_MAX_PROMPT_BYTES = _SAMPLE_RATE * 2 * 30
_INTERVIEW_OPENING_WAIT_SECONDS = 10.0
_INTERVIEW_WAIT_NOTICE_SECONDS = 2.0
_REMINDER_ECHO_TAIL_SECONDS = 0.4

logger = logging.getLogger(__name__)


class _WavRecording:
    """Bounded mono PCM recorder with a close-on-exit WAV header."""

    def __init__(
        self,
        path: Path,
        record_seconds: float | None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if record_seconds is not None and (
            isinstance(record_seconds, bool) or not isinstance(record_seconds, (int, float))
            or not math.isfinite(record_seconds) or record_seconds <= 0
        ):
            raise ValueError("record_seconds must be a positive finite number")

        self.path = path
        self.record_seconds = record_seconds
        self.max_samples = None if record_seconds is None else math.floor(record_seconds * _SAMPLE_RATE)
        self._clock = clock
        self._started_at: float | None = None
        self._written_samples = 0
        self._file = None
        self._writer: wave.Wave_write | None = None

    def __enter__(self) -> _WavRecording:
        if self._writer is not None:
            raise RuntimeError("recording is already open")
        self._file = self.path.open("xb")
        try:
            self._writer = wave.open(self._file, "wb")
            self._writer.setnchannels(1)
            self._writer.setsampwidth(2)
            self._writer.setframerate(_SAMPLE_RATE)
            self._started_at = self._clock()
        except BaseException:
            self._file.close()
            self._file = None
            raise
        return self

    def write_frame(self, frame: InputAudioRawFrame) -> bytes | None:
        writer = self._writer
        started_at = self._started_at
        if writer is None or started_at is None:
            return None
        if self.max_samples is not None and self._written_samples >= self.max_samples:
            return None
        if self.record_seconds is not None:
            now = self._clock()
            if now < started_at or now >= started_at + self.record_seconds:
                return None
        if frame.sample_rate != _SAMPLE_RATE or frame.num_channels != 1:
            raise ValueError("recording input must be 8000 Hz mono PCM")
        if len(frame.audio) % 2:
            raise ValueError("recording input contains an incomplete PCM sample")

        samples = len(frame.audio) // 2
        if self.max_samples is not None:
            samples = min(samples, self.max_samples - self._written_samples)
        if samples <= 0:
            return None
        pcm = frame.audio[: samples * 2]
        writer.writeframesraw(pcm)
        self._written_samples += samples
        return pcm

    def close(self) -> None:
        writer, self._writer = self._writer, None
        raw_file, self._file = self._file, None
        try:
            if writer is not None:
                writer.close()
        finally:
            if raw_file is not None:
                raw_file.close()

    def __exit__(self, exc_type, exc_value, traceback) -> bool:
        self.close()
        return False


def _take_dialog_trace(recording_path: Path) -> list[dict] | None:
    marker = recording_path.parent.parent / ".trace-next-dialog"
    try:
        marker.unlink()
    except FileNotFoundError:
        return None
    except OSError:
        logger.exception("session_id=%s cannot consume dialog trace marker", recording_path.parent.name)
        return None
    return []


def _save_private_json(path: Path, data: dict) -> None:
    temporary = None
    try:
        fd, temporary = tempfile.mkstemp(prefix=f'.{path.name}.', dir=path.parent)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except OSError:
        logger.exception("session_id=%s cannot save private result", path.parent.name)
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
            except OSError:
                logger.exception("session_id=%s cannot remove temporary result", path.parent.name)


def _save_dialog_trace(recording_path: Path, turns: list[dict]) -> None:
    _save_private_json(recording_path.with_name("dialog_trace.json"), {"turns": turns})


class _RecordEchoProcessor(FrameProcessor):
    """Consume incoming audio for the active window and forward all other frames."""

    def __init__(self) -> None:
        super().__init__()
        self.recording: _WavRecording | None = None
        self.conversation: ConversationRecording | None = None
        self.transcriptions: tuple[_Transcriber, ...] = ()
        self.output_ready = asyncio.Event()

    async def process_frame(self, frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if direction == FrameDirection.DOWNSTREAM and isinstance(frame, InputAudioRawFrame):
            if self.recording is not None:
                pcm = self.recording.write_frame(frame)
                if pcm is not None and self.conversation is not None:
                    self.conversation.write_input(pcm, self.conversation.clock())
                if pcm is not None:
                    for transcription in self.transcriptions:
                        transcription.send(pcm)
            return
        if direction == FrameDirection.UPSTREAM and isinstance(frame, OutputTransportReadyFrame):
            self.output_ready.set()
        await self.push_frame(frame, direction)


def _make_signal() -> bytes:
    """Return a short, click-reduced 440 Hz signal as signed 16-bit PCM."""
    samples = bytearray()
    count = _SAMPLE_RATE // 10
    for index in range(count):
        envelope = min(1.0, index / 80, (count - index - 1) / 80)
        sample = int(4_000 * envelope * math.sin(2 * math.pi * 440 * index / _SAMPLE_RATE))
        samples.extend(sample.to_bytes(2, "little", signed=True))
    return bytes(samples)


async def _flush_output(worker: PipelineWorker, worker_task: asyncio.Task) -> None:
    """Wait for Pipecat's public pipeline flush probe to pass the output sender."""
    flush_task = asyncio.create_task(
        worker.flush_pipeline(timeout=_PIPELINE_FLUSH_TIMEOUT_SECONDS)
    )
    try:
        done, _ = await asyncio.wait(
            (flush_task, worker_task), return_when=asyncio.FIRST_COMPLETED
        )
        if flush_task in done:
            drained = await flush_task
            if not drained:
                raise TimeoutError("Pipecat output pipeline did not drain")
            if worker_task.done():
                await worker_task
                raise RuntimeError("Pipecat pipeline ended before the scenario completed")
            return

        await worker_task
        raise RuntimeError("Pipecat pipeline ended before the output drained")
    finally:
        if not flush_task.done():
            flush_task.cancel()
            await asyncio.gather(flush_task, return_exceptions=True)


async def _queue_pcm(
    worker: PipelineWorker,
    worker_task: asyncio.Task,
    pcm: bytes,
    queued_blocks: int = 0,
) -> int:
    if len(pcm) % 2:
        raise ValueError("playback audio contains an incomplete PCM sample")
    for offset in range(0, len(pcm), _BLOCK_BYTES):
        block = pcm[offset : offset + _BLOCK_BYTES]
        if len(block) < _BLOCK_BYTES:
            block += bytes(_BLOCK_BYTES - len(block))
        await worker.queue_frame(
            OutputAudioRawFrame(audio=block, sample_rate=_SAMPLE_RATE, num_channels=1)
        )
        queued_blocks += 1
        if queued_blocks >= _MAX_QUEUED_BLOCKS:
            await _flush_output(worker, worker_task)
            queued_blocks = 0
    return queued_blocks


async def _play_wav(worker: PipelineWorker, worker_task: asyncio.Task, path: Path) -> None:
    queued_blocks = 0
    with wave.open(str(path), "rb") as source:
        if (
            source.getnchannels() != 1
            or source.getsampwidth() != 2
            or source.getframerate() != _SAMPLE_RATE
            or source.getcomptype() != "NONE"
        ):
            raise ValueError(f"{path} must be mono 8000 Hz PCM signed 16-bit WAV")
        remaining = source.getnframes()
        if remaining <= 0:
            raise ValueError(f"{path} contains no audio samples")
        while remaining:
            pcm = source.readframes(min(_BLOCK_SAMPLES, remaining))
            if not pcm or len(pcm) % 2:
                raise EOFError(f"{path} ended before its declared WAV length")
            samples_read = len(pcm) // 2
            if samples_read > remaining:
                raise ValueError(f"{path} contains more audio than its WAV header declares")
            remaining -= samples_read
            queued_blocks = await _queue_pcm(worker, worker_task, pcm, queued_blocks)
    if queued_blocks:
        await _flush_output(worker, worker_task)


async def _fetch_silero_prompt(url: str, text: str) -> bytes:
    try:
        async with ClientSession(timeout=ClientTimeout(total=5)) as http:
            async with http.post(
                url, data=text.encode(), headers={"Content-Type": "text/plain; charset=utf-8"},
                allow_redirects=False,
            ) as response:
                if response.status != 200 or response.content_type != "application/octet-stream":
                    raise RuntimeError(f"Silero returned unexpected HTTP response ({response.status})")
                try:
                    await response.content.readexactly(_MAX_PROMPT_BYTES + 1)
                except asyncio.IncompleteReadError as end:
                    pcm = end.partial
                else:
                    raise RuntimeError("Silero prompt exceeds 30 seconds")
    except (ClientError, TimeoutError) as exc:
        raise RuntimeError(f"Silero request failed ({type(exc).__name__})") from exc
    if not pcm or len(pcm) % 2:
        raise RuntimeError("Silero returned empty or incomplete PCM")
    return pcm


async def _wait_for_output_ready(
    processor: _RecordEchoProcessor, worker_task: asyncio.Task
) -> None:
    ready_task = asyncio.create_task(processor.output_ready.wait())
    try:
        done, _ = await asyncio.wait((ready_task, worker_task), return_when=asyncio.FIRST_COMPLETED)
        if worker_task in done:
            await worker_task
            raise RuntimeError("Pipecat pipeline ended before its output became ready")
        await ready_task
    finally:
        if not ready_task.done():
            ready_task.cancel()
            await asyncio.gather(ready_task, return_exceptions=True)


class RecordEcho:
    """Keep a Pipecat pipeline available for consecutive, non-overlapping calls."""

    def __init__(
        self, transport: SIPTransport, gigaam_url: str | None = None,
        silero_prompt: tuple[str, str] | None = None,
        dialog_llm: DialogLLMSettings | None = None,
        xiaozhi_credentials: Path | None = None,
        audio_info: Callable = lambda: None,
    ) -> None:
        self.gigaam_url = gigaam_url
        self.silero_prompt = silero_prompt
        self.dialog_llm = dialog_llm
        self.xiaozhi_credentials = xiaozhi_credentials
        self.processor = _RecordEchoProcessor()
        self.output_recording = OutputRecordingProcessor(audio_info)
        manager = TaskManager()
        self.manager = manager
        self.worker = PipelineWorker(
            Pipeline([transport.input(), self.processor, transport.output(), self.output_recording]),
            task_manager=manager, enable_rtvi=False, enable_turn_tracking=False,
            idle_timeout_secs=None, check_dangling_tasks=False,
            params=PipelineParams(audio_in_sample_rate=_SAMPLE_RATE, audio_out_sample_rate=_SAMPLE_RATE),
        )
        self.worker_task: asyncio.Task | None = None

    async def start(self) -> None:
        self.worker_task = asyncio.create_task(
            self.worker.run(WorkerParams(task_manager=self.manager))
        )
        await _wait_for_output_ready(self.processor, self.worker_task)

    async def close(self) -> None:
        if self.worker_task is None:
            return
        if not self.worker_task.done():
            await self.worker.queue_frame(EndFrame())
        await self.worker_task

    async def _run_dialog(
        self, recording: _WavRecording, listen_seconds: float, drain_output,
        trace: list[dict] | None, stage,
    ) -> None:
        assert self.worker_task is not None and self.dialog_llm is not None
        assert self.gigaam_url is not None and self.silero_prompt is not None
        silero_url, greeting = self.silero_prompt
        if self.dialog_llm.interview is not None:
            recognition = GigaAMStream(self.gigaam_url, None, continuous=True,
                                       stop_seconds=0.85, preroll_seconds=0.96)
        else:
            recognition = GigaAMStream(self.gigaam_url, None, continuous=True)
        event = asyncio.create_task(recognition.next_event())
        response = None
        salutation = None
        turn = None
        speaking = False
        prompt = True
        reminder = None
        opening = self.dialog_llm.reminder is not None or self.dialog_llm.interview is not None
        deadline = None
        interview_opening_deadline = None
        protected_turn = False
        wait_announced = False
        prepared_greeting_path = os.environ.get('SIP_PREPARED_GREETING_PCM')
        prepared_greeting = Path(prepared_greeting_path).read_bytes() if prepared_greeting_path else None
        loop = asyncio.get_running_loop()
        recruiter_limit = recruiter_deadline.get()
        mcp_interview = recruiter_limit is not None and self.dialog_llm.interview is not None
        response_snapshot = None
        response_text = None
        response_playing = False
        continuation = []

        def restore_response() -> None:
            nonlocal response_snapshot
            if response_snapshot is not None:
                reminder.__dict__.update(response_snapshot)
                response_snapshot = None

        def start_answer(text: str | None) -> None:
            nonlocal response, response_snapshot, response_text, response_playing
            response_text = text
            response_playing = False
            if mcp_interview:
                response_snapshot = copy.deepcopy({
                    key: value for key, value in reminder.__dict__.items()
                    if key not in ('settings', 'conversation', 'jev', 'question_classifier')
                })
            response = asyncio.create_task(answer(text))

        async def output_boundary() -> None:
            if mcp_interview:
                # Let the recognition event traverse its nested queue waiter first.
                await asyncio.wait((event,), timeout=0.01)
                if event.done():
                    await asyncio.Future()

        async def recruiter_farewell() -> None:
            nonlocal turn
            await asyncio.wait((event,), timeout=min(0.01, max(0, recruiter_limit.deadline - loop.time())))
            if speaking or event.done() or loop.time() >= recruiter_limit.deadline:
                return
            turn = {'start_sample': None, 'end_sample': recording._written_samples,
                    'listen_finished': False, 'recognized_text': None,
                    'reply_text': 'К сожалению, наше время закончилось. До свидания.',
                    'reply_drained': False, 'reply_interrupted': False}
            if trace is not None:
                trace.append(turn)
                save_trace()
            farewell = asyncio.create_task(play(Path(os.environ['SIP_RECRUITER_FAREWELL_PCM']).read_bytes()))
            try:
                done, _ = await asyncio.wait(
                    (event, farewell), timeout=max(0, recruiter_limit.deadline - loop.time()),
                    return_when=asyncio.FIRST_COMPLETED)
                if event in done or farewell not in done:
                    farewell.cancel()
                    await asyncio.gather(farewell, return_exceptions=True)
                    await self.worker.queue_frame(InterruptionFrame())
                    if self.output_recording.recording is not None:
                        self.output_recording.recording.truncate_future()
                else:
                    await farewell
                    turn['reply_drained'] = True
                    save_trace()
            finally:
                if not farewell.done():
                    farewell.cancel()
                    await asyncio.gather(farewell, return_exceptions=True)


        def save_trace() -> None:
            if trace is not None:
                _save_dialog_trace(recording.path, trace)

        def save_result() -> None:
            if reminder is not None:
                name = 'interview_result.json' if self.dialog_llm.interview is not None else 'reminder_result.json'
                _save_private_json(recording.path.with_name(name), reminder.result)

        async def stop_response() -> None:
            nonlocal response
            if response is not None:
                response.cancel()
                await asyncio.gather(response, return_exceptions=True)
                if mcp_interview:
                    restore_response()
                    save_result()
                response = None
                if salutation is not None:
                    await salutation
                await self.worker.queue_frame(InterruptionFrame())
                if self.output_recording.recording is not None:
                    self.output_recording.recording.truncate_future()
                if not mcp_interview:
                    await _flush_output(self.worker, self.worker_task)
                if turn is not None:
                    turn['reply_interrupted'] = True
                    save_trace()

        async with ClientSession(timeout=ClientTimeout(total=20)) as http:

            async def play(pcm: bytes) -> None:
                if await _queue_pcm(self.worker, self.worker_task, pcm):
                    await _flush_output(self.worker, self.worker_task)
                await drain_output()
                if reminder is not None:
                    # Let the telephone echo tail pass before accepting a new onset.
                    await asyncio.sleep(_REMINDER_ECHO_TAIL_SECONDS)

            async def say(text: str) -> None:
                spoken_text = for_speech(text) if self.dialog_llm.interview is not None else text
                pcm = await _fetch_silero_prompt(silero_url, spoken_text)
                await output_boundary()
                await play(pcm)

            async def announce_wait(phrase: str = 'Одну минуту.') -> None:
                nonlocal wait_announced
                if wait_announced:
                    return
                wait_announced = True
                assert reminder is not None
                if turn is not None:
                    turn['wait_announced'] = True
                    save_trace()
                await say(phrase)

            reminder_settings = self.dialog_llm.reminder
            interview_settings = self.dialog_llm.interview
            conversation = Conversation(
                self.dialog_llm, http,
                before_request=announce_wait if reminder_settings is not None else None,
            )
            if reminder_settings is not None:
                reminder = Reminder(reminder_settings, conversation, Jev(http, reminder_settings.jev_api_key, REMINDER_CHOICE))
                deadline = loop.time() + reminder_settings.opening_wait_seconds
            elif interview_settings is not None:
                choice = RECRUITER_CHOICE if recruiter_limit is not None else INTERVIEW_CHOICE
                async def compare_question(text, questions):
                    classifier = Jev(http, interview_settings.jev_api_key, question_choice(questions))
                    return await classifier.classify(text, phase='comparison', last_question=None)
                reminder = Interview(interview_settings, conversation, Jev(http, interview_settings.jev_api_key, choice),
                                     compare_question if recruiter_limit is not None else None)
                interview_opening_deadline = loop.time() + _INTERVIEW_OPENING_WAIT_SECONDS
                deadline = interview_opening_deadline

            async def say_salutation() -> None:
                await say('Здравствуйте!')

            async def answer(text: str | None):
                nonlocal salutation
                nonlocal response_playing
                nonlocal wait_announced
                wait_announced = False
                if reminder_settings is not None:
                    if salutation is None:
                        salutation = asyncio.create_task(say_salutation())
                    await asyncio.shield(salutation)
                notice_task = None
                notice_started = False
                if interview_settings is not None and text and text.strip():
                    async def announce_if_slow() -> None:
                        nonlocal notice_started
                        await asyncio.sleep(_INTERVIEW_WAIT_NOTICE_SECONDS)
                        notice_started = True
                        await announce_wait('Одну минуту.')
                    notice_task = asyncio.create_task(announce_if_slow())
                try:
                    was_opening = interview_settings is not None and reminder.state == 'opening'
                    decision = await reminder.reply(text) if reminder is not None else None
                    save_result()
                    reply = decision.text if decision is not None else (
                        greeting if text is None else (
                            await conversation.reply(text) if text else
                            "Не удалось разобрать. Пожалуйста, повторите."
                        )
                    )
                    if turn is not None:
                        turn['reply_text'] = reply
                        save_trace()
                    if interview_settings is not None:
                        if was_opening and reply == interview_settings.greeting and prepared_greeting is not None:
                            pcm = prepared_greeting
                        else:
                            pcm = await _fetch_silero_prompt(
                                silero_url, interview_for_speech(reply, interview_settings.interview_location))
                        if notice_task is not None:
                            if notice_started:
                                await notice_task
                            else:
                                notice_task.cancel()
                                await asyncio.gather(notice_task, return_exceptions=True)
                            notice_task = None
                        await output_boundary()
                        response_playing = True
                        await play(pcm)
                    else:
                        await say(reply)
                    if turn is not None:
                        turn['reply_drained'] = True
                        save_trace()
                    return text, reply, decision
                finally:
                    if notice_task is not None:
                        notice_task.cancel()
                        await asyncio.gather(notice_task, return_exceptions=True)
                    if turn is not None and interview_settings is not None:
                        turn['interview'] = reminder.diagnostic
                        save_trace()

            with recording, ExitStack() as stack:
                if interview_settings is not None:
                    conversation_recording = stack.enter_context(
                        ConversationRecording(recording.path.with_name('conversation.wav')))
                    self.processor.conversation = conversation_recording
                    self.output_recording.recording = conversation_recording
                self.processor.recording = recording
                self.processor.transcriptions = (recognition,)
                if not opening:
                    start_answer(None)
                try:
                    while True:
                        waiters = (event, response) if response is not None else (event,)
                        timeout = None if deadline is None else max(0, deadline - loop.time())
                        if recruiter_limit is not None:
                            warning = recruiter_limit.deadline - 5
                            timeout = max(0, warning - loop.time()) if timeout is None else min(
                                timeout, max(0, warning - loop.time()))
                        done, _ = await asyncio.wait(waiters, timeout=timeout,
                                                     return_when=asyncio.FIRST_COMPLETED)
                        if recruiter_limit is not None and loop.time() >= recruiter_limit.deadline - 5:
                            recruiter_limit.limit_reached = True
                            await stop_response()
                            if mcp_interview:
                                await recruiter_farewell()
                            else:
                                turn = {'start_sample': None, 'end_sample': recording._written_samples,
                                        'listen_finished': False, 'recognized_text': None,
                                        'reply_text': 'К сожалению, наше время закончилось. До свидания.',
                                        'reply_drained': False, 'reply_interrupted': False}
                                if trace is not None:
                                    trace.append(turn)
                                    save_trace()
                                await play(Path(os.environ['SIP_RECRUITER_FAREWELL_PCM']).read_bytes())
                                turn['reply_drained'] = True
                                save_trace()
                            return
                        if not done:
                            if speaking:
                                recognition.finish_utterance()
                                deadline = None
                                continue
                            if interview_settings is not None and opening:
                                if trace is not None:
                                    trace.append({'event': 'opening_timeout'})
                                    save_trace()
                                stage('prompt', 'not_started')
                                return
                            if interview_settings is not None and reminder.state == 'settled':
                                return
                            if reminder is not None:
                                start_answer(None if opening or interview_settings is not None else '')
                                opening = False
                                deadline = None
                                continue
                            return
                        # Onset wins a race with output completion: never commit stale audio.
                        if event in done:
                            kind, data = event.result()
                            if mcp_interview and response is not None and kind == 'speech':
                                if not response_playing and response_text:
                                    continuation.append(response_text)
                                await stop_response()
                            if reminder is not None and response is not None:
                                if trace is not None and interview_settings is not None:
                                    trace.append({'event': 'speech_ignored_during_response', 'kind': kind, 'data': data})
                                    save_trace()
                                protected_turn = True
                                if kind == 'speech':
                                    speaking = True
                                else:
                                    speaking = False
                                    protected_turn = False
                                event = asyncio.create_task(recognition.next_event())
                                continue
                            if protected_turn:
                                if trace is not None and interview_settings is not None:
                                    trace.append({'event': 'speech_ignored_after_response', 'kind': kind, 'data': data})
                                    save_trace()
                                if kind != 'speech':
                                    protected_turn = False
                                    speaking = False
                                event = asyncio.create_task(recognition.next_event())
                                continue
                            if kind == 'speech':
                                await stop_response()
                                if prompt and not opening:
                                    stage('prompt', 'completed')
                                    stage('dialog', 'in_progress')
                                    prompt = False
                                speaking = True
                                deadline = loop.time() + listen_seconds
                                turn = dict(start_sample=data['start_sample'], end_sample=None,
                                            listen_finished=False, recognized_text=None,
                                            reply_text=None, reply_drained=False,
                                            reply_interrupted=False)
                                if trace is not None:
                                    trace.append(turn)
                                    save_trace()
                            else:
                                speaking = False
                                text = data['text']
                                if mcp_interview and continuation:
                                    text = ' '.join(part for part in (*continuation, text) if part and part.strip())
                                    continuation.clear()
                                turn.update(end_sample=data['end_sample'], listen_finished=True,
                                            recognized_text=text)
                                save_trace()
                                if interview_settings is not None and opening and not text.strip():
                                    deadline = interview_opening_deadline
                                else:
                                    opening = False
                                    deadline = None
                                    start_answer(text)
                            event = asyncio.create_task(recognition.next_event())
                        if response is not None and response in done:
                            text, reply, decision = await response
                            if reminder is not None:
                                reminder.delivered(decision)
                                response_snapshot = None
                                save_result()
                            elif text:
                                conversation.commit_reply(reply)
                            response = None
                            if prompt:
                                stage('prompt', 'completed')
                                stage('dialog', 'in_progress')
                                prompt = False
                            if decision is not None and decision.terminal:
                                return
                            # Leave a short turn for a final question or thanks, not another scheduling round.
                            wait = (min(listen_seconds, 2.5)
                                    if interview_settings is not None and reminder.state == 'settled'
                                    else listen_seconds)
                            deadline = loop.time() + wait
                finally:
                    self.processor.recording = None
                    self.processor.conversation = None
                    if self.output_recording.recording is not None:
                        self.output_recording.recording.truncate_future()
                    self.output_recording.recording = None
                    self.processor.transcriptions = ()
                    event.cancel()
                    if response is not None:
                        response.cancel()
                    if salutation is not None:
                        salutation.cancel()
                        await asyncio.gather(salutation, return_exceptions=True)
                    await asyncio.gather(event, *([response] if response is not None else []),
                                         return_exceptions=True)
                    await recognition.close()
                    if turn is not None and turn['end_sample'] is None:
                        turn['end_sample'] = recording._written_samples
                    save_trace()
                    save_result()

    async def run(self, transport: SIPTransport, prompt_file: Path, recording_file: Path,
                  record_seconds: float, stages: dict[str, str], drain_output) -> None:
        """Run one call; interruption closes its WAV and clears queued output."""
        if self.worker_task is None:
            raise RuntimeError("Pipecat pipeline has not started")
        worker, worker_task = self.worker, self.worker_task
        # The call controller bounds dialog duration; the recorder spans its listening turns.
        recording = _WavRecording(recording_file, record_seconds
            if self.dialog_llm is None and self.xiaozhi_credentials is None else None)
        active_stage: str | None = None
        transcriptions: list[_Transcriber] = []
        completed = False
        session_id = recording_file.parent.name
        trace = _take_dialog_trace(recording_file) if self.dialog_llm is not None else None

        def stage(name: str, state: str) -> None:
            stages[name] = state
            logger.info("session_id=%s stage=%s state=%s", session_id, name, state)

        try:
            await drain_output()
            if self.xiaozhi_credentials is not None:
                active_stage = 'dialog'
                stage('prompt', 'completed')
                stage('dialog', 'in_progress')
                session = XiaozhiSession(self.xiaozhi_credentials, record_seconds)

                async def play(pcm: bytes) -> None:
                    if await _queue_pcm(worker, worker_task, pcm):
                        await _flush_output(worker, worker_task)

                with recording:
                    self.processor.recording = recording
                    self.processor.transcriptions = (session,)
                    try:
                        await session.run(play, drain_output)
                    finally:
                        self.processor.recording = None
                        self.processor.transcriptions = ()
                return
            if self.dialog_llm is not None:
                active_stage = 'prompt'
                stage(active_stage, 'in_progress')

                def dialog_stage(name: str, state: str) -> None:
                    nonlocal active_stage
                    active_stage = name
                    stage(name, state)

                await self._run_dialog(recording, record_seconds, drain_output, trace, dialog_stage)
                if stages['prompt'] == 'completed':
                    stage('dialog', 'completed')
                return
            active_stage = "prompt"
            stage(active_stage, "in_progress")
            if self.silero_prompt is None:
                await _play_wav(worker, worker_task, prompt_file)
            else:
                started = time.monotonic()
                pcm = await _fetch_silero_prompt(*self.silero_prompt)
                logger.info("session_id=%s silero_seconds=%.3f prompt_seconds=%.3f",
                            session_id, time.monotonic() - started, len(pcm) / (_SAMPLE_RATE * 2))
                if await _queue_pcm(worker, worker_task, pcm):
                    await _flush_output(worker, worker_task)
            await drain_output()
            queued_blocks = await _queue_pcm(worker, worker_task, _make_signal())
            if queued_blocks:
                await _flush_output(worker, worker_task)
            await drain_output()
            stage("prompt", "completed")
            active_stage = "record"
            stage(active_stage, "in_progress")
            with recording:
                if self.gigaam_url is not None:
                    transcriptions.append(GigaAMStream(
                        self.gigaam_url, recording_file.with_name('final_transcript.json')
                    ))
                self.processor.transcriptions = tuple(transcriptions)
                self.processor.recording = recording
                try:
                    await asyncio.sleep(record_seconds)
                finally:
                    self.processor.recording = None
                    self.processor.transcriptions = ()
            for transcription in transcriptions:
                transcription.end_input()
            stage("record", "completed")
            active_stage = "replay"
            stage(active_stage, "in_progress")
            with wave.open(str(recording_file), "rb") as recorded:
                has_audio = recorded.getnframes() > 0
            if has_audio:
                await _play_wav(worker, worker_task, recording_file)
                await drain_output()
            stage("replay", "completed")
            completed = True
        except asyncio.CancelledError:
            if active_stage is not None:
                stage(active_stage, "interrupted")
            await worker.queue_frame(InterruptionFrame())
            raise
        except Exception:
            if active_stage is not None:
                stage(active_stage, "failed")
            await worker.queue_frame(InterruptionFrame())
            raise
        finally:
            if trace is not None:
                _save_dialog_trace(recording_file, trace)
            if transcriptions:
                await asyncio.gather(*(item.save(interrupted=not completed) for item in transcriptions))
