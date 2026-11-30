import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from voxdesk import clinic, knowledge
from voxdesk.agent import Receptionist, ToolError, validate_arguments
from voxdesk.database import open_database
from voxdesk.voice import TurnError
from voxdesk.voice.conversation import Conversation

from test_clinic import next_open_day


class ScriptedLLM:
    """Replays model turns and records exactly what the agent sent."""

    def __init__(self, turns):
        self.turns = list(turns)
        self.sent = []
        self.model, self.stats = 'scripted', {}

    def validate(self):
        pass

    def chat_message(self, messages, tools=None):
        self.sent.append(([dict(message) for message in messages], tools))
        return self.turns.pop(0)


def tool_call(tool, **arguments):
    return {'role': 'assistant', 'content': '', 'tool_calls': [{'function': {'name': tool, 'arguments': arguments}}]}


class ValidationTests(unittest.TestCase):
    def test_schema_validation_rejects_bad_tool_requests(self):
        cases = [
            ('open_sql_shell', {}, 'Unknown tool'),
            ('book_appointment', {'name': 'A', 'service': 'Dental checkup', 'date': '2099-06-01'}, 'Missing required'),
            ('book_appointment', {'name': 'A', 'service': 'x', 'date': 'June 1st', 'time': '10:00'}, 'wrong format'),
            ('book_appointment', {'name': 'A', 'service': 'x', 'date': '2099-06-01', 'time': '10:00',
                                  'notes': 'hi'}, 'Unexpected argument'),
            ('book_appointment', {'name': 'A', 'service': 'x', 'date': '2099-06-01', 'time': '10:00',
                                  'confirm': 'yes'}, 'true or false'),
            ('search_knowledge_base', {'query': 'x'}, 'invalid length'),
            ('transfer_to_human', {'reason': 'need a human', 'extension': '9999'}, 'Unexpected argument'),
        ]
        for name, arguments, message in cases:
            with self.subTest(name=name), self.assertRaisesRegex(ToolError, message):
                validate_arguments(name, arguments)
        parsed = validate_arguments('book_appointment', json.dumps(
            {'name': 'Asha', 'service': 'Dental checkup', 'date': '2099-06-01', 'time': '10:00'}))
        self.assertEqual(parsed['name'], 'Asha')


class ReceptionistTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.db = Path(temporary.name) / 'clinic.sqlite3'
        with open_database(self.db, initialize=True):
            pass

    def ask(self, agent, text, language='en'):
        return agent.chat(Conversation().messages(text, language))

    def test_booking_requires_explicit_confirmation_and_reports_real_rows(self):
        day = next_open_day()
        llm = ScriptedLLM([
            tool_call('check_availability', date=day, service='Dental checkup'),
            tool_call('book_appointment', name='Asha Demo', service='Dental checkup', date=day, time='09:00'),
            {'content': f'09:00 on {day} is free. Shall I book the dental checkup for Asha Demo?'},
            tool_call('book_appointment', name='Asha Demo', service='Dental checkup', date=day, time='09:00',
                      confirm=True),
            {'content': 'Done! Your dental checkup is booked for 09:00.'},
        ])
        agent = Receptionist(self.db, llm)
        agent.begin_call('1001')
        proposal = self.ask(agent, f'I want a dental checkup on {day} at 9 am.')
        self.assertIn('Shall I book', proposal)
        with open_database(self.db) as connection:
            self.assertIsNone(clinic.upcoming_appointment(connection, '1001'))
        confirmation = self.ask(agent, 'Yes, please book it.')
        self.assertIn('booked', confirmation)
        with open_database(self.db) as connection:
            upcoming = clinic.upcoming_appointment(connection, '1001')
        self.assertEqual(upcoming['service'], 'Dental checkup')
        self.assertEqual(agent.booked_appointment_id, upcoming['id'])
        self.assertEqual(agent.primary_intent, 'booking')
        tool_results = [json.loads(entry['content']) for entry in llm.sent[2][0] if entry['role'] == 'tool']
        self.assertEqual(tool_results[-1]['status'], 'needs_confirmation')
        self.assertTrue(llm.sent[0][1])  # tool definitions were offered to the model

    def test_invalid_arguments_become_clarification_not_execution(self):
        llm = ScriptedLLM([
            tool_call('book_appointment', name='Asha', service='Dental checkup', date='tomorrow', time='10:00'),
            {'content': 'Could you give me the exact date, like 2026-12-05?'},
        ])
        agent = Receptionist(self.db, llm)
        agent.begin_call('1001')
        reply = self.ask(agent, 'Book me tomorrow at ten.')
        self.assertIn('exact date', reply)
        self.assertEqual(agent.actions, [])
        tool_message = next(entry for entry in llm.sent[-1][0] if entry['role'] == 'tool')
        self.assertIn('wrong format', json.loads(tool_message['content'])['error'])
        with open_database(self.db) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM appointments").fetchone()[0], 0)

    def test_grounded_answers_and_refusal_when_knowledge_is_missing(self):
        with open_database(self.db) as connection:
            knowledge.add_document(connection, 'clinic-info.txt',
                                   (Path(__file__).resolve().parents[1] / 'demo' / 'clinic-info.txt').read_bytes())
        llm = ScriptedLLM([
            tool_call('search_knowledge_base', query='business hours'),
            {'content': 'We are open Monday to Saturday, 9 to 5.'},
            tool_call('search_knowledge_base', query='parking garage charges'),
            {'content': "I don't have that information. Would you like me to transfer you to our receptionist?"},
        ])
        agent = Receptionist(self.db, llm)
        agent.begin_call('1001')
        self.assertIn('Monday to Saturday', self.ask(agent, 'When are you open?'))
        grounded = next(entry for entry in llm.sent[1][0] if entry['role'] == 'tool')
        self.assertIn('Answer only from these excerpts', json.loads(grounded['content'])['instruction'])
        refusal = self.ask(agent, 'How much is parking?')
        self.assertIn('transfer', refusal.lower())
        empty = next(entry for entry in llm.sent[-1][0] if entry['role'] == 'tool')
        self.assertEqual(json.loads(empty['content'])['results'], [])

    def test_transfer_tool_sets_pending_handoff_with_configured_extension(self):
        llm = ScriptedLLM([
            tool_call('transfer_to_human', reason='caller asked for a person'),
            {'content': 'Of course, transferring you to our receptionist now.'},
        ])
        agent = Receptionist(self.db, llm)
        agent.begin_call('1002')
        reply = self.ask(agent, 'Let me talk to a human please.')
        self.assertIn('transferring', reply.lower())
        self.assertEqual(agent.take_transfer(), ('1001', 'caller asked for a person'))
        self.assertIsNone(agent.take_transfer())
        self.assertEqual(agent.primary_intent, 'transfer')

    def test_endless_tool_loops_fail_closed(self):
        llm = ScriptedLLM([tool_call('lookup_customer')] * 3)
        agent = Receptionist(self.db, llm)
        agent.begin_call('1003')
        with self.assertRaisesRegex(TurnError, 'rephrase'):
            self.ask(agent, 'Hello?')
