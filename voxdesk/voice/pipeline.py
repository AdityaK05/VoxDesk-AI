import time
from dataclasses import dataclass

from . import RATE, TurnError
from .conversation import Conversation
from .metrics import peak_mib, timed
from .vad import Segmenter


@dataclass(frozen=True)
class CompletedTurn:
    heard: str
    spoken: str
    metrics: dict


class VoiceSession:
    def __init__(self, devices, detector, stt, llm, tts, *, language=None, low_memory=False):
        self.devices, self.detector, self.stt, self.llm, self.tts = devices, detector, stt, llm, tts
        self.language, self.low_memory = language, low_memory
        self.dialogue = Conversation()

    def listen(self, idle_seconds):
        segmenter = Segmenter()
        self.detector.reset()
        with self.devices.microphone() as blocks:
            deadline = time.perf_counter() + idle_seconds
            for block in blocks:
                result = segmenter.feed(block, self.detector.speech(block))
                now = time.perf_counter()
                if result:
                    return result, now
                if not segmenter.active and now >= deadline:
                    return None
        return None

    def turn(self, idle_seconds=15):
        metrics = {'python_peak_before_mib': peak_mib(), 'vad': type(self.detector).__name__,
                   'ollama_model': self.llm.model, 'language_mode': self.language or 'auto'}
        recording = self.listen(idle_seconds)
        if not recording:
            return None
        segment, endpoint = recording
        if segment.capped:
            raise TurnError('Utterance reached the 20-second limit; please try a shorter request.')
        speech_end = endpoint - segment.trailing_seconds
        try:
            transcript = timed(metrics, 'stt', self.stt.transcribe, segment.pcm, self.language)
        finally:
            if self.low_memory:
                self.stt.release()
        language = self.language or transcript.language
        messages = self.dialogue.messages(transcript.text, language)
        self.tts.validate(language)
        reply = timed(metrics, 'llm', self.llm.chat, messages)
        try:
            audio = timed(metrics, 'tts', self.tts.synthesize, reply, language)
        finally:
            if self.low_memory:
                self.tts.release()
        submitted = self.devices.play(audio)
        finished = time.perf_counter()
        self.dialogue.delivered(transcript.text, reply)
        metrics.update(self.llm.stats)
        metrics.update(language=language, language_probability=None if self.language else transcript.probability,
                       utterance_seconds=round(len(segment.pcm) / (2 * RATE), 3),
                       endpoint_delay_ms=round(segment.trailing_seconds * 1000, 1), reply_audio_seconds=round(audio.seconds, 3),
                       end_to_output_submit_ms=round((submitted - speech_end) * 1000, 1),
                       end_to_playback_done_ms=round((finished - speech_end) * 1000, 1),
                       python_peak_mib=peak_mib(), ollama_loaded_model_mib=self.llm.model_mib())
        return CompletedTurn(transcript.text, reply, metrics)