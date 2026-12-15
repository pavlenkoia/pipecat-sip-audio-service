"""Record the local inbound and transmitted audio on a common monotonic timeline."""

import os
import struct
import time
from pathlib import Path

from pipecat.frames.frames import OutputAudioRawFrame
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor


_RATE = 8000
_HEADER_SIZE = 44


class ConversationRecording:
    """Write a private stereo PCM WAV: caller left, local bot output right."""

    def __init__(self, path: Path, *, clock=time.monotonic):
        self.path = path
        self.clock = clock
        self.start = None
        self.file = None
        self.frames = 0
        self.input_end = None
        self.input_arrival = None
        self.output_end = None

    def __enter__(self):
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        self.file = os.fdopen(fd, 'w+b')
        self.file.write(bytes(_HEADER_SIZE))
        self.start = self.clock()
        return self

    def write(self, pcm: bytes, channel: int, start: float):
        if self.file is None:
            return
        if len(pcm) % 2:
            raise ValueError('incomplete PCM sample')
        sample_offset = round((start - self.start) * _RATE)
        if sample_offset < 0:
            pcm = pcm[min(len(pcm), -sample_offset * 2):]
            sample_offset = 0
        count = len(pcm) // 2
        if not count:
            return
        position = _HEADER_SIZE + sample_offset * 4
        self.file.seek(position)
        samples = bytearray(self.file.read(count * 4))
        samples.extend(bytes(count * 4 - len(samples)))
        samples[channel * 2::4] = pcm[::2]
        samples[channel * 2 + 1::4] = pcm[1::2]
        self.file.seek(position)
        self.file.write(samples)
        self.frames = max(self.frames, sample_offset + count)

    def write_input(self, pcm: bytes, arrival: float):
        duration = len(pcm) / (2 * _RATE)
        start = arrival - duration
        if self.input_arrival is not None and arrival - self.input_arrival < duration + 0.1:
            start = self.input_end
        self.write(pcm, 0, start)
        self.input_end = start + duration
        self.input_arrival = arrival

    def write_output(self, pcm: bytes):
        start = self.clock() if self.output_end is None else self.output_end
        self.write(pcm, 1, start)
        self.output_end = start + len(pcm) / (2 * _RATE)

    def finish_output(self):
        """Start the next phrase at its own time after the transmit queue drains."""
        self.output_end = None

    def truncate_future(self):
        """Remove unsent bot samples when the SIP transmit queue is interrupted."""
        if self.file is None:
            return
        self.output_end = None
        start = max(0, round((self.clock() - self.start) * _RATE))
        while start < self.frames:
            count = min(65536, self.frames - start)
            position = _HEADER_SIZE + start * 4
            self.file.seek(position)
            samples = bytearray(self.file.read(count * 4))
            samples[2::4] = bytes(count)
            samples[3::4] = bytes(count)
            self.file.seek(position)
            self.file.write(samples)
            start += count

    def __exit__(self, exc_type, exc_value, traceback):
        if self.file is not None:
            data_size = self.frames * 4
            self.file.seek(0)
            self.file.write(struct.pack('<4sI4s4sIHHIIHH4sI', b'RIFF', 36 + data_size,
                                        b'WAVE', b'fmt ', 16, 1, 2, _RATE,
                                        _RATE * 4, 4, 16, b'data', data_size))
            self.file.close()
            self.file = None
        return False


class OutputRecordingProcessor(FrameProcessor):
    """Observe frames accepted by the SIP output without changing them."""

    def __init__(self):
        super().__init__()
        self.recording = None

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        if (self.recording is not None and direction == FrameDirection.DOWNSTREAM
                and isinstance(frame, OutputAudioRawFrame)):
            if frame.sample_rate != _RATE or frame.num_channels != 1:
                raise ValueError('recording output must be 8000 Hz mono PCM')
            self.recording.write_output(frame.audio)
        await self.push_frame(frame, direction)
