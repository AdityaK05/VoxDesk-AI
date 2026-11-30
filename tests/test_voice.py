import io
import importlib.util
import json
import struct
import threading
import time
import unittest
import wave
from contextlib import contextmanager, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from voxdesk.voice import FRAME, RATE, TurnError, VoiceError
from voxdesk.voice.__main__ import main
from voxdesk.voice.audio import Audio, Converter, SoundDevices, frames, mono16, read_wav, save_wav, wav_bytes
from voxdesk.voice.conversation import Conversation
from voxdesk.voice.llm import Ollama
from voxdesk.voice.metrics import accuracy
from voxdesk.voice.pipeline import VoiceSession
from voxdesk.voice.stt import Transcript, WhisperSTT
from voxdesk.voice.tts import PiperTTS
from voxdesk.voice.vad import EnergyVad, Segmenter, SileroVad


QUIET = bytes(FRAME * 2)
LOUD = (2200).to_bytes(2, 'little', signed=True) * FRAME


class VadTests(unittest.TestCase):
    def test_click_is_ignored_and_preroll_keeps_first_syllable(self):
        detector = EnergyVad()
        segmenter = Segmenter(onset=2, pre_roll=3, silence=3, max_frames=12)
        found = [result for block in (LOUD, QUIET, QUIET, QUIET, LOUD, LOUD, QUIET, QUIET, QUIET)
                 if (result := segmenter.feed(block, detector.speech(block)))]
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].pcm, QUIET + LOUD * 2 + QUIET * 2)
        self.assertEqual(found[0].trailing_seconds, 3 * FRAME / RATE)
        self.assertFalse(found[0].capped)

    def test_continuous_input_is_bounded_and_can_start_another_turn(self):
        segmenter = Segmenter(onset=2, pre_roll=3, silence=3, max_frames=5)
        found = [result for _ in range(10) if (result := segmenter.feed(LOUD, True))]
        self.assertEqual([len(item.pcm) for item in found], [len(LOUD) * 5] * 2)
        self.assertTrue(all(item.capped for item in found))
        with self.assertRaises(ValueError):
            segmenter.feed(b'partial', False)


