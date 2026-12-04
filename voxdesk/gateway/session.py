import asyncio
import contextlib
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime

from . import GatewayError, SocketClosed
from .ari import AriClient
from .rtp import RATE_8K, InboundStream, Pacer, RtpPacket, pcm16_to_ulaw, ulaw_to_pcm16
from ..calls import add_transcript, record_call
from ..database import open_database
from ..voice import FRAME, RATE, TurnError, VoiceError
from ..voice.audio import Converter
from ..voice.conversation import Conversation
from ..voice.metrics import peak_mib, write_metrics
from ..voice.vad import Segmenter

PACKET_SECONDS = 0.02


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec='seconds').replace('+00:00', 'Z')


@dataclass
class Engines:
    """Already-validated local services shared by consecutive calls."""
    detector_factory: object
    stt: object
    llm: object
    tts: object
    language: str | None = None
    greeting: str = 'Hello, this is the clinic assistant. How can I help you today?'
    farewell: str = 'Thank you for calling. Goodbye.'
    apology: str = "Sorry, I didn't catch that. Could you say it again?"
    transfer_fail: str = 'Sorry, our receptionist is unavailable right now. I can keep helping or take a message.'

    def default_language(self) -> str:
        return self.language or 'en'


@dataclass
class CallSession:
    channel_id: str
    caller: str
    started_at: str = field(default_factory=_now)
    language: str = 'en'
    status: str = 'setting-up'
    turns: int = 0
    bridge_id: str | None = None
    external_id: str | None = None
    seen_channels: set = field(default_factory=set)
    external_ready: asyncio.Future = field(default_factory=lambda: asyncio.get_running_loop().create_future())
    dialogue: Conversation = field(default_factory=Conversation)
    pacer: Pacer = field(default_factory=Pacer)
    inbound: InboundStream = field(default_factory=InboundStream)
    transcript: list = field(default_factory=list)
    transferred: tuple | None = None
    transfer_failed: str | None = None
    task: asyncio.Task | None = None


class _RtpReceiver(asyncio.DatagramProtocol):
    def __init__(self):
        self.queue = asyncio.Queue(maxsize=256)

    def datagram_received(self, data, _address):
        with contextlib.suppress(asyncio.QueueFull):
            self.queue.put_nowait(data)


