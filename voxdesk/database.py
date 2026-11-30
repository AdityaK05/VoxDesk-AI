"""Owned, versioned SQLite storage for a single local clinic."""

import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path


APPLICATION_ID = 0x56445831
SCHEMA_VERSION = 3

CALLS_TABLE = """CREATE TABLE calls (
    id INTEGER PRIMARY KEY,
    started_at TEXT NOT NULL,
    ended_at TEXT NOT NULL CHECK (started_at <= ended_at),
    caller TEXT NOT NULL CHECK (length(caller) BETWEEN 1 AND 50),
    language TEXT NOT NULL CHECK (length(language) BETWEEN 2 AND 8),
    turns INTEGER NOT NULL CHECK (turns >= 0),
    outcome TEXT NOT NULL CHECK (outcome IN ('completed', 'abandoned', 'failed', 'busy'))
)"""

V3_STATEMENTS = (
    """CREATE TABLE business (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        name TEXT NOT NULL CHECK (length(name) BETWEEN 1 AND 120),
        location TEXT NOT NULL,
        phone TEXT NOT NULL,
        languages TEXT NOT NULL,
        human_extension TEXT NOT NULL CHECK (length(human_extension) BETWEEN 3 AND 10),
        slot_minutes INTEGER NOT NULL CHECK (slot_minutes BETWEEN 5 AND 120),
        utc_offset TEXT NOT NULL CHECK (utc_offset GLOB '[+-][0-2][0-9]:[0-5][0-9]')
    )""",
    """CREATE TABLE business_hours (
        weekday INTEGER PRIMARY KEY CHECK (weekday BETWEEN 0 AND 6),
        opens TEXT CHECK (opens IS NULL OR opens GLOB '[0-2][0-9]:[0-5][0-9]'),
        closes TEXT CHECK (closes IS NULL OR (closes GLOB '[0-2][0-9]:[0-5][0-9]' AND opens < closes))
    )""",
    """CREATE TABLE services (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL UNIQUE CHECK (length(name) BETWEEN 1 AND 80),
        minutes INTEGER NOT NULL CHECK (minutes BETWEEN 5 AND 480),
        price_inr INTEGER CHECK (price_inr IS NULL OR price_inr >= 0),
        active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1))
    )""",
    """CREATE TABLE customers (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL CHECK (length(trim(name)) BETWEEN 1 AND 100),
        phone TEXT NOT NULL UNIQUE CHECK (length(phone) BETWEEN 3 AND 20),
        preferred_language TEXT CHECK (preferred_language IS NULL OR length(preferred_language) BETWEEN 2 AND 8),
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE call_transcripts (
        id INTEGER PRIMARY KEY,
        call_id INTEGER NOT NULL REFERENCES calls(id),
        turn INTEGER NOT NULL CHECK (turn >= 1),
        heard TEXT NOT NULL,
        spoken TEXT NOT NULL,
        language TEXT NOT NULL
    )""",
    """CREATE TABLE knowledge_documents (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL UNIQUE CHECK (length(name) BETWEEN 5 AND 90),
        kind TEXT NOT NULL CHECK (kind IN ('txt', 'pdf', 'docx')),
        sha256 TEXT NOT NULL,
        text TEXT NOT NULL,
        chunks INTEGER NOT NULL CHECK (chunks >= 1),
        added_at TEXT NOT NULL
    )""",
    "ALTER TABLE appointments ADD COLUMN customer_id INTEGER REFERENCES customers(id)",
    "ALTER TABLE appointments ADD COLUMN service_id INTEGER REFERENCES services(id)",
    "ALTER TABLE appointments ADD COLUMN created_at TEXT",
    "ALTER TABLE calls ADD COLUMN intent TEXT",
    "ALTER TABLE calls ADD COLUMN transferred_to TEXT",
    "ALTER TABLE calls ADD COLUMN transfer_reason TEXT",
    "ALTER TABLE calls ADD COLUMN appointment_id INTEGER",
)

