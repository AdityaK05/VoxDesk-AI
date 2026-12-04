"""Receptionist agent: schema-validated tools over the clinic database.

The model never executes SQL; every tool call is validated and run by this
backend, and success is reported only after the transaction commits.
"""

import json
import re
from datetime import UTC, datetime

from . import clinic, knowledge
from .appointments import AppointmentError
from .database import DatabaseError, open_database
from .knowledge import KnowledgeError
from .voice import TurnError


class ToolError(ValueError):
    pass


DATE = r'^\d{4}-\d{2}-\d{2}$'
TIME = r'^[0-2]\d:[0-5]\d$'
TOOL_SCHEMAS = {
    'check_availability': {
        'description': 'List free appointment start times for one date.',
        'required': ['date'],
        'properties': {'date': {'type': 'string', 'pattern': DATE},
                       'service': {'type': 'string', 'maxLength': 80}},
    },
    'book_appointment': {
        'description': 'Book a service. First call returns a proposal; call again with confirm=true '
                       'only after the caller agrees to the exact summary.',
        'required': ['name', 'service', 'date', 'time'],
        'properties': {'name': {'type': 'string', 'maxLength': 100},
                       'service': {'type': 'string', 'maxLength': 80},
                       'date': {'type': 'string', 'pattern': DATE},
                       'time': {'type': 'string', 'pattern': TIME},
                       'confirm': {'type': 'boolean'}},
    },
    'reschedule_appointment': {
        'description': "Move the caller's upcoming appointment. Requires caller agreement, then confirm=true.",
        'required': ['date', 'time'],
        'properties': {'date': {'type': 'string', 'pattern': DATE},
                       'time': {'type': 'string', 'pattern': TIME},
                       'confirm': {'type': 'boolean'}},
    },
    'cancel_appointment': {
        'description': "Cancel the caller's upcoming appointment. Requires caller agreement, then confirm=true.",
        'required': [],
        'properties': {'confirm': {'type': 'boolean'}},
    },
    'lookup_customer': {
        'description': "Look up the calling number's own record and upcoming appointment.",
        'required': [], 'properties': {},
    },
    'search_knowledge_base': {
        'description': 'Search the clinic documents for hours, prices, policies and similar questions.',
        'required': ['query'],
        'properties': {'query': {'type': 'string', 'minLength': 2, 'maxLength': 200}},
    },
    'transfer_to_human': {
        'description': 'Transfer the caller to the human receptionist when asked or when stuck.',
        'required': ['reason'],
        'properties': {'reason': {'type': 'string', 'minLength': 3, 'maxLength': 200}},
    },
}
INTENTS = {'book_appointment': 'booking', 'reschedule_appointment': 'reschedule',
           'cancel_appointment': 'cancellation', 'check_availability': 'booking',
           'search_knowledge_base': 'information', 'lookup_customer': 'lookup',
           'transfer_to_human': 'transfer'}
CONFIRMED_ACTIONS = ('book_appointment', 'reschedule_appointment', 'cancel_appointment')


def tool_definitions() -> list[dict]:
    return [{'type': 'function',
             'function': {'name': name,
                          'description': schema['description'],
                          'parameters': {'type': 'object', 'required': schema['required'],
                                         'properties': schema['properties']}}}
            for name, schema in TOOL_SCHEMAS.items()]


def validate_arguments(name: str, arguments) -> dict:
    schema = TOOL_SCHEMAS.get(name)
    if schema is None:
        raise ToolError(f'Unknown tool {name!r}.')
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments or '{}')
        except json.JSONDecodeError as error:
            raise ToolError('Tool arguments were not valid JSON.') from error
    if not isinstance(arguments, dict):
        raise ToolError('Tool arguments must be an object.')
    for key in schema['required']:
        if key not in arguments:
            raise ToolError(f'Missing required argument {key!r}.')
    cleaned = {}
    for key, value in arguments.items():
        rules = schema['properties'].get(key)
        if rules is None:
            raise ToolError(f'Unexpected argument {key!r}.')
        if rules['type'] == 'boolean':
            if not isinstance(value, bool):
                raise ToolError(f'{key} must be true or false.')
        else:
            if not isinstance(value, str) or not value.strip():
                raise ToolError(f'{key} must be a nonempty string.')
            value = value.strip()
            if 'pattern' in rules and not re.fullmatch(rules['pattern'].strip('^$'), value):
                raise ToolError(f'{key} has the wrong format.')
            if len(value) > rules.get('maxLength', 1000) or len(value) < rules.get('minLength', 1):
                raise ToolError(f'{key} has an invalid length.')
        cleaned[key] = value
    return cleaned


