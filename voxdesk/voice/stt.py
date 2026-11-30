from dataclasses import dataclass
from pathlib import Path

from . import TurnError, VoiceError


@dataclass(frozen=True)
class Transcript:
    text: str
    language: str
    probability: float


class WhisperSTT:
    def __init__(self, directory: Path | None, threads=2):
        self.directory, self.threads = directory, threads
        self.model = None

    def validate(self):
        if not self.directory or not self.directory.is_dir():
            raise VoiceError('Set VOXDESK_WHISPER_DIR to a local multilingual Faster-Whisper tiny or base directory.')
        for name in ('model.bin', 'config.json', 'tokenizer.json'):
            if not (self.directory / name).is_file():
                raise VoiceError(f'Incomplete offline Whisper snapshot: missing {name}. No download attempted.')

    def release(self):
        self.model = None

    def load(self):
        if self.model is not None:
            return
        self.validate()
        import ctranslate2
        from faster_whisper import WhisperModel
        if 'int8' not in ctranslate2.get_supported_compute_types('cpu'):
            raise VoiceError('This CTranslate2 CPU build does not report int8 support. Check the native ARM64 wheel.')
        model = WhisperModel(str(self.directory), device='cpu', compute_type='int8', cpu_threads=self.threads,
                             num_workers=1, local_files_only=True)
        if not model.model.is_multilingual:
            raise VoiceError('This is an English-only Whisper model; select multilingual tiny or base (not .en).')
        self.model = model

    def transcribe(self, pcm: bytes, language=None) -> Transcript:
        self.load()
        import numpy as np
        audio = np.frombuffer(pcm, dtype='<i2').astype('float32') / 32768.0
        segments, info = self.model.transcribe(audio, language=language, task='transcribe', beam_size=1,
                                              best_of=1, temperature=0.0, vad_filter=False,
                                              condition_on_previous_text=False, word_timestamps=False)
        text = ' '.join(segment.text.strip() for segment in segments if segment.text.strip())
        if not text:
            raise TurnError('No transcription; check microphone level or try a longer utterance.')
        return Transcript(text, info.language, info.language_probability)