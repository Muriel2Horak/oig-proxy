"""Attribute anonymous Cloud measurement acknowledgements to a live BOX flow."""

from __future__ import annotations

from collections.abc import Callable

from protocol.ver_profile import BOX_POLL_RESULTS, native_frame_fields

from .history_replay import history_reply_issue


_MAX_OUTSTANDING = 1000
_POLL_TAGS = tuple(f"<Result>{name}</Result>".encode("ascii") for name in BOX_POLL_RESULTS)


class LiveMeasurementAck:
    """Track an unambiguous measurement and its recovery token on one connection."""

    def __init__(self) -> None:
        self._outstanding: int | None = 0
        self._candidate: tuple[str, int, int] | None = None
        self._poll: tuple[str, str] | None = None

    @property
    def at_reply_boundary(self) -> bool:
        return self._outstanding == 0

    def note_forwarded(
        self, frames: list[bytes], candidate: Callable[[bytes], tuple[str, int, int] | None] | None,
    ) -> None:
        """Count all potentially reply-bearing BOX frames before Cloud can reply."""
        if not frames or self._outstanding is None:
            return
        outstanding = self._outstanding + len(frames)
        # Do not saturate the count. The excess replies would become untracked.
        self._outstanding = outstanding if outstanding <= _MAX_OUTSTANDING else None
        self._candidate = (
            candidate(frames[0]) if outstanding == 1 and candidate is not None else None
        )
        self._poll = self._read_poll(frames[0]) if outstanding == 1 else None

    def note_reply(self, frame: bytes) -> tuple[str, int, int] | None:
        """Return a token only for a known ACK and the sole attributable request."""
        if not self._outstanding:
            return None
        issue = history_reply_issue(frame)
        matched = self._candidate if issue is None else None
        self._candidate = None
        if issue in {None, "nack"} or self._is_other_reply(frame, issue):
            self._outstanding -= 1
        self._poll = None
        return matched

    @staticmethod
    def _read_poll(frame: bytes) -> tuple[str, str] | None:
        if not any(tag in frame for tag in _POLL_TAGS):
            return None
        fields = native_frame_fields(frame, allow_repeated_identity=False)
        if fields is None or fields.get("Result") not in BOX_POLL_RESULTS or not fields.get("ID_Device"):
            return None
        return fields["Result"], fields["ID_Device"]

    def _is_other_reply(self, frame: bytes, issue: str | None) -> bool:
        if issue != "unexpected_result":
            return False
        fields = native_frame_fields(frame, allow_repeated_identity=False)
        if fields is None:
            return False
        if fields.get("Result") == "END":
            return True
        return self._poll is not None and self._answers_poll(fields, self._poll)

    @staticmethod
    def _answers_poll(fields: dict[str, str], poll: tuple[str, str]) -> bool:
        kind, device = poll
        if kind == "IsNewWeather" and fields.get("Result") == "Weather":
            return True
        return (fields.get("Reason") == "Setting" and fields.get("ID_Device") == device
                and bool(fields.get("TblName")) and bool(fields.get("TblItem")) and "NewValue" in fields)
