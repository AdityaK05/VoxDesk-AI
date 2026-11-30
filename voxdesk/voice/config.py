import os
from importlib import metadata
from pathlib import Path

from . import VoiceError
from .audio import SoundDevices
from .conversation import LANGUAGES
from .llm import Ollama
from .stt import WhisperSTT
from .tts import EspeakTTS, PiperTTS
from .vad import EnergyVad, SileroVad


def _integer(name, default, low, high):
    value = os.getenv(name, str(default))
    if not value.isdecimal() or not low <= int(value) <= high:
        raise VoiceError(f'{name} must be a whole number between {low} and {high}.')
    return int(value)


def _path(name):
    value = os.getenv(name)
    return Path(value).expanduser() if value else None


class Settings:
    def __init__(self):
        self.whisper = _path('VOXDESK_WHISPER_DIR')
        self.silero = _path('VOXDESK_SILERO_ONNX')
        self.voices = {code: _path('VOXDESK_PIPER_' + code.upper()) for code in LANGUAGES}
        self.model = os.getenv('VOXDESK_OLLAMA_MODEL', 'qwen3:0.6b')
        self.lang = os.getenv('VOXDESK_LANGUAGE', 'auto')
        self.vad = os.getenv('VOXDESK_VAD', 'silero' if self.silero else 'energy')
        self.tts = os.getenv('VOXDESK_TTS', 'piper')
        for value, name, choices in ((self.lang, 'LANGUAGE', ('auto', *LANGUAGES)),
                                     (self.vad, 'VAD', ('energy', 'silero')), (self.tts, 'TTS', ('piper', 'espeak'))):
            if value not in choices:
                raise VoiceError(f'VOXDESK_{name} must be one of {", ".join(choices)}.')
        self.language = None if self.lang == 'auto' else self.lang
        self.low_memory = bool(_integer('VOXDESK_LOW_MEMORY', 0, 0, 1))

    def detector(self):
        if self.vad == 'energy':
            return EnergyVad(_integer('VOXDESK_ENERGY_FLOOR', 220, 1, 16000))
        detector = SileroVad(self.silero)
        detector.load()
        return detector

    def devices(self):
        return SoundDevices(os.getenv('VOXDESK_INPUT_DEVICE'), os.getenv('VOXDESK_OUTPUT_DEVICE'),
                            _integer('VOXDESK_INPUT_CHANNELS', 1, 1, 2))

    def recognizer(self):
        return WhisperSTT(self.whisper, _integer('VOXDESK_STT_THREADS', 2, 1, 4))

    def chat(self):
        return Ollama(self.model, _integer('VOXDESK_OLLAMA_TIMEOUT', 35, 1, 120), low_memory=self.low_memory)

    def speaker(self):
        return EspeakTTS() if self.tts == 'espeak' else PiperTTS(self.voices)

    def inventory(self):
        packages = {}
        for name in ('sounddevice', 'numpy', 'faster-whisper', 'ctranslate2', 'onnxruntime', 'piper-tts', 'audioop-lts'):
            try:
                packages[name] = metadata.version(name)
            except metadata.PackageNotFoundError:
                packages[name] = None
        return {'packages': packages, 'whisper_directory_exists': bool(self.whisper and self.whisper.is_dir()),
                'vad': self.vad, 'silero_file_exists': bool(self.silero and self.silero.is_file()), 'tts': self.tts,
                'voice_pairs_present': {key: bool(path and path.is_file() and Path(str(path) + '.json').is_file())
                                        for key, path in self.voices.items()},
                'ollama_model': self.model, 'language': self.lang, 'audio_and_inference': 'not tested'}