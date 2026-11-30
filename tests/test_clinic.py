import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from voxdesk import clinic
from voxdesk.appointments import AppointmentError
from voxdesk.database import open_database


def next_open_day(offset_days=1):
    day = datetime.now(UTC).date() + timedelta(days=offset_days)
    while day.weekday() == 6:  # demo clinic closes Sundays
        day += timedelta(days=1)
    return day.isoformat()


class ClinicTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'clinic.sqlite3'
        self.connection = self.enterContext(open_database(self.path, initialize=True))

    def test_demo_configuration_is_seeded_and_editable_with_validation(self):
        config = clinic.business(self.connection)
        self.assertEqual(config['human_extension'], '1001')
        self.assertEqual(len(clinic.weekly_hours(self.connection)), 7)
        self.assertEqual(len(clinic.list_services(self.connection)), 4)
        updated = clinic.update_business(self.connection, {'name': 'Moonrise Dental', 'slot_minutes': 20})
        self.assertEqual((updated['name'], updated['slot_minutes']), ('Moonrise Dental', 20))
        for bad in ({'slot_minutes': 3}, {'unknown': 'x'}, {'name': ''}):
            with self.assertRaises(AppointmentError):
                clinic.update_business(self.connection, bad)

    def test_availability_respects_hours_bookings_and_validation(self):
        day = next_open_day()
        free = clinic.availability(self.connection, day, 'Teeth cleaning')
        self.assertEqual(free['minutes'], 45)
        self.assertEqual(free['slots'][0], '09:00')
        booked = clinic.book_for_customer(self.connection, name='Asha Demo', phone='1001',
                                          service='Teeth cleaning', day=day, time='09:00')
        self.assertEqual(booked['price_inr'], 1500)
        after = clinic.availability(self.connection, day, 'Teeth cleaning')
        self.assertNotIn('09:00', after['slots'])
        self.assertNotIn('09:30', after['slots'])  # 45-minute service blocks the next grid slot
        sunday = datetime.now(UTC).date() + timedelta(days=1)
        while sunday.weekday() != 6:
            sunday += timedelta(days=1)
        self.assertEqual(clinic.availability(self.connection, sunday.isoformat())['slots'], [])
        for bad_day in ('2020-01-01', 'tomorrow', '2099-13-01'):
            with self.assertRaises(AppointmentError):
                clinic.availability(self.connection, bad_day)

    def test_booking_links_customers_and_blocks_double_booking(self):
        day = next_open_day()
        clinic.book_for_customer(self.connection, name='Asha Demo', phone='1001',
                                 service='Dental checkup', day=day, time='10:00', language='hi')
        with self.assertRaisesRegex(AppointmentError, 'overlaps'):
            clinic.book_for_customer(self.connection, name='Rohan Demo', phone='1002',
                                     service='Dental checkup', day=day, time='10:00')
        with self.assertRaisesRegex(AppointmentError, 'Unknown service'):
            clinic.book_for_customer(self.connection, name='Asha Demo', phone='1001',
                                     service='Tooth polishing deluxe', day=day, time='11:00')
        found = clinic.find_customer(self.connection, '1001')
        self.assertEqual((found['name'], found['preferred_language']), ('Asha Demo', 'hi'))
        self.assertEqual(found['upcoming_appointment']['service'], 'Dental checkup')
        self.assertEqual(self.connection.execute("SELECT count(*) FROM customers").fetchone()[0], 1)

    def test_phone_scoped_reschedule_and_cancel(self):
        day = next_open_day()
        clinic.book_for_customer(self.connection, name='Asha Demo', phone='1001',
                                 service='Dental checkup', day=day, time='10:00')
        moved = clinic.reschedule_by_phone(self.connection, '1001', day, '11:00')
        self.assertIn('T', moved['starts_at'])
        with self.assertRaisesRegex(AppointmentError, 'No upcoming appointment'):
            clinic.cancel_by_phone(self.connection, '1002')
        cancelled = clinic.cancel_by_phone(self.connection, '1001')
        self.assertEqual(cancelled['status'], 'cancelled')
        self.assertIsNone(clinic.upcoming_appointment(self.connection, '1001'))
