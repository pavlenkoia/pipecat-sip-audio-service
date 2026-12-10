"""Own a single established call and its persistent result."""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass
import json
import logging
import os
import tempfile
import uuid
import wave
from datetime import datetime, timezone
from pathlib import Path
from typing import Awaitable, Callable

from .config import Settings

logger = logging.getLogger(__name__)
Scenario = Callable[[object, Path, Path, float, dict[str, str], Callable[[], Awaitable[None]]], Awaitable[None]]

@dataclass
class RecruiterDeadline:
    deadline: float
    limit_reached: bool = False


recruiter_deadline: ContextVar[RecruiterDeadline | None] = ContextVar('recruiter_deadline', default=None)

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


async def _drain_audio(connection) -> None:
    while True:
        info = connection.audio_info()
        if info is not None and info.tx_ready and info.tx_buffered == 0:
            await asyncio.sleep((info.tx_ptime_ms or 20) / 1000)
            if not connection.has_active_call:
                raise RuntimeError("SIP call closed while draining audio")
            return
        if not connection.has_active_call:
            raise RuntimeError("SIP call closed while waiting for audio")
        await asyncio.sleep(0.01)


def _create_session(directory: Path) -> tuple[str, Path]:
    while True:
        session_id = str(uuid.uuid4())
        path = directory / session_id
        try:
            path.mkdir()
            return session_id, path
        except FileExistsError:
            continue


def _write_result(path: Path, result: dict) -> None:
    name = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path, delete=False) as stream:
            name = stream.name
            json.dump(result, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.replace(name, path / "result.json")
    finally:
        if name and os.path.exists(name):
            os.unlink(name)


async def run_call(connection, transport, data: dict, settings: Settings,
                   closed: asyncio.Future, shutdown: asyncio.Event,
                   scenario: Scenario) -> None:
    """Run one established dialog; cancel its pipeline before saving artifacts."""
    session_id, path = _create_session(settings.output_directory)
    stage_names = (("prompt", "dialog") if settings.dialog_llm is not None
                   or getattr(settings, 'xiaozhi_credentials', None) is not None
                   else ("prompt", "record", "replay"))
    stages = dict.fromkeys(stage_names, "not_started")
    started_at = _now()
    recording = path / "input.wav"
    result = {
        "session_id": session_id, "sip_call_id": data.get("sipCallId"),
        "started_at": started_at, "ended_at": None, "codec": None,
        "status": "completed", "end_reason": "scenario_complete", "stages": stages,
        "recording_path": None, "recording_duration_seconds": 0, "error": None,
    }
    logger.info("session_id=%s call started", session_id)
    limit = (RecruiterDeadline(asyncio.get_running_loop().time() + settings.call_timeout_seconds)
             if os.environ.get('SIP_RECRUITER_CALL') == '1' else None)
    token = recruiter_deadline.set(limit)
    worker = asyncio.create_task(scenario(transport, settings.prompt_file, recording,
                                          settings.record_seconds, stages,
                                          lambda: _drain_audio(connection)))
    stopping = asyncio.create_task(shutdown.wait())
    deadline = asyncio.create_task(asyncio.sleep(settings.call_timeout_seconds))
    try:
        done, _ = await asyncio.wait((worker, closed, stopping, deadline),
                                     return_when=asyncio.FIRST_COMPLETED)
        if closed in done:
            result.update(status="interrupted", end_reason="remote_hangup")
        elif stopping in done:
            result.update(status="interrupted", end_reason="service_shutdown")
        elif deadline in done:
            result.update(status="interrupted", end_reason="timeout")
        else:
            worker.result()
            if limit is not None and limit.limit_reached:
                result.update(status="interrupted", end_reason="timeout")
    except Exception as exc:
        result.update(status="failed", end_reason="error", error=str(exc) or type(exc).__name__)
        logger.exception("session_id=%s scenario failed", session_id)
    finally:
        if not worker.done():
            worker.cancel()
        try:
            await worker
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            result.update(status="failed", end_reason="error", error=str(exc) or type(exc).__name__)
        for task in (stopping, deadline):
            task.cancel()
        recruiter_deadline.reset(token)
        await asyncio.gather(stopping, deadline, return_exceptions=True)
        if result["status"] != "completed":
            for stage, state in stages.items():
                if state == "in_progress":
                    stages[stage] = "failed" if result["status"] == "failed" else "interrupted"
        if not closed.done() and connection.has_active_call:
            try:
                await connection.hangup()
            except Exception as exc:
                if not closed.done():
                    result.update(status="failed", end_reason="error", error=str(exc) or type(exc).__name__)
                    logger.exception("session_id=%s hangup failed", session_id)
        result["ended_at"] = _now()
        if recording.exists():
            try:
                with wave.open(str(recording), "rb") as wav:
                    result["recording_duration_seconds"] = wav.getnframes() / wav.getframerate()
                result["recording_path"] = "input.wav"
            except (OSError, wave.Error, ZeroDivisionError) as exc:
                result.update(status="failed", end_reason="error", error=str(exc))
                logger.exception("session_id=%s invalid recording", session_id)
        try:
            _write_result(path, result)
        except OSError:
            logger.exception("session_id=%s result was not saved", session_id)
        logger.info("session_id=%s ended status=%s reason=%s", session_id,
                    result["status"], result["end_reason"])
