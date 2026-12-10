import asyncio
import json
import wave
from pathlib import Path
from types import SimpleNamespace

from sip_audio_service.call import run_call
from sip_audio_service.sip import _wait_for_establishment


class Connection:
    def __init__(self):
        self.has_active_call = True
        self.hangups = 0

    async def hangup(self):
        self.hangups += 1
        self.has_active_call = False


def settings(tmp_path):
    return SimpleNamespace(output_directory=tmp_path, prompt_file=Path("prompt.wav"),
                           record_seconds=10, call_timeout_seconds=1, dialog_llm=None)


def test_complete_saves_recording_and_sends_hangup(tmp_path):
    async def run():
        connection = Connection()
        closed = asyncio.get_running_loop().create_future()
        async def scenario(transport, prompt, recording, seconds, stages, drain):
            stages.update(prompt="completed", record="completed", replay="completed")
            with wave.open(str(recording), "wb") as wav:
                wav.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
                wav.writeframes(b"\0\0" * 4000)

        await run_call(connection, object(), {"sipCallId": "abc"}, settings(tmp_path),
                       closed, asyncio.Event(), scenario)
        result = json.loads(next(tmp_path.glob("*/result.json")).read_text())
        assert result["status"] == "completed"
        assert result["end_reason"] == "scenario_complete"
        assert result["recording_duration_seconds"] == 0.5
        assert result["sip_call_id"] == "abc"
        assert connection.hangups == 1

    asyncio.run(run())


def test_remote_hangup_cancels_recording_without_second_hangup(tmp_path):
    async def run():
        connection = Connection()
        closed = asyncio.get_running_loop().create_future()
        active = asyncio.Event()

        async def scenario(transport, prompt, recording, seconds, stages, drain):
            stages["record"] = "in_progress"
            with wave.open(str(recording), "wb") as wav:
                wav.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
                wav.writeframes(b"\x01\x00" * 800)
                active.set()
                await asyncio.Event().wait()

        task = asyncio.create_task(run_call(connection, object(), {}, settings(tmp_path),
                                            closed, asyncio.Event(), scenario))
        await active.wait()
        connection.has_active_call = False
        closed.set_result({})
        await task
        result = json.loads(next(tmp_path.glob("*/result.json")).read_text())
        assert result["status"] == "interrupted"
        assert result["end_reason"] == "remote_hangup"
        assert result["stages"]["record"] == "interrupted"
        assert result["recording_duration_seconds"] == 0.1
        assert connection.hangups == 0
        with wave.open(str(next(tmp_path.glob("*/input.wav"))), "rb") as wav:
            assert wav.readframes(800) == b"\x01\x00" * 800

    asyncio.run(run())


def test_scenario_failure_is_saved_and_next_call_succeeds(tmp_path):
    async def run():
        async def broken(transport, prompt, recording, seconds, stages, drain):
            stages["prompt"] = "in_progress"
            raise RuntimeError("audio processing failed")

        async def success(transport, prompt, recording, seconds, stages, drain):
            stages["prompt"] = "completed"
            stages["record"] = "completed"
            stages["replay"] = "completed"

        for scenario in (broken, success):
            await run_call(Connection(), object(), {}, settings(tmp_path),
                           asyncio.get_running_loop().create_future(), asyncio.Event(), scenario)
        results = [json.loads(path.read_text()) for path in tmp_path.glob("*/result.json")]
        assert {result["status"] for result in results} == {"failed", "completed"}
        failed = next(result for result in results if result["status"] == "failed")
        assert failed["end_reason"] == "error"
        assert failed["stages"]["prompt"] == "failed"
        assert failed["error"] == "audio processing failed"

    asyncio.run(run())


def test_shutdown_interrupts_active_scenario_and_hangs_up(tmp_path):
    async def run():
        connection = Connection()
        shutdown = asyncio.Event()
        active = asyncio.Event()

        async def scenario(transport, prompt, recording, seconds, stages, drain):
            stages["prompt"] = "in_progress"
            active.set()
            await asyncio.Event().wait()

        task = asyncio.create_task(run_call(
            connection, object(), {}, settings(tmp_path),
            asyncio.get_running_loop().create_future(), shutdown, scenario,
        ))
        await active.wait()
        shutdown.set()
        await task
        result = json.loads(next(tmp_path.glob("*/result.json")).read_text())
        assert result["status"] == "interrupted"
        assert result["end_reason"] == "service_shutdown"
        assert result["stages"]["prompt"] == "interrupted"
        assert connection.hangups == 1

    asyncio.run(run())


def test_timeout_interrupts_playback(tmp_path):
    async def run():
        connection = Connection()
        options = settings(tmp_path)
        options.call_timeout_seconds = 0.02

        async def scenario(transport, prompt, recording, seconds, stages, drain):
            stages["prompt"] = "in_progress"
            await asyncio.Event().wait()

        await run_call(connection, object(), {}, options,
                       asyncio.get_running_loop().create_future(), asyncio.Event(), scenario)
        result = json.loads(next(tmp_path.glob("*/result.json")).read_text())
        assert result["status"] == "interrupted"
        assert result["end_reason"] == "timeout"
        assert result["stages"]["prompt"] == "interrupted"
        assert connection.hangups == 1

    asyncio.run(run())


def test_recruiter_deadline_bounds_hung_scenario_and_resets_context(tmp_path, monkeypatch):
    from sip_audio_service.call import recruiter_deadline
    monkeypatch.setenv('SIP_RECRUITER_CALL', '1')
    async def run():
        connection = Connection()
        options = settings(tmp_path)
        options.call_timeout_seconds = 0.05
        cancelled = False
        async def scenario(transport, prompt, recording, seconds, stages, drain):
            nonlocal cancelled
            assert recruiter_deadline.get() is not None
            try:
                await asyncio.Future()
            finally:
                cancelled = True
        await run_call(connection, object(), {}, options, asyncio.get_running_loop().create_future(),
                       asyncio.Event(), scenario)
        result = json.loads(next(tmp_path.glob('*/result.json')).read_text())
        assert (result['status'], result['end_reason']) == ('interrupted', 'timeout')
        assert cancelled and connection.hangups == 1
        assert recruiter_deadline.get() is None
    asyncio.run(run())


def test_recruiter_warning_completion_is_timeout(tmp_path, monkeypatch):
    from sip_audio_service.call import recruiter_deadline
    monkeypatch.setenv('SIP_RECRUITER_CALL', '1')
    async def run():
        async def scenario(transport, prompt, recording, seconds, stages, drain):
            recruiter_deadline.get().limit_reached = True
        connection = Connection()
        await run_call(connection, object(), {}, settings(tmp_path), asyncio.get_running_loop().create_future(),
                       asyncio.Event(), scenario)
        result = json.loads(next(tmp_path.glob('*/result.json')).read_text())
        assert (result['status'], result['end_reason']) == ('interrupted', 'timeout')
        assert connection.hangups == 1
    asyncio.run(run())


def test_shutdown_does_not_wait_for_sip_handshake():
    class WaitingConnection:
        async def wait_established(self, timeout):
            await asyncio.Event().wait()

    async def run():
        shutdown = asyncio.Event()
        task = asyncio.create_task(_wait_for_establishment(
            WaitingConnection(), asyncio.get_running_loop().create_future(), shutdown, 60
        ))
        await asyncio.sleep(0)
        shutdown.set()
        assert await asyncio.wait_for(task, 1) is False

    asyncio.run(run())
