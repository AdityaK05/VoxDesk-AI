"""One local microphone, one conversational session; no telephony dependency."""

RATE = 16000
FRAME = 512


class VoiceError(RuntimeError):
    """An actionable device, model, or inference failure."""


class TurnError(VoiceError):
    """An undelivered turn that may be retried with a new utterance."""