class Gateway:
    """One concurrent AI call between the local PBX and the local voice services."""

    def __init__(self, ari: AriClient, engines: Engines, db_path, *, metrics_path=None,
                 idle_seconds=25, turn_timeout=45, save_transcripts=False, status_path=None, log=print):
        self.ari, self.engines, self.db_path = ari, engines, db_path
        self.metrics_path, self.idle_seconds, self.turn_timeout = metrics_path, idle_seconds, turn_timeout
        self.save_transcripts, self.status_path = save_transcripts, status_path
        self.log = log
        self.session: CallSession | None = None
        self.completed = 0
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix='voxdesk-inference')

    async def run(self, *, calls=0):
        events = await self.ari.events()
        self.log('ARI event stream connected; waiting for calls to extension 6000.')
        try:
            while not calls or self.completed < calls:
                try:
                    event = json.loads(await events.receive_text())
                except SocketClosed:
                    if calls and self.completed >= calls:
                        break
                    raise
                await self.dispatch(event)
        finally:
            if self.session and self.session.task:
                self.session.task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self.session.task
            await events.close()
            self.worker.shutdown(wait=False, cancel_futures=True)

    async def dispatch(self, event):
        kind, channel = event.get('type'), event.get('channel') or {}
        channel_id = channel.get('id', '')
        if kind == 'StasisStart':
            if event.get('args', [None])[:1] == ['receptionist']:
                if self.session is not None:
                    await self._reject_busy(channel)
                else:
                    session = CallSession(channel_id, (channel.get('caller') or {}).get('number') or 'unknown',
                                          language=self.engines.default_language())
                    self.session = session
                    session.task = asyncio.create_task(self.attend(session))
            elif self.session is not None:
                # The external channel's event can arrive before its creation response.
                self.session.seen_channels.add(channel_id)
                if channel_id == self.session.external_id and not self.session.external_ready.done():
                    self.session.external_ready.set_result(True)
        elif kind == 'StasisEnd' and self.session and channel_id == self.session.channel_id:
            self.session.status = 'caller-hung-up'
            task = self.session.task
            if task and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    async def _reject_busy(self, channel):
        moment = _now()
        with contextlib.suppress(GatewayError):
            await self.ari.hangup(channel.get('id', ''), 'busy')
        self._record(caller=(channel.get('caller') or {}).get('number') or 'unknown', started_at=moment,
                     ended_at=moment, language='na', turns=0, outcome='busy')
        self.log('Second simultaneous call rejected as busy.')

    async def attend(self, session: CallSession):
        loop = asyncio.get_running_loop()
        transport = None
        outcome = 'failed'
        begin = getattr(self.engines.llm, 'begin_call', None)
        if callable(begin):
            begin(session.caller)
        try:
            await self.ari.answer(session.channel_id)
            self._status(session, 'active')
            session.bridge_id = await self.ari.create_bridge()
            await self.ari.add_to_bridge(session.bridge_id, session.channel_id)
            transport, receiver = await loop.create_datagram_endpoint(
                _RtpReceiver, local_addr=('127.0.0.1', 0))
            port = transport.get_extra_info('sockname')[1]
            session.external_id = await self.ari.external_media(f'127.0.0.1:{port}')
            if session.external_id in session.seen_channels and not session.external_ready.done():
                session.external_ready.set_result(True)
            await asyncio.wait_for(session.external_ready, 10)
            await self.ari.add_to_bridge(session.bridge_id, session.external_id)
            address = await self.ari.channel_variable(session.external_id, 'UNICASTRTP_LOCAL_ADDRESS')
            rtp_port = int(await self.ari.channel_variable(session.external_id, 'UNICASTRTP_LOCAL_PORT'))
            await self.converse(session, transport, receiver.queue, (address, rtp_port))
            outcome = 'completed'
        except asyncio.CancelledError:
            outcome = 'completed' if session.turns else 'abandoned'
        except (GatewayError, VoiceError, TimeoutError) as error:
            self.log(f'Call failed: {error}')
        finally:
            session.status = 'cleaning-up'
            if transport:
                transport.close()
            closers = [self.ari.hangup(session.external_id or ''), self.ari.destroy_bridge(session.bridge_id or '')]
            if not session.transferred:
                closers.insert(1, self.ari.hangup(session.channel_id))
            for closing in closers:
                with contextlib.suppress(GatewayError):
                    await asyncio.shield(closing)
            reason = session.transferred[1] if session.transferred else session.transfer_failed
            record = self._record(caller=session.caller, started_at=session.started_at, ended_at=_now(),
                                  language=session.language, turns=session.turns, outcome=outcome,
                                  intent=getattr(self.engines.llm, 'primary_intent', None),
                                  transferred_to=session.transferred and session.transferred[0],
                                  transfer_reason=reason,
                                  appointment_id=getattr(self.engines.llm, 'booked_appointment_id', None))
            if record and self.save_transcripts and session.transcript:
                try:
                    with open_database(self.db_path) as connection:
                        add_transcript(connection, record.id, session.transcript)
                except Exception as error:
                    self.log(f'Transcript not written: {error}')
            self._emit({'event': 'call-summary', 'outcome': outcome, 'turns': session.turns,
                        'language': session.language, 'transferred': bool(session.transferred),
                        **session.inbound.stats})
            self._status(None, 'idle')
            self.session = None
            self.completed += 1

    async def converse(self, session, transport, queue, destination):
        session.status = 'in-conversation'
        await self.speak(session, transport, destination, self.engines.greeting, session.language, queue=queue)
        while True:
            segment = await self.collect_segment(session, queue)
            if segment is None:
                await self.speak(session, transport, destination, self.engines.farewell, session.language, queue=queue)
                return
            metrics = {'turn': session.turns + 1, 'utterance_seconds': round(len(segment.pcm) / (2 * RATE), 3),
                       'endpoint_delay_ms': round(segment.trailing_seconds * 1000, 1)}
            speech_end = time.perf_counter() - segment.trailing_seconds
            try:
                transcript = await self.blocking(metrics, 'stt', self.engines.stt.transcribe,
                                                 segment.pcm, self.engines.language)
                language = self.engines.language or transcript.language
                messages = session.dialogue.messages(transcript.text, language)
                self.engines.tts.validate(language)
                reply = await self.blocking(metrics, 'llm', self.engines.llm.chat, messages)
                session.language = language
            except TurnError as error:
                self._emit({'event': 'turn-retry', 'reason': type(error).__name__})
                await self.speak(session, transport, destination, self.engines.apology, session.language, queue=queue)
                continue
            await self.speak(session, transport, destination, reply, language, queue=queue, metrics=metrics)
            metrics['end_to_playback_done_ms'] = round((time.perf_counter() - speech_end) * 1000, 1)
            metrics['python_peak_mib'] = peak_mib()
            session.dialogue.delivered(transcript.text, reply)
            session.turns += 1
            if self.save_transcripts:
                session.transcript.append((session.turns, transcript.text, reply, language))
            self._emit({'event': 'turn', 'language': language, **metrics})
            self._status(session, 'in-conversation')
            take = getattr(self.engines.llm, 'take_transfer', None)
            handoff = take() if callable(take) else None
            if handoff and await self._handoff(session, transport, destination, queue, handoff):
                return

    async def _handoff(self, session, transport, destination, queue, handoff) -> bool:
        extension, reason = handoff
        try:
            await self.ari.continue_to_extension(session.channel_id, extension)
        except GatewayError as error:
            session.transfer_failed = f'{reason} (extension {extension} unavailable)'
            self._emit({'event': 'transfer-failed', 'extension': extension})
            self.log(f'Transfer to {extension} failed: {error}')
            await self.speak(session, transport, destination, self.engines.transfer_fail,
                             session.language, queue=queue)
            return False
        session.transferred = (extension, reason)
        self._emit({'event': 'transferred', 'extension': extension})
        return True

    async def collect_segment(self, session, queue):
        segmenter, detector = Segmenter(), self.engines.detector_factory()
        upsampler = Converter(RATE_8K, RATE)
        residual = b''
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.idle_seconds
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0 and not segmenter.active:
                return None
            try:
                datagram = await asyncio.wait_for(queue.get(), max(remaining, 0.05))
            except TimeoutError:
                if not segmenter.active:
                    return None
                continue
            try:
                payload = session.inbound.feed(RtpPacket.decode(datagram))
            except GatewayError:
                continue
            residual += upsampler.convert(ulaw_to_pcm16(payload))
            while len(residual) >= FRAME * 2:
                block, residual = residual[:FRAME * 2], residual[FRAME * 2:]
                segment = segmenter.feed(block, detector.speech(block))
                if segment and not segment.capped:
                    return segment
                if segment:
                    self._emit({'event': 'turn-retry', 'reason': 'utterance-too-long'})
                    deadline = loop.time() + self.idle_seconds

    async def speak(self, session, transport, destination, text, language, *, queue=None, metrics=None):
        record = metrics if metrics is not None else {}
        audio = await self.blocking(record, 'tts', self.engines.tts.synthesize, text, language)
        ulaw = pcm16_to_ulaw(Converter(audio.rate, RATE_8K, audio.channels).convert(audio.pcm))
        if metrics is not None:
            metrics['reply_audio_seconds'] = round(len(ulaw) / RATE_8K, 3)
        loop = asyncio.get_running_loop()
        next_at = loop.time()
        for datagram in session.pacer.packets(ulaw):
            transport.sendto(datagram, destination)
            next_at += PACKET_SECONDS
            await asyncio.sleep(max(0.0, next_at - loop.time()))
        # Half-duplex: discard anything received while the reply was playing.
        while queue is not None and not queue.empty():
            queue.get_nowait()

    async def blocking(self, metrics, stage, operation, *args):
        loop = asyncio.get_running_loop()
        started = loop.time()
        result = await asyncio.wait_for(loop.run_in_executor(self.worker, operation, *args), self.turn_timeout)
        metrics[stage + '_ms'] = round((loop.time() - started) * 1000, 1)
        return result

    def _record(self, **fields):
        try:
            with open_database(self.db_path) as connection:
                return record_call(connection, **fields)
        except Exception as error:
            self.log(f'Call record not written: {error}')
            return None

    def _status(self, session, state):
        if not self.status_path:
            return
        snapshot = {'state': state, 'updated_at': _now()}
        if session is not None:
            snapshot.update(caller=session.caller, language=session.language, turns=session.turns,
                            started_at=session.started_at, status=session.status)
            if self.save_transcripts and session.transcript:
                turn, heard, spoken, language = session.transcript[-1]
                snapshot['last_turn'] = {'turn': turn, 'heard': heard, 'spoken': spoken, 'language': language}
        try:
            temporary = str(self.status_path) + '.tmp'
            descriptor = os.open(temporary, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
            with os.fdopen(descriptor, 'w', encoding='utf-8') as output:
                json.dump(snapshot, output)
            os.replace(temporary, self.status_path)
        except OSError as error:
            self.log(f'Status not written: {error}')

    def _emit(self, record):
        if self.metrics_path:
            try:
                write_metrics(self.metrics_path, record)
            except OSError as error:
                self.log(f'Metrics not written: {error}')
