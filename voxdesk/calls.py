"""Call-history records written by the telephony gateway; transcripts are opt-in."""

import sqlite3
from dataclasses import dataclass

from .database import write_transaction

OUTCOMES = ('completed', 'abandoned', 'failed', 'busy')


@dataclass(frozen=True)
class CallRecord:
    id: int
    started_at: str
    ended_at: str
    caller: str
    language: str
    turns: int
    outcome: str
    intent: str | None = None
    transferred_to: str | None = None
    transfer_reason: str | None = None
    appointment_id: int | None = None


def record_call(connection: sqlite3.Connection, *, started_at: str, ended_at: str,
                caller: str, language: str, turns: int, outcome: str, intent: str | None = None,
                transferred_to: str | None = None, transfer_reason: str | None = None,
                appointment_id: int | None = None) -> CallRecord:
    caller = (caller or '').strip()[:50] or 'unknown'
    with write_transaction(connection):
        cursor = connection.execute(
            "INSERT INTO calls(started_at, ended_at, caller, language, turns, outcome,"
            " intent, transferred_to, transfer_reason, appointment_id)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (started_at, ended_at, caller, language, turns, outcome,
             intent, transferred_to, transfer_reason and transfer_reason[:200], appointment_id),
        )
        row = connection.execute("SELECT * FROM calls WHERE id = ?", (cursor.lastrowid,)).fetchone()
    return CallRecord(**dict(row))


def list_calls(connection: sqlite3.Connection, limit: int = 200) -> list[CallRecord]:
    rows = connection.execute("SELECT * FROM calls ORDER BY started_at DESC, id DESC LIMIT ?", (limit,))
    return [CallRecord(**dict(row)) for row in rows]


def add_transcript(connection: sqlite3.Connection, call_id: int,
                   turns: list[tuple[int, str, str, str]]) -> None:
    with write_transaction(connection):
        connection.executemany(
            "INSERT INTO call_transcripts(call_id, turn, heard, spoken, language) VALUES (?, ?, ?, ?, ?)",
            [(call_id, turn, heard[:1000], spoken[:1000], language) for turn, heard, spoken, language in turns],
        )


def get_transcript(connection: sqlite3.Connection, call_id: int) -> list[dict]:
    rows = connection.execute(
        "SELECT turn, heard, spoken, language FROM call_transcripts WHERE call_id = ? ORDER BY turn", (call_id,))
    return [dict(row) for row in rows]


def summarize(record: CallRecord) -> str:
    """Deterministic summary from recorded facts; nothing is invented."""
    parts = [f"{record.outcome} call from {record.caller}", f"{record.turns} turn(s)", f"language {record.language}"]
    if record.intent:
        parts.append(f"intent: {record.intent}")
    if record.appointment_id:
        parts.append(f"appointment #{record.appointment_id}")
    if record.transferred_to:
        parts.append(f"transferred to {record.transferred_to}")
    if record.transfer_reason and not record.transferred_to:
        parts.append(f"transfer attempted ({record.transfer_reason})")
    return '; '.join(parts) + '.'
