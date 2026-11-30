"""Connect the Part 2 PBX (ARI + RTP) to the Part 3 voice services."""


class GatewayError(RuntimeError):
    """An actionable signaling, media, or session failure."""


class SocketClosed(GatewayError):
    """The peer closed the event stream."""
