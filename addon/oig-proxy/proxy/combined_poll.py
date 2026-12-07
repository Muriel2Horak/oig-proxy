"""Connection-local state for isolated control polls."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

from protocol.frame import build_frame


PLAIN_CLOUD_END = build_frame("<Result>END</Result>").encode().rstrip(b"\r\n")
_TERMINAL_REPLY = PLAIN_CLOUD_END + b"\r\n"


@dataclass
class SessionRenewal:
    """Observe a standalone Cloud terminal reply without withholding its bytes."""

    reader: asyncio.StreamReader
    response: bytes = b""

    def observe_reply(self, data: bytes) -> bool | None:
        response = self.response + data
        if not _TERMINAL_REPLY.startswith(response):
            return None
        self.response = response
        return response == _TERMINAL_REPLY


@dataclass
class CombinedPoll:
    """Track one first request and hold its terminal response during a local write."""

    frame: bytes
    reader: asyncio.StreamReader
    interrupted: bool = False
    active: bool = False
    receipt: asyncio.Event = field(default_factory=asyncio.Event)
    released: asyncio.Event = field(default_factory=asyncio.Event)

    def interrupt(self, data: bytes) -> None:
        """Invalidate an unowned opportunity if the BOX starts another exchange."""
        if not self.active and data.strip(b"\r\n"):
            self.interrupted = True

    async def consume(self, result: str | None) -> bool:
        """Consume only its correlated local ACK/NACK, before forwarding later BOX data."""
        if not self.active or result not in {"ack", "nack"} or self.receipt.is_set():
            return False
        self.receipt.set()
        await self.released.wait()
        return True
