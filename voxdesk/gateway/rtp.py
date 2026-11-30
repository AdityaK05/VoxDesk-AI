import secrets
import struct
from dataclasses import dataclass

from . import GatewayError
from ..voice.audio import _pcm_ops

PCMU = 0
RATE_8K = 8000
SAMPLES_20MS = 160
ULAW_SILENCE = b'\xff'


def ulaw_to_pcm16(payload: bytes) -> bytes:
    return _pcm_ops().ulaw2lin(payload, 2)


def pcm16_to_ulaw(pcm: bytes) -> bytes:
    return _pcm_ops().lin2ulaw(pcm, 2)


@dataclass(frozen=True)
class RtpPacket:
    payload_type: int
    sequence: int
    timestamp: int
    ssrc: int
    payload: bytes
    marker: bool = False

    def encode(self) -> bytes:
        return struct.pack('!BBHII', 0x80, (self.payload_type & 0x7F) | (0x80 if self.marker else 0),
                           self.sequence & 0xFFFF, self.timestamp & 0xFFFFFFFF, self.ssrc) + self.payload

    @classmethod
    def decode(cls, datagram: bytes) -> 'RtpPacket':
        if len(datagram) < 12:
            raise GatewayError('Datagram is shorter than an RTP header.')
        first, second, sequence, timestamp, ssrc = struct.unpack('!BBHII', datagram[:12])
        if first >> 6 != 2:
            raise GatewayError('Unsupported RTP version.')
        offset = 12 + (first & 0x0F) * 4
        if first & 0x10:
            if len(datagram) < offset + 4:
                raise GatewayError('Truncated RTP header extension.')
            offset += 4 + struct.unpack('!H', datagram[offset + 2:offset + 4])[0] * 4
        if len(datagram) < offset:
            raise GatewayError('Truncated RTP packet.')
        payload = datagram[offset:]
        if first & 0x20:
            if not payload or payload[-1] > len(payload):
                raise GatewayError('Invalid RTP padding.')
            payload = payload[:-payload[-1]]
        return cls(second & 0x7F, sequence, timestamp, ssrc, payload, bool(second & 0x80))


class InboundStream:
    """Deliver one talk path's mu-law audio in order, tolerating loss and reorder."""

    MAX_FILL = 10

    def __init__(self):
        self.ssrc = self.expected = None
        self.stats = {'received': 0, 'lost_filled': 0, 'late_or_duplicate': 0, 'foreign': 0}

    def feed(self, packet: RtpPacket) -> bytes:
        if packet.payload_type != PCMU or not packet.payload:
            self.stats['foreign'] += 1
            return b''
        if self.ssrc is None:
            self.ssrc = packet.ssrc
        elif packet.ssrc != self.ssrc:
            self.stats['foreign'] += 1
            return b''
        self.stats['received'] += 1
        if self.expected is None:
            self.expected = packet.sequence
        gap = (packet.sequence - self.expected) & 0xFFFF
        if gap >= 0x8000:
            self.stats['late_or_duplicate'] += 1
            return b''
        filler = min(gap, self.MAX_FILL)
        self.stats['lost_filled'] += filler
        self.expected = (packet.sequence + 1) & 0xFFFF
        return ULAW_SILENCE * (filler * SAMPLES_20MS) + packet.payload


class Pacer:
    """Outbound 20 ms PCMU packets with one SSRC and a marked talkspurt start."""

    def __init__(self):
        self.ssrc = secrets.randbits(32)
        self.sequence = secrets.randbits(15)
        self.timestamp = secrets.randbits(31)

    def packets(self, ulaw: bytes):
        if len(ulaw) % SAMPLES_20MS:
            ulaw += ULAW_SILENCE * (SAMPLES_20MS - len(ulaw) % SAMPLES_20MS)
        for offset in range(0, len(ulaw), SAMPLES_20MS):
            yield RtpPacket(PCMU, self.sequence, self.timestamp, self.ssrc,
                            ulaw[offset:offset + SAMPLES_20MS], marker=offset == 0).encode()
            self.sequence = (self.sequence + 1) & 0xFFFF
            self.timestamp = (self.timestamp + SAMPLES_20MS) & 0xFFFFFFFF