# Fictional demo configuration; operators edit it via the dashboard or CLI.
V3_SEED = (
    "INSERT INTO business VALUES (1, 'Sunrise Dental Clinic (demo)', '12 MG Road, Bengaluru 560001',"
    " '+91-80-4000-0000', 'en,hi', '1001', 30, '+05:30')",
    "INSERT INTO business_hours(weekday, opens, closes)"
    " SELECT value, '09:00', '17:00' FROM generate_series(0, 5)",
    "INSERT INTO business_hours(weekday, opens, closes) VALUES (6, NULL, NULL)",
    "INSERT INTO services(name, minutes, price_inr) VALUES"
    " ('Dental checkup', 30, 500), ('Teeth cleaning', 45, 1500),"
    " ('Root canal consultation', 30, 800), ('Braces consultation', 30, NULL)",
)


def _apply_v3(connection: sqlite3.Connection) -> None:
    for statement in V3_STATEMENTS:
        connection.execute(statement)
    try:
        connection.execute("CREATE VIRTUAL TABLE knowledge_chunks USING fts5(content, document UNINDEXED)")
    except sqlite3.OperationalError as error:
        raise DatabaseError("This SQLite build lacks FTS5; knowledge search needs a standard build.") from error
    for statement in V3_SEED:
        try:
            connection.execute(statement)
        except sqlite3.OperationalError:  # generate_series needs SQLite 3.44+
            for weekday in range(6):
                connection.execute("INSERT INTO business_hours(weekday, opens, closes) VALUES (?, '09:00', '17:00')",
                                   (weekday,))


class DatabaseError(ValueError):
    pass


@contextmanager
def write_transaction(connection: sqlite3.Connection) -> Iterator[None]:
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        yield


def _identity(connection: sqlite3.Connection) -> tuple[int, int]:
    return (
        connection.execute("PRAGMA application_id").fetchone()[0],
        connection.execute("PRAGMA user_version").fetchone()[0],
    )


def _initialize(connection: sqlite3.Connection) -> None:
    with write_transaction(connection):
        identity = _identity(connection)
        if identity == (APPLICATION_ID, SCHEMA_VERSION):
            return
        if identity[0] == APPLICATION_ID and identity[1] in (1, 2):
            if identity[1] == 1:
                connection.execute(CALLS_TABLE)
            _apply_v3(connection)
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            return
        if identity != (0, 0) or connection.execute(
            "SELECT 1 FROM sqlite_master LIMIT 1"
        ).fetchone():
            raise DatabaseError("Refusing to initialize an unrelated or unsupported database.")
        connection.execute(
            """CREATE TABLE appointments (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL CHECK (length(trim(name)) BETWEEN 1 AND 100),
                starts_at TEXT NOT NULL,
                ends_at TEXT NOT NULL CHECK (starts_at < ends_at),
                status TEXT NOT NULL DEFAULT 'booked' CHECK (status IN ('booked', 'cancelled'))
            )"""
        )
        connection.execute(
            "CREATE INDEX upcoming_slots ON appointments(starts_at, ends_at) WHERE status = 'booked'"
        )
        connection.execute(CALLS_TABLE)
        _apply_v3(connection)
        connection.execute(f"PRAGMA application_id = {APPLICATION_ID}")
        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


@contextmanager
def open_database(path: Path, *, initialize: bool = False) -> Iterator[sqlite3.Connection]:
    path = path.expanduser().resolve()
    if initialize:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(descriptor)
    elif not path.is_file():
        raise DatabaseError("Database not initialized. Run the init command first.")

    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, isolation_level=None)) as connection:
        connection.row_factory = sqlite3.Row
        if initialize:
            _initialize(connection)
        elif (identity := _identity(connection)) != (APPLICATION_ID, SCHEMA_VERSION):
            if identity[0] == APPLICATION_ID:
                raise DatabaseError(f"Database schema version {identity[1]} needs an upgrade. Run the init command.")
            raise DatabaseError("Not a supported VoxDesk database. Check the selected database path.")
        yield connection