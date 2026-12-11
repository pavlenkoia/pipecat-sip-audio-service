import asyncio
import struct
import wave
from types import SimpleNamespace

from pipecat.frames.frames import InputAudioRawFrame, OutputAudioRawFrame
from pipecat.processors.frame_processor import FrameDirection

from sip_audio_service.conversation_recording import ConversationRecording, OutputRecordingProcessor
from sip_audio_service.record_echo import _RecordEchoProcessor, _WavRecording


def pcm(samples):
    return b''.join(value.to_bytes(2, 'little', signed=True) for value in samples)


def test_stereo_recording_preserves_overlap_and_partial_on_interruption(tmp_path):
    now = [10.0]
    path = tmp_path / 'conversation.wav'
    try:
        with ConversationRecording(path, clock=lambda: now[0]) as recording:
            recording.write(pcm([1, 2, 3, 4]), 0, 10.0)
            recording.write(pcm([11, 12, 13, 14]), 1, 10.0)
            now[0] += 2 / 8000
            recording.truncate_future()
            raise asyncio.CancelledError
    except asyncio.CancelledError:
        pass
    with wave.open(str(path), 'rb') as wav:
        assert (wav.getnchannels(), wav.getframerate(), wav.getnframes()) == (2, 8000, 4)
        assert wav.readframes(4) == pcm([1, 11, 2, 12, 3, 0, 4, 0])
    assert path.stat().st_mode & 0o777 == 0o600


def test_output_processor_records_accepted_frame_on_transmit_timeline(tmp_path):
    async def run():
        now = [2.0]
        path = tmp_path / 'conversation.wav'
        info = SimpleNamespace(tx_sample_rate=8000, tx_channels=1, tx_buffered=8)
        processor = OutputRecordingProcessor(lambda: info)
        passed = []
        async def push(frame, direction):
            passed.append(frame)
        processor.push_frame = push
        frame = OutputAudioRawFrame(audio=pcm([10, 20]), sample_rate=8000, num_channels=1)
        with ConversationRecording(path, clock=lambda: now[0]) as recording:
            processor.recording = recording
            await processor.process_frame(frame, FrameDirection.DOWNSTREAM)
        assert passed == [frame]
        with wave.open(str(path), 'rb') as wav:
            assert wav.readframes(wav.getnframes()) == pcm([0, 0, 0, 0, 0, 10, 0, 20])
    asyncio.run(run())



def test_input_and_output_processors_record_both_sides_without_changing_input(tmp_path):
    async def run():
        now = [3.0]
        recording_path = tmp_path / 'input.wav'
        result_path = tmp_path / 'conversation.wav'
        incoming = _RecordEchoProcessor()
        outgoing = OutputRecordingProcessor(lambda: SimpleNamespace(
            tx_sample_rate=8000, tx_channels=1, tx_buffered=0))
        async def push(frame, direction):
            pass
        outgoing.push_frame = push
        with _WavRecording(recording_path, None) as original, ConversationRecording(
                result_path, clock=lambda: now[0]) as conversation:
            incoming.recording = original
            incoming.conversation = conversation
            outgoing.recording = conversation
            now[0] += 2 / 8000
            await incoming.process_frame(InputAudioRawFrame(
                audio=pcm([100, 200]), sample_rate=8000, num_channels=1), FrameDirection.DOWNSTREAM)
            now[0] -= 2 / 8000
            await outgoing.process_frame(OutputAudioRawFrame(
                audio=pcm([300, 400]), sample_rate=8000, num_channels=1), FrameDirection.DOWNSTREAM)
        with wave.open(str(result_path), 'rb') as wav:
            assert wav.readframes(2) == pcm([100, 300, 200, 400])
        with wave.open(str(recording_path), 'rb') as wav:
            assert wav.readframes(2) == pcm([100, 200])
    asyncio.run(run())


def test_recording_keeps_queued_frames_contiguous_and_preserves_pauses(tmp_path):
    async def run():
        now = [10.0]
        path = tmp_path / 'conversation.wav'
        info = SimpleNamespace(tx_sample_rate=8000, tx_channels=1, tx_buffered=320)
        processor = OutputRecordingProcessor(lambda: info)
        async def push(frame, direction):
            pass
        processor.push_frame = push
        with ConversationRecording(path, clock=lambda: now[0]) as recording:
            processor.recording = recording
            for index in range(3):
                now[0] = 10.0 + index * 0.021
                info.tx_buffered = 320 * (index + 1)
                recording.write_input(pcm([100 + index] * 160), now[0] + 0.02)
                await processor.process_frame(OutputAudioRawFrame(
                    audio=pcm([200 + index] * 160), sample_rate=8000, num_channels=1),
                    FrameDirection.DOWNSTREAM)
            now[0] = 10.5
            info.tx_buffered = 320
            recording.write_input(pcm([103] * 160), now[0] + 0.02)
            await processor.process_frame(OutputAudioRawFrame(
                audio=pcm([203] * 160), sample_rate=8000, num_channels=1),
                FrameDirection.DOWNSTREAM)
        with wave.open(str(path), 'rb') as wav:
            data = wav.readframes(wav.getnframes())
        samples = list(struct.iter_unpack('<hh', data))
        assert samples[:480] == ([(100, 200)] * 160 + [(101, 201)] * 160 + [(102, 202)] * 160)
        assert samples[480:4000] == [(0, 0)] * 3520
        assert samples[4000:4160] == [(103, 203)] * 160
    asyncio.run(run())