import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from voxdesk.calls import list_calls, record_call
from voxdesk.database import DatabaseError, open_database, write_transaction


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "clinic data #1" / "voxdesk.sqlite3"

    def test_initialization_is_repeatable_and_preserves_rows(self):
        with open_database(self.path, initialize=True) as connection:
            connection.execute(
                "INSERT INTO appointments(name, starts_at, ends_at) VALUES (?, ?, ?)",
                ("Example", "2030-03-15T09:00:00Z", "2030-03-15T09:30:00Z"),
            )
        with open_database(self.path, initialize=True):
            pass
        with open_database(self.path) as connection:
            self.assertEqual(connection.execute("SELECT name FROM appointments").fetchone()[0], "Example")

    def test_normal_open_does_not_create_any_files(self):
        with self.assertRaisesRegex(DatabaseError, "init command"):
            with open_database(self.path):
                self.fail("Uninitialized database was opened")
        self.assertFalse(self.path.parent.exists())

    def test_foreign_database_is_not_modified(self):
        self.path.parent.mkdir()
        with closing(sqlite3.connect(self.path)) as existing:
            existing.execute("CREATE TABLE original (value TEXT)")
        with self.assertRaisesRegex(DatabaseError, "Refusing"):
            with open_database(self.path, initialize=True):
                self.fail("Foreign database was accepted")
        with closing(sqlite3.connect(self.path)) as existing:
            self.assertEqual(existing.execute("SELECT name FROM sqlite_master").fetchall(), [("original",)])
            self.assertEqual(existing.execute("PRAGMA application_id").fetchone()[0], 0)

    def test_failed_write_rolls_back(self):
        with open_database(self.path, initialize=True) as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                with write_transaction(connection):
                    connection.execute("INSERT INTO appointments(name, starts_at, ends_at) VALUES ('Test', 'a', 'b')")
                    connection.execute("INSERT INTO appointments(name, starts_at, ends_at) VALUES ('', 'a', 'b')")
            self.assertEqual(connection.execute("SELECT count(*) FROM appointments").fetchone()[0], 0)

    def test_version1_database_upgrades_in_place_and_preserves_bookings(self):
        self.path.parent.mkdir()
        with closing(sqlite3.connect(self.path)) as old:
            old.execute("""CREATE TABLE appointments (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL CHECK (length(trim(name)) BETWEEN 1 AND 100),
                starts_at TEXT NOT NULL,
                ends_at TEXT NOT NULL CHECK (starts_at < ends_at),
                status TEXT NOT NULL DEFAULT 'booked' CHECK (status IN ('booked', 'cancelled'))
            )""")
            old.execute("INSERT INTO appointments(name, starts_at, ends_at) VALUES ('Kept', '2099-01-01T09:00:00Z', '2099-01-01T09:30:00Z')")
            old.execute("PRAGMA application_id = 0x56445831")
            old.execute("PRAGMA user_version = 1")
            old.commit()
        with self.assertRaisesRegex(DatabaseError, "upgrade"):
            with open_database(self.path):
                self.fail("Old schema opened without upgrade")
        with open_database(self.path, initialize=True) as connection:
            self.assertEqual(connection.execute("SELECT name FROM appointments").fetchone()[0], "Kept")
            record = record_call(connection, started_at="2099-01-01T10:00:00Z", ended_at="2099-01-01T10:01:00Z",
                                 caller=" 1001 ", language="en", turns=2, outcome="completed")
            self.assertEqual(record.caller, "1001")
        with open_database(self.path) as connection:
            self.assertEqual([item.outcome for item in list_calls(connection)], ["completed"])
            with self.assertRaises(sqlite3.IntegrityError):
                record_call(connection, started_at="2099-01-01T10:00:00Z", ended_at="2099-01-01T09:00:00Z",
                            caller="1001", language="en", turns=0, outcome="completed")