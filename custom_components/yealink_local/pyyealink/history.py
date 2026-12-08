"""Call history built from push call events (no phone API needed).

Events for one call arrive in bursts milliseconds apart and may be reordered
(docs/hardware-notes.md), so every step tolerates a missing or late
predecessor. Records are matched on the phone's ``$call_id``; ``-1`` / empty
ids fall back to the newest call still in progress.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .events import CallEventType, CallInfo

RINGING = "ringing"
DIALING = "dialing"
IN_CALL = "in_call"
ANSWERED = "answered"
NOT_ANSWERED = "not_answered"  # outgoing call nobody picked up
CANCELLED = "cancelled"  # incoming call that stopped ringing (missed_call may follow)
MISSED = "missed"
REJECTED = "rejected"
FORWARDED = "forwarded"
IN_PROGRESS = frozenset({RINGING, DIALING, IN_CALL})

_FINAL = {
    CallEventType.MISSED: MISSED,
    CallEventType.REJECTED: REJECTED,
    CallEventType.FORWARDED: FORWARDED,
}


@dataclass(slots=True)
class CallRecord:
    direction: str  # "incoming" | "outgoing"
    result: str
    started: datetime
    number: str | None = None
    name: str | None = None
    call_id: str | None = None
    answered: datetime | None = None
    ended: datetime | None = None

    @property
    def duration(self) -> int | None:
        """Talk time in seconds (answered calls only)."""
        if self.answered and self.ended:
            return max(0, round((self.ended - self.answered).total_seconds()))
        return None

    def as_dict(self) -> dict[str, Any]:
        """Compact, JSON-safe form (also the sensor attribute format)."""
        out: dict[str, Any] = {
            "started": self.started.isoformat(), "direction": self.direction,
            "result": self.result, "name": self.name, "number": self.number,
            "duration": self.duration,
        }
        if self.call_id:
            out["call_id"] = self.call_id
        if self.answered:
            out["answered"] = self.answered.isoformat()
        if self.ended:
            out["ended"] = self.ended.isoformat()
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CallRecord:
        def ts(key: str) -> datetime | None:
            return datetime.fromisoformat(data[key]) if data.get(key) else None

        started = ts("started")
        if started is None:
            raise ValueError("record without start time")
        return cls(direction=data.get("direction") or "incoming",
                   result=data.get("result") or CANCELLED, started=started,
                   number=data.get("number"), name=data.get("name"),
                   call_id=data.get("call_id"), answered=ts("answered"), ended=ts("ended"))


def _real_id(call_id: str | None) -> str | None:
    return call_id if call_id and call_id != "-1" else None


class CallHistory:
    """The newest ``size`` calls of one phone, newest first."""

    def __init__(self, size: int = 20, records: list[CallRecord] | None = None) -> None:
        self.size = max(1, size)
        self.records: list[CallRecord] = list(records or [])[:self.size]

    # ------------------------------------------------------------------
    def _find(self, call: CallInfo | None) -> CallRecord | None:
        if call_id := _real_id(call.call_id if call else None):
            return next((r for r in self.records if r.call_id == call_id), None)
        return next((r for r in self.records if r.result in IN_PROGRESS), None)

    def _new(self, call: CallInfo | None, direction: str, result: str,
             at: datetime) -> CallRecord:
        rec = CallRecord(direction=call.direction if call else direction, result=result,
                         started=call.at if call else at,
                         number=call.number if call else None,
                         name=call.name if call else None,
                         call_id=_real_id(call.call_id) if call else None)
        self.records.insert(0, rec)
        del self.records[self.size:]
        return rec

    @staticmethod
    def _fill(rec: CallRecord, call: CallInfo | None) -> None:
        if call:
            rec.number = rec.number or call.number
            rec.name = rec.name or call.name

    @staticmethod
    def _finish(rec: CallRecord, at: datetime) -> None:
        """Close a call that is still in progress."""
        rec.ended = rec.ended or at
        if rec.answered:
            rec.result = ANSWERED
        elif rec.result == DIALING:
            rec.result = NOT_ANSWERED
        elif rec.result == RINGING:
            rec.result = CANCELLED

    # ------------------------------------------------------------------
    def apply(self, event: CallEventType, call: CallInfo | None, at: datetime) -> bool:
        """Fold one call event in. Returns True when the history changed."""
        rec = self._find(call)
        if event in (CallEventType.INCOMING, CallEventType.OUTGOING):
            if rec is None:
                outgoing = event is CallEventType.OUTGOING
                self._new(call, "outgoing" if outgoing else "incoming",
                          DIALING if outgoing else RINGING, at)
            else:
                self._fill(rec, call)
            return True
        if event is CallEventType.ANSWERED:
            if rec is None:
                rec = self._new(call, "incoming", IN_CALL, at)
            self._fill(rec, call)
            rec.answered = rec.answered or at
            # Late "answered" after an early hang-up/idle (reordered burst).
            rec.result = ANSWERED if rec.ended else IN_CALL
            return True
        if event is CallEventType.ENDED:
            if rec is None:
                return False  # nothing known about this call
            self._fill(rec, call)
            if rec.result in IN_PROGRESS:
                self._finish(rec, at)
            return True
        if event in _FINAL:
            if (rec is None and not _real_id(call.call_id if call else None)
                    and self.records and self.records[0].result == CANCELLED):
                rec = self.records[0]  # stopped ringing just before missed_call arrived
            if rec is None:
                rec = self._new(call, "incoming", _FINAL[event], at)
            self._fill(rec, call)
            if not rec.answered:
                rec.result = _FINAL[event]
            rec.ended = rec.ended or at
            return True
        return False

    def idle(self, at: datetime) -> bool:
        """The phone went idle: close any call still marked in progress."""
        changed = False
        for rec in self.records:
            if rec.result in IN_PROGRESS:
                self._finish(rec, at)
                changed = True
        return changed

    def as_list(self) -> list[dict[str, Any]]:
        return [r.as_dict() for r in self.records]

    @classmethod
    def from_list(cls, size: int, data: list[dict[str, Any]]) -> CallHistory:
        records = []
        for item in data:
            try:
                records.append(CallRecord.from_dict(item))
            except (ValueError, TypeError, KeyError):
                continue
        return cls(size, records)
