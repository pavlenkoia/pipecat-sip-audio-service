import asyncio
import wave
from pathlib import Path

import pytest
from pipecat.frames.frames import InputAudioRawFrame

from sip_audio_service.record_echo import _WavRecording


def _audio_frame(samples: list[int]) -> InputAudioRawFrame:
    audio = b"".join(sample.to_bytes(2, "little", signed=True) for sample in samples)
    return InputAudioRawFrame(audio=audio, sample_rate=8_000, num_channels=1)


def _read_recording(path: Path) -> tuple[tuple[int, int, int, int], bytes]:
    with wave.open(str(path), "rb") as recorded:
        params = (
            recorded.getnchannels(),
            recorded.getsampwidth(),
            recorded.getframerate(),
            recorded.getnframes(),
        )
        return params, recorded.readframes(recorded.getnframes())


def test_recording_contains_only_window_audio_and_respects_sample_limit(tmp_path: Path) -> None:
    path = tmp_path / "input.wav"
    clock_value = [0.0]
    recording = _WavRecording(path, 0.000625, clock=lambda: clock_value[0])

    with recording:
        clock_value[0] = 0.0001
        recording.write_frame(_audio_frame([10, 20, 30]))
        clock_value[0] = 0.0006
        recording.write_frame(_audio_frame([40, 50, 60]))
        clock_value[0] = 0.000626
        recording.write_frame(_audio_frame([70, 80]))

    params, audio = _read_recording(path)
    assert params == (1, 2, 8_000, 5)
    assert audio == _audio_frame([10, 20, 30, 40, 50]).audio


def test_cancelled_recording_closes_a_valid_partial_wav(tmp_path: Path) -> None:
    path = tmp_path / "partial.wav"
    clock_value = [1.0]
    recording = _WavRecording(path, 1.0, clock=lambda: clock_value[0])

    with pytest.raises(asyncio.CancelledError):
        with recording:
            clock_value[0] = 1.01
            recording.write_frame(_audio_frame([1, -2, 300]))
            raise asyncio.CancelledError

    params, audio = _read_recording(path)
    assert params == (1, 2, 8_000, 3)
    assert audio == _audio_frame([1, -2, 300]).audio
