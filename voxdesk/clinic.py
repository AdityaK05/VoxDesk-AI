"""Business configuration, availability and customer-linked bookings (service layer)."""

import re
import sqlite3
from datetime import UTC, date, datetime, timedelta

from . import appointments
from .appointments import AppointmentError, _check_available, _window
from .database import write_transaction

DATE_PATTERN = re.compile(r'\d{4}-\d{2}-\d{2}$')
TIME_PATTERN = re.compile(r'[0-2]\d:[0-5]\d$')
EDITABLE = {'name': 120, 'location': 200, 'phone': 25, 'languages': 30, 'human_extension': 10}


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec='seconds').replace('+00:00', 'Z')


def business(connection: sqlite3.Connection) -> dict:
    return dict(connection.execute("SELECT * FROM business WHERE id = 1").fetchone())


def update_business(connection: sqlite3.Connection, changes: dict) -> dict:
    updates = {}
    for key, value in changes.items():
        if key == 'slot_minutes':
            if type(value) is not int or not 5 <= value <= 120:
                raise AppointmentError('slot_minutes must be 5 to 120.')
        elif key in EDITABLE:
            value = str(value).strip()
            if not 1 <= len(value) <= EDITABLE[key]:
                raise AppointmentError(f'{key} must be 1 to {EDITABLE[key]} characters.')
        else:
            raise AppointmentError(f'Unknown setting {key!r}.')
        updates[key] = value
    if updates:
        with write_transaction(connection):
            assignments = ', '.join(f'{key} = ?' for key in updates)
            connection.execute(f"UPDATE business SET {assignments} WHERE id = 1", list(updates.values()))
    return business(connection)


def weekly_hours(connection: sqlite3.Connection) -> list[dict]:
    return [dict(row) for row in connection.execute("SELECT * FROM business_hours ORDER BY weekday")]


def list_services(connection: sqlite3.Connection, include_inactive: bool = False) -> list[dict]:
    return [dict(row) for row in connection.execute(
        "SELECT * FROM services WHERE active = 1 OR ? ORDER BY id", (include_inactive,))]


def find_service(connection: sqlite3.Connection, name: str) -> dict:
    row = connection.execute(
        "SELECT * FROM services WHERE active = 1 AND lower(name) = lower(?)", (name.strip(),)).fetchone()
    if row is None:
        available = ', '.join(item['name'] for item in list_services(connection))
        raise AppointmentError(f'Unknown service {name!r}. Available: {available}.')
    return dict(row)


def _validate_day(day: str) -> date:
    if not DATE_PATTERN.fullmatch(day):
        raise AppointmentError('Use the date format YYYY-MM-DD.')
    try:
        parsed = date.fromisoformat(day)
    except ValueError as error:
        raise AppointmentError('That date does not exist.') from error
    today = datetime.now(UTC).date()
    if not today <= parsed <= today + timedelta(days=180):
        raise AppointmentError('Choose a date from today up to 180 days ahead.')
    return parsed


def availability(connection: sqlite3.Connection, day: str, service: str | None = None, limit: int = 8) -> dict:
    parsed = _validate_day(day)
    config = business(connection)
    minutes = find_service(connection, service)['minutes'] if service else config['slot_minutes']
    hours = connection.execute("SELECT opens, closes FROM business_hours WHERE weekday = ?",
                               (parsed.weekday(),)).fetchone()
    if hours is None or hours['opens'] is None:
        return {'date': day, 'minutes': minutes, 'slots': [], 'note': 'The clinic is closed that day.'}
    booked = connection.execute(
        "SELECT starts_at, ends_at FROM appointments WHERE status = 'booked'").fetchall()
    slots = []
    cursor = datetime.fromisoformat(f'{day}T{hours["opens"]}{config["utc_offset"]}')
    closing = datetime.fromisoformat(f'{day}T{hours["closes"]}{config["utc_offset"]}')
    now = datetime.now(UTC)
    while cursor + timedelta(minutes=minutes) <= closing and len(slots) < limit:
        start, end = cursor.astimezone(UTC), (cursor + timedelta(minutes=minutes)).astimezone(UTC)
        start_text = start.isoformat().replace('+00:00', 'Z')
        end_text = end.isoformat().replace('+00:00', 'Z')
        if start > now and not any(row['starts_at'] < end_text and row['ends_at'] > start_text for row in booked):
            slots.append(cursor.strftime('%H:%M'))
        cursor += timedelta(minutes=config['slot_minutes'])
    return {'date': day, 'minutes': minutes, 'slots': slots, 'timezone': f'UTC{config["utc_offset"]}'}


