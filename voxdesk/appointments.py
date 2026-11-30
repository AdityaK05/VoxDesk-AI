"""Appointment tools shared by future voice and dashboard adapters."""

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from .database import write_transaction


class AppointmentError(ValueError):
    pass


@dataclass(frozen=True)
class Appointment:
    id: int
    name: str
    starts_at: str
    ends_at: str
    status: str


def _window(starts_at: str, minutes: int) -> tuple[str, str]:
    if type(minutes) is not int or not 1 <= minutes <= 480:
        raise AppointmentError("Duration must be a whole number between 1 and 480 minutes.")
    try:
        start = datetime.fromisoformat(starts_at)
        if start.utcoffset() is None:
            raise ValueError
        start = start.astimezone(UTC)
        end = start + timedelta(minutes=minutes)
    except (ValueError, OverflowError) as error:
        raise AppointmentError("Use an ISO date and time with a UTC offset, e.g. 2030-09-10T09:00+05:30.") from error
    if start.second or start.microsecond:
        raise AppointmentError("Use whole minutes for the start time.")
    if start <= datetime.now(UTC):
        raise AppointmentError("The appointment must start in the future.")
    return start.isoformat().replace("+00:00", "Z"), end.isoformat().replace("+00:00", "Z")


def _get(connection: sqlite3.Connection, appointment_id: int) -> Appointment:
    row = connection.execute(
        "SELECT id, name, starts_at, ends_at, status FROM appointments WHERE id = ?", (appointment_id,)
    ).fetchone()
    if row is None:
        raise AppointmentError(f"Appointment {appointment_id} was not found.")
    return Appointment(**dict(row))


def _check_available(connection: sqlite3.Connection, start: str, end: str, exclude: int | None = None) -> None:
    conflict = connection.execute(
        """SELECT 1 FROM appointments
           WHERE status = 'booked' AND starts_at < ? AND ends_at > ?
           AND (? IS NULL OR id <> ?) LIMIT 1""",
        (end, start, exclude, exclude),
    ).fetchone()
    if conflict is not None:
        raise AppointmentError("The requested time overlaps another appointment.")


def book(connection: sqlite3.Connection, name: str, starts_at: str, minutes: int = 30) -> Appointment:
    name = name.strip()
    if not 1 <= len(name) <= 100:
        raise AppointmentError("Name must contain 1 to 100 characters.")
    start, end = _window(starts_at, minutes)
    with write_transaction(connection):
        _check_available(connection, start, end)
        cursor = connection.execute(
            "INSERT INTO appointments(name, starts_at, ends_at) VALUES (?, ?, ?)", (name, start, end)
        )
        if cursor.lastrowid is None:
            raise sqlite3.DatabaseError("No booking reference was returned.")
        return _get(connection, cursor.lastrowid)


def reschedule(connection: sqlite3.Connection, appointment_id: int, starts_at: str) -> Appointment:
    with write_transaction(connection):
        current = _get(connection, appointment_id)
        if current.status != "booked":
            raise AppointmentError("A cancelled appointment cannot be rescheduled.")
        duration = datetime.fromisoformat(current.ends_at) - datetime.fromisoformat(current.starts_at)
        start, end = _window(starts_at, duration // timedelta(minutes=1))
        _check_available(connection, start, end, exclude=appointment_id)
        connection.execute("UPDATE appointments SET starts_at = ?, ends_at = ? WHERE id = ?", (start, end, appointment_id))
        return _get(connection, appointment_id)


def cancel(connection: sqlite3.Connection, appointment_id: int) -> Appointment:
    with write_transaction(connection):
        connection.execute("UPDATE appointments SET status = 'cancelled' WHERE id = ? AND status = 'booked'", (appointment_id,))
        return _get(connection, appointment_id)


def list_appointments(connection: sqlite3.Connection, *, include_cancelled: bool = False) -> list[Appointment]:
    rows = connection.execute(
        "SELECT id, name, starts_at, ends_at, status FROM appointments"
        " WHERE status = 'booked' OR ? ORDER BY starts_at, id", (include_cancelled,)
    )
    return [Appointment(**dict(row)) for row in rows]