import math
import struct
from collections import deque
from dataclasses import dataclass

from . import FRAME, RATE, VoiceError


def rms(pcm: bytes) -> float:
    if not pcm:
        return 0.0
    return math.sqrt(sum(sample ** 2 for sample, in struct.iter_unpack('<h', pcm)) / (len(pcm) // 2))


class EnergyVad:
    def __init__(self, floor: int = 220):
        self.floor = floor
        self.noise = floor / 4

    def reset(self):
        self.noise = self.floor / 4

    def speech(self, pcm: bytes) -> bool:
        level = rms(pcm)
        if level >= max(self.floor, self.noise * 3):
            return True
        self.noise = 0.95 * self.noise + 0.05 * level
        return False


class SileroVad:
    def __init__(self, path):
        self.path = path
        self.session = None
        self.reset()

    def reset(self):
        self.state = self.context = None

    def load(self):
        if self.session is not None:
            return
        if not self.path or not self.path.is_file():
            raise VoiceError('Set VOXDESK_SILERO_ONNX to the local v5.1.2 silero_vad.onnx file.')
        import onnxruntime as ort
        options = ort.SessionOptions()
        options.intra_op_num_threads = options.inter_op_num_threads = 1
        session = ort.InferenceSession(str(self.path), sess_options=options, providers=['CPUExecutionProvider'])
        if {item.name for item in session.get_inputs()} != {'input', 'state', 'sr'}:
            raise VoiceError('Incompatible Silero graph; use the streaming ONNX file in the voice runbook.')
        self.session = session

    def speech(self, pcm: bytes) -> bool:
        self.load()
        import numpy as np
        if self.state is None:
            self.state = np.zeros((2, 1, 128), dtype='float32')
            self.context = np.zeros((1, 64), dtype='float32')
        block = np.frombuffer(pcm, dtype='<i2').reshape(1, FRAME).astype('float32') / 32768.0
        samples = np.concatenate((self.context, block), axis=1)
        probability, self.state = self.session.run(None, {'input': samples, 'state': self.state, 'sr': np.array(RATE, dtype='int64')})
        self.context = block[:, -64:]
        return probability.item() >= 0.5


@dataclass(frozen=True)
class Segment:
    pcm: bytes
    trailing_seconds: float
    capped: bool


class Segmenter:
    def __init__(self, *, onset=3, pre_roll=8, silence=18, max_frames=625):
        if not (1 <= onset <= pre_roll < max_frames and 1 <= silence < max_frames):
            raise ValueError('Invalid speech-segmentation window')
        self.onset, self.silence, self.limit = onset, silence, max_frames
        self.lead = deque(maxlen=pre_roll)
        self.active = []
        self.hits = self.quiet = 0

    def feed(self, pcm: bytes, voiced: bool) -> Segment | None:
        if len(pcm) != FRAME * 2:
            raise ValueError('VAD requires exactly 512 mono PCM16 samples')
        if not self.active:
            self.lead.append(pcm)
            self.hits = self.hits + 1 if voiced else 0
            if self.hits < self.onset:
                return None
            self.active = list(self.lead)
            self.lead.clear()
        else:
            self.active.append(pcm)
        self.quiet = 0 if voiced else self.quiet + 1
        capped = len(self.active) >= self.limit
        if self.quiet < self.silence and not capped:
            return None
        keep = len(self.active) - max(0, self.quiet - 2)
        segment = Segment(b''.join(self.active[:keep]), self.quiet * FRAME / RATE, capped)
        self.active.clear()
        self.hits = self.quiet = 0
        return segment