def find_customer(connection: sqlite3.Connection, phone: str) -> dict | None:
    row = connection.execute(
        "SELECT id, name, phone, preferred_language FROM customers WHERE phone = ?", (phone.strip(),)).fetchone()
    if row is None:
        return None
    result = dict(row)
    upcoming = upcoming_appointment(connection, phone)
    result['upcoming_appointment'] = upcoming and {
        'id': upcoming['id'], 'starts_at': upcoming['starts_at'], 'service': upcoming['service']}
    return result


def upcoming_appointment(connection: sqlite3.Connection, phone: str) -> dict | None:
    row = connection.execute(
        "SELECT a.id, a.starts_at, a.ends_at, coalesce(s.name, 'appointment') AS service"
        " FROM appointments a JOIN customers c ON a.customer_id = c.id"
        " LEFT JOIN services s ON a.service_id = s.id"
        " WHERE c.phone = ? AND a.status = 'booked' AND a.starts_at > ?"
        " ORDER BY a.starts_at LIMIT 1",
        (phone.strip(), _now())).fetchone()
    return dict(row) if row else None


def book_for_customer(connection: sqlite3.Connection, *, name: str, phone: str, service: str,
                      day: str, time: str, language: str | None = None) -> dict:
    _validate_day(day)
    if not TIME_PATTERN.fullmatch(time):
        raise AppointmentError('Use the time format HH:MM.')
    name, phone = name.strip(), phone.strip()
    if not 1 <= len(name) <= 100 or not 3 <= len(phone) <= 20:
        raise AppointmentError('A caller name and phone number are required for booking.')
    config = business(connection)
    selected = find_service(connection, service)
    start, end = _window(f'{day}T{time}{config["utc_offset"]}', selected['minutes'])
    with write_transaction(connection):
        _check_available(connection, start, end)
        customer = connection.execute("SELECT id FROM customers WHERE phone = ?", (phone,)).fetchone()
        if customer is None:
            customer_id = connection.execute(
                "INSERT INTO customers(name, phone, preferred_language, created_at) VALUES (?, ?, ?, ?)",
                (name, phone, language, _now())).lastrowid
        else:
            customer_id = customer['id']
            if language:
                connection.execute("UPDATE customers SET preferred_language = ? WHERE id = ?",
                                   (language, customer_id))
        appointment_id = connection.execute(
            "INSERT INTO appointments(name, starts_at, ends_at, customer_id, service_id, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (name, start, end, customer_id, selected['id'], _now())).lastrowid
    return {'id': appointment_id, 'service': selected['name'], 'starts_at': start, 'ends_at': end,
            'price_inr': selected['price_inr']}


def reschedule_by_phone(connection: sqlite3.Connection, phone: str, day: str, time: str) -> dict:
    existing = upcoming_appointment(connection, phone)
    if existing is None:
        raise AppointmentError('No upcoming appointment is on file for this caller.')
    _validate_day(day)
    if not TIME_PATTERN.fullmatch(time):
        raise AppointmentError('Use the time format HH:MM.')
    offset = business(connection)['utc_offset']
    moved = appointments.reschedule(connection, existing['id'], f'{day}T{time}{offset}')
    return {'id': moved.id, 'service': existing['service'], 'starts_at': moved.starts_at, 'ends_at': moved.ends_at}


def cancel_by_phone(connection: sqlite3.Connection, phone: str) -> dict:
    existing = upcoming_appointment(connection, phone)
    if existing is None:
        raise AppointmentError('No upcoming appointment is on file for this caller.')
    cancelled = appointments.cancel(connection, existing['id'])
    return {'id': cancelled.id, 'service': existing['service'], 'status': cancelled.status}