class AudioTests(unittest.TestCase):
    @unittest.skipUnless(importlib.util.find_spec('audioop'), 'PCM rate conversion needs audioop-lts on Python 3.13+')
    def test_device_rate_conversion_is_independent_of_chunk_boundaries(self):
        for rate in (44100, 48000):
            stereo = struct.pack('<hh', 2000, 0) * rate
            expected = mono16(Audio(stereo, rate, 2))
            converter = Converter(rate, RATE, 2)
            streamed = b''.join(converter.convert(stereo[offset:offset + 548]) for offset in range(0, len(stereo), 548))
            self.assertEqual(streamed, expected)
            self.assertLessEqual(abs(len(streamed) // 2 - RATE), 1)
            self.assertAlmostEqual(struct.unpack('<h', streamed[-2:])[0], 1000, delta=2)

    def test_wav_roundtrip_preserves_native_voice_rate_and_refuses_overwrite(self):
        sound = Audio(LOUD * 8, 22050)
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / 'test.wav'
            save_wav(path, sound)
            self.assertEqual(read_wav(path), sound)
            with self.assertRaises(FileExistsError):
                save_wav(path, sound)
        with self.assertRaisesRegex(VoiceError, 'truncated'):
            read_wav(io.BytesIO(wav_bytes(sound)[:-4]))

    def test_missing_converter_is_actionable(self):
        with patch.dict('sys.modules', {'audioop': None}), self.assertRaisesRegex(VoiceError, 'audioop-lts'):
            Converter(48000, 16000).convert(LOUD)

    def test_framing_keeps_residual_samples_between_reads(self):
        data = LOUD + QUIET + b'\x01\x00'
        self.assertEqual(list(frames((data[:91], data[91:]), pad=True)), [LOUD, QUIET, b'\x01\x00' + QUIET[2:]])

    @unittest.skipUnless(importlib.util.find_spec('audioop'), 'device conversion needs audioop-lts on Python 3.13+')
    def test_device_adapter_closes_input_and_writes_stereo_at_native_output_rate(self):
        driver = MagicMock()
        driver.PortAudioError = OSError
        driver.query_devices.return_value = {'default_samplerate': 48000}
        input_stream = driver.RawInputStream.return_value.__enter__.return_value
        input_stream.read.side_effect = lambda count: (struct.pack('<hh', 2000, 0) * count, False)
        driver.check_output_settings.side_effect = OSError('stereo only')
        output_stream = driver.RawOutputStream.return_value.__enter__.return_value
        devices = SoundDevices('1', '2', 2)
        with patch.object(devices, 'driver', return_value=driver):
            recorded = devices.record(1)
            driver.RawInputStream.return_value.__exit__.assert_called_once()
            self.assertEqual((recorded.rate, recorded.seconds), (16000, 1))
            devices.play(recorded)
        driver.RawOutputStream.assert_called_once_with(device=2, samplerate=48000, channels=2, dtype='int16')
        played = b''.join(call.args[0] for call in output_stream.write.call_args_list)
        self.assertAlmostEqual(len(played) / 4 / 48000, 1, places=3)
        left, right = struct.unpack('<hh', played[-4:])
        self.assertEqual(left, right)
        self.assertAlmostEqual(left, 1000, delta=1)
        driver.RawOutputStream.return_value.__exit__.assert_called_once()


class ModelAdapterTests(unittest.TestCase):
    def test_whisper_exhausts_lazy_segments_and_preserves_detected_language(self):
        recognizer = WhisperSTT(None)
        recognizer.model = Mock()
        info = SimpleNamespace(language='hi', language_probability=0.93)
        recognizer.model.transcribe.return_value = (iter(SimpleNamespace(text=text) for text in [' first', '', 'second ']), info)
        numpy = MagicMock()
        with patch.dict('sys.modules', {'numpy': numpy}):
            result = recognizer.transcribe(LOUD)
        self.assertEqual(result, Transcript('first second', 'hi', 0.93))
        numpy.frombuffer.assert_called_once_with(LOUD, dtype='<i2')
        options = recognizer.model.transcribe.call_args.kwargs
        self.assertIsNone(options['language'])
        self.assertFalse(options['vad_filter'])
        self.assertFalse(options['condition_on_previous_text'])

    def test_incomplete_snapshots_fail_before_optional_imports(self):
        with TemporaryDirectory() as temporary:
            folder = Path(temporary)
            with self.assertRaisesRegex(VoiceError, 'model.bin'):
                WhisperSTT(folder).load()
            with self.assertRaisesRegex(VoiceError, 'VOXDESK_SILERO_ONNX'):
                SileroVad(folder / 'missing.onnx').load()
            voice = folder / 'demo.onnx'
            voice.touch()
            with self.assertRaisesRegex(VoiceError, 'adjacent'):
                PiperTTS({'hi': voice}).validate('hi')
            Path(str(voice) + '.json').write_text(json.dumps({'language': {'code': 'en_US'}}))
            with self.assertRaisesRegex(VoiceError, 'Expected.*hi'):
                PiperTTS({'hi': voice}).validate('hi')

    def test_piper_adapter_uses_one_voice_and_preserves_wav_rate(self):
        loads = []

        class FixtureVoice:
            @classmethod
            def load(cls, path, *, config_path, use_cuda):
                self.assertFalse(use_cuda)
                loads.append(path)
                return cls()

            def synthesize_wav(self, text, wav: wave.Wave_write):
                wav.setparams((1, 2, 22050, 0, 'NONE', 'not compressed'))
                wav.writeframes(LOUD)

        with TemporaryDirectory() as temporary, patch.dict('sys.modules', {'piper': SimpleNamespace(PiperVoice=FixtureVoice)}):
            path = Path(temporary) / 'demo.onnx'
            path.touch()
            Path(str(path) + '.json').write_text('{"language":{"code":"en_US"}}')
            service = PiperTTS({'en': path})
            for text in ('First', 'Second'):
                self.assertEqual(service.synthesize(text, 'en'), Audio(LOUD, 22050))
            self.assertEqual(loads, [path])


class OllamaTests(unittest.TestCase):
    def fixture(self, records):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                requests.append((self.path, payload))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(records[self.path]).encode())

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        return Ollama(port=server.server_port), requests

    def test_follow_up_is_sent_as_bounded_chat_history(self):
        service, requests = self.fixture({'/api/show': {'details': {'format': 'gguf'}},
                                          '/api/chat': {'done': True, 'message': {'content': ' Which date? '}}})
        dialogue = Conversation()
        dialogue.delivered('A dental checkup.', 'Which date?')
        self.assertEqual(service.chat(dialogue.messages('Tomorrow.', 'en')), 'Which date?')
        self.assertEqual([path for path, _ in requests], ['/api/show', '/api/chat'])
        body = requests[1][1]
        self.assertEqual([item['content'] for item in body['messages'][1:]], ['A dental checkup.', 'Which date?', 'Tomorrow.'])
        self.assertFalse(body['stream'])
        self.assertFalse(body['think'])
        for number in range(8):
            dialogue.delivered(str(number), 'reply')
        self.assertEqual(len(dialogue.messages('next', 'hi')), 8)
        self.assertIn('Hindi', dialogue.messages('next', 'hi')[0]['content'])

    def test_cloud_alias_is_refused_before_any_transcript_is_transmitted(self):
        service, requests = self.fixture({'/api/show': {'details': {'format': 'gguf'}, 'remote_host': 'remote.invalid'}})
        with self.assertRaisesRegex(VoiceError, 'remote'):
            service.chat(Conversation().messages('Private utterance', 'en'))
        self.assertEqual([path for path, _ in requests], ['/api/show'])
        self.assertNotIn('Private utterance', str(requests))

    def test_empty_reply_and_timeout_are_not_spoken_as_success(self):
        service, _ = self.fixture({'/api/show': {'details': {'format': 'gguf'}}, '/api/chat': {'done': True}})
        with self.assertRaisesRegex(VoiceError, 'speakable'):
            service.chat([])
        with patch('http.client.HTTPConnection.request', side_effect=TimeoutError), self.assertRaisesRegex(VoiceError, 'timed out'):
            service.request('/api/show', {'model': service.model})


class ConversationLoopTests(unittest.TestCase):
    def session(self):
        devices, stt, llm, tts = Mock(), Mock(), Mock(), Mock()
        microphone_open = []

        @contextmanager
        def capture():
            microphone_open.append(True)
            try:
                yield iter([LOUD] * 8 + [QUIET] * 18)
            finally:
                microphone_open.pop()

        def play(audio):
            self.assertFalse(microphone_open)
            self.assertGreater(audio.seconds, 0)
            return time.perf_counter()

        devices.microphone, devices.play = capture, Mock(side_effect=play)
        stt.transcribe.side_effect = [Transcript('I want an appointment.', 'en', 0.9),
                                      Transcript('A dental checkup.', 'en', 0.92)]
        llm.chat.side_effect = ['What type of appointment?', 'What date would work?']
        llm.model, llm.stats = 'fixture', {}
        llm.model_mib.return_value = None
        tts.synthesize.return_value = Audio(LOUD * 8, 22050)
        return VoiceSession(devices, EnergyVad(), stt, llm, tts, low_memory=True)

    def test_two_turns_preserve_only_delivered_history_and_emit_content_free_metrics(self):
        session = self.session()
        first, second = session.turn(), session.turn()
        self.assertIn(first.spoken, str(session.llm.chat.call_args.args[0]))
        self.assertEqual(second.spoken, 'What date would work?')
        self.assertEqual(session.stt.release.call_count, 2)
        self.assertEqual(session.tts.release.call_count, 2)
        self.assertGreaterEqual(second.metrics['end_to_playback_done_ms'], second.metrics['end_to_output_submit_ms'])
        self.assertNotIn('dental', json.dumps(second.metrics))

    def test_no_delivered_turn_on_playback_error_or_silence(self):
        session = self.session()
        session.devices.play.side_effect = VoiceError('device disconnected')
        with self.assertRaisesRegex(VoiceError, 'disconnected'):
            session.turn()
        self.assertFalse(session.dialogue.history)
        @contextmanager
        def silent_input():
            yield iter([QUIET] * 30)
        session.devices.microphone = silent_input
        self.assertIsNone(session.turn())
        self.assertEqual(session.llm.chat.call_count, 1)

    def test_timeout_does_not_commit_a_turn_and_next_utterance_can_succeed(self):
        session = self.session()
        session.llm.chat.side_effect = [TurnError('timed out'), 'Which date?']
        with self.assertRaises(TurnError):
            session.turn()
        self.assertEqual(session.turn().spoken, 'Which date?')
        self.assertEqual(list(session.dialogue.history), [('A dental checkup.', 'Which date?')])

    def test_accuracy_counts_insertions_and_retains_indic_marks(self):
        self.assertEqual(accuracy('Hello, desk!', 'hello at desk')['wer'], 0.5)
        self.assertEqual(accuracy('\u0926\u093f\u0928', '\u0926\u0940\u0928')['word_edits'], 1)
        self.assertEqual(accuracy('Hello', 'HELLO!')['cer'], 0)


class VoiceCommandTests(unittest.TestCase):
    def test_doctor_is_passive_and_does_not_load_model_backends(self):
        output = io.StringIO()
        with patch.dict('os.environ', {}, clear=True), redirect_stdout(output):
            self.assertEqual(main(['doctor']), 0)
        report = json.loads(output.getvalue())
        self.assertEqual(report['audio_and_inference'], 'not tested')
        self.assertEqual(report['voice_pairs_present'], {'en': False, 'hi': False, 'kn': False})

    def test_file_vad_command_with_real_pcm_and_private_metrics(self):
        with TemporaryDirectory() as temporary, patch.dict('os.environ', {'VOXDESK_VAD': 'energy'}, clear=True):
            sample, log = Path(temporary) / 'sample.wav', Path(temporary) / 'metrics.jsonl'
            save_wav(sample, Audio(QUIET * 4 + LOUD * 10 + QUIET * 20, RATE))
            with redirect_stdout(io.StringIO()):
                self.assertEqual(main(['--metrics', str(log), 'vad', str(sample)]), 0)
            record = json.loads(log.read_text())
            self.assertEqual(record['utterances'], 1)
            self.assertGreater(record['segment_seconds'][0], 0.3)