class Receptionist:
    """Drop-in replacement for the plain LLM in the voice/gateway pipelines."""

    def __init__(self, db_path, llm, max_rounds=3):
        self.db_path, self.llm, self.max_rounds = db_path, llm, max_rounds
        self.begin_call('unknown')

    def begin_call(self, caller: str):
        self.caller = (caller or 'unknown').strip()[:20] or 'unknown'
        self.transfer = None
        self.pending = None
        self.actions = []
        self.booked_appointment_id = None

    def take_transfer(self):
        transfer, self.transfer = self.transfer, None
        return transfer

    @property
    def primary_intent(self):
        for action in self.actions:
            if action in CONFIRMED_ACTIONS or action == 'transfer_to_human':
                return INTENTS[action]
        return INTENTS.get(self.actions[0]) if self.actions else None

    @property
    def model(self):
        return self.llm.model

    @property
    def stats(self):
        return self.llm.stats

    def validate(self):
        self.llm.validate()
        with open_database(self.db_path) as connection:
            clinic.business(connection)

    def chat(self, messages) -> str:
        conversation = [dict(message) for message in messages]
        system = conversation[0]['content'].replace(
            'You can discuss appointment preferences, but have no calendar, availability, pricing, or clinic knowledge. ',
            'Use the provided tools for clinic knowledge, availability, bookings, and human transfer. ',
        )
        conversation[0] = {'role': 'system', 'content': system + self._facts()}
        for _ in range(self.max_rounds):
            message = self.llm.chat_message(conversation, tool_definitions())
            tool_calls = message.get('tool_calls') or []
            if not tool_calls:
                content = message.get('content')
                if not isinstance(content, str) or not content.strip() or '<think>' in content:
                    raise TurnError('The assistant did not produce a speakable reply.')
                reply = ' '.join(content.split())
                return reply if len(reply) <= 360 else reply[:360].rsplit(' ', 1)[0]
            conversation.append({'role': 'assistant', 'content': message.get('content') or '',
                                 'tool_calls': tool_calls})
            for call in tool_calls[:2]:
                function = call.get('function') or {}
                name = function.get('name') or ''
                try:
                    arguments = validate_arguments(name, function.get('arguments') or {})
                    result = self._execute(name, arguments)
                    self.actions.append(name)
                except ToolError as error:
                    result = {'error': str(error),
                              'instruction': 'Ask the caller for the missing or corrected detail.'}
                except (AppointmentError, KnowledgeError, DatabaseError) as error:
                    result = {'error': str(error)}
                conversation.append({'role': 'tool', 'tool_name': name,
                                     'content': json.dumps(result, ensure_ascii=False)})
        raise TurnError('The assistant could not finish the request; ask the caller to rephrase.')

    def _facts(self) -> str:
        with open_database(self.db_path) as connection:
            config = clinic.business(connection)
            services = clinic.list_services(connection)
            hours = clinic.weekly_hours(connection)
        days = 'Mon Tue Wed Thu Fri Sat Sun'.split()
        schedule = ', '.join(f"{days[row['weekday']]} {row['opens']}-{row['closes']}" if row['opens']
                             else f"{days[row['weekday']]} closed" for row in hours)
        price = lambda value: f'INR {value}' if value is not None else 'price after assessment'
        catalogue = '; '.join(f"{item['name']} ({item['minutes']} min, {price(item['price_inr'])})"
                              for item in services)
        return (f"\nFacts: business {config['name']}, {config['location']}, phone {config['phone']}. "
                f"Hours ({config['utc_offset']} local): {schedule}. Services: {catalogue}. "
                f"Today (UTC) is {datetime.now(UTC).date().isoformat()}. The caller's number is {self.caller}. "
                'Policy: use tools for availability, bookings and clinic questions; read back and get agreement, '
                'then repeat the tool with confirm=true before booking, moving or cancelling. '
                'Only report success after a tool returns it. If information is not in the tools or documents, '
                'say so and offer the human receptionist.')

    def _confirmation_gate(self, name: str, arguments: dict):
        signature = (name, json.dumps({k: v for k, v in sorted(arguments.items()) if k != 'confirm'}))
        if not arguments.get('confirm') or self.pending != signature:
            self.pending = signature
            return {'status': 'needs_confirmation',
                    'proposal': dict(signature_tool=name, **{k: v for k, v in arguments.items() if k != 'confirm'}),
                    'instruction': 'Read this proposal back to the caller; on their clear yes, call the same '
                                   'tool again with identical arguments plus confirm=true.'}
        self.pending = None
        return None

    def _execute(self, name: str, arguments: dict) -> dict:
        if name in CONFIRMED_ACTIONS:
            gate = self._confirmation_gate(name, arguments)
            if gate:
                return gate
        with open_database(self.db_path) as connection:
            if name == 'check_availability':
                return clinic.availability(connection, arguments['date'], arguments.get('service'))
            if name == 'book_appointment':
                booked = clinic.book_for_customer(connection, name=arguments['name'], phone=self.caller,
                                                  service=arguments['service'], day=arguments['date'],
                                                  time=arguments['time'])
                self.booked_appointment_id = booked['id']
                return {'status': 'booked', **booked}
            if name == 'reschedule_appointment':
                return {'status': 'rescheduled',
                        **clinic.reschedule_by_phone(connection, self.caller, arguments['date'], arguments['time'])}
            if name == 'cancel_appointment':
                return {'status': 'cancelled', **clinic.cancel_by_phone(connection, self.caller)}
            if name == 'lookup_customer':
                found = clinic.find_customer(connection, self.caller)
                return found or {'status': 'not_found',
                                 'instruction': 'No record for this number; ask for their name if booking.'}
            if name == 'search_knowledge_base':
                results = knowledge.search(connection, arguments['query'])
                if not results:
                    return {'results': [], 'instruction': 'Say this information is not available and offer '
                                                          'to transfer to the human receptionist.'}
                return {'results': results,
                        'instruction': 'Answer only from these excerpts and cite nothing else.'}
            configured = clinic.business(connection)['human_extension']
        self.transfer = (configured, arguments['reason'])
        return {'status': 'transferring', 'extension': configured,
                'instruction': 'Tell the caller you are transferring them now.'}
