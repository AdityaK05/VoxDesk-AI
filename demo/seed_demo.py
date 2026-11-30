"""One-off fictional demo data for dashboard screenshots; safe to delete."""
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

from voxdesk import clinic, knowledge
from voxdesk.calls import add_transcript, record_call
from voxdesk.database import open_database

db = Path(os.environ['VOXDESK_DB'])
with open_database(db, initialize=True) as c:
    day = datetime.now(UTC).date() + timedelta(days=2)
    if day.weekday() == 6:
        day += timedelta(days=1)
    booked = clinic.book_for_customer(c, name='Asha Demo', phone='1001', service='Dental checkup',
                                      day=day.isoformat(), time='10:00', language='en')
    clinic.book_for_customer(c, name='Rohan Demo', phone='1002', service='Teeth cleaning',
                             day=day.isoformat(), time='11:00')
    knowledge.add_document(c, 'clinic-info.txt', Path('demo/clinic-info.txt').read_bytes())
    base = datetime.now(UTC).replace(microsecond=0)
    scenarios = [('completed', 4, 'booking', booked['id'], None),
                 ('completed', 2, 'information', None, None),
                 ('busy', 0, None, None, None),
                 ('abandoned', 1, None, None, None),
                 ('completed', 3, 'transfer', None, '1001')]
    for offset, (outcome, turns, intent, appointment, transferred) in enumerate(scenarios):
        start = (base - timedelta(days=offset, minutes=5)).isoformat().replace('+00:00', 'Z')
        end = (base - timedelta(days=offset)).isoformat().replace('+00:00', 'Z')
        record = record_call(c, started_at=start, ended_at=end, caller=f'100{1 + offset % 2}',
                             language='en', turns=turns, outcome=outcome, intent=intent,
                             appointment_id=appointment, transferred_to=transferred,
                             transfer_reason='caller asked for a person' if transferred else None)
        if offset == 0:
            add_transcript(c, record.id, [
                (1, 'Hello, can you hear me?', 'Yes, I can hear you clearly. How can I help?', 'en'),
                (2, 'I want to book a dental checkup.', 'Of course. What date works for you?', 'en')])
print('seeded', db)
