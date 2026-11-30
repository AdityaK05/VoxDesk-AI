import io
import os
import time
import wave
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import islice
from pathlib import Path

from . import FRAME, RATE, VoiceError


@dataclass(frozen=True)
class Audio:
    pcm: bytes
    rate: int
    channels: int = 1

    @property
    def seconds(self):
        return len(self.pcm) / (2 * self.rate * self.channels)


def read_wav(source) -> Audio:
    with wave.open(str(source) if isinstance(source, Path) else source, 'rb') as wav:
        rate, channels, count = wav.getframerate(), wav.getnchannels(), wav.getnframes()
        if (wav.getsampwidth() != 2 or wav.getcomptype() != 'NONE' or channels not in (1, 2)
                or not 8000 <= rate <= 192000 or not 0 < count <= rate * 90):
            raise VoiceError('Expected a nonempty mono/stereo PCM16 WAV, at most 90 seconds.')
        pcm = wav.readframes(count)
        if len(pcm) != count * channels * 2:
            raise VoiceError('WAV audio is truncated.')
    return Audio(pcm, rate, channels)


def wav_bytes(audio: Audio) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, 'wb') as wav:
        wav.setparams((audio.channels, 2, audio.rate, 0, 'NONE', 'not compressed'))
        wav.writeframes(audio.pcm)
    return buffer.getvalue()


def save_wav(path: Path, audio: Audio) -> None:
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, 'wb') as output:
        output.write(wav_bytes(audio))


def _pcm_ops():
    try:
        import audioop
    except ImportError as error:
        raise VoiceError('PCM conversion requires audioop (or audioop-lts on Python 3.13+). See requirements-voice.txt.') from error
    return audioop


class Converter:
    def __init__(self, source_rate, target_rate, channels=1):
        self.source, self.target, self.channels = source_rate, target_rate, channels
        self.state = None

    def convert(self, pcm: bytes) -> bytes:
        if self.source == self.target and self.channels == 1:
            return pcm
        audioop = _pcm_ops()
        if self.channels == 2:
            pcm = audioop.tomono(pcm, 2, 0.5, 0.5)
        if self.source != self.target:
            pcm, self.state = audioop.ratecv(pcm, 2, 1, self.source, self.target, self.state,
                                              1, int(self.source > self.target))
        return pcm


def mono16(audio: Audio) -> bytes:
    return Converter(audio.rate, RATE, audio.channels).convert(audio.pcm)


def frames(chunks, *, pad=False):
    remainder = b''
    size = FRAME * 2
    for chunk in chunks:
        data = remainder + chunk
        end = len(data) // size * size
        for offset in range(0, end, size):
            yield data[offset:offset + size]
        remainder = data[end:]
    if pad and remainder:
        yield remainder.ljust(size, b'\0')


def _device(value):
    return int(value) if value and str(value).isdecimal() else value or None


class SoundDevices:
    def __init__(self, input_device=None, output_device=None, input_channels=1):
        self.input, self.output = _device(input_device), _device(output_device)
        self.channels = input_channels

    @staticmethod
    def driver():
        try:
            import sounddevice
            return sounddevice
        except (ImportError, OSError) as error:
            raise VoiceError('Microphone/playback needs sounddevice and PortAudio. See the voice runbook.') from error

    @contextmanager
    def microphone(self):
        driver = self.driver()
        try:
            rate = int(driver.query_devices(self.input, 'input')['default_samplerate'])
            converter = Converter(rate, RATE, self.channels)
            with driver.RawInputStream(device=self.input, samplerate=rate, channels=self.channels, dtype='int16') as stream:
                def chunks():
                    while True:
                        block, overflow = stream.read(max(1, rate // 50))
                        if overflow:
                            raise VoiceError('Microphone overflow; discarded this turn. Close competing audio apps.')
                        yield converter.convert(bytes(block))
                yield frames(chunks())
        except driver.PortAudioError as error:
            raise VoiceError(f'Microphone error: {error}. Check device ID and microphone permission.') from error

    def record(self, seconds: int) -> Audio:
        samples = seconds * RATE
        with self.microphone() as blocks:
            pcm = b''.join(islice(blocks, (samples + FRAME - 1) // FRAME))
        return Audio(pcm[:samples * 2], RATE)

    def play(self, audio: Audio) -> float:
        driver = self.driver()
        try:
            info = driver.query_devices(self.output, 'output')
            rate = int(info['default_samplerate'])
            try:
                driver.check_output_settings(device=self.output, samplerate=rate, channels=1, dtype='int16')
                channels = 1
            except driver.PortAudioError:
                channels = 2
            pcm = Converter(audio.rate, rate, audio.channels).convert(audio.pcm)
            if channels == 2:
                pcm = _pcm_ops().tostereo(pcm, 2, 1, 1)
            with driver.RawOutputStream(device=self.output, samplerate=rate, channels=channels, dtype='int16') as stream:
                started = time.perf_counter()
                for offset in range(0, len(pcm), 4096 * channels):
                    stream.write(pcm[offset:offset + 4096 * channels])
            return started
        except driver.PortAudioError as error:
            raise VoiceError(f'Playback error: {error}. Check the selected output and volume.') from error