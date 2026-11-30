import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

from voxdesk.appointments import AppointmentError, book, cancel, list_appointments, reschedule
from voxdesk.database import open_database


class AppointmentTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "clinic.sqlite3"
        self.connection = self.enterContext(open_database(self.path, initialize=True))

    def test_offsets_overlap_but_adjacent_intervals_are_available(self):
        first = book(self.connection, "  Example  ", "2099-03-15T10:00+05:30")
        self.assertEqual((first.name, first.starts_at, first.ends_at), ("Example", "2099-03-15T04:30:00Z", "2099-03-15T05:00:00Z"))
        with self.assertRaisesRegex(AppointmentError, "overlaps"):
            book(self.connection, "Second", "2099-03-15T04:29Z", 2)
        adjacent = book(self.connection, "Second", "2099-03-15T05:00Z")
        self.assertEqual(list_appointments(self.connection), [first, adjacent])

    def test_reschedule_preserves_duration_and_original_on_conflict(self):
        first = book(self.connection, "Example", "2099-03-15T09:00Z", 45)
        second = book(self.connection, "Second", "2099-03-15T10:00Z")
        with self.assertRaisesRegex(AppointmentError, "overlaps"):
            reschedule(self.connection, first.id, "2099-03-15T09:30Z")
        self.assertEqual(list_appointments(self.connection), [first, second])
        moved = reschedule(self.connection, first.id, "2099-03-15T09:15Z")
        self.assertEqual((moved.id, moved.ends_at), (first.id, "2099-03-15T10:00:00Z"))

    def test_cancellation_releases_the_slot_and_is_idempotent(self):
        first = book(self.connection, "Example", "2099-03-15T09:00Z")
        cancelled = cancel(self.connection, first.id)
        self.assertEqual(cancel(self.connection, first.id), cancelled)
        self.assertEqual(list_appointments(self.connection), [])
        with self.assertRaisesRegex(AppointmentError, "cancelled"):
            reschedule(self.connection, first.id, "2099-03-16T09:00Z")
        replacement = book(self.connection, "Second", "2099-03-15T09:00Z")
        self.assertEqual(list_appointments(self.connection, include_cancelled=True), [cancelled, replacement])
        with self.assertRaisesRegex(AppointmentError, "not found"):
            cancel(self.connection, 1000)

    def test_invalid_inputs_leave_no_bookings(self):
        for name, start, minutes in [
            ("   ", "2099-03-15T09:00Z", 30), ("Example", "2099-03-15T09:00", 30),
            ("Example", "2099-03-15T09:00:01Z", 30), ("Example", "2000-03-15T09:00Z", 30),
            ("Example", "2099-03-15T09:00Z", 0), ("Example", "2099-03-15T09:00Z", 481),
        ]:
            with self.subTest(name=name, start=start, minutes=minutes), self.assertRaises(AppointmentError):
                book(self.connection, name, start, minutes)
        self.assertEqual(list_appointments(self.connection), [])

    def test_concurrent_bookings_yield_exactly_one_reservation(self):
        gate = Barrier(2, timeout=5)

        def reserve(name):
            with open_database(self.path) as connection:
                gate.wait()
                try:
                    book(connection, name, "2099-03-15T09:00Z")
                except AppointmentError as error:
                    return str(error)
                return "booked"

        with ThreadPoolExecutor(max_workers=2) as workers:
            outcomes = list(workers.map(reserve, ["First", "Second"]))
        self.assertCountEqual(outcomes, ["booked", "The requested time overlaps another appointment."])
        self.assertEqual(len(list_appointments(self.connection)), 1)